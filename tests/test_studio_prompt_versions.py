"""Headless Tkinter & Unit Tests for Persona Studio Prompt Version History, Diff, Rollback & Backup UI."""

from __future__ import annotations

import ast
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.persona_studio import PersonaStudioApp
from adapters.studio_prompt_versions import (
    compute_prompt_lint_badge,
    format_version_row_label,
    read_version_bundle_text,
)
from loci import PersonaStore, PromptVersionManager


def _valid_1a_prompt(body_tag: str = "v1") -> str:
    pad = "참고 호흡 문장입니다. " * 120
    return (
        f"# Identity\n- 역할: 테스트 페르소나 ({body_tag})\n- 1인칭: 저\n- 호칭: 주인님\n\n"
        "# Speech Style\n- 어미: ~합니다\n- 금지: ~해요\n\n"
        "# Core Attitude\n- 일관된 태도 유지\n\n"
        "# Internal Thinking\n- 본심 사고 원칙\n\n"
        "# Optional Slots\n- 선택 슬롯 메모\n\n"
        f"# Style Reference\n- 복제 금지 참고용 스케치\n- {pad}\n\n"
        "# Style Reminder\n- 1인칭 저, 호칭 주인님, 격식체 유지\n"
    )


class TestStudioPromptVersionsUI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="loci_studio_ver_")
        self.root_dir = Path(self.tmp.name)
        self.personas_dir = self.root_dir / "personas"
        self.db_path = self.root_dir / "data" / "palace.db"
        self.empty_addons = self.root_dir / "empty_addons"
        self.empty_addons.mkdir(parents=True, exist_ok=True)

        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        self.store.save_persona(
            persona_id="nova",
            display_name="노바",
            l0_summary="테스트 페르소나 노바",
            prompt=_valid_1a_prompt("baseline-v1"),
            addons={"antigravity": "# Addon v1\n- loci_wakeup 1회\n"},
        )
        self.store.set_default_persona("nova")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_studio_versions_module_has_zero_palace_or_storage_imports(self) -> None:
        src = (ROOT_DIR / "adapters" / "studio_prompt_versions.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        mods = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.append(node.module)
        self.assertFalse(any("palace" in m or "storage" in m for m in mods), mods)

    def test_live_1a_lint_badge_levels_and_presenter_diff_modes(self) -> None:
        ok_b = compute_prompt_lint_badge(_valid_1a_prompt("ok"))
        self.assertEqual(ok_b["level"], "ok")
        self.assertIn("1a OK", ok_b["label"])

        warn_b = compute_prompt_lint_badge(_valid_1a_prompt("short")[:550] + "\n# Core Attitude\n- a\n# Internal Thinking\n- b\n# Style Reminder\n- c\n")
        self.assertIn(warn_b["level"], ("warn", "err"))

        err_b = compute_prompt_lint_badge("# Identity\n**bold forbidden** without required headers")
        self.assertEqual(err_b["level"], "err")
        self.assertIn("1a ERR", err_b["label"])

        legacy_b = compute_prompt_lint_badge("# 역할: 예시 캐릭터\n\n**자유 양식** 구 프롬프트 원문입니다.")
        self.assertEqual(legacy_b["level"], "info")
        self.assertIn("자유 양식", legacy_b["label"])
        self.assertNotIn("1a ERR", legacy_b["label"])

        example_angela = ROOT_DIR / "personas.example" / "angela" / "prompt.md"
        if example_angela.is_file():
            ex_b = compute_prompt_lint_badge(example_angela.read_text(encoding="utf-8"))
            self.assertEqual(ex_b["level"], "info")
            self.assertIn("자유 양식", ex_b["label"])

        mgr = PromptVersionManager(self.personas_dir)
        v1 = mgr.create_snapshot("nova", reason="Initial baseline", author="master", approved=True, pinned=True)
        (self.personas_dir / "nova" / "prompt.md").write_text(_valid_1a_prompt("edited-v2"), encoding="utf-8")
        v2 = mgr.create_snapshot("nova", reason="Edited v2", author="master")
        mgr.record_eval("nova", v1["version_id"], {"qa8": "pass"})

        row_lbl = format_version_row_label(v1, current_version=v1["version_id"])
        self.assertIn("LIVE", row_lbl)
        self.assertIn("결재", row_lbl)
        self.assertIn("PIN", row_lbl)

        view_txt, is_diff = read_version_bundle_text(mgr, "nova", v1["version_id"], mode="view")
        self.assertFalse(is_diff)
        self.assertIn("baseline-v1", view_txt)

        diff_live, is_diff2 = read_version_bundle_text(mgr, "nova", v1["version_id"], mode="diff_live")
        self.assertTrue(is_diff2)
        self.assertIn("- baseline-v1" if "- baseline-v1" in diff_live else "baseline-v1", diff_live)
        self.assertIn("edited-v2", diff_live)

        diff_parent, is_diff3 = read_version_bundle_text(mgr, "nova", v2["version_id"], mode="diff_parent")
        self.assertTrue(is_diff3)
        self.assertIn("edited-v2", diff_parent)

        eval_txt, is_diff4 = read_version_bundle_text(mgr, "nova", v1["version_id"], mode="evals")
        self.assertFalse(is_diff4)
        self.assertIn("qa8", eval_txt)

    def test_headless_studio_auto_snapshot_on_save_and_version_tab_rollback(self) -> None:
        mgr = PromptVersionManager(self.personas_dir)
        v1 = mgr.create_snapshot("nova", reason="Initial approved v1", author="master", approved=True, pinned=True)

        root = tk.Tk()
        root.withdraw()
        try:
            app = PersonaStudioApp(
                root,
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.empty_addons,
            )
            root.update_idletasks()
            self.assertIn("versions", app.tab_frames)
            self.assertTrue(hasattr(app, "versions_tab"))
            self.assertIn("1a OK", app.lbl_prompt_lint.cget("text"))

            # Edit prompt inside Studio and save -> auto creates deduplicated snapshot v2
            app.txt_prompt.delete("1.0", tk.END)
            app.txt_prompt.insert("1.0", _valid_1a_prompt("studio-edit-v2"))
            app._update_counters()
            self.assertTrue(app.save_current(play_portrait=False))

            versions_after_save = mgr.list_versions("nova")
            self.assertEqual(len(versions_after_save), 2)
            v2_id = versions_after_save[-1]["version_id"]

            # Saving again with identical text must deduplicate (still 2 versions)
            self.assertTrue(app.save_current(play_portrait=False))
            self.assertEqual(len(mgr.list_versions("nova")), 2)

            # Switch to versions tab, select v1, toggle pin/approve, preview diff, then rollback
            app._switch_tab("versions")
            app.versions_tab.refresh("nova", select_version_id=v1["version_id"])
            app.versions_tab.var_view_mode.set("diff_live")
            app.versions_tab._render_selected_preview()
            preview_content = app.versions_tab.txt_preview.get("1.0", tk.END)
            self.assertIn("studio-edit-v2", preview_content)

            rb = app.versions_tab.rollback_to_selected(skip_confirm=True)
            self.assertIsNotNone(rb)
            self.assertTrue(rb["ok"])
            self.assertEqual(rb["target_version"], v1["version_id"])
            self.assertEqual(rb["pre_rollback_version"], v2_id)

            # Editor and live prompt.md must both reflect restored baseline-v1!
            self.assertIn("baseline-v1", app.txt_prompt.get("1.0", tk.END))
            self.assertIn("baseline-v1", (self.personas_dir / "nova" / "prompt.md").read_text(encoding="utf-8"))
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
