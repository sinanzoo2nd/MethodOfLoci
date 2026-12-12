"""Official built-in Antigravity single-slot hotswap addon."""

from .addon import (
    AntigravityAddon,
    COUNCIL_SKILL_NAME,
    DEFAULT_ANTIGRAVITY_MEMORY_ADDON,
    DEFAULT_MULTIPERSONA_OVERRIDE_GUARD,
    HOOK_NAME,
    PERSONA_OVERRIDE_MARKER,
    SIDECAR_FOLDER_NAME,
    build_council_skill_md,
    build_plugin_hooks_config,
    build_plugin_mcp_config,
    build_plugin_sidecar_config,
    create_addon,
    default_antigravity_plugins_dir,
    has_global_loci_mcp,
)

__all__ = [
    "AntigravityAddon",
    "COUNCIL_SKILL_NAME",
    "DEFAULT_ANTIGRAVITY_MEMORY_ADDON",
    "DEFAULT_MULTIPERSONA_OVERRIDE_GUARD",
    "HOOK_NAME",
    "PERSONA_OVERRIDE_MARKER",
    "SIDECAR_FOLDER_NAME",
    "build_council_skill_md",
    "build_plugin_hooks_config",
    "build_plugin_mcp_config",
    "build_plugin_sidecar_config",
    "create_addon",
    "default_antigravity_plugins_dir",
    "has_global_loci_mcp",
]
