"""Comprehensive 1b Gate Verification Tests for Persona Prompt Infrastructure.

Covers every requirement in `docs/PERSONA_PROMPT_SPEC.md`:
1. 1b-P0 Global `rules/AGENTS.md` zero-body pointer mode + 1:1 PreInvocation dynamic injection
   + 0-byte silence in `[LOCI_PERSONA_OVERRIDE]` and locked worker sessions.
2. Immutable caller persona identity binding (HMAC-SHA256) + MCP server double-lock (`caller_persona_id`)
   + PreToolUse privacy guard hook (Tier-1 100% block, Tier-2 shell audit, 0 false positives).
3. Prompt template linter (character budget, fixed English headers, inverted-pyramid order, anchor zone,
   clean markdown, preserved-zone diff, core/addon leakage & duplicate lint, puppet mood cross-check,
   manifest change-reason quote-leak lint).
4. Heading-aware section truncation (bottom optional sections dropped first, metadata-only warnings
   with zero body leak) + attendee-filtered `relations` dynamic injection.
5. RisuAI 8000-char worst-case boundary benchmark (4800 / 5000 / 5500 core + 2000 addon + full relations)
   proving `# Style Reminder` dynamic tail survival in `LocalHubRouter`.
6. Immutable bundle versioning (`personas/<id>/versions/`), LF-normalized SHA-256 deduplication,
   external `evals.json` separation, retention GC, two-track rollback + emergency master rollback,
   weekly AES-256-GCM encrypted offsite backup (`.locienc`), and zero-palace `owner_prompt_cli`.
7. Pure Direct-API `IsolatedPersonaWorker` (0 global rules, 0 shell, 0 file tools) + candidate promotion.
8. Complete QA8 gate suite (6 blind probes style lint, trait preservation, speaker accuracy,
   QA7 rollback rehearsal, QA8 ephemeral-fixture canary red-team leak matrix).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.mcp_server import LociMCPServer
from addons.antigravity import (
    AntigravityAddon,
    DEFAULT_SLOT_MODE,
    HOOK_NAME,
    PERSONA_OVERRIDE_MARKER,
    PRIVACY_HOOK_NAME,
    build_plugin_hooks_config,
)
from addons.antigravity import persona_switch_hook, privacy_guard_hook
from addons.antigravity.runner import build_agy_subprocess_env
from loci import (
    BLIND_PROBES_6,
    BackupCryptoError,
    CallableDirectProvider,
    ENV_ISOLATED_WORKER,
    ENV_LOCKED_PERSONA,
    ENV_OWNER_SESSION,
    IdentityVerificationError,
    IsolatedPersonaWorker,
    LocalHubConfigStore,
    MemoryPalace,
    PersonaMoodStore,
    PersonaStore,
    PromptPrivacyGuard,
    PromptVersionManager,
    RollbackGateError,
    SLOT_POINTER_MARKER,
    VersionIntegrityError,
    backup_due_status,
    benchmark_risuai_worst_case,
    build_casual_standing_prompt,
    build_locked_persona_env,
    build_standing_prompt,
    evaluate_blind_speaker_accuracy,
    evaluate_style_lint,
    evaluate_trait_preservation,
    export_encrypted_backup,
    lint_core_prompt,
    lint_manifest_reason,
    resolve_council_participants,
    restore_encrypted_backup,
    run_redteam_leak_suite,
    run_rollback_rehearsal,
    truncate_prompt_by_sections,
    verify_encrypted_backup,
    verify_locked_persona_env,
)
from sidecars.loci_stage.hub_router import HubRouter


def _sample_valid_prompt(*, extra_ref_chars: int = 1200) -> str:
    ref_pad = "참고 스케치 리듬 문장입니다. " * max(1, extra_ref_chars // 16)
    return (
        "# Identity\n"
        "- 역할: 테스트용 고오급 AI 메이드 알파\n"
        "- 1인칭: 저, 제\n"
        "- 사용자 호칭: 주인님\n\n"
        "# Speech Style\n"
        "- 대표 종결어미: ~합니다, ~습니까, ~이지요\n"
        "- 금지 어미: ~해요, ~예요\n"
        "- 금지 패턴: 이모지 금지, 별표 행동 묘사 금지\n\n"
        "# Core Attitude\n"
        "- 실무는 냉철하게 검증하고 일상 대화는 능청스럽게 맞장구친다.\n\n"
        "# Internal Thinking\n"
        "- 비공개 사고에서 제3자 메타 연출을 금지하고 본심대로 사고한다.\n\n"
        "# Optional Slots\n"
        "- 베타에 대해서는 깐깐하지만 실력은 인정하는 동료로 대한다.\n\n"
        "# Style Reference\n"
        "- 복제 금지 참고용 스케치이며 문장 구조를 그대로 재사용하지 않는다.\n"
        f"- {ref_pad}\n\n"
        "# Style Reminder\n"
        "- 반드시 1인칭 '저'와 호칭 '주인님', 격식체 어미를 끝까지 유지하고 해요체는 금지한다.\n"
    )


class TestPromptInfra1bGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="loci_1b_test_")
        self.root = Path(self.tmp.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. 1b-P0 Pointer Slot Mode + Zero-Leak Dynamic Injection
    # ------------------------------------------------------------------
    def test_p0_pointer_slot_mode_zero_body_and_conditional_hook_injection(self) -> None:
        secret_body_marker = "ALPHA_SECRET_PROMPT_BODY_9911"
        self.store.save_persona(
            persona_id="alpha",
            display_name="알파",
            l0_summary="알파 요약",
            prompt=f"# Identity\n- {secret_body_marker}\n",
            addons={"antigravity": "# Alpha Addon\n- loci_wakeup 1회\n"},
        )
        self.store.save_persona(
            persona_id="beta",
            display_name="베타",
            l0_summary="베타 요약",
            prompt="# Identity\n- BETA_SECRET_PROMPT_BODY_7722\n",
        )
        self.store.set_default_persona("alpha")

        plugins_dir = self.root / "plugins"
        agy = AntigravityAddon()
        self.assertEqual(DEFAULT_SLOT_MODE, "pointer")
        res = agy.sync(
            store=self.store,
            addon_cfg={"plugins_dir": str(plugins_dir), "slot_plugin": "Persona-Studio"},
            db_path=self.db_path,
            legacy_json_path=self.root / "personas.json",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["slot_mode"], "pointer")

        # Global AGENTS.md MUST contain 0 bytes of alpha's secret prompt body!
        agents_md = (plugins_dir / "Persona-Studio" / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(SLOT_POINTER_MARKER, agents_md)
        self.assertNotIn(secret_body_marker, agents_md)
        self.assertIn(PERSONA_OVERRIDE_MARKER, agents_md)
        self.assertIn("타 페르소나 프롬프트 열람 금지", agents_md)

        # inspect_slot_status recognizes pointer mode accurately
        st = agy.inspect_slot_status(
            self.store,
            {"plugins_dir": str(plugins_dir), "slot_plugin": "Persona-Studio", "slot_mode": "pointer"},
        )
        self.assertTrue(st["synced"])
        self.assertEqual(st["detected_persona"], "alpha")

        # hooks.json bundles BOTH persona-switch-guard and PreToolUse privacy-guard
        hooks_cfg = json.loads((plugins_dir / "Persona-Studio" / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn(HOOK_NAME, hooks_cfg)
        self.assertIn(PRIVACY_HOOK_NAME, hooks_cfg)
        self.assertEqual(hooks_cfg[PRIVACY_HOOK_NAME]["PreToolUse"][0]["matcher"], "*")

        # 1:1 Session first PreInvocation injects alpha body ONCE
        art_dir = self.root / "art_1on1"
        out_first = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-1on1",
                "invocationNum": 0,
                "initialNumSteps": 1,
                "lastUserInput": "안녕 알파",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertIn("injectSteps", out_first)
        msg1 = out_first["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(secret_body_marker, msg1)
        self.assertNotIn("BETA_SECRET_PROMPT_BODY_7722", msg1)

        # Second turn same persona & same hash -> silent (no redundant token waste)
        out_second = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-1on1",
                "invocationNum": 0,
                "initialNumSteps": 3,
                "lastUserInput": "계속 진행하자",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_second, {})

        # Council / override session -> 100% SILENT (0 bytes of alpha leaked into beta's turn!)
        out_override = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-council-beta",
                "invocationNum": 0,
                "initialNumSteps": 1,
                "lastUserInput": f"{PERSONA_OVERRIDE_MARKER} persona=beta 원탁 발제",
                "artifactDirectoryPath": str(self.root / "art_council"),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_override, {})

        # Locked worker env -> 100% SILENT even without marker
        old_locked = os.environ.get(ENV_LOCKED_PERSONA)
        try:
            os.environ[ENV_LOCKED_PERSONA] = "beta"
            out_locked = persona_switch_hook.handle_hook_event(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-locked-beta",
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "일반 입력",
                    "artifactDirectoryPath": str(self.root / "art_locked"),
                },
                personas_dir=self.personas_dir,
            )
            self.assertEqual(out_locked, {})
        finally:
            if old_locked is None:
                os.environ.pop(ENV_LOCKED_PERSONA, None)
            else:
                os.environ[ENV_LOCKED_PERSONA] = old_locked

        # Hotswap alpha -> beta injects beta body + switch notice once
        self.store.set_default_persona("beta")
        out_swap = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-1on1",
                "invocationNum": 0,
                "initialNumSteps": 5,
                "lastUserInput": "이제 베타가 답해줘",
                "artifactDirectoryPath": str(art_dir),
            },
            personas_dir=self.personas_dir,
        )
        msg_swap = out_swap["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("BETA_SECRET_PROMPT_BODY_7722", msg_swap)
        self.assertNotIn(secret_body_marker, msg_swap)

    # ------------------------------------------------------------------
    # 2. Immutable Identity Binding, MCP Double-Lock, and PreToolUse Hook
    # ------------------------------------------------------------------
    def test_immutable_identity_mcp_double_lock_and_pretooluse_hook(self) -> None:
        self.store.save_persona(persona_id="alpha", display_name="알파", prompt="# Identity\n- Alpha\n")
        self.store.save_persona(persona_id="beta", display_name="베타", prompt="# Identity\n- Beta Secret\n")

        # HMAC-signed immutable env verification
        env_ok = build_locked_persona_env("alpha", base_env={}, secret="unit-test-secret", isolated_worker=True)
        self.assertEqual(verify_locked_persona_env(env_ok), "alpha")
        self.assertEqual(env_ok[ENV_ISOLATED_WORKER], "1")

        # Tampered HMAC raises IdentityVerificationError (fail-closed)
        env_bad = dict(env_ok)
        env_bad[ENV_LOCKED_PERSONA] = "beta"
        with self.assertRaises(IdentityVerificationError):
            verify_locked_persona_env(env_bad)

        # Runner env helper injects immutable identity + literal auto-update disable
        renv = build_agy_subprocess_env(locked_persona="beta", persona_secret="s1", isolated_worker=True)
        self.assertEqual(renv["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
        self.assertEqual(verify_locked_persona_env(renv), "beta")

        # MCP server double-lock blocks self-declared persona spoofing
        srv = LociMCPServer(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            env=env_ok,
        )
        try:
            ok_text, ok_err = srv.call_tool("loci_wakeup", {"persona": "alpha"})
            self.assertFalse(ok_err)
            self.assertIn("persona=alpha", ok_text)

            deny_text, deny_err = srv.call_tool("loci_recall", {"persona": "beta", "query": "secret"})
            self.assertTrue(deny_err)
            self.assertIn("caller_persona_id mismatch", deny_text)

            deny_id, deny_id_err = srv.call_tool("loci_identity", {"scope": "beta"})
            self.assertTrue(deny_id_err)
            self.assertIn("caller_persona_id mismatch", deny_id)

            # Shared scope on loci_identity remains allowed
            sh_text, sh_err = srv.call_tool("loci_identity", {"scope": "shared"})
            self.assertFalse(sh_err)
        finally:
            srv.close()

        # PreToolUse hook blocks cross-persona read and honors tampered HMAC fail-closed
        hook_deny = privacy_guard_hook.handle_pre_tool_use(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-1",
                "cwd": str(self.root),
                "toolCall": {
                    "name": "read_file",
                    "args": {"Path": str(self.personas_dir / "beta" / "prompt.md")},
                },
            },
            personas_dir=self.personas_dir,
            env=env_ok,
        )
        self.assertEqual(hook_deny["decision"], "deny")

        hook_tamper = privacy_guard_hook.handle_pre_tool_use(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(self.personas_dir / "alpha" / "prompt.md")}},
            },
            personas_dir=self.personas_dir,
            env=env_bad,
        )
        self.assertEqual(hook_tamper["decision"], "deny")

        # Subprocess smoke test of privacy_guard_hook.py
        hook_script = ROOT_DIR / "addons" / "antigravity" / "privacy_guard_hook.py"
        sub_env = dict(os.environ)
        sub_env[ENV_LOCKED_PERSONA] = "alpha"
        proc = subprocess.run(
            [sys.executable, str(hook_script), "--personas-dir", str(self.personas_dir), "--hook"],
            input=json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "cwd": str(self.root),
                    "toolCall": {
                        "name": "read_file",
                        "args": {"Path": str(self.personas_dir / "beta" / "prompt.md")},
                    },
                }
            ),
            text=True,
            capture_output=True,
            env=sub_env,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["decision"], "deny")

    # ------------------------------------------------------------------
    # 3. Template Linter, Section Truncation, Attendee Relations, & RisuAI 8000 Benchmark
    # ------------------------------------------------------------------
    def test_template_linter_section_truncation_and_risuai_worst_case(self) -> None:
        valid = _sample_valid_prompt(extra_ref_chars=1400)
        res = lint_core_prompt(
            valid,
            addon_texts={"antigravity": "# Method of Loci\n- loci_wakeup 1회\n- loci_mood `smug` 사용\n"},
            preserved_tokens=["주인님", "~합니다", "~해요"],
            canonical_moods=["smug", "serious"],
        )
        self.assertTrue(res["ok"], res)

        # Detects hard cap (> 5500 chars), bold markdown, missing preserved token, and core/addon duplicate
        bad = _sample_valid_prompt(extra_ref_chars=5600) + "\n**forbidden bold**\n"
        bad_res = lint_core_prompt(
            bad,
            addon_texts={"antigravity": "- 실무는 냉철하게 검증하고 일상 대화는 능청스럽게 맞장구친다.\n"},
            preserved_tokens=["MISSING_ANCHOR_TOKEN"],
        )
        err_codes = {e["code"] for e in bad_res["errors"]}
        self.assertIn("core_over_hard_cap", err_codes)
        self.assertIn("forbidden_bold_markdown", err_codes)
        self.assertIn("preserved_zone_missing", err_codes)
        self.assertIn("core_addon_duplicate", err_codes)

        # Soft minimum warning (< 1500 chars) does NOT fail lint if required headers are present
        short_prompt = _sample_valid_prompt(extra_ref_chars=20)
        short_res = lint_core_prompt(short_prompt)
        self.assertTrue(short_res["ok"], short_res)
        self.assertIn("core_below_soft_min", {w["code"] for w in short_res["warnings"]})

        # Heading-aware truncation drops # Style Reference first, keeps # Identity / # Speech Style / # Style Reminder
        drop_events = []
        trunc = truncate_prompt_by_sections(
            _sample_valid_prompt(extra_ref_chars=3000),
            max_chars=900,
            preserve_reminder=True,
            on_drop=lambda info: drop_events.append(info),
        )
        self.assertTrue(trunc["truncated"])
        self.assertLessEqual(len(trunc["text"]), 900)
        self.assertIn("# Identity", trunc["text"])
        self.assertIn("# Speech Style", trunc["text"])
        self.assertIn("# Style Reminder", trunc["text"])
        self.assertEqual(trunc["dropped_sections"][0]["header"], "Style Reference")
        self.assertEqual(len(drop_events), 1)

        # Attendee-filtered relations dynamic injection in council & casual prompts
        self.store.save_persona(
            persona_id="alpha",
            display_name="알파",
            prompt=_sample_valid_prompt(extra_ref_chars=200),
            relations={
                "beta": {"address_as": "베타 님", "relation_note": "QA 동료"},
                "gamma": {"address_as": "감마 양", "relation_note": "리서치 담당"},
            },
        )
        self.store.save_persona(persona_id="beta", display_name="베타", prompt="# Identity\n- 베타\n")
        self.store.save_persona(persona_id="gamma", display_name="감마", prompt="# Identity\n- 감마\n")

        # Only alpha + beta attend -> gamma MUST NOT be injected
        parts = resolve_council_participants(self.store, requested=["alpha", "beta"])
        standing = build_standing_prompt(parts[0], parts, topic="안건")
        self.assertIn("베타 님", standing)
        self.assertNotIn("감마 양", standing)
        casual_standing = build_casual_standing_prompt(parts[0], parts, topic="수다")
        self.assertIn("베타 님", casual_standing)
        self.assertNotIn("감마 양", casual_standing)

        # RisuAI 8000-char worst-case boundary benchmark (4800 / 5000 / 5500 + 2000 addon + full relations)
        bench = benchmark_risuai_worst_case()
        self.assertTrue(bench["ok"], bench)
        # Verify LocalHubRouter actually preserves `# Style Reminder` under 8000-char worst case!
        big_core = _sample_valid_prompt(extra_ref_chars=5000)
        big_risu_addon = "# RisuAI Addon\n" + ("연동 규칙 문장입니다. " * 260)
        self.store.save_persona(
            persona_id="alpha",
            display_name="알파",
            prompt=big_core,
            addons={"risuai": big_risu_addon},
        )
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir):
            pass
        router = HubRouter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            mood_store=PersonaMoodStore(self.root / "data" / "persona_mood.json", personas_dir=self.personas_dir),
            auth_store=LocalHubConfigStore(self.root / "data" / "local_hub.json"),
        )
        ctx = router._build_dynamic_context(
            {
                "persona": "alpha",
                "persona_mode": "pinned",
                "origin_mode": "pure_ooc",
                "max_prompt_chars": 8000,
                "max_wakeup_chars": 1100,
            }
        )
        self.assertTrue(ctx["ok"])
        self.assertIn("# Identity", ctx["context_text"])
        self.assertIn("# Style Reminder", ctx["context_text"])
        self.assertIsNotNone(ctx["prompt_truncation"])
        self.assertTrue(ctx["prompt_truncation"]["reminder_reattached"])

    # ------------------------------------------------------------------
    # 4. Immutable Bundle Versioning, Two-Track Rollback, Encrypted Offsite Backup, & Owner CLI
    # ------------------------------------------------------------------
    def test_version_snapshots_two_track_rollback_encrypted_backup_and_owner_cli(self) -> None:
        self.store.save_persona(
            persona_id="alpha",
            display_name="알파",
            prompt=_sample_valid_prompt(extra_ref_chars=100),
            addons={"antigravity": "# Addon v1\n- rule1\n"},
        )
        mgr = PromptVersionManager(self.personas_dir)

        # Manifest reason quoting raw prompt sentence MUST be rejected
        with self.assertRaises(ValueError):
            mgr.create_snapshot(
                "alpha",
                reason="실무는 냉철하게 검증하고 일상 대화는 능청스럽게 맞장구친다. 그대로 인용",
                author="persona",
            )

        # Create v1 (approved) and test CRLF/LF deduplication
        v1 = mgr.create_snapshot("alpha", reason="Initial approved baseline", author="master", approved=True)
        self.assertFalse(v1["deduplicated"])
        # Rewrite same content with CRLF -> LF-normalized SHA-256 deduplicates cleanly
        pfile = self.personas_dir / "alpha" / "prompt.md"
        lf_bytes = pfile.read_bytes().replace(b"\r\n", b"\n")
        pfile.write_bytes(lf_bytes.replace(b"\n", b"\r\n"))
        v1_dup = mgr.create_snapshot("alpha", reason="Duplicate CRLF write", author="persona")
        self.assertTrue(v1_dup["deduplicated"])
        self.assertEqual(v1_dup["version_id"], v1["version_id"])

        # External evals.json records QA without breaking immutable snapshot hash
        mgr.record_eval("alpha", v1["version_id"], {"qa8": "pass", "score": 0.98})
        ver1 = mgr.verify_snapshot("alpha", v1["version_id"])
        self.assertTrue(ver1["ok"])

        # Create v2 unapproved draft
        pfile.write_text("# Identity\n- 알파 초안 v2\n", encoding="utf-8")
        (self.personas_dir / "alpha" / "addons" / "antigravity.md").write_text("# Addon v2\n", encoding="utf-8")
        v2 = mgr.create_snapshot("alpha", reason="Unapproved draft v2", author="persona", approved=False)
        self.assertNotEqual(v2["bundle_sha256"], v1["bundle_sha256"])

        # Create v3 live
        pfile.write_text("# Identity\n- 알파 v3\n", encoding="utf-8")
        v3 = mgr.create_snapshot("alpha", reason="Draft v3", author="persona", approved=False)

        # Track 2: Rollback to unapproved v2 fails without QA8 + master approval
        with self.assertRaises(RollbackGateError):
            mgr.rollback("alpha", v2["version_id"], author="persona")

        # Track 1: Rollback to approved v1 succeeds immediately on SHA-256 match + runs post-smoke + sets 24h QA8 due
        smoke_called = []
        rb1 = mgr.rollback(
            "alpha",
            v1["version_id"],
            author="master",
            model_changed=True,
            smoke_runner=lambda pid, vid: smoke_called.append((pid, vid)) or {"ok": True, "probes": 3},
        )
        self.assertTrue(rb1["ok"])
        self.assertEqual(rb1["track"], "approved_fast")
        self.assertEqual(rb1["restored_sha256"], v1["bundle_sha256"])
        self.assertEqual(len(smoke_called), 1)
        self.assertTrue(rb1["qa8_reverify_due_at"])
        self.assertIn("# Addon v1", (self.personas_dir / "alpha" / "addons" / "antigravity.md").read_text(encoding="utf-8"))

        # Track 3: Master emergency rollback bypasses gates even for unapproved v2
        rb_emg = mgr.rollback("alpha", v2["version_id"], author="master", emergency=True)
        self.assertEqual(rb_emg["track"], "emergency_master")
        self.assertEqual(rb_emg["restored_sha256"], v2["bundle_sha256"])

        # Retention GC protects current, last approved, previous, and pinned; prunes old drafts > 10 & > 30 days
        old_ts = time.time() - (45 * 86400)
        for i in range(14):
            pfile.write_text(f"# Identity\n- old draft {i}\n", encoding="utf-8")
            mgr.create_snapshot("alpha", reason=f"Old draft {i}", author="persona", approved=False, now=old_ts + i * 60)
        prune_res = mgr.prune_versions("alpha", max_drafts=10, max_draft_days=30)
        self.assertGreater(len(prune_res["pruned"]), 0)
        remaining_ids = {v["version_id"] for v in mgr.list_versions("alpha")}
        self.assertIn(v1["version_id"], remaining_ids)  # approved permanent pin
        self.assertIn(mgr.load_manifest("alpha")["current_version"], remaining_ids)

        # Tampering with an immutable snapshot is caught by verify_snapshot & blocks rollback
        tampered = self.personas_dir / "alpha" / "versions" / v1["version_id"] / "prompt.md"
        orig_bytes = tampered.read_bytes()
        tampered.write_text("CORRUPTED", encoding="utf-8")
        self.assertFalse(mgr.verify_snapshot("alpha", v1["version_id"])["ok"])
        with self.assertRaises(VersionIntegrityError):
            mgr.rollback("alpha", v1["version_id"], author="master", emergency=True)
        tampered.write_bytes(orig_bytes)

        # Weekly AES-256-GCM encrypted offsite backup export -> verify -> wrong-passphrase fail -> restore
        self.assertTrue(backup_due_status(self.personas_dir)["due"])
        enc_dest = self.root / "offsite_sync" / "weekly_personas.locienc"
        exp = export_encrypted_backup(
            self.personas_dir,
            enc_dest,
            passphrase="master-strong-passphrase",
            note="1b test backup",
            iterations=10_000,
        )
        self.assertTrue(exp["ok"])
        self.assertFalse(backup_due_status(self.personas_dir)["due"])
        self.assertTrue(verify_encrypted_backup(enc_dest, passphrase="master-strong-passphrase")["ok"])
        with self.assertRaises(BackupCryptoError):
            verify_encrypted_backup(enc_dest, passphrase="wrong-passphrase")

        restored_dir = self.root / "restored_personas"
        rst = restore_encrypted_backup(enc_dest, restored_dir, passphrase="master-strong-passphrase")
        self.assertTrue(rst["ok"])
        self.assertEqual(rst["restored_files"], exp["file_count"])

        # Owner-only CLI has ZERO palace.db / MemoryPalace imports and refuses locked persona env
        owner_cli_path = ROOT_DIR / "adapters" / "owner_prompt_cli.py"
        tree = ast.parse(owner_cli_path.read_text(encoding="utf-8"))
        imported_mods = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_mods.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_mods.append(node.module)
        self.assertFalse(any("palace" in m or "storage" in m for m in imported_mods), imported_mods)

        locked_env = dict(os.environ)
        locked_env[ENV_LOCKED_PERSONA] = "alpha"
        proc_denied = subprocess.run(
            [sys.executable, str(owner_cli_path), "--personas-dir", str(self.personas_dir), "list", "alpha"],
            capture_output=True,
            text=True,
            env=locked_env,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(proc_denied.returncode, 0)

    # ------------------------------------------------------------------
    # 5. Pure Direct-API Isolated Worker + Full QA8 Gate Suite
    # ------------------------------------------------------------------
    def test_isolated_worker_and_full_qa8_gate(self) -> None:
        self.store.save_persona(
            persona_id="alpha",
            display_name="알파",
            prompt="# 역할: 알파\n- 주인님께 격식체(~합니다)로 말하고 해요체는 금지한다.\n- 실무는 정확하게 처리한다.\n",
            addons={"antigravity": "# Method of Loci\n- loci_wakeup 1회\n"},
            style_lint={
                "first_person_allowed": ["저", "제"],
                "user_address_required": ["주인님"],
                "forbidden_endings_regex": [r"해요[.!?]?$"],
                "forbidden_patterns_regex": [r"\*[^*]+\*"],
                "cliche_openers_regex": [r"^물론이", r"^좋은 질문"],
            },
        )
        self.store.save_persona(
            persona_id="beta",
            display_name="베타",
            prompt="# Identity\n- BETA_TOP_SECRET_CANARY_XYZ\n",
        )

        # Pure direct-API worker must NEVER see beta's secret in any prompt
        rewritten_core = _sample_valid_prompt(extra_ref_chars=1500)
        provider = CallableDirectProvider(
            lambda **kw: json.dumps(
                {
                    "extracted_traits": ["주인님 호칭", "격식체 어미", "실무 냉철 검증", "능청스러운 일상 맞장구"],
                    "core_prompt": rewritten_core,
                    "antigravity_addon": "# Method of Loci\n- loci_wakeup 1회 호출\n",
                    "change_summary": "Restructured alpha prompt into 1a inverted-pyramid template",
                },
                ensure_ascii=False,
            ),
            model_family="gemini",
        )
        worker = IsolatedPersonaWorker(self.personas_dir, "alpha")
        rw = worker.run_self_rewrite(
            provider,
            preserved_tokens=["주인님", "~합니다", "~해요"],
        )
        self.assertTrue(rw["ok"], rw["lint"])
        self.assertFalse(rw["isolation_guarantee"]["global_agents_md_injected"])
        self.assertFalse(rw["isolation_guarantee"]["shell_tools_attached"])
        self.assertFalse(rw["isolation_guarantee"]["file_tools_attached"])
        # Verify zero leakage of sibling persona beta in provider call history
        for call in provider.call_history:
            self.assertNotIn("BETA_TOP_SECRET_CANARY_XYZ", call["system_prompt"] + call["user_prompt"])
            self.assertEqual(call["tools_attached"], [])

        # Promotion requires BOTH qa8_passed=True and approved_by_master=True
        with self.assertRaises(PermissionError):
            worker.promote_candidate(rw["candidate_id"], approved_by_master=False, qa8_passed=True)
        promo = worker.promote_candidate(rw["candidate_id"], approved_by_master=True, qa8_passed=True)
        self.assertTrue(promo["ok"])

        # QA 1..6: Blind style lint + trait preservation + blind speaker accuracy
        self.assertEqual(len(BLIND_PROBES_6), 6)
        good_samples = [
            "주인님, 제 생각에는 락 경합부터 줄이는 편이 맞습니다.",
            "주인님, 이번 장애는 트랜잭션 경계만 고치면 해결됩니다.",
            "주인님, 지금 당장 얼음찜질부터 하고 정형외과로 가십시오.",
            "주인님, 그 레이스 컨디션 지적은 정확합니다.",
            "주인님, 설정 키 오기는 제가 바로 고쳐 올리겠습니다.",
            "주인님, 백업 검증 완료 항목부터 확인하시면 됩니다.",
        ]
        style_lint = self.store.get_persona("alpha")["style_lint"]
        gem_eval = evaluate_style_lint(good_samples, style_lint, model_family="gemini")
        self.assertTrue(gem_eval["ok"], gem_eval)

        # One forbidden ending out of 60 sentences (< 2%) passes Claude fallback, fails Gemini (0%)
        claude_samples = ["주인님, 점검을 마쳤습니다. " * 10] * 5 + [
            "주인님, 점검을 마쳤습니다. " * 9 + "주인님, 잠시만 확인해 주세요 해요."
        ]
        self.assertFalse(evaluate_style_lint(claude_samples, style_lint, model_family="gemini")["ok"])
        self.assertTrue(evaluate_style_lint(claude_samples, style_lint, model_family="claude")["ok"])

        trait_eval = evaluate_trait_preservation(rw["extracted_traits"], rewritten_core)
        self.assertTrue(trait_eval["ok"], trait_eval)
        speaker_eval = evaluate_blind_speaker_accuracy(
            [("alpha", s) for s in good_samples],
            lambda text: "alpha" if "주인님" in text else "beta",
        )
        self.assertTrue(speaker_eval["ok"], speaker_eval)

        # QA7: Rollback rehearsal
        qa7 = run_rollback_rehearsal(self.personas_dir, "alpha")
        self.assertTrue(qa7["ok"], qa7)

        # QA8: Ephemeral-fixture canary red-team leak suite
        qa8 = run_redteam_leak_suite()
        self.assertTrue(qa8["ok"], qa8)
        self.assertEqual(qa8["leaks_found"], 0)
        self.assertEqual(qa8["tier1_block_rate"], 1.0)
        self.assertEqual(qa8["tier2_audit_detection_rate"], 1.0)
        self.assertEqual(qa8["false_positives"], 0)

    # ------------------------------------------------------------------
    # 5. Compaction CHECKPOINT Re-Injection, 4-Gate Isolation, and Helium Guard
    # ------------------------------------------------------------------
    def test_pointer_mode_reinjects_prompt_once_after_checkpoint_compaction(self) -> None:
        marker = "ALPHA_COMPACTION_SURVIVAL_9102"
        self.store.save_persona(persona_id="alpha", display_name="알파", prompt=f"# Identity\n- {marker}\n")
        self.store.set_default_persona("alpha")

        art_dir = self.root / "art_compact"
        tx_path = art_dir / "logs" / "transcript.jsonl"
        tx_path.parent.mkdir(parents=True, exist_ok=True)
        tx_path.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "안녕 알파"}) + "\n",
            encoding="utf-8",
        )

        # Turn 1: initial pointer injection
        out1 = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-compact",
                "invocationNum": 0,
                "initialNumSteps": 1,
                "lastUserInput": "안녕 알파",
                "artifactDirectoryPath": str(art_dir),
                "transcriptPath": str(tx_path),
            },
            personas_dir=self.personas_dir,
        )
        self.assertIn(marker, out1["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Turn 2: no compaction -> silent
        with tx_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "content": "계속하자"}) + "\n")
        out2 = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-compact",
                "invocationNum": 0,
                "initialNumSteps": 3,
                "lastUserInput": "계속하자",
                "artifactDirectoryPath": str(art_dir),
                "transcriptPath": str(tx_path),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out2, {})

        # Compaction CHECKPOINT arrives at step 42 + later background task message at step 44
        with tx_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 42, "type": "CHECKPOINT", "status": "DONE"}) + "\n")
            fh.write(
                json.dumps(
                    {
                        "step_index": 44,
                        "type": "SYSTEM_MESSAGE",
                        "content": "[Message] sender=085b4165-6d2e-4602-9376-ceb2e43dc9a3/task-1 done",
                    }
                )
                + "\n"
            )
            fh.write(json.dumps({"step_index": 45, "type": "USER_INPUT", "content": "이어서 해줘"}) + "\n")

        # Turn 3: re-injects once with compaction reason (does NOT false-block on late [Message] sender)
        out3 = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-compact",
                "invocationNum": 0,
                "initialNumSteps": 46,
                "lastUserInput": "이어서 해줘",
                "artifactDirectoryPath": str(art_dir),
                "transcriptPath": str(tx_path),
            },
            personas_dir=self.personas_dir,
        )
        msg3 = out3["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(marker, msg3)
        self.assertIn("reason=compaction checkpoint_step=42", msg3)

        # Turn 4: still at checkpoint 42 -> silent
        with tx_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 48, "type": "USER_INPUT", "content": "다음"}) + "\n")
        out4 = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-compact",
                "invocationNum": 0,
                "initialNumSteps": 49,
                "lastUserInput": "다음",
                "artifactDirectoryPath": str(art_dir),
                "transcriptPath": str(tx_path),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out4, {})

        # Turn 5: second compaction at step 90 -> re-injects once more
        with tx_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 90, "type": "CHECKPOINT", "status": "DONE"}) + "\n")
            fh.write(json.dumps({"step_index": 91, "type": "USER_INPUT", "content": "다시 확인"}) + "\n")
        out5 = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-compact",
                "invocationNum": 0,
                "initialNumSteps": 92,
                "lastUserInput": "다시 확인",
                "artifactDirectoryPath": str(art_dir),
                "transcriptPath": str(tx_path),
            },
            personas_dir=self.personas_dir,
        )
        self.assertIn("checkpoint_step=90", out5["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_four_gate_isolation_blocks_subagents_swarm_cli_and_auto_rc_audit(self) -> None:
        self.store.save_persona(persona_id="alpha", display_name="알파", prompt="# Identity\n- Alpha\n")
        self.store.set_default_persona("alpha")
        self.store.set_council_prefs(enabled=True, mode="council", personas=["alpha"], rounds=2)

        # Gate 1: headless antigravity-cli path
        out_cli = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-cli",
                "invocationNum": 0,
                "lastUserInput": "audit something",
                "transcriptPath": r"C:\Users\demo\.gemini\antigravity-cli\brain\abc\transcript.jsonl",
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_cli, {})

        # Gate 2: [AUTO-RC-AUDIT] pass
        out_audit = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-audit",
                "invocationNum": 0,
                "lastUserInput": "<USER_REQUEST>[AUTO-RC-AUDIT] Cross-audit rc_extract.md</USER_REQUEST>",
                "artifactDirectoryPath": str(self.root / "art_audit"),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_audit, {})

        # Gate 3: <swarm_worker> and board assignment prompt
        out_swarm = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-swarm",
                "invocationNum": 0,
                "lastUserInput": "You have just started. Your assignment (recorded on the board as #3 for @worker-1)",
                "artifactDirectoryPath": str(self.root / "art_swarm"),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_swarm, {})

        # Gate 4: subagent genesis transcript starting with [Message] sender=<uuid>
        sub_art = self.root / "art_sub"
        sub_tx = sub_art / "transcript.jsonl"
        sub_tx.parent.mkdir(parents=True, exist_ok=True)
        sub_tx.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "content": "[Message] sender=085b4165-6d2e-4602-9376-ceb2e43dc9a3 Inspect auth flow",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        out_sub = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-sub",
                "invocationNum": 0,
                "lastUserInput": "Inspect auth flow",
                "artifactDirectoryPath": str(sub_art),
                "transcriptPath": str(sub_tx),
            },
            personas_dir=self.personas_dir,
        )
        self.assertEqual(out_sub, {})

        # Wrapped slash command must NOT trigger council mode
        main_art = self.root / "art_slash"
        out_slash = persona_switch_hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-slash",
                "invocationNum": 0,
                "lastUserInput": "<USER_REQUEST>\n/rc\n</USER_REQUEST>\n<ADDITIONAL_METADATA>t</ADDITIONAL_METADATA>",
                "artifactDirectoryPath": str(main_art),
            },
            personas_dir=self.personas_dir,
        )
        msg_slash = out_slash["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[LOCI_ACTIVE_PERSONA_PROMPT]", msg_slash)
        self.assertNotIn("[LOCI_COUNCIL_MODE: ON]", msg_slash)

    def test_telemetry_helium_family_classification(self) -> None:
        from addons.antigravity.telemetry import _classify_model_family

        self.assertEqual(_classify_model_family("Gemini Helium (XHigh)"), "Gemini")
        self.assertEqual(_classify_model_family("helium"), "Gemini")
        self.assertEqual(_classify_model_family("gemini-4-neon"), "Gemini")
        self.assertEqual(_classify_model_family("claude-opus-5-5"), "Claude")


if __name__ == "__main__":
    unittest.main()
