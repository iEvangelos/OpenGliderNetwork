/* OGN Tracker — map, live view and historical playback.
 *
 * Two modes share one renderer. Live polls /api/live for the newest position of
 * every aircraft; playback loads a whole time range up front and animates a
 * virtual clock across it, interpolating between fixes.
 *
 * Loading the range up front is affordable only because the server buckets it:
 * resolution coarsens with range length, so a 20-hour request returns fewer
 * points than a 10-minute one. Without that a peak hour would be ~19 MB of JSON.
 */

const API = "/api";

// Any MapLibre style URL. Swap for a Mapbox style (plus a token) or a
// self-hosted one by setting this at build time; nothing else depends on it.
const MAP_STYLE = "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json";

const LIVE_POLL_MS = 3000;
const TRAIL_MS = 5 * 60 * 1000;      // how much history to draw behind an aircraft
const FIT_PADDING = 60;

// One colour for every aircraft; altitude is in the details panel instead.
const AIRCRAFT_COLOUR = "#e6edf3";
const SELECTED_COLOUR = "#ffd166";
const TRAIL_COLOUR = "#8b949e";

// The "-flat" variants are single paths filled with currentColor and carrying a
// dark stroke behind the fill (paint-order="stroke"), which is what keeps them
// readable over both water and terrain. The non-flat variants bake in an amber
// fill and a drop shadow, so they cannot be tinted per state - the selected
// colour would clash with their own.
const ICON_SOURCES = {
  glider: "icons/glider-flat.svg",
  light: "icons/light-aircraft-flat.svg",
};

// Each icon is registered twice, once per state, because tinting at draw time
// would need SDF images and SDF discards the outline that makes them legible.
const ICON_TINTS = [["", AIRCRAFT_COLOUR], ["-selected", SELECTED_COLOUR]];

// Rasterised well above display size: the glider's wingspan is thin and
// scaling a small bitmap up makes it mush. 128px at pixelRatio 2 gives a
// 64 CSS px image drawn at roughly 32px, so it stays crisp on retina.
const ICON_PIXELS = 128;

// OGN aircraft type -> icon. Everything else keeps the generic arrow: drawing a
// light aircraft for a helicopter or a balloon would be worse than an honest
// abstract marker.
const ICON_FOR_TYPE = {
  1: "glider",       // glider / motor glider
  2: "light",        // tow plane
  5: "light",        // drop plane
  8: "light",        // powered aircraft
};
const iconFor = (type) => ICON_FOR_TYPE[type] ?? "generic";

// OGN aircraft type codes. 10 and 14 are unallocated in the specification but
// do appear in the feed, so they are listed rather than silently unlabelled.
const AIRCRAFT_TYPES = {
  0: "Unknown", 1: "Glider", 2: "Tow plane", 3: "Helicopter", 4: "Parachute",
  5: "Drop plane", 6: "Hang glider", 7: "Paraglider", 8: "Powered aircraft",
  9: "Jet / turboprop", 10: "Reserved (10)", 11: "Balloon", 12: "Airship",
  13: "UAV", 14: "Reserved (14)", 15: "Static object",
};

// Transmission sources, as derived by the API from dstcall. beacon_type cannot
// be used here: the parser collapses ADS-B, ADS-L and plain APRS all into
// "unknown", which would make an ADS-B filter impossible.
const SOURCES = [
  "FLARM", "ADS-B", "ADS-L", "APRS", "PilotAware", "SafeSky", "FANET",
  "OGN tracker", "Naviter", "FlyMaster", "Capturs", "LT24", "MicroTrak",
  "Skylines", "Spider", "SPOT", "InReach", "Other",
];

const state = {
  mode: "live",
  live: null,               // last /live payload
  playback: null,           // { tracks, startMs, endMs, resolution }
  clock: 0,                 // virtual time in playback, epoch ms
  playing: false,
  speed: 1,
  selected: null,           // address
  lastFrame: 0,
  fitted: false,
  // Empty set means "no restriction". Storing exclusions rather than
  // inclusions means a source that appears for the first time is visible by
  // default instead of silently hidden.
  hiddenTypes: new Set(),
  hiddenSources: new Set(),
};

