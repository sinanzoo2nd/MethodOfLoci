"""Exception-isolated Local HTTP Hub router (`/api/v1/*`) hosted inside `loci-stage`.

Layer 2 Feature Module:
- Depends only on Layer 1 `loci` kernel APIs (`MemoryPalace`, `SyncLedgerService`, `LocalHubConfigStore`, `PersonaMoodStore`).
- Zero static imports from `addons/*`.
- Wraps every route in strict exception isolation so addon/hub failures never disrupt Stage UI.
"""

from __future__ import annotations

from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from loci import (
    DEFAULT_WAKEUP_MAX_CHARS,
    LocalHubConfigStore,
    MemoryPalace,
    PersonaMoodStore,
    PersonaStore,
    SyncLedgerService,
    mask_hub_token,
    slugify_persona_id,
)
from loci.prompt_lint import truncate_prompt_by_sections

HUB_API_VERSION = "v1"
ADGUARD_WFP_HINT = (
    "Windows에서 AdGuard(WFP 드라이버)나 로컬 프록시가 127.0.0.1 통신을 가로챌 경우 "
    "AdGuard 네트워크 설정에서 로컬 루프백 또는 Node/Python 실행 파일을 필터링 예외에 추가하십시오."
)


def _header_get(headers: Mapping[str, str], name: str) -> str:
    # Support both case-insensitive HTTPMessage headers and plain dicts in unit tests
    val = headers.get(name)
    if val is not None:
        return str(val).strip()
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v).strip()
    return ""


def _build_hub_cors_headers(
    echo_origin: str,
    *,
    allow_private_network: bool = False,
) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = [
        ("Vary", "Origin, Access-Control-Request-Private-Network"),
        ("X-Loci-Hub-Version", HUB_API_VERSION),
    ]
    if echo_origin:
        out.extend(
            [
                ("Access-Control-Allow-Origin", echo_origin),
                ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                ("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Loci-Hub-Token"),
                ("Access-Control-Max-Age", "300"),
            ]
        )
        if allow_private_network:
            out.append(("Access-Control-Allow-Private-Network", "true"))
    return out


