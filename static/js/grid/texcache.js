// @ts-check
/**
 * GPU tile bookkeeping, independent of WebGL (the uploader is injected).
 *
 * One TEXTURE_2D_ARRAY of ATLAS x ATLAS layers; each layer holds square slots of a single tier. For every item
 * and tier we remember which slot (if any) holds its tile, and keep a per-item data mirror that the shader
 * reads: the best resident tile for the current target tier (layer, slot, width, height).
 *
 * Items are *virtual*: 0..n-1 are the listing's items, and the up-to-4 preview children of container c
 * (containers come first in a listing) are n + 4c + 0..3. Window checks map children to their container.
 */
import { TIERS } from './layout.js';

export const ATLAS = 2048;
export const DATA_WIDTH = 1024;
/** Tier of the quick EXIF previews shown while full-quality tiles of a larger target tier are made. */
export const PREVIEW_TIER = 64;
export const NONE = 0xffff;
export const BROKEN = 0xfffe;

/**
 * @typedef {{index: number, tier: number, w: number, h: number, pixels: Uint8Array | null, frame: FrameRef}} PendingTile
 * @typedef {{bytes: number, remaining: number, ack: (bytes: number) => void}} FrameRef
 * @typedef {(layer: number, x: number, y: number, w: number, h: number, pixels: Uint8Array) => void} Uploader
 */

export class TexCache {
  /**
   * @param {number} depth number of texture-array layers available
   * @param {Uploader} upload copies pixels into the texture array
   */
  constructor(depth, upload) {
    this.depth = depth;
    this.upload = upload;
    this.target = 64;
    this.frameNo = 0;
    this.reset(0);
  }

  /**
   * Forget everything (new listing, or the WebGL context was lost).
   * @param {number} n number of items in the listing
   */
  reset(n, nContainers = 0) {
    for (const tile of this.pending || []) this.settle(tile);
    this.n = n;
    this.nContainers = nContainers;
    this.total = n + 4 * nContainers;
    this.childCount = new Int8Array(nContainers).fill(-1);
    this.layerTier = new Int16Array(this.depth).fill(-1);
    /** @type {(Int32Array | null)[]} */ this.freeStack = new Array(this.depth).fill(null);
    this.freeTop = new Int32Array(this.depth);
    /** @type {(Int32Array | null)[]} */ this.slotOwner = new Array(this.depth).fill(null);
    /** @type {(Uint16Array | null)[]} */ this.slotW = new Array(this.depth).fill(null);
    /** @type {(Uint16Array | null)[]} */ this.slotH = new Array(this.depth).fill(null);
    this.layerDrawn = new Float64Array(this.depth).fill(-1);
    this.itemSlot = TIERS.map(() => new Int32Array(this.total).fill(-1));
    this.broken = new Uint8Array(this.total);
    this.dataRows = Math.max(1, Math.ceil(this.total / DATA_WIDTH));
    this.data = new Uint16Array(DATA_WIDTH * this.dataRows * 4);
    for (let i = 0; i < this.data.length; i += 4) this.data[i] = NONE;
    this.dirtyMin = 0;
    this.dirtyMax = this.dataRows - 1;
    this.layersChanged = true;
    /** @type {PendingTile[]} */ this.pending = [];
    this.pendingMark = TIERS.map(() => new Uint8Array(this.total));
    this.orderedFor = NaN;
  }

  /**
   * Change the tier the grid wants; every item's best tile is re-chosen.
   * @param {number} tier
   */
  setTarget(tier) {
    if (tier === this.target) return;
    this.target = tier;
    for (let i = 0; i < this.total; i++) this.refresh(i);
  }

  /**
   * Whether item `index` needs nothing more at `tier` (resident, or known broken).
   * @param {number} index
   * @param {number} tier
   * @returns {boolean}
   */
  has(index, tier) {
    if (index < this.nContainers) {
      const count = this.childCount[index];
      if (count < 0) return false;
      const child = TIERS[Math.max(0, TIERS.indexOf(tier) - 1)];
      for (let s = 0; s < count; s++) if (!this.holds(this.n + 4 * index + s, child)) return false;
      return true;
    }
    return this.holds(index, tier);
  }

