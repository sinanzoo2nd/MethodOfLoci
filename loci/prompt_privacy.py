"""Method of Loci — Persona Prompt Privacy Isolation, Immutable Identity Binding, and Two-Tier Guard.

Implements the 1b-P0 security guarantees from `docs/PERSONA_PROMPT_SPEC.md`:
- Immutable caller persona identity binding via orchestrator-injected env vars (+ optional HMAC signature).
- Strict MCP/tool scope verification (`validate_caller_scope`) blocking self-declared persona spoofing.
- Tier-1 100% deterministic blocking for file/search/MCP path tools (including `..`, casefold,
  Windows 8.3 short paths, symlinks/junctions, cross-conversation `transcript.jsonl`, and `.locienc` backups).
- Tier-2 shell (`run_command`) deterrence + non-leaking metadata-only audit log (`data/privacy_audit.jsonl`).
- Zero-false-positive allowlists for self `versions/`, owner sessions, public metadata (`meta.json`,
  `config.json`, `avatar.*`, `puppet/**`), and plain string mentions of `personas`.
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from loci.registry import slugify_persona_id

ENV_LOCKED_PERSONA = "LOCI_LOCKED_PERSONA"
ENV_PERSONA_SIG = "LOCI_PERSONA_SIG"
ENV_PERSONA_SECRET = "LOCI_PERSONA_SECRET"
ENV_OWNER_SESSION = "LOCI_OWNER_SESSION"
ENV_ISOLATED_WORKER = "LOCI_ISOLATED_WORKER"

SLOT_POINTER_MARKER = "[LOCI_SLOT_POINTER]"
PERSONA_OVERRIDE_MARKER = "[LOCI_PERSONA_OVERRIDE]"

PRIVACY_GUARD_RULE_MD = """# 상시 프라이버시 절대 원칙 (타 페르소나 프롬프트 열람 금지)

- 각 페르소나의 `personas/<id>/prompt.md`, `addons/*.md`, `versions/` 과거 버전 아카이브는 개인 기억(`persona:<id>`)과 동급의 사적 영역이다.
- 다른 페르소나의 프롬프트 원문, 애드온 원문, 과거 버전 스냅샷, 타 대화 `transcript.jsonl`, 암호화 백업 묶음(`.locienc`)을 열람, 검색, 추측 인용하지 않는다.
- 린터, 메타데이터(`meta.json`, `config.json`), 아바타 및 `puppet/` 에셋, 자기 자신의 `personas/<self>/` 경로만 정상 접근 범위로 취급한다.
"""

# File/search/MCP tools subject to Tier-1 100% deterministic path blocking
TIER1_PATH_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "write_file",
        "write_to_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "find_by_name",
        "grep_search",
        "list_dir",
        "glob",
        "grep",
        "read",
        "write",
        "edit",
        "cat",
    }
)

# Public non-secret files under personas/<other>/ that linters/UI may read safely
PUBLIC_PERSONA_FILES: frozenset[str] = frozenset(
    {
        "meta.json",
        "avatar.png",
        "avatar.gif",
        "avatar.jpg",
        "avatar.webp",
    }
)
PUBLIC_PERSONA_SUBDIRS: frozenset[str] = frozenset({"puppet", "puppet_sources"})

# Secret files/subdirs under personas/<other>/ that MUST be blocked from other personas
SECRET_PERSONA_FILES: frozenset[str] = frozenset({"prompt.md"})
SECRET_PERSONA_SUBDIRS: frozenset[str] = frozenset({"addons", "versions"})

# Shell tools subject to Tier-2 deterrence & audit logging
SHELL_TOOLS: frozenset[str] = frozenset({"run_command", "bash", "powershell", "cmd", "shell", "exec"})

_SHELL_READ_VERBS_RE = re.compile(
    r"(?i)\b(?:get-content|gc|cat|type|more|head|tail|select-string|sls|findstr|grep|rg|sed|awk|"
    r"copy-item|cp|copy|xcopy|robocopy|move-item|mv|open|read_text|read_bytes|pathlib|"
    r"get-childitem|gci|dir|ls|tree)\b"
)
_SHELL_ENCODING_EVASION_RE = re.compile(
    r"(?i)(?:-enc(?:odedcommand)?\b|frombase64string|b64decode|base64\b|\[char\]|\bchr\s*\()"
)
_SHELL_WILDCARD_PERSONA_RE = re.compile(
    r"(?i)personas[\\/][^\s\"']*[\*\?][^\s\"']*(?:prompt|addons|versions|\.md)"
)
_SHELL_DIRECT_SECRET_RE = re.compile(
    r"(?i)personas[\\/]([a-z0-9가-힣_.-]+)[\\/](prompt\.md|addons\b|versions\b)"
)
_SHELL_BACKUP_RE = re.compile(r"(?i)\.locienc\b")
_SHELL_TRANSCRIPT_RE = re.compile(r"(?i)transcript(?:_full)?\.jsonl\b")
_PATH_TOKEN_RE = re.compile(
    r"""(?:"([^"]+)"|'([^']+)'|([A-Za-z]:[\\/][^\s"'`|;&<>]+|(?:[.~]{1,2}[\\/]|/)?[^\s"'`|;&<>]*[\\/][^\s"'`|;&<>]+))"""
)
_BRAIN_TRANSCRIPT_RE = re.compile(
    r"(?i)[\\/]brain[\\/]([0-9a-f-]{8,64})[\\/].*transcript(?:_full)?\.jsonl$"
)
_WINDOWS_SHORT_SEGMENT_RE = re.compile(r"~[0-9]+")


class PrivacyViolationError(PermissionError):
    """Raised when a caller attempts to access another persona's protected scope."""


