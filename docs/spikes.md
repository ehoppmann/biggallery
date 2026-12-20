# Phase 0 spikes

Machine: Apple M5 (4 performance + 6 efficiency cores), 32 GB, macOS, Python 3.12, pyvips 3.2 with
pyvips-binary 8.18.8, Pillow 13.0, Chrome 161 / Firefox 162 via Playwright. Scripts live in `tools/spikes/`
and run as modules after `make fixture` (they read `.fixtures/`).

## 1. Format support (`python -m tools.spikes.formats`)

JPEG, PNG, GIF, WebP and AVIF (via heifload/heifsave) all load, save and `thumbnail_buffer` correctly.
No system libvips is needed.

## 2. Thumbnail generation throughput (`python -m tools.spikes.thumb_bench`)

A job = thumbnail to tier T, then every smaller tier; WebP q80 for tiers >= 64, raw RGBA for all.
10 worker processes, `nice 5`, `VIPS_CONCURRENCY=1`. Fixture B (`.fixtures/cam`) is four ~9.5 MB 24 MP
camera-style JPEGs cloned to 2,000 files (first 300 used).

| Input | Tier | pyvips img/s | Pillow (draft) img/s |
|---|---|---|---|
| fixture B, 24 MP JPEG | 64 | 56.1 | - |
| fixture B | 256 | 62.0 (`--profile always`: 56.3) | 64.8 |
| fixture B | 512 | 47.0 | - |
| user art mix (166 PNG/JPEG/WebP, ~1 MP) | 256 | 85.1 | - |

Single process, warm file cache, per image (earlier run on a 7.7 MB 24 MP JPEG and the art folders):

| Input | pyvips (no ICC transform) | Pillow |
|---|---|---|
| 24 MP JPEG | 66.6 ms | 92.7 ms (with exif_transpose) |
| PNG (~1 MP) | 11.5 ms | 18.6 ms |
| WebP | 13.5 ms | 20.7 ms |
| JPEG (~1 MP) | 21.7 ms | 20.3 ms |

WebP encode of a 512 px tile: 8.5 ms (JPEG 0.5 ms).

**Decisions**
- pyvips for generation: on par with Pillow in the pool, faster single-threaded, streams large images, and
  does auto-rotation and colour management. Apply the sRGB ICC transform only when the thumbnail carries an
  embedded profile, after shrinking (`icc_transform` on the small image), not via `export_profile` at load
  (~10% throughput).
- `Image.thumbnail()` opens the source for sequential access: call `.copy_memory()` before deriving the
  smaller tiers, or libvips fails with "out of order read".

**Cold first screen of camera JPEGs.** A full-screen 5K window (2560x1440 CSS @2x) at 128 px cells shows
~170 tiles at tier 256. At ~62 img/s that is ~2.7 s, missing the plan's < 2 s target. Decision: cold JPEGs
whose target tier is above 64 first get an EXIF-preview tier-64 tile (Phase 2 fast path, ~100x less work),
drawn upscaled, then the full-quality tile replaces it. Targets become: first screen fully covered by
EXIF-quality tiles in < 0.5 s; full quality recorded (expected ~2.7 s) rather than gated.

## 3. Decoding cached WebP hits to RGBA in the main process (`python -m tools.spikes.hit_decode`)

Tiles cut from fixture B, 256 per batch, asyncio loop lag probed every 5 ms:

| Decoder | Tier 64 | Tier 128 | Tier 256 | Tier 512 |
|---|---|---|---|---|
| pyvips, 4-8 threads | ~1,150-1,450 tiles/s | - | - | - |
| Pillow, 8 threads | 13,200 tiles/s | 9,600 | 6,800 | 2,800 |

pyvips is GIL-bound on per-call overhead (more threads do not help). Loop lag p99 stayed <= 3.4 ms.

**Decision:** Pillow decodes cache hits (cpu pool). A warm 32 px-cell screen on 5K (~3,200 tier-64 tiles)
decodes in ~0.25 s. Pillow is a runtime dependency; pyvips stays the generator.

## 4. Browser renderer (`python -m tools.spikes.gl_spike [--headless]`)

