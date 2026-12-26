"""Method of Loci — Persona Studio (Zero-Dependency Tkinter UI · DESIGN-voltagent.md).

App-neutral SSOT editor powered dynamically by discovered `addons/*/addon.py` plugins.

Visual language faithful to DESIGN-voltagent.md:
- Unrelenting near-black canvas (#101010) & subtle elevated inputs (#1a1a1a)
- 1px hairline borders (#3d3a39) instead of drop shadows
- Single electric-green brand accent (#00d992) reserved for primary CTA, live status, active indicators
- Custom 6px rounded buttons (primary / outline / ghost / danger), full-pill status tags,
  App Shell sidebar rows with green active bar, and dashed section dividers
"""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime
import os
import subprocess
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from pathlib import Path
from tkinter import filedialog, scrolledtext
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from adapters.studio_hub_presenter import (
    DEFAULT_CLIPBOARD_CLEAR_SEC,
    StudioHubQuarantinePresenter,
)
from adapters.studio_prompt_versions import (
    StudioVersionsTab,
    compute_prompt_lint_badge,
    record_studio_save_snapshot,
)
from adapters.studio_system import (
    DEFAULT_STARTUP_VALUE_NAME,
    IS_WINDOWS,
    RUN_REGISTRY_SUBKEY,
    SingleInstanceGuard,
    StartupManager,
    TrayMenuItem,
    Win32TrayController,
    get_process_rss_kb,
    has_windows_shell_tray,
    normalize_studio_settings,
    trim_process_memory,
)
from adapters.studio_updater import (
    DEFAULT_UPDATE_CACHE_FILENAME,
    StudioUpdateChecker,
    UpdateCheckResult,
    default_releases_url,
    format_version_tag,
    is_safe_github_url,
    normalize_github_repo,
)

from loci import (
    DEFAULT_GITHUB_REPO,
    __version__,
    AddonPlugin,
    DEFAULT_ADDONS_DIR,
    DEFAULT_COUNCIL_EFFORT,
    DEFAULT_COUNCIL_MODEL,
    DEFAULT_COUNCIL_PROFILE,
    DEFAULT_DB_PATH,
    DEFAULT_PERSONAS_DIR,
    FieldSpec,
    MemoryPalace,
    PersonaMoodStore,
    PersonaStore,
    PersonaSyncEngine,
    PersonaVisualStore,
    RemoteGatewayStore,
    VALID_COUNCIL_EFFORTS,
    VALID_COUNCIL_MODELS,
    VALID_COUNCIL_PROFILES,
    VALID_COUNCIL_TIERS,
    discover_available_models,
    is_council_tier,
    load_cached_model_catalog,
    normalize_council_effort,
    normalize_council_model,
    normalize_council_profile,
    safe_utility_status,
    slugify_persona_id,
    split_model_effort_suffix,
)


# =====================================================================
# 1. Voltagent Design Tokens (DESIGN-voltagent.md)
# =====================================================================
class VoltTheme:
    PRIMARY = "#00d992"
    PRIMARY_SOFT = "#2fd6a1"
    PRIMARY_DEEP = "#10b981"
    ON_PRIMARY = "#101010"

    INK = "#f2f2f2"
    INK_STRONG = "#ffffff"
    BODY = "#bdbdbd"
    MUTE = "#8b949e"

    HAIRLINE = "#3d3a39"
    HAIRLINE_HOVER = "#635f5d"
    DASHED = "#353c4a"

    CANVAS = "#101010"
    CANVAS_SOFT = "#1a1a1a"
    CANVAS_HOVER = "#222222"
    EDITOR_DIM_BG = "#141414"
    CODE_TEXT = "#f5f6f7"

    DANGER_BORDER = "#7f3838"
    DANGER_TEXT = "#e08080"
    WARN = "#f0a840"


def _pick_font(candidates: List[str], fallback: str) -> str:
    try:
        available = {f.lower(): f for f in tkfont.families()}
        for name in candidates:
            if name.lower() in available:
                return available[name.lower()]
    except Exception:
        pass
    return fallback


def _rounded_rect_points(x1: float, y1: float, x2: float, y2: float, r: float) -> List[float]:
    r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    return [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]


def _apply_win_dark_titlebar(win: tk.Misc) -> None:
    if sys.platform != "win32":
        return

    def _apply() -> None:
        try:
            if not win.winfo_exists():
                return
            win.update_idletasks()
            user32 = ctypes.windll.user32
            dwmapi = ctypes.windll.dwmapi
            # GA_ROOT = 2 returns the true top-level frame HWND even for transient Toplevel modals
            hwnd = user32.GetAncestor(win.winfo_id(), 2) or user32.GetParent(win.winfo_id()) or win.winfo_id()
            dark = ctypes.c_int(1)
            res = dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark))
            if res != 0:
                dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(dark), ctypes.sizeof(dark))
            # Win11 exact caption color (#101010 -> BGR 0x00101010) & border (#3d3a39 -> BGR 0x00393a3d)
            cap = ctypes.c_int(0x00101010)
            bdr = ctypes.c_int(0x00393A3D)
            dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap), ctypes.sizeof(cap))
            dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(bdr), ctypes.sizeof(bdr))
            # Force non-client frame repaint immediately (SWP_NOMOVE|SWP_NOSIZE|SWP_NOZORDER|SWP_NOACTIVATE|SWP_FRAMECHANGED)
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0037)
        except Exception:
            pass

    _apply()
    try:
        win.after(15, _apply)
    except Exception:
        pass


def _center_over_parent(win: tk.Toplevel, parent: tk.Misc, width: int, height: int) -> None:
    try:
        parent.update_idletasks()
        px = parent.winfo_rootx()
        py = parent.winfo_rooty()
        pw = max(parent.winfo_width(), 400)
        ph = max(parent.winfo_height(), 300)
        x = max(20, px + (pw - width) // 2)
        y = max(20, py + (ph - height) // 2)
        win.geometry(f"{width}x{height}+{x}+{y}")
    except Exception:
        win.geometry(f"{width}x{height}")


# =====================================================================
# 2. Voltagent Custom Primitives (6px Rounded Button, Pill, Dashed Rule)
# =====================================================================
class VoltButton(tk.Canvas):
    """6px rounded Voltagent button (primary | outline | ghost | danger)."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        text: str,
        command: Callable[[], None],
        variant: str = "outline",
        font: tuple = ("Segoe UI", 10, "bold"),
        padx: int = 16,
        pady: int = 8,
        radius: int = 6,
        canvas_bg: str = VoltTheme.CANVAS,
        full_width: bool = False,
    ) -> None:
        self._text = text
        self._command = command
        self._variant = variant
        self._font = font
        self._padx = padx
        self._pady = pady
        self._radius = radius
        self._hovered = False
        self._full_width = full_width

        f_obj = tkfont.Font(font=font)
        tw = f_obj.measure(text)
        th = f_obj.metrics("linespace")
        w = tw + padx * 2 + 2
        h = th + pady * 2 + 2

        super().__init__(
            parent,
            width=w,
            height=h,
            bg=canvas_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self.bind("<Configure>", lambda _e: self._redraw())
        self._redraw()

    def _colors(self):
        if self._variant == "primary":
            bg = VoltTheme.PRIMARY_SOFT if self._hovered else VoltTheme.PRIMARY
            return bg, bg, VoltTheme.ON_PRIMARY
        if self._variant == "ghost":
            bg = VoltTheme.CANVAS_SOFT if self._hovered else VoltTheme.CANVAS
            fg = VoltTheme.PRIMARY if self._hovered else VoltTheme.PRIMARY_SOFT
            return bg, bg, fg
        if self._variant == "danger":
            bg = VoltTheme.CANVAS_SOFT if self._hovered else VoltTheme.CANVAS
            bd = VoltTheme.DANGER_BORDER if self._hovered else VoltTheme.HAIRLINE
            fg = VoltTheme.DANGER_TEXT if self._hovered else VoltTheme.MUTE
            return bg, bd, fg
        bg = VoltTheme.CANVAS_SOFT if self._hovered else VoltTheme.CANVAS
        bd = VoltTheme.HAIRLINE_HOVER if self._hovered else VoltTheme.HAIRLINE
        fg = VoltTheme.INK_STRONG if self._hovered else VoltTheme.INK
        return bg, bd, fg

    def _redraw(self) -> None:
        self.delete("all")
        w = max(self.winfo_width(), int(self["width"]))
        h = max(self.winfo_height(), int(self["height"]))
        bg, bd, fg = self._colors()
        pts = _rounded_rect_points(1, 1, w - 1, h - 1, self._radius)
        self.create_polygon(pts, smooth=True, fill=bg, outline=bd, width=1)
        self.create_text(w / 2, h / 2, text=self._text, fill=fg, font=self._font)

    def _on_enter(self, _e=None) -> None:
        self._hovered = True
        self._redraw()

    def _on_leave(self, _e=None) -> None:
        self._hovered = False
        self._redraw()

    def _on_click(self, _e=None) -> None:
        if self._command:
            self._command()


class VoltPill(tk.Canvas):
    """9999px pill status tag with optional electric-green live dot."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        text: str,
        font: tuple,
        fg: str = VoltTheme.INK,
        bg: str = VoltTheme.CANVAS,
        border: str = VoltTheme.HAIRLINE,
        dot_color: Optional[str] = None,
        canvas_bg: str = VoltTheme.CANVAS,
        padx: int = 10,
        pady: int = 3,
    ) -> None:
        self._text = text
        self._font = font
        self._fg = fg
        self._bg = bg
        self._border = border
        self._dot_color = dot_color
        self._padx = padx
        self._pady = pady

        super().__init__(parent, bg=canvas_bg, highlightthickness=0, bd=0)
        self.set_text(text)

    def set_text(
        self,
        text: str,
        *,
        fg: Optional[str] = None,
        border: Optional[str] = None,
        dot_color: Optional[str] = None,
    ) -> None:
        self._text = text
        if fg is not None:
            self._fg = fg
        if border is not None:
            self._border = border
        if dot_color is not None:
            self._dot_color = dot_color or None
        f_obj = tkfont.Font(font=self._font)
        tw = f_obj.measure(text)
        th = f_obj.metrics("linespace")
        dot_extra = 12 if self._dot_color else 0
        w = tw + self._padx * 2 + dot_extra + 2
        h = th + self._pady * 2 + 2
        self.configure(width=w, height=h)
        self.delete("all")
        pts = _rounded_rect_points(1, 1, w - 1, h - 1, h / 2)
        self.create_polygon(pts, smooth=True, fill=self._bg, outline=self._border, width=1)
        tx = self._padx + 1
        if self._dot_color:
            cy = h / 2
            self.create_oval(tx, cy - 3, tx + 6, cy + 3, fill=self._dot_color, outline="")
            tx += 12
        self.create_text(tx, h / 2, text=self._text, fill=self._fg, font=self._font, anchor="w")


class DashedDivider(tk.Canvas):
    """Voltagent signature 1px dashed section rhythm cue."""

    def __init__(self, parent: tk.Misc, *, color: str = VoltTheme.DASHED, bg: str = VoltTheme.CANVAS) -> None:
        super().__init__(parent, height=1, bg=bg, highlightthickness=0, bd=0)
        self._color = color
        self.bind("<Configure>", self._redraw)

    def _redraw(self, _e=None) -> None:
        self.delete("all")
        w = max(self.winfo_width(), 10)
        self.create_line(0, 0, w, 0, fill=self._color, dash=(4, 4), width=1)


class VoltToggle(tk.Frame):
    """Minimal hairline toggle checkbox with electric-green checked state."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        label: str,
        variable: tk.BooleanVar,
        font: tuple,
        bg: str = VoltTheme.CANVAS,
        locked: bool = False,
    ) -> None:
        super().__init__(parent, bg=bg, cursor="arrow" if locked else "hand2")
        self._var = variable
        self._locked = locked
        self._bg = bg

        self.box = tk.Canvas(self, width=16, height=16, bg=bg, highlightthickness=0, bd=0)
        self.box.pack(side=tk.LEFT, padx=(0, 8))
        self.lbl = tk.Label(self, text=label, bg=bg, fg=VoltTheme.INK if not locked else VoltTheme.BODY, font=font)
        self.lbl.pack(side=tk.LEFT)

        if not locked:
            for widget in (self, self.box, self.lbl):
                widget.bind("<Button-1>", self._toggle)
        self._var.trace_add("write", lambda *_: self._draw())
        self._draw()

    def _toggle(self, _e=None) -> None:
        if not self._locked:
            self._var.set(not self._var.get())

    def _draw(self) -> None:
        self.box.delete("all")
        checked = bool(self._var.get())
        fill = VoltTheme.PRIMARY if checked else VoltTheme.CANVAS_SOFT
        outline = VoltTheme.PRIMARY if checked else VoltTheme.HAIRLINE
        pts = _rounded_rect_points(1, 1, 15, 15, 3)
        self.box.create_polygon(pts, smooth=True, fill=fill, outline=outline, width=1)
        if checked:
            self.box.create_line(4, 8, 7, 11, 12, 5, fill=VoltTheme.ON_PRIMARY, width=2, capstyle=tk.ROUND, joinstyle=tk.ROUND)


class VoltSwitch(tk.Canvas):
    """HiDPI-crisp 36x20 capsule switch (two ovals + rect) with keyboard focus ring and >=24px hit area."""

    TRACK_W = 36
    TRACK_H = 20
    PAD_X = 4
    PAD_Y = 4  # Total height = 28px (>=24px click target)
    KNOB_D = 14

    def __init__(
        self,
        parent: tk.Misc,
        *,
        value: bool = True,
        command: Optional[Callable[[bool], None]] = None,
        canvas_bg: str = VoltTheme.CANVAS,
    ) -> None:
        self._value = bool(value)
        self._command = command
        self._canvas_bg = canvas_bg
        self._hovered = False
        self._focused = False

        w = self.TRACK_W + self.PAD_X * 2
        h = self.TRACK_H + self.PAD_Y * 2
        super().__init__(
            parent,
            width=w,
            height=h,
            bg=canvas_bg,
            highlightthickness=0,
            bd=0,
            takefocus=1,
            cursor="hand2",
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<FocusIn>", self._on_focus_in)
        self.bind("<FocusOut>", self._on_focus_out)
        self.bind("<Button-1>", self._on_activate)
        self.bind("<KeyPress-space>", self._on_activate)
        self.bind("<Return>", self._on_activate)
        self._draw()

    @property
    def value(self) -> bool:
        return self._value

    def set_state(self, value: bool) -> None:
        new_val = bool(value)
        if new_val != self._value:
            self._value = new_val
            self._draw()

    def set_canvas_bg(self, bg: str) -> None:
        if bg != self._canvas_bg:
            self._canvas_bg = bg
            self.configure(bg=bg)
            self._draw()

    def _on_enter(self, _e=None) -> None:
        self._hovered = True
        self._draw()

    def _on_leave(self, _e=None) -> None:
        self._hovered = False
        self._draw()

    def _on_focus_in(self, _e=None) -> None:
        self._focused = True
        self._draw()

    def _on_focus_out(self, _e=None) -> None:
        self._focused = False
        self._draw()

    def _on_activate(self, _e=None) -> None:
        self._value = not self._value
        self._draw()
        if self._command is not None:
            self._command(self._value)

    def _draw_capsule(self, x1: float, y1: float, x2: float, y2: float, *, fill: str, outline: str = "", width: float = 0) -> None:
        d = y2 - y1
        if outline and width > 0:
            # Outer ring capsule then inner fill capsule avoids polygon smoothing artifacts on HiDPI.
            self.create_oval(x1, y1, x1 + d, y2, fill=outline, outline="")
            self.create_oval(x2 - d, y1, x2, y2, fill=outline, outline="")
            self.create_rectangle(x1 + d / 2.0, y1, x2 - d / 2.0, y2, fill=outline, outline="")
            ix1, iy1, ix2, iy2 = x1 + width, y1 + width, x2 - width, y2 - width
            id_ = iy2 - iy1
            self.create_oval(ix1, iy1, ix1 + id_, iy2, fill=fill, outline="")
            self.create_oval(ix2 - id_, iy1, ix2, iy2, fill=fill, outline="")
            self.create_rectangle(ix1 + id_ / 2.0, iy1, ix2 - id_ / 2.0, iy2, fill=fill, outline="")
        else:
            self.create_oval(x1, y1, x1 + d, y2, fill=fill, outline="")
            self.create_oval(x2 - d, y1, x2, y2, fill=fill, outline="")
            self.create_rectangle(x1 + d / 2.0, y1, x2 - d / 2.0, y2, fill=fill, outline="")

    def _draw(self) -> None:
        self.delete("all")
        x1 = self.PAD_X
        y1 = self.PAD_Y
        x2 = x1 + self.TRACK_W
        y2 = y1 + self.TRACK_H

        if self._focused:
            self._draw_capsule(
                x1 - 3,
                y1 - 3,
                x2 + 3,
                y2 + 3,
                fill=self._canvas_bg,
                outline=VoltTheme.PRIMARY_SOFT,
                width=2,
            )

        if self._value:
            track_fill = VoltTheme.PRIMARY_SOFT if self._hovered else VoltTheme.PRIMARY
            self._draw_capsule(x1, y1, x2, y2, fill=track_fill)
            kx1 = x2 - 3 - self.KNOB_D
            knob_fill = VoltTheme.ON_PRIMARY
        else:
            border = VoltTheme.MUTE if self._hovered else VoltTheme.HAIRLINE_HOVER
            self._draw_capsule(x1, y1, x2, y2, fill=VoltTheme.CANVAS_SOFT, outline=border, width=1)
            kx1 = x1 + 3
            knob_fill = VoltTheme.INK if self._hovered else VoltTheme.MUTE

        ky1 = y1 + (self.TRACK_H - self.KNOB_D) / 2.0
        self.create_oval(kx1, ky1, kx1 + self.KNOB_D, ky1 + self.KNOB_D, fill=knob_fill, outline="")


class VoltSegmentedControl(tk.Frame):
    """Voltagent dark hairline segmented selector bound to a tk.StringVar."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        options: Sequence[Tuple[str, str]],
        variable: tk.StringVar,
        font: tuple,
        bg: str = VoltTheme.CANVAS,
        padx: int = 10,
        pady: int = 5,
        gap: int = 6,
    ) -> None:
        super().__init__(parent, bg=bg)
        self._var = variable
        self._bg = bg
        self._items: Dict[str, Tuple[tk.Frame, tk.Label]] = {}

        for idx, (value, label) in enumerate(options):
            cell = tk.Frame(
                self,
                bg=VoltTheme.CANVAS_SOFT,
                highlightbackground=VoltTheme.HAIRLINE,
                highlightthickness=1,
                padx=padx,
                pady=pady,
                cursor="hand2",
            )
            cell.pack(side=tk.LEFT, padx=(0 if idx == 0 else gap, 0))
            lbl = tk.Label(
                cell,
                text=label,
                bg=VoltTheme.CANVAS_SOFT,
                fg=VoltTheme.BODY,
                font=font,
                cursor="hand2",
            )
            lbl.pack()
            for w in (cell, lbl):
                w.bind("<Button-1>", lambda _e, v=value: self._var.set(v))
            self._items[value] = (cell, lbl)

        self._var.trace_add("write", lambda *_: self._refresh())
        self._refresh()

    def _refresh(self) -> None:
        cur = self._var.get().strip()
        for value, (cell, lbl) in self._items.items():
            active = value == cur
            if active:
                cell.configure(bg="#112922", highlightbackground=VoltTheme.PRIMARY)
                lbl.configure(bg="#112922", fg=VoltTheme.PRIMARY)
            else:
                cell.configure(bg=VoltTheme.CANVAS_SOFT, highlightbackground=VoltTheme.HAIRLINE)
                lbl.configure(bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.BODY)


