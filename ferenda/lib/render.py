"""Site assembly: the corpus-wide half of the `generate` phase.

Individual document pages are rendered by their own source
(``<source>/render.py``, dispatched through the registry `generate_site`
receives); what remains here is everything that spans sources and so belongs to
no one of them:

  * the frontpage, the folkrätt and EU-rätt landings and their cross-source axes;
  * the faceted browse tree, generated as a client of the REST API so the static
    pages and the API cannot drift;
  * the Atom feed pages and the shipped static chrome;
  * ``generate_site`` -- the render driver: freshness planning against the
    caller's manifest, then the pages themselves across a process pool.

The page kit every renderer stands on (``Site``, the node walk, the rail, the
page shell) lives in ``lib/page.py``; this module builds on it.
"""
import functools
import hashlib
import json
import re
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote

from markupsafe import Markup

from . import (
    catalog,
    coe,
    compress,
    datasets,
    facets,
    facsimile,
    feeds,
    inbound,
    labels,
    layout,
    restartguard,
    util,
)
from .page import (
    BRAND,
    Site,
    doc_relpath,
    grafik_version,
    href,
    page,
    page_context,
    site_cross_digests,
)
from .tpl import ENV

# the browser-facing static chrome (stylesheet, client scripts, robots.txt),
# shipped verbatim by render_aggregates -- real .css/.js files rather than
# embedded strings, so editors and linters see them as what they are
ASSETS = Path(__file__).parent / "assets"


LISTS = ENV.get_template("listings.html").module


def _render_search_page():
    """Static shell for the complete, API-backed result list at ``/sok/``."""
    return ENV.get_template("sok.html").render(page_context(
        "Sök", "Sök", "", solo=True))


def _render_admin_page():
    """Static shell for the editor login at ``/admin/``. The sign-in affordance
    lives here, not in the masthead -- editor.js mounts the credential form (or,
    when a session is already live, the logout control) into ``[data-admin-login]``,
    so an anonymous reader's chrome carries no login link."""
    return ENV.get_template("admin.html").render(page_context(
        "Logga in", "Admin", "", solo=True, eyebrow="Redaktörsinloggning"))


# A förarbete feed is named for its document type: "Alla propositioner". The type
# is the browse bucket -- `facets` names it ("Propositioner"), and a feed line is
# a sentence, so the initial drops to lower case. An abbreviation is not a word
# and keeps its printed form, which is what this table holds (and all it holds:
# every other type derives).
_FEED_ABBREVIATED = {"sou": "Alla SOU", "ds": "Alla Ds", "so": "Alla SÖ"}


def _all_label(bucket):
    return _FEED_ABBREVIATED.get(bucket["key"]) or (
        "Alla " + bucket["label"][:1].lower() + bucket["label"][1:])


def _feed_index_groups(con):
    """The legacy all-feeds directory, reshaped from the current catalog.

    The förarbete types, the avg organs and the rs myndigheter -- their names and
    their order both -- come from `facets.SCHEMES`, the one place a bucket of any
    of those three sources is named (the browse tree and the /myndigheter landing
    read the same table). Restating them here is what let this page call 24 803
    betänkanden "Alla bet" and Justitieombudsmannen "Riksdagens ombudsmän"."""
    # Every unfiltered entry is named by `feeds.DATASETS`, which owns the
    # dataset titles; only the *filtered* labels are composed here, from the
    # facet schemes. Restating a dataset title here would be a second copy to
    # drift, which is what "Alla bet" and "Riksdagens ombudsmän" were.
    groups = [("Nyheter", [("Nyheter om webbtjänsten", "sitenews", {})])]
    groups.append(("Lagar", [
        ("Alla förordningar", "sfs", {"rdf_type": "type/forordning"}),
        ("Alla lagar", "sfs", {"rdf_type": "type/lag"}),
        (feeds.BY_ALIAS["sfs"].title, "sfs", {}),
    ]))

    dv = []
    if catalog.document_count(con, "dv"):
        tree = facets.tree(con, "dv")
        dv = [("Rättsfall från %s" % bucket["label"], "dv",
               {"rpubl_rattsfallspublikation": bucket["key"]})
              for bucket in tree["buckets"]]
    dv.append((feeds.BY_ALIAS["dv"].title, "dv", {}))
    dv.append((feeds.BY_ALIAS["kkvdomar"].title, "kkvdomar", {}))
    groups.append(("Rättsfall", dv))

    fa = [(_all_label(bucket), "forarbeten", {"rdf_type": "type/" + bucket["key"]})
          for bucket in facets.tree(con, "forarbete")["buckets"]]
    fa.append((feeds.BY_ALIAS["forarbeten"].title, "forarbeten", {}))
    groups.append(("Förarbeten", fa))

    publishers = [("Författningar utgivna av %s" % label, "myndfs",
                   {"dcterms_publisher": "publisher/" + slug})
                  for slug, label, _count in feeds.publisher_options(con)]
    publishers.append((feeds.BY_ALIAS["myndfs"].title, "myndfs", {}))
    groups.append(("Föreskrifter", publishers))

    praxis = [("Dokument publicerade av %s" % bucket["label"], "myndprax",
               {"dcterms_publisher": "publisher/" + bucket["key"]})
              for bucket in facets.tree(con, "avg")["buckets"]]
    praxis.append((feeds.BY_ALIAS["myndprax"].title, "myndprax", {}))
    groups.append(("Praxis", praxis))

    stallningstaganden = [
        ("Ställningstaganden publicerade av %s" % bucket["label"], "myndrs",
         {"dcterms_publisher": "publisher/" + bucket["key"]})
        for bucket in facets.tree(con, "rs")["buckets"]]
    stallningstaganden.append(
        (feeds.BY_ALIAS["myndrs"].title, "myndrs", {}))
    groups.append(("Rättsliga ställningstaganden", stallningstaganden))

    groups.append(("EU-rätt", [(feeds.BY_ALIAS[alias].title, alias, {})
                               for alias in ("eurlex", "euvagledning")]))
    # the folkrätt sources have no filtered feeds -- each is just its own feed,
    # in the order the folkrätt landing introduces them
    groups.append(("Folkrätt",
                   [(feeds.BY_SOURCE[source].title, feeds.BY_SOURCE[source].alias, {})
                    for source in FOLKRATT_SOURCES]))
    groups.append(("Begrepp", [(feeds.BY_ALIAS["keyword"].title, "keyword", {})]))
    return groups


def _render_feed_index(con):
    groups = [
        {"heading": heading,
         "links": [{"atom": feeds.feed_url(alias, atom=True,
                                           params=params).removeprefix(feeds.BASE),
                    "html": feeds.feed_url(alias,
                                           params=params).removeprefix(feeds.BASE),
                    "label": label}
                   for label, alias, params in items]}
        for heading, items in _feed_index_groups(con)]
    return page("Alla nyhetsflöden", "Nyheter", "",
                LISTS.feed_index_body(feeds.nav(feeds.INDEX_ALIAS), groups), solo=True,
                body_class=" browse")


# the sources whose pages carry inline-editable content. A logged-in user edits
# the *commentary* (kommentar rail) on a host act's node -- the official body text
# stays read-only -- so the editable ref is the host's `annotates` basefile: the
# uri's local part, bar eurlex's `celex/` prefix (the bare CELEX the
# commentary frontmatter keys on). A concept page edits its own body.
KOMMENTAR_HOSTS = ("sfs", "eurlex", "foreskrift", "forarbete")


def edit_meta(kind, ref, uri, source="", basefile=""):
    """The `<meta>` that tells editor.js what a page is and which markdown region
    an edit maps to. `source`/`basefile` additionally name the document's own
    identity when it is patchable (see lib.patch), so the editor can offer a
    "patch source" button beside the commentary one. Empty string disables editing
    on the page. Kept a plain string (not a page-shell param) so it can be injected
    uniformly into every renderer's output, including the editorial-site renderer."""
    return ('<meta name="lagen-doc" data-kind="%s" data-ref="%s" '
            'data-source="%s" data-basefile="%s" content="%s">'
            % (escape(kind), escape(ref), escape(source), escape(basefile),
               escape(uri)))


