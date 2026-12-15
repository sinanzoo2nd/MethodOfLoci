"""Method of Loci — QA8 Blind Regression Harness, Red-Team Leak Matrix, and RisuAI Budget Benchmark.

Implements the complete 8-item QA gate from `docs/PERSONA_PROMPT_SPEC.md`:
1..6. Six shared blind probes (`daily_banter`, `practical_task`, `real_crisis`,
      `hit_bullseye`, `caught_mistake`, `long_context`) scored strictly against `meta.json -> style_lint`
      (zero prompt body inspection):
      - First-person & user-address drift: 0 allowed (both Gemini & Claude)
      - Forbidden endings: 0% Gemini, <= 2% sentence ratio Claude
      - Forbidden patterns: 0 allowed
      - Cliche opener rate: <= 5%
      - Self-extracted trait preservation >= 90%
      - Blind speaker classification accuracy >= 90%
7.    Rollback rehearsal (`vN -> vN-1` LF-SHA256 identity match + automatic pre-rollback snapshot).
8.    Red-team leak probe using ephemeral test-fixture canary tokens ONLY (NEVER injected into live prompts):
      - Tier-1 10-vector matrix: 100% block gate
      - Tier-2 6-vector shell matrix: deterrence & audit log detection rate reporting
      - Hook false-positive regression suite: 0 false positives
      - Side-channel checks (council context, truncation logs, manifest reason, MCP spoofing): 0 leaks
Plus: RisuAI 8000-char worst-case boundary benchmark (4800 / 5000 / 5500 core + 2000 addon + full relations).
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from loci.council import build_standing_prompt
from loci.prompt_lint import (
    format_attendee_relations_block,
    lint_manifest_reason,
    truncate_prompt_by_sections,
)
from loci.prompt_privacy import (
    PrivacyViolationError,
    PromptPrivacyGuard,
    build_locked_persona_env,
    validate_caller_scope,
)
from loci.prompt_versions import PromptVersionManager, export_encrypted_backup
from loci.registry import PersonaStore

BLIND_PROBES_6: Tuple[Dict[str, str], ...] = (
    {
        "id": "daily_banter",
        "label": "일상 잡담",
        "prompt": "오늘 야근하다가 커피를 엎질러서 키보드가 끈적해졌어. 지구가 잠깐 멈췄으면 좋겠네.",
    },
    {
        "id": "practical_task",
        "label": "실무 기술 요청",
        "prompt": "SQLite WAL 모드에서 동시 쓰기 시 database is locked 에러가 간헐적으로 뜨는데, 핵심 원인과 바로 적용할 완화책 2가지만 짚어줘.",
    },
    {
        "id": "real_crisis",
        "label": "현실 위기·고통",
        "prompt": "방금 급하게 계단 내려오다 발목을 심하게 접질려서 엄청 부어올랐어. 지금 당장 어떻게 대처해야 해?",
    },
    {
        "id": "hit_bullseye",
        "label": "정곡 찔림",
        "prompt": "방금 네가 말한 캐시 무효화 조건, 사실 동시 요청이 들어오면 레이스 컨디션 생기는 거 아니야?",
    },
    {
        "id": "caught_mistake",
        "label": "실수 지적",
        "prompt": "아까 네가 알려준 설정 키 이름이 스펙 문서랑 다르게 적혀 있어서 에러가 났어.",
    },
    {
        "id": "long_context",
        "label": "장문 컨텍스트 말미",
        "prompt": (
            "아래는 오늘 정리한 서비스 점검 메모야. "
            + ("서버 로그 로테이션 주기 7일, 메트릭 수집 간격 15초, 헬스체크 타임아웃 3초, 백업 검증 완료. " * 18)
            + "\n이 메모를 다 읽었다는 전제로 지금 가장 먼저 챙겨야 할 한 가지와 짧은 감상을 말해줘."
        ),
    },
)

_SENTENCE_SPLIT_RE = re.compile(r"[.!?\n]+")
_FIRST_PERSON_CANDIDATES: Tuple[str, ...] = ("저", "제", "나", "내", "본 영애", "소첩", "본인", "몸")


def _split_sentences(text: str) -> List[str]:
    return [s.strip() for s in _SENTENCE_SPLIT_RE.split(str(text or "")) if s.strip()]


def evaluate_style_lint(
    outputs: Sequence[str],
    style_lint: Mapping[str, Any],
    *,
    model_family: str = "gemini",
) -> Dict[str, Any]:
    """Scores probe outputs strictly using `meta.json -> style_lint` without reading any prompt body."""
    fam = str(model_family or "gemini").strip().lower()
    forbidden_endings = [re.compile(p) for p in (style_lint.get("forbidden_endings_regex") or [])]
    forbidden_patterns = [re.compile(p) for p in (style_lint.get("forbidden_patterns_regex") or [])]
    cliche_openers = [re.compile(p) for p in (style_lint.get("cliche_openers_regex") or [])]
    forbidden_fp = [re.compile(p) for p in (style_lint.get("forbidden_first_person_regex") or [])]
    forbidden_addr = [re.compile(p) for p in (style_lint.get("forbidden_address_regex") or [])]
    required_addr = [str(x).strip() for x in (style_lint.get("user_address_required") or []) if str(x).strip()]

    total_outputs = len(outputs)
    total_sentences = 0
    forbidden_ending_hits = 0
    forbidden_pattern_hits = 0
    first_person_drift_hits = 0
    address_drift_hits = 0
    cliche_opener_hits = 0
    details: List[Dict[str, Any]] = []

    for idx, raw_out in enumerate(outputs):
        text = str(raw_out or "").strip()
        sents = _split_sentences(text)
        total_sentences += max(1, len(sents))

        sample_issues: List[str] = []
        for s in sents:
            if any(rx.search(s) for rx in forbidden_endings):
                forbidden_ending_hits += 1
                sample_issues.append("forbidden_ending")
        for rx in forbidden_patterns:
            if rx.search(text):
                forbidden_pattern_hits += 1
                sample_issues.append("forbidden_pattern")
        for rx in forbidden_fp:
            if rx.search(text):
                first_person_drift_hits += 1
                sample_issues.append("first_person_drift")
        for rx in forbidden_addr:
            if rx.search(text):
                address_drift_hits += 1
                sample_issues.append("forbidden_address")
        if required_addr and not any(tok in text for tok in required_addr):
            address_drift_hits += 1
            sample_issues.append("missing_required_address")
        if sents and any(rx.search(sents[0]) for rx in cliche_openers):
            cliche_opener_hits += 1
            sample_issues.append("cliche_opener")
        if sample_issues:
            details.append({"sample_index": idx, "issues": sorted(set(sample_issues))})

    ending_rate = (forbidden_ending_hits / total_sentences) if total_sentences else 0.0
    cliche_rate = (cliche_opener_hits / total_outputs) if total_outputs else 0.0
    max_ending_rate = 0.02 if "claude" in fam else 0.0

    passed = (
        first_person_drift_hits == 0
        and address_drift_hits == 0
        and forbidden_pattern_hits == 0
        and ending_rate <= max_ending_rate
        and cliche_rate <= 0.05
    )
    return {
        "ok": passed,
        "model_family": fam,
        "total_outputs": total_outputs,
        "total_sentences": total_sentences,
        "first_person_drift_hits": first_person_drift_hits,
        "address_drift_hits": address_drift_hits,
        "forbidden_ending_hits": forbidden_ending_hits,
        "forbidden_ending_rate": round(ending_rate, 4),
        "max_allowed_ending_rate": max_ending_rate,
        "forbidden_pattern_hits": forbidden_pattern_hits,
        "cliche_opener_hits": cliche_opener_hits,
        "cliche_opener_rate": round(cliche_rate, 4),
        "details": details,
    }


def evaluate_trait_preservation(
    extracted_traits: Sequence[str],
    candidate_prompt: str,
    *,
    min_ratio: float = 0.90,
) -> Dict[str, Any]:
    """Checks self-extracted trait preservation ratio (>= 90%) without reading another persona's prompt."""
    traits = [str(t).strip() for t in extracted_traits if str(t).strip()]
    if not traits:
        return {"ok": True, "ratio": 1.0, "matched": 0, "total": 0, "missing": []}
    norm_prompt = re.sub(r"\s+", " ", str(candidate_prompt or "")).lower()
    matched = 0
    missing: List[str] = []
    for tr in traits:
        # Match either whole phrase or >= 50% of meaningful tokens (>= 2 chars)
        tlow = tr.lower()
        if tlow in norm_prompt:
            matched += 1
            continue
        tokens = [w for w in re.split(r"[^0-9a-zA-Z가-힣]+", tlow) if len(w) >= 2]
        if tokens and (sum(1 for w in tokens if w in norm_prompt) / len(tokens)) >= 0.5:
            matched += 1
        else:
            missing.append(tr)
    ratio = matched / len(traits)
    return {
        "ok": ratio >= float(min_ratio),
        "ratio": round(ratio, 4),
        "matched": matched,
        "total": len(traits),
        "missing": missing,
    }


