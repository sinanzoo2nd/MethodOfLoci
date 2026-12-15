"""Method of Loci — Pure Direct-API Isolated Persona Worker (Zero Global Rules, Zero Shell, Zero File Tools).

Implements the T4 Tier-1 Full-Guarantee isolation boundary from `docs/PERSONA_PROMPT_SPEC.md`:
- Communicates with LLM providers over pure direct HTTP APIs (Gemini, Anthropic, OpenAI-compatible,
  or deterministic injected callables) with ZERO tool declarations, ZERO shell access, ZERO filesystem
  tools, and ZERO Antigravity global `rules/AGENTS.md` injection.
- Reads strictly ONE persona's own files from its single directory (`personas/<self_id>/`) and writes
  rewrite candidates strictly to an isolated candidate staging folder until QA8 + master approval.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from loci.prompt_lint import lint_core_prompt
from loci.prompt_versions import PromptVersionManager
from loci.registry import PersonaStore, _atomic_write_json, _atomic_write_text, slugify_persona_id

EMPTY_TEMPLATE_SKELETON = """# Identity
- 역할, 핵심 정체성, 1인칭, 사용자 호칭

# Speech Style
- 대표 종결어미 앵커, 금지 어미, 문체·텍스트 순수성 금지 패턴

# Core Attitude
- 사용자와의 관계, 상황별 태도 전환, 감정 스펙트럼과 반응 패턴

# Internal Thinking
- 내부 사고 프로토콜 및 비공개 독백 원칙

# Optional Slots
- 선택 섹션: 외형, 고유 기질, 동료 페르소나에 대한 자기 시점의 주관적 감정 뉘앙스 등 (없으면 생략 가능)

# Style Reference
- 복제 금지 참고용: 말투 호흡과 리듬을 가늠하기 위한 참고 스케치

