"""App-neutral runtime Protocol contracts for Method of Loci Layer 1/2/3 boundaries.

Layer 1 Core Kernel defines these contracts with zero imports from `addons/` or `sidecars/`.
Feature modules (Council, Stage Hub) depend only on these Protocols, while concrete app
integrations under `addons/<id>/` implement them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, runtime_checkable

from .registry import DEFAULT_COUNCIL_EFFORT, DEFAULT_COUNCIL_MODEL

_ERR_WIN_PATH_RE = re.compile(r"[a-zA-Z]:[\\/][^\s'\"`,;)]+")
_ERR_POSIX_PATH_RE = re.compile(r"(?<!:)/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+")
_ERR_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_ERR_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ERR_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_ERR_NUM_RE = re.compile(r"\b\d+\b")


def normalize_error_signature(category: str, error_text: str, *, max_len: int = 180) -> str:
    """Produces a deterministic cross-platform error signature for repeat-failure detection."""
    cat = str(category or "error").strip().lower() or "error"
    txt = str(error_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not txt:
        return f"{cat}:<empty>"
    cleaned = _ERR_ISO_TS_RE.sub("<TS>", txt)
    cleaned = _ERR_UUID_RE.sub("<UUID>", cleaned)
    cleaned = _ERR_WIN_PATH_RE.sub("<PATH>", cleaned)
    cleaned = _ERR_POSIX_PATH_RE.sub("<PATH>", cleaned)
    cleaned = _ERR_HEX_RE.sub("<HEX>", cleaned)
    cleaned = _ERR_NUM_RE.sub("<N>", cleaned)
    cleaned = re.sub(r"<PATH>(?::<N>)+", "<PATH>", cleaned)
    first_lines = " ".join(line.strip() for line in cleaned.splitlines()[:3] if line.strip())
    first_lines = re.sub(r"\s+", " ", first_lines).strip()
    if not first_lines:
        return f"{cat}:<empty>"
    return f"{cat}:{first_lines[:max(20, int(max_len))]}"


class TurnExecutionError(RuntimeError):
    """App-neutral typed turn error used by council/casual orchestrators for retry and absence handling."""

    def __init__(
        self,
        message: str,
        *,
        category: str = "error",
        retryable: bool = False,
        raw_output: str = "",
    ) -> None:
        super().__init__(message)
        self.category = category
        self.retryable = retryable
        self.raw_output = raw_output


@runtime_checkable
class TurnRunner(Protocol):
    """Protocol for executing a single structured LLM turn (implemented by app addons)."""

    runner_id: str

    def resolve_executable(self) -> Optional[str]:
        """Returns the runner executable path or identifier if available on this host."""
        ...

    def discover_models(
        self,
        *,
        force: bool = False,
        timeout: float = 8.0,
        cache_path: Optional[Path | str] = None,
    ) -> Dict[str, Any]:
        """Returns model catalog metadata (tiers, efforts, base_models, exact_models)."""
        ...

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
        timeout_seconds: int = 120,
        persona_label: str = "",
        max_retries: int = 1,
        retry_backoff_sec: float = 2.0,
        on_retry: Optional[Callable[[int, str], None]] = None,
    ) -> Dict[str, Any]:
        """Executes one structured turn and returns conversation_id, structured_output, response, usage, duration_seconds."""
        ...


@dataclass(frozen=True)
class StageHostCapabilities:
    """Declarative capability flags advertised by a StageHostProvider implementation."""

    telemetry: bool = False
    quota: bool = False
    conversations: bool = False
    slot_status: bool = False
    host_preload: bool = False

    def to_dict(self) -> Dict[str, bool]:
        return {
            "telemetry": bool(self.telemetry),
            "quota": bool(self.quota),
            "conversations": bool(self.conversations),
            "slot_status": bool(self.slot_status),
            "host_preload": bool(self.host_preload),
        }


@runtime_checkable
class StageHostProvider(Protocol):
    """Capability-based host integration contract consumed by the Persona Stage server."""

    host_id: str
    capabilities: StageHostCapabilities

    def scan_telemetry(self, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        """Returns privacy-safe metadata-only telemetry (must never expose reasoning text)."""
        ...

    def fetch_quota(self, *, force: bool = False) -> Dict[str, Any]:
        """Returns fail-closed quota status."""
        ...

    def conversations_available(self) -> bool:
        """Returns True when host conversation listing/creation RPC is available."""
        ...

    def list_conversations(self, *, page_size: int = 40, include_archived: bool = False) -> Dict[str, Any]:
        """Lists host conversations without exposing message transcripts or reasoning."""
        ...

    def create_conversation(
        self,
        *,
        title: str = "",
        prompt: str = "",
        model: str = "pro",
        project_id: str = "",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Creates a new conversation on the host app."""
        ...

    def inspect_slot_status(self) -> Dict[str, Any]:
        """Inspects host persona slot synchronization state."""
        ...

    def load_preload_js(self) -> Optional[str]:
        """Returns host-specific preload.js contents, or None to use the neutral fallback stub."""
        ...


class NullStageHostProvider:
    """App-neutral fail-closed StageHostProvider for standalone or non-Antigravity Stage runs."""

    host_id: str = "neutral"
    host_display_name: str = "Standalone"
    host_web_url: str = ""
    capabilities: StageHostCapabilities = StageHostCapabilities()

    def resolve_runtime_env(self, env: Mapping[str, str]) -> Dict[str, Any]:
        return {}

    def scan_telemetry(self, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        return {
            "available": False,
            "conversation_id": (conversation_id or "").strip() or None,
            "source_file": None,
            "privacy_mode": "metadata_only_zero_reasoning",
            "model": "",
            "model_label": "Idle",
            "activity": "idle",
            "context": {
                "tokens": 0,
                "window": 200_000,
                "compaction_threshold": 160_000,
                "used_pct": 0.0,
                "compaction_pct": 0.0,
                "checkpoint_count": 0,
                "last_checkpoint_step": 0,
                "last_checkpoint_at": "",
            },
            "kv_cache": {
                "last_input": 0,
                "last_cache_read": 0,
                "last_output": 0,
                "last_hit_pct": 0.0,
                "total_input": 0,
                "total_cache_read": 0,
                "total_output": 0,
                "total_hit_pct": 0.0,
            },
            "progress": {
                "turns": 0,
                "steps": 0,
                "last_step_type": "",
                "last_step_status": "",
                "last_tool": "",
                "pending_tools": 0,
                "last_event_at": "",
            },
        }

    def fetch_quota(self, *, force: bool = False) -> Dict[str, Any]:
        return {
            "available": False,
            "status": "fail_closed",
            "reason": "host_unavailable",
            "tier": "",
            "buckets": [],
        }

    def conversations_available(self) -> bool:
        return False

    def list_conversations(self, *, page_size: int = 40, include_archived: bool = False) -> Dict[str, Any]:
        return {
            "available": False,
            "reason": "host_unavailable",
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
        raise RuntimeError("host_unavailable")

    def inspect_slot_status(self) -> Dict[str, Any]:
        return {
            "configured": False,
            "synced": False,
            "active_persona": "",
            "detected_persona": "",
            "slot_plugin": "",
            "mtime_ns": 0,
        }

    def load_preload_js(self) -> Optional[str]:
        return None


__all__ = [
    "NullStageHostProvider",
    "StageHostCapabilities",
    "StageHostProvider",
    "TurnExecutionError",
    "TurnRunner",
    "normalize_error_signature",
]