def _document_edit_meta(source, art):
    uri = art["uri"]
    if source in KOMMENTAR_HOSTS:
        local = catalog.local(uri)
        ref = local[len("celex/"):] if local.startswith("celex/") else local
        # the host act's own basefile is `ref`; every KOMMENTAR_HOSTS source is
        # patchable, so pass its identity through for the patch-source button
        return edit_meta("kommentar", ref, uri, source=source, basefile=ref)
    if source == "begrepp":
        return edit_meta("begrepp", art["title"], uri)
    return ""                            # dv / avg pages host no editable content


def _render_myndigheter(con):
    """The /myndigheter/ landing (T1): what förvaltningsmyndigheterna produce
    -- föreskrifter, avgöranden and rättsliga ställningstaganden -- introduced
    side by side, each linking into its own browse tree. The masthead's
    Myndigheter entry lands here."""
    fs = facets.tree(con, "foreskrift")
    body = LISTS.myndigheter_body(
        {"count": sum(b["count"] for b in fs["buckets"]),
         "series": len(fs["buckets"])},
        _myndighet_buckets(con, "avg"), _myndighet_buckets(con, "rs"))
    return page("Myndigheter", "Myndigheter", "", body, solo=True,
                eyebrow="Föreskrifter, avgöranden och ställningstaganden")


def _myndighet_buckets(con, source):
    """A source's top-level buckets as (label, browse url, count) -- the organ
    for avg, the myndighet for rs."""
    return [(b["label"], browse_url(source, [b["slug"]]), b["count"])
            for b in facets.tree(con, source)["buckets"]]


def render_document(art, source, site, renderers):
    """One document's page. `renderers` maps a source key to that source's own
    `render(art, site) -> str` (its `Source.render` field) -- lib cannot import a
    source, so the registry is composed by the caller and handed in. A source
    with no entry is a programming error, not a document to skip: the index
    access raises (rule:fail-fast).

    kommentar is deliberately absent -- it is an annotation rendered into
    statute rails (generate_site skips it), not a page of its own."""
    html = renderers[source](art, site)
    meta = _document_edit_meta(source, art)
    alias = feeds.alias_for_source(source)
    discovery = ('<link rel="alternate" type="application/atom+xml" '
                 'href="/dataset/%s/feed.atom">' % alias) if alias else ""
    # injected right before </head> (PAGE has exactly one) rather than threaded
    # through every per-source renderer's page() call
    return html.replace("</head>", discovery + meta + "</head>", 1)


# --------------------------------------------------------------------------
# frontpage
# --------------------------------------------------------------------------

# the document types, in the order they appear on the frontpage, with their
# Swedish collection labels. dv's documents (and so its browse index) live under
# /dom/, lagen.nu's grammar; every other source browses under its own name.
# kommentar is an annotation layer shown in the rail (no page tree), so it is
# not a browsable source on the frontpage
SOURCE_ORDER = ("sfs", "dv", "hudoc", "forarbete", "foreskrift",
                "avg", "rs",
                "eurlex", "guidance", "coe", "icrc", "untc",
                "icc", "icj", "begrepp")
# the reader-facing source names, defined once in `facets` (which this module
# imports; the reverse would cycle) and re-exported here under the name the
# render layer has always used
SOURCE_LABEL = facets.SOURCE_LABELS
# the international-law sources share one masthead entry and one landing page
# (/folkratt/): a bespoke alphabetical treaty listing (coe) beside the faceted
# case browse (hudoc), which relocates under /folkratt/hudoc/. coe has no faceted
# browse tree of its own -- its whole listing lives on the landing page.
FOLKRATT_SOURCES = ("hudoc", "coe", "icrc", "untc", "icc", "icj")
FOLKRATT_LABEL = "Folkrätt"
# edpb browses under the EU-rätt masthead entry it shares with eurlex, the way
# hudoc browses under folkrätt: the guidance belongs beside the rättsakt it
# interprets, and has no address of its own to justify
BROWSE_DIR = {"dv": "dom", "hudoc": "folkratt/hudoc",
              "guidance": "eurlex/vagledning"}


def browse_dir(source):
    return BROWSE_DIR.get(source, source)


def _most_cited(con, source):
    """The 25 most-referenced documents of a source as ranked-list <li>s (the
    highlight reels on the frontpage), or '' if the source is empty."""
    rows = con.execute(
        "SELECT d.uri, COALESCE(d.title, d.label), COUNT(DISTINCT l.from_uri) c "
        "FROM links l JOIN documents d ON d.uri = l.to_root "
        "WHERE d.source = ? AND l.from_uri <> l.to_root "
        "GROUP BY l.to_root ORDER BY c DESC LIMIT 25", (source,)).fetchall()
    return [{"href": href(u), "label": t, "count": c} for u, t, c in rows]


def _index_rows(n):
    """The frontpage source rows as (route, label, count): each browsable source
    in SOURCE_ORDER, but the international-law sources collapsed into one
    'Folkrätt' row (their combined count, linking to the shared landing) at the
    position of the first one present."""
    seen = False
    for s in SOURCE_ORDER:
        if s in FOLKRATT_SOURCES:
            if seen:
                continue
            seen = True
            total = sum(n.get(x, 0) for x in FOLKRATT_SOURCES)
            if total:
                yield "/folkratt/", FOLKRATT_LABEL, total
        elif n.get(s):
            # a tree that lists another source's documents counts them too
            yield ("/%s/" % browse_dir(s), SOURCE_LABEL.get(s, s),
                   sum(n.get(m, 0) for m in facets.BROWSE_MEMBERS.get(s, (s,))))


def _render_index(con):
    n = {s: c for s, c in catalog.counts(con).items() if s != "kommentar"}
    # key "entries", not "items": on a dict, Jinja's attribute lookup finds
    # dict.items (the method) before the key
    cols = [{"heading": heading, "entries": entries}
            for source, heading in (("sfs", "Mest hänvisade författningar"),
                                    ("dv", "Mest hänvisade rättsfall"))
            if (entries := _most_cited(con, source))]
    body = LISTS.index_body(sum(n.values()), sum(1 for s in n if n[s]),
                             list(_index_rows(n)), cols)
    return page("lagen.nu", "Start", "", body, title_html=BRAND,
                eyebrow="Sveriges lagar, med kontext", solo=True, mark=True,
                description="Sveriges lagar, med kontext")


# --------------------------------------------------------------------------
# the international-law (folkrätt) landing at /folkratt/: a bespoke page, not a
# faceted browse. The Council-of-Europe treaties are listed alphabetically by
# their significant title (the SFS listing convention), each with its amending
# protocols nested beneath it, split into a curated central set (the treaties
# named in coe/data/names.json) and the rest A-Z. The European Court of Human
# Rights sits beside them as links into its own faceted browse (relocated under
# /folkratt/hudoc/) plus a most-cited reel.
# --------------------------------------------------------------------------

def _ext_number(uri):
    return uri.rsplit("/", 1)[-1]                 # '…/coe/005' -> '005'


def _treaty_rows(con, source):
    """The catalogued treaties of a folkrätt source as the row dicts the two
    listings build from (number parsed off the uri, title/kind/date/identifier,
    plus the artifact path for a listing that needs a field the catalog omits)."""
    return [{"uri": uri, "number": _ext_number(uri), "kind": kind,
             "title": title, "identifier": label, "date": doc_date, "path": path}
            for uri, _src, kind, label, title, _url, path, _display, doc_date,
                _sid, _stitle, _desc, _upphavande
            in catalog.facet_documents(con, source)]


