"""Method of Loci — Zero-Hook Antigravity Native Sidecar HTTP Server (`loci-stage`).

Pure Python 3 standard library (`http.server`, `urllib`, `json`, `pathlib`).
Implements Antigravity's native sidecar runtime contract:
- Binds `127.0.0.1:${ANTIGRAVITY_SIDECAR_WEB_PORT}`
- Serves `/preload.js` from `<appData>/lib/node_modules/sidecar_sdk/preload.js` (with fallback stub)
- Rewrites relative HTML `href`/`src` links with `?token=&conversationId=` when present
- Validates `X-Sidecar-Token` / `?token=` on mutating POST endpoints
- Strictly never reads or returns model reasoning (`thinking`) text
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import signal
import socket
import sys
import threading
import time
import urllib.parse
from collections import deque
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Sequence, Tuple

SIDECAR_DIR = Path(__file__).resolve().parent
WEB_DIR = SIDECAR_DIR / "web"
VENDOR_DIR = SIDECAR_DIR / "vendor"

_ENV_ROOT = os.environ.get("LOCI_ROOT_DIR", "").strip()
ROOT_DIR = Path(_ENV_ROOT).resolve() if _ENV_ROOT else SIDECAR_DIR.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import (
    DEFAULT_ADDONS_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_PERSONAS_DIR,
    PersonaMoodStore,
    PersonaStore,
    PersonaSyncEngine,
    RemoteGatewayStore,
    SESSION_COOKIE_NAME,
    derive_session_cookie,
    slugify_persona_id,
)
from sidecars.loci_stage.assets_resolver import (
    PersonaVisualResolver,
    _safe_child_path,
    guess_mime,
)
from sidecars.loci_stage.telemetry import (
    ConversationServiceClient,
    FailClosedQuotaClient,
    IncrementalTranscriptScanner,
    resolve_app_data_dir,
)

MAX_POST_BYTES = 1024 * 1024  # 1 MiB
HTML_ATTR_RE = re.compile(r'\b(href|src)=(["\'])(/[^"\'\s>]*)\2')

PRELOAD_STUB_JS = """// Standalone fallback stub when Antigravity sidecar_sdk/preload.js is absent.
(function () {
  if (!window.sidecar) {
    const p = new URLSearchParams(window.location.search);
    const tok = p.get("token") || "";
    window.sidecar = {
      conversationId: p.get("conversationId") || "",
      fetch: function (url, init) {
        const opts = Object.assign({ credentials: "same-origin" }, init || {});
        const headers = new Headers(opts.headers || {});
        if (tok && !headers.has("X-Sidecar-Token")) {
          headers.set("X-Sidecar-Token", tok);
        }
        if (!headers.has("X-Requested-With")) {
          headers.set("X-Requested-With", "loci-stage");
        }
        opts.headers = headers;
        return window.fetch(url, opts);
      }
    };
  }
})();
"""

REMOTE_PRELOAD_JS = """// Method of Loci Remote PWA preload (cookie-session + CSRF header, zero Electron dependency).
(function () {
  window.__LOCI_REMOTE_MODE__ = true;
  const p = new URLSearchParams(window.location.search);
  window.sidecar = {
    conversationId: p.get("conversationId") || "",
    isRemote: true,
    fetch: function (url, init) {
      const opts = Object.assign({ credentials: "same-origin" }, init || {});
      const headers = new Headers(opts.headers || {});
      if (!headers.has("X-Requested-With")) {
        headers.set("X-Requested-With", "loci-stage");
      }
      opts.headers = headers;
      return window.fetch(url, opts);
    }
  };
})();
"""

PWA_MANIFEST_JSON: Dict[str, Any] = {
    "name": "Persona Stage · Method of Loci",
    "short_name": "Persona Stage",
    "description": "Mobile remote stage, 2.5D puppet, persona switcher, and Antigravity new chat launcher.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#0e0f12",
    "theme_color": "#0e0f12",
    "icons": [
        {
            "src": "/api/app-icon.png",
            "sizes": "512x512",
            "type": "image/png",
            "purpose": "any maskable",
        }
    ],
}


class _AuthRateLimiter:
    """In-memory sliding-window login failure limiter (defense against brute force)."""

    def __init__(self, *, max_failures: int = 10, window_seconds: float = 60.0) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = {}

    def _prune(self, key: str, now: float) -> Deque[float]:
        dq = self._hits.setdefault(key, deque())
        cutoff = now - self.window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()
        return dq

    def check_blocked(self, client_key: str) -> float:
        now = time.monotonic()
        with self._lock:
            for k in (client_key, "__global__"):
                dq = self._prune(k, now)
                if len(dq) >= self.max_failures:
                    return max(1.0, self.window_seconds - (now - dq[0]))
        return 0.0

    def record_failure(self, client_key: str) -> None:
        now = time.monotonic()
        with self._lock:
            for k in (client_key, "__global__"):
                dq = self._prune(k, now)
                dq.append(now)

    def clear_client(self, client_key: str) -> None:
        with self._lock:
            self._hits.pop(client_key, None)


def inject_sidecar_query(html: str, token: str, conversation_id: str = "") -> str:
    """Appends `?token=&conversationId=` onto root-relative HTML asset URLs (matches SidecarApp)."""
    if not token:
        return html
    suffix = f"token={urllib.parse.quote(token, safe='')}"
    if conversation_id:
        suffix += f"&conversationId={urllib.parse.quote(conversation_id, safe='')}"

    def _repl(match: re.Match[str]) -> str:
        attr, quote, path = match.group(1), match.group(2), match.group(3)
        if path.startswith("//"):
            return match.group(0)
        base, sep_hash, frag = path.partition("#")
        joiner = "&" if "?" in base else "?"
        rebuilt = f"{base}{joiner}{suffix}{sep_hash}{frag}"
        return f"{attr}={quote}{rebuilt}{quote}"

    return HTML_ATTR_RE.sub(_repl, html)


def load_host_preload_js(app_data_dir: Path) -> str:
    cand = app_data_dir / "lib" / "node_modules" / "sidecar_sdk" / "preload.js"
    try:
        if cand.is_file():
            content = cand.read_text(encoding="utf-8")
            if content.strip():
                return content
    except Exception:
        pass
    return PRELOAD_STUB_JS


class _CouncilStateCache:
    """Thread-safe `mtime_ns` cache for `data/council_state.json` with last-good fallback."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = Path(state_path)
        self._lock = threading.Lock()
        self._sig: Optional[Tuple[int, int]] = None
        self._last_good: Optional[Dict[str, Any]] = None

    @staticmethod
    def _idle_payload() -> Dict[str, Any]:
        return {
            "active": False,
            "status": "idle",
            "seq": 0,
            "session_id": "",
            "topic": "",
            "chair_id": "",
            "backend": "",
            "current_round": 0,
            "total_rounds": 0,
            "phase": "",
            "replay_file": "",
            "updated_at": 0.0,
            "finished_at": 0.0,
            "participants": [],
            "has_detail": False,
        }

    def _read_cached(self) -> Dict[str, Any]:
        with self._lock:
            try:
                st = self.state_path.stat()
            except FileNotFoundError:
                self._sig = None
                self._last_good = None
                return self._idle_payload()
            except OSError:
                return dict(self._last_good) if self._last_good is not None else self._idle_payload()

            sig = (int(st.st_mtime_ns), int(st.st_size))
            if sig == self._sig and self._last_good is not None:
                return self._last_good

            try:
                parsed = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    self._sig = sig
                    self._last_good = parsed
                    return parsed
            except Exception:
                # Transient write/parse error: preserve last-known-good state instead of flickering
                if self._last_good is not None:
                    return self._last_good
            return self._idle_payload()

    def get_detail_payload(self) -> Dict[str, Any]:
        raw = self._read_cached()
        if not raw or str(raw.get("status") or "idle") == "idle" and not raw.get("participants"):
            return self._idle_payload()
        parts_out = []
        for p in raw.get("participants") or []:
            if not isinstance(p, dict):
                continue
            parts_out.append(
                {
                    "id": str(p.get("id") or ""),
                    "display_name": str(p.get("display_name") or p.get("id") or ""),
                    "specialty": str(p.get("specialty") or ""),
                    "model": str(p.get("model") or "inherit"),
                    "effort": str(p.get("effort") or "auto"),
                    "mood": str(p.get("mood") or "default"),
                    "state": str(p.get("state") or ("thinking" if p.get("speaking") else "done")),
                    "error_reason": str(p.get("error_reason") or ""),
                    "round_id": int(p.get("round_id") or raw.get("current_round") or 0),
                    "seq": int(p.get("seq") or 0),
                    "duration_ms": int(p.get("duration_ms") or 0),
                    "speaking": bool(p.get("speaking")),
                    "latest_stance": str(p.get("latest_stance") or ""),
                    "latest_speech": str(p.get("latest_speech") or ""),
                    "updated_at": float(p.get("updated_at") or 0.0),
                }
            )
        consensus = raw.get("consensus") if isinstance(raw.get("consensus"), dict) else None
        return {
            "active": bool(raw.get("active")),
            "status": str(raw.get("status") or ("running" if raw.get("active") else "idle")),
            "seq": int(raw.get("seq") or 0),
            "session_id": str(raw.get("session_id") or ""),
            "topic": str(raw.get("topic") or ""),
            "chair_id": str(raw.get("chair_id") or ""),
            "backend": str(raw.get("backend") or ""),
            "current_round": int(raw.get("current_round") or 0),
            "total_rounds": int(raw.get("total_rounds") or 0),
            "phase": str(raw.get("phase") or ""),
            "replay_file": str(raw.get("replay_file") or ""),
            "started_at": float(raw.get("started_at") or 0.0),
            "updated_at": float(raw.get("updated_at") or 0.0),
            "finished_at": float(raw.get("finished_at") or 0.0),
            "participants": parts_out,
            "consensus": consensus,
            "error": str(raw.get("error") or ""),
            "has_detail": bool(parts_out or consensus),
        }

    def get_snapshot_payload(self) -> Dict[str, Any]:
        """Returns compact council payload for `/api/snapshot` (shrinks inactive speeches to protect ETag 304)."""
        raw = self._read_cached()
        is_active = bool(raw.get("active"))
        status = str(raw.get("status") or ("running" if is_active else "idle"))
        raw_parts = raw.get("participants") if isinstance(raw.get("participants"), list) else []
        if not is_active and status == "idle" and not raw_parts:
            return self._idle_payload()

        parts_out = []
        for p in raw_parts:
            if not isinstance(p, dict):
                continue
            item: Dict[str, Any] = {
                "id": str(p.get("id") or ""),
                "display_name": str(p.get("display_name") or p.get("id") or ""),
                "specialty": str(p.get("specialty") or ""),
                "model": str(p.get("model") or "inherit"),
                "effort": str(p.get("effort") or "auto"),
                "mood": str(p.get("mood") or "default"),
                "state": str(p.get("state") or ("thinking" if (is_active and p.get("speaking")) else "done")),
                "error_reason": str(p.get("error_reason") or "")[:200],
                "round_id": int(p.get("round_id") or raw.get("current_round") or 0),
                "seq": int(p.get("seq") or 0),
                "duration_ms": int(p.get("duration_ms") or 0),
                "speaking": bool(p.get("speaking")) if is_active else False,
                "latest_stance": str(p.get("latest_stance") or "")[:240],
                "updated_at": float(p.get("updated_at") or 0.0),
            }
            if is_active:
                item["latest_speech"] = str(p.get("latest_speech") or "")[:1200]
            parts_out.append(item)

        consensus = raw.get("consensus") if isinstance(raw.get("consensus"), dict) else None
        consensus_summary = str((consensus or {}).get("summary") or "")[:360] if consensus else ""
        return {
            "active": is_active,
            "status": status,
            "seq": int(raw.get("seq") or 0),
            "session_id": str(raw.get("session_id") or ""),
            "topic": str(raw.get("topic") or "")[:240],
            "chair_id": str(raw.get("chair_id") or ""),
            "backend": str(raw.get("backend") or ""),
            "current_round": int(raw.get("current_round") or 0),
            "total_rounds": int(raw.get("total_rounds") or 0),
            "phase": str(raw.get("phase") or ""),
            "replay_file": str(raw.get("replay_file") or ""),
            "updated_at": float(raw.get("updated_at") or 0.0),
            "finished_at": float(raw.get("finished_at") or 0.0),
            "participants": parts_out,
            "consensus_summary": consensus_summary,
            "error": str(raw.get("error") or "")[:240],
            "has_detail": bool(parts_out or consensus),
        }


