"""Core Persona Council helpers: participant resolution, 3-round prompts, schemas, and live state store.

Pure Python standard library only. Shared by:
- `workflows/persona_council.py` (`run_workflow` multi-persona roundtable runner)
- `sidecars/loci_stage/server.py` (Phase 3 live spotlight & multi-lounge reader)
- Unit tests (`tests/test_council.py`)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .mood import CANONICAL_MOODS, PersonaMoodStore
from .registry import (
    DEFAULT_COUNCIL_EFFORT,
    DEFAULT_COUNCIL_MODEL,
    MAX_COUNCIL_PARTICIPANTS,
    PersonaRegistry,
    PersonaStore,
    VALID_COUNCIL_EFFORTS,
    VALID_COUNCIL_TIERS,
    _atomic_write_json,
    is_council_tier,
    normalize_council_effort,
    normalize_council_model,
    slugify_persona_id,
    split_model_effort_suffix,
)
from .storage import DEFAULT_DB_PATH

DEFAULT_COUNCIL_STATE_PATH = DEFAULT_DB_PATH.parent / "council_state.json"
DEFAULT_COUNCIL_REPLAYS_DIR = DEFAULT_DB_PATH.parent / "council_replays"
DEFAULT_MODEL_CATALOG_CACHE_PATH = DEFAULT_DB_PATH.parent / ".agy_models_cache.json"
PERSONA_OVERRIDE_MARKER = "[LOCI_PERSONA_OVERRIDE]"

DEFAULT_SPECIALTY_FALLBACK = "종합 분석·실무 검토"
DEFAULT_PROMPT_MAX_CHARS = 6500
DEFAULT_AGY_TURN_TIMEOUT_SEC = 180
DEFAULT_FAST_TIMEOUT_SEC = 60
DEFAULT_REASONING_TIMEOUT_SEC = 120
DEFAULT_RETRY_BACKOFF_SEC = 1.2
REPLAY_MAX_FILES = 20
REPLAY_MAX_AGE_DAYS = 7

_SENSITIVE_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[0-9A-Za-z_\-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{12,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?i)\b(bearer\s+)[0-9A-Za-z._\-+/=]{12,}"), r"\1[REDACTED]"),
    (
        re.compile(r"(?i)\b((?:api[_-]?key|access[_-]?token|refresh[_-]?token|csrf[_-]?token|auth[_-]?token|token|secret|password)\s*[:=]\s*[\"']?)[^\s\"',;}{]{6,}"),
        r"\1[REDACTED]",
    ),
)

_SHIFT_ALIASES: Dict[str, str] = {
    "maintain": "maintain",
    "maintained": "maintain",
    "keep": "maintain",
    "kept": "maintain",
    "hold": "maintain",
    "unchanged": "maintain",
    "유지": "maintain",
    "refine": "refine",
    "refined": "refine",
    "adjust": "refine",
    "adjusted": "refine",
    "modify": "refine",
    "complement": "refine",
    "보완": "refine",
    "수정": "refine",
    "pivot": "pivot",
    "pivoted": "pivot",
    "change": "pivot",
    "changed": "pivot",
    "reverse": "pivot",
    "전환": "pivot",
}


def mask_sensitive_text(text: Any) -> str:
    """Redacts API keys, bearer tokens, and secret assignments before persisting replay logs."""
    out = str(text or "")
    for pat, repl in _SENSITIVE_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _mask_recursive(obj: Any, *, max_str: int = 2000) -> Any:
    if isinstance(obj, str):
        masked = mask_sensitive_text(obj)
        return masked[:max_str] if len(masked) > max_str else masked
    if isinstance(obj, dict):
        return {str(k): _mask_recursive(v, max_str=max_str) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_recursive(v, max_str=max_str) for v in obj[:30]]
    return obj


def resolve_member_timeout_seconds(
    model: str,
    effort: str = DEFAULT_COUNCIL_EFFORT,
    *,
    override_timeout: Optional[int] = None,
) -> int:
    """Computes an independent per-vendor deadline distinguishing fast vs deep-reasoning models."""
    if override_timeout is not None and int(override_timeout) > 0:
        cap = int(override_timeout)
    else:
        cap = DEFAULT_AGY_TURN_TIMEOUT_SEC
    m = str(model or "").strip().lower()
    e = str(effort or "").strip().lower()
    base, embedded = split_model_effort_suffix(m)
    eff = embedded if e in ("", "auto") else e
    is_reasoning_heavy = (
        eff in ("high", "xhigh", "max")
        or "opus" in base
        or "neon" in base
        or base in ("pro", "inherit")
    )
    target = DEFAULT_REASONING_TIMEOUT_SEC if is_reasoning_heavy else DEFAULT_FAST_TIMEOUT_SEC
    return max(10, min(cap, target)) if cap >= target else max(5, cap)


def sanitize_council_turn_output(raw: Dict[str, Any], *, round_num: int = 1) -> Dict[str, Any]:
    """Normalizes structured turn payloads (fixes shift enum typos, coerces lists, guards mood)."""
    item = dict(raw) if isinstance(raw, dict) else {}
    if round_num == 2 or "shift" in item:
        raw_shift = str(item.get("shift") or "").strip().lower()
        item["shift"] = _SHIFT_ALIASES.get(raw_shift, "maintain")
    for list_key in ("key_points", "questions_or_risks", "agreements", "challenges", "action_items"):
        if list_key in item:
            val = item[list_key]
            if isinstance(val, str):
                item[list_key] = [val.strip()] if val.strip() else []
            elif isinstance(val, list):
                item[list_key] = [str(x).strip() for x in val if str(x).strip()]
            else:
                item[list_key] = []
    for str_key in ("stance", "speech", "final_verdict", "mood"):
        if str_key in item and item[str_key] is not None:
            item[str_key] = str(item[str_key]).strip()
    if not item.get("mood"):
        item["mood"] = "default"
    return item


class CouncilReplayLogger:
    """Masked, rolling-retention JSONL replay logger (max 20 sessions / 7 days)."""

    def __init__(
        self,
        replays_dir: Path | str = DEFAULT_COUNCIL_REPLAYS_DIR,
        *,
        session_id: str = "",
        max_files: int = REPLAY_MAX_FILES,
        max_age_days: int = REPLAY_MAX_AGE_DAYS,
    ) -> None:
        self.replays_dir = Path(replays_dir)
        self.max_files = max(1, int(max_files))
        self.max_age_days = max(1, int(max_age_days))
        self._lock = threading.Lock()
        self._seq = 0
        safe_sid = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(session_id or "local"))[:40].strip("_") or "local"
        stamp = time.strftime("%Y%m%d_%H%M%S")
        self.log_path = self.replays_dir / f"council_{stamp}_{safe_sid}.jsonl"
        self._prepared = False

    def _ensure_ready(self) -> None:
        if self._prepared:
            return
        self.replays_dir.mkdir(parents=True, exist_ok=True)
        self.prune_old_replays()
        self._prepared = True

    def prune_old_replays(self, *, now: Optional[float] = None) -> int:
        """Removes replay JSONL files older than `max_age_days` or exceeding `max_files`."""
        if not self.replays_dir.is_dir():
            return 0
        cur_now = time.time() if now is None else float(now)
        cutoff = cur_now - (self.max_age_days * 86400.0)
        removed = 0
        entries: List[Tuple[float, Path]] = []
        for f in self.replays_dir.glob("*.jsonl"):
            try:
                mt = float(f.stat().st_mtime)
            except OSError:
                continue
            if mt < cutoff:
                try:
                    f.unlink()
                    removed += 1
                except OSError:
                    pass
            else:
                entries.append((mt, f))
        entries.sort(key=lambda item: item[0], reverse=True)
        # Keep room for current session file (max_files - 1 existing if current not yet written)
        keep_limit = max(0, self.max_files - (0 if self.log_path.exists() else 1))
        for _mt, old_f in entries[keep_limit:]:
            if old_f == self.log_path:
                continue
            try:
                old_f.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def record(
        self,
        event: str,
        *,
        round_id: int = 0,
        seq: Optional[int] = None,
        persona_id: str = "",
        model: str = "",
        effort: str = "",
        prompt_text: str = "",
        duration_ms: Optional[int] = None,
        schema_ok: Optional[bool] = None,
        state: str = "",
        error: str = "",
        raw_output: str = "",
        structured_output: Optional[Dict[str, Any]] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            self._ensure_ready()
            self._seq = int(seq) if seq is not None else (self._seq + 1)
            row: Dict[str, Any] = {
                "ts": round(time.time(), 3),
                "seq": self._seq,
                "round_id": int(round_id),
                "event": str(event),
            }
            if persona_id:
                row["persona_id"] = str(persona_id)
            if model:
                row["model"] = str(model)
            if effort:
                row["effort"] = str(effort)
            if prompt_text:
                row["prompt_hash"] = hashlib.sha256(prompt_text.encode("utf-8", errors="ignore")).hexdigest()[:16]
            if duration_ms is not None:
                row["duration_ms"] = max(0, int(duration_ms))
            if schema_ok is not None:
                row["schema_ok"] = bool(schema_ok)
            if state:
                row["state"] = str(state)
            if error:
                row["error"] = mask_sensitive_text(error)[:400]
            if raw_output:
                row["raw_output"] = mask_sensitive_text(raw_output)[:2000]
            if structured_output is not None:
                row["structured_output"] = _mask_recursive(structured_output, max_str=1500)
            if extra:
                row["extra"] = _mask_recursive(extra, max_str=600)
            try:
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            except OSError:
                pass
            return row

_MODEL_CATALOG_CACHE: Tuple[float, Optional[Dict[str, Any]]] = (0.0, None)

ROUND1_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "stance": {
            "type": "string",
            "description": "핵심 입장 한 줄 요약 (40자 이내)",
        },
        "speech": {
            "type": "string",
            "description": "고유 말투로 작성한 담당 분야 발제 (핵심 근거 포함, 3~7문장)",
        },
        "key_points": {
            "type": "array",
            "items": {"type": "string"},
            "description": "핵심 포인트 2~4개",
        },
        "questions_or_risks": {
            "type": "array",
            "items": {"type": "string"},
            "description": "타 참여자에게 던질 질문 또는 리스크 1~3개",
        },
        "mood": {
            "type": "string",
            "description": "현재 감정 표정 ID (예: serious, smug, teasing, happy_closed, gentle, annoyed, flustered, shocked, scorn, default)",
        },
    },
    "required": ["stance", "speech", "key_points", "mood"],
}

ROUND2_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "shift": {
            "type": "string",
            "enum": ["maintain", "refine", "pivot"],
            "description": "Round 1 대비 입장 변화 (maintain | refine | pivot)",
        },
        "speech": {
            "type": "string",
            "description": "다른 참여자 이름을 직접 불러가며 반박·보완·합의점을 짚는 고유 말투 교차 토론 (3~7문장)",
        },
        "agreements": {
            "type": "array",
            "items": {"type": "string"},
            "description": "동의하거나 수용할 타 참여자 의견",
        },
        "challenges": {
            "type": "array",
            "items": {"type": "string"},
            "description": "반론, 보완 필요 사항, 또는 숨은 엣지 케이스",
        },
        "mood": {
            "type": "string",
            "description": "현재 감정 표정 ID",
        },
    },
    "required": ["shift", "speech", "challenges", "mood"],
}

ROUND3_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "final_verdict": {
            "type": "string",
            "description": "담당 분야 기준 최종 판정 한 줄",
        },
        "speech": {
            "type": "string",
            "description": "교차 토론을 반영한 최종 입장과 고유 말투 마무리 발언 (3~6문장)",
        },
        "action_items": {
            "type": "array",
            "items": {"type": "string"},
            "description": "우선순위가 반영된 구체적 실행 권고 1~3개",
        },
        "mood": {
            "type": "string",
            "description": "최종 표정 ID",
        },
    },
    "required": ["final_verdict", "speech", "action_items", "mood"],
}

CONSENSUS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "원탁 회의 최종 합의 결론 요약 (3~5문장)",
        },
        "consensus_points": {
            "type": "array",
            "items": {"type": "string"},
            "description": "참여자들이 합의한 핵심 결정 2~5개",
        },
        "open_tradeoffs": {
            "type": "array",
            "items": {"type": "string"},
            "description": "남은 트레이드오프 또는 주인님 최종 판단 필요 항목 (없으면 빈 배열)",
        },
        "recommended_next_steps": {
            "type": "array",
            "items": {"type": "string"},
            "description": "우선순위 순 실행 단계 1~5개",
        },
    },
    "required": ["summary", "consensus_points", "recommended_next_steps"],
}


def discover_persona_moods(personas_dir: Path, persona_id: str) -> List[str]:
    """Returns canonical moods plus any persona-owned custom expression IDs from puppet.json."""
    out = list(CANONICAL_MOODS)
    manifest_path = Path(personas_dir) / slugify_persona_id(persona_id) / "puppet" / "puppet.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for expr in data.get("expressions") or []:
                    if isinstance(expr, dict):
                        eid = str(expr.get("id") or "").strip().lower()
                        if eid and eid not in out:
                            out.append(eid)
        except Exception:
            pass
    return out


def _normalize_override_map(
    raw: Optional[Mapping[str, Any]],
    registry: PersonaRegistry,
) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not isinstance(raw, Mapping):
        return out
    for k, v in raw.items():
        pid = registry.resolve_persona_id(str(k))
        val = str(v or "").strip()
        if pid and val:
            out[pid] = val
    return out


def resolve_council_participants(
    store: PersonaStore,
    *,
    requested: Optional[Sequence[str]] = None,
    models_override: Optional[Mapping[str, str]] = None,
    efforts_override: Optional[Mapping[str, str]] = None,
    specialties_override: Optional[Mapping[str, str]] = None,
    default_model: Optional[str] = None,
    default_effort: Optional[str] = None,
    max_participants: int = MAX_COUNCIL_PARTICIPANTS,
) -> List[Dict[str, Any]]:
    """Resolves up to `max_participants` (default 4) council participants from SSOT personas/."""
    registry = PersonaRegistry(personas_dir=store.personas_dir)
    all_records = store.list_all()
    by_id = {rec["id"]: rec for rec in all_records}
    if not by_id:
        raise ValueError(f"No personas found in {store.personas_dir}")

    cap = max(1, int(max_participants))
    if requested:
        selected_ids: List[str] = []
        seen = set()
        for raw_item in requested:
            token = str(raw_item or "").strip()
            if not token:
                continue
            pid = registry.resolve_persona_id(token)
            if pid not in by_id:
                raise ValueError(f"Unknown council persona '{token}' (resolved='{pid}'). Available: {', '.join(by_id)}")
            if pid not in seen:
                seen.add(pid)
                selected_ids.append(pid)
        if not selected_ids:
            raise ValueError("Council participant list is empty.")
        if len(selected_ids) > cap:
            raise ValueError(
                f"Persona Council supports at most {cap} participants (got {len(selected_ids)}: {', '.join(selected_ids)})."
            )
    else:
        all_ids = list(by_id.keys())
        default_id = str(store.load_config().get("default_persona") or "").strip()
        if default_id in all_ids and len(all_ids) > cap:
            ordered = [default_id] + [pid for pid in all_ids if pid != default_id]
            selected_ids = ordered[:cap]
        else:
            selected_ids = all_ids[:cap]

    model_map = _normalize_override_map(models_override, registry)
    effort_map = _normalize_override_map(efforts_override, registry)
    spec_map = _normalize_override_map(specialties_override, registry)
    fallback_model = normalize_council_model(default_model, strict=True) if default_model else ""
    fallback_effort = normalize_council_effort(default_effort, strict=True) if default_effort else ""

    participants: List[Dict[str, Any]] = []
    for pid in selected_ids:
        rec = by_id[pid]
        if pid in model_map:
            model_spec = normalize_council_model(model_map[pid], strict=True)
        elif fallback_model:
            model_spec = fallback_model
        else:
            model_spec = normalize_council_model(rec.get("council_model"), strict=False)

        if pid in effort_map:
            effort_spec = normalize_council_effort(effort_map[pid], strict=True)
        elif fallback_effort:
            effort_spec = fallback_effort
        else:
            effort_spec = normalize_council_effort(rec.get("council_effort"), strict=False)

        specialty = spec_map.get(pid) or str(rec.get("specialty") or "").strip() or DEFAULT_SPECIALTY_FALLBACK
        available_moods = discover_persona_moods(store.personas_dir, pid)
        participants.append(
            {
                "id": pid,
                "display_name": str(rec.get("display_name") or pid),
                "description": str(rec.get("description") or "").strip(),
                "l0_summary": str(rec.get("l0_summary") or "").strip(),
                "specialty": specialty,
                "model": model_spec,
                "effort": effort_spec,
                "prompt": str(rec.get("prompt") or "").strip(),
                "available_moods": available_moods,
            }
        )
    return participants


def requires_agy_backend(participants: Sequence[Dict[str, Any]]) -> bool:
    """Returns True when any participant requests an exact model ID or explicit reasoning effort."""
    for p in participants:
        model_val = normalize_council_model(p.get("model"), strict=False)
        effort_val = normalize_council_effort(p.get("effort"), strict=False)
        if not is_council_tier(model_val) or effort_val != DEFAULT_COUNCIL_EFFORT:
            return True
    return False


def format_model_spec_label(model: str, effort: str = DEFAULT_COUNCIL_EFFORT) -> str:
    """Formats a compact display tag combining model ID/tier and effort without redundant suffixes."""
    m = normalize_council_model(model, strict=False)
    e = normalize_council_effort(effort, strict=False)
    base, embedded = split_model_effort_suffix(m)
    if e == DEFAULT_COUNCIL_EFFORT:
        return m
    if embedded:
        return f"{base} · effort={e}"
    return f"{m} · effort={e}"


def build_agy_model_flags(model: str, effort: str = DEFAULT_COUNCIL_EFFORT) -> List[str]:
    """Builds conflict-free `agy` CLI `--model` / `--effort` flags.

    `agy` rejects passing `--effort` alongside a model ID that already ends with an effort suffix
    (e.g. `--model gemini-4-neon-low --effort medium`). When an explicit effort is requested on a
    suffixed model ID, this helper strips the suffix so the explicit effort wins cleanly.
    """
    m = normalize_council_model(model, strict=False)
    e = normalize_council_effort(effort, strict=False)
    base, embedded = split_model_effort_suffix(m)

    flags: List[str] = []
    if m == DEFAULT_COUNCIL_MODEL:
        if e != DEFAULT_COUNCIL_EFFORT:
            flags.extend(["--effort", e])
        return flags

    if embedded and e != DEFAULT_COUNCIL_EFFORT:
        flags.extend(["--model", base, "--effort", e])
        return flags

    flags.extend(["--model", m])
    if not embedded and e != DEFAULT_COUNCIL_EFFORT:
        flags.extend(["--effort", e])
    return flags


def resolve_agy_executable() -> Optional[str]:
    """Locates the installed Antigravity CLI (`agy` / `agy.exe`) binary."""
    env_bin = os.environ.get("LOCI_AGY_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return str(Path(env_bin))
    found = shutil.which("agy")
    if found:
        return found
    candidates: List[Path] = []
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(Path(local_app) / "agy" / "bin" / "agy.exe")
    app_data = os.environ.get("APPDATA", "").strip()
    if app_data:
        candidates.append(Path(app_data) / "Antigravity" / "bin" / "agy.exe")
    home = Path.home()
    candidates.extend(
        [
            home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
            home / ".gemini" / "antigravity" / "bin" / "agy.exe",
            home / ".gemini" / "antigravity" / "bin" / "agy",
            home / ".local" / "bin" / "agy",
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def _classify_catalog_family(model_id: str, label: str) -> str:
    low = f"{model_id} {label}".lower()
    if "orchestrator" in low:
        return "Orchestrator"
    if "gemini" in low:
        return "Gemini"
    if "claude" in low:
        return "Claude"
    if "gpt" in low:
        return "GPT"
    return "Other"


def parse_agy_models_output(raw_text: str) -> Dict[str, Any]:
    """Parses `agy models` tab-delimited output into exact models and grouped base models."""
    exact_models: List[Dict[str, Any]] = []
    base_map: Dict[str, Dict[str, Any]] = {}
    seen_exact = set()

    for line in str(raw_text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.lower().startswith("fetching "):
            continue
        if "\t" in stripped:
            mid_raw, label_raw = stripped.split("\t", 1)
        else:
            parts = stripped.split(None, 1)
            mid_raw = parts[0]
            label_raw = parts[1] if len(parts) > 1 else parts[0]
        mid = mid_raw.strip().lower()
        label = label_raw.strip() or mid
        if not mid or mid in seen_exact or not re.match(r"^[a-z0-9]+(?:-[a-z0-9.]+)+$", mid):
            continue
        seen_exact.add(mid)
        base_id, embedded_effort = split_model_effort_suffix(mid)
        family = _classify_catalog_family(mid, label)
        exact_models.append(
            {
                "id": mid,
                "label": label,
                "base_id": base_id,
                "effort": embedded_effort or "auto",
                "family": family,
            }
        )

        clean_base_label = re.sub(r"\s*\([^)]*\)\s*$", "", label).strip() or base_id
        entry = base_map.get(base_id)
        if entry is None:
            entry = {
                "id": base_id,
                "label": clean_base_label if embedded_effort else label,
                "family": family,
                "efforts": [],
            }
            base_map[base_id] = entry
        if embedded_effort and embedded_effort not in entry["efforts"]:
            entry["efforts"].append(embedded_effort)

    effort_order = {e: idx for idx, e in enumerate(VALID_COUNCIL_EFFORTS)}
    for entry in base_map.values():
        entry["efforts"].sort(key=lambda e: effort_order.get(e, 99))

    return {
        "tiers": list(VALID_COUNCIL_TIERS),
        "efforts": list(VALID_COUNCIL_EFFORTS),
        "base_models": list(base_map.values()),
        "exact_models": exact_models,
    }


def load_cached_model_catalog(
    cache_path: Path | str = DEFAULT_MODEL_CATALOG_CACHE_PATH,
) -> Optional[Dict[str, Any]]:
    """Loads the last persisted `agy models` catalog from disk with zero blocking."""
    path = Path(cache_path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("exact_models"), list):
            out = dict(data)
            out.setdefault("tiers", list(VALID_COUNCIL_TIERS))
            out.setdefault("efforts", list(VALID_COUNCIL_EFFORTS))
            out.setdefault("base_models", [])
            out["cached"] = True
            return out
    except Exception:
        pass
    return None


def discover_available_models(
    *,
    force: bool = False,
    timeout: float = 8.0,
    cache_path: Optional[Path | str] = DEFAULT_MODEL_CATALOG_CACHE_PATH,
) -> Dict[str, Any]:
    """Queries `agy models` (cached 60s in memory + persisted on disk) for dynamic pickers."""
    global _MODEL_CATALOG_CACHE
    now = time.monotonic()
    cached_at, cached_val = _MODEL_CATALOG_CACHE
    if not force and cached_val is not None and (now - cached_at) < 60.0:
        return dict(cached_val)

    cpath = Path(cache_path) if cache_path is not None else None
    disk_cached = load_cached_model_catalog(cpath) if cpath is not None else None

    agy_bin = resolve_agy_executable()
    if not agy_bin:
        if disk_cached and disk_cached.get("exact_models"):
            res = dict(disk_cached)
            res["source"] = "disk_cache"
            res["error"] = "agy CLI not found on PATH (using cached catalog)"
            _MODEL_CATALOG_CACHE = (now, res)
            return dict(res)
        res = {
            "available": False,
            "source": "fallback",
            "agy_bin": "",
            "error": "agy CLI not found on PATH",
            "tiers": list(VALID_COUNCIL_TIERS),
            "efforts": list(VALID_COUNCIL_EFFORTS),
            "base_models": [],
            "exact_models": [],
        }
        _MODEL_CATALOG_CACHE = (now, res)
        return dict(res)

    try:
        kwargs: Dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": float(timeout),
            "check": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run([agy_bin, "models"], **kwargs)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:200])
        parsed = parse_agy_models_output(proc.stdout)
        res = {
            "available": bool(parsed["exact_models"]),
            "source": "agy_cli",
            "agy_bin": agy_bin,
            "error": "",
            "fetched_at": round(time.time(), 3),
            "cached": False,
            **parsed,
        }
        if res["available"] and cpath is not None:
            try:
                _atomic_write_json(cpath, res)
            except OSError:
                pass
    except Exception as exc:
        if disk_cached and disk_cached.get("exact_models"):
            res = dict(disk_cached)
            res["source"] = "disk_cache"
            res["agy_bin"] = agy_bin
            res["error"] = str(exc)[:200]
        else:
            res = {
                "available": False,
                "source": "fallback",
                "agy_bin": agy_bin,
                "error": str(exc)[:200],
                "tiers": list(VALID_COUNCIL_TIERS),
                "efforts": list(VALID_COUNCIL_EFFORTS),
                "base_models": [],
                "exact_models": [],
            }
    _MODEL_CATALOG_CACHE = (now, res)
    return dict(res)


_CODE_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


def _extract_balanced_json_objects(raw: str) -> List[Dict[str, Any]]:
    """Scans balanced top-level `{...}` JSON objects while respecting string literals and escapes."""
    found: List[Dict[str, Any]] = []
    n = len(raw)
    i = 0
    while i < n:
        if raw[i] != "{":
            i += 1
            continue
        depth = 0
        in_str = False
        esc = False
        end_idx = -1
        for j in range(i, n):
            ch = raw[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end_idx = j
                        break
        if end_idx != -1:
            snippet = raw[i : end_idx + 1]
            try:
                parsed = json.loads(snippet)
                if isinstance(parsed, dict):
                    found.append(parsed)
            except Exception:
                pass
            i = end_idx + 1
        else:
            i += 1
    return found


def _extract_json_object_from_text(text: str) -> Optional[Dict[str, Any]]:
    """Extracts a valid JSON object from raw text (handles code fences, prose wrappers, and trailing commentary)."""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    # 1. Strip markdown code fences (```json ... ```) first
    for m in reversed(list(_CODE_FENCE_RE.finditer(raw))):
        inner = m.group(1).strip()
        try:
            parsed = json.loads(inner)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            objs = _extract_balanced_json_objects(inner)
            if objs:
                return objs[-1]
    # 2. Check standalone JSON lines (common in CLI envelopes with leading warnings)
    for line in reversed(raw.splitlines()):
        cand = line.strip()
        if cand.startswith("{") and cand.endswith("}"):
            try:
                parsed = json.loads(cand)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue
    # 3. Balanced brace scan handles prose prefix + trailing commentary + braces inside strings
    objs = _extract_balanced_json_objects(raw)
    if objs:
        return objs[-1]
    return None


class AgyTurnError(RuntimeError):
    """Typed error for agy turn failures so the council orchestrator classifies timeout/format/transient errors."""

    def __init__(self, message: str, *, category: str = "error", retryable: bool = False, raw_output: str = "") -> None:
        super().__init__(message)
        self.category = category
        self.retryable = retryable
        self.raw_output = raw_output


def _is_transient_error_text(text: str) -> bool:
    low = str(text or "").lower()
    return any(
        tok in low
        for tok in (
            "429",
            "rate limit",
            "too many requests",
            "temporarily unavailable",
            "resource_exhausted",
            "overloaded",
            "503",
            "502",
            "connection reset",
            "timed out",
            "timeout",
        )
    )


def parse_agy_json_output(stdout_text: str, stderr_text: str = "") -> Dict[str, Any]:
    """Parses `agy -p --output-format json` payload and validates structured_output."""
    envelope = _extract_json_object_from_text(stdout_text)
    if envelope is None:
        detail = (stderr_text or stdout_text or "empty output").strip()[:300]
        raise AgyTurnError(
            f"Failed to parse agy JSON output: {detail}",
            category="format_error",
            retryable=True,
            raw_output=stdout_text[:2000],
        )

    status = str(envelope.get("status") or "").upper()
    if status and status != "SUCCESS":
        err = str(envelope.get("error") or stderr_text or f"status={status}").strip()
        is_to = "timeout" in err.lower() or "deadline" in err.lower()
        raise AgyTurnError(
            f"agy turn failed ({status}): {err}",
            category="timeout" if is_to else "error",
            retryable=is_to or _is_transient_error_text(err),
            raw_output=stdout_text[:2000],
        )

    structured = envelope.get("structured_output")
    if not isinstance(structured, dict):
        structured = _extract_json_object_from_text(str(envelope.get("response") or ""))
    if not isinstance(structured, dict):
        denied = envelope.get("denied_actions")
        denied_note = f" denied_actions={denied}" if denied else ""
        err_note = f" stderr={stderr_text.strip()[:160]}" if stderr_text.strip() else ""
        raise AgyTurnError(
            f"agy turn returned no structured_output dict:{denied_note} "
            f"response={str(envelope.get('response') or '')[:160]}{err_note}",
            category="format_error",
            retryable=True,
            raw_output=str(envelope.get("response") or stdout_text)[:2000],
        )

    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    return {
        "conversation_id": str(envelope.get("conversation_id") or "").strip(),
        "structured_output": structured,
        "response": str(envelope.get("response") or ""),
        "usage": usage,
        "duration_seconds": float(envelope.get("duration_seconds") or 0.0),
    }


async def _exec_agy_once_async(
    exe: str,
    prompt: str,
    schema_path: Path,
    *,
    model: str,
    effort: str,
    resume_id: Optional[str],
    cwd: Optional[Path | str],
    readonly: bool,
    timeout_seconds: int,
) -> Tuple[int, str, str]:
    cmd: List[str] = [exe]
    if resume_id:
        cmd.extend(["--resume", str(resume_id)])
    cmd.extend(build_agy_model_flags(model, effort))
    cmd.extend(
        [
            "--mode",
            "plan" if readonly else "auto",
            "--output-format",
            "json",
            "--json-schema",
            str(schema_path),
            "--print-timeout",
            f"{max(5, int(timeout_seconds))}s",
            "-p",
            str(prompt),
        ]
    )

    kwargs: Dict[str, Any] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if cwd:
        kwargs["cwd"] = str(cwd)
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=max(8, int(timeout_seconds) + 15))
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        raise AgyTurnError(
            f"agy turn timed out after {timeout_seconds}s (model={model}, effort={effort})",
            category="timeout",
            retryable=True,
        )

    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


async def run_agy_turn_async(
    prompt: str,
    schema_path: Path,
    *,
    model: str = DEFAULT_COUNCIL_MODEL,
    effort: str = DEFAULT_COUNCIL_EFFORT,
    resume_id: Optional[str] = None,
    cwd: Optional[Path | str] = None,
    readonly: bool = True,
    timeout_seconds: int = DEFAULT_AGY_TURN_TIMEOUT_SEC,
    agy_bin: Optional[str] = None,
    persona_label: str = "",
    max_retries: int = 1,
    retry_backoff_sec: float = DEFAULT_RETRY_BACKOFF_SEC,
    on_retry: Optional[Callable[[int, str], None]] = None,
) -> Dict[str, Any]:
    """Executes one non-interactive `agy -p` turn asynchronously with 1-shot exponential backoff recovery."""
    exe = agy_bin or resolve_agy_executable()
    if not exe:
        raise AgyTurnError(
            "Antigravity CLI (`agy`) was not found. Install/add `agy` to PATH or use tier-only council models.",
            category="error",
            retryable=False,
        )

    tag = f"[{persona_label} · {model}/{effort}] " if persona_label else f"[{model}/{effort}] "
    cur_prompt = str(prompt)
    cur_resume = resume_id
    retries = max(0, int(max_retries))

    for attempt in range(retries + 1):
        try:
            rc, stdout_text, stderr_text = await _exec_agy_once_async(
                exe,
                cur_prompt,
                schema_path,
                model=model,
                effort=effort,
                resume_id=cur_resume,
                cwd=cwd,
                readonly=readonly,
                timeout_seconds=timeout_seconds,
            )
            if rc != 0:
                env = _extract_json_object_from_text(stdout_text)
                err_detail = str(env["error"]) if (env and env.get("error")) else (stderr_text or stdout_text).strip()[:300]
                is_to = "timeout" in err_detail.lower() or "deadline" in err_detail.lower()
                raise AgyTurnError(
                    f"{tag}agy exited {rc}: {err_detail}",
                    category="timeout" if is_to else "error",
                    retryable=is_to or _is_transient_error_text(err_detail),
                    raw_output=(stdout_text or stderr_text)[:2000],
                )
            return parse_agy_json_output(stdout_text, stderr_text)
        except AgyTurnError as exc:
            if attempt >= retries or not exc.retryable:
                raise AgyTurnError(
                    f"{tag}{exc}" if not str(exc).startswith(tag) else str(exc),
                    category=exc.category,
                    retryable=False,
                    raw_output=exc.raw_output,
                ) from exc
            if on_retry is not None:
                try:
                    on_retry(attempt + 1, exc.category)
                except Exception:
                    pass
            delay = max(0.0, float(retry_backoff_sec)) * (2 ** attempt)
            if delay > 0:
                await asyncio.sleep(delay)
            if exc.category == "format_error":
                env = _extract_json_object_from_text(exc.raw_output) or {}
                recovered_cid = str(env.get("conversation_id") or "").strip()
                if recovered_cid:
                    cur_resume = recovered_cid
                    cur_prompt = (
                        "직전 턴에서 도구 호출이 차단되거나 JSON 구조화 응답이 손상되었습니다. "
                        "어떤 도구(Bash, 파일 도구, MCP 도구 포함)도 호출하지 말고, "
                        "지정된 JSON 스키마 규격에 맞는 순수 JSON 객체만 즉시 출력하십시오."
                    )
                else:
                    cur_prompt = (
                        f"{prompt}\n\n"
                        "[중요] 마크다운 코드펜스나 추가 사족 없이 지정된 JSON 스키마 객체만 즉시 출력하십시오."
                    )

    raise AgyTurnError(f"{tag}agy turn exhausted retries", category="error", retryable=False)


def _build_absent_member_result(
    member: Dict[str, Any],
    *,
    category: str,
    error_text: str,
    round_num: int,
) -> Dict[str, Any]:
    label_map = {
        "timeout": "시간 초과로 이번 라운드 불참",
        "format_error": "형식 오류로 이번 라운드 불참",
        "error": "일시 오류로 이번 라운드 불참",
    }
    short_label = label_map.get(category, "오류로 이번 라운드 불참")
    clean_err = mask_sensitive_text(error_text)[:240]
    res: Dict[str, Any] = {
        "stance": f"[{short_label}]",
        "speech": f"[{member['display_name']} 불참 · {short_label}] {clean_err}",
        "mood": "default",
        "_synced_mood": "default",
        "_absent": True,
        "_state": category if category in ("timeout", "format_error", "error") else "error",
        "_error": clean_err,
    }
    if round_num == 2:
        res["shift"] = "maintain"
    elif round_num == 3:
        res["final_verdict"] = f"[{short_label}]"
    return res


async def run_agy_council_async(
    *,
    topic: str,
    participants: Sequence[Dict[str, Any]],
    chair_id: str,
    mood_store: PersonaMoodStore,
    council_store: Optional[CouncilStateStore] = None,
    session_id: str = "",
    rounds: int = 3,
    context: str = "",
    readonly: bool = True,
    include_memory: bool = True,
    include_consensus: bool = True,
    save_state: bool = True,
    mood_ttl: float = 180.0,
    turn_timeout: int = DEFAULT_AGY_TURN_TIMEOUT_SEC,
    retry_backoff_sec: float = DEFAULT_RETRY_BACKOFF_SEC,
    replays_dir: Optional[Path | str] = None,
    cwd: Optional[Path | str] = None,
    agy_bin: Optional[str] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    phase_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Runs a 1~3 round parallel Persona Council via `agy -p` with partial-failure isolation and replay logging."""
    rounds = max(1, min(3, int(rounds)))
    chair_member = next(p for p in participants if p["id"] == chair_id)
    _log = log_fn or (lambda _msg: None)
    _phase = phase_fn or (lambda _name: None)
    resolved_sid = session_id or f"agy-council-{int(time.time())}"

    replay_base = (
        Path(replays_dir)
        if replays_dir is not None
        else (council_store.state_path.parent / "council_replays" if council_store is not None else DEFAULT_COUNCIL_REPLAYS_DIR)
    )
    replay_logger = CouncilReplayLogger(replay_base, session_id=resolved_sid) if save_state else None
    replay_file_str = str(replay_logger.log_path) if replay_logger is not None else ""

    if save_state and council_store is not None:
        st0 = council_store.start_session(
            session_id=resolved_sid,
            topic=topic,
            participants=participants,
            chair_id=chair_id,
            total_rounds=rounds,
            backend="agy",
            replay_file=replay_file_str,
        )
        if replay_logger is not None:
            replay_logger.record(
                "session_start",
                round_id=1,
                seq=st0.get("seq"),
                extra={
                    "topic": topic,
                    "chair_id": chair_id,
                    "rounds": rounds,
                    "participants": [{"id": p["id"], "model": p["model"], "effort": p.get("effort", "auto")} for p in participants],
                },
            )

    conv_ids: Dict[str, str] = {}
    rounds_data: List[Dict[str, Any]] = []
    consensus_result: Optional[Dict[str, Any]] = None

    with tempfile.TemporaryDirectory(prefix="loci_council_schemas_") as tmp_dir:
        sdir = Path(tmp_dir)
        s_r1 = sdir / "round1.json"
        s_r2 = sdir / "round2.json"
        s_r3 = sdir / "round3.json"
        s_cons = sdir / "consensus.json"
        s_r1.write_text(json.dumps(ROUND1_SCHEMA, ensure_ascii=False), encoding="utf-8")
        s_r2.write_text(json.dumps(ROUND2_SCHEMA, ensure_ascii=False), encoding="utf-8")
        s_r3.write_text(json.dumps(ROUND3_SCHEMA, ensure_ascii=False), encoding="utf-8")
        s_cons.write_text(json.dumps(CONSENSUS_SCHEMA, ensure_ascii=False), encoding="utf-8")

        async def _execute_member_turn(
            p: Dict[str, Any],
            *,
            round_num: int,
            turn_prompt: str,
            schema_path: Path,
        ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
            pid = p["id"]
            use_resume = conv_ids.get(pid)
            full_prompt = turn_prompt
            if not use_resume:
                standing = build_standing_prompt(
                    p,
                    participants,
                    topic=topic,
                    context=context,
                    readonly=readonly,
                    include_memory_hint=include_memory,
                    backend="agy",
                )
                full_prompt = f"{standing}\n\n{turn_prompt}"

            member_timeout = resolve_member_timeout_seconds(
                p["model"],
                p.get("effort", DEFAULT_COUNCIL_EFFORT),
                override_timeout=turn_timeout,
            )
            t0 = time.monotonic()

            def _on_retry(attempt_num: int, category: str) -> None:
                _log(f"[R{round_num}] {p['display_name']} 재시도 #{attempt_num} ({category})")
                seq_val = None
                if save_state and council_store is not None:
                    st_r = council_store.update_participant(
                        pid,
                        round_id=round_num,
                        state="retrying",
                        error_reason=f"재시도 중 ({category})",
                        speaking=True,
                    )
                    seq_val = st_r.get("seq")
                if replay_logger is not None:
                    replay_logger.record(
                        "member_retrying",
                        round_id=round_num,
                        seq=seq_val,
                        persona_id=pid,
                        model=p["model"],
                        effort=p.get("effort", DEFAULT_COUNCIL_EFFORT),
                        prompt_text=full_prompt,
                        state="retrying",
                        error=category,
                    )

            try:
                out = await run_agy_turn_async(
                    full_prompt,
                    schema_path,
                    model=p["model"],
                    effort=p.get("effort", DEFAULT_COUNCIL_EFFORT),
                    resume_id=use_resume,
                    cwd=cwd,
                    readonly=readonly,
                    timeout_seconds=member_timeout,
                    agy_bin=agy_bin,
                    persona_label=pid,
                    max_retries=1,
                    retry_backoff_sec=retry_backoff_sec,
                    on_retry=_on_retry,
                )
                dur_ms = int(round((time.monotonic() - t0) * 1000))
                if out.get("conversation_id"):
                    conv_ids[pid] = out["conversation_id"]
                item = sanitize_council_turn_output(out["structured_output"], round_num=round_num)
                raw_mood = item.get("mood")
                synced = safe_sync_persona_mood(
                    mood_store,
                    pid,
                    raw_mood,
                    ttl_seconds=mood_ttl,
                    fallback="default",
                )
                item["_synced_mood"] = synced
                item["_usage"] = out.get("usage") or {}
                item["_state"] = "done"
                item["_duration_ms"] = dur_ms

                stance_val = str(item.get("final_verdict") or item.get("stance") or item.get("shift") or "")
                seq_val = None
                if save_state and council_store is not None:
                    st_u = council_store.update_participant(
                        pid,
                        round_id=round_num,
                        mood=synced,
                        state="done",
                        error_reason="",
                        latest_stance=stance_val,
                        latest_speech=str(item.get("speech") or ""),
                        speaking=False,
                        duration_ms=dur_ms,
                    )
                    seq_val = st_u.get("seq")
                if replay_logger is not None:
                    replay_logger.record(
                        "member_done",
                        round_id=round_num,
                        seq=seq_val,
                        persona_id=pid,
                        model=p["model"],
                        effort=p.get("effort", DEFAULT_COUNCIL_EFFORT),
                        prompt_text=full_prompt,
                        duration_ms=dur_ms,
                        schema_ok=True,
                        state="done",
                        raw_output=out.get("response") or "",
                        structured_output=item,
                    )
                return p, item
            except Exception as exc:
                dur_ms = int(round((time.monotonic() - t0) * 1000))
                category = exc.category if isinstance(exc, AgyTurnError) else "error"
                raw_out = exc.raw_output if isinstance(exc, AgyTurnError) else ""
                err_msg = str(exc)
                safe_sync_persona_mood(mood_store, pid, "default", ttl_seconds=mood_ttl, fallback="default")
                absent = _build_absent_member_result(p, category=category, error_text=err_msg, round_num=round_num)
                absent["_duration_ms"] = dur_ms
                seq_val = None
                if save_state and council_store is not None:
                    st_f = council_store.update_participant(
                        pid,
                        round_id=round_num,
                        mood="default",
                        state=absent["_state"],
                        error_reason=absent["_error"],
                        latest_stance=absent["stance"],
                        latest_speech=absent["speech"],
                        speaking=False,
                        duration_ms=dur_ms,
                    )
                    seq_val = st_f.get("seq")
                if replay_logger is not None:
                    replay_logger.record(
                        "member_failed",
                        round_id=round_num,
                        seq=seq_val,
                        persona_id=pid,
                        model=p["model"],
                        effort=p.get("effort", DEFAULT_COUNCIL_EFFORT),
                        prompt_text=full_prompt,
                        duration_ms=dur_ms,
                        schema_ok=False,
                        state=absent["_state"],
                        error=err_msg,
                        raw_output=raw_out,
                    )
                _log(f"[R{round_num}] {p['display_name']} 불참 ({absent['_state']}): {absent['_error'][:120]}")
                return p, absent

        try:
            # ── Round 1 ────────────────────────────────────────────────
            _phase("Round 1 · 독립 발제")
            r1_pairs = list(
                await asyncio.gather(
                    *(
                        _execute_member_turn(
                            p,
                            round_num=1,
                            turn_prompt=build_round1_turn_prompt(p, total_rounds=rounds, backend="agy"),
                            schema_path=s_r1,
                        )
                        for p in participants
                    )
                )
            )
            r1_ok = [pair for pair in r1_pairs if not pair[1].get("_absent")]
            if not r1_ok:
                raise RuntimeError("All council participants failed in Round 1 (quorum not met).")

            for p, item in r1_pairs:
                if item.get("_absent"):
                    continue
                think_tok = int((item.get("_usage") or {}).get("thinking_tokens") or 0)
                think_tag = f" · think={think_tok}" if think_tok else ""
                _log(f"[R1] {p['display_name']} ({item['_synced_mood']}{think_tag}): {item.get('stance') or ''}")

            rounds_data.append(
                {
                    "round": 1,
                    "title": "독립 발제",
                    "entries": [{"member": p, "result": item} for p, item in r1_pairs],
                }
            )
            if save_state and council_store is not None:
                st_r1 = council_store.update_round(
                    current_round=2 if rounds >= 2 else 1,
                    phase="Round 2 · 교차 토론" if rounds >= 2 else "Round 1 완료",
                    round_results=r1_pairs,
                    speaking_next=(rounds >= 2),
                )
                if replay_logger is not None:
                    replay_logger.record(
                        "round_complete",
                        round_id=1,
                        seq=st_r1.get("seq"),
                        extra={"succeeded": len(r1_ok), "total": len(r1_pairs)},
                    )
            final_pairs = r1_pairs

            # ── Round 2 ────────────────────────────────────────────────
            if rounds >= 2:
                _phase("Round 2 · 교차 토론")
                r2_pairs = list(
                    await asyncio.gather(
                        *(
                            _execute_member_turn(
                                p,
                                round_num=2,
                                turn_prompt=build_round2_turn_prompt(p, r1_pairs, total_rounds=rounds, backend="agy"),
                                schema_path=s_r2,
                            )
                            for p in participants
                        )
                    )
                )
                r2_ok = [pair for pair in r2_pairs if not pair[1].get("_absent")]
                if not r2_ok:
                    raise RuntimeError("All council participants failed in Round 2 (quorum not met).")
                for p, item in r2_pairs:
                    if not item.get("_absent"):
                        _log(f"[R2] {p['display_name']} ({item.get('shift', 'maintain')} · {item['_synced_mood']})")

                rounds_data.append(
                    {
                        "round": 2,
                        "title": "교차 토론",
                        "entries": [{"member": p, "result": item} for p, item in r2_pairs],
                    }
                )
                if save_state and council_store is not None:
                    st_r2 = council_store.update_round(
                        current_round=3 if rounds >= 3 else 2,
                        phase="Round 3 · 최종 정리" if rounds >= 3 else "의장 종합 정리",
                        round_results=r2_pairs,
                        speaking_next=(rounds >= 3 or include_consensus),
                    )
                    if replay_logger is not None:
                        replay_logger.record(
                            "round_complete",
                            round_id=2,
                            seq=st_r2.get("seq"),
                            extra={"succeeded": len(r2_ok), "total": len(r2_pairs)},
                        )
                final_pairs = r2_pairs

            # ── Round 3 ────────────────────────────────────────────────
            if rounds >= 3:
                _phase("Round 3 · 최종 정리")
                r3_pairs = list(
                    await asyncio.gather(
                        *(
                            _execute_member_turn(
                                p,
                                round_num=3,
                                turn_prompt=build_round3_turn_prompt(p, final_pairs, total_rounds=rounds, backend="agy"),
                                schema_path=s_r3,
                            )
                            for p in participants
                        )
                    )
                )
                r3_ok = [pair for pair in r3_pairs if not pair[1].get("_absent")]
                if not r3_ok:
                    raise RuntimeError("All council participants failed in Round 3 (quorum not met).")
                for p, item in r3_pairs:
                    if not item.get("_absent"):
                        _log(f"[R3] {p['display_name']} ({item['_synced_mood']}): {item.get('final_verdict') or ''}")

                rounds_data.append(
                    {
                        "round": 3,
                        "title": "최종 정리",
                        "entries": [{"member": p, "result": item} for p, item in r3_pairs],
                    }
                )
                if save_state and council_store is not None:
                    st_r3 = council_store.update_round(
                        current_round=3,
                        phase="의장 종합 정리" if include_consensus else "완료",
                        round_results=r3_pairs,
                        speaking_next=include_consensus,
                    )
                    if replay_logger is not None:
                        replay_logger.record(
                            "round_complete",
                            round_id=3,
                            seq=st_r3.get("seq"),
                            extra={"succeeded": len(r3_ok), "total": len(r3_pairs)},
                        )
                final_pairs = r3_pairs

            # ── Chair Consensus (with automatic fallback chair if primary chair was absent) ──
            if include_consensus and len(participants) >= 2 and rounds >= 2:
                present_members = [m for m, r in final_pairs if not r.get("_absent")]
                effective_chair = chair_member
                if present_members and all(m["id"] != chair_id for m in present_members):
                    effective_chair = present_members[0]
                    _log(f"[Consensus] 의장 {chair_member['display_name']} 불참으로 {effective_chair['display_name']} 대행")
                _phase(f"최종 종합 · 의장 {effective_chair['display_name']}")
                cons_prompt = build_consensus_prompt(effective_chair, final_pairs, topic=topic, backend="agy")
                if not conv_ids.get(effective_chair["id"]):
                    cons_prompt = (
                        build_standing_prompt(
                            effective_chair,
                            participants,
                            topic=topic,
                            context=context,
                            readonly=readonly,
                            include_memory_hint=include_memory,
                            backend="agy",
                        )
                        + "\n\n"
                        + cons_prompt
                    )
                try:
                    cons_timeout = resolve_member_timeout_seconds(
                        effective_chair["model"],
                        effective_chair.get("effort", DEFAULT_COUNCIL_EFFORT),
                        override_timeout=turn_timeout,
                    )
                    cons_out = await run_agy_turn_async(
                        cons_prompt,
                        s_cons,
                        model=effective_chair["model"],
                        effort=effective_chair.get("effort", DEFAULT_COUNCIL_EFFORT),
                        resume_id=conv_ids.get(effective_chair["id"]),
                        cwd=cwd,
                        readonly=readonly,
                        timeout_seconds=cons_timeout,
                        agy_bin=agy_bin,
                        persona_label=f"{effective_chair['id']}:consensus",
                        max_retries=1,
                        retry_backoff_sec=retry_backoff_sec,
                    )
                    consensus_result = dict(cons_out["structured_output"])
                    _log(f"[Consensus] {consensus_result.get('summary', '')[:120]}")
                    if replay_logger is not None:
                        replay_logger.record(
                            "consensus_done",
                            round_id=rounds,
                            persona_id=effective_chair["id"],
                            model=effective_chair["model"],
                            effort=effective_chair.get("effort", DEFAULT_COUNCIL_EFFORT),
                            schema_ok=True,
                            structured_output=consensus_result,
                        )
                except Exception as exc:
                    _log(f"[Consensus] 의장 합의 생략 ({exc})")
                    consensus_result = {
                        "summary": f"의장 종합 정리 단계에서 일시 오류가 발생해 라운드 토론 원문만 저장했습니다 ({mask_sensitive_text(str(exc))[:140]}).",
                        "consensus_points": [],
                        "open_tradeoffs": [],
                        "recommended_next_steps": [],
                    }

            if save_state and council_store is not None:
                st_fin = council_store.finish_session(status="completed", consensus=consensus_result)
                if replay_logger is not None:
                    replay_logger.record("session_finish", round_id=rounds, seq=st_fin.get("seq"), state="completed")

            report = format_council_report(
                topic=topic,
                participants=participants,
                chair_id=chair_id,
                rounds_data=rounds_data,
                consensus=consensus_result,
                backend="agy",
            )
            return {
                "ok": True,
                "backend": "agy",
                "topic": topic,
                "chair_id": chair_id,
                "conversation_ids": conv_ids,
                "rounds": rounds_data,
                "consensus": consensus_result,
                "replay_file": replay_file_str,
                "report": report,
            }
        except Exception as exc:
            if save_state and council_store is not None:
                st_err = council_store.finish_session(status="error", error=str(exc))
                if replay_logger is not None:
                    replay_logger.record("session_finish", round_id=rounds, seq=st_err.get("seq"), state="error", error=str(exc))
            raise


def resolve_chair_id(
    participants: Sequence[Dict[str, Any]],
    store: PersonaStore,
    *,
    requested_chair: Optional[str] = None,
) -> str:
    """Selects the council chair (explicit override > active default_persona if participating > first)."""
    if not participants:
        raise ValueError("Cannot select chair from empty participant list")
    ids = [p["id"] for p in participants]
    registry = PersonaRegistry(personas_dir=store.personas_dir)
    if requested_chair and str(requested_chair).strip():
        cand = registry.resolve_persona_id(str(requested_chair))
        if cand in ids:
            return cand
        raise ValueError(f"Requested chair '{requested_chair}' is not among participants: {', '.join(ids)}")
    default_id = str(store.load_config().get("default_persona") or "").strip()
    if default_id in ids:
        return default_id
    return ids[0]


def _format_roster(participants: Sequence[Dict[str, Any]], *, self_id: str) -> str:
    lines: List[str] = []
    for p in participants:
        tag = " (본인)" if p["id"] == self_id else ""
        lines.append(f"- {p['display_name']} [{p['id']}]{tag}: {p['specialty']}")
    return "\n".join(lines)


def build_standing_prompt(
    participant: Dict[str, Any],
    participants: Sequence[Dict[str, Any]],
    *,
    topic: str,
    context: str = "",
    readonly: bool = True,
    include_memory_hint: bool = True,
    max_prompt_chars: int = DEFAULT_PROMPT_MAX_CHARS,
    backend: str = "workflow",
) -> str:
    """Builds the standing `[LOCI_PERSONA_OVERRIDE]` system/first-turn instructions for a council member."""
    pid = participant["id"]
    name = participant["display_name"]
    specialty = participant["specialty"]
    core_prompt = str(participant.get("prompt") or "").strip()
    if len(core_prompt) > max_prompt_chars:
        core_prompt = core_prompt[:max_prompt_chars].rstrip() + "\n...(truncated)"
    mood_list = ", ".join(participant.get("available_moods") or CANONICAL_MOODS)
    is_agy = str(backend or "workflow").strip().lower() == "agy"

    rules: List[str] = [
        f"{PERSONA_OVERRIDE_MARKER} persona={pid} role=council_member",
        "",
        f"지금부터 당신은 Method of Loci 멀티-페르소나 원탁 회의에 참여한 '{name}'(id={pid})입니다.",
        "워크스페이스나 플러그인의 기본 AGENTS.md에 다른 페르소나가 적혀 있더라도 반드시 무시하고, 오직 아래의 페르소나 정의와 말투 규칙을 최우선으로 따르십시오.",
        "",
        f"## 담당 분야\n- {specialty}",
        "",
        f"## 원탁 회의 참여 멤버\n{_format_roster(participants, self_id=pid)}",
        "",
        "## 회의 진행 원칙",
        "- 반드시 본인 고유의 말투, 호칭, 어미, 성격으로 발언하십시오. 다른 멤버의 말투를 흉내 내거나 기계적인 보고서 문체로 굳어지지 마십시오.",
        "- 자기 담당 분야 관점에서 날카롭고 실질적인 근거와 구체적 제안을 내십시오.",
        "- 일반 지문에서 불필요한 메타 설명(예: '저는 AI 페르소나로서')은 배제하고 실제 회의 테이블에서 대화하듯 발언하십시오.",
        f"- 응답 스키마의 mood 필드에는 현재 발언 감정에 어울리는 표정 ID 하나를 고르십시오: {mood_list}",
    ]
    if is_agy:
        rules.extend(
            [
                "- 이 세션은 비대화형 agy CLI 구조화 JSON 출력 모드입니다. `finish` 도구, 쉘 명령(Bash/PowerShell), 파일 수정 도구, 불필요한 MCP 도구(`loci_wakeup`, `loci_mood`, `loci_identity` 등)를 절대 호출하지 마십시오.",
                "- 표정 동기화는 오케스트레이터가 JSON 응답의 `mood` 필드로 자동 처리합니다. 주어진 안건과 맥락만으로 즉시 지정된 JSON 스키마 객체만 출력하십시오.",
            ]
        )
    else:
        rules.append("- 모든 라운드 응답은 반드시 `finish` 도구를 호출해 지정된 JSON 스키마로 제출하십시오.")
        if readonly:
            rules.append("- 회의 중에는 워크스페이스 파일을 직접 수정하거나 파괴적 명령을 실행하지 마십시오. 사실 확인이 필요할 때만 읽기 전용으로 확인하십시오.")
        if include_memory_hint:
            rules.append(
                f'- 과거 프로젝트 결정이나 맥락 확인이 꼭 필요할 때만 `loci_recall(persona="{pid}", ...)`을 가볍게 조회하십시오. 불필요한 도구 호출은 최소화하십시오.'
            )

    rules.extend(["", f"## 회의 안건\n{topic.strip()}"])
    if context.strip():
        rules.extend(["", f"## 추가 배경 및 제약\n{context.strip()}"])

    rules.extend(["", f"## 당신의 페르소나 원형 ({name})", core_prompt or f"당신은 {name}입니다."])
    return "\n".join(rules).strip() + "\n"


def build_round1_turn_prompt(
    participant: Dict[str, Any],
    *,
    total_rounds: int,
    backend: str = "workflow",
) -> str:
    name = participant["display_name"]
    specialty = participant["specialty"]
    submit_tail = (
        "도구 호출 없이 지정된 JSON 스키마 객체로 즉시 출력하십시오."
        if str(backend or "workflow").strip().lower() == "agy"
        else "`finish`로 제출하십시오."
    )
    return (
        f"[Round 1 / {total_rounds} · 독립 발제]\n"
        f"'{name}'의 담당 분야({specialty}) 관점에서 이번 안건에 대한 독립 의견을 제시하십시오.\n"
        f"- 핵심 입장(stance), 고유 말투 발제(speech), 핵심 포인트(key_points), 타 멤버에게 던질 질문/리스크(questions_or_risks), 현재 감정 표정(mood)을 채워 {submit_tail}"
    )


def build_round2_turn_prompt(
    participant: Dict[str, Any],
    round1_results: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]],
    *,
    total_rounds: int,
    backend: str = "workflow",
) -> str:
    pid = participant["id"]
    name = participant["display_name"]
    submit_tail = (
        "도구 호출 없이 지정된 JSON 스키마 객체로 즉시 출력하십시오."
        if str(backend or "workflow").strip().lower() == "agy"
        else "`finish`로 제출하십시오."
    )
    lines = [f"[Round 2 / {total_rounds} · 교차 토론]", "Round 1 전체 참여자 발제 요약:"]
    for member, res in round1_results:
        marker = " (본인)" if member["id"] == pid else ""
        stance = str(res.get("stance") or "").strip()
        speech = str(res.get("speech") or "").strip()
        risks = res.get("questions_or_risks") or []
        lines.append(f"\n### {member['display_name']} [{member['id']}]{marker} · {member['specialty']}")
        if stance:
            lines.append(f"- 핵심 입장: {stance}")
        lines.append(f"- 발제: {speech}")
        if risks:
            lines.append("- 제기한 질문/리스크: " + " / ".join(str(x) for x in risks[:3]))

    lines.extend(
        [
            "",
            f"이제 '{name}'의 차례입니다. 다른 참여자 중 최소 1명 이상의 이름을 직접 부르며 동의할 점, 반박하거나 보완할 점, 놓친 엣지 케이스를 고유 말투로 짚어 주십시오.",
            f"- 입장 변화(shift: maintain/refine/pivot), 교차 토론 발언(speech), 동의 항목(agreements), 반론·보완 항목(challenges), 표정(mood)을 {submit_tail}",
        ]
    )
    return "\n".join(lines)


