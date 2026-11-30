# Wikivoyage POIs Search API (`wvpois`)

Server-side Wikivoyage listing & POI search service running on **Wikimedia Toolforge** at `https://wvpois.toolforge.org`, replacing the client-side `search-wv.js` payload download.

---

## API Endpoints

All `/api/*` endpoints return JSON and include permissive CORS headers (`Access-Control-Allow-Origin: *`).

### `GET /api/status`
Returns database health, indexed listing count, `db_updated_at` timestamp, and live `update_db.py` progress (when `update_status.json` is present).
* Example: `https://wvpois.toolforge.org/api/status`

### `GET /api/search`
Unified text, coordinate, and Wikidata search.
* **Parameters:**
  * `q` — Search query. Supports diacritic-insensitive prefix search, typo-tolerant fuzzy fallback, and comma-scoped `name, article` syntax.
  * `lat`, `lon`, `radius` — Geographic radius search in km (default `radius=10`), sorted by Haversine `distance_km`. Can be combined with `q`.
  * `near_wd` — Wikidata QID (e.g. `Q243`); resolves coordinates from the local DB (with Wikidata SPARQL fallback) and returns nearest listings within `radius`.
  * `limit` — Max results to return (default `50`).
* **Examples:**
  * Keyword / fuzzy / diacritics: `/api/search?q=praszky%20hrad`
  * Scoped (`name, article`): `/api/search?q=Eifel,%20Paris`
  * Radius around coordinates: `/api/search?lat=48.8584&lon=2.2945&radius=5`
  * Hybrid (text + radius): `/api/search?q=restaurant&lat=48.8584&lon=2.2945&radius=10`
  * Nearest to Wikidata QID: `/api/search?near_wd=Q243&radius=5`

### `GET /api/bbox`
Returns POIs falling inside a map bounding box.
* **Parameters:** `lat_min`, `lat_max`, `lon_min`, `lon_max` (required), `zoom` (default `14`; returns only `is_article=1` destinations when `zoom < 9`), `limit` (default `200`).
* **Example:** `/api/bbox?lat_min=48.85&lat_max=48.87&lon_min=2.28&lon_max=2.31&zoom=14&limit=50`

### Web UI & Client Script
* `GET /` — Interactive map/search UI (`test.html` with OSM tiles).
* `GET /search-wv-client.js` — MediaWiki gadget client script.
* `GET /api` — This documentation page.

---

## Features

* **Zero client payload:** Moves indexing and search server-side (SQLite + FTS5) instead of downloading and decompressing ~8 MB of compressed JSON in the browser.
* **Automated updates:** Monthly Toolforge job streams the latest local `enwikivoyage` XML dump, enriches coordinates/QIDs from the `enwikivoyage` and `wikidatawiki` SQL replicas (with SPARQL fallback for local runs), builds in `/tmp`, and swaps `listings.db` atomically while exposing live progress at `/api/status`.
* **Multiple query modes:** Global text search, map viewport queries (`/api/bbox`, showing articles only at `zoom < 9`), coordinate radius search (`lat`, `lon`, `radius`), hybrid text + radius search, and nearest POIs to a Wikidata item (`near_wd`).
* **Web UI & MediaWiki integration:** Interactive map/search UI served at `/`, MediaWiki gadget client at `/search-wv-client.js`, and CORS-enabled API for embedding on any wiki page.

### Search Adaptations

* **Two-stage exact + fuzzy search:** Stage 1 runs a fast SQLite FTS5 prefix search (`unicode61 remove_diacritics 2`); if fewer than `limit` results are found, Stage 2 falls back to a diacritic-insensitive FTS5 `trigram` index (`trigram remove_diacritics 1`) with per-token `AND` intersection and `SequenceMatcher` reranking.
* **Exact above fuzzy, articles above listings:** Stage 1 matches always rank strictly above Stage 2 fuzzy matches, and destination articles (`is_article = 1`) rank above individual listings.
* **Word-boundary ranking:** Within Stage 1, results are ordered by exact `name`/`alt` match → whole-word prefix (`Paris (Texas)`, `Paris/La Défense`) → whole-word match anywhere → mid-word prefix (`Parish`, `Parismina`) → other matches, broken by shorter name and weighted BM25 (`name` > `alt` > `article`).
* **Comma-scoped queries (`name, article`):** Queries containing `,` (e.g. `Eifel, Paris`) match the left side against `name`/`alt` and the right side against `article`.
* **Diacritics, alternate names & misspellings:** Indexes `name`, `alt` (local/alternate names), and `article` accent-insensitively so queries like `praszky hrad` → `Prague Castle (Pražský Hrad)` and `Cesky Krumlv` → `Český Krumlov` resolve cleanly.

---

## Architecture Overview

```mermaid
graph TD
    A[XML Dump /public/dumps] -->|Streams & parses| B(update_db.py)
    C[Replica DBs enwikivoyage + wikidatawiki] -->|Page coords, QIDs & geo_tags| B
    B -->|Local fallback only| D[Wikidata SPARQL]
    B -->|Builds in /tmp, swaps atomically| E[(listings.db + FTS5 + trigram)]
    B -->|Writes progress| S[update_status.json]
    E -->|Reads data| F[app.py - Flask Backend]
    S -->|Exposed via /api/status| F
    G[MediaWiki Gadget / Web UI] -->|API: /api/search, /api/bbox, /api/status| F
```

---

## Manual Deployment on Wikimedia Toolforge

### 1. First-Time Setup

#### Log in and create the directory structure
```bash
ssh <your-username>@login.toolforge.org
become wvpois
mkdir -p ~/www/python/src
```

