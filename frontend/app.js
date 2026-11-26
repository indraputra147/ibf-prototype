/**
 * IBF Flood Forecast EWS – Frontend Controller (Leaflet.js)
 * Mendukung 3 Menu Utama: Home (Satelit Curah Hujan), Analysis Past Flood, dan Tentang
 * Dirancang ringan, modular, dan hemat RAM (Ubuntu 4 GB RAM).
 */

// ============ STATE & CONSTANTS ============
const API = '';  // Same origin (FastAPI backend)
let currentNav = 'home';
let currentEventId = 'citarum_hulu_sample';
let activeTierFilter = 0;  // 0 = All, 1 = WASPADA, 2 = SIAGA, 3 = AWAS

let homeMap = null;
let homeZonesLayer = null;
let homeBasemapLayer = null;

let pastMap = null;
let pastVillageLayer = null;
let pastBasemapLayer = null;

let basemapGeojsonCache = null;
let basemapFetchPromise = null;
let currentTheme = 'dark';
try {
  const saved = localStorage.getItem('ibf_map_theme');
  if (saved === 'light' || saved === 'dark') currentTheme = saved;
} catch (e) {}

let currentRainfallCache = null;
let pastVillagesCache = null;
let pastMetaCache = null;
let pipelinePollInterval = null;

const TIER_COLORS = {
  3: '#F44336',  // AWAS (Merah)
  2: '#FF9800',  // SIAGA (Oranye)
  1: '#FFC107',  // WASPADA (Kuning)
  0: '#4CAF50',  // AMAN (Hijau)
};

const TIER_LABELS = {
  3: 'AWAS',
  2: 'SIAGA',
  1: 'WASPADA',
  0: 'AMAN',
};

// ============ BASEMAP & THEME CONTROLLER ============
function getBasemapStyle(theme) {
  const isLight = theme === 'light';
  return {
    fillColor: isLight ? '#e2e8f0' : '#172236',
    weight: 1,
    opacity: 1,
    color: isLight ? '#94a3b8' : '#2f4569',
    fillOpacity: isLight ? 0.9 : 0.85,
  };
}

async function fetchBasemap() {
  if (basemapGeojsonCache) {
    return basemapGeojsonCache;
  }
  if (!basemapFetchPromise) {
    basemapFetchPromise = fetch(`${API}/api/basemap/indonesia`)
      .then(res => {
        if (!res.ok) throw new Error(`Basemap HTTP ${res.status}`);
        return res.json();
      })
      .then(data => {
        basemapGeojsonCache = data;
        return data;
      })
      .catch(err => {
        basemapFetchPromise = null;
        throw err;
      });
  }
  return basemapFetchPromise;
}

function toggleMapTheme() {
  currentTheme = currentTheme === 'dark' ? 'light' : 'dark';
  try {
    localStorage.setItem('ibf_map_theme', currentTheme);
  } catch (e) {}
  applyTheme();
}

function applyTheme() {
  const isLight = currentTheme === 'light';
  document.body.classList.toggle('light-map-theme', isLight);

  const iconEl = document.getElementById('theme-toggle-icon');
  const textEl = document.getElementById('theme-toggle-text');
  if (iconEl && textEl) {
    iconEl.textContent = isLight ? '☀️' : '🌙';
    textEl.textContent = isLight ? 'Light (#ffffff)' : 'Dark (#0b0f17)';
  }

  const bg = isLight ? '#ffffff' : '#0b0f17';
  ['home-map', 'past-map'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.style.backgroundColor = bg;
  });

  if (homeMap && homeMap.getContainer()) {
    homeMap.getContainer().style.backgroundColor = bg;
  }
  if (pastMap && pastMap.getContainer()) {
    pastMap.getContainer().style.backgroundColor = bg;
  }

  const styleObj = getBasemapStyle(currentTheme);
  if (homeBasemapLayer) {
    homeBasemapLayer.setStyle(styleObj);
  }
  if (pastBasemapLayer) {
    pastBasemapLayer.setStyle(styleObj);
  }
}

