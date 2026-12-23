"""v4.9.0 (P2) Thin Host Bridge Lifecycle/Fencing and Idempotency-Key HTTP API Tests."""

from __future__ import annotations

import ast
import http.client
import json
import random
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from daemon import LociDaemon
from loci import (
    ALL_SCOPES,
    DEFAULT_IDEMPOTENCY_TTL_SEC,
    MemoryPalace,
    NullStageHostProvider,
    PersonaStore,
    REMOTE_DEFAULT_SCOPES,
    RemoteGatewayStore,
    SCOPE_BRIDGE_REGISTER,
    StageHostCapabilities,
    StageHostProvider,
    authorize_route,
    canonical_payload_hash,
)
from sidecars.loci_stage.bridge import (
    BridgeEpochError,
    HostBridgeRegistry,
    OutboundHostBridgeClient,
    RemoteBridgeStageHostProvider,
    compute_backoff_delay,
)
from sidecars.loci_stage.server import SidecarState, create_server


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_call(
    port: int,
    method: str,
    path: str,
    *,
    body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, str], Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        hdrs = dict(headers or {})
        raw: Optional[bytes] = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        text = resp.read().decode("utf-8", errors="replace")
        try:
            parsed: Any = json.loads(text) if text.strip() else {}
        except Exception:
            parsed = text
        return int(resp.status), resp_hdrs, parsed
    finally:
        conn.close()


