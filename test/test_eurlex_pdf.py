"""eurlex/parse_pdf: the thin consumer of lib/pdftext.

Locks in the 2026-07 consolidation (parse_pdf had forked lib/pdftext's
extractor wholesale), its behavioural fix (the OJ header date goes through
parse_html's shared `eu_date`), and the OJ PDF cleanup: single- and two-line
running headers, horizontal rules, Special-Edition CELEX stamps, inline
superscript footnote callouts, page-bottom footnotes (Patterns A & B plus
cross-page continuations), cover/title extraction before the preamble opener,
and cross-page paragraph continuation."""

from ferenda.eurlex import parse_pdf as pp
from ferenda.eurlex.parse_html import eu_date
from ferenda.lib.pdftext import Line, Run


def _line(text, top, bold=False, left=85, size=18):
    return Line(text, top, bold, bold, False, size=size,
                runs=[Run(left, left + len(text) * 8, text, bold, False, size)])


def test_pdf_page_lines_uses_shared_extractor_with_hidden(monkeypatch):
    """pdf_page_lines delegates to lib's pdf_pages with hidden=True (the
    ocrmypdf text layer is invisible) instead of a forked extractor."""
    seen = []
    monkeypatch.setattr(pp, "pdf_pages",
                        lambda path, hidden: seen.append(hidden) or [(1, [_line("x", 10)])])
    pages = pp.pdf_page_lines("doc.pdf")
    assert [(pno, [l.text for l in ls]) for pno, ls in pages] == [(1, ["x"])]
    assert seen == [True]


def test_reflow_page_lines_bold_transition_and_dehyphenation():
    """Bold transitions split headings from body text, while consecutive bold
    lines at normal leading stay together as one wrapped heading/title;
    hyphenated line breaks are healed on join."""
    lines = [_line("En bestäm-", 100),
             _line("melse i akten.", 112),
             _line("Den gäller alla.", 124),
             _line("Artikel 2", 160, bold=True),
             _line("Nästa stycke.", 172)]
    assert pp._reflow_page_lines(lines, 12) == [
        ("En bestämmelse i akten. Den gäller alla.", False),
        ("Artikel 2", True),
        ("Nästa stycke.", False)]


def test_parse_pdf_header_metadata_via_shared_eu_date(monkeypatch):
    """The OJ header date/number: one eu_date definition (parse_html's), no
    duplicate regex in parse_pdf."""
    pages = [(1, [
        _line("Europeiska unionens officiella tidning L 333/1", 10),
        _line("14.12.2022", 22),
        _line("Svensk utgåva", 34),
        _line("Artikel 1", 300, bold=True),
        _line("Denna förordning träder i kraft.", 360),
    ])]
    monkeypatch.setattr(pp, "pdf_page_lines", lambda path, lang: pages)
    doc = pp.parse_pdf("doc.pdf", "32022R9999", "swe")
    assert doc.date == "2022-12-14"
    assert doc.oj == "L 333"
    article = next(b for b in doc.body if b.kind == "article")
    assert article.num == "1"
    assert article.label == "Artikel 1"


def test_parse_pdf_strips_oj_headers_cover_superscripts_and_extracts_footnotes(monkeypatch):
    """Regression for 32006R1907 (REACH) and 2004–2006 OJ PDFs:
    - OJ running headers and horizontal rule lines are dropped from body
      (metadata kept).
    - OJ section ('I', '(Rättsakter...)') and wrapped bold title before the
      preamble opener populate `doc.title` instead of emitting preamble blocks.
    - Inline superscript callouts ('1', '2 3') do not split citations/recitals
      and stray space before punctuation is cleaned without mutating inputs.
    - Page-bottom footnotes (including a cross-page continuation) are extracted
      into `note` blocks at the end of `doc.body`.
    - A recital wrapping across a page break stays one recital block."""
    p1 = [
        _line("30.12.2006 SV Europeiska unionens officiella tidning L 396/1", 74, size=15),
        _line("___________________________________________________________", 95, size=15),
        _line("I", 158, left=443, size=21),
        _line("(Rättsakter vilkas publicering är obligatorisk)", 203, left=281, size=18),
        _line("Europaparlamentets och rådets förordning (EG) nr 1907/2006", 315, bold=True, left=207),
        _line("av den 18 december 2006", 346, bold=True, left=350),
        _line("EUROPAPARLAMENTET OCH EUROPEISKA UNIONENS RÅD HAR ANTAGIT DENNA", 689),
        _line("FÖRORDNING", 720),
        _line("1", 865, bold=True, left=630, size=12),
        _line("med beaktande av Europeiska ekonomiska och sociala kommitténs yttrande ,", 867),
        _line("1", 1072, bold=True, left=85, size=12),
        _line("EUT C 112, 30.4.2004, s. 92 och", 1075, left=139),
    ]
    p2 = [
        _line("L 396/2 SV Europeiska unionens officiella tidning 30.12.2006", 74, size=15),
        _line("av följande skäl:", 122),
        _line("(1) Denna förordning ersätter direktiv 93/67/EEG,", 171),
        _line("2 3", 199, bold=True, left=407, size=12),
        _line("direktiv 93/105/EG , samt direktiv 2000/21/EG och", 202, left=149),
        _line("EUT C 294, 25.11.2005, s. 38.", 1116, left=139),
    ]
    p3 = [
        _line("30.12.2006 SV Europeiska unionens officiella tidning L 396/3", 74, size=15),
        _line("säkerställer en hög skyddsnivå", 122, left=149),
        _line("för människors hälsa och miljön.", 153, left=149),
        _line("HÄRIGENOM FÖRESKRIVS FÖLJANDE.", 215),
        _line("Artikel 1 Syfte", 277),
        _line("Denna förordning gäller kemikalier", 339),
        _line("och deras säkra användning.", 370),
    ]
    monkeypatch.setattr(pp, "pdf_page_lines", lambda path, lang: [(1, p1), (2, p2), (3, p3)])
    doc = pp.parse_pdf("reach.pdf", "32006R1907", "swe")

    assert doc.date == "2006-12-30"
    assert doc.oj == "L 396"
    assert doc.title == "Europaparlamentets och rådets förordning (EG) nr 1907/2006 av den 18 december 2006"
    # input Line objects are not mutated in place
    assert p1[9].text.endswith("yttrande ,")

    assert not any("officiella tidning" in b.text.lower() for b in doc.body)
    assert [(b.kind, b.num, b.text) for b in doc.body] == [
        ("preamble", None, "EUROPAPARLAMENTET OCH EUROPEISKA UNIONENS RÅD HAR ANTAGIT DENNA FÖRORDNING"),
        ("citation", None, "med beaktande av Europeiska ekonomiska och sociala kommitténs yttrande,"),
        ("recital", None, "av följande skäl:"),
        ("recital", "1", "Denna förordning ersätter direktiv 93/67/EEG, direktiv 93/105/EG, samt direktiv 2000/21/EG och säkerställer en hög skyddsnivå för människors hälsa och miljön."),
        ("preamble", None, "HÄRIGENOM FÖRESKRIVS FÖLJANDE."),
        ("article", "1", "Syfte"),
        ("paragraph", None, "Denna förordning gäller kemikalier och deras säkra användning."),
        ("note", "1", "EUT C 112, 30.4.2004, s. 92 och EUT C 294, 25.11.2005, s. 38."),
    ]
    art = next(b for b in doc.body if b.kind == "article")
    assert art.label == "Artikel 1"


