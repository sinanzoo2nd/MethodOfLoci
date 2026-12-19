"""Tests for Persona Council core engine, skill bundling, and 3-round workflow execution."""

from __future__ import annotations

import ast
import asyncio
import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from addons.antigravity import AntigravityAddon, COUNCIL_SKILL_NAME
from loci import (
    CouncilStateStore,
    PersonaMoodStore,
    PersonaStore,
    build_agy_model_flags,
    build_consensus_prompt,
    build_round1_turn_prompt,
    build_round2_turn_prompt,
    build_round3_turn_prompt,
    build_standing_prompt,
    format_council_report,
    load_cached_model_catalog,
    parse_agy_json_output,
    parse_agy_models_output,
    requires_agy_backend,
    resolve_chair_id,
    resolve_council_participants,
    run_agy_council_async,
    safe_sync_persona_mood,
)


class TestPersonaCouncil(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized(bootstrap_example=False)

        self.store.save_persona(
            persona_id="angela",
            display_name="안젤라",
            aliases=["angela", "안젤라", "메이드"],
            specialty="아키텍처·구현·성능·리뷰",
            council_model="pro",
            prompt="# 역할: 안젤라\n고오급 AI 메이드 존댓말.",
        )
        self.store.save_persona(
            persona_id="helena",
            display_name="헬레나",
            aliases=["helena", "헬레나"],
            specialty="리서치·최신 스펙·대안·에지 케이스",
            council_model="flash",
            prompt="# 역할: 헬레나\n초천재 미소녀 반말 톤.",
        )
        self.store.save_persona(
            persona_id="cattleya",
            display_name="카틀레아",
            aliases=["cattleya", "카틀레아"],
            specialty="QA·테스트·재현 검증·UX",
            council_model="inherit",
            prompt="# 역할: 카틀레아\n다정한 해요체.",
        )
        self.store.set_default_persona("angela")

        # Register custom puppet expression for helena to verify discovery
        hpuppet = self.personas_dir / "helena" / "puppet"
        hpuppet.mkdir(parents=True, exist_ok=True)
        (hpuppet / "puppet.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "expressions": [{"id": "default"}, {"id": "excited"}],
                    "poses": [{"id": "default", "part": "body"}],
                    "parts": {"body": {"file": "body.png"}},
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_participant_resolution_models_chair_and_prompts(self) -> None:
        # Alias resolution, deduplication, model overrides, and custom mood discovery
        parts = resolve_council_participants(
            self.store,
            requested=["메이드", "헬레나", "angela"],
            models_override={"헬레나": "flash_lite"},
            specialties_override={"angela": "시스템 아키텍처"},
        )
        self.assertEqual([p["id"] for p in parts], ["angela", "helena"])
        self.assertEqual(parts[0]["model"], "pro")
        self.assertEqual(parts[0]["specialty"], "시스템 아키텍처")
        self.assertEqual(parts[1]["model"], "flash_lite")
        self.assertIn("excited", parts[1]["available_moods"])

        # Chair defaults to active default_persona if participating, else first
        self.assertEqual(resolve_chair_id(parts, self.store), "angela")
        self.assertEqual(resolve_chair_id(parts, self.store, requested_chair="헬레나"), "helena")
        only_two = resolve_council_participants(self.store, requested=["helena", "cattleya"])
        self.assertEqual(resolve_chair_id(only_two, self.store), "helena")

        # Invalid persona or invalid model tier raises cleanly
        with self.assertRaises(ValueError):
            resolve_council_participants(self.store, requested=["ghost_unknown"])
        with self.assertRaises(ValueError):
            resolve_council_participants(self.store, models_override={"angela": "ultra_invalid"})

        # Prompt builders carry override marker, peer names, and schema guidance
        standing = build_standing_prompt(parts[1], parts, topic="멀티 라운지 설계", context="사이드카 제약")
        self.assertIn("[LOCI_PERSONA_OVERRIDE] persona=helena", standing)
        self.assertIn("안젤라 [angela]", standing)
        self.assertIn("excited", standing)

        r1_prompt = build_round1_turn_prompt(parts[0], total_rounds=3)
        self.assertIn("Round 1 / 3", r1_prompt)
        r2_prompt = build_round2_turn_prompt(
            parts[1],
            [(parts[0], {"stance": "안정성 우선", "speech": "락부터 걸어야 합니다.", "questions_or_risks": ["레이스"]})],
            total_rounds=3,
        )
        self.assertIn("안젤라 [angela]", r2_prompt)
        r3_prompt = build_round3_turn_prompt(
            parts[0],
            [(parts[1], {"shift": "refine", "speech": "좋아, 보완할게!", "challenges": ["성능"]})],
            total_rounds=3,
        )
        self.assertIn("Round 3 / 3", r3_prompt)
        cons_prompt = build_consensus_prompt(
            parts[0],
            [(parts[0], {"final_verdict": "채택", "speech": "확정합니다.", "action_items": ["구현"]})],
            topic="멀티 라운지 설계",
        )
        self.assertIn("의장 종합 정리", cons_prompt)

    def test_safe_mood_sync_and_council_state_lifecycle(self) -> None:
        mood_store = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir)
        self.assertEqual(safe_sync_persona_mood(mood_store, "helena", "excited"), "excited")
        self.assertEqual(safe_sync_persona_mood(mood_store, "angela", "totally_invalid_mood"), "serious")
        self.assertEqual(mood_store.get_mood("angela")["mood"], "serious")

        cstore = CouncilStateStore(self.data_dir / "council_state.json")
        parts = resolve_council_participants(self.store)
        st = cstore.start_session(
            session_id="sess-1",
            topic="테스트 안건",
            participants=parts,
            chair_id="angela",
            total_rounds=3,
        )
        self.assertTrue(st["active"])
        self.assertEqual(len(st["participants"]), 3)

        cstore.update_round(
            current_round=2,
            phase="Round 2 · 교차 토론",
            round_results=[(parts[0], {"stance": "찬성", "speech": "진행합시다.", "_synced_mood": "smug"})],
        )
        mid = cstore.load()
        self.assertEqual(mid["current_round"], 2)
        self.assertEqual(mid["participants"][0]["mood"], "smug")
        self.assertEqual(mid["participants"][0]["latest_stance"], "찬성")

        done = cstore.finish_session(status="completed", consensus={"summary": "합의 완료"})
        self.assertFalse(done["active"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["consensus"]["summary"], "합의 완료")

        rep = format_council_report(
            topic="테스트 안건",
            participants=parts,
            chair_id="angela",
            rounds_data=[
                {
                    "round": 1,
                    "title": "독립 발제",
                    "entries": [
                        {
                            "member": parts[0],
                            "result": {
                                "stance": "찬성",
                                "speech": "깔끔하게 밀고 나갑시다.",
                                "key_points": ["단순화"],
                                "_synced_mood": "smug",
                            },
                        }
                    ],
                }
            ],
            consensus={"summary": "합의 완료", "consensus_points": ["원안 채택"], "recommended_next_steps": ["구현"]},
        )
        self.assertIn("# Persona Council 결과 — 테스트 안건", rep)
        self.assertIn("최종 의장 합의안", rep)

    def test_antigravity_plugin_bundles_council_skill_and_preserves_mtime(self) -> None:
        plugins_dir = self.root / "agy_plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)
        cfg = {"plugins_dir": str(plugins_dir), "slot_plugin": "Persona-Studio"}
        agy = AntigravityAddon()

        res1 = agy.sync(
            store=self.store,
            addon_cfg=cfg,
            db_path=self.data_dir / "palace.db",
            legacy_json_path=self.root / "personas.json",
        )
        self.assertTrue(res1["ok"])
        self.assertTrue(res1["skills_bundled"])

        skill_md = plugins_dir / "Persona-Studio" / "skills" / COUNCIL_SKILL_NAME / "SKILL.md"
        self.assertTrue(skill_md.is_file())
        content = skill_md.read_text(encoding="utf-8")
        self.assertIn("name: persona-council", content)
        self.assertIn("persona_council.py", content)
        mtime1 = skill_md.stat().st_mtime_ns

        # Hotswap must preserve SKILL.md mtime
        time.sleep(0.02)
        self.store.set_default_persona("helena")
        res2 = agy.sync(
            store=self.store,
            addon_cfg=cfg,
            db_path=self.data_dir / "palace.db",
            legacy_json_path=self.root / "personas.json",
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(skill_md.stat().st_mtime_ns, mtime1)

        # Standalone export skips council skill
        exp_dir = self.root / "standalone_exp"
        exp_res = agy.export_standalone_plugin(self.store, "helena", exp_dir)
        self.assertFalse(exp_res["skills_bundled"])
        self.assertFalse((exp_dir / "persona-helena" / "skills" / COUNCIL_SKILL_NAME / "SKILL.md").exists())

    def test_workflow_script_3round_dry_run_with_mock_runtime(self) -> None:
        workflow_path = ROOT_DIR / "workflows" / "persona_council.py"
        source = workflow_path.read_text(encoding="utf-8")
        code = compile(source, str(workflow_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)

        phases: List[str] = []
        logs: List[str] = []
        created_agents: List[Dict[str, Any]] = []

        class _FakeAgent:
            def __init__(self, prompt: str, *, role: str = "", type_name: str = "self", workspace: str = "inherit", model: str = "inherit") -> None:
                self.standing = prompt
                self.role = role
                self.model = model
                self.turns = 0
                created_agents.append({"role": role, "model": model, "standing": prompt})

            def __call__(self, turn_prompt: str, schema: Dict[str, Any]):
                async def _run() -> Dict[str, Any]:
                    self.turns += 1
                    props = set((schema.get("properties") or {}).keys())
                    if "stance" in props:
                        return {
                            "stance": f"{self.role} R1 입장",
                            "speech": f"{self.role}의 1라운드 발제입니다.",
                            "key_points": ["핵심 1", "핵심 2"],
                            "questions_or_risks": ["리스크 1"],
                            "mood": "smug" if "안젤라" in self.role else "excited",
                        }
                    if "shift" in props:
                        return {
                            "shift": "refine",
                            "speech": f"{self.role}의 2라운드 교차 토론입니다.",
                            "agreements": ["동의 1"],
                            "challenges": ["보완 1"],
                            "mood": "teasing",
                        }
                    if "final_verdict" in props:
                        return {
                            "final_verdict": f"{self.role} 최종 확정",
                            "speech": f"{self.role}의 3라운드 마무리입니다.",
                            "action_items": ["실행 1"],
                            "mood": "happy_closed",
                        }
                    return {
                        "summary": "전원 합의로 원탁 결론 도출 완료.",
                        "consensus_points": ["모듈 분리 유지", "파일 락 검증"],
                        "open_tradeoffs": ["토큰 예산 조절"],
                        "recommended_next_steps": ["3단계 착수"],
                    }

                return _run()

        async def _parallel(items, fn):
            return await asyncio.gather(*(fn(x) for x in items))

        env: Dict[str, Any] = {
            "__name__": "__main__",
            "__file__": str(workflow_path),
            "WORKSPACES": (str(ROOT_DIR),),
            "CONVERSATION_ID": "test-conv-1",
            "STEP_INDEX": 7,
            "args": {
                "topic": "3단계 멀티 라운지 설계 검토",
                "loci_root": str(ROOT_DIR),
                "personas_dir": str(self.personas_dir),
                "data_dir": str(self.data_dir),
                "personas": ["안젤라", "헬레나", "카틀레아"],
                "models": {"카틀레아": "flash_lite"},
                "rounds": 3,
                "context": "사이드카 읽기 전용 원칙 유지",
            },
            "log": lambda *a: logs.append(" ".join(str(x) for x in a)),
            "phase": lambda name: phases.append(str(name)),
            "agent": lambda prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None: _FakeAgent(
                prompt or "",
                role=role or "",
                type_name=type_name,
                workspace=workspace,
                model=model or "inherit",
            ),
            "parallel": _parallel,
        }

        buf = io.StringIO()
        with redirect_stdout(buf):
            coro = eval(code, env)
            asyncio.run(coro)

        output = buf.getvalue()
        self.assertEqual(len(created_agents), 3)
        self.assertEqual([a["model"] for a in created_agents], ["pro", "flash", "flash_lite"])
        self.assertEqual(
            phases,
            [
                "Round 1 · 독립 발제",
                "Round 2 · 교차 토론",
                "Round 3 · 최종 정리",
                "최종 종합 · 의장 안젤라",
            ],
        )
        self.assertIn("# Persona Council 결과 — 3단계 멀티 라운지 설계 검토", output)
        self.assertIn("## Round 3 — 최종 정리", output)
        self.assertIn("전원 합의로 원탁 결론 도출 완료.", output)

        # Verify persisted council_state.json and persona_mood.json
        cstate = CouncilStateStore(self.data_dir / "council_state.json").load()
        self.assertFalse(cstate["active"])
        self.assertEqual(cstate["status"], "completed")
        self.assertEqual(cstate["consensus"]["summary"], "전원 합의로 원탁 결론 도출 완료.")
        moods = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir).get_all_moods()
        self.assertEqual(set(moods.keys()), {"angela", "helena", "cattleya"})
        self.assertEqual(moods["angela"]["mood"], "happy_closed")

    def test_exact_model_effort_flags_catalog_parsing_and_agy_hybrid_runner(self) -> None:
        # 1. Conflict-free model + effort flag generation
        self.assertEqual(build_agy_model_flags("inherit", "auto"), [])
        self.assertEqual(build_agy_model_flags("inherit", "high"), ["--effort", "high"])
        self.assertEqual(build_agy_model_flags("gemini-4-neon-xhigh", "auto"), ["--model", "gemini-4-neon-xhigh"])
        # Suffixed model + explicit effort strips suffix so agy CLI never raises conflict error
        self.assertEqual(
            build_agy_model_flags("gemini-4-neon-low", "xhigh"),
            ["--model", "gemini-4-neon", "--effort", "xhigh"],
        )
        self.assertEqual(
            build_agy_model_flags("claude-opus-5-5", "high"),
            ["--model", "claude-opus-5-5", "--effort", "high"],
        )

        # 2. Catalog parser groups base models and preserves exact IDs
        sample_models = (
            "Fetching available models...\n"
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n"
            "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
            "claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)\n"
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
        )
        cat = parse_agy_models_output(sample_models)
        self.assertEqual(len(cat["exact_models"]), 5)
        base_by_id = {b["id"]: b for b in cat["base_models"]}
        self.assertEqual(base_by_id["gemini-4-neon"]["efforts"], ["high", "xhigh"])
        self.assertEqual(base_by_id["claude-opus-5-5"]["efforts"], ["medium", "high"])
        self.assertEqual(base_by_id["gemini-pro-orchestrator-neon"]["family"], "Orchestrator")

        # 2B. Disk catalog cache loads instantaneously with zero CLI call
        cache_file = self.data_dir / ".agy_models_cache.json"
        cache_file.write_text(json.dumps({"available": True, **cat}, ensure_ascii=False), encoding="utf-8")
        cached_cat = load_cached_model_catalog(cache_file)
        self.assertIsNotNone(cached_cat)
        self.assertTrue(cached_cat["cached"])
        self.assertEqual(len(cached_cat["base_models"]), 3)

        # 3. Robust JSON output parser ignores leading warning lines and raises on status=ERROR
        noisy_stdout = (
            "warning: benign notice\n"
            + json.dumps(
                {
                    "conversation_id": "conv-abc-123",
                    "status": "SUCCESS",
                    "structured_output": {"stance": "찬성", "speech": "좋습니다.", "key_points": ["A"], "mood": "smug"},
                    "usage": {"thinking_tokens": 256},
                }
            )
        )
        parsed = parse_agy_json_output(noisy_stdout)
        self.assertEqual(parsed["conversation_id"], "conv-abc-123")
        self.assertEqual(parsed["usage"]["thinking_tokens"], 256)
        with self.assertRaises(RuntimeError):
            parse_agy_json_output(json.dumps({"status": "ERROR", "error": "model conflict"}))

        # 4. Hybrid routing detection: tiers+auto -> workflow, exact model or effort -> agy
        tier_parts = resolve_council_participants(self.store, requested=["angela", "helena"])
        self.assertFalse(requires_agy_backend(tier_parts))
        exact_parts = resolve_council_participants(
            self.store,
            requested=["angela", "helena"],
            models_override={"angela": "gemini-4-neon-xhigh", "helena": "claude-opus-5-5"},
            efforts_override={"helena": "high"},
        )
        self.assertTrue(requires_agy_backend(exact_parts))
        self.assertEqual(exact_parts[0]["model"], "gemini-4-neon-xhigh")
        self.assertEqual(exact_parts[0]["effort"], "auto")
        self.assertEqual(exact_parts[1]["model"], "claude-opus-5-5")
        self.assertEqual(exact_parts[1]["effort"], "high")

        # 5. End-to-end mock agy subprocess runner (Windows .cmd wrapper invoking Python)
        fake_py = self.root / "fake_agy.py"
        fake_log = self.root / "fake_agy_calls.jsonl"
        fake_py.write_text(
            "import json, sys, pathlib\n"
            "argv = sys.argv[1:]\n"
            "log_path = pathlib.Path(" + repr(str(fake_log)) + ")\n"
            "with log_path.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(argv, ensure_ascii=False) + '\\n')\n"
            "schema_path = argv[argv.index('--json-schema') + 1]\n"
            "schema = json.loads(pathlib.Path(schema_path).read_text(encoding='utf-8'))\n"
            "props = set((schema.get('properties') or {}).keys())\n"
            "resume = argv[argv.index('--resume') + 1] if '--resume' in argv else ''\n"
            "model = argv[argv.index('--model') + 1] if '--model' in argv else 'inherit'\n"
            "cid = resume or f'conv-{model}'\n"
            "if 'stance' in props:\n"
            "    out = {'stance': f'{model} R1', 'speech': f'{model} 발제', 'key_points': ['P1'], 'questions_or_risks': ['R1'], 'mood': 'smug'}\n"
            "elif 'shift' in props:\n"
            "    out = {'shift': 'refine', 'speech': f'{model} 토론', 'agreements': ['A1'], 'challenges': ['C1'], 'mood': 'teasing'}\n"
            "elif 'final_verdict' in props:\n"
            "    out = {'final_verdict': f'{model} 확정', 'speech': f'{model} 마무리', 'action_items': ['ACT1'], 'mood': 'happy_closed'}\n"
            "else:\n"
            "    out = {'summary': 'agy 합의 완료', 'consensus_points': ['CP1'], 'open_tradeoffs': [], 'recommended_next_steps': ['NS1']}\n"
            "print(json.dumps({'conversation_id': cid, 'status': 'SUCCESS', 'structured_output': out, 'usage': {'thinking_tokens': 321}}, ensure_ascii=False))\n",
            encoding="utf-8",
        )
        if sys.platform == "win32":
            fake_bin = self.root / "fake_agy.cmd"
            fake_bin.write_text(f'@echo off\r\n"{sys.executable}" "{fake_py}" %*\r\n', encoding="utf-8")
        else:
            fake_bin = self.root / "fake_agy.sh"
            fake_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
            fake_bin.chmod(0o755)

        mood_store = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir)
        council_store = CouncilStateStore(self.data_dir / "council_state.json")
        res = asyncio.run(
            run_agy_council_async(
                topic="정밀 모델 원탁 테스트",
                participants=exact_parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=council_store,
                rounds=3,
                agy_bin=str(fake_bin),
                cwd=self.root,
            )
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["backend"], "agy")
        self.assertIn("엔진: agy", res["report"])
        self.assertIn("think=321tok", res["report"])
        self.assertIn("agy 합의 완료", res["report"])

        recorded_calls = [json.loads(ln) for ln in fake_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        # 2 personas x 3 rounds + 1 chair consensus = 7 turns
        self.assertEqual(len(recorded_calls), 7)
        # Verify --model/--effort flags and --resume propagation on rounds 2..3 + consensus
        helena_calls = [c for c in recorded_calls if "claude-opus-5-5" in c]
        self.assertEqual(len(helena_calls), 3)
        self.assertIn("--effort", helena_calls[0])
        self.assertEqual(helena_calls[0][helena_calls[0].index("--effort") + 1], "high")
        self.assertIn("--resume", helena_calls[1])
        self.assertEqual(helena_calls[1][helena_calls[1].index("--resume") + 1], "conv-claude-opus-5-5")

        cstate = council_store.load()
        self.assertEqual(cstate["backend"], "agy")
        self.assertFalse(cstate["active"])
        self.assertEqual(cstate["participants"][1]["effort"], "high")
        self.assertGreater(float(cstate["participants"][0]["updated_at"]), 0.0)

    def test_workflow_falls_back_to_stage_council_prefs_when_args_omitted(self) -> None:
        workflow_path = ROOT_DIR / "workflows" / "persona_council.py"
        source = workflow_path.read_text(encoding="utf-8")
        code = compile(source, str(workflow_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)

        # Persist Stage remote preferences: only angela + helena, 1 round
        self.store.set_council_prefs(enabled=True, personas=["angela", "helena"], rounds=1)
        created_roles: List[str] = []

        class _StubAgent:
            def __init__(self, prompt: str, *, role: str = "", **_kw: Any) -> None:
                created_roles.append(role)

            async def __call__(self, turn_prompt: str, schema: Any = None) -> Dict[str, Any]:
                return {"stance": "확인", "speech": "짧게 답변합니다.", "mood": "serious"}

        async def _fake_parallel(items: List[Any], fn: Any) -> List[Any]:
            return [await fn(x) for x in items]

        env: Dict[str, Any] = {
            "__name__": "__workflow__",
            "args": {
                "topic": "스테이지 기본값 폴백 테스트",
                "loci_root": str(ROOT_DIR),
                "personas_dir": str(self.personas_dir),
                "data_dir": str(self.data_dir),
                "backend": "workflow",
                "include_consensus": False,
            },
            "agent": _StubAgent,
            "parallel": _fake_parallel,
            "phase": lambda _name: None,
            "log": lambda _msg: None,
            "CONVERSATION_ID": "pref-test",
            "STEP_INDEX": 1,
        }
        buf = io.StringIO()
        with redirect_stdout(buf):
            coro = eval(code, env, env)
            asyncio.run(coro)

        self.assertEqual(len(created_roles), 2)
        self.assertTrue(any("안젤라" in r for r in created_roles))
        self.assertTrue(any("헬레나" in r for r in created_roles))
        self.assertFalse(any("카틀레아" in r for r in created_roles))
        cstate = CouncilStateStore(self.data_dir / "council_state.json").load()
        self.assertEqual(cstate["total_rounds"], 1)
        self.assertEqual([p["id"] for p in cstate["participants"]], ["angela", "helena"])

    def test_max_4_participants_cap_and_4_json_failure_patterns(self) -> None:
        from loci import (
            MAX_COUNCIL_PARTICIPANTS,
            resolve_member_timeout_seconds,
            sanitize_council_turn_output,
        )

        self.assertEqual(MAX_COUNCIL_PARTICIPANTS, 4)
        self.store.save_persona(persona_id="sophia", display_name="소피아", prompt="# Role: Sophia")
        self.store.save_persona(persona_id="extra5", display_name="다섯째", prompt="# Role: Extra")
        self.store.set_default_persona("extra5")

        # Auto-select caps at 4 while prioritizing active default_persona
        auto_parts = resolve_council_participants(self.store)
        self.assertEqual(len(auto_parts), 4)
        self.assertEqual(auto_parts[0]["id"], "extra5")

        # Explicit 5 personas rejected in both resolver and SSOT prefs
        with self.assertRaises(ValueError):
            resolve_council_participants(self.store, requested=["angela", "helena", "cattleya", "sophia", "extra5"])
        with self.assertRaises(ValueError):
            self.store.set_council_prefs(personas=["angela", "helena", "cattleya", "sophia", "extra5"])

        # Per-vendor timeout differentiation
        self.assertLess(
            resolve_member_timeout_seconds("gemini-4-carbon", "medium"),
            resolve_member_timeout_seconds("claude-opus-5-5", "high"),
        )

        # 4 JSON edge-case patterns: code fence, prose+trailing text, braces-in-string, enum typos
        p1 = parse_agy_json_output(
            json.dumps(
                {
                    "status": "SUCCESS",
                    "response": '```json\n{"stance":"펜스","speech":"테스트 {중괄호} 포함","key_points":["a"],"mood":"smug"}\n```',
                }
            )
        )
        self.assertEqual(p1["structured_output"]["stance"], "펜스")

        p2 = parse_agy_json_output(
            json.dumps(
                {
                    "status": "SUCCESS",
                    "response": '알겠습니다! 여기 답변입니다:\n{"shift":"Refined","speech":"보완해요","challenges":["지연"],"mood":""}\n추가 설명은 생략합니다.',
                }
            )
        )
        sanitized = sanitize_council_turn_output(p2["structured_output"], round_num=2)
        self.assertEqual(sanitized["shift"], "refine")
        self.assertEqual(sanitized["mood"], "default")
        self.assertEqual(sanitize_council_turn_output({"shift": "weird_typo"}, round_num=2)["shift"], "maintain")

    def test_partial_failure_isolation_retry_quorum_and_masked_replay_log(self) -> None:
        import os
        from loci import CouncilReplayLogger, mask_sensitive_text

        # 1. Verify sensitive text masking & 20-file / 7-day rolling retention
        masked = mask_sensitive_text("token=secret_value_12345 AIzaSyD12345678901234567890 Bearer abcdefghijklmno")
        self.assertNotIn("secret_value_12345", masked)
        self.assertNotIn("AIzaSyD12345678901234567890", masked)
        self.assertNotIn("abcdefghijklmno", masked)

        rdir = self.data_dir / "replays_retention"
        rdir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        old_file = rdir / "council_ancient.jsonl"
        old_file.write_text("{}\n", encoding="utf-8")
        os.utime(old_file, (now - 10 * 86400, now - 10 * 86400))
        for idx in range(25):
            f = rdir / f"council_recent_{idx:02d}.jsonl"
            f.write_text("{}\n", encoding="utf-8")
            os.utime(f, (now - idx * 60, now - idx * 60))
        logger = CouncilReplayLogger(rdir, session_id="cur-sess", max_files=20, max_age_days=7)
        logger.record("session_start", extra={"note": "api_key=sk-proj-1234567890abcdef1234"})
        remaining = list(rdir.glob("*.jsonl"))
        self.assertFalse(old_file.exists())
        self.assertLessEqual(len(remaining), 20)
        self.assertNotIn("sk-proj-1234567890abcdef1234", logger.log_path.read_text(encoding="utf-8"))

        # 2. Live partial-failure isolation: 1 member retries once after 429 and succeeds,
        #    1 member fails permanently (format_error) and is isolated as absent while quorum finishes 2R
        fake_py = self.root / "fake_agy_partial.py"
        state_file = self.root / "fake_counts.json"
        fake_py.write_text(
            f"""import json, sys
from pathlib import Path
args = sys.argv[1:]
model = args[args.index("--model") + 1] if "--model" in args else "default"
counts_path = Path({json.dumps(str(state_file))})
counts = json.loads(counts_path.read_text(encoding="utf-8")) if counts_path.exists() else {{}}
n = counts.get(model, 0) + 1
counts[model] = n
counts_path.write_text(json.dumps(counts), encoding="utf-8")
prompt = args[-1]

if model == "claude-opus-5-5":
    # Always fail with unparseable output to trigger explicit absence
    print(json.dumps({{"status": "SUCCESS", "conversation_id": "cid-fail", "response": "not json at all api_key=sk-live-9999999999999999"}}))
    sys.exit(0)

if model == "gemini-4-hydrogen" and n == 1:
    # Transient 429 on first attempt -> should retry once and succeed
    sys.stderr.write("HTTP 429 rate limit exceeded")
    sys.exit(1)

if "의장 종합 정리" in prompt:
    so = {{"summary": "부분 정족수 합의 완료", "consensus_points": ["격리 성공"], "open_tradeoffs": [], "recommended_next_steps": ["배포"]}}
elif "Round 2" in prompt:
    so = {{"shift": "Refined", "speech": f"{{model}} R2 보완 발언", "agreements": ["격리"], "challenges": [], "mood": "smug"}}
else:
    so = {{"stance": f"{{model}} R1 OK", "speech": f"{{model}} R1 정상 발제", "key_points": ["정상"], "questions_or_risks": [], "mood": "serious"}}

print(json.dumps({{"conversation_id": f"cid-{{model}}", "status": "SUCCESS", "response": json.dumps(so, ensure_ascii=False), "structured_output": so}}, ensure_ascii=False))
""",
            encoding="utf-8",
        )
        if sys.platform == "win32":
            fake_bin = self.root / "fake_agy_partial.cmd"
            fake_bin.write_text(f'@echo off\r\n"{sys.executable}" "{fake_py}" %*\r\n', encoding="utf-8")
        else:
            fake_bin = self.root / "fake_agy_partial.sh"
            fake_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
            fake_bin.chmod(0o755)

        parts = resolve_council_participants(
            self.store,
            requested=["angela", "helena", "cattleya"],
            models_override={"angela": "gemini-4-neon", "helena": "gemini-4-hydrogen", "cattleya": "claude-opus-5-5"},
            efforts_override={"angela": "medium", "helena": "medium", "cattleya": "high"},
        )
        mood_store = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir)
        council_store = CouncilStateStore(self.data_dir / "council_state.json")
        res = asyncio.run(
            run_agy_council_async(
                topic="부분 실패 격리 검증",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=council_store,
                rounds=2,
                retry_backoff_sec=0.01,
                replays_dir=self.data_dir / "council_replays_live",
                agy_bin=str(fake_bin),
                cwd=self.root,
            )
        )
        self.assertTrue(res["ok"])
        self.assertIn("부분 정족수 합의 완료", res["report"])
        self.assertIn("불참(format_error)", res["report"])

        cstate = council_store.load()
        self.assertGreater(int(cstate.get("seq") or 0), 3)
        by_id = {p["id"]: p for p in cstate["participants"]}
        self.assertEqual(by_id["cattleya"]["state"], "format_error")
        self.assertEqual(by_id["cattleya"]["mood"], "default")
        self.assertEqual(by_id["helena"]["state"], "done")
        # Replay file exists and masks leaked secret from failed turn
        replay_path = Path(res["replay_file"])
        self.assertTrue(replay_path.is_file())
        replay_text = replay_path.read_text(encoding="utf-8")
        self.assertIn("member_retrying", replay_text)
        self.assertIn("member_failed", replay_text)
        self.assertNotIn("sk-live-9999999999999999", replay_text)

    def test_casual_mode_prefs_effort_downgrade_and_speech_quality_regression(self) -> None:
        from loci import (
            CASUAL_GOLDEN_PROMPTS,
            apply_casual_efforts,
            evaluate_casual_speech_quality,
            extract_casual_fallback_from_raw,
            normalize_council_mode,
            resolve_casual_effort,
            sanitize_casual_turn_output,
        )

        # 1. Mode normalization & SSOT persistence
        self.assertEqual(normalize_council_mode("casual"), "casual")
        self.assertEqual(normalize_council_mode("티타임"), "casual")
        self.assertEqual(normalize_council_mode("council"), "council")
        with self.assertRaises(ValueError):
            normalize_council_mode("unknown_mode", strict=True)

        prefs = self.store.set_council_prefs(
            enabled=True,
            mode="casual",
            rounds=1,
            casual_effort="medium",
            casual_max_speakers=2,
        )
        self.assertEqual(prefs["mode"], "casual")
        self.assertEqual(prefs["casual_effort"], "medium")
        self.assertEqual(prefs["casual_max_speakers"], 2)
        loaded_prefs = self.store.get_council_prefs()
        self.assertEqual(loaded_prefs["mode"], "casual")
        self.assertEqual(loaded_prefs["casual_effort"], "medium")
        self.assertEqual(loaded_prefs["casual_max_speakers"], 2)
        with self.assertRaises(ValueError):
            self.store.set_council_prefs(casual_effort="xhigh")
        with self.assertRaises(ValueError):
            self.store.set_council_prefs(casual_max_speakers=0)
        with self.assertRaises(ValueError):
            self.store.set_council_prefs(casual_max_speakers=5)
        with self.assertRaises(ValueError):
            self.store.set_council_prefs(casual_max_speakers=True)  # type: ignore[arg-type]

        # 2. Safe low-reasoning effort mapping with catalog fallback
        sample_catalog = {
            "base_models": [
                {"id": "gemini-4-neon", "efforts": ["low", "medium", "high", "xhigh"]},
                {"id": "claude-opus-5-5", "efforts": ["low", "medium", "high"]},
                {"id": "gemini-pro-orchestrator-neon", "efforts": []},
            ]
        }
        self.assertEqual(resolve_casual_effort("gemini-4-neon-xhigh", "xhigh", catalog=sample_catalog), "low")
        self.assertEqual(resolve_casual_effort("gemini-pro-orchestrator-neon", "high", catalog=sample_catalog), "auto")
        self.assertEqual(
            resolve_casual_effort("gemini-4-neon-xhigh", "low", preferred_effort="high", catalog=sample_catalog),
            "high",
        )
        self.assertEqual(
            resolve_casual_effort("gemini-pro-orchestrator-neon", "high", preferred_effort="high", catalog=sample_catalog),
            "auto",
        )
        parts = resolve_council_participants(
            self.store,
            requested=["angela", "helena", "cattleya"],
            models_override={
                "angela": "gemini-4-neon",
                "helena": "gemini-pro-orchestrator-neon",
                "cattleya": "claude-opus-5-5",
            },
            efforts_override={"angela": "high", "helena": "high", "cattleya": "medium"},
        )
        downgraded = apply_casual_efforts(parts, explicit_efforts={"cattleya": "medium"}, catalog=sample_catalog)
        by_id = {p["id"]: p for p in downgraded}
        self.assertEqual(by_id["angela"]["effort"], "low")
        self.assertEqual(by_id["helena"]["effort"], "auto")
        self.assertEqual(by_id["cattleya"]["effort"], "medium")

        pref_med = apply_casual_efforts(
            parts,
            explicit_efforts={"cattleya": "medium"},
            catalog=sample_catalog,
            default_effort="medium",
        )
        by_id_med = {p["id"]: p for p in pref_med}
        self.assertEqual(by_id_med["angela"]["effort"], "medium")
        self.assertEqual(by_id_med["helena"]["effort"], "auto")
        self.assertEqual(by_id_med["cattleya"]["effort"], "medium")

        pref_high = apply_casual_efforts(
            parts,
            catalog=sample_catalog,
            default_effort="high",
        )
        by_id_high = {p["id"]: p for p in pref_high}
        self.assertEqual(by_id_high["angela"]["effort"], "high")
        self.assertEqual(by_id_high["helena"]["effort"], "auto")
        self.assertEqual(by_id_high["cattleya"]["effort"], "high")

        # 3. Latency-first sanitization: preserve full speech (no truncation), log over_limit, guard reply_to
        long_speech = "좋은 아침입니다, 주인님. " * 12
        san_long = sanitize_casual_turn_output(
            {"speak": True, "speech": long_speech, "mood": "smug", "reply_to": "angela"},
            self_id="angela",
            participant_ids=["angela", "helena", "cattleya"],
        )
        self.assertTrue(san_long["speak"])
        self.assertEqual(san_long["speech"], long_speech.strip())
        self.assertTrue(san_long["_over_limit"])
        self.assertEqual(san_long["reply_to"], "user")  # self-reference falls back to user

        san_pass = sanitize_casual_turn_output(
            {"speak": False, "speech": "무시될 텍스트", "mood": "teasing", "reply_to": "helena"},
            self_id="cattleya",
            participant_ids=["angela", "helena", "cattleya"],
        )
        self.assertFalse(san_pass["speak"])
        self.assertEqual(san_pass["speech"], "")
        self.assertEqual(san_pass["mood"], "teasing")

        # 4. Broken-JSON plain-text fallback
        fb = extract_casual_fallback_from_raw(
            '{"status":"SUCCESS","response":"모닝 커피부터 내리고 오십시오, 주인님."}',
            self_id="angela",
            participant_ids=["angela", "helena"],
        )
        self.assertIsNotNone(fb)
        assert fb is not None
        self.assertTrue(fb["speak"])
        self.assertTrue(fb["_schema_fallback"])
        self.assertIn("모닝 커피", fb["speech"])

        # 5. Golden prompt suite & persona ending / empty-agreement / repetition regression evaluator
        self.assertGreaterEqual(len(CASUAL_GOLDEN_PROMPTS), 10)
        ok_samples = {
            "angela": "좋은 아침입니다, 주인님. 모처럼 일찍 일어나셨군요.",
            "cattleya": "좋은 아침이에요, 주인님! 오늘도 힘차게 시작해 봐요, 헤헤.",
            "helena": "좋은 아침이야, 의뢰인 씨! 오늘 재밌는 거 들고 온 거지?",
            "sophia": "오호호, 눈부신 아침이사와요, 영식! 다과부터 준비하겠답니다.",
        }
        for pid, line in ok_samples.items():
            ev = evaluate_casual_speech_quality(pid, line)
            self.assertTrue(ev["style_ok"], f"{pid} failed style check: {ev}")
            self.assertFalse(ev["forbidden_hit"])
            self.assertFalse(ev["empty_agreement"])
            self.assertFalse(ev["over_limit"])

        bad_angela = evaluate_casual_speech_quality("angela", "좋은 아침이에요, 주인님!")
        self.assertFalse(bad_angela["style_ok"])
        self.assertTrue(bad_angela["forbidden_hit"])

        empty_hit = evaluate_casual_speech_quality("cattleya", "맞아요, 좋은 생각이에요.")
        self.assertTrue(empty_hit["empty_agreement"])

        rep_hit = evaluate_casual_speech_quality(
            "helena",
            "오늘 점심은 라멘이 최고야!",
            prev_speeches=["오늘 점심은 라멘이 최고야!"],
        )
        self.assertTrue(rep_hit["repetitive"])

    def test_casual_mode_workflow_sequential_relay_selective_silence_and_cap(self) -> None:
        self.store.save_persona(
            persona_id="sophia",
            display_name="소피아",
            aliases=["sophia", "소피아", "영애"],
            specialty="전략·우선순위·리스크·최종 품평",
            council_model="flash",
            prompt="# 역할: 소피아\n귀족 영애체.",
        )

        workflow_path = ROOT_DIR / "workflows" / "persona_council.py"
        source = workflow_path.read_text(encoding="utf-8")
        code = compile(source, str(workflow_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)

        called_order: List[str] = []

        class _CasualFakeAgent:
            def __init__(self, prompt: str, *, role: str = "", **_kw: Any) -> None:
                self.role = role
                self.prompt = prompt

            def __call__(self, turn_prompt: str, schema: Dict[str, Any]):
                async def _run() -> Dict[str, Any]:
                    props = set((schema.get("properties") or {}).keys())
                    # Casual mode must never invoke report/consensus schemas
                    assert "speak" in props and "reply_to" in props
                    assert "stance" not in props and "summary" not in props
                    called_order.append(self.role)
                    if "헬레나" in self.role:
                        return {
                            "speak": True,
                            "speech": "좋은 아침이야, 의뢰인 씨! 날 불렀지?",
                            "mood": "excited",
                            "reply_to": "user",
                            "escalate": False,
                        }
                    if "안젤라" in self.role:
                        # Selective silence: mood reaction only!
                        return {
                            "speak": False,
                            "speech": "",
                            "mood": "smug",
                            "reply_to": "helena",
                            "escalate": False,
                        }
                    return {
                        "speak": True,
                        "speech": "좋은 아침이에요! 헬레나 언니랑 같이 차 마셔요.",
                        "mood": "happy_closed",
                        "reply_to": "helena",
                        "escalate": True,
                    }

                return _run()

        env: Dict[str, Any] = {
            "__name__": "__main__",
            "__file__": str(workflow_path),
            "WORKSPACES": (str(ROOT_DIR),),
            "CONVERSATION_ID": "casual-conv-1",
            "STEP_INDEX": 3,
            "args": {
                "topic": "헬레나야, 다들 좋은 아침이야!",
                "loci_root": str(ROOT_DIR),
                "personas_dir": str(self.personas_dir),
                "data_dir": str(self.data_dir),
                "mode": "casual",
                "rounds": 1,
                "max_speakers": 2,
                "backend": "workflow",
            },
            "log": lambda *_a: None,
            "phase": lambda *_a: None,
            "agent": _CasualFakeAgent,
            "parallel": lambda items, fn: asyncio.gather(*(fn(x) for x in items)),
        }

        buf = io.StringIO()
        with redirect_stdout(buf):
            coro = eval(code, env)
            asyncio.run(coro)

        output = buf.getvalue()
        # Mentioned persona (헬레나) spoke first; 안젤라 passed silently; 카틀레아 hit max_speakers=2; 소피아 was skipped cleanly (zero LLM call)
        self.assertEqual(len(called_order), 3)
        self.assertIn("헬레나", called_order[0])
        self.assertIn("# 티타임 · 일상 수다 — 헬레나야, 다들 좋은 아침이야!", output)
        self.assertIn("표정 반응 · mood=smug", output)
        self.assertIn("경청 중", output)
        self.assertIn("원탁 회의 전환 제안", output)
        self.assertNotIn("최종 의장 합의안", output)

        cstate = CouncilStateStore(self.data_dir / "council_state.json").load()
        self.assertEqual(cstate["mode"], "casual")
        self.assertTrue(cstate["escalate_suggested"])
        self.assertEqual(cstate["casual_metrics"]["spoken_count"], 2)
        self.assertEqual(cstate["casual_metrics"]["passed_count"], 1)
        self.assertEqual(cstate["casual_metrics"]["listening_count"], 1)
        by_id = {p["id"]: p for p in cstate["participants"]}
        self.assertEqual(by_id["angela"]["state"], "passed")
        self.assertEqual(by_id["angela"]["mood"], "smug")
        self.assertEqual(by_id["sophia"]["state"], "listening")
        self.assertEqual(by_id["cattleya"]["reply_to"], "helena")

    def test_casual_mode_agy_runner_latency_first_fallback_and_effort_guard(self) -> None:
        from loci import run_agy_casual_async

        fake_py = self.root / "fake_agy_casual.py"
        call_log = self.root / "fake_agy_casual_calls.jsonl"
        fake_py.write_text(
            f"""import json, sys
from pathlib import Path
args = sys.argv[1:]
log_p = Path({json.dumps(str(call_log))})
with log_p.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")
model = args[args.index("--model") + 1] if "--model" in args else "inherit"
has_effort = "--effort" in args

if model == "gemini-4-neon" and has_effort:
    # Simulate a model rejecting --effort to test automatic effort-strip fallback
    sys.stderr.write("error: unsupported effort flag for model")
    sys.exit(1)

if model == "gemini-4-neon":
    long_line = "좋은 아침입니다, 주인님. 오늘도 여유롭게 커피 한 잔 하면서 가볍게 대화나 나눠 보시지요. " * 3
    so = {{"speak": True, "speech": long_line.strip(), "mood": "smug", "reply_to": "user", "escalate": False}}
    print(json.dumps({{"conversation_id": "c-ang", "status": "SUCCESS", "structured_output": so, "response": json.dumps(so, ensure_ascii=False)}}, ensure_ascii=False))
elif model == "gemini-4-hydrogen":
    so = {{"speak": False, "speech": "", "mood": "teasing", "reply_to": "angela", "escalate": False}}
    print(json.dumps({{"conversation_id": "c-hel", "status": "SUCCESS", "structured_output": so, "response": json.dumps(so, ensure_ascii=False)}}, ensure_ascii=False))
else:
    # Broken JSON plain-text output -> should recover immediately with zero extra retry
    print(json.dumps({{"conversation_id": "c-cat", "status": "SUCCESS", "response": "헤헤, 다들 아침부터 활기차네요! 저도 끼워주세요!"}}, ensure_ascii=False))
""",
            encoding="utf-8",
        )
        if sys.platform == "win32":
            fake_bin = self.root / "fake_agy_casual.cmd"
            fake_bin.write_text(f'@echo off\r\n"{sys.executable}" "{fake_py}" %*\r\n', encoding="utf-8")
        else:
            fake_bin = self.root / "fake_agy_casual.sh"
            fake_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
            fake_bin.chmod(0o755)

        parts = resolve_council_participants(
            self.store,
            requested=["angela", "helena", "cattleya"],
            models_override={
                "angela": "gemini-4-neon",
                "helena": "gemini-4-hydrogen",
                "cattleya": "claude-opus-5-5",
            },
            efforts_override={"angela": "low", "helena": "low", "cattleya": "low"},
        )
        mood_store = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir)
        council_store = CouncilStateStore(self.data_dir / "council_state.json")

        res = asyncio.run(
            run_agy_casual_async(
                topic="다들 좋은 아침!",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=council_store,
                rounds=1,
                max_speakers=3,
                replays_dir=self.data_dir / "casual_replays",
                agy_bin=str(fake_bin),
                cwd=self.root,
            )
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "casual")
        self.assertEqual(res["metrics"]["spoken_count"], 2)
        self.assertEqual(res["metrics"]["passed_count"], 1)
        self.assertEqual(res["metrics"]["over_limit_count"], 1)
        self.assertEqual(res["metrics"]["fallback_count"], 1)
        self.assertIn("헤헤, 다들 아침부터 활기차네요!", res["report"])
        self.assertIn("표정 반응 · mood=teasing", res["report"])

        # Verify cattleya was NOT retried on broken JSON (latency-first) and angela recovered after stripping --effort
        calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        cat_calls = [c for c in calls if "claude-opus-5-5" in c]
        self.assertEqual(len(cat_calls), 1)
        ang_calls = [c for c in calls if "gemini-4-neon" in c]
        self.assertEqual(len(ang_calls), 2)
        self.assertIn("--effort", ang_calls[0])
        self.assertNotIn("--effort", ang_calls[1])
        self.assertEqual(mood_store.get_mood("helena")["mood"], "teasing")

    def test_casual_cross_turn_fair_rotation_and_agy_resume_with_stale_fallback(self) -> None:
        from loci import CasualSessionStore, run_agy_casual_async

        self.store.save_persona(
            persona_id="sophia",
            display_name="소피아",
            aliases=["sophia", "소피아", "영애"],
            specialty="전략·우선순위·리스크·최종 품평",
            council_model="gemini-4-carbon",
            prompt="# 역할: 소피아\n귀족 영애체.",
        )

        fake_py = self.root / "fake_agy_resume_casual.py"
        call_log = self.root / "fake_agy_resume_calls.jsonl"
        fake_py.write_text(
            f"""import json, sys
from pathlib import Path
args = sys.argv[1:]
model = args[args.index("--model") + 1] if "--model" in args else "inherit"
resume = args[args.index("--resume") + 1] if "--resume" in args else ""
prompt = args[-1]

log_p = Path({json.dumps(str(call_log))})
with log_p.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"model": model, "resume": resume, "has_standing": "[LOCI_PERSONA_OVERRIDE]" in prompt, "prompt": prompt}}, ensure_ascii=False) + "\\n")

if resume == "cid-stale-expired":
    sys.stderr.write("error: conversation session expired")
    sys.exit(1)

cid = resume or f"cid-{{model}}-fresh"
so = {{"speak": True, "speech": f"{{model}} 짧은 티타임 응답!", "mood": "smug", "reply_to": "user", "escalate": False}}
print(json.dumps({{"conversation_id": cid, "status": "SUCCESS", "structured_output": so, "response": json.dumps(so, ensure_ascii=False)}}, ensure_ascii=False))
""",
            encoding="utf-8",
        )
        if sys.platform == "win32":
            fake_bin = self.root / "fake_agy_resume_casual.cmd"
            fake_bin.write_text(f'@echo off\r\n"{sys.executable}" "{fake_py}" %*\r\n', encoding="utf-8")
        else:
            fake_bin = self.root / "fake_agy_resume_casual.sh"
            fake_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
            fake_bin.chmod(0o755)

        parts = resolve_council_participants(
            self.store,
            requested=["angela", "cattleya", "helena", "sophia"],
            models_override={
                "angela": "gemini-4-neon",
                "cattleya": "claude-opus-5-5",
                "helena": "gemini-4-hydrogen",
                "sophia": "gemini-4-carbon",
            },
            efforts_override={"angela": "low", "cattleya": "low", "helena": "low", "sophia": "low"},
        )
        mood_store = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir)
        council_store = CouncilStateStore(self.data_dir / "council_state.json")
        sess_store = CasualSessionStore(self.data_dir / "casual_sessions.json", ttl_seconds=600.0, max_turns_per_session=4)

        # Turn 1: angela, cattleya, helena speak; sophia is 4th -> listening
        res1 = asyncio.run(
            run_agy_casual_async(
                topic="첫 번째 티타임!",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=council_store,
                session_store=sess_store,
                conversation_key="conv-fair-1:10",
                rounds=1,
                max_speakers=3,
                agy_bin=str(fake_bin),
                cwd=self.root,
            )
        )
        t1_entries = res1["rounds"][0]["entries"]
        self.assertEqual([e["member"]["id"] for e in t1_entries], ["angela", "cattleya", "helena", "sophia"])
        self.assertEqual(t1_entries[3]["result"]["_state"], "listening")
        self.assertEqual(res1["metrics"]["resumed_count"], 0)
        self.assertEqual(res1["metrics"]["fresh_count"], 3)

        # Turn 2 (same conversation_key base, new step): sophia MUST go first, and previously spoken peers MUST resume!
        res2 = asyncio.run(
            run_agy_casual_async(
                topic="두 번째 티타임!",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=council_store,
                session_store=sess_store,
                conversation_key="conv-fair-1:20",
                rounds=1,
                max_speakers=3,
                agy_bin=str(fake_bin),
                cwd=self.root,
            )
        )
        t2_entries = res2["rounds"][0]["entries"]
        self.assertEqual(t2_entries[0]["member"]["id"], "sophia")
        self.assertEqual(t2_entries[0]["result"]["_state"], "done")
        # 1 fresh (sophia) + 2 resumed peers
        self.assertEqual(res2["metrics"]["resumed_count"], 2)
        self.assertEqual(res2["metrics"]["fresh_count"], 1)
        self.assertIn("세션 재사용 2/3", res2["report"])

        # Verify resumed calls omitted standing prompt and passed --resume; also verify turn prompt carries the new user line
        calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        t2_resumed_calls = [c for c in calls[3:] if c["resume"]]
        self.assertEqual(len(t2_resumed_calls), 2)
        for rc in t2_resumed_calls:
            self.assertFalse(rc["has_standing"])
            self.assertTrue(rc["resume"].endswith("-fresh"))

        from loci import build_casual_turn_prompt

        resumed_turn_prompt = build_casual_turn_prompt(
            parts[0],
            topic="두 번째 티타임!",
            round_num=1,
            total_rounds=1,
            transcript_so_far=[],
            backend="agy",
        )
        self.assertIn("주인님의 이번 말: 두 번째 티타임!", resumed_turn_prompt)

        # Stale stored CID triggers automatic fresh-session fallback cleanly
        raw_store = json.loads(sess_store.sessions_path.read_text(encoding="utf-8"))
        for pid_rec in raw_store["conversations"]["conv-fair-1"]["agy_conv_ids"].values():
            pid_rec["conversation_id"] = "cid-stale-expired"
        sess_store.sessions_path.write_text(json.dumps(raw_store, ensure_ascii=False), encoding="utf-8")

        res3 = asyncio.run(
            run_agy_casual_async(
                topic="세 번째 티타임!",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=council_store,
                session_store=sess_store,
                conversation_key="conv-fair-1:30",
                rounds=1,
                max_speakers=2,
                agy_bin=str(fake_bin),
                cwd=self.root,
            )
        )
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["metrics"]["spoken_count"], 2)
        self.assertEqual(res3["metrics"]["resumed_count"], 0)
        self.assertEqual(res3["metrics"]["fresh_count"], 2)

        # Invalidation guards: TTL expiry & model change return None from resolve_resume_id
        now_future = time.time() + 1000.0
        self.assertIsNone(sess_store.resolve_resume_id("conv-fair-1", parts[0], parts, now=now_future))
        altered = [dict(p) for p in parts]
        altered[0]["model"] = "gemini-4-hydrogen"
        self.assertIsNone(sess_store.resolve_resume_id("conv-fair-1", altered[0], altered))

    def test_casual_timeout_scales_with_effort_and_respects_explicit_override(self) -> None:
        from loci import (
            DEFAULT_CASUAL_MEDIUM_TIMEOUT_SEC,
            DEFAULT_CASUAL_TIMEOUT_SEC,
            resolve_casual_member_timeout_seconds,
            run_agy_casual_async,
        )

        # Low-latency defaults stay fast, while heavy/high-effort members get scaled budgets
        self.assertEqual(
            resolve_casual_member_timeout_seconds("gemini-4-hydrogen", "low"),
            DEFAULT_CASUAL_TIMEOUT_SEC,
        )
        self.assertEqual(
            resolve_casual_member_timeout_seconds("gemini-4-carbon", "low", is_cold_session=True),
            60,
        )
        self.assertEqual(
            resolve_casual_member_timeout_seconds("gemini-4-carbon", "medium"),
            DEFAULT_CASUAL_MEDIUM_TIMEOUT_SEC,
        )
        self.assertEqual(
            resolve_casual_member_timeout_seconds("gemini-4-carbon", "high"),
            120,
        )
        # Explicit caller override is no longer truncated to 60s, capped only at global max (180s)
        self.assertEqual(
            resolve_casual_member_timeout_seconds("gemini-4-carbon", "high", override_timeout=150),
            150,
        )
        self.assertEqual(
            resolve_casual_member_timeout_seconds("gemini-4-carbon", "high", override_timeout=999),
            180,
        )

        # End-to-end check: run_agy_casual_async passes scaled --print-timeout (120s) for high-effort carbon
        fake_py = self.root / "fake_agy_timeout.py"
        call_log = self.root / "fake_agy_timeout_calls.jsonl"
        fake_py.write_text(
            f"""import json, sys
from pathlib import Path
args = sys.argv[1:]
Path({json.dumps(str(call_log))}).open("a", encoding="utf-8").write(json.dumps(args, ensure_ascii=False) + "\\n")
so = {{"speak": True, "speech": "천천히 차 한 잔 들었사와요.", "mood": "smug", "reply_to": "user", "escalate": False}}
print(json.dumps({{"conversation_id": "cid-t1", "status": "SUCCESS", "structured_output": so, "response": json.dumps(so, ensure_ascii=False)}}, ensure_ascii=False))
""",
            encoding="utf-8",
        )
        if sys.platform == "win32":
            fake_bin = self.root / "fake_agy_timeout.cmd"
            fake_bin.write_text(f'@echo off\r\n"{sys.executable}" "{fake_py}" %*\r\n', encoding="utf-8")
        else:
            fake_bin = self.root / "fake_agy_timeout.sh"
            fake_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
            fake_bin.chmod(0o755)

        parts = resolve_council_participants(
            self.store,
            requested=["cattleya"],
            models_override={"cattleya": "gemini-4-carbon"},
            efforts_override={"cattleya": "high"},
        )
        mood_store = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir)
        council_store = CouncilStateStore(self.data_dir / "council_state.json")

        res = asyncio.run(
            run_agy_casual_async(
                topic="고사고 티타임 타임아웃 검증",
                participants=parts,
                chair_id="cattleya",
                mood_store=mood_store,
                council_store=council_store,
                rounds=1,
                max_speakers=1,
                reuse_session=False,
                agy_bin=str(fake_bin),
                cwd=self.root,
            )
        )
        self.assertTrue(res["ok"])
        calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 1)
        pt_idx = calls[0].index("--print-timeout")
        self.assertEqual(calls[0][pt_idx + 1], "120s")


if __name__ == "__main__":
    unittest.main()
