"""Unified v1 Sync Ledger, OOC Segment Extractor, and Quarantine Pipeline.

Guarantees zero memory loss and zero RP contamination for external app sync (PocketRisu/RisuAI):
- Delayed N-1 commit paired with turn-creation-time mode stamps (`staged_turns`).
- Pre-display NFC-normalized raw text hashing (`pre_display_raw_hash`) used as a version field
  so in-place edits trigger `supersede` instead of duplicate memories.
- Chained `lineage_hash` (`parent_raw_hash` + turn metadata) prevents duplicate commits when
  chats are cloned or forked under a new `chat_id`.
- Fail-closed companion scope routing: only verified CCv3 `extensions.loci.companion_id` cards
  and verified Module OOC turns write into `persona:<id>`; malformed/missing hybrid OOC tags
  route to `ooc_quarantine` (excluded from recall until approved).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .palace import MemoryPalace
from .registry import slugify_persona_id
from .storage import compress_text, decompress_text, now_iso

VALID_ORIGIN_MODES = ("companion_card", "pure_ooc", "rp_guest", "hybrid_ooc", "rp_only")

_FENCE_BLOCK_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_INLINE_CODE_RE = re.compile(r"``(?:[^`\n]|`(?!`))+``|`[^`\n]+`")
_MOOD_TAG_STRIP_RE = re.compile(r"<loci[_-]mood>\s*[a-zA-Z0-9_-]{1,48}\s*</loci[_-]mood>\s*", re.IGNORECASE)
_OOC_TAG_TOKEN_RE = re.compile(
    r"<(?P<close>/)?loci[_-]ooc(?P<attrs>(?:\s+[^<>]*)?)\s*>",
    re.IGNORECASE,
)
_ATTR_COMPANION_RE = re.compile(
    r"""(?:companion|persona)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)


