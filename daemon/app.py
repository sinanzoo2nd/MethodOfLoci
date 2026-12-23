"""Headless `loci-daemon` runtime server (single owner of `palace.db` and dual listeners).

Dependency direction:
- Lives outside Layer 1 `loci/` core to preserve the 3-layer constitution.
- Imports only `loci` kernel APIs and `sidecars.loci_stage.server` primitives.
- Zero Win32 GUI/Tkinter imports so the same entrypoint runs unchanged inside Linux Docker.
"""

from __future__ import annotations

import os
import secrets
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from loci import (
    DEFAULT_ADDONS_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_LOCAL_HUB_HOST,
    DEFAULT_LOCAL_HUB_PORT,
    DEFAULT_PERSONAS_DIR,
    LocalHubConfigStore,
    NullStageHostProvider,
    PalaceStorage,
    RemoteGatewayStore,
    __version__,
)
from sidecars.loci_stage.bridge import (
    DEFAULT_LEASE_TTL_SEC,
    HostBridgeRegistry,
    RemoteBridgeStageHostProvider,
)
from sidecars.loci_stage.server import (
    LocalHubServerManager,
    RemoteGatewayManager,
    SidecarState,
    create_server,
)

from .locking import (
    DEFAULT_LOCK_FILENAME,
    DEFAULT_PID_FILENAME,
    DaemonInstanceLock,
    DaemonLockError,
    clear_daemon_meta,
    write_daemon_meta,
)


