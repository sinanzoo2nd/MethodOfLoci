"""Tests for Persona Studio Windows auto-startup, low-memory tray mode, and portrait cache purge."""

from __future__ import annotations

import base64
import sys
import tempfile
import tkinter as tk
import unittest
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.persona_studio import PersonaStudioApp, parse_studio_args
from adapters.studio_system import (
    IS_WINDOWS,
    SingleInstanceGuard,
    StartupManager,
    Win32TrayController,
    WinRegBackend,
    build_startup_command,
    get_process_rss_kb,
    has_windows_shell_tray,
    normalize_studio_settings,
    resolve_pythonw_executable,
    trim_process_memory,
)
from loci import PersonaStore

TINY_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


class InMemoryRegistryBackend:
    """In-memory fake HKCU registry backend for deterministic StartupManager tests."""

    def __init__(self) -> None:
        self.values: Dict[Tuple[str, str], str] = {}

    def read_value(self, subkey: str, name: str) -> Optional[str]:
        return self.values.get((subkey, name))

    def write_value(self, subkey: str, name: str, value: str) -> None:
        self.values[(subkey, name)] = value

    def delete_value(self, subkey: str, name: str) -> bool:
        return self.values.pop((subkey, name), None) is not None


class FakeTrayController:
    """Thread-free fake tray controller recording lifecycle calls for headless Tk tests."""

    def __init__(self, *, start_succeeds: bool = True) -> None:
        self.start_succeeds = start_succeeds
        self.running = False
        self.start_calls = 0
        self.stop_calls = 0
        self.tooltip = ""
        self.balloons: List[Tuple[str, str]] = []

    def start(self) -> bool:
        self.start_calls += 1
        self.running = self.start_succeeds
        return self.start_succeeds

    def stop(self) -> None:
        self.stop_calls += 1
        self.running = False

    def update_tooltip(self, tooltip: str) -> None:
        self.tooltip = tooltip

    def show_balloon(self, title: str, message: str) -> None:
        self.balloons.append((title, message))


