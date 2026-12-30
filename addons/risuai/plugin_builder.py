"""Official Method of Loci RisuAI Plugin API v3 (`.js`, v2.6.1) builder.

Unified Plugin + Module architecture (zero per-persona `.charx` cards):
- Strictly read-only inside RisuAI (zero `dbWrite` calls); uses `X-Loci-Hub-Token` header to avoid
  RisuAI's `Authorization` console warning while passing Firefox CORS preflight cleanly (~12-41ms).
- Master ON/OFF toggle (`loci_enabled`, strict opt-in fail-closed): when OFF, completely blocks
  prompt/memory injection, lorebook framing, turn staging, commits, backfill, and mood sync (zero Hub calls).
- Supports live Persona Studio active persona tracking (`studio_sync`, toggle index 0) as well as
  explicit companion pinning (`pinned`, toggle indices 1..N) via `POST /api/v1/palace/context`.
- Automatically commits the latest completed turn immediately via `output` chat listener (primary)
  and non-invasive `afterRequest` post-commit observer (fork fallback), while keeping Delayed N-1 +
  3-turn offline reconnect backfill and the manual instant-commit button as safety reserves.
- Extracts recall queries primarily from raw `chat.message` user text so third-party preset
  Post-History / CoT user wrappers never hijack memory search.
- Binds the hub-resolved persona ID into Turn N `turn/stage` so mid-session persona switches never
  contaminate the previous turn's N-1 `turn/commit` scope.
- Guards `getCurrentCharacterIndex() >= 0` before calling `getCurrentChatIndex()` / `getCharacter()`
  to prevent `e.characters[-1].chatPage` errors on home/settings screens.
- Enforces strict 1.5s fail-open budget so an offline Hub never blocks chat submission.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Sequence

from loci.addons import _atomic_write_text
from loci.registry import PersonaStore, slugify_persona_id

from .module_builder import (
    MODULE_NAMESPACE,
    TOGGLE_COMPANION,
    TOGGLE_ENABLED,
    TOGGLE_OOC_MODE,
    collect_companions_from_store,
)
from .version import RISUAI_BUNDLE_VERSION

PLUGIN_NAME = "method_of_loci_hub"
PLUGIN_DISPLAY_NAME = "Method of Loci 기억 궁전 연동"
PLUGIN_VERSION = RISUAI_BUNDLE_VERSION
DEFAULT_HUB_URL = "http://127.0.0.1:8765"
DEFAULT_FAIL_OPEN_TIMEOUT_MS = 1500


def build_loci_plugin_js(
    *,
    hub_url: str = DEFAULT_HUB_URL,
    companion_order: Sequence[str] = ("angela",),
    default_companion: str = "angela",
    timeout_ms: int = DEFAULT_FAIL_OPEN_TIMEOUT_MS,
) -> str:
    """Generates the standalone RisuAI Plugin API v3 `.js` script (v2.6.1)."""
    clean_url = str(hub_url or DEFAULT_HUB_URL).strip().rstrip("/") or DEFAULT_HUB_URL
    clean_order = [slugify_persona_id(c) for c in companion_order if slugify_persona_id(c)]
    if not clean_order:
        clean_order = [slugify_persona_id(default_companion) or "angela"]
    clean_default = slugify_persona_id(default_companion) or clean_order[0]
    clean_timeout = max(300, min(5000, int(timeout_ms)))

    order_json = json.dumps(clean_order, ensure_ascii=False)
    url_json = json.dumps(clean_url, ensure_ascii=False)
    default_comp_json = json.dumps(clean_default, ensure_ascii=False)
    ns_json = json.dumps(MODULE_NAMESPACE, ensure_ascii=False)

    return f"""//@name {PLUGIN_NAME}
//@display-name {PLUGIN_DISPLAY_NAME}
//@api 3.0
//@version {PLUGIN_VERSION}
//@arg hub_url string {{{{name::Local Hub URL}}}}{{{{placeholder::{clean_url}}}}}
//@arg hub_token string {{{{name::Local Hub Token}}}}{{{{placeholder::loci_hub_...}}}}
//@arg default_companion string {{{{name::Fallback Companion ID}}}}{{{{placeholder::{clean_default}}}}}
//@arg layout_mode string {{{{name::Context Layout (split | legacy_tail)}}}}{{{{placeholder::split}}}}
//@arg max_prompt_tokens string {{{{name::Max Prompt Tokens (0 = Hub default 6000)}}}}{{{{placeholder::6000}}}}
//@arg max_wakeup_tokens string {{{{name::Max Wakeup Tokens (0 = Hub default 1200)}}}}{{{{placeholder::1200}}}}
//@arg reminder_lines string {{{{name::Dynamic Reminder Lines (2-4)}}}}{{{{placeholder::2}}}}
//@arg debug_wire_diag string {{{{name::Wire Cache Console Log (1 = ON)}}}}{{{{placeholder::0}}}}

