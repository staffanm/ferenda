"""Parse a myndighetsföreskrift PDF into the :class:`Regulation` model and
project it to a JSON artifact.

The shape is shared across all ~100 författningssamlingar (they follow the same
Swedish authoring conventions -- the *Myndigheternas skrivregler* masthead, an
``N kap.``/``N §`` body), so one parser serves every agency and a new fs stays
download-config only. The corpus is, however, deeply heterogeneous -- scanned
1990s PDFs with no font signal, 600-page förteckningar with no §§ at all,
two-column mastheads that text extraction mangles -- so every step is
best-effort: a missing date or an unparsed bemyndigande is ``None``/empty, never
an error, and a body with not one § still yields a document (its stycken).

Two layers over the shared font-aware extraction (``lib.pdftext``):

  * **body** -- :func:`classify` turns the page paragraphs into ``kapitel`` /
    ``paragraf`` / ``rubrik`` / ``stycke`` blocks. The structural markers are
    read *textually* (a block that begins ``N §`` or ``N kap.``), not from font:
    bold is reliable on a modern FFFS PDF but absent on a scanned one, while the
    text convention holds across the corpus. ``structure.nest`` then builds the
    kapitel/paragraf tree, minting the SFS ``#K2P3`` anchors that make each
    paragraf a citation target.
  * **metadata** -- :func:`extract_metadata` lifts the masthead facts the model
    carries: beslutsdatum, ikraftträdande, "Utkom från trycket", the
    ``bemyndigande`` (the empowering SFS paragrafer, via the citation engine --
    the edge that lets a statute list the regulations issued under it), the EU
    directives a footnote says it ``genomför``, and the regulations it replaces.
"""

import calendar
import re
from dataclasses import replace
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString

from ..lib import begrepp, compress, datasets, tabell
from ..lib.artifact import footnote_nodes
from ..lib.lagrum import (
    EULAGSTIFTNING,
    FORESKRIFT,
    KORTLAGRUM,
    LAGRUM,
    Ref,
    interleave,
    sfs_parser,
    yield_overlaps,
)
from ..lib.markdown import begrepp_uri
from ..lib.pdftext import (
    RE_KAP_MARK,
    RE_PARA_MARK,
    SWEDISH_OCR_LANG,
    Para,
    is_page_number,
    needs_ocr,
    ocr_pdf,
    ocr_text_pages,
    page_paragraphs,
    pdf_pages,
    ruled_footnotes,
)
from ..lib.util import MONTHS, approximate_date, confine
from .agencies import REGISTRY
from .harvest import RE_DESIGNATION, normalise, series_slug
from .model import Amendment, Block, Consolidation, Regulation, regulation_uri
from .structure import RE_LEAD_PARA, nest

# The definition-detection rules for föreskriftstext (lib.begrepp). The scope
# phrases are what a föreskrift writes where an SFS writes "I denna lag ..."
# ("I dessa föreskrifter avses med ..."). Only the announced modes run: the
# coinage modes (parantes, brottsrubricering) were measured noisy on
# PDF-extracted text and a föreskrift never states an offence.
BEGREPP_RULES = begrepp.Rules(
    scopes=("dessa föreskrifter", "föreskrifterna", "dessa allmänna råd",
            "denna författning", "detta kapitel", "denna paragraf"),
    modes=("normal", "loptext"))

# a föreskrift cites SFS (the empowering law), EU directives (what it
# implements) and its siblings -- an agency's regulations cross-refer constantly
# ("Utöver denna föreskrift gäller MSBFS 2020:7"), and the metadata relations
# (upphäver/ändrar, RE_FS_REF below) only ever capture the masthead's, never one
# in the operative text. It does not cite case law or förarbeten. KORTLAGRUM
# links pinpointed abbreviation refs ("32 § LVU", the corpus's densest
# pinpointed-abbreviation seam); its trigger requires the pinpoint, so a bare
# "enligt LVU" -- which names no provision -- stays plain text by design.
PARSE_TYPES = [LAGRUM, EULAGSTIFTNING, FORESKRIFT, KORTLAGRUM]

RE_RUBRIK_NUM = re.compile(r"^(\d+(?:\.\d+)*)\s+\S")     # "2.1 Heading"
RE_LIST_ITEM = re.compile(r"^(?:\d+[.)]|[-–—•])\s")       # "1." / "– " list rows
# a heading has to say something: MCFFS 2026:11 sets a stray bold 8-point "."
# on page 12, which is a typesetting artifact and listed in the table of
# contents as a heading named "."
RE_HAS_LETTER = re.compile(r"[^\W\d_]")
# the årsutgåva inside a föreskrift designation ("PMFS 2023:12" -> 2023), which
# is what dates a consolidation: its newest amendment is its own cutoff
RE_FS_YEAR = re.compile(r"\b(\d{4}):\d")

# masthead facts (best-effort; the layout that carries them is often mangled)
RE_DATE = re.compile(r"den\s+(\d{1,2})\s+(%s)(?:\s+(\d{4}))?" % "|".join(MONTHS),
                     re.IGNORECASE)
RE_BESLUTAD = re.compile(r"besluta[det]\w*\s+den\s+(\d{1,2})\s+(\w+)\s+(\d{4})", re.I)
RE_UTKOM = re.compile(r"Utkom\s+från\s+trycket.*?den\s+(\d{1,2})\s+(\w+)\s+(\d{4})",
                      re.IGNORECASE | re.DOTALL)
RE_IKRAFT = re.compile(r"träder\s+i\s+kraft\s+den\s+(\d{1,2})\s+(\w+)\s+(\d{4})", re.I)
# Whose entry into force a "träder i kraft" sentence states, read from the noun
# immediately before the verb -- the only position the corpus ever puts the
# subject in (10 830 occurrences, 199 of them with none of these nouns there). A
# föreskrift quotes dates that are not its own: 99 sentences say "Förordningen
# träder i kraft …" of an EU regulation named in a "Jfr" footnote, 45 read "…
# som träder i kraft …" about the act being amended. The determiner is not
# required, because the noun alone already disambiguates -- except for
# `ändring`, which admits 4 real provisions ("Ändringarna träder i kraft …",
# AFS 1993:10) at the price of also admitting a quoted "Ändringsförordningen".
RE_IKRAFT_SUBJECT = re.compile(
    r"(?:författ|föreskrift|allmänna\s+råd|kungörelse"
    r"|arbetsordning|beslut|ändring)\w*\s*$", re.I)
# What overrides an ändring declaration (RE_ANDRING / RE_AMENDING_FORMULA below):
# a masthead saying the document is the base regulation *with its amendments
# folded in*. Such a text names the amendments it incorporates
# ("Grundförfattningen i dess lydelse med införda ändringar omtryckt CSNFS
# 2009:3 ändrad CSNFS 2023:8"), so the amendment wording matches although the
# document is a grundförfattning and dated as one. 48 föreskrifter print such a
# note; without this veto 11 of them took the date of the newest amendment bound
# into them -- CSNFS 1998:7, decided in 1998, came into force in 2026.
RE_KONSOLIDERAD_MASTHEAD = re.compile(
    r"ändringar\s+införda|grundförfattningen\s+i\s+dess\s+lydelse"
    r"|i\s+dess\s+lydelse\s+(?:enligt|med)|konsoliderad", re.I)
# The bemyndigande clause every agency föreskrift must carry -- 18 b §
# författningssamlingsförordningen (1976:725): "I ingressen till författningen
# skall uppgift lämnas om det bemyndigande på vilket myndighetens beslutanderätt
# grundar sig". A föreskrift without one is this parser failing, not the
# document being silent, so the clause is found in two explicit steps rather
# than by one regex that can quietly match the wrong occurrence.
RE_STODAV = re.compile(r"[Mm]ed\s+stöd\s+av\b")
STODAV_WINDOW = 600     # longest real clause seen is FFFS 2014:12's ~400 chars
# Where the clause stops: the preamble verb it runs into, "att"/"i fråga om"
# (past which an ändringsförfattning names the föreskrift it *amends*, which is
# not its bemyndigande), or the end of the sentence.
#
# "End of sentence" cannot be a bare `\.`. A delegation almost always runs
# through a chapter, so "7 kap. 7 § fastighetstaxeringslagen (1979:1152)"
# truncated at the abbreviation dot to " 7 kap" -- no §, no act, nothing to
# resolve. That single character was most of the missing corpus, a delegation
# into an unchaptered act being the exception. Nor can it be "a period followed
# by a capital": the sentence a clause most often runs into is the first
# provision, ". 1 § Dessa föreskrifter …", which opens with a digit. So the test
# looks *behind* instead, at the abbreviations that occur inside a lagrum.
#
# The verbs are \b-anchored: unanchored, "kungör" matched inside "kungörelsen"
# and cut "13 § kungörelsen (1958:272) om tjänstekort" to "13 §", losing the act.
RE_STODAV_END = re.compile(
    r"\b(?:föreskriver|kungör|beslutar|meddelar|följande|att)\b"
    r"|\bi\s+fråga\s+om\b"
    # the abbreviations that occur *inside* a lagrum, whose dot is not a
    # sentence: kapitel, moment, bihang, stycke, nummer, punkt, m.fl., f/ff
    r"|(?<!\bkap)(?<!\bmom)(?<!\bbih)(?<!\bst)(?<!\bnr)(?<!\bpkt)(?<!\bp)"
    r"(?<!\bm)(?<!\bfl)(?<!\bff)(?<!\bf)\.")


def stodav_clause(text):
    """The "med stöd av …" bemyndigande clause of a föreskrift's ingress, or
    None. The window is bounded so a clause whose terminator two-column
    extraction has mangled yields its opening -- partial but right -- instead of
    running on into the body and collecting unrelated citations; and the *first*
    occurrence always wins, so a document with a long clause cannot silently
    fall through to a later, unrelated "med stöd av" further down."""
    start = RE_STODAV.search(text)
    if not start:
        return None
    window = text[start.end():start.end() + STODAV_WINDOW]
    end = RE_STODAV_END.search(window)
    return window[:end.start()] if end else window
# active masthead form ("ersätter/upphäver …") and the transitional-provision
# passive ("Genom föreskrifterna upphävs … (PMFS 2019:2)")
# -- not "upphävs genom SJVFS 2021:13", the register's stamp on a repealed
# document's own PDF (it names the document's repealer, and a föreskrift
# never states its own repeal), and not "upphör att gälla", whose target
# stands before the verb (RE_UPPHOR_BEFORE) while what follows names the
# successor ("upphör att gälla vid ikraftträdandet av … (SJVFS 1994:22)")
# The capture ends at a sentence end: a full stop before a capital or, once
# RE_ENUMERATOR has run, an item dash ("… om hållande av hund och katt. 2.
# Bestämmelserna …", SJVFS 2020:8); "a." and "b." are item markers (SJVFS
# 2019:71), like "saknr." and "m.m." not sentence ends.
# The verb is prose, so never all capitals: "UPPHÄVS" alone is the register's
# stamp again, split from its "GENOM" line (SJVFS 2012:24).
RE_ERSATTER = re.compile(
    r"\b(?:[eE]rsätter|[uU]pphäv(?:er|s)(?!\s+[gG][eE][nN][oO][mM]\b)"
    r"|[uU]pphör(?!\s+(?:att\s+)?gälla))\b")
ERSATTER_WINDOW = 1800      # longest real clause seen is SJVFS 2021:48's ~1 500
# Where that clause stops: the sentence end, a blank line or the signature
# rule. The capital after the full stop is read case-sensitively -- folded to
# any letter (which is what re.IGNORECASE did to the class), "upphävs 1.
# föreskriften (RFS 2001:7) …" ended at the item number and the target was
# never reached (RFS 2002:9).
RE_ERSATTER_END = re.compile(
    r"(?<!saknr)(?<!\bnr)(?<!kap)(?<!m\.m)(?<!\s[a-zåäö])\.\s+(?=[A-ZÅÄÖ−])"
    r"|\n\s*\n|[_–]{5,}")


def ersatter_clauses(text):
    """Every "ersätter/upphäver(s) …" clause of `text`, each as (its object,
    the object plus the text just past it -- where the date stands).

    The window is bounded first and cut at the sentence end after, the way
    :func:`stodav_clause` reads the bemyndigande, rather than by one pattern
    that has to find the end before it matches at all: where the page foot
    runs the sentence straight into the signature line ("… 2013.Socialstyrelsen
    LARS-ERIK HOLM") the window holds no sentence end, and the clause was then
    not read at all -- SOSFS 2008:17 names two föreskrifter it repeals and
    recorded neither."""
    for verb in RE_ERSATTER.finditer(text):
        window = text[verb.end():verb.end() + ERSATTER_WINDOW]
        end = RE_ERSATTER_END.search(window)
        obj = window[:end.start()] if end else window
        past = verb.end() + len(obj)
        yield obj, obj + " " + text[past:past + REPEAL_DATE_WINDOW]
# the target *before* the verb, in an ikraftträdande sentence: "träder i kraft
# den 28 februari 2003, då Livsmedelsverkets föreskrifter (SLVFS 1993:18) om
# material … upphör att gälla" (LIVSFS 2003:2). Bounded by the sentence, whose
# colons are only the numbers' own.
# an enumerator inside a repeal sentence ("upphävs 1. Livsmedelsverkets
# föreskrifter (1993:21) …, 2. …", LIVSFS 2014:4) is not the sentence's end;
# it becomes a dash item marker, which `_repeal_object` splits on
# (not the tail of a designation: "SJVFS 2021:13.\nGodkänd" is a footnote's end)
RE_ENUMERATOR = re.compile(r"(?<![:\d/])\b\d{1,3}\.\s+(?=[A-ZÅÄÖ(\d])")
RE_SKALL_UPPHORA = re.compile(r"\bska(?:ll)?\s+([^.;]{0,300}?)\s+upphöra\s+att\s+gälla", re.DOTALL | re.I)
# ("upphör gälla", SJVFS 2019:6, drops the "att")
RE_UPPHOR_BEFORE = re.compile(r"([^;]{0,2500}?)\b(?:upphör[t]?|ska(?:ll)?\s+upphöra)(?:\s*\([^)]*\))?\s+(?:att\s+)?gälla",
                              re.DOTALL | re.I)
# the same shape with "upphävs" for the verb, which RE_ERSATTER reads only
# forwards: "Dessa föreskrifter träder i kraft den 1 juli 2006 då
# Kammarkollegiets föreskrifter (KAMFS 1998:1) … upphävs" (KAMFS 2006:1). The
# subordinating "då" is required -- a bare backwards "upphävs" would read the
# subject of "Genom författningen upphävs …" as the object -- and "upphävs
# genom" is the register's stamp, as in RE_ERSATTER.
RE_UPPHAVS_BEFORE = re.compile(
    r"\bdå\b([^;]{0,600}?)\bupphävs\b(?!\s+[gG][eE][nN][oO][mM]\b)", re.DOTALL | re.I)
# where that sentence starts: the last full stop followed by a capital
# ("m.m." and "t.o.m." are not sentence ends), or the rule a föreskrift draws
# above its ikraftträdande clause -- without it the clause runs on back into
# the last paragraf of the body, whose "23 §" then reads as a repeal of a
# provision and drops the regulation the clause names (RIFS 2018:2)
RE_SENTENCE_START = re.compile(r"(?<!saknr)(?<!\bnr)(?<!kap)(?<!m\.m)(?<!\s[a-zåäö])\.\s+(?=[A-ZÅÄÖ−])"
                                r"|[_–]{5,}")
# a repeal of a *provision* names one before the regulation: "att 17 § verkets
# föreskrifter (LIVSFS 2005:20) … ska upphöra att gälla" (LIVSFS 2011:8),
# "bilaga 2 till …", "övergångsbestämmelserna till …" -- the regulation stays
RE_PROVISION = re.compile(
    r"\d+\s*§|§§|\bbilag(?:a\s+(?:\d|[a-zåäö]\b|till|i|av)|an\b|orna\s+till\b)|\bpunkt(?:en|erna)?\b|övergångsbestämmelse",
    re.I)
# the amending formula's own "att": "i fråga om verkets föreskrifter (SJVFS
# 2017:44) om …, dels att 3 § ska upphöra att gälla" (SJVFS 2024:4) repeals a
# provision; the object is what the last such "att" introduces
RE_ATT_PROVISION = re.compile(r"\b(?:dels\s+)?att\s+(?=\d|bilag|rubrik|punkt|övergångs)", re.I)
# a page foot's footnote lines, which land inside the sentence when no rule
# separates them: "… gödsel m.m.\n6 SJVFS 2004:62 7 SJVFS 2005:74" after the
# object (SJVFS 2010:1), "\n3 SJVFS 1994:23. 4 Föreskrifterna upphör att gälla"
# before the verb (SJVFS 2000:105)
RE_FOOTNOTE_LINE = re.compile(r"(?:\n|\.\s+)\d{1,3}\s+(?=[A-ZÅÄÖ])")


def _repeal_object(segment, whole=False, tail=False):
    """The regulations a repeal sentence's object names, item by item, or
    nothing for an item that is a provision of one. An enumerated object
    ("upphävs 1. 2 kap. 1 § … (SJVFS 2002:98), 2. … (SJVFS 2012:24)",
    SJVFS 2026:3) is read per item, each cut at "om ändring i". Except for a
    list, the object is first cut to its own sentence and to the subordinate
    clause after "då" (an omtryck reprints its base's entry-into-force
    sentence, whose "då …" clause names what that base repealed), and off any
    footnote line the page foot put inside it -- keeping the part next to the
    verb: the first when the verb opens the object, the last (`tail`) when the
    object stands before "ska upphöra att gälla"."""
    if not whole:
        segment = RE_ATT_PROVISION.split(
            RE_SENTENCE_START.split(segment)[-1].rsplit(" då ", 1)[-1])[-1]
        segment = RE_FOOTNOTE_LINE.split(segment)[-1 if tail else 0]
    if whole and not RE_UPPHOR_ITEM.search(segment) and re.search(r"\b[89]\d:\d+\b", segment):
        return segment
    kept = []
    for i, item in enumerate(RE_UPPHOR_ITEM.split(segment)):
        item = cut_at_andring(item)
        first = RE_FS_REF.search(item) or RE_BARE_OWN_REF.search(item)
        if first and RE_PROVISION.search(item[:first.start()]):
            continue
        # a list item names one regulation; what follows its designation is
        # the title, or page furniture ("12 SJVFS 2021:10.", a footnote at the
        # page foot, lands inside SJVFS 2025:10's item for SJVFS 2009:3)
        kept.append(item[:first.end()] if first and (whole or i) else item)
    return " ".join(kept)
