"""Core volatile live mood & pose state store for Method of Loci personas.

Stores per-persona real-time conversation mood signals in `data/persona_mood.json`
using atomic `os.replace` writes and mtime-friendly lightweight reads.
Zero external dependencies (Python stdlib only), zero hooks, zero reasoning text.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Collection, Dict, Iterator, List, Optional, Set, Tuple

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .registry import _atomic_write_json, slugify_persona_id
from .storage import DEFAULT_DB_PATH

CUSTOM_MOOD_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")

DEFAULT_MOOD_PATH = DEFAULT_DB_PATH.parent / "persona_mood.json"
DEFAULT_MOOD_TTL_SEC = 120.0
MAX_MOOD_TTL_SEC = 3600.0
DEFAULT_LOCK_TIMEOUT_SEC = 5.0

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: Dict[str, threading.Lock] = {}


def _get_thread_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _mood_file_lock(lock_path: Path, timeout: float = DEFAULT_LOCK_TIMEOUT_SEC) -> Iterator[None]:
    """Thread-safe and cross-process exclusive lock for read-modify-write mood updates."""
    thread_lock = _get_thread_lock(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with thread_lock:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        acquired = False
        try:
            if os.name == "nt":
                try:
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"0")
                except OSError:
                    pass

            deadline = time.monotonic() + max(0.1, float(timeout))
            while True:
                try:
                    if os.name == "nt":
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for mood file lock: {lock_path}")
                    time.sleep(0.008)
            yield
        finally:
            if acquired:
                try:
                    if os.name == "nt":
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass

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


def normalize_mood(
    raw: Optional[str],
    *,
    extra_allowed: Optional[Collection[str]] = None,
    allow_custom: bool = False,
) -> str:
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not key:
        return "default"
    if key in CANONICAL_MOODS:
        return key
    # Honor persona-owned custom expression IDs (e.g. Cattleya's `bliss`) BEFORE generic alias fallback!
    if extra_allowed:
        allowed = {str(x or "").strip().lower() for x in extra_allowed if str(x or "").strip()}
        if key in allowed and CUSTOM_MOOD_ID_RE.match(key):
            return key
    if key in MOOD_ALIASES:
        return MOOD_ALIASES[key]
    if allow_custom and CUSTOM_MOOD_ID_RE.match(key):
        return key
    valid_list = list(CANONICAL_MOODS)
    if extra_allowed:
        for item in sorted({str(x or "").strip().lower() for x in extra_allowed if str(x or "").strip()}):
            if item not in valid_list:
                valid_list.append(item)
    raise ValueError(
        f"Unsupported mood '{raw}'. Valid moods: {', '.join(valid_list)}"
    )


def normalize_pose(
    raw: Optional[str],
    *,
    extra_allowed: Optional[Collection[str]] = None,
    allow_custom: bool = False,
) -> str:
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not key:
        return ""
    if key in CANONICAL_POSES:
        return key
    if extra_allowed:
        allowed = {str(x or "").strip().lower() for x in extra_allowed if str(x or "").strip()}
        if key in allowed and CUSTOM_MOOD_ID_RE.match(key):
            return key
    if key in POSE_ALIASES:
        return POSE_ALIASES[key]
    if allow_custom and CUSTOM_MOOD_ID_RE.match(key):
        return key
    valid_list = ["auto", "default", "arms_crossed", "hands_on_hips", "thinking"]
    if extra_allowed:
        for item in sorted({str(x or "").strip().lower() for x in extra_allowed if str(x or "").strip()}):
            if item not in valid_list:
                valid_list.append(item)
    raise ValueError(
        f"Unsupported pose '{raw}'. Valid poses: {', '.join(valid_list)}"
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

    def __init__(
        self,
        mood_path: Path | str = DEFAULT_MOOD_PATH,
        *,
        personas_dir: Optional[Path | str] = None,
        lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SEC,
    ) -> None:
        self.mood_path = Path(mood_path)
        self.lock_path = self.mood_path.with_suffix(self.mood_path.suffix + ".lock")
        self.personas_dir: Optional[Path] = Path(personas_dir) if personas_dir is not None else None
        self.lock_timeout = float(lock_timeout)

    def _discover_persona_puppet_ids(self, pid: str) -> Tuple[Set[str], Set[str]]:
        """Reads custom expression & pose IDs declared in `personas/<pid>/puppet/puppet.json` if present."""
        roots: List[Path] = []
        if self.personas_dir is not None:
            roots.append(self.personas_dir)
        else:
            # Default sibling `personas/` next to `data/persona_mood.json`
            roots.append(self.mood_path.parent.parent / "personas")
        for root in roots:
            manifest_path = root / pid / "puppet" / "puppet.json"
            if not manifest_path.is_file():
                continue
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                expr_ids = {
                    str(e.get("id") or "").strip().lower()
                    for e in (data.get("expressions") or [])
                    if isinstance(e, dict) and str(e.get("id") or "").strip()
                }
                pose_ids = {
                    str(p.get("id") or "").strip().lower()
                    for p in (data.get("poses") or [])
                    if isinstance(p, dict) and str(p.get("id") or "").strip()
                }
                return expr_ids, pose_ids
            except Exception:
                continue
        return set(), set()

    def _load_raw(self) -> Dict[str, Any]:
        if not self.mood_path.is_file():
            return {"version": 1, "personas": {}}
        for attempt in range(4):
            try:
                data = json.loads(self.mood_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("personas"), dict):
                    return data
                break
            except PermissionError:
                if attempt < 3:
                    time.sleep(0.005 * (attempt + 1))
                    continue
                break
            except Exception:
                break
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
        allow_custom: bool = False,
    ) -> Dict[str, Any]:
        pid = slugify_persona_id(persona_id)
        extra_moods, extra_poses = self._discover_persona_puppet_ids(pid)
        norm_mood = normalize_mood(mood, extra_allowed=extra_moods, allow_custom=allow_custom)
        norm_pose = normalize_pose(pose, extra_allowed=extra_poses, allow_custom=allow_custom)
        norm_fx = normalize_fx(fx)

        with _mood_file_lock(self.lock_path, timeout=self.lock_timeout):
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

    def get_all_moods(self, *, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        """Returns normalized live mood entries for all personas present in the mood store."""
        ts = time.time() if now is None else float(now)
        data = self._load_raw()
        personas = data.get("personas") or {}
        out: Dict[str, Dict[str, Any]] = {}
        for pid, entry in personas.items():
            if not isinstance(entry, dict):
                continue
            expires_at = entry.get("expires_at")
            updated_at = float(entry.get("updated_at") or 0.0)
            if expires_at is not None and ts >= float(expires_at):
                out[pid] = {
                    "active": False,
                    "persona_id": pid,
                    "mood": "default",
                    "pose": "",
                    "fx": None,
                    "source": "",
                    "updated_at": updated_at,
                    "expires_at": float(expires_at),
                    "age_seconds": round(max(0.0, ts - updated_at), 2),
                }
            else:
                out[pid] = {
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
        return out
