"""Phase B zero-schema cognitive ranking, decay protection, Korean recall@5 baseline, and Hub console tests."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.cli import main as cli_main
from adapters.mcp_server import LociMCPServer
from loci import (
    LocalHubConfigStore,
    MemoryPalace,
    NullStageHostProvider,
    PersonaMoodStore,
    PersonaStore,
    compute_drawer_vitality,
    evaluate_decay_protection,
)
from sidecars.loci_stage.hub_router import HubRouter
from sidecars.loci_stage.server import SidecarState, create_server


def _seed_personas(personas_dir: Path) -> None:
    store = PersonaStore(personas_dir)
    store.ensure_initialized()
    store.set_default_persona("alpha")
    store.save_persona(persona_id="alpha", display_name="알파", aliases=["알파"], prompt="# Role: Alpha")
    store.save_persona(persona_id="beta", display_name="베타", aliases=["베타"], prompt="# Role: Beta")


class TestPhaseBCognitionAndHubConsole(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "palace.db"
        self.personas_dir = self.root / "personas"
        _seed_personas(self.personas_dir)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_decay_protection_10000_days_invariant_and_read_only_preview(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.set_identity("알파 영구 L0 정체성", scope="persona:alpha")
            d_pin = palace.remember(
                scope="shared",
                wing="master",
                room="rules",
                title="영구 고정 알레르기 지침",
                body="드물게 불려도 절대 잊어서는 안 되는 고정 기억",
                tags="allergy,pinned",
                importance=3,
                pinned=True,
            )
            d_bond = palace.remember(
                persona="alpha",
                wing="private",
                room="bond",
                title="알파와의 첫 서약",
                body="1만 일이 지나도 식지 않아야 하는 사적 관계 기억",
                tags="bond",
                importance=2,
                pinned=False,
            )
            d_prof = palace.remember(
                persona="alpha",
                wing="private",
                room="profile",
                title="알파 외형 명세",
                body="사적 프로필 기억",
                tags="profile",
                importance=2,
                pinned=False,
            )
            d_normal = palace.remember(
                scope="shared",
                wing="projects",
                room="scratch",
                title="임시 디버깅 메모",
                body="오래되고 조회가 없는 일반 서랍",
                tags="temp,debug",
                importance=2,
                pinned=False,
            )

            # Inject deterministic clock 10,000 days in the future
            future_now = datetime.now(timezone.utc) + timedelta(days=10000)

            for protected_id, expected_reason in (
                (d_pin["id"], "pinned"),
                (d_bond["id"], "private_bond"),
                (d_prof["id"], "private_profile"),
            ):
                row = palace.get_drawer(protected_id, persona="alpha")
                assert row is not None
                is_prot, reason = evaluate_decay_protection(row)
                self.assertTrue(is_prot)
                self.assertEqual(reason, expected_reason)
                vit = compute_drawer_vitality(row, now=future_now)
                self.assertEqual(vit["vitality"], 1.0)
                self.assertTrue(vit["protected"])

            before_statuses = palace.storage.conn.execute(
                "SELECT id, status FROM drawers ORDER BY id ASC"
            ).fetchall()

            preview = palace.preview_decay(
                persona="alpha",
                stale_days=90,
                max_vitality=0.35,
                max_importance=3,
                now=future_now,
            )
            self.assertTrue(preview["read_only_preview"])
            self.assertTrue(preview["l0_identities_protected"])
            self.assertEqual(preview["protected_count"], 3)
            cand_ids = [c["id"] for c in preview["candidates"]]
            self.assertEqual(cand_ids, [d_normal["id"]])
            self.assertNotIn(d_pin["id"], cand_ids)
            self.assertNotIn(d_bond["id"], cand_ids)
            self.assertNotIn(d_prof["id"], cand_ids)

            # Confirm preview_decay never mutates any drawer row
            after_statuses = palace.storage.conn.execute(
                "SELECT id, status FROM drawers ORDER BY id ASC"
            ).fetchall()
            self.assertEqual(
                [(int(r["id"]), r["status"]) for r in before_statuses],
                [(int(r["id"]), r["status"]) for r in after_statuses],
            )

    def test_access_frequency_slows_decay_and_explain_preserves_mcp_contract(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            d_cold = palace.remember(
                scope="shared",
                wing="coding",
                room="notes",
                title="캐시 전략 메모 A",
                body="로컬 캐시 정책 분석 문서 Alpha",
                tags="cache",
                importance=3,
            )
            d_hot = palace.remember(
                scope="shared",
                wing="coding",
                room="notes",
                title="캐시 전략 메모 B",
                body="로컬 캐시 정책 분석 문서 Beta",
                tags="cache",
                importance=3,
            )
            # Align timestamps to the exact same past timestamp and boost hot access_count
            past_iso = "2026-01-01T00:00:00.000Z"
            with palace.storage.write_tx() as conn:
                conn.execute(
                    "UPDATE drawers SET created_at = ?, updated_at = ?, last_accessed_at = ?, access_count = 0 WHERE id = ?",
                    (past_iso, past_iso, past_iso, d_cold["id"]),
                )
                conn.execute(
                    "UPDATE drawers SET created_at = ?, updated_at = ?, last_accessed_at = ?, access_count = 25 WHERE id = ?",
                    (past_iso, past_iso, past_iso, d_hot["id"]),
                )

            check_now = datetime(2026, 4, 1, tzinfo=timezone.utc)
            explained = palace.recall(
                persona="alpha",
                query="캐시 전략",
                limit=5,
                explain=True,
                now=check_now,
            )
            self.assertEqual(len(explained), 2)
            # Frequently accessed drawer must outrank identical-age zero-hit drawer
            self.assertEqual(explained[0]["id"], d_hot["id"])
            ex_hot = explained[0]["explain"]
            ex_cold = explained[1]["explain"]
            self.assertGreater(ex_hot["half_life_days"], ex_cold["half_life_days"])
            self.assertGreater(ex_hot["vitality"], ex_cold["vitality"])
            self.assertIn(ex_hot["match_source"], ("fts5_and", "fts5_or", "like_meta", "body_scan"))
            self.assertTrue(ex_hot["matched_tokens"])
            self.assertFalse(ex_hot["superseded"])

            # Default explain=False must NOT attach explain dict
            plain = palace.recall(persona="alpha", query="캐시 전략", limit=5)
            self.assertNotIn("explain", plain[0])

        # Verify MCP recall/wakeup stay low-token without explain leakage
        srv = LociMCPServer(db_path=self.db_path, default_persona="alpha", personas_dir=self.personas_dir)
        try:
            wake_txt, wake_err = srv.call_tool("loci_wakeup", {"max_chars": 1400})
            self.assertFalse(wake_err)
            self.assertLessEqual(len(wake_txt), 1400)
            rec_txt, rec_err = srv.call_tool("loci_recall", {"query": "캐시 전략"})
            self.assertFalse(rec_err)
            self.assertNotIn("half_life_days", rec_txt)
            self.assertNotIn("vitality_bonus", rec_txt)
        finally:
            srv.close()

    def test_korean_mixed_english_recall_at_5_baseline_benchmark(self) -> None:
        corpus = [
            ("SQLite WAL 동시성 직렬화", "BEGIN IMMEDIATE와 busy_timeout 지수 백오프로 락 경합을 방어함", "sqlite,wal,lock,락"),
            ("FTS5 contentless 무결성 검증", "drawers_fts_docsize 교차 검사와 integrity-check로 역색인 누락 탐지", "fts5,trigram,integrity"),
            ("듄 임페리움 후반 역전 전략", "사막 심부 향신료 확보 후 최종 라운드 교전 역전 기록", "듄,dune,보드게임"),
            ("Live2D Cubism 5 오프라인 스테이지", "WebGL2 2.5D 스프링 퍼펫과 실시간 감정 포즈 연동", "live2d,puppet,webgl,퍼펫"),
            ("PocketRisu PNA CORS 프리플라이트", "Chromium Private Network Access 헤더와 127.0.0.1 루프백 검증", "risuai,pna,cors,hub"),
            ("OOC 격리함 멱등 동기화 원장", "sync_ledger lineage_hash로 리롤·스와이프 중복 오염 차단", "ooc,quarantine,sync_ledger,격리"),
            ("외부 의존성 0 순수 Python 헌법", "표준 라이브러리 sqlite3 zlib tkinter만으로 코어 런타임 유지", "zero-dependency,python,stdlib"),
            ("Persona Council 4인 병렬 원탁", "페르소나별 정밀 모델과 사고 수준 매핑 및 의장 합의 엔진", "council,원탁,티타임"),
            ("Windows 15분 agy 콘솔 깜빡임 차단", "AGY_CLI_DISABLE_AUTO_UPDATE 환경변수 주입으로 업데이터 팝업 봉쇄", "agy,windows,flicker"),
            ("청크 백업 및 WAL 복원 리허설", "sqlite3 Connection backup API와 잔여 wal shm 정리 후 SHA-256 검증", "backup,restore,sha256,백업"),
        ]
        queries = [
            ("SQLite WAL", 0),
            ("FTS5 무결성", 1),
            ("듄", 2),
            ("Live2D 퍼펫", 3),
            ("PNA CORS", 4),
            ("OOC 격리", 5),
            ("zero-dependency", 6),
            ("원탁", 7),
            ("깜빡임", 8),
            ("SHA-256 백업", 9),
        ]

        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            ids = []
            for idx, (title, body, tags) in enumerate(corpus):
                res = palace.remember(
                    scope="shared",
                    wing="benchmark",
                    room=f"r{idx}",
                    title=title,
                    body=body,
                    tags=tags,
                    importance=3,
                )
                ids.append(res["id"])

            hits_at_5 = 0
            for q_text, target_idx in queries:
                found = palace.recall(persona="alpha", query=q_text, limit=5)
                found_ids = [r["id"] for r in found]
                if ids[target_idx] in found_ids:
                    hits_at_5 += 1

            recall_at_5 = hits_at_5 / len(queries)
            self.assertGreaterEqual(
                recall_at_5,
                0.9,
                f"Korean/mixed-English FTS5 baseline recall@5 dropped below 0.90: {recall_at_5:.2f}",
            )

    def test_drawer_update_archive_unarchive_and_scope_isolation(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            alpha_d = palace.remember(
                persona="alpha",
                wing="private",
                room="notes",
                title="알파 수정 대상",
                body="구키워드AAA 원본 본문",
                tags="orig",
                importance=3,
            )
            # Beta must NEVER edit or archive Alpha's private drawer
            with self.assertRaises(PermissionError):
                palace.update_drawer(alpha_d["id"], persona="beta", title="변조")
            self.assertFalse(palace.archive(alpha_d["id"], persona="beta")["ok"])

            # Alpha updates body -> old token disappears from FTS, new token appears
            upd = palace.update_drawer(
                alpha_d["id"],
                persona="alpha",
                title="알파 수정 완료",
                body="신키워드BBB 갱신 본문",
                tags="edited,bbb",
                importance=4,
                pinned=True,
            )
            self.assertTrue(upd["ok"])
            self.assertEqual(palace.recall(persona="alpha", query="구키워드AAA"), [])
            self.assertEqual(len(palace.recall(persona="alpha", query="신키워드BBB")), 1)

            # Archive then unarchive restores search visibility
            arch = palace.archive(alpha_d["id"], persona="alpha", hard_delete=False)
            self.assertTrue(arch["ok"])
            self.assertEqual(palace.recall(persona="alpha", query="신키워드BBB"), [])

            unarch = palace.unarchive(alpha_d["id"], persona="alpha")
            self.assertTrue(unarch["ok"])
            self.assertEqual(len(palace.recall(persona="alpha", query="신키워드BBB")), 1)

    def test_no_user_memory_browsing_console_exposed(self) -> None:
        """Verifies user-facing persona memory browsing/editing console routes do NOT exist."""
        auth = LocalHubConfigStore(self.root / "local_hub.json")
        token = auth.get_token()
        moods = PersonaMoodStore(self.root / "persona_mood.json", personas_dir=self.personas_dir)
        router = HubRouter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            mood_store=moods,
            auth_store=auth,
        )
        ok_hdrs = {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {token}"}

        for forbidden_get in (
            "/api/v1/palace/drawers",
            "/api/v1/palace/drawer",
            "/api/v1/palace/decay-preview",
        ):
            st, _, _ = router.handle_get(forbidden_get, {"persona": "alpha"}, ok_hdrs)
            self.assertEqual(st, 404, f"{forbidden_get} must not be exposed")

        for forbidden_post in (
            "/api/v1/palace/drawer/update",
            "/api/v1/palace/drawer/archive",
        ):
            st, _, _ = router.handle_post(forbidden_post, {"id": 1}, ok_hdrs)
            self.assertEqual(st, 404, f"{forbidden_post} must not be exposed")

        # Verify static /hub/console page and /api/memory/* routes are absent on both local and remote servers
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.root / "addons",
            auth_token="",
            host_provider=NullStageHostProvider(),
        )
        local_srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="sidecar")
        remote_srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="remote")
        t_local = threading.Thread(target=local_srv.serve_forever, daemon=True)
        t_remote = threading.Thread(target=remote_srv.serve_forever, daemon=True)
        t_local.start()
        t_remote.start()
        try:
            lport = local_srv.server_address[1]
            rport = remote_srv.server_address[1]
            remote_cfg = state.remote_store.configure(enabled=True)
            remote_tok = str(remote_cfg.get("token") or "")
            self.assertTrue(remote_tok)
            for req in (
                urllib.request.Request(f"http://127.0.0.1:{lport}/hub/console"),
                urllib.request.Request(f"http://127.0.0.1:{lport}/api/memory/drawers"),
                urllib.request.Request(
                    f"http://127.0.0.1:{rport}/hub/console",
                    headers={"Authorization": f"Bearer {remote_tok}"},
                ),
            ):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                code = ctx.exception.code
                ctx.exception.close()
                self.assertEqual(code, 404, f"{req.full_url} must return 404")
        finally:
            local_srv.shutdown()
            local_srv.server_close()
            remote_srv.shutdown()
            remote_srv.server_close()

    def test_cli_recall_explain_and_decay_preview_smoke(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.remember(
                scope="shared",
                wing="cli",
                room="test",
                title="CLI 설명 테스트",
                body="설명 출력 검증 본문",
                tags="cli",
            )
        rc1 = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "-p", "alpha",
                "recall", "설명 테스트", "--explain",
            ]
        )
        self.assertEqual(rc1, 0)
        rc2 = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "-p", "alpha",
                "decay-preview",
            ]
        )
        self.assertEqual(rc2, 0)


if __name__ == "__main__":
    unittest.main()