# an enumerator inside a repeal sentence ("upphävs 1. Livsmedelsverkets
# föreskrifter (1993:21) …, 2. …", LIVSFS 2014:4) is not the sentence's end
# the list form: "följande föreskrifter ska upphöra att gälla den 1 januari
# 2006: − Livsmedelsverkets föreskrifter (SLVFS 1978:21) om …, − …" (LIVSFS
# 2005:24), "Nedanstående föreskrifter upphör att gälla enligt följande. 1. …"
# (LIVSFS 2012:4). The items run to the next blank line, the entry-into-force
# sentence or the signature rule; each item is cut at "om ändring i" like a
# title, so repealing an amendment leaves its base regulation alone.
RE_UPPHOR_LIST = re.compile(
    # the agency may stand between the announcement and the noun: "att följande
    # av Riksarkivets allmänna råd för kommuner och landsting ska upphöra att
    # gälla:" (RA-FS 2011:1, and four more RA-FS documents)
    r"(?:följande|nedanstående)\s+(?:av\s+\S{1,40}\s+)?"
    r"(?:föreskrifter|allmänna\s+råd|författningar|kungörelser)\b"
    r"[^:]{0,160}?(?:upphävs|upphöra\s+att\s+gälla|upphör\s+att\s+gälla)[^:]{0,160}?"
    # the announcement may end in a full stop and a line break where the list
    # that follows it needs no colon ("Följande allmänna råd upphör att gälla
    # den 15 september 2008.\nRikspolisstyrelsens allmänna råd (RPSFS
    # 2000:13) om …", RPSFS 2008:8)
    r"(?::|nämligen|enligt\s+följande\.|\.\s*\n)\s*(.{0,12000}?)"
    r"(?=\n\s*\n|Dessa\s+föreskrifter\s+träder|[_–]{5,}|$)", re.DOTALL | re.I)
RE_UPPHOR_ITEM = re.compile(r"\s(?=(?:\d{1,3}\.|[a-zåäö][.)]|[−•–-])\s)")
# the enumerated passive: "Genom författningen upphävs 1. Statens jordbruksverks
# föreskrifter (SJVFS 1999:102) om …, 2. … (SJVFS 2002:98) om …" (SJVFS 2021:48,
# twelve items; SJVFS 2026:8 has seventeen a)–q) items), read after
# RE_ENUMERATOR has turned the numbers into item dashes. It is one sentence,
# far longer than RE_ERSATTER's window, and crosses page breaks: a full stop
# ends it only when no item marker follows within the next few lines (a page
# foot's footnote, "92 SJVFS 2021:13.", sits between items m) and n)), or
# when the next line is an entry-into-force sentence (an omtryck prints its
# amendments' "1. Denna författning träder i kraft …" points right after).
RE_UPPHAVS_LIST = re.compile(
    r"\bupphävs\s+(?:respektive\s+upphör\s+att\s+gälla\s+)?(?=(?:−|[a-zåäö][.)])\s)(.{0,12000}?)"
    r"(?:(?<!m\.m)(?<!\s[a-zåäö])\.\s*\n(?!(?:[^\n]*\n){0,4}\s*(?:−|[a-zåäö][.)])\s)"
    r"|\n(?=[^\n]*\bträder\s+i\s+kraft\b)|\n\s*\n|$)", re.DOTALL | re.I)
# the decision form of a pure repeal, where the target precedes the verb:
# "Konkurrensverket beslutar att Konkurrensverkets allmänna råd (KKVFS 2015:2)
# om näringsförbud … ska upphöra att gälla den 1 mars 2021." (KKVFS 2021:2)
RE_UPPHORA = re.compile(r"\b(?:beslutar|föreskriver)\b.{0,200}?\batt\b(.*?)\bska(?:ll)?\s+upphöra\s+att\s+gälla",
                        re.DOTALL | re.I)
# a förteckning över gällande föreskrifter, the list 18 c § författnings-
# samlingsförordningen (1976:725) has an agency publish (LIVSFS 2007:1, whose
# masthead is that very line; SLVFS 1997:3, OCR'd as "fö rteckningar")
# The indefinite article says the sentence *mentions* one instead: every SOSFS
# cover prints "Socialstyrelsen ger årligen ut en förteckning över gällande
# föreskrifter och allmänna råd", and that standing line disarmed the repeal
# step for all 58 SOSFS documents on the first two pages of which it stands --
# SOSFS 2008:17 names two föreskrifter it repeals and recorded neither. A
# document that *is* a förteckning prints the phrase as its own title.
RE_FORTECKNING = re.compile(r"(?<!\ben\s)(?<!\btill\s)(?<!\bsenaste\s)\bf[öo]\s?rteckning(?:en|ar)?\s+över\s+"
                            r"(?:gällande\s+)?(?:föreskrifter|författningar)"
                            r"|18\s*c\s*§\s*författningssamlingsförordningen", re.I)
# noun form in a title ("föreskrift om upphävande av … (BOLFS 2006:1)")
RE_UPPHAVANDE = re.compile(r"\bupphävande\s+av\b(?!\s+vissa\s+(?:regler|bestämmelser|delar)\b|\s+\d+\s*§)(.*?)(?:\.|$)",
                           re.DOTALL | re.I)
# NFS/TFS … ELSÄK-FS; the pre-2002 Livsmedelsverket masthead prints "SLV FS
# 1996:1" with a space, which `_fs_key` folds away like the hyphen. "…FA" is
# ESVFA/STKFA, published as föreskrifter och allmänna råd rather than as a
# författningssamling
# the vertical's one designation pattern (`harvest.RE_DESIGNATION`), under the
# name the parser has always read a *cited* designation by. It used to be a
# second, narrower spelling here -- all-capitals, and ending in FS or FA -- so
# a citation of RA-MS, BFNAR, LBS, FoHMFS, JvSFS, SiSUVFS or Naturvårdsverkets
# AR matched nothing and the repeal or amendment it stated was never recorded.
RE_FS_REF = RE_DESIGNATION
# an ändringsförfattning's own title names its target: "… föreskrifter om
# ändring i <agency>s föreskrifter (ÅFS 2005:5) om …". Some agencies drop
# their own series designation in the parenthesis ("föreskrifter (2007:12)");
# the possessive title implies the record's own fs, so a bare ref is accepted
# only right after a "föreskrifter…"/"allmänna råd…" word (an SFS parenthesis
# like "förordningen (2001:512)" must never mint a föreskrift target).
RE_ANDRING = re.compile(r"ändring(?:ar)?\s+(?:i|av)\b", re.IGNORECASE)
# Where "om ändring i" ends a repeal item, and where it opens the next one.
# A repeal list is cut at the first "ändring i" so that repealing an amendment
# leaves its base alone: in "(KVFS 2007:6) om ändring i … (KVFS 2006:26)" the
# words follow the target's own number and open *its* title, and the base named
# after them stays in force. The same words can instead introduce the next item
# -- EIFS 2013:7 repeals two regulations, and the second arrives as "och
# Energimarknadsinspektionens föreskrifter om ändring i …" -- and cutting there
# lost it.
#
# The closing bracket tells them apart. Words that follow a regulation's own
# number in brackets belong to that regulation; with no number before them they
# open a new one. Over the whole corpus this changes three repeal lists and
# loses no target anywhere: EIFS 2013:7 gains eifs/2011:5, SKOLFS 2005:20 gains
# skolfs/1996:2 and SÄIFS 1998:7 gains säifs/1997:2.
#: an agency's possessive -- a capitalised word ending in s. What stands between
#: a designation and "ändring i" decides which document the verb belongs to, and
#: a new agency is what introduces a new one.
RE_POSSESSIVE = re.compile(r"\b[A-ZÅÄÖ][\wåäöÅÄÖ-]*s\b")


def cut_at_andring(item):
    """`item` up to the "ändring i" that ends it, or whole when none does.

    A repeal list is cut at "ändring i" so that repealing an amendment leaves
    its base alone: in "(KVFS 2007:6) om ändring i … (KVFS 2006:26)" the words
    follow the target's own number and open *its* title, and the base named
    after them stays in force. The same words can instead introduce the next
    item, and then cutting loses it -- EIFS 2013:7 repeals two regulations and
    the second arrives as "och Energimarknadsinspektionens föreskrifter om
    ändring i …".

    What separates them is whether a new agency is named. The verb belongs to
    the designation last printed unless another agency's possessive stands
    between the two, which is what opens a new item. Reading the gap's *length*
    instead does not work: "(SKSFS 2010:2) och allmänna råd om ändring i" is
    three words and one document, "(10/2015) med ändring i" is one word and one
    document, and the EIFS gap is five words and two.

    A verb that stands before every designation in the item is an
    ändringsförfattning describing itself and names no target of its own, so it
    ends the item too: PMFS 2016:19 repeals RPSFS 2009:2 and prints "föreskrifter
    om ändring i Rikspolisstyrelsens föreskrifter … (FAP 490-1, RPSFS 2007:5)",
    whose 2007:5 is the base that stays in force."""
    for m in RE_ANDRING.finditer(item):
        bracket = item.rfind(")", 0, m.start())
        if bracket < 0 or not RE_POSSESSIVE.search(item[bracket:m.start()]):
            return item[:m.start()]
    return item
# The other way a document declares it amends another: the amending enacting
# formula, "föreskriver … i fråga om <författning>" against a grundförfattning's
# "föreskriver följande". It is the only declaration an Omtryck carries whose
# title restates the base regulation's (SKSFS 2014:3). The span between the two
# halves has to admit periods -- the bemyndigande sitting in it abbreviates
# ("med stöd av 2 kap. 1 § förordningen (2010:1879), i fråga om …"), and 269
# mastheads phrase it that way.
RE_AMENDING_FORMULA = re.compile(
    r"föreskriver\b.{0,160}?\bi\s+fråga\s+om\b", re.IGNORECASE | re.DOTALL)
# the designation printed right after the type word, where a title states
# the document's own number -- or, in an omtryck, its base's
RE_TITLE_DESIGNATION = re.compile(
    r"(?:föreskrifter|allmänna\s+råd|kungörelse)\s*\(([A-ZÅÄÖ]+(?:-| )?FS)\s*(\d{4}):(\d+)\)")
# Bare "allmänna råd (2005:1)" is not one: Jordbruksverket numbered its
# allmänna råd in a series of their own ("Statens jordbruksverks allmänna råd
# (2005:1) om lagring och spridning av gödsel", repealed by SJVFS 2013:40,
# is not SJVFS 2005:1 om ansökan om vissa jordbrukarstöd); allmänna råd in
# the författningssamling print its designation or share a "föreskrifter och
# allmänna råd" title.
# The singular definite is the same reference: Riksdagsförvaltningen writes
# "Genom föreskriften upphävs föreskriften (2001:5) om särskilt betalkort …"
# (RFS 2015:5), never naming the agency or the series. The bare singular is
# not: "föreskrift om övertagande av uppgiften enligt 7 a §
# förvaltningsprocesslagen (1971:291)" (KVVFS 2005:7) describes a regulation
# and names an act.
# Whose samling a bare number belongs to when the sentence names an agency.
# A repeal often cites a regulation by agency and bare number, with no
# designation: EIFS 2012:4 repeals "Närings- och teknikutvecklingsverkets
# föreskrifter och allmänna råd (1995:1)", which is NUTFS 1995:1 and not the
# eifs/1995:1 the document's own samling would give. Each series.json title
# opens with its agency's possessive, so the name in the sentence is matched
# against those.
#
# Three guards, each measured against a real sentence the looser rule got wrong:
#
#   * the possessive stands immediately before the type word, and the number
#     immediately after it. "Boverkets föreskrifter till 19 § lagen (1988:786)"
#     (RFFS 1993:8) and "Skatteverkets föreskrifter om säkerhet enligt lagen
#     (1994:1563)" (RSFS 1997:5) put an *act* in the brackets;
#   * no designation stands between them. HSLF-FS 2026:27 prints
#     "Socialstyrelsens föreskrifter HSLF-FS (2023:33)", whose number is the
#     printed samling's, not Socialstyrelsen's own;
#   * the name owns one samling. "Riksarkivets" opens the title of both RA-FS
#     and RA-MS, and RA-FS is the general series while RA-MS is specific to one
#     agency, so a bare "Riksarkivets föreskrifter (2019:12)" in an RA-FS
#     document is that same series. An ambiguous name therefore keeps the
#     document's own samling, which is what it already answered.
#
# Corpus-wide this corrects EIFS 2012:4 -> nutfs/1995:1, TRVFS 2015:3 ->
# vvfs/2001:118, eight ÅFS documents -> raafs, and SNFS 1993:7 -> sjofs/1985:24.
RE_NAMED_OWN_REF = re.compile(
    r"([A-ZÅÄÖ][\w\-]*(?:\s+(?:och|för)?\s*[\wåäöA-ZÅÄÖ\-]+){0,4}s)\s+"
    r"(?:föreskrift(?:en|er(?:na)?)(?:\s+och\s+allmänna\s+råd)?|kungörelsen?)"
    r"\s*\((\d{4}):(\d+)\)")


def _series_by_possessive():
    """{agency possessive: {fs, …}} off each series title's opening words."""
    owners: dict[str, set[str]] = {}
    for fs, row in _FS_SERIES.items():
        m = re.match(r"(.*?s)\s+(?:författningssamling|myndighetsspecifika)",
                     row.get("title") or "")
        if m:
            owners.setdefault(m.group(1), set()).add(fs)
    return owners


RE_BARE_OWN_REF = re.compile(
    r"(?:föreskrift(?:en|er(?:na)?)(?:\s+och\s+allmänna\s+råd)?|kungörelsen?)"
    r"(?![^();]{0,60}\b(?:förordning|lag|bemyndigande)\b)"
    r"[^();]{0,60}?\((\d{4}):(\d+)\)")
RE_FS_REF_REVERSED = re.compile(
    r"\b([A-ZÅÄÖ]+(?:-| )?(?:FS|FA))\s*(\d{1,3})/((?:19|20)\d{2})\b")
# One agency reinvented the citation: Migrationsverket numbers its own
# föreskrifter the other way round, the lopnummer before the year.
# "Migrationsverkets föreskrift (19/2010) med bemyndigande för Sveriges
# ambassad i Islamabad …" (MIGRFS 2013:1) is MIGRFS 2010:19, and ten repeal
# notices name their target in no other way. Read only for a series whose
# series.json row declares `number_form`, so the föreskrift parser keeps one
# spelling of a reference and the exception stays where the exception is.
# Bounded and guarded even there, unlike RE_BARE_OWN_REF, because "N/YYYY" is
# the ordinary way to cite an EU act and Migrationsverket cites plenty of them.
#: the `number_form` values series.json may declare. None is the ordinary
#: årsutgåva:löpnummer every other samling prints, and a value outside this set
#: is a typo in a hand-edited registry: it would disable the reversed form with
#: no signal, and the ten MIGRFS repeal notices that name their target in no
#: other way would lose it again.
NUMBER_FORMS = (None, "lopnummer/arsutgava")
RE_BARE_OWN_REF_REVERSED = re.compile(
    r"\bföreskrift(?:en|er(?:na)?)?(?:\s+och\s+allmänna\s+råd)?"
    r"(?![^()]{0,40}förordning)[^()]{0,40}?\((\d{1,3})/((?:19|20)\d{2})\)",
    re.IGNORECASE)
# the issuing agency, read from the masthead (searched over a whitespace-collapsed
# copy, since two-column extraction breaks the lines apart). Three signals, tried
# in order:
#   1. the "Utgivare:" line as "<person>, <agency>" -- keep the agency (the segment
#      after the first comma), up to the ISSN / Utkom / FS-number the masthead runs
#      on into. A line with no comma is just a name (extraction often drops the
#      agency), so it yields nothing and the name signals take over.
# (case is significant throughout -- the captured agency must begin at a real
# uppercase letter, so these patterns carry no IGNORECASE; the anchor words spell
# both cases where a masthead varies them.)
RE_UTGIVARE = re.compile(
    r"Utgivare:[^,]{1,60},\s*([A-ZÅÄÖ][a-zåäö0-9 .-]{2,55}?)"
    r"\s*(?:ISSN|[A-ZÅÄÖ]|\d{4}:\d+|$)")
#   2. the publication title "<agency>s författningssamling" -- the agency is the
#      possessive prefix (the genitive -s optional: an older masthead prints
#      "Krisberedskapsmyndigheten Författningssamling" without it). Prose-safe --
#      "författningssamling" never occurs in the operative text.
# An agency name is one Capitalised word followed by lowercase continuation words
# ("Myndigheten för samhällsskydd och beredskap"); the continuation class excludes
# uppercase, so the capture cannot bleed left into a preceding heading word
# ("Skyltning Överlåtelse Transport Sprängämnesinspektionen"), and the optional
# trailing -s absorbs the genitive.
# The bound is 70 characters, not 55: "Myndigheten för tillväxtpolitiska
# utvärderingar och analyser" needs 59 after its leading capital, and with the
# shorter bound neither of its masthead occurrences matched -- RE_FS_TITLE then
# searched on and captured "Tillväxtanaly" out of the agency's short name in a
# repeal clause further down the page (MTFS 2023:1, MTFS 2023:2).
RE_FS_SERIES = re.compile(
    r"([A-ZÅÄÖ][a-zåäö0-9 .-]{2,70}?)s?\s+[Ff]örfattningssamling\b")
