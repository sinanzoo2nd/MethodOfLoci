"""Multi-layer 2.5D puppet part extractor and underlayer inpainter for Persona Stage.

Slices a clean front-facing transparent RGBA anime portrait into layered PNG parts
(body with neck underfill, independent spring-physics twintails, face base with
inpainted sclera & mouth, foreground bangs, eye sclera clip masks, iris/pupil sprites,
eyelash arches, eyebrows, and expression mouths) plus a `puppet.json` rig manifest.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFilter


def _smooth_mask(mask: np.ndarray, blur_radius: float = 1.5) -> np.ndarray:
    """Converts a boolean or float [0..1] mask into a smooth anti-aliased float [0..1] mask."""
    u8 = np.clip(mask.astype(np.float32) * 255.0, 0, 255).astype(np.uint8)
    if blur_radius > 0:
        im = Image.fromarray(u8, mode="L").filter(ImageFilter.GaussianBlur(radius=blur_radius))
        return np.asarray(im, dtype=np.float32) / 255.0
    return u8.astype(np.float32) / 255.0


def _ellipse_mask(h: int, w: int, cx: float, cy: float, rx: float, ry: float) -> np.ndarray:
    yy, xx = np.ogrid[:h, :w]
    return (((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2) <= 1.0


def _poly_mask(h: int, w: int, pts: List[Tuple[float, float]], blur: float = 1.2) -> np.ndarray:
    im = Image.new("L", (w, h), 0)
    ImageDraw.Draw(im).polygon(pts, fill=255)
    if blur > 0:
        im = im.filter(ImageFilter.GaussianBlur(radius=blur))
    return np.asarray(im, dtype=np.float32) / 255.0


def _inpaint_region_from_ring(
    arr: np.ndarray,
    fill_mask: np.ndarray,
    *,
    ring_px: int = 8,
    blur_sigma: float = 10.0,
    exclude_mask: Optional[np.ndarray] = None,
) -> np.ndarray:
    """Smoothly inpaints `fill_mask` (bool) using surrounding valid pixels via normalized Gaussian blur."""
    out = arr.copy()
    valid = (~fill_mask) & (arr[:, :, 3] > 200)
    if exclude_mask is not None:
        valid = valid & (~exclude_mask)

    # Dilate fill_mask slightly to capture local ring color and avoid far-away bleed
    m_im = Image.fromarray((fill_mask.astype(np.uint8) * 255), mode="L")
    dilated = np.asarray(m_im.filter(ImageFilter.MaxFilter(size=ring_px * 2 + 1)), dtype=np.uint8) > 128
    sample_mask = valid & dilated
    if not np.any(sample_mask):
        sample_mask = valid

    # Smooth normalized convolution per RGB channel on bounding box only (fast!)
    ys, xs = np.where(dilated)
    if len(ys) == 0:
        return out
    pad = int(blur_sigma * 3) + 6
    y0, y1 = max(0, int(ys.min()) - pad), min(arr.shape[0], int(ys.max()) + pad + 1)
    x0, x1 = max(0, int(xs.min()) - pad), min(arr.shape[1], int(xs.max()) + pad + 1)

    sub_rgb = arr[y0:y1, x0:x1, :3].astype(np.float32)
    sub_w = sample_mask[y0:y1, x0:x1].astype(np.float32)
    sub_fill = fill_mask[y0:y1, x0:x1]

    w_im = Image.fromarray(np.clip(sub_w * 255.0, 0, 255).astype(np.uint8), mode="L").filter(
        ImageFilter.GaussianBlur(radius=blur_sigma)
    )
    w_blur = np.asarray(w_im, dtype=np.float32) / 255.0
    w_safe = np.maximum(w_blur, 1e-4)

    filled_rgb = np.zeros_like(sub_rgb)
    for c in range(3):
        ch_im = Image.fromarray(np.clip(sub_rgb[:, :, c] * sub_w, 0, 255).astype(np.uint8), mode="L").filter(
            ImageFilter.GaussianBlur(radius=blur_sigma)
        )
        ch_blur = np.asarray(ch_im, dtype=np.float32)
        filled_rgb[:, :, c] = np.clip(ch_blur / w_safe, 0, 255)

    # Soft blend edges of fill mask
    blend = _smooth_mask(sub_fill, blur_radius=1.5)[:, :, None]
    orig = out[y0:y1, x0:x1, :3].astype(np.float32)
    out[y0:y1, x0:x1, :3] = np.clip(orig * (1.0 - blend) + filled_rgb * blend, 0, 255).astype(np.uint8)
    out[y0:y1, x0:x1, 3] = np.where(sub_fill, 255, out[y0:y1, x0:x1, 3])
    return out


def _remove_small_islands(arr: np.ndarray, min_pixels: int = 400, alpha_thresh: int = 16) -> np.ndarray:
    """Zeroes out tiny disconnected alpha specks fast using 4x-downsampled connected components."""
    out = arr.copy()
    h, w = out.shape[:2]
    ds = 4
    h4, w4 = h // ds, w // ds
    small_a = out[: h4 * ds, : w4 * ds, 3].reshape(h4, ds, w4, ds).max(axis=(1, 3))
    fg = small_a >= alpha_thresh
    ys, xs = np.where(fg)
    if len(ys) == 0:
        return out
    sh, sw = fg.shape
    visited = np.zeros((sh, sw), dtype=bool)
    keep = np.zeros((sh, sw), dtype=bool)
    min_small = max(2, min_pixels // (ds * ds))

    for sy, sx in zip(ys, xs):
        if visited[sy, sx]:
            continue
        stack = [(int(sy), int(sx))]
        visited[sy, sx] = True
        comp: List[Tuple[int, int]] = []
        while stack:
            cy, cx = stack.pop()
            comp.append((cy, cx))
            if cy > 0 and fg[cy - 1, cx] and not visited[cy - 1, cx]:
                visited[cy - 1, cx] = True
                stack.append((cy - 1, cx))
            if cy + 1 < sh and fg[cy + 1, cx] and not visited[cy + 1, cx]:
                visited[cy + 1, cx] = True
                stack.append((cy + 1, cx))
            if cx > 0 and fg[cy, cx - 1] and not visited[cy, cx - 1]:
                visited[cy, cx - 1] = True
                stack.append((cy, cx - 1))
            if cx + 1 < sw and fg[cy, cx + 1] and not visited[cy, cx + 1]:
                visited[cy, cx + 1] = True
                stack.append((cy, cx + 1))
        if len(comp) >= min_small:
            for cy, cx in comp:
                keep[cy, cx] = True

    keep_up = np.asarray(
        Image.fromarray((keep.astype(np.uint8) * 255), mode="L")
        .filter(ImageFilter.MaxFilter(3))
        .resize((w, h), Image.Resampling.NEAREST),
        dtype=np.uint8,
    ) > 128
    out[:, :, 3] = np.where(keep_up, out[:, :, 3], 0)
    return out


def _extract_cropped_part(
    arr: np.ndarray,
    alpha_mask: np.ndarray,
    *,
    pad: int = 4,
) -> Tuple[Image.Image, Tuple[int, int, int, int]]:
    """Applies float [0..1] alpha_mask to RGBA array and returns tightly cropped PNG + (x, y, w, h)."""
    part = arr.copy()
    new_a = np.clip(part[:, :, 3].astype(np.float32) * np.clip(alpha_mask, 0.0, 1.0), 0, 255).astype(np.uint8)
    part[:, :, 3] = new_a
    ys, xs = np.where(new_a > 2)
    if len(ys) == 0:
        return Image.new("RGBA", (4, 4), (0, 0, 0, 0)), (0, 0, 4, 4)
    h, w = arr.shape[:2]
    x0 = max(0, int(xs.min()) - pad)
    y0 = max(0, int(ys.min()) - pad)
    x1 = min(w, int(xs.max()) + pad + 1)
    y1 = min(h, int(ys.max()) + pad + 1)
    cropped = Image.fromarray(part[y0:y1, x0:x1], mode="RGBA")
    return cropped, (x0, y0, x1 - x0, y1 - y0)


def _draw_mouth_variant(
    kind: str,
    width: int = 64,
    height: int = 44,
    line_rgba: Tuple[int, int, int, int] = (128, 66, 58, 255),
) -> Image.Image:
    """Renders crisp 4x-supersampled anime mouth sprites matching Angela's linework color."""
    ss = 4
    w, h = width * ss, height * ss
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    cx, cy = w // 2, h // 2

    if kind == "smile":
        # Cheerful confident gentle U-curve
        pts = []
        for i in range(25):
            t = (i / 24.0) * 2.0 - 1.0  # -1..1
            x = cx + t * 50
            y = cy - 6 + (1.0 - t * t) * 22
            pts.append((x, y))
        dr.line(pts, fill=line_rgba, width=10, joint="curve")
    elif kind == "smug":
        # Asymmetric smirk — Angela's signature confident grin
        pts = []
        for i in range(29):
            t = (i / 28.0) * 2.0 - 1.0
            x = cx + t * 56
            # Left side neutral, right corner pulled smoothly upward
            y = cy + 6 - (t * 14) - (max(0.0, t) ** 2) * 18 + (1.0 - t * t) * 8
            pts.append((x, y))
        dr.line(pts, fill=line_rgba, width=10, joint="curve")
    elif kind == "open":
        # Soft speaking / surprised open mouth with warm pink interior
        rx, ry = 34, 24
        bbox = [cx - rx, cy - ry, cx + rx, cy + ry]
        dr.pieslice(bbox, start=0, end=360, fill=(212, 108, 114, 240), outline=line_rgba, width=9)
        # Lighter tongue highlight at lower interior
        dr.ellipse([cx - 22, cy - 2, cx + 22, cy + 20], fill=(244, 160, 162, 230))
        # Subtle upper teeth edge
        dr.rectangle([cx - 20, cy - 18, cx + 20, cy - 10], fill=(255, 250, 250, 235))
        dr.arc(bbox, start=0, end=360, fill=line_rgba, width=9)
    elif kind == "annoyed":
        # Slight wavy/frowning pout
        pts = []
        for i in range(25):
            t = (i / 24.0) * 2.0 - 1.0
            x = cx + t * 44
            y = cy + 12 - (1.0 - t * t) * 16 + math.sin(t * math.pi * 2.0) * 3.5
            pts.append((x, y))
        dr.line(pts, fill=line_rgba, width=10, joint="curve")

    return im.resize((width, height), Image.Resampling.LANCZOS)


