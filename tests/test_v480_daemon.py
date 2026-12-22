"""v4.8.0 (P1) Headless `loci-daemon`, Dual Listeners, `persona:model` API, and Studio Supervisor Tests."""

from __future__ import annotations

import ast
import http.client
import json
import socket
import sys
import tempfile
import time
import tkinter as tk
import unittest
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.persona_studio import PersonaStudioApp, parse_studio_args
from adapters.studio_hub_presenter import StudioHubQuarantinePresenter
from daemon import (
    DEFAULT_PID_FILENAME,
    DaemonInstanceLock,
    DaemonLockError,
    LociDaemon,
    probe_running_daemon,
    read_daemon_meta,
    run_wal_truncate_checkpoint,
)
from loci import (
    LocalHubConfigStore,
    MemoryPalace,
    NullStageHostProvider,
    PersonaStore,
    RemoteGatewayStore,
    SyncLedgerService,
)
from sidecars.loci_stage.server import LocalHubServerManager, RemoteGatewayManager, SidecarState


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
) -> Tuple[int, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        hdrs = dict(headers or {})
        raw: Optional[bytes] = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        try:
            parsed: Any = json.loads(text) if text.strip() else {}
        except Exception:
            parsed = text
        return int(resp.status), parsed
    finally:
        conn.close()


class _FakeTray:
    def __init__(self) -> None:
        self.running = True
        self.tooltip = ""

    def start(self) -> bool:
        self.running = True
        return True

    def stop(self) -> None:
        self.running = False

    def update_tooltip(self, tooltip: str) -> None:
        self.tooltip = tooltip

    def show_balloon(self, _title: str, _message: str) -> None:
        pass


class TestV480HeadlessDaemon(unittest.TestCase):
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
        store.save_persona(
            persona_id="angela",
            display_name="안젤라",
            specialty="아키텍처",
            prompt="# Angela",
            council_model="pro",
            council_effort="high",
            relations={"helena": {"address_as": "헬레나 님", "relation_note": "동료"}},
        )
        store.set_default_persona("angela")
        # Create palace.db so WAL checkpoint test has a live SQLite DB
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.remember(scope="shared", wing="test", room="init", title="seed", body="seed body")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_daemon_has_zero_gui_win32_ctypes_imports(self) -> None:
        forbidden = {"tkinter", "ctypes", "winreg", "winsound", "addons"}
        daemon_dir = ROOT_DIR / "daemon"
        violations = []
        for py_file in sorted(daemon_dir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        if top in forbidden:
                            violations.append(f"{py_file.name} -> {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".", 1)[0]
                    if top in forbidden:
                        violations.append(f"{py_file.name} -> {node.module}")
        self.assertEqual(violations, [], f"Forbidden daemon imports: {violations}")

    def test_cross_platform_file_lock_exclusivity(self) -> None:
        lock_path = self.data_dir / "test.lock"
        lock1 = DaemonInstanceLock(lock_path)
        lock2 = DaemonInstanceLock(lock_path)
        self.assertTrue(lock1.acquire())
        try:
            self.assertFalse(lock2.acquire())
            with self.assertRaises(DaemonLockError):
                with DaemonInstanceLock(lock_path):
                    pass
        finally:
            lock1.release()
        self.assertTrue(lock2.acquire())
        lock2.release()

    def test_daemon_dual_listeners_persona_model_api_standby_and_shutdown(self) -> None:
        hub_port = _free_port()
        rem_port = _free_port()
        rstore = RemoteGatewayStore(self.data_dir / "remote_gateway.json")
        rcfg = rstore.configure(enabled=True, host="127.0.0.1", port=rem_port)
        rem_tok = rcfg["token"]

        daemon = LociDaemon(
            data_dir=self.data_dir,
            personas_dir=self.personas_dir,
            addons_dir=self.addons_dir,
            hub_port=hub_port,
            remote_port=rem_port,
            env={"LOCI_BIND_HOST": "127.0.0.1"},
            hub_poll_interval=0.2,
            remote_poll_interval=0.2,
        )
        meta = daemon.start()
        try:
            admin_tok = daemon.hub_auth.get_admin_token()
            hub_tok = daemon.hub_auth.get_token()
            self.assertEqual(meta["hub_port"], hub_port)
            self.assertEqual(meta["remote_port"], rem_port)

            # Boot-token probe matches live daemon
            probed = probe_running_daemon(self.data_dir / DEFAULT_PID_FILENAME, admin_token=admin_tok)
            self.assertIsNotNone(probed)
            assert probed is not None
            self.assertEqual(probed["boot_token"], daemon.boot_token)

            # Second daemon on same data_dir is blocked by exclusive file lock
            d2 = LociDaemon(
                data_dir=self.data_dir,
                personas_dir=self.personas_dir,
                addons_dir=self.addons_dir,
                hub_port=_free_port(),
                remote_port=_free_port(),
            )
            with self.assertRaises(DaemonLockError):
                d2.start()

            # Remote listener stays alive with zero Antigravity sidecar & never mounts hub:admin
            st, hdata = _http_call(rem_port, "GET", "/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(hdata["mode"], "remote")

            rem_hdr = {"Host": f"127.0.0.1:{rem_port}", "Authorization": f"Bearer {rem_tok}"}
            st_ds, d_ds = _http_call(rem_port, "GET", "/api/daemon/status", headers=rem_hdr)
            self.assertEqual(st_ds, 403)
            self.assertEqual(d_ds["error"], "local_hub_only")
            st_sd, d_sd = _http_call(rem_port, "POST", "/api/daemon/shutdown", body={}, headers=rem_hdr)
            self.assertEqual(st_sd, 403)
            self.assertEqual(d_sd["error"], "local_hub_only")

            # Hub admin status requires dedicated admin_token
            st_no, _ = _http_call(hub_port, "GET", "/api/daemon/status", headers={"Host": f"127.0.0.1:{hub_port}"})
            self.assertEqual(st_no, 401)
            st_hub_tok, _ = _http_call(
                hub_port,
                "GET",
                "/api/daemon/status",
                headers={"Host": f"127.0.0.1:{hub_port}", "Authorization": f"Bearer {hub_tok}"},
            )
            self.assertEqual(st_hub_tok, 401)
            st_ok, d_ok = _http_call(
                hub_port,
                "GET",
                "/api/daemon/status",
                headers={"Host": f"127.0.0.1:{hub_port}", "X-Loci-Admin-Token": admin_tok},
            )
            self.assertEqual(st_ok, 200)
            self.assertTrue(d_ok["daemon_mode"])
            self.assertEqual(d_ok["boot_token"], daemon.boot_token)

            # RemoteGatewayManager yields quietly into standby when daemon owns remote port
            side_state = SidecarState(
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.addons_dir,
                auth_token="side-tok",
                host_provider=NullStageHostProvider(),
                remote_store=rstore,
            )
            rmgr = RemoteGatewayManager(side_state, port_override=rem_port, poll_interval=0.2)
            rmgr.reconcile_once()
            self.assertFalse(rmgr.is_listening)
            self.assertEqual(side_state._remote_role, "standby")
            rmgr.stop()

            # persona:model strict partial update API on remote preserves unrelated meta.json fields
            st_m1, m1 = _http_call(
                rem_port,
                "POST",
                "/api/personas/council-model",
                body={"persona_id": "angela", "council_model": "flash"},
                headers=rem_hdr,
            )
            self.assertEqual(st_m1, 200)
            self.assertEqual(m1["council_model"], "flash")
            self.assertEqual(m1["council_effort"], "high")

            st_m2, m2 = _http_call(
                rem_port,
                "POST",
                "/api/personas/council-model",
                body={"persona_id": "angela", "council_effort": "xhigh"},
                headers=rem_hdr,
            )
            self.assertEqual(st_m2, 200)
            self.assertEqual(m2["council_model"], "flash")
            self.assertEqual(m2["council_effort"], "xhigh")

            meta_after = json.loads((self.personas_dir / "angela" / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta_after["specialty"], "아키텍처")
            self.assertEqual(meta_after["relations"]["helena"]["address_as"], "헬레나 님")

            # Validation errors: empty update 400, invalid effort 400, unknown persona 404
            st_empty, _ = _http_call(rem_port, "POST", "/api/personas/council-model", body={"persona_id": "angela"}, headers=rem_hdr)
            self.assertEqual(st_empty, 400)
            st_bad_eff, _ = _http_call(
                rem_port,
                "POST",
                "/api/personas/council-model",
                body={"persona_id": "angela", "council_effort": "invalid_effort"},
                headers=rem_hdr,
            )
            self.assertEqual(st_bad_eff, 400)
            st_404, _ = _http_call(
                rem_port,
                "POST",
                "/api/personas/council-model",
                body={"persona_id": "nobody", "council_model": "pro"},
                headers=rem_hdr,
            )
            self.assertEqual(st_404, 404)

            # Studio presenter prefers hub:admin HTTP API when daemon is online
            with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                svc = SyncLedgerService(palace)
                svc.stage_turn(source_app="risuai", chat_id="p1-q", turn_index=0, origin_mode="rp_guest", ooc_companion_id="angela")
                comm = svc.commit_turn(
                    source_app="risuai",
                    chat_id="p1-q",
                    turn_index=0,
                    msg_uid="m-p1",
                    speaker_char_id="rp",
                    raw_text="여는 태그 누락</loci_ooc>",
                )
                qid = int(comm["quarantine_id"])

            presenter = StudioHubQuarantinePresenter(
                db_path=self.db_path,
                personas_dir=self.personas_dir,
                hub_host="127.0.0.1",
                hub_port=hub_port,
                token_store=daemon.hub_auth,
            )
            snap = presenter.load_snapshot_sync()
            self.assertEqual(snap["source_mode"], "hub_admin_api")
            self.assertEqual(snap["pending_count"], 1)

            self.assertTrue(presenter.request_resolve_quarantine(qid, action="discard"))
            done_evts = []
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not done_evts:
                done_evts.extend(presenter.drain_events())
                time.sleep(0.02)
            self.assertEqual(done_evts[0].kind, "action_done")
            self.assertEqual(done_evts[0].payload["snapshot"]["pending_count"], 0)

            old_tok = daemon.hub_auth.get_token()
            self.assertTrue(presenter.request_rotate_token())
            rot_evts = []
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not rot_evts:
                rot_evts.extend(presenter.drain_events())
                time.sleep(0.02)
            self.assertEqual(rot_evts[0].kind, "action_done")
            self.assertNotEqual(rot_evts[0].payload["token"], old_tok)
            presenter.close()

            # Empty boot_token from a non-daemon sidecar MUST NOT pass probe_running_daemon
            fake_meta = self.data_dir / "fake_pid.json"
            fake_meta.write_text(
                json.dumps(
                    {
                        "pid": 99999,
                        "boot_token": "expected-boot-123",
                        "hub_host": "127.0.0.1",
                        "hub_port": hub_port,
                    }
                ),
                encoding="utf-8",
            )
            self.assertIsNone(probe_running_daemon(fake_meta, admin_token=admin_tok))

            # Graceful shutdown via HTTP triggers WAL truncate & PID cleanup
            st_stop, d_stop = _http_call(
                hub_port,
                "POST",
                "/api/daemon/shutdown",
                body={},
                headers={"Host": f"127.0.0.1:{hub_port}", "X-Loci-Admin-Token": admin_tok},
            )
            self.assertEqual(st_stop, 200)
            self.assertTrue(d_stop["stopping"])
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and daemon.running:
                time.sleep(0.05)
            self.assertFalse(daemon.running)
            self.assertIsNone(read_daemon_meta(self.data_dir / DEFAULT_PID_FILENAME))
            self.assertTrue(run_wal_truncate_checkpoint(self.db_path))
        finally:
            daemon.stop()

    def test_sidecar_first_startup_yields_ports_to_late_loci_daemon(self) -> None:
        hub_port = _free_port()
        rem_port = _free_port()
        hstore = LocalHubConfigStore(self.data_dir / "local_hub.json")
        hcfg = hstore.load()
        hcfg["port"] = hub_port
        (self.data_dir / "local_hub.json").write_text(json.dumps(hcfg, indent=2), encoding="utf-8")
        rstore = RemoteGatewayStore(self.data_dir / "remote_gateway.json")
        rstore.configure(enabled=True, host="127.0.0.1", port=rem_port)
        admin_tok = hstore.get_admin_token()

        # 1. Sidecar starts FIRST and grabs both hub & remote ports
        side_state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.addons_dir,
            auth_token="sidecar-first-tok",
            host_provider=NullStageHostProvider(),
            hub_auth_store=hstore,
            remote_store=rstore,
        )
        side_hub = LocalHubServerManager(side_state, primary_port=0, poll_interval=0.2, yield_to_daemon=True)
        side_rem = RemoteGatewayManager(side_state, poll_interval=0.2, yield_to_daemon=True)
        self.assertEqual(side_hub.start(), "managed")
        side_rem.start()
        self.assertTrue(side_rem.is_listening)

        # 2. Late loci-daemon starts; sidecar MUST yield both ports automatically
        daemon = LociDaemon(
            data_dir=self.data_dir,
            personas_dir=self.personas_dir,
            addons_dir=self.addons_dir,
            hub_port=None,
            remote_port=None,
            hub_poll_interval=0.2,
            remote_poll_interval=0.2,
        )
        daemon.start()
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if (
                    not side_hub.is_listening
                    and not side_rem.is_listening
                    and daemon.state is not None
                    and daemon.state._hub_role == "managed"
                    and daemon.state._remote_role == "active"
                ):
                    break
                time.sleep(0.05)

            self.assertFalse(side_hub.is_listening)
            self.assertFalse(side_rem.is_listening)
            self.assertEqual(side_state._hub_role, "standby")
            self.assertEqual(side_state._remote_role, "standby")

            st, d_stat = _http_call(
                hub_port,
                "GET",
                "/api/daemon/status",
                headers={"Host": f"127.0.0.1:{hub_port}", "X-Loci-Admin-Token": admin_tok},
            )
            self.assertEqual(st, 200)
            self.assertTrue(d_stat["daemon_mode"])
            self.assertEqual(d_stat["boot_token"], daemon.boot_token)
            self.assertEqual(d_stat["hub_role"], "managed")
            self.assertEqual(d_stat["remote_role"], "active")
        finally:
            daemon.stop()
            side_hub.stop()
            side_rem.stop()

    def test_studio_rollback_flag_and_dual_quit_tray_menu(self) -> None:
        self.assertFalse(parse_studio_args([]).no_daemon)
        self.assertTrue(parse_studio_args(["--no-daemon"]).no_daemon)

        hub_port = _free_port()
        rem_port = _free_port()
        hub_store = LocalHubConfigStore(self.data_dir / "local_hub.json")
        cfg = hub_store.load()
        cfg["port"] = hub_port
        (self.data_dir / "local_hub.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        RemoteGatewayStore(self.data_dir / "remote_gateway.json").configure(
            enabled=True,
            host="127.0.0.1",
            port=rem_port,
        )

        launcher = self.root / "persona_studio.pyw"
        launcher.write_text("# dummy\n", encoding="utf-8")
        tray = _FakeTray()
        root = tk.Tk()
        root.withdraw()
        app: Optional[PersonaStudioApp] = None
        try:
            app = PersonaStudioApp(
                root,
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.addons_dir,
                enable_tray=True,
                start_in_tray=True,
                tray_controller=tray,
                launcher_path=launcher,
                start_local_hub=True,
                use_daemon=True,
            )
            root.update_idletasks()
            self.assertIsNotNone(app._local_hub_mgr)
            self.assertTrue(app._local_hub_mgr.is_listening)
            self.assertIn(f"Hub :{hub_port}", tray.tooltip)

            labels = [item.label for item in app._build_tray_menu_items()]
            self.assertIn("트레이 종료 · 데몬 유지", labels)
            self.assertIn("완전 종료 (트레이 + 데몬)", labels)

            # Detach leaving daemon running
            app.quit_app(keep_daemon=True)
            app = None
            admin_tok = hub_store.get_admin_token()
            live = probe_running_daemon(self.data_dir / DEFAULT_PID_FILENAME, admin_token=admin_tok, timeout=1.0)
            self.assertIsNotNone(live)

            # Remote port remains alive after Studio tray exited
            st_rem, rem_data = _http_call(rem_port, "GET", "/healthz")
            self.assertEqual(st_rem, 200)
            self.assertEqual(rem_data["mode"], "remote")

            # Cleanly shut down detached daemon
            req = urllib.request.Request(
                f"http://127.0.0.1:{hub_port}/api/daemon/shutdown",
                data=b"{}",
                method="POST",
                headers={
                    "Host": f"127.0.0.1:{hub_port}",
                    "Content-Type": "application/json",
                    "X-Loci-Admin-Token": admin_tok,
                },
            )
            with urllib.request.urlopen(req, timeout=2.0) as r:
                self.assertEqual(r.status, 200)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and (self.data_dir / DEFAULT_PID_FILENAME).exists():
                time.sleep(0.05)
            self.assertFalse((self.data_dir / DEFAULT_PID_FILENAME).exists())
        finally:
            if app is not None:
                app.quit_app(keep_daemon=False)
            try:
                root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
