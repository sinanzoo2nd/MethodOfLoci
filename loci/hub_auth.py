"""Local HTTP Hub persistent Bearer token store and Host/Origin security guard.

Implements the Method of Loci v4 local hub security boundary:
- Fixed 127.0.0.1 / [::1] Host header verification (prevents DNS Rebinding).
- Local-only or empty/null Origin verification (supports RisuAI Plugin API v3 srcdoc iframe
  `nativeFetch` while blocking third-party web tab CSRF).
- Persistent cryptographically random Bearer token with constant-time validation.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .registry import _atomic_write_json
from .storage import DEFAULT_DB_PATH, now_iso

DEFAULT_LOCAL_HUB_PATH = DEFAULT_DB_PATH.parent / "local_hub.json"
DEFAULT_LOCAL_HUB_HOST = "127.0.0.1"
DEFAULT_LOCAL_HUB_PORT = 8765
TOKEN_PREFIX = "loci_hub_"

_IPV4_LOOPBACK_HOST_RE = re.compile(r"^127\.0\.0\.1(?::(\d{1,5}))?$")
_IPV6_LOOPBACK_HOST_RE = re.compile(r"^\[::1\](?::(\d{1,5}))?$")
_LOCALHOST_HOST_RE = re.compile(r"^localhost(?::(\d{1,5}))?$")


def generate_hub_token() -> str:
    return f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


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


def is_allowed_hub_origin(
    origin_header: str,
    *,
    extra_origins: Sequence[str] = (),
) -> Tuple[bool, str]:
    """Validates `Origin` for local hub calls.

    - Empty or `"null"` Origin (RisuAI v3 `srcdoc` iframe / server-side `nativeFetch`) is allowed
      without echoing a wildcard CORS header.
    - Explicit loopback HTTP origins (`http://127.0.0.1[:port]`, `http://localhost[:port]`,
      `http://[::1][:port]`) or user-whitelisted origins are allowed and echoed verbatim.
    - Any external web origin is rejected with 403.
    """
    raw = str(origin_header or "").strip()
    if not raw or raw.lower() == "null":
        return True, ""

    extra_norm = {str(o).strip().rstrip("/").lower() for o in extra_origins if str(o).strip()}
    if raw.rstrip("/").lower() in extra_norm:
        return True, raw

    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return False, ""

    if parsed.scheme not in ("http", "https"):
        return False, ""
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return False, ""

    hostname = (parsed.hostname or "").lower()
    if hostname in ("127.0.0.1", "localhost", "::1"):
        try:
            port = parsed.port
        except ValueError:
            return False, ""
        if port is not None and not (1 <= port <= 65535):
            return False, ""
        return True, raw

    return False, ""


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
        self._lock = threading.Lock()
        self.ensure_initialized()

    def _default_payload(self) -> Dict[str, Any]:
        ts = now_iso()
        return {
            "version": 1,
            "enabled": True,
            "host": DEFAULT_LOCAL_HUB_HOST,
            "port": DEFAULT_LOCAL_HUB_PORT,
            "token": generate_hub_token(),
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
            data["updated_at"] = now_iso()
            self._save_unlocked(data)
            return {
                "ok": True,
                "token": data["token"],
                "token_masked": mask_hub_token(data["token"]),
                "updated_at": data["updated_at"],
            }

    def verify_token(self, candidate: str) -> bool:
        expected = self.get_token()
        cand = str(candidate or "").strip()
        if not expected or not cand:
            return False
        return hmac.compare_digest(cand, expected)

    def set_allowed_origins(self, origins: Sequence[str]) -> List[str]:
        cleaned: List[str] = []
        seen = set()
        for item in origins:
            val = str(item or "").strip().rstrip("/")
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
                "diagnostics": {
                    "host_ok": False,
                    "origin_ok": False,
                    "token_ok": False,
                    "hint": "Use 127.0.0.1 explicitly instead of external or aliased hostnames.",
                },
            }

        origin_ok, echo_origin = is_allowed_hub_origin(origin_header, extra_origins=extra_origins)
        if not origin_ok:
            return {
                "ok": False,
                "status": 403,
                "error": "origin_not_allowed",
                "echo_origin": "",
                "token_ok": False,
                "diagnostics": {
                    "host_ok": True,
                    "origin_ok": False,
                    "token_ok": False,
                    "hint": "Only local loopback origins or empty/null iframe origins are permitted.",
                },
            }

        cand = extract_hub_token(auth_header, alt_token_header)
        token_present = bool(cand)
        token_ok = self.verify_token(cand) if token_present else False

        if require_token and not token_ok:
            err = "missing_hub_token" if not token_present else "invalid_hub_token"
            return {
                "ok": False,
                "status": 401,
                "error": err,
                "echo_origin": echo_origin,
                "token_ok": False,
                "diagnostics": {
                    "host_ok": True,
                    "origin_ok": True,
                    "token_ok": False,
                    "hint": "Copy the persistent Local Hub Bearer token from Persona Stage and paste it into the addon settings.",
                },
            }

        return {
            "ok": True,
            "status": 200,
            "error": "",
            "echo_origin": echo_origin,
            "token_ok": token_ok,
            "token_present": token_present,
            "diagnostics": {
                "host_ok": True,
                "origin_ok": True,
                "token_ok": token_ok,
                "hint": "",
            },
        }


__all__ = [
    "DEFAULT_LOCAL_HUB_HOST",
    "DEFAULT_LOCAL_HUB_PATH",
    "DEFAULT_LOCAL_HUB_PORT",
    "LocalHubConfigStore",
    "TOKEN_PREFIX",
    "extract_hub_token",
    "generate_hub_token",
    "is_allowed_hub_origin",
    "is_valid_loopback_host_header",
    "mask_hub_token",
]
