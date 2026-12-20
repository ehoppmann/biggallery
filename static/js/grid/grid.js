// @ts-check
/**
 * The thumbnail grid: native scrolling over a spacer, a sticky WebGL canvas plus label layer redrawn in one
 * requestAnimationFrame, wants sent to the server, and received tiles uploaded nearest-first.
 */
import { REC_COUNT, REC_ERROR, REC_INVALIDATE, REC_PIXELS } from '../api.js';
import { Renderer } from './gl.js';
import { Labels } from './labels.js';
import {
  MAX_CELL, computeLayout, contentTop, fitAllCell, itemAt, itemNear, scrollHeight, scrollTopFor, tierFor,
  visibleRange, wantWindow,
} from './layout.js';
import { TexCache } from './texcache.js';

const UPLOAD_BUDGET_MS = 6;
const WANT_INTERVAL_MS = 60;

/**
 * @typedef {import('../api.js').Listing} Listing
 * @typedef {import('../api.js').Frame} Frame
 */

/**
 * For each item of `listing`, the index of the same item (same name and kind) in `old`, or -1. Names that
 * occur more than once on either side (possible when undecodable bytes were replaced) are not matched.
 * @param {Listing} old
 * @param {Listing} listing
 * @returns {Int32Array}
 */
function matchByName(old, listing) {
  /** @type {Map<string, number>} */ const before = new Map();
  for (let i = 0; i < old.names.length; i++) {
    const key = `${old.kinds[i]}${old.names[i]}`;
    before.set(key, before.has(key) ? -1 : i);
  }
  /** @type {Map<string, number>} */ const seen = new Map();
  const newToOld = new Int32Array(listing.names.length);
  for (let i = 0; i < listing.names.length; i++) {
    const key = `${listing.kinds[i]}${listing.names[i]}`;
    const was = before.get(key);
    newToOld[i] = was === undefined ? -1 : was;
    if (seen.has(key)) {
      newToOld[i] = -1;
      newToOld[/** @type {number} */ (seen.get(key))] = -1;
    }
    seen.set(key, i);
  }
  return newToOld;
}

export class Grid {
  /**
   * @param {HTMLElement} root element containing .grid-scroller
   * @param {{send: (msg: object) => void, ack: (bytes: number) => void}} channel
   * @param {{onOpen: (index: number) => void}} callbacks
   */
  constructor(root, channel, callbacks) {
    this.channel = channel;
    this.callbacks = callbacks;
    this.scroller = /** @type {HTMLElement} */ (root.querySelector('.grid-scroller'));
    this.spacer = /** @type {HTMLElement} */ (root.querySelector('.grid-spacer'));
    this.canvas = /** @type {HTMLCanvasElement} */ (root.querySelector('canvas'));
    this.renderer = new Renderer(this.canvas);
    this.cache = new TexCache(this.renderer.depth, (l, x, y, w, h, p) => this.renderer.uploadTile(l, x, y, w, h, p));
    this.labels = new Labels(/** @type {HTMLElement} */ (root.querySelector('.labels')));
    /** @type {Listing | null} */ this.listing = null;
    this.lookahead = 1;
    this.cell = 128;
    this.fit = false;
    this.wantId = 0;
    /** @type {Map<number, string>} */ this.wantStreams = new Map();
    this.lastSeq = 0;
    this.lastWantKey = '';
    this.lastWantAt = 0;
    this.wantTimer = 0;
    this.scheduled = false;
    this.layout = computeLayout(0, 1, this.cell);
    this.dpr = Math.min(2, window.devicePixelRatio || 1);
    this.stats = { frames: 0, uploads: 0, framesReceived: 0 };
    this.scroller.addEventListener('scroll', () => this.schedule(), { passive: true });
    new ResizeObserver(() => this.relayout(true)).observe(this.scroller);
    this.canvas.addEventListener('click', (ev) => this.click(ev));
    this.canvas.addEventListener('webglcontextlost', (ev) => ev.preventDefault());
    this.canvas.addEventListener('webglcontextrestored', () => this.contextRestored());
  }

