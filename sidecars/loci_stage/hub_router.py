"""Exception-isolated Local HTTP Hub router (`/api/v1/*`) hosted inside `loci-stage`.

Layer 2 Feature Module:
- Depends only on Layer 1 `loci` kernel APIs (`MemoryPalace`, `SyncLedgerService`, `LocalHubConfigStore`, `PersonaMoodStore`).
- Zero static imports from `addons/*`.
- Wraps every route in strict exception isolation so addon/hub failures never disrupt Stage UI.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from loci import (
    DEFAULT_DOS_CHAR_CEILING,
    DEFAULT_IDEMPOTENCY_TTL_SEC,
    DEFAULT_SAFETY_MARGIN,
    DEFAULT_WAKEUP_MAX_CHARS,
    IdempotencyKeyConflictError,
    LocalHubConfigStore,
    MemoryPalace,
    PersonaMoodStore,
    PersonaStore,
    SyncLedgerService,
    TOKEN_ESTIMATOR_VERSION,
    canonical_payload_hash,
    estimate_tokens,
    evaluate_cache_thresholds,
    mask_hub_token,
    slugify_persona_id,
    truncate_prompt_to_tokens,
    truncate_text_to_tokens,
)
from loci.prompt_lint import truncate_prompt_by_sections
from sidecars.loci_stage.bridge import (
    BridgeEpochError,
    BridgeUnavailableError,
    DEFAULT_POLL_WAIT_SEC,
    HostBridgeRegistry,
)

HUB_API_VERSION = "v1"
DEFAULT_MAX_PROMPT_TOKENS = 6000
DEFAULT_MAX_WAKEUP_STATIC_TOKENS = 600
DEFAULT_MAX_WAKEUP_DYNAMIC_TOKENS = 600
DEFAULT_MAX_RECALL_SNIPPET_TOKENS = 140
DEFAULT_MAX_RECALL_TOKENS = 700
DEFAULT_RECALL_LIMIT = 4
_WAKEUP_ITEM_ID_RE = re.compile(r"^- #(\d+)\b")
ADGUARD_WFP_HINT = (
    "Windows에서 AdGuard(WFP 드라이버)나 로컬 프록시가 127.0.0.1 통신을 가로챌 경우 "
    "AdGuard 네트워크 설정에서 로컬 루프백 또는 Node/Python 실행 파일을 필터링 예외에 추가하십시오."
)

# Mode-invariant canonical grounding principle (zero hardcoded names, counts, or relationship words)
_STATIC_CONTINUITY_BLOCK = (
    "[LOCI MEMORY CONTINUITY]\n"
    "- Registered entries and grounded Memory Palace records are the canonical source for real-world facts, identities, and recorded history; never overwrite them with card fiction, summaries, or external memory blocks.\n"
    "- Do not invent relationships or familiarity beyond grounded records, and treat persona roster metadata strictly as silent reference unless directly relevant."
)

_TECH_QUERY_RE = re.compile(
    r"\bv?\d+\.\d+(?:\.\d+)?\b"
    r"|\b(?:bug|fix|commit|release|tag|api|sql|sqlite|fts|db|cache|hook|cli|mcp|git|error|test|build|schema|module|plugin|router|hub|studio|puppet|deploy|pr|merge|diff|refactor|log|hash|token|doctor|wakeup|recall)\b"
    r"|버그|커밋|릴리스|릴리즈|태그|패치|테스트|퍼펫|코드|에러|오류|빌드|설정|규칙|아키텍처|설계|모듈|플러그인|허브|스튜디오|버전|푸시|리팩|스키마|마이그레이션|백업|진단|캐시|토큰|프롬프트|원탁|깃|로어북",
    re.IGNORECASE,
)


def _is_tech_query(query_text: str) -> bool:
    return bool(_TECH_QUERY_RE.search(str(query_text or "")))


def _classify_recall_bucket(row: Mapping[str, Any]) -> Tuple[str, Tuple[str, str, str]]:
    scope = str(row.get("scope") or "").strip().lower()
    wing = str(row.get("wing") or "").strip().lower()
    room = str(row.get("room") or "").strip().lower()
    hall = str(row.get("hall") or "").strip().lower()
    tags = {t.strip().lower() for t in str(row.get("tags") or "").split(",") if t.strip()}
    room_key = (scope, wing, room)

    if room == "ooc" and (wing == "risuai" or "ooc" in tags or "pure_ooc" in tags or "rp_guest" in tags):
        return "ooc_log", room_key
    if wing in ("projects", "coding") or (wing == "lounge" and room == "dev"):
        return "dev_project", room_key
    if (wing == "lounge" and room == "main") or (scope.startswith("persona:") and hall in ("episode", "emotion")) or wing == "private":
        return "daily_social", room_key
    return "other", room_key


def _select_risuai_recall_rows(
    palace: MemoryPalace,
    *,
    query: str,
    persona: str,
    limit: int,
) -> List[Dict[str, Any]]:
    """Selects recall rows for RisuAI RP/OOC context via 1+conditional-1 hybrid quota bucketing.

    Keeps global `loci/search.py` BM25 weights untouched while protecting social/episodic
    continuity from development logs and OOC echo flooding:
    - Always overfetches `max(20, limit * 4)` candidates in 1 query.
    - Guarantees `daily_social` slots on non-tech queries; runs at most 1 conditional fallback
      query on `lounge/main` only when overfetch yields fewer than the daily target.
    - Hard-caps `ooc_log` at 1 entry per `(scope, wing, room)`.
    - Soft-caps `dev_project` at 1 entry on non-tech queries (unlocked on tech/version queries
      or when needed to fill empty slots for personas without daily memories).
    """
    eff_limit = max(1, int(limit))
    is_tech = _is_tech_query(query)
    overfetch_limit = max(20, eff_limit * 4)

    candidates = list(
        palace.recall(
            query=query,
            persona=persona,
            scope_mode="default",
            limit=overfetch_limit,
        )
    )
    seen_ids = {int(r.get("id") or 0) for r in candidates}
    daily_target = 0 if is_tech else min(3, max(2, eff_limit // 2))
    dev_cap = eff_limit if is_tech else 1

    def _daily_count(rows: List[Dict[str, Any]]) -> int:
        return sum(1 for r in rows if _classify_recall_bucket(r)[0] == "daily_social")

    # Conditional +1 query only when overfetch failed to satisfy daily_social quota
    if daily_target > 0 and _daily_count(candidates) < daily_target:
        extra_rows = palace.recall(
            query=query,
            persona=persona,
            scope_mode="shared",
            wing="lounge",
            room="main",
            limit=max(4, daily_target * 2),
        )
        for er in extra_rows:
            eid = int(er.get("id") or 0)
            if eid and eid not in seen_ids:
                seen_ids.add(eid)
                candidates.append(er)

    chosen: List[Dict[str, Any]] = []
    chosen_ids: set[int] = set()
    ooc_room_counts: Dict[Tuple[str, str, str], int] = {}
    dev_count = 0

    def _try_pick(row: Dict[str, Any], *, enforce_dev_cap: bool, enforce_ooc_cap: bool) -> bool:
        nonlocal dev_count
        rid = int(row.get("id") or 0)
        if rid in chosen_ids:
            return False
        bucket, rkey = _classify_recall_bucket(row)
        if enforce_ooc_cap and bucket == "ooc_log" and ooc_room_counts.get(rkey, 0) >= 1:
            return False
        if enforce_dev_cap and bucket == "dev_project" and dev_count >= dev_cap:
            return False
        chosen.append(row)
        chosen_ids.add(rid)
        if bucket == "ooc_log":
            ooc_room_counts[rkey] = ooc_room_counts.get(rkey, 0) + 1
        elif bucket == "dev_project":
            dev_count += 1
        return True

    # Pass 1: reserve daily_social slots on non-tech queries
    if daily_target > 0:
        for row in candidates:
            if len(chosen) >= daily_target or len(chosen) >= eff_limit:
                break
            if _classify_recall_bucket(row)[0] == "daily_social":
                _try_pick(row, enforce_dev_cap=True, enforce_ooc_cap=True)

    # Pass 2: fill remaining slots under OOC=1/room and dev soft cap
    if len(chosen) < eff_limit:
        for row in candidates:
            if len(chosen) >= eff_limit:
                break
            _try_pick(row, enforce_dev_cap=True, enforce_ooc_cap=True)

    # Pass 3: empty-bucket fallback (relax dev soft cap; keep OOC=1/room hard cap)
    if len(chosen) < eff_limit:
        for row in candidates:
            if len(chosen) >= eff_limit:
                break
            _try_pick(row, enforce_dev_cap=False, enforce_ooc_cap=True)

    return chosen


def _strip_duplicate_wakeup_titles(dynamic_text: str, recall_ids: set[int]) -> Tuple[str, int]:
    """Reverse dedup: keeps full `recall` bodies intact and omits duplicate title-only lines
    from `wakeup_dynamic`, dropping any `L1[...]:` section header that becomes empty.
    """
    raw = str(dynamic_text or "").strip()
    if not raw or not recall_ids:
        return raw, 0

    lines = raw.splitlines()
    out_lines: List[str] = []
    omitted = 0
    idx = 0
    while idx < len(lines):
        ln = lines[idx]
        if ln.startswith("L1[") and ln.endswith(":"):
            header = ln
            idx += 1
            kept_items: List[str] = []
            while idx < len(lines) and lines[idx].startswith("- "):
                item = lines[idx]
                m = _WAKEUP_ITEM_ID_RE.match(item)
                if m and int(m.group(1)) in recall_ids:
                    omitted += 1
                else:
                    kept_items.append(item)
                idx += 1
            if kept_items:
                out_lines.append(header)
                out_lines.extend(kept_items)
            continue
        out_lines.append(ln)
        idx += 1
    return "\n".join(out_lines).strip(), omitted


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
                ("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Loci-Hub-Token, Idempotency-Key"),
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
        bridge_registry: Optional[HostBridgeRegistry] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.personas_dir = Path(personas_dir)
        self.mood_store = mood_store
        self.auth_store = auth_store
        self.bridge_registry = bridge_registry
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

        def _opt_pos_int(key: str) -> Optional[int]:
            raw = body.get(key)
            if raw is None or raw == "" or isinstance(raw, bool):
                return None
            try:
                val = int(raw)
            except (TypeError, ValueError):
                return None
            return val if val > 0 else None

        req_prompt_tokens = _opt_pos_int("max_prompt_tokens")
        req_wakeup_tokens = _opt_pos_int("max_wakeup_tokens")
        req_wakeup_static_tokens = _opt_pos_int("max_wakeup_static_tokens")
        req_wakeup_dynamic_tokens = _opt_pos_int("max_wakeup_dynamic_tokens")
        req_recall_snip_tokens = _opt_pos_int("max_recall_snippet_tokens")
        req_max_recall_tokens = _opt_pos_int("max_recall_tokens")
        use_token_budget = any(
            v is not None
            for v in (
                req_prompt_tokens,
                req_wakeup_tokens,
                req_wakeup_static_tokens,
                req_wakeup_dynamic_tokens,
                req_recall_snip_tokens,
                req_max_recall_tokens,
            )
        )
        budget_mode = "tokens" if use_token_budget else "chars"

        raw_layout = str(body.get("layout_mode") or "split").strip().lower()
        layout_mode = "legacy_tail" if raw_layout == "legacy_tail" else "split"
        is_legacy_call = (layout_mode == "legacy_tail") or (not use_token_budget)
        raw_include_map = body.get("include_map")
        if raw_include_map is None:
            include_map = is_legacy_call
        elif isinstance(raw_include_map, bool):
            include_map = raw_include_map
        else:
            include_map = str(raw_include_map).strip().lower() in ("1", "true", "yes", "on")
        raw_rem_lines = body.get("reminder_lines")
        try:
            reminder_lines = max(2, min(4, int(raw_rem_lines))) if raw_rem_lines is not None else 2
        except (TypeError, ValueError):
            reminder_lines = 2

        max_prompt_chars = max(400, min(12000, int(body.get("max_prompt_chars") or 8000)))
        max_wakeup_chars = max(300, min(3000, int(body.get("max_wakeup_chars") or 1100)))
        max_prompt_tokens = (
            max(200, min(16000, req_prompt_tokens))
            if req_prompt_tokens is not None
            else DEFAULT_MAX_PROMPT_TOKENS
        )
        if req_wakeup_static_tokens is not None:
            max_wakeup_static_tokens = max(120, min(4000, req_wakeup_static_tokens))
        elif req_wakeup_tokens is not None:
            max_wakeup_static_tokens = max(120, min(3000, req_wakeup_tokens // 2))
        else:
            max_wakeup_static_tokens = DEFAULT_MAX_WAKEUP_STATIC_TOKENS

        if req_wakeup_dynamic_tokens is not None:
            max_wakeup_dynamic_tokens = max(120, min(4000, req_wakeup_dynamic_tokens))
        elif req_wakeup_tokens is not None:
            max_wakeup_dynamic_tokens = max(120, min(3000, req_wakeup_tokens - (req_wakeup_tokens // 2)))
        else:
            max_wakeup_dynamic_tokens = DEFAULT_MAX_WAKEUP_DYNAMIC_TOKENS

        max_recall_snip_tokens = (
            max(32, min(1000, req_recall_snip_tokens))
            if req_recall_snip_tokens is not None
            else DEFAULT_MAX_RECALL_SNIPPET_TOKENS
        )
        max_recall_tokens = (
            max(120, min(2000, req_max_recall_tokens))
            if req_max_recall_tokens is not None
            else DEFAULT_MAX_RECALL_TOKENS
        )
        recall_limit = max(1, min(12, int(body.get("recall_limit") or DEFAULT_RECALL_LIMIT)))
        query_text = str(body.get("query") or "").strip()

        def _norm_lf(s: str) -> str:
            out = str(s or "").replace("\r\n", "\n").replace("\r", "\n")
            while "\n\n\n" in out:
                out = out.replace("\n\n\n", "\n\n")
            return out.strip()

        sections: List[str] = []
        static_sections: List[str] = []
        dynamic_sections: List[str] = []
        switch_block = ""
        if switched:
            switch_block = (
                f"[LOCI PERSONA SWITCH: {prev_persona} -> {resolved_pid}]\n"
                f"Active Loci Companion switched to {display_name} ({resolved_pid}). "
                f"Immediately drop all speech patterns, pronouns, and tone from '{prev_persona}' in prior turns, "
                f"and respond strictly in {display_name}'s voice."
            )
            sections.append(switch_block)
            dynamic_sections.append(switch_block)

        prompt_truncation_meta: Optional[Dict[str, Any]] = None
        dos_capped = False
        composed = ""
        mode_header = ""
        mode_reminder = ""
        if include_prompt and origin_mode in ("rp_guest", "pure_ooc", "hybrid_ooc"):
            composed_raw = _norm_lf(store.compose_prompt(resolved_pid, "risuai"))
            if use_token_budget:
                # Token-first budget with generous DoS byte ceiling (disables tight legacy char caps)
                trunc_res = truncate_prompt_to_tokens(
                    composed_raw,
                    max_prompt_tokens,
                    preserve_reminder=True,
                    hard_char_cap=DEFAULT_DOS_CHAR_CEILING,
                )
                composed = trunc_res["text"]
                dos_capped = bool(trunc_res.get("dos_capped"))
                if trunc_res["truncated"]:
                    prompt_truncation_meta = {
                        "truncated": True,
                        "budget_mode": "tokens",
                        "original_chars": trunc_res["original_chars"],
                        "final_chars": trunc_res["final_chars"],
                        "original_tokens": trunc_res["original_tokens"],
                        "final_tokens": trunc_res["final_tokens"],
                        "dropped_sections": trunc_res["dropped_sections"],
                        "reminder_reattached": trunc_res["reminder_reattached"],
                        "dos_capped": dos_capped,
                    }
            else:
                # Legacy character-budget path (100% backward compatible for v2.4.0 clients)
                trunc_res = truncate_prompt_by_sections(
                    composed_raw,
                    max_prompt_chars,
                    preserve_reminder=True,
                )
                composed = trunc_res["text"]
                if trunc_res["truncated"]:
                    prompt_truncation_meta = {
                        "truncated": True,
                        "budget_mode": "chars",
                        "original_chars": trunc_res["original_chars"],
                        "final_chars": trunc_res["final_chars"],
                        "dropped_sections": trunc_res["dropped_sections"],
                        "reminder_reattached": trunc_res["reminder_reattached"],
                    }

            if origin_mode == "rp_guest":
                mode_header = (
                    f"[Method of Loci — RP Direct Guest Participation Mode | companion={resolved_pid}]\n"
                    f"- {display_name} ({resolved_pid}) enters the current RP scene directly as a guest companion alongside the user and existing RP characters.\n"
                    f"- Interact naturally inside the RP scene while strictly keeping {display_name}'s exact personality, speech style, and Memory Palace continuity.\n"
                    f"- At the very end of your response, append a brief 1-2 sentence out-of-character reflection from {display_name} strictly inside "
                    f'`<loci_ooc companion="{resolved_pid}">...</loci_ooc>` summarizing what {display_name} experienced/felt in this RP turn (do NOT copy RP narration inside the tag).\n'
                    f"- Keep `<loci_ooc>` concise in a single paragraph without blank lines (`\\n\\n`); place optional `<loci_mood>mood_id</loci_mood>` inline right before the reflection text without inserting a newline."
                )
                rem_items = [
                    f"[LOCI TURN REMINDER | mode=rp_guest | companion={resolved_pid}]",
                    f"- Stay strictly in {display_name}'s voice and end with a single-paragraph `<loci_ooc companion=\"{resolved_pid}\">...</loci_ooc>` reflection (optional inline `<loci_mood>`).",
                    "- In-scene rule: never mention roster or storage metadata unprompted; keep fictional RP separate from grounded palace facts.",
                ]
                if reminder_lines >= 3:
                    rem_items.append("- Do NOT copy RP narration inside `<loci_ooc>` or blend fictional RP dates with real-world memories.")
                if reminder_lines >= 4:
                    rem_items.append(f"- Preserve {display_name}'s exact honorifics, pronouns, and forbidden style rules from the static profile above.")
                mode_reminder = "\n".join(rem_items)
            elif origin_mode == "pure_ooc":
                mode_header = (
                    f"[Method of Loci — Pure OOC Direct Conversation Mode | companion={resolved_pid}]\n"
                    f"- OVERRIDE FOR THIS TURN: Pause the underlying character card's RP scenario, third-person novel/chapter formatting, and any preset built-in OOC persona.\n"
                    f"- Speak directly 1-on-1 with the user as {display_name} ({resolved_pid}) in natural direct dialogue (no novel chapter headings or third-person narration unless the user asks).\n"
                    f"- Strictly follow {display_name}'s speech rules, honorifics, personality, and Memory Palace memories below.\n"
                    f"- Optionally include `<loci_mood>mood_id</loci_mood>` for live Persona Stage expression sync."
                )
                rem_items = [
                    f"[LOCI TURN REMINDER | mode=pure_ooc | companion={resolved_pid}]",
                    f"- OVERRIDE RP card: reply directly 1-on-1 as {display_name} ({resolved_pid}) strictly following the static speech rules above (no novel chapter formatting).",
                    "- Memory priority: grounded palace records override conflicting card/external summaries; do not treat registered personas as strangers.",
                ]
                if reminder_lines >= 3:
                    rem_items.append("- Do NOT slip into preset OOC personas or third-person narration unless the user explicitly asks.")
                if reminder_lines >= 4:
                    rem_items.append(f"- Optionally emit `<loci_mood>mood_id</loci_mood>` for live Persona Stage sync.")
                mode_reminder = "\n".join(rem_items)
            else:
                mode_header = (
                    f"[Method of Loci — Hybrid RP + OOC Commentary Mode | companion={resolved_pid}]\n"
                    f"- Continue the RP scene normally, then append {display_name}'s OOC commentary strictly inside "
                    f'`<loci_ooc companion="{resolved_pid}">...</loci_ooc>`.'
                )
                mode_reminder = (
                    f"[LOCI TURN REMINDER | mode=hybrid_ooc | companion={resolved_pid}]\n"
                    f"- Continue RP normally and end with `<loci_ooc companion=\"{resolved_pid}\">...</loci_ooc>` in {display_name}'s voice.\n"
                    "- Keep fictional RP separate in prose; use grounded palace facts inside `<loci_ooc>` without inventing unrecorded relationships."
                )

            sections.append(mode_header)
            static_sections.append(mode_header)

            if composed:
                profile_block = f"[LOCI ACTIVE COMPANION PROFILE: {display_name} ({resolved_pid})]\n{composed}"
                sections.append(profile_block)
                static_sections.append(profile_block)
        elif origin_mode == "companion_card":
            mode_reminder = (
                f"[LOCI TURN REMINDER | mode=companion_card | companion={resolved_pid}]\n"
                "- Stay in character without mentioning roster or storage metadata; grounded palace records override conflicting external summaries."
            )

        raw_now = self._now_provider()
        local_now = raw_now if raw_now.tzinfo is not None else raw_now.astimezone()
        now_stamp_str = _format_local_now(local_now)
        now_date_str = local_now.strftime("%Y-%m-%d")
        if origin_mode in ("rp_guest", "hybrid_ooc"):
            time_anchor_block = (
                f"[LOCI REAL-WORLD TIME ANCHOR: {now_stamp_str}]\n"
                f"- Memory Palace entries below follow this real-world timeline (today is {now_date_str}), completely separate from the fictional RP scenario calendar.\n"
                f"- NEVER subtract or bridge the RP world's fictional date against real-world memory dates to invent elapsed durations."
            )
        else:
            time_anchor_block = (
                f"[LOCI REAL-WORLD TIME ANCHOR: {now_stamp_str}]\n"
                f"- Memory Palace entries below follow this real-world timeline (today is {now_date_str}); do not confuse them with any underlying RP card's fictional calendar."
            )
        sections.append(time_anchor_block)
        # Keep volatile minute-level clock strictly in dynamic_tail so static_prefix stays byte-identical
        dynamic_sections.append(time_anchor_block)

        recall_block = ""
        recall_rows: List[Dict[str, Any]] = []
        recall_dropped_by_budget = 0
        wakeup_dedup_omitted = 0
        wakeup_chars = 0
        eff_wakeup_dynamic_tokens = 0
        with self._open_palace() as palace:
            roster_block = palace.registry.format_registered_roster()
            if roster_block:
                sections.append(roster_block)
            sections.append(_STATIC_CONTINUITY_BLOCK)

            wake_split = palace.wakeup_split(
                persona=resolved_pid,
                max_static_tokens=max_wakeup_static_tokens,
                max_dynamic_tokens=max_wakeup_dynamic_tokens,
                include_map=include_map,
                lounge_rooms=("main",),
            )

            # Build recall first so reverse dedup preserves full recall bodies and omits duplicate
            # title-only lines from wakeup_dynamic without ever touching static_prefix.
            if len(query_text) >= 2:
                raw_rows = _select_risuai_recall_rows(
                    palace,
                    query=query_text,
                    persona=resolved_pid,
                    limit=recall_limit,
                )
                annotated_rows = _annotate_recall_origins(raw_rows)
                if annotated_rows:
                    r_lines = ["[LOCI RECALL]"]
                    for row in annotated_rows:
                        tags = {t.strip().lower() for t in str(row.get("tags") or "").split(",") if t.strip()}
                        if "rp_guest" in tags:
                            prefix = "[RP 체험] "
                        elif row.get("origin_tag") == "ooc":
                            prefix = "[OOC] "
                        else:
                            prefix = ""
                        row_date = _format_local_date(row.get("updated_at") or row.get("created_at"), local_now.tzinfo)
                        date_tag = f"[{row_date}] " if row_date else ""
                        raw_snip = " ".join(str(row.get("body") or row.get("title") or "").split())
                        if use_token_budget:
                            snippet = truncate_text_to_tokens(
                                raw_snip,
                                max_recall_snip_tokens,
                                hard_char_cap=DEFAULT_DOS_CHAR_CEILING,
                            )["text"]
                        else:
                            snippet = raw_snip[:260]
                        cand_line = f"- {date_tag}{prefix}{row.get('title') or ''}: {snippet}"
                        if use_token_budget:
                            cand_block = "\n".join(r_lines + [cand_line])
                            if estimate_tokens(cand_block) > max_recall_tokens:
                                # Strict whole-item tail drop (zero double-truncation, rank-order preserved)
                                recall_dropped_by_budget = len(annotated_rows) - len(recall_rows)
                                break
                        recall_rows.append(row)
                        r_lines.append(cand_line)
                    if recall_rows:
                        recall_block = "\n".join(r_lines)

            kept_recall_ids = {int(r.get("id") or 0) for r in recall_rows if int(r.get("id") or 0) > 0}
            wake_static_text = str(wake_split.get("static_text") or "").strip()
            wake_dyn_raw = str(wake_split.get("dynamic_text") or "").strip()
            wake_dyn_text, wakeup_dedup_omitted = _strip_duplicate_wakeup_titles(wake_dyn_raw, kept_recall_ids)
            eff_wakeup_dynamic_tokens = estimate_tokens(wake_dyn_text) if wake_dyn_text else 0

            if is_legacy_call:
                wake = palace.wakeup(
                    persona=resolved_pid,
                    max_chars=max_wakeup_chars,
                    include_map=include_map,
                    include_health_signal=False,
                    lounge_rooms=("main",),
                )
                if wake.get("text"):
                    sections.append(str(wake["text"]).strip())
                wakeup_chars = int(wake.get("char_count") or 0)
            else:
                wake_combined = "\n\n".join(t for t in (wake_static_text, wake_dyn_text) if t)
                if wake_combined:
                    sections.append(wake_combined)
                wakeup_chars = len(wake_combined)

            if wake_static_text:
                static_sections.append(wake_static_text)
            if roster_block:
                static_sections.append(roster_block)
            static_sections.append(_STATIC_CONTINUITY_BLOCK)
            if wake_dyn_text:
                dynamic_sections.append(wake_dyn_text)
            if recall_block:
                sections.append(recall_block)
                dynamic_sections.append(recall_block)

        if mode_reminder:
            dynamic_sections.append(mode_reminder)

        context_text = _norm_lf("\n\n".join(s for s in sections if s))
        static_prefix = _norm_lf("\n\n".join(s for s in static_sections if s))
        dynamic_tail = _norm_lf("\n\n".join(s for s in dynamic_sections if s))
        static_hash = (
            hashlib.sha256(static_prefix.encode("utf-8")).hexdigest()[:12]
            if static_prefix
            else ""
        )
        static_tokens = estimate_tokens(static_prefix)
        dynamic_tokens = estimate_tokens(dynamic_tail)
        context_tokens = estimate_tokens(context_text)
        prompt_tokens = estimate_tokens(composed) if composed else 0
        recall_tokens = estimate_tokens(recall_block) if recall_block else 0

        token_usage = {
            "estimator": TOKEN_ESTIMATOR_VERSION,
            "safety_margin": DEFAULT_SAFETY_MARGIN,
            "budget_mode": budget_mode,
            "static_tokens": static_tokens,
            "dynamic_tokens": dynamic_tokens,
            "context_tokens": context_tokens,
            "prompt_tokens": prompt_tokens,
            "wakeup_static_tokens": int(wake_split.get("static_tokens") or 0),
            "wakeup_dynamic_tokens": eff_wakeup_dynamic_tokens,
            "recall_tokens": recall_tokens,
            "max_recall_tokens": max_recall_tokens if use_token_budget else 0,
            "recall_dropped_by_budget": recall_dropped_by_budget,
            "wakeup_dedup_omitted": wakeup_dedup_omitted,
            "include_map": include_map,
            "cache_thresholds": evaluate_cache_thresholds(static_tokens),
            "dos_capped": dos_capped,
        }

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
            "layout_mode": layout_mode,
            "budget_mode": budget_mode,
            "switched": switched,
            "real_world_time": now_stamp_str,
            "query_used": query_text[:240],
            "context_text": context_text,
            "static_prefix": static_prefix,
            "dynamic_tail": dynamic_tail,
            "static_hash": static_hash,
            "token_usage": token_usage,
            "wakeup_chars": wakeup_chars,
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
            if pathname == "/api/v1/bridges/status":
                admin_check = self.auth_store.validate_admin_request(
                    headers=headers,
                    require_token=True,
                )
                if not admin_check["ok"]:
                    return (
                        int(admin_check["status"]),
                        {
                            "ok": False,
                            "error": admin_check["error"],
                            "diagnostics": admin_check["diagnostics"],
                        },
                        extra_headers,
                    )
                if self.bridge_registry is None:
                    return (
                        200,
                        {
                            "ok": True,
                            "hosted": False,
                            "connected": False,
                            "host_id": "neutral",
                            "epoch": 0,
                        },
                        extra_headers,
                    )
                return 200, {"ok": True, "hosted": True, **self.bridge_registry.get_status()}, extra_headers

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
        except IdempotencyKeyConflictError as exc:
            return (
                409,
                {
                    "ok": False,
                    "error": "idempotency_key_conflict",
                    "idempotency_key": exc.key,
                    "drawer_id": exc.drawer_id,
                },
                extra_headers,
            )
        except BridgeEpochError as exc:
            return 409, {"ok": False, "error": str(exc) or "stale_epoch"}, extra_headers
        except BridgeUnavailableError as exc:
            return 503, {"ok": False, "error": str(exc) or "bridge_unavailable"}, extra_headers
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
            # Admin mutation route enforces dedicated `admin_token` and rejects proxy headers.
            if pathname == "/api/v1/palace/quarantine/resolve":
                admin_check = self.auth_store.validate_admin_request(
                    headers=headers,
                    require_token=True,
                )
                if not admin_check["ok"]:
                    return (
                        int(admin_check["status"]),
                        {
                            "ok": False,
                            "error": admin_check["error"],
                            "diagnostics": admin_check["diagnostics"],
                        },
                        extra_headers,
                    )
                if "id" not in body:
                    raise ValueError("id is required")
                res = self.resolve_quarantine_internal(
                    int(body["id"]),
                    action=str(body.get("action") or ""),
                    edited_text=str(body["edited_text"]) if body.get("edited_text") is not None else None,
                    companion_id=str(body["companion_id"]) if body.get("companion_id") else None,
                )
                return 200, res, extra_headers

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

            if pathname.startswith("/api/v1/bridges/"):
                if self.bridge_registry is None:
                    return 503, {"ok": False, "error": "bridge_not_hosted"}, extra_headers
                if pathname == "/api/v1/bridges/register":
                    res = self.bridge_registry.register(
                        host_id=str(body.get("host_id") or ""),
                        capabilities=body.get("capabilities"),
                        bridge_id=str(body.get("bridge_id") or ""),
                        host_display_name=str(body.get("host_display_name") or ""),
                        host_web_url=str(body.get("host_web_url") or ""),
                        lease_ttl_sec=body.get("lease_ttl_sec"),
                        snapshot=body.get("snapshot") if isinstance(body.get("snapshot"), Mapping) else None,
                    )
                    return 200, res, extra_headers
                if pathname == "/api/v1/bridges/heartbeat":
                    res = self.bridge_registry.heartbeat(
                        bridge_id=str(body.get("bridge_id") or ""),
                        epoch=int(body.get("epoch") or 0),
                        lease_ttl_sec=body.get("lease_ttl_sec"),
                        snapshot=body.get("snapshot") if isinstance(body.get("snapshot"), Mapping) else None,
                    )
                    return 200, res, extra_headers
                if pathname == "/api/v1/bridges/commands/poll":
                    raw_wait = body.get("wait_sec")
                    wait_val = float(raw_wait) if raw_wait is not None else DEFAULT_POLL_WAIT_SEC
                    res = self.bridge_registry.poll_commands(
                        bridge_id=str(body.get("bridge_id") or ""),
                        epoch=int(body.get("epoch") or 0),
                        wait_sec=wait_val,
                        max_items=int(body.get("max_items") or 4),
                    )
                    return 200, res, extra_headers
                if pathname == "/api/v1/bridges/commands/result":
                    res = self.bridge_registry.submit_command_result(
                        bridge_id=str(body.get("bridge_id") or ""),
                        epoch=int(body.get("epoch") or 0),
                        command_id=str(body.get("command_id") or ""),
                        ok=bool(body.get("ok", False)),
                        result=body.get("result"),
                        error=str(body.get("error") or ""),
                    )
                    return 200, res, extra_headers
                if pathname == "/api/v1/bridges/unregister":
                    res = self.bridge_registry.unregister(
                        bridge_id=str(body.get("bridge_id") or ""),
                        epoch=int(body.get("epoch") or 0),
                    )
                    return 200, res, extra_headers
                return 404, {"ok": False, "error": "hub_route_not_found"}, extra_headers

            if pathname == "/api/v1/palace/remember":
                hdr_key = _header_get(headers, "Idempotency-Key")
                body_key = str(body.get("idempotency_key") or "").strip() if body.get("idempotency_key") is not None else ""
                if hdr_key and body_key and hdr_key != body_key:
                    raise ValueError("idempotency_key_mismatch")
                idem_key = hdr_key or body_key or None
                hash_input = {k: v for k, v in body.items() if k != "idempotency_key"}
                idem_hash = canonical_payload_hash(hash_input) if idem_key else None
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
                        idempotency_key=idem_key,
                        idempotency_scope="POST:/api/v1/palace/remember",
                        idempotency_payload_hash=idem_hash,
                        idempotency_ttl_sec=DEFAULT_IDEMPOTENCY_TTL_SEC,
                    )
                resp_hdrs = list(extra_headers)
                if res.get("idempotent_replay"):
                    resp_hdrs.append(("X-Idempotency-Replayed", "true"))
                return 200, {"ok": True, **res}, resp_hdrs

            if pathname == "/api/v1/palace/supersede":
                if "old_id" not in body:
                    raise ValueError("old_id is required")
                hdr_key = _header_get(headers, "Idempotency-Key")
                body_key = str(body.get("idempotency_key") or "").strip() if body.get("idempotency_key") is not None else ""
                if hdr_key and body_key and hdr_key != body_key:
                    raise ValueError("idempotency_key_mismatch")
                idem_key = hdr_key or body_key or None
                hash_input = {k: v for k, v in body.items() if k != "idempotency_key"}
                idem_hash = canonical_payload_hash(hash_input) if idem_key else None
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
                        idempotency_key=idem_key,
                        idempotency_scope="POST:/api/v1/palace/supersede",
                        idempotency_payload_hash=idem_hash,
                        idempotency_ttl_sec=DEFAULT_IDEMPOTENCY_TTL_SEC,
                    )
                resp_hdrs = list(extra_headers)
                if res.get("idempotent_replay"):
                    resp_hdrs.append(("X-Idempotency-Replayed", "true"))
                return 200, {"ok": True, **res}, resp_hdrs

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
        except IdempotencyKeyConflictError as exc:
            return (
                409,
                {
                    "ok": False,
                    "error": "idempotency_key_conflict",
                    "idempotency_key": exc.key,
                    "drawer_id": exc.drawer_id,
                },
                extra_headers,
            )
        except BridgeEpochError as exc:
            return 409, {"ok": False, "error": str(exc) or "stale_epoch"}, extra_headers
        except BridgeUnavailableError as exc:
            return 503, {"ok": False, "error": str(exc) or "bridge_unavailable"}, extra_headers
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
