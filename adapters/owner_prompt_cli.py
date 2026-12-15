"""Human-Owner-Only Persona Prompt Review, Version History, Rollback, and Encrypted Backup CLI.

Strict privacy boundary (`docs/PERSONA_PROMPT_SPEC.md` & #97):
- ZERO imports or references to `palace.db` / `MemoryPalace` / private memory drawers.
- Refuses to execute inside any locked persona worker (`LOCI_LOCKED_PERSONA` or `LOCI_ISOLATED_WORKER`).
- Records all owner edits/approvals/rollbacks with `author="master"`.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci.prompt_lint import lint_core_prompt  # noqa: E402
from loci.prompt_privacy import ENV_ISOLATED_WORKER, ENV_LOCKED_PERSONA  # noqa: E402
from loci.prompt_versions import (  # noqa: E402
    PromptVersionManager,
    backup_due_status,
    export_encrypted_backup,
    restore_encrypted_backup,
    verify_encrypted_backup,
)
from loci.registry import DEFAULT_PERSONAS_DIR, PersonaStore  # noqa: E402


def _assert_human_owner_environment() -> None:
    if str(os.environ.get(ENV_LOCKED_PERSONA) or "").strip() or os.environ.get(ENV_ISOLATED_WORKER) == "1":
        raise PermissionError(
            "owner_prompt_cli is restricted to human owner sessions and cannot run inside a locked persona worker."
        )


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _resolve_passphrase(raw: Optional[str], *, env_var: str = "LOCI_BACKUP_PASSPHRASE") -> str:
    if raw:
        return str(raw)
    from_env = os.environ.get(env_var, "")
    if from_env:
        return from_env
    return getpass.getpass("Encrypted backup passphrase: ")


def main(argv: Optional[List[str]] = None) -> int:
    _assert_human_owner_environment()

    parser = argparse.ArgumentParser(
        description="Method of Loci — Human-Owner-Only Prompt Versioning, Review & Encrypted Offsite Backup CLI (Zero Memory Palace Access)"
    )
    parser.add_argument("--personas-dir", default=str(DEFAULT_PERSONAS_DIR))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List immutable prompt versions for a persona")
    p_list.add_argument("persona")

    p_snap = sub.add_parser("snapshot", help="Create an immutable bundle snapshot")
    p_snap.add_argument("persona")
    p_snap.add_argument("--reason", required=True)
    p_snap.add_argument("--approved", action="store_true")
    p_snap.add_argument("--pinned", action="store_true")

    p_verify = sub.add_parser("verify", help="Verify LF-normalized SHA-256 integrity of a snapshot")
    p_verify.add_argument("persona")
    p_verify.add_argument("version_id")

    p_diff = sub.add_parser("diff", help="Show unified diff between two immutable snapshots")
    p_diff.add_argument("persona")
    p_diff.add_argument("version_a")
    p_diff.add_argument("version_b")
    p_diff.add_argument("--file", default="prompt.md")

    p_approve = sub.add_parser("approve", help="Approve/pin a version as master")
    p_approve.add_argument("persona")
    p_approve.add_argument("version_id")
    p_approve.add_argument("--pin", action="store_true")

    p_prune = sub.add_parser("prune", help="Prune expired unapproved draft snapshots")
    p_prune.add_argument("persona")
    p_prune.add_argument("--max-drafts", type=int, default=10)
    p_prune.add_argument("--max-days", type=int, default=30)

    p_rb = sub.add_parser("rollback", help="Rollback persona bundle (two-track gated or master emergency)")
    p_rb.add_argument("persona")
    p_rb.add_argument("version_id")
    p_rb.add_argument("--reason", default="")
    p_rb.add_argument("--emergency", action="store_true")
    p_rb.add_argument("--model-changed", action="store_true")

    p_lint = sub.add_parser("lint", help="Lint a persona's core prompt & addons against 1a spec")
    p_lint.add_argument("persona")
    p_lint.add_argument("--non-strict", action="store_true")

    p_bexp = sub.add_parser("backup-export", help="Export AES-256-GCM encrypted offsite backup of personas/")
    p_bexp.add_argument("--dest", required=True, help="Destination file or external sync directory")
    p_bexp.add_argument("--passphrase", default="")
    p_bexp.add_argument("--note", default="")

    p_bver = sub.add_parser("backup-verify", help="Verify an encrypted .locienc archive")
    p_bver.add_argument("--archive", required=True)
    p_bver.add_argument("--passphrase", default="")

    p_bres = sub.add_parser("backup-restore", help="Restore an encrypted .locienc archive")
    p_bres.add_argument("--archive", required=True)
    p_bres.add_argument("--dest", required=True)
    p_bres.add_argument("--passphrase", default="")
    p_bres.add_argument("--overwrite", action="store_true")

    p_bst = sub.add_parser("backup-status", help="Check weekly offsite backup due status")
    p_bst.add_argument("--interval-days", type=int, default=7)

    args = parser.parse_args(argv)
    pdir = Path(args.personas_dir)
    mgr = PromptVersionManager(pdir)

    if args.cmd == "list":
        _print_json(mgr.load_manifest(args.persona))
        return 0
    if args.cmd == "snapshot":
        res = mgr.create_snapshot(
            args.persona,
            reason=args.reason,
            author="master",
            approved=bool(args.approved),
            pinned=bool(args.pinned),
        )
        _print_json(res)
        return 0
    if args.cmd == "verify":
        res = mgr.verify_snapshot(args.persona, args.version_id)
        _print_json(res)
        return 0 if res["ok"] else 1
    if args.cmd == "diff":
        print(mgr.diff_versions(args.persona, args.version_a, args.version_b, rel_path=args.file))
        return 0
    if args.cmd == "approve":
        res = mgr.set_flags(args.persona, args.version_id, approved=True, pinned=True if args.pin else None, author="master")
        _print_json(res)
        return 0
    if args.cmd == "prune":
        res = mgr.prune_versions(args.persona, max_drafts=args.max_drafts, max_draft_days=args.max_days)
        _print_json(res)
        return 0
    if args.cmd == "rollback":
        res = mgr.rollback(
            args.persona,
            args.version_id,
            author="master",
            reason=args.reason,
            emergency=bool(args.emergency),
            approved_by_master=True,
            model_changed=bool(args.model_changed),
        )
        _print_json(res)
        return 0
    if args.cmd == "lint":
        store = PersonaStore(pdir)
        rec = store.get_persona(args.persona)
        if not rec:
            raise ValueError(f"Persona '{args.persona}' not found.")
        puppet_path = store.persona_dir(rec["id"]) / "puppet" / "puppet.json"
        res = lint_core_prompt(
            rec["prompt"],
            addon_texts=rec.get("addons"),
            puppet_json_path=puppet_path if puppet_path.is_file() else None,
            strict_template=not bool(args.non_strict),
        )
        _print_json(res)
        return 0 if res["ok"] else 1
    if args.cmd == "backup-export":
        pw = _resolve_passphrase(args.passphrase)
        res = export_encrypted_backup(pdir, args.dest, passphrase=pw, note=args.note)
        _print_json(res)
        return 0
    if args.cmd == "backup-verify":
        pw = _resolve_passphrase(args.passphrase)
        res = verify_encrypted_backup(args.archive, passphrase=pw)
        _print_json(res)
        return 0 if res["ok"] else 1
    if args.cmd == "backup-restore":
        pw = _resolve_passphrase(args.passphrase)
        res = restore_encrypted_backup(args.archive, args.dest, passphrase=pw, overwrite=bool(args.overwrite))
        _print_json(res)
        return 0
    if args.cmd == "backup-status":
        _print_json(backup_due_status(pdir, interval_days=args.interval_days))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
