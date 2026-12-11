"""Tests for app-neutral PersonaStore SSOT, dynamic addons/ loader, isolation, and sync."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.cli import main as cli_main
from adapters.mcp_server import LociMCPServer
from adapters.persona_studio import PersonaStudioApp
from addons.antigravity import (
    AntigravityAddon,
    DEFAULT_ANTIGRAVITY_MEMORY_ADDON,
    build_plugin_mcp_config,
)
from loci import (
    DEFAULT_ADDONS_DIR,
    MemoryPalace,
    PersonaStore,
    PersonaSyncEngine,
    discover_addons,
)


MOCK_ADDON_SOURCE = '''
from __future__ import annotations
import json
from pathlib import Path
from typing import Any, Dict, List
from loci.addons import AddonPlugin, FieldSpec, _atomic_write_json, backup_if_changed
from loci.registry import PersonaStore, slugify_persona_id

class MockAppAddon(AddonPlugin):
    id = "mock_app"
    display_name = "MockApp"
    description = "Mock external app addon for unit tests"
    badge_label = "MOCK"
    order = 30
    opt_in_per_persona = True
    supports_import = True
    supports_hotswap = False
    default_prompt_addon = "## MockApp Rule\\nUse concise mode."

    def config_fields(self) -> List[FieldSpec]:
        return [FieldSpec(key="export_json", label="MockApp JSON", kind="file")]

    def persona_fields(self) -> List[FieldSpec]:
        return [FieldSpec(key="export_key", label="MockApp Key", kind="text")]

    def sync(self, *, store: PersonaStore, addon_cfg: Dict[str, Any], db_path: Path, legacy_json_path: Path) -> Dict[str, Any]:
        raw = str(addon_cfg.get("export_json") or "").strip()
        if not raw:
            return {"target": self.id, "ok": True, "skipped": True, "reason": "not configured", "exported_keys": []}
        target = Path(raw)
        payload: Dict[str, str] = {}
        for p in store.list_all():
            if self.id not in (p.get("targets") or []):
                continue
            key = (p.get("addon_meta") or {}).get(self.id, {}).get("export_key") or p["display_name"]
            payload[key] = self.compose_prompt(store, p["id"])
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\\n"
        backed_up = backup_if_changed(target, serialized)
        _atomic_write_json(target, payload)
        return {"target": self.id, "ok": True, "path": str(target), "backed_up": backed_up, "exported_keys": list(payload.keys())}

    def import_personas(self, *, store: PersonaStore, addon_cfg: Dict[str, Any], db_path: Path, legacy_json_path: Path, source_override=None, overwrite_existing_prompts=True) -> Dict[str, Any]:
        src = Path(source_override or addon_cfg.get("export_json") or "")
        data = json.loads(src.read_text(encoding="utf-8"))
        imported = []
        for k, v in data.items():
            pid = slugify_persona_id(k)
            saved = store.save_persona(
                persona_id=pid,
                display_name=k,
                targets=["loci_db", self.id],
                addon_meta={self.id: {"export_key": k}},
                prompt=str(v),
            )
            imported.append({"id": saved["id"], "export_key": k})
        return {"target": self.id, "ok": True, "imported_count": len(imported), "imported": imported}

def create_addon():
    return MockAppAddon()
'''


class TestPersonaHubAndDynamicAddons(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        self.legacy_json = self.root / "personas.json"
        self.agy_plugins = self.root / "agy_plugins"
        self.mock_json = self.root / "mock_personas.json"
        self.empty_addons_dir = self.root / "empty_addons"
        self.empty_addons_dir.mkdir(parents=True, exist_ok=True)

        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        cfg = self.store.load_config()
        cfg["default_persona"] = "nova"
        cfg["addons"] = {
            "antigravity": {
                "plugins_dir": str(self.agy_plugins),
                "slot_plugin": "persona-slot",
            },
            "mock_app": {
                "export_json": str(self.mock_json),
            },
        }
        self.store.save_config(cfg)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_dynamic_default_persona_and_hot_reload(self) -> None:
        self.store.save_persona(
            persona_id="nova",
            display_name="노바",
            aliases=["노바", "nova_ai"],
            l0_summary="테스트용 기본 페르소나 노바",
            prompt="# Role: Nova",
            targets=["loci_db"],
        )

        old_env = os.environ.pop("LOCI_DEFAULT_PERSONA", None)
        try:
            with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                self.assertEqual(palace.registry.default_persona, "nova")
                res = palace.remember(title="기본 페르소나 자동 귀속", body="인자 생략 시 nova로 저장")
                self.assertEqual(res["scope"], "persona:nova")

                time.sleep(0.02)
                self.store.save_persona(
                    persona_id="vega",
                    display_name="베가",
                    aliases=["별빛"],
                    addon_meta={"mock_app": {"export_key": "베가 - 별빛 참모"}},
                    prompt="# Role: Vega",
                )
                self.assertEqual(palace.registry.resolve_persona_id("베가 - 별빛 참모"), "vega")
                self.assertEqual(palace.registry.resolve_persona_id("별빛"), "vega")

                time.sleep(0.02)
                self.store.set_default_persona("vega")
                self.assertEqual(palace.registry.default_persona, "vega")
                wake = palace.wakeup()
                self.assertEqual(wake["persona"], "vega")
        finally:
            if old_env is not None:
                os.environ["LOCI_DEFAULT_PERSONA"] = old_env

    def test_builtin_antigravity_addon_hotswap_and_standalone_export(self) -> None:
        # Prepare isolated addons_dir containing ONLY official antigravity addon
        iso_addons = self.root / "only_agy_addons"
        (iso_addons / "antigravity").mkdir(parents=True, exist_ok=True)
        src_agy = (DEFAULT_ADDONS_DIR / "antigravity" / "addon.py").read_text(encoding="utf-8")
        (iso_addons / "antigravity" / "addon.py").write_text(src_agy, encoding="utf-8")

        found = discover_addons(iso_addons)
        self.assertEqual(list(found.keys()), ["antigravity"])

        legacy_rule = self.agy_plugins / "persona-slot" / "rules" / "method-of-loci.md"
        legacy_rule.parent.mkdir(parents=True, exist_ok=True)
        legacy_rule.write_text("# old standalone rule", encoding="utf-8")

        self.store.save_persona(
            persona_id="nova",
            display_name="노바",
            l0_summary="L0 노바 요약",
            prompt="# Role: Nova Core",
            addons={"antigravity": DEFAULT_ANTIGRAVITY_MEMORY_ADDON},
        )
        self.store.save_persona(
            persona_id="echo",
            display_name="에코",
            l0_summary="L0 에코 요약",
            prompt="# Role: Echo Core",
        )

        # CLI switch to nova -> single slot writes Nova + memory addon, cleans legacy rule
        rc1 = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "--addons-dir", str(iso_addons),
                "persona", "switch", "nova",
            ]
        )
        self.assertEqual(rc1, 0)
        slot_md = self.agy_plugins / "persona-slot" / "rules" / "AGENTS.md"
        self.assertTrue(slot_md.exists())
        md1 = slot_md.read_text(encoding="utf-8")
        self.assertIn("# Role: Nova Core", md1)
        self.assertIn("loci_wakeup", md1)
        self.assertFalse(legacy_rule.exists())

        # Hotswap to echo -> same slot overwritten + auto memory addon inserted even when addons/antigravity.md is absent
        rc2 = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "--addons-dir", str(iso_addons),
                "persona", "switch", "echo",
            ]
        )
        self.assertEqual(rc2, 0)
        md2 = slot_md.read_text(encoding="utf-8")
        self.assertIn("# Role: Echo Core", md2)
        self.assertNotIn("# Role: Nova Core", md2)
        self.assertIn("loci_wakeup", md2)
        self.assertEqual([p.name for p in self.agy_plugins.iterdir()], ["persona-slot"])

        # Standalone export helper
        exp_dir = self.root / "standalone_export"
        agy_plugin = AntigravityAddon()
        exp_info = agy_plugin.export_standalone_plugin(self.store, "echo", exp_dir)
        self.assertTrue(Path(exp_info["agents_md"]).exists())

    def test_custom_addon_plugin_lifecycle_and_cli(self) -> None:
        custom_addons = self.root / "custom_addons"
        (custom_addons / "mock_app").mkdir(parents=True, exist_ok=True)
        (custom_addons / "mock_app" / "addon.py").write_text(MOCK_ADDON_SOURCE, encoding="utf-8")

        engine = PersonaSyncEngine(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            legacy_json_path=self.legacy_json,
            addons_dir=custom_addons,
        )
        self.assertEqual(list(engine.get_addons().keys()), ["mock_app"])

        # Seed existing file to verify backup on sync
        self.mock_json.write_text('{"old": "legacy"}', encoding="utf-8")
        self.store.save_persona(
            persona_id="nova",
            display_name="노바",
            l0_summary="L0 노바",
            prompt="# Role: Nova",
            targets=["loci_db", "mock_app"],
            addon_meta={"mock_app": {"export_key": "노바 - 커스텀"}},
            addons={"mock_app": "## MockApp Extra\n테스트 규칙"},
        )

        res = engine.sync_all()
        self.assertTrue(res["ok"])
        self.assertTrue(self.mock_json.with_suffix(".json.bak").exists())
        exported = json.loads(self.mock_json.read_text(encoding="utf-8"))
        self.assertEqual(list(exported.keys()), ["노바 - 커스텀"])
        self.assertIn("테스트 규칙", exported["노바 - 커스텀"])

        # Reverse import via CLI
        import_src = self.root / "import_mock.json"
        import_src.write_text(json.dumps({"zeta": "# Role: Zeta"}, ensure_ascii=False), encoding="utf-8")
        rc_imp = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "--addons-dir", str(custom_addons),
                "persona", "import", "mock_app", "--source", str(import_src),
            ]
        )
        self.assertEqual(rc_imp, 0)
        self.assertIsNotNone(self.store.get_persona("zeta"))

        # CLI addons list + save with --addon-meta
        rc_addons = cli_main(
            ["--db", str(self.db_path), "--personas-dir", str(self.personas_dir), "--addons-dir", str(custom_addons), "persona", "addons"]
        )
        self.assertEqual(rc_addons, 0)

        rc_save = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "--addons-dir", str(custom_addons),
                "persona", "save", "aria",
                "--name", "아리아",
                "--prompt", "# Role: Aria",
                "--addon-meta", '{"mock_app":{"export_key":"아리아 - 키"}}',
            ]
        )
        self.assertEqual(rc_save, 0)
        aria = self.store.get_persona("aria")
        self.assertEqual(aria["addon_meta"]["mock_app"]["export_key"], "아리아 - 키")

        # MCP server respects dynamic default without hardcoded persona
        old_env = os.environ.pop("LOCI_DEFAULT_PERSONA", None)
        try:
            self.store.set_default_persona("aria")
            srv = LociMCPServer(
                db_path=self.db_path,
                default_persona=None,
                personas_dir=self.personas_dir,
            )
            try:
                text, is_err = srv.call_tool("loci_wakeup", {})
                self.assertFalse(is_err)
                self.assertIn("persona=aria", text)
            finally:
                srv.close()
        finally:
            if old_env is not None:
                os.environ["LOCI_DEFAULT_PERSONA"] = old_env

    def test_zero_addon_isolation_and_studio_preserves_uninstalled_addon_meta(self) -> None:
        self.store.save_persona(
            persona_id="nova",
            display_name="노바",
            prompt="# Role: Nova",
            targets=["loci_db", "external_x"],
            addon_meta={"external_x": {"export_key": "노바 - 외부앱"}},
            addons={"external_x": "## External X rules"},
        )

        # Sync engine with zero addons works cleanly
        engine = PersonaSyncEngine(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            legacy_json_path=self.legacy_json,
            addons_dir=self.empty_addons_dir,
        )
        self.assertEqual(engine.get_addons(), {})
        res = engine.sync_all()
        self.assertTrue(res["ok"])
        self.assertEqual([r["target"] for r in res["results"]], ["loci_db"])

        # Headless Tkinter Persona Studio with zero addons must launch & save without losing uninstalled addon metadata
        root = tk.Tk()
        root.withdraw()
        try:
            app = PersonaStudioApp(
                root,
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.empty_addons_dir,
            )
            root.update_idletasks()
            self.assertEqual(app.addons, {})
            self.assertEqual(app.current_id, "nova")
            self.assertTrue(app.save_current())

            reloaded = self.store.get_persona("nova")
            self.assertIn("external_x", reloaded["targets"])
            self.assertEqual(reloaded["addon_meta"]["external_x"]["export_key"], "노바 - 외부앱")
            self.assertIn("External X rules", reloaded["addons"]["external_x"])
        finally:
            root.destroy()

    def test_first_run_auto_bootstrap_from_personas_example(self) -> None:
        fresh_root = self.root / "fresh_clone"
        ex_dir = fresh_root / "personas.example"
        (ex_dir / "assistant").mkdir(parents=True, exist_ok=True)
        (ex_dir / "config.json").write_text(
            json.dumps(
                {
                    "version": 3,
                    "default_persona": "assistant",
                    "shared_scope": "shared",
                    "addons": {"antigravity": {"slot_plugin": "Persona-Studio"}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (ex_dir / "assistant" / "meta.json").write_text(
            json.dumps({"id": "assistant", "display_name": "Assistant", "targets": ["loci_db"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        (ex_dir / "assistant" / "prompt.md").write_text("# Role: Assistant\n", encoding="utf-8")

        store = PersonaStore(fresh_root / "personas")
        store.ensure_initialized()
        self.assertEqual(store.list_ids(), ["assistant"])
        self.assertEqual(store.load_config()["addons"]["antigravity"]["slot_plugin"], "Persona-Studio")

        # Deleting assistant and re-initializing must NOT resurrect it once config.json exists
        self.assertTrue(store.delete_persona("assistant"))
        store.ensure_initialized()
        self.assertEqual(store.list_ids(), [])

    def test_antigravity_mcp_auto_bundling_and_global_collision_guard(self) -> None:
        # Prepare fake ~/.gemini/config/ layout
        gemini_cfg_dir = self.root / "fake_gemini_config"
        plugins_dir = gemini_cfg_dir / "plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)

        self.store.set_addon_config(
            "antigravity",
            {"plugins_dir": str(plugins_dir), "slot_plugin": "Persona-Studio"},
        )
        self.store.save_persona(
            persona_id="nova",
            display_name="노바",
            prompt="# Role: Nova",
        )

        # Case 1: Fresh user without global mcp_config.json -> auto-bundles plugin-local mcp_config.json
        agy = AntigravityAddon()
        res1 = agy.sync(
            store=self.store,
            addon_cfg=self.store.get_addon_config("antigravity"),
            db_path=self.db_path,
            legacy_json_path=self.legacy_json,
        )
        self.assertTrue(res1["ok"])
        self.assertTrue(res1["mcp_bundled"])
        slot_mcp = plugins_dir / "Persona-Studio" / "mcp_config.json"
        self.assertTrue(slot_mcp.is_file())
        mcp_data = json.loads(slot_mcp.read_text(encoding="utf-8"))
        srv_cfg = mcp_data["mcpServers"]["method-of-loci"]
        self.assertTrue(srv_cfg["args"][0].endswith("mcp_server.py"))
        self.assertEqual(srv_cfg["env"]["PYTHONUTF8"], "1")

        # Verify pythonw.exe resolution helper produces console python when available
        built = build_plugin_mcp_config(python_executable=sys.executable)
        self.assertIn("method-of-loci", built["mcpServers"])

        # Case 2: Existing user with global mcp_config.json registering method-of-loci -> skips bundling & cleans duplicate
        (gemini_cfg_dir / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"method-of-loci": {"command": "py", "args": ["-3", "x"]}}}),
            encoding="utf-8",
        )
        res2 = agy.sync(
            store=self.store,
            addon_cfg=self.store.get_addon_config("antigravity"),
            db_path=self.db_path,
            legacy_json_path=self.legacy_json,
        )
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["mcp_bundled"])
        self.assertFalse(slot_mcp.exists())

        # Case 3: Explicitly empty plugins_dir skips cleanly without touching host paths
        res3 = agy.sync(
            store=self.store,
            addon_cfg={"plugins_dir": "", "slot_plugin": "Persona-Studio"},
            db_path=self.db_path,
            legacy_json_path=self.legacy_json,
        )
        self.assertTrue(res3["ok"])
        self.assertTrue(res3["skipped"])

    def test_per_persona_avatar_ssot_and_antigravity_logo_sync(self) -> None:
        import base64

        self.store.save_persona(persona_id="nova", display_name="노바", prompt="# Role: Nova")
        self.assertIsNone(self.store.get_avatar_path("nova"))

        # Minimal valid 1x1 PNG & 1x1 GIF bytes (zero external test fixture dependency)
        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
        )
        tiny_gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")

        src_png = self.root / "sample.png"
        src_png.write_bytes(tiny_png)
        saved_png = self.store.set_avatar("nova", src_png)
        self.assertEqual(saved_png.name, "avatar.png")
        self.assertTrue(saved_png.is_file())
        self.assertEqual(self.store.get_avatar_path("nova"), saved_png)
        self.assertEqual(self.store.get_persona("nova")["avatar_path"], str(saved_png))

        # Syncing Antigravity slot copies the persona's own avatar into assets/logo.png
        plugins_dir = self.root / "agy_avatar_plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)
        self.store.set_default_persona("nova")
        agy = AntigravityAddon()
        res = agy.sync(
            store=self.store,
            addon_cfg={"plugins_dir": str(plugins_dir), "slot_plugin": "Persona-Studio"},
            db_path=self.db_path,
            legacy_json_path=self.legacy_json,
        )
        self.assertTrue(res["ok"])
        logo_dst = plugins_dir / "Persona-Studio" / "assets" / "logo.png"
        self.assertTrue(logo_dst.is_file())
        self.assertEqual(logo_dst.read_bytes(), saved_png.read_bytes())

        # Replacing with GIF cleans up old avatar.png so only one SSOT portrait exists
        src_gif = self.root / "sample.gif"
        src_gif.write_bytes(tiny_gif)
        saved_gif = self.store.set_avatar("nova", src_gif)
        self.assertEqual(saved_gif.name, "avatar.gif")
        self.assertTrue(saved_gif.is_file())
        self.assertFalse(saved_png.exists())
        self.assertEqual(self.store.get_avatar_path("nova"), saved_gif)

        # Removing avatar cleans up completely
        self.assertTrue(self.store.remove_avatar("nova"))
        self.assertIsNone(self.store.get_avatar_path("nova"))
        self.assertFalse(self.store.remove_avatar("nova"))

    def test_bundled_personas_example_bootstraps_angela_default(self) -> None:
        import shutil

        repo_root = Path(__file__).resolve().parent.parent
        fresh_root = self.root / "bundled_bootstrap"
        fresh_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(repo_root / "personas.example", fresh_root / "personas.example")

        store = PersonaStore(fresh_root / "personas")
        store.ensure_initialized()
        cfg = store.load_config()
        self.assertEqual(cfg["default_persona"], "angela")
        self.assertEqual(store.list_ids(), ["angela", "assistant"])

        angela = store.get_persona("angela")
        self.assertIsNotNone(angela)
        self.assertEqual(angela["targets"], ["loci_db"])
        self.assertEqual(angela["addon_meta"], {})
        self.assertIn("사용자는 형식상 주인님이다.", angela["prompt"])
        av = store.get_avatar_path("angela")
        self.assertIsNotNone(av)
        self.assertEqual(av.name, "avatar.gif")

        from loci.visuals import PersonaVisualStore, validate_puppet_bundle

        vis = PersonaVisualStore(store)
        desc = vis.describe_visuals("angela")
        self.assertEqual(desc["mode"], "puppet")
        self.assertIsNotNone(desc["puppet"])
        self.assertEqual(desc["puppet"]["parts_count"], 29)
        val = validate_puppet_bundle(vis.puppet_dir("angela"))
        self.assertTrue(val["ok"])
        self.assertEqual(val["errors"], [])
        self.assertEqual(val["missing_canonical_moods"], [])
        self.assertEqual(val["missing_canonical_poses"], [])


if __name__ == "__main__":
    unittest.main()
