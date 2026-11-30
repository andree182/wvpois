#!/usr/bin/env python3
"""
Toolforge Wikivoyage Web Service API
Exposes endpoints for:
1. Keyword search (FTS5)
2. Geoposition search (nearest coordinates/radius)
3. Map bounding box query (bbox)
4. Wikidata search (nearest to a QID)
"""

import os
import re
import json
import math
import sqlite3
import unicodedata
from difflib import SequenceMatcher
from datetime import datetime, timezone
import requests
from flask import Flask, request, jsonify, send_from_directory, Response

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, 'listings.db')
STATUS_FILE = os.path.join(BASE_DIR, 'update_status.json')
SPARQL_USER_AGENT = "AndreeListingBrowserBot/2.0 (andree@andree.sk)"
FUZZY_MIN_SCORE = 0.65
FUZZY_CANDIDATE_LIMIT = 300

app = Flask(__name__)

def strip_diacritics(text):
    """Lowercase and strip diacritics for accent-insensitive comparison."""
    if not text:
        return ""
    return ''.join(
        c for c in unicodedata.normalize('NFKD', text)
        if not unicodedata.combining(c)
    ).lower()

def tokenize_query_part(part):
    """Split a query segment into safe FTS5 tokens."""
    return [t for t in re.findall(r'[\w]+', part, flags=re.UNICODE) if t]

def parse_search_query(query):
    """
    Parse search query with optional comma syntax matching search-wv.js:
    - "Eifel, Paris" -> name_tokens=['Eifel'], article_tokens=['Paris']
    - "Eiffel Paris" -> general_tokens=['Eiffel', 'Paris']
    """
    if ',' in query:
        left, right = query.split(',', 1)
        return {
            'scoped': True,
            'name_tokens': tokenize_query_part(left),
            'article_tokens': tokenize_query_part(right),
            'general_tokens': [],
        }
    return {
        'scoped': False,
        'name_tokens': [],
        'article_tokens': [],
        'general_tokens': tokenize_query_part(query),
    }

def build_fts_query(parsed, has_alt=True):
    """Build an FTS5 prefix MATCH expression from parsed tokens."""
    name_cols = "{name alt}" if has_alt else "name"
    parts = []
    if parsed['scoped']:
        for t in parsed['name_tokens']:
            parts.append(f'{name_cols} : "{t}"*')
        for t in parsed['article_tokens']:
            parts.append(f'article : "{t}"*')
    else:
        for t in parsed['general_tokens']:
            parts.append(f'"{t}"*')
    return " AND ".join(parts)

def build_trigram_query(parsed, has_alt=True):
    """Build a per-token FTS5 trigram query for typo-tolerant candidate retrieval."""
    name_cols = "{name alt}" if has_alt else "name"

    def token_trigram_expr(token):
        t_norm = strip_diacritics(token)
        if len(t_norm) < 3:
            return None
        tris = list(dict.fromkeys(f'"{t_norm[i:i+3]}"' for i in range(len(t_norm) - 2)))
        return f'({" OR ".join(tris)})'

    parts = []
    if parsed['scoped']:
        for t in parsed['name_tokens']:
            expr = token_trigram_expr(t)
            if expr:
                parts.append(f'{name_cols} : {expr}')
        for t in parsed['article_tokens']:
            expr = token_trigram_expr(t)
            if expr:
                parts.append(f'article : {expr}')
    else:
        for t in parsed['general_tokens']:
            expr = token_trigram_expr(t)
            if expr:
                parts.append(expr)
    return " AND ".join(parts)

def token_similarity(tok_norm, field_norm):
    """Compute Fuse-like fuzzy similarity (0..1) of a token against a normalized field."""
    if not tok_norm or not field_norm:
        return 0.0
    if tok_norm in field_norm:
        return 1.0
    words = re.findall(r'[\w]+', field_norm, flags=re.UNICODE)
    best = 0.0
    tlen = len(tok_norm)
    for w in words:
        ratio = SequenceMatcher(None, tok_norm, w).ratio()
        if ratio > best:
            best = ratio
        if len(w) > tlen + 1:
            prefix_ratio = SequenceMatcher(None, tok_norm, w[:tlen + 1]).ratio()
            if prefix_ratio > best:
                best = prefix_ratio
    return best

