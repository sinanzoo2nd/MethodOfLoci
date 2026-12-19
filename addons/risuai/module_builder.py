"""Official Method of Loci RisuAI Module builder (`.module.charx`, v2.4.0).

Plugin + Module unified architecture:
- Immutable namespace `method_of_loci` (`{{moduleenabled::method_of_loci}}` opt-in preset contract).
- Declarative `customModuleToggle` controls:
  - Master ON/OFF switch (`loci_enabled`, OFF disables prompt injection, lorebook, staging, and commits)
  - 2-way Companion mode: RP Direct Guest Participation (`rp_guest`) / Pure OOC (`pure_ooc`)
  - Companion selector with index 0 = Live Persona Studio active persona (`studio_sync`) + pinned overrides
  - OOC & mood display cleanup toggle
- Zero static persona prompt baking: live persona prompts and memories are dynamically assembled
  per turn by the Local HTTP Hub (`127.0.0.1:8765`), so editing or switching personas never requires
  reinstalling the module.
- Zero network code and zero `lowLevelAccess` requirement (safe standalone degrade).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from loci.registry import PersonaStore, slugify_persona_id

from .version import RISUAI_BUNDLE_VERSION

MODULE_NAMESPACE = "method_of_loci"
MODULE_NAME = "Method of Loci"
MODULE_VERSION = RISUAI_BUNDLE_VERSION

# Toggle keys exposed via RisuAI `toggle_<key>` global variables
TOGGLE_ENABLED = "loci_enabled"
TOGGLE_OOC_MODE = "loci_ooc_mode"
TOGGLE_COMPANION = "loci_companion"
TOGGLE_HIDE_TAGS = "loci_hide_ooc_tags"

STUDIO_SYNC_LABEL = "스튜디오 활성 자동 추종"


def build_custom_module_toggle(companions: Sequence[Dict[str, Any]]) -> str:
    """Builds RisuAI v2026.6.100+ `customModuleToggle` definition lines (index 0 = Studio live sync)."""
    labels = [
        str(c.get("display_name") or c.get("id") or "").replace(",", " ").replace("=", " ").strip()
        or str(c["id"])
        for c in companions
    ]
    companion_options = [STUDIO_SYNC_LABEL, *labels] if labels else [STUDIO_SYNC_LABEL, "angela"]
    companion_select = ",".join(companion_options)

    lines = [
        "=Method of Loci 연동=divider",
        f"{TOGGLE_ENABLED}=Method of Loci 연동 활성화 (OFF: 완전 차단)",
        f"{TOGGLE_OOC_MODE}=Loci 동료 모드=select=RP 직접 참가 - 동료가 장면에 함께 등장,순수 OOC - 동료와 단둘이 대화",
        f"{TOGGLE_COMPANION}=Loci 동료 선택=select={companion_select}",
        f"{TOGGLE_HIDE_TAGS}=OOC 카드 UI 표시 (OFF: 원문 노출)",
    ]
    return "\n".join(lines)


def build_module_lorebooks(companions: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Builds lightweight CBS framing protocol without static persona prompt baking."""
    # Index 0 is studio_sync (`active`); indices 1..N map to pinned companions.
    companion_id_branches: List[str] = [
        f"{{{{#when::{TOGGLE_COMPANION}::tis::0}}}}active{{{{/when}}}}"
    ]
    for idx, comp in enumerate(companions, start=1):
        cid = slugify_persona_id(comp.get("id"))
        if cid:
            companion_id_branches.append(f"{{{{#when::{TOGGLE_COMPANION}::tis::{idx}}}}}{cid}{{{{/when}}}}")

    active_cid_expr = "".join(companion_id_branches)

    # Guard both protocol blocks with master `toggle_loci_enabled` (flat `#when`, zero nesting).
    # Mode index 0 (or unset) = RP Direct Guest; index 1 = Pure OOC.
    en_expr = "{{getglobalvar::toggle_" + TOGGLE_ENABLED + "}}"
    mode_expr = "{{getglobalvar::toggle_" + TOGGLE_OOC_MODE + "}}"
    rp_cond = "{{#when::{{and::" + en_expr + "::{{not_equal::" + mode_expr + "::1}}}}}}"
    pure_cond = "{{#when::{{and::" + en_expr + "::{{equal::" + mode_expr + "::1}}}}}}"
    ooc_rules_content = (
        f"{rp_cond}\n"
        "[Method of Loci — RP Direct Guest Participation Protocol]\n"
        "- The active Method of Loci Companion (profile injected in `<loci:memory>`) joins the RP scene directly alongside the user and existing RP characters.\n"
        "- Keep the companion's exact voice, personality, and Memory Palace continuity inside the scene.\n"
        "- At the end of your response, add a brief 1-2 sentence reflection from the companion strictly inside "
        f'`<loci_ooc companion="{active_cid_expr}">...</loci_ooc>` (use the exact companion id given in `<loci:memory>` when `{active_cid_expr}` is `active`).\n'
        "- Do NOT paste RP prose inside `<loci_ooc>` and do NOT omit `</loci_ooc>`.\n"
        "- Keep `<loci_ooc>` concise in a single paragraph without blank lines (`\\n\\n`); place optional `<loci_mood>mood_id</loci_mood>` inline right before the reflection text without inserting a newline.\n"
        "{{/when}}\n"
        f"{pure_cond}\n"
        "[Method of Loci — Pure OOC Direct Conversation Protocol]\n"
        "- Pause the underlying card's RP scenario for this turn and reply directly 1-on-1 as the active Method of Loci Companion injected in `<loci:memory>`.\n"
        "- Follow the companion's persona profile, speech style, and Memory Palace continuity over the card's RP setting.\n"
        "- Optionally include `<loci_mood>mood_id</loci_mood>` for live Persona Stage expression sync.\n"
        "{{/when}}"
    )

    return [
        {
            "key": "",
            "secondkey": "",
            "insertorder": 95,
            "comment": "Method of Loci · Companion Framing Protocol",
            "content": ooc_rules_content,
            "mode": "normal",
            "alwaysActive": True,
            "selective": False,
            "useRegex": False,
            "bookVersion": 2,
        }
    ]


