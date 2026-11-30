#!/usr/bin/env python3
"""
Toolforge Wikivoyage Database Updater
Streams the enwikivoyage XML dump, extracts articles and listing templates,
enriches them with Wikidata properties (from replica DB and SPARQL),
and builds a search-indexed SQLite database.
"""

import os
import sys
import bz2
import glob
import json
import shutil
import sqlite3
import tempfile
import math
import time
import re
from datetime import datetime, timezone
import requests
import xml.etree.ElementTree as ET
import mwparserfromhell

# --- CONFIGURATION ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, 'listings.db')
DB_TMP_FILE = os.path.join(tempfile.gettempdir(), f'wvpois_listings_{os.getpid()}.db.tmp')
DB_STAGING_FILE = os.path.join(BASE_DIR, 'listings.db.new')
STATUS_FILE = os.path.join(BASE_DIR, 'update_status.json')
TARGET_TEMPLATES = ['listing', 'marker', 'see', 'do', 'go', 'city']
TARGET_ARGS = {'name': 'n', 'wikidata': 'wd', 'lat': 'lat', 'long': 'long', 'alt': 'alt'}
SPARQL_USER_AGENT = "AndreeListingBrowserBot/2.0 (andree@andree.sk)"
SPARQL_BATCH_SIZE = 500
REPLICA_BATCH_SIZE = 2000

_RUN_STARTED_AT = None

def write_status(state, stage, detail=""):
    """Atomically write current updater progress to update_status.json."""
    now = datetime.now(timezone.utc).isoformat()
    payload = {
        'state': state,
        'stage': stage,
        'detail': detail,
        'started_at': _RUN_STARTED_AT or now,
        'updated_at': now,
    }
    tmp_path = STATUS_FILE + '.tmp'
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(payload, f)
        os.replace(tmp_path, STATUS_FILE)
    except OSError:
        pass

def locate_latest_dump():
    """Locate the latest Wikivoyage XML articles dump on Toolforge."""
    dump_dir = '/public/dumps/public/enwikivoyage/latest/'
    if not os.path.exists(dump_dir):
        # Fallback for local testing
        dump_dir = './'
        
    pattern = os.path.join(dump_dir, 'enwikivoyage-*-pages-articles-multistream.xml.bz2')
    files = glob.glob(pattern)
    if not files:
        pattern_fallback = os.path.join(dump_dir, 'enwikivoyage-latest-pages-articles-multistream.xml.bz2')
        if os.path.exists(pattern_fallback):
            return pattern_fallback
        # Look in current directory as well
        local_files = glob.glob('enwikivoyage-*.xml.bz2')
        if local_files:
            return max(local_files, key=os.path.getmtime)
        raise FileNotFoundError(f"Could not find Wikivoyage articles bz2 dump file in {dump_dir} or current directory.")
    
    return max(files, key=os.path.getmtime)

def fetch_article_metadata():
    """
    Connect to the enwikivoyage database replica on Toolforge
    and fetch QIDs and coordinates for all articles in Namespace 0.
    """
    metadata = {}
    try:
        import toolforge
        print("Connecting to enwikivoyage replica database...")
        conn = toolforge.connect("enwikivoyage")
        with conn.cursor() as cur:
            query = """
            SELECT page.page_title, pp.pp_value, gt.gt_lat, gt.gt_lon
            FROM page
            LEFT JOIN page_props pp ON page.page_id = pp.pp_page AND pp.pp_propname = 'wikibase_item'
            LEFT JOIN geo_tags gt ON page.page_id = gt.gt_page_id AND gt.gt_primary = 1
            WHERE page.page_namespace = 0
              AND (pp.pp_value IS NOT NULL OR gt.gt_lat IS NOT NULL);
            """
            cur.execute(query)
            for row in cur.fetchall():
                title = row[0].decode('utf-8').replace('_', ' ')
                qid = row[1].decode('utf-8') if row[1] else None
                lat = float(row[2]) if row[2] is not None else None
                lon = float(row[3]) if row[3] is not None else None
                metadata[title] = {'wd': qid, 'lat': lat, 'long': lon}
        conn.close()
        print(f"Fetched metadata for {len(metadata)} articles from replica database.")
    except Exception as e:
        print(f"Warning: Failed to fetch metadata from replica database ({e}). Proceeding without replicas.")
    return metadata

