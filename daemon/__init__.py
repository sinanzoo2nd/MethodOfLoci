"""Headless `loci-daemon` runtime package (Layer 2 outside `loci/` core).

Owns `palace.db` SQLite WAL, `personas/`, dual physical HTTP listeners
(`hub` on loopback 8765 and `remote` on 8766 / `LOCI_BIND_HOST`), and
cross-platform single-instance lifecycle with zero Win32 GUI/Tkinter imports.
"""

from .app import LociDaemon, resolve_daemon_paths, run_wal_truncate_checkpoint
from .locking import (
    DEFAULT_PID_FILENAME,
    DaemonInstanceLock,
    DaemonLockError,
    clear_daemon_meta,
    probe_running_daemon,
    read_daemon_meta,
    write_daemon_meta,
)

__all__ = [
    "DEFAULT_PID_FILENAME",
    "DaemonInstanceLock",
    "DaemonLockError",
    "LociDaemon",
    "clear_daemon_meta",
    "probe_running_daemon",
    "read_daemon_meta",
    "resolve_daemon_paths",
    "run_wal_truncate_checkpoint",
    "write_daemon_meta",
]
