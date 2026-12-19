// @ts-check
/** Pooled DOM name labels drawn under visible cells (text via textContent only: names are untrusted). */
import { LABEL_HEIGHT } from './layout.js';

export class Labels {
  /** @param {HTMLElement} layer */
  constructor(layer) {
    this.layer = layer;
    /** @type {HTMLDivElement[]} */ this.pool = [];
    /** @type {number[]} */ this.shown = [];
  }

  /**
   * Position labels for items [first, end).
   * @param {import('./layout.js').Layout} L
   * @param {number} top content y at the viewport top
   * @param {number} first
   * @param {number} end
   * @param {string[]} names
   */
  update(L, top, first, end, names) {
    if (!L.labels) end = first;
    const count = Math.max(0, end - first);
    while (this.pool.length < count) {
      const el = document.createElement('div');
      el.className = 'label';
      this.layer.appendChild(el);
      this.pool.push(el);
      this.shown.push(-1);
    }
    for (let k = 0; k < this.pool.length; k++) {
      const el = this.pool[k];
      if (k >= count) {
        if (this.shown[k] !== -1) { el.style.display = 'none'; this.shown[k] = -1; }
        continue;
      }
      const index = first + k;
      if (this.shown[k] !== index) {
        if (this.shown[k] === -1) el.style.display = '';
        el.textContent = names[index];
        el.title = names[index];
        this.shown[k] = index;
      }
      const row = Math.floor(index / L.cols), col = index - row * L.cols;
      const x = L.left + col * L.pitchX, y = L.gap + row * L.pitchY + L.cell - top + 2;
      el.style.transform = `translate(${x}px, ${y}px)`;
      el.style.width = `${L.cell}px`;
      el.style.height = `${LABEL_HEIGHT}px`;
    }
  }
}
