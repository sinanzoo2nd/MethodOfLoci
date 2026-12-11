/**
 * Method of Loci — Persona Stage Sidecar Frontend Controller.
 *
 * Polls `/api/snapshot` (metadata-only, zero reasoning text), drives the WebGL2 Live2D
 * or avatar/emotion stage, handles one-click persona hotswap, renders context compaction,
 * KV cache hit rate, and Fail-Closed quota bars.
 */
(() => {
  const ACTIVE_POLL_MS = 1600;
  const HIDDEN_POLL_MS = 15000;

  const $ = (id) => document.getElementById(id);

  const rawSearch =
    (typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === "string" &&
      window.__ANTIGRAVITY_SIDECAR_SEARCH__) ||
    window.location.search;
  const urlParams = new URLSearchParams(rawSearch);

  function currentConversationId() {
    return (
      (window.sidecar && window.sidecar.conversationId) ||
      urlParams.get("conversationId") ||
      urlParams.get("conversation_id") ||
      ""
    );
  }

  function sidecarFetch(path, init = {}) {
    if (window.sidecar && typeof window.sidecar.fetch === "function") {
      return window.sidecar.fetch(path, init);
    }
    const headers = new Headers(init.headers || {});
    const tok = urlParams.get("token");
    if (tok && !headers.has("X-Sidecar-Token")) {
      headers.set("X-Sidecar-Token", tok);
    }
    return window.fetch(path, { ...init, headers });
  }

  const state = {
    etag: "",
    snap: null,
    activeVisualSig: "",
    switching: false,
    pollTimer: 0,
    toastTimer: 0,
    live2dEngine: null,
    puppetEngine: null,
    live2dFailedUrl: "",
    puppetFailedUrl: "",
  };

  const els = {
    modelLabel: $("model-label"),
    activityPill: $("activity-pill"),
    activityLabel: $("activity-label"),
    btnRefresh: $("btn-refresh"),

    stageViewport: $("stage-viewport"),
    live2dCanvas: $("live2d-canvas"),
    puppetCanvas: $("puppet-canvas"),
    mediaStage: $("media-stage"),
    stageImg: $("stage-img"),
    stagePlaceholder: $("stage-placeholder"),
    placeholderInitial: $("placeholder-initial"),
    stagePersonaName: $("stage-persona-name"),
    stageModeTag: $("stage-mode-tag"),
    stageToolLine: $("stage-tool-line"),
    stageExprLabel: $("stage-expr-label"),
    btnExpr: $("btn-expr"),
    btnPose: $("btn-pose"),
    btnCamReset: $("btn-cam-reset"),
    btnLinkLive2d: $("btn-link-live2d"),

    switcherCount: $("switcher-count"),
    switcherGrid: $("switcher-grid"),

    ctxPct: $("ctx-pct"),
    ctxMeter: $("ctx-meter"),
    ctxMeterFill: $("ctx-meter-fill"),
    ctxTokens: $("ctx-tokens"),
    ctxCheckpoints: $("ctx-checkpoints"),

    kvLastPct: $("kv-last-pct"),
    kvMeter: $("kv-meter"),
    kvMeterFill: $("kv-meter-fill"),
    kvSession: $("kv-session"),
    kvSaved: $("kv-saved"),

    quotaTier: $("quota-tier"),
    quotaBody: $("quota-body"),

    footConv: $("foot-conv"),
    toast: $("toast"),

    dialog: $("live2d-dialog"),
    form: $("live2d-form"),
    dialogPersonaLabel: $("dialog-persona-label"),
    pathInput: $("live2d-path-input"),
    dialogError: $("live2d-dialog-error"),
    btnDialogClose: $("btn-dialog-close"),
    btnLive2dUnlink: $("btn-live2d-unlink"),
    btnLive2dCancel: $("btn-live2d-cancel"),
  };

  function showToast(msg) {
    if (!msg) return;
    els.toast.textContent = msg;
    els.toast.classList.remove("hidden");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      els.toast.classList.add("hidden");
    }, 2600);
  }

  function formatTokens(n) {
    const num = Number(n || 0);
    if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
    if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`;
    return String(num);
  }

  function formatResetCountdown(isoStr) {
    if (!isoStr) return "";
    const ts = Date.parse(isoStr);
    if (Number.isNaN(ts)) return "";
    const diffSec = Math.max(0, Math.floor((ts - Date.now()) / 1000));
    const h = Math.floor(diffSec / 3600);
    const m = Math.floor((diffSec % 3600) / 60);
    if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
    return `${m}m`;
  }

  function ensureEngine() {
    if (!state.live2dEngine && window.LociLive2DEngine) {
      state.live2dEngine = new window.LociLive2DEngine(els.live2dCanvas);
    }
    return state.live2dEngine;
  }

  function ensurePuppetEngine() {
    if (!state.puppetEngine && window.LociPuppetEngine) {
      state.puppetEngine = new window.LociPuppetEngine(els.puppetCanvas);
      state.puppetEngine.onReaction = (label) => {
        els.stageExprLabel.textContent = label ? `REACT · ${label}` : "";
      };
    }
    return state.puppetEngine;
  }

  function resolveStageImageUrl(visuals, activity) {
    const stage = visuals && visuals.stage ? visuals.stage : {};
    const orderMap = {
      thinking: ["thinking", "idle"],
      tooling: ["tooling", "thinking", "idle"],
      done: ["done", "happy", "idle"],
      error: ["error", "annoyed", "idle"],
      idle: ["idle"],
    };
    const prefs = orderMap[activity] || ["idle"];
    for (const key of prefs) {
      if (stage[key]) return { url: stage[key], label: `STAGE · ${key.toUpperCase()}` };
    }
    if (visuals && visuals.avatar_url) {
      return {
        url: visuals.avatar_url,
        label: visuals.avatar_is_gif ? "GIF AVATAR" : "PNG AVATAR",
      };
    }
    return { url: "", label: "NO AVATAR" };
  }

  async function syncVisualStage(activePersona, telemetry, runtime) {
    const activity = (telemetry && telemetry.activity) || "idle";
    els.stageViewport.dataset.state = activity;

    if (!activePersona) {
      els.stagePersonaName.textContent = "페르소나 없음";
      els.stageModeTag.textContent = "EMPTY";
      els.live2dCanvas.classList.add("hidden");
      els.puppetCanvas.classList.add("hidden");
      els.mediaStage.classList.remove("hidden");
      els.stageImg.classList.add("hidden");
      els.stagePlaceholder.classList.remove("hidden");
      els.placeholderInitial.textContent = "?";
      els.btnExpr.classList.add("hidden");
      if (els.btnPose) els.btnPose.classList.add("hidden");
      els.btnCamReset.classList.add("hidden");
      return;
    }

    els.stagePersonaName.textContent = activePersona.display_name || activePersona.id;
    const vis = activePersona.visuals || {};

    // 1. Live2D WebGL2 stage (.model3.json/.moc3)
    if (vis.mode === "live2d" && vis.live2d && vis.live2d.model_url && state.live2dFailedUrl !== vis.live2d.model_url) {
      const sig = `live2d:${activePersona.id}:${vis.live2d.model_url}`;
      const eng = ensureEngine();
      if (eng) {
        eng.setActivity(activity);
        if (state.activeVisualSig !== sig) {
          if (state.puppetEngine) state.puppetEngine.unload();
          state.activeVisualSig = sig;
          els.mediaStage.classList.add("hidden");
          els.puppetCanvas.classList.add("hidden");
          els.live2dCanvas.classList.remove("hidden");
          els.stageModeTag.textContent = "LIVE2D LOADING";
          els.stageExprLabel.textContent = "";
          try {
            const info = await eng.loadModel(activePersona.id, vis.live2d.model_url, {
              preferLocalVendor: Boolean(runtime && runtime.vendor_cubism_core),
            });
            els.stageModeTag.textContent = "LIVE2D WEBGL";
            if (els.btnPose) els.btnPose.classList.add("hidden");
            els.btnCamReset.classList.remove("hidden");
            if (info.expressions && info.expressions.length > 0) {
              els.btnExpr.classList.remove("hidden");
            } else {
              els.btnExpr.classList.add("hidden");
            }
            return;
          } catch (err) {
            state.live2dFailedUrl = vis.live2d.model_url;
            state.activeVisualSig = "";
            showToast(`Live2D 로드 실패 — 폴백 전환 (${err.message})`);
          }
        } else {
          return;
        }
      }
    }

    // 2. Built-in 2.5D Spring-Physics Puppet stage (personas/<id>/puppet/puppet.json)
    if (vis.mode === "puppet" && vis.puppet && vis.puppet.manifest_url && state.puppetFailedUrl !== vis.puppet.manifest_url) {
      const sig = `puppet:${activePersona.id}:${vis.puppet.manifest_url}`;
      const peng = ensurePuppetEngine();
      if (peng) {
        peng.setActivity(activity);
        if (state.activeVisualSig !== sig) {
          if (state.live2dEngine) state.live2dEngine.unloadModel();
          state.activeVisualSig = sig;
          els.mediaStage.classList.add("hidden");
          els.live2dCanvas.classList.add("hidden");
          els.puppetCanvas.classList.remove("hidden");
          els.stageModeTag.textContent = "2.5D LOADING";
          els.stageExprLabel.textContent = "";
          try {
            const info = await peng.loadPuppet(activePersona.id, vis.puppet.manifest_url);
            els.stageModeTag.textContent = "2.5D PUPPET";
            els.btnCamReset.classList.remove("hidden");
            if (info.expressions && info.expressions.length > 1) {
              els.btnExpr.classList.remove("hidden");
            } else {
              els.btnExpr.classList.add("hidden");
            }
            if (els.btnPose) {
              if (info.poses && info.poses.length > 1) {
                els.btnPose.classList.remove("hidden");
              } else {
                els.btnPose.classList.add("hidden");
              }
            }
            return;
          } catch (err) {
            state.puppetFailedUrl = vis.puppet.manifest_url;
            state.activeVisualSig = "";
            showToast(`2.5D 퍼펫 로드 실패 (${err.message})`);
          }
        } else {
          return;
        }
      }
    }

    // 3. Fallback to emotion stage image or SSOT avatar
    if (state.live2dEngine) {
      state.live2dEngine.unloadModel();
    }
    if (state.puppetEngine) {
      state.puppetEngine.unload();
    }
    els.live2dCanvas.classList.add("hidden");
    els.puppetCanvas.classList.add("hidden");
    els.mediaStage.classList.remove("hidden");
    els.btnExpr.classList.add("hidden");
    if (els.btnPose) els.btnPose.classList.add("hidden");
    els.btnCamReset.classList.add("hidden");
    els.stageExprLabel.textContent = "";

    const media = resolveStageImageUrl(vis, activity);
    const mediaSig = `media:${activePersona.id}:${media.url}`;
    els.stageModeTag.textContent = media.label;

    if (media.url) {
      if (state.activeVisualSig !== mediaSig) {
        state.activeVisualSig = mediaSig;
        els.stageImg.src = media.url;
        els.stageImg.alt = `${activePersona.display_name || activePersona.id} 아바타`;
      }
      els.stageImg.classList.remove("hidden");
      els.stagePlaceholder.classList.add("hidden");
    } else {
      state.activeVisualSig = mediaSig;
      els.stageImg.classList.add("hidden");
      els.stagePlaceholder.classList.remove("hidden");
      const ch = (activePersona.display_name || activePersona.id || "?").trim().charAt(0).toUpperCase();
      els.placeholderInitial.textContent = ch || "?";
    }
  }

  function renderSwitcher(personas) {
    const list = Array.isArray(personas) ? personas : [];
    els.switcherCount.textContent = `${list.length}`;
    els.switcherGrid.textContent = "";

    for (const p of list) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "persona-btn";
      btn.setAttribute("aria-pressed", p.is_active ? "true" : "false");
      btn.disabled = state.switching;

      const bar = document.createElement("span");
      bar.className = "persona-btn-bar";
      bar.setAttribute("aria-hidden", "true");

      const textWrap = document.createElement("span");
      textWrap.className = "persona-btn-text";

      const nameEl = document.createElement("span");
      nameEl.className = "persona-btn-name";
      nameEl.textContent = p.display_name || p.id;

      const idEl = document.createElement("span");
      idEl.className = "persona-btn-id";
      idEl.textContent = p.id;

      textWrap.append(nameEl, idEl);
      btn.append(bar, textWrap);

      if (p.has_live2d) {
        const tag = document.createElement("span");
        tag.className = "persona-btn-tag";
        tag.textContent = "L2D";
        btn.append(tag);
      } else if (p.has_puppet) {
        const tag = document.createElement("span");
        tag.className = "persona-btn-tag";
        tag.textContent = "2.5D";
        btn.append(tag);
      }

      btn.addEventListener("click", () => {
        if (!state.switching) {
          switchPersona(p.id, Boolean(p.is_active));
        }
      });
      els.switcherGrid.append(btn);
    }
  }

  function renderTelemetry(telemetry) {
    const t = telemetry || {};
    const activity = t.activity || "idle";
    els.activityPill.dataset.state = activity;
    els.activityLabel.textContent = activity.toUpperCase();
    els.modelLabel.textContent = t.model_label || "Waiting for session";

    const prog = t.progress || {};
    if (prog.last_tool && (activity === "tooling" || activity === "thinking")) {
      els.stageToolLine.textContent = `TOOL · ${prog.last_tool}`;
    } else if (t.available) {
      els.stageToolLine.textContent = `0-HOOK · STEP ${prog.steps || 0}`;
    } else {
      els.stageToolLine.textContent = "0-HOOK · READY";
    }

    // Context compaction gauge
    const ctx = t.context || {};
    const compPct = Number(ctx.compaction_pct || 0);
    els.ctxPct.textContent = `${compPct.toFixed(1)}%`;
    els.ctxMeter.setAttribute("aria-valuenow", String(Math.round(compPct)));
    els.ctxMeterFill.style.width = `${Math.min(100, Math.max(0, compPct))}%`;
    els.ctxMeterFill.classList.toggle("warn", compPct >= 75 && compPct < 90);
    els.ctxMeterFill.classList.toggle("danger", compPct >= 90);
    els.ctxTokens.textContent = `${formatTokens(ctx.tokens)} / ${formatTokens(ctx.compaction_threshold || 200000)}`;
    els.ctxCheckpoints.textContent = `CHK ${ctx.checkpoint_count || 0} · T${prog.turns || 0}`;

    // KV Cache hit rate
    const kv = t.kv_cache || {};
    const lastHit = Number(kv.last_hit_pct || 0);
    const sessHit = Number(kv.session_hit_pct || 0);
    els.kvLastPct.textContent = `${lastHit.toFixed(1)}%`;
    els.kvMeter.setAttribute("aria-valuenow", String(Math.round(lastHit)));
    els.kvMeterFill.style.width = `${Math.min(100, Math.max(0, lastHit))}%`;
    els.kvSession.textContent = `누적 ${sessHit.toFixed(1)}%`;
    els.kvSaved.textContent = `READ ${formatTokens(kv.total_cache_read)}`;

    const cid = t.conversation_id || "";
    els.footConv.textContent = cid ? `SESSION ${cid.slice(0, 8)}` : "NO SESSION";
  }

  function renderQuota(quota, telemetry) {
    const q = quota || {};
    const activeModel = String((telemetry && telemetry.model) || "").toLowerCase();
    els.quotaBody.textContent = "";

    if (!q.available || !Array.isArray(q.buckets) || q.buckets.length === 0) {
      els.quotaTier.textContent = "FAIL-CLOSED";
      els.quotaTier.className = "tier-pill closed";
      const p = document.createElement("p");
      p.className = "quota-closed";
      const reason = q.reason || "unavailable";
      p.textContent = `할당량 API 미연결 (${reason}) — 추측 수치를 표시하지 않습니다.`;
      els.quotaBody.append(p);
      return;
    }

    els.quotaTier.textContent = q.tier || "LIVE";
    els.quotaTier.className = "tier-pill live";

    for (const b of q.buckets) {
      const pct = Number(b.remaining_pct ?? 0);
      const isCurrentFamily =
        (b.family === "Gemini" && (activeModel.includes("gemini") || activeModel.includes("orchestrator"))) ||
        (b.family === "Claude" && activeModel.includes("claude")) ||
        (b.family === "GPT" && activeModel.includes("gpt"));

      const row = document.createElement("div");
      row.className = "quota-row";

      const head = document.createElement("div");
      head.className = "quota-row-head";

      const fam = document.createElement("span");
      fam.className = `quota-family${isCurrentFamily ? " active-family" : ""}`;
      fam.textContent = isCurrentFamily ? `${b.family} ●` : b.family;

      const meta = document.createElement("span");
      meta.className = "quota-meta";
      const cd = formatResetCountdown(b.reset_time);
      meta.textContent = cd ? `${pct.toFixed(1)}% · ${cd}` : `${pct.toFixed(1)}%`;

      head.append(fam, meta);

      const track = document.createElement("div");
      track.className = "meter-track";
      track.setAttribute("role", "progressbar");
      track.setAttribute("aria-label", `${b.family} 잔여 할당량`);
      track.setAttribute("aria-valuemin", "0");
      track.setAttribute("aria-valuemax", "100");
      track.setAttribute("aria-valuenow", String(Math.round(pct)));

      const fill = document.createElement("div");
      fill.className = "meter-fill";
      if (pct <= 15) fill.classList.add("danger");
      else if (pct <= 35) fill.classList.add("warn");
      fill.style.width = `${Math.min(100, Math.max(0, pct))}%`;

      track.append(fill);
      row.append(head, track);
      els.quotaBody.append(row);
    }
  }

  async function switchPersona(personaId, isResync = false) {
    state.switching = true;
    renderSwitcher(state.snap ? state.snap.personas : []);
    try {
      const res = await sidecarFetch("/api/switch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ persona_id: personaId }),
      });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      state.etag = "";
      state.live2dFailedUrl = "";
      state.puppetFailedUrl = "";
      showToast(
        isResync
          ? `활성 페르소나 강제 재동기화: ${data.display_name || personaId}`
          : `활성 페르소나 전환: ${data.display_name || personaId}`
      );
      await poll({ force: true });
    } catch (err) {
      showToast(`전환 실패: ${err.message}`);
    } finally {
      state.switching = false;
      if (state.snap) renderSwitcher(state.snap.personas);
    }
  }

  async function saveLive2DLink(modelPath) {
    const active = state.snap && state.snap.active_persona;
    if (!active) return;
    els.dialogError.classList.add("hidden");
    try {
      const res = await sidecarFetch("/api/live2d/link", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ persona_id: active.id, model_path: modelPath }),
      });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      state.etag = "";
      state.activeVisualSig = "";
      state.live2dFailedUrl = "";
      els.dialog.close();
      showToast(data.linked ? "Live2D 모델 연결 완료" : "Live2D 모델 연결 해제");
      await poll({ force: true });
    } catch (err) {
      els.dialogError.textContent = err.message;
      els.dialogError.classList.remove("hidden");
    }
  }

  async function poll({ force = false, forceQuota = false } = {}) {
    clearTimeout(state.pollTimer);
    try {
      const cid = currentConversationId();
      const qs = new URLSearchParams();
      if (cid) qs.set("conversationId", cid);
      if (forceQuota) qs.set("forceQuota", "1");

      const headers = {};
      if (state.etag && !force) headers["If-None-Match"] = state.etag;
      if (document.hidden) headers["X-Sidecar-Background-Poll"] = "1";

      const res = await sidecarFetch(`/api/snapshot?${qs.toString()}`, { method: "GET", headers });
      if (res.status === 304) {
        // Unchanged; keep countdown fresh if quota is live
        if (state.snap && state.snap.quota && state.snap.quota.available) {
          renderQuota(state.snap.quota, state.snap.telemetry);
        }
      } else if (res.ok) {
        const nextEtag = res.headers.get("ETag") || "";
        const data = await res.json();
        state.etag = nextEtag;
        state.snap = data;

        renderTelemetry(data.telemetry);
        renderQuota(data.quota, data.telemetry);
        renderSwitcher(data.personas);
        await syncVisualStage(data.active_persona, data.telemetry, data.runtime);
      }
    } catch {
      // Silent retry on next poll tick
    } finally {
      const interval = document.hidden ? HIDDEN_POLL_MS : ACTIVE_POLL_MS;
      state.pollTimer = setTimeout(() => poll(), interval);
    }
  }

  // Event bindings
  els.btnRefresh.addEventListener("click", () => {
    state.etag = "";
    state.puppetFailedUrl = "";
    state.live2dFailedUrl = "";
    state.activeVisualSig = "";
    poll({ force: true, forceQuota: true });
  });

  els.btnExpr.addEventListener("click", async () => {
    if (state.activeVisualSig.startsWith("puppet:") && state.puppetEngine) {
      const name = state.puppetEngine.cycleExpression();
      els.stageExprLabel.textContent = name ? `EXP · ${name}` : "";
      return;
    }
    if (state.live2dEngine) {
      const name = await state.live2dEngine.cycleExpression();
      els.stageExprLabel.textContent = name ? `EXP · ${name}` : "";
    }
  });

  if (els.btnPose) {
    els.btnPose.addEventListener("click", () => {
      if (state.activeVisualSig.startsWith("puppet:") && state.puppetEngine) {
        const name = state.puppetEngine.cyclePose();
        els.stageExprLabel.textContent = name ? `POSE · ${name}` : "";
      }
    });
  }

  els.btnCamReset.addEventListener("click", () => {
    if (state.activeVisualSig.startsWith("puppet:") && state.puppetEngine) {
      state.puppetEngine.resetCamera();
      showToast("카메라 위치 초기화");
      return;
    }
    if (state.live2dEngine) {
      state.live2dEngine.resetCamera();
      showToast("카메라 위치 초기화");
    }
  });

  els.stageImg.addEventListener("click", () => {
    // Replay animated GIF on click by cache-busting query
    if (els.stageImg.src && els.stageImg.src.includes("/api/media/")) {
      const base = els.stageImg.src.split("?")[0];
      els.stageImg.src = `${base}?t=${Date.now()}`;
    }
  });

  els.btnLinkLive2d.addEventListener("click", () => {
    const active = state.snap && state.snap.active_persona;
    if (!active) return;
    els.dialogPersonaLabel.textContent = `${active.display_name} (${active.id})`;
    const curPath = (active.visuals && active.visuals.live2d && active.visuals.live2d.model_path) || "";
    els.pathInput.value = curPath;
    els.dialogError.classList.add("hidden");
    els.dialog.showModal();
    els.pathInput.focus();
  });

  els.btnDialogClose.addEventListener("click", () => els.dialog.close());
  els.btnLive2dCancel.addEventListener("click", () => els.dialog.close());
  els.btnLive2dUnlink.addEventListener("click", () => saveLive2DLink(""));
  els.form.addEventListener("submit", (e) => {
    e.preventDefault();
    saveLive2DLink(els.pathInput.value);
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      poll({ force: false });
    }
  });

  // Respect system/host dark preference change events per modern-web-guidance
  const mqDark = window.matchMedia?.("(prefers-color-scheme: dark)");
  if (mqDark && typeof mqDark.addEventListener === "function") {
    mqDark.addEventListener("change", () => {
      document.documentElement.style.colorScheme = "dark";
    });
  }

  poll({ force: true, forceQuota: true });
})();
