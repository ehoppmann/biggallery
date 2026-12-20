// @ts-check
/**
 * Application shell: navigation and history, breadcrumbs, sidebar, viewer, size slider, keyboard, and the
 * wiring between the WebSocket channel and the grid.
 *
 * History entries: `#<loc>` for a folder, `#<loc>/<gen>/<index>` for an image in the viewer. Opening an image
 * pushes an entry marked `opened` (so Back, and Esc, return to the grid); stepping with the arrow keys replaces
 * it.
 */
import { Channel, PROTOCOL_VERSION, fetchListing, fileUrl, openChild, recheck } from './api.js';
import { Grid } from './grid/grid.js';
import { isPinch, pinchFactor } from './gestures.js';
import { MAX_CELL, SLIDER_MAX, cellToSlider, sliderToCell } from './grid/layout.js';
import { Sidebar } from './sidebar.js';
import { Viewer } from './viewer.js';

/** @typedef {import('./api.js').Listing} Listing */
/** @typedef {'push' | 'replace' | 'none'} HistoryMode */
/** @typedef {{loc: string, gen?: string, index?: number, name?: string}} ViewRef */

const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' ']);

/** @type {{listing: Listing | null, loading: boolean}} */
const state = { listing: null, loading: false };
const status = /** @type {HTMLElement} */ (document.getElementById('status'));
const crumbs = /** @type {HTMLElement} */ (document.getElementById('crumbs'));
const slider = /** @type {HTMLInputElement} */ (document.getElementById('size'));
// In the viewer the status shows the image's name, a link that downloads the original (the server names the file
// and marks it as an attachment; the empty download attribute keeps an error response from navigating away), and
// its position. Both nodes are updated in place, so the link keeps keyboard focus while stepping through images.
const download = document.createElement('a');
download.title = 'Download the original';
download.download = '';
const position = document.createTextNode('');
slider.max = String(SLIDER_MAX);
const viewer = new Viewer(/** @type {HTMLElement} */ (document.getElementById('viewer')), () => {
  setStatus('Cannot show this image (it may have changed, or its share is not responding)');
  refresh();
});

let navSeq = 0;
/** @type {Grid} */
let grid;
const channel = new Channel({
  onOpen() {
    if (state.listing) channel.send({ t: 'view', loc: state.listing.loc });
    if (grid) grid.resendWant();
  },
  onMessage(msg) {
    if (msg.t === 'hello') {
      if (msg.v !== PROTOCOL_VERSION) location.reload();
      grid.setLookahead(msg.lookahead_screens);
      grid.setNamesFrom(msg.names_from);
      if (!grid.fit) syncSlider(grid.layout.cell, grid.fitCell());
    } else if (msg.t === 'listing_changed' && state.listing && msg.loc === state.listing.loc) {
      refresh();
    } else if (msg.t === 'scan_progress' && state.loading) {
      setStatus(`Scanning… ${msg.scanned.toLocaleString()} entries`);
    } else if (msg.t === 'listing_gone' && state.listing && msg.loc === state.listing.loc) {
      goUp('replace');
    }
  },
  onFrame: (frame, bytes) => grid.receive(frame, bytes),
});
grid = new Grid(/** @type {HTMLElement} */ (document.getElementById('grid')), channel, { onOpen: open });
const sidebar = new Sidebar(/** @type {HTMLElement} */ (document.getElementById('sidebar')),
  { onOpen: open, onUp: () => goUp('push') });

/** @param {string} text */
function setStatus(text) {
  status.textContent = text;
}

/** @param {[string, string][]} path */
function renderCrumbs(path) {
  crumbs.replaceChildren();
  path.forEach(([name, loc], i) => {
    if (i) {
      const sep = document.createElement('span');
      sep.className = 'sep';
      sep.textContent = '/';
      crumbs.appendChild(sep);
    }
    const a = document.createElement('a');
    a.textContent = name;
    a.title = name;
    a.addEventListener('click', () => navigate({ loc }));
    crumbs.appendChild(a);
  });
}

