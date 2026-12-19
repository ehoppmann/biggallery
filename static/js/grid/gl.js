// @ts-check
/**
 * WebGL2 renderer for the grid. Cell positions come from gl_InstanceID and integer row arithmetic in the
 * vertex shader; per-item tiles come from a RGBA16UI data texture (layer, slot, width, height) pointing into
 * one TEXTURE_2D_ARRAY. Scrolling only changes uniforms.
 */
import { ATLAS, DATA_WIDTH } from './texcache.js';

const MAX_LAYERS = 32;

const VS = `#version 300 es
precision highp float; precision highp int; precision highp usampler2D;
layout(location = 0) in float aCorner;
uniform usampler2D uData;
uniform int uFirst, uCols, uTopRow, uMode, uN;
uniform float uTopOffset, uCell, uLeft, uGap;
uniform vec2 uPitch, uView;
uniform float uLayerSlot[${MAX_LAYERS}];
out vec3 vUV;
out vec2 vLocal;
flat out int vState;
void main() {
  int idx = uMode == 2 ? uFirst + (gl_InstanceID >> 2) : uFirst + gl_InstanceID;
  int tex = uMode == 2 ? uN + 4 * idx + (gl_InstanceID & 3) : idx;
  int r = idx / uCols;
  int c = idx - r * uCols;
  int corner = int(aCorner);
  vec2 k = vec2(float(corner & 1), float(corner >> 1));
  vec2 cellPos = vec2(uLeft + float(c) * uPitch.x, uGap + float(r - uTopRow) * uPitch.y + uTopOffset);
  vec2 box = vec2(uCell);
  if (uMode == 2) {
    // A quadrant of the folder icon's body (see folderIcon): x 1.6..14.4, y 5.1..13.4 in 16ths of the cell.
    float u = uCell / 16.0;
    vec2 q = vec2(float(gl_InstanceID & 1), float((gl_InstanceID >> 1) & 1));
    box = vec2(12.8 * u, 8.3 * u) * 0.5 - vec2(0.5 * u);
    cellPos += vec2(1.6 * u, 5.1 * u) + q * (box + vec2(0.5 * u)) + vec2(0.25 * u);
  }
  vec2 wh = vec2(1.0);
  vState = 0;
  vUV = vec3(0.0);
  if (uMode == 1) {
    vState = 3;
    vUV = vec3(k, 0.0);
  } else {
    uvec4 d = texelFetch(uData, ivec2(tex & ${DATA_WIDTH - 1}, tex / ${DATA_WIDTH}), 0);
    if (uMode == 2 && d.x == 65535u) {
      gl_Position = vec4(2.0, 2.0, 2.0, 1.0);
      return;
    }
    if (d.x == 65534u) {
      vState = 2;
    } else if (d.x != 65535u) {
      vState = 1;
      wh = vec2(d.zw);
      float slot = uLayerSlot[int(d.x)];
      int per = int(${ATLAS}.0 / slot);
      vec2 s = vec2(float(int(d.y) % per), float(int(d.y) / per)) * slot;
      vUV = vec3((s + vec2(0.5) + k * (wh - vec2(1.0))) / ${ATLAS}.0, float(d.x));
    }
  }
  vec2 size = vState == 1 ? wh * min(box.x / wh.x, box.y / wh.y) : box;
  vec2 pos = cellPos + (box - size) * 0.5 + k * size;
  vLocal = k;
  gl_Position = vec4(pos.x / uView.x * 2.0 - 1.0, 1.0 - pos.y / uView.y * 2.0, 0.0, 1.0);
}`;

const FS = `#version 300 es
precision highp float; precision highp sampler2DArray; precision highp sampler2D;
uniform sampler2DArray uTex;
uniform sampler2D uIcon;
uniform vec4 uPlaceholder;
in vec3 vUV;
in vec2 vLocal;
flat in int vState;
out vec4 o;
void main() {
  if (vState == 1) {
    o = texture(uTex, vUV);
  } else if (vState == 3) {
    o = texture(uIcon, vUV.xy);
  } else if (vState == 2) {
    float d = min(abs(vLocal.x - vLocal.y), abs(vLocal.x + vLocal.y - 1.0));
    o = d < 0.05 ? vec4(0.75, 0.32, 0.32, 1.0) : vec4(0.24, 0.13, 0.14, 1.0);
  } else {
    o = uPlaceholder;
  }
}`;

