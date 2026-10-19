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

// Caps how often playback actually rebuilds the map (setData() + MapLibre's
// own tiling is the expensive part, not the interpolation math), independent
// of the requestAnimationFrame rate that advances the clock. Nothing above
// this is visually distinguishable during playback, even at 1x.
//
// Lowered to 10fps when the browser is rasterising WebGL on the CPU (no GPU,
// e.g. a headless server): every setData() there costs several times more, and
// at 24fps the main thread never gets a free frame.
const SOFTWARE_GL = (() => {
  try {
    const gl = document.createElement("canvas").getContext("webgl");
    const info = gl?.getExtension("WEBGL_debug_renderer_info");
    const renderer = info ? String(gl.getParameter(info.UNMASKED_RENDERER_WEBGL)) : "";
    return !gl || /swiftshader|llvmpipe|software|basic render/i.test(renderer);
  } catch { return true; }
})();
if (SOFTWARE_GL) document.documentElement.classList.add("software-gl");
const PLAYBACK_RENDER_MS = SOFTWARE_GL ? 1000 / 10 : 1000 / 24;

// Controlled airspace and aerodromes, generated from the NATS AIP by
// ogn-airspace. Static: the AIP is republished every AIRAC cycle, so
// regenerating them is a manual step rather than something the map does at
// runtime.
const AIRSPACE_URL = "airspace.geojson";
const AERODROMES_URL = "aerodromes.geojson";

// Zoom at which airspace names appear. High enough that the label only shows
// once a boundary fills enough of the screen to be worth naming - below this
// the country is a mesh of outlines and every name would collide.
const AIRSPACE_LABEL_ZOOM = 9.5;

// Shared between initial layer creation and applyTheme() (which substitutes a
// flat 0 for a theme with no fill at all) so the two never drift apart.
const airspaceFillOpacityExpr = () =>
  ["interpolate", ["linear"], ["zoom"], 6, 0.07, 10.5, 0.015];

// Ordered as they nest vertically - a CTR at the surface, a CTA above it, a TMA
// over the whole terminal area - so the panel reads bottom-up like the airspace
// does.
const AIRSPACE_KINDS = {
  CTR: "Control zone",
  CTA: "Control area",
  TMA: "Terminal control area",
};

// Everything that differs between the two map "skins". Deliberately confined to
// what MapLibre actually paints - the surrounding chrome (bar, panels) stays
// the same regardless of which of these is active, so it is not represented
// here at all.
const THEMES = {
  dark: {
    id: "dark", label: "Simple",
    bg: "#0d1117",
    // null background means "restore whatever the basemap's own background
    // layer originally painted", captured once at startup. Whether the
    // basemap is shown at all is not a per-theme field - see updateBasemap().
    backgroundColor: null,
    fontStack: ["Open Sans Regular", "Noto Sans Regular"],
    aircraft: "#e6edf3",
    selected: "#ffd166",
    trail: "#8b949e",
    // How a selection is shown, for every label-bearing layer alike - this is
    // a property of the map style, never of which feed the aircraft came
    // from. "recolour" tints the icon and its data block to `selected`;
    // "box" leaves both alone and draws an outline round the data block
    // instead (the ATC convention, see the radar theme). See
    // iconImageExpr()/textColorExpr()/selectBoxVisibility().
    selectionStyle: "recolour",
    // CTR and CTA share a hue and separate by depth, which reads as "same
    // family, different tier" - they are the two that nest around an airport.
    // Pushed well apart in both lightness and saturation (a pale straw vs. a
    // deep gold) rather than just a shade or two, since a thin 1px line is
    // where the difference has to survive, not a filled block. The TMA over
    // them stays a different hue so the outer boundary never blends into
    // either.
    airspace: { CTR: "#c69214", CTA: "#f6ecae", TMA: "#b085e0" },
    airspaceUniform: null,
    airspaceFillEnabled: true,
    // Near-white, matching the pale metal of a marker on a chart. Distinct
    // from `aircraft` up close, but the two are never confused in practice: an
    // aerodrome is a static hollow ring, an aircraft is a moving filled icon.
    aerodrome: "#e8ecef",
    receiverOnline: "#4ce0b3",
    receiverOffline: "#6e7681",
    aircraftIconKind: "silhouette",
    receiverIconKind: "dot",
  },
  radar: {
    id: "radar", label: "Radar",
    bg: "#000000",
    // A radar scope shows nothing but its own returns by default - no roads,
    // no place names - but unlike every other field here this is a starting
    // point the reader can override (the "Show basemap" toggle), not a fixed
    // trait of the theme, so it lives in state.basemapVisible instead.
    backgroundColor: "#000000",
    fontStack: ["JetBrains Mono Regular"],
    // AircraftPositionGreen: the return/icon itself.
    aircraft: "#89DD5E",
    // CallsignGreen: the data-block text, deliberately a different green from
    // the return above - real ATC displays do separate the two, and this is
    // now the icon/text split that convention needs.
    aircraftText: "#7FCE57",
    // White rather than reusing an amber: it reads as a distinct "this one is
    // highlighted" state against the green/amber data-field palette instead
    // of competing with SelectedLevelAmber for the same register. Under this
    // theme it is the *box* colour rather than a tint - see selectionStyle.
    selected: "#ffffff",
    // A radar scope highlights the data block, not the return: the contact
    // itself keeps its own colour (which encodes sensor type, not UI state).
    selectionStyle: "box",
    // TrailDotAmber: breadcrumbs read as history, not as more of the current
    // return, so they get their own colour rather than a dimmed green.
    trail: "#8A6720",
    // SelectedLevelAmber: not a UI-selection colour - specifically the
    // Selected Flight Level (Mode S EHS) field in a data block, distinct from
    // TrailDotAmber above. See showArtasDetails()/setSflRow().
    selectedLevel: "#A97E29",
    // CASLineYellow (CTR), CASLineCyan (CTA), RangeLineGreen (TMA).
    airspace: { CTR: "#99992F", CTA: "#327374", TMA: "#285F46" },
    airspaceUniform: null,
    // A wash over the sector areas is not how a radar scope reads; only the
    // boundary lines are drawn.
    airspaceFillEnabled: false,
    aerodrome: "#aab4bd",
    receiverOnline: "#2fe37a",
    receiverOffline: "#5b6570",
    // A hollow circle for every aircraft type - real returns don't
    // distinguish airframe, and the asterisk shape is reserved elsewhere.
    aircraftIconKind: "hollow-circle",
    receiverIconKind: "square",
  },
};

const THEME_KEY = "ogn-theme";

/** The theme to start in: whatever was last chosen, or "dark" for a first
 *  visit or if storage is unavailable (private browsing, quota, disabled). */
function initialTheme() {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    return THEMES[saved] ? saved : "dark";
  } catch {
    return "dark";
  }
}

// The radar theme's optional faint basemap (see updateBasemap): off, and a
// default opacity for whenever it's switched on, since a reader who turns it
// on once almost certainly wants it on next visit too, same as the theme
// choice itself.
const BASEMAP_VISIBLE_KEY = "ogn-basemap-visible";
const BASEMAP_OPACITY_KEY = "ogn-basemap-opacity";
const DEFAULT_BASEMAP_OPACITY = 0.15;

function initialBasemapVisible() {
  try {
    return localStorage.getItem(BASEMAP_VISIBLE_KEY) === "true";
  } catch {
    return false;
  }
}

function initialBasemapOpacity() {
  try {
    const saved = Number(localStorage.getItem(BASEMAP_OPACITY_KEY));
    return saved > 0 && saved <= 1 ? saved : DEFAULT_BASEMAP_OPACITY;
  } catch {
    return DEFAULT_BASEMAP_OPACITY;
  }
}

// Aerodromes toggle from the same "Airspace" panel as CTR/CTA/TMA - one button
// for everything the AIP contributes, rather than a second button for one more
// thing to notice. AERODROME is not a real aixm:type - it never appears on an
// airspace feature - so it is kept out of AIRSPACE_KINDS and added to the panel
// by hand wherever the two are combined.
const AERODROME_PANEL_VALUE = "AERODROME";

// Right-drag label repositioning (see wireLabelDrag) converts a pixel offset
// to the "text-offset" layout property's em units by dividing by this - it
// must match the layer's own "text-size" or a drag would move the label a
// different distance than the cursor.
const AIRCRAFT_TEXT_SIZE = 11;
const DEFAULT_LABEL_OFFSET = [0, 1.2];

// Gap between an aircraft symbol and the start of its label's leader line, so
// the line points at the return rather than appearing to sprout from it.
// Deliberately small - just enough to read as detached.
const LEADER_ICON_GAP_PX = 6;

// Breadcrumbs behind every aircraft, giving direction of travel at a glance
// without a line per aircraft turning the map into a ball of wool.
const TRAIL_DOTS = 6;

// Shared by the "trail-dots" and "artas-trail-dots" layers: two gradients at
// once, dots shrink and fade with age so the tail reads as motion rather than
// a row of identical markers, and the whole set shrinks at low zoom where
// hundreds of aircraft would otherwise merge into speckle. `age` is 1 for the
// dot nearest the aircraft, counting back.
const TRAIL_DOT_RADIUS_EXPR = [
  "interpolate", ["linear"], ["zoom"],
  6, ["interpolate", ["linear"], ["get", "age"], 1, 1.6, TRAIL_DOTS, 1.0],
  12, ["interpolate", ["linear"], ["get", "age"], 1, 3.0, TRAIL_DOTS, 1.8],
];
// Deliberately weak. These sit behind every aircraft on the map at once, so
// anything more assertive competes with the aircraft themselves. The oldest
// dot still has to be visible though - a tail that fades to nothing reads as
// three dots, not six.
const TRAIL_DOT_OPACITY_EXPR = ["interpolate", ["linear"], ["get", "age"], 1, 0.55, TRAIL_DOTS, 0.22];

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

// Two-target proximity watch (see updateMonitor()) - either target can be an
// OGN aircraft or an ARTAS return, in any combination. Both conditions have
// to hold at once - close in altitude but miles apart, or close in range but
// thousands of feet apart, is not a near-miss.
const MONITOR_VERTICAL_THRESHOLD_FT = 1000;
const MONITOR_HORIZONTAL_THRESHOLD_NM = 3;
// A fixed alert red, independent of theme - unlike the selection colour
// (theme.selected), a near-miss is not a UI-selection state and has to read
// as "red" under both the dark and radar palettes.
const MONITOR_ALERT_COLOR = "#ff3b30";
const EARTH_RADIUS_NM = 3440.065;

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

// Each icon is registered in three tints, because tinting at draw time would
// need SDF images and SDF discards the outline that makes them legible.
// Colours come from whichever theme is active (bar "-alert", which is always
// the same red - see MONITOR_ALERT_COLOR), so this is a function of the theme
// rather than a fixed set.
const iconTints = (theme) => [["", theme.aircraft], ["-selected", theme.selected], ["-alert", MONITOR_ALERT_COLOR]];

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

// ARTAS (EUROCONTROL system track) return symbols - the ATC convention this
// overlay exists to replicate: a plus for primary-only, a cross for Mode S
// (secondary), both together for a combined return. Unlike the aircraft
// icons above these are never rotated by heading - a radar return has no
// silhouette or heading of its own, only the fused track does.
const ARTAS_ICON_SOURCES = {
  psr: "icons/psr.svg",
  mds: "icons/mds.svg",
  "mds-psr": "icons/mds-psr.svg",
};
const ARTAS_ICON_FOR_TRACK_TYPE = { PSR: "psr", MDS: "mds", MDS_PSR: "mds-psr" };
const artasIconFor = (trackType) => ARTAS_ICON_FOR_TRACK_TYPE[trackType] ?? "mds-psr";

// For the Radar filter panel (buildFilterPanels()) - the same PSR/MDS/MDS_PSR
// vocabulary as ARTAS_ICON_FOR_TRACK_TYPE, labelled for a reader rather than
// an icon lookup.
const TRACK_TYPES = { PSR: "Primary", MDS: "Secondary", MDS_PSR: "Combined" };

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
// ARTAS sits first: it is not a transmission technology like the rest of this
// list, it is EUROCONTROL's fused radar track for the same traffic - what ATC
// actually saw, requested and loaded separately from everything below it. It
// shares this filter list rather than getting its own panel because "show/
// hide a source" is exactly what a reader wants to do with it too.
const SOURCES = [
  "ARTAS",
  "FLARM", "ADS-B", "ADS-L", "APRS", "PilotAware", "SafeSky", "FANET",
  "OGN tracker", "Naviter", "FlyMaster", "Capturs", "LT24", "MicroTrak",
  "Skylines", "Spider", "SPOT", "InReach", "Other",
];

const state = {
  mode: "live",
  live: null,               // last /live payload
  playback: null,           // { tracks, startMs, endMs, resolution }
  artas: null,              // { tracks, startMs, endMs } - historical only, loaded with playback
  artasRendered: null,      // last list renderArtasFrame() drew, for filter counts
  clock: 0,                 // virtual time in playback, epoch ms
  playing: false,
  speed: 1,
  // One selection across every label-bearing layer: { layerId, id } or null.
  // Not one field per feed - an OGN aircraft and an ARTAS return are the same
  // kind of thing as far as "the reader has picked this one" goes, and the
  // details panel can only ever describe one of them at a time.
  selected: null,
  lastFrame: 0,
  lastRender: 0,             // performance.now() of the last playback re-render - see PLAYBACK_RENDER_MS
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
  hiddenAirspace: new Set(),
  // Deliberate exception to "empty means no restriction" above: primary-only
  // (PSR) ARTAS returns carry no altitude or identity, so they read as noise
  // next to the labelled secondary/combined returns - off until asked for,
  // rather than on and needing to be found and turned off every session.
  hiddenTrackTypes: new Set(["PSR"]),
  airspaceCounts: new Map(),
  // Vertical-level filter: null bounds are unbounded, so { min:null, max:null }
  // means "no band set" rather than "hide everything". invert swaps which side
  // of the band gets dimmed. Dims rather than hides - see applyLevelFilter().
  level: { min: null, max: null, invert: false },
  theme: initialTheme(),
  basemapVisible: initialBasemapVisible(),
  basemapOpacity: initialBasemapOpacity(),
  availability: null,       // { earliestMs, latestMs } - bounds of captured history
  labelOffsets: new Map(),  // "layerId:id" -> [dx, dy] em offset, from right-drag (wireLabelDrag, LABEL_LAYERS)
  // Two-target proximity watch - see updateMonitor(). `a`/`b` are each
  // either null or { layerId, id } - same shape as state.selected, and
  // deliberately so: a monitored target can be an OGN aircraft or an ARTAS
  // return, in any combination, since a near-miss doesn't care which feed
  // saw which side of it. `picking` is which slot the next pick (a map
  // click or a search result, on either layer) fills. `min` persists until
  // a slot changes, so it always answers "closest they ever got" for the
  // current pair rather than just the current frame.
  monitor: {
    a: null, b: null, picking: null,
    current: null,            // { horizontalNm, verticalFt, alert } for the last rendered frame, or null if either is off-screen
    min: { horizontalNm: Infinity, verticalFt: Infinity },
  },
};

const $ = (id) => document.getElementById(id);

/* ------------------------------------------------------------------ map -- */

/** The CARTO style, with its glyph URL pointed at our own origin.
 *
 * Every theme's on-map text is served through /glyphs/ (see web/nginx.conf):
 * our own vendored JetBrains Mono for the radar theme, proxied through to
 * CARTO's own glyph host for everything else - the dark theme's Open Sans/
 * Noto Sans, and whatever basemap labels (country, state, continent) it still
 * draws under that theme. This has to happen before construction: MapLibre
 * reads a style's `glyphs` field once, at load, and there is no supported way
 * to repoint it afterwards short of map.setStyle() - which would tear down
 * and rebuild every source and layer this file adds, on every theme switch.
 * Fetching the style ourselves and handing the Map constructor an object
 * instead of the bare URL is the one-time cost of avoiding that.
 */
async function loadBaseStyle() {
  const response = await fetch(MAP_STYLE);
  const style = await response.json();
  style.glyphs = "/glyphs/{fontstack}/{range}.pbf";
  return style;
}

let map;

