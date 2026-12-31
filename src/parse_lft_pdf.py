#!/usr/bin/env python3
"""
parse_lft_pdf.py — ingest a Studio LFT programming PDF into day-manifests.

Studio LFT is a strictly-weightlifting VASA class, structurally unlike Studio
Red: a PDF page is a *table* (Training Prep / Main LFT / Accessory 1-2 /
Finisher, or LFT 1-4 for benchmark weeks), and — critically — one page can
cover TWO OR THREE calendar days at once (the same session runs on back to
back days, e.g. "06/07 July" = Monday AND Tuesday). The header line also
occasionally spans a month boundary ("31 July – 01/02 Aug").

Row/section boundaries are read from the PDF's own drawn table gridlines
(LTRect) rather than inferred from text baselines: a row's Name / Sets x
Reps / Coaching Notes cells wrap to different numbers of lines, so their
text visually overlaps adjacent rows — but the label-column cell rect for
each row gives its exact y-span, and the "Time Allotted" cell is one rect
merged across a whole section. Using those rects as ground truth avoids the
text-bleeding that a label-position heuristic runs into.

Usage:
    python3 src/parse_lft_pdf.py <pdf_path>            # print parsed JSON
    python3 src/parse_lft_pdf.py <pdf_path> --merge     # merge into lft-day-manifests.json
"""
from __future__ import annotations

import argparse
import copy
import json
import re
from datetime import date
from pathlib import Path

import pypdf
from pdfminer.high_level import extract_pages
from pdfminer.layout import LTTextContainer, LTTextLine, LTRect

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MANIFESTS = ROOT / "data" / "lft-day-manifests.json"
DEFAULT_CORRECTIONS = ROOT / "data" / "lft-day-corrections.json"

MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7,
          "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}

SECTION_NAMES = {"Training Prep", "Main LFT", "Accessory 1", "Accessory 2",
                  "Finisher", "LFT 1", "LFT 2", "LFT 3", "LFT 4"}


def section_name_of(text: str) -> str | None:
    """The section a gray bar names, or None if the line isn't a bar.

    Usually the bar holds the bare name, but an author can tack an
    instruction onto it ("Finisher – USE BENCH not box to get to pull up
    bar."). Matching only the exact name there loses the whole section: its
    rows get folded into the section above and the bar's words leak into an
    exercise name. So accept the name plus a separator and anything after.
    """
    t = text.strip()
    for name in SECTION_NAMES:
        if t == name:
            return name
        if t.startswith(name) and re.match(r"\s*[-–—:,.]", t[len(name):]):
            return name
    return None

# Column x-bands are NOT hardcoded: the table has shifted right and widened
# between monthly exports (July/August start the Exercise column at x=70,
# September at x=101), so they're read per page from the table's own drawn
# header cells instead — see detect_columns().
COL_NAMES = ("label", "name", "setsreps", "notes", "time")

# Wording for the "where does the bench go" aside varies too much to
# enumerate ("Place Bench Against Wall in the GAP", "Bench stored in the
# GAP against Wall", "Bench in GAP against WALL") — just require "Bench"
# and one of the station names to both appear somewhere in the row.
class NotAWorkoutPage(ValueError):
    """A page that looks like it has a header but carries no workout."""


INSTRUCTION_RE = re.compile(r"(?=.*\bBench\b)(?=.*\b(?:Wall|GAP|RACK|ALLEY)\b)", re.I)

# A wrapped cell's last line can dip ~1pt past its row rect into the next
# row (font descenders) — this specific "where's the bench" aside is the one
# recurring case that lands in the NAME column rather than NOTES, so strip
# it from a real exercise name rather than try to reattach it correctly.
PLACEMENT_ASIDE_RE = re.compile(r"\b(Bench stored in[^.]*?(GAP|RACK|ALLEY|WALL)[^.]*|against WALL)\b", re.I)


def _near(a: float, b: float, tol: float = 3.0) -> bool:
    return abs(a - b) <= tol


# --------------------------------------------------------------------------- #
# Page text + gridline extraction
# --------------------------------------------------------------------------- #
def page_lines(page) -> list[tuple[float, float, float, str]]:
    """[(x0, y0, x1, text)] for every text line on the page."""
    out = []
    for el in page:
        if isinstance(el, LTTextContainer):
            for line in el:
                if isinstance(line, LTTextLine):
                    t = line.get_text().strip()
                    if t:
                        out.append((line.x0, line.y0, line.x1, t))
    return out


def page_rects(page) -> list[tuple[float, float, float, float]]:
    return [(r.x0, r.x1, r.y0, r.y1) for r in page if isinstance(r, LTRect)]


def month_num(name: str) -> int:
    return MONTHS[name.strip().lower()[:3]]