#### Upload the application files from your local machine
From `/home/andree/src/wiki/wv/wikitech`:
```bash
tar -cf - app.py update_db.py test.html search-wv-client.js README.md | \
  ssh <your-username>@login.toolforge.org \
  'become wvpois bash -lc "mkdir -p ~/www/python/src && tar -xf - -C ~/www/python/src"'
```

#### Create the Python 3.13 virtual environment
Create the venv **inside** the `python3.13` webservice container so binaries match the runtime image (Toolforge expects the venv at `~/www/python/venv`):
```bash
ssh <your-username>@login.toolforge.org 'become wvpois bash -lc "
  webservice python3.13 shell -- bash -lc \"
    python3 -m venv ~/www/python/venv &&
    ~/www/python/venv/bin/pip install --upgrade pip &&
    ~/www/python/venv/bin/pip install flask mwparserfromhell requests toolforge pymysql
  \"
"'
```

#### Build the initial database (as a Toolforge job)
Run `update_db.py` on the Kubernetes cluster (not on the bastion host). It streams `/public/dumps/public/enwikivoyage/latest/enwikivoyage-latest-pages-articles-multistream.xml.bz2`, fetches metadata from the `enwikivoyage` and `wikidatawiki` SQL replicas, builds the DB in `/tmp`, and swaps it atomically into `~/www/python/src/listings.db`:
```bash
ssh <your-username>@login.toolforge.org 'become wvpois bash -lc "
  toolforge jobs run init-db \
    --command \"\$HOME/www/python/venv/bin/python -u \$HOME/www/python/src/update_db.py\" \
    --image python3.13 \
    --mem 2Gi
"'
```
Monitor progress via `https://wvpois.toolforge.org/api/status` (or `tail -f ~/init-db.out` after `become wvpois`).

#### Start the web service
```bash
ssh <your-username>@login.toolforge.org 'become wvpois bash -lc "webservice python3.13 start"'
```
The service will be live at `https://wvpois.toolforge.org`.

#### Schedule monthly automatic database updates
```bash
ssh <your-username>@login.toolforge.org 'become wvpois bash -lc "
  toolforge jobs run update-database \
    --command \"\$HOME/www/python/venv/bin/python -u \$HOME/www/python/src/update_db.py\" \
    --image python3.13 \
    --schedule \"0 2 1 * *\" \
    --mem 2Gi \
    --emails onfailure
"'
```

---

### 2. Updating / Redeploying Code

Using the included `Makefile`:
```bash
cd /home/andree/src/wiki/wv/wikitech
make deploy         # syntax-check, upload all files, restart webservice
make deploy-static  # upload HTML/JS/README only (no restart)
make update-db      # trigger one-off DB rebuild job on Toolforge
make status         # webservice status, jobs list, and /api/status
```

Or manually:
```bash
cd /home/andree/src/wiki/wv/wikitech
tar -cf - app.py update_db.py test.html grid.html search-wv-client.js README.md | \
  ssh <your-username>@login.toolforge.org \
  'become wvpois bash -lc "tar -xf - -C ~/www/python/src && webservice python3.13 restart"'
```

To trigger a manual database rebuild at any time:
```bash
ssh <your-username>@login.toolforge.org 'become wvpois bash -lc "
  toolforge jobs run manual-update \
    --command \"\$HOME/www/python/venv/bin/python -u \$HOME/www/python/src/update_db.py\" \
    --image python3.13 \
    --mem 2Gi
"'
```

Useful status commands (after `become wvpois`):
```bash
webservice status
webservice logs
toolforge jobs list
curl -s https://wvpois.toolforge.org/api/status
```

---

## Local Testing

* **Test the JS client against the live Toolforge API:**
  ```bash
  cd /home/andree/src/wiki/wv/wikitech
  python3 -m http.server 8080
  ```
  Open `http://localhost:8080/test.html`.
* **Test against a local Flask instance:**
  Run `python3 app.py` (listens on `:8000`) and open `http://localhost:8080/test.html?api=http://localhost:8000/api`.
* **Build `listings.db` locally:**
  Run `python3 -u wikitech/update_db.py` from a directory containing `enwikivoyage-*.xml.bz2` (falls back to Wikidata SPARQL when Toolforge replicas are unavailable).

---

## Embedding on Other Wiki Pages

Add an element on a wiki page:
```html
<div class="wv-nearest-listings" data-wikidata="Q243" data-radius="5" data-limit="10">
  Loading listings near this location...
</div>
```

And handle it in a Gadget or user script:
```javascript
$(function() {
    $('.wv-nearest-listings').each(async function() {
        const $container = $(this);
        const qid = $container.data('wikidata');
        const radius = $container.data('radius') || 5;
        const limit = $container.data('limit') || 10;

        const apiEndpoint = "https://wvpois.toolforge.org/api/search";

        try {
            const data = await $.getJSON(apiEndpoint, { near_wd: qid, radius: radius, limit: limit });
            if (data.results && data.results.length > 0) {
                const $list = $('<ul>');
                data.results.forEach(item => {
                    const typeLabels = ['Listing', 'Marker', 'See', 'Do', 'Go', 'City'];
                    const typeLabel = item.tid !== null ? typeLabels[item.tid] : 'Place';

                    const $li = $('<li>').html(
                        `<strong>${item.name}</strong> (${typeLabel}) - ` +
                        `<code>${item.distance_km} km away</code> in ` +
                        `<a href="/wiki/${encodeURIComponent(item.article)}">${item.article}</a>`
                    );
                    $list.append($li);
                });
                $container.empty().append($list);
            } else {
                $container.text("No nearby listings found within " + radius + " km.");
            }
        } catch (err) {
            $container.text("Failed to load nearby listings.");
        }
    });
});
```
