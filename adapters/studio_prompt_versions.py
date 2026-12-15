"""Human-Owner Persona Studio Tab & Presenter for Immutable Prompt Versions, Diff, Rollback, and Encrypted Backup.

Strict privacy & architectural boundary (`docs/PERSONA_PROMPT_SPEC.md` & #97):
- ZERO imports or references to `palace.db`, `MemoryPalace`, or `loci.storage`.
- Operates exclusively on `loci.prompt_versions`, `loci.prompt_lint`, and `loci.registry`.
- Designed to embed cleanly inside `PersonaStudioApp` as tab `05 버전 · 백업 versions/`.
"""

from __future__ import annotations

import difflib
import json
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from loci.mood import CANONICAL_MOODS
from loci.prompt_lint import (
    CANONICAL_HEADER_ORDER,
    CORE_HARD_CAP_CHARS,
    CORE_RECOMMENDED_CHARS,
    lint_core_prompt,
    parse_h1_sections,
)
from loci.prompt_versions import (
    DEFAULT_MAX_UNAPPROVED_DAYS,
    DEFAULT_MAX_UNAPPROVED_DRAFTS,
    PromptVersionManager,
    backup_due_status,
    export_encrypted_backup,
)
from loci.registry import PersonaStore


# ----------------------------------------------------------------------
# Pure Presenter Helpers (headless unit-testable without Tk widgets)
# ----------------------------------------------------------------------


