# biggallery

biggallery is a local web-based image gallery and photo browser for macOS and Linux, built for very large directories—including single folders with 100,000 or more images—as well as ZIP and CBZ archives.

It serves a folder list on the left and a zoomable WebGL2 thumbnail grid on the right, listens on `127.0.0.1` only unless told otherwise, and works over local disks or NAS/SMB network shares. Cache and config stay in standard OS locations; the directories you browse are never written to.


## AI Notice

This is shared since it may be a useful utility, but is not intended to represent the quality of my professional work: this was vibe coded with LLMs, which would not meet my professional standards. For a more important project, while my work style may involve LLM assistance, work is usually a mix of hand crafted critical / inner loop code and LLM code for less important bits, and ultimately every line is carefully reviewed and edited by me before any commits occur.

## Features

- Read-only image viewer for local directories and NAS/SMB network shares
- Zoomable thumbnail grid, from fitting an entire folder on screen up to 256 px cells
- Full-size image viewer with zoom, pan, keyboard navigation, and original file download
- Folder and archive tiles with up to four preview images
- Virtual folder browsing inside ZIP and CBZ comic/image archives
- Shared SQLite thumbnail and directory cache with a configurable size limit
- On-demand thumbnail generation scoped to the viewport and look-ahead window

## Getting started

Requires macOS or Linux, and Python 3.12. Windows is not supported (WSL2 may work but is untested).

```sh
make up          # create ./venv and install dependencies
make browsers    # install Chromium and Firefox for Playwright (only needed for e2e and perf tests)
```

On Debian and Ubuntu, `make up` also needs the `python3.12-venv` package, and the Playwright browsers need system libraries: `./venv/bin/python -m playwright install-deps chromium firefox`.

## Usage

```sh
./venv/bin/python -m biggallery [PATH] [OPTIONS]
```

`PATH` is the root directory (default: the current directory). Navigation cannot go above `PATH`. The server binds to `127.0.0.1`, picks the first free port starting at `8765`, and prints the URL; `--listen` changes the address and port.

### Examples

Browse the current directory:

```sh
./venv/bin/python -m biggallery
```

Browse a specific folder:

```sh
./venv/bin/python -m biggallery ~/Pictures
```

Set a 50 GiB thumbnail cache limit and show file names only at 160 px cells or larger:

```sh
./venv/bin/python -m biggallery ~/Pictures --cache-max 50G --names-from 160
```

Prepare two viewport heights of thumbnails above and below the visible area:

```sh
./venv/bin/python -m biggallery ~/Pictures --lookahead-screens 2
```

Listen on every network interface, port 20000, to browse from other devices at `http://<this machine's IP>:20000/`:

```sh
./venv/bin/python -m biggallery ~/Pictures --listen 0.0.0.0:20000
```

### Options

| Option | Config key | Default | Description |
|---|---|---|---|
| `--cache-max` | `cache_max` | `20G` | Thumbnail cache cap (`K`, `M`, `G`, or `T`, binary). Least-recently-used entries are evicted down to 90% of the cap; access times are recorded at most once per hour. |
| `--lookahead-screens` | `lookahead_screens` | `1` | Screens of thumbnails prepared above and below the visible area. Items outside this window are not generated. |
| `--names-from` | `names_from` | `120` | Minimum cell size (CSS px) at which file names appear under thumbnails. At least `32`; values above `256` hide names completely. |
| `--listen` | none | `127.0.0.1`, first free port from `8765` | IPv4 address and port to listen on, such as `0.0.0.0:20000` for every interface. Command line only. **There is no password or encryption:** anyone who can reach the address can view and download everything under `PATH`, including location metadata. Open it by IP address or `localhost`; other names are refused. |

### Configuration file

Defaults you want on every run can go in `~/Library/Preferences/biggallery/config.yaml` on macOS or `~/.config/biggallery/config.yaml` on Linux. Copy [`config.yaml.example`](config.yaml.example) and uncomment the keys you want to override.

