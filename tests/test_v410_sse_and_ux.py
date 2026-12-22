"""v4.10.0 (P3) Stdlib SSE Event Bus, Semaphore Cap, Resync, 6-State UX, and Read-Only Grace Tests."""

from __future__ import annotations

import ast
import http.client
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from daemon import LociDaemon
from loci import (
    ALL_SCOPES,
    NullStageHostProvider,
    PersonaStore,
    REMOTE_DEFAULT_SCOPES,
    RemoteGatewayStore,
    authorize_route,
)
from sidecars.loci_stage.server import SidecarState, create_server
from sidecars.loci_stage.sse import (
    DEFAULT_SSE_KEEPALIVE_SEC,
    SSEEventBus,
    parse_last_event_id,
    parse_sse_keepalive_sec,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _read_until_token(sock: socket.socket, needle: bytes, timeout: float = 3.0) -> bytes:
    sock.settimeout(0.5)
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline:
        if needle in buf:
            break
        try:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
        except socket.timeout:
            continue
    return bytes(buf)


def _open_raw_sse(
    port: int,
    *,
    headers: Optional[Dict[str, str]] = None,
    query: str = "",
) -> Tuple[socket.socket, bytes]:
    sock = socket.create_connection(("127.0.0.1", port), timeout=4.0)
    path = f"/api/events{query}"
    req_lines = [f"GET {path} HTTP/1.1", f"Host: 127.0.0.1:{port}"]
    for k, v in (headers or {}).items():
        req_lines.append(f"{k}: {v}")
    req_lines.append("Connection: close")
    raw = ("\r\n".join(req_lines) + "\r\n\r\n").encode("utf-8")
    sock.sendall(raw)
    initial = _read_until_token(sock, b"\n\n", timeout=3.0)
    # Wait briefly for immediate `: connected ...` SSE preamble flush after HTTP headers
    if b": connected " not in initial:
        initial += _read_until_token(sock, b": connected ", timeout=2.0)
    return sock, initial


class TestV410SSEAndUX(unittest.TestCase):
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
        store.save_persona(persona_id="helena", display_name="헬레나", prompt="# Helena")
        store.set_default_persona("angela")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_sse_module_purity_and_route_authorization(self) -> None:
        sse_path = ROOT_DIR / "sidecars" / "loci_stage" / "sse.py"
        tree = ast.parse(sse_path.read_text(encoding="utf-8"), filename=str(sse_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name.split(".", 1)[0], "addons")
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotEqual(node.module.split(".", 1)[0], "addons")

        self.assertEqual(DEFAULT_SSE_KEEPALIVE_SEC, 20.0)
        self.assertEqual(parse_sse_keepalive_sec({}), 20.0)
        self.assertEqual(parse_sse_keepalive_sec({"LOCI_SSE_KEEPALIVE_SEC": "15"}), 15.0)
        self.assertEqual(parse_sse_keepalive_sec({"LOCI_SSE_KEEPALIVE_SEC": "bad"}), 20.0)
        self.assertEqual(parse_last_event_id("abc123:42"), ("abc123", 42))
        self.assertEqual(parse_last_event_id("broken"), (None, None))

        # Remote default scopes allow /api/events; hub listener MUST block it with 403
        self.assertTrue(authorize_route("remote", "GET", "/api/events", granted_scopes=REMOTE_DEFAULT_SCOPES)["ok"])
        hub_chk = authorize_route("hub", "GET", "/api/events", granted_scopes=ALL_SCOPES)
        self.assertFalse(hub_chk["ok"])
        self.assertEqual(hub_chk["status"], 403)
        self.assertEqual(hub_chk["error"], "hub_route_not_allowed")

    def test_sse_headers_keepalive_semaphore_cap_replay_resync_and_shutdown(self) -> None:
        bus = SSEEventBus(keepalive_sec=0.35, max_clients=2, history_size=10, epoch="ep001")
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.addons_dir,
            auth_token="sse-tok",
            host_provider=NullStageHostProvider(),
            sse_bus=bus,
        )
        rstore = RemoteGatewayStore(self.data_dir / "remote_gateway.json")
        rem_tok = rstore.configure(enabled=True, host="127.0.0.1", port=_free_port())["token"]
        state.remote_store = rstore

        srv_rem, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="remote")
        rem_port = int(srv_rem.server_address[1])
        t_rem = threading.Thread(target=srv_rem.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t_rem.start()

        srv_hub, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="hub")
        hub_port = int(srv_hub.server_address[1])
        t_hub = threading.Thread(target=srv_hub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t_hub.start()

        open_socks: List[socket.socket] = []
        try:
            # 1. Unauthenticated remote /api/events -> 401; hub /api/events -> 403
            c = http.client.HTTPConnection("127.0.0.1", rem_port, timeout=3)
            c.request("GET", "/api/events")
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 401)
            c.close()

            ch = http.client.HTTPConnection("127.0.0.1", hub_port, timeout=3)
            ch.request("GET", "/api/events", headers={"Host": f"127.0.0.1:{hub_port}"})
            rh = ch.getresponse()
            rh.read()
            self.assertEqual(rh.status, 403)
            ch.close()

            rem_hdr = {"Authorization": f"Bearer {rem_tok}"}

            # 2. First connection: verify required headers, immediate flush, and no compression
            s1, init1 = _open_raw_sse(rem_port, headers=rem_hdr)
            open_socks.append(s1)
            init1_low = init1.lower()
            self.assertIn(b"200 ok", init1_low)
            self.assertIn(b"content-type: text/event-stream", init1_low)
            self.assertIn(b"cache-control: no-cache, no-transform", init1_low)
            self.assertIn(b"x-accel-buffering: no", init1_low)
            self.assertNotIn(b"content-encoding:", init1_low)
            self.assertIn(b": connected ep001:0", init1)

            # Keepalive arrives cleanly within ~keepalive_sec
            ka = _read_until_token(s1, b": keepalive", timeout=2.0)
            self.assertIn(b": keepalive", ka)

            # Publish persona_switch event and verify live push
            state.switch_persona("helena")
            pushed = _read_until_token(s1, b"event: snapshot", timeout=2.0)
            pushed += _read_until_token(s1, b"persona_switch", timeout=1.0)
            self.assertIn(b"id: ep001:1", pushed)
            self.assertIn(b"persona_switch", pushed)

            # 3. Second connection fills semaphore (max_clients=2); third gets 503 polling downgrade
            s2, _init2 = _open_raw_sse(rem_port, headers={**rem_hdr, "Last-Event-ID": "old_epoch:99"})
            open_socks.append(s2)
            resync_buf = _init2 + _read_until_token(s2, b"event: resync", timeout=2.0)
            self.assertIn(b"event: resync", resync_buf)
            self.assertIn(b"epoch_mismatch", resync_buf)

            c3 = http.client.HTTPConnection("127.0.0.1", rem_port, timeout=3)
            c3.request("GET", "/api/events", headers=rem_hdr)
            r3 = c3.getresponse()
            body3 = json.loads(r3.read().decode("utf-8"))
            c3.close()
            self.assertEqual(r3.status, 503)
            self.assertEqual(body3["error"], "sse_capacity_exceeded")
            self.assertEqual(body3["fallback"], "polling")

            # 4. Closing one slot allows replay from valid Last-Event-ID
            s2.close()
            open_socks.remove(s2)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and bus.status()["active_clients"] >= 2:
                time.sleep(0.05)

            state.publish_snapshot_event("replay_item_2")
            state.publish_snapshot_event("replay_item_3")
            s3, init3 = _open_raw_sse(rem_port, headers={**rem_hdr, "Last-Event-ID": "ep001:1"})
            open_socks.append(s3)
            replay_buf = init3 + _read_until_token(s3, b"replay_item_3", timeout=2.0)
            self.assertIn(b"id: ep001:2", replay_buf)
            self.assertIn(b"replay_item_2", replay_buf)
            self.assertIn(b"id: ep001:3", replay_buf)
            self.assertIn(b"replay_item_3", replay_buf)

            # 5. Buffer overflow triggers `event: resync`
            for idx in range(15):
                bus.publish("snapshot", {"idx": idx})
            mode, _missed, reason = bus.replay_or_resync("ep001:1")
            self.assertEqual(mode, "resync")
            self.assertEqual(reason, "buffer_overflow")

            # 6. Deterministic close wakes all active SSE handlers immediately
            t0 = time.monotonic()
            bus.close()
            srv_rem.shutdown()
            srv_hub.shutdown()
            self.assertLess(time.monotonic() - t0, 3.0)
        finally:
            bus.close()
            for sk in open_socks:
                try:
                    sk.close()
                except OSError:
                    pass
            try:
                srv_rem.shutdown()
            except Exception:
                pass
            try:
                srv_hub.shutdown()
            except Exception:
                pass
            srv_rem.server_close()
            srv_hub.server_close()

    def test_daemon_shutdown_unblocks_live_sse_client(self) -> None:
        hub_port = _free_port()
        rem_port = _free_port()
        rstore = RemoteGatewayStore(self.data_dir / "remote_gateway.json")
        rem_tok = rstore.configure(enabled=True, host="127.0.0.1", port=rem_port)["token"]

        daemon = LociDaemon(
            data_dir=self.data_dir,
            personas_dir=self.personas_dir,
            addons_dir=self.addons_dir,
            hub_port=hub_port,
            remote_port=rem_port,
            env={"LOCI_BIND_HOST": "127.0.0.1", "LOCI_SSE_KEEPALIVE_SEC": "20"},
        )
        daemon.start()
        sock: Optional[socket.socket] = None
        try:
            sock, init = _open_raw_sse(rem_port, headers={"Authorization": f"Bearer {rem_tok}"})
            self.assertIn(b"200 OK", init)
            # Client disconnect MUST release semaphore slot promptly even with 20s keepalive
            sock.close()
            sock = None
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and daemon.state is not None and daemon.state.sse_bus.status()["active_clients"] > 0:
                time.sleep(0.05)
            assert daemon.state is not None
            self.assertEqual(daemon.state.sse_bus.status()["active_clients"], 0)

            sock, init2 = _open_raw_sse(rem_port, headers={"Authorization": f"Bearer {rem_tok}"})
            self.assertIn(b"200 OK", init2)
            t0 = time.monotonic()
            daemon.stop()
            self.assertLess(time.monotonic() - t0, 4.0)
            self.assertFalse(daemon.running)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            daemon.stop()

    def test_frontend_app_js_syntax_broadcast_channel_and_6_states(self) -> None:
        app_js = ROOT_DIR / "sidecars" / "loci_stage" / "web" / "app.js"
        src = app_js.read_text(encoding="utf-8")
        for marker in (
            "BroadcastChannel",
            "EventSource",
            "SSE_OPEN_TIMEOUT_MS",
            "sse_degraded_polling",
            "bridge_disconnected",
            "token_expired",
            "doze_resume",
            "scope_denied",
            "daemon_down",
            "event" if False else "resync",
        ):
            self.assertIn(marker, src, f"Missing marker in app.js: {marker}")

        index_html = (ROOT_DIR / "sidecars" / "loci_stage" / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="conn-pill"', index_html)
        self.assertIn('aria-live="polite"', index_html)

        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run([node_bin, "--check", str(app_js)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    @unittest.skipUnless((ROOT_DIR / "addons" / "dune_ai" / "bridge.py").is_file(), "personal dune_ai addon not installed")
    def test_dune_ai_http_only_bridge_zero_wal_access(self) -> None:
        from addons.dune_ai.bridge import DuneMemoryBridge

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
            bridge = DuneMemoryBridge(
                db_path=self.db_path,
                personas_dir=self.personas_dir,
                hub_url=f"http://127.0.0.1:{hub_port}",
                hub_token=daemon.hub_auth.get_token(),
            )
            self.assertFalse(hasattr(bridge, "readonly_wal"))
            msg = bridge.remember_tool(
                "angela",
                title="듄 HTTP 전용 쓰기 테스트",
                body="Idempotency-Key HTTP API만 거쳐 저장됩니다.",
                wing="dune",
                room="matches",
                idempotency_key="dune-http-only-01",
            )
            self.assertIn("장기 기억 저장 완료", msg)
            # Replay same key returns identical drawer id
            msg2 = bridge.remember_tool(
                "angela",
                title="듄 HTTP 전용 쓰기 테스트",
                body="Idempotency-Key HTTP API만 거쳐 저장됩니다.",
                wing="dune",
                room="matches",
                idempotency_key="dune-http-only-01",
            )
            self.assertEqual(msg, msg2)
            wake_txt = bridge.build_wakeup_prompt("angela", max_chars=900)
            self.assertTrue(bool(wake_txt))
            recalled = bridge.recall_tool("angela", query="HTTP 전용", wing="dune")
            self.assertIn("듄 HTTP 전용 쓰기 테스트", recalled)
        finally:
            daemon.stop()


if __name__ == "__main__":
    unittest.main()