const $ = (id) => document.getElementById(id);

/* ------------------------------------------------------------------ map -- */

const map = new maplibregl.Map({
  container: "map",
  style: MAP_STYLE,
  center: [-0.6, 51.5],
  zoom: 7,
  attributionControl: { compact: true },
});
map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
map.addControl(new maplibregl.ScaleControl({ unit: "metric" }), "bottom-right");

map.on("error", (e) => {
  // A style that fails to load leaves a blank page with no explanation, which
  // looks identical to "there is no data".
  const message = e?.error?.message || "map error";
  if (/style|sprite|glyphs|tiles/i.test(message)) {
    showError(`Basemap failed to load (${message}). Aircraft data is unaffected — check MAP_STYLE in app.js.`);
  }
});

map.on("load", async () => {
  hidePlaceLabels();
  await loadIcons();

  map.addSource("trails", emptySource());
  map.addLayer({
    id: "trails",
    type: "line",
    source: "trails",
    layout: { "line-cap": "round", "line-join": "round" },
    paint: {
      "line-color": ["case", selectedFilter(), SELECTED_COLOUR, TRAIL_COLOUR],
      "line-width": ["case", selectedFilter(), 3, 1.4],
      "line-opacity": ["case", selectedFilter(), 0.95, 0.4],
    },
  });

  map.addSource("receivers", emptySource());
  map.addLayer({
    id: "receivers",
    type: "circle",
    source: "receivers",
    paint: {
      "circle-radius": 4,
      "circle-color": ["case", ["get", "online"], "#4ce0b3", "#6e7681"],
      "circle-opacity": 0.85,
      "circle-stroke-width": 1,
      "circle-stroke-color": "#0d1117",
    },
  });

  map.addSource("aircraft", emptySource());
  map.addLayer({
    id: "aircraft",
    type: "symbol",
    source: "aircraft",
    layout: {
      // Picks the per-type icon and its state variant in one expression, so
      // selecting an aircraft is a style change rather than a re-render.
      "icon-image": ["concat", ["get", "icon"],
                     ["case", selectedFilter(), "-selected", ""]],
      "icon-rotate": ["get", "track"],
      "icon-rotation-alignment": "map",
      "icon-allow-overlap": true,
      "icon-size": ["case", selectedFilter(), 0.68, 0.5],
      "text-field": ["get", "label"],
      "text-font": ["Open Sans Regular", "Noto Sans Regular"],
      "text-size": 11,
      "text-offset": [0, 1.2],
      "text-anchor": "top",
      "text-allow-overlap": false,
      "text-optional": true,
    },
    paint: {
      "text-color": ["case", selectedFilter(), SELECTED_COLOUR, "#e6edf3"],
      "text-halo-color": "#0d1117",
      "text-halo-width": 1.5,
      // A bare hex address is not an identity, so it is de-emphasised rather
      // than competing with real registrations for attention.
      "text-opacity": ["case", ["get", "hasIdentity"], 1, 0.45],
    },
  });

  map.on("click", "aircraft", (e) => select(e.features[0].properties.address));
  map.on("click", "receivers", (e) => {
    const p = e.features[0].properties;
    new maplibregl.Popup({ closeButton: false })
      .setLngLat(e.lngLat)
      .setHTML(
        `<strong>${escapeHtml(p.name)}</strong><br>` +
        `<span class="muted">${p.online === "true" || p.online === true ? "online" : "offline"}` +
        `${p.altitude != null && p.altitude !== "" ? ` · ${Math.round(p.altitude)} m` : ""}</span>`
      )
      .addTo(map);
  });
  for (const layer of ["aircraft", "receivers"]) {
    map.on("mouseenter", layer, () => (map.getCanvas().style.cursor = "pointer"));
    map.on("mouseleave", layer, () => (map.getCanvas().style.cursor = ""));
  }
  map.on("click", (e) => {
    if (!map.queryRenderedFeatures(e.point, { layers: ["aircraft"] }).length) select(null);
  });

  // Must come after the sources exist. Called before load, setData was a no-op
  // on an undefined source and the stations silently never appeared.
  buildFilterPanels();
  applyFilters();

  refreshReceivers();
  setInterval(refreshReceivers, 60000);

  startLive();
  requestAnimationFrame(tick);
});