Every option except `--listen` can be set there. Config keys match CLI flags with underscores instead of hyphens (`--cache-max` becomes `cache_max`). Command-line flags override the file for that run, and biggallery never writes to it. Unreadable files, unknown keys, or invalid values cause startup to fail with an error naming the source.

The cache is stored in a single SQLite file under `~/Library/Caches/biggallery` on macOS or `~/.cache/biggallery` on Linux, and shared across instances. On Linux, `$XDG_CONFIG_HOME` and `$XDG_CACHE_HOME` are honored.

## Controls

Pinch gestures work in Chrome and Firefox; `Ctrl`/`Cmd` + scroll wheel does the same.

| Action | Effect |
|---|---|
| Size slider, or pinch over the grid | Resize cells from fit-all up to 256 px. Pinching keeps the thumbnail under the cursor at the same vertical position. |
| Click a folder or archive, `..`, or breadcrumb | Navigate between folders and archives. |
| Click an image | Open it in the full-size viewer (scaled down to fit the pane). |
| Click the file name at the top right (viewer) | Download the original file under its own name. |
| Pinch in the viewer | Zoom around the cursor, up to 4 screen pixels per image pixel. Two-finger scroll or drag to pan while zoomed. |
| Double-click in the viewer | Toggle between fit-to-pane and 1:1 (or maximum zoom if the fitted image is already larger than 1:1). |
| `Left` / `Right` | Previous or next image in the viewer (resets zoom to fit). |
| `Esc` or Back | Close the viewer and return to the same scroll position. |
| `r` | Re-check the current folder: rescan entries, retry failed thumbnails, revalidate cached ones, and refresh folder previews. |

## Supported formats and previews

- **Images:** JPEG, PNG, GIF, WebP, AVIF.
- **Archives:** ZIP and CBZ (stored or deflated members). Nested archives are listed but cannot be opened.
- **Ignored entries:** Hidden files, symlinks, and OS metadata (`._*`, `.DS_Store`, `__MACOSX`, `Thumbs.db`, `desktop.ini`) are skipped and never followed.

Folder and archive tiles show up to four preview images. A folder tile uses its own images first (in natural sort order). If there are fewer than four, it pulls from up to 16 child folders and archives in listing order: subfolders contribute their direct images, and archives contribute their own preview selection (top-level images first, then inner folders). Archive previews are cached across runs while the archive is unchanged; folder previews are computed once per run and updated if a source changes.

## Design notes

- **Grid rendering:** Visible cells are drawn on a single WebGL2 canvas with one instanced draw call per pass. Thumbnails live in a texture array (power-of-two tiers from 8 to 512 px) indexed by a lookup texture, so scrolling only updates shader uniforms.
- **Thumbnail generation:** Worker processes decode images with `pyvips` and derive smaller tiers from a single decode. Work runs in a forward pass from the top-left of the viewport through the look-ahead below, then the look-ahead above, to keep disk and archive reads sequential. Visible JPEGs display their embedded EXIF preview first when present, then swap in the full-quality tile.
- **Transport:** Raw RGBA tiles are batched over one WebSocket with credit-based flow control, avoiding browser-side decoding and limiting queued work while scrolling.
- **Cache and I/O:** Directory listings and thumbnails are stored in a local WAL-mode SQLite database, with in-place file changes detected and refreshed. Per-device concurrency limits keep an unresponsive network share from blocking local I/O.

Measurements and prototype notes are in [`docs/spikes.md`](docs/spikes.md).

## Development

```sh
make test      # unit, API, and WebSocket tests
make e2e       # browser tests in Chromium and Firefox (HEADED=1 to watch)
make lint      # flake8 (120 columns)
make fixture   # build .fixtures/ (100k small images, camera JPEGs, edge cases; macOS only, uses APFS clones)
make perf      # performance suite against .fixtures/ (macOS only)
```

Headless browsers are fine for correctness tests. For meaningful frame timings, run the performance suite headed with the screen unlocked:

```sh
./venv/bin/python -m tools.perf .fixtures --headed
```

## Acknowledgments

Inspired by [cartossin/goodgallery](https://github.com/cartossin/goodgallery).

## License

Released under the [MIT License](LICENSE).