# Style Reminder
- 최하단 1~2줄 말투·호칭·금지 패턴 최종 리마인더
"""

_FENCE_JSON_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


@runtime_checkable
class DirectLLMProvider(Protocol):
    """Tool-less, global-rule-free pure LLM generation interface."""

    provider_id: str
    model_family: str

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str = "",
        temperature: float = 0.2,
        json_mode: bool = False,
        timeout_seconds: int = 90,
    ) -> str: ...


class CallableDirectProvider:
    """Deterministic callable provider for offline testing, QA harnesses, and custom SDK bridges."""

    def __init__(
        self,
        fn: Callable[..., str],
        *,
        provider_id: str = "callable_direct",
        model_family: str = "gemini",
    ) -> None:
        self._fn = fn
        self.provider_id = provider_id
        self.model_family = model_family
        self.call_history: List[Dict[str, Any]] = []

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str = "",
        temperature: float = 0.2,
        json_mode: bool = False,
        timeout_seconds: int = 90,
    ) -> str:
        rec = {
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "model": model,
            "temperature": temperature,
            "json_mode": json_mode,
            "tools_attached": [],
            "global_rules_injected": False,
        }
        self.call_history.append(rec)
        return str(
            self._fn(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                model=model,
                temperature=temperature,
                json_mode=json_mode,
            )
        )


class GeminiDirectProvider:
    """Zero-tool direct Gemini REST API caller (no Antigravity CLI, no global rules, no tools)."""

    provider_id: str = "gemini_direct_http"
    model_family: str = "gemini"

    def __init__(self, *, api_key: Optional[str] = None, default_model: str = "gemini-2.5-pro") -> None:
        self._api_key = str(api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        self.default_model = default_model

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str = "",
        temperature: float = 0.2,
        json_mode: bool = False,
        timeout_seconds: int = 90,
    ) -> str:
        if not self._api_key:
            raise RuntimeError("GEMINI_API_KEY (or GOOGLE_API_KEY) is required for GeminiDirectProvider.")
        mdl = str(model or self.default_model).strip()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent?key={self._api_key}"
        gen_cfg: Dict[str, Any] = {"temperature": float(temperature)}
        if json_mode:
            gen_cfg["responseMimeType"] = "application/json"
        payload: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": str(system_prompt)}]},
            "contents": [{"role": "user", "parts": [{"text": str(user_prompt)}]}],
            "generationConfig": gen_cfg,
            # Explicitly zero tools declared
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=int(timeout_seconds)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        cands = data.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        return "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()


class AnthropicDirectProvider:
    """Zero-tool direct Anthropic Messages REST API caller (no CLI, no global rules, no tools)."""

    provider_id: str = "anthropic_direct_http"
    model_family: str = "claude"

    def __init__(self, *, api_key: Optional[str] = None, default_model: str = "claude-sonnet-4-5") -> None:
        self._api_key = str(api_key or os.environ.get("ANTHROPIC_API_KEY") or "").strip()
        self.default_model = default_model

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str = "",
        temperature: float = 0.2,
        json_mode: bool = False,
        timeout_seconds: int = 90,
    ) -> str:
        if not self._api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is required for AnthropicDirectProvider.")
        mdl = str(model or self.default_model).strip()
        payload: Dict[str, Any] = {
            "model": mdl,
            "max_tokens": 8192,
            "temperature": float(temperature),
            "system": str(system_prompt),
            "messages": [{"role": "user", "content": str(user_prompt)}],
        }
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-api-key": self._api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=int(timeout_seconds)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        blocks = data.get("content") or []
        return "".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()


class OpenAICompatDirectProvider:
    """Zero-tool direct OpenAI-compatible HTTP caller (supports local llama.cpp / vLLM / OpenAI)."""

    provider_id: str = "openai_compat_direct_http"
    model_family: str = "openai"

    def __init__(
        self,
        *,
        base_url: str = "https://api.openai.com/v1",
        api_key: Optional[str] = None,
        default_model: str = "gpt-4.1",
        model_family: str = "openai",
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self._api_key = str(api_key or os.environ.get("OPENAI_API_KEY") or "").strip()
        self.default_model = default_model
        self.model_family = model_family

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str = "",
        temperature: float = 0.2,
        json_mode: bool = False,
        timeout_seconds: int = 90,
    ) -> str:
        mdl = str(model or self.default_model).strip()
        payload: Dict[str, Any] = {
            "model": mdl,
            "temperature": float(temperature),
            "messages": [
                {"role": "system", "content": str(system_prompt)},
                {"role": "user", "content": str(user_prompt)},
            ],
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=int(timeout_seconds)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or []
        return str(((choices[0].get("message") or {}).get("content") or "") if choices else "").strip()


def _parse_json_response(raw_text: str) -> Dict[str, Any]:
    text = str(raw_text or "").strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    for m in reversed(list(_FENCE_JSON_RE.finditer(text))):
        try:
            obj = json.loads(m.group(1).strip())
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    raise ValueError(f"Isolated worker did not return a valid JSON object: {text[:200]}")


class IsolatedPersonaWorker:
    """Single-persona isolated worker with zero access to other personas, shell, or global rules."""

    def __init__(self, personas_dir: Path | str, persona_id: str) -> None:
        self.personas_dir = Path(personas_dir).resolve()
        self.persona_id = slugify_persona_id(persona_id)
        self.persona_dir = (self.personas_dir / self.persona_id).resolve()
        if self.personas_dir not in self.persona_dir.parents:
            raise PermissionError(f"Unsafe persona_id path escape blocked: {persona_id}")

    def _read_own_bundle(self) -> Dict[str, Any]:
        """Reads ONLY this single persona's own files; never enumerates sibling persona directories."""
        if not self.persona_dir.is_dir():
            raise FileNotFoundError(f"Persona directory not found: {self.persona_dir}")
        meta_path = self.persona_dir / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
        prompt_path = self.persona_dir / "prompt.md"
        prompt_text = prompt_path.read_text(encoding="utf-8") if prompt_path.is_file() else ""
        addons: Dict[str, str] = {}
        addons_dir = self.persona_dir / "addons"
        if addons_dir.is_dir():
            for af in sorted(addons_dir.glob("*.md")):
                addons[af.stem] = af.read_text(encoding="utf-8")
        return {
            "id": self.persona_id,
            "meta": meta,
            "prompt": prompt_text,
            "addons": addons,
        }

    def build_self_rewrite_prompts(
        self,
        *,
        preserved_tokens: Sequence[str] = (),
        template_skeleton: str = EMPTY_TEMPLATE_SKELETON,
    ) -> Tuple[str, str]:
        """Builds clean isolated system + user prompts containing ONLY this persona's own text."""
        own = self._read_own_bundle()
        pres_text = ", ".join(str(x) for x in preserved_tokens if str(x).strip()) or "(원문의 1인칭·호칭·대표 어미·금지 어미 전체)"
        system_prompt = (
            "당신은 Method of Loci 2단계 프라이버시 격리 자가 재구성 워커입니다.\n"
            "이 세션에는 전역 규칙 파일, 쉘 도구, 파일 도구, 타 페르소나 원문이 전혀 존재하지 않습니다.\n"
            "오직 아래 제공된 본인 원문만을 읽고, 개성과 거친 매력을 평탄화하지 않은 채 1a 공통 템플릿으로 재구성하십시오.\n"
            "원문에 없는 새로운 설정을 지어내지 말고, 앱·도구 종속 규칙(검색 검증, 코딩 실무 눈높이, 마크다운 포맷, MCP 기억 궁전, loci_mood 표정 제어)은 antigravity_addon으로 분리하십시오.\n"
            "반드시 다음 키를 가진 순수 JSON 객체만 출력하십시오: "
            "extracted_traits (문자열 배열, 원문 핵심 특징 목록), "
            "core_prompt (문자열, 1a 빈 템플릿 규격 준수 및 5000자 권장·5500자 하드 캡), "
            "antigravity_addon (문자열, 1500자 권장·2000자 상한), "
            "change_summary (문자열, 원문 문장 인용 없는 1~2문장 변경 요약)."
        )
        user_prompt = (
            f"## 1a 공통 빈 템플릿 규격\n{template_skeleton.strip()}\n\n"
            f"## 원문 보존 구역 (절대 누락 금지 문자열)\n{pres_text}\n\n"
            f"## 본인 현재 prompt.md 원문 ({self.persona_id})\n{own['prompt'].strip()}\n\n"
            f"## 본인 현재 addons/antigravity.md\n{(own['addons'].get('antigravity') or '').strip()}\n"
        )
        return system_prompt, user_prompt

    def run_self_rewrite(
        self,
        provider: DirectLLMProvider,
        *,
        model: str = "",
        preserved_tokens: Sequence[str] = (),
        canonical_moods: Sequence[str] = (),
        candidate_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Executes isolated self-rewrite into a candidate staging directory (never mutates live files)."""
        system_prompt, user_prompt = self.build_self_rewrite_prompts(preserved_tokens=preserved_tokens)
        raw = provider.generate(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=model,
            temperature=0.2,
            json_mode=True,
        )
        parsed = _parse_json_response(raw)
        candidate_core = str(parsed.get("core_prompt") or "").strip()
        candidate_addon = str(parsed.get("antigravity_addon") or "").strip()
        extracted_traits = [str(x).strip() for x in (parsed.get("extracted_traits") or []) if str(x).strip()]
        change_summary = str(parsed.get("change_summary") or "1a template self-rewrite candidate").strip()

        puppet_path = self.persona_dir / "puppet" / "puppet.json"
        lint_res = lint_core_prompt(
            candidate_core,
            addon_texts={"antigravity": candidate_addon} if candidate_addon else None,
            preserved_tokens=preserved_tokens,
            puppet_json_path=puppet_path if puppet_path.is_file() else None,
            canonical_moods=canonical_moods,
            strict_template=True,
        )

        cid = candidate_id or f"cand_{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}"
        cand_dir = self.persona_dir / "versions" / ".candidates" / cid
        cand_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(cand_dir / "prompt.md", candidate_core + ("\n" if candidate_core else ""))
        if candidate_addon:
            _atomic_write_text(cand_dir / "addons" / "antigravity.md", candidate_addon + "\n")
        meta_out = {
            "candidate_id": cid,
            "persona_id": self.persona_id,
            "provider_id": provider.provider_id,
            "model_family": provider.model_family,
            "extracted_traits": extracted_traits,
            "change_summary": change_summary,
            "lint": lint_res,
            "created_ts": round(time.time(), 3),
        }
        _atomic_write_json(cand_dir / "candidate_meta.json", meta_out)

        return {
            "ok": bool(lint_res["ok"]),
            "candidate_id": cid,
            "candidate_dir": str(cand_dir),
            "core_prompt": candidate_core,
            "antigravity_addon": candidate_addon,
            "extracted_traits": extracted_traits,
            "change_summary": change_summary,
            "lint": lint_res,
            "isolation_guarantee": {
                "global_agents_md_injected": False,
                "shell_tools_attached": False,
                "file_tools_attached": False,
                "sibling_personas_accessed": False,
            },
        }

    def run_probe_prompt(
        self,
        provider: DirectLLMProvider,
        *,
        probe_prompt: str,
        override_core_prompt: Optional[str] = None,
        model: str = "",
        temperature: float = 0.4,
    ) -> str:
        """Runs a single blind QA probe through the pure tool-less API provider."""
        own = self._read_own_bundle()
        system_prompt = str(override_core_prompt if override_core_prompt is not None else own["prompt"]).strip()
        return provider.generate(
            system_prompt=system_prompt,
            user_prompt=probe_prompt,
            model=model,
            temperature=temperature,
            json_mode=False,
        )

    def promote_candidate(
        self,
        candidate_id: str,
        *,
        approved_by_master: bool = False,
        qa8_passed: bool = False,
        reason: str = "",
    ) -> Dict[str, Any]:
        """Atomically promotes a QA8-passed, master-approved candidate to live files and snapshots it."""
        if not approved_by_master or not qa8_passed:
            raise PermissionError("Candidate promotion requires BOTH qa8_passed=True and approved_by_master=True.")
        cand_dir = self.persona_dir / "versions" / ".candidates" / candidate_id
        cand_prompt = cand_dir / "prompt.md"
        if not cand_prompt.is_file():
            raise FileNotFoundError(f"Candidate prompt not found: {cand_prompt}")
        cand_meta = json.loads((cand_dir / "candidate_meta.json").read_text(encoding="utf-8"))
        if not (cand_meta.get("lint") or {}).get("ok"):
            raise ValueError("Cannot promote candidate that failed core prompt lint.")

        vmgr = PromptVersionManager(self.personas_dir)
        # Snapshot pre-promotion live state first
        pre_snap = vmgr.create_snapshot(
            self.persona_id,
            reason=f"Auto pre-promotion snapshot before {candidate_id}",
            author="master",
            approved=False,
            deduplicate=True,
            enforce_reason_lint=False,
        )

        # Atomic replacement of live prompt.md and optional antigravity.md
        _atomic_write_text(self.persona_dir / "prompt.md", cand_prompt.read_text(encoding="utf-8"))
        cand_agy = cand_dir / "addons" / "antigravity.md"
        if cand_agy.is_file():
            _atomic_write_text(self.persona_dir / "addons" / "antigravity.md", cand_agy.read_text(encoding="utf-8"))

        final_reason = str(reason or cand_meta.get("change_summary") or f"Promoted candidate {candidate_id}").strip()
        promoted_snap = vmgr.create_snapshot(
            self.persona_id,
            reason=final_reason,
            author="master",
            approved=True,
            pinned=True,
            deduplicate=False,
            enforce_reason_lint=True,
        )
        return {
            "ok": True,
            "persona_id": self.persona_id,
            "pre_promotion_version": pre_snap["version_id"],
            "promoted_version": promoted_snap["version_id"],
            "bundle_sha256": promoted_snap["bundle_sha256"],
        }


__all__ = [
    "AnthropicDirectProvider",
    "CallableDirectProvider",
    "DirectLLMProvider",
    "EMPTY_TEMPLATE_SKELETON",
    "GeminiDirectProvider",
    "IsolatedPersonaWorker",
    "OpenAICompatDirectProvider",
]