async function initMap() {
  map = new maplibregl.Map({
    container: "map",
    style: await loadBaseStyle(),
    center: [-0.6, 51.5],
    zoom: 7,
    attributionControl: { compact: true },
    // The right mouse button is repurposed below for dragging a label off its
    // aircraft, so the built-in rotate-on-right-drag gesture would fight it.
    dragRotate: false,
  });
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
  map.addControl(new maplibregl.ScaleControl({ unit: "metric" }), "bottom-right");
  // Otherwise the browser's own context menu pops up wherever a right-click
  // drag ends.
  map.getCanvasContainer().addEventListener("contextmenu", (e) => e.preventDefault());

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
    // Before anything of ours exists, so the snapshot is exactly the basemap's
    // own layers - restoring "dark" later means putting these back, not undoing
    // whatever we've added since.
    captureBasemapLayers();
    await registerAircraftIcons(THEMES.dark);
    await registerReceiverIcons(THEMES.dark);
    await registerArtasIcons(THEMES.dark);

    // First, so every later layer draws over them. Airspace and aerodromes are
    // context for the traffic rather than things to read on their own.
    await loadAirspace();
    await loadAerodromes();

    map.addSource("trails", emptySource());
    map.addLayer({
      id: "trails",
      type: "line",
      source: "trails",
      layout: { "line-cap": "round", "line-join": "round" },
      // Uniformly faint. The selected aircraft is drawn by the track layers
      // instead, which carry its whole flight rather than the trail window.
      paint: {
        "line-color": THEMES.dark.trail,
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
      paint: { "line-color": THEMES.dark.bg, "line-width": 5, "line-opacity": 0.55 },
    });
    map.addLayer({
      id: "track",
      type: "line",
      source: "track",
      layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": THEMES.dark.selected, "line-width": 2.2, "line-opacity": 0.95 },
    });

    // Connects the two targets state.monitor is watching (OGN, ARTAS, or one
    // of each), only while they are actually alerting (see
    // updateMonitorLine()) - drawn before both the "aircraft" and "artas"
    // layers below, like "track" above, so either kind of icon stays on top
    // of it. Always the fixed alert red regardless of theme; this is not a
    // UI selection either.
    map.addSource("monitor-line", emptySource());
    map.addLayer({
      id: "monitor-line",
      type: "line",
      source: "monitor-line",
      layout: { "line-cap": "round" },
      paint: { "line-color": MONITOR_ALERT_COLOR, "line-width": 2, "line-dasharray": [2, 1.4] },
    });

    // A symbol layer rather than a plain circle layer so the ground-station
    // glyph itself - not just its colour - can differ by theme: a circle layer
    // can only ever draw a circle.
    map.addSource("receivers", emptySource());
    map.addLayer({
      id: "receivers",
      type: "symbol",
      source: "receivers",
      layout: {
        "icon-image": ["case", ["get", "online"], "receiver-online", "receiver-offline"],
        "icon-allow-overlap": true,
        "icon-size": receiverIconSizeExpr(THEMES.dark),
        // Off by default (matches the unchecked "Ground stations" toggle in
        // the View menu) - most sessions are about the traffic, not the
        // ground network, and a few hundred station glyphs compete with it
        // for attention before anyone has asked to see them.
        "visibility": "none",
      },
      paint: { "icon-opacity": 0.85 },
    });

    // Above the receivers so an aircraft's own history is never buried under a
    // ground station, but below the icons so a dot never sits on top of one.
    // Shared by "trail-dots" (OGN) and "artas-trail-dots" below - same visual
    // language for a breadcrumb regardless of source.
    map.addSource("trail-dots", emptySource());
    map.addLayer({
      id: "trail-dots",
      type: "circle",
      source: "trail-dots",
      paint: {
        "circle-radius": TRAIL_DOT_RADIUS_EXPR,
        "circle-color": trailDotsColorExpr("aircraft", THEMES.dark),
        "circle-opacity": TRAIL_DOT_OPACITY_EXPR,
      },
    });

    // Connects a dragged label back to its aircraft (see wireLabelDrag /
    // updateLabelLeaders) so it's still clear which one it belongs to once
    // it's no longer sitting right on top of the icon. Added just below
    // "aircraft" so its endpoints tuck under the icon and label rather than
    // drawing over them.
    map.addSource("label-leaders", emptySource());
    map.addLayer({
      id: "label-leaders",
      type: "line",
      source: "label-leaders",
      layout: { "line-cap": "round" },
      paint: {
        "line-color": textColorExpr("aircraft", THEMES.dark),
        "line-width": 1,
        "line-opacity": 0.85,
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
        "icon-image": iconImageExpr("aircraft", THEMES.dark),
        "icon-rotate": ["get", "track"],
        "icon-rotation-alignment": "map",
        "icon-allow-overlap": true,
        "icon-size": iconSizeExpr("aircraft", THEMES.dark),
        "text-field": ["get", "label"],
        "text-font": THEMES.dark.fontStack,
        "text-size": AIRCRAFT_TEXT_SIZE,
        "text-offset": textOffsetExpr("aircraft"),
        "text-anchor": "top",
        // The three lines of the data block are one object, not three labels
        // that happen to be stacked: ragged centring and default leading would
        // read as the latter.
        "text-justify": "left",
        "text-line-height": 1.1,
        // Matches icon-allow-overlap above rather than the usual "hide what
        // doesn't fit" collision behaviour: with this false (the previous
        // setting) and text-optional true, a label whose box happened to
        // touch a neighbour's - inevitable with real traffic density - was
        // dropped outright while its icon stayed put, for as long as the
        // collision persisted (observed lasting well over a second, not a
        // brief transition). The return already tolerates overlap; the label
        // needs to as well, so it degrades to "crowded" rather than "gone".
        "text-allow-overlap": true,
      },
      paint: {
        "text-color": textColorExpr("aircraft", THEMES.dark),
        "text-halo-color": THEMES.dark.bg,
        "text-halo-width": 0.6,
        // icon-opacity/text-opacity (including the hasIdentity dimming a bare
        // hex address gets, so it doesn't compete with real registrations for
        // attention) are set together by applyLevelFilter(), called from the
        // applyFilters() a few lines below - not here, so the level-band and
        // identity rules combine in one place instead of one overwriting the
        // other.
      },
    });

    // "trail-dots" was added (and so drawn) above "airspace-label" by the
    // general "everything added later draws over airspace" rule set up in
    // loadAirspace() - fine for the fill/line, but a dense cluster of OGN
    // breadcrumbs then garbles the label text under it. Re-stack the label
    // directly under "aircraft" (i.e. above "trail-dots", which sits below
    // it already) rather than all the way to the top: artas-trail-dots/
    // "artas" are added after "aircraft" and are meant to sit above it, so
    // moving the label above everything currently on the map would also put
    // it above the aircraft icons/text themselves, which is worse than the
    // bug it was fixing.
    map.moveLayer("airspace-label", "aircraft");

    // Same breadcrumb language as "trail-dots", for the ARTAS overlay - kept
    // as its own layer/source rather than merged into "trail-dots" because
    // both are repopulated wholesale every frame (setData replaces the whole
    // FeatureCollection) and are driven by two independent render paths
    // (renderPlaybackFrame() and renderArtasFrame()); sharing one source
    // would mean each overwrote the other's dots. Added here, before the
    // returns themselves, so it sits *under* them exactly as the OGN
    // trail-dots layer sits under "aircraft". Carries "source": "ARTAS" so it
    // participates in the same Source filter as everything else - see
    // FILTERED_LAYERS.
    map.addSource("artas-trail-dots", emptySource());
    map.addLayer({
      id: "artas-trail-dots",
      type: "circle",
      source: "artas-trail-dots",
      paint: {
        "circle-radius": TRAIL_DOT_RADIUS_EXPR,
        "circle-color": trailDotsColorExpr("artas", THEMES.dark),
        "circle-opacity": TRAIL_DOT_OPACITY_EXPR,
      },
    });

    // ARTAS is historical-only, so this source is drawn but never populated
    // from /live - see setMode() and renderArtasFrame(). Not rotated by
    // heading: these are fixed ATC return symbols, not directional silhouettes.
    map.addSource("artas", emptySource());
    map.addLayer({
      id: "artas",
      type: "symbol",
      source: "artas",
      layout: {
        "icon-image": iconImageExpr("artas", THEMES.dark),
        "icon-allow-overlap": true,
        "icon-size": iconSizeExpr("artas", THEMES.dark),
        "text-field": ["get", "label"],
        "text-font": THEMES.dark.fontStack,
        "text-size": AIRCRAFT_TEXT_SIZE,
        "text-offset": textOffsetExpr("artas"),
        "text-anchor": "top",
        "text-justify": "left",
        "text-line-height": 1.1,
        "text-allow-overlap": true,
      },
      paint: {
        "text-color": textColorExpr("artas", THEMES.dark),
        "text-halo-color": THEMES.dark.bg,
        "text-halo-width": 0.6,
      },
    });

    // The monitor line's live H/V readout, at its midpoint - added after both
    // return layers so it is never buried under an icon sitting on top of it.
    map.addSource("monitor-line-label", emptySource());
    map.addLayer({
      id: "monitor-line-label",
      type: "symbol",
      source: "monitor-line-label",
      layout: {
        "text-field": ["get", "label"],
        "text-font": THEMES.dark.fontStack,
        "text-size": AIRCRAFT_TEXT_SIZE,
        "text-justify": "center",
        "text-line-height": 1.1,
        "text-allow-overlap": true,
      },
      paint: {
        "text-color": MONITOR_ALERT_COLOR,
        "text-halo-color": THEMES.dark.bg,
        "text-halo-width": 1,
      },
    });

    // One outline layer per label-bearing source, drawn under it. It has to
    // be a separate symbol layer rather than a paint property, because
    // MapLibre's icon-text-fit only fits an icon to its *own* layer's text -
    // so the box carries an invisible copy of the label to size itself
    // against. Only ever visible under a "box" theme; see selectBoxVisibility.
    registerSelectBoxIcon();
    for (const layerId of SELECTABLE_LAYERS) {
      addSelectBoxLayer(layerId, THEMES.dark);
    }

    map.on("click", "aircraft", (e) => {
      const address = e.features[0].properties.address;
      if (state.monitor.picking) return assignMonitorSlot(state.monitor.picking, "aircraft", address);
      select("aircraft", address);
    });
    map.on("click", "artas", (e) => {
      const trackId = e.features[0].properties.trackId;
      if (state.monitor.picking) return assignMonitorSlot(state.monitor.picking, "artas", trackId);
      select("artas", trackId);
    });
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
    for (const layer of ["aircraft", "artas", "receivers"]) {
      map.on("mouseenter", layer, () => (map.getCanvas().style.cursor = "pointer"));
      map.on("mouseleave", layer, () => (map.getCanvas().style.cursor = ""));
    }
    map.on("click", (e) => {
      if (!map.queryRenderedFeatures(e.point, { layers: SELECTABLE_LAYERS }).length) select();
    });
    wireLabelDrag();
    // text-offset is pixel-fixed, not geographic, so a leader line's endpoint
    // has to be recomputed on every pan/zoom too, not just when a drag or a
    // new aircraft position changes it.
    map.on("move", updateLabelLeaders);

    // Must come after the sources exist. Called before load, setData was a no-op
    // on an undefined source and the stations silently never appeared.
    buildFilterPanels();
    applyFilters();

    // Converges everything above to whatever theme was persisted. Construction
    // just used THEMES.dark directly, so if that's what's persisted this is a
    // harmless re-paint of values already in place; if it's "radar" this is the
    // one place that actually happens - nowhere else in the file branches on
    // the theme.
    applyTheme(state.theme);

    refreshReceivers();
    setInterval(() => { if (!document.hidden) refreshReceivers(); }, 60000);

    startLive();
    requestAnimationFrame(tick);
  });
}

initMap();

const emptySource = () => ({
  type: "geojson",
  data: { type: "FeatureCollection", features: [] },
});

/** Controlled airspace from the AIP, drawn beneath the traffic.
 *
 * The file is generated offline by ogn-airspace from the NATS AIXM dataset, so
 * it is static and absent until someone runs that. A failure here is a missing
 * overlay, not an outage: the map carries on showing traffic.
 */
async function loadAirspace() {
  let data;
  try {
    const response = await fetch(AIRSPACE_URL);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    data = await response.json();
  } catch (e) {
    console.warn("airspace unavailable", e);
    return;
  }

  for (const feature of data.features ?? []) {
    state.airspaceCounts.set(
      feature.properties.kind,
      (state.airspaceCounts.get(feature.properties.kind) ?? 0) + 1
    );
  }

  map.addSource("airspace", { type: "geojson", data });
  map.addLayer({
    id: "airspace-fill",
    type: "fill",
    source: "airspace",
    paint: {
      "fill-color": airspaceColour(THEMES.dark),
      // Faded out as you zoom in. Controlled airspace nests, and now that CTR
      // and CTA share a hue the layers reinforce rather than partly cancel:
      // zoomed into London you sit inside a CTR, two CTAs and a TMA at once,
      // and at a flat 0.06 the whole viewport turns brown. Far enough out the
      // fill is what shows an airspace's extent, so it earns its place there.
      // (Some themes disable the fill outright - see applyTheme().)
      "fill-opacity": airspaceFillOpacityExpr(),
    },
  });
  map.addLayer({
    id: "airspace-line",
    type: "line",
    source: "airspace",
    layout: { "line-join": "round" },
    paint: {
      "line-color": airspaceColour(THEMES.dark),
      "line-width": ["interpolate", ["linear"], ["zoom"], 6, 0.7, 11, 1.8],
      "line-opacity": 0.7,
    },
  });
  map.addLayer({
    id: "airspace-label",
    type: "symbol",
    source: "airspace",
    minzoom: AIRSPACE_LABEL_ZOOM,
    layout: {
      "text-field": ["get", "name"],
      "text-font": THEMES.dark.fontStack,
      "text-size": 11,
      "text-max-width": 10,
      "text-allow-overlap": false,
      "text-optional": true,
    },
    paint: {
      // Held well back. The name is there to answer "what is this boundary",
      // not to compete with the traffic drawn on top of it.
      "text-color": airspaceColour(THEMES.dark),
      "text-opacity": 0.5,
      "text-halo-color": THEMES.dark.bg,
      "text-halo-width": 1,
    },
  });
}

/** Aerodromes from the AIP, as their published reference points.
 *
 * Same deal as the airspace: static, generated offline, and absent rather than
 * broken if nobody has run the converter.
 */
async function loadAerodromes() {
  let data;
  try {
    const response = await fetch(AERODROMES_URL);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    data = await response.json();
  } catch (e) {
    console.warn("aerodromes unavailable", e);
    return;
  }

  // Filed under the airspace panel's count map, since that is the one
  // AERODROME_PANEL_VALUE is read from - one count regardless of AD vs HP, to
  // match the single on/off toggle it sits next to.
  state.airspaceCounts.set(AERODROME_PANEL_VALUE, (data.features ?? []).length);

  map.addSource("aerodromes", { type: "geojson", data });
  map.addLayer({
    id: "aerodromes",
    type: "circle",
    source: "aerodromes",
    paint: {
      // A ring rather than a disc, so a marker sitting inside a CTR does not
      // read as a blob of airspace. Heliports draw smaller: there are five of
      // them and they are not places this map's traffic lands.
      "circle-radius": ["interpolate", ["linear"], ["zoom"],
                        6, ["case", ["==", ["get", "kind"], "HP"], 1.3, 2],
                        11, ["case", ["==", ["get", "kind"], "HP"], 2.6, 4]],
      "circle-color": THEMES.dark.bg,
      "circle-opacity": 0.55,
      "circle-stroke-width": 1.2,
      "circle-stroke-color": THEMES.dark.aerodrome,
    },
  });
  map.addLayer({
    id: "aerodrome-label",
    type: "symbol",
    source: "aerodromes",
    minzoom: 7.5,
    layout: {
      // The ICAO code is what a pilot reads; the full name only earns its space
      // once there is room for it.
      "text-field": ["step", ["zoom"],
                     ["get", "icao"],
                     10.5, ["concat", ["get", "icao"], "\n", ["get", "name"]]],
      "text-font": THEMES.dark.fontStack,
      "text-size": 10,
      "text-offset": [0, 0.8],
      "text-anchor": "top",
      "text-max-width": 10,
      "text-allow-overlap": false,
      "text-optional": true,
    },
    paint: {
      "text-color": THEMES.dark.aerodrome,
      "text-halo-color": THEMES.dark.bg,
      "text-halo-width": 1.2,
    },
  });
}

const airspaceColour = (theme) => theme.airspaceUniform
  ?? ["match", ["get", "kind"], ...Object.entries(theme.airspace).flat(), "#8b949e"];

