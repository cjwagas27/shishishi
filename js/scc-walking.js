/* DormFinder — SCC walking routes (OpenRouteService via Flask; key stays on server). */
(function (global) {
  const DEFAULT_SCC = {
    key: 'scc',
    name: "St. Cecilia's College",
    address: 'Natalio B. Bacalso South National Highway, Minglanilla, Cebu, Philippines',
    lat: 10.244691,
    lon: 123.794411,
  };

  const state = {
    school: Object.assign({}, DEFAULT_SCC),
    orsConfigured: false,
    byId: Object.create(null),
    routeMap: null,
    routeLayer: null,
    dormMarker: null,
    schoolMarker: null,
  };

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function formatDistance(meters) {
    const m = Number(meters);
    if (!Number.isFinite(m) || m < 0) return '';
    if (m < 1000) return `${Math.round(m)} m`;
    return `${(m / 1000).toFixed(m < 10000 ? 2 : 1)} km`;
  }

  function formatDuration(seconds) {
    const s = Number(seconds);
    if (!Number.isFinite(s) || s < 0) return '';
    const mins = Math.max(1, Math.round(s / 60));
    if (mins < 60) return `${mins} min`;
    const h = Math.floor(mins / 60);
    const rem = mins % 60;
    return rem ? `${h} h ${rem} min` : `${h} h`;
  }

  function distanceLabel(meters) {
    const d = formatDistance(meters);
    return d ? `${d} walking distance to SCC` : '';
  }

  function durationLabel(seconds) {
    const t = formatDuration(seconds);
    return t ? `Approximately ${t}` : '';
  }

  function applyRouteToProperty(property, route) {
    if (!property || !route) return property;
    property.walkDistanceM = route.distanceM;
    property.walkDurationS = route.durationS;
    state.byId[String(route.propertyId || property.id)] = {
      distanceM: route.distanceM,
      durationS: route.durationS,
      geometry: route.geometry || null,
      property: route.property || { lat: property.lat, lon: property.lon },
      school: route.school || state.school,
      propertyName: route.propertyName || property.name,
    };
    if (route.school) state.school = route.school;
    return property;
  }

  async function fetchJson(url, options) {
    const res = await fetch(url, options);
    let data = {};
    try { data = await res.json(); } catch (e) { data = {}; }
    return { res, data };
  }

  async function loadSchool() {
    try {
      const { res, data } = await fetchJson('/api/scc');
      if (res.ok && data.success && data.school) {
        state.school = data.school;
        state.orsConfigured = !!data.orsConfigured;
      }
    } catch (e) { /* keep defaults */ }
    return state.school;
  }

  async function ensureSummaries(propertyIds) {
    const ids = (propertyIds || []).map(Number).filter((n) => Number.isFinite(n));
    if (!ids.length) return [];
    const { res, data } = await fetchJson('/api/walking-routes/ensure', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ propertyIds: ids }),
    });
    if (data.school) state.school = data.school;
    state.orsConfigured = !!data.orsConfigured;
    if (!res.ok || !data.success) {
      const err = new Error((data && data.message) || 'Could not load walking distances.');
      err.status = res.status;
      err.payload = data;
      throw err;
    }
    (data.routes || []).forEach((route) => {
      state.byId[String(route.propertyId)] = Object.assign({}, state.byId[String(route.propertyId)] || {}, {
        distanceM: route.distanceM,
        durationS: route.durationS,
      });
    });
    return data.routes || [];
  }

  async function getRoute(propertyId, { geometry = true } = {}) {
    const key = String(propertyId);
    const cached = state.byId[key];
    if (cached && cached.geometry && geometry) {
      return Object.assign({ propertyId: Number(propertyId), school: state.school }, cached);
    }
    const qs = geometry ? 'geometry=1' : 'geometry=0';
    const { res, data } = await fetchJson(`/api/properties/${encodeURIComponent(propertyId)}/walking-route?${qs}`);
    if (data.school) state.school = data.school;
    if (data.route && data.route.school) state.school = data.route.school;
    state.orsConfigured = !!(data.orsConfigured || (data.route && data.route.orsConfigured));
    if (!res.ok || !data.success || !data.route) {
      const err = new Error((data && data.message) || 'Could not load the walking route.');
      err.status = res.status;
      err.payload = data;
      throw err;
    }
    state.byId[key] = {
      distanceM: data.route.distanceM,
      durationS: data.route.durationS,
      geometry: data.route.geometry || (cached && cached.geometry) || null,
      property: data.route.property,
      school: data.route.school || state.school,
      propertyName: data.route.propertyName,
    };
    return data.route;
  }

  function cardWalkHtml(property) {
    const meters = property && property.walkDistanceM;
    const seconds = property && property.walkDurationS;
    if (meters == null || seconds == null) {
      return `<div class="scc-distance scc-distance-pending" data-walk-id="${esc(property && property.id)}"><i class="fa-solid fa-person-walking"></i> Walking distance to SCC…</div>`;
    }
    return `<div class="scc-distance" data-walk-id="${esc(property && property.id)}"><i class="fa-solid fa-person-walking"></i> ${esc(distanceLabel(meters))}<span class="scc-walk-time">${esc(durationLabel(seconds))}</span></div>`;
  }

  function ensureModal() {
    let modal = document.getElementById('dfSccRouteModal');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = 'dfSccRouteModal';
    modal.className = 'df-scc-route-modal';
    modal.setAttribute('aria-hidden', 'true');
    modal.innerHTML = `
      <div class="df-scc-route-backdrop" data-scc-close="1"></div>
      <div class="df-scc-route-sheet" role="dialog" aria-modal="true" aria-labelledby="dfSccRouteTitle">
        <div class="df-scc-route-head">
          <div>
            <div class="df-scc-route-kicker">Walking route</div>
            <h3 id="dfSccRouteTitle">To St. Cecilia's College</h3>
            <p id="dfSccRouteSub" class="df-scc-route-sub"></p>
          </div>
          <button type="button" class="df-scc-route-close" data-scc-close="1" aria-label="Close"><i class="fa-solid fa-xmark"></i></button>
        </div>
        <div class="df-scc-route-stats">
          <div><span>Distance</span><strong id="dfSccRouteDistance">—</strong></div>
          <div><span>Walking time</span><strong id="dfSccRouteDuration">—</strong></div>
          <div><span>Destination</span><strong>St. Cecilia's College</strong></div>
        </div>
        <div id="dfSccRouteMap" class="df-scc-route-map" aria-label="Walking route map"></div>
        <div id="dfSccRouteStatus" class="df-scc-route-status"></div>
      </div>`;
    document.body.appendChild(modal);
    // Clicks often hit the <i> inside the close button, so use closest().
    modal.addEventListener('click', (e) => {
      if (e.target && e.target.closest('[data-scc-close="1"]')) closeRouteModal();
    });
    const closeBtn = modal.querySelector('.df-scc-route-close');
    if (closeBtn) {
      closeBtn.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        closeRouteModal();
      });
    }
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && modal.classList.contains('open')) closeRouteModal();
    });
    return modal;
  }

  function closeRouteModal() {
    const modal = document.getElementById('dfSccRouteModal');
    if (!modal) return;
    modal.classList.remove('open');
    modal.setAttribute('aria-hidden', 'true');
    document.body.style.overflow = '';
  }

  function drawRouteOnMap(route) {
    if (typeof L === 'undefined') return;
    const mapEl = document.getElementById('dfSccRouteMap');
    if (!mapEl) return;
    const dorm = route.property || {};
    const school = route.school || state.school;
    if (!state.routeMap) {
      state.routeMap = L.map(mapEl, { scrollWheelZoom: false });
      L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>',
      }).addTo(state.routeMap);
      state.routeMap.on('click', () => state.routeMap.scrollWheelZoom.enable());
    }
    if (state.routeLayer) {
      state.routeMap.removeLayer(state.routeLayer);
      state.routeLayer = null;
    }
    if (state.dormMarker) state.routeMap.removeLayer(state.dormMarker);
    if (state.schoolMarker) state.routeMap.removeLayer(state.schoolMarker);

    const dormIcon = L.divIcon({
      className: '',
      html: '<div class="df-pin"></div>',
      iconSize: [30, 30],
      iconAnchor: [15, 30],
    });
    const schoolIcon = L.divIcon({
      className: 'df-campus-marker',
      html: '<div class="df-campus-pin"><i class="fa-solid fa-graduation-cap"></i></div>',
      iconSize: [30, 30],
      iconAnchor: [15, 30],
    });
    state.dormMarker = L.marker([dorm.lat, dorm.lon], { icon: dormIcon })
      .addTo(state.routeMap)
      .bindTooltip(route.propertyName || 'Dormitory', { direction: 'top', offset: [0, -28] });
    state.schoolMarker = L.marker([school.lat, school.lon], { icon: schoolIcon })
      .addTo(state.routeMap)
      .bindTooltip("St. Cecilia's College", { permanent: true, direction: 'right', offset: [8, -18], className: 'df-scc-name-tooltip' });

    if (route.geometry) {
      state.routeLayer = L.geoJSON(route.geometry, {
        style: { color: '#2563eb', weight: 5, opacity: 0.9 },
      }).addTo(state.routeMap);
      state.routeMap.fitBounds(state.routeLayer.getBounds(), { padding: [36, 36], maxZoom: 16 });
    } else {
      state.routeMap.fitBounds([[dorm.lat, dorm.lon], [school.lat, school.lon]], { padding: [36, 36], maxZoom: 15 });
    }
    setTimeout(() => state.routeMap.invalidateSize(), 80);
  }

  async function openRouteModal(propertyOrId) {
    const propertyId = typeof propertyOrId === 'object' ? propertyOrId.id : propertyOrId;
    const propertyName = typeof propertyOrId === 'object' ? (propertyOrId.name || 'Dormitory') : 'Dormitory';
    const modal = ensureModal();
    modal.classList.add('open');
    modal.setAttribute('aria-hidden', 'false');
    document.body.style.overflow = 'hidden';
    document.getElementById('dfSccRouteTitle').textContent = propertyName;
    document.getElementById('dfSccRouteSub').textContent = 'Actual pedestrian route to St. Cecilia\'s College';
    document.getElementById('dfSccRouteDistance').textContent = '…';
    document.getElementById('dfSccRouteDuration').textContent = '…';
    document.getElementById('dfSccRouteStatus').textContent = 'Loading walking route…';
    try {
      const route = await getRoute(propertyId, { geometry: true });
      document.getElementById('dfSccRouteDistance').textContent = formatDistance(route.distanceM) || '—';
      document.getElementById('dfSccRouteDuration').textContent = formatDuration(route.durationS) || '—';
      document.getElementById('dfSccRouteStatus').textContent = 'Route follows mapped roads and footpaths (OSRM pedestrian routing).';
      drawRouteOnMap(route);
      return route;
    } catch (err) {
      document.getElementById('dfSccRouteDistance').textContent = '—';
      document.getElementById('dfSccRouteDuration').textContent = '—';
      document.getElementById('dfSccRouteStatus').textContent = err.message || 'Could not load the walking route.';
      throw err;
    }
  }

  async function paintRouteOnDetailMap(mapApi, property, opts) {
    const options = opts || {};
    const statusEl = options.statusEl;
    if (!mapApi || !mapApi.map || !property) return null;
    if (statusEl) statusEl.textContent = 'Loading walking route…';
    try {
      const route = await getRoute(property.id, { geometry: true });
      applyRouteToProperty(property, route);
      if (mapApi.routeLayer) {
        mapApi.map.removeLayer(mapApi.routeLayer);
        mapApi.routeLayer = null;
      }
      if (route.geometry) {
        mapApi.routeLayer = L.geoJSON(route.geometry, {
          style: { color: '#2563eb', weight: 5, opacity: 0.9 },
        }).addTo(mapApi.map);
        mapApi.map.fitBounds(mapApi.routeLayer.getBounds(), { padding: [28, 28], maxZoom: 16 });
      }
      if (statusEl) {
        statusEl.textContent = `${distanceLabel(route.distanceM)} · ${durationLabel(route.durationS)}`;
      }
      setTimeout(() => mapApi.map.invalidateSize(), 80);
      return route;
    } catch (err) {
      if (statusEl) statusEl.textContent = err.message || 'Walking route unavailable';
      return null;
    }
  }

  async function hydrateProperties(properties, { onUpdate } = {}) {
    const list = Array.isArray(properties) ? properties : [];
    list.forEach((p) => {
      const cached = state.byId[String(p.id)];
      if (cached && p.walkDistanceM == null) {
        p.walkDistanceM = cached.distanceM;
        p.walkDurationS = cached.durationS;
      }
    });
    const missing = list.filter((p) => p && p.lat != null && p.lon != null && (p.walkDistanceM == null || p.walkDurationS == null));
    if (!missing.length) {
      if (typeof onUpdate === 'function') onUpdate(list);
      return list;
    }
    try {
      const routes = await ensureSummaries(missing.map((p) => p.id));
      const byId = Object.create(null);
      routes.forEach((r) => { byId[String(r.propertyId)] = r; });
      list.forEach((p) => {
        const r = byId[String(p.id)];
        if (r) {
          p.walkDistanceM = r.distanceM;
          p.walkDurationS = r.durationS;
        }
      });
    } catch (e) {
      /* cards keep pending label; View Route still tries individually */
    }
    if (typeof onUpdate === 'function') onUpdate(list);
    return list;
  }

  global.DfSccWalking = {
    state,
    DEFAULT_SCC,
    loadSchool,
    ensureSummaries,
    getRoute,
    hydrateProperties,
    applyRouteToProperty,
    cardWalkHtml,
    distanceLabel,
    durationLabel,
    formatDistance,
    formatDuration,
    openRouteModal,
    closeRouteModal,
    paintRouteOnDetailMap,
    esc,
  };
})(window);