// ============ NAVIGATION CONTROLLER ============
function switchNav(navId) {
  currentNav = navId;

  // Update tabs
  ['home', 'past', 'about'].forEach(id => {
    const btn = document.getElementById(`nav-btn-${id}`);
    const view = document.getElementById(`view-${id === 'past' ? 'past-flood' : id}`);
    if (btn) btn.classList.toggle('active', id === navId);
    if (view) view.classList.toggle('active', id === navId);
  });

  // Re-size maps when made visible
  setTimeout(() => {
    if (homeMap) homeMap.invalidateSize();
    if (pastMap) pastMap.invalidateSize();
  }, 100);
}

// ========================================================
// MENU 1: HOME (KONDISI CURAH HUJAN TERKINI SATELIT)
// ========================================================

async function initHomeMap() {
  if (homeMap) return;

  // Center of Indonesia archipelago, maxZoom limited to 16 to save memory (4GB RAM)
  homeMap = L.map('home-map', {
    center: [-2.5, 118.0],
    zoom: 5,
    minZoom: 4,
    maxZoom: 16,
    zoomControl: true,
    attributionControl: false,
  });

  // Set explicit plain background
  const bg = currentTheme === 'light' ? '#ffffff' : '#0b0f17';
  homeMap.getContainer().style.backgroundColor = bg;

  // Local basemap from cached GeoJSON (no external tile server)
  try {
    const geojson = await fetchBasemap();
    homeBasemapLayer = L.geoJSON(geojson, {
      style: () => getBasemapStyle(currentTheme),
      interactive: false,
    }).addTo(homeMap);
    homeBasemapLayer.bringToBack();
  } catch (err) {
    console.error('Gagal memuat basemap lokal untuk Home:', err);
  }
}

async function loadCurrentRainfallData() {
  const btn = document.querySelector('.btn-refresh');
  if (btn) btn.textContent = 'Memuat...';

  try {
    const res = await fetch(`${API}/api/rainfall/current`);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    currentRainfallCache = data;

    renderHomeSummary(data);
    renderHomeLegend(data.intensity_legend);
    renderHomeMapLayers(data.monitoring_zones);
  } catch (err) {
    console.error('Gagal memuat curah hujan terkini:', err);
    document.getElementById('home-national-desc').textContent = 'Gagal memuat data satelit: ' + err.message;
  } finally {
    if (btn) btn.textContent = '🔄 Refresh Data';
  }
}