def parse_header(raw: str, year: int, fallback_ym: tuple[int, int] | None = None) -> dict:
    """Parse the 'Week N ... / B-Mark ...' header into structured fields."""
    raw = raw.strip()
    m = re.match(r"^Week\s*(\d+)\s*(.*)$", raw, re.I)
    if m:
        week_num = int(m.group(1))
        rest = m.group(2)
        kind = "build"
    else:
        # A benchmark/testing week heads its pages with "B-Mark", or from
        # September "Deload" — same kind of week either way.
        m2 = re.match(r"^(?:B-Mark|Deload)\s*(.*)$", raw, re.I)
        if not m2:
            raise ValueError(f"unrecognized page header {raw!r}")
        week_num = None
        rest = m2.group(1)
        kind = "benchmark"

    # The block label has been "Build B<n>" every month so far, then a
    # differently-named block ("Pump B<n>") showed up starting August —
    # don't assume the word, just match "<Word> B<digit>...".
    lm = re.search(r"([A-Za-z]+\s*B\d.*|Benchmark\s*Day\s*\d+)", rest, re.I)
    if not lm:
        # No block label at all. Every workout page carries one; a divider
        # page can still open with words the header matcher likes ("WEEK 3:
        # THE TARGET SET", "WEEK 4 (JAN 25 - JAN 31) | THE START OF A NEW
        # 3-WEEK CYCLE"). Say so plainly so the caller skips the page
        # instead of dying on it.
        raise NotAWorkoutPage(f"no block label in page header {raw!r}")
    date_part = rest[: lm.start()].strip(" -–")
    label = re.sub(r"\s+", " ", lm.group(1).strip())

    # Find every "day-group month" pair in the date portion directly, rather
    # than splitting on a dash first — a cross-month range is sometimes
    # dash-separated ("31 July – 01/02 Aug") and sometimes not ("31 Aug 01
    # Sept"), and scanning for the pattern anywhere handles both the same way.
    dates = []
    pairs = re.findall(r"([\d/]+)\s+([A-Za-z]+)", date_part)
    if pairs:
        # A December export runs into the new year, and the page that does
        # has carried the OLD year written next to the month ("01/02/03 Jan
        # 2026" on a December 2026 sheet). Trust the running order over the
        # typed year: a month earlier than the page before it is next year.
        yr = year
        if fallback_ym and month_num(pairs[0][1]) < fallback_ym[1]:
            yr = fallback_ym[0] + 1
        for days_str, month_str in pairs:
            mo = month_num(month_str)
            for d in days_str.split("/"):
                dates.append(f"{yr:04d}-{mo:02d}-{int(d):02d}")
    elif re.fullmatch(r"[\d/]+", date_part.strip()) and fallback_ym:
        # Some pages leave the month off altogether ("Week 2 16/17/18 –
        # Brawn B2 ..."). Pages run in date order, so the month is the one
        # the previous page ended in — rolling over if the day numbers do.
        fy, fm = fallback_ym
        prev_day = 0
        for d in date_part.strip().split("/"):
            day = int(d)
            if day < prev_day:
                fm, fy = (1, fy + 1) if fm == 12 else (fm + 1, fy)
            dates.append(f"{fy:04d}-{fm:02d}-{day:02d}")
            prev_day = day
    else:
        raise ValueError(f"unparsable date range {date_part!r} in header {raw!r}")

    focus_m = re.search(r"(Lower|Upper|Full)\s*$", label, re.I)
    if focus_m:
        focus = focus_m.group(1).capitalize()
    elif kind == "benchmark":
        # A benchmark week's days sit in the same weekly slots as a normal
        # week — Day 1 Mon/Tue lower, Day 2 Wed/Thu upper, Day 3 Fri-Sun
        # full — even though the label doesn't spell the focus out.
        day_m = re.search(r"Day\s*(\d+)", label, re.I)
        focus = {"1": "Lower", "2": "Upper", "3": "Full"}.get(day_m.group(1) if day_m else "", "Full")
    else:
        focus = None

    return {"week": week_num, "kind": kind, "label": label, "dates": dates, "focus": focus}


def find_header_line(lines) -> str | None:
    """The "Week 3 02/03 Dec – Power B2 – W3 Day 2 Upper" line at the top.

    It is usually one text run, but the December export splits it: the
    "B-MARK" tag sits in its own run and the dates and label in another,
    on the same baseline. Taking only the first run would hand parse_header
    a bare "B-MARK" with no dates in it, so stitch the rest of the line
    back on by baseline before returning it.
    """
    for x0, y, x1, t in lines:
        if re.match(r"^(Week\s*\d+|B-Mark|Deload)", t.strip(), re.I):
            rest = sorted(
                (ox0, ot) for ox0, oy, ox1, ot in lines
                if abs(oy - y) < 2 and ox0 > x0
            )
            return re.sub(r"\s+", " ", " ".join([t] + [ot for _, ot in rest])).strip()
    return None


def find_session_notes(lines, table_header_top: float, cols) -> str:
    """The paragraph beside the 'Session / Notes' label, above the table header row."""
    # Bound above by the page's own "Week N ..." header line: the notes
    # always sit between it and the table, and the "studio lft" logo — the
    # thing this bound exists to keep out — sits above it.
    #
    # The "Session"/"Notes" label is NOT the bound. It is vertically centred
    # in its cell, so a tall notes block starts well above it: the January
    # 2027 sheets open with an OVERVIEW paragraph that sat four lines higher
    # and was being thrown away, leaving the note starting mid-sentence.
    divider = cols["name"][0]
    header_ys = [y for x0, y, x1, t in lines
                 if re.match(r"^(Week\s*\d+|B-Mark|Deload)", t.strip(), re.I)]
    if header_ys:
        ceiling = min(header_ys) - 2
    else:
        label_ys = [y for x0, y, x1, t in lines if x0 < divider and t.strip() in ("Session", "Notes")]
        ceiling = max(label_ys) + 8 if label_ys else 1e9
    # Bound below by the table header row's top edge, which IS this cell's
    # bottom edge. The paragraph's last line lands within a point of that
    # boundary — above it in some months' layouts, a hair below it in
    # others — so any padding inward silently drops it and the note ends
    # mid-sentence ("... Press Focus (form and"). Allow a few points either
    # way: the header's own labels sit ~15pt lower, a full row down, so
    # there is nothing else this band can reach.
    frags = [(y, t) for x0, y, x1, t in lines if x0 >= divider and table_header_top - 3 <= y < ceiling]
    frags.sort(key=lambda z: -z[0])
    return re.sub(r"\s+", " ", " ".join(t for y, t in frags)).strip()


def col_text(lines, xlo, xhi, ylo, yhi) -> str:
    # Row rects are edge-to-edge with zero gap between them, so any tolerance
    # here would pull a neighboring row's text across the shared boundary —
    # keep this tight and let callers widen ylo/yhi explicitly when (and only
    # when) there is no adjacent row to bleed into (e.g. the page's last row).
    frags = [(y, t) for x0, y, x1, t in lines if xlo <= x0 < xhi and ylo - 0.3 <= y <= yhi + 0.3]
    frags.sort(key=lambda z: -z[0])
    return re.sub(r"\s+", " ", " ".join(t for y, t in frags)).strip()


# --------------------------------------------------------------------------- #
# Geometry: rows and sections from the drawn table gridlines
# --------------------------------------------------------------------------- #
def detect_columns(rects, lines) -> tuple[dict, tuple[float, float]]:
    """Column x-bands and the header row's (y0, y1), read from the table's
    own drawn header cells.

    These can't be hardcoded: the table has shifted right and widened
    between monthly exports. But the header row is always drawn as five
    cells — label / Exercise / Sets x Reps / Coaching Notes / Time
    Allotted — so take the boundaries straight from those.
    """
    header_ys = sorted({round(ly, 2) for lx0, ly, lx1, t in lines if t.strip() == "Exercise"}, reverse=True)
    for y in header_ys:
        # The header label can sit a fraction of a point below its own cell
        # (the same font-descender slop seen throughout), hence the padding.
        spans: dict[tuple[float, float], tuple[float, float]] = {}
        for x0, x1, y0, y1 in rects:
            if y0 - 2 <= y <= y1 + 2 and 5 < (y1 - y0) < 40:
                spans[(round(x0, 1), round(x1, 1))] = (y0, y1)
        cells = sorted(spans)
        # The page-border rect spans every column — drop anything that
        # contains another candidate outright.
        inner = [c for c in cells if not any(o != c and c[0] <= o[0] and o[1] <= c[1] for o in cells)]
        if len(inner) == len(COL_NAMES):
            return dict(zip(COL_NAMES, inner)), spans[inner[0]]
    raise ValueError("could not locate the table header row")


