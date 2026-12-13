"""SQLite WAL storage engine with RFC 1950 zlib compression and contentless FTS5."""

from __future__ import annotations

import os
import random
import sqlite3
import sys
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Tuple, TypeVar

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "palace.db"

SCHEMA_VERSION = "2"
DEFAULT_SQLITE_TIMEOUT_SEC = 8.0
DEFAULT_BUSY_TIMEOUT_MS = 8000
DEFAULT_WRITE_MAX_RETRIES = 6
DEFAULT_WRITE_RETRY_BASE_SEC = 0.025
DEFAULT_WRITE_RETRY_MAX_SEC = 0.4

_T = TypeVar("_T")
_LOCK_REGISTRY_GUARD = threading.Lock()
_DB_WRITE_LOCKS: Dict[str, threading.RLock] = {}


def _get_path_write_lock(db_path: str) -> threading.RLock:
    """Returns a process-wide reentrant write lock per canonical SQLite DB path."""
    if db_path == ":memory:":
        return threading.RLock()
    key = os.path.normcase(os.path.abspath(db_path))
    with _LOCK_REGISTRY_GUARD:
        lock = _DB_WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_WRITE_LOCKS[key] = lock
        return lock


def is_sqlite_lock_error(exc: BaseException) -> bool:
    """Returns True when an sqlite3 error represents transient SQLITE_BUSY or SQLITE_LOCKED."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (5, 6):
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "database is locked",
            "database table is locked",
            "database schema is locked",
            "sqlite_busy",
            "sqlite_locked",
        )
    )


def run_with_sqlite_retry(
    fn: Callable[[], _T],
    *,
    max_retries: int = DEFAULT_WRITE_MAX_RETRIES,
    base_delay_sec: float = DEFAULT_WRITE_RETRY_BASE_SEC,
    max_delay_sec: float = DEFAULT_WRITE_RETRY_MAX_SEC,
    on_retry: Optional[Callable[[int, BaseException], None]] = None,
) -> _T:
    """Executes a callable with bounded exponential backoff + jitter on transient SQLite lock contention."""
    retries = max(0, int(max_retries))
    attempt = 0
    while True:
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if attempt >= retries or not is_sqlite_lock_error(exc):
                raise
            attempt += 1
            if on_retry is not None:
                try:
                    on_retry(attempt, exc)
                except Exception:
                    pass
            cap = min(max_delay_sec, base_delay_sec * (2 ** (attempt - 1)))
            delay = cap * (0.5 + random.random() * 0.5)
            time.sleep(max(0.005, delay))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def compress_text(text: str) -> Tuple[bytes, int]:
    raw = str(text or "").encode("utf-8")
    return zlib.compress(raw, level=6), len(raw)


def decompress_text(blob: Optional[bytes]) -> str:
    if not blob:
        return ""
    return zlib.decompress(bytes(blob)).decode("utf-8")


def _connect_sqlite(db_path: str, *, timeout_sec: float = DEFAULT_SQLITE_TIMEOUT_SEC) -> sqlite3.Connection:
    """Connects using Python 3.15+ keyword-only signature and modern autocommit."""
    t = max(0.01, float(timeout_sec))
    if sys.version_info >= (3, 12):
        conn = sqlite3.connect(db_path, timeout=t, autocommit=True)
    else:
        conn = sqlite3.connect(db_path, timeout=t, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


class PalaceStorage:
    """Owns SQLite lifecycle, schema migration, WAL write serialization, and FTS5 sync."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        write_max_retries: int = DEFAULT_WRITE_MAX_RETRIES,
        write_retry_base_sec: float = DEFAULT_WRITE_RETRY_BASE_SEC,
    ) -> None:
        self.db_path = str(db_path)
        self.busy_timeout_ms = max(1, int(busy_timeout_ms))
        self.write_max_retries = max(0, int(write_max_retries))
        self.write_retry_base_sec = max(0.005, float(write_retry_base_sec))
        self.lock_retry_count = 0
        self._write_lock = _get_path_write_lock(self.db_path)
        if self.db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        timeout_sec = max(0.05, self.busy_timeout_ms / 1000.0)
        self.conn = _connect_sqlite(self.db_path, timeout_sec=timeout_sec)
        with self._write_lock:
            run_with_sqlite_retry(
                self._init_pragmas,
                max_retries=self.write_max_retries,
                base_delay_sec=self.write_retry_base_sec,
                on_retry=self._record_lock_retry,
            )
            run_with_sqlite_retry(
                self._init_schema,
                max_retries=self.write_max_retries,
                base_delay_sec=self.write_retry_base_sec,
                on_retry=self._record_lock_retry,
            )

    def _record_lock_retry(self, _attempt: int, _exc: BaseException) -> None:
        self.lock_retry_count += 1

    def _init_pragmas(self) -> None:
        self.conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
        self.conn.execute("PRAGMA journal_mode = WAL;")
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

            CREATE TABLE IF NOT EXISTS staged_turns (
              source_app TEXT NOT NULL,
              chat_id TEXT NOT NULL,
              turn_index INTEGER NOT NULL,
              msg_uid TEXT NOT NULL DEFAULT '',
              origin_mode TEXT NOT NULL,
              ooc_companion_id TEXT NOT NULL DEFAULT '',
              speaker_char_id TEXT NOT NULL DEFAULT '',
              card_companion_id TEXT NOT NULL DEFAULT '',
              parent_raw_hash TEXT NOT NULL DEFAULT '',
              staged_at TEXT NOT NULL,
              PRIMARY KEY (source_app, chat_id, turn_index)
            );

            CREATE TABLE IF NOT EXISTS ooc_quarantine (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              source_app TEXT NOT NULL,
              chat_id TEXT NOT NULL,
              turn_index INTEGER NOT NULL DEFAULT 0,
              msg_uid TEXT NOT NULL DEFAULT '',
              speaker_char_id TEXT NOT NULL DEFAULT '',
              ooc_companion_id TEXT NOT NULL DEFAULT '',
              origin_mode TEXT NOT NULL,
              reason TEXT NOT NULL,
              raw_hash TEXT NOT NULL,
              raw_text_compressed BLOB NOT NULL,
              raw_bytes INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'discarded')),
              approved_drawer_id INTEGER REFERENCES drawers(id) ON DELETE SET NULL,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_ooc_quarantine_status
              ON ooc_quarantine(status, created_at DESC);

            CREATE INDEX IF NOT EXISTS idx_ooc_quarantine_dedupe
              ON ooc_quarantine(source_app, chat_id, turn_index, raw_hash, status);

            CREATE TABLE IF NOT EXISTS sync_ledger (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              source_app TEXT NOT NULL,
              chat_id TEXT NOT NULL,
              msg_uid TEXT NOT NULL DEFAULT '',
              turn_index INTEGER NOT NULL DEFAULT 0,
              speaker_char_id TEXT NOT NULL DEFAULT '',
              origin_mode TEXT NOT NULL,
              ooc_companion_id TEXT NOT NULL DEFAULT '',
              segment_index INTEGER NOT NULL DEFAULT 0,
              identity_key TEXT NOT NULL UNIQUE,
              pre_display_raw_hash TEXT NOT NULL,
              parent_raw_hash TEXT NOT NULL DEFAULT '',
              lineage_hash TEXT NOT NULL,
              target_scope TEXT NOT NULL,
              wing TEXT NOT NULL DEFAULT '',
              room TEXT NOT NULL DEFAULT '',
              parse_status TEXT NOT NULL DEFAULT 'ok',
              drawer_id INTEGER REFERENCES drawers(id) ON DELETE SET NULL,
              quarantine_id INTEGER REFERENCES ooc_quarantine(id) ON DELETE SET NULL,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_sync_ledger_lineage
              ON sync_ledger(source_app, lineage_hash, parse_status);

            CREATE INDEX IF NOT EXISTS idx_sync_ledger_chat
              ON sync_ledger(source_app, chat_id, turn_index);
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
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """Serializes writes per DB path and retries transient SQLITE_BUSY on BEGIN IMMEDIATE."""
        with self._write_lock:
            run_with_sqlite_retry(
                lambda: self.conn.execute("BEGIN IMMEDIATE"),
                max_retries=self.write_max_retries,
                base_delay_sec=self.write_retry_base_sec,
                on_retry=self._record_lock_retry,
            )
            try:
                yield self.conn
                run_with_sqlite_retry(
                    lambda: self.conn.execute("COMMIT"),
                    max_retries=self.write_max_retries,
                    base_delay_sec=self.write_retry_base_sec,
                    on_retry=self._record_lock_retry,
                )
            except Exception:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def execute_write_retry(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        """Runs an idempotent write closure inside `write_tx()` with full retry protection."""
        def _once() -> _T:
            with self.write_tx() as conn:
                return fn(conn)

        return run_with_sqlite_retry(
            _once,
            max_retries=self.write_max_retries,
            base_delay_sec=self.write_retry_base_sec,
            on_retry=self._record_lock_retry,
        )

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
        with self._write_lock:
            run_with_sqlite_retry(
                lambda: self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);"),
                max_retries=self.write_max_retries,
                base_delay_sec=self.write_retry_base_sec,
                on_retry=self._record_lock_retry,
            )
            run_with_sqlite_retry(
                lambda: self.conn.execute("VACUUM;"),
                max_retries=self.write_max_retries,
                base_delay_sec=self.write_retry_base_sec,
                on_retry=self._record_lock_retry,
            )
        return self.stats()
