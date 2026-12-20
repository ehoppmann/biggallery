// @ts-check
/**
 * Pure grid geometry: fixed square cells in rows, optional name labels, scroll mapping and tier choice.
 * All sizes are CSS pixels unless noted. Nothing here touches the DOM or WebGL.
 */

export const TIERS = [8, 16, 32, 64, 128, 256, 512];
export const MIN_CELL = 2;
export const MAX_CELL = 256;
/** The cell size from which the grid shows names until the server announces the configured one. */
export const LABEL_MIN_CELL = 120;
export const LABEL_HEIGHT = 18;
/** Browsers cap element heights (Firefox ~17.9M px); beyond this the scrollbar maps proportionally. */
export const MAX_SCROLL_PX = 15_000_000;
/** The size slider runs from 0 (everything fits on screen) to SLIDER_MAX (MAX_CELL), logarithmically. */
export const SLIDER_MAX = 1000;
const UPSCALE_ALLOWED = 1.25;

/**
 * @typedef {object} Layout
 * @property {number} n items
 * @property {number} width viewport width
 * @property {number} cell image box side
 * @property {number} gap space between cells
 * @property {boolean} labels whether names are shown under cells
 * @property {number} cols
 * @property {number} rows
 * @property {number} pitchX horizontal distance between cell origins
 * @property {number} pitchY vertical distance between row origins
 * @property {number} left x of the first column
 * @property {number} contentHeight total height of all rows
 */

/**
 * @param {number} cell
 * @returns {number}
 */
export function gapFor(cell) {
  if (cell < 12) return 0;
  return Math.max(2, Math.round(cell * 0.06));
}

/**
 * Lay out `n` items in a viewport `width` wide at image box size `cell`.
 * @param {number} n
 * @param {number} width
 * @param {number} cell
 * @param {number} namesFrom cell size from which names are shown under the cells
 * @returns {Layout}
 */
export function computeLayout(n, width, cell, namesFrom) {
  const gap = gapFor(cell);
  const labels = cell >= namesFrom;
  const pitchX = cell + gap;
  const pitchY = cell + gap + (labels ? LABEL_HEIGHT : 0);
  const cols = Math.max(1, Math.floor((width - gap) / pitchX));
  const rows = Math.ceil(n / cols);
  const left = Math.max(gap, Math.floor((width - cols * pitchX + gap) / 2));
  return { n, width, cell, gap, labels, cols, rows, pitchX, pitchY, left, contentHeight: rows * pitchY + gap };
}

/**
 * The largest cell size (>= MIN_CELL) at which all `n` items fit in `width` x `height` without scrolling.
 * @param {number} n
 * @param {number} width
 * @param {number} height
 * @param {number} namesFrom cell size from which names are shown under the cells
 * @returns {number}
 */
export function fitAllCell(n, width, height, namesFrom) {
  if (n === 0) return MAX_CELL;
  let lo = MIN_CELL, hi = MAX_CELL;
  if (computeLayout(n, width, hi, namesFrom).contentHeight <= height) return hi;
  for (let i = 0; i < 24; i++) {
    const mid = (lo + hi) / 2;
    if (computeLayout(n, width, mid, namesFrom).contentHeight <= height) lo = mid; else hi = mid;
  }
  return lo;
}

/**
 * The cell size for size-slider position `value`, given the size `fit` at which everything fits.
 * @param {number} value 0..SLIDER_MAX
 * @param {number} fit
 * @returns {{cell: number, fit: boolean}}
 */
export function sliderToCell(value, fit) {
  if (value <= 0 || fit >= MAX_CELL) return { cell: fit, fit: true };
  if (value >= SLIDER_MAX) return { cell: MAX_CELL, fit: false };  // exactly, not a rounding error below it
  return { cell: fit * Math.pow(MAX_CELL / fit, value / SLIDER_MAX), fit: false };
}

/**
 * The slider position closest to cell size `cell` (inverse of sliderToCell; 0 when everything fits at MAX_CELL).
 * @param {number} cell
 * @param {number} fit
 * @returns {number}
 */
export function cellToSlider(cell, fit) {
  if (fit >= MAX_CELL || cell <= fit) return 0;
  return Math.min(SLIDER_MAX, Math.round(SLIDER_MAX * Math.log(cell / fit) / Math.log(MAX_CELL / fit)));
}

/**
 * Height to give the scroll spacer, capped so browsers can represent it.
 * @param {Layout} layout
 * @param {number} viewportHeight
 * @returns {number}
 */
