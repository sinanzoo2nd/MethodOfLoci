"""Local HTTP Hub persistent Bearer token store and Host/Origin security guard.

Implements the Method of Loci v4 local hub security boundary:
- Fixed 127.0.0.1 / [::1] Host header verification (prevents DNS Rebinding).
- Local-only or empty/null Origin verification (supports RisuAI Plugin API v3 srcdoc iframe
  `nativeFetch` while blocking third-party web tab CSRF).
- Persistent cryptographically random Bearer token with constant-time validation.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .registry import _atomic_write_json
from .storage import DEFAULT_DB_PATH, now_iso

DEFAULT_LOCAL_HUB_PATH = DEFAULT_DB_PATH.parent / "local_hub.json"
DEFAULT_LOCAL_HUB_HOST = "127.0.0.1"
DEFAULT_LOCAL_HUB_PORT = 8765
TOKEN_PREFIX = "loci_hub_"
ADMIN_TOKEN_PREFIX = "loci_admin_"

SCOPE_STAGE_READ = "stage:read"
SCOPE_PERSONA_SWITCH = "persona:switch"
SCOPE_PERSONA_MODEL = "persona:model"
SCOPE_CHAT_CREATE = "chat:create"
SCOPE_PALACE_READ = "palace:read"
SCOPE_PALACE_WRITE = "palace:write"
SCOPE_BRIDGE_REGISTER = "bridge:register"
SCOPE_HUB_ADMIN = "hub:admin"
PUBLIC_ACCESS = "public"
DENY_LOCAL_HUB_ONLY = "deny:local_hub_only"

ALL_SCOPES: Tuple[str, ...] = (
    SCOPE_STAGE_READ,
    SCOPE_PERSONA_SWITCH,
    SCOPE_PERSONA_MODEL,
    SCOPE_CHAT_CREATE,
    SCOPE_PALACE_READ,
    SCOPE_PALACE_WRITE,
    SCOPE_BRIDGE_REGISTER,
    SCOPE_HUB_ADMIN,
)

REMOTE_DEFAULT_SCOPES: Tuple[str, ...] = (
    SCOPE_STAGE_READ,
    SCOPE_PERSONA_SWITCH,
    SCOPE_PERSONA_MODEL,
    SCOPE_CHAT_CREATE,
)

PROXY_FORWARD_HEADERS: Tuple[str, ...] = (
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "cf-connecting-ip",
    "cf-visitor",
    "true-client-ip",
    "x-real-ip",
)

# Declarative Default-Deny route authorization table:
# (listener_mode, method, match_kind["exact"|"prefix"], path, required_scope_or_directive)
SCOPE_ROUTE_RULES: Tuple[Tuple[str, str, str, str, str], ...] = (
    # ── Hub listener (127.0.0.1:8765): strictly /api/v1/*, health probes, and hub:admin ──
    ("hub", "OPTIONS", "prefix", "/api/v1/", PUBLIC_ACCESS),
    ("hub", "GET", "exact", "/healthz", PUBLIC_ACCESS),
    ("hub", "GET", "exact", "/api/health", PUBLIC_ACCESS),
    ("hub", "GET", "exact", "/api/v1/health", PUBLIC_ACCESS),
    ("hub", "GET", "exact", "/api/v1/personas", SCOPE_PALACE_READ),
    ("hub", "GET", "exact", "/api/v1/palace/quarantine", SCOPE_PALACE_READ),
    ("hub", "POST", "exact", "/api/v1/palace/context", SCOPE_PALACE_READ),
    ("hub", "POST", "exact", "/api/v1/palace/wakeup", SCOPE_PALACE_READ),
    ("hub", "POST", "exact", "/api/v1/palace/recall", SCOPE_PALACE_READ),
    ("hub", "POST", "exact", "/api/v1/palace/remember", SCOPE_PALACE_WRITE),
    ("hub", "POST", "exact", "/api/v1/palace/supersede", SCOPE_PALACE_WRITE),
    ("hub", "POST", "exact", "/api/v1/palace/turn/stage", SCOPE_PALACE_WRITE),
    ("hub", "POST", "exact", "/api/v1/palace/turn/commit", SCOPE_PALACE_WRITE),
    ("hub", "POST", "exact", "/api/v1/palace/turn/delete", SCOPE_PALACE_WRITE),
    ("hub", "POST", "exact", "/api/v1/mood", SCOPE_PALACE_WRITE),
    ("hub", "POST", "exact", "/api/v1/bridges/register", SCOPE_BRIDGE_REGISTER),
    ("hub", "POST", "exact", "/api/v1/bridges/heartbeat", SCOPE_BRIDGE_REGISTER),
    ("hub", "POST", "exact", "/api/v1/bridges/commands/poll", SCOPE_BRIDGE_REGISTER),
    ("hub", "POST", "exact", "/api/v1/bridges/commands/result", SCOPE_BRIDGE_REGISTER),
    ("hub", "POST", "exact", "/api/v1/bridges/unregister", SCOPE_BRIDGE_REGISTER),
    ("hub", "GET", "exact", "/api/v1/bridges/status", SCOPE_HUB_ADMIN),
    ("hub", "POST", "exact", "/api/v1/palace/quarantine/resolve", SCOPE_HUB_ADMIN),
    ("hub", "GET", "exact", "/api/hub/status", SCOPE_HUB_ADMIN),
    ("hub", "POST", "exact", "/api/hub/token/rotate", SCOPE_HUB_ADMIN),
    ("hub", "POST", "exact", "/api/hub/quarantine/resolve", SCOPE_HUB_ADMIN),
    ("hub", "GET", "exact", "/api/daemon/status", SCOPE_HUB_ADMIN),
    ("hub", "POST", "exact", "/api/daemon/shutdown", SCOPE_HUB_ADMIN),
    ("hub", "POST", "exact", "/api/personas/council-model", SCOPE_HUB_ADMIN),
    # ── Remote listener (8766): Stage/PWA/Mobile only; hub:admin & /api/v1/* denied ──
    ("remote", "OPTIONS", "prefix", "/api/v1/", DENY_LOCAL_HUB_ONLY),
    ("remote", "GET", "prefix", "/api/v1/", DENY_LOCAL_HUB_ONLY),
    ("remote", "POST", "prefix", "/api/v1/", DENY_LOCAL_HUB_ONLY),
    ("remote", "POST", "exact", "/api/hub/token/rotate", DENY_LOCAL_HUB_ONLY),
    ("remote", "POST", "exact", "/api/hub/quarantine/resolve", DENY_LOCAL_HUB_ONLY),
    ("remote", "GET", "exact", "/api/daemon/status", DENY_LOCAL_HUB_ONLY),
    ("remote", "POST", "exact", "/api/daemon/shutdown", DENY_LOCAL_HUB_ONLY),
    ("remote", "GET", "exact", "/healthz", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/manifest.json", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/api/app-icon.png", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/preload.js", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/index.html", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/styles.css", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/app.js", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/live2d_engine.js", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/puppet_engine.js", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/api/health", PUBLIC_ACCESS),
    ("remote", "GET", "exact", "/api/auth/status", PUBLIC_ACCESS),
    ("remote", "POST", "exact", "/api/auth/login", PUBLIC_ACCESS),
    ("remote", "POST", "exact", "/api/auth/logout", PUBLIC_ACCESS),
    ("remote", "GET", "prefix", "/vendor/", SCOPE_STAGE_READ),
    ("remote", "GET", "exact", "/api/snapshot", SCOPE_STAGE_READ),
    ("remote", "GET", "exact", "/api/events", SCOPE_STAGE_READ),
    ("remote", "GET", "exact", "/api/council/detail", SCOPE_STAGE_READ),
    ("remote", "GET", "exact", "/api/council/models", SCOPE_STAGE_READ),
    ("remote", "GET", "exact", "/api/hub/status", SCOPE_STAGE_READ),
    ("remote", "GET", "exact", "/api/conversations", SCOPE_STAGE_READ),
    ("remote", "GET", "prefix", "/api/media/avatar/", SCOPE_STAGE_READ),
    ("remote", "GET", "prefix", "/api/media/stage/", SCOPE_STAGE_READ),
    ("remote", "GET", "prefix", "/api/live2d/", SCOPE_STAGE_READ),
    ("remote", "GET", "prefix", "/api/puppet/", SCOPE_STAGE_READ),
    ("remote", "POST", "exact", "/api/switch", SCOPE_PERSONA_SWITCH),
    ("remote", "POST", "exact", "/api/mood", SCOPE_PERSONA_SWITCH),
    ("remote", "POST", "exact", "/api/council/prefs", SCOPE_PERSONA_SWITCH),
    ("remote", "POST", "exact", "/api/projects/alias", SCOPE_PERSONA_SWITCH),
    ("remote", "POST", "exact", "/api/personas/council-model", SCOPE_PERSONA_MODEL),
    ("remote", "POST", "exact", "/api/conversations/create", SCOPE_CHAT_CREATE),
    # ── Sidecar listener (host AUX_PANE): full Stage + Hub routes with scoped metadata ──
    ("sidecar", "OPTIONS", "prefix", "/api/v1/", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/healthz", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/manifest.json", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/api/app-icon.png", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/preload.js", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/index.html", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/styles.css", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/app.js", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/live2d_engine.js", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/puppet_engine.js", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/api/health", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/api/auth/status", PUBLIC_ACCESS),
    ("sidecar", "POST", "exact", "/api/auth/login", PUBLIC_ACCESS),
    ("sidecar", "POST", "exact", "/api/auth/logout", PUBLIC_ACCESS),
    ("sidecar", "GET", "prefix", "/vendor/", SCOPE_STAGE_READ),
    ("sidecar", "GET", "exact", "/api/snapshot", SCOPE_STAGE_READ),
    ("sidecar", "GET", "exact", "/api/events", SCOPE_STAGE_READ),
    ("sidecar", "GET", "exact", "/api/council/detail", SCOPE_STAGE_READ),
    ("sidecar", "GET", "exact", "/api/council/models", SCOPE_STAGE_READ),
    ("sidecar", "GET", "exact", "/api/conversations", SCOPE_STAGE_READ),
    ("sidecar", "GET", "prefix", "/api/media/avatar/", SCOPE_STAGE_READ),
    ("sidecar", "GET", "prefix", "/api/media/stage/", SCOPE_STAGE_READ),
    ("sidecar", "GET", "prefix", "/api/live2d/", SCOPE_STAGE_READ),
    ("sidecar", "GET", "prefix", "/api/puppet/", SCOPE_STAGE_READ),
    ("sidecar", "POST", "exact", "/api/switch", SCOPE_PERSONA_SWITCH),
    ("sidecar", "POST", "exact", "/api/mood", SCOPE_PERSONA_SWITCH),
    ("sidecar", "POST", "exact", "/api/council/prefs", SCOPE_PERSONA_SWITCH),
    ("sidecar", "POST", "exact", "/api/projects/alias", SCOPE_PERSONA_SWITCH),
    ("sidecar", "POST", "exact", "/api/personas/council-model", SCOPE_PERSONA_MODEL),
    ("sidecar", "POST", "exact", "/api/conversations/create", SCOPE_CHAT_CREATE),
    ("sidecar", "GET", "exact", "/api/hub/status", SCOPE_HUB_ADMIN),
    ("sidecar", "POST", "exact", "/api/hub/token/rotate", SCOPE_HUB_ADMIN),
    ("sidecar", "POST", "exact", "/api/hub/quarantine/resolve", SCOPE_HUB_ADMIN),
    ("sidecar", "GET", "exact", "/api/daemon/status", SCOPE_HUB_ADMIN),
    ("sidecar", "POST", "exact", "/api/daemon/shutdown", SCOPE_HUB_ADMIN),
    ("sidecar", "GET", "exact", "/api/v1/health", PUBLIC_ACCESS),
    ("sidecar", "GET", "exact", "/api/v1/personas", SCOPE_PALACE_READ),
    ("sidecar", "GET", "exact", "/api/v1/palace/quarantine", SCOPE_PALACE_READ),
    ("sidecar", "POST", "exact", "/api/v1/palace/context", SCOPE_PALACE_READ),
    ("sidecar", "POST", "exact", "/api/v1/palace/wakeup", SCOPE_PALACE_READ),
    ("sidecar", "POST", "exact", "/api/v1/palace/recall", SCOPE_PALACE_READ),
    ("sidecar", "POST", "exact", "/api/v1/palace/remember", SCOPE_PALACE_WRITE),
    ("sidecar", "POST", "exact", "/api/v1/palace/supersede", SCOPE_PALACE_WRITE),
    ("sidecar", "POST", "exact", "/api/v1/palace/turn/stage", SCOPE_PALACE_WRITE),
    ("sidecar", "POST", "exact", "/api/v1/palace/turn/commit", SCOPE_PALACE_WRITE),
    ("sidecar", "POST", "exact", "/api/v1/palace/turn/delete", SCOPE_PALACE_WRITE),
    ("sidecar", "POST", "exact", "/api/v1/mood", SCOPE_PALACE_WRITE),
    ("sidecar", "POST", "exact", "/api/v1/bridges/register", SCOPE_BRIDGE_REGISTER),
    ("sidecar", "POST", "exact", "/api/v1/bridges/heartbeat", SCOPE_BRIDGE_REGISTER),
    ("sidecar", "POST", "exact", "/api/v1/bridges/commands/poll", SCOPE_BRIDGE_REGISTER),
    ("sidecar", "POST", "exact", "/api/v1/bridges/commands/result", SCOPE_BRIDGE_REGISTER),
    ("sidecar", "POST", "exact", "/api/v1/bridges/unregister", SCOPE_BRIDGE_REGISTER),
    ("sidecar", "GET", "exact", "/api/v1/bridges/status", SCOPE_HUB_ADMIN),
    ("sidecar", "POST", "exact", "/api/v1/palace/quarantine/resolve", SCOPE_HUB_ADMIN),
)

KNOWN_ALLOWED_ORIGIN_PRESETS: Tuple[Dict[str, str], ...] = (
    {
        "id": "risuai_web",
        "label": "RisuAI 공식 웹 (https://risuai.xyz · 실험적/미보증)",
        "origin": "https://risuai.xyz",
        "tier": "experimental",
    },
)

_IPV4_LOOPBACK_HOST_RE = re.compile(r"^127\.0\.0\.1(?::(\d{1,5}))?$")
_IPV6_LOOPBACK_HOST_RE = re.compile(r"^\[::1\](?::(\d{1,5}))?$")
_LOCALHOST_HOST_RE = re.compile(r"^localhost(?::(\d{1,5}))?$")


def normalize_allowed_origin(raw: str, *, allow_insecure_http: bool = False) -> str:
    """Strictly validates and normalizes an opt-in `allowed_origins` entry.

    Rejects wildcards (`*`), `"null"`, paths/queries/fragments/userinfo, and non-loopback
    plain HTTP origins unless `allow_insecure_http=True`. Returns canonical `scheme://host[:port]`.
    """
    val = str(raw or "").strip()
    if not val:
        raise ValueError("origin은 비어 있을 수 없습니다.")
    if val.lower() == "null":
        raise ValueError("'null' Origin은 allowed_origins에 등록할 수 없습니다.")
    if "*" in val:
        raise ValueError("와일드카드('*') Origin은 보안상 허용되지 않습니다.")

    try:
        parsed = urllib.parse.urlsplit(val)
    except Exception as exc:
        raise ValueError(f"유효하지 않은 Origin URL입니다: {val}") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Origin 스킴은 http 또는 https만 허용됩니다: {val}")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError(f"Origin에는 스킴·호스트·포트만 포함해야 합니다: {val}")

    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError(f"Origin 호스트가 비어 있습니다: {val}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Origin 포트가 유효하지 않습니다: {val}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Origin 포트 범위를 벗어났습니다: {val}")

    is_loopback = hostname in ("127.0.0.1", "localhost", "::1")
    if scheme == "http" and not is_loopback and not allow_insecure_http:
        raise ValueError(f"비-루프백 Origin은 https 스킴만 허용됩니다: {val}")

    host_out = f"[{hostname}]" if ":" in hostname else hostname
    default_port = 443 if scheme == "https" else 80
    if port is not None and port != default_port:
        return f"{scheme}://{host_out}:{port}"
    return f"{scheme}://{host_out}"


def constant_time_token_equals(candidate: str, expected: str) -> bool:
    """Compares two secrets via fixed-length SHA-256 digests and `hmac.compare_digest`."""
    cand = str(candidate or "").strip()
    exp = str(expected or "").strip()
    if not cand or not exp:
        return False
    cand_digest = hashlib.sha256(cand.encode("utf-8")).digest()
    exp_digest = hashlib.sha256(exp.encode("utf-8")).digest()
    return hmac.compare_digest(cand_digest, exp_digest)


def generate_hub_token() -> str:
    return f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def generate_admin_token() -> str:
    return f"{ADMIN_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def find_proxy_headers(headers: Mapping[str, str]) -> List[str]:
    """Returns lower-cased proxy forwarding header names present with non-empty values."""
    found: List[str] = []
    proxy_set = set(PROXY_FORWARD_HEADERS)
    for k, v in headers.items():
        lk = str(k or "").strip().lower()
        if lk in proxy_set and str(v or "").strip():
            found.append(lk)
    return sorted(set(found))


def has_proxy_headers(headers: Mapping[str, str]) -> bool:
    return bool(find_proxy_headers(headers))


def extract_admin_token(auth_header: str = "", alt_header: str = "") -> str:
    """Extracts dedicated admin token from `X-Loci-Admin-Token` or `Authorization: Bearer`."""
    alt = str(alt_header or "").strip()
    if alt:
        return alt
    auth = str(auth_header or "").strip()
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    return ""


def lookup_route_requirement(listener_mode: str, method: str, pathname: str) -> Optional[str]:
    """Looks up the required scope/directive for `(listener_mode, method, pathname)`.

    Returns `None` when no rule matches (Default-Deny).
    """
    lm = str(listener_mode or "").strip().lower()
    mth = str(method or "").strip().upper()
    path = str(pathname or "").strip() or "/"
    for r_listener, r_method, r_kind, r_path, r_req in SCOPE_ROUTE_RULES:
        if r_listener != lm or r_method != mth:
            continue
        if r_kind == "exact" and path == r_path:
            return r_req
        if r_kind == "prefix" and path.startswith(r_path):
            return r_req
    return None


def authorize_route(
    listener_mode: str,
    method: str,
    pathname: str,
    *,
    granted_scopes: Sequence[str] = (),
) -> Dict[str, Any]:
    """Evaluates Default-Deny authorization against `SCOPE_ROUTE_RULES`."""
    lm = str(listener_mode or "").strip().lower()
    req = lookup_route_requirement(lm, method, pathname)
    if req is None:
        if lm == "hub":
            return {"ok": False, "status": 403, "error": "hub_route_not_allowed", "required": ""}
        return {"ok": False, "status": 404, "error": "not_found", "required": ""}
    if req == DENY_LOCAL_HUB_ONLY:
        return {"ok": False, "status": 403, "error": "local_hub_only", "required": req}
    if req == PUBLIC_ACCESS:
        return {"ok": True, "status": 200, "error": "", "required": PUBLIC_ACCESS}
    granted = {str(s).strip() for s in granted_scopes if str(s).strip()}
    if req in granted:
        return {"ok": True, "status": 200, "error": "", "required": req}
    return {"ok": False, "status": 403, "error": "scope_denied", "required": req}


def mask_hub_token(token: str) -> str:
    tok = str(token or "").strip()
    if not tok:
        return ""
    if len(tok) <= 14:
        return tok[:3] + "..." + tok[-2:]
    return tok[:12] + "..." + tok[-4:]


def _valid_port_str(port_str: Optional[str]) -> bool:
    if not port_str:
        return True
    try:
        p = int(port_str)
        return 1 <= p <= 65535
    except ValueError:
        return False


def is_valid_loopback_host_header(host_header: str, *, allow_localhost: bool = False) -> bool:
    """Strictly validates the HTTP `Host` header against loopback addresses (blocks DNS rebinding)."""
    raw = str(host_header or "").strip().lower()
    if not raw:
        return False
    m4 = _IPV4_LOOPBACK_HOST_RE.match(raw)
    if m4:
        return _valid_port_str(m4.group(1))
    m6 = _IPV6_LOOPBACK_HOST_RE.match(raw)
    if m6:
        return _valid_port_str(m6.group(1))
    if allow_localhost:
        ml = _LOCALHOST_HOST_RE.match(raw)
        if ml:
            return _valid_port_str(ml.group(1))
    return False


def classify_hub_origin(
    origin_header: str,
    *,
    extra_origins: Sequence[str] = (),
) -> Tuple[bool, str, str]:
    """Classifies `Origin` returning `(allowed, echo_origin, origin_kind)`.

    `origin_kind` is one of: `"absent"`, `"null"`, `"loopback"`, `"whitelisted"`, `"rejected"`.
    """
    raw = str(origin_header or "").strip()
    if not raw:
        return True, "", "absent"
    if raw.lower() == "null":
        return True, "", "null"

    extra_norm = {str(o).strip().rstrip("/").lower() for o in extra_origins if str(o).strip()}
    if raw.rstrip("/").lower() in extra_norm:
        return True, raw, "whitelisted"

    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return False, "", "rejected"

    if parsed.scheme not in ("http", "https"):
        return False, "", "rejected"
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return False, "", "rejected"

    hostname = (parsed.hostname or "").lower()
    if hostname in ("127.0.0.1", "localhost", "::1"):
        try:
            port = parsed.port
        except ValueError:
            return False, "", "rejected"
        if port is not None and not (1 <= port <= 65535):
            return False, "", "rejected"
        return True, raw, "loopback"

    return False, "", "rejected"


def is_allowed_hub_origin(
    origin_header: str,
    *,
    extra_origins: Sequence[str] = (),
) -> Tuple[bool, str]:
    """Validates `Origin` for local hub calls (backward-compatible 2-tuple wrapper)."""
    ok, echo_origin, _kind = classify_hub_origin(origin_header, extra_origins=extra_origins)
    return ok, echo_origin


def extract_hub_token(auth_header: str = "", alt_header: str = "") -> str:
    """Extracts Bearer token from `Authorization` or `X-Loci-Hub-Token`."""
    auth = str(auth_header or "").strip()
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    alt = str(alt_header or "").strip()
    return alt


class LocalHubConfigStore:
    """Thread-safe persistent configuration and Bearer token store for the Local HTTP Hub."""

    def __init__(self, path: Path | str = DEFAULT_LOCAL_HUB_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self.ensure_initialized()

    def _default_payload(self) -> Dict[str, Any]:
        ts = now_iso()
        return {
            "version": 1,
            "enabled": True,
            "host": DEFAULT_LOCAL_HUB_HOST,
            "port": DEFAULT_LOCAL_HUB_PORT,
            "token": generate_hub_token(),
            "admin_token": generate_admin_token(),
            "allowed_origins": [],
            "allow_localhost_host": False,
            "created_at": ts,
            "updated_at": ts,
        }

    def _save_unlocked(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self.path, data)
        if os.name != "nt":
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def ensure_initialized(self) -> Dict[str, Any]:
        with self._lock:
            if self.path.is_file():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and str(raw.get("token") or "").strip():
                        changed = False
                        if "enabled" not in raw:
                            raw["enabled"] = True
                            changed = True
                        if not str(raw.get("host") or "").strip():
                            raw["host"] = DEFAULT_LOCAL_HUB_HOST
                            changed = True
                        if not isinstance(raw.get("port"), int) or not (1 <= int(raw["port"]) <= 65535):
                            raw["port"] = DEFAULT_LOCAL_HUB_PORT
                            changed = True
                        if not isinstance(raw.get("allowed_origins"), list):
                            raw["allowed_origins"] = []
                            changed = True
                        if not str(raw.get("admin_token") or "").strip():
                            raw["admin_token"] = generate_admin_token()
                            changed = True
                        if "allow_localhost_host" not in raw:
                            raw["allow_localhost_host"] = False
                            changed = True
                        if changed:
                            raw["updated_at"] = now_iso()
                            self._save_unlocked(raw)
                        return dict(raw)
                except Exception:
                    pass
            payload = self._default_payload()
            self._save_unlocked(payload)
            return dict(payload)

    def load(self) -> Dict[str, Any]:
        return self.ensure_initialized()

    def get_token(self) -> str:
        return str(self.load().get("token") or "").strip()

    def get_admin_token(self) -> str:
        return str(self.load().get("admin_token") or "").strip()

    def rotate_token(self) -> Dict[str, Any]:
        with self._lock:
            data = self._default_payload()
            if self.path.is_file():
                try:
                    old = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(old, dict):
                        data.update(old)
                except Exception:
                    pass
            data["token"] = generate_hub_token()
            if not str(data.get("admin_token") or "").strip():
                data["admin_token"] = generate_admin_token()
            data["updated_at"] = now_iso()
            self._save_unlocked(data)
            return {
                "ok": True,
                "token": data["token"],
                "token_masked": mask_hub_token(data["token"]),
                "updated_at": data["updated_at"],
            }

    def rotate_admin_token(self) -> Dict[str, Any]:
        with self._lock:
            data = self._default_payload()
            if self.path.is_file():
                try:
                    old = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(old, dict):
                        data.update(old)
                except Exception:
                    pass
            data["admin_token"] = generate_admin_token()
            data["updated_at"] = now_iso()
            self._save_unlocked(data)
            return {
                "ok": True,
                "admin_token": data["admin_token"],
                "admin_token_masked": mask_hub_token(data["admin_token"]),
                "updated_at": data["updated_at"],
            }

    def verify_token(self, candidate: str) -> bool:
        expected = self.get_token()
        return constant_time_token_equals(candidate, expected)

    def verify_admin_token(self, candidate: str) -> bool:
        expected = self.get_admin_token()
        return constant_time_token_equals(candidate, expected)

    def validate_admin_request(
        self,
        *,
        headers: Mapping[str, str],
        require_token: bool = True,
    ) -> Dict[str, Any]:
        """Triple-locked guard for `hub:admin` routes.

        1. Strict loopback `Host` header (blocks DNS rebinding).
        2. Hard-rejects ANY proxy forwarding header (`Forwarded`, `X-Forwarded-*`,
           `CF-Connecting-IP`, `CF-Visitor`, `True-Client-IP`, `X-Real-IP`) with 403.
        3. Requires dedicated `admin_token` (`loci_admin_*`); regular `loci_hub_*` tokens fail.
        """
        cfg = self.load()
        allow_lh = bool(cfg.get("allow_localhost_host", False))
        hget = lambda name: next(
            (str(v).strip() for k, v in headers.items() if str(k).lower() == name.lower()),
            "",
        )
        host_header = hget("Host")
        origin_header = hget("Origin")

        if not is_valid_loopback_host_header(host_header, allow_localhost=allow_lh):
            return {
                "ok": False,
                "status": 403,
                "error": "invalid_host",
                "diagnostics": {"host_ok": False, "proxy_headers": [], "admin_token_ok": False},
            }

        proxy_hdrs = find_proxy_headers(headers)
        if proxy_hdrs:
            return {
                "ok": False,
                "status": 403,
                "error": "proxy_header_rejected",
                "diagnostics": {
                    "host_ok": True,
                    "proxy_headers": proxy_hdrs,
                    "admin_token_ok": False,
                    "hint": "hub:admin routes reject proxied/forwarded requests unconditionally.",
                },
            }

        # Admin routes never accept opted-in external allowed_origins.
        origin_ok, _echo, origin_kind = classify_hub_origin(origin_header, extra_origins=())
        if not origin_ok:
            return {
                "ok": False,
                "status": 403,
                "error": "origin_not_allowed",
                "diagnostics": {
                    "host_ok": True,
                    "origin_ok": False,
                    "origin_kind": origin_kind,
                    "admin_token_ok": False,
                },
            }

        if not require_token:
            return {
                "ok": True,
                "status": 200,
                "error": "",
                "diagnostics": {"host_ok": True, "origin_ok": True, "proxy_headers": [], "admin_token_ok": False},
            }

        expected_admin = str(cfg.get("admin_token") or "").strip()
        if not expected_admin:
            return {
                "ok": False,
                "status": 401,
                "error": "admin_token_not_configured",
                "diagnostics": {"host_ok": True, "origin_ok": True, "proxy_headers": [], "admin_token_ok": False},
            }

        cand = extract_admin_token(
            auth_header=hget("Authorization"),
            alt_header=hget("X-Loci-Admin-Token"),
        )
        if not cand:
            return {
                "ok": False,
                "status": 401,
                "error": "missing_admin_token",
                "diagnostics": {"host_ok": True, "origin_ok": True, "proxy_headers": [], "admin_token_ok": False},
            }
        if not constant_time_token_equals(cand, expected_admin):
            return {
                "ok": False,
                "status": 401,
                "error": "invalid_admin_token",
                "diagnostics": {"host_ok": True, "origin_ok": True, "proxy_headers": [], "admin_token_ok": False},
            }
        return {
            "ok": True,
            "status": 200,
            "error": "",
            "diagnostics": {"host_ok": True, "origin_ok": True, "proxy_headers": [], "admin_token_ok": True},
        }

    def get_allowed_origins(self) -> List[str]:
        return list(self.load().get("allowed_origins") or [])

    def set_allowed_origins(
        self,
        origins: Sequence[str],
        *,
        strict: bool = True,
        allow_insecure_http: bool = False,
    ) -> List[str]:
        cleaned: List[str] = []
        seen = set()
        for item in origins:
            raw = str(item or "").strip()
            if not raw:
                continue
            if strict:
                val = normalize_allowed_origin(raw, allow_insecure_http=allow_insecure_http)
            else:
                val = raw.rstrip("/")
            if val and val.lower() not in seen:
                seen.add(val.lower())
                cleaned.append(val)
        with self._lock:
            data = self.ensure_initialized()
            data["allowed_origins"] = cleaned
            data["updated_at"] = now_iso()
            self._save_unlocked(data)
        return cleaned

    def validate_request(
        self,
        *,
        host_header: str,
        origin_header: str = "",
        auth_header: str = "",
        alt_token_header: str = "",
        require_token: bool = True,
    ) -> Dict[str, Any]:
        cfg = self.load()
        allow_lh = bool(cfg.get("allow_localhost_host", False))
        extra_origins = list(cfg.get("allowed_origins") or [])

        host_ok = is_valid_loopback_host_header(host_header, allow_localhost=allow_lh)
        if not host_ok:
            return {
                "ok": False,
                "status": 403,
                "error": "invalid_host",
                "echo_origin": "",
                "token_ok": False,
                "origin_kind": "unknown",
                "diagnostics": {
                    "host_ok": False,
                    "origin_ok": False,
                    "token_ok": False,
                    "origin_kind": "unknown",
                    "preflight_enforced": True,
                    "hint": "Use 127.0.0.1 explicitly instead of external or aliased hostnames.",
                },
            }

        origin_ok, echo_origin, origin_kind = classify_hub_origin(
            origin_header,
            extra_origins=extra_origins,
        )
        if not origin_ok:
            return {
                "ok": False,
                "status": 403,
                "error": "origin_not_allowed",
                "echo_origin": "",
                "token_ok": False,
                "origin_kind": origin_kind,
                "diagnostics": {
                    "host_ok": True,
                    "origin_ok": False,
                    "token_ok": False,
                    "origin_kind": origin_kind,
                    "preflight_enforced": True,
                    "hint": "Only local loopback origins, empty/null iframe origins (with token), or explicitly opted-in allowed_origins are permitted.",
                },
            }

        cand = extract_hub_token(auth_header, alt_token_header)
        token_present = bool(cand)
        token_ok = self.verify_token(cand) if token_present else False
        origin_warning = (
            "Origin 'null' detected; custom token header is mandatory and CORS origin is never echoed."
            if origin_kind == "null"
            else ""
        )

        if require_token and not token_ok:
            err = "missing_hub_token" if not token_present else "invalid_hub_token"
            return {
                "ok": False,
                "status": 401,
                "error": err,
                "echo_origin": echo_origin,
                "token_ok": False,
                "origin_kind": origin_kind,
                "diagnostics": {
                    "host_ok": True,
                    "origin_ok": True,
                    "token_ok": False,
                    "origin_kind": origin_kind,
                    "preflight_enforced": True,
                    "origin_warning": origin_warning,
                    "hint": "Copy the persistent Local Hub Bearer token from Persona Stage and paste it into the addon settings.",
                },
            }

        diag_ok: Dict[str, Any] = {
            "host_ok": True,
            "origin_ok": True,
            "token_ok": token_ok,
            "origin_kind": origin_kind,
            "preflight_enforced": True,
            "hint": "",
        }
        if origin_warning:
            diag_ok["origin_warning"] = origin_warning

        return {
            "ok": True,
            "status": 200,
            "error": "",
            "echo_origin": echo_origin,
            "token_ok": token_ok,
            "token_present": token_present,
            "origin_kind": origin_kind,
            "diagnostics": diag_ok,
        }


__all__ = [
    "ADMIN_TOKEN_PREFIX",
    "ALL_SCOPES",
    "DEFAULT_LOCAL_HUB_HOST",
    "DEFAULT_LOCAL_HUB_PATH",
    "DEFAULT_LOCAL_HUB_PORT",
    "DENY_LOCAL_HUB_ONLY",
    "KNOWN_ALLOWED_ORIGIN_PRESETS",
    "LocalHubConfigStore",
    "PROXY_FORWARD_HEADERS",
    "PUBLIC_ACCESS",
    "REMOTE_DEFAULT_SCOPES",
    "SCOPE_BRIDGE_REGISTER",
    "SCOPE_CHAT_CREATE",
    "SCOPE_HUB_ADMIN",
    "SCOPE_PALACE_READ",
    "SCOPE_PALACE_WRITE",
    "SCOPE_PERSONA_MODEL",
    "SCOPE_PERSONA_SWITCH",
    "SCOPE_ROUTE_RULES",
    "SCOPE_STAGE_READ",
    "TOKEN_PREFIX",
    "authorize_route",
    "classify_hub_origin",
    "constant_time_token_equals",
    "extract_admin_token",
    "extract_hub_token",
    "find_proxy_headers",
    "generate_admin_token",
    "generate_hub_token",
    "has_proxy_headers",
    "is_allowed_hub_origin",
    "is_valid_loopback_host_header",
    "lookup_route_requirement",
    "mask_hub_token",
    "normalize_allowed_origin",
]