function renderHomeSummary(data) {
  // Timestamp
  if (data.timestamp) {
    const d = new Date(data.timestamp);
    document.getElementById('home-timestamp').textContent =
      `Observasi: ${d.toLocaleDateString('id-ID', { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' })} WIB`;
  }
  if (data.source) {
    document.getElementById('home-data-source').textContent = `Sumber: ${data.source}`;
  }

  const s = data.national_summary || {};
  const banner = document.getElementById('home-status-banner');
  const statusTitle = document.getElementById('home-national-status');
  const statusDesc = document.getElementById('home-national-desc');

  if (s.status === 'WASPADA_HUJAN_LEBAT') {
    banner.className = 'status-alert-box alert-warning';
    statusTitle.textContent = 'WASPADA AKTIVITAS HUJAN LEBAT';
  } else if (s.status === 'BAHAYA_EKSTREM') {
    banner.className = 'status-alert-box alert-danger';
    statusTitle.textContent = 'AWAS: CURAH HUJAN EKSTREM (P99)';
  } else {
    banner.className = 'status-alert-box alert-normal';
    statusTitle.textContent = 'STATUS KONDISI NORMAL';
  }

  statusDesc.textContent = s.status_description || 'Aktivitas konveksi terpantau stabil.';

  // Mini metrics
  document.getElementById('home-max-rain').textContent = `${s.max_intensity_mm_hr || 0} mm/j`;
  document.getElementById('home-max-loc').textContent = s.max_intensity_location || '—';
  document.getElementById('home-avg-rain').textContent = `${s.average_rainfall_mm_hr || 0} mm/j`;
  document.getElementById('home-zones-count').textContent = `${s.high_rainfall_zones_count || 0} wilayah`;

  // Render Zone List
  const container = document.getElementById('home-zone-list');
  container.innerHTML = '';

  const features = data.monitoring_zones ? data.monitoring_zones.features : [];
  if (!features || features.length === 0) {
    container.innerHTML = '<div class="loading-placeholder">Tidak ada zona pemantauan aktif.</div>';
    return;
  }

  features.forEach(feat => {
    const p = feat.properties;
    const card = document.createElement('div');
    card.className = `zone-card ${p.is_p99_exceeded ? 'border-danger' : ''}`;

    card.innerHTML = `
      <div class="zone-card-top">
        <strong>${p.name}</strong>
        <span class="zone-badge ${p.is_p99_exceeded ? 'badge-danger' : 'badge-warn'}">
          ${p.current_rainfall_mm_hr} mm/j
        </span>
      </div>
      <div class="zone-card-sub">${p.province} &bull; ${p.category}</div>
      <div class="zone-p99-info">
        Ambang P99: ${p.p99_threshold_mm_hr} mm/j &bull;
        <span class="${p.is_p99_exceeded ? 'text-danger font-bold' : 'text-ok'}">
          ${p.is_p99_exceeded ? 'MELEBIHI AMBANG P99 ⚠️' : 'Di Bawah Ambang'}
        </span>
      </div>
      <div class="zone-rec"><em>${p.recommendation}</em></div>
    `;

    // Click on card -> zoom to zone on map
    card.addEventListener('click', () => {
      if (feat.geometry && homeMap) {
        const tempLayer = L.geoJSON(feat);
        homeMap.fitBounds(tempLayer.getBounds().pad(0.3));
        if (homeZonesLayer) {
          homeZonesLayer.eachLayer(l => {
            if (l.feature && l.feature.properties.zone_id === p.zone_id) {
              l.openPopup();
            }
          });
        }
      }
    });

    container.appendChild(card);
  });
}

function renderHomeLegend(legendItems) {
  const container = document.getElementById('home-legend-items');
  container.innerHTML = '';
  if (!legendItems || legendItems.length === 0) return;

  legendItems.forEach(item => {
    const div = document.createElement('div');
    div.className = 'legend-row';
    div.innerHTML = `
      <span class="legend-color-box" style="background:${item.color};"></span>
      <span class="legend-label">${item.category} (${item.range_mm_hr})</span>
    `;
    container.appendChild(div);
  });
}

function renderHomeMapLayers(geojson) {
  if (homeZonesLayer && homeMap) {
    homeMap.removeLayer(homeZonesLayer);
  }
  if (!geojson || !geojson.features || !homeMap) return;

  homeZonesLayer = L.geoJSON(geojson, {
    style: feature => {
      const p = feature.properties;
      const isExtreme = p.is_p99_exceeded;
      return {
        fillColor: isExtreme ? '#ef4444' : (p.current_rainfall_mm_hr > 20 ? '#f59e0b' : '#3b82f6'),
        weight: isExtreme ? 3 : 2,
        color: isExtreme ? '#b91c1c' : '#1e3a8a',
        dashArray: isExtreme ? '4, 4' : '',
        fillOpacity: isExtreme ? 0.6 : 0.45,
      };
    },
    onEachFeature: (feature, layer) => {
      const p = feature.properties;
      const popupHtml = `
        <div class="popup-box">
          <div class="popup-header" style="border-left: 4px solid ${p.is_p99_exceeded ? '#ef4444' : '#f59e0b'};">
            <h3>${p.name}</h3>
            <span class="popup-sub">${p.province}</span>
          </div>
          <div class="popup-body">
            <div class="popup-row">
              <span class="popup-label">Curah Hujan Terkini:</span>
              <strong>${p.current_rainfall_mm_hr} mm/jam</strong>
            </div>
            <div class="popup-row">
              <span class="popup-label">Kategori BMKG:</span>
              <span>${p.category}</span>
            </div>
            <div class="popup-row">
              <span class="popup-label">Ambang P99:</span>
              <strong>${p.p99_threshold_mm_hr} mm/jam</strong>
            </div>
            <div class="popup-row">
              <span class="popup-label">Status P99:</span>
              <strong style="color:${p.is_p99_exceeded ? '#ef4444' : '#10b981'};">
                ${p.is_p99_exceeded ? 'MELAMPAUI AMBANG P99 ⚠️' : 'Normal'}
              </strong>
            </div>
            <div class="popup-action">
              <strong>Rekomendasi Pemantauan:</strong><br/>
              <em>${p.recommendation}</em>
            </div>
          </div>
        </div>
      `;
      layer.bindPopup(popupHtml, { maxWidth: 320 });
    },
  }).addTo(homeMap);
  if (homeBasemapLayer) {
    homeBasemapLayer.bringToBack();
  }
}

