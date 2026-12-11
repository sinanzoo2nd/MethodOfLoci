"""App-neutral SSOT visual asset manager for Method of Loci personas.

Owns resolution, validation, and persistence for all per-persona visual layers:
  1. Live2D Cubism models (`meta.json -> visuals.live2d_path` or `personas/<id>/live2d/`)
  2. Built-in 2.5D spring-physics puppets (`personas/<id>/puppet/puppet.json`)
  3. Emotion stage frames (`personas/<id>/stage/<state>.(webp|gif|png|jpg)`)
  4. SSOT portrait avatar (`personas/<id>/avatar.(gif|png)`)

Zero external dependencies (Python stdlib only).
"""

from __future__ import annotations

import json
import mimetypes
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .registry import PersonaStore, _atomic_write_json, slugify_persona_id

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


def safe_child_path(root: Path, rel_path: str) -> Optional[Path]:
    """Resolves `rel_path` strictly inside `root`, rejecting traversal and escaping symlinks."""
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
                moc_file = safe_child_path(model3_path.parent, moc_rel)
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


def inspect_puppet_manifest(manifest_path: Path) -> Dict[str, Any]:
    """Extracts expressions, poses, and part count metadata from a `puppet.json`."""
    info: Dict[str, Any] = {
        "manifest_path": str(manifest_path),
        "version": 1,
        "expressions": [],
        "poses": [],
        "parts_count": 0,
    }
    try:
        pdata = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(pdata, dict):
            info["version"] = int(pdata.get("version") or 1)
            info["expressions"] = [
                str(e.get("label") or e.get("id") or "")
                for e in (pdata.get("expressions") or [])
                if isinstance(e, dict) and (e.get("label") or e.get("id"))
            ]
            info["poses"] = [
                str(p.get("label") or p.get("id") or "")
                for p in (pdata.get("poses") or [])
                if isinstance(p, dict) and (p.get("label") or p.get("id"))
            ]
            parts = pdata.get("parts")
            if isinstance(parts, dict):
                info["parts_count"] = len(parts)
    except Exception:
        pass
    return info