def find_row_rects(rects, lines, header_y: tuple[float, float], cols) -> list[tuple[str, float, float]]:
    """[(label, y0, y1)] for every genuine labeled row.

    Most rows have their own narrow label-column cell rect. A few
    "instruction" rows (e.g. "Place Bench Against Wall in the GAP") are drawn
    as one rect merged across the full row width instead — same detection,
    just a wider x0/x1 to accept.
    """
    label_lo, label_hi = cols["label"]
    table_hi = cols["time"][1]
    candidates = []
    for x0, x1, y0, y1 in rects:
        is_label_col = _near(x0, label_lo, 3) and _near(x1, label_hi, 3)
        is_full_width = _near(x0, label_lo, 3) and _near(x1, table_hi, 4) and (y1 - y0) < 25
        if not (is_label_col or is_full_width):
            continue
        if _near(y0, header_y[0]) and _near(y1, header_y[1]):
            continue  # the "BUILD" header cell itself
        for lx0, ly, lx1, t in lines:
            if lx0 >= label_hi or not (y0 - 0.5 <= ly <= y1 + 0.5):
                continue
            # Usually the label cell holds just "2a", but the PDF sometimes
            # renders the label and the start of the exercise name as one
            # fused text run ("2a Wide Grip Pull Up -") — match the label as
            # a prefix so the row is still found (build_row recovers the
            # name part). Finisher rows are labelled F, F1 or F2 depending
            # on the month; "\b" keeps this off the block label ("FOCUS").
            m = re.match(r"^(\d[a-e]?|F\d?)\b", t.strip())
            if m:
                candidates.append((m.group(1), y0, y1, ly))
                break

    # A label fragment sitting right at a shared rect boundary can satisfy
    # two adjacent rects' tolerance padding at once (a rare rendering
    # duplicate — two rects, one real label) — keep only the rect that
    # contains it WITHOUT the padding, i.e. the one it actually belongs to,
    # so the same row doesn't get parsed twice.
    by_label_pos: dict[tuple[str, float], tuple[str, float, float, bool]] = {}
    for label, y0, y1, ly in candidates:
        key = (label, round(ly, 1))
        exact = y0 <= ly <= y1
        if key not in by_label_pos or (exact and not by_label_pos[key][3]):
            by_label_pos[key] = (label, y0, y1, exact)

    out = [(label, y0, y1) for label, y0, y1, exact in by_label_pos.values()]
    out.sort(key=lambda z: -z[1])
    return out


def find_section_bars(lines, header_y: tuple[float, float]) -> list[tuple[str, float, float]]:
    """[(section_name, y, y)] anchored on the section-header text itself.

    These gray bars don't reliably get their own distinct fill rect (some
    share one with an adjacent instruction row), but the label text is
    always there — so anchor on the text position directly instead.
    """
    out = []
    for x0, y, x1, t in lines:
        name = section_name_of(t)
        if name and not (_near(y, header_y[0], 2) or _near(y, header_y[1], 2)):
            out.append((name, y, y))
    out.sort(key=lambda z: -z[1])
    return out


def find_time_rects(rects, header_y: tuple[float, float], cols) -> list[tuple[float, float]]:
    """[(y0, y1)] for merged 'Time Allotted' cells (one per section, spans its rows)."""
    time_lo, time_hi = cols["time"]
    width = time_hi - time_lo
    out = []
    for x0, x1, y0, y1 in rects:
        # The merged body cells don't always start exactly at the header
        # cell's left edge — some pages inset them — so accept any rect that
        # sits inside the column and covers most of its width.
        if x0 >= time_lo - 4 and x1 <= time_hi + 4 and (x1 - x0) > width * 0.5:
            if _near(y0, header_y[0]) and _near(y1, header_y[1]):
                continue
            out.append((y0, y1))
    return out


# --------------------------------------------------------------------------- #
# Row / section assembly
# --------------------------------------------------------------------------- #
def _dead_zone_floor(row_rects, ry0) -> float:
    """Row rects don't always touch edge-to-edge — some pages leave a few
    points of unclaimed space between one row and the next (no rect claims
    it at all). A short aside's trailing word can land in that dead zone
    rather than in either neighboring rect. Returns the y just above the
    nearest row-rect below this one (or 0, the page floor, if there is
    none) — safe to read down to, since by definition no OTHER labeled row
    claims that space.
    """
    below = [r[2] for r in row_rects if r[2] <= ry0 + 0.5]
    return max(below) if below else 0


def _col_spillover(content_lines, xlo, xhi, ry0, ry1, fallback_line_height=11.5, require_re=None,
                    dip_threshold=3.0):
    """A wrapped cell's last line or two can render just past its own row's
    bottom edge, into the next row's own rect — the same font-descender-style
    bleed already handled for the Name column (see name_y_bounds), but here
    for a column with no video-link anchor to correct against (Sets x Reps,
    Coaching Notes).

    Many rows' genuine, complete text just doesn't happen to end with
    sentence-ending punctuation (a short cue phrase, not always a full
    sentence) — so "does the text look finished" isn't a safe signal on its
    own, and neither is "is there a same-ish-sized gap to the next line
    below": a legitimately different row can start close enough below to
    fool a pure line-height comparison. The one thing that's reliably true
    only for a genuine dip: the FIRST candidate line below sits within a
    couple points of ry0 itself — this row's own drawn boundary — not
    merely "close to the last line we kept". A different row's own content
    starting fresh is a full line-height or more below that boundary.

    require_re additionally requires that first line to match a pattern
    (e.g. a location tag always starts with "(").

    Returns (extra_text, claimed_y) — claimed_y is the y of the lowest
    absorbed line (or None if nothing was absorbed), so the caller can keep
    the row below from re-reading that same line as its own.
    """
    own = sorted(
        [(y, t) for x0, y, x1, t in content_lines if xlo <= x0 < xhi and ry0 - 0.3 <= y <= ry1 + 0.3],
        key=lambda z: -z[0],
    )
    line_height = (own[-2][0] - own[-1][0]) if len(own) >= 2 else fallback_line_height
    if line_height <= 0:
        line_height = fallback_line_height
    below = sorted(
        [(y, t) for x0, y, x1, t in content_lines
         if xlo <= x0 < xhi and ry0 - line_height * 3 <= y < ry0 - 0.3],
        key=lambda z: -z[0],
    )
    if not below or ry0 - below[0][0] > dip_threshold:
        return "", None  # nothing sits right at the boundary — no dip here
    if require_re and not require_re.match(below[0][1].strip()):
        return "", None

    # Absorb only this one line. A second line, even one that's gap-close,
    # can't be told apart from the row below's own genuine second line of
    # notes by gap alone (both happen within a normal line-height of each
    # other) — chaining further risks swallowing a whole neighboring cell,
    # so a single dipped line is the limit.
    first_y, first_t = below[0]
    return first_t, first_y


