# biggallery

A localhost photo browser for very large folders (tested with 100,000 images in one folder). A gdu-style
drill-down list of folders sits on the left; the right pane is a thumbnail grid you can shrink until the
whole folder fits on screen, and clicking an image shows it full size. Folders and ZIP/CBZ archives appear as
folder tiles with up to four previews and open as virtual folders. The photo tree is never written to.

A folder tile shows the folder's own images first (natural order); if it has fewer than four, it takes images
from its subfolders and archives in the order they are listed: a subfolder gives the images directly inside it,
an archive what its own tile shows (its top-level images, then those in its inner folders, so comics show their
first pages). At most 16 subfolders and archives are looked into per tile. Archive tiles are remembered across
runs while the archive is unchanged; folder tiles are worked out once per run and redone when anything they were
taken from changes.

## Setup

Requires macOS and Python 3.12.

```sh
make up          # create ./venv and install requirements
make browsers    # Playwright's Chromium and Firefox (only needed for the e2e and perf suites)
```

## Use

```sh
./venv/bin/python -m biggallery [PATH] [--cache-max SIZE] [--lookahead-screens N] [--names-from PX]
```

- `PATH` is the root (default: the current directory); you cannot navigate above it.
- The server listens on `127.0.0.1` only, picks a free port starting at 8765 and prints the URL.

Options (each can also be set in the config file, below):

| Option | Config key | Default | Meaning |
|---|---|---|---|
| `--cache-max` | `cache_max` | `20G` | Thumbnail cache cap (K/M/G/T, binary). The cache is one SQLite file in `~/Library/Caches/biggallery`, shared by every instance; least-recently-used entries are evicted (use times are recorded at most once an hour) down to 90% of the cap |
| `--lookahead-screens` | `lookahead_screens` | `1` | Screens of thumbnails prepared above and below the view; nothing further away is ever generated |
| `--names-from` | `names_from` | `120` | Cell size (CSS px) from which file names are shown under thumbnails; at least 32, and above 256 names never show |

**Config file.** Settings you want every time go in `~/Library/Preferences/biggallery/config.yaml`; copy
[`config.yaml.example`](config.yaml.example), which lists every option with its default, and uncomment what you
need. Keys are the option names with underscores (`--cache-max` is `cache_max`). An option given on the command
line wins over the file for that run, and biggallery never writes the file. If it cannot be read, or holds an
unknown key or a bad value, biggallery stops with an error naming it.

In the browser (pinches work in Chrome and Firefox; Ctrl/Cmd + scroll wheel does the same):

| Action | Effect |
|---|---|
| Size slider, or pinch over the grid | From "whole folder on screen" up to 256 px cells; names show from 120 px (`--names-from`). A pinch keeps the thumbnail under your fingers at the same height |
| Click a folder/archive (grid or left list), `..`, or a breadcrumb | Navigate |
| Click an image | Full-size viewer in the right pane (large images are scaled down to fit) |
| Click the file name at the top right (viewer) | Download the original file under its own name |
| Pinch in the viewer | Zoom about your fingers, up to 4 screen pixels per image pixel; while zoomed, two-finger scroll or drag pans |
| Double-click in the viewer | Toggle fit and 100% (one image pixel per screen pixel; the maximum zoom if the fitted image is already that large) |
| Left / Right | Previous / next image in the viewer (back at fit) |
| Esc or Back | Close the viewer, back at the same scroll position |
| `r` | Re-check the folder: rescan it, retry failed thumbnails, re-validate cached ones, and re-check which images folder tiles show |

Supported images: JPEG, PNG, GIF, WebP, AVIF. Archives: ZIP and CBZ (stored or deflated members; nested
archives are listed but cannot be opened). Hidden files, macOS junk (`._*`, `.DS_Store`, `__MACOSX`) and
symlinks are never shown or followed.

## How it stays fast

- **Grid:** one WebGL2 canvas draws every visible cell with a single instanced draw per pass; cell positions
  come from the instance index, and per-item tiles live in one texture array (tiers 8-512 px) with a small
  data texture saying which slot holds each item's best tile. Scrolling only changes uniforms.
- **Thumbnails:** generated on demand, visible first, in worker processes (pyvips, one decode per image for all
  smaller tiers). Work moves only forward: from the top-left of the view through the look-ahead below, then the
  look-ahead above, so the workers read neighbouring files and a hard disk (or an archive stored in name order)
  is read in one direction. Visible camera JPEGs first show their embedded EXIF preview, then the full-quality
  tile; the look-ahead skips that extra read.
- **Transport:** one WebSocket carries raw RGBA tiles in batched frames with credit-based flow control, so a
  scroll never waits behind stale data; the browser never decodes thumbnails.
- **Cache:** SQLite (WAL) on local disk, with listings persisted so a 100k folder on a network share reopens
  instantly; files changed in place are detected and their tiles refreshed.
- **Network shares:** each device gets a fixed number of in-flight operations; a share that stops responding
  fails fast instead of stalling everything else.

Design notes and measurements: `docs/spikes.md`.

## Development

```sh
make test      # unit, API and WebSocket tests
make e2e       # browser tests in Chromium and Firefox (HEADED=1 to watch)
make lint      # flake8, 120 columns
make fixture   # build .fixtures/ (100k small images, camera-style JPEGs, an edge-case tree)
make perf      # performance suite against .fixtures (add --headed via the tools.perf CLI for real timings)
```

Headless browsers are fine for correctness, but frame timings are only meaningful headed with the screen
unlocked (`./venv/bin/python -m tools.perf .fixtures --headed`).
