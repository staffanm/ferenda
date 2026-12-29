"""Table detection from pdftohtml Line/run geometry, shared by the PDF sources.

Two detectors, because a PDF prints two unrelated kinds of table:

* :func:`split_generic` -- a **data table** (a förarbete budget table, a bilaga
  listing, a multi-column enumeration). Its evidence is numeric: the non-leading
  columns hold amounts, years and rates. Prose that merely happens to break into
  wide-gapped runs fails that test and stays prose.
* :func:`split_two_column` -- a **two-column prose table**, which is what a
  föreskrift's ordförklaringar table is: a term in the left column and a
  sentence-long definition in the right, sometimes under a bold header row.
  Numeric evidence would reject it, so this one keys on the layout instead: two
  columns and two only, short terms, and a wide gutter or italic term column.

`merge_continued` joins a table that continues across a page break (its repeated
header dropped) for either detector.

Both are deliberately conservative: a region needs at least three rows agreeing
on column start positions, or two rows with italic terms and regular definitions.
Prose runs abut (their gaps are kerning, far below CELL_GAP), TOC
dot-leader lines and page-margin markers are excluded, so a false table over
running text costs more evidence than a page ever offers.
"""

import itertools
import re

from .pdftext import dehyphenate, join_runs

CELL_GAP = 40   # a horizontal gap this wide between runs splits a line into cells
COL_TOL = 20    # cell starts within this many x-units are the same column
MIN_ROWS = 3    # consecutive multi-cell lines needed to believe a table

# TOC dotted leaders -- old letterpress TOCs space the dots (". . . .")
RE_DOTS = re.compile(r"(?:\.\s?){4,}")
# a TOC row: a *dotted* section number opens the first cell ("1.3.1 Kunskaps-
# yrkenas ...") -- a bare leading number ("22 år") is a data row, not a TOC
RE_TOC_SECTION = re.compile(r"\d+\.\d+(?:\.\d+)*(?:\s|$)|Bilaga\b|Kapitel\b")
# page-margin marker runs (running header / bilaga stamp), never table cells
RE_MARGIN = re.compile(
    r"^(?:Prop\. \d{4}(?:/\d{2,4})?:\d+|Bilaga \d+|SOU \d{4}:\d+|Ds \d{4}:\d+)$")


def _line_cells(line):
    """One Line -> [(left, right, text)] cells: runs gap-split at CELL_GAP,
    margin-marker runs dropped. A lone page number is no cell line at all."""
    if line.text.strip().isdigit():
        return []
    out = []
    for r in sorted(line.runs, key=lambda r: r.left):
        if RE_MARGIN.match(r.text.strip()):
            continue
        if out and r.left - out[-1][1] <= CELL_GAP:
            out[-1] = (out[-1][0], r.right, "%s %s" % (out[-1][2], r.text))
        else:
            out.append((r.left, r.right, r.text))
    return out


def _columns(cell_lines):
    """The region's column start positions: cell start xs clustered within
    COL_TOL, keeping clusters that recur on at least two lines."""
    xs = sorted(c[0] for cs in cell_lines for c in cs)
    clusters = []
    for x in xs:
        if clusters and x - clusters[-1][-1] <= COL_TOL:
            clusters[-1].append(x)
        else:
            clusters.append([x])
    return [min(c) for c in clusters if len(c) >= 2]


def _col_of(cell, cols):
    return min(range(len(cols)), key=lambda i: abs(cols[i] - cell[0]))


# a data cell: a number, amount, percentage, year span ("25 000", "8,4",
# "12,9 14,3", "1985", "+", "-")
RE_NUMERIC_CELL = re.compile(r"[\d+–—-][\d\s.,:%+–—/-]*")
# a nuvarande/föreslagen lydelse column header: that layout belongs to
# lydelse.py's paired-paragraph reconstruction -- where lydelse declined the
# region, two-column statute text must stay prose, never become cell salad
RE_LYDELSE_HEADER = re.compile(r"\blydelse\b", re.IGNORECASE)


def _consistent(cell_lines, cols):
    """Whether the region genuinely reads as a *data table* over `cols`:
    nearly all cells start at a column (>= 80%), at least MIN_ROWS lines carry
    cells in two or more distinct columns, and the non-leading columns hold
    mostly numeric cells (amounts, years, rates). Old typeset/OCR-era PDFs
    fragment prose into runs with wide kerning gaps -- their fragments fail
    the numeric test and stay prose instead of shredding into cell salad.
    (Prose-celled tables -- multi-column listings of text -- are deliberately
    out of this first cut; the legally significant lydelse/jämförelse tables
    have their own reconstructions.)"""
    if any(RE_LYDELSE_HEADER.search(c[2]) for c in (cell_lines[0] or [])):
        return False
    # a spaced-dot-era table of contents: section-numbered rows trailing off
    # in the page number -- numeric enough to fool the data gate below. The
    # ratio is over the multi-cell lines: OCR reflow interleaves the entries
    # with single-cell wrapped fragments that must not dilute it.
    multi = [cells for cells in cell_lines if len(cells) >= 2]
    toc_rows = sum(1 for cells in multi
                   if RE_TOC_SECTION.match(cells[0][2].strip())
                   and cells[-1][2].split()[-1].isdigit())
    if multi and toc_rows >= 0.5 * len(multi):
        return False
    total = aligned = rows2 = data = tail = 0
    for row, cells in enumerate(cell_lines):
        hit = set()
        for c in cells:
            total += 1
            i = _col_of(c, cols)
            if abs(cols[i] - c[0]) <= COL_TOL:
                aligned += 1
                hit.add(i)
            # the numeric-evidence tally: non-leading columns of the body
            # rows (the header row's labels and a wrapped continuation
            # line's overflow text are not data cells)
            if i > 0 and row > 0 and len(cells) >= 2:
                tail += 1
                if RE_NUMERIC_CELL.fullmatch(c[2].strip()):
                    data += 1
        if len(hit) >= 2:
            rows2 += 1
    return (total and aligned >= 0.8 * total and rows2 >= MIN_ROWS
            and data >= 2 and data >= 0.6 * tail)


