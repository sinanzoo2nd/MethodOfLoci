"""Zero-dependency JSON-RPC 2.0 stdio MCP server for the private Spotify addon.

Supports both newline-delimited JSON and Content-Length framed stdio messages,
matching `adapters/mcp_server.py`. Strictly avoids storing or logging tokens.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from addons.spotify.auth import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_TOKENS_PATH,
    SpotifyAuthError,
    SpotifyTokenStore,
    load_spotify_config,
)
from addons.spotify.client import SpotifyApiError, SpotifyClient
from loci.registry import DEFAULT_PERSONAS_DIR, PersonaStore

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

SPOTIFY_MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "spotify_search",
        "description": "Search Spotify catalog (Personal Tier max limit=10, 60s in-memory cache). Returns URIs and metadata.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords (track, artist, album, playlist)"},
                "type": {"type": "string", "description": "Comma-separated: track,album,artist,playlist (default: track)"},
                "limit": {"type": "integer", "description": "1 to 10 (default: 5)"},
                "market": {"type": "string", "description": "Optional ISO 3166-1 alpha-2 country code (e.g. KR)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "spotify_play",
        "description": "Start/resume Spotify playback (requires Spotify Premium). Pass query for one-step search-and-play, or uri for direct playback, or omit both to resume.",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query to find and immediately play the top result"},
                "type": {"type": "string", "enum": ["track", "album", "artist", "playlist"], "description": "Item type when using query (default: track)"},
                "uri": {"type": "string", "description": "Direct Spotify URI (spotify:track:..., spotify:album:..., spotify:playlist:...)"},
                "device_id": {"type": "string", "description": "Optional target Spotify Connect device ID"},
                "position_ms": {"type": "integer", "description": "Optional start offset in milliseconds"},
            },
        },
    },
    {
        "name": "spotify_pause",
        "description": "Pause active Spotify playback (requires Spotify Premium).",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {"device_id": {"type": "string"}},
        },
    },
    {
        "name": "spotify_next",
        "description": "Skip to the next track (requires Spotify Premium).",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {"device_id": {"type": "string"}},
        },
    },
    {
        "name": "spotify_previous",
        "description": "Skip to the previous track (requires Spotify Premium).",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {"device_id": {"type": "string"}},
        },
    },
    {
        "name": "spotify_seek",
        "description": "Seek current track to position_ms (requires Spotify Premium).",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "position_ms": {"type": "integer"},
                "device_id": {"type": "string"},
            },
            "required": ["position_ms"],
        },
    },
    {
        "name": "spotify_volume",
        "description": "Set playback volume percent 0-100 (requires Spotify Premium).",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "volume_percent": {"type": "integer"},
                "device_id": {"type": "string"},
            },
            "required": ["volume_percent"],
        },
    },
    {
        "name": "spotify_playback_mode",
        "description": "Toggle shuffle and/or repeat mode (requires Spotify Premium).",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "shuffle": {"type": "boolean"},
                "repeat": {"type": "string", "enum": ["track", "context", "off"]},
                "device_id": {"type": "string"},
            },
        },
    },
    {
        "name": "spotify_now_playing",
        "description": "Get current Spotify playback state, track, progress, device, and volume.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "spotify_devices",
        "description": "List available Spotify Connect devices, or transfer playback to transfer_to_device_id.",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "transfer_to_device_id": {"type": "string", "description": "Optional device ID to transfer playback to"},
                "play": {"type": "boolean", "description": "Start playback immediately when transferring (default: true)"},
            },
        },
    },
    {
        "name": "spotify_queue",
        "description": "Inspect the playback queue, or add a track/episode URI to the queue (add requires Spotify Premium).",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "add_uri": {"type": "string", "description": "Optional spotify:track:... or spotify:episode:... URI to queue"},
                "device_id": {"type": "string"},
            },
        },
    },
    {
        "name": "spotify_playlists",
        "description": "List the current user's owned/followed playlists (requires playlist-read-private scope).",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "1 to 50 (default: 20)"},
                "offset": {"type": "integer", "description": "Start index (default: 0)"},
            },
        },
    },
    {
        "name": "spotify_playlist_items",
        "description": "Read tracks/episodes inside a user-owned playlist (requires playlist-read-private scope; 60s in-memory cache). Spotify editorial playlists return 404.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "playlist": {"type": "string", "description": "Playlist ID, spotify:playlist:... URI, or open.spotify.com/playlist/... URL"},
                "limit": {"type": "integer", "description": "1 to 100 (default: 50)"},
                "offset": {"type": "integer", "description": "Start index (default: 0)"},
                "market": {"type": "string", "description": "Optional ISO 3166-1 alpha-2 country code (e.g. KR)"},
            },
            "required": ["playlist"],
        },
    },
    {
        "name": "spotify_playlist_create",
        "description": "Create a new playlist for the current user via POST /me/playlists. Defaults to public=false (requires playlist-modify-private or playlist-modify-public scope).",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Playlist name (required, max 100 chars)"},
                "public": {"type": "boolean", "description": "Public visibility (default: false for safety)"},
                "collaborative": {"type": "boolean", "description": "Collaborative playlist flag (default: false; requires public=false)"},
                "description": {"type": "string", "description": "Optional playlist description (max 300 chars)"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "spotify_playlist_update",
        "description": "Update a user-owned playlist's name, visibility, collaborative flag, or description via PUT /playlists/{id}. Automatically invalidates cached items.",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "playlist": {"type": "string", "description": "Playlist ID, spotify:playlist:... URI, or open.spotify.com/playlist/... URL"},
                "name": {"type": "string", "description": "New playlist name (max 100 chars)"},
                "public": {"type": "boolean", "description": "New public/private visibility"},
                "collaborative": {"type": "boolean", "description": "New collaborative flag (requires public=false)"},
                "description": {"type": "string", "description": "New playlist description (max 300 chars)"},
            },
            "required": ["playlist"],
        },
    },
    {
        "name": "spotify_playlist_add_items",
        "description": "Add track/episode URIs to a user-owned playlist via POST /playlists/{id}/items. Automatically chunks requests over 100 URIs with position offset tracking and invalidates cached items.",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "playlist": {"type": "string", "description": "Playlist ID, spotify:playlist:... URI, or open.spotify.com/playlist/... URL"},
                "uris": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Non-empty list of spotify:track:... or spotify:episode:... URIs",
                },
                "position": {"type": "integer", "description": "Optional zero-based insert position (auto-offset across 100-item chunks)"},
            },
            "required": ["playlist", "uris"],
        },
    },
    {
        "name": "spotify_playlist_remove_items",
        "description": "Remove track/episode URIs from a user-owned playlist via DELETE /playlists/{id}/items. Removes ALL occurrences of each matching URI in the playlist (single-position deletion is not supported). Automatically deduplicates inputs, chunks over 100 URIs with snapshot_id chaining, and invalidates cached items.",
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "playlist": {"type": "string", "description": "Playlist ID, spotify:playlist:... URI, or open.spotify.com/playlist/... URL"},
                "uris": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Non-empty list of spotify:track:... or spotify:episode:... URIs to remove (all matching occurrences removed)",
                },
                "snapshot_id": {"type": "string", "description": "Optional playlist snapshot_id for optimistic concurrency"},
            },
            "required": ["playlist", "uris"],
        },
    },
]


def _format_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


class SpotifyMCPServer:
    """Session-scoped stdio MCP handler wrapping SpotifyClient."""

    def __init__(
        self,
        *,
        config_path: Path | str = DEFAULT_CONFIG_PATH,
        tokens_path: Path | str = DEFAULT_TOKENS_PATH,
        personas_dir: Optional[Path | str] = None,
        check_enabled: Optional[bool] = None,
        client: Optional[SpotifyClient] = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.tokens_path = Path(tokens_path)
        self._personas_dir = Path(personas_dir) if personas_dir is not None else DEFAULT_PERSONAS_DIR
        self._check_enabled = (client is None) if check_enabled is None else bool(check_enabled)
        self._injected_client = client
        self._cached_client: Optional[SpotifyClient] = None

    def _is_enabled(self) -> bool:
        if not self._check_enabled:
            return True
        cfg_file = self._personas_dir / "config.json"
        if not cfg_file.is_file():
            return True
        try:
            return PersonaStore(self._personas_dir).is_addon_enabled("spotify")
        except Exception:
            return True

    def _get_client(self) -> SpotifyClient:
        if self._injected_client is not None:
            return self._injected_client
        cfg = load_spotify_config(config_path=self.config_path, tokens_path=self.tokens_path)
        if not cfg.configured:
            raise SpotifyAuthError(
                f"Spotify 애드온이 아직 설정되지 않았습니다. {cfg.config_path}에 client_id를 입력하고 "
                f"`py -3 addons/spotify/auth.py`로 로그인하십시오.",
                code="not_configured",
            )
        if self._cached_client is None or self._cached_client.tokens.config != cfg:
            self._cached_client = SpotifyClient(SpotifyTokenStore(cfg))
        return self._cached_client

    def call_tool(self, name: str, args: Dict[str, Any]) -> Tuple[str, bool]:
        args = args or {}
        if not self._is_enabled():
            return (
                "Spotify 애드온이 비활성화되어 있습니다. Persona Studio `03 애드온` 탭 또는 "
                "`py -3 adapters/cli.py persona addon-enable spotify`로 다시 켜십시오.",
                True,
            )
        try:
            client = self._get_client()

            if name == "spotify_search":
                res = client.search(
                    str(args.get("query") or ""),
                    types=str(args.get("type") or "track"),
                    limit=int(args.get("limit") or 5),
                    market=args.get("market"),
                )
                return _format_json(res), False

            if name == "spotify_play":
                query = str(args.get("query") or "").strip()
                uri = str(args.get("uri") or "").strip()
                device_id = args.get("device_id")
                pos = int(args["position_ms"]) if args.get("position_ms") is not None else None
                if query:
                    res = client.play_query(
                        query,
                        item_type=str(args.get("type") or "track"),
                        device_id=device_id,
                        position_ms=pos,
                    )
                else:
                    res = client.play(uri=uri or None, device_id=device_id, position_ms=pos)
                return _format_json(res), False

            if name == "spotify_pause":
                return _format_json(client.pause(device_id=args.get("device_id"))), False

            if name == "spotify_next":
                return _format_json(client.next_track(device_id=args.get("device_id"))), False

            if name == "spotify_previous":
                return _format_json(client.previous_track(device_id=args.get("device_id"))), False

            if name == "spotify_seek":
                return _format_json(client.seek(int(args["position_ms"]), device_id=args.get("device_id"))), False

            if name == "spotify_volume":
                return _format_json(client.set_volume(int(args["volume_percent"]), device_id=args.get("device_id"))), False

            if name == "spotify_playback_mode":
                out: Dict[str, Any] = {}
                did = args.get("device_id")
                if args.get("shuffle") is not None:
                    out["shuffle"] = client.set_shuffle(bool(args["shuffle"]), device_id=did)
                if args.get("repeat") is not None:
                    out["repeat"] = client.set_repeat(str(args["repeat"]), device_id=did)
                if not out:
                    return "shuffle 또는 repeat 중 하나 이상을 지정하십시오.", True
                return _format_json(out), False

            if name == "spotify_now_playing":
                state = client.get_playback_state()
                if state is None:
                    return "현재 활성화된 Spotify 재생 세션이 없습니다.", False
                return _format_json(state), False

            if name == "spotify_devices":
                transfer_id = str(args.get("transfer_to_device_id") or "").strip()
                if transfer_id:
                    play_flag = True if args.get("play") is None else bool(args["play"])
                    return _format_json(client.transfer_playback(transfer_id, play=play_flag)), False
                return _format_json({"devices": client.get_devices()}), False

            if name == "spotify_queue":
                add_uri = str(args.get("add_uri") or "").strip()
                if add_uri:
                    return _format_json(client.add_to_queue(add_uri, device_id=args.get("device_id"))), False
                return _format_json(client.get_queue()), False

            if name == "spotify_playlists":
                return _format_json(
                    client.get_my_playlists(
                        limit=int(args.get("limit") or 20),
                        offset=int(args.get("offset") or 0),
                    )
                ), False

            if name == "spotify_playlist_items":
                return _format_json(
                    client.get_playlist_items(
                        str(args.get("playlist") or ""),
                        limit=int(args.get("limit") or 50),
                        offset=int(args.get("offset") or 0),
                        market=args.get("market"),
                    )
                ), False

            if name == "spotify_playlist_create":
                res = client.create_playlist(
                    str(args.get("name") or ""),
                    public=False if args.get("public") is None else bool(args["public"]),
                    collaborative=False if args.get("collaborative") is None else bool(args["collaborative"]),
                    description=str(args.get("description") or ""),
                )
                return _format_json(res), not bool(res.get("ok", True))

            if name == "spotify_playlist_update":
                res = client.update_playlist(
                    str(args.get("playlist") or ""),
                    name=args.get("name"),
                    public=None if args.get("public") is None else bool(args["public"]),
                    collaborative=None if args.get("collaborative") is None else bool(args["collaborative"]),
                    description=args.get("description"),
                )
                return _format_json(res), not bool(res.get("ok", True))

            if name == "spotify_playlist_add_items":
                pos = int(args["position"]) if args.get("position") is not None else None
                res = client.add_playlist_items(
                    str(args.get("playlist") or ""),
                    args.get("uris"),  # type: ignore[arg-type]
                    position=pos,
                )
                return _format_json(res), not bool(res.get("ok", True))

            if name == "spotify_playlist_remove_items":
                res = client.remove_playlist_items(
                    str(args.get("playlist") or ""),
                    args.get("uris"),  # type: ignore[arg-type]
                    snapshot_id=args.get("snapshot_id"),
                )
                return _format_json(res), not bool(res.get("ok", True))

            return f"Unknown tool: {name}", True
        except (SpotifyAuthError, SpotifyApiError) as exc:
            return str(exc), True
        except Exception as exc:
            return f"Error in {name}: {exc}", True

    def handle_request(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if req_id is None:
            return None

        if method == "initialize":
            req_ver = str(params.get("protocolVersion") or SUPPORTED_PROTOCOLS[0])
            ver = req_ver if req_ver in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": ver,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "loci-spotify-addon", "version": "0.2.0"},
                    "instructions": (
                        "Private Spotify Web API (Personal Tier) controller. Playback control requires Spotify Premium. "
                        "Use spotify_play with query for one-step search-and-play, spotify_devices if no active device exists, "
                        "and spotify_playlist_* tools to read or modify user-owned playlists (playlist creation defaults to public=false)."
                    ),
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": SPOTIFY_MCP_TOOLS}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            text, is_error = self.call_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": is_error,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _read_message(stdin_buf) -> Tuple[Optional[Dict[str, Any]], str]:
    while True:
        raw_line = stdin_buf.readline()
        if not raw_line:
            return None, "ndjson"
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stdin_buf.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stdin_buf.read(length)
            if not body:
                return None, "content-length"
            return json.loads(body.decode("utf-8")), "content-length"
        return json.loads(stripped.decode("utf-8")), "ndjson"


def _write_message(stdout_buf, payload: Dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "content-length":
        stdout_buf.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
    else:
        stdout_buf.write(encoded + b"\n")
    stdout_buf.flush()


def serve_stdio(
    *,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    tokens_path: Path | str = DEFAULT_TOKENS_PATH,
) -> None:
    server = SpotifyMCPServer(config_path=config_path, tokens_path=tokens_path)
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_message(stdin_buf)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"[spotify_mcp] JSON decode error: {exc}\n")
            sys.stderr.flush()
            continue
        if msg is None:
            break
        reply = server.handle_request(msg)
        if reply is not None:
            _write_message(stdout_buf, reply, framing)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Private Spotify stdio MCP server")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--tokens", default=str(DEFAULT_TOKENS_PATH))
    args = parser.parse_args(argv)
    serve_stdio(config_path=args.config, tokens_path=args.tokens)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