Headed numbers need an unlocked screen (a locked or occluded window stalls rendering). Per-slot uploads of
tiers 8/16 were measured headless.

| Measurement | Chrome | Firefox |
|---|---|---|
| MAX_TEXTURE_SIZE / MAX_ARRAY_TEXTURE_LAYERS (headed) | 16384 / 2048 | 8192 / 2048 |
| `texStorage3D` 2048x2048x32 RGBA8 (512 MB) + touching every layer | OK, 164 ms | OK, 320-342 ms |
| 782 strip uploads (100k tier-16 tiles) | 17 ms | 37 ms |
| per-slot upload, us per call, tier 8 / 16 (headless) | 0.3 / 0.6 | 5.4 / 5.6 |
| per-slot upload, us per call, tier 64 / 128 / 256 / 512 (headed) | 8 / 24 / 40 / 107 | 15 / 36 / 63 / 190 |
| 100k instances at fit-all, headed frame interval p50 / p95 (vsync-capped) | 16.7 / 18.4 ms | 16.7 / 16.7 ms |
| 100k instances, headless draw + `gl.finish()` p50 / p95 | not representative | 4 / 5 ms |

**Decisions**
- The single texture array + RGBA16UI data texture design holds in both browsers at 32 layers.
- Per-slot uploads only: 100k tier-16 uploads cost ~60 ms (Chrome) / ~0.55 s (Firefox) in total, spread over
  frames by the per-frame upload budget. No CPU strip mirrors.
- Bind a per-vertex attribute at location 0: Firefox on macOS warns that drawing without attribute 0 enabled
  forces emulation.
- Firefox lazily clears the whole texture-array level on the first partial upload (~340 ms, once per page).

## 5. Not measured here

- End to end through the Python WebSocket path (frame packing, sends, acks): Phase 1 perf work.
- EXIF fast path: measured with the real implementation in Phase 2 (fixture B carries orientation 1/6/8,
  letterboxed and stretched embedded thumbnails, and one file without EXIF).
- SMB read-ahead and hung-share behaviour: no network share is reachable from the build environment; recorded
  manually on the user's share.

## 6. Viewer zoom (follow-up, 2026-12-19)

`tools/spikes/zoom_spike.py` (page `zoom_spike.html`), headed, 1400x900 @2x, on zone-plate JPEGs (worst case for
resampling): a 24 MP 6000x4000 photo and a 100 MP 20000x5000 panorama. Mode (a) lays the image out at its natural
size and zooms with `transform: translate() scale()`; mode (b) sets `width`/`height` to the displayed size and
moves it with `translate()`. Reference: today's CSS fit (`max-width/max-height` in a flex box). The pinch is a
scripted 2 s zoom from fit to 4 device px per image px about the pane centre, one step per rAF.

| | Chrome (a) | Chrome (b) | Firefox (a) | Firefox (b) |
|---|---|---|---|---|
| 24 MP at fit vs reference, mean abs diff per channel | 0.0 | 0.0 | 0.0 | 0.0 |
| 100 MP at fit vs reference | 2.8 | 2.8 | 0.0 | 0.0 |
| 24 MP pinch, frame interval p50 / p99 / max (ms) | 16.7 / 18.6 / 18.7 | 16.7 / 18.4 / 18.6 | 16.7 / 17.2 / 17.3 | 16.7 / 17.2 / 20.2 |
| 100 MP pinch, frames in 2 s; p99 / max (ms), Chrome: p99 = max, range over 2 runs | ~70; 148-198 | ~70; 133-135 | ~118; 17 / 67 | ~120; 17 / 33 |

**Decisions**
- The two modes look the same: in Chrome the 100 MP difference is identical for (a) and (b) (they are
  pixel-identical to each other; the reference differs by sub-pixel centring), and Firefox matches the reference
  exactly.
- Both are smooth on a 24 MP photo. On a 100 MP panorama Chrome drops to ~35 fps in either mode (re-rastering a
  huge image); Firefox stays at 60.
- Use (b), layout size plus `translate()`: it ties or is slightly better everywhere and keeps the browser's normal
  image-resampling path. Memory was not measured separately: both modes hold the same decoded image.
