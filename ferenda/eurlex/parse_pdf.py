"""Parse an EU document from its PDF manifestation (the last-resort format) via
`pdftohtml -xml`, into the EurlexDoc model.

PDF carries no structure, so we extract positioned text page by page with
poppler's pdftohtml (the same tool the forarbete parser uses), strip Official
Journal running headers and inline superscript footnote callouts, separate
page-bottom footnotes into `note` blocks, reflow paragraphs across page breaks,
and infer document structure from the text with the localized vocabulary in
`lang` -- the same fallback the old-flavour HTML uses (Article/Artikel headings,
TITLE/AVDELNING, the enacting formula, visa/recital framing). Lossier than html
and far lossier than Formex, but citation-scannable and article-anchored.
"""

import re
from dataclasses import replace
from pathlib import Path

from ..lib.eu_structure import doctype
from ..lib.pdftext import dehyphenate, line_body_size, ocr_pdf, pdf_pages
from ..lib.util import normalize_space
from . import lang as L
from .model import BASE, Block, EurlexDoc
from .parse_html import TITLE_MAX, eu_date

PARA_GAP = 1.6       # a vertical gap > this * body-line-height starts a paragraph
RE_OJ = re.compile(r"\b([LC])\s*(\d+)\s*/\s*\d+")
# Official Journal running header printed at the top of every OJ PDF page
# ("30.12.2006 SV Europeiska unionens officiella tidning L 396/1",
#  "L 396/2 SV Europeiska unionens officiella tidning 30.12.2006",
#  "03/Vol. 03 Europeiska gemenskapernas officiella tidning 95",
#  "30.3.2010 Europeiska SV unionens officiella tidning C 83/47", and English).
RE_OJ_HEADER = re.compile(
    r"(?:Europeiska\s+(?:[A-Z]{2}\s+)?(?:unionens|gemenskapernas)\s+officiella\s+tidning|"
    r"Official\s+Journal\s+of\s+the\s+European\s+(?:Union|Communities))",
    re.IGNORECASE,
)
RE_RULE_LINE = re.compile(r"^[_─━—–-]{10,}$")
RE_CELEX_STAMP = re.compile(r"^\d{3}[A-Z]\d{4}$")
RE_OJ_SECTION = re.compile(
    r"^(?:I{1,2}|(?:I{1,2}\s+)?\((?:Rättsakter\s+vilkas\s+publicering|"
    r"Acts\s+(?:whose|adopted))[^)]*\))$",
    re.IGNORECASE,
)
# Institutional enacting-formula opener ("EUROPAPARLAMENTET OCH EUROPEISKA
# UNIONENS RÅD HAR ANTAGIT DENNA FÖRORDNING", "THE COUNCIL OF THE EUROPEAN
# UNION,"). Everything before this on page 1 is OJ cover + act title, not
# preamble body (matching Formex, where PREAMBLE starts at PREAMBLE.INIT).
# Note: English "HAS ADOPTED THIS REGULATION" *closes* the preamble, so it is
# deliberately excluded here (and the scan stops at the first visa/recital).
RE_PREAMBLE_OPENER = re.compile(
    r"(?:\bHAR\s+(?:ANTAGIT|BESLUTAT|ENATS)\b|"
    r"^(?:EUROPEISKA\s+(?:UNIONENS\s+RÅD|GEMENSKAPERNAS\s+KOMMISSION)|"
    r"EUROPAPARLAMENTET\s+OCH\s+EUROPEISKA\s+UNIONENS\s+RÅD|"
    r"THE\s+(?:EUROPEAN\s+PARLIAMENT|COUNCIL|COMMISSION))\b)"
)
RE_SUP_NUM = re.compile(r"\d{1,3}")
RE_INLINE_SUP = re.compile(r"\d{1,3}(?:\s+\d{1,3})*")
RE_PAREN_GAP = re.compile(r"^\(\s*\)\s+")
RE_SPACE_PUNCT = re.compile(r"\s+([,.;:])")