def _rows(cell_lines, cols):
    """Cell lines -> row tuples over the region's columns. A line whose first
    column is empty is a wrapped cell: its cells append to the previous row."""
    rows = []
    for cells in cell_lines:
        placed = [""] * len(cols)
        for c in cells:
            i = _col_of(c, cols)
            placed[i] = ("%s %s" % (placed[i], c[2])).strip()
        if rows and not placed[0]:
            rows[-1] = tuple(
                ("%s %s" % (a, b)).strip() for a, b in zip(rows[-1], placed,
                                                           strict=True))
        else:
            rows.append(tuple(placed))
    return rows


def split_generic(lines):
    """A page segment's [Line] -> [("lines", [Line], None) |
    ("tabell", th, rows)] in document order. `th` is True when the region's
    first line is bold (a column-header row); rows are tuples over the
    detected columns."""
    out, plain = [], []
    i = 0
    while i < len(lines):
        # a candidate region: consecutive lines that split into >= 2 cells.
        # An *indented* single-cell line between them is a wrapped cell (its
        # column assignment happens in _rows) -- but only with another
        # multi-cell line still ahead, so trailing indented prose is never
        # absorbed.
        j = i
        left = None
        while j < len(lines) and not RE_DOTS.search(lines[j].text):
            cells = _line_cells(lines[j])
            if len(cells) >= 2:
                left = cells[0][0] if left is None else min(left, cells[0][0])
                j += 1
            elif (len(cells) == 1 and left is not None
                  and cells[0][0] > left + CELL_GAP
                  and j + 1 < len(lines)
                  and len(_line_cells(lines[j + 1])) >= 2):
                j += 1                              # wrapped cell mid-table
            else:
                break
        region = lines[i:j]
        cell_lines = [_line_cells(l) for l in region]
        cols = _columns(cell_lines) if len(region) >= MIN_ROWS else []
        if len(cols) >= 2 and _consistent(cell_lines, cols):
            if plain:
                out.append(("lines", plain, None))
                plain = []
            out.append(("tabell", region[0].bold, _rows(cell_lines, cols)))
            i = j
        else:
            plain.append(lines[i])
            i += 1
    if plain:
        out.append(("lines", plain, None))
    return out


def merge_continued(blocks):
    """Join a table continuing across a page break: two adjacent `tabell`
    blocks on consecutive pages with the same column count are one table --
    the continuation's repeated header row (identical to the table's first
    row) is dropped. Mutates nothing; returns a new block list."""
    out = []
    for b in blocks:
        prev = out[-1] if out else None
        if (b.kind == "tabell" and prev is not None and prev.kind == "tabell"
                and b.rows and prev.rows
                and b.page is not None and prev.page is not None
                and 0 <= b.page - prev.page <= 1
                and len(b.rows[0]) == len(prev.rows[0])):
            rows = list(b.rows)
            if rows and rows[0] == prev.rows[0]:
                rows = rows[1:]                     # repeated header
            prev.rows = list(prev.rows) + rows
            continue
        out.append(b)
    return out


# --------------------------------------------------------------------------
# the two-column prose table (a föreskrift's ordförklaringar)
# --------------------------------------------------------------------------

GUTTER = 60       # the empty space between a term column and its definition column
TERM_MAX = 60     # a left-column cell longer than this is prose, not a term
TWO_COL_ROWS = 3  # term/definition rows needed to believe the layout
TERM_RUNS = 2     # font runs a term cell may be assembled from
ROW_GAP = 1.35    # x the font size: a wider vertical step than this opens a row


