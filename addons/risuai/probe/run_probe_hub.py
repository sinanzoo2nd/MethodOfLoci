"""Temporary diagnostic wrapper around the real Local HTTP Hub (`loci-stage`) for PocketRisu probing.

Runs `sidecars/loci_stage/server.py` on `127.0.0.1` and records sanitized request metadata
(Host, Origin, proxy headers, auth header presence, peer IP, HTTP status) to a JSONL log
without ever logging secret token values or chat bodies.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parents[3]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import NullStageHostProvider, mask_hub_token
from loci.storage import now_iso
from sidecars.loci_stage.hub_router import HubRouter
from sidecars.loci_stage.server import SidecarState, create_server


def _find_free_port(preferred: Tuple[int, ...] = (8765, 8767, 8768, 8769)) -> int:
    for p in preferred:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _snapshot_headers(headers: Mapping[str, str]) -> Dict[str, Any]:
    lower_map = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    forwarded = {
        k: v
        for k, v in lower_map.items()
        if k.startswith("x-forwarded-") or k in ("forwarded", "via", "x-real-ip")
    }
    auth_val = lower_map.get("authorization", "")
    return {
        "host": lower_map.get("host", ""),
        "origin": lower_map.get("origin", "<ABSENT>"),
        "referer": lower_map.get("referer", ""),
        "user_agent": lower_map.get("user-agent", "")[:160],
        "has_authorization": bool(auth_val),
        "auth_scheme": auth_val.split(" ", 1)[0] if auth_val else "",
        "has_x_loci_hub_token": bool(lower_map.get("x-loci-hub-token", "")),
        "content_type": lower_map.get("content-type", ""),
        "forwarded_headers": forwarded,
        "header_names": sorted(lower_map.keys()),
    }


class ProbingHubRouter(HubRouter):
    """Wraps HubRouter to capture sanitized transport/header facts during PocketRisu probing."""

    def __init__(self, *args: Any, probe_log_path: Path, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.probe_log_path = Path(probe_log_path)
        self.probe_log_path.parent.mkdir(parents=True, exist_ok=True)

    def _record(
        self,
        method: str,
        pathname: str,
        headers: Mapping[str, str],
        status: int,
        data: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        obs = _snapshot_headers(headers)
        entry = {
            "ts": now_iso(),
            "method": method,
            "path": pathname,
            "status": status,
            "ok": bool((data or {}).get("ok")) if isinstance(data, dict) else (200 <= status < 300),
            "error": str((data or {}).get("error") or "") if isinstance(data, dict) else "",
            "observed": obs,
        }
        try:
            with self.probe_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass
        sys.stdout.write(
            f"[PROBE {method} {pathname}] status={status} host={obs['host']!r} "
            f"origin={obs['origin']!r} auth={obs['has_authorization']} "
            f"x_tok={obs['has_x_loci_hub_token']} ua={obs['user_agent'][:50]!r}\n"
        )
        sys.stdout.flush()
        return obs

    def handle_options(
        self,
        pathname: str,
        headers: Mapping[str, str],
    ) -> Tuple[int, Optional[Dict[str, Any]], List[Tuple[str, str]]]:
        status, data, hdrs = super().handle_options(pathname, headers)
        self._record("OPTIONS", pathname, headers, status, data)
        return status, data, hdrs

    def handle_get(
        self,
        pathname: str,
        query: Mapping[str, str],
        headers: Mapping[str, str],
    ) -> Tuple[int, Dict[str, Any], List[Tuple[str, str]]]:
        status, data, hdrs = super().handle_get(pathname, query, headers)
        obs = self._record("GET", pathname, headers, status, data)
        if isinstance(data, dict):
            data = dict(data)
            data["_probe_observed"] = obs
        return status, data, hdrs

    def handle_post(
        self,
        pathname: str,
        body: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> Tuple[int, Dict[str, Any], List[Tuple[str, str]]]:
        status, data, hdrs = super().handle_post(pathname, body, headers)
        obs = self._record("POST", pathname, headers, status, data)
        if isinstance(data, dict):
            data = dict(data)
            data["_probe_observed"] = obs
        return status, data, hdrs


def main() -> int:
    parser = argparse.ArgumentParser(prog="loci-probe-hub")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--log", required=True)
    args = parser.parse_args()

    port = args.port if args.port > 0 else _find_free_port()
    state = SidecarState(host_provider=NullStageHostProvider())
    state.hub_router = ProbingHubRouter(
        db_path=state.db_path,
        personas_dir=state.personas_dir,
        mood_store=state.moods,
        auth_store=state.hub_auth,
        probe_log_path=Path(args.log),
    )
    srv, _ = create_server(host="127.0.0.1", port=port, state=state, gateway_mode="sidecar")
    bound_port = int(srv.server_address[1])
    tok = state.hub_auth.get_token()

    banner = {
        "ready": True,
        "hub_url": f"http://127.0.0.1:{bound_port}",
        "health_url": f"http://127.0.0.1:{bound_port}/api/v1/health",
        "token_masked": mask_hub_token(tok),
        "token_path": str(state.hub_auth.path),
        "probe_log": str(Path(args.log)),
    }
    sys.stdout.write("PROBE_HUB_READY " + json.dumps(banner, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    try:
        srv.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
