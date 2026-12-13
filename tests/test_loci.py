"""Comprehensive test suite for Method of Loci core, MCP server, and CLI."""

from __future__ import annotations

import io
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.cli import main as cli_main
from adapters.mcp_server import LociMCPServer, _read_message, _write_message
from loci import MemoryPalace, PalaceStorage, PersonaRegistry, PersonaStore


class TestMethodOfLoci(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "test_palace.db"
        self.personas_dir = self.root / "personas"

        store = PersonaStore(self.personas_dir)
        store.ensure_initialized()
        store.set_default_persona("alpha")
        store.save_persona(
            persona_id="alpha",
            display_name="알파",
            aliases=["알파", "메이드", "alpha_core"],
            prompt="# Role: Alpha",
            addon_meta={"custom_app": {"export_key": "알파 - 메인"}},
        )
        store.save_persona(
            persona_id="beta",
            display_name="베타",
            aliases=["베타", "공작 영애"],
            prompt="# Role: Beta",
            addon_meta={"custom_app": {"export_key": "베타 - 전략가"}},
        )
        self.palace = MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir)

    def tearDown(self) -> None:
        self.palace.close()
        self.tmp_dir.cleanup()

    def test_persona_alias_normalization(self) -> None:
        reg = PersonaRegistry(personas_dir=self.personas_dir)
        self.assertEqual(reg.resolve_persona_id("알파"), "alpha")
        self.assertEqual(reg.resolve_persona_id("알파 - 메인"), "alpha")
        self.assertEqual(reg.resolve_persona_id("베타 - 전략가"), "beta")
        self.assertEqual(reg.resolve_persona_id("공작 영애"), "beta")
        self.assertEqual(reg.resolve_persona_id("shared"), "shared")
        self.assertEqual(reg.to_scope("새로운 AI 캐릭터"), "persona:새로운_ai_캐릭터")

    def test_strict_persona_isolation_and_shared_visibility(self) -> None:
        shared_res = self.palace.remember(
            scope="shared",
            wing="master",
            room="profile",
            title="사용자 커피 취향",
            body="콜드브루 고정 레시피 선호",
            importance=4,
        )
        alpha_res = self.palace.remember(
            persona="alpha",
            wing="private",
            room="secret",
            title="알파 전용 비밀 노트",
            body="알파의 비밀 메모 코드명 네온",
            importance=5,
        )
        beta_res = self.palace.remember(
            persona="베타 - 전략가",
            wing="private",
            room="secret",
            title="베타 전용 비밀 노트",
            body="베타만의 비밀 홍차 레시피 코드명 얼그레이",
            importance=5,
        )

        # Alpha sees shared + alpha, NEVER beta
        alpha_hits = self.palace.recall(persona="alpha", query="비밀", limit=10)
        alpha_ids = {r["id"] for r in alpha_hits}
        self.assertIn(alpha_res["id"], alpha_ids)
        self.assertNotIn(beta_res["id"], alpha_ids)
        self.assertIsNone(self.palace.get_drawer(beta_res["id"], persona="alpha"))
        self.assertIsNotNone(self.palace.get_drawer(shared_res["id"], persona="alpha"))

        # Beta cannot supersede or archive Alpha's drawer
        with self.assertRaises(PermissionError):
            self.palace.supersede(old_id=alpha_res["id"], persona="beta", body="변조 시도")
        arch = self.palace.archive(alpha_res["id"], persona="beta")
        self.assertFalse(arch["ok"])

        # Beta sees her own secret + shared
        beta_hits = self.palace.recall(persona="베타 - 전략가", query="얼그레이")
        self.assertEqual([r["id"] for r in beta_hits], [beta_res["id"]])

    def test_korean_hybrid_search_short_and_long_and_special_chars(self) -> None:
        d1 = self.palace.remember(
            scope="shared",
            wing="projects",
            room="matches",
            title="전략 시뮬레이션 3라운드 역전승",
            body="사막 심부에서 자원을 확보하고 동맹으로 마지막 교전을 뒤집음.",
            tags="전략,시뮬,역전승",
            importance=4,
        )
        d2 = self.palace.remember(
            persona="alpha",
            wing="private",
            room="notes",
            title="특수기호 검색 내성 확인",
            body="강아지 수인 캐릭터 관련 메모와 따옴표 테스트",
            tags="메모",
            importance=3,
        )

        # 3+ char trigram FTS5
        res_trigram = self.palace.recall(persona="alpha", query="시뮬레")
        self.assertEqual(res_trigram[0]["id"], d1["id"])

        # 1-char Korean query (LIKE metadata fallback)
        res_one = self.palace.recall(persona="alpha", query="전")
        self.assertEqual(res_one[0]["id"], d1["id"])

        # 2-char Korean query inside compressed body only (Pass 3 fallback)
        res_body_short = self.palace.recall(persona="alpha", query="수인")
        self.assertEqual(res_body_short[0]["id"], d2["id"])

        # FTS5 syntax injection characters should not crash
        res_weird = self.palace.recall(persona="alpha", query='"(자원)" OR :* [역전]')
        self.assertTrue(any(r["id"] == d1["id"] for r in res_weird))

    def test_supersede_and_contentless_fts_delete(self) -> None:
        old = self.palace.remember(
            scope="shared",
            wing="coding",
            room="stack",
            title="기억 궁전 런타임 선택",
            body="초기에는 이중 런타임 구성을 검토했다.",
            tags="런타임,초기",
            importance=4,
            pinned=True,
        )
        sup = self.palace.supersede(
            old_id=old["id"],
            persona="alpha",
            title="기억 궁전 런타임 선택",
            body="순수 Python 표준 라이브러리 모듈 구조로 확정했다.",
            tags="런타임,파이썬",
        )

        active_hits = self.palace.recall(persona="alpha", query="런타임")
        self.assertEqual([r["id"] for r in active_hits], [sup["new_id"]])

        new_drawer = self.palace.get_drawer(sup["new_id"], persona="alpha")
        self.assertIsNotNone(new_drawer)
        self.assertTrue(any(rel["rel_type"] == "supersedes" for rel in new_drawer["relations"]))

        # Hard delete must also clean contentless FTS5 index
        deleted = self.palace.archive(sup["new_id"], persona="alpha", hard_delete=True)
        self.assertTrue(deleted["ok"])
        after = self.palace.recall(persona="alpha", query="표준 라이브러리")
        self.assertEqual(after, [])

    def test_compression_and_wakeup_budget(self) -> None:
        self.palace.set_identity("공용 L0 요약 테스트", scope="shared")
        self.palace.set_identity("알파 L0 요약 테스트", scope="persona:alpha")
        long_body = ("반복되는 아키텍처 로그 문장입니다. " * 120).strip()
        created = self.palace.remember(
            persona="alpha",
            wing="coding",
            room="logs",
            title="장문 압축 테스트",
            body=long_body,
            importance=5,
            pinned=True,
        )
        drawer = self.palace.get_drawer(created["id"], persona="alpha")
        self.assertEqual(drawer["body"], long_body)
        self.assertLess(drawer["compressed_bytes"], drawer["body_bytes"] // 4)

        self.palace.post_lounge(author="beta", channel="main", body="베타가 라운지에 인사했습니다.")
        wake = self.palace.wakeup(persona="alpha", max_chars=260)
        self.assertLessEqual(len(wake["text"]), 260)
        self.assertIn("L0[shared]", wake["text"])

    def test_mcp_server_protocol_and_framing(self) -> None:
        server = LociMCPServer(db_path=self.db_path, default_persona="alpha", personas_dir=self.personas_dir)
        try:
            init_resp = server.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
            )
            self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")

            tools_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
            self.assertEqual(len(tool_names), 7)
            self.assertIn("loci_wakeup", tool_names)
            self.assertIn("loci_mood", tool_names)

            rem_resp = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "loci_remember",
                        "arguments": {
                            "title": "MCP 저장 테스트",
                            "body": "JSON-RPC stdio 호출 검증",
                            "wing": "coding",
                            "room": "mcp",
                            "importance": 4,
                        },
                    },
                }
            )
            self.assertFalse(rem_resp["result"]["isError"])

            rec_resp = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "loci_recall", "arguments": {"query": "stdio"}},
                }
            )
            self.assertIn("MCP 저장 테스트", rec_resp["result"]["content"][0]["text"])

            for framing in ("ndjson", "content-length"):
                buf = io.BytesIO()
                _write_message(buf, {"jsonrpc": "2.0", "id": 9, "method": "ping"}, framing)
                buf.seek(0)
                parsed, detected = _read_message(buf)
                self.assertEqual(detected, framing)
                self.assertEqual(parsed["method"], "ping")
        finally:
            server.close()

    def test_cli_smoke(self) -> None:
        rc = cli_main(
            ["--db", str(self.db_path), "--personas-dir", str(self.personas_dir), "-p", "alpha", "map"]
        )
        self.assertEqual(rc, 0)

    def test_concurrent_wal_writes(self) -> None:
        errors = []

        def worker(idx: int) -> None:
            try:
                with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as p:
                    for n in range(10):
                        p.remember(
                            persona="alpha" if idx % 2 == 0 else "beta",
                            wing="stress",
                            room=f"t{idx}",
                            hall="episode",
                            title=f"동시쓰기 {idx}-{n}",
                            body=f"스레드 {idx}의 {n}번째 WAL 동시 접근 테스트 데이터",
                            dedupe=False,
                        )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        stats = self.palace.stats()
        total = sum(row["count"] for row in stats["breakdown"])
        self.assertEqual(total, 60)

    def test_doctor_healthy_and_scaling_warnings(self) -> None:
        # 1. Clean state -> HEALTHY
        self.palace.remember(
            persona="alpha",
            wing="master",
            room="profile",
            hall="fact",
            title="클린 핵심 프로필",
            body="정상 태그가 달린 서랍",
            tags="profile,core",
            importance=4,
            pinned=True,
        )
        rep_clean = self.palace.doctor(persona="alpha")
        self.assertEqual(rep_clean["grade"], "HEALTHY")
        self.assertTrue(rep_clean["healthy"])
        self.assertEqual(rep_clean["sqlite_integrity"], "ok")
        self.assertEqual(rep_clean["findings"], [])

        # 2. Simulate scaling bottlenecks: pinned overload, L1 overflow, room sprawl, untagged, duplicate titles, wakeup truncation
        for i in range(7):
            self.palace.remember(
                persona="alpha",
                wing="sprawl",
                room=f"room_{i}",
                hall="decision",
                title=f"중요 결정 항목 번호 {i} — 꽤 긴 제목으로 wakeup 예산 테스트",
                body=f"상세 본문 {i}",
                tags="" if i < 2 else f"tag{i}",
                importance=5,
                pinned=(i < 4),
            )
        # Same-room normalized duplicate titles via episode hall (non-dedupe)
        self.palace.remember(
            persona="alpha",
            wing="private",
            room="episodes",
            hall="episode",
            title="중복 에피소드 제목",
            body="첫 번째 기록",
            tags="dup",
            importance=3,
        )
        self.palace.remember(
            persona="alpha",
            wing="private",
            room="episodes",
            hall="episode",
            title="중복에피소드제목",
            body="두 번째 기록",
            tags="dup",
            importance=3,
        )

        before_count = self.palace.stats()["breakdown"]
        rep_warn = self.palace.doctor(
            persona="alpha",
            max_chars=260,
            max_highlights=4,
            max_pinned=3,
            max_rooms=5,
        )
        after_count = self.palace.stats()["breakdown"]
        # Read-only guarantee
        self.assertEqual(before_count, after_count)
        self.assertEqual(rep_warn["grade"], "WARN")
        self.assertFalse(rep_warn["healthy"])
        codes = {f["code"] for f in rep_warn["findings"]}
        self.assertIn("pinned_overload", codes)
        self.assertIn("l1_anchor_overflow", codes)
        self.assertIn("wakeup_truncated", codes)
        self.assertIn("room_sprawl", codes)
        self.assertIn("untagged_drawers", codes)
        self.assertIn("duplicate_titles", codes)

        # CLI doctor returns 0 by default on WARN, and 1 with --strict
        rc_default = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "-p", "alpha",
                "doctor",
                "--max-pinned", "3",
                "--max-highlights", "4",
                "--max-rooms", "5",
                "--max-chars", "260",
            ]
        )
        self.assertEqual(rc_default, 0)

        rc_strict = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "-p", "alpha",
                "doctor",
                "--max-pinned", "3",
                "--strict",
            ]
        )
        self.assertEqual(rc_strict, 1)

    def test_sqlite_busy_retry_guard_recovers_from_exclusive_lock(self) -> None:
        # Prepare a guarded storage with a tiny busy_timeout so SQLITE_BUSY fires deterministically
        guarded = PalaceStorage(
            self.db_path,
            busy_timeout_ms=15,
            write_max_retries=12,
            write_retry_base_sec=0.02,
        )
        lock_acquired = threading.Event()
        release_done = threading.Event()
        lock_errors = []

        def hold_lock() -> None:
            blocker = None
            try:
                blocker = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
                blocker.execute("BEGIN EXCLUSIVE")
                lock_acquired.set()
                time.sleep(0.14)
                blocker.execute("COMMIT")
            except Exception as exc:
                lock_errors.append(exc)
                lock_acquired.set()
            finally:
                if blocker is not None:
                    blocker.close()
                release_done.set()

        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        self.assertTrue(lock_acquired.wait(timeout=3.0))
        self.assertEqual(lock_errors, [])

        try:
            with guarded.write_tx() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO identities(scope, display_name, summary, updated_at)
                    VALUES ('persona:alpha', '알파', 'busy-retry-recovered', '2026-12-13T00:00:00Z')
                    """
                )
            self.assertGreaterEqual(guarded.lock_retry_count, 1)
            row = guarded.conn.execute(
                "SELECT summary FROM identities WHERE scope = 'persona:alpha'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["summary"], "busy-retry-recovered")
        finally:
            guarded.close()
            release_done.wait(timeout=3.0)

    def test_multiprocess_wal_concurrent_writes_and_integrity(self) -> None:
        worker_code = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT_DIR)!r})\n"
            "from loci import MemoryPalace\n"
            "db_path, pdir, wid = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
            "persona_id = 'alpha' if wid % 2 == 0 else 'beta'\n"
            "with MemoryPalace(db_path=db_path, personas_dir=pdir) as p:\n"
            "    last_id = None\n"
            "    for n in range(12):\n"
            "        res = p.remember(\n"
            "            persona=persona_id,\n"
            "            wing='mp_stress',\n"
            "            room=f'proc_{wid}',\n"
            "            hall='episode',\n"
            "            title=f'mp-{wid}-{n}',\n"
            "            body=f'multiprocess wal contention payload {wid}:{n}',\n"
            "            tags=f'mp,w{wid}',\n"
            "            dedupe=False,\n"
            "        )\n"
            "        last_id = res['id']\n"
            "    p.supersede(\n"
            "        old_id=last_id,\n"
            "        persona=persona_id,\n"
            "        title=f'mp-{wid}-superseded',\n"
            "        body=f'updated final entry for worker {wid}',\n"
            "        tags=f'mp,w{wid},updated',\n"
            "    )\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code, str(self.db_path), str(self.personas_dir), str(wid)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            for wid in range(4)
        ]
        failures = []
        for wid, proc in enumerate(procs):
            out, err = proc.communicate(timeout=30)
            if proc.returncode != 0:
                failures.append((wid, proc.returncode, out, err))
        self.assertEqual(failures, [])

        # Verify total counts, integrity check, and FTS search consistency
        stats = self.palace.stats()
        active_cnt = sum(r["count"] for r in stats["breakdown"] if r["status"] == "active")
        superseded_cnt = sum(r["count"] for r in stats["breakdown"] if r["status"] == "superseded")
        self.assertEqual(active_cnt, 48)
        self.assertEqual(superseded_cnt, 4)

        integrity = self.palace.storage.conn.execute("PRAGMA integrity_check;").fetchone()[0]
        self.assertEqual(str(integrity).lower(), "ok")
        hits = self.palace.recall(query="updated final entry", persona="alpha", limit=10)
        self.assertGreaterEqual(len(hits), 2)


if __name__ == "__main__":
    unittest.main()
