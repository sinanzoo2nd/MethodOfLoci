"""Method of Loci — App-Neutral Persona Stage & Local HTTP Hub Server (`loci-stage`).

Pure Python 3 standard library (`http.server`, `urllib`, `json`, `pathlib`).
Delegates host-specific telemetry, quota, conversations, slot inspection, preload script,
and host runtime environment resolution to an injected `StageHostProvider`.
- Option B precedence: explicit CLI args > host runtime env > neutral `LOCI_STAGE_*` env > defaults
- Serves `/preload.js` from host provider (with standalone fallback stub)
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
import select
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
from typing import Any, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

SIDECAR_DIR = Path(__file__).resolve().parent
WEB_DIR = SIDECAR_DIR / "web"
VENDOR_DIR = SIDECAR_DIR / "vendor"

_ENV_ROOT = os.environ.get("LOCI_ROOT_DIR", "").strip()
ROOT_DIR = Path(_ENV_ROOT).resolve() if _ENV_ROOT else SIDECAR_DIR.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import (
    __version__ as LOCI_VERSION,
    DEFAULT_ADDONS_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_LOCAL_HUB_HOST,
    DEFAULT_LOCAL_HUB_PORT,
    DEFAULT_PERSONAS_DIR,
    LocalHubConfigStore,
    MAX_CASUAL_MAX_SPEAKERS,
    MAX_CASUAL_PARTICIPANTS,
    MAX_COUNCIL_PARTICIPANTS,
    NullStageHostProvider,
    PersonaMoodStore,
    PersonaStore,
    PersonaSyncEngine,
    REMOTE_DEFAULT_SCOPES,
    RemoteGatewayStore,
    SCOPE_PERSONA_MODEL,
    SCOPE_STAGE_READ,
    SESSION_COOKIE_NAME,
    StageHostProvider,
    VALID_COUNCIL_EFFORTS,
    VALID_COUNCIL_TIERS,
    authorize_route,
    constant_time_token_equals,
    derive_rate_limit_key,
    derive_session_cookie,
    discover_available_models,
    has_proxy_headers,
    is_trusted_proxy,
    load_cached_model_catalog,
    mask_hub_token,
    max_participants_for_mode,
    resolve_addon_stage_host,
    slugify_persona_id,
)
from sidecars.loci_stage.assets_resolver import (
    PersonaVisualResolver,
    _safe_child_path,
    guess_mime,
)
from sidecars.loci_stage.bridge import HostBridgeRegistry, OutboundHostBridgeClient
from sidecars.loci_stage.hub_router import ADGUARD_WFP_HINT, HUB_API_VERSION, HubRouter
from sidecars.loci_stage.sse import (
    SSEEventBus,
    format_sse_frame,
    parse_sse_keepalive_sec,
    parse_sse_max_clients,
)

MAX_POST_BYTES = 1024 * 1024  # 1 MiB
MODEL_CATALOG_TTL_SEC = 600.0  # 10 min read cache TTL
MODEL_CATALOG_FORCE_COOLDOWN_SEC = 60.0  # 60s server-wide cooldown on force refresh
HTML_ATTR_RE = re.compile(r'\b(href|src)=(["\'])(/[^"\'\s>]*)\2')

PRELOAD_STUB_JS = """// Standalone fallback stub when host preload.js is absent.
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
    "description": "Mobile remote stage, 2.5D puppet, persona switcher, and host conversation launcher.",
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


def _is_socket_disconnected(sock: Any) -> bool:
    """Non-blocking check detecting client FIN/RST half-close on idle SSE sockets."""
    try:
        readable, _, errored = select.select([sock], [], [sock], 0.0)
        if errored:
            return True
        if not readable:
            return False
        data = sock.recv(1, socket.MSG_PEEK)
        return data == b""
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True


def _parse_valid_port(raw: Any) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or not text.isdigit():
        return None
    val = int(text)
    if 1 <= val <= 65535:
        return val
    return None


def resolve_stage_runtime_config(
    env: Optional[Mapping[str, str]] = None,
    *,
    cli_port: Optional[int] = None,
    cli_token: Optional[str] = None,
    host_runtime: Optional[Mapping[str, Any]] = None,
    default_port: int = DEFAULT_LOCAL_HUB_PORT,
) -> Dict[str, Any]:
    """Resolves Stage port and UI auth token using Option B precedence.

    Precedence:
      1. Explicit CLI arguments (`--port`, `--ui-token`)
      2. Host runtime-injected environment variables (resolved by `StageHostProvider`)
      3. Neutral environment variables (`LOCI_STAGE_PORT`, `LOCI_STAGE_UI_TOKEN`)
      4. Built-in defaults (`default_port`, `""`)

    Prevents host/neutral split-brain: when a host runtime session is active (either
    host port or host token is injected), neutral env vars are not mixed across the
    sibling key unless explicitly overridden via CLI flags.
    """
    env_map: Mapping[str, str] = env if env is not None else os.environ
    hmap: Mapping[str, Any] = host_runtime if isinstance(host_runtime, Mapping) else {}
    warnings_out: List[str] = []

    raw_host_port = str(hmap.get("port") or "").strip()
    host_port_key = str(hmap.get("port_env_key") or "host_env:port").strip()
    host_port = _parse_valid_port(raw_host_port)
    if raw_host_port and host_port is None:
        warnings_out.append(f"invalid host port value in {host_port_key}; ignoring")

    host_token = str(hmap.get("auth_token") or "").strip()
    host_token_key = str(hmap.get("token_env_key") or "host_env:token").strip()
    host_session = bool(hmap.get("host_session")) or (host_port is not None) or bool(host_token)

    raw_neutral_port = str(env_map.get("LOCI_STAGE_PORT") or "").strip()
    neutral_port = _parse_valid_port(raw_neutral_port)
    if raw_neutral_port and neutral_port is None:
        warnings_out.append("invalid port value in LOCI_STAGE_PORT; ignoring")

    neutral_token = str(env_map.get("LOCI_STAGE_UI_TOKEN") or "").strip()

    # 1. Port resolution
    cli_port_valid = _parse_valid_port(cli_port)
    if cli_port is not None and cli_port_valid is None:
        warnings_out.append("invalid CLI --port value; ignoring")

    if cli_port_valid is not None:
        final_port = cli_port_valid
        port_source = "cli"
    elif host_port is not None:
        final_port = host_port
        port_source = f"host:{host_port_key}"
        if neutral_port is not None and neutral_port != host_port:
            warnings_out.append(
                f"port conflict: using {host_port_key}={host_port} over LOCI_STAGE_PORT={neutral_port}"
            )
    elif host_session:
        final_port = int(default_port)
        port_source = "default"
        if neutral_port is not None:
            warnings_out.append(
                f"host session active: ignoring LOCI_STAGE_PORT={neutral_port} to prevent split-brain"
            )
    elif neutral_port is not None:
        final_port = neutral_port
        port_source = "env:LOCI_STAGE_PORT"
    else:
        final_port = int(default_port)
        port_source = "default"

    # 2. UI auth token resolution
    cli_tok_clean = str(cli_token or "").strip() if cli_token is not None else ""
    if cli_token is not None:
        final_token = cli_tok_clean
        token_source = "cli"
    elif host_token:
        final_token = host_token
        token_source = f"host:{host_token_key}"
        if neutral_token and neutral_token != host_token:
            warnings_out.append(
                f"token conflict: using {host_token_key} ({mask_hub_token(host_token)}) "
                f"over LOCI_STAGE_UI_TOKEN ({mask_hub_token(neutral_token)})"
            )
    elif host_session:
        final_token = ""
        token_source = "host:empty"
        if neutral_token:
            warnings_out.append(
                f"host session active: ignoring LOCI_STAGE_UI_TOKEN ({mask_hub_token(neutral_token)}) "
                "to prevent split-brain"
            )
    elif neutral_token:
        final_token = neutral_token
        token_source = "env:LOCI_STAGE_UI_TOKEN"
    else:
        final_token = ""
        token_source = "default"

    return {
        "port": final_port,
        "port_source": port_source,
        "auth_token": final_token,
        "token_source": token_source,
        "host_session": host_session,
        "warnings": warnings_out,
    }