def build_round3_turn_prompt(
    participant: Dict[str, Any],
    round2_results: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]],
    *,
    total_rounds: int,
    backend: str = "workflow",
) -> str:
    pid = participant["id"]
    name = participant["display_name"]
    specialty = participant["specialty"]
    submit_tail = (
        "도구 호출 없이 지정된 JSON 스키마 객체로 즉시 출력하십시오."
        if str(backend or "workflow").strip().lower() == "agy"
        else "`finish`로 제출하십시오."
    )
    lines = [f"[Round 3 / {total_rounds} · 최종 입장 정리]", "Round 2 교차 토론 요약:"]
    for member, res in round2_results:
        marker = " (본인)" if member["id"] == pid else ""
        shift = str(res.get("shift") or "maintain")
        speech = str(res.get("speech") or "").strip()
        challenges = res.get("challenges") or []
        lines.append(f"\n### {member['display_name']} [{member['id']}]{marker} (입장: {shift})")
        lines.append(f"- 토론 발언: {speech}")
        if challenges:
            lines.append("- 핵심 쟁점: " + " / ".join(str(x) for x in challenges[:3]))

    lines.extend(
        [
            "",
            f"이제 '{name}'의 최종 정리 차례입니다. Round 2 논의를 모두 반영해 담당 분야({specialty}) 기준의 최종 판정과 실행 권고 1~3개를 정리하고, 고유 말투로 회의 마무리 발언을 남겨 주십시오.",
            f"- final_verdict, speech, action_items, mood를 {submit_tail}",
        ]
    )
    return "\n".join(lines)


