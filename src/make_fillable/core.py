# Copyright (c) 2026 Robert August Vincent II <pillarsdotnet@gmail.com>
"""Convert a form PDF or Word document into a fillable AcroForm PDF.

Pipeline:
  1. Recognise the input by structure; render a word-processor document to
     PDF with LibreOffice first (see ``inputs``)
  2. Render each page to an image via pdftoppm (poppler-utils)
  3. Use OpenCV to detect:
       - Bordered table grids        → one text field per empty cell
       - Ruled blank boxes           → one text field filling the box
       - Horizontal underlines       → text fields
       - Date patterns (___/___/___) → three separate text fields
       - Small hollow squares        → checkboxes
  4. Map image-space coordinates back to PDF-space coordinates,
     keeping fields clear of printed label text
  5. Inject AcroForm fields into the original PDF with pikepdf
"""

from __future__ import annotations

import argparse
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

import cv2
import numpy as np
import pikepdf
from pikepdf import Array, Dictionary, Name, String

from .inputs import (
    ConversionError,
    InputKind,
    UnsupportedInputError,
    convert_to_pdf,
    sniff,
)

# ── tuneable thresholds ───────────────────────────────────────────────────────

# General
DARK_THRESHOLD     = 128        # below this grayscale value a pixel is ink
SAME_ROW_TOL_PX    = 6          # vertical tolerance for same-row segments

# Text-field underline detection
LINE_MIN_WIDTH_RATIO   = 0.04   # minimum line width as fraction of page width
LINE_MAX_WIDTH_RATIO   = 0.85   # wider than this ⇒ decorative/header rule
LINE_MAX_HEIGHT_PX     = 6      # morphological kernel height for line isolation
LINE_MERGE_GAP_PX      = 20     # gap for merging non-date collinear pieces
ABOVE_BAND_PX          = 28     # band height scanned above an underline
ABOVE_MAX_DARK_RATIO   = 0.04   # more ink than this above ⇒ underlined text
BELOW_INK_MEAN_MAX     = 160    # under this mean brightness ⇒ text below

# Date-field detection (multi-segment form: ___ / ___ / ___)
DATE_MAX_GAP_PX    = 70         # pixel gap between date segments (a slash)
DATE_SLASH_INK     = 0.04       # minimum ink ratio in gap to confirm a slash
DATE_MAX_SEG_RATIO = 0.15       # max segment width as a fraction of the page
DATE_WIDTH_TOL     = 0.45       # max width mismatch between date segments
DATE_SLASH_COUNT   = 2          # a date underline carries two slash glyphs

# Date-field detection (continuous underline with two slashes printed above it)
SLASH_BAND_PX      = 16         # band scanned above a line for slash glyphs
SLASH_MIN_INK_ROWS = 2          # dark pixels stacked ⇒ the column is inked
SLASH_MIN_WIDTH_PX = 2          # minimum width of a slash column cluster
SLASH_MAX_WIDTH_PX = 16         # a slash glyph is a narrow column cluster
SLASH_EDGE_MARGIN  = 0.10       # slashes must sit in the line interior
SLASH_SPLIT_PAD_PX = 10         # gap left around each slash glyph

# Field height: scan upward from the underline until we hit printed text
MAX_FIELD_HEIGHT_PX  = 80       # absolute scan ceiling in pixels
TEXT_DARK_ROW_RATIO  = 0.10     # a row is text at this share of dark pixels
MIN_FIELD_HEIGHT_PT  = 16       # floor: room for a 10pt line + descenders,
                                # so viewers don't bottom-anchor the text

# Table-cell detection
CELL_MIN_W_PX     = 40          # ignore slivers narrower than this
CELL_MIN_H_PX     = 18          # ignore slivers shorter than this
CELL_MAX_W_RATIO  = 0.90        # a cell can't span almost the whole page
CELL_SOLIDITY     = 0.50        # component must fill ≥ this share of its bbox
CELL_INSET_PX     = 6           # shrink the field inside the cell borders
CELL_BORDER_TOL_PX = 4          # distance from a cell edge to be its border

