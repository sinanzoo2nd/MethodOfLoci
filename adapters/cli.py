"""Token-efficient CLI adapter for Method of Loci memory & persona hub."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import (
    CASUAL_DEFAULT_MAX_SPEAKERS,
    CASUAL_MODE,
    CasualSessionStore,
    CouncilStateStore,
    DEFAULT_ADDONS_DIR,
    DEFAULT_BACKUP_KEEP,
    DEFAULT_CASUAL_TIMEOUT_SEC,
    DEFAULT_DB_PATH,
    DEFAULT_PERSONAS_DIR,
    DEFAULT_WAKEUP_MAX_CHARS,
    DEFAULT_WAKEUP_PIN_LINE_MAX_CHARS,
    MemoryPalace,
    PersonaMoodStore,
    PersonaStore,
    PersonaSyncEngine,
    PersonaVisualStore,
    RemoteGatewayStore,
    apply_casual_efforts,
    backup_sqlite_db,
    discover_available_models,
    load_cached_model_catalog,
    normalize_council_mode,
    resolve_chair_id,
    resolve_council_participants,
    restore_sqlite_db,
    run_casual_async,
    run_council_async,
)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def _print_result(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if isinstance(data, str):
        print(data)
        return
    print(json.dumps(data, ensure_ascii=False))


def _format_drawers_compact(rows: List[dict]) -> str:
    if not rows:
        return "(no matching memories)"
    lines = []
    for r in rows:
        sc = "S" if r["scope"] == "shared" else "P"
        pin = "*" if r.get("pinned") else ""
        header = f"#{r['id']}[{sc}{pin}|{r['wing']}/{r['room']}|{r['hall']}|imp={r['importance']}|by={r['author']}] {r['title']}"
        if r.get("tags"):
            header += f" ({r['tags']})"
        lines.append(header)
        if r.get("body"):
            lines.append(f"  {r['body']}")
        ex = r.get("explain")
        if isinstance(ex, dict):
            toks = ",".join(ex.get("matched_tokens") or []) or "-"
            prot = f" protected={ex['protection_reason']}" if ex.get("protected") else ""
            lines.append(
                f"  [why] src={ex.get('match_source')} tokens=[{toks}] "
                f"text={ex.get('text_score')} imp={ex.get('importance_bonus')} "
                f"vit={ex.get('vitality_bonus')} (age={ex.get('age_days')}d, hits={ex.get('access_count')}) "
                f"pin={ex.get('pin_bonus')} total={ex.get('total_score')}{prot}"
            )
    return "\n".join(lines)


def _format_doctor_target(target: dict) -> str:
    halls = ",".join(str(h) for h in (target.get("halls") or [])) or "-"
    cnt = int(target.get("count") or 0)
    if target.get("scope_class") == "shared":
        return f"공용 {target.get('wing', '')}/{target.get('room', '')} ({halls}) · {cnt}건"
    pid = str(target.get("persona_id") or "")
    return f"사적 persona:{pid} ({halls}) · {cnt}건 [방 경로·제목 비노출]"


def _format_doctor_report(rep: dict) -> str:
    c = rep["counts"]
    a = rep["l1_anchors"]
    w = rep["wakeup_budget"]
    r = rep["rooms"]
    s = rep["search_hygiene"]
    st = rep["storage"]
    dup_total = int(s.get("duplicate_group_count", len(s["duplicate_title_groups"])))

    if a.get("pin_limit_mode") == "legacy_total":
        pin_desc = f"pinned={a['pinned_count']}/{a['max_pinned']}"
    else:
        pin_desc = (
            f"pinned=S:{a.get('shared_pinned_count', 0)}/{a.get('max_shared_pinned', 3)} "
            f"P:{a.get('private_pinned_count', 0)}/{a.get('max_private_pinned', 3)} "
            f"(total {a['pinned_count']}/{a['max_pinned']})"
        )

    static_desc = (
        f"static=S:{a.get('shared_static_count', 0)}/{a.get('max_shared_static', 6)} "
        f"P:{a.get('private_static_count', 0)}/{a.get('max_private_static', 4)}"
    )
    dyn_desc = (
        f"dynamic={a.get('dynamic_total_count', 0)} "
        f"(vis={a.get('dynamic_visible_count', 0)}, L2={a.get('dynamic_graduated_count', 0)})"
    )
    core_c = w.get("core_chars", w["raw_chars"])
    packed_c = w.get("packed_chars", core_c)
    map_info = f"map={w.get('map_chars', 0)}c"
    if w.get("map_folded_count", 0):
        map_info += f"(+{w['map_folded_count']} folded)"
    unt_30d = f"{s.get('untagged_recent_30d_count', 0)}/{s.get('recent_30d_knowledge_count', 0)}"

    lines = [
        f"[LOCI DOCTOR | {rep['grade']} | persona={rep['persona']}]",
        f"  SQLite integrity : {rep['sqlite_integrity']} · FTS5: {rep.get('fts_integrity', 'ok')}",
        f"  Drawers          : active={c['active_scoped']} (global active={c['active_global']}, superseded={c['superseded_global']}, archived={c['archived_global']})",
        f"  L1 anchors       : {pin_desc} · {static_desc} (overflow={a['overflow_count']}) · {dyn_desc}",
        f"  Wakeup budget    : core={core_c}/{w['max_chars']} ({w['usage_pct']}%) · packed={packed_c} (~{w['est_tokens']} tok, truncated={w['truncated']}, {map_info})",
        f"  Room map         : {r['count']}/{r['max_rooms']} rooms (singleton={r['singleton_count']})",
        f"  Search hygiene   : untagged={s['untagged_active_count']} (30d {unt_30d}) · dup_groups={dup_total} · body_scan_overflow={s['body_scan_overflow']}",
        f"  Storage          : {st['db_file_bytes'] / 1024:.1f} KB (compression={st['compression_ratio']}, reclaimable={st['reclaimable_bytes'] / 1024:.1f} KB)",
    ]
    findings = rep.get("findings") or []
    advisories = rep.get("advisories") or []
    if not findings:
        lines.append("  Findings         : (none — all checks passed)")
    else:
        lines.append("  Findings:")
        for f in findings:
            lvl = str(f.get("level", "info")).upper()
            lines.append(f"    - [{lvl}] {f.get('code')}: {f.get('message')}")
            targets = f.get("targets") or []
            for t in targets[:5]:
                lines.append(f"      target: {_format_doctor_target(t)}")
            if len(targets) > 5:
                lines.append(f"      target: ... 외 {len(targets) - 5}건")
            if f.get("hint"):
                lines.append(f"      hint: {f['hint']}")
    if advisories:
        lines.append("  Advisories:")
        for adv in advisories:
            lines.append(f"    - [INFO] {adv.get('code')}: {adv.get('message')}")
            if adv.get("hint"):
                lines.append(f"      hint: {adv['hint']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="loci", description="Method of Loci memory & persona CLI")
    p.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to palace.db")
    p.add_argument("--personas-dir", default=str(DEFAULT_PERSONAS_DIR), help="Path to personas SSOT dir")
    p.add_argument("--addons-dir", default=str(DEFAULT_ADDONS_DIR), help="Path to addons plugin dir")
    p.add_argument("--persona", "-p", default=None, help="Active persona id or alias (default: registry default)")
    p.add_argument("--json", action="store_true", help="Output raw JSON")

    sub = p.add_subparsers(dest="cmd", required=True)

    s_wake = sub.add_parser("wakeup", help="Load compact L0+L1 memory bundle")
    s_wake.add_argument("--max-chars", type=int, default=DEFAULT_WAKEUP_MAX_CHARS)
    s_wake.add_argument("--max-highlights", type=int, default=12)
    s_wake.add_argument("--max-shared-pinned", type=int, default=None)
    s_wake.add_argument("--max-private-pinned", type=int, default=None)
    s_wake.add_argument("--max-pinned", type=int, default=None)
    s_wake.add_argument("--pin-line-max-chars", type=int, default=DEFAULT_WAKEUP_PIN_LINE_MAX_CHARS)
    s_wake.add_argument("--lounge-limit", type=int, default=3)
    s_wake.add_argument("--no-map", action="store_true")
    s_wake.add_argument("--no-health-signal", action="store_true")

    s_map = sub.add_parser("map", help="Show wing/room structure counts")
    s_map.add_argument("--scope-mode", choices=["default", "private", "shared"], default="default")

    s_room = sub.add_parser("room", help="List drawers inside a wing/room (L2)")
    s_room.add_argument("--wing", default=None)
    s_room.add_argument("--room", default=None)
    s_room.add_argument("--scope-mode", choices=["default", "private", "shared"], default="default")
    s_room.add_argument("--limit", type=int, default=15)
    s_room.add_argument("--with-body", action="store_true")

    s_recall = sub.add_parser("recall", help="Hybrid FTS5+LIKE search (L3)")
    s_recall.add_argument("query", nargs="?", default="")
    s_recall.add_argument("--wing", default=None)
    s_recall.add_argument("--room", default=None)
    s_recall.add_argument("--hall", default=None)
    s_recall.add_argument("--scope-mode", choices=["default", "private", "shared"], default="default")
    s_recall.add_argument("--limit", type=int, default=5)
    s_recall.add_argument("--max-body-chars", type=int, default=280)
    s_recall.add_argument("--explain", action="store_true", help="Include score breakdown and activation reasons")

    s_get = sub.add_parser("get", help="Read full drawer body by ID")
    s_get.add_argument("id", type=int)

    s_rem = sub.add_parser("remember", help="Store a memory drawer")
    s_rem.add_argument("--title", "-t", required=True)
    s_rem.add_argument("--body", "-b", default="")
    s_rem.add_argument("--scope", default=None, help="Explicit scope: shared or persona:<id>")
    s_rem.add_argument("--wing", default="general")
    s_rem.add_argument("--room", default="notes")
    s_rem.add_argument("--hall", default="fact")
    s_rem.add_argument("--author", default=None)
    s_rem.add_argument("--source-app", default="cli")
    s_rem.add_argument("--tags", default="")
    s_rem.add_argument("--importance", "-i", type=int, default=3)
    s_rem.add_argument("--pinned", action="store_true")
    s_rem.add_argument("--no-dedupe", action="store_true")

    s_lounge = sub.add_parser("lounge", help="Post to shared multi-persona lounge")
    s_lounge.add_argument("body")
    s_lounge.add_argument("--channel", default="main")
    s_lounge.add_argument("--author", default=None)
    s_lounge.add_argument("--title", default=None)
    s_lounge.add_argument("--tags", default="")
    s_lounge.add_argument("--source-app", default="cli")
    s_lounge.add_argument("--importance", type=int, default=2)

    s_sup = sub.add_parser("supersede", help="Supersede an outdated drawer with a new fact")
    s_sup.add_argument("old_id", type=int)
    s_sup.add_argument("--title", default=None)
    s_sup.add_argument("--body", required=True)
    s_sup.add_argument("--tags", default=None)
    s_sup.add_argument("--importance", type=int, default=None)
    s_sup.add_argument("--pinned", action="store_true", default=None)

    s_rep = sub.add_parser(
        "reprioritize",
        help="Non-destructively adjust L1 wakeup priority (importance/pinned) of an active drawer",
    )
    s_rep.add_argument("id", type=int)
    s_rep.add_argument("--importance", "-i", type=int, default=None)
    rep_pin_group = s_rep.add_mutually_exclusive_group()
    rep_pin_group.add_argument("--pinned", dest="pinned", action="store_true", default=None)
    rep_pin_group.add_argument("--unpin", dest="pinned", action="store_false")
    s_rep.add_argument("--reason", "-r", default="", help="Brief reason (required for shared drawers)")
    s_rep.add_argument(
        "--confirm-shared",
        action="store_true",
        help="Confirm high-impact shared change (pinned or importance=5) after consensus or owner approval",
    )

    s_arch = sub.add_parser("archive", help="Archive or delete a drawer")
    s_arch.add_argument("id", type=int)
    s_arch.add_argument("--delete", action="store_true")

    s_id = sub.add_parser("identity", help="Set or view L0 identity summary")
    s_id.add_argument("--scope", default=None)
    s_id.add_argument("--display-name", default=None)
    s_id.add_argument("--set", dest="summary", default=None)

    s_mood = sub.add_parser("mood", help="Get or set live Persona Stage mood/pose signal")
    s_mood.add_argument("mood", nargs="?", default=None, help="Expression id (e.g. smug, scorn, teasing, gentle)")
    s_mood.add_argument("--pose", default=None, help="Optional pose override (auto, default, arms_crossed, hands_on_hips, thinking)")
    s_mood.add_argument("--fx", default=None, help="Optional comma-separated FX override (gloom,sweat,anger,sparkle)")
    s_mood.add_argument("--ttl", type=float, default=None, help="Seconds before returning to neutral (default: 120, 0=hold)")
    s_mood.add_argument("--clear", action="store_true", help="Reset live mood to neutral")

    s_rem_gw = sub.add_parser("remote", help="Configure fixed-port remote gateway (LAN/VPN or Cloudflare Tunnel)")
    s_rem_gw.add_argument("--enable", action="store_true", help="Enable fixed-port remote gateway")
    s_rem_gw.add_argument("--disable", action="store_true", help="Disable remote gateway")
    s_rem_gw.add_argument("--host", default=None, help="Bind IP address (default: 127.0.0.1; e.g. 192.168.1.34 or 0.0.0.0)")
    s_rem_gw.add_argument("--port", type=int, default=None, help="Fixed listen port (default: 8766)")
    s_rem_gw.add_argument("--allow-new-chat", action="store_true", help="Allow remote host conversation creation")
    s_rem_gw.add_argument("--no-new-chat", action="store_true", help="Disallow remote CreateConversation")
    s_rem_gw.add_argument("--default-model", default=None, help="Default model ID/tier for new chats (e.g. gemini-4-neon-high)")
    s_rem_gw.add_argument("--default-project", default=None, help="Default host projectId for new chats")
    s_rem_gw.add_argument("--project-alias", action="append", default=None, help="Map project UUID to readable name (ID=Name)")
    s_rem_gw.add_argument("--rotate-token", action="store_true", help="Generate a new 256-bit secret token (invalidates sessions)")
    s_rem_gw.add_argument("--show-token", action="store_true", help="Print the full unmasked remote secret token")

    sub.add_parser("stats", help="Show DB size and compression stats")
    sub.add_parser("compact", help="Checkpoint WAL and VACUUM database")

    s_bak = sub.add_parser("backup", help="Create a verified WAL-safe chunked SQLite snapshot")
    s_bak.add_argument("--backup-dir", default=None, help="Directory for snapshots (default: <db_dir>/backups)")
    s_bak.add_argument("--label", default="manual", help="Snapshot label suffix")
    s_bak.add_argument("--keep", type=int, default=DEFAULT_BACKUP_KEEP, help="Max retained snapshots (0=unlimited)")
    s_bak.add_argument("--no-verify", action="store_true", help="Skip post-backup integrity verification")

    s_rst = sub.add_parser("restore", help="Restore a verified snapshot after cleaning stale WAL sidecars")
    s_rst.add_argument("backup_path", help="Path to snapshot .db file to restore")
    s_rst.add_argument("--no-verify", action="store_true", help="Skip SHA-256 and integrity verification")

    s_doc = sub.add_parser("doctor", help="Run read-only memory health & scaling diagnostics")
    s_doc.add_argument("--max-chars", type=int, default=DEFAULT_WAKEUP_MAX_CHARS)
    s_doc.add_argument("--max-highlights", type=int, default=12)
    s_doc.add_argument("--max-shared-pinned", type=int, default=None)
    s_doc.add_argument("--max-private-pinned", type=int, default=None)
    s_doc.add_argument("--max-pinned", type=int, default=None)
    s_doc.add_argument("--max-rooms", type=int, default=20)
    s_doc.add_argument("--strict", action="store_true", help="Exit non-zero on WARN findings as well as CRITICAL")

    s_decay = sub.add_parser("decay-preview", help="Read-only preview of low-vitality archiving candidates")
    s_decay.add_argument("--scope-mode", choices=["default", "private", "shared"], default="default")
    s_decay.add_argument("--stale-days", type=float, default=90.0)
    s_decay.add_argument("--max-vitality", type=float, default=0.35)
    s_decay.add_argument("--max-importance", type=int, default=3)
    s_decay.add_argument("--limit", type=int, default=50)

    # Persona SSOT & Dynamic Addon Sync management commands
    s_per = sub.add_parser("persona", help="Manage unified SSOT personas & installed addons")
    psub = s_per.add_subparsers(dest="pcmd", required=True)

    psub.add_parser("addons", help="List installed external app addons discovered under addons/")
    p_aon = psub.add_parser("addon-enable", help="Enable an installed addon globally in personas/config.json")
    p_aon.add_argument("addon_id", help="Installed addon id")
    p_aoff = psub.add_parser("addon-disable", help="Disable an installed addon globally without deleting files")
    p_aoff.add_argument("addon_id", help="Installed addon id")
    psub.add_parser("list", help="List all SSOT personas")

    p_show = psub.add_parser("show", help="Show details of a persona")
    p_show.add_argument("id")
    p_show.add_argument("--target", default=None, help="Compose prompt for an installed addon id")

    p_save = psub.add_parser("save", help="Create or update a persona")
    p_save.add_argument("id")
    p_save.add_argument("--name", required=True)
    p_save.add_argument("--aliases", default="")
    p_save.add_argument("--description", default="")
    p_save.add_argument("--l0", default="")
    p_save.add_argument("--specialty", default=None, help="Persona Council specialty/domain (e.g. 아키텍처·구현·성능·리뷰)")
    p_save.add_argument("--council-model", default=None, help="Persona Council tier or exact model ID (e.g. inherit, pro, gemini-4-neon-xhigh, claude-opus-5-5)")
    p_save.add_argument("--council-effort", default=None, help="Persona Council reasoning effort (auto, none, low, medium, high, xhigh, max)")
    p_save.add_argument("--prompt", default="")
    p_save.add_argument("--prompt-file", default=None)
    p_save.add_argument("--targets", default=None, help="Comma-separated sync targets (default: loci_db + existing)")
    p_save.add_argument("--addon-meta", default=None, help="JSON object of per-addon metadata, e.g. '{\"app\":{\"export_key\":\"X\"}}'")

    p_del = psub.add_parser("delete", help="Delete a persona from SSOT")
    p_del.add_argument("id")

    p_def = psub.add_parser("set-default", help="Set default persona ID")
    p_def.add_argument("id")

    p_sw = psub.add_parser("switch", help="Hotswap default persona and sync all installed addons immediately")
    p_sw.add_argument("id")

    p_sync = psub.add_parser("sync", help="Sync SSOT personas to loci_db and installed addons")
    p_sync.add_argument("--targets", default="", help="Comma-separated subset of target/addon IDs")

    p_imp = psub.add_parser("import", help="Import personas from an import-capable addon into SSOT")
    p_imp.add_argument("addon_id", help="Installed addon id that supports import")
    p_imp.add_argument("--source", default=None, help="Optional source file/path override")
    p_imp.add_argument("--keep-existing", action="store_true", help="Keep existing prompt.md contents")

    p_vis = psub.add_parser("visual", help="Inspect or manage SSOT stage visuals (Live2D / 2.5D puppet / avatar)")
    p_vis.add_argument("id", help="Persona ID")
    p_vis.add_argument("--live2d", default=None, help="Link a Live2D .model3.json file or directory")
    p_vis.add_argument("--clear-live2d", action="store_true", help="Unlink Live2D model from meta.json")
    p_vis.add_argument("--build-puppet", default=None, help="Build 2.5D puppet from a standing PNG")
    p_vis.add_argument("--clear-puppet", action="store_true", help="Delete generated personas/<id>/puppet/ directory")
    p_vis.add_argument("--validate-puppet", action="store_true", help="Validate personas/<id>/puppet/ manifest and parts")
    p_vis.add_argument("--qa-sheet", default=None, help="Render dark-background QA inspection PNG for personas/<id>/puppet/")

    # Persona Council & Casual Tea-Time CLI (exact model IDs & reasoning effort via TurnRunner)
    s_cnl = sub.add_parser("council", help="Run a multi-persona roundtable or casual tea-time chat via TurnRunner")
    s_cnl.add_argument("topic", nargs="?", default="", help="Council topic or casual chat message")
    s_cnl.add_argument("--models-list", action="store_true", help="List available exact models & efforts from active TurnRunner")
    s_cnl.add_argument("--runner", default=None, help="Preferred TurnRunner addon id (overrides LOCI_TURN_RUNNER)")
    s_cnl.add_argument("--mode", default="council", help="Execution mode: council (원탁 회의) or casual (티타임 · 일상 수다)")
    s_cnl.add_argument("--personas", default="", help="Comma-separated persona IDs/aliases (default: all)")
    s_cnl.add_argument("--rounds", type=int, default=None, help="Number of rounds (1-3; default: 3 council / 1 casual)")
    s_cnl.add_argument("--max-speakers", type=int, default=CASUAL_DEFAULT_MAX_SPEAKERS, help="Casual mode max speakers per round (default: 3)")
    s_cnl.add_argument("--session-key", default="cli", help="Conversation key for casual speaker rotation & session resume reuse")
    s_cnl.add_argument("--no-reuse-session", action="store_true", help="Disable cross-turn session resume reuse in casual mode")
    s_cnl.add_argument("--models", default=None, help="JSON map of persona -> model ID/tier")
    s_cnl.add_argument("--efforts", default=None, help="JSON map of persona -> effort level")
    s_cnl.add_argument("--specialties", default=None, help="JSON map of persona -> specialty override")
    s_cnl.add_argument("--chair", default=None, help="Chair persona ID/alias")
    s_cnl.add_argument("--context", default="", help="Additional context / constraints")
    s_cnl.add_argument("--no-consensus", action="store_true", help="Skip chair consensus turn")
    s_cnl.add_argument("--timeout", type=int, default=None, help="Per-turn timeout in seconds")

    return p


def _handle_persona_cmd(args: argparse.Namespace) -> int:
    store = PersonaStore(args.personas_dir)
    engine = PersonaSyncEngine(
        personas_dir=args.personas_dir,
        db_path=args.db,
        addons_dir=args.addons_dir,
    )

    if args.pcmd == "addons":
        addons = engine.get_addons()
        rows = [
            {
                "id": a.id,
                "display_name": a.display_name,
                "description": a.description,
                "enabled": store.is_addon_enabled(a.id),
                "opt_in_per_persona": a.opt_in_per_persona,
                "supports_prompt_addon": getattr(a, "supports_prompt_addon", True),
                "supports_import": a.supports_import,
                "supports_hotswap": a.supports_hotswap,
            }
            for a in addons.values()
        ]
        if args.json:
            _print_result(rows, True)
        else:
            if not rows:
                print("(no addons installed)")
            for row in rows:
                caps = []
                if row["supports_hotswap"]:
                    caps.append("hotswap")
                if row["supports_import"]:
                    caps.append("import")
                if row["opt_in_per_persona"]:
                    caps.append("opt-in")
                if not row["supports_prompt_addon"]:
                    caps.append("utility")
                cap_str = ",".join(caps) or "sync"
                state_tag = "ON " if row["enabled"] else "OFF"
                print(f"- [{state_tag}] {row['id']:<16} {row['display_name']:<16} [{cap_str}] {row['description']}")
        return 0

    if args.pcmd in ("addon-enable", "addon-disable"):
        aid = str(args.addon_id or "").strip()
        if aid not in engine.get_addons():
            print(f"Addon '{aid}' is not installed.", file=sys.stderr)
            return 1
        enabled = args.pcmd == "addon-enable"
        store.set_addon_enabled(aid, enabled)
        payload = {"addon_id": aid, "enabled": enabled}
        _print_result(payload if args.json else f"addon:{aid} -> {'ON' if enabled else 'OFF'}", args.json)
        return 0

    if args.pcmd == "list":
        cfg = store.load_config()
        default_id = cfg.get("default_persona")
        items = store.list_all()
        if args.json:
            _print_result({"default_persona": default_id, "personas": items}, True)
        else:
            if not items:
                print("(no SSOT personas configured)")
            for item in items:
                star = "*" if item["id"] == default_id else " "
                tg = ",".join(item.get("targets") or [])
                print(f"{star} {item['id']:<16} {item['display_name']:<14} [{tg}] (prompt={len(item['prompt'])} chars)")
        return 0

    if args.pcmd == "show":
        item = store.get_persona(args.id)
        if not item:
            print(f"Persona '{args.id}' not found.", file=sys.stderr)
            return 1
        if args.target:
            composed = engine.compose_for_addon(args.id, args.target)
            _print_result(
                {"id": item["id"], "target": args.target, "prompt": composed} if args.json else composed,
                args.json,
            )
            return 0
        _print_result(item, True)
        return 0

    if args.pcmd == "save":
        prompt_text = args.prompt
        if args.prompt_file:
            prompt_text = Path(args.prompt_file).read_text(encoding="utf-8")
        aliases = [x.strip() for x in args.aliases.split(",") if x.strip()]
        targets = [x.strip() for x in args.targets.split(",") if x.strip()] if args.targets is not None else None
        addon_meta = None
        if args.addon_meta:
            parsed_meta = json.loads(args.addon_meta)
            if not isinstance(parsed_meta, dict):
                print("--addon-meta must be a JSON object.", file=sys.stderr)
                return 1
            addon_meta = parsed_meta
        saved = store.save_persona(
            persona_id=args.id,
            display_name=args.name,
            aliases=aliases,
            description=args.description,
            l0_summary=args.l0,
            specialty=args.specialty,
            council_model=args.council_model,
            council_effort=args.council_effort,
            prompt=prompt_text,
            targets=targets,
            addon_meta=addon_meta,
        )
        _print_result(saved if args.json else f"saved persona:{saved['id']} ({saved['display_name']})", args.json)
        return 0

    if args.pcmd == "delete":
        ok = store.delete_persona(args.id)
        _print_result({"ok": ok, "id": args.id}, args.json)
        return 0 if ok else 1

    if args.pcmd == "set-default":
        pid = store.set_default_persona(args.id)
        _print_result({"default_persona": pid}, args.json)
        return 0

    if args.pcmd == "switch":
        try:
            res = engine.switch_persona(args.id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"Switch failed: {exc}", file=sys.stderr)
            return 1
        _print_result({"switched_to": res["switched_to"], "sync": res["sync"]}, True)
        return 0

    if args.pcmd == "visual":
        visuals = PersonaVisualStore(store)
        if not store.get_persona(args.id):
            print(f"Persona '{args.id}' not found.", file=sys.stderr)
            return 1
        try:
            if args.clear_live2d:
                visuals.clear_live2d(args.id)
            if args.live2d is not None:
                visuals.set_live2d_path(args.id, args.live2d)
            if args.clear_puppet:
                visuals.clear_puppet(args.id)
            if args.build_puppet:
                from loci.puppet import build_persona_puppet

                build_persona_puppet(
                    args.build_puppet,
                    visuals.puppet_dir(args.id),
                    sources_dir=visuals.puppet_sources_dir(args.id),
                )
            if args.qa_sheet:
                from loci.puppet import render_dark_qa_sheet

                render_dark_qa_sheet(visuals.puppet_dir(args.id), args.qa_sheet)
        except Exception as exc:
            print(f"Visual update failed: {exc}", file=sys.stderr)
            return 1
        out = visuals.describe_visuals(args.id)
        if args.validate_puppet:
            from loci.visuals import validate_puppet_bundle

            val = validate_puppet_bundle(visuals.puppet_dir(args.id))
            out["puppet_validation"] = val
            _print_result(out, True)
            return 0 if val.get("ok") else 1
        _print_result(out, True)
        return 0

    if args.pcmd == "sync":
        only = [x.strip() for x in args.targets.split(",") if x.strip()] or None
        res = engine.sync_all(only_targets=only)
        _print_result(res, True)
        return 0 if res.get("ok") else 1

    if args.pcmd == "import":
        try:
            res = engine.import_from_addon(
                args.addon_id,
                source_override=args.source,
                overwrite_existing_prompts=not args.keep_existing,
            )
        except Exception as exc:
            print(f"Import failed: {exc}", file=sys.stderr)
            return 1
        _print_result(res, True)
        return 0

    return 0


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)

    if args.cmd == "persona":
        return _handle_persona_cmd(args)

    if args.cmd == "council":
        if args.models_list:
            cat = discover_available_models(
                force=True,
                data_dir=Path(args.db).parent,
                preferred_runner=args.runner,
            )
            if args.json:
                _print_result(cat, True)
            else:
                print(f"source={cat['source']} available={cat['available']} tiers={','.join(cat['tiers'])}")
                for m in cat.get("exact_models") or []:
                    print(f"  {m['id']:<32} {m['label']}")
            return 0
        if not str(args.topic or "").strip():
            print("Council topic is required (or pass --models-list).", file=sys.stderr)
            return 1
        import asyncio

        store = PersonaStore(args.personas_dir)
        data_dir = Path(args.db).parent
        mood_store = PersonaMoodStore(data_dir / "persona_mood.json", personas_dir=args.personas_dir)
        council_store = CouncilStateStore(data_dir / "council_state.json")
        req_personas = [x.strip() for x in args.personas.split(",") if x.strip()] or None
        models_ov = json.loads(args.models) if args.models else None
        efforts_ov = json.loads(args.efforts) if args.efforts else None
        specs_ov = json.loads(args.specialties) if args.specialties else None
        participants = resolve_council_participants(
            store,
            requested=req_personas,
            models_override=models_ov,
            efforts_override=efforts_ov,
            specialties_override=specs_ov,
        )
        mode = normalize_council_mode(args.mode, strict=True)
        rounds = args.rounds if args.rounds is not None else (1 if mode == CASUAL_MODE else 3)
        chair_id = resolve_chair_id(participants, store, requested_chair=args.chair)
        if mode == CASUAL_MODE:
            catalog = load_cached_model_catalog(runner_id=args.runner, data_dir=data_dir)
            participants = apply_casual_efforts(participants, explicit_efforts=efforts_ov, catalog=catalog)
            res = asyncio.run(
                run_casual_async(
                    topic=args.topic,
                    participants=participants,
                    chair_id=chair_id,
                    mood_store=mood_store,
                    council_store=council_store,
                    session_store=CasualSessionStore(data_dir / "casual_sessions.json"),
                    conversation_key=args.session_key,
                    reuse_session=not args.no_reuse_session,
                    rounds=rounds,
                    max_speakers=args.max_speakers,
                    context=args.context,
                    turn_timeout=args.timeout or DEFAULT_CASUAL_TIMEOUT_SEC,
                    preferred_runner=args.runner,
                    log_fn=lambda msg: print(msg, file=sys.stderr),
                )
            )
        else:
            res = asyncio.run(
                run_council_async(
                    topic=args.topic,
                    participants=participants,
                    chair_id=chair_id,
                    mood_store=mood_store,
                    council_store=council_store,
                    rounds=rounds,
                    context=args.context,
                    include_consensus=not args.no_consensus,
                    turn_timeout=args.timeout or 180,
                    preferred_runner=args.runner,
                    log_fn=lambda msg: print(msg, file=sys.stderr),
                )
            )
        _print_result(res if args.json else res["report"], args.json)
        return 0

    if args.cmd == "remote":
        rstore = RemoteGatewayStore(Path(args.db).parent / "remote_gateway.json")
        if args.enable and args.disable:
            print("Cannot combine --enable and --disable.", file=sys.stderr)
            return 1
        if args.allow_new_chat and args.no_new_chat:
            print("Cannot combine --allow-new-chat and --no-new-chat.", file=sys.stderr)
            return 1
        enabled_arg = True if args.enable else (False if args.disable else None)
        allow_chat_arg = True if args.allow_new_chat else (False if args.no_new_chat else None)
        has_mut = any(
            x is not None
            for x in (enabled_arg, args.host, args.port, allow_chat_arg, args.default_model, args.default_project)
        ) or bool(args.rotate_token)
        try:
            if has_mut:
                rstore.configure(
                    enabled=enabled_arg,
                    host=args.host,
                    port=args.port,
                    allow_new_chat=allow_chat_arg,
                    default_model=args.default_model,
                    default_project_id=args.default_project,
                    rotate_token=bool(args.rotate_token),
                )
            for raw_pair in args.project_alias or []:
                if "=" not in raw_pair:
                    raise ValueError(f"Invalid --project-alias '{raw_pair}', expected ID=Name")
                pid_part, name_part = raw_pair.split("=", 1)
                rstore.set_project_alias(pid_part.strip(), name_part.strip())
        except Exception as exc:
            print(f"Remote config error: {exc}", file=sys.stderr)
            return 1
        summary = rstore.public_summary(include_token=bool(args.show_token or args.rotate_token))
        summary["cloudflare_tunnel_service"] = summary["local_url"]
        _print_result(summary, True)
        return 0

    if args.cmd == "restore":
        res = restore_sqlite_db(
            args.backup_path,
            args.db,
            verify_before_restore=not args.no_verify,
            verify_after_restore=not args.no_verify,
        )
        _print_result(res, True)
        return 0

    if args.cmd == "backup":
        res = backup_sqlite_db(
            args.db,
            backup_dir=args.backup_dir,
            label=args.label,
            keep=args.keep,
            verify=not args.no_verify,
        )
        _print_result(res, True)
        return 0

    with MemoryPalace(db_path=args.db, personas_dir=args.personas_dir) as palace:
        if args.cmd == "wakeup":
            res = palace.wakeup(
                persona=args.persona,
                max_chars=args.max_chars,
                max_highlights=args.max_highlights,
                max_shared_pinned=args.max_shared_pinned,
                max_private_pinned=args.max_private_pinned,
                max_pinned=args.max_pinned,
                lounge_limit=args.lounge_limit,
                pin_line_max_chars=args.pin_line_max_chars,
                include_map=not args.no_map,
                include_health_signal=not args.no_health_signal,
            )
            _print_result(res if args.json else res["text"], args.json)
            return 0

        if args.cmd == "map":
            rows = palace.map_palace(persona=args.persona, scope_mode=args.scope_mode)
            if args.json:
                _print_result(rows, True)
            else:
                if not rows:
                    print("(palace empty)")
                else:
                    for r in rows:
                        sc = "S" if r["scope"] == "shared" else "P"
                        print(f"[{sc}] {r['wing']}/{r['room']} : {r['count']}")
            return 0

        if args.cmd == "room":
            rows = palace.list_room(
                persona=args.persona,
                wing=args.wing,
                room=args.room,
                scope_mode=args.scope_mode,
                limit=args.limit,
                include_body=args.with_body,
            )
            _print_result(rows if args.json else _format_drawers_compact(rows), args.json)
            return 0

        if args.cmd == "recall":
            rows = palace.recall(
                persona=args.persona,
                query=args.query,
                wing=args.wing,
                room=args.room,
                hall=args.hall,
                scope_mode=args.scope_mode,
                limit=args.limit,
                max_body_chars=args.max_body_chars,
                explain=bool(args.explain),
            )
            _print_result(rows if args.json else _format_drawers_compact(rows), args.json)
            return 0

        if args.cmd == "get":
            row = palace.get_drawer(args.id, persona=args.persona)
            if not row:
                print(f"Drawer #{args.id} not found or access denied.", file=sys.stderr)
                return 1
            if args.json:
                _print_result(row, True)
            else:
                print(
                    f"#{row['id']} [{row['scope']}|{row['wing']}/{row['room']}|{row['hall']}|imp={row['importance']}|by={row['author']}|app={row['source_app']}]\n"
                    f"TITLE: {row['title']}\n"
                    f"TAGS: {row['tags']}\n"
                    f"BODY:\n{row['body']}"
                )
            return 0

        if args.cmd == "remember":
            res = palace.remember(
                persona=args.persona,
                scope=args.scope,
                wing=args.wing,
                room=args.room,
                hall=args.hall,
                author=args.author,
                source_app=args.source_app,
                title=args.title,
                body=args.body,
                tags=args.tags,
                importance=args.importance,
                pinned=args.pinned,
                dedupe=not args.no_dedupe,
            )
            _print_result(res, args.json)
            return 0

        if args.cmd == "lounge":
            res = palace.post_lounge(
                body=args.body,
                channel=args.channel,
                author=args.author or args.persona,
                source_app=args.source_app,
                title=args.title,
                tags=args.tags,
                importance=args.importance,
            )
            _print_result(res, args.json)
            return 0

        if args.cmd == "supersede":
            res = palace.supersede(
                old_id=args.old_id,
                persona=args.persona,
                title=args.title,
                body=args.body,
                tags=args.tags,
                importance=args.importance,
                pinned=args.pinned,
            )
            _print_result(res, args.json)
            return 0

        if args.cmd == "reprioritize":
            res = palace.reprioritize_drawer(
                args.id,
                persona=args.persona,
                importance=args.importance,
                pinned=args.pinned,
                reason=args.reason,
                confirm_shared=args.confirm_shared,
            )
            _print_result(res, args.json)
            return 0

        if args.cmd == "archive":
            res = palace.archive(args.id, persona=args.persona, hard_delete=args.delete)
            _print_result(res, args.json)
            return 0 if res.get("ok") else 1

        if args.cmd == "identity":
            target = args.scope or args.persona or palace.registry.default_persona
            if args.summary is not None:
                res = palace.set_identity(
                    args.summary,
                    scope=args.scope,
                    persona=args.persona,
                    display_name=args.display_name,
                )
            else:
                res = palace.get_identity(target) or {"scope": target, "summary": ""}
            _print_result(res, args.json)
            return 0

        if args.cmd == "mood":
            moods = PersonaMoodStore(
                Path(args.db).parent / "persona_mood.json",
                personas_dir=args.personas_dir,
            )
            target_pid = palace.registry.resolve_persona_id(args.persona)
            try:
                if args.clear:
                    res = moods.clear_mood(target_pid)
                elif args.mood is not None or args.pose is not None or args.fx is not None:
                    res = moods.set_mood(
                        target_pid,
                        args.mood or "default",
                        pose=args.pose,
                        fx=args.fx,
                        ttl_seconds=args.ttl,
                        source="cli",
                    )
                else:
                    res = moods.get_mood(target_pid)
            except Exception as exc:
                print(f"Mood error: {exc}", file=sys.stderr)
                return 1
            _print_result(res, True)
            return 0

        if args.cmd == "stats":
            _print_result(palace.stats(), True)
            return 0

        if args.cmd == "compact":
            _print_result(palace.compact(), True)
            return 0

        if args.cmd == "doctor":
            rep = palace.doctor(
                persona=args.persona,
                max_chars=args.max_chars,
                max_highlights=args.max_highlights,
                max_shared_pinned=args.max_shared_pinned,
                max_private_pinned=args.max_private_pinned,
                max_pinned=args.max_pinned,
                max_rooms=args.max_rooms,
            )
            _print_result(rep if args.json else _format_doctor_report(rep), args.json)
            if rep["grade"] == "CRITICAL":
                return 2
            if args.strict and rep["grade"] != "HEALTHY":
                return 1
            return 0

        if args.cmd == "decay-preview":
            rep = palace.preview_decay(
                persona=args.persona,
                scope_mode=args.scope_mode,
                stale_days=args.stale_days,
                max_vitality=args.max_vitality,
                max_importance=args.max_importance,
                limit=args.limit,
            )
            _print_result(rep, True)
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
