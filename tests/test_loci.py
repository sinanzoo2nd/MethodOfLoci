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
            self.assertEqual(len(tool_names), 8)
            self.assertIn("loci_wakeup", tool_names)
            self.assertIn("loci_reprioritize", tool_names)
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

    def test_wakeup_health_signal_crowded_suppression_and_budget_safety(self) -> None:
        self.palace.set_identity("공용 L0 요약", scope="shared")
        self.palace.set_identity("알파 L0 요약", scope="persona:alpha")

        # Healthy state -> zero-byte health signal
        self.palace.remember(
            scope="shared",
            wing="master",
            room="rules",
            title="활성 핵심 규칙",
            body="핵심 헌법",
            tags="rule",
            importance=5,
            pinned=True,
        )
        wake_ok = self.palace.wakeup(persona="alpha", max_chars=1400)
        self.assertEqual(wake_ok["health_warning"], "")
        self.assertFalse(wake_ok["health_signal_included"])
        self.assertNotIn("HEALTH[crowded]", wake_ok["text"])

        # Push shared anchors (11 total, 4 pinned) + private anchors (3 total, 2 pinned)
        # Split 3+3 pin limits trigger S_pin=4/3 while private 2/3 stays healthy
        shared_ids = []
        for idx in range(10):
            res = self.palace.remember(
                scope="shared",
                wing="projects",
                room="milestones",
                hall="decision",
                title=f"과거 완료 마일스톤 #{idx}",
                body=f"완료 보고서 {idx}",
                tags=f"m{idx}",
                importance=4,
                pinned=(idx < 3),
                dedupe=False,
            )
            shared_ids.append(res["id"])
        for idx in range(3):
            self.palace.remember(
                persona="alpha",
                wing="private",
                room="bond",
                hall="emotion",
                title=f"알파 사적 기억 #{idx}",
                body=f"소중한 기억 {idx}",
                tags=f"p{idx}",
                importance=4,
                pinned=(idx < 2),
                dedupe=False,
            )

        wake_crowded = self.palace.wakeup(persona="alpha", max_chars=1400)
        self.assertEqual(wake_crowded["anchor_total"], 14)
        self.assertEqual(wake_crowded["anchor_overflow"], 2)
        self.assertEqual(wake_crowded["shared_anchor_count"], 11)
        self.assertEqual(wake_crowded["private_anchor_count"], 3)
        self.assertEqual(wake_crowded["pinned_count"], 6)
        self.assertEqual(wake_crowded["shared_pinned_count"], 4)
        self.assertEqual(wake_crowded["private_pinned_count"], 2)
        self.assertEqual(wake_crowded["max_shared_pinned"], 3)
        self.assertEqual(wake_crowded["max_private_pinned"], 3)
        self.assertEqual(wake_crowded["shared_pinned_overflow"], 1)
        self.assertEqual(wake_crowded["private_pinned_overflow"], 0)
        self.assertEqual(wake_crowded["pinned_overflow"], 1)
        self.assertTrue(wake_crowded["health_signal_included"])
        self.assertLessEqual(len(wake_crowded["text"]), 1400)
        self.assertIn("HEALTH[crowded]:", wake_crowded["text"])
        self.assertIn("anchors=14/12 [S:11 P:3]", wake_crowded["text"])
        self.assertIn("S_pin=4/3", wake_crowded["text"])
        self.assertNotIn("P_pin=", wake_crowded["text"])

        # Legacy max_pinned fallback stays compatible when explicitly supplied alone
        wake_legacy = self.palace.wakeup(persona="alpha", max_chars=1400, max_pinned=5)
        self.assertIn("pinned=6/5 [S:4 P:2]", wake_legacy["text"])

        # Suppressed mode (e.g., RisuAI RP context) keeps metadata but omits line from prompt text
        wake_muted = self.palace.wakeup(persona="alpha", max_chars=1400, include_health_signal=False)
        self.assertTrue(bool(wake_muted["health_warning"]))
        self.assertFalse(wake_muted["health_signal_included"])
        self.assertNotIn("HEALTH[crowded]", wake_muted["text"])

        # Tight budget invariant must always hold
        wake_tight = self.palace.wakeup(persona="alpha", max_chars=260)
        self.assertLessEqual(len(wake_tight["text"]), 260)

        # Default wakeup budget (1800 chars) carries full crowded signal cleanly
        wake_default = self.palace.wakeup(persona="alpha")
        self.assertLessEqual(len(wake_default["text"]), 1800)
        self.assertTrue(wake_default["health_signal_included"])

        # Reprioritizing 3 pinned shared milestones back to library (with 2-stage confirmation) clears warning
        for did in shared_ids[:3]:
            self.palace.reprioritize_drawer(
                did,
                persona="alpha",
                importance=2,
                pinned=False,
                reason="완료 마일스톤 정리",
                confirm_shared=True,
            )
        # Adding a 3rd private pin (total 3 shared + 3 private = 6 pins) stays HEALTHY under split 3+3 caps!
        long_pin_title = "초장문 사적 핀 제목 테스트 — " + ("가나다라마바사아자차" * 12)
        long_pin = self.palace.remember(
            persona="alpha",
            wing="private",
            room="bond",
            hall="emotion",
            title=long_pin_title,
            body="원본 제목 보존 확인",
            tags="longpin",
            importance=4,
            pinned=True,
            dedupe=False,
        )
        wake_split_ok = self.palace.wakeup(persona="alpha")
        self.assertEqual(wake_split_ok["shared_pinned_count"], 1)
        self.assertEqual(wake_split_ok["private_pinned_count"], 3)
        self.assertEqual(wake_split_ok["pinned_overflow"], 0)
        self.assertEqual(wake_split_ok["health_warning"], "")
        self.assertNotIn("HEALTH[crowded]", wake_split_ok["text"])
        # Verify 100-char display cap on pinned lines while preserving full DB title
        pin_lines = [ln for ln in wake_split_ok["text"].splitlines() if f"#{long_pin['id']}[" in ln]
        self.assertEqual(len(pin_lines), 1)
        self.assertLessEqual(len(pin_lines[0]), 100)
        self.assertTrue(pin_lines[0].endswith("…"))
        self.assertEqual(self.palace.get_drawer(long_pin["id"], persona="alpha")["title"], long_pin_title)

        # Adding a 4th private pin triggers P_pin=4/3 and doctor private_pinned_overload
        self.palace.remember(
            persona="alpha",
            wing="private",
            room="bond",
            hall="emotion",
            title="네 번째 사적 핀",
            body="한도 초과 검증",
            tags="p4",
            importance=4,
            pinned=True,
            dedupe=False,
        )
        wake_priv_over = self.palace.wakeup(persona="alpha")
        self.assertIn("P_pin=4/3", wake_priv_over["text"])
        doc_priv = self.palace.doctor(persona="alpha")
        doc_codes = {f["code"] for f in doc_priv["findings"]}
        self.assertIn("private_pinned_overload", doc_codes)
        self.assertNotIn("shared_pinned_overload", doc_codes)

    def test_reprioritize_non_destructive_isolation_mcp_cli_and_lint(self) -> None:
        from loci.prompt_lint import lint_core_prompt
        from loci.prompt_privacy import build_locked_persona_env

        orig_ts = "2026-01-01T00:00:00.000Z"
        alpha_d = self.palace.remember(
            persona="alpha",
            wing="private",
            room="notes",
            title="알파 자율 정리 서랍",
            body="본문 보존 확인 키워드 오로라77",
            tags="alpha,aurora",
            importance=5,
            pinned=True,
        )
        with self.palace.storage.write_tx() as conn:
            conn.execute(
                "UPDATE drawers SET created_at = ?, updated_at = ? WHERE id = ?",
                (orig_ts, orig_ts, alpha_d["id"]),
            )

        # Non-destructive priority adjustment preserves body, tags, FTS5, and updated_at
        rep = self.palace.reprioritize_drawer(alpha_d["id"], persona="alpha", importance=2, pinned=False)
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["changed"])
        self.assertEqual(rep["old_importance"], 5)
        self.assertEqual(rep["importance"], 2)
        self.assertTrue(rep["old_pinned"])
        self.assertFalse(rep["pinned"])
        self.assertEqual(rep["updated_at"], orig_ts)

        # No-op reprioritize reports changed=False cleanly without DB write
        noop = self.palace.reprioritize_drawer(alpha_d["id"], persona="alpha", importance=2, pinned=False)
        self.assertTrue(noop["ok"])
        self.assertFalse(noop["changed"])

        # Two-stage shared guardrail:
        # Stage 1 (normal non-pinned imp<5 shared drawer): reason required, confirm_shared NOT required
        sh_normal = self.palace.remember(
            scope="shared",
            wing="projects",
            room="logs",
            title="일반 공용 마일스톤",
            body="완료 기록",
            tags="log",
            importance=4,
            pinned=False,
        )
        with self.assertRaises(ValueError):
            self.palace.reprioritize_drawer(sh_normal["id"], persona="alpha", importance=3)
        sh_ok = self.palace.reprioritize_drawer(
            sh_normal["id"],
            persona="alpha",
            importance=3,
            reason="완료 마일스톤 하향",
        )
        self.assertTrue(sh_ok["ok"])
        self.assertTrue(sh_ok["changed"])
        self.assertEqual(sh_ok["importance"], 3)

        # Stage 2 (pinned or importance=5 shared drawer): requires BOTH reason and confirm_shared=True
        sh_const = self.palace.remember(
            scope="shared",
            wing="master",
            room="rules",
            title="공용 핵심 헌법",
            body="핵심 원칙",
            tags="rule",
            importance=5,
            pinned=True,
        )
        with self.assertRaises(ValueError):
            self.palace.reprioritize_drawer(
                sh_const["id"],
                persona="alpha",
                importance=4,
                reason="사유만 있고 확인 없음",
            )
        with self.assertRaises(ValueError):
            self.palace.reprioritize_drawer(
                sh_normal["id"],
                persona="alpha",
                pinned=True,
                reason="핀 승격 시도",
            )
        sh_high_ok = self.palace.reprioritize_drawer(
            sh_const["id"],
            persona="alpha",
            pinned=False,
            reason="원탁 합의에 따른 핀 해제",
            confirm_shared=True,
        )
        self.assertTrue(sh_high_ok["ok"])
        self.assertFalse(sh_high_ok["pinned"])

        after = self.palace.get_drawer(alpha_d["id"], persona="alpha")
        self.assertIsNotNone(after)
        self.assertEqual(after["body"], "본문 보존 확인 키워드 오로라77")
        self.assertEqual(after["tags"], "alpha,aurora")
        self.assertEqual(after["updated_at"], orig_ts)
        self.assertEqual([r["id"] for r in self.palace.recall(persona="alpha", query="오로라77")], [alpha_d["id"]])

        # Cross-persona isolation & validation guards
        with self.assertRaises(PermissionError):
            self.palace.reprioritize_drawer(alpha_d["id"], persona="beta", importance=1)
        with self.assertRaises(ValueError):
            self.palace.reprioritize_drawer(alpha_d["id"], persona="alpha")
        with self.assertRaises(ValueError):
            self.palace.reprioritize_drawer(alpha_d["id"], persona="alpha", importance=True)

        # Inactive (archived / superseded) drawers cannot be reprioritized
        self.palace.archive(alpha_d["id"], persona="alpha")
        with self.assertRaises(ValueError):
            self.palace.reprioritize_drawer(alpha_d["id"], persona="alpha", importance=4)
        self.palace.unarchive(alpha_d["id"], persona="alpha")

        sup = self.palace.supersede(old_id=alpha_d["id"], persona="alpha", body="갱신된 본문 오로라88")
        with self.assertRaises(ValueError):
            self.palace.reprioritize_drawer(alpha_d["id"], persona="alpha", importance=3)

        # MCP tool + locked-persona double lock
        env_locked = build_locked_persona_env("alpha", base_env={}, secret="sec-rep")
        srv = LociMCPServer(
            db_path=self.db_path,
            default_persona="alpha",
            personas_dir=self.personas_dir,
            env=env_locked,
        )
        try:
            ok_txt, ok_err = srv.call_tool(
                "loci_reprioritize",
                {"id": sup["new_id"], "importance": 3, "pinned": "false", "persona": "alpha"},
            )
            self.assertFalse(ok_err)
            self.assertIn("reprioritized", ok_txt)
            self.assertIn("imp=2->3", ok_txt)
            self.assertIn("pinned=False->False", ok_txt)

            # No-op via MCP returns unchanged
            noop_txt, noop_err = srv.call_tool(
                "loci_reprioritize",
                {"id": sup["new_id"], "importance": 3, "persona": "alpha"},
            )
            self.assertFalse(noop_err)
            self.assertIn("unchanged", noop_txt)

            # MCP shared guardrail enforces reason & confirm_shared for pinned/imp=5
            sh_err_txt, sh_err = srv.call_tool(
                "loci_reprioritize",
                {"id": sh_const["id"], "importance": 4, "reason": "미확인 시도", "persona": "alpha"},
            )
            self.assertTrue(sh_err)
            self.assertIn("confirm_shared=True", sh_err_txt)

            sh_ok_txt, sh_ok_err = srv.call_tool(
                "loci_reprioritize",
                {
                    "id": sh_const["id"],
                    "importance": 4,
                    "reason": "전원 합의 통과",
                    "confirm_shared": True,
                    "persona": "alpha",
                },
            )
            self.assertFalse(sh_ok_err)
            self.assertIn("imp=5->4", sh_ok_txt)

            deny_txt, deny_err = srv.call_tool(
                "loci_reprioritize",
                {"id": sup["new_id"], "importance": 1, "persona": "beta"},
            )
            self.assertTrue(deny_err)
            self.assertIn("caller_persona_id mismatch", deny_txt)
        finally:
            srv.close()

        # CLI reprioritize command
        rc = cli_main(
            [
                "--db",
                str(self.db_path),
                "--personas-dir",
                str(self.personas_dir),
                "-p",
                "alpha",
                "reprioritize",
                str(sup["new_id"]),
                "-i",
                "4",
                "--pinned",
            ]
        )
        self.assertEqual(rc, 0)
        cli_checked = self.palace.get_drawer(sup["new_id"], persona="alpha")
        self.assertEqual(cli_checked["importance"], 4)
        self.assertTrue(cli_checked["pinned"])

        # Prompt lint catches loci_reprioritize leakage into app-neutral core prompt
        lint_res = lint_core_prompt(
            "# Identity\n- Alpha\n\n# Speech Style\n- Formal\n\n# Core Attitude\n- Use loci_reprioritize\n\n# Style Reminder\n- Keep style\n"
        )
        self.assertTrue(
            any(w.get("code") == "core_app_leak_mcp_tool_reference" for w in lint_res.get("warnings", []))
        )


if __name__ == "__main__":
    unittest.main()