def get_clean_value(template, param_name):
    if not template.has(param_name):
        return None
    val = template.get(param_name).value
    return val.strip_code().strip()

def process_page_text(title, text, article_metadata):
    """Parses article page wikitext, yielding article and listing records."""
    try:
        wikicode = mwparserfromhell.parse(text)
    except Exception:
        return

    # 1. Look for breadcrumb (isPartOf)
    group_name = None
    for template in wikicode.filter_templates():
        if template.name.matches("isPartOf"):
            group_name = get_clean_value(template, "1")
            break

    # 2. Extract article coordinates and wikidata ID (preferring replica database if available)
    article_lat = None
    article_long = None
    article_wd = None
    
    # Try replica metadata first
    if title in article_metadata:
        article_wd = article_metadata[title].get('wd')
        article_lat = article_metadata[title].get('lat')
        article_long = article_metadata[title].get('long')

    # Fallback/override from wikitext templates
    for template in wikicode.filter_templates():
        t_name = str(template.name).strip().lower()
        if t_name == "geo" and (article_lat is None or article_long is None):
            lat = get_clean_value(template, "1")
            lon = get_clean_value(template, "2")
            if lat and lon:
                try:
                    article_lat = float(lat)
                    article_long = float(lon)
                except ValueError:
                    pass
                break

    yield {
        'article': group_name or "",
        'name': title,
        'is_article': 1,
        'tid': None,
        'lat': article_lat,
        'long': article_long,
        'wd': article_wd,
        'alt': None
    }

    # 3. Extract listings (see/do/listing etc.)
    for template in wikicode.filter_templates():
        t_name = str(template.name).strip().lower()
        if t_name in TARGET_TEMPLATES:
            tid = TARGET_TEMPLATES.index(t_name)
            typ = get_clean_value(template, "type")
            if typ and typ in TARGET_TEMPLATES:
                tid = TARGET_TEMPLATES.index(typ)

            entry = {
                'article': title,
                'is_article': 0,
                'tid': tid,
                'lat': None,
                'long': None,
                'wd': None,
                'alt': None,
                'name': None
            }

            has_data = False
            for arg, db_field in TARGET_ARGS.items():
                val = get_clean_value(template, arg)
                if val:
                    if db_field in ('lat', 'long'):
                        try:
                            entry[db_field] = float(val)
                        except ValueError:
                            pass
                    else:
                        entry[db_field] = val
                    has_data = True

            if has_data and entry.get('n'):
                entry['name'] = entry.pop('n')
                yield entry

def stream_pages(xml_file_path, article_metadata):
    """Generator that streams page entries out of the compressed XML dump."""
    ns = '{http://www.mediawiki.org/xml/export-0.11/}'
    
    print(f"Opening dump file: {xml_file_path}")
    with bz2.BZ2File(xml_file_path, 'rb') as f:
        context = ET.iterparse(f, events=('start', 'end'))
        context = iter(context)
        event, root = next(context)
        
        current_page = {}
        processed_count = 0
        
        for event, elem in context:
            if event == 'end':
                if elem.tag == f'{ns}title':
                    current_page['title'] = elem.text
                elif elem.tag == f'{ns}text':
                    current_page['text'] = elem.text
                elif elem.tag == f'{ns}page':
                    title = current_page.get('title')
                    text = current_page.get('text')
                    
                    if title and text and ':' not in title:
                        if len(text) < 500 and '#redirect' in text.lower():
                            pass
                        elif '{{disamb}}' in text:
                            pass
                        else:
                            processed_count += 1
                            if processed_count % 1000 == 0:
                                print(f"Processed {processed_count} pages...", end='\r', flush=True)
                                write_status('running', 'parsing_xml', f'Processed {processed_count} pages')
                            yield from process_page_text(title, text, article_metadata)
                            
                    current_page = {}
                    root.clear()
        print(f"\nFinished parsing. Total pages processed: {processed_count}")

