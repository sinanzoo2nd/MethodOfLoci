"""Method of Loci — Zero-dependency app-neutral memory palace & persona hub."""

from .addons import AddonPlugin, DEFAULT_ADDONS_DIR, FieldSpec, discover_addons
from .palace import MemoryPalace, VALID_HALLS
from .registry import (
    DEFAULT_PERSONAS_DIR,
    DEFAULT_PERSONAS_PATH,
    PersonaRegistry,
    PersonaStore,
    slugify_persona_id,
)
from .storage import DEFAULT_DB_PATH, PalaceStorage
from .sync import PersonaSyncEngine

__all__ = [
    "AddonPlugin",
    "DEFAULT_ADDONS_DIR",
    "DEFAULT_DB_PATH",
    "DEFAULT_PERSONAS_DIR",
    "DEFAULT_PERSONAS_PATH",
    "FieldSpec",
    "MemoryPalace",
    "PalaceStorage",
    "PersonaRegistry",
    "PersonaStore",
    "PersonaSyncEngine",
    "VALID_HALLS",
    "discover_addons",
    "slugify_persona_id",
]
