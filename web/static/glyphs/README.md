# Vendored glyph PBF

`JetBrains Mono Regular/0-255.pbf` is a MapLibre glyph range: 256 SDF glyph
bitmaps (Basic Latin + Latin-1 Supplement), used by the map's "radar" theme
for its on-map text (aircraft tags, airspace and aerodrome names). Nothing
else in the app needs a second range - `app.js`'s `labelFor()` and the
`name`/`icao` fields in `airspace.geojson`/`aerodromes.geojson` never produce
anything outside this block, confirmed by scanning both files.

Every other font the app uses (Open Sans, Noto Sans, and whatever the CARTO
basemap draws under the dark theme) is proxied through from CARTO's own glyph
host rather than vendored here - see the `/glyphs/` location in
`web/nginx.conf`.

## Source

- Font: [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono), release
  `v2.304`, `fonts/ttf/JetBrainsMono-Regular.ttf`.
- Licence: SIL Open Font License 1.1 - full text in `OFL.txt` alongside this
  file, copied from that release.

## Regenerating

Converted with the same WASM glyph generator that powers MapLibre's own
[Font Maker](https://maplibre.org/font-maker/) (`sdfglyph.js`/`sdfglyph.wasm`,
served from that URL), run directly under Node rather than through the
browser UI - no native build tooling, no browser automation. `fontnik` (the
traditional Node binding for this) was tried first and rejected: its
prebuilt-binary CDN returned 403, and building it from source failed on
arm64.

```js
// generate.js - run as `node generate.js` from a directory containing
// JetBrainsMono-Regular.ttf, sdfglyph.js and sdfglyph.wasm (fetch the latter
// two fresh from https://maplibre.org/font-maker/ - they are not vendored
// here, only their output is).
//
// vm.runInThisContext rather than require(): sdfglyph.js's top-level
// `var Module` is written for a classic global <script> context, where it
// merges with a `Module` the host page set beforehand. Under require(),
// Node's CommonJS wrapper gives that same `var Module` its own hoisted local
// binding that shadows global.Module for the whole file, so an override set
// on global.Module before requiring it never takes effect (confirmed
// empirically - Module ends up a fresh {} instead).
"use strict";
const fs = require("fs");
const vm = require("vm");

global.__dirname = __dirname;
global.require = require;
global.module = { exports: {} };
global.Module = {
  wasmBinary: new Uint8Array(fs.readFileSync(__dirname + "/sdfglyph.wasm")),
  onRuntimeInitialized() {
    const M = global.Module;
    const fontBytes = fs.readFileSync("JetBrainsMono-Regular.ttf");

    const fontstack = M._create_fontstack(0);
    const dataPtr = M._malloc(fontBytes.length);
    M.HEAPU8.set(fontBytes, dataPtr);
    M._fontstack_add_face(fontstack, dataPtr, fontBytes.length);

    // Only the 0-255 range - see "Source" above for why that is enough here.
    const glyphBufPtr = M._generate_glyph_buffer(fontstack, 0);
    const glyphDataPtr = M._glyph_buffer_data(glyphBufPtr);
    const glyphSize = M._glyph_buffer_size(glyphBufPtr);
    const pbf = Buffer.from(M.HEAPU8.buffer, glyphDataPtr, glyphSize).slice();

    fs.mkdirSync("out", { recursive: true });
    fs.writeFileSync("out/0-255.pbf", pbf);
    console.log("wrote", pbf.length, "bytes to out/0-255.pbf");

    M._free_glyph_buffer(glyphBufPtr);
    M._free(dataPtr);
    M._free_fontstack(fontstack);
  },
};

vm.runInThisContext(fs.readFileSync(__dirname + "/sdfglyph.js", "utf8"), { filename: "sdfglyph.js" });
```

To use a different font or weight, swap `JetBrainsMono-Regular.ttf` for
another TTF/OTF, update the output directory name to match the `text-font`
name used in `app.js`'s `THEMES`, and re-run.