(() => {{
  const PLUGIN_NAME = {json.dumps(PLUGIN_NAME, ensure_ascii=False)};
  const PLUGIN_VERSION = {json.dumps(PLUGIN_VERSION, ensure_ascii=False)};
  const DEFAULT_HUB_URL = {url_json};
  const DEFAULT_COMPANION = {default_comp_json};
  const MODULE_NAMESPACE = {ns_json};
  const COMPANION_ORDER = {order_json};
  const FAIL_OPEN_TIMEOUT_MS = {clean_timeout};
  const MEMORY_OPEN_TAG = "<loci:memory>";
  const MEMORY_CLOSE_TAG = "</loci:memory>";
  const MEMORY_STATIC_OPEN_TAG = "<loci:memory:static>";
  const MEMORY_STATIC_CLOSE_TAG = "</loci:memory:static>";
  const MEMORY_DYNAMIC_OPEN_TAG = "<loci:memory:dynamic>";
  const MEMORY_DYNAMIC_CLOSE_TAG = "</loci:memory:dynamic>";
  const MEMORY_STATIC_BLOCK_RE = /<loci:memory:static>[\\s\\S]*?<\\/loci:memory:static>\\s*/g;
  const MEMORY_DYNAMIC_BLOCK_RE = /<loci:memory:dynamic>[\\s\\S]*?<\\/loci:memory:dynamic>\\s*/g;
  const DEFAULT_LAYOUT_MODE = "split";
  const DEFAULT_MAX_PROMPT_TOKENS = 6000;
  const DEFAULT_MAX_WAKEUP_TOKENS = 1200;
  const DEFAULT_MAX_RECALL_SNIPPET_TOKENS = 140;
  const DEFAULT_MAX_RECALL_TOKENS = 700;
  const DEFAULT_RECALL_LIMIT = 4;
  const DEFAULT_REMINDER_LINES = 2;
  const WIRE_DIAG_STAGE = "after_loci_inject";
  const WIRE_DIAG_NOTICE = "관측 지점 기준(after_loci_inject) — 이후 훅·request 트리거·HTTP body interceptor 변경은 보이지 않음";
  const MODE_SWITCH_TTL_MS = 300000;
  const LEGACY_BEFORE_CHAR_MARKERS = [
    "[Method of Loci — RP Direct Guest Participation Protocol]",
    "[Method of Loci — Pure OOC Direct Conversation Protocol]",
  ];
  const MOOD_TAG_RE = /<loci[_-]mood>\\s*([a-zA-Z0-9_-]{{1,48}})\\s*<\\/loci[_-]mood>/i;
  const EXPLICIT_OOC_TAG_RE = /<loci[_-]ooc\\b[^>]*>[\\s\\S]*?<\\/loci[_-]ooc>/i;
  const PERSONA_CACHE_KEY_PREFIX = "loci_persona_cache_v3:";
  const OFFLINE_LOOKBACK_MAX_TURNS = 3;
  const DEFAULT_AUTO_COMMIT_DELAYS_MS = [350, 900, 1800];
  // RisuAI `beforeRequest` / `afterRequest` pass ModelModeExtended (`"model"` for main chat, `"submodel"`/`"memory"`/`"translate"` etc. for aux).
  const ALLOWED_MAIN_REQ_TYPES = new Set(["model", "normal", "chat", "continue"]);

  function slugifyId(raw) {{
    return String(raw || "")
      .trim()
      .toLowerCase()
      .replace(/^persona:/, "")
      .replace(/[^a-z0-9가-힣_-]+/g, "_")
      .replace(/^_+|_+$/g, "");
  }}

  function normalizeRawText(raw) {{
    return String(raw || "")
      .normalize("NFC")
      .replace(/\\r\\n/g, "\\n")
      .replace(/\\r/g, "\\n")
      .trim();
  }}

  function fnv1aHex(str) {{
    const s = normalizeRawText(str);
    let h1 = 0x811c9dc5;
    let h2 = 0x9e3779b9;
    for (let i = 0; i < s.length; i++) {{
      const c = s.charCodeAt(i);
      h1 ^= c;
      h1 = Math.imul(h1, 0x01000193);
      h2 ^= c + i;
      h2 = Math.imul(h2, 0x85ebca6b);
    }}
    return ((h1 >>> 0).toString(16).padStart(8, "0") + (h2 >>> 0).toString(16).padStart(8, "0"));
  }}

  function fnvAccCreate() {{
    return {{ h1: 0x811c9dc5, h2: 0x9e3779b9, idx: 0 }};
  }}

  function fnvAccUpdate(acc, rawStr) {{
    const s = String(rawStr === undefined || rawStr === null ? "" : rawStr);
    let h1 = acc.h1;
    let h2 = acc.h2;
    let idx = acc.idx;
    for (let i = 0; i < s.length; i++) {{
      const c = s.charCodeAt(i);
      h1 ^= c;
      h1 = Math.imul(h1, 0x01000193);
      h2 ^= c + idx;
      h2 = Math.imul(h2, 0x85ebca6b);
      idx += 1;
    }}
    acc.h1 = h1;
    acc.h2 = h2;
    acc.idx = idx;
  }}

  function fnvAccDigest12(acc) {{
    return ((acc.h1 >>> 0).toString(16).padStart(8, "0") + (acc.h2 >>> 0).toString(16).padStart(8, "0")).slice(0, 12);
  }}

  function hashMessageIntoAcc(acc, msg) {{
    if (!msg || typeof msg !== "object") {{
      fnvAccUpdate(acc, "<null>");
      return;
    }}
    fnvAccUpdate(acc, msg.role || "");
    fnvAccUpdate(acc, "\\u001f");
    if (msg.cache_control) {{
      fnvAccUpdate(acc, `cc:${{typeof msg.cache_control === "object" ? String(msg.cache_control.type || "1") : "1"}}`);
      fnvAccUpdate(acc, "\\u001f");
    }}
    if (typeof msg.content === "string") {{
      fnvAccUpdate(acc, msg.content);
    }} else if (Array.isArray(msg.content)) {{
      for (const part of msg.content) {{
        fnvAccUpdate(acc, "\\u001e");
        if (typeof part === "string") {{
          fnvAccUpdate(acc, part);
        }} else if (part && typeof part === "object") {{
          fnvAccUpdate(acc, part.type || "");
          fnvAccUpdate(acc, ":");
          if (part.cache_control) {{
            fnvAccUpdate(acc, `cc=${{typeof part.cache_control === "object" ? String(part.cache_control.type || "1") : "1"}};`);
          }}
          if (typeof part.text === "string") {{
            fnvAccUpdate(acc, part.text);
          }}
        }}
      }}
    }} else {{
      fnvAccUpdate(acc, String(msg.content || ""));
    }}
    fnvAccUpdate(acc, "\\u001d");
  }}

  function messageContainsLegacyBeforeCharMarker(msg) {{
    if (!msg || typeof msg !== "object") return false;
    if (typeof msg.content === "string") {{
      for (const mk of LEGACY_BEFORE_CHAR_MARKERS) {{
        if (msg.content.includes(mk)) return true;
      }}
      return false;
    }}
    if (Array.isArray(msg.content)) {{
      for (const part of msg.content) {{
        if (part && typeof part === "object" && typeof part.text === "string") {{
          for (const mk of LEGACY_BEFORE_CHAR_MARKERS) {{
            if (part.text.includes(mk)) return true;
          }}
        }}
      }}
    }}
    return false;
  }}

  function isLociStaticBlockMessage(msg) {{
    if (!msg || msg.role !== "system" || typeof msg.content !== "string") return false;
    const t = msg.content.trim();
    return t.startsWith(MEMORY_STATIC_OPEN_TAG) && t.endsWith(MEMORY_STATIC_CLOSE_TAG);
  }}

  function computeWirePrefixSnapshot(messages, originMode) {{
    const t0 = typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now();
    if (!Array.isArray(messages) || messages.length === 0) {{
      return {{
        stage: WIRE_DIAG_STAGE,
        originMode: String(originMode || ""),
        lociStaticIdx: -1,
        staticBound: -1,
        segHashes: [],
        beforeLociHash: "",
        lociStaticWireHash: "",
        wirePrefixHash: "",
        legacyBeforeChar: false,
        elapsedMs: 0,
      }};
    }}
    let lociStaticIdx = -1;
    let leadingSysEnd = -1;
    let inLeadingSys = true;
    for (let i = 0; i < messages.length; i++) {{
      const m = messages[i];
      if (inLeadingSys) {{
        if (m && m.role === "system") leadingSysEnd = i;
        else inLeadingSys = false;
      }}
      if (lociStaticIdx < 0 && isLociStaticBlockMessage(m)) {{
        lociStaticIdx = i;
      }}
    }}
    const staticBound = lociStaticIdx >= 0 ? lociStaticIdx : leadingSysEnd;
    if (staticBound < 0) {{
      const tEnd = typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now();
      return {{
        stage: WIRE_DIAG_STAGE,
        originMode: String(originMode || ""),
        lociStaticIdx,
        staticBound: -1,
        segHashes: [],
        beforeLociHash: "",
        lociStaticWireHash: "",
        wirePrefixHash: "",
        legacyBeforeChar: false,
        elapsedMs: Math.round((tEnd - t0) * 100) / 100,
      }};
    }}
    const rolling = fnvAccCreate();
    const segHashes = [];
    let legacyBeforeChar = false;
    const preEnd = lociStaticIdx >= 0 ? lociStaticIdx - 1 : leadingSysEnd;
    for (let i = 0; i <= staticBound; i++) {{
      const m = messages[i];
      hashMessageIntoAcc(rolling, m);
      segHashes.push(fnvAccDigest12(rolling));
      if (!legacyBeforeChar && i <= preEnd && messageContainsLegacyBeforeCharMarker(m)) {{
        legacyBeforeChar = true;
      }}
    }}
    let lociStaticWireHash = "";
    if (lociStaticIdx >= 0) {{
      const iso = fnvAccCreate();
      hashMessageIntoAcc(iso, messages[lociStaticIdx]);
      lociStaticWireHash = fnvAccDigest12(iso);
    }}
    const t1 = typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now();
    return {{
      stage: WIRE_DIAG_STAGE,
      originMode: String(originMode || ""),
      lociStaticIdx,
      staticBound,
      segHashes,
      beforeLociHash: lociStaticIdx > 0 ? segHashes[lociStaticIdx - 1] : "",
      lociStaticWireHash,
      wirePrefixHash: segHashes[staticBound] || "",
      legacyBeforeChar,
      elapsedMs: Math.round((t1 - t0) * 100) / 100,
    }};
  }}

  function compareWireSnapshots(prev, curr) {{
    if (
      !prev ||
      !curr ||
      curr.lociStaticIdx < 0 ||
      prev.lociStaticIdx < 0 ||
      curr.segHashes.length === 0 ||
      prev.segHashes.length === 0
    ) {{
      return {{ status: "unknown", firstDiffIndex: -1 }};
    }}
    const maxLen = Math.max(prev.segHashes.length, curr.segHashes.length);
    let firstDiffIndex = -1;
    for (let i = 0; i < maxLen; i++) {{
      if (prev.segHashes[i] !== curr.segHashes[i]) {{
        firstDiffIndex = i;
        break;
      }}
    }}
    if (firstDiffIndex === -1) {{
      return {{ status: "stable", firstDiffIndex: -1 }};
    }}
    if (firstDiffIndex < curr.lociStaticIdx || prev.beforeLociHash !== curr.beforeLociHash) {{
      return {{ status: "drift_before_loci", firstDiffIndex }};
    }}
    return {{ status: "drift_in_loci", firstDiffIndex }};
  }}

  function parseDefaultVar(defaultVariables, key) {{
    const lines = String(defaultVariables || "").split(/\\r?\\n/);
    const target = String(key || "").trim();
    for (const line of lines) {{
      const idx = line.indexOf("=");
      if (idx <= 0) continue;
      const k = line.slice(0, idx).trim();
      if (k === target) {{
        return line.slice(idx + 1).trim();
      }}
    }}
    return "";
  }}

  /**
   * Fail-closed legacy Loci companion card detector (kept for backward compatibility with
   * already-imported v1 cards; v2 operates seamlessly on any card via Module + Plugin alone).
   */
  function detectCardCompanionId(character) {{
    if (!character || typeof character !== "object") return "";
    const candidates = [
      character.extensions && character.extensions.loci && character.extensions.loci.companion_id,
      character.extentions && character.extentions.loci && character.extentions.loci.companion_id,
      character.data &&
        character.data.extensions &&
        character.data.extensions.loci &&
        character.data.extensions.loci.companion_id,
      parseDefaultVar(character.defaultVariables, "loci_card_companion_id"),
    ];
    for (const cand of candidates) {{
      const clean = slugifyId(cand);
      if (clean) return clean;
    }}
    const rawTags = Array.isArray(character.tags)
      ? character.tags
      : Array.isArray(character.additionalData && character.additionalData.tag)
        ? character.additionalData.tag
        : [];
    if (rawTags.length > 0) {{
      const normTags = rawTags.map((t) => String(t || "").trim().toLowerCase());
      if (normTags.includes("method-of-loci")) {{
        for (const tag of normTags) {{
          if (tag.startsWith("loci-companion:")) {{
            const clean = slugifyId(tag.slice("loci-companion:".length));
            if (clean) return clean;
          }}
        }}
      }}
    }}
    return "";
  }}

  function resolveOriginMode({{
    cardCompanionId,
    moduleEnabled,
    lociEnabled,
    oocModeIndex,
    personaMode,
    oocCompanionId,
  }}) {{
    const effPersonaMode = personaMode === "pinned" && oocCompanionId ? "pinned" : "studio_sync";
    const effPinnedId = effPersonaMode === "pinned" ? oocCompanionId : "";
    const idx = Number(oocModeIndex || 0);

    // Master ON/OFF switch (`loci_enabled`): only active when explicitly ON (0 = rp_guest, 1 = pure_ooc)
    if (moduleEnabled && lociEnabled) {{
      if (idx === 1) {{
        return {{
          originMode: "pure_ooc",
          personaMode: effPersonaMode,
          oocCompanionId: effPinnedId,
          cardCompanionId: "",
        }};
      }}
      return {{
        originMode: "rp_guest",
        personaMode: effPersonaMode,
        oocCompanionId: effPinnedId,
        cardCompanionId: "",
      }};
    }}

    if (cardCompanionId) {{
      return {{
        originMode: "companion_card",
        personaMode: "pinned",
        oocCompanionId: cardCompanionId,
        cardCompanionId,
      }};
    }}

    return {{
      originMode: "rp_only",
      personaMode: effPersonaMode,
      oocCompanionId: "",
      cardCompanionId: "",
    }};
  }}

  /**
   * Strictly non-invasive OpenAIChat[] injection:
   * - Never mutates or deletes any existing preset or OOC message content.
   * - Replaces only a prior `<loci:memory>` block (prevents duplicate injection on rerolls).
   * - `position === "tail"` appends at the very end so Pure OOC / RP Guest instructions take
   *   recency precedence over preset Post-History / third-person novel wrappers without editing them.
   * - Default (`"after_system"`) inserts immediately after the last leading/system message.
   */
  function injectLociMemoryNonInvasive(messages, memoryContent, opts) {{
    if (!Array.isArray(messages)) return messages;
    const cleanBody = String(memoryContent || "").trim();
    const cleaned = [];
    for (const msg of messages) {{
      if (
        msg &&
        msg.role === "system" &&
        typeof msg.content === "string" &&
        msg.content.startsWith(MEMORY_OPEN_TAG) &&
        msg.content.endsWith(MEMORY_CLOSE_TAG)
      ) {{
        continue;
      }}
      cleaned.push(msg);
    }}
    if (!cleanBody) return cleaned;

    const blockMsg = {{
      role: "system",
      content: `${{MEMORY_OPEN_TAG}}\\n${{cleanBody}}\\n${{MEMORY_CLOSE_TAG}}`,
    }};

    const pos = opts && opts.position ? String(opts.position) : "after_system";
    if (pos === "tail") {{
      cleaned.push(blockMsg);
      return cleaned;
    }}

    let lastSystemIdx = -1;
    for (let i = 0; i < cleaned.length; i++) {{
      if (cleaned[i] && cleaned[i].role === "system") {{
        lastSystemIdx = i;
      }}
    }}
    if (lastSystemIdx >= 0) {{
      cleaned.splice(lastSystemIdx + 1, 0, blockMsg);
      return cleaned;
    }}
    if (cleaned.length > 0) {{
      cleaned.splice(cleaned.length - 1, 0, blockMsg);
      return cleaned;
    }}
    cleaned.push(blockMsg);
    return cleaned;
  }}

  function isLoopbackUrl(rawUrl) {{
    try {{
      const u = new URL(String(rawUrl || "").trim());
      if (u.protocol !== "http:" && u.protocol !== "https:") return false;
      const host = String(u.hostname || "").toLowerCase();
      return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]";
    }} catch {{
      return false;
    }}
  }}

  function detectRuntimeCapabilities(apiObj) {{
    const pageProto =
      typeof location !== "undefined" && location && location.protocol
        ? String(location.protocol).toLowerCase()
        : "";
    const pageOrigin =
      typeof location !== "undefined" && location && location.origin
        ? String(location.origin)
        : "";
    return {{
      hasNativeFetch: Boolean(apiObj && typeof apiObj.nativeFetch === "function"),
      hasGlobalFetch: typeof globalThis.fetch === "function",
      hasAbortController: typeof AbortController === "function",
      hasRisuReplacer: Boolean(apiObj && typeof apiObj.addRisuReplacer === "function"),
      hasChatListener: Boolean(apiObj && typeof apiObj.addRisuChatListener === "function"),
      isHttpsOrigin: pageProto === "https:",
      pageOrigin,
    }};
  }}

  function classifyHubFailure(err, status, targetUrl, data, caps) {{
    const s = Number(status || 0);
    if (s === 401) return "http_401";
    if (s === 403) {{
      const errCode = data && typeof data === "object" ? String(data.error || "") : "";
      if (errCode === "origin_not_allowed" || errCode === "invalid_host") return "forbidden_origin";
      return "http_403";
    }}
    if (s >= 400) return `http_${{s}}`;
    const msg = String((err && err.message) || err || "").toLowerCase();
    const name = String((err && err.name) || "").toLowerCase();
    if (msg.includes("loci_hub_timeout") || name === "aborterror" || msg.includes("timeout")) {{
      return "timeout";
    }}
    if (caps && !caps.hasNativeFetch && !caps.hasGlobalFetch) {{
      return "no_native_fetch";
    }}
    if (msg.includes("private network") || msg.includes("pna")) return "cors_pna";
    if (msg.includes("local network") || msg.includes("lna") || msg.includes("permission denied")) {{
      return "lna_denied";
    }}
    if (msg.includes("mixed content")) return "mixed_content";
    if (
      caps &&
      caps.isHttpsOrigin &&
      String(targetUrl || "").toLowerCase().startsWith("http://") &&
      isLoopbackUrl(targetUrl) &&
      (msg.includes("failed to fetch") || msg.includes("networkerror"))
    ) {{
      return "mixed_content";
    }}
    if (
      msg.includes("cors") ||
      msg.includes("cross-origin")
    ) {{
      return "cors_pna";
    }}
    if (
      msg.includes("econnrefused") ||
      msg.includes("connection refused") ||
      msg.includes("adguard") ||
      msg.includes("socket hang up") ||
      msg.includes("err_connection_reset")
    ) {{
      return "os_filter_suspected";
    }}
    if (!caps || !caps.hasNativeFetch) {{
      return "no_native_fetch";
    }}
    return "network";
  }}

  function hasCacheControl(msg) {{
    if (!msg || typeof msg !== "object") return false;
    if (msg.cache_control) return true;
    if (Array.isArray(msg.content)) {{
      for (const part of msg.content) {{
        if (part && typeof part === "object" && part.cache_control) return true;
      }}
    }}
    return false;
  }}

  function detectExternalCacheControl(messages) {{
    if (!Array.isArray(messages)) return {{ detected: false, firstSystemIdx: -1, totalBreakpoints: 0 }};
    let firstSystemIdx = -1;
    let totalBreakpoints = 0;
    for (let i = 0; i < messages.length; i++) {{
      const msg = messages[i];
      if (!msg || typeof msg !== "object") continue;
      if (msg.cache_control) {{
        totalBreakpoints += 1;
        if (firstSystemIdx < 0 && msg.role === "system") firstSystemIdx = i;
      }}
      if (Array.isArray(msg.content)) {{
        for (const part of msg.content) {{
          if (part && typeof part === "object" && part.cache_control) {{
            totalBreakpoints += 1;
            if (firstSystemIdx < 0 && msg.role === "system") firstSystemIdx = i;
          }}
        }}
      }}
    }}
    return {{ detected: totalBreakpoints > 0, firstSystemIdx, totalBreakpoints }};
  }}

  function stripLociTagsFromString(str) {{
    return String(str || "")
      .replace(MEMORY_STATIC_BLOCK_RE, "")
      .replace(MEMORY_DYNAMIC_BLOCK_RE, "")
      .trim();
  }}

  function isStandaloneLociSystemMsg(msg) {{
    if (!msg || msg.role !== "system" || hasCacheControl(msg)) return false;
    if (typeof msg.content === "string") {{
      const t = msg.content.trim();
      return (
        (t.startsWith(MEMORY_OPEN_TAG) && t.endsWith(MEMORY_CLOSE_TAG)) ||
        (t.startsWith(MEMORY_STATIC_OPEN_TAG) && t.endsWith(MEMORY_STATIC_CLOSE_TAG)) ||
        (t.startsWith(MEMORY_DYNAMIC_OPEN_TAG) && t.endsWith(MEMORY_DYNAMIC_CLOSE_TAG))
      );
    }}
    return false;
  }}

  /**
   * Cache-preserving idempotent split injection:
   * - Never mutates original message objects or external `cache_control` metadata.
   * - Removes prior `<loci:memory>`, `<loci:memory:static>`, and `<loci:memory:dynamic>` blocks
   *   from both string and content-array messages (safe across `continue` / rerolls).
   * - Inserts `<loci:memory:static>` as a `system` message right before the first leading
   *   `system` message carrying `cache_control` (if any), else right after leading `system`.
   * - Inserts `<loci:memory:dynamic>` NEVER as `system` (prevents Anthropic/Gemini mid-system
   *   hoisting from shattering prefix caches); wraps a shallow copy of the last `user` message
   *   preserving all existing content array parts and `cache_control` markers.
   */
  function injectLociMemorySplit(messages, staticText, dynamicText) {{
    if (!Array.isArray(messages)) return {{ messages, cacheInfo: {{ detected: false, firstSystemIdx: -1, totalBreakpoints: 0 }}, insertedBeforeCacheControl: false }};
    const cleanStatic = String(staticText || "").trim();
    const cleanDynamic = String(dynamicText || "").trim();

    const cleaned = [];
    for (const msg of messages) {{
      if (isStandaloneLociSystemMsg(msg)) {{
        continue;
      }}
      if (msg && msg.role === "user") {{
        if (typeof msg.content === "string" && (msg.content.includes(MEMORY_DYNAMIC_OPEN_TAG) || msg.content.includes(MEMORY_STATIC_OPEN_TAG))) {{
          cleaned.push({{ ...msg, content: stripLociTagsFromString(msg.content) }});
          continue;
        }}
        if (Array.isArray(msg.content)) {{
          let changed = false;
          const nextParts = [];
          for (const part of msg.content) {{
            if (
              part &&
              typeof part === "object" &&
              part.type === "text" &&
              !part.cache_control &&
              typeof part.text === "string" &&
              (part.text.trim().startsWith(MEMORY_DYNAMIC_OPEN_TAG) && part.text.trim().endsWith(MEMORY_DYNAMIC_CLOSE_TAG))
            ) {{
              changed = true;
              continue;
            }}
            nextParts.push(part);
          }}
          if (changed) {{
            cleaned.push({{ ...msg, content: nextParts }});
            continue;
          }}
        }}
      }}
      cleaned.push(msg);
    }}

    const cacheInfo = detectExternalCacheControl(cleaned);
    let insertedBeforeCacheControl = false;

    // 1. Insert `<loci:memory:static>` in leading system prefix
    if (cleanStatic) {{
      const staticMsg = {{
        role: "system",
        content: `${{MEMORY_STATIC_OPEN_TAG}}\\n${{cleanStatic}}\\n${{MEMORY_STATIC_CLOSE_TAG}}`,
      }};
      let leadingSysEnd = -1;
      let firstCachedLeadSys = -1;
      for (let i = 0; i < cleaned.length; i++) {{
        const m = cleaned[i];
        if (!m || m.role !== "system") break;
        leadingSysEnd = i;
        if (firstCachedLeadSys < 0 && hasCacheControl(m)) {{
          firstCachedLeadSys = i;
        }}
      }}
      if (firstCachedLeadSys >= 0) {{
        cleaned.splice(firstCachedLeadSys, 0, staticMsg);
        insertedBeforeCacheControl = true;
      }} else if (leadingSysEnd >= 0) {{
        cleaned.splice(leadingSysEnd + 1, 0, staticMsg);
      }} else {{
        cleaned.unshift(staticMsg);
      }}
    }}

    // 2. Wrap last `user` message copy with `<loci:memory:dynamic>` (never `role: "system"`)
    if (cleanDynamic) {{
      const dynamicBlock = `${{MEMORY_DYNAMIC_OPEN_TAG}}\\n${{cleanDynamic}}\\n${{MEMORY_DYNAMIC_CLOSE_TAG}}`;
      let lastUserIdx = -1;
      for (let i = cleaned.length - 1; i >= 0; i--) {{
        if (cleaned[i] && cleaned[i].role === "user") {{
          lastUserIdx = i;
          break;
        }}
      }}
      if (lastUserIdx >= 0) {{
        const target = cleaned[lastUserIdx];
        if (Array.isArray(target.content)) {{
          cleaned[lastUserIdx] = {{
            ...target,
            content: [{{ type: "text", text: dynamicBlock }}, ...target.content],
          }};
        }} else {{
          const origText = typeof target.content === "string" ? target.content : String(target.content || "");
          cleaned[lastUserIdx] = {{
            ...target,
            content: origText ? `${{dynamicBlock}}\\n\\n${{origText}}` : dynamicBlock,
          }};
        }}
      }} else {{
        cleaned.push({{ role: "user", content: dynamicBlock }});
      }}
    }}

    return {{ messages: cleaned, cacheInfo, insertedBeforeCacheControl }};
  }}

  function buildOfflineFallback(originMode, personaId, cached) {{
    const pid = slugifyId(personaId) || "";
    const label = String((cached && cached.display_name) || pid || "companion").trim();
    const l0 = String((cached && cached.l0_summary) || "").trim();
    let staticText = "";
    if (cached && pid) {{
      staticText = l0
        ? `[LOCI OFFLINE CACHE | persona=${{pid}}]\\nL0[${{pid}}]: ${{l0}}`
        : `[LOCI OFFLINE CACHE | persona=${{pid}}]`;
    }}
    let dynamicText = "";
    const cidAttr = pid || "active";
    const idSuffix = pid ? ` (${{pid}})` : "";
    if (originMode === "pure_ooc") {{
      dynamicText =
        `[LOCI OFFLINE MODE FALLBACK | mode=pure_ooc | companion=${{cidAttr}}]\\n` +
        `- Local Hub temporarily unavailable; OVERRIDE the RP card for this turn and pause fictional RP or novel chapter formatting.\\n` +
        `- Reply directly 1-on-1 with the user as ${{label}}${{idSuffix}} and do NOT substitute another persona.`;
    }} else if (originMode === "rp_guest") {{
      dynamicText =
        `[LOCI OFFLINE MODE FALLBACK | mode=rp_guest | companion=${{cidAttr}}]\\n` +
        `- Local Hub temporarily unavailable; stay in the RP scene as guest companion ${{label}}${{idSuffix}} and keep fictional RP separate from real-world memories.\\n` +
        `- Append a brief single-paragraph <loci_ooc companion="${{cidAttr}}">...</loci_ooc> reflection at the end.`;
    }} else if (originMode === "hybrid_ooc") {{
      dynamicText =
        `[LOCI OFFLINE MODE FALLBACK | mode=hybrid_ooc | companion=${{cidAttr}}]\\n` +
        `- Local Hub temporarily unavailable; continue RP normally and append <loci_ooc companion="${{cidAttr}}">...</loci_ooc> as ${{label}}${{idSuffix}}.`;
    }}
    return {{ staticText, dynamicText }};
  }}

  function extractMoodTag(text) {{
    const m = MOOD_TAG_RE.exec(String(text || ""));
    return m ? slugifyId(m[1]) : "";
  }}

  /**
   * Extracts the user's real chat utterance for memory recall.
   * Primary source: raw `chat.message[]` last active `role === "user"` entry (immune to
   * third-party preset Post-History / CoT wrappers appended at the tail of `messages[]`).
   * Fallback: `messages[]` last `role === "user"` entry when `chat.message` has no user turn yet.
   */
  function extractLastUserQuery(chat, messages) {{
    const rawMsgs = chat && Array.isArray(chat.message) ? chat.message : [];
    for (let i = rawMsgs.length - 1; i >= 0; i--) {{
      const m = rawMsgs[i];
      if (!m || m.disabled || m.role !== "user") continue;
      const clean = normalizeRawText(m.data);
      if (clean) {{
        return clean.slice(0, 240);
      }}
    }}
    if (Array.isArray(messages)) {{
      for (let i = messages.length - 1; i >= 0; i--) {{
        const m = messages[i];
        if (m && m.role === "user" && typeof m.content === "string") {{
          const clean = normalizeRawText(m.content);
          if (clean) {{
            return clean.slice(0, 240);
          }}
        }}
      }}
    }}
    return "";
  }}

  function createLociRuntime(api, opts) {{
    const timeoutMs = (opts && opts.timeoutMs) || FAIL_OPEN_TIMEOUT_MS;
    const autoCommitDelaysMs =
      opts && Array.isArray(opts.autoCommitDelaysMs) && opts.autoCommitDelaysMs.length > 0
        ? opts.autoCommitDelaysMs.map((n) => Math.max(0, Number(n) || 0))
        : DEFAULT_AUTO_COMMIT_DELAYS_MS;
    const committedTurnSignatures = new Map();
    const lastResolvedPersonaByChat = new Map();
    const lastStagedMetaByChat = new Map();
    const lastSyncedMoodByChat = new Map();
    const lastWireSnapByChat = new Map();
    const lastModeMetaByChat = new Map();
    const inFlightByChat = new Map();
    const pendingAutoCommitTimers = new Map();
    const uiIds = [];
    let replacerFn = null;
    let afterRequestFn = null;
    let outputListenerFn = null;
    let disposed = false;
    const diag = {{
      version: PLUGIN_VERSION,
      replacerPermission: null,
      hookRegistered: false,
      afterRequestRegistered: false,
      outputRegistered: false,
      beforeRequestCalls: 0,
      afterRequestCalls: 0,
      outputEventCalls: 0,
      autoCommitCount: 0,
      lastReqType: "",
      lastSkippedReqType: "",
      lastOriginMode: "",
      lastPersonaMode: "",
      lastResolvedPersona: "",
      lastQuery: "",
      lastCommit: "none",
      lastAutoCommit: "none",
      lastBackfillCount: 0,
      lastStage: "none",
      lastContext: "none",
      lastError: "",
      lastFailureCode: "",
      lastTransport: "",
      lastStaticHash: "",
      lastTokenSummary: "",
      wireStage: WIRE_DIAG_STAGE,
      wireStatus: "unknown",
      wireFirstDiffIndex: -1,
      wireBeforeLociHash: "",
      wirePrefixHash: "",
      wireLociStaticHash: "",
      wireHashElapsedMs: 0,
      wireNotice: WIRE_DIAG_NOTICE,
      legacyBeforeCharDetected: false,
      modeSwitchCount: 0,
      modeSwitchWithin5mCount: 0,
      lastModeSwitchGapMs: -1,
      sameModeTurnGapMs: -1,
      cachePluginDetected: false,
      lastCacheWarning: "",
      updatedAt: "",
    }};

    function clearAutoCommitTimer(chatKey) {{
      const key = String(chatKey || "__global__");
      const timer = pendingAutoCommitTimers.get(key);
      if (timer) {{
        clearTimeout(timer);
        pendingAutoCommitTimers.delete(key);
      }}
    }}

    function clearAllAutoCommitTimers() {{
      for (const timer of pendingAutoCommitTimers.values()) {{
        clearTimeout(timer);
      }}
      pendingAutoCommitTimers.clear();
    }}

    function runSerializedForChat(chatKey, taskFn) {{
      const key = String(chatKey || "__global__");
      const prev = inFlightByChat.get(key) || Promise.resolve();
      const run = prev.catch(() => {{}}).then(() => taskFn());
      const tracked = run.finally(() => {{
        if (inFlightByChat.get(key) === tracked) {{
          inFlightByChat.delete(key);
        }}
      }});
      inFlightByChat.set(key, tracked);
      return run;
    }}

    function resolveChatId(ctx) {{
      const chat = ctx && ctx.chat;
      const character = ctx && ctx.character;
      if (chat && chat.id) return String(chat.id);
      if (character && character.chaId) return `cha_${{character.chaId}}_p${{ctx.chatIdx}}`;
      if (ctx && typeof ctx.charIdx === "number" && ctx.charIdx >= 0) {{
        return `char_${{ctx.charIdx}}_p${{ctx.chatIdx}}`;
      }}
      return "";
    }}

    async function readPersonaCache(expectedPersonaId) {{
      const expectedId = slugifyId(expectedPersonaId);
      if (!expectedId) return null;
      try {{
        if (api.safeLocalStorage && typeof api.safeLocalStorage.getItem === "function") {{
          const raw = await api.safeLocalStorage.getItem(`${{PERSONA_CACHE_KEY_PREFIX}}${{expectedId}}`);
          if (raw) {{
            const parsed = JSON.parse(String(raw));
            if (parsed && slugifyId(parsed.persona_id) === expectedId) {{
              return {{
                persona_id: expectedId,
                display_name: String(parsed.display_name || expectedId),
                l0_summary: String(parsed.l0_summary || ""),
              }};
            }}
          }}
        }}
      }} catch {{}}
      return null;
    }}

    async function writePersonaCache(personaId, displayName, l0Summary) {{
      const pid = slugifyId(personaId);
      if (!pid) return;
      try {{
        if (
          api.safeLocalStorage &&
          typeof api.safeLocalStorage.setItem === "function"
        ) {{
          await api.safeLocalStorage.setItem(
            `${{PERSONA_CACHE_KEY_PREFIX}}${{pid}}`,
            JSON.stringify({{
              persona_id: pid,
              display_name: String(displayName || pid),
              l0_summary: String(l0Summary || "").slice(0, 320),
            }})
          );
        }}
      }} catch {{}}
    }}

    async function getConfig() {{
      let rawUrl = DEFAULT_HUB_URL;
      let rawToken = "";
      let rawDefComp = DEFAULT_COMPANION;
      let rawLayout = DEFAULT_LAYOUT_MODE;
      let rawMaxPromptTok = DEFAULT_MAX_PROMPT_TOKENS;
      let rawMaxWakeTok = DEFAULT_MAX_WAKEUP_TOKENS;
      let rawRemLines = DEFAULT_REMINDER_LINES;
      let debugWireDiag = false;
      try {{
        const u = await api.getArgument("hub_url");
        if (u) rawUrl = String(u).trim();
      }} catch {{}}
      try {{
        const t = await api.getArgument("hub_token");
        if (t) rawToken = String(t).trim();
      }} catch {{}}
      try {{
        const d = await api.getArgument("default_companion");
        if (d) rawDefComp = String(d).trim();
      }} catch {{}}
      try {{
        const lm = await api.getArgument("layout_mode");
        if (lm) rawLayout = String(lm).trim().toLowerCase();
      }} catch {{}}
      try {{
        const mpt = await api.getArgument("max_prompt_tokens");
        if (mpt !== undefined && mpt !== null && String(mpt).trim() !== "") {{
          const parsed = Number(mpt);
          if (Number.isFinite(parsed) && parsed > 0) rawMaxPromptTok = Math.round(parsed);
        }}
      }} catch {{}}
      try {{
        const mwt = await api.getArgument("max_wakeup_tokens");
        if (mwt !== undefined && mwt !== null && String(mwt).trim() !== "") {{
          const parsed = Number(mwt);
          if (Number.isFinite(parsed) && parsed > 0) rawMaxWakeTok = Math.round(parsed);
        }}
      }} catch {{}}
      try {{
        const rl = await api.getArgument("reminder_lines");
        if (rl !== undefined && rl !== null && String(rl).trim() !== "") {{
          const parsed = Number(rl);
          if (Number.isFinite(parsed)) rawRemLines = Math.max(2, Math.min(4, Math.round(parsed)));
        }}
      }} catch {{}}
      try {{
        const dw = await api.getArgument("debug_wire_diag");
        const normDw = String(dw === undefined || dw === null ? "" : dw).trim().toLowerCase();
        debugWireDiag = normDw === "1" || normDw === "true";
      }} catch {{}}
      return {{
        hubUrl: (rawUrl || DEFAULT_HUB_URL).replace(/\\/+$/, ""),
        hubToken: rawToken,
        defaultCompanion: slugifyId(rawDefComp) || DEFAULT_COMPANION,
        layoutMode: rawLayout === "legacy_tail" ? "legacy_tail" : "split",
        maxPromptTokens: Math.max(200, Math.min(16000, rawMaxPromptTok)),
        maxWakeupTokens: Math.max(240, Math.min(6000, rawMaxWakeTok)),
        reminderLines: Math.max(2, Math.min(4, rawRemLines)),
        debugWireDiag,
      }};
    }}

    async function _execSingleFetch(fetchFn, url, fetchOpts, caps) {{
      let timer = null;
      const localOpts = {{ ...fetchOpts }};
      const ac = caps.hasAbortController ? new AbortController() : null;
      if (ac) {{
        localOpts.signal = ac.signal;
      }}
      try {{
        const reqPromise = fetchFn(url, localOpts);
        const timeoutPromise = new Promise((_, reject) => {{
          timer = setTimeout(() => {{
            if (ac) {{
              try {{
                ac.abort();
              }} catch {{}}
            }}
            reject(new Error("loci_hub_timeout"));
          }}, timeoutMs);
        }});
        const resp = await Promise.race([reqPromise, timeoutPromise]);
        if (timer) clearTimeout(timer);
        if (!resp || typeof resp !== "object") {{
          throw new Error("invalid_fetch_response");
        }}
        // Normalize fork response objects (`Web Response` vs plain `{{ok, status, data/body}}`)
        let status = Number(resp.status || 0);
        let data = null;
        if (typeof resp.text === "function") {{
          const text = await resp.text();
          try {{
            data = JSON.parse(text);
          }} catch {{
            data = {{ raw: String(text || "").slice(0, 300) }};
          }}
        }} else if ("data" in resp) {{
          data = resp.data;
        }} else if ("body" in resp) {{
          if (typeof resp.body === "string") {{
            try {{
              data = JSON.parse(resp.body);
            }} catch {{
              data = {{ raw: resp.body.slice(0, 300) }};
            }}
          }} else {{
            data = resp.body;
          }}
        }}
        const ok = typeof resp.ok === "boolean" ? resp.ok : status >= 200 && status < 300;
        if (!status && !ok) {{
          const errStr = String(resp.error || (data && data.error) || "bridge_rejected_no_status");
          return {{ ok: false, status: 0, error: errStr, data, threw: true }};
        }}
        return {{ ok, status, data, threw: false }};
      }} catch (err) {{
        if (timer) clearTimeout(timer);
        return {{
          ok: false,
          status: 0,
          error: String(err && err.message ? err.message : err),
          rawError: err,
          data: null,
          threw: true,
        }};
      }}
    }}

    async function hubFetchJson(method, path, bodyObj, overrideCfg) {{
      const cfg = overrideCfg || (await getConfig());
      const url = `${{cfg.hubUrl}}${{path}}`;
      const headers = {{}};
      if (cfg.hubToken) {{
        headers["X-Loci-Hub-Token"] = cfg.hubToken;
      }}
      const fetchOpts = {{ method, headers }};
      if (method === "POST") {{
        headers["Content-Type"] = "application/json";
        fetchOpts.body = JSON.stringify(bodyObj || {{}});
      }}

      const caps = detectRuntimeCapabilities(api);
      const loopback = isLoopbackUrl(url);
      let firstRes = null;

      if (caps.hasNativeFetch) {{
        firstRes = await _execSingleFetch(
          (u, o) => api.nativeFetch(u, o),
          url,
          fetchOpts,
          caps
        );
        if (!firstRes.threw || firstRes.status > 0) {{
          const failCode = firstRes.ok ? "" : classifyHubFailure(firstRes.rawError || firstRes.error, firstRes.status, url, firstRes.data, caps);
          diag.lastTransport = "nativeFetch";
          diag.lastFailureCode = failCode;
          return {{ ok: firstRes.ok, status: firstRes.status, data: firstRes.data, error: firstRes.error, failureCode: failCode, transport: "nativeFetch" }};
        }}
        const firstCode = classifyHubFailure(firstRes.rawError || firstRes.error, 0, url, firstRes.data, caps);
        // Never fallback on timeout/AbortError or suspected OS WFP driver block (prevents double load & delay)
        const allowFallback =
          loopback &&
          caps.hasGlobalFetch &&
          firstCode !== "timeout" &&
          firstCode !== "os_filter_suspected";
        if (!allowFallback) {{
          diag.lastTransport = "nativeFetch";
          diag.lastFailureCode = firstCode;
          return {{ ok: false, status: 0, error: firstRes.error, data: null, failureCode: firstCode, transport: "nativeFetch" }};
        }}
      }} else if (!loopback || !caps.hasGlobalFetch) {{
        const code = "no_native_fetch";
        diag.lastTransport = "none";
        diag.lastFailureCode = code;
        return {{ ok: false, status: 0, error: code, data: null, failureCode: code, transport: "none" }};
      }}

      // Single loopback fallback via globalThis.fetch
      const fbRes = await _execSingleFetch(
        (u, o) => globalThis.fetch(u, o),
        url,
        fetchOpts,
        caps
      );
      const fbCode = fbRes.ok ? "" : classifyHubFailure(fbRes.rawError || fbRes.error, fbRes.status, url, fbRes.data, caps);
      diag.lastTransport = "loopback_fetch";
      diag.lastFailureCode = fbCode;
      return {{
        ok: fbRes.ok,
        status: fbRes.status,
        data: fbRes.data,
        error: fbRes.error,
        failureCode: fbCode,
        transport: "loopback_fetch",
      }};
    }}

    async function readSafeChatContext() {{
      try {{
        if (typeof api.getCurrentCharacterIndex !== "function") return null;
        const charIdx = await api.getCurrentCharacterIndex();
        // Guard against RisuAI/PocketRisu `e.characters[-1].chatPage` error on settings/home screens
        if (typeof charIdx !== "number" || charIdx < 0) return null;

        let chatIdx = -1;
        if (typeof api.getCurrentChatIndex === "function") {{
          chatIdx = await api.getCurrentChatIndex();
        }}
        const character = typeof api.getCharacter === "function" ? await api.getCharacter() : null;
        const chat =
          chatIdx >= 0 && typeof api.getChatFromIndex === "function"
            ? await api.getChatFromIndex(charIdx, chatIdx)
            : null;
        return {{ charIdx, chatIdx, character, chat }};
      }} catch {{
        return null;
      }}
    }}

    async function readModuleState(defaultCompanion) {{
      if (typeof api.parseRisuChat !== "function") {{
        return {{
          moduleEnabled: false,
          lociEnabled: false,
          oocModeIndex: 0,
          personaMode: "studio_sync",
          oocCompanionId: "",
        }};
      }}
      try {{
        const probeExpr = [
          `{{{{moduleenabled::${{MODULE_NAMESPACE}}}}}}`,
          `{{{{getglobalvar::toggle_{TOGGLE_ENABLED}}}}}`,
          `{{{{getglobalvar::toggle_{TOGGLE_OOC_MODE}}}}}`,
          `{{{{getglobalvar::toggle_{TOGGLE_COMPANION}}}}}`,
        ].join("|");
        const evaluated = String(
          (await api.parseRisuChat(probeExpr, {{ processRegex: false, runVar: false }})) || ""
        );
        const parts = evaluated.split("|");
        const moduleEnabled = parts[0] === "1";
        if (!moduleEnabled) {{
          return {{
            moduleEnabled: false,
            lociEnabled: false,
            oocModeIndex: 0,
            personaMode: "studio_sync",
            oocCompanionId: "",
          }};
        }}
        // Strict opt-in fail-closed: only explicit "1" (or "true") enables Method of Loci integration
        const rawEnabled = String(parts[1] || "").trim().toLowerCase();
        const lociEnabled = rawEnabled === "1" || rawEnabled === "true";
        if (!lociEnabled) {{
          return {{
            moduleEnabled: true,
            lociEnabled: false,
            oocModeIndex: 0,
            personaMode: "studio_sync",
            oocCompanionId: "",
          }};
        }}
        const oocModeIndex = Number.parseInt(parts[2] || "0", 10) || 0;
        const compIdx = Number.parseInt(parts[3] || "0", 10);
        // Index 0 = Live Persona Studio active persona (`studio_sync`); 1..N = pinned companion
        if (Number.isInteger(compIdx) && compIdx >= 1 && compIdx - 1 < COMPANION_ORDER.length) {{
          return {{
            moduleEnabled: true,
            lociEnabled: true,
            oocModeIndex,
            personaMode: "pinned",
            oocCompanionId: COMPANION_ORDER[compIdx - 1],
          }};
        }}
        return {{
          moduleEnabled: true,
          lociEnabled: true,
          oocModeIndex,
          personaMode: "studio_sync",
          oocCompanionId: "",
        }};
      }} catch {{
        return {{
          moduleEnabled: false,
          lociEnabled: false,
          oocModeIndex: 0,
          personaMode: "studio_sync",
          oocCompanionId: defaultCompanion ? "" : "",
        }};
      }}
    }}

    function buildCharTurnAt(msgs, idx) {{
      if (!Array.isArray(msgs) || idx < 0 || idx >= msgs.length) return null;
      const m = msgs[idx];
      if (!m || m.disabled || m.role !== "char") return null;
      const rawText = normalizeRawText(m.data);
      if (!rawText) return null;
      let userText = "";
      let parentRawText = "";
      for (let j = idx - 1; j >= 0; j--) {{
        const prev = msgs[j];
        if (!prev || prev.disabled) continue;
        if (!userText && prev.role === "user") {{
          userText = normalizeRawText(prev.data);
        }}
        if (!parentRawText && normalizeRawText(prev.data)) {{
          parentRawText = normalizeRawText(prev.data);
        }}
        if (userText && parentRawText) break;
      }}
      return {{
        turnIndex: idx,
        msgUid: String(m.chatId || ""),
        speakerCharId: String(m.saying || m.name || ""),
        rawText,
        userText,
        parentRawHash: parentRawText ? fnv1aHex(parentRawText) : "",
      }};
    }}

    function findRecentCharTurns(chat, maxCount = OFFLINE_LOOKBACK_MAX_TURNS) {{
      const msgs = chat && Array.isArray(chat.message) ? chat.message : [];
      const limit = Math.max(1, Number(maxCount || 1));
      const found = [];
      for (let i = msgs.length - 1; i >= 0 && found.length < limit; i--) {{
        const built = buildCharTurnAt(msgs, i);
        if (built) found.push(built);
      }}
      // Chronological order (oldest -> newest) so backfill preserves natural timeline
      found.reverse();
      return found;
    }}

    function findCharTurnAt(chat, idx) {{
      const msgs = chat && Array.isArray(chat.message) ? chat.message : [];
      return buildCharTurnAt(msgs, Number(idx));
    }}

    function findLastCharTurn(chat) {{
      const recent = findRecentCharTurns(chat, 1);
      return recent.length > 0 ? recent[recent.length - 1] : null;
    }}

    async function commitSingleCharTurn(ctx, cfg, fallbackRouting, turnObj, {{ force = false, isBackfill = false }} = {{}}) {{
      const character = ctx && ctx.character;
      const chatId = resolveChatId(ctx);
      if (!chatId || !turnObj) {{
        return {{ ok: false, skipped: true, reason: "no_char_message_yet" }};
      }}
      const sigKey = `${{chatId}}::${{turnObj.msgUid || turnObj.turnIndex}}`;
      const sigHash = fnv1aHex(turnObj.rawText);
      if (!force && committedTurnSignatures.get(sigKey) === sigHash) {{
        return {{ ok: true, skipped: true, reason: "already_committed_in_session" }};
      }}

      // Prefer the turn-creation metadata cached when this turn was staged (server DB stamp still wins)
      const stagedMeta = lastStagedMetaByChat.get(`${{chatId}}::${{turnObj.turnIndex}}`);
      const effOrigin = (stagedMeta && stagedMeta.originMode) || fallbackRouting.originMode;
      const effOocComp =
        (stagedMeta && stagedMeta.resolvedPersona) ||
        fallbackRouting.resolvedPersona ||
        fallbackRouting.oocCompanionId ||
        lastResolvedPersonaByChat.get(chatId) ||
        "";
      const effCardComp = (stagedMeta && stagedMeta.cardCompanionId) || fallbackRouting.cardCompanionId || "";

      // Zero RP contamination guard for unstamped turns (e.g., turns created while master toggle was OFF
      // or offline historical backfill turns): never retroactively sweep or quarantine untagged plain RP turns.
      if (!force && !stagedMeta) {{
        if (effOrigin === "rp_only") {{
          return {{ ok: true, skipped: true, reason: "skip_unstaged_rp_only" }};
        }}
        if (
          (effOrigin === "rp_guest" || effOrigin === "hybrid_ooc" || effOrigin === "pure_ooc") &&
          !EXPLICIT_OOC_TAG_RE.test(turnObj.rawText)
        ) {{
          return {{ ok: true, skipped: true, reason: "skip_unstaged_untagged" }};
        }}
      }}
      if (!force && stagedMeta && effOrigin === "rp_only") {{
        return {{ ok: true, skipped: true, reason: "rp_only_skip" }};
      }}

      const commitRes = await hubFetchJson(
        "POST",
        "/api/v1/palace/turn/commit",
        {{
          source_app: "risuai",
          chat_id: chatId,
          turn_index: turnObj.turnIndex,
          msg_uid: turnObj.msgUid,
          speaker_char_id:
            turnObj.speakerCharId || (character && (character.chaId || character.name)) || "",
          raw_text: turnObj.rawText,
          user_input_text: turnObj.userText,
          parent_raw_hash: turnObj.parentRawHash,
          origin_mode: effOrigin,
          ooc_companion_id: effOocComp,
          card_companion_id: effCardComp,
        }},
        cfg
      );
      if (commitRes.ok) {{
        committedTurnSignatures.set(sigKey, sigHash);
        const action = (commitRes.data && commitRes.data.action) || "ok";
        diag.lastCommit = `HTTP ${{commitRes.status}} (${{action}})`;
      }} else {{
        diag.lastCommit = `FAIL (${{commitRes.error || "HTTP " + commitRes.status}})`;
      }}
      return commitRes;
    }}

    async function commitLastTurnForContext(ctx, cfg, fallbackRouting, {{ force = false, maxLookback = 1 }} = {{}}) {{
      const chat = ctx && ctx.chat;
      const chatId = resolveChatId(ctx);
      if (!chat || !chatId) {{
        return {{ ok: false, skipped: true, reason: "no_active_chat" }};
      }}
      const turns = findRecentCharTurns(chat, force ? 1 : maxLookback);
      if (!turns.length) {{
        return {{ ok: false, skipped: true, reason: "no_char_message_yet" }};
      }}
      let lastRes = {{ ok: true, skipped: true, reason: "already_committed_in_session" }};
      let backfilled = 0;
      const lastIdx = turns.length - 1;
      for (let i = 0; i < turns.length; i++) {{
        const isBackfill = i < lastIdx;
        const res = await commitSingleCharTurn(ctx, cfg, fallbackRouting, turns[i], {{
          force: force && i === lastIdx,
          isBackfill,
        }});
        lastRes = res;
        if (isBackfill && res && res.ok && !res.skipped) {{
          backfilled += 1;
        }}
        if (res && !res.skipped && !res.ok && res.status === 0) {{
          // Hub unreachable: short-circuit remaining lookback turns immediately
          break;
        }}
      }}
      diag.lastBackfillCount = backfilled;
      return lastRes;
    }}

    async function commitCurrentTurnNow(overrideCfg) {{
      const cfg = overrideCfg || (await getConfig());
      if (!cfg.hubToken) {{
        return {{ ok: false, error: "hub_token_missing" }};
      }}
      const ctx = await readSafeChatContext();
      if (!ctx || !ctx.chat) {{
        return {{ ok: false, error: "no_active_chat" }};
      }}
      const chatId = resolveChatId(ctx);
      clearAutoCommitTimer(chatId);
      return await runSerializedForChat(chatId || "__global__", async () => {{
        const cardCompanionId = detectCardCompanionId(ctx.character);
        const modState = await readModuleState(cfg.defaultCompanion);
        const routing = resolveOriginMode({{
          cardCompanionId,
          moduleEnabled: modState.moduleEnabled,
          lociEnabled: modState.lociEnabled,
          oocModeIndex: modState.oocModeIndex,
          personaMode: modState.personaMode,
          oocCompanionId: modState.oocCompanionId,
        }});
        if (routing.originMode === "rp_only") {{
          diag.lastOriginMode = "rp_only";
          diag.lastPersonaMode = routing.personaMode;
          diag.updatedAt = new Date().toISOString();
          return {{ ok: false, skipped: true, reason: "loci_disabled" }};
        }}
        let resolvedPersona =
          routing.oocCompanionId || lastResolvedPersonaByChat.get(chatId) || cfg.defaultCompanion;
        if (routing.personaMode === "studio_sync" && routing.originMode !== "rp_only") {{
          const pRes = await hubFetchJson("GET", "/api/v1/personas", null, cfg);
          if (pRes.ok && pRes.data && pRes.data.studio_default) {{
            resolvedPersona = slugifyId(pRes.data.studio_default) || resolvedPersona;
          }}
        }}
        diag.lastOriginMode = routing.originMode;
        diag.lastPersonaMode = routing.personaMode;
        diag.lastResolvedPersona = resolvedPersona;
        diag.updatedAt = new Date().toISOString();
        return await commitLastTurnForContext(
          ctx,
          cfg,
          {{ ...routing, resolvedPersona }},
          {{ force: true }}
        );
      }});
    }}

    async function handleBeforeRequestInner(messages, cfg, ctx) {{
        const character = ctx && ctx.character;
        const chat = ctx && ctx.chat;
        const chatId = resolveChatId(ctx);

        const cardCompanionId = detectCardCompanionId(character);
        const modState = await readModuleState(cfg.defaultCompanion);
        const routing = resolveOriginMode({{
          cardCompanionId,
          moduleEnabled: modState.moduleEnabled,
          lociEnabled: modState.lociEnabled,
          oocModeIndex: modState.oocModeIndex,
          personaMode: modState.personaMode,
          oocCompanionId: modState.oocCompanionId,
        }});
        diag.lastOriginMode = routing.originMode;
        diag.lastPersonaMode = routing.personaMode;
        diag.lastError = "";

        // Master switch OFF (or module disabled on a non-companion card): ZERO Hub calls, zero injection, zero staging/commit.
        if (routing.originMode === "rp_only") {{
          if (chat && chatId) {{
            const nextTurnIndex = Array.isArray(chat.message) ? chat.message.length : 0;
            lastStagedMetaByChat.set(`${{chatId}}::${{nextTurnIndex}}`, {{
              originMode: "rp_only",
              resolvedPersona: "",
              cardCompanionId: "",
            }});
          }}
          diag.lastContext = "skipped(loci_disabled)";
          diag.lastStage = "skipped(loci_disabled)";
          diag.lastCommit = "skipped(loci_disabled)";
          return messages;
        }}

        let hubReachable = true;

        // 1. Delayed N-1 Commit (+ safe 3-turn offline reconnect backfill) BEFORE resolving Turn N persona
        if (chat && chatId) {{
          const cRes = await commitLastTurnForContext(
            ctx,
            cfg,
            {{
              ...routing,
              resolvedPersona:
                routing.oocCompanionId || lastResolvedPersonaByChat.get(chatId) || cfg.defaultCompanion,
            }},
            {{ force: false, maxLookback: OFFLINE_LOOKBACK_MAX_TURNS }}
          );
          if (cRes && !cRes.skipped && !cRes.ok && cRes.status === 0) {{
            hubReachable = false;
          }}
        }}

        const shouldInjectContext = routing.originMode !== "rp_only";

        const userQuery = extractLastUserQuery(chat, messages);
        diag.lastQuery = userQuery.slice(0, 80);

        let resolvedPersona =
          routing.oocCompanionId ||
          (chatId ? lastResolvedPersonaByChat.get(chatId) : "") ||
          cfg.defaultCompanion;
        let injectedText = "";
        let staticPrefixText = "";
        let dynamicTailText = "";
        const effLayoutMode = cfg.layoutMode === "legacy_tail" ? "legacy_tail" : "split";

        // 2. Dynamic Hub Context Resolution (live Studio default or pinned companion + prompt + memory)
        if (shouldInjectContext) {{
          const prevPersona = chatId ? lastResolvedPersonaByChat.get(chatId) || "" : "";
          const ctxRes = hubReachable
            ? await hubFetchJson(
                "POST",
                "/api/v1/palace/context",
                {{
                  persona_mode: routing.personaMode,
                  persona: routing.oocCompanionId || "",
                  origin_mode: routing.originMode,
                  layout_mode: effLayoutMode,
                  reminder_lines: cfg.reminderLines || DEFAULT_REMINDER_LINES,
                  query: userQuery,
                  previous_persona: prevPersona,
                  max_prompt_tokens: cfg.maxPromptTokens || DEFAULT_MAX_PROMPT_TOKENS,
                  max_wakeup_tokens: cfg.maxWakeupTokens || DEFAULT_MAX_WAKEUP_TOKENS,
                  max_recall_snippet_tokens: DEFAULT_MAX_RECALL_SNIPPET_TOKENS,
                  max_recall_tokens: DEFAULT_MAX_RECALL_TOKENS,
                  max_wakeup_chars: 1100,
                  max_prompt_chars: 8000,
                  recall_limit: DEFAULT_RECALL_LIMIT,
                  include_map: false,
                  include_prompt: routing.originMode !== "companion_card",
                }},
                cfg
              )
            : {{ ok: false, status: 0, error: "hub_unreachable_short_circuit", failureCode: "network", data: null }};
          if (ctxRes.ok && ctxRes.data && ctxRes.data.resolved_persona) {{
            resolvedPersona = slugifyId(ctxRes.data.resolved_persona) || resolvedPersona;
            injectedText = String(ctxRes.data.context_text || "").trim();
            staticPrefixText = String(ctxRes.data.static_prefix || "").trim();
            dynamicTailText = String(ctxRes.data.dynamic_tail || "").trim();
            diag.lastStaticHash = String(ctxRes.data.static_hash || "");
            if (ctxRes.data.token_usage) {{
              const tu = ctxRes.data.token_usage;
              const th1k = tu.cache_thresholds && tu.cache_thresholds["1024"] ? "Y" : "N";
              diag.lastTokenSummary = `s=${{tu.static_tokens || 0}}/d=${{tu.dynamic_tokens || 0}}tok(c1k=${{th1k}})`;
            }}
            diag.lastContext = `HTTP ${{ctxRes.status}} (${{resolvedPersona}} · recall=${{ctxRes.data.recall_count || 0}} · ${{effLayoutMode}})`;
            if (chatId) {{
              lastResolvedPersonaByChat.set(chatId, resolvedPersona);
            }}
            await writePersonaCache(
              resolvedPersona,
              ctxRes.data.display_name,
              ctxRes.data.l0_summary
            );
          }} else {{
            if (ctxRes.status === 0) {{
              hubReachable = false;
            }}
            const baseFail = `FAIL (${{ctxRes.failureCode || ctxRes.error || "HTTP " + ctxRes.status}})`;
            // Fail-open cushion: strictly key cache per persona (never borrow another persona's L0)
            // and keep a lightweight mode override inside dynamicTailText so timeouts never break OOC.
            if (
              routing.originMode === "pure_ooc" ||
              routing.originMode === "rp_guest" ||
              routing.originMode === "hybrid_ooc"
            ) {{
              const expectedPersona =
                routing.personaMode === "pinned" && routing.oocCompanionId
                  ? routing.oocCompanionId
                  : resolvedPersona;
              const cached = await readPersonaCache(expectedPersona);
              const fb = buildOfflineFallback(routing.originMode, expectedPersona, cached);
              staticPrefixText = fb.staticText;
              dynamicTailText = fb.dynamicText;
              injectedText = [fb.staticText, fb.dynamicText].filter(Boolean).join("\\n\\n");
              diag.lastContext = fb.staticText || fb.dynamicText ? `${{baseFail}} · fallback` : baseFail;
            }} else {{
              diag.lastContext = baseFail;
            }}
          }}
        }} else {{
          diag.lastContext = "skipped(rp_only_or_memory_off)";
        }}

        diag.lastResolvedPersona = resolvedPersona;

        // 3. Stage Turn N with the FINAL resolved persona ID so later Studio switches cannot contaminate Turn N
        if (chat && chatId) {{
          const nextTurnIndex = Array.isArray(chat.message) ? chat.message.length : 0;
          const prevLast = findLastCharTurn(chat);
          const stageOocId = routing.originMode === "rp_only" ? "" : resolvedPersona;
          const stageRes = hubReachable
            ? await hubFetchJson(
                "POST",
                "/api/v1/palace/turn/stage",
                {{
                  source_app: "risuai",
                  chat_id: chatId,
                  turn_index: nextTurnIndex,
                  origin_mode: routing.originMode,
                  ooc_companion_id: stageOocId,
                  card_companion_id: routing.cardCompanionId,
                  speaker_char_id: (character && (character.chaId || character.name)) || "",
                  parent_raw_hash: prevLast ? fnv1aHex(prevLast.rawText) : "",
                }},
                cfg
              )
            : {{ ok: false, status: 0, error: "hub_unreachable_short_circuit", data: null }};
          lastStagedMetaByChat.set(`${{chatId}}::${{nextTurnIndex}}`, {{
            originMode: routing.originMode,
            resolvedPersona: stageOocId,
            cardCompanionId: routing.cardCompanionId,
          }});
          diag.lastStage = stageRes.ok
            ? `HTTP ${{stageRes.status}} (turn ${{nextTurnIndex}} · ${{stageOocId || "rp_only"}})`
            : `FAIL (${{stageRes.error || "HTTP " + stageRes.status}})`;
        }}

        if (!injectedText && !staticPrefixText && !dynamicTailText) {{
          return messages;
        }}
        if (effLayoutMode === "legacy_tail" || (!staticPrefixText && !dynamicTailText)) {{
          const injectPos =
            routing.originMode === "pure_ooc" || routing.originMode === "rp_guest"
              ? "tail"
              : "after_system";
          diag.wireStage = WIRE_DIAG_STAGE;
          diag.wireStatus = "unknown";
          diag.wireFirstDiffIndex = -1;
          diag.wireBeforeLociHash = "";
          diag.wirePrefixHash = "";
          diag.wireLociStaticHash = "";
          diag.legacyBeforeCharDetected = false;
          return injectLociMemoryNonInvasive(messages, injectedText, {{ position: injectPos }});
        }}
        const splitOut = injectLociMemorySplit(messages, staticPrefixText, dynamicTailText);
        if (splitOut.cacheInfo && splitOut.cacheInfo.detected) {{
          diag.cachePluginDetected = true;
          diag.lastCacheWarning = splitOut.insertedBeforeCacheControl
            ? `cache_control(${{splitOut.cacheInfo.totalBreakpoints}}) 감지 · 직전 슬롯 자동 편입`
            : `cache_control(${{splitOut.cacheInfo.totalBreakpoints}}) 감지 · Loci 선행 실행 권고`;
        }} else {{
          diag.cachePluginDetected = false;
          diag.lastCacheWarning = "";
        }}
        // Local-only read-only wire prefix diagnostics (zero message text, zero Hub upload)
        const wireKey = chatId || "__global__";
        const nowMs = Date.now();
        const prevModeMeta = lastModeMetaByChat.get(wireKey);
        if (prevModeMeta) {{
          const gapMs = Math.max(0, nowMs - prevModeMeta.ts);
          if (prevModeMeta.originMode !== routing.originMode) {{
            diag.modeSwitchCount += 1;
            diag.lastModeSwitchGapMs = gapMs;
            if (gapMs <= MODE_SWITCH_TTL_MS) {{
              diag.modeSwitchWithin5mCount += 1;
            }}
          }} else {{
            diag.sameModeTurnGapMs = gapMs;
          }}
        }}
        lastModeMetaByChat.set(wireKey, {{ originMode: routing.originMode, ts: nowMs }});

        const wireSnap = computeWirePrefixSnapshot(splitOut.messages, routing.originMode);
        const prevWireSnap = lastWireSnapByChat.get(wireKey) || null;
        const wireCmp = compareWireSnapshots(prevWireSnap, wireSnap);
        lastWireSnapByChat.set(wireKey, wireSnap);

        diag.wireStage = wireSnap.stage;
        diag.wireStatus = wireCmp.status;
        diag.wireFirstDiffIndex = wireCmp.firstDiffIndex;
        diag.wireBeforeLociHash = wireSnap.beforeLociHash;
        diag.wirePrefixHash = wireSnap.wirePrefixHash;
        diag.wireLociStaticHash = wireSnap.lociStaticWireHash;
        diag.wireHashElapsedMs = wireSnap.elapsedMs;
        diag.legacyBeforeCharDetected = wireSnap.legacyBeforeChar;
        if (wireSnap.legacyBeforeChar) {{
          const legacyWarn = "구버전 before_char 로어북 감지 · 모드 전환 시 상단 캐시 변동 가능";
          diag.lastCacheWarning = diag.lastCacheWarning ? `${{diag.lastCacheWarning}} · ${{legacyWarn}}` : legacyWarn;
        }}
        if (cfg.debugWireDiag) {{
          const logMsg =
            `[loci-wire] stage=${{diag.wireStage}} status=${{diag.wireStatus}} diff=${{diag.wireFirstDiffIndex}} ` +
            `pre=${{diag.wireBeforeLociHash || "-"}} static=${{diag.wireLociStaticHash || "-"}} wire=${{diag.wirePrefixHash || "-"}} ` +
            `ms=${{diag.wireHashElapsedMs}} legacy=${{diag.legacyBeforeCharDetected ? 1 : 0}} ` +
            `sw=${{diag.modeSwitchCount}}(5m:${{diag.modeSwitchWithin5mCount}})`;
          try {{
            if (typeof api.log === "function") void api.log(logMsg);
            else if (typeof console !== "undefined" && typeof console.info === "function") console.info(logMsg);
          }} catch {{}}
        }}
        return splitOut.messages;
    }}

    async function handleBeforeRequest(messages, reqType) {{
      if (!Array.isArray(messages)) return messages;
      const normType = String(reqType || "").trim();
      diag.beforeRequestCalls += 1;
      diag.lastReqType = normType || "(empty)";
      diag.updatedAt = new Date().toISOString();
      if (normType && !ALLOWED_MAIN_REQ_TYPES.has(normType)) {{
        diag.lastSkippedReqType = normType;
        return messages;
      }}
      try {{
        const cfg = await getConfig();
        if (!cfg.hubToken) {{
          diag.lastError = "hub_token_missing";
          return messages;
        }}
        const ctx = await readSafeChatContext();
        const chatKey = resolveChatId(ctx) || "__global__";
        clearAutoCommitTimer(chatKey);
        return await runSerializedForChat(chatKey, () => handleBeforeRequestInner(messages, cfg, ctx));
      }} catch (err) {{
        diag.lastError = String(err && err.message ? err.message : err);
        // Fail-open invariant: NEVER block chat submission when Hub is offline or degraded
        return messages;
      }}
    }}

    function extractOutputSnapshot(arg) {{
      let ctxFromArg = null;
      let messageIndex = -1;
      let text = "";
      if (typeof arg === "string") {{
        text = arg;
      }} else if (arg && typeof arg === "object") {{
        if (typeof arg.messageIndex === "number" && Number.isInteger(arg.messageIndex)) {{
          messageIndex = arg.messageIndex;
        }}
        if (arg.chat && typeof arg.chat === "object") {{
          ctxFromArg = {{
            charIdx: typeof arg.characterIndex === "number" ? arg.characterIndex : -1,
            chatIdx: typeof arg.chatIndex === "number" ? arg.chatIndex : -1,
            character: arg.char || arg.character || null,
            chat: arg.chat,
          }};
          const msgs = Array.isArray(arg.chat.message) ? arg.chat.message : [];
          if (messageIndex >= 0 && messageIndex < msgs.length && msgs[messageIndex] && msgs[messageIndex].role === "char") {{
            text = String(msgs[messageIndex].data || "");
          }} else {{
            const lastChar = findLastCharTurn(arg.chat);
            if (lastChar) {{
              text = lastChar.rawText;
              if (messageIndex < 0) messageIndex = lastChar.turnIndex;
            }}
          }}
        }}
        if (!text) {{
          if (typeof arg.content === "string") text = arg.content;
          else if (typeof arg.data === "string") text = arg.data;
        }}
      }}
      return {{ ctxFromArg, messageIndex, text }};
    }}

    async function syncMoodIfPresent(text, ctx, cfg) {{
      const mood = extractMoodTag(text);
      if (!mood) return false;
      const chatId = resolveChatId(ctx);
      const cardCompanionId = detectCardCompanionId(ctx && ctx.character);
      const modState = await readModuleState(cfg.defaultCompanion);
      if (!cardCompanionId && !(modState.moduleEnabled && modState.lociEnabled)) {{
        return false;
      }}
      const targetPersona =
        (chatId && lastResolvedPersonaByChat.get(chatId)) ||
        modState.oocCompanionId ||
        cardCompanionId ||
        cfg.defaultCompanion;
      if (!targetPersona) return false;
      const moodKey = `${{chatId || "__global__"}}::${{targetPersona}}`;
      const moodSig = `${{mood}}::${{fnv1aHex(text)}}`;
      if (lastSyncedMoodByChat.get(moodKey) === moodSig) {{
        return true;
      }}
      const res = await hubFetchJson(
        "POST",
        "/api/v1/mood",
        {{
          persona_id: targetPersona,
          mood,
          source_app: "risuai",
        }},
        cfg
      );
      if (res && res.ok) {{
        lastSyncedMoodByChat.set(moodKey, moodSig);
      }}
      return Boolean(res && res.ok);
    }}

    async function autoCommitLatestTurn(
      ctx,
      cfg,
      triggerName,
      {{ expectedText = "", messageIndex = -1, allowMismatchFallback = false }} = {{}}
    ) {{
      const chat = ctx && ctx.chat;
      const chatId = resolveChatId(ctx);
      if (!chat || !chatId) {{
        return {{ ok: false, skipped: true, reason: "no_active_chat" }};
      }}
      const turnObj =
        messageIndex >= 0 ? findCharTurnAt(chat, messageIndex) || findLastCharTurn(chat) : findLastCharTurn(chat);
      if (!turnObj) {{
        return {{ ok: false, skipped: true, reason: "no_char_message_yet" }};
      }}

      const expectedNorm = normalizeRawText(expectedText);
      if (expectedNorm && !allowMismatchFallback && normalizeRawText(turnObj.rawText) !== expectedNorm) {{
        return {{ ok: false, skipped: true, reason: "awaiting_chat_commit" }};
      }}

      const sigKey = `${{chatId}}::${{turnObj.msgUid || turnObj.turnIndex}}`;
      const sigHash = fnv1aHex(turnObj.rawText);
      if (committedTurnSignatures.get(sigKey) === sigHash) {{
        return {{ ok: true, skipped: true, reason: "already_committed_in_session" }};
      }}

      // Respect live master OFF toggle immediately (zero Hub calls when user toggled OFF mid-turn)
      const cardCompanionIdLive = detectCardCompanionId(ctx.character);
      const modStateLive = await readModuleState(cfg.defaultCompanion);
      if (!cardCompanionIdLive && !(modStateLive.moduleEnabled && modStateLive.lociEnabled)) {{
        return {{ ok: true, skipped: true, reason: "loci_disabled_skip" }};
      }}

      const stagedMeta = lastStagedMetaByChat.get(`${{chatId}}::${{turnObj.turnIndex}}`);
      let effRouting = null;
      if (stagedMeta) {{
        effRouting = {{
          originMode: stagedMeta.originMode,
          personaMode: stagedMeta.resolvedPersona ? "pinned" : "studio_sync",
          oocCompanionId: stagedMeta.resolvedPersona || "",
          resolvedPersona: stagedMeta.resolvedPersona || "",
          cardCompanionId: stagedMeta.cardCompanionId || "",
        }};
      }} else {{
        const routing = resolveOriginMode({{
          cardCompanionId: cardCompanionIdLive,
          moduleEnabled: modStateLive.moduleEnabled,
          lociEnabled: modStateLive.lociEnabled,
          oocModeIndex: modStateLive.oocModeIndex,
          personaMode: modStateLive.personaMode,
          oocCompanionId: modStateLive.oocCompanionId,
        }});
        let resolvedPersona =
          routing.oocCompanionId || lastResolvedPersonaByChat.get(chatId) || cfg.defaultCompanion;
        if (routing.personaMode === "studio_sync" && routing.originMode !== "rp_only" && !lastResolvedPersonaByChat.get(chatId)) {{
          const pRes = await hubFetchJson("GET", "/api/v1/personas", null, cfg);
          if (pRes.ok && pRes.data && pRes.data.studio_default) {{
            resolvedPersona = slugifyId(pRes.data.studio_default) || resolvedPersona;
          }}
        }}
        effRouting = {{ ...routing, resolvedPersona }};
      }}

      if (effRouting.originMode === "rp_only") {{
        return {{ ok: true, skipped: true, reason: "rp_only_skip" }};
      }}

      const res = await commitSingleCharTurn(ctx, cfg, effRouting, turnObj, {{
        force: false,
        isBackfill: false,
      }});
      diag.updatedAt = new Date().toISOString();
      if (res && res.ok && !res.skipped) {{
        const action = (res.data && res.data.action) || "ok";
        diag.autoCommitCount += 1;
        diag.lastAutoCommit = `${{triggerName}} -> HTTP ${{res.status}} (${{action}})`;
      }} else if (res && !res.ok && !res.skipped) {{
        diag.lastAutoCommit = `${{triggerName}} -> FAIL (${{res.error || "HTTP " + res.status}})`;
      }}
      return res;
    }}

    function scheduleAutoCommitPoll(chatKey, expectedText, triggerName) {{
      if (disposed) return;
      const key = String(chatKey || "__global__");
      clearAutoCommitTimer(key);

      const attemptStep = (stepIdx) => {{
        if (disposed || stepIdx >= autoCommitDelaysMs.length) {{
          pendingAutoCommitTimers.delete(key);
          return;
        }}
        const delayMs = autoCommitDelaysMs[stepIdx];
        const timer = setTimeout(() => {{
          if (pendingAutoCommitTimers.get(key) === timer) {{
            pendingAutoCommitTimers.delete(key);
          }}
          if (disposed) return;
          void (async () => {{
            try {{
              const cfg = await getConfig();
              if (!cfg.hubToken) return;
              const liveCtx = await readSafeChatContext();
              if (!liveCtx || !liveCtx.chat) return;
              const liveChatId = resolveChatId(liveCtx);
              if (key !== "__global__" && liveChatId && liveChatId !== key) return;
              const isFinalStep = stepIdx === autoCommitDelaysMs.length - 1;
              const res = await runSerializedForChat(liveChatId || key, () =>
                autoCommitLatestTurn(liveCtx, cfg, triggerName, {{
                  expectedText,
                  allowMismatchFallback: isFinalStep,
                }})
              );
              if (res && res.reason === "awaiting_chat_commit" && !isFinalStep && !disposed) {{
                attemptStep(stepIdx + 1);
              }}
            }} catch {{}}
          }})();
        }}, delayMs);
        if (timer && typeof timer.unref === "function") {{
          timer.unref();
        }}
        pendingAutoCommitTimers.set(key, timer);
      }};

      attemptStep(0);
    }}

    async function handleOutputEvent(arg) {{
      diag.outputEventCalls += 1;
      try {{
        const cfg = await getConfig();
        if (!cfg.hubToken) return {{ ok: false, skipped: true, reason: "hub_token_missing" }};
        const snap = extractOutputSnapshot(arg);
        const ctx = snap.ctxFromArg || (await readSafeChatContext());
        if (snap.text) {{
          await syncMoodIfPresent(snap.text, ctx, cfg);
        }}
        const chatId = resolveChatId(ctx);
        const chatKey = chatId || "__global__";
        if (!ctx || !ctx.chat) {{
          if (snap.text) {{
            scheduleAutoCommitPoll(chatKey, snap.text, "output_poll");
          }}
          return {{ ok: false, skipped: true, reason: "no_active_chat" }};
        }}
        clearAutoCommitTimer(chatKey);
        const res = await runSerializedForChat(chatKey, () =>
          autoCommitLatestTurn(ctx, cfg, "output", {{
            expectedText: snap.ctxFromArg ? "" : snap.text,
            messageIndex: snap.messageIndex,
          }})
        );
        if (res && res.reason === "awaiting_chat_commit" && snap.text) {{
          scheduleAutoCommitPoll(chatKey, snap.text, "output_poll");
        }}
        return res;
      }} catch (err) {{
        diag.lastError = String(err && err.message ? err.message : err);
        return {{ ok: false, error: diag.lastError }};
      }}
    }}

    function handleAfterRequest(content, reqType) {{
      const normType = String(reqType || "").trim();
      if (normType && !ALLOWED_MAIN_REQ_TYPES.has(normType)) {{
        return content;
      }}
      diag.afterRequestCalls += 1;
      const text = typeof content === "string" ? content : "";
      if (text && !disposed) {{
        void (async () => {{
          try {{
            const cfg = await getConfig();
            if (!cfg.hubToken) return;
            const ctx = await readSafeChatContext();
            await syncMoodIfPresent(text, ctx, cfg);
            const chatKey = resolveChatId(ctx) || "__global__";
            scheduleAutoCommitPoll(chatKey, text, "afterRequest");
          }} catch {{}}
        }})();
      }}
      // Strictly non-invasive: always return the exact original model response text unchanged
      return content;
    }}

    async function renderSettingsPanel() {{
      if (typeof document === "undefined" || !document.body) return;
      const cfg = await getConfig();
      const modState = await readModuleState(cfg.defaultCompanion);
      document.body.innerHTML = "";
      document.body.style.cssText =
        "margin:0;padding:18px;background:#0e0f12;color:#e5e7eb;font-family:system-ui,-apple-system,sans-serif;";

      const wrap = document.createElement("div");
      wrap.style.cssText = "max-width:640px;margin:0 auto;display:flex;flex-direction:column;gap:12px;";

      const head = document.createElement("div");
      head.style.cssText = "display:flex;justify-content:space-between;align-items:center;gap:8px;";
      const h2 = document.createElement("h2");
      h2.textContent = `Method of Loci · 로컬 허브 페어링 (v${{PLUGIN_VERSION}})`;
      h2.style.cssText = "margin:0;font-size:16px;color:#00d992;";
      const btnClose = document.createElement("button");
      btnClose.textContent = "닫기";
      btnClose.style.cssText =
        "padding:6px 12px;border-radius:6px;border:1px solid #475569;background:transparent;color:#cbd5e1;cursor:pointer;";
      btnClose.addEventListener("click", async () => {{
        if (typeof api.hideContainer === "function") await api.hideContainer();
      }});
      head.append(h2, btnClose);

      let studioInfo = "미연결";
      if (cfg.hubToken) {{
        const pRes = await hubFetchJson("GET", "/api/v1/personas", null, cfg);
        if (pRes.ok && pRes.data) {{
          const listStr = Array.isArray(pRes.data.personas)
            ? pRes.data.personas.map((p) => `${{p.display_name}}(${{p.id}})`).join(", ")
            : "";
          studioInfo = `스튜디오 활성=${{pRes.data.studio_default || "-"}} · 등록=[${{listStr}}]`;
        }}
      }}

      const badge = document.createElement("div");
      badge.style.cssText =
        "padding:8px 10px;border-radius:6px;border:1px solid #1f2937;background:#14171f;font-size:12px;color:#cbd5e1;white-space:pre-wrap;";
      const liveCtx = await readSafeChatContext();
      const liveCardComp = detectCardCompanionId(liveCtx && liveCtx.character);
      const liveRouting = resolveOriginMode({{
        cardCompanionId: liveCardComp,
        moduleEnabled: modState.moduleEnabled,
        lociEnabled: modState.lociEnabled,
        oocModeIndex: modState.oocModeIndex,
        personaMode: modState.personaMode,
        oocCompanionId: modState.oocCompanionId,
      }});
      const modeNames = {{
        rp_only: "꺼짐 (연동 완전 차단)",
        rp_guest: "RP 직접 참가",
        pure_ooc: "순수 OOC 단독",
        companion_card: "레거시 동료 카드",
      }};
      const compLabel =
        liveRouting.personaMode === "pinned"
          ? `고정(${{liveRouting.oocCompanionId}})`
          : "스튜디오 활성 자동 추종";
      const modLine = !modState.moduleEnabled
        ? "모듈 상태: 미설치 (method_of_loci.module.charx 모듈을 켜면 RP 직접 참가 / 순수 OOC 모드가 활성화됩니다)"
        : !modState.lociEnabled && !liveCardComp
          ? "모듈 상태: method_of_loci 설치됨 · 연동 OFF (완전 차단 — 주입·로어북·스테이징·저장 중지)"
          : `모듈 상태: method_of_loci 활성 · 모드=${{modeNames[liveRouting.originMode] || liveRouting.originMode}} · 동료=${{compLabel}}`;
      const studioLine = `스튜디오 실시간 상태: ${{studioInfo}}`;
      const hookLine =
        `훅 진단 (v${{diag.version}}): replacer권한=${{diag.replacerPermission === null ? "미확인" : diag.replacerPermission}} · ` +
        `호출=${{diag.beforeRequestCalls}}회 (type=${{diag.lastReqType || "-"}}) · 동료=${{diag.lastResolvedPersona || "-"}} · ` +
        `경로=${{diag.lastTransport || "-"}} · context=${{diag.lastContext}} · stage=${{diag.lastStage}} · commit=${{diag.lastCommit}} · ` +
        `auto=${{diag.lastAutoCommit}} (${{diag.autoCommitCount}}건 · out=${{diag.outputRegistered}}/after=${{diag.afterRequestRegistered}})` +
        (diag.lastStaticHash ? ` · hash=${{diag.lastStaticHash}}` : "") +
        (diag.lastTokenSummary ? ` · ${{diag.lastTokenSummary}}` : "") +
        (diag.lastCacheWarning ? ` · ${{diag.lastCacheWarning}}` : "") +
        (diag.lastFailureCode ? ` · fail=${{diag.lastFailureCode}}` : "") +
        (diag.lastQuery ? ` · query="${{diag.lastQuery}}"` : "") +
        (diag.lastError ? ` · error=${{diag.lastError}}` : "");
      const wireStatusLabels = {{
        stable: "안정",
        drift_before_loci: "Loci 앞 구간 변동",
        drift_in_loci: "Loci 구간 변동",
        unknown: "판정 불가",
      }};
      const wireLine =
        `와이어 진단(${{diag.wireStage}}): 상태=${{wireStatusLabels[diag.wireStatus] || diag.wireStatus}} · ` +
        `diff=${{diag.wireFirstDiffIndex}} · pre=${{diag.wireBeforeLociHash || "-"}} · wire=${{diag.wirePrefixHash || "-"}} · ` +
        `ms=${{diag.wireHashElapsedMs}} · 전환=${{diag.modeSwitchCount}}(5분내:${{diag.modeSwitchWithin5mCount}}) · ` +
        `구로어북=${{diag.legacyBeforeCharDetected ? "감지" : "없음"}} (${{diag.wireNotice}})`;
      badge.textContent = `${{modLine}}\\n${{studioLine}}\\n${{hookLine}}\\n${{wireLine}}`;

      const makeField = (labelText, value, type, placeholder) => {{
        const box = document.createElement("div");
        box.style.cssText = "display:flex;flex-direction:column;gap:4px;";
        const lbl = document.createElement("label");
        lbl.textContent = labelText;
        lbl.style.cssText = "font-size:12px;color:#94a3b8;";
        const inp = document.createElement("input");
        inp.type = type;
        inp.value = value;
        inp.placeholder = placeholder;
        inp.style.cssText =
          "padding:8px 10px;border-radius:6px;border:1px solid #334155;background:#0b0d10;color:#f8fafc;font-family:monospace;font-size:12px;";
        box.append(lbl, inp);
        return {{ box, inp }};
      }};

      const fUrl = makeField("Local Hub URL (127.0.0.1 고정 권장)", cfg.hubUrl, "text", DEFAULT_HUB_URL);
      const fTok = makeField("Local Hub Bearer Token (Stage Hub 버튼에서 복사)", cfg.hubToken, "password", "loci_hub_...");
      const fComp = makeField("폴백 동료 ID (허브 오프라인 시 예비값)", cfg.defaultCompanion, "text", DEFAULT_COMPANION);

      const actionRow = document.createElement("div");
      actionRow.style.cssText = "display:flex;gap:8px;flex-wrap:wrap;";
      const btnSave = document.createElement("button");
      btnSave.textContent = "저장 및 연결 테스트";
      btnSave.style.cssText =
        "padding:8px 14px;border-radius:6px;border:1px solid #00d992;background:#00d992;color:#0b0d10;font-weight:700;cursor:pointer;";
      const btnCommitNow = document.createElement("button");
      btnCommitNow.textContent = "현재 마지막 답변 즉시 저장 (예비용)";
      btnCommitNow.style.cssText =
        "padding:8px 14px;border-radius:6px;border:1px solid #475569;background:#14171f;color:#e5e7eb;font-weight:600;cursor:pointer;";

      const statusPre = document.createElement("pre");
      statusPre.style.cssText =
        "margin:0;padding:10px;border-radius:8px;border:1px solid #1f2937;background:#111318;color:#d1fae5;font-size:11.5px;white-space:pre-wrap;word-break:break-word;";
      statusPre.textContent =
        "최신 답변은 응답 완료 시 자동 저장되며, 수동 즉시 저장 버튼은 예비·재시도용입니다. 저장 및 연결 테스트를 누르면 127.0.0.1 로컬 허브 인증, 스튜디오 활성 페르소나, 격리함 상태를 점검합니다.";

      btnSave.addEventListener("click", async () => {{
        const nextUrl = fUrl.inp.value.trim().replace(/\\/+$/, "") || DEFAULT_HUB_URL;
        const nextTok = fTok.inp.value.trim();
        const nextComp = slugifyId(fComp.inp.value) || DEFAULT_COMPANION;
        if (typeof api.setArgument === "function") {{
          await api.setArgument("hub_url", nextUrl);
          await api.setArgument("hub_token", nextTok);
          await api.setArgument("default_companion", nextComp);
        }}
        statusPre.textContent = "로컬 허브 연결 테스트 중...";
        const override = {{ hubUrl: nextUrl, hubToken: nextTok, defaultCompanion: nextComp }};
        const res = await hubFetchJson("GET", "/api/v1/health", null, override);
        if (res.ok && res.data && res.data.authenticated) {{
          const pRes = await hubFetchJson("GET", "/api/v1/personas", null, override);
          const activeStr =
            pRes.ok && pRes.data && pRes.data.studio_default
              ? ` · 스튜디오 활성 페르소나: ${{pRes.data.studio_default}}`
              : "";
          statusPre.textContent =
            `연결 성공! (HTTP ${{res.status}})\\n` +
            `허브 버전: ${{res.data.hub_version}}${{activeStr}} · 대기 중 격리함: ${{res.data.quarantine_pending || 0}}건`;
        }} else if (res.ok && res.data) {{
          statusPre.textContent =
            `허브는 응답했으나 토큰 인증 실패: ${{res.data.error || "invalid_hub_token"}}\\n` +
            "Persona Stage 상단 Hub 버튼에서 영구 토큰을 다시 복사해 붙여넣으십시오.";
        }} else {{
          statusPre.textContent =
            `연결 실패 (${{res.error || "HTTP " + res.status}})\\n` +
            "1) Persona Studio 또는 Persona Stage가 실행 중인지 확인하십시오.\\n" +
            "2) Windows AdGuard WFP 사용 시 127.0.0.1 루프백을 필터링 예외에 추가하십시오.";
        }}
      }});

      btnCommitNow.addEventListener("click", async () => {{
        const nextUrl = fUrl.inp.value.trim().replace(/\\/+$/, "") || DEFAULT_HUB_URL;
        const nextTok = fTok.inp.value.trim();
        const nextComp = slugifyId(fComp.inp.value) || DEFAULT_COMPANION;
        statusPre.textContent = "현재 채팅의 마지막 답변을 기억의 궁전에 즉시 저장하는 중...";
        const res = await commitCurrentTurnNow({{
          hubUrl: nextUrl,
          hubToken: nextTok,
          defaultCompanion: nextComp,
        }});
        if (res.ok && res.data) {{
          statusPre.textContent =
            `즉시 저장 완료! (HTTP ${{res.status}})\\n` +
            `결과: ${{res.data.action || "ok"}} · 모드: ${{res.data.origin_mode || "-"}} · 파싱: ${{res.data.parse_status || "-"}}`;
        }} else if (res.skipped) {{
          statusPre.textContent = `저장 생략: ${{res.reason}}`;
        }} else {{
          statusPre.textContent = `즉시 저장 실패: ${{res.error || "HTTP " + res.status}}`;
        }}
      }});

      actionRow.append(btnSave, btnCommitNow);
      wrap.append(head, badge, fUrl.box, fTok.box, fComp.box, actionRow, statusPre);
      document.body.append(wrap);
    }}

    async function openSettings() {{
      await renderSettingsPanel();
      if (typeof api.showContainer === "function") {{
        await api.showContainer("fullscreen");
      }}
    }}

    function dispose() {{
      disposed = true;
      clearAllAutoCommitTimers();
    }}

    async function mount() {{
      disposed = false;
      replacerFn = (messages, type) => handleBeforeRequest(messages, type);
      afterRequestFn = (content, type) => handleAfterRequest(content, type);
      // Fire-and-forget wrapper keeps RisuAI sequential output listeners non-blocking (0ms UI delay)
      outputListenerFn = (arg) => {{
        void handleOutputEvent(arg);
      }};

      try {{
        if (typeof api.requestPluginPermission === "function") {{
          diag.replacerPermission = Boolean(await api.requestPluginPermission("replacer"));
        }}
      }} catch (err) {{
        diag.lastError = `permission_error: ${{err}}`;
      }}

      try {{
        if (typeof api.addRisuReplacer === "function") {{
          await api.addRisuReplacer("beforeRequest", replacerFn);
          diag.hookRegistered = true;
        }}
      }} catch (err) {{
        diag.lastError = `beforeRequest unavailable: ${{err}}`;
        if (typeof api.log === "function") await api.log(`beforeRequest unavailable: ${{err}}`);
      }}

      try {{
        if (typeof api.addRisuReplacer === "function") {{
          await api.addRisuReplacer("afterRequest", afterRequestFn);
          diag.afterRequestRegistered = true;
        }}
      }} catch (err) {{
        if (typeof api.log === "function") await api.log(`afterRequest unavailable: ${{err}}`);
      }}

      try {{
        if (typeof api.addRisuChatListener === "function") {{
          await api.addRisuChatListener("output", outputListenerFn);
          diag.outputRegistered = true;
        }}
      }} catch (err) {{
        if (typeof api.log === "function") await api.log(`output listener unavailable: ${{err}}`);
      }}

      try {{
        if (typeof api.registerSetting === "function") {{
          const s = await api.registerSetting(
            "Method of Loci 허브 설정",
            openSettings,
            "⚡",
            "html",
            "loci-hub-setting"
          );
          if (s && s.id) uiIds.push(s.id);
        }}
      }} catch {{}}

      try {{
        if (typeof api.registerButton === "function") {{
          const b = await api.registerButton(
            {{
              name: "Loci Hub",
              icon: "⚡",
              iconType: "html",
              location: "action",
              id: "loci-hub-btn",
            }},
            openSettings
          );
          if (b && b.id) uiIds.push(b.id);
        }}
      }} catch {{}}

      if (typeof api.onUnload === "function") {{
        await api.onUnload(async () => {{
          dispose();
          for (const id of uiIds) {{
            try {{
              await api.unregisterUIPart(id);
            }} catch {{}}
          }}
          if (replacerFn && typeof api.removeRisuReplacer === "function") {{
            try {{
              await api.removeRisuReplacer("beforeRequest", replacerFn);
            }} catch {{}}
          }}
          if (afterRequestFn && typeof api.removeRisuReplacer === "function") {{
            try {{
              await api.removeRisuReplacer("afterRequest", afterRequestFn);
            }} catch {{}}
          }}
          if (outputListenerFn && typeof api.removeRisuChatListener === "function") {{
            try {{
              await api.removeRisuChatListener("output", outputListenerFn);
            }} catch {{}}
          }}
        }});
      }}
    }}

    return {{
      mount,
      dispose,
      handleBeforeRequest,
      handleAfterRequest,
      handleOutputEvent,
      commitCurrentTurnNow,
      readSafeChatContext,
      readModuleState,
      hubFetchJson,
      getDiagnostics: () => ({{ ...diag }}),
    }};
  }}

  const risuApi = globalThis.Risuai || globalThis.risuai;
  if (risuApi) {{
    const rt = createLociRuntime(risuApi);
    rt.mount();
  }}

  // Optional CommonJS export for automated Node.js contract & golden snapshot tests
  if (typeof module !== "undefined" && module && module.exports) {{
    module.exports = {{
      PLUGIN_NAME,
      PLUGIN_VERSION,
      MODULE_NAMESPACE,
      COMPANION_ORDER,
      slugifyId,
      detectCardCompanionId,
      resolveOriginMode,
      injectLociMemoryNonInvasive,
      injectLociMemorySplit,
      isLoopbackUrl,
      detectRuntimeCapabilities,
      classifyHubFailure,
      detectExternalCacheControl,
      computeWirePrefixSnapshot,
      compareWireSnapshots,
      buildOfflineFallback,
      extractLastUserQuery,
      extractMoodTag,
      createLociRuntime,
    }};
  }}
}})();
"""


def export_loci_plugin_js(
    store: PersonaStore,
    dest_path: Path | str,
    *,
    hub_url: str = DEFAULT_HUB_URL,
    timeout_ms: int = DEFAULT_FAIL_OPEN_TIMEOUT_MS,
) -> Dict[str, Any]:
    """Writes the generated Plugin API v3 `.js` bundle atomically."""
    companions = collect_companions_from_store(store)
    comp_order = [c["id"] for c in companions]
    cfg = store.load_config()
    default_comp = str(cfg.get("default_persona") or (comp_order[0] if comp_order else "angela"))
    script = build_loci_plugin_js(
        hub_url=hub_url,
        companion_order=comp_order,
        default_companion=default_comp,
        timeout_ms=timeout_ms,
    )
    out_path = Path(dest_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(out_path, script)
    return {
        "ok": True,
        "plugin_name": PLUGIN_NAME,
        "version": PLUGIN_VERSION,
        "path": str(out_path),
        "hub_url": hub_url,
        "companion_order": comp_order,
    }


__all__ = [
    "DEFAULT_FAIL_OPEN_TIMEOUT_MS",
    "DEFAULT_HUB_URL",
    "PLUGIN_DISPLAY_NAME",
    "PLUGIN_NAME",
    "PLUGIN_VERSION",
    "build_loci_plugin_js",
    "export_loci_plugin_js",
]