def normalize_raw_text(text: Any) -> str:
    """Normalizes pre-display raw text to NFC with Unix newlines before hashing."""
    s = str(text or "")
    s = unicodedata.normalize("NFC", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return s.strip()


def compute_raw_hash(text: Any) -> str:
    return hashlib.sha256(normalize_raw_text(text).encode("utf-8")).hexdigest()


def _normalize_origin_mode(raw: Any) -> str:
    val = str(raw or "rp_only").strip().lower()
    aliases = {
        "direct": "companion_card",
        "companion": "companion_card",
        "companion_card": "companion_card",
        "ooc_pure": "pure_ooc",
        "pure_ooc": "pure_ooc",
        "ooc": "pure_ooc",
        "rp_guest": "rp_guest",
        "guest": "rp_guest",
        "rp_join": "rp_guest",
        "rp_participate": "rp_guest",
        "rp_with_ooc": "hybrid_ooc",
        "hybrid_ooc": "hybrid_ooc",
        "hybrid": "hybrid_ooc",
        "rp": "rp_only",
        "rp_only": "rp_only",
    }
    return aliases.get(val, "rp_only")


def compute_identity_key(
    *,
    source_app: str,
    chat_id: str,
    msg_uid: str = "",
    turn_index: int = 0,
    speaker_char_id: str = "",
    origin_mode: str = "rp_only",
    ooc_companion_id: str = "",
    segment_index: int = 0,
) -> str:
    """Stable per-turn-segment identity key (excludes raw hash so edits supersede in place)."""
    eff_msg = str(msg_uid or "").strip() or f"turn:{int(turn_index)}"
    payload = [
        str(source_app or "").strip().lower(),
        str(chat_id or "").strip(),
        eff_msg,
        str(speaker_char_id or "").strip(),
        _normalize_origin_mode(origin_mode),
        str(ooc_companion_id or "").strip().lower(),
        int(segment_index),
    ]
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def compute_lineage_hash(
    *,
    source_app: str,
    parent_raw_hash: str = "",
    speaker_char_id: str = "",
    pre_display_raw_hash: str = "",
    origin_mode: str = "rp_only",
    ooc_companion_id: str = "",
    segment_index: int = 0,
) -> str:
    """Merkle-style ancestor hash used to dedupe cloned/forked chats across different `chat_id`s."""
    payload = [
        str(source_app or "").strip().lower(),
        str(parent_raw_hash or "").strip().lower(),
        str(speaker_char_id or "").strip(),
        str(pre_display_raw_hash or "").strip().lower(),
        _normalize_origin_mode(origin_mode),
        str(ooc_companion_id or "").strip().lower(),
        int(segment_index),
    ]
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _in_ranges(pos: int, ranges: Sequence[Tuple[int, int]]) -> bool:
    for start, end in ranges:
        if start <= pos < end:
            return True
    return False


def _extract_companion_attr(attrs: str) -> str:
    m = _ATTR_COMPANION_RE.search(str(attrs or ""))
    if not m:
        return ""
    val = m.group(1) or m.group(2) or m.group(3) or ""
    return slugify_persona_id(val)


def _find_code_ranges(
    text: str,
) -> Tuple[List[Tuple[int, int]], List[Tuple[int, int]], List[Tuple[int, int]]]:
    fence_ranges = [(m.start(), m.end()) for m in _FENCE_BLOCK_RE.finditer(text)]
    inline_ranges = [
        (m.start(), m.end())
        for m in _INLINE_CODE_RE.finditer(text)
        if not _in_ranges(m.start(), fence_ranges)
    ]
    return fence_ranges, inline_ranges, fence_ranges + inline_ranges


def strip_mood_tags(text: Any) -> str:
    """Strips live `<loci_mood>...</loci_mood>` tags outside code fences and inline backticks.

    Preserves tag mentions inside Markdown code blocks/inline code while cleanly removing live
    mood control tags from saved memory titles and bodies without altering raw hashing inputs.
    """
    s = str(text or "")
    if not s or "<" not in s:
        return s.strip()
    _, _, code_ranges = _find_code_ranges(s)

    def _replace(match: re.Match[str]) -> str:
        start, end = match.start(), match.end()
        if _in_ranges(start, code_ranges):
            return match.group(0)
        matched = match.group(0)
        had_trailing_ws = bool(matched) and matched[-1].isspace()
        prev_char = s[start - 1] if start > 0 else ""
        next_char = s[end] if end < len(s) else ""
        if had_trailing_ws and prev_char and not prev_char.isspace() and next_char and not next_char.isspace():
            return " "
        return ""

    return _MOOD_TAG_STRIP_RE.sub(_replace, s).strip()


_INJECTED_MEMORY_BLOCK_RE = re.compile(
    r"<loci:memory(?::(?:static|dynamic))?\b[^>]*>[\s\S]*?</loci:memory(?::(?:static|dynamic))?\s*>",
    re.IGNORECASE,
)


def strip_injected_memory_echo(text: Any) -> str:
    """Prevents self-amplifying recall echo loops by stripping echoed injected memory blocks.

    Operates strictly outside Markdown code fences/inline code on saved body text (never alters
    `pre_display_raw_hash` inputs so idempotency and reroll supersession stay untouched).
    """
    s = str(text or "")
    if not s:
        return ""
    has_tag = "<loci:memory" in s.lower()
    has_hdr = ("[LOCI RECALL]" in s) or ("[REGISTERED PERSONAS (" in s) or ("[LOCI MEMORY CONTINUITY]" in s)
    if not has_tag and not has_hdr:
        return s.strip()

    _, _, code_ranges = _find_code_ranges(s)
    if has_tag:
        s = _INJECTED_MEMORY_BLOCK_RE.sub(
            lambda m: m.group(0) if _in_ranges(m.start(), code_ranges) else "",
            s,
        )

    if has_hdr:
        # Drop echoed metadata blocks outside code fences strictly for bullet/roster lines
        _, _, code_ranges = _find_code_ranges(s)
        kept: List[str] = []
        skip_mode = ""  # "", "bullets", "roster"
        roster_lines_left = 0
        offset = 0
        for line in s.splitlines(keepends=True):
            line_no_nl = line.rstrip("\r\n")
            stripped_ln = line_no_nl.strip()
            in_code = _in_ranges(offset, code_ranges)
            offset += len(line)
            if not in_code:
                if stripped_ln == "[LOCI RECALL]" or stripped_ln == "[LOCI MEMORY CONTINUITY]":
                    skip_mode = "bullets"
                    continue
                if re.match(r"^\[REGISTERED PERSONAS \(total=\d+\)\]$", stripped_ln):
                    skip_mode = "roster"
                    roster_lines_left = 2
                    continue
            if skip_mode == "bullets":
                if not stripped_ln:
                    skip_mode = ""
                    continue
                if stripped_ln.startswith("- "):
                    continue
                # Normal prose resumed without blank line; stop skipping and keep this line
                skip_mode = ""
            elif skip_mode == "roster":
                if not stripped_ln or roster_lines_left <= 0:
                    skip_mode = ""
                    if not stripped_ln:
                        continue
                else:
                    if roster_lines_left == 1 and not stripped_ln.startswith("Distinct palace entries;"):
                        skip_mode = ""
                    else:
                        roster_lines_left -= 1
                        continue
            kept.append(line)
        s = "".join(kept)
    return s.strip()


def extract_ooc_segments(
    raw_text: str,
    *,
    expected_companion_id: str,
) -> Dict[str, Any]:
    """Strictly extracts `<loci_ooc companion="...">...</loci_ooc>` segments from pre-display text.

    Ignores mentions inside fenced code blocks (``` / ~~~) and inline backtick spans (`...`)
    so casual tag references never trigger false `nested_tag` quarantines. Quarantines any
    unsafe structure (code-only tag, real nested tags, unclosed tag, unmatched close tag, or
    missing/mismatched companion attribute) to keep RP contamination at 0%.
    """
    text = normalize_raw_text(raw_text)
    expected = slugify_persona_id(expected_companion_id)
    fence_ranges, _, code_ranges = _find_code_ranges(text)

    all_tokens = list(_OOC_TAG_TOKEN_RE.finditer(text))
    if not all_tokens:
        return {"status": "missing", "reason": "missing_open_tag", "segments": []}

    live_tokens = [tok for tok in all_tokens if not _in_ranges(tok.start(), code_ranges)]
    if not live_tokens:
        in_fence = any(_in_ranges(tok.start(), fence_ranges) for tok in all_tokens)
        return {
            "status": "quarantine",
            "reason": "inside_code_fence" if in_fence else "inside_inline_code",
            "segments": [],
        }

    segments: List[str] = []
    open_tok: Optional[re.Match[str]] = None

    for tok in live_tokens:
        is_close = bool(tok.group("close"))
        if not is_close:
            if open_tok is not None:
                return {"status": "quarantine", "reason": "nested_tag", "segments": []}
            open_tok = tok
        else:
            if open_tok is None:
                return {"status": "quarantine", "reason": "unmatched_close_tag", "segments": []}
            declared = _extract_companion_attr(open_tok.group("attrs") or "")
            if not declared or (expected and declared != expected):
                return {
                    "status": "quarantine",
                    "reason": "companion_mismatch",
                    "declared_companion": declared,
                    "segments": [],
                }
            inner = text[open_tok.end() : tok.start()].strip()
            if inner:
                segments.append(inner)
            open_tok = None

    if open_tok is not None:
        return {"status": "quarantine", "reason": "unclosed_tag", "segments": []}

    if not segments:
        return {"status": "quarantine", "reason": "empty_ooc_block", "segments": []}

    return {"status": "ok", "reason": "", "segments": segments}


_LEADING_REASONING_BLOCK_RE = re.compile(
    r"^\s*<(think|thought|thinking)\b[^>]*>[\s\S]*?</\1\s*>\s*",
    re.IGNORECASE,
)
_CODE_FENCE_LINE_RE = re.compile(r"^\s*(?:```+|~~~+)[^\n]*$")
_MARKDOWN_RULE_LINE_RE = re.compile(
    r"^\s*(?:[-*_=\u2500-\u2503]{3,}|(?:\|\s*:?-{2,}:?\s*)+\|?|:?-{2,}:?(?:\s*\|\s*:?-{2,}:?)+)\s*$"
)
_WRAPPER_TAG_ONLY_RE = re.compile(
    r"^\s*</?(?:ooc|response|answer|output|result|reply|think|thought|thinking)\b[^>]*>\s*$",
    re.IGNORECASE,
)
_WRAPPER_TAG_EDGE_RE = re.compile(
    r"^\s*<(ooc|response|answer|output|result|reply)\b[^>]*>([\s\S]*?)</\1\s*>\s*$",
    re.IGNORECASE,
)
_BOILERPLATE_ONLY_LABELS = (
    r"응답|답변|출력|response|output|answer|reply|result|assistant|ooc|回答|応答|返答|出力"
)
_BOILERPLATE_PREFIX_LABELS = (
    r"응답|답변|response|output|answer|reply|assistant|ooc|回答|応答|返答"
)
_BOILERPLATE_ONLY_LINE_RE = re.compile(
    rf"^\s*(?:#{{1,6}}\s*)?(?:{_BOILERPLATE_ONLY_LABELS})\s*[:：\-—]*\s*$",
    re.IGNORECASE,
)
_BOILERPLATE_COLON_PREFIX_RE = re.compile(
    rf"^\s*(?:#{{1,6}}\s*)?(?:{_BOILERPLATE_PREFIX_LABELS})\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE,
)
_EMPTY_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s*$")
_MAX_TITLE_SKIP_LINES = 12
_MIN_TITLE_BODY_BUDGET = 12


def _make_memory_title(prefix: str, body: str, max_len: int = 72) -> str:
    """Extracts a clean deterministic memory title via a 3-stage sanitization pipeline.

    Stage 1: Strip leading mood tags, closed `<think>/<thought>/<thinking>` reasoning blocks,
             code-fence delimiter lines, markdown/table horizontal rules, and standalone XML wrapper tags.
    Stage 2: Skip standalone multilingual boilerplate headers (e.g. `# 응답`, `### Response`) up to a
             bounded line cap, and unwrap colon-prefixed boilerplate labels (`# 응답: 내용` -> `내용`)
             while preserving meaningful short words (`결론`, `원인`) and topical headers (`# 응답 속도 개선`).
    Stage 3: Produce a deterministic fallback (`기록 <hash6>` or `대화 기록`) when nothing remains, and cap
             excessively long prefixes so `max_len` still preserves meaningful body characters.
    Plain non-boilerplate bodies produce byte-for-byte identical titles to the legacy implementation.
    """
    cleaned = strip_mood_tags(body)
    work = cleaned
    for _ in range(4):
        stripped = _LEADING_REASONING_BLOCK_RE.sub("", work, count=1)
        if stripped == work:
            break
        work = stripped

    first_line = ""
    skipped = 0
    for line in work.splitlines():
        cand = line.strip()
        if not cand:
            continue
        for _ in range(2):
            unwrapped = _WRAPPER_TAG_EDGE_RE.match(cand)
            if not unwrapped:
                break
            cand = unwrapped.group(2).strip()
        if not cand:
            if skipped >= _MAX_TITLE_SKIP_LINES:
                break
            skipped += 1
            continue

        is_structural_skip = (
            _CODE_FENCE_LINE_RE.match(cand) is not None
            or _MARKDOWN_RULE_LINE_RE.match(cand) is not None
            or _WRAPPER_TAG_ONLY_RE.match(cand) is not None
            or _EMPTY_MD_HEADING_RE.match(cand) is not None
            or _BOILERPLATE_ONLY_LINE_RE.match(cand) is not None
        )
        if is_structural_skip:
            if skipped >= _MAX_TITLE_SKIP_LINES:
                break
            skipped += 1
            continue

        colon_match = _BOILERPLATE_COLON_PREFIX_RE.match(cand)
        if colon_match:
            tail = colon_match.group(1).strip()
            if tail:
                first_line = tail
                break
            if skipped >= _MAX_TITLE_SKIP_LINES:
                break
            skipped += 1
            continue

        first_line = cand
        break

    if not first_line:
        if cleaned.strip():
            short_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:6]
            first_line = f"기록 {short_hash}"
        else:
            first_line = "대화 기록"

    eff_max_len = max(1, int(max_len))
    eff_prefix = str(prefix or "").strip()
    if eff_prefix:
        if eff_max_len >= _MIN_TITLE_BODY_BUDGET + 4:
            max_prefix = eff_max_len - (_MIN_TITLE_BODY_BUDGET + 2)
            if len(eff_prefix) > max_prefix:
                eff_prefix = eff_prefix[: max(1, max_prefix - 1)].rstrip() + "…"
        raw = f"{eff_prefix}: {first_line}"
    else:
        raw = first_line
    if len(raw) <= eff_max_len:
        return raw
    return raw[: max(1, eff_max_len - 1)].rstrip() + "…"