const emptySource = () => ({
  type: "geojson",
  data: { type: "FeatureCollection", features: [] },
});

const selectedFilter = () => ["==", ["get", "address"], ["literal", ""]];

/** Registers every icon, in both states, before the layer that references them.
 *
 * A missing icon-image renders nothing at all, so a failed fetch would silently
 * blank whole categories of aircraft rather than degrading. Anything that fails
 * falls back to the generic arrow and says so.
 */
async function loadIcons() {
  for (const [suffix, colour] of ICON_TINTS) {
    map.addImage(`generic${suffix}`, triangleIcon(colour), { pixelRatio: 2 });
  }

  for (const [name, url] of Object.entries(ICON_SOURCES)) {
    try {
      const response = await fetch(url);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const svg = await response.text();
      for (const [suffix, colour] of ICON_TINTS) {
        map.addImage(`${name}${suffix}`, await rasterise(svg, colour), { pixelRatio: 2 });
      }
    } catch (e) {
      console.warn(`icon "${name}" failed to load`, e);
      showError(`Aircraft icon "${name}" failed to load; using the default marker.`);
      for (const [suffix, colour] of ICON_TINTS) {
        if (!map.hasImage(`${name}${suffix}`)) {
          map.addImage(`${name}${suffix}`, triangleIcon(colour), { pixelRatio: 2 });
        }
      }
    }
  }
}

/** Rasterise an SVG at a fixed size, substituting its currentColor fill.
 *
 * The substitution has to happen in the source text: an SVG loaded through an
 * <img> is an isolated document, so currentColor resolves against its own
 * `color` property - black - rather than anything on the host page.
 */
function rasterise(svgText, colour, size = ICON_PIXELS) {
  return new Promise((resolve, reject) => {
    const blob = new Blob([svgText.replaceAll("currentColor", colour)],
                          { type: "image/svg+xml" });
    const url = URL.createObjectURL(blob);
    const image = new Image();
    image.onload = () => {
      const canvas = document.createElement("canvas");
      canvas.width = canvas.height = size;
      const ctx = canvas.getContext("2d");
      ctx.drawImage(image, 0, 0, size, size);
      URL.revokeObjectURL(url);
      resolve(ctx.getImageData(0, 0, size, size));
    };
    image.onerror = (e) => { URL.revokeObjectURL(url); reject(e); };
    image.src = url;
  });
}

/** Generic marker for aircraft types with no dedicated icon.
 *
 * Drawn rather than fetched so it is always available, including as the
 * fallback when an SVG cannot be loaded. Points north; the layer rotates it by
 * heading, which is the same convention the supplied icons are drawn to.
 */
function triangleIcon(colour, size = ICON_PIXELS) {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext("2d");
  const u = size / 64;
  ctx.beginPath();
  ctx.moveTo(32 * u, 14 * u);
  ctx.lineTo(46 * u, 48 * u);
  ctx.lineTo(32 * u, 40 * u);
  ctx.lineTo(18 * u, 48 * u);
  ctx.closePath();
  // Same treatment as the supplied icons: a dark outline behind the fill, which
  // is what keeps a light marker readable over water as well as terrain.
  ctx.strokeStyle = "#231f0d";
  ctx.lineWidth = 3.2 * u;
  ctx.lineJoin = "round";
  ctx.stroke();
  ctx.fillStyle = colour;
  ctx.fill();
  return ctx.getImageData(0, 0, size, size);
}

