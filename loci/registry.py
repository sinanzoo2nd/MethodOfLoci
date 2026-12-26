"""App-neutral Persona SSOT store, hot-reload registry, and prompt layer composer.

Directory SSOT layout (preferred):
    personas/
      config.json           # default_persona, shared_scope, addons.{<addon_id>: {...}}
      <id>/
        meta.json           # display_name, aliases, description, l0_summary, specialty, council_model, council_effort, targets, addon_meta
        prompt.md           # shared core persona prompt
        avatar.gif|png      # optional per-persona portrait (animated GIF or static PNG)
        addons/
          <addon_id>.md     # optional app-specific prompt addon

Fallback order for zero-config portability:
    1. personas/ directory
    2. legacy personas.json file
    3. personas.example/ template directory
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_PERSONAS_DIR = BASE_DIR / "personas"
DEFAULT_EXAMPLE_DIR = BASE_DIR / "personas.example"
DEFAULT_PERSONAS_PATH = BASE_DIR / "personas.json"
AVATAR_FILENAMES: Tuple[str, ...] = ("avatar.gif", "avatar.png")
SUPPORTED_IMAGE_EXTS: Tuple[str, ...] = (".gif", ".png", ".jpg", ".jpeg", ".webp", ".bmp")
VALID_COUNCIL_TIERS: Tuple[str, ...] = ("inherit", "pro", "flash", "flash_lite")
VALID_COUNCIL_MODELS: Tuple[str, ...] = VALID_COUNCIL_TIERS
DEFAULT_COUNCIL_MODEL = "inherit"
VALID_COUNCIL_EFFORTS: Tuple[str, ...] = ("auto", "none", "low", "medium", "high", "xhigh", "max")
DEFAULT_COUNCIL_EFFORT = "auto"
VALID_COUNCIL_MODES: Tuple[str, ...] = ("council", "casual")
DEFAULT_COUNCIL_MODE = "council"
VALID_COUNCIL_PROFILES: Tuple[str, ...] = ("alpha", "beta")
DEFAULT_COUNCIL_PROFILE = "alpha"
DEFAULT_COUNCIL_ROUNDS = 3
MIN_COUNCIL_ROUNDS = 1
MAX_COUNCIL_ROUNDS = 3
MAX_COUNCIL_PARTICIPANTS = 4
MAX_CASUAL_PARTICIPANTS = 5
VALID_CASUAL_EFFORTS: Tuple[str, ...] = ("auto", "low", "medium", "high")
DEFAULT_CASUAL_EFFORT_PREF = "auto"
DEFAULT_CASUAL_MAX_SPEAKERS_PREF = 3
MIN_CASUAL_MAX_SPEAKERS = 1
MAX_CASUAL_MAX_SPEAKERS = 4
DEFAULT_CASUAL_INJECT_MEMORY = False
DEFAULT_ROSTER_MAX_ENTRIES = 12
DEFAULT_ROSTER_MAX_CHARS = 240
DEFAULT_ROSTER_NAME_MAX_CHARS = 24
EXACT_MODEL_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9.]+)+$")
MODEL_EFFORT_SUFFIXES: Tuple[str, ...] = ("xhigh", "high", "medium", "low", "max", "none")
_ROSTER_FORBIDDEN_DELIMS_RE = re.compile(r"[\[\]<>,;|`]")
_ROSTER_WS_RE = re.compile(r"\s+")


def normalize_roster_visible(raw: Any) -> bool:
    """Parses optional `meta.json.roster_visible` (default True opt-out; exposure control only)."""
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(int(raw))
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("false", "0", "no", "off"):
            return False
        if val in ("true", "1", "yes", "on", ""):
            return True
    return True


def sanitize_roster_display_name(
    raw_name: Any,
    *,
    persona_id: str,
    max_chars: int = DEFAULT_ROSTER_NAME_MAX_CHARS,
) -> str:
    """Sanitizes a public `display_name` for deterministic prompt-roster inclusion.

    - Applies NFC normalization
    - Strips Unicode control (`Cc`) and format/bidi-override (`Cf`) characters
    - Strips structural delimiters (`[ ] < > , ; |` and backticks)
    - Collapses all whitespace/newlines into single ASCII spaces
    - Truncates to `max_chars` (default 24)
    - Falls back to `persona_id` when blank or generic `"assistant"`
    """
    s = unicodedata.normalize("NFC", str(raw_name or ""))
    filtered_chars: List[str] = []
    for ch in s:
        if ch in ("\r", "\n", "\t"):
            filtered_chars.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf"):
            continue
        filtered_chars.append(ch)
    s = "".join(filtered_chars)
    s = _ROSTER_FORBIDDEN_DELIMS_RE.sub(" ", s)
    s = _ROSTER_WS_RE.sub(" ", s).strip()
    cap = max(1, int(max_chars))
    if len(s) > cap:
        s = s[:cap].rstrip()
    if not s or s.lower() == "assistant":
        return str(persona_id or "").strip()
    return s


def max_participants_for_mode(mode: Optional[str]) -> int:
    """Returns participant cap per mode (`casual`=5, `council`=4)."""
    return MAX_CASUAL_PARTICIPANTS if str(mode or "").strip().lower() == "casual" else MAX_COUNCIL_PARTICIPANTS


def normalize_wakeup_exclude(raw: Any) -> List[str]:
    """Normalizes optional `wing` or `wing/room` blacklist paths from persona `meta.json`."""
    if not isinstance(raw, (list, tuple)):
        return []
    cleaned: List[str] = []
    seen = set()
    for item in raw:
        val = str(item or "").strip().lower().replace("\\", "/").strip("/")
        if not val or ".." in val or val.startswith("."):
            continue
        parts = [p.strip() for p in val.split("/") if p.strip()]
        if not parts or len(parts) > 2:
            continue
        canon = "/".join(parts)
        if canon not in seen:
            seen.add(canon)
            cleaned.append(canon)
            if len(cleaned) >= 32:
                break
    return cleaned


def is_council_tier(model: Optional[str]) -> bool:
    return str(model or "").strip().lower() in VALID_COUNCIL_TIERS


def normalize_council_model(raw: Optional[str], *, strict: bool = False) -> str:
    """Normalizes Persona Council model (`inherit`|`pro`|`flash`|`flash_lite` or exact slug like `gemini-4-neon-xhigh`)."""
    val = str(raw or "").strip().lower()
    if not val:
        return DEFAULT_COUNCIL_MODEL
    tier_norm = val.replace("-", "_").replace(" ", "_")
    if tier_norm in VALID_COUNCIL_TIERS:
        return tier_norm
    if EXACT_MODEL_ID_RE.match(val) and len(val) <= 96:
        return val
    if strict:
        raise ValueError(
            f"Unsupported council_model '{raw}'. Use a tier ({', '.join(VALID_COUNCIL_TIERS)}) "
            "or a hyphenated model ID (e.g. gemini-4-neon-xhigh, claude-opus-5-5)."
        )
    return DEFAULT_COUNCIL_MODEL


def normalize_council_effort(raw: Optional[str], *, strict: bool = False) -> str:
    """Normalizes Persona Council reasoning effort (`auto`|`none`|`low`|`medium`|`high`|`xhigh`|`max`)."""
    val = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not val or val == "default":
        return DEFAULT_COUNCIL_EFFORT
    if val in VALID_COUNCIL_EFFORTS:
        return val
    if strict:
        raise ValueError(
            f"Unsupported council_effort '{raw}'. Valid efforts: {', '.join(VALID_COUNCIL_EFFORTS)}"
        )
    return DEFAULT_COUNCIL_EFFORT


def split_model_effort_suffix(model_id: str) -> Tuple[str, str]:
    """Splits a suffixed model ID like `gemini-4-neon-xhigh` into `('gemini-4-neon', 'xhigh')`."""
    clean = str(model_id or "").strip().lower()
    for suffix in MODEL_EFFORT_SUFFIXES:
        token = f"-{suffix}"
        if clean.endswith(token) and len(clean) > len(token) + 2:
            return clean[: -len(token)], suffix
    return clean, ""


def normalize_council_mode(raw: Optional[str], *, strict: bool = False) -> str:
    """Normalizes Stage multi-persona mode (`council` = 원탁 회의 | `casual` = 티타임 · 일상 수다)."""
    val = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not val:
        return DEFAULT_COUNCIL_MODE
    if val in VALID_COUNCIL_MODES:
        return val
    if not strict:
        if val in ("roundtable", "debate", "원탁", "원탁_회의", "원탁회의"):
            return "council"
        if val in ("teatime", "tea_time", "chitchat", "chit_chat", "lounge", "banter", "티타임", "일상", "일상_수다", "수다"):
            return "casual"
        return DEFAULT_COUNCIL_MODE
    raise ValueError(
        f"Unsupported council mode '{raw}'. Valid modes: {', '.join(VALID_COUNCIL_MODES)}"
    )


def normalize_casual_effort_pref(raw: Optional[str], *, strict: bool = False) -> str:
    """Normalizes Stage casual-mode reasoning effort preference (`auto`|`low`|`medium`|`high`)."""
    val = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not val or val == "default":
        return DEFAULT_CASUAL_EFFORT_PREF
    if val in VALID_CASUAL_EFFORTS:
        return val
    if strict:
        raise ValueError(
            f"Unsupported casual_effort '{raw}'. Valid values: {', '.join(VALID_CASUAL_EFFORTS)}"
        )
    return DEFAULT_CASUAL_EFFORT_PREF


def normalize_council_profile(raw: Optional[str], *, strict: bool = False) -> str:
    """Normalizes experimental council profile (`alpha` baseline | `beta` P0 pilot)."""
    val = str(raw or "").strip().lower()
    if not val:
        return DEFAULT_COUNCIL_PROFILE
    if val in VALID_COUNCIL_PROFILES:
        return val
    if strict:
        raise ValueError(
            f"Unsupported council profile '{raw}'. Valid profiles: {', '.join(VALID_COUNCIL_PROFILES)}"
        )
    return DEFAULT_COUNCIL_PROFILE


def normalize_council_prefs(
    raw: Any,
    *,
    valid_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Normalizes Stage council remote preferences persisted in `personas/config.json -> council`."""
    src = raw if isinstance(raw, dict) else {}
    enabled = bool(src.get("enabled", False))
    mode = normalize_council_mode(src.get("mode"), strict=False)
    try:
        rounds = int(src.get("rounds", DEFAULT_COUNCIL_ROUNDS))
    except (TypeError, ValueError):
        rounds = DEFAULT_COUNCIL_ROUNDS
    rounds = max(MIN_COUNCIL_ROUNDS, min(MAX_COUNCIL_ROUNDS, rounds))

    casual_effort = normalize_casual_effort_pref(src.get("casual_effort"), strict=False)
    raw_max_sp = src.get("casual_max_speakers", DEFAULT_CASUAL_MAX_SPEAKERS_PREF)
    if isinstance(raw_max_sp, bool):
        casual_max_speakers = DEFAULT_CASUAL_MAX_SPEAKERS_PREF
    else:
        try:
            casual_max_speakers = int(raw_max_sp)
        except (TypeError, ValueError):
            casual_max_speakers = DEFAULT_CASUAL_MAX_SPEAKERS_PREF
    casual_max_speakers = max(MIN_CASUAL_MAX_SPEAKERS, min(MAX_CASUAL_MAX_SPEAKERS, casual_max_speakers))

    mode_cap = max_participants_for_mode(mode)
    inject_memory = bool(src.get("inject_memory", DEFAULT_CASUAL_INJECT_MEMORY))
    profile = normalize_council_profile(src.get("profile"), strict=False)
    raw_personas = src.get("personas")
    cleaned: List[str] = []
    if isinstance(raw_personas, (list, tuple)):
        seen = set()
        valid_set = set(valid_ids) if valid_ids is not None else None
        for item in raw_personas:
            pid = slugify_persona_id(str(item or ""))
            if not pid or pid == "default" or pid in seen:
                continue
            if valid_set is not None and pid not in valid_set:
                continue
            seen.add(pid)
            cleaned.append(pid)
            if len(cleaned) >= mode_cap:
                break

    out: Dict[str, Any] = {
        "enabled": enabled,
        "mode": mode,
        "personas": cleaned,
        "rounds": rounds,
        "casual_effort": casual_effort,
        "casual_max_speakers": casual_max_speakers,
        "inject_memory": inject_memory,
        "profile": profile,
    }
    if isinstance(src.get("updated_at"), (int, float)) and float(src["updated_at"]) > 0:
        out["updated_at"] = round(float(src["updated_at"]), 3)
    return out


