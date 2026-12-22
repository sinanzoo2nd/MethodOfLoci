"""Stdlib Server-Sent Events (SSE) Event Bus for `loci-stage` and `loci-daemon` (v4.10.0 / P3).

Pure Python stdlib, Layer 2 module (zero `addons/*` imports, zero external brokers):
- Bounded semaphore client cap (`503 sse_capacity_exceeded` polling downgrade when saturated).
- Configurable keepalive interval (`LOCI_SSE_KEEPALIVE_SEC`, default `20`s).
- `<epoch>:<seq>` event IDs with ring-buffer replay and immediate `event: resync` on restart/overflow.
- Deterministic `shutdown_event` / `close()` wake-and-close hook so daemon shutdown never hangs.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Mapping, Optional, Tuple

DEFAULT_SSE_KEEPALIVE_SEC = 20.0
MIN_SSE_KEEPALIVE_SEC = 0.2
MAX_SSE_KEEPALIVE_SEC = 120.0
DEFAULT_SSE_MAX_CLIENTS = 6
DEFAULT_SSE_HISTORY_SIZE = 128


def parse_sse_keepalive_sec(env: Optional[Mapping[str, str]] = None, *, override: Optional[float] = None) -> float:
    raw: Any = override
    if raw is None:
        env_map: Mapping[str, str] = env if env is not None else os.environ
        raw = env_map.get("LOCI_SSE_KEEPALIVE_SEC")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_SSE_KEEPALIVE_SEC
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_SSE_KEEPALIVE_SEC
    return max(MIN_SSE_KEEPALIVE_SEC, min(MAX_SSE_KEEPALIVE_SEC, val))


def parse_sse_max_clients(env: Optional[Mapping[str, str]] = None, *, override: Optional[int] = None) -> int:
    raw: Any = override
    if raw is None:
        env_map: Mapping[str, str] = env if env is not None else os.environ
        raw = env_map.get("LOCI_SSE_MAX_CLIENTS")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_SSE_MAX_CLIENTS
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_SSE_MAX_CLIENTS
    return max(1, min(64, val))


def format_sse_frame(
    *,
    event: str,
    data: Any,
    event_id: str = "",
) -> bytes:
    """Encodes a single UTF-8 SSE event frame."""
    lines: List[str] = []
    if event_id:
        lines.append(f"id: {event_id}")
    if event:
        lines.append(f"event: {event}")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    for part in payload.splitlines() or ["{}"]:
        lines.append(f"data: {part}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def parse_last_event_id(raw: str) -> Tuple[Optional[str], Optional[int]]:
    text = str(raw or "").strip()
    if not text or ":" not in text:
        return None, None
    ep, seq_s = text.split(":", 1)
    ep = ep.strip()
    seq_s = seq_s.strip()
    if not ep or not seq_s.isdigit():
        return None, None
    return ep, int(seq_s)


class SSEEventBus:
    """Thread-safe in-memory SSE broker with ring-buffer replay and bounded concurrency."""

    def __init__(
        self,
        *,
        keepalive_sec: float = DEFAULT_SSE_KEEPALIVE_SEC,
        max_clients: int = DEFAULT_SSE_MAX_CLIENTS,
        history_size: int = DEFAULT_SSE_HISTORY_SIZE,
        epoch: Optional[str] = None,
    ) -> None:
        self.epoch: str = str(epoch or secrets.token_hex(6))
        self.keepalive_sec: float = parse_sse_keepalive_sec(override=keepalive_sec)
        self.max_clients: int = parse_sse_max_clients(override=max_clients)
        self.history_size: int = max(8, int(history_size))

        self._cond = threading.Condition()
        self._seq: int = 0
        self._history: Deque[Tuple[int, str, str, Dict[str, Any]]] = deque(maxlen=self.history_size)
        self._closed: bool = False
        self._sem = threading.BoundedSemaphore(self.max_clients)
        self._active_clients: int = 0

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    @property
    def latest_seq(self) -> int:
        with self._cond:
            return self._seq

    @property
    def latest_event_id(self) -> str:
        with self._cond:
            return f"{self.epoch}:{self._seq}"

    def reopen(self) -> None:
        with self._cond:
            self._closed = False

    def acquire_slot(self) -> bool:
        if self.closed:
            return False
        if not self._sem.acquire(blocking=False):
            return False
        with self._cond:
            if self._closed:
                self._sem.release()
                return False
            self._active_clients += 1
            return True

    def release_slot(self) -> None:
        with self._cond:
            if self._active_clients > 0:
                self._active_clients -= 1
        try:
            self._sem.release()
        except ValueError:
            pass

    def publish(self, event_type: str, data: Optional[Dict[str, Any]] = None) -> str:
        etype = str(event_type or "message").strip() or "message"
        payload = dict(data) if isinstance(data, Mapping) else {}
        with self._cond:
            if self._closed:
                return f"{self.epoch}:{self._seq}"
            self._seq += 1
            seq = self._seq
            eid = f"{self.epoch}:{seq}"
            self._history.append((seq, eid, etype, payload))
            self._cond.notify_all()
            return eid

    def replay_or_resync(self, last_event_id: str) -> Tuple[str, List[Tuple[int, str, str, Dict[str, Any]]], str]:
        """Inspects `Last-Event-ID` returning `(mode, missed_events, reason)`.

        Modes: `"fresh"`, `"current"`, `"replay"`, `"resync"`.
        """
        raw = str(last_event_id or "").strip()
        with self._cond:
            if not raw:
                return "fresh", [], ""
            ep, seq = parse_last_event_id(raw)
            if ep is None or seq is None:
                return "resync", [], "invalid_last_event_id"
            if ep != self.epoch:
                return "resync", [], "epoch_mismatch"
            if seq == self._seq:
                return "current", [], ""
            if seq > self._seq:
                return "resync", [], "future_seq"
            if not self._history:
                return "resync", [], "buffer_overflow"
            oldest_seq = self._history[0][0]
            if seq < oldest_seq - 1:
                return "resync", [], "buffer_overflow"
            missed = [item for item in self._history if item[0] > seq]
            return "replay", missed, ""

    def wait_for_events(
        self,
        after_seq: int,
        *,
        timeout_sec: Optional[float] = None,
        shutdown_event: Optional[threading.Event] = None,
    ) -> Tuple[List[Tuple[int, str, str, Dict[str, Any]]], bool]:
        """Waits up to `timeout_sec` for events newer than `after_seq`.

        Returns `(events, closing)`.
        """
        eff_timeout = self.keepalive_sec if timeout_sec is None else max(0.05, float(timeout_sec))
        deadline = time.monotonic() + eff_timeout
        with self._cond:
            while not self._closed:
                if shutdown_event is not None and shutdown_event.is_set():
                    return [], True
                if self._seq > after_seq:
                    events = [item for item in self._history if item[0] > after_seq]
                    return events, False
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return [], False
                step = min(rem, 0.25) if shutdown_event is not None else rem
                self._cond.wait(timeout=step)
            return [], True

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def status(self) -> Dict[str, Any]:
        with self._cond:
            return {
                "active_clients": self._active_clients,
                "max_clients": self.max_clients,
                "epoch": self.epoch,
                "seq": self._seq,
                "keepalive_sec": self.keepalive_sec,
                "closed": self._closed,
            }


__all__ = [
    "DEFAULT_SSE_HISTORY_SIZE",
    "DEFAULT_SSE_KEEPALIVE_SEC",
    "DEFAULT_SSE_MAX_CLIENTS",
    "MAX_SSE_KEEPALIVE_SEC",
    "MIN_SSE_KEEPALIVE_SEC",
    "SSEEventBus",
    "format_sse_frame",
    "parse_last_event_id",
    "parse_sse_keepalive_sec",
    "parse_sse_max_clients",
]
