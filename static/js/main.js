// @ts-check
/**
 * Application shell: navigation and history, breadcrumbs, sidebar, viewer, size slider, keyboard, and the
 * wiring between the WebSocket channel and the grid.
 *
 * History entries: `#<loc>` for a folder, `#<loc>/<gen>/<index>` for an image in the viewer. Opening an image
 * pushes an entry (so Back closes the viewer); stepping with the arrow keys replaces it.
 */
import { Channel, PROTOCOL_VERSION, fetchListing, openChild, recheck } from './api.js';
import { Grid } from './grid/grid.js';
import { MAX_CELL } from './grid/layout.js';
import { Sidebar } from './sidebar.js';
import { Viewer } from './viewer.js';

/** @typedef {import('./api.js').Listing} Listing */

/** @type {{listing: Listing | null, loading: boolean}} */
const state = { listing: null, loading: false };
const status = /** @type {HTMLElement} */ (document.getElementById('status'));
const crumbs = /** @type {HTMLElement} */ (document.getElementById('crumbs'));
const slider = /** @type {HTMLInputElement} */ (document.getElementById('size'));
const viewer = new Viewer(/** @type {HTMLElement} */ (document.getElementById('viewer')));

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
    } else if (msg.t === 'listing_changed' && state.listing && msg.loc === state.listing.loc) {
      refresh();
    } else if (msg.t === 'scan_progress' && state.loading) {
      setStatus(`Scanning… ${msg.scanned.toLocaleString()} entries`);
    } else if (msg.t === 'listing_gone' && state.listing && msg.loc === state.listing.loc) {
      goUp();
    }
  },
  onFrame: (frame, bytes) => grid.receive(frame, bytes),
});
grid = new Grid(/** @type {HTMLElement} */ (document.getElementById('grid')), channel, { onOpen: open });
const sidebar = new Sidebar(/** @type {HTMLElement} */ (document.getElementById('sidebar')),
  { onOpen: open, onUp: goUp });

/** @param {string} text */
function setStatus(text) {
  status.textContent = text;
}

/** @param {Listing} listing */
function showCounts(listing) {
  setStatus(`${(listing.names.length - listing.nContainers).toLocaleString()} images, `
    + `${listing.nContainers.toLocaleString()} folders`);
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
    a.addEventListener('click', () => navigate(loc));
    crumbs.appendChild(a);
  });
}

/**
 * Show folder `loc` ('root' for the root), optionally opening image `index` of generation `gen` in the viewer.
 * @param {string} loc
 * @param {{push?: boolean, gen?: string, index?: number, name?: string}} [opts]
 */
async function navigate(loc, opts = {}) {
  const push = opts.push ?? true;
  const seq = ++navSeq;
  setStatus('Loading…');
  channel.send({ t: 'view', loc });
  state.loading = true;
  let listing;
  try {
    listing = await fetchListing(loc);
  } catch (err) {
    if (seq !== navSeq) return;
    state.loading = false;
    if (loc !== 'root') return navigate('root', { push });
    setStatus(`Cannot list folder: ${err}`);
    return;
  }
  if (seq !== navSeq) return;
  state.loading = false;
  const sameFolder = state.listing && state.listing.loc === listing.loc && state.listing.gen === listing.gen;
  state.listing = listing;
  channel.send({ t: 'view', loc: listing.loc });
  if (!sameFolder) {
    grid.setListing(listing, sliderSize);
    sidebar.setListing(listing);
    renderCrumbs(listing.crumbs);
  }
  const index = resolveIndex(listing, opts);
  if (index >= 0) {
    showImage(index, push ? 'push' : 'replace');
  } else {
    viewer.close();
    showCounts(listing);
    writeHistory(listing.loc, push ? 'push' : 'replace');
  }
}

/**
 * The item a history entry or URL refers to in `listing`: the same index if the generation matches, else
 * the same name, else -1.
 * @param {Listing} listing
 * @param {{gen?: string, index?: number, name?: string}} ref
 * @returns {number}
 */
function resolveIndex(listing, ref) {
  if (ref.index === undefined || ref.index < 0) return -1;
  if (ref.gen === listing.gen && listing.kinds[ref.index] === 'i') return ref.index;
  if (ref.name === undefined) return -1;
  const found = listing.names.indexOf(ref.name);
  return found >= 0 && listing.kinds[found] === 'i' ? found : -1;
}

/**
 * @param {string} hash
 * @param {'push' | 'replace'} mode
 * @param {object} [extra]
 */
