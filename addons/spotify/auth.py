"""PKCE OAuth 2.0 auth, local config, and token lifecycle for the private Spotify addon.

Strictly follows the Spotify Web API Personal Tier guidelines:
- Authorization Code with PKCE (`S256`), no Client Secret stored or required.
- Explicit loopback Redirect URI validation (`127.0.0.1` / `[::1]` with port, never `localhost` or wildcards).
- Cryptographic `state` verification on callback (`hmac.compare_digest`).
- Least-privilege default scopes: playback read/modify + playlist read/modify (private & public).
- Atomic local token storage (`tokens.local.json`) with 6-month refresh lifetime awareness.
- On `invalid_grant` refresh failure, discards stored tokens and requests re-authorization.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

ADDON_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = ADDON_DIR / "config.local.json"
DEFAULT_TOKENS_PATH = ADDON_DIR / "tokens.local.json"

DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
PLAYLIST_MODIFY_SCOPES = (
    "playlist-modify-private",
    "playlist-modify-public",
)
DEFAULT_SCOPES = (
    "user-read-playback-state",
    "user-modify-playback-state",
    "playlist-read-private",
    *PLAYLIST_MODIFY_SCOPES,
)
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
REFRESH_TOKEN_WARN_DAYS = 165
REFRESH_TOKEN_MAX_DAYS = 180
HTTP_TIMEOUT_SEC = 10.0

TokenHttpPost = Callable[[str, bytes, Dict[str, str], float], Tuple[int, Dict[str, str], bytes]]


class SpotifyAuthError(RuntimeError):
    """Raised when configuration, OAuth authorization, or token refresh fails."""

    def __init__(self, message: str, *, code: str = "auth_error", reauth_required: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.reauth_required = reauth_required


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def validate_redirect_uri(raw_uri: str) -> str:
    """Validates Spotify Redirect URI rules (explicit loopback IP + port, no localhost/wildcards)."""
    uri = str(raw_uri or "").strip()
    if not uri:
        raise SpotifyAuthError("Redirect URI가 비어 있습니다.", code="invalid_redirect_uri")
    if "*" in uri:
        raise SpotifyAuthError("Redirect URI에는 와일드카드(*)를 사용할 수 없습니다.", code="invalid_redirect_uri")
    parsed = urllib.parse.urlparse(uri)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise SpotifyAuthError(f"유효하지 않은 Redirect URI입니다: {uri}", code="invalid_redirect_uri")
    if host == "localhost":
        raise SpotifyAuthError(
            "Spotify 보안 정책상 'localhost'는 Redirect URI로 사용할 수 없습니다. "
            "'http://127.0.0.1:8888/callback'처럼 명시적 루프백 IP를 사용하십시오.",
            code="invalid_redirect_uri",
        )
    if parsed.fragment:
        raise SpotifyAuthError("Redirect URI에는 fragment(#...)를 포함할 수 없습니다.", code="invalid_redirect_uri")

    is_loopback = False
    try:
        is_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        is_loopback = False

    if scheme == "http":
        if not is_loopback:
            raise SpotifyAuthError(
                "HTTP Redirect URI는 루프백 IP(127.0.0.1 또는 [::1])에서만 허용됩니다.",
                code="invalid_redirect_uri",
            )
        if parsed.port is None:
            raise SpotifyAuthError(
                "루프백 Redirect URI에는 명시적 포트 번호가 필요합니다 (예: http://127.0.0.1:8888/callback).",
                code="invalid_redirect_uri",
            )
    elif scheme == "https":
        if is_loopback and parsed.port is None:
            raise SpotifyAuthError(
                "루프백 Redirect URI에는 명시적 포트 번호가 필요합니다.",
                code="invalid_redirect_uri",
            )
    else:
        raise SpotifyAuthError(f"지원하지 않는 Redirect URI 스킴입니다: {scheme}", code="invalid_redirect_uri")

    return uri


def normalize_scopes(raw: Any) -> Tuple[str, ...]:
    if raw is None or raw == "":
        return DEFAULT_SCOPES
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace(",", " ").split() if p.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = [str(p).strip() for p in raw if str(p).strip()]
    else:
        return DEFAULT_SCOPES
    seen = []
    for p in parts:
        if p not in seen:
            seen.append(p)
    return tuple(seen) if seen else DEFAULT_SCOPES


@dataclass(frozen=True)
class SpotifyConfig:
    client_id: str
    redirect_uri: str = DEFAULT_REDIRECT_URI
    scopes: Tuple[str, ...] = DEFAULT_SCOPES
    market: str = ""
    config_path: Path = DEFAULT_CONFIG_PATH
    tokens_path: Path = DEFAULT_TOKENS_PATH

    @property
    def configured(self) -> bool:
        return bool(self.client_id.strip())


def load_spotify_config(
    config_path: Optional[Path | str] = None,
    tokens_path: Optional[Path | str] = None,
    env: Optional[Dict[str, str]] = None,
) -> SpotifyConfig:
    cfg_file = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    tok_file = Path(tokens_path) if tokens_path else DEFAULT_TOKENS_PATH
    env_map = env if env is not None else os.environ

    raw: Dict[str, Any] = {}
    if cfg_file.is_file():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except Exception as exc:
            raise SpotifyAuthError(f"Spotify 설정 파일 파싱 실패 ({cfg_file}): {exc}", code="invalid_config")

    client_id = str(env_map.get("SPOTIFY_CLIENT_ID") or raw.get("client_id") or "").strip()
    redirect_raw = str(env_map.get("SPOTIFY_REDIRECT_URI") or raw.get("redirect_uri") or DEFAULT_REDIRECT_URI).strip()
    redirect_uri = validate_redirect_uri(redirect_raw)
    scopes_raw = env_map.get("SPOTIFY_SCOPES") or raw.get("scopes")
    scopes = normalize_scopes(scopes_raw)
    market = str(env_map.get("SPOTIFY_MARKET") or raw.get("market") or "").strip().upper()
    if market and (len(market) != 2 or not market.isalpha()):
        raise SpotifyAuthError(f"market은 ISO 3166-1 alpha-2 두 글자 코드여야 합니다: {market}", code="invalid_config")

    return SpotifyConfig(
        client_id=client_id,
        redirect_uri=redirect_uri,
        scopes=scopes,
        market=market,
        config_path=cfg_file,
        tokens_path=tok_file,
    )


def ensure_config_template(config_path: Path = DEFAULT_CONFIG_PATH) -> Path:
    if not config_path.exists():
        _atomic_write_json(
            config_path,
            {
                "client_id": "",
                "redirect_uri": DEFAULT_REDIRECT_URI,
                "scopes": list(DEFAULT_SCOPES),
                "market": "KR",
            },
        )
    return config_path


def generate_pkce_pair(length: int = 64) -> Tuple[str, str]:
    """Generates RFC 7636 PKCE verifier and S256 code challenge."""
    length = max(43, min(128, int(length)))
    verifier = secrets.token_urlsafe(length)[:length]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(
    *,
    client_id: str,
    redirect_uri: str,
    scopes: Tuple[str, ...],
    state: str,
    code_challenge: str,
    show_dialog: bool = False,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "scope": " ".join(scopes),
        "redirect_uri": validate_redirect_uri(redirect_uri),
        "state": state,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
    }
    if show_dialog:
        params["show_dialog"] = "true"
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def _default_form_post(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), {k.lower(): v for k, v in resp.headers.items()}, resp.read(65536)
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read(65536)
        except Exception:
            err_body = b""
        return int(exc.code), {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}, err_body


class SpotifyTokenStore:
    """Thread-safe local PKCE token loader, refresher, and invalidation guard."""

    def __init__(
        self,
        config: SpotifyConfig,
        *,
        post_fn: Optional[TokenHttpPost] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.config = config
        self._post: TokenHttpPost = post_fn or _default_form_post
        self._clock: Callable[[], float] = clock or time.time
        self._lock = threading.Lock()

    def load(self) -> Dict[str, Any]:
        if not self.config.tokens_path.is_file():
            return {}
        try:
            data = json.loads(self.config.tokens_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save(self, payload: Dict[str, Any]) -> None:
        _atomic_write_json(self.config.tokens_path, payload)

    def clear(self) -> bool:
        existed = self.config.tokens_path.exists()
        try:
            self.config.tokens_path.unlink(missing_ok=True)
        except OSError:
            pass
        return existed

    def granted_scopes(self) -> Optional[Tuple[str, ...]]:
        """Returns scopes recorded in stored tokens, or None if unavailable/unrecorded."""
        tokens = self.load()
        raw = str(tokens.get("scope") or "").strip()
        if not raw:
            return None
        seen = []
        for part in raw.split():
            if part not in seen:
                seen.append(part)
        return tuple(seen) if seen else None

    def _parse_token_response(
        self,
        code: int,
        raw_body: bytes,
        *,
        existing: Optional[Dict[str, Any]] = None,
        is_refresh: bool = False,
    ) -> Dict[str, Any]:
        try:
            data = json.loads(raw_body.decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}

        if code != 200:
            err = str(data.get("error") or f"http_{code}")
            desc = str(data.get("error_description") or "").strip()
            if err == "invalid_grant":
                if is_refresh:
                    self.clear()
                    raise SpotifyAuthError(
                        "Spotify 리프레시 토큰이 만료되었거나 폐기되었습니다(invalid_grant). "
                        "저장된 토큰을 삭제했습니다. `py -3 addons/spotify/auth.py`로 다시 인증하십시오.",
                        code="invalid_grant",
                        reauth_required=True,
                    )
                raise SpotifyAuthError(
                    f"Spotify 인증 코드 교환 실패(invalid_grant): {desc or '코드가 만료되었거나 이미 사용되었습니다.'}",
                    code="invalid_grant",
                    reauth_required=True,
                )
            if err == "invalid_client":
                raise SpotifyAuthError(
                    "Spotify Client ID가 올바르지 않습니다(invalid_client). config.local.json을 확인하십시오.",
                    code="invalid_client",
                )
            if err == "unsupported_grant_type":
                raise SpotifyAuthError(
                    f"지원되지 않는 grant_type 요청입니다: {desc or err}",
                    code="unsupported_grant_type",
                )
            raise SpotifyAuthError(
                f"Spotify 토큰 요청 실패 (HTTP {code}, {err}): {desc or '상세 정보 없음'}",
                code=err,
            )

        now = self._clock()
        access_token = str(data.get("access_token") or "").strip()
        if not access_token:
            raise SpotifyAuthError("Spotify 토큰 응답에 access_token이 없습니다.", code="missing_access_token")
        expires_in = max(60, int(data.get("expires_in") or 3600))
        refresh_token = str(data.get("refresh_token") or (existing or {}).get("refresh_token") or "").strip()
        authorized_at = float((existing or {}).get("authorized_at") or now) if is_refresh else now
        scope_str = str(data.get("scope") or (existing or {}).get("scope") or " ".join(self.config.scopes)).strip()
        saved = {
            "client_id": self.config.client_id,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": str(data.get("token_type") or "Bearer"),
            "scope": scope_str,
            "expires_at": now + expires_in,
            "authorized_at": authorized_at,
            "updated_at": now,
        }
        self.save(saved)
        return saved

    def exchange_code(self, *, code: str, code_verifier: str, redirect_uri: str) -> Dict[str, Any]:
        if not self.config.configured:
            raise SpotifyAuthError(
                f"Spotify Client ID가 설정되지 않았습니다. {self.config.config_path}에 client_id를 입력하십시오.",
                code="not_configured",
            )
        form = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": validate_redirect_uri(redirect_uri),
                "client_id": self.config.client_id,
                "code_verifier": code_verifier,
            }
        ).encode("ascii")
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        try:
            status, _hdrs, body = self._post(TOKEN_URL, form, headers, HTTP_TIMEOUT_SEC)
        except Exception as exc:
            raise SpotifyAuthError(f"Spotify 토큰 엔드포인트 네트워크 오류 ({type(exc).__name__}): {exc}", code="network_error")
        return self._parse_token_response(status, body, is_refresh=False)

    def refresh_access_token(self) -> Dict[str, Any]:
        with self._lock:
            return self._refresh_locked()

    def _refresh_locked(self) -> Dict[str, Any]:
        if not self.config.configured:
            raise SpotifyAuthError(
                f"Spotify Client ID가 설정되지 않았습니다. {self.config.config_path}에 client_id를 입력하십시오.",
                code="not_configured",
            )
        tokens = self.load()
        refresh_token = str(tokens.get("refresh_token") or "").strip()
        if not refresh_token:
            raise SpotifyAuthError(
                "저장된 Spotify 리프레시 토큰이 없습니다. `py -3 addons/spotify/auth.py`로 먼저 로그인하십시오.",
                code="not_authorized",
                reauth_required=True,
            )
        form = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.config.client_id,
            }
        ).encode("ascii")
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        try:
            status, _hdrs, body = self._post(TOKEN_URL, form, headers, HTTP_TIMEOUT_SEC)
        except Exception as exc:
            raise SpotifyAuthError(f"Spotify 토큰 갱신 네트워크 오류 ({type(exc).__name__}): {exc}", code="network_error")
        return self._parse_token_response(status, body, existing=tokens, is_refresh=True)

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            tokens = self.load()
            if not tokens:
                raise SpotifyAuthError(
                    "Spotify 인증 정보가 없습니다. `py -3 addons/spotify/auth.py`를 실행해 로그인하십시오.",
                    code="not_authorized",
                    reauth_required=True,
                )
            saved_cid = str(tokens.get("client_id") or "").strip()
            if saved_cid and self.config.client_id and saved_cid != self.config.client_id:
                raise SpotifyAuthError(
                    "저장된 토큰의 Client ID가 현재 config.local.json과 다릅니다. `py -3 addons/spotify/auth.py`로 다시 로그인하십시오.",
                    code="client_id_mismatch",
                    reauth_required=True,
                )
            now = self._clock()
            access = str(tokens.get("access_token") or "").strip()
            expires_at = float(tokens.get("expires_at") or 0.0)
            if not force_refresh and access and (expires_at - now) > 60.0:
                return access
            refreshed = self._refresh_locked()
            return str(refreshed["access_token"])

    def status_summary(self) -> Dict[str, Any]:
        tokens = self.load()
        now = self._clock()
        cfg_scopes = list(self.config.scopes)
        cfg_scope_set = set(cfg_scopes)
        missing_config_scopes = [s for s in DEFAULT_SCOPES if s not in cfg_scope_set]
        if not self.config.configured:
            return {
                "configured": False,
                "authorized": False,
                "config_path": str(self.config.config_path),
                "redirect_uri": self.config.redirect_uri,
                "scopes": cfg_scopes,
                "configured_scopes": cfg_scopes,
                "default_scopes": list(DEFAULT_SCOPES),
                "missing_config_scopes": missing_config_scopes,
                "missing_token_scopes": [],
                "missing_default_token_scopes": [],
                "scope_warning": "",
            }
        authorized = bool(tokens.get("refresh_token"))
        auth_at = float(tokens.get("authorized_at") or 0.0)
        age_days = round((now - auth_at) / 86400.0, 1) if auth_at > 0 else None
        lifetime_warning = ""
        if age_days is not None:
            if age_days >= REFRESH_TOKEN_MAX_DAYS:
                lifetime_warning = "리프레시 토큰이 6개월 수명 근처 또는 경과 상태입니다. 재인증을 권장합니다."
            elif age_days >= REFRESH_TOKEN_WARN_DAYS:
                lifetime_warning = f"리프레시 토큰 발급 후 {age_days}일 경과 (6개월 만료 임박)."
        granted = self.granted_scopes() if authorized else None
        granted_set = set(granted or ())
        missing_token_scopes = [s for s in cfg_scopes if s not in granted_set] if granted is not None else []
        missing_default_token_scopes = [s for s in DEFAULT_SCOPES if s not in granted_set] if granted is not None else []
        scope_warnings = []
        if missing_config_scopes:
            scope_warnings.append(
                f"config.local.json scopes에 기본 권한 누락({', '.join(missing_config_scopes)}). "
                "플레이리스트 쓰기 기능을 쓰려면 config.local.json에 추가한 뒤 `py -3 addons/spotify/auth.py --show-dialog`로 재인증하십시오."
            )
        if missing_token_scopes:
            scope_warnings.append(
                f"저장된 토큰에 설정 스코프 미반영({', '.join(missing_token_scopes)}). "
                "`py -3 addons/spotify/auth.py --show-dialog`로 재인증하십시오."
            )
        return {
            "configured": True,
            "authorized": authorized,
            "config_path": str(self.config.config_path),
            "tokens_path": str(self.config.tokens_path),
            "redirect_uri": self.config.redirect_uri,
            "scopes": sorted(granted_set) if granted is not None else cfg_scopes,
            "configured_scopes": cfg_scopes,
            "default_scopes": list(DEFAULT_SCOPES),
            "missing_config_scopes": missing_config_scopes,
            "missing_token_scopes": missing_token_scopes,
            "missing_default_token_scopes": missing_default_token_scopes,
            "scope_warning": " ".join(scope_warnings),
            "access_token_valid": bool(tokens.get("access_token")) and float(tokens.get("expires_at") or 0.0) > now + 60.0,
            "authorized_age_days": age_days,
            "lifetime_warning": lifetime_warning,
        }


def _open_browser(url: str) -> bool:
    opened = False
    try:
        opened = bool(webbrowser.open(url, new=2))
    except Exception:
        opened = False
    if not opened and sys.platform == "win32" and hasattr(os, "startfile"):
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            opened = True
        except Exception:
            opened = False
    return opened


def run_pkce_login(
    config: SpotifyConfig,
    *,
    timeout_sec: float = 180.0,
    open_browser: bool = True,
    show_dialog: bool = False,
) -> Dict[str, Any]:
    if not config.configured:
        ensure_config_template(config.config_path)
        raise SpotifyAuthError(
            f"먼저 {config.config_path} 파일의 client_id에 Spotify Developer Dashboard 앱의 Client ID를 입력하십시오.\n"
            f"Dashboard Redirect URIs에는 정확히 다음 주소를 등록하십시오: {config.redirect_uri}",
            code="not_configured",
        )

    redirect_uri = validate_redirect_uri(config.redirect_uri)
    parsed = urllib.parse.urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port
    expected_path = parsed.path or "/"
    if not ipaddress.ip_address(host).is_loopback or port is None:
        raise SpotifyAuthError(
            "대화형 로그인은 루프백 Redirect URI(http://127.0.0.1:PORT/callback)에서만 실행됩니다.",
            code="invalid_redirect_uri",
        )

    code_verifier, code_challenge = generate_pkce_pair(64)
    expected_state = secrets.token_urlsafe(32)
    result: Dict[str, Any] = {}
    done = threading.Event()

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            req = urllib.parse.urlparse(self.path)
            if req.path != expected_path:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Not found")
                return

            qs = urllib.parse.parse_qs(req.query)
            returned_state = (qs.get("state") or [""])[0]
            if not returned_state or not hmac.compare_digest(returned_state, expected_state):
                result["error"] = "CSRF state 파라미터가 일치하지 않습니다. 인증 요청을 거부했습니다."
                self._reply(400, "인증 실패: state 불일치. 이 창을 닫고 다시 시도하십시오.")
                done.set()
                return

            err = (qs.get("error") or [""])[0]
            if err:
                err_map = {
                    "access_denied": "사용자가 권한 승인을 거부했습니다.",
                    "invalid_scope": "요청한 스코프가 유효하지 않습니다.",
                    "server_error": "Spotify 서버 내부 오류입니다. 잠시 후 다시 시도하십시오.",
                }
                result["error"] = err_map.get(err, f"Spotify 인증 오류: {err}")
                self._reply(400, f"인증 실패 ({err}). 이 창을 닫으십시오.")
                done.set()
                return

            code = (qs.get("code") or [""])[0]
            if not code:
                result["error"] = "콜백에 인증 코드(code)가 없습니다."
                self._reply(400, "인증 실패: code 누락. 이 창을 닫으십시오.")
                done.set()
                return

            result["code"] = code
            self._reply(200, "Spotify 인증이 완료되었습니다. 이 브라우저 창을 닫고 터미널로 돌아가십시오.")
            done.set()

        def _reply(self, status: int, text: str) -> None:
            html = (
                "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
                "<title>Spotify Auth</title>"
                "<style>body{background:#101010;color:#f2f2f2;font-family:sans-serif;padding:40px;}"
                "p{font-size:16px;color:#00d992;}</style></head>"
                f"<body><p>{text}</p></body></html>"
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    try:
        server = http.server.HTTPServer((host, port), _CallbackHandler)
    except OSError as exc:
        raise SpotifyAuthError(
            f"로컬 콜백 서버 바인딩 실패 ({host}:{port}): {exc}",
            code="bind_failed",
        )

    auth_url = build_authorize_url(
        client_id=config.client_id,
        redirect_uri=redirect_uri,
        scopes=config.scopes,
        state=expected_state,
        code_challenge=code_challenge,
        show_dialog=show_dialog,
    )

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        print(f"Redirect URI: {redirect_uri}")
        print(f"요청 스코프: {' '.join(config.scopes)}")
        missing_defaults = [s for s in DEFAULT_SCOPES if s not in set(config.scopes)]
        if missing_defaults:
            print(
                f"[안내] config.local.json에 기본 스코프 일부가 빠져 있습니다({', '.join(missing_defaults)}). "
                "플레이리스트 쓰기 권한이 필요하면 설정 파일의 scopes를 수정한 뒤 --show-dialog로 재인증하십시오."
            )
        print("브라우저에서 Spotify 로그인 및 권한 승인을 진행하십시오.")
        if not open_browser or not _open_browser(auth_url):
            print(f"\n브라우저가 자동으로 열리지 않으면 아래 주소를 직접 여십시오:\n{auth_url}\n")
        else:
            print(f"(자동으로 열리지 않을 경우: {auth_url})")
        if not done.wait(timeout=timeout_sec):
            raise SpotifyAuthError("인증 대기 시간이 초과되었습니다.", code="timeout")
    finally:
        server.shutdown()
        server.server_close()

    if "error" in result:
        raise SpotifyAuthError(str(result["error"]), code="callback_error", reauth_required=True)

    store = SpotifyTokenStore(config)
    store.exchange_code(
        code=str(result["code"]),
        code_verifier=code_verifier,
        redirect_uri=redirect_uri,
    )
    return store.status_summary()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Private Spotify PKCE OAuth helper")
    parser.add_argument("--config", default=None, help="Path to config.local.json")
    parser.add_argument("--tokens", default=None, help="Path to tokens.local.json")
    parser.add_argument("--status", action="store_true", help="Show config and token status without logging in")
    parser.add_argument("--logout", action="store_true", help="Delete stored local tokens")
    parser.add_argument("--init-config", action="store_true", help="Create config.local.json template if missing")
    parser.add_argument("--no-browser", action="store_true", help="Print authorize URL without launching a browser")
    parser.add_argument("--show-dialog", action="store_true", help="Force Spotify consent dialog")
    parser.add_argument("--timeout", type=float, default=180.0, help="Callback wait timeout in seconds")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config) if args.config else DEFAULT_CONFIG_PATH
    if args.init_config:
        p = ensure_config_template(cfg_path)
        print(f"설정 템플릿 준비 완료: {p}")
        return 0

    try:
        config = load_spotify_config(config_path=cfg_path, tokens_path=args.tokens)
        store = SpotifyTokenStore(config)
        if args.logout:
            removed = store.clear()
            print("저장된 Spotify 토큰을 삭제했습니다." if removed else "삭제할 토큰 파일이 없습니다.")
            return 0
        if args.status:
            print(json.dumps(store.status_summary(), ensure_ascii=False, indent=2))
            return 0
        summary = run_pkce_login(
            config,
            timeout_sec=args.timeout,
            open_browser=not args.no_browser,
            show_dialog=args.show_dialog,
        )
        print("Spotify 인증 및 토큰 저장 완료:")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except SpotifyAuthError as exc:
        sys.stderr.write(f"[spotify-auth] {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
