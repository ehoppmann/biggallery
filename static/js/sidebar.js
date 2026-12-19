// @ts-check
/**
 * The left pane: a gdu-style drill-down list of the current folder's subfolders and archives, with a ".."
 * row to go up (not at the root). Rows are virtualised, so folders with 100k subfolders stay cheap.
 */

const ROW_HEIGHT = 28;
const OVERSCAN = 10;

/** @typedef {import('./api.js').Listing} Listing */

export class Sidebar {
  /**
   * @param {HTMLElement} root the #sidebar element
   * @param {{onOpen: (index: number) => void, onUp: () => void}} callbacks
   */
  constructor(root, callbacks) {
    this.callbacks = callbacks;
    this.scroller = /** @type {HTMLElement} */ (root.querySelector('.list-scroller'));
    this.rows = /** @type {HTMLElement} */ (root.querySelector('.list-rows'));
    /** @type {Listing | null} */ this.listing = null;
    this.hasUp = false;
    /** @type {HTMLDivElement[]} */ this.pool = [];
    this.scroller.addEventListener('scroll', () => this.render(), { passive: true });
    new ResizeObserver(() => this.render()).observe(this.scroller);
    this.rows.addEventListener('click', (ev) => {
      const row = /** @type {HTMLElement | null} */ (/** @type {HTMLElement} */ (ev.target).closest('.row'));
      if (!row) return;
      const at = Number(row.dataset.at);
      if (this.hasUp && at === 0) this.callbacks.onUp();
      else this.callbacks.onOpen(at - (this.hasUp ? 1 : 0));
    });
  }

  /** @param {Listing} listing */
  setListing(listing) {
    const sameFolder = this.listing !== null && this.listing.loc === listing.loc;
    this.listing = listing;
    this.hasUp = listing.crumbs.length > 1;
    this.rows.style.height = `${(listing.nContainers + (this.hasUp ? 1 : 0)) * ROW_HEIGHT}px`;
    if (!sameFolder) this.scroller.scrollTop = 0;
    this.render();
  }

  render() {
    const listing = this.listing;
    if (!listing) return;
    const total = listing.nContainers + (this.hasUp ? 1 : 0);
    const first = Math.max(0, Math.floor(this.scroller.scrollTop / ROW_HEIGHT) - OVERSCAN);
    const end = Math.min(total, Math.ceil((this.scroller.scrollTop + this.scroller.clientHeight) / ROW_HEIGHT) + OVERSCAN);
    while (this.pool.length < end - first) {
      const row = document.createElement('div');
      row.className = 'row';
      for (const cls of ['icon', 'name']) {
        const span = document.createElement('span');
        span.className = cls;
        row.appendChild(span);
      }
      this.rows.appendChild(row);
      this.pool.push(row);
    }
    this.pool.forEach((row, k) => {
      const at = first + k;
      if (at >= end) {
        row.style.display = 'none';
        return;
      }
      row.style.display = '';
      row.style.transform = `translateY(${at * ROW_HEIGHT}px)`;
      row.dataset.at = String(at);
      const up = this.hasUp && at === 0;
      const index = at - (this.hasUp ? 1 : 0);
      const kind = up ? 'up' : listing.kinds[index];
      row.className = `row ${kind === 'z' ? 'zip' : kind === 'n' ? 'nested' : kind === 'up' ? 'up' : 'dir'}`;
      const name = up ? '..' : listing.names[index];
      const label = /** @type {HTMLElement} */ (row.lastElementChild);
      if (label.textContent !== name) label.textContent = name;
      row.title = name;
    });
  }
}
