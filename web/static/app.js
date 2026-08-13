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

// Breadcrumbs behind every aircraft, giving direction of travel at a glance
// without a line per aircraft turning the map into a ball of wool.
const TRAIL_DOTS = 6;

// Dots are spaced by time, not by fix. Beacons arrive every second or two, so
// six consecutive ones would sit inside the icon at any usable zoom; at 15s
// apart the six span 90 seconds, which is a visible tail on a circuit.
const TRAIL_DOT_SPACING_MS = 15000;

// History window for the selected aircraft's track. Long enough for a soaring
// flight; the response is then cut back to the current flight, so asking for
// more than was flown costs nothing on screen.
const TRACK_HOURS = 6;
const TRACK_POINT_LIMIT = 10000;

// Gap after which the track is a previous flight rather than this one. Matches
// the API's own segmentation default (OGN_FLIGHT_GAP_MINUTES), so the line
// breaks in the same places playback does.
const TRACK_GAP_MS = 10 * 60 * 1000;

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
  helicopter: "icons/helicopter-flat.svg",
  // Named for the category rather than the airframe: OGN has one code for every
  // jet and turboprop, so which drawing backs it is a presentation choice.
  jet: "icons/a320-flat.svg",
};

// b777-flat.svg and da42-flat.svg are deliberately not registered. Nothing in
// the feed can select them: one type code covers every jet, so a widebody is
// indistinguishable from a narrowbody, and the twin's only plausible code -
// drop plane - draws no traffic here at all. They are left in the repo for
// whenever something can actually choose them.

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
  3: "helicopter",   // helicopter / gyrocopter
  5: "light",        // drop plane
  8: "light",        // powered aircraft
  9: "jet",          // jet / turboprop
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
  // Live has no history of its own - /live is one position per aircraft - so
  // the breadcrumbs are accumulated here across polls, keyed by address.
  history: new Map(),
  track: null,              // { address, coords, lastMs } for the selected aircraft
  trackRequest: 0,          // fetch generation, so a slow reply cannot overwrite a newer one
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
    // Uniformly faint. The selected aircraft is drawn by the track layers
    // instead, which carry its whole flight rather than the trail window.
    paint: {
      "line-color": TRAIL_COLOUR,
      "line-width": 1.4,
      "line-opacity": 0.4,
    },
  });

  // The selected aircraft's flight path, in two layers: a dark casing under a
  // bright line. Without the casing the track disappears wherever it crosses
  // another aircraft's trail or a pale patch of basemap, which is exactly
  // where a reader is trying to follow it.
  map.addSource("track", emptySource());
  map.addLayer({
    id: "track-casing",
    type: "line",
    source: "track",
    layout: { "line-cap": "round", "line-join": "round" },
    paint: { "line-color": "#0d1117", "line-width": 5, "line-opacity": 0.55 },
  });
  map.addLayer({
    id: "track",
    type: "line",
    source: "track",
    layout: { "line-cap": "round", "line-join": "round" },
    paint: { "line-color": SELECTED_COLOUR, "line-width": 2.2, "line-opacity": 0.95 },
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

  // Above the receivers so an aircraft's own history is never buried under a
  // ground station, but below the icons so a dot never sits on top of one.
  map.addSource("trail-dots", emptySource());
  map.addLayer({
    id: "trail-dots",
    type: "circle",
    source: "trail-dots",
    paint: {
      // Two gradients at once: dots shrink and fade with age, so the tail
      // reads as motion rather than as a row of identical markers, and the
      // whole set shrinks at low zoom where hundreds of aircraft would
      // otherwise merge into speckle. `age` is 1 for the dot nearest the
      // aircraft, counting back.
      "circle-radius": [
        "interpolate", ["linear"], ["zoom"],
        6, ["interpolate", ["linear"], ["get", "age"], 1, 1.6, TRAIL_DOTS, 1.0],
        12, ["interpolate", ["linear"], ["get", "age"], 1, 3.0, TRAIL_DOTS, 1.8],
      ],
      "circle-color": ["case", selectedFilter(), SELECTED_COLOUR, TRAIL_COLOUR],
      // Deliberately weak. These sit behind every aircraft on the map at once,
      // so anything more assertive competes with the aircraft themselves. The
      // oldest dot still has to be visible though - a tail that fades to
      // nothing reads as three dots, not six.
      "circle-opacity": [
        "interpolate", ["linear"], ["get", "age"], 1, 0.55, TRAIL_DOTS, 0.22,
      ],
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
      // The three lines of the data block are one object, not three labels
      // that happen to be stacked: ragged centring and default leading would
      // read as the latter.
      "text-justify": "left",
      "text-line-height": 1.1,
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
    recordHistory(live.aircraft);
    setStatus(
      health.ingest_stalled
        ? `ingest stalled (${health.data_age_seconds}s)`
        : `${live.count} aircraft · live`,
      health.ingest_stalled ? "stalled" : ""
    );
    if (state.mode === "live") {
      const aircraft = live.aircraft.map(toStateFromLive);
      renderAircraft(aircraft);
      extendTrack(aircraft);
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
  dots: liveDots(a.address, a.time),
});

/** Accumulate breadcrumbs from the poll stream.
 *
 * Polling runs faster than the dot spacing and the feed repeats a fix until a
 * new one arrives, so most polls add nothing; a position is only kept once it
 * is far enough behind the last kept one to be a distinguishable dot.
 */
function recordHistory(list) {
  for (const a of list) {
    if (a.latitude == null || a.longitude == null) continue;
    const ms = Date.parse(a.time);
    if (Number.isNaN(ms)) continue;

    let dots = state.history.get(a.address);
    if (!dots) state.history.set(a.address, (dots = []));
    const newest = dots[dots.length - 1];
    if (newest && ms - newest.ms < TRAIL_DOT_SPACING_MS) continue;

    dots.push({ lon: a.longitude, lat: a.latitude, ms });
    // One spare: the newest entry is usually the aircraft's current position
    // and gets dropped at render time, so the tail would otherwise flicker
    // between five and six dots.
    if (dots.length > TRAIL_DOTS + 1) dots.shift();
  }

  // An address that has left /live has been silent for longer than the live
  // window, so its breadcrumbs are stale and it is off the map anyway. Dropping
  // them here is also what keeps this map from growing all day.
  const present = new Set(list.map((a) => a.address));
  for (const address of state.history.keys()) {
    if (!present.has(address)) state.history.delete(address);
  }
}

/** Breadcrumbs for one aircraft, oldest first, excluding where it is now. */
function liveDots(address, time) {
  const dots = state.history.get(address);
  if (!dots) return [];
  const now = Date.parse(time);
  return dots
    .filter((d) => d.ms !== now)
    .slice(-TRAIL_DOTS)
    .map((d) => [d.lon, d.lat]);
}

/* ----------------------------------------------------------------- track -- */

/** Draw the selected aircraft's flight path, or clear it when passed nothing.
 *
 * Carries the aircraft's type and source so the layer filters reach it too;
 * without them, hiding a category would leave the path of the aircraft that
 * just disappeared still drawn across the map.
 */
function drawTrack(coords, aircraft = {}) {
  map.getSource("track")?.setData({
    type: "FeatureCollection",
    features: coords && coords.length > 1
      ? [{
          type: "Feature",
          geometry: { type: "LineString", coordinates: coords },
          properties: { type: aircraft.type ?? 0, source: aircraft.source ?? "Other" },
        }]
      : [],
  });
}

/** Fetch and draw where the selected aircraft has been.
 *
 * Live mode holds no history beyond the breadcrumbs accumulated since the page
 * opened, so the path comes from the database. It is fetched per selection
 * rather than kept for every aircraft: one track is a few hundred kilobytes,
 * and doing it for two hundred aircraft at once would be neither affordable
 * nor readable.
 */
async function loadTrack(address) {
  const request = ++state.trackRequest;
  try {
    const data = await api(
      `/aircraft/${encodeURIComponent(address)}` +
      `?hours=${TRACK_HOURS}&limit=${TRACK_POINT_LIMIT}`
    );
    // A reply that arrives after the user has clicked elsewhere must not draw
    // over the aircraft they are now looking at.
    if (request !== state.trackRequest) return;

    const points = data.positions
      .filter((p) => p.latitude != null && p.longitude != null)
      .map((p) => ({ lon: p.longitude, lat: p.latitude, ms: Date.parse(p.time) }))
      .reverse();  // the API returns newest first; a line needs oldest first

    const newest = data.positions[0] ?? {};
    const flight = currentFlight(points);
    state.track = {
      address,
      coords: flight.map((p) => [p.lon, p.lat]),
      lastMs: flight.length ? flight[flight.length - 1].ms : null,
      type: newest.aircraft_type,
      source: newest.source,
    };
    drawTrack(state.track.coords, state.track);

    // Only worth saying when the cut lands inside the flight being drawn: a
    // truncated response whose oldest points belong to an earlier flight has
    // lost nothing the map was going to show. Said in the panel rather than as
    // a toast, because the live poll clears toasts every few seconds and a
    // warning that vanishes is worse than none.
    setTrackNote(
      data.truncated && flight.length === points.length
        ? "Path starts at the point limit, not at take-off."
        : null
    );
  } catch (e) {
    // Not worth a toast: the aircraft is still on the map with its
    // breadcrumbs, only the full path is missing.
    console.warn(`track for ${address} unavailable`, e);
  }
}

/** The most recent unbroken run of positions.
 *
 * The request covers hours, which for a busy day is several flights. Drawing
 * them as one line would run a straight leg back across the county to wherever
 * the aircraft last landed.
 */
function currentFlight(points) {
  let start = 0;
  for (let i = 1; i < points.length; i++) {
    if (points[i].ms - points[i - 1].ms > TRACK_GAP_MS) start = i;
  }
  return points.slice(start);
}

/** Keep the drawn path attached to the aircraft as new fixes arrive.
 *
 * Without this the line would stop wherever the aircraft was when it was
 * selected and drift further behind on every poll.
 */
function extendTrack(list) {
  const track = state.track;
  if (!track) return;
  const aircraft = list.find((a) => a.address === track.address);
  if (!aircraft || aircraft.lat == null || aircraft.lon == null) return;

  const ms = Date.parse(aircraft.time);
  if (Number.isNaN(ms) || (track.lastMs != null && ms <= track.lastMs)) return;

  // Coming back after a long silence is a new flight, and joining it to the
  // old one would draw a leg back to wherever the aircraft last landed - the
  // same rule the loaded history is segmented by.
  if (track.lastMs != null && ms - track.lastMs > TRACK_GAP_MS) {
    track.coords = [];
    setTrackNote(null);
  }
  track.coords.push([aircraft.lon, aircraft.lat]);
  track.lastMs = ms;
  drawTrack(track.coords, track);
}

/** A caveat about the drawn path, shown with the aircraft it belongs to. */
function setTrackNote(text) {
  const note = $("d-note");
  note.textContent = text ?? "";
  note.toggleAttribute("hidden", !text);
}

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

/** Breadcrumbs for a playback track at time `t`, oldest first.
 *
 * Same spacing rule as live, applied to the loaded fixes instead of the poll
 * stream, so the tail behind an aircraft means the same thing in both modes
 * regardless of the resolution the server chose for the range.
 */
function playbackDots(track, t) {
  const dots = [];
  let before = t;
  for (let i = track.times.length - 1; i >= 0 && dots.length < TRAIL_DOTS; i--) {
    if (track.times[i] > before - TRAIL_DOT_SPACING_MS) continue;
    dots.push([track.points[i].lon, track.points[i].lat]);
    before = track.times[i];
  }
  return dots.reverse();
}

function renderPlaybackFrame() {
  const pb = state.playback;
  if (!pb) return;

  const aircraft = [];
  const trails = [];
  let selectedCoords = null, selectedTrack = null;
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
      dots: playbackDots(track, state.clock),
    });

    // An address can hold several flights in one range, but only the flight
    // that spans the clock has a position, so this picks the right one.
    if (track.address === state.selected) {
      selectedCoords = [];
      for (let i = 0; i < track.times.length && track.times[i] <= state.clock; i++) {
        selectedCoords.push([track.points[i].lon, track.points[i].lat]);
      }
      selectedCoords.push([at.lon, at.lat]);
      selectedTrack = { type: track.aircraft_type, source: track.source };
    }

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
  drawTrack(selectedCoords, selectedTrack ?? {});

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
  renderTrailDots(list);
  if (state.selected) {
    const chosen = list.find((a) => a.address === state.selected);
    if (chosen) showDetails(chosen);
  }
}

/** One feature per breadcrumb.
 *
 * Points rather than a line per aircraft: at a few hundred aircraft the lines
 * overlap into a mat that hides the aircraft they belong to, whereas separated
 * dots stay legible because most of what is behind them is still visible.
 */
function renderTrailDots(list) {
  const features = [];
  if ($("show-trails").checked) {
    for (const a of list) {
      const dots = a.dots ?? [];
      for (let i = 0; i < dots.length; i++) {
        features.push({
          type: "Feature",
          geometry: { type: "Point", coordinates: dots[i] },
          properties: {
            address: a.address,
            // Counted back from the aircraft, so the fade does not depend on
            // how many dots an aircraft has managed to collect yet.
            age: dots.length - i,
            type: a.type ?? 0,
            source: a.source ?? "Other",
          },
        });
      }
    }
  }
  map.getSource("trail-dots")?.setData({ type: "FeatureCollection", features });
}

// Registration first: it is the identity most people recognise. Competition
// number is a fallback for gliders that have one but no registration on file,
// and the hex device address is the last resort - rendered dimmer, since it is
// an identifier rather than an identity.
const callsignFor = (a) => a.registration || a.cn || a.address;

// The feed carries metres and km/h. The block reads in the units the aircraft
// is actually flown in, so the numbers line up with an altimeter and an ASI
// instead of needing conversion in the head.
const M_TO_FT = 3.28084;
const KMH_TO_KT = 1 / 1.852;

// Stands in wherever a figure is missing or not to be trusted. One form for
// both, because the distinction the reader needs is "there is no usable number
// here", not why - and a placeholder keeps the block's shape either way.
const NO_VALUE = "---";

// Above this an altitude is not a real one. Every outlier in capture sits at
// roughly 215,000 ft - 65,535 m, a 16-bit wrap in some encoder upstream - while
// the highest genuine traffic observed is around 45,000 ft. The whole band
// between is empty, so this ceiling cannot clip a real return.
const MAX_PLAUSIBLE_FT = 66000;

/** Three-line track data block, after the radar convention: callsign, then
 *  altitude, then speed and heading.
 *
 *  All three lines are always present, placeholder included, so the block keeps
 *  a constant shape: a missing altitude reads as missing rather than letting
 *  the speed shift up into its line and be misread as one.
 */
function labelFor(a) {
  // To the nearest ten feet. A metre of GPS noise is over three feet, so a
  // final digit would do nothing but flicker between polls.
  const feet = a.alt == null ? null : Math.round((a.alt * M_TO_FT) / 10) * 10;
  const altitude = feet == null || feet > MAX_PLAUSIBLE_FT ? NO_VALUE : `${feet}`;
  // G for ground speed, which is what the feed actually carries: APRS reports
  // course and speed over the ground, so this is never IAS or TAS.
  const speed = a.speed == null ? null : `G${Math.round(a.speed * KMH_TO_KT)}`;
  // North is 360 rather than 000, which is how a heading is read aloud and
  // what the H-prefixed form implies.
  const heading = a.track == null
    ? null
    : `H${String(((Math.round(a.track) % 360) + 360) % 360 || 360).padStart(3, "0")}`;
  return [
    callsignFor(a),
    altitude,
    [speed, heading].filter(Boolean).join(" ") || NO_VALUE,
  ].join("\n");
}

function select(address) {
  state.selected = address;
  const filter = ["==", ["get", "address"], ["literal", address ?? ""]];
  map.setLayoutProperty("aircraft", "icon-size", ["case", filter, 0.68, 0.5]);
  map.setLayoutProperty("aircraft", "icon-image",
    ["concat", ["get", "icon"], ["case", filter, "-selected", ""]]);
  map.setPaintProperty("aircraft", "text-color", ["case", filter, SELECTED_COLOUR, "#e6edf3"]);
  map.setPaintProperty("trail-dots", "circle-color", ["case", filter, SELECTED_COLOUR, TRAIL_COLOUR]);

  // Abandon whatever the previous selection was showing before anything is
  // fetched, so the old path never lingers over the new aircraft.
  state.trackRequest++;
  state.track = null;
  drawTrack(null);
  setTrackNote(null);

  if (!address) return $("details").setAttribute("hidden", "");
  // Playback already holds every position it can show, so its path is drawn
  // from memory on the next frame; live has to go and ask for one.
  if (state.mode === "live") loadTrack(address);
  else renderPlaybackFrame();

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
  $("d-title").textContent = callsignFor(a);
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
 *  track. Applied to everything an aircraft draws, not just its icon, or hiding
 *  a category would leave its trails, breadcrumbs and paths behind. */
const FILTERED_LAYERS = ["aircraft", "trails", "trail-dots", "track", "track-casing"];

function applyFilters() {
  const clauses = ["all"];
  if (state.hiddenTypes.size) {
    clauses.push(["!", ["in", ["get", "type"], ["literal", [...state.hiddenTypes]]]]);
  }
  if (state.hiddenSources.size) {
    clauses.push(["!", ["in", ["get", "source"], ["literal", [...state.hiddenSources]]]]);
  }
  const expression = clauses.length > 1 ? clauses : null;
  for (const layer of FILTERED_LAYERS) {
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

  // Breadcrumbs collected before the switch describe a different moment in
  // time; kept, they would join to the new positions as one continuous tail.
  state.history.clear();
  map.getSource("trail-dots")?.setData({ type: "FeatureCollection", features: [] });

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

// Covers the breadcrumbs and the playback trails. The selected aircraft's path
// is not a trail in this sense - it is there because it was asked for, so it
// stays until the aircraft is deselected.
$("show-trails").onchange = (e) => {
  if (state.mode === "playback") return renderPlaybackFrame();
  if (!e.target.checked) map.getSource("trails")?.setData({ type: "FeatureCollection", features: [] });
  if (state.live) renderAircraft(state.live.aircraft.map(toStateFromLive));
};

document.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT") return;
  if (e.code === "Space" && state.mode === "playback") { e.preventDefault(); $("play").click(); }
});

setPresetRange(1);
