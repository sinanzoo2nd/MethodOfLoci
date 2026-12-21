"""Hybrid Korean/English retrieval engine: FTS5 trigram + LIKE + bounded body fallback."""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .storage import (
    DEFAULT_NONBLOCKING_BUSY_TIMEOUT_MS,
    PalaceStorage,
    _canonical_db_key,
    decompress_text,
    now_iso,
)

DEFAULT_ACCESS_COOLDOWN_SEC = 60.0
DEFAULT_DECAY_BASE_HALF_LIFE_DAYS = 30.0
DEFAULT_DECAY_ACCESS_BOOST_DAYS = 15.0
PROTECTED_PRIVATE_ROOMS = frozenset({"bond", "profile"})
# Observed FTS5 bm25() band ~2.66-13.49: ~90% of optimal spread, >=0.64 margin over like_meta (4.3), O(log N) headroom.
_BM25_SAT_K = 3.0
_ACCESS_COOLDOWN_MAX_ENTRIES = 4096
_ACCESS_COOLDOWN_GUARD = threading.Lock()
_ACCESS_LAST_UPDATED: Dict[Tuple[str, int], float] = {}


def resolve_now_timestamp(now: Optional[Union[float, int, datetime, str]] = None) -> float:
    """Resolves an optional deterministic clock value into UTC epoch seconds."""
    if now is None:
        return datetime.now(timezone.utc).timestamp()
    if isinstance(now, (int, float)):
        return float(now)
    if isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return datetime.fromisoformat(str(now).replace("Z", "+00:00")).timestamp()


def evaluate_decay_protection(row: Mapping[str, Any]) -> Tuple[bool, str]:
    """Hardcoded Phase B decay protection contract.

    Never decays or nominates for archiving:
    - pinned=1 drawers
    - private/bond and private/profile persona-relationship/profile drawers
    (L0 identities reside in the separate `identities` table and are inherently immune.)
    """
    if int(row["pinned"] or 0) == 1:
        return True, "pinned"
    wing = str(row["wing"] or "").strip().lower()
    room = str(row["room"] or "").strip().lower()
    if wing == "private" and room in PROTECTED_PRIVATE_ROOMS:
        return True, f"private_{room}"
    return False, ""


def compute_drawer_vitality(
    row: Mapping[str, Any],
    *,
    now: Optional[Union[float, int, datetime, str]] = None,
) -> Dict[str, Any]:
    """Computes lightweight Ebbinghaus-style vitality using existing v2 drawer columns."""
    now_ts = resolve_now_timestamp(now)
    protected, protection_reason = evaluate_decay_protection(row)

    ts_candidates: List[float] = []
    for key in ("last_accessed_at", "updated_at"):
        raw = row[key] if key in row.keys() else None
        if raw:
            try:
                ts_candidates.append(
                    datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
                )
            except Exception:
                pass
    if not ts_candidates and "created_at" in row.keys() and row["created_at"]:
        try:
            ts_candidates.append(
                datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00")).timestamp()
            )
        except Exception:
            pass
    activity_ts = max(ts_candidates) if ts_candidates else now_ts
    age_days = max(0.0, (now_ts - activity_ts) / 86400.0)
    access_count = max(0, int((row["access_count"] if "access_count" in row.keys() else 0) or 0))
    half_life_days = (
        DEFAULT_DECAY_BASE_HALF_LIFE_DAYS
        + math.log1p(access_count) * DEFAULT_DECAY_ACCESS_BOOST_DAYS
    )
    raw_vitality = 1.0 / (1.0 + age_days / half_life_days)
    effective_vitality = 1.0 if protected else raw_vitality

    return {
        "age_days": round(age_days, 2),
        "access_count": access_count,
        "half_life_days": round(half_life_days, 2),
        "vitality": round(effective_vitality, 4),
        "raw_vitality": round(raw_vitality, 4),
        "protected": protected,
        "protection_reason": protection_reason,
    }


def clear_access_cooldown_cache() -> None:
    """Clears the in-memory recall access-stats cooldown map (useful for tests)."""
    with _ACCESS_COOLDOWN_GUARD:
        _ACCESS_LAST_UPDATED.clear()


def _select_cooldown_due_ids(
    db_path: str,
    row_ids: Sequence[int],
    *,
    now_mono: float,
    cooldown_sec: float,
) -> List[int]:
    if not row_ids:
        return []
    key_prefix = _canonical_db_key(db_path)
    cd = max(0.0, float(cooldown_sec))
    due: List[int] = []
    with _ACCESS_COOLDOWN_GUARD:
        for rid in row_ids:
            last = _ACCESS_LAST_UPDATED.get((key_prefix, int(rid)))
            if last is None or (now_mono - last) >= cd:
                due.append(int(rid))
    return due