#   3. failing that, the föreskrift's own name "<agency>s föreskrifter/allmänna råd"
#      -- the genitive -s is mandatory here so a prose "följande allmänna råd" can
#      never be mistaken for a possessive agency prefix.
RE_FS_TITLE = re.compile(
    r"([A-ZÅÄÖ][a-zåäö0-9 .-]{2,70}?)s\s+(?:[Ff]öreskrift(?:er)?|[Aa]llmänna\s+råd)\b")
# HSLF-FS is the one samling several agencies issue into, and its masthead is
# the samling's rather than the document's: the series line reads "Gemensamma
# författningssamlingen avseende hälso- och sjukvård, socialtjänst, läkemedel,
# folkhälsa m.m." and the Utgivare line names its editor at Socialstyrelsen --
# over Inspektionen för vård och omsorgs, Läkemedelsverkets and TLV:s
# föreskrifter alike. Both signals therefore say Socialstyrelsen for every
# HSLF-FS document, so a masthead that names the shared samling keeps only the
# document's own "<agency>s föreskrifter".
RE_GEMENSAM_SAMLING = re.compile(r"Gemensamma\s+författningssamlingen")
RE_DIREKTIV_CELEX = re.compile(r"/celex/\d+L\d")    # a directive (…L…), not a reg (…R…)
# the "Jfr … direktiv …" implementation footnote; the directive right after "Jfr"
# is the one the föreskrift genomför (any further directives in the clause are ones
# *it* amends, not ones this föreskrift implements).
RE_JFR = re.compile(r"\bJfr\b(.*?)(?:\.\s|\n\n|\Z)", re.DOTALL)
# the verb that closes a föreskrift preamble ("… föreskriver följande")
RE_PREAMBLE_END = re.compile(r"föreskriver|\bkungör\b|beslutar|meddelar", re.I)   # kungör, not kungörelse
# the masthead's closing clause when nothing else marks the body: "beslutat den
# 31 augusti 2017." / "beslutade den 15 juni 2026."
RE_BESLUTAD_LINE = re.compile(r"\s*besluta(?:de?|t)\s+den\s+\d", re.I)
# the publication stamp as the reflow leaves it beside the decision date, whole
# or as the tail of a date the column break cut: "Utkom från trycket den 16
# januari 2003", "2003.", "september 2001" (KAMFS 2002:2, 2003:2, 2001:2)
RE_STAMP = re.compile(
    r"(?:[\s.;,]|Utkom\s+från\s+trycket\b|(?:den\s+\d{1,2}\s+)?(?:(?:%s)\s+)?\d{4}\b)*"
    % "|".join(MONTHS), re.I)
# a masthead's last date with the operative sentence right after it: "utfärdad
# den 30 augusti 2018. Regeringen …" (SKOLFS 2018:225), "1996-06-19 Regeringen …"
RE_DATE_THEN_SENTENCE = re.compile(
    r"(?:\bden\s+\d{1,2}\s+(?:(?i:%s))\s+\d{4}|\b\d{4}-\d\d-\d\d)[.;]?\s+(?=[A-ZÅÄÖ])"
    % "|".join(MONTHS))


def _dedupe_bemyndigande(uris):
    """Drop a bare-law URI when a paragraf of that same law is also cited -- the
    paragraf is the precise empowering edge ('förordningen (2013:587)' plus '4 §'
    -> keep …/2013:587#P4, not the looser …/2013:587)."""
    laws_with_para = {u.split("#", 1)[0] for u in uris if "#" in u}
    return sorted(u for u in uris if "#" in u or u not in laws_with_para)


def _iso(day, month_word, year):
    """Swedish 'den 25 juni 2013' parts -> ISO '2013-06-25', or None if the month
    word is not a month or the year is missing."""
    month = MONTHS.get(month_word.lower())
    if month and year:
        return "%s-%02d-%02d" % (year, month, int(day))
    return None


# --------------------------------------------------------------------------
# body: page paragraphs -> typed blocks
# --------------------------------------------------------------------------

def _rank_rubriker(blocks, start):
    """Give every rubrik of the operative body its depth, in place.

    The depth is the rank of the heading's font size among the sizes the body's
    *other* headings use, largest first, which is how a template's own nesting
    survives without anyone naming its point sizes. Level 1 is the kapitel
    heading, so a chaptered föreskrift's rubriker start at 2 -- without that
    every heading of a chaptered document was level 1 and its whole table of
    contents read flat, chapter and subheading side by side (all 1 370 chaptered
    regulations in the corpus).

    Ranked over `blocks[start:]`, not the whole PDF: the masthead sets the
    document title in the same size as a kapitel heading, and counting it pushed
    every real rubrik one level deeper than it is. A size the scheme does not
    know (a heading found by its number rather than its font, or a scanned PDF
    with no font at all) takes the deepest level in use."""
    body = blocks[start:]
    has_kapitel = any(b.kind == "kapitel" for b in body)
    sizes = sorted({b.size for b in body if b.kind == "rubrik" and b.size},
                   reverse=True)
    for b in body:
        if b.kind == "rubrik":
            rank = sizes.index(b.size) if b.size in sizes \
                else max(len(sizes) - 1, 0)
            b.level = (2 if has_kapitel else 1) + rank


def classify(paras, pageno):
    """A page's paragraphs -> föreskrift blocks. Structural markers are read from
    the text (``N §`` / ``N kap.`` at the block start), so the classification
    survives a scanned PDF with no font; bold and short length back up an
    *unnumbered* heading (``Definitioner``)."""
    out = []
    for p in paras:
        text = p.text
        mk, mp = RE_KAP_MARK.match(text), RE_PARA_MARK.match(text)
        if mk:
            out.append(Block("kapitel", text, pageno, num=mk.group(1), size=p.size))
        elif mp:
            out.append(Block("paragraf", text, pageno,
                             num=re.sub(r"\s+", "", mp.group(1)), size=p.size))
        elif (p.bold or RE_RUBRIK_NUM.match(text)) and len(text) < 120 \
                and RE_HAS_LETTER.search(text) and not RE_LIST_ITEM.match(text):
            m = RE_RUBRIK_NUM.match(text)
            out.append(Block("rubrik", text, pageno, size=p.size,
                             num=m.group(1) if m else None))
        else:
            out.append(Block("stycke", text, pageno, size=p.size))
    return out


# a bullet list the reflow glued into one paragraph. Poppler sets the bullet as
# its own run, so the character survives extraction and the item boundaries with
# it -- 7 688 blocks of the corpus carry at least one. Only the bullet is split
# on: an en dash is Swedish punctuation as often as it is a list marker, and a
# leading "1." is already the shape `RE_LIST_ITEM` guards headings against.
# Both characters are real: an agency that sets its bullets in Symbol prints
# U+F0B7, and SKSFS 2014:7 uses it 90 times with not one U+2022 -- tested for
# with the pattern itself, since a guard naming only U+2022 left that document
# (and DVFS 2014:19's six Symbol bullets, mixed in with 141 ordinary ones) with
# every item glued into running text.
RE_BULLET = re.compile(r"\s*[•\uf0b7]\s*")


def _split_bullets(block):
    """`block` as itself, or as the intro stycke plus the ``lista`` its text runs
    into. The lead-in keeps its own block ("Ledningens utbildning bör omfatta"),
    since it is the sentence the items complete."""
    if block.kind != "stycke" or not RE_BULLET.search(block.text):
        return [block]
    lead, *items = RE_BULLET.split(block.text)
    items = [i.strip() for i in items if i.strip()]
    if not items:
        return [block]
    out = [Block("stycke", lead.strip(), block.page, size=block.size)] \
        if lead.strip() else []
    return out + [Block("lista", "", block.page, size=block.size,
                        children=[Block("punkt", i, block.page, size=block.size)
                                  for i in items])]


# the heading a föreskrift sets over the advisory text under a paragraf. It is
# the whole line, and the documents themselves state the status it marks:
# "Allmänna råd har en annan juridisk status än föreskrifter. De är inte
# tvingande." The optional "till …" names the provision the råd explains
# ("Allmänna råd till 2 kap. 1 § andra stycket häkteslagen (2010:611)"), which
# is the heading's own words and is kept as the section's label.
RE_ALLMANNA_RAD = re.compile(r"^Allmänn[at]\s+råd(?:\s+till\s+.+)?$", re.IGNORECASE)
# the rule of underscores a föreskrift draws above its closing block, and the
# sentence boundary the closing clause starts after
RE_SLUTRULE = re.compile(r"[_–]{5,}")
RE_SENTENCE_END = re.compile(r"[.!?]\s+")


def _closing_split(text):
    """`text` cut into (what still belongs to the råd, the closing matter), the
    second empty where the block carries none.

    The **closing matter** is the ikraftträdande/övergångsbestämmelser and the
    signature that follow the operative body. A råd cannot reach past the body
    it explains: without this cut it did, and the page then set binding text
    inside the advisory box under a label saying it is not binding -- the exact
    inverse of what the section is for (TFS 2009:2, KVFS 2021:2, RPSFS 2011:12;
    ~180 regulations print a råd in that position).

    Cutting inside the block, not moving the whole block, because the reflow
    glues the råd's last paragraph to the clause that follows it: KVFS 2021:2
    prints "… Ett sådant behov föreligger normalt för en intagen som är dömd
    för sexualbrott … ___________ Dessa föreskrifter … träder i kraft den 1 maj
    2021." as one paragraph, and moving it out ended the råd mid-sentence while
    IAFFS 2025:5 -- whose råd is that one paragraph -- lost its råd entirely.

    Two signals: the rule of underscores drawn above the closing block, and a
    "träder i kraft" sentence whose subject is *this* document -- the same pair
    `ikrafttradande_date` uses to tell the document's own date from one it
    quotes, so a råd that discusses another act's entry into force stays a råd.
    """
    cut = None
    if rule := RE_SLUTRULE.search(text):
        cut = rule.start()
    if (m := RE_IKRAFT.search(text)) and RE_IKRAFT_SUBJECT.search(text[:m.start()]):
        # the clause starts at its own sentence, not at the verb
        ends = [e.end() for e in RE_SENTENCE_END.finditer(text, 0, m.start())]
        start = ends[-1] if ends else 0
        cut = start if cut is None else min(cut, start)
    if cut is None:
        return text, ""
    return text[:cut].rstrip(), text[cut:].lstrip()


def _group_allmanna_rad(blocks):
    """The run with each allmänt råd folded into its own ``allmanna_rad`` block.

    A råd opens on the heading line and runs to the next structural marker --
    the next kapitel, paragraf or rubrik, a second råd, or the document's
    closing matter (:func:`_closes_rad`). That is the printed convention: a råd
    explains the § above it and the next § ends it. Left flat, its text read as
    further stycken of a binding paragraf (6 419 blocks across 895
    regulations)."""
    out = []
    for b in blocks:
        if RE_ALLMANNA_RAD.match(b.text.strip()):
            out.append(Block("allmanna_rad", b.text.strip(), b.page, size=b.size))
        elif out and out[-1].kind == "allmanna_rad" \
                and b.kind not in ("kapitel", "paragraf", "rubrik"):
            head, tail = _closing_split(b.text)
            if not tail:
                # the common case, and the only one a container block can take:
                # a lista's or tabell's own text is empty and its content hangs
                # in `children`, so it must pass through whole
                out[-1].children.append(b)
            else:
                if head:
                    out[-1].children.append(
                        Block(b.kind, head, b.page, size=b.size))
                out.append(Block("stycke", tail, b.page, size=b.size))
        else:
            out.append(b)
    # a heading whose råd turned out to be empty (the page broke under it) is
    # not a section -- keep the text rather than dropping it (rule:fail-fast)
    return [Block("rubrik", b.text, b.page, size=b.size)
            if b.kind == "allmanna_rad" and not b.children else b
            for b in out]


def _decides_in_prose(text):
    """Whether the sentence that states the decision date goes on past it:
    "Riksåklagaren beslutade den 22 februari 2010 om ändring i …" (ÅFS 2010:1),
    against the masthead's own "beslutade den 28 juni 2013."."""
    decision = RE_BESLUTAD.search(text)
    return bool(decision and re.match(r"\s+[a-zåäö]", text[decision.end():]))


def _split_masthead(blocks):
    """`blocks` with the paragraph that holds both the masthead's end and the
    whole notice cut in two, for a notice with no kapitel or paragraf. The
    reflow joins the two when the page sets no space between them, and dropping
    the masthead then dropped the notice.

    Either the operative sentence follows a date and nothing follows it:
    "… om skolindex för år 1997 1996-06-19 Regeringen föreskriver att …"
    (SKOLFS 1996:14). Or no preamble verb marks it, and it follows the decision
    date: "beslutat den 11 april 2017 Statistiska centralbyrån ger till känna
    att …" (SCBFS 2017:7), with the publication stamp's column in between in
    "beslutade den 27 november 2002. Utkom från trycket den 16 januari 2003 Med
    stöd av …" (KAMFS 2002:2)."""
    if any(b.kind in ("kapitel", "paragraf") for b in blocks):
        return blocks
    for i, b in enumerate(blocks):
        if verb := RE_PREAMBLE_END.search(b.text):
            dates = list(RE_DATE_THEN_SENTENCE.finditer(b.text, 0, verb.start()))
            if i + 1 < len(blocks) or not dates:
                return blocks
            at = dates[-1].end()
            break
    else:
        i = next((i for i, b in enumerate(blocks) if RE_BESLUTAD_LINE.search(b.text)), None)
        if i is None or not (decision := RE_BESLUTAD.search(blocks[i].text)):
            return blocks
        text = blocks[i].text
        stamp = RE_STAMP.match(text, 0 if _decides_in_prose(text) else decision.end())
        assert stamp, "RE_STAMP matches the empty string, so it always matches"
        at = stamp.end()
    text = blocks[i].text
    if not text[:at].strip() or not RE_HAS_LETTER.search(text[at:]):
        return blocks
    return [*blocks[:i], replace(blocks[i], text=text[:at].strip()),
            replace(blocks[i], text=text[at:].strip()), *blocks[i + 1:]]


def _body_start(blocks):
    """Where the operative body begins, as ``(index, separated)``: the index
    past the masthead and the ingress (författningssamling name, utgivare,
    ISSN, the Utkom/beslutade/med-stöd-av lines), and whether anything marked
    that boundary at all.

    The first ``kapitel``/``paragraf`` marker is the reliable boundary; a
    föreskrift with no §§ at all (a short declarative, a förteckning) has none,
    so we fall back to the block just after the closing preamble verb ('…
    föreskriver följande'); an allmänt råd with neither (KKVFS 2017:3, a
    numbered list after "beslutat den 31 augusti 2017.") ends its masthead on
    that decision date; failing even that, ``(0, False)`` keeps everything.

    ``separated`` is what tells that last case from a document whose first
    block *is* the boundary. Both give index 0, and a caller that reads the two
    as one searches a whole body for a masthead title. No stored document has a
    paragraf as its first block -- 0 of 13,498 -- so the two states have never
    yet met, which is exactly why the difference belongs in the answer rather
    than in the caller.

    The decision date is *searched* for, not matched at the block's start:
    pdftohtml merges the masthead's second column into the line beside it, so
    TFS 2024:17's block reads "den 4 december 2024 beslutat den 19 november
    2024." and an anchored test never fired -- 64 Tullverket documents were
    left with a masthead of nothing and published no title."""
    for i, b in enumerate(blocks):
        if b.kind in ("kapitel", "paragraf"):
            return i, True
    for i, b in enumerate(blocks):
        if RE_PREAMBLE_END.search(b.text):
            # with nothing after it, the sentence is the whole body: "Regeringen
            # föreskriver att … ska upphöra att gälla." (SKOLFS 2018:225)
            return (i if i + 1 == len(blocks) else i + 1), True
    for i, b in enumerate(blocks):
        if RE_BESLUTAD_LINE.search(b.text):
            # A masthead line ends here. A notice instead goes on to state what
            # was decided (ÅFS 2010:1), and that sentence is the body.
            return (i if _decides_in_prose(b.text) else i + 1), True
    return 0, False


def _masthead_blocks(blocks, start):
    """The blocks metadata reads as the masthead: those before the body, and the
    body's opening sentence too where that is the one that closes the masthead
    ("Regeringen föreskriver att …", SKOLFS 1996:14). The title is printed up to
    that verb, and is found by it."""
    opening = blocks[start:start + 1]
    if opening and opening[0].kind == "stycke" and (
            RE_PREAMBLE_END.search(opening[0].text) or RE_BESLUTAD_LINE.search(opening[0].text)):
        return blocks[:start + 1]
    return blocks[:start]


# the masthead lines that are the *samling's* furniture rather than this
# document's own words: the samling title, its publisher and ISSN, the "Utkom
# från trycket" stamp and the FS number. The title sentence ends the masthead --
# a föreskrift's title is printed as the opening of a sentence the preamble
# completes ("… för väsentliga och viktiga verksamhetsutövare; beslutade den 15
# juni 2026.") -- so the ingress opens at the first block past it.
RE_MASTHEAD_LINE = re.compile(
    r"författningssamling|Utgivare|ISSN|Utkom\s+från\s+trycket"
    r"|^[A-ZÅÄÖ][A-ZÅÄÖ\-]*\s*\d{4}:\d+\s*$", re.IGNORECASE)


