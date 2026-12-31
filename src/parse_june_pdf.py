#!/usr/bin/env python3
"""
parse_june_pdf.py — ingest a monthly Studio Red workout PDF into day-manifests.

Reads the Vasa "Studio Red Workouts" monthly sheet (cover page at index 0, then
one workout per day: page index == day-of-month) and emits a day-manifest entry
per date, with the floor exercises split into their two PDF stations — Bench and
Rack — so the rendered coach card groups them exactly as the sheet does.

What it extracts per page, and how:
  - date           the MM/DD/YYYY line in the workout-description band
  - format         the class kind, read from the closing NOTES (EMOM / CIRCUIT /
                   LADDER / SUPERSET) or the "BENCHMARK DAY" banner
  - warmup         the Bench/Rack warm-up column (top of the sheet)
  - cardio         the Time / Intensity / MZ table, with "x2"/"x3" round markers
  - exercises      the Bench (left) and Rack (right) floor columns; each name is
                   reassembled from its stacked text fragments and the rep token
                   in the same cell ((10) -> "10 REPS", (10e) -> "10 EACH SIDE").
                   Names are snapped to exercise-library.json when they match, so
                   line-wrapped names (e.g. "Counterbalanc"+"e Squat") are healed.
  - cardio_note    the prose NOTES paragraph above the floor (optional)

The floor section can sit at different heights per page, so the name window is
bounded by the actual "BENCH" header y rather than a fixed cutoff — otherwise the
first exercise (which rides high on some pages) is lost.

Usage:
    python3 src/parse_june_pdf.py <pdf_path>            # print parsed JSON
    python3 src/parse_june_pdf.py <pdf_path> --merge    # merge into day-manifests.json

Requires pdfminer.six (text + coordinate extraction).
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from pdfminer.high_level import extract_pages
from pdfminer.layout import LTTextContainer, LTTextLine

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LIB = ROOT / "data" / "exercise-library.json"
DEFAULT_MANIFESTS = ROOT / "data" / "day-manifests.json"

# Floor-text noise: closing-NOTES lines share the Bench column's x-band, so drop
# any reassembled "name" that carries coaching-copy keywords or runs too long.
# "12 reps -> drop 2 reps each set" — a descending ladder stated by its
# start and step rather than by the word "ladder".
# A floor NOTES paragraph that opens with a bare rep count ("NOTES: 10
# reps - spend time coaching plenty of options...") sets the same count for
# every movement, with no count in the cells themselves.
BLANKET_REPS_RE = re.compile(
    r"^NOTES\s*:\s*(\d{1,2})\s*reps?\b|(\d{1,2})\s*reps?\s+on\s+every\s+move", re.I)

SEQ_LADDER_RE = re.compile(r"ladder[^:\n]{0,40}:\s*(\d{1,2}(?:\s*[-–—]\s*\d{1,2}){2,})", re.I)
DROP_LADDER_RE = re.compile(
    r"(\d+)\s*reps?\b[^.]{0,30}?\b(?:drop|decreas|reduc)\w*\s*(?:by\s*)?(\d+)\s*reps?", re.I)

JUNK = re.compile(
    r"Coach|COOL DOWN|10s mark|same weight|weight for|Breathing|guidelines|"
    r"Note how|stations equally|bodyweight|Restart|Ladder|Circuit|switching|recover|NOTES"
)
INT_WORD = {6: "Easy", 7: "Moderate", 8: "Hard", 9: "Max", 10: "Max"}

# Vasa re-templated the sheet starting with the August 2026 PDF (page size
# 540x720, a real bordered table) — everything before that is 612x792 with
# free-flowing text columns. Same information, different absolute
# coordinates, so pick a coordinate profile from the page's own width rather
# than maintaining two parsers.
LEGACY_PROFILE = {
    # The upper bound has to clear 102: January 2027 sets the last fragment
    # of a wrapped name ("... Alt.") just past 100, and at 100 it was clipped
    # off six movements. A rep token caught here is split back out below.
    "bench_name_x": (35, 108), "bench_header_x": (100, 200),
    "rack_name_x": (305, 350), "rack_header_x": (380, 470),
    "cardio_time_x": (100, 135), "cardio_intensity_x": (255, 292), "cardio_mz_x": (458, 488),
    "cardio_mult_x": (290, 315), "cardio_y": (395, 570),
    "warmup_x": (215, 242), "warmup_y0": 678,
    "note_x": (33, 60),
}
V2_PROFILE = {
    "bench_name_x": (19, 103), "bench_header_x": (100, 200),
    "rack_name_x": (270, 353), "rack_header_x": (350, 470),
    "cardio_time_x": (60, 150), "cardio_intensity_x": (200, 300), "cardio_mz_x": (400, 470),
    "cardio_mult_x": (295, 330), "cardio_y": (370, 560),
    "warmup_x": (186, 354), "warmup_y0": 627,
    "note_x": (20, 50),
}


def profile_for(page) -> dict:
    return LEGACY_PROFILE if page.width > 575 else V2_PROFILE


# --------------------------------------------------------------------------- #
# Library-assisted name canonicalisation
# --------------------------------------------------------------------------- #
def _norm(s: str) -> str:
    s = s.lower().strip().replace(".", " ").replace("-", " ")
    return re.sub(r"\s+", " ", s)


def _tight(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def load_canon(lib_path: Path):
    lib = json.loads(lib_path.read_text(encoding="utf-8"))
    by_norm = {_norm(e["name"]): e["name"] for e in lib["exercises"]}
    by_tight: dict[str, str] = {}
    for e in lib["exercises"]:
        by_tight.setdefault(_tight(e["name"]), e["name"])

    def canon(name: str) -> str:
        if _norm(name) in by_norm:
            return by_norm[_norm(name)]
        if _tight(name) in by_tight:  # heals mid-word line wraps when in-library
            return by_tight[_tight(name)]
        return name  # new exercise — keep as parsed (enrichment is a later phase)

    return canon


# --------------------------------------------------------------------------- #
# Page geometry helpers
# --------------------------------------------------------------------------- #
def page_lines(page) -> list[tuple[int, int, str]]:
    out = []
    for el in page:
        if isinstance(el, LTTextContainer):
            for line in el:
                if isinstance(line, LTTextLine):
                    t = line.get_text().strip()
                    if t:
                        out.append((round(line.x0), round(line.y0), t))
    return out


def header_y(lines, label, xlo, xhi) -> int:
    ys = [y for x, y, t in lines if t == label and xlo <= x <= xhi]
    return max(ys) if ys else 345


def floor_bottom_y(lines, hy) -> int:
    """Where the closing NOTES paragraph starts, below the floor exercises.

    Its exact wording varies by format (Ladder/Benchmark carry sentences the
    JUNK keyword list doesn't cover), so instead of matching every possible
    phrasing, just stop reading the floor column before the paragraph that
    starts with "NOTES" begins.
    """
    ys = [y for x, y, t in lines if y < hy and re.match(r"^NOTES", t.strip(), re.I)]
    return max(ys) - 1 if ys else 15


def col_exercises(lines, xlo, xhi, hy) -> list[tuple[str, str | None]]:
    """[(name, rep_token)] top->bottom for one floor column, bounded above by hy."""
    floor = floor_bottom_y(lines, hy)
    frags = [
        (y, x, t)
        for x, y, t in lines
        if xlo <= x <= xhi and floor < y < hy and t not in ("BENCH", "RACK") and not t.startswith("**")
        and not JUNK.search(t)
    ]
    frags.sort(key=lambda z: -z[0])
    clusters, cur = [], []
    for y, x, t in frags:
        # Lines within one exercise (its wrapped name, then its rep token)
        # sit 13-14pt apart; the gap to the next exercise is 20pt or more.
        # The threshold has to clear 14 without needing to clear 20 itself —
        # at exactly 20 (after rounding) two rack movements were being glued
        # onto the one above, and the 66-character result was then thrown
        # away as too long, losing both.
        if cur and (cur[-1][0] - y) > 17:  # vertical gap => next exercise
            clusters.append(cur)
            cur = []
        cur.append((y, x, t))
    if cur:
        clusters.append(cur)

    out = []
    for c in clusters:
        rep, parts = None, []
        for y, x, t in c:
            if re.match(r"^\(.+\)$", t):
                rep = t
            else:
                parts.append(t)
        name = " ".join(parts).strip()
        # The rep count usually gets a text line to itself, but when the name
        # wraps it can share the last line with it ("Curl (15)"). Split it
        # back off instead of carrying it into the exercise name, where it
        # would read as a movement the library has never heard of.
        if rep is None:
            tail = re.search(r"\s*(\(\s*\d[^()]*\))$", name)
            if tail:
                rep, name = tail.group(1), name[: tail.start()].strip()
        if not name or JUNK.search(name) or len(name) > 50:
            continue
        out.append((name, rep))
    return out


def reptext(tok, kind, ladder) -> str:
    each = bool(tok) and ("e" in tok.lower() or "each" in tok.lower())
    nums = re.findall(r"\d+", tok or "")
    if kind == "LADDER":
        if not ladder:
            base = "LADDER"
        elif isinstance(ladder, str):
            base = f"LADDER {ladder}"
        else:
            lo, hi, step, *rest = (tuple(ladder) + (1,))[:3] + tuple(ladder[3:]) \
                if len(ladder) >= 3 else (ladder[0], ladder[1], 1)
            direction = rest[0] if rest else None
            by = f" BY {step}" if step != 1 else ""
            if hi is not None:
                base = f"LADDER {lo}→{hi}{by}"
            else:
                # No end stated. Direction still matters: an up-ladder and a
                # down-ladder from 12 are opposite workouts and used to
                # render identically.
                word = {"down": "DOWN ", "up": "UP "}.get(direction, "")
                base = f"LADDER {word}FROM {lo}{by}"
        return base + (" · EACH SIDE" if each else "")
    if kind in ("EMOM", "BENCHMARK"):
        # Usually time- or max-effort-based with no fixed count, but when the
        # sheet does print one for a movement ("Ball Slam to Burpee (8)"),
        # that is real instruction and used to be thrown away.
        if not nums:
            return "EACH SIDE" if each else ""
        return f"{nums[0]} EACH SIDE" if each else f"{nums[0]} REPS"
    if not nums:
        return "EACH SIDE" if each else ""
    return f"{nums[0]} EACH SIDE" if each else f"{nums[0]} REPS"


def intensity(s: str) -> str:
    m = re.search(r"(\d+)\s*/\s*10", s)
    if not m:
        # 09/24 prints "Moderate  – /10": the score is simply missing, so
        # drop the empty scale rather than ship a dangling "/10".
        return re.sub(r"\s*[–—-]?\s*/\s*10\s*$", "", " ".join(s.split())).strip()
    n = int(m.group(1))
    # Prefer the word actually printed on the sheet — it occasionally departs
    # from the usual number mapping (e.g. a deliberate "Moderate – 6/10").
    # "Blue – 6/10" is a colour typed where the effort word belongs; the
    # number is unambiguous, so read the word from it.
    wm = re.search(r"(easy|moderate|hard|max)", s.lower())
    word = wm.group(1).capitalize() if wm else INT_WORD.get(n, "Moderate")
    return f"{word} {n}/10"


# The sheets carry a few recurring typos in the MZ Color column. Correct the
# ones whose intent is unambiguous, and leave anything else exactly as
# printed so a real change in the programming is never papered over.
MZ_FIX = {"max": "Red", "geen": "Green", "yell": "Yellow", "gren": "Green",
          "bleu": "Blue", "yelow": "Yellow"}
ZONE_OF_EFFORT = {6: "Blue", 7: "Green", 8: "Yellow", 9: "Red"}
ZONE_OF_WORD = {"easy": "Blue", "moderate": "Green", "hard": "Yellow", "max": "Red"}


def mz(s: str) -> str:
    s = s.strip()
    return MZ_FIX.get(s.lower().rstrip("."), s.capitalize())


MZ_WORDS = ("green", "yellow", "blue", "red", "yell", "max")
INT_WORDS = ("easy", "moderate", "hard", "max")
MULT_RE = re.compile(r"^x\s*(\d+)$|^(\d+)\s*x$", re.I)
# The first column is a time, a distance or a calorie target: ":30",
# "1:00", ".3 miles", "20 cals". The plural forms and every "cals" row used
# to be skipped, dropping a whole working interval off the card.
TIME_RE = re.compile(r"^[.:]?\d[\d:.]*\s*(?:miles?|mi|cals?|calories?|m)?$", re.I)


def cardio_band(lines) -> tuple[float, float] | None:
    """(bottom, top) of the Treadmills | Bikes table, read off the page.

    The column x-bands used to be hardcoded per layout and picked by page
    width. They were wrong for January 2027, whose columns sit ~70pt left of
    the others — every January day lost its intensity and MZ colour, and
    thirteen lost the table entirely. Anchor on the table's own header and
    on the cardio NOTES paragraph below it instead.
    """
    tops = [y for x, y, t in lines if re.search(r"MZ\s*Colou?r|Intensity", t, re.I)]
    if not tops:
        return None
    top = max(tops) - 4
    belows = [y for x, y, t in lines if y < top
              and re.match(r"^(?:CARDIO\s+)?NOTES\b", t.strip(), re.I)]
    bottom = max(belows) + 4 if belows else top - 230
    return (bottom, top)


def parse_cardio(lines, prof) -> list[dict]:
    """The cardio table, matched on content rather than column position.

    Every value in this table is drawn from a tiny fixed vocabulary — a
    duration, one of four intensity words, one of four zone colours, an
    "x3" multiplier — so each row's cells can be told apart by what they
    say. That holds across all five page layouts in the corpus, where
    column positions do not.
    """
    band = cardio_band(lines)
    if not band:
        return []
    ylo, yhi = band
    items = [(x, y, t.strip()) for x, y, t in lines if ylo < y < yhi and t.strip()]
    if not items:
        return []

    # Group into visual rows: a row's cells share a baseline within a point
    # or two, and rows sit ~16-25pt apart.
    rows: list[list[tuple[float, float, str]]] = []
    for it in sorted(items, key=lambda z: -z[1]):
        if rows and abs(rows[-1][0][1] - it[1]) <= 6:
            rows[-1].append(it)
        else:
            rows.append([it])

    out: list[dict] = []
    for row in rows:
        row.sort(key=lambda z: z[0])
        texts = [t for x, y, t in row]
        mult = next((m for t in texts for m in [MULT_RE.match(t)] if m), None)
        if mult and len(texts) == 1:
            out.append({"rounds": f"× {mult.group(1) or mult.group(2)} rounds"})
            continue
        time = next((t for t in texts if TIME_RE.match(t)), None)
        if not time:
            continue
        mzv = next((t for t in reversed(texts)
                    if t.lower().rstrip(".") in MZ_WORDS), "")
        # An effort cell either names an effort or scores it out of ten —
        # 06/09 reads "Blue - 6/10", a colour typed where the word belongs.
        iv = next((t for t in texts
                   if t is not time and t != mzv
                   and (any(w in t.lower() for w in INT_WORDS)
                        or re.search(r"\d\s*/\s*10", t))), "")
        iv_text = intensity(iv) if iv else ""
        mz_text = mz(mzv) if mzv else ""
        # One sheet prints "Easy" in the colour column. Where the colour is
        # missing or is plainly an effort word, the effort number fixes it.
        if (not mz_text or mz_text.lower() in INT_WORDS) and iv_text:
            em = re.search(r"(\d+)\s*/\s*10", iv_text)
            if em:
                mz_text = ZONE_OF_EFFORT.get(int(em.group(1)), mz_text)
            else:
                # 09/21's last row prints the effort but no colour at all.
                mz_text = ZONE_OF_WORD.get(iv_text.split()[0].lower(), mz_text)
        out.append({"time": time, "intensity": iv_text, "mz": mz_text})
    return out


def parse_format(lines, alltext, has_reps: bool = False) -> tuple:
    if "BENCHMARK" in alltext.upper():
        return "BENCHMARK · 3 ROUNDS", "BENCHMARK"
    # Read from the floor block's closing "NOTES:" paragraph down. Its height
    # on the page moves with the number of exercises above it — a 4+4 day
    # pushes it up past 110 — so anchor on the paragraph itself rather than a
    # fixed y, or the format silently falls through to the EMOM default.
    note_ys = [y for x, y, t in lines if re.match(r"^NOTES\s*:", t.strip(), re.I)]
    cutoff = min(note_ys) + 1 if note_ys else 110
    bot = " ".join(t for x, y, t in lines if y < cutoff).lower()
    if "top of every minute" in bot or re.search(r"\bemom\b", bot):
        return "EMOM · 9 MIN", "EMOM"
    # A descending ladder is not always called one. New Year's Eve reads
    # "Countdown to Midnight - 12 reps -> drop 2 reps each set", which named
    # no format at all and so used to fall through to the EMOM default —
    # taking the rep counts down with it, since EMOM days render none.
    if "ladder" in bot or DROP_LADDER_RE.search(bot):
        return "LADDER · 9 MIN", "LADDER"
    if "superset" in bot or "4:30" in bot:
        return "SUPERSET · 4:30 EA", "SUPERSET"
    if "circuit" in bot:
        return "CIRCUIT · 9 MIN", "CIRCUIT"
    # Nothing named a format. A day whose movements carry rep counts is a
    # station circuit — calling it EMOM would both mislabel it and hide
    # those reps. Either way the caller reports the page for a human to
    # check, because this is a guess and the last one shipped wrong.
    if has_reps:
        return "CIRCUIT · 9 MIN", "CIRCUIT", True
    return "EMOM · 9 MIN", "EMOM", True


def parse_ladder(lines):
    """(start, end, step) for a rep ladder, or None.

    The sheets state these fully — "Ladder up reps each round by 2 reps
    starting at 6, ladder back down once round of 12 is complete" — so read
    the direction, the step and both ends rather than guessing. The old code
    took "starting at N" and, with no end in sight, assumed N - 5. That was
    right by luck on some days and wrong on others (it turned a 6-up-to-12
    ladder into 6 down to 1, and a ladder starting at 4 into one ending at
    -1). Where the end genuinely isn't stated, say so by returning None for
    it instead of inventing a number.
    """
    # Anchor on the floor NOTES paragraph, as parse_format does: its height
    # moves with the page, and January 2027's notes are long enough that a
    # fixed cut-off misses the ladder line entirely.
    note_ys = [y for x, y, t in lines if re.match(r"^NOTES\s*:", t.strip(), re.I)]
    cutoff = min(note_ys) + 1 if note_ys else 160
    bot = " ".join(t for x, y, t in sorted(lines, key=lambda z: -z[1]) if y < cutoff)

    # Best case, the sheet just writes the ladder out: "REP LADDER (each
    # round, all moves): 6-5-4-3-2-1-2-3-4-5-6". Show exactly that.
    seq = SEQ_LADDER_RE.search(bot)
    if seq:
        return re.sub(r"\s*[-–—]\s*", "-", seq.group(1))

    # "12 reps -> drop 2 reps each set": start and step stated, end implied.
    drop = DROP_LADDER_RE.search(bot)
    if drop:
        start, step = int(drop.group(1)), int(drop.group(2))
        if step > 0:
            return (start, start - step * ((start - 1) // step), step)

    # Stop before the cool-down boilerplate every sheet ends with, or its
    # "~45s each" gets read as a rep count.
    bot = re.split(r"coach.{0,3}s choice|cool ?down|breathing practice", bot, 1, re.I)[0]
    m = re.search(r"ladder\b.{0,200}", bot, re.I | re.S)
    if not m:
        return None
    # Durations are not rep counts: "go for the entire 9min segment" must
    # not offer 9 as the ladder's end.
    sent = re.sub(r"\d+\s*(?:min(?:ute)?|sec(?:ond)?)s?\b", " ", m.group(0), flags=re.I)
    sm = re.search(r"starting at\s*(\d+)", sent, re.I)
    if not sm:
        return None
    start = int(sm.group(1))
    step_m = re.search(r"\bby\s*(\d+)\s*reps?", sent, re.I)
    step = int(step_m.group(1)) if step_m else 1
    if step <= 0:
        step = 1
    down = bool(re.search(r"ladder\s+down", sent, re.I))
    up = bool(re.search(r"ladder\s+up", sent, re.I))

    # The end is whichever later number sits on the right side of the start
    # and lands on the step.
    for cand in (int(n) for n in re.findall(r"\d+", sent[sm.end():])):
        if cand == start or abs(cand - start) % step:
            continue
        if (down and cand < start) or (up and cand > start) or (not down and not up):
            return (start, cand, step)
    return (start, None, step, "down" if down else "up" if up else None)


CARDIO_CELL_RE = re.compile(
    r"^[\d:.]+\s*(?:min|sec|mile|mi|cal)?s?\s*(?:easy|moderate|hard|max)?$", re.I)
# The "Warm Up / (45 seconds / each)" caption that labels the block.
WARMUP_LABEL_RE = re.compile(r"^(warm\s*up|each\)|\(?\d+\s*sec\w*|\(?each\)?)$", re.I)
WARMUP_HEADERS = ("BENCH/RACK", "Bikes/Treads", "Treads/Bikes", "BIKES/TREADS")


def parse_warmup(lines, prof) -> list[str]:
    """The warm-up movements, taken from whichever column holds movements.

    Between 10/22 and 11/03 the sheet swaps its two warm-up columns: the
    BENCH/RACK movements move to the right and the Treads/Bikes
    prescriptions to the left. Reading a fixed x-band put "1:30 Easy" on
    thirteen cards in place of the four movements.
    """
    band = [(x, y, t.strip()) for x, y, t in lines if y >= prof["warmup_y0"]
            and t.strip() and t.strip() not in WARMUP_HEADERS
            and not WARMUP_LABEL_RE.match(t.strip())]
    if not band:
        return []

    # Group the remaining cells into columns, then keep the column whose
    # cells are movements rather than durations and effort words.
    cols: list[list[tuple[float, float, str]]] = []
    for it in sorted(band, key=lambda z: z[0]):
        if cols and it[0] - cols[-1][-1][0] <= 40:
            cols[-1].append(it)
        else:
            cols.append([it])

    def movement_score(col):
        return sum(0 if CARDIO_CELL_RE.match(t) else 1 for x, y, t in col)

    best = max(cols, key=movement_score)
    best.sort(key=lambda z: -z[1])
    return [t for x, y, t in best]


def parse_cardio_note(lines, bhy, top, prof):
    # Sits between the cardio table bottom (top) and the BENCH header (bhy).
    xlo, xhi = prof["note_x"]
    frags = [(y, t) for x, y, t in lines if xlo <= x <= xhi and bhy < y < top - 5]
    frags.sort(key=lambda z: -z[0])
    txt = re.sub(r"^NOTES:?\s*", "", " ".join(t for y, t in frags).strip())
    return txt if len(txt) >= 40 else None


# --------------------------------------------------------------------------- #
# Per-page assembly
# --------------------------------------------------------------------------- #
def parse_pdf(pdf_path: Path, canon) -> tuple[list[dict], list[str]]:
    pages = list(extract_pages(str(pdf_path)))
    days, problems = [], []
    # Most months open with a cover page, but not all — October 2026 starts
    # straight in on 10/01. Let the date on the page decide rather than
    # assuming: a page without one (a cover or a divider) is skipped below.
    for i in range(len(pages)):
        prof = profile_for(pages[i])
        L = page_lines(pages[i])
        alltext = " ".join(t for x, y, t in L)
        date = next((t[:10] for x, y, t in L if re.match(r"\d\d/\d\d/\d{4}", t)), None)
        if not date:
            continue
        mm, dd, yy = date.split("/")
        iso = f"{yy}-{mm}-{dd}"
        # Whether the movements carry rep counts tells parse_format how to
        # read a page that names no format, so work the columns out first.
        bhy0 = header_y(L, "BENCH", *prof["bench_header_x"])
        rhy0 = header_y(L, "RACK", *prof["rack_header_x"])
        has_reps = any(rep for nm, rep in
                       col_exercises(L, *prof["bench_name_x"], bhy0) +
                       col_exercises(L, *prof["rack_name_x"], rhy0))
        # Some sheets state one rep count for the whole floor in the notes
        # rather than per movement. Without this the count is simply lost.
        blanket = next((m.group(1) or m.group(2) for x, y, t in L
                        for m in [BLANKET_REPS_RE.search(t.strip())] if m), None)
        guessed = False
        result = parse_format(L, alltext, has_reps or bool(blanket))
        if len(result) == 3:
            fmt, kind, guessed = result
        else:
            fmt, kind = result
        if guessed:
            problems.append(
                f"{iso} names no class format on the sheet — showing {kind}; "
                "check the floor NOTES")
        ladder = parse_ladder(L) if kind == "LADDER" else None
        bhy = header_y(L, "BENCH", *prof["bench_header_x"])
        rhy = header_y(L, "RACK", *prof["rack_header_x"])

        exs = []
        # A sheet that states one count for every move fills in the cells it
        # left blank — on 01/26 five movements are tokened "(8e)" and the
        # sixth is simply missing one.
        blanket_tok = f"({blanket})" if blanket else None
        for nm, rep in col_exercises(L, *prof["bench_name_x"], bhy):
            rep = rep or blanket_tok
            exs.append({"name": canon(nm), "reps": reptext(rep, kind, ladder), "station": "\U0001F3CB️ Bench"})
        for nm, rep in col_exercises(L, *prof["rack_name_x"], rhy):
            rep = rep or blanket_tok
            exs.append({"name": canon(nm), "reps": reptext(rep, kind, ladder), "station": "\U0001F535 Rack"})

        cardio = parse_cardio(L, prof)
        if kind == "BENCHMARK" and not cardio:
            # The sheet prints its own row here — "Choose your own
            # Intensity | Record how far you make it" — which is coaching
            # instruction, so carry it rather than overwrite it.
            band = cardio_band(L)
            said = " · ".join(
                t.strip() for x, y, t in sorted(L, key=lambda z: z[0])
                if band and band[0] < y < band[1] and t.strip()
            ) if band else ""
            cardio = [{"rounds": said or "BENCHMARK TEST · MAX DISTANCE"}]
        # The January 2027 layout moved the cardio columns ~70pt and every
        # one of its days lost the intensity and zone silently. Never again:
        # an incomplete table is reported, not shipped.
        if kind != "BENCHMARK":
            rows = [r for r in cardio if "time" in r]
            if not rows:
                problems.append(f"{iso} has no cardio rows — check the table")
            elif any(not r.get("intensity") or not r.get("mz") for r in rows):
                problems.append(f"{iso} cardio row missing an effort or zone")

        day = {
            "date": iso,
            "format": fmt,
            "warmup": parse_warmup(L, prof),
            "cardio": cardio,
            "exercises": exs,
            "source_file": f"{pdf_path.name} p.{i + 1}",
        }
        txlo, txhi = prof["cardio_time_x"]
        ylo, yhi = prof["cardio_y"]
        cardio_ys = [y for x, y, t in L if txlo <= x <= txhi and ylo < y < yhi and re.match(r"^[\.:]?\d", t)]
        note = parse_cardio_note(L, bhy, min(cardio_ys) if cardio_ys else 430, prof)
        if note and kind != "BENCHMARK" and len(note) < 320:
            day["cardio_note"] = note
        if kind == "BENCHMARK":
            day["floor_note"] = (
                "<strong>Benchmark Day · 3 rounds.</strong> Round 1 is a lighter warm-up; "
                "round 2 sets your working weight; <strong>round 3 is the round that counts</strong> "
                "— log reps for each main lift."
            )
        days.append(day)

        nb = sum(1 for e in exs if "Bench" in e["station"])
        nr = len(exs) - nb
        expect = (4, 4) if kind == "SUPERSET" else (3, 3)
        if (nb, nr) != expect:
            problems.append(f"{iso} {kind}: bench={nb} rack={nr} (expected {expect})")
    return days, problems


from text_corrections import apply_text_corrections  # noqa: E402


def merge_into_manifests(new_days: list[dict], manifests_path: Path) -> int:
    existing = json.loads(manifests_path.read_text(encoding="utf-8"))
    new_dates = {d["date"] for d in new_days}
    kept = [d for d in existing["days"] if d["date"] not in new_dates]
    alldays = sorted(kept + new_days, key=lambda d: d["date"])
    t = apply_text_corrections(alldays, "red")
    if any(t.values()):
        print(f"  ✎ copy-edits: {t['text']} text, {t['renamed']} renamed")
    manifests_path.write_text(
        json.dumps({"days": alldays}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return len(alldays)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Parse a monthly Studio Red PDF into day-manifests.")
    p.add_argument("pdf", type=Path, help="Path to the monthly workout PDF")
    p.add_argument("--lib", type=Path, default=DEFAULT_LIB)
    p.add_argument("--manifests", type=Path, default=DEFAULT_MANIFESTS)
    p.add_argument("--merge", action="store_true", help="Merge results into day-manifests.json")
    args = p.parse_args(argv)

    canon = load_canon(args.lib)
    days, problems = parse_pdf(args.pdf, canon)
    print(f"Parsed {len(days)} days from {args.pdf.name}.")
    for d in days:
        print(f"  {d['date']}  {d['format']:20s}  {len(d['exercises'])} floor exercises")
    if problems:
        print("\n⚠ unexpected exercise counts (verify against the sheet):")
        for pr in problems:
            print("  ", pr)
    if args.merge:
        total = merge_into_manifests(days, args.manifests)
        print(f"\n✓ merged into {args.manifests.relative_to(ROOT)} — {total} days total.")
    else:
        print("\n(dry run — pass --merge to write day-manifests.json)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