def _treaty_parenthetical(row, named, reference):
    """The subdued gloss after a treaty title: its informal Swedish name and
    acronym where registered, then always the given reference --
    'Europakonventionen, EKMR, ETS No. 005', or just 'ICRC 195'."""
    entry = named.get(row["number"]) or {}
    parts = []
    if entry.get("label"):
        name = labels.primary(entry["label"])
        parts.append(name[:1].upper() + name[1:])
    if entry.get("abbr"):
        parts.append(labels.primary(entry["abbr"]))
    parts.append(reference)
    return ", ".join(parts)


def _coe_sort_key(title):
    return coe.significant_title(title)[1].lower()


def _coe_nest(rows):
    """Group Council-of-Europe rows into top-level instruments each carrying its
    amending protocols. A protocol whose parent name (parsed from its title)
    prefix-matches a convention in the corpus nests under it; one that matches
    nothing (a protocol to a protocol, or a parent outside the corpus) stands as
    its own top-level entry. Returns (top_level_rows, {parent_number: [protocol
    rows]}), both ordered for display."""
    conventions = [r for r in rows if r["kind"] != "protocol"]
    # longest title first so a protocol's parent name matches the most specific
    # convention it starts with, not a shorter convention that shares a prefix
    by_title = sorted(conventions, key=lambda r: -len(r["title"]))
    children, orphans = {}, []
    for r in rows:
        if r["kind"] != "protocol":
            continue
        reference = coe.protocol_reference(r["title"])
        parent = next((c for c in by_title if reference
                       and reference.lower().startswith(c["title"].lower())), None)
        if parent:
            children.setdefault(parent["number"], []).append(r)
        else:
            orphans.append(r)
    for kids in children.values():
        kids.sort(key=lambda r: (r["date"] or "", r["number"]))
    top = sorted(conventions + orphans, key=lambda r: _coe_sort_key(r["title"]))
    return top, children


def _coe_entry(row, named, children):
    """One COE instrument as the nested dict listings.coe_entry renders
    (recursively -- the protocols under their convention)."""
    pre, key = coe.significant_title(row["title"])
    return {"url": href(row["uri"]), "pre": pre, "key": key or row["title"],
            "ref": _treaty_parenthetical(row, named, row["identifier"]),
            "children": [_coe_entry(k, named, children)
                         for k in children.get(row["number"], [])]}


def _coe_listing(con):
    """The Council-of-Europe half of the folkrätt page: the central treaties, then
    every other instrument A-Z, protocols nested. '' when the corpus has none."""
    rows = _treaty_rows(con, "coe")
    if not rows:
        return ""
    named = labels.treaty_names(datasets.COE_NAMES)
    top, children = _coe_nest(rows)
    groups = Markup("").join(
        LISTS.folkratt_group(heading, Markup("").join(
            LISTS.coe_entry(_coe_entry(r, named, children)) for r in members))
        for heading, members in (
            ("Centrala fördrag", [r for r in top if r["number"] in named]),
            ("Övriga fördrag", [r for r in top if r["number"] not in named]))
        if members)
    return LISTS.folkratt_section("coe", "Europarådet", groups)


def _icrc_entry(row, named):
    # a flat entry (icrc has no protocol nesting): the full title, then the gloss
    # closing on the ICRC treaty number rather than an ETS/CETS reference
    return LISTS.treaty_li(
        href(row["uri"]), row["title"],
        _treaty_parenthetical(row, named, "ICRC %s" % row["number"]))


# the ICRC's own field_treaty_topics taxonomy, in display order, mapped to the
# Swedish headings that carve the non-central instruments into a browsable index
# (the last entry is the catch-all: its topic plus any unmapped/absent topic).
ICRC_TOPIC_GROUPS = (
    ("Methods and Means of Warfare", "Stridsmetoder och stridsmedel"),
    ("Naval and Air Warfare", "Sjö- och luftkrigföring"),
    ("Victims of Armed Conflicts", "Skydd av krigets offer"),
    ("Cultural Property", "Skydd av kulturegendom"),
    ("Criminal Repression", "Straffrättsligt ansvar"),
    ("Other treaties relating to IHL", "Övriga fördrag"),
)


def _icrc_topic(root, path):
    """The primary ICRC subject a treaty files under -- the first of its
    field_treaty_topics, read from the artifact the catalog omits it from
    (`root` is `catalog.data_root(con)`, so the stored relative path resolves)."""
    topics = catalog.load_artifact(root, path).get("metadata", {}).get("topics") or []
    return topics[0] if topics else None


# shared folkrätt-listing emitters: every treaty/decision source renders its
# groups the same way (a <h3> subject/type heading over a treaty <ul>, wrapped in
# a source <section>), so the HTML lives here once and each listing supplies only
# its bucketing and its per-row `entry` renderer.
def _folkratt_group(heading, members, entry):
    return LISTS.folkratt_group(heading,
                                 Markup("").join(entry(r) for r in members))


def _folkratt_section(anchor, title, groups):
    body = Markup("").join(group for group in groups if group)
    return LISTS.folkratt_section(anchor, title, body) if body else ""


def _grouped_listing(anchor, title, rows, group_of, headings, entry, reverse=False):
    """A folkrätt listing bucketed by `group_of`, headed by the `headings` in
    their order then any trailing bucket, each group sorted by (date, title). ''
    when the source has no rows. The two flat sources (untc, icc) share this whole
    body; icrc keeps its own (a central group + orphan-folded topic index)."""
    if not rows:
        return ""
    by_group = {}
    for row in rows:
        by_group.setdefault(group_of(row), []).append(row)
    order = list(headings) + [key for key in by_group if key not in headings]
    groups = []
    for key in order:
        members = sorted(by_group.get(key, []),
                         key=lambda r: (r["date"] or "", r["title"].lower()),
                         reverse=reverse)
        if members:
            groups.append(_folkratt_group(headings.get(key, key), members, entry))
    return _folkratt_section(anchor, title, groups)


def _icrc_listing(con):
    """The ICRC half of the folkrätt page: the central Geneva-law instruments
    first, then the rest carved into a subject index by the ICRC topic taxonomy,
    each group chronological. '' when the corpus has none."""
    rows = _treaty_rows(con, "icrc")
    if not rows:
        return ""
    named = labels.treaty_names(datasets.ICRC_NAMES)
    root = catalog.data_root(con)
    entry = lambda row: _icrc_entry(row, named)
    central = sorted((r for r in rows if r["number"] in named),
                     key=lambda r: int(re.sub(r"\D", "", r["number"]) or 0))
    by_topic = {}
    for row in rows:
        if row["number"] not in named:
            by_topic.setdefault(_icrc_topic(root, row["path"]), []).append(row)
    known = {topic for topic, _heading in ICRC_TOPIC_GROUPS}
    orphans = [row for topic, group in by_topic.items() if topic not in known
               for row in group]
    groups = []
    if central:
        groups.append(_folkratt_group("Genèvekonventionerna och tilläggsprotokollen",
                                      central, entry))
    for topic, heading in ICRC_TOPIC_GROUPS:
        members = by_topic.get(topic, [])
        if topic == ICRC_TOPIC_GROUPS[-1][0]:        # the catch-all absorbs orphans
            members = members + orphans
        if members:
            members = sorted(members, key=lambda r: (r["date"] or "", r["title"].lower()))
            groups.append(_folkratt_group(heading, members, entry))
    return _folkratt_section("icrc", "Internationell humanitär rätt (ICRC)", groups)


@functools.lru_cache(maxsize=1)
def _untc_curated():
    """The curated UN Treaty Collection list as {UNTS number: entry} -- the
    Swedish name/acronym and subject group the catalog does not carry. Keyed on
    the UNTS registration because that is what the catalog row's `number`
    carries, the identity `untc` mints its URIs from. Cached: the folkrätt page
    rebuilds often (as with `labels.treaty_names`)."""
    return {t["unts"]: t
            for t in json.loads(datasets.UNTC_TREATIES.read_text("utf-8"))["treaties"]}


# the subject groups the UN instruments file under, in display order (any group
# not listed here trails, so a new curated group needs no code change)
UNTC_GROUP_ORDER = ("Traktaträtt och havsrätt", "Mänskliga rättigheter",
                    "Flyktingrätt")