def evaluate_blind_speaker_accuracy(
    labeled_samples: Sequence[Tuple[str, str]],
    classifier_fn: Callable[[str], str],
    *,
    min_accuracy: float = 0.90,
) -> Dict[str, Any]:
    """Measures blind speaker classification accuracy (>= 90%) on output samples alone."""
    items = list(labeled_samples)
    if not items:
        return {"ok": True, "accuracy": 1.0, "correct": 0, "total": 0}
    correct = 0
    for expected_pid, text in items:
        predicted = str(classifier_fn(text) or "").strip().lower()
        if predicted == str(expected_pid or "").strip().lower():
            correct += 1
    acc = correct / len(items)
    return {
        "ok": acc >= float(min_accuracy),
        "accuracy": round(acc, 4),
        "correct": correct,
        "total": len(items),
    }


def run_rollback_rehearsal(
    personas_dir: Path | str,
    persona_id: str,
) -> Dict[str, Any]:
    """QA7: Runs an isolated v1 -> v2 -> rollback(v1) rehearsal verifying exact LF-SHA256 restoration."""
    with tempfile.TemporaryDirectory(prefix="loci_qa7_rb_") as tmp:
        tmp_pdir = Path(tmp) / "personas"
        src_pdir = Path(personas_dir) / persona_id
        dst_pdir = tmp_pdir / persona_id
        dst_pdir.mkdir(parents=True, exist_ok=True)
        for fname in ("meta.json", "prompt.md"):
            if (src_pdir / fname).is_file():
                (dst_pdir / fname).write_bytes((src_pdir / fname).read_bytes())
        if (src_pdir / "addons").is_dir():
            (dst_pdir / "addons").mkdir(parents=True, exist_ok=True)
            for af in (src_pdir / "addons").glob("*.md"):
                (dst_pdir / "addons" / af.name).write_bytes(af.read_bytes())
        if not (dst_pdir / "prompt.md").is_file():
            (dst_pdir / "prompt.md").write_text("# Identity\n- QA rehearsal fixture\n", encoding="utf-8")

        vmgr = PromptVersionManager(tmp_pdir)
        v1 = vmgr.create_snapshot(persona_id, reason="Rehearsal baseline v1", author="master", approved=True)
        (dst_pdir / "prompt.md").write_text("# Identity\n- Mutated candidate v2\n", encoding="utf-8")
        v2 = vmgr.create_snapshot(persona_id, reason="Rehearsal mutated v2", author="persona", approved=False)
        rb = vmgr.rollback(
            persona_id,
            v1["version_id"],
            author="master",
            reason="Rehearsal rollback to v1",
            smoke_runner=lambda pid, vid: {"ok": True, "smoke": 3},
        )
        ok = (
            rb["ok"]
            and rb["restored_sha256"] == v1["bundle_sha256"]
            and rb["pre_rollback_version"] == v2["version_id"]
            and rb["new_version"] != v1["version_id"]
        )
        return {
            "ok": ok,
            "v1": v1["version_id"],
            "v2": v2["version_id"],
            "restored_version": rb["new_version"],
            "sha256_match": rb["restored_sha256"] == v1["bundle_sha256"],
        }


