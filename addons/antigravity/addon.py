"""Official built-in Antigravity Addon (single-slot zero-restart hotswap + auto MCP bundling)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from loci.addons import (
    AddonPlugin,
    FieldSpec,
    _atomic_write_json,
    _atomic_write_text,
    backup_if_changed,
)
from loci.registry import BASE_DIR, PersonaStore, slugify_persona_id

MCP_SERVER_NAME = "method-of-loci"
SIDECAR_FOLDER_NAME = "loci-stage"

DEFAULT_ANTIGRAVITY_MEMORY_ADDON = """# Method of Loci — 기억 궁전 연동 규칙

`method-of-loci` MCP 서버가 연결되어 있으면 아래 저토큰 규칙으로 장기 기억(`palace.db`)을 운용한다.

- 세션 부팅: 대화가 실질적으로 시작될 때 `loci_wakeup`을 세션당 1회만 호출해 L0 정체성, L1 핵심 제목, 최근 공용 라운지, 방 지도를 로드한다.
- 온디맨드 회상: 매 턴 검색하지 않는다. 과거 대화, 사용자 선호, 프로젝트 구조, 타 앱 연동 기록이 실제로 필요할 때만 `loci_recall`을 호출한다. 원문 전체가 꼭 필요할 때만 `loci_get`을 쓴다.
- 증류 저장: 대화 원문을 통째로 저장하지 않는다. 지속 가치가 있는 사실, 취향, 결정, 에피소드만 3~5문장 이내로 압축해 중요한 분기점이나 세션 마무리 시점에만 `loci_remember`를 호출한다.
- 사실 갱신: 기존 기억이 바뀌었으면 중복 저장 대신 `loci_supersede`로 구 서랍을 만료 처리한다.
- 스코프 분리: 객관 프로필, 프로젝트 구조, 공용 라운지는 `scope="shared"`에, 현재 페르소나만의 1대1 에피소드와 관계 맥락은 전용 스코프에 저장한다.
- 실시간 표정 연출: 감정이 뚜렷한 대화 분기점에서는 `loci_mood`로 현재 표정(`smug`, `scorn`, `happy_closed`, `flustered`, `annoyed`, `serious`, `dead_eyes`, `teasing`, `shocked`, `gentle`)과 포즈를 가볍게 갱신해 Persona Stage에 실시간 반영한다.
- 보안 금지: API 키, 비밀번호, OAuth 토큰 등 민감 자격 증명은 절대 저장하지 않는다.
"""


def default_antigravity_plugins_dir() -> str:
    """Returns `~/.gemini/config/plugins` when present on the host, else empty string."""
    candidate = Path.home() / ".gemini" / "config" / "plugins"
    return str(candidate) if candidate.is_dir() else ""


def _resolve_python_executable(executable: Optional[str] = None) -> str:
    """Resolves a console-capable Python binary (avoids pythonw.exe breaking stdio MCP)."""
    exe = Path(executable or sys.executable)
    if exe.name.lower() == "pythonw.exe":
        console_py = exe.with_name("python.exe")
        if console_py.is_file():
            return str(console_py)
    return str(exe)


def build_plugin_mcp_config(
    *,
    base_dir: Path = BASE_DIR,
    python_executable: Optional[str] = None,
) -> Dict[str, Any]:
    """Builds plugin-local `mcp_config.json` pointing to this installation's MCP server."""
    mcp_script = Path(base_dir) / "adapters" / "mcp_server.py"
    return {
        "mcpServers": {
            MCP_SERVER_NAME: {
                "command": _resolve_python_executable(python_executable),
                "args": [str(mcp_script)],
                "env": {
                    "PYTHONUTF8": "1",
                },
            }
        }
    }


def build_plugin_sidecar_config(
    *,
    base_dir: Path = BASE_DIR,
    python_executable: Optional[str] = None,
) -> Dict[str, Any]:
    """Builds plugin-local `sidecars/loci-stage/sidecar.json` for Antigravity AUX_PANE."""
    root = Path(base_dir).resolve()
    server_script = root / "sidecars" / "loci_stage" / "server.py"
    return {
        "command": _resolve_python_executable(python_executable),
        "args": [str(server_script)],
        "env": {
            "PYTHONUTF8": "1",
            "LOCI_ROOT_DIR": str(root),
        },
        "restart_policy": "always",
        "display_name": "Persona Stage",
        "description": (
            "Zero-hook lightweight Live2D WebGL & avatar stage, Method of Loci persona switcher, "
            "context compaction & KV-cache telemetry, and Fail-Closed quota HUD (never exposes reasoning text)."
        ),
        "has_web_ui": True,
        "ui_config": {
            "display_name": "Persona Stage",
            "views": [
                {
                    "path": "/",
                    "entrypoint": "SIDECAR_UI_ENTRYPOINT_AUX_PANE",
                    "title": "Persona Stage",
                }
            ],
        },
    }


