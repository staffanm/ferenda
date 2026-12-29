"""Hermetic tests for the ⌘K resolver (lib.resolve) and the named-rättsfall row
parser (dv.namedcases.parse_rows). These map a typed query straight to a precise
resource URI -- the thing full-text search can't do, because a nickname/abbr or a
pinpoint appears nowhere in the document text. They run against the committed
curated datasets (sfs/data/namedlaws.json, eurlex/data/namedacts.json,
dv/data/namedcases.json); no network, no OpenSearch, no catalog.
"""

import json
import threading
from pathlib import Path

import pytest

from ferenda.dv import namedcases
from ferenda.lib import resolve
from ferenda.lib.lagrum import LagrumParser

# --- SFS: nickname/abbreviation + chapter/§ pinpoint, in ⌘K (law-first) order

@pytest.mark.parametrize("query,slug,invalid", json.loads(
    (Path(__file__).parent / "files/resolve/nja.json").read_text()))
def test_nja_page_citation_recognition(query, slug, invalid):
    assert resolve.resolve(query) == [
        {"uri": "https://lagen.nu/dom/nja/" + slug, "source": "dv"}]


@pytest.mark.parametrize("query,path,source,invalid", json.loads(
    (Path(__file__).parent / "files/resolve/families.json").read_text()))
def test_citation_family_recognition(query, path, source, invalid):
    assert resolve.resolve(query) == [{"uri": "https://lagen.nu/" + path, "source": source}]


@pytest.mark.parametrize("query", [
    "NJA 2013:372", "NJA 2013 s. 372-373", "NJA 2013 s. 372 och 400",
    "NJA II 2013 s. 372", "NJA 2013 s. 3.72",
])
def test_nja_does_not_guess_a_page_from_other_forms(query):
    assert resolve.resolve(query) == []


def test_sfs_nickname_plus_bare_section():
    # "avtalslagen 36" -- the terse law-first order people actually type
    assert resolve.resolve_sfs("avtalslagen 36") == "https://lagen.nu/1915:218#P36"


def test_sfs_nickname_plus_section_with_marker():
    assert resolve.resolve_sfs("avtalslagen 36 §") == "https://lagen.nu/1915:218#P36"


def test_sfs_abbreviation_colon_pinpoint():
    # "BrB 12:1" -- abbreviation + chapter:section
    assert resolve.resolve_sfs("BrB 12:1") == "https://lagen.nu/1962:700#K12P1"
    assert resolve.resolve_sfs("brb 12:1") == "https://lagen.nu/1962:700#K12P1"


def test_sfs_canonical_citation_order_also_resolves():
    # the Swedish-citation order (pinpoint first) the grammar natively parses
    assert (resolve.resolve_sfs("12 kap. 1 § brottsbalken")
            == "https://lagen.nu/1962:700#K12P1")


def test_sfs_bare_nickname_is_the_law_root():
    assert resolve.resolve_sfs("miljöbalken") == "https://lagen.nu/1998:808"


def test_sfs_unknown_term_does_not_resolve():
    # a plain content word is for full-text, not the resolver
    assert resolve.resolve_sfs("skadestånd") is None


def test_sfs_bare_span_name_resolves_to_its_first_node():
    # unlike a whole act's name, a named span ("hyreslagen" for 12 kap.
    # jordabalken) always carries an implicit pinpoint -- typed bare, it
    # means the span's own first node, never the act's root
    # (PRD-subdomains.md section 6)
    assert resolve.resolve_sfs("hyreslagen") == "https://lagen.nu/1970:994#K12"
    assert (resolve.resolve_sfs("samtyckeslagen")
            == "https://lagen.nu/1962:700#K6P1")


