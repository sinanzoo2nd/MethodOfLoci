"""Phase A safety net, pre-fix failure reproduction, and multiprocess regression harness.

Covers the 2nd Persona Council design review contracts:
1. Chunked WAL-safe sqlite3.Connection.backup(), retention pruning, .gitignore guard,
   stale -wal/-shm cleanup on restore, and per-drawer SHA-256 verification.
2. Zero redundant schema_meta writes on init + downgrade guard when DB schema_version > code version.
3. Non-blocking best-effort recall access_count updates under active write locks (p95 <= 500ms).
4. Atomic supersede() inside write_tx() blocking TOCTOU double-branching.
5. doctor() FTS5 integrity-check + missing-index detection + SQLite 3.34/3.43 version guards.
6. Remember dedupe major-body-change warning contract without mutating schema v2.
7. Windows spawn 6-process multiprocess contention & integrity stress harness.
"""

from __future__ import annotations

import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.cli import main as cli_main
from adapters.mcp_server import LociMCPServer
from loci import (
    LocalHubConfigStore,
    MemoryPalace,
    PalaceStorage,
    PersonaMoodStore,
    PersonaStore,
    backup_sqlite_db,
    compute_drawers_digest,
    restore_sqlite_db,
)
from loci.search import clear_access_cooldown_cache
from sidecars.loci_stage.hub_router import HubRouter


def _create_test_personas(personas_dir: Path) -> None:
    store = PersonaStore(personas_dir)
    store.ensure_initialized()
    store.set_default_persona("alpha")
    store.save_persona(
        persona_id="alpha",
        display_name="알파",
        aliases=["알파"],
        prompt="# Role: Alpha",
    )
    store.save_persona(
        persona_id="beta",
        display_name="베타",
        aliases=["베타"],
        prompt="# Role: Beta",
    )


