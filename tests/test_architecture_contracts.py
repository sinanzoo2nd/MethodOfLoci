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
import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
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
        # 1. Every file in `loci/` MUST NOT statically import `addons` or `sidecars`
        loci_dir = ROOT_DIR / "loci"
        violations: List[str] = []
        for py_file in sorted(loci_dir.glob("*.py")):
            for mod in _collect_static_imports(py_file):
                top = mod.split(".", 1)[0]
                if top in ("addons", "sidecars"):
                    violations.append(f"{py_file.relative_to(ROOT_DIR)} -> {mod}")
        self.assertEqual(violations, [], f"Forbidden static imports in loci/: {violations}")

        # 2. Active Stage server modules (excluding deprecated telemetry shim) MUST NOT import `addons` or `telemetry`
        stage_dir = ROOT_DIR / "sidecars" / "loci_stage"
        stage_violations: List[str] = []
        for fname in ("server.py", "hub_router.py", "assets_resolver.py", "puppet_builder.py"):
            py_file = stage_dir / fname
            if not py_file.is_file():
                continue
            for mod in _collect_static_imports(py_file):
                if mod.split(".", 1)[0] == "addons" or mod.endswith(".telemetry") or mod == "telemetry":
                    stage_violations.append(f"{py_file.relative_to(ROOT_DIR)} -> {mod}")
        self.assertEqual(stage_violations, [], f"Forbidden static imports in loci_stage: {stage_violations}")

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
        self.assertEqual(custom_snap["runtime"]["antigravity_slot"]["slot_plugin"], "Fake-Slot")

    def test_architecture_doc_exists_and_follows_clean_markdown_rules(self) -> None:
        doc_path = ROOT_DIR / "docs" / "ARCHITECTURE.md"
        self.assertTrue(doc_path.is_file(), "docs/ARCHITECTURE.md must exist")
        text = doc_path.read_text(encoding="utf-8")
        for needle in ("TurnRunner", "StageHostProvider", "PocketRisu", "sync_ledger", "ooc_quarantine"):
            self.assertIn(needle, text)
        # Clean markdown hygiene: no bold `**` tokens and no numbered `# 1.` headings
        self.assertNotIn("**", text)
        self.assertIsNone(re.search(r"^#{1,6}\s+\d+\.", text, re.MULTILINE))


if __name__ == "__main__":
    unittest.main()