def _ingress_start(blocks, body_start):
    """The index where the föreskrift's **ingress** begins -- the preamble that
    states the day it was decided and the bemyndigande it rests on ("Myndigheten
    för civilt försvar föreskriver … med stöd av 38 § p. 5 …").

    That text is required by 18 b § författningssamlingsförordningen (1976:725)
    and it is the document's own opening words, but the parser used to drop it
    with the masthead: `_body_start` skips to the first ``N §``, so 11 538 of the
    corpus's 11 899 regulations published no preamble at all. It is found by
    walking *back* from the body to the last thing that cannot be ingress. Three
    signals stop the walk, measured over 250 random regulations:

      * a **rubrik** -- 150 of 229. The commonest by far: a heading before the
        first § ends the masthead, and everything after it is the document
        speaking.
      * a **masthead furniture line** -- 47. The samling name, the utgivare,
        the ISSN, the "Utkom från trycket" stamp, the FS number
        (:data:`RE_MASTHEAD_LINE`).
      * the **title sentence's semicolon** -- 30. A föreskrift's title is
        printed as the opening of a sentence the preamble completes ("… för
        väsentliga och viktiga verksamhetsutövare; beslutade den 15 juni 2026.").

    The remaining 2 reach the top without meeting any of them -- the thin-
    masthead population `role_declaration` documents, whose first ``N §`` sits
    inside a running head. Those blocks may well *be* an ingress, but nothing
    here separates them from the title, so they return `body_start` (no ingress)
    rather than publishing the title as a preamble stycke.
    """
    # A decision sentence with prose after its date starts the body itself.
    # Its preceding title can contain an interleaved publication-date column,
    # so walking back from it would take that title for an ingress.
    if body_start < len(blocks) and blocks[body_start].kind not in ("kapitel", "paragraf") \
            and RE_BESLUTAD_LINE.search(blocks[body_start].text) \
            and _decides_in_prose(blocks[body_start].text):
        return body_start
    for i in range(body_start - 1, -1, -1):
        if RE_MASTHEAD_LINE.search(blocks[i].text) or blocks[i].kind == "rubrik" \
                or blocks[i].text.rstrip().endswith(";"):
            return i + 1
    return body_start


def _page_body_lines(lines, identifier, pageno, appendices):
    """Remove the separate chapter header and footer before reading tables.

    AFS sets ``Kapitel N`` or ``Bilaga N`` immediately below its own running
    identifier. Both lines use the same small type. A footer outside the body
    can otherwise join the last definition cell before ``page_paragraphs``
    gets a chance to remove it.

    The first ``Bilaga N`` stays: other agencies print the appendix's own
    heading in that place, on its first page (TFS 2019:6). `appendices` holds
    the labels met on earlier pages, and the label met here is added to it.
    """
    if len(lines) >= 2:
        head, label = lines[:2]
        if (head.text.strip() == identifier
                and re.fullmatch(r"(?:Kapitel|Bilaga)\s+\d+[a-z]?", label.text.strip())
                and head.size and label.size == head.size
                and 0 < label.top - head.top <= 2 * head.size):
            name = label.text.strip()
            if name.startswith("Kapitel") or name in appendices:
                lines = [head, *lines[2:]]
            appendices.add(name)
    if len(lines) >= 2:
        previous, footer = lines[-2:]
        if (is_page_number(footer.text, pageno)
                and footer.top - (previous.bottom or previous.top + previous.size)
                > 2 * max(previous.size, footer.size)):
            lines = lines[:-1]
    return lines


def parse_body(pages, identifier):
    """All blocks of a föreskrift, page by page, masthead included (the caller
    reads metadata from the masthead, then drops it via :func:`_body_start`),
    plus the page-foot footnotes split off the body. The running header is the
    identifier (``FFFS 2013:10``), which the printed pages repeat, so
    ``page_paragraphs`` strips it.

    Three page-level shapes are read before the prose reflow, because each is
    lost once the lines are folded into paragraphs: the notes under a page's
    footnote rule, the two-column ordförklaringar table, and (after the reflow)
    the bullet lists and allmänna råd the reflow glues into one stycke."""
    blocks, notes, appendices = [], [], set()
    for pageno, lines in pages:
        body_lines, page_notes = ruled_footnotes(lines)
        notes += page_notes
        body_lines = _page_body_lines(body_lines, identifier, pageno, appendices)
        for kind, th_or_lines, rows in tabell.split_two_column(body_lines):
            if kind == "tabell":
                blocks.append(Block("tabell", "", pageno, rows=list(rows),
                                    th=bool(th_or_lines)))
                continue
            for block in classify(page_paragraphs(th_or_lines, identifier, pageno),
                                  pageno):
                blocks += _split_bullets(block)
    blocks = _split_masthead(_group_allmanna_rad(tabell.merge_continued(blocks)))
    _rank_rubriker(blocks, _body_start(blocks)[0])
    return blocks, notes


# --------------------------------------------------------------------------
# metadata: the masthead facts the model carries
# --------------------------------------------------------------------------

def _first_date(rx, text, target_year=None):
    if target_year is not None:
        for m in rx.finditer(text):
            if int(m.group(3)) in (target_year, target_year - 1):
                return _iso(*m.groups())
    m = rx.search(text)
    return _iso(*m.groups()) if m else None


RE_WRAP_HYPHEN = re.compile(r"(\w)-\s+(?!och\b|eller\b|samt\b)([a-zåäö])")
# font-extraction artifact in some PDFs where "fi"/"fl" ligatures carry an extra space
RE_LIGATURE_SPLIT = re.compile(r"\b(fi|fl)\s+([a-zåäö]{3,})")


def extract_publisher(masthead):
    """The issuing agency, read from the PDF masthead -- the one place the *real*
    issuer is knowable (the harvest label is only the current custodian, so an
    older MSBFS number may in truth name Statens räddningsverk, not MSB, and an
    inherited SÄIFS/SRVFS number its own defunct agency).

    Tries, in order: the ``Utgivare:`` line's agency, the "<agency>s
    författningssamling" masthead title, then the föreskrift's own
    "<agency>s föreskrifter" name (see the ``RE_*`` patterns above). ``None`` when
    the masthead yields none of them, so the caller keeps the harvest-time label.

    The first two signals belong to the *samling*, which is one agency's for all
    but HSLF-FS -- seven agencies issue into that one, so its masthead names
    Socialstyrelsen as its editor over every document in it and only the third
    signal speaks for the issuer (:data:`RE_GEMENSAM_SAMLING`)."""
    flat = re.sub(r"\s+", " ", masthead)       # two-column extraction breaks lines
    if RE_GEMENSAM_SAMLING.search(flat):
        # only the document's own name speaks here, and that name is the part
        # the second column interrupts -- "Föreskrifter om ändring i Tandvårds-
        # och | Utkom från trycket | läkemedelsförmånsverkets föreskrifter"
        # otherwise names "Utkom från trycket läkemedelsförmånsverket" as the
        # issuer. The other samlingar are read as before, seam and all, because
        # their Utgivare line answers first and never reaches this pattern.
        m = RE_FS_TITLE.search(" ".join(RE_MASTHEAD_COLUMN.sub(" ", flat).split()))
        return RE_WRAP_HYPHEN.sub(r"\1\2", m.group(1)).strip(" .,-") if m else None
    for rx in (RE_UTGIVARE, RE_FS_SERIES, RE_FS_TITLE):
        m = rx.search(flat)
        if m:
            return RE_WRAP_HYPHEN.sub(r"\1\2", m.group(1)).strip(" .,-")
    return None


def ikrafttradande_date(text, declaration):
    """The date *this* föreskrift entered into force, chosen among every
    "träder i kraft den …" the document prints. ``declaration`` is where the
    document says what it is (see :func:`role_declaration`).

    Three such sentences can appear in one document and only one is the
    document's own. Sentences about somebody else's regulation are dropped first
    (:data:`RE_IKRAFT_SUBJECT`). Of what remains, an ändringsförfattning's own
    provision is the *last* -- the text it reprints from the base regulation
    comes before its own transitional block -- and a grundförfattning's is the
    *first*, since a printed grundförfattning carries the transitional blocks of
    the amendments made to it after its own. Reading the first one always (which
    this did until 2026-08-08) gave 328 föreskrifter an entry into force before
    the day they were decided, SJÖFS 2006:39 among them.

    Falls back to the unfiltered sentences when the document phrases its
    provision with a subject the census did not see (199 of 10 830), so a
    recognised date is never lost to the filter."""
    hits = list(RE_IKRAFT.finditer(text))
    own = [m for m in hits if RE_IKRAFT_SUBJECT.search(text[:m.start()])] or hits
    if not own:
        return None
    amends = ((RE_ANDRING.search(declaration) or RE_AMENDING_FORMULA.search(declaration))
              and not RE_KONSOLIDERAD_MASTHEAD.search(declaration))
    return _iso(*(own[-1] if amends else own[0]).groups())


def role_declaration(masthead, harvest_title):
    """Where to look for the document's declaration that it amends another one.

    Its own masthead is the authority, but 259 föreskrifter have next to none:
    `_body_start` finds its first ``N §`` inside a running head, leaving
    `masthead` empty or a fragment like "GRUNDLÄGGANDE BESTÄMMELSER" (SJVFS
    prints one on page 1). For 38 of those the harvest title is the only
    surviving copy of the "om ändring i …" phrase, so both are searched. The
    harvest title cannot be trusted *alone* -- it is link chrome often enough
    that `clean_title` exists to throw it away -- but as a second place to find
    a declaration the masthead lost, it costs nothing.

    Both are read through `normalise`: a masthead and a listing title are
    exactly the strings a designation is read out of, and the ändring or
    repeal a declaration states is named by one ("RA–FS 1991:1", RA-FS
    2019:2, whose en dash matched no designation at all)."""
    return normalise(f"{masthead} {harvest_title or ''}")


#: how far past a repeal clause its effective date can stand ("… ska upphöra
#: att gälla den 1 mars 2021.")
REPEAL_DATE_WINDOW = 200
# the two forms a repeal clause dates itself in, measured over the corpus in
# #39: 31 documents say "den D <månad> YYYY", 80 "vid utgången av [<månad>]
# YYYY", 53 say nothing. "Vid utgången av" is the last day of the month named,
# or of the year when none is.
RE_REPEAL_DEN = re.compile(r"\bden\s+(\d{1,2})\s+(%s)\s+(\d{4})" % "|".join(MONTHS),
                           re.IGNORECASE)
RE_REPEAL_UTGANG = re.compile(r"\bvid\s+utgången\s+av\s+(?:(%s)\s+(?:månad\s+)?)?(\d{4})" % "|".join(MONTHS),
                              re.IGNORECASE)


# the masthead's decision date, with the publication date the second column can
# put beside it: "beslutade den 28 juni 2016. den 12 juli 2016" (PMFS 2016:4)
RE_DECIDED = re.compile(r"besluta[det]\w*\s+den\s+\d{1,2}\s+\w+\s+\d{4}"
                        r"(?:[\s.]*den\s+\d{1,2}\s+\w+\s+\d{4})?", re.I)


def repeal_date(around):
    """The day a repeal clause says its repeal takes effect, ISO, or None when
    the clause names no day. `around` is the clause and the text just past it.

    None is not "today": a repeal stated now commonly takes effect months
    later (CSNFS 2025:6 repealed CSNFS 2017:1 from 2026-01-01), so an undated
    repeal is resolved against the repealing document's own ikraftträdande
    where it is read, never against the day it was decided."""
    m = RE_REPEAL_DEN.search(around)
    if m:
        return _iso(m.group(1), m.group(2), m.group(3))
    m = RE_REPEAL_UTGANG.search(around)
    if not m:
        return None
    # the month word came out of a pattern built from MONTHS, so it is in it
    month = MONTHS[(m.group(1) or "december").lower()]
    year = int(m.group(2))
    return "%04d-%02d-%02d" % (year, month, calendar.monthrange(year, month)[1])


def _repeal_sentence(before):
    """The part of `before` -- up to 2,500 characters read backwards from a
    repeal verb -- that can date the repeal: its last sentence. An earlier date
    belongs to something else, such as the EU regulation of "den 15 maj 2014"
    cited in FFFS 2017:2.

    A masthead ends in no full stop, so its dates stand in the same sentence:
    "beslutade den 14 september 1994 Statens jordbruksverk föreskriver … att …
    skall upphöra att gälla" (SJVFS 1994:155, in force the 19th). The text is
    cut past them, unless the sentence states an entry into force, which is the
    date looked for (SCB-FS 2021:39 prints its masthead inside that one)."""
    sentence = RE_SENTENCE_START.split(before)[-1]
    return sentence if RE_IKRAFT.search(sentence) else RE_DECIDED.split(sentence)[-1]


def _reprinted(sentence, own):
    """Whether a transitional sentence states an entry into force that is not
    this document's own -- so the repeal it declares is somebody else's.

    An omtryck reprints the base regulation's whole transitional block, repeal
    clause and all. VALFS 2013:1 prints VALFS 2008:1's "träder i kraft den 1
    januari 2009, då Valmyndighetens föreskrifter (VALFS 2006:1) ska upphöra
    att gälla" above its own 2014 clause, and so claimed a repeal VALFS 2008:1
    had already made. Each such sentence dates itself, which is what separates
    the reprint from the document's own."""
    dates = {_iso(*m.groups()) for m in RE_IKRAFT.finditer(sentence)}
    return bool(own and dates) and own not in dates


def _repeal_targets(target, fs):
    """The regulations a repeal clause's object names, as uris. The object is
    read through `normalise`, since it is a string a designation is read out of
    -- a dash the extraction set as an en dash ("RA–FS 1991:1") is that
    designation, and matched nothing before it was folded."""
    target = normalise(target)
    uris = {_ref_uri(_own_series_typo(f, fs), y, n)
            for f, y, n in RE_FS_REF.findall(target)}
    uris |= {_ref_uri(_own_series_typo(f, fs), y, n)
             for f, n, y in RE_FS_REF_REVERSED.findall(target)}
    if fs:
        # a bare "(1993:21)" right after "föreskrifter" names the document's own
        # series (RE_BARE_OWN_REF), as it does in an ändring title -- or its
        # predecessor when the year predates the series (LIVSFS 2014:4 repeals
        # "föreskrifter (1993:21)": SLVFS, since LIVSFS began in 2002)
        named = {(m.group(2), m.group(3)): m.group(1)
                 for m in RE_NAMED_OWN_REF.finditer(target)}
        for y, n in RE_BARE_OWN_REF.findall(target):
            owners = _SERIES_BY_POSSESSIVE.get(named.get((y, n)) or "", {fs})
            # an ambiguous name, or one this document's own series answers,
            # keeps the document's own samling
            owner = fs if len(owners) != 1 else next(iter(owners))
            uris.add(regulation_uri(_series_for_year(owner, int(y)), y, str(int(n))))
        number_form = _FS_SERIES.get(fs, {}).get("number_form")
        assert number_form in NUMBER_FORMS, \
            "%s: series.json number_form %r is not one of %s" % (
                fs, number_form, sorted(f for f in NUMBER_FORMS if f))
        if number_form == "lopnummer/arsutgava":
            uris |= {regulation_uri(_series_for_year(fs, int(y)), y, str(int(n)))
                     for n, y in RE_BARE_OWN_REF_REVERSED.findall(target)}
        agency = REGISTRY.get(fs)
        if agency and agency.params.get("two_digit_repeals") and re.search(r"\b[89]\d:\d+\b", target):
            return {regulation_uri(fs, "19" + y2, str(int(n)))
                    for y2, n in re.findall(r"\b([89]\d):(\d+)\b", target)}
    return uris


