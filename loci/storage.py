"""SQLite WAL storage engine with RFC 1950 zlib compression and contentless FTS5."""

from __future__ import annotations

import os
import sqlite3
import sys
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "palace.db"

SCHEMA_VERSION = "1"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def compress_text(text: str) -> Tuple[bytes, int]:
    raw = str(text or "").encode("utf-8")
    return zlib.compress(raw, level=6), len(raw)


def decompress_text(blob: Optional[bytes]) -> str:
    if not blob:
        return ""
    return zlib.decompress(bytes(blob)).decode("utf-8")


def _connect_sqlite(db_path: str) -> sqlite3.Connection:
    """Connects using Python 3.15+ keyword-only signature and modern autocommit."""
    if sys.version_info >= (3, 12):
        conn = sqlite3.connect(db_path, timeout=5.0, autocommit=True)
    else:
        conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


class PalaceStorage:
    """Owns SQLite lifecycle, schema migration, transactions, and FTS5 sync."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self.conn = _connect_sqlite(self.db_path)
        self._init_pragmas()
        self._init_schema()

    def _init_pragmas(self) -> None:
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA busy_timeout = 5000;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA synchronous = NORMAL;")
        self.conn.execute("PRAGMA temp_store = MEMORY;")

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS identities (
              scope TEXT PRIMARY KEY,
              display_name TEXT NOT NULL,
              summary TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS drawers (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              scope TEXT NOT NULL,
              wing TEXT NOT NULL,
              room TEXT NOT NULL,
              hall TEXT NOT NULL DEFAULT 'fact',
              author TEXT NOT NULL DEFAULT 'system',
              source_app TEXT NOT NULL DEFAULT 'antigravity',
              title TEXT NOT NULL,
              body_compressed BLOB NOT NULL,
              body_bytes INTEGER NOT NULL DEFAULT 0,
              tags TEXT NOT NULL DEFAULT '',
              importance INTEGER NOT NULL DEFAULT 3 CHECK (importance BETWEEN 1 AND 5),
              pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
              status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'archived')),
              superseded_by INTEGER REFERENCES drawers(id) ON DELETE SET NULL,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              last_accessed_at TEXT,
              access_count INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_drawers_wakeup
              ON drawers(scope, status, pinned DESC, importance DESC, updated_at DESC);

            CREATE INDEX IF NOT EXISTS idx_drawers_location
              ON drawers(scope, wing, room, status, updated_at DESC);

            CREATE INDEX IF NOT EXISTS idx_drawers_lounge
              ON drawers(scope, wing, room, created_at DESC);

            CREATE TABLE IF NOT EXISTS relations (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              from_id INTEGER NOT NULL REFERENCES drawers(id) ON DELETE CASCADE,
              to_id INTEGER NOT NULL REFERENCES drawers(id) ON DELETE CASCADE,
              rel_type TEXT NOT NULL,
              created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_relations_from ON relations(from_id);
            CREATE INDEX IF NOT EXISTS idx_relations_to ON relations(to_id);
            """
        )

        # SQLite 3.43+ supports contentless_delete=1 so FTS5 stores zero duplicate body text.
        if sqlite3.sqlite_version_info >= (3, 43, 0):
            fts_sql = """
            CREATE VIRTUAL TABLE IF NOT EXISTS drawers_fts USING fts5(
              title,
              body_text,
              tags,
              wing,
              room,
              content='',
              contentless_delete=1,
              tokenize='trigram'
            );
            """
        else:
            fts_sql = """
            CREATE VIRTUAL TABLE IF NOT EXISTS drawers_fts USING fts5(
              title,
              body_text,
              tags,
              wing,
              room,
              tokenize='trigram'
            );
            """
        self.conn.execute(fts_sql)
        self.conn.execute(
            "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except Exception:
            try:
                self.conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def sync_fts(
        self,
        row_id: int,
        *,
        title: str,
        body_text: str,
        tags: str,
        wing: str,
        room: str,
    ) -> None:
        self.conn.execute("DELETE FROM drawers_fts WHERE rowid = ?", (row_id,))
        self.conn.execute(
            "INSERT INTO drawers_fts(rowid, title, body_text, tags, wing, room) VALUES (?, ?, ?, ?, ?, ?)",
            (row_id, title, body_text, tags, wing, room),
        )

    def delete_fts(self, row_id: int) -> None:
        self.conn.execute("DELETE FROM drawers_fts WHERE rowid = ?", (row_id,))

    def stats(self) -> Dict[str, Any]:
        rows = self.conn.execute(
            """
            SELECT scope, status, COUNT(*) AS count,
                   COALESCE(SUM(body_bytes), 0) AS raw_bytes,
                   COALESCE(SUM(length(body_compressed)), 0) AS compressed_bytes
            FROM drawers
            GROUP BY scope, status
            ORDER BY scope, status
            """
        ).fetchall()
        breakdown = [dict(r) for r in rows]

        file_bytes = 0
        if self.db_path != ":memory:" and os.path.exists(self.db_path):
            file_bytes = os.path.getsize(self.db_path)
            wal_path = f"{self.db_path}-wal"
            if os.path.exists(wal_path):
                file_bytes += os.path.getsize(wal_path)

        total_raw = sum(int(r["raw_bytes"]) for r in breakdown)
        total_comp = sum(int(r["compressed_bytes"]) for r in breakdown)
        ratio = round(total_comp / total_raw, 3) if total_raw > 0 else 1.0

        return {
            "db_path": self.db_path,
            "sqlite_version": sqlite3.sqlite_version,
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "db_file_bytes": file_bytes,
            "total_raw_body_bytes": total_raw,
            "total_compressed_body_bytes": total_comp,
            "compression_ratio": ratio,
            "breakdown": breakdown,
        }

    def compact(self) -> Dict[str, Any]:
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        self.conn.execute("VACUUM;")
        return self.stats()
