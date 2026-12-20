// @ts-check
/** Server access: listings over HTTP, tiles and notifications over one WebSocket. */

export const PROTOCOL_VERSION = 1;
export const REC_PIXELS = 0, REC_ERROR = 1, REC_COUNT = 2, REC_INVALIDATE = 3;
const HEADER = 14, RECORD = 14;

/**
 * @typedef {{loc: string, gen: string, crumbs: [string, string][], names: string[], kinds: string, nContainers: number}} Listing
 * @typedef {{index: number, sub: number, kind: number, w: number, h: number, data: Uint8Array}} FrameRecord
 * @typedef {{wantId: number, seq: number, tier: number, records: FrameRecord[]}} Frame
 */

export class HttpError extends Error {
  /** @param {number} status */
  constructor(status) {
    super(`HTTP ${status}`);
    this.status = status;
  }
}

/**
 * The URL of image `index`'s original file.
 * @param {Listing} listing
 * @param {number} index
 * @returns {string}
 */
export function fileUrl(listing, index) {
  return `/api/file?loc=${encodeURIComponent(listing.loc)}&gen=${encodeURIComponent(listing.gen)}&index=${index}`;
}

/**
 * @param {string} loc location id or 'root'
 * @returns {Promise<Listing>}
 */
export async function fetchListing(loc) {
  const resp = await fetch(`/api/list?loc=${encodeURIComponent(loc)}`);
  if (!resp.ok) throw new HttpError(resp.status);
  const body = await resp.json();
  const names = new Array(body.entries.length);
  let kinds = '', nContainers = 0;
  for (let i = 0; i < body.entries.length; i++) {
    names[i] = body.entries[i][0];
    const k = body.entries[i][1];
    kinds += k;
    if (k !== 'i') nContainers = i + 1;
  }
  return { loc: body.loc, gen: body.gen, crumbs: body.crumbs, names, kinds, nContainers };
}

/**
 * @param {string} loc
 * @param {string} gen
 * @param {number} index
 * @returns {Promise<string>} child location id
 */
export async function openChild(loc, gen, index) {
  const resp = await fetch(`/api/open?loc=${encodeURIComponent(loc)}&gen=${encodeURIComponent(gen)}&index=${index}`);
  if (!resp.ok) throw new HttpError(resp.status);
  return (await resp.json()).loc;
}

/**
 * Ask the server to re-check a folder: forget cached errors, rescan, re-validate cached tiles.
 * @param {string} loc
 * @param {string} gen
 */
export async function recheck(loc, gen) {
  const resp = await fetch(`/api/recheck?loc=${encodeURIComponent(loc)}&gen=${encodeURIComponent(gen)}`,
    { method: 'POST' });
  if (!resp.ok && resp.status !== 409) throw new HttpError(resp.status);
}

/**
 * Decode a binary tiles frame (see biggallery/protocol.py). Pixel data are views into `buf`.
 * @param {ArrayBuffer} buf
 * @returns {Frame}
 */
export function decodeFrame(buf) {
  const v = new DataView(buf);
  if (v.getUint8(0) !== 1 || v.getUint8(1) !== PROTOCOL_VERSION) throw new Error('unknown frame');
  const wantId = v.getUint32(2, true), seq = v.getUint32(6, true), tier = v.getUint16(10, true);
  const count = v.getUint16(12, true);
  /** @type {FrameRecord[]} */ const records = [];
  let off = HEADER;
  for (let k = 0; k < count; k++) {
    const index = v.getUint32(off, true), sub = v.getUint8(off + 4), kind = v.getUint8(off + 5);
    const w = v.getUint16(off + 6, true), h = v.getUint16(off + 8, true), len = v.getUint32(off + 10, true);
    off += RECORD;
    records.push({ index, sub, kind, w, h, data: new Uint8Array(buf, off, len) });
    off += len;
  }
  return { wantId, seq, tier, records };
}

/**
 * The WebSocket channel. Reconnects with backoff; the server resets credits per connection.
 */
export class Channel {
  /**
   * @param {{onOpen: () => void, onMessage: (msg: any) => void, onFrame: (frame: Frame, bytes: number) => void}} handlers
   */
  constructor(handlers) {
    this.handlers = handlers;
    /** @type {WebSocket | null} */ this.ws = null;
    this.delay = 500;
    this.connect();
  }

  connect() {
    const ws = new WebSocket(`ws://${location.host}/ws`);
    ws.binaryType = 'arraybuffer';
    ws.onopen = () => { this.delay = 500; this.handlers.onOpen(); };
    ws.onmessage = (ev) => {
      if (typeof ev.data === 'string') this.handlers.onMessage(JSON.parse(ev.data));
      else this.handlers.onFrame(decodeFrame(ev.data), ev.data.byteLength);
    };
    ws.onclose = () => {
      this.ws = null;
      setTimeout(() => this.connect(), this.delay);
      this.delay = Math.min(10000, this.delay * 2);
    };
    this.ws = ws;
  }

  /** @param {object} msg */
  send(msg) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(msg));
  }

  /** @param {number} bytes */
  ack(bytes) {
    this.send({ t: 'ack', bytes });
  }
}
