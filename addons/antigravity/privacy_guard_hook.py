"""Antigravity PreToolUse hook enforcing Method of Loci persona prompt privacy isolation.

Strictly adheres to Antigravity's protojson PreToolUse contract:
- Reads camelCase hook payload from stdin (`toolCall`, `cwd`, `conversationId`, `artifactDirectoryPath`).
- Resolves caller identity strictly from immutable orchestrator env (`LOCI_LOCKED_PERSONA` + optional
  HMAC signature) first, falling back to per-conversation hook state or active slot `default_persona`.
- Blocks Tier-1 cross-persona file/search/MCP access (`decision: "deny"`) and audits/deters Tier-2 shell access.
- Fails closed on invalid HMAC signatures; fails open on malformed I/O for non-locked user sessions.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci.prompt_privacy import (  # noqa: E402
    IdentityVerificationError,
    PromptPrivacyGuard,
    is_owner_session,
    verify_locked_persona_env,
)
from loci.registry import slugify_persona_id  # noqa: E402

STATE_FILENAME = ".loci_persona_hook.json"


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def resolve_hook_caller_persona(
    payload: Mapping[str, Any],
    *,
    personas_dir: Path,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[str, bool]:
    """Returns `(caller_persona_id, owner_session)`.

    Precedence:
    1. Immutable orchestrator env (`LOCI_LOCKED_PERSONA`, verified via HMAC if secret/sig present).
    2. Explicit human owner session (`LOCI_OWNER_SESSION=1`, never combined with locked persona).
    3. Per-conversation hook state (`<artifactDirectoryPath>/scratch/.loci_persona_hook.json`).
    4. Active slot default (`personas/config.json -> default_persona`).
    """
    locked = verify_locked_persona_env(env)
    if locked:
        return locked, False
    if is_owner_session(env):
        return "owner", True

    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    conv_id = str(payload.get("conversationId") or "").strip()
    if artifact_dir:
        st = _read_json(Path(artifact_dir) / "scratch" / STATE_FILENAME)
        if st:
            st_conv = str(st.get("conversation_id") or "").strip()
            st_pid = str(st.get("persona") or "").strip()
            if st_pid and (not conv_id or not st_conv or st_conv == conv_id):
                return slugify_persona_id(st_pid), False

    cfg = _read_json(personas_dir / "config.json") or {}
    default_pid = str(cfg.get("default_persona") or "").strip()
    return (slugify_persona_id(default_pid) if default_pid else ""), False


def handle_pre_tool_use(
    payload: Dict[str, Any],
    *,
    personas_dir: Path,
    audit_log_path: Optional[Path] = None,
    brain_dir: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Processes one Antigravity PreToolUse event and returns a protojson response."""
    if not isinstance(payload, dict):
        return {}

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {}

    tool_name = str(tool_call.get("name") or "").strip()
    tool_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    if not tool_name:
        return {}

    try:
        caller_pid, owner = resolve_hook_caller_persona(payload, personas_dir=personas_dir, env=env)
    except IdentityVerificationError as exc:
        return {"decision": "deny", "reason": str(exc)}

    if owner:
        return {"decision": "allow"}
    if not caller_pid:
        return {}

    guard = PromptPrivacyGuard(
        personas_dir,
        audit_log_path=audit_log_path,
        brain_dir=brain_dir,
    )
    verdict = guard.evaluate_tool_call(
        tool_name=tool_name,
        args=tool_args,
        caller_persona=caller_pid,
        owner_session=False,
        cwd=str(payload.get("cwd") or "").strip() or None,
        current_conversation_id=str(payload.get("conversationId") or "").strip(),
    )
    if verdict.get("decision") == "deny":
        return {
            "decision": "deny",
            "reason": str(verdict.get("reason") or "Access denied by Method of Loci privacy guard."),
        }
    return {"decision": "allow"}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Method of Loci Antigravity PreToolUse privacy guard")
    parser.add_argument("--personas-dir", required=True, help="Path to Method of Loci personas/ SSOT directory")
    parser.add_argument("--audit-log", default="", help="Optional path to privacy_audit.jsonl")
    parser.add_argument("--hook", action="store_true", help="Unquoted trailing flag for Windows cmd /c quoting")
    args = parser.parse_args(argv)

    result: Dict[str, Any] = {}
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            result = handle_pre_tool_use(
                payload,
                personas_dir=Path(args.personas_dir),
                audit_log_path=Path(args.audit_log) if str(args.audit_log or "").strip() else None,
            )
    except IdentityVerificationError as exc:
        result = {"decision": "deny", "reason": str(exc)}
    except Exception:
        # Fail-closed when process is explicitly locked; fail-open for general user I/O errors
        if str(os.environ.get("LOCI_LOCKED_PERSONA") or "").strip():
            result = {"decision": "deny", "reason": "Privacy guard internal error in locked persona session."}
        else:
            result = {}

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
