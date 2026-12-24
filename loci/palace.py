"""High-level Memory Palace domain facade (L0-L3 retrieval, writes, supersession, lounge)."""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .registry import DEFAULT_PERSONAS_DIR, DEFAULT_PERSONAS_PATH, PersonaRegistry, PersonaStore
from .search import (
    compute_drawer_vitality,
    evaluate_decay_protection,
    hybrid_search,
    resolve_now_timestamp,
    trim_text,
)
from .storage import (
    DEFAULT_BACKUP_KEEP,
    DEFAULT_DB_PATH,
    DEFAULT_IDEMPOTENCY_TTL_SEC,
    PalaceStorage,
    backup_sqlite_db,
    canonical_payload_hash,
    check_fts5_integrity,
    compress_text,
    decompress_text,
    now_iso,
)
from .token_budget import (
    TOKEN_ESTIMATOR_VERSION,
    estimate_tokens,
    truncate_text_to_tokens,
)

VALID_HALLS = {"fact", "preference", "decision", "episode", "chat", "emotion", "rule"}
NON_DEDUPE_HALLS = {"chat", "episode", "emotion"}
DEFAULT_SOURCE_APP = "unknown"
DEFAULT_WAKEUP_MAX_CHARS = 2000
DEFAULT_MAX_SHARED_PINNED = 3
DEFAULT_MAX_PRIVATE_PINNED = 3
DEFAULT_MAX_SHARED_STATIC = 6
DEFAULT_MAX_PRIVATE_STATIC = 4
DEFAULT_WAKEUP_MAP_MAX_CHARS = 350
DEFAULT_WAKEUP_PIN_LINE_MAX_CHARS = 100
DEFAULT_UNTAGGED_WARN_THRESHOLD = 20
DEFAULT_STALE_IMP4_DAYS = 90
DEDUPE_MAJOR_CHANGE_RATIO_THRESHOLD = 0.55
IDEMPOTENCY_KEY_MAX_LEN = 128


class IdempotencyKeyConflictError(RuntimeError):
    """Raised when an `Idempotency-Key` is replayed with a different request payload hash."""

    def __init__(
        self,
        *,
        scope_key: str,
        key: str,
        expected_hash: str,
        actual_hash: str,
        drawer_id: Optional[int] = None,
    ) -> None:
        super().__init__("idempotency_key_conflict")
        self.scope_key = scope_key
        self.key = key
        self.expected_hash = expected_hash
        self.actual_hash = actual_hash
        self.drawer_id = drawer_id


def _normalize_idempotency_key(raw: Optional[str]) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if len(val) > IDEMPOTENCY_KEY_MAX_LEN or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val):
        raise ValueError("invalid_idempotency_key")
    return val


def _iso_plus_seconds(iso_ts: str, ttl_sec: int) -> str:
    base = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    exp = base + timedelta(seconds=max(1, int(ttl_sec)))
    return exp.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _lookup_idempotency_record(
    conn: sqlite3.Connection,
    *,
    scope_key: str,
    key: str,
    payload_hash: str,
    now_ts: str,
) -> Optional[Dict[str, Any]]:
    # Prune expired replay keys opportunistically inside the same write transaction.
    # Remember/supersede drawers themselves remain permanently stored in `drawers`.
    conn.execute("DELETE FROM idempotency_keys WHERE expires_at <= ?", (now_ts,))
    row = conn.execute(
        """
        SELECT payload_hash, drawer_id, response_json
        FROM idempotency_keys
        WHERE scope_key = ? AND idempotency_key = ?
        LIMIT 1
        """,
        (scope_key, key),
    ).fetchone()
    if not row:
        return None
    expected_hash = str(row["payload_hash"] or "")
    stored_drawer_id = int(row["drawer_id"]) if row["drawer_id"] is not None else None
    if expected_hash != payload_hash:
        raise IdempotencyKeyConflictError(
            scope_key=scope_key,
            key=key,
            expected_hash=expected_hash,
            actual_hash=payload_hash,
            drawer_id=stored_drawer_id,
        )
    parsed = json.loads(str(row["response_json"] or "{}"))
    if not isinstance(parsed, dict):
        parsed = {}
    parsed["idempotent_replay"] = True
    return parsed


