"""Remove the grid labels (A3, B4...) baked into an in-game base map.

The labels in the screenshots are blurry near the edges of the screen; the map
pages draw sharp ones instead. Run once on each new base map:
  python recorder/tools/clean_grid_labels.py maps/ingame/<map>_tacmap.jpg

The base must be the standard in-game layout: 1 px = 1 m, a grid line every
200 px, each label in the top-left corner of its square. The image is replaced
in place (a copy of the original is kept as <name>_withlabels.jpg).
"""
import sys
from pathlib import Path

import cv2
import numpy as np


def clean(path: Path) -> None:
    keep = path.with_name(path.stem + "_withlabels" + path.suffix)
    if keep.exists():
        img = cv2.imread(str(keep))           # always start again from the original
    else:
        img = cv2.imread(str(path))
        cv2.imwrite(str(keep), img, [cv2.IMWRITE_JPEG_QUALITY, 95])
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    # background without the thin bright letters, to find the letters themselves
    bg = cv2.medianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), 31).astype(np.float32)
    mask = np.zeros((h, w), np.uint8)
    for x in range(0, w, 200):
        for y in range(0, h, 200):
            x0, y0, x1, y1 = x + 3, y + 3, min(w, x + 72), min(h, y + 36)   # label box (wide enough for "C10"), inside the grid lines
            letters = (gray[y0:y1, x0:x1] - bg[y0:y1, x0:x1]) > 10
            m = np.zeros((y1 - y0, x1 - x0), np.uint8)
            m[letters] = 255
            # blurry labels have a soft glow: grow the letters a little
            m = cv2.dilate(m, np.ones((5, 5), np.uint8))
            mask[y0:y1, x0:x1] = np.maximum(mask[y0:y1, x0:x1], m)
    out = cv2.inpaint(img, mask, 4, cv2.INPAINT_TELEA)
    cv2.imwrite(str(path), out, [cv2.IMWRITE_JPEG_QUALITY, 90])
    print(f"Grid labels removed: {path}")


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        clean(Path(arg))
