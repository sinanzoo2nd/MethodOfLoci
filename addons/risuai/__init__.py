"""Official PocketRisu / RisuAI addon package for Method of Loci."""

from .addon import (
    DEFAULT_RISUAI_PROMPT_ADDON,
    PRESET_AUTHOR_CONTRACT_MD,
    RisuAiAddon,
    create_addon,
)
from .module_builder import (
    MODULE_NAME,
    MODULE_NAMESPACE,
    MODULE_VERSION,
    TOGGLE_COMPANION,
    TOGGLE_ENABLED,
    TOGGLE_HIDE_TAGS,
    TOGGLE_OOC_MODE,
    build_custom_module_toggle,
    build_loci_module_dict,
    build_module_charx_card_json,
    build_module_lorebooks,
    build_module_regex_scripts,
    export_loci_module_charx,
)
from .plugin_builder import (
    DEFAULT_FAIL_OPEN_TIMEOUT_MS,
    DEFAULT_HUB_URL,
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    PLUGIN_VERSION,
    build_loci_plugin_js,
    export_loci_plugin_js,
)
from .version import RISUAI_BUNDLE_VERSION

__all__ = [
    "DEFAULT_FAIL_OPEN_TIMEOUT_MS",
    "DEFAULT_HUB_URL",
    "DEFAULT_RISUAI_PROMPT_ADDON",
    "MODULE_NAME",
    "MODULE_NAMESPACE",
    "MODULE_VERSION",
    "PLUGIN_DISPLAY_NAME",
    "PLUGIN_NAME",
    "PLUGIN_VERSION",
    "PRESET_AUTHOR_CONTRACT_MD",
    "RISUAI_BUNDLE_VERSION",
    "RisuAiAddon",
    "TOGGLE_COMPANION",
    "TOGGLE_ENABLED",
    "TOGGLE_HIDE_TAGS",
    "TOGGLE_OOC_MODE",
    "build_custom_module_toggle",
    "build_loci_module_dict",
    "build_loci_plugin_js",
    "build_module_charx_card_json",
    "build_module_lorebooks",
    "build_module_regex_scripts",
    "create_addon",
    "export_loci_module_charx",
    "export_loci_plugin_js",
]
