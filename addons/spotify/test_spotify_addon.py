"""Offline unit tests for the private Spotify addon (auth, client, MCP server, addon discovery)."""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from addons.spotify.auth import (
    DEFAULT_REDIRECT_URI,
    DEFAULT_SCOPES,
    PLAYLIST_MODIFY_SCOPES,
    SpotifyAuthError,
    SpotifyConfig,
    SpotifyTokenStore,
    build_authorize_url,
    generate_pkce_pair,
    load_spotify_config,
    validate_redirect_uri,
)
from addons.spotify.client import SpotifyApiError, SpotifyClient
from addons.spotify.mcp_server import SPOTIFY_MCP_TOOLS, SpotifyMCPServer
from loci import discover_addons


class TestSpotifyAuth(unittest.TestCase):
    def test_redirect_uri_validation(self) -> None:
        self.assertEqual(validate_redirect_uri(DEFAULT_REDIRECT_URI), DEFAULT_REDIRECT_URI)
        self.assertEqual(validate_redirect_uri("http://[::1]:9000/callback"), "http://[::1]:9000/callback")
        self.assertEqual(validate_redirect_uri("https://example.com/callback"), "https://example.com/callback")
        for bad in (
            "http://localhost:8888/callback",
            "http://127.0.0.1/callback",
            "http://example.com/callback",
            "http://127.0.0.1:*/callback",
            "http://127.0.0.1:8888/callback#frag",
        ):
            with self.assertRaises(SpotifyAuthError):
                validate_redirect_uri(bad)

    def test_pkce_pair_and_authorize_url(self) -> None:
        verifier, challenge = generate_pkce_pair(64)
        self.assertTrue(43 <= len(verifier) <= 128)
        self.assertNotIn("=", challenge)
        url = build_authorize_url(
            client_id="cid123",
            redirect_uri=DEFAULT_REDIRECT_URI,
            scopes=("user-read-playback-state", "user-modify-playback-state"),
            state="st123",
            code_challenge=challenge,
        )
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("state=st123", url)
        self.assertIn("redirect_uri=http%3A%2F%2F127.0.0.1%3A8888%2Fcallback", url)

    def test_refresh_and_invalid_grant_clears_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = SpotifyConfig(
                client_id="cid123",
                config_path=Path(td) / "config.local.json",
                tokens_path=Path(td) / "tokens.local.json",
            )
            now = [1000.0]

            def _ok_post(_url: str, _body: bytes, _hdrs: Dict[str, str], _t: float) -> Tuple[int, Dict[str, str], bytes]:
                return 200, {}, json.dumps({"access_token": "new_at", "expires_in": 3600}).encode("utf-8")

            store = SpotifyTokenStore(cfg, post_fn=_ok_post, clock=lambda: now[0])
            store.save(
                {
                    "client_id": "cid123",
                    "access_token": "old_at",
                    "refresh_token": "rt1",
                    "expires_at": 1020.0,
                    "authorized_at": 900.0,
                }
            )
            self.assertEqual(store.get_access_token(), "new_at")

            def _revoked(_url: str, _body: bytes, _hdrs: Dict[str, str], _t: float) -> Tuple[int, Dict[str, str], bytes]:
                return 400, {}, json.dumps({"error": "invalid_grant", "error_description": "revoked"}).encode("utf-8")

            store._post = _revoked
            with self.assertRaises(SpotifyAuthError) as ctx:
                store.refresh_access_token()
            self.assertTrue(ctx.exception.reauth_required)
            self.assertFalse(cfg.tokens_path.exists())

    def test_load_config_defaults_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.local.json"
            cfg_path.write_text(json.dumps({"client_id": "file_cid", "market": "kr"}), encoding="utf-8")
            cfg = load_spotify_config(config_path=cfg_path, env={"SPOTIFY_CLIENT_ID": "env_cid"})
            self.assertEqual(cfg.client_id, "env_cid")
            self.assertEqual(cfg.market, "KR")
            self.assertEqual(cfg.scopes, DEFAULT_SCOPES)
            self.assertEqual(
                cfg.scopes,
                (
                    "user-read-playback-state",
                    "user-modify-playback-state",
                    "playlist-read-private",
                    "playlist-modify-private",
                    "playlist-modify-public",
                ),
            )

            # Explicit legacy 3 scopes in config.local.json take precedence over expanded DEFAULT_SCOPES
            legacy_scopes = [
                "user-read-playback-state",
                "user-modify-playback-state",
                "playlist-read-private",
            ]
            cfg_path.write_text(
                json.dumps({"client_id": "file_cid", "scopes": legacy_scopes, "market": "KR"}),
                encoding="utf-8",
            )
            legacy_cfg = load_spotify_config(config_path=cfg_path, env={})
            self.assertEqual(legacy_cfg.scopes, tuple(legacy_scopes))