class _FakeBridgeHost:
    """Fake StageHostProvider executing outbound bridge commands without opening any inbound port."""

    host_id: str = "fake_agy"
    host_display_name: str = "Fake Host"
    host_web_url: str = "https://example.invalid"
    capabilities: StageHostCapabilities = StageHostCapabilities(
        telemetry=True,
        quota=True,
        conversations=True,
        slot_status=True,
        host_preload=True,
    )

    def __init__(self) -> None:
        self.created_titles: List[str] = []
        self.quota_calls: int = 0

    def scan_telemetry(self, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        return {
            "available": True,
            "conversation_id": conversation_id or "conv-bridge-1",
            "source_file": None,
            "privacy_mode": "metadata_only_zero_reasoning",
            "model": "bridge-model",
            "model_label": "Bridge Model",
            "activity": "idle",
            "context": {"tokens": 500, "window": 100000, "compaction_threshold": 80000, "used_pct": 0.5, "compaction_pct": 0.6, "checkpoint_count": 0, "last_checkpoint_step": 0, "last_checkpoint_at": ""},
            "kv_cache": {"last_input": 500, "last_cache_read": 0, "last_output": 20, "last_hit_pct": 0.0, "total_input": 500, "total_cache_read": 0, "total_output": 20, "total_hit_pct": 0.0},
            "progress": {"turns": 1, "steps": 1, "last_step_type": "", "last_step_status": "", "last_tool": "", "pending_tools": 0, "last_event_at": ""},
        }

    def fetch_quota(self, *, force: bool = False) -> Dict[str, Any]:
        if force:
            self.quota_calls += 1
        return {
            "available": True,
            "status": "ok",
            "reason": "",
            "tier": "Bridge Tier",
            "buckets": [],
            "models": ["bridge-model"],
            "forced_count": self.quota_calls,
        }

    def conversations_available(self) -> bool:
        return True

    def list_conversations(self, *, page_size: int = 40, include_archived: bool = False) -> Dict[str, Any]:
        return {
            "available": True,
            "reason": "",
            "conversations": [{"id": "conv-bridge-1", "title": "Bridge Chat", "project_id": "proj-b"}],
            "projects": ["proj-b"],
            "project_items": [{"id": "proj-b", "sample_title": "Bridge Chat", "conversation_count": 1}],
        }

    def create_conversation(
        self,
        *,
        title: str = "",
        prompt: str = "",
        model: str = "pro",
        project_id: str = "",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        self.created_titles.append(title)
        return {
            "id": f"created-{len(self.created_titles)}",
            "title": title or "New Bridge Chat",
            "project_id": project_id,
            "model": model,
            "run_state": "RUN_STATE_IDLE",
        }

    def inspect_slot_status(self) -> Dict[str, Any]:
        return {
            "configured": True,
            "synced": True,
            "active_persona": "angela",
            "detected_persona": "angela",
            "slot_plugin": "Bridge-Slot",
            "mtime_ns": 777,
        }

    def load_preload_js(self) -> Optional[str]:
        return "// bridge-preload-js\n"


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self._now = float(start)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += float(seconds)


class TestV490BridgeAndIdempotency(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.data_dir = self.root / "data"
        self.personas_dir = self.root / "personas"
        self.addons_dir = self.root / "addons"
        self.addons_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "palace.db"
        store = PersonaStore(self.personas_dir)
        store.ensure_initialized()
        store.save_persona(persona_id="angela", display_name="안젤라", prompt="# Angela")
        store.save_persona(persona_id="sophia", display_name="소피아", prompt="# Sophia")
        store.set_default_persona("angela")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_bridge_module_purity_and_scope_isolation(self) -> None:
        bridge_path = ROOT_DIR / "sidecars" / "loci_stage" / "bridge.py"
        server_path = ROOT_DIR / "sidecars" / "loci_stage" / "server.py"
        for p in (bridge_path, server_path):
            src = p.read_text(encoding="utf-8")
            self.assertNotIn("ANTIGRAVITY_SIDECAR_", src)
            tree = ast.parse(src, filename=str(p))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotEqual(alias.name.split(".", 1)[0], "addons")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotEqual(node.module.split(".", 1)[0], "addons")

        # Scope rules: bridge:register MUST stay off remote defaults & blocked on remote listener
        self.assertIn(SCOPE_BRIDGE_REGISTER, ALL_SCOPES)
        self.assertNotIn(SCOPE_BRIDGE_REGISTER, REMOTE_DEFAULT_SCOPES)
        for ep in (
            "/api/v1/bridges/register",
            "/api/v1/bridges/heartbeat",
            "/api/v1/bridges/commands/poll",
            "/api/v1/bridges/commands/result",
            "/api/v1/bridges/unregister",
            "/api/v1/bridges/status",
        ):
            mth = "GET" if ep.endswith("/status") else "POST"
            res = authorize_route("remote", mth, ep, granted_scopes=ALL_SCOPES)
            self.assertEqual(res["status"], 403)
            self.assertEqual(res["error"], "local_hub_only")

    def test_bridge_epoch_fencing_lease_expiry_and_backoff(self) -> None:
        # Jittered exponential backoff monotonicity & bounds
        rng = random.Random(42)
        for attempt in range(6):
            cap = min(8.0, 0.25 * (2 ** attempt))
            d = compute_backoff_delay(attempt, base_sec=0.25, max_sec=8.0, rng=rng)
            self.assertGreaterEqual(d, max(0.05, cap * 0.5))
            self.assertLessEqual(d, max(0.05, cap))

        clock = _FakeClock(1000.0)
        reg = HostBridgeRegistry(default_lease_ttl_sec=5.0, clock=clock)
        provider = RemoteBridgeStageHostProvider(reg)
        self.assertIsInstance(provider, StageHostProvider)
        self.assertEqual(provider.host_id, "neutral")
        self.assertFalse(provider.conversations_available())

        r1 = reg.register(
            host_id="fake_agy",
            bridge_id="br-a",
            capabilities=StageHostCapabilities(telemetry=True, conversations=True),
            snapshot={"conversations_available": True},
        )
        self.assertEqual(r1["epoch"], 1)
        self.assertEqual(provider.host_id, "fake_agy")
        self.assertTrue(provider.conversations_available())

        # Second registration supersedes epoch 1 -> epoch 2
        r2 = reg.register(
            host_id="fake_agy",
            bridge_id="br-b",
            capabilities=StageHostCapabilities(telemetry=True, conversations=True),
            snapshot={"conversations_available": True},
        )
        self.assertEqual(r2["epoch"], 2)

        # Stale epoch 1 heartbeat / poll / result / unregister MUST be rejected
        with self.assertRaises(BridgeEpochError):
            reg.heartbeat(bridge_id="br-a", epoch=1)
        with self.assertRaises(BridgeEpochError):
            reg.poll_commands(bridge_id="br-a", epoch=1, wait_sec=0.0)
        with self.assertRaises(BridgeEpochError):
            reg.submit_command_result(bridge_id="br-a", epoch=1, command_id="cmd-1", ok=True)
        with self.assertRaises(BridgeEpochError):
            reg.unregister(bridge_id="br-a", epoch=1)

        # Valid epoch 2 heartbeat extends lease
        clock.advance(4.0)
        reg.heartbeat(bridge_id="br-b", epoch=2)
        self.assertEqual(provider.host_id, "fake_agy")

        # Advance past lease TTL -> fail-closed degradation to NullStageHostProvider
        clock.advance(5.1)
        self.assertEqual(provider.host_id, "neutral")
        self.assertFalse(any(provider.capabilities.to_dict().values()))
        self.assertFalse(provider.conversations_available())
        self.assertEqual(provider.list_conversations()["reason"], "host_unavailable")
        with self.assertRaises(RuntimeError):
            provider.create_conversation(title="should fail")
        self.assertFalse(reg.get_snapshot_summary()["connected"])

    def test_daemon_first_and_bridge_first_end_to_end_and_clean_shutdown(self) -> None:
        hub_port = _free_port()
        rem_port = _free_port()
        rstore = RemoteGatewayStore(self.data_dir / "remote_gateway.json")
        rem_tok = rstore.configure(enabled=True, host="127.0.0.1", port=rem_port, allow_new_chat=True)["token"]

        # 1. Bridge-first: outbound bridge starts BEFORE loci-daemon exists
        fake_host = _FakeBridgeHost()
        tok_holder = {"tok": ""}
        bridge = OutboundHostBridgeClient(
            daemon_url=f"http://127.0.0.1:{hub_port}",
            hub_token_getter=lambda: tok_holder["tok"],
            host_provider=fake_host,
            lease_ttl_sec=6.0,
            poll_wait_sec=0.4,
            backoff_base_sec=0.08,
            backoff_max_sec=0.25,
        )
        bridge.start()
        time.sleep(0.2)
        self.assertFalse(bridge.connected)

        # Start daemon afterwards; bridge MUST connect via backoff without inbound callback ports
        daemon = LociDaemon(
            data_dir=self.data_dir,
            personas_dir=self.personas_dir,
            addons_dir=self.addons_dir,
            hub_port=hub_port,
            remote_port=rem_port,
            env={"LOCI_BIND_HOST": "127.0.0.1", "LOCI_BRIDGE_LEASE_TTL_SEC": "6.0"},
            hub_poll_interval=0.2,
            remote_poll_interval=0.2,
        )
        daemon.start()
        try:
            tok_holder["tok"] = daemon.hub_auth.get_token()
            admin_tok = daemon.hub_auth.get_admin_token()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not bridge.connected:
                time.sleep(0.05)
            self.assertTrue(bridge.connected)
            self.assertGreaterEqual(bridge.epoch, 1)

            # Remote listener denies /api/v1/bridges/* with 403 local_hub_only
            rem_hdr = {"Host": f"127.0.0.1:{rem_port}", "Authorization": f"Bearer {rem_tok}"}
            st_b, _, d_b = _http_call(rem_port, "POST", "/api/v1/bridges/register", body={"host_id": "x"}, headers=rem_hdr)
            self.assertEqual(st_b, 403)
            self.assertEqual(d_b["error"], "local_hub_only")
            self.assertEqual(_http_call(rem_port, "GET", "/api/v1/bridges/status", headers=rem_hdr)[0], 403)

            # Hub listener denies unauthenticated bridge registration
            st_unauth, _, _ = _http_call(
                hub_port,
                "POST",
                "/api/v1/bridges/register",
                body={"host_id": "x"},
                headers={"Host": f"127.0.0.1:{hub_port}"},
            )
            self.assertEqual(st_unauth, 401)

            # Hub admin status reports connected bridge
            st_bs, _, bs = _http_call(
                hub_port,
                "GET",
                "/api/v1/bridges/status",
                headers={"Host": f"127.0.0.1:{hub_port}", "X-Loci-Admin-Token": admin_tok},
            )
            self.assertEqual(st_bs, 200)
            self.assertTrue(bs["connected"])
            self.assertEqual(bs["host_id"], "fake_agy")

            # Remote Stage endpoints transparently use outbound bridge snapshot & long-poll commands
            st_snap, _, snap = _http_call(rem_port, "GET", "/api/snapshot", headers=rem_hdr)
            self.assertEqual(st_snap, 200)
            self.assertEqual(snap["runtime"]["host_id"], "fake_agy")
            self.assertTrue(snap["runtime"]["bridge"]["connected"])
            self.assertEqual(snap["telemetry"]["model"], "bridge-model")
            self.assertEqual(snap["runtime"]["host_slot"]["slot_plugin"], "Bridge-Slot")

            # ETag stability check (no ticking fields inside runtime.bridge)
            st_snap2, hdrs2, _ = _http_call(rem_port, "GET", "/api/snapshot", headers=rem_hdr)
            self.assertEqual(st_snap2, 200)
            st_304, _, _ = _http_call(
                rem_port,
                "GET",
                "/api/snapshot",
                headers={**rem_hdr, "If-None-Match": hdrs2["etag"]},
            )
            self.assertEqual(st_304, 304)

            st_cv, _, cv = _http_call(rem_port, "GET", "/api/conversations", headers=rem_hdr)
            self.assertEqual(st_cv, 200)
            self.assertTrue(cv["available"])
            self.assertEqual(cv["conversations"][0]["id"], "conv-bridge-1")

            st_cr, _, cr = _http_call(
                rem_port,
                "POST",
                "/api/conversations/create",
                body={"title": "원격 생성 테스트", "model": "pro"},
                headers=rem_hdr,
            )
            self.assertEqual(st_cr, 200)
            self.assertEqual(cr["conversation"]["id"], "created-1")
            self.assertEqual(fake_host.created_titles, ["원격 생성 테스트"])

            # Non-daemon sidecar refuses bridge registration with 503 bridge_not_hosted
            plain_state = SidecarState(
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.addons_dir,
                auth_token="plain-tok",
                host_provider=NullStageHostProvider(),
                bridge_registry=None,
            )
            srv, _ = create_server(host="127.0.0.1", port=0, state=plain_state, gateway_mode="sidecar")
            s_port = int(srv.server_address[1])
            s_th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            s_th.start()
            try:
                st_nh, _, d_nh = _http_call(
                    s_port,
                    "POST",
                    "/api/v1/bridges/register",
                    body={"host_id": "fake_agy"},
                    headers={
                        "Host": f"127.0.0.1:{s_port}",
                        "Authorization": f"Bearer {plain_state.hub_auth.get_token()}",
                    },
                )
                self.assertEqual(st_nh, 503)
                self.assertEqual(d_nh["error"], "bridge_not_hosted")
            finally:
                srv.shutdown()
                srv.server_close()

            # Clean shutdown while bridge is actively long-polling MUST finish quickly without hanging
            t0 = time.monotonic()
            daemon.stop()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 4.0)
        finally:
            bridge.stop(unregister=False)
            daemon.stop()

    def test_idempotency_key_remember_supersede_conflict_concurrency_and_ttl(self) -> None:
        # 1. Verify schema v2 DB automatically gains `idempotency_keys` non-destructively
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            tables = {
                r[0]
                for r in palace.storage.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            self.assertIn("idempotency_keys", tables)
            # Confirm schema_version stays "2"
            ver = palace.storage.conn.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()[0]
            self.assertEqual(ver, "2")

        # Confirm canonical hash length is strictly 64-char SHA-256 hex
        digest = canonical_payload_hash({"b": 2, "a": 1})
        self.assertEqual(len(digest), 64)
        self.assertEqual(digest, canonical_payload_hash({"a": 1, "b": 2}))
        self.assertEqual(DEFAULT_IDEMPOTENCY_TTL_SEC, 86400)

        hub_port = _free_port()
        rem_port = _free_port()
        daemon = LociDaemon(
            data_dir=self.data_dir,
            personas_dir=self.personas_dir,
            addons_dir=self.addons_dir,
            hub_port=hub_port,
            remote_port=rem_port,
            enable_remote=False,
        )
        daemon.start()
        try:
            hub_tok = daemon.hub_auth.get_token()
            base_hdr = {"Host": f"127.0.0.1:{hub_port}", "Authorization": f"Bearer {hub_tok}"}

            # Invalid / oversized key rejected with 400
            st_bad, _, d_bad = _http_call(
                hub_port,
                "POST",
                "/api/v1/palace/remember",
                body={"title": "t", "body": "b"},
                headers={**base_hdr, "Idempotency-Key": "x" * 129},
            )
            self.assertEqual(st_bad, 400)
            self.assertEqual(d_bad["error"], "invalid_idempotency_key")

            # Mismatched header vs body key rejected with 400
            st_mis, _, d_mis = _http_call(
                hub_port,
                "POST",
                "/api/v1/palace/remember",
                body={"title": "t", "body": "b", "idempotency_key": "k2"},
                headers={**base_hdr, "Idempotency-Key": "k1"},
            )
            self.assertEqual(st_mis, 400)
            self.assertEqual(d_mis["error"], "idempotency_key_mismatch")

            # First write + identical replay (even with hall="episode" where dedupe=False!)
            payload = {
                "persona": "sophia",
                "wing": "dune",
                "room": "matches",
                "hall": "episode",
                "source_app": "dune_ai",
                "title": "듄 승리 기록",
                "body": "소피아가 마지막 턴 스파이스 승부로 역전승했습니다.",
                "importance": 3,
            }
            st1, h1, d1 = _http_call(
                hub_port,
                "POST",
                "/api/v1/palace/remember",
                body=payload,
                headers={**base_hdr, "Idempotency-Key": "dune-match-001"},
            )
            self.assertEqual(st1, 200)
            self.assertNotIn("x-idempotency-replayed", h1)
            drawer_id = int(d1["id"])

            st2, h2, d2 = _http_call(
                hub_port,
                "POST",
                "/api/v1/palace/remember",
                body={**payload, "idempotency_key": "dune-match-001"},
                headers=base_hdr,
            )
            self.assertEqual(st2, 200)
            self.assertEqual(h2.get("x-idempotency-replayed"), "true")
            self.assertTrue(d2.get("idempotent_replay"))
            self.assertEqual(int(d2["id"]), drawer_id)

            # Same key + DIFFERENT body -> 409 Conflict
            st_c, _, d_c = _http_call(
                hub_port,
                "POST",
                "/api/v1/palace/remember",
                body={**payload, "body": "전혀 다른 경기 내용으로 위조 시도"},
                headers={**base_hdr, "Idempotency-Key": "dune-match-001"},
            )
            self.assertEqual(st_c, 409)
            self.assertEqual(d_c["error"], "idempotency_key_conflict")
            self.assertEqual(int(d_c["drawer_id"]), drawer_id)

            # Concurrent duplicate writes create strictly 1 drawer
            conc_payload = {
                "persona": "sophia",
                "wing": "dune",
                "room": "matches",
                "hall": "episode",
                "source_app": "dune_ai",
                "title": "동시 전송 테스트",
                "body": "5개 스레드가 동시에 같은 키를 보냅니다.",
            }

            def _send_once(_i: int) -> Tuple[int, Dict[str, Any]]:
                s, _, d = _http_call(
                    hub_port,
                    "POST",
                    "/api/v1/palace/remember",
                    body=conc_payload,
                    headers={**base_hdr, "Idempotency-Key": "conc-key-01"},
                )
                return s, d

            with ThreadPoolExecutor(max_workers=5) as ex:
                results = list(ex.map(_send_once, range(5)))
            self.assertTrue(all(s == 200 for s, _ in results))
            ids = {int(d["id"]) for _, d in results}
            self.assertEqual(len(ids), 1)

            # Supersede idempotency replay & conflict
            sup_body = {
                "old_id": drawer_id,
                "persona": "sophia",
                "body": "역전승 세부 점수 수정 반영",
                "source_app": "dune_ai",
            }
            ss1, sh1, sd1 = _http_call(
                hub_port,
                "POST",
                "/api/v1/palace/supersede",
                body=sup_body,
                headers={**base_hdr, "Idempotency-Key": "sup-key-01"},
            )
            self.assertEqual(ss1, 200)
            self.assertNotIn("x-idempotency-replayed", sh1)
            new_id = int(sd1["new_id"])

            ss2, sh2, sd2 = _http_call(
                hub_port,
                "POST",
                "/api/v1/palace/supersede",
                body=sup_body,
                headers={**base_hdr, "Idempotency-Key": "sup-key-01"},
            )
            self.assertEqual(ss2, 200)
            self.assertEqual(sh2.get("x-idempotency-replayed"), "true")
            self.assertEqual(int(sd2["new_id"]), new_id)

            ss_c, _, _ = _http_call(
                hub_port,
                "POST",
                "/api/v1/palace/supersede",
                body={**sup_body, "body": "다른 본문"},
                headers={**base_hdr, "Idempotency-Key": "sup-key-01"},
            )
            self.assertEqual(ss_c, 409)

            # Expire key past 24h TTL -> key purged, yet drawer persists permanently
            conn = sqlite3.connect(str(self.db_path))
            try:
                conn.execute(
                    "UPDATE idempotency_keys SET expires_at = '2020-01-01T00:00:00.000Z' WHERE idempotency_key = 'dune-match-001'"
                )
                conn.commit()
            finally:
                conn.close()

            st_after, h_after, d_after = _http_call(
                hub_port,
                "POST",
                "/api/v1/palace/remember",
                body={**payload, "body": "24시간 만료 이후 재사용"},
                headers={**base_hdr, "Idempotency-Key": "dune-match-001"},
            )
            self.assertEqual(st_after, 200)
            self.assertNotIn("x-idempotency-replayed", h_after)
            self.assertNotEqual(int(d_after["id"]), drawer_id)

            # Original superseded drawer & new drawer both persist permanently in `drawers`
            conn = sqlite3.connect(str(self.db_path))
            try:
                cnt_orig = conn.execute("SELECT COUNT(*) FROM drawers WHERE id = ?", (drawer_id,)).fetchone()[0]
                cnt_new = conn.execute("SELECT COUNT(*) FROM drawers WHERE id = ?", (new_id,)).fetchone()[0]
                self.assertEqual(cnt_orig, 1)
                self.assertEqual(cnt_new, 1)
            finally:
                conn.close()
        finally:
            daemon.stop()


if __name__ == "__main__":
    unittest.main()