class TestStudioStartupAndLowMemoryTray(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root_dir = Path(self.tmp_dir.name)
        self.personas_dir = self.root_dir / "personas"
        self.db_path = self.root_dir / "data" / "palace.db"
        self.empty_addons_dir = self.root_dir / "empty_addons"
        self.empty_addons_dir.mkdir(parents=True, exist_ok=True)
        self.launcher_path = self.root_dir / "persona_studio.pyw"
        self.launcher_path.write_text("# dummy launcher\n", encoding="utf-8")

        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        self.store.save_persona(persona_id="nova", display_name="노바", prompt="# Role: Nova")
        self.store.save_persona(persona_id="vega", display_name="베가", prompt="# Role: Vega")
        self.store.set_default_persona("nova")

        gif_src = self.root_dir / "nova.gif"
        gif_src.write_bytes(TINY_GIF)
        png_src = self.root_dir / "vega.png"
        png_src.write_bytes(TINY_PNG)
        self.store.set_avatar("nova", gif_src)
        self.store.set_avatar("vega", png_src)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_startup_manager_command_and_registry_lifecycle(self) -> None:
        fake_py_dir = self.root_dir / "pybin"
        fake_py_dir.mkdir(parents=True, exist_ok=True)
        fake_python = fake_py_dir / "python.exe"
        fake_pythonw = fake_py_dir / "pythonw.exe"
        fake_python.write_bytes(b"")
        fake_pythonw.write_bytes(b"")

        resolved = resolve_pythonw_executable(str(fake_python))
        self.assertEqual(Path(resolved), fake_pythonw)

        cmd_tray = build_startup_command(self.launcher_path, python_exe=str(fake_python), start_in_tray=True)
        self.assertTrue(cmd_tray.endswith(" --tray"))
        self.assertIn("pythonw.exe", cmd_tray)
        self.assertIn(str(self.launcher_path.resolve()), cmd_tray)

        cmd_window = build_startup_command(self.launcher_path, python_exe=str(fake_python), start_in_tray=False)
        self.assertFalse(cmd_window.endswith("--tray"))

        backend = InMemoryRegistryBackend()
        mgr = StartupManager(
            launcher_path=self.launcher_path,
            backend=backend,
            python_exe=str(fake_python),
        )
        self.assertTrue(mgr.supported)
        self.assertFalse(mgr.is_enabled())
        self.assertIsNone(mgr.get_registered_command())

        written = mgr.set_enabled(True, start_in_tray=True)
        self.assertEqual(written, cmd_tray)
        self.assertTrue(mgr.is_enabled())
        self.assertEqual(mgr.get_registered_command(), cmd_tray)

        # Updating start_in_tray updates the command cleanly
        written2 = mgr.set_enabled(True, start_in_tray=False)
        self.assertEqual(written2, cmd_window)
        self.assertEqual(mgr.get_registered_command(), cmd_window)

        # Disabling removes the key and is idempotent
        self.assertIsNone(mgr.set_enabled(False))
        self.assertFalse(mgr.is_enabled())
        self.assertIsNone(mgr.set_enabled(False))

        # Read-only probe against real WinRegBackend with nonexistent key never mutates registry
        if IS_WINDOWS:
            nonexistent = f"MethodOfLoci_NonExistent_{uuid.uuid4().hex}"
            self.assertIsNone(WinRegBackend().read_value(mgr.subkey, nonexistent))

    def test_parse_studio_args_and_config_preservation(self) -> None:
        self.assertFalse(parse_studio_args([]).tray)
        self.assertFalse(parse_studio_args([]).no_tray)
        self.assertTrue(parse_studio_args(["--tray"]).tray)
        self.assertTrue(parse_studio_args(["--minimized"]).tray)
        self.assertTrue(parse_studio_args(["--no-tray"]).no_tray)
        self.assertFalse(parse_studio_args([]).no_local_hub)
        self.assertTrue(parse_studio_args(["--no-local-hub"]).no_local_hub)

        norm = normalize_studio_settings({"minimize_to_tray": False})
        self.assertFalse(norm["minimize_to_tray"])
        self.assertTrue(norm["close_to_tray"])
        self.assertTrue(norm["start_in_tray"])

        cfg = self.store.load_config()
        cfg["addons"]["sample"] = {"path": "C:/test"}
        cfg["studio"] = {"minimize_to_tray": True, "close_to_tray": False, "start_in_tray": True}
        self.store.save_config(cfg)

        reloaded = self.store.load_config()
        self.assertEqual(reloaded["addons"]["sample"]["path"], "C:/test")
        self.assertEqual(reloaded["studio"]["close_to_tray"], False)

    def test_low_memory_tray_purges_portrait_cache_and_restores_lazily(self) -> None:
        backend = InMemoryRegistryBackend()
        startup_mgr = StartupManager(launcher_path=self.launcher_path, backend=backend)
        tray = FakeTrayController()

        root = tk.Tk()
        root.withdraw()
        try:
            app = PersonaStudioApp(
                root,
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.empty_addons_dir,
                enable_tray=True,
                start_in_tray=False,
                startup_manager=startup_mgr,
                tray_controller=tray,
                launcher_path=self.launcher_path,
            )
            root.update_idletasks()
            self.assertTrue(tray.running)
            self.assertIn("노바", tray.tooltip)

            # Visit both personas so portrait cache holds 2 entries
            app.load_persona("vega")
            app.load_persona("nova")
            stats_loaded = app.portrait_card.memory_stats()  # type: ignore[union-attr]
            self.assertEqual(stats_loaded["cached_entries"], 2)
            self.assertGreaterEqual(stats_loaded["cached_frames"], 2)
            self.assertFalse(stats_loaded["suspended"])

            # Pruning inactive cache keeps only active persona
            removed_inactive = app.portrait_card.prune_inactive_cache()  # type: ignore[union-attr]
            self.assertGreaterEqual(removed_inactive, 1)
            self.assertEqual(app.portrait_card.memory_stats()["cached_entries"], 1)  # type: ignore[union-attr]

            # Entering low-memory tray mode purges all portrait frames & cancels animation
            res = app.enter_tray_mode(notify_first_time=True)
            self.assertTrue(res["ok"])
            self.assertGreaterEqual(res["released_frames"], 1)
            self.assertTrue(app._in_tray)
            self.assertEqual(len(tray.balloons), 1)

            stats_tray = app.portrait_card.memory_stats()  # type: ignore[union-attr]
            self.assertEqual(stats_tray["cached_entries"], 0)
            self.assertEqual(stats_tray["cached_frames"], 0)
            self.assertEqual(stats_tray["active_frames"], 0)
            self.assertTrue(stats_tray["suspended"])
            self.assertFalse(stats_tray["playing"])

            # Quick-switching persona while in tray updates SSOT + tooltip without decoding portraits
            app._tray_quick_switch("vega")
            self.assertEqual(self.store.load_config()["default_persona"], "vega")
            self.assertIn("베가", tray.tooltip)
            self.assertEqual(app.portrait_card.memory_stats()["cached_frames"], 0)  # type: ignore[union-attr]

            # Dynamic tray menu reflects checked active persona and startup toggle
            menu_items = list(app._build_tray_menu_items())
            quick_sub = next(item for item in menu_items if item.children)
            checked_labels = [ch.label for ch in quick_sub.children if ch.checked]
            self.assertEqual(len(checked_labels), 1)
            self.assertIn("vega", checked_labels[0])

            # Toggle startup from tray updates registry backend
            app._toggle_startup_from_tray()
            self.assertTrue(startup_mgr.is_enabled())

            # Restoring from tray switches editor to pending persona and reloads portrait lazily
            app.restore_from_tray()
            self.assertFalse(app._in_tray)
            self.assertEqual(app.current_id, "vega")
            stats_restored = app.portrait_card.memory_stats()  # type: ignore[union-attr]
            self.assertFalse(stats_restored["suspended"])
            self.assertEqual(stats_restored["cached_entries"], 1)
            self.assertEqual(stats_restored["active_frames"], 1)

            # Opening system settings modal renders cleanly
            modal = app._open_system_settings_modal()
            root.update_idletasks()
            self.assertTrue(modal.winfo_exists())
            modal.destroy()

            # Close button with close_to_tray=True hides to tray instead of quitting
            app._on_window_close()
            self.assertTrue(app._in_tray)
            self.assertFalse(app._quitting)

            # Close button with close_to_tray=False triggers full quit and stops tray
            app.restore_from_tray()
            app._save_studio_settings({"close_to_tray": False})
            app._on_window_close()
            self.assertTrue(app._quitting)
            self.assertFalse(tray.running)
            self.assertGreaterEqual(tray.stop_calls, 1)
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_start_in_tray_boots_with_zero_portrait_frames(self) -> None:
        tray = FakeTrayController()
        root = tk.Tk()
        root.withdraw()
        try:
            app = PersonaStudioApp(
                root,
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.empty_addons_dir,
                enable_tray=True,
                start_in_tray=True,
                tray_controller=tray,
                launcher_path=self.launcher_path,
            )
            root.update_idletasks()
            self.assertTrue(app._in_tray)
            self.assertTrue(tray.running)
            stats = app.portrait_card.memory_stats()  # type: ignore[union-attr]
            self.assertTrue(stats["suspended"])
            self.assertEqual(stats["cached_entries"], 0)
            self.assertEqual(stats["cached_frames"], 0)
            self.assertEqual(stats["active_frames"], 0)
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_external_sidecar_switch_auto_syncs_and_protects_unsaved_edits(self) -> None:
        import time

        tray = FakeTrayController()
        root = tk.Tk()
        root.withdraw()
        try:
            app = PersonaStudioApp(
                root,
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.empty_addons_dir,
                enable_tray=True,
                start_in_tray=False,
                tray_controller=tray,
                launcher_path=self.launcher_path,
            )
            root.update_idletasks()
            self.assertEqual(app.current_id, "nova")

            # 1. External switch while clean -> Studio automatically switches & updates tooltip
            time.sleep(0.02)
            self.store.set_default_persona("vega")
            self.assertTrue(app.poll_external_changes())
            self.assertEqual(app.current_id, "vega")
            self.assertIn("베가", tray.tooltip)

            # 2. External switch while editor has unsaved edits -> keeps draft, updates badges/tooltip
            app.txt_prompt.insert("1.0", "UNSAVED DRAFT ")
            time.sleep(0.02)
            self.store.set_default_persona("nova")
            self.assertTrue(app.poll_external_changes())
            self.assertEqual(app.current_id, "vega")
            self.assertIn("UNSAVED DRAFT", app.txt_prompt.get("1.0", tk.END))
            self.assertIn("노바", tray.tooltip)

            # 3. External switch while in low-memory tray -> keeps 0 portrait frames until restore
            app.enter_tray_mode()
            self.assertEqual(app.portrait_card.memory_stats()["cached_frames"], 0)  # type: ignore[union-attr]
            time.sleep(0.02)
            self.store.set_default_persona("vega")
            self.assertTrue(app.poll_external_changes())
            self.assertEqual(app.portrait_card.memory_stats()["cached_frames"], 0)  # type: ignore[union-attr]
            self.assertIn("베가", tray.tooltip)

            app.restore_from_tray()
            self.assertEqual(app.current_id, "vega")
            self.assertEqual(app.portrait_card.memory_stats()["active_frames"], 1)  # type: ignore[union-attr]

            # 4. External edit to prompt.md & addons/antigravity.md must NOT be misclassified as unsaved draft
            time.sleep(0.02)
            self.store.save_persona(
                persona_id="vega",
                display_name="베가",
                aliases=["vega", "베가"],
                description="테스트 페르소나 2",
                l0_summary="베가 L0",
                prompt="# Role: Vega External Updated",
                addons={"antigravity": "# External Antigravity Rule"},
            )
            self.assertFalse(app._has_unsaved_edits())
            self.assertTrue(app.poll_external_changes())
            self.assertIn("Vega External Updated", app.txt_prompt.get("1.0", tk.END))
        finally:
            try:
                app.quit_app()
            except Exception:
                pass
            try:
                root.destroy()
            except Exception:
                pass

    @unittest.skipUnless(IS_WINDOWS, "Win32 native tray and mutex smoke test requires Windows")
    def test_win32_tray_mutex_and_memory_trim_smoke(self) -> None:
        # 1. SingleInstanceGuard mutual exclusion
        mutex_name = f"Local\\MethodOfLoci_TestMutex_{uuid.uuid4().hex}"
        cls_name = f"MethodOfLoci_TestTray_{uuid.uuid4().hex}"
        g1 = SingleInstanceGuard(mutex_name=mutex_name, window_class=cls_name)
        g2 = SingleInstanceGuard(mutex_name=mutex_name, window_class=cls_name)
        try:
            self.assertTrue(g1.acquire())
            self.assertFalse(g2.acquire())
        finally:
            g1.release()
            g2.release()
        self.assertTrue(g2.acquire())
        g2.release()

        # 2. Memory trim & RSS probe
        rss_before = get_process_rss_kb()
        self.assertIsNotNone(rss_before)
        self.assertGreater(rss_before or 0, 0)
        self.assertTrue(trim_process_memory())

        # 3. Native Win32 tray message loop + SingleInstance wake signal (WM_SHOW_STUDIO)
        import threading

        ico = ROOT_DIR / "assets" / "icon.ico"
        woke = threading.Event()
        has_shell = has_windows_shell_tray()
        tray = Win32TrayController(
            tooltip="Method of Loci Test",
            icon_path=ico if ico.is_file() else None,
            window_class=cls_name,
            on_activate=woke.set,
            allow_deferred_taskbar=not has_shell,
        )
        try:
            started = tray.start(timeout=3.0)
            self.assertTrue(started)
            self.assertTrue(tray.running)
            if has_shell:
                self.assertTrue(tray.icon_registered)
            tray.update_tooltip("Method of Loci Test Updated")

            # Verify another process's SingleInstanceGuard wakes this tray window via WM_SHOW_STUDIO
            waker = SingleInstanceGuard(mutex_name=mutex_name, window_class=cls_name)
            self.assertTrue(waker.notify_existing())
            self.assertTrue(woke.wait(timeout=2.0))
        finally:
            tray.stop(timeout=2.0)
        self.assertFalse(tray.running)

    def test_studio_auto_hosts_local_hub_in_low_memory_tray_and_stops_cleanly(self) -> None:
        import http.client
        import json
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
            probe_sock.bind(("127.0.0.1", 0))
            hub_port = int(probe_sock.getsockname()[1])

        data_dir = self.db_path.parent
        data_dir.mkdir(parents=True, exist_ok=True)
        hub_cfg_path = data_dir / "local_hub.json"
        hub_token = "loci_hub_studio_tray_test_token_123456"
        hub_cfg_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": hub_port,
                    "token": hub_token,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        tray = FakeTrayController()
        root = tk.Tk()
        root.withdraw()
        app: Optional[PersonaStudioApp] = None
        try:
            app = PersonaStudioApp(
                root,
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.empty_addons_dir,
                enable_tray=True,
                start_in_tray=True,
                tray_controller=tray,
                launcher_path=self.launcher_path,
                start_local_hub=True,
                local_hub_poll_interval=0.2,
            )
            root.update_idletasks()

            # Still zero decoded portrait frames in low-memory tray mode
            self.assertTrue(app._in_tray)
            self.assertEqual(app.portrait_card.memory_stats()["cached_frames"], 0)  # type: ignore[union-attr]
            self.assertIsNotNone(app._local_hub_mgr)
            self.assertTrue(app._local_hub_mgr.is_listening)
            self.assertIn(f"Hub :{hub_port}", tray.tooltip)

            # Live /api/v1/health & /api/v1/palace/wakeup work while Studio sits in tray
            conn = http.client.HTTPConnection("127.0.0.1", hub_port, timeout=5)
            try:
                conn.request("GET", "/api/v1/health", headers={"Host": f"127.0.0.1:{hub_port}"})
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertTrue(body["ok"])
            finally:
                conn.close()

            conn2 = http.client.HTTPConnection("127.0.0.1", hub_port, timeout=5)
            try:
                payload = json.dumps({"persona": "nova"}).encode("utf-8")
                conn2.request(
                    "POST",
                    "/api/v1/palace/wakeup",
                    body=payload,
                    headers={
                        "Host": f"127.0.0.1:{hub_port}",
                        "Content-Type": "application/json",
                        "X-Loci-Hub-Token": hub_token,
                    },
                )
                resp2 = conn2.getresponse()
                body2 = json.loads(resp2.read().decode("utf-8"))
                self.assertEqual(resp2.status, 200)
                self.assertTrue(body2["ok"])
                self.assertEqual(body2["persona"], "nova")
            finally:
                conn2.close()

            # Quitting Studio cleanly shuts down and releases the hub socket
            app.quit_app()
            self.assertIsNone(app._local_hub_mgr)

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as verify_free:
                verify_free.bind(("127.0.0.1", hub_port))
        finally:
            if app is not None:
                app._stop_local_hub()
            try:
                root.destroy()
            except Exception:
                pass


    def test_studio_hub_quarantine_presenter_offline_duplicate_guard_and_actions(self) -> None:
        import threading
        import time

        from adapters.studio_hub_presenter import StudioHubQuarantinePresenter
        from loci import MemoryPalace, SyncLedgerService

        # Seed a pending quarantine row in SQLite
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            svc = SyncLedgerService(palace)
            svc.stage_turn(
                source_app="risuai",
                chat_id="studio-q-chat",
                turn_index=0,
                origin_mode="rp_guest",
                ooc_companion_id="nova",
            )
            comm = svc.commit_turn(
                source_app="risuai",
                chat_id="studio-q-chat",
                turn_index=0,
                msg_uid="m-q-1",
                speaker_char_id="char_rp",
                raw_text='일반 RP 장면입니다. <loci_ooc companion="vega">잘못된 companion</loci_ooc>',
            )
            self.assertEqual(comm["action"], "quarantined")
            qid1 = int(comm["quarantine_id"])

            svc.stage_turn(
                source_app="risuai",
                chat_id="studio-q-chat",
                turn_index=1,
                origin_mode="rp_guest",
                ooc_companion_id="nova",
            )
            comm2 = svc.commit_turn(
                source_app="risuai",
                chat_id="studio-q-chat",
                turn_index=1,
                msg_uid="m-q-2",
                speaker_char_id="char_rp",
                raw_text="여는 태그 누락</loci_ooc>",
            )
            self.assertEqual(comm2["action"], "quarantined")
            qid2 = int(comm2["quarantine_id"])

        # 1. Offline Hub probe -> presenter stays fully operable via WAL SQLite direct access
        presenter = StudioHubQuarantinePresenter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            hub_port=18765,
            health_probe=lambda _url: {"reachable": False, "status": 0, "error": "ConnectionRefusedError"},
        )
        self.assertTrue(presenter.request_refresh())
        events = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not events:
            events.extend(presenter.drain_events())
            if not events:
                time.sleep(0.02)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "snapshot")
        snap = events[0].payload
        self.assertEqual(snap["status_code"], "offline")
        self.assertEqual(snap["pending_count"], 2)
        self.assertTrue(snap["token"])
        self.assertNotEqual(snap["token"], snap["token_masked"])

        # 2. Clipboard security guard: clears ONLY when clipboard still matches copied token
        presenter.mark_token_copied(snap["token"])
        self.assertTrue(presenter.should_clear_clipboard(snap["token"]))
        self.assertFalse(presenter.should_clear_clipboard("user copied something else"))

        # 3. Duplicate-click guard: simulate in-flight lock on qid1
        with presenter._lock:
            presenter._in_flight_ids.add(qid1)
        self.assertFalse(presenter.request_resolve_quarantine(qid1, action="approve"))
        busy_evts = presenter.drain_events()
        self.assertTrue(any(e.kind == "busy" and e.quarantine_id == qid1 for e in busy_evts))
        with presenter._lock:
            presenter._in_flight_ids.discard(qid1)

        # 4. Approve qid1 and discard qid2 asynchronously via queue polling
        self.assertTrue(presenter.request_resolve_quarantine(qid1, action="approve", companion_id="nova"))
        done1 = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not done1:
            done1.extend(presenter.drain_events())
            if not done1:
                time.sleep(0.02)
        self.assertEqual(done1[0].kind, "action_done")
        self.assertEqual(done1[0].payload["snapshot"]["pending_count"], 1)

        self.assertTrue(presenter.request_resolve_quarantine(qid2, action="discard"))
        done2 = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not done2:
            done2.extend(presenter.drain_events())
            if not done2:
                time.sleep(0.02)
        self.assertEqual(done2[0].kind, "action_done")
        self.assertEqual(done2[0].payload["snapshot"]["pending_count"], 0)

        # 5. Token rotation updates store and emits new masked token
        old_tok = snap["token"]
        self.assertTrue(presenter.request_rotate_token())
        rot_evts = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not rot_evts:
            rot_evts.extend(presenter.drain_events())
            if not rot_evts:
                time.sleep(0.02)
        self.assertEqual(rot_evts[0].kind, "action_done")
        self.assertNotEqual(rot_evts[0].payload["token"], old_tok)
        presenter.close()

        # 6. Tkinter modal smoke test: opens, polls snapshot event, renders cleanly, and closes
        root = tk.Tk()
        root.withdraw()
        try:
            app = PersonaStudioApp(
                root,
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.empty_addons_dir,
                enable_tray=False,
                start_in_tray=False,
                launcher_path=self.launcher_path,
            )
            modal_presenter = StudioHubQuarantinePresenter(
                db_path=self.db_path,
                personas_dir=self.personas_dir,
                hub_port=18765,
                health_probe=lambda _url: {"reachable": False, "status": 0, "error": "offline"},
            )
            win = app._open_hub_quarantine_modal(presenter_override=modal_presenter)
            deadline = time.monotonic() + 0.6
            while time.monotonic() < deadline and win.winfo_exists():
                root.update()
                time.sleep(0.03)
            if win.winfo_exists():
                win.destroy()
            root.update_idletasks()
        finally:
            try:
                root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
