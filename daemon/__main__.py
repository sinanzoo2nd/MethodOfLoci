"""CLI entrypoint for `python -m daemon` (`loci-daemon`)."""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

from .app import LociDaemon
from .locking import DaemonLockError


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="loci-daemon")
    parser.add_argument("--data-dir", default=None, help="Override data/ directory (or set LOCI_DATA_DIR)")
    parser.add_argument("--personas-dir", default=None, help="Override personas/ directory (or set LOCI_PERSONAS_DIR)")
    parser.add_argument("--addons-dir", default=None, help="Override addons/ directory (or set LOCI_ADDONS_DIR)")
    parser.add_argument("--db", default=None, help="Override palace.db path")
    parser.add_argument("--hub-host", default=None, help="Loopback hub bind host (127.0.0.1 or ::1)")
    parser.add_argument("--hub-port", type=int, default=None, help="Override loopback hub port (default from local_hub.json)")
    parser.add_argument("--remote-bind-host", default=None, help="Override remote listener bind host (or set LOCI_BIND_HOST)")
    parser.add_argument("--remote-port", type=int, default=None, help="Override remote listener port (or set LOCI_REMOTE_PORT)")
    parser.add_argument("--no-remote", action="store_true", default=False, help="Disable remote listener")
    parser.add_argument("--host-provider", default="neutral", help="Optional StageHostProvider id (default: neutral)")
    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])

    daemon = LociDaemon(
        data_dir=args.data_dir,
        personas_dir=args.personas_dir,
        addons_dir=args.addons_dir,
        db_path=args.db,
        hub_host=args.hub_host,
        hub_port=args.hub_port,
        remote_bind_host=args.remote_bind_host,
        remote_port=args.remote_port,
        enable_remote=False if args.no_remote else None,
        host_id=args.host_provider,
    )
    try:
        return daemon.run_forever()
    except DaemonLockError as exc:
        sys.stderr.write(f"[loci-daemon] {exc}\n")
        sys.stderr.flush()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
