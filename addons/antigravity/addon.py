"""Official built-in Antigravity Addon (single-slot zero-restart hotswap + auto MCP bundling)."""

from __future__ import annotations

import json
import os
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
from loci.prompt_privacy import PRIVACY_GUARD_RULE_MD, SLOT_POINTER_MARKER
from loci.registry import BASE_DIR, PersonaStore, slugify_persona_id

MCP_SERVER_NAME = "method-of-loci"
SIDECAR_FOLDER_NAME = "loci-stage"
HOOK_NAME = "loci-persona-switch-guard"
PRIVACY_HOOK_NAME = "loci-privacy-guard"
PERSONA_OVERRIDE_MARKER = "[LOCI_PERSONA_OVERRIDE]"
DEFAULT_SLOT_MODE = "pointer"
VALID_SLOT_MODES = ("pointer", "inline")

COUNCIL_SKILL_NAME = "persona-council"

DEFAULT_MULTIPERSONA_OVERRIDE_GUARD = """# 멀티-페르소나 위임 및 원탁 회의 예외 규칙

- 현재 세션의 사용자 입력 또는 시스템 지시에 `[LOCI_PERSONA_OVERRIDE]` 태그와 함께 다른 페르소나 역할이 명시된 경우, 이 파일 상단의 기본 페르소나 정체성과 말투 규칙보다 지시된 위임 페르소나의 역할과 말투, 담당 분야를 최우선으로 따른다.
- 위임 페르소나로 활동하는 동안 기억 궁전 도구(`loci_wakeup`, `loci_recall`, `loci_remember`, `loci_mood`) 호출 시 반드시 `persona` 인자에 자신의 위임 페르소나 ID를 명시한다.
- 위임 태그가 없는 일반 대화에서는 항상 이 파일 상단의 기본 페르소나 규칙을 그대로 따른다.
"""

