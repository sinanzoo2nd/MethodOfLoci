"""Unit tests for Studio GitHub update checker and agy auto-update flash suppression."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.persona_studio import PersonaStudioApp, parse_studio_args
from adapters.studio_system import DEFAULT_STUDIO_SETTINGS, StartupManager, normalize_studio_settings
from adapters.studio_updater import (
    StudioUpdateChecker,
    format_version_tag,
    is_newer_version,
    is_safe_github_url,
    normalize_github_repo,
    parse_semver,
)
from addons.antigravity.addon import build_plugin_sidecar_config
from addons.antigravity.runner import build_agy_subprocess_env, discover_available_models, _exec_agy_once_async
from addons.antigravity.telemetry import FailClosedQuotaClient
from loci import DEFAULT_GITHUB_REPO, PersonaStore, __version__


class _FakeTray:
    def __init__(self) -> None:
        self.running = True
        self.balloons: List[Tuple[str, str]] = []
        self.tooltip = ""

    def start(self) -> bool:
        self.running = True
        return True

    def stop(self) -> None:
        self.running = False

    def update_tooltip(self, tooltip: str) -> None:
        self.tooltip = tooltip

    def show_balloon(self, title: str, message: str) -> None:
        self.balloons.append((title, message))


class TestAgyFlashSuppression(unittest.TestCase):
    def test_agy_env_sets_literal_true(self) -> None:
        with mock.patch.dict("os.environ", {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}, clear=False):
            env_runner = build_agy_subprocess_env()
            env_tel = FailClosedQuotaClient._build_agy_env()
        self.assertEqual(env_runner.get("AGY_CLI_DISABLE_AUTO_UPDATE"), "true")
        self.assertEqual(env_tel.get("AGY_CLI_DISABLE_AUTO_UPDATE"), "true")

    def test_sidecar_config_includes_auto_update_disable(self) -> None:
        cfg = build_plugin_sidecar_config(base_dir=ROOT_DIR)
        self.assertEqual(cfg["env"].get("AGY_CLI_DISABLE_AUTO_UPDATE"), "true")

    def test_telemetry_usage_subprocess_passes_env(self) -> None:
        captured: Dict[str, Any] = {}

        def _fake_run(cmd: List[str], **kwargs: Any) -> Any:
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return mock.Mock(returncode=0, stdout="")

        client = FailClosedQuotaClient(enable_agy_usage=False, agy_bin="C:/fake/agy.exe")
        with mock.patch("addons.antigravity.telemetry.subprocess.run", side_effect=_fake_run):
            client._run_agy_usage_subprocess()

        self.assertEqual(captured["cmd"], ["C:/fake/agy.exe", "usage"])
        self.assertEqual(captured["kwargs"]["env"].get("AGY_CLI_DISABLE_AUTO_UPDATE"), "true")

    def test_runner_discover_models_and_turn_pass_env(self) -> None:
        captured_sync: Dict[str, Any] = {}

        def _fake_run(cmd: List[str], **kwargs: Any) -> Any:
            captured_sync["kwargs"] = kwargs
            return mock.Mock(returncode=0, stdout="gemini-4-neon\tGemini 4 Neon\n")

        with tempfile.TemporaryDirectory() as td:
            with mock.patch("addons.antigravity.runner.subprocess.run", side_effect=_fake_run):
                res = discover_available_models(
                    force=True,
                    cache_path=Path(td) / "cache.json",
                    agy_bin="C:/fake/agy.exe",
                )
        self.assertTrue(res["available"])
        self.assertEqual(captured_sync["kwargs"]["env"].get("AGY_CLI_DISABLE_AUTO_UPDATE"), "true")

        captured_async: Dict[str, Any] = {}

        class _FakeAsyncProc:
            returncode = 0

            async def communicate(self) -> Tuple[bytes, bytes]:
                return (b"{}", b"")

        async def _fake_exec(*cmd: str, **kwargs: Any) -> _FakeAsyncProc:
            captured_async["kwargs"] = kwargs
            return _FakeAsyncProc()

        with mock.patch("addons.antigravity.runner.asyncio.create_subprocess_exec", side_effect=_fake_exec):
            rc, _out, _err = asyncio.run(
                _exec_agy_once_async(
                    "C:/fake/agy.exe",
                    "hello",
                    Path("schema.json"),
                    model="inherit",
                    effort="auto",
                    resume_id=None,
                    cwd=None,
                    readonly=True,
                    timeout_seconds=10,
                )
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured_async["kwargs"]["env"].get("AGY_CLI_DISABLE_AUTO_UPDATE"), "true")


class TestStudioUpdaterCore(unittest.TestCase):
    def test_version_ssot_and_semver_comparison(self) -> None:
        self.assertEqual(__version__, "5.3.1")
        self.assertEqual(DEFAULT_GITHUB_REPO, "sinanzoo2nd/MethodOfLoci")
        self.assertIsNotNone(parse_semver("v4.2.0"))
        self.assertTrue(is_newer_version("4.1.0", "v4.2.0"))
        self.assertTrue(is_newer_version("4.2.0-rc.1", "4.2.0"))
        self.assertTrue(is_newer_version("4.2.0-rc.1", "4.2.0-rc.2"))
        self.assertFalse(is_newer_version("4.2.0", "4.2.0"))
        self.assertFalse(is_newer_version("4.2.0", "v4.1.9"))
        self.assertEqual(format_version_tag("4.2.0"), "v4.2.0")
        self.assertEqual(format_version_tag("v4.2.0"), "v4.2.0")

    def test_repo_and_url_security_guards(self) -> None:
        self.assertEqual(
            normalize_github_repo("https://github.com/sinanzoo2nd/MethodOfLoci.git"),
            "sinanzoo2nd/MethodOfLoci",
        )
        self.assertEqual(normalize_github_repo("https://evil.example/a/b"), DEFAULT_GITHUB_REPO)
        self.assertTrue(is_safe_github_url("https://github.com/sinanzoo2nd/MethodOfLoci/releases/tag/v4.3.0"))
        self.assertFalse(is_safe_github_url("http://github.com/sinanzoo2nd/MethodOfLoci"))
        self.assertFalse(is_safe_github_url("javascript:alert(1)"))
        self.assertFalse(is_safe_github_url("https://evil.example/releases"))

    def test_release_check_etag_cache_and_skip_lifecycle(self) -> None:
        calls: List[Tuple[str, Dict[str, str]]] = []

        def _fetcher(url: str, headers: Dict[str, str], _timeout: float) -> Tuple[int, Dict[str, str], bytes]:
            calls.append((url, dict(headers)))
            if headers.get("If-None-Match") == '"etag-430"':
                return 304, {}, b""
            payload = {
                "tag_name": "v4.3.0",
                "name": "Method of Loci v4.3.0",
                "body": "새 기능 및 버그 수정",
                "html_url": "https://github.com/sinanzoo2nd/MethodOfLoci/releases/tag/v4.3.0",
                "published_at": "2026-12-20T00:00:00Z",
            }
            return 200, {"etag": '"etag-430"'}, json.dumps(payload).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / ".studio_update_cache.json"
            checker = StudioUpdateChecker(
                current_version="4.2.0",
                cache_path=cache_path,
                cache_ttl_sec=3600.0,
                fetcher=_fetcher,
            )

            res1 = checker.check(force=False)
            self.assertEqual(res1.status, "update_available")
            self.assertEqual(res1.latest_version, "4.3.0")
            self.assertEqual(res1.source, "github_release")
            self.assertTrue(res1.should_notify)
            self.assertEqual(len(calls), 1)

            # Second call within TTL uses disk cache with zero HTTP calls
            res2 = checker.check(force=False)
            self.assertEqual(res2.source, "cache")
            self.assertEqual(len(calls), 1)

            # Expired TTL sends If-None-Match and honors HTTP 304
            checker.cache_ttl_sec = 0.0
            res3 = checker.check(force=False)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][1].get("If-None-Match"), '"etag-430"')
            self.assertEqual(res3.latest_version, "4.3.0")

            # Skipping version suppresses notification until cleared
            checker.skip_version("v4.3.0")
            res4 = checker.load_cached_result()
            self.assertIsNotNone(res4)
            assert res4 is not None
            self.assertTrue(res4.is_skipped)
            self.assertFalse(res4.should_notify)

            checker.clear_skipped_version()
            res5 = checker.load_cached_result()
            assert res5 is not None
            self.assertTrue(res5.should_notify)

    def test_tags_fallback_when_no_github_release_exists(self) -> None:
        def _fetcher(url: str, _headers: Dict[str, str], _timeout: float) -> Tuple[int, Dict[str, str], bytes]:
            if url.endswith("/releases/latest"):
                return 404, {}, b'{"message":"Not Found"}'
            tags = [{"name": "v4.1.0"}, {"name": "v4.2.1"}, {"name": "not-a-semver"}]
            return 200, {}, json.dumps(tags).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            checker = StudioUpdateChecker(
                current_version="4.2.0",
                cache_path=Path(td) / "cache.json",
                fetcher=_fetcher,
            )
            res = checker.check(force=True)
            self.assertEqual(res.status, "update_available")
            self.assertEqual(res.latest_version, "4.2.1")
            self.assertEqual(res.source, "github_tags")
            self.assertTrue(res.release_url.endswith("/releases/tag/v4.2.1"))

    def test_offline_and_rate_limit_fail_quiet(self) -> None:
        def _boom(_url: str, _headers: Dict[str, str], _timeout: float) -> Tuple[int, Dict[str, str], bytes]:
            raise TimeoutError("offline")

        checker = StudioUpdateChecker(current_version="4.2.0", fetcher=_boom)
        res = checker.check(force=True)
        self.assertEqual(res.status, "error")
        self.assertFalse(res.should_notify)
        self.assertIn("TimeoutError", res.error)

        checker_403 = StudioUpdateChecker(
            current_version="4.2.0",
            fetcher=lambda _u, _h, _t: (403, {}, b"{}"),
        )
        res_403 = checker_403.check(force=True)
        self.assertEqual(res_403.status, "error")
        self.assertIn("한도", res_403.error)


class TestStudioUpdateUiIntegration(unittest.TestCase):
    def test_studio_args_settings_pill_and_tray_balloon(self) -> None:
        self.assertFalse(parse_studio_args([]).no_update_check)
        self.assertTrue(parse_studio_args(["--no-update-check"]).no_update_check)
        self.assertTrue(DEFAULT_STUDIO_SETTINGS["auto_check_updates"])
        self.assertFalse(normalize_studio_settings({"auto_check_updates": False})["auto_check_updates"])

        def _fetcher(_url: str, _headers: Dict[str, str], _timeout: float) -> Tuple[int, Dict[str, str], bytes]:
            payload = {
                "tag_name": "v4.4.0",
                "name": "v4.4.0",
                "body": "릴리스 테스트",
                "html_url": "https://github.com/sinanzoo2nd/MethodOfLoci/releases/tag/v4.4.0",
            }
            return 200, {}, json.dumps(payload).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td)
            pdir = root_dir / "personas"
            db_path = root_dir / "data" / "palace.db"
            empty_addons = root_dir / "addons"
            empty_addons.mkdir(parents=True, exist_ok=True)
            launcher = root_dir / "persona_studio.pyw"
            launcher.write_text("# dummy\n", encoding="utf-8")

            store = PersonaStore(pdir)
            store.ensure_initialized()
            store.save_persona(persona_id="angela", display_name="안젤라", prompt="# Angela")
            store.set_default_persona("angela")

            checker = StudioUpdateChecker(
                current_version="4.3.0",
                cache_path=db_path.parent / ".studio_update_cache.json",
                fetcher=_fetcher,
            )
            tray = _FakeTray()

            root = tk.Tk()
            root.withdraw()
            try:
                app = PersonaStudioApp(
                    root,
                    personas_dir=pdir,
                    db_path=db_path,
                    addons_dir=empty_addons,
                    enable_tray=True,
                    start_in_tray=False,
                    startup_manager=StartupManager(launcher_path=launcher),
                    tray_controller=tray,
                    launcher_path=launcher,
                    check_updates=False,
                    update_checker=checker,
                )
                root.update_idletasks()
                assert app.version_pill is not None
                self.assertEqual(app.version_pill._text, "v4.3.0")

                # Simulate finding v4.4.0 while in tray
                app._in_tray = True
                res = checker.check(force=True)
                app._apply_update_result_ui(res, notify_tray=True, update_status=True)
                self.assertIn("v4.4.0", app.version_pill._text)
                self.assertEqual(len(tray.balloons), 1)
                self.assertIn("v4.4.0", tray.balloons[0][1])

                # Same version does not spam duplicate balloons
                app._apply_update_result_ui(res, notify_tray=True, update_status=False)
                self.assertEqual(len(tray.balloons), 1)

                # Tray menu shows update alert label
                menu_labels = [item.label for item in app._build_tray_menu_items()]
                self.assertTrue(any("업데이트 알림 (v4.4.0)" in lbl for lbl in menu_labels))

                # Modal opens cleanly with clickable repo link, safe fit sizing, and visible button bar
                root.geometry("800x600+2000+2000")
                root.deiconify()
                win = app._open_update_modal()
                win.geometry("+2000+2000")
                root.update()
                self.assertTrue(win.winfo_exists())
                self.assertGreaterEqual(win.winfo_width(), min(win.winfo_reqwidth(), win.winfo_screenwidth() - 80))
                self.assertGreaterEqual(win.winfo_height(), min(win.winfo_reqheight(), win.winfo_screenheight() - 80))

                body = win.winfo_children()[1]
                card = body.winfo_children()[2]
                meta_row = card.winfo_children()[1]
                link_labels = [
                    w
                    for w in meta_row.winfo_children()
                    if isinstance(w, tk.Label) and str(w.cget("cursor")) == "hand2"
                ]
                self.assertEqual(len(link_labels), 1)
                self.assertIn("github.com/sinanzoo2nd/MethodOfLoci", str(link_labels[0].cget("text")))
                with mock.patch("adapters.persona_studio.webbrowser.open", return_value=True) as m_open:
                    link_labels[0].event_generate("<Button-1>", x=5, y=5)
                    root.update()
                    m_open.assert_called_once_with("https://github.com/sinanzoo2nd/MethodOfLoci", new=2)

                # Bottom button bar is packed before expandable notes and exposes GitHub 열기
                btn_row = body.winfo_children()[4]
                gh_buttons = [
                    w for w in btn_row.winfo_children() if getattr(w, "_text", "") == "GitHub 열기"
                ]
                self.assertEqual(len(gh_buttons), 1)
                self.assertTrue(gh_buttons[0].winfo_ismapped())
                with mock.patch("adapters.persona_studio.webbrowser.open", return_value=True) as m_open_btn:
                    gh_buttons[0].event_generate("<Button-1>", x=10, y=10)
                    root.update()
                    m_open_btn.assert_called_once_with(
                        "https://github.com/sinanzoo2nd/MethodOfLoci/releases/tag/v4.4.0",
                        new=2,
                    )

                # Verify browser fallback & failure handling
                with (
                    mock.patch("adapters.persona_studio.webbrowser.open", return_value=False) as m_wb,
                    mock.patch("adapters.persona_studio.IS_WINDOWS", True),
                    mock.patch("adapters.persona_studio.os.startfile", create=True) as m_sf,
                ):
                    self.assertTrue(
                        app._open_update_release_url("https://github.com/sinanzoo2nd/MethodOfLoci/releases/tag/v4.4.0")
                    )
                    m_wb.assert_called_once()
                    m_sf.assert_called_once_with("https://github.com/sinanzoo2nd/MethodOfLoci/releases/tag/v4.4.0")

                with (
                    mock.patch("adapters.persona_studio.webbrowser.open", return_value=False),
                    mock.patch("adapters.persona_studio.IS_WINDOWS", True),
                    mock.patch("adapters.persona_studio.os.startfile", create=True, side_effect=OSError("no handler")),
                    mock.patch.object(app, "_volt_alert") as m_alert,
                ):
                    self.assertFalse(
                        app._open_update_release_url("https://github.com/sinanzoo2nd/MethodOfLoci/releases/tag/v4.4.0")
                    )
                    m_alert.assert_called_once()
                    self.assertNotIn("열기 완료", app.status_var.get())

                win.destroy()
            finally:
                app.quit_app()


if __name__ == "__main__":
    unittest.main()