/** The one registry every label-bearing layer is driven from: selection,
 *  label dragging, leader lines, search and the details panel all loop over
 *  this rather than branching on "is it OGN or is it ARTAS". Adding a third
 *  feed later means adding an entry here, not another parallel code path -
 *  which is exactly what the ARTAS overlay grew into before this.
 *
 *  Per entry:
 *    idProp     - the feature property holding the unique id, and the
 *                 "match" target textOffsetExpr() builds against
 *    items()    - the rendered list to look a live item up in
 *    labelText  - reuses the exact function that produces what's drawn, so
 *                 updateLabelLeaders() measures the real label
 *    iconImage  - base icon-image expression, before any -selected suffix
 *    selectBox  - the companion layer drawing the selection outline
 *    trailDots  - that layer's breadcrumb layer, recoloured with selection
 *    search     - fields matched by the search box, plus how to title a hit
 *    details    - which panel renderer describes it
 *    altFt      - feet of altitude for an item, normalising each feed's own
 *                 unit (metres for OGN, flight-level hundreds for ARTAS) -
 *                 the monitor's vertical-separation check (updateMonitor())
 *                 is one comparison across both feeds, not two
 *    monitorLabel - how an item reads in the monitor panel's slot rows
 *
 *  "artas-select-box"/"aircraft-select-box" appear as entries too so their
 *  text-offset tracks a dragged label; they are not draggable themselves
 *  (mousedown is only wired for layers rendering visible text).
 *
 *  Declared before the expression builders below, which resolve idProp and
 *  iconImage through it. */
const LABEL_LAYERS = {
  aircraft: {
    idProp: "address",
    draggable: true,
    items: () => state.rendered ?? [],
    labelText: (a) => labelFor(a),
    iconImage: ["get", "icon"],
    selectBox: "aircraft-select-box",
    trailDots: "trail-dots",
    search: {
      fields: (a) => [a.address, a.registration, a.cn],
      title: (a) => a.registration || a.cn || "Unidentified",
      sub: (a) => a.address,
    },
    details: (a) => showDetails(a),
    leaderProps: (a) => ({ type: a.type ?? 0, source: a.source ?? "Other" }),
    altFt: (a) => (a.alt == null ? null : a.alt * M_TO_FT),
    monitorLabel: (a) => callsignFor(a),
  },
  artas: {
    idProp: "trackId",
    draggable: true,
    items: () => state.artasRendered ?? [],
    labelText: (a) => artasLabelFor(a),
    iconImage: ["concat", "artas-", ["get", "icon"]],
    selectBox: "artas-select-box",
    trailDots: "artas-trail-dots",
    search: {
      fields: (a) => [a.ac_id, a.flight_identifier, a.callsign, String(a.track_number ?? "")],
      title: (a) => a.ac_id || a.flight_identifier || `Track ${a.track_number}`,
      sub: (a) => `ARTAS · TN${a.track_number}`,
    },
    details: (a) => showArtasDetails(a),
    leaderProps: () => ({ source: "ARTAS" }),
    // Flight levels are already hundreds of feet by definition, so this is a
    // plain ×100, not a physical-unit conversion - same rule renderArtasFrame()
    // uses for the "artas" layer's own altFt property.
    altFt: (a) => ((a.calculated_height ?? a.mode_c) == null ? null : (a.calculated_height ?? a.mode_c) * 100),
    monitorLabel: (a) => `ARTAS ${a.ac_id || a.flight_identifier || `TN${a.track_number}`}`,
  },
  "aircraft-select-box": {
    idProp: "address", draggable: false, items: () => state.rendered ?? [],
    labelText: (a) => labelFor(a), offsetLayer: "aircraft",
  },
  "artas-select-box": {
    idProp: "trackId", draggable: false, items: () => state.artasRendered ?? [],
    labelText: (a) => artasLabelFor(a), offsetLayer: "artas",
  },
};

/** The label-bearing layers proper - the two that actually draw a return and
 *  its data block, excluding the select-box companions. */
const SELECTABLE_LAYERS = ["aircraft", "artas"];

/** Every builder below reads `state.selected`/`state.theme` fresh on each
 *  call, so a layer built from one (at creation, on selection, or on a theme
 *  switch) is never a stale snapshot of whichever was current when the layer
 *  was made.
 *
 *  All of them are keyed by layer id and resolved through LABEL_LAYERS rather
 *  than being written once per feed: an ARTAS return and an OGN aircraft are
 *  the same kind of thing to a reader, and how a selection *looks* is a
 *  property of the map style (theme.selectionStyle), never of which feed the
 *  position came from. Matching an empty string - no feature's id is "" -
 *  doubles as "nothing selected" without a separate branch. */
const selectedIdOn = (layerId) =>
  state.selected?.layerId === layerId ? state.selected.id : null;

const selectionFilter = (layerId) => [
  "==",
  ["get", LABEL_LAYERS[layerId].idProp],
  ["literal", selectedIdOn(layerId) ?? ""],
];

// Either monitor slot can be on either feed (see assignMonitorSlot()), so
// this pulls out just the ids that belong to `layerId`, the same way
// selectedIdOn() picks state.selected apart by layer - a slot on the other
// layer contributes nothing here rather than needing a separate expression
// per feed. Only populated while the pair is actually in a near-miss - see
// updateMonitor(). An empty literal list makes "in" false for every feature,
// the same way selectionFilter's "" id doubles as "nothing selected".
const monitorAlertIdsFor = (layerId) => {
  if (!state.monitor.current?.alert) return [];
  const { a, b } = state.monitor;
  return [a, b].filter((slot) => slot?.layerId === layerId).map((slot) => slot.id);
};
const monitorAlertFilter = (layerId) => [
  "in", ["get", LABEL_LAYERS[layerId].idProp], ["literal", monitorAlertIdsFor(layerId)],
];

/** Only the "recolour" styles swap in the `-selected` tint; under "box" the
 *  icon keeps its own colour and an outline round the data block carries the
 *  selection instead (see selectBoxVisibility). A near-miss overrides either
 *  style - it is not a UI-selection state, so it recolours the icon red even
 *  under "box" themes that otherwise never retint the return itself. */
const iconImageExpr = (layerId, theme) => {
  const base = LABEL_LAYERS[layerId].iconImage;
  const selectedSuffix = theme.selectionStyle === "recolour" ? "-selected" : "";
  return ["concat", base, ["case",
    monitorAlertFilter(layerId), "-alert",
    selectionFilter(layerId), selectedSuffix,
    "",
  ]];
};

// The radar theme's aircraft/receiver glyphs (drawHollowCircle, drawSquare)
// are both drawn at the same 34u-wide footprint, so one pair of icon-size
// numbers covers both layers. Chosen to match the zoom-graded radius the
// aerodromes layer draws its AD circles at (2px at zoom 6, 4px at zoom 11 -
// see loadAerodromes), so a radar return and an aerodrome ring read as the
// same size marker rather than the aircraft dwarfing everything else on
// screen.
const SMALL_MARKER_SIZE_EXPR = ["interpolate", ["linear"], ["zoom"], 6, 0.12, 11, 0.24];

// MapLibre allows only one zoom-based interpolate/step per expression, so the
// selected/unselected split can't be a ["case", ..., interpolateA, interpolateB]
// wrapping two of them (that throws "Only one zoom-based ... subexpression may
// be used" at setLayoutProperty time - caught the hard way). interpolate has
// to be the outermost expression instead, with the case split moved down into
// each stop's own output.
//
// ARTAS returns are always drawn at the small-marker size: they are fixed ATC
// symbols, so unlike the OGN silhouettes there is no larger artwork to scale
// up to. The OGN layer follows its theme's own icon kind.
//
// A near-miss gets the same size bump as a selection - "emphasised", not
// "selected": the two are independent (a monitored aircraft may or may not
// also be the one currently selected for the details panel) but read the
// same way on the map, so they share one enlarged size rather than a selected
// aircraft shrinking back down the moment it also starts a near-miss.
const emphasizedFilter = (layerId) => ["any", selectionFilter(layerId), monitorAlertFilter(layerId)];
const iconSizeExpr = (layerId, theme) =>
  layerId !== "aircraft" || theme.aircraftIconKind === "hollow-circle"
    ? ["interpolate", ["linear"], ["zoom"],
        6, ["case", emphasizedFilter(layerId), 0.16, 0.12],
        11, ["case", emphasizedFilter(layerId), 0.33, 0.24]]
    : ["case", emphasizedFilter(layerId), 0.68, 0.5];
const receiverIconSizeExpr = (theme) =>
  theme.receiverIconKind === "square" ? SMALL_MARKER_SIZE_EXPR : 0.5;

// Falls back to theme.aircraft where a theme has no separate text colour (the
// dark theme never named one - a single colour drives both there).
//
// Deliberately does not recolour for a monitor alert the way iconImageExpr()
// does - the icon (and the monitor line/its distance label) turning red is
// the alert signal; the data block stays legible in its ordinary colour
// rather than the whole label going red along with it.
const textColorExpr = (layerId, theme) => {
  const base = theme.aircraftText ?? theme.aircraft;
  return ["case",
    selectionFilter(layerId), theme.selectionStyle === "recolour" ? theme.selected : base,
    base,
  ];
};
const trailDotsColorExpr = (layerId, theme) =>
  theme.selectionStyle === "recolour"
    ? ["case", selectionFilter(layerId), theme.selected, theme.trail]
    : theme.trail;

/** The outline round a selected data block is only ever drawn under a "box"
 *  theme; under "recolour" the tint carries the selection and a box on top of
 *  it would be saying the same thing twice. */
const selectBoxVisibility = (theme) =>
  theme.selectionStyle === "box" ? "visible" : "none";


/** A same-size canvas, drawn by the given callback. Every icon in the app -
 *  fetched-and-tinted or hand-drawn - is built through this one path. */
function makeIconCanvas(draw, size = ICON_PIXELS) {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = size;
  draw(canvas.getContext("2d", { willReadFrequently: true }), size);
  return canvas;
}
const imageDataOf = (canvas) =>
  canvas.getContext("2d", { willReadFrequently: true }).getImageData(0, 0, canvas.width, canvas.height);

/** Registers or replaces an image, preferring an in-place swap.
 *
 * updateImage() avoids the removeImage()+addImage() gap that would otherwise
 * leave a name briefly unregistered - and briefly invisible - on a theme
 * switch. Safe here because every icon in the app is rasterised at the same
 * ICON_PIXELS size regardless of theme, which is updateImage()'s one
 * requirement.
 */
const setImage = (name, imageData) =>
  map.hasImage(name)
    ? map.updateImage(name, imageData)
    : map.addImage(name, imageData, { pixelRatio: 2 });

// The four per-type SVGs never change, only the colour they get tinted with -
// fetched once per URL and reused across every theme switch back to the
// silhouette icon set, rather than re-fetched every time.
const svgCache = new Map();

async function fetchSvg(url) {
  if (svgCache.has(url)) return svgCache.get(url);
  const response = await fetch(url);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const text = await response.text();
  svgCache.set(url, text);
  return text;
}

/** Registers every aircraft icon, in both selection states, before the layer
 *  that references them.
 *
 * The "silhouette" kind (the dark theme) fetches and tints the real per-type
 * SVGs; a missing icon-image renders nothing at all, so a failed fetch falls
 * back to the generic arrow and says so rather than silently blanking a whole
 * category of aircraft. The "hollow-circle" kind (radar) draws its own bitmap
 * for every name and never touches the network, so switching to it is
 * instant - and, unlike the silhouettes, every aircraft type gets the same
 * glyph, matching how an actual radar return carries no airframe information.
 */
async function registerAircraftIcons(theme) {
  const tints = iconTints(theme);
  const drawGeneric = theme.aircraftIconKind === "hollow-circle" ? hollowCircleIcon : triangleIcon;
  for (const [suffix, colour] of tints) {
    setImage(`generic${suffix}`, drawGeneric(colour));
  }

  for (const [name, url] of Object.entries(ICON_SOURCES)) {
    if (theme.aircraftIconKind !== "silhouette") {
      for (const [suffix, colour] of tints) setImage(`${name}${suffix}`, hollowCircleIcon(colour));
      continue;
    }
    try {
      const svg = await fetchSvg(url);
      for (const [suffix, colour] of tints) {
        setImage(`${name}${suffix}`, await rasterise(svg, colour));
      }
    } catch (e) {
      console.warn(`icon "${name}" failed to load`, e);
      showError(`Aircraft icon "${name}" failed to load; using the default marker.`);
      for (const [suffix, colour] of tints) {
        if (!map.hasImage(`${name}${suffix}`)) setImage(`${name}${suffix}`, triangleIcon(colour));
      }
    }
  }
}

/** Registers the two ground-station icons - one glyph shared by every
 *  receiver, coloured by online/offline state rather than tinted per
 *  selection the way aircraft are. */
function registerReceiverIcons(theme) {
  const draw = theme.receiverIconKind === "square"
    ? (colour) => squareIcon(colour)
    : (colour) => stationIcon(colour, theme.bg);
  setImage("receiver-online", draw(theme.receiverOnline));
  setImage("receiver-offline", draw(theme.receiverOffline));
}

/** Registers the three ARTAS return symbols.
 *
 * Unlike registerAircraftIcons(), these are always the real SVGs regardless
 * of theme - they exist specifically to reproduce a fixed ATC symbol set, so
 * substituting a generic dot for them under the radar theme would defeat the
 * point. A failed fetch falls back to a hollow circle and says so, the same
 * "visible fallback, never silent" rule the aircraft icons follow.
 */
async function registerArtasIcons(theme) {
  // Two tints, like registerAircraftIcons(): under a "recolour" theme a
  // selected return swaps to the -selected variant, so both have to exist
  // whichever theme is active when this runs.
  for (const [name, url] of Object.entries(ARTAS_ICON_SOURCES)) {
    try {
      const svg = await fetchSvg(url);
      for (const [suffix, colour] of iconTints(theme)) {
        setImage(`artas-${name}${suffix}`, await rasterise(svg, colour));
      }
    } catch (e) {
      console.warn(`ARTAS icon "${name}" failed to load`, e);
      showError(`ARTAS icon "${name}" failed to load; using a placeholder marker.`);
      for (const [suffix, colour] of iconTints(theme)) {
        if (!map.hasImage(`artas-${name}${suffix}`)) {
          setImage(`artas-${name}${suffix}`, hollowCircleIcon(colour));
        }
      }
    }
  }
}

// The selection outline is deliberately a single CSS pixel - the thinnest a
// line can be drawn - because at anything heavier it reads as a chunky
// highlight rather than the fine cursor box an ATC display draws. Kept at
// pixelRatio 1 with an integer stroke: a 1px line rasterised at 2x and scaled
// back down lands between device pixels and greys out into a 2px smear, which
// is exactly what made earlier attempts look thick.
const SELECT_BOX_SIZE = 32;
const SELECT_BOX_BORDER = 1;

function drawSelectBoxIcon(ctx, size) {
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = SELECT_BOX_BORDER;
  // Half-pixel offset so a 1px stroke lands *on* a pixel row rather than
  // straddling two and being drawn as two half-intensity ones.
  const half = SELECT_BOX_BORDER / 2;
  ctx.strokeRect(half, half, size - SELECT_BOX_BORDER, size - SELECT_BOX_BORDER);
}

/** The outline drawn around a selected data block (see addSelectBoxLayer).
 *  Registered as a nine-slice image - `content` marks the stretchable
 *  interior and `stretchX`/`stretchY` say which of it can grow - so
 *  icon-text-fit can resize it to fit any label without smearing the border
 *  out of proportion. One shared image for every layer; always white, so it
 *  is independent of theme. */
function registerSelectBoxIcon() {
  const inset = SELECT_BOX_BORDER + 1;
  const far = SELECT_BOX_SIZE - inset;
  const imageData = imageDataOf(makeIconCanvas(drawSelectBoxIcon, SELECT_BOX_SIZE));
  map.addImage("select-box", imageData, {
    content: [inset, inset, far, far],
    stretchX: [[inset, far]],
    stretchY: [[inset, far]],
    pixelRatio: 1,
  });
}

/** Adds the outline layer that shows `layerId`'s current selection, directly
 *  beneath the layer it belongs to so the real icon and text draw over it.
 *  Identical for every label-bearing layer - the whole point of the
 *  LABEL_LAYERS registry - so OGN and ARTAS can never drift apart again. */
