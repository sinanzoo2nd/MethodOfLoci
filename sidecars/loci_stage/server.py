"""Method of Loci — Zero-Hook Antigravity Native Sidecar HTTP Server (`loci-stage`).

Pure Python 3 standard library (`http.server`, `urllib`, `json`, `pathlib`).
Implements Antigravity's native sidecar runtime contract:
- Binds `127.0.0.1:${ANTIGRAVITY_SIDECAR_WEB_PORT}`
- Serves `/preload.js` from `<appData>/lib/node_modules/sidecar_sdk/preload.js` (with fallback stub)
- Rewrites relative HTML `href`/`src` links with `?token=&conversationId=` when present
- Validates `X-Sidecar-Token` / `?token=` on mutating POST endpoints
- Strictly never reads or returns model reasoning (`thinking`) text
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import sys
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

SIDECAR_DIR = Path(__file__).resolve().parent
WEB_DIR = SIDECAR_DIR / "web"
VENDOR_DIR = SIDECAR_DIR / "vendor"

_ENV_ROOT = os.environ.get("LOCI_ROOT_DIR", "").strip()
ROOT_DIR = Path(_ENV_ROOT).resolve() if _ENV_ROOT else SIDECAR_DIR.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import (
    DEFAULT_ADDONS_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_PERSONAS_DIR,
    PersonaStore,
    PersonaSyncEngine,
    slugify_persona_id,
)
from sidecars.loci_stage.assets_resolver import (
    PersonaVisualResolver,
    _safe_child_path,
    guess_mime,
)
from sidecars.loci_stage.telemetry import (
    FailClosedQuotaClient,
    IncrementalTranscriptScanner,
    resolve_app_data_dir,
)

MAX_POST_BYTES = 1024 * 1024  # 1 MiB
HTML_ATTR_RE = re.compile(r'\b(href|src)=(["\'])(/[^"\'\s>]*)\2')

PRELOAD_STUB_JS = """// Standalone fallback stub when Antigravity sidecar_sdk/preload.js is absent.
(function () {
  if (!window.sidecar) {
    const p = new URLSearchParams(window.location.search);
    const tok = p.get("token") || "";
    window.sidecar = {
      conversationId: p.get("conversationId") || "",
      fetch: function (url, init) {
        const opts = Object.assign({}, init || {});
        const headers = new Headers(opts.headers || {});
        if (tok && !headers.has("X-Sidecar-Token")) {
          headers.set("X-Sidecar-Token", tok);
        }
        opts.headers = headers;
        return window.fetch(url, opts);
      }
    };
  }
})();
"""


def inject_sidecar_query(html: str, token: str, conversation_id: str = "") -> str:
    """Appends `?token=&conversationId=` onto root-relative HTML asset URLs (matches SidecarApp)."""
    if not token:
        return html
    suffix = f"token={urllib.parse.quote(token, safe='')}"
    if conversation_id:
        suffix += f"&conversationId={urllib.parse.quote(conversation_id, safe='')}"

    def _repl(match: re.Match[str]) -> str:
        attr, quote, path = match.group(1), match.group(2), match.group(3)
        if path.startswith("//"):
            return match.group(0)
        base, sep_hash, frag = path.partition("#")
        joiner = "&" if "?" in base else "?"
        rebuilt = f"{base}{joiner}{suffix}{sep_hash}{frag}"
        return f"{attr}={quote}{rebuilt}{quote}"

    return HTML_ATTR_RE.sub(_repl, html)


def load_host_preload_js(app_data_dir: Path) -> str:
    cand = app_data_dir / "lib" / "node_modules" / "sidecar_sdk" / "preload.js"
    try:
        if cand.is_file():
            content = cand.read_text(encoding="utf-8")
            if content.strip():
                return content
    except Exception:
        pass
    return PRELOAD_STUB_JS


class SidecarState:
    """Shared thread-safe runtime state for the Persona Stage sidecar server."""

    def __init__(
        self,
        *,
        personas_dir: Path | str = DEFAULT_PERSONAS_DIR,
        db_path: Path | str = DEFAULT_DB_PATH,
        addons_dir: Path | str = DEFAULT_ADDONS_DIR,
        app_data_dir: Optional[Path | str] = None,
        web_dir: Path = WEB_DIR,
        vendor_dir: Path = VENDOR_DIR,
        auth_token: Optional[str] = None,
        quota_client: Optional[FailClosedQuotaClient] = None,
        scanner: Optional[IncrementalTranscriptScanner] = None,
    ) -> None:
        self.personas_dir = Path(personas_dir)
        self.db_path = Path(db_path)
        self.addons_dir = Path(addons_dir)
        self.app_data_dir = resolve_app_data_dir(app_data_dir)
        self.web_dir = Path(web_dir)
        self.vendor_dir = Path(vendor_dir)

        if auth_token is None:
            auth_token = (
                os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN")
                or os.environ.get("ANTIGRAVITY_SIDECAR_AUTH_TOKEN")
                or os.environ.get("ANTIGRAVITY_SIDECAR_WEB_TOKEN")
                or ""
            ).strip()
        self.auth_token = auth_token

        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        self.engine = PersonaSyncEngine(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.addons_dir,
        )
        self.visuals = PersonaVisualResolver(self.store)
        self.scanner = scanner or IncrementalTranscriptScanner(app_data_dir=self.app_data_dir)
        self.quota = quota_client or FailClosedQuotaClient()
        self._preload_cache: Optional[str] = None
        self._switch_lock = threading.Lock()

    def get_preload_js(self) -> str:
        if self._preload_cache is None:
            self._preload_cache = load_host_preload_js(self.app_data_dir)
        return self._preload_cache

    def has_local_cubism_core(self) -> bool:
        return (self.vendor_dir / "live2dcubismcore.min.js").is_file()

    def build_snapshot(self, *, conversation_id: str = "", force_quota: bool = False) -> Dict[str, Any]:
        cfg = self.store.load_config()
        default_id = str(cfg.get("default_persona") or "").strip()
        all_personas = self.store.list_all()
        ids = [p["id"] for p in all_personas]
        if default_id not in ids and ids:
            default_id = ids[0]

        persona_rows = []
        active_info: Optional[Dict[str, Any]] = None
        for rec in all_personas:
            pid = rec["id"]
            vis = self.visuals.describe_persona_visuals(pid)
            is_active = pid == default_id
            row = {
                "id": pid,
                "display_name": rec["display_name"],
                "description": rec.get("description") or "",
                "is_active": is_active,
                "mode": vis["mode"],
                "avatar_url": vis["avatar_url"],
                "has_live2d": vis["live2d"] is not None,
                "has_puppet": vis.get("puppet") is not None,
                "has_stage": bool(vis["stage"]),
            }
            persona_rows.append(row)
            if is_active:
                active_info = {
                    "id": pid,
                    "display_name": rec["display_name"],
                    "description": rec.get("description") or "",
                    "visuals": vis,
                }

        telemetry = self.scanner.scan(conversation_id)
        quota = self.quota.fetch(force=force_quota)

        return {
            "ok": True,
            "active_persona": active_info,
            "personas": persona_rows,
            "telemetry": telemetry,
            "quota": quota,
            "runtime": {
                "vendor_cubism_core": self.has_local_cubism_core(),
                "zero_hook": True,
                "reasoning_output": False,
            },
        }

    def switch_persona(self, persona_id: str) -> Dict[str, Any]:
        pid = slugify_persona_id(persona_id)
        with self._switch_lock:
            rec = self.store.get_persona(pid)
            if not rec:
                raise ValueError(f"Persona '{pid}' not found")
            self.store.set_default_persona(pid)
            sync_res = self.engine.sync_all()
            if not sync_res.get("ok"):
                failed = [r for r in sync_res.get("results", []) if not r.get("ok")]
                raise RuntimeError(f"Sync failed: {failed}")
            return {
                "ok": True,
                "switched_to": pid,
                "display_name": rec["display_name"],
                "sync": sync_res,
            }


def _make_handler(state: SidecarState):
    static_files: Dict[str, Tuple[str, str]] = {
        "/styles.css": ("styles.css", "text/css; charset=utf-8"),
        "/app.js": ("app.js", "application/javascript; charset=utf-8"),
        "/live2d_engine.js": ("live2d_engine.js", "application/javascript; charset=utf-8"),
        "/puppet_engine.js": ("puppet_engine.js", "application/javascript; charset=utf-8"),
    }

    class LociStageHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            # Keep stderr quiet in production sidecar runs unless debug is enabled
            if os.environ.get("LOCI_SIDECAR_DEBUG") == "1":
                super().log_message(format, *args)

        def _send_cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Sidecar-Token, X-Sidecar-Background-Poll")

        def _send_bytes(
            self,
            payload: bytes,
            *,
            content_type: str,
            status: int = 200,
            cache_control: str = "no-store",
            etag: Optional[str] = None,
        ) -> None:
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            if etag:
                self.send_header("ETag", etag)
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def _send_json(self, data: Any, *, status: int = 200, cache_control: str = "no-store") -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(body, content_type="application/json; charset=utf-8", status=status, cache_control=cache_control)

        def _serve_file(self, path: Path, *, cache_control: str = "private, max-age=120") -> None:
            try:
                st = path.stat()
                etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
                if self.headers.get("If-None-Match") == etag:
                    self._send_bytes(b"", content_type=guess_mime(path), status=304, cache_control=cache_control, etag=etag)
                    return
                data = path.read_bytes()
                self._send_bytes(data, content_type=guess_mime(path), status=200, cache_control=cache_control, etag=etag)
            except OSError:
                self._send_json({"error": "file_read_failed"}, status=404)

        def _validate_post_token(self, query: Dict[str, str]) -> bool:
            if not state.auth_token:
                return True
            hdr = str(self.headers.get("X-Sidecar-Token") or "").strip()
            qtok = str(query.get("token") or "").strip()
            return hdr == state.auth_token or qtok == state.auth_token

        def _read_json_body(self) -> Dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len else 0
            except ValueError:
                raise ValueError("invalid_content_length")
            if length < 0 or length > MAX_POST_BYTES:
                raise OverflowError("payload_too_large")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("json_object_required")
            return parsed

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._send_bytes(b"", content_type="text/plain; charset=utf-8", status=HTTPStatus.NO_CONTENT)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            pathname = parsed.path or "/"
            query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items() if v}

            if pathname == "/healthz":
                self._send_json({"ok": True, "sidecar": "loci-stage"})
                return

            if pathname == "/preload.js":
                js = state.get_preload_js().encode("utf-8")
                self._send_bytes(js, content_type="application/javascript; charset=utf-8", cache_control="private, max-age=300")
                return

            if pathname in ("/", "/index.html"):
                idx_path = state.web_dir / "index.html"
                if not idx_path.is_file():
                    self._send_json({"error": "index_missing"}, status=500)
                    return
                html = idx_path.read_text(encoding="utf-8")
                req_tok = str(query.get("token") or self.headers.get("X-Sidecar-Token") or "").strip()
                conv_id = str(query.get("conversationId") or "").strip()
                if req_tok:
                    html = inject_sidecar_query(html, req_tok, conv_id)
                self._send_bytes(html.encode("utf-8"), content_type="text/html; charset=utf-8", cache_control="no-store")
                return

            if pathname in static_files:
                fname, ctype = static_files[pathname]
                fpath = state.web_dir / fname
                if not fpath.is_file():
                    self._send_json({"error": "asset_not_found"}, status=404)
                    return
                self._send_bytes(fpath.read_bytes(), content_type=ctype, cache_control="no-cache")
                return

            if pathname.startswith("/vendor/"):
                rel = urllib.parse.unquote(pathname[len("/vendor/"):])
                vpath = _safe_child_path(state.vendor_dir, rel)
                if vpath is None:
                    self._send_json({"error": "vendor_not_found"}, status=404)
                    return
                self._serve_file(vpath, cache_control="private, max-age=3600")
                return

            if pathname == "/api/snapshot":
                conv_id = str(query.get("conversationId") or query.get("conversation_id") or "").strip()
                force_quota = str(query.get("forceQuota") or "").lower() in ("1", "true")
                snap = state.build_snapshot(conversation_id=conv_id, force_quota=force_quota)
                body = json.dumps(snap, ensure_ascii=False).encode("utf-8")
                etag = f'W/"{hashlib.sha256(body).hexdigest()[:20]}"'
                if self.headers.get("If-None-Match") == etag and not force_quota:
                    self._send_bytes(b"", content_type="application/json; charset=utf-8", status=304, etag=etag)
                    return
                self._send_bytes(body, content_type="application/json; charset=utf-8", status=200, etag=etag)
                return

            if pathname.startswith("/api/media/avatar/"):
                pid = urllib.parse.unquote(pathname[len("/api/media/avatar/"):]).strip("/")
                av = state.store.get_avatar_path(pid)
                if av is None:
                    self._send_json({"error": "avatar_not_found"}, status=404)
                    return
                self._serve_file(av, cache_control="private, max-age=60")
                return

            if pathname.startswith("/api/media/stage/"):
                tail = pathname[len("/api/media/stage/"):].strip("/")
                parts = tail.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"error": "invalid_stage_route"}, status=400)
                    return
                pid = urllib.parse.unquote(parts[0])
                st_name = urllib.parse.unquote(parts[1]).lower()
                st_path = state.visuals.resolve_stage_map(pid).get(st_name)
                if st_path is None:
                    self._send_json({"error": "stage_not_found"}, status=404)
                    return
                self._serve_file(st_path, cache_control="private, max-age=120")
                return

            if pathname.startswith("/api/live2d/"):
                tail = pathname[len("/api/live2d/"):].lstrip("/")
                parts = tail.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"error": "invalid_live2d_route"}, status=400)
                    return
                pid = urllib.parse.unquote(parts[0])
                rel = urllib.parse.unquote(parts[1])
                asset = state.visuals.resolve_live2d_asset(pid, rel)
                if asset is None:
                    self._send_json({"error": "live2d_asset_not_found"}, status=404)
                    return
                self._serve_file(asset, cache_control="private, max-age=600")
                return

            if pathname.startswith("/api/puppet/"):
                tail = pathname[len("/api/puppet/"):].lstrip("/")
                parts = tail.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"error": "invalid_puppet_route"}, status=400)
                    return
                pid = urllib.parse.unquote(parts[0])
                rel = urllib.parse.unquote(parts[1])
                asset = state.visuals.resolve_puppet_asset(pid, rel)
                if asset is None:
                    self._send_json({"error": "puppet_asset_not_found"}, status=404)
                    return
                self._serve_file(asset, cache_control="private, max-age=300")
                return

            self._send_json({"error": "not_found"}, status=404)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            pathname = parsed.path or "/"
            query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items() if v}

            if not self._validate_post_token(query):
                self._send_json({"error": "unauthorized"}, status=401)
                return

            try:
                body = self._read_json_body()
            except OverflowError:
                self._send_json({"error": "payload_too_large"}, status=413)
                return
            except Exception as exc:
                self._send_json({"error": f"bad_request: {exc}"}, status=400)
                return

            if pathname == "/api/switch":
                pid = str(body.get("persona_id") or "").strip()
                if not pid:
                    self._send_json({"error": "missing_persona_id"}, status=400)
                    return
                try:
                    res = state.switch_persona(pid)
                    self._send_json(res, status=200)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)
                return

            if pathname == "/api/live2d/link":
                pid = str(body.get("persona_id") or "").strip()
                model_path = str(body.get("model_path") or "")
                if not pid:
                    self._send_json({"error": "missing_persona_id"}, status=400)
                    return
                try:
                    res = state.visuals.set_linked_live2d_path(pid, model_path)
                    self._send_json(res, status=200)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)
                return

            self._send_json({"error": "not_found"}, status=404)

    return LociStageHandler


class LociStageHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    state: Optional[SidecarState] = None,
) -> Tuple[LociStageHTTPServer, SidecarState]:
    st = state or SidecarState()
    srv = LociStageHTTPServer((host, port), _make_handler(st))
    return srv, st


def main(argv: Optional[Sequence[str]] = None) -> int:
    env_port_raw = os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "").strip()
    default_port = int(env_port_raw) if env_port_raw.isdigit() else 8765

    parser = argparse.ArgumentParser(prog="loci-stage-sidecar")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--personas-dir", default=str(DEFAULT_PERSONAS_DIR))
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--addons-dir", default=str(DEFAULT_ADDONS_DIR))
    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])

    state = SidecarState(
        personas_dir=args.personas_dir,
        db_path=args.db,
        addons_dir=args.addons_dir,
    )
    server, _ = create_server(host=args.host, port=args.port, state=state)

    def _shutdown(*_args: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except Exception:
                pass

    bound_port = server.server_address[1]
    sys.stderr.write(f"[loci-stage] listening on http://{args.host}:{bound_port}\n")
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