def _annotate_recall_origins(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    annotated: List[Dict[str, Any]] = []
    for item in results:
        row = dict(item)
        room = str(row.get("room") or "").strip().lower()
        tags = {t.strip().lower() for t in str(row.get("tags") or "").split(",") if t.strip()}
        if room == "ooc" or "ooc" in tags:
            row["origin_tag"] = "ooc"
        else:
            row["origin_tag"] = "core"
        annotated.append(row)
    return annotated


def _format_local_now(dt: datetime) -> str:
    local_dt = dt if dt.tzinfo is not None else dt.astimezone()
    offset = local_dt.utcoffset()
    if offset is None:
        return local_dt.strftime("%Y-%m-%d %H:%M")
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    abs_minutes = abs(total_minutes)
    hh, mm = divmod(abs_minutes, 60)
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')} UTC{sign}{hh:02d}:{mm:02d}"


def _format_local_date(raw_ts: Any, target_tz: Optional[tzinfo]) -> str:
    raw = str(raw_ts or "").strip()
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(target_tz) if target_tz is not None else parsed.astimezone()
        return parsed.strftime("%Y-%m-%d")
    except Exception:
        if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
            return raw[:10]
        return ""


class HubRouter:
    """Isolated `/api/v1/*` request dispatcher for local external app integrations."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        personas_dir: Path | str,
        mood_store: PersonaMoodStore,
        auth_store: LocalHubConfigStore,
        palace_factory: Optional[Callable[[], MemoryPalace]] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.personas_dir = Path(personas_dir)
        self.mood_store = mood_store
        self.auth_store = auth_store
        self._palace_factory = palace_factory or (
            lambda: MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir)
        )
        self._now_provider = now_provider or (lambda: datetime.now().astimezone())

    def _open_palace(self) -> MemoryPalace:
        return self._palace_factory()

    def _open_store(self) -> PersonaStore:
        store = PersonaStore(self.personas_dir)
        store.ensure_initialized()
        return store

    def _build_dynamic_context(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        """Resolves active/selected persona dynamically from SSOT and assembles prompt + memory payload."""
        store = self._open_store()
        all_personas = store.list_all()
        by_id = {str(p["id"]): p for p in all_personas}
        cfg = store.load_config()
        studio_default = slugify_persona_id(cfg.get("default_persona")) or (
            str(all_personas[0]["id"]) if all_personas else "angela"
        )
        if studio_default not in by_id and all_personas:
            studio_default = str(all_personas[0]["id"])

        req_mode = str(body.get("persona_mode") or "studio_sync").strip().lower()
        req_persona = slugify_persona_id(body.get("persona"))
        if req_mode == "pinned" and req_persona and req_persona in by_id:
            resolved_pid = req_persona
            effective_mode = "pinned"
        elif req_persona and req_persona in by_id and req_mode not in ("studio_sync", "auto", "studio"):
            resolved_pid = req_persona
            effective_mode = "pinned"
        else:
            resolved_pid = studio_default
            effective_mode = "studio_sync"

        rec = by_id.get(resolved_pid) or {}
        display_name = str(rec.get("display_name") or resolved_pid)
        l0_summary = str(rec.get("l0_summary") or rec.get("description") or "").strip()

        raw_origin = str(body.get("origin_mode") or "rp_only").strip().lower()
        if raw_origin in ("guest", "rp_join", "rp_participate"):
            origin_mode = "rp_guest"
        elif raw_origin in ("rp_guest", "pure_ooc", "hybrid_ooc", "companion_card", "rp_only"):
            origin_mode = raw_origin
        else:
            origin_mode = "rp_only"

        raw_prev = str(body.get("previous_persona") or "").strip()
        prev_persona = slugify_persona_id(raw_prev) if raw_prev else ""
        switched = bool(prev_persona and prev_persona != resolved_pid)
        include_prompt = bool(body.get("include_prompt", True))
        max_prompt_chars = max(400, min(12000, int(body.get("max_prompt_chars") or 8000)))
        max_wakeup_chars = max(300, min(3000, int(body.get("max_wakeup_chars") or 1100)))
        recall_limit = max(1, min(12, int(body.get("recall_limit") or 6)))
        query_text = str(body.get("query") or "").strip()

        sections: List[str] = []

        if switched:
            sections.append(
                f"[LOCI PERSONA SWITCH: {prev_persona} -> {resolved_pid}]\n"
                f"Active Loci Companion switched to {display_name} ({resolved_pid}). "
                f"Immediately drop all speech patterns, pronouns, and tone from '{prev_persona}' in prior turns, "
                f"and respond strictly in {display_name}'s voice."
            )

        prompt_truncation_meta: Optional[Dict[str, Any]] = None
        if include_prompt and origin_mode in ("rp_guest", "pure_ooc", "hybrid_ooc"):
            raw_composed = store.compose_prompt(resolved_pid, "risuai").replace("\r\n", "\n").replace("\r", "\n")
            # Collapse bloated 3+ blank lines so persona speech rules fit cleanly without truncation
            while "\n\n\n" in raw_composed:
                raw_composed = raw_composed.replace("\n\n\n", "\n\n")
            composed_raw = raw_composed.strip()
            # Heading-aware section truncation + dynamic tail re-attachment of `# Style Reminder`
            trunc_res = truncate_prompt_by_sections(
                composed_raw,
                max_prompt_chars,
                preserve_reminder=True,
            )
            composed = trunc_res["text"]
            if trunc_res["truncated"]:
                prompt_truncation_meta = {
                    "truncated": True,
                    "original_chars": trunc_res["original_chars"],
                    "final_chars": trunc_res["final_chars"],
                    "dropped_sections": trunc_res["dropped_sections"],
                    "reminder_reattached": trunc_res["reminder_reattached"],
                }

            if origin_mode == "rp_guest":
                sections.append(
                    f"[Method of Loci — RP Direct Guest Participation Mode | companion={resolved_pid}]\n"
                    f"- {display_name} ({resolved_pid}) enters the current RP scene directly as a guest companion alongside the user and existing RP characters.\n"
                    f"- Interact naturally inside the RP scene while strictly keeping {display_name}'s exact personality, speech style, and Memory Palace continuity.\n"
                    f"- At the very end of your response, append a brief 1-2 sentence out-of-character reflection from {display_name} strictly inside "
                    f'`<loci_ooc companion="{resolved_pid}">...</loci_ooc>` summarizing what {display_name} experienced/felt in this RP turn (do NOT copy RP narration inside the tag).\n'
                    f"- Keep `<loci_ooc>` concise in a single paragraph without blank lines (`\\n\\n`); place optional `<loci_mood>mood_id</loci_mood>` inline right before the reflection text without inserting a newline."
                )
            elif origin_mode == "pure_ooc":
                sections.append(
                    f"[Method of Loci — Pure OOC Direct Conversation Mode | companion={resolved_pid}]\n"
                    f"- OVERRIDE FOR THIS TURN: Pause the underlying character card's RP scenario, third-person novel/chapter formatting, and any preset built-in OOC persona.\n"
                    f"- Speak directly 1-on-1 with the user as {display_name} ({resolved_pid}) in natural direct dialogue (no novel chapter headings or third-person narration unless the user asks).\n"
                    f"- Strictly follow {display_name}'s speech rules, honorifics, personality, and Memory Palace memories below.\n"
                    f"- Optionally include `<loci_mood>mood_id</loci_mood>` for live Persona Stage expression sync."
                )
            else:
                sections.append(
                    f"[Method of Loci — Hybrid RP + OOC Commentary Mode | companion={resolved_pid}]\n"
                    f"- Continue the RP scene normally, then append {display_name}'s OOC commentary strictly inside "
                    f'`<loci_ooc companion="{resolved_pid}">...</loci_ooc>`.'
                )

            if composed:
                sections.append(f"[LOCI ACTIVE COMPANION PROFILE: {display_name} ({resolved_pid})]\n{composed}")

        raw_now = self._now_provider()
        local_now = raw_now if raw_now.tzinfo is not None else raw_now.astimezone()
        now_stamp_str = _format_local_now(local_now)
        now_date_str = local_now.strftime("%Y-%m-%d")
        if origin_mode in ("rp_guest", "hybrid_ooc"):
            sections.append(
                f"[LOCI REAL-WORLD TIME ANCHOR: {now_stamp_str}]\n"
                f"- Memory Palace entries below follow this real-world timeline (today is {now_date_str}), completely separate from the fictional RP scenario calendar.\n"
                f"- NEVER subtract or bridge the RP world's fictional date against real-world memory dates to invent elapsed durations."
            )
        else:
            sections.append(
                f"[LOCI REAL-WORLD TIME ANCHOR: {now_stamp_str}]\n"
                f"- Memory Palace entries below follow this real-world timeline (today is {now_date_str}); do not confuse them with any underlying RP card's fictional calendar."
            )

        with self._open_palace() as palace:
            wake = palace.wakeup(
                persona=resolved_pid,
                max_chars=max_wakeup_chars,
                include_health_signal=False,
            )
            if wake.get("text"):
                sections.append(str(wake["text"]).strip())

            recall_rows: List[Dict[str, Any]] = []
            if len(query_text) >= 2:
                raw_rows = palace.recall(
                    query=query_text,
                    persona=resolved_pid,
                    scope_mode="default",
                    limit=recall_limit,
                )
                recall_rows = _annotate_recall_origins(raw_rows)
                if recall_rows:
                    r_lines = ["[LOCI RECALL]"]
                    for row in recall_rows:
                        tags = {t.strip().lower() for t in str(row.get("tags") or "").split(",") if t.strip()}
                        if "rp_guest" in tags:
                            prefix = "[RP 체험] "
                        elif row.get("origin_tag") == "ooc":
                            prefix = "[OOC] "
                        else:
                            prefix = ""
                        row_date = _format_local_date(row.get("updated_at") or row.get("created_at"), local_now.tzinfo)
                        date_tag = f"[{row_date}] " if row_date else ""
                        snippet = " ".join(str(row.get("body") or row.get("title") or "").split())[:260]
                        r_lines.append(f"- {date_tag}{prefix}{row.get('title') or ''}: {snippet}")
                    sections.append("\n".join(r_lines))

        available_personas = [
            {
                "id": str(p["id"]),
                "display_name": str(p.get("display_name") or p["id"]),
                "is_default": str(p["id"]) == studio_default,
            }
            for p in all_personas
        ]
        return {
            "ok": True,
            "persona_mode": effective_mode,
            "studio_default": studio_default,
            "resolved_persona": resolved_pid,
            "display_name": display_name,
            "l0_summary": l0_summary,
            "origin_mode": origin_mode,
            "switched": switched,
            "real_world_time": now_stamp_str,
            "query_used": query_text[:240],
            "context_text": "\n\n".join(s for s in sections if s),
            "wakeup_chars": int(wake.get("char_count") or 0),
            "recall_count": len(recall_rows),
            "prompt_truncation": prompt_truncation_meta,
            "available_personas": available_personas,
        }

    def pending_quarantine_count(self) -> int:
        try:
            with self._open_palace() as palace:
                return SyncLedgerService(palace).pending_quarantine_count()
        except Exception:
            return 0

    def list_quarantine_internal(self, *, status: str = "pending", limit: int = 50) -> List[Dict[str, Any]]:
        with self._open_palace() as palace:
            return SyncLedgerService(palace).list_quarantine(status=status, limit=limit)

    def resolve_quarantine_internal(
        self,
        quarantine_id: int,
        *,
        action: str,
        edited_text: Optional[str] = None,
        companion_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._open_palace() as palace:
            return SyncLedgerService(palace).resolve_quarantine(
                quarantine_id,
                action=action,
                edited_text=edited_text,
                companion_id=companion_id,
            )

    def _validate(
        self,
        headers: Mapping[str, str],
        *,
        require_token: bool,
    ) -> Tuple[Dict[str, Any], List[Tuple[str, str]]]:
        check = self.auth_store.validate_request(
            host_header=_header_get(headers, "Host"),
            origin_header=_header_get(headers, "Origin"),
            auth_header=_header_get(headers, "Authorization"),
            alt_token_header=_header_get(headers, "X-Loci-Hub-Token"),
            require_token=require_token,
        )
        pna_requested = _header_get(headers, "Access-Control-Request-Private-Network").lower() == "true"
        allow_pna = bool(check.get("ok") and check.get("echo_origin") and pna_requested)
        extra_headers = _build_hub_cors_headers(
            str(check.get("echo_origin") or ""),
            allow_private_network=allow_pna,
        )
        return check, extra_headers

    def handle_options(
        self,
        pathname: str,
        headers: Mapping[str, str],
    ) -> Tuple[int, Optional[Dict[str, Any]], List[Tuple[str, str]]]:
        try:
            check, extra_headers = self._validate(headers, require_token=False)
            if not check["ok"]:
                return (
                    int(check["status"]),
                    {"ok": False, "error": check["error"], "diagnostics": check["diagnostics"]},
                    extra_headers,
                )
            return 204, None, extra_headers
        except Exception as exc:
            return 500, {"ok": False, "error": "hub_internal_error", "detail": str(exc)[:200]}, _build_hub_cors_headers("")

    def handle_get(
        self,
        pathname: str,
        query: Mapping[str, str],
        headers: Mapping[str, str],
    ) -> Tuple[int, Dict[str, Any], List[Tuple[str, str]]]:
        extra_headers: List[Tuple[str, str]] = _build_hub_cors_headers("")
        try:
            if pathname == "/api/v1/health":
                check, extra_headers = self._validate(headers, require_token=False)
                if not check["ok"]:
                    return (
                        int(check["status"]),
                        {
                            "ok": False,
                            "hub_version": HUB_API_VERSION,
                            "error": check["error"],
                            "diagnostics": {**check["diagnostics"], "adguard_hint": ADGUARD_WFP_HINT},
                        },
                        extra_headers,
                    )
                pending_q = self.pending_quarantine_count()
                token_ok = bool(check.get("token_ok"))
                token_present = bool(check.get("token_present"))
                diag = dict(check["diagnostics"])
                diag["loopback_ok"] = True
                diag["adguard_hint"] = ADGUARD_WFP_HINT
                payload: Dict[str, Any] = {
                    "ok": True,
                    "hub_version": HUB_API_VERSION,
                    "bind_host": "127.0.0.1",
                    "authenticated": token_ok,
                    "token_masked": mask_hub_token(self.auth_store.get_token()),
                    "quarantine_pending": pending_q,
                    "diagnostics": diag,
                }
                if token_present and not token_ok:
                    payload["error"] = "invalid_hub_token"
                return 200, payload, extra_headers

            check, extra_headers = self._validate(headers, require_token=True)
            if not check["ok"]:
                return (
                    int(check["status"]),
                    {"ok": False, "error": check["error"], "diagnostics": check["diagnostics"]},
                    extra_headers,
                )

            if pathname == "/api/v1/personas":
                store = self._open_store()
                all_p = store.list_all()
                cfg = store.load_config()
                studio_default = slugify_persona_id(cfg.get("default_persona")) or (
                    str(all_p[0]["id"]) if all_p else "angela"
                )
                return (
                    200,
                    {
                        "ok": True,
                        "studio_default": studio_default,
                        "personas": [
                            {
                                "id": str(p["id"]),
                                "display_name": str(p.get("display_name") or p["id"]),
                                "specialty": str(p.get("specialty") or ""),
                                "is_default": str(p["id"]) == studio_default,
                            }
                            for p in all_p
                        ],
                    },
                    extra_headers,
                )

            if pathname == "/api/v1/palace/quarantine":
                status_filter = str(query.get("status") or "pending")
                try:
                    limit_val = int(query.get("limit") or 50)
                except ValueError:
                    limit_val = 50
                items = self.list_quarantine_internal(status=status_filter, limit=limit_val)
                return (
                    200,
                    {
                        "ok": True,
                        "status": status_filter,
                        "pending_count": self.pending_quarantine_count(),
                        "items": items,
                    },
                    extra_headers,
                )

            return 404, {"ok": False, "error": "hub_route_not_found"}, extra_headers
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}, extra_headers
        except Exception as exc:
            return 500, {"ok": False, "error": "hub_internal_error", "detail": str(exc)[:200]}, extra_headers

    def handle_post(
        self,
        pathname: str,
        body: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> Tuple[int, Dict[str, Any], List[Tuple[str, str]]]:
        extra_headers: List[Tuple[str, str]] = _build_hub_cors_headers("")
        try:
            check, extra_headers = self._validate(headers, require_token=True)
            if not check["ok"]:
                return (
                    int(check["status"]),
                    {"ok": False, "error": check["error"], "diagnostics": check["diagnostics"]},
                    extra_headers,
                )

            if pathname == "/api/v1/palace/context":
                res = self._build_dynamic_context(body)
                return 200, res, extra_headers

            if pathname == "/api/v1/palace/wakeup":
                persona = body.get("persona")
                max_chars = int(body.get("max_chars") or DEFAULT_WAKEUP_MAX_CHARS)
                include_health = bool(body.get("include_health_signal", True))
                with self._open_palace() as palace:
                    res = palace.wakeup(
                        persona=str(persona) if persona else None,
                        max_chars=max_chars,
                        include_health_signal=include_health,
                    )
                return 200, {"ok": True, **res}, extra_headers

            if pathname == "/api/v1/palace/recall":
                query_text = str(body.get("query") or "").strip()
                persona = body.get("persona")
                wing = body.get("wing")
                room = body.get("room")
                scope_mode = str(body.get("scope_mode") or "default").strip() or "default"
                limit_val = max(1, min(30, int(body.get("limit") or 6)))
                explain_flag = bool(body.get("explain", False))
                with self._open_palace() as palace:
                    rows = palace.recall(
                        query=query_text,
                        persona=str(persona) if persona else None,
                        scope_mode=scope_mode,
                        wing=str(wing) if wing else None,
                        room=str(room) if room else None,
                        limit=limit_val,
                        explain=explain_flag,
                    )
                annotated = _annotate_recall_origins(rows)
                return 200, {"ok": True, "count": len(annotated), "results": annotated}, extra_headers

            if pathname == "/api/v1/palace/remember":
                with self._open_palace() as palace:
                    res = palace.remember(
                        title=str(body.get("title") or ""),
                        body=str(body.get("body") or ""),
                        persona=str(body["persona"]) if body.get("persona") else None,
                        scope=str(body["scope"]) if body.get("scope") else None,
                        wing=str(body.get("wing") or "general"),
                        room=str(body.get("room") or "notes"),
                        hall=str(body.get("hall") or "fact"),
                        author=str(body["author"]) if body.get("author") else None,
                        source_app=str(body.get("source_app") or "risuai"),
                        tags=body.get("tags", ""),
                        importance=int(body.get("importance") or 3),
                        pinned=bool(body.get("pinned", False)),
                        dedupe=bool(body.get("dedupe", True)),
                    )
                return 200, {"ok": True, **res}, extra_headers

            if pathname == "/api/v1/palace/supersede":
                if "old_id" not in body:
                    raise ValueError("old_id is required")
                with self._open_palace() as palace:
                    res = palace.supersede(
                        old_id=int(body["old_id"]),
                        persona=str(body["persona"]) if body.get("persona") else None,
                        title=str(body["title"]) if body.get("title") else None,
                        body=str(body.get("body") or ""),
                        tags=body.get("tags"),
                        importance=int(body["importance"]) if body.get("importance") is not None else None,
                        pinned=bool(body["pinned"]) if body.get("pinned") is not None else None,
                        author=str(body["author"]) if body.get("author") else None,
                        source_app=str(body.get("source_app") or "risuai"),
                    )
                return 200, {"ok": True, **res}, extra_headers

            if pathname == "/api/v1/palace/turn/stage":
                with self._open_palace() as palace:
                    svc = SyncLedgerService(palace)
                    res = svc.stage_turn(
                        source_app=str(body.get("source_app") or "risuai"),
                        chat_id=str(body.get("chat_id") or ""),
                        turn_index=int(body.get("turn_index") or 0),
                        origin_mode=str(body.get("origin_mode") or "rp_only"),
                        msg_uid=str(body.get("msg_uid") or ""),
                        ooc_companion_id=str(body.get("ooc_companion_id") or ""),
                        speaker_char_id=str(body.get("speaker_char_id") or ""),
                        card_companion_id=str(body.get("card_companion_id") or ""),
                        parent_raw_hash=str(body.get("parent_raw_hash") or ""),
                    )
                return 200, res, extra_headers

            if pathname == "/api/v1/palace/turn/commit":
                with self._open_palace() as palace:
                    svc = SyncLedgerService(palace)
                    res = svc.commit_turn(
                        source_app=str(body.get("source_app") or "risuai"),
                        chat_id=str(body.get("chat_id") or ""),
                        turn_index=int(body.get("turn_index") or 0),
                        raw_text=str(body.get("raw_text") or ""),
                        msg_uid=str(body.get("msg_uid") or ""),
                        speaker_char_id=str(body.get("speaker_char_id") or ""),
                        origin_mode=str(body["origin_mode"]) if body.get("origin_mode") is not None else None,
                        ooc_companion_id=str(body.get("ooc_companion_id") or ""),
                        card_companion_id=str(body.get("card_companion_id") or ""),
                        parent_raw_hash=str(body.get("parent_raw_hash") or ""),
                        user_input_text=str(body.get("user_input_text") or ""),
                        author=str(body.get("author") or ""),
                        store_rp_scope=bool(body.get("store_rp_scope", False)),
                    )
                return 200, res, extra_headers

            if pathname == "/api/v1/palace/turn/delete":
                tidx_raw = body.get("turn_index")
                with self._open_palace() as palace:
                    svc = SyncLedgerService(palace)
                    res = svc.delete_turn(
                        source_app=str(body.get("source_app") or "risuai"),
                        chat_id=str(body.get("chat_id") or ""),
                        msg_uid=str(body.get("msg_uid") or ""),
                        turn_index=int(tidx_raw) if tidx_raw is not None else None,
                    )
                return 200, res, extra_headers

            if pathname == "/api/v1/palace/quarantine/resolve":
                if "id" not in body:
                    raise ValueError("id is required")
                res = self.resolve_quarantine_internal(
                    int(body["id"]),
                    action=str(body.get("action") or ""),
                    edited_text=str(body["edited_text"]) if body.get("edited_text") is not None else None,
                    companion_id=str(body["companion_id"]) if body.get("companion_id") else None,
                )
                return 200, res, extra_headers

            if pathname == "/api/v1/mood":
                pid = str(body.get("persona_id") or body.get("persona") or "").strip()
                if not pid:
                    raise ValueError("persona_id is required")
                if bool(body.get("clear", False)):
                    res = self.mood_store.clear_mood(pid)
                else:
                    res = self.mood_store.set_mood(
                        pid,
                        str(body.get("mood") or "default"),
                        pose=body.get("pose"),
                        fx=body.get("fx"),
                        ttl_seconds=body.get("ttl"),
                        source=str(body.get("source_app") or "hub"),
                    )
                return 200, res, extra_headers

            return 404, {"ok": False, "error": "hub_route_not_found"}, extra_headers
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}, extra_headers
        except PermissionError as exc:
            return 403, {"ok": False, "error": str(exc)}, extra_headers
        except Exception as exc:
            return 500, {"ok": False, "error": "hub_internal_error", "detail": str(exc)[:200]}, extra_headers


__all__ = [
    "ADGUARD_WFP_HINT",
    "HUB_API_VERSION",
    "HubRouter",
]
