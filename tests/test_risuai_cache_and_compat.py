"""Unit, golden, security, and Node.js contract tests for #170 and #224 (v4.6.0 / plugin v2.5.0)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.studio_hub_presenter import StudioHubQuarantinePresenter
from addons.risuai.plugin_builder import PLUGIN_VERSION, build_loci_plugin_js
from loci import (
    DEFAULT_DOS_CHAR_CEILING,
    KNOWN_ALLOWED_ORIGIN_PRESETS,
    LocalHubConfigStore,
    MemoryPalace,
    PersonaMoodStore,
    PersonaStore,
    TOKEN_ESTIMATOR_VERSION,
    classify_hub_origin,
    estimate_tokens,
    estimate_tokens_detail,
    evaluate_cache_thresholds,
    normalize_allowed_origin,
    truncate_prompt_to_tokens,
    truncate_text_to_tokens,
)
from sidecars.loci_stage.hub_router import HubRouter


class TestTokenBudgetCore(unittest.TestCase):
    def test_estimator_script_weights_monotonic_and_conservative(self) -> None:
        self.assertEqual(estimate_tokens(""), 0)
        en = estimate_tokens_detail("Hello world " * 40)
        ko = estimate_tokens_detail("안녕하세요 주인님 오늘 작업합니다 " * 20)
        cjk = estimate_tokens_detail("漢字テスト文字列 " * 30)
        code = estimate_tokens_detail("def f(x: int) -> dict[str, int]: return {'v': x * 2}\n" * 10)
        emoji = estimate_tokens_detail("🔥✨🎯" * 10)

        for d in (en, ko, cjk, code, emoji):
            self.assertEqual(d["estimator"], TOKEN_ESTIMATOR_VERSION)
            self.assertGreaterEqual(d["tokens"], int(d["raw_estimate"]))
            self.assertGreater(d["tokens"], 0)

        # Hangul/CJK must cost significantly more tokens per char than plain ASCII prose
        ko_ratio = ko["tokens"] / ko["chars"]
        en_ratio = en["tokens"] / en["chars"]
        self.assertGreater(ko_ratio, en_ratio * 2.2)
        self.assertGreater(cjk["tokens"] / cjk["chars"], en_ratio * 2.5)
        self.assertGreater(emoji["tokens"] / emoji["chars"], 1.5)

        # Band checks against typical BPE/SentencePiece ranges (conservative upper bias)
        self.assertTrue(0.20 <= en_ratio <= 0.42, f"unexpected en_ratio={en_ratio}")
        self.assertTrue(0.65 <= ko_ratio <= 1.15, f"unexpected ko_ratio={ko_ratio}")

    def test_cache_threshold_metadata_zero_padding(self) -> None:
        self.assertEqual(
            evaluate_cache_thresholds(500),
            {"1024": False, "2048": False, "4096": False},
        )
        self.assertEqual(
            evaluate_cache_thresholds(1500),
            {"1024": True, "2048": False, "4096": False},
        )
        self.assertEqual(
            evaluate_cache_thresholds(4096),
            {"1024": True, "2048": True, "4096": True},
        )

    def test_truncate_text_and_prompt_preserve_reminder_and_allow_long_english(self) -> None:
        long_en = "Detailed English instruction line for persona stability. " * 170  # ~9690 chars, ~2700 tok
        self.assertGreater(len(long_en), 8000)
        res_en = truncate_prompt_to_tokens(
            f"# Identity\n{long_en}\n\n# Style Reminder\nKeep formal tone.",
            max_tokens=4500,
            hard_char_cap=DEFAULT_DOS_CHAR_CEILING,
        )
        self.assertFalse(res_en["truncated"])
        self.assertGreater(res_en["final_chars"], 8000)

        # Section-aware drop order preserves # Identity, # Speech Style, and # Style Reminder
        bloated_prompt = (
            "# Identity\nCore identity anchor.\n\n"
            "# Speech Style\nStrict formal maid style.\n\n"
            "# Core Attitude\n" + ("Attitude rule line.\n" * 60) + "\n"
            "# Optional Slots\n" + ("Optional detail line.\n" * 80) + "\n"
            "# Style Reference\n" + ("Sample sentence line.\n" * 80) + "\n"
            "# Style Reminder\nNever break formal maid tone."
        )
        trimmed = truncate_prompt_to_tokens(bloated_prompt, max_tokens=260, preserve_reminder=True)
        self.assertTrue(trimmed["truncated"])
        dropped_headers = [d["header"] for d in trimmed["dropped_sections"]]
        self.assertIn("Style Reference", dropped_headers)
        self.assertIn("Style Reminder", trimmed["text"])
        self.assertIn("Core identity anchor.", trimmed["text"])
        self.assertLessEqual(trimmed["final_tokens"], 260)

        text_trim = truncate_text_to_tokens("라인 하나\n라인 둘\n라인 셋\n라인 넷\n라인 다섯", max_tokens=18)
        self.assertTrue(text_trim["truncated"])
        self.assertLessEqual(text_trim["final_tokens"], 18)


class TestHubAuthOriginHardening(unittest.TestCase):
    def test_allowed_origin_validation_and_presets(self) -> None:
        self.assertEqual(normalize_allowed_origin("https://risuai.xyz/"), "https://risuai.xyz")
        self.assertEqual(normalize_allowed_origin("HTTPS://RISUAI.XYZ:443"), "https://risuai.xyz")
        self.assertEqual(normalize_allowed_origin("https://example.local:8443/"), "https://example.local:8443")

        for bad in (
            "",
            "*",
            "https://*.risuai.xyz",
            "null",
            "NULL",
            "http://risuai.xyz",
            "https://risuai.xyz/app",
            "https://risuai.xyz?foo=1",
            "https://user:pass@risuai.xyz",
            "ftp://risuai.xyz",
        ):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                normalize_allowed_origin(bad)

        self.assertTrue(any(p["origin"] == "https://risuai.xyz" for p in KNOWN_ALLOWED_ORIGIN_PRESETS))

    def test_origin_absent_vs_null_and_whitelist(self) -> None:
        self.assertEqual(classify_hub_origin(""), (True, "", "absent"))
        self.assertEqual(classify_hub_origin("null"), (True, "", "null"))
        self.assertEqual(classify_hub_origin("http://127.0.0.1:5000"), (True, "http://127.0.0.1:5000", "loopback"))
        self.assertEqual(
            classify_hub_origin("https://risuai.xyz", extra_origins=["https://risuai.xyz"]),
            (True, "https://risuai.xyz", "whitelisted"),
        )
        self.assertEqual(
            classify_hub_origin("https://risuai.xyz.evil.com", extra_origins=["https://risuai.xyz"]),
            (False, "", "rejected"),
        )

        with tempfile.TemporaryDirectory() as tmp:
            cfg_store = LocalHubConfigStore(Path(tmp) / "local_hub.json")
            # Default allowed_origins is empty (opt-in)
            self.assertEqual(cfg_store.get_allowed_origins(), [])
            with self.assertRaises(ValueError):
                cfg_store.set_allowed_origins(["*"])
            saved = cfg_store.set_allowed_origins(["https://risuai.xyz/"])
            self.assertEqual(saved, ["https://risuai.xyz"])

            # Origin: null requires token on protected endpoints and never echoes Origin
            r_unauth = cfg_store.validate_request(
                host_header="127.0.0.1:8765",
                origin_header="null",
                require_token=True,
            )
            self.assertFalse(r_unauth["ok"])
            self.assertEqual(r_unauth["status"], 401)
            self.assertEqual(r_unauth["echo_origin"], "")
            self.assertEqual(r_unauth["diagnostics"]["origin_kind"], "null")
            self.assertTrue(r_unauth["diagnostics"]["preflight_enforced"])
            self.assertTrue(bool(r_unauth["diagnostics"]["origin_warning"]))

            r_ok = cfg_store.validate_request(
                host_header="127.0.0.1:8765",
                origin_header="null",
                alt_token_header=cfg_store.get_token(),
                require_token=True,
            )
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["echo_origin"], "")
            self.assertEqual(r_ok["origin_kind"], "null")

            # DNS rebinding Host rejected even with valid token & origin
            r_rebind = cfg_store.validate_request(
                host_header="evil.com:8765",
                origin_header="https://risuai.xyz",
                alt_token_header=cfg_store.get_token(),
                require_token=True,
            )
            self.assertFalse(r_rebind["ok"])
            self.assertEqual(r_rebind["error"], "invalid_host")


class TestHubSplitCacheAndPresenter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        long_en_body = "Maintain crisp architecture precision. " * 230  # ~8970 chars (> 8000 legacy char cap)
        self.store.save_persona(
            persona_id="angela",
            display_name="안젤라",
            aliases=["안젤라"],
            prompt=f"# Identity\n{long_en_body}\n\n# Speech Style\nFormal maid.\n\n# Style Reminder\nStay formal.",
        )
        self.store.set_default_persona("angela")
        self.auth_store = LocalHubConfigStore(self.root / "data" / "local_hub.json")
        self.mood_store = PersonaMoodStore(self.root / "data" / "persona_mood.json", personas_dir=self.personas_dir)
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.remember(
                title="고정 핵심 원칙",
                body="주인님 확정 절대 원칙",
                scope="shared",
                wing="projects",
                room="core",
                hall="rule",
                importance=5,
                pinned=True,
            )
            palace.remember(
                title="안젤라 고정 유대",
                body="전용 기억 궁전 개설",
                persona="angela",
                wing="private",
                room="bond",
                hall="episode",
                importance=5,
                pinned=True,
            )
        self.clock = [datetime(2026, 12, 19, 23, 59, tzinfo=timezone(timedelta(hours=9)))]
        self.router = HubRouter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            mood_store=self.mood_store,
            auth_store=self.auth_store,
            now_provider=lambda: self.clock[0],
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _ctx(self, body: Dict[str, Any]) -> Dict[str, Any]:
        hdrs = {"Host": "127.0.0.1:8765", "X-Loci-Hub-Token": self.auth_store.get_token()}
        st, payload, _ = self.router.handle_post("/api/v1/palace/context", body, hdrs)
        self.assertEqual(st, 200, payload)
        return payload

    def test_static_prefix_byte_identical_across_midnight_and_dynamic_writes(self) -> None:
        t1 = self._ctx(
            {
                "origin_mode": "pure_ooc",
                "query": "첫 질문",
                "previous_persona": "helena",
                "max_prompt_tokens": 6000,
                "max_wakeup_tokens": 1200,
            }
        )
        self.assertEqual(t1["budget_mode"], "tokens")
        self.assertEqual(t1["layout_mode"], "split")
        self.assertIn("context_text", t1)
        self.assertIn("static_prefix", t1)
        self.assertIn("dynamic_tail", t1)
        self.assertTrue(len(t1["static_hash"]) == 12)
        self.assertNotIn("LOCI PERSONA SWITCH", t1["static_prefix"])
        self.assertIn("LOCI PERSONA SWITCH", t1["dynamic_tail"])
        self.assertNotIn("23:59", t1["static_prefix"])
        self.assertIn("23:59", t1["dynamic_tail"])
        self.assertIn("token_usage", t1)
        self.assertIn("cache_thresholds", t1["token_usage"])
        # English prompt > 8000 chars must NOT be truncated when max_prompt_tokens=6000 is set
        self.assertGreater(len(t1["static_prefix"]), 8500)
        self.assertIsNone(t1["prompt_truncation"])

        # Advance past midnight and write new lounge + non-pinned episode
        self.clock[0] = datetime(2026, 12, 20, 0, 5, tzinfo=timezone(timedelta(hours=9)))
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            palace.remember(
                title="새 자정 티타임",
                body="라운지에 새로 올라온 글",
                scope="shared",
                wing="lounge",
                room="main",
                hall="chat",
                importance=3,
            )
            palace.remember(
                title="새 일반 에피소드",
                body="방금 저장한 대화",
                persona="angela",
                wing="private",
                room="episodes",
                hall="episode",
                importance=4,
                pinned=False,
            )

        t2 = self._ctx(
            {
                "origin_mode": "pure_ooc",
                "query": "자정 티타임",
                "max_prompt_tokens": 6000,
                "max_wakeup_tokens": 1200,
            }
        )
        self.assertEqual(t1["static_hash"], t2["static_hash"])
        self.assertEqual(t1["static_prefix"], t2["static_prefix"])
        self.assertNotEqual(t1["dynamic_tail"], t2["dynamic_tail"])
        self.assertIn("00:05", t2["dynamic_tail"])
        self.assertIn("새 자정 티타임", t2["dynamic_tail"])
        self.assertIn("새 일반 에피소드", t2["dynamic_tail"])

        # Legacy chars request remains backward compatible
        t_legacy = self._ctx(
            {
                "origin_mode": "pure_ooc",
                "layout_mode": "legacy_tail",
                "max_prompt_chars": 8000,
                "max_wakeup_chars": 1100,
                "reminder_lines": 4,
            }
        )
        self.assertEqual(t_legacy["budget_mode"], "chars")
        self.assertEqual(t_legacy["layout_mode"], "legacy_tail")
        self.assertIsNotNone(t_legacy["prompt_truncation"])
        self.assertGreaterEqual(len(t_legacy["dynamic_tail"].split("LOCI TURN REMINDER")[1].strip().splitlines()), 3)

    def test_studio_presenter_allowed_origins_opt_in_and_rejection(self) -> None:
        presenter = StudioHubQuarantinePresenter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            health_probe=lambda _url: {"reachable": True, "status": 200, "hub_version": "v1"},
            token_store=self.auth_store,
        )
        snap = presenter.load_snapshot_sync()
        self.assertEqual(snap["allowed_origins"], [])
        self.assertTrue(len(snap["origin_presets"]) >= 1)

        # Valid preset save
        self.assertTrue(presenter.request_set_allowed_origins(["https://risuai.xyz/"]))
        deadline = time.time() + 3.0
        evt = None
        while time.time() < deadline:
            evts = presenter.drain_events()
            if evts:
                evt = evts[0]
                break
            time.sleep(0.02)
        self.assertIsNotNone(evt)
        self.assertTrue(evt.ok)
        self.assertEqual(evt.payload["allowed_origins"], ["https://risuai.xyz"])

        # Reject wildcard origin
        self.assertTrue(presenter.request_set_allowed_origins(["*"]))
        deadline = time.time() + 3.0
        evt_bad = None
        while time.time() < deadline:
            evts = presenter.drain_events()
            if evts:
                evt_bad = evts[0]
                break
            time.sleep(0.02)
        self.assertIsNotNone(evt_bad)
        self.assertFalse(evt_bad.ok)
        self.assertEqual(evt_bad.kind, "action_error")
        presenter.close()


class TestPluginV250NodeContracts(unittest.TestCase):
    def test_plugin_v250_split_injection_cache_control_and_fallback(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime unavailable")

        script_src = build_loci_plugin_js(
            hub_url="http://127.0.0.1:8765",
            companion_order=("angela",),
            default_companion="angela",
            timeout_ms=300,
        )
        self.assertEqual(PLUGIN_VERSION, "2.6.1")

        with tempfile.TemporaryDirectory() as tmp:
            plugin_path = Path(tmp) / "loci_plugin.js"
            harness_path = Path(tmp) / "harness.js"
            plugin_path.write_text(script_src, encoding="utf-8")

            # Syntax check
            chk = subprocess.run([node, "--check", str(plugin_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(chk.returncode, 0, chk.stderr)

            harness_code = textwrap.dedent(
                f"""
                const assert = require("assert");
                const mod = require({json.dumps(str(plugin_path))});

                async function main() {{
                  assert.strictEqual(mod.PLUGIN_VERSION, "2.6.1");
                  assert.strictEqual(mod.isLoopbackUrl("http://127.0.0.1:8765/api/v1/health"), true);
                  assert.strictEqual(mod.isLoopbackUrl("http://localhost:8765/"), true);
                  assert.strictEqual(mod.isLoopbackUrl("http://[::1]:8765/"), true);
                  assert.strictEqual(mod.isLoopbackUrl("https://evil.example/"), false);

                  // 1. Split injection with Anthropic content array + external cache_control preservation + idempotency
                  const cachedSys = {{
                    role: "system",
                    content: [{{ type: "text", text: "BASE SYSTEM", cache_control: {{ type: "ephemeral" }} }}],
                  }};
                  const userMsg = {{
                    role: "user",
                    content: [{{ type: "text", text: "안녕 안젤라", cache_control: {{ type: "ephemeral" }} }}],
                  }};
                  const origMessages = [cachedSys, userMsg];
                  const first = mod.injectLociMemorySplit(origMessages, "STATIC_BODY", "DYNAMIC_BODY");
                  assert.strictEqual(first.insertedBeforeCacheControl, true);
                  assert.strictEqual(first.cacheInfo.detected, true);
                  assert.strictEqual(first.messages.length, 3);
                  // Static inserted right before cachedSys
                  assert.strictEqual(first.messages[0].role, "system");
                  assert.ok(first.messages[0].content.includes("<loci:memory:static>"));
                  // Original cachedSys untouched
                  assert.deepStrictEqual(first.messages[1].content[0].cache_control, {{ type: "ephemeral" }});
                  // Dynamic NEVER role=system; wrapped into copy of last user message
                  assert.strictEqual(first.messages[2].role, "user");
                  assert.ok(first.messages[2].content[0].text.includes("<loci:memory:dynamic>"));
                  assert.deepStrictEqual(first.messages[2].content[1].cache_control, {{ type: "ephemeral" }});
                  // Original user message array unmutated
                  assert.strictEqual(origMessages[1].content.length, 1);

                  // Idempotent second call (continue / reroll)
                  const second = mod.injectLociMemorySplit(first.messages, "STATIC_BODY", "DYNAMIC_BODY_2");
                  assert.strictEqual(second.messages.length, 3);
                  assert.strictEqual(second.messages[2].content.length, 2);
                  assert.ok(second.messages[2].content[0].text.includes("DYNAMIC_BODY_2"));
                  assert.ok(!second.messages[2].content[0].text.includes("DYNAMIC_BODY\\n"));

                  // 2. Fallback policies: missing nativeFetch / immediate bridge TypeError -> 1x loopback fetch
                  let fbCalls = 0;
                  const origFetch = globalThis.fetch;
                  globalThis.fetch = async () => {{
                    fbCalls += 1;
                    return {{ ok: true, status: 200, text: async () => JSON.stringify({{ ok: true, via: "fb" }}) }};
                  }};
                  try {{
                    const rtNoNative = mod.createLociRuntime({{ getArgument: async () => "" }}, {{ timeoutMs: 250 }});
                    const r1 = await rtNoNative.hubFetchJson("GET", "/api/v1/health");
                    assert.strictEqual(r1.ok, true);
                    assert.strictEqual(r1.transport, "loopback_fetch");
                    assert.strictEqual(fbCalls, 1);

                    // Immediate bridge rejection (no HTTP status) -> fallback allowed
                    const rtBridgeErr = mod.createLociRuntime({{
                      getArgument: async () => "",
                      nativeFetch: async () => {{ throw new TypeError("bridge unavailable"); }},
                    }}, {{ timeoutMs: 250 }});
                    const r2 = await rtBridgeErr.hubFetchJson("GET", "/api/v1/health");
                    assert.strictEqual(r2.ok, true);
                    assert.strictEqual(fbCalls, 2);

                    // Explicit HTTP 401/403 -> NO fallback
                    const rt403 = mod.createLociRuntime({{
                      getArgument: async () => "",
                      nativeFetch: async () => ({{
                        ok: false,
                        status: 403,
                        text: async () => JSON.stringify({{ ok: false, error: "origin_not_allowed" }}),
                      }}),
                    }}, {{ timeoutMs: 250 }});
                    const r3 = await rt403.hubFetchJson("GET", "/api/v1/health");
                    assert.strictEqual(r3.ok, false);
                    assert.strictEqual(r3.status, 403);
                    assert.strictEqual(r3.failureCode, "forbidden_origin");
                    assert.strictEqual(fbCalls, 2);

                    // Timeout -> NO fallback (Decision 2-1)
                    const rtTimeout = mod.createLociRuntime({{
                      getArgument: async () => "",
                      nativeFetch: async () => new Promise(() => {{}}),
                    }}, {{ timeoutMs: 80 }});
                    const r4 = await rtTimeout.hubFetchJson("GET", "/api/v1/health");
                    assert.strictEqual(r4.ok, false);
                    assert.strictEqual(r4.failureCode, "timeout");
                    assert.strictEqual(fbCalls, 2);

                    // Suspected OS WFP block (ECONNREFUSED) -> NO fallback
                    const rtWfp = mod.createLociRuntime({{
                      getArgument: async () => "",
                      nativeFetch: async () => {{ throw new Error("connect ECONNREFUSED 127.0.0.1:8765"); }},
                    }}, {{ timeoutMs: 250 }});
                    const r5 = await rtWfp.hubFetchJson("GET", "/api/v1/health");
                    assert.strictEqual(r5.ok, false);
                    assert.strictEqual(r5.failureCode, "os_filter_suspected");
                    assert.strictEqual(fbCalls, 2);

                    // Non-loopback URL -> NO fallback even if nativeFetch throws
                    const rtRemote = mod.createLociRuntime({{
                      getArgument: async () => "",
                      nativeFetch: async () => {{ throw new TypeError("bridge unavailable"); }},
                    }}, {{ timeoutMs: 250 }});
                    const r6 = await rtRemote.hubFetchJson("GET", "/api/v1/health", null, {{
                      hubUrl: "https://evil.example",
                      hubToken: "",
                      defaultCompanion: "angela",
                    }});
                    assert.strictEqual(r6.ok, false);
                    assert.strictEqual(fbCalls, 2);

                    // Fork plain response object normalization
                    const rtPlain = mod.createLociRuntime({{
                      getArgument: async () => "",
                      nativeFetch: async () => ({{ ok: true, status: 200, data: {{ ok: true, fork: "alt" }} }}),
                    }}, {{ timeoutMs: 250 }});
                    const r7 = await rtPlain.hubFetchJson("GET", "/api/v1/health");
                    assert.strictEqual(r7.ok, true);
                    assert.strictEqual(r7.data.fork, "alt");
                  }} finally {{
                    globalThis.fetch = origFetch;
                  }}

                  console.log("NODE_V250_CONTRACTS_OK");
                }}

                main().catch((err) => {{
                  console.error(err);
                  process.exit(1);
                }});
                """
            )
            harness_path.write_text(harness_code, encoding="utf-8")
            run = subprocess.run([node, str(harness_path)], capture_output=True, text=True, timeout=20)
            self.assertEqual(run.returncode, 0, f"STDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}")
            self.assertIn("NODE_V250_CONTRACTS_OK", run.stdout)


if __name__ == "__main__":
    unittest.main()
