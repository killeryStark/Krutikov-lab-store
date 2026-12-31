#!/usr/bin/env python3
"""Build static assets for the pixel-office app from the source art.

Inputs (not in repo, dev machine only):
  OFFICE_SRC  - isometric office picture (2304x1728 jpeg, no people)
  CHARS_DIR   - folder with character sprite sheets (4x4 grid, 512px cells)

Outputs (into ./static):
  office.jpg        - 1152x864 background
  spr_<id>.png      - 800x800 sprite atlas, 4x4 cells of 200px, transparent bg

Canvas frame: 1152x864 (half of the source). All scene coordinates in
static/index.html are in this frame.

Usage:  OFFICE_SRC=/path/Офис.jpg CHARS_DIR=/path/Персонажи python3 tools/make_assets.py
"""
import os
import sys
import numpy as np
from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(os.path.dirname(HERE), "app", "static")

# character id -> source file name in CHARS_DIR
CHARS = {
    "harvey": "Харви.jpg",
    "mike": "Майк.jpg",
    "katrina": "Катрина.jpg",
    "rachel": "Рейчел.jpg",
    "donna": "Донна.jpg",
    "louis": "Льюис.jpg",
    "benjamin": "Бенжамин.jpg",
}

CELL = 200            # px per animation frame in the atlas
SRC = 2048            # sprite sheet size
INSET = 4             # crop the sheet grid lines away


def cut_cell(sheet, r, c):
    """Extract one 4x4 sheet cell -> RGBA, white background removed."""
    box = (c * 512 + INSET, r * 512 + INSET, c * 512 + 512 - INSET, r * 512 + 512 - INSET)
    cell = sheet.crop(box)
    gray = cell.convert("L").point(lambda v: 255 if v >= 246 else 0)
    ImageDraw.floodfill(gray, (0, 0), 128, thresh=0)
    mask = (np.asarray(gray) != 128).astype(np.uint8) * 255
    rgba = Image.fromarray(np.dstack([np.asarray(cell), mask]), "RGBA")
    return rgba.resize((CELL, CELL), Image.LANCZOS)


def build_atlas(sheet, out_path):
    atlas = Image.new("RGBA", (CELL * 4, CELL * 4), (0, 0, 0, 0))
    for r in range(4):
        for c in range(4):
            atlas.paste(cut_cell(sheet, r, c), (c * CELL, r * CELL))
    atlas.save(out_path, optimize=True)
    print("atlas", out_path, atlas.size)


def main():
    office_src = os.environ.get("OFFICE_SRC")
    chars_dir = os.environ.get("CHARS_DIR")
    if not office_src or not chars_dir:
        sys.exit("set OFFICE_SRC and CHARS_DIR (sidecar in the repo).")
    os.makedirs(STATIC, exist_ok=True)

    bg = Image.open(office_src).convert("RGB").resize((1152, 864), Image.LANCZOS)
    bg.save(os.path.join(STATIC, "office.jpg"), quality=86, optimize=True, progressive=True)
    print("office.jpg", os.path.getsize(os.path.join(STATIC, "office.jpg")) // 1024, "KB")

    for cid, fname in CHARS.items():
        sheet = Image.open(os.path.join(chars_dir, fname)).convert("RGB")
        if sheet.size != (SRC, SRC):
            sheet = sheet.resize((SRC, SRC), Image.LANCZOS)
        build_atlas(sheet, os.path.join(STATIC, "spr_%s.png" % cid))


if __name__ == "__main__":
    main()
