"""Regression tests for Persona Studio utility/MCP addon discovery, caching, and Layer 1/2 isolation."""

from __future__ import annotations

import ast
import json
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from typing import Any, Dict, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.persona_studio import PersonaStudioApp
from adapters.studio_system import StartupManager
from loci import AddonPlugin, PersonaStore, normalize_utility_status, safe_utility_status


class TestStudioUtilityAddons(unittest.TestCase):
    def test_layer1_and_studio_have_zero_static_addon_imports(self) -> None:
        targets = list((ROOT_DIR / "loci").glob("*.py")) + [ROOT_DIR / "adapters" / "persona_studio.py"]
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name == "addons" or alias.name.startswith("addons."),
                            f"Forbidden static addon import '{alias.name}' in {path}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if node.level == 0:
                        self.assertFalse(
                            mod == "addons" or mod.startswith("addons."),
                            f"Forbidden static addon import-from '{mod}' in {path}",
                        )

    def test_clean_clone_without_utility_addons_starts_cleanly(self) -> None:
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

            root = tk.Tk()
            root.withdraw()
            try:
                app = PersonaStudioApp(
                    root,
                    personas_dir=pdir,
                    db_path=db_path,
                    addons_dir=empty_addons,
                    enable_tray=False,
                    startup_manager=StartupManager(launcher_path=launcher),
                    launcher_path=launcher,
                    check_updates=False,
                )
                root.update_idletasks()
                tab_lbl = app._tab_buttons["addons"][0].cget("text")
                self.assertTrue(str(tab_lbl).startswith("03  애드온"))
                self.assertEqual(app._utility_addons(), [])
                self.assertIsNone(app._utility_addons_host)
            finally:
                app.quit_app()

    def test_utility_addon_ui_cache_checklist_init_and_preview_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td)
            pdir = root_dir / "personas"
            db_path = root_dir / "data" / "palace.db"
            addons_dir = root_dir / "addons"
            mock_dir = addons_dir / "mock_util"
            mock_dir.mkdir(parents=True, exist_ok=True)
            (mock_dir / "README.md").write_text("# Mock Utility Guide\n", encoding="utf-8")
            (mock_dir / "addon.py").write_text(
                "\n".join(
                    [
                        "from __future__ import annotations",
                        "import json",
                        "from pathlib import Path",
                        "from loci.addons import AddonPlugin",
                        "",
                        "CALL_LOG = []",
                        "",
                        "class MockUtilAddon(AddonPlugin):",
                        "    id = 'mock_util'",
                        "    display_name = 'MockUtil'",
                        "    description = 'Mock utility MCP addon'",
                        "    badge_label = 'MOCK'",
                        "    opt_in_per_persona = False",
                        "    supports_prompt_addon = False",
                        "",
                        "    def __init__(self):",
                        "        self.call_count = 0",
                        "",
                        "    def init_utility_config(self):",
                        "        cfg = Path(__file__).resolve().parent / 'config.local.json'",
                        "        if cfg.exists():",
                        "            return {'ok': True, 'created': False, 'message': 'exists'}",
                        "        cfg.write_text('{}', encoding='utf-8')",
                        "        return {'ok': True, 'created': True, 'message': 'created'}",
                        "",
                        "    def utility_status(self):",
                        "        self.call_count += 1",
                        "        cfg = Path(__file__).resolve().parent / 'config.local.json'",
                        "        return {",
                        "            'state': 'needs_auth' if cfg.exists() else 'not_configured',",
                        "            'badge': '로그인 필요' if cfg.exists() else '미설정',",
                        "            'summary': 'Bearer secret_should_be_redacted',",
                        "            'checklist': ['1. 설정', '2. 로그인', '3. 등록'],",
                        "            'setup_command': 'py -3 \"mock_util/auth.py\"',",
                        "            'mcp_snippet': json.dumps({'mcpServers': {'mock': {'command': 'py'}}}),",
                        "            'doc_path': str(Path(__file__).resolve().parent / 'README.md'),",
                        "            'folder_path': str(Path(__file__).resolve().parent),",
                        "            'can_init_config': not cfg.exists(),",
                        "        }",
                        "",
                        "def create_addon():",
                        "    return MockUtilAddon()",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            launcher = root_dir / "persona_studio.pyw"
            launcher.write_text("# dummy\n", encoding="utf-8")

            store = PersonaStore(pdir)
            store.ensure_initialized()
            store.save_persona(persona_id="angela", display_name="안젤라", prompt="# Angela")
            store.save_persona(persona_id="helena", display_name="헬레나", prompt="# Helena")
            store.set_default_persona("angela")

            root = tk.Tk()
            root.withdraw()
            try:
                app = PersonaStudioApp(
                    root,
                    personas_dir=pdir,
                    db_path=db_path,
                    addons_dir=addons_dir,
                    enable_tray=False,
                    startup_manager=StartupManager(launcher_path=launcher),
                    launcher_path=launcher,
                    check_updates=False,
                )
                root.update_idletasks()
                util_addon = app.addons["mock_util"]
                # Excluded from prompt addons & editors
                self.assertNotIn("mock_util", [a.id for a in app._prompt_addons()])
                self.assertNotIn("mock_util", app.addon_editors)
                # Cached status read once on tab build, NOT re-called on persona switch
                self.assertEqual(util_addon.call_count, 1)
                app.load_persona("helena")
                root.update_idletasks()
                self.assertEqual(util_addon.call_count, 1)

                # Redacted summary in cache & UI jump chip visible
                cached = app._utility_status_cache["mock_util"]
                assert cached is not None
                self.assertNotIn("secret_should_be_redacted", cached["summary"])
                self.assertIn("[REDACTED]", cached["summary"])
                self.assertIsNotNone(app._utility_jump_host)
                self.assertTrue(len(app._utility_jump_host.winfo_children()) >= 1)

                # Checklist defaults collapsed, toggles open cleanly
                self.assertFalse(app._utility_checklist_open.get("mock_util", False))
                app._toggle_utility_checklist("mock_util")
                self.assertTrue(app._utility_checklist_open["mock_util"])
                self.assertEqual(util_addon.call_count, 1)  # Uses cached status

                # Init hook creates config once, refreshes status cache to needs_auth
                app._run_utility_init_config(util_addon)
                self.assertEqual(util_addon.call_count, 2)
                self.assertEqual(app._utility_status_cache["mock_util"]["state"], "needs_auth")
                self.assertFalse(app._utility_status_cache["mock_util"]["can_init_config"])

                # Global scope label is present in rendered card
                all_texts = []

                def _walk(w: tk.Misc) -> None:
                    if isinstance(w, tk.Label):
                        all_texts.append(str(w.cget("text")))
                    for ch in w.winfo_children():
                        _walk(ch)

                assert app._utility_addons_host is not None
                _walk(app._utility_addons_host)
                self.assertTrue(any("전역 · 페르소나 무관" in t for t in all_texts))

                # Global ON/OFF toggle preserves other addon settings, updates UI, and skips sync
                app.store.set_addon_config("mock_util", {"custom_opt": "keep_me"})
                app._set_addon_enabled_ui(util_addon, False)
                self.assertFalse(app.store.is_addon_enabled("mock_util"))
                self.assertEqual(app.store.get_addon_config("mock_util").get("custom_opt"), "keep_me")
                sync_res = app.engine.sync_addon("mock_util")
                self.assertTrue(sync_res["ok"])
                self.assertTrue(sync_res.get("skipped"))
                self.assertTrue(sync_res.get("disabled"))

                all_texts_off = []

                def _walk_off(w: tk.Misc) -> None:
                    if isinstance(w, tk.Label):
                        all_texts_off.append(str(w.cget("text")))
                    for ch in w.winfo_children():
                        _walk_off(ch)

                _walk_off(app._utility_addons_host)
                self.assertTrue(any("전역 OFF · sync/MCP" in t for t in all_texts_off))
                # OFF utility card hides runtime state pill & copy/init CTAs
                self.assertFalse(any("로그인 필요" in t for t in all_texts_off))

                # Idempotent repeated call with same value keeps state intact
                app._set_addon_enabled_ui(util_addon, False)
                self.assertFalse(app.store.is_addon_enabled("mock_util"))

                app._set_addon_enabled_ui(util_addon, True)
                self.assertTrue(app.store.is_addon_enabled("mock_util"))
                self.assertEqual(app.store.get_addon_config("mock_util").get("custom_opt"), "keep_me")

                # External CLI toggle is reflected immediately via poll_external_changes
                import time

                old_mtime = app.store.config_path.stat().st_mtime_ns
                time.sleep(0.02)
                app.store.set_addon_enabled("mock_util", False)
                if app.store.config_path.stat().st_mtime_ns == old_mtime:
                    import os

                    os.utime(app.store.config_path, ns=(old_mtime + 1_000_000, old_mtime + 1_000_000))
                self.assertTrue(app.poll_external_changes())
                all_texts_ext = []

                def _walk_ext(w: tk.Misc) -> None:
                    if isinstance(w, tk.Label):
                        all_texts_ext.append(str(w.cget("text")))
                    for ch in w.winfo_children():
                        _walk_ext(ch)

                _walk_ext(app._utility_addons_host)
                self.assertTrue(any("전역 OFF · sync/MCP" in t for t in all_texts_ext))
            finally:
                app.quit_app()

    def test_voltswitch_keyboard_soft_dim_and_config_merge(self) -> None:
        from adapters.persona_studio import VoltSwitch, VoltTheme

        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td)
            pdir = root_dir / "personas"
            db_path = root_dir / "data" / "palace.db"
            addons_dir = root_dir / "addons"
            d = addons_dir / "opt_prompt"
            d.mkdir(parents=True, exist_ok=True)
            (d / "addon.py").write_text(
                "\n".join(
                    [
                        "from loci.addons import AddonPlugin",
                        "class OptPrompt(AddonPlugin):",
                        "    id = 'opt_prompt'",
                        "    display_name = 'OptPrompt'",
                        "    opt_in_per_persona = True",
                        "    supports_prompt_addon = True",
                        "    def sync(self, **kw):",
                        "        return {'target': self.id, 'ok': True}",
                        "def create_addon(): return OptPrompt()",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            launcher = root_dir / "persona_studio.pyw"
            launcher.write_text("# dummy\n", encoding="utf-8")

            store = PersonaStore(pdir)
            store.ensure_initialized()
            store.save_persona(
                persona_id="angela",
                display_name="안젤라",
                prompt="# Angela",
                targets=["loci_db", "opt_prompt"],
            )
            store.set_default_persona("angela")

            # Read-modify-write config merge never clobbers concurrent `enabled=False`
            store.set_addon_enabled("opt_prompt", False)
            store.update_addon_configs({"opt_prompt": {"export_path": "C:/test/out.json"}})
            self.assertFalse(store.is_addon_enabled("opt_prompt"))
            self.assertEqual(store.get_addon_config("opt_prompt").get("export_path"), "C:/test/out.json")
            store.set_addon_enabled("opt_prompt", True)

            root = tk.Tk()
            root.geometry("1100x760+2000+2000")
            try:
                events = []
                sw = VoltSwitch(root, value=True, command=events.append)
                sw.pack()
                root.update()
                self.assertGreaterEqual(sw.winfo_height(), 24)
                self.assertGreaterEqual(sw.winfo_width(), 36)
                sw.focus_force()
                root.update()
                sw.event_generate("<KeyPress-space>")
                root.update()
                self.assertFalse(sw.value)
                sw.event_generate("<Return>")
                root.update()
                self.assertTrue(sw.value)
                self.assertEqual(events, [False, True])
                sw.destroy()

                app = PersonaStudioApp(
                    root,
                    personas_dir=pdir,
                    db_path=db_path,
                    addons_dir=addons_dir,
                    enable_tray=False,
                    startup_manager=StartupManager(launcher_path=launcher),
                    launcher_path=launcher,
                    check_updates=False,
                )
                app._switch_tab("addons")
                root.update()

                # Dirty editor content preserved + soft dim applied on OFF (never DISABLED)
                editor = app.addon_editors["opt_prompt"]
                editor.insert("1.0", "unsaved draft text")
                app._set_addon_enabled_ui(app.addons["opt_prompt"], False)
                root.update()
                self.assertEqual(str(editor.cget("state")), tk.NORMAL)
                self.assertEqual(str(editor.cget("bg")), VoltTheme.EDITOR_DIM_BG)
                self.assertEqual(str(editor.cget("fg")), VoltTheme.MUTE)
                self.assertIn("unsaved draft text", editor.get("1.0", tk.END))
                # 01 tab opt_in target value stays preserved while indicator shows 전역 OFF
                self.assertTrue(app.addon_target_vars["opt_prompt"].get())
                off_host = app._meta_opt_in_state_labels["opt_prompt"]
                self.assertTrue(any("전역 OFF" in str(w.cget("text")) for w in off_host.winfo_children() if isinstance(w, tk.Label)))

                # Toggle back ON restores editor colors & target value intact
                app._set_addon_enabled_ui(app.addons["opt_prompt"], True)
                root.update()
                self.assertEqual(str(editor.cget("bg")), VoltTheme.CANVAS_SOFT)
                self.assertEqual(str(editor.cget("fg")), VoltTheme.CODE_TEXT)
                self.assertTrue(app.addon_target_vars["opt_prompt"].get())
                self.assertEqual(len(off_host.winfo_children()), 0)
            finally:
                app.quit_app()

    def test_addon_enable_disable_sync_and_cli_contract(self) -> None:
        from loci import PersonaSyncEngine

        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td)
            pdir = root_dir / "personas"
            db_path = root_dir / "data" / "palace.db"
            addons_dir = root_dir / "addons"
            d = addons_dir / "dummy_sync"
            d.mkdir(parents=True, exist_ok=True)
            (d / "addon.py").write_text(
                "\n".join(
                    [
                        "from loci.addons import AddonPlugin",
                        "class DummySync(AddonPlugin):",
                        "    id = 'dummy_sync'",
                        "    display_name = 'Dummy'",
                        "    supports_import = True",
                        "    def sync(self, **kw):",
                        "        return {'target': self.id, 'ok': True, 'ran': True}",
                        "    def import_personas(self, **kw):",
                        "        return {'target': self.id, 'ok': True, 'imported': 1}",
                        "def create_addon(): return DummySync()",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            store = PersonaStore(pdir)
            store.ensure_initialized()
            engine = PersonaSyncEngine(personas_dir=pdir, db_path=db_path, addons_dir=addons_dir)

            self.assertTrue(store.is_addon_enabled("dummy_sync"))
            self.assertTrue(engine.sync_addon("dummy_sync").get("ran"))

            store.set_addon_config("dummy_sync", {"endpoint": "http://127.0.0.1:9999"})
            store.set_addon_enabled("dummy_sync", False)
            self.assertFalse(store.is_addon_enabled("dummy_sync"))
            self.assertEqual(store.get_addon_config("dummy_sync").get("endpoint"), "http://127.0.0.1:9999")

            res = engine.sync_all()
            self.assertTrue(res["ok"])
            ds_res = next(r for r in res["results"] if r["target"] == "dummy_sync")
            self.assertTrue(ds_res.get("skipped"))
            self.assertTrue(ds_res.get("disabled"))

            with self.assertRaises(ValueError):
                engine.import_from_addon("dummy_sync")

            store.set_addon_enabled("dummy_sync", True)
            self.assertTrue(engine.sync_addon("dummy_sync").get("ran"))

    def test_exception_isolation_in_safe_utility_status(self) -> None:
        class _BrokenAddon(AddonPlugin):
            id = "broken"
            display_name = "Broken"

            def utility_status(self) -> Optional[Dict[str, Any]]:
                raise RuntimeError("boom client_secret=top_secret_val")

        st = safe_utility_status(_BrokenAddon())
        assert st is not None
        self.assertEqual(st["state"], "error")
        self.assertNotIn("top_secret_val", st["summary"])
        self.assertIn("[REDACTED]", st["summary"])


if __name__ == "__main__":
    unittest.main()
