// @ts-check
/** Application shell: navigation, breadcrumbs, size slider and wiring between the channel and the grid. */
import { Channel, PROTOCOL_VERSION, fetchListing, openChild } from './api.js';
import { Grid } from './grid/grid.js';
import { MAX_CELL } from './grid/layout.js';

/** @type {{listing: import('./api.js').Listing | null}} */
const state = { listing: null };
const status = /** @type {HTMLElement} */ (document.getElementById('status'));
const crumbs = /** @type {HTMLElement} */ (document.getElementById('crumbs'));
const slider = /** @type {HTMLInputElement} */ (document.getElementById('size'));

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
    }
  },
  onFrame: (frame, bytes) => grid.receive(frame, bytes),
});
grid = new Grid(/** @type {HTMLElement} */ (document.getElementById('grid')), channel, { onOpen: open });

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
    a.addEventListener('click', () => navigate(loc));
    crumbs.appendChild(a);
  });
}

/**
 * Show location `loc` ('root' for the root).
 * @param {string} loc
 * @param {boolean} [push]
 */
async function navigate(loc, push = true) {
  const seq = ++navSeq;
  setStatus('Loading…');
  channel.send({ t: 'view', loc });
  let listing;
  try {
    listing = await fetchListing(loc);
  } catch (err) {
    if (seq !== navSeq) return;
    if (loc !== 'root') return navigate('root', push);
    setStatus(`Cannot list folder: ${err}`);
    return;
  }
  if (seq !== navSeq) return;
  state.listing = listing;
  channel.send({ t: 'view', loc: listing.loc });
  grid.setListing(listing, sliderSize);
  renderCrumbs(listing.crumbs);
  setStatus(`${listing.names.length - listing.nContainers} images, ${listing.nContainers} folders`);
  if (push) history.pushState({ loc: listing.loc }, '', `#${listing.loc}`);
  else history.replaceState({ loc: listing.loc }, '', `#${listing.loc}`);
}

async function refresh() {
  if (!state.listing) return;
  const listing = await fetchListing(state.listing.loc);
  if (listing.gen === state.listing.gen) return;
  state.listing = listing;
  grid.setListing(listing, sliderSize);
}

/** @param {number} index */
async function open(index) {
  const listing = state.listing;
  if (!listing) return;
  const kind = listing.kinds[index];
  if (kind === 'd' || kind === 'z') {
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
window.addEventListener('popstate', (ev) => {
  if (ev.state && ev.state.loc) navigate(ev.state.loc, false);
});

Object.defineProperty(window, '__bg', { value: { grid, state, navigate } });
navigate(location.hash.length > 1 ? location.hash.slice(1) : 'root', false);
