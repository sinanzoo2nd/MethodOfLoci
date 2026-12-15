"""Method of Loci — Immutable Persona Prompt Bundle Versioning, Two-Track Rollback, and Encrypted Offsite Backup.

Implements `docs/PERSONA_PROMPT_SPEC.md` (1a/1b):
- Per-persona immutable bundle snapshots under `personas/<id>/versions/vNNN_YYYYMMDD_HHMMSS/`:
  bundles `prompt.md`, `meta.json`, and `addons/*.md` together so core/addon rollbacks never drift.
- LF-normalized SHA-256 hashing for cross-platform reproducibility & identical-content deduplication.
- Atomic `manifest.json` writes (`os.replace`) and separated external `evals.json` so post-hoc QA scores
  never mutate an immutable snapshot directory.
- Retention GC: protects current live, last approved, immediate previous, all approved, and manual pinned
  versions permanently; keeps unapproved drafts for `max(recent 10, 30 days)`.
- Two-track rollback gate:
  - Always creates an automatic `pre_rollback` snapshot and records restoration as a NEW version ID.
  - Approved target: hash-verified immediate restore + post-restore 3-probe smoke (24h QA8 due if model changed).
  - Unapproved target: requires QA8 gate pass + explicit `approved_by_master=True`.
  - Master emergency: `emergency=True, author="master"` bypasses gates and records `author="master"`.
- Weekly/on-demand AES-256-GCM (PBKDF2-SHA256) authenticated encrypted offsite backup (`.locienc`)
  covering the entire gitignored `personas/` tree.
"""

from __future__ import annotations

import difflib
import hashlib
import io
import json
import os
import shutil
import struct
import tarfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from loci.prompt_lint import lint_manifest_reason
from loci.registry import _atomic_write_json, _atomic_write_text, slugify_persona_id

MANIFEST_FILENAME = "manifest.json"
EVALS_FILENAME = "evals.json"
BACKUP_STATE_FILENAME = ".offsite_backup_state.json"
ENCRYPTED_ARCHIVE_MAGIC = b"LOCIENC1"
PBKDF2_ITERATIONS = 600_000
DEFAULT_MAX_UNAPPROVED_DRAFTS = 10
DEFAULT_MAX_UNAPPROVED_DAYS = 30
DEFAULT_WEEKLY_BACKUP_DAYS = 7


class VersionIntegrityError(RuntimeError):
    """Raised when an immutable snapshot fails SHA-256 verification."""


class RollbackGateError(PermissionError):
    """Raised when a rollback attempt fails its required approval or QA gate."""


class BackupCryptoError(RuntimeError):
    """Raised on encrypted offsite backup encryption, authentication, or decryption failures."""


def normalize_lf_bytes(raw_bytes: bytes) -> bytes:
    """Normalizes CRLF/CR line endings to LF for deterministic cross-platform SHA-256 hashing."""
    return raw_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def sha256_lf_file(path: Path) -> str:
    return hashlib.sha256(normalize_lf_bytes(path.read_bytes())).hexdigest()


