"""High-level Memory Palace domain facade (L0-L3 retrieval, writes, supersession, lounge)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from .registry import DEFAULT_PERSONAS_DIR, DEFAULT_PERSONAS_PATH, PersonaRegistry, PersonaStore
from .search import hybrid_search, trim_text
from .storage import DEFAULT_DB_PATH, PalaceStorage, compress_text, decompress_text, now_iso

VALID_HALLS = {"fact", "preference", "decision", "episode", "chat", "emotion", "rule"}
NON_DEDUPE_HALLS = {"chat", "episode", "emotion"}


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
        source_app: str = "antigravity",
        tags: Any = "",
        importance: int = 3,
        pinned: bool = False,
        dedupe: bool = True,
    ) -> Dict[str, Any]:
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("title is required")

        resolved_scope = self.registry.to_scope(scope if scope else persona)
        resolved_wing = str(wing or "general").strip()
        resolved_room = str(room or "notes").strip()
        resolved_hall = hall if hall in VALID_HALLS else "fact"
        resolved_author = (
            str(author).strip()
            if author and str(author).strip()
            else ("system" if resolved_scope == self.registry.shared_scope else resolved_scope[8:])
        )
        clean_body = str(body or "").strip()
        norm_tags = _normalize_tags(tags)
        imp = max(1, min(5, int(importance or 3)))
        pin = 1 if pinned else 0
        blob, raw_bytes = compress_text(clean_body)
        ts = now_iso()

        with self.storage.write_tx() as conn:
            if dedupe and resolved_hall not in NON_DEDUPE_HALLS:
                existing = conn.execute(
                    """
                    SELECT id, importance, pinned FROM drawers
                    WHERE scope = ? AND wing = ? AND room = ? AND title = ? AND status = 'active'
                    LIMIT 1
                    """,
                    (resolved_scope, resolved_wing, resolved_room, clean_title),
                ).fetchone()
                if existing:
                    row_id = int(existing["id"])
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
                            str(source_app or "antigravity"),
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
                    return {
                        "id": row_id,
                        "action": "updated",
                        "scope": resolved_scope,
                        "wing": resolved_wing,
                        "room": resolved_room,
                        "title": clean_title,
                    }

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
                    str(source_app or "antigravity"),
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
            return {
                "id": new_id,
                "action": "created",
                "scope": resolved_scope,
                "wing": resolved_wing,
                "room": resolved_room,
                "title": clean_title,
            }

    def post_lounge(
        self,
        *,
        body: str,
        channel: str = "main",
        author: Optional[str] = None,
        source_app: str = "antigravity",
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
        source_app: str = "antigravity",
        allow_cross_scope: bool = False,
    ) -> Dict[str, Any]:
        allowed = self.registry.allowed_scopes(persona, "default")
        old_row = self.storage.conn.execute(
            "SELECT * FROM drawers WHERE id = ?",
            (int(old_id),),
        ).fetchone()
        if not old_row:
            raise ValueError(f"Drawer #{old_id} not found")
        if not allow_cross_scope and old_row["scope"] not in allowed:
            raise PermissionError(f"Access denied for drawer #{old_id} in scope {old_row['scope']}")

        resolved_title = (title or "").strip() or old_row["title"]
        resolved_body = str(body or "").strip()
        resolved_tags = _normalize_tags(tags) if tags is not None else old_row["tags"]
        imp = max(1, min(5, int(importance))) if importance is not None else int(old_row["importance"])
        pin = (1 if pinned else 0) if pinned is not None else int(old_row["pinned"])
        resolved_author = author or old_row["author"]
        blob, raw_bytes = compress_text(resolved_body)
        ts = now_iso()

        with self.storage.write_tx() as conn:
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
                    str(source_app or old_row["source_app"]),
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
            conn.execute(
                "UPDATE drawers SET status = 'superseded', superseded_by = ?, pinned = 0, updated_at = ? WHERE id = ?",
                (new_id, ts, int(old_row["id"])),
            )
            conn.execute(
                "INSERT INTO relations(from_id, to_id, rel_type, created_at) VALUES (?, ?, 'supersedes', ?)",
                (new_id, int(old_row["id"]), ts),
            )

        return {
            "old_id": int(old_row["id"]),
            "new_id": new_id,
            "scope": old_row["scope"],
            "wing": old_row["wing"],
            "room": old_row["room"],
            "title": resolved_title,
        }

    def archive(
        self,
        drawer_id: int,
        *,
        persona: Optional[str] = None,
        hard_delete: bool = False,
        allow_cross_scope: bool = False,
    ) -> Dict[str, Any]:
        allowed = self.registry.allowed_scopes(persona, "default")
        row = self.storage.conn.execute(
            "SELECT id, scope FROM drawers WHERE id = ?",
            (int(drawer_id),),
        ).fetchone()
        if not row:
            return {"ok": False, "error": f"Drawer #{drawer_id} not found"}
        if not allow_cross_scope and row["scope"] not in allowed:
            return {"ok": False, "error": f"Access denied for drawer #{drawer_id}"}

        rid = int(row["id"])
        with self.storage.write_tx() as conn:
            if hard_delete:
                self.storage.delete_fts(rid)
                conn.execute("DELETE FROM drawers WHERE id = ?", (rid,))
                return {"ok": True, "id": rid, "action": "deleted"}
            conn.execute(
                "UPDATE drawers SET status = 'archived', pinned = 0, updated_at = ? WHERE id = ?",
                (now_iso(), rid),
            )
            return {"ok": True, "id": rid, "action": "archived"}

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

    def wakeup(
        self,
        *,
        persona: Optional[str] = None,
        max_chars: int = 1400,
        max_highlights: int = 12,
        lounge_limit: int = 3,
        include_map: bool = True,
    ) -> Dict[str, Any]:
        pid = self.registry.resolve_persona_id(persona)
        p_scope = None if pid == self.registry.shared_scope else f"persona:{pid}"
        scopes = self.registry.allowed_scopes(pid, "default")
        placeholders = ",".join("?" for _ in scopes)

        shared_id = self.get_identity(self.registry.shared_scope)
        persona_id = self.get_identity(p_scope) if p_scope else None

        highlights = self.storage.conn.execute(
            f"""
            SELECT id, scope, wing, room, hall, title, importance, pinned
            FROM drawers
            WHERE scope IN ({placeholders})
              AND status = 'active'
              AND wing != 'lounge'
              AND (pinned = 1 OR importance >= 4)
            ORDER BY pinned DESC, importance DESC, updated_at DESC
            LIMIT ?
            """,
            (*scopes, max_highlights),
        ).fetchall()

        recent_lounge = (
            self.storage.conn.execute(
                """
                SELECT id, room, author, title, created_at
                FROM drawers
                WHERE scope = ? AND wing = 'lounge' AND status = 'active'
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (self.registry.shared_scope, lounge_limit),
            ).fetchall()
            if lounge_limit > 0
            else []
        )

        rooms = self.map_palace(persona=pid) if include_map else []

        lines: List[str] = [f"[LOCI WAKEUP | persona={pid}]"]
        if shared_id and shared_id.get("summary"):
            lines.append(f"L0[shared]: {shared_id['summary']}")
        if persona_id and persona_id.get("summary"):
            lines.append(f"L0[{pid}]: {persona_id['summary']}")

        if highlights:
            lines.append("L1[anchors]:")
            for h in highlights:
                sc = "S" if h["scope"] == self.registry.shared_scope else "P"
                pin = "*" if h["pinned"] else ""
                lines.append(f"- #{h['id']}[{sc}{pin}|{h['wing']}/{h['room']}] {h['title']}")

        if recent_lounge:
            lines.append("L1[lounge]:")
            for m in reversed(recent_lounge):
                lines.append(f"- #{m['id']}[{m['room']}|{m['author']}] {m['title']}")

        if rooms:
            compact_map = ", ".join(
                f"{'S' if r['scope'] == self.registry.shared_scope else 'P'}:{r['wing']}/{r['room']}({r['count']})"
                for r in rooms
            )
            lines.append(f"MAP: {compact_map}")

        text = "\n".join(lines)
        if max_chars > 0 and len(text) > max_chars:
            text = text[: max_chars - 18] + "\n...(budget trim)"

        return {
            "persona": pid,
            "scopes": scopes,
            "text": text,
            "char_count": len(text),
            "approx_tokens": int((len(text) + 2) // 2.5),
            "highlights_count": len(highlights),
            "lounge_count": len(recent_lounge),
            "room_count": len(rooms),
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
    ) -> List[Dict[str, Any]]:
        scopes = self.registry.allowed_scopes(persona, scope_mode)
        placeholders = ",".join("?" for _ in scopes)
        where = [f"scope IN ({placeholders})"]
        params: List[Any] = list(scopes)
        if not include_superseded:
            where.append("status = 'active'")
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
                   created_at, updated_at
            FROM drawers
            WHERE {' AND '.join(where)}
            ORDER BY pinned DESC, importance DESC, updated_at DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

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
            }
            if include_body:
                item["body"] = trim_text(decompress_text(r["body_compressed"]), max_body_chars)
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
        )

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
