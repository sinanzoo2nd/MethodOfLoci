"""Antigravity StageHostProvider implementation owned by `addons/antigravity`."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from loci.contracts import StageHostCapabilities

from .telemetry import (
    ConversationServiceClient,
    FailClosedQuotaClient,
    IncrementalTranscriptScanner,
    resolve_app_data_dir,
)


def load_antigravity_preload_js(app_data_dir: Path) -> Optional[str]:
    """Loads Antigravity's native `sidecar_sdk/preload.js` when present on disk."""
    cand = Path(app_data_dir) / "lib" / "node_modules" / "sidecar_sdk" / "preload.js"
    try:
        if cand.is_file():
            content = cand.read_text(encoding="utf-8")
            if content.strip():
                return content
    except Exception:
        pass
    return None


class AntigravityStageHostProvider:
    """StageHostProvider Protocol implementation for Antigravity IDE / AUX_PANE."""

    host_id: str = "antigravity"
    host_display_name: str = "Antigravity"
    host_web_url: str = "https://antigravity.google.com"
    capabilities: StageHostCapabilities = StageHostCapabilities(
        telemetry=True,
        quota=True,
        conversations=True,
        slot_status=True,
        host_preload=True,
    )

    def __init__(
        self,
        *,
        app_data_dir: Optional[Path | str] = None,
        scanner: Optional[IncrementalTranscriptScanner] = None,
        quota_client: Optional[FailClosedQuotaClient] = None,
        conversations_client: Optional[ConversationServiceClient] = None,
        slot_inspector: Optional[Callable[[], Dict[str, Any]]] = None,
        store: Optional[Any] = None,
        addon: Optional[Any] = None,
    ) -> None:
        self.app_data_dir = resolve_app_data_dir(app_data_dir)
        self.scanner = scanner or IncrementalTranscriptScanner(app_data_dir=self.app_data_dir)
        self.quota = quota_client or FailClosedQuotaClient()
        self.conversations = conversations_client or ConversationServiceClient()
        self._slot_inspector = slot_inspector
        self._store = store
        self._addon = addon

    def resolve_runtime_env(self, env: Mapping[str, str]) -> Dict[str, Any]:
        """Reads Antigravity-injected dynamic sidecar port and UI token from environment."""
        out: Dict[str, Any] = {}
        raw_port = str(env.get("ANTIGRAVITY_SIDECAR_WEB_PORT") or "").strip()
        if raw_port:
            out["port"] = raw_port
            out["port_env_key"] = "ANTIGRAVITY_SIDECAR_WEB_PORT"
        for tok_key in (
            "ANTIGRAVITY_SIDECAR_UI_TOKEN",
            "ANTIGRAVITY_SIDECAR_AUTH_TOKEN",
            "ANTIGRAVITY_SIDECAR_WEB_TOKEN",
        ):
            raw_tok = str(env.get(tok_key) or "").strip()
            if raw_tok:
                out["auth_token"] = raw_tok
                out["token_env_key"] = tok_key
                break
        if out:
            out["host_session"] = True
        return out

    def scan_telemetry(self, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        return self.scanner.scan(conversation_id)

    def fetch_quota(self, *, force: bool = False) -> Dict[str, Any]:
        return self.quota.fetch(force=force)

    def conversations_available(self) -> bool:
        return self.conversations.is_available()

    def list_conversations(self, *, page_size: int = 40, include_archived: bool = False) -> Dict[str, Any]:
        return self.conversations.list_conversations(
            page_size=page_size,
            include_archived=include_archived,
        )

    def create_conversation(
        self,
        *,
        title: str = "",
        prompt: str = "",
        model: str = "pro",
        project_id: str = "",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return self.conversations.create_conversation(
            title=title,
            prompt=prompt,
            model=model,
            project_id=project_id,
            tags=tags,
        )

    def inspect_slot_status(self) -> Dict[str, Any]:
        if self._slot_inspector is not None:
            try:
                st = self._slot_inspector()
                if isinstance(st, dict):
                    return {
                        "configured": bool(st.get("configured")),
                        "synced": bool(st.get("synced")),
                        "active_persona": str(st.get("active_persona") or ""),
                        "detected_persona": str(st.get("detected_persona") or ""),
                        "slot_plugin": str(st.get("slot_plugin") or "Persona-Studio"),
                        "mtime_ns": int(st.get("mtime_ns") or 0),
                    }
            except Exception:
                pass
        if self._addon is not None and self._store is not None and hasattr(self._addon, "inspect_slot_status"):
            try:
                addon_cfg = dict(self._store.get_addon_config(self.host_id))
                st = self._addon.inspect_slot_status(self._store, addon_cfg)
                if isinstance(st, dict):
                    return {
                        "configured": bool(st.get("configured")),
                        "synced": bool(st.get("synced")),
                        "active_persona": str(st.get("active_persona") or ""),
                        "detected_persona": str(st.get("detected_persona") or ""),
                        "slot_plugin": str(st.get("slot_plugin") or "Persona-Studio"),
                        "mtime_ns": int(st.get("mtime_ns") or 0),
                    }
            except Exception:
                pass
        return {
            "configured": False,
            "synced": False,
            "active_persona": "",
            "detected_persona": "",
            "slot_plugin": "Persona-Studio",
            "mtime_ns": 0,
        }

    def load_preload_js(self) -> Optional[str]:
        return load_antigravity_preload_js(self.app_data_dir)


__all__ = [
    "AntigravityStageHostProvider",
    "ConversationServiceClient",
    "FailClosedQuotaClient",
    "IncrementalTranscriptScanner",
    "load_antigravity_preload_js",
    "resolve_app_data_dir",
]
