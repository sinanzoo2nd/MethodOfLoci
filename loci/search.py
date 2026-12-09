"""Hybrid Korean/English retrieval engine: FTS5 trigram + LIKE + bounded body fallback."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .storage import PalaceStorage, decompress_text, now_iso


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

    candidates: Dict[int, Tuple[sqlite3.Row, float]] = {}

    def add_candidate(row: sqlite3.Row, score: float) -> None:
        rid = int(row["id"])
        if rid not in candidates or score > candidates[rid][1]:
            candidates[rid] = (row, score)

    # Pass 1: FTS5 trigram match (3+ char tokens, AND first then OR)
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
                for r in rows:
                    rank_boost = 4.0 if qi == 0 else 2.0
                    bm25_score = 1.0 / (1.0 + abs(float(r["fts_rank"] or 0.0)))
                    add_candidate(r, rank_boost + bm25_score * 2.0)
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
            hits = sum(1 for tok in tokens if tok.lower() in hay)
            add_candidate(r, 1.8 + (hits / max(1, len(tokens))) * 2.5)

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
        lower_tokens = [t.lower() for t in tokens]
        for r in recent_pool:
            if int(r["id"]) in candidates:
                continue
            body_text = decompress_text(r["body_compressed"])
            hay = f"{r['title']} {body_text} {r['tags']}".lower()
            hits = sum(1 for tok in lower_tokens if tok in hay)
            if hits > 0:
                add_candidate(r, 0.8 + (hits / len(lower_tokens)) * 1.5)

    now_ts = datetime.now(timezone.utc).timestamp()
    scored: List[Tuple[sqlite3.Row, float]] = []
    for row, text_score in candidates.values():
        try:
            updated_ts = datetime.fromisoformat(
                str(row["updated_at"]).replace("Z", "+00:00")
            ).timestamp()
        except Exception:
            updated_ts = now_ts
        age_days = max(0.0, (now_ts - updated_ts) / 86400.0)
        recency_bonus = 1.0 / (1.0 + age_days / 30.0)
        imp_bonus = int(row["importance"] or 3) * 0.35
        pin_bonus = 0.8 if row["pinned"] else 0.0
        scored.append((row, text_score + imp_bonus + recency_bonus + pin_bonus))

    scored.sort(key=lambda pair: pair[1], reverse=True)
    top = scored[:max_results]

    if top:
        ts = now_iso()
        try:
            with storage.write_tx() as conn:
                for row, _ in top:
                    conn.execute(
                        "UPDATE drawers SET access_count = access_count + 1, last_accessed_at = ? WHERE id = ?",
                        (ts, int(row["id"])),
                    )
        except sqlite3.Error:
            pass

    return [
        {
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
        for row, score in top
    ]