def _is_standalone_opaque_gif(path: Path, expected_size: int) -> bool:
    """Checks if a GIF already matches target size and has full-frame opaque frames for Tkinter."""
    try:
        from PIL import Image
    except ImportError:
        return True
    try:
        with Image.open(path) as im:
            if im.size != (expected_size, expected_size):
                return False
            n_frames = getattr(im, "n_frames", 1)
            for idx in range(n_frames):
                im.seek(idx)
                if "transparency" in im.info:
                    return False
                if getattr(im, "tile", None):
                    ext = im.tile[0][1]
                    if ext != (0, 0, expected_size, expected_size):
                        return False
            return True
    except Exception:
        return False


def _center_square_crop(im: Any) -> Any:
    w, h = im.size
    if w == h:
        return im
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    return im.crop((left, top, left + side, top + side))


def _normalize_key(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def slugify_persona_id(raw: str) -> str:
    cleaned = re.sub(r"^persona:", "", str(raw or "").strip().lower())
    cleaned = re.sub(r"[^a-z0-9가-힣_-]+", "_", cleaned).strip("_")
    return cleaned or "default"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        last_err: Optional[OSError] = None
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.005 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _extract_addon_meta(raw_meta: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Reads generic per-addon metadata from `meta.json -> addon_meta`."""
    out: Dict[str, Dict[str, Any]] = {}
    raw_am = raw_meta.get("addon_meta")
    if isinstance(raw_am, dict):
        for aid, vals in raw_am.items():
            if isinstance(vals, dict):
                out[str(aid)] = dict(vals)
    return out


def _normalize_config(raw_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Normalizes config.json to the v3 app-neutral `addons` schema."""
    cfg: Dict[str, Any] = {
        "version": 3,
        "default_persona": "assistant",
        "shared_scope": "shared",
        "addons": {},
    }
    cfg.update({k: v for k, v in raw_cfg.items() if k not in ("addons", "sync_targets")})
    cfg["version"] = 3

    addons_map: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw_cfg.get("addons"), dict):
        for aid, aval in raw_cfg["addons"].items():
            if isinstance(aval, dict):
                addons_map[str(aid)] = dict(aval)

    cfg["addons"] = addons_map
    cfg["council"] = normalize_council_prefs(raw_cfg.get("council"))
    return cfg


class PersonaRegistry:
    """Loads persona metadata with mtime-based hot reload and strict scope resolution."""

    def __init__(
        self,
        personas_path: Path | str = DEFAULT_PERSONAS_PATH,
        personas_dir: Optional[Path | str] = None,
    ) -> None:
        self.personas_path = Path(personas_path)
        if personas_dir is not None:
            self.personas_dir = Path(personas_dir)
        elif self.personas_path.is_dir():
            self.personas_dir = self.personas_path
            self.personas_path = self.personas_dir.parent / "personas.json"
        else:
            self.personas_dir = self.personas_path.parent / "personas"
        self.example_dir = self.personas_dir.parent / "personas.example"
        self._sig: Tuple[Any, ...] = ()
        self.data: Dict[str, Any] = {}
        self.reload(force=True)

    def _compute_signature(self) -> Tuple[Any, ...]:
        sig_items: List[Any] = []
        active_dir = self._active_ssot_dir()
        if active_dir is not None:
            sig_items.append(("dir", str(active_dir)))
            cfg = active_dir / "config.json"
            if cfg.exists():
                sig_items.append(("cfg", cfg.stat().st_mtime_ns))
            try:
                for child in sorted(active_dir.iterdir()):
                    if child.is_dir() and not child.name.startswith("."):
                        meta = child / "meta.json"
                        if meta.exists():
                            sig_items.append((child.name, meta.stat().st_mtime_ns))
            except OSError:
                pass
        elif self.personas_path.exists():
            sig_items.append(("file", str(self.personas_path), self.personas_path.stat().st_mtime_ns))
        return tuple(sig_items)

    def _active_ssot_dir(self) -> Optional[Path]:
        if self.personas_dir.is_dir() and any(
            p.is_dir() and (p / "meta.json").exists() for p in self.personas_dir.iterdir()
        ):
            return self.personas_dir
        if not self.personas_path.exists() and self.example_dir.is_dir():
            return self.example_dir
        return None

    def reload(self, *, force: bool = False) -> bool:
        sig = self._compute_signature()
        if not force and sig == self._sig and self.data:
            return False
        self._sig = sig
        self.data = self._load_data()
        return True

    def _load_data(self) -> Dict[str, Any]:
        base: Dict[str, Any] = {
            "version": 3,
            "default_persona": "assistant",
            "shared_scope": "shared",
            "addons": {},
            "personas": {},
        }

        active_dir = self._active_ssot_dir()
        if active_dir is not None:
            cfg_path = active_dir / "config.json"
            if cfg_path.exists():
                try:
                    loaded_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_cfg, dict):
                        base.update(_normalize_config(loaded_cfg))
                except Exception:
                    pass
            personas: Dict[str, Dict[str, Any]] = {}
            for child in sorted(active_dir.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                meta_path = child / "meta.json"
                if not meta_path.exists():
                    continue
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        pid = slugify_persona_id(meta.get("id") or child.name)
                        meta["id"] = pid
                        meta["specialty"] = str(meta.get("specialty") or "").strip()
                        meta["council_model"] = normalize_council_model(meta.get("council_model"), strict=False)
                        meta["council_effort"] = normalize_council_effort(meta.get("council_effort"), strict=False)
                        meta["roster_visible"] = normalize_roster_visible(meta.get("roster_visible"))
                        meta["addon_meta"] = _extract_addon_meta(meta)
                        personas[pid] = meta
                except Exception:
                    continue
            base["personas"] = personas
            if personas and base.get("default_persona") not in personas:
                base["default_persona"] = next(iter(personas.keys()))
            return base

        # Fallback to legacy personas.json
        try:
            if self.personas_path.exists():
                loaded = json.loads(self.personas_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    base.update(loaded)
                    return base
        except Exception:
            pass

        base["personas"] = {
            "assistant": {
                "id": "assistant",
                "display_name": "Assistant",
                "aliases": ["assistant", "default"],
                "addon_meta": {},
            }
        }
        return base

    @property
    def default_persona(self) -> str:
        self.reload()
        env_default = os.environ.get("LOCI_DEFAULT_PERSONA", "").strip()
        if env_default:
            return self.resolve_persona_id(env_default)
        return str(self.data.get("default_persona") or "assistant")

    @property
    def shared_scope(self) -> str:
        self.reload()
        return str(self.data.get("shared_scope") or "shared")

    def resolve_persona_id(self, value: Optional[str]) -> str:
        self.reload()
        if not value or not str(value).strip():
            env_default = os.environ.get("LOCI_DEFAULT_PERSONA", "").strip()
            if env_default:
                value = env_default
            else:
                return str(self.data.get("default_persona") or "assistant")
        raw = str(value).strip()
        stripped = raw[8:].strip() if raw.lower().startswith("persona:") else raw
        norm = _normalize_key(stripped)
        shared = str(self.data.get("shared_scope") or "shared")
        if norm in ("shared", "common", "public"):
            return shared

        personas = self.data.get("personas") or {}
        for pid, meta in personas.items():
            if _normalize_key(pid) == norm:
                return pid
            if isinstance(meta, dict):
                disp = meta.get("display_name")
                if disp and _normalize_key(disp) == norm:
                    return pid
                for alias in meta.get("aliases") or []:
                    if _normalize_key(alias) == norm:
                        return pid
                # Match any addon-specific export key dynamically
                addon_meta = _extract_addon_meta(meta)
                for vals in addon_meta.values():
                    for kname in ("export_key", "key", "name"):
                        val = vals.get(kname)
                        if val and _normalize_key(val) == norm:
                            return pid

        return slugify_persona_id(stripped)

    def display_name_for(self, persona_or_scope: Optional[str]) -> str:
        self.reload()
        scope = self.to_scope(persona_or_scope)
        if scope == self.shared_scope:
            return "공용 프로필"
        pid = scope[8:] if scope.startswith("persona:") else scope
        meta = (self.data.get("personas") or {}).get(pid)
        if isinstance(meta, dict) and meta.get("display_name"):
            return str(meta["display_name"])
        return pid

    def to_scope(self, persona_or_scope: Optional[str]) -> str:
        self.reload()
        raw = str(persona_or_scope or "").strip()
        if not raw:
            return f"persona:{self.default_persona}"
        if raw.lower() in ("shared", "common", "public"):
            return self.shared_scope
        # Isolated external-app scopes (e.g. `app:risuai/char:elf`) stay outside `persona:*` and `shared`
        if raw.lower().startswith("app:") and re.match(r"^app:[A-Za-z0-9._:/-]{1,120}$", raw):
            return raw.lower()
        pid = self.resolve_persona_id(raw)
        return self.shared_scope if pid == self.shared_scope else f"persona:{pid}"

    def allowed_scopes(self, persona: Optional[str], scope_mode: str = "default") -> List[str]:
        self.reload()
        pid = self.resolve_persona_id(persona)
        if pid == self.shared_scope or scope_mode == "shared":
            return [self.shared_scope]
        p_scope = f"persona:{pid}"
        if scope_mode == "private":
            return [p_scope]
        return [self.shared_scope, p_scope]

    def list_personas(self) -> Dict[str, Dict[str, Any]]:
        self.reload()
        personas = self.data.get("personas") or {}
        return {k: dict(v) for k, v in personas.items() if isinstance(v, dict)}

    def format_registered_roster(
        self,
        *,
        max_entries: int = DEFAULT_ROSTER_MAX_ENTRIES,
        max_chars: int = DEFAULT_ROSTER_MAX_CHARS,
        name_max_chars: int = DEFAULT_ROSTER_NAME_MAX_CHARS,
        include_note: bool = True,
    ) -> str:
        """Builds a byte-deterministic, neutral, relationship-free persona roster block.

        - Includes only personas with `roster_visible=True` (default opt-out).
        - Emits identical bytes regardless of active persona (zero self-exclusion / self-markers).
        - Returns empty string when fewer than 2 visible personas are registered (0-byte solo overhead).
        - Sorts strictly by ASCII/UTF-8 `id` ascending and applies dual caps (`max_entries`, `max_chars`).
        - Reads strictly public metadata (`id`, `display_name`, `roster_visible`) — never prompts/memories.
        """
        personas = self.list_personas()
        visible_pairs: List[Tuple[str, str]] = []
        for pid in sorted(personas.keys(), key=lambda x: str(x).encode("utf-8")):
            meta = personas[pid]
            if not normalize_roster_visible(meta.get("roster_visible")):
                continue
            clean_label = sanitize_roster_display_name(
                meta.get("display_name"),
                persona_id=pid,
                max_chars=name_max_chars,
            )
            visible_pairs.append((pid, clean_label))

        total = len(visible_pairs)
        if total < 2:
            return ""

        # Disambiguate colliding sanitized display names (case-insensitive) by appending `(id)`
        label_counts: Dict[str, int] = {}
        for _pid, lbl in visible_pairs:
            key = lbl.lower()
            label_counts[key] = label_counts.get(key, 0) + 1
        rendered_items = [
            f"{lbl} ({pid})" if (label_counts[lbl.lower()] > 1 and lbl.lower() != pid.lower()) else lbl
            for pid, lbl in visible_pairs
        ]

        entry_cap = max(1, int(max_entries))
        char_cap = max(40, int(max_chars))
        header = f"[REGISTERED PERSONAS (total={total})]"
        note_line = (
            "Distinct palace entries; do not invent unrecorded relationships or familiarity."
            if include_note
            else ""
        )

        # Dual cap: entry count + character budget for the header and roster list line
        chosen: List[str] = []
        for item in rendered_items[:entry_cap]:
            candidate_list = ", ".join(chosen + [item])
            projected_len = len(header) + 1 + len(candidate_list) + 28
            if chosen and projected_len > char_cap:
                break
            chosen.append(item)

        shown = len(chosen)
        list_line = ", ".join(chosen)
        if shown < total:
            list_line = f"{list_line} (showing first {shown} of {total})"
        lines = [header, list_line]
        if note_line:
            lines.append(note_line)
        return "\n".join(lines)


class PersonaStore:
    """App-neutral CRUD & prompt-layer manager for the `personas/` SSOT directory."""

    def __init__(self, personas_dir: Path | str = DEFAULT_PERSONAS_DIR) -> None:
        self.personas_dir = Path(personas_dir)
        self.config_path = self.personas_dir / "config.json"

    def ensure_initialized(self, *, bootstrap_example: bool = True) -> None:
        self.personas_dir.mkdir(parents=True, exist_ok=True)
        if not self.config_path.exists():
            example_dir = self.personas_dir.parent / "personas.example"
            if bootstrap_example and not self.list_ids() and example_dir.is_dir():
                self._bootstrap_from_example(example_dir)
                if self.config_path.exists():
                    return
            _atomic_write_json(
                self.config_path,
                {
                    "version": 3,
                    "default_persona": "assistant",
                    "shared_scope": "shared",
                    "addons": {},
                },
            )

    def _bootstrap_from_example(self, example_dir: Path) -> None:
        """Seeds a brand-new empty personas/ folder from personas.example/ on first run."""
        ex_cfg = example_dir / "config.json"
        if ex_cfg.is_file():
            try:
                loaded = json.loads(ex_cfg.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    _atomic_write_json(self.config_path, _normalize_config(loaded))
            except Exception:
                pass
        for child in sorted(example_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if not (child / "meta.json").is_file():
                continue
            dest = self.personas_dir / child.name
            if not dest.exists():
                shutil.copytree(child, dest)

    def load_config(self) -> Dict[str, Any]:
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return _normalize_config(loaded)
            except Exception:
                pass
        return _normalize_config({})

    def save_config(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        self.personas_dir.mkdir(parents=True, exist_ok=True)
        normalized = _normalize_config(cfg)
        _atomic_write_json(self.config_path, normalized)
        return normalized

    def get_addon_config(self, addon_id: str) -> Dict[str, Any]:
        cfg = self.load_config()
        val = (cfg.get("addons") or {}).get(addon_id)
        return dict(val) if isinstance(val, dict) else {}

    def set_addon_config(self, addon_id: str, values: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.load_config()
        cfg.setdefault("addons", {})[addon_id] = dict(values)
        self.save_config(cfg)
        return dict(values)

    def is_addon_enabled(self, addon_id: str) -> bool:
        """Returns global ON/OFF state for an addon (`personas/config.json -> addons.<id>.enabled`, default True)."""
        raw = self.get_addon_config(addon_id).get("enabled")
        if raw is None:
            return True
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        if isinstance(raw, str):
            return raw.strip().lower() not in ("false", "0", "off", "no", "disabled")
        return bool(raw)

    def set_addon_enabled(self, addon_id: str, enabled: bool) -> bool:
        """Updates only `addons.<id>.enabled` without overwriting other addon settings."""
        cfg = self.load_config()
        addons_map = cfg.setdefault("addons", {})
        cur = addons_map.get(addon_id)
        updated = dict(cur) if isinstance(cur, dict) else {}
        updated["enabled"] = bool(enabled)
        addons_map[addon_id] = updated
        self.save_config(cfg)
        return bool(enabled)

    def update_addon_configs(self, updates: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """Read-modify-write merge of specific keys into `addons.<id>` preserving sibling keys (e.g. `enabled`)."""
        cfg = self.load_config()
        addons_map = cfg.setdefault("addons", {})
        for aid, kv in updates.items():
            if not isinstance(kv, dict):
                continue
            cur = addons_map.get(aid)
            merged = dict(cur) if isinstance(cur, dict) else {}
            merged.update(kv)
            addons_map[str(aid)] = merged
        saved = self.save_config(cfg)
        return dict(saved.get("addons") or {})

    def set_default_persona(self, persona_id: str) -> str:
        pid = slugify_persona_id(persona_id)
        cfg = self.load_config()
        prev = str(cfg.get("default_persona") or "").strip()
        cfg["default_persona"] = pid
        if prev and prev != pid:
            cfg["last_switch"] = {
                "from": prev,
                "to": pid,
                "at": round(time.time(), 3),
            }
        self.save_config(cfg)
        return pid

    def get_council_prefs(self) -> Dict[str, Any]:
        """Returns normalized Stage council remote preferences filtered against existing personas."""
        cfg = self.load_config()
        valid_ids = self.list_ids()
        return normalize_council_prefs(cfg.get("council"), valid_ids=valid_ids)

    def set_council_prefs(
        self,
        *,
        enabled: Optional[bool] = None,
        mode: Optional[str] = None,
        personas: Optional[List[str]] = None,
        rounds: Optional[int] = None,
        casual_effort: Optional[str] = None,
        casual_max_speakers: Optional[int] = None,
        inject_memory: Optional[bool] = None,
        profile: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Updates and persists Stage council remote preferences in `personas/config.json`."""
        self.ensure_initialized()
        cfg = self.load_config()
        valid_ids = self.list_ids()
        cur = normalize_council_prefs(cfg.get("council"), valid_ids=valid_ids)
        next_raw: Dict[str, Any] = dict(cur)
        if enabled is not None:
            next_raw["enabled"] = bool(enabled)
        if mode is not None:
            next_raw["mode"] = normalize_council_mode(mode, strict=True)
        mode_cap = max_participants_for_mode(next_raw.get("mode"))
        if personas is not None:
            dedup_valid: List[str] = []
            seen_ids = set()
            valid_set = set(valid_ids)
            for item in personas:
                pid = slugify_persona_id(str(item or ""))
                if not pid or pid == "default" or pid in seen_ids or pid not in valid_set:
                    continue
                seen_ids.add(pid)
                dedup_valid.append(pid)
            if len(dedup_valid) > mode_cap:
                raise ValueError(
                    f"Persona {next_raw.get('mode')} mode allows at most {mode_cap} participants."
                )
            next_raw["personas"] = dedup_valid
        if rounds is not None:
            next_raw["rounds"] = rounds
        if casual_effort is not None:
            next_raw["casual_effort"] = normalize_casual_effort_pref(casual_effort, strict=True)
        if casual_max_speakers is not None:
            if isinstance(casual_max_speakers, bool):
                raise ValueError(
                    f"casual_max_speakers must be an integer between {MIN_CASUAL_MAX_SPEAKERS} and {MAX_CASUAL_MAX_SPEAKERS}."
                )
            try:
                sp_val = int(casual_max_speakers)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"casual_max_speakers must be an integer between {MIN_CASUAL_MAX_SPEAKERS} and {MAX_CASUAL_MAX_SPEAKERS}."
                ) from exc
            if sp_val < MIN_CASUAL_MAX_SPEAKERS or sp_val > MAX_CASUAL_MAX_SPEAKERS:
                raise ValueError(
                    f"casual_max_speakers must be between {MIN_CASUAL_MAX_SPEAKERS} and {MAX_CASUAL_MAX_SPEAKERS}."
                )
            next_raw["casual_max_speakers"] = sp_val
        if inject_memory is not None:
            next_raw["inject_memory"] = bool(inject_memory)
        if profile is not None:
            next_raw["profile"] = normalize_council_profile(profile, strict=True)
        next_raw["updated_at"] = round(time.time(), 3)
        normalized = normalize_council_prefs(next_raw, valid_ids=valid_ids)
        cfg["council"] = normalized
        self.save_config(cfg)
        return normalized

    def persona_dir(self, persona_id: str) -> Path:
        return self.personas_dir / slugify_persona_id(persona_id)

    def list_ids(self) -> List[str]:
        if not self.personas_dir.is_dir():
            return []
        ids: List[str] = []
        for child in sorted(self.personas_dir.iterdir()):
            if child.is_dir() and not child.name.startswith(".") and (child / "meta.json").exists():
                ids.append(child.name)
        return ids

    def get_persona(self, persona_id: str) -> Optional[Dict[str, Any]]:
        pid = slugify_persona_id(persona_id)
        pdir = self.persona_dir(pid)
        meta_path = pdir / "meta.json"
        if not meta_path.exists():
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        prompt_path = pdir / "prompt.md"
        prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else ""

        addons_prompts: Dict[str, str] = {}
        addons_dir = pdir / "addons"
        if addons_dir.is_dir():
            for af in sorted(addons_dir.glob("*.md")):
                addons_prompts[af.stem] = af.read_text(encoding="utf-8")

        avatar_path = self.get_avatar_path(pid)
        raw_visuals = meta.get("visuals")
        visuals_meta = dict(raw_visuals) if isinstance(raw_visuals, dict) else {}
        raw_relations = meta.get("relations")
        relations_meta: Dict[str, Dict[str, str]] = {}
        if isinstance(raw_relations, dict):
            for tid, entry in raw_relations.items():
                clean_tid = slugify_persona_id(str(tid or ""))
                if not clean_tid or clean_tid == "default":
                    continue
                if isinstance(entry, dict):
                    addr = str(entry.get("address_as") or entry.get("address") or "").strip()[:32]
                    note = str(entry.get("relation_note") or entry.get("note") or "").strip()[:40]
                    if addr or note:
                        relations_meta[clean_tid] = {"address_as": addr, "relation_note": note}
                elif isinstance(entry, str) and entry.strip():
                    relations_meta[clean_tid] = {"address_as": entry.strip()[:32], "relation_note": ""}
        raw_style_lint = meta.get("style_lint")
        style_lint_meta = dict(raw_style_lint) if isinstance(raw_style_lint, dict) else {}
        return {
            "id": pid,
            "display_name": str(meta.get("display_name") or pid),
            "aliases": list(meta.get("aliases") or [pid]),
            "description": str(meta.get("description") or ""),
            "l0_summary": str(meta.get("l0_summary") or ""),
            "specialty": str(meta.get("specialty") or "").strip(),
            "council_model": normalize_council_model(meta.get("council_model"), strict=False),
            "council_effort": normalize_council_effort(meta.get("council_effort"), strict=False),
            "targets": list(meta.get("targets") or ["loci_db"]),
            "addon_meta": _extract_addon_meta(meta),
            "visuals": visuals_meta,
            "relations": relations_meta,
            "style_lint": style_lint_meta,
            "wakeup_exclude": normalize_wakeup_exclude(meta.get("wakeup_exclude")),
            "roster_visible": normalize_roster_visible(meta.get("roster_visible")),
            "prompt": prompt,
            "addons": addons_prompts,
            "avatar_path": str(avatar_path) if avatar_path else "",
        }

    def get_avatar_path(self, persona_id: str) -> Optional[Path]:
        """Returns the persona's SSOT portrait file (`avatar.gif` preferred over `avatar.png`)."""
        pdir = self.persona_dir(persona_id)
        for fname in AVATAR_FILENAMES:
            cand = pdir / fname
            if cand.is_file():
                return cand
        return None

    def remove_avatar(self, persona_id: str) -> bool:
        """Removes any stored portrait file (`avatar.gif` / `avatar.png`) for the persona."""
        pdir = self.persona_dir(persona_id)
        removed = False
        for fname in AVATAR_FILENAMES:
            cand = pdir / fname
            if cand.is_file():
                cand.unlink()
                removed = True
        return removed

    def set_avatar(self, persona_id: str, source_path: Path | str, *, size: int = 168) -> Path:
        """Imports and normalizes a persona portrait into `personas/<id>/avatar.(gif|png)`."""
        src = Path(source_path)
        if not src.is_file():
            raise FileNotFoundError(f"Avatar source not found: {src}")
        ext = src.suffix.lower()
        if ext not in SUPPORTED_IMAGE_EXTS:
            raise ValueError(f"Unsupported avatar format '{ext}'. Supported: {', '.join(SUPPORTED_IMAGE_EXTS)}")

        pid = slugify_persona_id(persona_id)
        pdir = self.persona_dir(pid)
        pdir.mkdir(parents=True, exist_ok=True)

        target_name = "avatar.gif" if ext == ".gif" else "avatar.png"
        dest = pdir / target_name
        tmp = pdir / f".{target_name}.tmp"

        try:
            from PIL import Image
            has_pil = True
        except ImportError:
            has_pil = False

        if ext == ".gif":
            if src.resolve() == dest.resolve() and _is_standalone_opaque_gif(src, size):
                pass
            elif not has_pil or _is_standalone_opaque_gif(src, size):
                if src.resolve() != dest.resolve():
                    shutil.copy2(src, tmp)
                    os.replace(tmp, dest)
            else:
                # Composite delta/transparent GIF frames into standalone opaque square frames for Tkinter
                frames_out: List[Any] = []
                durations: List[int] = []
                with Image.open(src) as im:
                    n_frames = getattr(im, "n_frames", 1)
                    canvas = Image.new("RGBA", im.size, (16, 16, 16, 255))
                    prev_disposal = 0
                    for idx in range(n_frames):
                        im.seek(idx)
                        dur = int(im.info.get("duration") or 83)
                        durations.append(max(20, dur))
                        if prev_disposal == 2:
                            canvas = Image.new("RGBA", im.size, (16, 16, 16, 255))
                        frame_rgba = im.convert("RGBA")
                        canvas = Image.alpha_composite(canvas, frame_rgba)
                        sq = _center_square_crop(canvas.convert("RGB")).resize((size, size), Image.Resampling.LANCZOS)
                        frames_out.append(sq.quantize(colors=256, dither=Image.Dither.NONE))
                        prev_disposal = int(im.info.get("disposal", 0) or 0)
                if not frames_out:
                    raise ValueError(f"No readable frames in GIF: {src}")
                frames_out[0].save(
                    tmp,
                    format="GIF",
                    save_all=True,
                    append_images=frames_out[1:],
                    duration=durations,
                    loop=0,
                    disposal=2,
                    optimize=False,
                )
                os.replace(tmp, dest)
        else:
            if not has_pil:
                if ext != ".png":
                    raise ValueError("JPG/WEBP 변환에는 Pillow가 필요합니다. PNG 또는 GIF 파일을 선택하십시오.")
                if src.resolve() != dest.resolve():
                    shutil.copy2(src, tmp)
                    os.replace(tmp, dest)
            else:
                with Image.open(src) as im:
                    rgba = _center_square_crop(im.convert("RGBA"))
                    if rgba.size != (size, size):
                        rgba = rgba.resize((size, size), Image.Resampling.LANCZOS)
                    rgba.save(tmp, format="PNG")
                os.replace(tmp, dest)

        # Keep only one active portrait file per persona
        for fname in AVATAR_FILENAMES:
            if fname != target_name:
                other = pdir / fname
                if other.is_file():
                    other.unlink()
        return dest

    def export_avatar_png(self, persona_id: str, dest_path: Path | str) -> bool:
        """Exports the persona's avatar as a static PNG (for plugin logos). Returns False if none."""
        av = self.get_avatar_path(persona_id)
        if av is None:
            return False
        dst = Path(dest_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if av.suffix.lower() == ".png":
            shutil.copy2(av, dst)
            return True
        # Animated GIF: extract final representative frame when Pillow is available
        try:
            from PIL import Image
            with Image.open(av) as im:
                last_idx = max(0, getattr(im, "n_frames", 1) - 1)
                im.seek(last_idx)
                im.convert("RGBA").save(dst, format="PNG")
            return True
        except Exception:
            return False

    def list_all(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for pid in self.list_ids():
            p = self.get_persona(pid)
            if p is not None:
                items.append(p)
        return items

    def save_persona(
        self,
        *,
        persona_id: str,
        display_name: str,
        prompt: str = "",
        aliases: Optional[List[str]] = None,
        description: str = "",
        l0_summary: str = "",
        specialty: Optional[str] = None,
        council_model: Optional[str] = None,
        council_effort: Optional[str] = None,
        targets: Optional[List[str]] = None,
        addon_meta: Optional[Dict[str, Dict[str, Any]]] = None,
        addons: Optional[Dict[str, str]] = None,
        relations: Optional[Dict[str, Any]] = None,
        style_lint: Optional[Dict[str, Any]] = None,
        wakeup_exclude: Optional[List[str]] = None,
        roster_visible: Optional[bool] = None,
    ) -> Dict[str, Any]:
        self.ensure_initialized()
        pid = slugify_persona_id(persona_id)
        pdir = self.persona_dir(pid)
        pdir.mkdir(parents=True, exist_ok=True)

        existing = self.get_persona(pid)
        clean_name = str(display_name or pid).strip() or pid

        merged_addon_meta: Dict[str, Dict[str, Any]] = dict((existing or {}).get("addon_meta") or {})
        if addon_meta is not None:
            for aid, vals in addon_meta.items():
                if isinstance(vals, dict):
                    cleaned_vals = {k: str(v).strip() for k, v in vals.items() if str(v or "").strip()}
                    if cleaned_vals:
                        merged_addon_meta[str(aid)] = cleaned_vals
                    else:
                        merged_addon_meta.pop(str(aid), None)

        alias_pool: List[str] = [pid, clean_name]
        for vals in merged_addon_meta.values():
            for kname in ("export_key", "key"):
                if vals.get(kname):
                    alias_pool.append(str(vals[kname]))
        if aliases:
            alias_pool.extend(str(a).strip() for a in aliases if str(a).strip())

        dedup_aliases: List[str] = []
        seen = set()
        for a in alias_pool:
            key = _normalize_key(a)
            if key and key not in seen:
                seen.add(key)
                dedup_aliases.append(a)

        clean_targets = list(
            dict.fromkeys(targets if targets is not None else ((existing or {}).get("targets") or ["loci_db"]))
        )
        if "loci_db" not in clean_targets:
            clean_targets.insert(0, "loci_db")

        merged_visuals: Dict[str, Any] = dict((existing or {}).get("visuals") or {})
        raw_rel_src = relations if relations is not None else ((existing or {}).get("relations") or {})
        merged_relations: Dict[str, Dict[str, str]] = {}
        if isinstance(raw_rel_src, dict):
            for tid, entry in raw_rel_src.items():
                clean_tid = slugify_persona_id(str(tid or ""))
                if not clean_tid or clean_tid == "default":
                    continue
                if isinstance(entry, dict):
                    addr = str(entry.get("address_as") or entry.get("address") or "").strip()[:32]
                    note = str(entry.get("relation_note") or entry.get("note") or "").strip()[:40]
                    if addr or note:
                        merged_relations[clean_tid] = {"address_as": addr, "relation_note": note}
                elif isinstance(entry, str) and entry.strip():
                    merged_relations[clean_tid] = {"address_as": entry.strip()[:32], "relation_note": ""}
        merged_style_lint: Dict[str, Any] = dict(
            style_lint if style_lint is not None else ((existing or {}).get("style_lint") or {})
        )
        merged_wakeup_exclude: List[str] = normalize_wakeup_exclude(
            wakeup_exclude if wakeup_exclude is not None else (existing or {}).get("wakeup_exclude")
        )
        merged_roster_visible: bool = normalize_roster_visible(
            roster_visible if roster_visible is not None else (existing or {}).get("roster_visible")
        )
        clean_specialty = (
            str(specialty).strip()
            if specialty is not None
            else str((existing or {}).get("specialty") or "").strip()
        )
        clean_council_model = (
            normalize_council_model(council_model, strict=True)
            if council_model is not None
            else normalize_council_model((existing or {}).get("council_model"), strict=False)
        )
        clean_council_effort = (
            normalize_council_effort(council_effort, strict=True)
            if council_effort is not None
            else normalize_council_effort((existing or {}).get("council_effort"), strict=False)
        )
        meta = {
            "id": pid,
            "display_name": clean_name,
            "aliases": dedup_aliases,
            "description": str(description or "").strip(),
            "l0_summary": str(l0_summary or "").strip(),
            "specialty": clean_specialty,
            "council_model": clean_council_model,
            "council_effort": clean_council_effort,
            "targets": clean_targets,
            "addon_meta": merged_addon_meta,
        }
        if merged_visuals:
            meta["visuals"] = merged_visuals
        if merged_relations:
            meta["relations"] = merged_relations
        if merged_style_lint:
            meta["style_lint"] = merged_style_lint
        if merged_wakeup_exclude:
            meta["wakeup_exclude"] = merged_wakeup_exclude
        if not merged_roster_visible:
            meta["roster_visible"] = False
        _atomic_write_json(pdir / "meta.json", meta)
        _atomic_write_text(pdir / "prompt.md", str(prompt or "").rstrip() + ("\n" if str(prompt or "").strip() else ""))

        if addons is not None:
            addons_dir = pdir / "addons"
            addons_dir.mkdir(parents=True, exist_ok=True)
            for app_name, content in addons.items():
                app_slug = slugify_persona_id(app_name)
                addon_file = addons_dir / f"{app_slug}.md"
                text = str(content or "").strip()
                if text:
                    _atomic_write_text(addon_file, text + "\n")
                elif addon_file.exists():
                    addon_file.unlink()

        return self.get_persona(pid) or meta

    def update_persona_council_model(
        self,
        persona_id: str,
        *,
        council_model: Optional[str] = None,
        council_effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Strictly updates ONLY `council_model` and/or `council_effort` in `meta.json` atomically."""
        if council_model is None and council_effort is None:
            raise ValueError("At least one of council_model or council_effort is required.")
        self.ensure_initialized()
        pid = slugify_persona_id(persona_id)
        if not pid:
            raise ValueError("persona_id is required.")
        meta_path = self.persona_dir(pid) / "meta.json"
        if not meta_path.is_file():
            raise KeyError(f"Persona '{pid}' not found.")

        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Corrupt meta.json for persona '{pid}'.")

        if council_model is not None:
            raw["council_model"] = normalize_council_model(council_model, strict=True)
        if council_effort is not None:
            raw["council_effort"] = normalize_council_effort(council_effort, strict=True)
        _atomic_write_json(meta_path, raw)
        return {
            "ok": True,
            "persona_id": pid,
            "council_model": normalize_council_model(raw.get("council_model"), strict=False),
            "council_effort": normalize_council_effort(raw.get("council_effort"), strict=False),
        }

    def delete_persona(self, persona_id: str) -> bool:
        pid = slugify_persona_id(persona_id)
        pdir = self.persona_dir(pid)
        if not pdir.is_dir():
            return False
        shutil.rmtree(pdir)
        cfg = self.load_config()
        cfg_dirty = False
        if cfg.get("default_persona") == pid:
            remaining = self.list_ids()
            cfg["default_persona"] = remaining[0] if remaining else "assistant"
            cfg_dirty = True
        council_cfg = cfg.get("council")
        if isinstance(council_cfg, dict) and isinstance(council_cfg.get("personas"), list):
            filtered = [p for p in council_cfg["personas"] if slugify_persona_id(str(p)) != pid]
            if len(filtered) != len(council_cfg["personas"]):
                council_cfg["personas"] = filtered
                cfg_dirty = True
        # Clean up any legacy sidecar.live2d_paths reference for deleted persona
        sidecar_cfg = cfg.get("sidecar")
        if isinstance(sidecar_cfg, dict) and isinstance(sidecar_cfg.get("live2d_paths"), dict):
            l2d_map = sidecar_cfg["live2d_paths"]
            stale = [k for k in list(l2d_map.keys()) if slugify_persona_id(k) == pid]
            if stale:
                for k in stale:
                    l2d_map.pop(k, None)
                if not l2d_map:
                    sidecar_cfg.pop("live2d_paths", None)
                if not sidecar_cfg:
                    cfg.pop("sidecar", None)
                cfg_dirty = True
        if cfg_dirty:
            self.save_config(cfg)
        return True

    def compose_prompt(self, persona_id: str, addon_id: Optional[str] = None) -> str:
        """Composes core prompt.md + optional addon-specific prompt layer."""
        record = self.get_persona(persona_id)
        if not record:
            raise ValueError(f"Persona '{persona_id}' not found")
        parts: List[str] = []
        core = record["prompt"].strip()
        if core:
            parts.append(core)
        if addon_id:
            app_key = slugify_persona_id(addon_id)
            addon = (record.get("addons") or {}).get(app_key, "").strip()
            if addon:
                parts.append(addon)
        return "\n\n".join(parts)
