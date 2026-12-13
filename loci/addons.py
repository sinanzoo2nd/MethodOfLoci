"""Dynamic AddonPlugin contract and auto-discovery loader for `addons/<id>/addon.py`."""

from __future__ import annotations

import importlib.util
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .contracts import StageHostProvider, TurnRunner
from .registry import BASE_DIR, PersonaStore, _atomic_write_json, _atomic_write_text

DEFAULT_ADDONS_DIR = BASE_DIR / "addons"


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
    "_atomic_write_json",
    "_atomic_write_text",
    "backup_if_changed",
    "discover_addons",
    "resolve_addon_stage_host",
    "resolve_addon_turn_runner",
]