  /**
   * Whether virtual item `v` needs nothing more at `tier` (resident, queued for upload, or known broken).
   * @param {number} v
   * @param {number} tier
   * @returns {boolean}
   */
  holds(v, tier) {
    const t = TIERS.indexOf(tier);
    return this.broken[v] === 1 || this.itemSlot[t][v] >= 0 || this.pendingMark[t][v] === 1;
  }

  /**
   * Virtual item of `index` (sub 0) or of a container's preview child (sub 1-4).
   * @param {number} index
   * @param {number} sub
   * @returns {number}
   */
  virtual(index, sub) {
    return sub === 0 ? index : this.n + 4 * index + sub - 1;
  }

  /**
   * The listing item a virtual item belongs to.
   * @param {number} v
   * @returns {number}
   */
  owner(v) {
    return v < this.n ? v : (v - this.n) >> 2;
  }

  /**
   * Record how many preview children container `index` has; children past `count` (left from an earlier, longer
   * choice) are dropped.
   * @param {number} index
   * @param {number} count
   */
  setCount(index, count) {
    if (index >= this.nContainers) return;
    this.childCount[index] = count;
    for (let s = count; s < 4; s++) this.forget(this.n + 4 * index + s);
  }

  /** Make every container's children count as unknown so they are asked for again; drawn children stay. */
  resetCounts() {
    this.childCount.fill(-1);
  }

  /**
   * Queue a received tile for upload. `pixels` null marks the item broken.
   * @param {PendingTile} tile
   */
  enqueue(tile) {
    const t = TIERS.indexOf(tile.tier);
    // A preview child keeps one tier, so its newest arrival replaces any older queued tile (uploads run
    // nearest-first, which would otherwise place the older one last).
    if (tile.index >= this.n && tile.index < this.total) this.dropPending(tile.index);
    if (t >= 0 && tile.index < this.total) this.pendingMark[t][tile.index] = 1;
    this.pending.push(tile);
    this.orderedFor = NaN;
  }

  /**
   * Finish with a queued tile (uploaded or dropped): clear its pending mark and ack its frame when complete.
   * @param {PendingTile} tile
   */
  settle(tile) {
    const t = TIERS.indexOf(tile.tier);
    if (t >= 0 && tile.index < this.total) this.pendingMark[t][tile.index] = 0;
    if (--tile.frame.remaining === 0) tile.frame.ack(tile.frame.bytes);
  }

  /**
   * Upload queued tiles nearest the viewport first, within `budgetMs`; drop ones outside `[win0, win1)`.
   * @param {number} budgetMs
   * @param {number} center item index at the viewport centre
   * @param {number} win0
   * @param {number} win1
   * @returns {number} tiles uploaded
   */
  process(budgetMs, center, win0, win1) {
    if (!this.pending.length) return 0;
    if (this.orderedFor !== center) {
      this.pending.sort((a, b) => Math.abs(this.owner(b.index) - center) - Math.abs(this.owner(a.index) - center));
      this.orderedFor = center;
    }
    const deadline = performance.now() + budgetMs;
    let done = 0;
    while (this.pending.length) {
      if ((done & 15) === 15 && performance.now() > deadline) break;
      const tile = /** @type {PendingTile} */ (this.pending.pop());
      this.settle(tile);
      const owner = this.owner(tile.index);
      if (tile.index < this.total && owner >= win0 && owner < win1) {
        if (tile.pixels === null) {
          this.broken[tile.index] = 1;
          this.refresh(tile.index);
        } else {
          this.place(tile);
        }
        done++;
      }
    }
    return done;
  }

  /**
   * Record which layers the visible items are drawn from (protects them from eviction).
   * @param {number} first
   * @param {number} end
   */
  markDrawn(first, end) {
    this.frameNo++;
    const data = this.data;
    const mark = (/** @type {number} */ v) => {
      const layer = data[v * 4];
      if (layer < this.depth) this.layerDrawn[layer] = this.frameNo;
    };
    for (let i = first; i < end; i++) mark(i);
    for (let c = first; c < Math.min(end, this.nContainers); c++) for (let s = 0; s < 4; s++) mark(this.n + 4 * c + s);
  }