// ========================================================
// MENU 2: ANALYSIS PAST FLOOD
// ========================================================

async function initPastMap() {
  if (pastMap) return;

  // Center of DAS Citarum, maxZoom limited to 16 for memory efficiency (RAM 4 GB)
  pastMap = L.map('past-map', {
    center: [-6.98, 107.64],
    zoom: 12,
    minZoom: 4,
    maxZoom: 16,
    zoomControl: true,
    attributionControl: false,
  });

  // Set explicit plain background
  const bg = currentTheme === 'light' ? '#ffffff' : '#0b0f17';
  pastMap.getContainer().style.backgroundColor = bg;

  // Local basemap from cached GeoJSON (no external tile server)
  try {
    const geojson = await fetchBasemap();
    pastBasemapLayer = L.geoJSON(geojson, {
      style: () => getBasemapStyle(currentTheme),
      interactive: false,
    }).addTo(pastMap);
    pastBasemapLayer.bringToBack();
  } catch (err) {
    console.error('Gagal memuat basemap lokal untuk Past Flood:', err);
  }
}

async function initPastEventsList() {
  try {
    const res = await fetch(`${API}/api/events`);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    const select = document.getElementById('event-select');
    if (!select || !data.events || data.events.length === 0) return;

    select.innerHTML = '';
    data.events.forEach(ev => {
      const opt = document.createElement('option');
      opt.value = ev.event_id;
      opt.textContent = `${ev.event_name} (${ev.lead_time_hours}h lead)`;
      if (ev.event_id === currentEventId) opt.selected = true;
      select.appendChild(opt);
    });
  } catch (err) {
    console.warn('Gagal memuat list events:', err);
  }
}

function onEventChange() {
  const select = document.getElementById('event-select');
  currentEventId = select.value;
  activeTierFilter = 0;
  _updateFilterButtonStyles();
  loadPastEventData();
}

async function loadPastEventData() {
  try {
    const [metaRes, villagesRes] = await Promise.all([
      fetch(`${API}/api/events/${encodeURIComponent(currentEventId)}`),
      fetch(`${API}/api/events/${encodeURIComponent(currentEventId)}/villages`),
    ]);

    if (!metaRes.ok) throw new Error(`Meta HTTP ${metaRes.status}`);
    if (!villagesRes.ok) throw new Error(`Villages HTTP ${villagesRes.status}`);

    pastMetaCache = await metaRes.json();
    pastVillagesCache = await villagesRes.json();

    renderPastHeaderAndMetrics(pastMetaCache);
    renderPastMap(pastVillagesCache);
    renderPastTable(pastVillagesCache);
  } catch (err) {
    console.error('Gagal memuat data event lampau:', err);
    document.getElementById('m-villages').textContent = 'Error';
    const tbody = document.getElementById('village-tbody');
    if (tbody) tbody.innerHTML = `<tr><td colspan="8" class="text-center text-muted">Gagal memuat data event (${err.message})</td></tr>`;
  }
}