function addSelectBoxLayer(layerId, theme) {
  const config = LABEL_LAYERS[layerId];
  map.addLayer({
    id: config.selectBox,
    type: "symbol",
    source: layerId,
    filter: selectionFilter(layerId),
    layout: {
      visibility: selectBoxVisibility(theme),
      "icon-image": "select-box",
      "icon-text-fit": "both",
      "icon-text-fit-padding": [3, 6, 3, 6],
      "icon-allow-overlap": true,
      // An invisible copy of the label, purely so icon-text-fit has something
      // this layer owns to size the box against.
      "text-field": ["get", "label"],
      "text-font": theme.fontStack,
      "text-size": AIRCRAFT_TEXT_SIZE,
      "text-offset": textOffsetExpr(layerId),
      "text-anchor": "top",
      "text-justify": "left",
      "text-line-height": 1.1,
      "text-allow-overlap": true,
    },
    paint: { "text-opacity": 0 },
  }, layerId);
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
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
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
function drawTriangle(ctx, colour, size) {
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
}
const triangleIcon = (colour, size = ICON_PIXELS) =>
  imageDataOf(makeIconCanvas((ctx, s) => drawTriangle(ctx, colour, s), size));

/** The radar theme's aircraft return: a hollow ring rather than a filled
 *  shape, so it reads as "a contact" and not as a miniature airframe -
 *  real returns carry no silhouette information. No fill, so a stroke colour
 *  is the only input; `icon-rotate` staying bound to heading is harmless,
 *  rotating a circle is a no-op. */
function drawHollowCircle(ctx, colour, size) {
  const u = size / 64;
  ctx.beginPath();
  ctx.arc(32 * u, 32 * u, 17 * u, 0, Math.PI * 2);
  ctx.strokeStyle = colour;
  ctx.lineWidth = 4 * u;
  ctx.stroke();
}
const hollowCircleIcon = (colour, size = ICON_PIXELS) =>
  imageDataOf(makeIconCanvas((ctx, s) => drawHollowCircle(ctx, colour, s), size));

/** The dark theme's ground-station glyph: a filled dot with an outline in the
 *  theme's background colour, reproducing the look of the plain circle layer
 *  this replaced. */
function drawStationDot(ctx, colour, outlineColour, size) {
  const u = size / 64;
  ctx.beginPath();
  ctx.arc(32 * u, 32 * u, 11 * u, 0, Math.PI * 2);
  ctx.fillStyle = colour;
  ctx.fill();
  ctx.strokeStyle = outlineColour;
  ctx.lineWidth = 3 * u;
  ctx.stroke();
}
const stationIcon = (colour, outlineColour, size = ICON_PIXELS) =>
  imageDataOf(makeIconCanvas((ctx, s) => drawStationDot(ctx, colour, outlineColour, s), size));

/** The radar theme's ground-station glyph: a plain filled square - deliberately
 *  not a circle, so it can never be mistaken for the (also circular, in this
 *  theme) aircraft return next to it. Same 34u-wide footprint as
 *  drawHollowCircle, so SMALL_MARKER_SIZE_EXPR sizes both identically. */
function drawSquare(ctx, colour, size) {
  const u = size / 64;
  const half = 17 * u;
  ctx.fillStyle = colour;
  ctx.fillRect(32 * u - half, 32 * u - half, half * 2, half * 2);
}
const squareIcon = (colour, size = ICON_PIXELS) =>
  imageDataOf(makeIconCanvas((ctx, s) => drawSquare(ctx, colour, s), size));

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

/** Like api(), but streams the body so onProgress can report bytes received as
 *  they arrive - the only way to show real loading progress, since the
 *  response is one JSON blob rather than something with a known item count
 *  up front. Reports raw byte counts rather than a percentage: the browser
 *  transparently gunzips the response, so the bytes read here are already
 *  decoded and don't line up with the gzip Content-Length header - a ratio
 *  against that header would jump past 100% partway through, not stay at it. */
async function apiWithProgress(path, onProgress) {
  const response = await fetch(`${API}${path}`);
  if (!response.ok) {
    let detail = response.statusText;
    try { detail = (await response.json()).detail ?? detail; } catch { /* not json */ }
    throw new Error(detail);
  }
  if (!response.body) return response.json(); // no streaming support - just await it whole

  const reader = response.body.getReader();
  const chunks = [];
  let received = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    received += value.length;
    onProgress(received);
  }
  const merged = new Uint8Array(received);
  let offset = 0;
  for (const chunk of chunks) { merged.set(chunk, offset); offset += chunk.length; }
  return JSON.parse(new TextDecoder().decode(merged));
}

// Set once the very first /availability round-trip finishes (success or
// failure) - see loadAvailability(). setPresetRange() anchors "to" to
// whatever is already in the field (see its own docstring), so it can only
// ever pick up the real latest-available time if nothing has been written
// there yet; calling it before this fetch resolves would default "to" to the
// wall clock instead, which then never gets corrected since it stops being
// empty as soon as it's set once.
let initialRangeSet = false;

/** Bounds of captured history, used to keep the playback pickers from ever
 *  offering a date/time nothing was recorded for. Refreshed periodically since
 *  "latest" keeps moving as ingestion continues - the initial-range side
 *  effect below only ever fires once, so a later refresh can't reset a range
 *  the user has since chosen for themselves. */
async function loadAvailability() {
  let data;
  try {
    data = await api("/availability");
  } catch {
    // Non-fatal: pickers just stay unconstrained if this fails - but they
    // still need a starting value, so fall back to the wall clock rather
    // than leaving "from"/"to" blank forever.
    if (!initialRangeSet) { initialRangeSet = true; setPresetRange(1); }
    return;
  }
  if (!data.earliest || !data.latest) {
    if (!initialRangeSet) { initialRangeSet = true; setPresetRange(1); }
    return; // nothing captured yet
  }
  state.availability = {
    earliestMs: Date.parse(data.earliest),
    latestMs: Date.parse(data.latest),
    // Set of "YYYY-MM-DD" that actually hold positions. Capture has real
    // holes inside its own span, so the bounds alone would still offer empty
    // dates - see the /availability docstring.
    days: new Set(data.days ?? []),
  };
  for (const picker of datePickers) picker.refreshAvailability();
  if (!initialRangeSet) { initialRangeSet = true; setPresetRange(1); }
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

let pollInFlight = false;
let lastHealth = null, lastHealthAt = 0;
const HEALTH_POLL_MS = 15000;

async function pollLive() {
  // A hidden tab has nothing to draw, and a slow poll must not stack up behind
  // itself on a struggling server.
  if (document.hidden || pollInFlight) return;
  pollInFlight = true;
  try {
    const needHealth = !lastHealth || performance.now() - lastHealthAt > HEALTH_POLL_MS;
    const [live, health] = await Promise.all([
      api("/live"),
      needHealth ? api("/health") : Promise.resolve(lastHealth),
    ]);
    if (needHealth) { lastHealth = health; lastHealthAt = performance.now(); }
    state.live = live;
    recordHistory(live.aircraft);
    // A poll started just before switching to Playback can still resolve
    // after the switch; without this guard its status text would clobber
    // whatever loadPlayback() has since shown (loading progress, or the
    // finished summary).
    if (state.mode === "live") {
      setStatus(
        health.ingest_stalled ? `ingest stalled (${health.data_age_seconds}s)` : "",
        health.ingest_stalled ? "stalled" : ""
      );
      const aircraft = live.aircraft.map(toStateFromLive);
      renderAircraft(aircraft);
      extendTrack(aircraft);
      maybeFit(live.aircraft);
    }
    clearError();
  } catch (e) {
    setStatus(`API error: ${e.message}`, "error");
  } finally {
    pollInFlight = false;
  }
}

// Catch up immediately on returning to the tab instead of waiting out the interval.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && livePoller) pollLive();
});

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
          properties: {
            type: aircraft.type ?? 0, source: aircraft.source ?? "Other",
            // Only ever set for an ARTAS selection (see renderArtasFrame());
            // absent for OGN, where sourceFilterExpression()'s track_type
            // clause harmlessly no-ops on a missing property.
            track_type: aircraft.track_type ?? null,
          },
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

/** Parses a track list from a /playback or /artas/playback response into the
 *  {times, points} shape positionAt()/artasPositionAt() binary-search over. */
function parseTracks(data) {
  // The API sends each track's points as parallel arrays (t in epoch ms, then
  // one array per field) because per-point objects were most of the payload.
  // Rebuilt into objects here so positionAt() and the renderers stay as they were.
  return data.tracks.map((t) => {
    const cols = t.points;
    const fields = Object.keys(cols).filter((k) => k !== "t");
    const times = cols.t;
    const points = new Array(times.length);
    for (let i = 0; i < times.length; i++) {
      const p = {};
      for (const f of fields) p[f] = cols[f][i];
      points[i] = p;
    }
    return { ...t, times, points };
  }).filter((t) => t.times.length > 0);
}

/** Loads both OGN and ARTAS for the same range in one action, but as two
 *  independent requests (Promise.allSettled, not all): ARTAS is a manually
 *  imported, often-absent overlay, and OGN succeeding must never mask ARTAS
 *  failing silently, or vice versa - each gets its own line in the status/
 *  error text so a reader can tell "no ARTAS for this window" from "OGN is
 *  down" from "both fine".
 */
async function loadPlayback() {
  const from = $("from").value, to = $("to").value;
  if (!from || !to) return showError("Pick both a start and an end time.");
  // Belt and braces: createDatePicker's own cross-field bounds already keep
  // "from"/"to" from being set to an invalid pair through the UI, but a
  // value can still reach here some other way (typed into the hidden input
  // via devtools, a stale preset, ...).
  if (Date.parse(`${from}Z`) >= Date.parse(`${to}Z`)) {
    return showError("The start time must be before the end time.");
  }

  $("load").disabled = true;
  $("load-progress").removeAttribute("hidden");
  const started = Date.now();
  let bytesReceived = 0;
  const tick = () => {
    const secs = Math.round((Date.now() - started) / 1000);
    setStatus(bytesReceived > 0
      ? `loading… ${secs}s · ${(bytesReceived / 1024).toFixed(0)} KB`
      : `loading… ${secs}s`);
  };
  tick();
  const ticker = setInterval(tick, 500);

  // The picker's value carries no timezone; the API treats a naive timestamp
  // as UTC, and the pickers are populated in UTC to match.
  const qs = `from=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}`;
  const [ognResult, artasResult] = await Promise.allSettled([
    apiWithProgress(`/playback?${qs}`, (bytes) => { bytesReceived = bytes; }),
    api(`/artas/playback?${qs}`),
  ]);

  clearInterval(ticker);
  $("load-progress").setAttribute("hidden", "");
  $("load").disabled = false;

  const messages = [];
  // The actual span of returned rows per source (only pushed when a source
  // has any), unioned below to trim the loaded range to where data exists
  // instead of idling the clock through a requested window that's mostly
  // empty.
  const dataBounds = [];

  if (ognResult.status === "fulfilled") {
    const data = ognResult.value;
    const tracks = parseTracks(data);
    state.playback = {
      tracks, startMs: Date.parse(`${from}Z`), endMs: Date.parse(`${to}Z`),
      resolution: data.resolution_seconds,
    };
    if (data.data_from) dataBounds.push({ startMs: Date.parse(data.data_from), endMs: Date.parse(data.data_to) });
    if (data.truncated) messages.push("OGN truncated — narrow the range or area");
  } else {
    // A valid empty range, not null: tick()/renderPlaybackFrame() key off
    // state.playback existing, and the clock still has to run even if OGN
    // itself is unavailable for this window (e.g. only ARTAS was requested).
    state.playback = { tracks: [], startMs: Date.parse(`${from}Z`), endMs: Date.parse(`${to}Z`), resolution: 0 };
    messages.push(`OGN failed: ${ognResult.reason.message}`);
  }

  if (artasResult.status === "fulfilled") {
    const data = artasResult.value;
    const tracks = parseTracks(data);
    state.artas = { tracks, startMs: Date.parse(`${from}Z`), endMs: Date.parse(`${to}Z`) };
    if (data.data_from) dataBounds.push({ startMs: Date.parse(data.data_from), endMs: Date.parse(data.data_to) });
    if (data.truncated) messages.push("ARTAS truncated");
  } else {
    state.artas = null;
    messages.push(`ARTAS failed: ${artasResult.reason.message}`);
  }

  // Union across sources, not intersection: a source with no coverage at all
  // must not clip away another source's real data. Falls back to the full
  // requested range only when neither source returned anything to union
  // over (e.g. both empty, or both failed).
  if (dataBounds.length) {
    state.playback.startMs = Math.min(...dataBounds.map((b) => b.startMs));
    state.playback.endMs = Math.max(...dataBounds.map((b) => b.endMs));
  }

  state.clock = state.playback.startMs;
  state.playing = false;
  updatePlayButton();
  resetMonitorTracking();

  const flagged = messages.filter((m) => /failed|truncated/.test(m));
  setStatus(messages.join(" · "), flagged.length ? "error" : "");
  if (flagged.length) {
    showError(flagged.join(" · "));
  } else {
    clearError();
  }

  // Fit to where the aircraft actually are at the moment playback starts
  // (state.clock, just set above), not the bounding box of every point
  // across the whole loaded range - the latter routinely zoomed out to fit
  // flight paths that, from the clock's point of view, haven't happened yet.
  const fitPoints = [];
  for (const track of state.playback.tracks) {
    const at = positionAt(track, state.clock);
    if (at) fitPoints.push({ latitude: at.lat, longitude: at.lon });
  }
  for (const track of state.artas?.tracks ?? []) {
    const at = artasPositionAt(track, state.clock);
    if (at) fitPoints.push({ latitude: at.lat, longitude: at.lon });
  }

  state.fitted = false;
  maybeFit(fitPoints);
  renderPlaybackFrame();
  renderArtasFrame();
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

/** Same binary-search-and-interpolate shape as positionAt(), for ARTAS's own
 *  field set. track_type/mode_a/coasting are categorical, not numbers, so
 *  they're carried from the bracketing fix rather than interpolated. */
function artasPositionAt(track, t) {
  const { times, points } = track;
  if (t < times[0] || t > times[times.length - 1]) return null;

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
    mode_c: lerp(a.mode_c, b.mode_c, f),
    calculated_height: lerp(a.calculated_height, b.calculated_height, f),
    selected_flight_level: lerp(a.selected_flight_level, b.selected_flight_level, f),
    ground_speed_kt: lerp(a.ground_speed_kt, b.ground_speed_kt, f),
    calculated_ground_speed_kt: lerp(a.calculated_ground_speed_kt, b.calculated_ground_speed_kt, f),
    mode_a: a.mode_a,
    track_type: a.track_type,
    coasting: a.coasting,
  };
}

/** Headings wrap at 360; a naive lerp from 350 to 10 spins the long way round. */
function lerpAngle(a, b, f) {
  if (a == null || b == null) return a ?? b;
  let delta = ((b - a + 540) % 360) - 180;
  return (a + delta * f + 360) % 360;
}

/** First index i such that times[i] >= value, or times.length if none do.
 *  Lets a scan over a trailing window start where the window begins instead
 *  of walking every point from the start of the track. */