/**
 * Draw a flat folder icon (transparent background) on a canvas.
 * @param {number} size
 * @returns {HTMLCanvasElement}
 */
function folderIcon(size) {
  const c = document.createElement('canvas');
  c.width = c.height = size;
  const g = /** @type {CanvasRenderingContext2D} */ (c.getContext('2d'));
  const u = size / 16;
  g.fillStyle = '#3d8fd6';
  g.beginPath();
  g.roundRect(1 * u, 3 * u, 6 * u, 3 * u, u);
  g.fill();
  g.fillStyle = '#58adf0';
  g.beginPath();
  g.roundRect(1 * u, 4.5 * u, 14 * u, 9.5 * u, u);
  g.fill();
  return c;
}

/**
 * @typedef {object} DrawParams
 * @property {number} cssWidth
 * @property {number} cssHeight
 * @property {number} dpr
 * @property {import('./layout.js').Layout} layout
 * @property {number} topRow first row partly on screen
 * @property {number} topOffset topRow * pitchY minus the content y at the viewport top (<= 0)
 * @property {[number, number]} images visible image item range
 * @property {[number, number]} containers visible container item range
 * @property {number} n number of listing items (preview children's data follows them)
 */

export class Renderer {
  /** @param {HTMLCanvasElement} canvas */
  constructor(canvas) {
    this.canvas = canvas;
    const gl = canvas.getContext('webgl2', { antialias: false, alpha: false, premultipliedAlpha: false });
    if (!gl) throw new Error('WebGL2 is not available');
    this.gl = gl;
    this.depth = 0;
    this.dataRows = 0;
    this.init();
  }