def _two_col_cells(line, left, right):
    """`line`'s text placed in the two columns starting at `left`/`right`, or
    None where a run falls left of both.

    Placed run by run against the known column positions, not by
    :func:`_line_cells`' gap split: a long term reaches to within a few units of
    the gutter ("information i behov av utökat" ends at 395, the definition
    column starts at 414), and the gap rule then reads the whole line as one
    cell and loses the column boundary the page is actually set on."""
    columns = ([], [])
    for r in sorted(line.runs, key=lambda r: r.left):
        if r.left >= right - COL_TOL:
            columns[1].append(r)
        elif r.left >= left - COL_TOL:
            columns[0].append(r)
        else:
            return None
    # `join_runs`, not a space between every run: a run boundary is not a word
    # boundary -- poppler splits a line at each font change, and a space there
    # writes "bilaga 1 ." and breaks a word whose first letter the page set in
    # its own face ("S akområdesutbildning"). It spaces by geometry instead.
    placed = [join_runs(c)[0].strip() for c in columns]
    terms = len(columns[0])
    # a term is one printed phrase, so it is one or two font runs. More than
    # that is not a term column: MSBFS 2020:9 sets the ADR dangerous-goods
    # tables in landscape with rotated headers, and poppler returns each of
    # their many narrow columns as its own fragment ("t or änd- sp ng Anv ni
    # ran") -- read as a two-column table those become rows of syllables.
    if terms > TERM_RUNS:
        return None
    return tuple(placed) if any(placed) else None


def _two_col_start(lines, i):
    """The (left, right) column positions a two-column region starting at
    `lines[i]` would use, or None: two cells separated by a wide gutter or an
    italic term followed by a regular definition beyond a one-em gutter."""
    # TSFS definitions set italic terms beside regular definitions with a
    # narrow gutter. Their font boundary is the column boundary; gap-splitting
    # would merge both cells ("ackrediterad fordonsverkstad ...").
    italic = _italic_term_columns(lines[i])
    if italic:
        return italic
    cells = _line_cells(lines[i])
    if len(cells) != 2 or cells[1][0] - cells[0][1] < GUTTER:
        return None
    return None if len(cells[0][2]) > TERM_MAX else (cells[0][0], cells[1][0])


def _italic_term_columns(line):
    """Column starts where a short italic term precedes regular definition text."""
    runs = sorted(line.runs, key=lambda r: r.left)
    split = next((i for i, r in enumerate(runs) if not r.italic), len(runs))
    if (not 0 < split <= TERM_RUNS or split == len(runs)
            or any(r.italic for r in runs[split:])
            or len(join_runs(runs[:split])[0].strip()) > TERM_MAX
            or runs[split].left - runs[split - 1].right < (line.size or COL_TOL)
            # a gutter inside the rest is a third column: a data table whose
            # row labels are italic, not a list of definitions
            or any(b.left - a.right > CELL_GAP
                   for a, b in itertools.pairwise(runs[split:]))):
        return None
    return runs[0].left, runs[split].left


def _new_row(line, prev):
    """Whether `line` opens a new term/definition row rather than continuing the
    one above. The signal is the vertical step: a föreskrift's ordförklaringar
    table sets its rows a blank line apart and wraps *both* columns inside a row
    -- "information i behov av utökat / skydd" is one term over two lines, and
    reading each line as a row splits the term from its definition."""
    step = line.top - prev.top
    return step > ROW_GAP * (line.size or prev.size or step)


def split_two_column(lines):
    """A page's [Line] -> [("lines", [Line], None) | ("tabell", th, rows)] in
    document order, the tabell regions being **two-column prose tables**: a term
    in the left column, its definition wrapping in the right.

    A region runs while every line places into the two columns the opening line
    fixed, and needs TWO_COL_ROWS rows, or two with italic terms. It ends at the first
    line that reaches only the left column at a row-opening step -- which is what
    stops it running on into the body text below, whose margin sits within
    COL_TOL of the term column. `th` is True when the opening line is bold (a
    "Begrepp / Betydelse" header row)."""
    out, plain = [], []
    i = 0
    while i < len(lines):
        cols = _two_col_start(lines, i)
        rows, j, italic_rows = [], i, 0
        while cols and j < len(lines) and not RE_DOTS.search(lines[j].text):
            placed = _two_col_cells(lines[j], *cols)
            if placed is None:
                break
            if not rows or (placed[0] and _new_row(lines[j], lines[j - 1])):
                if not placed[1]:       # a term with no definition beside it:
                    break               # body text at the term column's margin
                rows.append(placed)
                italic_rows += _italic_term_columns(lines[j]) == cols
            else:
                # `dehyphenate`, not a plain space: a cell wraps like any other
                # prose and the reflow closes the soft hyphen ("Jord-\nbruks-
                # verket"). Joining with a space instead published the break --
                # 583 words across a 371-document sample -- because the cells
                # bypass `page_paragraphs`, which is where that rule normally is.
                rows[-1] = tuple(dehyphenate(a, b).strip()
                                 for a, b in zip(rows[-1], placed, strict=True))
            j += 1
        # A short page may hold only two definitions. Require the explicit
        # term/definition font distinction on both rows before accepting it.
        if len(rows) >= TWO_COL_ROWS or (len(rows) >= 2 and italic_rows == len(rows)):
            if plain:
                out.append(("lines", plain, None))
                plain = []
            out.append(("tabell", lines[i].bold, rows))
            i = j
        else:
            plain.append(lines[i])
            i += 1
    if plain:
        out.append(("lines", plain, None))
    return out
