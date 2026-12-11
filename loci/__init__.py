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
from .visuals import (
    LIVE2D_ALLOWED_EXTS,
    PUPPET_ALLOWED_EXTS,
    STAGE_IMAGE_EXTS,
    STAGE_STATE_NAMES,
    PersonaVisualStore,
    find_model3_in_path,
    guess_mime,
    inspect_model3,
    inspect_puppet_manifest,
    safe_child_path,
)

__all__ = [
    "AddonPlugin",
    "DEFAULT_ADDONS_DIR",
    "DEFAULT_DB_PATH",
    "DEFAULT_PERSONAS_DIR",
    "DEFAULT_PERSONAS_PATH",
    "FieldSpec",
    "LIVE2D_ALLOWED_EXTS",
    "MemoryPalace",
    "PUPPET_ALLOWED_EXTS",
    "PalaceStorage",
    "PersonaRegistry",
    "PersonaStore",
    "PersonaSyncEngine",
    "PersonaVisualStore",
    "STAGE_IMAGE_EXTS",
    "STAGE_STATE_NAMES",
    "VALID_HALLS",
    "discover_addons",
    "find_model3_in_path",
    "guess_mime",
    "inspect_model3",
    "inspect_puppet_manifest",
    "safe_child_path",
    "slugify_persona_id",
]