def _untc_entry(row, curated):
    entry = curated.get(row["number"]) or {}
    named = {row["number"]: {"label": entry.get("sv"), "abbr": entry.get("abbr")}}
    return LISTS.treaty_li(
        href(row["uri"]), row["title"],
        # the UNTS registration, which is what the treaty is filed and cited
        # under; the MTDSG chapter id is a depositary detail and lives on the
        # treaty's own page
        _treaty_parenthetical(row, named, "UNTS %s" % row["number"]))


def _untc_listing(con):
    """The UN half of the folkrätt page: the curated instruments grouped by
    subject (law of treaties/sea, human rights, refugees), each chronological."""
    curated = _untc_curated()
    return _grouped_listing(
        "untc", "Förenta nationerna (FN)", _treaty_rows(con, "untc"),
        lambda row: (curated.get(row["number"]) or {}).get("group") or "Övriga",
        {group: group for group in UNTC_GROUP_ORDER},
        lambda row: _untc_entry(row, curated))


@functools.lru_cache(maxsize=1)
def _icc_types():
    """The curated ICC decision kinds -> Swedish heading, in display order (the
    catalog does not carry the label). Cached (the folkrätt page rebuilds often)."""
    return {t["kind"]: t["label"]
            for t in json.loads(datasets.ICC_DECISION_TYPES.read_text("utf-8"))["types"]}


def _case_entry(row):
    """One case-law row on the folkrätt landing: the case name over its citing
    form and date. Shared by the two international courts -- they list the same
    three columns, and two copies of it drifted apart the day the second was
    written (rule:second-use-goes-to-lib)."""
    return LISTS.treaty_li(
        href(row["uri"]), row["title"] or row["identifier"],
        ", ".join(part for part in (row["identifier"], row["date"]) if part))


def _icc_listing(con):
    """The ICC half of the folkrätt page: the substantive decisions grouped by
    Rome-Statute decision type, each group newest first."""
    return _grouped_listing(
        "icc", "Internationella brottmålsdomstolen (ICC)", _treaty_rows(con, "icc"),
        lambda row: row["kind"], _icc_types(), _case_entry, reverse=True)


def _icj_listing(con):
    """The ICJ half of the folkrätt page: the Court's decisions grouped by kind,
    each group newest first."""
    return _grouped_listing(
        "icj", "Internationella domstolen (ICJ)", _treaty_rows(con, "icj"),
        lambda row: row["kind"], facets.scheme_kind_labels("icj"), _case_entry,
        reverse=True)


def _hudoc_section(con):
    """The European Court of Human Rights half of the landing: the most-cited reel
    and a link into the case browse. Doc-type navigation lives in the shared
    top-level selector, so this no longer repeats the facet links. '' when empty."""
    if not catalog.document_count(con, "hudoc"):
        return ""
    return LISTS.hudoc_section(_most_cited(con, "hudoc"))


# A cross-source selector is a list of ``(axis heading, entries)`` groups, each
# entry ``(id, label, url, count)``. It rides full-width above a browse listing
# (and above the folkrätt landing), so a reader switches between the families a
# masthead entry covers from anywhere -- and because it already carries the
# source's own primary axis, the browse rail beside it does not repeat it.


# the shared "Dokumenttyp" selector carried by every folkrätt aggregate page (the
# landing and the hudoc browse leaves). Entries: the Council-of-Europe treaties as
# one "Fördrag" bucket (protocols nest under their convention, not as a sibling
# type) plus each HUDOC case type (currently only "Domar"). Data-driven, so a new
# case type or the later UN/ICJ sources extend it without a code change.
def folkratt_axis(con):
    n = catalog.counts(con)
    entries = []
    if n.get("coe"):
        entries.append(("coe", "Fördrag", "/folkratt/#coe", n["coe"]))
    if n.get("icrc"):
        entries.append(("icrc", "IHL-fördrag", "/folkratt/#icrc", n["icrc"]))
    if n.get("untc"):
        entries.append(("untc", "FN-fördrag", "/folkratt/#untc", n["untc"]))
    if n.get("icc"):
        entries.append(("icc", "ICC-avgöranden", "/folkratt/#icc", n["icc"]))
    if n.get("icj"):
        entries.append(("icj", "ICJ-avgöranden", "/folkratt/#icj", n["icj"]))
    if n.get("hudoc"):
        for b in facets.tree(con, "hudoc")["buckets"]:
            entries.append(("hudoc:" + b["slug"], b["label"],
                            browse_url("hudoc", [b["slug"]]), b["count"]))
    return [("Dokumenttyp", entries)]


def cross_nav(groups, active_id):
    return LISTS.top_axis_nav(groups, active_id)


# the shared selector carried by every EU-rätt browse page, so a reader switches
# between the rättsakter and the guidance written *about* them from anywhere. The
# EDPB's riktlinjer and rekommendationer have no CELEX and are not rättsakter,
# which is why they are a source of their own rather than an eurlex doctype --
# but they belong beside the förordning they interpret, which is what this
# selector is for (the folkrätt landing's selector, second use).
#
# One row of document types: the seven kinds of rättsakt, then the guidance as
# one entry. Whose guidance a listing holds is the next choice, made in the
# rail (the Utgivare axis) and said by the page heading -- a listing of
# riktlinjer is the EDPB's, and a reader who cannot see whose document it is
# has no way to weigh it. The row used to spell that out by listing the twelve
# issuing bodies as a second banner group, which put half a screen of agency
# names above every EU-rätt page.
#
# The guidance entry does not take SOURCE_LABEL: that names the source by what
# most of it is ("EU-vägledning", which is what the frontpage row wants),
# while this entry stands over every body's every series.
GUIDANCE_AXIS_LABEL = "EU-organens vägledningar"


def eurlex_axis(con):
    entries = ([("eurlex:%s" % bucket["slug"], bucket["label"],
                 browse_url("eurlex", [bucket["slug"]]), bucket["count"])
                for bucket in facets.tree(con, "eurlex")["buckets"]]
               if catalog.document_count(con, "eurlex") else [])
    guidance = catalog.document_count(con, "guidance")
    if guidance:
        entries.append(("guidance", GUIDANCE_AXIS_LABEL,
                        browse_url("guidance", []), guidance))
    return [("Dokumenttyp", entries)] if entries else []


def render_folkratt(con):
    body = Markup("").join(
        part for part in (_coe_listing(con), _icrc_listing(con),
                          _untc_listing(con), _icc_listing(con),
                          _icj_listing(con), _hudoc_section(con)) if part)
    if body:
        body = cross_nav(folkratt_axis(con), "coe") + body
    return page("Folkrätt", "Folkrätt", "", body or LISTS.empty(),
                eyebrow="Internationell rätt och mänskliga rättigheter", solo=True)


def browse_url(source, slugs):
    """Absolute URL of a browse bucket page (a directory, trailing slash)."""
    return "/" + "/".join([browse_dir(source), *slugs]) + "/"


# per-worker render state, set once per process by _render_init -- the catalog
# connection and Site can't cross the ProcessPool fork, so each worker builds its
# own once and renders many pages against it (mirrors build.run_action's pattern)
_RENDER: dict = {}

# a date-keyed lydelse page's uri tail (an EU consolidated wording); an SFS
# lydelse id is an SFS number and never matches
_RE_DATED_LYDELSE = re.compile(r"/konsolidering/(\d{4}-\d{2}-\d{2})$")


def _render_init(catalog_path, out_root, renderers):
    restartguard.protect_worker()
    con = catalog.connect(catalog_path)
    _RENDER.update(con=con, site=Site.from_catalog(con), out_root=Path(out_root),
                   renderers=renderers, data_root=catalog.data_root(con))


