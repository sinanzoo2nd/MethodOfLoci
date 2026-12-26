"""Phase 1 Architecture Boundary, Protocol Contract, and Characterization Tests.

Enforces the Method of Loci v4 Constitution (`docs/ARCHITECTURE.md`):
- Layer 1 (`loci/*`) and Stage server (`sidecars/loci_stage/server.py`) never statically import `addons/*`.
- `TurnRunner` and `StageHostProvider` Protocol contracts work identically with Antigravity and neutral/custom implementations.
- Council & Casual engines run end-to-end with an injected app-neutral `TurnRunner` (zero `agy` dependency).
- Persona Stage HTTP server runs cleanly in neutral mode via `NullStageHostProvider` (zero Antigravity dependency).
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import warnings
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from addons.antigravity import AgyTurnRunner, AntigravityStageHostProvider
from loci import (
    CasualSessionStore,
    CouncilStateStore,
    DEFAULT_ADDONS_DIR,
    NullStageHostProvider,
    PersonaMoodStore,
    PersonaStore,
    StageHostCapabilities,
    StageHostProvider,
    TurnExecutionError,
    TurnRunner,
    resolve_addon_stage_host,
    resolve_addon_turn_runner,
    resolve_council_participants,
    run_casual_async,
    run_council_async,
)
from sidecars.loci_stage.server import SidecarState, create_server


def _collect_static_imports(py_path: Path) -> List[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    mods: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                mods.append(node.module)
            elif node.level > 0 and node.module:
                mods.append("." * node.level + node.module)
    return mods


class _FakeTurnRunner:
    """Deterministic app-neutral TurnRunner for contract & characterization tests."""

    runner_id: str = "fake_neutral_runner"

    def __init__(self, *, mode: str = "council", fail_format_once_for: Optional[str] = None) -> None:
        self.mode = mode
        self.fail_format_once_for = fail_format_once_for
        self.calls: List[Dict[str, Any]] = []
        self._failed_once: set[str] = set()

    def resolve_executable(self) -> Optional[str]:
        return "fake-runner-bin"

    def discover_models(
        self,
        *,
        force: bool = False,
        timeout: float = 8.0,
        cache_path: Optional[Path | str] = None,
    ) -> Dict[str, Any]:
        return {
            "available": True,
            "source": "fake_runner",
            "tiers": ["inherit", "pro", "flash", "flash_lite"],
            "efforts": ["auto", "low", "medium", "high"],
            "base_models": [{"id": "fake-model", "label": "Fake Model", "family": "Other", "efforts": ["low", "high"]}],
            "exact_models": [{"id": "fake-model-low", "label": "Fake Model (Low)", "base_id": "fake-model", "effort": "low", "family": "Other"}],
        }

    async def run_turn_async(
        self,
        prompt: str,
        schema_path: Path,
        *,
        model: str = "inherit",
        effort: str = "auto",
        resume_id: Optional[str] = None,
        cwd: Optional[Path | str] = None,
        readonly: bool = True,
        timeout_seconds: int = 120,
        persona_label: str = "",
        max_retries: int = 1,
        retry_backoff_sec: float = 2.0,
        on_retry: Optional[Callable[[int, str], None]] = None,
    ) -> Dict[str, Any]:
        call_idx = len(self.calls) + 1
        self.calls.append(
            {
                "idx": call_idx,
                "persona_label": persona_label,
                "model": model,
                "effort": effort,
                "resume_id": resume_id,
                "schema": schema_path.name,
                "prompt": prompt,
            }
        )
        pid = persona_label.split(":", 1)[0] or f"p{call_idx}"
        cid = resume_id or f"fake-conv-{pid}"

        if self.fail_format_once_for and pid == self.fail_format_once_for and pid not in self._failed_once:
            self._failed_once.add(pid)
            raise TurnExecutionError(
                "simulated format error",
                category="format_error",
                retryable=False,
                raw_output="짧은 평문 폴백 응답입니다.",
            )

        if schema_path.name == "casual_turn.json":
            if pid == "beta":
                structured = {
                    "speak": False,
                    "speech": "",
                    "mood": "smug",
                    "reply_to": "user",
                    "escalate": False,
                }
            else:
                structured = {
                    "speak": True,
                    "speech": f"{pid}의 짧은 티타임 대사입니다.",
                    "mood": "happy_closed",
                    "reply_to": "user",
                    "escalate": False,
                }
        elif schema_path.name == "consensus.json":
            structured = {
                "summary": "프로토콜 기반 중립 러너 합의안",
                "consensus_points": ["단방향 계층 유지"],
                "open_tradeoffs": [],
                "recommended_next_steps": ["Phase 2 착수"],
            }
        elif schema_path.name == "round2.json":
            structured = {
                "shift": "refine",
                "speech": f"{pid}의 2라운드 보완 발언입니다.",
                "mood": "serious",
                "agreements": ["프로토콜 조합 동의"],
                "rebuttals": [],
            }
        else:
            structured = {
                "stance": f"{pid} 핵심 입장",
                "speech": f"{pid}의 1라운드 발제입니다.",
                "mood": "smug",
                "key_points": ["경계 분리"],
                "questions_or_risks": [],
            }

        return {
            "conversation_id": cid,
            "structured_output": structured,
            "response": json.dumps(structured, ensure_ascii=False),
            "usage": {"input_tokens": 50, "output_tokens": 20},
            "duration_seconds": 0.01,
        }


class _FakeStageHostProvider:
    """Custom StageHostProvider verifying capability-driven Stage behavior."""

    host_id: str = "fake_host"
    capabilities: StageHostCapabilities = StageHostCapabilities(
        telemetry=True,
        quota=True,
        conversations=True,
        slot_status=True,
        host_preload=True,
    )

    def scan_telemetry(self, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        return {
            "available": True,
            "conversation_id": conversation_id or "fake-conv-1",
            "source_file": None,
            "privacy_mode": "metadata_only_zero_reasoning",
            "model": "fake-model-1",
            "model_label": "Fake Model 1",
            "activity": "idle",
            "context": {"tokens": 1200, "window": 100000, "compaction_threshold": 80000, "used_pct": 1.2, "compaction_pct": 1.5, "checkpoint_count": 0, "last_checkpoint_step": 0, "last_checkpoint_at": ""},
            "kv_cache": {"last_input": 1000, "last_cache_read": 200, "last_output": 50, "last_hit_pct": 16.7, "total_input": 1000, "total_cache_read": 200, "total_output": 50, "total_hit_pct": 16.7},
            "progress": {"turns": 1, "steps": 2, "last_step_type": "PLANNER_RESPONSE", "last_step_status": "DONE", "last_tool": "", "pending_tools": 0, "last_event_at": ""},
        }

    def fetch_quota(self, *, force: bool = False) -> Dict[str, Any]:
        return {
            "available": True,
            "status": "ok",
            "reason": "",
            "tier": "Fake Tier",
            "buckets": [{"family": "Fake", "remaining_pct": 99.0}],
            "models": ["fake-model-1"],
        }

    def conversations_available(self) -> bool:
        return True

    def list_conversations(self, *, page_size: int = 40, include_archived: bool = False) -> Dict[str, Any]:
        return {
            "available": True,
            "reason": "",
            "conversations": [{"id": "fake-conv-1", "title": "Fake Chat", "project_id": "proj-1"}],
            "projects": ["proj-1"],
            "project_items": [{"id": "proj-1", "sample_title": "Fake Chat", "conversation_count": 1}],
        }

    def create_conversation(
        self,
        *,
        title: str = "",
        prompt: str = "",
        model: str = "pro",
        project_id: str = "",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return {
            "id": "fake-conv-created",
            "title": title or "New Fake Chat",
            "project_id": project_id,
            "run_state": "RUN_STATE_IDLE",
        }

    def inspect_slot_status(self) -> Dict[str, Any]:
        return {
            "configured": True,
            "synced": True,
            "active_persona": "alpha",
            "detected_persona": "alpha",
            "slot_plugin": "Fake-Slot",
            "mtime_ns": 12345,
        }

    def load_preload_js(self) -> Optional[str]:
        return "// fake-host-preload-marker\n"


class TestArchitectureContracts(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        self.empty_addons_dir = self.root / "empty_addons"
        self.empty_addons_dir.mkdir(parents=True, exist_ok=True)

        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        self.store.save_persona(
            persona_id="alpha",
            display_name="알파",
            specialty="아키텍처",
            prompt="# Role: Alpha",
        )
        self.store.save_persona(
            persona_id="beta",
            display_name="베타",
            specialty="검증",
            prompt="# Role: Beta",
        )
        self.store.save_persona(
            persona_id="gamma",
            display_name="감마",
            specialty="리서치",
            prompt="# Role: Gamma",
        )
        self.store.set_default_persona("alpha")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_core_and_stage_server_have_zero_static_addon_imports(self) -> None:
        # v5.0.0: zero allowlisted legacy addon imports anywhere in Layer 1 or Layer 2.
        legacy_addon_import_allowlist: set[str] = set()

        # 1. Every file in `loci/` MUST NOT statically import `addons` or `sidecars`
        loci_dir = ROOT_DIR / "loci"
        violations: List[str] = []
        for py_file in sorted(loci_dir.glob("*.py")):
            for mod in _collect_static_imports(py_file):
                top = mod.split(".", 1)[0]
                if top in ("addons", "sidecars"):
                    violations.append(f"{py_file.relative_to(ROOT_DIR)} -> {mod}")
        self.assertEqual(violations, [], f"Forbidden static imports in loci/: {violations}")

        # 2. Layer 2 (`sidecars/loci_stage/`, `adapters/`, `workflows/`) MUST NOT statically import `addons`
        #    (except entries explicitly pinned in legacy_addon_import_allowlist).
        layer2_violations: List[str] = []
        scan_dirs = (
            ROOT_DIR / "sidecars" / "loci_stage",
            ROOT_DIR / "adapters",
            ROOT_DIR / "workflows",
        )
        for scan_dir in scan_dirs:
            if not scan_dir.is_dir():
                continue
            for py_file in sorted(scan_dir.glob("*.py")):
                rel = py_file.relative_to(ROOT_DIR).as_posix()
                if rel in legacy_addon_import_allowlist:
                    continue
                for mod in _collect_static_imports(py_file):
                    top = mod.split(".", 1)[0]
                    if top == "addons" or mod.endswith(".telemetry") or mod == "telemetry":
                        layer2_violations.append(f"{rel} -> {mod}")
        self.assertEqual(layer2_violations, [], f"Forbidden static addon imports in Layer 2: {layer2_violations}")

    def test_v500_legacy_deprecations_removed_and_neutral_contracts_hold(self) -> None:
        # 1. Deprecated v4.x shim files MUST be removed in v5.0.0
        self.assertFalse((ROOT_DIR / "addons" / "risuai" / "card_exporter.py").exists())
        self.assertFalse((ROOT_DIR / "sidecars" / "loci_stage" / "telemetry.py").exists())

        # 2. Stage snapshot & switch emit neutral `host_slot` only (`antigravity_slot` removed)
        fake_host = _FakeStageHostProvider()
        st = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            auth_token="golden-tok",
            host_provider=fake_host,
        )
        snap = st.build_snapshot()
        self.assertIn("host_slot", snap["runtime"])
        self.assertNotIn("antigravity_slot", snap["runtime"])
        self.assertEqual(snap["runtime"]["host_slot"]["slot_plugin"], "Fake-Slot")
        sw = st.switch_persona("beta")
        self.assertIn("host_slot", sw)
        self.assertNotIn("antigravity_slot", sw)
        self.assertEqual(sw["switched_to"], "beta")

        # 3. CasualSessionStore uses neutral `session_ids` exclusively (`agy_conv_ids` ignored/removed)
        from loci.council import _casual_persona_signature

        participants = resolve_council_participants(self.store, requested=["alpha", "beta"])
        alpha_p = next(p for p in participants if p["id"] == "alpha")
        sig = _casual_persona_signature(alpha_p, participants)
        sess_path = self.root / "data" / "v5_casual_sessions.json"
        sess_path.parent.mkdir(parents=True, exist_ok=True)
        sess_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "conversations": {
                        "conv-neutral": {
                            "turn_index": 2,
                            "last_spoken_at": {"alpha": 2},
                            "session_ids": {
                                "alpha": {
                                    "conversation_id": "neutral-cid-123",
                                    "sig": sig,
                                    "turns": 1,
                                    "updated_at": 1000.0,
                                }
                            },
                            "recent_transcript": [],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        cstore = CasualSessionStore(sess_path)
        reused = cstore.resolve_resume_id("conv-neutral", alpha_p, participants, now=1010.0)
        self.assertEqual(reused, "neutral-cid-123")
        self.assertNotIn("agy_conv_ids", cstore.get_session("conv-neutral"))

    def test_turn_runner_protocol_contract_and_custom_injection(self) -> None:
        # Protocol runtime conformance for both concrete Antigravity runner and neutral fake runner
        agy_runner = AgyTurnRunner()
        fake_runner = _FakeTurnRunner(fail_format_once_for="gamma")
        self.assertIsInstance(agy_runner, TurnRunner)
        self.assertIsInstance(fake_runner, TurnRunner)

        discovered = resolve_addon_turn_runner(DEFAULT_ADDONS_DIR, preferred_id="antigravity")
        self.assertIsNotNone(discovered)
        self.assertIsInstance(discovered, TurnRunner)
        self.assertEqual(discovered.runner_id, "antigravity_agy")

        # 1. Council 2R + consensus using app-neutral TurnRunner (zero agy binary involved)
        participants = resolve_council_participants(self.store, requested=["alpha", "beta"])
        mood_store = PersonaMoodStore(self.root / "data" / "mood.json", personas_dir=self.personas_dir)
        council_store = CouncilStateStore(self.root / "data" / "council_state.json")

        res_council = asyncio.run(
            run_council_async(
                topic="프로토콜 계약 검증",
                participants=participants,
                chair_id="alpha",
                mood_store=mood_store,
                council_store=council_store,
                rounds=2,
                turn_runner=fake_runner,
                replays_dir=self.root / "data" / "replays",
            )
        )
        self.assertTrue(res_council["ok"])
        self.assertEqual(res_council["backend"], "fake_neutral_runner")
        self.assertEqual(len(res_council["rounds"]), 2)
        self.assertEqual(res_council["consensus"]["summary"], "프로토콜 기반 중립 러너 합의안")
        # Round 2 must reuse conversation_ids established in Round 1
        r2_calls = [c for c in fake_runner.calls if c["schema"] == "round2.json"]
        self.assertEqual(len(r2_calls), 2)
        self.assertTrue(all(c["resume_id"] for c in r2_calls))

        # 2. Casual tea-time 2 consecutive turns: session reuse + selective silence + format fallback
        casual_participants = resolve_council_participants(self.store, requested=["alpha", "beta", "gamma"])
        session_store = CasualSessionStore(self.root / "data" / "casual_sessions.json")
        fake_casual = _FakeTurnRunner(mode="casual", fail_format_once_for="gamma")

        res_t1 = asyncio.run(
            run_casual_async(
                topic="첫 번째 티타임 주제",
                participants=casual_participants,
                chair_id="alpha",
                mood_store=mood_store,
                council_store=council_store,
                session_store=session_store,
                conversation_key="contract-conv",
                rounds=1,
                max_speakers=3,
                turn_runner=fake_casual,
                replays_dir=self.root / "data" / "replays",
            )
        )
        self.assertTrue(res_t1["ok"])
        self.assertEqual(res_t1["backend"], "fake_neutral_runner")
        # beta passed silently, gamma recovered from format_error via plain-text fallback
        t1_by_id = {e["member"]["id"]: e["result"] for e in res_t1["rounds"][0]["entries"]}
        self.assertEqual(t1_by_id["beta"]["_state"], "passed")
        self.assertTrue(t1_by_id["gamma"]["speak"])
        self.assertIn("평문 폴백", t1_by_id["gamma"]["speech"])

        # Turn 2 must reuse persisted runner session for alpha & beta
        res_t2 = asyncio.run(
            run_casual_async(
                topic="두 번째 티타임 주제",
                participants=casual_participants,
                chair_id="alpha",
                mood_store=mood_store,
                council_store=council_store,
                session_store=session_store,
                conversation_key="contract-conv",
                rounds=1,
                max_speakers=3,
                turn_runner=fake_casual,
                replays_dir=self.root / "data" / "replays",
            )
        )
        self.assertTrue(res_t2["ok"])
        self.assertGreaterEqual(res_t2["metrics"]["resumed_count"], 2)

    def test_stage_host_provider_protocol_and_neutral_stage_server(self) -> None:
        null_host = NullStageHostProvider()
        fake_host = _FakeStageHostProvider()
        agy_host = AntigravityStageHostProvider(app_data_dir=self.root / "unused_app_data")

        self.assertIsInstance(null_host, StageHostProvider)
        self.assertIsInstance(fake_host, StageHostProvider)
        self.assertIsInstance(agy_host, StageHostProvider)

        discovered = resolve_addon_stage_host(
            DEFAULT_ADDONS_DIR,
            preferred_id="antigravity",
            app_data_dir=self.root / "unused_app_data",
        )
        self.assertIsNotNone(discovered)
        self.assertIsInstance(discovered, StageHostProvider)
        self.assertEqual(discovered.host_id, "antigravity")

        # 1. Neutral Stage server (zero Antigravity host dependency)
        neutral_state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            auth_token="neutral-tok",
            host_provider=null_host,
        )
        srv, _ = create_server(host="127.0.0.1", port=0, state=neutral_state)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/api/snapshot", timeout=3) as r:
                snap = json.loads(r.read().decode("utf-8"))
            self.assertEqual(snap["runtime"]["host_id"], "neutral")
            self.assertFalse(any(snap["runtime"]["host_capabilities"].values()))
            self.assertFalse(snap["telemetry"]["available"])
            self.assertEqual(snap["telemetry"]["privacy_mode"], "metadata_only_zero_reasoning")
            self.assertEqual(snap["quota"]["status"], "fail_closed")
            self.assertFalse(snap["runtime"]["conversations_available"])

            with urllib.request.urlopen(f"{base}/preload.js", timeout=3) as r:
                preload = r.read().decode("utf-8")
            self.assertIn("Standalone fallback stub", preload)

            with urllib.request.urlopen(f"{base}/api/conversations", timeout=3) as r:
                convs = json.loads(r.read().decode("utf-8"))
            self.assertFalse(convs["available"])
            self.assertEqual(convs["reason"], "host_unavailable")

            # Conversation creation fails closed with 503
            req_create = urllib.request.Request(
                f"{base}/api/conversations/create",
                data=json.dumps({"title": "test"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "X-Sidecar-Token": "neutral-tok"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_create, timeout=3)
            self.assertEqual(ctx.exception.code, 503)
            ctx.exception.close()

            # Core persona switch still succeeds cleanly in neutral mode
            req_sw = urllib.request.Request(
                f"{base}/api/switch",
                data=json.dumps({"persona_id": "beta"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "X-Sidecar-Token": "neutral-tok"},
            )
            with urllib.request.urlopen(req_sw, timeout=3) as r:
                sw_res = json.loads(r.read().decode("utf-8"))
            self.assertEqual(sw_res["switched_to"], "beta")
        finally:
            srv.shutdown()
            srv.server_close()

        # 2. Custom StageHostProvider injection propagates all capabilities cleanly
        custom_state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            auth_token="fake-tok",
            host_provider=fake_host,
        )
        self.assertIn("fake-host-preload-marker", custom_state.get_preload_js())
        custom_snap = custom_state.build_snapshot()
        self.assertEqual(custom_snap["runtime"]["host_id"], "fake_host")
        self.assertTrue(all(custom_snap["runtime"]["host_capabilities"].values()))
        self.assertTrue(custom_snap["telemetry"]["available"])
        self.assertEqual(custom_snap["quota"]["tier"], "Fake Tier")
        self.assertEqual(custom_snap["runtime"]["host_slot"]["slot_plugin"], "Fake-Slot")

    def test_phase1_neutral_source_app_and_mcp_session_attribution(self) -> None:
        from adapters.mcp_server import LociMCPServer, normalize_mcp_source_app
        from loci import MemoryPalace

        # 1. Normalization & generic SDK filter matrix
        self.assertEqual(normalize_mcp_source_app("Antigravity IDE 2.1.0"), "antigravity")
        self.assertEqual(normalize_mcp_source_app("agy-cli/0.4.2"), "antigravity")
        self.assertEqual(normalize_mcp_source_app("Claude Desktop v1.3.0"), "claude-desktop")
        self.assertEqual(normalize_mcp_source_app("claude-code@2.0.1"), "claude-code")
        self.assertEqual(normalize_mcp_source_app("Cursor 0.48.2"), "cursor")
        self.assertEqual(normalize_mcp_source_app("CustomApp/3.2"), "customapp")
        for generic in ("", "python-sdk", "fastmcp", "mcp-client", "modelcontextprotocol", "SDK/1.0.0"):
            self.assertEqual(normalize_mcp_source_app(generic), "", f"generic name must be ignored: {generic}")

        # 2. Layer 1 MemoryPalace defaults to 'unknown' and preserves pre-existing 'antigravity' rows
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            legacy = palace.remember(
                persona="alpha",
                title="과거 Antigravity 기록",
                body="소급 수정 금지 테스트",
                source_app="antigravity",
            )
            neutral = palace.remember(
                persona="alpha",
                title="중립 기본 기록",
                body="source_app 미지정 시 unknown",
            )
            self.assertEqual(palace.get_drawer(legacy["id"], persona="alpha")["source_app"], "antigravity")
            self.assertEqual(palace.get_drawer(neutral["id"], persona="alpha")["source_app"], "unknown")
            # supersede without explicit source_app preserves old row's source_app
            sup = palace.supersede(old_id=legacy["id"], persona="alpha", body="갱신 본문")
            self.assertEqual(palace.get_drawer(sup["new_id"], persona="alpha")["source_app"], "antigravity")

        # 3. MCP 4-tier precedence: CLI > LOCI_SOURCE_APP > clientInfo.name > unknown
        # 3a. No CLI, no env, generic SDK clientInfo -> 'unknown'
        srv_default = LociMCPServer(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            env={},
        )
        try:
            srv_default.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "python-sdk/1.2.0"}}}
            )
            self.assertEqual(srv_default.effective_source_app, "unknown")
            self.assertEqual(srv_default.source_app_via, "default")
            txt, err = srv_default.call_tool("loci_remember", {"persona": "alpha", "title": "MCP 기본 출처", "body": "테스트"})
            self.assertFalse(err, txt)
        finally:
            srv_default.close()

        # 3b. clientInfo.name -> 'cursor', and isolated from a sibling session ('claude-desktop')
        srv_cursor = LociMCPServer(db_path=self.db_path, personas_dir=self.personas_dir, env={})
        srv_claude = LociMCPServer(db_path=self.db_path, personas_dir=self.personas_dir, env={})
        try:
            srv_cursor.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "Cursor 0.49.1"}}}
            )
            srv_claude.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "Claude Desktop 1.0.0"}}}
            )
            self.assertEqual(srv_cursor.effective_source_app, "cursor")
            self.assertEqual(srv_claude.effective_source_app, "claude-desktop")
            # Verify multi-session isolation on a shared server via explicit session_ctx
            ctx_a: Dict[str, str] = {}
            ctx_b: Dict[str, str] = {}
            srv_cursor.handle_request(
                {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"clientInfo": {"name": "Codex 1.0"}}},
                session_ctx=ctx_a,
            )
            srv_cursor.handle_request(
                {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"clientInfo": {"name": "Windsurf 2.0"}}},
                session_ctx=ctx_b,
            )
            self.assertEqual(srv_cursor.resolve_effective_source_app(ctx_a), ("codex", "client_info"))
            self.assertEqual(srv_cursor.resolve_effective_source_app(ctx_b), ("windsurf", "client_info"))
            self.assertEqual(srv_cursor.effective_source_app, "cursor")

            srv_cursor.call_tool("loci_remember", {"persona": "alpha", "title": "Cursor 출처 기억", "body": "커서에서 저장"})
        finally:
            srv_cursor.close()
            srv_claude.close()

        # 3c. LOCI_SOURCE_APP beats clientInfo.name; CLI --source-app beats LOCI_SOURCE_APP
        srv_env = LociMCPServer(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            env={"LOCI_SOURCE_APP": "Antigravity"},
        )
        srv_cli = LociMCPServer(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            source_app="my-custom-cli",
            env={"LOCI_SOURCE_APP": "Antigravity"},
        )
        try:
            srv_env.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "Cursor 1.0"}}}
            )
            srv_cli.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "Cursor 1.0"}}}
            )
            self.assertEqual(srv_env.effective_source_app, "antigravity")
            self.assertEqual(srv_env.source_app_via, "env")
            self.assertEqual(srv_cli.effective_source_app, "my-custom-cli")
            self.assertEqual(srv_cli.source_app_via, "cli")
        finally:
            srv_env.close()
            srv_cli.close()

        # Confirm persisted DB rows have exact expected source_app values
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            rows = palace.storage.conn.execute(
                "SELECT title, source_app FROM drawers WHERE status = 'active'"
            ).fetchall()
            by_title = {r["title"]: r["source_app"] for r in rows}
            self.assertEqual(by_title["MCP 기본 출처"], "unknown")
            self.assertEqual(by_title["Cursor 출처 기억"], "cursor")
            self.assertEqual(by_title["과거 Antigravity 기록"], "antigravity")

    def test_phase2_stage_host_neutrality_and_option_b_env_precedence(self) -> None:
        from sidecars.loci_stage.server import resolve_stage_runtime_config

        # 1. Layer 2 Stage server must not contain any hardcoded ANTIGRAVITY_SIDECAR_* env parsing
        server_src = (ROOT_DIR / "sidecars" / "loci_stage" / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("ANTIGRAVITY_SIDECAR_", server_src)
        self.assertNotIn("_inspect_antigravity_slot", server_src)

        agy_host = AntigravityStageHostProvider(app_data_dir=self.root / "unused_app_data")

        # 2. Option B matrix: CLI > host runtime env > neutral LOCI_STAGE_* > default
        # 2a. Empty env -> defaults
        c_def = resolve_stage_runtime_config({}, host_runtime=agy_host.resolve_runtime_env({}))
        self.assertEqual(c_def["port"], 8765)
        self.assertEqual(c_def["port_source"], "default")
        self.assertEqual(c_def["auth_token"], "")
        self.assertEqual(c_def["token_source"], "default")

        # 2b. Neutral env only (standalone / third-party host)
        env_neutral = {"LOCI_STAGE_PORT": "9123", "LOCI_STAGE_UI_TOKEN": "neutral_secret_12345"}
        c_neu = resolve_stage_runtime_config(env_neutral, host_runtime=agy_host.resolve_runtime_env(env_neutral))
        self.assertEqual(c_neu["port"], 9123)
        self.assertEqual(c_neu["port_source"], "env:LOCI_STAGE_PORT")
        self.assertEqual(c_neu["auth_token"], "neutral_secret_12345")
        self.assertEqual(c_neu["token_source"], "env:LOCI_STAGE_UI_TOKEN")
        self.assertFalse(c_neu["host_session"])
        self.assertEqual(c_neu["warnings"], [])

        # 2c. Conflict: host runtime env beats global LOCI_STAGE_* with masked warning
        env_conflict = {
            "ANTIGRAVITY_SIDECAR_WEB_PORT": "53210",
            "ANTIGRAVITY_SIDECAR_AUTH_TOKEN": "host_secret_token_9999",
            "LOCI_STAGE_PORT": "8765",
            "LOCI_STAGE_UI_TOKEN": "neutral_secret_token_1111",
        }
        c_con = resolve_stage_runtime_config(env_conflict, host_runtime=agy_host.resolve_runtime_env(env_conflict))
        self.assertEqual(c_con["port"], 53210)
        self.assertEqual(c_con["port_source"], "host:ANTIGRAVITY_SIDECAR_WEB_PORT")
        self.assertEqual(c_con["auth_token"], "host_secret_token_9999")
        self.assertEqual(c_con["token_source"], "host:ANTIGRAVITY_SIDECAR_AUTH_TOKEN")
        self.assertTrue(c_con["host_session"])
        joined_warn = "\n".join(c_con["warnings"])
        self.assertIn("port conflict", joined_warn)
        self.assertIn("token conflict", joined_warn)
        self.assertNotIn("host_secret_token_9999", joined_warn)
        self.assertNotIn("neutral_secret_token_1111", joined_warn)

        # 2d. Split-brain guard: host injects port only -> global LOCI_STAGE_UI_TOKEN MUST NOT mix in
        env_split = {
            "ANTIGRAVITY_SIDECAR_WEB_PORT": "54321",
            "LOCI_STAGE_UI_TOKEN": "stray_global_token_7777",
        }
        c_split = resolve_stage_runtime_config(env_split, host_runtime=agy_host.resolve_runtime_env(env_split))
        self.assertEqual(c_split["port"], 54321)
        self.assertEqual(c_split["auth_token"], "")
        self.assertEqual(c_split["token_source"], "host:empty")
        self.assertTrue(any("split-brain" in w for w in c_split["warnings"]))

        # 2e. Explicit CLI overrides everything; invalid ports / empty strings degrade safely
        c_cli = resolve_stage_runtime_config(
            env_conflict,
            cli_port=9999,
            cli_token="explicit_cli_tok",
            host_runtime=agy_host.resolve_runtime_env(env_conflict),
        )
        self.assertEqual(c_cli["port"], 9999)
        self.assertEqual(c_cli["port_source"], "cli")
        self.assertEqual(c_cli["auth_token"], "explicit_cli_tok")
        self.assertEqual(c_cli["token_source"], "cli")

        env_bad = {"ANTIGRAVITY_SIDECAR_WEB_PORT": "abc", "LOCI_STAGE_PORT": "0"}
        c_bad = resolve_stage_runtime_config(env_bad, host_runtime=agy_host.resolve_runtime_env(env_bad))
        self.assertEqual(c_bad["port"], 8765)
        self.assertGreaterEqual(len(c_bad["warnings"]), 2)

        # 3. SidecarState emits neutral `host_slot` only, LOCI_STAGE_HOST=neutral, and /api/health
        st_neutral = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=DEFAULT_ADDONS_DIR,
            env={"LOCI_STAGE_HOST": "neutral", "LOCI_STAGE_PORT": "9222", "LOCI_STAGE_UI_TOKEN": "tok-neu"},
        )
        self.assertEqual(st_neutral.host_provider.host_id, "neutral")
        self.assertEqual(st_neutral.resolved_port, 9222)
        self.assertEqual(st_neutral.auth_token, "tok-neu")
        snap = st_neutral.build_snapshot()
        self.assertIn("host_slot", snap["runtime"])
        self.assertNotIn("antigravity_slot", snap["runtime"])
        self.assertEqual(snap["runtime"]["host_display_name"], "Standalone")
        self.assertEqual(snap["runtime"]["host_web_url"], "")
        self.assertEqual(snap["runtime"]["config_sources"]["port_source"], "env:LOCI_STAGE_PORT")

        srv, _ = create_server(host="127.0.0.1", port=0, state=st_neutral)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3) as r:
                health = json.loads(r.read().decode("utf-8"))
            self.assertTrue(health["ok"])
            self.assertEqual(health["host_id"], "neutral")
            self.assertEqual(health["port_source"], "env:LOCI_STAGE_PORT")
            self.assertEqual(health["token_source"], "env:LOCI_STAGE_UI_TOKEN")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_phase2_council_runner_neutrality_session_dual_keys_and_cache_migration(self) -> None:
        from loci import load_cached_model_catalog, resolve_model_catalog_cache_path

        # 1. Negative test: custom TurnRunner prompts must NEVER contain "agy CLI"
        participants = resolve_council_participants(self.store, requested=["alpha", "beta"])
        mood_store = PersonaMoodStore(self.root / "data" / "mood_p2.json", personas_dir=self.personas_dir)
        council_store = CouncilStateStore(self.root / "data" / "council_p2.json")
        sess_store = CasualSessionStore(self.root / "data" / "casual_p2.json")

        fake_council = _FakeTurnRunner(mode="council")
        asyncio.run(
            run_council_async(
                topic="중립 러너 프롬프트 부정 테스트",
                participants=participants,
                chair_id="alpha",
                mood_store=mood_store,
                council_store=council_store,
                rounds=2,
                turn_runner=fake_council,
                replays_dir=self.root / "data" / "replays_p2",
            )
        )
        self.assertTrue(fake_council.calls)
        for call in fake_council.calls:
            self.assertNotIn("agy CLI", call["prompt"])

        fake_casual = _FakeTurnRunner(mode="casual")
        asyncio.run(
            run_casual_async(
                topic="중립 러너 티타임 테스트",
                participants=participants,
                chair_id="alpha",
                mood_store=mood_store,
                council_store=council_store,
                session_store=sess_store,
                conversation_key="dual-key-conv",
                rounds=1,
                turn_runner=fake_casual,
                replays_dir=self.root / "data" / "replays_p2",
            )
        )
        self.assertTrue(fake_casual.calls)
        for call in fake_casual.calls:
            self.assertNotIn("agy CLI", call["prompt"])

        # 2. CasualSessionStore writes neutral `session_ids` only (`agy_conv_ids` removed in v5.0.0)
        raw_sess = json.loads((self.root / "data" / "casual_p2.json").read_text(encoding="utf-8"))
        conv_entry = raw_sess["conversations"]["dual-key-conv"]
        self.assertIn("session_ids", conv_entry)
        self.assertNotIn("agy_conv_ids", conv_entry)
        self.assertIn("alpha", conv_entry["session_ids"])

        # 3. Per-backend model catalog cache isolation + 3-case legacy migration matrix
        cache_data_dir = self.root / "cache_test_data"
        cache_data_dir.mkdir(parents=True, exist_ok=True)
        legacy_file = cache_data_dir / ".agy_models_cache.json"
        ns_agy = resolve_model_catalog_cache_path("antigravity_agy", data_dir=cache_data_dir)
        ns_other = resolve_model_catalog_cache_path("custom_runner", data_dir=cache_data_dir)
        self.assertNotEqual(ns_agy, ns_other)

        # 3a. Legacy-only environment -> falls back cleanly for antigravity/default, NOT for custom_runner
        legacy_file.write_text(
            json.dumps({"available": True, "exact_models": [{"id": "legacy-m1", "label": "Legacy M1"}]}),
            encoding="utf-8",
        )
        cat_leg = load_cached_model_catalog(runner_id="antigravity_agy", data_dir=cache_data_dir)
        self.assertIsNotNone(cat_leg)
        self.assertEqual(cat_leg["exact_models"][0]["id"], "legacy-m1")
        self.assertIsNone(load_cached_model_catalog(runner_id="custom_runner", data_dir=cache_data_dir))

        # 3b. Both exist -> namespaced cache takes precedence over legacy file
        ns_agy.parent.mkdir(parents=True, exist_ok=True)
        ns_agy.write_text(
            json.dumps({"available": True, "exact_models": [{"id": "ns-m2", "label": "NS M2"}]}),
            encoding="utf-8",
        )
        cat_ns = load_cached_model_catalog(runner_id="antigravity_agy", data_dir=cache_data_dir)
        self.assertEqual(cat_ns["exact_models"][0]["id"], "ns-m2")

        # 3c. Corrupted namespaced JSON -> safely degrades to valid legacy file without crashing
        ns_agy.write_text("{corrupt json", encoding="utf-8")
        cat_fallback = load_cached_model_catalog(runner_id="antigravity_agy", data_dir=cache_data_dir)
        self.assertIsNotNone(cat_fallback)
        self.assertEqual(cat_fallback["exact_models"][0]["id"], "legacy-m1")

        # 3d. Corrupted legacy file as well -> returns None cleanly
        legacy_file.write_text("not json at all", encoding="utf-8")
        self.assertIsNone(load_cached_model_catalog(runner_id="antigravity_agy", data_dir=cache_data_dir))

        # 4. Stage Web UI neutrality & capability-driven rendering contract
        html_src = (ROOT_DIR / "sidecars" / "loci_stage" / "web" / "index.html").read_text(encoding="utf-8")
        js_src = (ROOT_DIR / "sidecars" / "loci_stage" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("Antigravity", html_src)
        self.assertNotIn("ANTIGRAVITY", html_src)
        self.assertIn("host_capabilities", js_src)
        self.assertIn("host_slot", js_src)
        self.assertNotIn("antigravity_slot", js_src)

    def test_architecture_doc_exists_and_follows_clean_markdown_rules(self) -> None:
        doc_path = ROOT_DIR / "docs" / "ARCHITECTURE.md"
        self.assertTrue(doc_path.is_file(), "docs/ARCHITECTURE.md must exist")
        text = doc_path.read_text(encoding="utf-8")
        for needle in (
            "TurnRunner",
            "StageHostProvider",
            "PocketRisu",
            "sync_ledger",
            "ooc_quarantine",
            "addons/dune_ai",
            "v5.0.0",
            "LOCI_STAGE",
            "unknown",
        ):
            self.assertIn(needle, text)
        # Clean markdown hygiene: no bold `**` tokens and no numbered `# 1.` headings
        self.assertNotIn("**", text)
        self.assertIsNone(re.search(r"^#{1,6}\s+\d+\.", text, re.MULTILINE))

    def test_official_addons_have_readme_and_root_links(self) -> None:
        gitignore_text = (ROOT_DIR / ".gitignore").read_text(encoding="utf-8")
        official_ids = sorted(
            set(re.findall(r"^!addons/([A-Za-z0-9_-]+)/$", gitignore_text, re.MULTILINE))
        )
        self.assertTrue(len(official_ids) >= 3, f"Expected official addons in .gitignore, got {official_ids}")

        root_readme = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
        for aid in official_ids:
            addon_readme = ROOT_DIR / "addons" / aid / "README.md"
            self.assertTrue(
                addon_readme.is_file(),
                f"Official addon 'addons/{aid}/' must include README.md",
            )
            content = addon_readme.read_text(encoding="utf-8").strip()
            self.assertGreaterEqual(
                len(content),
                200,
                f"Official addon README is unexpectedly short: {addon_readme}",
            )
            rel_link = f"addons/{aid}/README.md"
            self.assertIn(
                f"]({rel_link})",
                root_readme,
                f"Root README.md must visibly link to '{rel_link}'",
            )


if __name__ == "__main__":
    unittest.main()
