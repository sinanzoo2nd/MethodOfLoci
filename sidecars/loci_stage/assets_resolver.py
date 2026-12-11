"""Read-only HTTP asset adapter for Persona Stage backed by core `loci.visuals.PersonaVisualStore`."""

from __future__ import annotations

from typing import Any, Dict

from loci.visuals import (
    LIVE2D_ALLOWED_EXTS,
    PUPPET_ALLOWED_EXTS,
    STAGE_IMAGE_EXTS,
    STAGE_STATE_NAMES,
    PersonaVisualStore,
    find_model3_in_path,
    guess_mime,
    inspect_model3,
    inspect_puppet_manifest,
    safe_child_path as _safe_child_path,
)


class PersonaVisualResolver(PersonaVisualStore):
    """Thin read-only web adapter delegating all SSOT visual resolution to `loci.visuals`."""

    def describe_persona_visuals(self, persona_id: str) -> Dict[str, Any]:
        return self.describe_visuals(persona_id, include_web_urls=True)


__all__ = [
    "LIVE2D_ALLOWED_EXTS",
    "PUPPET_ALLOWED_EXTS",
    "STAGE_IMAGE_EXTS",
    "STAGE_STATE_NAMES",
    "PersonaVisualResolver",
    "_safe_child_path",
    "find_model3_in_path",
    "guess_mime",
    "inspect_model3",
    "inspect_puppet_manifest",
]
