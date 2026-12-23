"""Tests for the zero-hook Persona Stage native Antigravity sidecar (`loci-stage`)."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from addons.antigravity import AntigravityAddon, SIDECAR_FOLDER_NAME
from loci import PersonaStore, PersonaSyncEngine, PersonaVisualStore
from sidecars.loci_stage.assets_resolver import PersonaVisualResolver
from sidecars.loci_stage.server import SidecarState, create_server, inject_sidecar_query
from addons.antigravity.telemetry import (
    FailClosedQuotaClient,
    IncrementalTranscriptScanner,
    parse_user_status_quota,
)

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)
TINY_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


class TestPersonaStageSidecar(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        self.app_data = self.root / "antigravity_data"
        self.plugins_dir = self.root / "agy_plugins"
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.empty_addons_dir = self.root / "empty_addons"
        self.empty_addons_dir.mkdir(parents=True, exist_ok=True)

        self.store = PersonaStore(self.personas_dir)
        self.store.ensure_initialized()
        self.store.save_persona(persona_id="angela", display_name="안젤라", prompt="# Role: Angela")
        self.store.save_persona(persona_id="cattleya", display_name="카틀레아", prompt="# Role: Cattleya")
        self.store.set_default_persona("angela")

        gif_src = self.root / "angela.gif"
        gif_src.write_bytes(TINY_GIF)
        self.store.set_avatar("angela", gif_src)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_incremental_scanner_strips_all_reasoning_and_tracks_metrics(self) -> None:
        conv_id = "11111111-2222-3333-4444-555555555555"
        logs_dir = self.app_data / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        tfile = logs_dir / "transcript_full.jsonl"

        secret_thought = "SECRET_PRIVATE_MONOLOGUE_MUST_NEVER_LEAK_999"
        secret_content = "SECRET_USER_MESSAGE_BODY_888"
        secret_arg = "SECRET_TOOL_ARG_PAYLOAD_777"

        lines = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-11T12:00:00Z",
                "content": secret_content,
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-11T12:00:05Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 10000,
                "cache_read_tokens": 30000,
                "output_tokens": 500,
                "thinking": secret_thought,
                "tool_calls": [{"name": "edit_file", "args": {"Path": secret_arg}}],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-11T12:00:06Z",
                "content": "tool output body",
            },
        ]
        tfile.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

        scanner = IncrementalTranscriptScanner(app_data_dir=self.app_data)
        snap1 = scanner.scan(conv_id)
        serialized1 = json.dumps(snap1, ensure_ascii=False)

        # Privacy invariant: zero leakage of thinking, content, or tool arguments
        self.assertNotIn(secret_thought, serialized1)
        self.assertNotIn(secret_content, serialized1)
        self.assertNotIn(secret_arg, serialized1)
        self.assertEqual(snap1["privacy_mode"], "metadata_only_zero_reasoning")

        # Metrics accuracy
        self.assertTrue(snap1["available"])
        self.assertEqual(snap1["model"], "gemini-4-neon-xhigh")
        self.assertEqual(snap1["model_label"], "Gemini 4 Neon · XHigh")
        self.assertEqual(snap1["context"]["tokens"], 40500)
        self.assertEqual(snap1["kv_cache"]["last_hit_pct"], 75.0)
        self.assertEqual(snap1["progress"]["turns"], 1)
        self.assertEqual(snap1["progress"]["last_tool"], "edit_file")

        # Incremental append with CHECKPOINT + partial trailing line (no newline yet)
        extra_done = json.dumps(
            {
                "step_index": 3,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "created_at": "2026-12-11T12:01:00Z",
            }
        )
        partial_line = '{"step_index":4,"type":"PLANNER_RESPONSE"'
        with tfile.open("a", encoding="utf-8") as fh:
            fh.write(extra_done + "\n" + partial_line)

        snap2 = scanner.scan(conv_id)
        self.assertEqual(snap2["context"]["checkpoint_count"], 1)
        self.assertEqual(snap2["progress"]["steps"], 4)

        # Finish the partial line and verify delta scan picks it up cleanly
        with tfile.open("a", encoding="utf-8") as fh:
            fh.write(',"status":"DONE","model":"gemini-4-neon-xhigh","input_tokens":5000,"cache_read_tokens":45000,"output_tokens":400,"thinking":"ANOTHER_SECRET"}\n')

        snap3 = scanner.scan(conv_id)
        self.assertNotIn("ANOTHER_SECRET", json.dumps(snap3))
        self.assertEqual(snap3["progress"]["steps"], 5)
        self.assertEqual(snap3["context"]["tokens"], 50400)
        self.assertEqual(snap3["kv_cache"]["last_hit_pct"], 90.0)

    def test_fail_closed_quota_parser_and_client(self) -> None:
        # Missing env credentials -> fail_closed
        client = FailClosedQuotaClient(ls_address="", csrf_token="")
        res_closed = client.fetch(force=True)
        self.assertFalse(res_closed["available"])
        self.assertEqual(res_closed["status"], "fail_closed")
        self.assertEqual(res_closed["buckets"], [])

        # Non-loopback host rejected
        bad_host = FailClosedQuotaClient(ls_address="example.com:443", csrf_token="tok")
        res_bad = bad_host.fetch(force=True)
        self.assertFalse(res_bad["available"])
        self.assertEqual(res_bad["reason"], "non_loopback_rejected")

        # Sanitized live GetUserStatus payload strips PII
        parsed = parse_user_status_quota(
            {
                "userStatus": {
                    "email": "private-user@example.com",
                    "name": "Private Name",
                    "userTier": {"name": "Google AI Ultra"},
                    "cascadeModelConfigData": {
                        "clientModelConfigs": [
                            {
                                "label": "Gemini 4 Neon (XHigh)",
                                "quotaInfo": {"remainingFraction": 0.92, "resetTime": "2026-12-11T18:27:58Z"},
                            },
                            {
                                "label": "Gemini 4 Carbon (High)",
                                "quotaInfo": {"remainingFraction": 0.88, "resetTime": "2026-12-11T18:27:58Z"},
                            },
                            {
                                "label": "Claude Sonnet 5.5 (High)",
                                "quotaInfo": {"remainingFraction": 1.0, "resetTime": "2026-12-11T18:31:58Z"},
                            },
                        ]
                    },
                }
            }
        )
        dumped = json.dumps(parsed)
        self.assertNotIn("private-user@example.com", dumped)
        self.assertNotIn("Private Name", dumped)
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["tier"], "Google AI Ultra")
        self.assertEqual(len(parsed["buckets"]), 2)
        self.assertEqual(parsed["buckets"][0]["family"], "Gemini")
        self.assertEqual(parsed["buckets"][0]["remaining_pct"], 88.0)
        self.assertEqual(parsed["buckets"][1]["family"], "Claude")
        self.assertEqual(parsed["buckets"][1]["remaining_pct"], 100.0)

    def test_live2d_asset_resolver_and_path_traversal_guard(self) -> None:
        model_dir = self.root / "external_live2d" / "angela_v4"
        (model_dir / "textures").mkdir(parents=True, exist_ok=True)
        (model_dir / "expressions").mkdir(parents=True, exist_ok=True)
        (model_dir / "angela.moc3").write_bytes(b"MOC3_DUMMY")
        (model_dir / "textures" / "tex0.png").write_bytes(TINY_PNG)
        (model_dir / "expressions" / "smile.exp3.json").write_text('{"Parameters":[]}', encoding="utf-8")
        model3 = model_dir / "angela.model3.json"
        model3.write_text(
            json.dumps(
                {
                    "Version": 3,
                    "FileReferences": {
                        "Moc": "angela.moc3",
                        "Textures": ["textures/tex0.png"],
                        "Expressions": [{"Name": "Smile", "File": "expressions/smile.exp3.json"}],
                    },
                }
            ),
            encoding="utf-8",
        )
        # Sensitive sibling file outside model_dir
        (self.root / "external_live2d" / "secret.json").write_text('{"secret":true}', encoding="utf-8")
        # Disallowed executable inside model_dir
        (model_dir / "evil.py").write_text("print(1)", encoding="utf-8")

        resolver = PersonaVisualResolver(self.store)
        vis_store = PersonaVisualStore(self.store)
        vis_before = resolver.describe_persona_visuals("angela")
        self.assertEqual(vis_before["mode"], "avatar")

        # Live2D link is managed by core PersonaVisualStore and persisted in personas/<id>/meta.json
        link_res = vis_store.set_live2d_path("angela", str(model_dir))
        self.assertTrue(link_res["ok"])
        self.assertTrue(link_res["linked"])
        meta_saved = json.loads((self.personas_dir / "angela" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_saved["visuals"]["live2d_path"], str(model3.resolve()))

        # Saving persona text fields via PersonaStore.save_persona must preserve meta.json -> visuals!
        self.store.save_persona(
            persona_id="angela",
            display_name="안젤라",
            description="수정된 설명",
            prompt="Updated prompt",
        )
        self.assertEqual(vis_store.get_linked_live2d_path("angela"), str(model3.resolve()))

        vis_after = resolver.describe_persona_visuals("angela")
        self.assertEqual(vis_after["mode"], "live2d")
        self.assertEqual(vis_after["live2d"]["expressions"], ["Smile"])
        self.assertIsNotNone(resolver.resolve_live2d_asset("angela", "angela.moc3"))
        self.assertIsNotNone(resolver.resolve_live2d_asset("angela", "textures/tex0.png"))

        # Traversal & disallowed extension must be rejected
        self.assertIsNone(resolver.resolve_live2d_asset("angela", "../secret.json"))
        self.assertIsNone(resolver.resolve_live2d_asset("angela", "evil.py"))

        # Legacy config.json -> sidecar.live2d_paths remains readable and cleans up on core clear
        cfg = self.store.load_config()
        cfg["sidecar"] = {"live2d_paths": {"angela": str(model3)}}
        self.store.save_config(cfg)
        unlink_res = vis_store.clear_live2d("angela")
        self.assertFalse(unlink_res["linked"])
        self.assertEqual(resolver.describe_persona_visuals("angela")["mode"], "avatar")
        self.assertNotIn("sidecar", self.store.load_config())

    def test_http_server_contract_auth_switch_and_live2d_serving(self) -> None:
        # Link a dummy model for cattleya
        model_dir = self.root / "cat_l2d"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "cat.moc3").write_bytes(b"MOC3_CAT")
        (model_dir / "cat.model3.json").write_text(
            json.dumps({"Version": 3, "FileReferences": {"Moc": "cat.moc3", "Textures": []}}),
            encoding="utf-8",
        )

        # Verify token rewrite helper
        rewritten = inject_sidecar_query('<script src="/app.js"></script><link href="/styles.css">', "tok123", "conv9")
        self.assertIn('/app.js?token=tok123&conversationId=conv9', rewritten)
        self.assertIn('/styles.css?token=tok123&conversationId=conv9', rewritten)

        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            app_data_dir=self.app_data,
            auth_token="secret-sidecar-token",
            quota_client=FailClosedQuotaClient(ls_address="", csrf_token=""),
        )
        srv, _ = create_server(host="127.0.0.1", port=0, state=state)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # 1. Health & HTML + token injection & static assets
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as r:
                self.assertEqual(r.status, 200)
                self.assertTrue(json.loads(r.read())["ok"])

            with urllib.request.urlopen(f"{base}/?token=secret-sidecar-token&conversationId=11111111-2222-3333-4444-555555555555", timeout=3) as r:
                html = r.read().decode("utf-8")
                self.assertIn("Persona Stage", html)
                self.assertIn("/app.js?token=secret-sidecar-token", html)

            for asset in ("/preload.js", "/styles.css", "/live2d_engine.js", "/puppet_engine.js", "/app.js"):
                with urllib.request.urlopen(f"{base}{asset}", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    self.assertGreater(len(r.read()), 50)

            # 2. Snapshot & ETag 304
            with urllib.request.urlopen(f"{base}/api/snapshot", timeout=3) as r:
                etag = r.headers.get("ETag")
                snap = json.loads(r.read())
                self.assertTrue(snap["ok"])
                self.assertEqual(snap["active_persona"]["id"], "angela")
                self.assertFalse(snap["runtime"]["reasoning_output"])
                self.assertTrue(snap["runtime"]["zero_hook"])
                self.assertIsNotNone(etag)

            req_304 = urllib.request.Request(f"{base}/api/snapshot", headers={"If-None-Match": etag})
            with self.assertRaises(urllib.error.HTTPError) as ctx304:
                urllib.request.urlopen(req_304, timeout=3)
            self.assertEqual(ctx304.exception.code, 304)
            ctx304.exception.close()

            # 3. POST without token -> 401 Unauthorized
            unauth_req = urllib.request.Request(
                f"{base}/api/switch",
                data=json.dumps({"persona_id": "cattleya"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx401:
                urllib.request.urlopen(unauth_req, timeout=3)
            self.assertEqual(ctx401.exception.code, 401)
            ctx401.exception.close()

            # 4. POST with valid token switches active persona
            auth_req = urllib.request.Request(
                f"{base}/api/switch",
                data=json.dumps({"persona_id": "cattleya"}).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Sidecar-Token": "secret-sidecar-token",
                },
            )
            with urllib.request.urlopen(auth_req, timeout=3) as r:
                sw = json.loads(r.read())
                self.assertTrue(sw["ok"])
                self.assertEqual(sw["switched_to"], "cattleya")
            self.assertEqual(self.store.load_config()["default_persona"], "cattleya")

            # 5. Sidecar is read-only for visual assets (POST /api/live2d/link removed -> 404);
            #    linking through core PersonaVisualStore serves binary .moc3 immediately
            stale_link_req = urllib.request.Request(
                f"{base}/api/live2d/link",
                data=json.dumps({"persona_id": "cattleya", "model_path": str(model_dir)}).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Sidecar-Token": "secret-sidecar-token",
                },
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx404:
                urllib.request.urlopen(stale_link_req, timeout=3)
            self.assertEqual(ctx404.exception.code, 404)
            ctx404.exception.close()

            lres = PersonaVisualStore(self.store).set_live2d_path("cattleya", str(model_dir))
            self.assertTrue(lres["linked"])

            with urllib.request.urlopen(f"{base}/api/live2d/cattleya/cat.moc3", timeout=3) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.read(), b"MOC3_CAT")

            # 6. Built-in 2.5D puppet manifest & asset serving + traversal guard
            puppet_dir = self.personas_dir / "angela" / "puppet"
            puppet_dir.mkdir(parents=True, exist_ok=True)
            (puppet_dir / "body.png").write_bytes(TINY_PNG)
            (puppet_dir / "puppet.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "parts": {"body": {"file": "body.png", "x": 0, "y": 0, "w": 1, "h": 1}},
                        "expressions": [{"id": "default", "label": "Default"}],
                    }
                ),
                encoding="utf-8",
            )
            with urllib.request.urlopen(f"{base}/api/puppet/angela/puppet.json", timeout=3) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(json.loads(r.read())["version"], 1)
            with urllib.request.urlopen(f"{base}/api/puppet/angela/body.png", timeout=3) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.read(), TINY_PNG)
            with self.assertRaises(urllib.error.HTTPError) as ctx_trav:
                urllib.request.urlopen(f"{base}/api/puppet/angela/..%2Fmeta.json", timeout=3)
            self.assertEqual(ctx_trav.exception.code, 404)
            ctx_trav.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_core_switch_and_cli_visual_management(self) -> None:
        from adapters import cli

        engine = PersonaSyncEngine(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
        )
        sw = engine.switch_persona("cattleya")
        self.assertTrue(sw["ok"])
        self.assertEqual(sw["switched_to"], "cattleya")
        self.assertEqual(self.store.load_config()["default_persona"], "cattleya")

        model_dir = self.root / "cli_l2d"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "hero.moc3").write_bytes(b"MOC3_CLI")
        (model_dir / "hero.model3.json").write_text(
            json.dumps({"Version": 3, "FileReferences": {"Moc": "hero.moc3", "Textures": []}}),
            encoding="utf-8",
        )

        rc = cli.main(
            [
                "--db",
                str(self.db_path),
                "--personas-dir",
                str(self.personas_dir),
                "--addons-dir",
                str(self.empty_addons_dir),
                "persona",
                "visual",
                "cattleya",
                "--live2d",
                str(model_dir),
            ]
        )
        self.assertEqual(rc, 0)
        vis = PersonaVisualStore(self.store).describe_visuals("cattleya")
        self.assertEqual(vis["mode"], "live2d")

        rc_clear = cli.main(
            [
                "--db",
                str(self.db_path),
                "--personas-dir",
                str(self.personas_dir),
                "--addons-dir",
                str(self.empty_addons_dir),
                "persona",
                "visual",
                "cattleya",
                "--clear-live2d",
            ]
        )
        self.assertEqual(rc_clear, 0)
        self.assertEqual(PersonaVisualStore(self.store).describe_visuals("cattleya")["mode"], "placeholder")

    def test_live_mood_store_mcp_cli_and_sidecar_streaming(self) -> None:
        from adapters import cli
        from adapters.mcp_server import LociMCPServer
        from loci import PersonaMoodStore

        mood_path = self.db_path.parent / "persona_mood.json"
        moods = PersonaMoodStore(mood_path)

        # 1. Alias normalization, per-persona isolation, and TTL expiration
        res = moods.set_mood("angela", "wink", pose="akimbo", ttl_seconds=60, source="test")
        self.assertTrue(res["ok"])
        self.assertEqual(res["mood"], "teasing")
        self.assertEqual(res["pose"], "hands_on_hips")
        self.assertFalse(moods.get_mood("cattleya")["active"])

        # Expired timestamp automatically falls back to default
        expired = moods.get_mood("angela", now=res["expires_at"] + 1.0)
        self.assertFalse(expired["active"])
        self.assertEqual(expired["mood"], "default")

        # 2. MCP `loci_mood` tool updates core mood store
        mcp = LociMCPServer(db_path=self.db_path, personas_dir=self.personas_dir)
        try:
            text, is_err = mcp.call_tool("loci_mood", {"mood": "smug", "pose": "arms_crossed", "ttl": 90})
            self.assertFalse(is_err)
            self.assertIn("smug", text)
            live = moods.get_mood("angela")
            self.assertTrue(live["active"])
            self.assertEqual(live["mood"], "smug")
            self.assertEqual(live["pose"], "arms_crossed")

            # 2B. Per-persona custom expression/pose declared in puppet.json is accepted, unknown IDs still rejected
            helena_puppet_dir = self.personas_dir / "helena" / "puppet"
            helena_puppet_dir.mkdir(parents=True, exist_ok=True)
            (helena_puppet_dir / "puppet.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "expressions": [{"id": "default"}, {"id": "excited"}, {"id": "pout_teary"}],
                        "poses": [{"id": "default", "part": "body"}, {"id": "teddy", "part": "body_teddy"}, {"id": "eureka", "part": "body_eureka"}],
                        "parts": {"body": {"file": "body.png"}, "head_base": {"file": "head_base.png"}},
                    }
                ),
                encoding="utf-8",
            )
            # Verify web-mode describe_persona_visuals includes puppet mtime_ns without NameError
            from sidecars.loci_stage.assets_resolver import PersonaVisualResolver

            vres = PersonaVisualResolver(self.store)
            hvis = vres.describe_persona_visuals("helena")
            self.assertEqual(hvis["mode"], "puppet")
            self.assertGreater(int(hvis["puppet"]["mtime_ns"]), 0)

            custom_moods = PersonaMoodStore(mood_path, personas_dir=self.personas_dir)
            cres = custom_moods.set_mood("helena", "excited", pose="eureka", ttl_seconds=60, source="test")
            self.assertTrue(cres["ok"])
            self.assertEqual(cres["mood"], "excited")
            self.assertEqual(cres["pose"], "eureka")
            with self.assertRaises(ValueError):
                custom_moods.set_mood("helena", "not_a_real_mood_xyz", ttl_seconds=60)
            with self.assertRaises(ValueError):
                custom_moods.set_mood("angela", "excited", pose="teddy", ttl_seconds=60)
        finally:
            mcp.close()

        # 3. Sidecar snapshot exposes mood cleanly and preserves ETag 304 when steady
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            app_data_dir=self.app_data,
            quota_client=FailClosedQuotaClient(ls_address="", csrf_token=""),
        )
        snap1 = state.build_snapshot()
        self.assertTrue(snap1["mood"]["active"])
        self.assertEqual(snap1["mood"]["mood"], "smug")
        self.assertNotIn("age_seconds", snap1["mood"])

        # 4. CLI `loci mood --clear` resets cleanly
        rc = cli.main(
            [
                "--db",
                str(self.db_path),
                "--personas-dir",
                str(self.personas_dir),
                "--addons-dir",
                str(self.empty_addons_dir),
                "mood",
                "--clear",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse(moods.get_mood("angela")["active"])

    def test_validate_puppet_bundle_and_reusable_helpers(self) -> None:
        from loci.visuals import validate_puppet_bundle

        # Minimal valid 2x2 PNG bytes (stdlib-only check)
        import struct
        import zlib

        def _make_png(w: int, h: int) -> bytes:
            raw = b"".join(b"\x00" + b"\xff\x80\x80\xff" * w for _ in range(h))
            def _chunk(tag: bytes, payload: bytes) -> bytes:
                return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
            ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
            return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")

        pdir = self.store.persona_dir("angela") / "puppet"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "body.png").write_bytes(_make_png(16, 24))
        (pdir / "head_base.png").write_bytes(_make_png(12, 12))
        manifest = {
            "version": 2,
            "format": "loci-puppet-2.5d",
            "canvas": {"w": 2048, "h": 2048},
            "poses": [{"id": "default", "label": "Default", "part": "body"}],
            "expressions": [
                {"id": "default", "label": "Default", "pose": "default", "fx": [], "can_blink": True},
            ],
            "parts": {
                "body": {"file": "body.png", "x": 100, "y": 200, "w": 16, "h": 24},
                "head_base": {"file": "head_base.png", "x": 102, "y": 188, "w": 12, "h": 12},
            },
        }
        (pdir / "puppet.json").write_text(json.dumps(manifest), encoding="utf-8")

        ok_rep = validate_puppet_bundle(pdir)
        self.assertTrue(ok_rep["ok"])
        self.assertEqual(ok_rep["errors"], [])
        self.assertEqual(ok_rep["parts_count"], 2)
        self.assertIn("smug", ok_rep["missing_canonical_moods"])

        # Missing referenced face part must fail validation cleanly
        broken = dict(manifest)
        broken["expressions"] = [{"id": "smug", "face": "face_missing", "pose": "default", "fx": ["sparkle"]}]
        (pdir / "puppet.json").write_text(json.dumps(broken), encoding="utf-8")
        bad_rep = validate_puppet_bundle(pdir)
        self.assertFalse(bad_rep["ok"])
        self.assertTrue(any("face_missing" in err for err in bad_rep["errors"]))

        # Restore valid manifest and test dark QA sheet helper if Pillow/numpy are available
        (pdir / "puppet.json").write_text(json.dumps(manifest), encoding="utf-8")
        try:
            from loci.puppet import render_dark_qa_sheet
        except ImportError:
            return
        qa_png = self.root / "qa_sheet.png"
        saved = render_dark_qa_sheet(pdir, qa_png)
        self.assertTrue(saved.is_file())
        self.assertGreater(saved.stat().st_size, 100)

    def test_remote_gateway_security_conversations_and_cli(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from adapters import cli
        from loci.remote import RemoteGatewayStore, SESSION_COOKIE_NAME
        from sidecars.loci_stage.server import RemoteGatewayManager
        from addons.antigravity.telemetry import ConversationServiceClient

        # 1. Core store + CLI `remote` lifecycle
        rstore = RemoteGatewayStore(self.db_path.parent / "remote_gateway.json")
        rc = cli.main(
            [
                "--db",
                str(self.db_path),
                "--personas-dir",
                str(self.personas_dir),
                "--addons-dir",
                str(self.empty_addons_dir),
                "remote",
                "--enable",
                "--port",
                "18766",
                "--default-model",
                "pro",
                "--default-project",
                "proj-demo-123",
            ]
        )
        self.assertEqual(rc, 0)
        cfg = rstore.load()
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["port"], 18766)
        self.assertFalse(cfg["allow_new_chat"])
        self.assertGreaterEqual(len(cfg["token"]), 32)
        tok = cfg["token"]
        # Explicitly opt in to allow_new_chat for legacy CreateConversation contract checks below
        rstore.configure(allow_new_chat=True)

        # 2. Mock local Antigravity ConversationService RPC server
        rpc_calls = []

        class _FakeLS(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                ln = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(ln).decode("utf-8") or "{}")
                rpc_calls.append((self.path, self.headers.get("x-antigravity-csrf-token"), body))
                if self.path.endswith("/ListConversations"):
                    resp = {
                        "conversations": [
                            {
                                "id": "conv-1111",
                                "metadata": {"projectId": "proj-demo-123"},
                                "annotations": {"title": "Existing Session"},
                                "state": {"runState": "RUN_STATE_IDLE"},
                            }
                        ]
                    }
                elif self.path.endswith("/CreateConversation"):
                    resp = {
                        "conversation": {
                            "id": "conv-new-9999",
                            "metadata": {"projectId": body.get("projectId", "")},
                            "annotations": {"title": body.get("title", "")},
                            "state": {"summary": "New remote chat", "runState": "RUN_STATE_RUNNING"},
                        }
                    }
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        fake_ls = HTTPServer(("127.0.0.1", 0), _FakeLS)
        ls_port = fake_ls.server_address[1]
        ls_thread = threading.Thread(target=fake_ls.serve_forever, daemon=True)
        ls_thread.start()

        conv_client = ConversationServiceClient(ls_address=f"127.0.0.1:{ls_port}", csrf_token="csrf-xyz")
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            app_data_dir=self.app_data,
            quota_client=FailClosedQuotaClient(ls_address="", csrf_token=""),
            conversations_client=conv_client,
            remote_store=rstore,
        )
        remote_srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="remote")
        rport = remote_srv.server_address[1]
        rthread = threading.Thread(target=remote_srv.serve_forever, daemon=True)
        rthread.start()

        try:
            base = f"http://127.0.0.1:{rport}"

            # Public healthz & PWA manifest succeed without auth
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                self.assertEqual(json.loads(resp.read().decode("utf-8"))["mode"], "remote")
            with urllib.request.urlopen(f"{base}/manifest.json", timeout=3) as resp:
                self.assertEqual(json.loads(resp.read().decode("utf-8"))["display"], "standalone")

            # Unauthenticated snapshot is strictly rejected (401)
            with self.assertRaises(urllib.error.HTTPError) as ctx401:
                urllib.request.urlopen(f"{base}/api/snapshot", timeout=3)
            self.assertEqual(ctx401.exception.code, 401)
            ctx401.exception.close()

            # Wrong login token -> 401
            bad_req = urllib.request.Request(
                f"{base}/api/auth/login",
                data=json.dumps({"token": "wrong-token"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(ctx_bad.exception.code, 401)
            ctx_bad.exception.close()

            # Valid login returns HttpOnly session cookie
            login_req = urllib.request.Request(
                f"{base}/api/auth/login",
                data=json.dumps({"token": tok}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(login_req, timeout=3) as resp:
                set_cookie = resp.headers.get("Set-Cookie") or ""
                self.assertIn(f"{SESSION_COOKIE_NAME}=", set_cookie)
                self.assertIn("HttpOnly", set_cookie)
                cookie_pair = set_cookie.split(";", 1)[0]

            # Authenticated GET /api/conversations works via HttpOnly cookie & includes human-readable project_items
            conv_req = urllib.request.Request(f"{base}/api/conversations", headers={"Cookie": cookie_pair})
            with urllib.request.urlopen(conv_req, timeout=3) as resp:
                cdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(cdata["available"])
                self.assertEqual(cdata["projects"], ["proj-demo-123"])
                self.assertEqual(len(cdata["project_items"]), 1)
                self.assertIn("Existing Session", cdata["project_items"][0]["label"])

            # Save custom project alias via POST /api/projects/alias and verify label updates
            alias_req = urllib.request.Request(
                f"{base}/api/projects/alias",
                data=json.dumps({"project_id": "proj-demo-123", "alias": "MethodOfLoci"}).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie_pair,
                    "X-Requested-With": "loci-stage",
                },
            )
            with urllib.request.urlopen(alias_req, timeout=3) as resp:
                ares = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ares["ok"])
                self.assertEqual(ares["alias"], "MethodOfLoci")

            with urllib.request.urlopen(conv_req, timeout=3) as resp:
                cdata2 = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(cdata2["project_items"][0]["label"].startswith("MethodOfLoci"))

            # Cookie POST without CSRF header is blocked (403)
            no_csrf = urllib.request.Request(
                f"{base}/api/conversations/create",
                data=json.dumps({"title": "No CSRF"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "Cookie": cookie_pair},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_csrf:
                urllib.request.urlopen(no_csrf, timeout=3)
            self.assertEqual(ctx_csrf.exception.code, 403)
            ctx_csrf.exception.close()

            # Cookie POST with CSRF header switches persona & calls CreateConversation
            create_req = urllib.request.Request(
                f"{base}/api/conversations/create",
                data=json.dumps(
                    {
                        "persona_id": "cattleya",
                        "title": "Mobile Test",
                        "model": "pro",
                        "prompt": "Hello from mobile",
                    }
                ).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie_pair,
                    "X-Requested-With": "loci-stage",
                },
            )
            with urllib.request.urlopen(create_req, timeout=3) as resp:
                created = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(created["ok"])
                self.assertEqual(created["switched_persona"], "cattleya")
                self.assertEqual(created["conversation"]["id"], "conv-new-9999")
                self.assertEqual(self.store.load_config()["default_persona"], "cattleya")

            # Verify CreateConversation forwarded csrf token, projectId, and prompt
            create_rpc = [c for c in rpc_calls if c[0].endswith("/CreateConversation")]
            self.assertEqual(len(create_rpc), 1)
            self.assertEqual(create_rpc[0][1], "csrf-xyz")
            self.assertEqual(create_rpc[0][2]["projectId"], "proj-demo-123")
            self.assertEqual(create_rpc[0][2]["prompt"], [{"text": "Hello from mobile"}])

            # Rotating token immediately invalidates old session cookie
            rstore.configure(rotate_token=True)
            with self.assertRaises(urllib.error.HTTPError) as ctx_rot:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/snapshot", headers={"Cookie": cookie_pair}),
                    timeout=3,
                )
            self.assertEqual(ctx_rot.exception.code, 401)
            ctx_rot.exception.close()

            # Disabling allow_new_chat blocks remote CreateConversation (403)
            new_tok = rstore.load()["token"]
            rstore.configure(allow_new_chat=False)
            dis_req = urllib.request.Request(
                f"{base}/api/conversations/create",
                data=json.dumps({"title": "Blocked"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {new_tok}"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_dis:
                urllib.request.urlopen(dis_req, timeout=3)
            self.assertEqual(ctx_dis.exception.code, 403)
            ctx_dis.exception.close()

            # Invalid port or invalid/public host is rejected cleanly
            with self.assertRaises(ValueError):
                rstore.configure(enabled=True, port=0)
            with self.assertRaises(ValueError):
                rstore.configure(host="not-an-ip")
            with self.assertRaises(ValueError):
                rstore.configure(host="8.8.8.8")

            # Custom LAN/VPN host persists across project alias edits and CLI --host
            rc_host = cli.main(
                [
                    "--db",
                    str(self.db_path),
                    "--personas-dir",
                    str(self.personas_dir),
                    "--addons-dir",
                    str(self.empty_addons_dir),
                    "remote",
                    "--host",
                    "192.168.1.34",
                ]
            )
            self.assertEqual(rc_host, 0)
            self.assertEqual(rstore.load()["host"], "192.168.1.34")
            rstore.set_project_alias("proj-demo-123", "MethodOfLociLAN")
            self.assertEqual(rstore.load()["host"], "192.168.1.34")

            # RemoteGatewayManager hot-reconciles start, host rebind, and stop on a valid high port
            rstore.configure(enabled=True, host="127.0.0.1", port=59876)
            mgr = RemoteGatewayManager(state, poll_interval=10.0)
            mgr.reconcile_once()
            self.assertEqual(state._remote_bound_host, "127.0.0.1")
            self.assertEqual(state._remote_bound_port, 59876)
            rstore.configure(host="0.0.0.0")
            mgr.reconcile_once()
            self.assertEqual(state._remote_bound_host, "0.0.0.0")
            self.assertEqual(state._remote_bound_port, 59876)
            rstore.configure(enabled=False)
            mgr.reconcile_once()
            self.assertEqual(state._remote_bound_host, "")
            self.assertEqual(state._remote_bound_port, 0)
            mgr.stop()
        finally:
            remote_srv.shutdown()
            remote_srv.server_close()
            fake_ls.shutdown()
            fake_ls.server_close()

    def test_antigravity_addon_bundles_native_sidecar_manifest(self) -> None:
        agy = AntigravityAddon()
        res = agy.sync(
            store=self.store,
            addon_cfg={"plugins_dir": str(self.plugins_dir), "slot_plugin": "Persona-Studio"},
            db_path=self.db_path,
            legacy_json_path=self.root / "personas.json",
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["sidecar_bundled"])

        sidecar_json = self.plugins_dir / "Persona-Studio" / "sidecars" / SIDECAR_FOLDER_NAME / "sidecar.json"
        self.assertTrue(sidecar_json.is_file())
        manifest = json.loads(sidecar_json.read_text(encoding="utf-8"))
        self.assertTrue(manifest["has_web_ui"])
        self.assertEqual(manifest["ui_config"]["views"][0]["entrypoint"], "SIDECAR_UI_ENTRYPOINT_AUX_PANE")
        self.assertTrue(manifest["args"][0].endswith("server.py"))
        self.assertTrue(res["hooks_bundled"])
        hooks_path = self.plugins_dir / "Persona-Studio" / "hooks.json"
        self.assertTrue(hooks_path.is_file())
        hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("loci-persona-switch-guard", hooks_data)
        self.assertIn("PreInvocation", hooks_data["loci-persona-switch-guard"])

    def test_sidecar_snapshot_and_switch_report_antigravity_slot_sync(self) -> None:
        import shutil

        iso_addons = self.root / "iso_agy_addons"
        shutil.copytree(ROOT_DIR / "addons" / "antigravity", iso_addons / "antigravity")
        self.store.set_addon_config(
            "antigravity",
            {"plugins_dir": str(self.plugins_dir), "slot_plugin": "Persona-Studio"},
        )
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=iso_addons,
            app_data_dir=self.app_data,
            auth_token="slot-test-token",
            quota_client=FailClosedQuotaClient(ls_address="", csrf_token=""),
        )
        snap_before = state.build_snapshot()
        slot_before = snap_before["runtime"]["host_slot"]
        self.assertTrue(slot_before["configured"])
        self.assertFalse(slot_before["synced"])

        sw = state.switch_persona("cattleya")
        self.assertTrue(sw["ok"])
        self.assertTrue(sw["host_slot"]["synced"])
        self.assertEqual(sw["host_slot"]["detected_persona"], "cattleya")

        snap_after = state.build_snapshot()
        slot_after = snap_after["runtime"]["host_slot"]
        self.assertTrue(slot_after["synced"])
        self.assertEqual(slot_after["active_persona"], "cattleya")
        self.assertEqual(slot_after["detected_persona"], "cattleya")
        self.assertIn("specialty", snap_after["active_persona"])
        self.assertEqual(snap_after["active_persona"]["council_model"], "inherit")

    def test_mood_store_concurrent_thread_and_multiprocess_locking(self) -> None:
        import subprocess
        from concurrent.futures import ThreadPoolExecutor
        from loci import PersonaMoodStore

        mood_path = self.db_path.parent / "persona_mood.json"
        moods = PersonaMoodStore(mood_path, personas_dir=self.personas_dir)

        # 1. Multi-thread contention across 4 personas: zero lost updates
        targets = [
            ("angela", "smug", "arms_crossed"),
            ("helena", "teasing", "thinking"),
            ("cattleya", "happy_closed", "default"),
            ("sophia", "serious", "hands_on_hips"),
        ]

        def _worker_thread(item: tuple[str, str, str]) -> None:
            pid, md, ps = item
            local_store = PersonaMoodStore(mood_path, personas_dir=self.personas_dir)
            for _ in range(12):
                local_store.set_mood(pid, md, pose=ps, ttl_seconds=120, source="thread")

        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(_worker_thread, targets))

        all_moods = moods.get_all_moods()
        self.assertEqual(set(all_moods.keys()), {"angela", "helena", "cattleya", "sophia"})
        for pid, md, ps in targets:
            self.assertTrue(all_moods[pid]["active"])
            self.assertEqual(all_moods[pid]["mood"], md)
            self.assertEqual(all_moods[pid]["pose"], ps)

        # 2. Multi-process contention: 4 concurrent Python processes updating distinct personas simultaneously
        mood_path.unlink(missing_ok=True)
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from loci import PersonaMoodStore; "
            "s = PersonaMoodStore(sys.argv[2]); "
            "[s.set_mood(sys.argv[3], sys.argv[4], ttl_seconds=120, source='mp') for _ in range(10)]"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", code, str(ROOT_DIR), str(mood_path), pid, md],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for pid, md, _ps in targets
        ]
        for proc in procs:
            _, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, err)

        mp_moods = moods.get_all_moods()
        self.assertEqual(set(mp_moods.keys()), {"angela", "helena", "cattleya", "sophia"})
        for pid, md, _ps in targets:
            self.assertTrue(mp_moods[pid]["active"])
            self.assertEqual(mp_moods[pid]["mood"], md)

    def test_council_prefs_endpoint_cache_etag_and_detail_payload(self) -> None:
        from loci import CouncilStateStore

        self.store.save_persona(persona_id="helena", display_name="헬레나", prompt="# Role: Helena")
        state = SidecarState(
            personas_dir=self.personas_dir,
            db_path=self.db_path,
            addons_dir=self.empty_addons_dir,
            app_data_dir=self.app_data,
            auth_token="council-tok-123",
            quota_client=FailClosedQuotaClient(ls_address="", csrf_token=""),
        )
        srv, _ = create_server(host="127.0.0.1", port=0, state=state, gateway_mode="sidecar")
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        try:
            # 1. POST /api/council/prefs requires valid sidecar token
            req_unauth = urllib.request.Request(
                f"{base}/api/council/prefs",
                data=json.dumps({"enabled": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                urllib.request.urlopen(req_unauth, timeout=5)
            self.assertEqual(ctx_err.exception.code, 401)
            ctx_err.exception.close()

            # 2. Valid token updates and persists council prefs in SSOT config.json
            req_ok = urllib.request.Request(
                f"{base}/api/council/prefs",
                data=json.dumps({"enabled": True, "personas": ["angela", "helena", "ghost"], "rounds": 2}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Sidecar-Token": "council-tok-123"},
                method="POST",
            )
            with urllib.request.urlopen(req_ok, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertTrue(body["prefs"]["enabled"])
                self.assertEqual(body["prefs"]["personas"], ["angela", "helena"])
                self.assertEqual(body["prefs"]["rounds"], 2)

            # 3. Write live council state + moods; verify snapshot payload & ETag 304 stability
            state.moods.set_mood("angela", "smug", ttl_seconds=120, source="council")
            state.moods.set_mood("helena", "teasing", ttl_seconds=120, source="council")
            cstore = CouncilStateStore(self.db_path.parent / "council_state.json")
            cstore.start_session(
                session_id="sess-live-1",
                topic="스테이지 3단계 검증",
                participants=[
                    {"id": "angela", "display_name": "안젤라", "specialty": "아키텍처", "model": "pro", "effort": "auto"},
                    {"id": "helena", "display_name": "헬레나", "specialty": "리서치", "model": "flash", "effort": "auto"},
                ],
                chair_id="angela",
                total_rounds=2,
                backend="workflow",
            )
            cstore.update_round(
                current_round=1,
                phase="Round 1 · 독립 발제",
                round_results=[
                    (
                        {"id": "angela", "display_name": "안젤라"},
                        {"stance": "스포트라이트 우선", "speech": "전체 발언 본문 A입니다.", "_synced_mood": "smug"},
                    )
                ],
            )

            with urllib.request.urlopen(f"{base}/api/snapshot", timeout=5) as r1:
                self.assertEqual(r1.status, 200)
                etag1 = r1.headers.get("ETag")
                self.assertTrue(etag1)
                snap1 = json.loads(r1.read().decode("utf-8"))
                self.assertTrue(snap1["council"]["prefs"]["enabled"])
                self.assertEqual(snap1["council"]["prefs"]["rounds"], 2)
                self.assertTrue(snap1["council"]["live"]["active"])
                self.assertEqual(snap1["council"]["live"]["participants"][0]["latest_speech"], "전체 발언 본문 A입니다.")
                self.assertEqual(snap1["moods"]["angela"]["mood"], "smug")
                self.assertEqual(snap1["moods"]["helena"]["mood"], "teasing")
                self.assertNotIn("age_seconds", snap1["moods"]["angela"])
                self.assertIn("visuals", snap1["personas"][0])

            # Same state -> HTTP 304 Not Modified
            req_304 = urllib.request.Request(f"{base}/api/snapshot", headers={"If-None-Match": etag1})
            with self.assertRaises(urllib.error.HTTPError) as ctx_304:
                urllib.request.urlopen(req_304, timeout=5)
            self.assertEqual(ctx_304.exception.code, 304)
            ctx_304.exception.close()

            # 4. Transient malformed JSON preserves last-known-good state without throwing
            good_raw = cstore.state_path.read_text(encoding="utf-8")
            cstore.state_path.write_text("{corrupt partial write", encoding="utf-8")
            with urllib.request.urlopen(f"{base}/api/snapshot", timeout=5) as r_corrupt:
                snap_corrupt = json.loads(r_corrupt.read().decode("utf-8"))
                self.assertTrue(snap_corrupt["council"]["live"]["active"])
                self.assertEqual(snap_corrupt["council"]["live"]["topic"], "스테이지 3단계 검증")
            cstore.state_path.write_text(good_raw, encoding="utf-8")

            # 5. Completed inactive session shrinks speech in /api/snapshot while /api/council/detail serves full text
            cstore.finish_session(
                status="completed",
                consensus={"summary": "1+3 스포트라이트 확정", "consensus_points": ["B안 채택"]},
            )
            with urllib.request.urlopen(f"{base}/api/snapshot", timeout=5) as r_done:
                snap_done = json.loads(r_done.read().decode("utf-8"))
                live_done = snap_done["council"]["live"]
                self.assertFalse(live_done["active"])
                self.assertTrue(live_done["has_detail"])
                self.assertEqual(live_done["consensus_summary"], "1+3 스포트라이트 확정")
                self.assertNotIn("latest_speech", live_done["participants"][0])

            with urllib.request.urlopen(f"{base}/api/council/detail", timeout=5) as r_det:
                detail_body = json.loads(r_det.read().decode("utf-8"))
                self.assertTrue(detail_body["ok"])
                self.assertEqual(detail_body["live"]["participants"][0]["latest_speech"], "전체 발언 본문 A입니다.")
                self.assertEqual(detail_body["live"]["consensus"]["consensus_points"], ["B안 채택"])
                self.assertIn("seq", detail_body["live"])
                self.assertIn("state", detail_body["live"]["participants"][0])

            # 6. Selecting more than 4 personas returns HTTP 400
            for extra_id in ("p3", "p4", "p5"):
                self.store.save_persona(persona_id=extra_id, display_name=extra_id, prompt=f"# {extra_id}")
            req_over = urllib.request.Request(
                f"{base}/api/council/prefs",
                data=json.dumps({"personas": ["angela", "helena", "cattleya", "p3", "p4"]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Sidecar-Token": "council-tok-123"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_over:
                urllib.request.urlopen(req_over, timeout=5)
            self.assertEqual(ctx_over.exception.code, 400)
            ctx_over.exception.close()

            # 7. Switching to casual mode (`티타임 · 일상 수다`) persists mode, effort, max_speakers & exposes casual live fields
            req_casual = urllib.request.Request(
                f"{base}/api/council/prefs",
                data=json.dumps(
                    {
                        "enabled": True,
                        "mode": "casual",
                        "rounds": 1,
                        "casual_effort": "medium",
                        "casual_max_speakers": 2,
                        "profile": "beta",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Sidecar-Token": "council-tok-123"},
                method="POST",
            )
            with urllib.request.urlopen(req_casual, timeout=5) as r_cas:
                cas_body = json.loads(r_cas.read().decode("utf-8"))
                self.assertTrue(cas_body["ok"])
                self.assertEqual(cas_body["prefs"]["mode"], "casual")
                self.assertEqual(cas_body["prefs"]["rounds"], 1)
                self.assertEqual(cas_body["prefs"]["casual_effort"], "medium")
                self.assertEqual(cas_body["prefs"]["casual_max_speakers"], 2)
                self.assertEqual(cas_body["prefs"]["profile"], "beta")

            for bad_payload in (
                {"mode": "invalid_tea"},
                {"casual_effort": "xhigh"},
                {"casual_max_speakers": 0},
                {"casual_max_speakers": 5},
                {"casual_max_speakers": True},
                {"profile": "gamma"},
                {"profile": ""},
                {"profile": 123},
            ):
                req_bad = urllib.request.Request(
                    f"{base}/api/council/prefs",
                    data=json.dumps(bad_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Sidecar-Token": "council-tok-123"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                    urllib.request.urlopen(req_bad, timeout=5)
                self.assertEqual(ctx_bad.exception.code, 400)
                ctx_bad.exception.close()

            cstore.start_session(
                session_id="sess-casual-1",
                topic="좋은 아침!",
                participants=[
                    {"id": "angela", "display_name": "안젤라", "specialty": "아키텍처", "model": "pro", "effort": "low"},
                    {"id": "helena", "display_name": "헬레나", "specialty": "리서치", "model": "flash", "effort": "low"},
                ],
                chair_id="angela",
                total_rounds=1,
                backend="agy",
                mode="casual",
            )
            cstore.update_participant(
                "angela",
                round_id=1,
                mood="smug",
                state="done",
                latest_speech="좋은 아침입니다, 주인님.",
                speaking=False,
                spoke=True,
                reply_to="user",
                char_count=14,
                over_limit=False,
            )
            cstore.update_participant(
                "helena",
                round_id=1,
                mood="teasing",
                state="passed",
                clear_speech=True,
                speaking=False,
                spoke=False,
                reply_to="angela",
                escalate=True,
            )
            cstore.finish_session(
                status="completed",
                metrics={"spoken_count": 1, "passed_count": 1, "listening_count": 0, "avg_chars": 14.0, "over_limit_count": 0, "avg_duration_ms": 950},
                escalate_suggested=True,
            )

            with urllib.request.urlopen(f"{base}/api/snapshot", timeout=5) as r_cas_snap:
                snap_cas = json.loads(r_cas_snap.read().decode("utf-8"))
                self.assertEqual(snap_cas["council"]["prefs"]["mode"], "casual")
                self.assertEqual(snap_cas["council"]["live"]["mode"], "casual")
                self.assertTrue(snap_cas["council"]["live"]["escalate_suggested"])
                self.assertEqual(snap_cas["council"]["live"]["casual_metrics"]["passed_count"], 1)
                p_by_id = {p["id"]: p for p in snap_cas["council"]["live"]["participants"]}
                self.assertTrue(p_by_id["angela"]["spoke"])
                self.assertEqual(p_by_id["angela"]["reply_to"], "user")
                self.assertFalse(p_by_id["helena"]["spoke"])
                self.assertEqual(p_by_id["helena"]["state"], "passed")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_agy_usage_quota_parsing_and_ls_merge(self) -> None:
        from addons.antigravity.telemetry import parse_agy_usage_output, _merge_quota_with_agy_usage

        raw_usage = (
            "Gemini Models\tWeekly Limit Remaining\t82%\t2026-12-18T13:27:58Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t73%\t2026-12-12T16:14:45Z\n"
            "Claude and GPT models\tWeekly Limit Remaining\t95%\t2026-12-19T13:49:46Z\n"
            "Claude and GPT models\tFive Hour Limit Remaining\t91%\t2026-12-12T18:49:46Z\n"
        )
        parsed = parse_agy_usage_output(raw_usage)
        self.assertTrue(parsed["available"])
        by_fam = {b["family"]: b for b in parsed["buckets"]}
        self.assertEqual(by_fam["Gemini"]["five_hour_pct"], 73.0)
        self.assertEqual(by_fam["Gemini"]["weekly_pct"], 82.0)
        self.assertEqual(by_fam["Claude"]["display_label"], "Claude / GPT")
        self.assertEqual(by_fam["Claude"]["five_hour_pct"], 91.0)
        self.assertEqual(by_fam["Claude"]["weekly_pct"], 95.0)

        # Merge overrides stale LS 100% Claude bucket with live agy usage while keeping LS tier & models
        ls_stub = parse_user_status_quota(
            {
                "userStatus": {
                    "userTier": {"name": "Google AI Ultra"},
                    "cascadeModelConfigData": {
                        "clientModelConfigs": [
                            {
                                "label": "Claude Opus 5.5 (High)",
                                "modelId": "claude-opus-5-5-high",
                                "quotaInfo": {"remainingFraction": 1.0, "resetTime": "2026-12-12T18:00:00Z"},
                            },
                            {
                                "label": "Gemini 4 Neon",
                                "modelId": "gemini-4-neon",
                                "quotaInfo": {"remainingFraction": 0.8, "resetTime": "2026-12-12T18:00:00Z"},
                            },
                        ]
                    },
                }
            }
        )
        merged = _merge_quota_with_agy_usage(ls_stub, parsed)
        self.assertEqual(merged["tier"], "Google AI Ultra")
        self.assertEqual(merged["source"], "ls+agy_usage")
        self.assertEqual(len(merged["models"]), 2)
        m_by_fam = {b["family"]: b for b in merged["buckets"]}
        self.assertEqual(m_by_fam["Claude"]["five_hour_pct"], 91.0)
        self.assertEqual(m_by_fam["Claude"]["weekly_pct"], 95.0)

    def test_ssot_watcher_publishes_on_external_config_change_and_snapshot_version(self) -> None:
        import tempfile
        import time
        from pathlib import Path
        from loci import __version__
        from sidecars.loci_stage.server import SidecarState

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "personas"
            pdir.mkdir(parents=True)
            state = SidecarState(
                personas_dir=pdir,
                db_path=root / "data" / "palace.db",
                addons_dir=root / "addons",
                host_id="neutral",
            )
            snap = state.build_snapshot()
            self.assertEqual(snap["version"], __version__)
            self.assertEqual(snap["runtime"]["version"], __version__)

            seq_before = state.sse_bus.latest_seq
            state.start_ssot_watcher(interval_sec=0.1)
            try:
                # Simulate external Studio write directly to config.json bypassing HTTP POST
                state.store.set_council_prefs(profile="beta")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and state.sse_bus.latest_seq <= seq_before:
                    time.sleep(0.05)
                self.assertGreater(state.sse_bus.latest_seq, seq_before)
            finally:
                state.stop_ssot_watcher()
                state.sse_bus.close()


if __name__ == "__main__":
    unittest.main()
