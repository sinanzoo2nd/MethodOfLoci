"""App-neutral Persona Sync & Import Orchestrator powered by `addons/` plugins."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .addons import AddonPlugin, DEFAULT_ADDONS_DIR, discover_addons
from .palace import MemoryPalace
from .registry import (
    DEFAULT_PERSONAS_DIR,
    DEFAULT_PERSONAS_PATH,
    PersonaStore,
    _atomic_write_json,
    slugify_persona_id,
)
from .storage import DEFAULT_DB_PATH


class PersonaSyncEngine:
    """Syncs SSOT personas to `palace.db` and all discovered `addons/*/addon.py` plugins."""

    def __init__(
        self,
        *,
        personas_dir: Path | str = DEFAULT_PERSONAS_DIR,
        db_path: Path | str = DEFAULT_DB_PATH,
        legacy_json_path: Path | str = DEFAULT_PERSONAS_PATH,
        addons_dir: Path | str = DEFAULT_ADDONS_DIR,
    ) -> None:
        self.store = PersonaStore(personas_dir)
        self.db_path = Path(db_path)
        self.legacy_json_path = Path(legacy_json_path)
        self.addons_dir = Path(addons_dir)

    def get_addons(self) -> Dict[str, AddonPlugin]:
        return discover_addons(self.addons_dir)

    def get_addon(self, addon_id: str) -> Optional[AddonPlugin]:
        return self.get_addons().get(addon_id)

    def compose_for_addon(self, persona_id: str, addon_id: str) -> str:
        plugin = self.get_addon(addon_id)
        if plugin is not None:
            return plugin.compose_prompt(self.store, persona_id)
        return self.store.compose_prompt(persona_id, addon_id)

    # ------------------------------------------------------------------
    # Built-in Core Target: Method of Loci DB + compatibility index
    # ------------------------------------------------------------------

    def sync_loci_db(self) -> Dict[str, Any]:
        personas = self.store.list_all()
        cfg = self.store.load_config()
        updated_identities: List[str] = []

        with MemoryPalace(
            db_path=self.db_path,
            personas_path=self.legacy_json_path,
            personas_dir=self.store.personas_dir,
        ) as palace:
            for p in personas:
                summary = (p.get("l0_summary") or "").strip()
                if summary:
                    palace.set_identity(
                        summary,
                        scope=f"persona:{p['id']}",
                        display_name=p["display_name"],
                    )
                    updated_identities.append(p["id"])

        compat_personas: Dict[str, Any] = {}
        for p in personas:
            compat_personas[p["id"]] = {
                "display_name": p["display_name"],
                "aliases": p["aliases"],
                "description": p["description"],
                "specialty": p.get("specialty") or "",
                "council_model": p.get("council_model") or "inherit",
                "council_effort": p.get("council_effort") or "auto",
                "addon_meta": p.get("addon_meta") or {},
            }
        compat_payload = {
            "version": 3,
            "default_persona": cfg.get("default_persona") or (personas[0]["id"] if personas else "assistant"),
            "shared_scope": cfg.get("shared_scope") or "shared",
            "personas": compat_personas,
        }
        _atomic_write_json(self.legacy_json_path, compat_payload)

        return {
            "target": "loci_db",
            "ok": True,
            "identities_updated": updated_identities,
            "registry_count": len(personas),
        }

    # ------------------------------------------------------------------
    # Dynamic Addon Sync & Import Dispatch
    # ------------------------------------------------------------------

    def sync_addon(self, addon_id: str, *, addon_cfg_override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        plugin = self.get_addon(addon_id)
        if plugin is None:
            return {"target": addon_id, "ok": False, "error": f"Addon '{addon_id}' not installed"}
        addon_cfg = dict(self.store.get_addon_config(addon_id))
        if addon_cfg_override:
            addon_cfg.update(addon_cfg_override)
        raw_enabled = addon_cfg.get("enabled")
        is_enabled = (
            True
            if raw_enabled is None
            else (
                raw_enabled
                if isinstance(raw_enabled, bool)
                else (
                    raw_enabled.strip().lower() not in ("false", "0", "off", "no", "disabled")
                    if isinstance(raw_enabled, str)
                    else bool(raw_enabled)
                )
            )
        )
        if not is_enabled:
            return {
                "target": addon_id,
                "ok": True,
                "skipped": True,
                "disabled": True,
                "reason": f"Addon '{addon_id}' is disabled",
            }
        return plugin.sync(
            store=self.store,
            addon_cfg=addon_cfg,
            db_path=self.db_path,
            legacy_json_path=self.legacy_json_path,
        )

    def import_from_addon(
        self,
        addon_id: str,
        *,
        source_override: Optional[str] = None,
        overwrite_existing_prompts: bool = True,
    ) -> Dict[str, Any]:
        plugin = self.get_addon(addon_id)
        if plugin is None:
            raise ValueError(f"Addon '{addon_id}' is not installed")
        if not self.store.is_addon_enabled(addon_id):
            raise ValueError(f"Addon '{addon_id}' is disabled")
        if not plugin.supports_import:
            raise ValueError(f"Addon '{addon_id}' does not support importing personas")
        addon_cfg = self.store.get_addon_config(addon_id)
        return plugin.import_personas(
            store=self.store,
            addon_cfg=addon_cfg,
            db_path=self.db_path,
            legacy_json_path=self.legacy_json_path,
            source_override=source_override,
            overwrite_existing_prompts=overwrite_existing_prompts,
        )

    def switch_persona(self, persona_id: str) -> Dict[str, Any]:
        """Single SSOT hotswap entry point shared by Studio, CLI, tray, and sidecars."""
        pid = slugify_persona_id(persona_id)
        rec = self.store.get_persona(pid)
        if not rec:
            raise ValueError(f"Persona '{pid}' not found")
        self.store.set_default_persona(pid)
        sync_res = self.sync_all()
        if not sync_res.get("ok"):
            failed = [r for r in sync_res.get("results", []) if not r.get("ok")]
            raise RuntimeError(f"Sync failed: {failed}")
        return {
            "ok": True,
            "switched_to": pid,
            "display_name": rec["display_name"],
            "sync": sync_res,
        }

    def sync_all(self, only_targets: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        addons = self.get_addons()
        selected = set(only_targets) if only_targets else ({"loci_db"} | set(addons.keys()))
        results: List[Dict[str, Any]] = []

        if "loci_db" in selected:
            results.append(self.sync_loci_db())

        for addon_id in addons:
            if addon_id in selected:
                results.append(self.sync_addon(addon_id))

        return {
            "ok": all(r.get("ok", False) for r in results),
            "results": results,
        }