def _claimed_down_to(content_lines, col, ry0, claim_y):
    """Fold col_text's own descender slop into this row's spillover claim.

    col_text keeps a line whose baseline sits a fraction of a point below the
    cell's bottom edge (fonts routinely render that way). Row rects are
    edge-to-edge, so that same line also sits a fraction of a point inside
    the NEXT row's rect, and both rows read it — the same sentence fragment
    then shows up on two consecutive movements. This row wins it: text dips
    down out of its own cell, never up out of the cell below. Report it as
    claimed, exactly like an absorbed spillover line, so the row below skips
    it.

    The boundary itself counts: a line whose baseline lands exactly on the
    shared edge belongs to the cell above it, and letting the row below have
    it too is what left an otherwise-empty row carrying a stray sentence.
    """
    xlo, xhi = col
    dipped = [y for x0, y, x1, t in content_lines if xlo <= x0 < xhi and ry0 - 0.3 <= y <= ry0]
    if not dipped:
        return claim_y
    lowest = min(dipped)
    return lowest if claim_y is None else min(claim_y, lowest)


def build_row(lines, label, y0, y1, canon, cols, name_y_bounds=None, row_rects=(),
              sr_ceiling=None, notes_ceiling=None) -> dict:
    name = col_text(lines, *cols["name"], y0, y1)
    # A line the row above already claimed as its own spillover (see
    # _col_spillover) sits geometrically inside this row's rect too — cap
    # the read just below it so it doesn't also show up here, duplicated.
    sr_y1 = min(y1, sr_ceiling) if sr_ceiling is not None else y1
    notes_y1 = min(y1, notes_ceiling) if notes_ceiling is not None else y1
    setsreps_raw = col_text(lines, *cols["setsreps"], y0, sr_y1)
    notes = col_text(lines, *cols["notes"], y0, notes_y1)

    # An instruction row's Sets x Reps cell never contains a digit — a real
    # exercise's always does, even when a stray location fragment bleeds
    # into it (e.g. "3-5RM (bench in GAP"), so gate on that first (see
    # _looks_like_instruction). A few pages render the whole "where's the
    # bench" aside shifted right into the Sets x Reps column instead of the
    # Name column, so check both.
    if (not re.search(r"\d", setsreps_raw) and "Bench" in f"{name} {setsreps_raw}"
            and not INSTRUCTION_RE.search(f"{name} {setsreps_raw}")):
        # Mentions "Bench" but not yet a station name — the station name may
        # have dipped into an unclaimed dead zone below this row (see
        # _dead_zone_floor). Retry with the floor extended that far.
        floor = _dead_zone_floor(row_rects, y0)
        if floor < y0:
            setsreps_raw = col_text(lines, *cols["setsreps"], floor, y1)
            name = col_text(lines, *cols["name"], floor, y1)

    if not re.search(r"\d", setsreps_raw) and INSTRUCTION_RE.search(f"{name} {setsreps_raw}"):
        # The row above can dip its own name text down into this row's NAME
        # cell (see _instruction_own_start_y) — trim anything above where
        # the instruction's own text actually starts so that spillover
        # doesn't get reported as part of the instruction.
        instr_y = _instruction_own_start_y(lines, y0, y1, cols)
        if instr_y is not None:
            name = col_text(lines, *cols["name"], y0, instr_y)
        instruction = re.sub(r"\s+", " ", f"{name} {setsreps_raw}").strip()
        return {"label": label, "instruction": instruction, "notes": notes}

    if name_y_bounds is not None:
        # A row's rect height follows its NOTES cell, which can be shorter
        # than a 2-line wrapped exercise NAME — the name's second line then
        # spills into the next row. Each real exercise has exactly one demo
        # video link though, so its Y position (and the next exercise's)
        # bounds the true name text regardless of the row rect's height.
        ny0, ny1 = name_y_bounds
        name = col_text(lines, *cols["name"], ny0, ny1)

    # The label cell sometimes carries the first line of the exercise name
    # fused onto the label itself ("2a Wide Grip Pull Up -"); that text
    # never reaches the Name column, so pull it back out here. Runs after
    # the name_y_bounds correction, which re-reads the Name column and would
    # otherwise drop it again.
    fused_label = re.match(r"^\d[a-e]?\s+(\S.*)$", col_text(lines, *cols["label"], y0, y1))
    if fused_label:
        name = f"{fused_label.group(1)} {name}".strip()

    # Rarely, the whole row (Name + Sets x Reps + start of Coaching Notes)
    # renders as one fused PDF text line instead of three separate ones —
    # recognizable because Sets x Reps then reads back completely empty even
    # though the row clearly isn't blank. The real exercise name always ends
    # right before the Sets x Reps token begins (either the word "Build" or
    # a bare digit), so split there. Must run after the name_y_bounds
    # correction above, since that re-reads the Name column from scratch and
    # would otherwise pull the un-split fused text right back in.
    if not setsreps_raw.strip():
        fuse_m = re.search(r"^(.*?[a-z])\s+(Build\b.*|\d.*)$", name)
        if fuse_m:
            name, setsreps_raw = fuse_m.group(1), fuse_m.group(2)

    if not setsreps_raw and len(name) + len(notes) < 20:
        return None  # genuinely blank table row, left unused that day

    # A trailing lettered row with no exercise and no sets, carrying only a
    # coaching note, is how the programming hangs a rest instruction off the
    # end of a superset ("3c — Rest 60-90s between sets"). It isn't a
    # movement, so render it as the note it is rather than as an exercise
    # with a blank name.
    if not name and not setsreps_raw.strip() and notes:
        return {"label": label, "instruction": notes, "notes": ""}

    # Same idea, but with the instruction typed into the Sets x Reps cell
    # instead ("3c — USE Bench for chin up – NOT BOX!"). A real exercise row
    # always has a name or a number in that cell, so a nameless row whose
    # sets cell is pure prose is an instruction too. Catching it on shape
    # rather than on keywords means the next safety note phrased a new way
    # still lands as a note instead of a blank exercise.
    if not name and setsreps_raw.strip() and not re.search(r"\d", setsreps_raw):
        instruction = re.sub(r"\s+", " ", setsreps_raw).strip()
        return {"label": label, "instruction": instruction, "notes": notes}

    # A location tag ("(in the RACK)") is the one recurring thing that dips
    # out of Sets x Reps into the next row — require the first absorbed
    # fragment to actually look like one, so an unrelated nearby line at a
    # similar gap doesn't get pulled in by coincidence.
    sr_spill, sr_claim_y = _col_spillover(lines, *cols["setsreps"], y0, y1, require_re=re.compile(r"^\("))
    if sr_spill:
        setsreps_raw = f"{setsreps_raw} {sr_spill}".strip()
    notes_spill, notes_claim_y = _col_spillover(lines, *cols["notes"], y0, y1)
    if notes_spill:
        notes = f"{notes} {notes_spill}".strip()
    sr_claim_y = _claimed_down_to(lines, cols["setsreps"], y0, sr_claim_y)
    notes_claim_y = _claimed_down_to(lines, cols["notes"], y0, notes_claim_y)

    name = re.sub(r"\s+", " ", PLACEMENT_ASIDE_RE.sub("", name)).strip()

    # Rarely, the PDF renders a Sets x Reps cell and the start of the
    # Coaching Notes cell as one continuous text run instead of two. Genuine
    # Sets x Reps values are always short, even the wordy ones ("Build to
    # heavy 6", "Build to a heavy 4 for today"), so only treat this as a
    # merged cell — and split the real notes sentence back out — when the
    # cell is both long and carries a real multi-word sentence.
    prose_m = re.search(r"\b[A-Z][a-z]+(?:\s+[a-z]+){3,}", setsreps_raw)
    if prose_m and len(setsreps_raw) > 40:
        notes = f"{setsreps_raw[prose_m.start():]} {notes}".strip()
        setsreps_raw = setsreps_raw[: prose_m.start()].strip()

    loc_m = re.search(r"\(([^)]*)\)", setsreps_raw)
    location = loc_m.group(1).strip() if loc_m else None
    sets_reps = re.sub(r"\([^)]*\)", "", setsreps_raw).strip(" ,")

    return {
        "label": label,
        "name": canon(name) if name else name,
        "sets_reps": sets_reps,
        "location": location,
        "notes": notes,
        "_y": (y0, y1),
        "_sr_claim_y": sr_claim_y,
        "_notes_claim_y": notes_claim_y,
    }