def extract_metadata(text, declaration, parser, fs=None, repaired=None, identifier=None):
    """Best-effort masthead facts from the regulation's plain text. ``text`` is
    the whole document (ikraftträdande sits at the end, the rest up front);
    ``declaration`` is what the document says it *is*, per
    :func:`role_declaration`, which decides which of its ikraftträdande
    sentences is its own.

    ``repaired`` is the same declaration read out of :func:`clean_masthead`,
    and only the repeal noun form is read from it as well. A two-column masthead
    drops the second column inside the first one's sentence, which can split a
    designation in half: FFFS 2017:19 declares "upphävande av Finansinspektionens
    föreskrifter (FFFS den 17 november 2017 2011:37)", naming no regulation at
    all. The cleaned copy is not used for anything else, because the same
    cleaning can mangle a masthead whose running furniture is table debris
    (LVFS 2011:16), and the raw declaration still states the amendment."""
    target_year = None
    if identifier:
        m = re.search(r"\b((?:19|20)\d{2}):\d+\b", identifier)
        if m:
            target_year = int(m.group(1))
    if target_year is None and declaration:
        m = re.search(r"\b((?:19|20)\d{2}):\d+\b", declaration)
        if m:
            target_year = int(m.group(1))

    meta = {
        "beslutsdatum": _first_date(RE_BESLUTAD, text, target_year),
        "utkomFranTryck": _first_date(RE_UTKOM, text, target_year),
        "ikrafttradandedatum": ikrafttradande_date(text, declaration),
        "bemyndigande": [], "genomfor": [], "upphaver": [], "andrar": [],
    }
    # bemyndigande: the SFS paragrafer named in the "med stöd av …" clause
    stod = stodav_clause(text)
    if stod:
        meta["bemyndigande"] = _dedupe_bemyndigande(
            {r.uri for r in parser.parse_text(stod, context={})
             if r.predicate.endswith("references")})
    # genomför: the directive each "Jfr … direktiv …" footnote points to (its
    # first directive ref; later ones in the clause are amended, not implemented)
    genomfor = set()
    for jfr in RE_JFR.findall(text):
        dirs = [r for r in parser.parse_text(jfr, context={})
                if RE_DIREKTIV_CELEX.search(r.uri)]
        if dirs:
            genomfor.add(min(dirs, key=lambda r: r.start).uri)
    meta["genomfor"] = sorted(genomfor)
    # upphäver: regulations an "ersätter/upphäver(s) …" PDF clause or an
    # "upphävande av …" title replaces. The declaration includes the harvest title.
    # every clause, since the first "upphävs" in a document is often a bare
    # provision repeal ("5 § upphävs") that names no regulation at all -- or a
    # "beslutar att … ska upphöra att gälla" decision names. The decision's
    # object stops at "om ändring i": repealing an ändringsförfattning
    # ("(KVFS 2007:6) om ändring i … (KVFS 2006:26) ska upphöra att gälla",
    # KVFS 2008:16) leaves the base regulation in force.
    # _fs_key, not lower(): 'ÅFS' must mint aafs/…, never a dangling åfs/…
    # A förteckning över gällande föreskrifter (LIVSFS 2007:1) restates every
    # regulation's "Upphäver …" entry; the document itself repeals nothing.
    listed = RE_ENUMERATOR.sub(" − ", text)
    # Each clause is kept with the text it was read out of, because the date
    # the repeal takes effect stands beside the target and not inside it: the
    # object of "beslutar att … (KKVFS 2015:2) … ska upphöra att gälla den 1
    # mars 2021" ends before the date, and the object of an ikraftträdande
    # sentence is cut off its own "träder i kraft den 28 februari 2003".
    clauses = []
    if not RE_FORTECKNING.search(text[:1500]):
        # A förteckning över gällande föreskrifter restates every regulation's
        # "Upphäver …" entry, so its own text repeals nothing. Only the repeal
        # step is skipped: returning from the whole function here cost every
        # document whose cover page tripped this pattern its amendment
        # relations and its dates too (AFS 2023:1-15).
        clauses += [(_repeal_object(obj), around)
                    for obj, around in ersatter_clauses(listed)]
        # the forms whose target stands before the verb, each read out of one
        # ikraftträdande or decision sentence -- and only where that sentence
        # is the document's own (:func:`_reprinted`)
        for rx in (RE_UPPHORA, RE_SKALL_UPPHORA, RE_UPPHOR_BEFORE, RE_UPPHAVS_BEFORE):
            for m in rx.finditer(text):
                # the whole sentence the clause stands in, not the captured
                # object alone: RE_UPPHAVS_BEFORE captures only what stands
                # between "då" and "upphävs", while the entry into force that
                # dates the sentence stands before the "då" ("… träder i kraft
                # den 1 juli 2006 då Kammarkollegiets föreskrifter (KAMFS
                # 1998:1) … upphävs", KAMFS 2006:1). Read the object alone, the
                # guard saw no date in that form and could never fire for it.
                if _reprinted(RE_SENTENCE_START.split(text[:m.end()])[-1],
                              meta["ikrafttradandedatum"]):
                    continue
                clauses.append((_repeal_object(m.group(1), tail=True),
                                _repeal_sentence(m.group(1)) + " "
                                + text[m.end():m.end() + REPEAL_DATE_WINDOW]))
        # and the enumerated list forms, whose object is the list itself. The
        # date is read from the whole match: a list announces one date for
        # every item it holds, and announces it before the colon ("Följande
        # allmänna råd upphör att gälla den 15 september 2008.")
        for rx in (RE_UPPHOR_LIST, RE_UPPHAVS_LIST):
            clauses += [(_repeal_object(m.group(1), whole=True),
                         m.group(0) + " " + listed[m.end():m.end() + REPEAL_DATE_WINDOW])
                        for m in rx.finditer(listed)]
    # the noun form in the declaration (masthead + harvest title), cut the same
    # way: "upphävande av X (HSLF-FS 2019:43) om ändring i Y (HSLF-FS 2019:32)"
    # repeals the amendment X, and Y stays in force
    clauses += [(cut_at_andring(m.group(1)),
                 m.group(0) + " " + decl[m.end():m.end() + REPEAL_DATE_WINDOW])
                for decl in ([declaration, repaired] if repaired else [declaration])
                for m in RE_UPPHAVANDE.finditer(decl)]
    upphaver = {}
    for target, around in clauses:
        datum = repeal_date(around)
        uris = _repeal_targets(target, fs)
        if not uris and re.search(r"\banges\s+i\s+bilaga", target, re.I) and fs:
            bilaga = re.split(r"\bBilaga\s+till\b", text, flags=re.I)
            if len(bilaga) > 1:
                uris = _repeal_targets(bilaga[-1], fs)
        for uri in uris:
            if upphaver.get(uri) is None:
                upphaver[uri] = datum
    meta["upphaver"] = [[uri, upphaver[uri]] for uri in sorted(upphaver)]
    # andrar, from the amending enacting formula in the masthead ("föreskriver
    # … i fråga om verkets föreskrifter och allmänna råd (SJVFS 2010:45) om …",
    # SJVFS 2011:24, an omtryck whose title restates the base's); a title
    # declaring "om ändring i …" wins over it in parse_record
    formula = RE_AMENDING_FORMULA.search(declaration)
    if formula and not RE_KONSOLIDERAD_MASTHEAD.search(declaration):
        named = declaration[formula.end():formula.end() + 300]
        meta["andrar"] = [_ref_uri(f, y, n) for f, y, n in RE_FS_REF.findall(named)[:1]]
        if not meta["andrar"] and fs:
            meta["andrar"] = [regulation_uri(_series_for_year(fs, int(y)), y, str(int(n)))
                              for y, n in RE_BARE_OWN_REF.findall(named)[:1]]
    return meta


# --------------------------------------------------------------------------
# record -> Regulation -> artifact
# --------------------------------------------------------------------------

def _definition_marks(blocks):
    """id(Block) -> the terms that block defines (``lib.begrepp``), computed
    over the flat run because that is where the paragraf grouping is still
    visible as block order: a ``paragraf`` block (its own text is the first
    stycke) plus the ``stycke``/``lista``/``tabell`` blocks that follow it up
    to the next structural block, mirroring :func:`structure.nest`'s sink. The
    mode is per paragraf; a lista or tabell right after a stycke that yielded
    terms is suppressed, mirroring the SFS stop-on-first-hit recursion. A
    ``lista`` maps its ``punkt`` children; a ``tabell`` maps to one term list
    per row (only the first cell can name a term)."""
    marks = {}
    groups, current = [], None
    for b in blocks:
        if b.kind == "paragraf":
            current = [b]
            groups.append(current)
        elif b.kind in ("kapitel", "rubrik", "ingress"):
            current = None
        elif current is not None and b.kind in ("stycke", "lista", "tabell"):
            current.append(b)
    for blocks_in in groups:
        para_text = RE_LEAD_PARA.sub("", blocks_in[0].text, count=1).lstrip()
        texts = [para_text] + [b.text for b in blocks_in[1:]
                               if b.kind == "stycke"]
        mode = BEGREPP_RULES.paragraf_mode(texts)
        if not mode:
            continue
        prev_terms = []
        for b in blocks_in:
            if b.kind in ("paragraf", "stycke"):
                text = para_text if b is blocks_in[0] else b.text
                prev_terms = BEGREPP_RULES.defined_terms(text, mode, "stycke")
                if prev_terms:
                    marks[id(b)] = prev_terms
            elif b.kind == "lista":
                if not prev_terms:
                    for p in b.children:
                        terms = BEGREPP_RULES.defined_terms(p.text, mode,
                                                            "listelement")
                        if terms:
                            marks[id(p)] = terms
                prev_terms = []
            elif b.kind == "tabell":
                if not prev_terms:
                    marks[id(b)] = [
                        BEGREPP_RULES.defined_terms(row[0], mode, "tabellrad")
                        if row else [] for row in b.rows or []]
                prev_terms = []
    return marks


def _node(block, parser, marks):
    """One :class:`Block` -> its artifact node dict, its text scanned for SFS/EU
    citations and spliced into inline runs. A ``tabell`` carries cells instead of
    text; a container (``lista``, ``allmanna_rad``) carries its children.
    `marks` (:func:`_definition_marks`) names the terms a block defines; each
    becomes a ``dcterms:subject`` run over its own span (``kind="term"``),
    yielding to any citation it overlaps."""
    def scan(text, terms=()):
        refs = parser.parse_text(text, context={})
        for term in terms:
            if (idx := text.find(term)) >= 0:
                span = Ref(idx, idx + len(term), term, "dcterms:subject",
                           begrepp_uri(term), kind="term")
                refs += yield_overlaps([span], refs)
        return interleave(text, refs)

    if block.kind == "tabell":
        # `th` sits on the header *row*, the way a förarbete lydelse table
        # carries it, so the shared row renderer needs no table-level state
        row_terms = marks.get(id(block), [])
        rows = [dict({"type": "rad",
                      "cells": [scan(c, row_terms[i] if j == 0 and
                                     i < len(row_terms) else ())
                                for j, c in enumerate(row)]},
                     **({"th": True} if i == 0 and block.th else {}))
                for i, row in enumerate(block.rows or [])]
        return {"type": "tabell", "page": block.page, "children": rows}
    node = {"type": block.kind, "page": block.page}
    if block.children:
        node["children"] = [_node(c, parser, marks) for c in block.children]
    # a råd carries both: its children and its own printed heading. The heading
    # goes under `text` like any other node's words, not a key of its own --
    # `lib.text` collects `text`, and the whole document's plain text is what
    # feeds the search index; and the heading names a provision ("Allmänna råd
    # till 2 kap. 1 § häkteslagen (2010:611)"), so it is scanned for citations.
    if block.kind == "allmanna_rad" or not block.children:
        node["text"] = scan(block.text, marks.get(id(block), ()))
    if block.num:
        node["num"] = block.num
    if block.level:
        node["level"] = block.level
    return node


def _structure(blocks, parser):
    """A :class:`Block` run -> the nested ``structure`` list."""
    marks = _definition_marks(blocks)
    return nest([_node(b, parser, marks) for b in blocks])


def _full_text(blocks):
    """Every block's printed text in document order, containers walked and table
    cells included -- the metadata scan reads dates and the bemyndigande clause
    off this, and an ikraftträdande sentence must not go missing because the page
    set it inside an allmänt råd or a table cell."""
    out = []
    for b in blocks:
        out.append(b.text)
        out += [c for row in b.rows or [] for c in row]
        out.append(_full_text(b.children))
    return "\n".join(t for t in out if t)


# The title a föreskrift prints in its masthead: '<Agency>s föreskrifter om …;
# beslutade den …' (or 'Föreskrifter om ändring i …'). It is read in three
# explicit steps rather than by one regex over the whole masthead, because the
# masthead is the part of the page text extraction mangles worst -- it is set in
# two columns, so the "Utkom från trycket / den 4 februari 2022" block lands
# *inside* the title sentence, between its semicolon and the "beslutade" clause.
#
# The type word is what anchors the read. Everything before it back to the last
# the standing masthead text (the ISSN, the publisher line, the samling's name,
# the FS number, a date) is the issuing agency's possessive; everything after it up
# to the semicolon or the beslutade/utfärdad clause is the subject.
# "förordning" is in the list without its definite forms: Arbetsgivarverket
# prints government ordinances in its own samling and every one of them opens
# "Förordning om …" (7 of the 9 AgVFS documents published no title at all),
# while "förordningen (2010:1879)" in a bemyndigande names an act this
# document is not.
RE_TITLE_TYPE = re.compile(
    r"\b(?:föreskrifter|föreskrift|allmänna\s+råd|allmänt\s+råd|kungörelse"
    r"|tillkännagivande|förordning)\b", re.IGNORECASE)
# What the masthead prints on every föreskrift, whatever it says: the
# samling's name, the ISSN, the utgivare, "Utkom från trycket", the FS number,
# the dates. Only the title varies, so everything here is removed to leave it.
# It is *removed* rather than treated as a boundary,
# because the masthead's second column lands in the middle of the title
# sentence, not beside it: "Skolverkets föreskrifter Utkom från trycket den 21
# mars 2012 om betygskatalog för vuxenutbildning" is one block of extracted
# text. Cutting at that text would keep "Skolverkets föreskrifter" and lose
# the subject; deleting it rejoins the sentence that was printed.
RE_MASTHEAD_BOILERPLATE = re.compile(
    # the samling's own name, possessive included: dropping only the head word
    # leaves it orphaned in front of the title ("Statens skolverks" +
    # "Skolverkets föreskrifter om …")
    r"(?:(?-i:[A-ZÅÄÖ])[\wåäöÅÄÖ-]*(?:\s+[\wåäöÅÄÖ-]+){0,3}\s+)?författningssamling\w*"
    r"|ISSN\s*[\d\s-]{4,}[0-9Xx]\b|(?:Ansvarig\s+)?Utgivare:\s*(?:[^,\n]{1,60},|[A-ZÅÄÖ][a-zåäö]+\s+[A-ZÅÄÖ][a-zåäö]+)?|\d?\s*Utkom\s+från\s+trycket"
    # the agency's own contact block, which several samlingar print in the
    # masthead's second column ("Box 7821, 103 97 Stockholm, Sverige, www.fi.se")
    r"|\bwww\.[\w.-]+|\bBox\s+\d+|\b\d{3}\s?\d{2}\s+[A-ZÅÄÖ][a-zåäö]+,?"
    # Finansinspektionen's subscription line, "Prenumerera även/också per
    # e-post på www.fi.se." -- the www token above removes only its address,
    # leaving "Prenumerera … på" glued to the front of the title (FFFS 2001:8)
    r"|\bPrenumerera\b[^.\n]*?\bp[åa]\b"
    r"|\bTfn\b[\s\d-]*|\bSverige,"
    r"|Publicerings?datum|Publicerade?(?:\s+den)?|\b[A-ZÅÄÖ]+(?:-| )?FS\b|\b\d{4}:\d+\b"
    r"|\bxx\b|\d{2}xx\b|\b[A-ZÅÄÖ]+\s+[xX]{2,}:[xX]{2,}\b|\b[xX]{4}:[xX]{2}\b"
    # the second column's ISO date ("Utkom från trycket 1998-01-26", the old
    # Livsmedelsverket masthead), which lands mid-title like the "den …" form
    r"|\b\d{4}-\d{2}-\d{2}\b"
    # Jordbruksverket's register code ("Saknr K 72:1") and its "Omtryck" stamp,
    # printed beside the title and landing mid-sentence like the dates
    r"|\bSaknr\s+[A-ZÅÄÖ]\s*\d+(?::\d+)?|\bOmtryck\b"
    r"|\bSFH\b(?:\s+\d+(?:\.\d+)+)?"
    # Polisen's margin reference code ("FAP 206-2", "FAP 000-0"), printed on
    # page 1 only so `running_furniture` (which needs a run across pages) never
    # sees it, spliced into the middle of 17 RPSFS titles -- and inside a word
    # in four ("Dokumentation av stråldo- FAP 206-2 ser"), which rejoins once
    # the code is gone. Keyed on the literal "FAP" and the code's own nnn-n
    # shape, so a real "EN 1090-1" in a title is untouched.
    r"|\bFAP\s+\d{3}-\d\b"
    # Patent- och registreringsverkets internal margin codes ("P:94", "V:11",
    # "M:10", "B:17", "O:1", "T:01"), printed on page 1 only beside the title
    r"|\b(?-i:[A-Z]{1,2}:\d{1,3})\b"
    r"|\bden\s+(?:xx\s+)*(?:19|20)\d{2}\b"
    r"|\b(?:den\s+)?\d{1,2}\s+(?:%s)(?:\s+\d{4})?|\bnr\s+\d+"
    % "|".join(MONTHS), re.IGNORECASE)
# a word the removal left doubled ("Kriminalvårdens
# [författningssamling] Kriminalvårdens föreskrifter …")
RE_TITLE_DOUBLED = re.compile(r"\b(\w{3,})(\s+\1)+\b", re.IGNORECASE)
# a parenthesis emptied by the removal above: an ändringsförfattning's title
# names the regulation it amends by number ("Läkemedelsverkets föreskrifter
# (LVFS 1997:13) om …"), which is the one place the designation belongs in a
# title, so those spans are held back from the removal and restored after
RE_TITLE_PARENS = re.compile(r"\([^()]{0,80}\)")
# the second column's own headers, which land wherever the first column's line
# broke -- including inside a parenthesis -- and the Omtryck stamp, which the
# same column drops in there too ("(UFS Omtryck 2020:1)", UFS 2023:1, whose
# designation then named no regulation and lost the document its ändrar target)
RE_MASTHEAD_COLUMN = re.compile(
    r"Utkom\s+från\s+trycket|Publicerings?datum|Publicerade?(?:\s+den)?|\bOmtryck\b"
    r"|\bden\s+(?:xx\s+)*(?:19|20)\d{2}\b"
    r"|\b(?:den\s+)?\d{1,2}\s+(?:%s)(?:\s+\d{4})?" % "|".join(MONTHS),
    re.IGNORECASE)
# where the title stops: its own semicolon, or the clause that follows it --
# the decision line, or the preamble verb where the layout drops the semicolon
# ("… om insamling av uppgifter för statistikändamål1 Upphandlingsmyndigheten
# föreskriver2 med stöd av …", UFS 2023:1, which published no title at all).
# The preamble's own subject goes with its verb, so the stop takes the
# capitalised word standing before it -- and the verb carries the footnote
# marker the page sets on it.
# That word is read case-sensitively, inside a pattern that is otherwise
# case-insensitive: the page prints "Utfärdad" and "Beslutade" with the
# capital, and dropping the whole flag to fix the class changed 27 of 1,200
# sampled titles and lost three of them altogether. Folded to any letter, the
# class ate a lower-case word that belonged to the title ("… anskaffning av
# utrustning i gymnasieskolan", SKOLFS 1992:1) -- 3 of the same 1,200.
RE_TITLE_END = re.compile(r";|\b(?:beslutad|beslutade|beslutat)(?!\s+av\b)\b|\butfärdad\w*\b"
                          r"|(?-i:\s[A-ZÅÄÖ][\wåäöÅÄÖ-]+)?\s*\b(?:föreskriver\d{0,2}|meddelar)\b"
                          r"|\bÄndring\s+införd\b",
                          re.IGNORECASE)
# the footnote marker the masthead sets on the title's last word, which the
# extraction glues to it ("… för statistikändamål1", UFS 2023:1)
RE_TITLE_FOOTNOTE = re.compile(r"(?<=[^\W\d_])\d{1,2}$")
# a footnote marker landing after a type word and before "och" / "om" ("föreskrifter 1 och allmänna råd")
RE_TITLE_STRAY_FOOTNOTE = re.compile(
    r"\b(föreskrifter|föreskrift|allmänna\s+råd|allmänt\s+råd)\s+\d{1,2}\s+(?=och\b|om\b)",
    re.IGNORECASE)
