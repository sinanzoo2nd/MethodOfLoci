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
            finally:
                app.quit_app()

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