class TestSpotifyClientAndMcp(unittest.TestCase):
    def _make_store(
        self,
        td: str,
        clock_box: List[float],
        post_fn=None,
        *,
        config_scopes: Tuple[str, ...] = DEFAULT_SCOPES,
        token_scope: Optional[str] = " ".join(DEFAULT_SCOPES),
    ) -> SpotifyTokenStore:
        cfg = SpotifyConfig(
            client_id="cid123",
            scopes=config_scopes,
            market="KR",
            config_path=Path(td) / "config.local.json",
            tokens_path=Path(td) / "tokens.local.json",
        )
        store = SpotifyTokenStore(cfg, post_fn=post_fn, clock=lambda: clock_box[0])
        payload: Dict[str, Any] = {
            "client_id": "cid123",
            "access_token": "tok_a",
            "refresh_token": "rt_a",
            "expires_at": clock_box[0] + 3600.0,
            "authorized_at": clock_box[0],
        }
        if token_scope is not None:
            payload["scope"] = token_scope
        store.save(payload)
        return store

    def test_search_limit_clamp_cache_and_play_query(self) -> None:
        calls: List[Tuple[str, str, Optional[bytes]]] = []
        clock_box = [1000.0]

        def _http(method: str, url: str, _hdrs: Dict[str, str], body: Optional[bytes], _t: float):
            calls.append((method, url, body))
            if method == "GET" and "/search?" in url:
                if len(calls) == 1:
                    self.assertIn("limit=10", url)
                payload = {
                    "tracks": {
                        "items": [
                            {
                                "uri": "spotify:track:123abc",
                                "name": "Test Song",
                                "artists": [{"name": "Tester"}],
                                "album": {"name": "Album 1"},
                                "duration_ms": 185000,
                                "external_urls": {"spotify": "https://open.spotify.com/track/123abc"},
                            }
                        ]
                    }
                }
                return 200, {}, json.dumps(payload).encode("utf-8")
            if method == "PUT" and "/me/player/play" in url:
                return 204, {}, b""
            return 404, {}, b"{}"

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(self._make_store(td, clock_box), http_fn=_http, clock=lambda: clock_box[0])
            r1 = client.search("Test Song", limit=50)
            r2 = client.search("Test Song", limit=50)
            self.assertFalse(r1["cached"])
            self.assertTrue(r2["cached"])
            self.assertEqual(len(calls), 1)

            played = client.play_query("Test Song")
            self.assertEqual(played["played"]["uri"], "spotify:track:123abc")
            play_calls = [c for c in calls if c[0] == "PUT" and "/me/player/play" in c[1]]
            self.assertEqual(json.loads(play_calls[0][2].decode("utf-8")), {"uris": ["spotify:track:123abc"]})

            client.play(uri="spotify:album:999xyz")
            play_calls = [c for c in calls if c[0] == "PUT" and "/me/player/play" in c[1]]
            self.assertEqual(json.loads(play_calls[1][2].decode("utf-8")), {"context_uri": "spotify:album:999xyz"})

    def test_429_quota_exceeded_stops_without_retry_and_rate_limit_retries(self) -> None:
        clock_box = [1000.0]
        sleeps: List[float] = []
        seq = [
            (429, {"retry-after": "1"}, json.dumps({"error": {"status": 429, "message": "Too many"}}).encode("utf-8")),
            (200, {}, json.dumps({"devices": []}).encode("utf-8")),
            (
                429,
                {"retry-after": "120"},
                json.dumps({"error": {"status": 429, "message": "Quota", "reason": "QUOTA_EXCEEDED"}}).encode("utf-8"),
            ),
        ]
        idx = [0]

        def _http(_m: str, _u: str, _h: Dict[str, str], _b: Optional[bytes], _t: float):
            res = seq[idx[0]]
            idx[0] += 1
            return res

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(
                self._make_store(td, clock_box),
                http_fn=_http,
                clock=lambda: clock_box[0],
                sleep_fn=sleeps.append,
            )
            self.assertEqual(client.get_devices(), [])
            self.assertEqual(sleeps, [1.0])

            with self.assertRaises(SpotifyApiError) as ctx:
                client.get_devices()
            self.assertEqual(ctx.exception.reason, "QUOTA_EXCEEDED")
            self.assertEqual(idx[0], 3)  # No retry on QUOTA_EXCEEDED

            with self.assertRaises(SpotifyApiError) as ctx2:
                client.get_devices()
            self.assertEqual(ctx2.exception.reason, "QUOTA_EXCEEDED")
            self.assertEqual(idx[0], 3)  # Blocked by cooldown without HTTP call

    def test_401_auto_refresh_403_and_404_messages(self) -> None:
        clock_box = [1000.0]
        attempts = [0]
        refresh_calls = [0]

        def _post(_u: str, _b: bytes, _h: Dict[str, str], _t: float):
            refresh_calls[0] += 1
            return 200, {}, json.dumps({"access_token": "tok_refreshed", "expires_in": 3600}).encode("utf-8")

        def _http(_m: str, _u: str, hdrs: Dict[str, str], _b: Optional[bytes], _t: float):
            attempts[0] += 1
            if attempts[0] == 1:
                return 401, {}, json.dumps({"error": {"status": 401, "message": "expired"}}).encode("utf-8")
            if attempts[0] == 2:
                self.assertEqual(hdrs["Authorization"], "Bearer tok_refreshed")
                return 200, {}, json.dumps({"devices": []}).encode("utf-8")
            if attempts[0] == 3:
                return 403, {}, json.dumps({"error": {"status": 403, "message": "forbidden"}}).encode("utf-8")
            return 404, {}, json.dumps({"error": {"status": 404, "message": "No active device", "reason": "NO_ACTIVE_DEVICE"}}).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(self._make_store(td, clock_box, post_fn=_post), http_fn=_http, clock=lambda: clock_box[0])
            self.assertEqual(client.get_devices(), [])
            self.assertEqual(refresh_calls[0], 1)
            with self.assertRaises(SpotifyApiError) as c403:
                client.pause()
            self.assertIn("allowlist", str(c403.exception))
            self.assertIn("Premium", str(c403.exception))
            with self.assertRaises(SpotifyApiError) as c404:
                client.pause()
            self.assertIn("활성화된 Spotify 재생 기기", str(c404.exception))

    def test_mcp_protocol_and_addon_discovery(self) -> None:
        clock_box = [1000.0]

        def _http(method: str, url: str, _h: Dict[str, str], _b: Optional[bytes], _t: float):
            if method == "PUT" and "/me/player/volume" in url:
                self.assertIn("volume_percent=42", url)
                return 204, {}, b""
            return 204, {}, b""

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(self._make_store(td, clock_box), http_fn=_http, clock=lambda: clock_box[0])
            srv = SpotifyMCPServer(client=client)
            init = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert init is not None
            self.assertEqual(init["result"]["serverInfo"]["name"], "loci-spotify-addon")

            listed = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert listed is not None
            tool_names = [t["name"] for t in listed["result"]["tools"]]
            self.assertIn("spotify_play", tool_names)
            self.assertIn("spotify_search", tool_names)
            self.assertIn("spotify_playlists", tool_names)
            self.assertIn("spotify_playlist_items", tool_names)
            self.assertIn("spotify_playlist_create", tool_names)
            self.assertIn("spotify_playlist_update", tool_names)
            self.assertIn("spotify_playlist_add_items", tool_names)
            self.assertIn("spotify_playlist_remove_items", tool_names)

            # Only spotify_playlist_remove_items carries destructiveHint=True
            destructive_tools = [
                t["name"]
                for t in listed["result"]["tools"]
                if (t.get("annotations") or {}).get("destructiveHint") is True
            ]
            self.assertEqual(destructive_tools, ["spotify_playlist_remove_items"])

            called = srv.handle_request(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "spotify_volume", "arguments": {"volume_percent": 42}}}
            )
            assert called is not None
            self.assertFalse(called["result"]["isError"])

            # Unconfigured server returns clear setup message instead of crashing
            empty_srv = SpotifyMCPServer(
                config_path=Path(td) / "missing_cfg.json",
                tokens_path=Path(td) / "missing_tok.json",
            )
            text, is_err = empty_srv.call_tool("spotify_now_playing", {})
            self.assertTrue(is_err)
            self.assertIn("client_id", text)

            # Disabled addon short-circuits MCP tool calls before any config/API access
            pdir = Path(td) / "personas"
            from loci import PersonaStore

            pstore = PersonaStore(pdir)
            pstore.ensure_initialized()
            pstore.set_addon_enabled("spotify", False)
            disabled_srv = SpotifyMCPServer(
                config_path=Path(td) / "missing_cfg.json",
                tokens_path=Path(td) / "missing_tok.json",
                personas_dir=pdir,
                check_enabled=True,
            )
            dtext, dis_err = disabled_srv.call_tool("spotify_search", {"query": "test"})
            self.assertTrue(dis_err)
            self.assertIn("비활성화", dtext)

        addons = discover_addons()
        self.assertIn("spotify", addons)
        self.assertFalse(addons["spotify"].opt_in_per_persona)
        self.assertFalse(addons["spotify"].supports_prompt_addon)

    def test_utility_status_states_init_hook_and_no_secret_leak(self) -> None:
        from addons.spotify.addon import SpotifyAddon
        from loci.addons import normalize_utility_status, redact_utility_text, safe_utility_status

        with tempfile.TemporaryDirectory() as td:
            # Test Windows-like space & Hangul path in mcp_snippet JSON round-trip
            sub = Path(td) / "공백 경로 테스트"
            sub.mkdir()
            cfg_path = sub / "config.local.json"
            tok_path = sub / "tokens.local.json"
            addon = SpotifyAddon(config_path=cfg_path, tokens_path=tok_path)

            # Missing config -> not_configured + can_init_config=True
            st_missing = safe_utility_status(addon)
            assert st_missing is not None
            self.assertEqual(st_missing["state"], "not_configured")
            self.assertTrue(st_missing["can_init_config"])
            self.assertEqual(len(st_missing["checklist"]), 3)
            parsed_mcp = json.loads(st_missing["mcp_snippet"])
            self.assertIn("spotify", parsed_mcp["mcpServers"])

            # create-if-absent init hook creates file once and never overwrites
            r_init1 = addon.init_utility_config()
            self.assertTrue(r_init1["ok"])
            self.assertTrue(r_init1["created"])
            cfg_path.write_text(
                json.dumps(
                    {
                        "client_id": "super_secret_cid_value_999",
                        "redirect_uri": "http://127.0.0.1:8888/callback",
                        "scopes": ["user-read-playback-state"],
                        "market": "KR",
                    }
                ),
                encoding="utf-8",
            )
            r_init2 = addon.init_utility_config()
            self.assertTrue(r_init2["ok"])
            self.assertFalse(r_init2["created"])
            self.assertIn("super_secret_cid_value_999", cfg_path.read_text(encoding="utf-8"))

            # Configured without token -> needs_auth, no client_id leak
            st_needs = safe_utility_status(addon)
            assert st_needs is not None
            self.assertEqual(st_needs["state"], "needs_auth")
            self.assertFalse(st_needs["can_init_config"])
            self.assertNotIn("super_secret_cid_value_999", json.dumps(st_needs, ensure_ascii=False))

            # Expired access token WITH live refresh token -> refreshable (NOT false re-auth!)
            tok_path.write_text(
                json.dumps(
                    {
                        "client_id": "super_secret_cid_value_999",
                        "access_token": "secret_access_tok_abc",
                        "refresh_token": "secret_refresh_tok_xyz",
                        "scope": "user-read-playback-state",
                        "expires_at": 100.0,
                        "authorized_at": __import__("time").time() - 3600.0,
                    }
                ),
                encoding="utf-8",
            )
            st_ref = safe_utility_status(addon)
            assert st_ref is not None
            self.assertEqual(st_ref["state"], "refreshable")
            dump_ref = json.dumps(st_ref, ensure_ascii=False)
            self.assertNotIn("secret_access_tok_abc", dump_ref)
            self.assertNotIn("secret_refresh_tok_xyz", dump_ref)
            self.assertNotIn("super_secret_cid_value_999", dump_ref)

            # Corrupt JSON config -> config_error
            cfg_path.write_text("{broken json", encoding="utf-8")
            st_bad = safe_utility_status(addon)
            assert st_bad is not None
            self.assertEqual(st_bad["state"], "config_error")

        # Unknown keys dropped, invalid state coerced, free-form text redacted while paths/commands stay intact
        norm = normalize_utility_status(
            {
                "state": "bogus_state",
                "badge": "ok",
                "summary": "Bearer eyJhbGciOiJIUzI1NiJ9 client_id=abcdef123456 sk-abcdefghijklmno",
                "setup_command": 'py -3 "C:\\Users\\테스트 공백\\addons\\spotify\\auth.py" --show-dialog',
                "doc_path": "C:\\Users\\테스트\\client_id_notes\\README.md",
                "mcp_snippet": '{"mcpServers":{"x":{"command":"py","args":["-3","C:\\\\한글 공백\\\\s.py"]}}}',
                "secret_extra_key": "must_be_dropped",
            }
        )
        self.assertEqual(norm["state"], "error")
        self.assertNotIn("secret_extra_key", norm)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", norm["summary"])
        self.assertNotIn("abcdef123456", norm["summary"])
        self.assertNotIn("sk-abcdefghijklmno", norm["summary"])
        self.assertIn("[REDACTED]", norm["summary"])
        self.assertIn("테스트 공백", norm["setup_command"])
        self.assertEqual(norm["doc_path"], "C:\\Users\\테스트\\client_id_notes\\README.md")
        self.assertEqual(json.loads(norm["mcp_snippet"])["mcpServers"]["x"]["args"][1], "C:\\한글 공백\\s.py")
        self.assertEqual(redact_utility_text("access_token=my_secret_value"), "access_token=[REDACTED]")

    def test_playlists_and_items_use_item_field_and_cache(self) -> None:
        clock_box = [1000.0]
        calls: List[str] = []

        def _http(method: str, url: str, _h: Dict[str, str], _b: Optional[bytes], _t: float):
            calls.append(f"{method} {url}")
            if "/me/playlists?" in url:
                payload = {
                    "total": 1,
                    "items": [
                        {
                            "id": "pl123",
                            "uri": "spotify:playlist:pl123",
                            "name": "Old POP",
                            "owner": {"display_name": "demo_user"},
                            "public": True,
                            "items": {"total": 2},
                            "external_urls": {"spotify": "https://open.spotify.com/playlist/pl123"},
                        }
                    ],
                }
                return 200, {}, json.dumps(payload).encode("utf-8")
            if "/playlists/pl123/items?" in url:
                payload = {
                    "total": 1,
                    "items": [
                        {
                            "is_local": False,
                            "item": {
                                "type": "track",
                                "uri": "spotify:track:t999",
                                "name": "Africa",
                                "artists": [{"name": "TOTO"}],
                                "album": {"name": "Toto IV"},
                                "duration_ms": 295000,
                                "external_urls": {"spotify": "https://open.spotify.com/track/t999"},
                            },
                        }
                    ],
                }
                return 200, {}, json.dumps(payload).encode("utf-8")
            return 404, {}, b"{}"

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(self._make_store(td, clock_box), http_fn=_http, clock=lambda: clock_box[0])
            pls = client.get_my_playlists(limit=10)
            self.assertEqual(pls["playlists"][0]["name"], "Old POP")
            self.assertEqual(pls["playlists"][0]["total_items"], 2)

            it1 = client.get_playlist_items("spotify:playlist:pl123", limit=50)
            it2 = client.get_playlist_items("pl123", limit=50)
            self.assertFalse(it1["cached"])
            self.assertTrue(it2["cached"])
            self.assertEqual(it1["items"][0]["name"], "Africa")
            self.assertEqual(len(calls), 2)

    def test_2xx_non_json_and_whitespace_contract(self) -> None:
        clock_box = [1000.0]
        long_non_json = ("snapshot_payload_" + "X" * 200).encode("utf-8")
        responses = {
            ("POST", "/me/player/queue"): (200, {}, b"   \r\n  "),
            ("PUT", "/me/player/shuffle"): (200, {}, long_non_json),
            ("PUT", "/me/player/repeat"): (200, {}, b""),
            ("PUT", "/playlists/pl1"): (200, {}, b"OK_UPDATED_NON_JSON"),
            ("POST", "/me/player/next"): (200, {}, json.dumps({"ignored_ok": True}).encode("utf-8")),
            ("GET", "/search"): (200, {}, b"<html>unexpected html</html>"),
            ("POST", "/me/playlists"): (201, {}, b"not-json-body"),
        }

        def _http(method: str, url: str, _h: Dict[str, str], _b: Optional[bytes], _t: float):
            path = url.split("https://api.spotify.com/v1", 1)[1].split("?", 1)[0]
            return responses[(method, path)]

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(self._make_store(td, clock_box), http_fn=_http, clock=lambda: clock_box[0])
            self.assertTrue(client.add_to_queue("spotify:track:t1")["ok"])
            with self.assertLogs("addons.spotify.client", level=logging.DEBUG) as logs:
                self.assertTrue(client.set_shuffle(True)["ok"])
            # Preview in debug log is capped to 120 chars
            joined_logs = "\n".join(logs.output)
            self.assertIn("non-JSON HTTP 200", joined_logs)
            self.assertNotIn("X" * 130, joined_logs)

            self.assertTrue(client.set_repeat("context")["ok"])
            self.assertTrue(client.update_playlist("pl1", name="Renamed")["ok"])
            # Even in lenient mode (expect_json=False), valid JSON parses cleanly into dict
            parsed_lenient = client._request("POST", "/me/player/next", expect_json=False)
            self.assertEqual(parsed_lenient, {"ignored_ok": True})

            # Strict endpoints (GET & POST /me/playlists) still fail loudly on non-JSON 2xx
            with self.assertRaises(SpotifyApiError) as get_err:
                client.search("test")
            self.assertEqual(get_err.exception.status, 200)
            self.assertIn("unexpected html", str(get_err.exception))

            with self.assertRaises(SpotifyApiError) as create_err:
                client.create_playlist("Broken")
            self.assertEqual(create_err.exception.status, 201)

    def test_playlist_create_update_validation_and_cache_invalidation(self) -> None:
        clock_box = [1000.0]
        captured: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
        items_fetch_count = [0]

        def _http(method: str, url: str, _h: Dict[str, str], body: Optional[bytes], _t: float):
            parsed = json.loads(body.decode("utf-8")) if body else None
            captured.append((method, url, parsed))
            if method == "POST" and url.endswith("/me/playlists"):
                if parsed and parsed.get("name") == "MissingId":
                    return 201, {}, json.dumps({"uri": "spotify:playlist:none"}).encode("utf-8")
                if parsed and parsed.get("name") == "PublicMismatch":
                    return 201, {}, json.dumps({"id": "plWarn1", "name": "PublicMismatch", "public": True}).encode("utf-8")
                return (
                    201,
                    {},
                    json.dumps(
                        {
                            "id": "plNew1",
                            "uri": "spotify:playlist:plNew1",
                            "name": parsed["name"],
                            "public": parsed["public"],
                            "collaborative": parsed["collaborative"],
                            "description": parsed.get("description", ""),
                            "snapshot_id": "snap_init",
                            "external_urls": {"spotify": "https://open.spotify.com/playlist/plNew1"},
                        }
                    ).encode("utf-8"),
                )
            if method == "GET" and "/playlists/plNew1/items?" in url:
                items_fetch_count[0] += 1
                return 200, {}, json.dumps({"total": items_fetch_count[0], "items": []}).encode("utf-8")
            if method == "PUT" and url.endswith("/playlists/plNew1"):
                return 200, {}, b""
            return 404, {}, b"{}"

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(self._make_store(td, clock_box), http_fn=_http, clock=lambda: clock_box[0])

            # Explicit public=False sent by default
            created = client.create_playlist("Night Tea", description="Warm tracks")
            self.assertTrue(created["ok"])
            self.assertEqual(created["id"], "plNew1")
            self.assertFalse(created["public"])
            self.assertEqual(captured[0][2], {"name": "Night Tea", "public": False, "collaborative": False, "description": "Warm tracks"})

            # Server public mismatch surfaces warning
            mismatch = client.create_playlist("PublicMismatch")
            self.assertIn("warning", mismatch)

            # Missing id raises 502
            with self.assertRaises(SpotifyApiError) as no_id:
                client.create_playlist("MissingId")
            self.assertEqual(no_id.exception.status, 502)

            # Validation guards
            for bad_kwargs in (
                {"name": "   "},
                {"name": "a" * 101},
                {"name": "ok", "description": "d" * 301},
                {"name": "ok", "public": True, "collaborative": True},
            ):
                with self.assertRaises(SpotifyApiError) as verr:
                    client.create_playlist(**bad_kwargs)
                self.assertEqual(verr.exception.status, 400)

            with self.assertRaises(SpotifyApiError):
                client.update_playlist("plNew1")

            # Cache populated, then invalidated on update_playlist
            f1 = client.get_playlist_items("plNew1")
            f2 = client.get_playlist_items("plNew1")
            self.assertFalse(f1["cached"])
            self.assertTrue(f2["cached"])
            self.assertEqual(items_fetch_count[0], 1)

            upd = client.update_playlist("spotify:playlist:plNew1", name="Night Tea v2", description="")
            self.assertTrue(upd["ok"])
            self.assertEqual(upd["updated_fields"], ["description", "name"])

            f3 = client.get_playlist_items("plNew1")
            self.assertFalse(f3["cached"])
            self.assertEqual(items_fetch_count[0], 2)

    def test_add_items_chunking_boundaries_position_offset_and_partial_failure(self) -> None:
        clock_box = [1000.0]
        uris_100 = [f"spotify:track:trk{i:03d}" for i in range(100)]
        uris_101 = [f"spotify:track:trk{i:03d}" for i in range(101)]
        uris_250 = [f"spotify:track:trk{i:03d}" for i in range(250)]

        # 1) Exact 100 and 101 boundaries with position offset & missing snapshot_id warning
        sent_bodies: List[Dict[str, Any]] = []

        def _http_ok(method: str, url: str, _h: Dict[str, str], body: Optional[bytes], _t: float):
            if method == "POST" and "/playlists/plBatch1/items" in url:
                parsed = json.loads(body.decode("utf-8")) if body else {}
                sent_bodies.append(parsed)
                # Return empty snapshot_id on first call to verify graceful warning
                if len(sent_bodies) == 1:
                    return 201, {}, json.dumps({}).encode("utf-8")
                return 201, {}, json.dumps({"snapshot_id": f"snap_{len(sent_bodies)}"}).encode("utf-8")
            return 404, {}, b"{}"

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(self._make_store(td, clock_box), http_fn=_http_ok, clock=lambda: clock_box[0])
            r100 = client.add_playlist_items("plBatch1", uris_100, position=5)
            self.assertTrue(r100["ok"])
            self.assertEqual(r100["chunks"], 1)
            self.assertEqual(r100["added_count"], 100)
            self.assertIn("warning", r100)
            self.assertEqual(sent_bodies[0]["position"], 5)

            sent_bodies.clear()
            r101 = client.add_playlist_items("plBatch1", uris_101, position=5)
            self.assertTrue(r101["ok"])
            self.assertEqual(r101["chunks"], 2)
            self.assertEqual(r101["added_count"], 101)
            self.assertEqual([b["position"] for b in sent_bodies], [5, 105])
            self.assertEqual([len(b["uris"]) for b in sent_bodies], [100, 1])

            # Input validation: empty uris / wrong URI type / negative position
            with self.assertRaises(SpotifyApiError):
                client.add_playlist_items("plBatch1", [])
            with self.assertRaises(SpotifyApiError):
                client.add_playlist_items("plBatch1", ["spotify:album:abc123"])
            with self.assertRaises(SpotifyApiError):
                client.add_playlist_items("plBatch1", ["spotify:track:abc123"], position=-1)

        # 2) 250 items where 2nd chunk fails with QUOTA_EXCEEDED -> structured partial report + cache invalidated
        add_attempts = [0]
        get_attempts = [0]

        def _http_partial(method: str, url: str, _h: Dict[str, str], body: Optional[bytes], _t: float):
            if method == "GET" and "/playlists/plPart1/items?" in url:
                get_attempts[0] += 1
                return 200, {}, json.dumps({"total": get_attempts[0], "items": []}).encode("utf-8")
            if method == "POST" and "/playlists/plPart1/items" in url:
                add_attempts[0] += 1
                if add_attempts[0] == 1:
                    return 201, {}, json.dumps({"snapshot_id": "snap_chunk_1"}).encode("utf-8")
                return (
                    429,
                    {"retry-after": "60"},
                    json.dumps({"error": {"status": 429, "message": "Quota", "reason": "QUOTA_EXCEEDED"}}).encode("utf-8"),
                )
            return 404, {}, b"{}"

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(self._make_store(td, clock_box), http_fn=_http_partial, clock=lambda: clock_box[0])
            # Prime cache before partial failure
            self.assertFalse(client.get_playlist_items("plPart1")["cached"])
            self.assertTrue(client.get_playlist_items("plPart1")["cached"])

            srv = SpotifyMCPServer(client=client)
            text, is_err = srv.call_tool("spotify_playlist_add_items", {"playlist": "plPart1", "uris": uris_250})
            self.assertTrue(is_err)
            partial = json.loads(text)
            self.assertFalse(partial["ok"])
            self.assertTrue(partial["partial"])
            self.assertEqual(partial["total_chunks"], 3)
            self.assertEqual(partial["completed_chunks"], 1)
            self.assertEqual(partial["applied_count"], 100)
            self.assertEqual(partial["failed_chunk_index"], 1)
            self.assertEqual(partial["failed_from_index"], 100)
            self.assertEqual(partial["remaining_count"], 150)
            self.assertEqual(partial["last_snapshot_id"], "snap_chunk_1")
            self.assertEqual(partial["error_code"], "QUOTA_EXCEEDED")

            # Cache MUST be invalidated in finally despite partial failure
            after = client.get_playlist_items("plPart1")
            self.assertFalse(after["cached"])
            self.assertEqual(get_attempts[0], 2)

    def test_remove_items_dedup_items_key_snapshot_chaining_and_retries(self) -> None:
        clock_box = [1000.0]
        sleeps: List[float] = []
        del_bodies: List[Dict[str, Any]] = []
        del_calls = [0]
        refresh_calls = [0]

        def _post(_u: str, _b: bytes, _h: Dict[str, str], _t: float):
            refresh_calls[0] += 1
            return 200, {}, json.dumps({"access_token": "tok_new", "expires_in": 3600}).encode("utf-8")

        def _http(method: str, url: str, hdrs: Dict[str, str], body: Optional[bytes], _t: float):
            if method == "DELETE" and "/playlists/plDel1/items" in url:
                del_calls[0] += 1
                parsed = json.loads(body.decode("utf-8")) if body else {}
                # 1st attempt: 401 -> refresh; 2nd attempt: 429 rate limit -> sleep & retry
                if del_calls[0] == 1:
                    return 401, {}, json.dumps({"error": {"status": 401, "message": "expired"}}).encode("utf-8")
                if del_calls[0] == 2:
                    self.assertEqual(hdrs["Authorization"], "Bearer tok_new")
                    return 429, {"retry-after": "1"}, json.dumps({"error": {"status": 429, "message": "slow down"}}).encode("utf-8")
                del_bodies.append(parsed)
                return 200, {}, json.dumps({"snapshot_id": f"snap_del_{len(del_bodies)}"}).encode("utf-8")
            return 404, {}, b"{}"

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(
                self._make_store(td, clock_box, post_fn=_post),
                http_fn=_http,
                clock=lambda: clock_box[0],
                sleep_fn=sleeps.append,
            )
            # 105 unique URIs + 2 duplicates = 107 inputs -> 2 chunks (100 + 5)
            base_uris = [f"spotify:track:rem{i:03d}" for i in range(105)]
            with_dups = [base_uris[0], base_uris[1]] + base_uris
            res = client.remove_playlist_items("plDel1", with_dups, snapshot_id="snap_start")
            self.assertTrue(res["ok"])
            self.assertEqual(res["removed_uri_count"], 105)
            self.assertEqual(res["deduplicated_input_count"], 2)
            self.assertEqual(res["chunks"], 2)
            self.assertEqual(res["snapshot_id"], "snap_del_2")
            self.assertIn("모든 중복 항목", res["note"])
            self.assertEqual(refresh_calls[0], 1)
            self.assertEqual(sleeps, [1.0])

            # Verify 2026-02 `items` key and snapshot_id chaining across chunks
            self.assertEqual(len(del_bodies), 2)
            self.assertIn("items", del_bodies[0])
            self.assertNotIn("tracks", del_bodies[0])
            self.assertEqual(del_bodies[0]["snapshot_id"], "snap_start")
            self.assertEqual(len(del_bodies[0]["items"]), 100)
            self.assertEqual(del_bodies[0]["items"][0], {"uri": "spotify:track:rem000"})
            self.assertEqual(del_bodies[1]["snapshot_id"], "snap_del_1")
            self.assertEqual(len(del_bodies[1]["items"]), 5)

        # Partial failure on 2nd delete chunk -> returns structured report & invalidates cache
        part_del_calls = [0]
        part_get_calls = [0]

        def _http_del_partial(method: str, url: str, _h: Dict[str, str], _b: Optional[bytes], _t: float):
            if method == "GET" and "/playlists/plDelPart1/items?" in url:
                part_get_calls[0] += 1
                return 200, {}, json.dumps({"total": part_get_calls[0], "items": []}).encode("utf-8")
            if method == "DELETE" and "/playlists/plDelPart1/items" in url:
                part_del_calls[0] += 1
                if part_del_calls[0] == 1:
                    return 200, {}, json.dumps({"snapshot_id": "snap_del_ok_1"}).encode("utf-8")
                return 500, {}, json.dumps({"error": {"status": 500, "message": "server boom"}}).encode("utf-8")
            return 404, {}, b"{}"

        with tempfile.TemporaryDirectory() as td:
            client = SpotifyClient(self._make_store(td, clock_box), http_fn=_http_del_partial, clock=lambda: clock_box[0])
            self.assertFalse(client.get_playlist_items("plDelPart1")["cached"])
            self.assertTrue(client.get_playlist_items("plDelPart1")["cached"])
            uris_250 = [f"spotify:track:delp{i:03d}" for i in range(250)]
            part_res = client.remove_playlist_items("plDelPart1", uris_250)
            self.assertFalse(part_res["ok"])
            self.assertTrue(part_res["partial"])
            self.assertEqual(part_res["completed_chunks"], 1)
            self.assertEqual(part_res["applied_count"], 100)
            self.assertEqual(part_res["failed_chunk_index"], 1)
            self.assertEqual(part_res["last_snapshot_id"], "snap_del_ok_1")
            self.assertFalse(client.get_playlist_items("plDelPart1")["cached"])
            self.assertEqual(part_get_calls[0], 2)

    def test_scope_drift_preflight_403_guidance_and_no_config_mutation(self) -> None:
        from addons.spotify.addon import SpotifyAddon
        from loci.addons import safe_utility_status

        clock_box = [1000.0]
        legacy_3 = (
            "user-read-playback-state",
            "user-modify-playback-state",
            "playlist-read-private",
        )

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.local.json"
            tok_path = Path(td) / "tokens.local.json"
            original_cfg = json.dumps(
                {
                    "client_id": "cid_legacy_123",
                    "redirect_uri": DEFAULT_REDIRECT_URI,
                    "scopes": list(legacy_3),
                    "market": "KR",
                },
                indent=2,
            )
            cfg_path.write_text(original_cfg, encoding="utf-8")
            tok_path.write_text(
                json.dumps(
                    {
                        "client_id": "cid_legacy_123",
                        "access_token": "tok_leg",
                        "refresh_token": "rt_leg",
                        "scope": " ".join(legacy_3),
                        "expires_at": clock_box[0] + 3600.0,
                        "authorized_at": clock_box[0],
                    }
                ),
                encoding="utf-8",
            )

            # 1) utility_status surfaces scope drift warning and NEVER mutates config.local.json
            addon = SpotifyAddon(config_path=cfg_path, tokens_path=tok_path)
            st = safe_utility_status(addon)
            assert st is not None
            self.assertIn("playlist-modify-private", st["warning"])
            self.assertIn("--show-dialog", st["warning"])
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), original_cfg)

            # 2) Preflight blocks write immediately when token scope records only legacy 3 scopes
            http_called = [0]

            def _http_403(_m: str, _u: str, _h: Dict[str, str], _b: Optional[bytes], _t: float):
                http_called[0] += 1
                return 403, {}, json.dumps({"error": {"status": 403, "message": "Insufficient client scope"}}).encode("utf-8")

            cfg_loaded = load_spotify_config(config_path=cfg_path, tokens_path=tok_path, env={})
            client_leg = SpotifyClient(SpotifyTokenStore(cfg_loaded, clock=lambda: clock_box[0]), http_fn=_http_403, clock=lambda: clock_box[0])
            with self.assertRaises(SpotifyApiError) as pre_err:
                client_leg.create_playlist("Blocked Private")
            self.assertEqual(pre_err.exception.status, 403)
            self.assertEqual(pre_err.exception.reason, "INSUFFICIENT_SCOPE")
            self.assertIn("--show-dialog", str(pre_err.exception))
            self.assertIn("config.local.json", str(pre_err.exception))
            self.assertEqual(http_called[0], 0)

            # 3) Single modify scope (private only): private create & add_items pass preflight; public create blocked
            store_priv = self._make_store(
                td,
                clock_box,
                config_scopes=legacy_3 + ("playlist-modify-private",),
                token_scope=" ".join(legacy_3 + ("playlist-modify-private",)),
            )
            client_priv = SpotifyClient(store_priv, http_fn=_http_403, clock=lambda: clock_box[0])
            with self.assertRaises(SpotifyApiError) as pub_block:
                client_priv.create_playlist("Public Attempt", public=True)
            self.assertEqual(pub_block.exception.reason, "INSUFFICIENT_SCOPE")
            self.assertEqual(http_called[0], 0)

            # add_items passes preflight with single modify scope and hits server 403 with clear guidance
            with self.assertRaises(SpotifyApiError) as srv_403:
                client_priv.add_playlist_items("plPub1", ["spotify:track:t1"])
            self.assertEqual(http_called[0], 1)
            self.assertEqual(srv_403.exception.status, 403)
            self.assertIn("playlist-modify-public", str(srv_403.exception))
            self.assertIn("--show-dialog", str(srv_403.exception))

            # 4) Token with NO scope field skips preflight (no false block) and delegates to server 403
            store_unrecorded = self._make_store(
                td,
                clock_box,
                config_scopes=legacy_3,
                token_scope=None,
            )
            client_unrec = SpotifyClient(store_unrecorded, http_fn=_http_403, clock=lambda: clock_box[0])
            with self.assertRaises(SpotifyApiError) as unrec_403:
                client_unrec.create_playlist("Unknown Scope Token")
            self.assertEqual(http_called[0], 2)
            self.assertEqual(unrec_403.exception.status, 403)
            self.assertIn("playlist-modify-private", str(unrec_403.exception))
            self.assertIn("--show-dialog", str(unrec_403.exception))


if __name__ == "__main__":
    unittest.main()
