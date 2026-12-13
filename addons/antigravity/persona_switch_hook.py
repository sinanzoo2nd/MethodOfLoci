"""Lightweight zero-dependency Antigravity SessionStart/PreInvocation hook.

Handles two live Persona Stage integrations without blocking the agent loop:
1. Breaks persona speech inertia when the user hot-swaps the active Method of Loci
   persona mid-conversation.
2. Triggers the Persona Council workflow automatically when the Stage Council
   Remote Control (`personas/config.json -> council.enabled`) is toggled ON.

Remains completely silent on:
- non-zero `invocationNum` follow-up calls within the same turn,
- `[LOCI_PERSONA_OVERRIDE]` delegated / Persona Council worker sessions.

Strictly adheres to Antigravity's protojson hook output contract and fails open
(`{}` + exit 0) on any I/O or parsing error so it never blocks the agent loop.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

OVERRIDE_MARKER = "[LOCI_PERSONA_OVERRIDE]"
STATE_FILENAME = ".loci_persona_hook.json"
MAX_FALLBACK_CONVERSATIONS = 200


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    try:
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
    except Exception:
        pass


def _load_active_persona_info(
    personas_dir: Path,
) -> Tuple[str, Dict[str, Any], Optional[Dict[str, Any]], Dict[str, Any]]:
    cfg = _read_json(personas_dir / "config.json") or {}
    active_id = str(cfg.get("default_persona") or "").strip()
    last_switch = cfg.get("last_switch") if isinstance(cfg.get("last_switch"), dict) else None
    council_cfg = cfg.get("council") if isinstance(cfg.get("council"), dict) else {}
    if not active_id:
        return "", {}, last_switch, council_cfg
    meta = _read_json(personas_dir / active_id / "meta.json") or {}
    return active_id, meta, last_switch, council_cfg


def _existing_persona_ids(personas_dir: Path) -> set[str]:
    out: set[str] = set()
    try:
        if personas_dir.is_dir():
            for child in personas_dir.iterdir():
                if child.is_dir() and not child.name.startswith(".") and (child / "meta.json").is_file():
                    out.add(child.name)
    except OSError:
        pass
    return out


def _inspect_transcript_tail(transcript_path: str) -> Tuple[Optional[int], str]:
    """Reads the tail of transcript.jsonl to return `(last_user_input_step_index, last_step_type)`."""
    if not transcript_path:
        return None, ""
    path = Path(transcript_path)
    if not path.is_file():
        return None, ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > 65536:
                fh.seek(size - 65536)
                fh.readline()  # drop partial first line
            chunk = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return None, ""

    last_step_type = ""
    last_user_step: Optional[int] = None
    for raw_line in reversed(chunk.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        stype = str(obj.get("type") or "").strip().upper()
        if not last_step_type and stype:
            last_step_type = stype
        if stype == "USER_INPUT":
            try:
                last_user_step = int(obj.get("step_index"))
            except (TypeError, ValueError):
                last_user_step = None
            break
    return last_user_step, last_step_type


def _is_council_running(personas_dir: Path) -> bool:
    state = _read_json(personas_dir.parent / "data" / "council_state.json")
    return bool(state and state.get("active"))


def _load_persona_display(personas_dir: Path, pid: str) -> Tuple[str, str]:
    meta = _read_json(personas_dir / pid / "meta.json") or {}
    name = str(meta.get("display_name") or pid).strip() or pid
    summary = str(meta.get("l0_summary") or meta.get("description") or "").strip()
    return name, summary


def _parse_iso_timestamp(raw: Any) -> Optional[float]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except Exception:
        return None


def _estimate_session_start_ts(transcript_path: str) -> Optional[float]:
    if not transcript_path:
        return None
    path = Path(transcript_path)
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for _ in range(5):
                line = fh.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        ts = _parse_iso_timestamp(obj.get("created_at") or obj.get("createdAt"))
                        if ts is not None:
                            return ts
                except Exception:
                    continue
    except OSError:
        pass
    try:
        st = path.stat()
        return float(st.st_ctime)
    except OSError:
        return None


def _resolve_state_file(
    artifact_dir: str,
    personas_dir: Path,
    fallback_state_path: Optional[Path] = None,
) -> Tuple[Path, bool]:
    """Returns `(state_path, is_per_conversation_file)`."""
    clean_art = str(artifact_dir or "").strip()
    if clean_art:
        return Path(clean_art) / "scratch" / STATE_FILENAME, True
    if fallback_state_path is not None:
        return Path(fallback_state_path), False
    return personas_dir.parent / "data" / STATE_FILENAME, False


def _is_slash_command_input(text: str) -> bool:
    stripped = str(text or "").strip()
    if not stripped.startswith("/"):
        return False
    cmd = stripped.split(None, 1)[0].lower()
    return cmd != "/persona-council"


def _read_conv_state(state_path: Path, per_conv: bool, conv_id: str) -> Dict[str, Any]:
    data = _read_json(state_path)
    if not data:
        return {}
    if per_conv:
        if conv_id and data.get("conversation_id") not in (None, "", conv_id):
            return {}
        return data
    convs = data.get("conversations")
    if not isinstance(convs, dict):
        return {}
    entry = convs.get(conv_id)
    return entry if isinstance(entry, dict) else {}


def _read_last_persona(state_path: Path, per_conv: bool, conv_id: str) -> str:
    return str(_read_conv_state(state_path, per_conv, conv_id).get("persona") or "").strip()


def _write_conv_state(
    state_path: Path,
    per_conv: bool,
    conv_id: str,
    persona_id: str,
    *,
    switched_from: str = "",
    council_meta: Optional[Dict[str, Any]] = None,
) -> None:
    now = round(time.time(), 3)
    prev_entry = _read_conv_state(state_path, per_conv, conv_id)
    merged: Dict[str, Any] = {
        "persona": persona_id,
        "updated_at": now,
    }
    if switched_from:
        merged["switched_from"] = switched_from
    elif prev_entry.get("switched_from"):
        merged["switched_from"] = prev_entry["switched_from"]
    if council_meta is not None:
        merged["council_last"] = council_meta
    elif isinstance(prev_entry.get("council_last"), dict):
        merged["council_last"] = prev_entry["council_last"]

    if per_conv:
        payload: Dict[str, Any] = {
            "version": 1,
            "conversation_id": conv_id,
            **merged,
        }
        _atomic_write_json(state_path, payload)
        return

    data = _read_json(state_path) or {"version": 1, "conversations": {}}
    convs = data.get("conversations")
    if not isinstance(convs, dict):
        convs = {}
    convs[conv_id] = merged
    if len(convs) > MAX_FALLBACK_CONVERSATIONS:
        ordered = sorted(
            convs.items(),
            key=lambda kv: float((kv[1] or {}).get("updated_at") or 0.0) if isinstance(kv[1], dict) else 0.0,
            reverse=True,
        )[:MAX_FALLBACK_CONVERSATIONS]
        convs = dict(ordered)
    data["version"] = 1
    data["conversations"] = convs
    _atomic_write_json(state_path, data)


def _write_last_persona(
    state_path: Path,
    per_conv: bool,
    conv_id: str,
    persona_id: str,
    *,
    switched_from: str = "",
) -> None:
    _write_conv_state(state_path, per_conv, conv_id, persona_id, switched_from=switched_from)


def _build_switch_message(
    personas_dir: Path,
    *,
    prev_pid: str,
    curr_pid: str,
) -> str:
    prev_name, _ = _load_persona_display(personas_dir, prev_pid)
    curr_name, curr_summary = _load_persona_display(personas_dir, curr_pid)

    lines = [
        f"[LOCI_PERSONA_SWITCH: {prev_name}({prev_pid}) -> {curr_name}({curr_pid})]",
        f"활성 페르소나가 '{curr_name}'(id={curr_pid})로 실시간 전환되었습니다.",
        (
            f"이전 대화 턴의 '{prev_name}' 말투, 어미, 1인칭, 호칭 관성을 즉시 완전히 버리고, "
            f"현재 rules/AGENTS.md에 로드된 '{curr_name}'의 정체성과 말투 규칙으로 응답하십시오."
        ),
    ]
    if curr_summary:
        lines.append(f"- 현재 페르소나 요약: {curr_summary}")
    lines.append(
        f'- 기억 궁전 및 표정 도구(loci_wakeup, loci_recall, loci_remember, loci_mood) 호출 시 persona="{curr_pid}"를 명시하십시오.'
    )
    lines.append(
        f"- 단, 현재 세션이 {OVERRIDE_MARKER} 위임 에이전트인 경우 지시된 위임 역할을 우선하십시오."
    )
    return "\n".join(lines)


def _build_council_mode_message(
    personas_dir: Path,
    *,
    council_cfg: Dict[str, Any],
) -> str:
    loci_root = personas_dir.resolve().parent
    workflow_path = loci_root / "workflows" / "persona_council.py"

    raw_mode = str(council_cfg.get("mode") or "council").strip().lower()
    mode = "casual" if raw_mode in ("casual", "teatime", "tea_time", "chitchat", "lounge") else "council"
    is_casual = mode == "casual"

    existing = _existing_persona_ids(personas_dir)
    raw_members = council_cfg.get("personas")
    selected_ids: list[str] = []
    if isinstance(raw_members, list):
        seen: set[str] = set()
        for item in raw_members:
            pid = str(item or "").strip()
            if pid and pid not in seen and (not existing or pid in existing):
                seen.add(pid)
                selected_ids.append(pid)
                if len(selected_ids) >= 4:
                    break

    default_rounds = 1 if is_casual else 3
    try:
        rounds = int(council_cfg.get("rounds", default_rounds))
    except (TypeError, ValueError):
        rounds = default_rounds
    rounds = max(1, min(3, rounds))

    if selected_ids:
        roster_labels = []
        for pid in selected_ids:
            disp, _ = _load_persona_display(personas_dir, pid)
            roster_labels.append(f"{disp}({pid})")
        roster_desc = ", ".join(roster_labels)
    else:
        roster_desc = "등록된 전체 페르소나"

    args_obj: Dict[str, Any] = {
        "topic": "<이번 사용자 요청의 핵심 대화 내용>" if is_casual else "<이번 사용자 요청의 핵심 안건>",
        "loci_root": str(loci_root),
        "mode": mode,
        "rounds": rounds,
    }
    if selected_ids:
        args_obj["personas"] = selected_ids

    if is_casual:
        lines = [
            "[LOCI_COUNCIL_MODE: ON | mode=casual]",
            "Persona Stage 티타임 · 일상 수다 리모컨이 활성화되어 있습니다.",
            f"- 설정된 참여 페르소나: {roster_desc}",
            f"- 설정된 모드: 티타임 · 일상 수다 (mode=casual · {rounds}R)",
            (
                "사용자가 이번 턴에서 명시적으로 모드 중단이나 단독 답변을 지시한 경우가 아니라면, "
                "먼저 `run_workflow`로 티타임 · 일상 수다 워크플로를 실행한 뒤 보고서·합의안 형식 없이 "
                "각 페르소나의 짧은 대사(1~3문장)와 표정 반응(말없이 표정만 반응한 멤버 포함)이 살아 있는 자연스러운 대화 흐름으로 전달하십시오."
            ),
            f"- ScriptPath: {workflow_path}",
            f"- Args 기본값: {json.dumps(args_obj, ensure_ascii=False)}",
            "- 원탁 전환 제안(`escalate`)이 감지되었거나 사용자가 무거운 설계·디버깅을 요청하면 원탁 회의 전환을 가볍게 안내하십시오.",
            "- 개별 말풍선은 기억 궁전에 도배하지 말고, 세션 마무리나 지속 가치가 있는 에피소드만 1건 증류 저장하십시오.",
            "- 대기 전 300초 원샷 watchdog(`schedule`)은 워크플로가 백그라운드로 전환될 때만 가볍게 적용하고, 완료되면 즉시 결과를 전달하십시오.",
        ]
        return "\n".join(lines)

    lines = [
        "[LOCI_COUNCIL_MODE: ON]",
        "Persona Stage 원탁 회의 리모컨이 활성화되어 있습니다.",
        f"- 설정된 참여 페르소나: {roster_desc}",
        f"- 설정된 라운드 수: {rounds}R",
        (
            "사용자가 이번 턴에서 명시적으로 원탁 회의 중단이나 단독 답변을 지시한 경우가 아니라면, "
            "직접 단독 결론을 내리지 말고 먼저 `run_workflow`로 Persona Council을 실행한 뒤 "
            "각 참여 페르소나의 고유 말투가 살아 있는 토론 결과와 최종 합의안을 전달하십시오."
        ),
        f"- ScriptPath: {workflow_path}",
        f"- Args 기본값: {json.dumps(args_obj, ensure_ascii=False)}",
        "- 대기 전 300초 원샷 watchdog(`schedule`)은 원탁 실행이 백그라운드로 전환될 때만 가볍게 적용하고, 완료되면 즉시 결과를 정리하십시오.",
    ]
    return "\n".join(lines)


def _wrap_system_messages(messages: list[str]) -> Dict[str, Any]:
    cleaned = [m.strip() for m in messages if m and m.strip()]
    if not cleaned:
        return {}
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n\n".join(cleaned),
                }
            }
        ],
        "terminationBehavior": "",
    }


def _build_switch_injection(
    personas_dir: Path,
    *,
    prev_pid: str,
    curr_pid: str,
) -> Dict[str, Any]:
    return _wrap_system_messages([_build_switch_message(personas_dir, prev_pid=prev_pid, curr_pid=curr_pid)])


def handle_hook_event(
    payload: Dict[str, Any],
    *,
    personas_dir: Path,
    fallback_state_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Processes a single SessionStart or PreInvocation hook event payload."""
    if not isinstance(payload, dict):
        return {}

    event_name = str(payload.get("hookEventName") or "").strip()
    conv_id = str(payload.get("conversationId") or "").strip()
    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()

    curr_pid, _curr_meta, last_switch, council_cfg = _load_active_persona_info(personas_dir)
    if not curr_pid:
        return {}

    state_path, per_conv = _resolve_state_file(artifact_dir, personas_dir, fallback_state_path)
    state_key = conv_id or "default"

    if event_name == "SessionStart":
        _write_last_persona(state_path, per_conv, state_key, curr_pid)
        return {}

    if event_name and event_name != "PreInvocation":
        return {}

    # Debounce: only evaluate at the start of a user turn (invocationNum == 0)
    try:
        invocation_num = int(payload.get("invocationNum") or 0)
    except (TypeError, ValueError):
        invocation_num = 0
    if invocation_num != 0:
        return {}

    # Never interfere with Persona Council / delegated multi-persona sub-sessions
    last_input = str(payload.get("lastUserInput") or "")
    if OVERRIDE_MARKER in last_input:
        return {}

    messages: list[str] = []
    prev_pid = _read_last_persona(state_path, per_conv, state_key)

    if not prev_pid:
        _write_last_persona(state_path, per_conv, state_key, curr_pid)
        # Catch first switch in a pre-existing long conversation created before hook state existed
        try:
            initial_steps = int(payload.get("initialNumSteps") or 0)
        except (TypeError, ValueError):
            initial_steps = 0
        if initial_steps > 2 and isinstance(last_switch, dict):
            sw_from = str(last_switch.get("from") or "").strip()
            sw_to = str(last_switch.get("to") or "").strip()
            try:
                sw_at = float(last_switch.get("at") or 0.0)
            except (TypeError, ValueError):
                sw_at = 0.0
            if sw_from and sw_to == curr_pid and sw_from != curr_pid and sw_at > 0.0:
                start_ts = _estimate_session_start_ts(str(payload.get("transcriptPath") or ""))
                if start_ts is not None and start_ts < sw_at:
                    _write_last_persona(state_path, per_conv, state_key, curr_pid, switched_from=sw_from)
                    messages.append(_build_switch_message(personas_dir, prev_pid=sw_from, curr_pid=curr_pid))
    elif prev_pid != curr_pid:
        _write_last_persona(state_path, per_conv, state_key, curr_pid, switched_from=prev_pid)
        messages.append(_build_switch_message(personas_dir, prev_pid=prev_pid, curr_pid=curr_pid))

    # Stage Council Remote Control: auto-trigger Persona Council on fresh user turns only
    # (never re-trigger on background task wakeup/notification turns or while a council is already active)
    if bool(council_cfg.get("enabled")) and last_input.strip() and not _is_slash_command_input(last_input):
        if not _is_council_running(personas_dir):
            conv_state = _read_conv_state(state_path, per_conv, state_key)
            prev_council = conv_state.get("council_last") if isinstance(conv_state.get("council_last"), dict) else {}
            try:
                cur_steps = int(payload.get("initialNumSteps") or 0)
            except (TypeError, ValueError):
                cur_steps = 0

            transcript_path = str(payload.get("transcriptPath") or "")
            user_step, tail_type = _inspect_transcript_tail(transcript_path)

            already_fired_turn = False
            if transcript_path and tail_type:
                # Background wakeup / notification turns append SYSTEM_MESSAGE or end on PLANNER_RESPONSE, not USER_INPUT
                if tail_type != "USER_INPUT":
                    already_fired_turn = True
                elif user_step is not None and prev_council.get("user_step") == user_step:
                    already_fired_turn = True
            else:
                # Fallback when transcriptPath is absent: ignore identical input on resumed/advanced step
                prev_input = str(prev_council.get("input") or "")
                try:
                    prev_steps = int(prev_council.get("initial_steps") or 0)
                except (TypeError, ValueError):
                    prev_steps = 0
                if prev_input and prev_input == last_input.strip() and cur_steps >= prev_steps and cur_steps > 0:
                    already_fired_turn = True

            if not already_fired_turn:
                messages.append(_build_council_mode_message(personas_dir, council_cfg=council_cfg))
                _write_conv_state(
                    state_path,
                    per_conv,
                    state_key,
                    curr_pid,
                    council_meta={
                        "user_step": user_step,
                        "initial_steps": cur_steps,
                        "input": last_input.strip()[:240],
                        "at": round(time.time(), 3),
                    },
                )

    return _wrap_system_messages(messages)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Method of Loci Antigravity persona switch hook")
    parser.add_argument("--personas-dir", required=True, help="Path to Method of Loci personas/ SSOT directory")
    parser.add_argument("--hook", action="store_true", help="Flag suffix to keep Windows cmd /c quoting intact")
    args = parser.parse_args(argv)

    result: Dict[str, Any] = {}
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            result = handle_hook_event(payload, personas_dir=Path(args.personas_dir))
    except Exception:
        result = {}

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
