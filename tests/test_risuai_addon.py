"""Phase 3 / v2.0.0 PocketRisu & RisuAI Unified Plugin+Module Addon Tests.

Covers:
1. Plugin + Module only bundle export (zero per-persona `.charx` cards, `opt_in_per_persona=False`).
2. `node --check` syntax validation, zero `dbWrite` APIs, singular regex `flag`, docs hygiene.
3. Defect #1 regression: `extractLastUserQuery` reads raw `chat.message` ignoring preset user wrappers.
4. Defect #2 regression: `wakeup(max_chars=700)` guaranteed slots protect `L1[lounge]` & `L1[private]`.
5. 3 preset golden snapshots + 3 consecutive rerolls idempotency in Node.js.
6. Live HTTP Hub E2E: `studio_sync` real-time tracking, `rp_guest` direct participation (`[RP 체험]`),
   mid-chat Studio persona switch (`angela -> helena`) with zero Turn N-1 scope contamination + switch
   boundary marker, `pinned` companion override, `pure_ooc`, `ooc_quarantine`, and 9-cell safety matrix.
7. 50 consecutive turns fail-open when Hub is offline.
"""

from __future__ import annotations

import base64
import json
import re
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from typing import Any, Dict

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from addons.risuai.addon import RisuAiAddon
from addons.risuai.module_builder import (
    MODULE_NAMESPACE,
    MODULE_VERSION,
    STUDIO_SYNC_LABEL,
    TOGGLE_ENABLED,
    TOGGLE_HIDE_TAGS,
    TOGGLE_OOC_MODE,
    build_loci_module_dict,
    decode_risum_bytes,
)
from addons.risuai.plugin_builder import PLUGIN_VERSION
from addons.risuai.version import RISUAI_BUNDLE_VERSION
from loci import (
    AddonPlugin,
    DEFAULT_ADDONS_DIR,
    MemoryPalace,
    NullStageHostProvider,
    PersonaStore,
    SyncLedgerService,
    discover_addons,
)
from sidecars.loci_stage.server import SidecarState, create_server

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _run_node_json(script: str, *, timeout: float = 30.0) -> Dict[str, Any]:
    proc = subprocess.run(
        ["node", "-e", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node harness failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


class TestRisuAiPocketRisuAddon(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        self.export_dir = self.root / "exports"
        self.empty_addons_dir = self.root / "empty_addons"
        self.empty_addons_dir.mkdir(parents=True, exist_ok=True)

        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        self.store.save_persona(
            persona_id="angela",
            display_name="안젤라",
            aliases=["안젤라", "메이드"],
            specialty="아키텍처",
            l0_summary="고오급 AI 메이드 안젤라",
            prompt="# Role: Angela\n격식 있는 메이드식 존댓말을 사용합니다.",
            targets=[],
        )
        self.store.save_persona(
            persona_id="helena",
            display_name="헬레나",
            aliases=["헬레나"],
            specialty="리서치",
            l0_summary="마이스터 헬레나",
            prompt="# Role: Helena\n니히힛~ 마이스터 헬레나야!",
            targets=[],
        )
        self.store.set_default_persona("angela")

        png_src = self.root / "angela.png"
        png_src.write_bytes(TINY_PNG)
        self.store.set_avatar("angela", png_src)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_risuai_addon_discovery_and_plugin_module_only_bundle_export(self) -> None:
        addons = discover_addons(DEFAULT_ADDONS_DIR)
        self.assertIn("risuai", addons)
        addon = addons["risuai"]
        self.assertIsInstance(addon, AddonPlugin)
        self.assertEqual(addon.id, "risuai")
        self.assertFalse(addon.opt_in_per_persona)
        self.assertEqual(addon.persona_fields(), [])

        res = addon.sync(
            store=self.store,
            addon_cfg={"export_dir": str(self.export_dir), "hub_url": "http://127.0.0.1:8765"},
            db_path=self.db_path,
            legacy_json_path=self.root / "personas.json",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["architecture"], "plugin_module_only")
        self.assertEqual(res["bundle_version"], RISUAI_BUNDLE_VERSION)
        self.assertEqual(MODULE_VERSION, RISUAI_BUNDLE_VERSION)
        self.assertEqual(PLUGIN_VERSION, RISUAI_BUNDLE_VERSION)
        self.assertEqual(res["module"]["version"], RISUAI_BUNDLE_VERSION)
        self.assertEqual(res["plugin"]["version"], RISUAI_BUNDLE_VERSION)
        self.assertEqual(res["cards"], [])
        self.assertFalse((self.export_dir / "cards").exists())
        self.assertEqual(sorted(x["id"] for x in res["synced"]), ["angela", "helena"])
        self.assertTrue(res["module_bundled"])
        self.assertTrue(res["plugin_bundled"])
        self.assertIn(f"v{MODULE_VERSION}", raw_mod_desc := build_loci_module_dict(self.store.list_all())["description"])
        self.assertNotIn("v2.0.0", raw_mod_desc)

        # Verify Persona Studio sync summary formatter accepts risuai result dicts cleanly
        from adapters.persona_studio import PersonaStudioApp

        formatted = PersonaStudioApp._format_sync_lines(None, [res])
        self.assertEqual(len(formatted), 1)
        self.assertIn("angela", formatted[0])
        self.assertIn("helena", formatted[0])
        self.assertIn("모듈+플러그인", formatted[0])

        # 1. Verify .module.charx v2.0.0 (zero static prompt baking, studio_sync index 0, rp_guest mode)
        mod_path = self.export_dir / "method_of_loci.module.charx"
        self.assertTrue(mod_path.is_file())
        with zipfile.ZipFile(mod_path, "r") as zf:
            names = set(zf.namelist())
            mod_card = json.loads(zf.read("card.json").decode("utf-8"))
            raw_mod = json.loads(zf.read("x_meta/loci_module.json").decode("utf-8"))["module"]
            if res["module"]["embedded_module_risum"]:
                self.assertIn("module.risum", names)
                risum_raw = zf.read("module.risum")
                decoded = decode_risum_bytes(risum_raw)
                self.assertIsNotNone(decoded)
                dec_meta, dec_assets = decoded  # type: ignore[misc]
                self.assertEqual(dec_meta["type"], "risuModule")
                self.assertEqual(dec_assets, [])
                self.assertEqual(dec_meta["module"]["namespace"], MODULE_NAMESPACE)
                self.assertIn(f"{TOGGLE_ENABLED}=Method of Loci 연동 활성화 (OFF: 완전 차단)", dec_meta["module"]["customModuleToggle"])
                self.assertIn("RP 직접 참가", dec_meta["module"]["customModuleToggle"])
                self.assertNotIn("꺼짐 - 기억 연동 비활성", dec_meta["module"]["customModuleToggle"])
                self.assertIn(f"{STUDIO_SYNC_LABEL},안젤라,헬레나", dec_meta["module"]["customModuleToggle"])
                standalone_risum = self.export_dir / "method_of_loci.risum"
                self.assertTrue(standalone_risum.is_file())
                self.assertEqual(standalone_risum.read_bytes(), risum_raw)
        self.assertEqual(mod_card["data"]["character_version"], MODULE_VERSION)
        self.assertEqual(mod_card["data"]["extensions"]["risuai"]["moduleNamespace"], MODULE_NAMESPACE)
        self.assertEqual(raw_mod["namespace"], MODULE_NAMESPACE)
        self.assertFalse(raw_mod["lowLevelAccess"])
        self.assertIn(f"{TOGGLE_ENABLED}=Method of Loci 연동 활성화 (OFF: 완전 차단)", raw_mod["customModuleToggle"])
        self.assertIn("RP 직접 참가", raw_mod["customModuleToggle"])
        self.assertNotIn("꺼짐 - 기억 연동 비활성", raw_mod["customModuleToggle"])
        self.assertIn(f"{STUDIO_SYNC_LABEL},안젤라,헬레나", raw_mod["customModuleToggle"])
        # Zero static persona prompt text baked into module lorebook; both protocol blocks guarded by master toggle
        self.assertEqual(len(raw_mod["lorebook"]), 1)
        lore_txt = raw_mod["lorebook"][0]["content"]
        self.assertIn(f"{{{{getglobalvar::toggle_{TOGGLE_ENABLED}}}}}", lore_txt)
        self.assertIn(f"{{{{not_equal::{{{{getglobalvar::toggle_{TOGGLE_OOC_MODE}}}}}::1}}}}", lore_txt)
        self.assertIn(f"{{{{equal::{{{{getglobalvar::toggle_{TOGGLE_OOC_MODE}}}}}::1}}}}", lore_txt)
        self.assertEqual(lore_txt.count("{{"), lore_txt.count("}}"))
        self.assertNotIn("격식 있는 메이드식 존댓말", lore_txt)
        self.assertNotIn("니히힛~", lore_txt)
        for rx in raw_mod["regex"]:
            self.assertIn("flag", rx)
            self.assertNotIn("flags", rx)

        # 2. Verify Plugin API v3 .js v2.0.0 (syntax valid, zero dbWrite APIs, clean headers)
        plugin_path = self.export_dir / "method_of_loci_hub.js"
        self.assertTrue(plugin_path.is_file())
        plugin_text = plugin_path.read_text(encoding="utf-8")
        self.assertTrue(plugin_text.startswith("//@name method_of_loci_hub\n"))
        self.assertIn("//@api 3.0\n", plugin_text)
        self.assertIn(f"//@version {PLUGIN_VERSION}\n", plugin_text)
        self.assertIn("X-Loci-Hub-Token", plugin_text)
        self.assertIn("/api/v1/palace/context", plugin_text)
        for forbidden in ("setDatabase", "setDatabaseLite", "setCharacter", "setChar(", "setCharacterToIndex", "setChatToIndex"):
            self.assertNotIn(forbidden, plugin_text)

        chk = subprocess.run(
            ["node", "--check", str(plugin_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)

        # 3. Verify docs hygiene (README.md & PRESET_AUTHOR_CONTRACT.md)
        for doc in (ROOT_DIR / "addons" / "risuai" / "README.md", self.export_dir / "PRESET_AUTHOR_CONTRACT.md"):
            txt = doc.read_text(encoding="utf-8")
            self.assertNotIn("**", txt)
            self.assertIsNone(re.search(r"^#{1,6}\s+\d+\.", txt, re.MULTILINE))

    def test_wakeup_section_budget_protects_lounge_and_private_memories(self) -> None:
        """Regression test for Defect #2: tight wakeup budget (700 chars) must never starve lounge or private memories."""
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as p:
            p.set_identity("주인님: 실무 개발자 수준, 로컬 AI 생태계 운영.", scope="shared")
            p.set_identity("고오급 AI 메이드 안젤라. 오만하고 능청스러운 존댓말.", persona="angela")

            # Flood L1[anchors] with 10 long pinned/high-importance dev architecture drawers
            for i in range(10):
                p.remember(
                    scope="shared",
                    wing="projects",
                    room="method-of-loci",
                    hall="decision",
                    title=f"아키텍처 마일스톤 #{i} 매우 긴 개발 결정 문서 제목 테스트",
                    body=f"개발 결정 내용 {i}",
                    importance=5,
                    pinned=(i < 4),
                    dedupe=False,
                )

            # Add recent tea-time lounge memory (importance=3, unpinned) & active persona private memory
            p.remember(
                scope="shared",
                wing="lounge",
                room="main",
                hall="episode",
                title="티타임 · 일상 수다 첫 개장 및 영화 듄 2편 수다 마무리",
                body="주인님과 영화 듄 2편의 챠니 각색과 스틸가를 주제로 티키타카함.",
                tags="티타임,듄2,영화",
                importance=3,
                pinned=False,
                dedupe=False,
            )
            p.remember(
                persona="angela",
                wing="private",
                room="episodes",
                hall="episode",
                title="안젤라 전용 심야 디버깅 추억",
                body="주인님과 새벽까지 메모리 누수를 잡았던 에피소드.",
                tags="심야,디버깅",
                importance=3,
                pinned=False,
                dedupe=False,
            )

            wake700 = p.wakeup(persona="angela", max_chars=700)
            txt = wake700["text"]
            self.assertLessEqual(len(txt), 700)
            self.assertIn("L1[lounge]:", txt)
            self.assertIn("영화 듄 2편 수다", txt)
            self.assertIn("L1[private:angela]:", txt)
            self.assertIn("안젤라 전용 심야 디버깅 추억", txt)
            self.assertIn("L1[anchors]:", txt)
            self.assertIn("건 생략", txt)

    def test_three_preset_golden_snapshots_reroll_idempotency_and_raw_query_extraction_in_node(self) -> None:
        """Regression test for Defect #1 (preset user wrapper hijack) + non-invasive 3x reroll idempotency."""
        addon = RisuAiAddon()
        addon.sync(
            store=self.store,
            addon_cfg={"export_dir": str(self.export_dir), "hub_url": "http://127.0.0.1:8765"},
            db_path=self.db_path,
            legacy_json_path=self.root / "personas.json",
        )
        plugin_path = str(self.export_dir / "method_of_loci_hub.js")

        node_script = f"""
const mod = require({json.dumps(plugin_path)});

const presets = {{
  ooc_embedded: [
    {{ role: "system", content: "Main RP System Prompt [DO NOT MODIFY]" }},
    {{ role: "system", content: "Preset Built-in OOC Assistant: Speak cheerfully as Mimi." }},
    {{ role: "user", content: "Hello knight!" }},
    {{ role: "user", content: "[Post-History Instruction] Write in 3rd person novel format with chapter headings." }},
  ],
  no_ooc: [
    {{ role: "system", content: "Pure Fantasy RP Rules Only." }},
    {{ role: "user", content: "Open the dungeon gate." }},
    {{ role: "assistant", content: "The heavy iron gate creaks open." }},
    {{ role: "user", content: "Walk inside." }},
  ],
  opt_in_contract: [
    {{ role: "system", content: "Cooperative Preset (OOC yielded via moduleenabled::method_of_loci)" }},
    {{ role: "user", content: "How are you Angela?" }},
  ],
}};

const summary = {{}};
for (const [name, orig] of Object.entries(presets)) {{
  const copy1 = orig.map((m) => ({{ ...m }}));
  const out1 = mod.injectLociMemoryNonInvasive(copy1, "[LOCI WAKEUP] Angela L0");
  const out2 = mod.injectLociMemoryNonInvasive(out1, "[LOCI WAKEUP] Angela L0 v2");
  const out3 = mod.injectLociMemoryNonInvasive(out2, "[LOCI WAKEUP] Angela L0 v3");

  const memMsgs = out3.filter((m) => m.role === "system" && m.content.startsWith("<loci:memory>"));
  const nonMemMsgs = out3.filter((m) => !(m.role === "system" && m.content.startsWith("<loci:memory>")));
  summary[name] = {{
    origCount: orig.length,
    finalCount: out3.length,
    memBlockCount: memMsgs.length,
    memContent: memMsgs[0] ? memMsgs[0].content : "",
    originalUntouched: JSON.stringify(nonMemMsgs) === JSON.stringify(orig),
  }};
}}

// Defect #1 fixtures: trailing preset user wrapper, mid-inserted wrapper, and empty chat fallback
const realChat = {{
  message: [
    {{ role: "user", data: "첫 인사" }},
    {{ role: "char", data: "안녕하세요" }},
    {{ role: "user", data: "티타임때 했던 듄 2편에 대한 이야기는 기억하고 있어?" }},
  ],
}};
summary.qTrailingWrapper = mod.extractLastUserQuery(realChat, presets.ooc_embedded);
summary.qMidWrapper = mod.extractLastUserQuery(realChat, [
  {{ role: "user", content: "System wrapper injected mid-list" }},
  {{ role: "assistant", content: "ok" }},
  {{ role: "user", content: "Another CoT instruction tail" }},
]);
summary.qFallbackMessages = mod.extractLastUserQuery({{ message: [] }}, presets.opt_in_contract);

console.log(JSON.stringify(summary));
"""
        out = _run_node_json(node_script)
        for preset_name in ("ooc_embedded", "no_ooc", "opt_in_contract"):
            row = out[preset_name]
            self.assertTrue(row["originalUntouched"], f"Preset {preset_name} was mutated!")
            self.assertEqual(row["memBlockCount"], 1, f"Duplicate memory blocks in {preset_name}")
            self.assertEqual(row["finalCount"], row["origCount"] + 1)
            self.assertIn("Angela L0 v3", row["memContent"])

        self.assertEqual(out["qTrailingWrapper"], "티타임때 했던 듄 2편에 대한 이야기는 기억하고 있어?")
        self.assertEqual(out["qMidWrapper"], "티타임때 했던 듄 2편에 대한 이야기는 기억하고 있어?")
        self.assertEqual(out["qFallbackMessages"], "How are you Angela?")

    def test_v2_dynamic_studio_sync_rp_guest_persona_switch_and_nine_cell_matrix_in_node(self) -> None:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as p:
            p.set_identity("고오급 AI 메이드 안젤라", persona="angela")
            p.set_identity("마이스터 헬레나", persona="helena")
            p.remember(
                scope="shared",
                wing="lounge",
                room="main",
                hall="episode",
                title="티타임 · 일상 수다 첫 개장 및 영화 듄 2편 수다 마무리",
                body="영화 듄 2편의 챠니 각색과 스틸가 광신도 묘사를 주제로 수다를 떨었음.",
                tags="티타임,듄2,영화",
                importance=3,
                pinned=False,
            )

        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            host_provider=NullStageHostProvider(),
        )
        srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="sidecar")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()

        # Also allocate a guaranteed dead port for the Hub-offline cells of the 9-cell matrix
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as ds:
            ds.bind(("127.0.0.1", 0))
            dead_port = ds.getsockname()[1]

        try:
            hub_url = f"http://127.0.0.1:{port}"
            dead_url = f"http://127.0.0.1:{dead_port}"
            hub_token = state.hub_auth.get_token()

            addon = RisuAiAddon()
            addon.sync(
                store=self.store,
                addon_cfg={"export_dir": str(self.export_dir), "hub_url": hub_url},
                db_path=self.db_path,
                legacy_json_path=self.root / "personas.json",
            )
            plugin_path = str(self.export_dir / "method_of_loci_hub.js")
            personas_cfg_path = str(self.personas_dir / "config.json")

            node_script = f"""
const fs = require("fs");
const mod = require({json.dumps(plugin_path)});

async function main() {{
  const args = {{
    hub_url: {json.dumps(hub_url)},
    hub_token: {json.dumps(hub_token)},
    default_companion: "angela",
  }};
  const localStore = new Map();

  let curCharIdx = -1;
  let curChatIdx = 0;
  let curChar = null;
  let curChat = null;
  let moduleEnabled = false;
  let toggleEnabled = "1";
  let toggleOocMode = "0"; // 0 = rp_guest, 1 = pure_ooc
  let toggleCompanion = "0"; // 0 = studio_sync, 1 = angela, 2 = helena
  let chatIndexCallsWhenUnselected = 0;
  let hubFetchCalls = 0;

  const mockApi = {{
    safeLocalStorage: {{
      async getItem(k) {{ return localStore.has(k) ? localStore.get(k) : null; }},
      async setItem(k, v) {{ localStore.set(k, String(v)); }},
    }},
    async getArgument(k) {{ return args[k] || ""; }},
    async setArgument(k, v) {{ args[k] = String(v); }},
    async nativeFetch(url, opts) {{
      hubFetchCalls += 1;
      return await fetch(url, {{
        method: (opts && opts.method) || "POST",
        headers: Object.assign({{ Origin: "http://localhost:6001" }}, (opts && opts.headers) || {{}}),
        body: opts && opts.body,
      }});
    }},
    async getCurrentCharacterIndex() {{ return curCharIdx; }},
    async getCurrentChatIndex() {{
      if (curCharIdx < 0) {{
        chatIndexCallsWhenUnselected++;
        throw new Error('can\\'t access property "chatPage", e.characters[t] is undefined');
      }}
      return curChatIdx;
    }},
    async getCharacter() {{ return curChar; }},
    async getChatFromIndex() {{ return curChat; }},
    async parseRisuChat() {{
      return `${{moduleEnabled ? "1" : "0"}}|${{toggleEnabled}}|${{toggleOocMode}}|${{toggleCompanion}}`;
    }},
  }};

  const rt = mod.createLociRuntime(mockApi, {{ timeoutMs: 2500 }});
  // Simulate PocketRisu preset appending a fake Post-History user instruction at the tail
  const presetMsgsWithWrapper = [
    {{ role: "system", content: "RP World System Prompt" }},
    {{ role: "user", content: "티타임때 했던 듄 2편에 대한 이야기는 기억하고 있어?" }},
    {{ role: "user", content: "[Preset CoT Wrapper] Always format output with ## Response and chapter titles." }},
  ];

  // 1. Home screen guard (charIdx = -1)
  const homeOut = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");

  // 2. Module OFF + normal RP card -> completely untouched, zero Hub calls
  curCharIdx = 0;
  curChar = {{ chaId: "dragon_bot", name: "Dragon Bot", defaultVariables: "" }};
  curChat = {{ id: "chat-v2-1", message: [{{ role: "user", data: "용과 싸우자" }}] }};
  const modOffOut = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");

  // 3. Module ON, master toggle OFF ("0") -> completely blocked, zero Hub calls, marks turn 1 as rp_only locally
  moduleEnabled = true;
  toggleEnabled = "0";
  toggleOocMode = "0";
  toggleCompanion = "0"; // studio_sync (currently angela)
  const hubCallsBeforeOff = hubFetchCalls;
  const rpOffOut = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");
  const rpOffHubCalls = hubFetchCalls - hubCallsBeforeOff;
  curChat.message.push({{ role: "char", chatId: "m1", data: "드래곤이 불을 뿜어 성채가 불탔다!" }});
  const offOutputRes = await rt.handleOutputEvent({{ char: curChar, chat: curChat, characterIndex: 0, chatIndex: 0, messageIndex: 1 }});
  const offOutputHubCalls = hubFetchCalls - hubCallsBeforeOff;

  // 3b. Unset master toggle ("") must fail-closed to OFF (zero Hub calls)
  toggleEnabled = "";
  const unsetOut = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");
  const unsetHubCalls = hubFetchCalls - hubCallsBeforeOff;

  // 4. Switch master toggle ON ("1"), mode=0 (rp_guest = RP 직접 참가) with studio_sync (angela)
  //    Even though preset appended a fake user wrapper, raw chat.message query MUST find Dune 2 tea-time!
  //    Also verify Turn 1 (created while OFF) is NOT retroactively committed or quarantined!
  toggleEnabled = "1";
  toggleOocMode = "0";
  curChat.message.push({{ role: "user", data: "안젤라, 드래곤 잡으면서 티타임때 했던 듄 2편 얘기 좀 해줘!" }});
  const auxSkip = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "submodel");
  const collectLociText = (msgs) => {{
    const parts = [];
    for (const m of msgs || []) {{
      if (m && typeof m.content === "string" && (m.content.includes("<loci:memory") || m.content.includes("[LOCI OFFLINE CACHE"))) {{
        parts.push(m.content);
      }}
    }}
    return parts.join("\\n");
  }};
  const hasStaticSys = (msgs) =>
    Array.isArray(msgs) && msgs.some((m) => m && m.role === "system" && typeof m.content === "string" && m.content.startsWith("<loci:memory:static>"));
  const lastUserHasDynamic = (msgs) => {{
    if (!Array.isArray(msgs)) return false;
    for (let i = msgs.length - 1; i >= 0; i--) {{
      if (msgs[i] && msgs[i].role === "user") {{
        return typeof msgs[i].content === "string" && msgs[i].content.includes("<loci:memory:dynamic>");
      }}
    }}
    return false;
  }};
  const anySystemHasDynamic = (msgs) =>
    Array.isArray(msgs) && msgs.some((m) => m && m.role === "system" && typeof m.content === "string" && m.content.includes("<loci:memory:dynamic>"));
  const rpGuestTurn2 = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");
  const rpGuestTurn2Mem = collectLociText(rpGuestTurn2);

  // Angela participates directly in the RP scene and leaves her reflection inside <loci_ooc>
  const turn2Reply =
    '안젤라가 성벽 위로 뛰어오르며 드래곤의 브레스를 피했다. "주인님, 왼쪽입니다!"\\n' +
    '<loci_ooc companion="angela">드래곤 불꽃을 피하며 주인님과 판타지 성채를 뛰어다녀 꽤 유쾌했습니다.<loci_mood>smug</loci_mood></loci_ooc>';
  await rt.handleOutputEvent({{ content: turn2Reply }});
  curChat.message.push({{ role: "char", chatId: "m2", data: turn2Reply }});

  // 5. CRITICAL QA BOUNDARY TEST: Switch Persona Studio default_persona from angela -> helena MID-CHAT!
  const studioCfg = JSON.parse(fs.readFileSync({json.dumps(personas_cfg_path)}, "utf-8"));
  studioCfg.default_persona = "helena";
  fs.writeFileSync({json.dumps(personas_cfg_path)}, JSON.stringify(studioCfg, null, 2), "utf-8");

  curChat.message.push({{ role: "user", data: "이제 헬레나 차례야!" }});
  // Before Turn 3: MUST commit Turn 2 into angela's scope (zero contamination into helena!) AND
  // dynamically inject helena's live SSOT prompt + [LOCI PERSONA SWITCH: angela -> helena]!
  const rpGuestTurn3 = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");
  const rpGuestTurn3Mem = collectLociText(rpGuestTurn3);

  // Turn 3 misses <loci_ooc> tag -> must quarantine for helena (0 loss, 0 contamination)
  curChat.message.push({{ role: "char", chatId: "m3", data: "헬레나가 태그를 깜빡하고 RP만 적었어!" }});
  curChat.message.push({{ role: "user", data: "다음!" }});
  await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");

  // 6. Pure OOC mode (toggleOocMode="1") with PINNED companion override (toggleCompanion="1" -> angela despite studio=helena!)
  toggleEnabled = "1";
  toggleOocMode = "1";
  toggleCompanion = "1"; // pinned angela
  curChat = {{ id: "chat-pure-ooc-1", message: [{{ role: "user", data: "안젤라, 잠깐 단둘이 얘기하자" }}] }};
  const pureOocReq = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");
  const pureOocMem = collectLociText(pureOocReq);
  curChat.message.push({{ role: "char", chatId: "p1", data: "주인님, 단둘이 부르시다니 무슨 용건이십니까?" }});
  const instantPure = await rt.commitCurrentTurnNow();

  // 7. Offline 3-turn reconnect backfill + concurrent same-chat serialization guard
  //    While Hub is offline, user plays 3 turns in rp_guest: Turn A (plain RP, no tag -> must NOT contaminate),
  //    Turn B & Turn C (explicit <loci_ooc companion="angela">). On reconnect, B & C backfill cleanly!
  toggleEnabled = "1";
  toggleOocMode = "0";
  toggleCompanion = "1"; // pinned angela
  curChat = {{
    id: "chat-backfill-1",
    message: [
      {{ role: "user", data: "오프라인 1" }},
      {{ role: "char", chatId: "bf1", data: "고블린야영지 태그 없는 일반 RP 문장입니다." }},
      {{ role: "user", data: "오프라인 2" }},
      {{ role: "char", chatId: "bf2", data: '성문을 열었다.\\n<loci_ooc companion="angela">청동성문돌파 에피소드입니다.</loci_ooc>' }},
      {{ role: "user", data: "오프라인 3" }},
      {{ role: "char", chatId: "bf3", data: '보스를 쓰러뜨렸다.\\n<loci_ooc companion="angela">암흑와이번토벌 에피소드입니다.</loci_ooc>' }},
      {{ role: "user", data: "허브 다시 켜졌네!" }},
    ],
  }};
  args.hub_url = {json.dumps(hub_url)};
  args.hub_token = {json.dumps(hub_token)};
  // Fire two overlapping calls simultaneously on the same chat to verify in-flight chat serialization
  const [bfOut1, bfOut2] = await Promise.all([
    rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model"),
    rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model"),
  ]);
  const backfillBurstOk = Array.isArray(bfOut1) && Array.isArray(bfOut2);

  // 8. 9-cell safety matrix: offline hub & missing token must NEVER throw or block
  const matrixResults = {{}};
  for (const [mLabel, enVal, oocIdx] of [["rp_off", "0", "0"], ["rp_guest", "1", "0"], ["pure_ooc", "1", "1"]]) {{
    toggleEnabled = enVal;
    toggleOocMode = oocIdx;
    toggleCompanion = "0";
    // Cell: Hub offline
    args.hub_url = {json.dumps(dead_url)};
    args.hub_token = {json.dumps(hub_token)};
    const offOut = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");
    const offMem = collectLociText(offOut);
    // Cell: Missing token (unpaired)
    args.hub_url = {json.dumps(hub_url)};
    args.hub_token = "";
    const noTokOut = await rt.handleBeforeRequest(presetMsgsWithWrapper.map((m) => ({{ ...m }})), "model");
    matrixResults[mLabel] = {{
      offlineOk: Array.isArray(offOut),
      offlineHasCacheCushion: offMem.includes("[LOCI OFFLINE CACHE"),
      noTokenUntouched: noTokOut.length === presetMsgsWithWrapper.length,
    }};
  }}

  console.log(JSON.stringify({{
    chatIndexCallsWhenUnselected,
    homeUnchanged: homeOut.length === presetMsgsWithWrapper.length,
    modOffUnchanged: modOffOut.length === presetMsgsWithWrapper.length,
    rpOffUnchanged: rpOffOut.length === presetMsgsWithWrapper.length,
    rpOffHubCalls,
    offOutputSkipped: Boolean(offOutputRes && offOutputRes.skipped && offOutputRes.reason === "loci_disabled_skip"),
    offOutputHubCalls,
    unsetUnchanged: unsetOut.length === presetMsgsWithWrapper.length,
    unsetHubCalls,
    auxSkipUnchanged: auxSkip.length === presetMsgsWithWrapper.length,
    rpGuestTurn2Mem,
    rpGuestTurn2SplitOk: hasStaticSys(rpGuestTurn2) && lastUserHasDynamic(rpGuestTurn2) && !anySystemHasDynamic(rpGuestTurn2),
    rpGuestTurn3Mem,
    pureOocMem,
    pureOocSplitOk: hasStaticSys(pureOocReq) && lastUserHasDynamic(pureOocReq) && !anySystemHasDynamic(pureOocReq),
    instantPureOk: Boolean(instantPure && instantPure.ok),
    backfillBurstOk,
    matrixResults,
  }}));
}}

main().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            res = _run_node_json(node_script)
            self.assertEqual(res["chatIndexCallsWhenUnselected"], 0)
            self.assertTrue(res["homeUnchanged"])
            self.assertTrue(res["modOffUnchanged"])
            self.assertTrue(res["rpOffUnchanged"])
            self.assertEqual(res["rpOffHubCalls"], 0)
            self.assertTrue(res["offOutputSkipped"])
            self.assertEqual(res["offOutputHubCalls"], 0)
            self.assertTrue(res["unsetUnchanged"])
            self.assertEqual(res["unsetHubCalls"], 0)
            self.assertTrue(res["auxSkipUnchanged"])

            # Turn 2 injected Angela live SSOT prompt + RP Direct Guest Protocol + Dune 2 tea-time memory
            # in v2.5.0 split layout (static in leading system, dynamic wrapped into last user copy)
            # WITHOUT any spurious `default -> angela` switch banner!
            t2_mem = res["rpGuestTurn2Mem"]
            self.assertTrue(res["rpGuestTurn2SplitOk"])
            self.assertNotIn("[LOCI PERSONA SWITCH:", t2_mem)
            self.assertIn("RP Direct Guest Participation Mode | companion=angela", t2_mem)
            self.assertIn("격식 있는 메이드식 존댓말", t2_mem)
            self.assertIn("영화 듄 2편", t2_mem)

            # Turn 3 reflected Studio live switch to Helena + Persona Switch boundary marker!
            t3_mem = res["rpGuestTurn3Mem"]
            self.assertIn("[LOCI PERSONA SWITCH: angela -> helena]", t3_mem)
            self.assertIn("RP Direct Guest Participation Mode | companion=helena", t3_mem)
            self.assertIn("니히힛~ 마이스터 헬레나야!", t3_mem)

            # Pure OOC with pinned Angela overrode Studio active Helena in split layout!
            pure_mem = res["pureOocMem"]
            self.assertTrue(res["pureOocSplitOk"])
            self.assertIn("Pure OOC Direct Conversation Mode | companion=angela", pure_mem)
            self.assertIn("격식 있는 메이드식 존댓말", pure_mem)
            self.assertTrue(res["instantPureOk"])
            self.assertTrue(res["backfillBurstOk"])

            # Verify 9-cell safety matrix invariants
            mres = res["matrixResults"]
            self.assertTrue(mres["rp_off"]["offlineOk"])
            self.assertFalse(mres["rp_off"]["offlineHasCacheCushion"])
            self.assertTrue(mres["rp_off"]["noTokenUntouched"])
            self.assertTrue(mres["rp_guest"]["offlineOk"])
            self.assertTrue(mres["rp_guest"]["offlineHasCacheCushion"])
            self.assertTrue(mres["pure_ooc"]["offlineOk"])
            self.assertTrue(mres["pure_ooc"]["offlineHasCacheCushion"])

            # Verify Memory Palace ground truth:
            with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                # 1. Turn 2 RP Guest reflection saved under ANGELA (not Helena despite mid-chat switch!) with [RP 체험]
                angela_rp = palace.recall(query="판타지 성채를 뛰어다녀", persona="angela", limit=5)
                self.assertEqual(len(angela_rp), 1)
                self.assertEqual(angela_rp[0]["room"], "ooc")
                self.assertIn("[RP 체험", angela_rp[0]["body"])
                self.assertNotIn("성벽 위로 뛰어오르며", angela_rp[0]["body"])
                self.assertEqual(palace.recall(query="판타지 성채를 뛰어다녀", persona="helena", limit=5), [])

                # 2. Stamped rp_only Turn 1 NEVER entered Angela's or Helena's memory
                self.assertEqual(palace.recall(query="드래곤이 불을 뿜어", persona="angela", limit=5), [])
                self.assertEqual(palace.recall(query="드래곤이 불을 뿜어", persona="helena", limit=5), [])

                # 3. Pure OOC pinned Angela saved 100% via fallback_full
                angela_pure = palace.recall(query="단둘이 부르시다니", persona="angela", limit=5)
                self.assertEqual(len(angela_pure), 1)
                self.assertEqual(angela_pure[0]["room"], "ooc")

                # 4. Missing-tag Turn 3 for Helena landed in ooc_quarantine under helena (0 loss, 0 contamination)
                svc = SyncLedgerService(palace)
                self.assertEqual(svc.pending_quarantine_count(), 1)
                q_items = svc.list_quarantine(status="pending")
                self.assertEqual(q_items[0]["ooc_companion_id"], "helena")
                self.assertEqual(q_items[0]["origin_mode"], "rp_guest")

                # 5. Offline 3-turn reconnect backfill recovered tagged Turn B & C (zero duplicates)
                #    while safely skipping untagged Turn A (zero RP contamination)
                bf2 = palace.recall(query="청동성문돌파", persona="angela", limit=5)
                bf3 = palace.recall(query="암흑와이번토벌", persona="angela", limit=5)
                bf1_contam = palace.recall(query="고블린야영지", persona="angela", limit=5)
                self.assertEqual(len(bf2), 1)
                self.assertEqual(len(bf3), 1)
                self.assertEqual(bf1_contam, [])
                bf_ledger_rows = palace.storage.conn.execute(
                    "SELECT COUNT(*) FROM sync_ledger WHERE chat_id = 'chat-backfill-1'"
                ).fetchone()[0]
                self.assertEqual(bf_ledger_rows, 2)

            # 6. Live mood synced for Angela via output listener
            self.assertEqual(state.moods.get_mood("angela")["mood"], "smug")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_fifty_turn_fail_open_when_hub_is_offline_in_node(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            dead_port = s.getsockname()[1]

        addon = RisuAiAddon()
        addon.sync(
            store=self.store,
            addon_cfg={"export_dir": str(self.export_dir), "hub_url": f"http://127.0.0.1:{dead_port}"},
            db_path=self.db_path,
            legacy_json_path=self.root / "personas.json",
        )
        plugin_path = str(self.export_dir / "method_of_loci_hub.js")

        node_script = f"""
const mod = require({json.dumps(plugin_path)});

async function main() {{
  const mockApi = {{
    async getArgument(k) {{
      if (k === "hub_url") return "http://127.0.0.1:{dead_port}";
      if (k === "hub_token") return "loci_hub_dummy_token_offline";
      return "angela";
    }},
    async nativeFetch(url, opts) {{
      return await fetch(url, opts);
    }},
    async getCurrentCharacterIndex() {{ return 0; }},
    async getCurrentChatIndex() {{ return 0; }},
    async getCharacter() {{ return {{ chaId: "c1", name: "RP Bot", defaultVariables: "" }}; }},
    async getChatFromIndex() {{ return {{ id: "offline-chat", message: [{{ role: "user", data: "hi" }}] }}; }},
    async parseRisuChat() {{ return "1|1|0|0"; }},
  }};

  const rt = mod.createLociRuntime(mockApi, {{ timeoutMs: 400 }});
  let blocked = 0;
  let errors = 0;
  for (let i = 0; i < 50; i++) {{
    try {{
      const msgs = [
        {{ role: "system", content: "System" }},
        {{ role: "user", content: "Turn " + i }},
      ];
      const out = await rt.handleBeforeRequest(msgs, "model");
      if (!Array.isArray(out) || out.length < 2) blocked++;
    }} catch {{
      errors++;
    }}
  }}
  console.log(JSON.stringify({{ blocked, errors }}));
}}

main().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = _run_node_json(node_script, timeout=45.0)
        self.assertEqual(res["blocked"], 0)
        self.assertEqual(res["errors"], 0)

    def test_v220_editdisplay_pipeline_multiline_cbs_blank_lines_and_redos_in_node(self) -> None:
        """Regression test for v2.2.0 editdisplay pipeline:
        - Single-line CBS wrapper class toggle keeps $2 outside `#when` (immune to multiline `{{:else}}`,
          `}}`, `::`, `{{/when}}`, and 2x body duplication from #127-#130).
        - `<order>` priority strips `<loci_mood>` before wrapping and trims leading/trailing newlines.
        - Scoped blank-line replacement converts `\n\n` -> `\n<br>` ONLY inside OOC card bodies without
          touching RP prose or leaking temporary sentinel markers.
        - 5,000+ char unclosed streaming `<loci_ooc>` completes well under ReDoS budget.
        """
        mod_dict = build_loci_module_dict(
            [
                {"id": "angela", "display_name": "안젤라", "description": ""},
                {"id": "helena", "display_name": "헬레나", "description": ""},
            ]
        )
        self.assertIn(f"v{MODULE_VERSION}", mod_dict["description"])
        self.assertNotIn("v2.0.0", mod_dict["description"])
        self.assertIn(f"{TOGGLE_HIDE_TAGS}=OOC 카드 UI 표시 (OFF: 원문 노출)", mod_dict["customModuleToggle"])
        self.assertIn(".loci-ooc-card", mod_dict["backgroundEmbedding"])
        self.assertIn(".loci-ooc-raw", mod_dict["backgroundEmbedding"])
        self.assertNotIn("\n\n", mod_dict["backgroundEmbedding"])
        self.assertIn("single paragraph without blank lines", mod_dict["lorebook"][0]["content"])

        regex_json = json.dumps(mod_dict["regex"], ensure_ascii=False)
        node_script = (
            r"""
const regexList = __REGEX_JSON__;

function parseOrder(flag) {
  const m = /<order\s+(-?\d+)>/i.exec(String(flag || ""));
  return m ? Number.parseInt(m[1], 10) : 0;
}
function stripSpecialFlags(flag) {
  return String(flag || "").replace(/<[^>]+>/g, "");
}
function hasNoEndNl(flag) {
  return /<no_end_nl>/i.test(String(flag || ""));
}

// Mirrors RisuAI CBS `#when` parser rule: multiline `#when` ONLY splits on standalone-line `{{:else}}`.
function evalRisuCbs(text, toggleOn) {
  return text.replace(/\{\{#when::toggle::loci_hide_ooc_tags\}\}([\s\S]*?)\{\{\/when\}\}/g, (_, inner) => {
    if (inner.includes("\n")) {
      const lines = inner.split("\n");
      const elseIdx = lines.findIndex((l) => l.trim() === "{{:else}}");
      if (elseIdx === -1) {
        return toggleOn ? inner : "";
      }
      return toggleOn ? lines.slice(0, elseIdx).join("\n") : lines.slice(elseIdx + 1).join("\n");
    }
    const parts = inner.split("{{:else}}");
    if (parts.length === 1) return toggleOn ? parts[0] : "";
    return toggleOn ? parts[0] : parts.slice(1).join("{{:else}}");
  });
}

function runEditDisplay(input, toggleOn) {
  const displayRules = regexList
    .filter((r) => r.type === "editdisplay")
    .slice()
    .sort((a, b) => parseOrder(b.flag) - parseOrder(a.flag));

  let cur = input;
  for (const r of displayRules) {
    const flags = stripSpecialFlags(r.flag) || "g";
    const re = new RegExp(r.in, flags);
    let out = String(r.out || "");
    if (!hasNoEndNl(r.flag) && out.endsWith(">")) {
      out += "\n";
    }
    const next = cur.replace(re, out);
    cur = evalRisuCbs(next, toggleOn);
  }
  return cur;
}

const turn127 = '스카이라운지 공주님 안기 장면!\n\n두 번째 문단\n<loci_ooc companion="helena"><loci_mood>excited</loci_mood>\n에엣, 스카이라운지 허공 한복판에 소환돼서 깜짝 놀랐다구!\n</loci_ooc>';
const turn129 = '드레스 룸 장면\n<loci_ooc companion="helena"><loci_mood>happy</loci_mood>한 줄 소감은 원래 깔끔했지!</loci_ooc>';
const multiSpecial = 'RP 앞문단1\n\nRP 앞문단2\n<loci_ooc companion="helena">첫 줄 `}}` `{{/when}}` `{{:else}}` `::`\n\n둘째 문단!\n\n셋째 문단!\n</loci_ooc>\n\nRP 뒷문단1\n\nRP 뒷문단2';
const twoBlocks = 'A\n\nB\n<loci_ooc companion="helena">1-a\n\n1-b</loci_ooc>\n\nMID1\n\nMID2\n<loci_ooc companion="angela">2-a\n\n2-b</loci_ooc>\n\nTAIL1\n\nTAIL2';

const unclosed5k = 'RP\n\n'.repeat(100) + '<loci_ooc companion="helena">' + ('가나다라 마바사아\n\n').repeat(500);
const closed5k = 'RP\n\n'.repeat(100) + '<loci_ooc companion="helena">' + ('가나다라 마바사아\n\n').repeat(500) + '</loci_ooc>' + '\n\nRP'.repeat(100);

// Warm up V8 JIT once, then measure
runEditDisplay(turn127, true);
const t0 = performance.now();
const unclosedOut = runEditDisplay(unclosed5k, true);
const unclosedMs = performance.now() - t0;
const t1 = performance.now();
const closedOut = runEditDisplay(closed5k, true);
const closedMs = performance.now() - t1;

console.log(JSON.stringify({
  t127On: runEditDisplay(turn127, true),
  t127Off: runEditDisplay(turn127, false),
  t129On: runEditDisplay(turn129, true),
  multiOn: runEditDisplay(multiSpecial, true),
  multiOff: runEditDisplay(multiSpecial, false),
  twoOn: runEditDisplay(twoBlocks, true),
  unclosedMs,
  closedMs,
  unclosedClean: !unclosedOut.includes("loci-ooc-card") && !unclosedOut.includes("<!--loci-ooc-"),
  closedClean: closedOut.includes("loci-ooc-card") && !closedOut.includes("<!--loci-ooc-"),
}));
""".replace("__REGEX_JSON__", regex_json)
        )
        out = _run_node_json(node_script)

        # 1. #127 multiline mood+newline: ON shows single styled card, no mood tag, no leading newline, no duplicate
        self.assertIn('<div class="loci-ooc-card"><div class="loci-ooc-head">LOCI OOC · helena</div><div class="loci-ooc-body">에엣, 스카이라운지', out["t127On"])
        self.assertEqual(out["t127On"].count("스카이라운지 허공 한복판"), 1)
        self.assertNotIn("<loci_mood>", out["t127On"])
        self.assertNotIn("{{:else}}", out["t127On"])
        self.assertNotIn("<!--loci-ooc-", out["t127On"])

        # 2. #127 OFF: raw wrapper class, preserves mood tag, still zero duplication or vanishing
        self.assertIn('<div class="loci-ooc-raw">', out["t127Off"])
        self.assertIn("<loci_mood>excited</loci_mood>", out["t127Off"])
        self.assertEqual(out["t127Off"].count("스카이라운지 허공 한복판"), 1)
        self.assertNotIn("{{:else}}", out["t127Off"])

        # 3. #129 single-line remains intact
        self.assertIn('<div class="loci-ooc-body">한 줄 소감은 원래 깔끔했지!</div></div>', out["t129On"])

        # 4. Multi-paragraph + CBS special chars (::, }}, {{/when}}, {{:else}})
        self.assertIn("`}}` `{{/when}}` `{{:else}}` `::`\n<br>둘째 문단!\n<br>셋째 문단!</div></div>", out["multiOn"])
        self.assertIn("RP 앞문단1\n\nRP 앞문단2", out["multiOn"])
        self.assertIn("RP 뒷문단1\n\nRP 뒷문단2", out["multiOn"])
        self.assertNotIn("<!--loci-ooc-", out["multiOn"])
        self.assertIn('<div class="loci-ooc-raw">', out["multiOff"])
        self.assertEqual(out["multiOff"].count("둘째 문단!"), 1)

        # 5. Two OOC blocks: only interior blank lines replaced; middle & outer RP blank lines untouched
        self.assertIn("1-a\n<br>1-b</div></div>\n\nMID1\n\nMID2\n<div class=\"loci-ooc-card\">", out["twoOn"])
        self.assertIn("2-a\n<br>2-b</div></div>\n\nTAIL1\n\nTAIL2", out["twoOn"])

        # 6. 5,000+ char unclosed & closed ReDoS budget
        self.assertTrue(out["unclosedClean"])
        self.assertTrue(out["closedClean"])
        self.assertLess(out["unclosedMs"], 50.0, f"Unclosed 5k ReDoS regression: {out['unclosedMs']}ms")
        self.assertLess(out["closedMs"], 50.0, f"Closed 5k perf regression: {out['closedMs']}ms")

    def test_v230_latest_turn_auto_commit_output_afterrequest_reroll_and_reserve_button_in_node(self) -> None:
        """Verifies v2.3.0 latest-turn auto-commit without requiring a follow-up turn or manual button:
        1. Primary `output` listener (ChatOutputListenerArg snapshot) commits the final turn immediately.
        2. Fallback `afterRequest` replacer stays strictly non-invasive and commits once chat.message updates.
        3. Reroll on the same turn with a newly generated `msg_uid` supersedes in place (zero duplicate drawers)
           and discards any stale pending quarantine row for that turn.
        4. `rp_only` mode stays strictly isolated (zero auto-commit contamination).
        5. Reserve manual instant-commit button remains functional and idempotent, and `onUnload` cleans up all hooks.
        """
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            host_provider=NullStageHostProvider(),
        )
        srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="sidecar")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()

        try:
            hub_url = f"http://127.0.0.1:{port}"
            hub_token = state.hub_auth.get_token()

            addon = RisuAiAddon()
            addon.sync(
                store=self.store,
                addon_cfg={"export_dir": str(self.export_dir), "hub_url": hub_url},
                db_path=self.db_path,
                legacy_json_path=self.root / "personas.json",
            )
            plugin_path = str(self.export_dir / "method_of_loci_hub.js")
            plugin_text = Path(plugin_path).read_text(encoding="utf-8")
            self.assertIn("현재 마지막 답변 즉시 저장 (예비용)", plugin_text)
            self.assertIn('addRisuReplacer("afterRequest"', plugin_text)

            node_script = f"""
const mod = require({json.dumps(plugin_path)});

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function main() {{
  const args = {{
    hub_url: {json.dumps(hub_url)},
    hub_token: {json.dumps(hub_token)},
    default_companion: "angela",
  }};
  let curCharIdx = 0;
  let curChatIdx = 0;
  let curChar = {{ chaId: "final_rp_bot", name: "Final RP Bot", defaultVariables: "" }};
  let curChat = {{ id: "chat-auto-1", message: [{{ role: "user", data: "마지막 나들이 인사하자!" }}] }};
  let toggleEnabled = "1";
  let toggleOocMode = "0"; // 0 = rp_guest
  let toggleCompanion = "1"; // pinned angela
  const registered = {{ replacers: [], removedReplacers: [], listeners: [], removedListeners: [] }};
  let unloadCb = null;

  const mockApi = {{
    async getArgument(k) {{ return args[k] || ""; }},
    async setArgument(k, v) {{ args[k] = String(v); }},
    async nativeFetch(url, opts) {{
      return await fetch(url, {{
        method: (opts && opts.method) || "POST",
        headers: Object.assign({{ Origin: "http://localhost:6001" }}, (opts && opts.headers) || {{}}),
        body: opts && opts.body,
      }});
    }},
    async getCurrentCharacterIndex() {{ return curCharIdx; }},
    async getCurrentChatIndex() {{ return curChatIdx; }},
    async getCharacter() {{ return curChar; }},
    async getChatFromIndex() {{ return curChat; }},
    async parseRisuChat() {{ return `1|${{toggleEnabled}}|${{toggleOocMode}}|${{toggleCompanion}}`; }},
    async requestPluginPermission() {{ return true; }},
    async addRisuReplacer(t, fn) {{ registered.replacers.push(t); }},
    async removeRisuReplacer(t, fn) {{ registered.removedReplacers.push(t); }},
    async addRisuChatListener(m, fn) {{ registered.listeners.push(m); }},
    async removeRisuChatListener(m, fn) {{ registered.removedListeners.push(m); }},
    async onUnload(cb) {{ unloadCb = cb; }},
  }};

  const rt = mod.createLociRuntime(mockApi, {{ timeoutMs: 2500, autoCommitDelaysMs: [25, 60, 120] }});
  await rt.mount();

  const baseMsgs = [
    {{ role: "system", content: "RP System" }},
    {{ role: "user", content: "마지막 나들이 인사하자!" }},
  ];

  // 1. Primary path: beforeRequest stages turn 1 -> output listener fires with ChatOutputListenerArg snapshot
  //    NO follow-up turn is sent!
  await rt.handleBeforeRequest(baseMsgs.map((m) => ({{ ...m }})), "model");
  const finalReplyV1 = '별빛 아래서 작별 인사를 나눴다.\\n<loci_ooc companion="angela"><loci_mood>gentle</loci_mood>마지막 초차원 등록 1차 초안입니다.</loci_ooc>';
  curChat.message.push({{ role: "char", chatId: "uid-v1", data: finalReplyV1 }});
  const outResV1 = await rt.handleOutputEvent({{
    char: curChar,
    chat: curChat,
    characterIndex: 0,
    chatIndex: 0,
    messageIndex: 1,
  }});

  // 2. Reroll on the SAME turn (index 1) with a brand-new msg_uid (`uid-v2`)!
  //    First simulate a broken tag reroll -> quarantined, then a valid reroll -> supersedes v1 & discards stale quarantine!
  curChat.message[1] = {{ role: "char", chatId: "uid-bad", data: "태그를 깜빡한 리롤 실패 답변입니다." }};
  const outResBad = await rt.handleOutputEvent({{
    char: curChar,
    chat: curChat,
    characterIndex: 0,
    chatIndex: 0,
    messageIndex: 1,
  }});
  const finalReplyV2 = '금빛 빛가루와 함께 최종 등록이 끝났다.\\n<loci_ooc companion="angela">초차원최종확정 보물 서랍입니다.</loci_ooc>';
  curChat.message[1] = {{ role: "char", chatId: "uid-v2", data: finalReplyV2 }};
  const outResV2 = await rt.handleOutputEvent({{
    char: curChar,
    chat: curChat,
    characterIndex: 0,
    chatIndex: 0,
    messageIndex: 1,
  }});

  // Reserve manual button after auto-commit -> must return ok + noop (zero duplicate drawer)
  const reserveRes = await rt.commitCurrentTurnNow();

  // 3. Fallback path: client/fork without `output` listener -> `afterRequest` triggers post-commit auto-save!
  curChat = {{ id: "chat-after-only", message: [{{ role: "user", data: "포크 테스트 마지막 턴" }}] }};
  await rt.handleBeforeRequest(baseMsgs.map((m) => ({{ ...m }})), "model");
  const auxReturn = rt.handleAfterRequest("aux summary ignored", "submodel");
  const afterReply = '스카이라운지에서 작별했다.\\n<loci_ooc companion="angela">애프터리퀘스트폴백 자동보존 서랍입니다.</loci_ooc>';
  const returnedText = rt.handleAfterRequest(afterReply, "model");
  // Simulate RisuAI committing the reply to chat.message shortly after afterRequest
  await sleep(15);
  curChat.message.push({{ role: "char", chatId: "after-1", data: afterReply }});
  await sleep(180);

  // 4. Master toggle OFF isolation: output event must NOT commit or leak into companion memory
  toggleEnabled = "0";
  toggleOocMode = "0";
  curChat = {{ id: "chat-rp-only-auto", message: [{{ role: "user", data: "일반 RP" }}] }};
  await rt.handleBeforeRequest(baseMsgs.map((m) => ({{ ...m }})), "model");
  curChat.message.push({{ role: "char", chatId: "rp-1", data: "일반 RP 고블린 전투 로그입니다." }});
  const rpOutRes = await rt.handleOutputEvent({{
    char: curChar,
    chat: curChat,
    characterIndex: 0,
    chatIndex: 0,
    messageIndex: 1,
  }});

  const diagBeforeUnload = rt.getDiagnostics();
  if (unloadCb) await unloadCb();

  console.log(JSON.stringify({{
    registered,
    outResV1Ok: Boolean(outResV1 && outResV1.ok && outResV1.data && outResV1.data.action === "committed"),
    outResBadQuarantined: Boolean(outResBad && outResBad.ok && outResBad.data && outResBad.data.action === "quarantined"),
    outResV2Superseded: Boolean(outResV2 && outResV2.ok && outResV2.data && outResV2.data.action === "superseded"),
    reserveNoop: Boolean(reserveRes && reserveRes.ok && reserveRes.data && reserveRes.data.action === "noop"),
    afterNonInvasive: returnedText === afterReply && auxReturn === "aux summary ignored",
    rpSkipped: Boolean(rpOutRes && rpOutRes.skipped && rpOutRes.reason === "loci_disabled_skip"),
    diagBeforeUnload,
  }}));
}}

main().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            res = _run_node_json(node_script)
            self.assertEqual(res["registered"]["replacers"], ["beforeRequest", "afterRequest"])
            self.assertEqual(res["registered"]["removedReplacers"], ["beforeRequest", "afterRequest"])
            self.assertEqual(res["registered"]["listeners"], ["output"])
            self.assertEqual(res["registered"]["removedListeners"], ["output"])
            self.assertTrue(res["outResV1Ok"])
            self.assertTrue(res["outResBadQuarantined"])
            self.assertTrue(res["outResV2Superseded"])
            self.assertTrue(res["reserveNoop"])
            self.assertTrue(res["afterNonInvasive"])
            self.assertTrue(res["rpSkipped"])
            self.assertGreaterEqual(res["diagBeforeUnload"]["autoCommitCount"], 3)
            self.assertTrue(res["diagBeforeUnload"]["afterRequestRegistered"])

            # Verify Memory Palace ground truth:
            with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                # 1. Final rerolled turn (v2) is active; v1 was superseded cleanly (zero duplicate!)
                v2_rows = palace.recall(query="초차원최종확정", persona="angela", limit=5)
                v1_rows = palace.recall(query="1차 초안", persona="angela", limit=5)
                self.assertEqual(len(v2_rows), 1)
                self.assertEqual(v1_rows, [])

                # 2. Stale pending quarantine from failed intermediate reroll was auto-discarded
                svc = SyncLedgerService(palace)
                self.assertEqual(svc.pending_quarantine_count(), 0)

                # 3. `afterRequest` fallback saved the latest turn without any next-turn beforeRequest
                after_rows = palace.recall(query="애프터리퀘스트폴백", persona="angela", limit=5)
                self.assertEqual(len(after_rows), 1)

                # 4. Exact active drawer count in Angela's private scope is 2 (chat-auto-1 v2 + chat-after-only)
                active_cnt = palace.storage.conn.execute(
                    "SELECT COUNT(*) FROM drawers WHERE scope = 'persona:angela' AND status = 'active'"
                ).fetchone()[0]
                superseded_cnt = palace.storage.conn.execute(
                    "SELECT COUNT(*) FROM drawers WHERE scope = 'persona:angela' AND status = 'superseded'"
                ).fetchone()[0]
                self.assertEqual(active_cnt, 2)
                self.assertEqual(superseded_cnt, 1)

                # 5. `rp_only` never leaked into Angela's memory
                self.assertEqual(palace.recall(query="고블린 전투", persona="angela", limit=5), [])

            # 5. Live mood extracted from ChatOutputListenerArg snapshot!
            self.assertEqual(state.moods.get_mood("angela")["mood"], "gentle")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_slugify_id_preserves_hangul_persona_ids_matching_python(self) -> None:
        """Regression test: JS `slugifyId` must preserve Korean Hangul (`가-힣`) matching Python `slugify_persona_id`."""
        addon = RisuAiAddon()
        addon.sync(
            store=self.store,
            addon_cfg={"export_dir": str(self.export_dir), "hub_url": "http://127.0.0.1:8765"},
            db_path=self.db_path,
            legacy_json_path=self.root / "personas.json",
        )
        plugin_path = str(self.export_dir / "method_of_loci_hub.js")
        node_script = f"""
const mod = require({json.dumps(plugin_path)});
console.log(JSON.stringify({{
  korean: mod.slugifyId("샘플"),
  prefixedKorean: mod.slugifyId("persona:샘플"),
  mixed: mod.slugifyId("Sample_샘플-01"),
  ascii: mod.slugifyId("Angela"),
  empty: mod.slugifyId("   "),
}}));
"""
        out = _run_node_json(node_script)
        self.assertEqual(out["korean"], "샘플")
        self.assertEqual(out["prefixedKorean"], "샘플")
        self.assertEqual(out["mixed"], "sample_샘플-01")
        self.assertEqual(out["ascii"], "angela")
        self.assertEqual(out["empty"], "")


if __name__ == "__main__":
    unittest.main()
