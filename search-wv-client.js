/**
 * WV listings browser (API Client Version)
 * Queries the Wikitech Toolforge API for keyword and coordinate searches.
 **/
(function (mw, $) {
    // --- CONFIGURATION ---
    const TARGET_PAGE = "User:Andree.sk/ListingBrowser";
    const API_URL = window.WV_API_URL || "https://wvpois.toolforge.org/api";
    const MAX_VISIBLE_POIS = 500;
    // ---------------------

    const fillColors = ['#218721', '#41a741', '#3F75A2', '#757575', '#A52A2A'];
    
    // Only run if we are on the specific target page
    if (mw.config.get('wgPageName') !== TARGET_PAGE.replace(/ /g, '_')) return;

    let kartoMap = null;
    let markerLayer = null;
    let markerMap = new Map();
    let lastResults = [];
    let lastMapItems = [];
    let gridSource = 'map';

    mw.util.addCSS(`
        #wiki-browser-app { 
            display: flex; gap: 12px; flex-direction: column; 
            margin-top: 20px; border: 1px solid #ddd; padding: 20px; background: #f9f9f9;
        }
        .browser-tabs { display: flex; gap: 4px; border-bottom: 2px solid #ddd; align-items: center; }
        .browser-tab-spacer { flex: 1; }
        .browser-sync-label { font-size: 12px; color: #444; display: flex; align-items: center; gap: 5px; cursor: pointer; user-select: none; padding-bottom: 4px; }
        .browser-tab {
            padding: 8px 16px; border: 1px solid transparent; border-bottom: none;
            background: transparent; cursor: pointer; font-size: 14px; font-weight: 600;
            color: #555; border-radius: 4px 4px 0 0; margin-bottom: -2px;
        }
        .browser-tab.active {
            background: #fff; color: #36c; border-color: #ddd; border-bottom: 2px solid #fff;
        }
        .browser-layout { display: flex; flex-direction: column; gap: 20px; min-height: 600px; }
        .browser-sidebar { width: 100%; display: flex; flex-direction: column; gap: 10px; }
        .browser-main { flex: 1; min-height: 400px; display: flex; flex-direction: column; position: relative; }
        
        #tpl-search-map { height: 100%; min-height: 400px; width: 100%; border: 1px solid #ccc; background: #eee; }
        #tpl-search-results { flex: 1; overflow-y: auto; list-style: none; margin: 0; padding: 0; background: white; border: 1px solid #ccc; }
        .tpl-res-item { padding: 10px; border-bottom: 1px solid #eee; cursor: pointer; display: flex; justify-content: space-between; align-items: center; }
        .tpl-res-item:hover { background: #f0f4ff; }
        .tpl-res-item.is-article { border-left: 5px solid #ff5500; }
        
        #tpl-search-input { width: 100%; padding: 12px; font-size: 16px; border: 2px solid #36c; box-sizing: border-box; }

        #tpl-grid-panel { display: none; }
        #tpl-grid-results {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
            gap: 14px;
        }
        .poi-card {
            position: relative;
            aspect-ratio: 4 / 3;
            background: #d8dde3;
            border: 1px solid #ccc;
            border-radius: 6px;
            overflow: hidden;
            cursor: pointer;
        }
        .poi-card.is-article { border-left: 6px solid #ff5500; }
        .poi-images { display: flex; width: 100%; height: 100%; }
        .poi-half {
            flex: 1 1 0;
            min-width: 0;
            height: 100%;
            overflow: hidden;
        }
        .poi-half + .poi-half { border-left: 1px solid rgba(255, 255, 255, 0.7); }
        .poi-half img { width: 100%; height: 100%; object-fit: cover; display: block; }
        .poi-caption {
            position: absolute; left: 0; right: 0; bottom: 0;
            padding: 8px 10px;
            background: linear-gradient(transparent, rgba(0, 0, 0, 0.82) 30%);
            color: #fff; font-size: 13px; line-height: 1.35;
        }
        .poi-caption a { color: #fff; text-decoration: none; }
        .poi-caption a:hover { text-decoration: underline; }
        .poi-caption small { color: #e2e8f0; }
        
        @media (min-width: 768px) {
            .browser-layout { flex-direction: row; height: 600px; }
            .browser-sidebar { width: 350px; }
        }
    `);

    function switchTab(tabName) {
        $('.browser-tab').removeClass('active');
        $(`.browser-tab[data-tab="${tabName}"]`).addClass('active');
        if (tabName === 'grid') {
            $('.browser-layout').hide();
            $('#tpl-grid-panel').show();
            const items = (gridSource === 'search' && lastResults.length) ? lastResults : lastMapItems;
            renderGrid(items);
        } else {
            $('#tpl-grid-panel').hide();
            $('.browser-layout').show();
            if (kartoMap) {
                setTimeout(() => kartoMap.invalidateSize(), 50);
            }
        }
    }

    // Build the UI inside the page content
    $(function() {
        const $app = $('#wiki-browser-app');
        if (!$app.length) return;

        const $input = $('<input>').attr({ type: 'text', id: 'tpl-search-input', placeholder: 'Initializing browser...' }).prop('disabled', true);
        const $status = $('<div>').attr('id', 'tpl-search-status').css('font-size', '11px').text('Checking API...');

        const $syncCheck = $('<input>').attr({ type: 'checkbox', id: 'tpl-sync-map' });
        const $syncLabel = $('<label>').addClass('browser-sync-label').append(
            $syncCheck,
            $('<span>').text('Update list when browsing map')
        );

        const $tabs = $('<div>').addClass('browser-tabs').append(
            $('<button>').attr({ type: 'button', 'data-tab': 'search' }).addClass('browser-tab active').text('Search'),
            $('<button>').attr({ type: 'button', 'data-tab': 'grid' }).addClass('browser-tab').text('Picture Grid'),
            $('<div>').addClass('browser-tab-spacer'),
            $syncLabel
        );
        $tabs.on('click', '.browser-tab', function() {
            switchTab($(this).data('tab'));
        });
        $syncCheck.on('change', function() {
            if ($(this).is(':checked')) {
                gridSource = 'map';
                renderList(lastMapItems);
                if ($('#tpl-grid-panel').is(':visible')) {
                    renderGrid(lastMapItems);
                }
            } else if (lastResults.length) {
                gridSource = 'search';
                renderList(lastResults);
                if ($('#tpl-grid-panel').is(':visible')) {
                    renderGrid(lastResults);
                }
            }
        });

        const $layout = $('<div>').addClass('browser-layout');
        const $sidebar = $('<div>').addClass('browser-sidebar');
        const $results = $('<ul>').attr('id', 'tpl-search-results');
        $sidebar.append($results);

        const $main = $('<div>').addClass('browser-main');
        const $map = $('<div>').attr('id', 'tpl-search-map');
        $main.append($map);

        $layout.append($sidebar, $main);

        const $gridPanel = $('<div>').attr('id', 'tpl-grid-panel').append(
            $('<div>').attr('id', 'tpl-grid-results')
        );

        $app.append($input, $status, $tabs, $layout, $gridPanel);

        initBrowser();

        let timeout = null;
        $input.on('input', function() {
            clearTimeout(timeout);
            const val = $(this).val();
            timeout = setTimeout(() => performSearch(val), 300);
        });
    });

    async function initBrowser() {
        const $status = $('#tpl-search-status');
        try {
            await mw.loader.using(['ext.kartographer.box', 'mediawiki.util']);

            // Verify backend is up
            const health = await $.getJSON(API_URL + '/status');
            $status.text(`Ready: ${health.listings_count} listings indexed.`);
            $('#tpl-search-input').prop('disabled', false).attr('placeholder', 'Search listings...').focus();

            const urlParams = new URLSearchParams(window.location.search);
            
            // Check for Wikidata coordinates lookup parameter
            if (urlParams.has('near_wd') || urlParams.has('wd')) {
                const qid = urlParams.get('near_wd') || urlParams.get('wd');
                $status.text(`Locating Wikidata item ${qid}...`);
                
                const res = await $.getJSON(API_URL + '/search', { near_wd: qid, limit: 50 });
                if (res.center) {
                    const centerItem = {
                        article: res.center.name || qid,
                        lat: res.center.lat,
                        long: res.center.lon,
                        name: res.center.name || qid,
                        is_article: 1
                    };
                    initMap(centerItem);
                    renderResults(res.results.map(item => ({ item: item })));
                    $status.text(`Showing listings near ${res.center.name || qid}`);
                } else {
                    $status.text(`Wikidata item ${qid} not found.`);
                }
            } else if (urlParams.has('lat') && urlParams.has('long')) {
                const mockItem = {
                    article: urlParams.get('article') || 'Target Area',
                    name: urlParams.get('name') || 'Target Area',
                    alt: urlParams.get('alt'),
                    lat: parseFloat(urlParams.get('lat')),
                    long: parseFloat(urlParams.get('long')),
                    is_article: 0
                };
                setTimeout(() => initMap(mockItem), 500);
            } else {
                // Default global view
                initMap({ lat: 20, long: 0, is_article: 1 }, 2);
            }
        } catch (err) {
            $status.text('Error: API backend is unreachable. (' + (err.statusText || err.message) + ')');
        }
    }

    function initMap(centerItem, defaultZoom = 14) {
        const kartoBox = mw.loader.require('ext.kartographer.box');
        const lat = parseFloat(centerItem.lat);
        const lon = parseFloat(centerItem.long);

        if (kartoMap) {
            kartoMap.setView([lat, lon], defaultZoom);
            kartoMap.invalidateSize();
            setTimeout(updateMapMarkers, 100);
        } else {
            kartoMap = kartoBox.map({
                container: $('#tpl-search-map')[0],
                center: [lat, lon],
                zoom: defaultZoom,
                allowFullScreen: false
            });

            markerLayer = L.layerGroup().addTo(kartoMap);
            kartoMap.on('mousedown', showTempMarker);
            kartoMap.on('moveend', updateMapMarkers);
            kartoMap.whenReady(() => setTimeout(updateMapMarkers, 200));
        }
    }

    async function performSearch(query) {
        if (!query.trim()) {
            lastResults = [];
            gridSource = 'map';
            renderList(lastMapItems);
            if ($('#tpl-grid-panel').is(':visible')) {
                renderGrid(lastMapItems);
            }
            $('#tpl-search-status').text(`Showing ${lastMapItems.length} items in area.`);
            return;
        }
        $('#tpl-search-status').text('Searching...');
        
        try {
            const params = { q: query, limit: 50 };
            const res = await $.getJSON(API_URL + '/search', params);
            renderResults(res.results.map(item => ({ item: item })));
            $('#tpl-search-status').text(`Found ${res.results.length} matches.`);
        } catch (err) {
            $('#tpl-search-status').text('Search failed.');
        }
    }

    function itemToInfoHtml(item) {
        let url = mw.util.getUrl(item.article);
        if (item.wd) {
            url += '#' + item.wd;
        } else {
            url += '#' + item.name.replace(/ /g, '_');
        }
        let articleStr = item.article;

        if (item.is_article === 1) {
            articleStr = `<a target="_blank" href="${url}">${item.article}</a>`;
            url = mw.util.getUrl(item.name);
        }
        
        return `<strong><a href="${url}" class="marker"
                    marker-name="${item.name}" marker-wikidata="${item.wd ? item.wd : ""}"
                    marker-lat="${item.lat}" marker-long="${item.long}"
                    target="_blank">${item.name} ${item.alt ? '(<i>' + item.alt + '</i>)' : ''}</a></strong>
                <br/><small>${articleStr}</small>`;
    }

    function commonsThumbUrl(filename) {
        return `https://commons.wikimedia.org/wiki/Special:FilePath/${encodeURIComponent(filename)}?width=320`;
    }

    function itemUrl(item) {
        if (item.is_article === 1) {
            return mw.util.getUrl(item.name);
        }
        let url = mw.util.getUrl(item.article);
        if (item.wd) {
            url += '#' + item.wd;
        } else {
            url += '#' + item.name.replace(/ /g, '_');
        }
        return url;
    }

    function renderGrid(results) {
        const $grid = $('#tpl-grid-results').empty();
        results.forEach(r => {
            const item = r.item;
            const isArticle = item.is_article === 1;
            const $card = $('<div>').addClass('poi-card').toggleClass('is-article', isArticle);

            const $images = $('<a>')
                .addClass('poi-images')
                .attr({ href: itemUrl(item), target: '_blank', rel: 'noopener' });
            [item.article_image, item.image].forEach(filename => {
                if (!filename) return;
                const $half = $('<div>').addClass('poi-half');
                const $img = $('<img>')
                    .attr({ src: commonsThumbUrl(filename), alt: filename, loading: 'lazy' })
                    .on('error', function() { $half.remove(); });
                $half.append($img);
                $images.append($half);
            });

            const $caption = $('<div>').addClass('poi-caption').html(itemToInfoHtml(item));
            $card.append($images, $caption);
            $grid.append($card);
        });
    }

    function renderList(results) {
        const $list = $('#tpl-search-results').empty();
        const browserPage = TARGET_PAGE.replace(/ /g, '_');

        results.forEach(r => {
            const item = r.item;
            const isArticle = item.is_article === 1;
            const $li = $('<li>').addClass('tpl-res-item').toggleClass('is-article', isArticle);
            
            let targetHref = "";
            if (item.wd) {
                targetHref = mw.util.getUrl(item.article) + '#' + item.wd;
            } else {
                const params = {
                    name: item.name,
                    alt: item.alt || '',
                    article: item.article,
                    lat: item.lat,
                    long: item.long
                };
                targetHref = mw.util.getUrl(browserPage) + '?' + $.param(params);
            }

            const $info = $('<div>').html(itemToInfoHtml(item));
            $li.append($info);

            if (item.lat) {
                const handleSelection = function(e) {
                    if (!e.ctrlKey && !e.metaKey && !e.shiftKey && e.button !== 1) {
                        e.preventDefault();
                        initMap(item, 17);
                    }
                };
                $li.on('click', handleSelection);
            }
            $list.append($li);
        });
    }

    function renderResults(results) {
        lastResults = results;
        gridSource = 'search';
        renderList(results);

        if ($('#tpl-grid-panel').is(':visible')) {
            renderGrid(results);
        }
    }

    async function updateMapMarkers() {
        if (!kartoMap || !markerLayer) return;
        if (!kartoMap.getCenter() || kartoMap.getZoom() === undefined) return;

        const bounds = kartoMap.getBounds();
        const zoom = kartoMap.getZoom();

        const params = {
            lat_min: bounds.getSouthWest().lat,
            lat_max: bounds.getNorthEast().lat,
            lon_min: bounds.getSouthWest().lng,
            lon_max: bounds.getNorthEast().lng,
            zoom: zoom,
            limit: MAX_VISIBLE_POIS
        };

        try {
            const res = await $.getJSON(API_URL + '/bbox', params);
            const visibleItems = res.results;
            lastMapItems = visibleItems
                .slice()
                .sort((a, b) => (b.is_article || 0) - (a.is_article || 0))
                .map(item => ({ item: item }));
            if ($('#tpl-sync-map').is(':checked')) {
                gridSource = 'map';
                renderList(lastMapItems);
            }
            const visibleKeys = new Set();
            
            visibleItems.forEach(item => {
                const key = item.wd || (item.name + '|' + item.article);
                visibleKeys.add(key);

                if (!markerMap.has(key)) {
                    const isArticle = item.is_article === 1;
                    let tid = item.tid;
                    
                    if (tid === null || isNaN(tid))
                        tid = 0;
                    else
                        tid = Math.min(tid, fillColors.length - 1);

                    const marker = L.circleMarker([parseFloat(item.lat), parseFloat(item.long)], {
                        radius: isArticle ? 12 : 8,
                        fillColor: isArticle ? "#ff5500" : fillColors[tid],
                        color: "#fff",
                        weight: 2,
                        opacity: 1,
                        fillOpacity: 0.8
                    });

                    const popupHtml = `
                        <div class="wd-popup" style="width:220px; font-family:sans-serif;">
                            <div style="display:flex; justify-content:space-between; align-items:flex-start;">
                                <div>${itemToInfoHtml(item)}</div>
                            </div>
                            ${item.wd ? `
                                <div class="wd-img" data-qid="${item.wd}" style="height:120px; background:#eee; margin-top:8px; display:flex; align-items:center; justify-content:center; overflow:hidden;">
                                    <small>Loading image...</small>
                                </div>` : ''}
                        </div>`;

                    marker.bindPopup(popupHtml);
                    
                    if (item.wd) {
                        marker.on('popupopen', function(e) {
                            loadWikidataImage($(e.popup.getElement()).find('.wd-img'));
                        });
                    }

                    markerLayer.addLayer(marker);
                    markerMap.set(key, marker);
                }
            });

            // Clean markers out of bounds unless popup is open
            markerMap.forEach((marker, key) => {
                const isPopupOpen = marker.getPopup().isOpen();
                if (!visibleKeys.has(key) && !isPopupOpen) {
                    markerLayer.removeLayer(marker);
                    markerMap.delete(key);
                }
            });

            $('#tpl-search-status').text(`Showing ${visibleItems.length} items in area.`);
        } catch (err) {
            console.error("Failed to update map markers", err);
        }
    }

    function showTempMarker(e) {
        if (e.originalEvent.button !== 1) return; // middle button click

        const lat = e.latlng.lat.toFixed(6);
        const lon = e.latlng.lng.toFixed(6);
        
        const popupHtml = `
            <div class="nm-popup">
                <strong>Temporary Listing</strong>
                <br />
                <input type="text" id="nm-name" placeholder="Name">
                <input type="text" id="nm-wd" placeholder="Wikidata QID">
                <code>lat=${lat}<br />long=${lon}</code>
                <br />
                <strong><a id="nm-link" href="#" class="marker"
                    marker-name="" marker-wikidata=""
                    marker-lat="${lat}" marker-long="${lon}"
                    target="_blank">Marker</a></strong>
            </div>`;

        const tempMarker = L.marker(e.latlng).addTo(markerLayer);
        tempMarker.bindPopup(popupHtml).openPopup();

        tempMarker.on('popupclose', () => markerLayer.removeLayer(tempMarker));
        
        const updateNMUrl = () => {
            const name = $('#nm-name').val() || '';
            const wd = $('#nm-wd').val() || '';
            $('#nm-link').attr('href', '#')
                         .attr('marker-name', name)
                         .attr('marker-wikidata', wd);
        };

        setTimeout(() => {
            updateNMUrl();
            $('#nm-name, #nm-wd').on('input', updateNMUrl);
        }, 10);
    }
    
    function loadWikidataImage($container) {
        const qid = $container.data('qid');
        if ($container.find('img').length || $container.data('loading')) return;
        $container.data('loading', true);

        const wdApiUrl = `https://www.wikidata.org/w/api.php?action=wbgetclaims&entity=${qid}&property=P18&format=json&origin=*`;

        $.getJSON(wdApiUrl).done(function(data) {
            try {
                const claims = data.claims.P18;
                if (claims && claims[0].mainsnak.datavalue.value) {
                    const filename = claims[0].mainsnak.datavalue.value;
                    const baseUrl = `https://commons.wikimedia.org/wiki/Special:FilePath/${encodeURIComponent(filename)}`;
                    const thumbUrl = `${baseUrl}?width=200`;
                    
                    const $img = $('<img>').attr('src', thumbUrl).css({
                        maxWidth: '100%', maxHeight: '100%', display: 'none', cursor: 'zoom-in'
                    });

                    const $link = $('<a>').attr({ href: baseUrl, target: '_blank', title: 'View full size' }).append($img);
                    $img.on('load', function() {
                        $container.empty().append($link);
                        $img.fadeIn();
                    });
                } else {
                    $container.html('<small style="color:#999">No image available</small>');
                }
            } catch (e) {
                $container.hide();
            }
        }).fail(function() {
            $container.hide();
        });
    }
})(mediaWiki, jQuery);