# Where a masthead title ends when the page prints no stop at all. 63 documents
# carry a whole title and neither a semicolon nor a decision clause -- every
# Arbetarskyddsstyrelsens kungörelse, and Swedac's konsoliderade texter, whose
# masthead runs "… om EEG-märkning av flaskor som tjänar som mätbehållare
# (STAFS 2011:7). Ändring införd t.o.m. …". Requiring the stop published none
# of them. A sentence end is the weaker boundary, used only where the stop is
# missing, so a title that prints its own stop still ends there.
RE_TITLE_SENTENCE_END = re.compile(r"\.\s")
# A type word and a preposition are the whole title where the masthead's copy
# was cut short before the subject ("Strålsäkerhetsmyndighetens föreskrifter
# om", SSMFS 2012:2, whose subject the page sets on the lines below and
# repeats, so `running_furniture` takes them for a running header).
RE_TITLE_DANGLING = re.compile(
    RE_TITLE_TYPE.pattern + r"\s+(?:om|i|av|och|för|med|till|samt|enligt|på)$",
    re.IGNORECASE)


def _states_a_subject(title):
    """Whether `title` says what the document is about.

    A title that ends in a type word and a preposition, with nothing before
    them but the agency, is the masthead read down to its first line and no
    further -- there is no subject in it. A title merely *truncated* at the
    same shape keeps what was read ("Domstolsverkets föreskrifter om
    upphävande av vissa föreskrifter i", DVFS 1991:4): its own type word
    stands earlier, and the words between still say what it is about."""
    dangling = RE_TITLE_DANGLING.search(title)
    return not dangling or bool(RE_TITLE_TYPE.search(title[:dangling.start()]))
# link chrome a harvest title trails off into ('(pdf, 63 kB)', 'Pdf, 278.1 kB,
# öppnas i nytt fönster.', a bare '.pdf') -- from the pdf token to the end.
# The listing's own separator counts as the lead-in: Kronofogden writes
# "<title> KFMFS 2007:1 | pdf | 142 kB", and with only "," and "(" admitted
# the cut left a bare pipe standing at the end of seven titles. A file size
# is the same chrome where the row prints no file type at all ("115 kb
# 2025-12-01", KBVFS 2025:1).
RE_TITLE_CHROME = re.compile(
    r"\s*[,(|/]*\s*(?:pdf|\.pdf|\d+(?:[.,]\d+)?\s*[kKmM][bB]\b).*$",
    re.IGNORECASE | re.DOTALL)
# What a listing row runs the title into: the printed sentence's own
# semicolon, or the decision clause where the row prints one. The clause is
# recognised by its date, so "beslutade av Alkoholinspektionen" -- which is
# part of FHIFS 2010:2's title -- is not read as one.
RE_ROW_TITLE_END = re.compile(r";|\b(?:beslutad|beslutat)\w*\s+den\s+\d",
                              re.IGNORECASE)
# words that make a harvest "title" a role label, not a title
RE_TITLE_BOILERPLATE = re.compile(
    r"\b(?:grundförfattning|ändringsförfattning|konsoliderad(?:\s+version)?|"
    r"öppnas|nytt\s+fönster|omtryck(?:t|et)?)\b"
    r"|\bÄndr\.(?:\s*(?:bilaga|författningsrubrik(?:\s+och\s+ingress)?|ingress|rubrik))?\b"
    r"|\b(?-i:[A-Z]{1,2}:\d{1,3})\b", re.IGNORECASE)
# a version label a listing appends to the title ("… (ursprunglig version)")
RE_VERSION_LABEL = re.compile(
    r"\s*\((?:ursprunglig|konsoliderad|senaste)\s+version\)\s*$", re.IGNORECASE)
RE_UTKOM_FRAN_TRYCKET = re.compile(
    r"\s*\b(?:utkom|inkom|utkommit)\s+fr[åa]n\s*(?:trycket|mycket)\b"
    r"(?:\s+(?:den\s+)?\d{1,2}\s+[a-zåäö]+(?:\s+\d{4})?)?\s*", re.IGNORECASE)
RE_TRAILING_FOOTNOTE = re.compile(
    r"(?<=\b(?:19|20)\d{2})\s+\d+$|(?<=\b(?:19|20)\d{2})\d{1}$|(?<=[a-zåäö]{3})\d{1,2}$")


# A word the printed page broke across lines, rejoined by the extraction with
# the hyphen still in it ("före- skrifter", "stråldo- ser"). Swedish also hangs
# a hyphen on the first half of a coordinated compound ("Tandvårds- och
# läkemedelsförmånsverkets"), where the hyphen is the author's and stays -- the
# word after one of those is a conjunction. The body text is rejoined line by
# line (`pdftext.dehyphenate`); a title read off the masthead was not, so six
# scopes published titles with a word broken in half, and the broken word hid
# the designation beside it: KKVFS 2020:3's "före- skrifter (2020:2)" matched
# no amendment target.
#: a running header is a line, not a sentence
FURNITURE_MAX = 60


def join_wrapped(text):
    """`text` with the line-break hyphens closed, the masthead's counterpart of
    the body's line-by-line rejoining."""
    if not text:
        return ""
    return RE_LIGATURE_SPLIT.sub(r"\1\2", RE_WRAP_HYPHEN.sub(r"\1\2", text))


def running_furniture(blocks):
    """The short texts this document prints on more than one page: its own
    running headers, page footers and margin codes.

    Furniture in a masthead is what makes a title unreadable, and each agency
    prints its own -- Patent- och registreringsverkets "V:11", Polisens "FAP
    206-2", Sjöfartsverkets "SFH" stamp. Listing them agency by agency
    (`RE_MASTHEAD_BOILERPLATE`) only ever catches the ones already met. What
    repeats across the document's pages is furniture by construction, whichever
    agency set it, and the document says so itself.

    A run that names what the document *is* is never furniture: several
    layouts repeat the title as the running header, and removing it would take
    the title with it. A run that is part of a title sentence -- a subject
    fragment that the page repeats as a running header -- is protected too:
    SSMFS repeats "bäringskikare, pejlkompasser och riktmedel" on every page,
    which is the title's own subject split across blocks. Longest first, so
    removing a short run cannot break a longer one apart."""
    title_sentences = set()
    for b in blocks:
        run = " ".join((b.text or "").split())
        if RE_TITLE_TYPE.search(run) and b.page == 1:
            title_sentences.add(run)
    pages = {}
    for b in blocks:
        run = " ".join((b.text or "").split())
        if run and len(run) <= FURNITURE_MAX and b.page is not None \
                and not RE_TITLE_TYPE.search(run):
            pages.setdefault(run, set()).add(b.page)

    def _is_title_fragment(run):
        if len(run) < 15 or not re.search(r"[a-zåäö]{3,}", run):
            return False
        if RE_DESIGNATION.search(run):
            return False
        return any(run in ts for ts in title_sentences)

    return sorted((run for run, seen in pages.items()
                    if len(seen) > 1 and not _is_title_fragment(run)),
                  key=len, reverse=True)


def _strip_own_designation(title, identifier):
    """`title` without the leading designation naming the document itself.

    Matched as a designation rather than as the identifier's literal text: an
    agency prints its own number its own way, and Kulturrådet's leading zero
    ("KRFS 2022:01" against our "KRFS 2022:1") left the designation glued to
    the front of every title it set that way."""
    own = RE_DESIGNATION.search(identifier)
    if own:
        own_series = series_slug(own.group(1))
        number = (own.group(2), int(own.group(3)))

        def names_itself(m):
            return series_slug(m.group(1)) == own_series and (m.group(2), int(m.group(3))) == number

        # at the start of the title, an agency can misprint its own series prefix
        # ("HSLS-FS 2017:25" against HSLF-FS 2017:25) -- the matching year and
        # löpnummer confirm it is the document's own prefix
        printed = RE_DESIGNATION.match(title)
        if printed and (printed.group(2), int(printed.group(3))) == number:
            title = title[printed.end():].strip(" -–—:").strip()
        bare_num = re.match(r"^(\d{4}):(\d+)\b", title)
        if bare_num and (bare_num.group(1), int(bare_num.group(2))) == number:
            title = title[bare_num.end():].strip(" -–—:").strip()
        # and the parenthesis at the end in which the listing files the
        # document under its role ("… (HSLF-FS 2021:64 GRUNDFÖRFATTNING)",
        # MFoF). The role is not part of the title, and the number beside it
        # is the document's own. A parenthesis naming *another* document
        # stays, designation and all -- an ändringsförfattning's title names
        # the regulation it amends -- and so does one that carries only the
        # document's own number, which is how a föreskrift is cited.
        opened = title.rfind("(")
        tail = title[opened:] if opened > 0 else ""
        if (RE_TITLE_BOILERPLATE.search(tail)
                and any(names_itself(m) for m in RE_DESIGNATION.finditer(tail))):
            title = title[:opened].strip(" -–—:").strip()
        # and a bare one the listing files after the title instead of before
        # it ("… av Kronofogdemyndighetens fältpersonal KFMFS 2007:1"). Bare,
        # not parenthesised: "(KFMFS 2007:1)" at the end is how a föreskrift
        # is cited and belongs to the title, which is why the rule above asks
        # for a role word before it removes such a parenthesis.
        trailing = title.rstrip(" -–—:|.,")
        last = None
        for m in RE_DESIGNATION.finditer(trailing):
            last = m
        if (last and last.end() == len(trailing) and names_itself(last)
                and trailing[last.start() - 1:last.start()] != "("):
            title = trailing[:last.start()].strip(" -–—:|,")
        # and an own designation embedded bare in the title ("Riksarkivets RA-FS 1997:4 föreskrifter")
        for m in list(RE_DESIGNATION.finditer(title)):
            if not names_itself(m):
                continue
            before = title[:m.start()]
            if before.count("(") > before.count(")"):
                continue
            if re.search(r"\b(?:ändring\s+(?:i|av)|upphävande\s+av)\s*$", before, re.I):
                if not RE_TITLE_TYPE.search(title[m.end():]):
                    continue
            title = (before.rstrip() + " " + title[m.end():].lstrip()).strip(" -–—:|.,")
            break
        return title
    return re.sub(r"^%s\s*[-–—:]*\s*" % re.escape(identifier), "", title).strip()


def clean_title(raw, identifier):
    """A harvest title stripped of link chrome and its own-designation prefix,
    or None when nothing title-like remains ('.pdf', 'KKVFS 2025:1',
    'Grundförfattning (MDFFS 2019:1)') -- many harvests hand us the PDF link's
    text, which is file chrome rather than a title (F7). None sends the
    caller to the PDF's own rubric (title_from_body)."""
    if not raw:
        return None
    t = join_wrapped(normalise(RE_TITLE_CHROME.sub("", raw))).strip()
    t = RE_UTKOM_FRAN_TRYCKET.sub(" ", t).strip()
    # a version label the listing appends to the title text, not part of it:
    # Strålsäkerhetsmyndigheten's rows read "… som innehåller tritium
    # (ursprunglig version)" / "(konsoliderad version)"
    t = RE_VERSION_LABEL.sub("", t).strip()
    # the listing's other columns, where the row runs them into the title cell
    # ("… uppdragsverksamhet Beslutade den 24 november 2025. Träder i kraft
    # den 1 januari 2026.", KBVFS 2025:1): a title ends where the decision
    # clause begins, in a listing row as in the printed masthead.
    end = RE_ROW_TITLE_END.search(t)
    if end and end.start() >= TITLE_MIN:
        t = t[:end.start()].strip()
    if identifier:
        t = _strip_own_designation(t, identifier)
    t = RE_TRAILING_FOOTNOTE.sub("", t).strip()
    if re.search(r"\b\d{4}:[xX]{1,2}\b|\b[xX]{4,}:|\b([a-zåäö]{3,})\s+\1\b", t, re.I):
        return None
    if re.match(r"^doc\s+[a-zåäö]+/\d+:\d+$", t, re.I):
        return None
    # what remains once designations, numbers and role words go: a title has
    # prose left, chrome does not
    probe = re.sub(r"[\d\s:/().,–—-]+", "",
                   RE_TITLE_BOILERPLATE.sub("", RE_FS_REF.sub("", t)))
    if len(probe) < 8:
        return None
    return t


TITLE_MAX = 320      # a subject longer than this is extraction running on
#: the earliest offset in a harvest title where the decision clause may cut it
#: -- a floor on the cut in :func:`clean_title`, not a test of what a title is.
#: A row whose clause stands earlier than this prints no title before it, and
#: the cut would leave nothing. No stored harvest title trips the floor: of
#: 12,473, the 685 that print a clause all print it past character 20.
TITLE_MIN = 20
# lower-case words that join an agency's name ("Myndigheten *för* civilt
# försvars", "Post- *och* telestyrelsens")
_NAME_JOINERS = {"för", "och", "av", "i", "med", "samt", "vid", "om"}


# the 1996-2001 Livsmedelsverket scans carry an OCR layer that splits the
# designation at random: 240 "SLV FS", 96 "SL V FS", 73 "SL VFS", 16 "S LV FS"
# across the 244 documents -- one spelling before any pattern reads it
# Livsmedelsverket prints its register code beside the title -- "(H 34)",
# "(H 32:9)", "(J 77)" -- and two-column extraction drops it into the title
# sentence or inside a reference's parenthesis ("(SLV FS (H 34) 1993:34)")
RE_SLV_REGISTER_CODE = re.compile(r"\(\s*[HJ]\s?[0-9Il][0-9Il ]*(?:\s*:\s*[0-9Il ]+)?\s*\)")
RE_OCR_SLVFS = re.compile(r"\bS\s?L\s?[VY]\s?F\s?S\b")
# … and its numbers: "SLVFS I 995 :3 I" for SLVFS 1995:31 (60 of 1,187 on the
# first two pages), and "ändring" as "Undring"/"lindring" before "i kungörelsen"
RE_OCR_SLVFS_NUMBER = re.compile(r"SLVFS\s*([0-9Il](?: ?[0-9Il]){2,4})\s*:\s*([0-9Il](?: ?[0-9Il]){0,2})(?=\D|$)")
RE_OCR_ANDRING = re.compile(r"(?<![\wåäö])(?:lindring|~indring|[UÄÅA]ndring)(?=\s+(?:i|av)\b)")
# the two columns interleaved mid-phrase: "föreskrifter i om ändring verkets
# föreskrifter (SLVFS 1999:6)" for "föreskrifter om ändring i verkets …"
RE_OCR_I_OM_ANDRING = re.compile(r"\bi\s+om\s+(?:ändring|lindring|~indring|[UÄÅA]ndring)\b")


def _strip_boilerplate(masthead):
    """The masthead with its standing text deleted and the sentence rejoined,
    parenthesised references left intact."""
    masthead = RE_SLV_REGISTER_CODE.sub(" ", masthead)
    # a held parenthesis keeps its FS number but not the column header the
    # second column dropped into it ("(LVFS Utkom från trycket 2006:16)")
    held = [" ".join(RE_MASTHEAD_COLUMN.sub(" ", p).split())
            for p in RE_TITLE_PARENS.findall(masthead)]
    masked = RE_TITLE_PARENS.sub("\x00", masthead)
    cleaned = RE_TITLE_DOUBLED.sub(
        r"\1", " ".join(RE_MASTHEAD_BOILERPLATE.sub(" ", masked).split()))
    for paren in held:
        cleaned = cleaned.replace("\x00", paren, 1)
    return " ".join(cleaned.split())


def _agency_possessive(before):
    """The issuing agency's possessive immediately preceding the type word, as a
    start offset into `before` (its length when there is none -- 'Föreskrifter om
    ändring i …' names no agency).

    Walked backwards over tokens rather than matched, because the token that
    ends the name is the only reliable landmark: it is the possessive '-s'
    ('Säkerhetspolisens', 'Myndigheten för civilt försvars'). From there the name
    runs back through its lower-case joiners to the capitalised word that begins
    it. Two adjacent capitalised words are a boundary, not a name -- that is what
    keeps the utgivare off the front of the title, the masthead's two columns
    having landed 'Utgivare: Gunilla Hedwall' directly before
    'Säkerhetspolisens föreskrifter om säkerhetsskydd'."""
    tokens = list(re.finditer(r"\S+", before))
    if not tokens or not tokens[-1].group().endswith(("s", "s:")):
        return len(before)
    start = len(tokens) - 1
    while start > 0:
        prev, cur = tokens[start - 1].group(), tokens[start].group()
        if not prev[:1].isalpha() or prev.endswith((":", ".", ",")):
            break                       # standing masthead text, not a name
        if prev.lower() in _NAME_JOINERS or prev[:1].islower():
            start -= 1
            continue
        # a capitalised word: part of the name only where the word it precedes
        # is not itself capitalised ("Statens jordbruksverks", not
        # "Hedwall Säkerhetspolisens")
        if cur[:1].isupper():
            break
        start -= 1
        break
    # a name begins with a capitalised word; a walk that ran back over lower-
    # case words to a boundary without reaching one took the utgivare's role
    # for the name ("Johan Sahl, tillförordnad chefsjurist Konkurrensverkets"
    # in KKVFS 2025:1) -- only the possessive itself is the agency then
    if not tokens[start].group()[:1].isupper():
        return tokens[-1].start()
    return tokens[start].start()


# The shortest repeated head worth believing in: below this, a title that
# genuinely opens the way it continues ("Föreskrifter om föreskrifter…") would
# be truncated. Every real case runs to 40+ characters.
UNDOUBLE_MIN = 20
#: how much of the masthead can stand between the two printings.
#: RE_MASTHEAD_BOILERPLATE now consumes the person name after "Utgivare:", but
#: other standing text can land between the two copies.
UNDOUBLE_GAP = 40


def undouble(title):
    """A title printed twice, reduced to the copy that is whole.

    Five föreskrifter carry their masthead title twice, for two reasons, and
    both land here as the same shape: a truncated head glued to the front of the
    complete title. SJÖFS 2005:25 prints its title once as a page header and
    again in the ingress, and the scan above runs from the first straight into
    the second; the RNFS 2013:1 PDF has two text layers, so *every* line of its
    first page is doubled ("ISSN 1401-7288ISSN 1401-7288").

    The split is found from the longest candidate down, so a title that repeats
    a short phrase inside itself keeps it -- only a head that begins what
    follows it is a second printing. The second printing may start a little
    way in rather than straight away (:data:`UNDOUBLE_GAP`), since the masthead
    can leave a line of its own standing between the two."""
    for i in range(len(title) - UNDOUBLE_MIN, UNDOUBLE_MIN - 1, -1):
        head, rest = title[:i].strip(), title[i:].strip()
        if len(head) < UNDOUBLE_MIN:
            continue
        at = rest.find(head)
        if at < 0 or at > UNDOUBLE_GAP:
            continue
        # what stands in the gap has to be masthead furniture, not the title
        # carrying on: every word of it begins with a capital, as a person's
        # name does. Without that test "Försvarsmaktens föreskrifter om
        # upphävande av Försvarsmaktens föreskrifter (FFS 1994:32) om
        # befordringsberedningar" read its own opening as a first printing and
        # published the repealed regulation's title as its own.
        if all(w[:1].isupper() or not w[:1].isalpha() for w in rest[:at].split()):
            return rest[at:]
    return title


