"""Safe asset resolver for per-persona Live2D (.model3.json/.moc3), emotion stage GIF/WebP,
and SSOT portrait fallback.
"""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from loci.registry import PersonaStore, slugify_persona_id

STAGE_IMAGE_EXTS: Tuple[str, ...] = (".webp", ".gif", ".png", ".jpg", ".jpeg")
LIVE2D_ALLOWED_EXTS = {
    ".json",
    ".moc3",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".wav",
    ".mp3",
    ".ogg",
}
PUPPET_ALLOWED_EXTS = {".json", ".png", ".webp", ".jpg", ".jpeg"}
STAGE_STATE_NAMES = ("idle", "thinking", "tooling", "done", "happy", "annoyed", "error")


def _safe_child_path(root: Path, rel_path: str) -> Optional[Path]:
    """Resolves `rel_path` strictly inside `root`, rejecting traversal and symlinks outside."""
    cleaned = str(rel_path or "").replace("\\", "/").lstrip("/")
    if not cleaned or ".." in cleaned.split("/"):
        return None
    try:
        root_real = root.resolve(strict=True)
        cand_real = (root_real / cleaned).resolve(strict=True)
        cand_real.relative_to(root_real)
    except Exception:
        return None
    if not cand_real.is_file():
        return None
    return cand_real


def guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".moc3":
        return "application/octet-stream"
    if ext == ".json":
        return "application/json; charset=utf-8"
    if ext == ".webp":
        return "image/webp"
    if ext == ".gif":
        return "image/gif"
    if ext == ".png":
        return "image/png"
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".js" or ext == ".mjs":
        return "application/javascript; charset=utf-8"
    if ext == ".css":
        return "text/css; charset=utf-8"
    if ext == ".html":
        return "text/html; charset=utf-8"
    if ext == ".svg":
        return "image/svg+xml"
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def find_model3_in_path(target: Path) -> Optional[Path]:
    """Given a `.model3.json` file or directory containing one, returns the resolved `.model3.json`."""
    if target.is_file() and target.name.lower().endswith(".model3.json"):
        return target.resolve()
    if target.is_dir():
        direct = sorted(target.glob("*.model3.json"))
        if direct:
            return direct[0].resolve()
        nested = sorted(target.rglob("*.model3.json"))
        if nested:
            return nested[0].resolve()
    return None


def inspect_model3(model3_path: Path) -> Dict[str, Any]:
    """Extracts basic metadata (expressions, motions, moc file) from a `.model3.json`."""
    info: Dict[str, Any] = {
        "model_file": model3_path.name,
        "model_dir": str(model3_path.parent),
        "moc_exists": False,
        "expressions": [],
        "motion_groups": [],
    }
    try:
        data = json.loads(model3_path.read_text(encoding="utf-8"))
        refs = data.get("FileReferences") if isinstance(data, dict) else None
        if isinstance(refs, dict):
            moc_rel = str(refs.get("Moc") or "").strip()
            if moc_rel:
                moc_file = _safe_child_path(model3_path.parent, moc_rel)
                info["moc_exists"] = moc_file is not None
            exps = refs.get("Expressions")
            if isinstance(exps, list):
                info["expressions"] = [
                    str(e.get("Name") or Path(str(e.get("File") or "")).stem)
                    for e in exps
                    if isinstance(e, dict) and e.get("File")
                ]
            motions = refs.get("Motions")
            if isinstance(motions, dict):
                info["motion_groups"] = sorted(str(k) for k in motions.keys())
    except Exception:
        pass
    return info