class _AuthRateLimiter:
    """In-memory sliding-window login failure limiter with proxy Self-DoS isolation."""

    def __init__(
        self,
        *,
        max_failures: int = 10,
        max_peer_failures: int = 50,
        max_global_failures: int = 100,
        window_seconds: float = 60.0,
    ) -> None:
        self.max_failures = max_failures
        self.max_peer_failures = max_peer_failures
        self.max_global_failures = max_global_failures
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = {}

    def _prune(self, key: str, now: float) -> Deque[float]:
        dq = self._hits.setdefault(key, deque())
        cutoff = now - self.window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()
        return dq

    def check_blocked(self, client_key: str, *, peer_key: str = "") -> float:
        now = time.monotonic()
        checks: List[Tuple[str, int]] = [(client_key, self.max_failures)]
        if peer_key and peer_key != client_key:
            checks.append((peer_key, self.max_peer_failures))
        checks.append(("__global__", self.max_global_failures))
        with self._lock:
            for k, cap in checks:
                dq = self._prune(k, now)
                if len(dq) >= cap:
                    return max(1.0, self.window_seconds - (now - dq[0]))
        return 0.0

    def record_failure(self, client_key: str, *, peer_key: str = "") -> None:
        now = time.monotonic()
        keys = [client_key, "__global__"]
        if peer_key and peer_key != client_key:
            keys.append(peer_key)
        with self._lock:
            for k in keys:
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
            "mode": "council",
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
            "escalate_suggested": False,
            "casual_metrics": None,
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
                    "spoke": bool(p.get("spoke", bool(p.get("latest_speech")))),
                    "reply_to": str(p.get("reply_to") or ""),
                    "escalate": bool(p.get("escalate")),
                    "char_count": int(p.get("char_count") or 0),
                    "over_limit": bool(p.get("over_limit")),
                    "latest_stance": str(p.get("latest_stance") or ""),
                    "latest_speech": str(p.get("latest_speech") or ""),
                    "updated_at": float(p.get("updated_at") or 0.0),
                }
            )
        consensus = raw.get("consensus") if isinstance(raw.get("consensus"), dict) else None
        casual_metrics = raw.get("casual_metrics") if isinstance(raw.get("casual_metrics"), dict) else None
        raw_mode = str(raw.get("mode") or "council").strip().lower()
        mode_val = "casual" if raw_mode == "casual" else "council"
        return {
            "active": bool(raw.get("active")),
            "status": str(raw.get("status") or ("running" if raw.get("active") else "idle")),
            "mode": mode_val,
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
            "escalate_suggested": bool(raw.get("escalate_suggested")),
            "casual_metrics": casual_metrics,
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
                "spoke": bool(p.get("spoke", bool(p.get("latest_speech")))),
                "reply_to": str(p.get("reply_to") or "")[:64],
                "escalate": bool(p.get("escalate")),
                "char_count": int(p.get("char_count") or 0),
                "over_limit": bool(p.get("over_limit")),
                "latest_stance": str(p.get("latest_stance") or "")[:240],
                "updated_at": float(p.get("updated_at") or 0.0),
            }
            if is_active:
                item["latest_speech"] = str(p.get("latest_speech") or "")[:1200]
            parts_out.append(item)

        consensus = raw.get("consensus") if isinstance(raw.get("consensus"), dict) else None
        consensus_summary = str((consensus or {}).get("summary") or "")[:360] if consensus else ""
        casual_metrics = raw.get("casual_metrics") if isinstance(raw.get("casual_metrics"), dict) else None
        raw_mode = str(raw.get("mode") or "council").strip().lower()
        mode_val = "casual" if raw_mode == "casual" else "council"
        return {
            "active": is_active,
            "status": status,
            "mode": mode_val,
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
            "escalate_suggested": bool(raw.get("escalate_suggested")),
            "casual_metrics": casual_metrics,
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
        host_provider: Optional[StageHostProvider] = None,
        quota_client: Optional[Any] = None,
        scanner: Optional[Any] = None,
        conversations_client: Optional[Any] = None,
        remote_store: Optional[RemoteGatewayStore] = None,
        hub_auth_store: Optional[LocalHubConfigStore] = None,
        hub_router: Optional[HubRouter] = None,
        bridge_registry: Optional[HostBridgeRegistry] = None,
        sse_bus: Optional[SSEEventBus] = None,
        remote_scopes: Optional[Sequence[str]] = None,
        host_id: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        cli_port: Optional[int] = None,
        allow_unauth_local: Optional[bool] = None,
    ) -> None:
        self.personas_dir = Path(personas_dir)
        self.db_path = Path(db_path)
        self.addons_dir = Path(addons_dir)
        self.web_dir = Path(web_dir)
        self.vendor_dir = Path(vendor_dir)

        env_map: Mapping[str, str] = env if env is not None else os.environ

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
        self.hub_auth = hub_auth_store or LocalHubConfigStore(self.db_path.parent / "local_hub.json")
        self.bridge_registry: Optional[HostBridgeRegistry] = bridge_registry
        self.sse_bus: SSEEventBus = sse_bus or SSEEventBus(
            keepalive_sec=parse_sse_keepalive_sec(env_map),
            max_clients=parse_sse_max_clients(env_map),
        )
        if self.bridge_registry is not None and getattr(self.bridge_registry, "_on_change", None) is None:
            self.bridge_registry._on_change = lambda info: self.publish_snapshot_event(
                str((info or {}).get("reason") or "bridge_change")
            )
        self.hub_router = hub_router or HubRouter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            mood_store=self.moods,
            auth_store=self.hub_auth,
            bridge_registry=self.bridge_registry,
        )
        self._local_bound_host: str = DEFAULT_LOCAL_HUB_HOST
        self._local_bound_port: int = 0
        self._hub_bound_host: str = DEFAULT_LOCAL_HUB_HOST
        self._hub_bound_port: int = 0
        self._hub_role: str = "inactive"
        self._hub_last_error: str = ""

        if host_provider is not None:
            self.host_provider: StageHostProvider = host_provider
        else:
            requested_host = (
                str(host_id).strip().lower()
                if host_id is not None and str(host_id).strip()
                else str(env_map.get("LOCI_STAGE_HOST") or "").strip().lower()
            )
            if requested_host in ("neutral", "none", "standalone"):
                self.host_provider = NullStageHostProvider()
            else:
                host_kwargs: Dict[str, Any] = {
                    "app_data_dir": app_data_dir,
                    "scanner": scanner,
                    "quota_client": quota_client,
                    "conversations_client": conversations_client,
                    "store": self.store,
                }
                preferred_host: Optional[str] = requested_host or None
                resolved_host = resolve_addon_stage_host(
                    self.addons_dir,
                    preferred_id=preferred_host,
                    **host_kwargs,
                )
                if resolved_host is None and self.addons_dir.resolve() != DEFAULT_ADDONS_DIR.resolve():
                    resolved_host = resolve_addon_stage_host(
                        DEFAULT_ADDONS_DIR,
                        preferred_id=preferred_host,
                        **host_kwargs,
                    )
                self.host_provider = resolved_host if resolved_host is not None else NullStageHostProvider()

        host_runtime: Dict[str, Any] = {}
        env_resolver = getattr(self.host_provider, "resolve_runtime_env", None)
        if callable(env_resolver):
            try:
                res_env = env_resolver(env_map)
                if isinstance(res_env, Mapping):
                    host_runtime = dict(res_env)
            except Exception:
                host_runtime = {}

        resolved_cfg = resolve_stage_runtime_config(
            env_map,
            cli_port=cli_port,
            cli_token=auth_token,
            host_runtime=host_runtime,
            default_port=DEFAULT_LOCAL_HUB_PORT,
        )
        self.auth_token: str = str(resolved_cfg["auth_token"])
        self.resolved_port: int = int(resolved_cfg["port"])
        self.port_source: str = str(resolved_cfg["port_source"])
        self.token_source: str = str(resolved_cfg["token_source"])
        self.host_session_active: bool = bool(resolved_cfg["host_session"])
        if allow_unauth_local is not None:
            self.allow_unauth_local: bool = bool(allow_unauth_local)
        else:
            raw_allow = str(env_map.get("LOCI_STAGE_ALLOW_UNAUTH") or "").strip().lower()
            self.allow_unauth_local = raw_allow in ("1", "true", "yes", "on")
        self.config_warnings: List[str] = list(resolved_cfg["warnings"])
        for warn_msg in self.config_warnings:
            try:
                sys.stderr.write(f"[loci-stage] warning: {warn_msg}\n")
                sys.stderr.flush()
            except Exception:
                pass

        self.app_data_dir = getattr(self.host_provider, "app_data_dir", None) or (
            Path(app_data_dir) if app_data_dir else None
        )
        self.scanner = getattr(self.host_provider, "scanner", None)
        self.quota = getattr(self.host_provider, "quota", None)
        self.conversations = getattr(self.host_provider, "conversations", None)
        self.rate_limiter = _AuthRateLimiter()
        self.remote_scopes: Tuple[str, ...] = (
            tuple(str(s).strip() for s in remote_scopes if str(s).strip())
            if remote_scopes is not None
            else tuple(REMOTE_DEFAULT_SCOPES)
        )
        self._model_catalog_lock = threading.Lock()
        self._model_catalog_refreshing = False
        self._model_catalog_last_force_at = 0.0
        self._preload_cache: Optional[str] = None
        self._switch_lock = threading.Lock()
        self._remote_bound_host: str = ""
        self._remote_bound_port: int = 0
        self._remote_role: str = "inactive"
        self._remote_last_error: str = ""
        self._daemon_boot_token: str = ""
        self._daemon_version: str = ""
        self._daemon_started_at: float = 0.0
        self._daemon_shutdown_cb: Optional[Any] = None
        self._daemon_mode: bool = False
        self._shutdown_event: Optional[threading.Event] = None
        self._ssot_watch_stop = threading.Event()
        self._ssot_watch_thread: Optional[threading.Thread] = None
        self._last_ssot_sig: Optional[Tuple[Tuple[int, int], ...]] = None

    def get_preload_js(self) -> str:
        if self._preload_cache is None:
            host_js = self.host_provider.load_preload_js()
            self._preload_cache = host_js if host_js else PRELOAD_STUB_JS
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

        telemetry = self.host_provider.scan_telemetry(conversation_id)
        quota = self.host_provider.fetch_quota(force=force_quota)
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
        slot_status = self.host_provider.inspect_slot_status()

        return {
            "ok": True,
            "version": self._daemon_version or LOCI_VERSION,
            "capabilities": [
                "council_models",
                "council_models_force",
                "council_prefs_full",
                "council_detail",
                "quota",
            ],
            "council_models_scopes": {
                "read": SCOPE_STAGE_READ,
                "force": SCOPE_PERSONA_MODEL,
            },
            "active_persona": active_info,
            "personas": persona_rows,
            "mood": live_mood,
            "moods": all_live_moods,
            "council": {
                "prefs": council_prefs,
                "live": council_live,
                "max_participants": max_participants_for_mode(council_prefs.get("mode")),
                "max_council_participants": MAX_COUNCIL_PARTICIPANTS,
                "max_casual_participants": MAX_CASUAL_PARTICIPANTS,
                "max_casual_speakers": MAX_CASUAL_MAX_SPEAKERS,
            },
            "telemetry": telemetry,
            "quota": quota,
            "runtime": {
                "vendor_cubism_core": self.has_local_cubism_core(),
                "zero_hook": True,
                "reasoning_output": False,
                "visual_management": "studio",
                "version": self._daemon_version or LOCI_VERSION,
                "gateway_mode": gateway_mode,
                "host_id": self.host_provider.host_id,
                "host_display_name": str(getattr(self.host_provider, "host_display_name", "") or self.host_provider.host_id),
                "host_web_url": str(getattr(self.host_provider, "host_web_url", "") or ""),
                "host_capabilities": self.host_provider.capabilities.to_dict(),
                "bridge": (
                    self.bridge_registry.get_snapshot_summary()
                    if self.bridge_registry is not None
                    else {
                        "connected": self.host_provider.host_id != "neutral",
                        "host_id": self.host_provider.host_id,
                        "epoch": 0,
                    }
                ),
                "conversations_available": self.host_provider.conversations_available(),
                "remote_allow_new_chat": bool(rcfg.get("allow_new_chat", False)),
                "default_model": str(rcfg.get("default_model") or "pro"),
                "default_project_id": str(rcfg.get("default_project_id") or ""),
                "host_slot": slot_status,
                "config_sources": {
                    "port_source": self.port_source,
                    "token_source": self.token_source,
                    "host_session": self.host_session_active,
                    "warnings": list(self.config_warnings),
                },
                "local_hub": {
                    "api_version": HUB_API_VERSION,
                    "api_base": "/api/v1",
                    "bind_host": self._hub_bound_host or self._local_bound_host or DEFAULT_LOCAL_HUB_HOST,
                    "bind_port": self._hub_bound_port or self._local_bound_port,
                    "role": self._hub_role,
                    "token_configured": bool(self.hub_auth.get_token()),
                    "token_masked": mask_hub_token(self.hub_auth.get_token()),
                    "admin_token_configured": bool(self.hub_auth.get_admin_token()),
                    "quarantine_pending": self.hub_router.pending_quarantine_count(),
                },
                "remote_gateway": {
                    "enabled": bool(rcfg.get("enabled", False)),
                    "host": str(rcfg.get("host") or "127.0.0.1"),
                    "port": int(rcfg.get("port", 8766)),
                    "role": self._remote_role,
                    "listening_host": self._remote_bound_host,
                    "listening_port": self._remote_bound_port,
                    "error": self._remote_last_error,
                },
            },
        }

    def publish_snapshot_event(self, reason: str = "update") -> str:
        try:
            self._last_ssot_sig = self._compute_ssot_sig()
            return self.sse_bus.publish("snapshot", {"reason": str(reason or "update")})
        except Exception:
            return ""

    def _compute_ssot_sig(self) -> Tuple[Tuple[int, int], ...]:
        paths = (
            self.store.config_path,
            self.moods.mood_path,
            self.council_cache.state_path,
            self.personas_dir,
        )
        sigs: List[Tuple[int, int]] = []
        for p in paths:
            try:
                st = p.stat()
                sigs.append((int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                sigs.append((0, 0))
        return tuple(sigs)

    def start_ssot_watcher(self, interval_sec: float = 0.35) -> None:
        if self._ssot_watch_thread is not None and self._ssot_watch_thread.is_alive():
            return
        self._ssot_watch_stop.clear()
        self._last_ssot_sig = self._compute_ssot_sig()
        poll_sec = max(0.1, float(interval_sec))

        def _watch() -> None:
            while not self._ssot_watch_stop.wait(poll_sec):
                if self._shutdown_event is not None and self._shutdown_event.is_set():
                    break
                cur = self._compute_ssot_sig()
                if self._last_ssot_sig is not None and cur != self._last_ssot_sig:
                    self._last_ssot_sig = cur
                    try:
                        self.sse_bus.publish("snapshot", {"reason": "ssot_file_change"})
                    except Exception:
                        pass

        self._ssot_watch_thread = threading.Thread(
            target=_watch,
            name="loci-ssot-watch",
            daemon=True,
        )
        self._ssot_watch_thread.start()

    def stop_ssot_watcher(self) -> None:
        self._ssot_watch_stop.set()
        thr = self._ssot_watch_thread
        if thr is not None and thr.is_alive() and thr is not threading.current_thread():
            thr.join(timeout=1.0)
        self._ssot_watch_thread = None

    def switch_persona(self, persona_id: str) -> Dict[str, Any]:
        with self._switch_lock:
            res = self.engine.switch_persona(persona_id)
            slot_st = self.host_provider.inspect_slot_status()
            res["host_slot"] = slot_st
        self.publish_snapshot_event("persona_switch")
        return res

    def update_council_prefs(
        self,
        *,
        enabled: Optional[bool] = None,
        mode: Optional[str] = None,
        personas: Optional[Sequence[str]] = None,
        rounds: Optional[int] = None,
        casual_effort: Optional[str] = None,
        casual_max_speakers: Optional[int] = None,
        inject_memory: Optional[bool] = None,
        profile: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._switch_lock:
            prefs = self.store.set_council_prefs(
                enabled=enabled,
                mode=mode,
                personas=list(personas) if personas is not None else None,
                rounds=rounds,
                casual_effort=casual_effort,
                casual_max_speakers=casual_max_speakers,
                inject_memory=inject_memory,
                profile=profile,
            )
            out = {
                "ok": True,
                "prefs": prefs,
                "max_participants": max_participants_for_mode(prefs.get("mode")),
            }
        self.publish_snapshot_event("council_prefs")
        return out

    @staticmethod
    def _format_utc_iso(ts: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))

    def _build_council_models_payload(
        self,
        raw: Optional[Mapping[str, Any]],
        *,
        source: str,
        stale: bool,
        cooldown_remaining_sec: int,
        error: str = "",
    ) -> Dict[str, Any]:
        entry = dict(raw or {})
        base_models = list(entry.get("base_models") or [])
        exact_models = list(entry.get("exact_models") or [])
        tiers = list(entry.get("tiers") or VALID_COUNCIL_TIERS)
        efforts = list(entry.get("efforts") or VALID_COUNCIL_EFFORTS)
        cached_at_val: Optional[str] = None
        fetched_at = entry.get("fetched_at")
        if isinstance(fetched_at, (int, float)) and fetched_at > 0:
            cached_at_val = self._format_utc_iso(float(fetched_at))
        elif isinstance(entry.get("cached_at"), str) and entry.get("cached_at").strip():
            cached_at_val = entry["cached_at"].strip()
        elif entry.get("cache_path"):
            try:
                cached_at_val = self._format_utc_iso(Path(str(entry["cache_path"])).stat().st_mtime)
            except OSError:
                cached_at_val = None
        payload: Dict[str, Any] = {
            "ok": True,
            "available": bool(exact_models or base_models),
            "source": source,
            "stale": bool(stale),
            "cached_at": cached_at_val,
            "ttl_seconds": int(MODEL_CATALOG_TTL_SEC),
            "cooldown_remaining_sec": max(0, int(cooldown_remaining_sec)),
            "tiers": tiers,
            "efforts": efforts,
            "base_models": base_models,
            "exact_models": exact_models,
        }
        if error:
            payload["error"] = str(error)[:240]
        return payload

    def _cache_age_seconds(self, raw: Optional[Mapping[str, Any]]) -> float:
        if not isinstance(raw, Mapping):
            return float("inf")
        fetched_at = raw.get("fetched_at")
        if isinstance(fetched_at, (int, float)) and fetched_at > 0:
            return max(0.0, time.time() - float(fetched_at))
        cp = raw.get("cache_path")
        if cp:
            try:
                return max(0.0, time.time() - Path(str(cp)).stat().st_mtime)
            except OSError:
                return float("inf")
        return float("inf")

    def get_council_models(
        self,
        *,
        force: bool = False,
        timeout: float = 8.0,
    ) -> Tuple[int, Dict[str, Any], List[Tuple[str, str]]]:
        """Cache-only by default; `force=True` guarded by global single-flight lock and 60s cooldown."""
        data_dir = self.db_path.parent
        now_m = time.monotonic()

        with self._model_catalog_lock:
            elapsed = now_m - self._model_catalog_last_force_at if self._model_catalog_last_force_at > 0 else float("inf")
            rem = max(0.0, MODEL_CATALOG_FORCE_COOLDOWN_SEC - elapsed)
            rem_int = int(rem) + (1 if rem > int(rem) else 0)
            if not force:
                cached = load_cached_model_catalog(data_dir=data_dir)
                if cached and (cached.get("exact_models") or cached.get("base_models")):
                    age = self._cache_age_seconds(cached)
                    return (
                        200,
                        self._build_council_models_payload(
                            cached,
                            source="disk_cache",
                            stale=age > MODEL_CATALOG_TTL_SEC,
                            cooldown_remaining_sec=rem_int,
                        ),
                        [],
                    )
                return (
                    200,
                    self._build_council_models_payload(
                        None,
                        source="empty_cache",
                        stale=True,
                        cooldown_remaining_sec=rem_int,
                    ),
                    [],
                )

            if self._model_catalog_refreshing:
                return (
                    429,
                    {
                        "ok": False,
                        "error": "refresh_in_progress",
                        "retry_after": 5,
                        "stale": True,
                    },
                    [("Retry-After", "5")],
                )
            if rem > 0.0:
                cached = load_cached_model_catalog(data_dir=data_dir)
                cached_at = (
                    self._build_council_models_payload(
                        cached,
                        source="disk_cache",
                        stale=True,
                        cooldown_remaining_sec=rem_int,
                    ).get("cached_at")
                    if cached
                    else None
                )
                return (
                    429,
                    {
                        "ok": False,
                        "error": "rate_limited",
                        "retry_after": rem_int,
                        "cached_at": cached_at,
                        "stale": True,
                    },
                    [("Retry-After", str(rem_int))],
                )
            self._model_catalog_refreshing = True
            self._model_catalog_last_force_at = now_m

        err_msg = ""
        refreshed: Optional[Dict[str, Any]] = None
        try:
            refreshed = discover_available_models(
                force=True,
                timeout=max(1.0, min(8.0, float(timeout))),
                data_dir=data_dir,
            )
            if not isinstance(refreshed, dict) or not refreshed.get("available"):
                err_msg = str((refreshed or {}).get("error") or "model_discovery_unavailable")
                refreshed = None
        except Exception as exc:
            err_msg = f"model_discovery_failed:{exc.__class__.__name__}"
            refreshed = None
        finally:
            with self._model_catalog_lock:
                self._model_catalog_refreshing = False

        if refreshed and (refreshed.get("exact_models") or refreshed.get("base_models")):
            src = str(refreshed.get("source") or "live")
            return (
                200,
                self._build_council_models_payload(
                    refreshed,
                    source=src,
                    stale=(src == "disk_cache"),
                    cooldown_remaining_sec=int(MODEL_CATALOG_FORCE_COOLDOWN_SEC),
                    error=err_msg,
                ),
                [],
            )

        fallback_cached = load_cached_model_catalog(data_dir=data_dir)
        if fallback_cached and (fallback_cached.get("exact_models") or fallback_cached.get("base_models")):
            return (
                200,
                self._build_council_models_payload(
                    fallback_cached,
                    source="disk_cache",
                    stale=True,
                    cooldown_remaining_sec=int(MODEL_CATALOG_FORCE_COOLDOWN_SEC),
                    error=err_msg,
                ),
                [],
            )
        return (
            200,
            self._build_council_models_payload(
                None,
                source="empty_cache",
                stale=True,
                cooldown_remaining_sec=int(MODEL_CATALOG_FORCE_COOLDOWN_SEC),
                error=err_msg,
            ),
            [],
        )


def _make_handler(state: SidecarState, *, gateway_mode: str = "sidecar"):
    is_remote = gateway_mode == "remote"
    is_hub = gateway_mode == "hub"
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

        def _peer_ip(self) -> str:
            return str((self.client_address or ("127.0.0.1", 0))[0]).strip() or "127.0.0.1"

        def _trusted_proxies(self) -> List[str]:
            return list(state.remote_store.load().get("trusted_proxies") or [])

        def _client_key(self, token_hint: str = "") -> Tuple[str, str]:
            peer = self._peer_ip()
            proxies = self._trusted_proxies()
            if is_trusted_proxy(peer, proxies):
                # Behind an explicitly trusted proxy, bucket by the real client IP.
                key = derive_rate_limit_key(peer, self.headers, trusted_proxies=proxies)
                return key, key
            # Without trusted_proxies, ignore forwarding headers and isolate per token digest.
            tok_key = derive_rate_limit_key(
                peer,
                {},
                trusted_proxies=(),
                token_hint=token_hint,
            )
            return tok_key, peer[:64]

        def _is_https_proxied(self) -> bool:
            if not is_trusted_proxy(self._peer_ip(), self._trusted_proxies()):
                return False
            proto = str(self.headers.get("X-Forwarded-Proto") or "").strip().lower()
            cf_visitor = str(self.headers.get("CF-Visitor") or "").lower()
            return proto == "https" or '"scheme":"https"' in cf_visitor

        def _send_cors_headers(self) -> None:
            if is_remote or is_hub:
                # Strict same-origin on remote and hub listeners (no wildcard CORS)
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Frame-Options", "DENY")
                return
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Sidecar-Token, X-Loci-Admin-Token, X-Sidecar-Background-Poll, X-Requested-With")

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
            if is_hub:
                admin_chk = state.hub_auth.validate_admin_request(
                    headers=self.headers,
                    require_token=True,
                )
                return bool(admin_chk["ok"]), int(admin_chk["status"]), str(admin_chk["error"])
            if not state.auth_token:
                if state.allow_unauth_local:
                    return True, 200, ""
                return False, 401, "auth_token_not_configured"
            hdr = str(self.headers.get("X-Sidecar-Token") or "").strip()
            qtok = str(query.get("token") or "").strip()
            if constant_time_token_equals(hdr, state.auth_token) or constant_time_token_equals(qtok, state.auth_token):
                return True, 200, ""
            return False, 401, "unauthorized"

        def _validate_admin_gate(self, query: Dict[str, str], *, allow_remote_read: bool = False) -> Tuple[bool, int, str]:
            if is_remote:
                if not allow_remote_read:
                    return False, 403, "local_hub_only"
                return self._validate_post_token(query)
            if is_hub:
                admin_chk = state.hub_auth.validate_admin_request(
                    headers=self.headers,
                    require_token=True,
                )
                return bool(admin_chk["ok"]), int(admin_chk["status"]), str(admin_chk["error"])
            # Sidecar mode: still unconditionally reject proxied requests on hub:admin routes
            if has_proxy_headers(self.headers):
                return False, 403, "proxy_header_rejected"
            admin_hdr = str(self.headers.get("X-Loci-Admin-Token") or "").strip()
            if admin_hdr:
                admin_chk = state.hub_auth.validate_admin_request(
                    headers=self.headers,
                    require_token=True,
                )
                return bool(admin_chk["ok"]), int(admin_chk["status"]), str(admin_chk["error"])
            return self._validate_post_token(query)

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

        def _send_hub_response(
            self,
            status: int,
            data: Optional[Dict[str, Any]],
            extra_headers: Sequence[Tuple[str, str]],
        ) -> None:
            """Sends `/api/v1/*` responses with strict hub CORS headers (never wildcard `*`)."""
            payload = b"" if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
            ctype = "text/plain; charset=utf-8" if data is None else "application/json; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for hk, hv in extra_headers:
                self.send_header(hk, hv)
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def do_OPTIONS(self) -> None:  # noqa: N802
            pathname = urllib.parse.urlsplit(self.path).path or "/"
            if pathname.startswith("/api/v1/"):
                if is_remote:
                    self._send_hub_response(403, {"ok": False, "error": "local_hub_only"}, [])
                    return
                status, data, hdrs = state.hub_router.handle_options(pathname, self.headers)
                self._send_hub_response(status, data, hdrs)
                return
            if is_hub:
                self._send_json({"ok": False, "error": "hub_route_not_allowed"}, status=403)
                return
            if is_remote:
                self._send_bytes(b"", content_type="text/plain; charset=utf-8", status=HTTPStatus.METHOD_NOT_ALLOWED)
                return
            self._send_bytes(b"", content_type="text/plain; charset=utf-8", status=HTTPStatus.NO_CONTENT)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            pathname = parsed.path or "/"
            query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items() if v}

            if is_hub:
                # Default-Deny allowlist: hub listener blocks all non-hub Stage UI/API routes.
                hub_pol = authorize_route(
                    "hub",
                    "GET",
                    pathname,
                    granted_scopes=("palace:read", "palace:write", "bridge:register", "hub:admin"),
                )
                if not hub_pol["ok"]:
                    self._send_json({"ok": False, "error": hub_pol["error"]}, status=int(hub_pol["status"]))
                    return

            if pathname.startswith("/api/v1/"):
                if is_remote:
                    self._send_hub_response(403, {"ok": False, "error": "local_hub_only"}, [])
                    return
                status, data, hdrs = state.hub_router.handle_get(pathname, query, self.headers)
                self._send_hub_response(status, data, hdrs)
                return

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

            if pathname == "/api/health":
                self._send_json(
                    {
                        "ok": True,
                        "host_id": state.host_provider.host_id,
                        "gateway_mode": gateway_mode,
                        "port_source": state.port_source,
                        "token_source": state.token_source,
                        "host_session": state.host_session_active,
                        "warnings": list(state.config_warnings),
                    },
                    status=200,
                )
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

            if pathname == "/api/events":
                bus = state.sse_bus
                if not bus.acquire_slot():
                    self._send_json(
                        {
                            "ok": False,
                            "error": "sse_capacity_exceeded",
                            "fallback": "polling",
                            "max_clients": bus.max_clients,
                        },
                        status=503,
                        extra_headers=[("Retry-After", "5")],
                    )
                    return
                try:
                    self.close_connection = True
                    try:
                        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                    self.send_response(200)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache, no-transform")
                    self.send_header("X-Accel-Buffering", "no")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    last_id = str(self.headers.get("Last-Event-ID") or query.get("lastEventId") or "").strip()
                    mode, missed, reason = bus.replay_or_resync(last_id)
                    cur_seq = bus.latest_seq
                    preamble = f"retry: 3000\n: connected {bus.epoch}:{cur_seq}\n\n".encode("utf-8")
                    self.wfile.write(preamble)
                    self.wfile.flush()

                    if mode == "resync":
                        frame = format_sse_frame(
                            event="resync",
                            data={"reason": reason, "epoch": bus.epoch, "latest_seq": cur_seq},
                            event_id=f"{bus.epoch}:{cur_seq}",
                        )
                        self.wfile.write(frame)
                        self.wfile.flush()
                    elif mode == "replay" and missed:
                        for seq, eid, etype, payload in missed:
                            self.wfile.write(format_sse_frame(event=etype, data=payload, event_id=eid))
                            cur_seq = seq
                        self.wfile.flush()

                    next_keepalive = time.monotonic() + bus.keepalive_sec
                    while True:
                        if _is_socket_disconnected(self.connection):
                            break
                        now_m = time.monotonic()
                        rem_ka = next_keepalive - now_m
                        if rem_ka <= 0:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            next_keepalive = time.monotonic() + bus.keepalive_sec
                            continue
                        events, closing = bus.wait_for_events(
                            cur_seq,
                            timeout_sec=min(0.5, rem_ka),
                            shutdown_event=state._shutdown_event,
                        )
                        if closing:
                            break
                        if events:
                            for seq, eid, etype, payload in events:
                                self.wfile.write(format_sse_frame(event=etype, data=payload, event_id=eid))
                                cur_seq = seq
                            self.wfile.flush()
                            next_keepalive = time.monotonic() + bus.keepalive_sec
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    bus.release_slot()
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

            if pathname == "/api/council/models":
                force = str(query.get("force") or "").lower() in ("1", "true")
                if is_remote:
                    granted = tuple(getattr(state, "remote_scopes", REMOTE_DEFAULT_SCOPES))
                    if SCOPE_STAGE_READ not in granted:
                        self._send_json(
                            {"ok": False, "error": "scope_denied", "required_scope": SCOPE_STAGE_READ},
                            status=403,
                        )
                        return
                    if force and SCOPE_PERSONA_MODEL not in granted:
                        self._send_json(
                            {"ok": False, "error": "scope_denied", "required_scope": SCOPE_PERSONA_MODEL},
                            status=403,
                        )
                        return
                st_code, payload, extra_hdrs = state.get_council_models(force=force)
                self._send_json(payload, status=st_code, extra_headers=extra_hdrs)
                return

            if pathname == "/api/daemon/status":
                auth_ok, auth_status, auth_err = self._validate_admin_gate(query, allow_remote_read=False)
                if not auth_ok:
                    self._send_json({"error": auth_err, "remote": is_remote}, status=auth_status)
                    return
                self._send_json(
                    {
                        "ok": True,
                        "daemon_mode": bool(state._daemon_mode),
                        "version": state._daemon_version or LOCI_VERSION,
                        "boot_token": state._daemon_boot_token,
                        "started_at": state._daemon_started_at,
                        "hub_host": state._hub_bound_host or state._local_bound_host or DEFAULT_LOCAL_HUB_HOST,
                        "hub_port": state._hub_bound_port or state._local_bound_port,
                        "hub_role": state._hub_role,
                        "remote_host": state._remote_bound_host,
                        "remote_port": state._remote_bound_port,
                        "remote_role": state._remote_role,
                        "bridge": (
                            state.bridge_registry.get_status()
                            if state.bridge_registry is not None
                            else {"connected": False, "host_id": state.host_provider.host_id, "epoch": 0}
                        ),
                        "sse": state.sse_bus.status(),
                        "quarantine_pending": state.hub_router.pending_quarantine_count(),
                    },
                    status=200,
                )
                return

            if pathname == "/api/hub/status":
                auth_ok, auth_status, auth_err = self._validate_admin_gate(query, allow_remote_read=True)
                if not auth_ok:
                    self._send_json({"error": auth_err, "remote": is_remote}, status=auth_status)
                    return
                tok = state.hub_auth.get_token()
                host_str = state._hub_bound_host or state._local_bound_host or DEFAULT_LOCAL_HUB_HOST
                port_num = state._hub_bound_port or state._local_bound_port or int(self.server.server_address[1])
                base_url = f"http://{host_str}:{port_num}"
                try:
                    q_items = state.hub_router.list_quarantine_internal(status="pending", limit=30)
                except Exception:
                    q_items = []
                payload: Dict[str, Any] = {
                    "ok": True,
                    "api_version": HUB_API_VERSION,
                    "base_url": base_url,
                    "health_url": f"{base_url}/api/v1/health",
                    "hub_role": state._hub_role,
                    "token_masked": mask_hub_token(tok),
                    "admin_token_configured": bool(state.hub_auth.get_admin_token()),
                    "remote": is_remote,
                    "adguard_hint": ADGUARD_WFP_HINT,
                    "quarantine_pending": len(q_items),
                    "quarantine_items": q_items,
                }
                # Never expose plaintext local hub token over the remote gateway
                if not is_remote:
                    payload["token"] = tok
                self._send_json(payload, status=200)
                return

            if pathname == "/api/conversations":
                rcfg = state.remote_store.load()
                data = state.host_provider.list_conversations(page_size=40, include_archived=False)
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

                quota_info = state.host_provider.fetch_quota(force=False)
                models = list(quota_info.get("models") or [])

                data["project_items"] = list(proj_items_by_id.values())
                data["project_aliases"] = aliases
                data["models"] = models
                data["allow_new_chat"] = bool(rcfg.get("allow_new_chat", False))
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
                cc = "no-cache" if asset.name.lower() == "puppet.json" else "private, max-age=86400"
                self._serve_file(asset, cache_control=cc)
                return

            self._send_json({"error": "not_found"}, status=404)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            pathname = parsed.path or "/"
            query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items() if v}

            if is_hub:
                hub_pol = authorize_route(
                    "hub",
                    "POST",
                    pathname,
                    granted_scopes=("palace:read", "palace:write", "bridge:register", "hub:admin"),
                )
                if not hub_pol["ok"]:
                    self._send_json({"ok": False, "error": hub_pol["error"]}, status=int(hub_pol["status"]))
                    return

            try:
                body = self._read_json_body()
            except OverflowError:
                if pathname.startswith("/api/v1/"):
                    self._send_hub_response(413, {"ok": False, "error": "payload_too_large"}, [])
                    return
                self._send_json({"error": "payload_too_large"}, status=413)
                return
            except Exception as exc:
                if pathname.startswith("/api/v1/"):
                    self._send_hub_response(400, {"ok": False, "error": f"bad_request: {exc}"}, [])
                    return
                self._send_json({"error": f"bad_request: {exc}"}, status=400)
                return

            if pathname.startswith("/api/v1/"):
                if is_remote:
                    self._send_hub_response(403, {"ok": False, "error": "local_hub_only"}, [])
                    return
                status, data, hdrs = state.hub_router.handle_post(pathname, body, self.headers)
                self._send_hub_response(status, data, hdrs)
                return

            # Remote token login / logout endpoints (handled before general auth gate)
            if pathname == "/api/auth/login":
                if not is_remote:
                    self._send_json({"ok": True, "remote": False})
                    return
                cand = str(body.get("token") or "").strip()
                ckey, pkey = self._client_key(token_hint=cand)
                retry_after = state.rate_limiter.check_blocked(ckey, peer_key=pkey)
                if retry_after > 0:
                    self._send_json(
                        {"error": "rate_limited", "retry_after": int(round(retry_after))},
                        status=429,
                        extra_headers=[("Retry-After", str(int(round(retry_after))))],
                    )
                    return
                if not state.remote_store.verify_token(cand):
                    state.rate_limiter.record_failure(ckey, peer_key=pkey)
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

            if pathname not in ("/api/hub/token/rotate", "/api/hub/quarantine/resolve", "/api/daemon/shutdown"):
                auth_ok, auth_status, auth_err = self._validate_post_token(query)
                if not auth_ok:
                    self._send_json({"error": auth_err, "remote": is_remote}, status=auth_status)
                    return

            if pathname == "/api/personas/council-model":
                pid = str(body.get("persona_id") or "").strip()
                if not pid:
                    self._send_json({"error": "missing_persona_id"}, status=400)
                    return
                has_model = "council_model" in body and body.get("council_model") is not None
                has_effort = "council_effort" in body and body.get("council_effort") is not None
                if not has_model and not has_effort:
                    self._send_json({"error": "council_model_or_effort_required"}, status=400)
                    return
                raw_model = str(body.get("council_model")) if has_model else None
                raw_effort = str(body.get("council_effort")) if has_effort else None
                try:
                    with state._switch_lock:
                        res = state.store.update_persona_council_model(
                            pid,
                            council_model=raw_model,
                            council_effort=raw_effort,
                        )
                    state.publish_snapshot_event("council_model")
                    self._send_json(res, status=200)
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)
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
                    state.publish_snapshot_event("mood")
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
                    raw_mode = body.get("mode") if "mode" in body else None
                    parsed_mode: Optional[str] = None
                    if raw_mode is not None:
                        if not isinstance(raw_mode, str) or not raw_mode.strip():
                            raise ValueError("mode must be 'council' or 'casual'")
                        parsed_mode = raw_mode.strip()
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
                    raw_casual_effort = body.get("casual_effort") if "casual_effort" in body else None
                    parsed_casual_effort: Optional[str] = None
                    if raw_casual_effort is not None:
                        if not isinstance(raw_casual_effort, str) or not raw_casual_effort.strip():
                            raise ValueError("casual_effort must be one of 'auto', 'low', 'medium', 'high'")
                        parsed_casual_effort = raw_casual_effort.strip()
                    raw_max_sp = body.get("casual_max_speakers") if "casual_max_speakers" in body else None
                    parsed_max_sp: Optional[int] = None
                    if raw_max_sp is not None:
                        if isinstance(raw_max_sp, bool):
                            raise ValueError("casual_max_speakers must be an integer between 1 and 4")
                        try:
                            parsed_max_sp = int(raw_max_sp)
                        except (TypeError, ValueError) as exc:
                            raise ValueError("casual_max_speakers must be an integer between 1 and 4") from exc
                    raw_inject_mem = body.get("inject_memory") if "inject_memory" in body else None
                    parsed_inject_mem: Optional[bool] = None
                    if raw_inject_mem is not None:
                        if not isinstance(raw_inject_mem, bool):
                            raise ValueError("inject_memory must be a boolean")
                        parsed_inject_mem = raw_inject_mem
                    raw_profile = body.get("profile") if "profile" in body else None
                    parsed_profile: Optional[str] = None
                    if raw_profile is not None:
                        if not isinstance(raw_profile, str) or not raw_profile.strip():
                            raise ValueError("profile must be 'alpha' or 'beta'")
                        parsed_profile = raw_profile.strip()
                    res = state.update_council_prefs(
                        enabled=raw_enabled,
                        mode=parsed_mode,
                        personas=parsed_personas,
                        rounds=parsed_rounds,
                        casual_effort=parsed_casual_effort,
                        casual_max_speakers=parsed_max_sp,
                        inject_memory=parsed_inject_mem,
                        profile=parsed_profile,
                    )
                    self._send_json(res, status=200)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)
                return

            if pathname == "/api/daemon/shutdown":
                auth_ok, auth_status, auth_err = self._validate_admin_gate(query, allow_remote_read=False)
                if not auth_ok:
                    self._send_json({"error": auth_err}, status=auth_status)
                    return
                cb = state._daemon_shutdown_cb
                if not callable(cb):
                    self._send_json({"error": "not_managed_daemon"}, status=400)
                    return
                self._send_json({"ok": True, "stopping": True}, status=200)
                cb()
                return

            if pathname == "/api/hub/token/rotate":
                auth_ok, auth_status, auth_err = self._validate_admin_gate(query, allow_remote_read=False)
                if not auth_ok:
                    self._send_json({"error": auth_err}, status=auth_status)
                    return
                try:
                    res = state.hub_auth.rotate_token()
                    self._send_json(res, status=200)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)
                return

            if pathname == "/api/hub/quarantine/resolve":
                auth_ok, auth_status, auth_err = self._validate_admin_gate(query, allow_remote_read=False)
                if not auth_ok:
                    self._send_json({"error": auth_err}, status=auth_status)
                    return
                try:
                    if "id" not in body:
                        raise ValueError("id is required")
                    res = state.hub_router.resolve_quarantine_internal(
                        int(body["id"]),
                        action=str(body.get("action") or ""),
                        edited_text=str(body["edited_text"]) if body.get("edited_text") is not None else None,
                        companion_id=str(body["companion_id"]) if body.get("companion_id") else None,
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
                if is_remote and not bool(rcfg.get("allow_new_chat", False)):
                    self._send_json({"error": "new_chat_disabled"}, status=403)
                    return
                if not state.host_provider.conversations_available():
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

                    conv = state.host_provider.create_conversation(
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


class LociHubExclusiveHTTPServer(ThreadingHTTPServer):
    """Exclusive loopback HTTP server preventing Windows SO_REUSEADDR double-bind races."""

    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


class LociHubExclusiveHTTPServerV6(LociHubExclusiveHTTPServer):
    address_family = socket.AF_INET6


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    state: Optional[SidecarState] = None,
    gateway_mode: str = "sidecar",
    exclusive: bool = False,
) -> Tuple[ThreadingHTTPServer, SidecarState]:
    st = state or SidecarState()
    is_v6 = ":" in str(host)
    if exclusive:
        srv_cls = LociHubExclusiveHTTPServerV6 if is_v6 else LociHubExclusiveHTTPServer
    else:
        srv_cls = LociStageHTTPServerV6 if is_v6 else LociStageHTTPServer
    srv = srv_cls((host, port), _make_handler(st, gateway_mode=gateway_mode))
    if gateway_mode == "sidecar":
        st._local_bound_host = str(srv.server_address[0])
        st._local_bound_port = int(srv.server_address[1])
    elif gateway_mode == "hub":
        st._hub_bound_host = str(srv.server_address[0])
        st._hub_bound_port = int(srv.server_address[1])
    return srv, st


def _is_external_daemon_lock_held(lock_path: Path) -> bool:
    """Returns True when a separate `loci-daemon` process actively holds `loci_daemon.lock`."""
    if not lock_path.is_file():
        return False
    try:
        fp = open(lock_path, "r+b")
    except OSError:
        return False
    try:
        fp.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            try:
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return False
        import fcntl

        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        try:
            fp.close()
        except Exception:
            pass


class LocalHubServerManager:
    """Keeps the fixed `127.0.0.1:8765` Local HTTP Hub alive with automatic conflict-free failover.

    Hosted by both the Antigravity sidecar (`server.py`) and the Persona Studio Windows tray app:
    - Whichever process starts first claims `127.0.0.1:<port>` exclusively (`SO_EXCLUSIVEADDRUSE`).
    - Any second process detects `EADDRINUSE` cleanly, stays in `standby`, and automatically takes
      over within `poll_interval` seconds if the active owner exits.
    """

    def __init__(
        self,
        state: SidecarState,
        *,
        primary_port: int = 0,
        poll_interval: float = 4.0,
        yield_to_daemon: bool = False,
    ) -> None:
        self.state = state
        self.primary_port = int(primary_port or 0)
        self.poll_interval = max(0.2, float(poll_interval))
        self.yield_to_daemon = bool(yield_to_daemon)
        self._daemon_lock_path = self.state.db_path.parent / "loci_daemon.lock"
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._srv_thread: Optional[threading.Thread] = None
        self._active_key: Tuple[bool, str, int] = (False, "", 0)

    @property
    def is_listening(self) -> bool:
        return self._server is not None

    @property
    def bound_port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return 0

    def _stop_listener_unlocked(self) -> None:
        srv = self._server
        self._server = None
        self._active_key = (False, "", 0)
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass

    def reconcile_once(self) -> str:
        with self._lock:
            cfg = self.state.hub_auth.load()
            want_enabled = bool(cfg.get("enabled", True))
            raw_host = str(cfg.get("host") or DEFAULT_LOCAL_HUB_HOST).strip() or DEFAULT_LOCAL_HUB_HOST
            want_host = raw_host if raw_host in ("127.0.0.1", "::1") else DEFAULT_LOCAL_HUB_HOST
            try:
                want_port = int(cfg.get("port") or DEFAULT_LOCAL_HUB_PORT)
            except (TypeError, ValueError):
                want_port = DEFAULT_LOCAL_HUB_PORT
            if not (1 <= want_port <= 65535):
                want_port = DEFAULT_LOCAL_HUB_PORT

            if not want_enabled:
                self._stop_listener_unlocked()
                self.state._hub_role = "disabled"
                self.state._hub_bound_port = 0
                self.state._hub_last_error = ""
                return "disabled"

            if self.yield_to_daemon and not getattr(self.state, "_daemon_mode", False):
                if _is_external_daemon_lock_held(self._daemon_lock_path):
                    self._stop_listener_unlocked()
                    self.state._hub_bound_host = want_host
                    self.state._hub_bound_port = want_port
                    self.state._hub_role = "standby"
                    self.state._hub_last_error = "yielded_to_loci_daemon"
                    return "standby"

            if self.primary_port > 0 and want_port == self.primary_port:
                self._stop_listener_unlocked()
                self.state._hub_bound_host = want_host
                self.state._hub_bound_port = self.primary_port
                self.state._hub_role = "primary"
                self.state._hub_last_error = ""
                return "primary"

            desired = (True, want_host, want_port)
            if desired == self._active_key and self._server is not None:
                return "managed"

            self._stop_listener_unlocked()
            try:
                srv, _ = create_server(
                    host=want_host,
                    port=want_port,
                    state=self.state,
                    gateway_mode="hub",
                    exclusive=True,
                )
            except OSError as exc:
                # Another local Loci process (Studio tray or Antigravity sidecar) already owns the port
                self.state._hub_bound_host = want_host
                self.state._hub_bound_port = want_port
                self.state._hub_role = "standby"
                self.state._hub_last_error = str(exc)[:180]
                return "standby"

            self._server = srv
            bound_host = str(srv.server_address[0])
            bound_port = int(srv.server_address[1])
            self._active_key = desired
            self.state._hub_bound_host = bound_host
            self.state._hub_bound_port = bound_port
            self.state._hub_role = "managed"
            self.state._hub_last_error = ""
            self._srv_thread = threading.Thread(
                target=srv.serve_forever,
                kwargs={"poll_interval": 0.25},
                name=f"loci-hub-{bound_port}",
                daemon=True,
            )
            self._srv_thread.start()
            sys.stderr.write(f"[loci-hub] persistent local hub listening on http://{bound_host}:{bound_port}\n")
            sys.stderr.flush()
            return "managed"

    def start(self) -> str:
        role = self.reconcile_once()

        def _loop() -> None:
            while not self._stop_evt.wait(self.poll_interval):
                try:
                    self.reconcile_once()
                except Exception:
                    pass

        self._thread = threading.Thread(target=_loop, name="loci-hub-watch", daemon=True)
        self._thread.start()
        return role

    def stop(self) -> None:
        self._stop_evt.set()
        with self._lock:
            self._stop_listener_unlocked()
            if self.state._hub_role == "managed":
                self.state._hub_role = "stopped"


class RemoteGatewayManager:
    """Watches `data/remote_gateway.json` and hot-starts/rebinds/stops the fixed-port remote listener.

    Uses exclusive socket binding (`SO_EXCLUSIVEADDRUSE` on Windows) so when `loci-daemon`
    already owns the remote port, an older Stage sidecar yields quietly into `standby`.
    """

    def __init__(
        self,
        state: SidecarState,
        *,
        poll_interval: float = 2.0,
        bind_host_override: Optional[str] = None,
        port_override: Optional[int] = None,
        enabled_override: Optional[bool] = None,
        yield_to_daemon: bool = False,
    ) -> None:
        self.state = state
        self.poll_interval = max(0.2, float(poll_interval))
        self.bind_host_override = str(bind_host_override).strip() if bind_host_override else None
        self.port_override = int(port_override) if port_override is not None else None
        self.enabled_override = enabled_override
        self.yield_to_daemon = bool(yield_to_daemon)
        self._daemon_lock_path = self.state.db_path.parent / "loci_daemon.lock"
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._srv_thread: Optional[threading.Thread] = None
        self._active_key: Tuple[bool, str, int] = (False, "", 0)

    @property
    def is_listening(self) -> bool:
        return self._server is not None

    def _stop_listener(self) -> None:
        srv = self._server
        self._server = None
        self._active_key = (False, "", 0)
        self.state._remote_bound_host = ""
        self.state._remote_bound_port = 0
        self.state._remote_role = "inactive"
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
        cfg_enabled = bool(cfg.get("enabled", False)) and bool(cfg.get("token"))
        want_enabled = (bool(self.enabled_override) and bool(cfg.get("token"))) if self.enabled_override is not None else cfg_enabled
        want_host = self.bind_host_override or str(cfg.get("host") or "127.0.0.1").strip() or "127.0.0.1"
        want_port = self.port_override if self.port_override is not None else int(cfg.get("port", 8766))
        if self.yield_to_daemon and not getattr(self.state, "_daemon_mode", False):
            if _is_external_daemon_lock_held(self._daemon_lock_path):
                self._stop_listener()
                self.state._remote_role = "standby"
                self.state._remote_bound_host = want_host
                self.state._remote_bound_port = want_port
                self.state._remote_last_error = "yielded_to_loci_daemon"
                return
        desired = (want_enabled, want_host if want_enabled else "", want_port if want_enabled else 0)
        if desired == self._active_key and (not want_enabled or self._server is not None):
            return

        self._stop_listener()
        self.state._remote_last_error = ""
        if not want_enabled:
            self.state._remote_role = "disabled"
            return

        try:
            srv, _ = create_server(
                host=want_host,
                port=want_port,
                state=self.state,
                gateway_mode="remote",
                exclusive=True,
            )
        except OSError as exc:
            # Another local Loci process (e.g. loci-daemon) already owns the remote port -> standby cleanly
            self.state._remote_role = "standby"
            self.state._remote_bound_host = want_host
            self.state._remote_bound_port = want_port
            self.state._remote_last_error = f"standby_{want_host}:{want_port}: {exc}"
            return

        self._server = srv
        bound_host = str(srv.server_address[0])
        bound_port = int(srv.server_address[1])
        self._active_key = (True, want_host, want_port)
        self.state._remote_role = "active"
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
    parser = argparse.ArgumentParser(prog="loci-stage-sidecar")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Explicit bind port (precedence: --port > host runtime env > LOCI_STAGE_PORT > 8765)",
    )
    parser.add_argument(
        "--ui-token",
        default=None,
        help="Explicit Stage UI token override (precedence: --ui-token > host runtime env > LOCI_STAGE_UI_TOKEN)",
    )
    parser.add_argument(
        "--host-provider",
        default=None,
        help="Explicit StageHostProvider addon id or 'neutral' (overrides LOCI_STAGE_HOST)",
    )
    parser.add_argument("--personas-dir", default=str(DEFAULT_PERSONAS_DIR))
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--addons-dir", default=str(DEFAULT_ADDONS_DIR))
    parser.add_argument(
        "--allow-unauth-local",
        action="store_true",
        default=False,
        help="Explicit opt-in to allow mutating sidecar POSTs without auth_token (dev only; fail-closed by default).",
    )
    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])

    state = SidecarState(
        personas_dir=args.personas_dir,
        db_path=args.db,
        addons_dir=args.addons_dir,
        auth_token=args.ui_token,
        host_id=args.host_provider,
        cli_port=args.port,
        allow_unauth_local=True if args.allow_unauth_local else None,
    )
    listen_port = state.resolved_port
    server, _ = create_server(host=args.host, port=listen_port, state=state, gateway_mode="sidecar")
    bound_port = int(server.server_address[1])
    hub_mgr = LocalHubServerManager(state, primary_port=bound_port, yield_to_daemon=True)
    hub_mgr.start()
    remote_mgr = RemoteGatewayManager(state, yield_to_daemon=True)
    remote_mgr.start()
    bridge_client: Optional[OutboundHostBridgeClient] = None
    if state.host_provider.host_id != "neutral":
        hcfg = state.hub_auth.load()
        env_daemon_url = str(os.environ.get("LOCI_DAEMON_URL") or "").strip()
        if env_daemon_url:
            daemon_url = env_daemon_url.rstrip("/")
        else:
            dh = str(hcfg.get("host") or DEFAULT_LOCAL_HUB_HOST).strip() or DEFAULT_LOCAL_HUB_HOST
            dp = int(hcfg.get("port") or DEFAULT_LOCAL_HUB_PORT)
            dh_fmt = f"[{dh}]" if ":" in dh else dh
            daemon_url = f"http://{dh_fmt}:{dp}"
        env_hub_tok = str(os.environ.get("LOCI_HUB_TOKEN") or "").strip()
        tok_getter = (lambda: env_hub_tok) if env_hub_tok else state.hub_auth.get_token
        bridge_client = OutboundHostBridgeClient(
            daemon_url=daemon_url,
            hub_token_getter=tok_getter,
            host_provider=state.host_provider,
        )
        bridge_client.start()

    def _shutdown(*_args: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except Exception:
                pass

    sys.stderr.write(f"[loci-stage] listening on http://{args.host}:{bound_port}\n")
    sys.stderr.flush()
    state.start_ssot_watcher()
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        state.stop_ssot_watcher()
        state.sse_bus.close()
        if bridge_client is not None:
            bridge_client.stop()
        hub_mgr.stop()
        remote_mgr.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
