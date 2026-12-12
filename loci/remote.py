"""Core SSOT remote gateway configuration store for Method of Loci.

Manages opt-in fixed-port remote listener settings (`data/remote_gateway.json`)
for LAN/VPN direct access (e.g. `192.168.x.x:8766`) or reverse tunnels such as
Cloudflare Tunnel + Cloudflare Zero Trust Access (`127.0.0.1:8766`).

Security invariants:
- Disabled by default (`enabled: false`).
- Defaults to `127.0.0.1` loopback; opt-in non-global bind hosts (RFC1918 LAN,
  Tailscale/CGNAT, link-local, or `0.0.0.0`/`::`) are validated via `ipaddress`.
- Uses 256-bit `secrets.token_urlsafe(32)` secret tokens compared via `hmac.compare_digest`.
- Derives signed HttpOnly session cookie values via HMAC-SHA256 so rotating the token
  immediately invalidates all existing remote sessions.
- Stored in gitignored `data/remote_gateway.json` (never committed).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import secrets
from pathlib import Path
from typing import Any, Dict, Optional

from .registry import _atomic_write_json
from .storage import DEFAULT_DB_PATH

DEFAULT_REMOTE_PATH = DEFAULT_DB_PATH.parent / "remote_gateway.json"
DEFAULT_REMOTE_HOST = "127.0.0.1"
DEFAULT_REMOTE_PORT = 8766
MIN_REMOTE_PORT = 1024
MAX_REMOTE_PORT = 65535
VALID_MODEL_TIERS = ("pro", "flash", "flash_lite")
SESSION_COOKIE_NAME = "loci_remote_session"
_SESSION_HMAC_MSG = b"method-of-loci:remote-session:v1"


def generate_remote_token() -> str:
    return secrets.token_urlsafe(32)


def derive_session_cookie(token: str) -> str:
    raw = str(token or "").strip()
    if not raw:
        return ""
    return hmac.new(raw.encode("utf-8"), _SESSION_HMAC_MSG, hashlib.sha256).hexdigest()


def mask_token(token: str) -> str:
    raw = str(token or "").strip()
    if not raw:
        return ""
    if len(raw) <= 10:
        return "*" * len(raw)
    return f"{raw[:5]}...{raw[-4:]}"


def _normalize_host(
    raw: Any,
    fallback: str = DEFAULT_REMOTE_HOST,
    *,
    strict: bool = False,
) -> str:
    text = str(raw or "").strip()
    if not text:
        if strict:
            raise ValueError("Host IP address must not be empty.")
        return fallback
    if text.lower() == "localhost":
        return "127.0.0.1"
    try:
        ip = ipaddress.ip_address(text)
    except ValueError as exc:
        if strict:
            raise ValueError(
                f"Invalid bind host '{text}'. Use 127.0.0.1, a local LAN/VPN IP (e.g. 192.168.1.34), or 0.0.0.0."
            ) from exc
        return fallback
    if ip.is_multicast or (ip.is_global and not ip.is_unspecified):
        if strict:
            raise ValueError(
                f"Refusing to bind public/multicast IP '{ip}'. Use 127.0.0.1, a local LAN/VPN IP, or 0.0.0.0."
            )
        return fallback
    return str(ip)


def _normalize_port(raw: Any, fallback: int = DEFAULT_REMOTE_PORT) -> int:
    try:
        port = int(raw)
    except Exception:
        return fallback
    if MIN_REMOTE_PORT <= port <= MAX_REMOTE_PORT:
        return port
    return fallback


class RemoteGatewayStore:
    """Thread-safe, process-safe SSOT store for fixed-port remote gateway config."""

    def __init__(self, config_path: Path | str = DEFAULT_REMOTE_PATH) -> None:
        self.config_path = Path(config_path)

    def mtime_ns(self) -> int:
        try:
            return self.config_path.stat().st_mtime_ns
        except OSError:
            return 0

    def load(self) -> Dict[str, Any]:
        raw: Dict[str, Any] = {}
        if self.config_path.is_file():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except Exception:
                raw = {}
        model = str(raw.get("default_model") or "pro").strip() or "pro"
        raw_aliases = raw.get("project_aliases")
        aliases: Dict[str, str] = {}
        if isinstance(raw_aliases, dict):
            for k, v in raw_aliases.items():
                kk = str(k or "").strip()[:160]
                vv = str(v or "").strip()[:80]
                if kk and vv:
                    aliases[kk] = vv
        return {
            "version": 1,
            "enabled": bool(raw.get("enabled", False)),
            "host": _normalize_host(raw.get("host"), DEFAULT_REMOTE_HOST, strict=False),
            "port": _normalize_port(raw.get("port"), DEFAULT_REMOTE_PORT),
            "token": str(raw.get("token") or "").strip(),
            "allow_new_chat": bool(raw.get("allow_new_chat", True)),
            "default_model": model,
            "default_project_id": str(raw.get("default_project_id") or "").strip(),
            "project_aliases": aliases,
        }

    def set_project_alias(self, project_id: str, alias: str) -> Dict[str, Any]:
        pid = str(project_id or "").strip()[:160]
        if not pid or pid == "outside-of-project":
            raise ValueError("Valid project_id is required.")
        cfg = self.load()
        aliases = dict(cfg.get("project_aliases") or {})
        cleaned = str(alias or "").strip()[:80]
        if cleaned:
            aliases[pid] = cleaned
        else:
            aliases.pop(pid, None)
        cfg["project_aliases"] = aliases
        _atomic_write_json(self.config_path, cfg)
        return {"ok": True, "project_id": pid, "alias": cleaned, "project_aliases": aliases}

    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        allow_new_chat: Optional[bool] = None,
        default_model: Optional[str] = None,
        default_project_id: Optional[str] = None,
        rotate_token: bool = False,
        token: Optional[str] = None,
    ) -> Dict[str, Any]:
        cfg = self.load()
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if host is not None:
            cfg["host"] = _normalize_host(host, DEFAULT_REMOTE_HOST, strict=True)
        if port is not None:
            p = int(port)
            if not (MIN_REMOTE_PORT <= p <= MAX_REMOTE_PORT):
                raise ValueError(f"Port must be between {MIN_REMOTE_PORT} and {MAX_REMOTE_PORT}.")
            cfg["port"] = p
        if allow_new_chat is not None:
            cfg["allow_new_chat"] = bool(allow_new_chat)
        if default_model is not None:
            cleaned_model = str(default_model).strip()
            cfg["default_model"] = cleaned_model or "pro"
        if default_project_id is not None:
            cfg["default_project_id"] = str(default_project_id).strip()
        if token is not None:
            cleaned_tok = str(token).strip()
            if len(cleaned_tok) < 16:
                raise ValueError("Remote token must be at least 16 characters.")
            cfg["token"] = cleaned_tok
        elif rotate_token or (cfg["enabled"] and not cfg["token"]):
            cfg["token"] = generate_remote_token()

        cfg["host"] = _normalize_host(cfg.get("host"), DEFAULT_REMOTE_HOST, strict=False)
        _atomic_write_json(self.config_path, cfg)
        return cfg

    def verify_token(self, candidate: str) -> bool:
        expected = self.load().get("token") or ""
        cand = str(candidate or "").strip()
        if not expected or not cand:
            return False
        return hmac.compare_digest(expected, cand)

    def verify_session_cookie(self, cookie_value: str) -> bool:
        expected_tok = self.load().get("token") or ""
        cand = str(cookie_value or "").strip()
        if not expected_tok or not cand:
            return False
        expected_cookie = derive_session_cookie(expected_tok)
        return hmac.compare_digest(expected_cookie, cand)

    def public_summary(self, *, include_token: bool = False) -> Dict[str, Any]:
        cfg = self.load()
        host = cfg["host"]
        if host in ("0.0.0.0", "::"):
            display_host = "127.0.0.1"
        elif ":" in host:
            display_host = f"[{host}]"
        else:
            display_host = host
        out: Dict[str, Any] = {
            "enabled": cfg["enabled"],
            "host": host,
            "port": cfg["port"],
            "local_url": f"http://{display_host}:{cfg['port']}",
            "token_configured": bool(cfg["token"]),
            "token_masked": mask_token(cfg["token"]),
            "allow_new_chat": cfg["allow_new_chat"],
            "default_model": cfg["default_model"],
            "default_project_id": cfg["default_project_id"],
            "project_aliases": dict(cfg.get("project_aliases") or {}),
            "config_path": str(self.config_path),
        }
        if include_token:
            out["token"] = cfg["token"]
        return out
