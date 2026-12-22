"""Stateless outbound Thin Host Bridge protocol for `loci-daemon` (v4.9.0 / P2).

Dependency direction:
- Layer 2 module under `sidecars/loci_stage/`.
- Imports ONLY Python stdlib and Layer 1 `loci.contracts`.
- Zero static imports from `addons/*`, zero host-specific environment variable parsing,
  and zero inbound callback ports opened on the host side.

Lifecycle & safety guarantees:
- One-way outbound register -> heartbeat lease renewal -> command long-poll -> result post.
- Monotonically increasing `epoch` fencing token drops stale heartbeats/polls/results (`409 stale_epoch`).
- Jittered exponential backoff reconnect when the host starts before `loci-daemon`.
- Fail-closed degradation to `NullStageHostProvider` whenever no valid lease exists.
"""

from __future__ import annotations

import json
import random
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Mapping, Optional, Tuple

from loci.contracts import NullStageHostProvider, StageHostCapabilities, StageHostProvider

DEFAULT_LEASE_TTL_SEC = 15.0
MIN_LEASE_TTL_SEC = 3.0
MAX_LEASE_TTL_SEC = 120.0
DEFAULT_POLL_WAIT_SEC = 15.0
MAX_POLL_WAIT_SEC = 25.0
DEFAULT_COMMAND_TIMEOUT_SEC = 10.0
ALLOWED_BRIDGE_COMMANDS = frozenset(
    {
        "scan_telemetry",
        "fetch_quota",
        "list_conversations",
        "create_conversation",
        "inspect_slot_status",
    }
)


class BridgeError(RuntimeError):
    """Base error for Thin Host Bridge protocol failures."""


class BridgeEpochError(BridgeError):
    """Raised when a bridge request carries a stale or mismatched `epoch` fencing token."""


class BridgeUnavailableError(BridgeError):
    """Raised when no live host bridge lease is active."""


def compute_backoff_delay(
    attempt: int,
    *,
    base_sec: float = 0.25,
    max_sec: float = 8.0,
    rng: Optional[random.Random] = None,
) -> float:
    """Computes jittered exponential backoff delay in `[0.5 * cap, cap]`."""
    eff_attempt = max(0, int(attempt))
    cap = min(max(0.05, float(max_sec)), max(0.05, float(base_sec)) * (2 ** min(eff_attempt, 16)))
    rand_fn = rng.random if rng is not None else random.random
    return max(0.05, cap * (0.5 + 0.5 * rand_fn()))


def _parse_capabilities(raw: Any) -> StageHostCapabilities:
    if isinstance(raw, StageHostCapabilities):
        return raw
    if not isinstance(raw, Mapping):
        return StageHostCapabilities()
    return StageHostCapabilities(
        telemetry=bool(raw.get("telemetry", False)),
        quota=bool(raw.get("quota", False)),
        conversations=bool(raw.get("conversations", False)),
        slot_status=bool(raw.get("slot_status", False)),
        host_preload=bool(raw.get("host_preload", False)),
    )


def _clamp_lease_ttl(raw: Any, default_ttl: float) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return float(default_ttl)
    if val <= 0:
        return float(default_ttl)
    return max(MIN_LEASE_TTL_SEC, min(MAX_LEASE_TTL_SEC, val))


@dataclass
class _PendingCommand:
    command_id: str
    epoch: int
    kind: str
    params: Dict[str, Any]
    created_at: float
    done: bool = False
    ok: bool = False
    result: Any = None
    error: str = ""
    event: threading.Event = field(default_factory=threading.Event)


@dataclass
class _BridgeSession:
    bridge_id: str
    host_id: str
    host_display_name: str
    host_web_url: str
    capabilities: StageHostCapabilities
    epoch: int
    lease_ttl_sec: float
    registered_at: float
    last_heartbeat_at: float
    lease_expires_at: float
    conversations_available: bool = False
    preload_js: Optional[str] = None
    cached_telemetry: Optional[Dict[str, Any]] = None
    cached_telemetry_conv_id: str = ""
    cached_quota: Optional[Dict[str, Any]] = None
    cached_slot_status: Optional[Dict[str, Any]] = None


