import json
import math
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

import requests

NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
# Strictly Pro SKU fields ONLY (no rating, userRatingCount, reviews, photos, website, phone)
# Keeps requests in Nearby Search Pro tier (5,000 free requests/month vs 1,000 for Enterprise).
NEARBY_PRO_FIELD_MASK = (
    "places.id,"
    "places.displayName,"
    "places.primaryType,"
    "places.types,"
    "places.location,"
    "places.formattedAddress,"
    "places.businessStatus"
)


def load_profiles(base_dir):
    profiles_path = os.path.join(base_dir, "site_profiles.json")
    with open(profiles_path, "r", encoding="utf-8") as f:
        return json.load(f)


def haversine_meters(lat1, lng1, lat2, lng2):
    """Calculate distance in meters between two lat/lng coordinates."""
    r = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return round(r * c)


class SiteCache:
    """Lightweight SQLite cache for site scan results to conserve Google Places quota."""

    def __init__(self, data_dir, ttl_seconds=86400):
        self.db_path = os.path.join(data_dir, "site_cache.db")
        self.ttl_seconds = ttl_seconds
        self._init_db()

    def _init_db(self):
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS site_scans (
                        cache_key TEXT PRIMARY KEY,
                        payload TEXT NOT NULL,
                        created_at REAL NOT NULL
                    )
                    """
                )
                conn.commit()
        except Exception as e:
            print(f"[WARN] Failed to initialize site cache DB: {e}")

    @staticmethod
    def make_key(lat, lng, radius):
        # Round to 4 decimals (~11m grid) so minor pin jitter reuses cache cleanly
        return f"{round(float(lat), 4):.4f}:{round(float(lng), 4):.4f}:{int(radius)}"

    def get(self, lat, lng, radius):
        key = self.make_key(lat, lng, radius)
        try:
            with sqlite3.connect(self.db_path) as conn:
                row = conn.execute(
                    "SELECT payload, created_at FROM site_scans WHERE cache_key = ?",
                    (key,),
                ).fetchone()
                if not row:
                    return None
                payload_str, created_at = row
                if (time.time() - created_at) > self.ttl_seconds:
                    conn.execute("DELETE FROM site_scans WHERE cache_key = ?", (key,))
                    conn.commit()
                    return None
                return json.loads(payload_str)
        except Exception as e:
            print(f"[WARN] Cache read error: {e}")
            return None

    def set(self, lat, lng, radius, raw_places):
        key = self.make_key(lat, lng, radius)
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO site_scans (cache_key, payload, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (key, json.dumps(raw_places, ensure_ascii=False), time.time()),
                )
                conn.commit()
        except Exception as e:
            print(f"[WARN] Cache write error: {e}")


def _call_nearby_batch(lat, lng, radius, included_types, api_key, rank_preference="POPULARITY"):
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": NEARBY_PRO_FIELD_MASK,
    }
    payload = {
        "includedTypes": included_types,
        "maxResultCount": 20,
        "rankPreference": rank_preference,
        "languageCode": "id",
        "locationRestriction": {
            "circle": {
                "center": {"latitude": float(lat), "longitude": float(lng)},
                "radius": float(radius),
            }
        },
    }
    resp = requests.post(NEARBY_URL, headers=headers, json=payload, timeout=15)
    data = resp.json()
    if resp.status_code != 200:
        err_msg = data.get("error", {}).get("message", f"HTTP {resp.status_code}")
        raise RuntimeError(f"Google Nearby Search Error: {err_msg}")
    return data.get("places", [])


def fetch_nearby_places(lat, lng, radius, api_key, profiles):
    """Run 4 parallel Nearby Search Pro calls:
    1) Public anchors (education, health, transport)
    2) Activity & community anchors (office, housing, shopping/rec)
    3) F&B existing supply (isolated so cafes/restaurants don't crowd out other sectors)
    4) Non-F&B existing supply (services, retail, health support, sports, lodging)
    """
    anchors = profiles["anchor_categories"]
    sectors = profiles["business_sectors"]

    batch_1_types = (
        anchors["education"]["google_types"]
        + anchors["health"]["google_types"]
        + anchors["transport"]["google_types"]
    )
    batch_2_types = (
        anchors["business_gov"]["google_types"]
        + anchors["housing"]["google_types"]
        + anchors["shopping_rec"]["google_types"]
    )
    batch_3_fnb_types = list(sectors["food_drink"]["google_types"])
    batch_4_other_supply_types = []
    for sec_key, sec in sectors.items():
        if sec_key != "food_drink":
            batch_4_other_supply_types.extend(sec["google_types"])

    batches = [
        ("anchors_public", batch_1_types, "POPULARITY"),
        ("anchors_activity", batch_2_types, "POPULARITY"),
        ("supply_fnb", batch_3_fnb_types, "DISTANCE"),
        ("supply_other", batch_4_other_supply_types, "DISTANCE"),
    ]

    dedup = {}
    errors = []

    with ThreadPoolExecutor(max_workers=4) as executor:
        future_map = {
            executor.submit(
                _call_nearby_batch, lat, lng, radius, types_list, api_key, rank_pref
            ): name
            for name, types_list, rank_pref in batches
        }
        for future in as_completed(future_map):
            batch_name = future_map[future]
            try:
                places = future.result()
                for p in places:
                    pid = p.get("id")
                    if not pid:
                        continue
                    if p.get("businessStatus") == "CLOSED_PERMANENTLY":
                        continue
                    if pid not in dedup:
                        dedup[pid] = p
            except Exception as e:
                errors.append(f"{batch_name}: {str(e)}")

    if len(errors) == len(batches):
        raise RuntimeError("; ".join(errors))

    return list(dedup.values()), len(batches), errors


def _build_type_lookup(profiles):
    anchor_lookup = {}
    for cat_key, cat_cfg in profiles["anchor_categories"].items():
        for gtype in cat_cfg["google_types"]:
            anchor_lookup[gtype] = cat_key

    sector_lookup = {}
    for sec_key, sec_cfg in profiles["business_sectors"].items():
        for gtype in sec_cfg["google_types"]:
            sector_lookup[gtype] = sec_key

    return anchor_lookup, sector_lookup


def _classify_place(place, anchor_lookup, sector_lookup):
    """Prioritize primaryType first so e.g. a hospital with an internal pharmacy stays 'health' anchor."""
    primary_type = place.get("primaryType") or ""
    types_list = place.get("types") or []

    # 1. Check primaryType first (most accurate)
    if primary_type in anchor_lookup:
        return "anchor", anchor_lookup[primary_type]
    if primary_type in sector_lookup:
        return "business", sector_lookup[primary_type]

    # 2. Fallback to types array if primaryType is empty or unmapped
    for t in types_list:
        if t in anchor_lookup:
            return "anchor", anchor_lookup[t]
    for t in types_list:
        if t in sector_lookup:
            return "business", sector_lookup[t]

    return None, None


def _distance_weight(distance_m, decay_scale):
    return math.exp(-float(distance_m) / float(decay_scale))


def compute_site_analysis(lat, lng, radius, raw_places, profiles):
    """Run the 6x6 Google-category DNA & Business Sector Opportunity scoring engine."""
    const = profiles["constants"]
    d0 = float(const["distance_decay_meters"])
    demand_kd = float(const.get("demand_half_saturation", 0.60))
    max_penalty = float(const["max_competition_penalty"])
    gap_bonus_pts = int(const["gap_bonus_points"])
    gap_min_demand = float(const["gap_bonus_min_demand"])
    gap_max_comp = float(const["gap_bonus_max_effective_competitors"])

    anchor_cfgs = profiles["anchor_categories"]
    sector_cfgs = profiles["business_sectors"]
    anchor_lookup, sector_lookup = _build_type_lookup(profiles)

    landmarks = []
    existing_businesses = []

    anchor_raw_weights = {k: 0.0 for k in anchor_cfgs}
    anchor_counts = {k: 0 for k in anchor_cfgs}
    anchor_nearest = {k: None for k in anchor_cfgs}

    sector_comp_weights = {k: 0.0 for k in sector_cfgs}
    sector_comp_counts = {k: 0 for k in sector_cfgs}

    max_allowed_dist = float(radius) * 1.15

    for p in raw_places:
        loc = p.get("location") or {}
        p_lat = loc.get("latitude")
        p_lng = loc.get("longitude")
        if p_lat is None or p_lng is None:
            continue

        dist_m = haversine_meters(lat, lng, p_lat, p_lng)
        if dist_m > max_allowed_dist:
            continue

        role, category_key = _classify_place(p, anchor_lookup, sector_lookup)
        if not role:
            continue

        name = (p.get("displayName") or {}).get("text", "Tanpa Nama")
        address = p.get("formattedAddress", "Alamat tidak tersedia")
        place_id = p.get("id", "")
        primary_type = p.get("primaryType") or (p.get("types")[0] if p.get("types") else "")
        maps_url = (
            f"https://www.google.com/maps/search/?api=1"
            f"&query={quote(name + ' ' + address)}&query_place_id={place_id}"
        )
        w = _distance_weight(dist_m, d0)

        if role == "anchor":
            cfg = anchor_cfgs[category_key]
            item = {
                "place_id": place_id,
                "name": name,
                "address": address,
                "category": category_key,
                "category_label": cfg["label"],
                "category_label_id": cfg["label_id"],
                "color": cfg["color"],
                "icon": cfg["icon"],
                "primary_type": primary_type,
                "distance_m": dist_m,
                "distance_weight": round(w, 3),
                "lat": p_lat,
                "lng": p_lng,
                "maps_url": maps_url,
            }
            landmarks.append(item)
            anchor_raw_weights[category_key] += w
            anchor_counts[category_key] += 1
            if anchor_nearest[category_key] is None or dist_m < anchor_nearest[category_key]["distance_m"]:
                anchor_nearest[category_key] = {"name": name, "distance_m": dist_m}
        else:
            cfg = sector_cfgs[category_key]
            item = {
                "place_id": place_id,
                "name": name,
                "address": address,
                "sector": category_key,
                "sector_label": cfg["label"],
                "sector_label_id": cfg["label_id"],
                "color": cfg["color"],
                "icon": cfg["icon"],
                "primary_type": primary_type,
                "distance_m": dist_m,
                "distance_weight": round(w, 3),
                "lat": p_lat,
                "lng": p_lng,
                "maps_url": maps_url,
            }
            existing_businesses.append(item)
            sector_comp_weights[category_key] += w
            sector_comp_counts[category_key] += 1

    landmarks.sort(key=lambda x: x["distance_m"])
    existing_businesses.sort(key=lambda x: x["distance_m"])

    # Step 2: Normalize anchor environment scores S_g = 1 - exp(-E_g / k_g)
    anchor_scores = {}
    for cat_key, cfg in anchor_cfgs.items():
        e_val = anchor_raw_weights[cat_key]
        k_val = float(cfg["k"])
        anchor_scores[cat_key] = 1.0 - math.exp(-e_val / k_val) if e_val > 0 else 0.0

    total_s = sum(anchor_scores.values())
    dna_categories = []
    for cat_key, cfg in anchor_cfgs.items():
        s_val = anchor_scores[cat_key]
        pct = round((s_val / total_s) * 100) if total_s > 0 else 0
        dna_categories.append(
            {
                "key": cat_key,
                "label": cfg["label"],
                "label_id": cfg["label_id"],
                "icon": cfg["icon"],
                "color": cfg["color"],
                "count": anchor_counts[cat_key],
                "effective_weight": round(anchor_raw_weights[cat_key], 2),
                "env_score": round(s_val, 3),
                "percentage": pct,
                "nearest": anchor_nearest[cat_key],
            }
        )

    dna_categories.sort(key=lambda x: (x["env_score"], x["count"]), reverse=True)
    active_dna = [d for d in dna_categories if d["count"] > 0]

    if not active_dna:
        dna_summary = (
            "Belum terdeteksi landmark publik besar di radius ini. "
            "Coba perbesar radius analisis ke 1 km atau 2 km untuk membaca karakter area lebih luas."
        )
        dominant_key = "default"
    elif len(active_dna) == 1:
        top1 = active_dna[0]
        dna_summary = (
            f"Zona didominasi kategori {top1['label']} ({top1['percentage']}%) "
            f"dengan {top1['count']} titik pemicu keramaian terdeteksi."
        )
        dominant_key = top1["key"]
    else:
        top1, top2 = active_dna[0], active_dna[1]
        dna_summary = (
            f"Zona Dominan {top1['label']} ({top1['percentage']}%) "
            f"didukung {top2['label']} ({top2['percentage']}%)."
        )
        dominant_key = top1["key"]

    # Step 3 & 4: Compute 6 Business Sector Scores
    recommendations = []
    for sec_key, sec_cfg in sector_cfgs.items():
        weights = sec_cfg["weights"]
        raw_demand = sum(float(weights.get(g, 0.0)) * anchor_scores[g] for g in anchor_cfgs)
        demand_score = round(100.0 * (raw_demand / (raw_demand + demand_kd))) if raw_demand > 0 else 0

        eff_comp = sector_comp_weights[sec_key]
        comp_count = sector_comp_counts[sec_key]
        sat_threshold = float(sec_cfg["saturation_threshold"])
        pressure = min(1.0, eff_comp / sat_threshold) if sat_threshold > 0 else 0.0
        penalty = round(max_penalty * pressure)

        gap_bonus = gap_bonus_pts if (demand_score >= gap_min_demand and eff_comp <= gap_max_comp) else 0
        final_score = max(0, min(100, int(demand_score - penalty + gap_bonus)))

        # 4-Quadrant Status
        if demand_score >= 60 and pressure < 0.4:
            status_label = "Peluang Emas"
            status_tone = "emerald"
        elif demand_score >= 50 and pressure < 0.75:
            status_label = "Potensial"
            status_tone = "blue"
        elif demand_score >= 60 and pressure >= 0.75:
            status_label = "Ramai & Ketat"
            status_tone = "amber"
        else:
            status_label = "Kurang Cocok"
            status_tone = "slate"

        # Top contributing anchor drivers for transparent reasoning
        drivers = []
        for g in anchor_cfgs:
            contrib = float(weights.get(g, 0.0)) * anchor_scores[g]
            if contrib > 0.05 and anchor_counts[g] > 0:
                drivers.append((contrib, g))
        drivers.sort(reverse=True)

        reasons = []
        if drivers:
            top_driver_texts = []
            for _, g in drivers[:2]:
                nearest_info = anchor_nearest[g]
                label = anchor_cfgs[g]["label"]
                if nearest_info:
                    top_driver_texts.append(
                        f"{anchor_counts[g]} {label} (terdekat {nearest_info['name']}, {nearest_info['distance_m']} m)"
                    )
                else:
                    top_driver_texts.append(f"{anchor_counts[g]} {label}")
            reasons.append("Didukung oleh " + " & ".join(top_driver_texts) + ".")
        else:
            reasons.append("Pemicu keramaian untuk sektor ini masih terbatas di radius pilihan.")

        if comp_count == 0:
            reasons.append("Belum terdeteksi kompetitor langsung di sektor ini (celah pasar terbuka).")
        elif pressure < 0.4:
            reasons.append(f"Baru ditemukan {comp_count} tempat eksisting di sektor ini — persaingan masih longgar.")
        elif pressure < 0.75:
            reasons.append(f"Terdapat {comp_count} tempat eksisting — persaingan sedang, masih ada ruang masuk.")
        else:
            reasons.append(f"Sudah ada {comp_count} tempat eksisting — pasar padat, perlu konsep pembeda yang kuat.")

        recommendations.append(
            {
                "key": sec_key,
                "label": sec_cfg["label"],
                "label_id": sec_cfg["label_id"],
                "icon": sec_cfg["icon"],
                "color": sec_cfg["color"],
                "score": final_score,
                "demand_score": demand_score,
                "competition_penalty": penalty,
                "competition_pressure_pct": round(pressure * 100),
                "gap_bonus": gap_bonus,
                "competitor_count": comp_count,
                "effective_competitors": round(eff_comp, 2),
                "saturation_threshold": sec_cfg["saturation_threshold"],
                "status_label": status_label,
                "status_tone": status_tone,
                "reasons": reasons,
                "search_keyword": sec_cfg["search_keyword"],
            }
        )

    recommendations.sort(key=lambda x: (x["score"], x["demand_score"]), reverse=True)

    return {
        "dna": {
            "summary": dna_summary,
            "dominant_category": dominant_key,
            "categories": dna_categories,
        },
        "recommendations": recommendations,
        "landmarks": landmarks,
        "existing_businesses": existing_businesses,
    }