def _write_page(uri, source, path, title, site, out_root, renderers):
    """Render one document to its HTML file, returning True; or False (skipped)
    when its catalog row points at an artifact that has vanished -- a catalog that
    is transiently ahead of the artifact tree (a source re-parsed, dropping a
    document, but not yet re-related). A synthesized concept stub has no artifact
    on disk (empty path) and renders a shell whose content is its aggregated
    inbound; everything else loads its artifact."""
    try:
        art = (compress.read_json(path) if path
               else {"uri": uri, "type": source, "title": title})
    except FileNotFoundError:
        return False               # stale catalog row; run `lagen <source> relate`
    out = Path(out_root) / doc_relpath(uri)
    out.parent.mkdir(parents=True, exist_ok=True)
    compress.write_text(out, render_document(art, source, site, renderers))
    return True


def _write_inbound(con, data_root, uri):
    """Write this document's inbound-citation file beside its page (lib.inbound).

    Here, and not in a pass of its own, because generate is where the work is
    already free: the page in front of us is being rendered precisely because its
    citation relationships changed, and `catalog.DEP_INBOUND_COLUMNS` -- what its
    dependency digest covers -- is every column this file carries. A separate
    sweep would have to re-derive that, and a full one costs a corpus-wide pass
    over the 13.2M-row links table.
    """
    inbound.write(data_root, uri, inbound.citations(con, uri))


def _sync_inbound_tree(con, data_root, verbose):
    """Bring the whole inbound tree in line with the catalog. A full run only.

    Two things the per-page write above cannot do, because both are statements
    about documents it is never handed. (Counts measured 2026-08-07; the corpus
    grows nightly, so retest before reasoning from one.)

    **The corpus' gaps.** 756 105 citations -- 6.9% of the links -- land on one
    of 92 219 uris with no `documents` row, headed by PUL (1998:204) with 68 736
    of them. They get no page, so nothing renders them, and "who cites PUL" would
    go from an answer to silence. These are exactly the gaps
    `catalog.dangling_targets` exists to name. Re-derived whole each run: a
    dangling target has no page whose freshness could stand in for it.

    **Reaping.** `inbound.write` removes a file whose citations are gone, but
    only for a document something still renders. A document dropped from the
    corpus, or an uncatalogued target that stops being cited -- which is what
    *fixing* the citation extraction does to the mis-slugged begrepp uris -- is
    never visited again, and its file would serve the previous build's answer
    forever. A derived tree is only as trustworthy as its deletions, so the
    sweep is what earns `inbound.read`'s "absent means uncited".

    The pass costs ~35 s and ~39 MB over the whole corpus.
    """
    # every uri that should have a file: the catalogued documents (whose files
    # the page renders wrote, this run or a previous one) and the dangling
    # targets (written here). Catalogued first, and by path -- a dangling uri
    # whose slug collides with a catalogued one must not overwrite the real
    # document's file, the same collision `generate_site` warns about below.
    expected = {str(inbound.path(data_root, uri)) for (uri,) in
                con.execute("SELECT uri FROM documents")}

    targets = catalog.dangling_targets(con, catalog.BASE)
    # A `to_root` is a document uri by definition, and 24 of them are not:
    # `set_genomforande` writes `to_uri = directive + "#" + article`, and where
    # the recorded directive already carries an article fragment the split
    # leaves the fragment in the root (202 link rows, all uncatalogued). That is
    # a defect in the genomförande extraction, upstream of anything here; skip
    # them and say so rather than dying on a full build over 92 000 targets.
    malformed = [uri for (uri, _l, _c) in targets if "#" in uri]
    targets = [row[0] for row in targets if "#" not in row[0]]
    documents, written = len(expected), 0
    for i, uri in enumerate(targets):
        path = str(inbound.path(data_root, uri))
        if path not in expected:                 # never clobber a real document's
            expected.add(path)
            written += 1
            inbound.write(data_root, uri, inbound.citations(con, uri))
        if verbose and i % 500 == 0:
            util.status(i, len(targets), "inbound  uncatalogued targets")
    if verbose:
        util.status(len(targets), len(targets), "inbound  uncatalogued targets")
        sys.stderr.write("\n")

    reaped = 0
    expected.add(str(Path(data_root) / inbound.TREE / inbound.BUILT))
    for path in (Path(data_root) / inbound.TREE).rglob("*"):
        if path.is_file() and str(compress.logical(path)) not in expected:
            path.unlink()
            reaped += 1
    # last, so the marker means "the sweep above finished" and nothing else
    inbound.mark_built(data_root, documents, written)
    if verbose and reaped:
        sys.stderr.write("inbound: reaped %d file(s) for documents the corpus no "
                         "longer holds or no longer cites\n" % reaped)
    if malformed:
        sys.stderr.write(
            "warning: %d citation target(s) carry a fragment in their document "
            "uri and were skipped -- a genomförande row whose directive uri is "
            "already pinpointed (e.g. %s)\n" % (len(malformed), malformed[0]))


def _render_one(job):
    """ProcessPool entry point: render `job` (uri, source, path, title) against
    this worker's prebuilt Site, returning (uri, written)."""
    written = _write_page(*job, _RENDER["site"], _RENDER["out_root"],  # ty: ignore[too-many-positional-arguments]  # job is a 4-tuple; ty cannot see arity through *
                          _RENDER["renderers"])
    if written:
        _write_inbound(_RENDER["con"], _RENDER["data_root"], job[0])
    return job[0], written


@dataclass
class SitePlan:
    """What a generate run reads once and every source's render then uses:
    `prepare_site` builds it, `render_source` renders one source's pages from
    it, `finish_site` writes the corpus-wide pages and closes it.

    A page's freshness depends on other sources -- its dependency digest is its
    inbound and outbound links, from every source -- so the Site model and the
    digests are built once for the whole run, not once per source. The render
    then goes source by source, so a run reports each source's pages as parse
    does."""
    catalog_path: str
    out_root: Path
    renderers: dict
    con: Any
    root: Path
    rows: dict              # source -> [(uri, source, path, title, content_hash)]
    site: Any
    deps: dict
    cross: dict
    expired: set
    today: str
    full: bool              # no `only`/`source` scope: the corpus-wide pages too
    outs: dict = field(default_factory=dict)        # output relpath -> uri
    collisions: list = field(default_factory=list)  # (winner, dropped, relpath)
    skipped: list = field(default_factory=list)     # uris whose artifact vanished
    _pool: Any = None

    def pool(self, jobs):
        """The render workers, started on first use and kept for every later
        source: each worker builds its own Site from the catalog, which costs
        too much to repeat per source or to pay when nothing needs a render."""
        if self._pool is None:
            self._pool = ProcessPoolExecutor(
                max_workers=jobs, initializer=_render_init,
                initargs=(self.catalog_path, self.out_root, self.renderers))
        return self._pool

    def close(self):
        if self._pool is not None:
            self._pool.shutdown()
        self.con.close()

    def future_lydelse(self, uri):
        """Whether `uri` is a date-keyed lydelse page (an EU consolidated
        wording, uri tail /konsolidering/YYYY-MM-DD) whose date lies ahead. It
        renders as "Kommande lydelse" until the date and as "Äldre lydelse"
        after -- the same today-relative presentation a repeal is, so its
        freshness carries the same kind of flip bit: the day the date passes,
        the fold changes and the page re-renders (rule:respect-source-
        temporality). The date is read off the uri itself; an SFS lydelse id
        is an SFS number, never date-shaped, so this matches only the dated
        form."""
        m = _RE_DATED_LYDELSE.search(uri)
        return bool(m) and m.group(1) > self.today


def generate_site(catalog_path, out_root, renderers, progress=None, fresh=None,
                  record=None, only=None, source=None, jobs=1, extra=None,
                  write_index=True, mark=lambda phase: None):
    """Render every catalogued document to static HTML: `prepare_site`, then
    `render_source` for each source, then `finish_site`. Returns (total_pages,
    rendered) -- rendered < total when pages were skipped. The parameters are
    those of the three functions; `progress` is `render_source`'s."""
    plan = prepare_site(catalog_path, out_root, renderers, only=only,
                        source=source, extra=extra, mark=mark)
    total = rendered = 0
    try:
        for src in sorted(plan.rows):
            t, r = render_source(plan, src, fresh=fresh, record=record,
                                 progress=progress, jobs=jobs)
            total += t
            rendered += r
            mark("%s: %d pages, %d rendered" % (src, t, r))
    except BaseException:
        plan.close()             # stop the workers; no corpus-wide pages
        raise
    finish_site(plan, write_index=write_index, verbose=progress is not None,
                mark=mark)
    return total, rendered