def fetch_coords_from_replica(qids):
    """Query Toolforge's wikidatawiki SQL replica (geo_tags) for QID coordinates."""
    valid_qids = [q for q in qids if q.startswith('Q')]
    if not valid_qids:
        return {}
    try:
        import toolforge
    except ImportError:
        return None

    mapping = {}
    try:
        print(f"Connecting to wikidatawiki replica for {len(valid_qids)} QIDs...")
        conn = toolforge.connect("wikidatawiki")
        total_batches = math.ceil(len(valid_qids) / REPLICA_BATCH_SIZE)
        with conn.cursor() as cur:
            for i in range(0, len(valid_qids), REPLICA_BATCH_SIZE):
                batch = valid_qids[i : i + REPLICA_BATCH_SIZE]
                batch_num = i // REPLICA_BATCH_SIZE + 1
                write_status(
                    'running',
                    'resolving_coords',
                    f'Replica batch {batch_num}/{total_batches} ({min(i + len(batch), len(valid_qids))}/{len(valid_qids)} QIDs)',
                )
                placeholders = ','.join(['%s'] * len(batch))
                query = f"""
                    SELECT p.page_title, g.gt_lat, g.gt_lon
                    FROM page p
                    JOIN geo_tags g ON p.page_id = g.gt_page_id
                    WHERE p.page_namespace = 0
                      AND g.gt_primary = 1
                      AND p.page_title IN ({placeholders})
                """
                cur.execute(query, batch)
                for row in cur.fetchall():
                    qid = row[0].decode('utf-8') if isinstance(row[0], bytes) else row[0]
                    if row[1] is not None and row[2] is not None:
                        mapping[qid] = {
                            'lat': float(row[1]),
                            'long': float(row[2]),
                        }
        conn.close()
        print(f"Resolved {len(mapping)} QID coordinates from wikidatawiki replica.")
        return mapping
    except Exception as e:
        print(f"Warning: wikidatawiki replica lookup failed ({e}). Falling back to SPARQL.")
        return None

def fetch_images_from_replica(qids):
    """Query Toolforge's wikidatawiki SQL replica (page_props.page_image_free) for P18 images."""
    valid_qids = [q for q in qids if q and q.startswith('Q')]
    if not valid_qids:
        return {}
    try:
        import toolforge
    except ImportError:
        return None

    mapping = {}
    try:
        print(f"Fetching P18 images from wikidatawiki replica for {len(valid_qids)} QIDs...")
        conn = toolforge.connect("wikidatawiki")
        total_batches = math.ceil(len(valid_qids) / REPLICA_BATCH_SIZE)
        with conn.cursor() as cur:
            for i in range(0, len(valid_qids), REPLICA_BATCH_SIZE):
                batch = valid_qids[i : i + REPLICA_BATCH_SIZE]
                batch_num = i // REPLICA_BATCH_SIZE + 1
                write_status(
                    'running',
                    'resolving_images',
                    f'Replica image batch {batch_num}/{total_batches} ({min(i + len(batch), len(valid_qids))}/{len(valid_qids)} QIDs)',
                )
                placeholders = ','.join(['%s'] * len(batch))
                query = f"""
                    SELECT p.page_title, pp.pp_value
                    FROM page p
                    JOIN page_props pp ON p.page_id = pp.pp_page
                    WHERE p.page_namespace = 0
                      AND pp.pp_propname = 'page_image_free'
                      AND p.page_title IN ({placeholders})
                """
                cur.execute(query, batch)
                for row in cur.fetchall():
                    qid = row[0].decode('utf-8') if isinstance(row[0], bytes) else row[0]
                    img = row[1].decode('utf-8') if isinstance(row[1], bytes) else row[1]
                    if img:
                        mapping[qid] = img
        conn.close()
        print(f"Resolved {len(mapping)} P18 images from wikidatawiki replica.")
        return mapping
    except Exception as e:
        print(f"Warning: wikidatawiki replica image lookup failed ({e}).")
        return None