def _save_idempotency_record(
    conn: sqlite3.Connection,
    *,
    scope_key: str,
    key: str,
    payload_hash: str,
    drawer_id: Optional[int],
    response_payload: Dict[str, Any],
    status_code: int = 200,
    now_ts: str,
    ttl_sec: int = DEFAULT_IDEMPOTENCY_TTL_SEC,
) -> None:
    exp_ts = _iso_plus_seconds(now_ts, ttl_sec)
    resp_json = json.dumps(response_payload, ensure_ascii=False, separators=(",", ":"))
    conn.execute(
        """
        INSERT INTO idempotency_keys(
          scope_key, idempotency_key, payload_hash, drawer_id,
          response_json, status_code, created_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            scope_key,
            key,
            payload_hash,
            int(drawer_id) if drawer_id is not None else None,
            resp_json,
            int(status_code),
            now_ts,
            exp_ts,
        ),
    )


def _resolve_pin_limits(
    *,
    max_shared_pinned: Optional[int] = None,
    max_private_pinned: Optional[int] = None,
    max_pinned: Optional[int] = None,
) -> Tuple[bool, int, int, int]:
    """Resolves split shared/private pin caps with legacy total `max_pinned` compatibility.

    Returns `(legacy_total_mode, eff_shared_cap, eff_private_cap, eff_total_cap)`.
    - Explicit split caps always take precedence over legacy `max_pinned`.
    - Passing only legacy `max_pinned` preserves total-pin cap behavior for older callers.
    - Default (all None) uses independent 3 + 3 caps (`shared <= 3`, `private <= 3`).
    """
    legacy_mode = (
        max_shared_pinned is None
        and max_private_pinned is None
        and max_pinned is not None
    )
    eff_shared = max(
        0,
        int(DEFAULT_MAX_SHARED_PINNED if max_shared_pinned is None else max_shared_pinned),
    )
    eff_private = max(
        0,
        int(DEFAULT_MAX_PRIVATE_PINNED if max_private_pinned is None else max_private_pinned),
    )
    eff_total = max(0, int(max_pinned)) if legacy_mode else (eff_shared + eff_private)
    return legacy_mode, eff_shared, eff_private, eff_total


def _resolve_static_limits(
    *,
    max_shared_static: Optional[int] = None,
    max_private_static: Optional[int] = None,
) -> Tuple[int, int]:
    """Resolves mutually exclusive static anchor caps (pinned + unpinned imp=5)."""
    eff_shared = max(
        0,
        int(DEFAULT_MAX_SHARED_STATIC if max_shared_static is None else max_shared_static),
    )
    eff_private = max(
        0,
        int(DEFAULT_MAX_PRIVATE_STATIC if max_private_static is None else max_private_static),
    )
    return eff_shared, eff_private


def _format_compact_map_line(
    rooms: Sequence[Dict[str, Any]],
    *,
    shared_scope: str,
    max_chars: int = DEFAULT_WAKEUP_MAP_MAX_CHARS,
) -> Tuple[str, int]:
    """Formats the `MAP:` summary line within `max_chars`, folding tail rooms as `(+N rooms)`."""
    if not rooms:
        return "", 0

    def _fmt_room(r: Dict[str, Any]) -> str:
        prefix = "S" if r["scope"] == shared_scope else "P"
        return f"{prefix}:{r['wing']}/{r['room']}({r['count']})"

    full_line = "MAP: " + ", ".join(_fmt_room(r) for r in rooms)
    cap = int(max_chars)
    if cap <= 0 or len(full_line) <= cap:
        return full_line, 0

    # Fold least-populated rooms first while keeping highest-activity rooms visible
    ranked = sorted(
        rooms,
        key=lambda r: (-int(r.get("count") or 0), str(r["scope"]), str(r["wing"]), str(r["room"])),
    )
    header = "MAP: "
    kept: List[str] = []
    used = len(header)
    total = len(ranked)
    for idx, r in enumerate(ranked):
        tok = _fmt_room(r)
        rem_after = total - (idx + 1)
        sep_len = 2 if kept else 0
        suffix_len = len(f", ...(+{rem_after} rooms)") if rem_after > 0 else 0
        if used + sep_len + len(tok) + suffix_len <= cap:
            kept.append(tok)
            used += sep_len + len(tok)
        else:
            break

    if not kept:
        summary = f"MAP: (+{total} rooms)"
        return (summary if len(summary) <= cap else ""), total

    folded = total - len(kept)
    if folded > 0:
        return f"{header}{', '.join(kept)}, ...(+{folded} rooms)", folded
    return f"{header}{', '.join(kept)}", 0


def _normalize_lounge_rooms(lounge_rooms: Optional[List[str] | Tuple[str, ...]]) -> Optional[set[str]]:
    """Normalizes optional `lounge_rooms` allowlist (strips optional `lounge/` prefix)."""
    if lounge_rooms is None:
        return None
    norm: set[str] = set()
    for raw_r in lounge_rooms:
        clean_r = str(raw_r or "").strip().lower().replace("\\", "/").strip("/")
        if clean_r.startswith("lounge/"):
            clean_r = clean_r.split("/", 1)[1].strip("/")
        if clean_r and "/" not in clean_r:
            norm.add(clean_r)
    return norm


def _format_l1_entry(line: str, *, is_pinned: bool, pin_line_max_chars: int) -> str:
    if is_pinned and pin_line_max_chars > 0 and len(line) > pin_line_max_chars:
        return trim_text(line, pin_line_max_chars)
    return line


def _normalize_tags(tags: Any) -> str:
    if isinstance(tags, (list, tuple, set)):
        items = [str(t).strip() for t in tags if str(t).strip()]
    else:
        items = [t.strip() for t in re.split(r"[,;#\s]+", str(tags or "")) if t.strip()]
    seen = set()
    out: List[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return ",".join(out)


class MemoryPalace:
    """Primary domain API consumed by CLI, MCP server, and external app addons."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        personas_path: Path | str = DEFAULT_PERSONAS_PATH,
        personas_dir: Optional[Path | str] = None,
    ) -> None:
        self.registry = PersonaRegistry(personas_path=personas_path, personas_dir=personas_dir)
        self.storage = PalaceStorage(db_path)

    def close(self) -> None:
        self.storage.close()

    def __enter__(self) -> "MemoryPalace":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # L0: Identity Anchors
    # ------------------------------------------------------------------

    def set_identity(
        self,
        summary: str,
        *,
        scope: Optional[str] = None,
        persona: Optional[str] = None,
        display_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        resolved_scope = self.registry.to_scope(scope if scope else persona)
        final_name = (display_name or "").strip() or self.registry.display_name_for(resolved_scope)
        clean_summary = str(summary or "").strip()
        ts = now_iso()

        with self.storage.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO identities(scope, display_name, summary, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                  display_name = excluded.display_name,
                  summary = excluded.summary,
                  updated_at = excluded.updated_at
                """,
                (resolved_scope, final_name, clean_summary, ts),
            )

        return {
            "scope": resolved_scope,
            "display_name": final_name,
            "summary": clean_summary,
            "updated_at": ts,
        }

    def get_identity(self, persona_or_scope: str) -> Optional[Dict[str, Any]]:
        scope = self.registry.to_scope(persona_or_scope)
        row = self.storage.conn.execute(
            "SELECT scope, display_name, summary, updated_at FROM identities WHERE scope = ?",
            (scope,),
        ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Write / Lounge / Supersede / Archive
    # ------------------------------------------------------------------

    def remember(
        self,
        *,
        title: str,
        body: str = "",
        persona: Optional[str] = None,
        scope: Optional[str] = None,
        wing: str = "general",
        room: str = "notes",
        hall: str = "fact",
        author: Optional[str] = None,
        source_app: str = DEFAULT_SOURCE_APP,
        tags: Any = "",
        importance: int = 3,
        pinned: bool = False,
        dedupe: bool = True,
        idempotency_key: Optional[str] = None,
        idempotency_scope: str = "palace:remember",
        idempotency_payload_hash: Optional[str] = None,
        idempotency_ttl_sec: int = DEFAULT_IDEMPOTENCY_TTL_SEC,
    ) -> Dict[str, Any]:
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("title is required")

        idem_key = _normalize_idempotency_key(idempotency_key)
        idem_scope = str(idempotency_scope or "palace:remember").strip() or "palace:remember"
        resolved_scope = self.registry.to_scope(scope if scope else persona)
        resolved_wing = str(wing or "general").strip()
        resolved_room = str(room or "notes").strip()
        resolved_hall = hall if hall in VALID_HALLS else "fact"
        resolved_author = (
            str(author).strip()
            if author and str(author).strip()
            else ("system" if resolved_scope == self.registry.shared_scope else resolved_scope[8:])
        )
        resolved_source_app = str(source_app or DEFAULT_SOURCE_APP).strip() or DEFAULT_SOURCE_APP
        clean_body = str(body or "").strip()
        norm_tags = _normalize_tags(tags)
        imp = max(1, min(5, int(importance or 3)))
        pin = 1 if pinned else 0
        idem_hash = (
            str(idempotency_payload_hash).strip().lower()
            if idempotency_payload_hash
            else canonical_payload_hash(
                {
                    "scope": resolved_scope,
                    "wing": resolved_wing,
                    "room": resolved_room,
                    "hall": resolved_hall,
                    "author": resolved_author,
                    "source_app": resolved_source_app,
                    "title": clean_title,
                    "body": clean_body,
                    "tags": norm_tags,
                    "importance": imp,
                    "pinned": bool(pin),
                    "dedupe": bool(dedupe),
                }
            )
        )
        blob, raw_bytes = compress_text(clean_body)
        ts = now_iso()

        with self.storage.write_tx() as conn:
            if idem_key:
                cached = _lookup_idempotency_record(
                    conn,
                    scope_key=idem_scope,
                    key=idem_key,
                    payload_hash=idem_hash,
                    now_ts=ts,
                )
                if cached is not None:
                    return cached

            if dedupe and resolved_hall not in NON_DEDUPE_HALLS:
                existing = conn.execute(
                    """
                    SELECT id, importance, pinned, body_compressed FROM drawers
                    WHERE scope = ? AND wing = ? AND room = ? AND title = ? AND status = 'active'
                    LIMIT 1
                    """,
                    (resolved_scope, resolved_wing, resolved_room, clean_title),
                ).fetchone()
                if existing:
                    row_id = int(existing["id"])
                    prev_body = decompress_text(existing["body_compressed"]).strip()
                    warning_code: Optional[str] = None
                    similarity: Optional[float] = None
                    if prev_body and clean_body and prev_body != clean_body:
                        similarity = round(
                            difflib.SequenceMatcher(None, prev_body, clean_body).ratio(), 3
                        )
                        if similarity < DEDUPE_MAJOR_CHANGE_RATIO_THRESHOLD:
                            warning_code = "dedupe_major_body_change"
                    conn.execute(
                        """
                        UPDATE drawers
                        SET hall = ?, author = ?, source_app = ?, body_compressed = ?, body_bytes = ?,
                            tags = ?, importance = ?, pinned = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            resolved_hall,
                            resolved_author,
                            resolved_source_app,
                            blob,
                            raw_bytes,
                            norm_tags,
                            max(int(existing["importance"]), imp),
                            max(int(existing["pinned"]), pin),
                            ts,
                            row_id,
                        ),
                    )
                    self.storage.sync_fts(
                        row_id,
                        title=clean_title,
                        body_text=clean_body,
                        tags=norm_tags,
                        wing=resolved_wing,
                        room=resolved_room,
                    )
                    res_payload: Dict[str, Any] = {
                        "id": row_id,
                        "action": "updated",
                        "scope": resolved_scope,
                        "wing": resolved_wing,
                        "room": resolved_room,
                        "title": clean_title,
                    }
                    if warning_code:
                        res_payload["warning"] = warning_code
                        res_payload["similarity"] = similarity
                    if idem_key:
                        _save_idempotency_record(
                            conn,
                            scope_key=idem_scope,
                            key=idem_key,
                            payload_hash=idem_hash,
                            drawer_id=row_id,
                            response_payload=res_payload,
                            now_ts=ts,
                            ttl_sec=idempotency_ttl_sec,
                        )
                    return res_payload

            cur = conn.execute(
                """
                INSERT INTO drawers(
                  scope, wing, room, hall, author, source_app, title,
                  body_compressed, body_bytes, tags, importance, pinned,
                  status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    resolved_scope,
                    resolved_wing,
                    resolved_room,
                    resolved_hall,
                    resolved_author,
                    resolved_source_app,
                    clean_title,
                    blob,
                    raw_bytes,
                    norm_tags,
                    imp,
                    pin,
                    ts,
                    ts,
                ),
            )
            new_id = int(cur.lastrowid)
            self.storage.sync_fts(
                new_id,
                title=clean_title,
                body_text=clean_body,
                tags=norm_tags,
                wing=resolved_wing,
                room=resolved_room,
            )
            out_payload: Dict[str, Any] = {
                "id": new_id,
                "action": "created",
                "scope": resolved_scope,
                "wing": resolved_wing,
                "room": resolved_room,
                "title": clean_title,
            }
            if idem_key:
                _save_idempotency_record(
                    conn,
                    scope_key=idem_scope,
                    key=idem_key,
                    payload_hash=idem_hash,
                    drawer_id=new_id,
                    response_payload=out_payload,
                    now_ts=ts,
                    ttl_sec=idempotency_ttl_sec,
                )
            return out_payload

    def post_lounge(
        self,
        *,
        body: str,
        channel: str = "main",
        author: Optional[str] = None,
        source_app: str = DEFAULT_SOURCE_APP,
        title: Optional[str] = None,
        tags: Any = "",
        importance: int = 2,
    ) -> Dict[str, Any]:
        resolved_author = self.registry.resolve_persona_id(author) if author else "user"
        short_title = title or trim_text(body, 60)
        tag_str = _normalize_tags(tags)
        merged_tags = f"{tag_str},lounge,{channel}" if tag_str else f"lounge,{channel}"
        return self.remember(
            scope=self.registry.shared_scope,
            wing="lounge",
            room=channel,
            hall="chat",
            author=resolved_author,
            source_app=source_app,
            title=short_title,
            body=body,
            tags=merged_tags,
            importance=importance,
            pinned=False,
            dedupe=False,
        )

    def supersede(
        self,
        *,
        old_id: int,
        persona: Optional[str] = None,
        title: Optional[str] = None,
        body: str = "",
        tags: Any = None,
        importance: Optional[int] = None,
        pinned: Optional[bool] = None,
        author: Optional[str] = None,
        source_app: Optional[str] = None,
        allow_cross_scope: bool = False,
        _before_write_hook: Optional[Callable[[], None]] = None,
        idempotency_key: Optional[str] = None,
        idempotency_scope: str = "palace:supersede",
        idempotency_payload_hash: Optional[str] = None,
        idempotency_ttl_sec: int = DEFAULT_IDEMPOTENCY_TTL_SEC,
    ) -> Dict[str, Any]:
        idem_key = _normalize_idempotency_key(idempotency_key)
        idem_scope = str(idempotency_scope or "palace:supersede").strip() or "palace:supersede"
        allowed = self.registry.allowed_scopes(persona, "default")
        resolved_body = str(body or "").strip()
        idem_hash = (
            str(idempotency_payload_hash).strip().lower()
            if idempotency_payload_hash
            else canonical_payload_hash(
                {
                    "old_id": int(old_id),
                    "persona": persona,
                    "title": title,
                    "body": resolved_body,
                    "tags": tags,
                    "importance": importance,
                    "pinned": pinned,
                    "author": author,
                    "source_app": source_app,
                }
            )
        )
        blob, raw_bytes = compress_text(resolved_body)

        if _before_write_hook is not None:
            _before_write_hook()

        ts = now_iso()
        with self.storage.write_tx() as conn:
            if idem_key:
                cached = _lookup_idempotency_record(
                    conn,
                    scope_key=idem_scope,
                    key=idem_key,
                    payload_hash=idem_hash,
                    now_ts=ts,
                )
                if cached is not None:
                    return cached

            old_row = conn.execute(
                "SELECT * FROM drawers WHERE id = ?",
                (int(old_id),),
            ).fetchone()
            if not old_row:
                raise ValueError(f"Drawer #{old_id} not found")
            if not allow_cross_scope and old_row["scope"] not in allowed:
                raise PermissionError(f"Access denied for drawer #{old_id} in scope {old_row['scope']}")
            if old_row["status"] != "active":
                raise ValueError(
                    f"Drawer #{old_id} is already {old_row['status']} (superseded_by={old_row['superseded_by']})"
                )

            resolved_title = (title or "").strip() or old_row["title"]
            resolved_tags = _normalize_tags(tags) if tags is not None else old_row["tags"]
            imp = max(1, min(5, int(importance))) if importance is not None else int(old_row["importance"])
            pin = (1 if pinned else 0) if pinned is not None else int(old_row["pinned"])
            resolved_author = author or old_row["author"]

            cur = conn.execute(
                """
                INSERT INTO drawers(
                  scope, wing, room, hall, author, source_app, title,
                  body_compressed, body_bytes, tags, importance, pinned,
                  status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    old_row["scope"],
                    old_row["wing"],
                    old_row["room"],
                    old_row["hall"],
                    resolved_author,
                    str(source_app or old_row["source_app"] or DEFAULT_SOURCE_APP).strip() or DEFAULT_SOURCE_APP,
                    resolved_title,
                    blob,
                    raw_bytes,
                    resolved_tags,
                    imp,
                    pin,
                    ts,
                    ts,
                ),
            )
            new_id = int(cur.lastrowid)
            self.storage.sync_fts(
                new_id,
                title=resolved_title,
                body_text=resolved_body,
                tags=resolved_tags,
                wing=old_row["wing"],
                room=old_row["room"],
            )
            upd = conn.execute(
                """
                UPDATE drawers
                SET status = 'superseded', superseded_by = ?, pinned = 0, updated_at = ?
                WHERE id = ? AND status = 'active'
                """,
                (new_id, ts, int(old_row["id"])),
            )
            if upd.rowcount != 1:
                raise ValueError(
                    f"Drawer #{old_id} state changed concurrently; supersede aborted"
                )
            conn.execute(
                "INSERT INTO relations(from_id, to_id, rel_type, created_at) VALUES (?, ?, 'supersedes', ?)",
                (new_id, int(old_row["id"]), ts),
            )

            sup_payload: Dict[str, Any] = {
                "old_id": int(old_row["id"]),
                "new_id": new_id,
                "scope": old_row["scope"],
                "wing": old_row["wing"],
                "room": old_row["room"],
                "title": resolved_title,
            }
            if idem_key:
                _save_idempotency_record(
                    conn,
                    scope_key=idem_scope,
                    key=idem_key,
                    payload_hash=idem_hash,
                    drawer_id=new_id,
                    response_payload=sup_payload,
                    now_ts=ts,
                    ttl_sec=idempotency_ttl_sec,
                )
            return sup_payload

    def prune_idempotency_keys(self, *, now_ts: Optional[str] = None) -> int:
        return self.storage.prune_expired_idempotency_keys(now_ts=now_ts)

    def archive(
        self,
        drawer_id: int,
        *,
        persona: Optional[str] = None,
        hard_delete: bool = False,
        allow_cross_scope: bool = False,
    ) -> Dict[str, Any]:
        allowed = self.registry.allowed_scopes(persona, "default")
        with self.storage.write_tx() as conn:
            row = conn.execute(
                "SELECT id, scope FROM drawers WHERE id = ?",
                (int(drawer_id),),
            ).fetchone()
            if not row:
                return {"ok": False, "error": f"Drawer #{drawer_id} not found"}
            if not allow_cross_scope and row["scope"] not in allowed:
                return {"ok": False, "error": f"Access denied for drawer #{drawer_id}"}

            rid = int(row["id"])
            if hard_delete:
                self.storage.delete_fts(rid)
                conn.execute("DELETE FROM drawers WHERE id = ?", (rid,))
                return {"ok": True, "id": rid, "action": "deleted"}
            conn.execute(
                "UPDATE drawers SET status = 'archived', pinned = 0, updated_at = ? WHERE id = ?",
                (now_iso(), rid),
            )
            return {"ok": True, "id": rid, "action": "archived"}

    def unarchive(
        self,
        drawer_id: int,
        *,
        persona: Optional[str] = None,
        allow_cross_scope: bool = False,
    ) -> Dict[str, Any]:
        """Restores an archived drawer back to active status and refreshes FTS5 index."""
        allowed = self.registry.allowed_scopes(persona, "default")
        with self.storage.write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM drawers WHERE id = ?",
                (int(drawer_id),),
            ).fetchone()
            if not row:
                return {"ok": False, "error": f"Drawer #{drawer_id} not found"}
            if not allow_cross_scope and row["scope"] not in allowed:
                return {"ok": False, "error": f"Access denied for drawer #{drawer_id}"}
            if row["status"] != "archived":
                return {"ok": False, "error": f"Drawer #{drawer_id} is not archived (status={row['status']})"}

            rid = int(row["id"])
            ts = now_iso()
            conn.execute(
                "UPDATE drawers SET status = 'active', updated_at = ? WHERE id = ?",
                (ts, rid),
            )
            self.storage.sync_fts(
                rid,
                title=str(row["title"]),
                body_text=decompress_text(row["body_compressed"]),
                tags=str(row["tags"] or ""),
                wing=str(row["wing"]),
                room=str(row["room"]),
            )
            return {"ok": True, "id": rid, "action": "unarchived", "updated_at": ts}

    def update_drawer(
        self,
        drawer_id: int,
        *,
        persona: Optional[str] = None,
        title: Optional[str] = None,
        body: Optional[str] = None,
        tags: Any = None,
        importance: Optional[int] = None,
        pinned: Optional[bool] = None,
        wing: Optional[str] = None,
        room: Optional[str] = None,
        hall: Optional[str] = None,
        allow_cross_scope: bool = False,
    ) -> Dict[str, Any]:
        """Atomically edits drawer metadata/body in place and syncs FTS5."""
        allowed = self.registry.allowed_scopes(persona, "default")
        with self.storage.write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM drawers WHERE id = ?",
                (int(drawer_id),),
            ).fetchone()
            if not row:
                raise ValueError(f"Drawer #{drawer_id} not found")
            if not allow_cross_scope and row["scope"] not in allowed:
                raise PermissionError(f"Access denied for drawer #{drawer_id} in scope {row['scope']}")

            new_title = str(title).strip() if title is not None else str(row["title"])
            if not new_title:
                raise ValueError("title cannot be empty")
            new_body = str(body).strip() if body is not None else decompress_text(row["body_compressed"])
            new_tags = _normalize_tags(tags) if tags is not None else str(row["tags"] or "")
            new_imp = max(1, min(5, int(importance))) if importance is not None else int(row["importance"])
            new_pin = (1 if pinned else 0) if pinned is not None else int(row["pinned"])
            new_wing = str(wing).strip() if wing is not None and str(wing).strip() else str(row["wing"])
            new_room = str(room).strip() if room is not None and str(room).strip() else str(row["room"])
            new_hall = str(hall).strip() if hall is not None and str(hall).strip() in VALID_HALLS else str(row["hall"])
            blob, raw_bytes = compress_text(new_body)
            ts = now_iso()
            rid = int(row["id"])

            conn.execute(
                """
                UPDATE drawers
                SET wing = ?, room = ?, hall = ?, title = ?, body_compressed = ?,
                    body_bytes = ?, tags = ?, importance = ?, pinned = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_wing,
                    new_room,
                    new_hall,
                    new_title,
                    blob,
                    raw_bytes,
                    new_tags,
                    new_imp,
                    new_pin,
                    ts,
                    rid,
                ),
            )
            self.storage.sync_fts(
                rid,
                title=new_title,
                body_text=new_body,
                tags=new_tags,
                wing=new_wing,
                room=new_room,
            )
            return {
                "ok": True,
                "id": rid,
                "scope": row["scope"],
                "wing": new_wing,
                "room": new_room,
                "hall": new_hall,
                "title": new_title,
                "tags": new_tags,
                "importance": new_imp,
                "pinned": bool(new_pin),
                "status": row["status"],
                "updated_at": ts,
            }

    def reprioritize_drawer(
        self,
        drawer_id: int,
        *,
        persona: Optional[str] = None,
        importance: Optional[int] = None,
        pinned: Optional[bool] = None,
        reason: str = "",
        confirm_shared: bool = False,
        allow_cross_scope: bool = False,
        enforce_shared_guard: bool = True,
    ) -> Dict[str, Any]:
        """Non-destructively updates L1 wakeup priority (importance/pinned) without touching body or timestamps.

        Two-stage shared guardrail (when `enforce_shared_guard=True` and target drawer is `shared`):
        - Every shared priority change requires a non-empty `reason`.
        - High-impact shared changes (involving `pinned=True` or `importance=5`) additionally
          require `confirm_shared=True` (following council consensus or owner emergency approval).
        - Persona-private drawers remain fully self-managed with zero extra friction.
        """
        if importance is None and pinned is None:
            raise ValueError("At least one of importance or pinned must be provided")
        if importance is not None and isinstance(importance, bool):
            raise ValueError("importance must be an integer between 1 and 5")

        allowed = self.registry.allowed_scopes(persona, "default")
        clean_reason = str(reason or "").strip()
        with self.storage.write_tx() as conn:
            row = conn.execute(
                "SELECT id, scope, wing, room, title, importance, pinned, status, updated_at FROM drawers WHERE id = ?",
                (int(drawer_id),),
            ).fetchone()
            if not row:
                raise ValueError(f"Drawer #{drawer_id} not found")
            if not allow_cross_scope and row["scope"] not in allowed:
                raise PermissionError(f"Access denied for drawer #{drawer_id} in scope {row['scope']}")
            if row["status"] != "active":
                raise ValueError(
                    f"Drawer #{drawer_id} is {row['status']}; only active drawers can be reprioritized"
                )

            old_imp = int(row["importance"])
            old_pin = int(row["pinned"])
            new_imp = max(1, min(5, int(importance))) if importance is not None else old_imp
            new_pin = (1 if pinned else 0) if pinned is not None else old_pin
            rid = int(row["id"])

            if new_imp == old_imp and new_pin == old_pin:
                return {
                    "ok": True,
                    "changed": False,
                    "id": rid,
                    "scope": row["scope"],
                    "wing": row["wing"],
                    "room": row["room"],
                    "title": row["title"],
                    "old_importance": old_imp,
                    "importance": new_imp,
                    "old_pinned": bool(old_pin),
                    "pinned": bool(new_pin),
                    "reason": clean_reason,
                    "status": row["status"],
                    "updated_at": row["updated_at"],
                }

            if enforce_shared_guard and row["scope"] == self.registry.shared_scope:
                if not clean_reason:
                    raise ValueError(
                        "Shared drawer reprioritization requires a non-empty reason."
                    )
                is_high_impact = (
                    old_pin == 1
                    or new_pin == 1
                    or old_imp == 5
                    or new_imp == 5
                )
                if is_high_impact and not confirm_shared:
                    raise ValueError(
                        "Reprioritizing pinned or importance=5 shared drawers requires "
                        "confirm_shared=True (after persona consensus or owner approval)."
                    )

            upd = conn.execute(
                """
                UPDATE drawers
                SET importance = ?, pinned = ?
                WHERE id = ? AND status = 'active'
                """,
                (new_imp, new_pin, rid),
            )
            if upd.rowcount != 1:
                raise ValueError(
                    f"Drawer #{drawer_id} state changed concurrently; reprioritize aborted"
                )

            return {
                "ok": True,
                "changed": True,
                "id": rid,
                "scope": row["scope"],
                "wing": row["wing"],
                "room": row["room"],
                "title": row["title"],
                "old_importance": old_imp,
                "importance": new_imp,
                "old_pinned": bool(old_pin),
                "pinned": bool(new_pin),
                "reason": clean_reason,
                "status": row["status"],
                "updated_at": row["updated_at"],
            }

    # ------------------------------------------------------------------
    # L0 + L1 Wakeup & L1.5 Map
    # ------------------------------------------------------------------

    def map_palace(
        self,
        *,
        persona: Optional[str] = None,
        scope_mode: str = "default",
        include_archived: bool = False,
    ) -> List[Dict[str, Any]]:
        scopes = self.registry.allowed_scopes(persona, scope_mode)
        placeholders = ",".join("?" for _ in scopes)
        status_clause = "status IN ('active', 'archived')" if include_archived else "status = 'active'"
        rows = self.storage.conn.execute(
            f"""
            SELECT scope, wing, room, COUNT(*) AS count, MAX(updated_at) AS last_updated
            FROM drawers
            WHERE scope IN ({placeholders}) AND {status_clause}
            GROUP BY scope, wing, room
            ORDER BY scope ASC, wing ASC, room ASC
            """,
            scopes,
        ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _pack_section(header: str, items: List[str], budget: int) -> str:
        """Packs a wakeup section header + bullet lines within `budget` chars, noting omissions."""
        if not items or budget <= len(header) + 8:
            return ""
        out: List[str] = [header]
        used = len(header)
        included = 0
        total = len(items)
        for idx, line in enumerate(items):
            rem_after = total - (idx + 1)
            omission_reserve = len(f"\n- ...({rem_after}건 생략)") if rem_after > 0 else 0
            needed = 1 + len(line)
            if used + needed + omission_reserve <= budget:
                out.append(line)
                used += needed
                included += 1
            elif included == 0:
                # Guarantee at least the top item fits cleanly even under tight budgets
                avail = budget - used - omission_reserve - 2
                if avail >= 16:
                    trimmed = line[: avail - 1].rstrip() + "…"
                    out.append(trimmed)
                    used += 1 + len(trimmed)
                    included += 1
                break
            else:
                break
        if included == 0:
            return ""
        omitted = total - included
        if omitted > 0:
            note = f"- ...({omitted}건 생략)"
            if used + 1 + len(note) <= budget:
                out.append(note)
        return "\n".join(out)

    def _query_l1_slices(
        self,
        *,
        pid: str,
        p_scope: Optional[str],
        scopes: List[str],
        max_highlights: int,
        lounge_limit: int,
        private_limit: int,
        lounge_rooms: Optional[List[str] | Tuple[str, ...]],
        excl_wings: set[str],
        excl_paths: set[str],
        for_split: bool = False,
    ) -> Dict[str, Any]:
        """Single orthogonal SQL query helper shared by `wakeup()`, `wakeup_split()`, and `doctor()`.

        Strictly partitions non-lounge active drawers into 3 mutually exclusive buckets:
        - `pinned = 1` (static pinned, regardless of importance)
        - `pinned = 0 AND importance = 5` (static unpinned constitutional)
        - `pinned = 0 AND importance = 4` (dynamic sliding-window anchor)
        All recency-ordered queries enforce deterministic `id DESC` tie-breaking.
        """
        shared_scope = self.registry.shared_scope
        placeholders = ",".join("?" for _ in scopes)

        # 1. Mutually exclusive DB counts (zero double counting)
        density_rows = self.storage.conn.execute(
            f"""
            SELECT
              scope,
              SUM(CASE WHEN pinned = 1 THEN 1 ELSE 0 END) AS pinned_cnt,
              SUM(CASE WHEN pinned = 0 AND importance = 5 THEN 1 ELSE 0 END) AS imp5_unpinned_cnt,
              SUM(CASE WHEN pinned = 0 AND importance = 4 THEN 1 ELSE 0 END) AS imp4_unpinned_cnt
            FROM drawers
            WHERE scope IN ({placeholders})
              AND status = 'active'
              AND wing != 'lounge'
              AND (pinned = 1 OR importance >= 4)
            GROUP BY scope
            """,
            scopes,
        ).fetchall()

        shared_pinned = 0
        shared_imp5_unpinned = 0
        shared_dynamic = 0
        private_pinned = 0
        private_imp5_unpinned = 0
        private_dynamic = 0
        for dr in density_rows:
            p_cnt = int(dr["pinned_cnt"] or 0)
            i5_cnt = int(dr["imp5_unpinned_cnt"] or 0)
            i4_cnt = int(dr["imp4_unpinned_cnt"] or 0)
            if dr["scope"] == shared_scope:
                shared_pinned += p_cnt
                shared_imp5_unpinned += i5_cnt
                shared_dynamic += i4_cnt
            else:
                private_pinned += p_cnt
                private_imp5_unpinned += i5_cnt
                private_dynamic += i4_cnt

        # 2. Static pinned rows for wakeup_split() byte-identical `(scope ASC, id ASC)` determinism
        static_pinned_rows: List[sqlite3.Row] = []
        if for_split:
            static_pinned_rows = self.storage.conn.execute(
                f"""
                SELECT id, scope, wing, room, hall, title, tags, importance, pinned
                FROM drawers
                WHERE scope IN ({placeholders})
                  AND status = 'active'
                  AND wing != 'lounge'
                  AND pinned = 1
                ORDER BY scope ASC, id ASC
                """,
                scopes,
            ).fetchall()

        # 3. Private slot rows (`L1[private:<pid>]`, strictly orthogonal to shared queries)
        if p_scope and private_limit > 0:
            if for_split:
                private_rows = self.storage.conn.execute(
                    """
                    SELECT id, scope, wing, room, hall, title, tags, importance, pinned
                    FROM drawers
                    WHERE scope = ?
                      AND status = 'active'
                      AND wing != 'lounge'
                      AND pinned = 0
                    ORDER BY importance DESC, updated_at DESC, id DESC
                    LIMIT ?
                    """,
                    (p_scope, max(0, int(private_limit))),
                ).fetchall()
            else:
                private_rows = self.storage.conn.execute(
                    """
                    SELECT id, scope, wing, room, hall, title, tags, importance, pinned
                    FROM drawers
                    WHERE scope = ?
                      AND status = 'active'
                      AND wing != 'lounge'
                    ORDER BY pinned DESC, importance DESC, updated_at DESC, id DESC
                    LIMIT ?
                    """,
                    (p_scope, max(0, int(private_limit))),
                ).fetchall()
        else:
            private_rows = []
        private_ids = {int(r["id"]) for r in private_rows}

        # 4. Shared static anchors (full fetch so constitutional core is never starved)
        shared_static_rows = self.storage.conn.execute(
            """
            SELECT id, scope, wing, room, hall, title, tags, importance, pinned
            FROM drawers
            WHERE scope = ?
              AND status = 'active'
              AND wing != 'lounge'
              AND (pinned = 1 OR importance = 5)
            ORDER BY pinned DESC, importance DESC, updated_at DESC, id DESC
            """,
            (shared_scope,),
        ).fetchall()

        # 5. Private static anchors NOT already rendered in L1[private:<pid>]
        if p_scope:
            if private_ids:
                not_ph = ",".join("?" for _ in private_ids)
                private_static_extra_rows = self.storage.conn.execute(
                    f"""
                    SELECT id, scope, wing, room, hall, title, tags, importance, pinned
                    FROM drawers
                    WHERE scope = ?
                      AND status = 'active'
                      AND wing != 'lounge'
                      AND (pinned = 1 OR importance = 5)
                      AND id NOT IN ({not_ph})
                    ORDER BY pinned DESC, importance DESC, updated_at DESC, id DESC
                    """,
                    (p_scope, *sorted(private_ids)),
                ).fetchall()
            else:
                private_static_extra_rows = self.storage.conn.execute(
                    """
                    SELECT id, scope, wing, room, hall, title, tags, importance, pinned
                    FROM drawers
                    WHERE scope = ?
                      AND status = 'active'
                      AND wing != 'lounge'
                      AND (pinned = 1 OR importance = 5)
                    ORDER BY pinned DESC, importance DESC, updated_at DESC, id DESC
                    """,
                    (p_scope,),
                ).fetchall()
        else:
            private_static_extra_rows = []

        # 6. Dynamic imp=4 candidates (SQL-orthogonal: shared never contends with private!)
        safe_hl = max(0, int(max_highlights))
        dyn_fetch = safe_hl * (4 if (excl_wings or excl_paths) else 1)
        if dyn_fetch > 0:
            shared_dynamic_rows = self.storage.conn.execute(
                """
                SELECT id, scope, wing, room, hall, title, tags, importance, pinned
                FROM drawers
                WHERE scope = ?
                  AND status = 'active'
                  AND wing != 'lounge'
                  AND pinned = 0
                  AND importance = 4
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (shared_scope, dyn_fetch),
            ).fetchall()
            if p_scope:
                if private_ids:
                    not_ph = ",".join("?" for _ in private_ids)
                    private_dynamic_rows = self.storage.conn.execute(
                        f"""
                        SELECT id, scope, wing, room, hall, title, tags, importance, pinned
                        FROM drawers
                        WHERE scope = ?
                          AND status = 'active'
                          AND wing != 'lounge'
                          AND pinned = 0
                          AND importance = 4
                          AND id NOT IN ({not_ph})
                        ORDER BY updated_at DESC, id DESC
                        LIMIT ?
                        """,
                        (p_scope, *sorted(private_ids), safe_hl),
                    ).fetchall()
                else:
                    private_dynamic_rows = self.storage.conn.execute(
                        """
                        SELECT id, scope, wing, room, hall, title, tags, importance, pinned
                        FROM drawers
                        WHERE scope = ?
                          AND status = 'active'
                          AND wing != 'lounge'
                          AND pinned = 0
                          AND importance = 4
                        ORDER BY updated_at DESC, id DESC
                        LIMIT ?
                        """,
                        (p_scope, safe_hl),
                    ).fetchall()
            else:
                private_dynamic_rows = []
        else:
            shared_dynamic_rows = []
            private_dynamic_rows = []

        # 7. Recent lounge messages
        norm_lounge_rooms = _normalize_lounge_rooms(lounge_rooms)
        lounge_fetch_limit = max(0, int(lounge_limit)) * (4 if (excl_wings or excl_paths) else 1)
        if lounge_limit <= 0 or norm_lounge_rooms == set():
            recent_lounge_raw: List[sqlite3.Row] = []
        elif norm_lounge_rooms is not None:
            room_placeholders = ",".join("?" for _ in norm_lounge_rooms)
            recent_lounge_raw = self.storage.conn.execute(
                f"""
                SELECT id, scope, wing, room, author, title, tags, importance, pinned, created_at
                FROM drawers
                WHERE scope = ? AND wing = 'lounge' AND status = 'active'
                  AND LOWER(room) IN ({room_placeholders})
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (shared_scope, *sorted(norm_lounge_rooms), lounge_fetch_limit),
            ).fetchall()
        else:
            recent_lounge_raw = self.storage.conn.execute(
                """
                SELECT id, scope, wing, room, author, title, tags, importance, pinned, created_at
                FROM drawers
                WHERE scope = ? AND wing = 'lounge' AND status = 'active'
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (shared_scope, lounge_fetch_limit),
            ).fetchall()

        return {
            "shared_pinned": shared_pinned,
            "shared_imp5_unpinned": shared_imp5_unpinned,
            "shared_static": shared_pinned + shared_imp5_unpinned,
            "shared_dynamic": shared_dynamic,
            "private_pinned": private_pinned,
            "private_imp5_unpinned": private_imp5_unpinned,
            "private_static": private_pinned + private_imp5_unpinned,
            "private_dynamic": private_dynamic,
            "static_pinned_rows": static_pinned_rows,
            "private_rows": private_rows,
            "private_ids": private_ids,
            "shared_static_rows": shared_static_rows,
            "private_static_extra_rows": private_static_extra_rows,
            "shared_dynamic_rows": shared_dynamic_rows,
            "private_dynamic_rows": private_dynamic_rows,
            "recent_lounge_raw": recent_lounge_raw,
        }

    def wakeup(
        self,
        *,
        persona: Optional[str] = None,
        max_chars: int = DEFAULT_WAKEUP_MAX_CHARS,
        max_highlights: int = 12,
        max_shared_pinned: Optional[int] = None,
        max_private_pinned: Optional[int] = None,
        max_pinned: Optional[int] = None,
        max_shared_static: Optional[int] = None,
        max_private_static: Optional[int] = None,
        max_map_chars: int = DEFAULT_WAKEUP_MAP_MAX_CHARS,
        lounge_limit: int = 3,
        private_limit: int = 4,
        pin_line_max_chars: int = DEFAULT_WAKEUP_PIN_LINE_MAX_CHARS,
        include_map: bool = True,
        include_health_signal: bool = True,
        exclude_paths: Optional[List[str] | Tuple[str, ...]] = None,
        lounge_rooms: Optional[List[str] | Tuple[str, ...]] = None,
        floor_digest_mode: bool = False,
        min_personal_ratio: float = 0.0,
    ) -> Dict[str, Any]:
        """Builds L0/L1 boot summary. Pure filter inputs preserve Layer 1 isolation (#53)."""
        pid = self.registry.resolve_persona_id(persona)
        p_scope = None if pid == self.registry.shared_scope else f"persona:{pid}"
        scopes = self.registry.allowed_scopes(pid, "default")
        shared_scope = self.registry.shared_scope

        # Normalize optional blacklist (`wing` or `wing/room`), strictly pure without reading meta.json
        excl_wings: set[str] = set()
        excl_paths: set[str] = set()
        if exclude_paths:
            for raw_p in exclude_paths:
                norm_p = str(raw_p or "").strip().lower().replace("\\", "/").strip("/")
                if not norm_p:
                    continue
                if "/" in norm_p:
                    excl_paths.add(norm_p)
                else:
                    excl_wings.add(norm_p)

        def _is_sync_entry(row: Any) -> bool:
            title_low = str(row["title"] or "").lower()
            if "[sync]" in title_low:
                return True
            try:
                tags_raw = str(row["tags"] or "")
            except (IndexError, KeyError):
                tags_raw = ""
            return "sync" in {t.strip().lower() for t in tags_raw.split(",") if t.strip()}

        def _should_exclude(row: Any) -> bool:
            if not excl_wings and not excl_paths:
                return False
            if row["scope"] != shared_scope:
                return False
            wing = str(row["wing"] or "").strip().lower()
            room = str(row["room"] or "").strip().lower()
            path_key = f"{wing}/{room}"
            # Explicit room path blacklist (e.g., `lounge/dev`) hides technical dev logs even with [SYNC]
            if path_key in excl_paths:
                return True
            # Floor bypass: shared pinned, importance>=5 constitutional rules, and non-lounge/dev [SYNC]
            if int(row["pinned"] or 0) == 1 or int(row["importance"] or 0) >= 5:
                return False
            if _is_sync_entry(row):
                return False
            return wing in excl_wings

        shared_id = self.get_identity(shared_scope)
        persona_id = self.get_identity(p_scope) if p_scope else None

        slices = self._query_l1_slices(
            pid=pid,
            p_scope=p_scope,
            scopes=scopes,
            max_highlights=max_highlights,
            lounge_limit=lounge_limit,
            private_limit=private_limit,
            lounge_rooms=lounge_rooms,
            excl_wings=excl_wings,
            excl_paths=excl_paths,
            for_split=False,
        )

        shared_pinned = slices["shared_pinned"]
        shared_imp5_unpinned = slices["shared_imp5_unpinned"]
        shared_static = slices["shared_static"]
        shared_dynamic = slices["shared_dynamic"]
        private_pinned = slices["private_pinned"]
        private_imp5_unpinned = slices["private_imp5_unpinned"]
        private_static = slices["private_static"]
        private_dynamic = slices["private_dynamic"]

        shared_anchors = shared_static + shared_dynamic
        private_anchors = private_static + private_dynamic
        total_anchors = shared_anchors + private_anchors
        pinned_count = shared_pinned + private_pinned

        legacy_pin_mode, eff_shared_pin_cap, eff_private_pin_cap, eff_total_pin_cap = _resolve_pin_limits(
            max_shared_pinned=max_shared_pinned,
            max_private_pinned=max_private_pinned,
            max_pinned=max_pinned,
        )
        eff_shared_static_cap, eff_private_static_cap = _resolve_static_limits(
            max_shared_static=max_shared_static,
            max_private_static=max_private_static,
        )
        shared_pinned_overflow = max(0, shared_pinned - eff_shared_pin_cap)
        private_pinned_overflow = max(0, private_pinned - eff_private_pin_cap)
        shared_static_overflow = max(0, shared_static - eff_shared_static_cap)
        private_static_overflow = max(0, private_static - eff_private_static_cap)
        anchor_overflow = shared_static_overflow + private_static_overflow
        if legacy_pin_mode:
            pinned_overflow = max(0, pinned_count - eff_total_pin_cap)
        else:
            pinned_overflow = shared_pinned_overflow + private_pinned_overflow

        # Hard invariants ONLY (dynamic unpinned imp=4 accumulation NEVER triggers HEALTH[crowded])
        health_parts: List[str] = []
        if legacy_pin_mode:
            if pinned_overflow > 0:
                health_parts.append(
                    f"pinned={pinned_count}/{eff_total_pin_cap} [S:{shared_pinned} P:{private_pinned}]"
                )
        else:
            if shared_pinned_overflow > 0:
                health_parts.append(f"S_pin={shared_pinned}/{eff_shared_pin_cap}")
            if private_pinned_overflow > 0:
                health_parts.append(f"P_pin={private_pinned}/{eff_private_pin_cap}")
        if shared_static_overflow > 0:
            health_parts.append(f"S_static={shared_static}/{eff_shared_static_cap}")
        if private_static_overflow > 0:
            health_parts.append(f"P_static={private_static}/{eff_private_static_cap}")

        health_warning = (
            f"HEALTH[crowded]: {', '.join(health_parts)} (S:council/P:self)"
            if health_parts
            else ""
        )
        health_line = health_warning if include_health_signal else ""

        private_rows = slices["private_rows"]
        recent_lounge = [
            m for m in slices["recent_lounge_raw"] if not _should_exclude(m)
        ][: max(0, int(lounge_limit))]
        shared_static_filtered = [
            h for h in slices["shared_static_rows"] if not _should_exclude(h)
        ]
        private_static_extra = slices["private_static_extra_rows"]
        shared_dynamic_filtered = [
            h for h in slices["shared_dynamic_rows"] if not _should_exclude(h)
        ][: max(0, int(max_highlights))]
        private_dynamic_rows = slices["private_dynamic_rows"]

        rooms_raw = self.map_palace(persona=pid) if include_map else []
        if excl_wings or excl_paths:
            rooms = [
                r
                for r in rooms_raw
                if not (
                    r["scope"] == shared_scope
                    and (
                        str(r["wing"] or "").lower() in excl_wings
                        or f"{str(r['wing'] or '').lower()}/{str(r['room'] or '').lower()}" in excl_paths
                    )
                )
            ]
        else:
            rooms = rooms_raw

        eff_map_cap = int(max_map_chars)
        if max_chars > 0 and eff_map_cap > 0:
            eff_map_cap = min(eff_map_cap, max_chars)
        map_line, map_folded_count = _format_compact_map_line(
            rooms,
            shared_scope=shared_scope,
            max_chars=eff_map_cap,
        )

        base_lines: List[str] = [f"[LOCI WAKEUP | persona={pid}]"]
        if shared_id and shared_id.get("summary"):
            base_lines.append(f"L0[shared]: {shared_id['summary']}")
        if persona_id and persona_id.get("summary"):
            base_lines.append(f"L0[{pid}]: {persona_id['summary']}")
        base_text = "\n".join(base_lines)

        def _digest_title(raw_title: Any, max_len: int = 56) -> str:
            t = str(raw_title or "").strip()
            if floor_digest_mode and len(t) > max_len:
                return t[: max_len - 1].rstrip() + "…"
            return t

        lounge_items = [
            f"- #{m['id']}[{m['room']}|{m['author']}] {_digest_title(m['title'])}"
            for m in recent_lounge
        ]
        safe_pin_line_cap = max(0, int(pin_line_max_chars))
        private_items = [
            _format_l1_entry(
                f"- #{p['id']}[P{'*' if p['pinned'] else ''}|{p['wing']}/{p['room']}] {_digest_title(p['title'])}",
                is_pinned=(bool(p["pinned"]) or int(p["importance"] or 0) >= 5),
                pin_line_max_chars=safe_pin_line_cap,
            )
            for p in private_rows
        ]
        private_visible_dyn = sum(
            1 for p in private_rows if int(p["pinned"] or 0) == 0 and int(p["importance"] or 0) == 4
        )

        # Core static anchors (must stay visible) vs elastic dynamic imp=4 anchors (fill remaining budget)
        core_anchor_rows = list(shared_static_filtered) + list(private_static_extra)
        core_anchor_items = [
            _format_l1_entry(
                f"- #{h['id']}[{'S' if h['scope'] == shared_scope else 'P'}{'*' if h['pinned'] else ''}|{h['wing']}/{h['room']}] {_digest_title(h['title'], 44)}",
                is_pinned=True,  # cap both pinned=1 and unpinned imp=5 display lines at 100 chars
                pin_line_max_chars=safe_pin_line_cap,
            )
            for h in core_anchor_rows
        ]

        # Interleave/rank elastic dynamic candidates deterministically (`updated_at` already DESC, `id` DESC)
        elastic_rows = list(shared_dynamic_filtered) + list(private_dynamic_rows)
        elastic_items = [
            f"- #{h['id']}[{'S' if h['scope'] == shared_scope else 'P'}|{h['wing']}/{h['room']}] {_digest_title(h['title'], 44)}"
            for h in elastic_rows[: max(0, int(max_highlights))]
        ]
        all_anchor_items = core_anchor_items + elastic_items

        # Core measurement (excludes elastic dynamic imp=4 so accumulation never triggers wakeup_truncated)
        core_sections: List[str] = [base_text]
        if lounge_items:
            core_sections.append("L1[lounge]:\n" + "\n".join(lounge_items))
        if private_items:
            core_sections.append(f"L1[private:{pid}]:\n" + "\n".join(private_items))
        if core_anchor_items:
            core_sections.append("L1[anchors]:\n" + "\n".join(core_anchor_items))
        if map_line:
            core_sections.append(map_line)
        if health_line:
            core_sections.append(health_line)
        core_text = "\n".join(core_sections)
        core_chars = len(core_text)

        unclipped_sections: List[str] = [base_text]
        if lounge_items:
            unclipped_sections.append("L1[lounge]:\n" + "\n".join(lounge_items))
        if private_items:
            unclipped_sections.append(f"L1[private:{pid}]:\n" + "\n".join(private_items))
        if all_anchor_items:
            unclipped_sections.append("L1[anchors]:\n" + "\n".join(all_anchor_items))
        if map_line:
            unclipped_sections.append(map_line)
        if health_line:
            unclipped_sections.append(health_line)
        unclipped_chars = len("\n".join(unclipped_sections))

        elastic_included = 0
        if max_chars <= 0:
            text = "\n".join(unclipped_sections)
            elastic_included = len(elastic_items)
        elif core_chars <= max_chars:
            # Core fits intact -> greedily fill remaining Python-char budget with elastic dynamic imp=4 items
            rem_budget = max_chars - core_chars
            chosen_elastic: List[str] = []
            if elastic_items and rem_budget > 0:
                header_overhead = 0 if core_anchor_items else len("\nL1[anchors]:")
                used_extra = header_overhead
                total_el = len(elastic_items)
                for idx, line in enumerate(elastic_items):
                    rem_after = total_el - (idx + 1)
                    note_reserve = len(f"\n- ...({rem_after}건 생략)") if rem_after > 0 else 0
                    needed = 1 + len(line)
                    if used_extra + needed + note_reserve <= rem_budget:
                        chosen_elastic.append(line)
                        used_extra += needed
                    else:
                        break
                elastic_included = len(chosen_elastic)
                omitted_el = total_el - elastic_included
                if chosen_elastic and omitted_el > 0:
                    note_line = f"- ...({omitted_el}건 생략)"
                    if used_extra + 1 + len(note_line) <= rem_budget:
                        chosen_elastic.append(note_line)

            packed_ok: List[str] = [base_text]
            if lounge_items:
                packed_ok.append("L1[lounge]:\n" + "\n".join(lounge_items))
            if private_items:
                packed_ok.append(f"L1[private:{pid}]:\n" + "\n".join(private_items))
            combined_anchors = core_anchor_items + chosen_elastic
            if combined_anchors:
                packed_ok.append("L1[anchors]:\n" + "\n".join(combined_anchors))
            if map_line:
                packed_ok.append(map_line)
            if health_line:
                packed_ok.append(health_line)
            text = "\n".join(packed_ok)
            if len(text) > max_chars:
                # Defensive guard should never trigger under exact overhead math
                text = core_text
                elastic_included = 0
        else:
            # Core itself exceeds max_chars -> guaranteed slot allocation fallback
            if len(base_text) + 32 >= max_chars:
                cut = max(1, max_chars - 18)
                text = core_text[:cut] + "\n...(budget trim)"
            else:
                remaining = max_chars - len(base_text)
                has_lounge = bool(lounge_items)
                has_private = bool(private_items)
                has_anchors = bool(all_anchor_items)

                lounge_full_len = (len("L1[lounge]:\n") + sum(len(x) + 1 for x in lounge_items)) if has_lounge else 0
                private_full_len = (
                    len(f"L1[private:{pid}]:\n") + sum(len(x) + 1 for x in private_items)
                ) if has_private else 0

                if min_personal_ratio > 0.0 and (has_lounge or has_private):
                    personal_floor = int(remaining * max(0.0, min(0.75, float(min_personal_ratio))))
                    lp_pool = max(personal_floor, int(remaining * 0.65) if has_anchors else remaining)
                else:
                    anchor_floor = int(remaining * 0.28) if has_anchors else 0
                    lp_pool = max(0, remaining - anchor_floor)

                if has_lounge and has_private:
                    lounge_budget = min(lounge_full_len, max(120, lp_pool // 2))
                    private_budget = min(private_full_len, max(120, lp_pool - lounge_budget))
                    if lounge_budget + private_budget > lp_pool and lp_pool > 0:
                        half = lp_pool // 2
                        lounge_budget = min(lounge_full_len, half)
                        private_budget = min(private_full_len, lp_pool - lounge_budget)
                elif has_lounge:
                    lounge_budget = min(lounge_full_len, lp_pool)
                    private_budget = 0
                elif has_private:
                    lounge_budget = 0
                    private_budget = min(private_full_len, lp_pool)
                else:
                    lounge_budget = 0
                    private_budget = 0

                packed_sections: List[str] = [base_text]
                used_chars = len(base_text)

                if has_lounge and lounge_budget > 0:
                    sec_l = self._pack_section("L1[lounge]:", lounge_items, lounge_budget - 1)
                    if sec_l:
                        packed_sections.append(sec_l)
                        used_chars += 1 + len(sec_l)

                if has_private and private_budget > 0:
                    sec_p = self._pack_section(f"L1[private:{pid}]:", private_items, private_budget - 1)
                    if sec_p:
                        packed_sections.append(sec_p)
                        used_chars += 1 + len(sec_p)

                rem_for_anchors = max_chars - used_chars - 1
                health_reserve = (
                    (1 + len(health_line))
                    if (health_line and rem_for_anchors > len(health_line) + 90)
                    else 0
                )
                if has_anchors and (rem_for_anchors - health_reserve) > 24:
                    avail_for_a_and_map = rem_for_anchors - health_reserve
                    map_reserve = (
                        (1 + len(map_line))
                        if (map_line and avail_for_a_and_map > len(map_line) + 140)
                        else 0
                    )
                    sec_a = self._pack_section("L1[anchors]:", all_anchor_items, avail_for_a_and_map - map_reserve)
                    if sec_a:
                        packed_sections.append(sec_a)
                        used_chars += 1 + len(sec_a)
                        elastic_included = sum(1 for ln in elastic_items if ln in sec_a)

                health_tail_reserve = (1 + len(health_line)) if health_reserve > 0 else 0
                if map_line and used_chars + 1 + len(map_line) + health_tail_reserve <= max_chars:
                    packed_sections.append(map_line)
                    used_chars += 1 + len(map_line)

                if health_line and used_chars + 1 + len(health_line) <= max_chars:
                    packed_sections.append(health_line)
                    used_chars += 1 + len(health_line)

                text = "\n".join(packed_sections)
                if len(text) > max_chars:
                    text = text[: max(1, max_chars - 18)] + "\n...(budget trim)"

        dynamic_total = shared_dynamic + private_dynamic
        dynamic_visible = min(dynamic_total, private_visible_dyn + elastic_included)
        dynamic_graduated = max(0, dynamic_total - dynamic_visible)

        return {
            "persona": pid,
            "scopes": scopes,
            "text": text,
            "char_count": len(text),
            "core_chars": core_chars,
            "unclipped_chars": unclipped_chars,
            "map_chars": len(map_line),
            "map_folded_count": map_folded_count,
            "approx_tokens": estimate_tokens(text),
            "token_estimator": TOKEN_ESTIMATOR_VERSION,
            "highlights_count": len(all_anchor_items),
            "private_count": len(private_rows),
            "lounge_count": len(recent_lounge),
            "room_count": len(rooms),
            "anchor_total": total_anchors,
            "anchor_overflow": anchor_overflow,
            "shared_anchor_count": shared_anchors,
            "private_anchor_count": private_anchors,
            "shared_static_count": shared_static,
            "private_static_count": private_static,
            "shared_imp5_unpinned_count": shared_imp5_unpinned,
            "private_imp5_unpinned_count": private_imp5_unpinned,
            "shared_dynamic_count": shared_dynamic,
            "private_dynamic_count": private_dynamic,
            "dynamic_visible_count": dynamic_visible,
            "dynamic_graduated_count": dynamic_graduated,
            "max_shared_static": eff_shared_static_cap,
            "max_private_static": eff_private_static_cap,
            "shared_static_overflow": shared_static_overflow,
            "private_static_overflow": private_static_overflow,
            "pinned_count": pinned_count,
            "shared_pinned_count": shared_pinned,
            "private_pinned_count": private_pinned,
            "max_shared_pinned": eff_shared_pin_cap,
            "max_private_pinned": eff_private_pin_cap,
            "shared_pinned_overflow": shared_pinned_overflow,
            "private_pinned_overflow": private_pinned_overflow,
            "pinned_overflow": pinned_overflow,
            "health_warning": health_warning,
            "health_signal_included": bool(health_line and health_line in text),
        }

    def wakeup_split(
        self,
        *,
        persona: Optional[str] = None,
        max_static_tokens: int = 800,
        max_dynamic_tokens: int = 700,
        max_highlights: int = 12,
        lounge_limit: int = 3,
        private_limit: int = 4,
        pin_line_max_chars: int = DEFAULT_WAKEUP_PIN_LINE_MAX_CHARS,
        include_map: bool = True,
        max_map_chars: int = DEFAULT_WAKEUP_MAP_MAX_CHARS,
        lounge_rooms: Optional[List[str] | Tuple[str, ...]] = None,
    ) -> Dict[str, Any]:
        """Returns deterministic `static_text` and volatile `dynamic_text` wakeup fragments.

        `static_text` includes ONLY L0 identities and `pinned=1` drawers ordered strictly by
        `(scope ASC, id ASC)` (zero `updated_at` / lounge / room-count drift) so prefix caches
        stay byte-identical across turns and midnight boundaries.
        """
        pid = self.registry.resolve_persona_id(persona)
        p_scope = None if pid == self.registry.shared_scope else f"persona:{pid}"
        scopes = self.registry.allowed_scopes(pid, "default")
        shared_scope = self.registry.shared_scope
        safe_pin_line_cap = max(0, int(pin_line_max_chars))

        shared_id = self.get_identity(shared_scope)
        persona_id = self.get_identity(p_scope) if p_scope else None

        slices = self._query_l1_slices(
            pid=pid,
            p_scope=p_scope,
            scopes=scopes,
            max_highlights=max_highlights,
            lounge_limit=lounge_limit,
            private_limit=private_limit,
            lounge_rooms=lounge_rooms,
            excl_wings=set(),
            excl_paths=set(),
            for_split=True,
        )

        pinned_rows = slices["static_pinned_rows"]
        pinned_ids = {int(r["id"]) for r in pinned_rows}

        static_lines: List[str] = [f"[LOCI WAKEUP STATIC | persona={pid}]"]
        if shared_id and shared_id.get("summary"):
            static_lines.append(f"L0[shared]: {shared_id['summary']}")
        if persona_id and persona_id.get("summary"):
            static_lines.append(f"L0[{pid}]: {persona_id['summary']}")

        static_pins = [
            _format_l1_entry(
                f"- #{r['id']}[{'S' if r['scope'] == shared_scope else 'P'}*|{r['wing']}/{r['room']}] {r['title']}",
                is_pinned=True,
                pin_line_max_chars=safe_pin_line_cap,
            )
            for r in pinned_rows
        ]
        if static_pins:
            static_lines.append("L1[anchors:static]:\n" + "\n".join(static_pins))

        static_raw = "\n".join(static_lines).replace("\r\n", "\n").replace("\r", "\n").strip()
        if max_static_tokens > 0:
            static_res = truncate_text_to_tokens(static_raw, max_static_tokens)
            static_text = static_res["text"]
            static_tokens = int(static_res["final_tokens"])
        else:
            static_text = static_raw
            static_tokens = estimate_tokens(static_raw)

        # Dynamic fragment: volatile lounge, non-pinned recent private, orthogonal active anchors, compact MAP
        recent_lounge = slices["recent_lounge_raw"][: max(0, int(lounge_limit))]
        private_rows = slices["private_rows"]
        dyn_private_ids = slices["private_ids"]

        unpinned_shared_imp5 = [
            r for r in slices["shared_static_rows"] if int(r["pinned"] or 0) == 0
        ]
        unpinned_private_imp5 = [
            r for r in slices["private_static_extra_rows"] if int(r["pinned"] or 0) == 0
        ]
        active_highlights = (
            unpinned_shared_imp5
            + unpinned_private_imp5
            + list(slices["shared_dynamic_rows"])
            + list(slices["private_dynamic_rows"])
        )[: max(0, int(max_highlights))]

        dyn_sections: List[str] = []
        if recent_lounge:
            lounge_items = [
                f"- #{m['id']}[{m['room']}|{m['author']}] {m['title']}"
                for m in recent_lounge
            ]
            dyn_sections.append("L1[lounge]:\n" + "\n".join(lounge_items))
        if private_rows:
            priv_items = [
                f"- #{p['id']}[P|{p['wing']}/{p['room']}] {p['title']}"
                for p in private_rows
                if int(p["id"]) not in pinned_ids
            ]
            if priv_items:
                dyn_sections.append(f"L1[private:{pid}:recent]:\n" + "\n".join(priv_items))
        active_items = [
            f"- #{h['id']}[{'S' if h['scope'] == shared_scope else 'P'}|{h['wing']}/{h['room']}] {h['title']}"
            for h in active_highlights
            if int(h["id"]) not in pinned_ids and int(h["id"]) not in dyn_private_ids
        ]
        if active_items:
            dyn_sections.append("L1[anchors:active]:\n" + "\n".join(active_items))

        rooms = self.map_palace(persona=pid) if include_map else []
        if rooms:
            map_line, _folded = _format_compact_map_line(
                rooms,
                shared_scope=shared_scope,
                max_chars=max_map_chars,
            )
            if map_line:
                dyn_sections.append(map_line)

        dyn_raw = "\n".join(dyn_sections).replace("\r\n", "\n").replace("\r", "\n").strip()
        if max_dynamic_tokens > 0:
            dyn_res = truncate_text_to_tokens(dyn_raw, max_dynamic_tokens)
            dynamic_text = dyn_res["text"]
            dynamic_tokens = int(dyn_res["final_tokens"])
        else:
            dynamic_text = dyn_raw
            dynamic_tokens = estimate_tokens(dyn_raw)

        return {
            "persona": pid,
            "scopes": scopes,
            "static_text": static_text,
            "dynamic_text": dynamic_text,
            "static_tokens": static_tokens,
            "dynamic_tokens": dynamic_tokens,
            "static_pinned_ids": sorted(pinned_ids),
            "token_estimator": TOKEN_ESTIMATOR_VERSION,
        }

    # ------------------------------------------------------------------
    # L2 Room Listing & L3 Hybrid Recall & Full Drawer Get
    # ------------------------------------------------------------------

    def list_room(
        self,
        *,
        persona: Optional[str] = None,
        wing: Optional[str] = None,
        room: Optional[str] = None,
        scope_mode: str = "default",
        limit: int = 15,
        include_body: bool = False,
        max_body_chars: int = 240,
        include_superseded: bool = False,
        include_archived: bool = False,
        explain: bool = False,
        now: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        scopes = self.registry.allowed_scopes(persona, scope_mode)
        placeholders = ",".join("?" for _ in scopes)
        where = [f"scope IN ({placeholders})"]
        params: List[Any] = list(scopes)
        allowed_statuses = ["active"]
        if include_superseded:
            allowed_statuses.append("superseded")
        if include_archived:
            allowed_statuses.append("archived")
        status_ph = ",".join("?" for _ in allowed_statuses)
        where.append(f"status IN ({status_ph})")
        params.extend(allowed_statuses)
        if wing:
            where.append("wing = ?")
            params.append(str(wing).strip())
        if room:
            where.append("room = ?")
            params.append(str(room).strip())
        params.append(max(1, min(100, int(limit or 15))))

        rows = self.storage.conn.execute(
            f"""
            SELECT id, scope, wing, room, hall, author, source_app, title,
                   body_compressed, tags, importance, pinned, status, superseded_by,
                   created_at, updated_at, last_accessed_at, access_count
            FROM drawers
            WHERE {' AND '.join(where)}
            ORDER BY pinned DESC, importance DESC, updated_at DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

        now_ts = resolve_now_timestamp(now) if explain else 0.0
        results: List[Dict[str, Any]] = []
        for r in rows:
            item: Dict[str, Any] = {
                "id": int(r["id"]),
                "scope": r["scope"],
                "wing": r["wing"],
                "room": r["room"],
                "hall": r["hall"],
                "author": r["author"],
                "source_app": r["source_app"],
                "title": r["title"],
                "tags": r["tags"],
                "importance": int(r["importance"]),
                "pinned": bool(r["pinned"]),
                "status": r["status"],
                "superseded_by": r["superseded_by"],
                "updated_at": r["updated_at"],
                "access_count": int(r["access_count"] or 0),
                "last_accessed_at": r["last_accessed_at"],
            }
            if include_body:
                item["body"] = trim_text(decompress_text(r["body_compressed"]), max_body_chars)
            if explain:
                vit = compute_drawer_vitality(r, now=now_ts)
                item["explain"] = {
                    "match_source": "room_list",
                    "matched_tokens": [],
                    "text_score": 0.0,
                    "importance_bonus": round(int(r["importance"] or 3) * 0.35, 3),
                    "vitality_bonus": round(float(vit["vitality"]), 3),
                    "pin_bonus": 0.8 if r["pinned"] else 0.0,
                    "total_score": round(
                        int(r["importance"] or 3) * 0.35
                        + float(vit["vitality"])
                        + (0.8 if r["pinned"] else 0.0),
                        3,
                    ),
                    "age_days": vit["age_days"],
                    "access_count": vit["access_count"],
                    "half_life_days": vit["half_life_days"],
                    "vitality": vit["vitality"],
                    "protected": vit["protected"],
                    "protection_reason": vit["protection_reason"],
                    "superseded": str(r["status"]) == "superseded",
                }
            results.append(item)
        return results

    def recall(
        self,
        *,
        persona: Optional[str] = None,
        query: str = "",
        wing: Optional[str] = None,
        room: Optional[str] = None,
        hall: Optional[str] = None,
        scope_mode: str = "default",
        limit: int = 5,
        max_body_chars: int = 280,
        include_superseded: bool = False,
        include_archived: bool = False,
        explain: bool = False,
        now: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        q = str(query or "").strip()
        if not q:
            return self.list_room(
                persona=persona,
                wing=wing,
                room=room,
                scope_mode=scope_mode,
                limit=limit,
                include_body=True,
                max_body_chars=max_body_chars,
                include_superseded=include_superseded,
                include_archived=include_archived,
                explain=explain,
                now=now,
            )
        scopes = self.registry.allowed_scopes(persona, scope_mode)
        return hybrid_search(
            self.storage,
            scopes=scopes,
            query=q,
            wing=wing,
            room=room,
            hall=hall,
            limit=limit,
            max_body_chars=max_body_chars,
            include_superseded=include_superseded,
            explain=explain,
            now=now,
        )

    def preview_decay(
        self,
        *,
        persona: Optional[str] = None,
        scope_mode: str = "default",
        stale_days: float = 90.0,
        max_vitality: float = 0.35,
        max_importance: int = 3,
        limit: int = 50,
        now: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Read-only preview of low-vitality archiving candidates (never mutates DB)."""
        pid = self.registry.resolve_persona_id(persona)
        scopes = self.registry.allowed_scopes(pid, scope_mode)
        placeholders = ",".join("?" for _ in scopes)
        rows = self.storage.conn.execute(
            f"""
            SELECT id, scope, wing, room, hall, author, title, tags,
                   importance, pinned, status, created_at, updated_at,
                   last_accessed_at, access_count
            FROM drawers
            WHERE scope IN ({placeholders})
              AND status = 'active'
              AND wing != 'lounge'
            ORDER BY updated_at ASC, id ASC
            """,
            scopes,
        ).fetchall()

        now_ts = resolve_now_timestamp(now)
        min_days = max(0.0, float(stale_days))
        vit_cap = max(0.0, min(1.0, float(max_vitality)))
        imp_cap = max(1, min(5, int(max_importance)))
        max_items = max(1, min(200, int(limit or 50)))

        protected_count = 0
        high_importance_skipped = 0
        candidates: List[Dict[str, Any]] = []

        for r in rows:
            vit = compute_drawer_vitality(r, now=now_ts)
            if vit["protected"]:
                protected_count += 1
                continue
            if int(r["importance"] or 3) > imp_cap:
                high_importance_skipped += 1
                continue
            if vit["age_days"] >= min_days and vit["vitality"] <= vit_cap:
                candidates.append(
                    {
                        "id": int(r["id"]),
                        "scope": r["scope"],
                        "wing": r["wing"],
                        "room": r["room"],
                        "hall": r["hall"],
                        "title": r["title"],
                        "tags": r["tags"],
                        "importance": int(r["importance"]),
                        "age_days": vit["age_days"],
                        "access_count": vit["access_count"],
                        "half_life_days": vit["half_life_days"],
                        "vitality": vit["vitality"],
                        "updated_at": r["updated_at"],
                        "last_accessed_at": r["last_accessed_at"],
                        "reason": (
                            f"age={vit['age_days']}d >= {min_days:g}d, "
                            f"vitality={vit['vitality']:.3f} <= {vit_cap:.2f}, "
                            f"imp={int(r['importance'])} <= {imp_cap}"
                        ),
                    }
                )

        candidates.sort(key=lambda item: (item["vitality"], -item["age_days"], item["id"]))
        return {
            "read_only_preview": True,
            "persona": pid,
            "scopes": list(scopes),
            "l0_identities_protected": True,
            "scanned_active_count": len(rows),
            "protected_count": protected_count,
            "high_importance_skipped": high_importance_skipped,
            "candidate_count": len(candidates),
            "thresholds": {
                "stale_days": min_days,
                "max_vitality": vit_cap,
                "max_importance": imp_cap,
            },
            "candidates": candidates[:max_items],
        }

    def get_drawer(
        self,
        drawer_id: int,
        *,
        persona: Optional[str] = None,
        allow_cross_scope: bool = False,
    ) -> Optional[Dict[str, Any]]:
        row = self.storage.conn.execute(
            "SELECT * FROM drawers WHERE id = ?",
            (int(drawer_id),),
        ).fetchone()
        if not row:
            return None
        if not allow_cross_scope:
            allowed = self.registry.allowed_scopes(persona, "default")
            if row["scope"] not in allowed:
                return None
        rels = self.storage.conn.execute(
            "SELECT from_id, to_id, rel_type, created_at FROM relations WHERE from_id = ? OR to_id = ?",
            (int(row["id"]), int(row["id"])),
        ).fetchall()
        return {
            "id": int(row["id"]),
            "scope": row["scope"],
            "wing": row["wing"],
            "room": row["room"],
            "hall": row["hall"],
            "author": row["author"],
            "source_app": row["source_app"],
            "title": row["title"],
            "body": decompress_text(row["body_compressed"]),
            "body_bytes": int(row["body_bytes"]),
            "compressed_bytes": len(row["body_compressed"]) if row["body_compressed"] else 0,
            "tags": row["tags"],
            "importance": int(row["importance"]),
            "pinned": bool(row["pinned"]),
            "status": row["status"],
            "superseded_by": row["superseded_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "access_count": int(row["access_count"]),
            "relations": [dict(x) for x in rels],
        }

    def stats(self) -> Dict[str, Any]:
        return self.storage.stats()

    def compact(self) -> Dict[str, Any]:
        return self.storage.compact()

    def backup(
        self,
        backup_dir: Optional[Path | str] = None,
        *,
        label: str = "manual",
        keep: int = DEFAULT_BACKUP_KEEP,
        verify: bool = True,
    ) -> Dict[str, Any]:
        return backup_sqlite_db(
            self.storage.db_path,
            backup_dir=backup_dir,
            label=label,
            keep=keep,
            verify=verify,
        )

    # ------------------------------------------------------------------
    # Read-Only Health Diagnostics (Scaling & Hygiene Audit)
    # ------------------------------------------------------------------

    def doctor(
        self,
        *,
        persona: Optional[str] = None,
        max_chars: int = DEFAULT_WAKEUP_MAX_CHARS,
        max_highlights: int = 12,
        max_shared_pinned: Optional[int] = None,
        max_private_pinned: Optional[int] = None,
        max_pinned: Optional[int] = None,
        max_shared_static: Optional[int] = None,
        max_private_static: Optional[int] = None,
        max_map_chars: int = DEFAULT_WAKEUP_MAP_MAX_CHARS,
        max_rooms: int = 20,
        body_scan_limit: int = 300,
    ) -> Dict[str, Any]:
        """Read-only diagnostics for scaling bottlenecks, search blindspots, and DB integrity."""
        pid = self.registry.resolve_persona_id(persona)
        p_scope = None if pid == self.registry.shared_scope else f"persona:{pid}"
        scopes = self.registry.allowed_scopes(pid, "default")
        placeholders = ",".join("?" for _ in scopes)
        conn = self.storage.conn
        shared_scope = self.registry.shared_scope

        findings: List[Dict[str, Any]] = []
        advisories: List[Dict[str, Any]] = []

        # 1. SQLite structural integrity, FTS5 integrity, version compatibility & freelist
        qc_rows = conn.execute("PRAGMA quick_check").fetchall()
        qc_values = [str(r[0]) for r in qc_rows] if qc_rows else ["unknown"]
        integrity_ok = qc_values == ["ok"]
        if not integrity_ok:
            findings.append(
                {
                    "level": "critical",
                    "code": "sqlite_integrity",
                    "message": f"SQLite quick_check failed: {', '.join(qc_values[:3])}",
                    "hint": "DB 파일을 백업한 뒤 복구 또는 재생성을 진행하십시오.",
                }
            )

        fts_ok, fts_detail = check_fts5_integrity(conn)
        if not fts_ok:
            findings.append(
                {
                    "level": "critical",
                    "code": "fts5_integrity",
                    "message": f"FTS5 integrity check failed: {fts_detail}",
                    "hint": "백업 스냅샷을 확인한 뒤 FTS5 역색인 재구축 또는 복원을 진행하십시오.",
                }
            )

        sqlite_caps = self.storage.inspect_sqlite_capabilities()
        if not sqlite_caps["contentless_compat_ok"]:
            findings.append(
                {
                    "level": "critical",
                    "code": "sqlite_contentless_compat",
                    "message": (
                        f"현재 SQLite {sqlite_caps['sqlite_version']}은 3.43 미만이지만 "
                        "DB의 drawers_fts가 contentless_delete=1 옵션을 사용 중입니다."
                    ),
                    "hint": "Python/SQLite를 3.43 이상으로 업그레이드하거나 백업에서 호환 모드로 재생성하십시오.",
                }
            )
        if not sqlite_caps["trigram_compat_ok"]:
            findings.append(
                {
                    "level": "critical",
                    "code": "sqlite_trigram_compat",
                    "message": (
                        f"현재 SQLite {sqlite_caps['sqlite_version']}은 3.34 미만이지만 "
                        "DB의 drawers_fts가 trigram 토크나이저를 사용 중입니다."
                    ),
                    "hint": "SQLite 3.34 이상 환경에서 열거나 unicode61 호환 DB로 재생성하십시오.",
                }
            )
        if sqlite_caps["read_only"]:
            findings.append(
                {
                    "level": "warn",
                    "code": "schema_downgrade_guard",
                    "message": (
                        f"DB schema_version={sqlite_caps['db_schema_version']}이 "
                        f"코드 지원 버전({sqlite_caps['code_schema_version']})보다 높아 읽기 전용 보호가 활성화되었습니다."
                    ),
                    "hint": "Method of Loci 실행 프로세스를 최신 버전으로 일괄 재시작하십시오.",
                }
            )

        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        freelist_count = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        reclaimable_bytes = freelist_count * page_size

        # 2. Global & scoped counts
        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM drawers GROUP BY status"
        ).fetchall()
        global_counts = {str(r["status"]): int(r["cnt"]) for r in status_rows}
        total_drawers = sum(global_counts.values())
        active_global = global_counts.get("active", 0)
        superseded_global = global_counts.get("superseded", 0)
        archived_global = global_counts.get("archived", 0)
        superseded_ratio = round(superseded_global / max(1, total_drawers), 3)

        scoped_active = int(
            conn.execute(
                f"SELECT COUNT(*) FROM drawers WHERE scope IN ({placeholders}) AND status = 'active'",
                scopes,
            ).fetchone()[0]
        )

        # 3. L1 static anchor invariants (mutually exclusive 3-way partition; dynamic imp=4 graduates to L2)
        legacy_pin_mode, eff_shared_pin_cap, eff_private_pin_cap, eff_total_pin_cap = _resolve_pin_limits(
            max_shared_pinned=max_shared_pinned,
            max_private_pinned=max_private_pinned,
            max_pinned=max_pinned,
        )
        eff_shared_static_cap, eff_private_static_cap = _resolve_static_limits(
            max_shared_static=max_shared_static,
            max_private_static=max_private_static,
        )

        # Fetch static rows with #97 SQL CASE masking so private wing/room/title never leave SQLite
        shared_static_rows = conn.execute(
            """
            SELECT id, scope, wing, room, hall, title, importance, pinned
            FROM drawers
            WHERE scope = ?
              AND status = 'active'
              AND wing != 'lounge'
              AND (pinned = 1 OR importance = 5)
            ORDER BY pinned DESC, importance DESC, updated_at DESC, id DESC
            """,
            (shared_scope,),
        ).fetchall()
        private_static_rows = (
            conn.execute(
                """
                SELECT id, scope, hall, importance, pinned
                FROM drawers
                WHERE scope = ?
                  AND status = 'active'
                  AND wing != 'lounge'
                  AND (pinned = 1 OR importance = 5)
                ORDER BY pinned DESC, importance DESC, updated_at DESC, id DESC
                """,
                (p_scope,),
            ).fetchall()
            if p_scope
            else []
        )

        shared_pinned_count = sum(1 for r in shared_static_rows if int(r["pinned"]) == 1)
        shared_imp5_unpinned_count = sum(1 for r in shared_static_rows if int(r["pinned"]) == 0)
        shared_static_count = len(shared_static_rows)
        private_pinned_count = sum(1 for r in private_static_rows if int(r["pinned"]) == 1)
        private_imp5_unpinned_count = sum(1 for r in private_static_rows if int(r["pinned"]) == 0)
        private_static_count = len(private_static_rows)
        pinned_count = shared_pinned_count + private_pinned_count

        shared_static_overflow_rows = shared_static_rows[eff_shared_static_cap:]
        private_static_overflow_rows = private_static_rows[eff_private_static_cap:]
        shared_static_overflow = len(shared_static_overflow_rows)
        private_static_overflow = len(private_static_overflow_rows)

        dyn_rows_cnt = conn.execute(
            f"""
            SELECT
              scope,
              COUNT(*) AS cnt
            FROM drawers
            WHERE scope IN ({placeholders})
              AND status = 'active'
              AND wing != 'lounge'
              AND pinned = 0
              AND importance = 4
            GROUP BY scope
            """,
            scopes,
        ).fetchall()
        shared_dynamic_count = 0
        private_dynamic_count = 0
        for dr in dyn_rows_cnt:
            if dr["scope"] == shared_scope:
                shared_dynamic_count += int(dr["cnt"] or 0)
            else:
                private_dynamic_count += int(dr["cnt"] or 0)
        dynamic_total_count = shared_dynamic_count + private_dynamic_count
        high_imp_count = shared_static_count + private_static_count + dynamic_total_count

        cutoff_90d = (
            datetime.now(timezone.utc) - timedelta(days=DEFAULT_STALE_IMP4_DAYS)
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        stale_imp4_90d_count = int(
            conn.execute(
                f"""
                SELECT COUNT(*) FROM drawers
                WHERE scope IN ({placeholders})
                  AND status = 'active'
                  AND wing != 'lounge'
                  AND pinned = 0
                  AND importance = 4
                  AND COALESCE(last_accessed_at, updated_at) < ?
                """,
                (*scopes, cutoff_90d),
            ).fetchone()[0]
        )

        def _mask_target_entry(
            scope_val: str,
            wing_pub: str,
            room_pub: str,
            halls: List[str],
            count: int,
        ) -> Dict[str, Any]:
            if scope_val == shared_scope:
                return {
                    "scope_class": "shared",
                    "wing": wing_pub,
                    "room": room_pub,
                    "halls": halls,
                    "count": int(count),
                }
            target_pid = scope_val.split(":", 1)[1] if scope_val.startswith("persona:") else pid
            return {
                "scope_class": "private",
                "persona_id": target_pid,
                "halls": halls,
                "count": int(count),
            }

        overflow_anchors: List[Dict[str, Any]] = []
        overflow_targets_map: Dict[Tuple[str, str, str, str], int] = {}
        for r in shared_static_overflow_rows:
            r_hall = str(r["hall"] or "")
            overflow_anchors.append(
                {
                    "scope_class": "shared",
                    "id": int(r["id"]),
                    "wing": r["wing"],
                    "room": r["room"],
                    "hall": r_hall,
                    "title": r["title"],
                    "importance": int(r["importance"]),
                }
            )
            tkey = (shared_scope, str(r["wing"] or ""), str(r["room"] or ""), r_hall)
            overflow_targets_map[tkey] = overflow_targets_map.get(tkey, 0) + 1
        for r in private_static_overflow_rows:
            r_scope = str(r["scope"])
            r_hall = str(r["hall"] or "")
            target_pid = r_scope.split(":", 1)[1] if r_scope.startswith("persona:") else pid
            overflow_anchors.append(
                {
                    "scope_class": "private",
                    "persona_id": target_pid,
                    "hall": r_hall,
                    "importance": int(r["importance"]),
                }
            )
            tkey = (r_scope, "", "", r_hall)
            overflow_targets_map[tkey] = overflow_targets_map.get(tkey, 0) + 1
        overflow_targets = [
            _mask_target_entry(s_val, w_pub, r_pub, [h_val] if h_val else [], cnt)
            for (s_val, w_pub, r_pub, h_val), cnt in overflow_targets_map.items()
        ]

        if legacy_pin_mode:
            if pinned_count > eff_total_pin_cap:
                findings.append(
                    {
                        "level": "warn",
                        "code": "pinned_overload",
                        "message": f"고정(pinned) 서랍이 {pinned_count}건으로 권장 한도({eff_total_pin_cap}건)를 초과했습니다.",
                        "hint": "영구 핵심 서랍만 pinned로 유지하고 나머지는 중요도 3~4로 낮추십시오.",
                    }
                )
        else:
            if shared_pinned_count > eff_shared_pin_cap:
                findings.append(
                    {
                        "level": "warn",
                        "code": "shared_pinned_overload",
                        "message": f"공용 고정(shared pinned) 서랍이 {shared_pinned_count}건으로 권장 한도({eff_shared_pin_cap}건)를 초과했습니다.",
                        "hint": "공용 고정 서랍은 전원 합의(비상 시 주인님 승인) 후 핵심 3건 이내로 유지하십시오.",
                    }
                )
            if private_pinned_count > eff_private_pin_cap:
                findings.append(
                    {
                        "level": "warn",
                        "code": "private_pinned_overload",
                        "message": f"사적 고정(private pinned) 서랍이 {private_pinned_count}건으로 권장 한도({eff_private_pin_cap}건)를 초과했습니다.",
                        "hint": "private/bond·profile은 감쇠 면제로 보호되므로 최신성 여백 1칸을 남겨 3건 이내로 자율 조율하십시오.",
                    }
                )
        if overflow_anchors:
            parts_ov: List[str] = []
            if shared_static_overflow > 0:
                parts_ov.append(f"공용 정적 {shared_static_count}/{eff_shared_static_cap}")
            if private_static_overflow > 0:
                parts_ov.append(f"사적 정적 {private_static_count}/{eff_private_static_cap}")
            findings.append(
                {
                    "level": "warn",
                    "code": "l1_anchor_overflow",
                    "message": (
                        f"정적 앵커(고정핀·비고정 imp=5)가 한도를 초과했습니다: {', '.join(parts_ov)} "
                        f"(총 초과 {len(overflow_anchors)}건)."
                    ),
                    "hint": "비고정 imp=5 증설은 합의(공용 confirm_shared) 후 핵심만 유지하고, 일반 결정은 imp=4(L2 자연 졸업)로 두십시오.",
                    "targets": overflow_targets,
                }
            )

        # 4. Wakeup character/token budget utilization (core-first measurement; dynamic imp=4 is elastic)
        packed_wakeup = self.wakeup(
            persona=pid,
            max_chars=max_chars,
            max_highlights=max_highlights,
            max_shared_pinned=max_shared_pinned,
            max_private_pinned=max_private_pinned,
            max_pinned=max_pinned,
            max_shared_static=max_shared_static,
            max_private_static=max_private_static,
            max_map_chars=max_map_chars,
        )
        core_chars = int(packed_wakeup["core_chars"])
        packed_chars = int(packed_wakeup["char_count"])
        unclipped_chars = int(packed_wakeup["unclipped_chars"])
        dynamic_visible_count = int(packed_wakeup["dynamic_visible_count"])
        dynamic_graduated_count = int(packed_wakeup["dynamic_graduated_count"])
        map_chars = int(packed_wakeup["map_chars"])
        map_folded_count = int(packed_wakeup["map_folded_count"])

        usage_pct = round((core_chars / max(1, max_chars)) * 100.0, 1)
        truncated = core_chars > max_chars
        if truncated:
            findings.append(
                {
                    "level": "warn",
                    "code": "wakeup_truncated",
                    "message": f"필수 코어 wakeup({core_chars}자)이 예산 한도({max_chars}자, {usage_pct}%)를 초과해 압축됩니다.",
                    "hint": "정적 앵커 제목을 간결하게 줄이거나 L0 요약 및 정적 앵커 수를 조정하십시오.",
                }
            )
        elif usage_pct >= 80.0:
            findings.append(
                {
                    "level": "info",
                    "code": "wakeup_near_budget",
                    "message": f"필수 코어 wakeup이 예산의 {usage_pct}%({core_chars}/{max_chars}자)에 도달했습니다.",
                    "hint": "동적 imp=4 서랍은 잔여 예산에 탄력 배치되며, 정적 앵커 추가만 신중히 관리하십시오.",
                }
            )

        if dynamic_total_count > 0:
            advisories.append(
                {
                    "level": "info",
                    "code": "dynamic_l2_queue",
                    "message": (
                        f"동적 imp=4 활성 앵커 {dynamic_total_count}건 "
                        f"(부팅 노출 {dynamic_visible_count}건 · L2 자연 대기 {dynamic_graduated_count}건)."
                    ),
                    "hint": "정상 누적 상태입니다. 수동 강등(imp=3) 대신 L2 온디맨드 회상과 supersede 갱신을 활용하십시오.",
                }
            )
        if stale_imp4_90d_count > 0:
            advisories.append(
                {
                    "level": "info",
                    "code": "stale_imp4_review",
                    "message": f"{DEFAULT_STALE_IMP4_DAYS}일 이상 미갱신·미회상된 비고정 imp=4 서랍이 {stale_imp4_90d_count}건 있습니다.",
                    "hint": "폐기·변경된 옛 결정이라면 해당 세션에서 supersede로 정리하십시오(자동 변경 없음).",
                }
            )

        # 5. Room sprawl check
        rooms = self.map_palace(persona=pid)
        room_count = len(rooms)
        singleton_rooms = [f"{r['wing']}/{r['room']}" for r in rooms if int(r["count"]) == 1]
        if room_count > max_rooms:
            findings.append(
                {
                    "level": "info",
                    "code": "room_sprawl",
                    "message": f"활성 방(wing/room)이 {room_count}개로 권장 한도({max_rooms}개)를 초과했습니다.",
                    "hint": "비슷한 주제의 방을 표준 분류(master, coding, projects, private, lounge)로 통합하십시오.",
                }
            )

        # 6. Search hygiene (SQL-level SSOT filtering via NON_DEDUPE_HALLS + #97 projection masking)
        non_dedupe_sorted = sorted(NON_DEDUPE_HALLS)
        nd_placeholders = ",".join("?" for _ in non_dedupe_sorted)

        untagged_agg_rows = conn.execute(
            f"""
            SELECT
                scope,
                CASE WHEN scope = ? THEN wing ELSE '' END AS wing_pub,
                CASE WHEN scope = ? THEN room ELSE '' END AS room_pub,
                hall,
                COUNT(*) AS cnt,
                CASE WHEN scope = ? THEN GROUP_CONCAT(id) ELSE '' END AS shared_ids_csv
            FROM drawers
            WHERE scope IN ({placeholders})
              AND status = 'active'
              AND hall NOT IN ({nd_placeholders})
              AND TRIM(COALESCE(tags, '')) = ''
            GROUP BY
                scope,
                CASE WHEN scope = ? THEN wing ELSE '' END,
                CASE WHEN scope = ? THEN room ELSE '' END,
                hall
            ORDER BY cnt DESC, MIN(id) ASC
            """,
            [
                shared_scope,
                shared_scope,
                shared_scope,
                *scopes,
                *non_dedupe_sorted,
                shared_scope,
                shared_scope,
            ],
        ).fetchall()
        untagged_count = sum(int(r["cnt"]) for r in untagged_agg_rows)
        untagged_shared_ids: List[int] = []
        untagged_targets: List[Dict[str, Any]] = []
        for r in untagged_agg_rows:
            r_scope = str(r["scope"])
            r_hall = str(r["hall"] or "")
            cnt = int(r["cnt"])
            if r_scope == shared_scope and r["shared_ids_csv"]:
                untagged_shared_ids.extend(
                    int(tok) for tok in str(r["shared_ids_csv"]).split(",") if tok.strip().isdigit()
                )
            untagged_targets.append(
                _mask_target_entry(
                    r_scope,
                    str(r["wing_pub"] or ""),
                    str(r["room_pub"] or ""),
                    [r_hall] if r_hall else [],
                    cnt,
                )
            )
        cutoff_30d = (
            datetime.now(timezone.utc) - timedelta(days=30)
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        recent_untagged_row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS recent_total,
                SUM(CASE WHEN TRIM(COALESCE(tags, '')) = '' THEN 1 ELSE 0 END) AS recent_untagged
            FROM drawers
            WHERE scope IN ({placeholders})
              AND status = 'active'
              AND hall NOT IN ({nd_placeholders})
              AND updated_at >= ?
            """,
            [*scopes, *non_dedupe_sorted, cutoff_30d],
        ).fetchone()
        recent_30d_knowledge_count = int(recent_untagged_row["recent_total"] or 0) if recent_untagged_row else 0
        untagged_recent_30d_count = int(recent_untagged_row["recent_untagged"] or 0) if recent_untagged_row else 0
        untagged_recent_30d_ratio = (
            round(untagged_recent_30d_count / recent_30d_knowledge_count, 3)
            if recent_30d_knowledge_count > 0
            else 0.0
        )

        untagged_sample_ids = sorted(untagged_shared_ids)[:5]
        if untagged_count > 0:
            has_private_untagged = any(t["scope_class"] == "private" for t in untagged_targets)
            sample_suffix = ""
            if untagged_sample_ids:
                ids_txt = ", ".join(f"#{i}" for i in untagged_sample_ids)
                sample_suffix = f" (공용 {ids_txt}" + (", 사적 포함)" if has_private_untagged else ")")
            elif has_private_untagged:
                sample_suffix = " (사적 서랍 — 경로 비노출)"
            ratio_pct = round(untagged_recent_30d_ratio * 100.0, 1)
            findings.append(
                {
                    "level": "info",
                    "code": "untagged_drawers",
                    "message": (
                        f"태그가 비어 있는 지식 서랍이 {untagged_count}건 있습니다{sample_suffix} "
                        f"(최근 30일 {untagged_recent_30d_count}/{recent_30d_knowledge_count}건, {ratio_pct}%)."
                    ),
                    "hint": (
                        "동의어/단문 검색 누락을 막으려면 핵심 키워드와 영문 약어를 tags에 함께 저장하십시오. "
                        + ("사적 서랍은 해당 페르소나 세션에서 자가 점검하십시오." if has_private_untagged else "")
                    ).strip(),
                    "targets": untagged_targets,
                }
            )

        if scoped_active > body_scan_limit:
            findings.append(
                {
                    "level": "info",
                    "code": "body_scan_limit_exceeded",
                    "message": (
                        f"활성 서랍({scoped_active}건)이 1~2글자 본문 폴백 스캔 한도({body_scan_limit}건)를 넘었습니다."
                        " (중복·태그 진단은 DB 전수 집계로 한도와 무관하게 검사됩니다.)"
                    ),
                    "hint": "오래된 서랍의 1~2글자 핵심어가 누락되지 않도록 제목과 tags에 키워드를 명시하십시오.",
                }
            )

        # Detect normalized duplicate titles within the same (scope, wing, room) strictly for
        # static knowledge halls (NON_DEDUPE_HALLS excluded at SQL WHERE to match remember() SSOT).
        # DB-level GROUP BY isolates this check from body_scan_limit, and SQL CASE projection ensures
        # private wing/room/title never leave SQLite into Python/JSON/CLI/UI.
        norm_title_sql = (
            "LOWER(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE("
            "TRIM(COALESCE(title, '')), ' ', ''), CHAR(9), ''), CHAR(10), ''), CHAR(13), ''), "
            "CHAR(160), ''), CHAR(12288), ''))"
        )
        dup_rows = conn.execute(
            f"""
            SELECT
                scope,
                CASE WHEN scope = ? THEN wing ELSE '' END AS wing_pub,
                CASE WHEN scope = ? THEN room ELSE '' END AS room_pub,
                CASE WHEN scope = ? THEN MIN(title) ELSE '' END AS title_pub,
                CASE WHEN scope = ? THEN GROUP_CONCAT(id) ELSE '' END AS shared_ids_csv,
                GROUP_CONCAT(DISTINCT hall) AS halls_csv,
                COUNT(*) AS cnt
            FROM drawers
            WHERE scope IN ({placeholders})
              AND status = 'active'
              AND hall NOT IN ({nd_placeholders})
              AND {norm_title_sql} != ''
            GROUP BY scope, wing, room, {norm_title_sql}
            HAVING COUNT(*) > 1
            ORDER BY cnt DESC, MIN(id) ASC
            """,
            [shared_scope, shared_scope, shared_scope, shared_scope, *scopes, *non_dedupe_sorted],
        ).fetchall()

        duplicate_groups: List[Dict[str, Any]] = []
        dup_targets: List[Dict[str, Any]] = []
        for r in dup_rows:
            r_scope = str(r["scope"])
            cnt = int(r["cnt"])
            halls = sorted(h.strip() for h in str(r["halls_csv"] or "").split(",") if h.strip())
            if r_scope == shared_scope:
                s_ids = sorted(
                    int(tok) for tok in str(r["shared_ids_csv"] or "").split(",") if tok.strip().isdigit()
                )
                duplicate_groups.append(
                    {
                        "scope_class": "shared",
                        "wing": str(r["wing_pub"] or ""),
                        "room": str(r["room_pub"] or ""),
                        "halls": halls,
                        "count": cnt,
                        "ids": s_ids,
                        "title": str(r["title_pub"] or ""),
                    }
                )
            else:
                target_pid = r_scope.split(":", 1)[1] if r_scope.startswith("persona:") else pid
                duplicate_groups.append(
                    {
                        "scope_class": "private",
                        "persona_id": target_pid,
                        "halls": halls,
                        "count": cnt,
                    }
                )
            dup_targets.append(
                _mask_target_entry(
                    r_scope,
                    str(r["wing_pub"] or ""),
                    str(r["room_pub"] or ""),
                    halls,
                    cnt,
                )
            )
        if duplicate_groups:
            has_shared_dup = any(t["scope_class"] == "shared" for t in dup_targets)
            has_private_dup = any(t["scope_class"] == "private" for t in dup_targets)
            hint_parts: List[str] = []
            if has_shared_dup:
                hint_parts.append("공용 지식 서랍은 최신 내용만 남기고 구 서랍을 supersede 또는 archive로 정리하십시오.")
            if has_private_dup:
                hint_parts.append("사적 서랍은 제목·방 경로가 비노출 처리되므로 해당 페르소나 세션에 자가 점검과 정리를 위임하십시오.")
            findings.append(
                {
                    "level": "warn",
                    "code": "duplicate_titles",
                    "message": f"같은 방 안에 제목이 사실상 중복된 지식 서랍 그룹이 {len(duplicate_groups)}개 있습니다.",
                    "hint": " ".join(hint_parts),
                    "targets": dup_targets,
                }
            )

        # 7. Storage compaction advisory
        db_stats = self.storage.stats()
        if freelist_count >= 20 or (total_drawers >= 30 and superseded_ratio >= 0.4):
            findings.append(
                {
                    "level": "info",
                    "code": "compact_recommended",
                    "message": (
                        f"회수 가능 공간 {reclaimable_bytes:,}B (freelist {freelist_count}p) · "
                        f"superseded 비율 {superseded_ratio * 100:.1f}%입니다."
                    ),
                    "hint": "py -3 adapters/cli.py compact 명령으로 WAL 체크포인트 및 VACUUM 정리를 실행하십시오.",
                }
            )

        levels = {f["level"] for f in findings}
        if "critical" in levels:
            grade = "CRITICAL"
        elif "warn" in levels:
            grade = "WARN"
        else:
            grade = "HEALTHY"

        return {
            "grade": grade,
            "healthy": grade == "HEALTHY",
            "persona": pid,
            "scopes": list(scopes),
            "sqlite_integrity": "ok" if integrity_ok else ", ".join(qc_values),
            "fts_integrity": "ok" if fts_ok else fts_detail,
            "sqlite_capabilities": sqlite_caps,
            "counts": {
                "total_global": total_drawers,
                "active_global": active_global,
                "superseded_global": superseded_global,
                "archived_global": archived_global,
                "active_scoped": scoped_active,
                "superseded_ratio": superseded_ratio,
            },
            "l1_anchors": {
                "pinned_count": pinned_count,
                "max_pinned": eff_total_pin_cap,
                "shared_pinned_count": shared_pinned_count,
                "max_shared_pinned": eff_shared_pin_cap,
                "private_pinned_count": private_pinned_count,
                "max_private_pinned": eff_private_pin_cap,
                "pin_limit_mode": "legacy_total" if legacy_pin_mode else "split",
                "shared_imp5_unpinned_count": shared_imp5_unpinned_count,
                "shared_static_count": shared_static_count,
                "max_shared_static": eff_shared_static_cap,
                "shared_static_overflow": shared_static_overflow,
                "private_imp5_unpinned_count": private_imp5_unpinned_count,
                "private_static_count": private_static_count,
                "max_private_static": eff_private_static_cap,
                "private_static_overflow": private_static_overflow,
                "shared_dynamic_count": shared_dynamic_count,
                "private_dynamic_count": private_dynamic_count,
                "dynamic_total_count": dynamic_total_count,
                "dynamic_visible_count": dynamic_visible_count,
                "dynamic_graduated_count": dynamic_graduated_count,
                "stale_imp4_90d_count": stale_imp4_90d_count,
                "high_importance_count": high_imp_count,
                "max_highlights": max_highlights,
                "overflow_count": len(overflow_anchors),
                "overflow_sample": overflow_anchors[:5],
            },
            "wakeup_budget": {
                "raw_chars": core_chars,
                "core_chars": core_chars,
                "packed_chars": packed_chars,
                "unclipped_chars": unclipped_chars,
                "map_chars": map_chars,
                "map_max_chars": max_map_chars,
                "map_folded_count": map_folded_count,
                "max_chars": max_chars,
                "usage_pct": usage_pct,
                "truncated": truncated,
                "est_tokens": round(packed_chars / 3.5),
            },
            "rooms": {
                "count": room_count,
                "max_rooms": max_rooms,
                "singleton_count": len(singleton_rooms),
            },
            "search_hygiene": {
                "untagged_active_count": untagged_count,
                "untagged_sample_ids": untagged_sample_ids,
                "recent_30d_knowledge_count": recent_30d_knowledge_count,
                "untagged_recent_30d_count": untagged_recent_30d_count,
                "untagged_recent_30d_ratio": untagged_recent_30d_ratio,
                "body_scan_limit": body_scan_limit,
                "body_scan_overflow": scoped_active > body_scan_limit,
                "duplicate_group_count": len(duplicate_groups),
                "duplicate_title_groups": duplicate_groups[:5],
            },
            "storage": {
                "db_file_bytes": db_stats["db_file_bytes"],
                "compression_ratio": db_stats["compression_ratio"],
                "page_count": page_count,
                "freelist_count": freelist_count,
                "reclaimable_bytes": reclaimable_bytes,
            },
            "advisories": advisories,
            "findings": findings,
        }