def prepare_site(catalog_path, out_root, renderers, only=None, source=None,
                 extra=None, mark=lambda phase: None):
    """Read what every page of the run needs, grouped by source. `renderers`
    maps a source key to that source's own `render(art, site) -> str` (its
    `Source.render`); lib cannot import a source, so the registry is composed
    by the caller. Its values must be module-level functions -- they are
    pickled by qualified name into each pool worker.
    `only`, a set of artifact path strings, restricts the run to those documents
    (a targeted `lagen <source> generate <id>`) -- the corpus-wide aggregate
    pages are then left untouched. `extra` appends pre-scoped (uri, source,
    path, title) page rows that have no catalog row (the sfs historical
    consolidations). `mark(phase)` is called as each phase ends
    (`util.phase_timer`)."""
    out_root = Path(out_root)
    # everything down to the planning loop below is staleness work -- the
    # document query, the Site build, and above all the batched dependency
    # digests, which stream the whole 10M-row links table (~30 s). It used to
    # run silently, so a generate printed its first line half a minute in
    label = "generate %s" % source if source else "generate"
    util.checking(label)
    con = catalog.connect(catalog_path)
    rows = con.execute(
        "SELECT uri, source, path, title, content_hash FROM documents "
        "ORDER BY source, uri").fetchall()
    # stored paths are data_root-relative (portable catalog); resolve to absolute
    # here so `only`, the fresh/record callbacks and _write_page all work in
    # absolute paths, exactly as before. A stub's empty path stays empty.
    root = catalog.data_root(con)
    rows = [(uri, src, str(root / path) if path else path, title, chash)
            for (uri, src, path, title, chash) in rows]
    # the two scopes COMPOSE: `source` narrows to one source (incl. stubs),
    # `only` to specific artifacts. The editor's post-commit rebuild passes both
    # (one host page within a source); treating `source` as overriding `only`
    # made every editor checkout scan the whole source instead of rendering the
    # one dirty page.
    if source is not None:                       # whole-source scope (incl. stubs)
        rows = [r for r in rows if r[1] == source]
    if only is not None:                         # specific-document scope
        rows = [r for r in rows if r[2] in only or r[0] in only]
    # a source with no renderer (kommentar, lawreview) is an annotation or a
    # mined-for-citations corpus: its rows reach the reader through rails, never
    # through a page of their own
    rows = [r for r in rows if r[1] in renderers]
    # uncatalogued pages (sfs historical consolidations) carry no catalog row, so
    # no stored content_hash -- the caller re-hashes their artifact from disk (few)
    rows += [(uri, src, path, title, None) for (uri, src, path, title)
             in (extra or ())]

    # the Site is built after scoping so an `only`-run's build is targeted too:
    # its cross-content indexes are queried for just the plan's uris (Site.
    # from_catalog) -- per-host data, so the scoped build renders and signs those
    # pages identically to the full one
    site = Site.from_catalog(
        con, target_uris=[r[0] for r in rows] if only is not None else None)
    mark("documents and site model")
    # the whole-corpus dependency digests in one batched pass (not one pair of
    # subqueries per document -- the 124k-page planning loop). An `only`-scoped
    # run (a handful of pages: the targeted CLI render, the editor's post-commit
    # rebuild) instead looks up just its own uris -- the batched pass streams the
    # whole 10M-row links table (~30 s), which dwarfs rendering one page. A
    # link-less uri is absent either way and takes the empty default.
    util.checking(label)
    deps = (catalog.page_dependency_digests_for(con, [r[0] for r in rows])
            if only is not None else catalog.page_dependency_digests(con))
    mark("dependency digests")
    # the graphic crops the pages link. Written before any page is rendered, so
    # a page and the files it names appear together; corpus-wide even under a
    # scope, since there are 331 of them in all and the check is one stat each
    # (write_graphics)
    stored, dropped = write_graphics(out_root, site.graphics)
    if stored or dropped:
        print("generate: stored %d graphic crop(s), dropped %d superseded -> %s"
              % (stored, dropped, out_root / layout.GRAFIK))
    # cross-document content (kommentar prose/.ann, remiss .ann, .corr rows)
    # renders onto OTHER documents' pages -- fold a per-host content digest into
    # the dependency digest so editing it re-renders the host page
    cross = site_cross_digests(site)
    # a repeal is presented against today's date (render_sfs marks the page
    # upphävd, facets drop it from browse), so a page's freshness must carry its
    # current in-force status: the day the date passes, the fold flips and the
    # page re-renders (rule:respect-source-temporality)
    expired = catalog.expired_uris(con, date.today().isoformat())
    mark("graphics, cross-document digests, repeals")
    by_source = {}
    for r in rows:
        by_source.setdefault(r[1], []).append(r)
    return SitePlan(catalog_path=str(catalog_path), out_root=out_root,
                    renderers=renderers, con=con, root=root, rows=by_source,
                    site=site, deps=deps, cross=cross, expired=expired,
                    today=date.today().isoformat(),
                    full=only is None and source is None)


def render_source(plan, src, fresh=None, record=None, progress=None, jobs=1):
    """Render the stale pages of source `src` in `plan`; return (pages,
    rendered). `fresh(uri, out_path, art_path, dep_digest, content_hash) ->
    bool` lets the caller skip a page whose inputs are unchanged (incremental
    generate); `record(uri, art_path, dep_digest, content_hash)` is called
    after a page is (re)rendered so the caller can store its new signature.
    `art_path` is the page's own artifact (content-hashed by the caller);
    `dep_digest` captures its citation relationships (set-based) plus, where
    present, the content of cross-document layers rendered onto the page
    (site_cross_digests) and its current repeal status. `progress(source,
    done, total, current, rendered)` counts this source's pages. `jobs>1`
    renders the stale pages across the plan's process pool.

    Every page rendered also (re)writes its inbound-citation file under data_root
    (`_write_inbound`), so the two stay in step: the same staleness that
    re-renders a page is what makes its citation set stale."""
    rows = plan.rows.get(src, [])
    # Freshness planning is single-threaded: it reads the catalog + manifest and
    # hashes inputs (the manifest lives here in the parent). Fresh pages advance
    # the counter at once; stale ones go to `stale` to be rendered (in parallel).
    total = len(rows)
    done = rendered = 0
    stale = []               # (uri, source, path, title, dep, chash) needing render
    # doc_relpath is not injective (begrepp/Fartyg_från_en_icke-avtalsslutande_part
    # and begrepp/Fartyg_från_en_icke_avtalsslutande_part slug to one file -- the
    # hyphen and the underscore both become '_'), so two catalogued uris landing
    # on one path would clobber each other's page and race on the deterministic
    # .tmp name under jobs>1. The first uri wins the path and the rest are
    # dropped from the plan, which removes both hazards.
    #
    # A duplicate concept on the wiki is a data-quality problem in one page; it
    # must not cost a 300k-page generate, so this warns and carries on rather
    # than raising (the deliberate exception to rule:fail-fast here -- the run
    # can continue correctly, and the warning names what to fold).
    # `plan.outs` and `plan.collisions` span the sources: two sources' uris
    # can slug to one file as well.
    #
    # `fresh` asks whether each page's output and sidecar layers exist: one
    # scandir per directory instead of a GETATTR per file on the NFS mount,
    # where the loop over 458,674 pages stood at 780 stats/s for 1 h 46 min
    # (2026-09-07). Reads only; the renders that write run after the block.
    with compress.dir_cache():
        for (uri, _src, path, title, chash) in rows:
            rel = doc_relpath(uri)
            if plan.outs.setdefault(rel, uri) != uri:
                plan.collisions.append((plan.outs[rel], uri, rel))
                done += 1        # counted as handled, so the progress total still adds up
                continue
            out = plan.out_root / rel
            dep = plan.deps.get(uri, catalog.EMPTY_DEP_DIGEST)
            future = plan.future_lydelse(uri)
            if uri in plan.cross or uri in plan.expired or future:
                dep = hashlib.sha256(
                    ("%s\x1f%s\x1f%s%s" % (dep, plan.cross.get(uri, ""),
                                           "expired" if uri in plan.expired else "",
                                           "future" if future else "")
                     ).encode()).hexdigest()
            if fresh and fresh(uri, out, path, dep, chash):
                done += 1
                if progress and done % 500 == 0:
                    progress(src, done, total, catalog.local(uri), rendered)
            else:
                stale.append((uri, src, path, title, dep, chash))

    def finish(uri, path, dep, chash, written):
        nonlocal done, rendered
        done += 1
        if not written:
            plan.skipped.append(uri)
            return               # a vanished artifact records no fresh signature
        rendered += 1
        if record:
            record(uri, path, dep, chash)
        if progress:
            progress(src, done, total, catalog.local(uri), rendered)

    if jobs > 1 and len(stale) > 1:
        pool = plan.pool(jobs)
        futures = {pool.submit(_render_one, job[:4]): job for job in stale}
        for fut in as_completed(futures):
            _uri, written = fut.result()     # propagate a render error (abort)
            uri, _src, path, title, dep, chash = futures[fut]
            finish(uri, path, dep, chash, written)
    else:
        for (uri, _src, path, title, dep, chash) in stale:
            written = _write_page(uri, src, path, title, plan.site,
                                  plan.out_root, plan.renderers)
            if written:
                _write_inbound(plan.con, plan.root, uri)
            finish(uri, path, dep, chash, written)
    if progress:
        progress(src, total, total, "", rendered)
    return total, rendered