/**
 * Show a listing (new folder, or a new generation of the current one) everywhere it appears.
 * @param {Listing} listing
 */
function showListing(listing) {
  const previous = state.listing;
  state.listing = listing;
  if (previous && previous.loc === listing.loc) grid.updateListing(listing);
  else grid.setListing(listing, sliderSize);
  sidebar.setListing(listing);
  renderCrumbs(listing.crumbs);
}

/**
 * Put the UI in the state for item `index` of the current listing (-1: the grid) and record it in history.
 * @param {number} index
 * @param {HistoryMode} mode
 */
function applyView(index, mode) {
  const listing = /** @type {Listing} */ (state.listing);
  navSeq++;
  const opened = mode === 'push' || (mode === 'replace' && history.state && history.state.opened);
  if (index >= 0) {
    viewer.show(listing, index);
    grid.setFrozen(true);
    const images = listing.names.length - listing.nContainers;
    download.textContent = listing.names[index];
    download.href = `${fileUrl(listing, index)}&download=1`;
    position.data = ` — ${(index - listing.nContainers + 1).toLocaleString()} / ${images.toLocaleString()}`;
    if (download.parentNode !== status) status.replaceChildren(download, position);
    writeHistory(`${listing.loc}/${listing.gen}/${index}`, mode,
      { gen: listing.gen, index, name: listing.names[index], opened });
  } else {
    viewer.close();
    grid.setFrozen(false);
    setStatus(`${(listing.names.length - listing.nContainers).toLocaleString()} images, `
      + `${listing.nContainers.toLocaleString()} folders`);
    writeHistory(listing.loc, mode, {});
  }
}

/**
 * @param {string} hash
 * @param {HistoryMode} mode
 * @param {object} extra
 */
function writeHistory(hash, mode, extra) {
  if (mode === 'none') return;
  const entry = { loc: /** @type {Listing} */ (state.listing).loc, ...extra };
  if (mode === 'push') history.pushState(entry, '', `#${hash}`);
  else history.replaceState(entry, '', `#${hash}`);
}

/**
 * The item a reference points at in `listing`: the same index if the generation matches, else the image with
 * the same name, else -1.
 * @param {Listing} listing
 * @param {ViewRef} ref
 * @returns {number}
 */
function resolveIndex(listing, ref) {
  if (ref.gen === listing.gen && ref.index !== undefined && listing.kinds[ref.index] === 'i') return ref.index;
  if (ref.name === undefined) return -1;
  const found = listing.names.indexOf(ref.name);
  return found >= 0 && listing.kinds[found] === 'i' ? found : -1;
}

/**
 * Show the folder (and optionally the image) `ref` refers to ('root' for the root).
 * @param {ViewRef} ref
 * @param {HistoryMode} [mode]
 */
async function navigate(ref, mode = 'push') {
  const seq = ++navSeq;
  setStatus('Loading…');
  channel.send({ t: 'view', loc: ref.loc });
  state.loading = true;
  let listing;
  try {
    listing = await fetchListing(ref.loc);
  } catch (err) {
    if (seq !== navSeq) return;
    state.loading = false;
    if (ref.loc !== 'root') return navigate({ loc: 'root' }, mode);
    setStatus(`Cannot list folder: ${err}`);
    return;
  }
  if (seq !== navSeq) return;
  state.loading = false;
  channel.send({ t: 'view', loc: listing.loc });
  if (!state.listing || state.listing.loc !== listing.loc || state.listing.gen !== listing.gen) showListing(listing);
  applyView(resolveIndex(listing, ref), mode);
}

/** @param {HistoryMode} mode */
function goUp(mode) {
  const path = state.listing ? state.listing.crumbs : [];
  navigate({ loc: path.length > 1 ? path[path.length - 2][1] : 'root' }, mode);
}

