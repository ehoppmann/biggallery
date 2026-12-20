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
 * The zoom factor of one pinch event: deltaY is 100 * ln(scale) in both browsers. Clamped per event so a mouse
 * wheel notch with ctrl held is a moderate step.
 * @param {WheelEvent} ev
 * @returns {number}
 */
export function pinchFactor(ev) {
  const lines = ev.deltaMode === 1;  // read deltaMode first: Firefox then keeps line units as they are
  const dy = lines ? ev.deltaY * 30 : ev.deltaY;
  return Math.min(1.25, Math.max(0.75, Math.exp(-dy / 100)));
}
