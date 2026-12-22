"""Cross-platform single-instance file locking and boot-token daemon probing.

Uses stdlib `msvcrt.locking` on Windows and `fcntl.flock` on POSIX/Linux Docker.
Zero `ctypes`, `winreg`, or GUI imports.
"""

from __future__ import annotations

import json
import os
import secrets
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_LOCK_FILENAME = "loci_daemon.lock"
DEFAULT_PID_FILENAME = "loci_daemon.pid.json"


class DaemonLockError(RuntimeError):
    """Raised when another `loci-daemon` instance already owns the data directory lock."""


class DaemonInstanceLock:
    """Exclusive non-blocking OS file lock scoped to one `data/` directory."""

    def __init__(self, lock_path: Path | str) -> None:
        self.lock_path = Path(lock_path)
        self._fp: Optional[Any] = None
        self._locked: bool = False

    @property
    def locked(self) -> bool:
        return self._locked

    def acquire(self) -> bool:
        if self._locked:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+b")
        try:
            fp.seek(0, os.SEEK_END)
            if fp.tell() == 0:
                fp.write(b"0")
                fp.flush()
            fp.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fp = fp
            self._locked = True
            return True
        except OSError:
            try:
                fp.close()
            except Exception:
                pass
            return False

    def release(self) -> None:
        fp = self._fp
        self._fp = None
        was_locked = self._locked
        self._locked = False
        if fp is None:
            return
        try:
            if was_locked:
                fp.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fp.close()
            except Exception:
                pass

    def __enter__(self) -> "DaemonInstanceLock":
        if not self.acquire():
            raise DaemonLockError(f"Another loci-daemon instance holds lock: {self.lock_path}")
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


def write_daemon_meta(meta_path: Path | str, payload: Dict[str, Any]) -> None:
    """Atomically writes daemon runtime metadata within the same `data/` directory (EXDEV-safe)."""
    target = Path(meta_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(raw, encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def read_daemon_meta(meta_path: Path | str) -> Optional[Dict[str, Any]]:
    target = Path(meta_path)
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def clear_daemon_meta(meta_path: Path | str, *, boot_token: Optional[str] = None) -> None:
    target = Path(meta_path)
    if not target.is_file():
        return
    if boot_token:
        cur = read_daemon_meta(target)
        if cur and str(cur.get("boot_token") or "") != str(boot_token):
            return
    try:
        target.unlink()
    except OSError:
        pass


def probe_running_daemon(
    meta_path: Path | str,
    *,
    admin_token: str = "",
    timeout: float = 0.6,
) -> Optional[Dict[str, Any]]:
    """Verifies whether `meta_path` points to a live daemon matching the same `boot_token`."""
    meta = read_daemon_meta(meta_path)
    if not meta:
        return None
    hub_host = str(meta.get("hub_host") or "127.0.0.1").strip() or "127.0.0.1"
    try:
        hub_port = int(meta.get("hub_port") or 0)
    except (TypeError, ValueError):
        return None
    if hub_port <= 0 or hub_port > 65535:
        return None
    expected_boot = str(meta.get("boot_token") or "").strip()
    if not expected_boot:
        return None

    url_host = f"[{hub_host}]" if ":" in hub_host else hub_host
    if admin_token:
        req = urllib.request.Request(
            f"http://{url_host}:{hub_port}/api/daemon/status",
            method="GET",
            headers={"Host": f"{url_host}:{hub_port}", "X-Loci-Admin-Token": admin_token},
        )
    else:
        req = urllib.request.Request(
            f"http://{url_host}:{hub_port}/healthz",
            method="GET",
            headers={"Host": f"{url_host}:{hub_port}"},
        )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None

    if not isinstance(data, dict) or not data.get("ok"):
        return None
    if admin_token:
        live_boot = str(data.get("boot_token") or "").strip()
        if not live_boot or live_boot != expected_boot:
            return None
    else:
        if str(data.get("mode") or "") != "hub":
            return None
    return {
        **meta,
        "reachable": True,
        "checked_at": time.time(),
        "live": data,
    }


__all__ = [
    "DEFAULT_LOCK_FILENAME",
    "DEFAULT_PID_FILENAME",
    "DaemonInstanceLock",
    "DaemonLockError",
    "clear_daemon_meta",
    "probe_running_daemon",
    "read_daemon_meta",
    "write_daemon_meta",
]