  /** @param {PendingTile} tile */
  place(tile) {
    const t = TIERS.indexOf(tile.tier);
    if (t < 0 || !tile.pixels) return;
    const old = this.itemSlot[t][tile.index];
    const ref = old >= 0 ? old : this.alloc(tile.tier);
    if (ref < 0) return;
    const layer = ref >>> 16, slot = ref & 0xffff;
    const per = ATLAS / tile.tier;
    this.upload(layer, (slot % per) * tile.tier, Math.floor(slot / per) * tile.tier, tile.w, tile.h, tile.pixels);
    /** @type {Int32Array} */ (this.slotOwner[layer])[slot] = tile.index;
    /** @type {Uint16Array} */ (this.slotW[layer])[slot] = tile.w;
    /** @type {Uint16Array} */ (this.slotH[layer])[slot] = tile.h;
    this.itemSlot[t][tile.index] = ref;
    if (tile.index >= this.n) {
      // A preview child keeps one tier: an older choice at another tier must not outrank it in refresh().
      for (let k = 0; k < TIERS.length; k++) if (k !== t) this.freeSlot(k, tile.index);
    } else if (tile.tier === this.target && this.target > PREVIEW_TIER) {
      this.freeSlot(TIERS.indexOf(PREVIEW_TIER), tile.index);
    }
    this.refresh(tile.index);
  }

  /**
   * Allocate a slot of `tier`; returns (layer << 16 | slot) or -1. Only target-tier tiles may evict other
   * tiers; tiles of other tiers (e.g. previews) only reuse their own tier's slots outside the window.
   * @param {number} tier
   * @returns {number}
   */
  alloc(tier) {
    for (let attempt = 0; attempt < 4; attempt++) {
      for (let l = 0; l < this.depth; l++) {
        if (this.layerTier[l] === tier && this.freeTop[l] > 0) {
          return (l << 16) | /** @type {Int32Array} */ (this.freeStack[l])[--this.freeTop[l]];
        }
      }
      for (let l = 0; l < this.depth; l++) {
        if (this.layerTier[l] === -1) {
          this.initLayer(l, tier);
          return (l << 16) | /** @type {Int32Array} */ (this.freeStack[l])[--this.freeTop[l]];
        }
      }
      if (tier !== this.target) {
        if (attempt === 0 && this.evictOutside(tier)) continue;
        break;
      }
      if (attempt === 0 && this.evictLayer(tier, true)) continue;
      if (attempt <= 1 && this.evictOutside(tier)) continue;
      if (attempt <= 2 && this.evictLayer(tier, false)) continue;
      break;
    }
    return -1;
  }

  /**
   * Free the slot item `index` holds at tier position `t`, if any (the caller refreshes the item).
   * @param {number} t index into TIERS
   * @param {number} index
   */
  freeSlot(t, index) {
    const ref = this.itemSlot[t][index];
    if (ref < 0) return;
    const layer = ref >>> 16, slot = ref & 0xffff;
    /** @type {Int32Array} */ (this.slotOwner[layer])[slot] = -1;
    /** @type {Int32Array} */ (this.freeStack[layer])[this.freeTop[layer]++] = slot;
    this.itemSlot[t][index] = -1;
  }

  /**
   * @param {number} l
   * @param {number} tier
   */
  initLayer(l, tier) {
    const slots = (ATLAS / tier) ** 2;
    const stack = new Int32Array(slots);
    for (let s = 0; s < slots; s++) stack[s] = slots - 1 - s;
    this.freeStack[l] = stack;
    this.freeTop[l] = slots;
    this.slotOwner[l] = new Int32Array(slots).fill(-1);
    this.slotW[l] = new Uint16Array(slots);
    this.slotH[l] = new Uint16Array(slots);
    this.layerTier[l] = tier;
    this.layersChanged = true;
  }