def resolve_daemon_paths(
    env: Optional[Mapping[str, str]] = None,
    *,
    data_dir: Optional[Path | str] = None,
    personas_dir: Optional[Path | str] = None,
    addons_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> Dict[str, Path]:
    """Resolves `data/` and `personas/` paths with env override support for Linux Docker volumes."""
    env_map: Mapping[str, str] = env if env is not None else os.environ
    env_data = str(env_map.get("LOCI_DATA_DIR") or "").strip()
    env_personas = str(env_map.get("LOCI_PERSONAS_DIR") or "").strip()
    env_addons = str(env_map.get("LOCI_ADDONS_DIR") or "").strip()

    eff_data = Path(data_dir).resolve() if data_dir else (Path(env_data).resolve() if env_data else DEFAULT_DB_PATH.parent.resolve())
    eff_db = Path(db_path).resolve() if db_path else (eff_data / "palace.db")
    eff_personas = Path(personas_dir).resolve() if personas_dir else (Path(env_personas).resolve() if env_personas else DEFAULT_PERSONAS_DIR.resolve())
    eff_addons = Path(addons_dir).resolve() if addons_dir else (Path(env_addons).resolve() if env_addons else DEFAULT_ADDONS_DIR.resolve())
    return {
        "data_dir": eff_data,
        "db_path": eff_db,
        "personas_dir": eff_personas,
        "addons_dir": eff_addons,
        "lock_path": eff_data / DEFAULT_LOCK_FILENAME,
        "pid_path": eff_data / DEFAULT_PID_FILENAME,
    }


def run_wal_truncate_checkpoint(db_path: Path | str) -> bool:
    """Runs `PRAGMA wal_checkpoint(TRUNCATE)` on graceful daemon shutdown."""
    target = Path(db_path)
    if not target.is_file():
        return False
    storage = PalaceStorage(target)
    try:
        storage.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        return True
    except Exception:
        return False
    finally:
        try:
            storage.close()
        except Exception:
            pass


class LociDaemon:
    """Single headless daemon owning `palace.db`, `personas/`, loopback hub, and remote gateway."""

    def __init__(
        self,
        *,
        data_dir: Optional[Path | str] = None,
        personas_dir: Optional[Path | str] = None,
        addons_dir: Optional[Path | str] = None,
        db_path: Optional[Path | str] = None,
        hub_host: Optional[str] = None,
        hub_port: Optional[int] = None,
        remote_bind_host: Optional[str] = None,
        remote_port: Optional[int] = None,
        enable_remote: Optional[bool] = None,
        host_id: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        hub_poll_interval: float = 2.0,
        remote_poll_interval: float = 2.0,
    ) -> None:
        self._env: Mapping[str, str] = env if env is not None else os.environ
        paths = resolve_daemon_paths(
            self._env,
            data_dir=data_dir,
            personas_dir=personas_dir,
            addons_dir=addons_dir,
            db_path=db_path,
        )
        self.data_dir: Path = paths["data_dir"]
        self.db_path: Path = paths["db_path"]
        self.personas_dir: Path = paths["personas_dir"]
        self.addons_dir: Path = paths["addons_dir"]
        self.lock_path: Path = paths["lock_path"]
        self.pid_path: Path = paths["pid_path"]

        self.boot_token: str = secrets.token_hex(16)
        self.started_at: float = 0.0
        self.shutdown_event = threading.Event()
        self._lock = DaemonInstanceLock(self.lock_path)
        self._stop_lock = threading.Lock()
        self._running: bool = False
        self._wal_checkpointed: bool = False

        env_hub_host = str(self._env.get("LOCI_HUB_HOST") or "").strip()
        raw_hub_host = str(hub_host or env_hub_host or DEFAULT_LOCAL_HUB_HOST).strip()
        self.hub_host: str = raw_hub_host if raw_hub_host in ("127.0.0.1", "::1") else DEFAULT_LOCAL_HUB_HOST

        env_hub_port = str(self._env.get("LOCI_HUB_PORT") or "").strip()
        if hub_port is not None:
            self._hub_port_override: Optional[int] = int(hub_port)
        elif env_hub_port.isdigit():
            self._hub_port_override = int(env_hub_port)
        else:
            self._hub_port_override = None

        env_bind_host = str(self._env.get("LOCI_BIND_HOST") or "").strip()
        self.remote_bind_host_override: Optional[str] = (
            str(remote_bind_host).strip() if remote_bind_host else (env_bind_host or None)
        )
        env_remote_port = str(self._env.get("LOCI_REMOTE_PORT") or "").strip()
        if remote_port is not None:
            self.remote_port_override: Optional[int] = int(remote_port)
        elif env_remote_port.isdigit():
            self.remote_port_override = int(env_remote_port)
        else:
            self.remote_port_override = None

        self.enable_remote_override: Optional[bool] = enable_remote
        self.host_id: Optional[str] = host_id
        self.hub_poll_interval = max(0.2, float(hub_poll_interval))
        self.remote_poll_interval = max(0.2, float(remote_poll_interval))

        self.hub_auth = LocalHubConfigStore(self.data_dir / "local_hub.json")
        self.remote_store = RemoteGatewayStore(self.data_dir / "remote_gateway.json")
        env_lease = str(self._env.get("LOCI_BRIDGE_LEASE_TTL_SEC") or "").strip()
        try:
            lease_ttl = float(env_lease) if env_lease else DEFAULT_LEASE_TTL_SEC
        except ValueError:
            lease_ttl = DEFAULT_LEASE_TTL_SEC
        self.bridge_registry = HostBridgeRegistry(default_lease_ttl_sec=lease_ttl)
        self.state: Optional[SidecarState] = None
        self._hub_mgr: Optional[LocalHubServerManager] = None
        self._remote_mgr: Optional[RemoteGatewayManager] = None
        self._direct_hub_server: Optional[Any] = None
        self._direct_hub_thread: Optional[threading.Thread] = None

    @property
    def running(self) -> bool:
        return self._running

    @property
    def hub_port(self) -> int:
        if self._direct_hub_server is not None:
            return int(self._direct_hub_server.server_address[1])
        if self._hub_mgr is not None and self._hub_mgr.is_listening:
            return int(self._hub_mgr.bound_port)
        return int(self.hub_auth.load().get("port") or DEFAULT_LOCAL_HUB_PORT)

    @property
    def remote_port(self) -> int:
        if self.state is not None:
            return int(getattr(self.state, "_remote_bound_port", 0) or 0)
        return 0

    def _build_runtime_meta(self) -> Dict[str, Any]:
        st = self.state
        return {
            "pid": os.getpid(),
            "boot_token": self.boot_token,
            "version": __version__,
            "hub_host": self.hub_host,
            "hub_port": self.hub_port,
            "remote_host": str(getattr(st, "_remote_bound_host", "") or ""),
            "remote_port": int(getattr(st, "_remote_bound_port", 0) or 0),
            "hub_role": str(getattr(st, "_hub_role", "") or ""),
            "started_at": self.started_at,
        }

    def start(self) -> Dict[str, Any]:
        """Acquires exclusive lock, starts hub + remote listeners, and writes PID metadata."""
        if self._running:
            return self._build_runtime_meta()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not self._lock.acquire():
            raise DaemonLockError(f"Another loci-daemon instance already holds {self.lock_path}")

        try:
            self.started_at = time.time()
            self.shutdown_event.clear()
            self._wal_checkpointed = False

            eff_host_id = self.host_id if self.host_id is not None else (
                str(self._env.get("LOCI_STAGE_HOST") or "").strip() or "neutral"
            )
            self.bridge_registry._closed = False
            if self.state is not None and hasattr(self.state, "sse_bus"):
                self.state.sse_bus.reopen()
            host_provider = (
                RemoteBridgeStageHostProvider(self.bridge_registry)
                if eff_host_id.lower() in ("neutral", "none", "standalone")
                else None
            )

            self.state = SidecarState(
                personas_dir=self.personas_dir,
                db_path=self.db_path,
                addons_dir=self.addons_dir,
                host_provider=host_provider,
                remote_store=self.remote_store,
                hub_auth_store=self.hub_auth,
                bridge_registry=self.bridge_registry,
                host_id=eff_host_id if host_provider is None else None,
                env=self._env,
            )
            self.state._daemon_boot_token = self.boot_token
            self.state._daemon_version = __version__
            self.state._daemon_started_at = self.started_at
            self.state._daemon_shutdown_cb = self.request_shutdown
            self.state._daemon_mode = True
            self.state._shutdown_event = self.shutdown_event
            self.state.start_ssot_watcher()

            # 1. Start exclusive loopback hub/admin listener (8765 or override)
            if self._hub_port_override is not None:
                srv, _ = create_server(
                    host=self.hub_host,
                    port=self._hub_port_override,
                    state=self.state,
                    gateway_mode="hub",
                    exclusive=True,
                )
                self._direct_hub_server = srv
                self.state._hub_role = "daemon"
                self.state._hub_bound_host = str(srv.server_address[0])
                self.state._hub_bound_port = int(srv.server_address[1])
                self._direct_hub_thread = threading.Thread(
                    target=srv.serve_forever,
                    kwargs={"poll_interval": 0.25},
                    name=f"loci-daemon-hub-{self.state._hub_bound_port}",
                    daemon=True,
                )
                self._direct_hub_thread.start()
            else:
                self._hub_mgr = LocalHubServerManager(
                    self.state,
                    primary_port=0,
                    poll_interval=self.hub_poll_interval,
                )
                self._hub_mgr.start()

            # 2. Start remote listener (8766 or LOCI_BIND_HOST/LOCI_REMOTE_PORT override; never mounts hub:admin)
            self._remote_mgr = RemoteGatewayManager(
                self.state,
                poll_interval=self.remote_poll_interval,
                bind_host_override=self.remote_bind_host_override,
                port_override=self.remote_port_override,
                enabled_override=self.enable_remote_override,
            )
            self._remote_mgr.start()

            self._running = True
            meta = self._build_runtime_meta()
            write_daemon_meta(self.pid_path, meta)
            return meta
        except Exception:
            self.stop()
            raise

    def request_shutdown(self) -> None:
        """Non-blocking signal used by `POST /api/daemon/shutdown` and OS signals."""
        self.shutdown_event.set()
        threading.Thread(target=self.stop, name="loci-daemon-shutdown", daemon=True).start()

    def stop(self) -> None:
        """Deterministic shutdown: signal SSE/bridge -> stop listeners -> WAL TRUNCATE -> release lock."""
        with self._stop_lock:
            self.shutdown_event.set()
            if self.state is not None and hasattr(self.state, "stop_ssot_watcher"):
                try:
                    self.state.stop_ssot_watcher()
                except Exception:
                    pass
            if self.state is not None and hasattr(self.state, "sse_bus"):
                try:
                    self.state.sse_bus.close()
                except Exception:
                    pass
            try:
                self.bridge_registry.close()
            except Exception:
                pass
            if self._remote_mgr is not None:
                try:
                    self._remote_mgr.stop()
                except Exception:
                    pass
                self._remote_mgr = None
            if self._hub_mgr is not None:
                try:
                    self._hub_mgr.stop()
                except Exception:
                    pass
                self._hub_mgr = None
            if self._direct_hub_server is not None:
                srv = self._direct_hub_server
                self._direct_hub_server = None
                try:
                    srv.shutdown()
                except Exception:
                    pass
                try:
                    srv.server_close()
                except Exception:
                    pass
            if not self._wal_checkpointed:
                run_wal_truncate_checkpoint(self.db_path)
                self._wal_checkpointed = True
            clear_daemon_meta(self.pid_path, boot_token=self.boot_token)
            self._running = False
            self._lock.release()

    def run_forever(self) -> int:
        self.start()

        def _on_signal(_signum: int, _frame: Any) -> None:
            self.shutdown_event.set()

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _on_signal)
                except Exception:
                    pass

        meta = self._build_runtime_meta()
        sys.stderr.write(
            f"[loci-daemon] v{__version__} listening hub=http://{meta['hub_host']}:{meta['hub_port']} "
            f"remote_port={meta['remote_port']} boot={self.boot_token[:8]}\n"
        )
        sys.stderr.flush()
        try:
            while not self.shutdown_event.wait(0.25):
                # Refresh runtime metadata when remote listener hot-binds/rebinds.
                cur_meta = self._build_runtime_meta()
                if (
                    cur_meta["remote_port"] != meta["remote_port"]
                    or cur_meta["hub_port"] != meta["hub_port"]
                    or cur_meta["hub_role"] != meta["hub_role"]
                ):
                    meta = cur_meta
                    write_daemon_meta(self.pid_path, meta)
        finally:
            self.stop()
        return 0


__all__ = [
    "LociDaemon",
    "resolve_daemon_paths",
    "run_wal_truncate_checkpoint",
]