def _looks_like_instruction(content_lines, ry0, ry1, cols, row_rects=()) -> bool:
    # A real exercise sometimes has a stray location fragment bleed into its
    # own Sets x Reps cell (e.g. "3-5RM (bench in GAP") — that still starts
    # with a genuine reps value, unlike an instruction row's Sets x Reps
    # cell, which never contains a digit even when the whole "where's the
    # bench" aside renders shifted into that column instead of Name. Gate on
    # that first so a real lift whose bled-in fragment happens to mention
    # "Bench"+a station name doesn't get misclassified.
    setsreps_raw = col_text(content_lines, *cols["setsreps"], ry0, ry1)
    if re.search(r"\d", setsreps_raw):
        return False
    name = col_text(content_lines, *cols["name"], ry0, ry1)
    combined = f"{name} {setsreps_raw}"
    if INSTRUCTION_RE.search(combined):
        return True
    if "Bench" in combined:
        # The station name may have dipped into an unclaimed dead zone below
        # this row (see _dead_zone_floor) — retry with the floor extended.
        floor = _dead_zone_floor(row_rects, ry0)
        if floor < ry0:
            wide_name = col_text(content_lines, *cols["name"], floor, ry1)
            wide_sr = col_text(content_lines, *cols["setsreps"], floor, ry1)
            return bool(INSTRUCTION_RE.search(f"{wide_name} {wide_sr}"))
    return False


def _looks_empty(content_lines, ry0, ry1, cols) -> bool:
    """A genuinely blank table row (left unused that day) has no Sets x Reps
    and next to nothing in NAME/NOTES — any text there is just a wrapped
    continuation line bleeding down from the row above (a single trailing
    word or sentence fragment), not real content of its own. Checking NAME
    too (not just NOTES) matters for instruction rows whose whole aside
    lives in the NAME cell with nothing in NOTES at all.
    """
    setsreps_raw = col_text(content_lines, *cols["setsreps"], ry0, ry1)
    name = col_text(content_lines, *cols["name"], ry0, ry1)
    notes = col_text(content_lines, *cols["notes"], ry0, ry1)
    return not setsreps_raw and len(name) + len(notes) < 20


def _instruction_own_start_y(content_lines, ry0, ry1, cols) -> float | None:
    """Within an instruction row, the instruction phrase itself is reliably
    the LOWEST line(s) in its NAME cell — accumulate lines bottom-up until
    they alone satisfy INSTRUCTION_RE. Anything still above that point is
    spillover from the real exercise row above it (its name dipped past its
    own row's bottom edge into this one — the same font-descender bleed
    seen elsewhere, just bad enough here to cross a row boundary). Returns
    the y of the topmost line that's part of the instruction's own text.
    """
    frags = sorted(
        [(y, t) for x0, y, x1, t in content_lines
         if cols["name"][0] <= x0 < cols["name"][1] and ry0 - 0.3 <= y <= ry1 + 0.3],
        key=lambda z: z[0],
    )
    acc = []
    for y, t in frags:
        acc.append((y, t))
        combined = re.sub(r"\s+", " ", " ".join(tt for _, tt in acc)).strip()
        if INSTRUCTION_RE.search(combined):
            return y
    return None