def _outside_parens(text, repl):
    """`repl` applied to every part of `text` that stands outside a
    parenthesis, the parenthesised spans passed through untouched."""
    out, at = [], 0
    for m in RE_TITLE_PARENS.finditer(text):
        out.append(repl(text[at:m.start()]))
        out.append(m.group(0))
        at = m.end()
    out.append(repl(text[at:]))
    return "".join(out)


def clean_masthead(blocks, start):
    """The masthead (`blocks[:start]`) as one line, with its running furniture
    and its standing text removed and its wrapped lines closed.

    Two-column extraction interleaves the columns, so the second column lands
    inside a sentence of the first. FFFS 2017:19 prints "Utkom från trycket den
    17 november 2017" beside its own title, and the joined text reads
    "upphävande av Finansinspektionens föreskrifter (FFFS den 17 november 2017
    2011:37) om rapportering …" -- a designation that matches nothing, so the
    repeal it declares was never recorded. Both the document's title and its
    role declaration are read out of this."""
    # repaired twice: once joined, and once more after the column headers are
    # gone, since one can land between a designation and its number
    # ("(SLVFS Utkom från trycket 1994: 13)", SLVFS 1998:41)
    runs = running_furniture(blocks)

    def strip_runs(segment):
        for run in runs:
            segment = segment.replace(run, " ")
        return segment

    # outside the parentheses only. A run is often the agency's own designation
    # or a bare page number, and an ändringsförfattning names the regulation it
    # amends inside a parenthesis, so blanket removal ate the reference itself:
    # SJVFS 2019:1's "(SJVFS 2004:39)" read "( 2004:39)" and LIVSFS 2005:10's
    # "(SLVFS 2001:30)" read "(SLVFS 2001:0)", which lost each document its
    # ändrar target. A column header that falls inside a parenthesis is removed
    # there by `_strip_boilerplate`, which knows what a column header looks like.
    masthead = _outside_parens(" ".join(_full_text(blocks[:start]).split()),
                               strip_runs)
    return join_wrapped(normalise(_repair_ocr_text(_strip_boilerplate(
        _repair_ocr_text(masthead)))))


RE_BEKANTGORANDE = re.compile(
    r"[Bb]ekantgörande\b[^.;]*?\bförfattningssamling\w*"
    r"(?:\s+ska\s+utgå)?",
    re.DOTALL)


def title_from_masthead(blocks, start):
    """The document's own title, read from the printed masthead -- '<Agency>s
    föreskrifter om …' up to the semicolon or the beslutade clause -- or None
    where the masthead carries no such phrase.

    The masthead is `blocks[:start]`, not the operative body: this used to search
    the first blocks *past* `_body_start`, where the title has already been left
    behind, so it found one only for the föreskrifter whose body happens to
    repeat it. It is read through :func:`clean_masthead`, which is what puts the
    title's own sentence back together.

    Read in two passes. The first takes only a title the page stops itself --
    at a semicolon or a decision clause. The second admits the weaker ending, a
    sentence end, and answers for the documents that print a whole title and no
    stop at all. Second, not first: a masthead often carries a standing
    sentence with a type word in it ("I (SOSFS) publiceras myndighetens
    föreskrifter och allmänna råd"), and that sentence stands before the title.
    Admitting it in one pass published it instead of the title for 50 documents
    that already read correctly."""
    raw = join_wrapped(normalise(" ".join(_full_text(blocks[:start]).split())))
    bek = RE_BEKANTGORANDE.search(raw)
    if bek:
        # the Bekantgörande phrase is read from the raw masthead, not
        # `clean_masthead`, because the samling name is part of the title
        # ("… en författning i Sjöfartsverkets författningssamling") and the
        # cleanup removes it. So the two furniture kinds the second column
        # splices into the phrase are removed here instead: the document's own
        # designation (SJÖFS 2016:4, mid-phrase) and the "Utkom från trycket"
        # date column (SJÖFS 2024:7), never the samling name.
        phrase = RE_DESIGNATION.sub(" ", RE_MASTHEAD_COLUMN.sub(" ", bek.group()))
        return RE_TITLE_FOOTNOTE.sub("", " ".join(phrase.split()))
    masthead = clean_masthead(blocks, start)
    return (_masthead_title(masthead, printed_stop=True)
            or _masthead_title(masthead, printed_stop=False))


def _masthead_title(masthead, *, printed_stop):
    """The first title in `masthead`, cut where the masthead ends it.

    `printed_stop` chooses which ending counts: the document's own stop -- a
    semicolon or a decision clause -- or, with it false, the weaker sentence
    end as well. Either way an ending is required. A title cut at neither is
    not a title the page printed: the masthead simply ran on to `TITLE_MAX`,
    which published AFS 1993:2's own title twice and truncated the second copy
    mid-word, at 333 characters. 37 of the 67 documents the weaker ending
    reaches end that way, and rejecting them keeps 30 -- SJÖFS 2005:25's
    "Sjöfartsverkets föreskrifter och allmänna råd om skyddsanordningar och
    skyddsåtgärder på fartyg" among them.

    The printed stop is read first even in the second pass: SSMFS 2012:2's
    masthead keeps only "Strålsäkerhetsmyndighetens föreskrifter om", and
    cutting at the sentence end instead ran that dangling phrase straight into
    the enacting clause."""
    for word in RE_TITLE_TYPE.finditer(masthead):
        head = _agency_possessive(masthead[:word.start()].rstrip())
        rest = masthead[word.end():word.end() + TITLE_MAX]
        stop = RE_TITLE_END.search(rest) or (
            None if printed_stop else RE_TITLE_SENTENCE_END.search(rest))
        if not stop:
            continue
        title = (masthead[head:word.end()] + rest[:stop.start()]).strip(" ;,.-")
        # a bare type word with no subject is the samling's own name or a
        # running header, not this document's title
        if len(title) > len(word.group()) + 4:
            title = RE_TITLE_STRAY_FOOTNOTE.sub(
                r"\1 ", RE_TITLE_FOOTNOTE.sub("", undouble(" ".join(title.split()))))
            if _states_a_subject(title):
                return title
    return None


def _pages(path, patch_key=None, identifier=None, fs=None):
    """The PDF's pages of text, from its visible text layer -- or, when that
    layer is empty, from the hidden one: a scanned föreskrift (SLVFS 1996-2000,
    188 documents) carries its text only as an invisible OCR layer behind the
    page image, which pdftohtml drops unless asked for hidden text. A scan with
    no text layer at all (LIVSFS 2002:49, six documents) is OCRed first, and so
    is one whose layer is only a stamp -- MSB republishes its predecessors'
    regulations as copier scans with "[UPPHÄVD]" laid over the image, and that
    stamp is the PDF's only text object (:func:`lib.pdftext.needs_ocr`)."""
    agency = REGISTRY.get(fs)
    transform = agency.params.get("xml_transform") if agency else None
    kwargs = {"xml_transform": lambda x: transform(x, identifier)} if (transform and identifier) else {}
    pages = list(pdf_pages(path, patch_key, **kwargs))
    if not needs_ocr(path, pages):
        return pages
    pages = list(pdf_pages(path, patch_key, hidden=True, **kwargs))
    if not needs_ocr(path, pages):
        return pages
    return ocr_text_pages(ocr_pdf(path, SWEDISH_OCR_LANG), SWEDISH_OCR_LANG, patch_key)


def _repair_ocr_text(text):
    """`text` with the OCR layer's damage to designations undone: the register
    code first, since it lands between the designation and the number ("(SLV
    FS (H 33:1) 1993: 17)", SLVFS 1997:2), then the split designation, its
    digits, "ändring" and the two-column reorder "i om ändring"."""
    text = RE_SLV_REGISTER_CODE.sub(" ", text)
    text = RE_OCR_SLVFS.sub("SLVFS", text)
    text = RE_OCR_SLVFS_NUMBER.sub(
        lambda m: "SLVFS %s:%s" % tuple(g.replace("I", "1").replace("l", "1").replace(" ", "")
                                       for g in m.groups()), text)
    text = RE_OCR_ANDRING.sub("ändring", text)
    return RE_OCR_I_OM_ANDRING.sub("om ändring i", text)


def _repair_ocr(blocks):
    """The blocks repaired one by one -- and again once joined, where the
    masthead's second column split a reference over two blocks ("(SLVFS " |
    "1994: 13) med föreskrifter", SLVFS 1997:11)."""
    for b in blocks:
        b.text = _repair_ocr_text(b.text)
    return blocks


def parse_pdf(path, identifier, parser, patch_key=None, harvest_title=None, fs=None):
    """One föreskrift PDF -> (structure tree, its metadata dict, its footnotes).
    Metadata is read
    from the whole text (the masthead up front, ikraftträdande at the end); the
    structure is built from the operative body only, the masthead dropped.
    `patch_key=(source, basefile)` patches the pdftohtml XML before extraction."""
    blocks, notes = parse_body(_pages(path, patch_key, identifier=identifier, fs=fs), identifier)
    _repair_ocr(blocks)
    start, separated = _body_start(blocks)
    m_blocks = _masthead_blocks(blocks, start) if separated else blocks
    # when a document has cover pages before the official masthead:
    draft_pages = {b.page for b in m_blocks if re.search(r"\b\d{4}:X{1,2}\b|\bX{4,}:", b.text, re.I)}
    m_page = next((b.page for b in m_blocks if b.page not in draft_pages and RE_MASTHEAD_LINE.search(b.text)), 1)
    if m_page > 1:
        m_blocks = [b for b in m_blocks if b.page >= m_page]
    masthead = _repair_ocr_text(_full_text(m_blocks))
    # the notes are read for metadata with the body: the "Jfr … direktiv" clause
    # that names what a föreskrift genomför is *printed as* a page-foot note, so
    # a scan of the blocks alone would lose the very relation it exists to find
    meta = extract_metadata(_repair_ocr_text("\n".join([_full_text(blocks)]
                                                       + [text for _mark, text in notes])),
                            role_declaration(masthead, harvest_title), parser,
                            fs=fs,
                            repaired=role_declaration(clean_masthead(m_blocks, len(m_blocks)),
                                                      harvest_title),
                            identifier=identifier)
    # the publisher is a masthead fact only (a body citation to another agency's
    # föreskrifter must not be mistaken for it), so read it from the masthead blocks
    meta["publisher"] = extract_publisher(masthead or _full_text(blocks))
    # the body's own rubric, for records whose harvest title is link chrome (F7).
    # A document that separates no masthead at all (no §§, no preamble verb, no
    # decision line -- a one-page repeal notice such as RPSFS 2008:8) still
    # prints its title, so its whole run is read instead of the empty slice
    # blocks[:0], which could only ever yield None. A document whose *first*
    # block is the boundary separates an empty masthead on purpose, and reading
    # its whole body for a title would take a heading out of the operative text.
    meta["title"] = title_from_masthead(m_blocks, len(m_blocks) if separated else len(blocks))
    ingress = _ingress_start(blocks, start)
    body = ([Block("ingress", "", blocks[ingress].page,
                   children=blocks[ingress:start])] if ingress < start else []) \
        + blocks[start:]
    return _structure(body, parser), meta, footnote_nodes(notes, parser)




def _fs_key(designation):
    """Fold an FS designation to its slug form for matching -- the harvest's
    own :func:`harvest.series_slug`, so a designation read out of a document's
    text lands on the same samling the harvest files that document under."""
    return series_slug(designation)


def masthead_amendments(masthead, fs, base_ars, base_lop):
    """Every ändringsförfattning of this fs a konsoliderad PDF's masthead lists
    ('Ändringar: FFFS 2014:29, … FFFS 2026:6') -> chronologically sorted
    (printed designation, year, nr) triples, the base regulation's own number
    excluded. This is amendment evidence in its own right: agencies' landing
    pages list amendments incompletely, the consolidation masthead names
    exactly the ones folded in."""
    base = (base_ars, str(int(base_lop)))
    family = _series_family(_fs_key(fs))
    seen = {}
    for f, y, n in RE_FS_REF.findall(masthead):
        if _fs_key(f) in family and (y, str(int(n))) != base:
            seen.setdefault((int(y), int(n)), f)
    return [(f, str(y), str(n)) for (y, n), f in sorted(seen.items())]


_FS_SERIES = datasets.load_fs_series()
#: {agency possessive: {fs, …}}, for :data:`RE_NAMED_OWN_REF`
_SERIES_BY_POSSESSIVE = _series_by_possessive()


def _ref_uri(designation, year, lopnummer):
    """A cited regulation's uri: the designation's slug, or its predecessor
    when the year predates the series ("LIVSFS 2000:22" in LIVSFS 2014:9 is
    SLVFS 2000:22, LIVSFS having begun in 2002)."""
    return regulation_uri(_series_for_year(_fs_key(designation), int(year)),
                          year, str(int(lopnummer)))


def _own_series_typo(designation, fs):
    """A designation that is no series but spells the document's own with its
    letters shuffled ("SVJFS 2008:33" in SJVFS 2025:7) is the document's own."""
    key = _fs_key(designation)
    if fs and key not in _FS_SERIES and sorted(key) == sorted(fs):
        return _FS_SERIES[fs]["designation"]
    return designation


def _series_for_year(fs, year):
    """The series a bare reference from a document of `fs` names for `year`:
    `fs` itself, or the predecessor that was current then (series.json
    `from`, the successor's first year). A series with several predecessors
    (SJVFS took over both LSFS, to 1990, and DFS, 2004–2007) takes the one
    whose last year comes first at or after `year`; a year before every
    predecessor stays where the document put it."""
    while year < _FS_SERIES.get(fs, {}).get("from", 0):
        earlier = [p for p, row in _FS_SERIES.items()
                   if row.get("successor") == fs and row.get("until", year) >= year]
        if not earlier:
            return fs
        fs = min(earlier, key=lambda p: _FS_SERIES[p].get("until", year))
    return fs


def _series_family(fs):
    """A samling and the series that succeeded it (series.json `successor`):
    an SLVFS base is amended and consolidated by LIVSFS ("ändringar t.o.m.
    LIVSFS 2016:9" in SLVFS 1997:27's konsoliderad version), an RSFS base by
    SKVFS. A reference to the successor is an amendment of the base, not
    another series' document."""
    family = [fs]
    while _FS_SERIES.get(family[-1], {}).get("successor"):
        family.append(_FS_SERIES[family[-1]]["successor"])
    return set(family)


def konsoliderad_tom(masthead, fs, base_ars, base_lop):
    """The most recent ändringsförfattning a konsoliderad version folds in -> its
    föreskrift uri, or None: the highest-numbered masthead reference to this fs.
    This is the one fact that pins a consolidation -- not the (irrelevant)
    'senast uppdaterad' date."""
    refs = masthead_amendments(masthead, fs, base_ars, base_lop)
    if not refs:
        return None
    f, y, n = refs[-1]
    return regulation_uri(_fs_key(f), y, n)      # the amendment's own series


def parse_consolidation(path, identifier, fs, base_ars, base_lop, parser):
    """A konsoliderad PDF -> (structure tree, its footnotes, konsolideradTom uri,
    masthead amendment triples). The amendment list sits in the masthead (the
    blocks before the body), so it is read there.

    The notes are carried rather than dropped: `parse_body` *cuts* the below-rule
    lines out of the body, so discarding them here would put that text in no
    artifact key at all. No konsoliderad PDF in the corpus prints one today
    (0 of 150 sampled), which is why the discard went unnoticed."""
    blocks, notes = parse_body(_pages(path), identifier)
    _repair_ocr(blocks)
    start = _body_start(blocks)[0]
    masthead = _full_text(blocks[:start]) or _full_text(blocks)
    return (_structure(blocks[start:], parser), footnote_nodes(notes, parser),
            konsoliderad_tom(masthead, fs, base_ars, base_lop),
            masthead_amendments(masthead, fs, base_ars, base_lop))


# a konsoliderad page states the amendments it incorporates on one preamble
# line: Socialstyrelsen's "Senaste version av …" page writes "Ändrad: t.o.m.
# HSLF-FS 2017:27" or just "Ändrad: SOSFS 2014:9", and Folkhälsomyndighetens
# publication reader writes "Senaste lydelse gäller från och med: 1 juni 2026
# (HSLF-FS 2026:13)". Each ref stands under its own samling designation (a
# SOSFS base consolidated t.o.m. an HSLF-FS amendment is the 2015 series
# transition, not an error)
RE_ANDRAD = re.compile(r"Ändrad:|Senaste lydelse gäller")
# the boilerplate lines these pages open with (page metadata, not body):
# Socialstyrelsen's two, plus the reader's publication date, its standing
# explanation of what a konsoliderad version is, and the base act's own entry
# into force -- which is not the cutoff RE_ANDRAD reads
RE_HTML_PREAMBLE = re.compile(
    r"(?:Observera att|Senaste lydelse:|Publicerad:"
    r"|Detta är den senaste internetversionen|Grundförfattning gäller)")
# where the reader stops being the författning: it closes with a list of the
# printed PDFs ("Grundförfattning: HSLF-FS 2025:14"), which is the page's own
# register of the family rather than text of the act
RE_HTML_END = re.compile(r"Tryckta versioner")

