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
    HOOK_NAME,
    PERSONA_OVERRIDE_MARKER,
    build_plugin_mcp_config,
)
from addons.antigravity import persona_switch_hook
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
                "slot_mode": "inline",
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
        self.assertEqual(store.list_ids(), ["angela", "assistant", "cattleya", "helena", "sophia"])
        self.assertEqual(cfg["council"]["enabled"], False)
        self.assertEqual(cfg["council"]["personas"], ["angela", "cattleya", "helena", "sophia"])
        self.assertEqual(cfg["council"]["rounds"], 3)

        expected_release = [
            ("angela", "avatar.gif", 29, "사용자는 형식상 주인님이다."),
            ("cattleya", "avatar.png", 37, "사용자님"),
            ("helena", "avatar.png", 34, "의뢰인 씨"),
            ("sophia", "avatar.png", 37, "오죠사마"),
        ]

        from loci.visuals import PersonaVisualStore, validate_puppet_bundle

        vis = PersonaVisualStore(store)
        for pid, expected_avatar, expected_parts, expected_prompt_snippet in expected_release:
            rec = store.get_persona(pid)
            self.assertIsNotNone(rec)
            self.assertEqual(rec["targets"], ["loci_db"])
            self.assertEqual(rec["addon_meta"], {})
            self.assertEqual(rec["council_model"], "inherit")
            self.assertEqual(rec["council_effort"], "auto")
            self.assertIn(expected_prompt_snippet, rec["prompt"])
            av = store.get_avatar_path(pid)
            self.assertIsNotNone(av)
            self.assertEqual(av.name, expected_avatar)
            desc = vis.describe_visuals(pid)
            self.assertEqual(desc["mode"], "puppet")
            self.assertIsNotNone(desc["puppet"])
            self.assertEqual(desc["puppet"]["parts_count"], expected_parts)
            val = validate_puppet_bundle(vis.puppet_dir(pid))
            self.assertTrue(val["ok"], f"{pid} puppet invalid: {val}")
            self.assertEqual(val["errors"], [])
            self.assertEqual(val["missing_canonical_moods"], [])
            self.assertEqual(val["missing_canonical_poses"], [])

    def test_antigravity_hotswap_preserves_manifest_and_detects_slot_desync(self) -> None:
        import time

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
        plugins_dir = self.root / "agy_stable_slot"
        plugins_dir.mkdir(parents=True, exist_ok=True)
        cfg = {"plugins_dir": str(plugins_dir), "slot_plugin": "Persona-Studio", "slot_mode": "inline"}
        agy = AntigravityAddon()

        self.store.set_default_persona("nova")
        r1 = agy.sync(store=self.store, addon_cfg=cfg, db_path=self.db_path, legacy_json_path=self.legacy_json)
        self.assertTrue(r1["ok"])
        slot_dir = plugins_dir / "Persona-Studio"
        pjson = slot_dir / "plugin.json"
        logo = slot_dir / "assets" / "logo.png"
        agents = slot_dir / "rules" / "AGENTS.md"
        pjson_mtime1 = pjson.stat().st_mtime_ns
        logo_mtime1 = logo.stat().st_mtime_ns if logo.is_file() else 0

        st1 = agy.inspect_slot_status(self.store, cfg)
        self.assertTrue(st1["configured"])
        self.assertTrue(st1["synced"])
        self.assertEqual(st1["active_persona"], "nova")
        self.assertEqual(st1["detected_persona"], "nova")

        # Hotswap to echo: only AGENTS.md updates; plugin.json & logo.png stay untouched
        time.sleep(0.02)
        self.store.set_default_persona("echo")
        r2 = agy.sync(store=self.store, addon_cfg=cfg, db_path=self.db_path, legacy_json_path=self.legacy_json)
        self.assertTrue(r2["ok"])
        self.assertEqual(pjson.stat().st_mtime_ns, pjson_mtime1)
        if logo_mtime1:
            self.assertEqual(logo.stat().st_mtime_ns, logo_mtime1)
        self.assertIn("# Role: Echo Core", agents.read_text(encoding="utf-8"))

        # Desync detection: change config.json default_persona without syncing AGENTS.md
        self.store.set_default_persona("nova")
        st_desync = agy.inspect_slot_status(self.store, cfg)
        self.assertTrue(st_desync["configured"])
        self.assertFalse(st_desync["synced"])
        self.assertEqual(st_desync["active_persona"], "nova")
        self.assertEqual(st_desync["detected_persona"], "echo")
        self.assertIn("≠", agy.hotswap_status_label(self.store, cfg))

    def test_council_schema_preservation_cli_and_studio_ui(self) -> None:
        # 1. Save with specialty + council_model and validate strict rejection of invalid model tier
        saved = self.store.save_persona(
            persona_id="nova",
            display_name="노바",
            specialty="아키텍처·구현·성능·리뷰",
            council_model="pro",
            prompt="# Role: Nova",
        )
        self.assertEqual(saved["specialty"], "아키텍처·구현·성능·리뷰")
        self.assertEqual(saved["council_model"], "pro")

        with self.assertRaises(ValueError):
            self.store.save_persona(
                persona_id="nova",
                display_name="노바",
                council_model="invalid_tier_xyz",
            )

        # 2. Re-saving without specialty/council_model preserves existing values
        resaved = self.store.save_persona(
            persona_id="nova",
            display_name="노바 v2",
            prompt="# Role: Nova v2",
        )
        self.assertEqual(resaved["specialty"], "아키텍처·구현·성능·리뷰")
        self.assertEqual(resaved["council_model"], "pro")

        # 3. CLI `persona save --specialty --council-model` + sync_loci_db compat export
        rc = cli_main(
            [
                "--db", str(self.db_path),
                "--personas-dir", str(self.personas_dir),
                "--addons-dir", str(self.empty_addons_dir),
                "persona", "save", "helena",
                "--name", "헬레나",
                "--specialty", "리서치·최신 스펙·대안·에지 케이스",
                "--council-model", "flash",
                "--prompt", "# Role: Helena",
            ]
        )
        self.assertEqual(rc, 0)
        helena = self.store.get_persona("helena")
        self.assertEqual(helena["specialty"], "리서치·최신 스펙·대안·에지 케이스")
        self.assertEqual(helena["council_model"], "flash")

        engine = PersonaSyncEngine(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            legacy_json_path=self.legacy_json,
            addons_dir=self.empty_addons_dir,
        )
        engine.sync_loci_db()
        compat = json.loads(self.legacy_json.read_text(encoding="utf-8"))
        self.assertEqual(compat["personas"]["helena"]["specialty"], "리서치·최신 스펙·대안·에지 케이스")
        self.assertEqual(compat["personas"]["helena"]["council_model"], "flash")

        # 4. Headless Tkinter Persona Studio loads, tracks dirty state, and saves council fields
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
            app.load_persona("helena")
            self.assertEqual(app.var_specialty.get(), "리서치·최신 스펙·대안·에지 케이스")
            self.assertEqual(app.var_council_model.get(), "flash")
            self.assertFalse(app._has_unsaved_edits())

            app.var_specialty.set("스펙 검증·벤치마크")
            # Choosing explicit effort on a suffixed model strips the conflicting suffix automatically
            app.var_council_model.set("gemini-4-neon-low")
            app.var_council_effort.set("xhigh")
            self.assertEqual(app.var_council_model.get(), "gemini-4-neon")
            self.assertIn("TurnRunner", app.var_council_route_hint.get())

            # Non-blocking model picker opens immediately from disk cache without freezing Tk loop
            app._model_catalog_mem = {
                "available": True,
                "source": "disk_cache",
                "tiers": ["inherit", "pro", "flash", "flash_lite"],
                "efforts": ["auto", "low", "medium", "high", "xhigh"],
                "base_models": [
                    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "family": "Claude", "efforts": ["low", "medium", "high"]},
                ],
                "exact_models": [
                    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)", "base_id": "claude-opus-5-5", "effort": "high", "family": "Claude"},
                ],
            }
            t0 = time.monotonic()
            picker = app._open_council_model_picker()
            self.assertLess(time.monotonic() - t0, 1.0)
            picker.destroy()

            app.var_council_model.set("claude-opus-5-5")
            app.var_council_effort.set("high")
            self.assertTrue(app._has_unsaved_edits())
            self.assertTrue(app.save_current(play_portrait=False))
            self.assertFalse(app._has_unsaved_edits())

            reloaded = self.store.get_persona("helena")
            self.assertEqual(reloaded["specialty"], "스펙 검증·벤치마크")
            self.assertEqual(reloaded["council_model"], "claude-opus-5-5")
            self.assertEqual(reloaded["council_effort"], "high")
        finally:
            root.destroy()

    def test_agents_md_override_guard_and_preinvocation_switch_hook(self) -> None:
        import subprocess

        self.store.save_persona(
            persona_id="nova",
            display_name="노바",
            l0_summary="아키텍처 담당 노바",
            prompt="# Role: Nova Core",
            addons={"antigravity": "# Custom Antigravity Memory Rule\n- keep brief"},
        )
        self.store.save_persona(
            persona_id="echo",
            display_name="에코",
            l0_summary="QA 담당 에코",
            prompt="# Role: Echo Core",
        )
        plugins_dir = self.root / "agy_hooks_plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)
        cfg = {"plugins_dir": str(plugins_dir), "slot_plugin": "Persona-Studio", "slot_mode": "inline"}
        agy = AntigravityAddon()

        # 1. Override guard is injected into both custom-addon and default-addon AGENTS.md without duplication
        self.store.set_default_persona("nova")
        r1 = agy.sync(store=self.store, addon_cfg=cfg, db_path=self.db_path, legacy_json_path=self.legacy_json)
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["hooks_bundled"])
        slot_dir = plugins_dir / "Persona-Studio"
        agents_text = (slot_dir / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("# Custom Antigravity Memory Rule", agents_text)
        self.assertEqual(agents_text.count(PERSONA_OVERRIDE_MARKER), 1)

        hooks_json_path = slot_dir / "hooks.json"
        self.assertTrue(hooks_json_path.is_file())
        hooks_cfg = json.loads(hooks_json_path.read_text(encoding="utf-8"))
        self.assertIn(HOOK_NAME, hooks_cfg)
        pre_cmd = hooks_cfg[HOOK_NAME]["PreInvocation"][0]["command"]
        self.assertTrue(pre_cmd.endswith("--hook"))
        hooks_mtime1 = hooks_json_path.stat().st_mtime_ns

        # Hotswapping preserves hooks.json mtime (no unnecessary plugin reload)
        time.sleep(0.02)
        self.store.set_default_persona("echo")
        r2 = agy.sync(store=self.store, addon_cfg=cfg, db_path=self.db_path, legacy_json_path=self.legacy_json)
        self.assertTrue(r2["ok"])
        self.assertEqual(hooks_json_path.stat().st_mtime_ns, hooks_mtime1)
        self.assertEqual(
            (slot_dir / "rules" / "AGENTS.md").read_text(encoding="utf-8").count(PERSONA_OVERRIDE_MARKER),
            1,
        )

        # Standalone export does NOT bundle hot-swap switch hooks
        exp_dir = self.root / "standalone_no_hooks"
        exp_res = agy.export_standalone_plugin(self.store, "echo", exp_dir)
        self.assertFalse(exp_res["hooks_bundled"])
        self.assertFalse((exp_dir / "persona-echo" / "hooks.json").exists())

        # 2. SessionStart + PreInvocation hook lifecycle & guards
        self.store.set_default_persona("nova")
        art_dir = self.root / "conv_art_1"
        conv_id = "conv-switch-test-1"

        # SessionStart records initial persona silently
        out_start = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "SessionStart",
                "conversationId": conv_id,
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_start, {})

        # Same persona at turn start -> silent
        out_same = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 0,
                "initialNumSteps": 2,
                "lastUserInput": "안녕",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_same, {})

        # Mid-conversation hot-swap nova -> echo
        self.store.set_default_persona("echo")

        # Debounce: invocationNum > 0 is silent and does not consume the switch notification
        out_mid_turn = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 2,
                "initialNumSteps": 6,
                "lastUserInput": "계속해",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_mid_turn, {})

        # Override guard: delegated / council prompt is silent and does not consume state
        out_override = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 0,
                "initialNumSteps": 6,
                "lastUserInput": f"{PERSONA_OVERRIDE_MARKER} persona=nova 원탁 의견 제출",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_override, {})

        # Normal user turn after switch -> injects one-shot protojson systemMessage
        out_switch = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 0,
                "initialNumSteps": 6,
                "lastUserInput": "이제 에코가 대답해줘",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(set(out_switch.keys()), {"injectSteps", "terminationBehavior"})
        self.assertEqual(out_switch["terminationBehavior"], "")
        sys_msg = out_switch["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("노바(nova) -> 에코(echo)", sys_msg)
        self.assertIn('persona="echo"', sys_msg)
        self.assertIn("QA 담당 에코", sys_msg)

        # Next turn on echo -> silent (idempotent, no duplicate injection)
        out_after = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 0,
                "initialNumSteps": 8,
                "lastUserInput": "고마워",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_after, {})

        # 3. Pre-existing long conversation (no hook state yet) catches switch via last_switch vs transcript start
        legacy_transcript = self.root / "legacy_transcript.jsonl"
        legacy_transcript.write_text(
            json.dumps({"step_index": 0, "created_at": "2020-01-01T00:00:00Z"}) + "\n",
            encoding="utf-8",
        )
        legacy_art = self.root / "conv_art_legacy"
        out_legacy = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-legacy-1",
                "invocationNum": 0,
                "initialNumSteps": 10,
                "transcriptPath": str(legacy_transcript),
                "lastUserInput": "전환됐나?",
                "artifactDirectoryPath": str(legacy_art),
            },
            personas_dir=self.personas_dir,
        )
        self.assertIn("injectSteps", out_legacy)
        self.assertIn("노바(nova) -> 에코(echo)", out_legacy["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Fresh conversation (initialNumSteps <= 2) must NEVER inject even right after a switch
        fresh_art = self.root / "conv_art_fresh"
        out_fresh = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-fresh-1",
                "invocationNum": 0,
                "initialNumSteps": 1,
                "transcriptPath": str(legacy_transcript),
                "lastUserInput": "새 채팅 시작",
                "artifactDirectoryPath": str(fresh_art),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_fresh, {})

        # 4. End-to-end subprocess stdin/stdout smoke check via hook CLI script
        hook_script = ROOT_DIR / "addons" / "antigravity" / "persona_switch_hook.py"
        self.store.set_default_persona("nova")
        proc = subprocess.run(
            [sys.executable, str(hook_script), "--personas-dir", str(self.personas_dir), "--hook"],
            input=json.dumps(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 10,
                    "lastUserInput": "노바로 복귀",
                    "artifactDirectoryPath": str(art_dir),
                }
            ),
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cli_out = json.loads(proc.stdout)
        self.assertIn("에코(echo) -> 노바(nova)", cli_out["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_stage_council_remote_hook_trigger_and_guards(self) -> None:
        from addons.antigravity import persona_switch_hook

        self.store.save_persona(persona_id="nova", display_name="노바", prompt="# Role: Nova")
        self.store.save_persona(persona_id="echo", display_name="에코", prompt="# Role: Echo")
        self.store.save_persona(persona_id="vega", display_name="베가", prompt="# Role: Vega")
        self.store.set_default_persona("nova")

        conv_id = "conv-council-remote-1"
        art_dir = self.root / "conv_art_council"
        persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "SessionStart",
                "conversationId": conv_id,
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )

        # Council OFF -> silent
        self.assertEqual(
            persona_switch_hook.handle_hook_event(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "lastUserInput": "이 구조 리뷰해줘",
                    "artifactDirectoryPath": str(art_dir),
                },
                personas_dir=self.personas_dir,
            ),
            {},
        )

        # Turn Council ON for nova + echo, 2R
        prefs = self.store.set_council_prefs(enabled=True, personas=["nova", "echo"], rounds=2)
        self.assertTrue(prefs["enabled"])
        self.assertEqual(prefs["personas"], ["nova", "echo"])
        self.assertEqual(prefs["rounds"], 2)

        out_on = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 0,
                "lastUserInput": "캐시 아키텍처 장단점 검토해줘",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        msg_on = out_on["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[LOCI_COUNCIL_MODE: ON]", msg_on)
        self.assertIn("persona_council.py", msg_on)
        self.assertIn('"personas": ["nova", "echo"]', msg_on)
        self.assertIn('"rounds": 2', msg_on)

        # Guards: invocationNum > 0, [LOCI_PERSONA_OVERRIDE], and slash commands stay silent
        for bad_payload in [
            {"invocationNum": 1, "lastUserInput": "후속 툴 호출"},
            {"invocationNum": 0, "lastUserInput": "[LOCI_PERSONA_OVERRIDE] persona=echo"},
            {"invocationNum": 0, "lastUserInput": "/compact"},
        ]:
            ev = {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "artifactDirectoryPath": str(art_dir),
                **bad_payload,
            }
            self.assertEqual(persona_switch_hook.handle_hook_event(ev, personas_dir=self.personas_dir), {})

        # Background wakeup guard: transcript ending on PLANNER_RESPONSE (not fresh USER_INPUT) must stay silent
        tx_path = self.root / "council_wakeup_tx.jsonl"
        tx_path.write_text(
            json.dumps({"step_index": 10, "type": "USER_INPUT", "content": "안건"}) + "\n",
            encoding="utf-8",
        )
        out_fresh_tx = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 0,
                "lastUserInput": "안건",
                "transcriptPath": str(tx_path),
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertIn("[LOCI_COUNCIL_MODE: ON]", out_fresh_tx["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Same user_step or wakeup after PLANNER_RESPONSE -> silent
        with tx_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 11, "type": "PLANNER_RESPONSE", "content": "실행 중"}) + "\n")
        self.assertEqual(
            persona_switch_hook.handle_hook_event(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "lastUserInput": "안건",
                    "transcriptPath": str(tx_path),
                    "artifactDirectoryPath": str(art_dir),
                },
                personas_dir=self.personas_dir,
            ),
            {},
        )

        # Fresh USER_INPUT step with identical text re-triggers cleanly
        with tx_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 12, "type": "USER_INPUT", "content": "안건"}) + "\n")
        out_next_tx = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 0,
                "lastUserInput": "안건",
                "transcriptPath": str(tx_path),
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertIn("[LOCI_COUNCIL_MODE: ON]", out_next_tx["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Combined persona switch + council ON merges cleanly into one systemMessage
        self.store.set_default_persona("echo")
        out_both = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 0,
                "lastUserInput": "전환 후 원탁 진행",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(len(out_both["injectSteps"]), 1)
        both_msg = out_both["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[LOCI_PERSONA_SWITCH: 노바(nova) -> 에코(echo)]", both_msg)
        self.assertIn("[LOCI_COUNCIL_MODE: ON]", both_msg)

        # Switching to casual mode (`티타임 · 일상 수다`) injects mode=casual guidance cleanly
        self.store.set_council_prefs(enabled=True, mode="casual", personas=["nova", "echo"], rounds=1)
        out_casual = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 0,
                "lastUserInput": "다들 좋은 아침이야!",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        casual_msg = out_casual["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[LOCI_COUNCIL_MODE: ON | mode=casual]", casual_msg)
        self.assertIn("티타임 · 일상 수다", casual_msg)
        self.assertIn('"mode": "casual"', casual_msg)

        # Turning Council OFF immediately restores 1-on-1 silence (still on echo)
        self.store.set_council_prefs(enabled=False)
        self.assertEqual(
            persona_switch_hook.handle_hook_event(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "lastUserInput": "다시 1대1 대화",
                    "artifactDirectoryPath": str(art_dir),
                },
                personas_dir=self.personas_dir,
            ),
            {},
        )

        # Deleting a selected persona prunes it cleanly from config.json -> council.personas
        self.store.delete_persona("echo")
        self.assertEqual(self.store.get_council_prefs()["personas"], ["nova"])


if __name__ == "__main__":
    unittest.main()
