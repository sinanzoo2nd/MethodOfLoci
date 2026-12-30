"""Antigravity CLI (`agy`) TurnRunner implementation owned by `addons/antigravity`."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from loci.contracts import TurnExecutionError, normalize_error_signature
from loci.prompt_privacy import build_locked_persona_env
from loci.registry import (
    DEFAULT_COUNCIL_EFFORT,
    DEFAULT_COUNCIL_MODEL,
    VALID_COUNCIL_EFFORTS,
    VALID_COUNCIL_TIERS,
    _atomic_write_json,
    normalize_council_effort,
    normalize_council_model,
    split_model_effort_suffix,
)
from loci.storage import DEFAULT_DB_PATH

DEFAULT_MODEL_CATALOG_CACHE_PATH = DEFAULT_DB_PATH.parent / ".agy_models_cache.json"
DEFAULT_AGY_TURN_TIMEOUT_SEC = 180
DEFAULT_RETRY_BACKOFF_SEC = 1.2

_MODEL_CATALOG_CACHE: Tuple[float, Optional[Dict[str, Any]]] = (0.0, None)
_CODE_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


class AgyTurnError(TurnExecutionError):
    """Typed error for `agy` CLI turn failures."""


def build_agy_subprocess_env(
    *,
    locked_persona: Optional[str] = None,
    persona_secret: Optional[str] = None,
    isolated_worker: bool = False,
) -> Dict[str, str]:
    """Returns env for non-interactive `agy` calls with background auto-updater disabled
    and optional immutable orchestrator-bound persona identity.

    Must be the literal string ``"true"`` (numeric ``"1"`` still spawns ``agy --bg-updater``
    which launches ``agy --version`` without ``CREATE_NO_WINDOW`` and flashes a console window).
    """
    env = dict(os.environ)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    if locked_persona:
        env = build_locked_persona_env(
            locked_persona,
            base_env=env,
            secret=persona_secret,
            isolated_worker=isolated_worker,
        )
    elif isolated_worker:
        env["LOCI_ISOLATED_WORKER"] = "1"
    return env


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
    agy_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """Queries `agy models` (cached 60s in memory + persisted on disk) for dynamic pickers."""
    global _MODEL_CATALOG_CACHE
    now = time.monotonic()
    cached_at, cached_val = _MODEL_CATALOG_CACHE
    if not force and agy_bin is None and cached_val is not None and (now - cached_at) < 60.0:
        return dict(cached_val)

    cpath = Path(cache_path) if cache_path is not None else None
    disk_cached = load_cached_model_catalog(cpath) if cpath is not None else None

    exe = agy_bin or resolve_agy_executable()
    if not exe:
        if disk_cached and disk_cached.get("exact_models"):
            res = dict(disk_cached)
            res["source"] = "disk_cache"
            res["error"] = "agy CLI not found on PATH (using cached catalog)"
            if agy_bin is None:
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
        if agy_bin is None:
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
            "env": build_agy_subprocess_env(),
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run([exe, "models"], **kwargs)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:200])
        parsed = parse_agy_models_output(proc.stdout)
        res = {
            "available": bool(parsed["exact_models"]),
            "source": "agy_cli",
            "agy_bin": exe,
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
            res["agy_bin"] = exe
            res["error"] = str(exc)[:200]
        else:
            res = {
                "available": False,
                "source": "fallback",
                "agy_bin": exe,
                "error": str(exc)[:200],
                "tiers": list(VALID_COUNCIL_TIERS),
                "efforts": list(VALID_COUNCIL_EFFORTS),
                "base_models": [],
                "exact_models": [],
            }
    if agy_bin is None:
        _MODEL_CATALOG_CACHE = (now, res)
    return dict(res)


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
    for line in reversed(raw.splitlines()):
        cand = line.strip()
        if cand.startswith("{") and cand.endswith("}"):
            try:
                parsed = json.loads(cand)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue
    objs = _extract_balanced_json_objects(raw)
    if objs:
        return objs[-1]
    return None


def _is_effort_unsupported_error(text: str) -> bool:
    low = str(text or "").lower()
    if "effort" not in low and "thinking" not in low:
        return False
    return any(
        tok in low
        for tok in (
            "unsupported",
            "not supported",
            "invalid",
            "unknown flag",
            "cannot be used",
            "conflict",
            "does not support",
            "unrecognized",
        )
    )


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


def _validate_required_keys(
    structured: Dict[str, Any],
    required_keys: Optional[Sequence[str]],
    *,
    raw_output: str = "",
) -> None:
    if not required_keys:
        return
    missing = [str(k) for k in required_keys if str(k) not in structured or structured.get(str(k)) is None]
    if missing:
        raise AgyTurnError(
            f"agy turn missing required structured_output keys: {', '.join(missing)}",
            category="format_error",
            retryable=True,
            raw_output=raw_output[:2000],
        )


def parse_agy_stream_json_output(
    stdout_text: str,
    stderr_text: str = "",
    *,
    required_keys: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Parses NDJSON (`--output-format stream-json`) safely, flagging truncated lines and missing result events."""
    raw = str(stdout_text or "")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        detail = (stderr_text or "empty stream-json output").strip()[:300]
        raise AgyTurnError(
            f"Failed to parse agy stream-json output: {detail}",
            category="format_error",
            retryable=True,
            raw_output=raw[:2000],
        )

    events: List[Dict[str, Any]] = []
    truncated_last = False
    for idx, ln in enumerate(lines):
        try:
            obj = json.loads(ln)
        except Exception:
            if idx == len(lines) - 1:
                truncated_last = True
                continue
            raise AgyTurnError(
                f"Corrupted NDJSON line #{idx + 1} in agy stream-json output",
                category="format_error",
                retryable=True,
                raw_output=raw[:2000],
            )
        if isinstance(obj, dict):
            events.append(obj)

    if truncated_last:
        raise AgyTurnError(
            "Truncated trailing NDJSON line in agy stream-json output",
            category="format_error",
            retryable=True,
            raw_output=raw[:2000],
        )

    result_env: Optional[Dict[str, Any]] = None
    for ev in reversed(events):
        ev_type = str(ev.get("type") or "").strip().lower()
        if ev_type == "result" or "structured_output" in ev or "status" in ev:
            result_env = ev
            break

    if result_env is None:
        raise AgyTurnError(
            "Missing final result event in agy stream-json output",
            category="format_error",
            retryable=True,
            raw_output=raw[:2000],
        )

    inner = result_env.get("result") if isinstance(result_env.get("result"), dict) else result_env
    return parse_agy_json_output(
        json.dumps(inner, ensure_ascii=False),
        stderr_text,
        required_keys=required_keys,
    )