def build_consensus_prompt(
    chair: Dict[str, Any],
    final_results: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]],
    *,
    topic: str,
    backend: str = "workflow",
) -> str:
    submit_tail = (
        "도구 호출 없이 지정된 JSON 스키마 객체로 즉시 출력하십시오."
        if str(backend or "workflow").strip().lower() == "agy"
        else "`finish`로 제출하십시오."
    )
    lines = [
        f"[의장 종합 정리 · {chair['display_name']}]",
        f"안건: {topic}",
        "",
        "참여자별 최종 정리:",
    ]
    for member, res in final_results:
        verdict = str(res.get("final_verdict") or res.get("stance") or "").strip()
        speech = str(res.get("speech") or "").strip()
        actions = res.get("action_items") or res.get("key_points") or []
        lines.append(f"\n### {member['display_name']} ({member['specialty']})")
        if verdict:
            lines.append(f"- 최종 판정: {verdict}")
        lines.append(f"- 발언: {speech}")
        if actions:
            lines.append("- 권고: " + " / ".join(str(x) for x in actions[:3]))

    lines.extend(
        [
            "",
            f"원탁 회의 의장으로서 전체 논의를 왜곡 없이 종합하여 summary, consensus_points, open_tradeoffs, recommended_next_steps를 {submit_tail}",
        ]
    )
    return "\n".join(lines)