class VoltPortraitCard(tk.Frame):
    """Zero-dependency per-persona portrait card (animated GIF, static PNG, or placeholder)."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        font_mono: tuple,
        font_display: tuple,
        font_sm: tuple,
        on_pick: Callable[[], None],
        on_clear: Callable[[], None],
        size: int = 168,
        frame_delay_ms: int = 83,
    ) -> None:
        super().__init__(
            parent,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            cursor="hand2",
        )
        self._font_mono = font_mono
        self._font_display = font_display
        self._font_sm = font_sm
        self._on_pick = on_pick
        self._on_clear = on_clear
        self._size = size
        self._frame_delay_ms = frame_delay_ms

        self._persona_id: Optional[str] = None
        self._display_name: str = ""
        self._avatar_path: Optional[Path] = None
        self._mode: str = "empty"  # "empty" | "png" | "gif"
        self._frames: List[tk.PhotoImage] = []
        self._all_loaded: bool = True
        self._playing: bool = False
        self._frame_idx: int = 0
        self._after_id: Optional[str] = None
        self._hovered: bool = False
        self._suspended: bool = False
        # Cache by (path_str, mtime_ns) -> [frames, all_loaded]
        self._cache: Dict[Tuple[str, int], Tuple[List[tk.PhotoImage], bool]] = {}

        stage_wrap = tk.Frame(self, bg=VoltTheme.CANVAS, cursor="hand2")
        stage_wrap.pack(fill=tk.X, padx=6, pady=(6, 4))
        self._canvas = tk.Canvas(
            stage_wrap,
            width=size,
            height=size,
            bg=VoltTheme.CANVAS,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._canvas.pack(anchor="center")

        tk.Frame(self, bg=VoltTheme.HAIRLINE, height=1).pack(fill=tk.X)

        bar = tk.Frame(self, bg=VoltTheme.CANVAS, padx=10, pady=5)
        bar.pack(fill=tk.X)
        self._dot = tk.Canvas(bar, width=7, height=7, bg=VoltTheme.CANVAS, highlightthickness=0)
        self._dot_id = self._dot.create_oval(1, 1, 6, 6, fill=VoltTheme.HAIRLINE_HOVER, outline="")
        self._dot.pack(side=tk.LEFT, padx=(0, 6))

        self._state_lbl = tk.Label(
            bar,
            text="NO AVATAR",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=font_mono,
        )
        self._state_lbl.pack(side=tk.LEFT)

        self._clear_lbl = tk.Label(
            bar,
            text="제거",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=font_mono,
            cursor="hand2",
        )
        self._sep_lbl = tk.Label(
            bar,
            text="·",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.HAIRLINE,
            font=font_mono,
        )
        self._pick_lbl = tk.Label(
            bar,
            text="등록",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.BODY,
            font=font_mono,
            cursor="hand2",
        )
        self._pick_lbl.pack(side=tk.RIGHT)

        for w in (self, stage_wrap, self._canvas):
            w.bind("<Button-1>", self._on_stage_click)
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)

        self._pick_lbl.bind("<Button-1>", lambda _e: self._on_pick())
        self._pick_lbl.bind("<Enter>", lambda _e: self._pick_lbl.configure(fg=VoltTheme.PRIMARY_SOFT))
        self._pick_lbl.bind("<Leave>", lambda _e: self._pick_lbl.configure(fg=VoltTheme.BODY))

        self._clear_lbl.bind("<Button-1>", lambda _e: self._on_clear())
        self._clear_lbl.bind("<Enter>", lambda _e: self._clear_lbl.configure(fg=VoltTheme.DANGER_TEXT))
        self._clear_lbl.bind("<Leave>", lambda _e: self._clear_lbl.configure(fg=VoltTheme.MUTE))

        self.bind("<Destroy>", self._on_destroy)

    def _on_enter(self, _e: tk.Event) -> None:
        self._hovered = True
        self.configure(highlightbackground=VoltTheme.PRIMARY_SOFT)
        if self._mode == "empty":
            self._draw_placeholder()

    def _on_leave(self, _e: tk.Event) -> None:
        self._hovered = False
        border = VoltTheme.PRIMARY if self._playing else VoltTheme.HAIRLINE
        self.configure(highlightbackground=border)
        if self._mode == "empty":
            self._draw_placeholder()

    def _on_stage_click(self, _e: tk.Event) -> None:
        if not self._persona_id:
            return
        if self._mode == "gif":
            self.play(restart=True)
        else:
            self._on_pick()

    def _on_destroy(self, _e: tk.Event) -> None:
        self._cancel_timer()

    def _cancel_timer(self) -> None:
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _update_bar_actions(self, has_avatar: bool) -> None:
        self._clear_lbl.pack_forget()
        self._sep_lbl.pack_forget()
        self._pick_lbl.pack_forget()
        if not self._persona_id:
            return
        if has_avatar:
            self._clear_lbl.pack(side=tk.RIGHT)
            self._sep_lbl.pack(side=tk.RIGHT, padx=4)
            self._pick_lbl.configure(text="교체")
            self._pick_lbl.pack(side=tk.RIGHT)
        else:
            self._pick_lbl.configure(text="등록")
            self._pick_lbl.pack(side=tk.RIGHT)

    def _draw_placeholder(self) -> None:
        c = self._canvas
        c.delete("all")
        s = self._size
        pad = 6
        border = VoltTheme.PRIMARY_SOFT if self._hovered else VoltTheme.DASHED
        c.create_rectangle(pad, pad, s - pad, s - pad, outline=border, dash=(3, 4), width=1, fill="#141414")

        initial = (self._display_name.strip() or self._persona_id or "?")[0].upper()
        cx, cy = s // 2, s // 2 - 14
        r = 28
        ring_color = VoltTheme.PRIMARY_SOFT if self._hovered else VoltTheme.HAIRLINE_HOVER
        c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=ring_color, fill=VoltTheme.CANVAS_SOFT, width=1)
        c.create_text(cx, cy, text=initial, fill=VoltTheme.INK_STRONG, font=self._font_display)
        c.create_text(
            cx,
            cy + 46,
            text="+ 아바타 등록" if self._persona_id else "페르소나 없음",
            fill=VoltTheme.INK if self._hovered else VoltTheme.BODY,
            font=self._font_sm,
        )
        c.create_text(
            cx,
            cy + 64,
            text="GIF · PNG · JPG",
            fill=VoltTheme.MUTE,
            font=self._font_mono,
        )

    def _draw_image(self, photo: tk.PhotoImage) -> None:
        c = self._canvas
        c.delete("all")
        c.create_image(self._size // 2, self._size // 2, image=photo, anchor="center")

    def _fit_photo(self, photo: tk.PhotoImage) -> tk.PhotoImage:
        w, h = photo.width(), photo.height()
        if w <= self._size and h <= self._size:
            return photo
        factor = max(1, (max(w, h) + self._size - 1) // self._size)
        return photo.subsample(factor, factor)

    def _get_frame(self, idx: int) -> Optional[tk.PhotoImage]:
        if idx < len(self._frames):
            return self._frames[idx]
        if self._all_loaded or not self._avatar_path or self._mode != "gif":
            return None
        try:
            raw = tk.PhotoImage(file=str(self._avatar_path), format=f"gif -index {idx}")
            frame = self._fit_photo(raw)
            self._frames.append(frame)
            return frame
        except tk.TclError:
            self._all_loaded = True
            self._sync_cache()
            return None

    def _sync_cache(self) -> None:
        if not self._avatar_path:
            return
        try:
            key = (str(self._avatar_path), self._avatar_path.stat().st_mtime_ns)
            self._cache[key] = (self._frames, self._all_loaded)
        except OSError:
            pass

    def set_persona(
        self,
        persona_id: Optional[str],
        display_name: str,
        avatar_path: Optional[Path],
        *,
        auto_play: bool = True,
    ) -> None:
        self._cancel_timer()
        self._playing = False
        self._persona_id = persona_id
        self._display_name = display_name
        self._avatar_path = avatar_path if (avatar_path and avatar_path.is_file()) else None
        self.configure(highlightbackground=VoltTheme.HAIRLINE)

        if self._suspended:
            self._frames = []
            self._all_loaded = False
            self._mode = "empty" if not self._avatar_path else ("gif" if self._avatar_path.suffix.lower() == ".gif" else "png")
            return

        if not self._persona_id or not self._avatar_path:
            self._mode = "empty"
            self._frames = []
            self._all_loaded = True
            self._dot.itemconfigure(self._dot_id, fill=VoltTheme.HAIRLINE_HOVER)
            self._state_lbl.configure(text="NO AVATAR", fg=VoltTheme.MUTE)
            self._update_bar_actions(has_avatar=False)
            self._draw_placeholder()
            return

        ext = self._avatar_path.suffix.lower()
        try:
            cache_key = (str(self._avatar_path), self._avatar_path.stat().st_mtime_ns)
        except OSError:
            cache_key = (str(self._avatar_path), 0)

        cached = self._cache.get(cache_key)
        if cached is not None:
            self._frames, self._all_loaded = cached
            self._mode = "gif" if ext == ".gif" else "png"
        else:
            try:
                if ext == ".gif":
                    first = self._fit_photo(tk.PhotoImage(file=str(self._avatar_path), format="gif -index 0"))
                    self._mode = "gif"
                    self._frames = [first]
                    self._all_loaded = False
                else:
                    img = self._fit_photo(tk.PhotoImage(file=str(self._avatar_path)))
                    self._mode = "png"
                    self._frames = [img]
                    self._all_loaded = True
                self._cache[cache_key] = (self._frames, self._all_loaded)
            except Exception:
                self._avatar_path = None
                self._mode = "empty"
                self._frames = []
                self._all_loaded = True
                self._dot.itemconfigure(self._dot_id, fill=VoltTheme.HAIRLINE_HOVER)
                self._state_lbl.configure(text="NO AVATAR", fg=VoltTheme.MUTE)
                self._update_bar_actions(has_avatar=False)
                self._draw_placeholder()
                return

        self._update_bar_actions(has_avatar=True)
        if self._mode == "gif":
            self._draw_image(self._frames[0])
            self._dot.itemconfigure(self._dot_id, fill=VoltTheme.PRIMARY_DEEP)
            self._state_lbl.configure(text="GIF · READY", fg=VoltTheme.MUTE)
            if auto_play:
                self.play(restart=True)
        else:
            self._draw_image(self._frames[0])
            self._dot.itemconfigure(self._dot_id, fill=VoltTheme.PRIMARY_DEEP)
            self._state_lbl.configure(text="PNG · STATIC", fg=VoltTheme.MUTE)

    def play(self, *, restart: bool = True) -> None:
        if self._suspended or not self.winfo_exists() or self._mode != "gif" or not self._frames:
            return
        if self._playing and not restart:
            return
        self._cancel_timer()
        self._playing = True
        self._frame_idx = 0
        self.configure(highlightbackground=VoltTheme.PRIMARY)
        self._dot.itemconfigure(self._dot_id, fill=VoltTheme.PRIMARY)
        self._state_lbl.configure(text="GIF · PLAYING", fg=VoltTheme.PRIMARY_SOFT)
        self._step()

    def _step(self) -> None:
        if not self.winfo_exists():
            return
        frame = self._get_frame(self._frame_idx)
        if frame is None:
            self._playing = False
            self._after_id = None
            border = VoltTheme.PRIMARY_SOFT if self._hovered else VoltTheme.HAIRLINE
            self.configure(highlightbackground=border)
            self._dot.itemconfigure(self._dot_id, fill=VoltTheme.PRIMARY_DEEP)
            label = "GIF · STATIC" if len(self._frames) <= 1 else "GIF · READY"
            self._state_lbl.configure(text=label, fg=VoltTheme.MUTE)
            return
        self._draw_image(frame)
        self._frame_idx += 1
        self._after_id = self.after(self._frame_delay_ms, self._step)

    def release_memory(self) -> int:
        """Stops animation and drops all cached PhotoImage frames for low-memory tray mode."""
        self._cancel_timer()
        self._playing = False
        cached_count = sum(len(fr) for fr, _ in self._cache.values())
        released = max(cached_count, len(self._frames))
        try:
            self._canvas.delete("all")
        except Exception:
            pass
        self._frames = []
        self._cache.clear()
        self._all_loaded = False
        self._suspended = True
        try:
            self._dot.itemconfigure(self._dot_id, fill=VoltTheme.HAIRLINE_HOVER)
            self._state_lbl.configure(text="LOW-MEM · PAUSED", fg=VoltTheme.MUTE)
        except Exception:
            pass
        return released

    def prune_inactive_cache(self) -> int:
        """Drops cached frames belonging to personas other than the active one."""
        active_key: Optional[Tuple[str, int]] = None
        if self._avatar_path and self._avatar_path.is_file():
            try:
                active_key = (str(self._avatar_path), self._avatar_path.stat().st_mtime_ns)
            except OSError:
                active_key = (str(self._avatar_path), 0)
        removed = 0
        for key in list(self._cache.keys()):
            if key != active_key:
                frames, _ = self._cache.pop(key)
                removed += len(frames)
        return removed

    def restore_portrait(self, *, auto_play: bool = True) -> None:
        """Resumes lazy portrait loading after returning from low-memory tray mode."""
        self._suspended = False
        av_path = self._avatar_path if (self._avatar_path and self._avatar_path.is_file()) else None
        self.set_persona(self._persona_id, self._display_name, av_path, auto_play=auto_play)

    def memory_stats(self) -> Dict[str, Any]:
        return {
            "cached_entries": len(self._cache),
            "cached_frames": sum(len(fr) for fr, _ in self._cache.values()),
            "active_frames": len(self._frames),
            "playing": bool(self._playing),
            "suspended": bool(self._suspended),
        }


# =====================================================================
# 3. Persona Studio Main Application (100% Addon-Driven)
# =====================================================================
class PersonaStudioApp:
    def __init__(
        self,
        root: tk.Tk,
        *,
        personas_dir: Path | str = DEFAULT_PERSONAS_DIR,
        db_path: Path | str = DEFAULT_DB_PATH,
        addons_dir: Path | str = DEFAULT_ADDONS_DIR,
        enable_tray: bool = False,
        start_in_tray: bool = False,
        startup_manager: Optional[StartupManager] = None,
        tray_controller: Optional[Any] = None,
        launcher_path: Optional[Path | str] = None,
        start_local_hub: bool = False,
        local_hub_poll_interval: float = 4.0,
        check_updates: bool = False,
        update_checker: Optional[StudioUpdateChecker] = None,
    ) -> None:
        self.root = root
        self.personas_dir = Path(personas_dir)
        self.db_path = Path(db_path)
        self.launcher_path = Path(launcher_path) if launcher_path else (ROOT_DIR / "persona_studio.pyw")
        self.store = PersonaStore(personas_dir)
        self.store.ensure_initialized()
        self.visuals = PersonaVisualStore(self.store)
        self.moods = PersonaMoodStore(self.db_path.parent / "persona_mood.json")
        self.remote_gw = RemoteGatewayStore(self.db_path.parent / "remote_gateway.json")
        self.engine = PersonaSyncEngine(
            personas_dir=personas_dir,
            db_path=db_path,
            addons_dir=addons_dir,
        )
        self.addons: Dict[str, AddonPlugin] = self.engine.get_addons()
        self.startup_manager: StartupManager = startup_manager or StartupManager(launcher_path=self.launcher_path)
        self.studio_settings: Dict[str, bool] = self._load_studio_settings()

        self.current_id: Optional[str] = None
        self.persona_ids: List[str] = []
        self.active_tab: str = "meta"
        self.portrait_card: Optional[VoltPortraitCard] = None
        self._initial_load_pending: bool = True

        # Low-memory tray lifecycle state
        self._tray_enabled: bool = bool(enable_tray)
        self._start_in_tray_requested: bool = bool(start_in_tray)
        self._tray: Optional[Any] = tray_controller
        self._in_tray: bool = False
        self._quitting: bool = False
        self._tray_hint_shown: bool = False
        self._minimize_scheduled: bool = False
        self._pending_reload_id: Optional[str] = None
        self._external_poll_id: Optional[str] = None
        self._catalog_warm_after_id: Optional[str] = None
        self._last_external_sig: Tuple[int, int, int] = (0, 0, 0)
        self._last_observed_default: str = ""
        self._loaded_editor_snapshot: Optional[Tuple[Any, ...]] = None
        self._model_catalog_data_dir: Path = self.db_path.parent
        self._model_catalog_cache_path: Optional[Path] = None
        self._model_catalog_mem: Optional[Dict[str, Any]] = None
        self._syncing_council_fields: bool = False
        self._local_hub_mgr: Optional[Any] = None
        self._local_hub_state: Optional[Any] = None
        self._local_hub_error: str = ""
        self._local_hub_poll_interval: float = max(0.2, float(local_hub_poll_interval))
        self._daemon_proc: Optional[subprocess.Popen[Any]] = None
        self._daemon_meta: Optional[Dict[str, Any]] = None
        self._daemon_owned: bool = False
        self._keep_daemon_on_quit: bool = False

        # GitHub release/tag update checker state
        self._check_updates_enabled: bool = bool(check_updates)
        self.update_checker: StudioUpdateChecker = update_checker or StudioUpdateChecker(
            current_version=__version__,
            repo=DEFAULT_GITHUB_REPO,
            cache_path=self.db_path.parent / DEFAULT_UPDATE_CACHE_FILENAME,
        )
        self._latest_update_result: Optional[UpdateCheckResult] = self.update_checker.load_cached_result()
        self._update_check_in_flight: bool = False
        self._update_check_after_id: Optional[str] = None
        self._notified_update_version: str = ""
        self.version_pill: Optional[VoltPill] = None

        # Stage Visuals tab bindings (SSOT managed by PersonaVisualStore)
        self.var_live2d_path = tk.StringVar()
        self.var_visual_summary = tk.StringVar(value="활성 스테이지 모드를 확인하는 중입니다.")
        self.var_live2d_meta = tk.StringVar(value="연결된 Live2D 모델 없음")
        self.var_puppet_meta = tk.StringVar(value="2.5D 퍼펫 미생성")
        self.var_live_mood = tk.StringVar(value="LIVE MOOD: default (대기)")
        self.visual_mode_pill: Optional[VoltPill] = None
        self.var_remote_enabled = tk.BooleanVar(value=False)
        self.var_remote_allow_chat = tk.BooleanVar(value=True)
        self.var_remote_host = tk.StringVar(value="127.0.0.1")
        self.var_remote_port = tk.StringVar(value="8766")
        self.var_remote_model = tk.StringVar(value="pro")
        self.var_remote_status = tk.StringVar(value="원격 게이트웨이 비활성 (LAN/VPN · 터널 준비)")

        # Dynamic addon bindings
        self.addon_field_specs: List[Tuple[AddonPlugin, FieldSpec]] = []
        self.addon_field_vars: Dict[Tuple[str, str], tk.StringVar] = {}
        self.addon_target_vars: Dict[str, tk.BooleanVar] = {}
        self.addon_editors: Dict[str, scrolledtext.ScrolledText] = {}
        self._utility_status_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        self._utility_checklist_open: Dict[str, bool] = {}
        self._prompt_addon_hdr_widgets: Dict[str, Dict[str, Any]] = {}
        self._meta_opt_in_state_labels: Dict[str, tk.Frame] = {}
        self._utility_addons_host: Optional[tk.Frame] = None
        self._utility_jump_host: Optional[tk.Frame] = None
        self._addons_scroll_canvas: Optional[tk.Canvas] = None
        self._addons_util_wrap: Optional[tk.Frame] = None

        if start_in_tray and self._can_use_tray():
            self.root.withdraw()

        self.root.title("Method of Loci — Persona Studio")
        self.root.geometry("1180x780")
        self.root.minsize(960, 640)
        self.root.configure(bg=VoltTheme.CANVAS)
        self._apply_app_icon()
        _apply_win_dark_titlebar(self.root)

        self._init_fonts()
        self._build_layout()
        self._bind_shortcuts()
        self.root.bind("<Unmap>", self._on_root_unmap)
        self.root.bind("<Destroy>", self._on_root_destroy)
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)

        boot_in_tray = False
        if start_in_tray and self._can_use_tray():
            if self._ensure_tray_started():
                boot_in_tray = True
                self._in_tray = True
                if self.portrait_card is not None:
                    self.portrait_card._suspended = True
            else:
                self.root.deiconify()

        self.refresh_list(select_first=True)
        self._initial_load_pending = False
        self._sync_external_baseline()
        self._schedule_external_poll()

        if start_local_hub:
            self._start_local_hub()

        if self._latest_update_result is not None:
            self._apply_update_result_ui(self._latest_update_result, notify_tray=False, update_status=False)

        if boot_in_tray:
            self._update_tray_tooltip()
            trim_process_memory()
        else:
            if self._can_use_tray():
                self._ensure_tray_started()
                self._update_tray_tooltip()
            if self.portrait_card is not None:
                self.root.after(140, lambda: self._play_portrait(restart=True))
            if self.addons:
                self._catalog_warm_after_id = self.root.after(700, self._warm_model_catalog_async)

        if self._check_updates_enabled and self.studio_settings.get("auto_check_updates", True):
            self._schedule_update_check(delay_ms=2500)

    def _play_portrait(self, *, restart: bool = True) -> None:
        if self.portrait_card is not None:
            try:
                self.portrait_card.play(restart=restart)
            except Exception:
                pass

    def _refresh_portrait(self, record: Optional[Dict[str, Any]], *, auto_play: bool = True) -> None:
        if self.portrait_card is None:
            return
        if not record:
            self.portrait_card.set_persona(None, "", None, auto_play=False)
            return
        pid = record["id"]
        av_path = self.store.get_avatar_path(pid)
        self.portrait_card.set_persona(
            pid,
            record.get("display_name") or pid,
            av_path,
            auto_play=auto_play and not self._initial_load_pending,
        )

    def _pick_persona_avatar(self) -> None:
        if not self.current_id:
            return
        picked = filedialog.askopenfilename(
            title=f"'{self.current_id}' 페르소나 아바타 선택 (GIF / PNG / JPG)",
            filetypes=[
                ("Avatar Images", "*.gif;*.png;*.jpg;*.jpeg;*.webp;*.bmp"),
                ("Animated GIF", "*.gif"),
                ("PNG Images", "*.png"),
                ("All files", "*.*"),
            ],
            parent=self.root,
        )
        if not picked:
            return
        try:
            saved = self.store.set_avatar(self.current_id, picked)
            rec = self.store.get_persona(self.current_id)
            self._refresh_portrait(rec, auto_play=True)
            self._refresh_visuals_tab()
            self._set_status(f"AVATAR — personas/{self.current_id}/{saved.name} 등록 완료")
        except Exception as exc:
            self._volt_alert("아바타 등록 실패", str(exc), eyebrow="E R R O R", tone="danger")

    def _clear_persona_avatar(self) -> None:
        if not self.current_id:
            return
        if not self.store.get_avatar_path(self.current_id):
            return
        if not self._volt_confirm(
            "아바타 제거",
            f"'{self.current_id}' 페르소나에 연결된 아바타 파일을 제거하시겠습니까?",
            eyebrow="P O R T R A I T",
            confirm_text="제거",
            danger=True,
        ):
            return
        self.store.remove_avatar(self.current_id)
        rec = self.store.get_persona(self.current_id)
        self._refresh_portrait(rec, auto_play=False)
        self._refresh_visuals_tab()
        self._set_status(f"AVATAR — {self.current_id} 아바타 제거 완료")

    def _apply_app_icon(self) -> None:
        assets_dir = ROOT_DIR / "assets"
        ico_path = assets_dir / "icon.ico"
        png_path = assets_dir / "icon.png"
        if sys.platform == "win32" and ico_path.is_file():
            try:
                self.root.iconbitmap(default=str(ico_path))
            except Exception:
                pass
        if png_path.is_file():
            try:
                self._icon_photo = tk.PhotoImage(file=str(png_path))
                self.root.iconphoto(True, self._icon_photo)
            except Exception:
                self._icon_photo = None

    def _init_fonts(self) -> None:
        sans = _pick_font(["Inter", "Pretendard", "Segoe UI", "Malgun Gothic"], "Malgun Gothic")
        mono = _pick_font(["SF Mono", "JetBrains Mono", "Cascadia Mono", "Consolas"], "Consolas")

        self.f_display = (sans, 17, "normal")
        self.f_section = (sans, 13, "bold")
        self.f_eyebrow = (sans, 9, "bold")
        self.f_body = (sans, 10, "normal")
        self.f_body_bold = (sans, 10, "bold")
        self.f_sm = (sans, 9, "normal")
        self.f_sm_bold = (sans, 9, "bold")
        self.f_btn = (sans, 9, "bold")
        self.f_mono = (mono, 10, "normal")
        self.f_mono_sm = (mono, 9, "normal")
        self.f_mono_bold = (mono, 9, "bold")

    def _hotswap_addons(self) -> List[AddonPlugin]:
        return [a for a in self.addons.values() if a.supports_hotswap]

    def _importable_addons(self) -> List[AddonPlugin]:
        return [a for a in self.addons.values() if a.supports_import]

    def _prompt_addons(self) -> List[AddonPlugin]:
        return [a for a in self.addons.values() if getattr(a, "supports_prompt_addon", True)]

    def _utility_addons(self) -> List[AddonPlugin]:
        return [a for a in self.addons.values() if not getattr(a, "supports_prompt_addon", True)]

    def _opt_in_addons(self) -> List[AddonPlugin]:
        return [a for a in self.addons.values() if a.opt_in_per_persona]

    def _build_layout(self) -> None:
        # ── Top Nav Bar (nav-bar) ──────────────────────────────────────
        nav = tk.Frame(self.root, bg=VoltTheme.CANVAS, padx=24, pady=12)
        nav.pack(fill=tk.X)

        brand = tk.Frame(nav, bg=VoltTheme.CANVAS)
        brand.pack(side=tk.LEFT)
        tk.Label(brand, text="⚡", bg=VoltTheme.CANVAS, fg=VoltTheme.PRIMARY, font=(self.f_mono[0], 14, "bold")).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        tk.Label(
            brand,
            text="Method of Loci",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK_STRONG,
            font=self.f_section,
        ).pack(side=tk.LEFT)
        tk.Label(
            brand,
            text="  /  PERSONA STUDIO",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_mono_sm,
        ).pack(side=tk.LEFT, padx=(4, 12))
        self.slot_pill = VoltPill(
            brand,
            text="SSOT · WAL",
            font=self.f_mono_sm,
            fg=VoltTheme.PRIMARY_SOFT,
            border=VoltTheme.HAIRLINE,
            dot_color=VoltTheme.PRIMARY,
            canvas_bg=VoltTheme.CANVAS,
        )
        self.slot_pill.pack(side=tk.LEFT)
        self.version_pill = VoltPill(
            brand,
            text=format_version_tag(self.update_checker.current_version),
            font=self.f_mono_sm,
            fg=VoltTheme.MUTE,
            border=VoltTheme.HAIRLINE,
            canvas_bg=VoltTheme.CANVAS,
            padx=9,
            pady=3,
        )
        self.version_pill.configure(cursor="hand2")
        self.version_pill.bind("<Button-1>", lambda _e: self._open_update_modal())
        self.version_pill.pack(side=tk.LEFT, padx=(8, 0))

        actions = tk.Frame(nav, bg=VoltTheme.CANVAS)
        actions.pack(side=tk.RIGHT)
        VoltButton(actions, text="경로 설정", command=self._open_targets_modal, variant="outline", font=self.f_btn, padx=12, pady=6).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        VoltButton(actions, text="합성 미리보기", command=self._open_preview_modal, variant="outline", font=self.f_btn, padx=12, pady=6).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        VoltButton(actions, text="저장  Ctrl+S", command=self.save_current, variant="outline", font=self.f_btn, padx=14, pady=6).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        VoltButton(actions, text="전체 앱 동기화", command=self.sync_all_apps, variant="primary", font=self.f_btn, padx=16, pady=6).pack(
            side=tk.LEFT
        )

        tk.Frame(self.root, bg=VoltTheme.HAIRLINE, height=1).pack(fill=tk.X)

        # ── Main App Shell ────────────────────────────────────────────
        shell = tk.Frame(self.root, bg=VoltTheme.CANVAS)
        shell.pack(fill=tk.BOTH, expand=True)

        # Left Sidebar
        sidebar = tk.Frame(shell, bg=VoltTheme.CANVAS, width=284)
        sidebar.pack(side=tk.LEFT, fill=tk.Y)
        sidebar.pack_propagate(False)

        side_hdr = tk.Frame(sidebar, bg=VoltTheme.CANVAS, padx=16, pady=14)
        side_hdr.pack(fill=tk.X)
        tk.Label(
            side_hdr,
            text="P E R S O N A S",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(side=tk.LEFT)
        self.count_pill = VoltPill(
            side_hdr,
            text="0",
            font=self.f_mono_sm,
            fg=VoltTheme.BODY,
            border=VoltTheme.HAIRLINE,
            canvas_bg=VoltTheme.CANVAS,
            padx=8,
            pady=1,
        )
        self.count_pill.pack(side=tk.RIGHT)

        DashedDivider(sidebar).pack(fill=tk.X, padx=16)

        list_wrap = tk.Frame(sidebar, bg=VoltTheme.CANVAS)
        list_wrap.pack(fill=tk.BOTH, expand=True, padx=12, pady=10)
        self.rows_canvas = tk.Canvas(list_wrap, bg=VoltTheme.CANVAS, highlightthickness=0, bd=0)
        self.rows_scroll = tk.Scrollbar(list_wrap, orient=tk.VERTICAL, command=self.rows_canvas.yview)
        self.rows_frame = tk.Frame(self.rows_canvas, bg=VoltTheme.CANVAS)
        self.rows_frame.bind(
            "<Configure>",
            lambda _e: self.rows_canvas.configure(scrollregion=self.rows_canvas.bbox("all")),
        )
        self.rows_win = self.rows_canvas.create_window((0, 0), window=self.rows_frame, anchor="nw")
        self.rows_canvas.bind(
            "<Configure>",
            lambda e: self.rows_canvas.itemconfigure(self.rows_win, width=e.width),
        )
        self.rows_canvas.configure(yscrollcommand=self.rows_scroll.set)
        self.rows_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        portrait_wrap = tk.Frame(sidebar, bg=VoltTheme.CANVAS)
        self.portrait_card = VoltPortraitCard(
            portrait_wrap,
            font_mono=self.f_mono_sm,
            font_display=self.f_display,
            font_sm=self.f_sm_bold,
            on_pick=self._pick_persona_avatar,
            on_clear=self._clear_persona_avatar,
        )
        self.portrait_card.pack(fill=tk.X)
        portrait_wrap.pack(fill=tk.X, padx=14, pady=(2, 10))

        DashedDivider(sidebar).pack(fill=tk.X, padx=16)

        side_actions = tk.Frame(sidebar, bg=VoltTheme.CANVAS, padx=14, pady=12)
        side_actions.pack(fill=tk.X)
        VoltButton(side_actions, text="+ 새 페르소나 추가", command=self.create_new_persona, variant="ghost", font=self.f_btn, padx=12, pady=7).pack(
            fill=tk.X, pady=(0, 6)
        )
        has_hotswap = bool(self._hotswap_addons())
        if has_hotswap:
            VoltButton(
                side_actions,
                text="⚡ 이 페르소나로 즉시 핫스왑",
                command=self.hotswap_current_persona,
                variant="primary",
                font=self.f_sm_bold,
                padx=10,
                pady=7,
            ).pack(fill=tk.X, pady=(0, 6))

        importable = self._importable_addons()
        if not has_hotswap or importable:
            row_a = tk.Frame(side_actions, bg=VoltTheme.CANVAS)
            row_a.pack(fill=tk.X, pady=(0, 6))
            if not has_hotswap:
                VoltButton(row_a, text="기본 지정", command=self.set_current_as_default, variant="outline", font=self.f_sm_bold, padx=10, pady=6).pack(
                    side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6 if importable else 0)
                )
            if importable:
                imp_label = f"{importable[0].display_name} 가져오기" if len(importable) == 1 else "외부 앱 가져오기"
                VoltButton(row_a, text=imp_label, command=self._trigger_import, variant="outline", font=self.f_sm_bold, padx=10, pady=6).pack(
                    side=tk.LEFT, fill=tk.X, expand=True
                )

        VoltButton(side_actions, text="선택 페르소나 삭제", command=self.delete_current, variant="danger", font=self.f_sm_bold, padx=10, pady=6).pack(
            fill=tk.X
        )

        tk.Frame(shell, bg=VoltTheme.HAIRLINE, width=1).pack(side=tk.LEFT, fill=tk.Y)

        # ── Right Editor Workspace ────────────────────────────────────
        right = tk.Frame(shell, bg=VoltTheme.CANVAS, padx=24, pady=16)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        ed_hdr = tk.Frame(right, bg=VoltTheme.CANVAS)
        ed_hdr.pack(fill=tk.X, pady=(0, 12))

        title_col = tk.Frame(ed_hdr, bg=VoltTheme.CANVAS)
        title_col.pack(side=tk.LEFT)
        self.lbl_title = tk.Label(
            title_col,
            text="페르소나 선택",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK_STRONG,
            font=self.f_display,
        )
        self.lbl_title.pack(anchor="w")

        meta_row = tk.Frame(title_col, bg=VoltTheme.CANVAS)
        meta_row.pack(anchor="w", pady=(6, 0))
        self.scope_pill = VoltPill(
            meta_row,
            text="scope: -",
            font=self.f_mono_sm,
            fg=VoltTheme.PRIMARY_SOFT,
            bg=VoltTheme.CANVAS_SOFT,
            border=VoltTheme.HAIRLINE,
            canvas_bg=VoltTheme.CANVAS,
        )
        self.scope_pill.pack(side=tk.LEFT, padx=(0, 8))
        self.metrics_pill = VoltPill(
            meta_row,
            text="0 chars · 0 lines",
            font=self.f_mono_sm,
            fg=VoltTheme.MUTE,
            bg=VoltTheme.CANVAS,
            border=VoltTheme.HAIRLINE,
            canvas_bg=VoltTheme.CANVAS,
        )
        self.metrics_pill.pack(side=tk.LEFT)

        tab_bar = tk.Frame(right, bg=VoltTheme.CANVAS)
        tab_bar.pack(fill=tk.X)
        self._tab_buttons: Dict[str, tuple] = {}
        tabs_spec = [
            ("meta", "01  기본 정보 · 스코프"),
            ("prompt", "02  코어 프롬프트  prompt.md"),
            ("addons", f"03  애드온  addons/ ({len(self.addons)})"),
            ("visuals", "04  비주얼 · 스테이지  live2d / puppet"),
            ("versions", "05  버전 · 백업  versions/"),
        ]
        for key, label in tabs_spec:
            wrap = tk.Frame(tab_bar, bg=VoltTheme.CANVAS, cursor="hand2")
            wrap.pack(side=tk.LEFT, padx=(0, 20))
            lbl = tk.Label(wrap, text=label, bg=VoltTheme.CANVAS, fg=VoltTheme.MUTE, font=self.f_sm_bold, pady=8)
            lbl.pack()
            bar = tk.Frame(wrap, bg=VoltTheme.CANVAS, height=2)
            bar.pack(fill=tk.X)
            for w in (wrap, lbl, bar):
                w.bind("<Button-1>", lambda _e, k=key: self._switch_tab(k))
            self._tab_buttons[key] = (lbl, bar)

        tk.Frame(right, bg=VoltTheme.HAIRLINE, height=1).pack(fill=tk.X, pady=(0, 14))

        self.tab_host = tk.Frame(right, bg=VoltTheme.CANVAS)
        self.tab_host.pack(fill=tk.BOTH, expand=True)

        self.tab_frames: Dict[str, tk.Frame] = {
            "meta": self._build_meta_tab(self.tab_host),
            "prompt": self._build_prompt_tab(self.tab_host),
            "addons": self._build_addons_tab(self.tab_host),
            "visuals": self._build_visuals_tab(self.tab_host),
            "versions": self._build_versions_tab(self.tab_host),
        }
        self._switch_tab("meta")

        # ── Footer / Status Strip ─────────────────────────────────────
        tk.Frame(self.root, bg=VoltTheme.HAIRLINE, height=1).pack(fill=tk.X)
        footer = tk.Frame(self.root, bg=VoltTheme.CANVAS, padx=20, pady=6)
        footer.pack(fill=tk.X, side=tk.BOTTOM)
        VoltButton(
            footer,
            text="기억 진단",
            command=self._open_doctor_modal,
            variant="outline",
            font=self.f_mono_sm,
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT, padx=(8, 0))
        VoltButton(
            footer,
            text="Hub · 격리함",
            command=self._open_hub_quarantine_modal,
            variant="outline",
            font=self.f_mono_sm,
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT, padx=(8, 0))
        VoltButton(
            footer,
            text="트레이 · 자동실행",
            command=self._open_system_settings_modal,
            variant="outline",
            font=self.f_mono_sm,
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT, padx=(8, 0))
        if self._can_use_tray():
            VoltButton(
                footer,
                text="트레이 숨김",
                command=self.enter_tray_mode,
                variant="outline",
                font=self.f_mono_sm,
                padx=10,
                pady=3,
            ).pack(side=tk.RIGHT, padx=(8, 0))
        self.status_dot = tk.Canvas(footer, width=8, height=8, bg=VoltTheme.CANVAS, highlightthickness=0)
        self.status_dot.create_oval(1, 1, 7, 7, fill=VoltTheme.PRIMARY, outline="")
        self.status_dot.pack(side=tk.LEFT, padx=(0, 8))
        addon_names = ", ".join(self.addons.keys()) if self.addons else "없음"
        self.status_var = tk.StringVar(
            value=f"READY — 로드된 애드온: {addon_names} · 편집 후 [저장] 또는 [전체 앱 동기화]를 실행하십시오."
        )
        tk.Label(
            footer,
            textvariable=self.status_var,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_mono_sm,
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

    def _make_input_frame(self, parent: tk.Misc, var: tk.StringVar, *, readonly: bool = False, mono: bool = False) -> tk.Frame:
        box = tk.Frame(
            parent,
            bg=VoltTheme.CANVAS_SOFT if not readonly else VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightcolor=VoltTheme.PRIMARY_SOFT,
            highlightthickness=1,
            padx=10,
            pady=6,
        )
        ent = tk.Entry(
            box,
            textvariable=var,
            bg=VoltTheme.CANVAS_SOFT if not readonly else VoltTheme.CANVAS,
            fg=VoltTheme.MUTE if readonly else VoltTheme.INK,
            insertbackground=VoltTheme.PRIMARY,
            readonlybackground=VoltTheme.CANVAS,
            relief=tk.FLAT,
            bd=0,
            font=self.f_mono if mono else self.f_body,
        )
        if readonly:
            ent.configure(state="readonly")
        ent.pack(fill=tk.X, expand=True)
        box._entry = ent  # type: ignore[attr-defined]
        return box

    # =====================================================================
    # 3B. Voltagent Custom Dark Dialogs (replaces OS white messageboxes)
    # =====================================================================
    def _create_volt_dialog(self, title: str, width: int, height: int, *, accent: str = VoltTheme.PRIMARY) -> Tuple[tk.Toplevel, tk.Frame]:
        win = tk.Toplevel(self.root)
        win.title(title)
        win.configure(bg=VoltTheme.CANVAS)
        win.resizable(False, False)
        win.transient(self.root)
        _center_over_parent(win, self.root, width, height)
        _apply_win_dark_titlebar(win)

        tk.Frame(win, bg=accent, height=2).pack(fill=tk.X)
        body = tk.Frame(win, bg=VoltTheme.CANVAS, padx=24, pady=18)
        body.pack(fill=tk.BOTH, expand=True)
        return win, body

    def _volt_alert(self, title: str, message: str, *, eyebrow: str = "S T A T U S", tone: str = "primary") -> None:
        accent = {
            "primary": VoltTheme.PRIMARY,
            "warn": VoltTheme.WARN,
            "danger": VoltTheme.DANGER_TEXT,
        }.get(tone, VoltTheme.PRIMARY)

        line_count = sum(max(1, (len(ln) // 46) + 1) for ln in str(message).splitlines() or [""])
        height = min(460, max(210, 148 + line_count * 22))
        win, body = self._create_volt_dialog(title, 490, height, accent=accent)

        tk.Label(body, text=eyebrow, bg=VoltTheme.CANVAS, fg=accent, font=self.f_eyebrow).pack(anchor="w")
        tk.Label(body, text=title, bg=VoltTheme.CANVAS, fg=VoltTheme.INK_STRONG, font=self.f_section).pack(
            anchor="w", pady=(4, 10)
        )
        DashedDivider(body).pack(fill=tk.X, pady=(0, 12))
        tk.Label(
            body,
            text=message,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK,
            font=self.f_body,
            justify=tk.LEFT,
            wraplength=436,
            anchor="w",
        ).pack(fill=tk.X, expand=True, anchor="nw")

        btn_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        btn_row.pack(fill=tk.X, pady=(16, 0))
        VoltButton(btn_row, text="확인", command=win.destroy, variant="primary", font=self.f_sm_bold, padx=20, pady=6).pack(
            side=tk.RIGHT
        )

        win.bind("<Return>", lambda _e: win.destroy())
        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()
        win.focus_force()
        self.root.wait_window(win)

    def _volt_confirm(
        self,
        title: str,
        message: str,
        *,
        eyebrow: str = "C O N F I R M",
        confirm_text: str = "확인",
        danger: bool = False,
    ) -> bool:
        accent = VoltTheme.DANGER_TEXT if danger else VoltTheme.PRIMARY
        line_count = sum(max(1, (len(ln) // 46) + 1) for ln in str(message).splitlines() or [""])
        height = min(420, max(215, 152 + line_count * 22))
        win, body = self._create_volt_dialog(title, 490, height, accent=accent)

        result = {"ok": False}

        def _accept() -> None:
            result["ok"] = True
            win.destroy()

        tk.Label(body, text=eyebrow, bg=VoltTheme.CANVAS, fg=accent, font=self.f_eyebrow).pack(anchor="w")
        tk.Label(body, text=title, bg=VoltTheme.CANVAS, fg=VoltTheme.INK_STRONG, font=self.f_section).pack(
            anchor="w", pady=(4, 10)
        )
        DashedDivider(body).pack(fill=tk.X, pady=(0, 12))
        tk.Label(
            body,
            text=message,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK,
            font=self.f_body,
            justify=tk.LEFT,
            wraplength=436,
            anchor="w",
        ).pack(fill=tk.X, expand=True, anchor="nw")

        btn_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        btn_row.pack(fill=tk.X, pady=(16, 0))
        VoltButton(
            btn_row,
            text=confirm_text,
            command=_accept,
            variant="danger" if danger else "primary",
            font=self.f_sm_bold,
            padx=18,
            pady=6,
        ).pack(side=tk.RIGHT)
        VoltButton(btn_row, text="취소", command=win.destroy, variant="outline", font=self.f_sm_bold, padx=16, pady=6).pack(
            side=tk.RIGHT, padx=(0, 8)
        )

        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()
        win.focus_force()
        self.root.wait_window(win)
        return result["ok"]

    def _volt_ask_text(
        self,
        title: str,
        prompt: str,
        *,
        eyebrow: str = "N E W  P E R S O N A",
        confirm_text: str = "생성",
    ) -> Optional[str]:
        win, body = self._create_volt_dialog(title, 480, 236, accent=VoltTheme.PRIMARY)
        var = tk.StringVar()
        result: Dict[str, Optional[str]] = {"value": None}

        def _submit() -> None:
            val = var.get().strip()
            if not val:
                return
            result["value"] = val
            win.destroy()

        tk.Label(body, text=eyebrow, bg=VoltTheme.CANVAS, fg=VoltTheme.PRIMARY, font=self.f_eyebrow).pack(anchor="w")
        tk.Label(body, text=title, bg=VoltTheme.CANVAS, fg=VoltTheme.INK_STRONG, font=self.f_section).pack(
            anchor="w", pady=(4, 10)
        )
        DashedDivider(body).pack(fill=tk.X, pady=(0, 12))
        tk.Label(
            body,
            text=prompt,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.BODY,
            font=self.f_sm,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 8))

        inp = self._make_input_frame(body, var, mono=True)
        inp.pack(fill=tk.X)

        btn_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        btn_row.pack(fill=tk.X, pady=(18, 0))
        VoltButton(btn_row, text=confirm_text, command=_submit, variant="primary", font=self.f_sm_bold, padx=20, pady=6).pack(
            side=tk.RIGHT
        )
        VoltButton(btn_row, text="취소", command=win.destroy, variant="outline", font=self.f_sm_bold, padx=16, pady=6).pack(
            side=tk.RIGHT, padx=(0, 8)
        )

        win.bind("<Return>", lambda _e: _submit())
        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()
        inp._entry.focus_set()  # type: ignore[attr-defined]
        self.root.wait_window(win)
        return result["value"]

    def _make_code_editor(self, parent: tk.Misc, *, height: int = 12, font: Optional[tuple] = None) -> scrolledtext.ScrolledText:
        frame = tk.Frame(
            parent,
            bg=VoltTheme.CANVAS_SOFT,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightcolor=VoltTheme.PRIMARY_SOFT,
            highlightthickness=1,
        )
        frame.pack(fill=tk.BOTH, expand=True)
        txt = scrolledtext.ScrolledText(
            frame,
            height=height,
            wrap=tk.WORD,
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.CODE_TEXT,
            insertbackground=VoltTheme.PRIMARY,
            selectbackground="#1c4a3c",
            selectforeground=VoltTheme.INK_STRONG,
            relief=tk.FLAT,
            bd=0,
            font=font or self.f_mono,
            padx=14,
            pady=12,
        )
        txt.pack(fill=tk.BOTH, expand=True)
        return txt

    def _build_meta_tab(self, parent: tk.Misc) -> tk.Frame:
        page = tk.Frame(parent, bg=VoltTheme.CANVAS)

        # Card 1: Identity, Aliases & Dynamic Addon Persona Fields
        card_top = tk.Frame(
            page,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=20,
            pady=16,
        )
        card_top.pack(fill=tk.X, pady=(0, 14))

        tk.Label(
            card_top,
            text="I D E N T I T Y  &  A L I A S E S",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))

        self.var_id = tk.StringVar()
        self.var_name = tk.StringVar()
        self.var_aliases = tk.StringVar()
        self.var_desc = tk.StringVar()

        grid_fields = [
            (1, 0, "페르소나 ID", self.var_id, True, True),
            (1, 2, "표시 이름", self.var_name, False, False),
        ]
        for r, c, label, var, ro, is_mono in grid_fields:
            tk.Label(card_top, text=label, bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm).grid(
                row=r, column=c, sticky="w", pady=6, padx=(0 if c == 0 else 18, 10)
            )
            self._make_input_frame(card_top, var, readonly=ro, mono=is_mono).grid(row=r, column=c + 1, sticky="ew", pady=6)

        tk.Label(card_top, text="별칭 (쉼표 구분)", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm).grid(
            row=2, column=0, sticky="w", pady=6, padx=(0, 10)
        )
        self._make_input_frame(card_top, self.var_aliases).grid(row=2, column=1, columnspan=3, sticky="ew", pady=6)

        tk.Label(card_top, text="한 줄 설명", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm).grid(
            row=3, column=0, sticky="w", pady=6, padx=(0, 10)
        )
        self._make_input_frame(card_top, self.var_desc).grid(row=3, column=1, columnspan=3, sticky="ew", pady=6)

        next_row = 4
        for addon in self.addons.values():
            for spec in addon.persona_fields():
                var = tk.StringVar(value=spec.default)
                self.addon_field_specs.append((addon, spec))
                self.addon_field_vars[(addon.id, spec.key)] = var
                tk.Label(card_top, text=spec.label, bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm).grid(
                    row=next_row, column=0, sticky="w", pady=6, padx=(0, 10)
                )
                self._make_input_frame(card_top, var).grid(row=next_row, column=1, columnspan=3, sticky="ew", pady=6)
                next_row += 1

        card_top.columnconfigure(1, weight=1)
        card_top.columnconfigure(3, weight=1)

        # Card 1B: Persona Council Role, Exact Model & Reasoning Effort
        card_council = tk.Frame(
            page,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=20,
            pady=12,
        )
        card_council.pack(fill=tk.X, pady=(0, 12))

        council_hdr = tk.Frame(card_council, bg=VoltTheme.CANVAS)
        council_hdr.pack(fill=tk.X, pady=(0, 8))
        tk.Label(
            council_hdr,
            text="P E R S O N A   C O U N C I L",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(side=tk.LEFT)
        self.var_council_route_hint = tk.StringVar(value="엔진: run_workflow (네이티브 티어)")
        self.lbl_council_route = tk.Label(
            council_hdr,
            textvariable=self.var_council_route_hint,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.PRIMARY_SOFT,
            font=self.f_mono_sm,
        )
        self.lbl_council_route.pack(side=tk.RIGHT)

        self.var_specialty = tk.StringVar()
        self.var_council_model = tk.StringVar(value=DEFAULT_COUNCIL_MODEL)
        self.var_council_effort = tk.StringVar(value=DEFAULT_COUNCIL_EFFORT)

        spec_row = tk.Frame(card_council, bg=VoltTheme.CANVAS)
        spec_row.pack(fill=tk.X, pady=(0, 8))
        tk.Label(spec_row, text="담당 분야", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm, width=8, anchor="w").pack(
            side=tk.LEFT, padx=(0, 8)
        )
        self._make_input_frame(spec_row, self.var_specialty).pack(side=tk.LEFT, fill=tk.X, expand=True)

        model_row = tk.Frame(card_council, bg=VoltTheme.CANVAS)
        model_row.pack(fill=tk.X, pady=(0, 8))
        tk.Label(model_row, text="모델 지정", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm, width=8, anchor="w").pack(
            side=tk.LEFT, padx=(0, 8)
        )
        self._make_input_frame(model_row, self.var_council_model, mono=True).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8)
        )
        VoltButton(
            model_row,
            text="모델 목록 선택",
            command=self._open_council_model_picker,
            variant="outline",
            font=self.f_sm_bold,
            padx=12,
            pady=5,
        ).pack(side=tk.LEFT, padx=(0, 6))
        VoltButton(
            model_row,
            text="inherit",
            command=lambda: (self.var_council_model.set("inherit"), self.var_council_effort.set("auto")),
            variant="ghost",
            font=self.f_mono_sm,
            padx=8,
            pady=5,
        ).pack(side=tk.LEFT)

        effort_row = tk.Frame(card_council, bg=VoltTheme.CANVAS)
        effort_row.pack(fill=tk.X)
        tk.Label(effort_row, text="사고 수준", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm, width=8, anchor="w").pack(
            side=tk.LEFT, padx=(0, 8)
        )
        self.council_effort_selector = VoltSegmentedControl(
            effort_row,
            options=[(e, e) for e in VALID_COUNCIL_EFFORTS],
            variable=self.var_council_effort,
            font=self.f_mono_sm,
            bg=VoltTheme.CANVAS,
            padx=8,
            pady=4,
            gap=5,
        )
        self.council_effort_selector.pack(side=tk.LEFT)

        self.var_council_model.trace_add("write", lambda *_: self._on_council_model_changed())
        self.var_council_effort.trace_add("write", lambda *_: self._on_council_effort_changed())
        self._refresh_council_route_hint()

        # Card 1.5: Shared Council / Tea-Time Remote Preset Mirror (SSOT: personas/config.json -> council)
        card_preset = tk.Frame(
            page,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=20,
            pady=14,
        )
        card_preset.pack(fill=tk.X, pady=(0, 14))

        preset_head = tk.Frame(card_preset, bg=VoltTheme.CANVAS)
        preset_head.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            preset_head,
            text="C O U N C I L   P R E S E T   ( S T A G E   S Y N C )",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(side=tk.LEFT)
        self.lbl_council_preset_status = tk.Label(
            preset_head,
            text="",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.PRIMARY_SOFT,
            font=self.f_mono_sm,
        )
        self.lbl_council_preset_status.pack(side=tk.RIGHT)

        self.var_cp_enabled = tk.BooleanVar(value=False)
        self.var_cp_mode = tk.StringVar(value="council")
        self.var_cp_profile = tk.StringVar(value=DEFAULT_COUNCIL_PROFILE)
        self.var_cp_rounds = tk.StringVar(value="3")
        self.var_cp_casual_effort = tk.StringVar(value="auto")
        self.var_cp_max_speakers = tk.StringVar(value="3")

        cp_row1 = tk.Frame(card_preset, bg=VoltTheme.CANVAS)
        cp_row1.pack(fill=tk.X, pady=(0, 8))
        VoltToggle(
            cp_row1,
            label="원탁 활성",
            variable=self.var_cp_enabled,
            font=self.f_sm,
            bg=VoltTheme.CANVAS,
        ).pack(side=tk.LEFT, padx=(0, 16))
        tk.Label(cp_row1, text="모드", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        VoltSegmentedControl(
            cp_row1,
            options=[("council", "원탁"), ("casual", "티타임")],
            variable=self.var_cp_mode,
            font=self.f_sm_bold,
            bg=VoltTheme.CANVAS,
            padx=10,
            pady=4,
            gap=4,
        ).pack(side=tk.LEFT, padx=(0, 16))
        tk.Label(cp_row1, text="프로필", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        VoltSegmentedControl(
            cp_row1,
            options=[(p, "알파" if p == "alpha" else "베타") for p in VALID_COUNCIL_PROFILES],
            variable=self.var_cp_profile,
            font=self.f_sm_bold,
            bg=VoltTheme.CANVAS,
            padx=10,
            pady=4,
            gap=4,
        ).pack(side=tk.LEFT)

        cp_row2 = tk.Frame(card_preset, bg=VoltTheme.CANVAS)
        cp_row2.pack(fill=tk.X, pady=(0, 8))
        tk.Label(cp_row2, text="라운드", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm, width=8, anchor="w").pack(
            side=tk.LEFT, padx=(0, 8)
        )
        VoltSegmentedControl(
            cp_row2,
            options=[("1", "1R"), ("2", "2R"), ("3", "3R")],
            variable=self.var_cp_rounds,
            font=self.f_mono_sm,
            bg=VoltTheme.CANVAS,
            padx=8,
            pady=4,
            gap=4,
        ).pack(side=tk.LEFT, padx=(0, 16))
        tk.Label(cp_row2, text="티타임 사고", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        VoltSegmentedControl(
            cp_row2,
            options=[("auto", "자동"), ("low", "낮음"), ("medium", "보통"), ("high", "높음")],
            variable=self.var_cp_casual_effort,
            font=self.f_sm_bold,
            bg=VoltTheme.CANVAS,
            padx=8,
            pady=4,
            gap=4,
        ).pack(side=tk.LEFT)

        cp_row3 = tk.Frame(card_preset, bg=VoltTheme.CANVAS)
        cp_row3.pack(fill=tk.X)
        tk.Label(cp_row3, text="최대 발화", bg=VoltTheme.CANVAS, fg=VoltTheme.BODY, font=self.f_sm, width=8, anchor="w").pack(
            side=tk.LEFT, padx=(0, 8)
        )
        VoltSegmentedControl(
            cp_row3,
            options=[("1", "1명"), ("2", "2명"), ("3", "3명"), ("4", "4명")],
            variable=self.var_cp_max_speakers,
            font=self.f_sm_bold,
            bg=VoltTheme.CANVAS,
            padx=8,
            pady=4,
            gap=4,
        ).pack(side=tk.LEFT)
        VoltButton(
            cp_row3,
            text="프리셋 저장",
            command=self._save_council_preset,
            variant="primary",
            font=self.f_sm_bold,
            padx=12,
            pady=5,
        ).pack(side=tk.RIGHT, padx=(6, 0))
        VoltButton(
            cp_row3,
            text="새로고침",
            command=self._refresh_council_preset_card,
            variant="outline",
            font=self.f_sm_bold,
            padx=10,
            pady=5,
        ).pack(side=tk.RIGHT)
        self._refresh_council_preset_card()

        # Card 2: Dynamic Sync Addons
        card_sync = tk.Frame(
            page,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=20,
            pady=14,
        )
        card_sync.pack(fill=tk.X, pady=(0, 14))

        tk.Label(
            card_sync,
            text="S Y N C  A D D O N S",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(anchor="w", pady=(0, 10))

        self.var_target_loci = tk.BooleanVar(value=True)
        chk_row = tk.Frame(card_sync, bg=VoltTheme.CANVAS)
        chk_row.pack(fill=tk.X)
        VoltToggle(chk_row, label="Method of Loci DB (필수)", variable=self.var_target_loci, font=self.f_sm, locked=True).pack(
            side=tk.LEFT, padx=(0, 22)
        )
        for addon in self._opt_in_addons():
            tvar = tk.BooleanVar(value=True)
            self.addon_target_vars[addon.id] = tvar
            cell = tk.Frame(chk_row, bg=VoltTheme.CANVAS)
            cell.pack(side=tk.LEFT, padx=(0, 22))
            VoltToggle(cell, label=addon.display_name, variable=tvar, font=self.f_sm).pack(side=tk.LEFT)
            off_host = tk.Frame(cell, bg=VoltTheme.CANVAS)
            self._meta_opt_in_state_labels[addon.id] = off_host
        self._refresh_meta_opt_in_indicators()

        hs_addons = self._hotswap_addons()
        if hs_addons:
            names = ", ".join(a.display_name for a in hs_addons)
            tk.Label(
                chk_row,
                text=f"⚡ {names}는 좌측 [즉시 핫스왑]으로 단일 슬롯에 실시간 반영",
                bg=VoltTheme.CANVAS,
                fg=VoltTheme.MUTE,
                font=self.f_sm,
            ).pack(side=tk.LEFT)
        elif not self._opt_in_addons():
            tk.Label(
                chk_row,
                text="추가 외부 앱 애드온 없음 (addons/<id>/addon.py 배치 시 자동 감지)",
                bg=VoltTheme.CANVAS,
                fg=VoltTheme.MUTE,
                font=self.f_sm,
            ).pack(side=tk.LEFT)

        # Card 3: L0 Summary
        card_l0 = tk.Frame(
            page,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=20,
            pady=14,
        )
        card_l0.pack(fill=tk.BOTH, expand=True)

        l0_hdr = tk.Frame(card_l0, bg=VoltTheme.CANVAS)
        l0_hdr.pack(fill=tk.X, pady=(0, 8))
        tk.Label(
            l0_hdr,
            text="L 0  I D E N T I T Y  S U M M A R Y",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(side=tk.LEFT)
        self.l0_counter = tk.Label(
            l0_hdr,
            text="0 / 300 chars",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_mono_sm,
        )
        self.l0_counter.pack(side=tk.RIGHT)

        self.txt_l0 = self._make_code_editor(card_l0, height=4, font=self.f_body)
        self.txt_l0.bind("<KeyRelease>", self._update_counters)
        return page

    def _warm_model_catalog_async(self) -> None:
        self._catalog_warm_after_id = None
        if self._quitting:
            return
        disk = load_cached_model_catalog(
            self._model_catalog_cache_path,
            data_dir=self._model_catalog_data_dir,
        )
        if disk is not None:
            self._model_catalog_mem = disk

        def _bg() -> None:
            try:
                cat = discover_available_models(
                    force=False,
                    cache_path=self._model_catalog_cache_path,
                    data_dir=self._model_catalog_data_dir,
                )
                if cat.get("available"):
                    self._model_catalog_mem = cat
            except Exception:
                pass

        threading.Thread(target=_bg, daemon=True).start()

    def _refresh_council_preset_card(self) -> None:
        if not hasattr(self, "var_cp_enabled"):
            return
        prefs = self.store.get_council_prefs()
        self.var_cp_enabled.set(bool(prefs.get("enabled", False)))
        self.var_cp_mode.set(str(prefs.get("mode") or "council"))
        self.var_cp_profile.set(normalize_council_profile(prefs.get("profile"), strict=False))
        self.var_cp_rounds.set(str(int(prefs.get("rounds") or 3)))
        self.var_cp_casual_effort.set(str(prefs.get("casual_effort") or "auto"))
        self.var_cp_max_speakers.set(str(int(prefs.get("casual_max_speakers") or 3)))
        if hasattr(self, "lbl_council_preset_status"):
            prof_lbl = "베타" if self.var_cp_profile.get() == "beta" else "알파"
            mode_lbl = "티타임" if self.var_cp_mode.get() == "casual" else "원탁"
            on_lbl = "ON" if self.var_cp_enabled.get() else "OFF"
            self.lbl_council_preset_status.configure(text=f"{on_lbl} · {mode_lbl} · {self.var_cp_rounds.get()}R · {prof_lbl}")

    def _save_council_preset(self) -> None:
        try:
            saved = self.store.set_council_prefs(
                enabled=bool(self.var_cp_enabled.get()),
                mode=self.var_cp_mode.get(),
                rounds=int(self.var_cp_rounds.get()),
                casual_effort=self.var_cp_casual_effort.get(),
                casual_max_speakers=int(self.var_cp_max_speakers.get()),
                profile=self.var_cp_profile.get(),
            )
        except Exception as exc:
            self._volt_alert("원탁 프리셋 저장 오류", str(exc), eyebrow="E R R O R", tone="danger")
            return
        self._refresh_council_preset_card()
        prof_lbl = "베타" if saved.get("profile") == "beta" else "알파"
        self._set_status(
            f"COUNCIL — 프리셋 저장 완료 (mode={saved.get('mode')}, {saved.get('rounds')}R, profile={prof_lbl}, Stage 자동 동기화)"
        )

    def _on_council_model_changed(self) -> None:
        if self._syncing_council_fields:
            return
        self._refresh_council_route_hint()

    def _on_council_effort_changed(self) -> None:
        if self._syncing_council_fields:
            return
        raw_e = self.var_council_effort.get().strip().lower() or DEFAULT_COUNCIL_EFFORT
        raw_m = self.var_council_model.get().strip().lower()
        # Strip embedded effort suffix from model ID whenever an explicit effort button is chosen
        if raw_e != DEFAULT_COUNCIL_EFFORT and raw_m:
            base, embedded = split_model_effort_suffix(raw_m)
            if embedded and base != raw_m:
                self._syncing_council_fields = True
                try:
                    self.var_council_model.set(base)
                finally:
                    self._syncing_council_fields = False
        self._refresh_council_route_hint()

    def _refresh_council_route_hint(self) -> None:
        raw_m = self.var_council_model.get().strip().lower() or DEFAULT_COUNCIL_MODEL
        raw_e = self.var_council_effort.get().strip().lower() or DEFAULT_COUNCIL_EFFORT
        if is_council_tier(raw_m) and raw_e == DEFAULT_COUNCIL_EFFORT:
            self.var_council_route_hint.set(f"엔진: run_workflow (티어={raw_m})")
            if hasattr(self, "lbl_council_route"):
                self.lbl_council_route.configure(fg=VoltTheme.MUTE)
            return
        base, embedded = split_model_effort_suffix(raw_m)
        if embedded and raw_e == DEFAULT_COUNCIL_EFFORT:
            desc = f"{base} · 내장={embedded}"
        elif embedded and raw_e != DEFAULT_COUNCIL_EFFORT:
            desc = f"{base} · effort={raw_e}"
        elif raw_e != DEFAULT_COUNCIL_EFFORT:
            desc = f"{raw_m} · effort={raw_e}"
        else:
            desc = raw_m
        self.var_council_route_hint.set(f"엔진: TurnRunner 정밀 ({desc})")
        if hasattr(self, "lbl_council_route"):
            self.lbl_council_route.configure(fg=VoltTheme.PRIMARY_SOFT)

    def _open_council_model_picker(self) -> tk.Toplevel:
        win, body = self._create_volt_dialog("원탁 회의 모델 · 사고 수준 선택", 660, 560, accent=VoltTheme.PRIMARY)
        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()

        hdr = tk.Frame(body, bg=VoltTheme.CANVAS)
        hdr.pack(fill=tk.X)
        left_h = tk.Frame(hdr, bg=VoltTheme.CANVAS)
        left_h.pack(side=tk.LEFT)
        tk.Label(
            left_h,
            text="C O U N C I L   M O D E L   C A T A L O G",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.PRIMARY,
            font=self.f_eyebrow,
        ).pack(anchor="w")
        tk.Label(
            left_h,
            text="페르소나 원탁 모델 · 사고 수준 선택",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK_STRONG,
            font=self.f_section,
        ).pack(anchor="w", pady=(3, 0))

        status_var = tk.StringVar(value="목록 준비 중...")
        filter_var = tk.StringVar(value="all")
        state: Dict[str, Any] = {"data": None, "loading": False}

        list_wrap = tk.Frame(
            body,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
        )

        canvas = tk.Canvas(list_wrap, bg=VoltTheme.CANVAS, highlightthickness=0, bd=0)
        scroll = tk.Scrollbar(list_wrap, orient=tk.VERTICAL, command=canvas.yview)
        inner = tk.Frame(canvas, bg=VoltTheme.CANVAS, padx=10, pady=8)
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        win_item = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_item, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)

        def _on_wheel(ev: tk.Event) -> None:
            if not canvas.winfo_exists():
                return
            delta = -1 if int(getattr(ev, "delta", 0)) > 0 else 1
            canvas.yview_scroll(delta * 2, "units")

        win.bind("<MouseWheel>", _on_wheel)

        def _pick(model_id: str, effort: Optional[str] = None) -> None:
            base, embedded = split_model_effort_suffix(model_id)
            chosen_model = base if embedded else model_id
            chosen_effort = effort if effort is not None else (embedded or None)
            self._syncing_council_fields = True
            try:
                self.var_council_model.set(chosen_model)
                if chosen_effort is not None:
                    self.var_council_effort.set(chosen_effort)
            finally:
                self._syncing_council_fields = False
            self._refresh_council_route_hint()
            win.destroy()

        def _render_rows() -> None:
            if not win.winfo_exists() or not inner.winfo_exists():
                return
            for ch in inner.winfo_children():
                ch.destroy()
            cat = state.get("data") or {}
            flt = filter_var.get()
            cur_raw_m = self.var_council_model.get().strip().lower()
            cur_base_m, cur_emb_e = split_model_effort_suffix(cur_raw_m)
            cur_eff = self.var_council_effort.get().strip().lower() or DEFAULT_COUNCIL_EFFORT
            effective_eff = cur_eff if cur_eff != DEFAULT_COUNCIL_EFFORT else cur_emb_e

            def _add_section(title: str) -> None:
                tk.Label(
                    inner,
                    text=title,
                    bg=VoltTheme.CANVAS,
                    fg=VoltTheme.MUTE,
                    font=self.f_eyebrow,
                    anchor="w",
                ).pack(fill=tk.X, pady=(8, 4))

            if flt in ("all", "tier"):
                _add_section("NATIVE WORKFLOW TIERS (run_workflow 기본 · 즉시 실행)")
                tier_desc = {
                    "inherit": "현재 채팅 세션 모델 그대로 상속",
                    "pro": "고성능 추론 티어",
                    "flash": "빠른 병렬 토론용 경량 티어",
                    "flash_lite": "초경량 고속 티어",
                }
                for t in VALID_COUNCIL_TIERS:
                    active = cur_raw_m == t and cur_eff == DEFAULT_COUNCIL_EFFORT
                    bg = "#112922" if active else VoltTheme.CANVAS_SOFT
                    bd = VoltTheme.PRIMARY if active else VoltTheme.HAIRLINE
                    row = tk.Frame(
                        inner,
                        bg=bg,
                        highlightbackground=bd,
                        highlightthickness=1,
                        padx=12,
                        pady=7,
                        cursor="hand2",
                    )
                    row.pack(fill=tk.X, pady=(0, 5))
                    top = tk.Frame(row, bg=bg)
                    top.pack(fill=tk.X)
                    tk.Label(
                        top,
                        text=f"Tier · {t}",
                        bg=bg,
                        fg=VoltTheme.PRIMARY if active else VoltTheme.INK_STRONG,
                        font=self.f_body_bold,
                        anchor="w",
                    ).pack(side=tk.LEFT)
                    tk.Label(
                        top,
                        text=t,
                        bg=bg,
                        fg=VoltTheme.PRIMARY_SOFT if active else VoltTheme.MUTE,
                        font=self.f_mono_sm,
                        anchor="e",
                    ).pack(side=tk.RIGHT)
                    tk.Label(
                        row,
                        text=tier_desc.get(t, ""),
                        bg=bg,
                        fg=VoltTheme.BODY,
                        font=self.f_sm,
                        anchor="w",
                    ).pack(fill=tk.X, pady=(2, 0))

                    def _bind_tier(widget: tk.Misc, target_t: str = t) -> None:
                        widget.bind("<Button-1>", lambda _e: _pick(target_t, "auto"))
                        for c in widget.winfo_children():
                            _bind_tier(c, target_t)

                    _bind_tier(row)

            base_models = cat.get("base_models") or []
            filtered_bases = [
                bm for bm in base_models
                if flt == "all" or flt == str(bm.get("family") or "").lower()
            ]
            if flt != "tier":
                if filtered_bases:
                    _add_section("EXACT MODELS (모델 + 사고 수준 분리 조합 · 충돌 없음)")
                    for bm in filtered_bases:
                        bid = bm["id"]
                        efforts = list(bm.get("efforts") or [])
                        active_model = (cur_base_m == bid or cur_raw_m == bid)
                        bg = "#112922" if active_model else VoltTheme.CANVAS_SOFT
                        bd = VoltTheme.PRIMARY if active_model else VoltTheme.HAIRLINE
                        card = tk.Frame(
                            inner,
                            bg=bg,
                            highlightbackground=bd,
                            highlightthickness=1,
                            padx=12,
                            pady=8,
                            cursor="hand2",
                        )
                        card.pack(fill=tk.X, pady=(0, 6))

                        top = tk.Frame(card, bg=bg)
                        top.pack(fill=tk.X)
                        tk.Label(
                            top,
                            text=f"{bm['label']}  [{bm['family']}]",
                            bg=bg,
                            fg=VoltTheme.PRIMARY if active_model else VoltTheme.INK_STRONG,
                            font=self.f_body_bold,
                            anchor="w",
                        ).pack(side=tk.LEFT)
                        tk.Label(
                            top,
                            text=bid,
                            bg=bg,
                            fg=VoltTheme.PRIMARY_SOFT if active_model else VoltTheme.MUTE,
                            font=self.f_mono_sm,
                            anchor="e",
                        ).pack(side=tk.RIGHT)

                        default_eff_for_card = (
                            effective_eff if (efforts and effective_eff in efforts) else ("auto" if not efforts else None)
                        )

                        def _bind_card_head(widget: tk.Misc, target_b: str = bid, target_e: Optional[str] = default_eff_for_card) -> None:
                            widget.bind("<Button-1>", lambda _e: _pick(target_b, target_e))
                            for c in widget.winfo_children():
                                _bind_card_head(c, target_b, target_e)

                        _bind_card_head(top)
                        card.bind("<Button-1>", lambda _e, tb=bid, te=default_eff_for_card: _pick(tb, te))

                        if efforts:
                            pill_row = tk.Frame(card, bg=bg)
                            pill_row.pack(fill=tk.X, pady=(6, 0))
                            tk.Label(
                                pill_row,
                                text="사고 수준 원클릭:",
                                bg=bg,
                                fg=VoltTheme.MUTE,
                                font=self.f_sm,
                            ).pack(side=tk.LEFT, padx=(0, 8))
                            for eff in efforts:
                                eff_active = active_model and effective_eff == eff
                                p_bg = VoltTheme.PRIMARY if eff_active else VoltTheme.CANVAS
                                p_fg = VoltTheme.ON_PRIMARY if eff_active else VoltTheme.INK
                                p_bd = VoltTheme.PRIMARY if eff_active else VoltTheme.HAIRLINE_HOVER
                                pill = tk.Frame(
                                    pill_row,
                                    bg=p_bg,
                                    highlightbackground=p_bd,
                                    highlightthickness=1,
                                    padx=9,
                                    pady=2,
                                    cursor="hand2",
                                )
                                pill.pack(side=tk.LEFT, padx=(0, 6))
                                plbl = tk.Label(
                                    pill,
                                    text=eff,
                                    bg=p_bg,
                                    fg=p_fg,
                                    font=self.f_mono_sm,
                                    cursor="hand2",
                                )
                                plbl.pack()
                                for pw in (pill, plbl):
                                    pw.bind("<Button-1>", lambda _e, tb=bid, te=eff: _pick(tb, te))
                        else:
                            sub = tk.Label(
                                card,
                                text="고정형 모델 (클릭 시 모델 단독 지정 · 사고 수준 auto)",
                                bg=bg,
                                fg=VoltTheme.MUTE,
                                font=self.f_sm,
                                anchor="w",
                            )
                            sub.pack(fill=tk.X, pady=(3, 0))
                            sub.bind("<Button-1>", lambda _e, tb=bid: _pick(tb, "auto"))
                elif state.get("loading"):
                    _add_section("EXACT MODELS (TurnRunner 조회 중)")
                    loading_card = tk.Frame(
                        inner,
                        bg=VoltTheme.CANVAS_SOFT,
                        highlightbackground=VoltTheme.HAIRLINE,
                        highlightthickness=1,
                        padx=14,
                        pady=12,
                    )
                    loading_card.pack(fill=tk.X, pady=(0, 6))
                    tk.Label(
                        loading_card,
                        text="백그라운드에서 사용 가능한 정밀 모델 목록을 불러오는 중입니다...",
                        bg=VoltTheme.CANVAS_SOFT,
                        fg=VoltTheme.PRIMARY_SOFT,
                        font=self.f_sm,
                        anchor="w",
                    ).pack(fill=tk.X)

        def _fetch_async(*, force: bool = False) -> None:
            if state.get("loading"):
                return
            state["loading"] = True
            has_existing = bool((state.get("data") or {}).get("base_models"))
            if has_existing:
                status_var.set("캐시된 모델 표시 중 · 백그라운드에서 최신 목록 확인 중...")
            else:
                status_var.set("TurnRunner에서 정밀 모델 목록 조회 중... (창은 즉시 조작 가능)")
                _render_rows()

            def _worker() -> None:
                cat = discover_available_models(
                    force=force,
                    cache_path=self._model_catalog_cache_path,
                    data_dir=self._model_catalog_data_dir,
                )
                if cat.get("available"):
                    self._model_catalog_mem = cat

                def _apply() -> None:
                    state["loading"] = False
                    if not win.winfo_exists():
                        return
                    state["data"] = cat
                    runner_lbl = str(cat.get("runner_id") or "TurnRunner")
                    if cat.get("available"):
                        src_lbl = "캐시" if cat.get("source") == "disk_cache" else "실시간"
                        status_var.set(
                            f"{runner_lbl} 연결됨 ({src_lbl}) · 베이스 모델 {len(cat.get('base_models') or [])}종 (변형 {len(cat.get('exact_models') or [])}개)"
                        )
                    else:
                        reason = cat.get("error") or "TurnRunner 미감지"
                        status_var.set(f"오프라인 폴백 ({reason}) — 티어 선택 또는 모델 ID 직접 입력 가능")
                    _render_rows()

                self._schedule_ui(_apply)

            threading.Thread(target=_worker, daemon=True).start()

        VoltButton(
            hdr,
            text="새로고침",
            command=lambda: _fetch_async(force=True),
            variant="outline",
            font=self.f_sm_bold,
            padx=12,
            pady=5,
        ).pack(side=tk.RIGHT, anchor="n", pady=(4, 0))

        DashedDivider(body).pack(fill=tk.X, pady=(10, 10))

        flt_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        flt_row.pack(fill=tk.X, pady=(0, 8))
        VoltSegmentedControl(
            flt_row,
            options=[
                ("all", "전체"),
                ("tier", "티어"),
                ("gemini", "Gemini"),
                ("claude", "Claude"),
                ("orchestrator", "Orchestrator"),
            ],
            variable=filter_var,
            font=self.f_sm_bold,
            bg=VoltTheme.CANVAS,
            padx=9,
            pady=4,
            gap=5,
        ).pack(side=tk.LEFT)
        filter_var.trace_add("write", lambda *_: _render_rows())

        list_wrap.pack(fill=tk.BOTH, expand=True)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        tk.Label(
            body,
            textvariable=status_var,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_mono_sm,
            anchor="w",
        ).pack(fill=tk.X, pady=(8, 8))

        btn_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        btn_row.pack(fill=tk.X)
        VoltButton(btn_row, text="닫기", command=win.destroy, variant="outline", font=self.f_sm_bold, padx=16, pady=6).pack(
            side=tk.RIGHT
        )

        # Render cached catalog immediately (0ms UI blocking), then revalidate in background
        initial_cat = self._model_catalog_mem or load_cached_model_catalog(
            self._model_catalog_cache_path,
            data_dir=self._model_catalog_data_dir,
        )
        if initial_cat and initial_cat.get("base_models"):
            state["data"] = initial_cat
            status_var.set(
                f"캐시 로드됨 · 베이스 모델 {len(initial_cat.get('base_models') or [])}종 (변형 {len(initial_cat.get('exact_models') or [])}개)"
            )
            _render_rows()
        else:
            _render_rows()

        win.update_idletasks()
        win.focus_force()
        # Revalidate asynchronously only when memory cache isn't already fresh
        if self._model_catalog_mem is None:
            win.after(10, lambda: _fetch_async(force=False))
        return win

    def _build_prompt_tab(self, parent: tk.Misc) -> tk.Frame:
        page = tk.Frame(parent, bg=VoltTheme.CANVAS)

        hdr = tk.Frame(page, bg=VoltTheme.CANVAS)
        hdr.pack(fill=tk.X, pady=(0, 8))
        tk.Label(
            hdr,
            text="personas/<id>/prompt.md  —  모든 연동 앱이 공유하는 코어 페르소나 원본",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.BODY,
            font=self.f_sm,
        ).pack(side=tk.LEFT)

        VoltButton(
            hdr,
            text="버전 히스토리 · 복원",
            command=lambda: self._switch_tab("versions"),
            variant="outline",
            font=self.f_mono_sm,
            padx=10,
            pady=2,
        ).pack(side=tk.RIGHT, padx=(8, 0))

        self.lbl_prompt_lint = tk.Label(
            hdr,
            text="1a 린트 대기",
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.MUTE,
            font=self.f_mono_sm,
            padx=8,
            pady=2,
        )
        self.lbl_prompt_lint.pack(side=tk.RIGHT)

        self.txt_prompt = self._make_code_editor(page, height=20, font=self.f_body)
        self.txt_prompt.bind("<KeyRelease>", self._update_counters)
        return page

    def _build_versions_tab(self, parent: tk.Misc) -> tk.Frame:
        self.versions_tab = StudioVersionsTab(
            parent,
            personas_dir=self.store.personas_dir,
            theme=VoltTheme,
            button_cls=VoltButton,
            fonts={
                "sm": self.f_sm,
                "sm_bold": self.f_sm_bold,
                "mono": self.f_mono,
                "mono_sm": self.f_mono_sm,
                "body": self.f_body,
            },
            on_restored=self._on_version_restored,
            on_status=self._set_status,
            on_alert=self._volt_alert,
            on_confirm=self._volt_confirm,
            apply_dark_titlebar=_apply_win_dark_titlebar,
            center_over_parent=_center_over_parent,
        )
        return self.versions_tab.frame

    def _on_version_restored(self, persona_id: str) -> None:
        self.load_persona(persona_id)
        self._sync_external_baseline()

    def _copy_text_value(self, text: str, status_msg: str) -> None:
        if not text:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
            self._set_status(status_msg)
        except Exception as exc:
            self._volt_alert("클립보드 복사 실패", str(exc), eyebrow="E R R O R", tone="danger")

    def _open_local_folder(self, folder: str) -> None:
        target = Path(folder)
        if not target.is_dir():
            self._volt_alert("폴더 열기 실패", f"폴더를 찾을 수 없습니다: {target}", eyebrow="E R R O R", tone="danger")
            return
        try:
            if IS_WINDOWS and hasattr(os, "startfile"):
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                proc = subprocess.Popen(["open", str(target)])
                if proc.poll() not in (None, 0):
                    raise OSError(f"open exit code {proc.poll()}")
            else:
                proc = subprocess.Popen(["xdg-open", str(target)])
                if proc.poll() not in (None, 0):
                    raise OSError(f"xdg-open exit code {proc.poll()}")
            self._set_status(f"ADDON — 폴더 열기: {target}")
        except FileNotFoundError as exc:
            self._volt_alert("폴더 열기 실패", f"파일 탐색기 실행 도구를 찾을 수 없습니다: {exc}", eyebrow="E R R O R", tone="danger")
        except Exception as exc:
            self._volt_alert("폴더 열기 실패", str(exc), eyebrow="E R R O R", tone="danger")

    def _open_markdown_guide_modal(self, title: str, doc_path: str) -> Optional[tk.Toplevel]:
        path = Path(doc_path)
        if not path.is_file():
            self._volt_alert("가이드 열기 실패", f"문서를 찾을 수 없습니다: {path}", eyebrow="E R R O R", tone="danger")
            return None
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            self._volt_alert("가이드 읽기 실패", str(exc), eyebrow="E R R O R", tone="danger")
            return None

        win = tk.Toplevel(self.root)
        win.title(f"{title} — 설정 가이드")
        win.configure(bg=VoltTheme.CANVAS)
        win.resizable(True, True)
        win.minsize(640, 480)
        win.transient(self.root)
        _center_over_parent(win, self.root, 780, 620)
        _apply_win_dark_titlebar(win)

        tk.Frame(win, bg=VoltTheme.PRIMARY, height=2).pack(fill=tk.X)
        body = tk.Frame(win, bg=VoltTheme.CANVAS, padx=20, pady=16)
        body.pack(fill=tk.BOTH, expand=True)

        hdr = tk.Frame(body, bg=VoltTheme.CANVAS)
        hdr.pack(fill=tk.X, pady=(0, 10))
        tk.Label(hdr, text=f"{title}  —  {path.name}", bg=VoltTheme.CANVAS, fg=VoltTheme.INK_STRONG, font=self.f_section).pack(
            side=tk.LEFT
        )
        btn_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        btn_row.pack(side=tk.BOTTOM, fill=tk.X, pady=(12, 0))
        VoltButton(btn_row, text="닫기", command=win.destroy, variant="primary", font=self.f_sm_bold, padx=16, pady=6).pack(
            side=tk.RIGHT
        )
        VoltButton(
            btn_row,
            text="폴더 열기",
            command=lambda p=str(path.parent): self._open_local_folder(p),
            variant="outline",
            font=self.f_sm_bold,
            padx=12,
            pady=6,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        viewer = self._make_code_editor(body, height=22, font=self.f_mono_sm)
        viewer.insert("1.0", content)
        viewer.configure(state=tk.DISABLED)
        win.bind("<Escape>", lambda _e: win.destroy())
        win.focus_force()
        return win

    def _get_utility_status_cached(self, addon: AddonPlugin, *, force: bool = False) -> Optional[Dict[str, Any]]:
        if not force and addon.id in self._utility_status_cache:
            return self._utility_status_cache[addon.id]
        status = safe_utility_status(addon)
        self._utility_status_cache[addon.id] = status
        return status

    def _jump_to_utility_addons(self) -> None:
        canvas = getattr(self, "_addons_scroll_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return
        try:
            canvas.update_idletasks()
            bbox = canvas.bbox("all")
            if bbox is not None:
                canvas.configure(scrollregion=bbox)
            canvas.yview_moveto(1.0)
        except Exception:
            pass

    def _toggle_utility_checklist(self, addon_id: str) -> None:
        self._utility_checklist_open[addon_id] = not self._utility_checklist_open.get(addon_id, False)
        self._refresh_utility_addons(force=False)

    def _run_utility_init_config(self, addon: AddonPlugin) -> None:
        try:
            res = addon.init_utility_config() or {}
        except Exception as exc:
            self._volt_alert("예제 설정 생성 실패", str(exc), eyebrow="E R R O R", tone="danger")
            return
        if not res.get("ok"):
            self._volt_alert(
                "예제 설정 생성 실패",
                str(res.get("error") or "설정을 초기화할 수 없습니다."),
                eyebrow="E R R O R",
                tone="danger",
            )
            return
        self._set_status(f"ADDON — {res.get('message') or (addon.display_name + ' 설정 초기화 완료')}")
        self._refresh_utility_addons(force=True)

    def _refresh_meta_opt_in_indicators(self) -> None:
        for aid, host in getattr(self, "_meta_opt_in_state_labels", {}).items():
            if not host.winfo_exists():
                continue
            for ch in host.winfo_children():
                ch.destroy()
            if self.store.is_addon_enabled(aid):
                host.pack_forget()
            else:
                host.pack(side=tk.LEFT, padx=(6, 0))
                tag = tk.Label(
                    host,
                    text="전역 OFF · 03 탭에서 켜기",
                    bg=VoltTheme.CANVAS,
                    fg=VoltTheme.MUTE,
                    font=self.f_mono_sm,
                    cursor="hand2",
                )
                tag.bind("<Button-1>", lambda _e: self._switch_tab("addons"))
                tag.pack(side=tk.LEFT)

    def _refresh_addon_enabled_views(self, *, force_utility: bool = False) -> None:
        self._refresh_meta_opt_in_indicators()
        for aid in list(getattr(self, "_prompt_addon_hdr_widgets", {}).keys()):
            self._render_prompt_addon_header(aid)
        if getattr(self, "_utility_addons_host", None) is not None:
            self._refresh_utility_addons(force=force_utility)
        self._rebuild_sidebar_rows()

    def _set_addon_enabled_ui(self, addon: AddonPlugin, enabled: bool) -> None:
        # Idempotent guard avoids redundant writes/rerenders on rapid double-clicks.
        if self.store.is_addon_enabled(addon.id) == bool(enabled):
            if addon.id in self._prompt_addon_hdr_widgets:
                self._render_prompt_addon_header(addon.id)
            return
        self.store.set_addon_enabled(addon.id, enabled)
        self._sync_external_baseline()
        self._refresh_addon_enabled_views(force_utility=(enabled and not getattr(addon, "supports_prompt_addon", True)))
        state_lbl = "활성(ON)" if enabled else "비활성(OFF)"
        self._set_status(f"ADDON — {addon.display_name} {state_lbl} 전환 완료")

    def _render_prompt_addon_header(self, addon_id: str) -> None:
        entry = self._prompt_addon_hdr_widgets.get(addon_id)
        if not entry:
            return
        addon: AddonPlugin = entry["addon"]
        title_lbl: tk.Label = entry["title_lbl"]
        btn_host: tk.Frame = entry["btn_host"]
        switch: VoltSwitch = entry["switch"]
        banner: tk.Frame = entry["banner"]
        editor: Optional[scrolledtext.ScrolledText] = self.addon_editors.get(addon_id)

        if not title_lbl.winfo_exists():
            return
        enabled = self.store.is_addon_enabled(addon.id)
        hint = addon.addon_md_hint or f"{addon.display_name} 동기화 시 프롬프트 하단에 자동 합본"
        title_lbl.configure(
            text=f"addons/{addon.id}.md  —  {hint}",
            fg=VoltTheme.INK if enabled else VoltTheme.MUTE,
        )
        switch.set_state(enabled)

        for ch in btn_host.winfo_children():
            ch.destroy()
        if addon.default_prompt_addon.strip():
            insert_lbl = tk.Label(
                btn_host,
                text="+ 기본 규칙 삽입",
                bg=VoltTheme.CANVAS,
                fg=VoltTheme.PRIMARY_SOFT if enabled else VoltTheme.MUTE,
                font=self.f_sm_bold,
                cursor="hand2",
                padx=6,
                pady=2,
            )
            insert_lbl.bind("<Button-1>", lambda _e, a=addon: self._insert_default_addon(a))
            insert_lbl.bind(
                "<Enter>",
                lambda _e, lbl=insert_lbl: lbl.configure(fg=VoltTheme.PRIMARY if self.store.is_addon_enabled(addon.id) else VoltTheme.BODY),
            )
            insert_lbl.bind(
                "<Leave>",
                lambda _e, lbl=insert_lbl: lbl.configure(fg=VoltTheme.PRIMARY_SOFT if self.store.is_addon_enabled(addon.id) else VoltTheme.MUTE),
            )
            insert_lbl.pack(side=tk.LEFT, padx=(0, 8))

        # Non-destructive soft dim: keep tk.Text editable so load/save/snapshot never break.
        if editor is not None and editor.winfo_exists():
            if enabled:
                editor.configure(bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.CODE_TEXT)
                editor.master.configure(highlightbackground=VoltTheme.HAIRLINE)
                banner.pack_forget()
            else:
                editor.configure(bg=VoltTheme.EDITOR_DIM_BG, fg=VoltTheme.MUTE)
                editor.master.configure(highlightbackground=VoltTheme.HAIRLINE)
                if not banner.winfo_ismapped():
                    banner.pack(fill=tk.X, pady=(0, 4), before=editor.master)

    def _refresh_utility_addons(self, *, force: bool = True) -> None:
        host = getattr(self, "_utility_addons_host", None)
        jump_host = getattr(self, "_utility_jump_host", None)
        if host is None or not host.winfo_exists():
            return
        for ch in host.winfo_children():
            ch.destroy()
        if jump_host is not None and jump_host.winfo_exists():
            for ch in jump_host.winfo_children():
                ch.destroy()

        util_entries: List[Tuple[AddonPlugin, Dict[str, Any], bool]] = []
        for addon in self._utility_addons():
            enabled = self.store.is_addon_enabled(addon.id)
            info = self._get_utility_status_cached(addon, force=force)
            if info is not None:
                util_entries.append((addon, info, enabled))

        if not util_entries:
            if jump_host is not None and jump_host.winfo_exists():
                jump_host.pack_forget()
            util_wrap = getattr(self, "_addons_util_wrap", None)
            if util_wrap is not None and util_wrap.winfo_exists():
                util_wrap.pack_forget()
            return

        tone_map = {
            "connected": (VoltTheme.PRIMARY_SOFT, VoltTheme.PRIMARY, VoltTheme.PRIMARY),
            "refreshable": (VoltTheme.PRIMARY_SOFT, VoltTheme.HAIRLINE_HOVER, VoltTheme.PRIMARY_SOFT),
            "needs_auth": (VoltTheme.WARN, VoltTheme.WARN, VoltTheme.WARN),
            "not_configured": (VoltTheme.BODY, VoltTheme.HAIRLINE_HOVER, ""),
            "config_error": (VoltTheme.DANGER_TEXT, VoltTheme.DANGER_BORDER, ""),
            "error": (VoltTheme.DANGER_TEXT, VoltTheme.DANGER_BORDER, ""),
        }

        if jump_host is not None and jump_host.winfo_exists():
            jump_host.pack(fill=tk.X, pady=(0, 10))
            chip_bar = tk.Frame(
                jump_host,
                bg=VoltTheme.CANVAS_SOFT,
                highlightbackground=VoltTheme.HAIRLINE,
                highlightthickness=1,
                padx=12,
                pady=6,
            )
            chip_bar.pack(fill=tk.X)
            tk.Label(
                chip_bar,
                text="유틸리티 · MCP",
                bg=VoltTheme.CANVAS_SOFT,
                fg=VoltTheme.MUTE,
                font=self.f_mono_sm,
            ).pack(side=tk.LEFT, padx=(0, 10))
            for a, _info, en in util_entries:
                dot_c = tk.Canvas(chip_bar, width=8, height=8, bg=VoltTheme.CANVAS_SOFT, highlightthickness=0)
                if en:
                    dot_c.create_oval(1, 1, 7, 7, fill=VoltTheme.PRIMARY, outline="")
                else:
                    dot_c.create_oval(1, 1, 7, 7, fill="", outline=VoltTheme.MUTE, width=1)
                dot_c.pack(side=tk.LEFT, padx=(0, 4))
                tk.Label(
                    chip_bar,
                    text=f"{a.display_name} · {'ON' if en else 'OFF'}",
                    bg=VoltTheme.CANVAS_SOFT,
                    fg=VoltTheme.BODY if en else VoltTheme.MUTE,
                    font=self.f_mono_sm,
                ).pack(side=tk.LEFT, padx=(0, 12))
            VoltButton(
                chip_bar,
                text="아래 카드로 이동 ↓",
                command=self._jump_to_utility_addons,
                variant="ghost",
                font=self.f_mono_sm,
                padx=8,
                pady=2,
                canvas_bg=VoltTheme.CANVAS_SOFT,
            ).pack(side=tk.RIGHT)

        util_wrap = getattr(self, "_addons_util_wrap", None)
        if util_wrap is not None and util_wrap.winfo_exists() and not util_wrap.winfo_ismapped():
            util_wrap.pack(fill=tk.X, pady=(10, 0))

        hdr = tk.Frame(host, bg=VoltTheme.CANVAS)
        hdr.pack(fill=tk.X, pady=(0, 6))
        tk.Label(
            hdr,
            text="U T I L I T Y  ·  M C P   A D D O N S  (전역 · 페르소나 무관)",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(side=tk.LEFT)
        VoltButton(
            hdr,
            text="상태 새로고침",
            command=lambda: self._refresh_utility_addons(force=True),
            variant="ghost",
            font=self.f_mono_sm,
            padx=8,
            pady=2,
        ).pack(side=tk.RIGHT)

        for idx, (addon, info, enabled) in enumerate(util_entries):
            card_bg = VoltTheme.CANVAS_SOFT if enabled else VoltTheme.EDITOR_DIM_BG
            state_key = str(info.get("state") or "not_configured")
            fg_col, bd_col, dot_col = tone_map.get(state_key, tone_map["not_configured"])
            badge_txt = str(info.get("badge") or state_key)
            summary_txt = (
                str(info.get("summary") or addon.description or "독립 유틸리티 애드온")
                if enabled
                else "전역 OFF · sync/MCP 호출에서 제외됩니다."
            )
            warning_txt = str(info.get("warning") or "").strip() if enabled else ""
            checklist = list(info.get("checklist") or [])

            card = tk.Frame(
                host,
                bg=card_bg,
                highlightbackground=VoltTheme.HAIRLINE,
                highlightthickness=1,
                padx=14,
                pady=10,
            )
            card.pack(fill=tk.X, pady=(0, 8 if idx < len(util_entries) - 1 else 0))

            top = tk.Frame(card, bg=card_bg)
            top.pack(fill=tk.X)
            tag_label = addon.badge_label or addon.id.upper()
            VoltPill(
                top,
                text=tag_label,
                font=self.f_mono_sm,
                fg=VoltTheme.PRIMARY_SOFT if enabled else VoltTheme.MUTE,
                bg=card_bg,
                border=VoltTheme.HAIRLINE,
                canvas_bg=card_bg,
                padx=7,
                pady=1,
            ).pack(side=tk.LEFT, padx=(0, 8))
            tk.Label(
                top,
                text=addon.display_name,
                bg=card_bg,
                fg=VoltTheme.INK_STRONG if enabled else VoltTheme.MUTE,
                font=self.f_body_bold,
            ).pack(side=tk.LEFT)
            tk.Label(
                top,
                text="  · 전역 · 페르소나 무관",
                bg=card_bg,
                fg=VoltTheme.MUTE,
                font=self.f_mono_sm,
            ).pack(side=tk.LEFT)

            # Single right-aligned VoltSwitch (no redundant text caption, no OFF primary button).
            VoltSwitch(
                top,
                value=enabled,
                command=lambda val, a=addon: self._set_addon_enabled_ui(a, val),
                canvas_bg=card_bg,
            ).pack(side=tk.RIGHT, padx=(8, 0))
            if enabled:
                VoltPill(
                    top,
                    text=badge_txt,
                    font=self.f_mono_sm,
                    fg=fg_col,
                    bg=card_bg,
                    border=bd_col,
                    dot_color=dot_col,
                    canvas_bg=card_bg,
                    padx=8,
                    pady=2,
                ).pack(side=tk.RIGHT)

            tk.Label(
                card,
                text=summary_txt,
                bg=card_bg,
                fg=VoltTheme.BODY if enabled else VoltTheme.MUTE,
                font=self.f_sm,
                anchor="w",
                justify=tk.LEFT,
            ).pack(fill=tk.X, pady=(6, 0))
            if warning_txt:
                tk.Label(
                    card,
                    text=warning_txt,
                    bg=card_bg,
                    fg=VoltTheme.WARN,
                    font=self.f_mono_sm,
                    anchor="w",
                ).pack(fill=tk.X, pady=(2, 0))

            if checklist and self._utility_checklist_open.get(addon.id, False):
                steps_box = tk.Frame(
                    card,
                    bg=VoltTheme.CANVAS,
                    highlightbackground=VoltTheme.HAIRLINE,
                    highlightthickness=1,
                    padx=10,
                    pady=6,
                )
                steps_box.pack(fill=tk.X, pady=(6, 0))
                for step_txt in checklist:
                    tk.Label(
                        steps_box,
                        text=step_txt,
                        bg=VoltTheme.CANVAS,
                        fg=VoltTheme.BODY,
                        font=self.f_mono_sm,
                        anchor="w",
                        justify=tk.LEFT,
                    ).pack(fill=tk.X, pady=1)

            actions = tk.Frame(card, bg=card_bg)
            actions.pack(fill=tk.X, pady=(8, 0))
            doc_path = str(info.get("doc_path") or "").strip()
            folder_path = str(info.get("folder_path") or "").strip()
            setup_cmd = str(info.get("setup_command") or "").strip()
            mcp_snippet = str(info.get("mcp_snippet") or "").strip()

            if enabled and info.get("can_init_config"):
                VoltButton(
                    actions,
                    text=str(info.get("init_config_label") or "예제 설정 생성"),
                    command=lambda a=addon: self._run_utility_init_config(a),
                    variant="outline",
                    font=self.f_mono_sm,
                    padx=10,
                    pady=3,
                    canvas_bg=card_bg,
                ).pack(side=tk.LEFT, padx=(0, 6))
            if doc_path:
                VoltButton(
                    actions,
                    text="가이드 보기",
                    command=lambda a=addon, p=doc_path: self._open_markdown_guide_modal(a.display_name, p),
                    variant="outline" if enabled else "ghost",
                    font=self.f_mono_sm,
                    padx=10,
                    pady=3,
                    canvas_bg=card_bg,
                ).pack(side=tk.LEFT, padx=(0, 6))
            if enabled and mcp_snippet:
                VoltButton(
                    actions,
                    text="MCP JSON 복사",
                    command=lambda a=addon, s=mcp_snippet: self._copy_text_value(
                        s, f"ADDON — {a.display_name} MCP 설정 JSON 복사 완료"
                    ),
                    variant="outline",
                    font=self.f_mono_sm,
                    padx=10,
                    pady=3,
                    canvas_bg=card_bg,
                ).pack(side=tk.LEFT, padx=(0, 6))
            if enabled and setup_cmd:
                VoltButton(
                    actions,
                    text="로그인 명령 복사",
                    command=lambda a=addon, c=setup_cmd: self._copy_text_value(
                        c, f"ADDON — {a.display_name} 로그인 명령 복사 완료"
                    ),
                    variant="outline",
                    font=self.f_mono_sm,
                    padx=10,
                    pady=3,
                    canvas_bg=card_bg,
                ).pack(side=tk.LEFT, padx=(0, 6))
            if checklist:
                is_open = self._utility_checklist_open.get(addon.id, False)
                VoltButton(
                    actions,
                    text="설정 순서 접기 ▴" if is_open else "설정 순서 ▾",
                    command=lambda aid=addon.id: self._toggle_utility_checklist(aid),
                    variant="ghost",
                    font=self.f_mono_sm,
                    padx=8,
                    pady=3,
                    canvas_bg=card_bg,
                ).pack(side=tk.LEFT, padx=(0, 6))
            if folder_path:
                VoltButton(
                    actions,
                    text="폴더 열기",
                    command=lambda p=folder_path: self._open_local_folder(p),
                    variant="ghost",
                    font=self.f_mono_sm,
                    padx=8,
                    pady=3,
                    canvas_bg=card_bg,
                ).pack(side=tk.RIGHT)

        canvas = getattr(self, "_addons_scroll_canvas", None)
        if canvas is not None and canvas.winfo_exists():
            try:
                canvas.update_idletasks()
                bbox = canvas.bbox("all")
                if bbox is not None:
                    canvas.configure(scrollregion=bbox)
            except Exception:
                pass

    def _build_addons_tab(self, parent: tk.Misc) -> tk.Frame:
        page = tk.Frame(parent, bg=VoltTheme.CANVAS)
        addon_list = self._prompt_addons()
        util_list = self._utility_addons()

        if not addon_list and not util_list:
            empty = tk.Frame(
                page,
                bg=VoltTheme.CANVAS,
                highlightbackground=VoltTheme.HAIRLINE,
                highlightthickness=1,
                padx=24,
                pady=24,
            )
            empty.pack(fill=tk.X)
            tk.Label(
                empty,
                text="설치된 외부 앱 애드온이 없습니다.",
                bg=VoltTheme.CANVAS,
                fg=VoltTheme.INK,
                font=self.f_body_bold,
            ).pack(anchor="w")
            tk.Label(
                empty,
                text="addons/<app_id>/addon.py 플러그인을 추가하면 이 탭에 자동 표시됩니다.",
                bg=VoltTheme.CANVAS,
                fg=VoltTheme.MUTE,
                font=self.f_sm,
            ).pack(anchor="w", pady=(6, 0))
            return page

        # Scrollable container guarantees visibility across 100-200% DPI and compact windows.
        scroll_canvas = tk.Canvas(page, bg=VoltTheme.CANVAS, highlightthickness=0, bd=0)
        vbar = tk.Scrollbar(page, orient=tk.VERTICAL, command=scroll_canvas.yview)
        scroll_canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side=tk.RIGHT, fill=tk.Y)
        scroll_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._addons_scroll_canvas = scroll_canvas

        inner = tk.Frame(scroll_canvas, bg=VoltTheme.CANVAS)
        win_id = scroll_canvas.create_window((0, 0), window=inner, anchor="nw")

        def _sync_scrollregion(_e: Any = None) -> None:
            bbox = scroll_canvas.bbox("all")
            if bbox is not None:
                scroll_canvas.configure(scrollregion=bbox)

        def _sync_inner_width(event: Any) -> None:
            if event.width > 10:
                scroll_canvas.itemconfigure(win_id, width=event.width)

        def _on_wheel(event: Any) -> None:
            w = event.widget
            if isinstance(w, tk.Text):
                return
            delta = int(-1 * (event.delta / 120)) if getattr(event, "delta", 0) else 0
            if delta:
                scroll_canvas.yview_scroll(delta, "units")

        inner.bind("<Configure>", _sync_scrollregion)
        scroll_canvas.bind("<Configure>", _sync_inner_width)
        scroll_canvas.bind("<Enter>", lambda _e: scroll_canvas.bind_all("<MouseWheel>", _on_wheel))
        scroll_canvas.bind("<Leave>", lambda _e: scroll_canvas.unbind_all("<MouseWheel>"))

        # Top 1-line summary + jump chip for utility/MCP addons (hidden cleanly when none exist).
        jump_host = tk.Frame(inner, bg=VoltTheme.CANVAS)
        self._utility_jump_host = jump_host

        editor_height = 7 if len(addon_list) <= 2 else 5
        self._prompt_addon_hdr_widgets = {}
        for idx, addon in enumerate(addon_list):
            if idx > 0:
                DashedDivider(inner).pack(fill=tk.X, pady=(0, 10))

            hdr = tk.Frame(inner, bg=VoltTheme.CANVAS)
            hdr.pack(fill=tk.X, pady=(0, 6))
            switch = VoltSwitch(
                hdr,
                value=self.store.is_addon_enabled(addon.id),
                command=lambda val, a=addon: self._set_addon_enabled_ui(a, val),
                canvas_bg=VoltTheme.CANVAS,
            )
            switch.pack(side=tk.RIGHT, padx=(6, 15))
            btn_host = tk.Frame(hdr, bg=VoltTheme.CANVAS)
            btn_host.pack(side=tk.RIGHT)
            title_lbl = tk.Label(
                hdr,
                text="",
                bg=VoltTheme.CANVAS,
                fg=VoltTheme.INK,
                font=self.f_mono_bold,
                anchor="w",
            )
            title_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

            wrap = tk.Frame(inner, bg=VoltTheme.CANVAS)
            wrap.pack(fill=tk.X, pady=(0, 10 if idx < len(addon_list) - 1 else 0))
            banner = tk.Frame(
                wrap,
                bg=VoltTheme.EDITOR_DIM_BG,
                highlightbackground=VoltTheme.HAIRLINE,
                highlightthickness=1,
                padx=10,
                pady=4,
            )
            tk.Label(
                banner,
                text="전역 OFF · 편집은 저장되지만 sync/import/MCP에는 반영되지 않습니다.",
                bg=VoltTheme.EDITOR_DIM_BG,
                fg=VoltTheme.MUTE,
                font=self.f_mono_sm,
                anchor="w",
            ).pack(fill=tk.X)
            self.addon_editors[addon.id] = self._make_code_editor(wrap, height=editor_height, font=self.f_mono)
            self._prompt_addon_hdr_widgets[addon.id] = {
                "title_lbl": title_lbl,
                "btn_host": btn_host,
                "switch": switch,
                "banner": banner,
                "addon": addon,
            }
            self._render_prompt_addon_header(addon.id)

        self._utility_addons_host = None
        self._addons_util_wrap = None
        if util_list:
            util_wrap = tk.Frame(inner, bg=VoltTheme.CANVAS)
            if addon_list:
                DashedDivider(util_wrap).pack(fill=tk.X, pady=(0, 10))
            util_host = tk.Frame(util_wrap, bg=VoltTheme.CANVAS)
            util_host.pack(fill=tk.X)
            self._addons_util_wrap = util_wrap
            self._utility_addons_host = util_host
            self._refresh_utility_addons(force=False)

        return page

    def _build_visuals_tab(self, parent: tk.Misc) -> tk.Frame:
        page = tk.Frame(parent, bg=VoltTheme.CANVAS)

        # Card 1: Active Stage Visual Mode Summary (Core SSOT)
        card_mode = tk.Frame(
            page,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=18,
            pady=10,
        )
        card_mode.pack(fill=tk.X, pady=(0, 10))

        mode_hdr = tk.Frame(card_mode, bg=VoltTheme.CANVAS)
        mode_hdr.pack(fill=tk.X, pady=(0, 8))
        tk.Label(
            mode_hdr,
            text="S T A G E   V I S U A L   S S O T",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(side=tk.LEFT)
        self.visual_mode_pill = VoltPill(
            mode_hdr,
            text="MODE: -",
            font=self.f_mono_sm,
            fg=VoltTheme.PRIMARY_SOFT,
            bg=VoltTheme.CANVAS_SOFT,
            border=VoltTheme.HAIRLINE,
            canvas_bg=VoltTheme.CANVAS,
        )
        self.visual_mode_pill.pack(side=tk.RIGHT)

        mode_row = tk.Frame(card_mode, bg=VoltTheme.CANVAS)
        mode_row.pack(fill=tk.X)
        tk.Label(
            mode_row,
            textvariable=self.var_visual_summary,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.BODY,
            font=self.f_sm,
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        VoltButton(
            mode_row,
            text="페르소나 폴더 열기",
            command=lambda: self._open_persona_folder(""),
            variant="outline",
            font=self.f_sm_bold,
            padx=12,
            pady=5,
        ).pack(side=tk.RIGHT)

        mood_row = tk.Frame(card_mode, bg=VoltTheme.CANVAS)
        mood_row.pack(fill=tk.X, pady=(8, 0))
        tk.Label(
            mood_row,
            textvariable=self.var_live_mood,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.PRIMARY_SOFT,
            font=self.f_mono_sm,
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        VoltButton(
            mood_row,
            text="실시간 감정 초기화",
            command=self._clear_live_mood,
            variant="ghost",
            font=self.f_sm_bold,
            padx=10,
            pady=4,
        ).pack(side=tk.RIGHT)

        # Card 2: Live2D Cubism Model SSOT Link (`meta.json -> visuals.live2d_path`)
        card_l2d = tk.Frame(
            page,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=18,
            pady=11,
        )
        card_l2d.pack(fill=tk.X, pady=(0, 10))

        tk.Label(
            card_l2d,
            text="L I V E 2 D   C U B I S M   M O D E L   ( . m o d e l 3 . j s o n )",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(anchor="w", pady=(0, 6))
        tk.Label(
            card_l2d,
            text="Live2D 모델 경로는 personas/<id>/meta.json에 저장되며 Persona Stage가 이를 읽기 전용으로 렌더링합니다.",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_sm,
        ).pack(anchor="w", pady=(0, 10))

        l2d_inp_row = tk.Frame(card_l2d, bg=VoltTheme.CANVAS)
        l2d_inp_row.pack(fill=tk.X, pady=(0, 10))
        self._make_input_frame(l2d_inp_row, self.var_live2d_path, mono=True).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8)
        )
        VoltButton(
            l2d_inp_row,
            text="파일 찾기",
            command=self._pick_live2d_model,
            variant="outline",
            font=self.f_sm_bold,
            padx=12,
            pady=6,
        ).pack(side=tk.LEFT, padx=(0, 8))
        VoltButton(
            l2d_inp_row,
            text="연결 저장",
            command=self._save_live2d_link,
            variant="primary",
            font=self.f_sm_bold,
            padx=14,
            pady=6,
        ).pack(side=tk.LEFT)

        l2d_foot = tk.Frame(card_l2d, bg=VoltTheme.CANVAS)
        l2d_foot.pack(fill=tk.X)
        tk.Label(
            l2d_foot,
            textvariable=self.var_live2d_meta,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.BODY,
            font=self.f_mono_sm,
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        VoltButton(
            l2d_foot,
            text="연결 해제",
            command=self._clear_live2d_link,
            variant="danger",
            font=self.f_sm_bold,
            padx=12,
            pady=5,
        ).pack(side=tk.RIGHT)

        # Card 3: Built-in 2.5D Spring-Physics Puppet (`personas/<id>/puppet/`)
        card_pup = tk.Frame(
            page,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=18,
            pady=11,
        )
        card_pup.pack(fill=tk.X, pady=(0, 10))

        tk.Label(
            card_pup,
            text="2 . 5 D   L A Y E R E D   P U P P E T   ( p u p p e t / )",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(anchor="w", pady=(0, 6))
        tk.Label(
            card_pup,
            text="Live2D 모델이 없을 때 우선 표시되는 다중 표정·포즈 2.5D 퍼펫입니다. puppet_sources/에 표정·포즈를 추가한 뒤 재빌드할 수 있습니다.",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_sm,
            wraplength=760,
            justify=tk.LEFT,
        ).pack(anchor="w", pady=(0, 10))

        tk.Label(
            card_pup,
            textvariable=self.var_puppet_meta,
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.PRIMARY_SOFT,
            font=self.f_mono_sm,
            anchor="w",
            padx=12,
            pady=8,
        ).pack(fill=tk.X, pady=(0, 12))

        pup_btns = tk.Frame(card_pup, bg=VoltTheme.CANVAS)
        pup_btns.pack(fill=tk.X)
        VoltButton(
            pup_btns,
            text="원본 PNG로 퍼펫 빌드",
            command=self._build_puppet_from_png,
            variant="primary",
            font=self.f_sm_bold,
            padx=14,
            pady=6,
        ).pack(side=tk.LEFT, padx=(0, 8))
        VoltButton(
            pup_btns,
            text="소스 폴더 열기",
            command=lambda: self._open_persona_folder("puppet_sources"),
            variant="outline",
            font=self.f_sm_bold,
            padx=12,
            pady=6,
        ).pack(side=tk.LEFT, padx=(0, 8))
        VoltButton(
            pup_btns,
            text="퍼펫 폴더 열기",
            command=lambda: self._open_persona_folder("puppet"),
            variant="outline",
            font=self.f_sm_bold,
            padx=12,
            pady=6,
        ).pack(side=tk.LEFT)
        VoltButton(
            pup_btns,
            text="퍼펫 초기화",
            command=self._clear_persona_puppet,
            variant="danger",
            font=self.f_sm_bold,
            padx=12,
            pady=6,
        ).pack(side=tk.RIGHT)

        # Card 4: Mobile Remote Gateway (Fixed Loopback Port for Cloudflare Tunnel + PWA)
        card_rem = tk.Frame(
            page,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=18,
            pady=11,
        )
        card_rem.pack(fill=tk.X)

        tk.Label(
            card_rem,
            text="M O B I L E   R E M O T E   G A T E W A Y   ( L A N  /  V P N  /  T U N N E L )",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(anchor="w", pady=(0, 6))

        rem_top = tk.Frame(card_rem, bg=VoltTheme.CANVAS)
        rem_top.pack(fill=tk.X, pady=(0, 8))

        tk.Checkbutton(
            rem_top,
            text="게이트웨이 활성",
            variable=self.var_remote_enabled,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK,
            selectcolor=VoltTheme.CANVAS_SOFT,
            activebackground=VoltTheme.CANVAS,
            activeforeground=VoltTheme.INK_STRONG,
            font=self.f_sm_bold,
        ).pack(side=tk.LEFT, padx=(0, 10))

        tk.Label(rem_top, text="호스트", bg=VoltTheme.CANVAS, fg=VoltTheme.MUTE, font=self.f_sm).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        host_box = self._make_input_frame(rem_top, self.var_remote_host, mono=True)
        host_box.configure(width=126)
        host_box.pack(side=tk.LEFT, padx=(0, 10))

        tk.Label(rem_top, text="포트", bg=VoltTheme.CANVAS, fg=VoltTheme.MUTE, font=self.f_sm).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        port_box = self._make_input_frame(rem_top, self.var_remote_port, mono=True)
        port_box.configure(width=72)
        port_box.pack(side=tk.LEFT, padx=(0, 10))

        tk.Checkbutton(
            rem_top,
            text="원격 새 채팅 허용",
            variable=self.var_remote_allow_chat,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK,
            selectcolor=VoltTheme.CANVAS_SOFT,
            activebackground=VoltTheme.CANVAS,
            activeforeground=VoltTheme.INK_STRONG,
            font=self.f_sm,
        ).pack(side=tk.LEFT)

        rem_bot = tk.Frame(card_rem, bg=VoltTheme.CANVAS)
        rem_bot.pack(fill=tk.X)
        tk.Label(
            rem_bot,
            textvariable=self.var_remote_status,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.PRIMARY_SOFT,
            font=self.f_mono_sm,
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        VoltButton(
            rem_bot,
            text="설정 저장",
            command=self._save_remote_gateway_settings,
            variant="primary",
            font=self.f_sm_bold,
            padx=12,
            pady=5,
        ).pack(side=tk.RIGHT, padx=(6, 0))
        VoltButton(
            rem_bot,
            text="토큰 재발급",
            command=self._rotate_remote_token,
            variant="danger",
            font=self.f_sm_bold,
            padx=10,
            pady=5,
        ).pack(side=tk.RIGHT, padx=(6, 0))
        VoltButton(
            rem_bot,
            text="토큰 복사",
            command=self._copy_remote_token,
            variant="outline",
            font=self.f_sm_bold,
            padx=10,
            pady=5,
        ).pack(side=tk.RIGHT)

        return page

    def _open_persona_folder(self, sub: str = "") -> None:
        if not self.current_id:
            return
        target = self.store.persona_dir(self.current_id)
        if sub:
            target = target / sub
        target.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        except Exception as exc:
            self._volt_alert("폴더 열기 실패", str(exc), eyebrow="E R R O R", tone="danger")

    def _refresh_visuals_tab(self) -> None:
        if not self.current_id:
            self.var_live2d_path.set("")
            self.var_visual_summary.set("페르소나를 선택하십시오.")
            self.var_live2d_meta.set("연결된 Live2D 모델 없음")
            self.var_puppet_meta.set("2.5D 퍼펫 미생성")
            self.var_live_mood.set("LIVE MOOD: -")
            if self.visual_mode_pill is not None:
                self.visual_mode_pill.set_text("MODE: -")
            return

        vis = self.visuals.describe_visuals(self.current_id)
        mode = str(vis.get("mode") or "placeholder").upper()
        if self.visual_mode_pill is not None:
            self.visual_mode_pill.set_text(f"ACTIVE: {mode}")

        self.var_visual_summary.set(
            f"우선순위: Live2D → 2.5D 퍼펫 → 스테이지 → 아바타  |  현재 표시 모드: {mode}"
        )

        linked = self.visuals.get_linked_live2d_path(self.current_id)
        l2d = vis.get("live2d")
        self.var_live2d_path.set(linked or (l2d["model_path"] if l2d else ""))
        if l2d:
            exps = len(l2d.get("expressions") or [])
            mots = len(l2d.get("motion_groups") or [])
            self.var_live2d_meta.set(f"연결됨: {l2d['model_file']}  ·  표정 {exps}개 · 모션 {mots}그룹")
        elif linked:
            self.var_live2d_meta.set("경로가 등록되어 있으나 .model3.json/.moc3를 찾을 수 없습니다.")
        else:
            self.var_live2d_meta.set("연결된 Live2D 모델 없음 (personas/<id>/live2d/ 또는 외부 경로 지정 가능)")

        pup = vis.get("puppet")
        if pup:
            exps = len(pup.get("expressions") or [])
            poses = len(pup.get("poses") or [])
            parts = int(pup.get("parts_count") or 0)
            self.var_puppet_meta.set(
                f"v{pup.get('version', 1)} 퍼펫 활성  ·  {parts}파츠 · {exps}표정 · {poses}포즈  ({pup['manifest_path']})"
            )
        else:
            self.var_puppet_meta.set("2.5D 퍼펫 미생성 — 투명 RGBA 스탠딩 PNG를 선택해 자동 빌드할 수 있습니다.")

        lm = self.moods.get_mood(self.current_id)
        if lm.get("active"):
            pose_txt = f" · pose={lm['pose']}" if lm.get("pose") else ""
            src_txt = f" ({lm['source']})" if lm.get("source") else ""
            self.var_live_mood.set(f"LIVE MOOD: {lm['mood']}{pose_txt}{src_txt}")
        else:
            self.var_live_mood.set("LIVE MOOD: default (대기 · loci_mood로 실시간 연동)")

        self._refresh_remote_gateway_card()

    def _refresh_remote_gateway_card(self) -> None:
        summary = self.remote_gw.public_summary(include_token=False)
        self.var_remote_enabled.set(bool(summary["enabled"]))
        self.var_remote_allow_chat.set(bool(summary["allow_new_chat"]))
        self.var_remote_host.set(str(summary["host"]))
        self.var_remote_port.set(str(summary["port"]))
        self.var_remote_model.set(str(summary["default_model"]))
        if summary["enabled"]:
            tok_txt = summary["token_masked"] or "미생성"
            self.var_remote_status.set(
                f"ON  ·  {summary['host']}:{summary['port']}  ·  TOKEN {tok_txt}"
            )
        else:
            self.var_remote_status.set(
                f"OFF  ·  활성화 후 LAN/VPN 또는 터널로 {summary['local_url']} 연결"
            )

    def _save_remote_gateway_settings(self) -> None:
        raw_host = self.var_remote_host.get().strip()
        raw_port = self.var_remote_port.get().strip()
        try:
            port = int(raw_port)
            self.remote_gw.configure(
                enabled=bool(self.var_remote_enabled.get()),
                host=raw_host,
                port=port,
                allow_new_chat=bool(self.var_remote_allow_chat.get()),
            )
        except Exception as exc:
            self._volt_alert("원격 게이트웨이 설정 오류", str(exc), eyebrow="E R R O R", tone="danger")
            return
        self._refresh_remote_gateway_card()
        summary = self.remote_gw.public_summary(include_token=False)
        state_lbl = f"ON ({summary['host']}:{summary['port']})" if summary["enabled"] else "OFF"
        self._set_status(f"REMOTE — 원격 게이트웨이 {state_lbl} 저장 완료 (사이드카 자동 반영)")

    def _copy_remote_token(self) -> None:
        cfg = self.remote_gw.load()
        tok = cfg.get("token") or ""
        if not tok:
            self._volt_alert(
                "토큰 없음",
                "먼저 원격 게이트웨이를 활성화하고 [설정 저장]을 누르거나 [토큰 재발급]을 실행하십시오.",
                eyebrow="R E M O T E",
                tone="warn",
            )
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(tok)
        self._set_status("REMOTE — 원격 접속 토큰을 클립보드에 복사했습니다.")

    def _rotate_remote_token(self) -> None:
        if not self._volt_confirm(
            "원격 토큰 재발급",
            "새 256비트 원격 토큰을 발급하시겠습니까?\n기존 모바일 세션 쿠키는 즉시 모두 만료됩니다.",
            eyebrow="S E C U R I T Y",
            confirm_text="재발급",
            danger=True,
        ):
            return
        cfg = self.remote_gw.configure(rotate_token=True)
        self.root.clipboard_clear()
        self.root.clipboard_append(cfg["token"])
        self._refresh_remote_gateway_card()
        self._set_status("REMOTE — 새 토큰 발급 및 클립보드 복사 완료 (기존 세션 만료)")

    def _clear_live_mood(self) -> None:
        if not self.current_id:
            return
        self.moods.clear_mood(self.current_id)
        self._sync_external_baseline()
        self._refresh_visuals_tab()
        self._set_status(f"MOOD — {self.current_id} 실시간 감정 초기화 완료")

    def _pick_live2d_model(self) -> None:
        if not self.current_id:
            return
        picked = filedialog.askopenfilename(
            title=f"'{self.current_id}' Live2D 모델 (.model3.json) 선택",
            filetypes=[("Live2D Model", "*.model3.json"), ("JSON files", "*.json"), ("All files", "*.*")],
            parent=self.root,
        )
        if picked:
            self.var_live2d_path.set(picked)
            self._save_live2d_link()

    def _save_live2d_link(self) -> None:
        if not self.current_id:
            return
        raw = self.var_live2d_path.get().strip()
        try:
            res = self.visuals.set_live2d_path(self.current_id, raw)
            self._sync_external_baseline()
            self._refresh_visuals_tab()
            if res.get("linked"):
                self._set_status(f"LIVE2D — personas/{self.current_id}/meta.json에 모델 연결 저장 완료")
            else:
                self._set_status(f"LIVE2D — {self.current_id} Live2D 연결 해제 완료")
        except Exception as exc:
            self._volt_alert("Live2D 연결 오류", str(exc), eyebrow="E R R O R", tone="danger")

    def _clear_live2d_link(self) -> None:
        if not self.current_id:
            return
        try:
            self.visuals.clear_live2d(self.current_id)
            self._sync_external_baseline()
            self._refresh_visuals_tab()
            self._set_status(f"LIVE2D — {self.current_id} Live2D 모델 연결 해제 완료")
        except Exception as exc:
            self._volt_alert("Live2D 해제 오류", str(exc), eyebrow="E R R O R", tone="danger")

    def _build_puppet_from_png(self) -> None:
        if not self.current_id:
            return
        picked = filedialog.askopenfilename(
            title=f"'{self.current_id}' 2.5D 퍼펫 원본 스탠딩 PNG 선택",
            filetypes=[("PNG Images", "*.png"), ("Image files", "*.png;*.webp;*.jpg;*.jpeg"), ("All files", "*.*")],
            parent=self.root,
        )
        if not picked:
            return
        try:
            from loci.puppet import build_persona_puppet
        except ImportError as exc:
            self._volt_alert(
                "빌드 패키지 필요",
                f"2.5D 퍼펫 자동 빌드에는 Pillow와 numpy가 필요합니다.\n\npip install pillow numpy\n\n({exc})",
                eyebrow="R E Q U I R E M E N T",
                tone="warn",
            )
            return

        pid = self.current_id
        out_dir = self.visuals.puppet_dir(pid)
        src_pack = self.visuals.puppet_sources_dir(pid)
        try:
            self._set_status(f"PUPPET — '{pid}' 2.5D 퍼펫 파츠 빌드 중...")
            self.root.update_idletasks()
            manifest = build_persona_puppet(picked, out_dir, sources_dir=src_pack)
            self._sync_external_baseline()
            self._refresh_visuals_tab()
            parts_cnt = len(manifest.get("parts") or {})
            exps_cnt = len(manifest.get("expressions") or [])
            poses_cnt = len(manifest.get("poses") or [])
            self._set_status(f"PUPPET — '{pid}' 빌드 완료 ({parts_cnt}파츠 · {exps_cnt}표정 · {poses_cnt}포즈)")
            self._volt_alert(
                "2.5D 퍼펫 빌드 완료",
                f"personas/{pid}/puppet/에 2.5D 퍼펫을 생성했습니다.\n"
                f"• 파츠: {parts_cnt}개\n• 표정: {exps_cnt}종\n• 포즈: {poses_cnt}종",
                eyebrow="P U P P E T   B U I L T",
                tone="primary",
            )
        except Exception as exc:
            self._volt_alert("2.5D 퍼펫 빌드 실패", str(exc), eyebrow="E R R O R", tone="danger")

    def _clear_persona_puppet(self) -> None:
        if not self.current_id:
            return
        if not self.visuals.resolve_puppet_manifest(self.current_id):
            return
        if not self._volt_confirm(
            "2.5D 퍼펫 초기화",
            f"'{self.current_id}'의 생성된 2.5D 퍼펫(personas/{self.current_id}/puppet/)을 삭제하시겠습니까?\n"
            "원본 소스(puppet_sources/)는 유지됩니다.",
            eyebrow="P U P P E T",
            confirm_text="삭제",
            danger=True,
        ):
            return
        self.visuals.clear_puppet(self.current_id)
        self._sync_external_baseline()
        self._refresh_visuals_tab()
        self._set_status(f"PUPPET — {self.current_id} 2.5D 퍼펫 초기화 완료")

    def _switch_tab(self, key: str) -> None:
        self.active_tab = key
        for k, frame in self.tab_frames.items():
            if k == key:
                frame.pack(fill=tk.BOTH, expand=True)
            else:
                frame.pack_forget()
        for k, (lbl, bar) in self._tab_buttons.items():
            if k == key:
                lbl.configure(fg=VoltTheme.INK_STRONG)
                bar.configure(bg=VoltTheme.PRIMARY)
            else:
                lbl.configure(fg=VoltTheme.MUTE)
                bar.configure(bg=VoltTheme.CANVAS)
        if key == "versions" and hasattr(self, "versions_tab"):
            self.versions_tab.refresh(self.current_id)

    def _bind_shortcuts(self) -> None:
        self.root.bind("<Control-s>", lambda _e: self.save_current())
        self.root.bind("<Control-S>", lambda _e: self.save_current())
        self.root.bind("<Control-q>", lambda _e: self.quit_app())
        self.root.bind("<Control-Q>", lambda _e: self.quit_app())

    def _update_counters(self, _event=None) -> None:
        text = self.txt_prompt.get("1.0", tk.END).strip()
        lines = text.count("\n") + 1 if text else 0
        self.metrics_pill.set_text(f"{len(text):,} chars · {lines} lines")

        l0_len = len(self.txt_l0.get("1.0", tk.END).strip())
        self.l0_counter.configure(
            text=f"{l0_len} / 300 chars",
            fg=VoltTheme.PRIMARY_SOFT if l0_len <= 320 else VoltTheme.DANGER_TEXT,
        )
        if hasattr(self, "lbl_prompt_lint"):
            addon_texts = {
                aid: editor.get("1.0", tk.END).strip()
                for aid, editor in getattr(self, "addon_editors", {}).items()
            }
            puppet_path = (
                self.store.persona_dir(self.current_id) / "puppet" / "puppet.json"
                if self.current_id
                else None
            )
            badge = compute_prompt_lint_badge(
                text,
                addon_texts=addon_texts or None,
                puppet_json_path=puppet_path if (puppet_path and puppet_path.is_file()) else None,
            )
            fg_map = {
                "ok": VoltTheme.PRIMARY_SOFT,
                "info": VoltTheme.MUTE,
                "warn": VoltTheme.WARN,
                "err": VoltTheme.DANGER_TEXT,
            }
            self.lbl_prompt_lint.configure(
                text=badge["label"],
                fg=fg_map.get(badge["level"], VoltTheme.MUTE),
            )

    def _insert_default_addon(self, addon: AddonPlugin) -> None:
        editor = self.addon_editors.get(addon.id)
        if not editor:
            return
        editor.delete("1.0", tk.END)
        editor.insert("1.0", addon.default_prompt_addon.strip())
        self._set_status(f"{addon.display_name} 기본 규칙 템플릿을 삽입했습니다.")

    def _set_status(self, msg: str) -> None:
        self.status_var.set(msg)

    # =====================================================================
    # 4. Sidebar App-Shell Rows & Data Binding
    # =====================================================================
    def _update_header_pill(self) -> None:
        hs_addons = self._hotswap_addons()
        if hs_addons:
            first = hs_addons[0]
            label = first.hotswap_status_label(self.store, self.store.get_addon_config(first.id))
            if label:
                self.slot_pill.set_text(label)
                return
        default_id = self.store.load_config().get("default_persona") or "-"
        self.slot_pill.set_text(f"DEFAULT: {default_id}")

    def _rebuild_sidebar_rows(self) -> None:
        for child in self.rows_frame.winfo_children():
            child.destroy()

        cfg = self.store.load_config()
        default_id = cfg.get("default_persona")
        self._update_header_pill()

        items = self.store.list_all()
        self.persona_ids = [p["id"] for p in items]
        self.count_pill.set_text(str(len(items)))

        for p in items:
            pid = p["id"]
            is_active = pid == self.current_id
            is_default = pid == default_id
            row_bg = VoltTheme.CANVAS_SOFT if is_active else VoltTheme.CANVAS
            border = VoltTheme.HAIRLINE if is_active else VoltTheme.CANVAS

            row = tk.Frame(
                self.rows_frame,
                bg=row_bg,
                highlightbackground=border,
                highlightthickness=1,
                cursor="hand2",
            )
            row.pack(fill=tk.X, pady=(0, 4))

            indicator = tk.Frame(row, bg=VoltTheme.PRIMARY if is_active else row_bg, width=3)
            indicator.pack(side=tk.LEFT, fill=tk.Y)

            inner = tk.Frame(row, bg=row_bg, padx=10, pady=8)
            inner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            top_line = tk.Frame(inner, bg=row_bg)
            top_line.pack(fill=tk.X)
            tk.Label(
                top_line,
                text=p["display_name"],
                bg=row_bg,
                fg=VoltTheme.INK_STRONG if is_active else VoltTheme.INK,
                font=self.f_body_bold if is_active else self.f_body,
                anchor="w",
            ).pack(side=tk.LEFT)

            if is_default:
                tk.Label(
                    top_line,
                    text="DEFAULT",
                    bg=row_bg,
                    fg=VoltTheme.PRIMARY,
                    font=(self.f_mono[0], 8, "bold"),
                ).pack(side=tk.RIGHT)

            bot_line = tk.Frame(inner, bg=row_bg)
            bot_line.pack(fill=tk.X, pady=(2, 0))
            tk.Label(
                bot_line,
                text=pid,
                bg=row_bg,
                fg=VoltTheme.MUTE,
                font=self.f_mono_sm,
                anchor="w",
            ).pack(side=tk.LEFT)

            targets = set(p.get("targets") or [])
            tags: List[str] = []
            for addon in self.addons.values():
                if not self.store.is_addon_enabled(addon.id):
                    continue
                badge = addon.badge_label or addon.id.upper()
                if addon.opt_in_per_persona and addon.id in targets:
                    tags.append(badge)
                elif addon.supports_hotswap and is_default:
                    tags.append(badge)
            if tags:
                tk.Label(
                    bot_line,
                    text=" · ".join(tags),
                    bg=row_bg,
                    fg=VoltTheme.PRIMARY_SOFT if is_default else VoltTheme.MUTE,
                    font=(self.f_mono[0], 8, "normal"),
                ).pack(side=tk.RIGHT)

            def _bind_all(widget: tk.Misc, target_pid: str = pid) -> None:
                widget.bind("<Button-1>", lambda _e: self.select_persona(target_pid))
                for ch in widget.winfo_children():
                    _bind_all(ch, target_pid)

            _bind_all(row)

    def refresh_list(self, *, select_id: Optional[str] = None, select_first: bool = False) -> None:
        items = self.store.list_all()
        ids = [p["id"] for p in items]
        target_id = select_id or (ids[0] if (select_first and ids) else self.current_id)
        if target_id in ids:
            self.load_persona(target_id)
        else:
            self.current_id = None
            self.lbl_title.configure(text="페르소나 없음")
            self.scope_pill.set_text("scope: -")
            self._refresh_portrait(None, auto_play=False)
            self._refresh_visuals_tab()
            self._rebuild_sidebar_rows()

    def select_persona(self, persona_id: str) -> None:
        if persona_id != self.current_id:
            self.load_persona(persona_id)

    def load_persona(self, persona_id: str) -> None:
        record = self.store.get_persona(persona_id)
        if not record:
            return
        self.current_id = record["id"]
        self.lbl_title.configure(text=record["display_name"])
        self.scope_pill.set_text(f"persona:{record['id']}")

        self.var_id.set(record["id"])
        self.var_name.set(record["display_name"])
        self.var_aliases.set(", ".join(record.get("aliases") or []))
        self.var_desc.set(record.get("description") or "")
        self._syncing_council_fields = True
        try:
            self.var_specialty.set(record.get("specialty") or "")
            self.var_council_model.set(normalize_council_model(record.get("council_model"), strict=False))
            self.var_council_effort.set(normalize_council_effort(record.get("council_effort"), strict=False))
        finally:
            self._syncing_council_fields = False
        self._refresh_council_route_hint()
        self._refresh_council_preset_card()

        addon_meta = record.get("addon_meta") or {}
        for addon, spec in self.addon_field_specs:
            val = (addon_meta.get(addon.id) or {}).get(spec.key, spec.default)
            self.addon_field_vars[(addon.id, spec.key)].set(str(val or ""))

        targets = set(record.get("targets") or [])
        for aid, tvar in self.addon_target_vars.items():
            tvar.set(aid in targets)

        self.txt_l0.delete("1.0", tk.END)
        self.txt_l0.insert("1.0", record.get("l0_summary") or "")

        self.txt_prompt.delete("1.0", tk.END)
        self.txt_prompt.insert("1.0", record.get("prompt") or "")

        addons_prompts = record.get("addons") or {}
        for aid, editor in self.addon_editors.items():
            editor.delete("1.0", tk.END)
            editor.insert("1.0", addons_prompts.get(aid, ""))

        self._update_counters()
        self._rebuild_sidebar_rows()
        self._refresh_portrait(record, auto_play=True)
        self._refresh_visuals_tab()
        if hasattr(self, "versions_tab"):
            self.versions_tab.refresh(record["id"])
        self._loaded_editor_snapshot = self._capture_editor_snapshot()

    # =====================================================================
    # 5. Commands & Modals
    # =====================================================================
    def save_current(self, *, play_portrait: bool = True) -> bool:
        if not self.current_id:
            return False
        name = self.var_name.get().strip()
        if not name:
            self._volt_alert("입력 필요", "표시 이름을 입력해 주십시오.", eyebrow="V A L I D A T I O N", tone="warn")
            return False

        existing = self.store.get_persona(self.current_id) or {}
        aliases = [a.strip() for a in self.var_aliases.get().split(",") if a.strip()]

        # Preserve targets for addons that are currently not installed
        managed_opt_in = set(self.addon_target_vars.keys())
        preserved_targets = [
            t for t in (existing.get("targets") or []) if t != "loci_db" and t not in managed_opt_in
        ]
        targets = ["loci_db"] + preserved_targets
        for aid, tvar in self.addon_target_vars.items():
            if tvar.get() and aid not in targets:
                targets.append(aid)

        addon_meta_updates: Dict[str, Dict[str, Any]] = {}
        for addon, spec in self.addon_field_specs:
            val = self.addon_field_vars[(addon.id, spec.key)].get().strip()
            addon_meta_updates.setdefault(addon.id, {})[spec.key] = val

        addons_prompts = {
            aid: editor.get("1.0", tk.END).strip()
            for aid, editor in self.addon_editors.items()
        }

        try:
            clean_council_model = normalize_council_model(self.var_council_model.get(), strict=True)
            clean_council_effort = normalize_council_effort(self.var_council_effort.get(), strict=True)
        except ValueError as exc:
            self._volt_alert("원탁 모델 설정 오류", str(exc), eyebrow="V A L I D A T I O N", tone="warn")
            return False

        self.store.save_persona(
            persona_id=self.current_id,
            display_name=name,
            aliases=aliases,
            description=self.var_desc.get().strip(),
            l0_summary=self.txt_l0.get("1.0", tk.END).strip(),
            specialty=self.var_specialty.get().strip(),
            council_model=clean_council_model,
            council_effort=clean_council_effort,
            targets=targets,
            addon_meta=addon_meta_updates if addon_meta_updates else None,
            prompt=self.txt_prompt.get("1.0", tk.END).strip(),
            addons=addons_prompts if addons_prompts else None,
        )
        snap_res = record_studio_save_snapshot(
            self.store.personas_dir,
            self.current_id,
            reason="Persona Studio 편집 저장",
        )
        self.lbl_title.configure(text=name)
        self._rebuild_sidebar_rows()
        if hasattr(self, "versions_tab"):
            self.versions_tab.refresh(self.current_id, select_version_id=snap_res.get("version_id"))
        self._loaded_editor_snapshot = self._capture_editor_snapshot()
        self._sync_external_baseline()
        ver_note = ""
        if snap_res.get("ok") and snap_res.get("version_id"):
            vid = snap_res["version_id"]
            ver_note = f" · 스냅샷 {vid}" + (" (변경 없음)" if snap_res.get("deduplicated") else " 생성")
        self._set_status(f"SAVED — personas/{self.current_id}/ 저장 완료{ver_note}")
        if play_portrait:
            self._play_portrait(restart=True)
        return True

    def create_new_persona(self) -> None:
        raw = self._volt_ask_text(
            "새 페르소나 추가",
            "영문 소문자 ID 또는 이름을 입력하십시오 (예: aria, nova):",
            eyebrow="N E W  P E R S O N A",
            confirm_text="생성",
        )
        if not raw or not raw.strip():
            return
        pid = slugify_persona_id(raw)
        if self.store.get_persona(pid):
            self._volt_alert("이미 존재하는 페르소나", f"'{pid}' 페르소나가 이미 존재합니다.", eyebrow="D U P L I C A T E", tone="warn")
            self.load_persona(pid)
            return
        default_targets = ["loci_db"] + [a.id for a in self._opt_in_addons()]
        self.store.save_persona(
            persona_id=pid,
            display_name=raw.strip(),
            aliases=[pid, raw.strip()],
            description=f"{raw.strip()} 페르소나",
            l0_summary="",
            targets=default_targets,
            prompt=f"# Role: {raw.strip()}\n\n",
        )
        self.load_persona(pid)
        self._set_status(f"CREATED — persona:{pid} 생성 완료")

    def set_current_as_default(self) -> None:
        if not self.current_id:
            return
        if self._hotswap_addons():
            try:
                self.engine.switch_persona(self.current_id)
            except Exception as exc:
                self._volt_alert("전환 오류", str(exc), eyebrow="E R R O R", tone="danger")
                return
        else:
            self.store.set_default_persona(self.current_id)
        self._sync_external_baseline()
        self._rebuild_sidebar_rows()
        self._update_tray_tooltip()
        self._set_status(f"DEFAULT — 기본 페르소나가 '{self.current_id}'(으)로 변경되었습니다.")

    def _format_sync_lines(self, results: List[Dict[str, Any]]) -> List[str]:
        lines: List[str] = []
        for item in results:
            t = item.get("target", "unknown")
            if item.get("skipped"):
                lines.append(f"• {t}: 건너뜀 ({item.get('reason')})")
            elif t == "loci_db":
                lines.append(f"• loci_db: 레지스트리 {item.get('registry_count', 0)}개 · L0 {len(item.get('identities_updated') or [])}개 갱신")
            elif "exported_keys" in item:
                lines.append(f"• {t}: {len(item['exported_keys'])}개 내보내기 완료")
            elif "exposed_keys" in item:
                names = ", ".join(str(k) for k in item["exposed_keys"]) or "없음"
                lines.append(f"• {t}: {len(item['exposed_keys'])}개 실시간 직독 연동 중 ({names})")
            elif "synced" in item:
                names = ", ".join(
                    str(x.get("plugin") or x.get("id") or "") if isinstance(x, dict) else str(x)
                    for x in item["synced"]
                ) or "없음"
                extras: List[str] = []
                if item.get("mcp_bundled"):
                    extras.append("MCP")
                if item.get("hooks_bundled"):
                    extras.append("전환 훅")
                if item.get("skills_bundled"):
                    extras.append("원탁 스킬")
                if item.get("module_bundled"):
                    extras.append("모듈")
                if item.get("plugin_bundled"):
                    extras.append("플러그인")
                extra_suffix = f" · {'+'.join(extras)} 번들링 포함" if extras else ""
                unit_label = "슬롯 동기화" if item.get("mode") == "single_slot" else "동기화"
                lines.append(f"• {t}: {len(item['synced'])}개 {unit_label} ({names}{extra_suffix})")
            elif not item.get("ok"):
                lines.append(f"• {t}: 실패 ({item.get('error')})")
            else:
                lines.append(f"• {t}: 동기화 완료")
        return lines

    def hotswap_current_persona(self) -> None:
        if not self.current_id:
            return
        # Save ONLY when the user actually edited fields in Studio; never overwrite newer external files!
        if self._has_unsaved_edits():
            if not self.save_current(play_portrait=False):
                return
        try:
            sw = self.engine.switch_persona(self.current_id)
            if not self._has_unsaved_edits():
                self.load_persona(self.current_id)
            self._sync_external_baseline()
            self._rebuild_sidebar_rows()
            self._update_tray_tooltip()
            lines = self._format_sync_lines(sw["sync"]["results"])
            self._set_status(f"HOTSWAPPED — '{self.current_id}'로 전환 및 전체 애드온 동기화 완료")
            self._play_portrait(restart=True)
            self._volt_alert(
                "핫스왑 완료",
                f"활성 페르소나가 '{self.current_id}'(으)로 즉시 전환되었습니다.\n\n" + "\n".join(lines),
                eyebrow="H O T S W A P  L I V E",
                tone="primary",
            )
        except Exception as exc:
            self._volt_alert("핫스왑 오류", str(exc), eyebrow="E R R O R", tone="danger")

    def delete_current(self) -> None:
        if not self.current_id:
            return
        if not self._volt_confirm(
            "페르소나 삭제",
            f"'{self.current_id}' 페르소나 정의를 SSOT에서 삭제하시겠습니까?\n"
            "palace.db에 저장된 과거 기억 서랍은 삭제되지 않고 유지됩니다.",
            eyebrow="D A N G E R  Z O N E",
            confirm_text="삭제",
            danger=True,
        ):
            return
        pid = self.current_id
        self.store.delete_persona(pid)
        self.current_id = None
        self.refresh_list(select_first=True)
        self._set_status(f"DELETED — {pid} 제거 완료")

    def _trigger_import(self) -> None:
        importable = self._importable_addons()
        if not importable:
            return
        if len(importable) == 1:
            self.import_from_addon(importable[0])
            return

        win, body = self._create_volt_dialog("가져올 애드온 선택", 390, max(200, 124 + len(importable) * 44), accent=VoltTheme.PRIMARY)
        tk.Label(body, text="I M P O R T  S O U R C E", bg=VoltTheme.CANVAS, fg=VoltTheme.MUTE, font=self.f_eyebrow).pack(
            anchor="w", pady=(0, 12)
        )
        for addon in importable:
            VoltButton(
                body,
                text=f"{addon.display_name}에서 가져오기",
                command=lambda a=addon: (win.destroy(), self.import_from_addon(a)),
                variant="outline",
                font=self.f_sm_bold,
                padx=12,
                pady=7,
            ).pack(fill=tk.X, pady=(0, 8))
        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()

    def import_from_addon(self, addon: AddonPlugin) -> None:
        addon_cfg = self.store.get_addon_config(addon.id)
        file_field = next((f for f in addon.config_fields() if f.kind in ("file", "dir")), None)
        src_override: Optional[str] = None
        if file_field is not None:
            cur_val = str(addon_cfg.get(file_field.key) or "").strip()
            if not cur_val or not Path(cur_val).exists():
                if file_field.kind == "dir":
                    picked = filedialog.askdirectory(title=f"{addon.display_name} 폴더 선택", parent=self.root)
                else:
                    picked = filedialog.askopenfilename(
                        title=f"{addon.display_name} 소스 파일 선택",
                        filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
                        parent=self.root,
                    )
                if not picked:
                    return
                src_override = picked
                addon_cfg[file_field.key] = picked
                self.store.set_addon_config(addon.id, addon_cfg)
        try:
            res = self.engine.import_from_addon(
                addon.id,
                source_override=src_override,
                overwrite_existing_prompts=True,
            )
            self.refresh_list(select_id=self.current_id, select_first=not self.current_id)
            count = res.get("imported_count", 0)
            self._set_status(f"IMPORTED — {addon.display_name}에서 {count}개 페르소나 가져오기 완료")
            self._volt_alert(
                "가져오기 완료",
                f"{addon.display_name}에서 {count}개의 페르소나를 SSOT로 가져왔습니다.",
                eyebrow="I M P O R T  C O M P L E T E",
                tone="primary",
            )
        except Exception as exc:
            self._volt_alert("가져오기 실패", str(exc), eyebrow="E R R O R", tone="danger")

    def sync_all_apps(self) -> None:
        if self.current_id and not self.save_current(play_portrait=False):
            return
        try:
            res = self.engine.sync_all()
            lines = self._format_sync_lines(res["results"])
            self._set_status("SYNCED — 전체 앱 동기화 완료")
            self._play_portrait(restart=True)
            self._volt_alert("동기화 완료", "\n".join(lines), eyebrow="S Y N C  C O M P L E T E", tone="primary")
        except Exception as exc:
            self._volt_alert("동기화 오류", str(exc), eyebrow="E R R O R", tone="danger")

    def _open_preview_modal(self) -> None:
        if not self.current_id:
            return
        self.save_current(play_portrait=False)
        win = tk.Toplevel(self.root)
        win.title(f"합성 프롬프트 미리보기 — {self.current_id}")
        win.configure(bg=VoltTheme.CANVAS)
        win.transient(self.root)
        _center_over_parent(win, self.root, 820, 640)
        _apply_win_dark_titlebar(win)

        tk.Frame(win, bg=VoltTheme.PRIMARY, height=2).pack(fill=tk.X)
        hdr = tk.Frame(win, bg=VoltTheme.CANVAS, padx=20, pady=14)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="C O M P O S E D  P R E V I E W", bg=VoltTheme.CANVAS, fg=VoltTheme.MUTE, font=self.f_eyebrow).pack(
            side=tk.LEFT
        )
        mode_bar = tk.Frame(hdr, bg=VoltTheme.CANVAS)
        mode_bar.pack(side=tk.RIGHT)

        tk.Frame(win, bg=VoltTheme.HAIRLINE, height=1).pack(fill=tk.X)
        body = tk.Frame(win, bg=VoltTheme.CANVAS, padx=20, pady=16)
        body.pack(fill=tk.BOTH, expand=True)
        viewer = self._make_code_editor(body, height=24, font=self.f_mono)

        def show_target(aid: Optional[str]) -> None:
            viewer.configure(state=tk.NORMAL)
            viewer.delete("1.0", tk.END)
            if aid:
                preview_text = self.engine.compose_for_addon(self.current_id or "", aid)
            else:
                preview_text = self.store.compose_prompt(self.current_id or "", None)
            viewer.insert("1.0", preview_text)
            viewer.configure(state=tk.DISABLED)

        addon_list = self._prompt_addons()
        for addon in addon_list:
            VoltButton(
                mode_bar,
                text=addon.display_name,
                command=lambda aid=addon.id: show_target(aid),
                variant="outline",
                font=self.f_sm_bold,
                padx=10,
                pady=5,
            ).pack(side=tk.LEFT, padx=(0, 8))

        VoltButton(
            mode_bar,
            text="Core (prompt.md)",
            command=lambda: show_target(None),
            variant="outline",
            font=self.f_sm_bold,
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT)

        show_target(addon_list[0].id if addon_list else None)
        win.bind("<Escape>", lambda _e: win.destroy())

    def _open_targets_modal(self) -> None:
        cfg = self.store.load_config()
        addons_cfg = cfg.setdefault("addons", {})

        fields_to_render: List[Tuple[AddonPlugin, FieldSpec]] = []
        for addon in self.addons.values():
            for spec in addon.config_fields():
                fields_to_render.append((addon, spec))

        win_h = min(680, max(250, 160 + len(fields_to_render) * 76))
        win, body = self._create_volt_dialog("애드온 경로 및 엔드포인트 설정", 720, win_h, accent=VoltTheme.PRIMARY)
        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()

        tk.Label(body, text="A D D O N  E N D P O I N T S", bg=VoltTheme.CANVAS, fg=VoltTheme.MUTE, font=self.f_eyebrow).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 14)
        )

        field_vars: Dict[Tuple[str, str], Tuple[tk.StringVar, FieldSpec]] = {}
        row_idx = 1

        if not fields_to_render:
            tk.Label(
                body,
                text="설정이 필요한 애드온이 없습니다. addons/<id>/addon.py를 추가하면 여기에 자동 표시됩니다.",
                bg=VoltTheme.CANVAS,
                fg=VoltTheme.BODY,
                font=self.f_sm,
            ).grid(row=1, column=0, columnspan=2, sticky="w", pady=10)
            row_idx = 2
        else:
            for addon, spec in fields_to_render:
                cur_map = addons_cfg.get(addon.id) or {}
                en_flag = self.store.is_addon_enabled(addon.id)
                var = tk.StringVar(value=str(cur_map.get(spec.key, spec.default) or ""))
                field_vars[(addon.id, spec.key)] = (var, spec)

                lbl_row = tk.Frame(body, bg=VoltTheme.CANVAS)
                lbl_row.grid(row=row_idx, column=0, columnspan=2, sticky="ew", pady=(10 if row_idx > 1 else 0, 4))
                tk.Label(
                    lbl_row,
                    text=f"[{addon.display_name}]  {spec.label}",
                    bg=VoltTheme.CANVAS,
                    fg=VoltTheme.BODY if en_flag else VoltTheme.MUTE,
                    font=self.f_sm,
                ).pack(side=tk.LEFT)
                VoltPill(
                    lbl_row,
                    text="ON" if en_flag else "OFF",
                    font=self.f_mono_sm,
                    fg=VoltTheme.PRIMARY_SOFT if en_flag else VoltTheme.MUTE,
                    border=VoltTheme.HAIRLINE,
                    dot_color=VoltTheme.PRIMARY if en_flag else "",
                    canvas_bg=VoltTheme.CANVAS,
                    padx=6,
                    pady=0,
                ).pack(side=tk.RIGHT)
                row_idx += 1

                if spec.kind in ("file", "dir"):
                    self._make_input_frame(body, var, mono=True).grid(row=row_idx, column=0, sticky="ew", padx=(0, 10))
                    if spec.kind == "dir":
                        cmd = lambda v=var: v.set(filedialog.askdirectory(parent=win) or v.get())
                    else:
                        cmd = lambda v=var: v.set(
                            filedialog.askopenfilename(filetypes=[("JSON", "*.json"), ("All", "*.*")], parent=win)
                            or v.get()
                        )
                    VoltButton(body, text="찾기", command=cmd, variant="outline", font=self.f_sm_bold, padx=12, pady=6).grid(
                        row=row_idx, column=1
                    )
                else:
                    self._make_input_frame(body, var, mono=True).grid(row=row_idx, column=0, columnspan=2, sticky="ew")
                row_idx += 1

        def save_paths() -> None:
            # Read-modify-write only edited endpoint keys so concurrent `enabled` toggles are never clobbered.
            updates: Dict[str, Dict[str, Any]] = {}
            for (aid, fkey), (var, spec) in field_vars.items():
                raw_val = var.get().strip()
                val = raw_val if spec.kind in ("file", "dir") else (raw_val or spec.default)
                updates.setdefault(aid, {})[fkey] = val
            if updates:
                self.store.update_addon_configs(updates)
            self._sync_external_baseline()
            self._refresh_addon_enabled_views(force_utility=False)
            self._set_status("UPDATED — 애드온 엔드포인트 설정 저장 완료")
            win.destroy()

        util_addons = self._utility_addons()
        if util_addons:
            util_bits = [f"{a.display_name} · {'ON' if self.store.is_addon_enabled(a.id) else 'OFF'}" for a in util_addons]
            util_row = tk.Frame(body, bg=VoltTheme.CANVAS)
            util_row.grid(row=row_idx, column=0, columnspan=2, sticky="ew", pady=(14, 0))
            tk.Label(
                util_row,
                text="유틸리티 · MCP: " + "  /  ".join(util_bits),
                bg=VoltTheme.CANVAS,
                fg=VoltTheme.MUTE,
                font=self.f_mono_sm,
                anchor="w",
            ).pack(side=tk.LEFT, fill=tk.X, expand=True)
            VoltButton(
                util_row,
                text="03 애드온 열기",
                command=lambda: (win.destroy(), self._switch_tab("addons")),
                variant="ghost",
                font=self.f_mono_sm,
                padx=8,
                pady=2,
            ).pack(side=tk.RIGHT)
            row_idx += 1

        btn_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        btn_row.grid(row=row_idx, column=0, columnspan=2, sticky="e", pady=(20, 0))
        VoltButton(btn_row, text="취소", command=win.destroy, variant="outline", font=self.f_sm_bold, padx=14, pady=6).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        VoltButton(btn_row, text="저장", command=save_paths, variant="primary", font=self.f_sm_bold, padx=18, pady=6).pack(
            side=tk.LEFT
        )
        body.columnconfigure(0, weight=1)
        win.update_idletasks()
        fit_w = max(720, min(win.winfo_screenwidth() - 80, win.winfo_reqwidth()))
        fit_h = max(win_h, min(win.winfo_screenheight() - 80, win.winfo_reqheight()))
        _center_over_parent(win, self.root, fit_w, fit_h)

    def _run_doctor_snapshot(self) -> Dict[str, Any]:
        with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
            return palace.doctor(persona=self.current_id)

    def _open_hub_quarantine_modal(
        self,
        *,
        presenter_override: Optional[StudioHubQuarantinePresenter] = None,
    ) -> tk.Toplevel:
        """Opens standalone Local HTTP Hub pairing & OOC Quarantine management modal."""
        win = tk.Toplevel(self.root)
        win.title("Local HTTP Hub · OOC 격리함 관리 — Method of Loci")
        win.configure(bg=VoltTheme.CANVAS)
        win.resizable(True, True)
        win.minsize(640, 520)
        win.transient(self.root)
        _center_over_parent(win, self.root, 720, 620)
        _apply_win_dark_titlebar(win)

        accent_bar = tk.Frame(win, bg=VoltTheme.PRIMARY, height=2)
        accent_bar.pack(fill=tk.X)

        body = tk.Frame(win, bg=VoltTheme.CANVAS, padx=24, pady=18)
        body.pack(fill=tk.BOTH, expand=True)

        st_ref = self._local_hub_state
        bound_host = str(getattr(st_ref, "_hub_bound_host", "") or "127.0.0.1")
        bound_port = int(getattr(st_ref, "_hub_bound_port", 0) or 8765)
        presenter = presenter_override or StudioHubQuarantinePresenter(
            db_path=self.db_path,
            personas_dir=self.personas_dir,
            hub_host=bound_host,
            hub_port=bound_port,
            role_provider=lambda: str(getattr(self._local_hub_state, "_hub_role", "") or ""),
        )

        # Header
        hdr = tk.Frame(body, bg=VoltTheme.CANVAS)
        hdr.pack(fill=tk.X)
        hdr_left = tk.Frame(hdr, bg=VoltTheme.CANVAS)
        hdr_left.pack(side=tk.LEFT)
        tk.Label(
            hdr_left,
            text="LOCAL HTTP HUB · PAIRING & QUARANTINE",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.PRIMARY_SOFT,
            font=self.f_eyebrow,
        ).pack(anchor="w")
        tk.Label(
            hdr_left,
            text="로컬 허브 페어링 및 OOC 격리함",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK_STRONG,
            font=self.f_section,
        ).pack(anchor="w", pady=(2, 0))

        status_pill = VoltPill(
            hdr,
            text="CHECKING...",
            font=self.f_mono_sm,
            fg=VoltTheme.MUTE,
            bg=VoltTheme.CANVAS_SOFT,
            border=VoltTheme.HAIRLINE,
            canvas_bg=VoltTheme.CANVAS,
        )
        status_pill.pack(side=tk.RIGHT, anchor="n")

        tk.Frame(body, bg=VoltTheme.HAIRLINE, height=1).pack(fill=tk.X, pady=(12, 12))

        # Hub Connection & Token Card
        conn_card = tk.Frame(
            body,
            bg=VoltTheme.CANVAS_SOFT,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=14,
            pady=12,
        )
        conn_card.pack(fill=tk.X, pady=(0, 12))

        var_url = tk.StringVar(value=presenter.base_url)
        var_token_display = tk.StringVar(value="(조회 중...)")
        var_origins = tk.StringVar(value="")
        var_notice = tk.StringVar(value="로컬 루프백 전용 · 외부 앱 연결 시 URL과 Bearer 토큰을 사용하십시오.")
        modal_state: Dict[str, Any] = {
            "raw_token": "",
            "token_masked": "",
            "token_visible": False,
            "allowed_origins": [],
            "origin_presets": [],
            "poll_after_id": None,
            "clip_after_id": None,
            "snapshot": None,
        }

        url_row = tk.Frame(conn_card, bg=VoltTheme.CANVAS_SOFT)
        url_row.pack(fill=tk.X, pady=(0, 8))
        tk.Label(url_row, text="HUB URL", width=11, anchor="w", bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.MUTE, font=self.f_mono_sm).pack(side=tk.LEFT)
        url_entry = tk.Entry(
            url_row,
            textvariable=var_url,
            state="readonly",
            readonlybackground=VoltTheme.CANVAS,
            fg=VoltTheme.CODE_TEXT,
            font=self.f_mono_sm,
            bd=0,
            highlightthickness=1,
            highlightbackground=VoltTheme.HAIRLINE,
            relief=tk.FLAT,
        )
        url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8), ipady=4)

        def _copy_url() -> None:
            try:
                win.clipboard_clear()
                win.clipboard_append(var_url.get())
                win.update_idletasks()
                var_notice.set(f"Hub URL 복사 완료: {var_url.get()}")
            except Exception as exc:
                var_notice.set(f"URL 복사 실패: {exc}")

        VoltButton(url_row, text="URL 복사", command=_copy_url, variant="outline", font=self.f_mono_sm, padx=10, pady=3, canvas_bg=VoltTheme.CANVAS_SOFT).pack(side=tk.LEFT)

        tok_row = tk.Frame(conn_card, bg=VoltTheme.CANVAS_SOFT)
        tok_row.pack(fill=tk.X)
        tk.Label(tok_row, text="BEARER", width=11, anchor="w", bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.MUTE, font=self.f_mono_sm).pack(side=tk.LEFT)
        tok_entry = tk.Entry(
            tok_row,
            textvariable=var_token_display,
            state="readonly",
            readonlybackground=VoltTheme.CANVAS,
            fg=VoltTheme.PRIMARY_SOFT,
            font=self.f_mono_sm,
            bd=0,
            highlightthickness=1,
            highlightbackground=VoltTheme.HAIRLINE,
            relief=tk.FLAT,
        )
        tok_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8), ipady=4)

        def _sync_token_display() -> None:
            if modal_state["token_visible"]:
                var_token_display.set(modal_state["raw_token"] or "(미설정)")
            else:
                var_token_display.set(modal_state["token_masked"] or "(미설정)")

        def _toggle_token_vis() -> None:
            modal_state["token_visible"] = not modal_state["token_visible"]
            _sync_token_display()

        def _clear_clipboard_if_same() -> None:
            modal_state["clip_after_id"] = None
            try:
                cur_clip = win.clipboard_get()
            except Exception:
                cur_clip = ""
            if presenter.should_clear_clipboard(cur_clip):
                try:
                    win.clipboard_clear()
                    presenter.clear_tracked_token()
                    if win.winfo_exists():
                        var_notice.set("보안 보호: 복사된 Hub 토큰이 클립보드에서 자동 정리되었습니다.")
                except Exception:
                    pass

        def _copy_token() -> None:
            raw_tok = str(modal_state["raw_token"] or "")
            if not raw_tok:
                var_notice.set("복사할 Hub 토큰이 없습니다.")
                return
            try:
                win.clipboard_clear()
                win.clipboard_append(raw_tok)
                win.update_idletasks()
                presenter.mark_token_copied(raw_tok)
                if modal_state["clip_after_id"]:
                    try:
                        win.after_cancel(modal_state["clip_after_id"])
                    except Exception:
                        pass
                delay_ms = int(DEFAULT_CLIPBOARD_CLEAR_SEC * 1000)
                modal_state["clip_after_id"] = win.after(delay_ms, _clear_clipboard_if_same)
                var_notice.set(
                    f"Hub 토큰 복사 완료 ({int(DEFAULT_CLIPBOARD_CLEAR_SEC)}초 후 클립보드 자동 정리)"
                )
            except Exception as exc:
                var_notice.set(f"토큰 복사 실패: {exc}")

        def _rotate_token() -> None:
            if not self._volt_confirm(
                "Hub 토큰 재발급",
                "새 토큰을 발급하면 기존 토큰으로 페어링된 외부 앱(PocketRisu 등)에 새 토큰을 다시 입력해야 합니다.\n계속하시겠습니까?",
                eyebrow="S E C U R I T Y",
                confirm_text="재발급",
                danger=True,
            ):
                return
            var_notice.set("새 Hub 토큰 발급 중...")
            presenter.request_rotate_token()

        VoltButton(tok_row, text="표시", command=_toggle_token_vis, variant="outline", font=self.f_mono_sm, padx=8, pady=3, canvas_bg=VoltTheme.CANVAS_SOFT).pack(side=tk.LEFT, padx=(0, 6))
        VoltButton(tok_row, text="토큰 복사", command=_copy_token, variant="primary", font=self.f_mono_sm, padx=10, pady=3, canvas_bg=VoltTheme.CANVAS_SOFT).pack(side=tk.LEFT, padx=(0, 6))
        VoltButton(tok_row, text="재발급", command=_rotate_token, variant="danger", font=self.f_mono_sm, padx=8, pady=3, canvas_bg=VoltTheme.CANVAS_SOFT).pack(side=tk.LEFT)

        orig_row = tk.Frame(conn_card, bg=VoltTheme.CANVAS_SOFT)
        orig_row.pack(fill=tk.X, pady=(8, 0))
        tk.Label(orig_row, text="ORIGINS", width=11, anchor="w", bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.MUTE, font=self.f_mono_sm).pack(side=tk.LEFT)
        orig_entry = tk.Entry(
            orig_row,
            textvariable=var_origins,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.BODY,
            insertbackground=VoltTheme.PRIMARY,
            font=self.f_mono_sm,
            bd=0,
            highlightthickness=1,
            highlightbackground=VoltTheme.HAIRLINE,
            relief=tk.FLAT,
        )
        orig_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8), ipady=4)

        def _parse_origin_entries() -> List[str]:
            return [part.strip() for part in var_origins.get().split(",") if part.strip()]

        def _save_origins() -> None:
            entries = _parse_origin_entries()
            confirm_body = (
                "허용 Origin 화이트리스트를 루프백 전용 기본 모드로 초기화합니다.\n계속하시겠습니까?"
                if not entries
                else (
                    "다음 외부 Origin의 로컬 허브 접근을 명시적으로 허용합니다(와일드카드·null 금지, 토큰 인증 필수):\n"
                    + "\n".join(f"- {x}" for x in entries)
                    + "\n계속하시겠습니까?"
                )
            )
            if not self._volt_confirm(
                "허용 Origin 변경",
                confirm_body,
                eyebrow="O R I G I N   O P T - I N",
                confirm_text="저장",
                danger=bool(entries),
            ):
                return
            var_notice.set("허용 Origin 검증 및 저장 중...")
            presenter.request_set_allowed_origins(entries)

        def _toggle_preset(preset_origin: str, preset_label: str) -> None:
            cur = list(modal_state.get("allowed_origins") or [])
            norm_cur = {x.rstrip("/").lower() for x in cur}
            target_norm = preset_origin.rstrip("/").lower()
            if target_norm in norm_cur:
                next_list = [x for x in cur if x.rstrip("/").lower() != target_norm]
                msg = f"{preset_label} 허용을 해제하시겠습니까?"
                danger_flag = False
            else:
                next_list = cur + [preset_origin]
                msg = (
                    f"{preset_label}\n\n"
                    "HTTPS 웹→127.0.0.1 연결은 브라우저 LNA/Mixed Content 정책에 따라 미보증 실험 경로입니다.\n"
                    "명시적으로 opt-in 하시겠습니까?"
                )
                danger_flag = True
            if not self._volt_confirm(
                "Origin 프리셋 토글",
                msg,
                eyebrow="O R I G I N   P R E S E T",
                confirm_text="적용",
                danger=danger_flag,
            ):
                return
            var_notice.set("프리셋 Origin 저장 중...")
            presenter.request_set_allowed_origins(next_list)

        VoltButton(orig_row, text="Origin 저장", command=_save_origins, variant="outline", font=self.f_mono_sm, padx=8, pady=3, canvas_bg=VoltTheme.CANVAS_SOFT).pack(side=tk.LEFT)
        preset_row = tk.Frame(conn_card, bg=VoltTheme.CANVAS_SOFT)
        preset_row.pack(fill=tk.X, pady=(6, 0))

        def _render_origin_presets() -> None:
            for ch in preset_row.winfo_children():
                ch.destroy()
            presets = list(modal_state.get("origin_presets") or [])
            if not presets:
                return
            active_norm = {x.rstrip("/").lower() for x in (modal_state.get("allowed_origins") or [])}
            tk.Label(preset_row, text="PRESET", width=11, anchor="w", bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.MUTE, font=self.f_mono_sm).pack(side=tk.LEFT)
            for p in presets:
                po = str(p.get("origin") or "")
                pl = str(p.get("label") or po)
                is_on = po.rstrip("/").lower() in active_norm
                VoltButton(
                    preset_row,
                    text=f"{'[ON] ' if is_on else '[OFF] '}{pl}",
                    command=lambda o=po, lb=pl: _toggle_preset(o, lb),
                    variant="primary" if is_on else "outline",
                    font=self.f_mono_sm,
                    padx=8,
                    pady=2,
                    canvas_bg=VoltTheme.CANVAS_SOFT,
                ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Label(
            conn_card,
            textvariable=var_notice,
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.MUTE,
            font=self.f_sm,
            anchor="w",
        ).pack(fill=tk.X, pady=(8, 0))

        # Quarantine Section Header
        q_hdr = tk.Frame(body, bg=VoltTheme.CANVAS)
        q_hdr.pack(fill=tk.X, pady=(2, 8))
        var_q_title = tk.StringVar(value="OOC 격리함 · 검토 대기 (0건)")
        tk.Label(q_hdr, textvariable=var_q_title, bg=VoltTheme.CANVAS, fg=VoltTheme.INK_STRONG, font=self.f_body_bold).pack(side=tk.LEFT)
        VoltButton(
            q_hdr,
            text="새로고침",
            command=lambda: presenter.request_refresh(),
            variant="outline",
            font=self.f_mono_sm,
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT)

        # Scrollable Quarantine List
        q_wrap = tk.Frame(
            body,
            bg=VoltTheme.CANVAS,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
        )
        q_wrap.pack(fill=tk.BOTH, expand=True)
        q_canvas = tk.Canvas(q_wrap, bg=VoltTheme.CANVAS, highlightthickness=0, bd=0)
        q_scroll = tk.Scrollbar(q_wrap, orient=tk.VERTICAL, command=q_canvas.yview)
        q_inner = tk.Frame(q_canvas, bg=VoltTheme.CANVAS, padx=10, pady=10)
        q_inner.bind("<Configure>", lambda _e: q_canvas.configure(scrollregion=q_canvas.bbox("all")))
        q_win_id = q_canvas.create_window((0, 0), window=q_inner, anchor="nw")
        q_canvas.bind("<Configure>", lambda e: q_canvas.itemconfigure(q_win_id, width=e.width))
        q_canvas.configure(yscrollcommand=q_scroll.set)
        q_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        q_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        def _confirm_resolve(qid: int, action: str, comp: str) -> None:
            if presenter.is_item_busy(qid):
                var_notice.set(f"Q#{qid} 항목은 이미 처리 중입니다.")
                return
            if action == "approve":
                ok_go = self._volt_confirm(
                    f"격리함 Q#{qid} 승인 승격",
                    f"Q#{qid} 항목을 '{comp}' 동료의 기억 서랍(risuai/ooc)으로 승격 저장하시겠습니까?\n승격 후에는 일반 기억 회상에 포함됩니다.",
                    eyebrow="Q U A R A N T I N E",
                    confirm_text="승인 승격",
                    danger=False,
                )
            else:
                ok_go = self._volt_confirm(
                    f"격리함 Q#{qid} 영구 폐기",
                    f"Q#{qid} 항목을 폐기 처리하시겠습니까?\n이 동작은 되돌릴 수 없습니다.",
                    eyebrow="Q U A R A N T I N E",
                    confirm_text="폐기",
                    danger=True,
                )
            if not ok_go:
                return
            var_notice.set(f"Q#{qid} {'승인' if action == 'approve' else '폐기'} 처리 중...")
            presenter.request_resolve_quarantine(qid, action=action)

        def _render_snapshot(snap: Dict[str, Any]) -> None:
            modal_state["snapshot"] = snap
            var_url.set(str(snap.get("base_url") or presenter.base_url))
            modal_state["raw_token"] = str(snap.get("token") or "")
            modal_state["token_masked"] = str(snap.get("token_masked") or "")
            _sync_token_display()
            allowed_list = list(snap.get("allowed_origins") or [])
            modal_state["allowed_origins"] = allowed_list
            modal_state["origin_presets"] = list(snap.get("origin_presets") or [])
            var_origins.set(", ".join(allowed_list))
            _render_origin_presets()

            code = str(snap.get("status_code") or "offline")
            lbl = str(snap.get("status_label") or "OFFLINE")
            if code == "active":
                status_pill.set_text(lbl, fg=VoltTheme.PRIMARY, dot_color=VoltTheme.PRIMARY)
                accent_bar.configure(bg=VoltTheme.PRIMARY)
            elif code == "standby":
                status_pill.set_text(lbl, fg=VoltTheme.PRIMARY_SOFT, dot_color=VoltTheme.PRIMARY_SOFT)
                accent_bar.configure(bg=VoltTheme.PRIMARY_SOFT)
            else:
                status_pill.set_text(lbl, fg=VoltTheme.WARN, dot_color=VoltTheme.WARN)
                accent_bar.configure(bg=VoltTheme.WARN)

            items = list(snap.get("items") or [])
            pending_cnt = int(snap.get("pending_count") or len(items))
            var_q_title.set(f"OOC 격리함 · 검토 대기 ({pending_cnt}건)")

            for child in q_inner.winfo_children():
                child.destroy()

            if snap.get("db_error"):
                tk.Label(
                    q_inner,
                    text=f"격리함 조회 오류: {snap['db_error']}",
                    bg=VoltTheme.CANVAS,
                    fg=VoltTheme.DANGER_TEXT,
                    font=self.f_sm,
                    anchor="w",
                ).pack(fill=tk.X, pady=8)
                return

            if not items:
                tk.Label(
                    q_inner,
                    text="검토 대기 중인 격리 항목이 없습니다.",
                    bg=VoltTheme.CANVAS,
                    fg=VoltTheme.MUTE,
                    font=self.f_body,
                    anchor="w",
                ).pack(fill=tk.X, pady=14)
                return

            for item in items:
                qid = int(item.get("id") or 0)
                comp = str(item.get("expected_companion_id") or "unknown")
                reason = str(item.get("reason") or "malformed")
                snippet = " ".join(str(item.get("raw_text") or "").split())[:260]
                card = tk.Frame(
                    q_inner,
                    bg=VoltTheme.CANVAS_SOFT,
                    highlightbackground=VoltTheme.HAIRLINE,
                    highlightthickness=1,
                    padx=12,
                    pady=10,
                )
                card.pack(fill=tk.X, pady=(0, 8))

                top_r = tk.Frame(card, bg=VoltTheme.CANVAS_SOFT)
                top_r.pack(fill=tk.X)
                tk.Label(
                    top_r,
                    text=f"Q#{qid}  ·  {comp}  ·  {reason}",
                    bg=VoltTheme.CANVAS_SOFT,
                    fg=VoltTheme.PRIMARY_SOFT,
                    font=self.f_mono_sm,
                    anchor="w",
                ).pack(side=tk.LEFT)

                act_r = tk.Frame(top_r, bg=VoltTheme.CANVAS_SOFT)
                act_r.pack(side=tk.RIGHT)
                VoltButton(
                    act_r,
                    text="승인 승격",
                    command=lambda q=qid, c=comp: _confirm_resolve(q, "approve", c),
                    variant="primary",
                    font=self.f_mono_sm,
                    padx=8,
                    pady=2,
                    canvas_bg=VoltTheme.CANVAS_SOFT,
                ).pack(side=tk.LEFT, padx=(0, 6))
                VoltButton(
                    act_r,
                    text="폐기",
                    command=lambda q=qid, c=comp: _confirm_resolve(q, "discard", c),
                    variant="danger",
                    font=self.f_mono_sm,
                    padx=8,
                    pady=2,
                    canvas_bg=VoltTheme.CANVAS_SOFT,
                ).pack(side=tk.LEFT)

                tk.Label(
                    card,
                    text=snippet or "(빈 원문)",
                    bg=VoltTheme.CANVAS_SOFT,
                    fg=VoltTheme.BODY,
                    font=self.f_sm,
                    justify=tk.LEFT,
                    anchor="w",
                    wraplength=610,
                ).pack(fill=tk.X, pady=(6, 0))

        def _poll_events() -> None:
            if not win.winfo_exists():
                return
            for evt in presenter.drain_events():
                if evt.kind == "snapshot":
                    _render_snapshot(evt.payload)
                elif evt.kind == "action_done":
                    var_notice.set(evt.message)
                    snap_next = evt.payload.get("snapshot")
                    if isinstance(snap_next, dict):
                        _render_snapshot(snap_next)
                elif evt.kind in ("action_error", "busy"):
                    var_notice.set(evt.message)
            modal_state["poll_after_id"] = win.after(120, _poll_events)

        def _cleanup_modal() -> None:
            presenter.close()
            if modal_state["poll_after_id"]:
                try:
                    win.after_cancel(modal_state["poll_after_id"])
                except Exception:
                    pass
                modal_state["poll_after_id"] = None

        def _on_close() -> None:
            _cleanup_modal()
            if win.winfo_exists():
                win.destroy()

        foot = tk.Frame(body, bg=VoltTheme.CANVAS)
        foot.pack(fill=tk.X, pady=(12, 0))
        VoltButton(foot, text="닫기", command=_on_close, variant="outline", font=self.f_sm_bold, padx=16, pady=6).pack(side=tk.RIGHT)

        win.protocol("WM_DELETE_WINDOW", _on_close)
        win.bind("<Destroy>", lambda e: _cleanup_modal() if e.widget is win else None)
        win.bind("<Escape>", lambda _e: _on_close())

        # Kick off non-blocking refresh + queue polling loop
        presenter.request_refresh()
        modal_state["poll_after_id"] = win.after(60, _poll_events)
        return win

    def _open_doctor_modal(self) -> tk.Toplevel:
        win = tk.Toplevel(self.root)
        win.title("기억 궁전 건강 진단 — Method of Loci")
        win.configure(bg=VoltTheme.CANVAS)
        win.resizable(False, False)
        win.transient(self.root)
        _center_over_parent(win, self.root, 680, 580)
        _apply_win_dark_titlebar(win)

        accent_bar = tk.Frame(win, bg=VoltTheme.PRIMARY, height=2)
        accent_bar.pack(fill=tk.X)

        body = tk.Frame(win, bg=VoltTheme.CANVAS, padx=24, pady=18)
        body.pack(fill=tk.BOTH, expand=True)

        content_host = tk.Frame(body, bg=VoltTheme.CANVAS)
        content_host.pack(fill=tk.BOTH, expand=True)

        note_var = tk.StringVar(
            value="읽기 전용 진단 · 사적 서랍의 제목·본문·커스텀 방 이름은 열람하거나 노출하지 않습니다."
        )

        def _grade_color(grade: str) -> str:
            if grade == "CRITICAL":
                return VoltTheme.DANGER_TEXT
            if grade == "WARN":
                return VoltTheme.WARN
            return VoltTheme.PRIMARY

        def _render(rep: Dict[str, Any]) -> None:
            for child in content_host.winfo_children():
                child.destroy()

            grade = str(rep.get("grade") or "HEALTHY")
            accent = _grade_color(grade)
            accent_bar.configure(bg=accent)

            # Header row
            hdr = tk.Frame(content_host, bg=VoltTheme.CANVAS)
            hdr.pack(fill=tk.X)
            left_h = tk.Frame(hdr, bg=VoltTheme.CANVAS)
            left_h.pack(side=tk.LEFT)
            tk.Label(
                left_h,
                text="M E M O R Y   D O C T O R",
                bg=VoltTheme.CANVAS,
                fg=accent,
                font=self.f_eyebrow,
            ).pack(anchor="w")
            tk.Label(
                left_h,
                text="기억 궁전 건강 진단",
                bg=VoltTheme.CANVAS,
                fg=VoltTheme.INK_STRONG,
                font=self.f_section,
            ).pack(anchor="w", pady=(3, 0))

            pills = tk.Frame(hdr, bg=VoltTheme.CANVAS)
            pills.pack(side=tk.RIGHT, anchor="n", pady=(4, 0))
            VoltPill(
                pills,
                text=f"persona:{rep['persona']}",
                font=self.f_mono_sm,
                fg=VoltTheme.BODY,
                bg=VoltTheme.CANVAS_SOFT,
                border=VoltTheme.HAIRLINE,
                canvas_bg=VoltTheme.CANVAS,
            ).pack(side=tk.LEFT, padx=(0, 8))
            VoltPill(
                pills,
                text=grade,
                font=self.f_mono_bold,
                fg=accent,
                bg=VoltTheme.CANVAS_SOFT,
                border=accent,
                dot_color=accent,
                canvas_bg=VoltTheme.CANVAS,
            ).pack(side=tk.LEFT)

            DashedDivider(content_host).pack(fill=tk.X, pady=(12, 12))

            c = rep["counts"]
            a = rep["l1_anchors"]
            w = rep["wakeup_budget"]
            r = rep["rooms"]
            s = rep["search_hygiene"]
            st = rep["storage"]

            # 2x3 Metrics Grid
            grid = tk.Frame(content_host, bg=VoltTheme.CANVAS)
            grid.pack(fill=tk.X)
            for col_i in range(3):
                grid.columnconfigure(col_i, weight=1, uniform="doc_metric")

            metrics = [
                (
                    "SQLITE 무결성",
                    "OK" if rep["sqlite_integrity"] == "ok" else "ERROR",
                    "WAL · quick_check",
                    VoltTheme.PRIMARY if rep["sqlite_integrity"] == "ok" else VoltTheme.DANGER_TEXT,
                ),
                (
                    "활성 서랍",
                    f"{c['active_scoped']}건",
                    f"만료 {c['superseded_global']} · 보관 {c['archived_global']}",
                    VoltTheme.INK_STRONG,
                ),
                (
                    "L1 정적 앵커",
                    f"핀 S:{a.get('shared_pinned_count', 0)}/{a.get('max_shared_pinned', 3)} · P:{a.get('private_pinned_count', 0)}/{a.get('max_private_pinned', 3)}",
                    f"정적 S:{a.get('shared_static_count', 0)}/{a.get('max_shared_static', 6)} · P:{a.get('private_static_count', 0)}/{a.get('max_private_static', 4)} · L2대기 {a.get('dynamic_graduated_count', 0)}",
                    VoltTheme.WARN
                    if (
                        a["overflow_count"] > 0
                        or a.get("shared_pinned_count", 0) > a.get("max_shared_pinned", 3)
                        or a.get("private_pinned_count", 0) > a.get("max_private_pinned", 3)
                    )
                    else VoltTheme.INK_STRONG,
                ),
                (
                    "방 지도 (MAP)",
                    f"{r['count']} / {r['max_rooms']} rooms",
                    f"단건 방 {r['singleton_count']}개"
                    + (f" · +{w.get('map_folded_count', 0)} 접힘" if w.get("map_folded_count", 0) else ""),
                    VoltTheme.PRIMARY_SOFT if r["count"] > r["max_rooms"] else VoltTheme.INK_STRONG,
                ),
                (
                    "검색 위생",
                    f"무태그 {s['untagged_active_count']} · 중복 {s.get('duplicate_group_count', len(s['duplicate_title_groups']))}",
                    "본문 단문 스캔 여유"
                    if not s["body_scan_overflow"]
                    else "단문 스캔 300건 초과 (중복·태그 전수)",
                    VoltTheme.WARN
                    if s.get("duplicate_group_count", len(s["duplicate_title_groups"]))
                    else VoltTheme.INK_STRONG,
                ),
                (
                    "DB 용량 · 압축",
                    f"{st['db_file_bytes'] / 1024:.1f} KB",
                    f"비율 {st['compression_ratio']} · 회수 {st['reclaimable_bytes'] / 1024:.1f} KB",
                    VoltTheme.INK_STRONG,
                ),
            ]
            for idx, (label, value, sub, vcolor) in enumerate(metrics):
                rr, cc = divmod(idx, 3)
                card = tk.Frame(
                    grid,
                    bg=VoltTheme.CANVAS_SOFT,
                    highlightbackground=VoltTheme.HAIRLINE,
                    highlightthickness=1,
                    padx=12,
                    pady=10,
                )
                card.grid(
                    row=rr,
                    column=cc,
                    sticky="nsew",
                    padx=(0 if cc == 0 else 6, 0 if cc == 2 else 6),
                    pady=(0, 10),
                )
                tk.Label(card, text=label, bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.MUTE, font=self.f_mono_sm).pack(anchor="w")
                tk.Label(card, text=value, bg=VoltTheme.CANVAS_SOFT, fg=vcolor, font=self.f_body_bold).pack(anchor="w", pady=(4, 2))
                tk.Label(card, text=sub, bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.MUTE, font=self.f_mono_sm).pack(anchor="w")

            # Wakeup Budget Bar Card
            wcard = tk.Frame(
                content_host,
                bg=VoltTheme.CANVAS_SOFT,
                highlightbackground=VoltTheme.HAIRLINE,
                highlightthickness=1,
                padx=14,
                pady=10,
            )
            wcard.pack(fill=tk.X, pady=(0, 12))
            whdr = tk.Frame(wcard, bg=VoltTheme.CANVAS_SOFT)
            whdr.pack(fill=tk.X)
            tk.Label(whdr, text="W A K E U P   B U D G E T", bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.MUTE, font=self.f_eyebrow).pack(
                side=tk.LEFT
            )
            pct = float(w["usage_pct"])
            core_c = w.get("core_chars", w["raw_chars"])
            packed_c = w.get("packed_chars", core_c)
            fold_note = f" · MAP +{w.get('map_folded_count', 0)}" if w.get("map_folded_count", 0) else ""
            bar_color = VoltTheme.DANGER_TEXT if w["truncated"] else (VoltTheme.WARN if pct >= 80.0 else VoltTheme.PRIMARY)
            tk.Label(
                whdr,
                text=f"코어 {core_c}/{w['max_chars']} ({pct:.1f}%) · 출력 {packed_c}자 (~{w['est_tokens']} tok){fold_note}",
                bg=VoltTheme.CANVAS_SOFT,
                fg=bar_color,
                font=self.f_mono_sm,
            ).pack(side=tk.RIGHT)

            bar_canvas = tk.Canvas(wcard, height=8, bg="#262524", highlightthickness=0, bd=0)
            bar_canvas.pack(fill=tk.X, pady=(8, 0))

            def _draw_bar(_e: Optional[tk.Event] = None) -> None:
                bw = max(1, bar_canvas.winfo_width())
                bar_canvas.delete("all")
                fill_w = max(4, int(bw * min(100.0, pct) / 100.0)) if pct > 0 else 0
                if fill_w > 0:
                    bar_canvas.create_rectangle(0, 0, fill_w, 8, fill=bar_color, outline="")

            bar_canvas.bind("<Configure>", _draw_bar)
            bar_canvas.after(10, _draw_bar)

            # Findings Section
            fbox = tk.Frame(
                content_host,
                bg=VoltTheme.CANVAS,
                highlightbackground=VoltTheme.HAIRLINE,
                highlightthickness=1,
                padx=14,
                pady=10,
            )
            fbox.pack(fill=tk.BOTH, expand=True)
            tk.Label(fbox, text="F I N D I N G S", bg=VoltTheme.CANVAS, fg=VoltTheme.MUTE, font=self.f_eyebrow).pack(
                anchor="w", pady=(0, 8)
            )
            findings = rep.get("findings") or []
            advisories = rep.get("advisories") or []
            if not findings and not advisories:
                ok_row = tk.Frame(fbox, bg=VoltTheme.CANVAS)
                ok_row.pack(fill=tk.X, pady=8)
                dot = tk.Canvas(ok_row, width=8, height=8, bg=VoltTheme.CANVAS, highlightthickness=0)
                dot.create_oval(1, 1, 7, 7, fill=VoltTheme.PRIMARY, outline="")
                dot.pack(side=tk.LEFT, padx=(0, 8))
                tk.Label(
                    ok_row,
                    text="모든 지표가 정상 범위입니다. 현재 기억 궁전은 쾌적한 상태입니다.",
                    bg=VoltTheme.CANVAS,
                    fg=VoltTheme.INK,
                    font=self.f_body,
                ).pack(side=tk.LEFT)
            else:
                f_canvas = tk.Canvas(fbox, bg=VoltTheme.CANVAS, highlightthickness=0, bd=0)
                f_scroll = tk.Scrollbar(fbox, orient=tk.VERTICAL, command=f_canvas.yview)
                f_inner = tk.Frame(f_canvas, bg=VoltTheme.CANVAS)
                f_inner.bind("<Configure>", lambda _e: f_canvas.configure(scrollregion=f_canvas.bbox("all")))
                f_win = f_canvas.create_window((0, 0), window=f_inner, anchor="nw")
                f_canvas.bind("<Configure>", lambda e: f_canvas.itemconfigure(f_win, width=e.width))
                f_canvas.configure(yscrollcommand=f_scroll.set)
                f_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
                if len(findings) + len(advisories) > 3:
                    f_scroll.pack(side=tk.RIGHT, fill=tk.Y)

                if not findings:
                    ok_row = tk.Frame(f_inner, bg=VoltTheme.CANVAS)
                    ok_row.pack(fill=tk.X, pady=(0, 8))
                    dot = tk.Canvas(ok_row, width=8, height=8, bg=VoltTheme.CANVAS, highlightthickness=0)
                    dot.create_oval(1, 1, 7, 7, fill=VoltTheme.PRIMARY, outline="")
                    dot.pack(side=tk.LEFT, padx=(0, 8))
                    tk.Label(
                        ok_row,
                        text="조치 필요 항목 없음 · 모든 정적 불변식이 정상 범위입니다.",
                        bg=VoltTheme.CANVAS,
                        fg=VoltTheme.PRIMARY_SOFT,
                        font=self.f_sm_bold,
                    ).pack(side=tk.LEFT)

                for item in findings:
                    lvl = str(item.get("level", "info")).upper()
                    lcol = {
                        "CRITICAL": VoltTheme.DANGER_TEXT,
                        "WARN": VoltTheme.WARN,
                        "INFO": VoltTheme.PRIMARY_SOFT,
                    }.get(lvl, VoltTheme.MUTE)
                    row = tk.Frame(f_inner, bg=VoltTheme.CANVAS_SOFT, padx=10, pady=8)
                    row.pack(fill=tk.X, pady=(0, 6))
                    tk.Label(
                        row,
                        text=f"[{lvl}] {item.get('message', '')}",
                        bg=VoltTheme.CANVAS_SOFT,
                        fg=lcol,
                        font=self.f_sm_bold,
                        justify=tk.LEFT,
                        wraplength=560,
                        anchor="w",
                    ).pack(fill=tk.X)
                    if item.get("targets"):
                        t_lines: List[str] = []
                        for t in (item.get("targets") or [])[:5]:
                            halls = ",".join(str(h) for h in (t.get("halls") or [])) or "-"
                            cnt = int(t.get("count") or 0)
                            if t.get("scope_class") == "shared":
                                t_lines.append(f"• 공용 {t.get('wing', '')}/{t.get('room', '')} ({halls}) · {cnt}건")
                            else:
                                t_lines.append(
                                    f"• 사적 persona:{t.get('persona_id', '')} ({halls}) · {cnt}건 · 해당 페르소나에 위임 점검"
                                )
                        extra_cnt = len(item.get("targets") or []) - 5
                        if extra_cnt > 0:
                            t_lines.append(f"• 외 {extra_cnt}건")
                        tk.Label(
                            row,
                            text="\n".join(t_lines),
                            bg=VoltTheme.CANVAS_SOFT,
                            fg=VoltTheme.MUTE,
                            font=self.f_mono_sm,
                            justify=tk.LEFT,
                            wraplength=560,
                            anchor="w",
                        ).pack(fill=tk.X, pady=(3, 0))
                    if item.get("hint"):
                        tk.Label(
                            row,
                            text=f"→ {item['hint']}",
                            bg=VoltTheme.CANVAS_SOFT,
                            fg=VoltTheme.BODY,
                            font=self.f_sm,
                            justify=tk.LEFT,
                            wraplength=560,
                            anchor="w",
                        ).pack(fill=tk.X, pady=(3, 0))

                for adv in advisories:
                    row = tk.Frame(f_inner, bg=VoltTheme.CANVAS_SOFT, padx=10, pady=8)
                    row.pack(fill=tk.X, pady=(0, 6))
                    tk.Label(
                        row,
                        text=f"[INFO] {adv.get('message', '')}",
                        bg=VoltTheme.CANVAS_SOFT,
                        fg=VoltTheme.MUTE,
                        font=self.f_sm_bold,
                        justify=tk.LEFT,
                        wraplength=560,
                        anchor="w",
                    ).pack(fill=tk.X)
                    if adv.get("hint"):
                        tk.Label(
                            row,
                            text=f"→ {adv['hint']}",
                            bg=VoltTheme.CANVAS_SOFT,
                            fg=VoltTheme.BODY,
                            font=self.f_sm,
                            justify=tk.LEFT,
                            wraplength=560,
                            anchor="w",
                        ).pack(fill=tk.X, pady=(3, 0))

        def _refresh() -> None:
            try:
                rep = self._run_doctor_snapshot()
                _render(rep)
                self._set_status(
                    f"DOCTOR — {rep['grade']} · wakeup {rep['wakeup_budget']['usage_pct']}% · active {rep['counts']['active_scoped']}"
                )
            except Exception as exc:
                note_var.set(f"진단 오류: {exc}")

        def _do_compact() -> None:
            try:
                with MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir) as palace:
                    cres = palace.compact()
                before_kb = cres["before_bytes"] / 1024.0
                after_kb = cres["after_bytes"] / 1024.0
                note_var.set(f"DB 정리 완료: {before_kb:.1f} KB → {after_kb:.1f} KB (WAL 체크포인트 + VACUUM)")
                _refresh()
            except Exception as exc:
                note_var.set(f"DB 정리 오류: {exc}")

        tk.Label(
            body,
            textvariable=note_var,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_mono_sm,
            anchor="w",
        ).pack(fill=tk.X, pady=(10, 8))

        btn_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        btn_row.pack(fill=tk.X)
        VoltButton(btn_row, text="DB 정리 (compact)", command=_do_compact, variant="outline", font=self.f_sm_bold, padx=14, pady=6).pack(
            side=tk.LEFT
        )
        VoltButton(btn_row, text="닫기", command=win.destroy, variant="primary", font=self.f_sm_bold, padx=18, pady=6).pack(
            side=tk.RIGHT
        )
        VoltButton(btn_row, text="새로고침", command=_refresh, variant="outline", font=self.f_sm_bold, padx=14, pady=6).pack(
            side=tk.RIGHT, padx=(0, 8)
        )

        _refresh()
        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()
        win.focus_force()
        return win

    # =====================================================================
    # 6. Low-Memory System Tray & Windows Auto-Startup
    # =====================================================================
    def _load_studio_settings(self) -> Dict[str, bool]:
        cfg = self.store.load_config()
        return normalize_studio_settings(cfg.get("studio"))

    def _save_studio_settings(self, updates: Dict[str, bool]) -> Dict[str, bool]:
        cfg = self.store.load_config()
        merged = normalize_studio_settings(cfg.get("studio"))
        for k, v in updates.items():
            if k in merged:
                merged[k] = bool(v)
        cfg["studio"] = merged
        self.store.save_config(cfg)
        self.studio_settings = merged
        self._sync_external_baseline()
        return merged

    def _can_use_tray(self) -> bool:
        if not self._tray_enabled:
            return False
        if self._tray is not None:
            return True
        return bool(IS_WINDOWS and (has_windows_shell_tray() or self._start_in_tray_requested))

    def _schedule_ui(self, fn: Callable[[], None]) -> None:
        if self._quitting:
            return
        try:
            self.root.after(0, fn)
        except Exception:
            pass

    def _ensure_tray_started(self) -> bool:
        if not self._can_use_tray():
            return False
        if self._tray is None:
            ico_path = ROOT_DIR / "assets" / "icon.ico"
            self._tray = Win32TrayController(
                tooltip=self._compose_tray_tooltip(),
                icon_path=ico_path if ico_path.is_file() else None,
                on_activate=lambda: self._schedule_ui(self.restore_from_tray),
                menu_builder=self._build_tray_menu_items,
                allow_deferred_taskbar=self._start_in_tray_requested,
            )
        if getattr(self._tray, "running", False):
            return True
        return bool(self._tray.start())

    def _spawn_or_attach_daemon(self) -> Optional[str]:
        """Attaches to a live `loci-daemon` or launches a headless child supervisor process."""
        import time
        import urllib.request
        from types import SimpleNamespace

        from daemon.locking import DEFAULT_PID_FILENAME, probe_running_daemon
        from loci.hub_auth import LocalHubConfigStore

        data_dir = self.db_path.parent
        pid_path = data_dir / DEFAULT_PID_FILENAME
        hub_store = LocalHubConfigStore(data_dir / "local_hub.json")
        admin_tok = hub_store.get_admin_token()

        def _make_proxy(meta: Dict[str, Any], *, owned: bool) -> Any:
            hub_host = str(meta.get("hub_host") or "127.0.0.1")
            hub_port = int(meta.get("hub_port") or 8765)
            hub_role = str(meta.get("hub_role") or "daemon")

            class _DaemonProxy:
                @property
                def is_listening(self_p) -> bool:
                    return probe_running_daemon(pid_path, admin_token=admin_tok, timeout=0.4) is not None

                @property
                def bound_port(self_p) -> int:
                    return hub_port

                def stop(self_p) -> None:
                    url_h = f"[{hub_host}]" if ":" in hub_host else hub_host
                    req = urllib.request.Request(
                        f"http://{url_h}:{hub_port}/api/daemon/shutdown",
                        data=b"{}",
                        method="POST",
                        headers={
                            "Host": f"{url_h}:{hub_port}",
                            "Content-Type": "application/json",
                            "X-Loci-Admin-Token": admin_tok,
                        },
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=2.0):
                            pass
                    except Exception:
                        pass
                    proc = self._daemon_proc
                    if owned and proc is not None:
                        try:
                            proc.wait(timeout=3.0)
                        except Exception:
                            try:
                                proc.terminate()
                                proc.wait(timeout=2.0)
                            except Exception:
                                pass

            self._daemon_meta = dict(meta)
            self._daemon_owned = owned
            self._local_hub_state = SimpleNamespace(
                _hub_bound_host=hub_host,
                _hub_bound_port=hub_port,
                _hub_role=hub_role,
                _daemon_mode=True,
            )
            self._local_hub_mgr = _DaemonProxy()
            self._local_hub_error = ""
            return hub_role

        existing = probe_running_daemon(pid_path, admin_token=admin_tok, timeout=0.5)
        if existing is not None:
            return _make_proxy(existing, owned=False)

        py_bin = sys.executable or "python"
        if IS_WINDOWS and Path(py_bin).name.lower() == "python.exe":
            pw = Path(py_bin).with_name("pythonw.exe")
            if pw.is_file():
                py_bin = str(pw)
        cmd = [
            py_bin,
            "-m",
            "daemon",
            "--data-dir",
            str(data_dir),
            "--personas-dir",
            str(self.personas_dir),
            "--addons-dir",
            str(self.engine.addons_dir),
        ]
        popen_kwargs: Dict[str, Any] = {
            "cwd": str(ROOT_DIR),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if IS_WINDOWS:
            create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            popen_kwargs["creationflags"] = create_no_window | detached | new_group
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        self._daemon_proc = proc
        # Allow up to 8s so an already-running sidecar (4s watch loop) yields 8765/8766 cleanly.
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            live = probe_running_daemon(pid_path, admin_token=admin_tok, timeout=0.4)
            if live is not None:
                return _make_proxy(live, owned=True)
            time.sleep(0.08)

        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        self._daemon_proc = None
        return None

    def _start_local_hub(self) -> Optional[str]:
        """Attaches to or launches headless `loci-daemon` (v5.0.0 single-owner runtime)."""
        if self._local_hub_mgr is not None:
            return getattr(self._local_hub_state, "_hub_role", None)
        try:
            role = self._spawn_or_attach_daemon()
            if role:
                return role
            self._local_hub_error = "loci_daemon_unavailable"
            return None
        except Exception as exc:
            self._local_hub_error = str(exc)
            return None

    def _stop_local_hub(self, *, stop_daemon: bool = True) -> None:
        mgr = self._local_hub_mgr
        self._local_hub_mgr = None
        if mgr is not None and stop_daemon:
            try:
                mgr.stop()
            except Exception:
                pass
        self._daemon_proc = None
        self._daemon_meta = None
        self._daemon_owned = False
        self._local_hub_state = None

    def _on_root_destroy(self, event: tk.Event) -> None:
        if event.widget is self.root:
            self._stop_local_hub(stop_daemon=not self._keep_daemon_on_quit)

    def _local_hub_tooltip_suffix(self) -> str:
        st = self._local_hub_state
        if st is None:
            return ""
        role = str(getattr(st, "_hub_role", "") or "")
        port = int(getattr(st, "_hub_bound_port", 0) or 0)
        if role in ("managed", "primary", "daemon") and port > 0:
            return f" · Hub :{port}"
        if role == "standby" and port > 0:
            return f" · Hub :{port} 대기"
        return ""

    def _compose_tray_tooltip(self) -> str:
        suffix = self._local_hub_tooltip_suffix()
        try:
            cfg = self.store.load_config()
            default_id = str(cfg.get("default_persona") or "").strip()
            if default_id:
                rec = self.store.get_persona(default_id)
                label = (rec.get("display_name") if rec else default_id) or default_id
                return f"Method of Loci — {label}{suffix}"
        except Exception:
            pass
        return f"Method of Loci — Persona Studio{suffix}"

    def _update_tray_tooltip(self) -> None:
        if self._tray is not None and getattr(self._tray, "running", False):
            try:
                self._tray.update_tooltip(self._compose_tray_tooltip())
            except Exception:
                pass

    def _build_tray_menu_items(self) -> Sequence[TrayMenuItem]:
        """Builds dynamic Win32 tray menu items strictly from disk/registry (thread-safe)."""
        cfg = self.store.load_config()
        default_id = str(cfg.get("default_persona") or "").strip()
        personas = self.store.list_all()

        persona_children: List[TrayMenuItem] = []
        for rec in personas:
            pid = rec["id"]
            label = f"{rec['display_name']} ({pid})"
            persona_children.append(
                TrayMenuItem(
                    label=label,
                    checked=(pid == default_id),
                    callback=lambda target=pid: self._schedule_ui(lambda: self._tray_quick_switch(target)),
                )
            )
        if not persona_children:
            persona_children.append(TrayMenuItem(label="등록된 페르소나 없음", disabled=True))

        items: List[TrayMenuItem] = [
            TrayMenuItem(
                label="Persona Studio 열기",
                default=True,
                callback=lambda: self._schedule_ui(self.restore_from_tray),
            ),
            TrayMenuItem(separator=True),
            TrayMenuItem(label="페르소나 빠른 전환", children=persona_children),
            TrayMenuItem(
                label="Local Hub · 격리함 관리",
                callback=lambda: self._schedule_ui(lambda: self.restore_from_tray(open_hub=True)),
            ),
            TrayMenuItem(
                label="기억 진단 (Doctor)",
                callback=lambda: self._schedule_ui(lambda: self.restore_from_tray(open_doctor=True)),
            ),
            TrayMenuItem(
                label=(
                    f"업데이트 알림 ({format_version_tag(self._latest_update_result.latest_version)})"
                    if (self._latest_update_result and self._latest_update_result.should_notify)
                    else f"업데이트 확인 ({format_version_tag(self.update_checker.current_version)})"
                ),
                callback=lambda: self._schedule_ui(lambda: self.restore_from_tray(open_update=True)),
            ),
            TrayMenuItem(separator=True),
        ]

        if self.startup_manager.supported:
            items.append(
                TrayMenuItem(
                    label="Windows 시작 시 자동실행",
                    checked=self.startup_manager.is_enabled(),
                    callback=lambda: self._schedule_ui(self._toggle_startup_from_tray),
                )
            )
            items.append(TrayMenuItem(separator=True))

        if self._daemon_meta is not None:
            items.append(
                TrayMenuItem(
                    label="트레이 종료 · 데몬 유지",
                    callback=lambda: self._schedule_ui(lambda: self.quit_app(keep_daemon=True)),
                )
            )
            items.append(
                TrayMenuItem(
                    label="완전 종료 (트레이 + 데몬)",
                    callback=lambda: self._schedule_ui(lambda: self.quit_app(keep_daemon=False)),
                )
            )
        else:
            items.append(
                TrayMenuItem(
                    label="완전 종료",
                    callback=lambda: self._schedule_ui(self.quit_app),
                )
            )
        return items

    def _tray_quick_switch(self, persona_id: str) -> None:
        if self._quitting:
            return
        try:
            sw = self.engine.switch_persona(persona_id)
            self._sync_external_baseline()
            disp = str(sw.get("display_name") or persona_id)
            if self._in_tray:
                # Defer Tk widget updates until window restore to keep tray RAM minimal
                self._pending_reload_id = persona_id
                trim_process_memory()
            else:
                self.load_persona(persona_id)
                self._play_portrait(restart=True)
            self._update_tray_tooltip()
            self._set_status(f"HOTSWAPPED (TRAY) — '{persona_id}' 활성화 및 전체 동기화 완료")
            if self._tray is not None and hasattr(self._tray, "show_balloon"):
                self._tray.show_balloon("페르소나 전환 완료", f"활성 페르소나가 '{disp}'(으)로 전환되었습니다.")
        except Exception as exc:
            self._set_status(f"TRAY SWITCH ERROR — {exc}")
            if self._tray is not None and hasattr(self._tray, "show_balloon"):
                self._tray.show_balloon("페르소나 전환 오류", str(exc))

    def _toggle_startup_from_tray(self) -> None:
        if not self.startup_manager.supported:
            return
        try:
            next_state = not self.startup_manager.is_enabled()
            self.startup_manager.set_enabled(
                next_state,
                start_in_tray=self.studio_settings.get("start_in_tray", True),
            )
            state_txt = "활성화" if next_state else "해제"
            self._set_status(f"STARTUP — Windows 자동실행 {state_txt} 완료")
            if self._tray is not None and hasattr(self._tray, "show_balloon"):
                self._tray.show_balloon("Windows 자동실행", f"로그인 시 자동실행이 {state_txt}되었습니다.")
        except Exception as exc:
            self._set_status(f"STARTUP ERROR — {exc}")

    def _on_root_unmap(self, event: tk.Event) -> None:
        if event.widget is not self.root or self._quitting or self._in_tray:
            return
        if not self.studio_settings.get("minimize_to_tray", True):
            return
        if not self._can_use_tray():
            return
        try:
            if self.root.state() != "iconic":
                return
        except Exception:
            return
        if self._minimize_scheduled:
            return
        self._minimize_scheduled = True
        self.root.after(15, self._finish_minimize_to_tray)

    def _finish_minimize_to_tray(self) -> None:
        self._minimize_scheduled = False
        if self._quitting or self._in_tray:
            return
        try:
            if self.root.state() == "iconic":
                self.enter_tray_mode(notify_first_time=False)
        except Exception:
            pass

    def _on_window_close(self) -> None:
        if not self._quitting and self.studio_settings.get("close_to_tray", True) and self._can_use_tray():
            res = self.enter_tray_mode(notify_first_time=True)
            if res.get("ok"):
                return
        self.quit_app()

    def enter_tray_mode(self, *, notify_first_time: bool = False) -> Dict[str, Any]:
        """Hides Studio to system tray and purges portrait caches + runs GC/working-set trim."""
        if self._quitting:
            return {"ok": False, "reason": "quitting"}
        if not self._ensure_tray_started():
            return {"ok": False, "reason": "tray_unavailable"}

        # Dismiss any child Toplevel modals before withdrawing root
        for child in list(self.root.winfo_children()):
            if isinstance(child, tk.Toplevel):
                try:
                    child.destroy()
                except Exception:
                    pass

        released_frames = 0
        if self.portrait_card is not None:
            released_frames = self.portrait_card.release_memory()

        self._in_tray = True
        try:
            self.root.withdraw()
        except Exception:
            pass

        self._update_tray_tooltip()
        trimmed = trim_process_memory()
        rss_kb = get_process_rss_kb()

        if notify_first_time and not self._tray_hint_shown:
            self._tray_hint_shown = True
            if self._tray is not None and hasattr(self._tray, "show_balloon"):
                self._tray.show_balloon(
                    "Persona Studio — 저메모리 트레이",
                    "트레이에서 대기 중입니다. 아이콘 클릭으로 복원하거나 우클릭으로 완전 종료할 수 있습니다.",
                )

        return {
            "ok": True,
            "released_frames": released_frames,
            "trimmed": trimmed,
            "rss_kb": rss_kb,
        }

    def restore_from_tray(
        self,
        *,
        open_doctor: bool = False,
        open_hub: bool = False,
        open_update: bool = False,
    ) -> None:
        """Restores the main Studio window from tray and lazily reloads the active portrait."""
        if self._quitting:
            return
        was_in_tray = self._in_tray
        self._in_tray = False
        try:
            self.root.deiconify()
            self.root.state("normal")
        except Exception:
            pass
        _apply_win_dark_titlebar(self.root)
        try:
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

        if was_in_tray:
            self.poll_external_changes()
            pending_id = self._pending_reload_id
            self._pending_reload_id = None
            if self.portrait_card is not None:
                self.portrait_card._suspended = False
            if pending_id and self.store.get_persona(pending_id):
                self.load_persona(pending_id)
            else:
                self._rebuild_sidebar_rows()
                if self.portrait_card is not None:
                    if self.current_id:
                        rec = self.store.get_persona(self.current_id)
                        self._refresh_portrait(rec, auto_play=True)
                    else:
                        self.portrait_card.restore_portrait(auto_play=True)
            self._set_status("RESTORED — 트레이에서 복원 완료")
        if open_doctor:
            self.root.after(60, self._open_doctor_modal)
        if open_hub:
            self.root.after(60, self._open_hub_quarantine_modal)
        if open_update:
            self.root.after(60, self._open_update_modal)

    # ── External SSOT Change Auto-Sync (Sidecar / CLI -> Studio) ──────
    def _compute_external_sig(self) -> Tuple[int, int, int]:
        try:
            cfg_mtime = self.store.config_path.stat().st_mtime_ns
        except OSError:
            cfg_mtime = 0
        try:
            dir_mtime = self.personas_dir.stat().st_mtime_ns
        except OSError:
            dir_mtime = 0
        vis_mtime = 0
        if self.current_id:
            pdir = self.store.persona_dir(self.current_id)
            watch_files: List[Path] = [
                pdir / "meta.json",
                pdir / "prompt.md",
                pdir / "puppet" / "puppet.json",
                self.moods.mood_path,
            ]
            addons_dir = pdir / "addons"
            if addons_dir.is_dir():
                try:
                    watch_files.extend(sorted(addons_dir.glob("*.md")))
                except OSError:
                    pass
            for idx, cand in enumerate(watch_files, start=1):
                try:
                    st = cand.stat()
                    vis_mtime ^= (st.st_mtime_ns + idx * 1315423911 + st.st_size)
                except OSError:
                    pass
        return (cfg_mtime, dir_mtime, vis_mtime)

    def _sync_external_baseline(self) -> None:
        self._last_external_sig = self._compute_external_sig()
        try:
            self._last_observed_default = str(self.store.load_config().get("default_persona") or "").strip()
        except Exception:
            self._last_observed_default = ""

    def _capture_editor_snapshot(self) -> Tuple[Any, ...]:
        """Captures current UI field values to distinguish user edits from external disk updates."""
        return (
            self.current_id or "",
            self.var_name.get().strip(),
            self.var_aliases.get().strip(),
            self.var_desc.get().strip(),
            self.var_specialty.get().strip(),
            self.var_council_model.get().strip(),
            self.var_council_effort.get().strip(),
            self.txt_l0.get("1.0", tk.END).strip(),
            self.txt_prompt.get("1.0", tk.END).strip(),
            tuple((aid, bool(tvar.get())) for aid, tvar in sorted(self.addon_target_vars.items())),
            tuple((k, v.get().strip()) for k, v in sorted(self.addon_field_vars.items())),
            tuple((aid, ed.get("1.0", tk.END).strip()) for aid, ed in sorted(self.addon_editors.items())),
        )

    def _has_unsaved_edits(self) -> bool:
        if not self.current_id:
            return False
        if self._loaded_editor_snapshot is not None:
            return self._capture_editor_snapshot() != self._loaded_editor_snapshot
        rec = self.store.get_persona(self.current_id)
        if not rec:
            return False
        if self.var_name.get().strip() != str(rec.get("display_name") or "").strip():
            return True
        if self.var_desc.get().strip() != str(rec.get("description") or "").strip():
            return True
        if self.var_specialty.get().strip() != str(rec.get("specialty") or "").strip():
            return True
        if self.var_council_model.get().strip() != str(rec.get("council_model") or DEFAULT_COUNCIL_MODEL).strip():
            return True
        if self.var_council_effort.get().strip() != str(rec.get("council_effort") or DEFAULT_COUNCIL_EFFORT).strip():
            return True
        if self.txt_l0.get("1.0", tk.END).strip() != str(rec.get("l0_summary") or "").strip():
            return True
        if self.txt_prompt.get("1.0", tk.END).strip() != str(rec.get("prompt") or "").strip():
            return True
        addons_prompts = rec.get("addons") or {}
        for aid, editor in self.addon_editors.items():
            if editor.get("1.0", tk.END).strip() != str(addons_prompts.get(aid, "")).strip():
                return True
        return False

    def poll_external_changes(self) -> bool:
        """Checks SSOT `config.json` / persona file mtimes and syncs external switches or edits."""
        if self._quitting:
            return False
        prev_sig = self._last_external_sig
        sig = self._compute_external_sig()
        if sig == prev_sig:
            return False
        self._last_external_sig = sig

        try:
            cfg = self.store.load_config()
        except Exception:
            return False

        self.studio_settings = normalize_studio_settings(cfg.get("studio"))
        new_default = str(cfg.get("default_persona") or "").strip()
        default_changed = bool(new_default and new_default != self._last_observed_default)
        self._last_observed_default = new_default
        self._update_tray_tooltip()

        if self._in_tray:
            if default_changed:
                self._pending_reload_id = new_default
            elif self.current_id and sig[2] != prev_sig[2]:
                self._pending_reload_id = self.current_id
            return True

        dirty = self._has_unsaved_edits()
        if default_changed and self.store.get_persona(new_default) and not dirty:
            self.load_persona(new_default)
            if sig[0] != prev_sig[0]:
                self._refresh_council_preset_card()
                self._refresh_addon_enabled_views(force_utility=False)
            self._last_external_sig = self._compute_external_sig()
            self._set_status(f"SYNCED (EXTERNAL) — 외부에서 '{new_default}' 활성화 감지")
        elif not default_changed and self.current_id and sig[2] != prev_sig[2] and not dirty:
            if self.store.get_persona(self.current_id):
                self.load_persona(self.current_id)
                if sig[0] != prev_sig[0]:
                    self._refresh_council_preset_card()
                    self._refresh_addon_enabled_views(force_utility=False)
                self._last_external_sig = self._compute_external_sig()
                self._set_status(f"SYNCED (EXTERNAL) — '{self.current_id}' 외부 변경 자동 반영")
        else:
            self._rebuild_sidebar_rows()
            self._refresh_visuals_tab()
            if sig[0] != prev_sig[0]:
                self._refresh_council_preset_card()
                self._refresh_addon_enabled_views(force_utility=False)
            if default_changed:
                self._set_status(
                    f"SYNCED (EXTERNAL) — 외부에서 '{new_default}' 활성화됨 (편집 중인 내용 유지)"
                )
        return True

    def _schedule_external_poll(self) -> None:
        if self._quitting:
            return
        if self._external_poll_id is not None:
            try:
                self.root.after_cancel(self._external_poll_id)
            except Exception:
                pass
            self._external_poll_id = None
        if self._catalog_warm_after_id is not None:
            try:
                self.root.after_cancel(self._catalog_warm_after_id)
            except Exception:
                pass
            self._catalog_warm_after_id = None
        delay_ms = 4000 if self._in_tray else 1500
        try:
            self._external_poll_id = self.root.after(delay_ms, self._on_external_poll_tick)
        except Exception:
            self._external_poll_id = None

    def _on_external_poll_tick(self) -> None:
        self._external_poll_id = None
        if self._quitting:
            return
        try:
            if not self.root.winfo_exists():
                return
        except Exception:
            return
        try:
            self.poll_external_changes()
        except Exception:
            pass
        self._schedule_external_poll()

    def quit_app(self, *, keep_daemon: bool = False) -> None:
        """Fully terminates Persona Studio, optionally leaving detached `loci-daemon` alive."""
        if self._quitting:
            return
        self._quitting = True
        self._keep_daemon_on_quit = bool(keep_daemon)
        if self._external_poll_id is not None:
            try:
                self.root.after_cancel(self._external_poll_id)
            except Exception:
                pass
            self._external_poll_id = None
        if self._catalog_warm_after_id is not None:
            try:
                self.root.after_cancel(self._catalog_warm_after_id)
            except Exception:
                pass
            self._catalog_warm_after_id = None
        if self._update_check_after_id is not None:
            try:
                self.root.after_cancel(self._update_check_after_id)
            except Exception:
                pass
            self._update_check_after_id = None
        self._stop_local_hub(stop_daemon=not self._keep_daemon_on_quit)
        if self.portrait_card is not None:
            try:
                self.portrait_card.release_memory()
            except Exception:
                pass
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
        try:
            self.root.quit()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    # ── GitHub Update Check & Notification Modal ──────────────────────
    def _schedule_update_check(self, *, delay_ms: int = 21_600_000) -> None:
        if self._quitting or not self._check_updates_enabled:
            return
        if self._update_check_after_id is not None:
            try:
                self.root.after_cancel(self._update_check_after_id)
            except Exception:
                pass
            self._update_check_after_id = None
        try:
            self._update_check_after_id = self.root.after(max(100, int(delay_ms)), self._on_scheduled_update_check)
        except Exception:
            self._update_check_after_id = None

    def _on_scheduled_update_check(self) -> None:
        self._update_check_after_id = None
        if self._quitting or not self._check_updates_enabled:
            return
        if not self.studio_settings.get("auto_check_updates", True):
            return
        self.check_for_updates_async(force=False, silent=True)
        # Re-check periodically every 6 hours while Studio stays resident in tray
        self._schedule_update_check(delay_ms=21_600_000)

    def _apply_update_result_ui(
        self,
        result: Optional[UpdateCheckResult],
        *,
        notify_tray: bool = True,
        update_status: bool = True,
    ) -> None:
        if self._quitting:
            return
        self._latest_update_result = result
        cur_tag = format_version_tag(self.update_checker.current_version)
        if self.version_pill is not None:
            try:
                if self.version_pill.winfo_exists():
                    if result is not None and result.should_notify:
                        lat_tag = format_version_tag(result.latest_version)
                        self.version_pill.set_text(
                            f"↑ {lat_tag} 업데이트",
                            fg=VoltTheme.WARN,
                            border=VoltTheme.WARN,
                            dot_color=VoltTheme.WARN,
                        )
                    else:
                        self.version_pill.set_text(
                            cur_tag,
                            fg=VoltTheme.MUTE,
                            border=VoltTheme.HAIRLINE,
                            dot_color="",
                        )
            except Exception:
                pass

        if result is None:
            return
        if result.should_notify:
            lat_tag = format_version_tag(result.latest_version)
            if update_status:
                self._set_status(
                    f"UPDATE — GitHub 최신 버전 {lat_tag} 감지됨 (현재 {cur_tag} · 상단 버전 칩을 클릭해 확인하십시오.)"
                )
            if (
                notify_tray
                and self._in_tray
                and self._tray is not None
                and hasattr(self._tray, "show_balloon")
                and self._notified_update_version != result.latest_version
            ):
                self._notified_update_version = result.latest_version
                self._tray.show_balloon(
                    "Method of Loci 업데이트 알림",
                    f"새 버전 {lat_tag}가 GitHub에 공개되었습니다. (현재 {cur_tag})",
                )

    def check_for_updates_async(
        self,
        *,
        force: bool = False,
        silent: bool = True,
        on_complete: Optional[Callable[[UpdateCheckResult], None]] = None,
    ) -> bool:
        """Runs a non-blocking GitHub release/tag check on a daemon thread."""
        if self._quitting or self._update_check_in_flight:
            return False
        self._update_check_in_flight = True

        def _worker() -> None:
            try:
                res = self.update_checker.check(force=force)
            except Exception as exc:
                res = UpdateCheckResult(
                    status="error",
                    current_version=self.update_checker.current_version,
                    release_url=default_releases_url(self.update_checker.repo),
                    source="error",
                    error=f"업데이트 확인 예외 ({type(exc).__name__})",
                    repo=self.update_checker.repo,
                )

            def _finish() -> None:
                self._update_check_in_flight = False
                if self._quitting:
                    return
                self._apply_update_result_ui(res, notify_tray=True, update_status=not silent or res.should_notify)
                if not silent and not res.should_notify:
                    cur_tag = format_version_tag(res.current_version)
                    if res.status == "error":
                        self._set_status(f"UPDATE — {res.error}")
                    elif res.is_skipped:
                        self._set_status(
                            f"UPDATE — {format_version_tag(res.latest_version)} 버전은 건너뛰기 상태입니다 (현재 {cur_tag})."
                        )
                    else:
                        self._set_status(f"UPDATE — 최신 버전입니다 ({cur_tag}).")
                if on_complete is not None:
                    try:
                        on_complete(res)
                    except Exception:
                        pass

            self._schedule_ui(_finish)

        threading.Thread(target=_worker, name="loci-update-check", daemon=True).start()
        return True

    def _open_update_release_url(self, url: Optional[str] = None) -> bool:
        target = str(url or "").strip()
        if not is_safe_github_url(target):
            target = default_releases_url(self.update_checker.repo)
        if not is_safe_github_url(target):
            return False
        opened = False
        last_err: Optional[Exception] = None
        try:
            opened = bool(webbrowser.open(target, new=2))
        except Exception as exc:
            last_err = exc
        if not opened and IS_WINDOWS and hasattr(os, "startfile"):
            try:
                os.startfile(target)  # type: ignore[attr-defined]
                opened = True
            except Exception as exc:
                last_err = exc
        if opened:
            self._set_status(f"UPDATE — 브라우저에서 {target} 열기 완료")
            return True
        msg = f"기본 브라우저로 링크를 열지 못했습니다.\n\n{target}"
        if last_err is not None:
            msg += f"\n\n원인: {last_err}"
        self._set_status(f"UPDATE — 브라우저 열기 실패 ({target})")
        self._volt_alert("브라우저 열기 실패", msg, eyebrow="E R R O R", tone="danger")
        return False

    def _open_update_modal(self) -> tk.Toplevel:
        win, body = self._create_volt_dialog(
            "Method of Loci — GitHub 업데이트 확인",
            580,
            490,
            accent=VoltTheme.PRIMARY,
        )
        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()

        hdr = tk.Frame(body, bg=VoltTheme.CANVAS)
        hdr.pack(fill=tk.X)
        hdr_left = tk.Frame(hdr, bg=VoltTheme.CANVAS)
        hdr_left.pack(side=tk.LEFT)
        tk.Label(
            hdr_left,
            text="U P D A T E   C E N T E R",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.PRIMARY,
            font=self.f_eyebrow,
        ).pack(anchor="w")
        tk.Label(
            hdr_left,
            text="GitHub 버전 확인 · 릴리스 안내",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK_STRONG,
            font=self.f_section,
        ).pack(anchor="w", pady=(4, 0))

        state_pill = VoltPill(
            hdr,
            text="확인 중...",
            font=self.f_mono_sm,
            fg=VoltTheme.MUTE,
            border=VoltTheme.HAIRLINE,
            canvas_bg=VoltTheme.CANVAS,
        )
        state_pill.pack(side=tk.RIGHT, anchor="n", pady=(6, 0))

        DashedDivider(body).pack(fill=tk.X, pady=(12, 12))

        card = tk.Frame(
            body,
            bg=VoltTheme.CANVAS_SOFT,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=16,
            pady=12,
        )
        card.pack(fill=tk.X, pady=(0, 12))

        var_cur = tk.StringVar(value=format_version_tag(self.update_checker.current_version))
        var_latest = tk.StringVar(value="-")
        var_repo_link = tk.StringVar(value=f"github.com/{self.update_checker.repo}")
        var_meta_suffix = tk.StringVar(value="")
        modal_state: Dict[str, Any] = {
            "result": self._latest_update_result,
            "repo": normalize_github_repo(self.update_checker.repo),
        }

        row_ver = tk.Frame(card, bg=VoltTheme.CANVAS_SOFT)
        row_ver.pack(fill=tk.X)
        col_cur = tk.Frame(row_ver, bg=VoltTheme.CANVAS_SOFT)
        col_cur.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(col_cur, text="CURRENT LOCAL", bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.MUTE, font=self.f_eyebrow).pack(
            anchor="w"
        )
        tk.Label(col_cur, textvariable=var_cur, bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.INK_STRONG, font=self.f_display).pack(
            anchor="w", pady=(2, 0)
        )

        col_lat = tk.Frame(row_ver, bg=VoltTheme.CANVAS_SOFT)
        col_lat.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(col_lat, text="GITHUB LATEST", bg=VoltTheme.CANVAS_SOFT, fg=VoltTheme.MUTE, font=self.f_eyebrow).pack(
            anchor="w"
        )
        lbl_latest = tk.Label(
            col_lat,
            textvariable=var_latest,
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.PRIMARY_SOFT,
            font=self.f_display,
        )
        lbl_latest.pack(anchor="w", pady=(2, 0))

        meta_row = tk.Frame(card, bg=VoltTheme.CANVAS_SOFT)
        meta_row.pack(fill=tk.X, pady=(8, 0))
        tk.Label(
            meta_row,
            text="저장소: ",
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.MUTE,
            font=self.f_mono_sm,
        ).pack(side=tk.LEFT)
        link_font = tkfont.Font(font=self.f_mono_sm)
        link_font.configure(underline=True)

        def _open_repo_home() -> None:
            repo_slug = normalize_github_repo(modal_state.get("repo") or self.update_checker.repo)
            self._open_update_release_url(f"https://github.com/{repo_slug}")

        lbl_repo_link = tk.Label(
            meta_row,
            textvariable=var_repo_link,
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.PRIMARY_SOFT,
            font=link_font,
            cursor="hand2",
            anchor="w",
        )
        lbl_repo_link._font_ref = link_font  # type: ignore[attr-defined]
        lbl_repo_link.bind("<Button-1>", lambda _e: _open_repo_home())
        lbl_repo_link.bind("<Enter>", lambda _e: lbl_repo_link.configure(fg=VoltTheme.PRIMARY))
        lbl_repo_link.bind("<Leave>", lambda _e: lbl_repo_link.configure(fg=VoltTheme.PRIMARY_SOFT))
        lbl_repo_link.pack(side=tk.LEFT)

        tk.Label(
            meta_row,
            textvariable=var_meta_suffix,
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.MUTE,
            font=self.f_mono_sm,
            anchor="w",
        ).pack(side=tk.LEFT)

        tk.Label(
            body,
            text="R E L E A S E   N O T E S",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(anchor="w", pady=(0, 6))

        # Pack button bar BEFORE the expandable notes editor so high-DPI fonts never clip buttons.
        btn_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        btn_row.pack(side=tk.BOTTOM, fill=tk.X, pady=(12, 0))

        skip_host = tk.Frame(btn_row, bg=VoltTheme.CANVAS)
        skip_host.pack(side=tk.LEFT)

        txt_notes = self._make_code_editor(body, height=8, font=self.f_body)
        txt_notes.configure(state=tk.DISABLED)

        def _render_result(res: Optional[UpdateCheckResult]) -> None:
            if not win.winfo_exists():
                return
            modal_state["result"] = res
            for ch in skip_host.winfo_children():
                ch.destroy()

            if res is None:
                modal_state["repo"] = normalize_github_repo(self.update_checker.repo)
                var_repo_link.set(f"github.com/{modal_state['repo']}")
                var_meta_suffix.set("")
                state_pill.set_text("조회 중...", fg=VoltTheme.MUTE, border=VoltTheme.HAIRLINE, dot_color="")
                var_latest.set("확인 중...")
                lbl_latest.configure(fg=VoltTheme.MUTE)
                notes_txt = "GitHub 저장소에서 최신 릴리스 정보를 조회하고 있습니다..."
            else:
                checked_str = ""
                if res.checked_at > 0:
                    try:
                        checked_str = datetime.fromtimestamp(res.checked_at).strftime("%Y-%m-%d %H:%M:%S")
                    except Exception:
                        checked_str = ""
                src_label = {
                    "github_release": "GitHub Release",
                    "github_tags": "GitHub Tag",
                    "cache": "로컬 캐시",
                    "error": "오프라인 / 오류",
                }.get(res.source, res.source or "-")
                repo_slug = normalize_github_repo(res.repo or self.update_checker.repo)
                modal_state["repo"] = repo_slug
                var_repo_link.set(f"github.com/{repo_slug}")
                suffix_parts = [f"출처: {src_label}"]
                if checked_str:
                    suffix_parts.append(f"확인: {checked_str}")
                var_meta_suffix.set(" · " + " · ".join(suffix_parts))

                if res.status == "error":
                    state_pill.set_text("확인 실패", fg=VoltTheme.DANGER_TEXT, border=VoltTheme.DANGER_BORDER, dot_color="")
                    var_latest.set("오류")
                    lbl_latest.configure(fg=VoltTheme.DANGER_TEXT)
                    notes_txt = f"{res.error}\n\n네트워크 연결을 확인한 뒤 [지금 다시 확인]을 눌러 재시도하십시오."
                elif res.is_update_available:
                    lat_tag = format_version_tag(res.latest_version)
                    var_latest.set(lat_tag)
                    if res.is_skipped:
                        state_pill.set_text("건너뜀", fg=VoltTheme.MUTE, border=VoltTheme.HAIRLINE, dot_color="")
                        lbl_latest.configure(fg=VoltTheme.BODY)
                        VoltButton(
                            skip_host,
                            text="건너뛰기 해제",
                            command=_unskip_current,
                            variant="ghost",
                            font=self.f_sm_bold,
                            padx=10,
                            pady=6,
                        ).pack(side=tk.LEFT)
                    else:
                        state_pill.set_text("업데이트 있음", fg=VoltTheme.WARN, border=VoltTheme.WARN, dot_color=VoltTheme.WARN)
                        lbl_latest.configure(fg=VoltTheme.WARN)
                        VoltButton(
                            skip_host,
                            text="이 버전 건너뛰기",
                            command=_skip_current,
                            variant="ghost",
                            font=self.f_sm_bold,
                            padx=10,
                            pady=6,
                        ).pack(side=tk.LEFT)
                    header = f"{res.release_name or lat_tag}"
                    if res.published_at:
                        header += f"  ({res.published_at[:10]})"
                    notes_txt = f"{header}\n\n{res.release_notes or '등록된 릴리스 노트가 없습니다.'}"
                else:
                    lat_tag = format_version_tag(res.latest_version or res.current_version)
                    var_latest.set(lat_tag)
                    state_pill.set_text("최신 버전", fg=VoltTheme.PRIMARY_SOFT, border=VoltTheme.PRIMARY, dot_color=VoltTheme.PRIMARY)
                    lbl_latest.configure(fg=VoltTheme.PRIMARY_SOFT)
                    notes_txt = (
                        f"현재 설치된 버전({format_version_tag(res.current_version)})이 GitHub 최신 버전과 일치합니다."
                        + (f"\n\n{res.release_notes}" if res.release_notes else "")
                    )

            txt_notes.configure(state=tk.NORMAL)
            txt_notes.delete("1.0", tk.END)
            txt_notes.insert("1.0", notes_txt)
            txt_notes.configure(state=tk.DISABLED)

        def _skip_current() -> None:
            res = modal_state.get("result")
            if res is None or not res.latest_version:
                return
            norm = self.update_checker.skip_version(res.latest_version)
            res.skipped_version = norm
            self._apply_update_result_ui(res, notify_tray=False, update_status=False)
            self._set_status(f"UPDATE — {format_version_tag(norm)} 알림 건너뛰기 설정됨")
            _render_result(res)

        def _unskip_current() -> None:
            res = modal_state.get("result")
            self.update_checker.clear_skipped_version()
            if res is not None:
                res.skipped_version = ""
                self._apply_update_result_ui(res, notify_tray=False, update_status=False)
                _render_result(res)

        def _trigger_recheck() -> None:
            state_pill.set_text("조회 중...", fg=VoltTheme.MUTE, border=VoltTheme.HAIRLINE, dot_color="")
            started = self.check_for_updates_async(force=True, silent=False, on_complete=_render_result)
            if not started and modal_state.get("result") is not None:
                _render_result(modal_state.get("result"))

        def _open_github() -> None:
            res = modal_state.get("result")
            url = res.release_url if res is not None else default_releases_url(self.update_checker.repo)
            self._open_update_release_url(url)

        VoltButton(
            btn_row,
            text="GitHub 열기",
            command=_open_github,
            variant="primary",
            font=self.f_sm_bold,
            padx=14,
            pady=6,
        ).pack(side=tk.RIGHT)
        VoltButton(
            btn_row,
            text="지금 다시 확인",
            command=_trigger_recheck,
            variant="outline",
            font=self.f_sm_bold,
            padx=12,
            pady=6,
        ).pack(side=tk.RIGHT, padx=(0, 8))
        VoltButton(
            btn_row,
            text="닫기",
            command=win.destroy,
            variant="outline",
            font=self.f_sm_bold,
            padx=12,
            pady=6,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        _render_result(self._latest_update_result)
        win.update_idletasks()
        max_w = max(620, win.winfo_screenwidth() - 80)
        max_h = max(490, win.winfo_screenheight() - 80)
        fit_w = min(max_w, max(620, win.winfo_reqwidth()))
        fit_h = min(max_h, max(490, win.winfo_reqheight()))
        _center_over_parent(win, self.root, fit_w, fit_h)
        if self._latest_update_result is None:
            win.after(20, _trigger_recheck)
        win.focus_force()
        return win

    def _open_system_settings_modal(self) -> tk.Toplevel:
        win, body = self._create_volt_dialog(
            "자동실행 및 저메모리 트레이 설정",
            620,
            600,
            accent=VoltTheme.PRIMARY,
        )
        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()

        tk.Label(
            body,
            text="S Y S T E M  ·  S T A R T U P  &  T R A Y",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.PRIMARY,
            font=self.f_eyebrow,
        ).pack(anchor="w")
        tk.Label(
            body,
            text="자동실행 및 저메모리 트레이 모드",
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.INK_STRONG,
            font=self.f_section,
        ).pack(anchor="w", pady=(4, 10))
        DashedDivider(body).pack(fill=tk.X, pady=(0, 12))

        startup_supported = self.startup_manager.supported
        var_startup = tk.BooleanVar(value=self.startup_manager.is_enabled() if startup_supported else False)
        var_start_in_tray = tk.BooleanVar(value=self.studio_settings.get("start_in_tray", True))
        var_min_tray = tk.BooleanVar(value=self.studio_settings.get("minimize_to_tray", True))
        var_close_tray = tk.BooleanVar(value=self.studio_settings.get("close_to_tray", True))
        var_auto_update = tk.BooleanVar(value=self.studio_settings.get("auto_check_updates", True))

        # Card 1: Windows Auto-Startup (winreg Run key)
        card_run = tk.Frame(
            body,
            bg=VoltTheme.CANVAS_SOFT,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=16,
            pady=12,
        )
        card_run.pack(fill=tk.X, pady=(0, 12))
        tk.Label(
            card_run,
            text="W I N D O W S   A U T O - S T A R T U P  ( H K C U \\ R U N )",
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(anchor="w", pady=(0, 8))

        VoltToggle(
            card_run,
            label="Windows 로그인 시 Persona Studio 자동실행" + ("" if startup_supported else " (Windows 전용)"),
            variable=var_startup,
            font=self.f_body_bold,
            bg=VoltTheme.CANVAS_SOFT,
            locked=not startup_supported,
        ).pack(anchor="w", pady=(0, 6))
        VoltToggle(
            card_run,
            label="자동실행 시 백그라운드 저메모리 트레이로 조용히 시작 (--tray)",
            variable=var_start_in_tray,
            font=self.f_sm,
            bg=VoltTheme.CANVAS_SOFT,
            locked=not startup_supported,
        ).pack(anchor="w", pady=(0, 8))

        cmd_preview_var = tk.StringVar()

        def _update_cmd_preview(*_args: Any) -> None:
            if not startup_supported:
                cmd_preview_var.set("현재 OS에서는 Windows Run 레지스트리가 비활성화됩니다.")
                return
            if var_startup.get():
                cmd = self.startup_manager.expected_command(start_in_tray=var_start_in_tray.get())
                cmd_preview_var.set(f"HKCU\\{RUN_REGISTRY_SUBKEY}\\{DEFAULT_STARTUP_VALUE_NAME}\n→ {cmd}")
            else:
                cmd_preview_var.set(f"미등록 — 저장 시 {DEFAULT_STARTUP_VALUE_NAME} 키를 제거합니다.")

        var_startup.trace_add("write", _update_cmd_preview)
        var_start_in_tray.trace_add("write", _update_cmd_preview)
        _update_cmd_preview()

        tk.Label(
            card_run,
            textvariable=cmd_preview_var,
            bg=VoltTheme.CANVAS,
            fg=VoltTheme.MUTE,
            font=self.f_mono_sm,
            justify=tk.LEFT,
            wraplength=516,
            anchor="w",
            padx=10,
            pady=6,
        ).pack(fill=tk.X)

        # Card 2: Low-Memory Tray Mode
        card_tray = tk.Frame(
            body,
            bg=VoltTheme.CANVAS_SOFT,
            highlightbackground=VoltTheme.HAIRLINE,
            highlightthickness=1,
            padx=16,
            pady=12,
        )
        card_tray.pack(fill=tk.X, pady=(0, 12))
        tk.Label(
            card_tray,
            text="L O W - M E M O R Y   T R A Y   M O D E",
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.MUTE,
            font=self.f_eyebrow,
        ).pack(anchor="w", pady=(0, 8))

        VoltToggle(
            card_tray,
            label="창 최소화 시 트레이로 숨기고 포트레이트 캐시 즉시 해제 (+ gc.collect)",
            variable=var_min_tray,
            font=self.f_sm,
            bg=VoltTheme.CANVAS_SOFT,
        ).pack(anchor="w", pady=(0, 6))
        VoltToggle(
            card_tray,
            label="창 닫기(X) 시 종료 대신 트레이로 유지 (완전 종료: 트레이 메뉴 또는 Ctrl+Q)",
            variable=var_close_tray,
            font=self.f_sm,
            bg=VoltTheme.CANVAS_SOFT,
        ).pack(anchor="w", pady=(0, 6))
        VoltToggle(
            card_tray,
            label=f"시작 시 GitHub 최신 버전 자동 확인 및 업데이트 알림 (현재 {format_version_tag(self.update_checker.current_version)})",
            variable=var_auto_update,
            font=self.f_sm,
            bg=VoltTheme.CANVAS_SOFT,
        ).pack(anchor="w", pady=(0, 10))

        mem_row = tk.Frame(card_tray, bg=VoltTheme.CANVAS_SOFT)
        mem_row.pack(fill=tk.X)
        mem_var = tk.StringVar()

        def _refresh_mem_label() -> None:
            stats = self.portrait_card.memory_stats() if self.portrait_card else {
                "cached_entries": 0,
                "cached_frames": 0,
            }
            rss_kb = get_process_rss_kb()
            rss_txt = f"{rss_kb / 1024.0:.1f} MB" if rss_kb is not None else "N/A"
            mem_var.set(
                f"워킹셋: {rss_txt} · 캐시 아바타 {stats['cached_entries']}개 ({stats['cached_frames']} frames)"
            )

        def _prune_cache_now() -> None:
            removed = self.portrait_card.prune_inactive_cache() if self.portrait_card else 0
            trim_process_memory()
            _refresh_mem_label()
            self._set_status(f"LOW-MEM — 비활성 아바타 캐시 {removed}프레임 해제 및 GC 완료")

        _refresh_mem_label()
        tk.Label(
            mem_row,
            textvariable=mem_var,
            bg=VoltTheme.CANVAS_SOFT,
            fg=VoltTheme.PRIMARY_SOFT,
            font=self.f_mono_sm,
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        VoltButton(
            mem_row,
            text="캐시 정리",
            command=_prune_cache_now,
            variant="outline",
            font=self.f_mono_sm,
            padx=10,
            pady=3,
            canvas_bg=VoltTheme.CANVAS_SOFT,
        ).pack(side=tk.RIGHT)

        def _save_system_settings() -> None:
            self._save_studio_settings(
                {
                    "minimize_to_tray": bool(var_min_tray.get()),
                    "close_to_tray": bool(var_close_tray.get()),
                    "start_in_tray": bool(var_start_in_tray.get()),
                    "auto_check_updates": bool(var_auto_update.get()),
                }
            )
            if bool(var_auto_update.get()) and self._check_updates_enabled:
                self._schedule_update_check(delay_ms=1000)
            elif self._update_check_after_id is not None:
                try:
                    self.root.after_cancel(self._update_check_after_id)
                except Exception:
                    pass
                self._update_check_after_id = None
            if startup_supported:
                try:
                    self.startup_manager.set_enabled(
                        bool(var_startup.get()),
                        start_in_tray=bool(var_start_in_tray.get()),
                    )
                except Exception as exc:
                    self._volt_alert("자동실행 저장 실패", str(exc), eyebrow="E R R O R", tone="danger")
                    return
            startup_lbl = "ON" if (startup_supported and var_startup.get()) else "OFF"
            self._set_status(f"SYSTEM — 자동실행 {startup_lbl} · 트레이 설정 저장 완료")
            win.destroy()

        btn_row = tk.Frame(body, bg=VoltTheme.CANVAS)
        btn_row.pack(fill=tk.X, pady=(8, 0))
        if self._can_use_tray():
            VoltButton(
                btn_row,
                text="지금 트레이로 숨기기",
                command=lambda: (win.destroy(), self.enter_tray_mode()),
                variant="outline",
                font=self.f_sm_bold,
                padx=12,
                pady=6,
            ).pack(side=tk.LEFT, padx=(0, 8))
        VoltButton(
            btn_row,
            text="완전 종료",
            command=lambda: (win.destroy(), self.quit_app()),
            variant="danger",
            font=self.f_sm_bold,
            padx=12,
            pady=6,
        ).pack(side=tk.LEFT)
        VoltButton(
            btn_row,
            text="저장",
            command=_save_system_settings,
            variant="primary",
            font=self.f_sm_bold,
            padx=18,
            pady=6,
        ).pack(side=tk.RIGHT)
        VoltButton(
            btn_row,
            text="취소",
            command=win.destroy,
            variant="outline",
            font=self.f_sm_bold,
            padx=14,
            pady=6,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        win.focus_force()
        return win


def parse_studio_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="persona_studio", add_help=True)
    parser.add_argument(
        "--tray",
        "--minimized",
        dest="tray",
        action="store_true",
        help="Start hidden in the low-memory system tray without decoding portraits.",
    )
    parser.add_argument(
        "--no-tray",
        dest="no_tray",
        action="store_true",
        help="Disable system tray integration and run as a regular desktop window.",
    )
    parser.add_argument(
        "--no-local-hub",
        dest="no_local_hub",
        action="store_true",
        help="Disable automatic persistent 127.0.0.1:8765 Local HTTP Hub hosting.",
    )
    parser.add_argument(
        "--no-update-check",
        dest="no_update_check",
        action="store_true",
        help="Disable automatic GitHub release/tag update checks on startup.",
    )
    return parser.parse_args(list(argv) if argv is not None else [])


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_studio_args(argv if argv is not None else sys.argv[1:])

    guard = SingleInstanceGuard()
    if IS_WINDOWS and not args.no_tray:
        if not guard.acquire():
            if not args.tray:
                guard.notify_existing()
            return 0

    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MethodOfLoci.PersonaStudio")
        except Exception:
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    try:
        root = tk.Tk()
        if args.tray and IS_WINDOWS and not args.no_tray:
            root.withdraw()
        PersonaStudioApp(
            root,
            enable_tray=IS_WINDOWS and not args.no_tray,
            start_in_tray=bool(args.tray),
            start_local_hub=not bool(args.no_local_hub),
            check_updates=not bool(args.no_update_check),
        )
        root.mainloop()
        return 0
    finally:
        guard.release()


if __name__ == "__main__":
    raise SystemExit(main())