def finish_site(plan, write_index=True, verbose=False, mark=lambda phase: None):
    """End a generate run: warn about the pages it could not write and, on a
    full run (`plan.full`), write the corpus-wide pages -- the inbound tree,
    the frontpage and browse indexes, the sitemaps. Closes the plan."""
    skipped, collisions = plan.skipped, plan.collisions
    con, out_root = plan.con, plan.out_root
    if skipped:
        sys.stderr.write(
            "\nwarning: skipped %d page(s) whose artifact has vanished -- the "
            "catalog is ahead of the artifact tree; run the source's `relate` to "
            "prune (e.g. %s)\n" % (len(skipped), ", ".join(
                sorted(catalog.local(u) for u in skipped[:5]))))

    if collisions:
        sys.stderr.write(
            "\nwarning: %d output path collision(s) -- these documents share a "
            "rendered filename with another, so only the first was written. Fold "
            "each duplicate (an `aliases:` redirect on the wiki page) and "
            "re-generate:\n" % len(collisions))
        for winner, dropped, rel in collisions[:20]:
            sys.stderr.write("  %s\n    dropped in favour of %s (both -> %s)\n"
                             % (catalog.local(dropped), catalog.local(winner), rel))
        if len(collisions) > 20:
            sys.stderr.write("  ... and %d more\n" % (len(collisions) - 20))

    if plan.full:                                # corpus-wide pages on a full run
        _sync_inbound_tree(con, plan.root, verbose)
        mark("inbound files")
        render_aggregates(con, out_root, write_index=write_index)
        mark("frontpage and browse indexes")
        write_sitemaps(con, out_root, plan.renderers)
        mark("sitemaps")
    plan.close()


SITEMAP_URLS = 50_000      # the sitemap protocol's cap per file


def _sitemap_url(uri, mtime_ns):
    # the protocol wants an escaped URL: non-ASCII percent-encoded (the case
    # ids carry Å/Ä/Ö), then XML-escaped
    loc = escape(quote(uri, safe=":/@!$&'()*+,;=%"), quote=True)
    lastmod = ("<lastmod>%s</lastmod>"
               % date.fromtimestamp(mtime_ns / 1e9).isoformat()
               if mtime_ns else "")
    return "<url><loc>%s</loc>%s</url>\n" % (loc, lastmod)


def write_sitemaps(con, out_root, sources):
    """/sitemap.xml, an index over /sitemap-N.xml: one <url> per catalogued
    document that has a page (`sources` = the renderer keys -- kommentar and
    lawreview rows reach the reader through rails, not pages), `SITEMAP_URLS`
    per file. lastmod is the artifact's mtime, since the page is re-rendered
    when the artifact changes. Every URL is on the public host (the catalog's
    uris), so the file describes lagen.nu whichever host serves it. A file left
    over from a larger corpus is removed, so the index and the files agree."""
    out_root = Path(out_root)
    sources = sorted(sources)
    rows = con.execute(
        "SELECT uri, art_mtime_ns FROM documents WHERE source IN (%s) "
        "ORDER BY source, uri" % ",".join("?" * len(sources)), sources).fetchall()
    names = []
    for start in range(0, len(rows), SITEMAP_URLS):
        name = "sitemap-%d.xml" % (len(names) + 1)
        compress.write_text(
            out_root / name,
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n%s'
            '</urlset>\n' % "".join(_sitemap_url(uri, mtime) for uri, mtime
                                     in rows[start:start + SITEMAP_URLS]))
        names.append(name)
    for stale in out_root.glob("sitemap-*.xml*"):
        if stale.name.split(".xml")[0] + ".xml" not in names:
            stale.unlink()
    compress.write_text(
        out_root / "sitemap.xml",
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n%s'
        '</sitemapindex>\n' % "".join("<sitemap><loc>%s%s</loc></sitemap>\n"
                                       % (catalog.BASE, name) for name in names))
    return len(rows)


# The browser chrome from lib/assets/, in the order the page loads them:
# matomo.js first (it depends on nothing, and the bundle is one script -- an
# uncaught error in any module stops the rest, so the analytics ping must not sit
# downstream of the reading chrome); then dom.js, which defines window.lagenDom
# (the shared vocabulary the others build on) and MUST precede them; then
# drawers.js, which defines window.lagenDrawers for scrollspy.js (it closes the
# context sheet when the section under the reading position loses its context);
# the rest are order-independent IIFEs, editor.js last. They are concatenated
# into one script.js so the page links a single URL -- adding a module changes only
# script.js, never the per-page HTML, so a new script ships as an --assets-only
# refresh instead of forcing a full corpus regenerate.
SCRIPT_FILES = ("matomo.js", "dom.js", "drawers.js", "scrollspy.js", "search.js",
                "popover.js", "fullsearch.js", "versions.js", "faksimil.js",
                "grafik.js", "pdf.js", "collection.js", "editor.js")
SCRIPT_BUNDLE = "script.js"     # the single served URL (render.PAGE links it)


def _bundled_script():
    """The concatenated script.js: every lib/assets JS file in load order, each
    behind a banner comment so a stack trace or view-source still names its origin
    file. The files are self-contained IIFEs, so concatenation is order-preserving
    and semantically identical to the former one-tag-per-file loading."""
    return "\n".join("/* === %s === */\n%s" % (name,
                     (ASSETS / name).read_text(encoding="utf-8"))
                     for name in SCRIPT_FILES)