  /**
   * Show a new listing from the top.
   * @param {Listing} listing
   * @param {(fitCell: number) => {cell: number, fit: boolean}} size chooses the cell size given the fit-all size
   */
  setListing(listing, size) {
    this.listing = listing;
    this.cache.reset(listing.names.length, listing.nContainers);
    this.labels.invalidate();
    this.lastWantKey = '';
    const chosen = size(this.fitCell());
    this.cell = Math.max(2, Math.min(MAX_CELL, chosen.cell));
    this.fit = chosen.fit;
    this.relayout(false);
    this.scroller.scrollTop = 0;
    this.schedule();
  }

  /**
   * Switch to a new generation of the current listing, keeping every tile whose item is still there (matched
   * by name and kind) and the item at the viewport centre in place.
   * @param {Listing} listing
   */
  updateListing(listing) {
    const old = this.listing;
    if (!old || old.loc !== listing.loc) return;
    const [anchor, anchorY] = this.scroller.scrollTop > 0 ? this.captureAnchor() : [-1, 0];
    const newToOld = matchByName(old, listing);
    this.cache.remap(newToOld, listing.names.length, listing.nContainers);
    this.labels.invalidate();
    this.listing = listing;
    this.lastWantKey = '';
    this.relayout(false);
    if (anchor >= 0) this.restoreAnchor(newToOld.indexOf(anchor), anchorY);
    this.schedule();
  }

  /**
   * The item at the viewport centre and its y offset from the viewport top, for keeping it in place.
   * @returns {[number, number]}
   */
  captureAnchor() {
    const L = this.layout, width = this.scroller.clientWidth, height = this.scroller.clientHeight;
    if (!L.n) return [-1, 0];
    const top = contentTop(L, this.scroller.scrollTop, height);
    const item = itemNear(L, width / 2, top + height / 2);
    return [item, L.gap + Math.floor(item / L.cols) * L.pitchY + L.cell / 2 - top];
  }

  /**
   * Scroll so that `item` sits `y` pixels below the viewport top (no-op for -1).
   * @param {number} item
   * @param {number} y
   */
  restoreAnchor(item, y) {
    if (item < 0) return;
    const L = this.layout, height = this.scroller.clientHeight;
    this.scroller.scrollTop = scrollTopFor(L, L.gap + Math.floor(item / L.cols) * L.pitchY + L.cell / 2 - y, height);
  }

  /**
   * Stop the grid scrolling (while the viewer covers it), so it is where the user left it afterwards.
   * @param {boolean} frozen
   */
  setFrozen(frozen) {
    this.scroller.style.overflowY = frozen ? 'hidden' : '';
  }

  /** Forget failed tiles, ask for every container's previews again and for everything missing (re-check). */
  recheck() {
    this.cache.clearBroken();
    this.cache.resetCounts();
    this.resendWant();
  }

  /** @param {number} lookahead look-ahead screens announced by the server */
  setLookahead(lookahead) {
    this.lookahead = lookahead;
    this.lastWantKey = '';
    this.schedule();
  }

  /**
   * Set the cell size (CSS px), or fit the whole listing on screen when `fit` is true.
   * @param {number} cell
   * @param {boolean} [fit]
   */
  setCell(cell, fit = false) {
    this.cell = Math.max(2, Math.min(MAX_CELL, cell));
    this.fit = fit;
    this.relayout(true);
  }

  /** @returns {number} the cell size at which everything fits on screen */
  fitCell() {
    const n = this.listing ? this.listing.names.length : 0;
    return fitAllCell(n, this.scroller.clientWidth, this.scroller.clientHeight);
  }