def test_parse_pdf_strips_split_two_line_oj_headers_celex_stamp_and_paren_footnotes(monkeypatch):
    """Split two-line OJ headers (2004 `SV` + header, 1980s issue/date +
    header), Special-Edition CELEX stamps (`380R2641`), and Pattern B `( )`
    footnotes (2000 OJ PDFs) are all cleaned out of title and body."""
    p1 = [
        _line("SV", 63, left=60, size=11),
        _line("30.4.2004 Europeiska unionens officiella tidning L 153/99", 65, left=120, size=14),
        _line("380R2641", 120, left=60, size=9),
        _line("KOMMISSIONENS DIREKTIV 2004/78/EG", 180, bold=True, left=200, size=14),
        _line("av den 29 april 2004", 198, bold=True, left=300, size=14),
        _line("EUROPEISKA GEMENSKAPERNAS KOMMISSION HAR ANTAGIT DETTA DIREKTIV", 260, size=14),
        _line("med beaktande av fördraget om upprättandet av Europeiska gemenskapen,", 300, size=14),
        _line("HÄRIGENOM FÖRESKRIVS FÖLJANDE.", 340, size=14),
        _line("Artikel 1", 380, bold=True, size=14),
        _line("Detta direktiv träder i kraft i dag.", 410, size=14),
        _line("1", 1163, left=67, size=7),
        _line("( ) EGT L 337, 24.12.1994, s. 66.", 1162, left=64, size=12),
    ]
    monkeypatch.setattr(pp, "pdf_page_lines", lambda path, lang: [(1, p1)])
    doc = pp.parse_pdf("dir.pdf", "32004L0078", "swe")

    assert doc.date == "2004-04-30"
    assert doc.oj == "L 153"
    assert doc.title == "KOMMISSIONENS DIREKTIV 2004/78/EG av den 29 april 2004"
    assert not any("officiella tidning" in b.text.lower() for b in doc.body)
    assert [(b.kind, b.num, b.text) for b in doc.body if b.kind == "note"] == [
        ("note", "1", "EGT L 337, 24.12.1994, s. 66."),
    ]


def test_parse_pdf_english_has_adopted_does_not_eat_preamble(monkeypatch):
    """In English acts, 'HAS ADOPTED THIS DECISION:' *closes* the preamble.
    When the institutional opener is outside RE_PREAMBLE_OPENER, cover
    extraction stops at the first visa/recital and preserves the preamble."""
    p1 = [
        _line("No L 116/36 30.4.83", 75, left=60, size=17),
        _line("Official Journal of the European Communities", 76, left=220, size=21),
        _line("DECISION OF THE EEA JOINT COMMITTEE", 180, bold=True, size=16),
        _line("THE EEA JOINT COMMITTEE,", 240, size=16),
        _line("Having regard to the Agreement on the European Economic Area,", 285, size=16),
        _line("and in particular Article 98 thereof,", 305, size=16),
        _line("Whereas the Agreement should be amended", 350, size=16),
        _line("to incorporate recent acts;", 370, size=16),
        _line("HAS ADOPTED THIS DECISION:", 415, size=16),
        _line("Article 1", 460, bold=True, size=16),
        _line("Annex II is amended", 505, size=16),
        _line("as set out below.", 525, size=16),
    ]
    monkeypatch.setattr(pp, "pdf_page_lines", lambda path, lang: [(1, p1)])
    doc = pp.parse_pdf("eng.pdf", "21994D0001", "eng")

    assert doc.oj == "L 116"
    assert not any("official journal" in b.text.lower() for b in doc.body)
    kinds = [b.kind for b in doc.body]
    assert "citation" in kinds
    assert "recital" in kinds
    assert "article" in kinds


def test_eu_date_searches_within_header_blob():
    """eu_date finds the date anywhere in the text (the PDF path hands it a
    joined header blob), not only at the start."""
    assert eu_date("officiella tidning 9.4.1968 L 88/1") == "1968-04-09"
    assert eu_date("9.4.1968") == "1968-04-09"
    assert eu_date("no date here") is None