def test_resolve_carries_a_named_spans_reason_as_plain_text():
    # the naming's own rationale rides along with the resolved hit (so a
    # search result can show it, not just the pin) -- as plain text, since a
    # search snippet is not rich HTML: a `[label](sfs:...)` cross-reference
    # in the reason (mobiltelefonlagen disambiguating against skollagen)
    # must not leak its raw markdown brackets into a result list
    hits = resolve.resolve("cookielagen")
    assert len(hits) == 1
    assert hits[0]["uri"] == "https://lagen.nu/2022:482#K9P28"
    assert hits[0]["source"] == "sfs"
    assert "en abonnents terminalutrustning" in hits[0]["reason"]
    assert "[" not in hits[0]["reason"]

    hits = resolve.resolve("mobiltelefonlagen")
    assert "[" not in hits[0]["reason"]
    assert "5 kap. 4 § skollagen" in hits[0]["reason"]


def test_resolve_carries_no_reason_for_a_whole_act_name():
    hits = resolve.resolve("avtalslagen")
    assert hits == [{"uri": "https://lagen.nu/1915:218", "source": "sfs"}]


def test_sfs_relative_citation_without_base_does_not_mint_sentinel():
    # "3 § skadestånd" carries a relative pinpoint but no resolvable base
    # law -- it must return None, never a garbage URI under the "query"
    # placeholder basefile (regression: it used to return .../query#P3).
    assert resolve.resolve_sfs("3 § skadestånd") is None
    assert resolve.resolve_sfs("5 §") is None


# --- SFS: bare number-shaped queries (the probes API/MCP clients send) ------

def test_sfs_bare_number_is_the_law_root():
    assert resolve.resolve_sfs("2022:818") == "https://lagen.nu/2022:818"
    assert resolve.resolve_sfs("SFS 2022:818") == "https://lagen.nu/2022:818"
    assert resolve.resolve_sfs("sfs 2022:818") == "https://lagen.nu/2022:818"


def test_sfs_bare_number_plus_pinpoint():
    assert resolve.resolve_sfs("1962:700 3:1") == "https://lagen.nu/1962:700#K3P1"
    assert resolve.resolve_sfs("SFS 1915:218 36 §") == "https://lagen.nu/1915:218#P36"


def test_sfs_page_number_law_slugs_like_the_corpus_basefile():
    # "1904:48 s.1" must mint the corpus basefile slug 1904:48_s.1 -- NOT the
    # legacy COIN template's 1904:48_s._1, which no catalog document ever had
    # (regression: lagrum_uri used to emit _s._1, orphaning every citation to
    # the 54 page-number laws)
    assert resolve.resolve_sfs("1904:48 s.1") == "https://lagen.nu/1904:48_s.1"
    assert resolve.resolve_sfs("1904:48 s. 1 3 §") == "https://lagen.nu/1904:48_s.1#P3"
    assert (resolve.resolve_sfs("lagen (1904:48 s.1)")
            == "https://lagen.nu/1904:48_s.1")
    # a nickname whose dataset id carries the page suffix takes the same slug
    assert resolve.resolve_sfs("lösöresköpslagen") == "https://lagen.nu/1845:50_s.1"


def test_sfs_chapter_colon_section_alone_is_not_a_number():
    # "12:1" is a chapter:section pinpoint with no law -- a 4-digit year is
    # what makes a bare token read as an SFS number
    assert resolve.resolve_sfs("12:1") is None


# --- SFS: each query is independent -- no state leaks between queries -------

def test_sfs_samma_lag_does_not_leak_from_earlier_query():
    # resolving a citation must not leave a "current law" that a *later*,
    # unrelated query's "samma lag" picks up. Two sequential queries are
    # independent; the second must not inherit brottsbalken from the first.
    assert (resolve.resolve_sfs("12 kap. 1 § brottsbalken")
            == "https://lagen.nu/1962:700#K12P1")
    assert resolve.resolve_sfs("5 § samma lag") is None


def test_sfs_learned_alias_does_not_leak_from_earlier_query():
    # "7 § hittepålagen (1999:123)" teaches the parser that "hittepålagen"
    # means 1999:123 -- but only for that query. A later bare "9 § hittepålagen"
    # must not resolve off the leaked alias (it names no known law).
    assert (resolve.resolve_sfs("7 § hittepålagen (1999:123)")
            == "https://lagen.nu/1999:123#P7")
    assert resolve.resolve_sfs("9 § hittepålagen") is None


