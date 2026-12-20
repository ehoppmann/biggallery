// @ts-check
/**
 * Trackpad pinches: Chrome and Firefox deliver them as `wheel` events with `ctrlKey` set (Cmd+wheel zooms in
 * Firefox too), and skip their own page zoom when a non-passive listener cancels the event.
 */

/**
 * @param {WheelEvent} ev
 * @returns {boolean} whether `ev` is a pinch (or a ctrl/cmd+wheel, treated the same)
 */
export function isPinch(ev) {
  return ev.ctrlKey || ev.metaKey;
}

/**
 * A wheel event's deltas in pixels (line-mode deltas, e.g. from a mouse wheel in Firefox, are ~30 px per line).
 * @param {WheelEvent} ev
 * @returns {[number, number]} [dx, dy]
 */
export function wheelPixels(ev) {
  const k = ev.deltaMode === 1 ? 30 : 1;  // read deltaMode first: Firefox then keeps line units as they are
  return [ev.deltaX * k, ev.deltaY * k];
}

/**
 * The zoom factor of one pinch event: deltaY is 100 * ln(scale) in both browsers. Clamped per event so a mouse
 * wheel notch with ctrl held is a moderate step.
 * @param {WheelEvent} ev
 * @returns {number}
 */
export function pinchFactor(ev) {
  return Math.min(1.25, Math.max(0.75, Math.exp(-wheelPixels(ev)[1] / 100)));
}
