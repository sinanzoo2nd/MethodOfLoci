"""Zero-dependency GitHub release/tag update checker for Persona Studio.

Pure Python standard library (`urllib.request`, `json`, `re`, `time`) only.
Designed for non-blocking background checks with ETag/TTL disk caching,
automatic `/releases/latest` -> `/tags` fallback, strict GitHub HTTPS URL
validation, and fail-quiet offline behavior.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from loci import DEFAULT_GITHUB_REPO, __version__

DEFAULT_UPDATE_CACHE_FILENAME = ".studio_update_cache.json"
DEFAULT_UPDATE_CACHE_TTL_SEC = 6 * 3600.0
DEFAULT_UPDATE_TIMEOUT_SEC = 5.0
MAX_RELEASE_NOTES_CHARS = 4000
MAX_RESPONSE_BYTES = 512 * 1024

_SEMVER_RE = re.compile(
    r"^\s*[vV]?(?P<major>0|[1-9]\d*)"
    r"(?:\.(?P<minor>0|[1-9]\d*))?"
    r"(?:\.(?P<patch>0|[1-9]\d*))?"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?"
    r"(?:\+[0-9A-Za-z.-]+)?\s*$"
)
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

HttpFetcher = Callable[[str, Dict[str, str], float], Tuple[int, Dict[str, str], bytes]]


def normalize_version_string(raw: Optional[str]) -> str:
    """Returns canonical version string without leading 'v' (e.g. '4.1.0')."""
    text = str(raw or "").strip()
    if text.startswith(("v", "V")):
        text = text[1:].strip()
    return text


def format_version_tag(raw: Optional[str]) -> str:
    """Formats a version string with a single leading 'v' (e.g. 'v4.1.0')."""
    clean = normalize_version_string(raw)
    return f"v{clean}" if clean else ""


def parse_semver(raw: Optional[str]) -> Optional[Tuple[int, int, int, int, Tuple[Tuple[int, Any], ...]]]:
    """Parses SemVer strings into a directly comparable tuple.

    Stable releases sort higher than prereleases of the same core version
    (`is_stable=1` vs `0`).
    """
    if not raw or not isinstance(raw, str):
        return None
    m = _SEMVER_RE.match(raw)
    if not m:
        return None
    major = int(m.group("major"))
    minor = int(m.group("minor") or 0)
    patch = int(m.group("patch") or 0)
    pre_raw = m.group("pre")
    if not pre_raw:
        return (major, minor, patch, 1, ())
    pre_parts: List[Tuple[int, Any]] = []
    for tok in pre_raw.split("."):
        if tok.isdigit():
            pre_parts.append((0, int(tok)))
        else:
            pre_parts.append((1, tok.lower()))
    return (major, minor, patch, 0, tuple(pre_parts))


def is_newer_version(current: Optional[str], candidate: Optional[str]) -> bool:
    """Returns True iff `candidate` is strictly newer than `current` by SemVer."""
    cur_t = parse_semver(current)
    cand_t = parse_semver(candidate)
    if cur_t is None or cand_t is None:
        return False
    return cand_t > cur_t


def normalize_github_repo(raw: Optional[str], default: str = DEFAULT_GITHUB_REPO) -> str:
    """Normalizes `owner/repo` or a `https://github.com/owner/repo(.git)` URL."""
    text = str(raw or "").strip()
    if not text:
        return default
    if text.startswith(("https://", "http://")):
        parsed = urlparse(text)
        if parsed.netloc.lower() not in ("github.com", "www.github.com"):
            return default
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) >= 2:
            repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
            text = f"{parts[0]}/{repo}"
        else:
            return default
    if text.endswith(".git"):
        text = text[:-4]
    return text if _REPO_SLUG_RE.match(text) else default


def is_safe_github_url(url: Optional[str]) -> bool:
    """Allows only HTTPS links pointing to github.com before launching a browser."""
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
    except Exception:
        return False
    return parsed.scheme == "https" and parsed.netloc.lower() in ("github.com", "www.github.com")


def default_releases_url(repo: str = DEFAULT_GITHUB_REPO) -> str:
    slug = normalize_github_repo(repo)
    return f"https://github.com/{slug}/releases"


@dataclass
class UpdateCheckResult:
    status: str  # "update_available" | "up_to_date" | "error"
    current_version: str
    latest_version: str = ""
    release_name: str = ""
    release_notes: str = ""
    release_url: str = ""
    published_at: str = ""
    source: str = ""  # "github_release" | "github_tags" | "cache" | "error"
    checked_at: float = 0.0
    error: str = ""
    skipped_version: str = ""
    repo: str = DEFAULT_GITHUB_REPO

    @property
    def is_update_available(self) -> bool:
        return self.status == "update_available" and bool(self.latest_version)

    @property
    def is_skipped(self) -> bool:
        if not self.is_update_available:
            return False
        cur_skip = normalize_version_string(self.skipped_version)
        latest = normalize_version_string(self.latest_version)
        return bool(cur_skip and latest and cur_skip == latest)

    @property
    def should_notify(self) -> bool:
        return self.is_update_available and not self.is_skipped

    def to_cache_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "current_version": self.current_version,
            "latest_version": self.latest_version,
            "release_name": self.release_name,
            "release_notes": self.release_notes,
            "release_url": self.release_url,
            "published_at": self.published_at,
            "source": self.source,
            "checked_at": self.checked_at,
            "error": self.error,
            "repo": self.repo,
        }


def _default_http_fetch(url: str, headers: Dict[str, str], timeout: float) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read(MAX_RESPONSE_BYTES)
            return status, resp_headers, body
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        try:
            body = exc.read(4096)
        except Exception:
            body = b""
        return int(exc.code), resp_headers, body


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class StudioUpdateChecker:
    """Checks GitHub releases (with automatic tags fallback) against local `__version__`."""

    def __init__(
        self,
        *,
        current_version: Optional[str] = None,
        repo: Optional[str] = None,
        cache_path: Optional[Path | str] = None,
        cache_ttl_sec: float = DEFAULT_UPDATE_CACHE_TTL_SEC,
        timeout_sec: float = DEFAULT_UPDATE_TIMEOUT_SEC,
        fetcher: Optional[HttpFetcher] = None,
    ) -> None:
        self.current_version = normalize_version_string(current_version or __version__) or "0.0.0"
        env_repo = os.environ.get("LOCI_UPDATE_REPO", "").strip()
        self.repo = normalize_github_repo(repo or env_repo or DEFAULT_GITHUB_REPO)
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self.timeout_sec = max(1.0, float(timeout_sec))
        self._fetcher: HttpFetcher = fetcher or _default_http_fetch

    def _load_cache_blob(self) -> Dict[str, Any]:
        if self.cache_path is None or not self.cache_path.is_file():
            return {}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_cache_blob(self, blob: Dict[str, Any]) -> None:
        if self.cache_path is None:
            return
        try:
            _atomic_write_json(self.cache_path, blob)
        except OSError:
            pass

    def get_skipped_version(self) -> str:
        blob = self._load_cache_blob()
        return normalize_version_string(blob.get("skipped_version"))

    def skip_version(self, version: str) -> str:
        norm = normalize_version_string(version)
        blob = self._load_cache_blob()
        blob["skipped_version"] = norm
        self._save_cache_blob(blob)
        return norm

    def clear_skipped_version(self) -> None:
        blob = self._load_cache_blob()
        if "skipped_version" in blob:
            blob["skipped_version"] = ""
            self._save_cache_blob(blob)

    def load_cached_result(self) -> Optional[UpdateCheckResult]:
        blob = self._load_cache_blob()
        raw = blob.get("last_result")
        if not isinstance(raw, dict):
            return None
        if normalize_github_repo(raw.get("repo")) != self.repo:
            return None
        latest = normalize_version_string(raw.get("latest_version"))
        if not latest:
            return None
        status = "update_available" if is_newer_version(self.current_version, latest) else "up_to_date"
        rel_url = str(raw.get("release_url") or "")
        if not is_safe_github_url(rel_url):
            rel_url = default_releases_url(self.repo)
        return UpdateCheckResult(
            status=status,
            current_version=self.current_version,
            latest_version=latest,
            release_name=str(raw.get("release_name") or ""),
            release_notes=str(raw.get("release_notes") or ""),
            release_url=rel_url,
            published_at=str(raw.get("published_at") or ""),
            source="cache",
            checked_at=float(raw.get("checked_at") or 0.0),
            error="",
            skipped_version=normalize_version_string(blob.get("skipped_version")),
            repo=self.repo,
        )

    def _headers(self, *, etag: str = "") -> Dict[str, str]:
        hdrs = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MethodOfLoci-PersonaStudio/{self.current_version}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if etag:
            hdrs["If-None-Match"] = etag
        return hdrs

    def _parse_release_payload(self, data: Dict[str, Any], *, now: float, skipped: str) -> UpdateCheckResult:
        tag = str(data.get("tag_name") or data.get("name") or "").strip()
        latest = normalize_version_string(tag)
        if not latest or parse_semver(latest) is None:
            return UpdateCheckResult(
                status="error",
                current_version=self.current_version,
                release_url=default_releases_url(self.repo),
                source="error",
                checked_at=now,
                error=f"GitHub 릴리스 버전을 해석할 수 없습니다: {tag or '(비어 있음)'}",
                skipped_version=skipped,
                repo=self.repo,
            )
        rel_url = str(data.get("html_url") or "").strip()
        if not is_safe_github_url(rel_url):
            rel_url = f"https://github.com/{self.repo}/releases/tag/{tag}"
        notes = str(data.get("body") or "").strip()
        if len(notes) > MAX_RELEASE_NOTES_CHARS:
            notes = notes[:MAX_RELEASE_NOTES_CHARS].rstrip() + "\n...(이하 생략)"
        status = "update_available" if is_newer_version(self.current_version, latest) else "up_to_date"
        return UpdateCheckResult(
            status=status,
            current_version=self.current_version,
            latest_version=latest,
            release_name=str(data.get("name") or format_version_tag(latest)).strip(),
            release_notes=notes,
            release_url=rel_url,
            published_at=str(data.get("published_at") or "").strip(),
            source="github_release",
            checked_at=now,
            error="",
            skipped_version=skipped,
            repo=self.repo,
        )

    def _fetch_latest_from_tags(self, *, now: float, skipped: str) -> UpdateCheckResult:
        url = f"https://api.github.com/repos/{self.repo}/tags?per_page=20"
        code, _hdrs, body = self._fetcher(url, self._headers(), self.timeout_sec)
        if code != 200:
            return UpdateCheckResult(
                status="error",
                current_version=self.current_version,
                release_url=default_releases_url(self.repo),
                source="error",
                checked_at=now,
                error=f"GitHub 태그 조회 실패 (HTTP {code})",
                skipped_version=skipped,
                repo=self.repo,
            )
        try:
            items = json.loads(body.decode("utf-8", errors="replace"))
        except Exception as exc:
            return UpdateCheckResult(
                status="error",
                current_version=self.current_version,
                release_url=default_releases_url(self.repo),
                source="error",
                checked_at=now,
                error=f"GitHub 태그 JSON 파싱 실패: {exc}",
                skipped_version=skipped,
                repo=self.repo,
            )
        if not isinstance(items, list):
            items = []

        best_tuple: Optional[Tuple[int, int, int, int, Tuple[Tuple[int, Any], ...]]] = None
        best_tag = ""
        for item in items:
            if not isinstance(item, dict):
                continue
            tag = str(item.get("name") or "").strip()
            sv = parse_semver(tag)
            if sv is None:
                continue
            if best_tuple is None or sv > best_tuple:
                best_tuple = sv
                best_tag = tag

        if not best_tag:
            return UpdateCheckResult(
                status="up_to_date",
                current_version=self.current_version,
                latest_version=self.current_version,
                release_name=format_version_tag(self.current_version),
                release_notes="GitHub 저장소에 비교 가능한 SemVer 릴리스 또는 태그가 아직 없습니다.",
                release_url=default_releases_url(self.repo),
                source="github_tags",
                checked_at=now,
                error="",
                skipped_version=skipped,
                repo=self.repo,
            )

        latest = normalize_version_string(best_tag)
        status = "update_available" if is_newer_version(self.current_version, latest) else "up_to_date"
        rel_url = f"https://github.com/{self.repo}/releases/tag/{best_tag}"
        return UpdateCheckResult(
            status=status,
            current_version=self.current_version,
            latest_version=latest,
            release_name=best_tag,
            release_notes="GitHub 태그 기준으로 최신 버전을 감지했습니다. 릴리스 페이지에서 변경 이력을 확인하십시오.",
            release_url=rel_url,
            published_at="",
            source="github_tags",
            checked_at=now,
            error="",
            skipped_version=skipped,
            repo=self.repo,
        )

    def check(self, *, force: bool = False) -> UpdateCheckResult:
        """Checks GitHub for a newer version. Never raises on network/parse failures."""
        now = time.time()
        blob = self._load_cache_blob()
        skipped = normalize_version_string(blob.get("skipped_version"))

        if not force:
            cached = self.load_cached_result()
            if cached is not None and cached.checked_at > 0 and (now - cached.checked_at) < self.cache_ttl_sec:
                return cached

        etag = "" if force else str(blob.get("etag") or "").strip()
        if normalize_github_repo(blob.get("etag_repo")) != self.repo:
            etag = ""

        url = f"https://api.github.com/repos/{self.repo}/releases/latest"
        try:
            code, resp_hdrs, body = self._fetcher(url, self._headers(etag=etag), self.timeout_sec)
        except Exception as exc:
            return UpdateCheckResult(
                status="error",
                current_version=self.current_version,
                release_url=default_releases_url(self.repo),
                source="error",
                checked_at=now,
                error=f"네트워크 확인 실패 ({type(exc).__name__})",
                skipped_version=skipped,
                repo=self.repo,
            )

        if code == 304:
            cached = self.load_cached_result()
            if cached is not None:
                cached.checked_at = now
                blob["last_result"] = cached.to_cache_dict()
                self._save_cache_blob(blob)
                return cached
            # Cache body missing despite ETag -> re-fetch without ETag
            try:
                code, resp_hdrs, body = self._fetcher(url, self._headers(), self.timeout_sec)
            except Exception as exc:
                return UpdateCheckResult(
                    status="error",
                    current_version=self.current_version,
                    release_url=default_releases_url(self.repo),
                    source="error",
                    checked_at=now,
                    error=f"네트워크 확인 실패 ({type(exc).__name__})",
                    skipped_version=skipped,
                    repo=self.repo,
                )

        if code == 404:
            try:
                res = self._fetch_latest_from_tags(now=now, skipped=skipped)
            except Exception as exc:
                return UpdateCheckResult(
                    status="error",
                    current_version=self.current_version,
                    release_url=default_releases_url(self.repo),
                    source="error",
                    checked_at=now,
                    error=f"GitHub 태그 조회 실패 ({type(exc).__name__})",
                    skipped_version=skipped,
                    repo=self.repo,
                )
            if res.status != "error":
                blob["last_result"] = res.to_cache_dict()
                blob.pop("etag", None)
                self._save_cache_blob(blob)
            return res

        if code == 403:
            return UpdateCheckResult(
                status="error",
                current_version=self.current_version,
                release_url=default_releases_url(self.repo),
                source="error",
                checked_at=now,
                error="GitHub API 요청 한도 초과 (잠시 후 다시 시도하십시오)",
                skipped_version=skipped,
                repo=self.repo,
            )

        if code != 200:
            return UpdateCheckResult(
                status="error",
                current_version=self.current_version,
                release_url=default_releases_url(self.repo),
                source="error",
                checked_at=now,
                error=f"GitHub API 응답 오류 (HTTP {code})",
                skipped_version=skipped,
                repo=self.repo,
            )

        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                raise ValueError("JSON object expected")
        except Exception as exc:
            return UpdateCheckResult(
                status="error",
                current_version=self.current_version,
                release_url=default_releases_url(self.repo),
                source="error",
                checked_at=now,
                error=f"GitHub 릴리스 JSON 파싱 실패: {exc}",
                skipped_version=skipped,
                repo=self.repo,
            )

        res = self._parse_release_payload(data, now=now, skipped=skipped)
        if res.status != "error":
            blob["last_result"] = res.to_cache_dict()
            new_etag = str(resp_hdrs.get("etag") or "").strip()
            if new_etag:
                blob["etag"] = new_etag
                blob["etag_repo"] = self.repo
            self._save_cache_blob(blob)
        return res


__all__ = [
    "DEFAULT_UPDATE_CACHE_FILENAME",
    "DEFAULT_UPDATE_CACHE_TTL_SEC",
    "DEFAULT_UPDATE_TIMEOUT_SEC",
    "HttpFetcher",
    "StudioUpdateChecker",
    "UpdateCheckResult",
    "default_releases_url",
    "format_version_tag",
    "is_newer_version",
    "is_safe_github_url",
    "normalize_github_repo",
    "normalize_version_string",
    "parse_semver",
]
