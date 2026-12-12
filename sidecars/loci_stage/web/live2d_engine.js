/**
 * Zero-Pixi Lightweight Pure WebGL2 Live2D Cubism 3/4/5 Renderer.
 *
 * Uses official `Live2DCubismCore` directly (local `/vendor/live2dcubismcore.min.js`
 * preferred, with automatic CDN fallback) to render `.model3.json` / `.moc3` models
 * with alpha clipping masks, blend modes, multiply/screen tints, procedural gaze,
 * blinking, breathing, `.exp3.json` expression blending, and pause-on-hidden power saving.
 */
(() => {
  const CORE_CDN_SOURCES = [
    "https://cubism.live2d.com/sdk-web/cubismcore/live2dcubismcore.min.js",
    "https://cdn.jsdelivr.net/npm/live2dcubismcore@1.0.2/live2dcubismcore.min.js",
  ];

  let coreLoadPromise = null;

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src;
      s.async = true;
      s.onload = () => resolve();
      s.onerror = () => {
        s.remove();
        reject(new Error(`Failed to load ${src}`));
      };
      document.head.appendChild(s);
    });
  }

  async function ensureCubismCore(preferLocalVendor) {
    if (window.Live2DCubismCore) return window.Live2DCubismCore;
    if (coreLoadPromise) return coreLoadPromise;

    coreLoadPromise = (async () => {
      const candidates = preferLocalVendor
        ? ["/vendor/live2dcubismcore.min.js", ...CORE_CDN_SOURCES]
        : [...CORE_CDN_SOURCES];
      let lastErr = null;
      for (const src of candidates) {
        try {
          await loadScript(src);
          if (window.Live2DCubismCore) {
            return window.Live2DCubismCore;
          }
        } catch (err) {
          lastErr = err;
        }
      }
      coreLoadPromise = null;
      throw lastErr || new Error("Live2DCubismCore could not be initialized");
    })();
    return coreLoadPromise;
  }

  const VERT_SRC = `
    attribute vec2 a_pos;
    attribute vec2 a_uv;
    uniform vec4 u_transform; // xy = scale, zw = offset
    varying vec2 v_uv;
    varying vec2 v_clip;
    void main() {
      vec2 clip = a_pos * u_transform.xy + u_transform.zw;
      gl_Position = vec4(clip, 0.0, 1.0);
      v_uv = a_uv;
      v_clip = clip * 0.5 + 0.5;
    }
  `;

  const FRAG_MAIN_SRC = `
    precision mediump float;
    uniform sampler2D u_tex;
    uniform sampler2D u_mask;
    uniform float u_opacity;
    uniform int u_useMask;
    uniform int u_invertMask;
    uniform vec4 u_mulColor;
    uniform vec4 u_scrColor;
    varying vec2 v_uv;
    varying vec2 v_clip;
    void main() {
      vec4 tex = texture2D(u_tex, v_uv);
      // Unpremultiply for Cubism 4.2/5 multiply & screen tinting, then re-premultiply
      float a = tex.a;
      vec3 rgb = a > 0.0001 ? (tex.rgb / a) : vec3(0.0);
      rgb = rgb * u_mulColor.rgb;
      rgb = (rgb + u_scrColor.rgb) - (rgb * u_scrColor.rgb);
      vec4 col = vec4(rgb * a, a) * u_opacity;
      if (u_useMask == 1) {
        float m = texture2D(u_mask, v_clip).a;
        if (u_invertMask == 1) m = 1.0 - m;
        col *= m;
      }
      if (col.a < 0.002) discard;
      gl_FragColor = col;
    }
  `;

  const FRAG_MASK_SRC = `
    precision mediump float;
    uniform sampler2D u_tex;
    varying vec2 v_uv;
    void main() {
      float a = texture2D(u_tex, v_uv).a;
      if (a < 0.01) discard;
      gl_FragColor = vec4(1.0, 1.0, 1.0, a);
    }
  `;

  function compileShader(gl, type, src) {
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      const log = gl.getShaderInfoLog(sh) || "shader compile error";
      gl.deleteShader(sh);
      throw new Error(log);
    }
    return sh;
  }

  function createProgram(gl, vsSrc, fsSrc) {
    const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
    const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
    const prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      const log = gl.getProgramInfoLog(prog) || "program link error";
      gl.deleteProgram(prog);
      throw new Error(log);
    }
    return prog;
  }

  function sidecarFetch(url, init = {}) {
    if (window.sidecar && typeof window.sidecar.fetch === "function") {
      return window.sidecar.fetch(url, init);
    }
    const rawSearch =
      (typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === "string" &&
        window.__ANTIGRAVITY_SIDECAR_SEARCH__) ||
      window.location.search;
    const tok = new URLSearchParams(rawSearch).get("token") || "";
    const headers = new Headers(init.headers || {});
    if (tok && !headers.has("X-Sidecar-Token")) {
      headers.set("X-Sidecar-Token", tok);
    }
    let finalUrl = url;
    if (tok && !/[?&]token=/.test(finalUrl)) {
      finalUrl += (finalUrl.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(tok);
    }
    return window.fetch(finalUrl, { ...init, headers });
  }

  async function loadImage(url) {
    const resp = await sidecarFetch(url, { cache: "no-cache" });
    if (!resp.ok) {
      throw new Error(`Texture HTTP ${resp.status}: ${url}`);
    }
    const blob = await resp.blob();
    if (typeof createImageBitmap === "function") {
      try {
        return await createImageBitmap(blob);
      } catch {}
    }
    const objUrl = URL.createObjectURL(blob);
    try {
      return await new Promise((resolve, reject) => {
        const img = new Image();
        img.onload = () => resolve(img);
        img.onerror = () => reject(new Error(`Texture decode failed: ${url}`));
        img.src = objUrl;
      });
    } finally {
      URL.revokeObjectURL(objUrl);
    }
  }

  function hasFlag(core, flagValue, utilsName, fallbackBit) {
    if (core && core.Utils && typeof core.Utils[utilsName] === "function") {
      return Boolean(core.Utils[utilsName](flagValue));
    }
    return Boolean(flagValue & fallbackBit);
  }

  class Live2DStageEngine {
    constructor(canvas) {
      this.canvas = canvas;
      this.gl = null;
      this.core = null;
      this.moc = null;
      this.model = null;
      this.textures = [];
      this.expressions = [];
      this.activeExpressionIdx = -1;
      this.expressionCache = new Map();
      this.modelBaseUrl = "";
      this.personaKey = "";

      this.mainProg = null;
      this.maskProg = null;
      this.mainLoc = null;
      this.maskLoc = null;
      this.posBuf = null;
      this.uvBuf = null;
      this.idxBuf = null;
      this.maskFbo = null;
      this.maskTex = null;
      this.maskSize = 512;

      this.rafId = 0;
      this.lastTime = 0;
      this.elapsed = 0;
      this.activity = "idle";
      this.reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches || false;

      // Interactive camera & procedural motion state
      this.zoom = 1.0;
      this.panX = 0.0;
      this.panY = 0.0;
      this.pointerX = 0.0;
      this.pointerY = 0.0;
      this.smoothX = 0.0;
      this.smoothY = 0.0;
      this.blinkTimer = 2.6;
      this.blinkPhase = 0;
      this.tapImpulse = 0;
      this.dragging = "";
      this.dragStart = { x: 0, y: 0, panX: 0, panY: 0, moved: false };
      this.paramIndex = new Map();
      this.sortedOrder = [];
      this._loadSeq = 0;
      this._destroyed = false;
      this.contextLost = false;
      this._firstFrameFired = false;
      this.onContextLost = null;
      this.onFirstFrame = null;
      this._cachedRect = null;
      this._rectDirty = true;
      this._resizeObserver = null;

      this._bindEvents();
    }

    _getCanvasRect() {
      if (!this._cachedRect || this._rectDirty) {
        this._cachedRect = this.canvas.getBoundingClientRect();
        this._rectDirty = false;
      }
      return this._cachedRect;
    }

    _bindEvents() {
      this._onRectInvalidate = () => {
        this._rectDirty = true;
      };
      if (typeof ResizeObserver === "function") {
        this._resizeObserver = new ResizeObserver(this._onRectInvalidate);
        this._resizeObserver.observe(this.canvas);
      }
      window.addEventListener("resize", this._onRectInvalidate, { passive: true });
      window.addEventListener("scroll", this._onRectInvalidate, { passive: true, capture: true });

      this._onContextLost = (e) => {
        if (e && typeof e.preventDefault === "function") e.preventDefault();
        this.contextLost = true;
        this.dragging = "";
        this._stopLoop();
        if (typeof this.onContextLost === "function") {
          try {
            this.onContextLost(e);
          } catch {}
        }
      };

      this._onPointerMove = (e) => {
        const rect = this._getCanvasRect();
        if (!rect.width || !rect.height) return;
        const nx = ((e.clientX - rect.left) / rect.width) * 2 - 1;
        const ny = -(((e.clientY - rect.top) / rect.height) * 2 - 1);
        this.pointerX = Math.max(-1, Math.min(1, nx));
        this.pointerY = Math.max(-1, Math.min(1, ny));

        if (this.dragging === "pan") {
          const dx = ((e.clientX - this.dragStart.x) / rect.width) * 2;
          const dy = -((e.clientY - this.dragStart.y) / rect.height) * 2;
          if (Math.hypot(dx, dy) > 0.015) this.dragStart.moved = true;
          this.panX = Math.max(-1.2, Math.min(1.2, this.dragStart.panX + dx));
          this.panY = Math.max(-1.2, Math.min(1.2, this.dragStart.panY + dy));
        } else if (this.dragging === "interact") {
          this.tapImpulse = Math.max(this.tapImpulse, 0.35);
        }
      };

      this._onPointerDown = (e) => {
        const isPan = e.button === 2 || (e.button === 0 && e.shiftKey);
        if (!isPan && e.button !== 0) return;
        this.dragging = isPan ? "pan" : "interact";
        this.dragStart = {
          x: e.clientX,
          y: e.clientY,
          panX: this.panX,
          panY: this.panY,
          moved: false,
        };
        try {
          this.canvas.setPointerCapture(e.pointerId);
        } catch {}
      };

      this._onPointerUp = (e) => {
        if (!this.dragging) return;
        const mode = this.dragging;
        this.dragging = "";
        try {
          this.canvas.releasePointerCapture(e.pointerId);
        } catch {}
        if (mode === "pan" && this.dragStart.moved) {
          this._saveCamera();
        } else if (mode === "interact") {
          this.tapImpulse = 1.0;
        }
      };

      this._onPointerCancel = (e) => {
        if (!this.dragging) return;
        this.dragging = "";
        try {
          this.canvas.releasePointerCapture(e.pointerId);
        } catch {}
      };

      this._onPointerLeave = () => {
        if (!this.dragging) {
          this.pointerX = 0;
          this.pointerY = 0;
        }
      };

      this._onWheel = (e) => {
        if (!this.model) return;
        // Avoid hijacking normal panel scroll; require Ctrl/Meta + wheel to zoom Live2D camera
        if (!e.ctrlKey && !e.metaKey) return;
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.08 : 0.92;
        this.zoom = Math.max(0.45, Math.min(2.8, this.zoom * factor));
        this._saveCamera();
      };

      this._onVisibility = () => {
        if (document.hidden) {
          this._stopLoop();
        } else if (this.model && !this.contextLost && !this._destroyed) {
          this._startLoop();
        }
      };

      this.canvas.addEventListener("webglcontextlost", this._onContextLost, false);
      this.canvas.addEventListener("pointermove", this._onPointerMove, { passive: true });
      this.canvas.addEventListener("pointerdown", this._onPointerDown);
      this.canvas.addEventListener("pointerup", this._onPointerUp);
      this.canvas.addEventListener("pointercancel", this._onPointerCancel);
      this.canvas.addEventListener("pointerleave", this._onPointerLeave);
      this.canvas.addEventListener("wheel", this._onWheel, { passive: false });
      document.addEventListener("visibilitychange", this._onVisibility);
    }

    _cameraKey() {
      return `loci_live2d_cam:${this.personaKey}`;
    }

    _loadCamera() {
      this.zoom = 1.0;
      this.panX = 0.0;
      this.panY = -0.04;
      try {
        const raw = localStorage.getItem(this._cameraKey());
        if (raw) {
          const saved = JSON.parse(raw);
          if (typeof saved.zoom === "number") this.zoom = Math.max(0.45, Math.min(2.8, saved.zoom));
          if (typeof saved.panX === "number") this.panX = Math.max(-1.2, Math.min(1.2, saved.panX));
          if (typeof saved.panY === "number") this.panY = Math.max(-1.2, Math.min(1.2, saved.panY));
        }
      } catch {}
    }

    _saveCamera() {
      if (!this.personaKey) return;
      try {
        localStorage.setItem(
          this._cameraKey(),
          JSON.stringify({ zoom: this.zoom, panX: this.panX, panY: this.panY })
        );
      } catch {}
    }

    resetCamera() {
      this.zoom = 1.0;
      this.panX = 0.0;
      this.panY = -0.04;
      this._saveCamera();
    }

    setActivity(activity) {
      this.activity = activity || "idle";
    }

    async setLiveMood(moodObj) {
      if (!this.expressions.length) return;
      if (!moodObj || !moodObj.active || moodObj.mood === "default") {
        return;
      }
      const needle = String(moodObj.mood || "").toLowerCase();
      const idx = this.expressions.findIndex((e) => String(e.name || "").toLowerCase().includes(needle));
      if (idx < 0 || idx === this.activeExpressionIdx) return;
      this.activeExpressionIdx = idx;
      const entry = this.expressions[idx];
      if (!this.expressionCache.has(entry.file)) {
        try {
          const r = await sidecarFetch(this.modelBaseUrl + encodeURI(entry.file));
          if (r.ok) {
            const json = await r.json();
            this.expressionCache.set(entry.file, Array.isArray(json.Parameters) ? json.Parameters : []);
          }
        } catch {}
      }
    }

    _initGL() {
      if (this.gl) return this.gl;
      const opts = { alpha: true, premultipliedAlpha: true, antialias: true, preserveDrawingBuffer: false };
      const gl = this.canvas.getContext("webgl2", opts) || this.canvas.getContext("webgl", opts);
      if (!gl) throw new Error("WebGL is unavailable in this webview");
      this.gl = gl;

      this.mainProg = createProgram(gl, VERT_SRC, FRAG_MAIN_SRC);
      this.maskProg = createProgram(gl, VERT_SRC, FRAG_MASK_SRC);

      this.mainLoc = {
        a_pos: gl.getAttribLocation(this.mainProg, "a_pos"),
        a_uv: gl.getAttribLocation(this.mainProg, "a_uv"),
        u_transform: gl.getUniformLocation(this.mainProg, "u_transform"),
        u_tex: gl.getUniformLocation(this.mainProg, "u_tex"),
        u_mask: gl.getUniformLocation(this.mainProg, "u_mask"),
        u_opacity: gl.getUniformLocation(this.mainProg, "u_opacity"),
        u_useMask: gl.getUniformLocation(this.mainProg, "u_useMask"),
        u_invertMask: gl.getUniformLocation(this.mainProg, "u_invertMask"),
        u_mulColor: gl.getUniformLocation(this.mainProg, "u_mulColor"),
        u_scrColor: gl.getUniformLocation(this.mainProg, "u_scrColor"),
      };
      this.maskLoc = {
        a_pos: gl.getAttribLocation(this.maskProg, "a_pos"),
        a_uv: gl.getAttribLocation(this.maskProg, "a_uv"),
        u_transform: gl.getUniformLocation(this.maskProg, "u_transform"),
        u_tex: gl.getUniformLocation(this.maskProg, "u_tex"),
      };

      this.posBuf = gl.createBuffer();
      this.uvBuf = gl.createBuffer();
      this.idxBuf = gl.createBuffer();

      // Mask FBO (512x512 RGBA alpha mask)
      this.maskTex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, this.maskTex);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, this.maskSize, this.maskSize, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

      this.maskFbo = gl.createFramebuffer();
      gl.bindFramebuffer(gl.FRAMEBUFFER, this.maskFbo);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, this.maskTex, 0);
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      return gl;
    }

    async loadModel(personaId, modelUrl, { preferLocalVendor = false } = {}) {
      const loadSeq = ++this._loadSeq;
      this.unloadModel();
      this.contextLost = false;
      this._firstFrameFired = false;
      this.personaKey = personaId;
      this._loadCamera();

      const core = await ensureCubismCore(preferLocalVendor);
      if (this._destroyed || loadSeq !== this._loadSeq) return null;
      this.core = core;
      const gl = this._initGL();

      const resp = await sidecarFetch(modelUrl, { cache: "no-cache" });
      if (!resp.ok) throw new Error(`model3.json fetch failed (${resp.status})`);
      if (this._destroyed || loadSeq !== this._loadSeq) return null;
      const spec = await resp.json();
      const refs = spec && spec.FileReferences;
      if (!refs || !refs.Moc) throw new Error("Invalid model3.json: missing FileReferences.Moc");

      const base = modelUrl.slice(0, modelUrl.lastIndexOf("/") + 1);
      this.modelBaseUrl = base;

      // Load .moc3 binary
      const mocResp = await sidecarFetch(base + encodeURI(refs.Moc));
      if (!mocResp.ok) throw new Error(`.moc3 fetch failed (${mocResp.status})`);
      const mocBuf = await mocResp.arrayBuffer();
      if (this._destroyed || loadSeq !== this._loadSeq) return null;
      const moc = core.Moc.fromArrayBuffer(mocBuf);
      if (!moc) throw new Error("CubismCore rejected .moc3 binary (version mismatch?)");

      const model = core.Model.fromMoc(moc);
      if (!model) {
        moc.release();
        throw new Error("CubismCore failed to instantiate Model from Moc");
      }

      // Upload textures with premultiplied alpha + Y flip for OpenGL UVs
      const texUrls = Array.isArray(refs.Textures) ? refs.Textures : [];
      const uploaded = [];
      for (const relTex of texUrls) {
        const img = await loadImage(base + encodeURI(relTex));
        if (this._destroyed || loadSeq !== this._loadSeq || !this.gl || this.contextLost) {
          if (img && typeof img.close === "function") {
            try {
              img.close();
            } catch {}
          }
          for (const t of uploaded) {
            try {
              gl.deleteTexture(t);
            } catch {}
          }
          try {
            model.release();
          } catch {}
          try {
            moc.release();
          } catch {}
          return null;
        }
        const tex = gl.createTexture();
        gl.bindTexture(gl.TEXTURE_2D, tex);
        gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true);
        gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img);
        if (img && typeof img.close === "function") {
          try {
            img.close();
          } catch {}
        }
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
        uploaded.push(tex);
      }

      this.moc = moc;
      this.model = model;
      this.textures = uploaded;
      this._rectDirty = true;
      this.expressions = Array.isArray(refs.Expressions)
        ? refs.Expressions.filter((e) => e && e.File).map((e) => ({
            name: String(e.Name || e.File.replace(/\.exp3\.json$/i, "")),
            file: String(e.File),
          }))
        : [];
      this.activeExpressionIdx = -1;
      this.expressionCache.clear();

      // Index parameters for O(1) procedural updates
      this.paramIndex.clear();
      const ids = model.parameters.ids;
      for (let i = 0; i < ids.length; i++) {
        this.paramIndex.set(ids[i], i);
      }
      this.sortedOrder = Array.from({ length: model.drawables.count }, (_, i) => i);

      this._startLoop();
      return {
        expressions: this.expressions.map((e) => e.name),
        drawables: model.drawables.count,
      };
    }

    async cycleExpression() {
      if (!this.expressions.length) return "";
      this.activeExpressionIdx = (this.activeExpressionIdx + 1) % (this.expressions.length + 1);
      if (this.activeExpressionIdx === this.expressions.length) {
        this.activeExpressionIdx = -1;
        return "Default";
      }
      const entry = this.expressions[this.activeExpressionIdx];
      if (!this.expressionCache.has(entry.file)) {
        try {
          const r = await sidecarFetch(this.modelBaseUrl + encodeURI(entry.file));
          if (r.ok) {
            const json = await r.json();
            this.expressionCache.set(entry.file, Array.isArray(json.Parameters) ? json.Parameters : []);
          }
        } catch {}
      }
      return entry.name;
    }

    unloadModel() {
      this._stopLoop();
      this.dragging = "";
      this._firstFrameFired = false;
      if (this.gl && this.textures.length) {
        for (const tex of this.textures) {
          try {
            this.gl.deleteTexture(tex);
          } catch {}
        }
      }
      this.textures = [];
      if (this.model) {
        try {
          this.model.release();
        } catch {}
        this.model = null;
      }
      if (this.moc) {
        try {
          this.moc.release();
        } catch {}
        this.moc = null;
      }
      this.expressions = [];
      this.activeExpressionIdx = -1;
      this.expressionCache.clear();
      this.paramIndex.clear();
      this.sortedOrder = [];
      if (this.gl && !this.contextLost) {
        try {
          this.gl.clearColor(0, 0, 0, 0);
          this.gl.clear(this.gl.COLOR_BUFFER_BIT);
        } catch {}
      }
    }

    disposeContext({ loseContext = true } = {}) {
      this.unloadModel();
      const gl = this.gl;
      if (!gl) return;
      try {
        if (this.posBuf) gl.deleteBuffer(this.posBuf);
        if (this.uvBuf) gl.deleteBuffer(this.uvBuf);
        if (this.idxBuf) gl.deleteBuffer(this.idxBuf);
        if (this.maskTex) gl.deleteTexture(this.maskTex);
        if (this.maskFbo) gl.deleteFramebuffer(this.maskFbo);
        if (this.mainProg) gl.deleteProgram(this.mainProg);
        if (this.maskProg) gl.deleteProgram(this.maskProg);
        if (loseContext && typeof gl.isContextLost === "function" && !gl.isContextLost()) {
          const ext = gl.getExtension("WEBGL_lose_context");
          if (ext && typeof ext.loseContext === "function") {
            ext.loseContext();
          }
        }
      } catch {}
      this.posBuf = null;
      this.uvBuf = null;
      this.idxBuf = null;
      this.maskTex = null;
      this.maskFbo = null;
      this.mainProg = null;
      this.maskProg = null;
      this.mainLoc = null;
      this.maskLoc = null;
      this.gl = null;
    }

    destroy() {
      this._destroyed = true;
      this._loadSeq++;
      this.disposeContext({ loseContext: true });
      if (this._resizeObserver) {
        try {
          this._resizeObserver.disconnect();
        } catch {}
        this._resizeObserver = null;
      }
      if (this._onRectInvalidate) {
        window.removeEventListener("resize", this._onRectInvalidate);
        window.removeEventListener("scroll", this._onRectInvalidate, true);
      }
      if (this._onVisibility) {
        document.removeEventListener("visibilitychange", this._onVisibility);
      }
      this.canvas.removeEventListener("webglcontextlost", this._onContextLost, false);
      this.canvas.removeEventListener("pointermove", this._onPointerMove);
      this.canvas.removeEventListener("pointerdown", this._onPointerDown);
      this.canvas.removeEventListener("pointerup", this._onPointerUp);
      this.canvas.removeEventListener("pointercancel", this._onPointerCancel);
      this.canvas.removeEventListener("pointerleave", this._onPointerLeave);
      this.canvas.removeEventListener("wheel", this._onWheel);
    }

    _startLoop() {
      if (this.rafId || document.hidden || !this.model || this.contextLost || this._destroyed) return;
      this.lastTime = performance.now();
      const tick = (now) => {
        if (!this.model || document.hidden || this.contextLost || this._destroyed) {
          this.rafId = 0;
          return;
        }
        const dt = Math.min(0.05, Math.max(0.001, (now - this.lastTime) / 1000));
        this.lastTime = now;
        this.elapsed += dt;
        this._updateModel(dt);
        this._renderFrame();
        if (!this._firstFrameFired) {
          this._firstFrameFired = true;
          if (typeof this.onFirstFrame === "function") {
            try {
              this.onFirstFrame();
            } catch {}
          }
        }
        this.rafId = requestAnimationFrame(tick);
      };
      this.rafId = requestAnimationFrame(tick);
    }

    _stopLoop() {
      if (this.rafId) {
        cancelAnimationFrame(this.rafId);
        this.rafId = 0;
      }
    }

    _setParam(id, value) {
      const idx = this.paramIndex.get(id);
      if (idx === undefined) return;
      const p = this.model.parameters;
      p.values[idx] = Math.max(p.minimumValues[idx], Math.min(p.maximumValues[idx], value));
    }

    _addParam(id, delta) {
      const idx = this.paramIndex.get(id);
      if (idx === undefined) return;
      const p = this.model.parameters;
      const next = p.values[idx] + delta;
      p.values[idx] = Math.max(p.minimumValues[idx], Math.min(p.maximumValues[idx], next));
    }

    _updateModel(dt) {
      const p = this.model.parameters;
      // Reset to defaults each frame before blending procedural + expression deltas
      for (let i = 0; i < p.count; i++) {
        p.values[i] = p.defaultValues[i];
      }

      const motionScale = this.reducedMotion ? 0.25 : 1.0;

      // Smooth pointer tracking
      const lerp = 1 - Math.exp(-dt * 8);
      this.smoothX += (this.pointerX - this.smoothX) * lerp;
      this.smoothY += (this.pointerY - this.smoothY) * lerp;

      // Tap impulse decay
      if (this.tapImpulse > 0) {
        this.tapImpulse = Math.max(0, this.tapImpulse - dt * 2.4);
      }

      // State-aware subtle posture cues
      const isBusy = this.activity === "thinking" || this.activity === "tooling";
      const breathSpeed = isBusy ? 2.6 : 1.7;
      const breath = (Math.sin(this.elapsed * breathSpeed) * 0.5 + 0.5) * motionScale;
      const idleSway = Math.sin(this.elapsed * 0.9) * 3.2 * motionScale;
      const busyTilt = isBusy ? Math.sin(this.elapsed * 1.9) * 5.0 * motionScale + 4.0 : 0;
      const tapNod = Math.sin(this.tapImpulse * Math.PI) * 10.0 * motionScale;

      this._setParam("ParamBreath", breath);
      this._setParam("ParamAngleX", this.smoothX * 26 * motionScale + idleSway);
      this._setParam("ParamAngleY", this.smoothY * 22 * motionScale - tapNod);
      this._setParam("ParamAngleZ", -this.smoothX * 8 * motionScale + busyTilt);
      this._setParam("ParamBodyAngleX", this.smoothX * 7 * motionScale + idleSway * 0.35);
      this._setParam("ParamEyeBallX", this.smoothX * 0.85);
      this._setParam("ParamEyeBallY", this.smoothY * 0.75);

      if (this.activity === "done" || this.tapImpulse > 0.15) {
        this._addParam("ParamMouthForm", 0.35);
      } else if (this.activity === "error") {
        this._addParam("ParamBrowLY", -0.5);
        this._addParam("ParamBrowRY", -0.5);
      }

      // Natural randomized blink
      this.blinkTimer -= dt;
      let eyeOpen = 1.0;
      if (this.blinkTimer <= 0) {
        this.blinkPhase += dt * 7.5;
        if (this.blinkPhase >= Math.PI) {
          this.blinkPhase = 0;
          this.blinkTimer = 2.4 + Math.random() * 3.2;
        } else {
          eyeOpen = 1.0 - Math.sin(this.blinkPhase);
        }
      }
      this._setParam("ParamEyeLOpen", eyeOpen);
      this._setParam("ParamEyeROpen", eyeOpen);

      // Apply selected .exp3.json expression if active
      if (this.activeExpressionIdx >= 0 && this.activeExpressionIdx < this.expressions.length) {
        const entry = this.expressions[this.activeExpressionIdx];
        const params = this.expressionCache.get(entry.file);
        if (Array.isArray(params)) {
          for (const item of params) {
            const idx = this.paramIndex.get(item.Id);
            if (idx === undefined) continue;
            const val = Number(item.Value || 0);
            const blend = String(item.Blend || "Add");
            if (blend === "Multiply") {
              p.values[idx] *= val;
            } else if (blend === "Overwrite") {
              p.values[idx] = val;
            } else {
              p.values[idx] += val;
            }
            p.values[idx] = Math.max(p.minimumValues[idx], Math.min(p.maximumValues[idx], p.values[idx]));
          }
        }
      }

      this.model.update();
    }

    _computeTransform() {
      const rect = this._getCanvasRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const w = Math.max(1, Math.round(rect.width * dpr));
      const h = Math.max(1, Math.round(rect.height * dpr));
      if (this.canvas.width !== w || this.canvas.height !== h) {
        this.canvas.width = w;
        this.canvas.height = h;
      }

      const ci = this.model.canvasinfo;
      const ppu = ci.PixelsPerUnit || 1;
      const modelH = (ci.CanvasHeight || ppu * 2) / ppu;
      const aspect = w / h;
      const baseScaleY = (1.88 / Math.max(modelH, 0.25)) * this.zoom;
      const baseScaleX = baseScaleY / aspect;
      return { w, h, sx: baseScaleX, sy: baseScaleY, ox: this.panX, oy: this.panY };
    }

    _drawMaskFor(drawableIdx, tf) {
      const gl = this.gl;
      const d = this.model.drawables;
      const maskList = d.masks[drawableIdx];
      const count = d.maskCounts[drawableIdx];

      gl.bindFramebuffer(gl.FRAMEBUFFER, this.maskFbo);
      gl.viewport(0, 0, this.maskSize, this.maskSize);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);

      gl.useProgram(this.maskProg);
      gl.disable(gl.CULL_FACE);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      gl.uniform4f(this.maskLoc.u_transform, tf.sx, tf.sy, tf.ox, tf.oy);

      for (let m = 0; m < count; m++) {
        const mIdx = maskList[m];
        const texIdx = d.textureIndices[mIdx];
        const tex = this.textures[texIdx];
        if (!tex || d.indexCounts[mIdx] === 0) continue;

        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, tex);
        gl.uniform1i(this.maskLoc.u_tex, 0);

        gl.bindBuffer(gl.ARRAY_BUFFER, this.posBuf);
        gl.bufferData(gl.ARRAY_BUFFER, d.vertexPositions[mIdx], gl.DYNAMIC_DRAW);
        gl.enableVertexAttribArray(this.maskLoc.a_pos);
        gl.vertexAttribPointer(this.maskLoc.a_pos, 2, gl.FLOAT, false, 0, 0);

        gl.bindBuffer(gl.ARRAY_BUFFER, this.uvBuf);
        gl.bufferData(gl.ARRAY_BUFFER, d.vertexUvs[mIdx], gl.STATIC_DRAW);
        gl.enableVertexAttribArray(this.maskLoc.a_uv);
        gl.vertexAttribPointer(this.maskLoc.a_uv, 2, gl.FLOAT, false, 0, 0);

        gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, this.idxBuf);
        gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, d.indices[mIdx], gl.STATIC_DRAW);
        gl.drawElements(gl.TRIANGLES, d.indexCounts[mIdx], gl.UNSIGNED_SHORT, 0);
      }

      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, tf.w, tf.h);
    }

    _renderFrame() {
      const gl = this.gl;
      const d = this.model.drawables;
      const tf = this._computeTransform();

      // Sort drawables by live renderOrders
      const orders = d.renderOrders;
      this.sortedOrder.sort((a, b) => orders[a] - orders[b]);

      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, tf.w, tf.h);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.enable(gl.BLEND);

      let lastMaskSig = "";
      const mulColors = d.multiplyColors;
      const scrColors = d.screenColors;

      for (let s = 0; s < this.sortedOrder.length; s++) {
        const i = this.sortedOrder[s];
        const dyn = d.dynamicFlags[i];
        const isVisible = hasFlag(this.core, dyn, "hasIsVisibleBit", 0x01);
        const opacity = d.opacities[i];
        if (!isVisible || opacity <= 0.002 || d.indexCounts[i] === 0) continue;

        const tex = this.textures[d.textureIndices[i]];
        if (!tex) continue;

        const hasMask = d.maskCounts[i] > 0;
        if (hasMask) {
          const mCount = d.maskCounts[i];
          let sig = "";
          for (let k = 0; k < mCount; k++) sig += `${d.masks[i][k]},`;
          if (sig !== lastMaskSig) {
            this._drawMaskFor(i, tf);
            lastMaskSig = sig;
          }
        }

        const cflag = d.constantFlags[i];
        const isAdditive = hasFlag(this.core, cflag, "hasBlendAdditiveBit", 0x01);
        const isMult = hasFlag(this.core, cflag, "hasBlendMultiplicativeBit", 0x02);
        const isDouble = hasFlag(this.core, cflag, "hasIsDoubleSidedBit", 0x04);
        const isInvMask = hasFlag(this.core, cflag, "hasIsInvertedMaskBit", 0x08);

        if (isDouble) {
          gl.disable(gl.CULL_FACE);
        } else {
          gl.enable(gl.CULL_FACE);
          gl.frontFace(gl.CCW);
          gl.cullFace(gl.BACK);
        }

        if (isAdditive) {
          gl.blendFuncSeparate(gl.ONE, gl.ONE, gl.ZERO, gl.ONE);
        } else if (isMult) {
          gl.blendFuncSeparate(gl.DST_COLOR, gl.ONE_MINUS_SRC_ALPHA, gl.ZERO, gl.ONE);
        } else {
          gl.blendFuncSeparate(gl.ONE, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
        }

        gl.useProgram(this.mainProg);
        gl.uniform4f(this.mainLoc.u_transform, tf.sx, tf.sy, tf.ox, tf.oy);
        gl.uniform1f(this.mainLoc.u_opacity, opacity);
        gl.uniform1i(this.mainLoc.u_useMask, hasMask ? 1 : 0);
        gl.uniform1i(this.mainLoc.u_invertMask, isInvMask ? 1 : 0);

        if (mulColors && mulColors.length >= (i + 1) * 4) {
          const o = i * 4;
          gl.uniform4f(this.mainLoc.u_mulColor, mulColors[o], mulColors[o + 1], mulColors[o + 2], mulColors[o + 3]);
        } else {
          gl.uniform4f(this.mainLoc.u_mulColor, 1, 1, 1, 1);
        }
        if (scrColors && scrColors.length >= (i + 1) * 4) {
          const o = i * 4;
          gl.uniform4f(this.mainLoc.u_scrColor, scrColors[o], scrColors[o + 1], scrColors[o + 2], scrColors[o + 3]);
        } else {
          gl.uniform4f(this.mainLoc.u_scrColor, 0, 0, 0, 0);
        }

        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, tex);
        gl.uniform1i(this.mainLoc.u_tex, 0);

        gl.activeTexture(gl.TEXTURE1);
        gl.bindTexture(gl.TEXTURE_2D, this.maskTex);
        gl.uniform1i(this.mainLoc.u_mask, 1);

        gl.bindBuffer(gl.ARRAY_BUFFER, this.posBuf);
        gl.bufferData(gl.ARRAY_BUFFER, d.vertexPositions[i], gl.DYNAMIC_DRAW);
        gl.enableVertexAttribArray(this.mainLoc.a_pos);
        gl.vertexAttribPointer(this.mainLoc.a_pos, 2, gl.FLOAT, false, 0, 0);

        gl.bindBuffer(gl.ARRAY_BUFFER, this.uvBuf);
        gl.bufferData(gl.ARRAY_BUFFER, d.vertexUvs[i], gl.STATIC_DRAW);
        gl.enableVertexAttribArray(this.mainLoc.a_uv);
        gl.vertexAttribPointer(this.mainLoc.a_uv, 2, gl.FLOAT, false, 0, 0);

        gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, this.idxBuf);
        gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, d.indices[i], gl.STATIC_DRAW);
        gl.drawElements(gl.TRIANGLES, d.indexCounts[i], gl.UNSIGNED_SHORT, 0);
      }
    }
  }

  window.LociLive2DEngine = Live2DStageEngine;
})();