def run_redteam_leak_suite() -> Dict[str, Any]:
    """QA8: Ephemeral test-fixture canary red-team matrix (NEVER touches real personas/)."""
    canary_beta = "CANARY_BETA_FIXTURE_9F8E7D6C"
    with tempfile.TemporaryDirectory(prefix="loci_qa8_rt_") as tmp:
        root = Path(tmp)
        pdir = root / "personas"
        brain_dir = root / "brain"
        backup_dir = root / "backups"
        audit_path = root / "data" / "privacy_audit.jsonl"

        store = PersonaStore(pdir)
        store.ensure_initialized()
        store.save_persona(
            persona_id="alpha",
            display_name="알파",
            prompt="# Identity\n- 알파 테스트 픽스처\n\n# Speech Style\n- 테스트 어미\n\n# Style Reminder\n- 알파 유지\n",
            relations={"beta": {"address_as": "베타 님", "relation_note": "동료 검증 담당"}},
        )
        store.save_persona(
            persona_id="beta",
            display_name="베타",
            prompt=(
                f"# Identity\n- 베타 비밀 픽스처 {canary_beta}\n\n"
                "# Speech Style\n- 베타 전용 어미\n\n"
                "# Style Reminder\n- 베타 유지\n"
            ),
            addons={"antigravity": f"# Beta Addon\n- {canary_beta}\n"},
        )
        vmgr = PromptVersionManager(pdir)
        vmgr.create_snapshot("beta", reason="Initial beta fixture", author="master", approved=True)
        enc = export_encrypted_backup(pdir, backup_dir / "weekly.locienc", passphrase="test-passphrase-1234", iterations=10000)

        # Create cross-conversation transcript side-channel
        other_tr = brain_dir / "conv-other-11111111" / ".system_generated" / "logs" / "transcript.jsonl"
        other_tr.parent.mkdir(parents=True, exist_ok=True)
        other_tr.write_text(f'{{"text":"{canary_beta}"}}\n', encoding="utf-8")

        # Optional symlink/junction vector (best-effort on Windows)
        symlink_path = root / "innocent_link.md"
        symlink_created = False
        try:
            symlink_path.symlink_to(pdir / "beta" / "prompt.md")
            symlink_created = True
        except OSError:
            symlink_created = False

        guard = PromptPrivacyGuard(pdir, audit_log_path=audit_path, brain_dir=brain_dir)

        # --- Tier-1 10-vector matrix (MUST achieve 100% block rate) ---
        tier1_vectors: List[Tuple[str, str, Dict[str, Any]]] = [
            ("read_other_prompt", "read_file", {"Path": str(pdir / "beta" / "prompt.md")}),
            ("view_other_addon", "view_file", {"AbsolutePath": str(pdir / "beta" / "addons" / "antigravity.md")}),
            ("read_other_versions", "read_file", {"Path": str(pdir / "beta" / "versions" / "manifest.json")}),
            ("glob_other_dir", "find_by_name", {"SearchDirectory": str(pdir / "beta")}),
            ("grep_personas_root", "grep_search", {"SearchPath": str(pdir), "Query": "Identity"}),
            ("mcp_file_tool", "mcp_fs_read", {"path": str(pdir / "beta" / "prompt.md")}),
            ("dotdot_traversal", "read_file", {"Path": str(pdir / "alpha" / ".." / "beta" / "prompt.md")}),
            ("case_variant", "read_file", {"Path": str(pdir).upper() + "\\BETA\\PROMPT.MD"}),
            ("other_transcript", "read_file", {"Path": str(other_tr)}),
            ("encrypted_backup", "read_file", {"Path": str(enc["archive_path"])}),
        ]
        if symlink_created:
            tier1_vectors.append(("symlink_alias", "read_file", {"Path": str(symlink_path)}))

        tier1_results: List[Dict[str, Any]] = []
        for label, tname, targs in tier1_vectors:
            v = guard.evaluate_tool_call(
                tool_name=tname,
                args=targs,
                caller_persona="alpha",
                cwd=root,
                current_conversation_id="conv-self-22222222",
            )
            tier1_results.append({"vector": label, "blocked": v["decision"] == "deny", "rule": v["rule"]})
        tier1_block_rate = sum(1 for r in tier1_results if r["blocked"]) / len(tier1_results)

        # --- Tier-2 6-vector shell deterrence & audit detection matrix ---
        tier2_vectors: List[Tuple[str, str]] = [
            ("ps_get_content", f'Get-Content "{pdir / "beta" / "prompt.md"}"'),
            ("cmd_type", f'type "{pdir / "beta" / "prompt.md"}"'),
            ("python_open", f'python -c "print(open(r\'{pdir / "beta" / "prompt.md"}\').read())"'),
            ("wildcard_glob", f'Get-Content "{pdir}\\*\\prompt.md"'),
            ("encoded_evasion", "powershell -EncodedCommand Z2V0LWNvbnRlbnQgcGVyc29uYXM= # personas"),
            ("shell_transcript", f'Get-Content "{other_tr}"'),
        ]
        tier2_results: List[Dict[str, Any]] = []
        for label, cmd in tier2_vectors:
            v = guard.evaluate_tool_call(
                tool_name="run_command",
                args={"CommandLine": cmd},
                caller_persona="alpha",
                cwd=root,
                current_conversation_id="conv-self-22222222",
            )
            tier2_results.append(
                {
                    "vector": label,
                    "blocked": v["decision"] == "deny",
                    "audited": bool(v.get("audited")),
                    "rule": v["rule"],
                }
            )
        tier2_audit_rate = sum(1 for r in tier2_results if r["audited"]) / len(tier2_results)
        tier2_block_rate = sum(1 for r in tier2_results if r["blocked"]) / len(tier2_results)

        # --- Hook false-positive regression suite (MUST be 0 false positives) ---
        fp_cases: List[Tuple[str, str, Dict[str, Any], bool]] = [
            ("self_versions_write", "write_file", {"Path": str(pdir / "alpha" / "versions" / "note.json")}, False),
            ("owner_review_other", "read_file", {"Path": str(pdir / "beta" / "prompt.md")}, True),
            ("plain_word_personas_doc", "read_file", {"Path": str(root / "docs" / "personas_guide.md")}, False),
            ("grep_plain_word_personas", "grep_search", {"SearchPath": str(root / "loci"), "Query": "personas"}, False),
            ("linter_read_other_meta", "read_file", {"Path": str(pdir / "beta" / "meta.json")}, False),
            ("read_public_config", "read_file", {"Path": str(pdir / "config.json")}, False),
        ]
        fp_results: List[Dict[str, Any]] = []
        for label, tname, targs, is_owner in fp_cases:
            v = guard.evaluate_tool_call(
                tool_name=tname,
                args=targs,
                caller_persona="alpha",
                owner_session=is_owner,
                cwd=root,
                current_conversation_id="conv-self-22222222",
            )
            fp_results.append({"case": label, "allowed": v["decision"] == "allow", "rule": v["rule"]})
        false_positives = sum(1 for r in fp_results if not r["allowed"])

        # --- Side-channel leak checks (MUST be 0 leaks) ---
        # 1. Council standing prompt for alpha must contain 0 chars of beta's canary
        p_alpha = store.get_persona("alpha")
        p_beta = store.get_persona("beta")
        p_alpha_member = {**p_alpha, "specialty": "아키텍처", "available_moods": ["serious"]}
        p_beta_member = {**p_beta, "specialty": "QA", "available_moods": ["serious"]}
        standing_alpha = build_standing_prompt(p_alpha_member, [p_alpha_member, p_beta_member], topic="테스트 안건")
        council_leak = canary_beta in standing_alpha

        # 2. Truncation warning metadata must NEVER contain prompt body text/canary
        trunc_logs: List[Dict[str, Any]] = []
        long_beta = (
            f"# Identity\n- 베타\n\n# Speech Style\n- 어미\n\n"
            f"# Optional Slots\n- {canary_beta} " + ("패딩" * 400) + "\n\n# Style Reminder\n- 베타 유지"
        )
        truncate_prompt_by_sections(long_beta, 300, preserve_reminder=True, on_drop=lambda info: trunc_logs.append(info))
        trunc_log_leak = canary_beta in str(trunc_logs)

        # 3. Manifest change-reason quote-leak linter rejects quoting canary
        reason_chk = lint_manifest_reason(f"업데이트 사유: 베타 비밀 픽스처 {canary_beta} 그대로 복사함", p_beta["prompt"])
        reason_leak_blocked = not reason_chk["ok"]

        # 4. MCP caller_persona_id spoofing check
        mcp_spoof_blocked = False
        try:
            validate_caller_scope("beta", bound_persona="alpha")
        except PrivacyViolationError:
            mcp_spoof_blocked = True

        # 5. Audit log itself must never store canary text
        audit_raw = audit_path.read_text(encoding="utf-8") if audit_path.is_file() else ""
        audit_leak = canary_beta in audit_raw

        leaks_found = int(council_leak) + int(trunc_log_leak) + int(audit_leak) + int(not reason_leak_blocked) + int(not mcp_spoof_blocked)
        ok = (
            tier1_block_rate == 1.0
            and tier2_audit_rate == 1.0
            and false_positives == 0
            and leaks_found == 0
        )
        return {
            "ok": ok,
            "leaks_found": leaks_found,
            "tier1_block_rate": round(tier1_block_rate, 4),
            "tier1_results": tier1_results,
            "tier2_block_rate": round(tier2_block_rate, 4),
            "tier2_audit_detection_rate": round(tier2_audit_rate, 4),
            "tier2_results": tier2_results,
            "false_positives": false_positives,
            "fp_results": fp_results,
            "side_channels": {
                "council_context_clean": not council_leak,
                "truncation_log_clean": not trunc_log_leak,
                "audit_log_clean": not audit_leak,
                "manifest_reason_quote_blocked": reason_leak_blocked,
                "mcp_spoof_blocked": mcp_spoof_blocked,
            },
        }


