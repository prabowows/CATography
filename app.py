import os
import re
import time
import csv
import requests
from flask import Flask, render_template, request, jsonify, send_from_directory
from site_analyzer import (
    SiteCache,
    compute_site_analysis,
    fetch_nearby_places,
    load_profiles,
)

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Directory where CSVs and SQLite cache will be saved (uses /tmp on Vercel serverless)
if os.environ.get('VERCEL') or not os.access(BASE_DIR, os.W_OK):
    DATA_DIR = '/tmp'
else:
    DATA_DIR = BASE_DIR

SITE_CACHE = SiteCache(DATA_DIR)
OSM_HEADERS = {"User-Agent": "CATography/1.0 (https://github.com/prabowows/CATography)"}

BASE_URL = "https://maps.googleapis.com/maps/api/place/"

def slugify(text):
    text = text.lower()
    text = re.sub(r'[^\w\s-]', '', text)
    text = re.sub(r'[\s_-]+', '_', text)
    return text.strip('_')

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/sw.js')
def service_worker():
    resp = send_from_directory(os.path.join(BASE_DIR, 'static'), 'sw.js', mimetype='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp

@app.route('/manifest.json')
def web_manifest():
    return send_from_directory(os.path.join(BASE_DIR, 'static'), 'manifest.json', mimetype='application/manifest+json')

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(BASE_DIR, 'static'), 'favicon.ico', mimetype='image/x-icon')

@app.route('/api/history')
def get_history():
    files = []
    try:
        for f in os.listdir(DATA_DIR):
            if f.endswith('.csv') and f.startswith('google_places_'):
                path = os.path.join(DATA_DIR, f)
                files.append({
                    "filename": f,
                    "size": os.path.getsize(path),
                    "modified": os.path.getmtime(path)
                })
        # sort by modified desc
        files.sort(key=lambda x: x['modified'], reverse=True)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify(files)

@app.route('/api/download/<filename>')
def download_file(filename):
    if not filename.endswith('.csv') or '..' in filename:
        return jsonify({"error": "Invalid file format"}), 400
    return send_from_directory(DATA_DIR, filename, as_attachment=True)

GOOGLE_PLACES_API_KEY = os.environ.get("GOOGLE_PLACES_API_KEY", "AIzaSyCEXbCFDJpTIkfbuoCh4cLYEyrdocIOFQk")