# Deciding whether a cell is blank.  An ink-area ratio alone scales with cell
# size, so a printed caption in a wide cell measures as blank as an empty one
# (e.g. "Key Activities Completed" fills 2.8% of its column).  Instead, discard
# speckle-sized ink and look for clusters large enough to be printed glyphs.
CELL_PROBE_INSET_PX    = 4      # inset used when probing a cell's interior
CELL_SPECKLE_AREA_PX   = 12     # ink clusters this small are scanner noise
CELL_GLYPH_MIN_H_PX    = 10     # a printed glyph is this tall at 300 dpi
CELL_GLYPH_MIN_AREA_PX = 24     # …and covers at least this many dark pixels
CELL_RESIDUAL_DARK     = 0.03   # ceiling on leftover ink (shading, halftones)

# Blank-box detection (a rectangle ruled for someone to write inside).  Word
# documents often draw a blank as a box rather than as a line.  Rendered, that
# box is two parallel horizontal strokes, and the underline pass would make a
# field of each — two fields stacked on one blank.  Recognising the pair as a
# single shape fixes that, and gives boxed blanks on scanned forms one field
# the size of the box.
BOX_MIN_W_PX       = 60     # narrower than this holds no useful entry
BOX_MIN_H_PX       = 20     # shorter than this is one thick rule, not a box
BOX_MAX_H_PX       = 110    # taller than this is a table cell or a panel
BOX_EDGE_TOL_PX    = 8      # how far the two strokes' ends may disagree
BOX_SIDE_RUN_PX    = 2      # half-width of the column probed for a side
BOX_SIDE_COVERAGE  = 0.70   # share of a side's height that must carry ink
BOX_SIDE_GRAY_MAX  = 200    # a side counts as drawn below this grey value.
                            # Renderers snap a horizontal hairline onto the
                            # pixel grid but blend a vertical one across two
                            # columns, so a drawn side can sit well above
                            # DARK_THRESHOLD and still be plainly visible.
BOX_INTERIOR_INK   = 0.02   # the inside of a blank box carries no print
BOX_PROBE_INSET_PX = 3      # inset used when probing a box's interior
BOX_INSET_PX       = 2      # keep the field just inside the drawn border

# Checkbox detection (hollow square = outer contour with a large empty hole)
CB_MIN_SIDE_PX    = 26
CB_MAX_SIDE_PX    = 48
CB_ASPECT_TOL     = 0.18        # must be nearly square
CB_HOLE_RATIO     = 0.58        # hole bbox area / box bbox area (thin border)
CB_INTERIOR_INK   = 0.12        # interior must be nearly empty
CB_DEDUP_DIST_PX  = 15          # boxes closer than this count as duplicates

# ── rendering ─────────────────────────────────────────────────────────────────

def render_pages(pdf_path: Path, dpi: int = 300) -> list[np.ndarray]:
    """Render every page of *pdf_path* to a list of BGR images via pdftoppm."""
    with tempfile.TemporaryDirectory() as tmp:
        # ``pdftoppm`` is a trusted, fixed command (no shell, no user-controlled
        # arguments beyond our own paths); resolving it through PATH is
        # intentional for portability, so the subprocess-injection checks below
        # do not apply and are suppressed.
        subprocess.run(  # noqa: S603
            ["pdftoppm", "-r", str(dpi), "-png", str(pdf_path),  # noqa: S607
             str(Path(tmp) / "page")],
            check=True, capture_output=True,
        )
        return [cv2.imread(str(p))
                for p in sorted(Path(tmp).glob("page-*.png"))]

# ── table-cell detection ──────────────────────────────────────────────────────

def cell_is_blank(gray: np.ndarray, cell: tuple[int, int, int, int]) -> bool:
    """Return ``True`` when a table cell holds no printed content.

    Speckle-sized ink clusters are ignored first, so scanner noise cannot
    disqualify a cell.  Any surviving cluster tall and solid enough to be a
    printed glyph then marks the cell as occupied, regardless of how small a
    fraction of a wide cell it covers.  Leftover ink that never forms a glyph —
    shading, a halftone image — is judged by area ratio instead.
    """
    x, y, w, h = cell
    i = CELL_PROBE_INSET_PX
    interior = gray[y + i:y + h - i, x + i:x + w - i]
    if interior.size == 0:
        return False

    ink = (interior < DARK_THRESHOLD).astype(np.uint8)
    count, _, stats, _ = cv2.connectedComponentsWithStats(ink, 8)
    residual = 0
    for c in range(1, count):                   # component 0 is the background
        area   = int(stats[c, cv2.CC_STAT_AREA])
        height = int(stats[c, cv2.CC_STAT_HEIGHT])
        if area <= CELL_SPECKLE_AREA_PX:
            continue
        if height >= CELL_GLYPH_MIN_H_PX and area >= CELL_GLYPH_MIN_AREA_PX:
            return False                        # printed glyph ⇒ cell is in use
        residual += area
    return residual / interior.size < CELL_RESIDUAL_DARK