def _name_y_bounds_for_rows(rows_in_section, row_rects, is_instruction, is_empty, all_links, content_lines, cols) -> dict:
    """Match this section's real (non-instruction, non-empty) rows to its
    video links ordinally, matched per-SECTION rather than per-page: a
    miscount in one section (an unusually-worded aside the instruction
    regex misses) would otherwise disable the correction for the whole
    page, including sections that line up cleanly.
    """
    if not all_links:
        return {}
    rows_sorted = sorted(rows_in_section, key=lambda r: -r[1])
    real_rows = [r for r in rows_sorted if not is_instruction.get(r) and not is_empty.get(r)]
    if not real_rows:
        return {}
    ylo = min(r[1] for r in real_rows) - 3
    yhi = max(r[2] for r in real_rows) + 3
    section_links = sorted((l for l in all_links if ylo <= l[1] <= yhi), key=lambda l: -l[1])
    if len(real_rows) != len(section_links):
        return {}

    link_ys = [y for x, y, uri in section_links]

    # Which line of a wrapped name the demo-video link anchors to differs
    # between exports: through December 2026 it sat on the name's FIRST
    # line, from January 2027 on its LAST. Guessing wrong shifts every name
    # in the section by a row, so build the windows both ways and keep
    # whichever reads back as a cleaner set of names (see _score_names).
    top_bounds = _link_bounds(real_rows, link_ys, row_rects, is_instruction,
                               all_links, content_lines, cols, anchor="first")
    bottom_bounds = _link_bounds(real_rows, link_ys, row_rects, is_instruction,
                                  all_links, content_lines, cols, anchor="last")
    if _score_names(bottom_bounds, content_lines, cols) > _score_names(top_bounds, content_lines, cols):
        return bottom_bounds
    return top_bounds


def _score_names(bounds, content_lines, cols) -> int:
    """How plausible a set of name windows is, as a whole.

    A section's exercises are distinct and each has a name, so the right
    windowing yields one non-empty, non-repeating name per row. The wrong
    one leaves rows empty and smears a name across two. Length is not a
    signal: some names really are long ("Double Trouble: KB clean, KB
    squat, KB RDL, Hop x 3e from BSS").
    """
    names = [col_text(content_lines, *cols["name"], lo, hi) for lo, hi in bounds.values()]
    score = sum(1 for n in names if n)
    score -= sum(1 for n in names if n and names.count(n) > 1)
    # A fragment of one row's name reappearing inside another's is the
    # signature of a window that straddles two rows.
    score -= sum(1 for i, a in enumerate(names) if a
                 for j, b in enumerate(names) if i != j and b and a != b and a in b)
    # The sharpest tell, and the one that breaks ties: a window shifted by a
    # row opens each name with the tail of the name above it
    # ("Countermovement Jump w/ stick" followed by "stick Barbell Front
    # Squat"). Correctly split names never hand a word over like that.
    for a, b in zip(names, names[1:]):
        if a and b and a.split()[-1].lower() == b.split()[0].lower():
            score -= 2
    return score


def _link_bounds(real_rows, link_ys, row_rects, is_instruction, all_links,
                  content_lines, cols, anchor) -> dict:
    bounds = {}
    if anchor == "last":
        for i, (lbl, ry0, ry1) in enumerate(real_rows):
            # The link ends this row's name, so the name runs from there up
            # to just under where the row above's name ended.
            top = (link_ys[i - 1] - 3) if i else ry1 + 3
            bounds[(lbl, ry0, ry1)] = (link_ys[i] - 3, top)
        return bounds
    for i, (lbl, ry0, ry1) in enumerate(real_rows):
        top = link_ys[i]
        if i + 1 < len(link_ys):
            bottom = link_ys[i + 1]
            # An instruction row's own placement note sits between this
            # exercise and the next one's link (which skips right over it,
            # since instruction rows carry no video) — don't let the name
            # window reach down into that row's own text.
            intervening = [r for r in row_rects if bottom <= r[2] <= ry0 + 0.5 and is_instruction.get(r)]
            if intervening:
                bottom = max(bottom, max(r[2] for r in intervening) + 1)
        else:
            # No next link within this section (this is its last real row).
            # The row's own bottom edge (ry0) isn't a safe floor: this row's
            # own name can dip a hair past it — same as the boundary between
            # any two rows — but there's no next-row link in THIS section to
            # bound against. Sections stack top-to-bottom with no
            # interleaving, so the next video link anywhere on the page (the
            # next section's first exercise) is still the right anchor.
            below_global = [y for x, y, uri in all_links if y < top - 3]
            bottom = max(below_global) if below_global else ry0
            # If the row-rect immediately below (whatever its exact gap —
            # some pages leave a few points of unclaimed space between rows
            # instead of touching edge-to-edge) is an instruction, its own
            # placement note may sit inside that gap — don't let the window
            # reach past where ITS OWN text actually starts.
            below_rects = [r for r in row_rects if r != (lbl, ry0, ry1) and r[2] <= ry0 + 0.5]
            following = max(below_rects, key=lambda r: r[2]) if below_rects else None
            if following and is_instruction.get(following):
                instr_y = _instruction_own_start_y(content_lines, following[1], following[2], cols)
                if instr_y is not None:
                    bottom = instr_y + 2
        bounds[(lbl, ry0, ry1)] = (bottom, top + 3)
    return bounds


