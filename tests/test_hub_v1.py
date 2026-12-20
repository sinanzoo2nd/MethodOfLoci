"""Phase 2 Local HTTP Hub v1, Security Guard, Sync Ledger, and OOC Quarantine Tests."""

from __future__ import annotations

import http.client
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import (
    LocalHubConfigStore,
    MemoryPalace,
    NullStageHostProvider,
    PersonaStore,
    RemoteGatewayStore,
    SyncLedgerService,
    compute_raw_hash,
    extract_ooc_segments,
)
from sidecars.loci_stage.hub_router import HubRouter
from sidecars.loci_stage.server import LocalHubServerManager, SidecarState, create_server


def _http_call(
    port: int,
    method: str,
    path: str,
    *,
    body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, str], Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        req_headers = dict(headers or {})
        raw_body: Optional[bytes] = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        # Override Host explicitly when caller passes a custom Host header
        skip_host = any(k.lower() == "host" for k in req_headers)
        conn.putrequest(method, path, skip_host=skip_host)
        for hk, hv in req_headers.items():
            conn.putheader(hk, hv)
        if raw_body is not None:
            conn.putheader("Content-Length", str(len(raw_body)))
        conn.endheaders(raw_body)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        try:
            parsed = json.loads(raw) if raw.strip() else None
        except Exception:
            parsed = raw
        return resp.status, hdrs, parsed
    finally:
        conn.close()


class TestLocalHubAndSyncLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        self.empty_addons_dir = self.root / "empty_addons"
        self.empty_addons_dir.mkdir(parents=True, exist_ok=True)

        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        self.store.save_persona(
            persona_id="angela",
            display_name="안젤라",
            aliases=["안젤라", "메이드"],
            prompt="# Role: Angela",
        )
        self.store.save_persona(
            persona_id="helena",
            display_name="헬레나",
            aliases=["헬레나"],
            prompt="# Role: Helena",
        )
        self.store.set_default_persona("angela")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_ooc_segment_extractor_quarantines_all_unsafe_patterns(self) -> None:
        # 1. Valid single & multi segments (supports both loci_ooc and loci-ooc)
        ok_single = extract_ooc_segments(
            '기사는 검을 들었다.\n<loci_ooc companion="angela">주인님, 저 기사 꽤 허술하군요.</loci_ooc>',
            expected_companion_id="angela",
        )
        self.assertEqual(ok_single["status"], "ok")
        self.assertEqual(ok_single["segments"], ["주인님, 저 기사 꽤 허술하군요."])

        ok_multi = extract_ooc_segments(
            '<loci-ooc persona="angela">첫 코멘트</loci-ooc>\n중간 RP 문장\n<loci_ooc companion="angela">둘째 코멘트</loci_ooc>',
            expected_companion_id="angela",
        )
        self.assertEqual(ok_multi["status"], "ok")
        self.assertEqual(ok_multi["segments"], ["첫 코멘트", "둘째 코멘트"])

        # 2. Missing open tag
        miss = extract_ooc_segments("그냥 평범한 RP 대사입니다.", expected_companion_id="angela")
        self.assertEqual(miss["status"], "missing")
        self.assertEqual(miss["reason"], "missing_open_tag")

        # 3. Inside code fence only
        fenced = extract_ooc_segments(
            '```xml\n<loci_ooc companion="angela">예시 코드</loci_ooc>\n```',
            expected_companion_id="angela",
        )
        self.assertEqual(fenced["status"], "quarantine")
        self.assertEqual(fenced["reason"], "inside_code_fence")

        # 4. Nested tag
        nested = extract_ooc_segments(
            '<loci_ooc companion="angela">밖 <loci_ooc companion="angela">안</loci_ooc></loci_ooc>',
            expected_companion_id="angela",
        )
        self.assertEqual(nested["status"], "quarantine")
        self.assertEqual(nested["reason"], "nested_tag")

        # 5. Unclosed tag
        unclosed = extract_ooc_segments(
            'RP 대사 <loci_ooc companion="angela">닫히지 않은 OOC',
            expected_companion_id="angela",
        )
        self.assertEqual(unclosed["status"], "quarantine")
        self.assertEqual(unclosed["reason"], "unclosed_tag")

        # 6. Companion spoofing or missing companion attribute
        spoof = extract_ooc_segments(
            '<loci_ooc companion="helena">내가 안젤라 행세</loci_ooc>',
            expected_companion_id="angela",
        )
        self.assertEqual(spoof["status"], "quarantine")
        self.assertEqual(spoof["reason"], "companion_mismatch")

        no_attr = extract_ooc_segments(
            "<loci_ooc>속성 없는 태그</loci_ooc>",
            expected_companion_id="angela",
        )
        self.assertEqual(no_attr["status"], "quarantine")
        self.assertEqual(no_attr["reason"], "companion_mismatch")

        # 7. Inline backtick mention (`<loci_ooc>`) alongside real tag must NOT trigger false nested_tag
        inline_plus_real = extract_ooc_segments(
            '본문에서 `<loci_ooc>` 태그를 언급했더라도.\n'
            '<loci_ooc companion="angela"><loci_mood>blush_shy</loci_mood>진짜 소감만 깔끔히 추출됩니다.</loci_ooc>',
            expected_companion_id="angela",
        )
        self.assertEqual(inline_plus_real["status"], "ok")
        self.assertEqual(
            inline_plus_real["segments"],
            ["<loci_mood>blush_shy</loci_mood>진짜 소감만 깔끔히 추출됩니다."],
        )

        # 8. Inline backtick tag ONLY (no live tag) still quarantines cleanly
        inline_only = extract_ooc_segments(
            '예시 문법은 `<loci_ooc companion="angela">가짜</loci_ooc>` 입니다.',
            expected_companion_id="angela",
        )
        self.assertEqual(inline_only["status"], "quarantine")
        self.assertEqual(inline_only["reason"], "inside_inline_code")

        # 9. Title helper strips raw <loci_mood> prefix from saved drawer titles
        from loci.sync_ledger import _make_memory_title

        clean_title = _make_memory_title("RP 체험", "<loci_mood>blush_shy</loci_mood>칵테일 향을 핑계로 입을 맞추다니!")
        self.assertEqual(clean_title, "RP 체험: 칵테일 향을 핑계로 입을 맞추다니!")

    def test_make_memory_title_sanitization_pipeline_edge_cases(self) -> None:
        from loci.sync_ledger import _make_memory_title

        # Plain text byte-for-byte preservation & topical/short meaningful preservation
        self.assertEqual(_make_memory_title("OOC", "평범한 본문 그대로입니다."), "OOC: 평범한 본문 그대로입니다.")
        self.assertEqual(_make_memory_title("OOC", "# 응답 속도 개선\n세부 내용"), "OOC: # 응답 속도 개선")
        self.assertEqual(_make_memory_title("OOC", "결론\n상세 설명"), "OOC: 결론")
        self.assertEqual(_make_memory_title("OOC", "원인\n분석"), "OOC: 원인")
        self.assertEqual(_make_memory_title("OOC", "결과: 성능 30% 향상"), "OOC: 결과: 성능 30% 향상")
        self.assertEqual(_make_memory_title("OOC", "본문: 핵심 요약 문장"), "OOC: 본문: 핵심 요약 문장")

        # Real-world OOC '# 응답' regression + multilingual standalone boilerplate skipping
        self.assertEqual(
            _make_memory_title("OOC", "# 응답\n\n## 볼륨 10: 새 에피소드"),
            "OOC: ## 볼륨 10: 새 에피소드",
        )
        self.assertEqual(
            _make_memory_title(
                "OOC",
                "### Response\n## 답변\n## 回答\n応答\nReply -\nOOC:\n출력\n---\n***\n| --- | --- |\n#\n실제 내용",
            ),
            "OOC: 실제 내용",
        )

        # Colon-prefixed response labels stripped while preserving body
        self.assertEqual(_make_memory_title("OOC", "# 응답: 핵심 내용"), "OOC: 핵심 내용")
        self.assertEqual(_make_memory_title("OOC", "## 답변：수정 완료"), "OOC: 수정 완료")
        self.assertEqual(_make_memory_title("OOC", "Response: Fixed the race"), "OOC: Fixed the race")
        self.assertEqual(_make_memory_title("OOC", "OOC: 중복 접두 방지"), "OOC: 중복 접두 방지")

        # Reasoning blocks, XML wrappers, and code-fence delimiter lines
        self.assertEqual(
            _make_memory_title("OOC", "<think>\n긴 추론\n여러 줄\n</think>\n실제 답변"),
            "OOC: 실제 답변",
        )
        self.assertEqual(
            _make_memory_title("OOC", "<thought>생각 중</thought>\n본문 시작"),
            "OOC: 본문 시작",
        )
        self.assertEqual(
            _make_memory_title("OOC", "<ooc># 응답</ooc>\n<ooc>진짜 문장</ooc>"),
            "OOC: 진짜 문장",
        )
        self.assertEqual(
            _make_memory_title("OOC", "<ooc><response>중첩 문장</response></ooc>"),
            "OOC: 중첩 문장",
        )
        self.assertEqual(
            _make_memory_title("OOC", "```python\nprint('hi')\n```"),
            "OOC: print('hi')",
        )
        self.assertEqual(
            _make_memory_title("OOC", "```markdown\n# 응답\n코드 펜스 내부 본문\n```"),
            "OOC: 코드 펜스 내부 본문",
        )

        # Empty & boilerplate-only deterministic fallbacks + skip line cap (12 lines)
        self.assertEqual(_make_memory_title("OOC", ""), "OOC: 대화 기록")
        self.assertEqual(_make_memory_title("OOC", "   \n\t  "), "OOC: 대화 기록")
        fb_a1 = _make_memory_title("OOC", "# 응답\n---")
        fb_a2 = _make_memory_title("OOC", "# 응답\n---")
        fb_b = _make_memory_title("OOC", "### Response\n***")
        self.assertEqual(fb_a1, fb_a2)
        self.assertNotEqual(fb_a1, fb_b)
        self.assertRegex(fb_a1, r"^OOC: 기록 [0-9a-f]{6}$")
        capped = _make_memory_title("OOC", "\n".join(["# 응답"] * 15))
        self.assertRegex(capped, r"^OOC: 기록 [0-9a-f]{6}$")
        self.assertNotIn("# 응답", capped)

        # Excessively long prefix capping preserves distinct body budget inside max_len=72
        long_prefix = "아주긴접두사" * 20
        t1 = _make_memory_title(long_prefix, "첫번째고유본문ABC", max_len=72)
        t2 = _make_memory_title(long_prefix, "두번째고유본문XYZ", max_len=72)
        self.assertLessEqual(len(t1), 72)
        self.assertLessEqual(len(t2), 72)
        self.assertNotEqual(t1, t2)
        self.assertLessEqual(len(_make_memory_title("OOC", "매우긴본문" * 10, max_len=10)), 10)

    def test_sync_ledger_idempotency_supersede_fork_dedupe_groupchat_and_delete(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            svc = SyncLedgerService(palace)
            parent_h = compute_raw_hash("이전 턴 원문")

            # 1. First commit
            r1 = svc.commit_turn(
                source_app="risuai",
                chat_id="chat-main-1",
                turn_index=1,
                msg_uid="m-101",
                speaker_char_id="angela",
                origin_mode="companion_card",
                card_companion_id="angela",
                parent_raw_hash=parent_h,
                raw_text="주인님, 포켓리스에서도 기억이 이어집니다.",
            )
            self.assertEqual(r1["action"], "committed")
            d1_id = r1["items"][0]["drawer_id"]

            # 2. Exact duplicate retry -> noop
            r1_dup = svc.commit_turn(
                source_app="risuai",
                chat_id="chat-main-1",
                turn_index=1,
                msg_uid="m-101",
                speaker_char_id="angela",
                origin_mode="companion_card",
                card_companion_id="angela",
                parent_raw_hash=parent_h,
                raw_text="주인님, 포켓리스에서도 기억이 이어집니다.",
            )
            self.assertEqual(r1_dup["action"], "noop")
            self.assertEqual(r1_dup["items"][0]["drawer_id"], d1_id)

            # 3. Same turn edited (different pre_display_raw_hash) -> supersede in place (no duplicate active drawer)
            r1_edit = svc.commit_turn(
                source_app="risuai",
                chat_id="chat-main-1",
                turn_index=1,
                msg_uid="m-101",
                speaker_char_id="angela",
                origin_mode="companion_card",
                card_companion_id="angela",
                parent_raw_hash=parent_h,
                raw_text="주인님, 수정된 포켓리스 기억입니다.",
            )
            self.assertEqual(r1_edit["action"], "superseded")
            d2_id = r1_edit["items"][0]["drawer_id"]
            self.assertNotEqual(d2_id, d1_id)
            old_row = palace.storage.conn.execute("SELECT status FROM drawers WHERE id = ?", (d1_id,)).fetchone()
            self.assertEqual(old_row["status"], "superseded")

            # 4. Cloned/forked chat (new chat_id, same parent_raw_hash + content) -> deduped_lineage
            r_fork = svc.commit_turn(
                source_app="risuai",
                chat_id="chat-fork-999",
                turn_index=1,
                msg_uid="m-fork-101",
                speaker_char_id="angela",
                origin_mode="companion_card",
                card_companion_id="angela",
                parent_raw_hash=parent_h,
                raw_text="주인님, 수정된 포켓리스 기억입니다.",
            )
            self.assertEqual(r_fork["action"], "deduped_lineage")
            self.assertEqual(r_fork["items"][0]["drawer_id"], d2_id)

            # 5. Group chat: same turn_index, two different speakers -> two separate identities
            g1 = svc.commit_turn(
                source_app="risuai",
                chat_id="group-1",
                turn_index=3,
                speaker_char_id="angela",
                origin_mode="companion_card",
                card_companion_id="angela",
                raw_text="안젤라의 그룹챗 발언",
            )
            g2 = svc.commit_turn(
                source_app="risuai",
                chat_id="group-1",
                turn_index=3,
                speaker_char_id="helena",
                origin_mode="companion_card",
                card_companion_id="helena",
                raw_text="헬레나의 그룹챗 발언",
            )
            self.assertEqual(g1["action"], "committed")
            self.assertEqual(g2["action"], "committed")
            self.assertNotEqual(g1["items"][0]["drawer_id"], g2["items"][0]["drawer_id"])

            # 6. Delete turn -> archives drawer & marks ledger row deleted
            del_res = svc.delete_turn(source_app="risuai", chat_id="chat-main-1", msg_uid="m-101")
            self.assertEqual(del_res["deleted_ledger_rows"], 1)
            self.assertIn(d2_id, del_res["archived_drawer_ids"])
            arch_row = palace.storage.conn.execute("SELECT status FROM drawers WHERE id = ?", (d2_id,)).fetchone()
            self.assertEqual(arch_row["status"], "archived")

    def test_module_ooc_zero_loss_zero_rp_contamination_and_toggle_stamp(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            svc = SyncLedgerService(palace)

            # 1. RP turn staged as rp_only -> even if user flips OOC toggle ON before commit, stamp wins!
            svc.stage_turn(
                source_app="risuai",
                chat_id="rp-fantasy-1",
                turn_index=1,
                origin_mode="rp_only",
                speaker_char_id="elf_knight",
            )
            rp_flip = svc.commit_turn(
                source_app="risuai",
                chat_id="rp-fantasy-1",
                turn_index=1,
                origin_mode="hybrid_ooc",  # User flipped toggle ON after turn was generated
                ooc_companion_id="angela",
                speaker_char_id="elf_knight",
                raw_text="나는 검을 잃은 엘프 기사다. 마왕성을 토벌하러 가자!",
                store_rp_scope=True,
            )
            self.assertTrue(rp_flip["used_stamp"])
            self.assertEqual(rp_flip["origin_mode"], "rp_only")
            self.assertEqual(rp_flip["items"][0]["scope"], "app:risuai/char:elf_knight")

            # Verify ZERO contamination in Angela's scope
            angela_hits = palace.recall(query="검을 잃은 엘프 기사", persona="angela", limit=10)
            self.assertEqual(angela_hits, [])

            # 2. Pure OOC turn without explicit tag -> fallback_full saves 100% into persona:angela risuai/ooc
            svc.stage_turn(
                source_app="risuai",
                chat_id="rp-fantasy-1",
                turn_index=2,
                origin_mode="pure_ooc",
                ooc_companion_id="angela",
            )
            pure_res = svc.commit_turn(
                source_app="risuai",
                chat_id="rp-fantasy-1",
                turn_index=2,
                raw_text="주인님, 방금 전개 너무 웃기지 않았습니까? 커피 한 잔 하시지요.",
            )
            self.assertEqual(pure_res["action"], "committed")
            self.assertEqual(pure_res["parse_status"], "fallback_full")
            self.assertEqual(pure_res["items"][0]["scope"], "persona:angela")
            self.assertEqual(pure_res["items"][0]["room"], "ooc")

            # 3. Hybrid RP+OOC turn with valid <loci_ooc> -> ONLY OOC extracted, RP prose excluded
            svc.stage_turn(
                source_app="risuai",
                chat_id="rp-fantasy-1",
                turn_index=3,
                origin_mode="hybrid_ooc",
                ooc_companion_id="angela",
                speaker_char_id="elf_knight",
            )
            hyb_ok = svc.commit_turn(
                source_app="risuai",
                chat_id="rp-fantasy-1",
                turn_index=3,
                raw_text=(
                    '드래곤 발라카스가 화염 브레스를 뿜었다.\n'
                    '<loci_ooc companion="angela">주인님, 이 보스 패턴은 뻔하니 왼쪽으로 피하십시오.</loci_ooc>'
                ),
            )
            self.assertEqual(hyb_ok["action"], "committed")
            d_ooc = palace.get_drawer(hyb_ok["items"][0]["drawer_id"], persona="angela")
            self.assertIn("보스 패턴", d_ooc["body"])
            self.assertNotIn("드래곤 발라카스", d_ooc["body"])

            # 4. Hybrid RP+OOC turn missing tag -> quarantined (0 loss, 0 contamination, excluded from recall)
            svc.stage_turn(
                source_app="risuai",
                chat_id="rp-fantasy-1",
                turn_index=4,
                origin_mode="hybrid_ooc",
                ooc_companion_id="angela",
                speaker_char_id="elf_knight",
            )
            hyb_q = svc.commit_turn(
                source_app="risuai",
                chat_id="rp-fantasy-1",
                turn_index=4,
                raw_text="성문이 열렸다. (OOC: 태그를 깜빡했지만 중요한 메모입니다)",
            )
            self.assertEqual(hyb_q["action"], "quarantined")
            qid = hyb_q["quarantine_id"]
            self.assertEqual(svc.pending_quarantine_count(), 1)
            # Quarantined item must NOT appear in recall until approved
            self.assertEqual(palace.recall(query="태그를 깜빡했지만", persona="angela"), [])

            # Approve quarantine item with cleaned OOC text -> promoted to persona:angela risuai/ooc
            approved = svc.resolve_quarantine(
                qid,
                action="approve",
                edited_text="태그를 깜빡했지만 중요한 메모입니다",
                companion_id="angela",
            )
            self.assertTrue(approved["ok"])
            self.assertEqual(svc.pending_quarantine_count(), 0)
            after_hits = palace.recall(query="중요한 메모입니다", persona="angela", limit=5)
            self.assertEqual(len(after_hits), 1)
            self.assertEqual(after_hits[0]["room"], "ooc")

    def test_http_hub_security_host_origin_bearer_and_remote_block(self) -> None:
        remote_store = RemoteGatewayStore(self.root / "data" / "remote_gateway.json")
        remote_store.configure(
            enabled=True,
            host="127.0.0.1",
            port=18766,
            token="remote-secret-token-12345",
        )
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            auth_token="sidecar-ui-secret",
            host_provider=NullStageHostProvider(),
            remote_store=remote_store,
        )
        local_srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="sidecar")
        remote_srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="remote")
        local_port = local_srv.server_address[1]
        remote_port = remote_srv.server_address[1]
        t_local = threading.Thread(target=local_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t_remote = threading.Thread(target=remote_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t_local.start()
        t_remote.start()
        try:
            hub_token = state.hub_auth.get_token()

            # 1. DNS Rebinding defense: foreign Host rejected 403
            st, _, data = _http_call(
                local_port,
                "GET",
                "/api/v1/health",
                headers={"Host": f"evil.attacker.com:{local_port}"},
            )
            self.assertEqual(st, 403)
            self.assertEqual(data["error"], "invalid_host")

            # 2. External browser Origin rejected 403
            st, _, data = _http_call(
                local_port,
                "GET",
                "/api/v1/health",
                headers={"Host": f"127.0.0.1:{local_port}", "Origin": "https://evil.example.com"},
            )
            self.assertEqual(st, 403)
            self.assertEqual(data["error"], "origin_not_allowed")

            # 3. Empty & "null" Origin (RisuAI v3 srcdoc iframe nativeFetch) allowed with NO wildcard CORS
            for orig_hdrs in (
                {"Host": f"127.0.0.1:{local_port}"},
                {"Host": f"127.0.0.1:{local_port}", "Origin": "null"},
            ):
                st, hdrs, data = _http_call(local_port, "GET", "/api/v1/health", headers=orig_hdrs)
                self.assertEqual(st, 200)
                self.assertTrue(data["ok"])
                self.assertFalse(data["authenticated"])
                self.assertIn("adguard_hint", data["diagnostics"])
                self.assertNotIn("access-control-allow-origin", hdrs)

            # 4. Local loopback Origin allowed and echoed verbatim (never "*")
            st, hdrs, data = _http_call(
                local_port,
                "GET",
                "/api/v1/health",
                headers={
                    "Host": f"127.0.0.1:{local_port}",
                    "Origin": "http://127.0.0.1:6001",
                    "Authorization": f"Bearer {hub_token}",
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(data["authenticated"])
            self.assertEqual(hdrs.get("access-control-allow-origin"), "http://127.0.0.1:6001")

            # 5. Missing or wrong Bearer token rejected 401 on protected routes
            st, _, data = _http_call(
                local_port,
                "POST",
                "/api/v1/palace/wakeup",
                body={"persona": "angela"},
                headers={"Host": f"127.0.0.1:{local_port}"},
            )
            self.assertEqual(st, 401)
            self.assertEqual(data["error"], "missing_hub_token")

            st, _, data = _http_call(
                local_port,
                "POST",
                "/api/v1/palace/wakeup",
                body={"persona": "angela"},
                headers={"Host": f"127.0.0.1:{local_port}", "Authorization": "Bearer wrong-token"},
            )
            self.assertEqual(st, 401)
            self.assertEqual(data["error"], "invalid_hub_token")

            # 6. Remote gateway blocks `/api/v1/*` and masks local hub token in `/api/hub/status`
            st, _, data = _http_call(
                remote_port,
                "GET",
                "/api/v1/health",
                headers={"Host": f"127.0.0.1:{remote_port}"},
            )
            self.assertEqual(st, 403)
            self.assertEqual(data["error"], "local_hub_only")

            st, _, data = _http_call(
                remote_port,
                "GET",
                "/api/hub/status",
                headers={"Authorization": "Bearer remote-secret-token-12345"},
            )
            self.assertEqual(st, 200)
            self.assertTrue(data["remote"])
            self.assertNotIn("token", data)
            self.assertTrue(data["token_masked"])

            st, _, data = _http_call(
                remote_port,
                "POST",
                "/api/hub/token/rotate",
                body={},
                headers={"Authorization": "Bearer remote-secret-token-12345"},
            )
            self.assertEqual(st, 403)
            self.assertEqual(data["error"], "local_hub_only")
        finally:
            local_srv.shutdown()
            local_srv.server_close()
            remote_srv.shutdown()
            remote_srv.server_close()

    def test_http_hub_v1_end_to_end_palace_sync_mood_and_stage_pairing(self) -> None:
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            auth_token="sidecar-secret-xyz",
            host_provider=NullStageHostProvider(),
        )
        srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="sidecar")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            # 1. Stage UI pairing endpoint requires sidecar token and returns plaintext local Bearer token
            st, _, _ = _http_call(port, "GET", "/api/hub/status")
            self.assertEqual(st, 401)

            st, _, hub_info = _http_call(
                port,
                "GET",
                "/api/hub/status",
                headers={"X-Sidecar-Token": "sidecar-secret-xyz"},
            )
            self.assertEqual(st, 200)
            tok = hub_info["token"]
            self.assertTrue(tok.startswith("loci_hub_"))
            hub_hdrs = {
                "Host": f"127.0.0.1:{port}",
                "Origin": "null",
                "Authorization": f"Bearer {tok}",
            }

            # 2. Stage + Commit hybrid OOC turn via HTTP Hub
            st, _, stage_res = _http_call(
                port,
                "POST",
                "/api/v1/palace/turn/stage",
                body={
                    "source_app": "pocketrisu",
                    "chat_id": "pr-chat-1",
                    "turn_index": 5,
                    "origin_mode": "hybrid_ooc",
                    "ooc_companion_id": "angela",
                    "speaker_char_id": "dungeon_master",
                },
                headers=hub_hdrs,
            )
            self.assertEqual(st, 200)
            self.assertTrue(stage_res["ok"])

            st, _, commit_res = _http_call(
                port,
                "POST",
                "/api/v1/palace/turn/commit",
                body={
                    "source_app": "pocketrisu",
                    "chat_id": "pr-chat-1",
                    "turn_index": 5,
                    "raw_text": '던전 문이 닫혔다.\n<loci_ooc companion="angela">포켓리스 허브 연동 성공입니다, 주인님.</loci_ooc>',
                },
                headers=hub_hdrs,
            )
            self.assertEqual(st, 200)
            self.assertEqual(commit_res["action"], "committed")

            # 3. Recall annotates OOC origin tag & excludes RP prose
            st, _, recall_res = _http_call(
                port,
                "POST",
                "/api/v1/palace/recall",
                body={"persona": "angela", "query": "포켓리스 허브 연동", "limit": 5},
                headers=hub_hdrs,
            )
            self.assertEqual(st, 200)
            self.assertEqual(recall_res["count"], 1)
            self.assertEqual(recall_res["results"][0]["origin_tag"], "ooc")
            self.assertNotIn("던전 문", recall_res["results"][0]["body"])

            # 4. Quarantine via HTTP -> Stage UI snapshot badge reflects count -> Stage UI resolve approves it
            _http_call(
                port,
                "POST",
                "/api/v1/palace/turn/stage",
                body={
                    "source_app": "pocketrisu",
                    "chat_id": "pr-chat-1",
                    "turn_index": 6,
                    "origin_mode": "hybrid_ooc",
                    "ooc_companion_id": "angela",
                },
                headers=hub_hdrs,
            )
            st, _, q_res = _http_call(
                port,
                "POST",
                "/api/v1/palace/turn/commit",
                body={
                    "source_app": "pocketrisu",
                    "chat_id": "pr-chat-1",
                    "turn_index": 6,
                    "raw_text": "태그 누락 하이브리드 텍스트",
                },
                headers=hub_hdrs,
            )
            self.assertEqual(st, 200)
            self.assertEqual(q_res["action"], "quarantined")
            qid = q_res["quarantine_id"]

            st, _, snap = _http_call(port, "GET", "/api/snapshot")
            self.assertEqual(st, 200)
            self.assertEqual(snap["runtime"]["local_hub"]["quarantine_pending"], 1)

            st, _, res_approve = _http_call(
                port,
                "POST",
                "/api/hub/quarantine/resolve",
                body={"id": qid, "action": "approve", "edited_text": "승인된 OOC 기억", "companion_id": "angela"},
                headers={"X-Sidecar-Token": "sidecar-secret-xyz"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(res_approve["status"], "approved")

            # 5. Live mood sync over HTTP Hub
            st, _, mood_res = _http_call(
                port,
                "POST",
                "/api/v1/mood",
                body={"persona_id": "angela", "mood": "smug", "pose": "arms_crossed", "source_app": "pocketrisu"},
                headers=hub_hdrs,
            )
            self.assertEqual(st, 200)
            self.assertEqual(mood_res["mood"], "smug")
            self.assertEqual(state.moods.get_mood("angela")["mood"], "smug")

            # 6. Token rotation immediately revokes old token and accepts new token
            st, _, rot = _http_call(
                port,
                "POST",
                "/api/hub/token/rotate",
                body={},
                headers={"X-Sidecar-Token": "sidecar-secret-xyz"},
            )
            self.assertEqual(st, 200)
            new_tok = rot["token"]
            self.assertNotEqual(new_tok, tok)

            st_old, _, _ = _http_call(
                port,
                "POST",
                "/api/v1/palace/wakeup",
                body={"persona": "angela"},
                headers=hub_hdrs,
            )
            self.assertEqual(st_old, 401)

            st_new, _, wake_new = _http_call(
                port,
                "POST",
                "/api/v1/palace/wakeup",
                body={"persona": "angela"},
                headers={**hub_hdrs, "Authorization": f"Bearer {new_tok}"},
            )
            self.assertEqual(st_new, 200)
            self.assertTrue(wake_new["ok"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_hub_router_exception_isolation_protects_stage_ui(self) -> None:
        auth_store = LocalHubConfigStore(self.root / "data" / "local_hub.json")

        def _exploding_palace() -> MemoryPalace:
            raise RuntimeError("simulated_storage_catastrophe")

        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            host_provider=NullStageHostProvider(),
            hub_auth_store=auth_store,
        )
        # Swap in a failing HubRouter factory to verify strict exception isolation
        state.hub_router = HubRouter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            mood_store=state.moods,
            auth_store=auth_store,
            palace_factory=_exploding_palace,
        )
        srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="sidecar")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            tok = auth_store.get_token()
            st, _, data = _http_call(
                port,
                "POST",
                "/api/v1/palace/wakeup",
                body={"persona": "angela"},
                headers={"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {tok}"},
            )
            self.assertEqual(st, 500)
            self.assertEqual(data["error"], "hub_internal_error")

            # Stage UI health & snapshot MUST remain 100% healthy after a hub exception
            st_h, _, hdata = _http_call(port, "GET", "/healthz")
            self.assertEqual(st_h, 200)
            self.assertTrue(hdata["ok"])

            st_s, _, sdata = _http_call(port, "GET", "/api/snapshot")
            self.assertEqual(st_s, 200)
            self.assertTrue(sdata["ok"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_local_hub_server_manager_exclusive_bind_standby_and_failover(self) -> None:
        # Pick an ephemeral free port on loopback to avoid touching live 8765
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
            probe_sock.bind(("127.0.0.1", 0))
            free_port = int(probe_sock.getsockname()[1])

        cfg_path = self.root / "data" / "local_hub.json"
        auth_store = LocalHubConfigStore(cfg_path)
        initial_cfg = auth_store.ensure_initialized()
        self.assertTrue(initial_cfg["enabled"])
        self.assertEqual(initial_cfg["host"], "127.0.0.1")
        self.assertEqual(initial_cfg["port"], 8765)
        original_token = initial_cfg["token"]

        # Point config at ephemeral port without disturbing persistent token
        initial_cfg["port"] = free_port
        cfg_path.write_text(json.dumps(initial_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        self.assertEqual(auth_store.get_token(), original_token)

        state1 = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            host_provider=NullStageHostProvider(),
            hub_auth_store=LocalHubConfigStore(cfg_path),
        )
        state2 = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            host_provider=NullStageHostProvider(),
            hub_auth_store=LocalHubConfigStore(cfg_path),
        )
        mgr1 = LocalHubServerManager(state1, primary_port=0, poll_interval=0.2)
        mgr2 = LocalHubServerManager(state2, primary_port=0, poll_interval=0.2)
        try:
            # 1. Primary owner binds exclusively
            self.assertEqual(mgr1.start(), "managed")
            self.assertTrue(mgr1.is_listening)
            self.assertEqual(mgr1.bound_port, free_port)
            self.assertEqual(state1._hub_role, "managed")

            st_h, _, hdata = _http_call(
                free_port,
                "GET",
                "/api/v1/health",
                headers={"Host": f"127.0.0.1:{free_port}"},
            )
            self.assertEqual(st_h, 200)
            self.assertTrue(hdata["ok"])

            st_w, _, wdata = _http_call(
                free_port,
                "POST",
                "/api/v1/palace/wakeup",
                body={"persona": "angela"},
                headers={
                    "Host": f"127.0.0.1:{free_port}",
                    "Authorization": f"Bearer {original_token}",
                },
            )
            self.assertEqual(st_w, 200)
            self.assertTrue(wdata["ok"])

            # 2. Second process detects exclusive bind conflict and enters standby without error
            self.assertEqual(mgr2.start(), "standby")
            self.assertFalse(mgr2.is_listening)
            self.assertEqual(state2._hub_role, "standby")

            # 3. Stopping mgr1 triggers automatic failover takeover by mgr2
            mgr1.stop()
            self.assertFalse(mgr1.is_listening)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not mgr2.is_listening:
                time.sleep(0.05)
            self.assertTrue(mgr2.is_listening)
            self.assertEqual(state2._hub_role, "managed")
            self.assertEqual(mgr2.bound_port, free_port)

            st_h2, _, hdata2 = _http_call(
                free_port,
                "GET",
                "/api/v1/health",
                headers={"Host": f"127.0.0.1:{free_port}"},
            )
            self.assertEqual(st_h2, 200)
            self.assertTrue(hdata2["ok"])

            # 4. Manager whose primary_port already matches hub port does not spawn duplicate listener
            state3 = SidecarState(
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.empty_addons_dir,
                host_provider=NullStageHostProvider(),
                hub_auth_store=LocalHubConfigStore(cfg_path),
            )
            mgr3 = LocalHubServerManager(state3, primary_port=free_port, poll_interval=0.2)
            self.assertEqual(mgr3.reconcile_once(), "primary")
            self.assertFalse(mgr3.is_listening)

            # 5. Disabling hub in config cleanly stops the active listener
            disabled_cfg = dict(initial_cfg)
            disabled_cfg["enabled"] = False
            cfg_path.write_text(json.dumps(disabled_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            self.assertEqual(mgr2.reconcile_once(), "disabled")
            self.assertFalse(mgr2.is_listening)
            self.assertEqual(state2._hub_role, "disabled")
        finally:
            mgr1.stop()
            mgr2.stop()

    def test_pna_preflight_cors_and_concurrent_multitab_commit_race(self) -> None:
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            host_provider=NullStageHostProvider(),
        )
        srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="sidecar")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            tok = state.hub_auth.get_token()

            # 1. Chromium/Edge PNA preflight from allowed local origin -> 204 + PNA header
            st_pna, hdrs_pna, _ = _http_call(
                port,
                "OPTIONS",
                "/api/v1/palace/context",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "http://localhost:6001",
                    "Access-Control-Request-Private-Network": "true",
                },
            )
            self.assertEqual(st_pna, 204)
            self.assertEqual(hdrs_pna.get("access-control-allow-origin"), "http://localhost:6001")
            self.assertEqual(hdrs_pna.get("access-control-allow-private-network"), "true")

            # 2. Normal OPTIONS without PNA header -> omits PNA header
            st_norm, hdrs_norm, _ = _http_call(
                port,
                "OPTIONS",
                "/api/v1/palace/context",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "http://localhost:6001",
                },
            )
            self.assertEqual(st_norm, 204)
            self.assertNotIn("access-control-allow-private-network", hdrs_norm)

            # 3. Foreign origin with PNA header -> strictly rejected 403 without PNA grant
            st_evil, hdrs_evil, _ = _http_call(
                port,
                "OPTIONS",
                "/api/v1/palace/context",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "https://evil.example.com",
                    "Access-Control-Request-Private-Network": "true",
                },
            )
            self.assertEqual(st_evil, 403)
            self.assertNotIn("access-control-allow-private-network", hdrs_evil)

            # 4. 8 concurrent threads firing identical turn/commit simultaneously (multi-tab / swipe burst)
            n_threads = 8
            barrier = threading.Barrier(n_threads)
            outcomes = []
            lock = threading.Lock()

            def _worker() -> None:
                barrier.wait()
                st, _, body = _http_call(
                    port,
                    "POST",
                    "/api/v1/palace/turn/commit",
                    body={
                        "source_app": "risuai",
                        "chat_id": "race-chat-1",
                        "turn_index": 1,
                        "msg_uid": "race-m1",
                        "origin_mode": "pure_ooc",
                        "ooc_companion_id": "angela",
                        "raw_text": "동시 다중 탭 연타 테스트 문장입니다.",
                    },
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "X-Loci-Hub-Token": tok,
                    },
                )
                with lock:
                    outcomes.append((st, body))

            workers = [threading.Thread(target=_worker) for _ in range(n_threads)]
            for w in workers:
                w.start()
            for w in workers:
                w.join(timeout=15)

            self.assertEqual(len(outcomes), n_threads)
            statuses = [st for st, _ in outcomes]
            actions = [body.get("action") for _, body in outcomes]
            self.assertTrue(all(st == 200 for st in statuses), f"Unexpected statuses: {outcomes}")
            self.assertEqual(actions.count("committed"), 1, f"Expected exactly 1 commit, got: {actions}")
            self.assertEqual(actions.count("noop"), n_threads - 1, f"Expected {n_threads - 1} noops, got: {actions}")

            with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                hits = palace.recall(query="동시 다중 탭 연타 테스트", persona="angela", limit=10)
                self.assertEqual(len(hits), 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_dynamic_context_suppresses_wakeup_health_signal_for_risuai(self) -> None:
        from loci import PersonaMoodStore

        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            for idx in range(15):
                palace.remember(
                    scope="shared",
                    wing="projects",
                    room="crowd",
                    hall="decision",
                    title=f"과밀 앵커 테스트 #{idx}",
                    body=f"내용 {idx}",
                    importance=4,
                    pinned=(idx < 6),
                    dedupe=False,
                )
            direct_wake = palace.wakeup(persona="angela", max_chars=1400)
            self.assertIn("HEALTH[crowded]:", direct_wake["text"])

        router = HubRouter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            mood_store=PersonaMoodStore(self.root / "data" / "persona_mood.json", personas_dir=self.personas_dir),
            auth_store=LocalHubConfigStore(self.root / "data" / "hub.json"),
        )
        ctx = router._build_dynamic_context(
            {
                "persona": "angela",
                "origin_mode": "rp_guest",
                "include_prompt": False,
                "max_wakeup_chars": 1400,
            }
        )
        ctx_text = str(ctx.get("context_text") or "")
        self.assertIn("[LOCI WAKEUP", ctx_text)
        self.assertNotIn("HEALTH[crowded]", ctx_text)

    def test_dynamic_context_includes_real_world_time_anchor_and_local_recall_dates(self) -> None:
        from datetime import datetime, timedelta, timezone
        from loci import PersonaMoodStore

        kst = timezone(timedelta(hours=9))
        fixed_now = datetime(2026, 12, 16, 16, 10, 0, tzinfo=kst)

        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            res = palace.remember(
                persona="angela",
                scope="persona:angela",
                wing="private",
                room="bond",
                hall="episode",
                title="기억의 궁전 개장 기념일",
                body="주인님이 기억의 궁전을 열어준 날의 기록입니다.",
                importance=5,
                dedupe=False,
            )
            # 2026-12-08 16:30 UTC == 2026-12-09 01:30 KST (verifies local timezone conversion)
            palace.storage.conn.execute(
                "UPDATE drawers SET created_at = ?, updated_at = ? WHERE id = ?",
                ("2026-12-08T16:30:00Z", "2026-12-08T16:30:00Z", int(res["id"])),
            )
            palace.storage.conn.commit()

        router = HubRouter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            mood_store=PersonaMoodStore(self.root / "data" / "persona_mood.json", personas_dir=self.personas_dir),
            auth_store=LocalHubConfigStore(self.root / "data" / "hub.json"),
            now_provider=lambda: fixed_now,
        )

        rp_ctx = router._build_dynamic_context(
            {
                "persona": "angela",
                "origin_mode": "rp_guest",
                "query": "기억의 궁전 개장",
                "include_prompt": False,
                "max_wakeup_chars": 1100,
            }
        )
        self.assertEqual(rp_ctx["real_world_time"], "2026-12-16 16:10 UTC+09:00")
        rp_text = str(rp_ctx["context_text"])
        anchor_pos = rp_text.find("[LOCI REAL-WORLD TIME ANCHOR: 2026-12-16 16:10 UTC+09:00]")
        wakeup_pos = rp_text.find("[LOCI WAKEUP")
        self.assertGreaterEqual(anchor_pos, 0)
        self.assertGreater(wakeup_pos, anchor_pos)
        self.assertIn("today is 2026-12-16", rp_text)
        self.assertIn("NEVER subtract or bridge the RP world's fictional date", rp_text)
        self.assertIn("- [2026-12-09] 기억의 궁전 개장 기념일:", rp_text)

        ooc_ctx = router._build_dynamic_context(
            {
                "persona": "angela",
                "origin_mode": "pure_ooc",
                "query": "기억의 궁전 개장",
                "include_prompt": False,
                "max_wakeup_chars": 1100,
            }
        )
        ooc_text = str(ooc_ctx["context_text"])
        self.assertIn("[LOCI REAL-WORLD TIME ANCHOR: 2026-12-16 16:10 UTC+09:00]", ooc_text)
        self.assertIn("underlying RP card's fictional calendar", ooc_text)
        self.assertIn("- [2026-12-09] 기억의 궁전 개장 기념일:", ooc_text)

    def test_pure_ooc_whitelist_quarantine_and_meta_bypass(self) -> None:
        """Regression test for #130/#131 pure_ooc over-quarantine fix:
        - Inline backticks (`<loci_ooc>`), double backticks, fenced code blocks (even referencing
          another companion), unclosed tags, and placeholder attributes bypass quarantine into
          `fallback_full` with lightweight `fallback_bypass:<reason>` metadata.
        - Only an explicit live-tag `companion_mismatch` outside code spans is quarantined in `pure_ooc`.
        - `rp_guest` retains strict quarantine to preserve 0% RP contamination.
        """
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            svc = SyncLedgerService(palace)

            # 1. #131 repro: inline backtick `<loci_ooc>` mention in pure_ooc -> committed fallback_full (no quarantine)
            svc.stage_turn(
                source_app="risuai",
                chat_id="pure-meta-1",
                turn_index=1,
                origin_mode="pure_ooc",
                ooc_companion_id="helena",
            )
            r_inline = svc.commit_turn(
                source_app="risuai",
                chat_id="pure-meta-1",
                turn_index=1,
                raw_text="2. **`<loci_ooc>` 멀티라인 정규식과 개행 간섭 정제 처리**가 핵심이야!",
            )
            self.assertEqual(r_inline["action"], "committed")
            self.assertEqual(r_inline["parse_status"], "fallback_full")
            self.assertEqual(r_inline.get("fallback_reason"), "inside_inline_code")
            d_inline = palace.get_drawer(r_inline["items"][0]["drawer_id"], persona="helena")
            self.assertIn("fallback_bypass:inside_inline_code", d_inline["tags"])
            self.assertEqual(svc.pending_quarantine_count(), 0)

            # 2. #130 repro: unclosed `<loci_ooc companion="helena">` explanation in pure_ooc -> fallback_full
            svc.stage_turn(
                source_app="risuai",
                chat_id="pure-meta-1",
                turn_index=2,
                origin_mode="pure_ooc",
                ooc_companion_id="helena",
            )
            r_unclosed = svc.commit_turn(
                source_app="risuai",
                chat_id="pure-meta-1",
                turn_index=2,
                raw_text='1·2화처럼 <loci_ooc companion="helena"> 여는 태그 직후에 빈 줄이 들어가면 깨지거든!',
            )
            self.assertEqual(r_unclosed["action"], "committed")
            self.assertEqual(r_unclosed["parse_status"], "fallback_full")
            self.assertEqual(r_unclosed.get("fallback_reason"), "unclosed_tag")
            d_unclosed = palace.get_drawer(r_unclosed["items"][0]["drawer_id"], persona="helena")
            self.assertIn("fallback_bypass:unclosed_tag", d_unclosed["tags"])
            self.assertEqual(svc.pending_quarantine_count(), 0)

            # 3. Code span masking precedence: other-companion example inside inline/double backtick or fence -> NOT quarantined!
            code_span_samples = [
                (3, '예시로 `<loci_ooc companion="angela">가짜 예시</loci_ooc>` 처럼 쓰면 돼.', "inside_inline_code"),
                (4, '이중 백틱 `` `<loci_ooc companion="angela">예시</loci_ooc>` `` 도 안전해.', "inside_inline_code"),
                (5, '```xml\n<loci_ooc companion="angela">코드 펜스 예시</loci_ooc>\n```', "inside_code_fence"),
                (6, '속성 없는 <loci_ooc>설명 예시</loci_ooc> 나 <loci_ooc companion="...">플레이스홀더</loci_ooc>도 통과!', "companion_mismatch"),
            ]
            for tidx, text, expected_reason in code_span_samples:
                svc.stage_turn(
                    source_app="risuai",
                    chat_id="pure-meta-1",
                    turn_index=tidx,
                    origin_mode="pure_ooc",
                    ooc_companion_id="helena",
                )
                res = svc.commit_turn(
                    source_app="risuai",
                    chat_id="pure-meta-1",
                    turn_index=tidx,
                    raw_text=text,
                )
                self.assertEqual(res["action"], "committed", f"turn {tidx} should bypass quarantine: {res}")
                self.assertEqual(res["parse_status"], "fallback_full")
                self.assertEqual(res.get("fallback_reason"), expected_reason)
            self.assertEqual(svc.pending_quarantine_count(), 0)

            # 4. Explicit live-tag companion_mismatch OUTSIDE code spans -> STILL quarantined in pure_ooc!
            svc.stage_turn(
                source_app="risuai",
                chat_id="pure-meta-1",
                turn_index=7,
                origin_mode="pure_ooc",
                ooc_companion_id="helena",
            )
            r_mismatch = svc.commit_turn(
                source_app="risuai",
                chat_id="pure-meta-1",
                turn_index=7,
                raw_text='<loci_ooc companion="angela">이건 실제로 안젤라 태그가 잘못 찍힌 턴입니다.</loci_ooc>',
            )
            self.assertEqual(r_mismatch["action"], "quarantined")
            self.assertEqual(r_mismatch["reason"], "companion_mismatch")
            self.assertEqual(svc.pending_quarantine_count(), 1)

            # 5. rp_guest STILL strictly quarantines inline-code-only / unclosed tags (0% RP contamination invariant)
            svc.stage_turn(
                source_app="risuai",
                chat_id="rp-strict-1",
                turn_index=1,
                origin_mode="rp_guest",
                ooc_companion_id="helena",
            )
            r_rp = svc.commit_turn(
                source_app="risuai",
                chat_id="rp-strict-1",
                turn_index=1,
                raw_text="기사단이 성문을 넘었다. `<loci_ooc>` 태그만 코드로 언급됨.",
            )
            self.assertEqual(r_rp["action"], "quarantined")
            self.assertEqual(r_rp["reason"], "inside_inline_code")
            self.assertEqual(svc.pending_quarantine_count(), 2)

    def test_strip_mood_tags_in_saved_bodies_preserving_code_and_raw_hash(self) -> None:
        from loci.sync_ledger import strip_mood_tags

        # 1. Direct helper behavior: prefix, prefix+newline, suffix, inline spacing, code spans
        self.assertEqual(
            strip_mood_tags("<loci_mood>happy</loci_mood>별빛 노천탕 최고!"),
            "별빛 노천탕 최고!",
        )
        self.assertEqual(
            strip_mood_tags("<loci_mood>excited</loci_mood>\n에엣, 공주님 안기라니!"),
            "에엣, 공주님 안기라니!",
        )
        self.assertEqual(
            strip_mood_tags("꽤 유쾌했습니다.<loci_mood>smug</loci_mood>"),
            "꽤 유쾌했습니다.",
        )
        self.assertEqual(
            strip_mood_tags("앞문장<loci_mood>happy</loci_mood> 뒷문장"),
            "앞문장 뒷문장",
        )
        self.assertEqual(
            strip_mood_tags(
                "예시로 `<loci_mood>smug</loci_mood>`를 언급했어!\n"
                "```xml\n<loci_mood>excited</loci_mood>\n```\n"
                "<loci_mood>happy</loci_mood>라이브 태그만 제거!"
            ),
            "예시로 `<loci_mood>smug</loci_mood>`를 언급했어!\n"
            "```xml\n<loci_mood>excited</loci_mood>\n```\n"
            "라이브 태그만 제거!",
        )

        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            svc = SyncLedgerService(palace)

            # 2. rp_guest: body and title strip live <loci_mood>, raw hash idempotency intact
            svc.stage_turn(
                source_app="risuai",
                chat_id="mood-strip-chat",
                turn_index=1,
                origin_mode="rp_guest",
                ooc_companion_id="helena",
            )
            rp_raw = (
                "별빛이 쏟아지는 노천탕이었다.\n"
                '<loci_ooc companion="helena"><loci_mood>happy</loci_mood>온천욕으로 피로를 싹 풀었어!</loci_ooc>'
            )
            r_rp = svc.commit_turn(
                source_app="risuai",
                chat_id="mood-strip-chat",
                turn_index=1,
                raw_text=rp_raw,
            )
            self.assertEqual(r_rp["action"], "committed")
            d_rp = palace.get_drawer(r_rp["items"][0]["drawer_id"], persona="helena")
            self.assertNotIn("<loci_mood>", d_rp["title"])
            self.assertNotIn("<loci_mood>", d_rp["body"])
            self.assertIn("온천욕으로 피로를 싹 풀었어!", d_rp["body"])

            # Exact replay stays noop (raw hash is still computed from pre-strip raw segment)
            r_rp_dup = svc.commit_turn(
                source_app="risuai",
                chat_id="mood-strip-chat",
                turn_index=1,
                raw_text=rp_raw,
            )
            self.assertEqual(r_rp_dup["action"], "noop")

            # 3. pure_ooc: strips live <loci_mood> while preserving inline-code mention
            svc.stage_turn(
                source_app="risuai",
                chat_id="mood-strip-chat",
                turn_index=2,
                origin_mode="pure_ooc",
                ooc_companion_id="helena",
            )
            r_pure = svc.commit_turn(
                source_app="risuai",
                chat_id="mood-strip-chat",
                turn_index=2,
                user_input_text="무드 태그 확인해줘",
                raw_text="<loci_mood>excited</loci_mood>\n본문의 `<loci_mood>happy</loci_mood>` 예시는 보존돼!",
            )
            self.assertEqual(r_pure["action"], "committed")
            d_pure = palace.get_drawer(r_pure["items"][0]["drawer_id"], persona="helena")
            self.assertNotIn("<loci_mood>excited</loci_mood>", d_pure["body"])
            self.assertIn("`<loci_mood>happy</loci_mood>`", d_pure["body"])

            # 4. companion_card: strips live <loci_mood>
            r_card = svc.commit_turn(
                source_app="risuai",
                chat_id="mood-strip-card",
                turn_index=1,
                origin_mode="companion_card",
                card_companion_id="angela",
                raw_text="<loci_mood>gentle</loci_mood>주인님, 차를 준비했습니다.",
            )
            self.assertEqual(r_card["action"], "committed")
            d_card = palace.get_drawer(r_card["items"][0]["drawer_id"], persona="angela")
            self.assertNotIn("<loci_mood>", d_card["body"])
            self.assertEqual(d_card["body"], "주인님, 차를 준비했습니다.")

            # 5. resolve_quarantine(approve): strips live <loci_mood>
            svc.stage_turn(
                source_app="risuai",
                chat_id="mood-strip-q",
                turn_index=1,
                origin_mode="rp_guest",
                ooc_companion_id="helena",
            )
            r_q = svc.commit_turn(
                source_app="risuai",
                chat_id="mood-strip-q",
                turn_index=1,
                raw_text="<loci_mood>happy</loci_mood>여는 태그 누락</loci_ooc>",
            )
            self.assertEqual(r_q["action"], "quarantined")
            res_q = svc.resolve_quarantine(
                r_q["quarantine_id"],
                action="approve",
                edited_text="<loci_mood>happy</loci_mood>승인된 소감 본문!",
            )
            d_q = palace.get_drawer(res_q["drawer_id"], persona="helena")
            self.assertNotIn("<loci_mood>", d_q["body"])
            self.assertIn("승인된 소감 본문!", d_q["body"])

    def test_sync_ledger_reroll_with_new_msg_uid_supersedes_and_discards_quarantine(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            svc = SyncLedgerService(palace)
            parent_h = compute_raw_hash("주인님의 마지막 질문")

            svc.stage_turn(
                source_app="risuai",
                chat_id="reroll-slot-1",
                turn_index=5,
                origin_mode="rp_guest",
                ooc_companion_id="angela",
                parent_raw_hash=parent_h,
            )

            # 1. Initial auto-commit succeeds with msg_uid = uid-a
            r1 = svc.commit_turn(
                source_app="risuai",
                chat_id="reroll-slot-1",
                turn_index=5,
                msg_uid="uid-a",
                speaker_char_id="bot",
                parent_raw_hash=parent_h,
                raw_text='장면 A\n<loci_ooc companion="angela">리롤 전 초안 소감입니다.</loci_ooc>',
            )
            self.assertEqual(r1["action"], "committed")
            d1_id = r1["items"][0]["drawer_id"]

            # 2. Failed intermediate reroll with missing tag -> lands in quarantine
            r_bad = svc.commit_turn(
                source_app="risuai",
                chat_id="reroll-slot-1",
                turn_index=5,
                msg_uid="uid-bad",
                speaker_char_id="bot",
                parent_raw_hash=parent_h,
                raw_text="장면 B (태그 누락)",
            )
            self.assertEqual(r_bad["action"], "quarantined")
            self.assertEqual(svc.pending_quarantine_count(), 1)

            # 3. Valid reroll with NEW msg_uid = uid-b -> supersedes d1 in place & discards stale quarantine
            r2 = svc.commit_turn(
                source_app="risuai",
                chat_id="reroll-slot-1",
                turn_index=5,
                msg_uid="uid-b",
                speaker_char_id="bot",
                parent_raw_hash=parent_h,
                raw_text='장면 C\n<loci_ooc companion="angela">리롤 후 최종 확정 소감입니다.</loci_ooc>',
            )
            self.assertEqual(r2["action"], "superseded")
            d2_id = r2["items"][0]["drawer_id"]
            self.assertNotEqual(d2_id, d1_id)
            self.assertEqual(svc.pending_quarantine_count(), 0)

            old_status = palace.storage.conn.execute("SELECT status FROM drawers WHERE id = ?", (d1_id,)).fetchone()["status"]
            new_status = palace.storage.conn.execute("SELECT status FROM drawers WHERE id = ?", (d2_id,)).fetchone()["status"]
            self.assertEqual(old_status, "superseded")
            self.assertEqual(new_status, "active")

            # 4. Different parent_raw_hash at same turn_index must NOT clobber unrelated slot
            other_parent_h = compute_raw_hash("완전히 다른 부모 턴")
            svc.stage_turn(
                source_app="risuai",
                chat_id="reroll-slot-1",
                turn_index=5,
                origin_mode="rp_guest",
                ooc_companion_id="angela",
                parent_raw_hash=other_parent_h,
            )
            r_other_parent = svc.commit_turn(
                source_app="risuai",
                chat_id="reroll-slot-1",
                turn_index=5,
                msg_uid="uid-shifted",
                speaker_char_id="bot",
                parent_raw_hash=other_parent_h,
                raw_text='장면 D\n<loci_ooc companion="angela">다른 부모를 가진 별도 턴 소감입니다.</loci_ooc>',
            )
            self.assertEqual(r_other_parent["action"], "committed")


if __name__ == "__main__":
    unittest.main()