function renderPastHeaderAndMetrics(meta) {
  let dateText = '—';
  if (meta.date_start || meta.date_forecast) {
    const d = new Date(meta.date_start || meta.date_forecast);
    if (!isNaN(d.getTime())) {
      dateText = d.toLocaleDateString('id-ID', { day: 'numeric', month: 'short', year: 'numeric' });
    }
  }
  document.getElementById('past-event-date').textContent = `Tanggal: ${dateText}`;
  document.getElementById('lead-time-badge').textContent = `Lead Time: ${meta.lead_time_hours || '—'} jam`;

  const summary = meta.alert_summary || {};
  document.getElementById('cnt-awas').textContent = summary['AWAS'] || 0;
  document.getElementById('cnt-siaga').textContent = summary['SIAGA'] || 0;
  document.getElementById('cnt-waspada').textContent = summary['WASPADA'] || 0;

  document.getElementById('m-villages').textContent = `${meta.affected_villages || 0} desa`;
  document.getElementById('m-pop').textContent = (meta.affected_population_est || 0).toLocaleString('id-ID') + ' jiwa';
  document.getElementById('m-roads').textContent = `${meta.affected_roads_km || 0} km`;
  document.getElementById('m-rainfall').textContent = `${meta.total_rainfall_mm || 0} mm`;
  document.getElementById('m-peak').textContent = `${meta.peak_rainfall_mm_hr || 0} mm/j`;
  document.getElementById('m-lead').textContent = `${meta.lead_time_hours || 0} jam`;
}

function renderPastMap(geojson) {
  if (pastVillageLayer && pastMap) {
    pastMap.removeLayer(pastVillageLayer);
  }

  if (!geojson || !geojson.features || geojson.features.length === 0 || !pastMap) return;

  pastVillageLayer = L.geoJSON(geojson, {
    style: feature => {
      const tier = feature.properties.alert_tier || 1;
      const color = TIER_COLORS[tier] || '#FFC107';
      return {
        fillColor: color,
        weight: 2,
        opacity: 1,
        color: '#ffffff',
        fillOpacity: 0.65,
      };
    },
    onEachFeature: (feature, layer) => {
      const p = feature.properties;
      const color = TIER_COLORS[p.alert_tier] || '#FFC107';

      const popupHtml = `
        <div class="popup-box">
          <div class="popup-header" style="border-left: 4px solid ${color};">
            <h3>${p.nama_desa || 'Desa'}</h3>
            <span class="popup-sub">Kec. ${p.kecamatan || '-'}, ${p.kabupaten || '-'}</span>
          </div>
          <div class="popup-body">
            <div class="popup-row">
              <span class="popup-label">Tingkat Alert:</span>
              <span class="popup-badge" style="background:${color}; color:#fff;">${p.alert_label || 'WASPADA'}</span>
            </div>
            <div class="popup-row">
              <span class="popup-label">Kedalaman Banjir:</span>
              <strong>${p.flood_depth_m !== undefined ? p.flood_depth_m + ' m' : '-'}</strong>
            </div>
            <div class="popup-row">
              <span class="popup-label">Warga Terpapar:</span>
              <strong>${(p.pop_exposed || 0).toLocaleString('id-ID')} jiwa</strong>
            </div>
            <div class="popup-row">
              <span class="popup-label">Jalan Terendam:</span>
              <strong>${p.road_flooded_km !== undefined ? p.road_flooded_km + ' km' : '-'}</strong>
            </div>
            <div class="popup-row">
              <span class="popup-label">Lead Time:</span>
              <strong>${p.lead_time_h || '-'} jam</strong>
            </div>
            <div class="popup-action">
              <strong>SOP Tindakan BPBD:</strong><br/>
              <em>${p.action || 'Monitoring aktif'}</em>
            </div>
          </div>
        </div>
      `;
      layer.bindPopup(popupHtml, { maxWidth: 300 });

      layer.on({
        mouseover: e => {
          e.target.setStyle({ weight: 4, color: '#38bdf8', fillOpacity: 0.85 });
          if (!L.Browser.ie && !L.Browser.opera && !L.Browser.edge) {
            e.target.bringToFront();
          }
        },
        mouseout: e => {
          pastVillageLayer.resetStyle(e.target);
        },
      });
    },
  }).addTo(pastMap);
  if (pastBasemapLayer) {
    pastBasemapLayer.bringToBack();
  }

  try {
    const bounds = pastVillageLayer.getBounds();
    if (bounds.isValid()) {
      pastMap.fitBounds(bounds.pad(0.12));
    }
  } catch (e) {
    console.warn('Could not fit bounds on past map:', e);
  }
}