def parse_agy_json_output(
    stdout_text: str,
    stderr_text: str = "",
    *,
    required_keys: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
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

    _validate_required_keys(
        structured,
        required_keys,
        raw_output=str(envelope.get("response") or stdout_text),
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
    locked_persona: Optional[str] = None,
    persona_secret: Optional[str] = None,
    isolated_worker: bool = False,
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
        "env": build_agy_subprocess_env(
            locked_persona=locked_persona,
            persona_secret=persona_secret,
            isolated_worker=isolated_worker,
        ),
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
    locked_persona: Optional[str] = None,
    persona_secret: Optional[str] = None,
    isolated_worker: bool = False,
    schema_required_keys: Optional[Sequence[str]] = None,
    error_repeat_limit: int = 2,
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
    cur_effort = effort
    retries = max(0, int(max_retries))
    repeat_cap = max(1, int(error_repeat_limit))
    effort_fallback_used = False
    error_sig_counts: Dict[str, int] = {}

    def _attach_timing(parsed: Dict[str, Any], start_ts: float) -> Dict[str, Any]:
        wall_ms = int(round((time.monotonic() - start_ts) * 1000))
        api_dur_sec = float(parsed.get("duration_seconds") or 0.0)
        api_dur_ms = int(round(max(0.0, api_dur_sec) * 1000))
        out = dict(parsed)
        out["wall_ms"] = wall_ms
        if api_dur_ms > 0:
            if not cur_resume and api_dur_ms <= wall_ms:
                out["startup_overhead_ms"] = max(0, wall_ms - api_dur_ms)
            else:
                out["startup_overhead_ms"] = None
        return out

    for attempt in range(retries + 1):
        t_attempt = time.monotonic()
        try:
            rc, stdout_text, stderr_text = await _exec_agy_once_async(
                exe,
                cur_prompt,
                schema_path,
                model=model,
                effort=cur_effort,
                resume_id=cur_resume,
                cwd=cwd,
                readonly=readonly,
                timeout_seconds=timeout_seconds,
                locked_persona=locked_persona,
                persona_secret=persona_secret,
                isolated_worker=isolated_worker,
            )
            if rc != 0:
                env = _extract_json_object_from_text(stdout_text)
                err_detail = str(env["error"]) if (env and env.get("error")) else (stderr_text or stdout_text).strip()[:300]
                if cur_effort != DEFAULT_COUNCIL_EFFORT and not effort_fallback_used and _is_effort_unsupported_error(err_detail):
                    effort_fallback_used = True
                    cur_effort = DEFAULT_COUNCIL_EFFORT
                    t_retry = time.monotonic()
                    rc2, stdout2, stderr2 = await _exec_agy_once_async(
                        exe,
                        cur_prompt,
                        schema_path,
                        model=model,
                        effort=cur_effort,
                        resume_id=cur_resume,
                        cwd=cwd,
                        readonly=readonly,
                        timeout_seconds=timeout_seconds,
                        locked_persona=locked_persona,
                        persona_secret=persona_secret,
                        isolated_worker=isolated_worker,
                    )
                    if rc2 == 0:
                        return _attach_timing(
                            parse_agy_json_output(stdout2, stderr2, required_keys=schema_required_keys),
                            t_retry,
                        )
                    env2 = _extract_json_object_from_text(stdout2)
                    err_detail = str(env2["error"]) if (env2 and env2.get("error")) else (stderr2 or stdout2).strip()[:300]
                    rc = rc2
                    stdout_text, stderr_text = stdout2, stderr2
                is_to = "timeout" in err_detail.lower() or "deadline" in err_detail.lower()
                raise AgyTurnError(
                    f"{tag}agy exited {rc}: {err_detail}",
                    category="timeout" if is_to else "error",
                    retryable=is_to or _is_transient_error_text(err_detail),
                    raw_output=(stdout_text or stderr_text)[:2000],
                )
            return _attach_timing(
                parse_agy_json_output(stdout_text, stderr_text, required_keys=schema_required_keys),
                t_attempt,
            )
        except AgyTurnError as exc:
            sig = normalize_error_signature(exc.category, str(exc))
            error_sig_counts[sig] = error_sig_counts.get(sig, 0) + 1
            repeat_tripped = error_sig_counts[sig] >= repeat_cap
            if attempt >= retries or not exc.retryable or repeat_tripped:
                suffix = f" [circuit_breaker:{sig}]" if repeat_tripped and attempt < retries else ""
                raise AgyTurnError(
                    (f"{tag}{exc}" if not str(exc).startswith(tag) else str(exc)) + suffix,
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


class AgyTurnRunner:
    """TurnRunner Protocol implementation backed by Antigravity CLI (`agy`)."""

    runner_id: str = "antigravity_agy"

    def __init__(self, *, agy_bin: Optional[str] = None) -> None:
        self._agy_bin = agy_bin

    def resolve_executable(self) -> Optional[str]:
        return self._agy_bin or resolve_agy_executable()

    def discover_models(
        self,
        *,
        force: bool = False,
        timeout: float = 8.0,
        cache_path: Optional[Path | str] = DEFAULT_MODEL_CATALOG_CACHE_PATH,
    ) -> Dict[str, Any]:
        return discover_available_models(
            force=force,
            timeout=timeout,
            cache_path=cache_path,
            agy_bin=self._agy_bin,
        )

    async def run_turn_async(
        self,
        prompt: str,
        schema_path: Path,
        *,
        model: str = DEFAULT_COUNCIL_MODEL,
        effort: str = DEFAULT_COUNCIL_EFFORT,
        resume_id: Optional[str] = None,
        cwd: Optional[Path | str] = None,
        readonly: bool = True,
        timeout_seconds: int = DEFAULT_AGY_TURN_TIMEOUT_SEC,
        persona_label: str = "",
        max_retries: int = 1,
        retry_backoff_sec: float = DEFAULT_RETRY_BACKOFF_SEC,
        on_retry: Optional[Callable[[int, str], None]] = None,
        locked_persona: Optional[str] = None,
        persona_secret: Optional[str] = None,
        isolated_worker: bool = False,
        schema_required_keys: Optional[Sequence[str]] = None,
        error_repeat_limit: int = 2,
    ) -> Dict[str, Any]:
        return await run_agy_turn_async(
            prompt,
            schema_path,
            model=model,
            effort=effort,
            resume_id=resume_id,
            cwd=cwd,
            readonly=readonly,
            timeout_seconds=timeout_seconds,
            agy_bin=self._agy_bin,
            persona_label=persona_label,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            on_retry=on_retry,
            locked_persona=locked_persona,
            persona_secret=persona_secret,
            isolated_worker=isolated_worker,
            schema_required_keys=schema_required_keys,
            error_repeat_limit=error_repeat_limit,
        )


__all__ = [
    "AgyTurnError",
    "AgyTurnRunner",
    "DEFAULT_AGY_TURN_TIMEOUT_SEC",
    "DEFAULT_MODEL_CATALOG_CACHE_PATH",
    "DEFAULT_RETRY_BACKOFF_SEC",
    "_extract_balanced_json_objects",
    "_extract_json_object_from_text",
    "build_agy_model_flags",
    "discover_available_models",
    "load_cached_model_catalog",
    "parse_agy_json_output",
    "parse_agy_models_output",
    "parse_agy_stream_json_output",
    "resolve_agy_executable",
    "run_agy_turn_async",
]
