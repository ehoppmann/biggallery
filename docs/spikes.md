# Phase 0 spikes

Machine: Apple M5 (4 performance + 6 efficiency cores), 32 GB, macOS, Python 3.12, pyvips 3.2 with
pyvips-binary 8.18.8, Pillow 13.0, Chrome 161 / Firefox 162 via Playwright (headed, 2560x1440 @2x).
Scripts: `tools/spikes/`.

## 1. Format support (pyvips-binary)

JPEG, PNG, GIF, WebP and AVIF (via heifload/heifsave) all load, save and `thumbnail_buffer` correctly.
No system libvips is needed.

## 2. Thumbnail generation throughput (`thumb_bench.py`)

A job = thumbnail to tier T, then every smaller tier; WebP q80 for tiers >= 64, raw RGBA for all.
10 worker processes, `nice 5`, `VIPS_CONCURRENCY=1`.

| Input | Tier | pyvips img/s | Pillow (draft) img/s |
|---|---|---|---|
| synthetic 24 MP camera JPEG (7.7 MB, high entropy) | 512 | 42.8 | 52.0 |
| same | 64 | 82.9 | 92.3 |
| user art mix (166 PNG/JPEG/WebP, ~1 MP) | 512 | 49.1 | 54.6 |
| same | 64 | 107.7 | - |
| 24 MP JPEG, 4 workers | 512 | 22.6 | - |

The pyvips runs above passed `export_profile='srgb'` unconditionally, which costs ~30 ms per 24 MP image even
without an embedded profile. Single process, warm file cache, per image:

| Input | pyvips (no transform) | Pillow |
|---|---|---|
| 24 MP JPEG | 66.6 ms | 92.7 ms (with exif_transpose) |
| PNG (~1 MP) | 11.5 ms | 18.6 ms |
| WebP | 13.5 ms | 20.7 ms |
| JPEG (~1 MP) | 21.7 ms | 20.3 ms |

WebP encode of a 512 px tile: 8.5 ms (JPEG 0.5 ms).

**Decisions**
- pyvips for generation. Apply the sRGB ICC transform only when the thumbnail carries an embedded profile,
  and after shrinking (`icc_transform` on the small image), not via `export_profile` at load.
- `Image.thumbnail()` opens the source for sequential access: call `.copy_memory()` before deriving the
  smaller tiers, or libvips fails with "out of order read".

## 3. Decoding cached WebP hits to RGBA in the main process (`hit_decode.py`)

| Decoder | Tier 64 | Tier 128 | Tier 256 | Tier 512 |
|---|---|---|---|---|
| pyvips, 4-8 threads | ~1,050 tiles/s | ~900 | ~770 | ~500 |
| Pillow, 8 threads | 16,600 tiles/s | 10,900 | 4,400 | 1,960 |

pyvips is GIL-bound on per-call overhead (more threads do not help). Loop lag p99 stayed < 4 ms in all runs.

**Decision:** Pillow decodes cache hits (cpu pool). A warm 32 px-cell screen on 5K (~3,200 tier-64 tiles)
decodes in ~0.2 s. Pillow becomes a runtime dependency; pyvips stays the generator.

## 4. Browser renderer (`gl_spike.html`, `gl_spike.py`)

| Measurement | Chrome | Firefox |
|---|---|---|
| MAX_TEXTURE_SIZE / MAX_ARRAY_TEXTURE_LAYERS | 16384 / 2048 | 8192 / 2048 |
| `texStorage3D` 2048x2048x32 RGBA8 (512 MB) + touching every layer | OK, 164 ms | OK, 320 ms |
| 782 strip uploads (100k tier-16 tiles) | 17 ms | 37 ms |
| per-slot upload tier 64 / 128 / 256 / 512 (us per call) | 8 / 24 / 40 / 107 | 15 / 36 / 63 / 190 |
| 100k instances at fit-all (positions from gl_InstanceID), frame interval p50 / p95 | 16.7 / 18.4 ms | 16.7 / 16.7 ms |

**Decisions**
- The single texture array + RGBA16UI data texture design holds in both browsers at 32 layers.
- Per-slot uploads are cheap enough that v1 uploads every tile individually under a per-frame time budget;
  no CPU strip mirrors. Contiguous-slot batching is added only if warm fit-all misses its 5 s target.

## 5. Not measured here

- EXIF fast path: measured with the real implementation in Phase 2 (fixture `cam/` carries orientation 1/6/8,
  letterboxed and stretched embedded thumbnails).
- SMB read-ahead and hung-share behaviour: no network share is reachable from the build environment; recorded
  manually on the user's share.
