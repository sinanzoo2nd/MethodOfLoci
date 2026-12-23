/**
 * Method of Loci — Persona Stage Sidecar Frontend Controller.
 *
 * Polls `/api/snapshot` (metadata-only, zero reasoning text), drives the WebGL2 Live2D
 * or avatar/emotion stage, handles one-click persona hotswap, renders context compaction,
 * KV cache hit rate, and Fail-Closed quota bars.
 */
(() => {
  const ACTIVE_POLL_MS = 1600;
  const SSE_BACKUP_POLL_MS = 30000;
  const HIDDEN_POLL_MS = 15000;
  const SSE_OPEN_TIMEOUT_MS = 6000;
  const SSE_CHANNEL_NAME = "loci-stage-events";
  const SSE_LEADER_TTL_MS = 10000;
  const SSE_LEADER_PING_MS = 4000;
  const SPOTLIGHT_HOLD_MS = 4500;
  const CASUAL_BASE_HOLD_MS = 800;
  const CASUAL_CHAR_HOLD_MS = 60;
  const CASUAL_MIN_HOLD_MS = 1400;
  const CASUAL_MAX_HOLD_MS = 6500;
  const WIDE_PANEL_MIN_PX = 600;
  const LEGACY_MAX_PARTICIPANTS_FALLBACK = 4;

  function getCouncilCaps(snap, modeOverride) {
    const councilObj = (snap && snap.council) || {};
    const prefs = councilObj.prefs || {};
    const mode = String(modeOverride || prefs.mode || "council") === "casual" ? "casual" : "council";
    const maxCouncil = Number(councilObj.max_council_participants || LEGACY_MAX_PARTICIPANTS_FALLBACK) || LEGACY_MAX_PARTICIPANTS_FALLBACK;
    const maxCasual = Number(councilObj.max_casual_participants || maxCouncil) || maxCouncil;
    const maxSpeakers = Number(councilObj.max_casual_speakers || LEGACY_MAX_PARTICIPANTS_FALLBACK) || LEGACY_MAX_PARTICIPANTS_FALLBACK;
    const explicitModeCap = mode === "casual" ? maxCasual : maxCouncil;
    const maxParticipants =
      modeOverride
        ? explicitModeCap
        : (Number(councilObj.max_participants || explicitModeCap) || explicitModeCap);
    return { maxParticipants, maxCouncil, maxCasual, maxSpeakers };
  }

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
    if (!headers.has("X-Requested-With")) {
      headers.set("X-Requested-With", "loci-stage");
    }
    return window.fetch(path, { credentials: "same-origin", ...init, headers });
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
    live2dLostPinKey: "",
    renderToken: 0,
    isRemote: Boolean(window.__LOCI_REMOTE_MODE__),
    authRequired: false,
    scopeDenied: false,
    daemonDown: false,
    dozeResuming: false,
    sseStatus: "connecting", // "live" | "connecting" | "degraded"
    sseErrorCount: 0,
    sseSource: null,
    sseOpenTimer: 0,
    sseRetryTimer: 0,
    tabId: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`,
    isSseLeader: false,
    lastLeaderPingAt: 0,
    bc: null,
    leaderTimer: 0,
    creatingChat: false,
    projectItemsById: new Map(),

    // Phase 3 & 4: Council Remote, Arrival Spotlight Queue & Status Badges
    savingCouncilPrefs: false,
    councilPinId: "",
    councilPinSessionSeq: 0,
    lastCouncilSessionId: "",
    lastSpotlightId: "",
    lastAutoSpotlightAt: 0,
    currentSpotlightHoldMs: SPOTLIGHT_HOLD_MS,
    spotlightQueue: [],
    seenMemberSeq: new Map(),
    councilRoundWatermark: 0,
    spotlightCooldownTimer: 0,
    quadMode: false,
    isWidePanel: false,
    quadEngines: new Map(),
    quadSig: "",
  };

  const els = {
    panelRoot: $("panel-root"),
    modelLabel: $("model-label"),
    remotePill: $("remote-pill"),
    btnHubDialog: $("btn-hub-dialog"),
    hubQBadge: $("hub-q-badge"),
    btnNewChat: $("btn-new-chat"),
    btnLogout: $("btn-logout"),
    connPill: $("conn-pill"),
    activityPill: $("activity-pill"),
    activityLabel: $("activity-label"),
    btnRefresh: $("btn-refresh"),

    stageCard: $("stage-card"),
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

    councilLiveBar: $("council-live-bar"),
    councilLiveDot: $("council-live-dot"),
    councilLivePhase: $("council-live-phase"),
    btnCouncilEscalate: $("btn-council-escalate"),
    btnCouncilUnpin: $("btn-council-unpin"),
    btnCouncilQuad: $("btn-council-quad"),
    btnCouncilSheet: $("btn-council-sheet"),
    councilQuadGrid: $("council-quad-grid"),
    councilSpeechBar: $("council-speech-bar"),
    councilSpeechSpeaker: $("council-speech-speaker"),
    councilSpeechText: $("council-speech-text"),
    councilSpeechMore: $("council-speech-more"),
    councilDock: $("council-dock"),

    councilCard: $("council-card"),
    councilStatusPill: $("council-status-pill"),
    councilSwitchCaption: $("council-switch-caption"),
    councilToggle: $("council-toggle"),
    councilToolbar: $("council-toolbar"),
    councilModeGroup: $("council-mode-group"),
    councilProfileToolbar: $("council-profile-toolbar"),
    councilProfileGroup: $("council-profile-group"),
    councilCasualToolbar: $("council-casual-toolbar"),
    councilEffortGroup: $("council-effort-group"),
    councilSpeakersGroup: $("council-speakers-group"),
    councilMemberPills: $("council-member-pills"),
    councilRoundsGroup: $("council-rounds-group"),
    councilHint: $("council-hint"),

    councilSheet: $("council-sheet"),
    councilSheetEyebrow: $("council-sheet-eyebrow"),
    councilSheetTitle: $("council-sheet-title"),
    councilSheetBody: $("council-sheet-body"),
    btnCouncilSheetClose: $("btn-council-sheet-close"),

    hubDialog: $("hub-dialog"),
    btnHubClose: $("btn-hub-close"),
    hubStatusPill: $("hub-status-pill"),
    hubUrlInput: $("hub-url-input"),
    btnHubCopyUrl: $("btn-hub-copy-url"),
    hubTokenInput: $("hub-token-input"),
    btnHubToggleToken: $("btn-hub-toggle-token"),
    btnHubCopyToken: $("btn-hub-copy-token"),
    btnHubRotateToken: $("btn-hub-rotate-token"),
    hubAdguardHint: $("hub-adguard-hint"),
    hubQuarantineCount: $("hub-quarantine-count"),
    hubQuarantineList: $("hub-quarantine-list"),

    switcherCount: $("switcher-count"),
    switcherGrid: $("switcher-grid"),

    metricsDeck: $("metrics-deck"),
    ctxCard: $("ctx-card"),
    kvCard: $("kv-card"),
    quotaCard: $("quota-card"),

    ncHostEyebrow: $("nc-host-eyebrow"),
    ncOpenWeb: $("nc-open-web"),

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

    authGate: $("auth-gate"),
    authForm: $("auth-form"),
    authTokenInput: $("auth-token-input"),
    authError: $("auth-error"),
    authSubmitBtn: $("auth-submit-btn"),

    newChatDialog: $("new-chat-dialog"),
    newChatForm: $("new-chat-form"),
    ncPersona: $("nc-persona"),
    ncModel: $("nc-model"),
    ncProject: $("nc-project"),
    ncProjectHint: $("nc-project-hint"),
    btnNcAlias: $("btn-nc-alias"),
    ncAliasRow: $("nc-alias-row"),
    ncAliasInput: $("nc-alias-input"),
    btnNcAliasSave: $("btn-nc-alias-save"),
    ncTitle: $("nc-title"),
    ncPrompt: $("nc-prompt"),
    ncError: $("nc-error"),
    ncResult: $("nc-result"),
    ncCreatedId: $("nc-created-id"),
    ncCreatedMsg: $("nc-created-msg"),
    ncRecentList: $("nc-recent-list"),
    btnNcClose: $("btn-nc-close"),
    btnNcCancel: $("btn-nc-cancel"),
    btnNcSubmit: $("btn-nc-submit"),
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
    const d = Math.floor(diffSec / 86400);
    const h = Math.floor((diffSec % 86400) / 3600);
    const m = Math.floor((diffSec % 3600) / 60);
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
    return `${m}m`;
  }

  function formatMemberStateBadge(member, moodObj) {
    const st = String((member && member.state) || "").toLowerCase();
    if (st === "timeout") return { text: "시간 초과", cls: "is-error", failed: true };
    if (st === "format_error") return { text: "형식 오류", cls: "is-error", failed: true };
    if (st === "error" || st === "absent") return { text: "불참", cls: "is-error", failed: true };
    if (st === "retrying") return { text: "재시도 중", cls: "is-retrying", failed: false };
    if (st === "thinking" && member && member.speaking) return { text: "생각 중", cls: "is-thinking", failed: false };
    const moodText =
      moodObj && moodObj.active && moodObj.mood && moodObj.mood !== "default"
        ? String(moodObj.mood).toUpperCase()
        : "";
    if (st === "passed") {
      return { text: moodText ? `${moodText} · 반응` : "표정 반응", cls: "is-passed", failed: false };
    }
    if (st === "listening") {
      return { text: moodText ? `${moodText} · 경청` : "경청 중", cls: "is-listening", failed: false };
    }
    const baseMood = moodText || "READY";
    return { text: member && member.speaking ? `● ${baseMood}` : baseMood, cls: "", failed: false };
  }

  function computeSpotlightHoldMs(member, isCasual) {
    if (!isCasual) return SPOTLIGHT_HOLD_MS;
    const text = String((member && member.latest_speech) || "").trim();
    const raw = CASUAL_BASE_HOLD_MS + text.length * CASUAL_CHAR_HOLD_MS;
    return Math.min(CASUAL_MAX_HOLD_MS, Math.max(CASUAL_MIN_HOLD_MS, raw));
  }

  function formatReplyTargetLabel(replyTo, roster) {
    const raw = String(replyTo || "").trim();
    if (!raw || raw === "user") return "주인님";
    const found = Array.isArray(roster) ? roster.find((m) => m && m.id === raw) : null;
    return (found && found.display_name) || raw;
  }

  function releaseLive2DEngine() {
    if (state.live2dEngine) {
      try {
        state.live2dEngine.destroy();
      } catch {}
      state.live2dEngine = null;
      // Replace canvas after explicit `loseContext()` so the next pin starts with a fresh WebGL2 context
      if (els.live2dCanvas && els.live2dCanvas.parentNode) {
        const fresh = document.createElement("canvas");
        fresh.id = "live2d-canvas";
        fresh.className = "live2d-canvas hidden";
        fresh.setAttribute("aria-label", "Live2D 인터랙티브 캐릭터 스테이지");
        els.live2dCanvas.replaceWith(fresh);
        els.live2dCanvas = fresh;
      }
    } else if (els.live2dCanvas) {
      els.live2dCanvas.classList.add("hidden");
      els.live2dCanvas.classList.remove("is-loading", "is-crossfade-overlay");
    }
  }

  function ensureEngine() {
    if (!state.live2dEngine && window.LociLive2DEngine && els.live2dCanvas) {
      state.live2dEngine = new window.LociLive2DEngine(els.live2dCanvas);
    }
    return state.live2dEngine;
  }

  function ensurePuppetEngine() {
    if (!state.puppetEngine && window.LociPuppetEngine && els.puppetCanvas) {
      state.puppetEngine = new window.LociPuppetEngine(els.puppetCanvas);
      state.puppetEngine.onReaction = (label) => {
        els.stageExprLabel.textContent = label ? `REACT · ${label}` : "";
      };
    }
    return state.puppetEngine;
  }

  function destroyQuadEngines() {
    for (const eng of state.quadEngines.values()) {
      try {
        eng.destroy();
      } catch {}
    }
    state.quadEngines.clear();
    state.quadSig = "";
    if (els.councilQuadGrid) {
      els.councilQuadGrid.textContent = "";
      els.councilQuadGrid.classList.add("hidden");
    }
    if (els.stageViewport) {
      els.stageViewport.classList.remove("is-quad");
    }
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

  function showStaticAvatarStage(persona, vis, activity, tagOverride = "") {
    els.mediaStage.classList.remove("hidden");
    const media = resolveStageImageUrl(vis, activity);
    els.stageModeTag.textContent = tagOverride || media.label;
    if (media.url) {
      if (els.stageImg.dataset.srcUrl !== media.url) {
        els.stageImg.dataset.srcUrl = media.url;
        els.stageImg.src = media.url;
        els.stageImg.alt = `${persona.display_name || persona.id} 아바타`;
      }
      els.stageImg.classList.remove("hidden");
      els.stagePlaceholder.classList.add("hidden");
    } else {
      els.stageImg.classList.add("hidden");
      els.stagePlaceholder.classList.remove("hidden");
      const ch = (persona.display_name || persona.id || "?").trim().charAt(0).toUpperCase();
      els.placeholderInitial.textContent = ch || "?";
    }
    return media;
  }

  async function syncVisualStage(activePersona, telemetry, runtime, liveMood, opts = {}) {
    const isCouncilLounge = Boolean(opts.isCouncilLounge);
    const isManuallyPinned = Boolean(opts.isManuallyPinned);
    const pinSessionKey = String(opts.pinSessionKey || "");
    const activity = (telemetry && telemetry.activity) || "idle";
    els.stageViewport.dataset.state = activity;

    if (!activePersona) {
      state.renderToken++;
      releaseLive2DEngine();
      if (state.puppetEngine) state.puppetEngine.unload();
      state.activeVisualSig = "";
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

    const namePrefix = isCouncilLounge && isManuallyPinned ? "PIN · " : "";
    els.stagePersonaName.textContent = `${namePrefix}${activePersona.display_name || activePersona.id}`;
    const vis = activePersona.visuals || {};

    // 1. 2.5D Spring-Physics Puppet (preferred in both solo and Council Spotlight; 4-persona LRU pooled)
    if (
      vis.puppet &&
      vis.puppet.manifest_url &&
      (vis.mode === "puppet" || isCouncilLounge) &&
      state.puppetFailedUrl !== vis.puppet.manifest_url
    ) {
      const mver = vis.puppet.mtime_ns || 0;
      const sig = `puppet:${activePersona.id}:${vis.puppet.manifest_url}:${mver}`;
      const peng = ensurePuppetEngine();
      if (peng) {
        peng.setActivity(activity);
        peng.setLiveMood(liveMood);
        if (state.activeVisualSig !== sig) {
          const myToken = ++state.renderToken;
          releaseLive2DEngine();
          state.activeVisualSig = sig;
          els.mediaStage.classList.add("hidden");
          els.live2dCanvas.classList.add("hidden");
          els.puppetCanvas.classList.remove("hidden");
          els.stageModeTag.textContent = "2.5D LOADING";
          els.stageExprLabel.textContent = "";
          try {
            const bustUrl = mver ? `${vis.puppet.manifest_url}?v=${mver}` : vis.puppet.manifest_url;
            const info = await peng.loadPuppet(activePersona.id, bustUrl);
            if (myToken !== state.renderToken || !info) return;
            peng.setLiveMood(liveMood);
            els.stageModeTag.textContent = isCouncilLounge ? "2.5D SPOTLIGHT" : "2.5D PUPPET";
            els.btnCamReset.classList.remove("hidden");
            els.btnExpr.classList.toggle("hidden", !(info.expressions && info.expressions.length > 1));
            if (els.btnPose) {
              els.btnPose.classList.toggle("hidden", !(info.poses && info.poses.length > 1));
            }
            if (liveMood && liveMood.active && liveMood.mood && liveMood.mood !== "default") {
              els.stageExprLabel.textContent = `MOOD · ${String(liveMood.mood).toUpperCase()}`;
            }
            return;
          } catch (err) {
            if (myToken !== state.renderToken) return;
            state.puppetFailedUrl = vis.puppet.manifest_url;
            state.activeVisualSig = "";
            showToast(`2.5D 퍼펫 로드 실패 (${err.message})`);
          }
        } else {
          if (!peng.reactionOverride && peng.exprIdx === 0) {
            if (liveMood && liveMood.active && liveMood.mood && liveMood.mood !== "default") {
              els.stageExprLabel.textContent = `MOOD · ${String(liveMood.mood).toUpperCase()}`;
            } else if (els.stageExprLabel.textContent.startsWith("MOOD ·")) {
              els.stageExprLabel.textContent = "";
            }
          }
          return;
        }
      }
    }

    // 2. Live2D WebGL2 stage (Exclusive Policy B: solo always allowed; Council auto-rotation uses avatar; lazy-load ONLY on manual pin)
    const hasLive2D = Boolean(vis.live2d && vis.live2d.model_url && state.live2dFailedUrl !== vis.live2d.model_url);
    const live2dAllowed = hasLive2D && (!isCouncilLounge || isManuallyPinned);
    const pinLockedByLoss = Boolean(
      hasLive2D &&
        state.live2dLostPinKey &&
        state.live2dLostPinKey === (pinSessionKey || `solo:${activePersona.id}`)
    );

    if (live2dAllowed && !pinLockedByLoss) {
      const sig = `live2d:${activePersona.id}:${vis.live2d.model_url}:${pinSessionKey}`;
      if (state.activeVisualSig === sig && state.live2dEngine && !state.live2dEngine.contextLost) {
        state.live2dEngine.setActivity(activity);
        state.live2dEngine.setLiveMood(liveMood);
        return;
      }

      const myToken = ++state.renderToken;
      if (state.puppetEngine) state.puppetEngine.unload();
      els.puppetCanvas.classList.add("hidden");
      releaseLive2DEngine();

      // Keep static avatar visible during Live2D load until first frame crossfade
      showStaticAvatarStage(activePersona, vis, activity, "LIVE2D LOADING");
      els.stageExprLabel.textContent = "";
      els.btnExpr.classList.add("hidden");
      if (els.btnPose) els.btnPose.classList.add("hidden");
      els.btnCamReset.classList.add("hidden");

      const eng = ensureEngine();
      if (eng) {
        state.activeVisualSig = sig;
        els.live2dCanvas.classList.remove("hidden");
        els.live2dCanvas.classList.add("is-crossfade-overlay", "is-loading");
        eng.setActivity(activity);
        eng.setLiveMood(liveMood);
        eng.onFirstFrame = () => {
          if (myToken !== state.renderToken) return;
          els.live2dCanvas.classList.remove("is-loading");
          setTimeout(() => {
            if (myToken !== state.renderToken) return;
            els.mediaStage.classList.add("hidden");
            els.live2dCanvas.classList.remove("is-crossfade-overlay");
          }, 200);
        };
        eng.onContextLost = () => {
          const lossKey = pinSessionKey || `solo:${activePersona.id}`;
          state.live2dLostPinKey = lossKey;
          state.activeVisualSig = "";
          releaseLive2DEngine();
          els.btnExpr.classList.add("hidden");
          if (els.btnPose) els.btnPose.classList.add("hidden");
          els.btnCamReset.classList.add("hidden");
          showStaticAvatarStage(activePersona, vis, activity, "AVATAR · GL FALLBACK");
          showToast("WebGL 컨텍스트 손실 — 이번 핀 세션은 아바타로 유지합니다");
        };
        try {
          const info = await eng.loadModel(activePersona.id, vis.live2d.model_url, {
            preferLocalVendor: Boolean(runtime && runtime.vendor_cubism_core),
          });
          if (myToken !== state.renderToken || !info) {
            if (myToken !== state.renderToken) releaseLive2DEngine();
            return;
          }
          els.stageModeTag.textContent = isCouncilLounge ? "LIVE2D PINNED" : "LIVE2D WEBGL";
          if (els.btnPose) els.btnPose.classList.add("hidden");
          els.btnCamReset.classList.remove("hidden");
          els.btnExpr.classList.toggle("hidden", !(info.expressions && info.expressions.length > 0));
          return;
        } catch (err) {
          if (myToken !== state.renderToken) return;
          state.live2dFailedUrl = vis.live2d.model_url;
          state.activeVisualSig = "";
          releaseLive2DEngine();
          showToast(`Live2D 로드 실패 — 아바타 폴백 (${err.message})`);
        }
      }
    }

    // 3. Static Avatar / Stage Image Fallback
    state.renderToken++;
    releaseLive2DEngine();
    if (state.puppetEngine) state.puppetEngine.unload();
    els.live2dCanvas.classList.add("hidden");
    els.puppetCanvas.classList.add("hidden");
    els.btnExpr.classList.add("hidden");
    if (els.btnPose) els.btnPose.classList.add("hidden");
    els.btnCamReset.classList.add("hidden");
    els.stageExprLabel.textContent =
      liveMood && liveMood.active && liveMood.mood && liveMood.mood !== "default"
        ? `MOOD · ${String(liveMood.mood).toUpperCase()}`
        : "";

    let tagOverride = "";
    if (hasLive2D && isCouncilLounge && !isManuallyPinned) {
      tagOverride = "AUTO · AVATAR (핀 시 L2D)";
    } else if (pinLockedByLoss) {
      tagOverride = "AVATAR · GL FALLBACK";
    }
    const media = showStaticAvatarStage(activePersona, vis, activity, tagOverride);
    state.activeVisualSig = `media:${activePersona.id}:${media.url}:${tagOverride}`;
  }

  function getCouncilInfo(snap) {
    const council = (snap && snap.council) || {};
    const prefs = council.prefs || {
      enabled: false,
      mode: "council",
      personas: [],
      rounds: 3,
      casual_effort: "auto",
      casual_max_speakers: 3,
      profile: "alpha",
    };
    const live = council.live || { active: false, status: "idle", mode: "council", participants: [] };
    return { prefs, live };
  }

  function resolvePersonaById(snap, pid) {
    if (!snap || !pid) return null;
    if (snap.active_persona && snap.active_persona.id === pid) return snap.active_persona;
    const rows = Array.isArray(snap.personas) ? snap.personas : [];
    return rows.find((p) => p && p.id === pid) || null;
  }

  function resolveMemberMood(snap, pid, liveParticipant = null) {
    const lpState = String((liveParticipant && liveParticipant.state) || "").toLowerCase();
    if (lpState === "timeout" || lpState === "format_error" || lpState === "error" || lpState === "absent") {
      return { active: false, persona_id: pid, mood: "default", pose: "", updated_at: 0 };
    }
    const allMoods = (snap && snap.moods) || {};
    const fromStore = allMoods[pid];
    if (fromStore && fromStore.active && fromStore.mood && fromStore.mood !== "default") {
      return fromStore;
    }
    if (liveParticipant && liveParticipant.mood && liveParticipant.mood !== "default") {
      return {
        active: true,
        persona_id: pid,
        mood: liveParticipant.mood,
        pose: "",
        fx: null,
        source: "council",
        updated_at: Number(liveParticipant.updated_at || 0),
        expires_at: null,
      };
    }
    return fromStore || { active: false, persona_id: pid, mood: "default", pose: "", updated_at: 0 };
  }

  function buildCouncilRoster(snap) {
    const { prefs, live } = getCouncilInfo(snap);
    const liveMode = String(live.mode || prefs.mode || "council");
    const { maxParticipants: liveCap } = getCouncilCaps(snap, live.active ? liveMode : prefs.mode);
    const allRows = Array.isArray(snap && snap.personas) ? snap.personas : [];
    const byId = new Map(allRows.map((p) => [p.id, p]));
    const liveParts = Array.isArray(live.participants) ? live.participants : [];
    const liveById = new Map(liveParts.map((p) => [p.id, p]));

    if (live.active && liveParts.length > 0) {
      return liveParts.slice(0, liveCap).map((lp) => {
        const base = byId.get(lp.id) || {};
        return {
          id: lp.id,
          display_name: lp.display_name || base.display_name || lp.id,
          specialty: lp.specialty || base.specialty || "",
          model: lp.model || base.council_model || "inherit",
          effort: lp.effort || base.council_effort || "auto",
          mood: lp.mood || "default",
          state: lp.state || (lp.speaking ? "thinking" : "done"),
          error_reason: lp.error_reason || "",
          round_id: Number(lp.round_id || live.current_round || 1),
          seq: Number(lp.seq || 0),
          duration_ms: Number(lp.duration_ms || 0),
          speaking: Boolean(lp.speaking),
          spoke: Boolean(lp.spoke),
          reply_to: lp.reply_to || "",
          escalate: Boolean(lp.escalate),
          char_count: Number(lp.char_count || 0),
          over_limit: Boolean(lp.over_limit),
          latest_stance: lp.latest_stance || "",
          latest_speech: lp.latest_speech || "",
          updated_at: Number(lp.updated_at || 0),
          avatar_url: base.avatar_url || "",
          visuals: base.visuals || (snap.active_persona && snap.active_persona.id === lp.id ? snap.active_persona.visuals : {}),
        };
      });
    }

    const activeId = String((snap && snap.active_persona && snap.active_persona.id) || "");
    let defaultIds = allRows.map((p) => p.id);
    if (defaultIds.length > liveCap && activeId && defaultIds.includes(activeId)) {
      defaultIds = [activeId, ...defaultIds.filter((id) => id !== activeId)];
    }
    const selectedIds = (
      Array.isArray(prefs.personas) && prefs.personas.length
        ? prefs.personas.filter((pid) => byId.has(pid))
        : defaultIds
    ).slice(0, liveCap);

    return selectedIds.map((pid) => {
      const base = byId.get(pid) || { id: pid };
      const lp = liveById.get(pid) || null;
      return {
        id: pid,
        display_name: base.display_name || pid,
        specialty: base.specialty || (lp && lp.specialty) || "",
        model: base.council_model || (lp && lp.model) || "inherit",
        effort: base.council_effort || (lp && lp.effort) || "auto",
        mood: (lp && lp.mood) || "default",
        state: (lp && lp.state) || "done",
        error_reason: (lp && lp.error_reason) || "",
        round_id: Number((lp && lp.round_id) || 0),
        seq: Number((lp && lp.seq) || 0),
        duration_ms: Number((lp && lp.duration_ms) || 0),
        speaking: false,
        spoke: Boolean(lp && lp.spoke),
        reply_to: (lp && lp.reply_to) || "",
        escalate: Boolean(lp && lp.escalate),
        char_count: Number((lp && lp.char_count) || 0),
        over_limit: Boolean(lp && lp.over_limit),
        latest_stance: (lp && lp.latest_stance) || "",
        latest_speech: (lp && lp.latest_speech) || "",
        updated_at: Number((lp && lp.updated_at) || 0),
        avatar_url: base.avatar_url || "",
        visuals: base.visuals || (snap.active_persona && snap.active_persona.id === pid ? snap.active_persona.visuals : {}),
      };
    });
  }

  function arbitrateSpotlight(snap, roster, live) {
    if (!roster.length) return { member: null, isPinned: false };

    // Reset pin, arrival queue, and sequence watermarks when a brand-new council session begins
    const sessId = String(live.session_id || "");
    if (live.active && sessId && sessId !== state.lastCouncilSessionId) {
      state.lastCouncilSessionId = sessId;
      state.councilPinId = "";
      state.councilPinSessionSeq++;
      state.live2dLostPinKey = "";
      state.lastSpotlightId = "";
      state.lastAutoSpotlightAt = 0;
      state.spotlightQueue = [];
      state.seenMemberSeq.clear();
      state.councilRoundWatermark = Number(live.current_round || 1);
      clearTimeout(state.spotlightCooldownTimer);
    }

    // Drop stale queued entries when the council advances to a newer round
    const curRound = Number(live.current_round || 0);
    if (live.active && curRound > state.councilRoundWatermark) {
      state.councilRoundWatermark = curRound;
      state.spotlightQueue = state.spotlightQueue.filter((item) => item.roundId >= curRound);
    }

    // 1. Manual Pin always takes top priority while the pinned member is in the roster
    if (state.councilPinId) {
      const pinned = roster.find((m) => m.id === state.councilPinId);
      if (pinned) {
        return { member: pinned, isPinned: true };
      }
      state.councilPinId = "";
    }

    // 2. Arrival-order spotlight queue guarded by monotonic `seq` + `round_id` watermark
    const isCasualLive = String(live.mode || "council") === "casual";
    if (live.active) {
      const freshArrivals = [];
      for (const m of roster) {
        const mSeq = Number(m.seq || 0);
        const mRound = Number(m.round_id || curRound || 1);
        const prevSeq = state.seenMemberSeq.get(m.id) || 0;
        // Ignore stale events from previous rounds or already-consumed sequences
        if (mRound > 0 && curRound > 0 && mRound < curRound) {
          continue;
        }
        if (mSeq > prevSeq) {
          state.seenMemberSeq.set(m.id, mSeq);
          const isCompletedSpeech = isCasualLive
            ? m.state === "done" && Boolean(m.latest_speech)
            : m.state === "done" && Boolean(m.latest_stance || m.latest_speech);
          if (isCompletedSpeech) {
            freshArrivals.push({ id: m.id, seq: mSeq, roundId: mRound });
          }
        }
      }
      freshArrivals.sort((a, b) => a.seq - b.seq);
      for (const arr of freshArrivals) {
        const alreadyQueued = state.spotlightQueue.some((q) => q.id === arr.id && q.seq >= arr.seq);
        if (!alreadyQueued && arr.id !== state.lastSpotlightId) {
          state.spotlightQueue.push(arr);
        }
      }

      const now = Date.now();
      const elapsed = now - state.lastAutoSpotlightAt;
      const activeHoldMs = state.currentSpotlightHoldMs || (isCasualLive ? CASUAL_MIN_HOLD_MS : SPOTLIGHT_HOLD_MS);
      if (state.spotlightQueue.length > 0) {
        if (!state.lastSpotlightId || elapsed >= activeHoldMs) {
          while (state.spotlightQueue.length > 0) {
            const nextItem = state.spotlightQueue.shift();
            if (nextItem.roundId > 0 && curRound > 0 && nextItem.roundId < curRound) continue;
            const nextMember = roster.find((m) => m.id === nextItem.id);
            if (nextMember) {
              const nextHold = computeSpotlightHoldMs(nextMember, isCasualLive);
              state.lastSpotlightId = nextMember.id;
              state.lastAutoSpotlightAt = now;
              state.currentSpotlightHoldMs = nextHold;
              clearTimeout(state.spotlightCooldownTimer);
              if (state.spotlightQueue.length > 0) {
                state.spotlightCooldownTimer = setTimeout(() => {
                  if (!state.councilPinId && state.snap) syncStageAndCouncil(state.snap);
                }, nextHold + 40);
              }
              return { member: nextMember, isPinned: false };
            }
          }
        } else {
          clearTimeout(state.spotlightCooldownTimer);
          state.spotlightCooldownTimer = setTimeout(() => {
            if (!state.councilPinId && state.snap) syncStageAndCouncil(state.snap);
          }, Math.max(180, activeHoldMs - elapsed + 40));
          const held = roster.find((m) => m.id === state.lastSpotlightId);
          if (held) return { member: held, isPinned: false };
        }
      }
    }

    // 3. Fallback: current spotlight -> chair_id -> active_persona -> first participant
    const chairId = String(live.chair_id || "");
    const activeId = String((snap && snap.active_persona && snap.active_persona.id) || "");
    const chosen =
      roster.find((m) => m.id === state.lastSpotlightId) ||
      roster.find((m) => m.id === chairId) ||
      roster.find((m) => m.id === activeId) ||
      roster[0];
    state.lastSpotlightId = chosen.id;
    return { member: chosen, isPinned: false };
  }

  function renderCouncilRemote(snap) {
    if (!els.councilCard) return;
    const { prefs, live } = getCouncilInfo(snap);
    const personas = Array.isArray(snap && snap.personas) ? snap.personas : [];
    const enabled = Boolean(prefs.enabled);
    const mode = String(prefs.mode || "council") === "casual" ? "casual" : "council";
    const isCasual = mode === "casual";
    const profile = String(prefs.profile || "alpha").toLowerCase() === "beta" ? "beta" : "alpha";
    const liveIsCasual = String(live.mode || mode) === "casual";
    const rounds = Number(prefs.rounds || (isCasual ? 1 : 3));
    const casualEffort = ["auto", "low", "medium", "high"].includes(String(prefs.casual_effort || "auto"))
      ? String(prefs.casual_effort || "auto")
      : "auto";
    const { maxParticipants: maxCap, maxSpeakers } = getCouncilCaps(snap, mode);
    const casualMaxSpeakers = Math.max(1, Math.min(maxSpeakers, Number(prefs.casual_max_speakers || 3)));
    const effortLabels = { auto: "자동", low: "낮음", medium: "보통", high: "높음" };
    const allIds = personas.map((p) => p.id);
    const activeId = String((snap && snap.active_persona && snap.active_persona.id) || "");
    let defaultIds = allIds;
    if (defaultIds.length > maxCap && activeId && defaultIds.includes(activeId)) {
      defaultIds = [activeId, ...defaultIds.filter((id) => id !== activeId)];
    }
    const explicitIds = Array.isArray(prefs.personas)
      ? prefs.personas.filter((id) => allIds.includes(id)).slice(0, maxCap)
      : [];
    const effectiveSet = new Set(explicitIds.length ? explicitIds : defaultIds.slice(0, maxCap));

    els.councilCard.classList.toggle("is-enabled", enabled || live.active);
    els.councilCard.classList.toggle("is-casual", live.active ? liveIsCasual : isCasual);
    if (els.councilToggle) {
      els.councilToggle.checked = enabled;
      els.councilToggle.disabled = state.savingCouncilPrefs;
    }
    if (els.councilSwitchCaption) {
      els.councilSwitchCaption.textContent = isCasual
        ? (enabled ? "티타임 ON" : "티타임 OFF")
        : (enabled ? "원탁 ON" : "원탁 OFF");
    }
    if (els.councilStatusPill) {
      if (live.active) {
        if (liveIsCasual) {
          els.councilStatusPill.textContent = `TEA · ${live.current_round || 1}/${live.total_rounds || rounds}`;
          els.councilStatusPill.className = "council-status-pill is-tea-live";
        } else {
          els.councilStatusPill.textContent = `LIVE · R${live.current_round || 1}/${live.total_rounds || rounds}`;
          els.councilStatusPill.className = "council-status-pill is-live";
        }
      } else if (enabled) {
        if (isCasual) {
          els.councilStatusPill.textContent = `티타임 · ${effectiveSet.size}/${maxCap}명 · ${rounds}R`;
          els.councilStatusPill.className = "council-status-pill is-tea";
        } else {
          els.councilStatusPill.textContent = `ON · ${effectiveSet.size}/${maxCap}명 · ${rounds}R`;
          els.councilStatusPill.className = "council-status-pill is-on";
        }
      } else {
        els.councilStatusPill.textContent = "OFF";
        els.councilStatusPill.className = "council-status-pill";
      }
    }

    if (els.councilModeGroup) {
      for (const btn of els.councilModeGroup.querySelectorAll(".mode-btn")) {
        const val = btn.dataset.mode === "casual" ? "casual" : "council";
        btn.setAttribute("aria-pressed", val === mode ? "true" : "false");
        if (state.savingCouncilPrefs) {
          btn.setAttribute("aria-disabled", "true");
        } else {
          btn.removeAttribute("aria-disabled");
        }
      }
    }

    if (els.councilMemberPills) {
      els.councilMemberPills.textContent = "";
      for (const p of personas) {
        const selected = effectiveSet.has(p.id);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "council-member-pill";
        btn.setAttribute("aria-pressed", selected ? "true" : "false");
        btn.disabled = state.savingCouncilPrefs;
        btn.title = p.specialty ? `${p.display_name} · ${p.specialty}` : p.display_name || p.id;

        const chk = document.createElement("span");
        chk.className = "council-member-check";
        chk.setAttribute("aria-hidden", "true");
        chk.textContent = selected ? "✓" : "+";

        const label = document.createElement("span");
        label.textContent = p.display_name || p.id;

        btn.append(chk, label);
        btn.addEventListener("click", () => {
          const next = new Set(effectiveSet);
          if (next.has(p.id)) {
            if (next.size <= 1) {
              showToast(`최소 1명 이상 선택되어야 합니다 (최대 ${maxCap}명)`);
              return;
            }
            next.delete(p.id);
          } else {
            if (next.size >= maxCap) {
              showToast(`최대 참여 인원은 ${maxCap}명입니다`);
              return;
            }
            next.add(p.id);
          }
          const ordered = allIds.filter((id) => next.has(id)).slice(0, maxCap);
          const payloadIds = allIds.length <= maxCap && ordered.length === allIds.length ? [] : ordered;
          saveCouncilPrefs({ personas: payloadIds });
        });
        els.councilMemberPills.append(btn);
      }
    }

    if (els.councilRoundsGroup) {
      for (const btn of els.councilRoundsGroup.querySelectorAll(".round-btn")) {
        const val = Number(btn.dataset.rounds || 3);
        btn.setAttribute("aria-pressed", val === rounds ? "true" : "false");
        if (state.savingCouncilPrefs) {
          btn.setAttribute("aria-disabled", "true");
        } else {
          btn.removeAttribute("aria-disabled");
        }
      }
    }

    if (els.councilProfileToolbar) {
      els.councilProfileToolbar.classList.toggle("hidden", isCasual);
    }
    if (els.councilProfileGroup) {
      for (const btn of els.councilProfileGroup.querySelectorAll(".profile-btn")) {
        const val = String(btn.dataset.profile || "alpha");
        btn.setAttribute("aria-pressed", val === profile ? "true" : "false");
        if (state.savingCouncilPrefs) {
          btn.setAttribute("aria-disabled", "true");
        } else {
          btn.removeAttribute("aria-disabled");
        }
      }
    }
    if (els.councilCasualToolbar) {
      els.councilCasualToolbar.classList.toggle("hidden", !isCasual);
    }
    if (els.councilEffortGroup) {
      for (const btn of els.councilEffortGroup.querySelectorAll(".effort-btn")) {
        const val = String(btn.dataset.effort || "auto");
        btn.setAttribute("aria-pressed", val === casualEffort ? "true" : "false");
        if (state.savingCouncilPrefs) {
          btn.setAttribute("aria-disabled", "true");
        } else {
          btn.removeAttribute("aria-disabled");
        }
      }
    }
    if (els.councilSpeakersGroup) {
      for (const btn of els.councilSpeakersGroup.querySelectorAll(".speaker-btn")) {
        const val = Number(btn.dataset.speakers || 3);
        btn.setAttribute("aria-pressed", val === casualMaxSpeakers ? "true" : "false");
        if (state.savingCouncilPrefs) {
          btn.setAttribute("aria-disabled", "true");
        } else {
          btn.removeAttribute("aria-disabled");
        }
      }
    }

    if (els.councilHint) {
      if (live.active) {
        els.councilHint.textContent = live.phase || (liveIsCasual ? "티타임 · 일상 수다 진행 중" : "원탁 진행 중");
      } else if (enabled) {
        const warn = effectiveSet.size < 2 ? " · 2명 이상 권장" : "";
        const profTag = profile === "beta" ? " · 베타 P0" : "";
        els.councilHint.textContent = isCasual
          ? `티타임 · 사고 ${effortLabels[casualEffort] || casualEffort} · 최대 ${casualMaxSpeakers}명 발화${warn}`
          : `채팅 입력 시 원탁 자동 발동${profTag}${warn}`;
      } else {
        const recentLabel = live.mode === "casual" ? "최근 수다 기록 보기 가능" : "최근 발언록 보기 가능";
        els.councilHint.textContent = live.has_detail ? `꺼짐 · ${recentLabel}` : "꺼짐 · 1:1 대화";
      }
    }
  }

  async function saveCouncilPrefs(patch) {
    if (state.savingCouncilPrefs) return;
    state.savingCouncilPrefs = true;
    if (state.snap) renderCouncilRemote(state.snap);
    try {
      const res = await sidecarFetch("/api/council/prefs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      const savedMode = (data.prefs && data.prefs.mode) || patch.mode || "council";
      const modeName = savedMode === "casual" ? "티타임 · 일상 수다" : "원탁 회의";
      if (typeof patch.enabled === "boolean" && !patch.mode) {
        if (!patch.enabled) {
          state.councilPinId = "";
          state.quadMode = false;
          destroyQuadEngines();
        }
        showToast(patch.enabled ? `${modeName} ON — 다음 입력부터 발동` : `${modeName} OFF — 1:1 대화 복귀`);
      } else if (typeof patch.mode === "string") {
        showToast(
          patch.mode === "casual"
            ? "모드 전환: 티타임 · 일상 수다 (저지연 단문)"
            : "모드 전환: 원탁 회의"
        );
      } else if (typeof patch.rounds === "number") {
        showToast(`${modeName} 라운드 설정: ${patch.rounds}R`);
      } else if (typeof patch.casual_effort === "string") {
        const effortLabels = { auto: "자동", low: "낮음", medium: "보통", high: "높음" };
        showToast(`티타임 사고 수준: ${effortLabels[patch.casual_effort] || patch.casual_effort}`);
      } else if (typeof patch.casual_max_speakers === "number") {
        showToast(`티타임 최대 발화: ${patch.casual_max_speakers}명`);
      } else if (typeof patch.profile === "string") {
        showToast(patch.profile === "beta" ? "원탁 프로필: 베타 (P0 시범)" : "원탁 프로필: 알파 (기존 기준)");
      } else if (Array.isArray(patch.personas)) {
        const count = patch.personas.length || ((state.snap && state.snap.personas && state.snap.personas.length) || 0);
        showToast(`참여 인원: ${count}명`);
      }
      state.etag = "";
      await poll({ force: true });
    } catch (err) {
      showToast(`설정 저장 실패: ${err.message}`);
    } finally {
      state.savingCouncilPrefs = false;
      if (state.snap) renderCouncilRemote(state.snap);
    }
  }

  function renderCouncilDock(roster, spotlightId, snap) {
    if (!els.councilDock) return;
    const { maxParticipants: maxCap } = getCouncilCaps(snap);
    const dockMembers = roster.filter((m) => m.id !== spotlightId).slice(0, Math.max(4, maxCap - 1));
    if (!dockMembers.length) {
      els.councilDock.classList.add("hidden");
      els.councilDock.textContent = "";
      return;
    }

    els.councilDock.classList.remove("hidden");
    els.councilDock.dataset.count = String(dockMembers.length);
    els.councilDock.textContent = "";

    for (const m of dockMembers) {
      const moodObj = resolveMemberMood(snap, m.id, m);
      const badge = formatMemberStateBadge(m, moodObj);
      const slot = document.createElement("button");
      slot.type = "button";
      slot.className = `dock-slot${badge.cls ? ` ${badge.cls}` : m.speaking ? " is-speaking" : ""}`;
      slot.setAttribute("aria-label", `${m.display_name} 스포트라이트 핀 고정`);
      if (m.error_reason) slot.title = m.error_reason;

      const top = document.createElement("div");
      top.className = "dock-slot-top";

      const avWrap = document.createElement("span");
      avWrap.className = "dock-avatar-wrap";
      if (m.avatar_url) {
        const img = document.createElement("img");
        img.className = "dock-avatar-img";
        img.src = m.avatar_url;
        img.alt = "";
        avWrap.append(img);
      } else {
        avWrap.textContent = (m.display_name || m.id || "?").trim().charAt(0).toUpperCase();
      }

      const info = document.createElement("div");
      info.className = "dock-slot-info";

      const nameEl = document.createElement("span");
      nameEl.className = "dock-slot-name";
      nameEl.textContent = m.display_name || m.id;

      const moodEl = document.createElement("span");
      moodEl.className = `dock-slot-mood${badge.cls ? ` ${badge.cls}` : ""}`;
      moodEl.textContent = badge.text;

      info.append(nameEl, moodEl);
      top.append(avWrap, info);

      const stance = document.createElement("span");
      stance.className = "dock-slot-stance";
      const stLower = String(m.state || "").toLowerCase();
      if (m.error_reason) {
        stance.textContent = m.error_reason;
      } else if (stLower === "passed") {
        stance.textContent = "말없이 표정으로 반응 중";
      } else if (stLower === "listening") {
        stance.textContent = "대화 경청 중";
      } else {
        stance.textContent = m.latest_stance || (m.latest_speech ? m.latest_speech.replace(/\s+/g, " ").trim() : "") || m.specialty || "대기 중";
      }

      slot.append(top, stance);
      slot.addEventListener("click", () => {
        state.councilPinId = m.id;
        state.councilPinSessionSeq++;
        state.live2dLostPinKey = "";
        state.quadMode = false;
        destroyQuadEngines();
        if (state.snap) syncStageAndCouncil(state.snap);
      });
      els.councilDock.append(slot);
    }
  }

  async function syncQuadView(roster, snap) {
    if (!els.councilQuadGrid) return;
    const { maxParticipants: maxCap } = getCouncilCaps(snap);
    const members = roster.slice(0, Math.max(4, maxCap));
    els.councilQuadGrid.dataset.count = String(members.length);
    const sig = members.map((m) => `${m.id}:${(m.visuals && m.visuals.puppet && m.visuals.puppet.mtime_ns) || 0}`).join("|");

    releaseLive2DEngine();
    if (state.puppetEngine) state.puppetEngine.unload();
    state.activeVisualSig = "";
    els.live2dCanvas.classList.add("hidden");
    els.puppetCanvas.classList.add("hidden");
    els.mediaStage.classList.add("hidden");
    els.btnExpr.classList.add("hidden");
    if (els.btnPose) els.btnPose.classList.add("hidden");
    els.btnCamReset.classList.add("hidden");
    els.councilQuadGrid.classList.remove("hidden");
    els.stageViewport.classList.add("is-quad");

    if (state.quadSig !== sig) {
      destroyQuadEngines();
      els.councilQuadGrid.classList.remove("hidden");
      els.stageViewport.classList.add("is-quad");
      state.quadSig = sig;
      for (const m of members) {
        const cell = document.createElement("div");
        cell.className = `quad-cell${m.speaking ? " is-speaking" : ""}`;
        cell.dataset.memberId = m.id;
        cell.title = `${m.display_name} 클릭 시 스포트라이트 확대`;

        const vis = m.visuals || {};
        if (vis.puppet && vis.puppet.manifest_url && window.LociPuppetEngine) {
          const cv = document.createElement("canvas");
          cv.className = "quad-cell-canvas";
          cell.append(cv);
          const eng = new window.LociPuppetEngine(cv, { interactive: false, maxFps: 15 });
          state.quadEngines.set(m.id, eng);
          const mver = vis.puppet.mtime_ns || 0;
          const bustUrl = mver ? `${vis.puppet.manifest_url}?v=${mver}` : vis.puppet.manifest_url;
          eng.loadPuppet(m.id, bustUrl).then(() => {
            eng.setLiveMood(resolveMemberMood(snap, m.id, m));
          }).catch(() => {});
        } else if (m.avatar_url) {
          const img = document.createElement("img");
          img.className = "quad-cell-avatar";
          img.src = m.avatar_url;
          img.alt = m.display_name || m.id;
          cell.append(img);
        }

        const foot = document.createElement("div");
        foot.className = "quad-cell-footer";
        const nm = document.createElement("span");
        nm.textContent = m.display_name || m.id;
        const md = document.createElement("span");
        const moodObj = resolveMemberMood(snap, m.id, m);
        const badge = formatMemberStateBadge(m, moodObj);
        md.className = `quad-cell-mood${badge.cls ? ` ${badge.cls}` : ""}`;
        md.textContent = badge.text;
        foot.append(nm, md);
        cell.append(foot);

        cell.addEventListener("click", () => {
          state.quadMode = false;
          state.councilPinId = m.id;
          state.councilPinSessionSeq++;
          state.live2dLostPinKey = "";
          destroyQuadEngines();
          if (state.snap) syncStageAndCouncil(state.snap);
        });
        els.councilQuadGrid.append(cell);
      }
    } else {
      for (const m of members) {
        const eng = state.quadEngines.get(m.id);
        const moodObj = resolveMemberMood(snap, m.id, m);
        if (eng) {
          eng.setActivity((snap.telemetry && snap.telemetry.activity) || "idle");
          eng.setLiveMood(moodObj);
        }
        const cell = els.councilQuadGrid.querySelector(`.quad-cell[data-member-id="${CSS.escape(m.id)}"]`);
        if (cell) {
          cell.classList.toggle("is-speaking", Boolean(m.speaking));
          const md = cell.querySelector(".quad-cell-mood");
          if (md) {
            const badge = formatMemberStateBadge(m, moodObj);
            md.className = `quad-cell-mood${badge.cls ? ` ${badge.cls}` : ""}`;
            md.textContent = badge.text;
          }
        }
      }
    }
  }

  async function syncStageAndCouncil(snap) {
    if (!snap) return;
    const { prefs, live } = getCouncilInfo(snap);
    const isCouncilLounge = Boolean(live.active || prefs.enabled);
    const showLiveBar = Boolean(isCouncilLounge || live.has_detail);
    const effectiveMode = live.active ? String(live.mode || "council") : String(prefs.mode || "council");
    const isCasual = effectiveMode === "casual";

    if (els.councilLiveBar) {
      els.councilLiveBar.classList.toggle("hidden", !showLiveBar);
    }
    if (els.councilLiveDot) {
      els.councilLiveDot.className = `council-live-dot${
        live.active
          ? (isCasual ? " is-tea" : " is-live")
          : prefs.enabled
            ? (isCasual ? " is-tea" : " is-standby")
            : ""
      }`;
    }
    if (els.councilLivePhase) {
      if (live.active) {
        if (isCasual) {
          const rTag = live.total_rounds > 1 ? ` ${live.current_round || 1}/${live.total_rounds}` : "";
          els.councilLivePhase.textContent = `티타임 · 일상 수다${rTag}`;
        } else {
          const rTag = live.total_rounds ? `R${live.current_round || 1}/${live.total_rounds}` : "LIVE";
          els.councilLivePhase.textContent = `${rTag} · ${live.phase || live.topic || "원탁 진행 중"}`;
        }
      } else if (prefs.enabled) {
        const rosterPreview = buildCouncilRoster(snap);
        els.councilLivePhase.textContent = isCasual
          ? `TEA TIME · 일상 수다 · ${rosterPreview.length}명 · ${prefs.rounds || 1}R`
          : `COUNCIL STANDBY · ${rosterPreview.length}명 · ${prefs.rounds || 3}R`;
      } else if (live.has_detail) {
        const prevTag = live.mode === "casual" ? "최근 티타임" : "최근 원탁";
        els.councilLivePhase.textContent = `${prevTag} · ${live.topic || live.status || "완료"}`;
      }
    }
    if (els.btnCouncilEscalate) {
      const showEscalate = Boolean((isCasual && isCouncilLounge) || live.escalate_suggested);
      els.btnCouncilEscalate.classList.toggle("hidden", !showEscalate);
      els.btnCouncilEscalate.textContent = live.escalate_suggested ? "원탁 전환 권장" : "원탁 전환";
    }
    if (els.btnCouncilSheet) {
      els.btnCouncilSheet.classList.toggle("hidden", !live.has_detail);
      const sheetLabel = (live.mode === "casual" || (isCasual && !live.has_detail)) ? "수다 기록" : "발언록";
      els.btnCouncilSheet.textContent = sheetLabel;
      els.btnCouncilSheet.setAttribute("aria-label", `${sheetLabel} 열기`);
    }

    if (!isCouncilLounge) {
      state.quadMode = false;
      destroyQuadEngines();
      if (els.btnCouncilUnpin) els.btnCouncilUnpin.classList.add("hidden");
      if (els.btnCouncilQuad) els.btnCouncilQuad.classList.add("hidden");
      if (els.councilSpeechBar) els.councilSpeechBar.classList.add("hidden");
      if (els.councilDock) els.councilDock.classList.add("hidden");
      await syncVisualStage(snap.active_persona, snap.telemetry, snap.runtime, snap.mood, {
        isCouncilLounge: false,
        isManuallyPinned: false,
      });
      return;
    }

    const roster = buildCouncilRoster(snap);
    if (els.btnCouncilQuad) {
      const canQuad = roster.length >= 2;
      const gridLabel = roster.length >= 5 ? `${roster.length}인` : "2x2";
      els.btnCouncilQuad.textContent = gridLabel;
      els.btnCouncilQuad.classList.toggle("hidden", !canQuad);
      els.btnCouncilQuad.setAttribute("aria-pressed", state.quadMode ? "true" : "false");
    }

    if (state.quadMode && roster.length >= 2) {
      if (els.btnCouncilUnpin) els.btnCouncilUnpin.classList.add("hidden");
      if (els.councilDock) els.councilDock.classList.add("hidden");
      if (els.councilSpeechBar) {
        const viewTag = roster.length >= 5 ? `${roster.length}인` : "2x2";
        const summaryText =
          live.consensus_summary ||
          live.topic ||
          (isCasual
            ? `${viewTag} 티타임 뷰 (셀 클릭 시 스포트라이트 확대)`
            : `${viewTag} 멀티 라운지 (셀 클릭 시 스포트라이트 확대)`);
        els.councilSpeechBar.classList.remove("hidden");
        els.councilSpeechSpeaker.textContent = live.active ? (isCasual ? `TEA ${viewTag}` : `LIVE ${viewTag}`) : `STAGE ${viewTag}`;
        els.councilSpeechText.textContent = summaryText;
        if (els.councilSpeechMore) {
          els.councilSpeechMore.textContent = isCasual ? "기록 ↗" : "전문 ↗";
        }
      }
      await syncQuadView(roster, snap);
      return;
    }

    destroyQuadEngines();
    const { member: spotlight, isPinned } = arbitrateSpotlight(snap, roster, live);
    if (els.btnCouncilUnpin) {
      els.btnCouncilUnpin.classList.toggle("hidden", !isPinned);
    }

    if (spotlight) {
      const spMood = resolveMemberMood(snap, spotlight.id, spotlight);
      const pinSessionKey = isPinned ? `pin:${spotlight.id}:${state.councilPinSessionSeq}` : "";
      await syncVisualStage(spotlight, snap.telemetry, snap.runtime, spMood, {
        isCouncilLounge: true,
        isManuallyPinned: isPinned,
        pinSessionKey,
      });

      if (els.councilSpeechBar) {
        const cleanSpeech = spotlight.latest_speech ? spotlight.latest_speech.replace(/\s+/g, " ").trim() : "";
        const stLower = String(spotlight.state || "").toLowerCase();
        const line = isCasual
          ? (cleanSpeech ||
              (stLower === "passed"
                ? "말없이 표정으로 반응하고 있습니다."
                : stLower === "listening"
                  ? "대화를 경청하고 있습니다."
                  : "가볍게 말을 건네면 선택된 페르소나들과 티타임 수다가 시작됩니다."))
          : (spotlight.latest_stance ||
              cleanSpeech ||
              live.consensus_summary ||
              spotlight.specialty ||
              "채팅창에 안건을 입력하면 선택된 페르소나 원탁이 자동 시작됩니다.");
        const speakerLabel =
          isCasual && cleanSpeech && spotlight.reply_to
            ? `${spotlight.display_name || spotlight.id} → ${formatReplyTargetLabel(spotlight.reply_to, roster)}`
            : (spotlight.display_name || spotlight.id);
        const hasQueuedNext = !isPinned && live.active && state.spotlightQueue.length > 0;
        els.councilSpeechBar.classList.remove("hidden");
        els.councilSpeechSpeaker.textContent = speakerLabel;
        els.councilSpeechText.textContent = line;
        if (els.councilSpeechMore) {
          els.councilSpeechMore.textContent = hasQueuedNext ? "다음 ›" : (isCasual ? "기록 ↗" : "전문 ↗");
        }
        els.councilSpeechBar.setAttribute(
          "aria-label",
          hasQueuedNext
            ? "다음 말풍선으로 바로 넘기기"
            : (isCasual ? "티타임 수다 기록 열기" : "발언 전문 및 합의안 열기")
        );
      }
      renderCouncilDock(roster, spotlight.id, snap);
    }
  }

  function renderCouncilSheetContent(detail) {
    if (!els.councilSheetBody) return;
    els.councilSheetBody.textContent = "";
    const d = detail || {};
    const isCasual = String(d.mode || "council") === "casual";
    const parts = Array.isArray(d.participants) ? d.participants : [];
    const statusLabel = d.active
      ? (isCasual ? `LIVE · ${d.current_round || 1}/${d.total_rounds || 1}` : `LIVE · R${d.current_round || 1}/${d.total_rounds || 3}`)
      : (d.status || "IDLE").toUpperCase();
    if (els.councilSheetEyebrow) {
      const backendTag = d.backend ? ` · ${String(d.backend).toUpperCase()}` : "";
      els.councilSheetEyebrow.textContent = `${isCasual ? "TEA TIME · 일상 수다" : "PERSONA COUNCIL"} · ${statusLabel}${backendTag}`;
    }
    if (els.councilSheetTitle) {
      els.councilSheetTitle.textContent = d.phase || (isCasual ? "티타임 대화 기록" : "원탁 발언록");
    }

    if (d.topic) {
      const topicBox = document.createElement("div");
      topicBox.className = "sheet-topic-box";
      topicBox.textContent = `${isCasual ? "대화" : "안건"}: ${d.topic}`;
      els.councilSheetBody.append(topicBox);
    }

    if (isCasual && d.casual_metrics && typeof d.casual_metrics === "object") {
      const m = d.casual_metrics;
      const metricsBar = document.createElement("div");
      metricsBar.className = "sheet-casual-metrics";
      const rUsed = Number(m.resumed_count || 0);
      const rTotal = rUsed + Number(m.fresh_count || 0);
      const reuseTxt = rTotal > 0 ? ` · 세션 재사용 ${rUsed}/${rTotal}` : "";
      metricsBar.textContent =
        `발화 ${m.spoken_count || 0} · 표정 반응 ${m.passed_count || 0} · 경청 ${m.listening_count || 0} · ` +
        `평균 ${m.avg_chars || 0}자 · 초과 ${m.over_limit_count || 0}건 · 평균 ${((m.avg_duration_ms || 0) / 1000).toFixed(1)}s${reuseTxt}`;
      els.councilSheetBody.append(metricsBar);
    }

    if (d.consensus && typeof d.consensus === "object") {
      const card = document.createElement("section");
      card.className = "sheet-consensus-card";
      const lbl = document.createElement("span");
      lbl.className = "sheet-section-label";
      lbl.textContent = "CHAIR CONSENSUS · 최종 합의안";
      card.append(lbl);
      if (d.consensus.summary) {
        const p = document.createElement("p");
        p.className = "sheet-member-speech";
        p.textContent = d.consensus.summary;
        card.append(p);
      }
      for (const [key, title] of [
        ["consensus_points", "핵심 합의"],
        ["recommended_next_steps", "실행 항목"],
        ["open_tradeoffs", "남은 트레이드오프"],
        ["open_tensions", "잔여 쟁점"],
      ]) {
        const arr = Array.isArray(d.consensus[key]) ? d.consensus[key] : [];
        if (!arr.length) continue;
        const sub = document.createElement("span");
        sub.className = "sheet-section-label";
        sub.textContent = title;
        const ul = document.createElement("ul");
        ul.className = "sheet-list";
        for (const item of arr) {
          const li = document.createElement("li");
          li.textContent = String(item);
          ul.append(li);
        }
        card.append(sub, ul);
      }
      els.councilSheetBody.append(card);
    }

    if (!parts.length) {
      const empty = document.createElement("p");
      empty.className = "field-hint";
      empty.textContent = isCasual ? "아직 기록된 티타임 대화가 없습니다." : "아직 기록된 원탁 회의 발언이 없습니다.";
      els.councilSheetBody.append(empty);
      return;
    }

    // Put current spotlight member first for instant reading
    const ordered = [...parts].sort((a, b) => {
      if (a.id === state.lastSpotlightId) return -1;
      if (b.id === state.lastSpotlightId) return 1;
      return 0;
    });

    for (const p of ordered) {
      const card = document.createElement("article");
      card.className = `sheet-member-card${p.id === state.lastSpotlightId ? " is-spotlight" : ""}`;

      const head = document.createElement("div");
      head.className = "sheet-member-head";

      const nm = document.createElement("span");
      nm.className = "sheet-member-name";
      const chairMark = !isCasual && p.id === d.chair_id ? " ★" : "";
      nm.textContent = `${p.display_name || p.id}${chairMark}`;
      if (isCasual && p.reply_to && p.latest_speech) {
        const rtag = document.createElement("span");
        rtag.className = "sheet-reply-tag";
        rtag.textContent = `→ ${formatReplyTargetLabel(p.reply_to, parts)}`;
        nm.append(rtag);
      }

      const meta = document.createElement("span");
      meta.className = "sheet-member-meta";
      const eff = p.effort && p.effort !== "auto" ? `/${p.effort}` : "";
      const durTxt = p.duration_ms ? ` · ${(p.duration_ms / 1000).toFixed(1)}s` : "";
      meta.textContent = `${p.model || "inherit"}${eff} · ${(p.mood || "default").toUpperCase()}${durTxt}`;

      head.append(nm, meta);
      const stBadge = formatMemberStateBadge(p, null);
      if (stBadge.cls === "is-error" || stBadge.cls === "is-retrying" || stBadge.cls === "is-passed" || stBadge.cls === "is-listening") {
        const pill = document.createElement("span");
        pill.className = `sheet-state-pill ${stBadge.cls}`;
        pill.textContent = stBadge.text;
        head.append(pill);
      }
      card.append(head);

      if (!isCasual && p.latest_stance) {
        const st = document.createElement("div");
        st.className = "sheet-member-stance";
        st.textContent = p.latest_stance;
        card.append(st);
      }

      const speech = document.createElement("p");
      speech.className = "sheet-member-speech";
      const stLower = String(p.state || "").toLowerCase();
      if (p.latest_speech) {
        speech.textContent = p.latest_speech;
      } else if (stLower === "passed") {
        speech.textContent = `말없이 표정(${p.mood || "default"})으로 반응했습니다.`;
      } else if (stLower === "listening") {
        speech.textContent = "다른 멤버의 이야기를 경청했습니다.";
      } else {
        speech.textContent = "(발언 대기 중)";
      }
      card.append(speech);

      els.councilSheetBody.append(card);
    }
  }

  async function openCouncilSheet() {
    if (!els.councilSheet) return;
    const { live } = getCouncilInfo(state.snap);
    renderCouncilSheetContent(live);
    if (typeof els.councilSheet.showModal === "function") {
      if (!els.councilSheet.open) els.councilSheet.showModal();
    } else {
      els.councilSheet.setAttribute("open", "");
    }
    try {
      const res = await sidecarFetch("/api/council/detail", { method: "GET" });
      if (res.ok) {
        const data = await res.json();
        if (data && data.ok && data.live) {
          renderCouncilSheetContent(data.live);
        }
      }
    } catch {}
  }

  function getHostCapabilities(runtime) {
    const rt = runtime || {};
    if (rt.host_capabilities && typeof rt.host_capabilities === "object") {
      return {
        telemetry: Boolean(rt.host_capabilities.telemetry),
        quota: Boolean(rt.host_capabilities.quota),
        conversations: Boolean(rt.host_capabilities.conversations),
        slot_status: Boolean(rt.host_capabilities.slot_status),
        host_preload: Boolean(rt.host_capabilities.host_preload),
      };
    }
    // Backward compatibility with legacy v4.0.0 servers lacking `host_capabilities`
    return {
      telemetry: true,
      quota: true,
      conversations: Boolean(rt.conversations_available),
      slot_status: true,
      host_preload: true,
    };
  }

  function getHostDisplayName(runtime) {
    const rt = runtime || {};
    const explicit = String(rt.host_display_name || "").trim();
    if (explicit) return explicit;
    const hid = String(rt.host_id || "").trim();
    if (hid && hid !== "neutral") return hid;
    return "Host";
  }

  function getHostSlot(sourceObj) {
    if (!sourceObj || typeof sourceObj !== "object") return null;
    return sourceObj.host_slot || null;
  }

  function renderSwitcher(personas, slotInfo = null) {
    const list = Array.isArray(personas) ? personas : [];
    const rt = (state.snap && state.snap.runtime) || {};
    const caps = getHostCapabilities(rt);
    const hostName = getHostDisplayName(rt);
    const slot = caps.slot_status ? (slotInfo || getHostSlot(rt)) : null;
    if (slot && slot.configured) {
      if (slot.synced) {
        els.switcherCount.textContent = `${list.length} · SYNC`;
        els.switcherCount.classList.remove("slot-desync");
        els.switcherCount.classList.add("slot-synced");
        els.switcherCount.title = `${hostName} 슬롯(${slot.slot_plugin}) 동기화 일치 확인`;
      } else {
        const actual = slot.detected_persona || "불일치";
        els.switcherCount.textContent = `DESYNC · ${list.length}`;
        els.switcherCount.classList.remove("slot-synced");
        els.switcherCount.classList.add("slot-desync");
        els.switcherCount.title = `${hostName} 슬롯 불일치(현재 파일: ${actual}) — 활성 페르소나를 눌러 재동기화하십시오`;
      }
    } else {
      els.switcherCount.textContent = `${list.length}`;
      els.switcherCount.classList.remove("slot-desync", "slot-synced");
      els.switcherCount.title = "";
    }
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
      const hasDual = b.five_hour_pct !== undefined && b.five_hour_pct !== null;
      const primaryPct = Number(hasDual ? b.five_hour_pct : (b.remaining_pct ?? 0));
      const weeklyPct = b.weekly_pct !== undefined && b.weekly_pct !== null ? Number(b.weekly_pct) : null;
      const isCurrentFamily =
        (b.family === "Gemini" && (activeModel.includes("gemini") || activeModel.includes("orchestrator"))) ||
        (b.family === "Claude" && (activeModel.includes("claude") || (String(b.display_label || "").toLowerCase().includes("gpt") && activeModel.includes("gpt")))) ||
        (b.family === "GPT" && activeModel.includes("gpt"));

      const row = document.createElement("div");
      row.className = "quota-row";

      const head = document.createElement("div");
      head.className = "quota-row-head";

      const fam = document.createElement("span");
      fam.className = `quota-family${isCurrentFamily ? " active-family" : ""}`;
      const labelName = b.display_label || b.family;
      fam.textContent = isCurrentFamily ? `${labelName} ●` : labelName;

      const meta = document.createElement("span");
      meta.className = "quota-meta";
      const cd5 = formatResetCountdown(hasDual ? (b.five_hour_reset || b.reset_time) : b.reset_time);
      const prefix5 = hasDual ? "5h " : "";
      meta.textContent = cd5 ? `${prefix5}${primaryPct.toFixed(1)}% · ${cd5}` : `${prefix5}${primaryPct.toFixed(1)}%`;

      head.append(fam, meta);

      const track = document.createElement("div");
      track.className = "meter-track";
      track.setAttribute("role", "progressbar");
      track.setAttribute("aria-label", `${labelName} 잔여 할당량`);
      track.setAttribute("aria-valuemin", "0");
      track.setAttribute("aria-valuemax", "100");
      track.setAttribute("aria-valuenow", String(Math.round(primaryPct)));

      const fill = document.createElement("div");
      fill.className = "meter-fill";
      if (primaryPct <= 15) fill.classList.add("danger");
      else if (primaryPct <= 35) fill.classList.add("warn");
      fill.style.width = `${Math.min(100, Math.max(0, primaryPct))}%`;

      track.append(fill);
      row.append(head, track);

      if (weeklyPct !== null) {
        const subRow = document.createElement("div");
        subRow.className = "quota-sub-row";
        const wLbl = document.createElement("span");
        wLbl.textContent = "WEEKLY";
        const wMeta = document.createElement("span");
        const cdW = formatResetCountdown(b.weekly_reset);
        wMeta.textContent = cdW ? `${weeklyPct.toFixed(1)}% · ${cdW}` : `${weeklyPct.toFixed(1)}%`;
        subRow.append(wLbl, wMeta);

        const wTrack = document.createElement("div");
        wTrack.className = "meter-track slim";
        wTrack.setAttribute("role", "progressbar");
        wTrack.setAttribute("aria-label", `${labelName} 주간 잔여 할당량`);
        wTrack.setAttribute("aria-valuemin", "0");
        wTrack.setAttribute("aria-valuemax", "100");
        wTrack.setAttribute("aria-valuenow", String(Math.round(weeklyPct)));

        const wFill = document.createElement("div");
        wFill.className = "meter-fill kv";
        if (weeklyPct <= 15) wFill.classList.add("danger");
        else if (weeklyPct <= 35) wFill.classList.add("warn");
        wFill.style.width = `${Math.min(100, Math.max(0, weeklyPct))}%`;

        wTrack.append(wFill);
        row.append(subRow, wTrack);
      }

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
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      state.etag = "";
      state.live2dFailedUrl = "";
      state.puppetFailedUrl = "";
      if (isResync) {
        state.activeVisualSig = "";
      }
      const slot = getHostSlot(data);
      const disp = data.display_name || personaId;
      if (slot && slot.configured && !slot.synced) {
        showToast(`전환 경고: ${disp} — 호스트 슬롯 불일치 감지`);
      } else if (slot && slot.configured && slot.synced) {
        showToast(
          isResync
            ? `재동기화 완료: ${disp} · 호스트 슬롯 확인`
            : `페르소나 전환: ${disp} · 호스트 슬롯 확인`
        );
      } else {
        showToast(
          isResync
            ? `활성 페르소나 강제 재동기화: ${disp}`
            : `활성 페르소나 전환: ${disp}`
        );
      }
      await poll({ force: true });
    } catch (err) {
      showToast(`전환 실패: ${err.message}`);
    } finally {
      state.switching = false;
      if (state.snap) renderSwitcher(state.snap.personas);
    }
  }

  function showAuthGate(message = "") {
    state.authRequired = true;
    clearTimeout(state.pollTimer);
    releaseLive2DEngine();
    if (state.puppetEngine) state.puppetEngine.unload();
    destroyQuadEngines();
    state.activeVisualSig = "";
    if (els.authGate) {
      els.authGate.classList.remove("hidden");
      if (els.authError) {
        if (message) {
          els.authError.textContent = message;
          els.authError.classList.remove("hidden");
        } else {
          els.authError.textContent = "";
          els.authError.classList.add("hidden");
        }
      }
      if (els.authTokenInput) {
        els.authTokenInput.focus();
      }
    }
  }

  function hideAuthGate() {
    state.authRequired = false;
    if (els.authGate) els.authGate.classList.add("hidden");
    if (els.authError) {
      els.authError.textContent = "";
      els.authError.classList.add("hidden");
    }
    if (els.authTokenInput) els.authTokenInput.value = "";
  }

  function syncRuntimeControls(runtime) {
    const rt = runtime || {};
    const caps = getHostCapabilities(rt);
    const hostName = getHostDisplayName(rt);
    const remoteMode = rt.gateway_mode === "remote" || state.isRemote;
    state.isRemote = remoteMode;
    if (els.remotePill) els.remotePill.classList.toggle("hidden", !remoteMode);
    if (els.btnLogout) els.btnLogout.classList.toggle("hidden", !remoteMode);

    // Capability-driven telemetry & quota card visibility
    if (els.ctxCard) els.ctxCard.classList.toggle("hidden", !caps.telemetry);
    if (els.kvCard) els.kvCard.classList.toggle("hidden", !caps.telemetry);
    if (els.quotaCard) els.quotaCard.classList.toggle("hidden", !caps.quota);
    if (els.metricsDeck) {
      els.metricsDeck.classList.toggle("hidden", !caps.telemetry && !caps.quota);
    }

    const canNewChat =
      Boolean(caps.conversations && rt.conversations_available) &&
      (!remoteMode || rt.remote_allow_new_chat !== false);
    if (els.btnNewChat) {
      els.btnNewChat.classList.toggle("hidden", !canNewChat);
      els.btnNewChat.title = `${hostName} 새 채팅 생성`;
    }
    if (els.ncHostEyebrow) {
      els.ncHostEyebrow.textContent = `${hostName.toUpperCase()} · CONVERSATION SERVICE`;
    }
    if (els.ncOpenWeb) {
      const rawUrl = String(rt.host_web_url || "").trim();
      const safeUrl = /^https?:\/\//i.test(rawUrl) ? rawUrl : "";
      if (safeUrl) {
        els.ncOpenWeb.href = safeUrl;
        els.ncOpenWeb.textContent = `${hostName} 웹에서 열기 ↗`;
        els.ncOpenWeb.classList.remove("hidden");
      } else {
        els.ncOpenWeb.removeAttribute("href");
        els.ncOpenWeb.classList.add("hidden");
      }
    }

    const hubMeta = rt.local_hub || {};
    const qPending = Math.max(0, Number(hubMeta.quarantine_pending || 0));
    if (els.hubQBadge) {
      els.hubQBadge.textContent = String(qPending);
      els.hubQBadge.classList.toggle("hidden", qPending === 0);
    }
    if (els.btnHubDialog) {
      els.btnHubDialog.classList.toggle("has-pending", qPending > 0);
    }
  }

  function populateModelSelect(models, preferredId) {
    if (!els.ncModel) return;
    const prev = preferredId || els.ncModel.value || "pro";
    els.ncModel.textContent = "";

    const list = Array.isArray(models) ? models : [];
    const availableIds = new Set();
    if (list.length) {
      const byFamily = new Map();
      for (const m of list) {
        if (!m || !m.id || !m.label) continue;
        const fam = m.family || "Models";
        if (!byFamily.has(fam)) byFamily.set(fam, []);
        byFamily.get(fam).push(m);
        availableIds.add(m.id);
      }
      for (const [fam, items] of byFamily.entries()) {
        const grp = document.createElement("optgroup");
        grp.label = fam;
        for (const m of items) {
          const opt = document.createElement("option");
          opt.value = m.id;
          const pctTxt = typeof m.remaining_pct === "number" ? ` · ${Math.round(m.remaining_pct)}%` : "";
          opt.textContent = `${m.label}${pctTxt}`;
          grp.append(opt);
        }
        els.ncModel.append(grp);
      }
    }

    const tierGrp = document.createElement("optgroup");
    tierGrp.label = "자동 티어 (폴백)";
    for (const [id, lbl] of [
      ["pro", "Pro (자동)"],
      ["flash", "Flash (자동)"],
      ["flash_lite", "Flash Lite (자동)"],
    ]) {
      const opt = document.createElement("option");
      opt.value = id;
      opt.textContent = lbl;
      tierGrp.append(opt);
      availableIds.add(id);
    }
    els.ncModel.append(tierGrp);

    if (availableIds.has(prev)) {
      els.ncModel.value = prev;
    } else if (list.length && list[0].id) {
      els.ncModel.value = list[0].id;
    } else {
      els.ncModel.value = "pro";
    }
  }

  function updateProjectHint() {
    if (!els.ncProject || !els.ncProjectHint) return;
    const pid = els.ncProject.value;
    if (els.btnNcAlias) {
      els.btnNcAlias.disabled = !pid;
    }
    if (!pid) {
      els.ncProjectHint.classList.add("hidden");
      if (els.ncAliasRow) els.ncAliasRow.classList.add("hidden");
      return;
    }
    const item = state.projectItemsById.get(pid);
    if (!item) {
      els.ncProjectHint.textContent = `ID: ${pid}`;
      els.ncProjectHint.classList.remove("hidden");
      return;
    }
    const parts = [];
    if (item.sample_title) parts.push(`최근 대화: ${item.sample_title}`);
    if (item.conversation_count) parts.push(`${item.conversation_count}개 세션`);
    parts.push(`ID ${pid.slice(0, 8)}`);
    els.ncProjectHint.textContent = parts.join(" · ");
    els.ncProjectHint.classList.remove("hidden");
  }

  function populateProjectSelect(projectItems, defaultProjectId, keepSelection = "") {
    if (!els.ncProject) return;
    const prevVal = keepSelection || els.ncProject.value || defaultProjectId || "";
    els.ncProject.textContent = "";
    state.projectItemsById.clear();

    const outOpt = document.createElement("option");
    outOpt.value = "";
    outOpt.textContent = "프로젝트 외부 (기본)";
    els.ncProject.append(outOpt);

    const list = Array.isArray(projectItems) ? projectItems : [];
    for (const item of list) {
      if (!item || !item.id) continue;
      state.projectItemsById.set(item.id, item);
      const opt = document.createElement("option");
      opt.value = item.id;
      const isDef = defaultProjectId && item.id === defaultProjectId;
      opt.textContent = isDef ? `★ ${item.label || item.id}` : item.label || item.id;
      els.ncProject.append(opt);
    }

    if (prevVal && state.projectItemsById.has(prevVal)) {
      els.ncProject.value = prevVal;
    }
    updateProjectHint();
  }

  async function openNewChatDialog() {
    if (!els.newChatDialog) return;
    if (els.ncError) {
      els.ncError.textContent = "";
      els.ncError.classList.add("hidden");
    }
    if (els.ncResult) els.ncResult.classList.add("hidden");
    if (els.ncAliasRow) els.ncAliasRow.classList.add("hidden");

    // Populate persona selector from current snapshot
    if (els.ncPersona && state.snap && Array.isArray(state.snap.personas)) {
      els.ncPersona.textContent = "";
      const activeId = state.snap.active_persona ? state.snap.active_persona.id : "";
      for (const p of state.snap.personas) {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = `${p.display_name || p.id} (${p.id})`;
        if (p.id === activeId) opt.selected = true;
        els.ncPersona.append(opt);
      }
    }

    const rt = (state.snap && state.snap.runtime) || {};
    const curSessionModel = (state.snap && state.snap.telemetry && state.snap.telemetry.model) || "";
    const snapModels = (state.snap && state.snap.quota && state.snap.quota.models) || [];
    populateModelSelect(snapModels, curSessionModel || rt.default_model || "pro");

    if (typeof els.newChatDialog.showModal === "function") {
      els.newChatDialog.showModal();
    } else {
      els.newChatDialog.setAttribute("open", "");
    }

    // Fetch live conversations, exact models & human-readable project list
    if (els.ncRecentList) {
      els.ncRecentList.textContent = "불러오는 중...";
    }
    try {
      const res = await sidecarFetch("/api/conversations", { method: "GET" });
      if (res.status === 401) {
        els.newChatDialog.close();
        showAuthGate("세션이 만료되었습니다. 토큰을 다시 입력하십시오.");
        return;
      }
      const data = await res.json();
      if (Array.isArray(data.models) && data.models.length) {
        populateModelSelect(data.models, curSessionModel || data.default_model || rt.default_model || "");
      }
      const pItems =
        Array.isArray(data.project_items) && data.project_items.length
          ? data.project_items
          : (Array.isArray(data.projects) ? data.projects : []).map((pid) => ({
              id: pid,
              alias: "",
              label: `프로젝트 ${pid.slice(0, 8)}`,
              sample_title: "",
              conversation_count: 0,
            }));
      populateProjectSelect(pItems, data.default_project_id || rt.default_project_id || "");

      if (els.ncRecentList) {
        els.ncRecentList.textContent = "";
        const list = Array.isArray(data.conversations) ? data.conversations.slice(0, 6) : [];
        if (!list.length) {
          const empty = document.createElement("span");
          empty.className = "field-hint";
          empty.textContent = data.available ? "최근 대화가 없습니다." : `연결 불가 (${data.reason || "offline"})`;
          els.ncRecentList.append(empty);
        } else {
          for (const c of list) {
            const row = document.createElement("div");
            row.className = "recent-item";
            const t = document.createElement("span");
            t.className = "recent-title";
            t.textContent = c.title || c.id;
            const st = document.createElement("span");
            const isRun = String(c.run_state || "").includes("RUNNING");
            st.className = `recent-state${isRun ? " running" : ""}`;
            st.textContent = isRun ? "RUN" : "IDLE";
            row.append(t, st);
            els.ncRecentList.append(row);
          }
        }
      }
    } catch {
      if (els.ncRecentList) {
        els.ncRecentList.textContent = "대화 목록을 불러오지 못했습니다.";
      }
    }
  }

  const CONN_STATE_META = {
    live: { label: "LIVE", title: "실시간 SSE 연결됨" },
    sse_degraded_polling: { label: "POLLING", title: "SSE 강등 · ETag 304 폴링 폴백 모드" },
    bridge_disconnected: { label: "NO BRIDGE", title: "호스트 브리지 연결 끊김 (fail-closed)" },
    token_expired: { label: "AUTH", title: "토큰 만료 · 재인증 필요" },
    scope_denied: { label: "DENIED", title: "권한 거부 (403 scope_denied)" },
    doze_resume: { label: "RESYNC", title: "백그라운드 복귀 동기화 중" },
    daemon_down: { label: "OFFLINE", title: "loci-daemon 연결 끊김" },
  };

  function resolveConnectionState() {
    if (state.authRequired) return "token_expired";
    if (state.scopeDenied) return "scope_denied";
    if (state.daemonDown) return "daemon_down";
    if (state.dozeResuming) return "doze_resume";
    const br = state.snap && state.snap.runtime && state.snap.runtime.bridge;
    if (br && br.connected === false && state.snap.runtime && state.snap.runtime.host_id === "neutral") {
      return "bridge_disconnected";
    }
    if (state.sseStatus === "live") return "live";
    return "sse_degraded_polling";
  }

  function renderConnectionState() {
    if (!els.connPill) return;
    const code = resolveConnectionState();
    const meta = CONN_STATE_META[code] || CONN_STATE_META.sse_degraded_polling;
    els.connPill.dataset.conn = code;
    els.connPill.textContent = meta.label;
    els.connPill.title = meta.title;
  }

  function closeSseStream() {
    clearTimeout(state.sseOpenTimer);
    clearTimeout(state.sseRetryTimer);
    if (state.sseSource) {
      try {
        state.sseSource.close();
      } catch {}
      state.sseSource = null;
    }
  }

  function broadcastSseMsg(payload) {
    if (!state.bc) return;
    try {
      state.bc.postMessage({ ...payload, sender: state.tabId, ts: Date.now() });
    } catch {}
  }

  function degradeSseToPolling(reason) {
    closeSseStream();
    state.sseStatus = "degraded";
    renderConnectionState();
    broadcastSseMsg({ type: "sse_state", status: "degraded", reason: reason || "degraded" });
    clearTimeout(state.pollTimer);
    if (!state.authRequired) {
      state.pollTimer = setTimeout(() => poll({ force: false }), document.hidden ? HIDDEN_POLL_MS : ACTIVE_POLL_MS);
    }
  }

  function buildEventsUrl() {
    const qs = new URLSearchParams();
    const tok = urlParams.get("token");
    if (tok && !state.isRemote) qs.set("token", tok);
    const tail = qs.toString();
    return tail ? `/api/events?${tail}` : "/api/events";
  }

  function openSseAsLeader() {
    if (state.authRequired || document.hidden || typeof EventSource !== "function") {
      state.sseStatus = "degraded";
      renderConnectionState();
      return;
    }
    if (!state.isSseLeader || state.sseSource) return;
    closeSseStream();
    state.sseStatus = "connecting";
    let opened = false;
    try {
      const es = new EventSource(buildEventsUrl(), { withCredentials: true });
      state.sseSource = es;
      // Detect silent proxy/AdGuard WFP buffering when initial `: connected` flush never arrives
      state.sseOpenTimer = setTimeout(() => {
        if (!opened) {
          degradeSseToPolling("open_timeout_buffering");
        }
      }, SSE_OPEN_TIMEOUT_MS);

      es.onopen = () => {
        opened = true;
        clearTimeout(state.sseOpenTimer);
        state.sseErrorCount = 0;
        state.sseStatus = "live";
        renderConnectionState();
        broadcastSseMsg({ type: "sse_state", status: "live" });
      };

      es.addEventListener("snapshot", () => {
        broadcastSseMsg({ type: "snapshot" });
        if (!state.authRequired) poll({ force: false });
      });

      es.addEventListener("resync", () => {
        state.etag = "";
        broadcastSseMsg({ type: "resync" });
        if (!state.authRequired) poll({ force: true });
      });

      es.onerror = () => {
        clearTimeout(state.sseOpenTimer);
        state.sseErrorCount += 1;
        if (!opened || state.sseErrorCount >= 2 || es.readyState === EventSource.CLOSED) {
          degradeSseToPolling("error_or_503");
        }
      };
    } catch {
      degradeSseToPolling("eventsource_unavailable");
    }
  }

  function initBroadcastCoordinator() {
    if (typeof BroadcastChannel !== "function") {
      state.isSseLeader = true;
      return;
    }
    try {
      const bc = new BroadcastChannel(SSE_CHANNEL_NAME);
      state.bc = bc;
      bc.onmessage = (evt) => {
        const msg = evt && evt.data;
        if (!msg || msg.sender === state.tabId) return;
        if (msg.type === "leader_ping" || msg.type === "leader_claim") {
          state.lastLeaderPingAt = Date.now();
          if (state.isSseLeader && String(msg.sender) < state.tabId) {
            state.isSseLeader = false;
            closeSseStream();
          }
        } else if (msg.type === "leader_resign") {
          state.lastLeaderPingAt = 0;
        } else if (msg.type === "sse_state") {
          state.sseStatus = msg.status === "live" ? "live" : "degraded";
          renderConnectionState();
        } else if (msg.type === "snapshot") {
          if (!state.authRequired) poll({ force: false });
        } else if (msg.type === "resync") {
          state.etag = "";
          if (!state.authRequired) poll({ force: true });
        }
      };

      const electLoop = () => {
        if (document.hidden || state.authRequired) {
          if (state.isSseLeader) {
            state.isSseLeader = false;
            closeSseStream();
            broadcastSseMsg({ type: "leader_resign" });
          }
          return;
        }
        const now = Date.now();
        if (state.isSseLeader) {
          broadcastSseMsg({ type: "leader_ping" });
          if (!state.sseSource && state.sseStatus !== "degraded") {
            openSseAsLeader();
          }
        } else if (now - state.lastLeaderPingAt > SSE_LEADER_TTL_MS) {
          state.isSseLeader = true;
          state.lastLeaderPingAt = now;
          broadcastSseMsg({ type: "leader_claim" });
          if (state.sseStatus !== "degraded") {
            openSseAsLeader();
          }
        }
      };

      state.leaderTimer = setInterval(electLoop, SSE_LEADER_PING_MS);
      state.isSseLeader = true;
      broadcastSseMsg({ type: "leader_claim" });
      window.addEventListener("pagehide", () => {
        if (state.isSseLeader) {
          broadcastSseMsg({ type: "leader_resign" });
          closeSseStream();
        }
        clearInterval(state.leaderTimer);
        try {
          bc.close();
        } catch {}
      });
    } catch {
      state.isSseLeader = true;
    }
  }

  async function poll({ force = false, forceQuota = false } = {}) {
    clearTimeout(state.pollTimer);
    if (state.authRequired) {
      renderConnectionState();
      return;
    }
    try {
      const cid = currentConversationId();
      const qs = new URLSearchParams();
      if (cid) qs.set("conversationId", cid);
      if (forceQuota) qs.set("forceQuota", "1");

      const headers = {};
      if (state.etag && !force) headers["If-None-Match"] = state.etag;
      if (document.hidden) headers["X-Sidecar-Background-Poll"] = "1";

      const res = await sidecarFetch(`/api/snapshot?${qs.toString()}`, { method: "GET", headers });
      if (res.status === 401) {
        closeSseStream();
        state.scopeDenied = false;
        state.daemonDown = false;
        state.dozeResuming = false;
        showAuthGate("");
        renderConnectionState();
        return;
      }
      if (res.status === 403) {
        state.scopeDenied = true;
        state.daemonDown = false;
        state.dozeResuming = false;
        renderConnectionState();
        return;
      }
      state.scopeDenied = false;
      state.daemonDown = false;
      state.dozeResuming = false;
      if (res.status === 304) {
        // Unchanged; keep countdown fresh if quota is live
        if (state.snap && state.snap.quota && state.snap.quota.available) {
          renderQuota(state.snap.quota, state.snap.telemetry);
        }
      } else if (res.ok) {
        hideAuthGate();
        const nextEtag = res.headers.get("ETag") || "";
        const data = await res.json();
        state.etag = nextEtag;
        state.snap = data;

        syncRuntimeControls(data.runtime);
        renderTelemetry(data.telemetry);
        renderQuota(data.quota, data.telemetry);
        renderCouncilRemote(data);
        renderSwitcher(data.personas, getHostSlot(data.runtime));
        await syncStageAndCouncil(data);
      }
      renderConnectionState();
    } catch {
      state.daemonDown = true;
      state.dozeResuming = false;
      renderConnectionState();
    } finally {
      if (!state.authRequired) {
        let interval = ACTIVE_POLL_MS;
        if (document.hidden) {
          interval = HIDDEN_POLL_MS;
        } else if (state.sseStatus === "live" && !state.daemonDown) {
          interval = SSE_BACKUP_POLL_MS;
        }
        state.pollTimer = setTimeout(() => poll(), interval);
      }
    }
  }

  // Progressive enhancement fallback for `<input type="checkbox" switch>` (modern-web-guidance)
  if (els.councilToggle && !("switch" in HTMLInputElement.prototype)) {
    els.councilToggle.setAttribute("role", "switch");
    els.councilToggle.classList.add("is-switch-fallback");
  }

  // Progressive enhancement fallback for `<dialog closedby="any">` using pointer-rect check
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const isOutsideDialog = (e, dlg) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dlg of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dlg.addEventListener("pointerdown", (e) => {
        pressedOutside = isOutsideDialog(e, dlg);
      });
      dlg.addEventListener("pointerup", (e) => {
        if (pressedOutside && isOutsideDialog(e, dlg) && dlg.open) {
          dlg.close();
        }
        pressedOutside = false;
      });
    }
  }

  // Observe panel width for responsive layout styling (never force-disable user's grid toggle)
  if (els.panelRoot && typeof ResizeObserver === "function") {
    const panelRo = new ResizeObserver((entries) => {
      const w = entries[0] ? entries[0].contentRect.width : els.panelRoot.clientWidth;
      state.isWidePanel = w >= WIDE_PANEL_MIN_PX;
    });
    panelRo.observe(els.panelRoot);
    state.isWidePanel = els.panelRoot.clientWidth >= WIDE_PANEL_MIN_PX;
  }

  // Progressive enhancement roving-tabindex fallback for `focusgroup="toolbar wrap"` (modern-web-guidance)
  if (els.councilToolbar && !("focusGroup" in HTMLElement.prototype)) {
    const toolbarItems = Array.from(els.councilToolbar.querySelectorAll("button"));
    if (toolbarItems.length > 0) {
      toolbarItems.forEach((b, i) => {
        b.tabIndex = i === 0 ? 0 : -1;
      });
      els.councilToolbar.addEventListener("focusin", ({ target }) => {
        if (toolbarItems.includes(target)) {
          toolbarItems.forEach((b) => {
            b.tabIndex = b === target ? 0 : -1;
          });
        }
      });
      els.councilToolbar.addEventListener("keydown", (e) => {
        const idx = toolbarItems.indexOf(document.activeElement);
        if (idx < 0) return;
        const rtl = getComputedStyle(els.councilToolbar).direction === "rtl";
        let nextIdx = -1;
        if (e.key === "ArrowRight") {
          nextIdx = (idx + (rtl ? -1 : 1) + toolbarItems.length) % toolbarItems.length;
        } else if (e.key === "ArrowLeft") {
          nextIdx = (idx + (rtl ? 1 : -1) + toolbarItems.length) % toolbarItems.length;
        } else if (e.key === "Home") {
          nextIdx = 0;
        } else if (e.key === "End") {
          nextIdx = toolbarItems.length - 1;
        }
        if (nextIdx >= 0) {
          e.preventDefault();
          toolbarItems.forEach((b, i) => {
            b.tabIndex = i === nextIdx ? 0 : -1;
          });
          toolbarItems[nextIdx].focus();
        }
      });
    }
  }

  // Council remote & lounge event bindings
  if (els.councilToggle) {
    els.councilToggle.addEventListener("change", () => {
      saveCouncilPrefs({ enabled: Boolean(els.councilToggle.checked) });
    });
  }
  if (els.councilModeGroup) {
    for (const btn of els.councilModeGroup.querySelectorAll(".mode-btn")) {
      btn.addEventListener("click", () => {
        if (btn.getAttribute("aria-disabled") === "true") return;
        const nextMode = btn.dataset.mode === "casual" ? "casual" : "council";
        const curPrefs = getCouncilInfo(state.snap).prefs;
        if (curPrefs.mode === nextMode) return;
        saveCouncilPrefs({ mode: nextMode });
      });
    }
  }
  if (els.councilProfileGroup) {
    for (const btn of els.councilProfileGroup.querySelectorAll(".profile-btn")) {
      btn.addEventListener("click", () => {
        if (btn.getAttribute("aria-disabled") === "true") return;
        const nextProfile = btn.dataset.profile === "beta" ? "beta" : "alpha";
        const curPrefs = getCouncilInfo(state.snap).prefs;
        if (String(curPrefs.profile || "alpha") === nextProfile) return;
        saveCouncilPrefs({ profile: nextProfile });
      });
    }
  }
  if (els.councilRoundsGroup) {
    for (const btn of els.councilRoundsGroup.querySelectorAll(".round-btn")) {
      btn.addEventListener("click", () => {
        if (btn.getAttribute("aria-disabled") === "true") return;
        const rounds = Number(btn.dataset.rounds || 3);
        saveCouncilPrefs({ rounds });
      });
    }
  }
  if (els.councilEffortGroup) {
    for (const btn of els.councilEffortGroup.querySelectorAll(".effort-btn")) {
      btn.addEventListener("click", () => {
        if (btn.getAttribute("aria-disabled") === "true") return;
        const casualEffort = String(btn.dataset.effort || "auto");
        const curPrefs = getCouncilInfo(state.snap).prefs;
        if (String(curPrefs.casual_effort || "auto") === casualEffort) return;
        saveCouncilPrefs({ casual_effort: casualEffort });
      });
    }
  }
  if (els.councilSpeakersGroup) {
    for (const btn of els.councilSpeakersGroup.querySelectorAll(".speaker-btn")) {
      btn.addEventListener("click", () => {
        if (btn.getAttribute("aria-disabled") === "true") return;
        const casualMaxSpeakers = Number(btn.dataset.speakers || 3);
        const curPrefs = getCouncilInfo(state.snap).prefs;
        if (Number(curPrefs.casual_max_speakers || 3) === casualMaxSpeakers) return;
        saveCouncilPrefs({ casual_max_speakers: casualMaxSpeakers });
      });
    }
  }
  if (els.btnCouncilEscalate) {
    els.btnCouncilEscalate.addEventListener("click", () => {
      saveCouncilPrefs({ mode: "council", enabled: true });
    });
  }
  if (els.btnCouncilUnpin) {
    els.btnCouncilUnpin.addEventListener("click", () => {
      state.councilPinId = "";
      state.live2dLostPinKey = "";
      if (state.snap) syncStageAndCouncil(state.snap);
      showToast("스포트라이트 자동 순환 복귀");
    });
  }
  if (els.btnCouncilQuad) {
    els.btnCouncilQuad.addEventListener("click", () => {
      state.quadMode = !state.quadMode;
      if (!state.quadMode) destroyQuadEngines();
      if (state.snap) syncStageAndCouncil(state.snap);
    });
  }
  if (els.btnCouncilSheet) {
    els.btnCouncilSheet.addEventListener("click", () => openCouncilSheet());
  }
  if (els.councilSpeechBar) {
    els.councilSpeechBar.addEventListener("click", () => {
      const { live } = getCouncilInfo(state.snap);
      if (!state.councilPinId && live.active && state.spotlightQueue.length > 0) {
        state.lastAutoSpotlightAt = 0;
        clearTimeout(state.spotlightCooldownTimer);
        if (state.snap) syncStageAndCouncil(state.snap);
        return;
      }
      openCouncilSheet();
    });
  }
  if (els.btnCouncilSheetClose) {
    els.btnCouncilSheetClose.addEventListener("click", () => {
      if (els.councilSheet && els.councilSheet.open) els.councilSheet.close();
    });
  }

  // Event bindings
  els.btnRefresh.addEventListener("click", (ev) => {
    if (ev && ev.shiftKey) {
      window.location.reload();
      return;
    }
    state.etag = "";
    state.puppetFailedUrl = "";
    state.live2dFailedUrl = "";
    state.live2dLostPinKey = "";
    state.activeVisualSig = "";
    showToast("상태 새로고침 중 (Shift+클릭: 화면 전체 리로드)");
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

  if (els.authForm) {
    els.authForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const token = (els.authTokenInput && els.authTokenInput.value || "").trim();
      if (!token) return;
      if (els.authSubmitBtn) els.authSubmitBtn.disabled = true;
      try {
        const res = await sidecarFetch("/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          const msg =
            res.status === 429
              ? `요청이 너무 많습니다. ${data.retry_after || 60}초 후 다시 시도하십시오.`
              : "토큰이 일치하지 않습니다.";
          showAuthGate(msg);
          return;
        }
        hideAuthGate();
        state.etag = "";
        showToast("원격 스테이지 잠금 해제 완료");
        poll({ force: true, forceQuota: true });
      } catch {
        showAuthGate("서버에 연결할 수 없습니다.");
      } finally {
        if (els.authSubmitBtn) els.authSubmitBtn.disabled = false;
      }
    });
  }

  if (els.btnLogout) {
    els.btnLogout.addEventListener("click", async () => {
      try {
        await sidecarFetch("/api/auth/logout", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
      } catch {}
      showAuthGate("원격 세션이 잠겼습니다.");
    });
  }

  if (els.btnNewChat) {
    els.btnNewChat.addEventListener("click", () => {
      openNewChatDialog();
    });
  }

  const closeNewChat = () => {
    if (els.newChatDialog && els.newChatDialog.open) {
      els.newChatDialog.close();
    }
  };
  if (els.btnNcClose) els.btnNcClose.addEventListener("click", closeNewChat);
  if (els.btnNcCancel) els.btnNcCancel.addEventListener("click", closeNewChat);

  if (els.ncProject) {
    els.ncProject.addEventListener("change", () => {
      updateProjectHint();
      if (els.ncAliasRow && !els.ncAliasRow.classList.contains("hidden")) {
        const cur = state.projectItemsById.get(els.ncProject.value);
        if (els.ncAliasInput) els.ncAliasInput.value = (cur && cur.alias) || "";
      }
    });
  }

  if (els.btnNcAlias) {
    els.btnNcAlias.addEventListener("click", () => {
      if (!els.ncProject || !els.ncProject.value || !els.ncAliasRow) return;
      const isHidden = els.ncAliasRow.classList.toggle("hidden");
      if (!isHidden && els.ncAliasInput) {
        const cur = state.projectItemsById.get(els.ncProject.value);
        els.ncAliasInput.value = (cur && cur.alias) || "";
        els.ncAliasInput.focus();
      }
    });
  }

  if (els.btnNcAliasSave) {
    els.btnNcAliasSave.addEventListener("click", async () => {
      const pid = els.ncProject ? els.ncProject.value : "";
      if (!pid) return;
      const alias = els.ncAliasInput ? els.ncAliasInput.value.trim() : "";
      els.btnNcAliasSave.disabled = true;
      try {
        const res = await sidecarFetch("/api/projects/alias", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ project_id: pid, alias }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          throw new Error(data.error || `HTTP ${res.status}`);
        }
        const cur = state.projectItemsById.get(pid) || { id: pid, sample_title: "", conversation_count: 0 };
        cur.alias = alias;
        const shortId = pid.slice(0, 8);
        if (alias) {
          cur.label = `${alias} · ${shortId}`;
        } else if (cur.sample_title) {
          const trimSample = cur.sample_title.length <= 28 ? cur.sample_title : `${cur.sample_title.slice(0, 27)}…`;
          const extra = cur.conversation_count > 1 ? ` 외 ${cur.conversation_count - 1}건` : "";
          cur.label = `최근: ${trimSample}${extra} · ${shortId}`;
        } else {
          cur.label = `프로젝트 ${shortId}`;
        }
        state.projectItemsById.set(pid, cur);
        const rt = (state.snap && state.snap.runtime) || {};
        populateProjectSelect(Array.from(state.projectItemsById.values()), rt.default_project_id || "", pid);
        if (els.ncAliasRow) els.ncAliasRow.classList.add("hidden");
        showToast(alias ? `프로젝트 이름 저장: ${alias}` : "프로젝트 이름 해제");
      } catch (err) {
        showToast(`이름 저장 실패: ${err.message}`);
      } finally {
        els.btnNcAliasSave.disabled = false;
      }
    });
  }

  if (els.newChatForm) {
    els.newChatForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (state.creatingChat) return;
      state.creatingChat = true;
      if (els.btnNcSubmit) {
        els.btnNcSubmit.disabled = true;
        els.btnNcSubmit.textContent = "생성 중...";
      }
      if (els.ncError) {
        els.ncError.textContent = "";
        els.ncError.classList.add("hidden");
      }
      try {
        const payload = {
          persona_id: els.ncPersona ? els.ncPersona.value : "",
          model: els.ncModel ? els.ncModel.value : "pro",
          project_id: els.ncProject ? els.ncProject.value : "",
          title: els.ncTitle ? els.ncTitle.value.trim() : "",
          prompt: els.ncPrompt ? els.ncPrompt.value.trim() : "",
        };
        const res = await sidecarFetch("/api/conversations/create", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          throw new Error(data.error || `HTTP ${res.status}`);
        }
        const conv = data.conversation || {};
        if (els.ncTitle) els.ncTitle.value = "";
        if (els.ncPrompt) els.ncPrompt.value = "";
        if (els.ncResult) {
          els.ncResult.classList.remove("hidden");
          if (els.ncCreatedId) els.ncCreatedId.textContent = conv.id ? conv.id.slice(0, 12) : "OK";
          if (els.ncCreatedMsg) {
            const swText = data.switched_persona ? `페르소나 ${data.switched_persona}로 전환 후 ` : "";
            els.ncCreatedMsg.textContent = `${swText}새 채팅이 생성되었습니다. 웹 리모트 목록을 새로고침하면 바로 이어서 대화할 수 있습니다.`;
          }
        }
        showToast(`새 ${getHostDisplayName(state.snap && state.snap.runtime)} 채팅 생성 완료`);
        state.etag = "";
        poll({ force: true });
      } catch (err) {
        if (els.ncError) {
          els.ncError.textContent = `생성 실패: ${err.message}`;
          els.ncError.classList.remove("hidden");
        }
      } finally {
        state.creatingChat = false;
        if (els.btnNcSubmit) {
          els.btnNcSubmit.disabled = false;
          els.btnNcSubmit.textContent = "새 채팅 만들기";
        }
      }
    });
  }

  // ── Local HTTP Hub Pairing & OOC Quarantine Dialog ──────────────────
  let cachedHubToken = "";

  async function copyTextToClipboard(text, label) {
    const val = String(text || "");
    if (!val) {
      showToast(`${label} 값이 비어 있습니다.`);
      return;
    }
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(val);
        showToast(`${label} 복사 완료`);
        return;
      }
    } catch {}
    try {
      const ta = document.createElement("textarea");
      ta.value = val;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.append(ta);
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      showToast(ok ? `${label} 복사 완료` : `${label} 복사 실패`);
    } catch {
      showToast(`${label} 복사 실패`);
    }
  }

  function renderHubQuarantineList(items) {
    if (!els.hubQuarantineList) return;
    els.hubQuarantineList.textContent = "";
    const list = Array.isArray(items) ? items : [];
    if (els.hubQuarantineCount) {
      els.hubQuarantineCount.textContent = `${list.length}건`;
    }
    if (!list.length) {
      const empty = document.createElement("p");
      empty.className = "field-hint";
      empty.textContent = "대기 중인 격리 항목이 없습니다.";
      els.hubQuarantineList.append(empty);
      return;
    }

    const personas = (state.snap && Array.isArray(state.snap.personas) ? state.snap.personas : []) || [];
    for (const item of list) {
      const card = document.createElement("div");
      card.className = "hub-quarantine-card";

      const meta = document.createElement("div");
      meta.className = "hub-q-meta";
      const left = document.createElement("span");
      left.textContent = `#${item.id} · ${item.source_app || "risuai"} · turn ${item.turn_index ?? 0}`;
      const reason = document.createElement("span");
      reason.className = "hub-q-reason";
      reason.textContent = item.reason || "ambiguous_parse";
      meta.append(left, reason);

      const ta = document.createElement("textarea");
      ta.className = "volt-input volt-textarea";
      ta.rows = 3;
      ta.value = item.raw_text || "";
      ta.setAttribute("aria-label", `격리 항목 ${item.id} 편집`);

      const actions = document.createElement("div");
      actions.className = "hub-q-actions";

      const sel = document.createElement("select");
      sel.className = "volt-input volt-select";
      sel.setAttribute("aria-label", `격리 항목 ${item.id} 대상 동료 선택`);
      for (const p of personas) {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = `${p.display_name || p.id} (${p.id})`;
        sel.append(opt);
      }
      if (item.ooc_companion_id) {
        sel.value = item.ooc_companion_id;
      }

      const btns = document.createElement("div");
      btns.className = "hub-q-btns";
      const btnApprove = document.createElement("button");
      btnApprove.type = "button";
      btnApprove.className = "btn primary";
      btnApprove.textContent = "기억으로 승인";
      const btnDiscard = document.createElement("button");
      btnDiscard.type = "button";
      btnDiscard.className = "btn danger";
      btnDiscard.textContent = "폐기";

      const runResolve = async (action) => {
        btnApprove.disabled = true;
        btnDiscard.disabled = true;
        try {
          const res = await sidecarFetch("/api/hub/quarantine/resolve", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              id: item.id,
              action,
              edited_text: action === "approve" ? ta.value : undefined,
              companion_id: action === "approve" ? sel.value : undefined,
            }),
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok || !data.ok) {
            throw new Error(data.error || `HTTP ${res.status}`);
          }
          showToast(action === "approve" ? `격리 항목 #${item.id} 기억 승인 완료` : `격리 항목 #${item.id} 폐기 완료`);
          await refreshHubStatus();
          state.etag = "";
          poll({ force: true });
        } catch (err) {
          showToast(`격리 처리 실패: ${err.message}`);
          btnApprove.disabled = false;
          btnDiscard.disabled = false;
        }
      };

      btnApprove.addEventListener("click", () => runResolve("approve"));
      btnDiscard.addEventListener("click", () => runResolve("discard"));
      btns.append(btnApprove, btnDiscard);
      actions.append(sel, btns);
      card.append(meta, ta, actions);
      els.hubQuarantineList.append(card);
    }
  }

  async function refreshHubStatus() {
    try {
      const res = await sidecarFetch("/api/hub/status", { method: "GET" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      if (els.hubUrlInput) els.hubUrlInput.value = data.base_url || "http://127.0.0.1:8765";
      if (els.hubStatusPill) {
        els.hubStatusPill.textContent = data.remote ? "REMOTE · MASKED" : `V1 · ${data.quarantine_pending || 0} PENDING`;
      }
      if (els.hubAdguardHint && data.adguard_hint) {
        els.hubAdguardHint.textContent = data.adguard_hint;
      }
      cachedHubToken = typeof data.token === "string" ? data.token : "";
      if (els.hubTokenInput) {
        if (cachedHubToken) {
          els.hubTokenInput.value = cachedHubToken;
          els.hubTokenInput.type = "password";
        } else {
          els.hubTokenInput.value = data.token_masked || "(원격 모드에서는 마스킹됨)";
          els.hubTokenInput.type = "text";
        }
      }
      if (els.btnHubToggleToken) {
        els.btnHubToggleToken.disabled = !cachedHubToken;
        els.btnHubToggleToken.setAttribute("aria-pressed", "false");
        els.btnHubToggleToken.textContent = "표시";
      }
      if (els.btnHubCopyToken) els.btnHubCopyToken.disabled = !cachedHubToken;
      if (els.btnHubRotateToken) els.btnHubRotateToken.disabled = Boolean(data.remote);
      renderHubQuarantineList(data.quarantine_items);
    } catch (err) {
      if (els.hubStatusPill) els.hubStatusPill.textContent = "ERROR";
      showToast(`허브 상태 조회 실패: ${err.message}`);
    }
  }

  async function openHubDialog() {
    if (!els.hubDialog) return;
    if (typeof els.hubDialog.showModal === "function") {
      if (!els.hubDialog.open) els.hubDialog.showModal();
    } else {
      els.hubDialog.setAttribute("open", "");
    }
    await refreshHubStatus();
  }

  if (els.btnHubDialog) {
    els.btnHubDialog.addEventListener("click", () => openHubDialog());
  }
  if (els.btnHubClose) {
    els.btnHubClose.addEventListener("click", () => {
      if (els.hubDialog && els.hubDialog.open) els.hubDialog.close();
    });
  }
  if (els.hubDialog) {
    els.hubDialog.addEventListener("close", () => {
      els.hubDialog.returnValue = "";
    });
  }
  if (els.btnHubCopyUrl) {
    els.btnHubCopyUrl.addEventListener("click", () => {
      copyTextToClipboard(els.hubUrlInput ? els.hubUrlInput.value : "", "허브 주소");
    });
  }
  if (els.btnHubCopyToken) {
    els.btnHubCopyToken.addEventListener("click", () => {
      copyTextToClipboard(cachedHubToken, "Bearer 토큰");
    });
  }
  if (els.btnHubToggleToken) {
    els.btnHubToggleToken.addEventListener("click", () => {
      if (!els.hubTokenInput || !cachedHubToken) return;
      const showing = els.hubTokenInput.type === "text";
      els.hubTokenInput.type = showing ? "password" : "text";
      els.btnHubToggleToken.setAttribute("aria-pressed", String(!showing));
      els.btnHubToggleToken.textContent = showing ? "표시" : "숨김";
    });
  }
  if (els.btnHubRotateToken) {
    els.btnHubRotateToken.addEventListener("click", async () => {
      els.btnHubRotateToken.disabled = true;
      try {
        const res = await sidecarFetch("/api/hub/token/rotate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          throw new Error(data.error || `HTTP ${res.status}`);
        }
        showToast("새 Bearer 토큰을 발급했습니다. 연동된 플러그인에도 새 토큰을 붙여넣으십시오.");
        await refreshHubStatus();
      } catch (err) {
        showToast(`토큰 재발급 실패: ${err.message}`);
      } finally {
        els.btnHubRotateToken.disabled = false;
      }
    });
  }

  // Fallback light-dismiss for browsers lacking native `<dialog closedby="any">` (modern-web-guidance)
  if (typeof HTMLDialogElement !== "undefined" && !("closedBy" in HTMLDialogElement.prototype)) {
    const isOutsideDialog = (evt, dlg) => {
      const r = dlg.getBoundingClientRect();
      return evt.clientX < r.left || evt.clientX > r.right || evt.clientY < r.top || evt.clientY > r.bottom;
    };
    for (const dlg of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dlg.addEventListener("pointerdown", (evt) => {
        pressedOutside = isOutsideDialog(evt, dlg);
      });
      dlg.addEventListener("pointerup", (evt) => {
        if (pressedOutside && isOutsideDialog(evt, dlg) && dlg.open) {
          dlg.close();
        }
      });
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !state.authRequired) {
      state.dozeResuming = true;
      state.etag = "";
      renderConnectionState();
      poll({ force: true });
      if (state.isSseLeader && state.sseStatus === "degraded") {
        state.sseErrorCount = 0;
        openSseAsLeader();
      }
    } else if (document.hidden && state.sseSource) {
      closeSseStream();
    }
  });

  // Respect system/host dark preference change events per modern-web-guidance
  const mqDark = window.matchMedia?.("(prefers-color-scheme: dark)");
  if (mqDark && typeof mqDark.addEventListener === "function") {
    mqDark.addEventListener("change", () => {
      document.documentElement.style.colorScheme = "dark";
    });
  }

  initBroadcastCoordinator();
  renderConnectionState();
  poll({ force: true, forceQuota: true }).then(() => {
    if (!state.authRequired && state.isSseLeader && !document.hidden) {
      openSseAsLeader();
    }
  });
})();