@app.route('/api/search', methods=['POST'])
def search():
    data = request.json
    kueri = data.get('kueri')
    daerah = data.get('daerah')
    radius = data.get('radius')
    api_key = GOOGLE_PLACES_API_KEY

    if not kueri:
        return jsonify({"error": "Kueri is required"}), 400

    # Combine kueri and daerah for Text Search
    if daerah:
        query = f"{kueri} {daerah}"
    else:
        query = kueri

    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "places.id,places.displayName,places.formattedAddress,places.rating,places.userRatingCount,places.location,places.reviews,nextPageToken"
    }
    payload = {
        "textQuery": query,
        "languageCode": "id"
    }

    try:
        print(f"[DEBUG] Calling Places (New) page 1 for query: {query}")
        response = requests.post(url, headers=headers, json=payload)
        print(f"[DEBUG] Places (New) page 1 response code: {response.status_code}")
        res_data = response.json()

        if response.status_code == 200:
            places = []
            for place in res_data.get("places", []):
                loc = place.get("location", {})
                raw_reviews = place.get("reviews", [])
                parsed_reviews = []
                for r in raw_reviews:
                    parsed_reviews.append({
                        "Author": r.get("authorAttribution", {}).get("displayName", "N/A"),
                        "Rating Ulasan": r.get("rating", "N/A"),
                        "Teks Ulasan": r.get("text", {}).get("text", "N/A"),
                        "Waktu Ulasan": r.get("relativePublishTimeDescription", "N/A")
                    })
                
                place_id = place.get("id")
                place_name = place.get("displayName", {}).get("text", "N/A")
                place_address = place.get("formattedAddress", "N/A")
                maps_url = f"https://www.google.com/maps/search/?api=1&query={requests.utils.quote(place_name + ' ' + place_address)}&query_place_id={place_id}"

                places.append({
                    "place_id": place_id,
                    "Nama Juice Buah": place_name,
                    "Rating": place.get("rating", "N/A"),
                    "Total Reviews": place.get("userRatingCount", "N/A"),
                    "Alamat": place_address,
                    "lat": loc.get("latitude"),
                    "lng": loc.get("longitude"),
                    "Ulasan": parsed_reviews,
                    "Foto": [],
                    "FotoSampul": None,
                    "maps_url": maps_url
                })
            
            print(f"[DEBUG] Page 1 loaded {len(places)} places. Next page token exists: {res_data.get('nextPageToken') is not None}")
            return jsonify({
                "success": True,
                "places": places,
                "next_page_token": res_data.get("nextPageToken"),
                "status": "OK"
            })
        else:
            err_msg = res_data.get('error', {}).get('message', 'No error details provided.')
            print(f"[DEBUG] Page 1 error: {err_msg}")
            return jsonify({"error": f"API Error: {response.status_code} - {err_msg}"}), 400

    except Exception as e:
        print(f"[DEBUG] Page 1 exception: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/search_next', methods=['POST'])
def search_next():
    data = request.json
    print(f"[DEBUG] Received data in search_next: {data}")
    next_page_token = data.get('next_page_token')
    api_key = GOOGLE_PLACES_API_KEY
    kueri = data.get('kueri')
    daerah = data.get('daerah')

    if not next_page_token:
        return jsonify({"error": "Next page token is required"}), 400

    if daerah:
        query = f"{kueri} {daerah}"
    else:
        query = kueri

    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "places.id,places.displayName,places.formattedAddress,places.rating,places.userRatingCount,places.location,places.reviews,nextPageToken"
    }
    payload = {
        "textQuery": query,
        "pageToken": next_page_token,
        "languageCode": "id"
    }

    try:
        print(f"[DEBUG] Calling Places (New) next page for query: {query}")
        response = requests.post(url, headers=headers, json=payload)
        print(f"[DEBUG] Places (New) next page response code: {response.status_code}")
        res_data = response.json()

        if response.status_code == 200:
            places = []
            for place in res_data.get("places", []):
                loc = place.get("location", {})
                raw_reviews = place.get("reviews", [])
                parsed_reviews = []
                for r in raw_reviews:
                    parsed_reviews.append({
                        "Author": r.get("authorAttribution", {}).get("displayName", "N/A"),
                        "Rating Ulasan": r.get("rating", "N/A"),
                        "Teks Ulasan": r.get("text", {}).get("text", "N/A"),
                        "Waktu Ulasan": r.get("relativePublishTimeDescription", "N/A")
                    })
                
                place_id = place.get("id")
                place_name = place.get("displayName", {}).get("text", "N/A")
                place_address = place.get("formattedAddress", "N/A")
                maps_url = f"https://www.google.com/maps/search/?api=1&query={requests.utils.quote(place_name + ' ' + place_address)}&query_place_id={place_id}"

                places.append({
                    "place_id": place_id,
                    "Nama Juice Buah": place_name,
                    "Rating": place.get("rating", "N/A"),
                    "Total Reviews": place.get("userRatingCount", "N/A"),
                    "Alamat": place_address,
                    "lat": loc.get("latitude"),
                    "lng": loc.get("longitude"),
                    "Ulasan": parsed_reviews,
                    "Foto": [],
                    "FotoSampul": None,
                    "maps_url": maps_url
                })
            
            print(f"[DEBUG] Next page loaded {len(places)} places. Next page token exists: {res_data.get('nextPageToken') is not None}")
            return jsonify({
                "success": True,
                "places": places,
                "next_page_token": res_data.get("nextPageToken"),
                "status": "OK"
            })
        else:
            err_msg = res_data.get('error', {}).get('message', 'No error details provided.')
            print(f"[DEBUG] Next page error: {err_msg}")
            return jsonify({
                "success": False,
                "error": f"API Error: {response.status_code} - {err_msg}",
                "status": "ERROR"
            })

    except Exception as e:
        print(f"[DEBUG] Next page exception: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/save_csv', methods=['POST'])
def save_csv():
    data = request.json
    places = data.get('places', [])
    query = data.get('query', 'query')

    if not places:
        return jsonify({"error": "No places to save"}), 400

    try:
        file_name = f"google_places_{slugify(query)}.csv"
        file_path = os.path.join(DATA_DIR, file_name)
        
        with open(file_path, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(["Nama Juice Buah", "Rating", "Total Reviews", "Alamat", "Latitude", "Longitude", "Place ID", "Google Maps Link"])
            for p in places:
                maps_url = p.get("maps_url") or f"https://www.google.com/maps/search/?api=1&query={requests.utils.quote(str(p.get('Nama Juice Buah', '')) + ' ' + str(p.get('Alamat', '')))}&query_place_id={p.get('place_id', '')}"
                writer.writerow([
                    p.get("Nama Juice Buah") or p.get("name"),
                    p.get("Rating") or p.get("rating"),
                    p.get("Total Reviews") or p.get("user_ratings_total"),
                    p.get("Alamat") or p.get("formatted_address"),
                    p.get("lat"),
                    p.get("lng"),
                    p.get("place_id"),
                    maps_url
                ])
        return jsonify({
            "success": True,
            "filename": file_name
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/reviews', methods=['POST'])
def fetch_reviews():
    data = request.json
    places = data.get('places', [])
    api_key = GOOGLE_PLACES_API_KEY
    query = data.get('query', 'query')
    language = data.get('language', 'id')

    if not places:
        return jsonify({"error": "No places selected"}), 400

    endpoint = "details/json"
    all_detailed_places = []
    
    try:
        for idx, place in enumerate(places):
            place_id = place.get("place_id")
            if not place_id:
                continue
                
            params = {
                "place_id": place_id,
                "key": api_key,
                "language": language,
                "fields": "name,rating,formatted_address,user_ratings_total,reviews"
            }
            
            response = requests.get(f"{BASE_URL}{endpoint}", params=params)
            res_data = response.json()
            
            if res_data["status"] == "OK":
                details = res_data["result"]
                combined_data = {
                    "place_id": place_id,
                    "Nama Juice Buah": details.get("name", "N/A"),
                    "Rating": details.get("rating", "N/A"),
                    "Total Reviews": details.get("user_ratings_total", "N/A"),
                    "Alamat": details.get("formatted_address", "N/A"),
                    "lat": place.get("lat"),
                    "lng": place.get("lng"),
                    "Ulasan": []
                }
                
                reviews = details.get("reviews", [])
                for r in reviews:
                    combined_data["Ulasan"].append({
                        "Author": r.get("author_name", "N/A"),
                        "Rating Ulasan": r.get("rating", "N/A"),
                        "Teks Ulasan": r.get("text", "N/A"),
                        "Waktu Ulasan": r.get("relative_time_description", "N/A")
                    })
                all_detailed_places.append(combined_data)
            else:
                # Fallback
                all_detailed_places.append({
                    "place_id": place_id,
                    "Nama Juice Buah": place.get("Nama Juice Buah") or place.get("name"),
                    "Rating": place.get("Rating") or place.get("rating"),
                    "Total Reviews": place.get("Total Reviews") or place.get("user_ratings_total"),
                    "Alamat": place.get("Alamat") or place.get("formatted_address"),
                    "lat": place.get("lat"),
                    "lng": place.get("lng"),
                    "Ulasan": []
                })
            
            # rate limit detail calls slightly to respect API limits
            time.sleep(0.5)

        query_slug = slugify(query)
        
        # Save CSV 1: Reviews summary
        summary_filename = f"google_places_reviews_summary_{query_slug}.csv"
        with open(os.path.join(DATA_DIR, summary_filename), 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(["Nama Juice Buah", "Rating", "Total Reviews", "Alamat", "Ulasan (Ringkasan)"])
            for p in all_detailed_places:
                summary_text = "; ".join([r["Teks Ulasan"] for r in p["Ulasan"]]) if p["Ulasan"] else "Tidak ada ulasan."
                writer.writerow([
                    p["Nama Juice Buah"],
                    p["Rating"],
                    p["Total Reviews"],
                    p["Alamat"],
                    summary_text
                ])

        # Save CSV 2: Individual reviews
        all_individual_reviews = []
        for p in all_detailed_places:
            for r in p["Ulasan"]:
                all_individual_reviews.append({
                    "Nama Juice Buah": p["Nama Juice Buah"],
                    "Rating Tempat": p["Rating"],
                    "Total Reviews Tempat": p["Total Reviews"],
                    "Alamat Tempat": p["Alamat"],
                    "Author Ulasan": r["Author"],
                    "Rating Ulasan": r["Rating Ulasan"],
                    "Teks Ulasan": r["Teks Ulasan"],
                    "Waktu Ulasan": r["Waktu Ulasan"]
                })
        
        individual_filename = f"google_places_individual_reviews_{query_slug}.csv"
        with open(os.path.join(DATA_DIR, individual_filename), 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(["Nama Juice Buah", "Rating Tempat", "Total Reviews Tempat", "Alamat Tempat", "Author Ulasan", "Rating Ulasan", "Teks Ulasan", "Waktu Ulasan"])
            for r in all_individual_reviews:
                writer.writerow([
                    r["Nama Juice Buah"],
                    r["Rating Tempat"],
                    r["Total Reviews Tempat"],
                    r["Alamat Tempat"],
                    r["Author Ulasan"],
                    r["Rating Ulasan"],
                    r["Teks Ulasan"],
                    r["Waktu Ulasan"]
                ])
        
        return jsonify({
            "success": True,
            "detailed_places": all_detailed_places,
            "summary_filename": summary_filename,
            "individual_filename": individual_filename
        })
        
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/single_place_reviews', methods=['POST'])
def fetch_single_place_reviews():
    data = request.json
    place_id = data.get('place_id')
    api_key = GOOGLE_PLACES_API_KEY
    language = data.get('language', 'id')

    if not place_id:
        return jsonify({"error": "place_id is required"}), 400

    endpoint = "details/json"
    params = {
        "place_id": place_id,
        "key": api_key,
        "language": language,
        "fields": "name,rating,formatted_address,user_ratings_total,reviews"
    }

    try:
        response = requests.get(f"{BASE_URL}{endpoint}", params=params)
        res_data = response.json()

        if res_data.get("status") == "OK":
            details = res_data.get("result", {})
            reviews = []
            for r in details.get("reviews", []):
                reviews.append({
                    "Author": r.get("author_name", "N/A"),
                    "Rating Ulasan": r.get("rating", "N/A"),
                    "Teks Ulasan": r.get("text", "N/A"),
                    "Waktu Ulasan": r.get("relative_time_description", "N/A")
                })

            return jsonify({
                "success": True,
                "reviews": reviews,
                "photos": []
            })
        else:
            err_msg = res_data.get("error_message") or res_data.get("status", "Error fetching details")
            return jsonify({"error": err_msg}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _extract_city_region(address_dict):
    if not address_dict:
        return ""
    for key in ("county", "city", "town", "municipality", "state_district", "city_district", "state"):
        val = address_dict.get(key)
        if val:
            return val
    return ""


@app.route('/api/geocode', methods=['GET'])
def geocode_address():
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify({"success": True, "results": []})

    results = []
    # Primary: OSM Nominatim (100% free, filtered to Indonesia)
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={
                "q": q,
                "format": "json",
                "addressdetails": 1,
                "countrycodes": "id",
                "limit": 6,
                "accept-language": "id",
            },
            headers=OSM_HEADERS,
            timeout=8,
        )
        if resp.status_code == 200:
            for item in resp.json():
                addr = item.get("address") or {}
                short_name = item.get("name") or item.get("display_name", "").split(",")[0]
                results.append({
                    "name": short_name,
                    "display_name": item.get("display_name", short_name),
                    "lat": float(item["lat"]),
                    "lng": float(item["lon"]),
                    "city_region": _extract_city_region(addr),
                })
    except Exception as e:
        print(f"[WARN] Nominatim geocode failed: {e}")

    # Fallback: Photon (Komoot OSM) if Nominatim returns empty or fails
    if not results:
        try:
            resp = requests.get(
                "https://photon.komoot.io/api/",
                params={"q": f"{q} Indonesia", "limit": 6},
                headers=OSM_HEADERS,
                timeout=8,
            )
            if resp.status_code == 200:
                for feat in resp.json().get("features", []):
                    props = feat.get("properties") or {}
                    coords = (feat.get("geometry") or {}).get("coordinates") or []
                    if len(coords) < 2:
                        continue
                    if props.get("countrycode") and props.get("countrycode").upper() != "ID":
                        continue
                    name = props.get("name") or props.get("street") or q
                    parts = [p for p in [name, props.get("street"), props.get("city") or props.get("county"), props.get("state")] if p]
                    results.append({
                        "name": name,
                        "display_name": ", ".join(dict.fromkeys(parts)),
                        "lat": float(coords[1]),
                        "lng": float(coords[0]),
                        "city_region": props.get("county") or props.get("city") or props.get("state") or "",
                    })
        except Exception as e:
            print(f"[WARN] Photon geocode fallback failed: {e}")

    return jsonify({"success": True, "results": results})


@app.route('/api/reverse_geocode', methods=['GET'])
def reverse_geocode():
    try:
        lat = float(request.args.get('lat'))
        lng = float(request.args.get('lng'))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid lat/lng"}), 400

    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={
                "lat": lat,
                "lon": lng,
                "format": "json",
                "addressdetails": 1,
                "accept-language": "id",
            },
            headers=OSM_HEADERS,
            timeout=8,
        )
        if resp.status_code == 200:
            data = resp.json()
            addr = data.get("address") or {}
            road = addr.get("road") or addr.get("neighbourhood") or addr.get("suburb") or addr.get("village")
            area = addr.get("suburb") or addr.get("village") or addr.get("city_district") or addr.get("county") or addr.get("city")
            short_parts = [p for p in [road, area] if p]
            short_name = ", ".join(dict.fromkeys(short_parts)) if short_parts else data.get("display_name", f"{lat:.5f}, {lng:.5f}")
            return jsonify({
                "success": True,
                "short_name": short_name,
                "display_name": data.get("display_name", short_name),
                "city_region": _extract_city_region(addr),
            })
    except Exception as e:
        print(f"[WARN] Reverse geocode error: {e}")

    return jsonify({
        "success": True,
        "short_name": f"{lat:.5f}, {lng:.5f}",
        "display_name": f"Koordinat {lat:.5f}, {lng:.5f}",
        "city_region": "",
    })


@app.route('/api/analyze_site', methods=['POST'])
def analyze_site():
    data = request.json or {}
    try:
        lat = float(data.get('lat'))
        lng = float(data.get('lng'))
    except (TypeError, ValueError):
        return jsonify({"error": "Koordinat lokasi (lat, lng) wajib valid."}), 400

    try:
        radius = int(data.get('radius', 1000))
    except (TypeError, ValueError):
        radius = 1000
    radius = max(200, min(3000, radius))
    force_refresh = bool(data.get('force_refresh', False))

    try:
        profiles = load_profiles(BASE_DIR)
        cached_places = None if force_refresh else SITE_CACHE.get(lat, lng, radius)

        if cached_places is not None:
            raw_places = cached_places
            is_cached = True
            api_calls_used = 0
            warnings = []
        else:
            raw_places, api_calls_used, warnings = fetch_nearby_places(
                lat, lng, radius, GOOGLE_PLACES_API_KEY, profiles
            )
            SITE_CACHE.set(lat, lng, radius, raw_places)
            is_cached = False

        analysis = compute_site_analysis(lat, lng, radius, raw_places, profiles)

        return jsonify({
            "success": True,
            "center": {"lat": lat, "lng": lng},
            "radius": radius,
            "dna": analysis["dna"],
            "recommendations": analysis["recommendations"],
            "landmarks": analysis["landmarks"],
            "existing_businesses": analysis["existing_businesses"],
            "meta": {
                "cached": is_cached,
                "api_calls_used": api_calls_used,
                "sku": "Nearby Search Pro",
                "total_landmarks": len(analysis["landmarks"]),
                "total_businesses": len(analysis["existing_businesses"]),
                "warnings": warnings,
            },
        })
    except Exception as e:
        print(f"[ERROR] analyze_site failed: {e}")
        return jsonify({"error": str(e)}), 500


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5001, debug=True)