/* ------------------------------------------------------------------ data -- */

async function api(path) {
  const response = await fetch(`${API}${path}`);
  if (!response.ok) {
    let detail = response.statusText;
    try { detail = (await response.json()).detail ?? detail; } catch { /* not json */ }
    throw new Error(detail);
  }
  return response.json();
}

async function refreshReceivers() {
  try {
    const data = await api("/receivers");
    map.getSource("receivers")?.setData({
      type: "FeatureCollection",
      features: data.receivers.map((r) => ({
        type: "Feature",
        geometry: { type: "Point", coordinates: [r.longitude, r.latitude] },
        properties: { name: r.name, online: r.online, altitude: r.altitude },
      })),
    });
  } catch (e) {
    console.warn("receivers unavailable", e);
  }
}

/* ------------------------------------------------------------------ live -- */

let livePoller = null;

function startLive() {
  stopLive();
  pollLive();
  livePoller = setInterval(pollLive, LIVE_POLL_MS);
}

function stopLive() {
  if (livePoller) clearInterval(livePoller);
  livePoller = null;
}

async function pollLive() {
  try {
    const [live, health] = await Promise.all([api("/live"), api("/health")]);
    state.live = live;
    setStatus(
      health.ingest_stalled
        ? `ingest stalled (${health.data_age_seconds}s)`
        : `${live.count} aircraft · live`,
      health.ingest_stalled ? "stalled" : ""
    );
    if (state.mode === "live") {
      renderAircraft(live.aircraft.map(toStateFromLive));
      maybeFit(live.aircraft);
    }
    clearError();
  } catch (e) {
    setStatus(`API error: ${e.message}`, "error");
  }
}

const toStateFromLive = (a) => ({
  address: a.address,
  lat: a.latitude, lon: a.longitude, alt: a.altitude,
  track: a.track, speed: a.ground_speed, climb: a.climb_rate,
  registration: a.registration, cn: a.competition_number,
  model: a.aircraft_model, identified: a.identified,
  type: a.aircraft_type, source: a.source, time: a.time,
});

/* -------------------------------------------------------------- playback -- */

async function loadPlayback() {
  const from = $("from").value, to = $("to").value;
  if (!from || !to) return showError("Pick both a start and an end time.");

  $("load").disabled = true;
  setStatus("loading…");
  try {
    // datetime-local has no timezone; the API treats a naive timestamp as UTC,
    // and the pickers are populated in UTC to match.
    const data = await api(`/playback?from=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}`);

    const tracks = data.tracks.map((t) => {
      const times = t.points.map((p) => Date.parse(p.t));
      return { ...t, times, points: t.points };
    }).filter((t) => t.times.length > 0);

    state.playback = {
      tracks,
      startMs: Date.parse(data.from),
      endMs: Date.parse(data.to),
      resolution: data.resolution_seconds,
    };
    state.clock = state.playback.startMs;
    state.playing = false;
    updatePlayButton();

    $("playback-summary").textContent =
      `${tracks.length} tracks · ${data.points.toLocaleString()} points · ${data.resolution_seconds}s`;
    setStatus(`${tracks.length} tracks loaded`);
    if (data.truncated) {
      showError("Response was truncated — narrow the range or the area to see everything.");
    } else {
      clearError();
    }

    state.fitted = false;
    maybeFit(tracks.flatMap((t) => t.points.map((p) => ({ latitude: p.lat, longitude: p.lon }))));
    renderPlaybackFrame();
  } catch (e) {
    showError(`Could not load playback: ${e.message}`);
    setStatus("load failed", "error");
  } finally {
    $("load").disabled = false;
  }
}