def has_global_loci_mcp(plugins_dir: Path) -> bool:
    """Checks whether the user's global `mcp_config.json` already registers `method-of-loci`."""
    global_mcp = Path(plugins_dir).parent / "mcp_config.json"
    if not global_mcp.is_file():
        return False
    try:
        data = json.loads(global_mcp.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            servers = data.get("mcpServers")
            if isinstance(servers, dict) and MCP_SERVER_NAME in servers:
                return True
    except Exception:
        pass
    return False


def _write_json_if_changed(path: Path, data: Any) -> bool:
    """Writes JSON atomically only when serialized content differs (prevents sidecar restarts)."""
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == serialized:
            return False
    except OSError:
        pass
    _atomic_write_text(path, serialized)
    return True


class AntigravityAddon(AddonPlugin):
    """Single-slot zero-restart Antigravity plugin sync (`rules/AGENTS.md` + auto `mcp_config.json`)."""

    id = "antigravity"
    display_name = "Antigravity"
    description = "Antigravity 단일 핫스왑 슬롯(rules/AGENTS.md + MCP 자동 번들링) 무재기동 동기화"
    badge_label = "AGY LIVE"
    order = 10

    opt_in_per_persona = False
    supports_import = False
    supports_hotswap = True

    addon_md_hint = "Antigravity AGENTS.md 하단 자동 합본 (비어 있으면 기본 기억 규칙 삽입)"
    default_prompt_addon = DEFAULT_ANTIGRAVITY_MEMORY_ADDON

    def config_fields(self) -> List[FieldSpec]:
        return [
            FieldSpec(
                key="plugins_dir",
                label="Antigravity plugins 폴더 경로 (비워두면 비활성화)",
                kind="dir",
                default=default_antigravity_plugins_dir(),
                placeholder=r"예: C:\Users\<USER>\.gemini\config\plugins",
            ),
            FieldSpec(
                key="slot_plugin",
                label="Antigravity 단일 핫스왑 슬롯 플러그인명 (재실행 없이 AGENTS.md 교체)",
                kind="text",
                default="Persona-Studio",
                placeholder="Persona-Studio",
            ),
        ]

    def compose_prompt(self, store: PersonaStore, persona_id: str) -> str:
        """Composes core prompt.md + addons/antigravity.md (falls back to default memory protocol)."""
        record = store.get_persona(persona_id)
        if not record:
            raise ValueError(f"Persona '{persona_id}' not found")
        parts: List[str] = []
        core = record["prompt"].strip()
        if core:
            parts.append(core)
        agy_addon = (record.get("addons") or {}).get(self.id, "").strip()
        parts.append(agy_addon if agy_addon else self.default_prompt_addon.strip())
        return "\n\n".join(parts).rstrip() + "\n"

    def hotswap_status_label(self, store: PersonaStore, addon_cfg: Dict[str, Any]) -> str:
        cfg = store.load_config()
        default_id = cfg.get("default_persona") or "-"
        slot_name = str(addon_cfg.get("slot_plugin") or "Persona-Studio").strip() or "Persona-Studio"
        return f"AGY: {default_id} → {slot_name}"

    def _write_slot_plugin(
        self,
        *,
        store: PersonaStore,
        record: Dict[str, Any],
        plugin_dir: Path,
        plugin_name: str,
        display_title: Optional[str] = None,
        bundle_mcp: bool = False,
        bundle_sidecar: bool = True,
    ) -> Dict[str, Any]:
        rules_dir = plugin_dir / "rules"
        rules_dir.mkdir(parents=True, exist_ok=True)

        plugin_json_path = plugin_dir / "plugin.json"
        kebab_name = slugify_persona_id(plugin_name).replace("_", "-")
        plugin_meta: Dict[str, Any] = {
            "name": kebab_name,
            "displayName": plugin_name,
            "version": "1.0.0",
            "description": display_title
            or f"Method of Loci — {plugin_name} 단일 핫스왑 슬롯 (현재 활성: {record['display_name']})",
        }
        logo_dst = plugin_dir / "assets" / "logo.png"
        has_logo = store.export_avatar_png(record["id"], logo_dst)
        if not has_logo:
            logo_src = BASE_DIR / "assets" / "icon.png"
            if logo_src.is_file():
                logo_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(logo_src, logo_dst)
                has_logo = True
        if has_logo:
            plugin_meta["logo"] = "assets/logo.png"
        _write_json_if_changed(plugin_json_path, plugin_meta)

        agents_md = self.compose_prompt(store, record["id"])
        agents_path = rules_dir / "AGENTS.md"
        backed_up = backup_if_changed(agents_path, agents_md)
        _atomic_write_text(agents_path, agents_md)

        # Bundle plugin-local mcp_config.json for zero-config onboarding (unless already in global config)
        mcp_path = plugin_dir / "mcp_config.json"
        if bundle_mcp:
            _write_json_if_changed(mcp_path, build_plugin_mcp_config())
        elif mcp_path.exists():
            try:
                mcp_path.unlink()
            except OSError:
                pass

        # Bundle native zero-hook AUX_PANE sidecar manifest when server script is available
        # Avoid rewriting sidecar.json when unchanged so Antigravity does not restart the live sidecar
        sidecar_bundled = False
        sidecar_server = BASE_DIR / "sidecars" / "loci_stage" / "server.py"
        if bundle_sidecar and sidecar_server.is_file():
            sidecar_json_path = plugin_dir / "sidecars" / SIDECAR_FOLDER_NAME / "sidecar.json"
            _write_json_if_changed(sidecar_json_path, build_plugin_sidecar_config())
            sidecar_bundled = True

        # Clean up obsolete standalone rule file since memory rules are merged into AGENTS.md
        legacy_rule = rules_dir / "method-of-loci.md"
        if legacy_rule.exists():
            try:
                legacy_rule.unlink()
            except OSError:
                pass

        return {
            "id": record["id"],
            "plugin": plugin_name,
            "agents_md": str(agents_path),
            "backed_up": backed_up,
            "mcp_bundled": bundle_mcp,
            "sidecar_bundled": sidecar_bundled,
        }

    def sync(
        self,
        *,
        store: PersonaStore,
        addon_cfg: Dict[str, Any],
        db_path: Path,
        legacy_json_path: Path,
    ) -> Dict[str, Any]:
        auto_detected = False
        if "plugins_dir" in addon_cfg:
            raw_dir = str(addon_cfg.get("plugins_dir") or "").strip()
        else:
            raw_dir = default_antigravity_plugins_dir()
            auto_detected = bool(raw_dir)

        if not raw_dir:
            return {
                "target": self.id,
                "ok": True,
                "skipped": True,
                "reason": "plugins_dir not configured",
                "synced": [],
            }

        plugins_dir = Path(raw_dir)
        cfg = store.load_config()
        active_id = str(cfg.get("default_persona") or "").strip()
        record = store.get_persona(active_id) if active_id else None
        if record is None:
            all_items = store.list_all()
            record = all_items[0] if all_items else None
        if record is None:
            return {
                "target": self.id,
                "ok": True,
                "skipped": True,
                "reason": "no personas available to sync",
                "synced": [],
            }

        slot_name = str(addon_cfg.get("slot_plugin") or "Persona-Studio").strip() or "Persona-Studio"
        slot_dir = plugins_dir / slot_name
        bundle_mcp = not has_global_loci_mcp(plugins_dir)
        entry = self._write_slot_plugin(
            store=store,
            record=record,
            plugin_dir=slot_dir,
            plugin_name=slot_name,
            display_title=f"Method of Loci — Persona Studio 단일 핫스왑 슬롯 (현재 활성: {record['display_name']})",
            bundle_mcp=bundle_mcp,
        )

        if auto_detected:
            updated_cfg = dict(addon_cfg)
            updated_cfg["plugins_dir"] = str(plugins_dir)
            updated_cfg.setdefault("slot_plugin", slot_name)
            store.set_addon_config(self.id, updated_cfg)

        return {
            "target": self.id,
            "ok": True,
            "mode": "single_slot",
            "slot_plugin": slot_name,
            "active_persona": record["id"],
            "mcp_bundled": bundle_mcp,
            "sidecar_bundled": bool(entry.get("sidecar_bundled")),
            "auto_detected": auto_detected,
            "synced": [entry],
        }

    def export_standalone_plugin(
        self,
        store: PersonaStore,
        persona_id: str,
        dest_plugins_dir: Path | str,
        plugin_name: Optional[str] = None,
        *,
        include_mcp: bool = False,
    ) -> Dict[str, Any]:
        """Exports a single distributable Antigravity plugin folder on demand."""
        record = store.get_persona(persona_id)
        if not record:
            raise ValueError(f"Persona '{persona_id}' not found")
        pname = (plugin_name or f"persona-{slugify_persona_id(record['id'])}").strip()
        plugin_dir = Path(dest_plugins_dir) / pname
        return self._write_slot_plugin(
            store=store,
            record=record,
            plugin_dir=plugin_dir,
            plugin_name=pname,
            bundle_mcp=include_mcp,
        )


def create_addon() -> AddonPlugin:
    return AntigravityAddon()
