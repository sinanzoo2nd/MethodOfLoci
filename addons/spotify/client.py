"""Spotify Web API Personal Tier client (strictly scoped to open-api-schema-personal.yaml).

Implements:
- Endpoints verified exclusively against Spotify's Personal OpenAPI 3.0 specification.
- Short-TTL in-memory search cache (60s, max 32 entries) to reduce quota usage without persistent storage.
- Automatic single token refresh on HTTP 401.
- Detailed HTTP 403 troubleshooting (allowlist, owner Premium, scope, playback user Premium).
- HTTP 429 differentiation:
  - `reason == "QUOTA_EXCEEDED"`: never auto-retries; records endpoint cooldown and raises immediately.
  - Otherwise (rate limit): waits `Retry-After` (capped) and retries up to 3 times.
- No audio/track content persisted to SQLite or fed to AI training.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from .auth import DEFAULT_SCOPES, PLAYLIST_MODIFY_SCOPES, SpotifyAuthError, SpotifyTokenStore

logger = logging.getLogger(__name__)

API_BASE = "https://api.spotify.com/v1"
SEARCH_LIMIT_MIN = 1
SEARCH_LIMIT_MAX = 10  # Personal Tier cap enforced since Feb 2026
SEARCH_CACHE_TTL_SEC = 60.0
SEARCH_CACHE_MAX_ENTRIES = 32
RATE_LIMIT_MAX_RETRIES = 3
RATE_LIMIT_MAX_SLEEP_SEC = 10.0
DEFAULT_HTTP_TIMEOUT_SEC = 10.0
PLAYLIST_ITEMS_BATCH_MAX = 100
PLAYLIST_NAME_MAX_LEN = 100
PLAYLIST_DESCRIPTION_MAX_LEN = 300
NON_JSON_PREVIEW_MAX_CHARS = 120

VALID_SEARCH_TYPES = ("track", "album", "artist", "playlist")
VALID_REPEAT_STATES = ("track", "context", "off")
_SPOTIFY_URI_RE = re.compile(r"^spotify:(track|album|artist|playlist|episode|show):[A-Za-z0-9]+$")
_SPOTIFY_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9]+$")

ApiHttpFunc = Callable[[str, str, Dict[str, str], Optional[bytes], float], Tuple[int, Dict[str, str], bytes]]


class SpotifyApiError(RuntimeError):
    """Structured Spotify Web API error preserving HTTP status, reason, and Retry-After."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        reason: Optional[str] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.retry_after = retry_after


def _default_api_http(
    method: str,
    url: str,
    headers: Dict[str, str],
    body: Optional[bytes],
    timeout: float,
) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (
                int(getattr(resp, "status", 200)),
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(512 * 1024),
            )
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read(65536)
        except Exception:
            err_body = b""
        return int(exc.code), {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}, err_body


def _parse_retry_after(headers: Dict[str, str]) -> Optional[float]:
    raw = str(headers.get("retry-after") or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    return val if val >= 0 else None


def _parse_error_payload(raw: bytes) -> Tuple[str, Optional[str]]:
    if not raw:
        return "", None
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return "", None
    if not isinstance(parsed, dict):
        return "", None
    err = parsed.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or "").strip()
        reason = str(err.get("reason") or "").strip() or None
        return msg, reason
    if isinstance(err, str):
        return err.strip(), None
    return "", None


