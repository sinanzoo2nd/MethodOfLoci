"""Zero-reasoning incremental transcript metadata scanner & Fail-Closed Antigravity quota client.

Privacy invariant:
- NEVER reads, stores, serializes, or transmits `thinking`, `content`, or tool argument bodies.
- Extracts ONLY numeric token counters, model ID, step type/status, tool names, and timestamps.
- Quota client strictly uses official `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`
  environment variables and fails closed (`available: false`) whenever unavailable or invalid.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

VALID_CONV_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,128}$")
V1_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")

# Model window & practical compaction thresholds (tokens; ~80% of native window)
MODEL_LIMITS: List[Tuple[str, int, int]] = [
    # (substring, context_window, compaction_threshold)
    ("gemini-4", 1_000_000, 800_000),
    ("gemini-3", 1_000_000, 800_000),
    ("gemini-2", 1_000_000, 800_000),
    ("claude", 200_000, 160_000),
    ("gpt-5", 400_000, 320_000),
    ("orchestrator", 1_000_000, 800_000),
]


def is_valid_conversation_id(conv_id: str) -> bool:
    raw = str(conv_id or "").strip()
    if not raw or ".." in raw or "\\" in raw:
        return False
    if VALID_CONV_ID_RE.match(raw):
        return True
    if raw.startswith("v1/"):
        parts = raw.split("/")
        return len(parts) == 4 and all(V1_SEGMENT_RE.match(p) for p in parts[1:])
    return False


def resolve_app_data_dir(override: Optional[Path | str] = None) -> Path:
    if override:
        return Path(override)
    for env_key in ("ANTIGRAVITY_SIDECAR_APP_DATA_DIR", "ANTIGRAVITY_APP_DATA_DIR"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return Path(val)
    return Path.home() / ".gemini" / "antigravity"


def resolve_model_limits(model_name: str) -> Tuple[int, int]:
    low = str(model_name or "").lower()
    for needle, ctx_win, compact_thr in MODEL_LIMITS:
        if needle in low:
            return ctx_win, compact_thr
    return 200_000, 160_000


def format_model_label(raw_model: str) -> str:
    raw = str(raw_model or "").strip()
    if not raw:
        return "Idle"
    # e.g. gemini-4-neon-xhigh -> Gemini 4 Neon (XHigh)
    parts = raw.split("-")
    pretty: List[str] = []
    effort: Optional[str] = None
    effort_map = {"xhigh": "XHigh", "high": "High", "medium": "Medium", "low": "Low", "minimal": "Minimal"}
    for idx, p in enumerate(parts):
        low = p.lower()
        if idx == len(parts) - 1 and low in effort_map:
            effort = effort_map[low]
        elif low == "gpt":
            pretty.append("GPT")
        else:
            pretty.append(p.capitalize())
    base = " ".join(pretty)
    return f"{base} · {effort}" if effort else base


def _safe_int(val: Any) -> int:
    try:
        n = int(val)
        return n if n >= 0 else 0
    except Exception:
        return 0


def _parse_iso_ts(raw: Optional[str]) -> Optional[float]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _extract_safe_step_meta(raw_line: bytes) -> Optional[Dict[str, Any]]:
    """Parses one JSONL transcript record and strips ALL text/reasoning/content payloads."""
    line = raw_line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line.decode("utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None

    # Strictly whitelist structural metadata; thinking/content/tool args are discarded immediately.
    step_type = str(obj.get("type") or "").upper()
    status = str(obj.get("status") or "").upper()
    source = str(obj.get("source") or "").upper()
    model = str(obj.get("model") or "").strip()
    created_at = str(obj.get("created_at") or "").strip()
    step_index = _safe_int(obj.get("step_index"))

    input_tokens = _safe_int(obj.get("input_tokens"))
    cache_read_tokens = _safe_int(obj.get("cache_read_tokens"))
    output_tokens = _safe_int(obj.get("output_tokens"))

    tool_names: List[str] = []
    raw_calls = obj.get("tool_calls")
    if isinstance(raw_calls, list):
        for tc in raw_calls[:12]:
            if isinstance(tc, dict):
                name = str(tc.get("name") or "").strip()
                if name:
                    tool_names.append(name[:64])

    return {
        "step_index": step_index,
        "source": source,
        "type": step_type,
        "status": status,
        "created_at": created_at,
        "model": model,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "tool_names": tool_names,
    }


class _ConvScanState:
    __slots__ = (
        "path",
        "offset",
        "size",
        "mtime_ns",
        "step_count",
        "turn_count",
        "checkpoint_count",
        "last_checkpoint_step",
        "last_checkpoint_at",
        "model",
        "last_input_tokens",
        "last_cache_read_tokens",
        "last_output_tokens",
        "total_input_tokens",
        "total_cache_read_tokens",
        "total_output_tokens",
        "last_step_type",
        "last_step_status",
        "last_tool_name",
        "pending_tool_calls",
        "last_event_at",
        "last_planner_had_tools",
    )

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.size = 0
        self.mtime_ns = 0
        self.step_count = 0
        self.turn_count = 0
        self.checkpoint_count = 0
        self.last_checkpoint_step = 0
        self.last_checkpoint_at = ""
        self.model = ""
        self.last_input_tokens = 0
        self.last_cache_read_tokens = 0
        self.last_output_tokens = 0
        self.total_input_tokens = 0
        self.total_cache_read_tokens = 0
        self.total_output_tokens = 0
        self.last_step_type = ""
        self.last_step_status = ""
        self.last_tool_name = ""
        self.pending_tool_calls = 0
        self.last_event_at = ""
        self.last_planner_had_tools = False


class IncrementalTranscriptScanner:
    """Incrementally scans transcript_full.jsonl (or transcript.jsonl) metadata only."""

    def __init__(self, *, app_data_dir: Optional[Path | str] = None) -> None:
        self.app_data_dir = resolve_app_data_dir(app_data_dir)
        self._lock = threading.Lock()
        self._states: Dict[str, _ConvScanState] = {}
        self._latest_cache: Tuple[float, Optional[str]] = (0.0, None)

    @property
    def brain_dir(self) -> Path:
        return self.app_data_dir / "brain"

    def find_latest_conversation_id(self) -> Optional[str]:
        now = time.monotonic()
        cached_at, cached_id = self._latest_cache
        if now - cached_at < 3.0 and cached_id:
            return cached_id

        brain = self.brain_dir
        if not brain.is_dir():
            return None

        best_mtime = -1
        best_id: Optional[str] = None
        try:
            for entry in brain.iterdir():
                if not entry.is_dir() or entry.name.startswith("."):
                    continue
                if not is_valid_conversation_id(entry.name):
                    continue
                logs_dir = entry / ".system_generated" / "logs"
                for fname in ("transcript_full.jsonl", "transcript.jsonl"):
                    cand = logs_dir / fname
                    try:
                        st = cand.stat()
                        if st.st_mtime_ns > best_mtime:
                            best_mtime = st.st_mtime_ns
                            best_id = entry.name
                        break
                    except OSError:
                        continue
        except OSError:
            return None

        self._latest_cache = (now, best_id)
        return best_id

    def _resolve_transcript_path(self, conversation_id: str) -> Optional[Path]:
        if not is_valid_conversation_id(conversation_id):
            return None
        brain_root = self.brain_dir.resolve()
        conv_dir = (brain_root / Path(*conversation_id.split("/"))).resolve()
        try:
            conv_dir.relative_to(brain_root)
        except ValueError:
            return None

        logs_dir = conv_dir / ".system_generated" / "logs"
        for fname in ("transcript_full.jsonl", "transcript.jsonl"):
            cand = logs_dir / fname
            if cand.is_file():
                return cand
        return None

    def _apply_step(self, st: _ConvScanState, meta: Dict[str, Any]) -> None:
        st.step_count += 1
        stype = meta["type"]
        status = meta["status"]
        st.last_step_type = stype
        st.last_step_status = status
        if meta["created_at"]:
            st.last_event_at = meta["created_at"]

        if stype == "USER_INPUT":
            st.turn_count += 1
            st.pending_tool_calls = 0
            st.last_planner_had_tools = False
        elif stype == "CHECKPOINT" or "CHECKPOINT" in stype or "COMPACT" in stype:
            st.checkpoint_count += 1
            st.last_checkpoint_step = meta["step_index"] or st.step_count
            st.last_checkpoint_at = meta["created_at"]
        elif stype == "PLANNER_RESPONSE":
            if meta["model"]:
                st.model = meta["model"]
            inp = meta["input_tokens"]
            crd = meta["cache_read_tokens"]
            out = meta["output_tokens"]
            if inp or crd or out:
                st.last_input_tokens = inp
                st.last_cache_read_tokens = crd
                st.last_output_tokens = out
                st.total_input_tokens += inp
                st.total_cache_read_tokens += crd
                st.total_output_tokens += out
            tools = meta["tool_names"]
            if tools:
                st.last_tool_name = tools[-1]
                st.pending_tool_calls = len(tools)
                st.last_planner_had_tools = True
            else:
                st.pending_tool_calls = 0
                st.last_planner_had_tools = False
        elif stype == "GENERIC" and status == "DONE":
            if st.pending_tool_calls > 0:
                st.pending_tool_calls -= 1

    def _derive_activity(self, st: _ConvScanState) -> str:
        if st.step_count == 0:
            return "idle"
        if st.last_step_status in ("ERROR", "FAILED"):
            return "error"
        if st.last_step_status == "RUNNING":
            return "tooling" if st.last_planner_had_tools else "thinking"
        if st.last_step_type == "USER_INPUT":
            return "thinking"
        if st.last_step_type == "PLANNER_RESPONSE":
            if st.last_planner_had_tools:
                return "tooling"
            # Recent completed reply -> "done", settles to "idle" after 25s
            ts = _parse_iso_ts(st.last_event_at)
            if ts is not None and (time.time() - ts) > 25.0:
                return "idle"
            return "done"
        if st.last_step_type == "GENERIC":
            ts = _parse_iso_ts(st.last_event_at)
            if ts is not None and (time.time() - ts) > 45.0:
                return "idle"
            return "tooling" if st.pending_tool_calls > 0 else "thinking"
        return "idle"

    def scan(self, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid or not is_valid_conversation_id(cid):
            cid = self.find_latest_conversation_id() or ""

        tpath = self._resolve_transcript_path(cid) if cid else None
        if tpath is None:
            return {
                "available": False,
                "conversation_id": cid or None,
                "source_file": None,
                "activity": "idle",
                "model": "",
                "model_label": "Waiting for session",
                "context": {
                    "tokens": 0,
                    "window_limit": 1_000_000,
                    "compaction_threshold": 200_000,
                    "compaction_pct": 0.0,
                    "window_pct": 0.0,
                    "checkpoint_count": 0,
                    "last_checkpoint_at": "",
                },
                "kv_cache": {
                    "last_hit_pct": 0.0,
                    "session_hit_pct": 0.0,
                    "last_cache_read": 0,
                    "last_input": 0,
                    "total_cache_read": 0,
                    "total_input": 0,
                    "total_output": 0,
                },
                "progress": {
                    "steps": 0,
                    "turns": 0,
                    "last_tool": "",
                    "last_event_at": "",
                },
                "privacy_mode": "metadata_only_zero_reasoning",
            }

        with self._lock:
            st = self._states.get(cid)
            try:
                fstat = tpath.stat()
            except OSError:
                return self.scan("")

            if st is None or st.path != tpath or fstat.st_size < st.offset:
                st = _ConvScanState(tpath)
                self._states[cid] = st
                # Bound in-memory conversation scan cache
                if len(self._states) > 16:
                    oldest_key = next(iter(self._states))
                    if oldest_key != cid:
                        self._states.pop(oldest_key, None)

            if fstat.st_size > st.offset or fstat.st_mtime_ns != st.mtime_ns:
                try:
                    with tpath.open("rb") as fh:
                        fh.seek(st.offset)
                        while True:
                            pos_before = fh.tell()
                            raw = fh.readline()
                            if not raw:
                                break
                            # Avoid parsing half-written trailing line during live appends
                            if not raw.endswith(b"\n"):
                                fh.seek(pos_before)
                                break
                            st.offset = fh.tell()
                            meta = _extract_safe_step_meta(raw)
                            if meta is not None:
                                self._apply_step(st, meta)
                    st.size = fstat.st_size
                    st.mtime_ns = fstat.st_mtime_ns
                except OSError:
                    pass

            ctx_tokens = st.last_input_tokens + st.last_cache_read_tokens + st.last_output_tokens
            win_limit, compact_thr = resolve_model_limits(st.model)
            compact_pct = round(min(100.0, (ctx_tokens / compact_thr) * 100.0), 1) if compact_thr else 0.0
            win_pct = round(min(100.0, (ctx_tokens / win_limit) * 100.0), 2) if win_limit else 0.0

            last_denom = st.last_input_tokens + st.last_cache_read_tokens
            last_hit_pct = round((st.last_cache_read_tokens / last_denom) * 100.0, 1) if last_denom > 0 else 0.0
            sess_denom = st.total_input_tokens + st.total_cache_read_tokens
            sess_hit_pct = round((st.total_cache_read_tokens / sess_denom) * 100.0, 1) if sess_denom > 0 else 0.0

            return {
                "available": True,
                "conversation_id": cid,
                "source_file": tpath.name,
                "activity": self._derive_activity(st),
                "model": st.model,
                "model_label": format_model_label(st.model),
                "context": {
                    "tokens": ctx_tokens,
                    "window_limit": win_limit,
                    "compaction_threshold": compact_thr,
                    "compaction_pct": compact_pct,
                    "window_pct": win_pct,
                    "checkpoint_count": st.checkpoint_count,
                    "last_checkpoint_at": st.last_checkpoint_at,
                },
                "kv_cache": {
                    "last_hit_pct": last_hit_pct,
                    "session_hit_pct": sess_hit_pct,
                    "last_cache_read": st.last_cache_read_tokens,
                    "last_input": st.last_input_tokens,
                    "total_cache_read": st.total_cache_read_tokens,
                    "total_input": st.total_input_tokens,
                    "total_output": st.total_output_tokens,
                },
                "progress": {
                    "steps": st.step_count,
                    "turns": st.turn_count,
                    "last_tool": st.last_tool_name,
                    "last_event_at": st.last_event_at,
                },
                "privacy_mode": "metadata_only_zero_reasoning",
            }


# =====================================================================
# Fail-Closed Quota Client (Official LS Connect Endpoint Only)
# =====================================================================
def _classify_model_family(label: str) -> str:
    low = str(label or "").lower()
    if "gemini" in low or "orchestrator" in low or "helium" in low:
        return "Gemini"
    if "claude" in low:
        return "Claude"
    if "gpt" in low:
        return "GPT"
    return "Other"


def parse_user_status_quota(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Parses `GetUserStatus` JSON into sanitized Fail-Closed quota buckets (strips PII)."""
    user_status = payload.get("userStatus")
    if not isinstance(user_status, dict):
        return {
            "available": False,
            "status": "fail_closed",
            "reason": "missing_user_status",
            "tier": "",
            "buckets": [],
        }

    tier_obj = user_status.get("userTier")
    tier_name = str(tier_obj.get("name") or "").strip() if isinstance(tier_obj, dict) else ""
    if not tier_name:
        plan_status = user_status.get("planStatus")
        if isinstance(plan_status, dict) and isinstance(plan_status.get("planInfo"), dict):
            tier_name = str(plan_status["planInfo"].get("planName") or "").strip()

    cascade = user_status.get("cascadeModelConfigData")
    configs = cascade.get("clientModelConfigs") if isinstance(cascade, dict) else None
    if not isinstance(configs, list):
        return {
            "available": False,
            "status": "fail_closed",
            "reason": "missing_model_configs",
            "tier": tier_name,
            "buckets": [],
        }

    grouped: Dict[str, Dict[str, Any]] = {}
    models_out: List[Dict[str, Any]] = []
    seen_model_ids = set()
    for entry in configs:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label") or "").strip()
        model_id = str(entry.get("modelId") or "").strip()
        qinfo = entry.get("quotaInfo")
        rem: Optional[float] = None
        reset_time = ""
        if isinstance(qinfo, dict):
            reset_time = str(qinfo.get("resetTime") or "").strip()
            if "remainingFraction" in qinfo:
                try:
                    rem = max(0.0, min(1.0, float(qinfo["remainingFraction"])))
                except Exception:
                    rem = None

        if label and model_id and not bool(entry.get("disabled")) and model_id not in seen_model_ids:
            seen_model_ids.add(model_id)
            models_out.append(
                {
                    "id": model_id,
                    "label": label,
                    "family": _classify_model_family(label),
                    "remaining_pct": round(rem * 100.0, 1) if rem is not None else None,
                    "tag": str(entry.get("tagTitle") or "").strip(),
                }
            )

        if not label or rem is None:
            continue
        family = _classify_model_family(label)
        cur = grouped.get(family)
        if cur is None:
            grouped[family] = {
                "family": family,
                "remaining_fraction": rem,
                "remaining_pct": round(rem * 100.0, 1),
                "reset_time": reset_time,
                "model_count": 1,
                "sample_labels": [label],
            }
        else:
            cur["model_count"] += 1
            if rem < cur["remaining_fraction"]:
                cur["remaining_fraction"] = rem
                cur["remaining_pct"] = round(rem * 100.0, 1)
            if reset_time and (not cur["reset_time"] or reset_time < cur["reset_time"]):
                cur["reset_time"] = reset_time
            if len(cur["sample_labels"]) < 3:
                cur["sample_labels"].append(label)

    if not grouped:
        return {
            "available": False,
            "status": "fail_closed",
            "reason": "no_quota_entries",
            "tier": tier_name,
            "buckets": [],
            "models": models_out,
        }

    order = {"Gemini": 0, "Claude": 1, "GPT": 2, "Other": 3}
    buckets = sorted(grouped.values(), key=lambda b: (order.get(b["family"], 9), b["family"]))
    return {
        "available": True,
        "status": "live",
        "reason": "",
        "tier": tier_name or "Antigravity",
        "buckets": buckets,
        "models": models_out,
        "fetched_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _resolve_agy_usage_executable() -> Optional[str]:
    """Finds official Antigravity CLI (`agy`) binary for 5-hour / weekly quota queries."""
    for cand in ("agy", "agy.exe", "agy.cmd"):
        found = shutil.which(cand)
        if found:
            return found
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        for rel in (Path(local_app) / "agy" / "bin" / "agy.exe", Path(local_app) / "agy" / "agy.exe"):
            if rel.is_file():
                return str(rel)
    return None


def parse_agy_usage_output(raw_text: str) -> Dict[str, Any]:
    """Parses official `agy usage` tab-delimited output into 5-hour + weekly Fail-Closed buckets."""
    grouped: Dict[str, Dict[str, Any]] = {}
    for raw_line in str(raw_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("\t") if p.strip()]
        if len(parts) < 3:
            continue
        group_raw, window_raw, pct_raw = parts[0], parts[1], parts[2]
        reset_iso = parts[3] if len(parts) >= 4 else ""
        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", pct_raw)
        if not pct_match:
            continue
        pct = max(0.0, min(100.0, float(pct_match.group(1))))

        low_grp = group_raw.lower()
        if "gemini" in low_grp or "orchestrator" in low_grp or "helium" in low_grp:
            family = "Gemini"
            display_label = "Gemini"
        elif "claude" in low_grp:
            family = "Claude"
            display_label = "Claude / GPT" if "gpt" in low_grp else "Claude"
        elif "gpt" in low_grp:
            family = "GPT"
            display_label = "GPT"
        else:
            family = "Other"
            display_label = group_raw

        entry = grouped.setdefault(
            family,
            {
                "family": family,
                "display_label": display_label,
                "remaining_fraction": pct / 100.0,
                "remaining_pct": round(pct, 1),
                "reset_time": reset_iso,
                "five_hour_pct": None,
                "five_hour_reset": "",
                "weekly_pct": None,
                "weekly_reset": "",
                "model_count": 1,
                "sample_labels": [group_raw],
                "source": "agy_usage",
            },
        )
        low_win = window_raw.lower()
        if "five hour" in low_win or "5 hour" in low_win or "5h" in low_win:
            entry["five_hour_pct"] = round(pct, 1)
            entry["five_hour_reset"] = reset_iso
        elif "week" in low_win:
            entry["weekly_pct"] = round(pct, 1)
            entry["weekly_reset"] = reset_iso

        # Primary bar shows the tightest active limit (5h prioritized for reset countdown)
        vals = [v for v in (entry["five_hour_pct"], entry["weekly_pct"]) if v is not None]
        if vals:
            min_pct = min(vals)
            entry["remaining_pct"] = round(min_pct, 1)
            entry["remaining_fraction"] = round(min_pct / 100.0, 4)
        if entry["five_hour_reset"]:
            entry["reset_time"] = entry["five_hour_reset"]
        elif entry["weekly_reset"] and not entry["reset_time"]:
            entry["reset_time"] = entry["weekly_reset"]

    if not grouped:
        return {
            "available": False,
            "status": "fail_closed",
            "reason": "agy_usage_empty",
            "tier": "",
            "buckets": [],
        }

    order = {"Gemini": 0, "Claude": 1, "GPT": 2, "Other": 3}
    buckets = sorted(grouped.values(), key=lambda b: (order.get(b["family"], 9), b["family"]))
    return {
        "available": True,
        "status": "live",
        "reason": "",
        "tier": "AGY USAGE",
        "source": "agy_usage",
        "buckets": buckets,
        "models": [],
        "fetched_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _merge_quota_with_agy_usage(ls_res: Dict[str, Any], agy_res: Dict[str, Any]) -> Dict[str, Any]:
    """Merges LS `GetUserStatus` models/tier with official `agy usage` 5-hour + weekly buckets."""
    if not agy_res.get("available"):
        return ls_res
    if not ls_res.get("available"):
        return agy_res

    agy_by_fam = {str(b.get("family") or ""): dict(b) for b in (agy_res.get("buckets") or []) if isinstance(b, dict)}
    merged_buckets: List[Dict[str, Any]] = []
    seen = set()
    for fam in ("Gemini", "Claude", "GPT", "Other"):
        if fam in agy_by_fam:
            merged_buckets.append(agy_by_fam[fam])
            seen.add(fam)
    for b in ls_res.get("buckets") or []:
        if not isinstance(b, dict):
            continue
        fam = str(b.get("family") or "")
        # Claude / GPT combined bucket in `agy usage` covers GPT as well when display_label mentions GPT
        if fam == "GPT" and "Claude" in agy_by_fam and "gpt" in str(agy_by_fam["Claude"].get("display_label") or "").lower():
            continue
        if fam not in seen:
            merged_buckets.append(dict(b))
            seen.add(fam)

    out = dict(ls_res)
    out["buckets"] = merged_buckets
    out["source"] = "ls+agy_usage"
    return out


class FailClosedQuotaClient:
    """Queries official Antigravity LanguageServerService/GetUserStatus and `agy usage` (5h + weekly).

    Strictly Fail-Closed: never guesses, fabricates, or probes undocumented ports.
    """

    def __init__(
        self,
        *,
        ls_address: Optional[str] = None,
        csrf_token: Optional[str] = None,
        ttl_seconds: float = 20.0,
        timeout_seconds: float = 2.5,
        enable_agy_usage: Optional[bool] = None,
        agy_bin: Optional[str] = None,
        agy_usage_ttl_seconds: float = 30.0,
    ) -> None:
        self._ls_address = ls_address
        self._csrf_token = csrf_token
        self._ttl_seconds = ttl_seconds
        self._timeout_seconds = timeout_seconds
        # Preserve strict offline test isolation when caller explicitly passes empty LS credentials
        if enable_agy_usage is None:
            self._enable_agy_usage = ls_address is None
        else:
            self._enable_agy_usage = bool(enable_agy_usage)
        self._agy_bin = agy_bin
        self._agy_usage_ttl_seconds = float(agy_usage_ttl_seconds)
        self._lock = threading.Lock()
        self._cached_at: float = 0.0
        self._cached_result: Optional[Dict[str, Any]] = None
        self._usage_cached_at: float = 0.0
        self._usage_cached_result: Optional[Dict[str, Any]] = None
        self._usage_in_flight: bool = False
        self._usage_error_retry_sec: float = 8.0
        if self._enable_agy_usage:
            self._trigger_agy_usage_background()

    def _resolve_credentials(self) -> Tuple[str, str]:
        addr = (self._ls_address if self._ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
        tok = (self._csrf_token if self._csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
        return addr, tok

    @staticmethod
    def _build_agy_env() -> Dict[str, str]:
        """Builds subprocess env that disables `agy --bg-updater` (must be literal 'true')."""
        env = dict(os.environ)
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        return env

    def _run_agy_usage_subprocess(self) -> Dict[str, Any]:
        exe = self._agy_bin or _resolve_agy_usage_executable()
        if not exe:
            return {"available": False, "status": "fail_closed", "reason": "agy_not_found", "buckets": []}
        try:
            kwargs: Dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 15.0,
                "check": False,
                "env": self._build_agy_env(),
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run([exe, "usage"], **kwargs)
            if proc.returncode != 0:
                return {
                    "available": False,
                    "status": "fail_closed",
                    "reason": f"agy_usage_exit_{proc.returncode}",
                    "buckets": [],
                }
            return parse_agy_usage_output(proc.stdout)
        except Exception as exc:
            return {
                "available": False,
                "status": "fail_closed",
                "reason": f"agy_usage_failed:{type(exc).__name__}",
                "buckets": [],
            }

    def _trigger_agy_usage_background(self) -> None:
        with self._lock:
            if not self._enable_agy_usage or self._usage_in_flight:
                return
            self._usage_in_flight = True

        def _worker() -> None:
            res = self._run_agy_usage_subprocess()
            done_at = time.monotonic()
            with self._lock:
                self._usage_in_flight = False
                if res.get("available"):
                    self._usage_cached_result = res
                    self._usage_cached_at = done_at
                    # Invalidate outer LS+usage merged cache so next poll picks up fresh 5h/weekly immediately
                    self._cached_at = 0.0
                else:
                    # Keep last-good agy usage if we had one, and retry sooner on transient failure
                    if self._usage_cached_result is None or not self._usage_cached_result.get("available"):
                        self._usage_cached_result = res
                    self._usage_cached_at = done_at - max(0.0, self._agy_usage_ttl_seconds - self._usage_error_retry_sec)

        threading.Thread(target=_worker, name="loci-agy-usage", daemon=True).start()

    def _fetch_agy_usage(self, *, force: bool = False) -> Dict[str, Any]:
        if not self._enable_agy_usage:
            return {"available": False, "status": "fail_closed", "reason": "agy_usage_disabled", "buckets": []}
        now = time.monotonic()
        if force:
            res = self._run_agy_usage_subprocess()
            with self._lock:
                self._usage_cached_at = time.monotonic()
                if res.get("available") or self._usage_cached_result is None:
                    self._usage_cached_result = res
                return dict(self._usage_cached_result)

        with self._lock:
            cached = dict(self._usage_cached_result) if self._usage_cached_result is not None else None
            stale = cached is None or (now - self._usage_cached_at) >= self._agy_usage_ttl_seconds
        if stale:
            self._trigger_agy_usage_background()
        return cached or {"available": False, "status": "fail_closed", "reason": "agy_usage_warming", "buckets": []}

    @staticmethod
    def _quota_semantic_key(res: Optional[Dict[str, Any]]) -> Any:
        if not isinstance(res, dict):
            return None
        return (
            bool(res.get("available")),
            str(res.get("status") or ""),
            str(res.get("reason") or ""),
            str(res.get("tier") or ""),
            str(res.get("source") or ""),
            res.get("buckets"),
            res.get("models"),
        )

    def fetch(self, *, force: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if not force and self._cached_result is not None and (now - self._cached_at) < self._ttl_seconds:
                return dict(self._cached_result)
            prev_cached = dict(self._cached_result) if self._cached_result is not None else None

        addr, tok = self._resolve_credentials()
        if not addr or not tok:
            ls_res: Dict[str, Any] = {
                "available": False,
                "status": "fail_closed",
                "reason": "ls_env_unavailable",
                "tier": "",
                "buckets": [],
            }
        else:
            host_part = addr.split(":", 1)[0].lower()
            if host_part not in ("localhost", "127.0.0.1", "[::1]"):
                ls_res = {
                    "available": False,
                    "status": "fail_closed",
                    "reason": "non_loopback_rejected",
                    "tier": "",
                    "buckets": [],
                }
            else:
                url = f"http://{addr}/exa.language_server_pb.LanguageServerService/GetUserStatus"
                req = urllib.request.Request(
                    url,
                    data=b"{}",
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "x-codeium-csrf-token": tok,
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=self._timeout_seconds) as resp:
                        if getattr(resp, "status", 200) != 200:
                            raise RuntimeError(f"http_{getattr(resp, 'status', 0)}")
                        raw = resp.read(512 * 1024)
                    data = json.loads(raw.decode("utf-8", errors="replace"))
                    if not isinstance(data, dict):
                        raise ValueError("invalid_json_object")
                    ls_res = parse_user_status_quota(data)
                except Exception as exc:
                    ls_res = {
                        "available": False,
                        "status": "fail_closed",
                        "reason": f"rpc_failed:{type(exc).__name__}",
                        "tier": "",
                        "buckets": [],
                    }

        agy_res = self._fetch_agy_usage(force=force)
        res = _merge_quota_with_agy_usage(ls_res, agy_res)

        # Preserve `fetched_at` when quota data is unchanged so `/api/snapshot` ETag 304 stays steady
        if prev_cached and self._quota_semantic_key(prev_cached) == self._quota_semantic_key(res):
            if "fetched_at" in prev_cached:
                res["fetched_at"] = prev_cached["fetched_at"]

        with self._lock:
            self._cached_at = now
            self._cached_result = res
        return dict(res)


def _is_loopback_address(addr: str) -> bool:
    host_part = str(addr or "").strip().split(":", 1)[0].lower()
    return host_part in ("localhost", "127.0.0.1", "[::1]")


def _sanitize_conversation_item(raw: Any) -> Optional[Dict[str, Any]]:
    """Extracts strictly non-reasoning metadata from an Antigravity Conversation object."""
    if not isinstance(raw, dict):
        return None
    cid = str(raw.get("id") or "").strip()
    if not cid:
        return None
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    ann = raw.get("annotations") if isinstance(raw.get("annotations"), dict) else {}
    st = raw.get("state") if isinstance(raw.get("state"), dict) else {}
    title = str(ann.get("title") or "").strip()
    summary = str(st.get("summary") or "").strip()
    return {
        "id": cid,
        "title": title or summary or f"Session {cid[:8]}",
        "has_custom_title": bool(title),
        "project_id": str(meta.get("projectId") or "").strip(),
        "run_state": str(st.get("runState") or "RUN_STATE_IDLE"),
        "update_time": str(st.get("updateTime") or meta.get("createTime") or ""),
        "pinned": bool(ann.get("pinned", False)),
    }


class ConversationServiceClient:
    """Official loopback Connect HTTP+JSON client for Antigravity ConversationService.

    Strictly uses `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`.
    Never reads or exposes message transcripts or reasoning text.
    """

    def __init__(
        self,
        *,
        ls_address: Optional[str] = None,
        csrf_token: Optional[str] = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._ls_address = ls_address
        self._csrf_token = csrf_token
        self._timeout_seconds = timeout_seconds

    def _resolve_credentials(self) -> Tuple[str, str]:
        addr = (
            self._ls_address if self._ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        ).strip()
        tok = (
            self._csrf_token if self._csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        ).strip()
        return addr, tok

    def is_available(self) -> bool:
        addr, tok = self._resolve_credentials()
        return bool(addr and tok and _is_loopback_address(addr))

    def _post_rpc(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        addr, tok = self._resolve_credentials()
        if not addr or not tok:
            raise RuntimeError("ls_env_unavailable")
        if not _is_loopback_address(addr):
            raise RuntimeError("non_loopback_rejected")

        url = f"http://{addr}/product.v1.ConversationService/{method}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": tok,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_seconds) as resp:
                raw = resp.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(4096).decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            raise RuntimeError(f"http_{exc.code}: {err_body[:180] or exc.reason}") from exc
        data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        if not isinstance(data, dict):
            raise RuntimeError("invalid_json_object")
        return data

    def list_conversations(self, *, page_size: int = 40, include_archived: bool = False) -> Dict[str, Any]:
        if not self.is_available():
            return {
                "available": False,
                "reason": "ls_env_unavailable",
                "conversations": [],
                "projects": [],
                "project_items": [],
            }
        try:
            data = self._post_rpc(
                "ListConversations",
                {
                    "pageSize": max(1, min(100, int(page_size))),
                    "includeArchived": bool(include_archived),
                },
            )
            items: List[Dict[str, Any]] = []
            projects: List[str] = []
            proj_meta: Dict[str, Dict[str, Any]] = {}
            for raw_conv in data.get("conversations") or []:
                cleaned = _sanitize_conversation_item(raw_conv)
                if cleaned is None:
                    continue
                items.append(cleaned)
                pid = cleaned.get("project_id") or ""
                if pid and pid != "outside-of-project":
                    if pid not in proj_meta:
                        projects.append(pid)
                        proj_meta[pid] = {
                            "id": pid,
                            "sample_title": cleaned.get("title") or "",
                            "conversation_count": 1,
                            "last_update": cleaned.get("update_time") or "",
                        }
                    else:
                        proj_meta[pid]["conversation_count"] += 1
                        if not proj_meta[pid]["sample_title"] and cleaned.get("title"):
                            proj_meta[pid]["sample_title"] = cleaned["title"]
            return {
                "available": True,
                "reason": "",
                "conversations": items,
                "projects": projects,
                "project_items": [proj_meta[p] for p in projects],
            }
        except Exception as exc:
            return {
                "available": False,
                "reason": str(exc)[:200],
                "conversations": [],
                "projects": [],
                "project_items": [],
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
        payload: Dict[str, Any] = {}
        cleaned_title = str(title or "").strip()[:160]
        cleaned_prompt = str(prompt or "").strip()[:16000]
        cleaned_model = str(model or "pro").strip()[:80]
        cleaned_proj = str(project_id or "").strip()[:160]

        if cleaned_title:
            payload["title"] = cleaned_title
        if cleaned_model:
            payload["model"] = cleaned_model
        if cleaned_proj and cleaned_proj != "outside-of-project":
            payload["projectId"] = cleaned_proj
        if tags:
            cleaned_tags = [str(t).strip()[:40] for t in tags if str(t).strip()]
            if cleaned_tags:
                payload["tags"] = cleaned_tags[:8]
        if cleaned_prompt:
            payload["prompt"] = [{"text": cleaned_prompt}]

        data = self._post_rpc("CreateConversation", payload)
        conv = _sanitize_conversation_item(data.get("conversation"))
        if conv is None:
            raise RuntimeError("conversation_missing_in_response")
        return conv