  /**
   * Recompute the layout, optionally keeping the item at the viewport centre in place.
   * @param {boolean} anchor
   */
  relayout(anchor) {
    const n = this.listing ? this.listing.names.length : 0;
    const width = this.scroller.clientWidth, height = this.scroller.clientHeight;
    const [item, y] = anchor ? this.captureAnchor() : [-1, 0];
    const cell = this.fit ? fitAllCell(n, width, height) : this.cell;
    this.layout = computeLayout(n, width, cell);
    this.spacer.style.height = `${Math.max(0, scrollHeight(this.layout, height) - height)}px`;
    this.restoreAnchor(item, y);
    this.schedule();
  }

  schedule() {
    if (this.scheduled) return;
    this.scheduled = true;
    requestAnimationFrame(() => {
      this.scheduled = false;
      this.frame();
    });
  }

  frame() {
    const L = this.layout, listing = this.listing;
    const width = this.scroller.clientWidth, height = this.scroller.clientHeight;
    if (!listing) {
      this.renderer.draw({ cssWidth: width, cssHeight: height, dpr: this.dpr, layout: L, topRow: 0, topOffset: 0,
        images: [0, 0], containers: [0, 0] });
      return;
    }
    const top = contentTop(L, this.scroller.scrollTop, height);
    const [v0, v1] = visibleRange(L, top, height);
    const tier = tierFor(L.cell, this.dpr);
    this.cache.setTarget(tier);
    const [w0, w1] = wantWindow(L.n, L.cols, [v0, v1], this.lookahead);
    this.cache.setView(v0, v1, w0, w1);
    this.stats.uploads += this.cache.process(UPLOAD_BUDGET_MS, (v0 + v1) >> 1, w0, w1);
    const rows = this.cache.takeDirtyRows();
    if (rows) this.renderer.uploadData(this.cache.data, this.cache.dataRows, rows[0], rows[1]);
    if (this.cache.layersChanged) {
      this.renderer.setLayerTiers(this.cache.layerTier);
      this.cache.layersChanged = false;
    }
    const topRow = Math.max(0, Math.floor(top / L.pitchY));
    const nc = listing.nContainers;
    this.renderer.draw({
      cssWidth: width, cssHeight: height, dpr: this.dpr, layout: L, topRow, topOffset: topRow * L.pitchY - top,
      images: [Math.max(v0, nc), v1], containers: [v0, Math.min(v1, nc)], n: L.n,
    });
    this.cache.markDrawn(v0, v1);
    this.labels.update(L, top, v0, v1, listing.names);
    this.stats.frames++;
    this.maybeSendWant(tier, v0, v1, w0, w1);
    if (this.cache.pending.length) this.schedule();
  }

  /**
   * Send a want when the view changed (throttled), listing every missing image in the window.
   * @param {number} tier
   * @param {number} v0
   * @param {number} v1
   * @param {number} w0
   * @param {number} w1
   */
  maybeSendWant(tier, v0, v1, w0, w1) {
    const listing = /** @type {Listing} */ (this.listing);
    const stream = `${listing.loc}/${listing.gen}/${tier}/${this.layout.cols}`;
    const key = `${stream}/${v0}/${v1}`;
    if (key === this.lastWantKey) return;
    const now = performance.now();
    // Scrolling sends at most one want per interval; a new folder, tier or column count goes out at once.
    if (now - this.lastWantAt < WANT_INTERVAL_MS && this.lastWantKey.startsWith(`${stream}/`)) {
      if (!this.wantTimer) {
        this.wantTimer = window.setTimeout(() => { this.wantTimer = 0; this.schedule(); }, WANT_INTERVAL_MS);
      }
      return;
    }
    this.lastWantKey = key;
    this.lastWantAt = now;
    const bits = new Uint8Array(Math.ceil((w1 - w0) / 8));
    for (let i = w0; i < w1; i++) {
      const kind = listing.kinds[i];
      if (kind !== 'n' && !this.cache.has(i, tier)) bits[(i - w0) >> 3] |= 1 << ((i - w0) & 7);
    }
    let bin = '';
    for (let k = 0; k < bits.length; k += 0x8000) bin += String.fromCharCode.apply(null, Array.from(bits.subarray(k, k + 0x8000)));
    const id = ++this.wantId;
    this.wantStreams.set(id, `${listing.loc}/${listing.gen}`);
    if (this.wantStreams.size > 64) this.wantStreams.delete(/** @type {number} */ (this.wantStreams.keys().next().value));
    this.channel.send({ t: 'want', id, loc: listing.loc, gen: listing.gen, tier, cols: this.layout.cols,
      visible: [v0, v1], window: [w0, w1], missing: btoa(bin), seq: this.lastSeq });
  }