def test_two_concurrent_queries_do_not_share_parser_state(monkeypatch):
    """/search is a synchronous endpoint, so uvicorn serves it from a thread
    pool. One shared parser then means one shared "samma lag": a query that
    names no law picks up the law another thread taught, and returns a *wrong*
    URI rather than an error. Each thread gets its own parser instead.

    The two events force the interleaving that leaks. B resets first, then
    waits; A resets and parses, which teaches its law; B parses last."""
    b_reset, a_parsed = threading.Event(), threading.Event()
    real_reset, real_parse = LagrumParser.reset, LagrumParser.parse_text

    def reset(self):
        real_reset(self)
        if threading.current_thread().name == "B":
            b_reset.set()
        else:
            assert b_reset.wait(5), "B never reset"

    def parse_text(self, *args, **kwargs):
        if threading.current_thread().name == "B":
            assert a_parsed.wait(5), "A never parsed"
        refs = real_parse(self, *args, **kwargs)
        if threading.current_thread().name == "A":
            a_parsed.set()
        return refs

    monkeypatch.setattr(LagrumParser, "reset", reset)
    monkeypatch.setattr(LagrumParser, "parse_text", parse_text)
    out = {}
    threads = [threading.Thread(name=name, target=lambda n=name, q=query:
                                out.__setitem__(n, resolve.resolve_sfs(q)))
               for name, query in (("A", "12 kap. 1 § brottsbalken"),
                                   ("B", "5 § samma lag"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert out["A"] == "https://lagen.nu/1962:700#K12P1"
    assert out["B"] is None          # B never named a law, so it resolves none


# --- EU: short name + optional article -------------------------------------

def test_eu_shortname_plus_article():
    assert (resolve.resolve_eu("GDPR art 32")
            == "https://lagen.nu/celex/32016R0679#32")


def test_eu_swedish_label_and_artikel():
    # a curated Swedish nickname (the act has no naming parenthetical in its
    # title, so the nickname stays in the dataset) + a Swedish "artikel" tail
    assert (resolve.resolve_eu("DORA-förordningen artikel 5")
            == "https://lagen.nu/celex/32022R2554#5")


def test_eu_recital_pinpoint():
    # A recital is a citation target of its own (`#recital-N`), and the palette
    # already jumps to "(83" from the act's own page. Naming the act must reach
    # the same place from anywhere -- in the act's own numbering "(83)", in
    # Swedish and in English.
    gdpr = "https://lagen.nu/celex/32016R0679"
    assert resolve.resolve_eu("GDPR (83") == gdpr + "#recital-83"
    assert resolve.resolve_eu("GDPR (83)") == gdpr + "#recital-83"
    assert resolve.resolve_eu("GDPR skäl 83") == gdpr + "#recital-83"
    assert resolve.resolve_eu("GDPR recital 83") == gdpr + "#recital-83"
    assert (resolve.resolve_eu("dataskyddsförordningen skäl 83")
            == gdpr + "#recital-83")
    # and a tail that only starts like one is not a pinpoint -- the act root
    assert resolve.resolve_eu("GDPR (83 och lite till") == gdpr


def test_eu_bare_shortname_is_the_act_root():
    assert resolve.resolve_eu("IPRED") == "https://lagen.nu/celex/32004L0048"


def test_eu_terse_article_pins_like_the_sfs_form():
    # "GDPR 28" is the same law-first terseness as "avtalslagen 36" -- a reader
    # used to the SFS form must not be silently downgraded to the act root (K4)
    gdpr = "https://lagen.nu/celex/32016R0679"
    assert resolve.resolve_eu("GDPR 28") == gdpr + "#28"
    assert resolve.resolve_eu("dataskyddsförordningen 28") == gdpr + "#28"
    assert resolve.resolve_eu("gdpr 6.1") == gdpr + "#6.1"
    # a tail with trailing words is not a pinpoint -- the act root, never a
    # guessed article
    assert resolve.resolve_eu("GDPR 2016 update") == gdpr


# --- CoE: treaty short name + article ---------------------------------------

def test_treaty_shortname_plus_article():
    # "EKMR 6" means the convention's article 6 (/coe/005#A6), not 6 § of the
    # incorporation act 1994:1219 -- an anchor that does not exist (K4)
    ekmr = "https://lagen.nu/coe/005"
    assert resolve.resolve_treaty("EKMR 6") == ekmr + "#A6"
    assert resolve.resolve_treaty("EKMR 6.3") == ekmr + "#A6P3"
    assert resolve.resolve_treaty("Europakonventionen artikel 6") == ekmr + "#A6"


def test_bare_treaty_name_stays_with_the_incorporation_act():
    # without a pinpoint the treaty resolver stays silent; the SFS resolver
    # keeps sending "EKMR" to the Swedish incorporation act
    assert resolve.resolve_treaty("EKMR") is None
    hits = resolve.resolve("EKMR")
    assert [h["uri"] for h in hits] == ["https://lagen.nu/1994:1219"]


def test_treaty_article_outranks_the_sfs_reading():
    hits = resolve.resolve("EKMR 6")
    assert hits[0] == {"uri": "https://lagen.nu/coe/005#A6", "source": "coe"}


def test_eu_unknown_does_not_resolve():
    assert resolve.resolve_eu("förordningen om något") is None


def test_eu_abbr_and_label_resolve_to_same_act():
    # namedacts.json splits acronym (abbr) from the Swedish short names (label)
    # like namedlaws.json; both must reach the same CELEX. Since d216ecc1 that
    # includes acts whose short title also lives in the official title's
    # parenthesis (GDPR) -- the labels are listed explicitly so the citation
    # engine can link them in running text.
    dora = "https://lagen.nu/celex/32022R2554"
    assert resolve.resolve_eu("DORA") == dora                 # abbr
    assert resolve.resolve_eu("DORA-förordningen") == dora    # label
    assert resolve.resolve_eu("DORA art 5") == dora + "#5"    # abbr + article
    gdpr = "https://lagen.nu/celex/32016R0679"
    assert resolve.resolve_eu("GDPR") == gdpr                 # abbr
    assert resolve.resolve_eu("dataskyddsförordningen") == gdpr  # label


# --- CJEU: case number -------------------------------------------------------

def test_ecj_case_number():
    celex = "https://lagen.nu/celex/62024CJ0199"
    assert resolve.resolve_ecj("C-199/24") == celex
    assert resolve.resolve_ecj("mål C-199/24") == celex
    assert resolve.resolve_ecj("Case C-199/24") == celex
    assert resolve.resolve_ecj("C‑199/24") == celex  # non-breaking hyphen


def test_ecj_unknown_does_not_resolve():
    assert resolve.resolve_ecj("not a citation") is None


# --- DV: case nickname ------------------------------------------------------

def test_dv_case_nickname():
    assert (resolve.resolve_dv("Instagrambilden")
            == "https://lagen.nu/dom/nja/2020s273")
    assert (resolve.resolve_dv("instagrambilden")
            == "https://lagen.nu/dom/nja/2020s273")


def test_dv_unknown_nickname_does_not_resolve():
    assert resolve.resolve_dv("Inget riktigt rättsfall") is None


def test_case_name_in_quotes_with_a_paragraph():
    # GitHub #111: the way a court writes it
    uri = "https://lagen.nu/dom/nja/2018s574"
    assert resolve.resolve_dv("”Brevinkastet”") == uri
    for q in ("”Brevinkastet” p. 37", "Brevinkastet p. 37", "NJA 2018 s. 574 p. 37"):
        assert resolve.resolve(q) == [{"uri": uri + "#P37", "source": "dv"}]
    # a page range is still no citation, with a paragraph or without
    assert resolve.resolve("NJA 2018 s. 574-576 p. 37") == []


# --- the unified entry point -----------------------------------------------

def test_resolve_dispatches_and_tags_source():
    assert resolve.resolve("avtalslagen 36") == [
        {"uri": "https://lagen.nu/1915:218#P36", "source": "sfs"}]
    assert resolve.resolve("GDPR art 32") == [
        {"uri": "https://lagen.nu/celex/32016R0679#32", "source": "eurlex"}]
    assert resolve.resolve("C-199/24") == [
        {"uri": "https://lagen.nu/celex/62024CJ0199", "source": "eurlex"}]
    assert resolve.resolve("Instagrambilden") == [
        {"uri": "https://lagen.nu/dom/nja/2020s273", "source": "dv"}]


def test_resolve_empty_is_empty():
    assert resolve.resolve("") == []
    assert resolve.resolve("   ") == []


def test_resolve_shared_treaty_name():
    assert {hit["uri"] for hit in resolve.resolve("Geneva Conventions")} == {
        "https://lagen.nu/icrc/365", "https://lagen.nu/icrc/370",
        "https://lagen.nu/icrc/375", "https://lagen.nu/icrc/380"}


@pytest.mark.parametrize("query", [
    "12 kap. 1 § FFFS 2020:1", "12 kap. 1 § i FFFS 2020:1",
    "FFFS 2020:1 12:1", "FFFS 2020:1 12 kap. 1 §",
])
def test_resolve_regulation_pinpoints(query):
    assert resolve.resolve(query) == [
        {"uri": "https://lagen.nu/fffs/2020:1#K12P1", "source": "foreskrift"}]


@pytest.mark.parametrize("path,source", [
    ("1962:700#K3P1", "sfs"), ("dom/hfd/2025:1", "dv"),
    ("celex/32016R0679#32", "eurlex"), ("icrc/585#A6", "icrc"),
    ("untc/I-27531#A24", "untc"), ("dom/echr/001-58257", "hudoc"),
    ("fffs/2020:1", "foreskrift"),
])
def test_resolve_canonical_uri(path, source):
    uri = "https://lagen.nu/" + path
    assert resolve.resolve(uri) == [{"uri": uri, "source": source}]


# --- the named-rättsfall PDF row parser (pure, over laid-out text) ----------

# a faithful slice of `pdftotext -layout` output: title, column header, then
# rows -- a plain one, a roman-numeral split, a modern row with a mål-nr column,
# and an unassigned-page ("s. xxx") row that must carry no URI.
SAMPLE = """\
       NAMNGIVNA RÄTTSFALL FRÅN HÖGSTA DOMSTOLEN
                A                                   B                    C
1    NJA             NAMN                                       MÅL NR
2    1874 s. 115     Vägstenarna
1080 2020 s. 273     Instagrambilden
23   1945 s. 440 I   Lustjakten Itaka
1588 2025 s. xxx     Minnesstunderna                                T 5499-24
"""


def test_namedcases_parse_rows_skips_title_and_header():
    rows = namedcases.parse_rows(SAMPLE)
    assert [r["namn"] for r in rows] == [
        "Vägstenarna", "Instagrambilden", "Lustjakten Itaka", "Minnesstunderna"]


def test_namedcases_parse_rows_mints_uri_from_referat():
    rows = {r["namn"]: r for r in namedcases.parse_rows(SAMPLE)}
    assert rows["Instagrambilden"]["referat"] == "NJA 2020 s. 273"
    assert rows["Instagrambilden"]["uri"] == "https://lagen.nu/dom/nja/2020s273"
    # the roman-numeral volume is kept in the referat
    assert rows["Lustjakten Itaka"]["referat"] == "NJA 1945 s. 440 I"


def test_namedcases_parse_rows_reads_malnr_column():
    rows = {r["namn"]: r for r in namedcases.parse_rows(SAMPLE)}
    assert rows["Minnesstunderna"]["malnr"] == "T 5499-24"


def test_namedcases_unassigned_page_has_no_uri():
    # "s. xxx": the NJA page isn't set yet, so there's no canonical URI to mint
    rows = {r["namn"]: r for r in namedcases.parse_rows(SAMPLE)}
    assert rows["Minnesstunderna"]["uri"] is None