def resolve_images(conn):
    """Populate listings.image from wikidatawiki page_image_free (P18)."""
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT wd FROM listings WHERE wd IS NOT NULL")
    all_qids = [row[0] for row in cursor.fetchall()]
    if not all_qids:
        return

    image_map = fetch_images_from_replica(all_qids)
    if not image_map:
        return

    write_status('running', 'updating_images', f'Applying {len(image_map)} P18 images')
    update_count = 0
    for qid, img in image_map.items():
        cursor.execute("UPDATE listings SET image = ? WHERE wd = ?", (img, qid))
        update_count += cursor.rowcount
    conn.commit()
    print(f"Updated {update_count} listings with P18 images.")

def fetch_coords_by_qids(qids):
    """Query Wikidata SPARQL for coordinates (P625) of specific QIDs."""
    endpoint_url = "https://query.wikidata.org/sparql"
    formatted_qids = ' '.join([f'wd:{q}' for q in qids if q.startswith('Q')])
    if not formatted_qids:
        return {}

    query = f"""
    SELECT ?item ?coords WHERE {{
      VALUES ?item {{ {formatted_qids} }}
      ?item wdt:P625 ?coords .
    }}
    """
    headers = {'User-Agent': SPARQL_USER_AGENT, 'Accept': 'application/sparql-results+json'}

    try:
        response = requests.post(endpoint_url, data={'query': query}, headers=headers, timeout=30)
        response.raise_for_status()
        data = response.json()
        
        mapping = {}
        for result in data['results']['bindings']:
            qid = result['item']['value'].split('/')[-1]
            point_str = result['coords']['value']
            
            match = re.search(r"Point\(([-\d.]+) ([-\d.]+)\)", point_str)
            if match:
                # WKT format is Point(Longitude Latitude)
                mapping[qid] = {
                    'long': float(match.group(1)),
                    'lat': float(match.group(2))
                }
        return mapping
    except Exception as e:
        print(f"\nSPARQL Coord Error: {e}")
        return {}

def resolve_missing_coordinates(conn):
    """Finds listings that have a Wikidata QID but lack lat/long, and fetches them."""
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT wd FROM listings WHERE wd IS NOT NULL AND (lat IS NULL OR long IS NULL)")
    missing_qids = [row[0] for row in cursor.fetchall()]
    
    if not missing_qids:
        print("No missing coordinates to resolve.")
        return

    # Prefer local Toolforge wikidatawiki SQL replica; fall back to SPARQL for local runs
    coord_map = fetch_coords_from_replica(missing_qids)
    if coord_map is None:
        print(f"Resolving coordinates for {len(missing_qids)} QIDs via Wikidata SPARQL...")
        coord_map = {}
        total_batches = math.ceil(len(missing_qids) / SPARQL_BATCH_SIZE)
        
        for i in range(0, len(missing_qids), SPARQL_BATCH_SIZE):
            batch = missing_qids[i : i + SPARQL_BATCH_SIZE]
            batch_num = i // SPARQL_BATCH_SIZE + 1
            print(f"Fetching batch {batch_num}/{total_batches} ({len(batch)} items)...")
            write_status(
                'running',
                'resolving_coords',
                f'SPARQL batch {batch_num}/{total_batches} ({min(i + len(batch), len(missing_qids))}/{len(missing_qids)} QIDs)',
            )
            results = fetch_coords_by_qids(batch)
            coord_map.update(results)
            time.sleep(0.5) # rate limit politeness
        
    print(f"Updating database with {len(coord_map)} fetched coordinates...")
    write_status('running', 'updating_coords', f'Applying {len(coord_map)} resolved coordinates')
    update_count = 0
    for qid, coords in coord_map.items():
        cursor.execute(
            "UPDATE listings SET lat = ?, long = ? WHERE wd = ? AND (lat IS NULL OR long IS NULL)",
            (coords['lat'], coords['long'], qid)
        )
        update_count += cursor.rowcount
        
    conn.commit()
    print(f"Updated {update_count} listings with coordinates from Wikidata.")

