"""Thread-safe queue-polling presenter for Persona Studio's Local Hub & OOC Quarantine UI.

Pure Python standard library (`queue`, `threading`, `urllib.request`, `json`) with zero
Tkinter dependency so all state transitions, duplicate-click guards, token rotation,
offline fallback diagnostics, and quarantine approve/discard flows can be unit-tested
deterministically without a GUI display.
"""

from __future__ import annotations

import json
import queue
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from loci import (
    DEFAULT_DB_PATH,
    DEFAULT_LOCAL_HUB_HOST,
    DEFAULT_LOCAL_HUB_PORT,
    DEFAULT_PERSONAS_DIR,
    KNOWN_ALLOWED_ORIGIN_PRESETS,
    LocalHubConfigStore,
    MemoryPalace,
    SyncLedgerService,
    mask_hub_token,
)

DEFAULT_CLIPBOARD_CLEAR_SEC = 45.0


@dataclass(frozen=True)
class HubPresenterEvent:
    """Immutable UI event pushed by background worker threads and polled on the GUI loop."""

    kind: str  # "snapshot" | "action_done" | "action_error" | "busy"
    ok: bool = True
    action: str = ""
    quarantine_id: Optional[int] = None
    message: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)


def probe_local_hub_health(
    base_url: str,
    *,
    timeout: float = 0.6,
) -> Dict[str, Any]:
    """Performs a short non-blocking loopback GET /api/v1/health check (fail-open)."""
    url = f"{base_url.rstrip('/')}/api/v1/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            if isinstance(data, dict) and data.get("ok"):
                return {
                    "reachable": True,
                    "status": int(getattr(resp, "status", 200) or 200),
                    "hub_version": str(data.get("hub_version") or "v1"),
                    "quarantine_pending": int(data.get("quarantine_pending") or 0),
                    "error": "",
                }
            return {
                "reachable": False,
                "status": int(getattr(resp, "status", 500) or 500),
                "hub_version": "",
                "quarantine_pending": 0,
                "error": str(data.get("error") or "invalid_health_response"),
            }
    except urllib.error.HTTPError as exc:
        return {
            "reachable": False,
            "status": int(exc.code),
            "hub_version": "",
            "quarantine_pending": 0,
            "error": f"http_{exc.code}",
        }
    except Exception as exc:
        return {
            "reachable": False,
            "status": 0,
            "hub_version": "",
            "quarantine_pending": 0,
            "error": type(exc).__name__,
        }