/** Position of one track at time `t`, interpolated between bracketing fixes. */
function positionAt(track, t) {
  const { times, points } = track;
  if (t < times[0] || t > times[times.length - 1]) return null;

  // Binary search for the last fix at or before t.
  let lo = 0, hi = times.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (times[mid] <= t) lo = mid; else hi = mid - 1;
  }
  const a = points[lo];
  if (lo === times.length - 1) return a;

  const b = points[lo + 1];
  const span = times[lo + 1] - times[lo];
  const f = span > 0 ? (t - times[lo]) / span : 0;
  return {
    lat: lerp(a.lat, b.lat, f),
    lon: lerp(a.lon, b.lon, f),
    alt: lerp(a.alt, b.alt, f),
    speed: lerp(a.speed, b.speed, f),
    climb: lerp(a.climb, b.climb, f),
    track: lerpAngle(a.track, b.track, f),
  };
}

const lerp = (a, b, f) => (a == null || b == null ? (a ?? b) : a + (b - a) * f);

/** Headings wrap at 360; a naive lerp from 350 to 10 spins the long way round. */
function lerpAngle(a, b, f) {
  if (a == null || b == null) return a ?? b;
  let delta = ((b - a + 540) % 360) - 180;
  return (a + delta * f + 360) % 360;
}

function renderPlaybackFrame() {
  const pb = state.playback;
  if (!pb) return;

  const aircraft = [];
  const trails = [];
  for (const track of pb.tracks) {
    const at = positionAt(track, state.clock);
    if (!at) continue;
    aircraft.push({
      address: track.address,
      lat: at.lat, lon: at.lon, alt: at.alt,
      track: at.track, speed: at.speed, climb: at.climb,
      registration: track.registration, cn: track.competition_number,
      model: track.aircraft_model, identified: track.identified,
      type: track.aircraft_type, source: track.source,
      time: new Date(state.clock).toISOString(),
    });

    if ($("show-trails").checked) {
      const since = state.clock - TRAIL_MS;
      const coords = [];
      for (let i = 0; i < track.times.length; i++) {
        if (track.times[i] > state.clock) break;
        if (track.times[i] >= since) coords.push([track.points[i].lon, track.points[i].lat]);
      }
      coords.push([at.lon, at.lat]);
      if (coords.length > 1) {
        trails.push({
          type: "Feature",
          geometry: { type: "LineString", coordinates: coords },
          properties: {
            address: track.address, alt: at.alt,
            type: track.aircraft_type ?? 0, source: track.source ?? "Other",
          },
        });
      }
    }
  }

  renderAircraft(aircraft);
  map.getSource("trails")?.setData({ type: "FeatureCollection", features: trails });

  const progress = (state.clock - pb.startMs) / (pb.endMs - pb.startMs);
  $("scrub").value = String(Math.round(progress * 1000));
  $("clock").textContent = new Date(state.clock).toISOString().replace("T", " ").slice(0, 19) + "Z";
}

/** Drives playback. Advancing by real elapsed time × speed keeps the animation
 *  honest on a slow frame instead of drifting. */
function tick(now) {
  if (state.playing && state.playback) {
    const elapsed = state.lastFrame ? now - state.lastFrame : 0;
    state.clock += elapsed * state.speed;
    if (state.clock >= state.playback.endMs) {
      state.clock = state.playback.endMs;
      state.playing = false;
      updatePlayButton();
    }
    renderPlaybackFrame();
  }
  state.lastFrame = now;
  requestAnimationFrame(tick);
}

/* -------------------------------------------------------------- renderer -- */

function renderAircraft(list) {
  state.rendered = list;
  updateFilterCounts();
  map.getSource("aircraft")?.setData({
    type: "FeatureCollection",
    features: list.map((a) => ({
      type: "Feature",
      geometry: { type: "Point", coordinates: [a.lon, a.lat] },
      properties: {
        address: a.address,
        alt: a.alt ?? 0,
        track: a.track ?? 0,
        type: a.type ?? 0,
        source: a.source ?? "Other",
        icon: iconFor(a.type),
        label: labelFor(a),
        hasIdentity: Boolean(a.registration || a.cn),
      },
    })),
  });
  if (state.selected) {
    const chosen = list.find((a) => a.address === state.selected);
    if (chosen) showDetails(chosen);
  }
}