def _format_duration_ms(ms: Any) -> str:
    try:
        total_sec = max(0, int(ms) // 1000)
    except (TypeError, ValueError):
        return "0:00"
    mins, secs = divmod(total_sec, 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"


def _format_track_compact(item: Dict[str, Any]) -> Dict[str, Any]:
    artists = ", ".join(str(a.get("name") or "") for a in (item.get("artists") or []) if isinstance(a, dict))
    album_obj = item.get("album") if isinstance(item.get("album"), dict) else {}
    ext_urls = item.get("external_urls") if isinstance(item.get("external_urls"), dict) else {}
    return {
        "uri": str(item.get("uri") or ""),
        "name": str(item.get("name") or ""),
        "artists": artists,
        "album": str(album_obj.get("name") or ""),
        "duration": _format_duration_ms(item.get("duration_ms")),
        "duration_ms": item.get("duration_ms"),
        "url": str(ext_urls.get("spotify") or ""),
    }


def _format_search_results(payload: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = {}
    if isinstance(payload.get("tracks"), dict):
        out["tracks"] = [
            _format_track_compact(it) for it in (payload["tracks"].get("items") or []) if isinstance(it, dict)
        ]
    if isinstance(payload.get("albums"), dict):
        out["albums"] = [
            {
                "uri": str(it.get("uri") or ""),
                "name": str(it.get("name") or ""),
                "artists": ", ".join(str(a.get("name") or "") for a in (it.get("artists") or []) if isinstance(a, dict)),
                "release_date": str(it.get("release_date") or ""),
                "total_tracks": it.get("total_tracks"),
                "url": str((it.get("external_urls") or {}).get("spotify") or ""),
            }
            for it in (payload["albums"].get("items") or [])
            if isinstance(it, dict)
        ]
    if isinstance(payload.get("artists"), dict):
        out["artists"] = [
            {
                "uri": str(it.get("uri") or ""),
                "name": str(it.get("name") or ""),
                "url": str((it.get("external_urls") or {}).get("spotify") or ""),
            }
            for it in (payload["artists"].get("items") or [])
            if isinstance(it, dict)
        ]
    if isinstance(payload.get("playlists"), dict):
        out["playlists"] = [
            {
                "uri": str(it.get("uri") or ""),
                "name": str(it.get("name") or ""),
                "owner": str(((it.get("owner") or {}).get("display_name")) or ""),
                "url": str((it.get("external_urls") or {}).get("spotify") or ""),
            }
            for it in (payload["playlists"].get("items") or [])
            if isinstance(it, dict)
        ]
    return out


def validate_playlist_id(playlist: str) -> str:
    cleaned = str(playlist or "").strip()
    if cleaned.startswith("spotify:playlist:"):
        cleaned = cleaned.split(":", 2)[2].strip()
    elif "open.spotify.com/playlist/" in cleaned:
        parsed = urllib.parse.urlparse(cleaned)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "playlist":
            cleaned = parts[1].strip()
    if not cleaned or not _SPOTIFY_PLAYLIST_ID_RE.match(cleaned):
        raise SpotifyApiError(
            f"유효하지 않은 Spotify 플레이리스트 ID 또는 URI입니다: {playlist}",
            status=400,
        )
    return cleaned


def validate_spotify_uri(uri: str) -> str:
    cleaned = str(uri or "").strip()
    if not _SPOTIFY_URI_RE.match(cleaned):
        raise SpotifyApiError(
            f"유효하지 않은 Spotify URI입니다: {cleaned} (예: spotify:track:..., spotify:album:..., spotify:playlist:...)",
            status=400,
        )
    return cleaned


def _validate_playlist_item_uris(uris: Any) -> List[str]:
    if not isinstance(uris, (list, tuple)) or not uris:
        raise SpotifyApiError("uris는 비어 있지 않은 track 또는 episode URI 배열이어야 합니다.", status=400)
    validated: List[str] = []
    for raw in uris:
        clean = validate_spotify_uri(str(raw or ""))
        if not clean.startswith(("spotify:track:", "spotify:episode:")):
            raise SpotifyApiError(
                f"플레이리스트 항목 조작에는 track 또는 episode URI만 넣을 수 있습니다: {clean}",
                status=400,
            )
        validated.append(clean)
    return validated


def _truncate_preview(text: str, limit: int = NON_JSON_PREVIEW_MAX_CHARS) -> str:
    return " ".join(text.strip().split())[:limit]


class SpotifyClient:
    """Zero-dependency Spotify Web API client aligned with Personal Tier OpenAPI spec."""

    def __init__(
        self,
        token_store: SpotifyTokenStore,
        *,
        http_fn: Optional[ApiHttpFunc] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.tokens = token_store
        self._http: ApiHttpFunc = http_fn or _default_api_http
        self._clock: Callable[[], float] = clock or time.time
        self._sleep: Callable[[float], None] = sleep_fn or time.sleep
        self._lock = threading.Lock()
        self._quota_blocked_until: Dict[str, float] = {}
        self._search_cache: Dict[Tuple[str, str, int, str], Tuple[float, Dict[str, List[Dict[str, Any]]]]] = {}
        self._playlist_cache: Dict[Tuple[str, int, int, str], Tuple[float, Dict[str, Any]]] = {}

    def _check_quota_cooldown(self, endpoint_key: str) -> None:
        now = self._clock()
        with self._lock:
            until = self._quota_blocked_until.get(endpoint_key, 0.0)
            if until > now:
                remaining = int(until - now) + 1
                raise SpotifyApiError(
                    f"Spotify API 할당량(QUOTA_EXCEEDED) 보호 중입니다. '{endpoint_key}' 호출을 약 {remaining}초 후 다시 시도하십시오.",
                    status=429,
                    reason="QUOTA_EXCEEDED",
                    retry_after=float(remaining),
                )

    def _mark_quota_blocked(self, endpoint_key: str, retry_after: Optional[float]) -> None:
        wait_s = retry_after if (retry_after is not None and retry_after > 0) else 300.0
        with self._lock:
            self._quota_blocked_until[endpoint_key] = self._clock() + wait_s

    def _invalidate_playlist_cache(self, playlist_id: str) -> int:
        pid = str(playlist_id or "").strip()
        if not pid:
            return 0
        with self._lock:
            keys = [k for k in self._playlist_cache if k[0] == pid]
            for k in keys:
                self._playlist_cache.pop(k, None)
            return len(keys)

    def _scope_reauth_hint(self, missing_scopes: List[str]) -> str:
        cfg_set = set(self.tokens.config.scopes)
        missing_in_cfg = [s for s in missing_scopes if s not in cfg_set]
        if missing_in_cfg:
            return (
                f"config.local.json의 scopes에 {', '.join(missing_in_cfg)}을 추가한 뒤 "
                "`py -3 addons/spotify/auth.py --show-dialog`로 재인증하십시오."
            )
        return "`py -3 addons/spotify/auth.py --show-dialog`로 재인증하십시오."

    def _preflight_playlist_write_scope(self, *, required_scope: Optional[str] = None) -> None:
        granted = self.tokens.granted_scopes()
        if not granted:
            return
        granted_set = set(granted)
        if required_scope is not None:
            if required_scope not in granted_set:
                hint = self._scope_reauth_hint([required_scope])
                raise SpotifyApiError(
                    f"Spotify 플레이리스트 쓰기 권한이 부족합니다(누락 스코프: {required_scope}). {hint}",
                    status=403,
                    reason="INSUFFICIENT_SCOPE",
                )
            return
        if not (granted_set & set(PLAYLIST_MODIFY_SCOPES)):
            missing = list(PLAYLIST_MODIFY_SCOPES)
            hint = self._scope_reauth_hint(missing)
            raise SpotifyApiError(
                f"Spotify 플레이리스트 쓰기 권한이 없습니다(누락 스코프: {', '.join(missing)}). {hint}",
                status=403,
                reason="INSUFFICIENT_SCOPE",
            )

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        expect_json: bool = True,
    ) -> Optional[Dict[str, Any]]:
        endpoint_key = f"{method.upper()} {path}"
        self._check_quota_cooldown(endpoint_key)

        query_items = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        url = f"{API_BASE}{path}"
        if query_items:
            url = f"{url}?{urllib.parse.urlencode(query_items)}"
        body_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else None

        refreshed_once = False
        attempt = 0

        while True:
            token = self.tokens.get_access_token(force_refresh=False)
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if body_bytes is not None:
                headers["Content-Type"] = "application/json"

            try:
                status, resp_hdrs, raw = self._http(method.upper(), url, headers, body_bytes, DEFAULT_HTTP_TIMEOUT_SEC)
            except Exception as exc:
                raise SpotifyApiError(f"Spotify API 네트워크 오류 ({type(exc).__name__}): {exc}", status=0)

            if status == 204:
                return None
            if 200 <= status < 300:
                if not raw or not raw.strip():
                    return None
                text = raw.decode("utf-8", errors="replace")
                try:
                    data = json.loads(text)
                    return data if isinstance(data, dict) else {"data": data}
                except Exception as exc:
                    preview = _truncate_preview(text)
                    if not expect_json:
                        logger.debug(
                            "Spotify API %s returned non-JSON HTTP %s body (ignored): %r",
                            endpoint_key,
                            status,
                            preview,
                        )
                        return None
                    raise SpotifyApiError(
                        f"Spotify API JSON 파싱 실패 (HTTP {status}, {endpoint_key}): {exc} [body={preview!r}]",
                        status=status,
                    )

            api_msg, reason = _parse_error_payload(raw)
            retry_after = _parse_retry_after(resp_hdrs)

            if status == 401 and not refreshed_once:
                refreshed_once = True
                self.tokens.refresh_access_token()
                continue

            if status == 429:
                if reason == "QUOTA_EXCEEDED":
                    self._mark_quota_blocked(endpoint_key, retry_after)
                    wait_txt = f" (약 {int(retry_after)}초 대기)" if retry_after is not None else ""
                    raise SpotifyApiError(
                        f"Spotify Personal Tier 할당량이 초과되어 '{endpoint_key}' 호출을 중단했습니다{wait_txt}. 자동 재시도하지 않습니다.",
                        status=429,
                        reason="QUOTA_EXCEEDED",
                        retry_after=retry_after,
                    )
                if attempt >= RATE_LIMIT_MAX_RETRIES:
                    raise SpotifyApiError(
                        f"Spotify API 요청 제한(429) 재시도 한도를 초과했습니다. 잠시 후 다시 시도하십시오.",
                        status=429,
                        reason=reason,
                        retry_after=retry_after,
                    )
                delay = retry_after if retry_after is not None else 1.0
                if delay > RATE_LIMIT_MAX_SLEEP_SEC:
                    raise SpotifyApiError(
                        f"Spotify API 요청 제한(429): {int(delay)}초 후 다시 시도하십시오.",
                        status=429,
                        reason=reason,
                        retry_after=retry_after,
                    )
                attempt += 1
                self._sleep(delay)
                continue

            if status == 403:
                upper_method = method.upper()
                is_player = path.startswith("/me/player")
                is_playlist_write = (path == "/me/playlists" and upper_method == "POST") or (
                    path.startswith("/playlists/") and upper_method in ("POST", "PUT", "DELETE")
                )
                causes = [
                    "사용자가 앱 User Management allowlist(최대 5명)에 없음",
                    "앱 소유자 계정이 Spotify Premium이 아님",
                    "필요한 OAuth 스코프 누락(재인증 필요)",
                ]
                if is_player:
                    causes.append("재생 제어 대상 계정이 Spotify Premium이 아님")
                if is_playlist_write:
                    causes.append("플레이리스트 소유자가 아니거나 공개/비공개 수정 스코프가 일치하지 않음")

                granted = self.tokens.granted_scopes()
                cfg_set = set(self.tokens.config.scopes)
                missing_scopes: List[str] = []
                if granted is not None:
                    granted_set = set(granted)
                    target_scopes = PLAYLIST_MODIFY_SCOPES if is_playlist_write else DEFAULT_SCOPES
                    missing_scopes = [s for s in target_scopes if s not in granted_set]
                else:
                    target_scopes = PLAYLIST_MODIFY_SCOPES if is_playlist_write else DEFAULT_SCOPES
                    missing_scopes = [s for s in target_scopes if s not in cfg_set]

                reauth_tail = ""
                if missing_scopes:
                    reauth_tail = f" | 누락 가능 스코프: {', '.join(missing_scopes)} — {self._scope_reauth_hint(missing_scopes)}"
                elif is_playlist_write:
                    reauth_tail = " | `py -3 addons/spotify/auth.py --show-dialog`로 스코프 재승인을 확인하십시오."

                detail = f" ({api_msg})" if api_msg else ""
                raise SpotifyApiError(
                    f"Spotify 접근 거부(403){detail}. 확인 항목: " + " / ".join(causes) + reauth_tail,
                    status=403,
                    reason=reason,
                )

            if status == 404:
                if reason == "NO_ACTIVE_DEVICE" or "No active device" in api_msg:
                    raise SpotifyApiError(
                        "활성화된 Spotify 재생 기기가 없습니다. PC/모바일 Spotify 앱을 먼저 열거나 "
                        "spotify_devices로 사용 가능한 기기 ID를 지정하십시오.",
                        status=404,
                        reason=reason or "NO_ACTIVE_DEVICE",
                    )
                raise SpotifyApiError(
                    f"요청한 Spotify 리소스 또는 기기를 찾을 수 없습니다(404): {api_msg or path}",
                    status=404,
                    reason=reason,
                )

            if status == 401:
                raise SpotifyApiError(
                    f"Spotify 인증 실패(401): {api_msg or '액세스 토큰이 유효하지 않습니다.'} "
                    "`py -3 addons/spotify/auth.py`로 다시 인증하십시오.",
                    status=401,
                    reason=reason,
                )

            if status == 400:
                raise SpotifyApiError(f"Spotify 요청 파라미터 오류(400): {api_msg or '입력 값을 확인하십시오.'}", status=400, reason=reason)

            raise SpotifyApiError(
                f"Spotify API 오류 (HTTP {status}): {api_msg or '알 수 없는 오류'}",
                status=status,
                reason=reason,
                retry_after=retry_after,
            )

    def search(
        self,
        query: str,
        *,
        types: str = "track",
        limit: int = 5,
        market: Optional[str] = None,
    ) -> Dict[str, Any]:
        q = str(query or "").strip()
        if not q:
            raise SpotifyApiError("검색어(query)가 비어 있습니다.", status=400)
        parsed_types = [t.strip().lower() for t in str(types or "track").split(",") if t.strip()]
        bad = [t for t in parsed_types if t not in VALID_SEARCH_TYPES]
        if not parsed_types or bad:
            raise SpotifyApiError(
                f"지원하지 않는 검색 type입니다: {', '.join(bad or ['(empty)'])} (가능: {', '.join(VALID_SEARCH_TYPES)})",
                status=400,
            )
        type_str = ",".join(dict.fromkeys(parsed_types))
        lim = max(SEARCH_LIMIT_MIN, min(SEARCH_LIMIT_MAX, int(limit)))
        mkt = str(market if market is not None else self.tokens.config.market).strip().upper()
        if mkt and (len(mkt) != 2 or not mkt.isalpha()):
            raise SpotifyApiError(f"유효하지 않은 market 코드입니다: {mkt}", status=400)

        cache_key = (q.lower(), type_str, lim, mkt)
        now = self._clock()
        with self._lock:
            cached = self._search_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < SEARCH_CACHE_TTL_SEC:
                return {"query": q, "limit": lim, "cached": True, "results": cached[1]}

        params: Dict[str, Any] = {"q": q, "type": type_str, "limit": lim}
        if mkt:
            params["market"] = mkt
        raw = self._request("GET", "/search", params=params) or {}
        formatted = _format_search_results(raw)

        with self._lock:
            if len(self._search_cache) >= SEARCH_CACHE_MAX_ENTRIES:
                oldest = min(self._search_cache.items(), key=lambda kv: kv[1][0])[0]
                self._search_cache.pop(oldest, None)
            self._search_cache[cache_key] = (now, formatted)

        return {"query": q, "limit": lim, "cached": False, "results": formatted}

    def get_devices(self) -> List[Dict[str, Any]]:
        data = self._request("GET", "/me/player/devices") or {}
        devices = data.get("devices") or []
        return [
            {
                "id": str(d.get("id") or ""),
                "name": str(d.get("name") or ""),
                "type": str(d.get("type") or ""),
                "is_active": bool(d.get("is_active")),
                "volume_percent": d.get("volume_percent"),
                "is_restricted": bool(d.get("is_restricted")),
            }
            for d in devices
            if isinstance(d, dict)
        ]

    def transfer_playback(self, device_id: str, *, play: bool = True) -> Dict[str, Any]:
        did = str(device_id or "").strip()
        if not did:
            raise SpotifyApiError("device_id가 비어 있습니다.", status=400)
        self._request("PUT", "/me/player", json_body={"device_ids": [did], "play": bool(play)}, expect_json=False)
        return {"ok": True, "device_id": did, "play": bool(play)}

    def get_playback_state(self) -> Optional[Dict[str, Any]]:
        data = self._request("GET", "/me/player", params={"additional_types": "track,episode"})
        if not data:
            return None
        item = data.get("item") if isinstance(data.get("item"), dict) else {}
        dev = data.get("device") if isinstance(data.get("device"), dict) else {}
        item_type = str(item.get("type") or "")
        info: Dict[str, Any] = {
            "is_playing": bool(data.get("is_playing")),
            "progress": _format_duration_ms(data.get("progress_ms")),
            "duration": _format_duration_ms(item.get("duration_ms")),
            "shuffle_state": bool(data.get("shuffle_state")),
            "repeat_state": str(data.get("repeat_state") or "off"),
            "device_name": str(dev.get("name") or ""),
            "device_id": str(dev.get("id") or ""),
            "volume_percent": dev.get("volume_percent"),
            "type": item_type,
        }
        if item_type == "track":
            info.update(_format_track_compact(item))
        elif item:
            info["name"] = str(item.get("name") or "")
            info["uri"] = str(item.get("uri") or "")
        return info

    def play(
        self,
        *,
        uri: Optional[str] = None,
        uris: Optional[List[str]] = None,
        device_id: Optional[str] = None,
        position_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if uris:
            validated = [validate_spotify_uri(u) for u in uris]
            if any(not u.startswith(("spotify:track:", "spotify:episode:")) for u in validated):
                raise SpotifyApiError("uris 배열에는 track 또는 episode URI만 넣을 수 있습니다.", status=400)
            body["uris"] = validated
        elif uri:
            clean = validate_spotify_uri(uri)
            if clean.startswith(("spotify:track:", "spotify:episode:")):
                body["uris"] = [clean]
            elif clean.startswith(("spotify:album:", "spotify:artist:", "spotify:playlist:")):
                body["context_uri"] = clean
            else:
                raise SpotifyApiError(f"재생할 수 없는 Spotify URI 유형입니다: {clean}", status=400)
        if position_ms is not None:
            body["position_ms"] = max(0, int(position_ms))

        params = {"device_id": str(device_id).strip()} if device_id else None
        self._request("PUT", "/me/player/play", params=params, json_body=body or None, expect_json=False)
        return {"ok": True, "uri": uri or "", "uris": body.get("uris"), "device_id": device_id or ""}

    def play_query(
        self,
        query: str,
        *,
        item_type: str = "track",
        device_id: Optional[str] = None,
        position_ms: Optional[int] = None,
        market: Optional[str] = None,
    ) -> Dict[str, Any]:
        itype = str(item_type or "track").strip().lower()
        if itype not in VALID_SEARCH_TYPES:
            raise SpotifyApiError(f"지원하지 않는 item_type입니다: {itype}", status=400)
        sres = self.search(query, types=itype, limit=3, market=market)
        bucket_key = f"{itype}s"
        items = (sres.get("results") or {}).get(bucket_key) or []
        if not items:
            raise SpotifyApiError(f"'{query}'에 대한 Spotify {itype} 검색 결과가 없습니다.", status=404)
        top = items[0]
        top_uri = str(top.get("uri") or "")
        if not top_uri:
            raise SpotifyApiError(f"검색 결과에 유효한 Spotify URI가 없습니다: {top}", status=500)
        self.play(uri=top_uri, device_id=device_id, position_ms=position_ms)
        return {"ok": True, "played": top, "item_type": itype, "device_id": device_id or "", "cached_search": sres["cached"]}

    def pause(self, *, device_id: Optional[str] = None) -> Dict[str, Any]:
        params = {"device_id": str(device_id).strip()} if device_id else None
        self._request("PUT", "/me/player/pause", params=params, expect_json=False)
        return {"ok": True}

    def next_track(self, *, device_id: Optional[str] = None) -> Dict[str, Any]:
        params = {"device_id": str(device_id).strip()} if device_id else None
        self._request("POST", "/me/player/next", params=params, expect_json=False)
        return {"ok": True}

    def previous_track(self, *, device_id: Optional[str] = None) -> Dict[str, Any]:
        params = {"device_id": str(device_id).strip()} if device_id else None
        self._request("POST", "/me/player/previous", params=params, expect_json=False)
        return {"ok": True}

    def seek(self, position_ms: int, *, device_id: Optional[str] = None) -> Dict[str, Any]:
        pos = max(0, int(position_ms))
        params: Dict[str, Any] = {"position_ms": pos}
        if device_id:
            params["device_id"] = str(device_id).strip()
        self._request("PUT", "/me/player/seek", params=params, expect_json=False)
        return {"ok": True, "position_ms": pos}

    def set_volume(self, volume_percent: int, *, device_id: Optional[str] = None) -> Dict[str, Any]:
        vol = max(0, min(100, int(volume_percent)))
        params: Dict[str, Any] = {"volume_percent": vol}
        if device_id:
            params["device_id"] = str(device_id).strip()
        self._request("PUT", "/me/player/volume", params=params, expect_json=False)
        return {"ok": True, "volume_percent": vol}

    def set_shuffle(self, state: bool, *, device_id: Optional[str] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {"state": "true" if state else "false"}
        if device_id:
            params["device_id"] = str(device_id).strip()
        self._request("PUT", "/me/player/shuffle", params=params, expect_json=False)
        return {"ok": True, "shuffle": bool(state)}

    def set_repeat(self, state: str, *, device_id: Optional[str] = None) -> Dict[str, Any]:
        st = str(state or "").strip().lower()
        if st not in VALID_REPEAT_STATES:
            raise SpotifyApiError(f"repeat state는 {', '.join(VALID_REPEAT_STATES)} 중 하나여야 합니다.", status=400)
        params: Dict[str, Any] = {"state": st}
        if device_id:
            params["device_id"] = str(device_id).strip()
        self._request("PUT", "/me/player/repeat", params=params, expect_json=False)
        return {"ok": True, "repeat": st}

    def get_queue(self) -> Dict[str, Any]:
        data = self._request("GET", "/me/player/queue") or {}
        cur = data.get("currently_playing")
        q_items = data.get("queue") or []
        return {
            "currently_playing": _format_track_compact(cur) if isinstance(cur, dict) and cur.get("type") == "track" else (
                {"name": str(cur.get("name") or ""), "uri": str(cur.get("uri") or "")} if isinstance(cur, dict) else None
            ),
            "queue": [
                _format_track_compact(it) if it.get("type") == "track" else {"name": str(it.get("name") or ""), "uri": str(it.get("uri") or "")}
                for it in q_items[:15]
                if isinstance(it, dict)
            ],
        }

    def add_to_queue(self, uri: str, *, device_id: Optional[str] = None) -> Dict[str, Any]:
        clean = validate_spotify_uri(uri)
        if not clean.startswith(("spotify:track:", "spotify:episode:")):
            raise SpotifyApiError("대기열 추가는 track 또는 episode URI만 지원합니다.", status=400)
        params: Dict[str, Any] = {"uri": clean}
        if device_id:
            params["device_id"] = str(device_id).strip()
        self._request("POST", "/me/player/queue", params=params, expect_json=False)
        return {"ok": True, "uri": clean}

    def get_my_playlists(self, *, limit: int = 20, offset: int = 0) -> Dict[str, Any]:
        lim = max(1, min(50, int(limit)))
        off = max(0, int(offset))
        data = self._request("GET", "/me/playlists", params={"limit": lim, "offset": off}) or {}
        items_out: List[Dict[str, Any]] = []
        for it in data.get("items") or []:
            if not isinstance(it, dict):
                continue
            items_meta = it.get("items") if isinstance(it.get("items"), dict) else {}
            tracks_meta = it.get("tracks") if isinstance(it.get("tracks"), dict) else {}
            total_items = items_meta.get("total") if items_meta.get("total") is not None else tracks_meta.get("total")
            items_out.append(
                {
                    "id": str(it.get("id") or ""),
                    "uri": str(it.get("uri") or ""),
                    "name": str(it.get("name") or ""),
                    "owner": str(((it.get("owner") or {}).get("display_name")) or ""),
                    "public": it.get("public"),
                    "total_items": total_items,
                    "url": str((it.get("external_urls") or {}).get("spotify") or ""),
                }
            )
        return {
            "total": data.get("total"),
            "offset": off,
            "limit": lim,
            "playlists": items_out,
        }

    def get_playlist_items(
        self,
        playlist: str,
        *,
        limit: int = 50,
        offset: int = 0,
        market: Optional[str] = None,
    ) -> Dict[str, Any]:
        pid = validate_playlist_id(playlist)
        lim = max(1, min(100, int(limit)))
        off = max(0, int(offset))
        mkt = str(market if market is not None else self.tokens.config.market).strip().upper()
        if mkt and (len(mkt) != 2 or not mkt.isalpha()):
            raise SpotifyApiError(f"유효하지 않은 market 코드입니다: {mkt}", status=400)

        cache_key = (pid, lim, off, mkt)
        now = self._clock()
        with self._lock:
            cached = self._playlist_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < SEARCH_CACHE_TTL_SEC:
                res = dict(cached[1])
                res["cached"] = True
                return res

        params: Dict[str, Any] = {
            "limit": lim,
            "offset": off,
            "additional_types": "track,episode",
        }
        if mkt:
            params["market"] = mkt
        data = self._request("GET", f"/playlists/{pid}/items", params=params) or {}
        items_out: List[Dict[str, Any]] = []
        for entry in data.get("items") or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("is_local"):
                obj = entry.get("item") if isinstance(entry.get("item"), dict) else entry.get("track")
                name = str((obj or {}).get("name") or "") if isinstance(obj, dict) else ""
                items_out.append({"name": name, "uri": "", "is_local": True})
                continue
            obj = entry.get("item") if isinstance(entry.get("item"), dict) else entry.get("track")
            if not isinstance(obj, dict):
                continue
            if obj.get("type") == "track" or ("artists" in obj and "album" in obj):
                items_out.append(_format_track_compact(obj))
            else:
                items_out.append(
                    {
                        "uri": str(obj.get("uri") or ""),
                        "name": str(obj.get("name") or ""),
                        "type": str(obj.get("type") or ""),
                    }
                )
        payload: Dict[str, Any] = {
            "playlist_id": pid,
            "total": data.get("total"),
            "offset": off,
            "limit": lim,
            "cached": False,
            "items": items_out,
        }
        with self._lock:
            if len(self._playlist_cache) >= SEARCH_CACHE_MAX_ENTRIES:
                oldest = min(self._playlist_cache.items(), key=lambda kv: kv[1][0])[0]
                self._playlist_cache.pop(oldest, None)
            self._playlist_cache[cache_key] = (now, dict(payload))
        return payload

    def create_playlist(
        self,
        name: str,
        *,
        public: bool = False,
        collaborative: bool = False,
        description: str = "",
    ) -> Dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise SpotifyApiError("플레이리스트 이름(name)이 비어 있습니다.", status=400)
        if len(clean_name) > PLAYLIST_NAME_MAX_LEN:
            raise SpotifyApiError(
                f"플레이리스트 이름은 최대 {PLAYLIST_NAME_MAX_LEN}자까지 허용됩니다(현재 {len(clean_name)}자).",
                status=400,
            )
        clean_desc = str(description or "").strip()
        if len(clean_desc) > PLAYLIST_DESCRIPTION_MAX_LEN:
            raise SpotifyApiError(
                f"플레이리스트 설명은 최대 {PLAYLIST_DESCRIPTION_MAX_LEN}자까지 허용됩니다(현재 {len(clean_desc)}자).",
                status=400,
            )
        is_public = bool(public)
        is_collab = bool(collaborative)
        if is_collab and is_public:
            raise SpotifyApiError("collaborative=True인 플레이리스트는 public=False여야 합니다.", status=400)

        required_scope = "playlist-modify-public" if is_public else "playlist-modify-private"
        self._preflight_playlist_write_scope(required_scope=required_scope)

        body: Dict[str, Any] = {
            "name": clean_name,
            "public": is_public,
            "collaborative": is_collab,
        }
        if clean_desc:
            body["description"] = clean_desc

        data = self._request("POST", "/me/playlists", json_body=body, expect_json=True)
        if not isinstance(data, dict) or not str(data.get("id") or "").strip():
            raise SpotifyApiError("Spotify 플레이리스트 생성 응답에 id가 없습니다.", status=502)

        pid = str(data.get("id") or "").strip()
        actual_public = data.get("public")
        out: Dict[str, Any] = {
            "ok": True,
            "id": pid,
            "uri": str(data.get("uri") or f"spotify:playlist:{pid}"),
            "name": str(data.get("name") or clean_name),
            "public": actual_public,
            "collaborative": bool(data.get("collaborative", is_collab)),
            "description": str(data.get("description") or clean_desc),
            "snapshot_id": str(data.get("snapshot_id") or ""),
            "url": str((data.get("external_urls") or {}).get("spotify") or ""),
        }
        if actual_public is not None and bool(actual_public) != is_public:
            out["warning"] = (
                f"요청한 public={is_public}과 서버 응답 public={bool(actual_public)}이 다릅니다. "
                "Spotify 앱에서 공개 상태를 확인하십시오."
            )
        return out

    def update_playlist(
        self,
        playlist: str,
        *,
        name: Optional[str] = None,
        public: Optional[bool] = None,
        collaborative: Optional[bool] = None,
        description: Optional[str] = None,
    ) -> Dict[str, Any]:
        pid = validate_playlist_id(playlist)
        body: Dict[str, Any] = {}
        if name is not None:
            clean_name = str(name).strip()
            if not clean_name:
                raise SpotifyApiError("플레이리스트 이름(name)은 비어 있을 수 없습니다.", status=400)
            if len(clean_name) > PLAYLIST_NAME_MAX_LEN:
                raise SpotifyApiError(
                    f"플레이리스트 이름은 최대 {PLAYLIST_NAME_MAX_LEN}자까지 허용됩니다(현재 {len(clean_name)}자).",
                    status=400,
                )
            body["name"] = clean_name
        if description is not None:
            clean_desc = str(description).strip()
            if len(clean_desc) > PLAYLIST_DESCRIPTION_MAX_LEN:
                raise SpotifyApiError(
                    f"플레이리스트 설명은 최대 {PLAYLIST_DESCRIPTION_MAX_LEN}자까지 허용됩니다(현재 {len(clean_desc)}자).",
                    status=400,
                )
            body["description"] = clean_desc
        if public is not None:
            body["public"] = bool(public)
        if collaborative is not None:
            body["collaborative"] = bool(collaborative)
        if body.get("collaborative") is True and body.get("public") is True:
            raise SpotifyApiError("collaborative=True인 플레이리스트는 public=False여야 합니다.", status=400)
        if not body:
            raise SpotifyApiError(
                "변경할 항목(name, public, collaborative, description)을 하나 이상 지정하십시오.",
                status=400,
            )

        required_scope: Optional[str] = None
        if "public" in body:
            required_scope = "playlist-modify-public" if body["public"] else "playlist-modify-private"
        self._preflight_playlist_write_scope(required_scope=required_scope)

        try:
            self._request("PUT", f"/playlists/{pid}", json_body=body, expect_json=False)
        finally:
            self._invalidate_playlist_cache(pid)

        out: Dict[str, Any] = {"ok": True, "playlist_id": pid, "updated_fields": sorted(body.keys())}
        out.update(body)
        return out

    def add_playlist_items(
        self,
        playlist: str,
        uris: List[str],
        *,
        position: Optional[int] = None,
    ) -> Dict[str, Any]:
        pid = validate_playlist_id(playlist)
        validated = _validate_playlist_item_uris(uris)
        base_pos: Optional[int] = None
        if position is not None:
            base_pos = int(position)
            if base_pos < 0:
                raise SpotifyApiError("position은 0 이상의 정수여야 합니다.", status=400)

        self._preflight_playlist_write_scope(required_scope=None)

        chunks = [
            validated[i : i + PLAYLIST_ITEMS_BATCH_MAX]
            for i in range(0, len(validated), PLAYLIST_ITEMS_BATCH_MAX)
        ]
        completed_chunks = 0
        applied_count = 0
        last_snapshot_id = ""

        try:
            for idx, chunk in enumerate(chunks):
                body: Dict[str, Any] = {"uris": chunk}
                if base_pos is not None:
                    body["position"] = base_pos + applied_count
                try:
                    data = self._request("POST", f"/playlists/{pid}/items", json_body=body, expect_json=True)
                    if not isinstance(data, dict):
                        raise SpotifyApiError("Spotify 플레이리스트 항목 추가 응답이 유효한 JSON 객체가 아닙니다.", status=502)
                except SpotifyApiError as exc:
                    if completed_chunks == 0:
                        raise
                    return {
                        "ok": False,
                        "partial": True,
                        "playlist_id": pid,
                        "total_requested": len(validated),
                        "total_chunks": len(chunks),
                        "completed_chunks": completed_chunks,
                        "applied_count": applied_count,
                        "failed_chunk_index": idx,
                        "failed_from_index": applied_count,
                        "remaining_count": len(validated) - applied_count,
                        "last_snapshot_id": last_snapshot_id,
                        "error_status": exc.status,
                        "error_code": exc.reason or f"HTTP_{exc.status}",
                        "error": str(exc),
                        "note": (
                            "앞선 청크는 이미 플레이리스트에 반영되었으므로 자동 롤백하지 않았습니다. "
                            "중복 추가를 막으려면 failed_from_index 이후 항목만 재시도하십시오."
                        ),
                    }
                snap = str(data.get("snapshot_id") or "").strip()
                if snap:
                    last_snapshot_id = snap
                completed_chunks += 1
                applied_count += len(chunk)
        finally:
            self._invalidate_playlist_cache(pid)

        out: Dict[str, Any] = {
            "ok": True,
            "playlist_id": pid,
            "added_count": applied_count,
            "chunks": completed_chunks,
            "snapshot_id": last_snapshot_id,
        }
        if base_pos is not None:
            out["position"] = base_pos
        if not last_snapshot_id:
            out["warning"] = "Spotify 응답에 snapshot_id가 포함되지 않았습니다."
        return out

    def remove_playlist_items(
        self,
        playlist: str,
        uris: List[str],
        *,
        snapshot_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        pid = validate_playlist_id(playlist)
        validated = _validate_playlist_item_uris(uris)
        unique_uris = list(dict.fromkeys(validated))
        dedup_removed = len(validated) - len(unique_uris)

        self._preflight_playlist_write_scope(required_scope=None)

        chunks = [
            unique_uris[i : i + PLAYLIST_ITEMS_BATCH_MAX]
            for i in range(0, len(unique_uris), PLAYLIST_ITEMS_BATCH_MAX)
        ]
        current_snapshot = str(snapshot_id or "").strip() or None
        completed_chunks = 0
        applied_count = 0
        last_snapshot_id = current_snapshot or ""

        try:
            for idx, chunk in enumerate(chunks):
                body: Dict[str, Any] = {"items": [{"uri": u} for u in chunk]}
                if current_snapshot:
                    body["snapshot_id"] = current_snapshot
                try:
                    data = self._request("DELETE", f"/playlists/{pid}/items", json_body=body, expect_json=True)
                    if not isinstance(data, dict):
                        raise SpotifyApiError("Spotify 플레이리스트 항목 삭제 응답이 유효한 JSON 객체가 아닙니다.", status=502)
                except SpotifyApiError as exc:
                    if completed_chunks == 0:
                        raise
                    return {
                        "ok": False,
                        "partial": True,
                        "playlist_id": pid,
                        "total_requested_unique": len(unique_uris),
                        "deduplicated_input_count": dedup_removed,
                        "total_chunks": len(chunks),
                        "completed_chunks": completed_chunks,
                        "applied_count": applied_count,
                        "failed_chunk_index": idx,
                        "failed_from_index": applied_count,
                        "remaining_count": len(unique_uris) - applied_count,
                        "last_snapshot_id": last_snapshot_id,
                        "error_status": exc.status,
                        "error_code": exc.reason or f"HTTP_{exc.status}",
                        "error": str(exc),
                        "note": (
                            "앞선 청크의 삭제는 이미 플레이리스트에 반영되었으므로 자동 롤백하지 않았습니다. "
                            "남은 항목은 last_snapshot_id와 함께 failed_from_index 이후부터 재시도하십시오."
                        ),
                    }
                snap = str(data.get("snapshot_id") or "").strip()
                if snap:
                    current_snapshot = snap
                    last_snapshot_id = snap
                completed_chunks += 1
                applied_count += len(chunk)
        finally:
            self._invalidate_playlist_cache(pid)

        out: Dict[str, Any] = {
            "ok": True,
            "playlist_id": pid,
            "removed_uri_count": applied_count,
            "deduplicated_input_count": dedup_removed,
            "chunks": completed_chunks,
            "snapshot_id": last_snapshot_id,
            "note": "Spotify API 정책상 지정한 URI와 일치하는 플레이리스트 내 모든 중복 항목이 함께 삭제됩니다.",
        }
        if not last_snapshot_id:
            out["warning"] = "Spotify 응답에 snapshot_id가 포함되지 않았습니다."
        return out