def build_module_regex_scripts() -> List[Dict[str, Any]]:
    """Builds ordered display & prompt cleanup regex scripts (using RisuAI's singular `flag` field).

    Display pipeline order (higher `<order N>` runs first):
    - 30: Hide raw `<loci_mood>` tags when toggle is ON (guaranteed single-line `#when`, no newlines/braces).
    - 20: Wrap `<loci_ooc>` in a `<div>` card whose wrapper class switches via single-line CBS
          (`loci-ooc-card` vs `loci-ooc-raw`), keeping `$2` outside `#when` so multiline text,
          `}}`, `::`, or `{{/when}}` can never break CBS branching or duplicate output.
    - 15: Trim trailing newlines inside the wrapped OOC body.
    - 10: Replace blank lines (`\n\n`) strictly inside the OOC body scope with `\n<br>` so CommonMark
          HTML block Type 6 never breaks the `<div>` structure mid-card.
    -  5: Remove temporary start/end sentinel comments cleanly before Markdown/DOMPurify.
    """
    return [
        {
            "comment": "Method of Loci · Hide Raw Mood Tag on Display",
            "in": r"<loci[_-]mood>\s*[a-zA-Z0-9_-]{1,48}\s*</loci[_-]mood>",
            "out": f"{{{{#when::toggle::{TOGGLE_HIDE_TAGS}}}}}{{{{:else}}}}$&{{{{/when}}}}",
            "type": "editdisplay",
            "flag": "gi<order 30><no_end_nl>",
            "ableFlag": True,
        },
        {
            "comment": "Method of Loci · Render OOC Block",
            "in": r"<loci[_-]ooc\s+(?:companion|persona)=[\"']([^\"']+)[\"']\s*>(?:[ \t]*\r?\n)*([\s\S]*?)</loci[_-]ooc>",
            "out": (
                f'<div class="{{{{#when::toggle::{TOGGLE_HIDE_TAGS}}}}}loci-ooc-card{{{{:else}}}}loci-ooc-raw{{{{/when}}}}">'
                '<div class="loci-ooc-head">LOCI OOC · $1</div>'
                '<div class="loci-ooc-body"><!--loci-ooc-start-->$2<!--loci-ooc-end--></div>'
                "</div>"
            ),
            "type": "editdisplay",
            "flag": "gi<order 20><no_end_nl>",
            "ableFlag": True,
        },
        {
            "comment": "Method of Loci · Trim Trailing Newlines Inside OOC Card",
            "in": r"(?:[ \t]*\r?\n)+(?=<!--loci-ooc-end-->)",
            "out": "",
            "type": "editdisplay",
            "flag": "g<order 15><no_end_nl>",
            "ableFlag": True,
        },
        {
            "comment": "Method of Loci · Preserve Blank Lines Inside OOC Card",
            "in": r"\r?\n(?:[ \t]*\r?\n)+(?=[^<]*(?:<(?!!--loci-ooc-(?:start|end)-->)[^<]*)*<!--loci-ooc-end-->)",
            "out": "\n<br>",
            "type": "editdisplay",
            "flag": "g<order 10><no_end_nl>",
            "ableFlag": True,
        },
        {
            "comment": "Method of Loci · Cleanup OOC Card Markers",
            "in": r"<!--loci-ooc-(?:start|end)-->",
            "out": "",
            "type": "editdisplay",
            "flag": "g<order 5><no_end_nl>",
            "ableFlag": True,
        },
        {
            "comment": "Method of Loci · Strip Mood Tag Before Next Request",
            "in": r"<loci[_-]mood>\s*[a-zA-Z0-9_-]{1,48}\s*</loci[_-]mood>\s*",
            "out": "",
            "type": "editprocess",
            "flag": "gi",
            "ableFlag": True,
        },
    ]