// Registration first: it is the identity most people recognise. Competition
// number is a fallback for gliders that have one but no registration on file,
// and the hex device address is the last resort - rendered dimmer, since it is
// an identifier rather than an identity.
const labelFor = (a) => a.registration || a.cn || a.address;

function select(address) {
  state.selected = address;
  const filter = ["==", ["get", "address"], ["literal", address ?? ""]];
  map.setLayoutProperty("aircraft", "icon-size", ["case", filter, 0.68, 0.5]);
  map.setLayoutProperty("aircraft", "icon-image",
    ["concat", ["get", "icon"], ["case", filter, "-selected", ""]]);
  map.setPaintProperty("aircraft", "text-color", ["case", filter, SELECTED_COLOUR, "#e6edf3"]);
  map.setPaintProperty("trails", "line-color", ["case", filter, SELECTED_COLOUR, TRAIL_COLOUR]);
  map.setPaintProperty("trails", "line-width", ["case", filter, 3, 1.4]);
  map.setPaintProperty("trails", "line-opacity", ["case", filter, 0.95, 0.4]);

  if (!address) return $("details").setAttribute("hidden", "");
  const source = state.mode === "live"
    ? (state.live?.aircraft ?? []).map(toStateFromLive)
    : currentPlaybackStates();
  const chosen = source.find((a) => a.address === address);
  if (chosen) showDetails(chosen);
}

function currentPlaybackStates() {
  if (!state.playback) return [];
  return state.playback.tracks.flatMap((track) => {
    const at = positionAt(track, state.clock);
    return at ? [{
      address: track.address, ...at,
      registration: track.registration, cn: track.competition_number,
      model: track.aircraft_model, identified: track.identified,
      type: track.aircraft_type, source: track.source,
      time: new Date(state.clock).toISOString(),
    }] : [];
  });
}

function showDetails(a) {
  $("details").removeAttribute("hidden");
  $("d-title").textContent = a.registration || a.cn || a.address;
  $("d-subtitle").textContent = a.identified === false
    ? "identity withheld"
    : [a.model, a.cn && `CN ${a.cn}`].filter(Boolean).join(" · ") || "unidentified";
  $("d-alt").textContent = fmt(a.alt, 0, " m");
  $("d-speed").textContent = fmt(a.speed, 0, " km/h");
  $("d-track").textContent = a.track == null ? "—" : `${Math.round(a.track)}°`;
  $("d-climb").textContent = fmt(a.climb, 1, " m/s");
  $("d-address").textContent = a.address;
  $("d-type").textContent = AIRCRAFT_TYPES[a.type] ?? "—";
  $("d-time").textContent = a.time ? a.time.replace("T", " ").slice(0, 19) + "Z" : "—";
}

const fmt = (v, dp, unit) => (v == null ? "—" : `${Number(v).toFixed(dp)}${unit}`);

function maybeFit(points) {
  if (state.fitted || !points?.length) return;
  const bounds = new maplibregl.LngLatBounds();
  for (const p of points) {
    const lon = p.longitude ?? p.lon, lat = p.latitude ?? p.lat;
    if (lon != null && lat != null) bounds.extend([lon, lat]);
  }
  if (!bounds.isEmpty()) {
    map.fitBounds(bounds, { padding: FIT_PADDING, maxZoom: 11, duration: 600 });
    state.fitted = true;
  }
}

/* --------------------------------------------------------------- filters -- */

/** Hide settlement and POI names from the basemap.
 *
 * Matched by source-layer rather than by a list of layer ids, so a basemap
 * style update that renames or splits its label layers does not quietly bring
 * the town names back. Country, state and continent labels are kept - they give
 * orientation at low zoom without cluttering the airspace.
 */