  /** Create GPU resources (again, after a context loss). */
  init() {
    const gl = this.gl;
    this.program = this.compile();
    gl.useProgram(this.program);
    /** @type {Record<string, WebGLUniformLocation | null>} */
    this.u = {};
    for (const name of ['uData', 'uFirst', 'uCols', 'uTopRow', 'uMode', 'uN', 'uTopOffset', 'uCell', 'uLeft', 'uGap',
      'uPitch', 'uView', 'uLayerSlot', 'uTex', 'uIcon', 'uPlaceholder']) {
      this.u[name] = gl.getUniformLocation(this.program, name);
    }
    const corners = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, corners);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([0, 1, 2, 3]), gl.STATIC_DRAW);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 1, gl.FLOAT, false, 0, 0);
    gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
    this.atlas = gl.createTexture();
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D_ARRAY, this.atlas);
    this.depth = 0;
    for (const d of [32, 16, 8, 4]) {
      gl.texStorage3D(gl.TEXTURE_2D_ARRAY, 1, gl.RGBA8, ATLAS, ATLAS, d);
      if (gl.getError() === gl.NO_ERROR) { this.depth = d; break; }
      gl.deleteTexture(this.atlas);
      this.atlas = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D_ARRAY, this.atlas);
    }
    if (!this.depth) throw new Error('cannot allocate the tile texture');
    gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    this.icon = gl.createTexture();
    gl.activeTexture(gl.TEXTURE2);
    gl.bindTexture(gl.TEXTURE_2D, this.icon);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, folderIcon(256));
    gl.generateMipmap(gl.TEXTURE_2D);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    this.dataTex = null;
    this.dataRows = 0;
    gl.uniform1i(this.u.uTex, 0);
    gl.uniform1i(this.u.uData, 1);
    gl.uniform1i(this.u.uIcon, 2);
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
  }

  /** @returns {WebGLProgram} */
  compile() {
    const gl = this.gl;
    const program = /** @type {WebGLProgram} */ (gl.createProgram());
    for (const [type, src] of /** @type {[number, string][]} */ ([[gl.VERTEX_SHADER, VS], [gl.FRAGMENT_SHADER, FS]])) {
      const shader = /** @type {WebGLShader} */ (gl.createShader(type));
      gl.shaderSource(shader, src);
      gl.compileShader(shader);
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw new Error(String(gl.getShaderInfoLog(shader)));
      gl.attachShader(program, shader);
    }
    gl.bindAttribLocation(program, 0, 'aCorner');
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(String(gl.getProgramInfoLog(program)));
    return program;
  }

  /**
   * Copy a tile into the texture array.
   * @param {number} layer
   * @param {number} x
   * @param {number} y
   * @param {number} w
   * @param {number} h
   * @param {Uint8Array} pixels straight-alpha RGBA, w * h * 4 bytes
   */
  uploadTile(layer, x, y, w, h, pixels) {
    const gl = this.gl;
    gl.activeTexture(gl.TEXTURE0);
    gl.texSubImage3D(gl.TEXTURE_2D_ARRAY, 0, x, y, layer, w, h, 1, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
  }

  /**
   * Upload rows [first, last] of the per-item data mirror, (re)allocating the data texture when it grew.
   * @param {Uint16Array} data
   * @param {number} rows total rows in `data`
   * @param {number} first
   * @param {number} last
   */
  uploadData(data, rows, first, last) {
    const gl = this.gl;
    gl.activeTexture(gl.TEXTURE1);
    if (rows !== this.dataRows) {
      if (this.dataTex) gl.deleteTexture(this.dataTex);
      this.dataTex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, this.dataTex);
      gl.texStorage2D(gl.TEXTURE_2D, 1, gl.RGBA16UI, DATA_WIDTH, rows);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
      this.dataRows = rows;
      first = 0;
      last = rows - 1;
    }
    gl.bindTexture(gl.TEXTURE_2D, this.dataTex);
    gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, first, DATA_WIDTH, last - first + 1, gl.RGBA_INTEGER, gl.UNSIGNED_SHORT,
      data.subarray(first * DATA_WIDTH * 4, (last + 1) * DATA_WIDTH * 4));
  }

  /**
   * Tell the shader the slot size of every layer.
   * @param {Int16Array} layerTier tier per layer, -1 for unused
   */
  setLayerTiers(layerTier) {
    const slots = new Float32Array(MAX_LAYERS).fill(ATLAS);
    for (let l = 0; l < layerTier.length; l++) if (layerTier[l] > 0) slots[l] = layerTier[l];
    this.gl.uniform1fv(this.u.uLayerSlot, slots);
  }

  /** @param {DrawParams} p */
  draw(p) {
    const gl = this.gl;
    const w = Math.max(1, Math.round(p.cssWidth * p.dpr)), h = Math.max(1, Math.round(p.cssHeight * p.dpr));
    if (this.canvas.width !== w || this.canvas.height !== h) {
      this.canvas.width = w;
      this.canvas.height = h;
    }
    gl.viewport(0, 0, w, h);
    gl.clearColor(0.106, 0.122, 0.153, 1);
    gl.clear(gl.COLOR_BUFFER_BIT);
    if (!this.dataTex) return;
    const L = p.layout;
    gl.uniform1i(this.u.uCols, L.cols);
    gl.uniform1i(this.u.uTopRow, p.topRow);
    gl.uniform1f(this.u.uTopOffset, p.topOffset);
    gl.uniform1f(this.u.uCell, L.cell);
    gl.uniform1f(this.u.uLeft, L.left);
    gl.uniform1f(this.u.uGap, L.gap);
    gl.uniform2f(this.u.uPitch, L.pitchX, L.pitchY);
    gl.uniform2f(this.u.uView, p.cssWidth, p.cssHeight);
    gl.uniform4f(this.u.uPlaceholder, 0.16, 0.18, 0.22, 1);
    gl.uniform1i(this.u.uN, p.n);
    const passes = /** @type {[number, [number, number], number][]} */ ([
      [0, p.images, 1], [1, p.containers, 1], [2, p.containers, 4]]);
    for (const [mode, [first, end], per] of passes) {
      if (end <= first) continue;
      gl.uniform1i(this.u.uMode, mode);
      gl.uniform1i(this.u.uFirst, first);
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, 4, (end - first) * per);
    }
  }
}