function closeViewer() {
  if (!viewer.isOpen) return;
  if (history.state && history.state.opened) history.back();
  else applyView(-1, 'replace');
}

async function refresh() {
  if (!state.listing) return;
  const seq = navSeq;
  const listing = await fetchListing(state.listing.loc);
  if (seq !== navSeq || !state.listing || listing.loc !== state.listing.loc || listing.gen === state.listing.gen) {
    return;
  }
  const shown = viewer.isOpen ? state.listing.names[viewer.index] : undefined;
  showListing(listing);
  applyView(shown === undefined ? -1 : resolveIndex(listing, { loc: listing.loc, name: shown }), 'replace');
}

/** @param {number} index */
async function open(index) {
  const listing = state.listing;
  if (!listing) return;
  const kind = listing.kinds[index];
  if (kind === 'i') {
    applyView(index, 'push');
  } else if (kind === 'd' || kind === 'z') {
    try {
      navigate({ loc: await openChild(listing.loc, listing.gen, index) });
    } catch {
      refresh();
    }
  } else if (kind === 'n') {
    setStatus('Archives inside archives cannot be opened');
  }
}

/**
 * Move the slider to show cell size `cell` (unless everything fits at the largest size, where it means nothing).
 * @param {number} cell
 * @param {number} fitCell
 */
function syncSlider(cell, fitCell) {
  if (fitCell < MAX_CELL) slider.value = String(cellToSlider(cell, fitCell));
}

/**
 * The cell size the slider asks for, given the size at which everything fits.
 * @param {number} fit
 * @returns {{cell: number, fit: boolean}}
 */
function sliderSize(fit) {
  return sliderToCell(Number(slider.value), fit);
}

/** @returns {ViewRef} the view named by the URL hash (plus the name remembered in history, if any) */
function hashRef() {
  const [loc, gen, index] = location.hash.slice(1).split('/');
  const name = history.state && history.state.name;
  return { loc: loc || 'root', gen, index: index ? Number(index) : undefined, name };
}

// Pinches over the right pane never zoom the page: over the grid they resize the thumbnails (the viewer handles
// its own); ordinary wheel scrolling stays native.
/** @type {HTMLElement} */ (document.getElementById('right')).addEventListener('wheel', (ev) => {
  if (!isPinch(ev)) return;
  ev.preventDefault();
  if (viewer.isOpen || !state.listing) return;
  const { cell, fitCell } = grid.zoomBy(pinchFactor(ev), ev.clientX, ev.clientY);
  syncSlider(cell, fitCell);
}, { passive: false });
slider.addEventListener('input', () => {
  const { cell, fit } = sliderSize(grid.fitCell());
  grid.setCell(cell, fit);
});
window.addEventListener('keydown', (ev) => {
  if (ev.target instanceof HTMLInputElement || ev.metaKey || ev.ctrlKey || ev.altKey) return;
  if (ev.key === 'r' && !ev.repeat && state.listing) {
    recheck(state.listing.loc, state.listing.gen).then(() => grid.recheck(), () => {});
  }
  if (!viewer.isOpen) return;
  if (ev.key === 'ArrowRight' || ev.key === 'ArrowLeft') {
    const next = viewer.neighbour(ev.key === 'ArrowRight' ? 1 : -1);
    if (next >= 0) applyView(next, 'replace');
  } else if (ev.key === 'Escape') {
    closeViewer();
  }
  if (SCROLL_KEYS.has(ev.key) || ev.key === 'ArrowRight' || ev.key === 'ArrowLeft') ev.preventDefault();
});
window.addEventListener('popstate', (ev) => {
  const ref = ev.state && ev.state.loc ? ev.state : hashRef();
  if (state.listing && ref.loc === state.listing.loc) applyView(resolveIndex(state.listing, ref), 'none');
  else navigate(ref, 'none');
});

Object.defineProperty(window, '__bg', { value: { grid, state, navigate, viewer } });
navigate(hashRef(), 'replace');