def parse_page(page, canon, links: list[tuple[float, float, str]] | None = None,
                fallback_ym: tuple[int, int] | None = None, year: int = 2026) -> dict | None:
    lines = page_lines(page)
    header_raw = find_header_line(lines)
    if not header_raw:
        return None
    try:
        header = parse_header(header_raw, year=year, fallback_ym=fallback_ym)
    except NotAWorkoutPage:
        return None

    # Section-header text can dip a point or so past its own bar into the
    # row directly below (same font-descender effect as a wrapped cell's
    # last line) — strip exact section-name lines before any column
    # extraction so they can never leak into a neighboring row's content.
    content_lines = [l for l in lines if section_name_of(l[3]) is None]

    rects = page_rects(page)
    cols, table_header_y = detect_columns(rects, lines)
    session_notes = find_session_notes(lines, table_header_y[1], cols)

    row_rects = find_row_rects(rects, lines, table_header_y, cols)
    section_bars = find_section_bars(lines, table_header_y)
    time_rects = find_time_rects(rects, table_header_y, cols)

    # The very last row on the page has no sibling below it, so its bottom
    # edge is safe to extend — a wrapped cell's final line can dip a couple
    # points past the drawn rect (font descenders). Every interior boundary
    # keeps its exact bound since rows are edge-to-edge with zero gap.
    page_bottom_y0 = min((ry0 for _, ry0, ry1 in row_rects), default=None)

    is_instruction = {(lbl, ry0, ry1): _looks_like_instruction(content_lines, ry0, ry1, cols, row_rects)
                       for lbl, ry0, ry1 in row_rects}
    is_empty = {(lbl, ry0, ry1): _looks_empty(content_lines, ry0, ry1, cols) for lbl, ry0, ry1 in row_rects}
    deduped_links = dedupe_links(links) if links else []

    # Walk rows and section anchors together in top-to-bottom (descending y)
    # order and assign each row to whichever section anchor was most
    # recently seen — robust to the small numeric offsets between a section
    # anchor's exact y and where its first row's rect actually starts.
    # Position each row by its BOTTOM edge (ry0): a row's top edge can sit
    # slightly above its own section's text anchor (the anchor is padded
    # down from the top of its bar), but its bottom edge is always safely
    # below the anchor that introduces it.
    timeline = ([("section", sy, sname) for sname, sy, _ in section_bars] +
                [("row", ry0, (lbl, ry0, ry1)) for lbl, ry0, ry1 in row_rects])
    timeline.sort(key=lambda z: -z[1])

    sections: list[dict] = []
    current = None
    for kind, y, payload in timeline:
        if kind == "section":
            current = {"name": payload, "_rows": []}
            sections.append(current)
        elif current is not None:
            current["_rows"].append(payload)

    for sec in sections:
        rows_in_section = sec.pop("_rows")
        name_y_bounds = _name_y_bounds_for_rows(rows_in_section, row_rects, is_instruction, is_empty, deduped_links,
                                                 content_lines, cols)
        # Rows are built top-to-bottom (rows_in_section is already in that
        # order) so a row that claims spillover from below can tell the NEXT
        # row not to also read that same line as its own — otherwise it
        # shows up duplicated on both cards (it sits inside both rows'
        # rects, just semantically belongs to the one above).
        built = []
        sr_ceiling = notes_ceiling = None
        for lbl, ry0, ry1 in rows_in_section:
            row = build_row(content_lines, lbl, (0 if ry0 == page_bottom_y0 else ry0), ry1, canon, cols,
                             name_y_bounds.get((lbl, ry0, ry1)), row_rects, sr_ceiling, notes_ceiling)
            sr_ceiling = notes_ceiling = None
            if row is not None:
                if row.get("_sr_claim_y") is not None:
                    sr_ceiling = row["_sr_claim_y"] - 0.35
                if row.get("_notes_claim_y") is not None:
                    notes_ceiling = row["_notes_claim_y"] - 0.35
                built.append(row)
        exercises = [
            row for row in built
            if row is not None  # drop genuinely blank table rows
        ]

        # Merged Time Allotted cell: it usually spans every row in the
        # section, but an instruction row (a placement note alongside the
        # real lift) can sit outside it with its own blank time cell — so
        # match on any overlap with the section's row range, not full
        # containment, or a lone instruction row would hide a real time value.
        time_allotted, time_note = None, ""
        if rows_in_section:
            span_y0 = min(ry0 for _, ry0, ry1 in rows_in_section)
            span_y1 = max(ry1 for _, ry0, ry1 in rows_in_section)
            for ty0, ty1 in time_rects:
                if ty0 <= span_y1 + 2 and ty1 >= span_y0 - 2:
                    tf = [(y, t) for x0, y, x1, t in content_lines
                          if cols["time"][0] <= x0 < cols["time"][1] and ty0 - 1 <= y <= ty1 + 1]
                    tf.sort(key=lambda z: -z[0])
                    for y, t in tf:
                        if time_allotted is None and re.match(r"^\d+:\d\d$", t.strip()):
                            time_allotted = t.strip()
                        elif t.strip() != time_allotted:
                            time_note += (" " if time_note else "") + t
                    break

        sec["time_allotted"] = time_allotted
        sec["time_note"] = re.sub(r"\s+", " ", time_note).strip()
        # _y is kept for now: attach_videos matches links to rows by
        # position. strip_internal_keys() drops it once that's done.
        sec["exercises"] = [{k: v for k, v in ex.items() if k not in ("_sr_claim_y", "_notes_claim_y")}
                             for ex in exercises]

    return {"header": header, "session_notes": session_notes, "sections": sections, "_cols": cols}


# --------------------------------------------------------------------------- #
# Video-link matching (same technique as Studio Red: match by row position)
# --------------------------------------------------------------------------- #
def extract_video_links(pdf_path: Path) -> list[list[tuple[float, float, str]]]:
    reader = pypdf.PdfReader(str(pdf_path))
    out = []
    for page in reader.pages:
        links = []
        if "/Annots" in page:
            for a in page["/Annots"]:
                try:
                    o = a.get_object()
                    if o.get("/Subtype") != "/Link":
                        continue
                    act = o.get("/A", {})
                    if hasattr(act, "get_object"):
                        act = act.get_object()
                    uri = act.get("/URI") if act else None
                    rect = o.get("/Rect")
                    if uri and rect:
                        links.append((float(rect[0]), float(rect[1]), str(uri)))
                except Exception:
                    continue
        out.append(links)
    return out


def dedupe_links(links: list[tuple[float, float, str]]) -> list[tuple[float, float, str]]:
    """Collapse same-URI annotations that sit close together to one link.

    A wrapped 2-line exercise name gets one link annotation per line (same
    URI, both lines of the same cell) — left undeduped that consumes two
    slots in ordinal matching and shifts every later row by one.
    """
    deduped: list[tuple[float, float, str]] = []
    for x, y, uri in sorted(links, key=lambda l: -l[1]):
        # Collapse a *run* of the same URI rather than everything within a
        # fixed distance: a name wrapping to three lines spreads its three
        # annotations further apart than a two-line one, but they're always
        # consecutive. Runs also keep an exercise that genuinely appears
        # twice on a page (say prep and accessory) as two separate links.
        if deduped and deduped[-1][2] == uri:
            continue
        deduped.append((x, y, uri))
    return deduped


