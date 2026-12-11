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
from sidecars.loci_stage.telemetry import (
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
        self.assertFalse((self.plugins_dir / "Persona-Studio" / "hooks.json").exists())


if __name__ == "__main__":
    unittest.main()