  /** Force the next frame to send a want (e.g. after reconnecting). */
  resendWant() {
    this.lastWantKey = '';
    this.schedule();
  }

  /**
   * Accept a tiles frame. Frames for another location or generation are acknowledged immediately.
   * @param {Frame} frame
   * @param {number} bytes
   */
  receive(frame, bytes) {
    this.stats.framesReceived++;
    const listing = this.listing;
    this.lastSeq = Math.max(this.lastSeq, frame.seq);
    if (!listing || this.wantStreams.get(frame.wantId) !== `${listing.loc}/${listing.gen}`) {
      this.channel.ack(bytes);
      return;
    }
    const ref = { bytes, remaining: frame.records.length, ack: (/** @type {number} */ b) => this.channel.ack(b) };
    for (const r of frame.records) {
      if (r.kind === REC_PIXELS || r.kind === REC_ERROR) {
        this.cache.enqueue({ index: this.cache.virtual(r.index, r.sub), tier: frame.tier, w: r.w, h: r.h,
          pixels: r.kind === REC_PIXELS ? r.data : null, frame: ref });
        continue;
      }
      if (r.kind === REC_INVALIDATE) {
        this.cache.invalidate(r.index);
        this.lastWantKey = '';
      } else if (r.kind === REC_COUNT) {
        this.cache.setCount(r.index, r.w);
      }
      ref.remaining--;
    }
    if (ref.remaining === 0) this.channel.ack(bytes);
    this.schedule();
  }

  /** @param {MouseEvent} ev */
  click(ev) {
    const rect = this.canvas.getBoundingClientRect();
    const height = this.scroller.clientHeight;
    const top = contentTop(this.layout, this.scroller.scrollTop, height);
    const index = itemAt(this.layout, ev.clientX - rect.left, top + ev.clientY - rect.top);
    if (index >= 0) this.callbacks.onOpen(index);
  }

  contextRestored() {
    this.renderer.init();
    this.cache.depth = this.renderer.depth;
    this.cache.reset(this.listing ? this.listing.names.length : 0, this.listing ? this.listing.nContainers : 0);
    this.resendWant();
  }

  /** @returns {object} counters for tests */
  debugStats() {
    const L = this.layout, height = this.scroller.clientHeight;
    const top = contentTop(L, this.scroller.scrollTop, height);
    const [v0, v1] = visibleRange(L, top, height);
    const tier = tierFor(L.cell, this.dpr);
    let textured = 0, atTarget = 0, images = 0;
    const kinds = this.listing ? this.listing.kinds : '';
    for (let i = v0; i < v1; i++) {
      if (kinds.charCodeAt(i) !== 105) continue;
      images++;
      if (this.cache.data[i * 4] !== 0xffff) textured++;
      if (this.cache.has(i, tier)) atTarget++;
    }
    let previews = 0, containers = 0;
    for (let i = v0; i < Math.min(v1, this.listing ? this.listing.nContainers : 0); i++) {
      if (kinds[i] === 'n') continue;
      containers++;
      if (this.cache.has(i, tier)) previews++;
    }
    return { ...this.stats, visible: [v0, v1], images, textured, atTarget, containers, previews, cell: L.cell,
      cols: L.cols, tier, cache: this.cache.stats() };
  }
}