class HostBridgeRegistry:
    """Daemon-side lease registry and long-poll command broker for outbound host bridges."""

    def __init__(
        self,
        *,
        default_lease_ttl_sec: float = DEFAULT_LEASE_TTL_SEC,
        clock: Optional[Any] = None,
        on_change: Optional[Any] = None,
    ) -> None:
        self.default_lease_ttl_sec = _clamp_lease_ttl(default_lease_ttl_sec, DEFAULT_LEASE_TTL_SEC)
        self._clock = clock or time.monotonic
        self._on_change = on_change
        self._cond = threading.Condition()
        self._session: Optional[_BridgeSession] = None
        self._next_epoch: int = 0
        self._queue: Deque[_PendingCommand] = deque()
        self._inflight: Dict[str, _PendingCommand] = {}
        self._closed: bool = False

    def _emit_change(self, payload: Dict[str, Any]) -> None:
        cb = self._on_change
        if callable(cb):
            try:
                cb(payload)
            except Exception:
                pass

    def _now(self) -> float:
        return float(self._clock())

    def _fail_all_commands_locked(self, reason: str) -> None:
        while self._queue:
            cmd = self._queue.popleft()
            cmd.done = True
            cmd.ok = False
            cmd.error = reason
            cmd.event.set()
        for cmd in list(self._inflight.values()):
            cmd.done = True
            cmd.ok = False
            cmd.error = reason
            cmd.event.set()
        self._inflight.clear()

    def _active_session_locked(self, now: Optional[float] = None) -> Optional[_BridgeSession]:
        sess = self._session
        if sess is None:
            return None
        cur = self._now() if now is None else now
        if cur >= sess.lease_expires_at:
            self._session = None
            self._fail_all_commands_locked("bridge_lease_expired")
            return None
        return sess

    def _apply_snapshot_locked(self, sess: _BridgeSession, snapshot: Optional[Mapping[str, Any]]) -> None:
        if not isinstance(snapshot, Mapping):
            return
        if "conversations_available" in snapshot:
            sess.conversations_available = bool(snapshot.get("conversations_available"))
        if "preload_js" in snapshot and snapshot.get("preload_js") is not None:
            raw_js = str(snapshot.get("preload_js") or "")
            sess.preload_js = raw_js if raw_js.strip() else None
        if isinstance(snapshot.get("telemetry"), Mapping):
            tel = dict(snapshot["telemetry"])
            sess.cached_telemetry = tel
            sess.cached_telemetry_conv_id = str(tel.get("conversation_id") or "").strip()
        if isinstance(snapshot.get("quota"), Mapping):
            sess.cached_quota = dict(snapshot["quota"])
        if isinstance(snapshot.get("slot_status"), Mapping):
            sess.cached_slot_status = dict(snapshot["slot_status"])

    def register(
        self,
        *,
        host_id: str,
        capabilities: Any = None,
        bridge_id: str = "",
        host_display_name: str = "",
        host_web_url: str = "",
        lease_ttl_sec: Optional[float] = None,
        snapshot: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        clean_host = str(host_id or "").strip().lower()
        if not clean_host or clean_host in ("neutral", "none", "standalone"):
            raise ValueError("host_id must identify a concrete bridge host")
        eff_id = str(bridge_id or "").strip() or f"br_{secrets.token_hex(8)}"
        eff_ttl = _clamp_lease_ttl(lease_ttl_sec, self.default_lease_ttl_sec) if lease_ttl_sec is not None else self.default_lease_ttl_sec
        caps = _parse_capabilities(capabilities)
        disp = str(host_display_name or "").strip() or clean_host
        web_url = str(host_web_url or "").strip()

        with self._cond:
            if self._closed:
                raise BridgeUnavailableError("bridge_registry_closed")
            self._next_epoch += 1
            epoch = self._next_epoch
            now = self._now()
            self._fail_all_commands_locked("bridge_superseded")
            sess = _BridgeSession(
                bridge_id=eff_id,
                host_id=clean_host,
                host_display_name=disp,
                host_web_url=web_url,
                capabilities=caps,
                epoch=epoch,
                lease_ttl_sec=eff_ttl,
                registered_at=now,
                last_heartbeat_at=now,
                lease_expires_at=now + eff_ttl,
            )
            self._apply_snapshot_locked(sess, snapshot)
            self._session = sess
            self._cond.notify_all()
            out = {
                "ok": True,
                "bridge_id": eff_id,
                "host_id": clean_host,
                "epoch": epoch,
                "lease_ttl_sec": eff_ttl,
            }
        self._emit_change({"reason": "bridge_register", "connected": True, "host_id": clean_host, "epoch": epoch})
        return out

    def _validate_lease_locked(self, bridge_id: str, epoch: int) -> _BridgeSession:
        sess = self._active_session_locked()
        if sess is None:
            raise BridgeEpochError("bridge_not_registered")
        if int(epoch) != sess.epoch or str(bridge_id or "").strip() != sess.bridge_id:
            raise BridgeEpochError("stale_epoch")
        return sess

    def heartbeat(
        self,
        *,
        bridge_id: str,
        epoch: int,
        lease_ttl_sec: Optional[float] = None,
        snapshot: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._cond:
            sess = self._validate_lease_locked(bridge_id, epoch)
            now = self._now()
            if lease_ttl_sec is not None:
                sess.lease_ttl_sec = _clamp_lease_ttl(lease_ttl_sec, sess.lease_ttl_sec)
            sess.last_heartbeat_at = now
            sess.lease_expires_at = now + sess.lease_ttl_sec
            self._apply_snapshot_locked(sess, snapshot)
            return {
                "ok": True,
                "bridge_id": sess.bridge_id,
                "epoch": sess.epoch,
                "lease_ttl_sec": sess.lease_ttl_sec,
            }

    def unregister(self, *, bridge_id: str, epoch: int) -> Dict[str, Any]:
        with self._cond:
            sess = self._active_session_locked()
            if sess is None:
                return {"ok": True, "removed": False}
            if int(epoch) != sess.epoch or str(bridge_id or "").strip() != sess.bridge_id:
                raise BridgeEpochError("stale_epoch")
            self._session = None
            self._fail_all_commands_locked("bridge_unregistered")
            self._cond.notify_all()
        self._emit_change({"reason": "bridge_unregister", "connected": False, "host_id": "neutral", "epoch": int(epoch)})
        return {"ok": True, "removed": True}

    def poll_commands(
        self,
        *,
        bridge_id: str,
        epoch: int,
        wait_sec: float = DEFAULT_POLL_WAIT_SEC,
        max_items: int = 4,
    ) -> Dict[str, Any]:
        eff_wait = max(0.0, min(MAX_POLL_WAIT_SEC, float(wait_sec)))
        eff_max = max(1, min(16, int(max_items or 4)))
        deadline = self._now() + eff_wait

        with self._cond:
            sess = self._validate_lease_locked(bridge_id, epoch)
            while not self._closed:
                sess = self._validate_lease_locked(bridge_id, epoch)
                if self._queue:
                    batch: List[Dict[str, Any]] = []
                    while self._queue and len(batch) < eff_max:
                        cmd = self._queue.popleft()
                        if cmd.epoch != sess.epoch or cmd.done:
                            continue
                        self._inflight[cmd.command_id] = cmd
                        batch.append(
                            {
                                "command_id": cmd.command_id,
                                "epoch": cmd.epoch,
                                "kind": cmd.kind,
                                "params": cmd.params,
                            }
                        )
                    if batch:
                        return {"ok": True, "epoch": sess.epoch, "commands": batch}
                remaining = deadline - self._now()
                if remaining <= 0:
                    break
                lease_rem = max(0.0, sess.lease_expires_at - self._now())
                self._cond.wait(timeout=min(remaining, lease_rem, 0.5))
            if self._closed:
                return {"ok": True, "epoch": int(epoch), "commands": [], "closing": True}
            # Final validation so callers learn immediately if superseded/expired while waiting
            sess = self._validate_lease_locked(bridge_id, epoch)
            return {"ok": True, "epoch": sess.epoch, "commands": []}

    def submit_command_result(
        self,
        *,
        bridge_id: str,
        epoch: int,
        command_id: str,
        ok: bool,
        result: Any = None,
        error: str = "",
    ) -> Dict[str, Any]:
        cid = str(command_id or "").strip()
        if not cid:
            raise ValueError("command_id is required")
        with self._cond:
            sess = self._validate_lease_locked(bridge_id, epoch)
            cmd = self._inflight.pop(cid, None)
            if cmd is None:
                return {"ok": True, "accepted": False, "reason": "unknown_or_expired_command"}
            if cmd.epoch != sess.epoch:
                raise BridgeEpochError("stale_epoch")
            cmd.ok = bool(ok)
            cmd.result = result
            cmd.error = str(error or "")
            cmd.done = True
            cmd.event.set()
            return {"ok": True, "accepted": True, "command_id": cid}

    def dispatch_command(
        self,
        kind: str,
        params: Optional[Mapping[str, Any]] = None,
        *,
        timeout_sec: float = DEFAULT_COMMAND_TIMEOUT_SEC,
    ) -> Any:
        if kind not in ALLOWED_BRIDGE_COMMANDS:
            raise ValueError(f"unsupported_bridge_command: {kind}")
        with self._cond:
            if self._closed:
                raise BridgeUnavailableError("bridge_registry_closed")
            sess = self._active_session_locked()
            if sess is None:
                raise BridgeUnavailableError("host_unavailable")
            cmd = _PendingCommand(
                command_id=f"cmd_{secrets.token_hex(8)}",
                epoch=sess.epoch,
                kind=kind,
                params=dict(params or {}),
                created_at=self._now(),
            )
            self._queue.append(cmd)
            self._cond.notify_all()

        finished = cmd.event.wait(timeout=max(0.1, float(timeout_sec)))
        if not finished:
            with self._cond:
                self._inflight.pop(cmd.command_id, None)
                try:
                    self._queue.remove(cmd)
                except ValueError:
                    pass
                cmd.done = True
                cmd.error = "bridge_command_timeout"
            raise TimeoutError("bridge_command_timeout")
        if not cmd.ok:
            raise BridgeUnavailableError(cmd.error or "bridge_command_failed")
        return cmd.result

    def get_snapshot_summary(self) -> Dict[str, Any]:
        """Returns stable non-ticking bridge metadata safe for `/api/snapshot` ETag 304 caching."""
        with self._cond:
            sess = self._active_session_locked()
            if sess is None:
                return {"connected": False, "host_id": "neutral", "epoch": 0}
            return {"connected": True, "host_id": sess.host_id, "epoch": sess.epoch}

    def get_status(self) -> Dict[str, Any]:
        with self._cond:
            now = self._now()
            sess = self._active_session_locked(now)
            if sess is None:
                return {
                    "connected": False,
                    "host_id": "neutral",
                    "host_display_name": "Standalone",
                    "epoch": self._next_epoch,
                    "bridge_id": "",
                    "lease_ttl_sec": 0.0,
                    "lease_expires_in_sec": 0.0,
                    "capabilities": StageHostCapabilities().to_dict(),
                }
            return {
                "connected": True,
                "bridge_id": sess.bridge_id,
                "host_id": sess.host_id,
                "host_display_name": sess.host_display_name,
                "host_web_url": sess.host_web_url,
                "epoch": sess.epoch,
                "lease_ttl_sec": sess.lease_ttl_sec,
                "lease_expires_in_sec": round(max(0.0, sess.lease_expires_at - now), 2),
                "capabilities": sess.capabilities.to_dict(),
                "conversations_available": sess.conversations_available,
            }

    def get_active_view(self) -> Optional[Dict[str, Any]]:
        with self._cond:
            sess = self._active_session_locked()
            if sess is None:
                return None
            return {
                "bridge_id": sess.bridge_id,
                "host_id": sess.host_id,
                "host_display_name": sess.host_display_name,
                "host_web_url": sess.host_web_url,
                "capabilities": sess.capabilities,
                "epoch": sess.epoch,
                "conversations_available": sess.conversations_available,
                "preload_js": sess.preload_js,
                "cached_telemetry": dict(sess.cached_telemetry) if sess.cached_telemetry is not None else None,
                "cached_telemetry_conv_id": sess.cached_telemetry_conv_id,
                "cached_quota": dict(sess.cached_quota) if sess.cached_quota is not None else None,
                "cached_slot_status": dict(sess.cached_slot_status) if sess.cached_slot_status is not None else None,
            }

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._session = None
            self._fail_all_commands_locked("daemon_shutting_down")
            self._cond.notify_all()
        self._emit_change({"reason": "bridge_closed", "connected": False, "host_id": "neutral"})


class RemoteBridgeStageHostProvider:
    """`StageHostProvider` backed by a `HostBridgeRegistry`; fails closed to `NullStageHostProvider`."""

    def __init__(
        self,
        registry: HostBridgeRegistry,
        *,
        command_timeout_sec: float = DEFAULT_COMMAND_TIMEOUT_SEC,
    ) -> None:
        self.registry = registry
        self.command_timeout_sec = max(0.5, float(command_timeout_sec))
        self._null = NullStageHostProvider()

    @property
    def host_id(self) -> str:
        view = self.registry.get_active_view()
        return str(view["host_id"]) if view is not None else self._null.host_id

    @property
    def host_display_name(self) -> str:
        view = self.registry.get_active_view()
        return str(view["host_display_name"]) if view is not None else self._null.host_display_name

    @property
    def host_web_url(self) -> str:
        view = self.registry.get_active_view()
        return str(view["host_web_url"]) if view is not None else self._null.host_web_url

    @property
    def capabilities(self) -> StageHostCapabilities:
        view = self.registry.get_active_view()
        return view["capabilities"] if view is not None else self._null.capabilities

    def resolve_runtime_env(self, env: Mapping[str, str]) -> Dict[str, Any]:
        return {}

    def scan_telemetry(self, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        view = self.registry.get_active_view()
        if view is None or not view["capabilities"].telemetry:
            return self._null.scan_telemetry(conversation_id)
        req_cid = str(conversation_id or "").strip()
        cached = view["cached_telemetry"]
        if cached is not None and (not req_cid or req_cid == view["cached_telemetry_conv_id"]):
            return cached
        try:
            res = self.registry.dispatch_command(
                "scan_telemetry",
                {"conversation_id": req_cid or None},
                timeout_sec=min(3.0, self.command_timeout_sec),
            )
            if isinstance(res, Mapping):
                return dict(res)
        except Exception:
            pass
        return self._null.scan_telemetry(conversation_id)

    def fetch_quota(self, *, force: bool = False) -> Dict[str, Any]:
        view = self.registry.get_active_view()
        if view is None or not view["capabilities"].quota:
            return self._null.fetch_quota(force=force)
        if not force and view["cached_quota"] is not None:
            return view["cached_quota"]
        try:
            res = self.registry.dispatch_command(
                "fetch_quota",
                {"force": bool(force)},
                timeout_sec=min(4.0, self.command_timeout_sec),
            )
            if isinstance(res, Mapping):
                return dict(res)
        except Exception:
            pass
        return view["cached_quota"] if view["cached_quota"] is not None else self._null.fetch_quota(force=force)

    def conversations_available(self) -> bool:
        view = self.registry.get_active_view()
        if view is None or not view["capabilities"].conversations:
            return False
        return bool(view["conversations_available"])

    def list_conversations(self, *, page_size: int = 40, include_archived: bool = False) -> Dict[str, Any]:
        view = self.registry.get_active_view()
        if view is None or not view["capabilities"].conversations:
            return self._null.list_conversations(page_size=page_size, include_archived=include_archived)
        try:
            res = self.registry.dispatch_command(
                "list_conversations",
                {"page_size": int(page_size), "include_archived": bool(include_archived)},
                timeout_sec=min(5.0, self.command_timeout_sec),
            )
            if isinstance(res, Mapping):
                return dict(res)
        except Exception:
            pass
        return self._null.list_conversations(page_size=page_size, include_archived=include_archived)

    def create_conversation(
        self,
        *,
        title: str = "",
        prompt: str = "",
        model: str = "pro",
        project_id: str = "",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        view = self.registry.get_active_view()
        if view is None or not view["capabilities"].conversations:
            raise RuntimeError("host_unavailable")
        res = self.registry.dispatch_command(
            "create_conversation",
            {
                "title": title,
                "prompt": prompt,
                "model": model,
                "project_id": project_id,
                "tags": list(tags) if isinstance(tags, list) else None,
            },
            timeout_sec=max(self.command_timeout_sec, 12.0),
        )
        if not isinstance(res, Mapping):
            raise RuntimeError("invalid_bridge_response")
        return dict(res)

    def inspect_slot_status(self) -> Dict[str, Any]:
        view = self.registry.get_active_view()
        if view is None or not view["capabilities"].slot_status:
            return self._null.inspect_slot_status()
        if view["cached_slot_status"] is not None:
            return view["cached_slot_status"]
        try:
            res = self.registry.dispatch_command(
                "inspect_slot_status",
                {},
                timeout_sec=min(3.0, self.command_timeout_sec),
            )
            if isinstance(res, Mapping):
                return dict(res)
        except Exception:
            pass
        return self._null.inspect_slot_status()

    def load_preload_js(self) -> Optional[str]:
        view = self.registry.get_active_view()
        if view is None or not view["capabilities"].host_preload:
            return None
        return view["preload_js"]


class OutboundHostBridgeClient:
    """Stateless outbound bridge agent running inside a host sidecar (zero inbound ports).

    Periodically registers with `loci-daemon`, renews its lease via heartbeats carrying
    metadata-only snapshots, and long-polls for RPC commands to execute locally.
    """

    def __init__(
        self,
        *,
        daemon_url: str,
        hub_token_getter: Any,
        host_provider: StageHostProvider,
        bridge_id: str = "",
        lease_ttl_sec: float = DEFAULT_LEASE_TTL_SEC,
        poll_wait_sec: float = DEFAULT_POLL_WAIT_SEC,
        backoff_base_sec: float = 0.25,
        backoff_max_sec: float = 8.0,
        request_timeout_sec: float = 20.0,
    ) -> None:
        self.daemon_url = str(daemon_url or "").rstrip("/")
        self._hub_token_getter = hub_token_getter
        self.host_provider = host_provider
        self.bridge_id = str(bridge_id or "").strip() or f"br_{secrets.token_hex(8)}"
        self.lease_ttl_sec = _clamp_lease_ttl(lease_ttl_sec, DEFAULT_LEASE_TTL_SEC)
        self.poll_wait_sec = max(0.1, min(MAX_POLL_WAIT_SEC, float(poll_wait_sec)))
        self.backoff_base_sec = max(0.05, float(backoff_base_sec))
        self.backoff_max_sec = max(self.backoff_base_sec, float(backoff_max_sec))
        self.request_timeout_sec = max(1.0, float(request_timeout_sec))

        self._stop_evt = threading.Event()
        self._lock = threading.Lock()
        self._epoch: int = 0
        self._connected: bool = False
        self._thread: Optional[threading.Thread] = None
        self._hb_thread: Optional[threading.Thread] = None
        self._session_lost_evt = threading.Event()
        self._rng = random.Random()

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    def _get_token(self) -> str:
        if callable(self._hub_token_getter):
            return str(self._hub_token_getter() or "").strip()
        return str(self._hub_token_getter or "").strip()

    def _post_json(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        timeout: Optional[float] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        url = f"{self.daemon_url}{path}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        tok = self._get_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.request_timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                return int(resp.status), parsed if isinstance(parsed, dict) else {}
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
            except Exception:
                parsed = {}
            finally:
                exc.close()
            return int(exc.code), parsed if isinstance(parsed, dict) else {}

    def _collect_snapshot(self, *, include_preload: bool = False) -> Dict[str, Any]:
        snap: Dict[str, Any] = {}
        try:
            snap["conversations_available"] = bool(self.host_provider.conversations_available())
        except Exception:
            snap["conversations_available"] = False
        try:
            snap["telemetry"] = self.host_provider.scan_telemetry(None)
        except Exception:
            pass
        try:
            snap["quota"] = self.host_provider.fetch_quota(force=False)
        except Exception:
            pass
        try:
            snap["slot_status"] = self.host_provider.inspect_slot_status()
        except Exception:
            pass
        if include_preload:
            try:
                snap["preload_js"] = self.host_provider.load_preload_js()
            except Exception:
                pass
        return snap

    def _execute_command(self, kind: str, params: Mapping[str, Any]) -> Any:
        if kind == "scan_telemetry":
            return self.host_provider.scan_telemetry(params.get("conversation_id"))
        if kind == "fetch_quota":
            return self.host_provider.fetch_quota(force=bool(params.get("force", False)))
        if kind == "list_conversations":
            return self.host_provider.list_conversations(
                page_size=int(params.get("page_size") or 40),
                include_archived=bool(params.get("include_archived", False)),
            )
        if kind == "create_conversation":
            tags_raw = params.get("tags")
            return self.host_provider.create_conversation(
                title=str(params.get("title") or ""),
                prompt=str(params.get("prompt") or ""),
                model=str(params.get("model") or "pro"),
                project_id=str(params.get("project_id") or ""),
                tags=list(tags_raw) if isinstance(tags_raw, list) else None,
            )
        if kind == "inspect_slot_status":
            return self.host_provider.inspect_slot_status()
        raise ValueError(f"unsupported_bridge_command: {kind}")

    def _heartbeat_loop(self, epoch: int) -> None:
        interval = max(0.5, self.lease_ttl_sec / 3.0)
        while not self._stop_evt.is_set() and not self._session_lost_evt.is_set():
            if self._stop_evt.wait(interval):
                return
            if self._session_lost_evt.is_set():
                return
            try:
                status, _ = self._post_json(
                    "/api/v1/bridges/heartbeat",
                    {
                        "bridge_id": self.bridge_id,
                        "epoch": epoch,
                        "lease_ttl_sec": self.lease_ttl_sec,
                        "snapshot": self._collect_snapshot(include_preload=False),
                    },
                    timeout=min(5.0, self.request_timeout_sec),
                )
                if status in (401, 403, 404, 409, 503):
                    self._session_lost_evt.set()
                    return
            except Exception:
                self._session_lost_evt.set()
                return

    def _run_loop(self) -> None:
        attempt = 0
        while not self._stop_evt.is_set():
            self._session_lost_evt.clear()
            reg_payload = {
                "bridge_id": self.bridge_id,
                "host_id": self.host_provider.host_id,
                "host_display_name": str(getattr(self.host_provider, "host_display_name", "") or self.host_provider.host_id),
                "host_web_url": str(getattr(self.host_provider, "host_web_url", "") or ""),
                "capabilities": self.host_provider.capabilities.to_dict(),
                "lease_ttl_sec": self.lease_ttl_sec,
                "snapshot": self._collect_snapshot(include_preload=True),
            }
            try:
                status, data = self._post_json(
                    "/api/v1/bridges/register",
                    reg_payload,
                    timeout=min(5.0, self.request_timeout_sec),
                )
            except Exception:
                status, data = 0, {}

            if status != 200 or not data.get("ok"):
                with self._lock:
                    self._connected = False
                delay = compute_backoff_delay(
                    attempt,
                    base_sec=self.backoff_base_sec,
                    max_sec=self.backoff_max_sec,
                    rng=self._rng,
                )
                attempt += 1
                self._stop_evt.wait(delay)
                continue

            attempt = 0
            epoch = int(data.get("epoch") or 0)
            with self._lock:
                self._epoch = epoch
                self._connected = True

            hb = threading.Thread(
                target=self._heartbeat_loop,
                args=(epoch,),
                name=f"loci-bridge-hb-{epoch}",
                daemon=True,
            )
            self._hb_thread = hb
            hb.start()

            try:
                while not self._stop_evt.is_set() and not self._session_lost_evt.is_set():
                    try:
                        p_status, p_data = self._post_json(
                            "/api/v1/bridges/commands/poll",
                            {
                                "bridge_id": self.bridge_id,
                                "epoch": epoch,
                                "wait_sec": self.poll_wait_sec,
                                "max_items": 4,
                            },
                            timeout=self.poll_wait_sec + 5.0,
                        )
                    except Exception:
                        break
                    if p_status != 200 or not p_data.get("ok"):
                        break
                    if p_data.get("closing"):
                        break
                    for cmd in p_data.get("commands") or []:
                        if self._stop_evt.is_set():
                            break
                        cid = str(cmd.get("command_id") or "")
                        kind = str(cmd.get("kind") or "")
                        params = cmd.get("params") if isinstance(cmd.get("params"), Mapping) else {}
                        try:
                            res = self._execute_command(kind, params)
                            r_status, _ = self._post_json(
                                "/api/v1/bridges/commands/result",
                                {
                                    "bridge_id": self.bridge_id,
                                    "epoch": epoch,
                                    "command_id": cid,
                                    "ok": True,
                                    "result": res,
                                },
                                timeout=min(5.0, self.request_timeout_sec),
                            )
                        except Exception as exc:
                            r_status, _ = self._post_json(
                                "/api/v1/bridges/commands/result",
                                {
                                    "bridge_id": self.bridge_id,
                                    "epoch": epoch,
                                    "command_id": cid,
                                    "ok": False,
                                    "error": str(exc)[:300],
                                },
                                timeout=min(5.0, self.request_timeout_sec),
                            )
                        if r_status in (401, 403, 409):
                            self._session_lost_evt.set()
                            break
            finally:
                self._session_lost_evt.set()
                with self._lock:
                    if self._epoch == epoch:
                        self._connected = False
                hb.join(timeout=1.0)

            if not self._stop_evt.is_set():
                delay = compute_backoff_delay(
                    attempt,
                    base_sec=self.backoff_base_sec,
                    max_sec=self.backoff_max_sec,
                    rng=self._rng,
                )
                attempt += 1
                self._stop_evt.wait(delay)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_loop, name="loci-outbound-bridge", daemon=True)
        self._thread.start()

    def stop(self, *, unregister: bool = True, timeout: float = 2.0) -> None:
        self._stop_evt.set()
        self._session_lost_evt.set()
        epoch = self.epoch
        was_connected = self.connected
        if unregister and was_connected and epoch > 0:
            try:
                self._post_json(
                    "/api/v1/bridges/unregister",
                    {"bridge_id": self.bridge_id, "epoch": epoch},
                    timeout=1.0,
                )
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=max(0.2, float(timeout)))
            self._thread = None
        with self._lock:
            self._connected = False


__all__ = [
    "ALLOWED_BRIDGE_COMMANDS",
    "BridgeEpochError",
    "BridgeError",
    "BridgeUnavailableError",
    "DEFAULT_COMMAND_TIMEOUT_SEC",
    "DEFAULT_LEASE_TTL_SEC",
    "DEFAULT_POLL_WAIT_SEC",
    "HostBridgeRegistry",
    "OutboundHostBridgeClient",
    "RemoteBridgeStageHostProvider",
    "compute_backoff_delay",
]
