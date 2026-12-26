"""Dynamic AddonPlugin contract and auto-discovery loader for `addons/<id>/addon.py`."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .contracts import StageHostProvider, TurnRunner
from .registry import BASE_DIR, PersonaStore, _atomic_write_json, _atomic_write_text

DEFAULT_ADDONS_DIR = BASE_DIR / "addons"

UTILITY_ADDON_STATES = frozenset(
    {"connected", "refreshable", "needs_auth", "not_configured", "config_error", "error"}
)
UTILITY_STATUS_ALLOWED_KEYS = frozenset(
    {
        "state",
        "badge",
        "summary",
        "warning",
        "setup_command",
        "mcp_snippet",
        "doc_path",
        "folder_path",
        "checklist",
        "can_init_config",
        "init_config_label",
    }
)

_UTILITY_REDACT_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    (
        re.compile(
            r'(?i)(["\']?(?:access_token|refresh_token|client_secret|client_id|api_key|password|id_token)["\']?\s*[:=]\s*["\']?)([A-Za-z0-9._~+/=-]{6,})(["\']?)'
        ),
        r"\1[REDACTED]\3",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED]"),
)


def redact_utility_text(text: Any) -> str:
    """Redacts obvious credential patterns in free-form utility addon status text.

    Intentionally applied ONLY to free-form display fields (`badge`, `summary`,
    `warning`, `checklist`), never to paths, CLI commands, or JSON snippets.
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    out = raw
    for pat, repl in _UTILITY_REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def normalize_utility_status(raw: Any) -> Dict[str, Any]:
    """Validates and whitelists a plugin's `utility_status()` payload."""
    if not isinstance(raw, dict):
        return {
            "state": "error",
            "badge": "오류",
            "summary": "유틸리티 상태 형식이 올바르지 않습니다.",
            "warning": "",
            "setup_command": "",
            "mcp_snippet": "",
            "doc_path": "",
            "folder_path": "",
            "checklist": [],
            "can_init_config": False,
            "init_config_label": "예제 설정 생성",
        }

    filtered = {k: raw[k] for k in UTILITY_STATUS_ALLOWED_KEYS if k in raw}
    state = str(filtered.get("state") or "not_configured").strip().lower()
    if state not in UTILITY_ADDON_STATES:
        state = "error"

    mcp_raw = filtered.get("mcp_snippet")
    mcp_clean = ""
    if isinstance(mcp_raw, str) and mcp_raw.strip():
        try:
            parsed_mcp = json.loads(mcp_raw)
            if isinstance(parsed_mcp, dict):
                mcp_clean = json.dumps(parsed_mcp, ensure_ascii=False, indent=2)
        except (ValueError, TypeError):
            mcp_clean = ""
    elif isinstance(mcp_raw, dict):
        try:
            mcp_clean = json.dumps(mcp_raw, ensure_ascii=False, indent=2)
        except (ValueError, TypeError):
            mcp_clean = ""

    raw_checklist = filtered.get("checklist")
    checklist: List[str] = []
    if isinstance(raw_checklist, (list, tuple)):
        for entry in raw_checklist[:6]:
            cleaned = redact_utility_text(entry)
            if cleaned:
                checklist.append(cleaned)

    init_label = redact_utility_text(filtered.get("init_config_label") or "예제 설정 생성") or "예제 설정 생성"

    return {
        "state": state,
        "badge": redact_utility_text(filtered.get("badge") or state) or state,
        "summary": redact_utility_text(filtered.get("summary") or ""),
        "warning": redact_utility_text(filtered.get("warning") or ""),
        "setup_command": str(filtered.get("setup_command") or "").strip(),
        "mcp_snippet": mcp_clean,
        "doc_path": str(filtered.get("doc_path") or "").strip(),
        "folder_path": str(filtered.get("folder_path") or "").strip(),
        "checklist": checklist,
        "can_init_config": bool(filtered.get("can_init_config", False)),
        "init_config_label": init_label,
    }