def compute_bundle_hash(file_hashes: Mapping[str, str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(file_hashes.keys()):
        h.update(f"{rel}:{file_hashes[rel]}\n".encode("utf-8"))
    return h.hexdigest()


def _utc_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else float(ts), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp_compact(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else float(ts), tz=timezone.utc)
    return dt.strftime("%Y%m%d_%H%M%S")


def _read_json_dict(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class PromptVersionManager:
    """Manages per-persona immutable prompt bundles under `personas/<id>/versions/`."""

    def __init__(self, personas_dir: Path | str) -> None:
        self.personas_dir = Path(personas_dir)
        self._lock = threading.Lock()

    def persona_dir(self, persona_id: str) -> Path:
        return self.personas_dir / slugify_persona_id(persona_id)

    def versions_dir(self, persona_id: str) -> Path:
        return self.persona_dir(persona_id) / "versions"

    def manifest_path(self, persona_id: str) -> Path:
        return self.versions_dir(persona_id) / MANIFEST_FILENAME

    def evals_path(self, persona_id: str) -> Path:
        return self.versions_dir(persona_id) / EVALS_FILENAME

    def load_manifest(self, persona_id: str) -> Dict[str, Any]:
        pid = slugify_persona_id(persona_id)
        data = _read_json_dict(self.manifest_path(pid))
        if not data:
            return {
                "schema_version": 1,
                "persona_id": pid,
                "next_seq": 1,
                "current_version": "",
                "last_approved_version": "",
                "versions": [],
            }
        data.setdefault("schema_version", 1)
        data.setdefault("persona_id", pid)
        data.setdefault("next_seq", len(data.get("versions") or []) + 1)
        data.setdefault("current_version", "")
        data.setdefault("last_approved_version", "")
        data.setdefault("versions", [])
        return data

    def _save_manifest(self, persona_id: str, manifest: Dict[str, Any]) -> None:
        vdir = self.versions_dir(persona_id)
        vdir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self.manifest_path(persona_id), manifest)

    def load_evals(self, persona_id: str) -> Dict[str, Any]:
        pid = slugify_persona_id(persona_id)
        data = _read_json_dict(self.evals_path(pid))
        if not data:
            return {"schema_version": 1, "persona_id": pid, "records": {}}
        data.setdefault("schema_version", 1)
        data.setdefault("persona_id", pid)
        data.setdefault("records", {})
        return data

    def _collect_live_bundle(self, persona_id: str) -> Dict[str, bytes]:
        """Collects normalized LF bytes for `prompt.md`, `meta.json`, and `addons/*.md`."""
        pdir = self.persona_dir(persona_id)
        if not pdir.is_dir():
            raise FileNotFoundError(f"Persona directory not found: {pdir}")
        files: Dict[str, bytes] = {}
        for fname in ("prompt.md", "meta.json"):
            fpath = pdir / fname
            if fpath.is_file():
                files[fname] = normalize_lf_bytes(fpath.read_bytes())
        addons_dir = pdir / "addons"
        if addons_dir.is_dir():
            for af in sorted(addons_dir.glob("*.md")):
                if af.is_file():
                    files[f"addons/{af.name}"] = normalize_lf_bytes(af.read_bytes())
        if not files:
            raise ValueError(f"Persona '{persona_id}' has no prompt/meta/addon files to snapshot.")
        return files

    def create_snapshot(
        self,
        persona_id: str,
        *,
        reason: str,
        author: str = "persona",
        approved: bool = False,
        pinned: bool = False,
        restored_from: str = "",
        deduplicate: bool = True,
        enforce_reason_lint: bool = True,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Creates an immutable bundle snapshot under `personas/<id>/versions/vNNN_YYYYMMDD_HHMMSS/`."""
        pid = slugify_persona_id(persona_id)
        clean_author = "master" if str(author or "").strip().lower() in ("master", "owner", "user") else "persona"

        with self._lock:
            live_files = self._collect_live_bundle(pid)
            prompt_text = live_files.get("prompt.md", b"").decode("utf-8", errors="replace")
            if enforce_reason_lint:
                rchk = lint_manifest_reason(reason, prompt_text)
                if not rchk["ok"]:
                    raise ValueError(f"Invalid manifest change reason ({rchk['code']}): {rchk['message']}")

            file_hashes = {rel: hashlib.sha256(data).hexdigest() for rel, data in live_files.items()}
            bundle_sha256 = compute_bundle_hash(file_hashes)

            manifest = self.load_manifest(pid)
            versions: List[Dict[str, Any]] = list(manifest.get("versions") or [])
            cur_id = str(manifest.get("current_version") or "")
            cur_entry = next((v for v in versions if v.get("version_id") == cur_id), None)

            if deduplicate and cur_entry is not None and cur_entry.get("bundle_sha256") == bundle_sha256 and not restored_from:
                changed_meta = False
                if approved and not cur_entry.get("approved"):
                    cur_entry["approved"] = True
                    manifest["last_approved_version"] = cur_id
                    changed_meta = True
                if pinned and not cur_entry.get("pinned"):
                    cur_entry["pinned"] = True
                    changed_meta = True
                if changed_meta:
                    self._save_manifest(pid, manifest)
                return {**cur_entry, "deduplicated": True}

            seq = int(manifest.get("next_seq") or (len(versions) + 1))
            ts = time.time() if now is None else float(now)
            vid = f"v{seq:03d}_{_stamp_compact(ts)}"
            vdir = self.versions_dir(pid)
            vdir.mkdir(parents=True, exist_ok=True)
            final_dir = vdir / vid
            if final_dir.exists():
                vid = f"v{seq:03d}_{_stamp_compact(ts)}_{int((ts % 1) * 1000):03d}"
                final_dir = vdir / vid

            # Stage in temp folder then atomically rename into final immutable snapshot directory
            tmp_dir = vdir / f".staging_{vid}_{os.getpid()}_{time.time_ns()}"
            try:
                tmp_dir.mkdir(parents=True, exist_ok=True)
                for rel, data in live_files.items():
                    dest = tmp_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
                os.replace(tmp_dir, final_dir)
            finally:
                if tmp_dir.exists():
                    shutil.rmtree(tmp_dir, ignore_errors=True)

            entry: Dict[str, Any] = {
                "version_id": vid,
                "seq": seq,
                "parent_version": cur_id,
                "created_at": _utc_iso(ts),
                "created_ts": round(ts, 3),
                "author": clean_author,
                "reason": str(reason or "").strip(),
                "bundle_sha256": bundle_sha256,
                "files": file_hashes,
                "prompt_chars": len(prompt_text.strip()),
                "approved": bool(approved),
                "pinned": bool(pinned),
            }
            if restored_from:
                entry["restored_from"] = str(restored_from)

            versions.append(entry)
            manifest["versions"] = versions
            manifest["next_seq"] = seq + 1
            manifest["current_version"] = vid
            if approved:
                manifest["last_approved_version"] = vid
            self._save_manifest(pid, manifest)
            return {**entry, "deduplicated": False}

    def get_version(self, persona_id: str, version_id: str) -> Optional[Dict[str, Any]]:
        manifest = self.load_manifest(persona_id)
        for v in manifest.get("versions") or []:
            if v.get("version_id") == version_id:
                return dict(v)
        return None

    def list_versions(self, persona_id: str) -> List[Dict[str, Any]]:
        manifest = self.load_manifest(persona_id)
        return [dict(v) for v in (manifest.get("versions") or [])]

    def set_flags(
        self,
        persona_id: str,
        version_id: str,
        *,
        approved: Optional[bool] = None,
        pinned: Optional[bool] = None,
        author: str = "master",
    ) -> Dict[str, Any]:
        pid = slugify_persona_id(persona_id)
        with self._lock:
            manifest = self.load_manifest(pid)
            target = None
            for v in manifest.get("versions") or []:
                if v.get("version_id") == version_id:
                    target = v
                    break
            if target is None:
                raise KeyError(f"Version '{version_id}' not found for persona '{pid}'.")
            if approved is not None:
                target["approved"] = bool(approved)
                if approved:
                    target["approved_by"] = str(author or "master")
                    target["approved_at"] = _utc_iso()
                    manifest["last_approved_version"] = version_id
            if pinned is not None:
                target["pinned"] = bool(pinned)
            self._save_manifest(pid, manifest)
            return dict(target)

    def record_eval(
        self,
        persona_id: str,
        version_id: str,
        eval_payload: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """Records post-hoc QA evaluation scores in external `evals.json` (never mutates snapshot dir)."""
        pid = slugify_persona_id(persona_id)
        with self._lock:
            if self.get_version(pid, version_id) is None:
                raise KeyError(f"Version '{version_id}' not found for persona '{pid}'.")
            evals = self.load_evals(pid)
            records = evals.setdefault("records", {})
            history = list(records.get(version_id) or [])
            item = {
                "recorded_at": _utc_iso(),
                "recorded_ts": round(time.time(), 3),
                **dict(eval_payload),
            }
            history.append(item)
            records[version_id] = history
            self.versions_dir(pid).mkdir(parents=True, exist_ok=True)
            _atomic_write_json(self.evals_path(pid), evals)
            return item

    def verify_snapshot(self, persona_id: str, version_id: str) -> Dict[str, Any]:
        """Re-computes LF-normalized SHA-256 over all files in an immutable snapshot directory."""
        pid = slugify_persona_id(persona_id)
        entry = self.get_version(pid, version_id)
        if entry is None:
            raise KeyError(f"Version '{version_id}' not found for persona '{pid}'.")
        snap_dir = self.versions_dir(pid) / version_id
        if not snap_dir.is_dir():
            raise VersionIntegrityError(f"Snapshot directory missing: {snap_dir}")

        expected_files: Dict[str, str] = dict(entry.get("files") or {})
        actual_files: Dict[str, str] = {}
        mismatches: List[str] = []

        for rel, exp_hash in expected_files.items():
            fpath = snap_dir / rel
            if not fpath.is_file():
                mismatches.append(f"missing:{rel}")
                continue
            got = sha256_lf_file(fpath)
            actual_files[rel] = got
            if got != exp_hash:
                mismatches.append(f"hash_mismatch:{rel}")

        # Check for unexpected extra files injected into immutable directory
        for child in snap_dir.rglob("*"):
            if child.is_file():
                rel_posix = child.relative_to(snap_dir).as_posix()
                if rel_posix not in expected_files:
                    mismatches.append(f"unexpected_file:{rel_posix}")

        actual_bundle = compute_bundle_hash(actual_files) if not mismatches else ""
        ok = (not mismatches) and (actual_bundle == entry.get("bundle_sha256"))
        return {
            "ok": ok,
            "version_id": version_id,
            "expected_sha256": entry.get("bundle_sha256"),
            "actual_sha256": actual_bundle,
            "mismatches": mismatches,
        }

    def diff_versions(
        self,
        persona_id: str,
        version_a: str,
        version_b: str,
        *,
        rel_path: str = "prompt.md",
    ) -> str:
        """Returns unified diff between two immutable snapshots for a specific bundle file."""
        pid = slugify_persona_id(persona_id)
        pa = self.versions_dir(pid) / version_a / rel_path
        pb = self.versions_dir(pid) / version_b / rel_path
        lines_a = pa.read_text(encoding="utf-8").splitlines(keepends=True) if pa.is_file() else []
        lines_b = pb.read_text(encoding="utf-8").splitlines(keepends=True) if pb.is_file() else []
        return "".join(
            difflib.unified_diff(
                lines_a,
                lines_b,
                fromfile=f"{pid}/{version_a}/{rel_path}",
                tofile=f"{pid}/{version_b}/{rel_path}",
            )
        )

    def prune_versions(
        self,
        persona_id: str,
        *,
        max_drafts: int = DEFAULT_MAX_UNAPPROVED_DRAFTS,
        max_draft_days: int = DEFAULT_MAX_UNAPPROVED_DAYS,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Prunes old unapproved drafts while permanently protecting current, last approved, previous, and pinned."""
        pid = slugify_persona_id(persona_id)
        cur_now = time.time() if now is None else float(now)
        cutoff = cur_now - (max(1, int(max_draft_days)) * 86400.0)

        with self._lock:
            manifest = self.load_manifest(pid)
            versions: List[Dict[str, Any]] = list(manifest.get("versions") or [])
            if not versions:
                return {"pruned": [], "kept": 0, "protected": []}

            cur_id = str(manifest.get("current_version") or "")
            last_app = str(manifest.get("last_approved_version") or "")
            cur_entry = next((v for v in versions if v.get("version_id") == cur_id), None)
            prev_id = str((cur_entry or {}).get("parent_version") or "")

            protected: set[str] = {vid for vid in (cur_id, last_app, prev_id) if vid}
            drafts: List[Dict[str, Any]] = []
            for v in versions:
                vid = str(v.get("version_id") or "")
                if v.get("approved") or v.get("pinned") or vid in protected:
                    protected.add(vid)
                else:
                    drafts.append(v)

            # Retain unapproved drafts matching EITHER recent `max_drafts` count OR within `max_draft_days` (longer wins)
            drafts_sorted = sorted(drafts, key=lambda x: float(x.get("created_ts") or 0.0), reverse=True)
            keep_draft_ids: set[str] = set()
            for idx, d in enumerate(drafts_sorted):
                vid = str(d.get("version_id") or "")
                ts = float(d.get("created_ts") or 0.0)
                if idx < max(0, int(max_drafts)) or ts >= cutoff:
                    keep_draft_ids.add(vid)

            pruned_ids: List[str] = []
            remaining: List[Dict[str, Any]] = []
            vdir = self.versions_dir(pid)
            for v in versions:
                vid = str(v.get("version_id") or "")
                if vid in protected or vid in keep_draft_ids:
                    remaining.append(v)
                else:
                    snap_path = vdir / vid
                    if snap_path.is_dir():
                        shutil.rmtree(snap_path, ignore_errors=True)
                    pruned_ids.append(vid)

            if pruned_ids:
                manifest["versions"] = remaining
                self._save_manifest(pid, manifest)
            return {
                "pruned": pruned_ids,
                "kept": len(remaining),
                "protected": sorted(protected),
            }

    def _restore_bundle_files_atomic(self, persona_id: str, snap_dir: Path, expected_files: Mapping[str, str]) -> None:
        pdir = self.persona_dir(persona_id)
        addons_dir = pdir / "addons"

        # Restore all files declared in snapshot
        restored_addons: set[str] = set()
        for rel in sorted(expected_files.keys()):
            src = snap_dir / rel
            text = normalize_lf_bytes(src.read_bytes()).decode("utf-8")
            dst = pdir / rel
            _atomic_write_text(dst, text)
            if rel.startswith("addons/"):
                restored_addons.add(Path(rel).name)

        # Clean up any stale addons/*.md not present in target snapshot
        if addons_dir.is_dir():
            for existing in list(addons_dir.glob("*.md")):
                if existing.name not in restored_addons:
                    try:
                        existing.unlink()
                    except OSError:
                        pass

    def rollback(
        self,
        persona_id: str,
        target_version_id: str,
        *,
        author: str = "master",
        reason: str = "",
        emergency: bool = False,
        approved_by_master: bool = False,
        model_changed: bool = False,
        smoke_runner: Optional[Callable[[str, str], Dict[str, Any]]] = None,
        qa8_runner: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Executes two-track gated rollback with automatic pre-rollback snapshot and non-destructive history."""
        pid = slugify_persona_id(persona_id)
        clean_author = "master" if str(author or "").strip().lower() in ("master", "owner", "user") else "persona"

        target = self.get_version(pid, target_version_id)
        if target is None:
            raise KeyError(f"Target version '{target_version_id}' not found for persona '{pid}'.")

        # 1. Always verify snapshot integrity first (even for emergency rollback!)
        ver = self.verify_snapshot(pid, target_version_id)
        if not ver["ok"]:
            raise VersionIntegrityError(
                f"Cannot rollback to corrupted snapshot '{target_version_id}': {ver['mismatches']}"
            )

        is_emergency = bool(emergency and clean_author == "master")
        is_approved_target = bool(target.get("approved"))
        qa8_result: Optional[Dict[str, Any]] = None
        smoke_result: Optional[Dict[str, Any]] = None

        # 2. Enforce two-track gate BEFORE touching live files
        if not is_emergency:
            if not is_approved_target:
                if not approved_by_master:
                    raise RollbackGateError(
                        f"Rollback to unapproved draft '{target_version_id}' requires approved_by_master=True and QA8 pass."
                    )
                if qa8_runner is None:
                    raise RollbackGateError(
                        f"Rollback to unapproved draft '{target_version_id}' requires qa8_runner verification."
                    )
                qa8_result = qa8_runner(pid, target_version_id)
                if not bool((qa8_result or {}).get("ok")):
                    raise RollbackGateError(
                        f"QA8 gate failed for unapproved rollback target '{target_version_id}'."
                    )

        # 3. Create automatic pre-rollback snapshot of current live state (non-destructive)
        pre_snap = self.create_snapshot(
            pid,
            reason=f"Auto pre-rollback snapshot before restoring {target_version_id}",
            author=clean_author,
            approved=False,
            pinned=False,
            deduplicate=True,
            enforce_reason_lint=False,
        )

        # 4. Restore files atomically from immutable snapshot
        snap_dir = self.versions_dir(pid) / target_version_id
        self._restore_bundle_files_atomic(pid, snap_dir, target.get("files") or {})

        # Verify restored live bundle matches target SHA-256 bit-for-bit
        live_after = self._collect_live_bundle(pid)
        live_hashes = {rel: hashlib.sha256(data).hexdigest() for rel, data in live_after.items()}
        restored_sha = compute_bundle_hash(live_hashes)
        if restored_sha != target["bundle_sha256"]:
            raise VersionIntegrityError(
                f"Post-restore SHA-256 mismatch: expected {target['bundle_sha256']}, got {restored_sha}"
            )

        # 5. Record restoration as a NEW version (never overwrite history)
        rb_reason = str(reason or "").strip() or (
            f"Emergency master rollback to {target_version_id}"
            if is_emergency
            else f"Rollback to {target_version_id}"
        )
        new_entry = self.create_snapshot(
            pid,
            reason=rb_reason,
            author=clean_author,
            approved=is_approved_target or bool(approved_by_master),
            pinned=False,
            restored_from=target_version_id,
            deduplicate=False,
            enforce_reason_lint=True,
        )

        # 6. Post-restore 3-probe smoke for approved targets (+ 24h QA8 due timestamp if model changed)
        reverify_due = ""
        if is_approved_target and not is_emergency:
            if smoke_runner is not None:
                smoke_result = smoke_runner(pid, new_entry["version_id"])
                self.record_eval(
                    pid,
                    new_entry["version_id"],
                    {"kind": "post_rollback_smoke3", "result": smoke_result},
                )
            if model_changed:
                reverify_due = _utc_iso(time.time() + 86400.0)
                with self._lock:
                    manifest = self.load_manifest(pid)
                    for v in manifest.get("versions") or []:
                        if v.get("version_id") == new_entry["version_id"]:
                            v["qa8_reverify_due_at"] = reverify_due
                            break
                    self._save_manifest(pid, manifest)
        elif qa8_result is not None:
            self.record_eval(
                pid,
                new_entry["version_id"],
                {"kind": "pre_rollback_qa8", "result": qa8_result},
            )

        return {
            "ok": True,
            "persona_id": pid,
            "target_version": target_version_id,
            "pre_rollback_version": pre_snap["version_id"],
            "new_version": new_entry["version_id"],
            "restored_sha256": restored_sha,
            "track": "emergency_master" if is_emergency else ("approved_fast" if is_approved_target else "unapproved_qa8"),
            "post_smoke": smoke_result,
            "pre_qa8": qa8_result,
            "qa8_reverify_due_at": reverify_due,
        }


# ----------------------------------------------------------------------
# Weekly / On-Demand AES-256-GCM Encrypted Offsite Backup (.locienc)
# ----------------------------------------------------------------------


def _derive_aes256_key(passphrase: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> bytes:
    pw = str(passphrase or "").encode("utf-8")
    if len(pw) < 8:
        raise BackupCryptoError("Backup passphrase must be at least 8 bytes long.")
    return hashlib.pbkdf2_hmac("sha256", pw, salt, int(iterations), dklen=32)


def _aesgcm_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise BackupCryptoError(
            "The 'cryptography' package is required for AES-256-GCM encrypted offsite backups."
        ) from exc
    return AESGCM(key).encrypt(nonce, plaintext, aad)


def _aesgcm_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise BackupCryptoError(
            "The 'cryptography' package is required for AES-256-GCM encrypted offsite backups."
        ) from exc
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, aad)
    except Exception as exc:
        raise BackupCryptoError("Encrypted backup authentication failed (wrong passphrase or corrupted archive).") from exc


def _pack_personas_targz(personas_dir: Path) -> Tuple[bytes, int, str]:
    root = Path(personas_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Personas directory not found: {root}")
    buf = io.BytesIO()
    file_count = 0
    hasher = hashlib.sha256()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
        for path in sorted(root.rglob("*")):
            if path.is_file() and path.name != BACKUP_STATE_FILENAME:
                rel = path.relative_to(root).as_posix()
                data = path.read_bytes()
                hasher.update(f"{rel}:{hashlib.sha256(data).hexdigest()}\n".encode("utf-8"))
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                info.mtime = int(path.stat().st_mtime)
                tf.addfile(info, io.BytesIO(data))
                file_count += 1
    return buf.getvalue(), file_count, hasher.hexdigest()


def export_encrypted_backup(
    personas_dir: Path | str,
    dest_path: Path | str,
    *,
    passphrase: str,
    note: str = "",
    iterations: int = PBKDF2_ITERATIONS,
) -> Dict[str, Any]:
    """Exports the entire gitignored `personas/` tree into an AES-256-GCM `.locienc` archive."""
    pdir = Path(personas_dir)
    dest = Path(dest_path)
    if dest.is_dir():
        dest = dest / f"loci_personas_backup_{_stamp_compact()}.locienc"
    elif dest.suffix.lower() != ".locienc":
        dest = dest.with_suffix(".locienc")

    plaintext, file_count, payload_sha256 = _pack_personas_targz(pdir)
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_aes256_key(passphrase, salt, iterations=iterations)

    header_obj = {
        "format": "locienc",
        "version": 1,
        "cipher": "AES-256-GCM",
        "kdf": "PBKDF2-HMAC-SHA256",
        "iterations": int(iterations),
        "salt_hex": salt.hex(),
        "nonce_hex": nonce.hex(),
        "created_at": _utc_iso(),
        "file_count": file_count,
        "payload_sha256": payload_sha256,
        "note": str(note or "")[:160],
    }
    header_bytes = json.dumps(header_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    aad = ENCRYPTED_ARCHIVE_MAGIC + struct.pack(">I", len(header_bytes)) + header_bytes
    ciphertext = _aesgcm_encrypt(key, nonce, plaintext, aad)

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_bytes(aad + ciphertext)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    state_path = pdir / BACKUP_STATE_FILENAME
    state_payload = {
        "last_backup_at": header_obj["created_at"],
        "last_backup_ts": round(time.time(), 3),
        "last_dest": str(dest),
        "file_count": file_count,
        "payload_sha256": payload_sha256,
    }
    _atomic_write_json(state_path, state_payload)

    return {
        "ok": True,
        "archive_path": str(dest),
        "archive_bytes": dest.stat().st_size,
        "file_count": file_count,
        "payload_sha256": payload_sha256,
        "created_at": header_obj["created_at"],
    }


def _read_and_decrypt_archive(archive_path: Path | str, *, passphrase: str) -> Tuple[Dict[str, Any], bytes]:
    raw = Path(archive_path).read_bytes()
    if len(raw) < len(ENCRYPTED_ARCHIVE_MAGIC) + 4 or not raw.startswith(ENCRYPTED_ARCHIVE_MAGIC):
        raise BackupCryptoError("Invalid archive magic header (expected LOCIENC1).")
    hlen = struct.unpack(">I", raw[len(ENCRYPTED_ARCHIVE_MAGIC) : len(ENCRYPTED_ARCHIVE_MAGIC) + 4])[0]
    h_end = len(ENCRYPTED_ARCHIVE_MAGIC) + 4 + hlen
    if h_end >= len(raw):
        raise BackupCryptoError("Truncated archive header.")
    header_bytes = raw[len(ENCRYPTED_ARCHIVE_MAGIC) + 4 : h_end]
    header = json.loads(header_bytes.decode("utf-8"))
    salt = bytes.fromhex(str(header["salt_hex"]))
    nonce = bytes.fromhex(str(header["nonce_hex"]))
    iterations = int(header.get("iterations") or PBKDF2_ITERATIONS)
    aad = raw[:h_end]
    ciphertext = raw[h_end:]
    key = _derive_aes256_key(passphrase, salt, iterations=iterations)
    plaintext = _aesgcm_decrypt(key, nonce, ciphertext, aad)
    return header, plaintext


def verify_encrypted_backup(archive_path: Path | str, *, passphrase: str) -> Dict[str, Any]:
    """Authenticates and verifies an encrypted `.locienc` archive without extracting to disk."""
    header, plaintext = _read_and_decrypt_archive(archive_path, passphrase=passphrase)
    hasher = hashlib.sha256()
    count = 0
    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:gz") as tf:
        for member in sorted(tf.getmembers(), key=lambda m: m.name):
            if member.isfile():
                fh = tf.extractfile(member)
                data = fh.read() if fh is not None else b""
                hasher.update(f"{member.name}:{hashlib.sha256(data).hexdigest()}\n".encode("utf-8"))
                count += 1
    actual_sha = hasher.hexdigest()
    ok = actual_sha == str(header.get("payload_sha256") or "") and count == int(header.get("file_count") or 0)
    return {
        "ok": ok,
        "file_count": count,
        "payload_sha256": actual_sha,
        "created_at": header.get("created_at", ""),
    }


def restore_encrypted_backup(
    archive_path: Path | str,
    dest_personas_dir: Path | str,
    *,
    passphrase: str,
    overwrite: bool = False,
) -> Dict[str, Any]:
    """Safely extracts a verified `.locienc` archive into `dest_personas_dir` (blocks path traversal)."""
    header, plaintext = _read_and_decrypt_archive(archive_path, passphrase=passphrase)
    dest = Path(dest_personas_dir).resolve()
    if dest.exists() and any(dest.iterdir()) and not overwrite:
        raise FileExistsError(f"Destination personas directory is non-empty (pass overwrite=True): {dest}")
    dest.mkdir(parents=True, exist_ok=True)
    restored = 0
    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            target = (dest / member.name).resolve()
            if dest not in target.parents and target != dest:
                raise BackupCryptoError(f"Blocked unsafe tar member path traversal: {member.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            fh = tf.extractfile(member)
            if fh is not None:
                target.write_bytes(fh.read())
                restored += 1
    return {
        "ok": True,
        "restored_files": restored,
        "dest": str(dest),
        "created_at": header.get("created_at", ""),
    }


def backup_due_status(
    personas_dir: Path | str,
    *,
    interval_days: int = DEFAULT_WEEKLY_BACKUP_DAYS,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Reports whether the weekly encrypted offsite backup is due."""
    pdir = Path(personas_dir)
    st = _read_json_dict(pdir / BACKUP_STATE_FILENAME)
    cur_now = time.time() if now is None else float(now)
    last_ts = float(st.get("last_backup_ts") or 0.0)
    age_days = ((cur_now - last_ts) / 86400.0) if last_ts > 0 else None
    due = (age_days is None) or (age_days >= float(interval_days))
    return {
        "due": due,
        "interval_days": int(interval_days),
        "last_backup_at": str(st.get("last_backup_at") or ""),
        "last_dest": str(st.get("last_dest") or ""),
        "age_days": round(age_days, 2) if age_days is not None else None,
    }


__all__ = [
    "BACKUP_STATE_FILENAME",
    "BackupCryptoError",
    "DEFAULT_MAX_UNAPPROVED_DAYS",
    "DEFAULT_MAX_UNAPPROVED_DRAFTS",
    "DEFAULT_WEEKLY_BACKUP_DAYS",
    "ENCRYPTED_ARCHIVE_MAGIC",
    "EVALS_FILENAME",
    "MANIFEST_FILENAME",
    "PromptVersionManager",
    "RollbackGateError",
    "VersionIntegrityError",
    "backup_due_status",
    "compute_bundle_hash",
    "export_encrypted_backup",
    "normalize_lf_bytes",
    "restore_encrypted_backup",
    "sha256_lf_file",
    "verify_encrypted_backup",
]
