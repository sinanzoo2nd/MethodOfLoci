"""Deprecated Character Card V3 (`.charx`) one-way SSOT exporter for Method of Loci companions.

Superseded in v2.0.0 by the unified Plugin + Module dynamic injection architecture.
Kept as a DeprecationWarning compatibility stub throughout v4.x and scheduled for
removal in v5.0.0.
"""

from __future__ import annotations

import json
import time
import warnings
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from loci.registry import PersonaStore, slugify_persona_id

CCV3_SPEC = "chara_card_v3"
CCV3_SPEC_VERSION = "3.0"
LOCI_CARD_SCHEMA = "method-of-loci/v1"


def _warn_deprecated(symbol: str) -> None:
    warnings.warn(
        f"addons.risuai.card_exporter.{symbol} is deprecated since v2.0.0 and will be removed in v5.0.0; "
        "use the unified Plugin + Module dynamic injection workflow instead.",
        DeprecationWarning,
        stacklevel=3,
    )


def _guess_asset_ext(path: Path) -> str:
    ext = path.suffix.lower().lstrip(".")
    if ext in ("png", "webp", "jpg", "jpeg", "gif"):
        return "jpg" if ext == "jpeg" else ext
    return "png"


def build_ccv3_card_json(
    *,
    persona_id: str,
    display_name: str,
    prompt_text: str,
    description: str = "",
    first_message: str = "",
    creator_notes: str = "",
    specialty: str = "",
    aliases: Optional[List[str]] = None,
    avatar_ext: Optional[str] = None,
) -> Dict[str, Any]:
    """Builds a standards-compliant Character Card V3 JSON dictionary for one Loci companion."""
    _warn_deprecated("build_ccv3_card_json")
    pid = slugify_persona_id(persona_id)
    if not pid:
        raise ValueError("persona_id is required")
    name = str(display_name or pid).strip() or pid
    now_ts = int(time.time())

    assets: List[Dict[str, str]] = []
    if avatar_ext:
        clean_ext = str(avatar_ext).lower().lstrip(".") or "png"
        # Preserve RisuAI's exact `embeded://` URI prefix (verified against characterCards.ts)
        assets.append(
            {
                "type": "icon",
                "uri": f"embeded://assets/icon/image/main.{clean_ext}",
                "name": "main",
                "ext": clean_ext,
            }
        )

    tags = ["method-of-loci", f"loci-companion:{pid}"]
    if specialty:
        tags.append(str(specialty).strip()[:40])

    default_vars = f"loci_card_companion_id={pid}\nloci_card_schema={LOCI_CARD_SCHEMA}"
    notes = (
        str(creator_notes or "").strip()
        or f"Exported from Method of Loci SSOT (companion_id={pid}). Live memory syncs bidirectionally via Local HTTP Hub."
    )
    greeting = (
        str(first_message or "").strip()
        or f"{name}입니다. 기억의 궁전과 연결되었습니다."
    )

    return {
        "spec": CCV3_SPEC,
        "spec_version": CCV3_SPEC_VERSION,
        "data": {
            "name": name,
            "description": str(prompt_text or description or "").strip(),
            "personality": str(description or specialty or "").strip(),
            "scenario": "",
            "first_mes": greeting,
            "mes_example": "",
            "creator_notes": notes,
            "system_prompt": "",
            "post_history_instructions": "",
            "alternate_greetings": [],
            "tags": tags,
            "creator": "Method of Loci",
            "character_version": "1.0.0",
            "nickname": name,
            "creation_date": now_ts,
            "modification_date": now_ts,
            "assets": assets,
            "extensions": {
                "loci": {
                    "schema": LOCI_CARD_SCHEMA,
                    "companion_id": pid,
                    "display_name": name,
                    "aliases": list(aliases or []),
                },
                "risuai": {
                    "defaultVariables": default_vars,
                    "customScripts": [],
                    "triggerscript": [],
                    "lowLevelAccess": False,
                },
            },
        },
    }


def export_persona_charx(
    store: PersonaStore,
    persona_id: str,
    dest_path: Path | str,
    *,
    addon_id: str = "risuai",
) -> Dict[str, Any]:
    """Exports one Method of Loci persona as a Character Card V3 `.charx` archive."""
    _warn_deprecated("export_persona_charx")
    rec = store.get_persona(persona_id)
    if not rec:
        raise ValueError(f"Persona '{persona_id}' not found")

    pid = rec["id"]
    addon_meta = dict((rec.get("addon_meta") or {}).get(addon_id) or {})
    prompt_text = store.compose_prompt(pid, addon_id)
    avatar_path = store.get_avatar_path(pid)
    avatar_ext: Optional[str] = None
    avatar_bytes: Optional[bytes] = None
    if avatar_path is not None and avatar_path.is_file():
        avatar_ext = _guess_asset_ext(avatar_path)
        avatar_bytes = avatar_path.read_bytes()

    card_obj = build_ccv3_card_json(
        persona_id=pid,
        display_name=str(rec.get("display_name") or pid),
        prompt_text=prompt_text,
        description=str(rec.get("description") or ""),
        first_message=str(addon_meta.get("first_message") or ""),
        creator_notes=str(addon_meta.get("creator_notes") or ""),
        specialty=str(rec.get("specialty") or ""),
        aliases=list(rec.get("aliases") or []),
        avatar_ext=avatar_ext,
    )

    out_path = Path(dest_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")

    card_bytes = (json.dumps(card_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("card.json", card_bytes)
        if avatar_bytes is not None and avatar_ext:
            zf.writestr(f"assets/icon/image/main.{avatar_ext}", avatar_bytes)
    tmp_path.replace(out_path)

    return {
        "ok": True,
        "persona_id": pid,
        "path": str(out_path),
        "has_avatar": avatar_bytes is not None,
        "companion_id": pid,
    }


def read_ccv3_card_from_charx(charx_path: Path | str) -> Tuple[Dict[str, Any], List[str]]:
    """Reads `card.json` and member list from a `.charx` archive (for tests & verification)."""
    with zipfile.ZipFile(Path(charx_path), mode="r") as zf:
        names = zf.namelist()
        card = json.loads(zf.read("card.json").decode("utf-8"))
    return card, names


__all__ = [
    "CCV3_SPEC",
    "CCV3_SPEC_VERSION",
    "LOCI_CARD_SCHEMA",
    "build_ccv3_card_json",
    "export_persona_charx",
    "read_ccv3_card_from_charx",
]