def _build_sclera_and_iris_masks(
    arr: np.ndarray,
    *,
    cx_eye: float,
    cy_eye: float,
    rx_eye: float,
    ry_eye: float,
    cx_iris: float,
    cy_iris: float,
    rx_iris: float,
    ry_iris: float,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Extracts (sclera_opening_mask, iris_mask, upper_lash_mask) for one anime eye."""
    h, w = arr.shape[:2]
    r = arr[:, :, 0].astype(np.float32)
    g = arr[:, :, 1].astype(np.float32)
    b = arr[:, :, 2].astype(np.float32)
    a = arr[:, :, 3].astype(np.float32)
    luma = 0.299 * r + 0.587 * g + 0.114 * b

    # 1. Eye bounding ROI
    roi = _ellipse_mask(h, w, cx_eye, cy_eye, rx_eye * 1.15, ry_eye * 1.15) & (a > 128)

    # 2. Iris: tight ellipse around the star-pupil iris, excluding pure skin outside and white sclera halo
    iris_ell = _ellipse_mask(h, w, cx_iris, cy_iris, rx_iris, ry_iris)
    inner_core = _ellipse_mask(h, w, cx_iris, cy_iris, rx_iris * 0.84, ry_iris * 0.84)
    outer_ring = iris_ell & (~inner_core)
    is_white_halo = outer_ring & (luma > 215) & (np.abs(r - b) < 16)
    is_cyan_or_star = (b > r + 10) | ((r > 180) & (g > 180) & (b < 185)) | (luma < 120)
    yy, _xx = np.ogrid[:h, :w]
    below_lash = yy >= (cy_iris - ry_iris + 1)
    iris_raw = iris_ell & below_lash & (inner_core | is_cyan_or_star) & (~is_white_halo) & (a > 128)

    # 3. Upper lash arch: dark brow-brown/navy lash line in upper half of eye, strictly excluding
    #    the iris outer rim below the arch (`y >= cy_eye - 20` across iris width) and red streak tip.
    lash_roi = (
        _ellipse_mask(h, w, cx_eye, cy_eye - 18, rx_eye * 1.38, ry_eye * 0.90)
        & (yy >= cy_eye - 44)
        & (yy <= cy_eye - 4)
    )
    _yy_grid, xx_grid = np.ogrid[:h, :w]
    iris_rim_excl = (
        _ellipse_mask(h, w, cx_iris, cy_iris + 6.0, rx_iris * 1.25, ry_iris * 1.15)
        | ((xx_grid >= cx_iris - 29.0) & (xx_grid <= cx_iris + 29.0) & (yy >= cy_eye - 20.0))
    )
    is_red_streak = (r > 170) & ((r - g) > 45)
    is_dark_lash = (luma < 152) & (b < r + 26) & (~is_red_streak) & (a > 128)
    lash_raw = lash_roi & is_dark_lash & (~iris_rim_excl)
    # Close tiny bright highlight holes inside the upper eyelash arch
    la_im = Image.fromarray((lash_raw.astype(np.uint8) * 255), mode="L")
    la_im = la_im.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.MinFilter(7))
    lash_mask = (np.asarray(la_im, dtype=np.uint8) > 128) & lash_roi & (~iris_rim_excl) & (~is_red_streak)

    # 4. Sclera opening: bright white/cool-white sclera + iris region, clipped cleanly under lash arch
    is_sclera_px = (
        roi
        & (luma > 185)
        & ((r - b) < 22)  # sclera is white/cool-gray, whereas cheek skin is warm pink (r - b >= 18..40)
        & (yy >= cy_eye - ry_eye * 0.92)
        & (yy <= cy_eye + ry_eye * 0.96)
    )
    sclera_raw = (is_sclera_px | iris_raw) & (~lash_mask)

    # Clean tiny noise in sclera with open/close morphology
    sc_im = Image.fromarray((sclera_raw.astype(np.uint8) * 255), mode="L")
    sc_im = sc_im.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
    sclera_clean = (np.asarray(sc_im, dtype=np.uint8) > 128) & _ellipse_mask(
        h, w, cx_eye, cy_eye + 2, rx_eye * 1.04, ry_eye * 1.02
    )
    # Ensure iris stays inside sclera clip
    sclera_clean = sclera_clean | iris_raw

    return sclera_clean, iris_raw, lash_mask


def _find_best_shift(
    ref_rgb: np.ndarray,
    cand_rgb: np.ndarray,
    mask: np.ndarray,
    max_shift: int = 5,
) -> Tuple[int, int]:
    """Finds integer (dx, dy) minimizing L1 error between cand_rgb shifted by (dx, dy) and ref_rgb on mask."""
    h, w = ref_rgb.shape[:2]
    ref_f = ref_rgb.astype(np.float32)
    cand_f = cand_rgb.astype(np.float32)
    best_err = float("inf")
    best_shift = (0, 0)
    # 2x downsample for ultra-fast, noise-resilient alignment search
    ref_s = ref_f[::2, ::2]
    cand_s = cand_f[::2, ::2]
    mask_s = mask[::2, ::2]
    sh, sw = ref_s.shape[:2]
    for dy in range(-max_shift, max_shift + 1):
        for dx in range(-max_shift, max_shift + 1):
            y0_r = max(0, dy)
            y1_r = min(sh, sh + dy)
            x0_r = max(0, dx)
            x1_r = min(sw, sw + dx)
            m = mask_s[y0_r:y1_r, x0_r:x1_r]
            cnt = int(m.sum())
            if cnt < 20:
                continue
            r_patch = ref_s[y0_r:y1_r, x0_r:x1_r]
            c_patch = cand_s[y0_r - dy : y1_r - dy, x0_r - dx : x1_r - dx]
            err = float(np.abs(r_patch[m] - c_patch[m]).mean())
            if err < best_err:
                best_err = err
                best_shift = (dx * 2, dy * 2)
    # Fine +-1px refinement at full resolution
    cx0, cy0 = best_shift
    best_fine = float("inf")
    final_shift = (cx0, cy0)
    for dy in range(cy0 - 1, cy0 + 2):
        for dx in range(cx0 - 1, cx0 + 2):
            y0_r = max(0, dy)
            y1_r = min(h, h + dy)
            x0_r = max(0, dx)
            x1_r = min(w, w + dx)
            m = mask[y0_r:y1_r, x0_r:x1_r]
            if int(m.sum()) < 40:
                continue
            err = float(np.abs(ref_f[y0_r:y1_r, x0_r:x1_r][m] - cand_f[y0_r - dy : y1_r - dy, x0_r - dx : x1_r - dx][m]).mean())
            if err < best_fine:
                best_fine = err
                final_shift = (dx, dy)
    return final_shift


def _shift_image_array(arr: np.ndarray, dx: int, dy: int, fill_val: int = 255) -> np.ndarray:
    """Shifts HxWxC array by (dx, dy) pixels, padding exposed borders with fill_val."""
    if dx == 0 and dy == 0:
        return arr.copy()
    out = np.full_like(arr, fill_val)
    h, w = arr.shape[:2]
    y0_d = max(0, dy)
    y1_d = min(h, h + dy)
    x0_d = max(0, dx)
    x1_d = min(w, w + dx)
    if y1_d > y0_d and x1_d > x0_d:
        out[y0_d:y1_d, x0_d:x1_d] = arr[y0_d - dy : y1_d - dy, x0_d - dx : x1_d - dx]
    return out


def _remove_white_background_flood(
    rgb: np.ndarray,
    *,
    seed_bottom: bool = False,
    extra_seed_boxes: Optional[List[Tuple[int, int, int, int]]] = None,
) -> np.ndarray:
    """Removes solid white outer background (and optional interior pure-white hole boxes) via BFS flood-fill."""
    h, w = rgb.shape[:2]
    r = rgb[:, :, 0].astype(np.int16)
    g = rgb[:, :, 1].astype(np.int16)
    b = rgb[:, :, 2].astype(np.int16)
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    is_white = (min_c >= 232) & ((max_c - min_c) <= 22)

    bg = np.zeros((h, w), dtype=bool)
    stack: List[Tuple[int, int]] = []
    for x in range(w):
        if is_white[0, x] and not bg[0, x]:
            bg[0, x] = True
            stack.append((0, x))
        if seed_bottom and is_white[h - 1, x] and not bg[h - 1, x]:
            bg[h - 1, x] = True
            stack.append((h - 1, x))
    for y in range(h):
        if is_white[y, 0] and not bg[y, 0]:
            bg[y, 0] = True
            stack.append((y, 0))
        if is_white[y, w - 1] and not bg[y, w - 1]:
            bg[y, w - 1] = True
            stack.append((y, w - 1))

    if extra_seed_boxes:
        is_pure_white = (min_c >= 246) & ((max_c - min_c) <= 10)
        for bx0, by0, bx1, by1 in extra_seed_boxes:
            sy0, sy1 = max(0, by0), min(h, by1)
            sx0, sx1 = max(0, bx0), min(w, bx1)
            ys_b, xs_b = np.where(is_pure_white[sy0:sy1, sx0:sx1])
            for ly, lx in zip(ys_b, xs_b):
                gy, gx = int(sy0 + ly), int(sx0 + lx)
                if not bg[gy, gx]:
                    bg[gy, gx] = True
                    stack.append((gy, gx))

    while stack:
        cy, cx = stack.pop()
        if cy > 0 and is_white[cy - 1, cx] and not bg[cy - 1, cx]:
            bg[cy - 1, cx] = True
            stack.append((cy - 1, cx))
        if cy + 1 < h and is_white[cy + 1, cx] and not bg[cy + 1, cx]:
            bg[cy + 1, cx] = True
            stack.append((cy + 1, cx))
        if cx > 0 and is_white[cy, cx - 1] and not bg[cy, cx - 1]:
            bg[cy, cx - 1] = True
            stack.append((cy, cx - 1))
        if cx + 1 < w and is_white[cy, cx + 1] and not bg[cy, cx + 1]:
            bg[cy, cx + 1] = True
            stack.append((cy, cx + 1))

    fg = ~bg
    # Soft 1px edge anti-aliasing + light white fringe suppression on outer rim
    fg_u8 = (fg.astype(np.uint8) * 255)
    eroded = np.asarray(Image.fromarray(fg_u8, mode="L").filter(ImageFilter.MinFilter(3)), dtype=np.uint8) > 128
    border = fg & (~eroded)
    alpha = fg.astype(np.float32)
    luma = (0.299 * r + 0.587 * g + 0.114 * b)
    # Softly fade pale white fringe pixels right on the 1px outer silhouette
    fringe = border & (luma > 210)
    alpha[fringe] = np.clip((248.0 - luma[fringe]) / 45.0, 0.0, 1.0)
    alpha_smooth = _smooth_mask(alpha, blur_radius=0.5)

    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[:, :, :3] = rgb
    rgba[:, :, 3] = np.clip(alpha_smooth * 255.0, 0, 255).astype(np.uint8)
    return rgba


def _find_source_image(sources_dir: Path, stem: str) -> Optional[Path]:
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        cand = sources_dir / f"{stem}{ext}"
        if cand.is_file():
            return cand
    return None


def build_angela_puppet(
    source_png: Path | str,
    output_dir: Path | str,
    sources_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Extracts Angela's 2048x2048 RGBA standing art + optional expression/pose packs into a v2 2.5D puppet bundle."""
    src_path = Path(source_png)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    src_pack_dir = Path(sources_dir) if sources_dir else (out_dir.parent / "puppet_sources")

    im = Image.open(src_path).convert("RGBA")
    arr = np.asarray(im, dtype=np.uint8)
    h, w = arr.shape[:2]
    if (w, h) != (2048, 2048):
        im = im.resize((2048, 2048), Image.Resampling.LANCZOS)
        arr = np.asarray(im, dtype=np.uint8)
        h, w = 2048, 2048

    yy, xx = np.ogrid[:h, :w]

    # ------------------------------------------------------------------
    # 1. Separate Left & Right Twintails (child of head, behind ribbons!)
    # ------------------------------------------------------------------
    # Keep mint ribbons 100% intact on `head_base` so they naturally mask the twintail roots.
    # Detect mint ribbon pixels (strong green+blue, low red) so twintail never steals ribbon pixels!
    ar = arr[:, :, 0].astype(np.float32)
    ag = arr[:, :, 1].astype(np.float32)
    ab = arr[:, :, 2].astype(np.float32)
    aa = arr[:, :, 3].astype(np.float32)
    is_mint_ribbon = (aa > 100) & (ag > ar + 45) & (ab > ar + 30) & (yy >= 210) & (yy <= 385)
    # Fast ROI-only dilation by 4px to preserve dark outline of mint ribbons on head_base
    ribbon_keep = np.zeros((h, w), dtype=bool)
    rib_roi = Image.fromarray((is_mint_ribbon[200:400, 750:1360].astype(np.uint8) * 255), mode="L").filter(
        ImageFilter.MaxFilter(9)
    )
    ribbon_keep[200:400, 750:1360] = np.asarray(rib_roi, dtype=np.uint8) > 128

    # Left & right twintail regions include the hanging pink tips tucked behind ears, exclude ears/side-locks
    twintail_l_poly = [
        (740, 270),
        (885, 295),
        (900, 355),
        (890, 445),
        (886, 535),
        (922, 585),
        (934, 652),
        (740, 660),
    ]
    twintail_r_poly = [
        (1380, 270),
        (1235, 295),
        (1216, 355),
        (1226, 445),
        (1230, 535),
        (1194, 585),
        (1182, 652),
        (1380, 660),
    ]
    raw_tw_l = (_poly_mask(h, w, twintail_l_poly, blur=0.0) > 0.5) & (~ribbon_keep)
    raw_tw_r = (_poly_mask(h, w, twintail_r_poly, blur=0.0) > 0.5) & (~ribbon_keep)
    mask_tw_l = _smooth_mask(raw_tw_l, blur_radius=1.2)
    mask_tw_r = _smooth_mask(raw_tw_r, blur_radius=1.2)

    # Extend twintail root behind the mint ribbon using destination-over alpha compositing so zero white seam appears!
    def _build_twintail_with_root(mask_f: np.ndarray, root_cx: int, root_cy: int, sample_x: int) -> Tuple[Image.Image, Tuple[int, int, int, int]]:
        tw_arr = arr.copy()
        tw_arr[:, :, 3] = np.clip(tw_arr[:, :, 3].astype(np.float32) * mask_f, 0, 255).astype(np.uint8)
        hair_sample = arr[root_cy + 36 : root_cy + 60, sample_x - 10 : sample_x + 10, :3]
        hair_rgb = np.array([float(hair_sample[:, :, c].mean()) for c in range(3)], dtype=np.float32)

        root_ell = _ellipse_mask(h, w, float(root_cx), float(root_cy), 38.0, 36.0)
        bg_a = _smooth_mask(root_ell, blur_radius=2.5)
        fg_a = tw_arr[:, :, 3].astype(np.float32) / 255.0
        out_a = fg_a + bg_a * (1.0 - fg_a)
        safe_a = np.maximum(out_a, 1e-5)

        for c in range(3):
            fg_c = tw_arr[:, :, c].astype(np.float32)
            out_c = (fg_c * fg_a + hair_rgb[c] * bg_a * (1.0 - fg_a)) / safe_a
            tw_arr[:, :, c] = np.clip(out_c, 0, 255).astype(np.uint8)
        tw_arr[:, :, 3] = np.clip(out_a * 255.0, 0, 255).astype(np.uint8)
        tw_arr = _remove_small_islands(tw_arr, min_pixels=180)
        return _extract_cropped_part(tw_arr, np.ones((h, w), dtype=np.float32))

    tw_l_img, tw_l_box = _build_twintail_with_root(mask_tw_l, 878, 344, 838)
    tw_r_img, tw_r_box = _build_twintail_with_root(mask_tw_r, 1236, 344, 1276)

    # Remaining non-twintail image (ribbons stay 100% on head!)
    mask_no_tw = np.clip(1.0 - mask_tw_l - mask_tw_r, 0.0, 1.0)

    # ------------------------------------------------------------------
    # 2. Separate Head vs Body cleanly along the chin & side-lock tips (zero collar bleed)
    # ------------------------------------------------------------------
    head_poly = [
        (850, 175),
        (1268, 175),
        (1268, 636),
        (1148, 636),
        (1134, 598),
        (1098, 608),
        (1078, 616),
        (1058, 619),
        (1038, 616),
        (1018, 608),
        (982, 598),
        (968, 636),
        (850, 636),
    ]
    mask_head = _poly_mask(h, w, head_poly, blur=1.0) * mask_no_tw
    mask_body = np.clip(mask_no_tw - mask_head, 0.0, 1.0)

    # Build body image with upward neck underfill (30px above chin) so head tilt never shows a gap!
    body_arr = arr.copy()
    body_arr[:, :, 3] = np.clip(body_arr[:, :, 3].astype(np.float32) * mask_body, 0, 255).astype(np.uint8)
    neck_x0, neck_x1 = 1022, 1095
    neck_sample_row = arr[624:632, neck_x0:neck_x1, :].mean(axis=0).astype(np.uint8)
    for ny in range(586, 624):
        for nx_i in range(neck_x1 - neck_x0):
            nx = neck_x0 + nx_i
            if body_arr[ny, nx, 3] < 240:
                fade = min(1.0, (ny - 586) / 10.0)
                if neck_sample_row[nx_i, 3] > 200:
                    body_arr[ny, nx, :3] = neck_sample_row[nx_i, :3]
                    body_arr[ny, nx, 3] = max(body_arr[ny, nx, 3], int(255 * fade))

    body_arr = _remove_small_islands(body_arr, min_pixels=600)
    body_img, body_box = _extract_cropped_part(body_arr, np.ones((h, w), dtype=np.float32))

    # ------------------------------------------------------------------
    # 3. Extract Eye Sclera Masks, Star Irises, Eyelashes, and Solid Bangs
    # ------------------------------------------------------------------
    head_raw = arr.copy()
    head_raw[:, :, 3] = np.clip(head_raw[:, :, 3].astype(np.float32) * mask_head, 0, 255).astype(np.uint8)

    sclera_l, iris_l, lash_l = _build_sclera_and_iris_masks(
        head_raw,
        cx_eye=981.0,
        cy_eye=498.0,
        rx_eye=38.0,
        ry_eye=29.0,
        cx_iris=989.0,
        cy_iris=498.0,
        rx_iris=26.8,
        ry_iris=28.5,
    )
    sclera_r, iris_r, lash_r = _build_sclera_and_iris_masks(
        head_raw,
        cx_eye=1133.0,
        cy_eye=498.0,
        rx_eye=38.0,
        ry_eye=29.0,
        cx_iris=1124.0,
        cy_iris=498.0,
        rx_iris=26.8,
        ry_iris=28.5,
    )

    def _mask_to_shaded_sclera_rgba(bool_mask: np.ndarray, cy_e: float, ry_e: float) -> np.ndarray:
        m = _smooth_mask(bool_mask, blur_radius=1.0)
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        t = np.clip((yy.astype(np.float32) - (cy_e - ry_e)) / (ry_e * 2.0), 0.0, 1.0)
        s = np.sqrt(t)
        rgba[:, :, 0] = np.clip(214 + 40 * s, 0, 255).astype(np.uint8)
        rgba[:, :, 1] = np.clip(212 + 40 * s, 0, 255).astype(np.uint8)
        rgba[:, :, 2] = np.clip(232 + 22 * s, 0, 255).astype(np.uint8)
        rgba[:, :, 3] = np.clip(m * 255.0, 0, 255).astype(np.uint8)
        return rgba

    sclera_l_img, sclera_l_box = _extract_cropped_part(
        _mask_to_shaded_sclera_rgba(sclera_l, 498.0, 29.0), np.ones((h, w), dtype=np.float32)
    )
    sclera_r_img, sclera_r_box = _extract_cropped_part(
        _mask_to_shaded_sclera_rgba(sclera_r, 498.0, 29.0), np.ones((h, w), dtype=np.float32)
    )

    iris_l_img, iris_l_box = _extract_cropped_part(head_raw, _smooth_mask(iris_l, blur_radius=0.7))
    iris_r_img, iris_r_box = _extract_cropped_part(head_raw, _smooth_mask(iris_r, blur_radius=0.7))

    lash_l_img, lash_l_box = _extract_cropped_part(head_raw, _smooth_mask(lash_l, blur_radius=0.8))
    lash_r_img, lash_r_box = _extract_cropped_part(head_raw, _smooth_mask(lash_r, blur_radius=0.8))

    # Foreground hair-only bangs: keep blonde strands, hair specular highlights, and red streak,
    # while making forehead skin & eyebrows completely transparent so parallax never doubles eyebrows!
    hr = head_raw[:, :, 0].astype(np.float32)
    hg = head_raw[:, :, 1].astype(np.float32)
    hb = head_raw[:, :, 2].astype(np.float32)
    ha = head_raw[:, :, 3].astype(np.float32)

    bangs_poly = [
        (940, 320),
        (1176, 320),
        (1176, 444),
        (1120, 444),
        (1104, 456),
        (1088, 458),
        (1058, 464),
        (1025, 462),
        (1018, 474),
        (1004, 470),
        (992, 454),
        (940, 444),
    ]
    bangs_region = (_poly_mask(h, w, bangs_poly, blur=0.0) > 0.5) & (ha > 128)
    # Forehead skin is warm pale pink-white ONLY inside the two narrow side forehead gaps around eyebrows!
    gap_l = (xx >= 942) & (xx <= 1004) & (yy >= 368) & (yy <= 452)
    gap_r = (xx >= 1094) & (xx <= 1152) & (yy >= 368) & (yy <= 452)
    is_forehead_skin = (gap_l | gap_r) & (hr > 220) & (hg > 188) & (hb > 182)
    # Eyebrow lines sit inside two small arcs in those gaps
    brow_l_roi = _ellipse_mask(h, w, 976.0, 413.0, 26.0, 11.0)
    brow_r_roi = _ellipse_mask(h, w, 1112.0, 413.0, 26.0, 11.0)
    is_brow_px = (brow_l_roi | brow_r_roi) & (hr < 240) & (hg < 175) & ((hr - hb) > 25)
    is_hair_px = (
        ((hr - hb) > 42)  # golden blonde & orange-brown hair lines
        | ((hr > 175) & ((hr - hg) > 42))  # signature red streak
        | ((yy < 410) & (hr > 225) & (hg > 210))  # upper hair glossy highlights
        | ((xx >= 1008) & (xx <= 1092))  # solid central bang lock
    )
    bangs_raw = bangs_region & is_hair_px & (~is_forehead_skin) & (~is_brow_px)
    # Smoothly fill tiny gaps inside hair strands via 5px closing
    bg_im = Image.fromarray((bangs_raw.astype(np.uint8) * 255), mode="L").filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
    bangs_mask = _smooth_mask((np.asarray(bg_im, dtype=np.uint8) > 128) & bangs_region & (~is_forehead_skin), blur_radius=0.8)
    bangs_img, bangs_box = _extract_cropped_part(head_raw, bangs_mask)

    # Extract neutral mouth directly from original art
    mouth_roi = _ellipse_mask(h, w, 1058.0, 574.0, 22.0, 11.0)
    is_mouth_px = mouth_roi & (ha > 128) & ((hr < 225) | (hg < 195))
    mouth_neutral_img, mouth_neutral_box = _extract_cropped_part(head_raw, _smooth_mask(is_mouth_px, blur_radius=0.7))

    # ------------------------------------------------------------------
    # 4. Inpaint `head_base.png`: cleanly fill BOTH eye sockets with smooth vertical
    #    forehead-to-cheek skin gradient (zero banding, zero dark holes, zero cyan bleed!)
    # ------------------------------------------------------------------
    head_base = head_raw.copy()

    # Sample pure upper-lid skin (nose bridge / upper lid) and lower-cheek skin
    top_skin = np.array([float(head_raw[468:482, 1044:1072, c].mean()) for c in range(3)], dtype=np.float32)
    bot_skin = np.array([float(head_raw[524:540, 1036:1080, c].mean()) for c in range(3)], dtype=np.float32)

    eye_full_l = sclera_l | iris_l | lash_l | _ellipse_mask(h, w, 976.0, 492.0, 52.0, 36.0)
    eye_full_r = sclera_r | iris_r | lash_r | _ellipse_mask(h, w, 1138.0, 492.0, 52.0, 36.0)
    eye_both = eye_full_l | eye_full_r
    eye_dil = np.asarray(
        Image.fromarray((eye_both.astype(np.uint8) * 255), mode="L").filter(ImageFilter.MaxFilter(5)),
        dtype=np.uint8,
    ) > 128
    # Keep foreground hair bangs and outer side-locks (strictly outside eye sockets so yellow star pupils are cleared!)
    is_side_hair = ((hr - hb) > 58) & ((xx < 936) | (xx > 1178))
    eye_inpaint_mask = eye_dil & (~(bangs_mask > 0.35)) & (~is_side_hair)
    eye_blend = _smooth_mask(eye_inpaint_mask, blur_radius=4.0)[:, :, None]

    # Build smooth vertical skin gradient across eye socket y=455..535
    grad_t = np.clip((yy.astype(np.float32) - 455.0) / 80.0, 0.0, 1.0)
    skin_grad = np.zeros((h, w, 3), dtype=np.float32)
    for c in range(3):
        skin_grad[:, :, c] = top_skin[c] * (1.0 - grad_t) + bot_skin[c] * grad_t

    hb_rgb = head_base[:, :, :3].astype(np.float32)
    head_base[:, :, :3] = np.clip(hb_rgb * (1.0 - eye_blend) + skin_grad * eye_blend, 0, 255).astype(np.uint8)
    head_base[:, :, 3] = np.where(eye_inpaint_mask, 255, head_base[:, :, 3])

    # Inpaint mouth area smoothly with surrounding chin/cheek skin
    mouth_fill = _ellipse_mask(h, w, 1058.0, 574.0, 19.0, 9.0)
    head_base = _inpaint_region_from_ring(head_base, mouth_fill, ring_px=10, blur_sigma=6.0)

    # Remove tiny stray islands (e.g. stray hair/ribbon specks) from head_base
    head_base = _remove_small_islands(head_base, min_pixels=800)
    head_base_img, head_base_box = _extract_cropped_part(head_base, np.ones((h, w), dtype=np.float32))

    # Sample face skin tone for dynamic procedural upper-eyelid blink curtain
    skin_patch = head_base[520:545, 1035:1080, :3]
    skin_rgb = [int(round(float(skin_patch[:, :, c].mean()))) for c in range(3)]
    skin_hex = f"#{skin_rgb[0]:02x}{skin_rgb[1]:02x}{skin_rgb[2]:02x}"

    # ------------------------------------------------------------------
    # 5. Save Part PNGs & Synthetic Expression Mouths
    # ------------------------------------------------------------------
    parts_meta: Dict[str, Dict[str, Any]] = {}

    def _save(name: str, pil_img: Image.Image, box: Tuple[int, int, int, int], **extra: Any) -> None:
        fname = f"{name}.png"
        pil_img.save(out_dir / fname, format="PNG", optimize=True)
        entry: Dict[str, Any] = {
            "file": fname,
            "x": box[0],
            "y": box[1],
            "w": box[2],
            "h": box[3],
        }
        entry.update(extra)
        parts_meta[name] = entry

    _save("twintail_l", tw_l_img, tw_l_box, pivot=[894, 322])
    _save("twintail_r", tw_r_img, tw_r_box, pivot=[1220, 322])
    _save("body", body_img, body_box, pivot=[1058, 920])
    _save("head_base", head_base_img, head_base_box, pivot=[1058, 612])
    _save("bangs", bangs_img, bangs_box, pivot=[1058, 410])
    _save("eye_sclera_l", sclera_l_img, sclera_l_box, center=[981, 498])
    _save("eye_sclera_r", sclera_r_img, sclera_r_box, center=[1133, 498])
    _save("eye_iris_l", iris_l_img, iris_l_box, center=[989, 498])
    _save("eye_iris_r", iris_r_img, iris_r_box, center=[1124, 498])
    _save("eye_lash_l", lash_l_img, lash_l_box, center=[981, 474])
    _save("eye_lash_r", lash_r_img, lash_r_box, center=[1133, 474])
    _save("mouth_neutral", mouth_neutral_img, mouth_neutral_box, center=[1058, 574])

    for mkind in ("smile", "smug", "open", "annoyed"):
        m_img = _draw_mouth_variant(mkind, width=64, height=44)
        _save(f"mouth_{mkind}", m_img, (1058 - 32, 574 - 22, 64, 44), center=[1058, 574])

    # ------------------------------------------------------------------
    # 5B. Optional v2 Multi-Expression Face Overlays & Multi-Pose Bodies
    # ------------------------------------------------------------------
    # White-flattened reference of original art for exact alignment calibration
    white_bg = np.full((h, w, 3), 255, dtype=np.float32)
    src_a = arr[:, :, 3:4].astype(np.float32) / 255.0
    ref_flat_rgb = np.clip(arr[:, :, :3].astype(np.float32) * src_a + white_bg * (1.0 - src_a), 0, 255).astype(np.uint8)

    # Face expression overlay specs (order = UI cycle order)
    expr_specs: List[Dict[str, Any]] = [
        {"id": "smug", "label": "Smug", "mouth": "mouth_smug", "tilt": 2.8, "pose": "arms_crossed", "fx": ["sparkle"], "can_blink": True},
        {"id": "scorn", "label": "Scorn", "mouth": "mouth_annoyed", "tilt": -2.0, "pose": "arms_crossed", "fx": ["gloom"], "can_blink": True},
        {"id": "happy_closed", "label": "Happy", "mouth": "mouth_smile", "tilt": -1.8, "pose": "default", "fx": ["sparkle"], "can_blink": False},
        {"id": "flustered", "label": "Flustered", "mouth": "mouth_open", "tilt": 2.2, "pose": "default", "fx": ["sweat"], "can_blink": True},
        {"id": "annoyed", "label": "Annoyed", "mouth": "mouth_annoyed", "tilt": -3.0, "pose": "arms_crossed", "fx": ["anger"], "can_blink": True},
        {"id": "serious", "label": "Serious", "mouth": "mouth_neutral", "tilt": 1.6, "pose": "thinking", "fx": [], "can_blink": True},
        {"id": "dead_eyes", "label": "Dead Eyes", "mouth": "mouth_neutral", "tilt": -1.2, "pose": "default", "fx": ["gloom", "sweat"], "can_blink": True},
        {"id": "teasing", "label": "Teasing", "mouth": "mouth_smug", "tilt": 3.4, "pose": "hands_on_hips", "fx": ["sparkle"], "can_blink": False},
        {"id": "shocked", "label": "Shocked", "mouth": "mouth_open", "tilt": -1.5, "pose": "default", "fx": ["sweat"], "can_blink": True},
        {"id": "gentle", "label": "Gentle", "mouth": "mouth_smile", "tilt": 1.2, "pose": "default", "fx": [], "can_blink": True},
    ]

    # Alignment anchor mask in 512x512 face crop (ribbons, headdress, chin outline — invariant across expressions)
    fx0, fy0, fw, fh = 802, 188, 512, 512
    ref_face_512 = ref_flat_rgb[fy0 : fy0 + fh, fx0 : fx0 + fw]
    fyy, fxx = np.ogrid[:fh, :fw]
    face_align_mask = ((fyy < 190) | (fxx < 95) | (fxx > 417) | (fyy > 435)) & (arr[fy0 : fy0 + fh, fx0 : fx0 + fw, 3] > 200)

    # Smooth feathered polygon capturing eyebrows, eyes, cheeks, nose, and mouth inside head outline
    face_expr_poly = [
        (934, 396),
        (1182, 396),
        (1196, 466),
        (1186, 535),
        (1152, 586),
        (1096, 606),
        (1058, 610),
        (1020, 606),
        (964, 586),
        (930, 535),
        (920, 466),
    ]
    face_overlay_mask = _poly_mask(h, w, face_expr_poly, blur=5.0) * (head_base[:, :, 3].astype(np.float32) / 255.0)
    # Reference neutral skin brightness at nose/chin area for subtle seamless tone matching
    ref_skin_anchor = ref_flat_rgb[545:564, 1038:1078].astype(np.float32).mean(axis=(0, 1))

    built_expressions: List[Dict[str, Any]] = [
        {"id": "default", "label": "Default", "mouth": "mouth_neutral", "lid": 0.0, "tilt": 0.0, "pose": "default", "fx": [], "can_blink": True}
    ]
    available_poses: Dict[str, Dict[str, Any]] = {
        "default": {"id": "default", "label": "Default", "part": "body"},
    }

    # Optional multi-pose body extraction (upper-body 1024x1024 crops at x=546..1570, y=180..1204)
    pose_specs: List[Dict[str, Any]] = [
        {"id": "arms_crossed", "label": "Arms Crossed", "stitch_y": 982.0, "stitch_span": 24.0, "hole_boxes": None},
        {
            "id": "hands_on_hips",
            "label": "Hands on Hips",
            # Hands rest right across waist line; preserve fingers down to y=1030 and punch out inner arm-triangle holes
            "stitch_y": 1036.0,
            "stitch_span": 26.0,
            "hole_boxes": [(315, 675, 385, 760), (640, 675, 710, 760)],
        },
        {"id": "thinking", "label": "Thinking", "stitch_y": 982.0, "stitch_span": 24.0, "hole_boxes": None},
    ]
    ux0, uy0, uw, uh = 546, 180, 1024, 1024
    ref_upper_1024 = ref_flat_rgb[uy0 : uy0 + uh, ux0 : ux0 + uw]
    uyy, uxx = np.ogrid[:uh, :uw]
    # Align on head/headdress (y < 430) which never changes across body poses
    pose_align_mask = (uyy < 430) & (arr[uy0 : uy0 + uh, ux0 : ux0 + uw, 3] > 200)

    if src_pack_dir.is_dir():
        for pspec in pose_specs:
            pid = pspec["id"]
            plabel = pspec["label"]
            pfile = _find_source_image(src_pack_dir, f"pose_{pid}")
            if pfile is None:
                continue
            cand_rgb = np.asarray(Image.open(pfile).convert("RGB").resize((uw, uh), Image.Resampling.LANCZOS), dtype=np.uint8)
            pdx, pdy = _find_best_shift(ref_upper_1024, cand_rgb, pose_align_mask, max_shift=6)
            aligned_rgb = _shift_image_array(cand_rgb, pdx, pdy, fill_val=255)
            aligned_rgba = _remove_white_background_flood(
                aligned_rgb,
                seed_bottom=False,
                extra_seed_boxes=pspec.get("hole_boxes"),
            )

            # Place aligned upper body on 2048 canvas and cut away head/twintails identically to default body
            pose_2048 = np.zeros((h, w, 4), dtype=np.uint8)
            pose_2048[uy0 : uy0 + uh, ux0 : ux0 + uw] = aligned_rgba
            pose_2048[:, :, 3] = np.clip(pose_2048[:, :, 3].astype(np.float32) * mask_body, 0, 255).astype(np.uint8)

            # Copy upward neck underfill identically so head tilts never show gaps
            for ny in range(586, 624):
                for nx_i in range(neck_x1 - neck_x0):
                    nx = neck_x0 + nx_i
                    if pose_2048[ny, nx, 3] < 240:
                        fade = min(1.0, (ny - 586) / 10.0)
                        if neck_sample_row[nx_i, 3] > 200:
                            pose_2048[ny, nx, :3] = neck_sample_row[nx_i, :3]
                            pose_2048[ny, nx, 3] = max(pose_2048[ny, nx, 3], int(255 * fade))

            # Seamlessly stitch upper posed torso with 100% original lower apron/skirt/legs
            stitch_y = float(pspec["stitch_y"])
            stitch_span = float(pspec["stitch_span"])
            blend_lower = np.clip((yy.astype(np.float32) - stitch_y) / stitch_span, 0.0, 1.0)[:, :, None]
            stitched = np.zeros((h, w, 4), dtype=np.uint8)
            p_a = (pose_2048[:, :, 3:4].astype(np.float32) / 255.0) * (1.0 - blend_lower)
            b_a = (body_arr[:, :, 3:4].astype(np.float32) / 255.0) * blend_lower
            tot_a = np.clip(p_a + b_a, 0.0, 1.0)
            safe_tot = np.maximum(tot_a, 1e-5)
            mixed_rgb = (pose_2048[:, :, :3].astype(np.float32) * p_a + body_arr[:, :, :3].astype(np.float32) * b_a) / safe_tot
            stitched[:, :, :3] = np.clip(mixed_rgb, 0, 255).astype(np.uint8)
            stitched[:, :, 3] = np.clip(tot_a[:, :, 0] * 255.0, 0, 255).astype(np.uint8)
            stitched = _remove_small_islands(stitched, min_pixels=600)

            p_img, p_box = _extract_cropped_part(stitched, np.ones((h, w), dtype=np.float32))
            part_name = f"body_{pid}"
            _save(part_name, p_img, p_box, pivot=[1058, 920])
            available_poses[pid] = {"id": pid, "label": plabel, "part": part_name}

        for spec in expr_specs:
            eid = spec["id"]
            efile = _find_source_image(src_pack_dir, f"expr_{eid}")
            if efile is None:
                continue
            cand_rgb = np.asarray(Image.open(efile).convert("RGB").resize((fw, fh), Image.Resampling.LANCZOS), dtype=np.uint8)
            edx, edy = _find_best_shift(ref_face_512, cand_rgb, face_align_mask, max_shift=5)
            aligned_rgb = _shift_image_array(cand_rgb, edx, edy, fill_val=255)

            expr_2048 = np.zeros((h, w, 4), dtype=np.uint8)
            expr_2048[fy0 : fy0 + fh, fx0 : fx0 + fw, :3] = aligned_rgb
            expr_2048[fy0 : fy0 + fh, fx0 : fx0 + fw, 3] = 255

            # Gently match neutral skin luminance/tint so feathered edges melt invisibly into head_base
            cand_skin_anchor = expr_2048[545:564, 1038:1078, :3].astype(np.float32).mean(axis=(0, 1))
            delta = np.clip(ref_skin_anchor - cand_skin_anchor, -14.0, 14.0)
            expr_2048[fy0 : fy0 + fh, fx0 : fx0 + fw, :3] = np.clip(
                expr_2048[fy0 : fy0 + fh, fx0 : fx0 + fw, :3].astype(np.float32) + delta[None, None, :],
                0,
                255,
            ).astype(np.uint8)

            f_img, f_box = _extract_cropped_part(expr_2048, face_overlay_mask)
            face_part = f"face_{eid}"
            _save(face_part, f_img, f_box, center=[1058, 504])

            target_pose = spec["pose"] if spec["pose"] in available_poses else "default"
            built_expressions.append(
                {
                    "id": eid,
                    "label": spec["label"],
                    "face": face_part,
                    "mouth": spec["mouth"],
                    "lid": 0.0,
                    "tilt": spec["tilt"],
                    "pose": target_pose,
                    "fx": list(spec["fx"]),
                    "can_blink": bool(spec["can_blink"]),
                }
            )

    # Fallback procedural expressions if no expression pack images exist yet
    if len(built_expressions) == 1:
        built_expressions.extend(
            [
                {"id": "smug", "label": "Smug", "mouth": "mouth_smug", "lid": 0.34, "tilt": 3.5, "pose": "default", "fx": ["sparkle"], "can_blink": True},
                {"id": "happy", "label": "Happy", "mouth": "mouth_smile", "lid": 0.08, "tilt": -2.0, "pose": "default", "fx": ["sparkle"], "can_blink": True},
                {"id": "half_lid", "label": "Half-Lid", "mouth": "mouth_neutral", "lid": 0.44, "tilt": 2.0, "pose": "default", "fx": ["gloom"], "can_blink": True},
                {"id": "annoyed", "label": "Annoyed", "mouth": "mouth_annoyed", "lid": 0.28, "tilt": -3.0, "pose": "default", "fx": ["anger"], "can_blink": True},
            ]
        )

    # ------------------------------------------------------------------
    # 6. Write `puppet.json` Rig Manifest (v2: multi-expression + multi-pose)
    # ------------------------------------------------------------------
    manifest: Dict[str, Any] = {
        "version": 2,
        "format": "loci-puppet-2.5d",
        "canvas": {"w": w, "h": h},
        "default_camera": {
            # Top-anchored portrait framing: keeps headdress (y=195) cleanly below top overlay down to skirt (y=1480)
            "center_x": 1058,
            "top_y": 195,
            "bottom_y": 1480,
            "frame_width": 840,
            "top_margin_frac": 0.11,
            "zoom": 1.0,
        },
        "skin_color": skin_hex,
        "head_pivot": [1058, 612],
        "body_pivot": [1058, 1020],
        "eyes": {
            "max_dx": 11.5,
            "max_dy": 7.5,
            "left": {"cx": 981, "cy": 498, "rx": 39, "ry": 30, "lash_y": 468, "close_y": 512},
            "right": {"cx": 1133, "cy": 498, "rx": 39, "ry": 30, "lash_y": 468, "close_y": 512},
        },
        "physics": {
            "twintail_stiffness": 58.0,
            "twintail_damping": 5.8,
            "twintail_max_deg": 14.0,
        },
        "poses": list(available_poses.values()),
        "expressions": built_expressions,
        "parts": parts_meta,
    }
    manifest_path = out_dir / "puppet.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


build_persona_puppet = build_angela_puppet

# Public reusable low-level helpers for custom persona puppet scripts
smooth_mask = _smooth_mask
ellipse_mask = _ellipse_mask
poly_mask = _poly_mask
inpaint_region_from_ring = _inpaint_region_from_ring
remove_small_islands = _remove_small_islands
extract_cropped_part = _extract_cropped_part
draw_mouth_variant = _draw_mouth_variant
build_sclera_and_iris_masks = _build_sclera_and_iris_masks
find_best_shift = _find_best_shift
shift_image_array = _shift_image_array
remove_white_background_flood = _remove_white_background_flood


def flatten_rgba_on_white(arr: np.ndarray) -> np.ndarray:
    """Flattens an HxWx4 RGBA uint8 array onto solid white (#FFFFFF) for alignment calibration."""
    white_bg = np.full((arr.shape[0], arr.shape[1], 3), 255.0, dtype=np.float32)
    alpha = arr[:, :, 3:4].astype(np.float32) / 255.0
    return np.clip(arr[:, :, :3].astype(np.float32) * alpha + white_bg * (1.0 - alpha), 0, 255).astype(np.uint8)


def build_face_overlay_part(
    ref_rgba: np.ndarray,
    cand_img: Image.Image | Path | str,
    *,
    crop_box: Tuple[int, int, int, int],
    align_mask: np.ndarray,
    overlay_mask: np.ndarray,
    skin_anchor_box: Optional[Tuple[int, int, int, int]] = None,
    max_shift: int = 5,
) -> Tuple[Image.Image, Tuple[int, int, int, int], Tuple[int, int]]:
    """Aligns a generated expression crop to `ref_rgba`, matches skin tint, and extracts a feathered RGBA overlay."""
    h, w = ref_rgba.shape[:2]
    fx0, fy0, fw, fh = crop_box
    ref_flat = flatten_rgba_on_white(ref_rgba)
    ref_crop = ref_flat[fy0 : fy0 + fh, fx0 : fx0 + fw]

    im = Image.open(cand_img) if not isinstance(cand_img, Image.Image) else cand_img
    cand_rgb = np.asarray(im.convert("RGB").resize((fw, fh), Image.Resampling.LANCZOS), dtype=np.uint8)
    dx, dy = _find_best_shift(ref_crop, cand_rgb, align_mask, max_shift=max_shift)
    aligned_rgb = _shift_image_array(cand_rgb, dx, dy, fill_val=255)

    expr_canvas = np.zeros((h, w, 4), dtype=np.uint8)
    expr_canvas[fy0 : fy0 + fh, fx0 : fx0 + fw, :3] = aligned_rgb
    expr_canvas[fy0 : fy0 + fh, fx0 : fx0 + fw, 3] = 255

    if skin_anchor_box is not None:
        sx0, sy0, sx1, sy1 = skin_anchor_box
        ref_skin = ref_flat[sy0:sy1, sx0:sx1].astype(np.float32).mean(axis=(0, 1))
        cand_skin = expr_canvas[sy0:sy1, sx0:sx1, :3].astype(np.float32).mean(axis=(0, 1))
        delta = np.clip(ref_skin - cand_skin, -14.0, 14.0)
        expr_canvas[fy0 : fy0 + fh, fx0 : fx0 + fw, :3] = np.clip(
            expr_canvas[fy0 : fy0 + fh, fx0 : fx0 + fw, :3].astype(np.float32) + delta[None, None, :],
            0,
            255,
        ).astype(np.uint8)

    part_img, part_box = _extract_cropped_part(expr_canvas, overlay_mask)
    return part_img, part_box, (dx, dy)


def build_pose_body_part(
    ref_rgba: np.ndarray,
    default_body_rgba: np.ndarray,
    body_mask: np.ndarray,
    cand_img: Image.Image | Path | str,
    *,
    crop_box: Tuple[int, int, int, int],
    align_mask: np.ndarray,
    stitch_y: float,
    stitch_span: float = 24.0,
    hole_boxes: Optional[List[Tuple[int, int, int, int]]] = None,
    neck_box: Optional[Tuple[int, int, int, int]] = None,
    neck_sample_y: Optional[Tuple[int, int]] = None,
    max_shift: int = 6,
) -> Tuple[Image.Image, Tuple[int, int, int, int], Tuple[int, int]]:
    """Aligns a white-background upper-body pose crop, removes background safely (`seed_bottom=False`), and stitches onto lower body."""
    h, w = ref_rgba.shape[:2]
    yy, _xx = np.ogrid[:h, :w]
    ux0, uy0, uw, uh = crop_box
    ref_flat = flatten_rgba_on_white(ref_rgba)
    ref_crop = ref_flat[uy0 : uy0 + uh, ux0 : ux0 + uw]

    im = Image.open(cand_img) if not isinstance(cand_img, Image.Image) else cand_img
    cand_rgb = np.asarray(im.convert("RGB").resize((uw, uh), Image.Resampling.LANCZOS), dtype=np.uint8)
    dx, dy = _find_best_shift(ref_crop, cand_rgb, align_mask, max_shift=max_shift)
    aligned_rgb = _shift_image_array(cand_rgb, dx, dy, fill_val=255)
    aligned_rgba = _remove_white_background_flood(
        aligned_rgb,
        seed_bottom=False,
        extra_seed_boxes=hole_boxes,
    )

    pose_canvas = np.zeros((h, w, 4), dtype=np.uint8)
    pose_canvas[uy0 : uy0 + uh, ux0 : ux0 + uw] = aligned_rgba
    pose_canvas[:, :, 3] = np.clip(pose_canvas[:, :, 3].astype(np.float32) * body_mask, 0, 255).astype(np.uint8)

    if neck_box is not None and neck_sample_y is not None:
        nx0, ny0, nx1, ny1 = neck_box
        sy0, sy1 = neck_sample_y
        neck_row = ref_rgba[sy0:sy1, nx0:nx1, :].mean(axis=0).astype(np.uint8)
        for ny in range(ny0, ny1):
            fade = min(1.0, (ny - ny0) / 10.0)
            for idx in range(nx1 - nx0):
                nx = nx0 + idx
                if pose_canvas[ny, nx, 3] < 240 and neck_row[idx, 3] > 200:
                    pose_canvas[ny, nx, :3] = neck_row[idx, :3]
                    pose_canvas[ny, nx, 3] = max(pose_canvas[ny, nx, 3], int(255 * fade))

    blend_lower = np.clip((yy.astype(np.float32) - float(stitch_y)) / max(1.0, float(stitch_span)), 0.0, 1.0)[:, :, None]
    p_a = (pose_canvas[:, :, 3:4].astype(np.float32) / 255.0) * (1.0 - blend_lower)
    b_a = (default_body_rgba[:, :, 3:4].astype(np.float32) / 255.0) * blend_lower
    tot_a = np.clip(p_a + b_a, 0.0, 1.0)
    safe_tot = np.maximum(tot_a, 1e-5)
    mixed_rgb = (pose_canvas[:, :, :3].astype(np.float32) * p_a + default_body_rgba[:, :, :3].astype(np.float32) * b_a) / safe_tot

    stitched = np.zeros((h, w, 4), dtype=np.uint8)
    stitched[:, :, :3] = np.clip(mixed_rgb, 0, 255).astype(np.uint8)
    stitched[:, :, 3] = np.clip(tot_a[:, :, 0] * 255.0, 0, 255).astype(np.uint8)
    stitched = _remove_small_islands(stitched, min_pixels=600)

    part_img, part_box = _extract_cropped_part(stitched, np.ones((h, w), dtype=np.float32))
    return part_img, part_box, (dx, dy)


def render_dark_qa_sheet(
    puppet_dir: Path | str,
    out_png: Path | str,
    *,
    bg_rgb: Tuple[int, int, int] = (30, 30, 30),
) -> Path:
    """Renders a dark-background QA sheet inspecting all poses and face overlays for matting holes or seam drift."""
    pdir = Path(puppet_dir)
    manifest = json.loads((pdir / "puppet.json").read_text(encoding="utf-8"))
    parts = manifest.get("parts") or {}
    canvas_w = int((manifest.get("canvas") or {}).get("w") or 2048)
    canvas_h = int((manifest.get("canvas") or {}).get("h") or 2048)

    loaded: Dict[str, Image.Image] = {}

    def _get(name: str) -> Optional[Image.Image]:
        if name in loaded:
            return loaded[name]
        meta = parts.get(name)
        if not isinstance(meta, dict) or not meta.get("file"):
            return None
        path = pdir / meta["file"]
        if not path.is_file():
            return None
        img = Image.open(path).convert("RGBA")
        loaded[name] = img
        return img

    def _paste_part(dst: Image.Image, name: str) -> None:
        meta = parts.get(name)
        img = _get(name)
        if meta is None or img is None:
            return
        dst.alpha_composite(img, (int(meta["x"]), int(meta["y"])))

    poses = manifest.get("poses") or [{"id": "default", "label": "Default", "part": "body"}]
    exprs = manifest.get("expressions") or []
    tw_behind = bool((manifest.get("physics") or {}).get("twintail_behind_body", False))

    # Row 1: Upper-body pose cards on dark background (exposes apron holes / white fringes immediately)
    hb = parts.get("head_base") or {"x": 844, "y": 191, "w": 430, "h": 452}
    bd = parts.get("body") or {"x": 769, "y": 583, "w": 605, "h": 1427}
    tl = parts.get("tail")
    max_right = max(int(hb["x"]) + int(hb["w"]), int(bd["x"]) + int(bd["w"]))
    if isinstance(tl, dict) and "x" in tl and "w" in tl:
        max_right = max(max_right, int(tl["x"]) + int(tl["w"]))
    ux0 = max(0, min(int(hb["x"]), int(bd["x"])) - 60)
    uy0 = max(0, int(hb["y"]) - 40)
    ux1 = min(canvas_w, max_right + 60)
    uy1 = min(canvas_h, int(bd["y"]) + int(bd["h"] * 0.62))

    pose_tiles: List[Tuple[str, Image.Image]] = []
    for pose in poses:
        pid = str(pose.get("id") or "default")
        ppart = str(pose.get("part") or "body")
        tile = Image.new("RGBA", (canvas_w, canvas_h), (*bg_rgb, 255))
        if tw_behind:
            _paste_part(tile, "twintail_l")
            _paste_part(tile, "twintail_r")
            _paste_part(tile, "tail")
            _paste_part(tile, ppart)
        else:
            _paste_part(tile, "tail")
            _paste_part(tile, ppart)
            _paste_part(tile, "twintail_l")
            _paste_part(tile, "twintail_r")
        _paste_part(tile, "head_base")
        _paste_part(tile, "eye_sclera_l")
        _paste_part(tile, "eye_sclera_r")
        _paste_part(tile, "eye_iris_l")
        _paste_part(tile, "eye_iris_r")
        _paste_part(tile, "eye_lash_l")
        _paste_part(tile, "eye_lash_r")
        _paste_part(tile, "mouth_neutral")
        _paste_part(tile, "bangs")
        poverlay = str(pose.get("overlay") or "").strip()
        if poverlay:
            _paste_part(tile, poverlay)
        cropped = tile.crop((ux0, uy0, ux1, uy1))
        cropped.thumbnail((360, 460), Image.Resampling.LANCZOS)
        pose_tiles.append((f"pose:{pid}", cropped))

    # Row 2+: Head/face close-ups on dark background
    hx0 = max(0, int(hb["x"]) - 40)
    hy0 = max(0, int(hb["y"]) - 20)
    hx1 = min(canvas_w, int(hb["x"]) + int(hb["w"]) + 40)
    hy1 = min(canvas_h, int(hb["y"]) + int(hb["h"]) + 40)

    face_tiles: List[Tuple[str, Image.Image]] = []
    for exp in exprs:
        eid = str(exp.get("id") or "default")
        face_part = str(exp.get("face") or "")
        tile = Image.new("RGBA", (canvas_w, canvas_h), (*bg_rgb, 255))
        if tw_behind:
            _paste_part(tile, "twintail_l")
            _paste_part(tile, "twintail_r")
            _paste_part(tile, "body")
        else:
            _paste_part(tile, "body")
            _paste_part(tile, "twintail_l")
            _paste_part(tile, "twintail_r")
        _paste_part(tile, "head_base")
        if face_part:
            _paste_part(tile, face_part)
        else:
            _paste_part(tile, "eye_sclera_l")
            _paste_part(tile, "eye_sclera_r")
            _paste_part(tile, "eye_iris_l")
            _paste_part(tile, "eye_iris_r")
            _paste_part(tile, "eye_lash_l")
            _paste_part(tile, "eye_lash_r")
            _paste_part(tile, str(exp.get("mouth") or "mouth_neutral"))
            _paste_part(tile, "bangs")
        cropped = tile.crop((hx0, hy0, hx1, hy1))
        cropped.thumbnail((240, 260), Image.Resampling.LANCZOS)
        face_tiles.append((f"expr:{eid}", cropped))

    pad = 16
    label_h = 22
    pose_w = max((im.width for _, im in pose_tiles), default=320)
    pose_h = max((im.height for _, im in pose_tiles), default=400)
    face_w = max((im.width for _, im in face_tiles), default=220)
    face_h = max((im.height for _, im in face_tiles), default=240)

    pose_row_w = len(pose_tiles) * (pose_w + pad) + pad
    face_cols = max(1, min(6, len(face_tiles)))
    face_rows = (len(face_tiles) + face_cols - 1) // face_cols if face_tiles else 0
    face_grid_w = face_cols * (face_w + pad) + pad

    sheet_w = max(pose_row_w, face_grid_w, 400)
    sheet_h = pad + (pose_h + label_h + pad) + face_rows * (face_h + label_h + pad) + pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 18, 22))
    draw = ImageDraw.Draw(sheet)

    y_cur = pad
    for idx, (label, tile) in enumerate(pose_tiles):
        x_cur = pad + idx * (pose_w + pad)
        sheet.paste(tile.convert("RGB"), (x_cur, y_cur))
        draw.text((x_cur + 4, y_cur + pose_h + 3), label, fill=(220, 226, 238))

    y_cur += pose_h + label_h + pad
    for idx, (label, tile) in enumerate(face_tiles):
        r_idx = idx // face_cols
        c_idx = idx % face_cols
        x_cur = pad + c_idx * (face_w + pad)
        yy_cur = y_cur + r_idx * (face_h + label_h + pad)
        sheet.paste(tile.convert("RGB"), (x_cur, yy_cur))
        draw.text((x_cur + 4, yy_cur + face_h + 3), label, fill=(220, 226, 238))

    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG", optimize=True)
    return out_path