def pdf_page_lines(path, lang="eng"):
    """Visual lines per page from a PDF via the shared font-aware extractor; if
    it has no recoverable text layer (a scanned document), OCR it first with
    ocrmypdf and extract from that. `hidden=True` throughout: the OCR layer
    ocrmypdf adds is rendered invisibly behind the page image."""
    path = Path(path)
    pages = list(pdf_pages(path, hidden=True))
    if not any(lines for _, lines in pages):
        pages = list(pdf_pages(ocr_pdf(path, lang), hidden=True))
    return pages


def _body_leading(pages):
    """Within-page vertical line step (25th percentile over plausible line gaps
    6..199 px): robust against short documents where paragraph gaps outnumber
    wrapped lines, and against 2–3 px superscript offsets."""
    gaps = sorted(
        b.top - a.top
        for _, lines in pages
        for a, b in zip(lines, lines[1:], strict=False)
        if 6 <= b.top - a.top < 200
    )
    return gaps[len(gaps) // 4] if gaps else 12


def _left(line):
    return line.runs[0].left if line.runs else 0


def _strip_page_header(lines):
    """Drop Official Journal running headers, horizontal rule lines, and bare
    Special-Edition CELEX stamps from the top of a page (first 4 lines,
    top < 260). Also handles split two-line OJ headers where pdftohtml emits a
    language code or issue/date fragment 1–2 px above the journal name."""
    limit = min(len(lines), 4)
    start = 0
    for j in range(limit):
        if lines[j].top >= 260:
            break
        text = lines[j].text.strip()
        if RE_OJ_HEADER.search(text) and len(text) <= 120:
            # Drop the OJ header line, plus any immediately preceding same-row
            # fragment ("SV" or "No L 116/36 30.4.83" within 20 px of it).
            if j == start or (j == start + 1 and abs(lines[j].top - lines[start].top) <= 20):
                start = j + 1
        elif j == start and (RE_RULE_LINE.match(text) or RE_CELEX_STAMP.match(text)):
            start = j + 1
    return lines[start:]


def _split_footnotes(lines, body_size, body_leading, prev_open_note):
    """Separate page-bottom footnotes from body lines.

    Returns ``(body_lines, page_notes, ends_open)`` where each entry in
    ``page_notes`` is ``(num, text)`` (``num=None`` for a continuation of the
    previous page's open footnote). Only fires on explicit smaller-font footnote
    markers at the left margin paired with indented footnote text (or an open
    footnote continuation after a large vertical gap at the foot of the page).
    """
    if body_size < 10 or len(lines) < 2:
        return lines, [], False

    margin = min(_left(ln) for ln in lines)
    page_bottom = max(ln.top for ln in lines)

    # Locate the first footnote definition marker in the lower part of the page.
    fn_start = None
    fn_kind = None
    for i in range(len(lines) - 1):
        ln, nxt = lines[i], lines[i + 1]
        if not (ln.size and RE_SUP_NUM.fullmatch(ln.text.strip())):
            continue
        if abs(nxt.top - ln.top) > 6:
            continue
        # Pattern A (2004–2006 OJ PDFs): small digit at left margin + body to its right
        if (ln.size <= body_size - 3
                and _left(ln) <= margin + 25
                and _left(nxt) > _left(ln)
                and (ln.top >= page_bottom * 0.55
                     or (i > 0 and ln.top - lines[i - 1].top > body_leading * 1.5))):
            if all((RE_SUP_NUM.fullmatch(x.text.strip()) and x.size <= body_size - 3
                    and _left(x) <= margin + 25)
                   or _left(x) > _left(ln)
                   for x in lines[i:]):
                fn_start, fn_kind = i, "indented"
                break
        # Pattern B (2000 OJ PDFs): tiny digit + "( ) EGT ..." in smaller font
        if (ln.size <= body_size - 4
                and RE_PAREN_GAP.match(nxt.text)
                and nxt.size < body_size
                and all(x.size < body_size for x in lines[i:])):
            fn_start, fn_kind = i, "paren"
            break

    if fn_start is not None:
        body, tail = lines[:fn_start], lines[fn_start:]
        notes = []
        cur_num, cur_text = None, ""
        i = 0
        while i < len(tail):
            ln = tail[i]
            is_marker = (
                ln.size and ln.size <= body_size - 3
                and RE_SUP_NUM.fullmatch(ln.text.strip())
                and i + 1 < len(tail)
                and abs(tail[i + 1].top - ln.top) <= 6
            )
            if is_marker:
                if cur_text:
                    notes.append((cur_num, normalize_space(cur_text)))
                cur_num = ln.text.strip()
                nxt_text = tail[i + 1].text
                if fn_kind == "paren":
                    nxt_text = RE_PAREN_GAP.sub("", nxt_text)
                cur_text = nxt_text
                i += 2
            else:
                cur_text = dehyphenate(cur_text, ln.text)
                i += 1
        if cur_text:
            notes.append((cur_num, normalize_space(cur_text)))
        ends_open = bool(notes and not notes[-1][1].endswith((".", ")", "?", "!")))
        return body, notes, ends_open

    # Continuation of an open footnote from the previous page (e.g. REACH p.2):
    # trailing lines at the bottom of the page after a large vertical gap,
    # indented past the body margin and not opening a recital/article.
    if prev_open_note:
        for i in range(1, len(lines)):
            if (lines[i].top - lines[i - 1].top >= body_leading * 3
                    and lines[i].top >= 900
                    and _left(lines[i]) > margin + 20
                    and not L.RE_RECITAL.match(lines[i].text)):
                tail = lines[i:]
                if all(_left(x) > margin + 20 for x in tail):
                    text = ""
                    for x in tail:
                        text = dehyphenate(text, x.text)
                    text = normalize_space(text)
                    if text:
                        ends_open = not text.endswith((".", ")", "?", "!"))
                        return lines[:i], [(None, text)], ends_open
                break

    return lines, [], False


def _strip_inline_superscripts(lines, body_size):
    """Drop inline superscript footnote callouts (small standalone digit lines
    sitting to the right of the body line's left margin on the same visual row)
    so they do not split the surrounding recital/citation into separate
    paragraphs or prepend their digit to the line."""
    if body_size < 10 or len(lines) < 2:
        return lines
    drop = set()
    cleaned_neighbors = set()
    for i, ln in enumerate(lines):
        if not (ln.size and ln.size <= body_size - 3
                and RE_INLINE_SUP.fullmatch(ln.text.strip())):
            continue
        for j in (i + 1, i - 1):
            if 0 <= j < len(lines) and j not in drop:
                nb = lines[j]
                if abs(ln.top - nb.top) <= 6 and _left(ln) > _left(nb) + 20:
                    drop.add(i)
                    cleaned_neighbors.add(j)
                    break
    if not drop:
        return lines
    out = []
    for i, ln in enumerate(lines):
        if i in drop:
            continue
        if i in cleaned_neighbors:
            # Dropping an inline superscript before ',' or '.' leaves "yttrande ,".
            ln = replace(ln, text=RE_SPACE_PUNCT.sub(r"\1", ln.text))
        out.append(ln)
    return out


def _reflow_page_lines(lines, body):
    """Reflow one page's [Line] into (text, bold) paragraphs: a bold transition,
    a vertical gap larger than the body line-height, or a numbered recital
    marker starts a new one."""
    paras, cur, prev_top, prev_bold = [], [], None, None
    for line in lines:
        if cur and (line.bold != prev_bold
                    or prev_top is None
                    or line.top - prev_top > body * PARA_GAP
                    or L.RE_RECITAL.match(line.text.split(" ", 1)[0])):
            paras.append(cur)
            cur = []
        cur.append((line.text, line.bold))
        prev_top, prev_bold = line.top, line.bold
    if cur:
        paras.append(cur)
    out = []
    for para in paras:
        text = ""
        for line, _ in para:
            text = dehyphenate(text, line)
        text = normalize_space(text)
        if text:
            out.append((text, all(b for _, b in para)))
    return out


def _is_continuation(prev_text, prev_bold, next_text, next_bold, voc):
    """Whether `next_text` at the top of a page continues `prev_text` from the
    bottom of the previous page."""
    if prev_bold or next_bold:
        return False
    if prev_text.endswith((".", ":", ";", "!", "?")):
        return False
    first = next_text.split(" ", 1)[0]
    if L.RE_RECITAL.match(first):
        return False
    if voc.article_heading.match(next_text) or voc.heading.match(next_text):
        return False
    if voc.enacting.search(next_text) or voc.preamble_kind(next_text) != "preamble":
        return False
    return True


def _extract_cover_and_title(paras, doc, voc):
    """When an act has an institutional preamble opener near the top, strip the
    OJ section boilerplate ('I', '(Rättsakter...)') and fold the act title lines
    before the opener into `doc.title` rather than emitting them as preamble
    paragraphs (matching Formex)."""
    opener_idx = None
    for i, (text, _bold) in enumerate(paras[:15]):
        if (voc.article_heading.match(text)
                or L.RE_RECITAL.match(text.split(" ", 1)[0])
                or voc.preamble_kind(text) != "preamble"):
            break
        if RE_PREAMBLE_OPENER.search(text):
            opener_idx = i
            break
    if opener_idx is None:
        return paras
    title_parts = [t for t, _ in paras[:opener_idx] if not RE_OJ_SECTION.match(t)]
    if title_parts and not doc.title:
        candidate = normalize_space(" ".join(title_parts))
        if len(candidate) <= TITLE_MAX:
            doc.title = candidate
    return paras[opener_idx:]


def parse_pdf(path, celex, lang):
    """A PDF manifestation -> EurlexDoc (best-effort structure from text)."""
    voc = L.vocab(lang)
    doc = EurlexDoc(celex=celex, uri=BASE % celex, doctype=doctype(celex), lang=lang)
    pages = pdf_page_lines(path, lang)

    # metadata: the OJ header line(s) near the top of page 1 (before stripping)
    first_lines = pages[0][1] if pages else []
    head = " ".join(ln.text for ln in first_lines[:6])
    doc.date = eu_date(head)
    oj = RE_OJ.search(head)
    if oj:
        doc.oj = "%s %s" % (oj.group(1), oj.group(2))

    body_size = line_body_size(ln for _, lines in pages for ln in lines)
    body_leading = _body_leading(pages)

    paras = []
    notes = []
    prev_open_note = False
    for _, raw_lines in pages:
        lines = _strip_page_header(raw_lines)
        lines, page_notes, prev_open_note = _split_footnotes(
            lines, body_size, body_leading, prev_open_note)
        for num, ntext in page_notes:
            if num is None and notes:
                notes[-1] = (notes[-1][0], normalize_space(dehyphenate(notes[-1][1], ntext)))
            elif num is not None:
                notes.append((num, ntext))
        lines = _strip_inline_superscripts(lines, body_size)
        page_paras = _reflow_page_lines(lines, body_leading)
        if (paras and page_paras
                and _is_continuation(paras[-1][0], paras[-1][1],
                                     page_paras[0][0], page_paras[0][1], voc)):
            merged = normalize_space(dehyphenate(paras[-1][0], page_paras[0][0]))
            paras[-1] = (merged, False)
            page_paras = page_paras[1:]
        paras.extend(page_paras)

    paras = _extract_cover_and_title(paras, doc, voc)

    in_body = False
    for text, _bold in paras:
        if voc.article_heading.match(text) and len(text) <= 60:
            num = L.article_num(text)
            m = voc.article.match(text)
            assert m is not None, text
            doc.body.append(Block("article", text[m.end():].strip(),
                                  num=num, anchor=num, label=m.group(0).strip()))
            in_body = True
        elif voc.heading.match(text) and (text.isupper() or len(text) <= 40):
            doc.body.append(Block("heading", text, level=1))
        elif (m := L.RE_RECITAL.match(text.split(" ", 1)[0])):
            num = m.group(1)
            body = text.split(" ", 1)[1] if " " in text else ""
            doc.body.append(Block("recital" if not in_body else "point", body, num=num))
        elif in_body:
            doc.body.append(Block("paragraph", text))
        else:
            doc.body.append(Block(voc.preamble_kind(text), text))
            if voc.enacting.search(text):
                in_body = True

    for num, ntext in notes:
        doc.body.append(Block("note", ntext, num=num))
    return doc