function writeHistory(hash, mode, extra = {}) {
  const listing = /** @type {Listing} */ (state.listing);
  const entry = { loc: listing.loc, ...extra };
  if (mode === 'push') history.pushState(entry, '', `#${hash}`);
  else history.replaceState(entry, '', `#${hash}`);
}

/**
 * @param {number} index
 * @param {'push' | 'replace'} mode
 */
function showImage(index, mode) {
  const listing = /** @type {Listing} */ (state.listing);
  viewer.show(listing, index);
  const images = listing.names.length - listing.nContainers;
  setStatus(`${listing.names[index]} — ${(index - listing.nContainers + 1).toLocaleString()} / ${images.toLocaleString()}`);
  writeHistory(`${listing.loc}/${listing.gen}/${index}`, mode, { gen: listing.gen, index, name: listing.names[index] });
}

function closeViewer() {
  if (!viewer.isOpen || !state.listing) return;
  if (history.state && history.state.index !== undefined && history.length > 1) {
    history.back();
  } else {
    viewer.close();
    showCounts(state.listing);
    writeHistory(state.listing.loc, 'replace');
  }
}

function goUp() {
  const path = state.listing ? state.listing.crumbs : [];
  navigate(path.length > 1 ? path[path.length - 2][1] : 'root');
}

async function refresh() {
  if (!state.listing) return;
  const listing = await fetchListing(state.listing.loc);
  if (!state.listing || listing.loc !== state.listing.loc || listing.gen === state.listing.gen) return;
  const viewing = viewer.isOpen ? state.listing.names[viewer.index] : undefined;
  state.listing = listing;
  grid.updateListing(listing);
  sidebar.setListing(listing);
  renderCrumbs(listing.crumbs);
  const index = viewing === undefined ? -1 : resolveIndex(listing, { index: 0, name: viewing });
  if (index >= 0) showImage(index, 'replace');
  else if (viewer.isOpen) closeViewer();
  else showCounts(listing);
}

/** @param {number} index */
async function open(index) {
  const listing = state.listing;
  if (!listing) return;
  const kind = listing.kinds[index];
  if (kind === 'i') {
    showImage(index, 'push');
  } else if (kind === 'd' || kind === 'z') {
    try {
      navigate(await openChild(listing.loc, listing.gen, index));
    } catch {
      refresh();
    }
  } else if (kind === 'n') {
    setStatus('Archives inside archives cannot be opened');
  }
}

/**
 * Map the slider position to a cell size: 0 fits everything on screen, 1000 is the largest size.
 * @param {number} fit cell size at which everything fits
 * @returns {{cell: number, fit: boolean}}
 */
function sliderSize(fit) {
  const v = Number(slider.value);
  if (v === 0 || fit >= MAX_CELL) return { cell: fit, fit: true };
  return { cell: fit * Math.pow(MAX_CELL / fit, v / 1000), fit: false };
}

function applySlider() {
  const { cell, fit } = sliderSize(grid.fitCell());
  grid.setCell(cell, fit);
}

slider.addEventListener('input', applySlider);
window.addEventListener('keydown', (ev) => {
  if (ev.target instanceof HTMLInputElement || ev.metaKey || ev.ctrlKey || ev.altKey) return;
  if (viewer.isOpen) {
    if (ev.key === 'ArrowRight' || ev.key === 'ArrowLeft') {
      const next = viewer.neighbour(ev.key === 'ArrowRight' ? 1 : -1);
      if (next >= 0) showImage(next, 'replace');
      ev.preventDefault();
    } else if (ev.key === 'Escape') {
      closeViewer();
    }
    return;
  }
  if (ev.key === 'r' && !ev.repeat && state.listing) {
    recheck(state.listing.loc, state.listing.gen).then(() => grid.recheck(), () => {});
  }
});
/** @returns {{loc: string, gen?: string, index?: number}} the location named by the URL hash */
function parseHash() {
  const [loc, gen, index] = location.hash.slice(1).split('/');
  return { loc: loc || 'root', gen, index: index ? Number(index) : undefined };
}

window.addEventListener('popstate', (ev) => {
  const entry = ev.state && ev.state.loc ? ev.state : parseHash();
  if (state.listing && entry.loc === state.listing.loc) {
    const index = resolveIndex(state.listing, entry);
    if (index >= 0) {
      viewer.show(state.listing, index);
      setStatus(state.listing.names[index]);
    } else {
      viewer.close();
      showCounts(state.listing);
    }
  } else {
    navigate(entry.loc, { push: false, gen: entry.gen, index: entry.index, name: entry.name });
  }
});

Object.defineProperty(window, '__bg', { value: { grid, state, navigate, viewer } });
const initial = parseHash();
navigate(initial.loc, { push: false, gen: initial.gen, index: initial.index });