  /**
   * Free the least recently drawn whole layer of a tier other than `tier`.
   * @param {number} tier
   * @param {boolean} onlyUndrawn skip layers drawn in the latest frame
   * @returns {boolean}
   */
  evictLayer(tier, onlyUndrawn) {
    let best = -1;
    const reserved = this.target > PREVIEW_TIER ? this.layerTier.indexOf(PREVIEW_TIER) : -1;
    for (let l = 0; l < this.depth; l++) {
      if (this.layerTier[l] < 0 || this.layerTier[l] === tier || l === reserved) continue;
      if (onlyUndrawn && this.layerDrawn[l] >= this.frameNo) continue;
      if (best < 0 || this.layerDrawn[l] < this.layerDrawn[best]) best = l;
    }
    if (best < 0) return false;
    const t = TIERS.indexOf(this.layerTier[best]);
    const owners = /** @type {Int32Array} */ (this.slotOwner[best]);
    for (let s = 0; s < owners.length; s++) {
      const item = owners[s];
      if (item >= 0) {
        this.itemSlot[t][item] = -1;
        this.refresh(item);
      }
    }
    this.layerTier[best] = -1;
    this.freeStack[best] = this.slotOwner[best] = this.slotW[best] = this.slotH[best] = null;
    this.layersChanged = true;
    return true;
  }

  /**
   * Free slots of `tier` whose items are outside the current window (never visible ones).
   * @param {number} tier
   * @returns {boolean}
   */
  evictOutside(tier) {
    const t = TIERS.indexOf(tier);
    let freed = false;
    for (let l = 0; l < this.depth; l++) {
      if (this.layerTier[l] !== tier) continue;
      const owners = /** @type {Int32Array} */ (this.slotOwner[l]);
      const stack = /** @type {Int32Array} */ (this.freeStack[l]);
      for (let s = 0; s < owners.length; s++) {
        const item = owners[s];
        if (item < 0) continue;
        const owner = this.owner(item);
        if (owner >= this.win0 && owner < this.win1) continue;
        owners[s] = -1;
        this.itemSlot[t][item] = -1;
        stack[this.freeTop[l]++] = s;
        this.refresh(item);
        freed = true;
      }
    }
    return freed;
  }

  /**
   * Tell the cache what is on screen and what the server may still send, once per frame.
   * @param {number} visFirst
   * @param {number} visEnd
   * @param {number} win0
   * @param {number} win1
   */
  setView(visFirst, visEnd, win0, win1) {
    this.visFirst = visFirst;
    this.visEnd = visEnd;
    this.win0 = win0;
    this.win1 = win1;
  }

  /**
   * Drop every tier held for `index` (its file changed).
   * @param {number} index
   */
  invalidate(index) {
    if (index < this.n) this.forget(index);
  }

  /**
   * Drop every tier, the broken mark and the queued uploads of virtual item `v`.
   * @param {number} v
   */
  forget(v) {
    for (let t = 0; t < TIERS.length; t++) this.freeSlot(t, v);
    this.dropPending(v);
    this.broken[v] = 0;
    this.refresh(v);
  }

  /**
   * Drop (and acknowledge) the queued uploads of virtual item `v`.
   * @param {number} v
   */
  dropPending(v) {
    if (!this.pendingMark.some((marks) => marks[v])) return;
    this.pending = this.pending.filter((tile) => {
      if (tile.index !== v) return true;
      this.settle(tile);
      return false;
    });
  }

  /**
   * Re-choose the tile drawn for `index`: the target tier, else the nearest larger, else the nearest smaller.
   * @param {number} index
   */
  refresh(index) {
    const d = this.data, o = index * 4;
    let ref = -1;
    if (this.broken[index]) {
      d[o] = BROKEN; d[o + 1] = 0; d[o + 2] = 0; d[o + 3] = 0;
    } else {
      const ti = TIERS.indexOf(this.target);
      for (let k = 0; k < TIERS.length && ref < 0; k++) {
        for (const t of [ti + k, ti - k]) {
          if (k === 0 && t !== ti) continue;
          if (t >= 0 && t < TIERS.length && this.itemSlot[t][index] >= 0) {
            ref = this.itemSlot[t][index];
            break;
          }
        }
      }
      if (ref < 0) {
        d[o] = NONE; d[o + 1] = 0; d[o + 2] = 0; d[o + 3] = 0;
      } else {
        const layer = ref >>> 16, slot = ref & 0xffff;
        d[o] = layer; d[o + 1] = slot;
        d[o + 2] = /** @type {Uint16Array} */ (this.slotW[layer])[slot];
        d[o + 3] = /** @type {Uint16Array} */ (this.slotH[layer])[slot];
      }
    }
    const row = Math.floor(index / DATA_WIDTH);
    if (row < this.dirtyMin) this.dirtyMin = row;
    if (row > this.dirtyMax) this.dirtyMax = row;
  }