export function scrollHeight(layout, viewportHeight) {
  return Math.min(Math.max(layout.contentHeight, viewportHeight), MAX_SCROLL_PX);
}

/**
 * Map the scroller's scrollTop to a content offset (identity unless the content exceeds the cap).
 * @param {Layout} layout
 * @param {number} scrollTop
 * @param {number} viewportHeight
 * @returns {number}
 */
export function contentTop(layout, scrollTop, viewportHeight) {
  const spacer = scrollHeight(layout, viewportHeight);
  const range = layout.contentHeight - viewportHeight;
  if (range <= 0) return 0;
  if (layout.contentHeight <= MAX_SCROLL_PX) return Math.min(scrollTop, range);
  return Math.min(range, scrollTop * range / Math.max(1, spacer - viewportHeight));
}

/**
 * Inverse of contentTop: the scrollTop that shows content offset `top`.
 * @param {Layout} layout
 * @param {number} top
 * @param {number} viewportHeight
 * @returns {number}
 */
export function scrollTopFor(layout, top, viewportHeight) {
  const spacer = scrollHeight(layout, viewportHeight);
  const range = layout.contentHeight - viewportHeight;
  if (range <= 0) return 0;
  const clamped = Math.max(0, Math.min(top, range));
  if (layout.contentHeight <= MAX_SCROLL_PX) return clamped;
  return clamped * (spacer - viewportHeight) / range;
}

/**
 * Items whose rows intersect [top, top + height).
 * @param {Layout} layout
 * @param {number} top
 * @param {number} height
 * @returns {[number, number]} [first, end)
 */
export function visibleRange(layout, top, height) {
  const firstRow = Math.max(0, Math.floor(top / layout.pitchY));
  const lastRow = Math.floor((top + height) / layout.pitchY);
  return [Math.min(layout.n, firstRow * layout.cols), Math.min(layout.n, (lastRow + 1) * layout.cols)];
}

/**
 * The row-aligned window the server will serve: visible rows plus look-ahead screens above and below.
 * Must match biggallery.session.clamp_window.
 * @param {number} n
 * @param {number} cols
 * @param {[number, number]} visible
 * @param {number} lookaheadScreens
 * @returns {[number, number]}
 */
export function wantWindow(n, cols, visible, lookaheadScreens) {
  const a = Math.max(0, Math.min(visible[0], n));
  const b = Math.max(a, Math.min(visible[1], n));
  const rows = Math.max(1, Math.ceil(b / cols) - Math.floor(a / cols));
  const extra = Math.ceil(rows * lookaheadScreens) * cols;
  return [Math.max(0, Math.floor(a / cols) * cols - extra), Math.min(n, Math.ceil(b / cols) * cols + extra)];
}

/**
 * Item index under a point, or -1.
 * @param {Layout} layout
 * @param {number} x viewport x
 * @param {number} y content y
 * @returns {number}
 */
export function itemAt(layout, x, y) {
  const col = Math.floor((x - layout.left) / layout.pitchX);
  const row = Math.floor((y - layout.gap) / layout.pitchY);
  if (col < 0 || col >= layout.cols || row < 0) return -1;
  if (x - layout.left - col * layout.pitchX > layout.cell) return -1;
  if (y - layout.gap - row * layout.pitchY > layout.pitchY - layout.gap) return -1;
  const index = row * layout.cols + col;
  return index < layout.n ? index : -1;
}

/**
 * The item nearest a point (clamped into the grid), for keeping it in place across zoom and resize.
 * @param {Layout} layout
 * @param {number} x viewport x
 * @param {number} y content y
 * @returns {number}
 */
export function itemNear(layout, x, y) {
  if (!layout.n) return -1;
  const col = Math.max(0, Math.min(layout.cols - 1, Math.floor((x - layout.left) / layout.pitchX)));
  const row = Math.max(0, Math.min(layout.rows - 1, Math.floor((y - layout.gap) / layout.pitchY)));
  return Math.min(layout.n - 1, row * layout.cols + col);
}

/**
 * The tier to request for cells `cell` CSS px wide at device pixel ratio `dpr`.
 * @param {number} cell
 * @param {number} dpr
 * @returns {number}
 */
export function tierFor(cell, dpr) {
  const need = cell * Math.min(dpr, 2) / UPSCALE_ALLOWED;
  for (const t of TIERS) if (t >= need) return t;
  return TIERS[TIERS.length - 1];
}