# the EA-regelverket page's two typed sections: binding föreskrifter, and the
# allmänna råd printed under the provision they explain (:mod:`statskontoret`)
EA_SECTIONS = "div.foreskrifter, div.allmanna-rad"
# the block-level elements those sections set their text in. A `div` is a layout
# wrapper around more of the same (`div.inner-content-table` holds the page's
# tables), so it is walked rather than read; anything else is a shape this
# parser has not seen and must not drop silently (rule:fail-fast)
EA_BLOCKS = ("h2", "h3", "h4", "p", "ol", "ul", "table", "div")
# run into the flowing text: a designation in a `strong`, a link, a line break
EA_INLINE = ("strong", "span", "em", "a", "b", "i", "br", "sup", "sub")
# the heading over the section listing what each amendment changed, which is
# amendment evidence and not text of the regulation
RE_EA_OVERGANG = re.compile(r"^Övergångsbestämmelser")


def _ea_table(table):
    """One HTML table -> its ``tabell`` block. Read as a table rather than as
    prose: `get_text` on it runs every cell of "Tabell 1 Översikt över
    verksamhetens finansiering" into one line."""
    rows = [tuple(" ".join(cell.get_text(" ", strip=True).split())
                  for cell in row.find_all(["th", "td"]))
            for row in table.find_all("tr")]
    return Block("tabell", "", None, rows=[row for row in rows if any(row)],
                 th=table.find("tr").find("th") is not None)


def _ea_blocks(container, blocks):
    """Append `container`'s content to `blocks` in the order it is printed.

    Prose accumulates as :class:`Para` runs and goes through `classify`, which is
    what reads the printed "1 §"/"1 kap." markers; a table interrupts that run
    and becomes its own block, so it keeps its place between the paragraphs it
    was set between. Heading sizes are ranked by tag, so `_rank_rubriker` can
    tell a kapitel heading from a rubrik under it.

    Loose text and inline tags between two blocks are one paragraph: the page
    sets whole provisions as bare text children of the section ("Bestämmelser om
    redovisning mot anslag finns i anslagsförordningen (2011:223). (ESVFA
    2024:1).")."""
    paras, loose = [], []

    def flush_loose():
        if loose:
            paras.append(Para(" ".join(loose)))
            loose.clear()

    def flush():
        flush_loose()
        if paras:
            blocks.extend(classify(paras, None))
            paras.clear()

    for el in container.children:
        if isinstance(el, NavigableString):
            if (text := " ".join(el.split())):
                loose.append(text)
            continue
        if el.name in EA_INLINE:
            if (text := " ".join(el.get_text(" ", strip=True).split())):
                loose.append(text)
            continue
        assert el.name in EA_BLOCKS, (
            "unknown EA-regelverket element <%s class=%r>: %.60s"
            % (el.name, el.get("class"), el.get_text(" ", strip=True)))
        flush_loose()
        if el.name == "div":                   # a layout wrapper, not a block
            flush()
            _ea_blocks(el, blocks)
            continue
        if el.name == "table":
            flush()
            blocks.append(_ea_table(el))
            continue
        if not (text := " ".join(el.get_text(" ", strip=True).split())):
            continue
        if el.name in ("ol", "ul"):
            # the numbered points a § is set in. The printed marker is the
            # list's, not the item's text, so each item is its own paragraph and
            # `RE_LEAD_PARA`/`nest` place them as stycken of the § above
            for li in el.find_all("li"):
                if not li.find("li") and (item := " ".join(li.get_text(" ", strip=True).split())):
                    paras.append(Para(item))
            continue
        paras.append(Para(text, bold=el.name != "p",
                          size={"h2": 3, "h3": 2, "h4": 1}.get(el.name, 0)))
    flush()


def _parse_ea(box, identifier, fs, base_ars, base_lop, parser):
    """An EA-regelverket page's typed sections -> the same (structure, footnotes,
    konsolideradTom, amendment triples) contract as :func:`parse_consolidation`.

    Statskontoret publishes STKFA and ESVFA as a website and not as PDFs, so the
    page *is* the consolidated regulation (:mod:`statskontoret`). Its text is
    already typed -- ``div.foreskrifter`` is binding, ``div.allmanna-rad`` is the
    advisory text under the provision it explains -- which is the one
    distinction `_group_allmanna_rad` has to infer from type size in a PDF.

    The amendments folded in are named by the page's own Övergångsbestämmelser
    section, one ``h3`` per amending författning, which is the same evidence a
    konsoliderad PDF's masthead gives (:func:`masthead_amendments`)."""
    blocks, amendments = [], []
    for section in box.select(EA_SECTIONS):
        heading = section.find(["h2", "h3", "h4"])
        if heading is not None and RE_EA_OVERGANG.match(
                " ".join(heading.get_text(" ", strip=True).split())):
            amendments.append(section.get_text(" ", strip=True))
            continue
        section_blocks = []
        _ea_blocks(section, section_blocks)
        if not section_blocks:
            continue
        if "allmanna-rad" not in section.get("class", []):
            blocks.extend(section_blocks)
            continue
        # the råd's own heading names the provision it explains ("Allmänna råd
        # till 1 kap. 1 § förordningen"), which is what links the two
        heading = (section_blocks.pop(0).text
                   if section_blocks[0].kind == "rubrik" else "Allmänna råd")
        assert section_blocks, "%s: an allmänna råd section with no text" % identifier
        blocks.append(Block("allmanna_rad", heading, children=section_blocks))
    _rank_rubriker(blocks, 0)
    refs = masthead_amendments(" ".join(amendments), fs, base_ars, base_lop)
    # the amendment's own series, not this record's: an ESVFA regulation is
    # amended by STKFA now that Statskontoret issues the series (`_series_family`)
    tom = (regulation_uri(_fs_key(refs[-1][0]), refs[-1][1], refs[-1][2])
           if refs else None)
    # the page has no page-foot rule, so it carries no footnotes
    return _structure(blocks, parser), [], tom, refs


def parse_consolidation_html(path, parser, identifier=None, fs=None,
                             base_ars=None, base_lop=None):
    """A consolidated HTML page -> the same (structure, footnotes,
    konsolideradTom, masthead refs) contract as :func:`parse_consolidation`.

    Three agencies publish a konsoliderad version as a page rather than a PDF.
    Two of the three pages are regular prose: an h1 page title, a few preamble
    lines, then h2/h3 headings over ``p``/``li`` body text -- headings classify
    as bold paragraphs, everything else by its textual ``N §``/``N kap.``
    markers. Socialstyrelsen renders the text as the page's ``<main>``;
    Folkhälsomyndighetens ``?pub=`` view renders it into a publication reader
    (``div.pubr-reader-body``) whose own ``<main>`` wraps that reader, and
    closes with a list of the printed PDFs that is not text of the act.

    Statskontoret's EA-regelverket page states in markup what those two leave to
    the prose -- which text binds and which is advisory -- so a page carrying
    those typed sections is read by `_parse_ea` instead. The shape decides, not
    the samling: this is the same content test that tells the reader view from
    the plain page above."""
    # through `compress`: a live harvest stores the page brotli-compressed like
    # every other download, while the frozen SOSFS/HSLF-FS import wrote it plain
    soup = BeautifulSoup(compress.read_text(path), "html.parser")
    body = soup.select_one("div.pubr-reader-body") or soup.select_one("main")
    if body is None:
        raise ValueError("no consolidated text in konsoliderad page %s" % path)
    if body.select_one(EA_SECTIONS) is not None:
        assert fs and base_ars and base_lop, (
            "%s is an EA-regelverket page, which needs its own designation to "
            "read its amendments" % path)
        return _parse_ea(body, identifier, fs, base_ars, base_lop, parser)
    paras, refs = [], []
    for el in body.find_all(["h2", "h3", "h4", "p", "li"]):
        if el.find_parent(["p", "li"]):
            continue                       # a p/li nested in a li: parent has it
        text = " ".join(el.get_text(" ", strip=True).split())
        if not text:
            continue
        if RE_HTML_END.match(text):
            break                          # the printed-PDF register, not the act
        if RE_ANDRAD.match(text):
            refs += [(f, y, str(int(n))) for f, y, n in RE_FS_REF.findall(text)]
            continue
        if RE_HTML_PREAMBLE.match(text):
            continue
        paras.append(Para(text, bold=el.name not in ("p", "li")))
    blocks = classify(paras, None)
    _rank_rubriker(blocks, _body_start(blocks)[0])
    refs.sort(key=lambda r: (int(r[1]), int(r[2])))
    tom = (regulation_uri(_fs_key(refs[-1][0]), refs[-1][1], refs[-1][2])
           if refs else None)
    # an HTML consolidation has no page-foot rule, so it carries no notes
    return _structure(blocks[_body_start(blocks)[0]:], parser), [], tom, refs


def andrar_target(title, fs, self_uri):
    """The base regulation an ändringsförfattning's harvest title names, or None
    when the title declares no ändring. The direct object is the *first* ref
    after the ändring phrase (a chained "… (ÅFS 2006:3) om ändring i … (ÅFS
    2005:5)" amends 2006:3, which in turn amends 2005:5); the record's own
    designation, when the title restates it, is never the target."""
    title = normalise(title or "")
    m = RE_ANDRING.search(title)
    if not m:
        # an omtryck restates the base's title, its designation in the place
        # the document's own would stand ("Statens jordbruksverks föreskrifter
        # (SJVFS 1995:71) om utförsel …" as SJVFS 2000:84); a name that is not
        # the document's own is the base it reprints
        for f, y, n in RE_TITLE_DESIGNATION.findall(title or ""):
            uri = _ref_uri(f, y, n)
            if uri != self_uri and not RE_UPPHAVANDE.search(title or ""):
                return uri
        return None
    rest = title[m.end():]
    for f, y, n in RE_FS_REF.findall(rest):
        uri = _ref_uri(f, y, n)
        if uri != self_uri:
            return uri
    for y, n in RE_BARE_OWN_REF.findall(rest):
        uri = regulation_uri(_series_for_year(fs, int(y)), y, str(int(n)))
        if uri != self_uri:
            return uri
    return None


def amendment_uri(identifier):
    """Mint an ändringsförfattning's uri from its printed designation
    ("ELSÄK-FS 2026:27" -> https://lagen.nu/elsakfs/2026:27), or None when the
    harvest couldn't read one. Minted from the identifier's *own* FS code --
    an RPSFS base amended by PMFS acts is a normal mixed-prefix graph."""
    m = RE_FS_REF.search(identifier or "")
    if not m:
        return None
    return _ref_uri(m.group(1), m.group(2), m.group(3))


def body_path(root, fs, entry):
    """Absolute path of a body PDF a record's ``files`` entry references, stored
    under ``root/fs/<name>``. `fs` comes off the basefile and `name` off the
    harvested record, so neither is trusted to stay under `root`."""
    return Path(root) / confine(Path(fs) / entry["name"],
                                "%s/%s" % (fs, entry["name"]), str(root))


def parse_regulation_html(html_text, identifier, parser, fs=None, harvest_title=None):
    """Parse an inline HTML regulation (e.g. MDFFS 2025:1..3 published without PDF)."""
    soup = BeautifulSoup(html_text, "html.parser")
    content = soup.select_one("article") or soup.select_one("main") or soup
    for unwanted in content.select("aside, nav, footer, form, script, style, .feedback, .page-metadata"):
        unwanted.decompose()
    h1 = content.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else harvest_title

    heading_sizes = {"h1": 20, "h2": 16, "h3": 14, "h4": 12}
    paras = []
    for el in content.find_all(["h1", "h2", "h3", "h4", "p", "li"]):
        txt = el.get_text(" ", strip=True)
        if not txt or txt.startswith("Senast uppdaterad"):
            continue
        size = heading_sizes.get(el.name, 10)
        paras.append(Para(txt, size=size, bold=bool(size > 10)))

    blocks = classify(paras, pageno=1)
    _rank_rubriker(blocks, 0)
    full_text = "\n".join(b.text for b in blocks)
    decl = role_declaration(full_text, harvest_title or title)
    meta = extract_metadata(full_text, decl, parser, fs=fs, identifier=identifier)
    cleaned = clean_title(title, identifier) if title else None
    meta["title"] = cleaned or title
    return _structure(blocks, parser), meta, []


def parse_record(record, root):
    """A harvested record (``<slug>.json``) -> a parsed :class:`Regulation`.
    The regulation body comes from the downloaded ``regulation`` PDF -- when a
    record has none (`files["regulation"]` is `None`; every classifier still
    hangs a landing page's PDFs onto a `regulation`/`consolidation`/`amendment`
    role, but not every entry has to fill each role), the base `Regulation`
    keeps an empty `structure` and only its `consolidations` carry a parsed
    body. Each downloaded consolidation PDF is parsed into its own
    ``structure``."""
    fs, basefile = record["fs"], record["basefile"]
    arsutgava, lopnummer = basefile.split("/", 1)[1].split(":", 1)
    files = record.get("files", {})
    # Dated by årsutgåva, which is all that is known before the body is read: a
    # föreskrift's beslutsdatum is extracted from page 1 of the PDF (`_meta`),
    # which happens below with this parser already in hand. The årsutgåva is the
    # right granularity anyway -- `approximate_date` places a bare year at its
    # middle, and no act a föreskrift cites changes name twice within one year.
    parser = sfs_parser("foreskrift", PARSE_TYPES,
                        written=approximate_date(arsutgava))

    reg_file = files.get("regulation") or None
    structure, notes = [], []
    if reg_file:
        p = body_path(root, fs, reg_file)
        if reg_file["name"].endswith((".html", ".html.br")):
            html_text = compress.read_text(p)
            structure, meta, notes = parse_regulation_html(
                html_text, record["identifier"], parser, fs=fs,
                harvest_title=record.get("title"))
        else:
            structure, meta, notes = parse_pdf(
                p, record["identifier"], parser,
                ("foreskrift", basefile), record.get("title"), fs=fs)
    else:
        # A record with no PDF still declares what it is in its harvest title,
        # and a repeal notice's title names the regulation it repeals
        # ("Förordning om upphävande av förordningen (SKOLFS 1991:52) om
        # statsbidrag …", SKOLFS 2001:14). Reading the declaration is what
        # already mints 294 of the 301 SKOLFS repeal notices; only the seven
        # whose PDF never arrived recorded nothing.
        meta = extract_metadata("", role_declaration("", record.get("title")),
                                parser, fs=fs, identifier=record.get("identifier"))

    # the PDF masthead is the authoritative issuer; the harvest label (the current
    # custodian agency) is only the fallback when the PDF names none
    publisher = meta.pop("publisher", None) or record.get("publisher")
    # a real harvest title wins (cleaned of link chrome); a chrome-only or
    # missing one falls back to the PDF body's own rubric (F7)
    body_title = meta.pop("title", None)
    title = clean_title(record.get("title"), record["identifier"]) or body_title
    reg = Regulation(
        uri=regulation_uri(fs, arsutgava, lopnummer),
        identifier=record["identifier"], fs=fs,
        arsutgava=arsutgava, lopnummer=lopnummer,
        title=title, publisher=publisher,
        source_url=record.get("url"),
        structure=structure, footnotes=notes, **meta)
    # the resolved title first, then the body rubric: Jordbruksverket's register
    # titles an amendment with its base's title ("Statens jordbruksverks
    # föreskrifter om arealbidrag" for SJVFS 1994:26), and only the printed
    # masthead says "Föreskrifter om ändring i … (SJVFS 1993:46)"
    if target := (andrar_target(title or "", fs, reg.uri)
                  or andrar_target(body_title or "", fs, reg.uri)):
        reg.andrar = [target]
    # an "ersätter/upphäver …" clause restating the document's own designation
    # must not claim the regulation replaces itself (LIVSFS 2022:4 does this)
    reg.upphaver = [pair for pair in reg.upphaver if pair[0] != reg.uri]
    reg.andrar = [u for u in reg.andrar if u != reg.uri]

    for am in files.get("amendment", []):
        # the harvest record always carries both keys (harvest.py normalizes);
        # identifier may be None (unreadable link text) -- the url still pins it
        reg.amendments.append(Amendment(
            identifier=am["identifier"], uri=amendment_uri(am["identifier"]),
            url=am["url"], beslutsdatum=None))
    # A consolidation is a snapshot at its *own* cutoff, not at the base act's
    # year, and the two are a median 8 years apart (max 33). Dating one by the
    # base årsutgåva moved 156 links in consolidation bodies onto acts already
    # repealed by the time the consolidated text was written -- into the very
    # text `presented_consolidation` shows as the reading text. The cutoff it
    # states (`konsolideradTom`) is produced by the parse below, so it cannot
    # date the parser that produces it; the newest amendment on the record is
    # in hand here and agrees with it in 1,043 of 1,127 consolidations.
    cons_written = approximate_date(max(
        (m.group(1) for a in files.get("amendment", [])
         if (m := RE_FS_YEAR.search(a.get("identifier") or ""))), default=""))
    known = {a.uri for a in reg.amendments if a.uri}
    for cons in files.get("consolidation", []):
        if cons.get("name"):
            path = Path(root) / fs / cons["name"]
            cstruct, cnotes, tom, refs = (
                parse_consolidation_html(
                    path, sfs_parser("foreskrift", PARSE_TYPES, written=cons_written),
                    record["identifier"], fs, arsutgava, lopnummer)
                if path.suffix == ".html"
                else parse_consolidation(path, record["identifier"],
                                         fs, arsutgava, lopnummer,
                                         sfs_parser("foreskrift", PARSE_TYPES,
                                                    written=cons_written)))
            if any(c.konsolideradTom == tom and c.structure == cstruct
                   for c in reg.consolidations):
                continue          # the landing page listed the same PDF twice
            reg.consolidations.append(Consolidation(
                of=reg.uri, konsolideradTom=tom, url=cons.get("url"),
                structure=cstruct, footnotes=cnotes))
            # the masthead's amendment list is register evidence the landing
            # page often lacks -- fold the unlisted ones into the register
            # (each ref minted under its own printed samling: a SOSFS base
            # consolidated t.o.m. an HSLF-FS amendment crosses the series)
            for f, y, n in refs:
                uri = regulation_uri(_fs_key(f), y, n)
                if uri not in known:
                    known.add(uri)
                    reg.amendments.append(Amendment(
                        identifier="%s %s:%s" % (f, y, n), uri=uri))
    return reg