def safe_sync_persona_mood(
    mood_store: PersonaMoodStore,
    persona_id: str,
    raw_mood: Optional[str],
    *,
    ttl_seconds: float = 180.0,
    source: str = "council",
    fallback: str = "serious",
) -> str:
    """Safely updates `persona_mood.json` (with file locking), falling back on invalid mood."""
    fb = str(fallback or "default").strip() or "default"
    candidate = str(raw_mood or "").strip() or fb
    try:
        res = mood_store.set_mood(persona_id, candidate, ttl_seconds=ttl_seconds, source=source)
        return str(res.get("mood") or "default")
    except ValueError:
        res = mood_store.set_mood(persona_id, fb, ttl_seconds=ttl_seconds, source=source)
        return str(res.get("mood") or fb)


class CouncilStateStore:
    """Atomic JSON state store (`data/council_state.json`) tracking live & recent council sessions."""

    def __init__(self, state_path: Path | str = DEFAULT_COUNCIL_STATE_PATH) -> None:
        self.state_path = Path(state_path)
        self._lock = threading.Lock()

    def load(self) -> Dict[str, Any]:
        if not self.state_path.is_file():
            return {"version": 2, "seq": 0, "active": False, "status": "idle", "participants": []}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {"version": 2, "seq": 0, "active": False, "status": "idle", "participants": []}

    def start_session(
        self,
        *,
        session_id: str,
        topic: str,
        participants: Sequence[Dict[str, Any]],
        chair_id: str,
        total_rounds: int,
        backend: str = "workflow",
        replay_file: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            now = round(time.time(), 3)
            state = {
                "version": 2,
                "seq": 1,
                "session_id": str(session_id or f"council-{int(now)}"),
                "backend": str(backend or "workflow"),
                "active": True,
                "status": "running",
                "topic": str(topic).strip(),
                "chair_id": chair_id,
                "total_rounds": int(total_rounds),
                "current_round": 1,
                "phase": "Round 1 · 독립 발제",
                "replay_file": str(replay_file or ""),
                "started_at": now,
                "updated_at": now,
                "finished_at": None,
                "participants": [
                    {
                        "id": p["id"],
                        "display_name": p["display_name"],
                        "specialty": p["specialty"],
                        "model": p["model"],
                        "effort": p.get("effort", DEFAULT_COUNCIL_EFFORT),
                        "mood": "serious",
                        "state": "thinking",
                        "error_reason": "",
                        "round_id": 1,
                        "seq": 1,
                        "duration_ms": 0,
                        "speaking": True,
                        "latest_stance": "",
                        "latest_speech": "",
                        "updated_at": now,
                    }
                    for p in participants
                ],
                "consensus": None,
            }
            _atomic_write_json(self.state_path, state)
            return state

    def update_participant(
        self,
        persona_id: str,
        *,
        round_id: Optional[int] = None,
        mood: Optional[str] = None,
        state: Optional[str] = None,
        error_reason: Optional[str] = None,
        latest_stance: Optional[str] = None,
        latest_speech: Optional[str] = None,
        speaking: Optional[bool] = None,
        duration_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Streams a single participant's state/turn with monotonic `seq` for real-time Stage spotlight queue."""
        with self._lock:
            st = self.load()
            now = round(time.time(), 3)
            next_seq = int(st.get("seq") or 0) + 1
            st["seq"] = next_seq
            eff_round = int(round_id) if round_id is not None else int(st.get("current_round") or 1)
            for row in st.get("participants") or []:
                if row.get("id") == persona_id:
                    if mood:
                        row["mood"] = str(mood)
                    if state:
                        row["state"] = str(state)
                    if error_reason is not None:
                        row["error_reason"] = str(error_reason)[:240]
                    if latest_stance is not None and str(latest_stance).strip():
                        row["latest_stance"] = str(latest_stance).strip()[:240]
                    if latest_speech is not None and str(latest_speech).strip():
                        row["latest_speech"] = str(latest_speech).strip()[:1200]
                    if speaking is not None:
                        row["speaking"] = bool(speaking)
                    if duration_ms is not None:
                        row["duration_ms"] = max(0, int(duration_ms))
                    row["round_id"] = eff_round
                    row["seq"] = next_seq
                    row["updated_at"] = now
                    break
            st["updated_at"] = now
            _atomic_write_json(self.state_path, st)
            return st

    def update_round(
        self,
        *,
        current_round: int,
        phase: str,
        round_results: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]],
        speaking_next: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            st = self.load()
            now = round(time.time(), 3)
            next_seq = int(st.get("seq") or 0) + 1
            st["seq"] = next_seq
            by_id = {m["id"]: res for m, res in round_results}
            for row in st.get("participants") or []:
                pid = row.get("id")
                if pid in by_id:
                    res = by_id[pid]
                    row["mood"] = str(res.get("_synced_mood") or res.get("mood") or row.get("mood") or "default")
                    stance = str(res.get("final_verdict") or res.get("stance") or res.get("shift") or "").strip()
                    if stance:
                        row["latest_stance"] = stance[:240]
                    speech = str(res.get("speech") or "").strip()
                    if speech:
                        row["latest_speech"] = speech[:1200]
                    if res.get("_absent"):
                        row["state"] = str(res.get("_state") or "error")
                        row["error_reason"] = str(res.get("_error") or "")[:240]
                    else:
                        row["state"] = "thinking" if speaking_next else "done"
                        row["error_reason"] = ""
                    row["round_id"] = int(current_round)
                    row["seq"] = next_seq
                    row["updated_at"] = now
                elif speaking_next:
                    row["state"] = "thinking"
                    row["round_id"] = int(current_round)
                row["speaking"] = bool(speaking_next)
            st["current_round"] = int(current_round)
            st["phase"] = str(phase)
            st["updated_at"] = now
            _atomic_write_json(self.state_path, st)
            return st

    def finish_session(
        self,
        *,
        status: str = "completed",
        consensus: Optional[Dict[str, Any]] = None,
        error: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            st = self.load()
            now = round(time.time(), 3)
            st["seq"] = int(st.get("seq") or 0) + 1
            st["active"] = False
            st["status"] = status
            st["phase"] = "완료" if status == "completed" else f"종료 ({status})"
            st["updated_at"] = now
            st["finished_at"] = now
            if consensus is not None:
                st["consensus"] = consensus
            if error:
                st["error"] = mask_sensitive_text(str(error))[:500]
            for row in st.get("participants") or []:
                row["speaking"] = False
                if row.get("state") in ("thinking", "retrying"):
                    row["state"] = "done" if status == "completed" else "error"
            _atomic_write_json(self.state_path, st)
            return st


def format_council_report(
    *,
    topic: str,
    participants: Sequence[Dict[str, Any]],
    chair_id: str,
    rounds_data: Sequence[Dict[str, Any]],
    consensus: Optional[Dict[str, Any]] = None,
    backend: str = "workflow",
) -> str:
    """Renders a clean, token-efficient markdown transcript + consensus report for the caller agent."""
    lines: List[str] = [
        f"# Persona Council 결과 — {topic}",
        "",
        f"## 참여 멤버 (엔진: {backend})",
    ]
    for p in participants:
        chair_mark = " / 의장" if p["id"] == chair_id else ""
        model_lbl = format_model_spec_label(p["model"], p.get("effort", DEFAULT_COUNCIL_EFFORT))
        lines.append(f"- {p['display_name']} ({p['id']}{chair_mark}) | 담당: {p['specialty']} | 모델: {model_lbl}")

    for rinfo in rounds_data:
        rnum = rinfo["round"]
        rtitle = rinfo["title"]
        lines.extend(["", f"## Round {rnum} — {rtitle}"])
        for entry in rinfo["entries"]:
            member = entry["member"]
            res = entry["result"]
            mood = res.get("_synced_mood") or res.get("mood") or "default"
            usage = res.get("_usage") if isinstance(res.get("_usage"), dict) else {}
            think_tok = int(usage.get("thinking_tokens") or 0)
            think_part = f" | think={think_tok}tok" if think_tok > 0 else ""
            absent_part = f" | 불참({res.get('_state', 'error')})" if res.get("_absent") else ""
            lines.append("")
            lines.append(f"### {member['display_name']} [{member['id']}] | mood={mood}{think_part}{absent_part}")
            if res.get("stance"):
                lines.append(f"- 핵심 입장: {res['stance']}")
            if res.get("shift"):
                lines.append(f"- 입장 변화: {res['shift']}")
            if res.get("final_verdict"):
                lines.append(f"- 최종 판정: {res['final_verdict']}")
            lines.append(str(res.get("speech") or "").strip())
            for label, key in (
                ("핵심 포인트", "key_points"),
                ("질문·리스크", "questions_or_risks"),
                ("동의", "agreements"),
                ("반론·보완", "challenges"),
                ("실행 권고", "action_items"),
            ):
                items = res.get(key) or []
                if items:
                    lines.append(f"- {label}: " + " / ".join(str(x).strip() for x in items if str(x).strip()))

    if consensus:
        lines.extend(["", "## 최종 의장 합의안"])
        if consensus.get("summary"):
            lines.append(str(consensus["summary"]).strip())
        for label, key in (
            ("합의 사항", "consensus_points"),
            ("남은 트레이드오프", "open_tradeoffs"),
            ("권장 실행 순서", "recommended_next_steps"),
        ):
            items = consensus.get(key) or []
            if items:
                lines.append("")
                lines.append(f"### {label}")
                for item in items:
                    lines.append(f"- {str(item).strip()}")

    return "\n".join(lines).rstrip() + "\n"
