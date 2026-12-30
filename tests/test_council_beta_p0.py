"""Unit and regression tests for ToDo [30] Persona Council Alpha/Beta P0 bundle."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from addons.antigravity.runner import (
    AgyTurnError,
    parse_agy_json_output,
    parse_agy_stream_json_output,
    run_agy_turn_async,
)
from loci import CouncilStateStore, PersonaMoodStore, PersonaStore
from loci.contracts import TurnExecutionError, normalize_error_signature
from loci.council import (
    COUNCIL_PROFILE_ALPHA,
    COUNCIL_PROFILE_BETA,
    CouncilExecutionCounters,
    CouncilReplayLogger,
    REPLAY_MAX_FILES,
    build_immutable_council_prefix,
    build_standing_prompt,
    capture_workspace_snapshot,
    compute_resumed_turn_telemetry,
    diff_workspace_snapshots,
    extract_turn_telemetry,
    load_council_metrics,
    resolve_council_participants,
    run_agy_casual_async,
    run_agy_council_async,
    summarize_council_metrics,
    truncate_context_with_offload,
)
from loci.registry import DEFAULT_COUNCIL_PROFILE, normalize_council_profile


def _git(cwd: Path, *args: str) -> None:
    kwargs: Dict[str, Any] = {
        "cwd": str(cwd),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "check": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(["git", *args], **kwargs)


class _BetaTestRunner:
    runner_id = "fake_beta_runner"

    def __init__(self, *, fail_persona_sig: Optional[str] = None) -> None:
        self.fail_persona_sig = fail_persona_sig
        self.calls: List[Dict[str, Any]] = []

    def resolve_executable(self) -> Optional[str]:
        return "fake-beta-bin"

    def discover_models(
        self,
        *,
        force: bool = False,
        timeout: float = 8.0,
        cache_path: Optional[Path | str] = None,
    ) -> Dict[str, Any]:
        return {"available": True, "tiers": ["inherit", "pro"], "efforts": ["auto", "high"], "base_models": [], "exact_models": []}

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
        retry_backoff_sec: float = 0.0,
        on_retry: Optional[Callable[[int, str], None]] = None,
        error_repeat_limit: int = 2,
    ) -> Dict[str, Any]:
        self.calls.append(
            {
                "persona_label": persona_label,
                "schema_name": Path(schema_path).name,
                "prompt": prompt,
                "resume_id": resume_id,
                "error_repeat_limit": error_repeat_limit,
            }
        )
        if self.fail_persona_sig and persona_label == self.fail_persona_sig:
            raise TurnExecutionError(
                r"timeout at B:\tmp\a.py line 17 uuid 123e4567-e89b-12d3-a456-426614174000",
                category="timeout",
                retryable=False,
            )

        sname = Path(schema_path).name
        if sname == "round1.json":
            payload: Dict[str, Any] = {
                "stance": f"{persona_label} 입장",
                "speech": "독립 발제입니다.",
                "key_points": ["포인트1", "포인트2"],
                "questions_or_risks": ["리스크1"],
                "mood": "serious",
            }
        elif sname == "round2.json":
            payload = {
                "shift": "refine",
                "speech": "교차 토론입니다.",
                "agreements": ["동의1"],
                "challenges": ["반론1"],
                "mood": "smug",
                "open_blockers": ["치명적 미해결 이슈"] if persona_label == "helena" else [],
                "minority_dissent": ["소수 의견 보존 필수"] if persona_label == "cattleya" else [],
            }
        elif sname == "round3.json":
            payload = {
                "final_verdict": "조건부 채택",
                "speech": "최종 정리입니다.",
                "action_items": ["P0 실행"],
                "mood": "happy_closed",
                "open_blockers": [],
                "minority_dissent": ["소수 의견 병기"] if persona_label == "cattleya" else [],
            }
        else:
            payload = {
                "summary": "의장 합의 요약",
                "consensus_points": ["합의1"],
                "open_tradeoffs": ["트레이드오프1"],
                "recommended_next_steps": ["1단계 P0"],
            }
        return {
            "conversation_id": f"cid-{persona_label}",
            "structured_output": payload,
            "response": json.dumps(payload, ensure_ascii=False),
            "usage": {"input_tokens": 1200, "output_tokens": 300, "cached_tokens": 800, "thinking_tokens": 150},
            "duration_seconds": 1.2,
            "wall_ms": 1450,
        }


class TestCouncilBetaP0(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized(bootstrap_example=False)
        for pid, dname, spec, model in (
            ("angela", "안젤라", "아키텍처·구현", "pro"),
            ("helena", "헬레나", "리서치·스펙", "flash"),
            ("cattleya", "카틀레아", "QA·검증", "inherit"),
        ):
            self.store.save_persona(
                persona_id=pid,
                display_name=dname,
                aliases=[pid, dname],
                specialty=spec,
                council_model=model,
                prompt=f"# Identity\n{dname} 프롬프트 본문.",
            )
        self.store.set_default_persona("angela")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_profile_normalization_and_prefs_default_alpha(self) -> None:
        self.assertEqual(DEFAULT_COUNCIL_PROFILE, "alpha")
        self.assertEqual(normalize_council_profile(None), "alpha")
        self.assertEqual(normalize_council_profile(""), "alpha")
        self.assertEqual(normalize_council_profile("BETA"), "beta")
        self.assertEqual(normalize_council_profile("unknown"), "alpha")
        with self.assertRaises(ValueError):
            normalize_council_profile("gamma", strict=True)

        self.assertEqual(self.store.get_council_prefs()["profile"], "alpha")
        updated = self.store.set_council_prefs(profile="beta")
        self.assertEqual(updated["profile"], "beta")
        self.assertEqual(self.store.get_council_prefs()["profile"], "beta")

    def test_immutable_prefix_byte_golden_across_topics_and_contexts(self) -> None:
        parts = resolve_council_participants(self.store, requested=["angela", "helena", "cattleya"])
        p_a = build_immutable_council_prefix(parts[0], parts, backend="agy")
        p_b = build_immutable_council_prefix(parts[0], parts, backend="agy")
        self.assertEqual(
            hashlib.sha256(p_a.encode("utf-8")).hexdigest(),
            hashlib.sha256(p_b.encode("utf-8")).hexdigest(),
        )
        s1 = build_standing_prompt(parts[0], parts, topic="안건 A", context="배경 1", backend="agy", profile=COUNCIL_PROFILE_BETA)
        s2 = build_standing_prompt(parts[0], parts, topic="전혀 다른 안건 B", context="UUID 123e4567-e89b-12d3-a456-426614174000", backend="agy", profile=COUNCIL_PROFILE_BETA)
        self.assertTrue(s1.startswith(p_a.rstrip()))
        self.assertTrue(s2.startswith(p_a.rstrip()))
        self.assertNotIn("안건 A", p_a)
        self.assertNotIn("123e4567-e89b-12d3-a456-426614174000", p_a)

        alpha_prompt = build_standing_prompt(parts[0], parts, topic="안건 A", context="배경 1", backend="agy", profile=COUNCIL_PROFILE_ALPHA)
        self.assertLess(alpha_prompt.index("## 회의 안건"), alpha_prompt.index("## 당신의 페르소나 원형"))
        self.assertLess(s1.index("## 당신의 페르소나 원형"), s1.index("## 회의 안건"))

    def test_truncate_context_with_offload_head_tail_and_masking(self) -> None:
        head_mark = "HEAD_MARKER_" + ("A" * 500)
        mid_secret = "MID_SECRET api_key=sk-live-99999999999999999999 " + ("B" * 18_000)
        tail_mark = ("C" * 500) + "_TAIL_MARKER"
        raw = head_mark + mid_secret + tail_mark
        adir = self.data_dir / "council_artifacts"
        short, path = truncate_context_with_offload(raw, artifact_dir=adir, label="ctx_test")
        self.assertIsNotNone(path)
        assert path is not None
        self.assertTrue(Path(path).is_file())
        self.assertIn("HEAD_MARKER_", short)
        self.assertIn("_TAIL_MARKER", short)
        self.assertIn("[Truncated ", short)
        self.assertLess(len(short), len(raw))
        offloaded = Path(path).read_text(encoding="utf-8")
        self.assertNotIn("sk-live-99999999999999999999", offloaded)

    def test_error_signature_normalization_and_counter_separation(self) -> None:
        sig1 = normalize_error_signature(
            "timeout",
            r"Error at B:\MethodOfLoci\loci\council.py:42 addr 0x7ff00abc ts 2026-12-23T11:00:00Z id 123e4567-e89b-12d3-a456-426614174000",
        )
        sig2 = normalize_error_signature(
            "timeout",
            "Error at /opt/other/repo/council.py:999 addr 0xdeadbeef ts 2027-01-01T00:00:00Z id ffffffff-1111-2222-3333-444444444444",
        )
        self.assertEqual(sig1, sig2)

        counters = CouncilExecutionCounters()
        for _ in range(10):
            counters.record_user_interrupt()
        self.assertEqual(counters.user_interrupt_count, 10)
        self.assertEqual(counters.consecutive_replans, 0)
        self.assertFalse(counters.should_trip_circuit_breaker(max_replans=4))

        _s1, c1, t1 = counters.record_error("timeout", r"Err B:\a.py:1", repeat_limit=2)
        self.assertEqual(c1, 1)
        self.assertFalse(t1)
        _s2, c2, t2 = counters.record_error("timeout", "Err /x/y/b.py:8", repeat_limit=2)
        self.assertEqual(c2, 2)
        self.assertTrue(t2)

    def test_runner_error_repeat_circuit_breaker(self) -> None:
        script = self.root / "fake_agy.py"
        counter_file = self.root / "calls.txt"
        script.write_text(
            (
                "import sys, pathlib\n"
                f"cf = pathlib.Path(r'{counter_file}')\n"
                "n = int(cf.read_text()) + 1 if cf.exists() else 1\n"
                "cf.write_text(str(n))\n"
                "sys.stderr.write(f'rate limit 429 request #{n} id 123e4567-e89b-12d3-a456-426614174000')\n"
                "sys.exit(1)\n"
            ),
            encoding="utf-8",
        )
        wrapper = self.root / ("fake_agy.cmd" if os.name == "nt" else "fake_agy.sh")
        if os.name == "nt":
            wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
        schema = self.root / "s.json"
        schema.write_text('{"type":"object"}', encoding="utf-8")

        with self.assertRaises(AgyTurnError) as ctx:
            asyncio.run(
                run_agy_turn_async(
                    "hi",
                    schema,
                    model="gemini-4-neon-low",
                    agy_bin=str(wrapper),
                    max_retries=3,
                    retry_backoff_sec=0.0,
                    error_repeat_limit=2,
                )
            )
        self.assertIn("circuit_breaker", str(ctx.exception))
        self.assertEqual(int(counter_file.read_text(encoding="utf-8")), 2)

    def test_stream_json_and_schema_five_failure_modes(self) -> None:
        # 1. Exit 0 + empty payload
        with self.assertRaises(AgyTurnError):
            parse_agy_json_output("", "")
        with self.assertRaises(AgyTurnError):
            parse_agy_stream_json_output("", "")

        # 2. Truncated trailing NDJSON line
        ndjson_trunc = '{"type":"delta","text":"hi"}\n{"type":"result","status":"SUCCESS"'
        with self.assertRaises(AgyTurnError) as c2:
            parse_agy_stream_json_output(ndjson_trunc)
        self.assertIn("Truncated", str(c2.exception))

        # 3. Missing final result event
        ndjson_no_res = '{"type":"delta","text":"hi"}\n{"type":"progress","pct":50}\n'
        with self.assertRaises(AgyTurnError) as c3:
            parse_agy_stream_json_output(ndjson_no_res)
        self.assertIn("Missing final result", str(c3.exception))

        # 4. Partial JSON missing required field
        partial = json.dumps({"status": "SUCCESS", "structured_output": {"stance": "ok"}})
        with self.assertRaises(AgyTurnError) as c4:
            parse_agy_json_output(partial, required_keys=("stance", "speech"))
        self.assertIn("speech", str(c4.exception))

        # 5. Code fence + surrounding prose still extracts cleanly
        fenced = '안내 문구\n```json\n{"status":"SUCCESS","structured_output":{"stance":"ok","speech":"완료"}}\n```\n사족'
        ok_fenced = parse_agy_json_output(fenced, required_keys=("stance", "speech"))
        self.assertEqual(ok_fenced["structured_output"]["speech"], "완료")

        # Valid multi-line stream-json
        ok_stream = parse_agy_stream_json_output(
            '{"type":"delta","text":"x"}\n'
            + json.dumps(
                {
                    "type": "result",
                    "result": {
                        "conversation_id": "c1",
                        "status": "SUCCESS",
                        "structured_output": {"stance": "ok", "speech": "스트림 정상"},
                        "usage": {"input_tokens": 100, "cached_tokens": 60},
                        "duration_seconds": 0.4,
                    },
                },
                ensure_ascii=False,
            ),
            required_keys=("stance", "speech"),
        )
        self.assertEqual(ok_stream["structured_output"]["speech"], "스트림 정상")

    def test_extract_turn_telemetry_variants(self) -> None:
        t1 = extract_turn_telemetry(
            {"prompt_tokens": 500, "completion_tokens": 120, "prompt_tokens_details": {"cached_tokens": 300}},
            wall_ms=1000,
            api_duration_sec=0.75,
            prefix_sha256="abcd1234",
        )
        self.assertEqual(t1["input_tokens"], 500)
        self.assertEqual(t1["output_tokens"], 120)
        self.assertEqual(t1["cached_tokens"], 300)
        self.assertEqual(t1["api_duration_ms"], 750)
        self.assertEqual(t1["estimated_startup_ms"], 250)
        self.assertEqual(t1["prefix_sha256"], "abcd1234")

        t2 = extract_turn_telemetry({"input_tokens": 200, "cache_read_input_tokens": 150}, wall_ms=400)
        self.assertEqual(t2["cached_tokens"], 150)
        self.assertIsNone(t2["estimated_startup_ms"])

        t3 = extract_turn_telemetry(
            {"input_tokens": 30000, "output_tokens": 6000, "cache_read_tokens": 24000, "thinking_tokens": 4400},
            wall_ms=61000,
            api_duration_sec=57.0,
        )
        self.assertEqual(t3["cached_tokens"], 24000)
        self.assertEqual(t3["thinking_tokens"], 4400)
        self.assertEqual(t3["estimated_startup_ms"], 4000)

    def test_workspace_snapshot_detects_dirty_reedit_and_allows_artifacts(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        tracked = repo / "app.py"
        tracked.write_text("print('v1')\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", "init")

        # Clean baseline
        s0 = capture_workspace_snapshot(repo)
        self.assertTrue(s0["available"])
        self.assertTrue(diff_workspace_snapshots(s0, capture_workspace_snapshot(repo))["clean"])

        # Pre-dirty file modified AGAIN (status ' M' stays identical -> caught via sha256!)
        tracked.write_text("print('v2')\n", encoding="utf-8")
        s1 = capture_workspace_snapshot(repo)
        tracked.write_text("print('v3')\n", encoding="utf-8")
        # Allowed artifact write + space/Korean untracked file
        rep_dir = repo / "data" / "council_replays"
        rep_dir.mkdir(parents=True)
        (rep_dir / "session.jsonl").write_text("{}\n", encoding="utf-8")
        (repo / "새 파일 test.txt").write_text("oops\n", encoding="utf-8")
        s2 = capture_workspace_snapshot(repo)

        diff = diff_workspace_snapshots(s1, s2)
        self.assertFalse(diff["clean"])
        kinds = {v["path"]: v["kind"] for v in diff["violations"]}
        self.assertEqual(kinds.get("app.py"), "modified_dirty")
        self.assertEqual(kinds.get("새 파일 test.txt"), "created_or_dirtied")
        allowed_paths = {x["path"] for x in diff["ignored_allowed"]}
        self.assertIn("data/council_replays/session.jsonl", allowed_paths)
        self.assertTrue(any(".gitignore" in lim for lim in diff["limitations"]))

    def test_run_council_alpha_vs_beta_e2e(self) -> None:
        parts = resolve_council_participants(self.store, requested=["angela", "helena", "cattleya"])
        mood_store = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir)
        cstore = CouncilStateStore(self.data_dir / "council_state.json")

        # Alpha baseline keeps legacy contract (no beta_metrics/snapshot_report)
        alpha_runner = _BetaTestRunner()
        res_alpha = asyncio.run(
            run_agy_council_async(
                topic="알파 테스트",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=cstore,
                rounds=3,
                turn_runner=alpha_runner,
                replays_dir=self.data_dir / "replays_alpha",
                retry_backoff_sec=0.0,
                profile=COUNCIL_PROFILE_ALPHA,
            )
        )
        self.assertEqual(res_alpha["profile"], "alpha")
        self.assertNotIn("beta_metrics", res_alpha)
        self.assertNotIn("snapshot_report", res_alpha)
        self.assertEqual(cstore.load()["profile"], "alpha")

        # Beta records telemetry/blockers/dissents without skipping R3 and opens circuit after 2 identical errors
        beta_runner = _BetaTestRunner(fail_persona_sig="helena")
        long_ctx = ("HEAD " * 1000) + ("MID " * 4000) + ("TAIL " * 1000)
        res_beta = asyncio.run(
            run_agy_council_async(
                topic="베타 테스트",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=cstore,
                rounds=3,
                context=long_ctx,
                cwd=self.root,
                turn_runner=beta_runner,
                replays_dir=self.data_dir / "replays_beta",
                artifacts_dir=self.data_dir / "artifacts_beta",
                retry_backoff_sec=0.0,
                profile=COUNCIL_PROFILE_BETA,
            )
        )
        self.assertEqual(res_beta["profile"], "beta")
        self.assertEqual(len(res_beta["rounds"]), 3)
        bm = res_beta["beta_metrics"]
        self.assertTrue(bm["context_offloaded"])
        self.assertEqual(bm["circuit_breaks"], 1)
        self.assertGreater(bm["total_cached_tokens"], 0)
        self.assertGreaterEqual(bm["minority_dissent_count"], 2)
        # Helena failed in R1 & R2 with same normalized signature -> R3 must be skipped by circuit breaker
        helena_calls = [c for c in beta_runner.calls if c["persona_label"] == "helena"]
        self.assertEqual(len(helena_calls), 2)
        r3_helena = next(e["result"] for e in res_beta["rounds"][2]["entries"] if e["member"]["id"] == "helena")
        self.assertEqual(r3_helena["_state"], "circuit_open")

        replay_lines = Path(res_beta["replay_file"]).read_text(encoding="utf-8").splitlines()
        events = [json.loads(line) for line in replay_lines]
        self.assertTrue(all(ev.get("profile") == "beta" for ev in events))
        self.assertTrue(any(ev.get("event") == "member_circuit_open" for ev in events))
        self.assertTrue(any(ev.get("event") == "workspace_snapshot" for ev in events))
        self.assertTrue(any(ev.get("telemetry", {}).get("prefix_sha256") for ev in events))

        # Ensure cumulative --resume usage deltas do not double-count across R1~R3
        class _CumulativeRunner(_BetaTestRunner):
            def __init__(self) -> None:
                super().__init__()
                self._round_seen: Dict[str, int] = {}

            async def run_turn_async(self, prompt: str, schema_path: Path, **kwargs: Any) -> Dict[str, Any]:
                kwargs.pop("locked_persona", None)
                kwargs.pop("isolated_worker", None)
                res = await super().run_turn_async(prompt, schema_path, **kwargs)
                pid = str(kwargs.get("persona_label") or "")
                n = self._round_seen.get(pid, 0) + 1
                self._round_seen[pid] = n
                res["usage"] = {
                    "input_tokens": 1000 * n,
                    "output_tokens": 200 * n,
                    "cache_read_tokens": 500,
                    "thinking_tokens": 100 * n,
                }
                res["duration_seconds"] = 10.0 * n
                res["wall_ms"] = 14000
                return res

        res_cum = asyncio.run(
            run_agy_council_async(
                topic="누적 델타 검증",
                participants=parts[:2],
                chair_id="angela",
                mood_store=mood_store,
                council_store=cstore,
                rounds=3,
                include_consensus=False,
                turn_runner=_CumulativeRunner(),
                replays_dir=self.data_dir / "replays_cum",
                retry_backoff_sec=0.0,
                profile=COUNCIL_PROFILE_BETA,
                workspace_snapshot_guard=False,
            )
        )
        # 2 members * (1000 R1 + 1000 R2 delta + 1000 R3 delta) = 6000 (not 12000!)
        self.assertEqual(res_cum["beta_metrics"]["total_input_tokens"], 6000)
        self.assertEqual(res_cum["beta_metrics"]["total_output_tokens"], 1200)
        self.assertEqual(res_cum["beta_metrics"]["total_api_duration_ms"], 60000)
        # Each member cache_read stays 500 -> delta 0 on R2/R3 -> total 1000
        self.assertEqual(res_cum["beta_metrics"]["total_cached_tokens"], 1000)

    def test_resumed_telemetry_guards_session_elapsed_pollution_and_preserves_raw_audit(self) -> None:
        # R1 normal: api_ms <= wall_ms
        r1_raw = extract_turn_telemetry(
            {"input_tokens": 18214, "output_tokens": 31, "cache_read_tokens": 13989, "thinking_tokens": 0},
            wall_ms=14873,
            api_duration_sec=10.625,
            prefix_sha256="165e423f",
        )
        t1 = compute_resumed_turn_telemetry(r1_raw, None, is_resumed=False)
        self.assertEqual(t1["api_duration_ms"], 10625)
        self.assertFalse(t1["api_duration_polluted"])
        self.assertEqual(t1["estimated_startup_ms"], 4248)
        self.assertEqual(t1["raw_cached_tokens"], 13989)

        # R2 agy --resume with peer wait gap baked into duration_seconds (delta 72776ms > wall 21836ms)
        prev = {
            "api_duration_ms": 30769,
            "input_tokens": 45482,
            "output_tokens": 4260,
            "thinking_tokens": 0,
            "cached_tokens": 26520,
        }
        r2_raw = extract_turn_telemetry(
            {"input_tokens": 91640, "output_tokens": 6301, "cache_read_tokens": 26520, "thinking_tokens": 0},
            wall_ms=21836,
            api_duration_sec=103.545,
            prefix_sha256="165e423f",
        )
        t2 = compute_resumed_turn_telemetry(r2_raw, prev, is_resumed=True)
        self.assertIsNone(t2["api_duration_ms"])
        self.assertTrue(t2["api_duration_polluted"])
        self.assertEqual(t2["session_elapsed_ms"], 103545)
        self.assertIsNone(t2["estimated_startup_ms"])
        self.assertEqual(t2["input_tokens"], 46158)
        self.assertEqual(t2["cached_tokens"], 0)
        self.assertEqual(t2["raw_cached_tokens"], 26520)
        self.assertEqual(t2["prev_cached_tokens"], 26520)

        # R3 where cumulative cache_read_tokens grows larger than delta input_tokens (real agy 1.5.31 behavior)
        r3_raw = extract_turn_telemetry(
            {"input_tokens": 41900, "output_tokens": 93, "cache_read_tokens": 58577, "thinking_tokens": 0},
            wall_ms=13326,
            api_duration_sec=44.232,
        )
        t3 = compute_resumed_turn_telemetry(
            r3_raw,
            {"api_duration_ms": 28836, "input_tokens": 36803, "output_tokens": 62, "thinking_tokens": 0, "cached_tokens": 28369},
            is_resumed=True,
        )
        self.assertIsNone(t3["api_duration_ms"])
        self.assertTrue(t3["api_duration_polluted"])
        self.assertEqual(t3["input_tokens"], 5097)
        self.assertEqual(t3["cached_tokens"], 30208)
        self.assertEqual(t3["raw_cached_tokens"], 58577)

        # E2E: polluted R2/R3 session_elapsed must NOT inflate total_api_duration_ms above total_wall_ms
        class _PollutedSessionElapsedRunner(_BetaTestRunner):
            def __init__(self) -> None:
                super().__init__()
                self._seen: Dict[str, int] = {}

            async def run_turn_async(self, prompt: str, schema_path: Path, **kwargs: Any) -> Dict[str, Any]:
                kwargs.pop("locked_persona", None)
                kwargs.pop("isolated_worker", None)
                res = await super().run_turn_async(prompt, schema_path, **kwargs)
                pid = str(kwargs.get("persona_label") or "")
                n = self._seen.get(pid, 0) + 1
                self._seen[pid] = n
                res["usage"] = {
                    "input_tokens": 20000 * n,
                    "output_tokens": 1000 * n,
                    "cache_read_tokens": 14000 * n,
                    "thinking_tokens": 500 * n,
                }
                # R1: 30s api inside 35s wall; R2: 103s elapsed (73s delta > 22s wall); R3: 150s elapsed (47s delta > 18s wall)
                res["duration_seconds"] = {1: 30.0, 2: 103.0, 3: 150.0}[n]
                res["wall_ms"] = {1: 35000, 2: 22000, 3: 18000}[n]
                return res

        parts = resolve_council_participants(self.store, requested=["angela", "helena"])
        mood_store = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir)
        cstore = CouncilStateStore(self.data_dir / "council_state.json")
        res = asyncio.run(
            run_agy_council_async(
                topic="세션 경과시간 오염 차단 검증",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=cstore,
                rounds=3,
                include_consensus=False,
                turn_runner=_PollutedSessionElapsedRunner(),
                replays_dir=self.data_dir / "replays_polluted",
                metrics_path=self.data_dir / "council_metrics_polluted.jsonl",
                retry_backoff_sec=0.0,
                profile=COUNCIL_PROFILE_BETA,
                workspace_snapshot_guard=False,
            )
        )
        bm = res["beta_metrics"]
        self.assertEqual(bm["total_wall_ms"], (35000 + 22000 + 18000) * 2)
        # Only R1 (2 valid turns * 30000ms = 60000ms) counted; 4 polluted R2/R3 turns excluded
        self.assertEqual(bm["total_api_duration_ms"], 60000)
        self.assertEqual(bm["valid_api_duration_turns"], 2)
        self.assertEqual(bm["polluted_api_duration_turns"], 4)
        self.assertLessEqual(bm["total_api_duration_ms"], bm["total_wall_ms"])
        self.assertEqual(bm["total_cached_tokens"], 14000 * 3 * 2)
        self.assertEqual(bm["total_thinking_tokens"], 500 * 3 * 2)
        self.assertEqual(bm["shifts"], {"refine": 2})

    def test_casual_replays_isolated_from_council_and_permanent_metrics_ledger(self) -> None:
        parts = resolve_council_participants(self.store, requested=["angela", "helena"])
        mood_store = PersonaMoodStore(self.data_dir / "persona_mood.json", personas_dir=self.personas_dir)
        cstore = CouncilStateStore(self.data_dir / "council_state.json")

        # 1. Run 2 formal council sessions (1 alpha, 1 beta) -> stored under data/council_replays/*.jsonl
        res_a = asyncio.run(
            run_agy_council_async(
                topic="정식 알파 안건 api_key=sk-live-1234567890abcdef1234",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=cstore,
                rounds=2,
                include_consensus=False,
                turn_runner=_BetaTestRunner(),
                retry_backoff_sec=0.0,
                profile=COUNCIL_PROFILE_ALPHA,
                workspace_snapshot_guard=False,
            )
        )
        res_b = asyncio.run(
            run_agy_council_async(
                topic="정식 베타 안건",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=cstore,
                rounds=2,
                include_consensus=False,
                turn_runner=_BetaTestRunner(),
                retry_backoff_sec=0.0,
                profile=COUNCIL_PROFILE_BETA,
                workspace_snapshot_guard=False,
            )
        )
        council_replay_a = Path(res_a["replay_file"])
        council_replay_b = Path(res_b["replay_file"])
        self.assertEqual(council_replay_a.parent, self.data_dir / "council_replays")
        self.assertEqual(council_replay_b.parent, self.data_dir / "council_replays")

        # 2. Flood casual replays past REPLAY_MAX_FILES (25 files) -> must stay in council_replays/casual/
        casual_dir = self.data_dir / "council_replays" / "casual"
        for i in range(REPLAY_MAX_FILES + 5):
            cl = CouncilReplayLogger(casual_dir, session_id=f"tea-{i}")
            cl.record("session_start", round_id=1, extra={"mode": "casual", "turn": i})

        class _CasualRunner(_BetaTestRunner):
            async def run_turn_async(self, prompt: str, schema_path: Path, **kwargs: Any) -> Dict[str, Any]:
                payload = {"speak": True, "speech": "홍차 한 잔 하시지요.", "mood": "gentle", "reply_to": "user", "escalate": False}
                return {
                    "conversation_id": "cid-casual",
                    "structured_output": payload,
                    "response": json.dumps(payload, ensure_ascii=False),
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                    "duration_seconds": 0.3,
                    "wall_ms": 400,
                }

        res_c = asyncio.run(
            run_agy_casual_async(
                topic="티타임 격리 검증",
                participants=parts,
                chair_id="angela",
                mood_store=mood_store,
                council_store=cstore,
                rounds=1,
                turn_runner=_CasualRunner(),
                reuse_session=False,
            )
        )
        casual_replay = Path(res_c["replay_file"])
        self.assertEqual(casual_replay.parent, casual_dir)
        self.assertLessEqual(len(list(casual_dir.glob("*.jsonl"))), REPLAY_MAX_FILES)

        # Formal council replay files must remain untouched in parent directory
        self.assertTrue(council_replay_a.is_file())
        self.assertTrue(council_replay_b.is_file())

        # 3. Permanent metrics ledger retains both alpha & beta summaries without leaking secrets or speeches
        metrics_file = self.data_dir / "council_metrics.jsonl"
        self.assertTrue(metrics_file.is_file())
        raw_ledger = metrics_file.read_text(encoding="utf-8")
        self.assertNotIn("sk-live-1234567890abcdef1234", raw_ledger)
        self.assertNotIn("독립 발제입니다.", raw_ledger)
        rows = load_council_metrics(metrics_file)
        self.assertEqual(len(rows), 2)
        summary = summarize_council_metrics(rows)
        self.assertEqual(summary["total_sessions"], 2)
        self.assertEqual(summary["by_profile"]["alpha"]["completed"], 1)
        self.assertEqual(summary["by_profile"]["beta"]["completed"], 1)
        self.assertEqual(summary["by_profile"]["beta"]["shifts"], {"refine": 2})
        self.assertEqual(summary["by_profile"]["beta"]["open_blockers_count"], 1)

        # 4. Snapshot guard allows both council_metrics.jsonl and council_replays/casual/*.jsonl
        repo = self.root / "repo_metrics_allow"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "init")
        snap0 = capture_workspace_snapshot(repo)
        (repo / "data" / "council_replays" / "casual").mkdir(parents=True)
        (repo / "data" / "council_replays" / "casual" / "tea.jsonl").write_text("{}\n", encoding="utf-8")
        (repo / "data" / "council_metrics.jsonl").write_text("{}\n", encoding="utf-8")
        snap1 = capture_workspace_snapshot(repo)
        diff = diff_workspace_snapshots(snap0, snap1)
        self.assertTrue(diff["clean"])
        allowed = {x["path"] for x in diff["ignored_allowed"]}
        self.assertIn("data/council_metrics.jsonl", allowed)
        self.assertIn("data/council_replays/casual/tea.jsonl", allowed)


if __name__ == "__main__":
    unittest.main()
