"""P0 (v4.7.7) Security Hardening & Layer 1 Characterization Regression Matrix.

Covers:
1. Default-Deny `SCOPE_ROUTE_RULES` matrix across `hub`, `remote`, and `sidecar` listeners.
2. `hub` mode blocks all non-hub Stage UI/API routes with 403 `hub_route_not_allowed`.
3. Empty `auth_token` in `sidecar` mode fails closed with 401 `auth_token_not_configured`.
4. `hub:admin` triple lock: dedicated `admin_token` (`loci_admin_*`), loopback `Host`,
   and unconditional 403 `proxy_header_rejected` for all forwarding headers.
5. `remote` mode blocks `POST /api/hub/quarantine/resolve` with 403 `local_hub_only`.
6. Legacy `local_hub.json` migration adds `admin_token` without breaking existing `token`.
7. SHA-256 fixed-length `hmac.compare_digest` token verification.
8. `trusted_proxies` IP resolution and proxy Self-DoS isolation in `_AuthRateLimiter`.
9. Hub-mode admin token rotation and OOC quarantine approve/discard end-to-end.
"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import (
    ADMIN_TOKEN_PREFIX,
    ALL_SCOPES,
    LocalHubConfigStore,
    MemoryPalace,
    NullStageHostProvider,
    PROXY_FORWARD_HEADERS,
    PersonaStore,
    REMOTE_DEFAULT_SCOPES,
    RemoteGatewayStore,
    SCOPE_HUB_ADMIN,
    SCOPE_PALACE_READ,
    SCOPE_PALACE_WRITE,
    SCOPE_ROUTE_RULES,
    SyncLedgerService,
    authorize_route,
    constant_time_token_equals,
    derive_rate_limit_key,
    is_trusted_proxy,
    normalize_trusted_proxies,
    resolve_client_ip,
)
from sidecars.loci_stage.server import SidecarState, create_server


def _http_call(
    port: int,
    method: str,
    path: str,
    *,
    body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, str], Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        hdrs = dict(headers or {})
        raw: Optional[bytes] = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data_bytes = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        text = data_bytes.decode("utf-8", errors="replace")
        try:
            parsed: Any = json.loads(text) if text.strip() else {}
        except Exception:
            parsed = text
        return int(resp.status), resp_hdrs, parsed
    finally:
        conn.close()


class _ServerFixture:
    def __init__(self, state: SidecarState, *, gateway_mode: str) -> None:
        self.srv, self.state = create_server(
            host="127.0.0.1",
            port=0,
            state=state,
            gateway_mode=gateway_mode,
        )
        self.port = int(self.srv.server_address[1])
        self._thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def __enter__(self) -> "_ServerFixture":
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.srv.shutdown()
        self.srv.server_close()


class TestP0SecurityMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        self.empty_addons_dir = self.root / "empty_addons"
        self.empty_addons_dir.mkdir(parents=True, exist_ok=True)
        store = PersonaStore(self.personas_dir)
        store.ensure_initialized()
        store.save_persona(persona_id="angela", display_name="안젤라", prompt="# Angela")
        store.save_persona(persona_id="helena", display_name="헬레나", prompt="# Helena")
        store.set_default_persona("angela")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _make_state(
        self,
        *,
        auth_token: Optional[str] = "sidecar-tok-p0",
        allow_unauth_local: Optional[bool] = None,
    ) -> SidecarState:
        return SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            auth_token=auth_token,
            host_provider=NullStageHostProvider(),
            allow_unauth_local=allow_unauth_local,
        )

    def test_constant_time_token_equals_and_legacy_admin_migration(self) -> None:
        self.assertTrue(constant_time_token_equals("abc", "abc"))
        self.assertFalse(constant_time_token_equals("abc", "abcd"))
        self.assertFalse(constant_time_token_equals("", ""))
        self.assertFalse(constant_time_token_equals("   ", "   "))
        self.assertTrue(constant_time_token_equals("토큰-값", "토큰-값"))

        cfg_path = self.root / "data" / "local_hub.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": 8765,
                    "token": "loci_hub_legacy_keep_me_123456",
                    "allowed_origins": [],
                }
            ),
            encoding="utf-8",
        )
        store = LocalHubConfigStore(cfg_path)
        loaded = store.load()
        self.assertEqual(loaded["token"], "loci_hub_legacy_keep_me_123456")
        admin_tok = loaded["admin_token"]
        self.assertTrue(admin_tok.startswith(ADMIN_TOKEN_PREFIX))
        self.assertNotEqual(admin_tok, loaded["token"])
        self.assertTrue(store.verify_admin_token(admin_tok))
        self.assertFalse(store.verify_admin_token(loaded["token"]))

        # Independent rotations do not clobber sibling secret
        rot_hub = store.rotate_token()
        self.assertNotEqual(rot_hub["token"], "loci_hub_legacy_keep_me_123456")
        self.assertEqual(store.get_admin_token(), admin_tok)
        rot_admin = store.rotate_admin_token()
        self.assertNotEqual(rot_admin["admin_token"], admin_tok)
        self.assertEqual(store.get_token(), rot_hub["token"])

    def test_scope_route_rules_default_deny_matrix(self) -> None:
        # 1. Remote listener MUST never grant hub:admin, palace:read, or palace:write
        remote_rules = [r for r in SCOPE_ROUTE_RULES if r[0] == "remote"]
        for _listener, _method, _kind, path, req in remote_rules:
            self.assertNotIn(
                req,
                (SCOPE_HUB_ADMIN, SCOPE_PALACE_READ, SCOPE_PALACE_WRITE),
                f"remote rule must never require privileged scope: {path} -> {req}",
            )

        # 2. Remote default scopes grant Stage control, deny /api/v1/* and hub:admin
        self.assertTrue(authorize_route("remote", "GET", "/api/snapshot", granted_scopes=REMOTE_DEFAULT_SCOPES)["ok"])
        self.assertTrue(authorize_route("remote", "POST", "/api/switch", granted_scopes=REMOTE_DEFAULT_SCOPES)["ok"])
        self.assertTrue(authorize_route("remote", "POST", "/api/conversations/create", granted_scopes=REMOTE_DEFAULT_SCOPES)["ok"])
        self.assertEqual(authorize_route("remote", "POST", "/api/conversations/create", granted_scopes=("stage:read",))["error"], "scope_denied")
        self.assertEqual(authorize_route("remote", "GET", "/api/v1/health", granted_scopes=ALL_SCOPES)["status"], 403)
        self.assertEqual(authorize_route("remote", "POST", "/api/hub/token/rotate", granted_scopes=ALL_SCOPES)["error"], "local_hub_only")
        self.assertEqual(authorize_route("remote", "POST", "/api/hub/quarantine/resolve", granted_scopes=ALL_SCOPES)["error"], "local_hub_only")
        self.assertEqual(authorize_route("remote", "GET", "/hub/console", granted_scopes=ALL_SCOPES)["status"], 404)

        # 3. Hub listener denies every non-hub Stage route with 403
        for method, path in (
            ("GET", "/"),
            ("GET", "/index.html"),
            ("GET", "/app.js"),
            ("GET", "/api/snapshot"),
            ("GET", "/api/conversations"),
            ("GET", "/api/media/avatar/angela"),
            ("POST", "/api/switch"),
            ("POST", "/api/mood"),
            ("POST", "/api/council/prefs"),
            ("POST", "/api/conversations/create"),
        ):
            res = authorize_route("hub", method, path, granted_scopes=ALL_SCOPES)
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], 403)
            self.assertEqual(res["error"], "hub_route_not_allowed")

    def test_hub_mode_blocks_stage_routes_and_enforces_admin_triple_lock(self) -> None:
        state = self._make_state()
        hub_tok = state.hub_auth.get_token()
        admin_tok = state.hub_auth.get_admin_token()
        with _ServerFixture(state, gateway_mode="hub") as fx:
            p = fx.port
            base_hdr = {"Host": f"127.0.0.1:{p}"}

            # Health endpoints stay reachable without wildcard CORS
            for hp in ("/healthz", "/api/health", "/api/v1/health"):
                st, hdrs, data = _http_call(p, "GET", hp, headers=base_hdr)
                self.assertEqual(st, 200, f"{hp} failed: {data}")
                self.assertNotEqual(hdrs.get("access-control-allow-origin"), "*")

            # Non-hub Stage routes return 403 hub_route_not_allowed
            for method, path, body in (
                ("GET", "/", None),
                ("GET", "/app.js", None),
                ("GET", "/api/snapshot", None),
                ("GET", "/api/conversations", None),
                ("GET", "/api/media/avatar/angela", None),
                ("OPTIONS", "/api/snapshot", None),
                ("POST", "/api/switch", {"persona_id": "helena"}),
                ("POST", "/api/mood", {"mood": "smug"}),
                ("POST", "/api/conversations/create", {"title": "x"}),
            ):
                st, _, data = _http_call(p, method, path, body=body, headers=base_hdr)
                self.assertEqual(st, 403, f"{method} {path} should be 403, got {st}: {data}")
                self.assertEqual(data["error"], "hub_route_not_allowed")

            # Seed one pending quarantine item
            with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                svc = SyncLedgerService(palace)
                svc.stage_turn(source_app="risuai", chat_id="p0-q", turn_index=0, origin_mode="rp_guest", ooc_companion_id="angela")
                comm = svc.commit_turn(
                    source_app="risuai",
                    chat_id="p0-q",
                    turn_index=0,
                    msg_uid="m-1",
                    speaker_char_id="rp",
                    raw_text="여는 태그 누락</loci_ooc>",
                )
                qid = int(comm["quarantine_id"])

            # Regular loci_hub_* token MUST fail on all hub:admin endpoints
            hub_hdr = {**base_hdr, "Authorization": f"Bearer {hub_tok}"}
            for method, path, body in (
                ("GET", "/api/hub/status", None),
                ("POST", "/api/hub/token/rotate", {}),
                ("POST", "/api/hub/quarantine/resolve", {"id": qid, "action": "discard"}),
                ("POST", "/api/v1/palace/quarantine/resolve", {"id": qid, "action": "discard"}),
            ):
                st, _, data = _http_call(p, method, path, body=body, headers=hub_hdr)
                self.assertEqual(st, 401, f"{method} {path} must reject hub token: {st} {data}")
                self.assertEqual(data["error"], "invalid_admin_token")

            # Missing admin token -> 401
            st, _, data = _http_call(p, "GET", "/api/hub/status", headers=base_hdr)
            self.assertEqual(st, 401)
            self.assertEqual(data["error"], "missing_admin_token")

            # Every proxy forwarding header triggers unconditional 403 even with valid admin_token
            admin_hdr = {**base_hdr, "X-Loci-Admin-Token": admin_tok}
            for ph in PROXY_FORWARD_HEADERS:
                st, _, data = _http_call(p, "GET", "/api/hub/status", headers={**admin_hdr, ph: "203.0.113.9"})
                self.assertEqual(st, 403, f"proxy header {ph} must be rejected")
                self.assertEqual(data["error"], "proxy_header_rejected")

            # DNS rebinding Host and foreign Origin rejected
            st, _, data = _http_call(p, "GET", "/api/hub/status", headers={"Host": f"evil.example:{p}", "X-Loci-Admin-Token": admin_tok})
            self.assertEqual(st, 403)
            self.assertEqual(data["error"], "invalid_host")
            st, _, data = _http_call(p, "GET", "/api/hub/status", headers={**admin_hdr, "Origin": "https://evil.example"})
            self.assertEqual(st, 403)
            self.assertEqual(data["error"], "origin_not_allowed")

            # Valid admin_token works on status, quarantine resolve, and token rotation
            st, _, info = _http_call(p, "GET", "/api/hub/status", headers=admin_hdr)
            self.assertEqual(st, 200)
            self.assertTrue(info["admin_token_configured"])
            self.assertEqual(info["quarantine_pending"], 1)

            st, _, q_out = _http_call(
                p,
                "POST",
                "/api/v1/palace/quarantine/resolve",
                body={"id": qid, "action": "discard"},
                headers=admin_hdr,
            )
            self.assertEqual(st, 200)
            self.assertEqual(q_out["status"], "discarded")

            st, _, rot = _http_call(p, "POST", "/api/hub/token/rotate", body={}, headers=admin_hdr)
            self.assertEqual(st, 200)
            self.assertNotEqual(rot["token"], hub_tok)

    def test_sidecar_empty_auth_token_fails_closed_and_remote_blocks_quarantine_resolve(self) -> None:
        # 1. Empty auth_token in sidecar mode -> fail-closed 401
        state_empty = self._make_state(auth_token="")
        with _ServerFixture(state_empty, gateway_mode="sidecar") as fx:
            p = fx.port
            for method, path, body in (
                ("GET", "/api/hub/status", None),
                ("POST", "/api/switch", {"persona_id": "helena"}),
                ("POST", "/api/mood", {"mood": "smug"}),
                ("POST", "/api/hub/token/rotate", {}),
                ("POST", "/api/hub/quarantine/resolve", {"id": 1, "action": "discard"}),
            ):
                st, _, data = _http_call(p, method, path, body=body, headers={"Host": f"127.0.0.1:{p}"})
                self.assertEqual(st, 401, f"{method} {path} must fail closed when auth_token is empty")
                self.assertEqual(data["error"], "auth_token_not_configured")

            # Valid X-Loci-Admin-Token still passes hub:admin even when sidecar auth_token is empty
            admin_tok = state_empty.hub_auth.get_admin_token()
            st_adm, _, adm_data = _http_call(
                p,
                "GET",
                "/api/hub/status",
                headers={"Host": f"127.0.0.1:{p}", "X-Loci-Admin-Token": admin_tok},
            )
            self.assertEqual(st_adm, 200)
            self.assertTrue(adm_data["ok"])

            # Sidecar hub:admin also rejects proxy forwarding headers
            st_px, _, px_data = _http_call(
                p,
                "POST",
                "/api/hub/token/rotate",
                body={},
                headers={
                    "Host": f"127.0.0.1:{p}",
                    "X-Loci-Admin-Token": admin_tok,
                    "X-Forwarded-For": "198.51.100.7",
                },
            )
            self.assertEqual(st_px, 403)
            self.assertEqual(px_data["error"], "proxy_header_rejected")

        # 2. Explicit opt-in allow_unauth_local=True allows local dev POST
        state_dev = self._make_state(auth_token="", allow_unauth_local=True)
        with _ServerFixture(state_dev, gateway_mode="sidecar") as fx:
            st, _, sw = _http_call(fx.port, "POST", "/api/switch", body={"persona_id": "helena"})
            self.assertEqual(st, 200)
            self.assertEqual(sw["switched_to"], "helena")

        # 3. Remote listener MUST block POST /api/hub/quarantine/resolve with 403 local_hub_only
        state_rem = self._make_state()
        rcfg = state_rem.remote_store.configure(enabled=True)
        rem_tok = rcfg["token"]
        with _ServerFixture(state_rem, gateway_mode="remote") as fx:
            st, _, data = _http_call(
                fx.port,
                "POST",
                "/api/hub/quarantine/resolve",
                body={"id": 1, "action": "approve"},
                headers={"Authorization": f"Bearer {rem_tok}"},
            )
            self.assertEqual(st, 403)
            self.assertEqual(data["error"], "local_hub_only")

    def test_trusted_proxies_and_rate_limiter_self_dos_isolation(self) -> None:
        self.assertEqual(normalize_trusted_proxies(["127.0.0.1", "10.0.0.0/8"], strict=True), ["127.0.0.1/32", "10.0.0.0/8"])
        with self.assertRaises(ValueError):
            normalize_trusted_proxies(["not-a-cidr"], strict=True)
        self.assertTrue(is_trusted_proxy("127.0.0.1", ["127.0.0.1/32"]))
        self.assertTrue(is_trusted_proxy("::ffff:127.0.0.1", ["127.0.0.1/32"]))
        self.assertFalse(is_trusted_proxy("127.0.0.1", []))
        self.assertEqual(resolve_client_ip("127.0.0.1", {"CF-Connecting-IP": "203.0.113.5"}, []), "127.0.0.1")
        self.assertEqual(resolve_client_ip("127.0.0.1", {"CF-Connecting-IP": "203.0.113.5"}, ["127.0.0.1"]), "203.0.113.5")
        k1 = derive_rate_limit_key("127.0.0.1", {}, trusted_proxies=[], token_hint="wrong-a")
        k2 = derive_rate_limit_key("127.0.0.1", {}, trusted_proxies=[], token_hint="wrong-b")
        self.assertNotEqual(k1, k2)

        # Case A: Without trusted_proxies, 10 failures on wrong-a MUST NOT block valid token login
        state = self._make_state()
        rcfg = state.remote_store.configure(enabled=True, trusted_proxies=[])
        rem_tok = rcfg["token"]
        with _ServerFixture(state, gateway_mode="remote") as fx:
            p = fx.port
            for _ in range(10):
                st, _, _ = _http_call(
                    p,
                    "POST",
                    "/api/auth/login",
                    body={"token": "wrong-token-A"},
                    headers={"CF-Connecting-IP": "203.0.113.10", "X-Forwarded-Proto": "https"},
                )
                self.assertEqual(st, 401)
            # 11th attempt with same wrong-token-A -> 429
            st_429, _, d_429 = _http_call(p, "POST", "/api/auth/login", body={"token": "wrong-token-A"})
            self.assertEqual(st_429, 429)
            self.assertEqual(d_429["error"], "rate_limited")

            # Legitimate token still logs in without Self-DoS, and untrusted X-Forwarded-Proto omits Secure
            st_ok, hdrs_ok, _ = _http_call(
                p,
                "POST",
                "/api/auth/login",
                body={"token": rem_tok},
                headers={"X-Forwarded-Proto": "https"},
            )
            self.assertEqual(st_ok, 200)
            self.assertNotIn("Secure", hdrs_ok.get("set-cookie", ""))

        # Case B: With trusted_proxies=["127.0.0.1"], distinct CF-Connecting-IP clients are isolated & Secure cookie is set
        state2 = self._make_state()
        rcfg2 = state2.remote_store.configure(enabled=True, trusted_proxies=["127.0.0.1"])
        rem_tok2 = rcfg2["token"]
        with _ServerFixture(state2, gateway_mode="remote") as fx:
            p = fx.port
            for _ in range(10):
                st, _, _ = _http_call(
                    p,
                    "POST",
                    "/api/auth/login",
                    body={"token": "attacker-guess"},
                    headers={"CF-Connecting-IP": "198.51.100.1"},
                )
                self.assertEqual(st, 401)
            st_blk, _, _ = _http_call(
                p,
                "POST",
                "/api/auth/login",
                body={"token": "attacker-guess"},
                headers={"CF-Connecting-IP": "198.51.100.1"},
            )
            self.assertEqual(st_blk, 429)

            # Different real IP behind the same trusted proxy succeeds and gets Secure cookie over HTTPS proxy
            st_ok2, hdrs_ok2, _ = _http_call(
                p,
                "POST",
                "/api/auth/login",
                body={"token": rem_tok2},
                headers={"CF-Connecting-IP": "198.51.100.2", "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(st_ok2, 200)
            self.assertIn("Secure", hdrs_ok2.get("set-cookie", ""))


if __name__ == "__main__":
    unittest.main()
