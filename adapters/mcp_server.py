"""Zero-dependency JSON-RPC 2.0 stdio MCP server for Method of Loci.

Designed specifically for low-token tiers (e.g., PRO):
- Exposes only 8 compact tools to minimize system-prompt schema overhead.
- Supports both standard MCP newline-delimited JSON and Content-Length framed stdio.
- Uses pure Python stdlib; shares palace.db safely across apps via SQLite WAL.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import CANONICAL_MOODS, DEFAULT_DB_PATH, DEFAULT_WAKEUP_MAX_CHARS, MemoryPalace, PersonaMoodStore
from loci.palace import DEFAULT_SOURCE_APP
from loci.prompt_privacy import (
    IdentityVerificationError,
    PrivacyAuditLogger,
    PrivacyViolationError,
    validate_caller_scope,
    verify_locked_persona_env,
)

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

_VERSION_SUFFIX_RE = re.compile(
    r"(?:[\s/@_-]+v?\d+(?:\.\d+){1,3}(?:-[0-9a-zA-Z.-]+)?|[\s/@]+v\d+)$",
    re.IGNORECASE,
)
_NON_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")

GENERIC_MCP_CLIENT_NAMES = frozenset(
    {
        "",
        "unknown",
        "default",
        "client",
        "mcp",
        "mcp-client",
        "mcp-python",
        "mcp-sdk",
        "python-sdk",
        "typescript-sdk",
        "node-sdk",
        "fastmcp",
        "modelcontextprotocol",
        "sdk",
    }
)

_MCP_CLIENT_ALIAS_RULES: Tuple[Tuple[str, str], ...] = (
    ("antigravity", "antigravity"),
    ("google-antigravity", "antigravity"),
    ("agy", "antigravity"),
    ("claude-code", "claude-code"),
    ("claude-desktop", "claude-desktop"),
    ("claude-ai", "claude-desktop"),
    ("claude", "claude-desktop"),
    ("cursor", "cursor"),
    ("openai-codex", "codex"),
    ("codex", "codex"),
    ("windsurf", "windsurf"),
    ("cline", "cline"),
    ("pocketrisu", "risuai"),
    ("risuai", "risuai"),
    ("risu", "risuai"),
    ("dune-ai", "dune_ai"),
    ("dune_ai", "dune_ai"),
)


def normalize_mcp_source_app(raw_name: Any) -> str:
    """Normalizes an MCP clientInfo.name or operator source_app identifier.

    Strips version suffixes, lowercases, maps known host aliases to canonical IDs,
    and rejects generic SDK names (returning empty string so caller falls back).
    """
    text = str(raw_name or "").strip()
    if not text:
        return ""
    cleaned = text
    for _ in range(3):
        stripped = _VERSION_SUFFIX_RE.sub("", cleaned).strip()
        if stripped == cleaned:
            break
        cleaned = stripped
    slug = _NON_SLUG_RE.sub("-", cleaned.lower())
    slug = _MULTI_DASH_RE.sub("-", slug).strip("-_")
    if not slug or slug in GENERIC_MCP_CLIENT_NAMES:
        return ""
    for prefix, canonical in _MCP_CLIENT_ALIAS_RULES:
        if slug == prefix or slug.startswith(prefix + "-") or slug.startswith(prefix + "_"):
            return canonical
    return slug[:48]

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "loci_wakeup",
        "description": "Load compact L0 identity, L1 anchor titles, recent shared lounge, and room map (~350 tokens).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "persona": {"type": "string", "description": "Active persona id/alias (omit to use default_persona)"},
                "max_chars": {
                    "type": "integer",
                    "description": f"Character budget cap (default: {DEFAULT_WAKEUP_MAX_CHARS})",
                },
            },
        },
    },
    {
        "name": "loci_recall",
        "description": "Search memories (L2 room list or L3 hybrid Korean/English query) strictly within shared + active persona scopes.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords; omit to list a wing/room"},
                "persona": {"type": "string", "description": "Active persona id/alias (omit to use default_persona)"},
                "wing": {"type": "string", "description": "Optional wing filter (e.g., master, coding, projects, lounge)"},
                "room": {"type": "string", "description": "Optional room filter"},
                "scope_mode": {"type": "string", "enum": ["default", "private", "shared"]},
                "limit": {"type": "integer", "description": "Max items (default: 5)"},
            },
        },
    },
    {
        "name": "loci_get",
        "description": "Read the complete uncompressed body and links of a single drawer by numeric ID.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "Drawer ID"},
                "persona": {"type": "string", "description": "Active persona id/alias (omit to use default_persona)"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "loci_remember",
        "description": "Save a concise distilled memory to shared scope, persona-private scope, or shared lounge.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short 1-line summary (shown in L1/L2)"},
                "body": {"type": "string", "description": "Compact details (zlib-compressed on disk)"},
                "persona": {"type": "string", "description": "Active persona id/alias (omit to use default_persona)"},
                "scope": {"type": "string", "description": "'shared' for common facts/lounge, or omit for persona-private"},
                "wing": {"type": "string", "description": "Domain wing (master, coding, projects, lounge, private)"},
                "room": {"type": "string", "description": "Topic room or lounge channel"},
                "hall": {"type": "string", "enum": ["fact", "preference", "decision", "episode", "chat", "emotion", "rule"]},
                "author": {"type": "string", "description": "Speaker/author (user, assistant, persona id)"},
                "tags": {"type": "string", "description": "Comma-separated keywords"},
                "importance": {
                    "type": "integer",
                    "description": "1-5 L1 priority (default 3; 4-5 surface in wakeup — shared: active rules/core anchors only, use 2-3 for completed milestones; private: self-judged)",
                },
                "pinned": {
                    "type": "boolean",
                    "description": "Pin in L1 wakeup (recommended <=3 shared, <=3 private)",
                },
            },
            "required": ["title"],
        },
    },
    {
        "name": "loci_supersede",
        "description": "Replace an outdated drawer with an updated fact while preserving temporal history.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "old_id": {"type": "integer", "description": "ID of drawer to expire"},
                "title": {"type": "string", "description": "Updated title (optional)"},
                "body": {"type": "string", "description": "Updated fact content"},
                "persona": {"type": "string", "description": "Active persona id/alias (omit to use default_persona)"},
                "tags": {"type": "string", "description": "Updated tags (optional)"},
                "importance": {"type": "integer", "description": "Updated L1 priority 1-5 (optional)"},
                "pinned": {"type": "boolean", "description": "Updated L1 pin flag (optional)"},
            },
            "required": ["old_id", "body"],
        },
    },
    {
        "name": "loci_reprioritize",
        "description": (
            "Non-destructively adjust L1 wakeup priority (importance/pinned) of an active drawer without altering body or timestamps. "
            "Private drawers: fully self-managed. Shared drawers: always require reason; changing pinned or importance=5 also requires confirm_shared=true after persona consensus (or owner emergency approval)."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "Active drawer ID"},
                "importance": {
                    "type": "integer",
                    "description": "New L1 priority 1-5 (optional; 4-5 surface in wakeup, 2-3 library)",
                },
                "pinned": {"type": "boolean", "description": "Pin/unpin in L1 wakeup (optional)"},
                "reason": {
                    "type": "string",
                    "description": "Brief reason (required for shared drawers; optional for private)",
                },
                "confirm_shared": {
                    "type": "boolean",
                    "description": "Set true after persona consensus (or owner emergency approval) when changing pinned or importance=5 shared drawers",
                },
                "persona": {"type": "string", "description": "Active persona id/alias (omit to use default_persona)"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "loci_identity",
        "description": "Read or update L0 compact identity summary for shared profile or a persona.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "description": "'shared' or persona id/alias"},
                "summary": {"type": "string", "description": "New compact L0 summary; omit to read current"},
            },
            "required": ["scope"],
        },
    },
    {
        "name": "loci_mood",
        "description": "Update live Persona Stage expression/pose for the active persona during emotionally expressive turns.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "mood": {
                    "type": "string",
                    "description": (
                        "Live expression id (default resets to neutral). Canonical: "
                        + ", ".join(CANONICAL_MOODS)
                        + "; also accepts any custom expression id declared in the active persona's puppet.json."
                    ),
                },
                "pose": {
                    "type": "string",
                    "description": (
                        "Optional body pose override (omit/auto to follow expression). Canonical: "
                        "auto, default, arms_crossed, hands_on_hips, thinking; also accepts any custom pose id "
                        "declared in the active persona's puppet.json."
                    ),
                },
                "ttl": {
                    "type": "integer",
                    "description": "Seconds to hold expression before returning to neutral (default: 120)",
                },
                "persona": {"type": "string", "description": "Active persona id/alias (omit to use default_persona)"},
            },
            "required": ["mood"],
        },
    },
]


def _parse_optional_bool(val: Any, *, field_name: str = "pinned") -> Optional[bool]:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"{field_name} must be a boolean")


def _parse_optional_int(val: Any, *, field_name: str = "importance") -> Optional[int]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"{field_name} must be an integer")
    return int(val)


def _format_recall_compact(rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return "(no matching memories)"
    lines: List[str] = []
    for r in rows:
        sc = "S" if r["scope"] == "shared" else "P"
        pin = "*" if r.get("pinned") else ""
        head = f"#{r['id']}[{sc}{pin}|{r['wing']}/{r['room']}|{r['hall']}|imp={r['importance']}|by={r['author']}] {r['title']}"
        if r.get("tags"):
            head += f" ({r['tags']})"
        lines.append(head)
        if r.get("body"):
            lines.append(f"  {r['body']}")
    return "\n".join(lines)


class LociMCPServer:
    """Session-scoped MCP handler backed by a single WAL SQLite MemoryPalace."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        default_persona: Optional[str] = None,
        personas_dir: Optional[Path | str] = None,
        source_app: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.db_path = str(db_path)
        self.default_persona = default_persona
        self.palace = MemoryPalace(db_path=self.db_path, personas_dir=personas_dir)
        self.moods = PersonaMoodStore(
            Path(self.db_path).parent / "persona_mood.json",
            personas_dir=personas_dir or getattr(self.palace.registry, "personas_dir", None),
        )
        env_map = env if env is not None else os.environ
        self._env_map: Dict[str, str] = {str(k): str(v) for k, v in env_map.items()}
        self._locked_persona: Optional[str] = verify_locked_persona_env(self._env_map)
        self._privacy_audit = PrivacyAuditLogger(Path(self.db_path).parent / "privacy_audit.jsonl")
        self._cli_source_app: str = normalize_mcp_source_app(source_app)
        self._env_source_app: str = normalize_mcp_source_app(self._env_map.get("LOCI_SOURCE_APP", ""))
        self._session_ctx: Dict[str, str] = {
            "client_source_app": "",
            "raw_client_name": "",
        }
        self._refresh_session_source_app(self._session_ctx)

    def _refresh_session_source_app(self, session_ctx: Dict[str, str]) -> Tuple[str, str]:
        if self._cli_source_app:
            src, via = self._cli_source_app, "cli"
        elif self._env_source_app:
            src, via = self._env_source_app, "env"
        elif session_ctx.get("client_source_app"):
            src, via = session_ctx["client_source_app"], "client_info"
        else:
            src, via = DEFAULT_SOURCE_APP, "default"
        session_ctx["effective_source_app"] = src
        session_ctx["source_app_via"] = via
        return src, via

    @property
    def effective_source_app(self) -> str:
        src, _via = self._refresh_session_source_app(self._session_ctx)
        return src

    @property
    def source_app_via(self) -> str:
        _src, via = self._refresh_session_source_app(self._session_ctx)
        return via

    def resolve_effective_source_app(self, session_ctx: Optional[Dict[str, str]] = None) -> Tuple[str, str]:
        ctx = session_ctx if session_ctx is not None else self._session_ctx
        return self._refresh_session_source_app(ctx)

    def close(self) -> None:
        self.palace.close()

    def call_tool(
        self,
        name: str,
        args: Dict[str, Any],
        *,
        session_ctx: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, bool]:
        args = args or {}
        raw_requested = args.get("persona")
        if self._locked_persona:
            try:
                persona = validate_caller_scope(
                    raw_requested,
                    bound_persona=self._locked_persona,
                    resolve_fn=self.palace.registry.resolve_persona_id,
                )
            except PrivacyViolationError as exc:
                self._privacy_audit.record(
                    caller_persona=self._locked_persona,
                    tool_name=f"mcp:{name}",
                    grade="tier1_mcp",
                    decision="deny",
                    rule="mcp_caller_persona_mismatch",
                    target_hint=str(raw_requested or "")[:64],
                )
                return str(exc), True
        else:
            persona = raw_requested or self.default_persona or self.palace.registry.default_persona
        active_source_app, _via = self.resolve_effective_source_app(session_ctx)

        try:
            if name == "loci_wakeup":
                res = self.palace.wakeup(
                    persona=persona,
                    max_chars=int(args.get("max_chars") or DEFAULT_WAKEUP_MAX_CHARS),
                )
                return res["text"], False

            if name == "loci_recall":
                rows = self.palace.recall(
                    persona=persona,
                    query=str(args.get("query") or ""),
                    wing=args.get("wing"),
                    room=args.get("room"),
                    scope_mode=str(args.get("scope_mode") or "default"),
                    limit=int(args.get("limit") or 5),
                )
                return _format_recall_compact(rows), False

            if name == "loci_get":
                drawer_id = int(args["id"])
                row = self.palace.get_drawer(drawer_id, persona=persona)
                if not row:
                    return f"Drawer #{drawer_id} not found or access denied for persona={persona}.", True
                text = (
                    f"#{row['id']} [{row['scope']}|{row['wing']}/{row['room']}|{row['hall']}|imp={row['importance']}|by={row['author']}|app={row['source_app']}]\n"
                    f"TITLE: {row['title']}\n"
                    f"TAGS: {row['tags']}\n"
                    f"BODY:\n{row['body']}"
                )
                if row.get("relations"):
                    rels = ", ".join(f"{x['from_id']}-{x['rel_type']}->{x['to_id']}" for x in row["relations"])
                    text += f"\nRELATIONS: {rels}"
                return text, False

            if name == "loci_remember":
                wing = str(args.get("wing") or "general")
                room = str(args.get("room") or "notes")
                scope = args.get("scope")
                if wing == "lounge" and not scope:
                    scope = "shared"
                res = self.palace.remember(
                    persona=persona,
                    scope=scope,
                    wing=wing,
                    room=room,
                    hall=str(args.get("hall") or ("chat" if wing == "lounge" else "fact")),
                    author=args.get("author"),
                    source_app=active_source_app,
                    title=str(args["title"]),
                    body=str(args.get("body") or ""),
                    tags=args.get("tags") or "",
                    importance=_parse_optional_int(args.get("importance"), field_name="importance") or 3,
                    pinned=bool(_parse_optional_bool(args.get("pinned"), field_name="pinned") or False),
                )
                return (
                    f"{res['action']} #{res['id']} [{res['scope']}|{res['wing']}/{res['room']}] {res['title']}",
                    False,
                )

            if name == "loci_supersede":
                res = self.palace.supersede(
                    old_id=int(args["old_id"]),
                    persona=persona,
                    title=args.get("title"),
                    body=str(args.get("body") or ""),
                    tags=args.get("tags"),
                    importance=_parse_optional_int(args.get("importance"), field_name="importance"),
                    pinned=_parse_optional_bool(args.get("pinned"), field_name="pinned"),
                    source_app=active_source_app,
                )
                return (
                    f"superseded #{res['old_id']} -> #{res['new_id']} [{res['scope']}|{res['wing']}/{res['room']}] {res['title']}",
                    False,
                )

            if name == "loci_reprioritize":
                res = self.palace.reprioritize_drawer(
                    int(args["id"]),
                    persona=persona,
                    importance=_parse_optional_int(args.get("importance"), field_name="importance"),
                    pinned=_parse_optional_bool(args.get("pinned"), field_name="pinned"),
                    reason=str(args.get("reason") or ""),
                    confirm_shared=bool(
                        _parse_optional_bool(args.get("confirm_shared"), field_name="confirm_shared") or False
                    ),
                )
                verb = "reprioritized" if res.get("changed", True) else "unchanged"
                return (
                    f"{verb} #{res['id']} [{res['scope']}|{res['wing']}/{res['room']}] "
                    f"imp={res['old_importance']}->{res['importance']} "
                    f"pinned={res['old_pinned']}->{res['pinned']} {res['title']}",
                    False,
                )

            if name == "loci_identity":
                scope = str(args["scope"])
                if self._locked_persona:
                    try:
                        scope = validate_caller_scope(
                            scope,
                            bound_persona=self._locked_persona,
                            resolve_fn=self.palace.registry.resolve_persona_id,
                            allow_shared=True,
                        )
                    except PrivacyViolationError as exc:
                        self._privacy_audit.record(
                            caller_persona=self._locked_persona,
                            tool_name="mcp:loci_identity",
                            grade="tier1_mcp",
                            decision="deny",
                            rule="mcp_identity_scope_mismatch",
                            target_hint=str(args.get("scope") or "")[:64],
                        )
                        return str(exc), True
                summary = args.get("summary")
                if summary is not None:
                    res = self.palace.set_identity(str(summary), scope=scope)
                    return f"updated L0[{res['scope']}]: {res['summary']}", False
                cur = self.palace.get_identity(scope)
                if not cur:
                    return f"L0[{scope}] is empty.", False
                return f"L0[{cur['scope']}]: {cur['summary']}", False

            if name == "loci_mood":
                resolved_pid = self.palace.registry.resolve_persona_id(persona)
                res = self.moods.set_mood(
                    resolved_pid,
                    str(args.get("mood") or "default"),
                    pose=args.get("pose"),
                    ttl_seconds=float(args["ttl"]) if args.get("ttl") is not None else None,
                    source="mcp",
                )
                pose_part = f" pose={res['pose']}" if res.get("pose") else ""
                return f"mood[{res['persona_id']}]: {res['mood']}{pose_part}", False

            return f"Unknown tool: {name}", True
        except Exception as exc:
            return f"Error in {name}: {exc}", True

    def handle_request(
        self,
        msg: Dict[str, Any],
        *,
        session_ctx: Optional[Dict[str, str]] = None,
    ) -> Optional[Dict[str, Any]]:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        ctx = session_ctx if session_ctx is not None else self._session_ctx

        # Notifications have no id and expect no response.
        if req_id is None:
            return None

        if method == "initialize":
            client_info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
            raw_client = str(client_info.get("name") or "").strip()
            ctx["raw_client_name"] = raw_client
            ctx["client_source_app"] = normalize_mcp_source_app(raw_client)
            self._refresh_session_source_app(ctx)
            req_ver = str(params.get("protocolVersion") or SUPPORTED_PROTOCOLS[0])
            ver = req_ver if req_ver in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": ver,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "method-of-loci", "version": "1.0.0"},
                    "instructions": (
                        "Call loci_wakeup once at session start for compact L0+L1 memory. "
                        "Use loci_recall on demand and loci_remember only for distilled durable facts."
                    ),
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            text, is_error = self.call_tool(tool_name, tool_args, session_ctx=ctx)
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
    """Reads either Content-Length framed or newline-delimited JSON-RPC message."""
    while True:
        raw_line = stdin_buf.readline()
        if not raw_line:
            return None, "ndjson"
        stripped = raw_line.strip()
        if not stripped:
            continue

        lower = stripped.lower()
        if lower.startswith(b"content-length:"):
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
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stdout_buf.write(header + encoded)
    else:
        stdout_buf.write(encoded + b"\n")
    stdout_buf.flush()