def build_loci_module_dict(companions: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Builds the canonical RisuModule JSON structure."""
    companion_ids = [slugify_persona_id(c.get("id")) for c in companions if slugify_persona_id(c.get("id"))]
    return {
        "name": MODULE_NAME,
        "description": (
            f"Method of Loci 기억의 궁전 연동 모듈 v{MODULE_VERSION} (UI 토글, 불변 네임스페이스 method_of_loci, "
            "스튜디오 활성 페르소나 실시간 추종 · RP 직접 참가 · 순수 OOC 지침). "
            "실제 페르소나 프롬프트와 기억은 플러그인이 로컬 허브에서 매 턴 동적으로 불러옵니다."
        ),
        "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"method-of-loci.module.{MODULE_VERSION}")),
        "namespace": MODULE_NAMESPACE,
        "lowLevelAccess": False,
        "hideIcon": False,
        "customModuleToggle": build_custom_module_toggle(companions),
        "lorebook": build_module_lorebooks(companions),
        "regex": build_module_regex_scripts(),
        "trigger": [],
        "assets": [],
        "backgroundEmbedding": (
            "<style>"
            ".loci-ooc-card{margin:10px 0;padding:10px 12px;border-radius:8px;"
            "border:1px solid rgba(0,217,146,0.45);background:rgba(14,15,18,0.82);}"
            ".loci-ooc-card .loci-ooc-head{font-size:11px;font-weight:700;letter-spacing:0.06em;color:#00d992;margin-bottom:5px;}"
            ".loci-ooc-card .loci-ooc-body{font-size:13px;line-height:1.55;white-space:pre-wrap;}"
            ".loci-ooc-raw{margin:0;padding:0;border:none;background:transparent;}"
            ".loci-ooc-raw .loci-ooc-head{display:none;}"
            ".loci-ooc-raw .loci-ooc-body{white-space:pre-wrap;}"
            "</style>"
        ),
        "_loci_companion_order": companion_ids,
    }


def build_module_charx_card_json(module_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Wraps RisuModule into RisuAI's modern `.module.charx` Character Card V3 container format."""
    now_ts = int(time.time())
    lore_entries = []
    for idx, entry in enumerate(module_dict.get("lorebook") or []):
        lore_entries.append(
            {
                "id": idx + 1,
                "keys": [k.strip() for k in str(entry.get("key") or "").split(",") if k.strip()],
                "secondary_keys": [k.strip() for k in str(entry.get("secondkey") or "").split(",") if k.strip()],
                "comment": str(entry.get("comment") or ""),
                "content": str(entry.get("content") or ""),
                "constant": bool(entry.get("alwaysActive")),
                "selective": bool(entry.get("selective")),
                "insertion_order": int(entry.get("insertorder") or 100),
                "enabled": True,
                "position": "before_char",
                "use_regex": bool(entry.get("useRegex")),
                "extensions": {},
            }
        )

    return {
        "spec": "chara_card_v3",
        "spec_version": "3.0",
        "data": {
            "name": str(module_dict.get("name") or MODULE_NAME),
            "description": str(module_dict.get("description") or ""),
            "personality": "",
            "scenario": "",
            "first_mes": "",
            "mes_example": "",
            "creator_notes": f"Method of Loci Module v{MODULE_VERSION} (namespace={MODULE_NAMESPACE})",
            "system_prompt": "",
            "post_history_instructions": "",
            "alternate_greetings": [],
            "tags": ["method-of-loci", "risu-module"],
            "creator": "Method of Loci",
            "character_version": MODULE_VERSION,
            "creation_date": now_ts,
            "modification_date": now_ts,
            "character_book": {
                "name": MODULE_NAME,
                "entries": lore_entries,
            },
            "extensions": {
                "risuai": {
                    "moduleNamespace": MODULE_NAMESPACE,
                    "customModuleToggle": str(module_dict.get("customModuleToggle") or ""),
                    "backgroundHTML": str(module_dict.get("backgroundEmbedding") or ""),
                    "customScripts": list(module_dict.get("regex") or []),
                    "triggerscript": list(module_dict.get("trigger") or []),
                    "lowLevelAccess": False,
                    "hideIcon": False,
                },
                "loci": {
                    "kind": "risu_module",
                    "namespace": MODULE_NAMESPACE,
                    "version": MODULE_VERSION,
                    "companion_order": list(module_dict.get("_loci_companion_order") or []),
                },
            },
        },
    }


def collect_companions_from_store(store: PersonaStore) -> List[Dict[str, Any]]:
    companions: List[Dict[str, Any]] = []
    for rec in store.list_all():
        pid = rec["id"]
        full = store.get_persona(pid) or rec
        companions.append(
            {
                "id": pid,
                "display_name": str(full.get("display_name") or pid),
                "description": str(full.get("description") or ""),
            }
        )
    return companions


def _find_risum_scripts_dir() -> Optional[Path]:
    """Locates optional external risu-devkit scripts directory supplying risum.py + rpack.py."""
    candidates: List[Path] = []
    env_dir = str(os.environ.get("RISU_DEVKIT_SCRIPTS") or "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    home = Path.home()
    candidates.extend(
        [
            home / ".gemini" / "config" / "skills" / "risu-devkit" / "scripts",
            home / ".codex" / "skills" / "risu-devkit" / "scripts",
        ]
    )
    for c in candidates:
        if (c / "risum.py").is_file() and (c / "rpack.py").is_file():
            return c
    return None


def encode_risum_bytes(module_dict: Dict[str, Any]) -> Optional[bytes]:
    """Encodes a canonical RisuModule dict into RisuAI v0 `.risum` binary using optional risu-devkit."""
    scripts_dir = _find_risum_scripts_dir()
    if scripts_dir is None:
        return None
    clean_mod = {k: v for k, v in module_dict.items() if not str(k).startswith("_")}
    payload = json.dumps({"type": "risuModule", "module": clean_mod}, ensure_ascii=False).encode("utf-8")

    s_str = str(scripts_dir)
    added = s_str not in sys.path
    if added:
        sys.path.insert(0, s_str)
    try:
        spec = importlib.util.spec_from_file_location("_loci_ext_risum", scripts_dir / "risum.py")
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return bytes(mod.encode(payload, []))
    finally:
        if added and s_str in sys.path:
            sys.path.remove(s_str)


def decode_risum_bytes(raw: bytes) -> Optional[Tuple[Dict[str, Any], List[bytes]]]:
    """Decodes `.risum` v0 binary bytes using optional risu-devkit (for roundtrip verification)."""
    scripts_dir = _find_risum_scripts_dir()
    if scripts_dir is None:
        return None
    s_str = str(scripts_dir)
    added = s_str not in sys.path
    if added:
        sys.path.insert(0, s_str)
    try:
        spec = importlib.util.spec_from_file_location("_loci_ext_risum_dec", scripts_dir / "risum.py")
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        main_bytes, assets = mod.decode(raw)
        return json.loads(main_bytes.decode("utf-8")), list(assets)
    finally:
        if added and s_str in sys.path:
            sys.path.remove(s_str)


def export_loci_module_charx(
    store: PersonaStore,
    dest_path: Path | str,
    *,
    companions: Optional[Sequence[Dict[str, Any]]] = None,
    risum_dest_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Exports the official Method of Loci RisuAI module as `.module.charx` (with embedded `module.risum`) and `.risum`."""
    comp_list = list(companions) if companions is not None else collect_companions_from_store(store)
    mod_dict = build_loci_module_dict(comp_list)
    card_json = build_module_charx_card_json(mod_dict)
    risum_bytes = encode_risum_bytes(mod_dict)

    out_path = Path(dest_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")

    clean_mod = {k: v for k, v in mod_dict.items() if not str(k).startswith("_")}
    with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("card.json", (json.dumps(card_json, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        if risum_bytes is not None:
            # RisuAI CharXImporter reads `module.risum` via `readModule()` to restore customModuleToggle & namespace
            zf.writestr("module.risum", risum_bytes)
        zf.writestr(
            "x_meta/loci_module.json",
            (json.dumps({"type": "risuModule", "module": clean_mod}, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
    tmp_path.replace(out_path)

    written_risum_path: Optional[str] = None
    if risum_bytes is not None:
        r_path = Path(risum_dest_path) if risum_dest_path else out_path.parent / "method_of_loci.risum"
        r_path.parent.mkdir(parents=True, exist_ok=True)
        r_tmp = r_path.with_suffix(r_path.suffix + ".tmp")
        r_tmp.write_bytes(risum_bytes)
        r_tmp.replace(r_path)
        written_risum_path = str(r_path)

    return {
        "ok": True,
        "namespace": MODULE_NAMESPACE,
        "version": MODULE_VERSION,
        "path": str(out_path),
        "risum_path": written_risum_path,
        "embedded_module_risum": risum_bytes is not None,
        "companion_order": list(mod_dict.get("_loci_companion_order") or []),
        "lorebook_count": len(mod_dict.get("lorebook") or []),
        "regex_count": len(mod_dict.get("regex") or []),
    }


__all__ = [
    "MODULE_NAME",
    "MODULE_NAMESPACE",
    "MODULE_VERSION",
    "STUDIO_SYNC_LABEL",
    "TOGGLE_COMPANION",
    "TOGGLE_ENABLED",
    "TOGGLE_HIDE_TAGS",
    "TOGGLE_OOC_MODE",
    "build_custom_module_toggle",
    "build_loci_module_dict",
    "build_module_charx_card_json",
    "build_module_lorebooks",
    "build_module_regex_scripts",
    "collect_companions_from_store",
    "decode_risum_bytes",
    "encode_risum_bytes",
    "export_loci_module_charx",
]
