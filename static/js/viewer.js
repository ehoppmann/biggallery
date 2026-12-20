// @ts-check
/**
 * The full-size viewer: shows one original in the right pane (fit to the pane), steps through the folder's
 * images, cancels the previous image's request before loading the next, and preloads the neighbours.
 *
 * Zoom: a pinch (ctrl/cmd+wheel) zooms about the pointer, from fit up to MAX_DEVICE_ZOOM device pixels per image
 * pixel; a two-finger scroll or a drag pans while zoomed; double-click toggles fit and 100% (one image pixel per
 * device pixel). The image is laid out at its displayed size and moved with a translate (docs/spikes.md, 6).
 * Until it has loaded it is shown with plain CSS fit and zoom input is ignored.
 */
import { isPinch, pinchFactor, wheelPixels } from './gestures.js';

const MAX_DEVICE_ZOOM = 4;
const dpr = () => window.devicePixelRatio || 1;

/** @typedef {import('./api.js').Listing} Listing */

/**
 * @param {Listing} listing
 * @param {number} index
 * @returns {string}
 */
export function fileUrl(listing, index) {
  return `/api/file?loc=${encodeURIComponent(listing.loc)}&gen=${encodeURIComponent(listing.gen)}&index=${index}`;
}

export class Viewer {
  /**
   * @param {HTMLElement} root the #viewer element
   * @param {() => void} onError called when the shown image cannot be loaded
   */
  constructor(root, onError) {
    this.root = root;
    this.img = /** @type {HTMLImageElement} */ (root.querySelector('img'));
    this.img.draggable = false;
    this.img.addEventListener('error', () => { if (this.img.getAttribute('src')) onError(); });
    this.img.addEventListener('load', () => this.loaded());
    /** @type {Listing | null} */ this.listing = null;
    this.index = -1;
    /** @type {HTMLImageElement[]} */ this.preloads = [];
    this.natW = 0;  // 0 until the shown image has loaded
    this.natH = 0;
    this.fitScale = 1;
    this.scale = 1;
    this.tx = 0;
    this.ty = 0;
    /** @type {{x: number, y: number, tx: number, ty: number} | null} */ this.drag = null;
    this.scheduled = false;
    root.addEventListener('wheel', (ev) => this.onWheel(ev), { passive: false });
    root.addEventListener('dblclick', (ev) => this.onDoubleClick(ev));
    root.addEventListener('pointerdown', (ev) => this.onPointerDown(ev));
    root.addEventListener('pointermove', (ev) => this.onPointerMove(ev));
    root.addEventListener('lostpointercapture', () => this.endDrag());
    new ResizeObserver(() => this.resized()).observe(root);
    // Page zoom or a display with another pixel ratio changes the zoom limits.
    const watchRatio = () => matchMedia(`(resolution: ${dpr()}dppx)`).addEventListener('change', () => {
      this.resized();
      watchRatio();
    }, { once: true });
    watchRatio();
  }

  /** @returns {boolean} */
  get isOpen() {
    return !this.root.hidden;
  }

  /**
   * Show image `index` of `listing`, fitted to the pane.
   * @param {Listing} listing
   * @param {number} index
   */
  show(listing, index) {
    const unchanged = this.isOpen && this.listing !== null && this.listing.loc === listing.loc
      && this.listing.names[this.index] === listing.names[index];
    this.listing = listing;
    this.index = index;
    this.root.hidden = false;
    if (unchanged) return;
    this.unload();
    this.img.alt = listing.names[index];
    this.img.src = fileUrl(listing, index);
    for (const p of this.preloads) p.removeAttribute('src');
    this.preloads = [this.neighbour(-1), this.neighbour(1)].filter((i) => i >= 0).map((i) => {
      const p = new Image();
      p.src = fileUrl(listing, i);
      return p;
    });
  }

  /**
   * The nearest image index in direction `step` (+1 or -1), or -1 at either end.
   * @param {number} step
   * @returns {number}
   */
  neighbour(step) {
    const listing = this.listing;
    if (!listing) return -1;
    for (let i = this.index + step; i >= 0 && i < listing.names.length; i += step) {
      if (listing.kinds[i] === 'i') return i;
    }
    return -1;
  }

  close() {
    this.root.hidden = true;
    this.unload();
    for (const p of this.preloads) p.removeAttribute('src');
    this.preloads = [];
    this.index = -1;
  }

  /** Stop showing the current image (cancelling its request) and go back to the loading state. */
  unload() {
    this.img.removeAttribute('src');
    this.img.removeAttribute('style');
    this.root.classList.add('loading');
    this.root.classList.remove('zoomed');
    this.natW = this.natH = 0;
    this.endDrag();
  }