function hidePlaceLabels() {
  const keep = /country|state|continent/;
  for (const layer of map.getStyle().layers) {
    if (layer.type !== "symbol") continue;
    const sourceLayer = layer["source-layer"];
    const isSettlement = sourceLayer === "place" && !keep.test(layer.id);
    if (isSettlement || sourceLayer === "poi" || sourceLayer === "housenumber") {
      map.setLayoutProperty(layer.id, "visibility", "none");
    }
  }
}

function buildFilterPanels() {
  const types = Object.entries(AIRCRAFT_TYPES).map(([code, name]) => [Number(code), name]);
  fillPanel($("options-type"), types, state.hiddenTypes, "type");
  fillPanel($("options-source"), SOURCES.map((s) => [s, s]), state.hiddenSources, "source");
}

function fillPanel(container, entries, hidden, kind) {
  container.innerHTML = "";
  for (const [value, name] of entries) {
    const label = document.createElement("label");
    label.dataset.value = String(value);
    const box = document.createElement("input");
    box.type = "checkbox";
    // Browsers restore checkbox state across a reload and fire change events
    // doing so, which this handler would read as a deliberate user action -
    // leaving filters applied that the page never showed being set. Opting out
    // makes a reload start from a known state.
    box.autocomplete = "off";
    box.checked = !hidden.has(value);
    box.onchange = () => {
      if (box.checked) hidden.delete(value); else hidden.add(value);
      applyFilters();
    };
    const count = document.createElement("span");
    count.className = "n";
    label.append(box, document.createTextNode(name), count);
    container.appendChild(label);
  }
}

/** Filters run as MapLibre layer expressions rather than by rebuilding the
 *  feature list, so toggling one costs a repaint and not a re-render of every
 *  track. Applied to trails as well, or a hidden aircraft would leave its trail
 *  drawn behind it. */
function applyFilters() {
  const clauses = ["all"];
  if (state.hiddenTypes.size) {
    clauses.push(["!", ["in", ["get", "type"], ["literal", [...state.hiddenTypes]]]]);
  }
  if (state.hiddenSources.size) {
    clauses.push(["!", ["in", ["get", "source"], ["literal", [...state.hiddenSources]]]]);
  }
  const expression = clauses.length > 1 ? clauses : null;
  for (const layer of ["aircraft", "trails"]) {
    if (map.getLayer(layer)) map.setFilter(layer, expression);
  }
  updateFilterBadges();
  updateFilterCounts();
}

function updateFilterBadges() {
  for (const [kind, hidden] of [["type", state.hiddenTypes], ["source", state.hiddenSources]]) {
    const button = $(`btn-${kind}`);
    button.classList.toggle("filtered", hidden.size > 0);
    $(`badge-${kind}`).textContent = hidden.size ? `${hidden.size} hidden` : "";
  }
}

/** Counts come from the unfiltered data, so the panel shows what hiding an
 *  option would actually cost rather than always reading zero once hidden. */
function updateFilterCounts() {
  const list = state.rendered ?? [];
  const byType = new Map(), bySource = new Map();
  for (const a of list) {
    const t = a.type ?? 0, src = a.source ?? "Other";
    byType.set(t, (byType.get(t) ?? 0) + 1);
    bySource.set(src, (bySource.get(src) ?? 0) + 1);
  }
  paintCounts($("options-type"), byType, (v) => Number(v));
  paintCounts($("options-source"), bySource, (v) => v);
}

function paintCounts(container, counts, cast) {
  for (const label of container.querySelectorAll("label")) {
    const n = counts.get(cast(label.dataset.value)) ?? 0;
    label.querySelector(".n").textContent = n || "";
    label.classList.toggle("empty", n === 0);
  }
}

function togglePanel(kind) {
  for (const other of ["type", "source"]) {
    const panel = $(`panel-${other}`);
    if (other === kind) panel.toggleAttribute("hidden");
    else panel.setAttribute("hidden", "");
  }
}

/* ---------------------------------------------------------------- chrome -- */