def _mark_cooldown_updated(db_path: str, row_ids: Sequence[int], *, now_mono: float) -> None:
    if not row_ids:
        return
    key_prefix = _canonical_db_key(db_path)
    with _ACCESS_COOLDOWN_GUARD:
        if len(_ACCESS_LAST_UPDATED) > _ACCESS_COOLDOWN_MAX_ENTRIES:
            # Drop oldest half to bound memory cleanly
            ordered = sorted(_ACCESS_LAST_UPDATED.items(), key=lambda kv: kv[1])
            for k, _ in ordered[: len(ordered) // 2]:
                _ACCESS_LAST_UPDATED.pop(k, None)
        for rid in row_ids:
            _ACCESS_LAST_UPDATED[(key_prefix, int(rid))] = now_mono


def escape_fts_phrase(token: str) -> str:
    return '"' + str(token).replace('"', '""') + '"'


def tokenize_query(query: str) -> List[str]:
    cleaned = re.sub(r"[\r\n\t]+", " ", str(query or "").strip())
    if not cleaned:
        return []
    seen = set()
    tokens: List[str] = []
    for tok in re.split(r"[\s,;/|]+", cleaned):
        tok = tok.strip("\"'`()[]{}").strip()
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def _bm25_strength(fts_rank: Any) -> float:
    """Maps SQLite FTS5 negative bm25() rank (more negative = better) monotonically into [0.0, 1.0)."""
    if fts_rank is None:
        return 0.0
    try:
        raw = float(fts_rank)
    except (TypeError, ValueError):
        return 0.0
    mag = -raw if (math.isfinite(raw) and raw < 0.0) else 0.0
    return mag / (_BM25_SAT_K + mag)


def trim_text(text: str, max_chars: int) -> str:
    s = str(text or "")
    if not max_chars or max_chars <= 0 or len(s) <= max_chars:
        return s
    return s[: max(0, max_chars - 1)] + "…"


def hybrid_search(
    storage: PalaceStorage,
    *,
    scopes: Sequence[str],
    query: str,
    wing: Optional[str] = None,
    room: Optional[str] = None,
    hall: Optional[str] = None,
    limit: int = 5,
    max_body_chars: int = 280,
    include_superseded: bool = False,
    record_access: bool = True,
    access_cooldown_sec: float = DEFAULT_ACCESS_COOLDOWN_SEC,
    explain: bool = False,
    now: Optional[Union[float, int, datetime, str]] = None,
) -> List[Dict[str, Any]]:
    max_results = max(1, min(50, int(limit or 5)))
    tokens = tokenize_query(query)
    if not tokens:
        return []

    placeholders = ",".join("?" for _ in scopes)
    base_where = [f"d.scope IN ({placeholders})"]
    base_params: List[Any] = list(scopes)
    if not include_superseded:
        base_where.append("d.status = 'active'")
    if wing:
        base_where.append("d.wing = ?")
        base_params.append(str(wing).strip())
    if room:
        base_where.append("d.room = ?")
        base_params.append(str(room).strip())
    if hall:
        base_where.append("d.hall = ?")
        base_params.append(str(hall).strip())

    long_tokens = [t for t in tokens if len(t) >= 3]
    short_tokens = [t for t in tokens if len(t) < 3]

    # id -> (row, text_score, match_source, matched_tokens)
    candidates: Dict[int, Tuple[sqlite3.Row, float, str, List[str]]] = {}

    def add_candidate(
        row: sqlite3.Row,
        score: float,
        match_source: str,
        matched_tokens: List[str],
    ) -> None:
        rid = int(row["id"])
        if rid not in candidates or score > candidates[rid][1]:
            candidates[rid] = (row, score, match_source, matched_tokens)

    # Pass 1: FTS5 trigram/unicode61 match (3+ char tokens, AND first then OR)
    if long_tokens:
        fts_queries = [" AND ".join(escape_fts_phrase(t) for t in long_tokens)]
        if len(long_tokens) > 1:
            fts_queries.append(" OR ".join(escape_fts_phrase(t) for t in long_tokens))
        for qi, match_expr in enumerate(fts_queries):
            try:
                rows = storage.conn.execute(
                    f"""
                    SELECT d.*, bm25(drawers_fts, 4.0, 1.5, 3.0, 1.0, 1.0) AS fts_rank
                    FROM drawers_fts
                    JOIN drawers d ON d.id = drawers_fts.rowid
                    WHERE drawers_fts MATCH ? AND {' AND '.join(base_where)}
                    ORDER BY fts_rank ASC
                    LIMIT ?
                    """,
                    (match_expr, *base_params, max_results * 4),
                ).fetchall()
                source_tag = "fts5_and" if qi == 0 else "fts5_or"
                for r in rows:
                    rank_boost = 4.0 if qi == 0 else 2.0
                    bm25_score = _bm25_strength(r["fts_rank"])
                    if qi == 0:
                        hit_toks = list(long_tokens)
                    else:
                        meta_hay = f"{r['title']} {r['tags']} {r['wing']} {r['room']}".lower()
                        hit_toks = [t for t in long_tokens if t.lower() in meta_hay]
                        if not hit_toks:
                            body_low = decompress_text(r["body_compressed"]).lower()
                            hit_toks = [t for t in long_tokens if t.lower() in body_low]
                    add_candidate(r, rank_boost + bm25_score * 2.0, source_tag, hit_toks or list(long_tokens))
            except sqlite3.OperationalError:
                pass
            if len(candidates) >= max_results and not short_tokens:
                break

    # Pass 2: LIKE metadata match (crucial for 1-2 char Korean nouns like 듄, 수인, 키)
    if short_tokens or len(candidates) < max_results:
        like_conds = [
            "(d.title LIKE ? OR d.tags LIKE ? OR d.wing LIKE ? OR d.room LIKE ?)"
            for _ in tokens
        ]
        like_params: List[Any] = []
        for tok in tokens:
            pat = f"%{tok}%"
            like_params.extend([pat, pat, pat, pat])
        rows = storage.conn.execute(
            f"""
            SELECT d.*
            FROM drawers d
            WHERE {' AND '.join(base_where)} AND ({' OR '.join(like_conds)})
            ORDER BY d.pinned DESC, d.importance DESC, d.updated_at DESC
            LIMIT ?
            """,
            (*base_params, *like_params, max_results * 5),
        ).fetchall()
        for r in rows:
            hay = f"{r['title']} {r['tags']} {r['wing']} {r['room']}".lower()
            hit_toks = [tok for tok in tokens if tok.lower() in hay]
            add_candidate(
                r,
                1.8 + (len(hit_toks) / max(1, len(tokens))) * 2.5,
                "like_meta",
                hit_toks,
            )

    # Pass 3: Bounded body scan fallback for short terms inside compressed bodies
    if len(candidates) < max_results:
        recent_pool = storage.conn.execute(
            f"""
            SELECT d.*
            FROM drawers d
            WHERE {' AND '.join(base_where)}
            ORDER BY d.pinned DESC, d.importance DESC, d.updated_at DESC
            LIMIT 300
            """,
            base_params,
        ).fetchall()
        for r in recent_pool:
            if int(r["id"]) in candidates:
                continue
            body_text = decompress_text(r["body_compressed"])
            hay = f"{r['title']} {body_text} {r['tags']}".lower()
            hit_toks = [tok for tok in tokens if tok.lower() in hay]
            if hit_toks:
                add_candidate(
                    r,
                    0.8 + (len(hit_toks) / len(tokens)) * 1.5,
                    "body_scan",
                    hit_toks,
                )

    now_ts = resolve_now_timestamp(now)
    scored: List[Tuple[sqlite3.Row, float, Dict[str, Any]]] = []
    for row, text_score, match_source, matched_tokens in candidates.values():
        vit = compute_drawer_vitality(row, now=now_ts)
        vitality_bonus = float(vit["vitality"])
        imp_bonus = int(row["importance"] or 3) * 0.35
        pin_bonus = 0.8 if row["pinned"] else 0.0
        total_score = text_score + imp_bonus + vitality_bonus + pin_bonus
        breakdown = {
            "match_source": match_source,
            "matched_tokens": matched_tokens,
            "text_score": round(text_score, 3),
            "importance_bonus": round(imp_bonus, 3),
            "vitality_bonus": round(vitality_bonus, 3),
            "pin_bonus": round(pin_bonus, 3),
            "total_score": round(total_score, 3),
            "age_days": vit["age_days"],
            "access_count": vit["access_count"],
            "half_life_days": vit["half_life_days"],
            "vitality": vit["vitality"],
            "protected": vit["protected"],
            "protection_reason": vit["protection_reason"],
            "superseded": str(row["status"]) == "superseded",
        }
        scored.append((row, total_score, breakdown))

    scored.sort(key=lambda item: item[1], reverse=True)
    top = scored[:max_results]

    results: List[Dict[str, Any]] = []
    for row, score, breakdown in top:
        entry: Dict[str, Any] = {
            "id": int(row["id"]),
            "scope": row["scope"],
            "wing": row["wing"],
            "room": row["room"],
            "hall": row["hall"],
            "author": row["author"],
            "source_app": row["source_app"],
            "title": row["title"],
            "body": trim_text(decompress_text(row["body_compressed"]), max_body_chars),
            "tags": row["tags"],
            "importance": int(row["importance"]),
            "pinned": bool(row["pinned"]),
            "status": row["status"],
            "updated_at": row["updated_at"],
            "score": round(score, 3),
        }
        if explain:
            entry["explain"] = breakdown
        results.append(entry)

    if record_access and top and not storage.read_only:
        now_mono = time.monotonic()
        top_ids = [int(row["id"]) for row, _, _ in top]
        due_ids = _select_cooldown_due_ids(
            storage.db_path,
            top_ids,
            now_mono=now_mono,
            cooldown_sec=access_cooldown_sec,
        )
        if due_ids:
            ts = now_iso()

            def _bump_access(conn: sqlite3.Connection) -> None:
                for rid in due_ids:
                    conn.execute(
                        "UPDATE drawers SET access_count = access_count + 1, last_accessed_at = ? WHERE id = ?",
                        (ts, rid),
                    )

            updated = storage.try_nonblocking_write(
                _bump_access,
                timeout_ms=DEFAULT_NONBLOCKING_BUSY_TIMEOUT_MS,
            )
            if updated:
                _mark_cooldown_updated(storage.db_path, due_ids, now_mono=now_mono)

    return results