if __name__ == "__main__":
    import argparse

    from .visuals import validate_puppet_bundle

    parser = argparse.ArgumentParser(description="Method of Loci 2.5D puppet builder, validator, and dark-QA renderer")
    parser.add_argument("source", nargs="?", default=None, help="Source RGBA standing PNG for default build")
    parser.add_argument("output", nargs="?", default=None, help="Output puppet directory")
    parser.add_argument("--validate", default=None, help="Validate an existing puppet directory")
    parser.add_argument("--qa-sheet", nargs=2, metavar=("PUPPET_DIR", "OUT_PNG"), help="Render dark-background QA sheet")
    ns = parser.parse_args()

    if ns.validate:
        report = validate_puppet_bundle(ns.validate)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        raise SystemExit(0 if report.get("ok") else 1)
    if ns.qa_sheet:
        saved = render_dark_qa_sheet(ns.qa_sheet[0], ns.qa_sheet[1])
        print(f"Rendered dark QA sheet -> {saved}")
        raise SystemExit(0)

    root = Path(__file__).resolve().parents[1]
    src = ns.source or str(root / "assets" / "angela_live2d_target.png")
    dst = ns.output or str(root / "personas" / "angela" / "puppet")
    res = build_persona_puppet(src, dst)
    print(f"Built puppet -> {dst} ({len(res['parts'])} parts, skin={res['skin_color']})")