def attach_videos(parsed: dict, deduped_links: list[tuple[float, float, str]]) -> None:
    """Give each exercise the demo link that sits in its own row.

    Matched on the link's y against the row's own rect, not on its x or on
    the order links happen to appear: the annotations moved column between
    exports (July/August put them over the exercise name, September over
    the row label), and rows without a link are common, so anything
    x-filtered or purely ordinal drifts onto the wrong exercise.
    """
    remaining = sorted(deduped_links, key=lambda l: -l[1])
    for sec in parsed["sections"]:
        pending: list[tuple[float, float]] = []
        for ex in sec["exercises"]:
            if "_y" not in ex:
                continue
            y0, y1 = ex["_y"]
            if not ex.get("name"):
                # An unnamed row is one whose name overflowed into the row
                # below (the cell wrapped to more lines than its rect) — its
                # link belongs to that next exercise, so hold on to the band.
                pending.append((y0, y1))
                continue
            # A link can sit a point or two outside its row's rect, the same
            # way the row's own text does.
            bands = [(y0, y1), *pending]
            hit = None
            for by0, by1 in bands:
                hit = next((l for l in remaining if by0 - 2 <= l[1] <= by1 + 2), None)
                if hit:
                    break
            pending.clear()
            if hit:
                ex["video"] = hit[2]
                remaining.remove(hit)


# --------------------------------------------------------------------------- #
# Assembly: one manifest entry per calendar date
# --------------------------------------------------------------------------- #
def build_day_entries(parsed: dict, source_label: str) -> list[dict]:
    header = parsed["header"]
    return [{
        "date": date,
        "week": header["week"],
        "kind": header["kind"],
        "label": header["label"],
        "focus": header["focus"],
        "session_notes": parsed["session_notes"],
        "sections": parsed["sections"],
        "source_file": source_label,
    } for date in header["dates"]]


def strip_internal_keys(parsed: dict) -> None:
    """Drop the parse-time bookkeeping fields before the day is written out."""
    for sec in parsed["sections"]:
        sec["exercises"] = [{k: v for k, v in ex.items() if not k.startswith("_")} for ex in sec["exercises"]]


def year_of(pdf_path: Path) -> int:
    """The calendar year a monthly export covers.

    Taken from the filename, which has carried the year on every export so
    far ("STUDIO LFT Programming January 2027.pdf"). The page headers can't
    be trusted for it: most leave the year off entirely, and the one sheet
    that printed it had it wrong (a December 2026 sheet reading "Jan 2026"
    for days that fall in 2027). Falls back to this year if the name has no
    four-digit year in it.
    """
    years = re.findall(r"\b(20\d{2})\b", pdf_path.name)
    return int(years[-1]) if years else date.today().year


def parse_pdf(pdf_path: Path, canon) -> list[dict]:
    pages = list(extract_pages(str(pdf_path)))
    all_links = extract_video_links(pdf_path)
    year = year_of(pdf_path)
    days = []
    last_ym = None
    for i, page in enumerate(pages):
        page_links = list(all_links[i])
        parsed = parse_page(page, canon, page_links, fallback_ym=last_ym, year=year)
        if not parsed:
            continue
        last_date = parsed["header"]["dates"][-1]
        last_ym = (int(last_date[:4]), int(last_date[5:7]))
        parsed.pop("_cols")
        attach_videos(parsed, dedupe_links(page_links))
        strip_internal_keys(parsed)
        days.extend(build_day_entries(parsed, f"{pdf_path.name} p.{i + 1}"))
    return days


def _identity_canon(name: str) -> str:
    return name


def apply_corrections(days: list[dict], corrections_path: Path) -> int:
    """Re-apply the known corrections to the published programming.

    HQ sometimes publishes the wrong session for a date and the studio only
    finds out later. Editing the manifest by hand wouldn't survive the next
    re-parse of that month, so the corrections live in their own file and
    are re-applied here on every merge. A correction swaps in another
    date's workout and leaves this date's own week, cycle label and focus
    alone — those belong to the calendar slot, not to the session.
    """
    if not corrections_path.exists():
        return 0
    spec = json.loads(corrections_path.read_text(encoding="utf-8"))
    by_date = {d["date"]: d for d in days}
    applied = 0
    for corr in spec.get("corrections", []):
        source = by_date.get(corr["copy_workout_from"])
        if source is None:
            # The source month hasn't been merged yet — leave it for a
            # later merge rather than half-applying the correction.
            print(f"  ⚠ correction source {corr['copy_workout_from']} not in manifest yet — skipped")
            continue
        for date in corr["dates"]:
            day = by_date.get(date)
            if day is None:
                continue
            day["session_notes"] = source["session_notes"]
            day["sections"] = copy.deepcopy(source["sections"])
            day["correction"] = {"copy_workout_from": corr["copy_workout_from"], "note": corr.get("note", "")}
            applied += 1
    return applied


from text_corrections import apply_text_corrections  # noqa: E402


def merge_into_manifests(new_days: list[dict], manifests_path: Path,
                          corrections_path: Path = DEFAULT_CORRECTIONS) -> int:
    existing = {"days": []}
    if manifests_path.exists():
        existing = json.loads(manifests_path.read_text(encoding="utf-8"))
    new_dates = {d["date"] for d in new_days}
    kept = [d for d in existing["days"] if d["date"] not in new_dates]
    alldays = sorted(kept + new_days, key=lambda d: d["date"])
    n = apply_corrections(alldays, corrections_path)
    if n:
        print(f"  ✎ re-applied {n} published-programming correction(s)")
    t = apply_text_corrections(alldays, "lft")
    if any(t.values()):
        print(f"  ✎ copy-edits: {t['text']} text, {t['renamed']} renamed, "
              f"{t['notes_replaced']} mis-paired note(s)")
    manifests_path.write_text(json.dumps({"days": alldays}, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(alldays)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Parse a Studio LFT PDF into day-manifests.")
    p.add_argument("pdf", type=Path)
    p.add_argument("--manifests", type=Path, default=DEFAULT_MANIFESTS)
    p.add_argument("--merge", action="store_true")
    args = p.parse_args(argv)

    days = parse_pdf(args.pdf, _identity_canon)
    print(f"Parsed {len(days)} day-entries from {args.pdf.name}.")
    for d in days:
        n_ex = sum(1 for s in d["sections"] for e in s["exercises"] if e.get("name"))
        n_instr = sum(1 for s in d["sections"] for e in s["exercises"] if "instruction" in e)
        print(f"  {d['date']}  {d['focus'] or '?':6s}  {d['label']:30s}  {n_ex} exercises, {n_instr} notes")
    if args.merge:
        total = merge_into_manifests(days, args.manifests)
        print(f"\n✓ merged into {args.manifests.relative_to(ROOT)} — {total} days total.")
    else:
        print("\n(dry run — pass --merge to write lft-day-manifests.json)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