class PersonaVisualResolver:
    """Resolves per-persona Live2D models, emotion stage frames, and SSOT avatars."""

    def __init__(self, store: PersonaStore) -> None:
        self.store = store

    def get_linked_live2d_map(self) -> Dict[str, str]:
        cfg = self.store.load_config()
        sidecar_cfg = cfg.get("sidecar")
        if isinstance(sidecar_cfg, dict) and isinstance(sidecar_cfg.get("live2d_paths"), dict):
            return {
                slugify_persona_id(k): str(v).strip()
                for k, v in sidecar_cfg["live2d_paths"].items()
                if str(v or "").strip()
            }
        return {}

    def set_linked_live2d_path(self, persona_id: str, raw_path: str) -> Dict[str, Any]:
        pid = slugify_persona_id(persona_id)
        if not self.store.get_persona(pid):
            raise ValueError(f"Unknown persona: {pid}")
        cleaned = str(raw_path or "").strip().strip('"').strip("'")
        cfg = self.store.load_config()
        sidecar_cfg = cfg.setdefault("sidecar", {})
        if not isinstance(sidecar_cfg, dict):
            sidecar_cfg = {}
            cfg["sidecar"] = sidecar_cfg
        l2d_map = sidecar_cfg.setdefault("live2d_paths", {})
        if not isinstance(l2d_map, dict):
            l2d_map = {}
            sidecar_cfg["live2d_paths"] = l2d_map

        if not cleaned:
            l2d_map.pop(pid, None)
            self.store.save_config(cfg)
            return {"ok": True, "persona_id": pid, "linked": False, "model_path": ""}

        target = Path(cleaned)
        model3 = find_model3_in_path(target)
        if model3 is None:
            raise FileNotFoundError(f".model3.json 파일을 찾을 수 없습니다: {cleaned}")

        info = inspect_model3(model3)
        if not info.get("moc_exists"):
            raise ValueError(f"모델의 .moc3 파일이 같은 폴더에 존재하지 않습니다: {model3}")

        l2d_map[pid] = str(model3)
        self.store.save_config(cfg)
        return {
            "ok": True,
            "persona_id": pid,
            "linked": True,
            "model_path": str(model3),
            "meta": info,
        }

    def resolve_live2d_model(self, persona_id: str) -> Optional[Path]:
        pid = slugify_persona_id(persona_id)
        # 1. Explicit external link in config.json -> sidecar.live2d_paths
        linked = self.get_linked_live2d_map().get(pid)
        if linked:
            found = find_model3_in_path(Path(linked))
            if found is not None:
                return found

        # 2. Local SSOT directory: personas/<id>/live2d/**/*.model3.json
        local_dir = self.store.persona_dir(pid) / "live2d"
        if local_dir.is_dir():
            return find_model3_in_path(local_dir)
        return None

    def resolve_live2d_asset(self, persona_id: str, rel_path: str) -> Optional[Path]:
        model3 = self.resolve_live2d_model(persona_id)
        if model3 is None:
            return None
        resolved = _safe_child_path(model3.parent, rel_path)
        if resolved is None:
            return None
        if resolved.suffix.lower() not in LIVE2D_ALLOWED_EXTS:
            return None
        return resolved

    def resolve_puppet_manifest(self, persona_id: str) -> Optional[Path]:
        pid = slugify_persona_id(persona_id)
        cand = self.store.persona_dir(pid) / "puppet" / "puppet.json"
        return cand.resolve() if cand.is_file() else None

    def resolve_puppet_asset(self, persona_id: str, rel_path: str) -> Optional[Path]:
        manifest = self.resolve_puppet_manifest(persona_id)
        if manifest is None:
            return None
        resolved = _safe_child_path(manifest.parent, rel_path)
        if resolved is None:
            return None
        if resolved.suffix.lower() not in PUPPET_ALLOWED_EXTS:
            return None
        return resolved

    def resolve_stage_map(self, persona_id: str) -> Dict[str, Path]:
        pid = slugify_persona_id(persona_id)
        stage_dir = self.store.persona_dir(pid) / "stage"
        out: Dict[str, Path] = {}
        if not stage_dir.is_dir():
            return out
        for state in STAGE_STATE_NAMES:
            for ext in STAGE_IMAGE_EXTS:
                cand = stage_dir / f"{state}{ext}"
                if cand.is_file():
                    out[state] = cand
                    break
        return out

    def describe_persona_visuals(self, persona_id: str) -> Dict[str, Any]:
        pid = slugify_persona_id(persona_id)
        model3 = self.resolve_live2d_model(pid)
        puppet_manifest = self.resolve_puppet_manifest(pid)
        stage_map = self.resolve_stage_map(pid)
        avatar = self.store.get_avatar_path(pid)

        live2d_info: Optional[Dict[str, Any]] = None
        if model3 is not None:
            meta = inspect_model3(model3)
            if meta.get("moc_exists"):
                live2d_info = {
                    "model_url": f"/api/live2d/{pid}/{model3.name}",
                    "model_path": str(model3),
                    "expressions": meta.get("expressions", []),
                    "motion_groups": meta.get("motion_groups", []),
                }

        puppet_info: Optional[Dict[str, Any]] = None
        if puppet_manifest is not None:
            try:
                pdata = json.loads(puppet_manifest.read_text(encoding="utf-8"))
                exps = [
                    str(e.get("label") or e.get("id") or "")
                    for e in (pdata.get("expressions") or [])
                    if isinstance(e, dict)
                ]
                puppet_info = {
                    "manifest_url": f"/api/puppet/{pid}/puppet.json",
                    "expressions": [x for x in exps if x],
                }
            except Exception:
                puppet_info = None

        stage_urls = {state: f"/api/media/stage/{pid}/{state}" for state in stage_map}
        avatar_url = f"/api/media/avatar/{pid}" if avatar else ""

        if live2d_info:
            mode = "live2d"
        elif puppet_info:
            mode = "puppet"
        elif stage_urls:
            mode = "stage"
        elif avatar_url:
            mode = "avatar"
        else:
            mode = "placeholder"

        return {
            "mode": mode,
            "live2d": live2d_info,
            "puppet": puppet_info,
            "stage": stage_urls,
            "avatar_url": avatar_url,
            "avatar_is_gif": bool(avatar and avatar.suffix.lower() == ".gif"),
        }