def score_fuzzy_candidate(row, parsed):
    """Return a relevance score >= FUZZY_MIN_SCORE if candidate matches, else None."""
    name_norm = strip_diacritics(row['name'])
    alt_norm = strip_diacritics(row['alt'])
    art_norm = strip_diacritics(row['article'])
    scores = []

    if parsed['scoped']:
        for t in parsed['name_tokens']:
            tn = strip_diacritics(t)
            s = max(token_similarity(tn, name_norm), token_similarity(tn, alt_norm))
            if s < FUZZY_MIN_SCORE:
                return None
            scores.append(s)
        for t in parsed['article_tokens']:
            tn = strip_diacritics(t)
            s = token_similarity(tn, art_norm)
            if s < FUZZY_MIN_SCORE:
                return None
            scores.append(s)
    else:
        for t in parsed['general_tokens']:
            tn = strip_diacritics(t)
            s = max(
                token_similarity(tn, name_norm),
                token_similarity(tn, alt_norm),
                token_similarity(tn, art_norm) * 0.95,
            )
            if s < FUZZY_MIN_SCORE:
                return None
            scores.append(s)

    if not scores:
        return None
    avg_score = sum(scores) / len(scores)
    if row['is_article'] == 1:
        avg_score += 0.05
    return avg_score

def get_schema_capabilities(cursor):
    """Detect optional schema features (alt in FTS, trigram table, image column)."""
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='listings_trigram'")
    has_trigram = cursor.fetchone() is not None
    cursor.execute("PRAGMA table_info(listings_fts)")
    fts_cols = {r[1] for r in cursor.fetchall()}
    has_alt = 'alt' in fts_cols
    cursor.execute("PRAGMA table_info(listings)")
    listing_cols = {r[1] for r in cursor.fetchall()}
    has_image = 'image' in listing_cols
    return has_alt, has_trigram, has_image

def attach_article_images(cursor, results, has_image):
    """Attach parent article's P18 image as 'article_image' on each result."""
    if not results:
        return
    if not has_image:
        for r in results:
            r.setdefault('image', None)
            r['article_image'] = None
        return

    articles = sorted({r['article'] for r in results if r.get('article')})
    art_img_map = {}
    if articles:
        placeholders = ','.join(['?'] * len(articles))
        cursor.execute(
            f"SELECT name, image FROM listings WHERE is_article = 1 AND image IS NOT NULL AND name IN ({placeholders})",
            articles,
        )
        for row in cursor.fetchall():
            art_img_map[row['name']] = row['image']

    for r in results:
        r['article_image'] = art_img_map.get(r.get('article'))

def starts_with_word(text_norm, prefix_norm):
    """True if text_norm starts with prefix_norm followed by end-of-string or a non-word char."""
    if not text_norm.startswith(prefix_norm):
        return False
    return len(text_norm) == len(prefix_norm) or not text_norm[len(prefix_norm)].isalnum()

def contains_whole_word(text_norm, phrase_norm):
    """True if phrase_norm appears at word boundaries inside text_norm."""
    return re.search(r'(?<!\w)' + re.escape(phrase_norm) + r'(?!\w)', text_norm) is not None

def stage1_sort_key(row, parsed, raw_query_norm, bm25_score):
    """
    Deterministic ranking for Stage 1 (exact/prefix FTS5) results:
    1. Articles above listings
    2. Exact match > whole-word prefix (Paris (Texas)) > whole-word anywhere > mid-word prefix (Parish) > other
    3. For scoped queries ("name, article"), exact/whole-word article match first
    4. Shorter name, then BM25 score
    """
    name_norm = strip_diacritics(row['name'])
    alt_norm = strip_diacritics(row['alt'])
    art_norm = strip_diacritics(row['article'])

    if parsed['scoped']:
        target_name = ' '.join(strip_diacritics(t) for t in parsed['name_tokens'])
        target_art = ' '.join(strip_diacritics(t) for t in parsed['article_tokens'])
    else:
        target_name = raw_query_norm
        target_art = ''

    if target_name and name_norm == target_name:
        name_tier = 0
    elif target_name and alt_norm == target_name:
        name_tier = 1
    elif target_name and starts_with_word(name_norm, target_name):
        name_tier = 2
    elif target_name and starts_with_word(alt_norm, target_name):
        name_tier = 3
    elif target_name and contains_whole_word(name_norm, target_name):
        name_tier = 4
    elif target_name and (name_norm.startswith(target_name) or alt_norm.startswith(target_name)):
        name_tier = 5
    else:
        name_tier = 6

    if target_art:
        if art_norm == target_art:
            art_tier = 0
        elif starts_with_word(art_norm, target_art):
            art_tier = 1
        elif contains_whole_word(art_norm, target_art):
            art_tier = 2
        else:
            art_tier = 3
    else:
        art_tier = 0

    return (
        0 if row['is_article'] == 1 else 1,
        name_tier,
        art_tier,
        len(name_norm),
        bm25_score,
    )