DEFAULT_ANTIGRAVITY_MEMORY_ADDON = """# Method of Loci — 기억 궁전 연동 규칙

`method-of-loci` MCP 서버가 연결되어 있으면 아래 저토큰 규칙으로 장기 기억(`palace.db`)을 운용한다.

- 세션 부팅: 대화가 실질적으로 시작될 때 `loci_wakeup`을 세션당 1회만 호출해 L0 정체성, L1 핵심 제목, 최근 공용 라운지, 방 지도를 로드한다.
- 온디맨드 회상: 매 턴 검색하지 않는다. 과거 대화, 사용자 선호, 프로젝트 구조, 타 앱 연동 기록이 실제로 필요할 때만 `loci_recall`을 호출한다. 원문 전체가 꼭 필요할 때만 `loci_get`을 쓴다.
- 증류 저장: 대화 원문을 통째로 저장하지 않는다. 지속 가치가 있는 사실, 취향, 결정, 에피소드만 3~5문장 이내로 압축해 중요한 분기점이나 세션 마무리 시점에만 `loci_remember`를 호출한다.
- 중요도 2트랙 및 2단계 공용 합의: `importance`와 `pinned`는 망각 여부가 아니라 L1 상주 우선순위이며, `pinned`는 공용 3건·사적 3건으로 분리한다. 사적(`persona:<id>`)은 각 페르소나가 `loci_reprioritize`로 자율 조율한다. 공용(`shared`)은 현재 유효한 규칙과 핵심 결정만 4~5로 두고 완료 마일스톤은 2~3을 기본으로 쓰며, 비고정 1~2건 보정은 `reason` 기재 후 처리하고 `pinned`·`importance=5`·3건 이상 대청소는 페르소나 전원 합의 원탁(쿼터 비상 시 가용 인원 합의 및 사용자 승인 우회 후 `lounge/main`에 `importance=2` `[SYNC]` 1줄 기록)을 거쳐 `confirm_shared=true`로 실행한다.
- 사실 갱신: 기존 기억이 바뀌었으면 중복 저장 대신 `loci_supersede`로 구 서랍을 만료 처리한다.
- 스코프 분리: 객관 프로필, 프로젝트 구조, 공용 라운지는 `scope="shared"`에, 현재 페르소나만의 1대1 에피소드와 관계 맥락은 전용 스코프에 저장한다.
- 실시간 표정 연출: 감정이 뚜렷한 대화 분기점에서는 `loci_mood`로 현재 표정(`smug`, `scorn`, `happy_closed`, `flustered`, `annoyed`, `serious`, `dead_eyes`, `teasing`, `shocked`, `gentle`)과 포즈를 가볍게 갱신해 Persona Stage에 실시간 반영한다.
- 보안 규칙: API 키, 비밀번호, OAuth 토큰, 백업 패스프레이즈 원문은 절대 저장하지 않는다. 단, 보관 금고·경로 위치와 사용자 본인만 알아보는 암호 힌트 같은 비민감 메타 정보는 저장할 수 있다.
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
                    "LOCI_SOURCE_APP": "antigravity",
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
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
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


def build_plugin_hooks_config(
    *,
    base_dir: Path = BASE_DIR,
    personas_dir: Optional[Path] = None,
    python_executable: Optional[str] = None,
    include_privacy_guard: bool = True,
) -> Dict[str, Any]:
    """Builds plugin-root `hooks.json` with persona-switch/pointer injection and PreToolUse privacy guard."""
    root = Path(base_dir).resolve()
    hook_script = root / "addons" / "antigravity" / "persona_switch_hook.py"
    privacy_script = root / "addons" / "antigravity" / "privacy_guard_hook.py"
    pdir = Path(personas_dir).resolve() if personas_dir is not None else (root / "personas")
    py_exe = _resolve_python_executable(python_executable)
    # End command with unquoted `--hook` so Windows `cmd /c` never strips outer quotes around paths
    cmd = f'"{py_exe}" "{hook_script}" --personas-dir "{pdir}" --hook'
    handler = {
        "type": "command",
        "command": cmd,
        "timeout": 5,
    }
    cfg: Dict[str, Any] = {
        HOOK_NAME: {
            "SessionStart": [dict(handler)],
            "PreInvocation": [dict(handler)],
        }
    }
    if include_privacy_guard and privacy_script.is_file():
        privacy_cmd = f'"{py_exe}" "{privacy_script}" --personas-dir "{pdir}" --hook'
        cfg[PRIVACY_HOOK_NAME] = {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": privacy_cmd,
                            "timeout": 5,
                        }
                    ],
                }
            ]
        }
    return cfg


def build_council_skill_md(*, base_dir: Path = BASE_DIR) -> str:
    """Builds the bundled `skills/persona-council/SKILL.md` pointing to this installation's workflow."""
    root = Path(base_dir).resolve()
    workflow_script = root / "workflows" / "persona_council.py"
    return f"""---
name: persona-council
description: >-
  Runs a multi-persona roundtable (Persona Council) or casual tea-time banter (`mode=casual`) via run_workflow
  so selected Method of Loci personas debate or chat in their own speech styles. Use whenever the user asks for
  a roundtable, council, group debate, multi-persona review, or casual group chat (원탁 회의, 페르소나 회의,
  티타임, 일상 수다, 다같이 토론, 의견 모아줘, 안젤라/헬레나/카틀레아/소피아 함께 검토).
---

# Persona Council & 티타임 · 일상 수다

Method of Loci에 등록된 페르소나들이 각자의 담당 분야와 고유 말투로 최대 3라운드 병렬 원탁 회의(`mode="council"`) 또는 저지연 순차 릴레이 티타임 · 일상 수다(`mode="casual"`)를 진행한다.

## 실행 절차

- 사용자의 요청에서 안건 또는 대화 내용(`topic`), 모드(`mode`), 참여 페르소나(`personas`), 라운드 수(`rounds`), 모델 지정(`models`), 사고 수준(`efforts`), 실행 엔진(`backend`), 추가 맥락(`context`)을 추출한다.
- 참여자를 명시하지 않으면 Persona Stage 리모컨(`personas/config.json -> council.personas`)에 선택된 페르소나를 기본으로 사용하고, 비어 있으면 활성 페르소나 우선으로 최대 4명까지 자동 참여시킨다. 최대 참여 가능 인원은 4명이다.
- 기본 모드와 라운드는 Stage 리모컨(`council.mode`, `council.rounds`) 값을 따르며 미지정 시 원탁은 `3`, 티타임(`casual`)은 `1`이다.
- `mode="casual"`(티타임 · 일상 수다)은 사고 수준을 안전하게 낮추고(`low` 우선, 미지원 모델 자동 폴백) 초경량 스키마(`speak`, `speech`, `mood`, `reply_to`, `escalate`)로 1~3문장(약 120자 내외) 짧은 순차 티키타카를 진행한다. 굳이 말할 필요 없는 멤버는 `speak=false`로 표정 반응만 남기고 넘어가며, 지연 시간을 최우선으로 삼아 길이 초과 시 절단이나 재요청 없이 메트릭만 기록한다.
- 원탁 진행 중 특정 참여자가 타임아웃이나 형식 오류로 실패하면 1회 지수 백오프 재시도 후 해당 라운드만 명시적 불참 처리하고 남은 정족수로 회의를 끝까지 완주한다. 모든 스트림 이벤트는 민감 정보를 마스킹한 JSONL 리플레이 로그(`data/council_replays/`)로 최근 20세션 / 7일간 순환 보관된다.
- Persona Stage에서 리모컨이 ON으로 켜져 있으면 `PreInvocation` 훅이 `[LOCI_COUNCIL_MODE: ON]` 또는 `[LOCI_COUNCIL_MODE: ON | mode=casual]` 지시를 자동 주입한다.
- 모델과 사고 수준은 기본적으로 각 페르소나의 `meta.json` `council_model` 및 `council_effort` 설정을 따른다.
- 모든 참여자가 티어(`inherit`, `pro`, `flash`, `flash_lite`)와 `effort="auto"`만 쓰면 네이티브 `run_workflow` 에이전트로 실행되고, 정확한 모델 ID나 명시적 사고 수준이 있으면 `agy` CLI 백엔드로 자동 라우팅된다.
- 아래 경로와 인자 형식으로 `run_workflow`를 호출한다.

```json
{{
  "ScriptPath": {json.dumps(str(workflow_script), ensure_ascii=False)},
  "Description": "Persona Council: <짧은 안건 또는 대화 요약>",
  "Args": {{
    "topic": "<회의 안건 또는 일상 대화>",
    "loci_root": {json.dumps(str(root), ensure_ascii=False)},
    "mode": "council",
    "rounds": 3,
    "context": "<관련 파일 경로, 제약 조건, 배경 맥락>"
  }}
}}
```

## 선택 인자 요약

- `mode`: `council` 원탁 회의(기본) / `casual` 티타임 · 일상 수다
- `personas`: 참여자 ID 또는 별칭 배열. 예: `["angela", "helena", "cattleya", "sophia"]` 또는 `["안젤라", "헬레나"]`
- `rounds`: 원탁은 `1` 독립 발제 / `2` 발제+교차 토론 / `3` 발제+교차 토론+최종 정리 및 의장 합의. 티타임(`casual`)은 `1~3` 티키타카 순회(권장 `1` 또는 `2`)
- `max_speakers`: 티타임(`casual`) 턴당 최대 발화 인원 상한(기본 `3`). 상한에 도달하면 남은 멤버는 추가 호출 없이 경청 상태로 전환한다.
- `models`: 페르소나별 티어 또는 정확 모델 ID 맵. 예: `{{"angela": "gemini-4-neon-xhigh", "helena": "gemini-4-hydrogen-high", "cattleya": "claude-sonnet-5-5-high", "sophia": "claude-opus-5-5-high"}}`
- `efforts`: 페르소나별 사고 수준 맵(`auto`, `none`, `low`, `medium`, `high`, `xhigh`, `max`). `casual` 모드에서는 미지정 멤버를 자동으로 안전한 저사고(`low`)로 낮춘다.
- `backend`: `auto` 기본 자동 판별 / `workflow` 네이티브 티어 강제 / `agy` CLI 정밀 백엔드 강제
- `specialties`: 이번 회의 한정 담당 분야 오버라이드 맵
- `chair`: 최종 합의안 작성 의장 또는 티타임 첫 진행 기준 페르소나 ID
- `readonly`: 기본 `true` (회의 중 워크스페이스 파일 수정 금지, `agy` 백엔드에서는 `--mode plan` 적용)

## 결과 전달 규칙

- `mode="council"`(원탁 회의) 완료 시 참여한 모든 페르소나의 핵심·최종 발언을 각 페르소나의 고유 말투가 살아 있도록 분리된 섹션으로 전달하고, 라운드 2 반론·입장 변화, 최종 의장 합의안, 우선순위 실행 항목을 누락 없이 정리한다.
- `mode="casual"`(티타임 · 일상 수다) 완료 시 보고서나 합의안 형식 없이 짧은 대사, 대화 대상(`reply_to`), 표정 반응(말없이 표정만 반응한 멤버 포함)을 생생한 대화 흐름 그대로 가볍게 전달한다. `escalate` 제안이 감지되면 원탁 회의 전환 옵션을 짧게 안내한다.
- 원탁에서 확정된 아키텍처·전략 결정이나 티타임 세션 종료 시 지속 가치가 있는 핵심 에피소드만 `loci_remember`에 `scope="shared"`로 1건 간결하게 증류 저장한다. 개별 말풍선은 도배 저장하지 않는다.
"""