function renderPastTable(geojson) {
  const tbody = document.getElementById('village-tbody');
  tbody.innerHTML = '';

  if (!geojson || !geojson.features || geojson.features.length === 0) {
    tbody.innerHTML = '<tr><td colspan="8" class="text-center text-muted">Tidak ada data desa</td></tr>';
    return;
  }

  let features = geojson.features;
  if (activeTierFilter > 0) {
    features = features.filter(f => f.properties.alert_tier === activeTierFilter);
  }

  const sorted = [...features].sort((a, b) => {
    const ta = (b.properties.alert_tier || 0) - (a.properties.alert_tier || 0);
    if (ta !== 0) return ta;
    return (b.properties.flood_depth_m || 0) - (a.properties.flood_depth_m || 0);
  });

  if (sorted.length === 0) {
    tbody.innerHTML = `<tr><td colspan="8" class="text-center text-muted">Tidak ada desa untuk tier ${TIER_LABELS[activeTierFilter]}</td></tr>`;
    return;
  }

  sorted.forEach(f => {
    const p = f.properties;
    const tier = p.alert_tier || 1;
    const color = TIER_COLORS[tier] || '#FFC107';

    const tr = document.createElement('tr');
    tr.className = `row-tier-${tier}`;
    tr.innerHTML = `
      <td><strong>${p.nama_desa || '-'}</strong></td>
      <td>${p.kecamatan || '-'}</td>
      <td>
        <span class="tier-badge" style="background:${color};">
          ${p.alert_label || 'WASPADA'}
        </span>
      </td>
      <td class="text-right">${p.flood_depth_m !== undefined ? p.flood_depth_m : '-'} m</td>
      <td class="text-right">${(p.pop_exposed || 0).toLocaleString('id-ID')}</td>
      <td class="text-right">${p.road_flooded_km !== undefined ? p.road_flooded_km : '-'}</td>
      <td class="text-center">${p.lead_time_h || '-'} jam</td>
      <td class="action-cell" title="${p.action || ''}">${p.action || '-'}</td>
    `;

    tr.addEventListener('click', () => {
      if (f.geometry && f.geometry.coordinates && pastMap) {
        try {
          const tempLayer = L.geoJSON(f);
          pastMap.setView(tempLayer.getBounds().getCenter(), 14);

          if (pastVillageLayer) {
            pastVillageLayer.eachLayer(layer => {
              if (layer.feature && layer.feature.properties.desa_id === p.desa_id) {
                layer.openPopup();
              }
            });
          }
        } catch (err) {
          console.warn('Zoom error:', err);
        }
      }
    });

    tbody.appendChild(tr);
  });
}

function filterTableByTier(tier) {
  activeTierFilter = tier;
  _updateFilterButtonStyles();
  if (pastVillagesCache) {
    renderPastTable(pastVillagesCache);
  }
}

function _updateFilterButtonStyles() {
  const btnAll = document.getElementById('btn-filter-all');
  const btnAwas = document.getElementById('btn-filter-awas');
  const btnSiaga = document.getElementById('btn-filter-siaga');
  const btnWaspada = document.getElementById('btn-filter-waspada');

  [btnAll, btnAwas, btnSiaga, btnWaspada].forEach(b => b && b.classList.remove('active'));

  if (activeTierFilter === 3 && btnAwas) btnAwas.classList.add('active');
  else if (activeTierFilter === 2 && btnSiaga) btnSiaga.classList.add('active');
  else if (activeTierFilter === 1 && btnWaspada) btnWaspada.classList.add('active');
  else if (btnAll) btnAll.classList.add('active');
}

