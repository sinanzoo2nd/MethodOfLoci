"""Core volatile live mood & pose state store for Method of Loci personas.

Stores per-persona real-time conversation mood signals in `data/persona_mood.json`
using atomic `os.replace` writes and mtime-friendly lightweight reads.
Zero external dependencies (Python stdlib only), zero hooks, zero reasoning text.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .registry import _atomic_write_json, slugify_persona_id
from .storage import DEFAULT_DB_PATH

DEFAULT_MOOD_PATH = DEFAULT_DB_PATH.parent / "persona_mood.json"
DEFAULT_MOOD_TTL_SEC = 120.0
MAX_MOOD_TTL_SEC = 3600.0

CANONICAL_MOODS: Tuple[str, ...] = (
    "default",
    "smug",
    "scorn",
    "happy_closed",
    "flustered",
    "annoyed",
    "serious",
    "dead_eyes",
    "teasing",
    "shocked",
    "gentle",
)

MOOD_ALIASES: Dict[str, str] = {
    "neutral": "default",
    "idle": "default",
    "normal": "default",
    "reset": "default",
    "calm": "default",
    "confident": "smug",
    "smirk": "smug",
    "proud": "smug",
    "arrogant": "smug",
    "half_lid": "scorn",
    "jitome": "scorn",
    "disdain": "scorn",
    "unimpressed": "scorn",
    "cold": "scorn",
    "happy": "happy_closed",
    "smile": "happy_closed",
    "joy": "happy_closed",
    "bliss": "happy_closed",
    "headpat": "happy_closed",
    "embarrassed": "flustered",
    "shy": "flustered",
    "blush": "flustered",
    "tsundere": "flustered",
    "angry": "annoyed",
    "pout": "annoyed",
    "grumpy": "annoyed",
    "irritated": "annoyed",
    "mad": "annoyed",
    "focused": "serious",
    "thinking": "serious",
    "analyzing": "serious",
    "work": "serious",
    "dead": "dead_eyes",
    "disbelief": "dead_eyes",
    "exhausted": "dead_eyes",
    "drained": "dead_eyes",
    "playful": "teasing",
    "wink": "teasing",
    "mischief": "teasing",
    "blep": "teasing",
    "surprised": "shocked",
    "startled": "shocked",
    "gasp": "shocked",
    "panic": "shocked",
    "caring": "gentle",
    "warm": "gentle",
    "worried": "gentle",
    "comfort": "gentle",
    "kind": "gentle",
}

CANONICAL_POSES: Tuple[str, ...] = (
    "",
    "default",
    "arms_crossed",
    "hands_on_hips",
    "thinking",
)

POSE_ALIASES: Dict[str, str] = {
    "auto": "",
    "none": "",
    "idle": "default",
    "clasp": "default",
    "crossed": "arms_crossed",
    "cross": "arms_crossed",
    "hips": "hands_on_hips",
    "akimbo": "hands_on_hips",
    "lecture": "hands_on_hips",
    "tablet": "thinking",
    "analyze": "thinking",
    "pad": "thinking",
}

VALID_FX: Tuple[str, ...] = ("gloom", "sweat", "anger", "sparkle")


def normalize_mood(raw: Optional[str]) -> str:
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not key:
        return "default"
    if key in CANONICAL_MOODS:
        return key
    if key in MOOD_ALIASES:
        return MOOD_ALIASES[key]
    raise ValueError(
        f"Unsupported mood '{raw}'. Valid moods: {', '.join(CANONICAL_MOODS)}"
    )


def normalize_pose(raw: Optional[str]) -> str:
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not key:
        return ""
    if key in CANONICAL_POSES:
        return key
    if key in POSE_ALIASES:
        return POSE_ALIASES[key]
    raise ValueError(
        f"Unsupported pose '{raw}'. Valid poses: auto, default, arms_crossed, hands_on_hips, thinking"
    )


def normalize_fx(raw: Optional[Any]) -> Optional[List[str]]:
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [x.strip().lower() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(x or "").strip().lower() for x in raw if str(x or "").strip()]
    else:
        return None
    return [x for x in dict.fromkeys(items) if x in VALID_FX]


class PersonaMoodStore:
    """Thread-safe, process-safe volatile mood state store (`data/persona_mood.json`)."""

    def __init__(self, mood_path: Path | str = DEFAULT_MOOD_PATH) -> None:
        self.mood_path = Path(mood_path)

    def _load_raw(self) -> Dict[str, Any]:
        if not self.mood_path.is_file():
            return {"version": 1, "personas": {}}
        try:
            data = json.loads(self.mood_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("personas"), dict):
                return data
        except Exception:
            pass
        return {"version": 1, "personas": {}}

    def set_mood(
        self,
        persona_id: str,
        mood: str,
        *,
        pose: Optional[str] = None,
        fx: Optional[Any] = None,
        ttl_seconds: Optional[float] = DEFAULT_MOOD_TTL_SEC,
        source: str = "agent",
    ) -> Dict[str, Any]:
        pid = slugify_persona_id(persona_id)
        norm_mood = normalize_mood(mood)
        norm_pose = normalize_pose(pose)
        norm_fx = normalize_fx(fx)
        now = time.time()

        data = self._load_raw()
        personas = data.setdefault("personas", {})

        if norm_mood == "default" and not norm_pose and not norm_fx:
            personas.pop(pid, None)
            _atomic_write_json(self.mood_path, data)
            return {
                "ok": True,
                "active": False,
                "persona_id": pid,
                "mood": "default",
                "pose": "",
                "fx": None,
                "source": source,
                "updated_at": round(now, 3),
                "expires_at": None,
            }

        ttl = DEFAULT_MOOD_TTL_SEC if ttl_seconds is None else float(ttl_seconds)
        if ttl < 0:
            ttl = 0.0
        ttl = min(ttl, MAX_MOOD_TTL_SEC)
        expires_at = round(now + ttl, 3) if ttl > 0 else None

        entry: Dict[str, Any] = {
            "persona_id": pid,
            "mood": norm_mood,
            "pose": norm_pose,
            "fx": norm_fx,
            "source": str(source or "agent").strip()[:40],
            "updated_at": round(now, 3),
            "expires_at": expires_at,
        }
        personas[pid] = entry
        _atomic_write_json(self.mood_path, data)
        return {"ok": True, "active": True, **entry}

    def clear_mood(self, persona_id: str) -> Dict[str, Any]:
        return self.set_mood(persona_id, "default", pose="", fx=None, ttl_seconds=0, source="clear")

    def get_mood(self, persona_id: str, *, now: Optional[float] = None) -> Dict[str, Any]:
        pid = slugify_persona_id(persona_id)
        ts = time.time() if now is None else float(now)
        data = self._load_raw()
        entry = (data.get("personas") or {}).get(pid)
        if not isinstance(entry, dict):
            return {
                "active": False,
                "persona_id": pid,
                "mood": "default",
                "pose": "",
                "fx": None,
                "source": "",
                "updated_at": 0.0,
                "expires_at": None,
                "age_seconds": 0.0,
            }

        expires_at = entry.get("expires_at")
        if expires_at is not None and ts >= float(expires_at):
            return {
                "active": False,
                "persona_id": pid,
                "mood": "default",
                "pose": "",
                "fx": None,
                "source": "",
                "updated_at": float(entry.get("updated_at") or 0.0),
                "expires_at": float(expires_at),
                "age_seconds": round(max(0.0, ts - float(entry.get("updated_at") or ts)), 2),
            }

        updated_at = float(entry.get("updated_at") or 0.0)
        return {
            "active": True,
            "persona_id": pid,
            "mood": str(entry.get("mood") or "default"),
            "pose": str(entry.get("pose") or ""),
            "fx": entry.get("fx") if isinstance(entry.get("fx"), list) else None,
            "source": str(entry.get("source") or "agent"),
            "updated_at": updated_at,
            "expires_at": float(expires_at) if expires_at is not None else None,
            "age_seconds": round(max(0.0, ts - updated_at), 2),
        }