def execute_text_search(cursor, query, limit, bbox=None):
    """
    Two-stage search:
    1. Fast FTS5 prefix search (exact/article matches strictly above listings).
    2. Fuzzy trigram fallback + SequenceMatcher reranking (always below Stage 1).
    """
    parsed = parse_search_query(query)
    has_alt, has_trigram, has_image = get_schema_capabilities(cursor)
    fts_query = build_fts_query(parsed, has_alt=has_alt)
    if not fts_query:
        return []

    img_col = ", l.image" if has_image else ""
    bm25_expr = "bm25(listings_fts, 10.0, 5.0, 2.0)" if has_alt else "bm25(listings_fts, 10.0, 2.0)"
    bbox_sql = ""
    bbox_params = ()
    if bbox is not None:
        bbox_sql = " AND l.lat BETWEEN ? AND ? AND l.long BETWEEN ? AND ?"
        bbox_params = bbox

    raw_query_norm = ' '.join(strip_diacritics(t) for t in tokenize_query_part(query))
    exact_target = (
        ' '.join(parsed['name_tokens']).lower()
        if parsed['scoped'] and parsed['name_tokens']
        else ' '.join(parsed['general_tokens']).lower()
    )

    # Stage 1: Exact/prefix FTS5 search — prioritize exact name & articles in SQL
    stage1_pool = max(limit * 5, 250)
    cursor.execute(f"""
        SELECT l.id, l.article, l.name, l.is_article, l.tid, l.lat, l.long, l.wd, l.alt{img_col},
               {bm25_expr} AS _bm25
        FROM listings l
        JOIN listings_fts f ON l.id = f.rowid
        WHERE listings_fts MATCH ?{bbox_sql}
        ORDER BY
            l.is_article DESC,
            CASE WHEN lower(l.name) = ? THEN 0 ELSE 1 END,
            _bm25
        LIMIT ?
    """, (fts_query, *bbox_params, exact_target, stage1_pool))

    stage1_rows = cursor.fetchall()
    ranked_stage1 = []
    for r in stage1_rows:
        item = dict(r)
        bm25_val = item.pop('_bm25')
        ranked_stage1.append((stage1_sort_key(item, parsed, raw_query_norm, bm25_val), item))
    ranked_stage1.sort(key=lambda x: x[0])

    stage1_limit = limit if bbox is None else stage1_pool
    results = [item for _, item in ranked_stage1[:stage1_limit]]

    # Stage 2: Typo-tolerant trigram fallback (always ranked below Stage 1)
    if has_trigram and len(results) < limit:
        tri_query = build_trigram_query(parsed, has_alt=has_alt)
        if tri_query:
            seen_ids = {r['id'] for r in results}
            tri_bm25 = "bm25(listings_trigram, 10.0, 5.0, 2.0)" if has_alt else "bm25(listings_trigram, 10.0, 2.0)"
            cursor.execute(f"""
                SELECT l.id, l.article, l.name, l.is_article, l.tid, l.lat, l.long, l.wd, l.alt{img_col}
                FROM listings l
                JOIN listings_trigram f ON l.id = f.rowid
                WHERE listings_trigram MATCH ?{bbox_sql}
                ORDER BY {tri_bm25}
                LIMIT ?
            """, (tri_query, *bbox_params, FUZZY_CANDIDATE_LIMIT))

            scored = []
            for r in cursor.fetchall():
                if r['id'] in seen_ids:
                    continue
                s = score_fuzzy_candidate(r, parsed)
                if s is not None:
                    item = dict(r)
                    scored.append((-round(s, 2), 0 if item['is_article'] == 1 else 1, len(item['name']), item))
            scored.sort(key=lambda x: (x[0], x[1], x[2]))
            needed = (limit - len(results)) if bbox is None else FUZZY_CANDIDATE_LIMIT
            results.extend(item for _, _, _, item in scored[:needed])

    return results

def get_db_connection():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

def get_bounding_box(lat, lon, radius_km):
    # 1 degree of latitude is ~111 km
    lat_delta = radius_km / 111.0
    lat_min = lat - lat_delta
    lat_max = lat + lat_delta
    
    # 1 degree of longitude is ~111 * cos(lat) km
    cos_lat = math.cos(math.radians(lat))
    if cos_lat > 0.0:
        lon_delta = radius_km / (111.0 * cos_lat)
    else:
        lon_delta = 360.0
        
    lon_min = lon - lon_delta
    lon_max = lon + lon_delta
    
    return lat_min, lat_max, lon_min, lon_max