class PersonaVisualStore:
    """Core SSOT manager for per-persona Live2D, 2.5D puppet, emotion stage, and avatar assets."""

    def __init__(self, store: PersonaStore) -> None:
        self.store = store

    # ------------------------------------------------------------------
    # Live2D SSOT persistence (stored in `personas/<id>/meta.json -> visuals`)
    # ------------------------------------------------------------------

    def _legacy_sidecar_live2d_path(self, persona_id: str) -> str:
        """Reads legacy `config.json -> sidecar.live2d_paths[pid]` for backwards compatibility."""
        pid = slugify_persona_id(persona_id)
        cfg = self.store.load_config()
        sidecar_cfg = cfg.get("sidecar")
        if isinstance(sidecar_cfg, dict) and isinstance(sidecar_cfg.get("live2d_paths"), dict):
            for k, v in sidecar_cfg["live2d_paths"].items():
                if slugify_persona_id(k) == pid and str(v or "").strip():
                    return str(v).strip()
        return ""

    def _clear_legacy_sidecar_live2d_path(self, persona_id: str) -> None:
        pid = slugify_persona_id(persona_id)
        cfg = self.store.load_config()
        sidecar_cfg = cfg.get("sidecar")
        if not isinstance(sidecar_cfg, dict) or not isinstance(sidecar_cfg.get("live2d_paths"), dict):
            return
        l2d_map = sidecar_cfg["live2d_paths"]
        stale_keys = [k for k in list(l2d_map.keys()) if slugify_persona_id(k) == pid]
        if stale_keys:
            for k in stale_keys:
                l2d_map.pop(k, None)
            if not l2d_map:
                sidecar_cfg.pop("live2d_paths", None)
            if not sidecar_cfg:
                cfg.pop("sidecar", None)
            self.store.save_config(cfg)

    def get_linked_live2d_path(self, persona_id: str) -> str:
        """Returns the linked Live2D `.model3.json` path from `meta.json -> visuals` (or legacy fallback)."""
        pid = slugify_persona_id(persona_id)
        rec = self.store.get_persona(pid)
        if rec:
            vis_meta = rec.get("visuals")
            if isinstance(vis_meta, dict):
                val = str(vis_meta.get("live2d_path") or "").strip()
                if val:
                    return val
        return self._legacy_sidecar_live2d_path(pid)

    def set_live2d_path(self, persona_id: str, raw_path: str) -> Dict[str, Any]:
        """Validates and persists a persona's Live2D `.model3.json` path inside `personas/<id>/meta.json`."""
        pid = slugify_persona_id(persona_id)
        pdir = self.store.persona_dir(pid)
        meta_path = pdir / "meta.json"
        if not meta_path.is_file():
            raise ValueError(f"Unknown persona: {pid}")

        cleaned = str(raw_path or "").strip().strip('"').strip("'")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            meta = {"id": pid}
        visuals = dict(meta.get("visuals") or {}) if isinstance(meta.get("visuals"), dict) else {}

        if not cleaned:
            visuals.pop("live2d_path", None)
            if visuals:
                meta["visuals"] = visuals
            else:
                meta.pop("visuals", None)
            _atomic_write_json(meta_path, meta)
            self._clear_legacy_sidecar_live2d_path(pid)
            return {"ok": True, "persona_id": pid, "linked": False, "model_path": ""}

        target = Path(cleaned)
        model3 = find_model3_in_path(target)
        if model3 is None:
            raise FileNotFoundError(f".model3.json 파일을 찾을 수 없습니다: {cleaned}")

        info = inspect_model3(model3)
        if not info.get("moc_exists"):
            raise ValueError(f"모델의 .moc3 파일이 같은 폴더에 존재하지 않습니다: {model3}")

        visuals["live2d_path"] = str(model3)
        meta["visuals"] = visuals
        _atomic_write_json(meta_path, meta)
        self._clear_legacy_sidecar_live2d_path(pid)
        return {
            "ok": True,
            "persona_id": pid,
            "linked": True,
            "model_path": str(model3),
            "meta": info,
        }

    def clear_live2d(self, persona_id: str, *, remove_local_dir: bool = False) -> Dict[str, Any]:
        """Unlinks external Live2D path and optionally deletes `personas/<id>/live2d/`."""
        res = self.set_live2d_path(persona_id, "")
        removed_dir = False
        if remove_local_dir:
            local_dir = self.store.persona_dir(persona_id) / "live2d"
            if local_dir.is_dir():
                shutil.rmtree(local_dir)
                removed_dir = True
        res["removed_local_dir"] = removed_dir
        return res

    # ------------------------------------------------------------------
    # Resolution across Live2D -> 2.5D Puppet -> Emotion Stage -> Avatar
    # ------------------------------------------------------------------

    def resolve_live2d_model(self, persona_id: str) -> Optional[Path]:
        pid = slugify_persona_id(persona_id)
        linked = self.get_linked_live2d_path(pid)
        if linked:
            found = find_model3_in_path(Path(linked))
            if found is not None:
                return found

        local_dir = self.store.persona_dir(pid) / "live2d"
        if local_dir.is_dir():
            return find_model3_in_path(local_dir)
        return None

    def resolve_live2d_asset(self, persona_id: str, rel_path: str) -> Optional[Path]:
        model3 = self.resolve_live2d_model(persona_id)
        if model3 is None:
            return None
        resolved = safe_child_path(model3.parent, rel_path)
        if resolved is None:
            return None
        if resolved.suffix.lower() not in LIVE2D_ALLOWED_EXTS:
            return None
        return resolved

    def puppet_dir(self, persona_id: str) -> Path:
        return self.store.persona_dir(persona_id) / "puppet"

    def puppet_sources_dir(self, persona_id: str) -> Path:
        return self.store.persona_dir(persona_id) / "puppet_sources"

    def resolve_puppet_manifest(self, persona_id: str) -> Optional[Path]:
        cand = self.puppet_dir(persona_id) / "puppet.json"
        return cand.resolve() if cand.is_file() else None

    def resolve_puppet_asset(self, persona_id: str, rel_path: str) -> Optional[Path]:
        manifest = self.resolve_puppet_manifest(persona_id)
        if manifest is None:
            return None
        resolved = safe_child_path(manifest.parent, rel_path)
        if resolved is None:
            return None
        if resolved.suffix.lower() not in PUPPET_ALLOWED_EXTS:
            return None
        return resolved

    def clear_puppet(self, persona_id: str) -> bool:
        pdir = self.puppet_dir(persona_id)
        if pdir.is_dir():
            shutil.rmtree(pdir)
            return True
        return False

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

    def describe_visuals(self, persona_id: str, *, include_web_urls: bool = False) -> Dict[str, Any]:
        """Returns unified SSOT visual summary across Live2D, 2.5D puppet, stage, and avatar."""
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
                    "model_file": model3.name,
                    "model_path": str(model3),
                    "expressions": meta.get("expressions", []),
                    "motion_groups": meta.get("motion_groups", []),
                }
                if include_web_urls:
                    live2d_info["model_url"] = f"/api/live2d/{pid}/{model3.name}"

        puppet_info: Optional[Dict[str, Any]] = None
        if puppet_manifest is not None:
            pmeta = inspect_puppet_manifest(puppet_manifest)
            if pmeta.get("parts_count", 0) > 0:
                puppet_info = {
                    "manifest_path": str(puppet_manifest),
                    "version": pmeta["version"],
                    "expressions": pmeta["expressions"],
                    "poses": pmeta["poses"],
                    "parts_count": pmeta["parts_count"],
                }
                if include_web_urls:
                    puppet_info["manifest_url"] = f"/api/puppet/{pid}/puppet.json"

        stage_out: Dict[str, str] = (
            {state: f"/api/media/stage/{pid}/{state}" for state in stage_map}
            if include_web_urls
            else {state: str(path) for state, path in stage_map.items()}
        )

        if live2d_info:
            mode = "live2d"
        elif puppet_info:
            mode = "puppet"
        elif stage_out:
            mode = "stage"
        elif avatar:
            mode = "avatar"
        else:
            mode = "placeholder"

        summary: Dict[str, Any] = {
            "mode": mode,
            "live2d": live2d_info,
            "puppet": puppet_info,
            "stage": stage_out,
            "avatar_path": str(avatar) if avatar else "",
            "avatar_is_gif": bool(avatar and avatar.suffix.lower() == ".gif"),
        }
        if include_web_urls:
            summary["avatar_url"] = f"/api/media/avatar/{pid}" if avatar else ""
        return summary