function lowerBound(times, value) {
  let lo = 0, hi = times.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (times[mid] < value) lo = mid + 1; else hi = mid;
  }
  return lo;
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
    if (track.address === selectedIdOn("aircraft")) {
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
      for (let i = lowerBound(track.times, since); i < track.times.length && track.times[i] <= state.clock; i++) {
        coords.push([track.points[i].lon, track.points[i].lat]);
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

/** Sibling to renderPlaybackFrame(), for the independently-loaded ARTAS
 *  overlay. Never called from live mode - state.artas is only ever populated
 *  by loadPlayback(), and cleared on the switch to live (see setMode()). */
/** Builds one rendered item from a track's interpolated position `at`. */
function artasItemAt(track, at) {
  return {
    // Matches the API's own grouping key - see the comment on
    // ARTAS_PLAYBACK_SQL in queries.py.
    trackId: String(track.track_number),
    lat: at.lat, lon: at.lon,
    mode_a: at.mode_a, mode_c: at.mode_c, calculated_height: at.calculated_height,
    selected_flight_level: at.selected_flight_level,
    ground_speed_kt: at.ground_speed_kt, calculated_ground_speed_kt: at.calculated_ground_speed_kt,
    track_type: at.track_type, coasting: at.coasting,
    ac_id: track.ac_id, flight_identifier: track.flight_identifier, callsign: track.callsign,
    track_number: track.track_number, flight_guid: track.flight_guid,
  };
}

function renderArtasFrame() {
  const artas = state.artas;
  if (!artas || !artas.tracks.length) {
    map.getSource("artas")?.setData({ type: "FeatureCollection", features: [] });
    map.getSource("artas-trail-dots")?.setData({ type: "FeatureCollection", features: [] });
    state.artasRendered = [];
    updateFilterCounts();
    updateMonitor();
    return;
  }

  const rendered = [];
  const trailFeatures = [];
  let selectedCoords = null;
  let selectedTrackType = null;
  const showTrails = $("show-trails").checked;
  for (const track of artas.tracks) {
    const at = artasPositionAt(track, state.clock);
    if (!at) continue;
    rendered.push(artasItemAt(track, at));

    // Same breadcrumb rule as OGN playback (playbackDots()) - it's generic
    // over track.times/track.points[i].{lon,lat}, so it works unchanged here.
    if (showTrails) {
      const dots = playbackDots(track, state.clock);
      for (let i = 0; i < dots.length; i++) {
        trailFeatures.push({
          type: "Feature",
          geometry: { type: "Point", coordinates: dots[i] },
          // track_type carried along so the Radar filter (hiddenTrackTypes)
          // hides a track's breadcrumbs along with its return - see
          // FILTERED_LAYERS/sourceFilterExpression().
          properties: { age: dots.length - i, source: "ARTAS", track_type: at.track_type },
        });
      }
    }

    // The selected track's flown-so-far path, same idea as renderPlaybackFrame()'s
    // selectedCoords for OGN - reuses the shared "track"/"track-casing" layers,
    // which is why this has to run after renderPlaybackFrame() each frame (see
    // tick()/loadPlayback()/the scrub handler): otherwise OGN's own
    // unconditional drawTrack(null) call there would immediately erase it.
    if (String(track.track_number) === selectedIdOn("artas")) {
      selectedCoords = [];
      for (let i = 0; i < track.times.length && track.times[i] <= state.clock; i++) {
        selectedCoords.push([track.points[i].lon, track.points[i].lat]);
      }
      selectedCoords.push([at.lon, at.lat]);
      selectedTrackType = at.track_type;
    }
  }

  map.getSource("artas")?.setData({
    type: "FeatureCollection",
    features: rendered.map((a) => ({
      type: "Feature",
      geometry: { type: "Point", coordinates: [a.lon, a.lat] },
      properties: {
        trackId: a.trackId,
        icon: artasIconFor(a.track_type),
        label: artasLabelFor(a),
        source: "ARTAS",
        track_type: a.track_type,
        // Feet, matching OGN's altFt (renderAircraft()) - flight levels are
        // already hundreds of feet by definition, so this is a plain ×100,
        // not a physical-unit conversion. calculated_height is the tracker's
        // fused estimate, preferred over raw mode_c - see artasLabelFor().
        altFt: (a.calculated_height ?? a.mode_c) == null ? null : (a.calculated_height ?? a.mode_c) * 100,
      },
    })),
  });
  map.getSource("artas-trail-dots")?.setData({ type: "FeatureCollection", features: trailFeatures });

  state.artasRendered = rendered;
  updateFilterCounts();

  const selectedId = selectedIdOn("artas");
  if (selectedId) {
    drawTrack(selectedCoords, { source: "ARTAS", track_type: selectedTrackType });
    const chosen = rendered.find((a) => a.trackId === selectedId);
    if (chosen) LABEL_LAYERS.artas.details(chosen);
  }
  updateMonitor();
}

/** Three-line data block for an ARTAS return: identity, altitude, ground
 *  speed - nothing else, matching the ATC data-block convention this exists
 *  to reproduce. Altitude prefers calculated_height (the tracker's fused
 *  estimate) over the raw measured mode_c - see the migration comment on
 *  both columns. Squawk and Selected Flight Level are shown in the details
 *  panel instead (see showArtasDetails()/setSflRow()), not on the map label. */
function artasLabelFor(a) {
  const identity = a.ac_id || a.flight_identifier
    || (a.track_number != null ? `TN${a.track_number}` : NO_VALUE);
  const fl = a.calculated_height ?? a.mode_c;
  const altitude = fl == null ? NO_VALUE : `FL${String(Math.round(fl)).padStart(2, "0")}`;
  const speed = a.calculated_ground_speed_kt ?? a.ground_speed_kt;
  const speedText = speed == null ? NO_VALUE : `G${Math.round(speed)}`;
  return [identity, altitude, speedText].join("\n");
}

/** Drives playback. Advancing by real elapsed time × speed keeps the animation
 *  honest on a slow frame instead of drifting. The clock itself still advances
 *  every animation frame, but the (expensive) map re-render is capped at
 *  PLAYBACK_RENDER_MS - see its comment. Reaching the end of the range always
 *  renders immediately regardless of that cap, so playback never stops on a
 *  stale frame. */
function tick(now) {
  if (state.playing && state.playback) {
    const elapsed = state.lastFrame ? now - state.lastFrame : 0;
    state.clock += elapsed * state.speed;
    let finished = false;
    if (state.clock >= state.playback.endMs) {
      state.clock = state.playback.endMs;
      state.playing = false;
      finished = true;
      updatePlayButton();
    }
    if (finished || now - state.lastRender >= PLAYBACK_RENDER_MS) {
      renderPlaybackFrame();
      renderArtasFrame();
      state.lastRender = now;
    }
  }
  state.lastFrame = now;
  requestAnimationFrame(tick);
}

/* -------------------------------------------------------------- renderer -- */

// MapLibre GeoJSON feature ids are numeric; the hex device address already is
// one underneath, and parsing it gives a stable, collision-free id per
// aircraft without inventing a second identifier scheme. Six hex digits tops
// out at 0xFFFFFF, nowhere near float precision limits.
const addressId = (address) => parseInt(address, 16);

/** Built as a "match" on the layer's id property rather than reading an
 *  offset out of each feature's own properties: GeoJSON sources go through
 *  the same tiling MapLibre uses for real vector tiles, which - like the
 *  vector tile spec itself - only preserves scalar (string/number/boolean)
 *  property values; an array-valued property silently comes back as its
 *  string representation (confirmed directly: reading it back gave the
 *  string "[0,1.2]", not an array), which text-offset then can't use.
 *  Embedding each offset as a ["literal", ...] branch here instead keeps it
 *  inside the style expression itself, which never goes through that
 *  pipeline. Rebuilt and reapplied via setLayoutProperty whenever a drag
 *  moves a label (see wireLabelDrag) - the same pattern the selection-
 *  expression builders elsewhere already use for state that changes after
 *  the layer is created. state.labelOffsets is keyed "layerId:id" - offsets
 *  for every layer share one map, so this picks out just this layer's own. */
function textOffsetExpr(layerId) {
  const idProp = LABEL_LAYERS[layerId].idProp;
  const branches = [];
  for (const [key, offset] of state.labelOffsets) {
    const sep = key.indexOf(":");
    if (key.slice(0, sep) !== layerId) continue;
    branches.push(key.slice(sep + 1), ["literal", offset]);
  }
  if (!branches.length) return ["literal", DEFAULT_LABEL_OFFSET];
  return ["match", ["get", idProp], ...branches, ["literal", DEFAULT_LABEL_OFFSET]];
}

/** Right-click-drag on a label-bearing layer (its icon or its label - one
 *  symbol layer, so either grabs it) moves just the label, independent of
 *  the icon beneath it - for pulling a label clear of a neighbour in crowded
 *  traffic. Wires every draggable entry in LABEL_LAYERS identically, so a
 *  new label layer only has to be added there to get this for free. Updates
 *  state.labelOffsets and reapplies textOffsetExpr() at most once per
 *  animation frame, rather than on every raw mousemove. */
function wireLabelDrag() {
  let drag = null; // { key, startPx: [x, y], startOffset: [dx, dy] }
  let pending = false;

  for (const [layerId, config] of Object.entries(LABEL_LAYERS)) {
    if (!config.draggable) continue;
    map.on("mousedown", layerId, (e) => {
      if (e.originalEvent.button !== 2) return; // right button only - left is select/pan
      const key = `${layerId}:${e.features[0].properties[config.idProp]}`;
      drag = {
        key,
        startPx: [e.point.x, e.point.y],
        startOffset: state.labelOffsets.get(key) ?? DEFAULT_LABEL_OFFSET,
      };
      map.getCanvas().style.cursor = "grabbing";
    });
  }

  map.on("mousemove", (e) => {
    if (!drag) return;
    state.labelOffsets.set(drag.key, [
      drag.startOffset[0] + (e.point.x - drag.startPx[0]) / AIRCRAFT_TEXT_SIZE,
      drag.startOffset[1] + (e.point.y - drag.startPx[1]) / AIRCRAFT_TEXT_SIZE,
    ]);
    if (!pending) {
      pending = true;
      // Capture the layer id now, not read it from `drag` when the frame
      // actually runs - mouseup (and so endDrag(), which nulls `drag`) can
      // fire before the next animation frame on a fast drag, which turned
      // this into a crash (drag.key on null) that silently ate the frame.
      const layerId = drag.key.slice(0, drag.key.indexOf(":"));
      requestAnimationFrame(() => {
        pending = false;
        applyLabelOffset(layerId);
        updateLabelLeaders();
      });
    }
  });

  const endDrag = () => {
    if (!drag) return;
    drag = null;
    map.getCanvas().style.cursor = "";
  };
  map.on("mouseup", endDrag);
  map.on("mouseout", endDrag); // pointer left the map entirely while still down
}

/** Applies textOffsetExpr(layerId) to that layer, plus any other layer whose
 *  offsets are meant to track it (see "offsetLayer" in LABEL_LAYERS - the
 *  ARTAS select-box has to move with a dragged ARTAS label, since it isn't
 *  draggable on its own). */
function applyLabelOffset(layerId) {
  map.setLayoutProperty(layerId, "text-offset", textOffsetExpr(layerId));
  for (const [otherId, config] of Object.entries(LABEL_LAYERS)) {
    if (config.offsetLayer === layerId) map.setLayoutProperty(otherId, "text-offset", textOffsetExpr(layerId));
  }
}

/** Roughly estimates a label's on-screen footprint from its text, so
 *  updateLabelLeaders() can end the leader at whichever corner of the box is
 *  actually closest to the icon rather than at the box's anchor point -
 *  which, for a wide label anchored top-*center*, can sit well inside the
 *  box and make the line appear to cut through the text. Not pixel-exact
 *  (there's no way to read MapLibre's own glyph layout back out), but close
 *  enough that the line visibly lands on an edge instead of through it. */
function measureLabelBox(text) {
  const lines = text.split("\n");
  const widestLine = lines.reduce((w, l) => Math.max(w, l.length), 0);
  return {
    width: widestLine * AIRCRAFT_TEXT_SIZE * 0.62,
    height: lines.length * AIRCRAFT_TEXT_SIZE * 1.1,
  };
}

/** The line connecting a dragged label back to its icon. Its endpoint can't
 *  be a fixed lng/lat computed once at drag time: text-offset places a label
 *  a fixed number of *pixels* from its icon regardless of zoom, so the
 *  geographic point that currently sits there shifts every time the icon
 *  moves or the view pans/zooms - this recomputes it from the icon's current
 *  projected position each time it's called (on every drag frame, every
 *  re-render, and every map "move"). Runs over every LABEL_LAYERS entry that
 *  actually has an offset, so OGN and ARTAS share this one pass rather than
 *  needing their own copies. */
function updateLabelLeaders() {
  const features = [];
  for (const [key, offset] of state.labelOffsets) {
    const sep = key.indexOf(":");
    const layerId = key.slice(0, sep);
    const id = key.slice(sep + 1);
    const config = LABEL_LAYERS[layerId];
    if (!config) continue;
    const item = config.items().find((r) => String(r[config.idProp]) === id);
    if (!item) continue;

    const iconPx = map.project([item.lon, item.lat]);
    // text-anchor "top" centres the box horizontally on the anchor and grows
    // it downward, so this is where its edges actually land.
    const anchorPx = {
      x: iconPx.x + offset[0] * AIRCRAFT_TEXT_SIZE,
      y: iconPx.y + offset[1] * AIRCRAFT_TEXT_SIZE,
    };
    const box = measureLabelBox(config.labelText(item));
    const x0 = anchorPx.x - box.width / 2, x1 = anchorPx.x + box.width / 2;
    const y0 = anchorPx.y, y1 = anchorPx.y + box.height;

    // The closest point on the label's rectangle to the icon, found by
    // clamping the icon's own position into it. This slides continuously
    // along whichever edge faces the icon and only settles on a corner when
    // the icon is genuinely diagonal to the box - where picking the nearest
    // of the four corners instead made the line jump between them as a drag
    // crossed the diagonals.
    const endPx = [
      Math.min(Math.max(iconPx.x, x0), x1),
      Math.min(Math.max(iconPx.y, y0), y1),
    ];

    // Start a few pixels out from the icon rather than on it, so the line
    // reads as pointing at the return instead of growing out of it. Dropped
    // entirely once the label is closer than that gap, where a line would be
    // shorter than the space it is meant to leave.
    const dx = endPx[0] - iconPx.x, dy = endPx[1] - iconPx.y;
    const length = Math.hypot(dx, dy);
    if (length <= LEADER_ICON_GAP_PX) continue;
    const startPx = [
      iconPx.x + (dx / length) * LEADER_ICON_GAP_PX,
      iconPx.y + (dy / length) * LEADER_ICON_GAP_PX,
    ];

    const start = map.unproject(startPx), end = map.unproject(endPx);
    features.push({
      type: "Feature",
      geometry: { type: "LineString", coordinates: [[start.lng, start.lat], [end.lng, end.lat]] },
      // type/source so applyFilters()'s expression can hide this along with
      // the label it points to - otherwise filtering out an aircraft (or
      // ARTAS) would leave its leader line dangling with nothing at the
      // other end.
      properties: config.leaderProps?.(item)
        ?? LABEL_LAYERS[config.offsetLayer].leaderProps(item),
    });
  }
  map.getSource("label-leaders")?.setData({ type: "FeatureCollection", features });
}

function resetLabelOffsets() {
  state.labelOffsets.clear();
  for (const layerId of Object.keys(LABEL_LAYERS)) {
    map.setLayoutProperty(layerId, "text-offset", textOffsetExpr(layerId));
  }
  updateLabelLeaders();
}

function renderAircraft(list) {
  state.rendered = list;
  updateFilterCounts();
  map.getSource("aircraft")?.setData({
    type: "FeatureCollection",
    features: list.map((a) => ({
      type: "Feature",
      // A stable id, not just a stable *position*, is what this buys: without
      // one, every setData() (live polls every three seconds, or every frame
      // during playback) is indistinguishable from replacing the aircraft
      // with new ones, so MapLibre re-runs label collision from scratch and
      // the text fades out and back in each time. The icon never showed this
      // - icon-allow-overlap:true skips collision entirely - which is why
      // only the label was seen to flicker while the return itself jumped
      // straight to its new position.
      id: addressId(a.address),
      geometry: { type: "Point", coordinates: [a.lon, a.lat] },
      properties: {
        address: a.address,
        alt: a.alt ?? 0,
        // Feet, for the Level filter (app.js:applyLevelFilter) - shared with
        // ARTAS's altFt so one band works across both feeds. null (not 0)
        // when unknown, so a missing altitude is never treated as "on the
        // ground" and dimmed by a low band.
        altFt: a.alt == null ? null : a.alt * M_TO_FT,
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
  updateLabelLeaders();
  const selectedId = selectedIdOn("aircraft");
  if (selectedId) {
    const chosen = list.find((a) => a.address === selectedId);
    if (chosen) LABEL_LAYERS.aircraft.details(chosen);
  }
  updateMonitor();
}

/* ------------------------------------------------------------- monitor -- */

/** Great-circle distance in nautical miles - the unit separation minima are
 *  actually published in, so the threshold compare needs no conversion. */
function haversineNm(lat1, lon1, lat2, lon2) {
  const rad = Math.PI / 180;
  const dLat = (lat2 - lat1) * rad;
  const dLon = (lon2 - lon1) * rad;
  const h = Math.sin(dLat / 2) ** 2 +
    Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * EARTH_RADIUS_NM * Math.asin(Math.sqrt(h));
}

/** Looks up a monitor slot's current item on its own feed - state.rendered
 *  for an "aircraft" slot, state.artasRendered for an "artas" one - through
 *  the same LABEL_LAYERS registry everything else here is keyed by, so a
 *  slot behaves identically regardless of which feed it names. */
function findMonitorItem(slot) {
  if (!slot) return null;
  const config = LABEL_LAYERS[slot.layerId];
  return config.items().find((item) => String(item[config.idProp]) === slot.id) ?? null;
}

/** Recomputes the monitored pair's separation and drives everything
 *  downstream of it: the red icon/label recolour (monitorAlertFilter(), read
 *  by the style expressions above), the map line between the two, and the
 *  panel readout. Each slot can be an OGN aircraft or an ARTAS return in any
 *  combination, so this always re-reads both from current state rather than
 *  taking a list - it has no one feed to be handed. Called from the end of
 *  both renderAircraft() and renderArtasFrame(), so it re-runs whenever
 *  either feed's frame updates - harmless to run twice for one visual frame,
 *  and necessary since either call alone only guarantees its own feed is
 *  current for this frame, not the other slot's.
 *
 *  `min` is deliberately not reset here - it only resets when a slot changes
 *  (assignMonitorSlot/clearMonitorSlot) or the reader asks (Reset closest),
 *  so it keeps answering "closest they ever got" across every frame in
 *  between, not just the current one. */
function updateMonitor() {
  const m = state.monitor;
  const wasAlert = m.current?.alert ?? false;

  const a = findMonitorItem(m.a);
  const b = findMonitorItem(m.b);

  if (!a || !b || a.lat == null || a.lon == null || b.lat == null || b.lon == null) {
    m.current = null;
  } else {
    const horizontalNm = haversineNm(a.lat, a.lon, b.lat, b.lon);
    const altFtA = LABEL_LAYERS[m.a.layerId].altFt(a);
    const altFtB = LABEL_LAYERS[m.b.layerId].altFt(b);
    const verticalFt = altFtA == null || altFtB == null ? null : Math.abs(altFtA - altFtB);
    m.current = {
      horizontalNm,
      verticalFt,
      alert: verticalFt != null
        && verticalFt < MONITOR_VERTICAL_THRESHOLD_FT
        && horizontalNm < MONITOR_HORIZONTAL_THRESHOLD_NM,
    };
    if (horizontalNm < m.min.horizontalNm) m.min.horizontalNm = horizontalNm;
    if (verticalFt != null && verticalFt < m.min.verticalFt) m.min.verticalFt = verticalFt;
  }

  updateMonitorLine(m.current?.alert ? a : null, m.current?.alert ? b : null);
  // The style expressions bake monitorAlertIdsFor() in as a literal, so a
  // flip in which targets (or none) are alerting needs a rebuild - cheap,
  // and only actually touches the map on the rare frame where it changes.
  if ((m.current?.alert ?? false) !== wasAlert) refreshSelectionStyle();
  refreshMonitorPanel();
}

/** The line and its midpoint distance label are only ever populated with
 *  both endpoints or neither - see updateMonitor(), which passes both `a`
 *  and `b` only while the pair is actually alerting. */
function updateMonitorLine(a, b) {
  const lineFeatures = [];
  const labelFeatures = [];
  if (a && b) {
    lineFeatures.push({
      type: "Feature",
      geometry: { type: "LineString", coordinates: [[a.lon, a.lat], [b.lon, b.lat]] },
      properties: {},
    });
    labelFeatures.push({
      type: "Feature",
      geometry: { type: "Point", coordinates: [(a.lon + b.lon) / 2, (a.lat + b.lat) / 2] },
      properties: { label: monitorMapLabel(state.monitor.current) },
    });
  }
  map.getSource("monitor-line")?.setData({ type: "FeatureCollection", features: lineFeatures });
  map.getSource("monitor-line-label")?.setData({ type: "FeatureCollection", features: labelFeatures });
}

const monitorMapLabel = (current) =>
  `${current.horizontalNm.toFixed(1)} NM\n${current.verticalFt == null ? NO_VALUE : Math.round(current.verticalFt)} ft`;

/** Arms/disarms picking for one slot. While armed, the next click on an
 *  "aircraft" or "artas" feature, or a search result on either layer (see
 *  the map "click" and "search-results" handlers below), fills that slot
 *  instead of its usual effect, rather than opening a second, parallel
 *  selection UI. */
function armMonitorPicking(slot) {
  state.monitor.picking = state.monitor.picking === slot ? null : slot;
  refreshMonitorPanel();
}

/** A new pair starts a new "closest they ever got" - carrying the old
 *  minimum over would be answering the question for a pairing that no
 *  longer exists. `layerId` is "aircraft" or "artas"; passing null for both
 *  clears the slot (see clearMonitorSlot()). */
function assignMonitorSlot(slot, layerId, id) {
  const m = state.monitor;
  m[slot] = layerId != null && id != null ? { layerId, id: String(id) } : null;
  m.picking = null;
  m.current = null;
  m.min = { horizontalNm: Infinity, verticalFt: Infinity };
  // Clears any highlight left over from the previous pair immediately - not
  // guaranteed by updateMonitor()'s own before/after diff below, since
  // m.current was just reset out from under it.
  refreshSelectionStyle();
  // Whatever was just picked is, by construction, in the current frame's own
  // rendered list already - state.rendered/state.artasRendered, which
  // updateMonitor() reads via findMonitorItem(), need no rebuilding here.
  updateMonitor();
}

function clearMonitorSlot(slot) {
  assignMonitorSlot(slot, null, null);
}

/** Keeps the monitored pair (a/b) but starts a fresh "closest they ever got" -
 *  for a jump to a different time window or feed (mode switch, a new
 *  playback load), not just a moment where one of the two briefly drops off
 *  the feed, which updateMonitor() already handles on its own. */
function resetMonitorTracking() {
  state.monitor.current = null;
  state.monitor.min = { horizontalNm: Infinity, verticalFt: Infinity };
  updateMonitorLine(null, null);
  refreshMonitorPanel();
}

/** Last-seen label for a slot that may or may not be in this frame's
 *  rendered list - a monitored target that has briefly dropped off its feed
 *  still needs a name in the panel, not a blank row. */
function monitorSlotLabel(slot) {
  if (!slot) return null;
  const item = findMonitorItem(slot);
  if (item) return LABEL_LAYERS[slot.layerId].monitorLabel(item);
  return slot.layerId === "artas" ? `ARTAS TN${slot.id}` : slot.id;
}

function refreshMonitorPanel() {
  const m = state.monitor;
  const ready = Boolean(m.a && m.b);
  const alert = m.current?.alert ?? false;

  for (const slot of ["a", "b"]) {
    $(`monitor-value-${slot}`).textContent = monitorSlotLabel(m[slot]) ?? "Not set";
    $(`monitor-pick-${slot}`).classList.toggle("active", m.picking === slot);
    $(`monitor-clear-${slot}`).disabled = !m[slot];
  }
  // A freshly loaded playback range starts at its own first instant, which
  // often has no beacon yet (flights start at all different times within
  // the window) - the ordinary "click one" hint is actively misleading if
  // there is nothing on screen to click yet.
  if (m.picking) {
    const nothingVisible = !(state.rendered ?? []).length && !(state.artasRendered ?? []).length;
    $("monitor-hint").textContent = nothingVisible && state.mode === "playback"
      ? "Nothing visible at this moment - press ▶ or drag the scrubber forward, then click one (or search by name)."
      : "Click an aircraft or ARTAS return on the map, or a search result.";
  }
  $("monitor-hint").hidden = !m.picking;

  $("btn-monitor").classList.toggle("filtered", Boolean(m.a || m.b));
  $("btn-monitor").classList.toggle("alert", alert);
  setBadge("monitor", alert ? "Aircraft too close" : ready ? "2 selected" : m.a || m.b ? "1 selected" : "");

  $("monitor-overlay").hidden = !ready;
  if (!ready) return;

  $("monitor-overlay").classList.toggle("alert", alert);
  if (!m.current) {
    $("monitor-h").textContent = "Not both visible";
    $("monitor-v").textContent = "";
  } else {
    $("monitor-h").textContent = `${m.current.horizontalNm.toFixed(2)} NM`;
    $("monitor-v").textContent =
      m.current.verticalFt == null ? "—" : `${Math.round(m.current.verticalFt)} ft`;
  }
  $("monitor-h-min").textContent =
    m.min.horizontalNm === Infinity ? "—" : `${m.min.horizontalNm.toFixed(2)} NM`;
  $("monitor-v-min").textContent =
    m.min.verticalFt === Infinity ? "—" : `${Math.round(m.min.verticalFt)} ft`;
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

/** Repaints every selection-dependent style property on every label-bearing
 *  layer from current state and theme. One pass over the registry rather than
 *  a per-feed function, so a new layer cannot be added with half its
 *  selection styling missing - which is how OGN and ARTAS drifted apart. */
function refreshSelectionStyle() {
  const theme = THEMES[state.theme];
  for (const layerId of SELECTABLE_LAYERS) {
    const config = LABEL_LAYERS[layerId];
    if (!map.getLayer(layerId)) continue;
    map.setLayoutProperty(layerId, "icon-image", iconImageExpr(layerId, theme));
    map.setLayoutProperty(layerId, "icon-size", iconSizeExpr(layerId, theme));
    map.setPaintProperty(layerId, "text-color", textColorExpr(layerId, theme));
    if (map.getLayer(config.trailDots)) {
      map.setPaintProperty(config.trailDots, "circle-color", trailDotsColorExpr(layerId, theme));
    }
    if (map.getLayer(config.selectBox)) {
      applySelectBoxFilter(layerId);
      map.setLayoutProperty(config.selectBox, "visibility", selectBoxVisibility(theme));
    }
  }
  // Guarded like the layers above: select() runs this, and select(null) is
  // reachable from setMode() before the style has finished loading.
  if (map.getLayer("label-leaders")) {
    map.setPaintProperty("label-leaders", "line-color", textColorExpr("aircraft", theme));
  }
}

/** Selects one feature on one layer, or clears the selection when called with
 *  no arguments. The single entry point for both OGN aircraft and ARTAS
 *  returns: what differs between them (which history to draw, which details
 *  renderer) is looked up from LABEL_LAYERS, never branched on inline.
 *
 *  The details panel can only describe one thing at a time, so selecting
 *  anything implicitly deselects whatever was selected before, on any layer. */
function select(layerId = null, id = null) {
  // Set first: selectionFilter() and everything built from it read
  // state.selected fresh, so the expressions built below already see the new
  // selection rather than the one being replaced.
  state.selected = layerId && id != null ? { layerId, id: String(id) } : null;
  refreshSelectionStyle();

  // Abandon whatever the previous selection was showing before anything is
  // fetched, so the old path never lingers over the new aircraft.
  state.trackRequest++;
  state.track = null;
  drawTrack(null);
  setTrackNote(null);

  if (!state.selected) return $("details").setAttribute("hidden", "");

  if (layerId === "aircraft") {
    // Playback already holds every position it can show, so its path is drawn
    // from memory on the next frame; live has to go and ask for one.
    if (state.mode === "live") loadTrack(state.selected.id);
    else renderPlaybackFrame();

    const source = state.mode === "live"
      ? (state.live?.aircraft ?? []).map(toStateFromLive)
      : currentPlaybackStates();
    const chosen = source.find((a) => a.address === state.selected.id);
    if (chosen) LABEL_LAYERS.aircraft.details(chosen);
    return;
  }

  // renderArtasFrame() (rather than a manual state.artasRendered lookup) is
  // what draws the selected track's flown-so-far path onto the shared "track"
  // source and fills the details panel - without it, a selection made while
  // paused would show no history until the next tick.
  renderArtasFrame();
}

const SEARCH_RESULT_LIMIT = 8;

/** Matches against whatever's currently on screen - the same lists the
 *  renderers last drew - rather than the full history: the point is finding
 *  one aircraft among the dozens visible right now, not searching every
 *  flight ever captured.
 *
 *  Covers every label-bearing layer, so an ARTAS return is as findable as an
 *  OGN aircraft. Each hit carries the layer it came from, which is what lets
 *  one result list drive one select(). */
function searchAircraft(query) {
  const q = query.trim().toLowerCase();
  if (!q) return [];
  const hits = [];
  for (const layerId of SELECTABLE_LAYERS) {
    const config = LABEL_LAYERS[layerId];
    for (const item of config.items()) {
      const matched = config.search.fields(item)
        .some((f) => f && String(f).toLowerCase().includes(q));
      if (!matched) continue;
      hits.push({
        layerId,
        id: String(item[config.idProp]),
        title: config.search.title(item),
        sub: config.search.sub(item),
        lon: item.lon,
        lat: item.lat,
      });
      if (hits.length >= SEARCH_RESULT_LIMIT) return hits;
    }
  }
  return hits;
}

function renderSearchResults(matches, query) {
  const el = $("search-results");
  if (!query.trim()) {
    el.setAttribute("hidden", "");
    el.innerHTML = "";
    return;
  }
  el.innerHTML = matches.length
    ? matches.map((m) => `
        <div class="search-result" data-layer="${escapeHtml(m.layerId)}" data-id="${escapeHtml(m.id)}">
          <span>${escapeHtml(m.title)}</span>
          <span class="addr mono">${escapeHtml(m.sub)}</span>
        </div>`).join("")
    : `<div class="search-result empty">No aircraft found</div>`;
  el.removeAttribute("hidden");
}

/** Selects the hit (as clicking its icon would) and flies the map to it - the
 *  two things "find" is actually for, together in one step. Keeps the current
 *  zoom if the reader is already closer than this; only zooms *in* to bring a
 *  far-off aircraft into view, never out. */
function jumpToTarget(layerId, id) {
  const config = LABEL_LAYERS[layerId];
  const item = config?.items().find((r) => String(r[config.idProp]) === String(id));
  if (!item) return;
  select(layerId, id);
  map.flyTo({ center: [item.lon, item.lat], zoom: Math.max(map.getZoom(), 11), duration: 800 });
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

// The details panel is shared between OGN aircraft and ARTAS returns (see
// select() and LABEL_LAYERS[...].details), which describe different things through the same
// six dt/dd rows - so the row labels have to switch with the content, or a
// squawk code would sit under a label that still says "Heading".
const DETAIL_LABELS_OGN = {
  alt: "Altitude", speed: "Ground speed", track: "Heading", climb: "Climb",
  address: "Address", type: "Type",
};
const DETAIL_LABELS_ARTAS = {
  alt: "Altitude (FL)", speed: "Ground speed", track: "Squawk", climb: "Track type",
  address: "Track no.", type: "Status",
};
function setDetailLabels(labels) {
  for (const [key, text] of Object.entries(labels)) $(`d-${key}-label`).textContent = text;
}

// The side-tab colour/label are how the panel says which kind of thing it's
// describing - ARTAS reuses its own AircraftPositionGreen so the tab reads
// as the same "ARTAS" identity as the return itself; OGN gets its own accent
// since aircraftText varies by theme and isn't meant to double as chrome.
const OGN_TAB_COLOUR = "#F5821F";
const ARTAS_TAB_COLOUR = THEMES.radar.aircraft;

function setDetailsTab(colour, label) {
  $("details").style.setProperty("--details-accent", colour);
  $("details-tab").textContent = label;
}

/** Keeps the panel below the header bar, which wraps onto a second row in a
 *  narrow viewport - a fixed top offset only ever cleared the first row. Read
 *  fresh whenever the panel is (re)shown, and on resize since that's the only
 *  thing that changes #bar's own height. */
function positionDetailsPanel() {
  $("details").style.top = `${$("bar").getBoundingClientRect().bottom + 10}px`;
}
window.addEventListener("resize", positionDetailsPanel);

/** The seventh row - Selected Flight Level - only applies to ARTAS, and only
 *  when the Mode S EHS field is actually populated (always blank in the
 *  G-LGCA export this was built against), so it's hidden rather than shown
 *  empty. Coloured with the theme's own SelectedLevelAmber where one exists,
 *  falling back to the general "selected" accent under a theme that doesn't
 *  name one (the dark theme, which ARTAS can still be viewed under). */
function setSflRow(text, colour) {
  const shown = text != null;
  $("d-sfl-label").hidden = !shown;
  $("d-sfl").hidden = !shown;
  if (!shown) return;
  $("d-sfl").textContent = text;
  $("d-sfl").style.color = colour ?? "";
}

function showDetails(a) {
  setDetailLabels(DETAIL_LABELS_OGN);
  setSflRow(null);
  setDetailsTab(OGN_TAB_COLOUR, "OPEN GLIDER NETWORK");
  $("details").removeAttribute("hidden");
  positionDetailsPanel();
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
}

/** ARTAS's counterpart to showDetails() - same panel, different field set:
 *  no registration/owner concept here, just what the fused track reported. */
function showArtasDetails(a) {
  setDetailLabels(DETAIL_LABELS_ARTAS);
  setDetailsTab(ARTAS_TAB_COLOUR, "ARTAS");
  $("details").removeAttribute("hidden");
  positionDetailsPanel();
  $("d-title").textContent = a.ac_id || a.flight_identifier
    || (a.track_number != null ? `Track ${a.track_number}` : "ARTAS");
  $("d-subtitle").textContent = a.coasting ? "ARTAS system track · coasting" : "ARTAS system track";
  const fl = a.calculated_height ?? a.mode_c;
  $("d-alt").textContent = fl == null ? "—" : fl.toFixed(2);
  const speed = a.calculated_ground_speed_kt ?? a.ground_speed_kt;
  $("d-speed").textContent = speed == null ? "—" : `${Math.round(speed)} kt`;
  $("d-track").textContent = a.mode_a || "—";
  $("d-climb").textContent = a.track_type || "—";
  $("d-address").textContent = a.track_number != null ? String(a.track_number) : "—";
  $("d-type").textContent = a.coasting ? "Coasting" : "Tracking";
  const theme = THEMES[state.theme];
  setSflRow(
    a.selected_flight_level != null ? `FL${a.selected_flight_level.toFixed(2)}` : null,
    theme.selectedLevel ?? theme.selected
  );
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

// Every paint property, per layer type, that governs how strongly that layer
// draws - what updateBasemap()'s "faint" mode actually dims. The background
// layer is handled separately (via background-color, not opacity): it is the
// radar theme's own solid black backdrop, not part of what gets faded.
const OPACITY_PROPS_BY_TYPE = {
  fill: ["fill-opacity"],
  line: ["line-opacity"],
  circle: ["circle-opacity", "circle-stroke-opacity"],
  symbol: ["icon-opacity", "text-opacity"],
  raster: ["raster-opacity"],
  "fill-extrusion": ["fill-extrusion-opacity"],
  heatmap: ["heatmap-opacity"],
};

// Populated once by captureBasemapLayers(), before any layer of ours exists.
// updateBasemap() reads this to hide the whole basemap for "radar" by
// default, to show it faintly if the reader opts in, and to restore it for
// "dark" - "restore" means this captured baseline, not a blanket "visible" /
// full opacity, since hidePlaceLabels() has already hidden some of these
// (and some of CARTO's own layers carry their own zoom-graded opacity) by the
// time it is taken.
let basemapLayers = [];
let basemapBackgroundLayerId = null;
let basemapOriginalBackground = null;

function captureBasemapLayers() {
  for (const layer of map.getStyle().layers) {
    if (layer.type === "background") {
      basemapBackgroundLayerId = layer.id;
      basemapOriginalBackground = map.getPaintProperty(layer.id, "background-color");
      continue;
    }
    const opacityProps = OPACITY_PROPS_BY_TYPE[layer.type] ?? [];
    basemapLayers.push({
      id: layer.id,
      visibility: map.getLayoutProperty(layer.id, "visibility") ?? "visible",
      opacity: Object.fromEntries(opacityProps.map((p) => [p, map.getPaintProperty(layer.id, p)])),
    });
  }
}

/** Basemap display, independent of the rest of a theme switch.
 *
 * Three modes: "full" (dark theme - the basemap exactly as CARTO drew it),
 * "hidden" (radar theme, the default - nothing but our own traffic), and
 * "faint" (radar theme, opted into via the "Show basemap" toggle - present
 * but dimmed to state.basemapOpacity, for readers who want geography for
 * orientation without it competing with the returns). Called from applyTheme()
 * on a theme switch and directly from the toggle/slider's own handlers, so
 * adjusting the opacity live does not need a full re-theme.
 */
function updateBasemap() {
  const theme = THEMES[state.theme];
  const mode = state.theme === "dark" ? "full" : (state.basemapVisible ? "faint" : "hidden");

  if (basemapBackgroundLayerId) {
    map.setPaintProperty(basemapBackgroundLayerId, "background-color",
      mode === "full" ? basemapOriginalBackground : theme.backgroundColor);
  }
  for (const layer of basemapLayers) {
    map.setLayoutProperty(layer.id, "visibility", mode === "hidden" ? "none" : layer.visibility);
    for (const [prop, original] of Object.entries(layer.opacity)) {
      map.setPaintProperty(layer.id, prop, mode === "faint" ? state.basemapOpacity : original);
    }
  }
}

/** Keeps the "Show basemap" checkbox and opacity slider in sync with state -
 *  the whole control only makes sense under the radar theme, since dark
 *  always shows the basemap at full strength already. */
function updateBasemapControls() {
  $("basemap-controls").hidden = state.theme !== "radar";
  $("basemap-toggle").checked = state.basemapVisible;
  $("basemap-opacity").value = String(Math.round(state.basemapOpacity * 100));
  $("basemap-opacity").disabled = !state.basemapVisible;
}

/** The one place a theme switch actually happens.
 *
 * Never touches sources, filters, or state.selected - only paint/layout
 * properties on layers that already exist, plus which icon bitmaps are
 * registered under which names. That keeps a switch cheap (a repaint, not a
 * re-render) and safe to call mid-poll or mid-scrub without disturbing
 * whatever data is currently loaded.
 */
function applyTheme(id) {
  const theme = THEMES[id];
  state.theme = id;
  try { localStorage.setItem(THEME_KEY, id); } catch { /* private mode, quota, etc. */ }

  updateBasemap();

  map.setPaintProperty("trails", "line-color", theme.trail);
  map.setPaintProperty("track-casing", "line-color", theme.bg);
  map.setPaintProperty("track", "line-color", theme.selected);
  // Not theme.selected: the monitor line is always the fixed alert red, so
  // only its halo (which has to blend with the map, not the alert) follows
  // the theme.
  map.setLayoutProperty("monitor-line-label", "text-font", theme.fontStack);
  map.setPaintProperty("monitor-line-label", "text-halo-color", theme.bg);

  map.setLayoutProperty("receivers", "icon-size", receiverIconSizeExpr(theme));

  // Everything selection-dependent - icon image and size, text colour, trail
  // dot colour, and whether the select box is drawn at all - comes from this
  // one pass over LABEL_LAYERS, so a theme switch can never leave one feed
  // styled and the other not.
  refreshSelectionStyle();

  for (const layerId of SELECTABLE_LAYERS) {
    map.setLayoutProperty(layerId, "text-font", theme.fontStack);
    map.setPaintProperty(layerId, "text-halo-color", theme.bg);
    // The select box's own text is invisible (text-opacity: 0) but its font
    // still has to match, or icon-text-fit sizes the box against different
    // metrics than the visible label actually renders at.
    map.setLayoutProperty(LABEL_LAYERS[layerId].selectBox, "text-font", theme.fontStack);
  }

  if (map.getLayer("airspace-fill")) {
    map.setPaintProperty("airspace-fill", "fill-color", airspaceColour(theme));
    map.setPaintProperty("airspace-fill", "fill-opacity",
      theme.airspaceFillEnabled ? airspaceFillOpacityExpr() : 0);
    map.setPaintProperty("airspace-line", "line-color", airspaceColour(theme));
    map.setLayoutProperty("airspace-label", "text-font", theme.fontStack);
    map.setPaintProperty("airspace-label", "text-color", airspaceColour(theme));
    map.setPaintProperty("airspace-label", "text-halo-color", theme.bg);
  }

  if (map.getLayer("aerodromes")) {
    map.setPaintProperty("aerodromes", "circle-color", theme.bg);
    map.setPaintProperty("aerodromes", "circle-stroke-color", theme.aerodrome);
    map.setLayoutProperty("aerodrome-label", "text-font", theme.fontStack);
    map.setPaintProperty("aerodrome-label", "text-color", theme.aerodrome);
    map.setPaintProperty("aerodrome-label", "text-halo-color", theme.bg);
  }

  registerAircraftIcons(theme);
  registerReceiverIcons(theme);
  registerArtasIcons(theme);

  // Covers the initial convergence call, which is not a click on either
  // radio - without this the switcher would show "Dark" selected even after
  // a reload restored a persisted "radar".
  for (const radio of document.querySelectorAll('input[name="theme"]')) {
    radio.checked = radio.value === id;
  }
  updateBasemapControls();
}

function buildFilterPanels() {
  const types = Object.entries(AIRCRAFT_TYPES).map(([code, name]) => [Number(code), name]);
  fillPanel($("options-type"), types, state.hiddenTypes, "type");
  fillPanel($("options-source"), SOURCES.map((s) => [s, s]), state.hiddenSources, "source");
  fillPanel(
    $("options-airspace"),
    [
      ...Object.keys(AIRSPACE_KINDS).map((code) => [code, code]),
      [AERODROME_PANEL_VALUE, "Aerodromes"],
    ],
    state.hiddenAirspace,
    "airspace"
  );
  fillPanel($("options-radar"), Object.entries(TRACK_TYPES), state.hiddenTrackTypes, "radar");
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
const FILTERED_LAYERS = [
  "aircraft", "trails", "trail-dots", "track", "track-casing", "label-leaders",
  "artas", "artas-trail-dots",
  // The select boxes filter too, or hiding a source would leave the outline
  // of its selected label floating with nothing inside it.
  "aircraft-select-box", "artas-select-box",
];

/** The current Aircraft-type / Source / Radar filter as a layer expression, or
 *  null for "nothing hidden". Shared by applyFilters() and
 *  applySelectBoxFilter() so a selection repaint can rebuild the box's filter
 *  without losing it. The track_type clause only ever matches ARTAS features -
 *  OGN features carry no track_type property, so ["get", "track_type"] reads
 *  null on them and the clause harmlessly passes every one. */
function sourceFilterExpression() {
  const clauses = ["all"];
  if (state.hiddenTypes.size) {
    clauses.push(["!", ["in", ["get", "type"], ["literal", [...state.hiddenTypes]]]]);
  }
  if (state.hiddenSources.size) {
    clauses.push(["!", ["in", ["get", "source"], ["literal", [...state.hiddenSources]]]]);
  }
  if (state.hiddenTrackTypes.size) {
    clauses.push(["!", ["in", ["get", "track_type"], ["literal", [...state.hiddenTrackTypes]]]]);
  }
  return clauses.length > 1 ? clauses : null;
}

/** The select box is a special case among FILTERED_LAYERS: its own filter is
 *  what picks out the single selected feature, so the source/type filter has
 *  to be ANDed onto it rather than replacing it - setting the source filter
 *  alone would outline every feature on the layer. */
function applySelectBoxFilter(layerId) {
  const boxLayer = LABEL_LAYERS[layerId].selectBox;
  if (!map.getLayer(boxLayer)) return;
  const selection = selectionFilter(layerId);
  const source = sourceFilterExpression();
  map.setFilter(boxLayer, source ? ["all", selection, source] : selection);
}

function applyFilters() {
  const expression = sourceFilterExpression();
  for (const layer of FILTERED_LAYERS) {
    if (map.getLayer(layer)) map.setFilter(layer, expression);
  }
  for (const layerId of SELECTABLE_LAYERS) applySelectBoxFilter(layerId);

  // Airspace filters on its own property and its own layers: it shares nothing
  // with the aircraft expression above, and a hidden aircraft type must not
  // take a CTR off the map with it. AERODROME is excluded here - it is not a
  // value the airspace source's "kind" property ever holds, it is handled
  // below instead.
  const hiddenKinds = [...state.hiddenAirspace].filter((k) => k !== AERODROME_PANEL_VALUE);
  const airspace = hiddenKinds.length
    ? ["!", ["in", ["get", "kind"], ["literal", hiddenKinds]]]
    : null;
  for (const layer of ["airspace-fill", "airspace-line", "airspace-label"]) {
    if (map.getLayer(layer)) map.setFilter(layer, airspace);
  }

  // Aerodromes share the panel but are an on/off layer toggle rather than a
  // per-feature filter: a reference point is either wanted or not, there is no
  // slice of it worth keeping.
  const aerodromesVisible = !state.hiddenAirspace.has(AERODROME_PANEL_VALUE);
  for (const layer of ["aerodromes", "aerodrome-label"]) {
    if (map.getLayer(layer)) {
      map.setLayoutProperty(layer, "visibility", aerodromesVisible ? "visible" : "none");
    }
  }

  applyLevelFilter();
  updateFilterBadges();
  updateFilterCounts();
}

/** Filter state is shown as a dot on the button's corner (see .filtered in
 *  style.css) with the detail in a tooltip. Putting the text inside the button
 *  made it wider whenever something was selected, which pushed the bar onto a
 *  second row; the bar's height must not depend on what is selected. */
function setBadge(kind, text) {
  $(`badge-${kind}`).textContent = text;
  $(`btn-${kind}`).title = text;
}

function updateFilterBadges() {
  for (const [kind, hidden] of [["type", state.hiddenTypes], ["source", state.hiddenSources],
                                ["airspace", state.hiddenAirspace], ["radar", state.hiddenTrackTypes]]) {
    const button = $(`btn-${kind}`);
    button.classList.toggle("filtered", hidden.size > 0);
    setBadge(kind, hidden.size ? `${hidden.size} hidden` : "");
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
  // ARTAS is rendered on its own path (renderArtasFrame(), not renderAircraft()),
  // so its count has to be folded in here rather than falling out of the loop
  // above like every other source does.
  if (state.artasRendered?.length) bySource.set("ARTAS", state.artasRendered.length);
  const byTrackType = new Map();
  for (const a of state.artasRendered ?? []) {
    byTrackType.set(a.track_type, (byTrackType.get(a.track_type) ?? 0) + 1);
  }
  paintCounts($("options-type"), byType, (v) => Number(v));
  paintCounts($("options-source"), bySource, (v) => v);
  // Airspace counts are fixed by the AIP rather than by what is flying, so they
  // come from the loaded file instead of the rendered aircraft.
  paintCounts($("options-airspace"), state.airspaceCounts, (v) => v);
  paintCounts($("options-radar"), byTrackType, (v) => v);
}

function paintCounts(container, counts, cast) {
  for (const label of container.querySelectorAll("label")) {
    const n = counts.get(cast(label.dataset.value)) ?? 0;
    label.querySelector(".n").textContent = n || "";
    label.classList.toggle("empty", n === 0);
  }
}

// How faint a filtered-out-by-level aircraft goes - dimmed, not hidden, so its
// presence still registers without competing for attention. Unlike the
// hide-filters above (type/source/radar), the level filter never removes a
// feature: it grades opacity via a paint property instead of a layout filter.
const LEVEL_DIM_OPACITY = 0.15;

/** UK convention: at or below the 6,000ft transition altitude, read in feet;
 *  above it, read as a flight level. Standard pressure throughout - real QNH
 *  isn't available here, so this is nominal rather than a live transition
 *  altitude. */
function formatLevelFt(ft) {
  if (ft == null) return null;
  return ft <= 6000 ? `${Math.round(ft).toLocaleString()} ft` : `FL${Math.round(ft / 100)}`;
}

function levelBadgeText() {
  const { min, max, invert } = state.level;
  if (min == null && max == null) return "";
  const lo = formatLevelFt(min), hi = formatLevelFt(max);
  const band = lo && hi ? `${lo}–${hi}` : lo ? `≥${lo}` : `≤${hi}`;
  return invert ? `outside ${band}` : band;
}

/** Opacity expression for the vertical-level filter, shared by the aircraft
 *  and artas layers - both carry altitude in feet as `altFt` (see
 *  renderAircraft()/renderArtasFrame()) precisely so one band can be evaluated
 *  the same way against either. A missing altitude is never dimmed: unknown is
 *  not the same as "outside the band", and treating it that way would make
 *  aircraft vanish for a reason the reader can't see on the map. */
function levelOpacityExpr(prop) {
  const { min, max, invert } = state.level;
  if (min == null && max == null) return 1;
  const clauses = ["all"];
  if (min != null) clauses.push([">=", ["get", prop], min]);
  if (max != null) clauses.push(["<=", ["get", prop], max]);
  const withinBand = invert ? ["!", clauses] : clauses;
  return ["case",
    ["==", ["get", prop], null], 1,
    withinBand, 1,
    LEVEL_DIM_OPACITY,
  ];
}

/** Applies the current level band as icon/text opacity on the aircraft and
 *  artas layers, and refreshes the toolbar button. text-opacity on "aircraft"
 *  also carries the pre-existing hasIdentity dimming (see its layer
 *  definition) - recomputed here rather than left in the layer's initial
 *  paint, so the two dimming rules combine instead of one silently
 *  overwriting the other. */
function applyLevelFilter() {
  const opacity = levelOpacityExpr("altFt");
  if (map.getLayer("aircraft")) {
    map.setPaintProperty("aircraft", "icon-opacity", opacity);
    map.setPaintProperty("aircraft", "text-opacity",
      ["*", ["case", ["get", "hasIdentity"], 1, 0.45], opacity]);
  }
  if (map.getLayer("artas")) {
    map.setPaintProperty("artas", "icon-opacity", opacity);
    map.setPaintProperty("artas", "text-opacity", opacity);
  }
  const active = state.level.min != null || state.level.max != null;
  $("btn-level").classList.toggle("filtered", active);
  setBadge("level", levelBadgeText());
}

function togglePanel(kind) {
  const target = $(`panel-${kind}`);
  for (const panel of document.querySelectorAll(".filter-panel")) {
    if (panel === target) panel.toggleAttribute("hidden");
    else panel.setAttribute("hidden", "");
  }
}

/* ---------------------------------------------------------------- chrome -- */

function setStatus(text, cls = "") { const el = $("status"); el.textContent = text; el.title = text; el.className = cls; }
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
  resetMonitorTracking();

  if (mode === "live") {
    state.playing = false;
    updatePlayButton();
    map.getSource("trails")?.setData({ type: "FeatureCollection", features: [] });
    // ARTAS is historical-only - never populated outside a playback load.
    state.artas = null;
    state.artasRendered = null;
    map.getSource("artas")?.setData({ type: "FeatureCollection", features: [] });
    map.getSource("artas-trail-dots")?.setData({ type: "FeatureCollection", features: [] });
    startLive();
  } else {
    stopLive();
    setPresetRange(1);
    loadPlayback();
  }
}

function updatePlayButton() { $("play").textContent = state.playing ? "❚❚" : "▶"; }

/** The pickers are UTC, matching the API and the stored data - local time
 *  would silently shift every query by the offset, and again at the DST
 *  change. Anchored to the current "To" value rather than always "now": that
 *  lets a preset size a window ending at a time the user already picked
 *  (e.g. pick a date, then "4h" for the four hours before it), instead of
 *  discarding a manual selection every time. Falls back to the newest known
 *  data, then the wall clock, if "To" is empty; clamped to the available
 *  range either way so a preset can never ask for time nothing was recorded
 *  for. */
function setPresetRange(hours) {
  const iso = (ms) => new Date(ms).toISOString().slice(0, 16);
  const bounds = state.availability;
  const currentTo = $("to").value ? Date.parse($("to").value + "Z") : null;
  let toMs = currentTo ?? bounds?.latestMs ?? Date.now();
  if (bounds) toMs = Math.min(Math.max(toMs, bounds.earliestMs), bounds.latestMs);
  let fromMs = toMs - hours * 3600 * 1000;
  if (bounds) fromMs = Math.max(fromMs, bounds.earliestMs);
  setPickerValue("to", iso(toMs));
  setPickerValue("from", iso(fromMs));
}

/* ----------------------------------------------------------- date picker -- */

const MINUTE_STEPS = [0, 15, 30, 45];
const DOW = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];
const MONTHS = ["January", "February", "March", "April", "May", "June", "July",
                "August", "September", "October", "November", "December"];

const utcDayKey = (d) => d.toISOString().slice(0, 10);
const pad2 = (n) => String(n).padStart(2, "0");

/** A calendar + time popover backing one hidden "YYYY-MM-DDTHH:mm" input.
 *
 * Replaces <input type="datetime-local">, which could do neither of the two
 * things actually needed here: grey out dates inside its own min/max that
 * capture never recorded, and offer a way to pick a time other than typing
 * it. Everything is UTC, matching the API and the stored data - a local-time
 * picker would silently shift every query by the offset, and again at the DST
 * change.
 *
 * The value is written back to the hidden input untouched in format, so
 * loadPlayback()/setPresetRange() and every other reader are unaffected.
 */
function createDatePicker(id, otherId) {
  const input = $(id), button = $(`btn-${id}`), panel = $(`panel-${id}`);
  // "from" must never land after "to", and "to" never before "from" - which
  // end of that pair this instance is has to know its own direction: "to" is
  // the upper picker, so it is the one bounded from below by the other.
  const isUpperBound = id === "to";
  // The month currently on screen, which is not the same as the selected day:
  // paging back to look at an earlier month must not change the value.
  let viewMs = Date.now();

  const parts = () => {
    const ms = input.value ? Date.parse(`${input.value}Z`) : NaN;
    return Number.isNaN(ms) ? null : new Date(ms);
  };

  const otherParts = () => {
    const otherInput = $(otherId);
    const ms = otherInput.value ? Date.parse(`${otherInput.value}Z`) : NaN;
    return Number.isNaN(ms) ? null : new Date(ms);
  };

  const dayAvailable = (d) => {
    const a = state.availability;
    // Unconstrained until /availability has been read, rather than greying
    // out everything - a failed or slow fetch must not lock the picker.
    if (a?.days?.size && !a.days.has(utcDayKey(d))) return false;
    const other = otherParts();
    if (!other) return true;
    // utcDayKey is an ISO "YYYY-MM-DD" string, so lexicographic and
    // chronological order agree.
    return isUpperBound ? utcDayKey(d) >= utcDayKey(other) : utcDayKey(d) <= utcDayKey(other);
  };

  function render() {
    const selected = parts();
    const other = otherParts();
    const view = new Date(viewMs);
    const year = view.getUTCFullYear(), month = view.getUTCMonth();
    const first = new Date(Date.UTC(year, month, 1));
    const daysInMonth = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
    // getUTCDay() is Sunday-based; the grid starts on Monday.
    const lead = (first.getUTCDay() + 6) % 7;

    const cells = [];
    for (let i = 0; i < lead; i++) cells.push('<button class="datepicker-day blank" disabled></button>');
    for (let day = 1; day <= daysInMonth; day++) {
      const d = new Date(Date.UTC(year, month, day));
      const key = utcDayKey(d);
      const isSelected = selected && utcDayKey(selected) === key;
      cells.push(
        `<button class="datepicker-day${isSelected ? " selected" : ""}" data-day="${key}"` +
        `${dayAvailable(d) ? "" : " disabled"}>${day}</button>`
      );
    }

    const hour = selected ? selected.getUTCHours() : 0;
    const minute = selected ? selected.getUTCMinutes() : 0;
    // Only bites when the selected day is the same as the other picker's -
    // any other day is already wholly before or after it, which the grid
    // above has greyed out at the day level.
    const sameDayBound = selected && other && utcDayKey(selected) === utcDayKey(other) ? other : null;
    const boundHour = sameDayBound?.getUTCHours() ?? null;
    const boundMinute = sameDayBound?.getUTCMinutes() ?? null;
    const hourDisabled = (h) => boundHour != null && (isUpperBound ? h < boundHour : h > boundHour);
    // Strict, matching loadPlayback()'s own "from must be before to" check -
    // an equal instant is exactly as invalid as a reversed one.
    const minuteDisabled = (m) =>
      boundHour != null && hour === boundHour && (isUpperBound ? m <= boundMinute : m >= boundMinute);

    const hourOpts = Array.from({ length: 24 }, (_, h) =>
      `<option value="${h}"${h === hour ? " selected" : ""}${hourDisabled(h) ? " disabled" : ""}>${pad2(h)}</option>`).join("");
    // Snaps to the nearest step below, so a value carried in from a preset
    // (which can land on any minute) still shows something truthful.
    const minuteSel = MINUTE_STEPS.reduce((best, m) => (m <= minute ? m : best), 0);
    const minuteOpts = MINUTE_STEPS.map((m) =>
      `<option value="${m}"${m === minuteSel ? " selected" : ""}${minuteDisabled(m) ? " disabled" : ""}>${pad2(m)}</option>`).join("");

    panel.innerHTML = `
      <div class="datepicker-head">
        <button type="button" data-page="-1">‹</button>
        <span class="datepicker-month">${MONTHS[month]} ${year}</span>
        <button type="button" data-page="1">›</button>
      </div>
      <div class="datepicker-grid">
        ${DOW.map((d) => `<span class="datepicker-dow">${d}</span>`).join("")}
        ${cells.join("")}
      </div>
      <div class="datepicker-time">
        <span>Time</span>
        <select data-time="hour">${hourOpts}</select>
        <span>:</span>
        <select data-time="minute">${minuteOpts}</select>
        <span class="spacer">UTC</span>
      </div>`;
  }

  function commit(dayKey, hour, minute) {
    input.value = `${dayKey}T${pad2(hour)}:${pad2(minute)}`;
    refreshButton();
    // The counterpart's own greyed-out days/times depend on this value, so
    // its open panel (if any) has to be redrawn now rather than the next
    // time it happens to be opened.
    datePickerById[otherId]?.refreshAvailability();
  }

  function refreshButton() {
    button.textContent = input.value ? input.value.replace("T", " ") + "Z" : "—";
  }

  panel.addEventListener("click", (e) => {
    const page = e.target.closest("[data-page]");
    if (page) {
      const view = new Date(viewMs);
      viewMs = Date.UTC(view.getUTCFullYear(), view.getUTCMonth() + Number(page.dataset.page), 1);
      return render();
    }
    const dayButton = e.target.closest("[data-day]");
    if (dayButton && !dayButton.disabled) {
      const hour = Number(panel.querySelector('[data-time="hour"]').value);
      const minute = Number(panel.querySelector('[data-time="minute"]').value);
      commit(dayButton.dataset.day, hour, minute);
      render();
    }
  });

  panel.addEventListener("change", (e) => {
    if (!e.target.matches("[data-time]")) return;
    const selected = parts();
    if (!selected) return;
    const hour = Number(panel.querySelector('[data-time="hour"]').value);
    const minute = Number(panel.querySelector('[data-time="minute"]').value);
    commit(utcDayKey(selected), hour, minute);
    // Changing the hour can change which minutes are now out of bounds (and
    // vice versa isn't possible, but this is cheap either way).
    render();
  });

  button.onclick = (e) => {
    e.stopPropagation();
    const selected = parts();
    if (selected) viewMs = selected.getTime();
    render();
    togglePanel(id);
  };

  return {
    // Called when the value is set from outside (presets, mode switch) and
    // when /availability finally lands - the grid has to be rebuilt then, or
    // it would keep showing days as available that are now known not to be.
    refresh: refreshButton,
    refreshAvailability: () => { refreshButton(); if (!panel.hidden) render(); },
  };
}

/** Writes a "YYYY-MM-DDTHH:mm" value into a picker, keeping its button label
 *  in step. Everything that used to assign to $("from").value directly goes
 *  through here instead. */
function setPickerValue(id, value) {
  $(id).value = value;
  datePickerById[id]?.refresh();
  // A preset or mode switch can move either end without going through
  // commit(), which is otherwise what keeps the counterpart's bounds in step.
  datePickerById[id === "from" ? "to" : "from"]?.refreshAvailability();
}

const datePickerById = { from: createDatePicker("from", "to"), to: createDatePicker("to", "from") };
const datePickers = Object.values(datePickerById);

// Deliberately not inside map.on("load"): which days hold data is a property
// of the capture, not of the map, and gating it on the basemap meant a failed
// or slow style load left the picker silently offering every date as though
// everything had been recorded. Refreshed periodically since "latest" keeps
// moving as ingestion continues.
loadAvailability();
setInterval(() => { if (!document.hidden) loadAvailability(); }, 60000);

// What each filter panel hides, and everything it could hide. Keyed by the
// data-all/data-none value on its buttons, so adding a panel is one entry here
// rather than another branch in three places.
const FILTER_SETS = {
  type: [state.hiddenTypes, () => Object.keys(AIRCRAFT_TYPES).map(Number)],
  source: [state.hiddenSources, () => SOURCES],
  airspace: [state.hiddenAirspace, () => [...Object.keys(AIRSPACE_KINDS), AERODROME_PANEL_VALUE]],
  radar: [state.hiddenTrackTypes, () => Object.keys(TRACK_TYPES)],
};

for (const kind of Object.keys(FILTER_SETS)) {
  $(`btn-${kind}`).onclick = (e) => { e.stopPropagation(); togglePanel(kind); };
}
for (const panel of document.querySelectorAll(".filter-panel")) {
  panel.onclick = (e) => e.stopPropagation();
}
document.addEventListener("click", () => {
  for (const panel of document.querySelectorAll(".filter-panel")) panel.setAttribute("hidden", "");
});
for (const button of document.querySelectorAll("[data-all], [data-none]")) {
  button.onclick = () => {
    const kind = button.dataset.all ?? button.dataset.none;
    const [hidden, values] = FILTER_SETS[kind];
    hidden.clear();
    if (button.dataset.none) for (const value of values()) hidden.add(value);
    buildFilterPanels();
    applyFilters();
  };
}

// Level is a band, not a hidden-value set, so like View it sits outside
// FILTER_SETS: there is no "All"/"None" to wire, just a button to open the
// panel and inputs that act immediately. Left open on change for the same
// reason as the basemap opacity slider - a reader adjusting the band wants to
// see the map update, not have the panel close on them.
const parseLevelInput = (v) => (v === "" ? null : Number(v));
$("btn-level").onclick = (e) => { e.stopPropagation(); togglePanel("level"); };
$("level-min").oninput = (e) => { state.level.min = parseLevelInput(e.target.value); applyLevelFilter(); };
$("level-max").oninput = (e) => { state.level.max = parseLevelInput(e.target.value); applyLevelFilter(); };
$("level-invert").onchange = (e) => { state.level.invert = e.target.checked; applyLevelFilter(); };
$("level-clear").onclick = () => {
  state.level = { min: null, max: null, invert: false };
  $("level-min").value = "";
  $("level-max").value = "";
  $("level-invert").checked = false;
  applyLevelFilter();
};

// The map-style radios are a single-select choice rather than a filter, so
// they sit outside FILTER_SETS - there is no "All"/"None" to wire, just a
// button to open the panel and a pair of radios to act on immediately. The
// View panel also holds the display toggles and the label-reset button
// below, so - unlike a plain single-purpose picker - nothing in here closes
// it on change; only clicking outside does (same reasoning as the basemap
// opacity slider: a reader adjusting one control still wants to see the rest).
$("btn-view").onclick = (e) => { e.stopPropagation(); togglePanel("view"); };
for (const radio of document.querySelectorAll('input[name="theme"]')) {
  radio.onchange = () => applyTheme(radio.value);
}

// Left open on change, unlike the theme radios above - a reader adjusting the
// slider wants to see the effect immediately, which closing the panel would
// hide.
$("basemap-toggle").onchange = (e) => {
  state.basemapVisible = e.target.checked;
  try { localStorage.setItem(BASEMAP_VISIBLE_KEY, String(state.basemapVisible)); } catch { /* private mode, quota, etc. */ }
  updateBasemap();
  updateBasemapControls();
};
$("basemap-opacity").oninput = (e) => {
  state.basemapOpacity = Number(e.target.value) / 100;
  try { localStorage.setItem(BASEMAP_OPACITY_KEY, String(state.basemapOpacity)); } catch { /* private mode, quota, etc. */ }
  updateBasemap();
};

$("search").oninput = (e) => renderSearchResults(searchAircraft(e.target.value), e.target.value);
$("search-results").onclick = (e) => {
  const row = e.target.closest(".search-result[data-layer]");
  if (!row) return;
  // A search result is as valid a pick as a map click - the map is often too
  // crowded to find a specific target in, which is exactly what search is
  // for. Either layer is a valid monitor slot (see monitorAlertFilter()).
  if (state.monitor.picking) {
    assignMonitorSlot(state.monitor.picking, row.dataset.layer, row.dataset.id);
  } else {
    jumpToTarget(row.dataset.layer, row.dataset.id);
  }
  $("search").value = "";
  $("search-results").setAttribute("hidden", "");
};
$("search").onkeydown = (e) => {
  if (e.key === "Escape") {
    $("search").value = "";
    $("search-results").setAttribute("hidden", "");
    $("search").blur();
  } else if (e.key === "Enter") {
    const [first] = searchAircraft($("search").value);
    if (!first) return;
    jumpToTarget(first.layerId, first.id);
    $("search").value = "";
    $("search-results").setAttribute("hidden", "");
  }
};

$("mode-live").onclick = () => setMode("live");
$("mode-playback").onclick = () => setMode("playback");
$("load").onclick = loadPlayback;
$("details-close").onclick = () => select();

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
  renderArtasFrame();
};

$("reset-labels").onclick = resetLabelOffsets;

$("btn-monitor").onclick = (e) => { e.stopPropagation(); togglePanel("monitor"); };
for (const slot of ["a", "b"]) {
  $(`monitor-pick-${slot}`).onclick = (e) => { e.stopPropagation(); armMonitorPicking(slot); };
  $(`monitor-clear-${slot}`).onclick = (e) => { e.stopPropagation(); clearMonitorSlot(slot); };
}
$("monitor-reset").onclick = (e) => {
  e.stopPropagation();
  state.monitor.min = { horizontalNm: Infinity, verticalFt: Infinity };
  refreshMonitorPanel();
};
refreshMonitorPanel();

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
  if (e.key === "Escape" && state.monitor.picking) { state.monitor.picking = null; refreshMonitorPanel(); }
});

// The initial "from"/"to" default is set by loadAvailability() instead, once
// the real latest-available time is known - see initialRangeSet.