def haversine_distance(lat1, lon1, lat2, lon2):
    R = 6371.0  # Earth radius in km
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon / 2) ** 2)
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c

def fetch_wikidata_coords(qid):
    """Retrieve coordinates of a Wikidata item (database lookup with SPARQL fallback)."""
    # 1. Local Database lookup
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT lat, long, name FROM listings WHERE wd = ? AND lat IS NOT NULL LIMIT 1", (qid,))
        row = cursor.fetchone()
        conn.close()
        if row:
            return float(row['lat']), float(row['long']), row['name']
    except Exception:
        pass

    # 2. SPARQL Lookup fallback
    endpoint_url = "https://query.wikidata.org/sparql"
    query = f"""
    SELECT ?coords ?label WHERE {{
      wd:{qid} wdt:P625 ?coords .
      OPTIONAL {{
        wd:{qid} rdfs:label ?label .
        FILTER (lang(?label) = "en")
      }}
    }}
    LIMIT 1
    """
    headers = {'User-Agent': SPARQL_USER_AGENT, 'Accept': 'application/sparql-results+json'}
    try:
        response = requests.get(endpoint_url, params={'query': query}, headers=headers, timeout=5)
        response.raise_for_status()
        data = response.json()
        results = data['results']['bindings']
        if results:
            point_str = results[0]['coords']['value']
            label = results[0].get('label', {}).get('value', qid)
            match = re.search(r"Point\(([-\d.]+) ([-\d.]+)\)", point_str)
            if match:
                # WKT format is Point(Longitude Latitude)
                return float(match.group(2)), float(match.group(1)), label
    except Exception:
        pass
    return None

@app.after_request
def add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type,Authorization'
    response.headers['Access-Control-Allow-Methods'] = 'GET,OPTIONS'
    return response