def safe_utility_status(plugin: "AddonPlugin") -> Optional[Dict[str, Any]]:
    """Safely fetches and normalizes `plugin.utility_status()` with exception isolation."""
    try:
        raw = plugin.utility_status()
    except Exception as exc:
        return normalize_utility_status(
            {
                "state": "error",
                "badge": "오류",
                "summary": f"상태 조회 실패 ({type(exc).__name__}): {exc}",
            }
        )
    if raw is None:
        return None
    return normalize_utility_status(raw)


@dataclass(frozen=True)
class FieldSpec:
    """Declarative field descriptor rendered dynamically by Persona Studio & CLI."""

    key: str
    label: str
    kind: str = "text"  # "text" | "file" | "dir"
    default: str = ""
    placeholder: str = ""


def backup_if_changed(target_path: Path, new_content: str) -> bool:
    """Creates a .bak backup before overwriting if the file content changed."""
    if not target_path.exists():
        return False
    try:
        if target_path.read_text(encoding="utf-8") == new_content:
            return False
    except Exception:
        pass
    bak = target_path.with_suffix(target_path.suffix + ".bak")
    shutil.copy2(target_path, bak)
    return True


class AddonPlugin:
    """Base contract for any external app integration placed under `addons/<id>/addon.py`."""

    id: str = ""
    display_name: str = ""
    description: str = ""
    badge_label: str = ""
    order: int = 100

    # Capability flags consumed dynamically by Persona Studio & CLI
    opt_in_per_persona: bool = True
    supports_prompt_addon: bool = True
    supports_import: bool = False
    supports_hotswap: bool = False

    # Prompt layer metadata
    addon_md_hint: str = ""
    default_prompt_addon: str = ""

    def config_fields(self) -> List[FieldSpec]:
        """Global addon settings shown in Persona Studio's endpoint config dialog."""
        return []

    def persona_fields(self) -> List[FieldSpec]:
        """Per-persona addon metadata fields stored in `meta.json -> addon_meta[addon.id]`."""
        return []

    def compose_prompt(self, store: PersonaStore, persona_id: str) -> str:
        """Returns the final prompt exported for this addon."""
        return store.compose_prompt(persona_id, self.id)

    def hotswap_status_label(self, store: PersonaStore, addon_cfg: Dict[str, Any]) -> str:
        """Optional status pill text for hotswap-capable addons."""
        return ""

    def sync(
        self,
        *,
        store: PersonaStore,
        addon_cfg: Dict[str, Any],
        db_path: Path,
        legacy_json_path: Path,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def import_personas(
        self,
        *,
        store: PersonaStore,
        addon_cfg: Dict[str, Any],
        db_path: Path,
        legacy_json_path: Path,
        source_override: Optional[str] = None,
        overwrite_existing_prompts: bool = True,
    ) -> Dict[str, Any]:
        raise NotImplementedError(f"Addon '{self.id}' does not support import")

    def create_turn_runner(self, **kwargs: Any) -> Optional[TurnRunner]:
        """Optional capability: returns a TurnRunner implementation for council/casual orchestration."""
        return None

    def create_stage_host_provider(self, **kwargs: Any) -> Optional[StageHostProvider]:
        """Optional capability: returns a StageHostProvider for Persona Stage host telemetry/RPC."""
        return None

    def utility_status(self) -> Optional[Dict[str, Any]]:
        """Optional local-only metadata/status snapshot for non-prompt utility or MCP addons.

        Contract:
        - Must NOT perform network I/O.
        - Must NOT include raw secrets, tokens, or `client_id` values.
        - Returned dict is whitelisted by `normalize_utility_status()`:
          - state: one of `UTILITY_ADDON_STATES`
            ("connected" | "refreshable" | "needs_auth" | "not_configured" | "config_error" | "error")
          - badge, summary, warning: free-form strings (also passed through redaction guard)
          - checklist: optional list[str] (max 6, redacted)
          - setup_command: optional copyable CLI command
          - mcp_snippet: optional JSON string or dict (round-trip validated via json.loads/dumps)
          - doc_path, folder_path: optional local paths
          - can_init_config: bool (exposes create-if-absent config init button)
          - init_config_label: optional button label
        """
        return None

    def init_utility_config(self) -> Dict[str, Any]:
        """Optional neutral create-if-absent config initializer for utility addons.

        Must never overwrite an existing local config file.
        """
        return {"ok": False, "created": False, "error": f"Addon '{self.id}' does not support config initialization"}


def discover_addons(addons_dir: Path | str = DEFAULT_ADDONS_DIR) -> Dict[str, AddonPlugin]:
    """Scans `addons/*/addon.py` and returns loaded AddonPlugin instances keyed by id."""
    root = Path(addons_dir)
    if not root.is_dir():
        return {}

    loaded: List[AddonPlugin] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        entry = child / "addon.py"
        if not entry.is_file():
            continue

        mod_name = f"loci_addon_{child.name}"
        spec = importlib.util.spec_from_file_location(mod_name, str(entry))
        if spec is None or spec.loader is None:
            continue
        try:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception:
            continue

        plugin: Optional[AddonPlugin] = None
        factory = getattr(module, "create_addon", None)
        if callable(factory):
            inst = factory()
            if isinstance(inst, AddonPlugin):
                plugin = inst
        else:
            for obj in vars(module).values():
                if (
                    isinstance(obj, type)
                    and issubclass(obj, AddonPlugin)
                    and obj is not AddonPlugin
                ):
                    plugin = obj()
                    break

        if plugin is not None and plugin.id:
            loaded.append(plugin)

    loaded.sort(key=lambda p: (int(getattr(p, "order", 100)), p.id))
    return {p.id: p for p in loaded}


def resolve_addon_turn_runner(
    addons_dir: Path | str = DEFAULT_ADDONS_DIR,
    *,
    preferred_id: Optional[str] = None,
    **kwargs: Any,
) -> Optional[TurnRunner]:
    """Dynamically resolves a TurnRunner capability from discovered addons without static addon imports."""
    addons = discover_addons(addons_dir)
    ordered: List[AddonPlugin] = []
    if preferred_id and preferred_id in addons:
        ordered.append(addons[preferred_id])
    for aid, plugin in addons.items():
        if aid != preferred_id:
            ordered.append(plugin)
    for plugin in ordered:
        try:
            runner = plugin.create_turn_runner(**kwargs)
        except Exception:
            continue
        if runner is not None and isinstance(runner, TurnRunner):
            return runner
    return None


def resolve_addon_stage_host(
    addons_dir: Path | str = DEFAULT_ADDONS_DIR,
    *,
    preferred_id: Optional[str] = None,
    **kwargs: Any,
) -> Optional[StageHostProvider]:
    """Dynamically resolves a StageHostProvider capability from discovered addons."""
    addons = discover_addons(addons_dir)
    ordered: List[AddonPlugin] = []
    if preferred_id and preferred_id in addons:
        ordered.append(addons[preferred_id])
    for aid, plugin in addons.items():
        if aid != preferred_id:
            ordered.append(plugin)
    for plugin in ordered:
        try:
            provider = plugin.create_stage_host_provider(**kwargs)
        except Exception:
            continue
        if provider is not None and isinstance(provider, StageHostProvider):
            return provider
    return None


__all__ = [
    "AddonPlugin",
    "DEFAULT_ADDONS_DIR",
    "FieldSpec",
    "UTILITY_ADDON_STATES",
    "UTILITY_STATUS_ALLOWED_KEYS",
    "_atomic_write_json",
    "_atomic_write_text",
    "backup_if_changed",
    "discover_addons",
    "normalize_utility_status",
    "redact_utility_text",
    "resolve_addon_stage_host",
    "resolve_addon_turn_runner",
    "safe_utility_status",
]