def detect_tables(gray: np.ndarray) -> tuple[list, list]:
    """Locate bordered table grids.

    Return ``(empty_cells, cells)``: *empty_cells* are the blank cells that
    should become fields, and *cells* is every detected cell, used to recognise
    (and suppress) underline candidates that are really a grid's ruling lines.
    """
    img_h, img_w = gray.shape
    blur  = cv2.GaussianBlur(gray, (3, 3), 0)
    _, bw = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

    hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(15, img_w // 40), 1))
    vk = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(15, img_h // 40)))
    h_lines = cv2.morphologyEx(bw, cv2.MORPH_OPEN, hk)
    v_lines = cv2.morphologyEx(bw, cv2.MORPH_OPEN, vk)
    grid = cv2.dilate(cv2.add(h_lines, v_lines), np.ones((3, 3), np.uint8))

    # Cells are the white regions enclosed by the grid lines.
    inv = cv2.bitwise_not(grid)
    n, _, stats, _ = cv2.connectedComponentsWithStats(inv, 8)
    cells = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if x <= 1 or y <= 1 or x + w >= img_w - 1 or y + h >= img_h - 1:
            continue                              # background / border-touching
        if w < CELL_MIN_W_PX or h < CELL_MIN_H_PX:
            continue
        if w > img_w * CELL_MAX_W_RATIO:
            continue
        if area < CELL_SOLIDITY * w * h:
            continue
        cells.append((x, y, w, h))

    empty_cells = [cell for cell in cells if cell_is_blank(gray, cell)]
    return empty_cells, cells

# ── underline-segment detection ───────────────────────────────────────────────

def is_grid_ruling(seg: tuple[int, int, int, int],
                   cells: list,
                   empty_cells: list) -> bool:
    """Return ``True`` when *seg* is really a table's own ruling line.

    *seg* is ``(x, y, w, h)`` in image space.  A candidate is a ruling line when
    it runs along the top or bottom border of any detected cell, and is also
    rejected when it falls inside an empty cell, since that cell already becomes
    a field in its own right.  An inline blank printed *inside* a text-filled
    cell (e.g. Social History) is neither, so it survives as a text field.
    """
    x, y, w, h = seg
    mid_y = y + h // 2

    for cx, cy, cw, ch in cells:
        if x >= cx + cw or x + w <= cx:
            continue                                     # no horizontal overlap
        if (abs(mid_y - cy) <= CELL_BORDER_TOL_PX
                or abs(mid_y - (cy + ch)) <= CELL_BORDER_TOL_PX):
            return True

    pad = CELL_INSET_PX + CELL_BORDER_TOL_PX
    return any(ey - pad <= mid_y <= ey + eh + pad and x < ex + ew and x + w > ex
               for ex, ey, ew, eh in empty_cells)


def horizontal_strokes(gray: np.ndarray, min_width_px: int) -> list:
    """Return every horizontal stroke at least *min_width_px* wide.

    Each stroke is ``(x1, y1, x2, y2)`` in image space, and the result is
    deduplicated and ordered top-to-bottom, left-to-right.  Two kernel heights
    are opened in turn so that hairlines and heavier rules both survive.
    """
    blur  = cv2.GaussianBlur(gray, (3, 3), 0)
    _, bw = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

    strokes = set()
    for kernel_h in (2, LINE_MAX_HEIGHT_PX):
        kern  = cv2.getStructuringElement(
            cv2.MORPH_RECT, (min_width_px, kernel_h))
        lines = cv2.morphologyEx(bw, cv2.MORPH_OPEN, kern)
        contours, _ = cv2.findContours(
            lines, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for c in contours:
            x, y, w, h = cv2.boundingRect(c)
            if w >= min_width_px:
                strokes.add((x, y, x + w, y + h))

    return sorted(strokes, key=lambda s: (s[1], s[0]))


def detect_raw_segments(
    gray: np.ndarray,
    page_w_px: int,
    empty_cells: list,
    cells: list,
    boxes: list,
) -> list:
    """Return filtered blank-underline segments as ``(x1, y1, x2, y2)``."""
    min_w = int(page_w_px * LINE_MIN_WIDTH_RATIO)
    max_w = int(page_w_px * LINE_MAX_WIDTH_RATIO)

    raw = []
    for x1, y, x2, y2 in horizontal_strokes(gray, min_w):
        x, w, h = x1, x2 - x1, y2 - y
        # filter 1: full-width decorative rule
        if w > max_w:
            continue
        # filter 2: require blank space above (reject underlined text
        # or instructions).  Exception: a date underline carries exactly
        # two slash glyphs above it, which is still "blank enough" to be
        # a writable field.
        sample_y = max(0, y - ABOVE_BAND_PX)
        above = gray[sample_y:y, x:x + w]
        ink   = np.sum(above < DARK_THRESHOLD)
        if above.size > 0 and ink / above.size > ABOVE_MAX_DARK_RATIO:
            slashes = slash_centers_above(gray, x, y, x + w)
            if len(slashes) != DATE_SLASH_COUNT:
                continue
        # filter 3: ruling line of a fill-in grid, not a writable blank
        if is_grid_ruling((x, y, w, h), cells, empty_cells):
            continue
        # filter 4: an edge of a blank box, which is already a field
        if is_box_edge((x, y, w, h), boxes):
            continue
        # filter 5: heavy ink below (text underscores, not form blanks)
        bot = min(gray.shape[0], y + h + 8)
        below = gray[y + h:bot, x:x + w]
        if below.size and below.mean() < BELOW_INK_MEAN_MAX:
            continue
        raw.append((x, y, x + w, y + h))

    return raw

# ── blank-box detection ───────────────────────────────────────────────────────

def side_is_drawn(gray: np.ndarray, x: int, y_top: int, y_bot: int) -> bool:
    """Return ``True`` when a vertical edge is drawn down column *x*."""
    column = gray[y_top:y_bot,
                  max(0, x - BOX_SIDE_RUN_PX):x + BOX_SIDE_RUN_PX + 1]
    if column.size == 0:
        return False
    inked = column < BOX_SIDE_GRAY_MAX
    return bool(inked.any(axis=1).mean() >= BOX_SIDE_COVERAGE)


def overlaps_any_cell(box: tuple[int, int, int, int], cells: list) -> bool:
    """Return ``True`` when *box* lies over a cell of a detected table grid."""
    bx, by, bw, bh = box
    return any(bx < cx + cw and bx + bw > cx
               and by < cy + ch and by + bh > cy
               for cx, cy, cw, ch in cells)


def detect_boxes(gray: np.ndarray, page_w_px: int, cells: list) -> list:
    """Return ``(x, y, w, h)`` rectangles ruled as blanks to write inside.

    A blank box renders as two horizontal strokes of matching span, a short
    way apart, closed at both ends, with nothing printed between them.  Each
    stroke is paired with the nearest one below it that satisfies all four
    tests, so a column of ruled lines is never mistaken for a column of boxes.
    Rectangles belonging to a table grid are left to :func:`detect_tables`.
    """
    strokes = horizontal_strokes(gray, BOX_MIN_W_PX)
    max_w   = int(page_w_px * LINE_MAX_WIDTH_RATIO)
    paired: set[int] = set()
    boxes: list = []

    for i, top in enumerate(strokes):
        if i in paired or top[2] - top[0] > max_w:
            continue
        for j in range(i + 1, len(strokes)):
            bottom = strokes[j]
            gap    = bottom[1] - top[3]
            if gap > BOX_MAX_H_PX:
                break               # strokes are sorted, so no later one fits
            if j in paired or gap < BOX_MIN_H_PX:
                continue
            if (abs(bottom[0] - top[0]) > BOX_EDGE_TOL_PX
                    or abs(bottom[2] - top[2]) > BOX_EDGE_TOL_PX):
                continue
            if not (side_is_drawn(gray, top[0], top[3], bottom[1])
                    and side_is_drawn(gray, top[2], top[3], bottom[1])):
                continue
            p = BOX_PROBE_INSET_PX
            interior = gray[top[3] + p:bottom[1] - p, top[0] + p:top[2] - p]
            if (interior.size
                    and (interior < DARK_THRESHOLD).mean() > BOX_INTERIOR_INK):
                continue
            paired |= {i, j}
            boxes.append((top[0], top[1], top[2] - top[0], bottom[3] - top[1]))
            break

    return [box for box in boxes if not overlaps_any_cell(box, cells)]


def is_box_edge(seg: tuple[int, int, int, int], boxes: list) -> bool:
    """Return ``True`` when *seg* lies on, or inside, a detected blank box."""
    x, y, w, h = seg
    mid_y = y + h // 2
    return any(x < bx + bw and x + w > bx
               and by - BOX_EDGE_TOL_PX <= mid_y <= by + bh + BOX_EDGE_TOL_PX
               for bx, by, bw, bh in boxes)

# ── date-field classification ─────────────────────────────────────────────────

def gap_has_slash(gray: np.ndarray, seg_a: tuple, seg_b: tuple) -> bool:
    """Return ``True`` when the gap between two segments contains a slash."""
    x_start, x_end = seg_a[2], seg_b[0]
    if x_start >= x_end:
        return False
    y_top = max(0, min(seg_a[1], seg_b[1]) - 25)
    y_bot = max(seg_a[3], seg_b[3]) + 5
    region = gray[y_top:y_bot, x_start:x_end]
    if region.size == 0:
        return False
    return bool(np.sum(region < DARK_THRESHOLD) / region.size > DATE_SLASH_INK)


def slash_centers_above(gray: np.ndarray, x1: int, y1: int, x2: int) -> list:
    """Return x-centres of slash glyphs printed just above an underline.

    Only narrow ink clusters sitting in the line interior are reported.
    """
    band = gray[max(0, y1 - SLASH_BAND_PX):max(0, y1 - 3), x1:x2]
    if band.size == 0:
        return []
    inked = (band < DARK_THRESHOLD).sum(axis=0) >= SLASH_MIN_INK_ROWS
    clusters, start = [], None
    for i, v in enumerate(inked):
        if v and start is None:
            start = i
        elif not v and start is not None:
            clusters.append((start, i))
            start = None
    if start is not None:
        clusters.append((start, len(inked)))

    margin = SLASH_EDGE_MARGIN * (x2 - x1)
    centers = []
    for a, b in clusters:
        if SLASH_MIN_WIDTH_PX <= b - a <= SLASH_MAX_WIDTH_PX:
            cx = x1 + (a + b) // 2
            if x1 + margin < cx < x2 - margin:
                centers.append(cx)
    return centers


def split_date_line(x1: int, y1: int, x2: int, y2: int, centers: list) -> list:
    """Split one underline into three sub-fields around two slash centres."""
    c1, c2 = sorted(centers)
    p = SLASH_SPLIT_PAD_PX
    return [
        (x1,      y1, c1 - p, y2),
        (c1 + p,  y1, c2 - p, y2),
        (c2 + p,  y1, x2,     y2),
    ]


# classify_lines implements the two-pass date/text grouping as one cohesive
# algorithm; the nested-loop pass-1 search drives the branch count up, so the
# complexity rules are suppressed rather than fragmenting the logic.
def classify_lines(  # noqa: C901, PLR0912
        gray: np.ndarray, segments: list, page_w_px: int) -> list:
    """Classify underline segments into text- and date-field descriptors.

    Each result is ``('date', [s1, s2, s3])`` (three date sub-fields) or
    ``('text', x1, y1, x2, y2)`` (one text field).
    """
    segments = sorted(segments, key=lambda s: (s[1], s[0]))
    used: set = set()
    results: list[tuple] = []

    # pass 1: multi-segment dates  ___ / ___ / ___  (slashes BETWEEN segments)
    for i, s1 in enumerate(segments):
        if i in used or (s1[2] - s1[0]) > page_w_px * DATE_MAX_SEG_RATIO:
            continue
        for j, s2 in enumerate(segments):
            if (j <= i or j in used
                    or abs(s2[1] - s1[1]) > SAME_ROW_TOL_PX
                    or s2[0] <= s1[2]):
                continue
            if (not (0 < s2[0] - s1[2] <= DATE_MAX_GAP_PX)
                    or not gap_has_slash(gray, s1, s2)):
                continue
            if (s2[2] - s2[0]) > page_w_px * DATE_MAX_SEG_RATIO:
                continue
            for k, s3 in enumerate(segments):
                if (k <= j or k in used
                        or abs(s3[1] - s1[1]) > SAME_ROW_TOL_PX
                        or s3[0] <= s2[2]):
                    continue
                if (not (0 < s3[0] - s2[2] <= DATE_MAX_GAP_PX)
                        or not gap_has_slash(gray, s2, s3)):
                    continue
                if (s3[2] - s3[0]) > page_w_px * DATE_MAX_SEG_RATIO:
                    continue
                widths = sorted([s1[2] - s1[0], s2[2] - s2[0], s3[2] - s3[0]])
                if widths[0] / widths[2] < (1 - DATE_WIDTH_TOL):
                    continue
                used |= {i, j, k}
                results.append(("date", [s1, s2, s3]))
                break
            if i in used:
                break

    # pass 2: merge leftover collinear segments into single lines
    remaining = sorted((s for idx, s in enumerate(segments) if idx not in used),
                       key=lambda s: (s[1], s[0]))
    merged: list = []
    for r in remaining:
        if (merged and abs(r[1] - merged[-1][1]) <= SAME_ROW_TOL_PX
                and r[0] <= merged[-1][2] + LINE_MERGE_GAP_PX):
            p = merged[-1]
            merged[-1] = (p[0], min(p[1], r[1]),
                          max(p[2], r[2]), max(p[3], r[3]))
        else:
            merged.append(list(r))

    # continuous-line dates: one underline with two slashes above it
    for x1, y1, x2, y2 in merged:
        centers = slash_centers_above(gray, x1, y1, x2)
        if len(centers) == DATE_SLASH_COUNT:
            results.append(("date", split_date_line(x1, y1, x2, y2, centers)))
        else:
            results.append(("text", x1, y1, x2, y2))

    return results

# ── checkbox detection ────────────────────────────────────────────────────────

# detect_checkboxes walks the contour hierarchy with several cohesive geometric
# tests; keeping them inline reads better than extracting helpers, so C901 is
# suppressed.
def detect_checkboxes(gray: np.ndarray) -> list:  # noqa: C901
    """Return ``(x, y, w, h)`` boxes for empty hollow square checkboxes."""
    blur  = cv2.GaussianBlur(gray, (3, 3), 0)
    _, bw = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    contours, hierarchy = cv2.findContours(
        bw, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return []
    hierarchy = hierarchy[0]
    dark = gray < DARK_THRESHOLD
    boxes = []
    for i, c in enumerate(contours):
        if hierarchy[i][3] != -1 or hierarchy[i][2] == -1:
            continue                       # need outer contour with a hole
        x, y, w, h = cv2.boundingRect(c)
        if not (CB_MIN_SIDE_PX <= w <= CB_MAX_SIDE_PX
                and CB_MIN_SIDE_PX <= h <= CB_MAX_SIDE_PX):
            continue
        if abs(w - h) / max(w, h) > CB_ASPECT_TOL:
            continue
        # the largest hole must fill most of the box → thin border, not
        # a glyph stroke
        best, child = 0, hierarchy[i][2]
        while child != -1:
            _, _, cw, ch = cv2.boundingRect(contours[child])
            best = max(best, cw * ch)
            child = hierarchy[child][0]
        if best / (w * h) < CB_HOLE_RATIO:
            continue
        m = int(min(w, h) * 0.25)
        interior = dark[y + m:y + h - m, x + m:x + w - m]
        if interior.size and interior.mean() > CB_INTERIOR_INK:
            continue
        boxes.append((x, y, w, h))

    boxes.sort(key=lambda b: (b[1], b[0]))
    deduped: list = []
    for b in boxes:
        if any(abs(b[0] - d[0]) < CB_DEDUP_DIST_PX
               and abs(b[1] - d[1]) < CB_DEDUP_DIST_PX
               for d in deduped):
            continue
        deduped.append(b)
    return deduped

# ── coordinate helpers ────────────────────────────────────────────────────────

def px_to_pt(val: float, img_dim_px: float, page_dim_pt: float) -> float:
    """Convert a pixel measurement to PDF points."""
    return val * page_dim_pt / img_dim_px


def available_height_above(gray: np.ndarray, x1: int, y1: int, x2: int) -> int:
    """Return the clear pixel rows above an underline, up to any text."""
    for dy in range(1, MAX_FIELD_HEIGHT_PX + 1):
        row_y = y1 - dy
        if row_y < 0:
            return max(dy - 1, 1)
        strip = gray[row_y, x1:x2]
        ink   = np.sum(strip < DARK_THRESHOLD)
        if strip.size > 0 and ink / strip.size > TEXT_DARK_ROW_RATIO:
            return max(dy - 1, 1)
    return MAX_FIELD_HEIGHT_PX


def to_decimals(vals: list) -> Array:
    """Return *vals* as a pikepdf array of numbers rounded to 2 decimals."""
    return Array([Decimal(str(round(v, 2))) for v in vals])

# ── main processing ───────────────────────────────────────────────────────────

# process_pdf drives rendering, detection and PDF mutation for every page; the
# per-page closures and field loops push it past the statement/branch limits,
# but keeping one linear narrative is clearer than splitting it, so the
# complexity rules are suppressed.
def process_pdf(  # noqa: C901, PLR0912, PLR0915
        input_pdf: Path, output_pdf: Path) -> None:
    """Detect fields in *input_pdf*; write a fillable *output_pdf*."""
    print(f"Rendering pages from {input_pdf} …")  # noqa: T201  — progress
    pages = render_pages(input_pdf)

    pdf        = pikepdf.open(input_pdf)
    page_count = len(pdf.pages)

    if "/AcroForm" not in pdf.Root:
        pdf.Root.AcroForm = Dictionary(Fields=Array(), DR=Dictionary())
    acroform = pdf.Root.AcroForm
    if "/Fields" not in acroform:
        acroform.Fields = Array()

    if "/DR" not in acroform:
        acroform.DR = Dictionary()
    dr = acroform.DR
    if "/Font" not in dr:
        dr.Font = Dictionary()
    if "/Helv" not in dr.Font:
        dr.Font.Helv = pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica))
    if "/ZaDb" not in dr.Font:
        dr.Font.ZaDb = pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.Type1, BaseFont=Name("/ZapfDingbats")))
    # Tell viewers to (re)generate field appearance streams so typed/checked
    # content is rendered — and therefore printable.
    acroform.NeedAppearances = True

    field_index = 0

    for page_num, (img, page) in enumerate(zip(pages, pdf.pages,
                                               strict=True)):
        print(f"  Page {page_num + 1}/{page_count} …",  # noqa: T201
              end=" ", flush=True)

        gray         = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        img_h, img_w = gray.shape

        mb    = page.MediaBox
        pt_x0 = float(mb[0])
        pt_y0 = float(mb[1])
        pt_w  = float(mb[2]) - pt_x0
        pt_h  = float(mb[3]) - pt_y0

        # These per-page helpers are defined and called entirely within this one
        # loop iteration, so B023 (deferred binding of the loop variables they
        # close over) cannot actually occur — suppress it on each reference.
        def to_pdf_x(px: float) -> float:
            return pt_x0 + px_to_pt(px, img_w, pt_w)  # noqa: B023

        def to_pdf_y(py: float) -> float:
            return pt_y0 + pt_h - px_to_pt(py, img_h, pt_h)  # noqa: B023

        def make_text_rect(px_x1: float, px_y1: float, px_x2: float) -> list:
            avail_px = available_height_above(
                gray, int(px_x1), int(px_y1), int(px_x2))  # noqa: B023
            lly      = to_pdf_y(px_y1)
            h_pt     = max(px_to_pt(avail_px, img_h, pt_h),  # noqa: B023
                           MIN_FIELD_HEIGHT_PT)
            return [to_pdf_x(px_x1), lly, to_pdf_x(px_x2), lly + h_pt]

        def make_cell_rect(px_x: float, px_y: float,
                           px_w: float, px_h: float,
                           inset: int = CELL_INSET_PX) -> list:
            i = inset
            return [
                to_pdf_x(px_x + i),
                to_pdf_y(px_y + px_h - i),
                to_pdf_x(px_x + px_w - i),
                to_pdf_y(px_y + i),
            ]

        def make_checkbox_rect(px_x: float, px_y: float,
                               px_w: float, px_h: float) -> list:
            return [
                to_pdf_x(px_x),
                to_pdf_y(px_y + px_h),
                to_pdf_x(px_x + px_w),
                to_pdf_y(px_y),
            ]

        def add_text_field(rect: list, name: str) -> None:
            ref = pdf.make_indirect(Dictionary(
                Type=Name.Annot, Subtype=Name.Widget, FT=Name.Tx,
                T=String(name), Rect=to_decimals(rect), F=4,
                DA=String("/Helv 10 Tf 0 g"), MK=Dictionary()))
            page.Annots.append(ref)  # noqa: B023
            acroform.Fields.append(ref)

        def add_checkbox(rect: list, name: str) -> None:
            ref = pdf.make_indirect(Dictionary(
                Type=Name.Annot, Subtype=Name.Widget, FT=Name.Btn,
                T=String(name), Rect=to_decimals(rect), F=4,
                V=Name.Off, AS=Name.Off,
                DA=String("/ZaDb 0 Tf 0 g"), MK=Dictionary(CA=String("8"))))
            page.Annots.append(ref)  # noqa: B023
            acroform.Fields.append(ref)

        if "/Annots" not in page:
            page.Annots = Array()

        empty_cells, cells = detect_tables(gray)
        boxes        = detect_boxes(gray, img_w, cells)
        raw_segments = detect_raw_segments(
            gray, img_w, empty_cells, cells, boxes)
        classified   = classify_lines(gray, raw_segments, img_w)
        checkboxes   = detect_checkboxes(gray)

        cb_centers = [(x + w // 2, y + h // 2) for (x, y, w, h) in checkboxes]

        text_count = date_count = cell_count = cb_count = box_count = 0

        # table cells (skip any cell that contains a checkbox)
        for (x, y, w, h) in empty_cells:
            if any(x <= cx <= x + w and y <= cy <= y + h
                   for cx, cy in cb_centers):
                continue
            add_text_field(make_cell_rect(x, y, w, h),
                           f"cell_{page_num + 1}_{field_index}")
            field_index += 1
            cell_count += 1

        # boxes ruled as blanks to write inside
        for (x, y, w, h) in boxes:
            add_text_field(make_cell_rect(x, y, w, h, BOX_INSET_PX),
                           f"box_{page_num + 1}_{field_index}")
            field_index += 1
            box_count += 1

        # underlines and dates
        for item in classified:
            if item[0] == "date":
                for seg, suffix in zip(item[1], ("month", "day", "year"),
                                       strict=True):
                    x1, y1, x2, _ = seg
                    name = f"date_{page_num + 1}_{field_index}_{suffix}"
                    add_text_field(make_text_rect(x1, y1, x2), name)
                    field_index += 1
                date_count += 1
            else:
                _, x1, y1, x2, _y2 = item
                name = f"text_{page_num + 1}_{field_index}"
                add_text_field(make_text_rect(x1, y1, x2), name)
                field_index += 1
                text_count += 1

        # checkboxes
        for (x, y, w, h) in checkboxes:
            add_checkbox(make_checkbox_rect(x, y, w, h),
                         f"cb_{page_num + 1}_{field_index}")
            field_index += 1
            cb_count += 1

        print(  # noqa: T201
            f"{cell_count} cell, {box_count} box, {text_count} text, "
            f"{date_count} date, {cb_count} checkbox fields")

    pdf.save(output_pdf)
    print(f"\nSaved → {output_pdf}  ({field_index} fields total)")  # noqa: T201


def process(input_path: Path, output_pdf: Path) -> None:
    """Detect fields in *input_path*; write a fillable *output_pdf*.

    *input_path* may be a PDF or a word-processor document (``.docx``, a
    legacy ``.doc``, ``.odt`` or RTF); which one it is comes from the file's
    own structure, not its name.  A word-processor document is rendered to
    PDF by LibreOffice first, and that rendering supplies the page imagery
    the fields are placed on.
    """
    if sniff(input_path) is InputKind.PDF:
        process_pdf(input_path, output_pdf)
        return

    with tempfile.TemporaryDirectory() as tmp:
        print(f"Rendering {input_path} to PDF …")  # noqa: T201  — progress
        process_pdf(convert_to_pdf(input_path, Path(tmp)), output_pdf)


def main(argv: list[str] | None = None) -> None:
    """Run the command-line interface."""
    parser = argparse.ArgumentParser(
        prog="make_fillable",
        description="Convert a form PDF or Word document into a fillable "
                    "AcroForm PDF.")
    parser.add_argument("input", type=Path,
                        help="path to the input PDF or Word document")
    parser.add_argument("output", type=Path,
                        help="path to write the fillable PDF")
    args = parser.parse_args(argv)
    try:
        process(args.input, args.output)
    except (UnsupportedInputError, ConversionError) as exc:
        # Both mean the user handed us something we cannot read, or has no
        # LibreOffice to read it with; a usage error beats a traceback.
        parser.error(str(exc))


if __name__ == "__main__":
    main()