class StudioHubQuarantinePresenter:
    """Background-worker + queue-polling presenter for Local Hub pairing and OOC Quarantine.

    Security & UX invariants:
    - Never touches Tkinter widgets; UI consumes events via `drain_events()`.
    - Guards destructive/irreversible quarantine mutations (`approve`, `discard`) and
      token rotation against double-click races via `_in_flight_ids` / `_rotating`.
    - Reads token and quarantine items directly via WAL-safe SQLite so Studio remains
      operable even when the HTTP Hub listener is offline.
    """

    def __init__(
        self,
        *,
        db_path: Path | str = DEFAULT_DB_PATH,
        personas_dir: Path | str = DEFAULT_PERSONAS_DIR,
        hub_host: str = DEFAULT_LOCAL_HUB_HOST,
        hub_port: int = DEFAULT_LOCAL_HUB_PORT,
        role_provider: Optional[Callable[[], str]] = None,
        health_probe: Optional[Callable[[str], Dict[str, Any]]] = None,
        token_store: Optional[LocalHubConfigStore] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.personas_dir = Path(personas_dir)
        self.hub_host = str(hub_host or DEFAULT_LOCAL_HUB_HOST).strip() or DEFAULT_LOCAL_HUB_HOST
        self.hub_port = int(hub_port or DEFAULT_LOCAL_HUB_PORT)
        self._role_provider = role_provider
        self._health_probe = health_probe or probe_local_hub_health
        self.auth_store = token_store or LocalHubConfigStore(self.db_path.parent / "local_hub.json")

        self.events: "queue.Queue[HubPresenterEvent]" = queue.Queue()
        self._lock = threading.RLock()
        self._in_flight_ids: Set[int] = set()
        self._refreshing: bool = False
        self._rotating: bool = False
        self._updating_origins: bool = False
        self._closed: bool = False
        self._last_copied_token: str = ""

    @property
    def base_url(self) -> str:
        return f"http://{self.hub_host}:{self.hub_port}"

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def _emit(self, evt: HubPresenterEvent) -> None:
        with self._lock:
            if self._closed:
                return
        self.events.put(evt)

    def drain_events(self, *, max_items: int = 32) -> List[HubPresenterEvent]:
        """Non-blocking drain invoked from Tkinter's `after()` polling loop."""
        out: List[HubPresenterEvent] = []
        for _ in range(max(1, int(max_items))):
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                break
        return out

    def is_item_busy(self, quarantine_id: int) -> bool:
        with self._lock:
            return int(quarantine_id) in self._in_flight_ids

    def should_clear_clipboard(self, current_clipboard: str) -> bool:
        """Returns True only if the clipboard still holds the exact token we copied."""
        with self._lock:
            expected = self._last_copied_token
        if not expected:
            return False
        return str(current_clipboard or "") == expected

    def mark_token_copied(self, token: str) -> None:
        with self._lock:
            self._last_copied_token = str(token or "")

    def clear_tracked_token(self) -> None:
        with self._lock:
            self._last_copied_token = ""

    def _admin_json_request(
        self,
        method: str,
        path: str,
        *,
        body: Optional[Dict[str, Any]] = None,
        timeout: float = 1.2,
    ) -> Optional[Dict[str, Any]]:
        """Calls a loopback `hub:admin` endpoint on `loci-daemon` using `X-Loci-Admin-Token`."""
        admin_tok = self.auth_store.get_admin_token()
        if not admin_tok:
            return None
        url = f"{self.base_url}{path}"
        hdrs = {
            "Host": f"{self.hub_host}:{self.hub_port}",
            "X-Loci-Admin-Token": admin_tok,
        }
        raw_body: Optional[bytes] = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=raw_body, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw) if raw.strip() else {}
                return data if isinstance(data, dict) else None
        except Exception:
            return None

    def load_snapshot_sync(self, *, limit: int = 50) -> Dict[str, Any]:
        """Collects Hub status, masked/raw token, and pending OOC quarantine rows.

        Prefers `loci-daemon` loopback `hub:admin` API when reachable; falls back to
        WAL-safe SQLite direct access when the Hub listener is offline.
        """
        tok = self.auth_store.get_token()
        in_proc_role = ""
        if callable(self._role_provider):
            try:
                in_proc_role = str(self._role_provider() or "").strip()
            except Exception:
                in_proc_role = ""

        probe = self._health_probe(self.base_url)
        reachable = bool(probe.get("reachable"))
        items: List[Dict[str, Any]] = []
        pending_count = 0
        db_error = ""
        source_mode = "sqlite_fallback"

        if reachable:
            status_code = "standby" if in_proc_role == "standby" else "active"
            status_label = (
                f"STANDBY · :{self.hub_port} (외부 호스트 실행 중)"
                if status_code == "standby"
                else f"ACTIVE · :{self.hub_port}"
            )
            api_status = self._admin_json_request("GET", "/api/hub/status")
            if api_status and api_status.get("ok"):
                raw_items = api_status.get("quarantine_items")
                if isinstance(raw_items, list):
                    items = raw_items[: max(1, min(100, int(limit)))]
                pending_count = int(api_status.get("quarantine_pending") or len(items))
                source_mode = "hub_admin_api"
        else:
            status_code = "offline"
            status_label = f"OFFLINE · :{self.hub_port} (DB 직접 관리)"

        if source_mode != "hub_admin_api":
            try:
                with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                    svc = SyncLedgerService(palace)
                    items = svc.list_quarantine(status="pending", limit=max(1, min(100, int(limit))))
                    pending_count = svc.pending_quarantine_count()
            except Exception as exc:
                db_error = str(exc)

        return {
            "base_url": self.base_url,
            "hub_host": self.hub_host,
            "hub_port": self.hub_port,
            "status_code": status_code,
            "status_label": status_label,
            "reachable": reachable,
            "in_process_role": in_proc_role,
            "source_mode": source_mode,
            "probe_error": str(probe.get("error") or ""),
            "token": tok,
            "token_masked": mask_hub_token(tok),
            "allowed_origins": self.auth_store.get_allowed_origins(),
            "origin_presets": [dict(p) for p in KNOWN_ALLOWED_ORIGIN_PRESETS],
            "pending_count": pending_count,
            "items": items,
            "db_error": db_error,
        }

    def request_refresh(self, *, limit: int = 50) -> bool:
        """Triggers a non-blocking background snapshot refresh."""
        with self._lock:
            if self._closed or self._refreshing:
                return False
            self._refreshing = True

        def _worker() -> None:
            try:
                snap = self.load_snapshot_sync(limit=limit)
                self._emit(HubPresenterEvent(kind="snapshot", ok=True, action="refresh", payload=snap))
            except Exception as exc:
                self._emit(
                    HubPresenterEvent(kind="action_error", ok=False, action="refresh", message=str(exc))
                )
            finally:
                with self._lock:
                    self._refreshing = False

        threading.Thread(target=_worker, name="loci-studio-hub-refresh", daemon=True).start()
        return True

    def request_resolve_quarantine(
        self,
        quarantine_id: int,
        *,
        action: str,
        edited_text: Optional[str] = None,
        companion_id: Optional[str] = None,
    ) -> bool:
        """Executes `approve` or `discard` in a worker thread with duplicate-click guard."""
        qid = int(quarantine_id)
        act = str(action or "").strip().lower()
        if act not in ("approve", "discard"):
            self._emit(
                HubPresenterEvent(
                    kind="action_error",
                    ok=False,
                    action=act,
                    quarantine_id=qid,
                    message=f"지원하지 않는 격리함 동작입니다: {act}",
                )
            )
            return False

        busy_now = False
        with self._lock:
            if self._closed:
                return False
            if qid in self._in_flight_ids:
                busy_now = True
            else:
                self._in_flight_ids.add(qid)
        if busy_now:
            self._emit(
                HubPresenterEvent(
                    kind="busy",
                    ok=False,
                    action=act,
                    quarantine_id=qid,
                    message=f"Q#{qid} 항목은 이미 처리 중입니다.",
                )
            )
            return False

        def _worker() -> None:
            try:
                res: Optional[Dict[str, Any]] = None
                if bool(self._health_probe(self.base_url).get("reachable")):
                    payload_req: Dict[str, Any] = {"id": qid, "action": act}
                    if edited_text is not None:
                        payload_req["edited_text"] = edited_text
                    if companion_id:
                        payload_req["companion_id"] = companion_id
                    api_res = self._admin_json_request("POST", "/api/hub/quarantine/resolve", body=payload_req)
                    if api_res and api_res.get("ok"):
                        res = api_res
                if res is None:
                    with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                        res = SyncLedgerService(palace).resolve_quarantine(
                            qid,
                            action=act,
                            edited_text=edited_text,
                            companion_id=companion_id,
                        )
                snap = self.load_snapshot_sync()
                msg = (
                    f"Q#{qid} 승인 완료 (서랍 #{res.get('drawer_id')} 승격)"
                    if act == "approve"
                    else f"Q#{qid} 폐기 완료"
                )
                self._emit(
                    HubPresenterEvent(
                        kind="action_done",
                        ok=True,
                        action=act,
                        quarantine_id=qid,
                        message=msg,
                        payload={"result": res, "snapshot": snap},
                    )
                )
            except Exception as exc:
                self._emit(
                    HubPresenterEvent(
                        kind="action_error",
                        ok=False,
                        action=act,
                        quarantine_id=qid,
                        message=str(exc),
                    )
                )
            finally:
                with self._lock:
                    self._in_flight_ids.discard(qid)

        threading.Thread(target=_worker, name=f"loci-studio-q-{qid}", daemon=True).start()
        return True

    def request_rotate_token(self) -> bool:
        """Rotates the persistent Local Hub Bearer token safely off the GUI thread."""
        busy_rot = False
        with self._lock:
            if self._closed:
                return False
            if self._rotating:
                busy_rot = True
            else:
                self._rotating = True
        if busy_rot:
            self._emit(
                HubPresenterEvent(
                    kind="busy",
                    ok=False,
                    action="rotate_token",
                    message="토큰 재발급이 이미 진행 중입니다.",
                )
            )
            return False

        def _worker() -> None:
            try:
                new_tok = ""
                if bool(self._health_probe(self.base_url).get("reachable")):
                    api_rot = self._admin_json_request("POST", "/api/hub/token/rotate", body={})
                    if api_rot and api_rot.get("ok") and api_rot.get("token"):
                        new_tok = str(api_rot["token"])
                if not new_tok:
                    rot_res = self.auth_store.rotate_token()
                    new_tok = str(rot_res["token"] if isinstance(rot_res, dict) else rot_res)
                snap = self.load_snapshot_sync()
                self._emit(
                    HubPresenterEvent(
                        kind="action_done",
                        ok=True,
                        action="rotate_token",
                        message=f"새 Hub 토큰 발급 완료 ({mask_hub_token(new_tok)})",
                        payload={"token": new_tok, "snapshot": snap},
                    )
                )
            except Exception as exc:
                self._emit(
                    HubPresenterEvent(
                        kind="action_error",
                        ok=False,
                        action="rotate_token",
                        message=str(exc),
                    )
                )
            finally:
                with self._lock:
                    self._rotating = False

        threading.Thread(target=_worker, name="loci-studio-hub-rotate", daemon=True).start()
        return True

    def request_set_allowed_origins(self, origins: List[str]) -> bool:
        """Validates and updates opt-in `allowed_origins` strictly off the GUI thread."""
        busy = False
        with self._lock:
            if self._closed:
                return False
            if self._updating_origins:
                busy = True
            else:
                self._updating_origins = True
        if busy:
            self._emit(
                HubPresenterEvent(
                    kind="busy",
                    ok=False,
                    action="set_allowed_origins",
                    message="허용 Origin 설정 저장이 이미 진행 중입니다.",
                )
            )
            return False

        raw_list = [str(x or "").strip() for x in (origins or []) if str(x or "").strip()]

        def _worker() -> None:
            try:
                cleaned = self.auth_store.set_allowed_origins(raw_list, strict=True)
                snap = self.load_snapshot_sync()
                msg = (
                    f"허용 Origin 저장 완료 ({len(cleaned)}건: {', '.join(cleaned)})"
                    if cleaned
                    else "허용 Origin 초기화 완료 (루프백 전용 기본 모드)"
                )
                self._emit(
                    HubPresenterEvent(
                        kind="action_done",
                        ok=True,
                        action="set_allowed_origins",
                        message=msg,
                        payload={"allowed_origins": cleaned, "snapshot": snap},
                    )
                )
            except Exception as exc:
                self._emit(
                    HubPresenterEvent(
                        kind="action_error",
                        ok=False,
                        action="set_allowed_origins",
                        message=f"허용 Origin 거부됨: {exc}",
                    )
                )
            finally:
                with self._lock:
                    self._updating_origins = False

        threading.Thread(target=_worker, name="loci-studio-hub-origins", daemon=True).start()
        return True


__all__ = [
    "DEFAULT_CLIPBOARD_CLEAR_SEC",
    "HubPresenterEvent",
    "StudioHubQuarantinePresenter",
    "probe_local_hub_health",
]
