"""Compatibility shim forwarding to core `loci.puppet` 2.5D puppet builder."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci.puppet import build_angela_puppet, build_persona_puppet

__all__ = ["build_angela_puppet", "build_persona_puppet"]

if __name__ == "__main__":
    src = sys.argv[1] if len(sys.argv) > 1 else str(ROOT_DIR / "assets" / "angela_live2d_target.png")
    dst = sys.argv[2] if len(sys.argv) > 2 else str(ROOT_DIR / "personas" / "angela" / "puppet")
    res = build_persona_puppet(src, dst)
    print(f"Built puppet -> {dst} ({len(res['parts'])} parts, skin={res['skin_color']})")
