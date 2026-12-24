"""Unit, golden, and Node.js contract tests for ToDo [29] 1a (wire diagnostics & dynamic_tail diet).

Uses strictly anonymous fixtures (`alpha`, `beta`) to preserve Constitution #53 neutrality.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from addons.risuai.plugin_builder import build_loci_plugin_js
from loci import (
    LocalHubConfigStore,
    MemoryPalace,
    PersonaMoodStore,
    PersonaStore,
    estimate_tokens,
)
from sidecars.loci_stage.hub_router import (
    DEFAULT_MAX_RECALL_SNIPPET_TOKENS,
    DEFAULT_MAX_RECALL_TOKENS,
    DEFAULT_RECALL_LIMIT,
    HubRouter,
    _strip_duplicate_wakeup_titles,
)


class TestTodo29HubDietAndParity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        self.store.save_persona(
            persona_id="alpha",
            display_name="Alpha",
            aliases=["alpha"],
            prompt="# Identity\nAlpha assistant.\n\n# Speech Style\nConcise and neutral.\n\n# Style Reminder\nStay crisp.",
        )
        self.store.save_persona(
            persona_id="beta",
            display_name="Beta",
            aliases=["beta"],
            prompt="# Identity\nBeta assistant.\n\n# Speech Style\nWarm and neutral.\n\n# Style Reminder\nStay calm.",
        )
        self.store.set_default_persona("alpha")
        self.auth_store = LocalHubConfigStore(self.root / "data" / "local_hub.json")
        self.mood_store = PersonaMoodStore(self.root / "data" / "persona_mood.json", personas_dir=self.personas_dir)
        self.clock = [datetime(2026, 12, 21, 9, 0, tzinfo=timezone(timedelta(hours=9)))]

        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            # Create static pin overload (S_pin=4/3) to trigger HEALTH[crowded] in direct wakeup()
            for idx in range(14):
                palace.remember(
                    title=f"Anchor Item {idx}",
                    body=f"Shared anchor memory body token_{idx} " + ("detail sentence. " * 25),
                    scope="shared",
                    wing="projects",
                    room=f"room{idx}",
                    hall="fact",
                    importance=4,
                    pinned=(idx < 4),
                )
            # Lounge item that will also match query (for reverse dedup check)
            self.lounge_res = palace.remember(
                title="Morning Tea Gathering",
                body="Unique tea gathering narrative body preserved in recall output only once.",
                scope="shared",
                wing="lounge",
                room="main",
                hall="episode",
                importance=3,
            )
            # Private non-pinned item matching same query
            self.priv_res = palace.remember(
                title="Tea Cup Note",
                body="Unique ceramic cup reflection body preserved in recall output only once.",
                persona="alpha",
                wing="private",
                room="episodes",
                hall="episode",
                importance=4,
            )
            # Extra tea items for budget cap testing
            for idx in range(6):
                palace.remember(
                    title=f"Tea Log {idx}",
                    body=f"Tea gathering archive item {idx} " + ("Korean 한글 본문 문장입니다. " * 18),
                    scope="shared",
                    wing="lounge",
                    room="main",
                    hall="episode",
                    importance=2,
                )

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

    def test_defaults_and_no_duplicate_wakeup_in_split_mode(self) -> None:
        self.assertEqual(DEFAULT_RECALL_LIMIT, 4)
        self.assertEqual(DEFAULT_MAX_RECALL_SNIPPET_TOKENS, 140)
        self.assertEqual(DEFAULT_MAX_RECALL_TOKENS, 700)

        # Confirm direct wakeup() emits HEALTH[crowded], while HubRouter never does
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            direct = palace.wakeup(persona="alpha", max_chars=2000)
            self.assertIn("HEALTH[crowded]:", direct["text"])
            self.assertIn("MAP:", direct["text"])

        orig_wakeup = MemoryPalace.wakeup
        with mock.patch.object(MemoryPalace, "wakeup", autospec=True, wraps=orig_wakeup) as spy_wakeup:
            split_res = self._ctx(
                {
                    "origin_mode": "rp_guest",
                    "layout_mode": "split",
                    "query": "tea gathering",
                    "max_prompt_tokens": 6000,
                    "max_wakeup_tokens": 1200,
                }
            )
            self.assertEqual(spy_wakeup.call_count, 0)
            self.assertNotIn("HEALTH[crowded]", split_res["context_text"])
            self.assertNotIn("HEALTH[crowded]", split_res["dynamic_tail"])
            self.assertNotIn("MAP:", split_res["dynamic_tail"])
            self.assertFalse(split_res["token_usage"]["include_map"])
            self.assertLessEqual(split_res["recall_count"], 4)
            self.assertLessEqual(split_res["token_usage"]["recall_tokens"], 700)

            legacy_res = self._ctx(
                {
                    "origin_mode": "rp_guest",
                    "layout_mode": "legacy_tail",
                    "max_wakeup_chars": 1400,
                }
            )
            self.assertEqual(spy_wakeup.call_count, 1)
            self.assertNotIn("HEALTH[crowded]", legacy_res["context_text"])
            self.assertIn("MAP:", legacy_res["context_text"])
            self.assertTrue(legacy_res["token_usage"]["include_map"])

            # v2.4.0 char-budget default call (no max_*_tokens) preserves legacy wakeup() + MAP:
            v24_res = self._ctx({"origin_mode": "rp_guest", "max_wakeup_chars": 1400})
            self.assertEqual(spy_wakeup.call_count, 2)
            self.assertIn("MAP:", v24_res["context_text"])

    def test_reverse_dedup_preserves_recall_bodies_and_static_hash_invariant(self) -> None:
        # Unit check for empty header stripping
        cleaned, omitted = _strip_duplicate_wakeup_titles(
            "L1[lounge]:\n- #10[main|alpha] Title A\nL1[private:alpha:recent]:\n- #20[P|private/ep] Title B\n- #21[P|private/ep] Title C\nMAP: S:a/b(1)",
            {10, 20},
        )
        self.assertEqual(omitted, 2)
        self.assertNotIn("L1[lounge]:", cleaned)
        self.assertNotIn("#10[", cleaned)
        self.assertIn("L1[private:alpha:recent]:", cleaned)
        self.assertNotIn("#20[", cleaned)
        self.assertIn("#21[", cleaned)
        self.assertIn("MAP: S:a/b(1)", cleaned)

        no_query = self._ctx(
            {
                "origin_mode": "pure_ooc",
                "layout_mode": "split",
                "query": "",
                "max_prompt_tokens": 6000,
                "max_wakeup_tokens": 1200,
            }
        )
        with_query = self._ctx(
            {
                "origin_mode": "pure_ooc",
                "layout_mode": "split",
                "query": "Morning Tea Gathering ceramic cup",
                "max_prompt_tokens": 6000,
                "max_wakeup_tokens": 1200,
                "max_recall_snippet_tokens": 140,
                "recall_limit": 4,
            }
        )
        # Reverse dedup must NEVER touch static_prefix / static_hash
        self.assertEqual(no_query["static_hash"], with_query["static_hash"])
        self.assertEqual(no_query["static_prefix"], with_query["static_prefix"])

        dyn = with_query["dynamic_tail"]
        # Both full recall bodies must appear exactly once
        self.assertEqual(dyn.count("Unique tea gathering narrative body preserved in recall output only once."), 1)
        self.assertEqual(dyn.count("Unique ceramic cup reflection body preserved in recall output only once."), 1)
        # Duplicate title-only lines from wakeup_dynamic must be omitted
        self.assertNotIn(f"- #{self.lounge_res['id']}[", dyn)
        self.assertNotIn(f"- #{self.priv_res['id']}[", dyn)
        self.assertGreaterEqual(with_query["token_usage"]["wakeup_dedup_omitted"], 1)

        # Pinned drawer (title-only in wakeup_static, NO body there) must still be eligible for recall
        pinned_q = self._ctx(
            {
                "origin_mode": "pure_ooc",
                "layout_mode": "split",
                "query": "Anchor Item 0 token_0",
                "max_prompt_tokens": 6000,
                "max_wakeup_tokens": 1200,
            }
        )
        self.assertIn("Shared anchor memory body token_0", pinned_q["dynamic_tail"])

    def test_global_recall_budget_strict_whole_item_tail_drop(self) -> None:
        capped = self._ctx(
            {
                "origin_mode": "rp_guest",
                "layout_mode": "split",
                "query": "tea gathering archive",
                "max_prompt_tokens": 6000,
                "max_wakeup_tokens": 1200,
                "max_recall_snippet_tokens": 140,
                "max_recall_tokens": 260,
                "recall_limit": 6,
            }
        )
        tu = capped["token_usage"]
        self.assertEqual(tu["max_recall_tokens"], 260)
        self.assertLessEqual(tu["recall_tokens"], 260)
        self.assertGreater(tu["recall_dropped_by_budget"], 0)
        self.assertLess(capped["recall_count"], 6)
        self.assertGreaterEqual(capped["recall_count"], 1)

        # Verify actual recall block matches token_usage cleanly (zero double truncation)
        recall_part = capped["dynamic_tail"].split("[LOCI RECALL]", 1)[1]
        full_recall_block = "[LOCI RECALL]" + recall_part.split("\n\n[LOCI TURN REMINDER", 1)[0]
        self.assertEqual(estimate_tokens(full_recall_block), tu["recall_tokens"])
        self.assertLessEqual(estimate_tokens(full_recall_block), 260)


class TestTodo29PluginWireDiagnosticsNode(unittest.TestCase):
    def test_wire_diagnostics_7_scenarios_non_mutation_and_opt_in_log(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime unavailable")

        script_src = build_loci_plugin_js(
            hub_url="http://127.0.0.1:8765",
            companion_order=("alpha", "beta"),
            default_companion="alpha",
            timeout_ms=120,
        )

        with tempfile.TemporaryDirectory() as tmp:
            plugin_path = Path(tmp) / "loci_plugin.js"
            harness_path = Path(tmp) / "harness_todo29.js"
            plugin_path.write_text(script_src, encoding="utf-8")

            chk = subprocess.run([node, "--check", str(plugin_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(chk.returncode, 0, chk.stderr)

            harness_code = textwrap.dedent(
                f"""
                const assert = require("assert");
                const mod = require({json.dumps(str(plugin_path))});

                function makeHarness(opts) {{
                  const state = {{
                    oocModeIdx: opts.oocModeIdx || 0,
                    layoutMode: opts.layoutMode || "split",
                    debugWireDiag: opts.debugWireDiag || "0",
                    hubOffline: Boolean(opts.hubOffline),
                    capturedCtxBodies: [],
                    logs: [],
                    chat: {{
                      id: opts.chatId || "chat_todo29",
                      message: [{{ role: "user", data: "hello test query" }}],
                    }},
                  }};
                  const api = {{
                    getArgument: async (k) => {{
                      if (k === "hub_url") return "http://127.0.0.1:8765";
                      if (k === "hub_token") return "loci_hub_test_tok";
                      if (k === "default_companion") return "alpha";
                      if (k === "layout_mode") return state.layoutMode;
                      if (k === "debug_wire_diag") return state.debugWireDiag;
                      return "";
                    }},
                    getCurrentCharacterIndex: async () => 0,
                    getCurrentChatIndex: async () => 0,
                    getCharacter: async () => ({{ chaId: "card1", name: "Card" }}),
                    getChatFromIndex: async () => state.chat,
                    parseRisuChat: async () => `1|1|${{state.oocModeIdx}}|1`,
                    log: async (m) => {{ state.logs.push(String(m)); }},
                    nativeFetch: async (url, fetchOpts) => {{
                      if (state.hubOffline) {{
                        return new Promise(() => {{}});
                      }}
                      if (url.endsWith("/api/v1/palace/context")) {{
                        const body = JSON.parse(fetchOpts.body);
                        state.capturedCtxBodies.push(body);
                        const mode = body.origin_mode || "rp_guest";
                        const turnTag = String(Date.now());
                        return {{
                          ok: true,
                          status: 200,
                          text: async () => JSON.stringify({{
                            ok: true,
                            resolved_persona: "alpha",
                            display_name: "Alpha",
                            l0_summary: "Alpha L0",
                            static_prefix: `STATIC_FOR_${{mode}}`,
                            dynamic_tail: `TIME_${{turnTag}} DYNAMIC_BODY`,
                            context_text: `CTX_${{mode}}_${{turnTag}}`,
                            static_hash: mode === "rp_guest" ? "aaaa1111bbbb" : "cccc2222dddd",
                            recall_count: 2,
                            token_usage: {{ static_tokens: 1200, dynamic_tokens: 300, cache_thresholds: {{ "1024": true }} }},
                          }}),
                        }};
                      }}
                      return {{
                        ok: true,
                        status: 200,
                        text: async () => JSON.stringify({{ ok: true, action: "staged" }}),
                      }};
                    }},
                  }};
                  const rt = mod.createLociRuntime(api, {{ timeoutMs: 80 }});
                  return {{ state, rt }};
                }}

                async function main() {{
                  // 1. Default payload checks + Scenario 1: 3 consecutive turns (minute/dynamic drift only)
                  const h1 = makeHarness({{ debugWireDiag: "0" }});
                  const baseMsgs = [
                    {{ role: "system", content: [{{ type: "text", text: "BASE_PRESET_SYS", cache_control: {{ type: "ephemeral" }} }}] }},
                    {{ role: "user", content: [{{ type: "text", text: "Hello", cache_control: {{ type: "ephemeral" }} }}] }},
                  ];
                  const snapshotBefore = JSON.parse(JSON.stringify(baseMsgs));

                  const out1 = await h1.rt.handleBeforeRequest(baseMsgs, "model");
                  // Scenario 5: Original messages deeply unchanged (cache_control preserved)
                  assert.deepStrictEqual(baseMsgs, snapshotBefore);
                  assert.deepStrictEqual(out1[1].content[0].cache_control, {{ type: "ephemeral" }});
                  assert.deepStrictEqual(out1[2].content[1].cache_control, {{ type: "ephemeral" }});

                  const body1 = h1.state.capturedCtxBodies[0];
                  assert.strictEqual(body1.recall_limit, 4);
                  assert.strictEqual(body1.max_recall_snippet_tokens, 140);
                  assert.strictEqual(body1.max_recall_tokens, 700);
                  assert.strictEqual(body1.include_map, false);

                  const d1 = h1.rt.getDiagnostics();
                  assert.strictEqual(d1.wireStage, "after_loci_inject");
                  assert.strictEqual(d1.wireStatus, "unknown"); // first turn has no baseline
                  assert.strictEqual(d1.wireFirstDiffIndex, -1);
                  assert.ok(d1.wireHashElapsedMs < 20, `unexpected hash elapsed ${{d1.wireHashElapsedMs}}`);
                  assert.strictEqual(d1.legacyBeforeCharDetected, false);
                  assert.strictEqual(h1.state.logs.filter((x) => x.includes("[loci-wire]")).length, 0);

                  // Turn 2 & 3 same mode: stable wire prefix despite dynamic_tail changing
                  await h1.rt.handleBeforeRequest(baseMsgs, "model");
                  const d2 = h1.rt.getDiagnostics();
                  assert.strictEqual(d2.wireStatus, "stable");
                  assert.strictEqual(d2.wireFirstDiffIndex, -1);
                  assert.strictEqual(d2.wirePrefixHash, d1.wirePrefixHash);

                  await h1.rt.handleBeforeRequest(baseMsgs, "model");
                  const d3 = h1.rt.getDiagnostics();
                  assert.strictEqual(d3.wireStatus, "stable");
                  assert.strictEqual(d3.wirePrefixHash, d1.wirePrefixHash);
                  assert.strictEqual(d3.modeSwitchCount, 0);

                  // Scenario 2: External volatile leading system drift BEFORE Loci (non-cached sys at idx 0)
                  const h2 = makeHarness({{ chatId: "chat_drift" }});
                  const preSysMsgs1 = [
                    {{ role: "system", content: "DYNAMIC_STATUS 09:00" }},
                    {{ role: "system", content: [{{ type: "text", text: "BASE_PRESET_SYS", cache_control: {{ type: "ephemeral" }} }}] }},
                    {{ role: "user", content: "Hello" }},
                  ];
                  await h2.rt.handleBeforeRequest(preSysMsgs1, "model");
                  const preSysMsgs2 = [
                    {{ role: "system", content: "DYNAMIC_STATUS 09:01" }},
                    {{ role: "system", content: [{{ type: "text", text: "BASE_PRESET_SYS", cache_control: {{ type: "ephemeral" }} }}] }},
                    {{ role: "user", content: "Hello" }},
                  ];
                  await h2.rt.handleBeforeRequest(preSysMsgs2, "model");
                  const dDrift = h2.rt.getDiagnostics();
                  assert.strictEqual(dDrift.wireStatus, "drift_before_loci");
                  assert.strictEqual(dDrift.wireFirstDiffIndex, 0); // idx 0 precedes loci static at idx 1

                  // Scenario 3: IC -> OOC -> IC round-trip (with static non-cached system ahead of Loci)
                  const h3 = makeHarness({{ chatId: "chat_sw", debugWireDiag: "1" }});
                  const nonCachedMsgs = [
                    {{ role: "system", content: "STABLE_SYS_HEADER" }},
                    {{ role: "user", content: "Ping" }},
                  ];
                  await h3.rt.handleBeforeRequest(nonCachedMsgs, "model");
                  const s1 = h3.rt.getDiagnostics();
                  h3.state.oocModeIdx = 1; // pure_ooc
                  await h3.rt.handleBeforeRequest(nonCachedMsgs, "model");
                  const s2 = h3.rt.getDiagnostics();
                  assert.strictEqual(s2.wireStatus, "drift_in_loci");
                  assert.strictEqual(s2.wireFirstDiffIndex, 1);
                  assert.strictEqual(s2.wireBeforeLociHash, s1.wireBeforeLociHash);
                  assert.strictEqual(s2.modeSwitchCount, 1);
                  assert.strictEqual(s2.modeSwitchWithin5mCount, 1);
                  h3.state.oocModeIdx = 0; // back to rp_guest
                  await h3.rt.handleBeforeRequest(nonCachedMsgs, "model");
                  const s3 = h3.rt.getDiagnostics();
                  assert.strictEqual(s3.modeSwitchCount, 2);
                  assert.strictEqual(s3.modeSwitchWithin5mCount, 2);
                  assert.strictEqual(s3.wirePrefixHash, s1.wirePrefixHash);
                  // Opt-in log emits strictly non-content compact records
                  const wireLogs = h3.state.logs.filter((x) => x.includes("[loci-wire]"));
                  assert.strictEqual(wireLogs.length, 3);
                  for (const line of wireLogs) {{
                    assert.ok(!line.includes("STABLE_SYS_HEADER"));
                    assert.ok(!line.includes("STATIC_FOR_"));
                  }}

                  // Scenario 4: Legacy before_char marker detection (non-invasive warning only)
                  const h4 = makeHarness({{ chatId: "chat_leg_bc" }});
                  const legacyBcMsgs = [
                    {{ role: "system", content: "[Method of Loci — RP Direct Guest Participation Protocol]\\nRule" }},
                    {{ role: "user", content: "Hi" }},
                  ];
                  await h4.rt.handleBeforeRequest(legacyBcMsgs, "model");
                  const d4 = h4.rt.getDiagnostics();
                  assert.strictEqual(d4.legacyBeforeCharDetected, true);
                  assert.ok(d4.lastCacheWarning.includes("before_char"));

                  // Scenario 6: 1.5s fail-open timeout preserves original messages unmutated,
                  // injects lightweight mode override even without cached L0, and NEVER borrows another persona's cache
                  const sharedLocalStore = new Map();
                  sharedLocalStore.set("loci_last_persona_cache_v2", JSON.stringify({{
                    persona_id: "beta",
                    display_name: "Beta",
                    l0_summary: "LEGACY_GLOBAL_BETA_L0",
                  }}));
                  sharedLocalStore.set("loci_persona_cache_v3:beta", JSON.stringify({{
                    persona_id: "beta",
                    display_name: "Beta",
                    l0_summary: "BETA_ONLY_L0",
                  }}));
                  const makeOfflineHarness = (oocModeIdx, chatId, storeMap) => {{
                    const api = {{
                      safeLocalStorage: {{
                        getItem: async (k) => (storeMap.has(k) ? storeMap.get(k) : null),
                        setItem: async (k, v) => {{ storeMap.set(k, String(v)); }},
                      }},
                      getArgument: async (k) => {{
                        if (k === "hub_url") return "http://127.0.0.1:8765";
                        if (k === "hub_token") return "loci_hub_test_tok";
                        if (k === "default_companion") return "alpha";
                        if (k === "layout_mode") return "split";
                        return "";
                      }},
                      getCurrentCharacterIndex: async () => 0,
                      getCurrentChatIndex: async () => 0,
                      getCharacter: async () => ({{ chaId: "card1", name: "Card" }}),
                      getChatFromIndex: async () => ({{ id: chatId, message: [{{ role: "user", data: "hi" }}] }}),
                      parseRisuChat: async () => `1|1|${{oocModeIdx}}|1`, // pinned alpha
                      nativeFetch: async () => new Promise(() => {{}}),
                    }};
                    return mod.createLociRuntime(api, {{ timeoutMs: 80 }});
                  }};

                  const offMsgs = [{{ role: "system", content: "SYS" }}, {{ role: "user", content: "MSG" }}];
                  const offSnap = JSON.parse(JSON.stringify(offMsgs));
                  const rtOffPure = makeOfflineHarness(1, "chat_off_pure", sharedLocalStore);
                  const offPureOut = await rtOffPure.handleBeforeRequest(offMsgs, "model");
                  assert.deepStrictEqual(offMsgs, offSnap); // original never mutated
                  const offPureText = JSON.stringify(offPureOut);
                  assert.ok(!offPureText.includes("BETA_ONLY_L0"), "must never leak another persona v3 cache");
                  assert.ok(!offPureText.includes("LEGACY_GLOBAL_BETA_L0"), "must never fall back to legacy global v2 cache");
                  assert.ok(offPureText.includes("mode=pure_ooc | companion=alpha"));
                  assert.ok(offPureText.includes("OVERRIDE the RP card"));
                  assert.ok(rtOffPure.getDiagnostics().lastContext.includes("fallback"));

                  // Empty l0_summary write for alpha must still persist alpha identity for offline cushion
                  const storeAlphaEmpty = new Map();
                  const hAlphaSave = {{
                    store: storeAlphaEmpty,
                    offline: false,
                  }};
                  const apiAlphaSave = {{
                    safeLocalStorage: {{
                      getItem: async (k) => (hAlphaSave.store.has(k) ? hAlphaSave.store.get(k) : null),
                      setItem: async (k, v) => {{ hAlphaSave.store.set(k, String(v)); }},
                    }},
                    getArgument: async (k) => {{
                      if (k === "hub_url") return "http://127.0.0.1:8765";
                      if (k === "hub_token") return "loci_hub_test_tok";
                      if (k === "default_companion") return "alpha";
                      if (k === "layout_mode") return "split";
                      return "";
                    }},
                    getCurrentCharacterIndex: async () => 0,
                    getCurrentChatIndex: async () => 0,
                    getCharacter: async () => ({{ chaId: "card1", name: "Card" }}),
                    getChatFromIndex: async () => ({{ id: "chat_alpha_empty_l0", message: [{{ role: "user", data: "hi" }}] }}),
                    parseRisuChat: async () => "1|1|0|1", // pinned alpha, rp_guest
                    nativeFetch: async (url) => {{
                      if (hAlphaSave.offline) return new Promise(() => {{}});
                      if (url.endsWith("/api/v1/palace/context")) {{
                        return {{
                          ok: true,
                          status: 200,
                          text: async () => JSON.stringify({{
                            ok: true,
                            resolved_persona: "alpha",
                            display_name: "AlphaDisplay",
                            l0_summary: "",
                            static_prefix: "STATIC_ALPHA",
                            dynamic_tail: "DYN_ALPHA",
                            context_text: "CTX_ALPHA",
                            static_hash: "111122223333",
                            recall_count: 0,
                            token_usage: {{ static_tokens: 100, dynamic_tokens: 50, cache_thresholds: {{ "1024": false }} }},
                          }}),
                        }};
                      }}
                      return {{ ok: true, status: 200, text: async () => JSON.stringify({{ ok: true }}) }};
                    }},
                  }};
                  const rtAlphaSave = mod.createLociRuntime(apiAlphaSave, {{ timeoutMs: 80 }});
                  await rtAlphaSave.handleBeforeRequest(offMsgs, "model");
                  assert.ok(storeAlphaEmpty.has("loci_persona_cache_v3:alpha"));
                  hAlphaSave.offline = true;
                  const offRpOut = await rtAlphaSave.handleBeforeRequest(offMsgs, "model");
                  const offRpText = JSON.stringify(offRpOut);
                  assert.ok(offRpText.includes("[LOCI OFFLINE CACHE | persona=alpha]"));
                  assert.ok(offRpText.includes("mode=rp_guest | companion=alpha"));
                  assert.ok(offRpText.includes("AlphaDisplay"));
                  assert.ok(!offRpText.includes("L0[alpha]:")); // empty l0_summary omitted cleanly

                  // Also verify buildOfflineFallback handles hybrid_ooc with cached L0
                  const hybFb = mod.buildOfflineFallback("hybrid_ooc", "alpha", {{
                    persona_id: "alpha",
                    display_name: "AlphaDisplay",
                    l0_summary: "Alpha summary",
                  }});
                  assert.ok(hybFb.staticText.includes("L0[alpha]: Alpha summary"));
                  assert.ok(hybFb.dynamicText.includes("mode=hybrid_ooc | companion=alpha"));

                  // Scenario 7: v2.4.0 legacy_tail keeps wireStatus unknown (zero false green)
                  const h7 = makeHarness({{ chatId: "chat_v24", layoutMode: "legacy_tail" }});
                  const v24Out = await h7.rt.handleBeforeRequest(nonCachedMsgs, "model");
                  const d7 = h7.rt.getDiagnostics();
                  assert.strictEqual(d7.wireStatus, "unknown");
                  assert.strictEqual(d7.wireFirstDiffIndex, -1);
                  assert.ok(v24Out[v24Out.length - 1].content.includes("<loci:memory>"));

                  // Speed sanity check on 20-message array
                  const bigMsgs = [];
                  for (let i = 0; i < 19; i++) {{
                    bigMsgs.push({{ role: "system", content: "S".repeat(600) + i }});
                  }}
                  bigMsgs.push({{ role: "system", content: "<loci:memory:static>\\nBODY\\n</loci:memory:static>" }});
                  bigMsgs.push({{ role: "user", content: "end" }});
                  const snapPerf = mod.computeWirePrefixSnapshot(bigMsgs, "rp_guest");
                  assert.strictEqual(snapPerf.lociStaticIdx, 19);
                  assert.strictEqual(snapPerf.segHashes.length, 20);
                  assert.ok(snapPerf.elapsedMs < 20, `perf elapsedMs=${{snapPerf.elapsedMs}}`);

                  console.log(`NODE_TODO29_WIRE_OK ms=${{snapPerf.elapsedMs}}`);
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
            self.assertIn("NODE_TODO29_WIRE_OK", run.stdout)


if __name__ == "__main__":
    unittest.main()