class SyncLedgerService:
    """Idempotent external-app turn staging, commit, supersede, delete, and quarantine service."""

    def __init__(self, palace: MemoryPalace) -> None:
        self.palace = palace

    def _resolve_registered_companion(self, raw_id: Any) -> str:
        cand = str(raw_id or "").strip()
        if not cand:
            return ""
        # Fail-closed: accept only companions actually registered in PersonaRegistry
        try:
            resolved = self.palace.registry.resolve_persona_id(cand)
            registered = self.palace.registry.list_personas()
        except Exception:
            return ""
        if resolved and resolved != "shared" and resolved in registered:
            return resolved
        return ""

    def stage_turn(
        self,
        *,
        source_app: str,
        chat_id: str,
        turn_index: int,
        origin_mode: str,
        msg_uid: str = "",
        ooc_companion_id: str = "",
        speaker_char_id: str = "",
        card_companion_id: str = "",
        parent_raw_hash: str = "",
    ) -> Dict[str, Any]:
        """Persists turn-creation-time mode stamp so mid-turn toggle flips cannot contaminate scope."""
        app = str(source_app or "risuai").strip().lower() or "risuai"
        cid = str(chat_id or "").strip()
        if not cid:
            raise ValueError("chat_id is required")
        tidx = max(0, int(turn_index))
        mode = _normalize_origin_mode(origin_mode)
        ooc_cid = self._resolve_registered_companion(ooc_companion_id)
        card_cid = self._resolve_registered_companion(card_companion_id)
        ts = now_iso()

        with self.palace.storage.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO staged_turns(
                  source_app, chat_id, turn_index, msg_uid, origin_mode,
                  ooc_companion_id, speaker_char_id, card_companion_id, parent_raw_hash, staged_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_app, chat_id, turn_index) DO UPDATE SET
                  msg_uid = excluded.msg_uid,
                  origin_mode = excluded.origin_mode,
                  ooc_companion_id = excluded.ooc_companion_id,
                  speaker_char_id = excluded.speaker_char_id,
                  card_companion_id = excluded.card_companion_id,
                  parent_raw_hash = excluded.parent_raw_hash,
                  staged_at = excluded.staged_at
                """,
                (
                    app,
                    cid,
                    tidx,
                    str(msg_uid or "").strip(),
                    mode,
                    ooc_cid,
                    str(speaker_char_id or "").strip(),
                    card_cid,
                    str(parent_raw_hash or "").strip().lower(),
                    ts,
                ),
            )
        return {
            "ok": True,
            "source_app": app,
            "chat_id": cid,
            "turn_index": tidx,
            "origin_mode": mode,
            "ooc_companion_id": ooc_cid,
            "card_companion_id": card_cid,
            "staged_at": ts,
        }

    def get_staged_turn(self, source_app: str, chat_id: str, turn_index: int) -> Optional[Dict[str, Any]]:
        row = self.palace.storage.conn.execute(
            """
            SELECT source_app, chat_id, turn_index, msg_uid, origin_mode,
                   ooc_companion_id, speaker_char_id, card_companion_id, parent_raw_hash, staged_at
            FROM staged_turns
            WHERE source_app = ? AND chat_id = ? AND turn_index = ?
            """,
            (str(source_app or "").strip().lower(), str(chat_id or "").strip(), max(0, int(turn_index))),
        ).fetchone()
        return dict(row) if row else None

    def _enqueue_quarantine(
        self,
        *,
        source_app: str,
        chat_id: str,
        turn_index: int,
        msg_uid: str,
        speaker_char_id: str,
        ooc_companion_id: str,
        origin_mode: str,
        reason: str,
        raw_text: str,
        raw_hash: str,
    ) -> Tuple[int, bool]:
        """Inserts a quarantined OOC turn atomically if not already pending with the same raw hash."""
        with self.palace.storage._write_lock:
            existing = self.palace.storage.conn.execute(
                """
                SELECT id FROM ooc_quarantine
                WHERE source_app = ? AND chat_id = ? AND turn_index = ? AND raw_hash = ? AND status = 'pending'
                LIMIT 1
                """,
                (source_app, chat_id, turn_index, raw_hash),
            ).fetchone()
            if existing:
                return int(existing["id"]), False

            blob, raw_bytes = compress_text(raw_text)
            ts = now_iso()
            with self.palace.storage.write_tx() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO ooc_quarantine(
                      source_app, chat_id, turn_index, msg_uid, speaker_char_id,
                      ooc_companion_id, origin_mode, reason, raw_hash,
                      raw_text_compressed, raw_bytes, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        source_app,
                        chat_id,
                        turn_index,
                        msg_uid,
                        speaker_char_id,
                        ooc_companion_id,
                        origin_mode,
                        reason,
                        raw_hash,
                        blob,
                        raw_bytes,
                        ts,
                        ts,
                    ),
                )
                qid = int(cur.lastrowid)
            return qid, True

    def _discard_pending_quarantine_for_turn(self, *, source_app: str, chat_id: str, turn_index: int) -> int:
        """Discards stale pending quarantine items for the same turn once a valid reroll/edit commits cleanly."""
        ts = now_iso()
        with self.palace.storage._write_lock:
            with self.palace.storage.write_tx() as conn:
                cur = conn.execute(
                    """
                    UPDATE ooc_quarantine
                    SET status = 'discarded', updated_at = ?
                    WHERE source_app = ? AND chat_id = ? AND turn_index = ? AND status = 'pending'
                    """,
                    (ts, source_app, chat_id, turn_index),
                )
                return int(cur.rowcount or 0)

    def _commit_segment(
        self,
        *,
        source_app: str,
        chat_id: str,
        msg_uid: str,
        turn_index: int,
        speaker_char_id: str,
        origin_mode: str,
        ooc_companion_id: str,
        segment_index: int,
        pre_display_raw_hash: str,
        parent_raw_hash: str,
        target_scope: str,
        wing: str,
        room: str,
        title: str,
        body: str,
        tags: str,
        author: str,
        parse_status: str,
    ) -> Dict[str, Any]:
        ident = compute_identity_key(
            source_app=source_app,
            chat_id=chat_id,
            msg_uid=msg_uid,
            turn_index=turn_index,
            speaker_char_id=speaker_char_id,
            origin_mode=origin_mode,
            ooc_companion_id=ooc_companion_id,
            segment_index=segment_index,
        )
        lineage = compute_lineage_hash(
            source_app=source_app,
            parent_raw_hash=parent_raw_hash,
            speaker_char_id=speaker_char_id,
            pre_display_raw_hash=pre_display_raw_hash,
            origin_mode=origin_mode,
            ooc_companion_id=ooc_companion_id,
            segment_index=segment_index,
        )

        # Serialize check + drawer write + ledger insert across threads in this process
        # to eliminate duplicate-drawer races under multi-tab or rapid swipe/reroll bursts.
        with self.palace.storage._write_lock:
            # 1. Existing identity -> noop if unchanged hash, supersede if edited
            existing = self.palace.storage.conn.execute(
                """
                SELECT id, pre_display_raw_hash, drawer_id, parse_status
                FROM sync_ledger WHERE identity_key = ?
                """,
                (ident,),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["pre_display_raw_hash"]) == pre_display_raw_hash
                    and str(existing["parse_status"]) != "deleted"
                ):
                    return {
                        "action": "noop",
                        "segment_index": segment_index,
                        "identity_key": ident,
                        "lineage_hash": lineage,
                        "drawer_id": existing["drawer_id"],
                        "scope": target_scope,
                        "wing": wing,
                        "room": room,
                    }
                # Content changed (edited turn) -> supersede existing drawer in place
                old_drawer_id = existing["drawer_id"]
                if old_drawer_id is not None:
                    sup = self.palace.supersede(
                        old_id=int(old_drawer_id),
                        persona=ooc_companion_id if target_scope.startswith("persona:") else None,
                        title=title,
                        body=body,
                        tags=tags,
                        author=author,
                        source_app=source_app,
                        allow_cross_scope=target_scope.startswith("app:"),
                    )
                    new_drawer_id = int(sup["new_id"])
                else:
                    created = self.palace.remember(
                        scope=target_scope,
                        wing=wing,
                        room=room,
                        hall="episode",
                        title=title,
                        body=body,
                        author=author,
                        source_app=source_app,
                        tags=tags,
                        importance=3,
                        dedupe=False,
                    )
                    new_drawer_id = int(created["id"])

                ts = now_iso()
                with self.palace.storage.write_tx() as conn:
                    conn.execute(
                        """
                        UPDATE sync_ledger
                        SET pre_display_raw_hash = ?, parent_raw_hash = ?, lineage_hash = ?,
                            parse_status = ?, drawer_id = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (pre_display_raw_hash, parent_raw_hash, lineage, parse_status, new_drawer_id, ts, int(existing["id"])),
                    )
                return {
                    "action": "superseded",
                    "segment_index": segment_index,
                    "identity_key": ident,
                    "lineage_hash": lineage,
                    "old_drawer_id": old_drawer_id,
                    "drawer_id": new_drawer_id,
                    "scope": target_scope,
                    "wing": wing,
                    "room": room,
                }

            # 1.5. Same-slot reroll with regenerated msg_uid -> supersede in place instead of duplicating
            if parent_raw_hash:
                slot_existing = self.palace.storage.conn.execute(
                    """
                    SELECT id, msg_uid, pre_display_raw_hash, drawer_id, parse_status
                    FROM sync_ledger
                    WHERE source_app = ? AND chat_id = ? AND turn_index = ?
                      AND speaker_char_id = ? AND origin_mode = ?
                      AND ooc_companion_id = ? AND segment_index = ?
                      AND parent_raw_hash = ? AND parse_status != 'deleted'
                    ORDER BY updated_at DESC, id DESC
                    LIMIT 1
                    """,
                    (
                        source_app,
                        chat_id,
                        turn_index,
                        speaker_char_id,
                        origin_mode,
                        ooc_companion_id,
                        segment_index,
                        parent_raw_hash,
                    ),
                ).fetchone()
                if slot_existing is not None:
                    if str(slot_existing["pre_display_raw_hash"]) == pre_display_raw_hash:
                        return {
                            "action": "noop",
                            "segment_index": segment_index,
                            "identity_key": ident,
                            "lineage_hash": lineage,
                            "drawer_id": slot_existing["drawer_id"],
                            "scope": target_scope,
                            "wing": wing,
                            "room": room,
                        }
                    old_drawer_id = slot_existing["drawer_id"]
                    if old_drawer_id is not None:
                        sup = self.palace.supersede(
                            old_id=int(old_drawer_id),
                            persona=ooc_companion_id if target_scope.startswith("persona:") else None,
                            title=title,
                            body=body,
                            tags=tags,
                            author=author,
                            source_app=source_app,
                            allow_cross_scope=target_scope.startswith("app:"),
                        )
                        new_drawer_id = int(sup["new_id"])
                    else:
                        created = self.palace.remember(
                            scope=target_scope,
                            wing=wing,
                            room=room,
                            hall="episode",
                            title=title,
                            body=body,
                            author=author,
                            source_app=source_app,
                            tags=tags,
                            importance=3,
                            dedupe=False,
                        )
                        new_drawer_id = int(created["id"])

                    ts = now_iso()
                    with self.palace.storage.write_tx() as conn:
                        conn.execute(
                            """
                            UPDATE sync_ledger
                            SET msg_uid = ?, identity_key = ?, pre_display_raw_hash = ?,
                                parent_raw_hash = ?, lineage_hash = ?, parse_status = ?,
                                drawer_id = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                msg_uid,
                                ident,
                                pre_display_raw_hash,
                                parent_raw_hash,
                                lineage,
                                parse_status,
                                new_drawer_id,
                                ts,
                                int(slot_existing["id"]),
                            ),
                        )
                    return {
                        "action": "superseded",
                        "segment_index": segment_index,
                        "identity_key": ident,
                        "lineage_hash": lineage,
                        "old_drawer_id": old_drawer_id,
                        "drawer_id": new_drawer_id,
                        "scope": target_scope,
                        "wing": wing,
                        "room": room,
                    }

            # 2. New identity but matching ancestor lineage_hash -> cloned/forked chat dedupe
            dup_lineage = self.palace.storage.conn.execute(
                """
                SELECT id, chat_id, drawer_id
                FROM sync_ledger
                WHERE source_app = ? AND lineage_hash = ? AND parse_status IN ('ok', 'fallback_full')
                LIMIT 1
                """,
                (source_app, lineage),
            ).fetchone()
            if dup_lineage is not None:
                return {
                    "action": "deduped_lineage",
                    "segment_index": segment_index,
                    "identity_key": ident,
                    "lineage_hash": lineage,
                    "drawer_id": dup_lineage["drawer_id"],
                    "origin_chat_id": dup_lineage["chat_id"],
                    "scope": target_scope,
                    "wing": wing,
                    "room": room,
                }

            # 3. Fresh commit into Memory Palace + sync_ledger (with cross-process race cleanup)
            created = self.palace.remember(
                scope=target_scope,
                wing=wing,
                room=room,
                hall="episode",
                title=title,
                body=body,
                author=author,
                source_app=source_app,
                tags=tags,
                importance=3,
                dedupe=False,
            )
            drawer_id = int(created["id"])
            ts = now_iso()
            try:
                with self.palace.storage.write_tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO sync_ledger(
                          source_app, chat_id, msg_uid, turn_index, speaker_char_id,
                          origin_mode, ooc_companion_id, segment_index, identity_key,
                          pre_display_raw_hash, parent_raw_hash, lineage_hash,
                          target_scope, wing, room, parse_status, drawer_id,
                          created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            source_app,
                            chat_id,
                            msg_uid,
                            turn_index,
                            speaker_char_id,
                            origin_mode,
                            ooc_companion_id,
                            segment_index,
                            ident,
                            pre_display_raw_hash,
                            parent_raw_hash,
                            lineage,
                            target_scope,
                            wing,
                            room,
                            parse_status,
                            drawer_id,
                            ts,
                            ts,
                        ),
                    )
            except sqlite3.IntegrityError:
                # Another OS process won the race for the exact same identity_key: delete orphan drawer & converge
                self.palace.archive(drawer_id, hard_delete=True, allow_cross_scope=True)
                winner = self.palace.storage.conn.execute(
                    "SELECT drawer_id FROM sync_ledger WHERE identity_key = ?",
                    (ident,),
                ).fetchone()
                return {
                    "action": "noop",
                    "segment_index": segment_index,
                    "identity_key": ident,
                    "lineage_hash": lineage,
                    "drawer_id": winner["drawer_id"] if winner else None,
                    "scope": target_scope,
                    "wing": wing,
                    "room": room,
                }
            return {
                "action": "committed",
                "segment_index": segment_index,
                "identity_key": ident,
                "lineage_hash": lineage,
                "drawer_id": drawer_id,
                "scope": target_scope,
                "wing": wing,
                "room": room,
                "parse_status": parse_status,
            }

    def commit_turn(
        self,
        *,
        source_app: str = "risuai",
        chat_id: str,
        turn_index: int,
        raw_text: str,
        msg_uid: str = "",
        speaker_char_id: str = "",
        origin_mode: Optional[str] = None,
        ooc_companion_id: str = "",
        card_companion_id: str = "",
        parent_raw_hash: str = "",
        user_input_text: str = "",
        author: str = "",
        store_rp_scope: bool = False,
    ) -> Dict[str, Any]:
        """Commits a finalized N-1 turn with stamp precedence, OOC extraction, and idempotent ledgering."""
        app = str(source_app or "risuai").strip().lower() or "risuai"
        cid = str(chat_id or "").strip()
        if not cid:
            raise ValueError("chat_id is required")
        tidx = max(0, int(turn_index))
        clean_raw = normalize_raw_text(raw_text)
        if not clean_raw:
            return {"ok": True, "action": "skipped_empty", "items": []}

        # 1. Turn-creation-time stamp takes strict precedence over current UI toggle state
        staged = self.get_staged_turn(app, cid, tidx)
        if staged is not None:
            eff_mode = _normalize_origin_mode(staged["origin_mode"])
            eff_ooc_cid = self._resolve_registered_companion(staged["ooc_companion_id"])
            eff_card_cid = self._resolve_registered_companion(staged["card_companion_id"])
            eff_speaker = str(staged["speaker_char_id"] or speaker_char_id or "").strip()
            eff_parent_hash = str(staged["parent_raw_hash"] or parent_raw_hash or "").strip().lower()
            eff_msg_uid = str(msg_uid or staged["msg_uid"] or "").strip()
            used_stamp = True
        else:
            eff_mode = _normalize_origin_mode(origin_mode)
            eff_ooc_cid = self._resolve_registered_companion(ooc_companion_id)
            eff_card_cid = self._resolve_registered_companion(card_companion_id)
            eff_speaker = str(speaker_char_id or "").strip()
            eff_parent_hash = str(parent_raw_hash or "").strip().lower()
            eff_msg_uid = str(msg_uid or "").strip()
            used_stamp = False

        raw_hash = compute_raw_hash(clean_raw)
        clean_user = normalize_raw_text(user_input_text)

        # 2. Official Loci Companion Card (verified via CCv3 extensions.loci.companion_id)
        if eff_card_cid and eff_mode == "companion_card":
            clean_body_text = strip_injected_memory_echo(strip_mood_tags(clean_raw)) or ""
            body = (
                f"User: {clean_user}\n{eff_card_cid}: {clean_body_text}"
                if (clean_user and clean_body_text)
                else (f"User: {clean_user}" if clean_user else clean_body_text)
            )
            item = self._commit_segment(
                source_app=app,
                chat_id=cid,
                msg_uid=eff_msg_uid,
                turn_index=tidx,
                speaker_char_id=eff_speaker or eff_card_cid,
                origin_mode="companion_card",
                ooc_companion_id=eff_card_cid,
                segment_index=0,
                pre_display_raw_hash=raw_hash,
                parent_raw_hash=eff_parent_hash,
                target_scope=f"persona:{eff_card_cid}",
                wing=app,
                room="direct",
                title=_make_memory_title(f"{app.upper()} 대화", clean_raw),
                body=body,
                tags=f"{app},direct,companion_card,chat:{cid[:24]}",
                author=author or eff_card_cid,
                parse_status="ok",
            )
            return {
                "ok": True,
                "action": item["action"],
                "used_stamp": used_stamp,
                "origin_mode": "companion_card",
                "items": [item],
            }

        # 3. Module Pure OOC Turn -> 100% captured (tags if present, else fallback_full).
        #    RP contamination risk is 0% in pure_ooc, so only an explicit live-tag
        #    `companion_mismatch` outside code fences/inline backticks is quarantined;
        #    syntax/meta mentions (`inside_inline_code`, `inside_code_fence`, `unclosed_tag`, etc.)
        #    fall back cleanly to full-turn capture with a lightweight bypass metadata tag.
        if eff_mode == "pure_ooc" and eff_ooc_cid:
            parsed = extract_ooc_segments(clean_raw, expected_companion_id=eff_ooc_cid)
            declared_comp = str(parsed.get("declared_companion") or "").strip()
            is_explicit_target_mismatch = (
                parsed["status"] == "quarantine"
                and parsed.get("reason") == "companion_mismatch"
                and bool(declared_comp)
                and declared_comp != eff_ooc_cid
            )
            if is_explicit_target_mismatch:
                qid, created_q = self._enqueue_quarantine(
                    source_app=app,
                    chat_id=cid,
                    turn_index=tidx,
                    msg_uid=eff_msg_uid,
                    speaker_char_id=eff_speaker,
                    ooc_companion_id=eff_ooc_cid,
                    origin_mode="pure_ooc",
                    reason=parsed["reason"],
                    raw_text=clean_raw,
                    raw_hash=raw_hash,
                )
                return {
                    "ok": True,
                    "action": "quarantined" if created_q else "noop",
                    "used_stamp": used_stamp,
                    "origin_mode": "pure_ooc",
                    "quarantine_id": qid,
                    "reason": parsed["reason"],
                    "items": [],
                }

            bypass_reason = str(parsed.get("reason") or "") if parsed["status"] == "quarantine" else ""
            segs = parsed["segments"] if parsed["status"] == "ok" else [clean_raw]
            pstatus = "ok" if parsed["status"] == "ok" else "fallback_full"
            tag_parts = ["ooc", app, "pure_ooc"]
            if bypass_reason:
                tag_parts.append(f"fallback_bypass:{bypass_reason}")
            tag_parts.append(f"chat:{cid[:24]}")
            tag_str = ",".join(tag_parts)
            items = []
            for sidx, seg in enumerate(segs):
                clean_seg = strip_injected_memory_echo(strip_mood_tags(seg))
                if not clean_seg and clean_user and sidx == 0:
                    body = f"[OOC] User: {clean_user}"
                elif clean_user and sidx == 0:
                    body = f"[OOC] User: {clean_user}\n{eff_ooc_cid}: {clean_seg}"
                else:
                    body = f"[OOC] {clean_seg}" if clean_seg else "[OOC]"
                seg_hash = compute_raw_hash(seg) if len(segs) > 1 else raw_hash
                items.append(
                    self._commit_segment(
                        source_app=app,
                        chat_id=cid,
                        msg_uid=eff_msg_uid,
                        turn_index=tidx,
                        speaker_char_id=eff_speaker,
                        origin_mode="pure_ooc",
                        ooc_companion_id=eff_ooc_cid,
                        segment_index=sidx,
                        pre_display_raw_hash=seg_hash,
                        parent_raw_hash=eff_parent_hash,
                        target_scope=f"persona:{eff_ooc_cid}",
                        wing=app,
                        room="ooc",
                        title=_make_memory_title("OOC", seg),
                        body=body,
                        tags=tag_str,
                        author=author or eff_ooc_cid,
                        parse_status=pstatus,
                    )
                )
            self._discard_pending_quarantine_for_turn(source_app=app, chat_id=cid, turn_index=tidx)
            result: Dict[str, Any] = {
                "ok": True,
                "action": items[0]["action"] if items else "noop",
                "used_stamp": used_stamp,
                "origin_mode": "pure_ooc",
                "parse_status": pstatus,
                "items": items,
            }
            if bypass_reason:
                result["fallback_reason"] = bypass_reason
            return result

        # 4. Module RP Guest Participation (`rp_guest`) or legacy Hybrid OOC (`hybrid_ooc`)
        #    Strict `<loci_ooc>` extraction (quarantine on failure -> zero loss, zero RP contamination)
        if eff_mode in ("rp_guest", "hybrid_ooc") and eff_ooc_cid:
            parsed = extract_ooc_segments(clean_raw, expected_companion_id=eff_ooc_cid)
            if parsed["status"] != "ok":
                qid, created_q = self._enqueue_quarantine(
                    source_app=app,
                    chat_id=cid,
                    turn_index=tidx,
                    msg_uid=eff_msg_uid,
                    speaker_char_id=eff_speaker,
                    ooc_companion_id=eff_ooc_cid,
                    origin_mode=eff_mode,
                    reason=parsed["reason"],
                    raw_text=clean_raw,
                    raw_hash=raw_hash,
                )
                return {
                    "ok": True,
                    "action": "quarantined" if created_q else "noop",
                    "used_stamp": used_stamp,
                    "origin_mode": eff_mode,
                    "quarantine_id": qid,
                    "reason": parsed["reason"],
                    "items": [],
                }

            is_rp_guest = eff_mode == "rp_guest"
            title_prefix = "RP 체험" if is_rp_guest else "OOC"
            body_label = "RP 체험" if is_rp_guest else "OOC · RP"
            tag_str = (
                f"ooc,rp_guest,{app},chat:{cid[:24]}"
                if is_rp_guest
                else f"ooc,{app},hybrid_ooc,chat:{cid[:24]}"
            )

            items = []
            for sidx, seg in enumerate(parsed["segments"]):
                clean_seg = strip_injected_memory_echo(strip_mood_tags(seg))
                body = f"[{body_label} chat={cid[:16]} turn={tidx}] {clean_seg}".strip()
                seg_hash = compute_raw_hash(seg)
                items.append(
                    self._commit_segment(
                        source_app=app,
                        chat_id=cid,
                        msg_uid=eff_msg_uid,
                        turn_index=tidx,
                        speaker_char_id=eff_speaker,
                        origin_mode=eff_mode,
                        ooc_companion_id=eff_ooc_cid,
                        segment_index=sidx,
                        pre_display_raw_hash=seg_hash,
                        parent_raw_hash=eff_parent_hash,
                        target_scope=f"persona:{eff_ooc_cid}",
                        wing=app,
                        room="ooc",
                        title=_make_memory_title(title_prefix, seg),
                        body=body,
                        tags=tag_str,
                        author=author or eff_ooc_cid,
                        parse_status="ok",
                    )
                )
            self._discard_pending_quarantine_for_turn(source_app=app, chat_id=cid, turn_index=tidx)
            return {
                "ok": True,
                "action": items[0]["action"] if items else "noop",
                "used_stamp": used_stamp,
                "origin_mode": eff_mode,
                "parse_status": "ok",
                "items": items,
            }

        # 5. Fail-closed RP isolation: NEVER enters `persona:<id>`
        if not store_rp_scope:
            return {
                "ok": True,
                "action": "skipped_rp",
                "used_stamp": used_stamp,
                "origin_mode": "rp_only",
                "items": [],
            }

        char_slug = slugify_persona_id(eff_speaker) or "unknown"
        rp_scope = f"app:{app}/char:{char_slug}"
        clean_rp_body = strip_mood_tags(clean_raw) or clean_raw
        item = self._commit_segment(
            source_app=app,
            chat_id=cid,
            msg_uid=eff_msg_uid,
            turn_index=tidx,
            speaker_char_id=char_slug,
            origin_mode="rp_only",
            ooc_companion_id="",
            segment_index=0,
            pre_display_raw_hash=raw_hash,
            parent_raw_hash=eff_parent_hash,
            target_scope=rp_scope,
            wing="rp",
            room=cid[:40],
            title=_make_memory_title(f"RP {char_slug}", clean_raw),
            body=clean_rp_body,
            tags=f"rp,{app},char:{char_slug}",
            author=author or char_slug,
            parse_status="ok",
        )
        return {
            "ok": True,
            "action": item["action"],
            "used_stamp": used_stamp,
            "origin_mode": "rp_only",
            "items": [item],
        }

    def delete_turn(
        self,
        *,
        source_app: str = "risuai",
        chat_id: str,
        msg_uid: str = "",
        turn_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Archives any committed drawers tied to a deleted turn and marks ledger rows deleted."""
        app = str(source_app or "risuai").strip().lower() or "risuai"
        cid = str(chat_id or "").strip()
        if not cid:
            raise ValueError("chat_id is required")

        if msg_uid:
            rows = self.palace.storage.conn.execute(
                """
                SELECT id, drawer_id FROM sync_ledger
                WHERE source_app = ? AND chat_id = ? AND msg_uid = ? AND parse_status != 'deleted'
                """,
                (app, cid, str(msg_uid).strip()),
            ).fetchall()
        elif turn_index is not None:
            rows = self.palace.storage.conn.execute(
                """
                SELECT id, drawer_id FROM sync_ledger
                WHERE source_app = ? AND chat_id = ? AND turn_index = ? AND parse_status != 'deleted'
                """,
                (app, cid, max(0, int(turn_index))),
            ).fetchall()
        else:
            raise ValueError("msg_uid or turn_index is required")

        archived_ids: List[int] = []
        ts = now_iso()
        for row in rows:
            did = row["drawer_id"]
            if did is not None:
                try:
                    self.palace.archive(int(did), allow_cross_scope=True)
                    archived_ids.append(int(did))
                except Exception:
                    pass
            with self.palace.storage.write_tx() as conn:
                conn.execute(
                    "UPDATE sync_ledger SET parse_status = 'deleted', updated_at = ? WHERE id = ?",
                    (ts, int(row["id"])),
                )
        return {
            "ok": True,
            "deleted_ledger_rows": len(rows),
            "archived_drawer_ids": archived_ids,
        }

    def pending_quarantine_count(self) -> int:
        row = self.palace.storage.conn.execute(
            "SELECT COUNT(*) AS cnt FROM ooc_quarantine WHERE status = 'pending'"
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def list_quarantine(self, *, status: str = "pending", limit: int = 50) -> List[Dict[str, Any]]:
        st = str(status or "pending").strip().lower()
        if st not in ("pending", "approved", "discarded", "all"):
            st = "pending"
        lim = max(1, min(200, int(limit)))
        if st == "all":
            rows = self.palace.storage.conn.execute(
                """
                SELECT id, source_app, chat_id, turn_index, msg_uid, speaker_char_id,
                       ooc_companion_id, origin_mode, reason, raw_hash,
                       raw_text_compressed, raw_bytes, status, approved_drawer_id,
                       created_at, updated_at
                FROM ooc_quarantine
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        else:
            rows = self.palace.storage.conn.execute(
                """
                SELECT id, source_app, chat_id, turn_index, msg_uid, speaker_char_id,
                       ooc_companion_id, origin_mode, reason, raw_hash,
                       raw_text_compressed, raw_bytes, status, approved_drawer_id,
                       created_at, updated_at
                FROM ooc_quarantine
                WHERE status = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (st, lim),
            ).fetchall()

        out: List[Dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "id": int(r["id"]),
                    "source_app": str(r["source_app"]),
                    "chat_id": str(r["chat_id"]),
                    "turn_index": int(r["turn_index"]),
                    "msg_uid": str(r["msg_uid"]),
                    "speaker_char_id": str(r["speaker_char_id"]),
                    "ooc_companion_id": str(r["ooc_companion_id"]),
                    "origin_mode": str(r["origin_mode"]),
                    "reason": str(r["reason"]),
                    "raw_hash": str(r["raw_hash"]),
                    "raw_text": decompress_text(r["raw_text_compressed"]),
                    "raw_bytes": int(r["raw_bytes"]),
                    "status": str(r["status"]),
                    "approved_drawer_id": r["approved_drawer_id"],
                    "created_at": str(r["created_at"]),
                    "updated_at": str(r["updated_at"]),
                }
            )
        return out

    def resolve_quarantine(
        self,
        quarantine_id: int,
        *,
        action: str,
        edited_text: Optional[str] = None,
        companion_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in ("approve", "discard"):
            raise ValueError("action must be 'approve' or 'discard'")

        row = self.palace.storage.conn.execute(
            """
            SELECT id, source_app, chat_id, turn_index, ooc_companion_id,
                   raw_text_compressed, status
            FROM ooc_quarantine WHERE id = ?
            """,
            (int(quarantine_id),),
        ).fetchone()
        if row is None:
            raise ValueError(f"Quarantine item #{quarantine_id} not found")
        if str(row["status"]) != "pending":
            raise ValueError(f"Quarantine item #{quarantine_id} is already {row['status']}")

        ts = now_iso()
        if act == "discard":
            with self.palace.storage.write_tx() as conn:
                conn.execute(
                    "UPDATE ooc_quarantine SET status = 'discarded', updated_at = ? WHERE id = ?",
                    (ts, int(quarantine_id)),
                )
            return {"ok": True, "id": int(quarantine_id), "status": "discarded", "drawer_id": None}

        target_cid = self._resolve_registered_companion(companion_id or row["ooc_companion_id"])
        if not target_cid:
            raise ValueError("A valid registered companion_id is required to approve quarantine item")

        final_text = normalize_raw_text(
            edited_text if edited_text is not None else decompress_text(row["raw_text_compressed"])
        )
        if not final_text:
            raise ValueError("Approved OOC text cannot be empty")

        app = str(row["source_app"] or "risuai")
        cid = str(row["chat_id"] or "")
        tidx = int(row["turn_index"] or 0)
        clean_final_text = strip_mood_tags(final_text) or final_text
        created = self.palace.remember(
            scope=f"persona:{target_cid}",
            wing=app,
            room="ooc",
            hall="episode",
            title=_make_memory_title("OOC 승인", final_text),
            body=f"[OOC · approved chat={cid[:16]} turn={tidx}] {clean_final_text}",
            author=target_cid,
            source_app=app,
            tags=f"ooc,{app},approved_quarantine,chat:{cid[:24]}",
            importance=3,
            dedupe=False,
        )
        drawer_id = int(created["id"])
        with self.palace.storage.write_tx() as conn:
            conn.execute(
                """
                UPDATE ooc_quarantine
                SET status = 'approved', approved_drawer_id = ?, ooc_companion_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (drawer_id, target_cid, ts, int(quarantine_id)),
            )
        return {
            "ok": True,
            "id": int(quarantine_id),
            "status": "approved",
            "companion_id": target_cid,
            "drawer_id": drawer_id,
        }


__all__ = [
    "SyncLedgerService",
    "VALID_ORIGIN_MODES",
    "compute_identity_key",
    "compute_lineage_hash",
    "compute_raw_hash",
    "extract_ooc_segments",
    "normalize_raw_text",
    "strip_mood_tags",
]
