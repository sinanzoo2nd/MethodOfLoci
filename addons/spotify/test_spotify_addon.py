"""Offline unit tests for the private Spotify addon (auth, client, MCP server, addon discovery)."""

from __future__ import annotations

import json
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
    SpotifyAuthError,
    SpotifyConfig,
    SpotifyTokenStore,
    build_authorize_url,
    generate_pkce_pair,
    load_spotify_config,
    validate_redirect_uri,
)
from addons.spotify.client import SpotifyApiError, SpotifyClient
from addons.spotify.mcp_server import SpotifyMCPServer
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
            self.assertEqual(
                cfg.scopes,
                ("user-read-playback-state", "user-modify-playback-state", "playlist-read-private"),
            )


class TestSpotifyClientAndMcp(unittest.TestCase):
    def _make_store(self, td: str, clock_box: List[float], post_fn=None) -> SpotifyTokenStore:
        cfg = SpotifyConfig(
            client_id="cid123",
            market="KR",
            config_path=Path(td) / "config.local.json",
            tokens_path=Path(td) / "tokens.local.json",
        )
        store = SpotifyTokenStore(cfg, post_fn=post_fn, clock=lambda: clock_box[0])
        store.save(
            {
                "client_id": "cid123",
                "access_token": "tok_a",
                "refresh_token": "rt_a",
                "expires_at": clock_box[0] + 3600.0,
                "authorized_at": clock_box[0],
            }
        )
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


if __name__ == "__main__":
    unittest.main()