class TestPhaseASafetyNetAndRegression(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "palace.db"
        self.personas_dir = self.root / "personas"
        self.backup_dir = self.root / "backups"
        _create_test_personas(self.personas_dir)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_gitignore_protects_backup_directory(self) -> None:
        gitignore_text = (ROOT_DIR / ".gitignore").read_text(encoding="utf-8")
        lines = {line.strip() for line in gitignore_text.splitlines()}
        self.assertIn("data/backups/", lines)

    def test_backup_restore_rehearsal_with_stale_wal_and_sha256(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.remember(
                scope="shared",
                wing="projects",
                room="phase_a",
                title="백업 원본 기억 1",
                body="운영 데이터베이스 무손실 SHA-256 검증용 본문 데이터입니다.",
                tags="backup,sha256",
                importance=4,
            )
            palace.remember(
                persona="alpha",
                wing="private",
                room="bond",
                title="알파 사적 기억",
                body="절대 유실되어서는 안 되는 사적 관계 기억입니다.",
                tags="private,bond",
                importance=5,
                pinned=True,
            )
            expected_digest = compute_drawers_digest(self.db_path)

            # Create 4 backups with keep=2 -> verify pruning leaves exactly 2 snapshots
            snap = None
            for idx in range(4):
                snap = backup_sqlite_db(
                    self.db_path,
                    backup_dir=self.backup_dir,
                    label=f"rehearsal_{idx}",
                    keep=2,
                    pages=16,
                    sleep_sec=0.001,
                    verify=True,
                )
                time.sleep(0.015)

            assert snap is not None
            self.assertTrue(snap["ok"])
            self.assertTrue(snap["integrity_ok"])
            self.assertTrue(snap["fts_integrity_ok"])
            remaining = list(self.backup_dir.glob("palace_*.db"))
            self.assertEqual(len(remaining), 2)

            # Mutate live DB (writing uncommitted WAL frames) so live diverges from backup
            palace.remember(
                scope="shared",
                wing="projects",
                room="phase_a",
                title="오염전용토큰XYZ",
                body="복원 시 사라져야 할 후속 변경 오염전용토큰XYZ",
                tags="dirtyxyz",
            )
            dirty_digest = compute_drawers_digest(self.db_path)
            self.assertNotEqual(dirty_digest["overall_sha256"], expected_digest["overall_sha256"])

        # Plant stale -wal/-shm files explicitly before restore to simulate dirty crash state
        wal_path = Path(f"{self.db_path}-wal")
        shm_path = Path(f"{self.db_path}-shm")
        if not wal_path.exists():
            wal_path.write_bytes(b"stale-wal-garbage")
        if not shm_path.exists():
            shm_path.write_bytes(b"stale-shm-garbage")

        restored = restore_sqlite_db(
            snap["backup_path"],
            self.db_path,
            verify_before_restore=True,
            verify_after_restore=True,
        )
        self.assertTrue(restored["ok"])
        self.assertTrue(restored["digest_match"])
        self.assertEqual(restored["drawer_count"], expected_digest["count"])
        self.assertEqual(restored["overall_sha256"], expected_digest["overall_sha256"])
        self.assertFalse(wal_path.exists())
        self.assertFalse(shm_path.exists())

        # Verify restored DB searches cleanly without dirty data
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            hits_dirty = palace.recall(persona="alpha", query="오염전용토큰XYZ")
            self.assertEqual(hits_dirty, [])
            hits_clean = palace.recall(persona="alpha", query="무손실 SHA-256")
            self.assertEqual(len(hits_clean), 1)

        # CLI backup smoke test
        rc = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "backup",
                "--backup-dir", str(self.backup_dir),
                "--label", "cli_smoke",
                "--keep", "3",
            ]
        )
        self.assertEqual(rc, 0)

    def test_repro_init_skips_redundant_schema_meta_write_under_exclusive_lock(self) -> None:
        # First initialize DB normally
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.remember(scope="shared", wing="test", room="init", title="초기화 기준", body="내용")

        # Hold an active write lock from another connection so ANY write during __init__ fails immediately
        blocker = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            storage = PalaceStorage(
                self.db_path,
                busy_timeout_ms=40,
                write_max_retries=0,
            )
            try:
                self.assertFalse(storage.read_only)
                row = storage.conn.execute("SELECT COUNT(*) FROM drawers").fetchone()
                self.assertEqual(int(row[0]), 1)
            finally:
                storage.close()
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()

    def test_repro_downgrade_guard_blocks_writes_on_newer_schema_version(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.remember(scope="shared", wing="test", room="ver", title="미래 버전 보호", body="본문")

        # Simulate a DB already migrated to future schema version 99
        raw = sqlite3.connect(str(self.db_path), isolation_level=None)
        try:
            raw.execute("UPDATE schema_meta SET value = '99' WHERE key = 'schema_version'")
        finally:
            raw.close()

        # Opening with current code must NOT overwrite schema_version back to 2 and MUST refuse writes
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            self.assertTrue(palace.storage.read_only)
            ver = palace.storage.conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()["value"]
            self.assertEqual(str(ver), "99")
            with self.assertRaises(RuntimeError):
                palace.remember(scope="shared", wing="test", room="ver", title="차단되어야 함", body="실패")
            # Reads must still succeed cleanly in read-only downgrade-guarded mode
            hits = palace.recall(persona="alpha", query="미래 버전")
            self.assertEqual(len(hits), 1)

    def test_repro_recall_nonblocking_under_write_lock_p95_under_500ms(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            for i in range(15):
                palace.remember(
                    scope="shared",
                    wing="perf",
                    room="lock",
                    title=f"비블로킹 회상 테스트 항목 {i}",
                    body=f"동시 쓰기 락 중에도 즉시 반환되어야 하는 기억 본문 {i}",
                    tags="nonblocking,recall",
                )

        # Open reader palace BEFORE acquiring write lock so we strictly measure recall() under lock
        palace = MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir)
        lock_ready = threading.Event()
        release_evt = threading.Event()

        def hold_write_lock() -> None:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
            try:
                conn.execute("BEGIN IMMEDIATE")
                lock_ready.set()
                # Hold the write lock for 3.0s unless released early after recalls finish
                release_evt.wait(timeout=3.0)
                conn.execute("ROLLBACK")
            finally:
                conn.close()

        t = threading.Thread(target=hold_write_lock, daemon=True)
        t.start()
        self.assertTrue(lock_ready.wait(timeout=3.0))

        latencies_ms = []
        try:
            for _ in range(10):
                t0 = time.perf_counter()
                rows = palace.recall(persona="alpha", query="비블로킹 회상", limit=5)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                self.assertGreaterEqual(len(rows), 1)
                latencies_ms.append(dt_ms)
        finally:
            release_evt.set()
            t.join(timeout=4.0)
            palace.close()

        latencies_ms.sort()
        p95_idx = min(len(latencies_ms) - 1, max(0, math.ceil(len(latencies_ms) * 0.95) - 1))
        p95 = latencies_ms[p95_idx]
        self.assertLessEqual(
            p95,
            500.0,
            f"Expected recall p95 <= 500ms under active write lock, got {p95:.1f}ms ({latencies_ms})",
        )

    def test_repro_supersede_toctou_double_branch_blocked_deterministically(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            old = palace.remember(
                scope="shared",
                wing="coding",
                room="race",
                title="동시 supersede 대상",
                body="초기 사실 내용",
                tags="race",
            )
            old_id = old["id"]

            # Deterministically interleave two supersede() calls on the exact same old_id
            entered_hook = threading.Event()
            release_hook = threading.Event()

            def hook_once() -> None:
                entered_hook.set()
                release_hook.wait(timeout=3.0)

            results = []
            errors = []

            def worker_first() -> None:
                try:
                    with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as p1:
                        res = p1.supersede(
                            old_id=old_id,
                            persona="alpha",
                            body="첫 번째 갱신 분기",
                            _before_write_hook=hook_once,
                        )
                        results.append(("w1", res))
                except Exception as exc:
                    errors.append(("w1", exc))

            def worker_second() -> None:
                try:
                    entered_hook.wait(timeout=2.0)
                    with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as p2:
                        res = p2.supersede(
                            old_id=old_id,
                            persona="alpha",
                            body="두 번째 갱신 분기",
                        )
                        results.append(("w2", res))
                except Exception as exc:
                    errors.append(("w2", exc))
                finally:
                    release_hook.set()

            t1 = threading.Thread(target=worker_first)
            t2 = threading.Thread(target=worker_second)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            self.assertEqual(len(results), 1, f"Exactly one supersede must succeed, got results={results}, errors={errors}")
            self.assertEqual(len(errors), 1, f"Second concurrent supersede must fail, got results={results}, errors={errors}")
            self.assertIsInstance(errors[0][1], ValueError)

            active_rows = palace.storage.conn.execute(
                "SELECT id FROM drawers WHERE wing = 'coding' AND room = 'race' AND status = 'active'"
            ).fetchall()
            self.assertEqual(len(active_rows), 1)

    def test_repro_doctor_detects_fts5_missing_row_and_reports_sqlite_caps(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            created = palace.remember(
                scope="shared",
                wing="coding",
                room="fts",
                title="FTS5 무결성 점검 대상",
                body="정상 색인되어야 하는 서랍 본문",
                tags="fts5,check",
            )
            rep_ok = palace.doctor(persona="alpha")
            self.assertEqual(rep_ok.get("fts_integrity"), "ok")
            self.assertIn("sqlite_capabilities", rep_ok)

            # Deliberately drop row from contentless FTS5 while keeping active drawer
            palace.storage.delete_fts(created["id"])
            rep_bad = palace.doctor(persona="alpha")
            self.assertEqual(rep_bad["grade"], "CRITICAL")
            codes = {f["code"] for f in rep_bad["findings"]}
            self.assertIn("fts5_integrity", codes)

    def test_repro_dedupe_major_body_change_returns_warning(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.remember(
                scope="shared",
                wing="coding",
                room="policy",
                title="아키텍처 저장소 정책",
                body="외부 의존성 0의 순수 Python 표준 라이브러리와 단일 SQLite WAL만 사용합니다.",
                tags="policy",
            )
            # Minor typo fix -> no major-change warning
            minor = palace.remember(
                scope="shared",
                wing="coding",
                room="policy",
                title="아키텍처 저장소 정책",
                body="외부 의존성 0의 순수 Python 표준 라이브러리와 단일 SQLite3 WAL만 사용합니다.",
                tags="policy",
            )
            self.assertEqual(minor["action"], "updated")
            self.assertFalse(minor.get("warning"))

            # Completely different body under same title -> emits warning while preserving v2 contract
            major = palace.remember(
                scope="shared",
                wing="coding",
                room="policy",
                title="아키텍처 저장소 정책",
                body="분산 클러스터 기반 외부 PostgreSQL 및 Kafka 이벤트 파이프라인으로 전면 이관했습니다.",
                tags="policy",
            )
            self.assertEqual(major["action"], "updated")
            self.assertEqual(major.get("warning"), "dedupe_major_body_change")

    def test_repro_sqlite_version_guards_trigram_fallback_and_compat_warning(self) -> None:
        legacy_db = self.root / "legacy_333.db"
        with mock.patch("loci.storage.sqlite3.sqlite_version_info", (3, 33, 0)):
            with MemoryPalace(db_path=legacy_db, personas_dir=self.personas_dir) as palace:
                palace.remember(
                    scope="shared",
                    wing="compat",
                    room="legacy",
                    title="구버전 SQLite 폴백 테스트",
                    body="trigram 미지원 환경에서도 정상 검색되어야 합니다.",
                    tags="legacy,sqlite",
                )
                fts_sql = palace.storage.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='drawers_fts'"
                ).fetchone()["sql"]
                self.assertIn("unicode61", fts_sql.lower())
                hits = palace.recall(persona="alpha", query="폴백")
                self.assertEqual(len(hits), 1)

        # Simulate opening a 3.43+ contentless_delete=1 DB under older 3.42 SQLite
        modern_db = self.root / "modern_350.db"
        with MemoryPalace(db_path=modern_db, personas_dir=self.personas_dir) as palace:
            palace.remember(scope="shared", wing="compat", room="mod", title="최신DB", body="본문", tags="mod")
        with mock.patch("loci.storage.sqlite3.sqlite_version_info", (3, 42, 0)):
            with mock.patch("loci.palace.sqlite3.sqlite_version_info", (3, 42, 0)):
                with MemoryPalace(db_path=modern_db, personas_dir=self.personas_dir) as palace:
                    rep = palace.doctor(persona="alpha")
                    codes = {f["code"] for f in rep["findings"]}
                    self.assertIn("sqlite_contentless_compat", codes)

    def test_mcp_low_token_contract_preserved(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.set_identity("공용 프로필 요약", scope="shared")
            palace.set_identity("알파 정체성 요약", scope="persona:alpha")
            palace.remember(
                scope="shared",
                wing="projects",
                room="contract",
                title="저토큰 계약 검증",
                body="MCP 응답에 내부 메타데이터가 섞이지 않아야 합니다.",
                tags="mcp,token",
                importance=4,
            )
        srv = LociMCPServer(db_path=self.db_path, default_persona="alpha", personas_dir=self.personas_dir)
        try:
            wake_text, wake_err = srv.call_tool("loci_wakeup", {"max_chars": 1400})
            self.assertFalse(wake_err)
            self.assertLessEqual(len(wake_text), 1400)
            rec_text, rec_err = srv.call_tool("loci_recall", {"query": "저토큰 계약"})
            self.assertFalse(rec_err)
            self.assertIn("저토큰 계약 검증", rec_text)
            self.assertNotIn("valid_from", rec_text)
            self.assertNotIn("decay", rec_text)
        finally:
            srv.close()

    def test_phase_a_multiprocess_spawn_6procs_contention_harness(self) -> None:
        # Log actual runtime SQLite version as required by council review
        self.assertGreaterEqual(sqlite3.sqlite_version_info, (3, 34, 0))

        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            shared_seed = palace.remember(
                scope="shared",
                wing="mp_harness",
                room="shared_target",
                title="경합 supersede 공용 시드",
                body="6개 프로세스가 동시에 supersede 경합하는 시드 서랍",
                tags="seed,contention",
            )
            seed_id = shared_seed["id"]

        worker_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(ROOT_DIR)!r})\n"
            "from loci import MemoryPalace\n"
            "db_path, pdir, wid, seed_id = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])\n"
            "persona_id = 'alpha' if wid % 2 == 0 else 'beta'\n"
            "sup_ok = 0\n"
            "sup_rejected = 0\n"
            "with MemoryPalace(db_path=db_path, personas_dir=pdir) as p:\n"
            "    try:\n"
            "        p.supersede(old_id=seed_id, persona=persona_id, body=f'winner-{wid}')\n"
            "        sup_ok += 1\n"
            "    except ValueError:\n"
            "        sup_rejected += 1\n"
            "    for op in range(34):\n"
            "        if op % 3 == 0:\n"
            "            p.remember(\n"
            "                persona=persona_id,\n"
            "                wing='mp_harness',\n"
            "                room=f'w{wid}',\n"
            "                hall='episode',\n"
            "                title=f'mp-{wid}-{op}',\n"
            "                body=f'spawn multiprocess stress payload {wid}:{op}',\n"
            "                tags=f'mp,w{wid}',\n"
            "                dedupe=False,\n"
            "            )\n"
            "        else:\n"
            "            rows = p.recall(persona=persona_id, query='spawn multiprocess', limit=5)\n"
            "            assert isinstance(rows, list)\n"
            "print(f'OK:{wid}:{sup_ok}:{sup_rejected}')\n"
        )

        # 6 processes x 34 ops = 204 ops per round, run across 3 rounds
        expected_added = 0
        for rnd in range(3):
            with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                if rnd > 0:
                    seed_id = palace.remember(
                        scope="shared",
                        wing="mp_harness",
                        room=f"shared_target_{rnd}",
                        title=f"경합 supersede 공용 시드 {rnd}",
                        body=f"라운드 {rnd} 시드",
                        tags="seed,contention",
                    )["id"]
            procs = [
                subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        worker_code,
                        str(self.db_path),
                        str(self.personas_dir),
                        str(wid),
                        str(seed_id),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                for wid in range(6)
            ]
            winners = 0
            rejections = 0
            failures = []
            for wid, proc in enumerate(procs):
                out, err = proc.communicate(timeout=45)
                if proc.returncode != 0 or "database is locked" in (out + err).lower():
                    failures.append((rnd, wid, proc.returncode, out, err))
                else:
                    for line in out.splitlines():
                        if line.startswith("OK:"):
                            parts = line.split(":")
                            winners += int(parts[2])
                            rejections += int(parts[3])
            self.assertEqual(failures, [], f"Multiprocess round {rnd} failures: {failures}")
            self.assertEqual(winners, 1, f"Round {rnd} expected exactly 1 supersede winner, got {winners}")
            self.assertEqual(rejections, 5, f"Round {rnd} expected 5 supersede rejections, got {rejections}")
            # Each worker writes op in {0,3,6,9,12,15,18,21,24,27,30,33} = 12 drawers * 6 procs = 72
            expected_added += 72

        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            rep = palace.doctor(persona="alpha")
            self.assertEqual(rep["sqlite_integrity"], "ok")
            self.assertEqual(rep["fts_integrity"], "ok")
            # 3 rounds * 1 active superseded-winner seed + expected_added episodes
            active_total = palace.storage.conn.execute(
                "SELECT COUNT(*) FROM drawers WHERE status = 'active'"
            ).fetchone()[0]
            self.assertEqual(int(active_total), 3 + expected_added)

    def test_hub_read_endpoints_nonblocking_under_write_lock(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.set_identity("허브 테스트 정체성", scope="shared")
            palace.remember(
                scope="shared",
                wing="hub",
                room="read",
                title="허브 비블로킹 조회 항목",
                body="외부 쓰기 락 중에도 허브 읽기 API가 즉시 응답해야 합니다.",
                tags="hub,read",
                importance=4,
            )

        auth = LocalHubConfigStore(self.root / "local_hub.json")
        token = auth.get_token()
        moods = PersonaMoodStore(self.root / "persona_mood.json", personas_dir=self.personas_dir)
        router = HubRouter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            mood_store=moods,
            auth_store=auth,
        )
        headers = {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {token}"}

        blocker = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            t0 = time.perf_counter()
            st_w, body_w, _ = router.handle_post("/api/v1/palace/wakeup", {"persona": "alpha"}, headers)
            st_r, body_r, _ = router.handle_post(
                "/api/v1/palace/recall",
                {"persona": "alpha", "query": "허브 비블로킹"},
                headers,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(st_w, 200)
            self.assertTrue(body_w["ok"])
            self.assertEqual(st_r, 200)
            self.assertGreaterEqual(body_r["count"], 1)
            self.assertLessEqual(elapsed_ms, 500.0, f"Hub read endpoints blocked: {elapsed_ms:.1f}ms")
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()

    def test_access_count_cooldown_limits_redundant_writes(self) -> None:
        clear_access_cooldown_cache()
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            created = palace.remember(
                scope="shared",
                wing="perf",
                room="cooldown",
                title="쿨다운 통계 서랍",
                body="60초 쿨다운 내 중복 access_count 갱신 억제 검증",
                tags="cooldown",
            )
            # First recall increments access_count to 1
            rows1 = palace.recall(persona="alpha", query="쿨다운 통계")
            self.assertEqual(len(rows1), 1)
            cnt1 = palace.get_drawer(created["id"], persona="alpha")["access_count"]
            self.assertEqual(cnt1, 1)

            # Immediate repeated recalls within 60s cooldown must NOT increment further
            for _ in range(5):
                palace.recall(persona="alpha", query="쿨다운 통계")
            cnt2 = palace.get_drawer(created["id"], persona="alpha")["access_count"]
            self.assertEqual(cnt2, 1)


if __name__ == "__main__":
    unittest.main()