  /** Forget which items failed, so they are requested again (the user asked to re-check). */
  clearBroken() {
    for (let i = 0; i < this.total; i++) {
      if (this.broken[i]) {
        this.broken[i] = 0;
        this.refresh(i);
      }
    }
  }

  /**
   * Re-index everything after the listing changed: item `i` of the new listing was item `newToOld[i]`
   * (-1 if new); preview children move with their container. Tiles of items that disappeared are freed;
   * queued uploads are dropped (and acked).
   * @param {Int32Array} newToOld
   * @param {number} n new item count
   * @param {number} nContainers new container count
   */
  remap(newToOld, n, nContainers) {
    for (const tile of this.pending) this.settle(tile);
    const oldN = this.n, oldContainers = this.nContainers, total = n + 4 * nContainers;
    const virtualMap = new Int32Array(total).fill(-1);
    for (let i = 0; i < n; i++) virtualMap[i] = newToOld[i];
    for (let c = 0; c < nContainers; c++) {
      const was = newToOld[c];
      if (was >= 0 && was < oldContainers) for (let s = 0; s < 4; s++) virtualMap[n + 4 * c + s] = oldN + 4 * was + s;
    }
    const oldToNew = new Int32Array(this.total).fill(-1);
    for (let v = 0; v < total; v++) if (virtualMap[v] >= 0) oldToNew[virtualMap[v]] = v;
    for (let l = 0; l < this.depth; l++) {
      const owners = this.slotOwner[l];
      if (!owners) continue;
      const stack = /** @type {Int32Array} */ (this.freeStack[l]);
      for (let s = 0; s < owners.length; s++) {
        if (owners[s] < 0) continue;
        const moved = oldToNew[owners[s]];
        if (moved < 0) stack[this.freeTop[l]++] = s;
        owners[s] = moved;
      }
    }
    const remapArray = (/** @type {Int32Array | Uint8Array} */ old, /** @type {Int32Array | Uint8Array} */ fresh) => {
      for (let v = 0; v < total; v++) if (virtualMap[v] >= 0) fresh[v] = old[virtualMap[v]];
      return fresh;
    };
    this.itemSlot = this.itemSlot.map((old) => remapArray(old, new Int32Array(total).fill(-1)));
    this.broken = /** @type {Uint8Array} */ (remapArray(this.broken, new Uint8Array(total)));
    const counts = new Int8Array(nContainers).fill(-1);
    for (let c = 0; c < nContainers; c++) if (newToOld[c] >= 0 && newToOld[c] < oldContainers) counts[c] = this.childCount[newToOld[c]];
    this.childCount = counts;
    this.n = n;
    this.nContainers = nContainers;
    this.total = total;
    this.pending = [];
    this.pendingMark = TIERS.map(() => new Uint8Array(total));
    this.orderedFor = NaN;
    this.dataRows = Math.max(1, Math.ceil(total / DATA_WIDTH));
    this.data = new Uint16Array(DATA_WIDTH * this.dataRows * 4);
    for (let v = 0; v < total; v++) this.refresh(v);
    for (let v = total; v < DATA_WIDTH * this.dataRows; v++) this.data[v * 4] = NONE;
    this.dirtyMin = 0;
    this.dirtyMax = this.dataRows - 1;
  }

  /** @returns {[number, number] | null} dirty data rows [first, last], cleared */
  takeDirtyRows() {
    if (this.dirtyMin > this.dirtyMax) return null;
    const rows = /** @type {[number, number]} */ ([this.dirtyMin, this.dirtyMax]);
    this.dirtyMin = Infinity;
    this.dirtyMax = -1;
    return rows;
  }

  /** @returns {{layers: number, pending: number, byTier: Record<number, number>}} */
  stats() {
    /** @type {Record<number, number>} */ const byTier = {};
    for (let l = 0; l < this.depth; l++) if (this.layerTier[l] >= 0) byTier[this.layerTier[l]] = (byTier[this.layerTier[l]] || 0) + 1;
    return { layers: Object.values(byTier).reduce((a, b) => a + b, 0), pending: this.pending.length, byTier };
  }
}