def serve_stdio(
    db_path: Path | str = DEFAULT_DB_PATH,
    default_persona: Optional[str] = None,
    source_app: Optional[str] = None,
) -> None:
    server = LociMCPServer(
        db_path=db_path,
        default_persona=default_persona,
        source_app=source_app,
    )
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    try:
        while True:
            try:
                msg, framing = _read_message(stdin_buf)
            except json.JSONDecodeError as exc:
                sys.stderr.write(f"[loci_mcp] JSON decode error: {exc}\n")
                sys.stderr.flush()
                continue
            if msg is None:
                break
            reply = server.handle_request(msg)
            if reply is not None:
                _write_message(stdout_buf, reply, framing)
    finally:
        server.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Method of Loci stdio MCP server")
    parser.add_argument("--db", default=os.environ.get("LOCI_DB_PATH", str(DEFAULT_DB_PATH)))
    parser.add_argument("--persona", default=os.environ.get("LOCI_DEFAULT_PERSONA") or None)
    parser.add_argument(
        "--source-app",
        default=None,
        help="Explicit source_app override (precedence: --source-app > LOCI_SOURCE_APP > clientInfo.name > unknown)",
    )
    args = parser.parse_args()
    serve_stdio(db_path=args.db, default_persona=args.persona, source_app=args.source_app)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