def compute_prompt_lint_badge(
    prompt_text: str,
    *,
    addon_texts: Optional[Mapping[str, str]] = None,
    puppet_json_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Computes a concise live 1a lint badge state (`ok` | `warn` | `err` | `info`) for the prompt editor header.

    Legacy/freeform prompts without canonical 1a English H1 sections (`# Identity`, `# Speech Style`, etc.)
    receive a calm neutral `info` badge so bundled third-party example prompts and freeform styles never
    trigger false-alarm red errors.
    """
    stripped = str(prompt_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not stripped:
        return {
            "level": "info",
            "label": "프롬프트 비어 있음 · 0자",
            "detail": "프롬프트를 입력하십시오.",
            "lint": None,
        }

    sections = parse_h1_sections(stripped)
    has_1a_headers = any(hdr in CANONICAL_HEADER_ORDER for hdr, _ in sections)
    if not has_1a_headers:
        res_legacy = lint_core_prompt(
            stripped,
            addon_texts=addon_texts,
            puppet_json_path=puppet_json_path,
            canonical_moods=CANONICAL_MOODS,
            strict_template=False,
        )
        chars = int(res_legacy.get("char_count") or len(stripped))
        return {
            "level": "info",
            "label": f"자유 양식 · {chars:,}자 · 1a 템플릿 미적용",
            "detail": (
                "구 양식 또는 자유 형식 프롬프트입니다. 원문 그대로 사용 가능하며, "
                "1a 공통 템플릿(# Identity 등)을 적용하면 자동 구조·예산 검증이 활성화됩니다."
            ),
            "lint": res_legacy,
        }

    res = lint_core_prompt(
        stripped,
        addon_texts=addon_texts,
        puppet_json_path=puppet_json_path,
        canonical_moods=CANONICAL_MOODS,
        strict_template=True,
    )
    chars = int(res.get("char_count") or 0)
    errs = list(res.get("errors") or [])
    warns = list(res.get("warnings") or [])

    if errs:
        first = errs[0].get("code", "lint_error")
        return {
            "level": "err",
            "label": f"1a ERR ({len(errs)}) · {chars:,}/{CORE_HARD_CAP_CHARS:,}자 · {first}",
            "detail": "\n".join(f"[ERR] {e.get('message', '')}" for e in errs),
            "lint": res,
        }
    if warns:
        first = warns[0].get("code", "lint_warn")
        return {
            "level": "warn",
            "label": f"1a WARN ({len(warns)}) · {chars:,}/{CORE_RECOMMENDED_CHARS:,}자 · {first}",
            "detail": "\n".join(f"[WARN] {w.get('message', '')}" for w in warns),
            "lint": res,
        }
    return {
        "level": "ok",
        "label": f"1a OK · {chars:,}/{CORE_RECOMMENDED_CHARS:,}자 · 0에러·0경고",
        "detail": "1a 역피라미드 공통 템플릿·문자 수·마크다운·표정 교차 검증 통과",
        "lint": res,
    }


def format_version_row_label(entry: Mapping[str, Any], *, current_version: str = "") -> str:
    """Formats a single compact row string for the Studio versions list."""
    vid = str(entry.get("version_id") or "")
    short_vid = vid.split("_", 1)[0] if "_" in vid else vid
    created = str(entry.get("created_at") or "")
    short_ts = created[5:16].replace("T", " ") if len(created) >= 16 else created
    chars = int(entry.get("prompt_chars") or 0)
    tags: List[str] = []
    if vid and vid == current_version:
        tags.append("LIVE")
    if entry.get("approved"):
        tags.append("결재")
    if entry.get("pinned"):
        tags.append("PIN")
    if entry.get("restored_from"):
        tags.append("복원")
    tag_part = f"[{'·'.join(tags)}] " if tags else ""
    reason = str(entry.get("reason") or "").strip().replace("\n", " ")
    if len(reason) > 36:
        reason = reason[:35] + "…"
    return f"{tag_part}{short_vid} · {short_ts} · {chars:,}자 — {reason}"


def read_version_bundle_text(
    mgr: PromptVersionManager,
    persona_id: str,
    version_id: str,
    *,
    rel_path: str = "prompt.md",
    mode: str = "view",
) -> Tuple[str, bool]:
    """Returns `(display_text, is_diff)` for a version snapshot preview, live diff, parent diff, or evals."""
    entry = mgr.get_version(persona_id, version_id)
    if not entry:
        return f"버전 '{version_id}' 정보를 찾을 수 없습니다.", False

    if mode == "evals":
        evals = mgr.load_evals(persona_id)
        recs = (evals.get("records") or {}).get(version_id) or []
        if not recs:
            return f"[{version_id}] 기록된 외부 QA 평가 이력이 없습니다.", False
        return json.dumps(recs, ensure_ascii=False, indent=2), False

    snap_file = mgr.versions_dir(persona_id) / version_id / rel_path
    snap_text = snap_file.read_text(encoding="utf-8") if snap_file.is_file() else ""

    if mode == "view":
        if not snap_file.is_file():
            return f"[{version_id}] 이 스냅샷에 '{rel_path}' 파일이 포함되어 있지 않습니다.", False
        return snap_text, False

    if mode == "diff_live":
        live_file = mgr.persona_dir(persona_id) / rel_path
        live_text = live_file.read_text(encoding="utf-8") if live_file.is_file() else ""
        diff = "".join(
            difflib.unified_diff(
                snap_text.splitlines(keepends=True),
                live_text.splitlines(keepends=True),
                fromfile=f"{persona_id}/{version_id}/{rel_path}",
                tofile=f"{persona_id}/LIVE/{rel_path}",
            )
        )
        return (diff if diff.strip() else f"[{version_id}] 현재 라이브 '{rel_path}'와 내용이 완전히 동일합니다."), bool(diff.strip())

    if mode == "diff_parent":
        parent_id = str(entry.get("parent_version") or "").strip()
        if not parent_id:
            return f"[{version_id}] 초기 버전이므로 직전 부모 스냅샷이 없습니다.", False
        diff = mgr.diff_versions(persona_id, parent_id, version_id, rel_path=rel_path)
        return (diff if diff.strip() else f"[{parent_id} -> {version_id}] '{rel_path}' 변경 사항이 없습니다."), bool(diff.strip())

    return snap_text, False


def record_studio_save_snapshot(
    personas_dir: Path | str,
    persona_id: str,
    *,
    reason: str = "Persona Studio 편집 저장",
) -> Dict[str, Any]:
    """Creates a deduplicated master snapshot after Persona Studio saves a persona (non-throwing)."""
    try:
        mgr = PromptVersionManager(personas_dir)
        res = mgr.create_snapshot(
            persona_id,
            reason=reason,
            author="master",
            approved=False,
            pinned=False,
            deduplicate=True,
            enforce_reason_lint=False,
        )
        return {"ok": True, **res}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# ----------------------------------------------------------------------
# Embedded Persona Studio Tab (`05  버전 · 백업  versions/`)
# ----------------------------------------------------------------------


class StudioVersionsTab:
    """Self-contained Tkinter tab for inspecting, diffing, pinning, rolling back, and backing up prompt versions."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        personas_dir: Path | str,
        theme: Any,
        button_cls: Any,
        fonts: Mapping[str, Any],
        on_restored: Callable[[str], None],
        on_status: Callable[[str], None],
        on_alert: Callable[..., Any],
        on_confirm: Callable[..., bool],
        apply_dark_titlebar: Optional[Callable[[tk.Misc], None]] = None,
        center_over_parent: Optional[Callable[[tk.Toplevel, tk.Misc, int, int], None]] = None,
    ) -> None:
        self.parent = parent
        self.personas_dir = Path(personas_dir)
        self.mgr = PromptVersionManager(self.personas_dir)
        self.store = PersonaStore(self.personas_dir)
        self.T = theme
        self.VoltButton = button_cls
        self.fonts = fonts
        self.on_restored = on_restored
        self.on_status = on_status
        self.on_alert = on_alert
        self.on_confirm = on_confirm
        self._apply_dark_titlebar = apply_dark_titlebar
        self._center_over_parent = center_over_parent

        self.current_persona_id: Optional[str] = None
        self._ordered_versions: List[Dict[str, Any]] = []
        self._selected_version_id: Optional[str] = None
        self.var_rel_path = tk.StringVar(value="prompt.md")
        self.var_view_mode = tk.StringVar(value="view")

        self.frame = tk.Frame(parent, bg=self.T.CANVAS)
        self._build_ui()

    def _build_ui(self) -> None:
        T = self.T
        f_sm = self.fonts["sm"]
        f_sm_bold = self.fonts["sm_bold"]
        f_mono = self.fonts["mono"]
        f_mono_sm = self.fonts["mono_sm"]
        f_body = self.fonts["body"]

        # ── Top Control Strip ─────────────────────────────────────────
        top = tk.Frame(self.frame, bg=T.CANVAS)
        top.pack(fill=tk.X, pady=(0, 8))

        self.lbl_summary = tk.Label(
            top,
            text="personas/<id>/versions/ — 페르소나를 선택하십시오.",
            bg=T.CANVAS,
            fg=T.BODY,
            font=f_sm,
            anchor="w",
        )
        self.lbl_summary.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.lbl_backup_badge = tk.Label(
            top,
            text="백업 확인 중",
            bg=T.CANVAS_SOFT,
            fg=T.MUTE,
            font=f_mono_sm,
            padx=8,
            pady=3,
        )
        self.lbl_backup_badge.pack(side=tk.RIGHT, padx=(8, 0))

        self.VoltButton(
            top,
            text="암호화 백업 (.locienc)",
            command=self.open_encrypted_backup_dialog,
            variant="outline",
            font=f_mono_sm,
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT, padx=(6, 0))

        self.VoltButton(
            top,
            text="초안 정리",
            command=self.prune_drafts,
            variant="outline",
            font=f_mono_sm,
            padx=8,
            pady=3,
        ).pack(side=tk.RIGHT, padx=(6, 0))

        self.VoltButton(
            top,
            text="지금 스냅샷",
            command=self.create_manual_snapshot,
            variant="primary",
            font=f_mono_sm,
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT, padx=(6, 0))

        # ── Main Split Pane (Left: Version List | Right: Viewer) ──────
        body = tk.Frame(self.frame, bg=T.CANVAS)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(0, weight=3, minsize=250)
        body.columnconfigure(1, weight=7, minsize=380)
        body.rowconfigure(0, weight=1)

        # Left column
        left_wrap = tk.Frame(
            body,
            bg=T.CANVAS_SOFT,
            highlightbackground=T.HAIRLINE,
            highlightthickness=1,
        )
        left_wrap.grid(row=0, column=0, sticky="nsew", padx=(0, 10))

        tk.Label(
            left_wrap,
            text="불변 스냅샷 히스토리 (최신순)",
            bg=T.CANVAS_SOFT,
            fg=T.MUTE,
            font=f_mono_sm,
            anchor="w",
            padx=10,
            pady=6,
        ).pack(fill=tk.X)
        tk.Frame(left_wrap, bg=T.HAIRLINE, height=1).pack(fill=tk.X)

        lb_frame = tk.Frame(left_wrap, bg=T.CANVAS_SOFT)
        lb_frame.pack(fill=tk.BOTH, expand=True)
        self.listbox = tk.Listbox(
            lb_frame,
            bg=T.CANVAS_SOFT,
            fg=T.INK,
            selectbackground=T.PRIMARY_DEEP,
            selectforeground=T.ON_PRIMARY,
            highlightthickness=0,
            borderwidth=0,
            activestyle="none",
            font=f_mono_sm,
            exportselection=False,
        )
        lb_sb = ttk.Scrollbar(lb_frame, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=lb_sb.set)
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 0), pady=4)
        lb_sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox.bind("<<ListboxSelect>>", self._on_version_selected)

        # Right column
        right_wrap = tk.Frame(
            body,
            bg=T.CANVAS_SOFT,
            highlightbackground=T.HAIRLINE,
            highlightthickness=1,
        )
        right_wrap.grid(row=0, column=1, sticky="nsew")

        # Controls row: file selector + view mode selector
        ctrl = tk.Frame(right_wrap, bg=T.CANVAS_SOFT, padx=10, pady=6)
        ctrl.pack(fill=tk.X)

        for rel_val, rel_lbl in (
            ("prompt.md", "prompt.md"),
            ("addons/antigravity.md", "antigravity.md"),
            ("meta.json", "meta.json"),
        ):
            tk.Radiobutton(
                ctrl,
                text=rel_lbl,
                variable=self.var_rel_path,
                value=rel_val,
                command=self._render_selected_preview,
                bg=T.CANVAS_SOFT,
                fg=T.INK,
                selectcolor=T.CANVAS,
                activebackground=T.CANVAS_SOFT,
                activeforeground=T.PRIMARY,
                font=f_mono_sm,
                highlightthickness=0,
                cursor="hand2",
            ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Frame(ctrl, bg=T.HAIRLINE, width=1, height=16).pack(side=tk.LEFT, padx=(4, 10))

        for mode_val, mode_lbl in (
            ("view", "원문"),
            ("diff_live", "현재본 Diff"),
            ("diff_parent", "직전본 Diff"),
            ("evals", "QA 기록"),
        ):
            tk.Radiobutton(
                ctrl,
                text=mode_lbl,
                variable=self.var_view_mode,
                value=mode_val,
                command=self._render_selected_preview,
                bg=T.CANVAS_SOFT,
                fg=T.BODY,
                selectcolor=T.CANVAS,
                activebackground=T.CANVAS_SOFT,
                activeforeground=T.PRIMARY,
                font=f_mono_sm,
                highlightthickness=0,
                cursor="hand2",
            ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Frame(right_wrap, bg=T.HAIRLINE, height=1).pack(fill=tk.X)

        self.lbl_meta = tk.Label(
            right_wrap,
            text="버전을 선택하면 해시·변경 사유와 원문/Diff를 표시합니다.",
            bg=T.CANVAS,
            fg=T.MUTE,
            font=f_mono_sm,
            anchor="w",
            padx=10,
            pady=5,
        )
        self.lbl_meta.pack(fill=tk.X)
        tk.Frame(right_wrap, bg=T.HAIRLINE, height=1).pack(fill=tk.X)

        # Read-only code/diff viewer
        txt_wrap = tk.Frame(right_wrap, bg=T.CANVAS)
        txt_wrap.pack(fill=tk.BOTH, expand=True)
        self.txt_preview = tk.Text(
            txt_wrap,
            bg=T.CANVAS,
            fg=T.CODE_TEXT,
            insertbackground=T.PRIMARY,
            selectbackground=T.PRIMARY_DEEP,
            selectforeground=T.ON_PRIMARY,
            highlightthickness=0,
            borderwidth=0,
            wrap="word",
            font=f_body,
            padx=12,
            pady=10,
            state="disabled",
        )
        sb_y = ttk.Scrollbar(txt_wrap, orient="vertical", command=self.txt_preview.yview)
        self.txt_preview.configure(yscrollcommand=sb_y.set)
        self.txt_preview.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb_y.pack(side=tk.RIGHT, fill=tk.Y)

        self.txt_preview.tag_configure("diff_add", foreground=T.PRIMARY)
        self.txt_preview.tag_configure("diff_del", foreground=T.DANGER_TEXT)
        self.txt_preview.tag_configure("diff_hunk", foreground="#66b3ff")

        # Bottom action bar
        tk.Frame(right_wrap, bg=T.HAIRLINE, height=1).pack(fill=tk.X)
        actions = tk.Frame(right_wrap, bg=T.CANVAS_SOFT, padx=10, pady=8)
        actions.pack(fill=tk.X)

        self.VoltButton(
            actions,
            text="SHA-256 검증",
            command=self.verify_selected,
            variant="outline",
            font=f_sm_bold,
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.VoltButton(
            actions,
            text="결재 승인",
            command=self.approve_selected,
            variant="outline",
            font=f_sm_bold,
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.VoltButton(
            actions,
            text="PIN 토글",
            command=self.toggle_pin_selected,
            variant="outline",
            font=f_sm_bold,
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.VoltButton(
            actions,
            text="이 버전으로 교체 (롤백)",
            command=self.rollback_to_selected,
            variant="primary",
            font=f_sm_bold,
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT)

    # ------------------------------------------------------------------
    # Data Refresh & Rendering
    # ------------------------------------------------------------------

    def refresh_backup_badge(self) -> Dict[str, Any]:
        st = backup_due_status(self.personas_dir)
        if st["due"]:
            txt = "암호화 백업 필요" if st["age_days"] is None else f"주간 백업 필요 ({st['age_days']}일 경과)"
            self.lbl_backup_badge.configure(text=txt, fg=self.T.WARN)
        else:
            self.lbl_backup_badge.configure(text=f"백업 최신 ({st['age_days']}일 전)", fg=self.T.PRIMARY_SOFT)
        return st

    def refresh(self, persona_id: Optional[str] = None, *, select_version_id: Optional[str] = None) -> None:
        if persona_id is not None:
            self.current_persona_id = persona_id
        self.refresh_backup_badge()

        pid = self.current_persona_id
        self.listbox.delete(0, tk.END)
        self._ordered_versions = []
        self._selected_version_id = None

        if not pid:
            self.lbl_summary.configure(text="personas/<id>/versions/ — 선택된 페르소나가 없습니다.")
            self._set_preview_text("페르소나를 선택하면 버전 히스토리가 표시됩니다.", is_diff=False)
            return

        manifest = self.mgr.load_manifest(pid)
        cur_vid = str(manifest.get("current_version") or "")
        versions = list(manifest.get("versions") or [])
        self._ordered_versions = list(reversed(versions))

        self.lbl_summary.configure(
            text=f"personas/{pid}/versions/ — 총 {len(versions)}개 스냅샷 · 현재 라이브: {cur_vid or '미생성'}"
        )

        target_idx = 0
        for idx, entry in enumerate(self._ordered_versions):
            self.listbox.insert(tk.END, format_version_row_label(entry, current_version=cur_vid))
            if select_version_id and entry.get("version_id") == select_version_id:
                target_idx = idx

        if self._ordered_versions:
            self.listbox.selection_clear(0, tk.END)
            self.listbox.selection_set(target_idx)
            self.listbox.activate(target_idx)
            self._selected_version_id = str(self._ordered_versions[target_idx].get("version_id") or "")
            self._render_selected_preview()
        else:
            self.lbl_meta.configure(text="저장된 버전 스냅샷이 없습니다. [지금 스냅샷]으로 기준점을 생성하십시오.")
            self._set_preview_text("아직 불변 번들 스냅샷이 없습니다.", is_diff=False)

    def _on_version_selected(self, _event: Any = None) -> None:
        sel = self.listbox.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._ordered_versions):
            self._selected_version_id = str(self._ordered_versions[idx].get("version_id") or "")
            self._render_selected_preview()

    def _set_preview_text(self, text: str, *, is_diff: bool) -> None:
        self.txt_preview.configure(state="normal")
        self.txt_preview.delete("1.0", tk.END)
        if not is_diff:
            self.txt_preview.insert("1.0", text)
        else:
            for line in text.splitlines(keepends=True):
                if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
                    self.txt_preview.insert(tk.END, line, "diff_hunk")
                elif line.startswith("+"):
                    self.txt_preview.insert(tk.END, line, "diff_add")
                elif line.startswith("-"):
                    self.txt_preview.insert(tk.END, line, "diff_del")
                else:
                    self.txt_preview.insert(tk.END, line)
        self.txt_preview.configure(state="disabled")

    def _render_selected_preview(self) -> None:
        pid = self.current_persona_id
        vid = self._selected_version_id
        if not pid or not vid:
            return
        entry = self.mgr.get_version(pid, vid)
        if not entry:
            return
        sha_short = str(entry.get("bundle_sha256") or "")[:16]
        flags = []
        if entry.get("approved"):
            flags.append("결재본")
        if entry.get("pinned"):
            flags.append("PIN")
        if entry.get("restored_from"):
            flags.append(f"복원원본={entry['restored_from']}")
        flag_str = " · ".join(flags) if flags else "초안"
        self.lbl_meta.configure(
            text=(
                f"{vid} | 작성={entry.get('author', '-')} | {flag_str} | "
                f"SHA256={sha_short}… | 사유: {entry.get('reason', '-')}"
            )
        )
        text, is_diff = read_version_bundle_text(
            self.mgr,
            pid,
            vid,
            rel_path=self.var_rel_path.get(),
            mode=self.var_view_mode.get(),
        )
        self._set_preview_text(text, is_diff=is_diff)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def create_manual_snapshot(self, *, reason: str = "Studio 수동 스냅샷 생성") -> Optional[Dict[str, Any]]:
        pid = self.current_persona_id
        if not pid:
            return None
        try:
            res = self.mgr.create_snapshot(
                pid,
                reason=reason,
                author="master",
                approved=False,
                pinned=False,
                deduplicate=True,
                enforce_reason_lint=False,
            )
            self.refresh(pid, select_version_id=res["version_id"])
            if res.get("deduplicated"):
                self.on_status(f"VERSION — {pid} 변경 없음 (최신 {res['version_id']}와 해시 동일)")
            else:
                self.on_status(f"VERSION — {pid} 새 스냅샷 {res['version_id']} 생성 완료")
            return res
        except Exception as exc:
            self.on_alert("스냅샷 생성 실패", str(exc), eyebrow="V E R S I O N", tone="danger")
            return None

    def verify_selected(self) -> Optional[Dict[str, Any]]:
        pid, vid = self.current_persona_id, self._selected_version_id
        if not pid or not vid:
            return None
        try:
            res = self.mgr.verify_snapshot(pid, vid)
            if res["ok"]:
                self.on_status(f"VERIFY OK — {pid}/{vid} LF-SHA256 일치 ({str(res['actual_sha256'])[:16]}…)")
                self.on_alert(
                    "무결성 검증 통과",
                    f"{pid}/{vid}\n번들 전 파일의 LF 정규화 SHA-256 해시가 일치합니다.\n{res['actual_sha256']}",
                    eyebrow="I N T E G R I T Y",
                    tone="ok",
                )
            else:
                self.on_alert(
                    "무결성 불일치 감지",
                    f"{pid}/{vid}\n손상 또는 변조 항목: {', '.join(res['mismatches'])}",
                    eyebrow="I N T E G R I T Y",
                    tone="danger",
                )
            return res
        except Exception as exc:
            self.on_alert("검증 오류", str(exc), eyebrow="I N T E G R I T Y", tone="danger")
            return None

    def approve_selected(self) -> Optional[Dict[str, Any]]:
        pid, vid = self.current_persona_id, self._selected_version_id
        if not pid or not vid:
            return None
        try:
            updated = self.mgr.set_flags(pid, vid, approved=True, pinned=True, author="master")
            self.refresh(pid, select_version_id=vid)
            self.on_status(f"APPROVED — {pid}/{vid} 결재 승인 및 영구 PIN 지정")
            return updated
        except Exception as exc:
            self.on_alert("결재 지정 실패", str(exc), eyebrow="V E R S I O N", tone="danger")
            return None

    def toggle_pin_selected(self) -> Optional[Dict[str, Any]]:
        pid, vid = self.current_persona_id, self._selected_version_id
        if not pid or not vid:
            return None
        entry = self.mgr.get_version(pid, vid)
        if not entry:
            return None
        next_pin = not bool(entry.get("pinned"))
        updated = self.mgr.set_flags(pid, vid, pinned=next_pin, author="master")
        self.refresh(pid, select_version_id=vid)
        self.on_status(f"PIN — {pid}/{vid} 영구 보존 {'설정' if next_pin else '해제'}")
        return updated

    def prune_drafts(self) -> Optional[Dict[str, Any]]:
        pid = self.current_persona_id
        if not pid:
            return None
        res = self.mgr.prune_versions(
            pid,
            max_drafts=DEFAULT_MAX_UNAPPROVED_DRAFTS,
            max_draft_days=DEFAULT_MAX_UNAPPROVED_DAYS,
        )
        self.refresh(pid)
        self.on_status(
            f"PRUNE — {pid} 만료 미결재 초안 {len(res['pruned'])}개 정리 (보호 {len(res['protected'])}개 유지)"
        )
        return res

    def rollback_to_selected(self, *, skip_confirm: bool = False) -> Optional[Dict[str, Any]]:
        pid, vid = self.current_persona_id, self._selected_version_id
        if not pid or not vid:
            return None
        entry = self.mgr.get_version(pid, vid)
        if not entry:
            return None
        is_approved = bool(entry.get("approved"))

        if not skip_confirm:
            track_note = (
                "결재본입니다. SHA-256 무결성 검증 후 즉시 복원합니다."
                if is_approved
                else "미결재 초안입니다. 주인님 수동 확인으로 즉시 복원합니다."
            )
            confirmed = self.on_confirm(
                "버전 교체 (롤백) 확인",
                (
                    f"페르소나 '{pid}'를 버전 '{vid}' 번들로 교체하시겠습니까?\n\n"
                    f"- {track_note}\n"
                    "- 현재 라이브 상태는 교체 직전 자동 사전 스냅샷으로 보존됩니다.\n"
                    "- 과거 이력을 덮어쓰지 않고 복원 결과가 새 버전 번호로 기록됩니다."
                ),
                eyebrow="R O L L B A C K",
                confirm_text="이 버전으로 교체",
            )
            if not confirmed:
                return None

        try:
            rb = self.mgr.rollback(
                pid,
                vid,
                author="master",
                reason=f"Studio UI rollback to {vid}",
                emergency=(not is_approved),
                approved_by_master=True,
            )
            self.on_restored(pid)
            self.refresh(pid, select_version_id=rb["new_version"])
            self.on_status(
                f"ROLLBACK OK — {pid} <- {vid} 복원 완료 (사전 백업 {rb['pre_rollback_version']}, 새 버전 {rb['new_version']})"
            )
            return rb
        except Exception as exc:
            self.on_alert("버전 복원 실패", str(exc), eyebrow="R O L L B A C K", tone="danger")
            return None

    def open_encrypted_backup_dialog(self) -> tk.Toplevel:
        """Opens an owner-only AES-256-GCM encrypted offsite backup dialog with 2x passphrase verification."""
        T = self.T
        f_sm = self.fonts["sm"]
        f_sm_bold = self.fonts["sm_bold"]
        f_mono_sm = self.fonts["mono_sm"]

        win = tk.Toplevel(self.frame.winfo_toplevel())
        win.title("암호화 오프사이트 백업 (.locienc)")
        win.configure(bg=T.CANVAS)
        win.transient(self.frame.winfo_toplevel())
        win.grab_set()
        if self._center_over_parent is not None:
            self._center_over_parent(win, self.frame.winfo_toplevel(), 520, 330)
        if self._apply_dark_titlebar is not None:
            self._apply_dark_titlebar(win)

        st = backup_due_status(self.personas_dir)
        last_dest = str(st.get("last_dest") or "").strip()
        default_dir = str(Path(last_dest).parent) if last_dest else ""

        wrap = tk.Frame(win, bg=T.CANVAS, padx=20, pady=16)
        wrap.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            wrap,
            text="personas/ 전체를 AES-256-GCM 인증 암호화 아카이브(.locienc)로 백업합니다.",
            bg=T.CANVAS,
            fg=T.INK,
            font=f_sm_bold,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 10))

        var_dest = tk.StringVar(value=default_dir)
        var_pw1 = tk.StringVar(value="")
        var_pw2 = tk.StringVar(value="")
        var_note = tk.StringVar(value="")

        tk.Label(wrap, text="백업 저장 폴더 또는 파일 경로", bg=T.CANVAS, fg=T.MUTE, font=f_mono_sm, anchor="w").pack(fill=tk.X)
        dest_row = tk.Frame(wrap, bg=T.CANVAS)
        dest_row.pack(fill=tk.X, pady=(2, 10))
        ent_dest = tk.Entry(
            dest_row,
            textvariable=var_dest,
            bg=T.CANVAS_SOFT,
            fg=T.INK,
            insertbackground=T.PRIMARY,
            highlightbackground=T.HAIRLINE,
            highlightthickness=1,
            relief=tk.FLAT,
            font=f_sm,
        )
        ent_dest.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4)

        def _browse_dir() -> None:
            chosen = filedialog.askdirectory(parent=win, title="암호화 백업 저장 폴더 선택", initialdir=var_dest.get() or None)
            if chosen:
                var_dest.set(chosen)

        self.VoltButton(
            dest_row,
            text="폴더 선택",
            command=_browse_dir,
            variant="outline",
            font=f_mono_sm,
            padx=8,
            pady=3,
        ).pack(side=tk.RIGHT, padx=(8, 0))

        tk.Label(wrap, text="백업 비밀번호 (8자 이상, 오타 방지 2회 입력 · 미저장)", bg=T.CANVAS, fg=T.MUTE, font=f_mono_sm, anchor="w").pack(fill=tk.X)
        ent_pw1 = tk.Entry(
            wrap,
            textvariable=var_pw1,
            show="*",
            bg=T.CANVAS_SOFT,
            fg=T.INK,
            insertbackground=T.PRIMARY,
            highlightbackground=T.HAIRLINE,
            highlightthickness=1,
            relief=tk.FLAT,
            font=f_sm,
        )
        ent_pw1.pack(fill=tk.X, pady=(2, 6), ipady=4)
        ent_pw2 = tk.Entry(
            wrap,
            textvariable=var_pw2,
            show="*",
            bg=T.CANVAS_SOFT,
            fg=T.INK,
            insertbackground=T.PRIMARY,
            highlightbackground=T.HAIRLINE,
            highlightthickness=1,
            relief=tk.FLAT,
            font=f_sm,
        )
        ent_pw2.pack(fill=tk.X, pady=(0, 10), ipady=4)

        tk.Label(wrap, text="메모 (선택, 평문 헤더에 기록되므로 비밀값 입력 금지)", bg=T.CANVAS, fg=T.MUTE, font=f_mono_sm, anchor="w").pack(fill=tk.X)
        tk.Entry(
            wrap,
            textvariable=var_note,
            bg=T.CANVAS_SOFT,
            fg=T.INK,
            insertbackground=T.PRIMARY,
            highlightbackground=T.HAIRLINE,
            highlightthickness=1,
            relief=tk.FLAT,
            font=f_sm,
        ).pack(fill=tk.X, pady=(2, 10), ipady=4)

        lbl_err = tk.Label(wrap, text="", bg=T.CANVAS, fg=T.DANGER_TEXT, font=f_mono_sm, anchor="w")
        lbl_err.pack(fill=tk.X)

        btn_row = tk.Frame(wrap, bg=T.CANVAS)
        btn_row.pack(fill=tk.X, pady=(8, 0))

        def _run_export() -> None:
            dest = var_dest.get().strip()
            pw1 = var_pw1.get()
            pw2 = var_pw2.get()
            if not dest:
                lbl_err.configure(text="저장 폴더 또는 파일 경로를 입력하십시오.")
                return
            if len(pw1.encode("utf-8")) < 8:
                lbl_err.configure(text="비밀번호는 최소 8자 이상이어야 합니다.")
                return
            if pw1 != pw2:
                lbl_err.configure(text="비밀번호 두 칸이 서로 일치하지 않습니다.")
                return
            lbl_err.configure(text="암호화 아카이브 생성 중…", fg=T.PRIMARY_SOFT)

            def _worker() -> None:
                try:
                    res = export_encrypted_backup(
                        self.personas_dir,
                        dest,
                        passphrase=pw1,
                        note=var_note.get().strip(),
                    )

                    def _done() -> None:
                        if win.winfo_exists():
                            win.destroy()
                        self.refresh_backup_badge()
                        self.on_status(f"BACKUP OK — {res['archive_path']} ({res['file_count']}개 파일)")
                        self.on_alert(
                            "암호화 백업 완료",
                            f"저장 경로: {res['archive_path']}\n파일 수: {res['file_count']}개\n크기: {res['archive_bytes']:,} bytes",
                            eyebrow="B A C K U P",
                            tone="ok",
                        )

                    self.frame.after(0, _done)
                except Exception as exc:
                    err_text = str(exc)

                    def _fail() -> None:
                        if win.winfo_exists():
                            lbl_err.configure(text=f"백업 실패: {err_text}", fg=T.DANGER_TEXT)

                    self.frame.after(0, _fail)

            threading.Thread(target=_worker, daemon=True).start()

        self.VoltButton(btn_row, text="취소", command=win.destroy, variant="outline", font=f_sm_bold, padx=12, pady=4).pack(side=tk.RIGHT)
        self.VoltButton(btn_row, text="암호화 백업 실행", command=_run_export, variant="primary", font=f_sm_bold, padx=14, pady=4).pack(side=tk.RIGHT, padx=(0, 8))
        return win


__all__ = [
    "StudioVersionsTab",
    "compute_prompt_lint_badge",
    "format_version_row_label",
    "read_version_bundle_text",
    "record_studio_save_snapshot",
]