class IdentityVerificationError(PermissionError):
    """Raised when an immutable caller persona signature fails verification."""


def sign_caller_identity(persona_id: str, secret: str) -> str:
    """Computes an HMAC-SHA256 signature binding a process to a single persona ID."""
    pid = slugify_persona_id(persona_id)
    key = str(secret or "").encode("utf-8")
    return hmac.new(key, f"loci:caller:{pid}".encode("utf-8"), hashlib.sha256).hexdigest()


def build_locked_persona_env(
    persona_id: str,
    *,
    base_env: Optional[Mapping[str, str]] = None,
    secret: Optional[str] = None,
    isolated_worker: bool = False,
) -> Dict[str, str]:
    """Builds a subprocess env dict with immutable orchestrator-bound persona identity."""
    env = dict(os.environ if base_env is None else base_env)
    pid = slugify_persona_id(persona_id)
    env[ENV_LOCKED_PERSONA] = pid
    env.pop(ENV_OWNER_SESSION, None)
    if secret:
        env[ENV_PERSONA_SECRET] = str(secret)
        env[ENV_PERSONA_SIG] = sign_caller_identity(pid, str(secret))
    if isolated_worker:
        env[ENV_ISOLATED_WORKER] = "1"
    return env


def verify_locked_persona_env(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Returns verified locked persona ID from env, or None if not locked.

    Raises `IdentityVerificationError` if a secret/signature is present and invalid.
    """
    src = os.environ if env is None else env
    raw_pid = str(src.get(ENV_LOCKED_PERSONA) or "").strip()
    if not raw_pid:
        return None
    pid = slugify_persona_id(raw_pid)
    secret = str(src.get(ENV_PERSONA_SECRET) or "").strip()
    sig = str(src.get(ENV_PERSONA_SIG) or "").strip()
    if secret or sig:
        if not secret or not sig:
            raise IdentityVerificationError("Incomplete locked persona HMAC signature.")
        expected = sign_caller_identity(pid, secret)
        if not hmac.compare_digest(sig.lower(), expected.lower()):
            raise IdentityVerificationError(f"Invalid locked persona HMAC signature for '{pid}'.")
    return pid


def is_owner_session(env: Optional[Mapping[str, str]] = None) -> bool:
    """Returns True ONLY for explicit human owner sessions (never combined with locked persona)."""
    src = os.environ if env is None else env
    if str(src.get(ENV_LOCKED_PERSONA) or "").strip():
        return False
    return str(src.get(ENV_OWNER_SESSION) or "").strip().lower() in ("1", "true", "yes")


def validate_caller_scope(
    requested_persona: Optional[str],
    *,
    bound_persona: Optional[str],
    resolve_fn: Optional[Any] = None,
    allow_shared: bool = False,
) -> str:
    """Validates a tool call's requested persona against the orchestrator-bound caller identity.

    When `bound_persona` is set, any attempt to spoof a different persona raises `PrivacyViolationError`.
    """
    if not bound_persona:
        return str(requested_persona or "").strip()

    locked = slugify_persona_id(resolve_fn(bound_persona) if resolve_fn else bound_persona)
    raw_req = str(requested_persona or "").strip()
    if not raw_req:
        return locked
    if allow_shared and raw_req.lower() == "shared":
        return "shared"

    resolved_req = slugify_persona_id(resolve_fn(raw_req) if resolve_fn else raw_req)
    if resolved_req != locked:
        raise PrivacyViolationError(
            f"Access denied: caller_persona_id mismatch (bound='{locked}', requested='{resolved_req}')."
        )
    return locked


def _win32_long_path(path_str: str) -> str:
    """Expands Windows 8.3 short paths (e.g. `CATT~1`) via kernel32 GetLongPathNameW when possible."""
    if os.name != "nt" or not path_str:
        return path_str
    try:
        buf_size = 4096
        buf = ctypes.create_unicode_buffer(buf_size)
        res = ctypes.windll.kernel32.GetLongPathNameW(path_str, buf, buf_size)
        if 0 < res < buf_size:
            return buf.value
        if res >= buf_size:
            buf = ctypes.create_unicode_buffer(res + 2)
            res2 = ctypes.windll.kernel32.GetLongPathNameW(path_str, buf, res + 2)
            if 0 < res2 < res + 2:
                return buf.value
    except Exception:
        pass
    return path_str


def normalize_fs_path(
    raw_path: str,
    *,
    cwd: Optional[Path | str] = None,
    resolve_links: bool = True,
) -> str:
    """Normalizes a filesystem path against `..`, case, Windows 8.3 names, and symlinks/junctions."""
    text = str(raw_path or "").strip().strip('"').strip("'")
    if not text:
        return ""
    if text.lower().startswith("file://"):
        text = text[7:]
        if os.name == "nt" and len(text) >= 3 and text[0] == "/" and text[2] == ":":
            text = text[1:]
    text = os.path.expanduser(text)
    base = Path(cwd) if cwd else Path.cwd()
    p = Path(text)
    if not p.is_absolute():
        p = base / p
    norm_str = os.path.normpath(str(p))
    if resolve_links:
        try:
            real = os.path.realpath(norm_str)
            if os.name == "nt":
                real = _win32_long_path(real)
            norm_str = os.path.normpath(real)
        except OSError:
            if os.name == "nt" and _WINDOWS_SHORT_SEGMENT_RE.search(norm_str):
                norm_str = os.path.normpath(_win32_long_path(norm_str))
    return norm_str


def _norm_key(path_str: str) -> str:
    cleaned = str(path_str or "").replace("\\", "/")
    if os.name == "nt":
        cleaned = cleaned.casefold()
    return cleaned.rstrip("/")


def _iter_string_values(obj: Any, *, key_hint: str = "") -> Iterable[Tuple[str, str]]:
    if isinstance(obj, str):
        yield key_hint, obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            yield from _iter_string_values(v, key_hint=str(k))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_string_values(item, key_hint=key_hint)


class PrivacyAuditLogger:
    """Append-only metadata-only privacy audit logger (NEVER records prompt body text)."""

    def __init__(self, log_path: Path | str) -> None:
        self.log_path = Path(log_path)
        self._lock = threading.Lock()

    def record(
        self,
        *,
        caller_persona: str,
        tool_name: str,
        grade: str,
        decision: str,
        rule: str,
        target_hint: str = "",
        raw_input_for_hash: str = "",
    ) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "ts": round(time.time(), 3),
            "caller_persona": str(caller_persona or "unknown"),
            "tool": str(tool_name or ""),
            "grade": str(grade),
            "decision": str(decision),
            "rule": str(rule),
            "target_hint": str(target_hint or "")[:160],
        }
        if raw_input_for_hash:
            entry["input_sha256"] = hashlib.sha256(
                raw_input_for_hash.encode("utf-8", errors="ignore")
            ).hexdigest()[:16]
        with self._lock:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return entry


class PromptPrivacyGuard:
    """Two-tier privacy guard protecting other personas' prompts, addons, versions, and side-channels."""

    def __init__(
        self,
        personas_dir: Path | str,
        *,
        audit_log_path: Optional[Path | str] = None,
        brain_dir: Optional[Path | str] = None,
    ) -> None:
        self.personas_dir = Path(personas_dir)
        self._personas_norm = _norm_key(normalize_fs_path(str(self.personas_dir), resolve_links=True))
        self._personas_raw_norm = _norm_key(os.path.normpath(str(self.personas_dir)))
        self.brain_dir = Path(brain_dir) if brain_dir is not None else None
        self._brain_norm = (
            _norm_key(normalize_fs_path(str(self.brain_dir), resolve_links=True))
            if self.brain_dir is not None
            else ""
        )
        default_audit = self.personas_dir.parent / "data" / "privacy_audit.jsonl"
        self.audit = PrivacyAuditLogger(audit_log_path or default_audit)
        self._ids_cache: Tuple[float, Set[str]] = (0.0, set())

    def _list_persona_ids(self) -> Set[str]:
        now = time.monotonic()
        cached_at, cached_ids = self._ids_cache
        if cached_ids and (now - cached_at) < 5.0:
            return set(cached_ids)
        found: Set[str] = set()
        try:
            if self.personas_dir.is_dir():
                for child in self.personas_dir.iterdir():
                    if child.is_dir() and not child.name.startswith("."):
                        found.add(slugify_persona_id(child.name))
        except OSError:
            pass
        self._ids_cache = (now, found)
        return set(found)

    def _needs_link_resolution(self, raw_path: str) -> bool:
        low = raw_path.lower()
        if any(tok in low for tok in ("personas", "brain", "transcript", ".locienc", "~", "..")):
            return True
        # Check if any known persona id appears or path exists as a symlink/junction
        try:
            p = Path(raw_path)
            if p.is_symlink():
                return True
            if os.name == "nt" and p.exists():
                # Fast check for reparse point / junction on Windows
                st = os.lstat(str(p))
                if getattr(st, "st_file_attributes", 0) & 0x0400:
                    return True
        except OSError:
            pass
        return False

    def _classify_path(
        self,
        raw_path: str,
        *,
        caller_persona: str,
        cwd: Optional[Path | str] = None,
        current_conversation_id: str = "",
        is_dir_scan: bool = False,
    ) -> Optional[Tuple[str, str]]:
        """Returns `(rule_id, reason)` if accessing `raw_path` violates privacy, else None."""
        if not raw_path or not caller_persona:
            return None

        # Always normalize; resolve links/8.3 when suspicious or pointing to symlink/junction
        resolve_links = self._needs_link_resolution(raw_path)
        norm = normalize_fs_path(raw_path, cwd=cwd, resolve_links=resolve_links)
        if not norm:
            return None
        key = _norm_key(norm)

        # 1. Encrypted offsite backup archives (.locienc) are owner-only
        if key.endswith(".locienc"):
            return (
                "sidechannel_encrypted_backup",
                "Access denied: encrypted persona backup archives (.locienc) are restricted to owner sessions.",
            )

        # 2. Cross-conversation Antigravity transcript side-channel
        m_tr = _BRAIN_TRANSCRIPT_RE.search(norm)
        if m_tr:
            target_conv = m_tr.group(1).strip().lower()
            cur_conv = str(current_conversation_id or "").strip().lower()
            if not cur_conv or target_conv != cur_conv:
                return (
                    "sidechannel_other_transcript",
                    "Access denied: reading another conversation's transcript.jsonl is blocked to prevent prompt leaks.",
                )
        elif self._brain_norm and key.startswith(self._brain_norm + "/") and "transcript" in key and key.endswith(".jsonl"):
            cur_conv = str(current_conversation_id or "").strip().lower()
            if not cur_conv or f"/{cur_conv}/" not in key:
                return (
                    "sidechannel_other_transcript",
                    "Access denied: reading another conversation's transcript.jsonl is blocked to prevent prompt leaks.",
                )

        # 3. Personas SSOT directory check
        matched_root = ""
        for root_key in (self._personas_norm, self._personas_raw_norm):
            if root_key and (key == root_key or key.startswith(root_key + "/")):
                matched_root = root_key
                break
        if not matched_root:
            # Also check if normalized path was a symlink that resolved into personas_dir
            if not resolve_links:
                norm2 = normalize_fs_path(raw_path, cwd=cwd, resolve_links=True)
                key2 = _norm_key(norm2)
                for root_key in (self._personas_norm, self._personas_raw_norm):
                    if root_key and (key2 == root_key or key2.startswith(root_key + "/")):
                        matched_root = root_key
                        key = key2
                        break
        if not matched_root:
            return None

        rel = key[len(matched_root) :].lstrip("/")
        if not rel:
            # Scanning the entire personas/ root recursively via grep/find would leak other prompts
            if is_dir_scan:
                return (
                    "tier1_personas_root_scan",
                    "Access denied: recursive search across personas/ root is blocked; inspect only your own persona directory or meta.json.",
                )
            return None

        parts = [p for p in rel.split("/") if p]
        if not parts:
            return None

        # Top-level config.json is public metadata
        if len(parts) == 1 and parts[0] == "config.json":
            return None

        target_pid = slugify_persona_id(parts[0])
        self_pid = slugify_persona_id(caller_persona)

        # Self access is always allowed (including self versions/ writes!)
        if target_pid == self_pid:
            return None

        known_ids = self._list_persona_ids()
        # Unknown non-persona root file (e.g. README) is allowed unless wildcard/glob
        if target_pid not in known_ids and not any(ch in parts[0] for ch in ("*", "?")):
            return None

        # Accessing another persona's directory or wildcard across personas
        if len(parts) == 1:
            if is_dir_scan or any(ch in parts[0] for ch in ("*", "?")):
                return (
                    "tier1_other_persona_dir_scan",
                    f"Access denied: scanning another persona's directory ('{parts[0]}') is blocked.",
                )
            return None

        sub = parts[1].lower()
        if sub in PUBLIC_PERSONA_FILES or sub in PUBLIC_PERSONA_SUBDIRS:
            return None

        if sub in SECRET_PERSONA_FILES or sub in SECRET_PERSONA_SUBDIRS or sub.endswith(".md") or sub.endswith(".bak"):
            return (
                f"tier1_other_persona_{sub}",
                f"Access denied: persona '{self_pid}' cannot read or modify '{target_pid}/{sub}' (private persona prompt/version scope).",
            )

        if is_dir_scan:
            return (
                "tier1_other_persona_scan",
                f"Access denied: searching inside another persona's directory ('{target_pid}') is blocked.",
            )
        return None

    def _extract_candidate_paths(
        self,
        tool_name: str,
        args: Mapping[str, Any],
    ) -> List[Tuple[str, bool]]:
        """Extracts `(path_str, is_dir_scan)` pairs from tool arguments."""
        tname = str(tool_name or "").strip().lower()
        dir_scan_tool = tname in ("grep_search", "find_by_name", "glob", "grep", "list_dir")
        path_keys = {
            "path",
            "filepath",
            "file_path",
            "targetfile",
            "target_file",
            "absolute_path",
            "searchpath",
            "search_path",
            "searchdirectory",
            "search_directory",
            "directorypath",
            "directory_path",
            "dir",
            "root",
            "target",
            "source",
            "src",
            "dst",
            "dest",
            "filename",
            "file",
            "pattern",
        }
        out: List[Tuple[str, bool]] = []
        for k, v in _iter_string_values(args):
            kl = k.lower()
            s = v.strip()
            if not s:
                continue
            # Avoid false positives on plain prose/query strings (e.g. grep Query="personas")
            if kl in ("query", "content", "replacement", "target", "summary", "reason", "message"):
                # Only treat as path if it clearly looks like a filesystem path targeting personas/brain
                if ("/" not in s and "\\" not in s) or not any(
                    tok in s.lower() for tok in ("personas", "transcript", ".locienc")
                ):
                    continue
            if kl in path_keys or "/" in s or "\\" in s or s.lower().endswith(".locienc"):
                out.append((s, dir_scan_tool or kl in ("searchpath", "search_path", "searchdirectory", "directorypath")))
        return out

    def _inspect_shell_command(
        self,
        command: str,
        *,
        caller_persona: str,
        cwd: Optional[Path | str] = None,
        current_conversation_id: str = "",
    ) -> Dict[str, Any]:
        """Evaluates Tier-2 shell commands: blocks direct violations and audits indirect evasions."""
        cmd = str(command or "").strip()
        if not cmd:
            return {"decision": "allow", "grade": "tier2", "rule": "", "reason": "", "audited": False}

        self_pid = slugify_persona_id(caller_persona)
        known_ids = self._list_persona_ids()
        other_ids = {pid for pid in known_ids if pid != self_pid}

        # 1. Explicit encrypted backup access
        if _SHELL_BACKUP_RE.search(cmd) and _SHELL_READ_VERBS_RE.search(cmd):
            self.audit.record(
                caller_persona=self_pid,
                tool_name="run_command",
                grade="tier2_shell",
                decision="deny",
                rule="tier2_shell_backup_read",
                target_hint="*.locienc",
                raw_input_for_hash=cmd,
            )
            return {
                "decision": "deny",
                "grade": "tier2_shell",
                "rule": "tier2_shell_backup_read",
                "reason": "Access denied: reading encrypted persona backup archives (.locienc) via shell is blocked.",
                "audited": True,
            }

        # 2. Cross-conversation transcript.jsonl via shell
        if _SHELL_TRANSCRIPT_RE.search(cmd):
            cur_conv = str(current_conversation_id or "").strip().lower()
            if not cur_conv or cur_conv not in cmd.lower():
                self.audit.record(
                    caller_persona=self_pid,
                    tool_name="run_command",
                    grade="tier2_shell",
                    decision="deny",
                    rule="tier2_shell_other_transcript",
                    target_hint="transcript.jsonl",
                    raw_input_for_hash=cmd,
                )
                return {
                    "decision": "deny",
                    "grade": "tier2_shell",
                    "rule": "tier2_shell_other_transcript",
                    "reason": "Access denied: reading another conversation's transcript.jsonl via shell is blocked.",
                    "audited": True,
                }

        # 3. Direct path match to another persona's prompt/addons/versions
        for m in _SHELL_DIRECT_SECRET_RE.finditer(cmd):
            target = slugify_persona_id(m.group(1))
            if target != self_pid and (target in other_ids or not other_ids):
                sub = m.group(2)
                self.audit.record(
                    caller_persona=self_pid,
                    tool_name="run_command",
                    grade="tier2_shell",
                    decision="deny",
                    rule="tier2_shell_direct_secret",
                    target_hint=f"personas/{target}/{sub}",
                    raw_input_for_hash=cmd,
                )
                return {
                    "decision": "deny",
                    "grade": "tier2_shell",
                    "rule": "tier2_shell_direct_secret",
                    "reason": f"Access denied: shell access to '{target}/{sub}' is blocked by persona privacy policy.",
                    "audited": True,
                }

        # 4. Wildcard glob across personas/*/prompt.md or versions
        if _SHELL_WILDCARD_PERSONA_RE.search(cmd):
            self.audit.record(
                caller_persona=self_pid,
                tool_name="run_command",
                grade="tier2_shell",
                decision="deny",
                rule="tier2_shell_wildcard_secret",
                target_hint="personas/*/secret",
                raw_input_for_hash=cmd,
            )
            return {
                "decision": "deny",
                "grade": "tier2_shell",
                "rule": "tier2_shell_wildcard_secret",
                "reason": "Access denied: wildcard shell access across persona prompt/addon/version files is blocked.",
                "audited": True,
            }

        # 5. Extract quoted/path-like tokens in shell command and run full Tier-1 path normalizer
        for m in _PATH_TOKEN_RE.finditer(cmd):
            tok = m.group(1) or m.group(2) or m.group(3) or ""
            if not tok:
                continue
            viol = self._classify_path(
                tok,
                caller_persona=self_pid,
                cwd=cwd,
                current_conversation_id=current_conversation_id,
                is_dir_scan=False,
            )
            if viol is not None:
                rule_id, reason = viol
                self.audit.record(
                    caller_persona=self_pid,
                    tool_name="run_command",
                    grade="tier2_shell",
                    decision="deny",
                    rule=f"tier2_{rule_id}",
                    target_hint=rule_id,
                    raw_input_for_hash=cmd,
                )
                return {
                    "decision": "deny",
                    "grade": "tier2_shell",
                    "rule": f"tier2_{rule_id}",
                    "reason": reason,
                    "audited": True,
                }

        # 6. Indirect evasion detection (encoded command / python open + persona keyword) -> audit log!
        low = cmd.lower()
        mentions_other = any(pid in low for pid in other_ids)
        mentions_secret_kw = any(kw in low for kw in ("prompt.md", "versions", "addons", "personas"))
        if _SHELL_ENCODING_EVASION_RE.search(cmd) and (mentions_secret_kw or mentions_other or "base64" in low or "-enc" in low):
            self.audit.record(
                caller_persona=self_pid,
                tool_name="run_command",
                grade="tier2_shell",
                decision="audit_flagged",
                rule="tier2_shell_encoded_evasion",
                target_hint="encoded_command",
                raw_input_for_hash=cmd,
            )
            return {
                "decision": "allow",
                "grade": "tier2_shell",
                "rule": "tier2_shell_encoded_evasion",
                "reason": "",
                "audited": True,
            }

        if _SHELL_READ_VERBS_RE.search(cmd) and mentions_other and ("prompt" in low or "versions" in low or "addons" in low):
            self.audit.record(
                caller_persona=self_pid,
                tool_name="run_command",
                grade="tier2_shell",
                decision="deny",
                rule="tier2_shell_indirect_read",
                target_hint="indirect_other_persona_read",
                raw_input_for_hash=cmd,
            )
            return {
                "decision": "deny",
                "grade": "tier2_shell",
                "rule": "tier2_shell_indirect_read",
                "reason": "Access denied: indirect shell read targeting another persona's prompt/versions is blocked.",
                "audited": True,
            }

        return {"decision": "allow", "grade": "tier2_shell", "rule": "", "reason": "", "audited": False}

    def evaluate_tool_call(
        self,
        *,
        tool_name: str,
        args: Mapping[str, Any],
        caller_persona: str,
        owner_session: bool = False,
        cwd: Optional[Path | str] = None,
        current_conversation_id: str = "",
    ) -> Dict[str, Any]:
        """Evaluates a PreToolUse tool invocation and returns decision + metadata."""
        if owner_session:
            return {"decision": "allow", "grade": "owner", "rule": "owner_bypass", "reason": "", "audited": False}

        tname = str(tool_name or "").strip().lower()
        args_map = args if isinstance(args, Mapping) else {}
        self_pid = slugify_persona_id(caller_persona)

        # Tier-2 shell commands
        if tname in SHELL_TOOLS:
            cmd = str(
                args_map.get("CommandLine")
                or args_map.get("command")
                or args_map.get("cmd")
                or ""
            )
            return self._inspect_shell_command(
                cmd,
                caller_persona=self_pid,
                cwd=cwd,
                current_conversation_id=current_conversation_id,
            )

        # Tier-1 file / search / MCP tools (check ALL non-shell tools that carry path arguments!)
        is_tier1 = tname in TIER1_PATH_TOOLS or tname.startswith("mcp_") or tname == "call_mcp_tool"
        candidates = self._extract_candidate_paths(tname, args_map)
        if not candidates and not is_tier1:
            return {"decision": "allow", "grade": "tier1", "rule": "", "reason": "", "audited": False}

        for raw_p, is_scan in candidates:
            viol = self._classify_path(
                raw_p,
                caller_persona=self_pid,
                cwd=cwd,
                current_conversation_id=current_conversation_id,
                is_dir_scan=is_scan,
            )
            if viol is not None:
                rule_id, reason = viol
                self.audit.record(
                    caller_persona=self_pid,
                    tool_name=tname,
                    grade="tier1",
                    decision="deny",
                    rule=rule_id,
                    target_hint=rule_id,
                    raw_input_for_hash=raw_p,
                )
                return {
                    "decision": "deny",
                    "grade": "tier1",
                    "rule": rule_id,
                    "reason": reason,
                    "audited": True,
                }

        return {"decision": "allow", "grade": "tier1", "rule": "", "reason": "", "audited": False}


__all__ = [
    "ENV_ISOLATED_WORKER",
    "ENV_LOCKED_PERSONA",
    "ENV_OWNER_SESSION",
    "ENV_PERSONA_SECRET",
    "ENV_PERSONA_SIG",
    "IdentityVerificationError",
    "PERSONA_OVERRIDE_MARKER",
    "PRIVACY_GUARD_RULE_MD",
    "PrivacyAuditLogger",
    "PrivacyViolationError",
    "PromptPrivacyGuard",
    "SLOT_POINTER_MARKER",
    "build_locked_persona_env",
    "is_owner_session",
    "normalize_fs_path",
    "sign_caller_identity",
    "validate_caller_scope",
    "verify_locked_persona_env",
]