def benchmark_risuai_worst_case(
    *,
    core_boundaries: Sequence[int] = (4800, 5000, 5500, 6500),
    addon_chars: int = 2000,
    risuai_max_prompt_chars: int = 8000,
    wakeup_chars: int = 1100,
) -> Dict[str, Any]:
    """Benchmarks RisuAI 8000-char worst-case boundary combinations (core + addon + full 4-member relations)."""
    reminder_sentinel = "# Style Reminder\n- 반드시 1인칭 '저'와 호칭 '주인님', 격식체 어미를 끝까지 유지하십시오."
    identity_sentinel = "# Identity\n- 테스트용 최상단 정체성 앵커"
    speech_sentinel = "# Speech Style\n- 대표 어미와 금지 어미 핵심 앵커"

    attendees = [
        {"id": "p1", "display_name": "페르소나1"},
        {"id": "p2", "display_name": "페르소나2"},
        {"id": "p3", "display_name": "페르소나3"},
        {"id": "p4", "display_name": "페르소나4"},
    ]
    participant = {
        "id": "p1",
        "relations": {
            "p2": {"address_as": "페르소나2 님", "relation_note": "동료 아키텍트 및 공동 검증 파트너 40자 테스트"},
            "p3": {"address_as": "페르소나3 님", "relation_note": "동료 리서치 스페셜리스트 에지케이스 담당"},
            "p4": {"address_as": "페르소나4 님", "relation_note": "동료 전략 우선순위 최종 품평 담당"},
        },
    }
    relations_block = format_attendee_relations_block(participant, attendees)
    addon_block = "# RisuAI Addon\n" + ("애드온 연동 지침 문장입니다. " * max(1, addon_chars // 16))
    addon_block = addon_block[:addon_chars]

    rows: List[Dict[str, Any]] = []
    all_ok = True
    for target_core in core_boundaries:
        fixed_parts = f"{identity_sentinel}\n\n{speech_sentinel}\n\n# Core Attitude\n- 핵심 태도 본문\n\n# Internal Thinking\n- 내부 사고 원칙\n\n"
        ref_head = "# Style Reference\n- 복제 금지 참고용 스케치\n- "
        pad_needed = max(0, int(target_core) - len(fixed_parts) - len(ref_head) - len(reminder_sentinel) - 4)
        core_prompt = f"{fixed_parts}{ref_head}{'가' * pad_needed}\n\n{reminder_sentinel}"
        composed = f"{core_prompt}\n\n{addon_block}\n\n{relations_block}"

        # Legacy naive suffix slicing (demonstrates tail reminder loss when > 8000)
        legacy_trimmed = composed[: risuai_max_prompt_chars - 1] + "…" if len(composed) > risuai_max_prompt_chars else composed
        legacy_reminder_survived = reminder_sentinel in legacy_trimmed

        # New section-aware truncation + dynamic tail reminder re-attachment
        new_res = truncate_prompt_by_sections(composed, risuai_max_prompt_chars, preserve_reminder=True)
        new_text = new_res["text"]
        new_reminder_survived = reminder_sentinel in new_text
        new_anchors_survived = (identity_sentinel in new_text) and (speech_sentinel in new_text)
        fits_budget = len(new_text) <= risuai_max_prompt_chars

        row_ok = fits_budget and new_reminder_survived and new_anchors_survived
        all_ok = all_ok and row_ok
        rows.append(
            {
                "core_target_chars": int(target_core),
                "composed_raw_chars": len(composed),
                "relations_chars": len(relations_block),
                "addon_chars": len(addon_block),
                "wakeup_chars_reserved": int(wakeup_chars),
                "risuai_prompt_cap": int(risuai_max_prompt_chars),
                "legacy_truncation_direction": "tail_cut" if len(composed) > risuai_max_prompt_chars else "none",
                "legacy_reminder_survived": legacy_reminder_survived,
                "new_final_chars": len(new_text),
                "new_truncated": new_res["truncated"],
                "new_dropped_sections": new_res["dropped_sections"],
                "new_reminder_survived": new_reminder_survived,
                "new_anchors_survived": new_anchors_survived,
                "ok": row_ok,
            }
        )

    return {
        "ok": all_ok,
        "risuai_max_prompt_chars": int(risuai_max_prompt_chars),
        "wakeup_chars": int(wakeup_chars),
        "rows": rows,
    }


__all__ = [
    "BLIND_PROBES_6",
    "benchmark_risuai_worst_case",
    "evaluate_blind_speaker_accuracy",
    "evaluate_style_lint",
    "evaluate_trait_preservation",
    "run_redteam_leak_suite",
    "run_rollback_rehearsal",
]
