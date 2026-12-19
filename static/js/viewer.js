// @ts-check
/**
 * The full-size viewer: shows one original in the right pane (fit to the pane), steps through the folder's
 * images, cancels the previous image's request before loading the next, and preloads the neighbours.
 */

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
    this.img.addEventListener('error', () => { if (this.img.getAttribute('src')) onError(); });
    /** @type {Listing | null} */ this.listing = null;
    this.index = -1;
    /** @type {HTMLImageElement[]} */ this.preloads = [];
  }

  /** @returns {boolean} */
  get isOpen() {
    return !this.root.hidden;
  }

  /**
   * Show image `index` of `listing`.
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
    this.img.removeAttribute('src');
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
    this.img.removeAttribute('src');
    for (const p of this.preloads) p.removeAttribute('src');
    this.preloads = [];
    this.index = -1;
  }
}
