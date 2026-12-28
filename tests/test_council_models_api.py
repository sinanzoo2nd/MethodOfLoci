from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from loci.hub_auth import (
    REMOTE_DEFAULT_SCOPES,
    SCOPE_PERSONA_MODEL,
    SCOPE_STAGE_READ,
    authorize_route,
)
from loci.remote import RemoteGatewayStore
from sidecars.loci_stage.server import SidecarState, _make_handler
from http.server import ThreadingHTTPServer


class TestCouncilModelsApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.personas_dir = self.root / "personas"
        self.web_dir = self.root / "web"
        self.vendor_dir = self.root / "vendor"
        self.addons_dir = self.root / "addons"
        for d in (self.data_dir, self.personas_dir, self.web_dir, self.vendor_dir, self.addons_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "palace.db"
        self.remote_store = RemoteGatewayStore(self.data_dir / "remote_gateway.json")
        self.token = self.remote_store.configure(enabled=True, rotate_token=True)["token"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start_remote_server(self, *, remote_scopes=None):
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.addons_dir,
            web_dir=self.web_dir,
            vendor_dir=self.vendor_dir,
            remote_store=self.remote_store,
            remote_scopes=remote_scopes,
            host_id="neutral",
            allow_unauth_local=False,
        )
        handler = _make_handler(state, gateway_mode="remote")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return state, srv, f"http://127.0.0.1:{srv.server_port}"

    def _get(self, url: str) -> tuple[int, dict, dict]:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw), dict(exc.headers)

    def _write_cache(self, *, fetched_at: float) -> None:
        ns_dir = self.data_dir / "model_catalog_cache"
        ns_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "available": True,
            "fetched_at": fetched_at,
            "tiers": ["inherit", "pro", "flash", "flash_lite"],
            "efforts": ["auto", "low", "medium", "high", "xhigh"],
            "base_models": [{"id": "gemini-4-neon", "label": "Gemini 4 Neon", "family": "gemini", "efforts": ["low", "high", "xhigh"]}],
            "exact_models": ["gemini-4-neon-xhigh"],
        }
        (ns_dir / "antigravity_agy.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_route_authorization_matrix(self) -> None:
        self.assertTrue(authorize_route("remote", "GET", "/api/council/models", granted_scopes=(SCOPE_STAGE_READ,))["ok"])
        self.assertTrue(authorize_route("remote", "GET", "/api/council/models", granted_scopes=REMOTE_DEFAULT_SCOPES)["ok"])
        self.assertTrue(authorize_route("sidecar", "GET", "/api/council/models", granted_scopes=(SCOPE_STAGE_READ,))["ok"])
        self.assertFalse(authorize_route("hub", "GET", "/api/council/models", granted_scopes=(SCOPE_STAGE_READ,))["ok"])

    def test_cache_only_empty_never_spawns_subprocess(self) -> None:
        state, srv, base = self._start_remote_server()
        try:
            with mock.patch("sidecars.loci_stage.server.discover_available_models") as m_disc:
                code, data, _ = self._get(f"{base}/api/council/models")
                self.assertEqual(code, 200)
                self.assertEqual(data["source"], "empty_cache")
                self.assertTrue(data["stale"])
                self.assertEqual(data["base_models"], [])
                self.assertEqual(data["exact_models"], [])
                m_disc.assert_not_called()

            code_s, snap, _ = self._get(f"{base}/api/snapshot")
            self.assertEqual(code_s, 200)
            self.assertIn("council_models", snap.get("capabilities", []))
            self.assertEqual(snap["council_models_scopes"]["read"], SCOPE_STAGE_READ)
            self.assertEqual(snap["council_models_scopes"]["force"], SCOPE_PERSONA_MODEL)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_differential_scope_and_cache_ttl(self) -> None:
        self._write_cache(fetched_at=time.time() - 900.0)
        state, srv, base = self._start_remote_server(remote_scopes=(SCOPE_STAGE_READ,))
        try:
            code, data, _ = self._get(f"{base}/api/council/models")
            self.assertEqual(code, 200)
            self.assertEqual(data["source"], "disk_cache")
            self.assertTrue(data["stale"])
            self.assertIsNotNone(data["cached_at"])
            self.assertEqual(len(data["base_models"]), 1)

            code_f, err, _ = self._get(f"{base}/api/council/models?force=1")
            self.assertEqual(code_f, 403)
            self.assertEqual(err["error"], "scope_denied")
            self.assertEqual(err["required_scope"], SCOPE_PERSONA_MODEL)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_force_cooldown_single_flight_and_stale_fallback(self) -> None:
        self._write_cache(fetched_at=time.time() - 1200.0)
        state, srv, base = self._start_remote_server(remote_scopes=(SCOPE_STAGE_READ, SCOPE_PERSONA_MODEL))
        try:
            with mock.patch(
                "sidecars.loci_stage.server.discover_available_models",
                side_effect=RuntimeError("boom"),
            ):
                code, data, _ = self._get(f"{base}/api/council/models?force=1")
                self.assertEqual(code, 200)
                self.assertEqual(data["source"], "disk_cache")
                self.assertTrue(data["stale"])
                self.assertEqual(len(data["base_models"]), 1)
                self.assertIn("model_discovery_failed", data.get("error", ""))

            code2, err2, hdrs2 = self._get(f"{base}/api/council/models?force=1")
            self.assertEqual(code2, 429)
            self.assertEqual(err2["error"], "rate_limited")
            self.assertGreater(int(err2["retry_after"]), 0)
            self.assertIn("Retry-After", hdrs2)

            with state._model_catalog_lock:
                state._model_catalog_last_force_at = 0.0
                state._model_catalog_refreshing = True
            try:
                code3, err3, hdrs3 = self._get(f"{base}/api/council/models?force=1")
                self.assertEqual(code3, 429)
                self.assertEqual(err3["error"], "refresh_in_progress")
                self.assertIn("Retry-After", hdrs3)
            finally:
                with state._model_catalog_lock:
                    state._model_catalog_refreshing = False
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