  loaded() {
    if (!this.img.getAttribute('src') || !this.img.naturalWidth) return;
    this.natW = this.img.naturalWidth;
    this.natH = this.img.naturalHeight;
    this.root.classList.remove('loading');
    this.toFit();
  }

  /** Recompute the scale at which the image fits the pane (never above 1: small images are not enlarged). */
  refit() {
    this.fitScale = Math.min(1, this.root.clientWidth / this.natW, this.root.clientHeight / this.natH);
  }

  toFit() {
    this.refit();
    this.zoomAt(this.fitScale, 0, 0);
  }

  /** @returns {number} the largest scale (CSS px per image px) */
  maxScale() {
    return Math.max(this.fitScale, MAX_DEVICE_ZOOM / dpr());
  }

  /**
   * Zoom to `scale` (clamped to fit..max), keeping the image point under pane point (`x`, `y`) in place.
   * @param {number} scale
   * @param {number} x
   * @param {number} y
   */
  zoomAt(scale, x, y) {
    this.endDrag();
    const next = Math.max(this.fitScale, Math.min(this.maxScale(), scale));
    this.tx = x - (x - this.tx) * next / this.scale;
    this.ty = y - (y - this.ty) * next / this.scale;
    this.scale = next;
    this.clampPan();
    this.schedule();
  }

  /** Keep the image covering the pane along each axis it overflows, and centred along the others. */
  clampPan() {
    const clamp = (/** @type {number} */ t, /** @type {number} */ size, /** @type {number} */ pane) => (
      size <= pane ? (pane - size) / 2 : Math.min(0, Math.max(pane - size, t)));
    this.tx = clamp(this.tx, this.natW * this.scale, this.root.clientWidth);
    this.ty = clamp(this.ty, this.natH * this.scale, this.root.clientHeight);
  }

  /** The pane was resized or the pixel ratio changed: stay at fit if there, else keep the zoom within limits. */
  resized() {
    if (!this.natW) return;
    const atFit = this.scale <= this.fitScale;
    this.refit();
    this.zoomAt(atFit ? this.fitScale : this.scale, 0, 0);
    this.apply();  // resize callbacks run after this frame's rAF callbacks; apply now, not a frame late
  }

  schedule() {
    if (this.scheduled) return;
    this.scheduled = true;
    requestAnimationFrame(() => {
      this.scheduled = false;
      this.apply();
    });
  }

  apply() {
    if (!this.natW) return;
    const style = this.img.style;
    style.width = `${this.natW * this.scale}px`;
    style.height = `${this.natH * this.scale}px`;
    style.transform = `translate(${this.tx}px, ${this.ty}px)`;
    this.root.classList.toggle('zoomed', this.scale > this.fitScale);
  }

  /**
   * @param {MouseEvent} ev
   * @returns {[number, number]} the event's position in the pane
   */
  panePoint(ev) {
    const rect = this.root.getBoundingClientRect();
    return [ev.clientX - rect.left, ev.clientY - rect.top];
  }

  /** @param {WheelEvent} ev */
  onWheel(ev) {
    ev.preventDefault();
    if (!this.natW) return;
    if (isPinch(ev)) {
      this.zoomAt(this.scale * pinchFactor(ev), ...this.panePoint(ev));
    } else {
      const [dx, dy] = wheelPixels(ev);
      this.tx -= dx;
      this.ty -= dy;
      this.clampPan();
      this.schedule();
    }
  }

  /** @param {MouseEvent} ev */
  onDoubleClick(ev) {
    if (!this.natW) return;
    if (this.scale > this.fitScale) {
      this.toFit();
      return;
    }
    const actual = 1 / dpr();
    this.zoomAt(actual > this.fitScale ? actual : this.maxScale(), ...this.panePoint(ev));
  }

  /** @param {PointerEvent} ev */
  onPointerDown(ev) {
    if (ev.button !== 0 || !this.natW || this.scale <= this.fitScale) return;
    this.root.setPointerCapture(ev.pointerId);
    this.drag = { x: ev.clientX, y: ev.clientY, tx: this.tx, ty: this.ty };
    this.root.classList.add('dragging');
  }

  /** @param {PointerEvent} ev */
  onPointerMove(ev) {
    if (!this.drag) return;
    this.tx = this.drag.tx + ev.clientX - this.drag.x;
    this.ty = this.drag.ty + ev.clientY - this.drag.y;
    this.clampPan();
    this.schedule();
  }

  endDrag() {
    this.drag = null;
    this.root.classList.remove('dragging');
  }
}
