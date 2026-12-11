"""Official built-in Antigravity single-slot hotswap addon."""

from .addon import (
    AntigravityAddon,
    DEFAULT_ANTIGRAVITY_MEMORY_ADDON,
    SIDECAR_FOLDER_NAME,
    build_plugin_mcp_config,
    build_plugin_sidecar_config,
    create_addon,
    default_antigravity_plugins_dir,
    has_global_loci_mcp,
)

__all__ = [
    "AntigravityAddon",
    "DEFAULT_ANTIGRAVITY_MEMORY_ADDON",
    "SIDECAR_FOLDER_NAME",
    "build_plugin_mcp_config",
    "build_plugin_sidecar_config",
    "create_addon",
    "default_antigravity_plugins_dir",
    "has_global_loci_mcp",
]
