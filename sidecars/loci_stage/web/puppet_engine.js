/**
 * Method of Loci — Zero-Dependency 2.5D Layered Spring-Physics Puppet Renderer.
 *
 * Drives multi-layer PNG rigs (`personas/<id>/puppet/puppet.json`) with:
 * - Hierarchical head-on-body rigging + spring-damper pendulum twintails
 * - Sclera-clipped star-pupil gaze tracking (tracks cursor across the entire pane)
 * - Smooth procedural upper-eyelid blink curtain + animated eyelash arch + half-lid expressions
 * - Breathing chest/body motion, 2.5D depth parallax, tap reaction, expressions, zoom/pan
 * - Automatic pause on `document.hidden` for zero idle GPU/CPU drain
 */
(() => {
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
      throw new Error(`Puppet part HTTP ${resp.status}: ${url}`);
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
        img.onerror = () => reject(new Error(`Puppet decode failed: ${url}`));
        img.src = objUrl;
      });
    } finally {
      URL.revokeObjectURL(objUrl);
    }
  }

  // Bounded 5-persona / 128MB shared LRU pool so 5-member tea-time swaps avoid thrashing & VRAM bloat
  const PUPPET_ASSET_POOL = new Map();
  const MAX_PUPPET_POOL_SIZE = 5;
  const MAX_PUPPET_POOL_BYTES = 128 * 1024 * 1024;

  function _estimateImagesBytes(imagesMap) {
    let total = 0;
    if (!imagesMap) return 0;
    for (const img of imagesMap.values()) {
      if (!img) continue;
      const w = Number(img.width || img.naturalWidth || 0);
      const h = Number(img.height || img.naturalHeight || 0);
      total += w > 0 && h > 0 ? w * h * 4 : 0;
    }
    return total;
  }

  function _poolTotalBytes() {
    let total = 0;
    for (const entry of PUPPET_ASSET_POOL.values()) {
      total += Number(entry.bytes || 0);
    }
    return total;
  }

  function _closeImagesMap(imagesMap) {
    if (!imagesMap) return;
    for (const img of imagesMap.values()) {
      if (img && typeof img.close === "function") {
        try {
          img.close();
        } catch {}
      }
    }
    imagesMap.clear();
  }

  function _evictPuppetPoolIfNeeded(keepKey = "") {
    if (PUPPET_ASSET_POOL.size <= MAX_PUPPET_POOL_SIZE && _poolTotalBytes() <= MAX_PUPPET_POOL_BYTES) {
      return;
    }
    const candidates = Array.from(PUPPET_ASSET_POOL.entries())
      .filter(([k, entry]) => k !== keepKey && (entry.refCount || 0) <= 0)
      .sort((a, b) => (a[1].lastUsed || 0) - (b[1].lastUsed || 0));
    while (
      (PUPPET_ASSET_POOL.size > MAX_PUPPET_POOL_SIZE || _poolTotalBytes() > MAX_PUPPET_POOL_BYTES) &&
      candidates.length
    ) {
      const [evictKey, evictEntry] = candidates.shift();
      PUPPET_ASSET_POOL.delete(evictKey);
      _closeImagesMap(evictEntry.images);
    }
  }

  class LociPuppetEngine {
    static clearAssetPool() {
      for (const entry of PUPPET_ASSET_POOL.values()) {
        _closeImagesMap(entry.images);
      }
      PUPPET_ASSET_POOL.clear();
    }

    constructor(canvas, options = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d", { alpha: true });
      this.eyeBuf = document.createElement("canvas");
      this.eyeCtx = this.eyeBuf.getContext("2d", { alpha: true });
      this.interactive = options.interactive !== false;
      this.maxFps = Number(options.maxFps) > 0 ? Number(options.maxFps) : 0;

      this.manifest = null;
      this.images = new Map();
      this.personaKey = "";
      this._poolKey = "";
      this._loadSeq = 0;
      this._destroyed = false;
      this._cachedRect = null;
      this._rectDirty = true;
      this._resizeObserver = null;
      this.expressions = [];
      this.exprIdx = 0;
      this.poses = [];
      this.manualPoseIdx = 0; // 0 = auto-linked with expression, 1..N = pinned manual pose

      // Smooth crossfade state for v2 multi-pose bodies & v2 face expression packs
      this.currentPoseId = "default";
      this.prevPoseId = "default";
      this.poseBlend = 1.0;
      this.poseBounce = 0.0;
      this.currentFaceKey = "";
      this.prevFaceKey = "";
      this.faceBlend = 1.0;
      this.blinkVal = 0.0;

      this.rafId = 0;
      this.lastTime = 0;
      this.elapsed = 0;
      this.activity = "idle";
      this.liveMood = null;
      this._lastMoodStamp = 0;
      this.reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches || false;

      // Camera (normalized zoom: 1.0 = full top-anchored portrait fit)
      this.zoom = 1.0;
      this.panX = 0;
      this.panY = 0;

      // Pointer & smoothed head/eye targets
      this.targetX = 0;
      this.targetY = 0;
      this.smoothX = 0;
      this.smoothY = 0;
      this.prevHeadDeg = 0;

      // Spring-damper physics for left & right twintails + optional wagging tail
      this.twAngleL = 0;
      this.twVelL = 0;
      this.twAngleR = 0;
      this.twVelR = 0;
      this.tailAngle = 0;
      this.tailVel = 0;
      this.tailPhase = 0;
      this.tailDrag = 0;

      // Blink, lid, tap, and zone-based interaction state
      this.blinkTimer = 2.2;
      this.blinkPhase = 0;
      this.smoothLid = 0;
      this.tapImpulse = 0;
      this.talkPulse = 0;
      this.bodyJump = 0;
      this.blushAlpha = 0;
      this.targetBlush = 0;

      // Live drag reaction offsets (decays smoothly back to neutral on release)
      this.interactHeadDeg = 0;
      this.interactShiftX = 0;
      this.interactShiftY = 0;
      this.bodyAvoidDeg = 0;
      this.twDragL = 0;
      this.twDragR = 0;
      this.patEnergy = 0;
      this.reactionOverride = null; // { id, label, mouth, lid, tilt, blush, ttl }
      this.onReaction = null;

      // Pointer interaction (left-drag = interact with Angela; Shift+drag or right-drag = camera pan)
      this.pointerMode = ""; // "" | "interact" | "pan"
      this.dragStart = {
        x: 0,
        y: 0,
        lastX: 0,
        lastY: 0,
        panX: 0,
        panY: 0,
        zone: "air",
        moved: false,
        travel: 0,
      };

      this._bindEvents();
    }

    _computeCameraTransform(cw, ch, dpr) {
      const m = this.manifest || {};
      const defCam = m.default_camera || {};
      const centerX = typeof defCam.center_x === "number" ? defCam.center_x : 1058;
      const topY = typeof defCam.top_y === "number" ? defCam.top_y : 195;
      const bottomY = typeof defCam.bottom_y === "number" ? defCam.bottom_y : 1480;
      const frameW = typeof defCam.frame_width === "number" ? defCam.frame_width : 840;
      const topMarginFrac = typeof defCam.top_margin_frac === "number" ? defCam.top_margin_frac : 0.11;

      const spanH = Math.max(100, bottomY - topY);
      const scaleByH = (ch * (1.0 - topMarginFrac)) / spanH;
      const scaleByW = (cw * 0.94) / frameW;
      const baseScale = Math.max(0.01, Math.min(scaleByH, scaleByW));
      const scale = Math.max(0.01, baseScale * this.zoom);

      // Anchor headdress top cleanly below top overlay at zoom=1.0; zoom pivots smoothly around upper chest/face
      const baseOriginY = ch * topMarginFrac - topY * baseScale;
      const zoomPivotY = topY + spanH * 0.34;
      const pivotScreenY = baseOriginY + zoomPivotY * baseScale;
      const originX = cw * 0.5 - centerX * scale + this.panX * dpr;
      const originY = pivotScreenY - zoomPivotY * scale + this.panY * dpr;

      return { scale, originX, originY };
    }

    _getCanvasRect() {
      if (!this._cachedRect || this._rectDirty) {
        this._cachedRect = this.canvas.getBoundingClientRect();
        this._rectDirty = false;
      }
      return this._cachedRect;
    }

    _invalidateRect() {
      this._rectDirty = true;
    }

    setFpsCap(fps) {
      this.maxFps = Number(fps) > 0 ? Number(fps) : 0;
    }

    _screenToPuppet(clientX, clientY) {
      const rect = this._getCanvasRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const cw = Math.max(1, Math.round(rect.width * dpr));
      const ch = Math.max(1, Math.round(rect.height * dpr));
      const { scale, originX, originY } = this._computeCameraTransform(cw, ch, dpr);
      const sx = (clientX - rect.left) * dpr;
      const sy = (clientY - rect.top) * dpr;
      return {
        px: (sx - originX) / scale,
        py: (sy - originY) / scale,
      };
    }

    _inBox(px, py, box) {
      return Array.isArray(box) && box.length >= 4 && px >= box[0] && px <= box[2] && py >= box[1] && py <= box[3];
    }

    _getEyeMetrics() {
      const m = this.manifest || {};
      const eyesCfg = m.eyes || {};
      const hb = (m.parts && m.parts.head_base) || null;
      const fallbackMidX = hb ? hb.x + hb.w * 0.5 : 1058;
      const fallbackMidY = hb ? hb.y + hb.h * 0.68 : 498;
      const fallbackSpan = hb ? Math.max(80, hb.w * 0.35) : 152;
      const left = eyesCfg.left || {
        cx: fallbackMidX - fallbackSpan * 0.5,
        cy: fallbackMidY,
        rx: fallbackSpan * 0.256,
        ry: fallbackSpan * 0.197,
      };
      const right = eyesCfg.right || {
        cx: fallbackMidX + fallbackSpan * 0.5,
        cy: fallbackMidY,
        rx: fallbackSpan * 0.256,
        ry: fallbackSpan * 0.197,
      };
      const midX = (left.cx + right.cx) * 0.5;
      const midY = (left.cy + right.cy) * 0.5;
      const span = Math.max(40, Math.abs(right.cx - left.cx));
      const rx = ((left.rx || 39) + (right.rx || 39)) * 0.5;
      const ry = ((left.ry || 30) + (right.ry || 30)) * 0.5;
      return { left, right, midX, midY, span, rx, ry };
    }

    _hitTestZone(px, py) {
      const m = this.manifest || {};
      const custom = m.hit_zones;
      if (custom && typeof custom === "object") {
        if (this._hasPart("twintail_l") && this._inBox(px, py, custom.twintail_l)) return "twintail_l";
        if (this._hasPart("twintail_r") && this._inBox(px, py, custom.twintail_r)) return "twintail_r";
        if (this._hasPart("tail") && this._inBox(px, py, custom.tail)) return "tail";
        if (this._inBox(px, py, custom.head)) return "head";
        if (this._inBox(px, py, custom.cheek)) return "cheek";
        if (this._inBox(px, py, custom.body)) return "body";
        return "air";
      }

      const parts = m.parts || {};
      const twL = parts.twintail_l;
      const twR = parts.twintail_r;
      const hb = parts.head_base;
      const body = parts.body;
      const hp = m.head_pivot || (hb ? [hb.x + hb.w * 0.5, hb.y + hb.h * 0.93] : [1058, 612]);
      const em = this._getEyeMetrics();

      if (twL && this._hasPart("twintail_l")) {
        const pad = 28;
        const innerX = hb ? hb.x + hb.w * 0.18 : twL.x + twL.w;
        if (px >= twL.x - pad && px <= Math.min(twL.x + twL.w + 16, innerX) && py >= twL.y - pad && py <= twL.y + twL.h + pad) {
          return "twintail_l";
        }
      }
      if (twR && this._hasPart("twintail_r")) {
        const pad = 28;
        const innerX = hb ? hb.x + hb.w * 0.82 : twR.x;
        if (px >= Math.max(twR.x - 16, innerX) && px <= twR.x + twR.w + pad && py >= twR.y - pad && py <= twR.y + twR.h + pad) {
          return "twintail_r";
        }
      }

      if (hb) {
        const splitY = em.midY - em.ry * 1.43;
        const chinY = Math.max(hp[1] + 10, em.midY + em.ry * 4.1);
        const headPadX = hb.w * 0.08;
        if (px >= hb.x + headPadX && px <= hb.x + hb.w - headPadX && py >= hb.y - 25 && py <= splitY) {
          return "head";
        }
        const cheekPadX = hb.w * 0.14;
        if (px >= hb.x + cheekPadX && px <= hb.x + hb.w - cheekPadX && py > splitY && py <= chinY) {
          return "cheek";
        }
      }

      if (body) {
        const chinY = Math.max(hp[1] + 10, em.midY + em.ry * 4.1);
        if (px >= body.x - 40 && px <= body.x + body.w + 40 && py > chinY && py <= body.y + body.h + 20) {
          return "body";
        }
      }
      const tail = parts.tail;
      if (tail && this._hasPart("tail")) {
        const pad = 28;
        if (px >= tail.x - pad && px <= tail.x + tail.w + pad && py >= tail.y - pad && py <= tail.y + tail.h + pad) {
          return "tail";
        }
      }
      return "air";
    }

    _hasPart(name) {
      return Boolean(name && this.manifest && this.manifest.parts && this.manifest.parts[name] && this.images.has(name));
    }

    _setReaction(
      id,
      label,
      {
        face = "",
        mouth = "mouth_neutral",
        lid = 0,
        tilt = 0,
        blush = 0,
        happyEye = false,
        pose = "",
        fx = [],
        can_blink = true,
        ttl = 1.8,
      } = {}
    ) {
      const validFace = this._hasPart(face) ? face : "";
      this.reactionOverride = {
        id,
        label,
        face: validFace,
        mouth,
        lid: validFace ? 0 : lid,
        tilt,
        blush: validFace ? 0 : blush,
        happyEye: validFace ? false : happyEye,
        pose,
        fx: Array.isArray(fx) ? fx : [],
        can_blink,
        ttl,
      };
      if (typeof this.onReaction === "function") {
        this.onReaction(label);
      }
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

      this._onVisibility = () => {
        if (document.hidden) {
          this._stopLoop();
        } else if (this.manifest && !this._destroyed) {
          this._startLoop();
        }
      };
      document.addEventListener("visibilitychange", this._onVisibility);

      if (!this.interactive) return;

      this._onWinPointerMove = (e) => {
        if (!this.manifest) return;
        const rect = this._getCanvasRect();
        if (!rect.width || !rect.height) return;
        const cx = rect.left + rect.width * 0.5;
        const cy = rect.top + rect.height * 0.38;
        const nx = (e.clientX - cx) / Math.max(rect.width * 0.72, 150);
        const ny = -((e.clientY - cy) / Math.max(rect.height * 0.65, 150));
        this.targetX = Math.max(-1, Math.min(1, nx));
        this.targetY = Math.max(-1, Math.min(1, ny));

        if (!this.pointerMode) return;
        const dx = e.clientX - this.dragStart.x;
        const dy = e.clientY - this.dragStart.y;
        const stepDx = e.clientX - this.dragStart.lastX;
        const stepDy = e.clientY - this.dragStart.lastY;
        this.dragStart.lastX = e.clientX;
        this.dragStart.lastY = e.clientY;
        this.dragStart.travel += Math.hypot(stepDx, stepDy);
        if (Math.hypot(dx, dy) > 5) this.dragStart.moved = true;

        if (this.pointerMode === "pan") {
          this.panX = Math.max(-320, Math.min(320, this.dragStart.panX + dx));
          this.panY = Math.max(-420, Math.min(420, this.dragStart.panY + dy));
          return;
        }

        // Character interactive drag reactions by hit zone
        const zone = this.dragStart.zone;
        const normDx = Math.max(-1, Math.min(1, dx / 90));
        const normDy = Math.max(-1, Math.min(1, dy / 90));

        if (zone === "head") {
          // Gentle headpat rubbing -> blissful closed-eye smile + sparkles + happy tail wag
          this.patEnergy = Math.min(1, this.patEnergy + Math.abs(stepDx) * 0.016);
          this.interactHeadDeg = Math.max(-8, Math.min(8, normDx * 6.5));
          this.interactShiftY = Math.max(-4, Math.min(9, normDy * 4 + this.patEnergy * 5.5));
          this.twVelL += stepDx * 0.65;
          this.twVelR += stepDx * 0.55;
          this.tailVel += stepDx * 0.9;
          if (this.dragStart.travel > 12) {
            const isSophia = this._hasPart("body_fan_hide");
            this._setReaction("headpat", isSophia ? "SHY BLUSH" : "HEADPAT", {
              face: this._hasPart("face_bliss")
                ? "face_bliss"
                : this._hasPart("face_blush_shy")
                  ? "face_blush_shy"
                  : "face_happy_closed",
              mouth: "mouth_smile",
              lid: 1.0,
              happyEye: !isSophia,
              tilt: normDx * 3.0,
              blush: Math.min(0.75, 0.38 + this.patEnergy * 0.37),
              pose: this._hasPart("body_eager") ? "eager" : isSophia ? "fan_hide" : "default",
              fx: ["sparkle"],
              can_blink: isSophia,
              ttl: 1.8,
            });
          }
        } else if (zone === "tail") {
          // Gentle tail touch/drag -> lively wag + shy flustered/bliss reaction
          this.tailDrag = Math.max(-22, Math.min(22, normDy * 18 - normDx * 14));
          this.interactHeadDeg = Math.max(-6, Math.min(6, normDx * 4.5));
          if (this.dragStart.moved) {
            this._setReaction("tail_pet", "TAIL WAG", {
              face: this._hasPart("face_flustered") ? "face_flustered" : "face_happy_closed",
              mouth: "mouth_open",
              lid: 0.15,
              tilt: normDx * 3.5,
              blush: 0.65,
              pose: this._hasPart("body_eager") ? "eager" : "default",
              fx: ["sparkle"],
              can_blink: true,
              ttl: 2.0,
            });
          }
        } else if (zone === "twintail_l") {
          // Pull & swing left twintail directly -> annoyed pout + anger mark + crossed arms
          this.twDragL = Math.max(-24, Math.min(24, -normDx * 22 + normDy * 5));
          this.interactHeadDeg = Math.max(-7, Math.min(7, normDx * 5.5));
          if (this.dragStart.moved) {
            this._setReaction("pull_l", "TWINTAIL PULL", {
              face: "face_annoyed",
              mouth: "mouth_annoyed",
              lid: 0.32,
              tilt: normDx * 3.5,
              blush: 0.3,
              pose: "arms_crossed",
              fx: ["anger"],
              can_blink: true,
              ttl: 1.8,
            });
          }
        } else if (zone === "twintail_r") {
          // Pull & swing right twintail directly -> annoyed pout + anger mark + crossed arms
          this.twDragR = Math.max(-24, Math.min(24, -normDx * 22 - normDy * 5));
          this.interactHeadDeg = Math.max(-7, Math.min(7, normDx * 5.5));
          if (this.dragStart.moved) {
            const isSophia = this._hasPart("body_fan_hide");
            this._setReaction("pull_r", isSophia ? "FEATHER POUT" : "TWINTAIL PULL", {
              face: isSophia && this._hasPart("face_pout") ? "face_pout" : "face_annoyed",
              mouth: "mouth_annoyed",
              lid: 0.32,
              tilt: normDx * 3.5,
              blush: 0.3,
              pose: this._hasPart("body_point_command") ? "point_command" : "arms_crossed",
              fx: ["anger"],
              can_blink: true,
              ttl: 1.8,
            });
          }
        } else if (zone === "cheek") {
          // Cheek rub / pinch -> flustered tsundere blush + sweat drop
          this.interactHeadDeg = Math.max(-9, Math.min(9, normDx * 7.5));
          this.interactShiftX = Math.max(-10, Math.min(10, normDx * 8.5));
          this.interactShiftY = Math.max(-7, Math.min(7, normDy * 5.5));
          this.twVelL -= stepDx * 0.5;
          this.twVelR -= stepDx * 0.5;
          if (this.dragStart.moved) {
            const isSophia = this._hasPart("body_fan_hide");
            this._setReaction("cheek_rub", isSophia ? "SHY BLUSH" : "FLUSTERED", {
              face: isSophia && this._hasPart("face_blush_shy") ? "face_blush_shy" : "face_flustered",
              mouth: "mouth_open",
              lid: 0.25,
              tilt: normDx * 4.0,
              blush: 0.78,
              pose: isSophia ? "fan_hide" : "default",
              fx: isSophia ? [] : ["sweat"],
              can_blink: true,
              ttl: 2.0,
            });
          }
        } else if (zone === "body") {
          // Body touch -> cold scorn half-lid stare + crossed arms + gloom curtain
          this.bodyAvoidDeg = Math.max(-4.5, Math.min(4.5, -normDx * 3.8));
          this.interactHeadDeg = Math.max(-7, Math.min(7, -normDx * 5.5));
          this.twVelL -= stepDx * 0.45;
          this.twVelR += stepDx * 0.45;
          if (this.dragStart.moved) {
            this._setReaction("body_avoid", "SCORN", {
              face: "face_scorn",
              mouth: "mouth_annoyed",
              lid: 0.44,
              tilt: -normDx * 3.0,
              blush: 0.25,
              pose: this._hasPart("body_fan_hide") ? "fan_hide" : "arms_crossed",
              fx: ["gloom"],
              can_blink: true,
              ttl: 2.1,
            });
          }
        } else {
          // Dragging empty space gently nudges gaze/head
          this.interactHeadDeg = Math.max(-5, Math.min(5, -normDx * 4.5));
        }
      };

      this._onPointerDown = (e) => {
        if (!this.manifest) return;
        const isPan = e.button === 2 || (e.button === 0 && e.shiftKey);
        if (!isPan && e.button !== 0) return;

        const { px, py } = this._screenToPuppet(e.clientX, e.clientY);
        const zone = this._hitTestZone(px, py);
        this.pointerMode = isPan ? "pan" : "interact";
        this.dragStart = {
          x: e.clientX,
          y: e.clientY,
          lastX: e.clientX,
          lastY: e.clientY,
          panX: this.panX,
          panY: this.panY,
          zone,
          moved: false,
          travel: 0,
        };
        try {
          this.canvas.setPointerCapture(e.pointerId);
        } catch {}
      };

      this._onPointerUp = (e) => {
        if (!this.pointerMode) return;
        const mode = this.pointerMode;
        const { zone, moved } = this.dragStart;
        this.pointerMode = "";
        try {
          this.canvas.releasePointerCapture(e.pointerId);
        } catch {}

        if (mode === "pan") {
          if (moved) this._saveCamera();
          return;
        }

        // Release twintail pull tension into lively spring rebound!
        if (Math.abs(this.twDragL) > 2) {
          this.twVelL -= this.twDragL * 11.0;
          this.twAngleL = Math.max(-20, Math.min(20, this.twAngleL + this.twDragL * 0.65));
        }
        if (Math.abs(this.twDragR) > 2) {
          this.twVelR -= this.twDragR * 11.0;
          this.twAngleR = Math.max(-20, Math.min(20, this.twAngleR + this.twDragR * 0.65));
        }
        if (Math.abs(this.tailDrag) > 2) {
          this.tailVel -= this.tailDrag * 12.0;
        }
        this.twDragL = 0;
        this.twDragR = 0;
        this.tailDrag = 0;

        if (!moved) {
          this.triggerZoneTap(zone);
        }
      };

      this._onContextMenu = (e) => {
        if (this.manifest) e.preventDefault();
      };

      this._onWheel = (e) => {
        if (!this.manifest) return;
        // Do not hijack vertical panel scroll; require Ctrl/Meta + wheel to zoom puppet camera
        if (!e.ctrlKey && !e.metaKey) return;
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.09 : 0.92;
        this.zoom = Math.max(0.62, Math.min(3.2, this.zoom * factor));
        this._saveCamera();
      };

      window.addEventListener("pointermove", this._onWinPointerMove, { passive: true });
      this.canvas.addEventListener("pointerdown", this._onPointerDown);
      this.canvas.addEventListener("pointerup", this._onPointerUp);
      this.canvas.addEventListener("pointercancel", this._onPointerUp);
      this.canvas.addEventListener("contextmenu", this._onContextMenu);
      this.canvas.addEventListener("wheel", this._onWheel, { passive: false });
    }

    destroy() {
      this._destroyed = true;
      this.unload();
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
      if (this.interactive) {
        if (this._onWinPointerMove) window.removeEventListener("pointermove", this._onWinPointerMove);
        if (this._onPointerDown) this.canvas.removeEventListener("pointerdown", this._onPointerDown);
        if (this._onPointerUp) {
          this.canvas.removeEventListener("pointerup", this._onPointerUp);
          this.canvas.removeEventListener("pointercancel", this._onPointerUp);
        }
        if (this._onContextMenu) this.canvas.removeEventListener("contextmenu", this._onContextMenu);
        if (this._onWheel) this.canvas.removeEventListener("wheel", this._onWheel);
      }
    }

    _cameraKey() {
      return `loci_puppet_cam_v3:${this.personaKey}`;
    }

    _loadCamera() {
      const def = (this.manifest && this.manifest.default_camera) || {};
      this.zoom = typeof def.zoom === "number" ? def.zoom : 1.0;
      this.panX = 0;
      this.panY = 0;
      try {
        const raw = localStorage.getItem(this._cameraKey());
        if (raw) {
          const saved = JSON.parse(raw);
          if (typeof saved.zoom === "number") this.zoom = Math.max(0.62, Math.min(3.2, saved.zoom));
          if (typeof saved.panX === "number") this.panX = Math.max(-320, Math.min(320, saved.panX));
          if (typeof saved.panY === "number") this.panY = Math.max(-420, Math.min(420, saved.panY));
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
      const def = (this.manifest && this.manifest.default_camera) || {};
      this.zoom = typeof def.zoom === "number" ? def.zoom : 1.0;
      this.panX = 0;
      this.panY = 0;
      this._saveCamera();
    }

    setActivity(activity) {
      this.activity = activity || "idle";
    }

    setLiveMood(moodObj) {
      if (!moodObj || !moodObj.active || (moodObj.mood === "default" && !moodObj.pose)) {
        this.liveMood = null;
        return;
      }
      const stamp = Number(moodObj.updated_at || 0);
      if (stamp && stamp !== this._lastMoodStamp) {
        this._lastMoodStamp = stamp;
        // Inject lively spring impulse when a fresh conversation mood arrives
        this.twVelL += 42;
        this.twVelR -= 42;
      }
      this.liveMood = moodObj;
    }

    triggerZoneTap(zone) {
      if (zone === "head") {
        this.tapImpulse = 0.85;
        this.twVelL += 75;
        this.twVelR -= 75;
        this.tailVel += 160;
        const isSophia = this._hasPart("body_fan_hide");
        this._setReaction("head_tap", isSophia ? "SPARKLING" : "HEADPAT", {
          face: this._hasPart("face_bliss")
            ? "face_bliss"
            : isSophia && this._hasPart("face_sparkling")
              ? "face_sparkling"
              : "face_happy_closed",
          mouth: "mouth_smile",
          lid: isSophia ? 0.0 : 1.0,
          happyEye: !isSophia,
          tilt: 2.2,
          blush: 0.55,
          pose: this._hasPart("body_eager") ? "eager" : isSophia ? "fan_open" : "default",
          fx: ["sparkle"],
          can_blink: isSophia,
          ttl: 2.1,
        });
      } else if (zone === "tail") {
        this.tapImpulse = 0.8;
        this.tailVel += 220;
        this._setReaction("tail_tap", "TAIL WAG", {
          face: this._hasPart("face_sparkling") ? "face_sparkling" : "face_happy_closed",
          mouth: "mouth_smile",
          lid: 0.0,
          tilt: 3.0,
          blush: 0.45,
          pose: this._hasPart("body_cheer") ? "cheer" : "default",
          fx: ["sparkle"],
          can_blink: true,
          ttl: 2.2,
        });
      } else if (zone === "twintail_l") {
        this.tapImpulse = 0.7;
        this.twVelL += 165;
        this.twVelR -= 45;
        this._setReaction("tw_l_tap", "ANNOYED", {
          face: "face_annoyed",
          mouth: "mouth_annoyed",
          lid: 0.28,
          tilt: -3.2,
          blush: 0.25,
          pose: "arms_crossed",
          fx: ["anger"],
          can_blink: true,
          ttl: 2.0,
        });
      } else if (zone === "twintail_r") {
        this.tapImpulse = 0.7;
        this.twVelR -= 165;
        this.twVelL += 45;
        const isSophia = this._hasPart("body_fan_hide");
        this._setReaction("tw_r_tap", isSophia ? "POUT" : "ANNOYED", {
          face: isSophia && this._hasPart("face_pout") ? "face_pout" : "face_annoyed",
          mouth: "mouth_annoyed",
          lid: 0.28,
          tilt: 3.2,
          blush: 0.25,
          pose: this._hasPart("body_point_command") ? "point_command" : "arms_crossed",
          fx: isSophia ? [] : ["anger"],
          can_blink: true,
          ttl: 2.0,
        });
      } else if (zone === "cheek") {
        this.tapImpulse = 1.0;
        this.twVelL += 105;
        this.twVelR -= 105;
        const hasOhoho = this._hasPart("face_ohoho");
        this._setReaction("cheek_poke", hasOhoho ? "OHOHO" : "SMUG", {
          face: hasOhoho ? "face_ohoho" : "face_smug",
          mouth: hasOhoho ? "mouth_open" : "mouth_smug",
          lid: 0.34,
          tilt: 3.4,
          blush: 0.55,
          pose: hasOhoho && this._hasPart("body_fan_open") ? "fan_open" : "arms_crossed",
          fx: ["sparkle"],
          can_blink: !hasOhoho,
          ttl: 2.2,
        });
      } else if (zone === "body") {
        this.tapImpulse = 1.0;
        this.bodyJump = 1.0;
        this.twVelL += 140;
        this.twVelR -= 140;
        this._setReaction("body_tap", "SHOCKED", {
          face: "face_shocked",
          mouth: "mouth_open",
          lid: 0.0,
          tilt: -2.2,
          blush: 0.35,
          pose: "default",
          fx: ["sweat"],
          can_blink: true,
          ttl: 2.0,
        });
      } else {
        this.tapImpulse = 0.75;
        this.twVelL += 85;
        this.twVelR -= 85;
        const hasCurtsy = this._hasPart("body_curtsy");
        this._setReaction("tease", hasCurtsy ? "CURTSY" : "TEASING", {
          face: hasCurtsy && this._hasPart("face_gentle") ? "face_gentle" : "face_teasing",
          mouth: hasCurtsy ? "mouth_smile" : "mouth_smug",
          lid: 0.2,
          tilt: hasCurtsy ? 1.8 : 3.2,
          blush: 0.2,
          pose: hasCurtsy ? "curtsy" : "hands_on_hips",
          fx: ["sparkle"],
          can_blink: hasCurtsy,
          ttl: 2.0,
        });
      }
    }

    triggerTapReaction() {
      this.triggerZoneTap("cheek");
    }

    cycleExpression() {
      if (!this.expressions.length) return "";
      this.reactionOverride = null;
      this.exprIdx = (this.exprIdx + 1) % this.expressions.length;
      const exp = this.expressions[this.exprIdx];
      this.twVelL += 42;
      this.twVelR -= 42;
      return exp.label || exp.id || "Default";
    }

    cyclePose() {
      if (this.poses.length <= 1) return "";
      // 0 = Auto (follows expression), 1..N = pinned pose
      this.manualPoseIdx = (this.manualPoseIdx + 1) % (this.poses.length + 1);
      this.twVelL += 48;
      this.twVelR -= 48;
      if (this.manualPoseIdx === 0) return "Auto";
      const pose = this.poses[this.manualPoseIdx - 1];
      return (pose && (pose.label || pose.id)) || "Default";
    }

    _releasePoolRef() {
      if (this._poolKey && PUPPET_ASSET_POOL.has(this._poolKey)) {
        const entry = PUPPET_ASSET_POOL.get(this._poolKey);
        entry.refCount = Math.max(0, (entry.refCount || 1) - 1);
        entry.lastUsed = performance.now();
      }
      this._poolKey = "";
    }

    async loadPuppet(personaId, manifestUrl) {
      const loadSeq = ++this._loadSeq;
      const poolKey = `${personaId}::${manifestUrl}`;

      let manifest = null;
      let imagesMap = null;
      const cached = PUPPET_ASSET_POOL.get(poolKey);
      if (cached && cached.manifest && cached.images) {
        manifest = cached.manifest;
        imagesMap = cached.images;
        cached.lastUsed = performance.now();
      } else {
        const resp = await sidecarFetch(manifestUrl, { cache: "no-cache" });
        if (!resp.ok) throw new Error(`puppet.json fetch failed (${resp.status})`);
        if (this._destroyed || loadSeq !== this._loadSeq) return null;
        manifest = await resp.json();
        const parts = manifest && manifest.parts;
        if (!parts || !parts.head_base || !parts.body) {
          throw new Error("Invalid puppet.json manifest");
        }

        const qIdx = manifestUrl.indexOf("?");
        const cleanUrl = qIdx >= 0 ? manifestUrl.slice(0, qIdx) : manifestUrl;
        const qSuffix = qIdx >= 0 ? manifestUrl.slice(qIdx) : "";
        const base = cleanUrl.slice(0, cleanUrl.lastIndexOf("/") + 1);
        const entries = Object.entries(parts);
        const loaded = await Promise.all(
          entries.map(async ([name, meta]) => {
            const img = await loadImage(base + encodeURI(meta.file) + qSuffix);
            return [name, img];
          })
        );
        imagesMap = new Map(loaded);
        if (this._destroyed || loadSeq !== this._loadSeq) {
          if (!PUPPET_ASSET_POOL.has(poolKey)) {
            PUPPET_ASSET_POOL.set(poolKey, {
              manifest,
              images: imagesMap,
              bytes: _estimateImagesBytes(imagesMap),
              lastUsed: performance.now(),
              refCount: 0,
            });
            _evictPuppetPoolIfNeeded(poolKey);
          } else {
            _closeImagesMap(imagesMap);
          }
          return null;
        }
        if (PUPPET_ASSET_POOL.has(poolKey)) {
          _closeImagesMap(imagesMap);
          const raceWinner = PUPPET_ASSET_POOL.get(poolKey);
          manifest = raceWinner.manifest;
          imagesMap = raceWinner.images;
          raceWinner.lastUsed = performance.now();
        } else {
          PUPPET_ASSET_POOL.set(poolKey, {
            manifest,
            images: imagesMap,
            bytes: _estimateImagesBytes(imagesMap),
            lastUsed: performance.now(),
            refCount: 0,
          });
        }
      }

      this.unload();
      this.personaKey = personaId;
      this._poolKey = poolKey;
      const poolEntry = PUPPET_ASSET_POOL.get(poolKey);
      if (poolEntry) {
        poolEntry.refCount = (poolEntry.refCount || 0) + 1;
        poolEntry.lastUsed = performance.now();
      }
      _evictPuppetPoolIfNeeded(poolKey);

      this.manifest = manifest;
      this.images = imagesMap;
      this._rectDirty = true;
      this.expressions = Array.isArray(manifest.expressions) ? manifest.expressions : [];
      this.poses =
        Array.isArray(manifest.poses) && manifest.poses.length
          ? manifest.poses
          : [{ id: "default", label: "Default", part: "body" }];
      this.exprIdx = 0;
      this.manualPoseIdx = 0;
      this.currentPoseId = this.poses[0].id || "default";
      this.prevPoseId = this.currentPoseId;
      this.poseBlend = 1.0;
      this.currentFaceKey = "";
      this.prevFaceKey = "";
      this.faceBlend = 1.0;
      const initExp = this._activeExpression();
      if (initExp) {
        const initFace = initExp.face && this._hasPart(initExp.face) ? initExp.face : "";
        if (initFace) {
          this.currentFaceKey = initFace;
          this.prevFaceKey = initFace;
        }
        const initPose = this._desiredPoseId(initExp);
        if (initPose) {
          this.currentPoseId = initPose;
          this.prevPoseId = initPose;
        }
      }
      this._loadCamera();
      this._startLoop();

      return {
        expressions: this.expressions.map((e) => e.label || e.id),
        poses: this.poses.map((p) => p.label || p.id),
      };
    }

    unload() {
      this._stopLoop();
      this._releasePoolRef();
      this.manifest = null;
      this.images = new Map();
      this.expressions = [];
      this.poses = [];
      this.exprIdx = 0;
      this.manualPoseIdx = 0;
      this.pointerMode = "";
      this.twDragL = 0;
      this.twDragR = 0;
      this.tailDrag = 0;
      this.reactionOverride = null;
      if (this.ctx) {
        this.ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
      }
    }

    _startLoop() {
      if (this.rafId || document.hidden || !this.manifest || this._destroyed) return;
      this.lastTime = performance.now();
      let lastDrawAt = 0;
      const tick = (now) => {
        if (!this.manifest || document.hidden || this._destroyed) {
          this.rafId = 0;
          return;
        }
        if (this.maxFps > 0 && lastDrawAt > 0 && now - lastDrawAt < 1000 / this.maxFps) {
          this.rafId = requestAnimationFrame(tick);
          return;
        }
        lastDrawAt = now;
        const dt = Math.min(0.05, Math.max(0.001, (now - this.lastTime) / 1000));
        this.lastTime = now;
        this.elapsed += dt;
        this._stepPhysics(dt);
        this._render();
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

    _resolveLiveMoodExpression() {
      const lm = this.liveMood;
      if (!lm || !lm.active) return null;
      const nowSec = Date.now() / 1000;
      if (lm.expires_at && nowSec >= Number(lm.expires_at)) {
        this.liveMood = null;
        return null;
      }
      const targetId = String(lm.mood || "default").toLowerCase();
      const matched = this.expressions.find(
        (e) => String(e.id || "").toLowerCase() === targetId || String(e.label || "").toLowerCase() === targetId
      );
      const base = matched
        ? { ...matched }
        : { id: targetId, label: targetId, mouth: "mouth_neutral", lid: 0, tilt: 0, pose: "default", fx: [], can_blink: true };
      if (lm.pose) {
        base.pose = lm.pose;
      }
      if (Array.isArray(lm.fx)) {
        base.fx = lm.fx;
      }
      return base;
    }

    _activeExpression() {
      if (this.reactionOverride) {
        return this.reactionOverride;
      }
      const manual = this.expressions[this.exprIdx] || { id: "default", mouth: "mouth_neutral", lid: 0, tilt: 0 };
      if (manual.id !== "default") return manual;

      const liveExp = this._resolveLiveMoodExpression();
      const nowSec = Date.now() / 1000;
      const freshLiveMood = Boolean(
        liveExp && this.liveMood && this.liveMood.updated_at && nowSec - Number(this.liveMood.updated_at) < 10.0
      );

      // While thinking/tooling, honor a brand-new explicit mood first; otherwise show Serious + Thinking tablet pose
      if (this.activity === "thinking" || this.activity === "tooling") {
        if (freshLiveMood && liveExp) {
          return liveExp;
        }
        if (this._hasPart("face_serious")) {
          const thinkPose = this._hasPart("body_thinking") ? "thinking" : "arms_crossed";
          return { id: "busy", face: "face_serious", mouth: "mouth_neutral", lid: 0, tilt: 1.6, pose: thinkPose, fx: [], can_blink: true };
        }
        return { id: "busy", mouth: "mouth_neutral", lid: 0.14, tilt: 2.6 };
      }

      if (liveExp) {
        return liveExp;
      }

      // Passive fallback when no explicit conversation mood is active
      if (this.activity === "error") {
        if (this._hasPart("face_annoyed")) {
          return { id: "error", face: "face_annoyed", mouth: "mouth_annoyed", lid: 0, tilt: -2.8, pose: "arms_crossed", fx: ["anger"], can_blink: true };
        }
        return { id: "error", mouth: "mouth_annoyed", lid: 0.34, tilt: -2.8 };
      }
      if (this.activity === "done") {
        if (this._hasPart("face_smug")) {
          return { id: "done", face: "face_smug", mouth: "mouth_smug", lid: 0, tilt: 2.2, pose: "arms_crossed", fx: ["sparkle"], can_blink: true };
        }
        return { id: "done", mouth: "mouth_smile", lid: 0.06, tilt: -1.6 };
      }
      return manual;
    }

    _resolvePosePart(poseId) {
      const found = this.poses.find((p) => p.id === poseId);
      if (found && this._hasPart(found.part)) return found.part;
      return "body";
    }

    _resolvePoseOverlay(poseId) {
      const found = this.poses.find((p) => p.id === poseId);
      if (found && found.overlay && this._hasPart(found.overlay)) return found.overlay;
      return "";
    }

    _desiredPoseId(exp) {
      if (this.manualPoseIdx > 0 && this.poses[this.manualPoseIdx - 1]) {
        return this.poses[this.manualPoseIdx - 1].id;
      }
      if (exp && exp.pose && this.poses.some((p) => p.id === exp.pose)) {
        return exp.pose;
      }
      return "default";
    }

    _stepPhysics(dt) {
      const motion = this.reducedMotion ? 0.25 : 1.0;
      const lerp = 1 - Math.exp(-dt * 7.5);
      this.smoothX += (this.targetX - this.smoothX) * lerp;
      this.smoothY += (this.targetY - this.smoothY) * lerp;

      if (this.tapImpulse > 0) {
        this.tapImpulse = Math.max(0, this.tapImpulse - dt * 2.4);
      }
      if (this.bodyJump > 0) {
        this.bodyJump = Math.max(0, this.bodyJump - dt * 3.1);
      }
      if (this.poseBounce > 0) {
        this.poseBounce = Math.max(0, this.poseBounce - dt * 4.5);
      }

      // Decay interactive drag offsets smoothly once pointer is released
      const relax = 1 - Math.exp(-dt * 8.5);
      if (this.pointerMode !== "interact") {
        this.interactHeadDeg += (0 - this.interactHeadDeg) * relax;
        this.interactShiftX += (0 - this.interactShiftX) * relax;
        this.interactShiftY += (0 - this.interactShiftY) * relax;
        this.bodyAvoidDeg += (0 - this.bodyAvoidDeg) * relax;
        this.patEnergy = Math.max(0, this.patEnergy - dt * 0.9);
      }

      // Count down temporary click/drag reaction expression
      if (this.reactionOverride && this.pointerMode !== "interact") {
        this.reactionOverride.ttl -= dt;
        if (this.reactionOverride.ttl <= 0) {
          this.reactionOverride = null;
          if (typeof this.onReaction === "function") {
            this.onReaction("");
          }
        }
      }

      // Natural blinking
      this.blinkTimer -= dt;
      let blinkVal = 0;
      if (this.blinkTimer <= 0) {
        this.blinkPhase += dt * 9.5;
        if (this.blinkPhase >= Math.PI) {
          this.blinkPhase = 0;
          this.blinkTimer = 2.5 + Math.random() * 3.4;
        } else {
          blinkVal = Math.sin(this.blinkPhase);
        }
      }
      this.blinkVal = blinkVal;

      const exp = this._activeExpression();

      // Track v2 face expression crossfade (110ms)
      const desiredFace = exp && exp.face && this._hasPart(exp.face) ? exp.face : "";
      if (desiredFace !== this.currentFaceKey) {
        this.prevFaceKey = this.currentFaceKey;
        this.currentFaceKey = desiredFace;
        this.faceBlend = 0.0;
      }
      if (this.faceBlend < 1.0) {
        this.faceBlend = Math.min(1.0, this.faceBlend + dt * 9.0);
      }

      // Track v2 body pose crossfade (140ms) + subtle pose bounce
      const desiredPose = this._desiredPoseId(exp);
      if (desiredPose !== this.currentPoseId) {
        this.prevPoseId = this.currentPoseId;
        this.currentPoseId = desiredPose;
        this.poseBlend = 0.0;
        this.poseBounce = 1.0;
        this.twVelL += 52;
        this.twVelR -= 52;
      }
      if (this.poseBlend < 1.0) {
        this.poseBlend = Math.min(1.0, this.poseBlend + dt * 7.2);
      }

      const targetLid = Math.max(exp.lid || 0, blinkVal);
      this.smoothLid += (targetLid - this.smoothLid) * (1 - Math.exp(-dt * 22));

      this.targetBlush = typeof exp.blush === "number" ? exp.blush : 0;
      this.blushAlpha += (this.targetBlush - this.blushAlpha) * (1 - Math.exp(-dt * 7.5));

      // Subtle talking pulse during brief tap surprise or active thinking/tooling
      if (this.tapImpulse > 0.45 && (!this.reactionOverride || this.reactionOverride.id !== "head_tap")) {
        this.talkPulse = 1.0;
      } else if (this.activity === "tooling" || this.activity === "thinking") {
        this.talkPulse = Math.max(0, Math.sin(this.elapsed * 5.2) * 0.5 + 0.1);
      } else {
        this.talkPulse = 0;
      }

      // Head tilt & angular velocity driving twintail spring pendulums
      const phys = (this.manifest && this.manifest.physics) || {};
      const headTiltDeg = typeof phys.head_tilt_deg === "number" ? phys.head_tilt_deg : 4.8;
      const headIdleDeg = typeof phys.head_idle_deg === "number" ? phys.head_idle_deg : 1.4;
      const headDeg =
        (this.smoothX * -headTiltDeg + Math.sin(this.elapsed * 0.85) * headIdleDeg + (exp.tilt || 0) + this.interactHeadDeg) * motion;
      const headAngVel = (headDeg - this.prevHeadDeg) / dt;
      this.prevHeadDeg = headDeg;

      const k = phys.twintail_stiffness || 58.0;
      const c = phys.twintail_damping || 5.8;
      const baseMaxDeg = typeof phys.twintail_max_deg === "number" ? phys.twintail_max_deg : 14.0;
      const maxDeg = this.pointerMode === "interact" ? Math.max(22.0, baseMaxDeg) : baseMaxDeg;

      const swayWindL = Math.sin(this.elapsed * 1.65) * 1.6 * motion;
      const swayWindR = Math.sin(this.elapsed * 1.65 + 0.55) * 1.6 * motion;
      const gravityRestL = -headDeg * 0.55 + swayWindL + this.twDragL;
      const gravityRestR = -headDeg * 0.55 - swayWindR + this.twDragR;

      const accL = -k * (this.twAngleL - gravityRestL) - c * this.twVelL - headAngVel * 0.35;
      this.twVelL += accL * dt;
      this.twAngleL = Math.max(-maxDeg, Math.min(maxDeg, this.twAngleL + this.twVelL * dt));

      const accR = -k * (this.twAngleR - gravityRestR) - c * this.twVelR - headAngVel * 0.35;
      this.twVelR += accR * dt;
      this.twAngleR = Math.max(-maxDeg, Math.min(maxDeg, this.twAngleR + this.twVelR * dt));

      // Optional wagging tail spring physics driven by live mood & headpat energy
      if (this._hasPart("tail")) {
        const expId = String((exp && exp.id) || "default").toLowerCase();
        const isHappy =
          this.patEnergy > 0.25 ||
          ["happy_closed", "sparkling", "bliss", "excited", "headpat", "head_tap", "tail_tap", "tail_pet", "teasing", "smug", "done"].includes(expId);
        const isCurious = ["curious", "gentle", "eureka", "flustered"].includes(expId);
        const isDroopy = ["puppy_sad", "pout_teary", "dead_eyes", "scorn", "annoyed", "serious", "busy", "error"].includes(expId);

        let wagFreq = phys.tail_idle_freq || 4.4;
        let wagAmp = phys.tail_idle_amp || 6.0;
        let baseDeg = phys.tail_base_deg || 0.0;
        if (isHappy) {
          wagFreq = phys.tail_happy_freq || 11.8;
          wagAmp = phys.tail_happy_amp || 14.5;
          baseDeg = -5.5;
        } else if (isCurious) {
          wagFreq = 6.6;
          wagAmp = 8.8;
          baseDeg = -2.0;
        } else if (isDroopy) {
          wagFreq = 2.0;
          wagAmp = 2.2;
          baseDeg = 9.5;
        }

        this.tailPhase += dt * wagFreq * motion;
        const tailTarget = (baseDeg + Math.sin(this.tailPhase) * wagAmp + this.tailDrag) * motion;
        const tk = phys.tail_stiffness || 88.0;
        const tc = phys.tail_damping || 8.4;
        const tmax = phys.tail_max_deg || 26.0;
        const tAcc = -tk * (this.tailAngle - tailTarget) - tc * this.tailVel;
        this.tailVel += tAcc * dt;
        this.tailAngle = Math.max(-tmax, Math.min(tmax, this.tailAngle + this.tailVel * dt));
      }
    }

    _drawPart(ctx, name, dx = 0, dy = 0) {
      const meta = this.manifest.parts[name];
      const img = this.images.get(name);
      if (!meta || !img) return;
      ctx.drawImage(img, meta.x + dx, meta.y + dy, meta.w, meta.h);
    }

    _drawHappyClosedEye(ctx, side, cx, cy, alpha) {
      if (alpha <= 0.01) return;
      const dir = side === "l" ? -1 : 1; // outer corner direction
      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";

      // Soft warm shadow slightly beneath the happy smile arch
      ctx.strokeStyle = "rgba(148, 86, 80, 0.24)";
      ctx.lineWidth = 10.5;
      ctx.beginPath();
      ctx.moveTo(cx - 32, cy + 10);
      ctx.quadraticCurveTo(cx, cy - 13, cx + 32, cy + 10);
      ctx.stroke();

      // Main happy closed-eye arch matching Angela's dark brown-navy eyelash palette
      ctx.strokeStyle = "#361816";
      ctx.lineWidth = 7.4;
      ctx.beginPath();
      ctx.moveTo(cx - 33, cy + 8);
      ctx.quadraticCurveTo(cx, cy - 16, cx + 33, cy + 8);
      ctx.stroke();

      // Subtle dark lash core along crown of the smile arch
      ctx.strokeStyle = "#161a28";
      ctx.lineWidth = 4.2;
      ctx.beginPath();
      ctx.moveTo(cx - 22, cy + 2);
      ctx.quadraticCurveTo(cx, cy - 14, cx + 22, cy + 2);
      ctx.stroke();

      // Delicate outer lash flick
      ctx.strokeStyle = "#361816";
      ctx.lineWidth = 3.8;
      ctx.beginPath();
      ctx.moveTo(cx + dir * 29, cy + 6);
      ctx.lineTo(cx + dir * 38, cy + 1);
      ctx.stroke();
      ctx.restore();
    }

    _drawClippedEye(ctx, side, gazeX, gazeY, lid, happyEye = false) {
      const scName = `eye_sclera_${side}`;
      const irName = `eye_iris_${side}`;
      const laName = `eye_lash_${side}`;
      const scMeta = this.manifest.parts[scName];
      const irMeta = this.manifest.parts[irName];
      const laMeta = this.manifest.parts[laName];
      const scImg = this.images.get(scName);
      const irImg = this.images.get(irName);
      const laImg = this.images.get(laName);
      if (!scMeta || !irMeta || !scImg || !irImg) return;

      const clampedLid = Math.max(0, Math.min(1, lid));
      const eyeCenter = scMeta.center || [scMeta.x + scMeta.w * 0.5, scMeta.y + scMeta.h * 0.5];

      // 1-3. Render sclera + iris + eyelid curtain ONLY while eye is at least partially open;
      //      at full closure (>= 0.94) skip sclera completely so ZERO stray white/iris pixels peek out!
      if (clampedLid < 0.94) {
        const pad = 16;
        const bw = scMeta.w + pad * 2;
        const bh = scMeta.h + pad * 2;
        if (this.eyeBuf.width !== bw || this.eyeBuf.height !== bh) {
          this.eyeBuf.width = bw;
          this.eyeBuf.height = bh;
        }
        const ec = this.eyeCtx;
        ec.clearRect(0, 0, bw, bh);

        const ox = scMeta.x - pad;
        const oy = scMeta.y - pad;

        ec.globalCompositeOperation = "source-over";
        ec.drawImage(scImg, pad, pad, scMeta.w, scMeta.h);

        ec.globalCompositeOperation = "source-atop";
        ec.drawImage(irImg, irMeta.x - ox + gazeX, irMeta.y - oy + gazeY, irMeta.w, irMeta.h);

        if (clampedLid > 0.01) {
          const lidBottomY = pad + scMeta.h * Math.min(1.12, clampedLid * 1.12);
          ec.fillStyle = this.manifest.skin_color || "#f8eae5";
          ec.fillRect(0, 0, bw, lidBottomY);
          if (clampedLid < 0.88) {
            ec.fillStyle = "rgba(155, 110, 120, 0.22)";
            ec.fillRect(0, lidBottomY, bw, 3);
          }
        }
        ec.globalCompositeOperation = "source-over";
        ctx.drawImage(this.eyeBuf, ox, oy);
      }

      // 4. Eyelash arch vs. smooth happy closed-eye smile arch (`⌒ ⌒`)
      const happyBlend = happyEye ? Math.max(0, Math.min(1, (clampedLid - 0.52) / 0.36)) : 0;
      if (laMeta && laImg && happyBlend < 0.99) {
        const dropPx = clampedLid * (scMeta.h * 0.78);
        const scaleY = 1.0 - clampedLid * 0.56;
        const anchorY = laMeta.y + laMeta.h * 0.35 + dropPx;
        ctx.save();
        ctx.globalAlpha = 1.0 - happyBlend;
        ctx.translate(laMeta.x + laMeta.w * 0.5, anchorY);
        ctx.scale(1.0, scaleY);
        ctx.drawImage(laImg, -laMeta.w * 0.5, -laMeta.h * 0.35, laMeta.w, laMeta.h);
        ctx.restore();
      }
      if (happyBlend > 0.01) {
        this._drawHappyClosedEye(ctx, side, eyeCenter[0], eyeCenter[1] - 2, happyBlend);
      }
    }

    _drawBlush(ctx) {
      if (this.blushAlpha < 0.02) return;
      const alpha = Math.min(0.75, this.blushAlpha);
      const em = this._getEyeMetrics();
      const anchors = (this.manifest && this.manifest.fx_anchors) || {};
      const pts =
        Array.isArray(anchors.blush) && anchors.blush.length
          ? anchors.blush
          : [
              [em.left.cx - em.rx * 0.38, em.left.cy + em.ry * 1.26],
              [em.right.cx + em.rx * 0.38, em.right.cy + em.ry * 1.26],
            ];
      const radX = Math.max(14, em.rx * 0.87);
      const radY = Math.max(8, em.ry * 0.63);
      for (const [cx, cy] of pts) {
        const grad = ctx.createRadialGradient(cx, cy, Math.max(2, radX * 0.12), cx, cy, radX);
        grad.addColorStop(0, `rgba(255, 114, 136, ${alpha * 0.45})`);
        grad.addColorStop(1, "rgba(255, 114, 136, 0)");
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.ellipse(cx, cy, radX, radY, 0, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    _drawOverlayBlink(ctx, blinkVal) {
      if (blinkVal < 0.08) return;
      const skin = (this.manifest && this.manifest.skin_color) || "#f8eae5";
      const eyesCfg = (this.manifest && this.manifest.eyes) || {};
      const entries = [
        ["l", eyesCfg.left || { cx: 981, cy: 498, rx: 39, ry: 30 }],
        ["r", eyesCfg.right || { cx: 1133, cy: 498, rx: 39, ry: 30 }],
      ];
      const clamped = Math.min(1.0, blinkVal);
      const ec = this.eyeCtx;
      ctx.save();
      for (const [side, eye] of entries) {
        const topY = (typeof eye.lash_y === "number" ? eye.lash_y : eye.cy - eye.ry) - 4;
        const botY = (typeof eye.close_y === "number" ? eye.close_y : eye.cy + eye.ry * 0.65) + 6;
        const spanH = Math.max(12, botY - topY);
        const curY = topY + spanH * clamped;

        // Soft-feathered eyelid curtain rendered in eyeBuf so skin blends seamlessly with zero hard patch edges
        const pad = 18;
        const rxEff = eye.rx + 4;
        const ryEff = Math.max(eye.ry + 4, (botY - topY) * 0.54);
        const cxEff = eye.cx;
        const cyEff = (topY + botY) * 0.5;
        const bw = Math.ceil((rxEff + pad) * 2);
        const bh = Math.ceil((ryEff + pad) * 2);
        if (this.eyeBuf.width < bw || this.eyeBuf.height < bh) {
          this.eyeBuf.width = Math.max(this.eyeBuf.width, bw);
          this.eyeBuf.height = Math.max(this.eyeBuf.height, bh);
        }
        const ox = cxEff - rxEff - pad;
        const oy = cyEff - ryEff - pad;
        ec.clearRect(0, 0, bw, bh);
        ec.save();
        ec.globalCompositeOperation = "source-over";
        ec.fillStyle = skin;
        const localCurY = curY - oy;
        const localTopY = Math.max(0, topY - 8 - oy);
        ec.fillRect(0, localTopY, bw, Math.max(0, localCurY - localTopY + 3));
        if (clamped < 0.92) {
          ec.fillStyle = "rgba(140, 100, 118, 0.14)";
          ec.fillRect(0, localCurY, bw, 2.5);
        }
        // Soft elliptical radial feather mask (fully opaque inside eye opening, smooth fade along outer rim)
        ec.globalCompositeOperation = "destination-in";
        ec.save();
        ec.translate(cxEff - ox, cyEff - oy);
        ec.scale(rxEff, ryEff);
        const rad = ec.createRadialGradient(0, 0, 0.68, 0, 0, 1.08);
        rad.addColorStop(0.0, "rgba(0,0,0,1)");
        rad.addColorStop(0.82, "rgba(0,0,0,0.96)");
        rad.addColorStop(1.0, "rgba(0,0,0,0)");
        ec.fillStyle = rad;
        ec.beginPath();
        ec.arc(0, 0, 1.1, 0, Math.PI * 2);
        ec.fill();
        ec.restore();
        ec.restore();

        ctx.drawImage(this.eyeBuf, 0, 0, bw, bh, ox, oy, bw, bh);

        // Prefer the character's authentic extracted upper eyelash sprite when present for Live2D-grade blink!
        const laName = `eye_lash_${side}`;
        const laMeta = this.manifest && this.manifest.parts && this.manifest.parts[laName];
        const laImg = this.images.get(laName);
        if (laMeta && laImg && clamped > 0.16) {
          const lashAlpha = Math.min(1.0, (clamped - 0.16) / 0.24);
          const scaleY = 1.0 - clamped * 0.56;
          const targetAnchorY = curY - 1.5;
          ctx.save();
          ctx.globalAlpha = lashAlpha;
          ctx.translate(laMeta.x + laMeta.w * 0.5, targetAnchorY);
          ctx.scale(1.0, scaleY);
          ctx.drawImage(laImg, -laMeta.w * 0.5, -laMeta.h * 0.42, laMeta.w, laMeta.h);
          ctx.restore();
        } else if (clamped > 0.25) {
          // Smooth tapered curve fallback for minimal puppets without extracted lash sprites
          const lineAlpha = Math.min(1.0, (clamped - 0.25) / 0.35);
          const curveSag = -2.5 + clamped * 6.0;
          ctx.save();
          ctx.globalAlpha = lineAlpha;
          ctx.strokeStyle = "#261a24";
          ctx.lineWidth = Math.max(2.6, Math.min(4.4, eye.ry * 0.22));
          ctx.lineCap = "round";
          ctx.beginPath();
          ctx.moveTo(eye.cx - eye.rx + 4, curY - 2.0);
          ctx.quadraticCurveTo(eye.cx, curY + curveSag, eye.cx + eye.rx - 4, curY - 2.0);
          ctx.stroke();
          ctx.restore();
        }
      }
      ctx.restore();
    }

    _drawExpressionFX(ctx, fxList) {
      if (!Array.isArray(fxList) || fxList.length === 0) return;
      const t = this.elapsed;
      const em = this._getEyeMetrics();
      const anchors = (this.manifest && this.manifest.fx_anchors) || {};
      const scaleK = em.span / 152.0;

      for (const fx of fxList) {
        if (fx === "gloom") {
          // Cinematic anime upper-face shadow veil + vertical gloom lines
          const gc = Array.isArray(anchors.gloom) ? anchors.gloom : [em.midX, em.midY - em.span * 0.35];
          const grx = em.span * 0.88;
          const gry = em.span * 0.51;
          ctx.save();
          const grad = ctx.createLinearGradient(0, gc[1] - gry * 0.77, 0, gc[1] + gry * 0.96);
          grad.addColorStop(0, "rgba(28, 32, 58, 0.34)");
          grad.addColorStop(0.65, "rgba(28, 32, 58, 0.14)");
          grad.addColorStop(1, "rgba(28, 32, 58, 0)");
          ctx.fillStyle = grad;
          ctx.beginPath();
          ctx.ellipse(gc[0], gc[1], grx, gry, 0, 0, Math.PI * 2);
          ctx.fill();
          ctx.strokeStyle = "rgba(32, 38, 68, 0.24)";
          ctx.lineWidth = Math.max(1.5, 2.4 * scaleK);
          for (const off of [-0.67, -0.55, 0.55, 0.67]) {
            const gx = gc[0] + em.span * off;
            ctx.beginPath();
            ctx.moveTo(gx, gc[1] - gry * 0.42);
            ctx.lineTo(gx, gc[1] + gry * 0.55);
            ctx.stroke();
          }
          ctx.restore();
        } else if (fx === "sweat") {
          // Animated anime sweat drop near right temple
          const dropPhase = (t * 0.9) % 1.0;
          const dy = dropPhase * 14 * scaleK;
          const alpha = dropPhase < 0.8 ? 0.92 : (1.0 - dropPhase) * 4.6;
          const sc = Array.isArray(anchors.sweat)
            ? anchors.sweat
            : [em.right.cx + em.rx * 0.95, em.midY - em.ry * 2.33];
          const sx = sc[0];
          const sy = sc[1] + dy;
          ctx.save();
          ctx.globalAlpha = Math.max(0, Math.min(1, alpha));
          ctx.translate(sx, sy);
          ctx.scale(scaleK, scaleK);
          ctx.fillStyle = "#b9ecff";
          ctx.strokeStyle = "#3f8cb5";
          ctx.lineWidth = 3.2;
          ctx.beginPath();
          ctx.moveTo(0, -16);
          ctx.bezierCurveTo(13, 2, 12, 18, 0, 18);
          ctx.bezierCurveTo(-12, 18, -13, 2, 0, -16);
          ctx.fill();
          ctx.stroke();
          ctx.fillStyle = "#ffffff";
          ctx.beginPath();
          ctx.ellipse(-3.5, 6, 2.5, 4.5, -0.3, 0, Math.PI * 2);
          ctx.fill();
          ctx.restore();
        } else if (fx === "anger") {
          // Pulsing anime anger vein mark on right forehead
          const pulse = 1.0 + Math.sin(t * 9.0) * 0.1;
          const ac = Array.isArray(anchors.anger)
            ? anchors.anger
            : [em.right.cx + em.rx * 0.9, em.midY - em.ry * 3.87];
          ctx.save();
          ctx.translate(ac[0], ac[1]);
          ctx.scale(pulse * scaleK, pulse * scaleK);
          ctx.strokeStyle = "#e84a5f";
          ctx.lineWidth = 4.6;
          ctx.lineCap = "round";
          for (let i = 0; i < 4; i++) {
            ctx.save();
            ctx.rotate((i * Math.PI) / 2 + 0.35);
            ctx.beginPath();
            ctx.moveTo(5, -14);
            ctx.quadraticCurveTo(5, -5, 14, -5);
            ctx.stroke();
            ctx.restore();
          }
          ctx.restore();
        } else if (fx === "sparkle") {
          // Twinkling 4-point anime sparkles around face
          const stars =
            Array.isArray(anchors.sparkle) && anchors.sparkle.length
              ? anchors.sparkle
              : [
                  { x: em.midX - em.span * 1.06, y: em.midY - em.span * 0.42, r: 15 * scaleK, phase: 0.0, color: "#ffe680" },
                  { x: em.midX + em.span * 1.08, y: em.midY - em.span * 0.59, r: 17 * scaleK, phase: 1.8, color: "#7ff5d4" },
                  { x: em.midX + em.span * 0.91, y: em.midY + em.span * 0.18, r: 12 * scaleK, phase: 3.4, color: "#ffe680" },
                ];
          for (const st of stars) {
            const twinkle = 0.45 + 0.55 * Math.abs(Math.sin(t * 3.2 + (st.phase || 0)));
            const r = (st.r || 15 * scaleK) * (0.75 + 0.3 * twinkle);
            ctx.save();
            ctx.globalAlpha = twinkle * 0.88;
            ctx.translate(st.x, st.y);
            ctx.rotate(Math.sin(t * 1.4 + (st.phase || 0)) * 0.2);
            ctx.fillStyle = st.color || "#ffe680";
            ctx.beginPath();
            ctx.moveTo(0, -r);
            ctx.quadraticCurveTo(0, 0, r, 0);
            ctx.quadraticCurveTo(0, 0, 0, r);
            ctx.quadraticCurveTo(0, 0, -r, 0);
            ctx.quadraticCurveTo(0, 0, 0, -r);
            ctx.fill();
            ctx.restore();
          }
        }
      }
    }

    _render() {
      const ctx = this.ctx;
      const m = this.manifest;
      if (!ctx || !m) return;

      const rect = this._getCanvasRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const cw = Math.max(1, Math.round(rect.width * dpr));
      const ch = Math.max(1, Math.round(rect.height * dpr));
      if (this.canvas.width !== cw || this.canvas.height !== ch) {
        this.canvas.width = cw;
        this.canvas.height = ch;
      }

      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, cw, ch);

      const motion = this.reducedMotion ? 0.25 : 1.0;
      const isBusy = this.activity === "thinking" || this.activity === "tooling";
      const breathSpeed = isBusy ? 2.5 : 1.65;
      const breath = Math.sin(this.elapsed * breathSpeed) * motion;
      const tapNod = Math.sin(this.tapImpulse * Math.PI) * motion;
      const jumpLift = -Math.sin(this.bodyJump * Math.PI) * 14.0 * motion;
      const poseBounceLift = -Math.sin(this.poseBounce * Math.PI) * 7.5 * motion;

      // Map 2048x2048 puppet space into viewport using top-anchored framing (never clips headdress!)
      const { scale, originX, originY } = this._computeCameraTransform(cw, ch, dpr);

      ctx.save();
      ctx.translate(originX, originY);
      ctx.scale(scale, scale);

      // ── 1. Body Layer (subtle breathing + pose crossfade + startled bounce / lean away) ──
      const bp = m.body_pivot || [1058, 1020];
      const bodyTiltRad =
        ((this.smoothX * 1.1 + Math.sin(this.elapsed * 0.7) * 0.5 + this.bodyAvoidDeg) * motion * Math.PI) / 180;
      const breathScaleY = 1.0 + breath * 0.0065;
      const breathScaleX = 1.0 - breath * 0.0025;
      const totalBodyLift = jumpLift + poseBounceLift;
      const breathLiftY = -breath * 3.8 + totalBodyLift;

      const curBodyPart = this._resolvePosePart(this.currentPoseId);
      const prevBodyPart = this._resolvePosePart(this.prevPoseId);
      const curPoseOverlay = this._resolvePoseOverlay(this.currentPoseId);
      const prevPoseOverlay = this._resolvePoseOverlay(this.prevPoseId);

      // Precompute hierarchical head transform anchored directly to the transformed body neck pivot
      // so head NEVER detaches or slides like a floating mask over the neck/collar/fan!
      const phys = m.physics || {};
      const hp = m.head_pivot || [1058, 612];
      const exp = this._activeExpression();
      const headTiltDeg = typeof phys.head_tilt_deg === "number" ? phys.head_tilt_deg : 4.8;
      const headIdleDeg = typeof phys.head_idle_deg === "number" ? phys.head_idle_deg : 1.4;
      const headShiftScaleX = typeof phys.head_shift_x === "number" ? phys.head_shift_x : 2.8;
      const headShiftScaleY = typeof phys.head_shift_y === "number" ? phys.head_shift_y : 2.2;
      const headTurnCoeff = typeof phys.head_turn_scale === "number" ? phys.head_turn_scale : 0.014;
      const backParallaxScale = typeof phys.back_parallax_scale === "number" ? phys.back_parallax_scale : 1.0;

      // Exact neck-pivot displacement produced by body tilt + breathing scale + bounce
      const relNeckX = (hp[0] - bp[0]) * breathScaleX;
      const relNeckY = (hp[1] - bp[1]) * breathScaleY;
      const cosB = Math.cos(bodyTiltRad);
      const sinB = Math.sin(bodyTiltRad);
      const neckWorldDx = relNeckX * cosB - relNeckY * sinB - (hp[0] - bp[0]);
      const neckWorldDy = relNeckX * sinB + relNeckY * cosB - (hp[1] - bp[1]) + totalBodyLift;

      // When a foreground pose prop sits right against the lower face (e.g. fan_hide), keep head motion cohesive with it
      const isFacePropOverlay = Boolean(curPoseOverlay && this.currentPoseId === "fan_hide");
      const propDamp = isFacePropOverlay ? 0.55 : 1.0;
      const localHeadDeg =
        (this.smoothX * -headTiltDeg + Math.sin(this.elapsed * 0.85) * headIdleDeg + (exp.tilt || 0) + this.interactHeadDeg) *
        motion *
        propDamp;
      const headRad = bodyTiltRad + (localHeadDeg * Math.PI) / 180;
      const headShiftX = neckWorldDx + (this.smoothX * headShiftScaleX + this.interactShiftX * 0.45) * motion * propDamp;
      const headShiftY =
        neckWorldDy + (-breath * 0.8 + (-this.smoothY * headShiftScaleY + tapNod * 5.0 + this.interactShiftY * 0.45) * propDamp) * motion;
      const headTurnScaleX = 1.0 - Math.abs(this.smoothX) * headTurnCoeff * motion;
      const backParallaxX = -this.smoothX * 7.0 * backParallaxScale * motion;
      const backParallaxY = this.smoothY * 3.0 * backParallaxScale * motion;
      const twBehindBody = Boolean(phys.twintail_behind_body);

      const drawTwintails = () => {
        for (const [tName, angDeg] of [
          ["twintail_l", this.twAngleL],
          ["twintail_r", this.twAngleR],
        ]) {
          const tm = m.parts[tName];
          if (!tm) continue;
          const piv = tm.pivot || [tm.x + tm.w * 0.5, tm.y];
          ctx.save();
          ctx.translate(piv[0] + backParallaxX, piv[1] + backParallaxY);
          ctx.rotate((angDeg * Math.PI) / 180);
          ctx.translate(-piv[0], -piv[1]);
          this._drawPart(ctx, tName, 0, 0);
          ctx.restore();
        }
      };

      // ── 0. Optional Back Long Hair / Twintails Behind Body (for waist-length hair behind shoulders/jacket) ──
      if (twBehindBody) {
        ctx.save();
        ctx.translate(hp[0] + headShiftX, hp[1] + headShiftY);
        ctx.rotate(headRad);
        ctx.scale(headTurnScaleX, 1.0);
        ctx.translate(-hp[0], -hp[1]);
        drawTwintails();
        ctx.restore();
      }

      ctx.save();
      ctx.translate(bp[0], bp[1] + totalBodyLift);
      ctx.rotate(bodyTiltRad);
      ctx.scale(breathScaleX, breathScaleY);
      ctx.translate(-bp[0], -bp[1]);
      // Optional wagging dog/animal tail rendered right behind body, inheriting torso breathing & bounce
      if (this._hasPart("tail")) {
        const tm = m.parts.tail;
        const tpiv = tm.pivot || [tm.x + 18, tm.y + tm.h * 0.5];
        ctx.save();
        ctx.translate(tpiv[0], tpiv[1]);
        ctx.rotate((this.tailAngle * Math.PI) / 180);
        ctx.translate(-tpiv[0], -tpiv[1]);
        this._drawPart(ctx, "tail", 0, 0);
        ctx.restore();
      }
      if (this.poseBlend < 0.99 && prevBodyPart !== curBodyPart) {
        ctx.save();
        ctx.globalAlpha = 1.0 - this.poseBlend;
        this._drawPart(ctx, prevBodyPart, 0, 0);
        ctx.restore();
        ctx.save();
        ctx.globalAlpha = this.poseBlend;
        this._drawPart(ctx, curBodyPart, 0, 0);
        ctx.restore();
      } else {
        this._drawPart(ctx, curBodyPart, 0, 0);
      }
      ctx.restore();

      // ── 2. Head Group (anchored on neck pivot, follows breath + gaze tilt + touch reactions) ──
      ctx.save();
      ctx.translate(hp[0] + headShiftX, hp[1] + headShiftY);
      ctx.rotate(headRad);
      ctx.scale(headTurnScaleX, 1.0);
      ctx.translate(-hp[0], -hp[1]);

      // 2A. Back Twintails (spring-physics children of head, tucked behind ribbons!)
      if (!twBehindBody) {
        drawTwintails();
      }

      // 2B. Head Base (face, side-locks, ears, frilled maid headdress + mint ribbons)
      this._drawPart(ctx, "head_base", 0, 0);

      // Determine whether v2 face expression pack is active or blending with default gaze-tracked face
      const curFaceAlpha = this.currentFaceKey ? this.faceBlend : 0;
      const prevFaceAlpha = this.prevFaceKey && this.faceBlend < 0.99 ? 1.0 - this.faceBlend : 0;
      const totalOverlayAlpha = Math.min(1.0, curFaceAlpha + prevFaceAlpha);
      const liveEyeAlpha = 1.0 - totalOverlayAlpha;

      // 2C. Live gaze-tracked eyes, blush, mouth & parallax bangs (when in Default or crossfading)
      if (liveEyeAlpha > 0.01) {
        const eyesCfg = m.eyes || { max_dx: 11.5, max_dy: 7.5 };
        const facePx = typeof phys.face_parallax_x === "number" ? phys.face_parallax_x : 4.2;
        const facePy = typeof phys.face_parallax_y === "number" ? phys.face_parallax_y : 3.0;
        const bangsPx = typeof phys.bangs_parallax_x === "number" ? phys.bangs_parallax_x : 3.4;
        const bangsPy = typeof phys.bangs_parallax_y === "number" ? phys.bangs_parallax_y : 1.6;
        const faceParallaxX = this.smoothX * facePx * motion;
        const faceParallaxY = -this.smoothY * facePy * motion;
        const gazeX = this.smoothX * (eyesCfg.max_dx || 11.5);
        const gazeY = -this.smoothY * (eyesCfg.max_dy || 7.5);

        ctx.save();
        ctx.globalAlpha = liveEyeAlpha;
        ctx.save();
        ctx.translate(faceParallaxX, faceParallaxY);
        this._drawBlush(ctx);
        this._drawClippedEye(ctx, "l", gazeX, gazeY, this.smoothLid, Boolean(exp.happyEye));
        this._drawClippedEye(ctx, "r", gazeX, gazeY, this.smoothLid, Boolean(exp.happyEye));

        let mouthKey = exp.mouth || "mouth_neutral";
        if (this.tapImpulse > 0.45 && exp.id !== "head_tap" && exp.id !== "headpat" && m.parts.mouth_open) {
          mouthKey = "mouth_open";
        } else if (this.talkPulse > 0.45 && exp.id === "busy" && m.parts.mouth_open) {
          mouthKey = "mouth_open";
        }
        this._drawPart(ctx, mouthKey, faceParallaxX * 0.18, faceParallaxY * 0.15);
        ctx.restore();

        const bangsParallaxX = this.smoothX * bangsPx * motion;
        const bangsParallaxY = -this.smoothY * bangsPy * motion;
        this._drawPart(ctx, "bangs", bangsParallaxX, bangsParallaxY);
        ctx.restore();
      }

      // 2D. v2 Multi-Expression Aligned Face Overlays (zero seam drift + natural blinking!)
      if (prevFaceAlpha > 0.01 && this.prevFaceKey) {
        ctx.save();
        ctx.globalAlpha = prevFaceAlpha;
        this._drawPart(ctx, this.prevFaceKey, 0, 0);
        ctx.restore();
      }
      if (curFaceAlpha > 0.01 && this.currentFaceKey) {
        ctx.save();
        ctx.globalAlpha = curFaceAlpha;
        this._drawPart(ctx, this.currentFaceKey, 0, 0);
        ctx.restore();
      }

      if (totalOverlayAlpha > 0.5 && exp.can_blink !== false && this.blinkVal > 0.08) {
        this._drawOverlayBlink(ctx, this.blinkVal);
        if (this._hasPart("bangs")) {
          this._drawPart(ctx, "bangs", 0, 0);
        }
      }

      // 2E. Lightweight Canvas 2D Emotion FX Overlays (gloom, sweat, anger, sparkle)
      this._drawExpressionFX(ctx, exp.fx);

      ctx.restore();

      // ── 3. Optional Foreground Pose Overlay (e.g. raised hand touching chin in front of hair) ──
      if (curPoseOverlay || (this.poseBlend < 0.99 && prevPoseOverlay)) {
        ctx.save();
        ctx.translate(bp[0], bp[1] + totalBodyLift);
        ctx.rotate(bodyTiltRad);
        ctx.scale(breathScaleX, breathScaleY);
        ctx.translate(-bp[0], -bp[1]);
        if (this.poseBlend < 0.99 && prevPoseOverlay !== curPoseOverlay) {
          if (prevPoseOverlay) {
            ctx.save();
            ctx.globalAlpha = 1.0 - this.poseBlend;
            this._drawPart(ctx, prevPoseOverlay, 0, 0);
            ctx.restore();
          }
          if (curPoseOverlay) {
            ctx.save();
            ctx.globalAlpha = this.poseBlend;
            this._drawPart(ctx, curPoseOverlay, 0, 0);
            ctx.restore();
          }
        } else if (curPoseOverlay) {
          this._drawPart(ctx, curPoseOverlay, 0, 0);
        }
        ctx.restore();
      }

      ctx.restore();
    }
  }

  window.LociPuppetEngine = LociPuppetEngine;
})();