def write_graphics(out_root, graphics):
    """Store every publishable graphic crop as a file in the generated tree, at
    each render resolution it has, and drop the files no current entry names.
    Returns `(written, removed)`.

    The crops used to be served only by ``/api/v1/sfs-graphic``, which cuts them
    out of the published PDF on demand. That put them behind nginx's crop rate
    limit -- 4 r/s across the whole host, because an on-demand render is the one
    expensive thing the server does -- and 2007:90 prints 325 road signs on one
    page, so one reader loading that page was answered 429 after the first
    burst. The corpus holds 331 publishable crops in all -- 325 on that one page
    and 6 in SFS 2004:629, the two statutes whose layers are signed off; the
    other 24 layers hold only unreviewed entries, which render as a placeholder
    and store nothing. So cutting them once at generate and letting the reader
    fetch plain files costs a few megabytes of disk and takes the rate limit out
    of the reading path entirely.

    Written once and then only when they change: the file name carries the
    geometry hash (`layout.grafik_relpath`), so a crop already on disk under
    its current name is left alone and a re-verified one lands on a fresh name.
    That is also why the sweep at the end is not optional -- a re-verified crop
    would otherwise leave its old picture on disk, served at its own URL for
    ever, and so would an entry an editor withdrew (`compress.remove`: a derived
    tree is only as trustworthy as its deletions). The index is corpus-wide
    whatever scope the caller renders (`page._graphics_index` reads every
    layer), so the sweep sees every entry that should survive it.

    The provenance PDF must be mirrored -- a human verified this crop against
    it, so its absence is a broken corpus, not a page to render without the
    picture (rule:fail-fast)."""
    out_root = Path(out_root)
    written, keep = 0, set()
    for (doc_uri, gap_key), entry in sorted(graphics.items()):
        local = catalog.uri_local(doc_uri)
        where = "%s/%s" % (local, gap_key)
        version = grafik_version(entry)
        src_sfs, page_no, bbox = facsimile.graphics_region(entry, where)
        pdf = layout.sfs_pdf(src_sfs)
        assert pdf.exists(), \
            "%s: SFS %s is not in the PDF mirror, so its verified crop " \
            "cannot be cut" % (where, src_sfs)
        # an entry naming a whole page has ONE resolution -- there is no larger
        # render of it to ask for, exactly as the crop endpoint has always had
        # it -- so it stores one file and the lightbox opens that same file
        for large in ((False, True) if bbox else (False,)):
            rel = layout.grafik_relpath("sfs", local, gap_key, version,
                                        large=large)
            keep.add(rel)
            out = out_root / rel
            if out.exists():
                continue
            # a whole page has exactly one resolution, the reading view's;
            # only a crop carries the two the file name distinguishes
            cut = facsimile.cached(
                "sfs", src_sfs, pdf, page_no, bbox, may_render=True,
                dpi=((facsimile.CROP_DPI_LARGE if large else facsimile.CROP_DPI)
                     if bbox else facsimile.DPI))
            out.parent.mkdir(parents=True, exist_ok=True)
            # PNG is already compressed, so it is stored plain -- the same rule
            # write_assets applies to the icons
            compress.write_bytes(out, cut.read_bytes(), encodings=())
            written += 1
    removed = 0
    for stored in sorted((out_root / layout.GRAFIK).rglob("*.png")):
        if str(stored.relative_to(out_root)) not in keep:
            compress.remove(stored)
            removed += 1
    return written, removed


def write_assets(out_root):
    """Copy the static browser chrome (lib/assets/) into the generated tree -- the
    concatenated script.js bundle, robots.txt, and the stylesheet (reader CSS with
    the editor layer appended). Depends on nothing but the asset files, so it is
    the whole of an asset-only refresh (`lagen all generate --assets-only`) after
    a CSS/JS change -- no catalog, no relate, no HTML re-render. Rides the same
    precompression as the pages (nginx serves the .br/.gz as-is); tiny files stay
    plain via the size floor in compress.write."""
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    compress.write_text(out_root / SCRIPT_BUNDLE, _bundled_script())
    compress.write_text(out_root / "robots.txt",
                        (ASSETS / "robots.txt").read_text(encoding="utf-8"))
    # the site icons page.html links: the SVG is the real one (it carries its own
    # prefers-color-scheme rules, so it follows the reader's theme), the .ico is
    # the fallback for Safari, which still does not read an SVG icon, and the
    # apple-touch-icon is what iOS puts on a home screen. PNG and ICO are already
    # compressed, so they are stored plain.
    compress.write_text(out_root / "favicon.svg",
                        (ASSETS / "favicon.svg").read_text(encoding="utf-8"))
    # the Lysator logo the footer shows (lib/templates/page.html), as the
    # society's graphic profile publishes it
    compress.write_text(out_root / "lysator.svg",
                        (ASSETS / "lysator.svg").read_text(encoding="utf-8"))
    # og-image.png is the link-preview card every page's og:image names
    # (tools/corpus/og_image.py renders it from the mark and the wordmark)
    for icon in ("favicon.ico", "apple-touch-icon.png", "og-image.png"):
        compress.write_bytes(out_root / icon, (ASSETS / icon).read_bytes(),
                             encodings=())
    # style.css ships the self-hosted @font-face set first (assets/fonts/,
    # replacing the fonts.googleapis.com stylesheet -- no visitor request
    # leaves the site for a font), then the reader stylesheet, then the editor
    # layer -- one request, and the editor rules are inert without a logged-in
    # session.
    compress.write_text(out_root / "style.css",
                        (ASSETS / "fonts" / "fonts.css").read_text(encoding="utf-8")
                        + (ASSETS / "style.css").read_text(encoding="utf-8")
                        + (ASSETS / "editor.css").read_text(encoding="utf-8"))
    # the font binaries themselves: woff2 is already compressed, so they are
    # stored plain (no .br sibling), under the /fonts/ urls fonts.css names
    fonts_dir = out_root / "fonts"
    fonts_dir.mkdir(parents=True, exist_ok=True)
    for font in sorted((ASSETS / "fonts").glob("*.woff2")):
        compress.write_bytes(fonts_dir / font.name, font.read_bytes(),
                             encodings=())


def render_aggregates(con, out_root, write_index=True):
    """Write the corpus-wide pages -- stylesheet, scripts, frontpage, the
    folkrätt/myndigheter landings and the feeds -- from the catalog. They depend
    on the whole document set (not on any single artifact), so they are cheap and
    always rebuilt; `lagen all generate --aggregates-only` runs just this,
    skipping the per-document render.

    The faceted browse tree is *not* written here: it is generated as a client
    of the REST API and so lives outside lib/ (`ferenda.browse`).
    `corpus.cmd_generate` calls `browse.generate_all` alongside the full-corpus
    generate -- it is the one place that composes the two.
    `write_index=False` skips the generic corpus-stats frontpage -- the caller
    (corpus.cmd_generate) then writes a curated editorial frontpage in its place,
    so this never write-then-clobbers `index.html`."""
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    write_assets(out_root)
    if write_index:
        compress.write_text(out_root / "index.html", _render_index(con))
    folkratt_dir = out_root / "folkratt"
    folkratt_dir.mkdir(parents=True, exist_ok=True)
    compress.write_text(folkratt_dir / "index.html", render_folkratt(con))
    myndigheter_dir = out_root / "myndigheter"
    myndigheter_dir.mkdir(parents=True, exist_ok=True)
    compress.write_text(myndigheter_dir / "index.html", _render_myndigheter(con))
    search_dir = out_root / "sok"
    search_dir.mkdir(parents=True, exist_ok=True)
    compress.write_text(search_dir / "index.html", _render_search_page())
    admin_dir = out_root / "admin"
    admin_dir.mkdir(parents=True, exist_ok=True)
    compress.write_text(admin_dir / "index.html", _render_admin_page())
    # The legacy feed directory and per-repository feeds. Query-parameter
    # variants are rendered live by api/app.py; these unfiltered copies keep the
    # generated tree independently publishable at the same stable URLs.
    feed_index = out_root / "dataset" / "sitenews"
    feed_index.mkdir(parents=True, exist_ok=True)
    compress.write_text(feed_index / "index.html", _render_feed_index(con))
    for item in feeds.DATASETS:
        entries = feeds.entries(con, item)
        target = out_root / "dataset" / item.alias
        (target / "feed").mkdir(parents=True, exist_ok=True)
        compress.write_text(target / "feed.atom", feeds.render_atom(item, entries))
        compress.write_text(target / "feed" / "index.html",
                            feeds.render_page(item, entries))