def read_update_status():
    """Read update_status.json written by update_db.py, if present."""
    if not os.path.exists(STATUS_FILE):
        return None
    try:
        with open(STATUS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None

@app.route('/', methods=['GET'])
def index():
    """Serve the interactive web client mockup."""
    return send_from_directory(BASE_DIR, 'test.html')

@app.route('/grid', methods=['GET'])
def grid_view():
    """Serve the 4:3 picture matrix mockup."""
    return send_from_directory(BASE_DIR, 'grid.html')

@app.route('/search-wv-client.js', methods=['GET'])
def client_js():
    """Serve the MediaWiki gadget client script."""
    return send_from_directory(BASE_DIR, 'search-wv-client.js')

@app.route('/api', methods=['GET'])
@app.route('/api/', methods=['GET'])
def api_docs():
    """Serve README.md as plain text."""
    readme_path = os.path.join(BASE_DIR, 'README.md')
    if not os.path.exists(readme_path):
        return jsonify({'error': 'README.md not found'}), 404

    with open(readme_path, 'r', encoding='utf-8') as f:
        return Response(f.read(), mimetype='text/plain; charset=utf-8')

@app.route('/api/status', methods=['GET'])
def status():
    """Status check endpoint including database stats and updater progress."""
    update_info = read_update_status()

    if not os.path.exists(DB_FILE):
        payload = {'status': 'error', 'message': 'Database not initialized.'}
        if update_info is not None:
            payload['update'] = update_info
        return jsonify(payload), 503
        
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM listings")
        count = cursor.fetchone()[0]
        conn.close()
        db_mtime = datetime.fromtimestamp(os.path.getmtime(DB_FILE), tz=timezone.utc).isoformat()
        payload = {
            'status': 'ok',
            'listings_count': count,
            'db_updated_at': db_mtime,
        }
        if update_info is not None:
            payload['update'] = update_info
        return jsonify(payload)
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/search', methods=['GET'])
def search():
    """
    Search API.
    Supports keyword search (q), spatial search (lat, lon, radius), 
    or a combination of both.
    Also supports searching near a Wikidata QID (near_wd).
    """
    if not os.path.exists(DB_FILE):
        return jsonify({'error': 'Database file not found'}), 503

    # Parse query parameters
    query = request.args.get('q', '').strip()
    near_wd = request.args.get('near_wd', '').strip()
    lat_str = request.args.get('lat', '').strip()
    lon_str = request.args.get('lon', '').strip()
    radius_val = request.args.get('radius', '10')  # in km
    limit_val = request.args.get('limit', '50')
    
    try:
        radius = float(radius_val)
        limit = int(limit_val)
    except ValueError:
        return jsonify({'error': 'Invalid format for radius or limit'}), 400

    # Determine center coordinates
    center_lat = None
    center_lon = None
    center_name = None

    if near_wd:
        wd_res = fetch_wikidata_coords(near_wd)
        if wd_res:
            center_lat, center_lon, center_name = wd_res
        else:
            return jsonify({'error': f'Could not resolve coordinates for Wikidata ID: {near_wd}'}), 404
    elif lat_str and lon_str:
        try:
            center_lat = float(lat_str)
            center_lon = float(lon_str)
        except ValueError:
            return jsonify({'error': 'Invalid format for lat or lon'}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    _, _, has_image = get_schema_capabilities(cursor)
    img_col = ", image" if has_image else ""
    
    results = []

    # Case 1: Pure Geo Search (nearest listings, sorted by distance)
    if not query and center_lat is not None and center_lon is not None:
        lat_min, lat_max, lon_min, lon_max = get_bounding_box(center_lat, center_lon, radius)
        
        cursor.execute(f"""
            SELECT id, article, name, is_article, tid, lat, long, wd, alt{img_col}
            FROM listings 
            WHERE lat BETWEEN ? AND ? 
              AND long BETWEEN ? AND ?
        """, (lat_min, lat_max, lon_min, lon_max))
        
        rows = cursor.fetchall()
        for r in rows:
            dist = haversine_distance(center_lat, center_lon, r['lat'], r['long'])
            if dist <= radius:
                item = dict(r)
                item['distance_km'] = round(dist, 3)
                results.append(item)
                
        results.sort(key=lambda x: x['distance_km'])
        results = results[:limit]

    # Case 2: Pure Text Search (FTS5 + fuzzy trigram fallback)
    elif query and (center_lat is None or center_lon is None):
        results = execute_text_search(cursor, query, limit)

    # Case 3: Combined Text and Geo Search
    elif query and center_lat is not None and center_lon is not None:
        lat_min, lat_max, lon_min, lon_max = get_bounding_box(center_lat, center_lon, radius)
        rows = execute_text_search(cursor, query, limit, bbox=(lat_min, lat_max, lon_min, lon_max))
        for item in rows:
            dist = haversine_distance(center_lat, center_lon, item['lat'], item['long'])
            if dist <= radius:
                item['distance_km'] = round(dist, 3)
                results.append(item)
                
        results.sort(key=lambda x: x['distance_km'])
        results = results[:limit]
        
    else:
        # Invalid search arguments
        conn.close()
        return jsonify({'error': 'Specify query parameter (q), coordinates (lat, lon), or Wikidata ID (near_wd)'}), 400
        
    attach_article_images(cursor, results, has_image)
    conn.close()

    response_payload = {
        'results': results
    }
    if center_lat is not None and center_lon is not None:
        response_payload['center'] = {
            'lat': center_lat,
            'lon': center_lon,
            'name': center_name
        }
        
    return jsonify(response_payload)

@app.route('/api/bbox', methods=['GET'])
def bbox():
    """
    Bounding Box API for map views.
    Returns listings falling inside a map window.
    """
    if not os.path.exists(DB_FILE):
        return jsonify({'error': 'Database file not found'}), 503

    try:
        lat_min = float(request.args.get('lat_min'))
        lat_max = float(request.args.get('lat_max'))
        lon_min = float(request.args.get('lon_min'))
        lon_max = float(request.args.get('lon_max'))
        limit = int(request.args.get('limit', '200'))
        zoom = int(request.args.get('zoom', '14'))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid float/int boundaries or zoom level'}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    _, _, has_image = get_schema_capabilities(cursor)
    img_col = ", image" if has_image else ""
    
    # Matching original client logic:
    # If zoomed out (zoom < 9), only return articles (main destinations)
    if zoom < 9:
        query = f"""
            SELECT id, article, name, is_article, tid, lat, long, wd, alt{img_col}
            FROM listings 
            WHERE lat BETWEEN ? AND ? 
              AND long BETWEEN ? AND ? 
              AND is_article = 1
            LIMIT ?
        """
    else:
        query = f"""
            SELECT id, article, name, is_article, tid, lat, long, wd, alt{img_col}
            FROM listings 
            WHERE lat BETWEEN ? AND ? 
              AND long BETWEEN ? AND ?
            LIMIT ?
        """
        
    cursor.execute(query, (lat_min, lat_max, lon_min, lon_max, limit))
    results = [dict(r) for r in cursor.fetchall()]
    attach_article_images(cursor, results, has_image)
    conn.close()
    
    return jsonify({'results': results})

if __name__ == '__main__':
    # Running locally
    app.run(host='0.0.0.0', port=8000, debug=True)