def main():
    global _RUN_STARTED_AT
    start_time = time.time()
    _RUN_STARTED_AT = datetime.now(timezone.utc).isoformat()
    write_status('running', 'locating_dump', 'Locating latest XML dump')
    
    # 1. Locate Dump
    try:
        dump_path = locate_latest_dump()
    except FileNotFoundError as e:
        write_status('error', 'locating_dump', str(e))
        print(e)
        sys.exit(1)
        
    # 2. Fetch Replica Metadata
    write_status('running', 'fetching_replica_metadata', 'Querying enwikivoyage replica DB')
    article_metadata = fetch_article_metadata()
    
    # 3. Initialize SQLite Database
    if os.path.exists(DB_TMP_FILE):
        os.remove(DB_TMP_FILE)
        
    conn = sqlite3.connect(DB_TMP_FILE)
    cursor = conn.cursor()
    
    cursor.execute("""
    CREATE TABLE listings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        article TEXT NOT NULL,
        name TEXT NOT NULL,
        is_article INTEGER NOT NULL,
        tid INTEGER,
        lat REAL,
        long REAL,
        wd TEXT,
        alt TEXT,
        image TEXT
    );
    """)
    
    # 4. Stream XML and insert records
    print("Parsing XML and importing listings...")
    write_status('running', 'parsing_xml', f'Opening {os.path.basename(dump_path)}')
    batch = []
    insert_query = """
    INSERT INTO listings (article, name, is_article, tid, lat, long, wd, alt)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    
    for record in stream_pages(dump_path, article_metadata):
        batch.append((
            record['article'],
            record['name'],
            record['is_article'],
            record['tid'],
            record['lat'],
            record['long'],
            record['wd'],
            record['alt']
        ))
        
        if len(batch) >= 5000:
            cursor.executemany(insert_query, batch)
            conn.commit()
            batch = []
            
    if batch:
        cursor.executemany(insert_query, batch)
        conn.commit()
        
    # 5. Index wd before resolving missing coords so UPDATE ... WHERE wd = ? is fast
    cursor.execute("CREATE INDEX idx_listings_wd ON listings(wd);")
    conn.commit()
    resolve_missing_coordinates(conn)

    # Remove records that still don't have location data
    # (keeps database lightweight and focused on geographical listings)
    cursor.execute("DELETE FROM listings WHERE lat IS NULL OR long IS NULL")
    conn.commit()

    # 5b. Populate P18 images from wikidatawiki replica
    resolve_images(conn)
    
    # 6. Create remaining indexes
    print("Creating indexes...")
    write_status('running', 'indexing', 'Creating SQLite and FTS5 indexes')
    cursor.execute("CREATE INDEX idx_listings_coords ON listings(lat, long);")
    cursor.execute("CREATE INDEX idx_listings_name ON listings(name);")
    
    # 7. Create FTS5 Search Tables (word/prefix + trigram for fuzzy search)
    print("Building Full-Text Search indexes...")
    cursor.execute("""
    CREATE VIRTUAL TABLE listings_fts USING fts5(
        name,
        alt,
        article,
        content='listings',
        content_rowid='id',
        tokenize='unicode61 remove_diacritics 2'
    );
    """)
    cursor.execute("""
    INSERT INTO listings_fts(rowid, name, alt, article)
    SELECT id, name, COALESCE(alt, ''), article FROM listings;
    """)

    cursor.execute("""
    CREATE VIRTUAL TABLE listings_trigram USING fts5(
        name,
        alt,
        article,
        content='listings',
        content_rowid='id',
        tokenize='trigram remove_diacritics 1'
    );
    """)
    cursor.execute("""
    INSERT INTO listings_trigram(rowid, name, alt, article)
    SELECT id, name, COALESCE(alt, ''), article FROM listings;
    """)
    conn.commit()
    conn.close()
    
    # Stage onto same filesystem as DB_FILE, then swap atomically
    write_status('running', 'finalizing', 'Copying database to target storage')
    shutil.copy2(DB_TMP_FILE, DB_STAGING_FILE)
    os.replace(DB_STAGING_FILE, DB_FILE)
    if os.path.exists(DB_TMP_FILE):
        os.remove(DB_TMP_FILE)
    
    elapsed = time.time() - start_time
    write_status('idle', 'done', f'Completed in {elapsed:.1f}s')
    print(f"Success! Database updated in {elapsed:.1f}s. Saved to {DB_FILE}")

if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        write_status('error', 'failed', str(e))
        if os.path.exists(DB_TMP_FILE):
            try:
                os.remove(DB_TMP_FILE)
            except OSError:
                pass
        raise