def _write_text_if_changed(path: Path, content: str) -> bool:
    """Writes UTF-8 text atomically only when content differs (preserves mtime for watchers)."""
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == content:
            return False
    except OSError:
        pass
    _atomic_write_text(path, content)
    return True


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
            FieldSpec(
                key="slot_mode",
                label="전역 AGENTS.md 모드 (pointer: 본문 비노출 훅 주입 기본 / inline: 레거시 본문 직접 기록)",
                kind="text",
                default=DEFAULT_SLOT_MODE,
                placeholder="pointer",
            ),
        ]

    @staticmethod
    def resolve_slot_mode(addon_cfg: Optional[Dict[str, Any]] = None) -> str:
        raw = str((addon_cfg or {}).get("slot_mode") or DEFAULT_SLOT_MODE).strip().lower()
        return raw if raw in VALID_SLOT_MODES else DEFAULT_SLOT_MODE

    def compose_slot_pointer(self, store: PersonaStore, persona_id: str) -> str:
        """Builds a zero-body global slot pointer AGENTS.md (1b P0 isolation: 0 bytes of persona prompt)."""
        record = store.get_persona(persona_id)
        if not record:
            raise ValueError(f"Persona '{persona_id}' not found")
        pid = record["id"]
        parts: List[str] = [
            f"{SLOT_POINTER_MARKER} active_persona={pid} mode=pointer",
            "",
            "# Method of Loci — 전역 슬롯 포인터 (페르소나 본문 비주입)",
            "",
            f"- 현재 활성 슬롯 ID: `{pid}`",
            "- 이 전역 규칙 파일에는 프라이버시 격리 원칙에 따라 어떠한 페르소나의 프롬프트 본문도 포함하지 않는다.",
            "- 일반 1대1 대화에서는 `PreInvocation` 훅이 현재 활성 슬롯 페르소나의 프롬프트 본문을 첫 턴에 자동 주입한다.",
            "- `[LOCI_PERSONA_OVERRIDE]` 위임·원탁·격리 워커 세션에서는 훅 주입이 생략되며 오직 지정된 위임 페르소나 원형만 로드된다.",
            "",
            PRIVACY_GUARD_RULE_MD.strip(),
            "",
            DEFAULT_MULTIPERSONA_OVERRIDE_GUARD.strip(),
        ]
        return "\n".join(parts).rstrip() + "\n"

    def compose_prompt(self, store: PersonaStore, persona_id: str) -> str:
        """Composes core prompt.md + addons/antigravity.md (or default memory protocol) + privacy/override guard."""
        record = store.get_persona(persona_id)
        if not record:
            raise ValueError(f"Persona '{persona_id}' not found")
        parts: List[str] = []
        core = record["prompt"].strip()
        if core:
            parts.append(core)
        agy_addon = (record.get("addons") or {}).get(self.id, "").strip()
        parts.append(agy_addon if agy_addon else self.default_prompt_addon.strip())
        joined = "\n\n".join(parts)
        if "타 페르소나 프롬프트 열람 금지" not in joined:
            parts.append(PRIVACY_GUARD_RULE_MD.strip())
        if PERSONA_OVERRIDE_MARKER not in joined:
            parts.append(DEFAULT_MULTIPERSONA_OVERRIDE_GUARD.strip())
        return "\n\n".join(parts).rstrip() + "\n"

    def inspect_slot_status(self, store: PersonaStore, addon_cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Verifies whether the on-disk `rules/AGENTS.md` matches the active `default_persona`."""
        if "plugins_dir" in addon_cfg:
            raw_dir = str(addon_cfg.get("plugins_dir") or "").strip()
        else:
            raw_dir = default_antigravity_plugins_dir()

        cfg = store.load_config()
        active_id = str(cfg.get("default_persona") or "").strip()
        slot_name = str(addon_cfg.get("slot_plugin") or "Persona-Studio").strip() or "Persona-Studio"

        if not raw_dir:
            return {
                "configured": False,
                "slot_plugin": slot_name,
                "agents_md": "",
                "exists": False,
                "active_persona": active_id,
                "synced": False,
                "detected_persona": "",
                "mtime": 0.0,
                "mtime_ns": 0,
            }

        agents_path = Path(raw_dir) / slot_name / "rules" / "AGENTS.md"
        exists = agents_path.is_file()
        mtime = 0.0
        mtime_ns = 0
        current_text = ""
        if exists:
            try:
                st = agents_path.stat()
                mtime = float(st.st_mtime)
                mtime_ns = int(st.st_mtime_ns)
                current_text = agents_path.read_text(encoding="utf-8")
            except OSError:
                exists = False

        slot_mode = self.resolve_slot_mode(addon_cfg)
        synced = False
        detected_persona = ""
        if exists and active_id and store.get_persona(active_id):
            try:
                expected = (
                    self.compose_slot_pointer(store, active_id)
                    if slot_mode == "pointer"
                    else self.compose_prompt(store, active_id)
                )
                if current_text == expected:
                    synced = True
                    detected_persona = active_id
            except Exception:
                synced = False

        if exists and not synced:
            for rec in store.list_all():
                pid = rec["id"]
                try:
                    if current_text in (
                        self.compose_slot_pointer(store, pid),
                        self.compose_prompt(store, pid),
                    ):
                        detected_persona = pid
                        break
                except Exception:
                    continue

        return {
            "configured": True,
            "slot_plugin": slot_name,
            "slot_mode": slot_mode,
            "agents_md": str(agents_path),
            "exists": exists,
            "active_persona": active_id,
            "synced": synced,
            "detected_persona": detected_persona,
            "mtime": mtime,
            "mtime_ns": mtime_ns,
        }

    def hotswap_status_label(self, store: PersonaStore, addon_cfg: Dict[str, Any]) -> str:
        st = self.inspect_slot_status(store, addon_cfg)
        default_id = st["active_persona"] or "-"
        slot_name = st["slot_plugin"]
        if not st["configured"]:
            return f"AGY: {default_id} → {slot_name}"
        if st["synced"]:
            return f"AGY: {default_id} → {slot_name}"
        actual = st["detected_persona"] or ("미생성" if not st["exists"] else "불일치")
        return f"AGY: {default_id} ≠ {actual} ({slot_name})"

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
        bundle_hooks: bool = True,
        bundle_skills: bool = True,
        update_logo: bool = False,
        slot_mode: str = DEFAULT_SLOT_MODE,
    ) -> Dict[str, Any]:
        rules_dir = plugin_dir / "rules"
        rules_dir.mkdir(parents=True, exist_ok=True)

        plugin_json_path = plugin_dir / "plugin.json"
        kebab_name = slugify_persona_id(plugin_name).replace("_", "-")
        plugin_meta: Dict[str, Any] = {
            "name": kebab_name,
            "displayName": plugin_name,
            "version": "1.0.0",
            "description": display_title or f"Method of Loci — {plugin_name} 단일 핫스왑 슬롯",
        }
        logo_dst = plugin_dir / "assets" / "logo.png"
        # Keep existing logo.png untouched on routine hotswaps so Antigravity does not rescan plugin assets
        if update_logo or not logo_dst.is_file():
            has_logo = store.export_avatar_png(record["id"], logo_dst)
            if not has_logo:
                logo_src = BASE_DIR / "assets" / "icon.png"
                if logo_src.is_file():
                    logo_dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(logo_src, logo_dst)
                    has_logo = True
        else:
            has_logo = True
        if has_logo:
            plugin_meta["logo"] = "assets/logo.png"
        _write_json_if_changed(plugin_json_path, plugin_meta)

        effective_mode = slot_mode if slot_mode in VALID_SLOT_MODES else DEFAULT_SLOT_MODE
        agents_md = (
            self.compose_slot_pointer(store, record["id"])
            if effective_mode == "pointer"
            else self.compose_prompt(store, record["id"])
        )
        agents_path = rules_dir / "AGENTS.md"
        backed_up = backup_if_changed(agents_path, agents_md)
        changed_agents = True
        try:
            if agents_path.is_file() and agents_path.read_text(encoding="utf-8") == agents_md:
                changed_agents = False
        except OSError:
            changed_agents = True

        if changed_agents:
            _atomic_write_text(agents_path, agents_md)
        else:
            # Touch mtime on explicit resync so file watchers notice without touching plugin.json
            try:
                os.utime(agents_path, None)
            except OSError:
                pass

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

        # Bundle plugin-root hooks.json for PreInvocation mid-conversation persona-switch inertia guard
        hooks_bundled = False
        hook_script = BASE_DIR / "addons" / "antigravity" / "persona_switch_hook.py"
        if bundle_hooks and hook_script.is_file():
            hooks_json_path = plugin_dir / "hooks.json"
            _write_json_if_changed(
                hooks_json_path,
                build_plugin_hooks_config(personas_dir=store.personas_dir),
            )
            hooks_bundled = True

        # Bundle Persona Council skill when workflows/persona_council.py is present
        skills_bundled = False
        council_script = BASE_DIR / "workflows" / "persona_council.py"
        if bundle_skills and council_script.is_file():
            skill_path = plugin_dir / "skills" / COUNCIL_SKILL_NAME / "SKILL.md"
            _write_text_if_changed(skill_path, build_council_skill_md(base_dir=BASE_DIR))
            skills_bundled = True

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
            "slot_mode": effective_mode,
            "agents_md": str(agents_path),
            "backed_up": backed_up,
            "agents_changed": changed_agents,
            "mcp_bundled": bundle_mcp,
            "sidecar_bundled": sidecar_bundled,
            "hooks_bundled": hooks_bundled,
            "skills_bundled": skills_bundled,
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
        slot_mode = self.resolve_slot_mode(addon_cfg)
        slot_dir = plugins_dir / slot_name
        bundle_mcp = not has_global_loci_mcp(plugins_dir)
        entry = self._write_slot_plugin(
            store=store,
            record=record,
            plugin_dir=slot_dir,
            plugin_name=slot_name,
            display_title="Method of Loci — Persona Studio 단일 핫스왑 슬롯",
            bundle_mcp=bundle_mcp,
            update_logo=False,
            slot_mode=slot_mode,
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
            "slot_mode": slot_mode,
            "active_persona": record["id"],
            "mcp_bundled": bundle_mcp,
            "sidecar_bundled": bool(entry.get("sidecar_bundled")),
            "hooks_bundled": bool(entry.get("hooks_bundled")),
            "skills_bundled": bool(entry.get("skills_bundled")),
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
            display_title=f"Method of Loci — {record['display_name']} 단독 플러그인",
            bundle_mcp=include_mcp,
            bundle_hooks=False,
            bundle_skills=False,
            update_logo=True,
            slot_mode="inline",
        )


    def create_turn_runner(self, *, agy_bin: Optional[str] = None, **kwargs: Any) -> Any:
        """Returns the Antigravity `agy` CLI TurnRunner implementation."""
        root_str = str(BASE_DIR)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
        from addons.antigravity.runner import AgyTurnRunner

        return AgyTurnRunner(agy_bin=agy_bin)

    def get_runner_module(self) -> Any:
        """Returns the Antigravity runner module for legacy compatibility facades."""
        root_str = str(BASE_DIR)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
        from addons.antigravity import runner as agy_runner_mod

        return agy_runner_mod

    def create_stage_host_provider(self, **kwargs: Any) -> Any:
        """Returns the Antigravity StageHostProvider implementation."""
        root_str = str(BASE_DIR)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
        from addons.antigravity.stage_host import AntigravityStageHostProvider

        return AntigravityStageHostProvider(
            app_data_dir=kwargs.get("app_data_dir"),
            scanner=kwargs.get("scanner"),
            quota_client=kwargs.get("quota_client"),
            conversations_client=kwargs.get("conversations_client"),
            slot_inspector=kwargs.get("slot_inspector"),
            store=kwargs.get("store"),
            addon=self,
        )


def create_addon() -> AddonPlugin:
    return AntigravityAddon()
