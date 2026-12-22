"""SQLite WAL storage engine with RFC 1950 zlib compression and contentless FTS5."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, TypeVar

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "palace.db"
DEFAULT_BACKUP_DIR = BASE_DIR / "data" / "backups"
DEFAULT_BACKUP_KEEP = 10
DEFAULT_BACKUP_PAGES = 64
DEFAULT_BACKUP_SLEEP_SEC = 0.01

SCHEMA_VERSION = "2"
SCHEMA_VERSION_INT = int(SCHEMA_VERSION)
DEFAULT_IDEMPOTENCY_TTL_SEC = 86400  # 24h replay cache; drawers themselves persist permanently
DEFAULT_SQLITE_TIMEOUT_SEC = 8.0
DEFAULT_BUSY_TIMEOUT_MS = 8000
DEFAULT_WRITE_MAX_RETRIES = 6
DEFAULT_WRITE_RETRY_BASE_SEC = 0.025
DEFAULT_WRITE_RETRY_MAX_SEC = 0.4
DEFAULT_NONBLOCKING_BUSY_TIMEOUT_MS = 25

_REQUIRED_CORE_TABLES = frozenset(
    {
        "schema_meta",
        "identities",
        "drawers",
        "relations",
        "staged_turns",
        "ooc_quarantine",
        "sync_ledger",
        "idempotency_keys",
        "drawers_fts",
    }
)

_T = TypeVar("_T")
_LOCK_REGISTRY_GUARD = threading.Lock()
_DB_WRITE_LOCKS: Dict[str, threading.RLock] = {}
_VERIFIED_SCHEMA_CACHE: Dict[str, Tuple[int, str]] = {}


class SchemaVersionError(RuntimeError):
    """Raised when attempting writes against a DB created by a newer schema version."""


def _canonical_db_key(db_path: str) -> str:
    if db_path == ":memory:":
        return ":memory:"
    return os.path.normcase(os.path.abspath(db_path))


def invalidate_schema_cache(db_path: Optional[Path | str] = None) -> None:
    """Clears cached schema verification state for a DB path (or all paths)."""
    with _LOCK_REGISTRY_GUARD:
        if db_path is None:
            _VERIFIED_SCHEMA_CACHE.clear()
        else:
            _VERIFIED_SCHEMA_CACHE.pop(_canonical_db_key(str(db_path)), None)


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


def canonical_payload_hash(payload: Any) -> str:
    """Returns a 64-char lowercase SHA-256 hex digest of canonicalized JSON payload."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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
        self.read_only = False
        self.db_schema_version: Optional[str] = None
        self._write_lock = _get_path_write_lock(self.db_path)
        if self.db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        timeout_sec = max(0.05, self.busy_timeout_ms / 1000.0)
        self.conn = _connect_sqlite(self.db_path, timeout_sec=timeout_sec)
        try:
            with self._write_lock:
                self._init_read_only_pragmas()
                needs_write_init = self._inspect_existing_schema()
                if not self.read_only:
                    run_with_sqlite_retry(
                        self._ensure_wal_mode,
                        max_retries=self.write_max_retries,
                        base_delay_sec=self.write_retry_base_sec,
                        on_retry=self._record_lock_retry,
                    )
                if needs_write_init and not self.read_only:
                    run_with_sqlite_retry(
                        self._init_schema,
                        max_retries=self.write_max_retries,
                        base_delay_sec=self.write_retry_base_sec,
                        on_retry=self._record_lock_retry,
                    )
        except Exception:
            try:
                self.conn.close()
            except Exception:
                pass
            raise

    def _record_lock_retry(self, _attempt: int, _exc: BaseException) -> None:
        self.lock_retry_count += 1

    def _init_read_only_pragmas(self) -> None:
        """Applies connection-local PRAGMAs without acquiring any DB write lock."""
        self.conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA synchronous = NORMAL;")
        self.conn.execute("PRAGMA temp_store = MEMORY;")

    def _ensure_wal_mode(self) -> None:
        """Switches to WAL mode only when the DB is not already in WAL mode."""
        row = self.conn.execute("PRAGMA journal_mode;").fetchone()
        cur_mode = str(row[0]).lower() if row and row[0] is not None else ""
        if cur_mode != "wal":
            self.conn.execute("PRAGMA journal_mode = WAL;")

    def _inspect_existing_schema(self) -> bool:
        """Read-only schema inspection & downgrade guard.

        Returns True only when DDL creation or schema_version update is actually needed.
        """
        existing_tables = {
            str(r[0])
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        has_all_tables = _REQUIRED_CORE_TABLES.issubset(existing_tables)
        db_ver_raw: Optional[str] = None
        if "schema_meta" in existing_tables:
            row = self.conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version' LIMIT 1"
            ).fetchone()
            if row is not None and row[0] is not None:
                db_ver_raw = str(row[0]).strip()
        self.db_schema_version = db_ver_raw

        if db_ver_raw:
            try:
                db_ver_int = int(db_ver_raw)
            except ValueError:
                db_ver_int = None
            if db_ver_int is not None and db_ver_int > SCHEMA_VERSION_INT:
                # Downgrade guard: never overwrite newer schema_version and refuse writes
                self.read_only = True
                invalidate_schema_cache(self.db_path)
                return False
            if db_ver_int == SCHEMA_VERSION_INT and has_all_tables:
                if self.db_path != ":memory:":
                    with _LOCK_REGISTRY_GUARD:
                        _VERIFIED_SCHEMA_CACHE[_canonical_db_key(self.db_path)] = (
                            SCHEMA_VERSION_INT,
                            db_ver_raw,
                        )
                return False

        return True

    def inspect_sqlite_capabilities(self) -> Dict[str, Any]:
        """Reports runtime SQLite version capabilities and active drawers_fts DDL compatibility."""
        ver_info = tuple(int(x) for x in sqlite3.sqlite_version_info[:3])
        supports_trigram = ver_info >= (3, 34, 0)
        supports_contentless_delete = ver_info >= (3, 43, 0)
        fts_row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'drawers_fts' LIMIT 1"
        ).fetchone()
        fts_sql = str(fts_row["sql"] or "") if fts_row else ""
        fts_lower = fts_sql.lower()
        fts_uses_trigram = "trigram" in fts_lower
        fts_uses_contentless_delete = "contentless_delete=1" in fts_lower.replace(" ", "")
        return {
            "sqlite_version": ".".join(str(x) for x in ver_info),
            "sqlite_version_info": list(ver_info),
            "supports_trigram": supports_trigram,
            "supports_contentless_delete": supports_contentless_delete,
            "fts_uses_trigram": fts_uses_trigram,
            "fts_uses_contentless_delete": fts_uses_contentless_delete,
            "trigram_compat_ok": (not fts_uses_trigram) or supports_trigram,
            "contentless_compat_ok": (not fts_uses_contentless_delete) or supports_contentless_delete,
            "db_schema_version": self.db_schema_version,
            "code_schema_version": SCHEMA_VERSION,
            "read_only": self.read_only,
        }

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
              source_app TEXT NOT NULL DEFAULT 'unknown',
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

            CREATE TABLE IF NOT EXISTS idempotency_keys (
              scope_key TEXT NOT NULL DEFAULT '',
              idempotency_key TEXT NOT NULL,
              payload_hash TEXT NOT NULL,
              drawer_id INTEGER REFERENCES drawers(id) ON DELETE SET NULL,
              response_json TEXT NOT NULL,
              status_code INTEGER NOT NULL DEFAULT 200,
              created_at TEXT NOT NULL,
              expires_at TEXT NOT NULL,
              PRIMARY KEY (scope_key, idempotency_key)
            );

            CREATE INDEX IF NOT EXISTS idx_idempotency_expires
              ON idempotency_keys(expires_at);
            """
        )

        # SQLite version guards:
        # - 3.43+: content='', contentless_delete=1, tokenize='trigram' (zero duplicate body)
        # - 3.34..3.42: tokenize='trigram' (standard FTS5 storage)
        # - <3.34: tokenize='unicode61' fallback (trigram unavailable; LIKE fallback handles short CJK)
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
        elif sqlite3.sqlite_version_info >= (3, 34, 0):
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
        else:
            fts_sql = """
            CREATE VIRTUAL TABLE IF NOT EXISTS drawers_fts USING fts5(
              title,
              body_text,
              tags,
              wing,
              room,
              tokenize='unicode61'
            );
            """
        self.conn.execute(fts_sql)
        cur_ver_row = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version' LIMIT 1"
        ).fetchone()
        cur_ver = str(cur_ver_row[0]).strip() if cur_ver_row and cur_ver_row[0] is not None else ""
        if cur_ver != SCHEMA_VERSION:
            self.conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
        self.db_schema_version = SCHEMA_VERSION
        if self.db_path != ":memory:":
            with _LOCK_REGISTRY_GUARD:
                _VERIFIED_SCHEMA_CACHE[_canonical_db_key(self.db_path)] = (
                    SCHEMA_VERSION_INT,
                    SCHEMA_VERSION,
                )

    def close(self) -> None:
        self.conn.close()

    def _assert_writable(self) -> None:
        if self.read_only:
            raise SchemaVersionError(
                f"Refusing write to {self.db_path}: database schema_version={self.db_schema_version} "
                f"is newer than supported version {SCHEMA_VERSION} (read-only downgrade guard active)."
            )

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """Serializes writes per DB path and retries transient SQLITE_BUSY on BEGIN IMMEDIATE."""
        self._assert_writable()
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

    def try_nonblocking_write(
        self,
        fn: Callable[[sqlite3.Connection], Any],
        *,
        timeout_ms: int = DEFAULT_NONBLOCKING_BUSY_TIMEOUT_MS,
    ) -> bool:
        """Best-effort short-timeout write without retry loop; skips cleanly on lock contention."""
        if self.read_only:
            return False
        if not self._write_lock.acquire(blocking=False):
            return False
        short_ms = max(1, min(200, int(timeout_ms)))
        in_write = False
        try:
            # Ensure no lingering read snapshot transaction before BEGIN IMMEDIATE (avoids SQLITE_BUSY_SNAPSHOT)
            if self.conn.in_transaction:
                try:
                    self.conn.execute("COMMIT")
                except sqlite3.Error:
                    try:
                        self.conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
            self.conn.execute(f"PRAGMA busy_timeout = {short_ms};")
            self.conn.execute("BEGIN IMMEDIATE")
            in_write = True
            fn(self.conn)
            self.conn.execute("COMMIT")
            in_write = False
            return True
        except sqlite3.Error:
            if in_write or self.conn.in_transaction:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            return False
        finally:
            try:
                self.conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
            except sqlite3.Error:
                pass
            self._write_lock.release()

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

    def prune_expired_idempotency_keys(self, *, now_ts: Optional[str] = None) -> int:
        """Deletes expired idempotency replay records without ever touching drawer rows."""
        cutoff = str(now_ts or now_iso())
        with self.write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM idempotency_keys WHERE expires_at <= ?",
                (cutoff,),
            )
            return int(cur.rowcount or 0)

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
        self._assert_writable()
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


def check_fts5_integrity(conn: sqlite3.Connection) -> Tuple[bool, str]:
    """Runs FTS5 built-in integrity-check plus active-drawer index coverage check.

    Returns `(ok, detail)` without modifying drawer data.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'drawers_fts' LIMIT 1"
    ).fetchone()
    if not exists:
        return True, "not_present"
    try:
        conn.execute("INSERT INTO drawers_fts(drawers_fts) VALUES('integrity-check')")
    except sqlite3.DatabaseError as exc:
        return False, str(exc)

    # For contentless FTS5 (content=''), built-in integrity-check verifies internal B-trees
    # but cannot detect active drawers missing from the index; cross-check via docsize shadow table.
    has_docsize = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'drawers_fts_docsize' LIMIT 1"
    ).fetchone()
    has_drawers = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'drawers' LIMIT 1"
    ).fetchone()
    if has_docsize and has_drawers:
        missing = conn.execute(
            """
            SELECT d.id
            FROM drawers d
            LEFT JOIN drawers_fts_docsize f ON f.id = d.id
            WHERE d.status = 'active' AND f.id IS NULL
            ORDER BY d.id ASC
            LIMIT 10
            """
        ).fetchall()
        if missing:
            sample = ", ".join(f"#{int(r['id'])}" for r in missing[:5])
            total_missing = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM drawers d
                    LEFT JOIN drawers_fts_docsize f ON f.id = d.id
                    WHERE d.status = 'active' AND f.id IS NULL
                    """
                ).fetchone()[0]
            )
            return False, f"missing_fts_rows={total_missing} ({sample})"
    return True, "ok"


def compute_drawers_digest(db_path: Path | str) -> Dict[str, Any]:
    """Computes deterministic row count and per-drawer uncompressed SHA-256 digest."""
    target = Path(db_path)
    if not target.exists():
        raise FileNotFoundError(f"Database file not found: {target}")
    conn = _connect_sqlite(str(target), timeout_sec=DEFAULT_SQLITE_TIMEOUT_SEC)
    try:
        conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS};")
        rows = conn.execute(
            """
            SELECT id, scope, wing, room, hall, author, source_app, title,
                   body_compressed, body_bytes, tags, importance, pinned,
                   status, superseded_by, created_at, updated_at
            FROM drawers
            ORDER BY id ASC
            """
        ).fetchall()
        overall = hashlib.sha256()
        per_drawer: Dict[int, str] = {}
        for r in rows:
            body_text = decompress_text(r["body_compressed"])
            h = hashlib.sha256()
            fields = (
                str(r["id"]),
                str(r["scope"]),
                str(r["wing"]),
                str(r["room"]),
                str(r["hall"]),
                str(r["author"]),
                str(r["source_app"]),
                str(r["title"]),
                body_text,
                str(r["body_bytes"]),
                str(r["tags"]),
                str(r["importance"]),
                str(r["pinned"]),
                str(r["status"]),
                "" if r["superseded_by"] is None else str(r["superseded_by"]),
                str(r["created_at"]),
                str(r["updated_at"]),
            )
            for f in fields:
                h.update(f.encode("utf-8"))
                h.update(b"\x1f")
            digest = h.hexdigest()
            per_drawer[int(r["id"])] = digest
            overall.update(digest.encode("ascii"))
            overall.update(b"\n")
        return {
            "count": len(rows),
            "overall_sha256": overall.hexdigest(),
            "per_drawer_sha256": per_drawer,
        }
    finally:
        conn.close()


def _verify_sqlite_file(db_file: Path) -> Tuple[bool, str, bool, str]:
    conn = _connect_sqlite(str(db_file), timeout_sec=DEFAULT_SQLITE_TIMEOUT_SEC)
    try:
        conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS};")
        ic_rows = conn.execute("PRAGMA integrity_check").fetchall()
        ic_vals = [str(r[0]) for r in ic_rows] if ic_rows else ["unknown"]
        ic_ok = ic_vals == ["ok"]
        ic_msg = "ok" if ic_ok else ", ".join(ic_vals[:3])
        fts_ok, fts_msg = check_fts5_integrity(conn)
        return ic_ok, ic_msg, fts_ok, fts_msg
    finally:
        conn.close()


def _sanitize_backup_label(label: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(label or "manual").strip()).strip("-_")
    return (cleaned or "manual")[:32]


def _remove_wal_sidecars(db_file: Path) -> List[str]:
    """Removes stale -wal, -shm, and -journal files alongside db_file."""
    removed: List[str] = []
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_file}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
            removed.append(str(sidecar))
    return removed


def backup_sqlite_db(
    src_path: Path | str = DEFAULT_DB_PATH,
    backup_dir: Optional[Path | str] = None,
    *,
    label: str = "manual",
    keep: int = DEFAULT_BACKUP_KEEP,
    pages: int = DEFAULT_BACKUP_PAGES,
    sleep_sec: float = DEFAULT_BACKUP_SLEEP_SEC,
    verify: bool = True,
) -> Dict[str, Any]:
    """Creates a WAL-safe chunked snapshot via sqlite3.Connection.backup() with retention pruning."""
    src_str = str(src_path)
    if src_str == ":memory:":
        raise ValueError("Cannot create file backup of an in-memory SQLite database")
    src_file = Path(src_str).resolve()
    if not src_file.exists():
        raise FileNotFoundError(f"Source database not found: {src_file}")

    dest_dir = Path(backup_dir).resolve() if backup_dir is not None else (src_file.parent / "backups")
    dest_dir.mkdir(parents=True, exist_ok=True)

    safe_label = _sanitize_backup_label(label)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%fZ")
    stem = src_file.stem
    final_path = dest_dir / f"{stem}_{stamp}_{safe_label}.db"
    tmp_path = dest_dir / f".{final_path.name}.tmp"

    chunk_pages = max(1, int(pages))
    chunk_sleep = max(0.0, float(sleep_sec))

    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    try:
        src_conn = _connect_sqlite(str(src_file), timeout_sec=DEFAULT_SQLITE_TIMEOUT_SEC)
        src_conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS};")
        dst_conn = _connect_sqlite(str(tmp_path), timeout_sec=DEFAULT_SQLITE_TIMEOUT_SEC)
        src_conn.backup(dst_conn, pages=chunk_pages, sleep=chunk_sleep)
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None

        _remove_wal_sidecars(tmp_path)
        os.replace(tmp_path, final_path)
        _remove_wal_sidecars(final_path)

        ic_ok, ic_msg, fts_ok, fts_msg = (True, "skipped", True, "skipped")
        if verify:
            ic_ok, ic_msg, fts_ok, fts_msg = _verify_sqlite_file(final_path)
            if not (ic_ok and fts_ok):
                try:
                    final_path.unlink()
                except OSError:
                    pass
                raise RuntimeError(
                    f"Backup verification failed (integrity={ic_msg}, fts5={fts_msg})"
                )

        pruned: List[str] = []
        keep_limit = int(keep)
        if keep_limit > 0:
            pattern = f"{stem}_*.db"
            existing = sorted(
                dest_dir.glob(pattern),
                key=lambda p: (p.stat().st_mtime_ns, p.name),
                reverse=True,
            )
            for old_file in existing[keep_limit:]:
                try:
                    old_file.unlink()
                    _remove_wal_sidecars(old_file)
                    pruned.append(str(old_file))
                except OSError:
                    pass

        return {
            "ok": True,
            "source_path": str(src_file),
            "backup_path": str(final_path),
            "size_bytes": final_path.stat().st_size,
            "integrity_ok": ic_ok,
            "integrity_detail": ic_msg,
            "fts_integrity_ok": fts_ok,
            "fts_integrity_detail": fts_msg,
            "pruned": pruned,
            "sqlite_version": sqlite3.sqlite_version,
        }
    except Exception:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass
        for leftover in (tmp_path, Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
            try:
                if leftover.exists():
                    leftover.unlink()
            except OSError:
                pass
        raise


def restore_sqlite_db(
    backup_path: Path | str,
    target_path: Path | str = DEFAULT_DB_PATH,
    *,
    verify_before_restore: bool = True,
    verify_after_restore: bool = True,
    pages: int = DEFAULT_BACKUP_PAGES,
    sleep_sec: float = DEFAULT_BACKUP_SLEEP_SEC,
) -> Dict[str, Any]:
    """Restores a verified backup snapshot to target_path after cleaning stale -wal/-shm sidecars.

    Callers MUST close all open SQLite connections to target_path before invoking restore.
    """
    src_backup = Path(backup_path).resolve()
    if not src_backup.exists():
        raise FileNotFoundError(f"Backup file not found: {src_backup}")
    dst_str = str(target_path)
    if dst_str == ":memory:":
        raise ValueError("Cannot restore backup into an in-memory SQLite database")
    dst_file = Path(dst_str).resolve()
    dst_file.parent.mkdir(parents=True, exist_ok=True)

    if verify_before_restore:
        ic_ok, ic_msg, fts_ok, fts_msg = _verify_sqlite_file(src_backup)
        if not (ic_ok and fts_ok):
            raise RuntimeError(
                f"Refusing to restore corrupted backup {src_backup} (integrity={ic_msg}, fts5={fts_msg})"
            )

    expected_digest = compute_drawers_digest(src_backup) if verify_after_restore else None

    chunk_pages = max(1, int(pages))
    chunk_sleep = max(0.0, float(sleep_sec))
    tmp_restore = dst_file.parent / f".{dst_file.name}.restore_{os.getpid()}_{time.time_ns()}.tmp"

    lock = _get_path_write_lock(str(dst_file))
    with lock:
        src_conn: Optional[sqlite3.Connection] = None
        dst_conn: Optional[sqlite3.Connection] = None
        try:
            src_conn = _connect_sqlite(str(src_backup), timeout_sec=DEFAULT_SQLITE_TIMEOUT_SEC)
            dst_conn = _connect_sqlite(str(tmp_restore), timeout_sec=DEFAULT_SQLITE_TIMEOUT_SEC)
            src_conn.backup(dst_conn, pages=chunk_pages, sleep=chunk_sleep)
            dst_conn.close()
            dst_conn = None
            src_conn.close()
            src_conn = None

            _remove_wal_sidecars(tmp_restore)
            removed_sidecars = _remove_wal_sidecars(dst_file)
            os.replace(tmp_restore, dst_file)
            removed_sidecars.extend(_remove_wal_sidecars(dst_file))
            invalidate_schema_cache(dst_file)
        except Exception:
            if dst_conn is not None:
                try:
                    dst_conn.close()
                except Exception:
                    pass
            if src_conn is not None:
                try:
                    src_conn.close()
                except Exception:
                    pass
            try:
                if tmp_restore.exists():
                    tmp_restore.unlink()
            except OSError:
                pass
            raise

    after_ic_ok, after_ic_msg, after_fts_ok, after_fts_msg = (True, "skipped", True, "skipped")
    digest_match = True
    actual_digest: Optional[Dict[str, Any]] = None
    if verify_after_restore:
        after_ic_ok, after_ic_msg, after_fts_ok, after_fts_msg = _verify_sqlite_file(dst_file)
        if not (after_ic_ok and after_fts_ok):
            raise RuntimeError(
                f"Post-restore verification failed (integrity={after_ic_msg}, fts5={after_fts_msg})"
            )
        actual_digest = compute_drawers_digest(dst_file)
        digest_match = (
            expected_digest is not None
            and actual_digest["count"] == expected_digest["count"]
            and actual_digest["overall_sha256"] == expected_digest["overall_sha256"]
        )
        if not digest_match:
            raise RuntimeError("Post-restore SHA-256 drawer digest mismatch")

    return {
        "ok": True,
        "backup_path": str(src_backup),
        "target_path": str(dst_file),
        "removed_sidecars": removed_sidecars,
        "integrity_ok": after_ic_ok,
        "fts_integrity_ok": after_fts_ok,
        "digest_match": digest_match,
        "drawer_count": actual_digest["count"] if actual_digest is not None else None,
        "overall_sha256": actual_digest["overall_sha256"] if actual_digest is not None else None,
    }