class SidecarState:
    """Shared thread-safe runtime state for the Persona Stage sidecar server."""

    def __init__(
        self,
        *,
        personas_dir: Path | str = DEFAULT_PERSONAS_DIR,
        db_path: Path | str = DEFAULT_DB_PATH,
        addons_dir: Path | str = DEFAULT_ADDONS_DIR,
        app_data_dir: Optional[Path | str] = None,
        web_dir: Path = WEB_DIR,
        vendor_dir: Path = VENDOR_DIR,
        auth_token: Optional[str] = None,
        quota_client: Optional[FailClosedQuotaClient] = None,
        scanner: Optional[IncrementalTranscriptScanner] = None,
        conversations_client: Optional[ConversationServiceClient] = None,
        remote_store: Optional[RemoteGatewayStore] = None,
    ) -> None:
        self.personas_dir = Path(personas_dir)
        self.db_path = Path(db_path)
        self.addons_dir = Path(addons_dir)
        self.app_data_dir = resolve_app_data_dir(app_data_dir)
        self.web_dir = Path(web_dir)
        self.vendor_dir = Path(vendor_dir)

        if auth_token is None:
            auth_token = (
                os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN")
                or os.environ.get("ANTIGRAVITY_SIDECAR_AUTH_TOKEN")
                or os.environ.get("ANTIGRAVITY_SIDECAR_WEB_TOKEN")
                or ""
            ).strip()
        self.auth_token = auth_token

        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        self.engine = PersonaSyncEngine(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.addons_dir,
        )
        self.visuals = PersonaVisualResolver(self.store)
        self.moods = PersonaMoodStore(
            self.db_path.parent / "persona_mood.json",
            personas_dir=self.personas_dir,
        )
        self.council_cache = _CouncilStateCache(self.db_path.parent / "council_state.json")
        self.remote_store = remote_store or RemoteGatewayStore(self.db_path.parent / "remote_gateway.json")
        self.scanner = scanner or IncrementalTranscriptScanner(app_data_dir=self.app_data_dir)
        self.quota = quota_client or FailClosedQuotaClient()
        self.conversations = conversations_client or ConversationServiceClient()
        self.rate_limiter = _AuthRateLimiter()
        self._preload_cache: Optional[str] = None
        self._switch_lock = threading.Lock()
        self._remote_bound_host: str = ""
        self._remote_bound_port: int = 0
        self._remote_last_error: str = ""

    def get_preload_js(self) -> str:
        if self._preload_cache is None:
            self._preload_cache = load_host_preload_js(self.app_data_dir)
        return self._preload_cache

    def has_local_cubism_core(self) -> bool:
        return (self.vendor_dir / "live2dcubismcore.min.js").is_file()

    def build_snapshot(
        self,
        *,
        conversation_id: str = "",
        force_quota: bool = False,
        gateway_mode: str = "sidecar",
    ) -> Dict[str, Any]:
        cfg = self.store.load_config()
        default_id = str(cfg.get("default_persona") or "").strip()
        all_personas = self.store.list_all()
        ids = [p["id"] for p in all_personas]
        if default_id not in ids and ids:
            default_id = ids[0]

        persona_rows = []
        active_info: Optional[Dict[str, Any]] = None
        for rec in all_personas:
            pid = rec["id"]
            vis = self.visuals.describe_persona_visuals(pid)
            is_active = pid == default_id
            row = {
                "id": pid,
                "display_name": rec["display_name"],
                "description": rec.get("description") or "",
                "specialty": rec.get("specialty") or "",
                "council_model": rec.get("council_model") or "inherit",
                "council_effort": rec.get("council_effort") or "auto",
                "is_active": is_active,
                "mode": vis["mode"],
                "avatar_url": vis["avatar_url"],
                "has_live2d": vis["live2d"] is not None,
                "has_puppet": vis.get("puppet") is not None,
                "has_stage": bool(vis["stage"]),
                "visuals": vis,
            }
            persona_rows.append(row)
            if is_active:
                active_info = {
                    "id": pid,
                    "display_name": rec["display_name"],
                    "description": rec.get("description") or "",
                    "specialty": rec.get("specialty") or "",
                    "council_model": rec.get("council_model") or "inherit",
                    "council_effort": rec.get("council_effort") or "auto",
                    "visuals": vis,
                }

        telemetry = self.scanner.scan(conversation_id)
        quota = self.quota.fetch(force=force_quota)
        raw_all_moods = self.moods.get_all_moods()
        # Omit continuously ticking `age_seconds` so ETag 304 caching remains effective when mood is steady
        all_live_moods: Dict[str, Dict[str, Any]] = {}
        for pid in ids:
            m = raw_all_moods.get(pid)
            if isinstance(m, dict):
                all_live_moods[pid] = {
                    "active": bool(m.get("active")),
                    "persona_id": str(m.get("persona_id") or pid),
                    "mood": str(m.get("mood") or "default"),
                    "pose": str(m.get("pose") or ""),
                    "fx": m.get("fx"),
                    "source": str(m.get("source") or ""),
                    "updated_at": float(m.get("updated_at") or 0.0),
                    "expires_at": m.get("expires_at"),
                }
            else:
                all_live_moods[pid] = {
                    "active": False,
                    "persona_id": pid,
                    "mood": "default",
                    "pose": "",
                    "fx": None,
                    "source": "",
                    "updated_at": 0.0,
                    "expires_at": None,
                }
        live_mood = all_live_moods.get(
            default_id,
            {
                "active": False,
                "persona_id": default_id,
                "mood": "default",
                "pose": "",
                "fx": None,
                "source": "",
                "updated_at": 0.0,
                "expires_at": None,
            },
        )
        council_prefs = self.store.get_council_prefs()
        council_live = self.council_cache.get_snapshot_payload()
        rcfg = self.remote_store.load()
        slot_status = self._inspect_antigravity_slot()

        return {
            "ok": True,
            "active_persona": active_info,
            "personas": persona_rows,
            "mood": live_mood,
            "moods": all_live_moods,
            "council": {
                "prefs": council_prefs,
                "live": council_live,
            },
            "telemetry": telemetry,
            "quota": quota,
            "runtime": {
                "vendor_cubism_core": self.has_local_cubism_core(),
                "zero_hook": True,
                "reasoning_output": False,
                "visual_management": "studio",
                "gateway_mode": gateway_mode,
                "conversations_available": self.conversations.is_available(),
                "remote_allow_new_chat": bool(rcfg.get("allow_new_chat", True)),
                "default_model": str(rcfg.get("default_model") or "pro"),
                "default_project_id": str(rcfg.get("default_project_id") or ""),
                "antigravity_slot": slot_status,
                "remote_gateway": {
                    "enabled": bool(rcfg.get("enabled", False)),
                    "host": str(rcfg.get("host") or "127.0.0.1"),
                    "port": int(rcfg.get("port", 8766)),
                    "listening_host": self._remote_bound_host,
                    "listening_port": self._remote_bound_port,
                    "error": self._remote_last_error,
                },
            },
        }

    def _inspect_antigravity_slot(self) -> Dict[str, Any]:
        """Inspects whether the on-disk Antigravity `AGENTS.md` slot matches `default_persona`."""
        try:
            addon = self.engine.get_addon("antigravity")
            if addon is not None and hasattr(addon, "inspect_slot_status"):
                addon_cfg = dict(self.store.get_addon_config("antigravity"))
                st = addon.inspect_slot_status(self.store, addon_cfg)
                return {
                    "configured": bool(st.get("configured")),
                    "synced": bool(st.get("synced")),
                    "active_persona": str(st.get("active_persona") or ""),
                    "detected_persona": str(st.get("detected_persona") or ""),
                    "slot_plugin": str(st.get("slot_plugin") or "Persona-Studio"),
                    "mtime_ns": int(st.get("mtime_ns") or 0),
                }
        except Exception:
            pass
        return {
            "configured": False,
            "synced": False,
            "active_persona": "",
            "detected_persona": "",
            "slot_plugin": "Persona-Studio",
            "mtime_ns": 0,
        }

    def switch_persona(self, persona_id: str) -> Dict[str, Any]:
        with self._switch_lock:
            res = self.engine.switch_persona(persona_id)
            res["antigravity_slot"] = self._inspect_antigravity_slot()
            return res

    def update_council_prefs(
        self,
        *,
        enabled: Optional[bool] = None,
        personas: Optional[Sequence[str]] = None,
        rounds: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._switch_lock:
            prefs = self.store.set_council_prefs(
                enabled=enabled,
                personas=list(personas) if personas is not None else None,
                rounds=rounds,
            )
            return {"ok": True, "prefs": prefs}


def _make_handler(state: SidecarState, *, gateway_mode: str = "sidecar"):
    is_remote = gateway_mode == "remote"
    static_files: Dict[str, Tuple[str, str]] = {
        "/styles.css": ("styles.css", "text/css; charset=utf-8"),
        "/app.js": ("app.js", "application/javascript; charset=utf-8"),
        "/live2d_engine.js": ("live2d_engine.js", "application/javascript; charset=utf-8"),
        "/puppet_engine.js": ("puppet_engine.js", "application/javascript; charset=utf-8"),
    }

    class LociStageHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            # Keep stderr quiet in production sidecar runs unless debug is enabled
            if os.environ.get("LOCI_SIDECAR_DEBUG") == "1":
                super().log_message(format, *args)

        def _is_loopback_peer(self) -> bool:
            peer = str((self.client_address or ("", 0))[0]).strip()
            return peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _client_key(self) -> str:
            peer = str((self.client_address or ("127.0.0.1", 0))[0])
            if self._is_loopback_peer():
                cf_ip = str(self.headers.get("CF-Connecting-IP") or "").strip()
                if cf_ip:
                    return cf_ip[:64]
                xff = str(self.headers.get("X-Forwarded-For") or "").split(",", 1)[0].strip()
                if xff:
                    return xff[:64]
            return peer[:64]

        def _is_https_proxied(self) -> bool:
            if not self._is_loopback_peer():
                return False
            proto = str(self.headers.get("X-Forwarded-Proto") or "").strip().lower()
            cf_visitor = str(self.headers.get("CF-Visitor") or "").lower()
            return proto == "https" or '"scheme":"https"' in cf_visitor

        def _send_cors_headers(self) -> None:
            if is_remote:
                # Strict same-origin on remote gateway (no wildcard CORS)
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Frame-Options", "DENY")
                return
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Sidecar-Token, X-Sidecar-Background-Poll, X-Requested-With")

        def _send_bytes(
            self,
            payload: bytes,
            *,
            content_type: str,
            status: int = 200,
            cache_control: str = "no-store",
            etag: Optional[str] = None,
            extra_headers: Optional[Sequence[Tuple[str, str]]] = None,
        ) -> None:
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            if etag:
                self.send_header("ETag", etag)
            if extra_headers:
                for hk, hv in extra_headers:
                    self.send_header(hk, hv)
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def _send_json(
            self,
            data: Any,
            *,
            status: int = 200,
            cache_control: str = "no-store",
            extra_headers: Optional[Sequence[Tuple[str, str]]] = None,
        ) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                body,
                content_type="application/json; charset=utf-8",
                status=status,
                cache_control=cache_control,
                extra_headers=extra_headers,
            )

        def _serve_file(self, path: Path, *, cache_control: str = "private, max-age=120") -> None:
            try:
                st = path.stat()
                etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
                if self.headers.get("If-None-Match") == etag:
                    self._send_bytes(b"", content_type=guess_mime(path), status=304, cache_control=cache_control, etag=etag)
                    return
                data = path.read_bytes()
                self._send_bytes(data, content_type=guess_mime(path), status=200, cache_control=cache_control, etag=etag)
            except OSError:
                self._send_json({"error": "file_read_failed"}, status=404)

        def _extract_session_cookie(self) -> str:
            raw_cookie = str(self.headers.get("Cookie") or "")
            if not raw_cookie:
                return ""
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                return ""
            morsel = jar.get(SESSION_COOKIE_NAME)
            return str(morsel.value).strip() if morsel is not None else ""

        def _check_remote_auth(self) -> Tuple[bool, str]:
            """Validates remote gateway requests via Bearer/Header token or signed HttpOnly cookie."""
            auth_hdr = str(self.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                if state.remote_store.verify_token(auth_hdr[7:].strip()):
                    return True, "header"
            tok_hdr = str(self.headers.get("X-Sidecar-Token") or "").strip()
            if tok_hdr and state.remote_store.verify_token(tok_hdr):
                return True, "header"
            cookie_val = self._extract_session_cookie()
            if cookie_val and state.remote_store.verify_session_cookie(cookie_val):
                return True, "cookie"
            return False, ""

        def _validate_post_token(self, query: Dict[str, str]) -> Tuple[bool, int, str]:
            if is_remote:
                ok, method = self._check_remote_auth()
                if not ok:
                    return False, 401, "auth_required"
                if method == "cookie":
                    xr = str(self.headers.get("X-Requested-With") or "").strip().lower()
                    if xr != "loci-stage":
                        return False, 403, "csrf_header_required"
                return True, 200, ""
            if not state.auth_token:
                return True, 200, ""
            hdr = str(self.headers.get("X-Sidecar-Token") or "").strip()
            qtok = str(query.get("token") or "").strip()
            if hmac.compare_digest(hdr, state.auth_token) or hmac.compare_digest(qtok, state.auth_token):
                return True, 200, ""
            return False, 401, "unauthorized"

        def _read_json_body(self) -> Dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len else 0
            except ValueError:
                raise ValueError("invalid_content_length")
            if length < 0 or length > MAX_POST_BYTES:
                raise OverflowError("payload_too_large")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("json_object_required")
            return parsed

        def do_OPTIONS(self) -> None:  # noqa: N802
            if is_remote:
                self._send_bytes(b"", content_type="text/plain; charset=utf-8", status=HTTPStatus.METHOD_NOT_ALLOWED)
                return
            self._send_bytes(b"", content_type="text/plain; charset=utf-8", status=HTTPStatus.NO_CONTENT)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            pathname = parsed.path or "/"
            query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items() if v}

            if pathname == "/healthz":
                self._send_json({"ok": True, "sidecar": "loci-stage", "mode": gateway_mode})
                return

            if pathname == "/manifest.json":
                self._send_json(PWA_MANIFEST_JSON, cache_control="private, max-age=300")
                return

            if pathname == "/api/app-icon.png":
                icon_path = ROOT_DIR / "assets" / "icon.png"
                if not icon_path.is_file():
                    self._send_json({"error": "icon_not_found"}, status=404)
                    return
                self._serve_file(icon_path, cache_control="public, max-age=3600")
                return

            if pathname == "/preload.js":
                js = (REMOTE_PRELOAD_JS if is_remote else state.get_preload_js()).encode("utf-8")
                self._send_bytes(js, content_type="application/javascript; charset=utf-8", cache_control="no-cache")
                return

            if pathname in ("/", "/index.html"):
                idx_path = state.web_dir / "index.html"
                if not idx_path.is_file():
                    self._send_json({"error": "index_missing"}, status=500)
                    return
                html = idx_path.read_text(encoding="utf-8")
                if not is_remote:
                    req_tok = str(query.get("token") or self.headers.get("X-Sidecar-Token") or "").strip()
                    conv_id = str(query.get("conversationId") or "").strip()
                    if req_tok:
                        html = inject_sidecar_query(html, req_tok, conv_id)
                self._send_bytes(html.encode("utf-8"), content_type="text/html; charset=utf-8", cache_control="no-store")
                return

            if pathname in static_files:
                fname, ctype = static_files[pathname]
                fpath = state.web_dir / fname
                if not fpath.is_file():
                    self._send_json({"error": "asset_not_found"}, status=404)
                    return
                self._send_bytes(fpath.read_bytes(), content_type=ctype, cache_control="no-cache")
                return

            if pathname == "/api/auth/status":
                if not is_remote:
                    self._send_json({"authenticated": True, "remote": False})
                    return
                authed, method = self._check_remote_auth()
                self._send_json({"authenticated": authed, "remote": True, "method": method})
                return

            # Enforce authentication on ALL private API and media/vendor routes in remote gateway mode
            if is_remote:
                authed, _ = self._check_remote_auth()
                if not authed:
                    self._send_json({"error": "auth_required", "remote": True}, status=401)
                    return

            if pathname.startswith("/vendor/"):
                rel = urllib.parse.unquote(pathname[len("/vendor/"):])
                vpath = _safe_child_path(state.vendor_dir, rel)
                if vpath is None:
                    self._send_json({"error": "vendor_not_found"}, status=404)
                    return
                self._serve_file(vpath, cache_control="private, max-age=3600")
                return

            if pathname == "/api/snapshot":
                conv_id = str(query.get("conversationId") or query.get("conversation_id") or "").strip()
                force_quota = str(query.get("forceQuota") or "").lower() in ("1", "true")
                snap = state.build_snapshot(
                    conversation_id=conv_id,
                    force_quota=force_quota,
                    gateway_mode=gateway_mode,
                )
                body = json.dumps(snap, ensure_ascii=False).encode("utf-8")
                etag = f'W/"{hashlib.sha256(body).hexdigest()[:20]}"'
                if self.headers.get("If-None-Match") == etag and not force_quota:
                    self._send_bytes(b"", content_type="application/json; charset=utf-8", status=304, etag=etag)
                    return
                self._send_bytes(body, content_type="application/json; charset=utf-8", status=200, etag=etag)
                return

            if pathname == "/api/council/detail":
                detail = state.council_cache.get_detail_payload()
                self._send_json({"ok": True, "live": detail}, status=200)
                return

            if pathname == "/api/conversations":
                rcfg = state.remote_store.load()
                data = state.conversations.list_conversations(page_size=40, include_archived=False)
                aliases = dict(rcfg.get("project_aliases") or {})
                default_proj = str(rcfg.get("default_project_id") or "")

                # Merge human-readable aliases + recent session titles for every project UUID
                proj_items_by_id: Dict[str, Dict[str, Any]] = {}
                for pitem in data.get("project_items") or []:
                    pid = str(pitem.get("id") or "")
                    if not pid:
                        continue
                    alias = aliases.get(pid, "")
                    sample = str(pitem.get("sample_title") or "").strip()
                    cnt = int(pitem.get("conversation_count") or 0)
                    short_id = pid[:8]
                    if alias:
                        label = f"{alias} · {short_id}"
                    elif sample:
                        trim_sample = sample if len(sample) <= 28 else (sample[:27] + "…")
                        extra = f" 외 {cnt - 1}건" if cnt > 1 else ""
                        label = f"최근: {trim_sample}{extra} · {short_id}"
                    else:
                        label = f"프로젝트 {short_id}"
                    proj_items_by_id[pid] = {
                        "id": pid,
                        "alias": alias,
                        "label": label,
                        "sample_title": sample,
                        "conversation_count": cnt,
                    }

                # Ensure default_project_id and manually aliased projects also appear even if older
                for extra_pid in [default_proj, *aliases.keys()]:
                    if extra_pid and extra_pid != "outside-of-project" and extra_pid not in proj_items_by_id:
                        alias = aliases.get(extra_pid, "")
                        short_id = extra_pid[:8]
                        proj_items_by_id[extra_pid] = {
                            "id": extra_pid,
                            "alias": alias,
                            "label": f"{alias} · {short_id}" if alias else f"프로젝트 {short_id}",
                            "sample_title": "",
                            "conversation_count": 0,
                        }

                quota_info = state.quota.fetch(force=False)
                models = list(quota_info.get("models") or [])

                data["project_items"] = list(proj_items_by_id.values())
                data["project_aliases"] = aliases
                data["models"] = models
                data["allow_new_chat"] = True if not is_remote else bool(rcfg.get("allow_new_chat", True))
                data["default_model"] = str(rcfg.get("default_model") or "pro")
                data["default_project_id"] = default_proj
                self._send_json(data, status=200)
                return

            if pathname.startswith("/api/media/avatar/"):
                pid = urllib.parse.unquote(pathname[len("/api/media/avatar/"):]).strip("/")
                av = state.store.get_avatar_path(pid)
                if av is None:
                    self._send_json({"error": "avatar_not_found"}, status=404)
                    return
                self._serve_file(av, cache_control="private, max-age=60")
                return

            if pathname.startswith("/api/media/stage/"):
                tail = pathname[len("/api/media/stage/"):].strip("/")
                parts = tail.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"error": "invalid_stage_route"}, status=400)
                    return
                pid = urllib.parse.unquote(parts[0])
                st_name = urllib.parse.unquote(parts[1]).lower()
                st_path = state.visuals.resolve_stage_map(pid).get(st_name)
                if st_path is None:
                    self._send_json({"error": "stage_not_found"}, status=404)
                    return
                self._serve_file(st_path, cache_control="private, max-age=120")
                return

            if pathname.startswith("/api/live2d/"):
                tail = pathname[len("/api/live2d/"):].lstrip("/")
                parts = tail.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"error": "invalid_live2d_route"}, status=400)
                    return
                pid = urllib.parse.unquote(parts[0])
                rel = urllib.parse.unquote(parts[1])
                asset = state.visuals.resolve_live2d_asset(pid, rel)
                if asset is None:
                    self._send_json({"error": "live2d_asset_not_found"}, status=404)
                    return
                self._serve_file(asset, cache_control="private, max-age=600")
                return

            if pathname.startswith("/api/puppet/"):
                tail = pathname[len("/api/puppet/"):].lstrip("/")
                parts = tail.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"error": "invalid_puppet_route"}, status=400)
                    return
                pid = urllib.parse.unquote(parts[0])
                rel = urllib.parse.unquote(parts[1])
                asset = state.visuals.resolve_puppet_asset(pid, rel)
                if asset is None:
                    self._send_json({"error": "puppet_asset_not_found"}, status=404)
                    return
                self._serve_file(asset, cache_control="no-cache")
                return

            self._send_json({"error": "not_found"}, status=404)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            pathname = parsed.path or "/"
            query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items() if v}

            try:
                body = self._read_json_body()
            except OverflowError:
                self._send_json({"error": "payload_too_large"}, status=413)
                return
            except Exception as exc:
                self._send_json({"error": f"bad_request: {exc}"}, status=400)
                return

            # Remote token login / logout endpoints (handled before general auth gate)
            if pathname == "/api/auth/login":
                if not is_remote:
                    self._send_json({"ok": True, "remote": False})
                    return
                ckey = self._client_key()
                retry_after = state.rate_limiter.check_blocked(ckey)
                if retry_after > 0:
                    self._send_json(
                        {"error": "rate_limited", "retry_after": int(round(retry_after))},
                        status=429,
                        extra_headers=[("Retry-After", str(int(round(retry_after))))],
                    )
                    return
                cand = str(body.get("token") or "").strip()
                if not state.remote_store.verify_token(cand):
                    state.rate_limiter.record_failure(ckey)
                    self._send_json({"error": "invalid_token"}, status=401)
                    return
                state.rate_limiter.clear_client(ckey)
                cookie_val = derive_session_cookie(state.remote_store.load().get("token") or "")
                sec = "; Secure" if self._is_https_proxied() else ""
                cookie_hdr = f"{SESSION_COOKIE_NAME}={cookie_val}; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000{sec}"
                self._send_json(
                    {"ok": True, "authenticated": True, "remote": True},
                    status=200,
                    extra_headers=[("Set-Cookie", cookie_hdr)],
                )
                return

            if pathname == "/api/auth/logout":
                sec = "; Secure" if self._is_https_proxied() else ""
                cookie_hdr = f"{SESSION_COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0{sec}"
                self._send_json(
                    {"ok": True, "authenticated": False},
                    status=200,
                    extra_headers=[("Set-Cookie", cookie_hdr)],
                )
                return

            auth_ok, auth_status, auth_err = self._validate_post_token(query)
            if not auth_ok:
                self._send_json({"error": auth_err, "remote": is_remote}, status=auth_status)
                return

            if pathname == "/api/switch":
                pid = str(body.get("persona_id") or "").strip()
                if not pid:
                    self._send_json({"error": "missing_persona_id"}, status=400)
                    return
                try:
                    res = state.switch_persona(pid)
                    self._send_json(res, status=200)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)
                return

            if pathname == "/api/mood":
                try:
                    cfg = state.store.load_config()
                    active_id = str(body.get("persona_id") or cfg.get("default_persona") or "").strip()
                    if not active_id:
                        self._send_json({"error": "no_active_persona"}, status=400)
                        return
                    if bool(body.get("clear", False)):
                        res = state.moods.clear_mood(active_id)
                    else:
                        res = state.moods.set_mood(
                            active_id,
                            str(body.get("mood") or "default"),
                            pose=body.get("pose"),
                            fx=body.get("fx"),
                            ttl_seconds=body.get("ttl"),
                            source="remote" if is_remote else "stage",
                        )
                    self._send_json(res, status=200)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)
                return

            if pathname == "/api/council/prefs":
                try:
                    raw_enabled = body.get("enabled") if "enabled" in body else None
                    if raw_enabled is not None and not isinstance(raw_enabled, bool):
                        raise ValueError("enabled must be a boolean")
                    raw_personas = body.get("personas") if "personas" in body else None
                    parsed_personas: Optional[list[str]] = None
                    if raw_personas is not None:
                        if isinstance(raw_personas, list):
                            parsed_personas = [str(x).strip() for x in raw_personas if str(x).strip()]
                        elif isinstance(raw_personas, str):
                            parsed_personas = [x.strip() for x in raw_personas.split(",") if x.strip()]
                        else:
                            raise ValueError("personas must be a list of persona IDs")
                    raw_rounds = body.get("rounds") if "rounds" in body else None
                    parsed_rounds: Optional[int] = None
                    if raw_rounds is not None:
                        try:
                            parsed_rounds = int(raw_rounds)
                        except (TypeError, ValueError) as exc:
                            raise ValueError("rounds must be an integer between 1 and 3") from exc
                    res = state.update_council_prefs(
                        enabled=raw_enabled,
                        personas=parsed_personas,
                        rounds=parsed_rounds,
                    )
                    self._send_json(res, status=200)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)
                return

            if pathname == "/api/projects/alias":
                try:
                    pid = str(body.get("project_id") or "").strip()
                    alias = str(body.get("alias") or "").strip()
                    res = state.remote_store.set_project_alias(pid, alias)
                    self._send_json(res, status=200)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)
                return

            if pathname == "/api/conversations/create":
                rcfg = state.remote_store.load()
                if is_remote and not bool(rcfg.get("allow_new_chat", True)):
                    self._send_json({"error": "new_chat_disabled"}, status=403)
                    return
                if not state.conversations.is_available():
                    self._send_json({"error": "ls_env_unavailable"}, status=503)
                    return
                try:
                    switched_persona = None
                    req_persona = str(body.get("persona_id") or "").strip()
                    if req_persona:
                        cur_default = str(state.store.load_config().get("default_persona") or "").strip()
                        if slugify_persona_id(req_persona) != slugify_persona_id(cur_default):
                            sw = state.switch_persona(req_persona)
                            switched_persona = sw.get("switched_to")

                    conv = state.conversations.create_conversation(
                        title=str(body.get("title") or ""),
                        prompt=str(body.get("prompt") or ""),
                        model=str(body.get("model") or rcfg.get("default_model") or "pro"),
                        project_id=str(body.get("project_id") if "project_id" in body else rcfg.get("default_project_id") or ""),
                        tags=body.get("tags") if isinstance(body.get("tags"), list) else None,
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "switched_persona": switched_persona,
                            "conversation": conv,
                        },
                        status=200,
                    )
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=502)
                return

            self._send_json({"error": "not_found"}, status=404)

    return LociStageHandler


class LociStageHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LociStageHTTPServerV6(LociStageHTTPServer):
    address_family = socket.AF_INET6


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    state: Optional[SidecarState] = None,
    gateway_mode: str = "sidecar",
) -> Tuple[LociStageHTTPServer, SidecarState]:
    st = state or SidecarState()
    srv_cls = LociStageHTTPServerV6 if ":" in str(host) else LociStageHTTPServer
    srv = srv_cls((host, port), _make_handler(st, gateway_mode=gateway_mode))
    return srv, st


class RemoteGatewayManager:
    """Watches `data/remote_gateway.json` and hot-starts/rebinds/stops the fixed-port remote listener."""

    def __init__(self, state: SidecarState, *, poll_interval: float = 2.0) -> None:
        self.state = state
        self.poll_interval = poll_interval
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._server: Optional[LociStageHTTPServer] = None
        self._srv_thread: Optional[threading.Thread] = None
        self._active_key: Tuple[bool, str, int] = (False, "", 0)

    def _stop_listener(self) -> None:
        srv = self._server
        self._server = None
        self._active_key = (False, "", 0)
        self.state._remote_bound_host = ""
        self.state._remote_bound_port = 0
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass

    def reconcile_once(self) -> None:
        cfg = self.state.remote_store.load()
        want_enabled = bool(cfg.get("enabled", False)) and bool(cfg.get("token"))
        want_host = str(cfg.get("host") or "127.0.0.1").strip() or "127.0.0.1"
        want_port = int(cfg.get("port", 8766))
        desired = (want_enabled, want_host if want_enabled else "", want_port if want_enabled else 0)
        if desired == self._active_key and (not want_enabled or self._server is not None):
            return

        self._stop_listener()
        self.state._remote_last_error = ""
        if not want_enabled:
            return

        try:
            srv, _ = create_server(
                host=want_host,
                port=want_port,
                state=self.state,
                gateway_mode="remote",
            )
        except OSError as exc:
            self.state._remote_last_error = f"bind_{want_host}:{want_port}_failed: {exc}"
            sys.stderr.write(f"[loci-stage] remote gateway failed to bind {want_host}:{want_port}: {exc}\n")
            sys.stderr.flush()
            return

        self._server = srv
        bound_host = str(srv.server_address[0])
        bound_port = int(srv.server_address[1])
        self._active_key = (True, want_host, want_port)
        self.state._remote_bound_host = bound_host
        self.state._remote_bound_port = bound_port
        self._srv_thread = threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": 0.25},
            name=f"loci-remote-{bound_port}",
            daemon=True,
        )
        self._srv_thread.start()
        url_host = f"[{bound_host}]" if ":" in bound_host else bound_host
        sys.stderr.write(f"[loci-stage] remote gateway listening on http://{url_host}:{bound_port}\n")
        sys.stderr.flush()

    def start(self) -> None:
        self.reconcile_once()

        def _loop() -> None:
            while not self._stop_evt.wait(self.poll_interval):
                try:
                    self.reconcile_once()
                except Exception:
                    pass

        self._thread = threading.Thread(target=_loop, name="loci-remote-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._stop_listener()


def main(argv: Optional[Sequence[str]] = None) -> int:
    env_port_raw = os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "").strip()
    default_port = int(env_port_raw) if env_port_raw.isdigit() else 8765

    parser = argparse.ArgumentParser(prog="loci-stage-sidecar")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--personas-dir", default=str(DEFAULT_PERSONAS_DIR))
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--addons-dir", default=str(DEFAULT_ADDONS_DIR))
    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])

    state = SidecarState(
        personas_dir=args.personas_dir,
        db_path=args.db,
        addons_dir=args.addons_dir,
    )
    server, _ = create_server(host=args.host, port=args.port, state=state, gateway_mode="sidecar")
    remote_mgr = RemoteGatewayManager(state)
    remote_mgr.start()

    def _shutdown(*_args: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except Exception:
                pass

    bound_port = server.server_address[1]
    sys.stderr.write(f"[loci-stage] listening on http://{args.host}:{bound_port}\n")
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        remote_mgr.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