function setStatus(text, cls = "") { const el = $("status"); el.textContent = text; el.className = cls; }
function showError(text) { const el = $("error"); el.textContent = text; el.removeAttribute("hidden"); }
function clearError() { $("error").setAttribute("hidden", ""); }
const escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function setMode(mode) {
  state.mode = mode;
  document.body.classList.toggle("playback", mode === "playback");
  $("mode-live").classList.toggle("active", mode === "live");
  $("mode-playback").classList.toggle("active", mode === "playback");
  $("range-controls").hidden = mode !== "playback";
  $("transport").hidden = mode !== "playback";
  state.fitted = false;
  select(null);

  if (mode === "live") {
    state.playing = false;
    updatePlayButton();
    map.getSource("trails")?.setData({ type: "FeatureCollection", features: [] });
    startLive();
  } else {
    stopLive();
    setPresetRange(1);
    loadPlayback();
  }
}

function updatePlayButton() { $("play").textContent = state.playing ? "❚❚" : "▶"; }

/** The pickers are UTC, matching the API and the stored data. Local time would
 *  silently shift every query by the offset, and again at the DST change. */
function setPresetRange(hours) {
  const now = new Date();
  const iso = (d) => d.toISOString().slice(0, 16);
  $("to").value = iso(now);
  $("from").value = iso(new Date(now.getTime() - hours * 3600 * 1000));
}

$("btn-type").onclick = (e) => { e.stopPropagation(); togglePanel("type"); };
$("btn-source").onclick = (e) => { e.stopPropagation(); togglePanel("source"); };
for (const panel of document.querySelectorAll(".filter-panel")) {
  panel.onclick = (e) => e.stopPropagation();
}
document.addEventListener("click", () => {
  for (const panel of document.querySelectorAll(".filter-panel")) panel.setAttribute("hidden", "");
});
for (const button of document.querySelectorAll("[data-all], [data-none]")) {
  button.onclick = () => {
    const kind = button.dataset.all ?? button.dataset.none;
    const hidden = kind === "type" ? state.hiddenTypes : state.hiddenSources;
    hidden.clear();
    if (button.dataset.none) {
      const values = kind === "type" ? Object.keys(AIRCRAFT_TYPES).map(Number) : SOURCES;
      for (const v of values) hidden.add(v);
    }
    buildFilterPanels();
    applyFilters();
  };
}

$("mode-live").onclick = () => setMode("live");
$("mode-playback").onclick = () => setMode("playback");
$("load").onclick = loadPlayback;
$("details-close").onclick = () => select(null);

for (const button of document.querySelectorAll(".preset")) {
  button.onclick = () => { setPresetRange(Number(button.dataset.hours)); loadPlayback(); };
}

for (const button of document.querySelectorAll(".speed")) {
  button.onclick = () => {
    state.speed = Number(button.dataset.speed);
    for (const other of document.querySelectorAll(".speed")) other.classList.remove("active");
    button.classList.add("active");
  };
}

$("play").onclick = () => {
  if (!state.playback) return;
  // Restarting from the end rather than refusing to play is the friendlier
  // reading of pressing play on a finished timeline.
  if (state.clock >= state.playback.endMs) state.clock = state.playback.startMs;
  state.playing = !state.playing;
  updatePlayButton();
};

$("scrub").oninput = (e) => {
  if (!state.playback) return;
  const { startMs, endMs } = state.playback;
  state.clock = startMs + (Number(e.target.value) / 1000) * (endMs - startMs);
  renderPlaybackFrame();
};

$("show-receivers").onchange = (e) =>
  map.setLayoutProperty("receivers", "visibility", e.target.checked ? "visible" : "none");

$("show-trails").onchange = (e) => {
  if (!e.target.checked) map.getSource("trails")?.setData({ type: "FeatureCollection", features: [] });
  else if (state.mode === "playback") renderPlaybackFrame();
};

document.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT") return;
  if (e.code === "Space" && state.mode === "playback") { e.preventDefault(); $("play").click(); }
});

setPresetRange(1);