function downloadReport() {
  const url = `${API}/api/events/${encodeURIComponent(currentEventId)}/report.pdf`;
  window.open(url, '_blank');
}

// ============ PIPELINE TRIGGER & STATUS POLLING ============
async function triggerPipelineRun() {
  const btn = document.getElementById('btn-run-pipeline');
  btn.disabled = true;
  btn.textContent = 'Memulai...';

  try {
    const res = await fetch(`${API}/api/pipeline/run`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        event_id: currentEventId,
        steps: ['05_impact', '06_report'],
      }),
    });

    const data = await res.json();
    if (!res.ok && res.status !== 409) {
      throw new Error(data.message || data.detail || 'Gagal memulai pipeline');
    }

    startPipelineStatusPolling();
  } catch (err) {
    alert(`Error: ${err.message}`);
    btn.disabled = false;
    btn.textContent = '⚡ Jalankan Pipeline';
  }
}

function startPipelineStatusPolling() {
  if (pipelinePollInterval) clearInterval(pipelinePollInterval);
  updatePipelineStatus();
  pipelinePollInterval = setInterval(updatePipelineStatus, 2000);
}

async function updatePipelineStatus() {
  try {
    const res = await fetch(`${API}/api/pipeline/status`);
    if (!res.ok) return;
    const state = await res.json();

    const bar = document.getElementById('pipeline-status-bar');
    const text = document.getElementById('pipeline-status-text');
    const stepText = document.getElementById('pipeline-step-text');
    const progressBar = document.getElementById('pipeline-progress-bar');
    const pctText = document.getElementById('pipeline-pct-text');
    const btn = document.getElementById('btn-run-pipeline');
    const logPre = document.getElementById('pipeline-logs-content');

    if (state.logs_tail && state.logs_tail.length > 0) {
      logPre.textContent = state.logs_tail.join('\n');
    }

    const pct = state.progress_percent || 0;
    progressBar.style.width = `${pct}%`;
    pctText.textContent = `${pct}%`;

    bar.className = `pipeline-status-bar status-${state.status}`;

    if (state.status === 'running') {
      text.textContent = `Pipeline Berjalan (${state.event_id || currentEventId})`;
      stepText.textContent = state.current_step || 'Memproses...';
      btn.disabled = true;
      btn.textContent = '⏳ Sedang Proses...';
    } else if (state.status === 'completed') {
      text.textContent = 'Pipeline Selesai ✓';
      stepText.textContent = 'Sukses';
      btn.disabled = false;
      btn.textContent = '⚡ Jalankan Ulang';
      clearInterval(pipelinePollInterval);
      pipelinePollInterval = null;
      loadPastEventData();
    } else if (state.status === 'failed') {
      text.textContent = 'Pipeline Gagal ✕';
      stepText.textContent = state.error ? state.error.substring(0, 30) : 'Error';
      btn.disabled = false;
      btn.textContent = '⚡ Coba Lagi';
      clearInterval(pipelinePollInterval);
      pipelinePollInterval = null;
    } else {
      text.textContent = 'Status Pipeline: Idle';
      stepText.textContent = '';
      btn.disabled = false;
      btn.textContent = '⚡ Jalankan Pipeline';
      if (pipelinePollInterval) {
        clearInterval(pipelinePollInterval);
        pipelinePollInterval = null;
      }
    }
  } catch (err) {
    console.warn('Status poll error:', err);
  }
}

function toggleLogs() {
  const drawer = document.getElementById('pipeline-log-drawer');
  drawer.classList.toggle('hidden');
}

// ============ INIT ON LOAD ============
document.addEventListener('DOMContentLoaded', async () => {
  // Apply saved or default theme
  applyTheme();

  // Init Maps with local basemap
  await Promise.all([initHomeMap(), initPastMap()]);

  // Load Data
  await loadCurrentRainfallData();
  await initPastEventsList();
  await loadPastEventData();
  await updatePipelineStatus();
});