"""Private Spotify Web API AddonPlugin for Method of Loci.

Exposed dynamically via `loci.discover_addons()`, while remaining completely
gitignored under `addons/*` (private local integration only).
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from loci.addons import AddonPlugin
from loci.registry import PersonaStore

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from addons.spotify.auth import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_TOKENS_PATH,
    REFRESH_TOKEN_MAX_DAYS,
    SpotifyAuthError,
    SpotifyTokenStore,
    ensure_config_template,
    load_spotify_config,
)


def _format_setup_command(auth_py: Path) -> str:
    py_cmd = "py -3" if sys.platform == "win32" else "python3"
    path_str = str(auth_py)
    if sys.platform == "win32":
        escaped = path_str.replace('"', '`"')
        return f'{py_cmd} "{escaped}" --show-dialog'
    escaped = path_str.replace("'", "'\"'\"'")
    return f"{py_cmd} '{escaped}' --show-dialog"


class SpotifyAddon(AddonPlugin):
    """Non-prompt utility addon wrapping the private Spotify stdio MCP server."""

    id = "spotify"
    display_name = "Spotify"
    description = "Spotify Web API Personal Tier 로컬 MCP 제어 애드온 (PKCE · 검색/재생/플레이리스트)"
    badge_label = "SPOTIFY"
    order = 90

    # Utility addon: do not attach per-persona prompt editors, checkboxes, or default targets.
    opt_in_per_persona = False
    supports_prompt_addon = False
    supports_import = False
    supports_hotswap = False
    addon_md_hint = "유틸리티 애드온 (프롬프트 동기화 미사용, addons/spotify/mcp_server.py 독립 실행)"

    def __init__(
        self,
        *,
        config_path: Optional[Path] = None,
        tokens_path: Optional[Path] = None,
    ) -> None:
        self._config_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
        self._tokens_path = Path(tokens_path) if tokens_path is not None else DEFAULT_TOKENS_PATH

    def init_utility_config(self) -> Dict[str, Any]:
        """Creates config.local.json from config.example.json iff absent (never overwrites)."""
        target = self._config_path
        if target.exists():
            return {
                "ok": True,
                "created": False,
                "path": str(target),
                "message": "이미 config.local.json이 존재합니다 (덮어쓰기 건너뜀).",
            }
        example = target.parent / "config.example.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        if example.is_file():
            shutil.copyfile(example, target)
        else:
            ensure_config_template(target)
        return {
            "ok": True,
            "created": True,
            "path": str(target),
            "message": "config.local.json 생성 완료 — 폴더를 열어 client_id를 입력하십시오.",
        }

    def utility_status(self) -> Optional[Dict[str, Any]]:
        """Returns non-secret local-only setup/auth status for Persona Studio UI."""
        addon_dir = Path(__file__).resolve().parent
        auth_py = addon_dir / "auth.py"
        mcp_py = addon_dir / "mcp_server.py"
        doc_path = addon_dir / "README.md"
        setup_cmd = _format_setup_command(auth_py)
        mcp_entry_cfg: Dict[str, Any] = {
            "command": "py" if sys.platform == "win32" else "python3",
            "args": ["-3", str(mcp_py)] if sys.platform == "win32" else [str(mcp_py)],
        }
        if sys.platform == "win32":
            mcp_entry_cfg["env"] = {"PYTHONUTF8": "1"}
        mcp_snippet = json.dumps({"mcpServers": {"spotify": mcp_entry_cfg}}, ensure_ascii=False, indent=2)

        checklist = [
            "1. config.local.json 생성 후 Spotify Dashboard Personal 앱 Client ID 입력",
            "2. 로그인 명령 복사·실행으로 PKCE 승인 완료 (Redirect URI: 127.0.0.1:8888/callback)",
            "3. MCP JSON 복사 후 클라이언트에 등록하고 재시작",
        ]

        base: Dict[str, Any] = {
            "setup_command": setup_cmd,
            "mcp_snippet": mcp_snippet,
            "doc_path": str(doc_path) if doc_path.is_file() else "",
            "folder_path": str(addon_dir),
            "warning": "",
            "checklist": checklist,
            "can_init_config": not self._config_path.exists(),
            "init_config_label": "예제 설정 생성",
        }
        try:
            cfg = load_spotify_config(config_path=self._config_path, tokens_path=self._tokens_path)
            st = SpotifyTokenStore(cfg).status_summary()
        except SpotifyAuthError as exc:
            err_state = "config_error" if exc.code in ("invalid_config", "invalid_redirect_uri") else "error"
            base.update(
                {
                    "state": err_state,
                    "badge": "설정 오류" if err_state == "config_error" else "오류",
                    "summary": str(exc),
                }
            )
            return base

        if not st.get("configured"):
            msg = (
                "config.local.json이 없습니다. 예제 설정 생성 버튼으로 파일을 만드십시오."
                if not self._config_path.exists()
                else "config.local.json에 client_id가 비어 있습니다."
            )
            base.update(
                {
                    "state": "not_configured",
                    "badge": "미설정",
                    "summary": msg,
                }
            )
            return base

        scopes = st.get("scopes") or []
        scope_cnt = len(scopes)
        scope_warning = str(st.get("scope_warning") or "")
        if not st.get("authorized"):
            base.update(
                {
                    "state": "needs_auth",
                    "badge": "로그인 필요",
                    "summary": f"Client ID 설정됨 · PKCE 로그인 필요 (요청 스코프 {scope_cnt}종)",
                    "warning": scope_warning,
                }
            )
            return base

        age_days = st.get("authorized_age_days")
        age_txt = f" · 발급 {age_days}일 경과" if age_days is not None else ""
        warning_parts = [w for w in (str(st.get("lifetime_warning") or ""), scope_warning) if w]
        warning = " / ".join(warning_parts)
        # Distinguish expired 1h access token with live refresh token from real re-auth expiry.
        if age_days is not None and age_days >= REFRESH_TOKEN_MAX_DAYS:
            base.update(
                {
                    "state": "needs_auth",
                    "badge": "재인증 필요",
                    "summary": f"리프레시 토큰 6개월 수명 경과 가능성 높음 · 스코프 {scope_cnt}종{age_txt}",
                    "warning": warning,
                }
            )
            return base

        if not st.get("access_token_valid"):
            base.update(
                {
                    "state": "refreshable",
                    "badge": "자동 갱신 가능",
                    "summary": f"액세스 토큰 만료됨(다음 호출 시 자동 갱신) · 스코프 {scope_cnt}종{age_txt}",
                    "warning": warning,
                }
            )
            return base

        base.update(
            {
                "state": "connected",
                "badge": "연결됨",
                "summary": f"PKCE 인증 완료 · 스코프 {scope_cnt}종{age_txt}",
                "warning": warning,
            }
        )
        return base

    def sync(
        self,
        *,
        store: PersonaStore,
        addon_cfg: Dict[str, Any],
        db_path: Path,
        legacy_json_path: Path,
    ) -> Dict[str, Any]:
        """Reports local Spotify MCP setup/auth state without modifying persona files or DB."""
        try:
            cfg = load_spotify_config()
            status = SpotifyTokenStore(cfg).status_summary()
            return {
                "target": self.id,
                "ok": True,
                "mode": "mcp_utility",
                "configured": status["configured"],
                "authorized": status["authorized"],
                "mcp_entry": str(Path(__file__).resolve().parent / "mcp_server.py"),
            }
        except SpotifyAuthError as exc:
            return {
                "target": self.id,
                "ok": True,
                "mode": "mcp_utility",
                "configured": False,
                "authorized": False,
                "warning": str(exc),
            }


def create_addon() -> AddonPlugin:
    return SpotifyAddon()
