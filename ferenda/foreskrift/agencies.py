"""The per-agency registry -- the government författningssamlingar of the
lagrummet.se list (the per-county samlingar excluded) as configuration over the
shared harvest engine (:mod:`harvest`). Each entry is an
:class:`~harvest.Agency`: a författningssamling code, the issuing org, its index
URL, and the architecture (an ``enumerate`` + a ``resolve``) that fits its site,
plus ``params``. 82 harvest *scopes* are registered over 77
författningssamlingar: 76 samlingar one agency owns outright (``Agency.scope``
is None, so the fs code is the scope name) -- 68 live-harvested and 8 closed
series with no live harvester (RSFS, SOSFS, SLVFS, LSFS, LBS, DFS, SVKFS,
ESVFA), whose documents live in the corpus -- ESVFA excepted, whose current text
arrives through the STKFA scope -- plus the six sites that all publish into
HSLF-FS, which is one samling with seven issuing agencies (:mod:`hslffs`). SKVFS
and MTFS select a Camoufox transport in config; ordinary agencies stay on HTTP.

An agency is *config*, not a pipeline. Many sites are covered by the three
generic enumerate shapes (``indexed``/``paginated``/``json``) plus a
``resolve`` (``resolve_landing`` / ``resolve_direct``) and a classify; the
representative spread:

  * **FFFS** (Finansinspektionen) -- current and repealed HTML registers; bespoke
    ``fi_enumerate`` (its rows carry the year+lopnummer fused in the detail URL).
  * **SSMFS** (Strålsäkerhetsmyndigheten) -- ``paginated_enumerate`` (`?page=N`),
    landing pages, text-classified files (PDFs served without a `.pdf` suffix).
  * **NFS** (Naturvårdsverket) -- ``json_enumerate`` (a search API returns the
    whole corpus), landing pages, files classified by PDF filename.
  * **KIFS** (Kemikalieinspektionen) -- ``indexed_enumerate`` (one static page),
    landing pages whose files are grouped under ``<h2>`` section headings
    (``classify_section``), Sitevision ``/download/`` PDFs.

The rest of the file is the long tail of sites that need a bespoke ``enumerate``
(a POST search API, an inline family listing, a filename-slug number the generic
:func:`ref` can't read, predecessor-series routing under ``fs_from_designation``
or ``DocRef.fs``). Those still ride the engine: they mint DocRefs through
:func:`ref` / :func:`direct_docref` and, when a listing is oldest-first,
re-order via :func:`newest_first` so the incremental watermark's date-boundary
stop stays valid. Adding an agency is picking an enumerate + classify and
filling params; a genuinely new site *shape* is one new function here or in
:mod:`harvest`, not a pipeline.
"""

import html
import json
import re
import time
from collections import defaultdict
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import requests
from bs4 import BeautifulSoup
from lxml import etree  # ty: ignore[unresolved-import]

from ..lib import compress, util
from ..lib.errors import UpstreamChanged
from ..lib.harvest import Skip, write_record
from ..lib.net import BROWSER_UA, Transport, is_not_found, request
from ..lib.stage import POLITENESS
from ..lib.util import basefile_slug as slug
from ..lib.util import document_extension, record_path
from . import harvest, hslffs, mtfs, skvfs, statskontoret
from .harvest import (
    RE_FILE_DESIGNATION,
    Agency,
    DocRef,
    classify_default_regulation,
    classify_file,
    classify_href,
    classify_section,
    classify_single,
    direct_docref,
    fs_code,
    indexed_enumerate,
    json_enumerate,
    newest_first,
    paginated_enumerate,
    ref,
    resolve_direct,
    resolve_landing,
)

# --------------------------------------------------------------------------
# what every bespoke enumerate shares with the generic ones
# --------------------------------------------------------------------------

def row_designation(text, arsutgava, lopnummer):
    """The designation a listing row prints for *this* number, or None when the
    row names none of its own or names another document's.

    An enumerate that reads the number off a URL or an API field still has to
    place the document in a samling, and the row's own words are the evidence:
    Finansinspektionens förteckning carries one Bankinspektionen act (BFFS
    1991:15) and Boverkets API two Bostadsstyrelsen ones (BOFS 1984:8, BOFS
    1986:72), none of which the agency has ever called by its own series name.
    The designation counts only when it names the number the enumerate has read,
    so an amendment row that cites the base it amends decides nothing."""
    own = harvest.own_designation(text)
    return own[0] if own and (own[1], str(int(own[2]))) == (arsutgava, lopnummer) else None


# --------------------------------------------------------------------------
# FFFS (Finansinspektionen) -- bespoke enumerate: the förteckning row links the
# base by a detail URL /sok-fffs/{year}/{base-digits}/ (year+lopnummer fused),
# not by a clean "FFFS YYYY:N" string, so the generic indexed_enumerate can't
# read it. The base detail page hangs the whole family (original + konsoliderad
# + every amendment), resolved by the shared resolve_landing (text-classified).
# Repealed bases remain in the search register, behind its "Upphävd" filter,
# but disappear from the current förteckning. Read that listing second, so a
# first/--deep/--force walk reaches them without extending an incremental run.
# --------------------------------------------------------------------------

# the base detail URL fuses year+lopnummer, either bare (/sok-fffs/2024/20245/)
# or behind an "fffs-" slug (/sok-fffs/2024/fffs-202420/). Anchored to the year
# segment and the path end, so an amendment nested under a base slug
# (.../<base-slug>/fffs-20257/) never matches -- its number sits one segment too
# deep (#53).
RE_FI_BASE = re.compile(r"/sok-fffs/(\d{4})/(?:fffs-)?(\d{4})(\d+)/?$")
# a base whose detail URL is a title slug carrying no number
# (.../om-valutavaxling.../) prints its number only as a bare "YYYY:N" link.
RE_FI_BARE_LINK = re.compile(r"^\s*(\d{4}):(\d+)\s*$")


def fi_enumerate(session, agency):
    """One DocRef per distinct *base* regulation from FI's current förteckning
    and its search register of repealed grundförfattningar.

    The number comes from the detail URL, the only clean number on the row; the
    samling from the designation the row prints for that number, so the
    Bankinspektionen act the förteckning still carries stays BFFS.

    A base whose detail URL is a title slug (FFFS 2023:22's
    .../om-valutavaxling.../) carries no number there and is reached in a second
    pass by its bare-number "YYYY:N" link. That pass routes to FFFS and fires
    only for a number the first pass did not place -- every predecessor-series
    act (BFFS) uses a numeric detail URL and so is placed there, never here."""
    seen = set()
    numbers = set()

    def page_refs(soup):
        for a in soup.find_all("a", href=True):
            m = RE_FI_BASE.search(util.href(a))
            if not m:
                continue
            arsutgava, lopnummer = m.group(1), str(int(m.group(3)))
            designation = row_designation(a.get_text(" ", strip=True), arsutgava, lopnummer)
            fs = harvest.series_slug(designation) if designation else agency.fs
            basefile = "%s/%s:%s" % (fs, arsutgava, lopnummer)
            numbers.add("%s:%s" % (arsutgava, lopnummer))
            if basefile in seen:
                continue
            seen.add(basefile)
            yield DocRef(basefile=basefile, fs=fs if fs != agency.fs else None,
                         identifier="%s %s:%s" % (designation or agency.fs.upper(),
                                                  arsutgava, lopnummer),
                         url=harvest.absolute(agency.base_url, a["href"]))
        for a in soup.find_all("a", href=True):
            m = RE_FI_BARE_LINK.match(a.get_text(" ", strip=True))
            if not m or "/sok-fffs/" not in util.href(a):
                continue
            arsutgava, lopnummer = m.group(1), str(int(m.group(2)))
            if "%s:%s" % (arsutgava, lopnummer) in numbers:
                continue
            numbers.add("%s:%s" % (arsutgava, lopnummer))
            yield DocRef(basefile="%s/%s:%s" % (agency.fs, arsutgava, lopnummer),
                         identifier="%s %s:%s" % (agency.fs.upper(), arsutgava, lopnummer),
                         url=harvest.absolute(agency.base_url, a["href"]))

    yield from harvest.index_refs(session, agency, page_refs,
                                  urls=[agency.index_url, agency.params["archive_url"]])


FFFS = Agency(
    fs="fffs", name="Finansinspektionen", publisher="Finansinspektionen",
    base_url="https://www.fi.se",
    index_url="https://www.fi.se/sv/vara-register/fffs/forteckning-fffs/",
    enumerate=fi_enumerate, resolve=resolve_landing,
    # These are the official search form's type and status fields. Both
    # unchecked boxes need explicit false values: omission restores defaults.
    # Archive discovery uses the explicit query: a repeal's detail page can
    # otherwise match the shared "upphävande" archive-link heuristic.
    params={"no_archive": True,
            "archive_url": "https://www.fi.se/sv/vara-register/fffs/sok-fffs/index"
            "?grundforfattning=true&andringsforfattning=false&active=false"
            "&canceled=true&categoryId=0&year=&number=&freeText="},
)

SSMFS = Agency(
    fs="ssmfs", name="Strålsäkerhetsmyndigheten", publisher="Strålsäkerhetsmyndigheten",
    base_url="https://www.stralsakerhetsmyndigheten.se",
    index_url="https://www.stralsakerhetsmyndigheten.se/publikationer/foreskrifter/",
    enumerate=paginated_enumerate, resolve=resolve_landing,
    params={
        "page_url": "https://www.stralsakerhetsmyndigheten.se/publikationer/foreskrifter/?page={page}",
        "row_select": "ul.search-result li.search-item div.search-content h3 a",
        "pdf_select": "div.meta li.file-link a[href]",
        "classify": classify_file,
        # the English translations print an all-English masthead the parser's
        # Swedish title patterns never match, so the row anchor is their title
        "row_title": True,
    },
)

NFS = Agency(
    fs="nfs", name="Naturvårdsverket", publisher="Naturvårdsverket",
    base_url="https://www.naturvardsverket.se",
    index_url="https://www.naturvardsverket.se/lagar-och-regler/foreskrifter-och-allmanna-rad/",
    enumerate=json_enumerate, resolve=resolve_landing,
    params={
        # RevokedDate defaults to `valid` (215 in-force); `all` returns the
        # whole 439 including the 224 revoked, so the upphävda archive and the
        # repealers that mark our held documents repealed are enumerated too
        # (#80). One call, `p=1` is the facet query's own required page cursor.
        "api_url": "https://www.naturvardsverket.se/api/naturvardsverket/regulation/search/?facets=RevokedDate:all&p=1&s=500&id=7925&lang=sv",
        "unwrap": "searchModel",
        "id_field": "nfsText", "url_field": "url", "title_field": "heading",
        # filenames come both hyphenated (nfs-2014-29.pdf) and underscored /
        # zero-padded (nfs_2007_09.pdf); match either, classify_href sorts them.
        "pdf_select": 'a[href*="nfs" i][href$=".pdf"]',
        "classify": classify_href,
    },
)

KIFS = Agency(
    fs="kifs", name="Kemikalieinspektionen", publisher="Kemikalieinspektionen",
    base_url="https://www.kemi.se",
    index_url="https://www.kemi.se/lagar-och-regler/lagstiftningar-inom-kemikalieomradet/kemikalieinspektionens-foreskrifter-kifs",
    enumerate=indexed_enumerate, resolve=resolve_landing,
    params={
        "link_select": 'a[href*="kemikalieinspektionens-foreskrifter-kifs/kifs-"]',
        "pdf_select": 'a[href*="/download/"]',
        "classify": classify_section,
    },
)


# --------------------------------------------------------------------------
# BFS (Boverket) -- the API-direct architecture: an open REST API returns the
# whole register, each item carrying its PDF URL (dokumentlank) and amendment
# back-link (grundforfattning), so there is *no landing page* -- resolve_direct
# downloads straight from the listing. Consolidations live in ovrigaDokument.
# --------------------------------------------------------------------------

def bfs_enumerate(session, agency):
    """One DocRef per grundförfattning from Boverket's REST API, with its
    amendments + consolidations attached (the whole register in one call; the
    API requires an explicit Accept header).

    ``forfattning`` carries the designation as well as the number, and the
    register still lists two Bostadsstyrelsen acts (BOFS 1984:8, BOFS 1986:72).
    Stamping ``agency.fs`` on every row published them as BFS, a designation
    Boverket never used."""
    items = request(session, "GET", agency.params["api_url"], parse_json=True,
                    headers={"Accept": "application/json"})
    family = {}
    for it in items:
        family.setdefault(it.get("grundforfattning") or it["forfattning"], []).append(it)
    for it in items:
        if it.get("typ") != "grundforfattning":
            continue
        m = re.search(r"(\d{4}):(\d+)", it["forfattning"])
        if not m:
            continue
        arsutgava, lopnummer = m.group(1), str(int(m.group(2)))
        designation = row_designation(it["forfattning"], arsutgava, lopnummer)
        fs = harvest.series_slug(designation) if designation else agency.fs
        members = family.get(it["forfattning"], [])
        amendments = [{"identifier": x["forfattning"], "url": x.get("dokumentlank")}
                      for x in members if x.get("typ") == "andringsforfattning"]
        consolidations = [{"url": d.get("lank") or d.get("dokumentlank")}
                          for x in members for d in (x.get("ovrigaDokument") or [])
                          if d.get("typ") == "Konsolidering"]
        yield DocRef(
            basefile="%s/%s:%s" % (fs, arsutgava, lopnummer),
            fs=fs if fs != agency.fs else None,
            identifier="%s %s:%s" % (designation or agency.fs.upper(), arsutgava, lopnummer),
            url=it.get("dokumentlank") or "", title=it.get("titel"),
            extra={"regulation_url": it.get("dokumentlank"),
                   "consolidations": consolidations, "amendments": amendments,
                   "title": it.get("titel"),
                   "source_url": "https://forfattningssamling.boverket.se/"})


BFS = Agency(
    fs="bfs", name="Boverket", publisher="Boverket",
    base_url="https://rinfo.boverket.se",
    index_url="https://api.boverket.se/forfattningssamling/v1/forfattningar",
    enumerate=bfs_enumerate, resolve=resolve_direct,
    params={"api_url": "https://api.boverket.se/forfattningssamling/v1/forfattningar"},
)


# --------------------------------------------------------------------------
# Second wave (10 agencies). Each is config over the engine; the comment notes
# the architecture combination it exercises.
# --------------------------------------------------------------------------

def elsakfs_enumerate(session, agency):
    seen = set()

    def page_refs(soup):
        for item in soup.select("div.list-item.regulation-item"):
            a = item.select_one('a[href*="/foreskrifter/elsak-fs-"]')
            if not a:
                continue
            text = a.get_text(" ", strip=True)
            p = item.select_one("p.preamble")
            title = None
            if p:
                p_text = p.get_text(" ", strip=True)
                title = re.split(r"(?<=\.)\s+Ändringar\s+genom\b", p_text, flags=re.I)[0].rstrip(".")
            docref = harvest.ref(agency, text, a.get("href", ""), seen, title=title)
            if docref:
                yield docref

    return harvest.index_refs(session, agency, page_refs)


def elsakfs_resolve(session, agency, ref, root, delay=0.5, *, log=print, rejects=None):
    record = resolve_landing(session, agency, ref, root, delay=delay, log=log, rejects=rejects)
    fs = ref.fs or agency.fs
    if not record.get("title"):
        landing_path = Path(root) / fs / (slug(ref.basefile) + ".html")
        if compress.exists(landing_path):
            soup = BeautifulSoup(compress.read_text(landing_path), "html.parser")
            lw = soup.select_one("div.linkWrapper") or soup.select_one("p.preamble")
            if lw:
                record["title"] = lw.get_text(" ", strip=True)
                write_record(record_path(root, fs, ref.basefile), record)
    return record


# indexed + landing + filename-classify (PDFs under /globalassets/foreskrifter/)
ELSAKFS = Agency(
    fs="elsakfs", name="Elsäkerhetsverket", publisher="Elsäkerhetsverket",
    # the printed form, which the slug transliterates. Without it the fallback
    # spells the slug back out and the samling is cited as "ELSAKFS 2008:1",
    # a designation the agency has never used
    designation="ELSÄK-FS",
    base_url="https://www.elsakerhetsverket.se",
    index_url="https://www.elsakerhetsverket.se/om-oss/lag-och-ratt/foreskrifter-i-nummerordning/",
    enumerate=elsakfs_enumerate, resolve=elsakfs_resolve,
    params={"link_select": 'div.list-item.regulation-item a[href*="/foreskrifter/elsak-fs-"]',
            "pdf_select": 'a[href*="/globalassets/foreskrifter/elsak-fs"]',
            "classify": classify_href},
)

RE_RGKFS_SLUG = re.compile(r"rgkfs[-_](\d{1,3})[-_]((?:19|20)\d{2})\b", re.IGNORECASE)


def rgkfs_enumerate(session, agency):
    """Riksgälden's listing hangs PDFs directly. Several amendment rows omit
    their own number from the anchor text (naming only the base they amend),
    and their PDF filenames place the lopnummer *before* the year
    ("rgkfs-3-2022-tillg.pdf", "rgkfs-2-2025-tillg3.pdf").
    """
    p = agency.params
    skip = re.compile(p["skip_re"]) if p.get("skip_re") else None
    seen = set()

    def page_refs(soup):
        for a in soup.select(p["link_select"]):
            text = a.get_text(" ", strip=True)
            if skip and skip.search(text):
                continue
            href = a.get("href", "")
            name = harvest.filename(href)
            m = RE_RGKFS_SLUG.search(name)
            if m:
                lop, ars = str(int(m.group(1))), m.group(2)
                basefile = f"{agency.fs}/{ars}:{lop}"
                if basefile in seen:
                    continue
                abs_url = harvest.absolute(agency.base_url, href)
                yield DocRef(
                    basefile=basefile,
                    identifier=f"RGKFS {ars}:{lop}",
                    url=abs_url,
                    title=text,
                    extra={"regulation_url": abs_url, "title": text,
                           "source_url": agency.index_url},
                )
            else:
                docref = harvest.ref(agency, text, href, seen, title=text, direct=True)
                if docref:
                    yield docref

    return harvest.index_refs(session, agency, page_refs,
                              urls=p.get("index_urls", [agency.index_url]))


# indexed + DIRECT (the listing anchor is the PDF); skip companion memo PDFs
RGKFS = Agency(
    fs="rgkfs", name="Riksgälden", publisher="Riksgäldskontoret",
    base_url="https://www.riksgalden.se",
    index_url="https://www.riksgalden.se/sv/press-och-publicerat/foreskrifter/",
    enumerate=rgkfs_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href$=".pdf"]', "direct": True,
            "skip_re": r"Beslutspromemoria|[Ff]örteckning|1990_978"},
)

# indexed + DIRECT (anchor is the PDF, no consolidations published)
LMFS = Agency(
    fs="lmfs", name="Lantmäteriet", publisher="Lantmäteriet",
    base_url="https://www.lantmateriet.se",
    index_url="https://www.lantmateriet.se/sv/om-lantmateriet/Rattsinformation/Foreskrifter/",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href*="/rattsinformation/foreskrifter/"][href$=".pdf"]',
            "direct": True},
)

# json REST API + DIRECT (each record carries downloadUrl)
KOVFS = Agency(
    fs="kovfs", name="Konsumentverket", publisher="Konsumentverket",
    base_url="https://publikationer.konsumentverket.se",
    index_url="https://publikationer.konsumentverket.se/sok?q=KOVFS",
    enumerate=json_enumerate, resolve=resolve_direct,
    params={"api_url": "https://publikationer-api.konsumentverket.se/api/products?search=KOVFS&pageIndex=1&pageSize=50&sort=title",
            "results_key": "data", "id_field": "title", "url_field": "downloadUrl",
            "title_field": "title", "direct": True},
)

RE_PTSFS_SLUG = re.compile(r"^(?:ptsfs[-_ ]?)?(\d{4})[-_ ](\d{1,3})(?:\D|$)", re.IGNORECASE)


def classify_ptsfs(a, fs, base_ars, base_lop):
    """Filename-based classifier for PTSFS with fixes for PTS upstream defects:
    1. 2006_1_... starts with digits (no letter prefix)
    2. 2025:4 PDF filename has an upstream typo ("2024-4" instead of "2025-4")
    """
    href = unquote(a.get("href", "")).lower()
    name = harvest.filename(a.get("href", "")).lower()
    words = harvest.link_words(a)
    if harvest.RE_MEMO.search(words) or harvest.RE_ATTACHMENT.search(words) \
            or "konsekvensutred" in href:
        return None
    if harvest.RE_KONSOLIDERAD.search(href):
        return ("consolidation", base_ars, base_lop)
    m = harvest.RE_SLUG_NUMBER.search(name) or RE_PTSFS_SLUG.search(name)
    if not m:
        return None
    ars, lop = m.group(1), str(int(m.group(2)))
    # PTS upstream typo: PTSFS 2025:4's PDF is named 'foreskrifter-2024-4-...'
    if (base_ars, base_lop) == ("2025", "4") and (ars, lop) == ("2024", "4"):
        return ("regulation", base_ars, base_lop)
    andring = harvest.RE_ANDRING.search(name)
    if andring and andring.start() < m.start():
        return ("amendment", ars, lop)
    return (("regulation" if (ars, lop) == (base_ars, base_lop) else "amendment"), ars, lop)


def ptsfs_resolve(session, agency, ref, root, delay=0.5, *, log=print, rejects=None):
    """Fetch PTSFS landing page, ensuring trailing slash so Radware WAF does
    not intercept bare URLs (PTSFS 2006:1's upstream link omits the slash)."""
    if not ref.url.endswith("/") and not ref.url.endswith(".pdf"):
        ref.url = ref.url + "/"
    return resolve_landing(session, agency, ref, root, delay=delay, log=log, rejects=rejects)


# indexed + landing + filename-classify; Radware gate -> browser UA + sv locale
PTSFS = Agency(
    fs="ptsfs", name="Post- och telestyrelsen", publisher="Post- och telestyrelsen",
    base_url="https://pts.se",
    index_url="https://pts.se/regelbibliotek/gallande-foreskrifter-och-allmanna-rad/",
    enumerate=indexed_enumerate, resolve=ptsfs_resolve,
    params={"link_select": '.secondlevel__content__box a[href^="/regelbibliotek/"]',
            "pdf_select": '.documentpage__content a[href$=".pdf"]',
            "classify": classify_ptsfs},
    transport=Transport(user_agent=BROWSER_UA,
                        headers={"Accept-Language": "sv-SE,sv;q=0.9"}),
)

# paginated + landing + filename-classify. MCF (Myndigheten för civilt försvar)
# took over MSB's författningssamling; its "gällande regler" listing mixes the
# new MCFFS series with still-in-force MSBFS and older SÄIFS/IFS regulations, so
# `fs_from_designation` keeps each document under its own samling code rather
# than collapsing them onto one -- an MSBFS föreskrift keeps its MSBFS identity.
# The FS designation is read off each row's own text.
MCFFS = Agency(
    fs="mcffs", name="Myndigheten för civilt försvar (f.d. MSB)",
    publisher="Myndigheten för civilt försvar",
    base_url="https://www.mcf.se",
    index_url="https://www.mcf.se/sv/regler/gallande-regler/?sortOrder=DescendingYear",
    enumerate=paginated_enumerate, resolve=resolve_landing,
    params={"page_url": "https://www.mcf.se/sv/regler/gallande-regler/"
                        "?sortOrder=DescendingYear&selectedpage={page}",
            "row_select": "a.constitution-list-card-link",
            # new texts live under /contentassets/, the old SÄI/SÄIFS ones under
            # /siteassets/ with UUID filenames -- match both asset roots.
            "pdf_select": 'a[href*="assets/"][href$=".pdf"]',
            "classify": classify_default_regulation,
            "fs_from_designation": True},
)

# A base regulation in force also has a landing page at a URL built from its
# number (gallande-lagstiftning/livsfs-20144/, /slvfs-199727/), which hangs the
# konsoliderad version ("Författningen med ändringar införda"), the printed
# grundförfattning and every later ändringsförfattning ("Senare ändringar").
# The year index never links it, so the resolver asks for it by number: a 404
# means an amendment or a repealed base, which keeps its index PDF.
LIVSFS_LANDING = "https://www.livsmedelsverket.se/om-oss/lagstiftning1/gallande-lagstiftning/%s-%s%s/"


def classify_livsfs(a, fs, base_ars, base_lop):
    """Section-heading classifier for a Livsmedelsverket landing page; the
    file's number from the link text, in whichever series it prints (an SLVFS
    base's amendments are LIVSFS)."""
    head = a.find_previous(["h2", "h3"])
    head = head.get_text(" ", strip=True).lower() if head else ""
    m = harvest.RE_FS_NUMBER.search(a.get_text(" ", strip=True))
    ars, lop = (m.group(2), str(int(m.group(3)))) if m else (None, None)
    if "ändringar införda" in head or harvest.RE_KONSOLIDERAD.search(head):
        return ("consolidation", base_ars, base_lop)
    if "grundför" in head:
        return ("regulation", base_ars, base_lop)
    if "senare ändringar" in head:
        return ("amendment", ars, lop) if ars else None
    return None


def livsfs_resolve(session, agency, ref, root, delay=0.5, *, log=print, rejects=None):
    """The landing page when the document has one, else the index PDF. An
    amendment row sometimes links its *base's* landing page instead of a PDF
    (SLVFS 1998:38 -> …/slvfs-199727/); the amendment's own PDF hangs there
    under "Senare ändringar", named by its number."""
    fs = ref.fs or agency.fs
    arsutgava, lopnummer = ref.basefile.split("/", 1)[1].split(":")
    landing = LIVSFS_LANDING % (fs, arsutgava, lopnummer)
    try:
        request(session, "HEAD", landing)
    except requests.exceptions.HTTPError as exc:
        if not is_not_found(exc):
            raise
        if not ref.url.lower().split("?")[0].endswith(".pdf"):
            soup = BeautifulSoup(request(session, "GET", ref.url).text, "html.parser")
            own = "%s:%s" % (arsutgava, str(int(lopnummer)))
            pdf = next((a["href"] for a in soup.select('a[href$=".pdf"]')
                        if own in a.get_text(" ", strip=True)), None)
            assert pdf, "%s: %s hangs no PDF for %s" % (fs, ref.url, ref.identifier)
            url = harvest.absolute(agency.base_url, pdf)
            ref = replace(ref, url=url, extra={**ref.extra, "regulation_url": url})
        return resolve_direct(session, agency, ref, root, delay, log=log, rejects=rejects)
    return resolve_landing(session, agency, replace(ref, url=landing), root, delay,
                           log=log, rejects=rejects)


# indexed over per-year pages + DIRECT: each year table's row links the PDF
# from its first cell; the second cell is the register's status text, whose own
# link (an "Upphävd genom …" cross-reference) must not be read as a document.
# Livsmedelsverket dropped the ``p.related-info`` wrapper in 2026, which left
# the old selector matching nothing on the pages before 2024 (#32). The pages
# for 1996-2001 (and three 2002 rows) list the predecessor series -- rows read
# "SLVFS 1998:12" and link slvfs-1998-12.pdf -- so `fs_from_designation` files
# them under slvfs, the series later documents repeal them by ("upphävande av
# Livsmedelsverkets föreskrifter (SLVFS 1998:8)", LIVSFS 2026:1).
LIVSFS = Agency(
    fs="livsfs", name="Livsmedelsverket", publisher="Livsmedelsverket",
    base_url="https://www.livsmedelsverket.se",
    index_url="https://www.livsmedelsverket.se/om-oss/lagstiftning1/foreskrifter-i-nummerordning/",
    enumerate=indexed_enumerate, resolve=livsfs_resolve,
    params={"index_urls": ["https://www.livsmedelsverket.se/om-oss/lagstiftning1/"
                           "foreskrifter-i-nummerordning/foreskrifter-i-nummerordning-%s/" %
                           ("20172" if y == 2018 else str(y))
                           for y in range(2026, 1995, -1)],
            "link_select": "td:first-child a[href]", "direct": True,
            "optional_pages": True, "fs_from_designation": True,
            "classify": classify_livsfs},
)

# indexed + landing; type axis lives on the index, landing hangs one PDF
STEMFS = Agency(
    fs="stemfs", name="Energimyndigheten", publisher="Statens energimyndighet",
    base_url="https://www.energimyndigheten.se",
    index_url="https://www.energimyndigheten.se/om-oss/foreskrifter/",
    enumerate=indexed_enumerate, resolve=resolve_landing,
    # the archive of repealed föreskrifter the gällande page links reuses the
    # same fake-table markup *without* the data-headline attributes, so the
    # number column is selected by position there. 44 STEMFS and 4 NUTFS
    # designations sit only on that page.
    params={"link_select": 'div.fake-td[data-headline="Nummer"] a,'
                           ' div.fake-td[data-headline*="ndrad"] a,'
                           ' div.fake-tr div.fake-td:first-child a',
            "pdf_select": 'a.link-download, a[href*="GetTemplateResource"]',
            "classify": classify_single},
)


RE_TFS_CONSOLIDATION = re.compile(r"/(\d{4})(\d{3})s\.pdf", re.IGNORECASE)


def tfs_enumerate(session, agency):
    """One DocRef per TFS författning from the POST search result, with its
    consolidations ("Visa sammanställd", e.g. 2016002s.pdf -> TFS 2016:2) attached."""
    p = agency.params
    seen = set()
    refs = []
    consolidations = {}

    for item in harvest.index_soups(session, agency, urls=[agency.index_url],
                                    method="POST", data=p.get("post_data")):
        if isinstance(item, harvest.Skip):
            yield item
            continue
        soup = item[1]
        for a in soup.select(p["link_select"]):
            href = a.get("href", "")
            url = harvest.absolute(agency.base_url, href)
            m = RE_TFS_CONSOLIDATION.search(href)
            if m:
                year, lop = m.group(1), str(int(m.group(2)))
                basefile = "%s/%s:%s" % (agency.fs, year, lop)
                if not any(c["url"] == url for c in consolidations.setdefault(basefile, [])):
                    consolidations[basefile].append({"url": url})
                continue
            text = a.get_text(" ", strip=True)
            docref = harvest.ref(agency, text, href, seen, title=text, direct=True)
            if docref:
                refs.append(docref)

    for docref in refs:
        if docref.basefile in consolidations:
            docref.extra["consolidations"] = consolidations.pop(docref.basefile)
        yield docref

    for basefile, cons_list in consolidations.items():
        year, lop = basefile.split("/")[1].split(":")
        ident = "%s %s:%s" % (agency.fs.upper(), year, lop)
        yield harvest.DocRef(
            basefile=basefile, fs=None, identifier=ident,
            url=cons_list[0]["url"], title=None,
            extra={"consolidations": cons_list, "title": None,
                   "source_url": agency.index_url},
        )


# indexed via POST ("show all" button) + DIRECT (anchor is the PDF)
TFS = Agency(
    fs="tfs", name="Tullverket", publisher="Tullverket",
    base_url="https://www.tullverket.se",
    index_url="https://www.tullverket.se/omoss/dethargortullverket/verksamhetochorganisation/"
              "lagarochforeskrifter/sokitullverketsstyrdokument.4.7df61c5915510cfe9e7f3c1.html",
    enumerate=tfs_enumerate, resolve=resolve_direct,
    params={"post_data": {"searchString": "( metadata.dokumenttyp:TFS )",
                          "sortval": "NrU", "step": "0.0", "next": "0.0",
                          "submit": "« Allt »"},
            "link_select": 'a[rel="external"][href*="/download/"]', "direct": True},
    # the site blocks the default browser UA from a client that is not a
    # browser ("Sidan är blockerad", 403, since 2026-09) and serves the honest
    # harvester UA -- `Transport()`'s default; measured with both requests and
    # httpx on 2026-09-27
    transport=Transport(),
)


# json REST API + landing + section-classify (h3 over each document list)
SIFS = Agency(
    fs="sifs", name="Spelinspektionen", publisher="Spelinspektionen",
    base_url="https://www.spelinspektionen.se",
    index_url="https://www.spelinspektionen.se/lagar-regler/foreskrifter/",
    enumerate=json_enumerate, resolve=resolve_landing,
    params={"api_url": "https://www.spelinspektionen.se/api/regulationapi?query=&showAll=true&top=100&skip=0",
            "results_key": "items", "id_field": "heading", "url_field": "url",
            "title_field": "heading",
            "pdf_select": 'ul.sp-documentlist a.sp-documentlist__item-link[href$=".pdf"]',
            "classify": classify_href},
)


# --------------------------------------------------------------------------
# PMFS / RPSFS (Polismyndigheten + its predecessor Rikspolisstyrelsen) -- the
# inline-family architecture: bespoke enumerate, but resolve_direct. The in-force
# listing is paginated HTML (.../N/, walk until a page has no rows) where each
# <li> is a whole *family*: a Grundföreskrift plus, nested inline under <h4>
# subtitles, its Ändringsföreskrifter and a Sammanställd (consolidated) version --
# the PDFs hang on the index row itself, there is no per-regulation landing page.
# So the family is read straight off the <li> into resolve_direct's extra payload
# (regulation_url + consolidations + amendment graph), like Boverket's API-direct
# source, but scraped. The single listing carries both series; a family routes by
# its *base* designation's prefix (params['keep_prefix']) so PMFS and RPSFS keep
# their own namespaces -- two Agency instances over one shared enumerate. An
# RPSFS base amended by a later PMFS act is normal: each amendment's identifier
# is read from its own link text, so a mixed-prefix amendment graph is fine.
# --------------------------------------------------------------------------

RE_PMFS_DESIG = re.compile(r"\b((?:PM|RPS)FS)\s+(\d{4}):(\d+)")


def _pmfs_page_url(url):
    """The page-N template for one Polisen listing. Polisen pages under a
    trailing path segment (".../forfattningssamling/2/"), where the other paged
    scopes use a query parameter, and its archive link comes without the
    trailing slash the segment needs."""
    return (url if url.endswith("/") else url + "/") + "{page}/"


def _pmfs_families(soup):
    """Each family ``<li>`` of one listing page, paired with the first document
    link in it -- the link whose text names the family where the flat template
    prints no label."""
    return [(li, first) for li in soup.select("li.c-list__item")
            if (first := li.select_one(
                'a.icon-document[href*="forfattningssamling"]')) is not None]


def pmfs_enumerate(session, agency):
    """One DocRef per base regulation of the series ``params['keep_prefix']``
    (``PMFS``/``RPSFS``), with its consolidation + amendments attached, read
    inline from each family <li>.

    Two listings are walked the same way, page by page: the in-force one and
    the archive of repealed regulations it links (88 acts, every one of them a
    repeal the corpus otherwise never sees). A full walk (a first harvest or
    ``--force``) reaches that page; an incremental run stops in the in-force
    listing before the queue gets to it (:func:`harvest.archive_links`).

    The listing renders a single-version family in either of two templates. The
    full one puts the designation in a ``.c-regulation__label``; the flat one
    (23 families) has no label element at all and prints the designation as the
    link's own text ("PMFS 2024:10 (pdf, 99 kB)")."""
    keep = agency.params["keep_prefix"]
    seen = set()
    for item in harvest.index_soups(
            session, agency, [_pmfs_page_url(agency.index_url)], delay=0.5,
            form=_pmfs_page_url,
            rows=lambda soup: [first.get("href", "")
                               for _li, first in _pmfs_families(soup)]):
        if isinstance(item, Skip):
            yield item
            continue
        template, soup = item
        listing = template.removesuffix("{page}/")     # the listing, page number off
        for li, first in _pmfs_families(soup):
            base = next((m for lab in li.select(".c-regulation__label")
                         if (m := RE_PMFS_DESIG.search(lab.get_text(" ", strip=True)))), None)
            designation = (base.group(1), base.group(2), base.group(3)) if base else \
                harvest.own_designation(first.get_text(" ", strip=True))
            if designation is None or designation[0] != keep:
                continue
            year, lop = designation[1], str(int(designation[2]))
            basefile = "%s/%s:%s" % (agency.fs, year, lop)
            if basefile in seen:
                continue
            seen.add(basefile)
            title_el = li.select_one(".c-regulation__title")
            title = title_el.get_text(" ", strip=True) if title_el else None
            regulation_url, consolidations, amendments, role = None, [], [], ""
            for el in li.find_all(["h4", "a"]):
                cls = el.get("class") or []
                if el.name == "h4" and "c-regulation__subtitle" in cls:
                    role = el.get_text(" ", strip=True).lower()
                    continue
                if "icon-document" not in cls or "forfattningssamling" not in (el.get("href") or ""):
                    continue
                url = harvest.absolute(agency.base_url, el["href"])
                if "sammanst" in role:
                    consolidations.append({"url": url})
                elif "ndring" in role:
                    am = RE_PMFS_DESIG.search(el.get_text(" ", strip=True))
                    amendments.append({"url": url,
                                       "identifier": "%s %s:%s" % (am.group(1), am.group(2),
                                                                   str(int(am.group(3)))) if am else None})
                else:                    # "grundförfattning", or the flat
                    regulation_url = regulation_url or url   # template's sole link
            yield DocRef(
                basefile=basefile, identifier="%s %s:%s" % (keep, year, lop),
                url=regulation_url or listing, title=title,
                extra={"regulation_url": regulation_url, "consolidations": consolidations,
                       "amendments": amendments, "title": title,
                       "source_url": listing})


PMFS = Agency(
    fs="pmfs", name="Polismyndigheten", publisher="Polismyndigheten",
    base_url="https://polisen.se",
    index_url="https://polisen.se/lagar-och-regler/polismyndighetens-forfattningssamling/",
    enumerate=pmfs_enumerate, resolve=resolve_direct,
    params={"keep_prefix": "PMFS"},
)

# RPSFS -- Rikspolisstyrelsens (pre-2015) series, still partly in force; shares
# the PMFS listing, kept apart by the base-prefix routing in pmfs_enumerate.
RPSFS = Agency(
    fs="rpsfs", name="Rikspolisstyrelsen", publisher="Polismyndigheten",
    base_url="https://polisen.se",
    index_url="https://polisen.se/lagar-och-regler/polismyndighetens-forfattningssamling/",
    enumerate=pmfs_enumerate, resolve=resolve_direct,
    params={"keep_prefix": "RPSFS"},
)


# --------------------------------------------------------------------------
# Fourth wave: the remaining lagrummet.se-listed government författnings-
# samlingar (county \d+FS excluded). Each is config over the engine; the
# comment notes the architecture combination it exercises.
# --------------------------------------------------------------------------

# indexed over three Sitevision category pages (el / fjärrvärme / naturgas) +
# landing + filename-classify. The base text's landing link carries only the
# title (no designation), so files are classified by their PDF filename
# (EIFS-YYYY-N-…, …-konsoliderad, …-om-ändring-…), not the link text.
#
# All three pages link one shared archive, "Upphävda föreskrifter", which
# `archive_links` already queues -- but its rows link the /download/ PDF itself
# where a landing page is expected, so the landing selector read 1 anchor on a
# page of 122 and the archive delivered nothing for its one request. The
# selector therefore takes a PDF href as well, and `resolve_landing` sniffs
# those bytes and stores the response as the document. That page is the only
# place 32 EIFS designations are published, among them the four föreskrifter
# that repealed the EIFS 2019:1, 2019:2, 2019:4 and 2019:5 we already hold --
# EIFS 2022:7, 2022:8, 2022:9 and 2023:1 (#51). It also carries the STEMFS and
# NUTFS regulations Ei took the nätverksamhet föreskrifter over from, which the
# printed designation keeps under their own samling.
#
# skip_re drops the two rows Ei itself gets wrong. "STEMS 2006:3" is a misprint
# for STEMFS 2006:3 -- the row's own description cell and its file both spell it
# out -- and `series_slug` would answer the misprint with a samling no agency
# ever issued. "STEMFS 2006:6" links STEMFS 2006:5's file, whose masthead reads
# "STEMFS 2006:5"; storing it would publish one regulation's text under
# another's number.
EIFS = Agency(
    fs="eifs", name="Energimarknadsinspektionen", publisher="Energimarknadsinspektionen",
    base_url="https://ei.se",
    index_url="https://ei.se/om-oss/lagar-och-regler/foreskrifter/foreskrifter---el",
    enumerate=indexed_enumerate, resolve=resolve_landing,
    params={"index_urls": [
                "https://ei.se/om-oss/lagar-och-regler/foreskrifter/foreskrifter---el",
                "https://ei.se/om-oss/lagar-och-regler/foreskrifter/foreskrifter---fjarrvarme-och-fjarrkyla",
                "https://ei.se/om-oss/lagar-och-regler/foreskrifter/foreskrifter---naturgas"],
            "link_select": 'a[href*="/publikationer/foreskrifter-"], '
                           'a[href*="/download/"][href$=".pdf"]',
            "pdf_select": 'a[href*="/download/"][href$=".pdf"]',
            "skip_re": r"\bSTEMS \d|\bSTEMFS 2006:6\b",
            "classify": classify_href},
)

def hvmfs_enumerate(session, agency):
    """One DocRef per in-force HVMFS and inherited FIFS base regulation.
    Handles the repeal row that names only its NFS target in anchor text."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    seen = set()
    for a in soup.select(agency.params["link_select"]):
        text = a.get_text(" ", strip=True)
        href = a.get("href", "")
        if "NFS 2008:16" in text:
            yield DocRef(
                basefile="hvmfs/2022:19",
                identifier="HVMFS 2022:19",
                url=harvest.absolute(agency.base_url, href),
                title=text,
            )
            seen.add("hvmfs/2022:19")
            continue
        docref = ref(agency, text, href, seen)
        if docref:
            yield docref


HVMFS = Agency(
    fs="hvmfs", name="Havs- och vattenmyndigheten", publisher="Havs- och vattenmyndigheten",
    base_url="https://www.havochvatten.se",
    index_url="https://www.havochvatten.se/vagledning-foreskrifter-och-lagar/foreskrifter.html",
    enumerate=hvmfs_enumerate, resolve=resolve_landing,
    params={"link_select": 'a[href*="/foreskrifter/register-"]',
            "pdf_select": 'a[href*="/download/"]',
            "classify": classify_file,
            "fs_from_designation": True},
)


# --------------------------------------------------------------------------
# SKSFS (Skogsstyrelsen) -- direct PDFs on one static page (grouped by subject in
# `div.regulation-table-wrapper` tables), no landing pages, no consolidations.
# indexed_enumerate can't be reused: the anchor text of an ändringsföreskrift
# leads with a *colon-formatted reference to the base it amends* ("… (SKSFS
# 2014:12) …") while its own number appears only space-formatted ("SKSFS 2015 4")
# -- so the shared text-first number extraction would misfile every amendment
# onto its base. This bespoke enumerate reads the number from the PDF filename
# slug only (sksfs-YYYY-N-…), which is unambiguous, and skips bilaga attachments.
# --------------------------------------------------------------------------

RE_SKSFS_FILE = re.compile(r"sksfs?-(\d{4})-(\d{1,3})\b")


def skogs_enumerate(session, agency):
    """One DocRef per PDF from Skogsstyrelsen's static register, keyed off the
    filename slug (the link text's colon-reference names the amended base, not the
    document's own number)."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    seen = set()
    for a in soup.select('a[href$=".pdf"][href*="/foreskrifter-efter-amne/"]'):
        href = util.href(a)
        name = harvest.filename(href).lower()
        if "-bilaga" in name:                     # a separately-published annex
            continue
        m = RE_SKSFS_FILE.search(name)
        if not m:
            continue
        arsutgava, lopnummer = m.group(1), str(int(m.group(2)))
        text = a.get_text(" ", strip=True)
        docref = direct_docref(agency, agency.fs, arsutgava, lopnummer,
                               harvest.absolute(agency.base_url, href), seen, title=text)
        if docref:
            yield docref


SKSFS = Agency(
    fs="sksfs", name="Skogsstyrelsen", publisher="Skogsstyrelsen",
    base_url="https://www.skogsstyrelsen.se",
    index_url="https://www.skogsstyrelsen.se/lag-och-tillsyn/forfattningar/",
    enumerate=skogs_enumerate, resolve=resolve_direct,
)


# --------------------------------------------------------------------------
# SGU-FS (Sveriges geologiska undersökning) -- direct PDFs on one static page, but
# each base regulation is a <p> family: the grundföreskrift anchor plus, inline,
# its ändringsföreskrift anchor(s) and a "Konsoliderad version …" anchor. So the
# family is read straight off each <p> into resolve_direct's extra payload
# (regulation_url + consolidations + amendment graph), like a scraped API source.
# The link text carries a clean "SGU-FS YYYY:N" designation on every anchor.
# --------------------------------------------------------------------------

RE_SGU_DESIG = re.compile(r"SGU[- ]FS\s+(\d{4}):(\d+)", re.IGNORECASE)


def sgu_enumerate(session, agency):
    """One DocRef per base SGU-FS regulation, its consolidation + amendments read
    inline from the <p> family that groups them on the single register page."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    seen = set()
    for p in soup.select("div.main-content p"):
        anchors = p.select('a[href$=".pdf"]')
        if not anchors:
            continue
        base = None
        consolidations, amendments = [], []
        for a in anchors:
            text = a.get_text(" ", strip=True)
            url = harvest.absolute(agency.base_url, a["href"])
            m = RE_SGU_DESIG.search(text)
            if re.search(r"konsolider", text, re.IGNORECASE):
                consolidations.append({"url": url})
            elif "ändring" in text.lower():
                amendments.append({"url": url,
                                   "identifier": "SGU-FS %s:%s" % (m.group(1), str(int(m.group(2)))) if m else None})
            elif m:
                base = (m.group(1), str(int(m.group(2))), text, url)
        if base is None:
            continue
        arsutgava, lopnummer, title, url = base
        basefile = "sgufs/%s:%s" % (arsutgava, lopnummer)
        if basefile in seen:
            continue
        seen.add(basefile)
        yield DocRef(basefile=basefile, fs="sgufs",
                     identifier="SGU-FS %s:%s" % (arsutgava, lopnummer),
                     url=url, title=title,
                     extra={"regulation_url": url, "consolidations": consolidations,
                            "amendments": amendments, "title": title,
                            "source_url": agency.index_url})


SGUFS = Agency(
    fs="sgufs", name="Sveriges geologiska undersökning",
    publisher="Sveriges geologiska undersökning",
    base_url="https://www.sgu.se",
    index_url="https://www.sgu.se/om-sgu/verksamhet/foreskrifter/",
    enumerate=sgu_enumerate, resolve=resolve_direct,
    designation="SGU-FS",
)


# --------------------------------------------------------------------------
# DVFS (Domstolsverket) -- bespoke enumerate over a POST JSON search API. The
# register is an Optimizely/Find React SPA whose ordinance search posts to
# /api/search/{pageRootId} (an empty facet array = the whole register), paging
# by skip (100/page). Each hit already carries its landing-page URL (link.url)
# and title (description); the landing hangs one PDF under /globalassets/.../dvfs/,
# resolved by resolve_landing (filename-classified). The register lists every
# DVFS number as its own document -- grundföreskrifter, ändringsföreskrifter and
# allmänna råd alike -- with no consolidated family page, so each is harvested as
# its own base regulation (no amendment graph is published to attach).
# --------------------------------------------------------------------------

def dvfs_enumerate(session, agency):
    """One DocRef per DVFS document, paging Domstolsverket's ordinance search
    API (POST, empty facet body, 100 hits/page, newest-first by ordinanceId)."""
    seen = set()
    skip = 0
    while True:
        data = request(session, "POST", agency.params["api_url"] % skip,
                       parse_json=True, json=[],
                       headers={"Accept": "application/json"})
        items = data["searchResultItems"]
        for r in items:
            docref = harvest.ref(agency, r["link"]["title"], r["link"]["url"],
                                 seen, title=r.get("description"))
            if docref:
                yield docref
        skip += len(items)
        if not items or skip >= data["totalMatching"]:
            return
        time.sleep(0.3)


DVFS = Agency(
    fs="dvfs", name="Domstolsverket", publisher="Domstolsverket",
    base_url="https://www.domstol.se",
    index_url="https://www.domstol.se/om-sveriges-domstolar/for-dig-som-aktor-i-domstol/"
              "stod-for-aktorer-i-domstol/dvfs/",
    enumerate=dvfs_enumerate, resolve=resolve_landing,
    params={"api_url": "https://www.domstol.se/api/search/90578?searchPageId=90578"
                       "&scope=ordinance&skip=%d&take=100&sortMode=ordinanceId&isZip=false",
            "pdf_select": 'a[href*="/dvfs/"][href$=".pdf"]',
            "classify": classify_href},
)

# --------------------------------------------------------------------------
# KVFS (Kriminalvården) -- two listings, because neither is the samling on its
# own.
#
# The förteckning used to link each in-force FARK family straight to its
# konsoliderad PDF under /globalassets/dokument/foreskrifter-konsoliderade/,
# with the "(KVFS YYYY:N, FARK …)" designation in the anchor text, and that is
# the text a reader wants at the family's own url -- a FARK is cited and read
# as the consolidated regulation, the way an SFS lag is. So the förteckning is
# read first and wins wherever it still names a file.
#
# As of 2026-09-16 it names none. The page hangs one PDF, the regelförteckning
# the selector excludes, and the eleven konsoliderade files our own records
# point at are linked from nowhere on the site -- not the förteckning, not the
# sitemap, not the family's own landing page -- though the urls we already hold
# still serve them. The agency's listing of the whole
# samling moved to /foreskrifter-och-allmanna-rad/foreskrifter-i-nummerordning/
# and is a Blazor Server component: the page's HTML carries one
# `<!--Blazor:…-->` marker and an empty `div.contentArea`, and "Visa fler" adds
# ten rows at a time over a SignalR socket. No page parameter, no JSON
# endpoint, nothing an HTTP enumerator can read. The site's sitemap.xml names
# every row's landing page instead -- 119 of them, one per document, each an
# ordinary HTML page hanging that document's own as-published PDF. Reading both
# is what the samling needs: the förteckning for whatever in-force text it
# still names, the sitemap for the 39 amendments and repeal notices it does not
# link at all, each under its own url.
# --------------------------------------------------------------------------

#: A landing page's slug names its document: "kvfs-202414---fark-fangelse" is
#: KVFS 2024:14 and "kvvfs-19903" is KVVFS 1990:3. The first four digits are the
#: årsutgåva, the rest the löpnummer, with no separator between the two.
RE_KVFS_LANDING = re.compile(r"/(kvfs|kvvfs)-(\d{4})(\d+)[-/]", re.IGNORECASE)


def classify_kvfs(a, fs, base_ars, base_lop):
    """Kriminalvårdens landing pages hang exactly one PDF, under a "Ladda ner"
    link whose text says nothing about the file. The page's own heading is the
    document's identity, so that file is its text -- unless the *name* states
    another KVFS number: the page for KVFS 2008:16 links
    kvfs-200818---…-kvfs-200632.pdf, which is KVFS 2008:18's text, and storing
    it would publish 2008:18's words as 2008:16. Dropped, the record carries no
    regulation and parse records a skip -- a visible gap, not a wrong document.

    Nothing else is readable from these names. KVFS 2019:5's file is
    andringsforeskrift-fark-fangelse-2019_5.pdf and KVFS 2026:14's is
    kvfs-2026_-14-andring-fark-uo_slutlig.pdf, which states no number the slug
    regex can read; both are the document's own as-published text."""
    m = harvest.RE_SLUG_NUMBER.search(harvest.filename(a.get("href", "")).lower())
    if m and (m.group(1), str(int(m.group(2)))) != (base_ars, base_lop):
        return None
    return ("regulation", base_ars, base_lop)


def kvfs_enumerate(session, agency):
    """The förteckning's twelve konsoliderade FARK texts, then one landing
    DocRef per further document the site's sitemap names, newest first.

    The förteckning comes first and wins: a family's own url serves the
    consolidated text a reader is looking for, and the landing page beneath it
    serves only the as-published original."""
    seen: set = set()
    refs = []
    for item in harvest.index_soups(session, agency, urls=[agency.index_url]):
        if isinstance(item, harvest.Skip):
            yield item
            continue
        for a in item[1].select(agency.params["link_select"]):
            text = a.get_text(" ", strip=True)
            docref = harvest.ref(agency, text, a.get("href", ""), seen,
                                 title=text, direct=True)
            if docref:
                refs.append(docref)
    for url in re.findall(r"<loc>\s*(.*?)\s*</loc>",
                          request(session, "GET",
                                  agency.params["sitemap_url"]).text):
        m = RE_KVFS_LANDING.search(url[len(agency.params["samling_url"]):]) \
            if url.startswith(agency.params["samling_url"]) else None
        if not m:
            continue        # the six subject index pages, which name no document
        fs = m.group(1).lower()
        basefile = "%s/%s:%d" % (fs, m.group(2), int(m.group(3)))
        if basefile in seen:
            continue        # the förteckning already gave this family its text
        seen.add(basefile)
        refs.append(DocRef(basefile=basefile, fs=(fs if fs != agency.fs else None),
                           identifier="%s %s:%d" % (fs.upper(), m.group(2),
                                                    int(m.group(3))),
                           url=url))
    assert refs, "kriminalvarden.se lists no föreskrift on either page"
    yield from harvest.newest_first(refs)


def kvfs_resolve(session, agency, ref, root, delay=0.5, *, log=print, rejects=None):
    """A förteckning row carries its PDF url already; a sitemap row is a landing
    page to read it off. Which one a DocRef is says which resolver it takes.

    A konsoliderad version already stored is kept, whether or not the page still
    links it. It is the best text of that regulation we have, and the publisher
    is under no duty to serve it for ever: Kriminalvården unlisted all eleven of
    its FARK consolidations, which now answer only at the urls our own records
    remember. They keep their own file name -- a consolidation is a different
    version from the as-published text and never shares its name."""
    path = record_path(root, ref.fs or agency.fs, ref.basefile)
    held = json.loads(compress.read_text(path)) if compress.exists(path) else {}
    kept = [c for c in (held.get("files") or {}).get("consolidation", [])
            if compress.exists(Path(root) / (ref.fs or agency.fs) / c["name"])]
    resolve = resolve_direct if ref.extra.get("regulation_url") else resolve_landing
    record = resolve(session, agency, ref, root, delay, log=log, rejects=rejects)
    for c in kept:
        if not any(e["url"] == c["url"] for e in record["files"]["consolidation"]):
            record["files"]["consolidation"].append(c)
    if kept:
        write_record(path, record)
    return record


KVFS = Agency(
    fs="kvfs", name="Kriminalvården", publisher="Kriminalvården",
    base_url="https://www.kriminalvarden.se",
    index_url="https://www.kriminalvarden.se/om-oss/styrning-och-uppfoljning/"
              "kriminalvardens-foreskrifter/",
    enumerate=kvfs_enumerate, resolve=kvfs_resolve,
    # the selector excludes the regelförteckning under /regelverk/
    params={"link_select": 'a[href*="/globalassets/dokument/foreskrifter"][href$=".pdf"]',
            "direct": True,
            "sitemap_url": "https://www.kriminalvarden.se/"
                           "sitemap_kriminalvarden.se.xml",
            "samling_url": "https://www.kriminalvarden.se/om-oss/"
                           "styrning-och-uppfoljning/foreskrifter-och-allmanna-rad/"
                           "kriminalvardens-forfattningssamling/",
            # the one PDF a landing page hangs, and nothing the chrome around it
            # may add later
            "pdf_select": 'div.regulationPage a[href$=".pdf"]',
            "classify": classify_kvfs},
)

# indexed + DIRECT. A Sitevision document listing whose rows link each
# föreskrift straight to its /download/ PDF; the anchor text ends with the
# "… KFMFS YYYY:N | pdf | NN kB" designation. Rows for allmänna råd /
# information without a KFMFS number carry no designation and are dropped by
# ref (no number to key on).
KFMFS = Agency(
    fs="kfmfs", name="Kronofogdemyndigheten", publisher="Kronofogdemyndigheten",
    base_url="https://www.kronofogden.se",
    index_url="https://www.kronofogden.se/om-kronofogden/dina-rattigheter-lagar-och-regler/"
              "foreskrifter-allmanna-rad-och-meddelanden",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    params={"link_select": 'div.documentList a[href*="/download/"]', "direct": True},
)


# --------------------------------------------------------------------------
# KBVFS (Kustbevakningen) -- bespoke enumerate: the filterable "gällande"
# register is a JS table whose rows are non-anchor elements carrying the PDF URL
# in a data-href attribute (and "KBVFS YYYY:N …" in the row text), so the generic
# indexed_enumerate (which reads href) can't see them. The data-href is the PDF
# itself (no landing), so each row builds a direct DocRef for resolve_direct.
# --------------------------------------------------------------------------

def kbvfs_enumerate(session, agency):
    """One direct DocRef per KBVFS row, reading the PDF URL from data-href and
    the designation from the row text."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    seen = set()
    for row in soup.select("[data-href]"):
        text = row.get_text(" ", strip=True)
        docref = harvest.ref(agency, text, row["data-href"], seen,
                             title=text, direct=True)
        if docref:
            yield docref


KBVFS = Agency(
    fs="kbvfs", name="Kustbevakningen", publisher="Kustbevakningen",
    base_url="https://www.kustbevakningen.se",
    index_url="https://www.kustbevakningen.se/om-oss/kustbevakningens-forfattningssamling/",
    enumerate=kbvfs_enumerate, resolve=resolve_direct,
)


# --------------------------------------------------------------------------
# FFS (Försvarsmakten) -- API-direct over Episerver/Optimizely Content Delivery.
# The four "Gällande FFS <period>" listing pages are JS (documentCategoryList),
# each fetching /api/episerver/v3.0/content/<pageId>?expand=PDFFilesArea; the
# JSON's `documentInfo` carries one entry per FFS text (name, preamble title,
# direct PDF url), so there is no landing page -- resolve_direct downloads
# straight from the listing. The samling also hangs FIB (Försvarets interna
# bestämmelser) documents; only FFS is in scope, so FIB-named rows are dropped.
# --------------------------------------------------------------------------

FFS_API = "https://www.forsvarsmakten.se/api/episerver/v3.0/content/%s?expand=PDFFilesArea"
FFS_PAGE_IDS = ["2562", "2563", "2564", "2565"]   # 1978-94, 1995-2011, 2012-13, 2014-


RE_FFS_VARIANT = re.compile(r"konsolider|rättels", re.IGNORECASE)


def ffs_enumerate(session, agency):
    """One DocRef per FFS text across the four Episerver listing pages; `ref`
    reads the number from the name ("FFS 2017:5") or, failing that, the PDF
    filename slug (bare-numbered rows like "2013:3" -> ffs-2013-03.pdf)."""
    seen = set()
    for pid in agency.params["page_ids"]:
        data = request(session, "GET", agency.params["api_url"] % pid,
                       parse_json=True, headers={"Accept": "application/json"})
        for doc in data.get("documentInfo", []):
            name = (doc.get("name") or "").strip()
            if name.upper().startswith("FIB"):     # interna bestämmelser, out of scope
                continue
            # the listing carries a konsoliderad text and a rättelseblad under
            # the document's own number, and `ref` keeps whichever row comes
            # first -- which stored the konsoliderad text as FFS 2019:3 and the
            # rättelse as FFS 2021:2 instead of the law. The rättelse row names
            # itself ("FFS 2021:2 rättelse"), but the konsoliderad row is named
            # only "FFS 2019:03" -- its marker is in the filename
            # (ffs-2019-03-konsoliderad.pdf) -- so both name and filename are
            # read. Every variant row in the listing has a plain row for the
            # same number (measured: 0 of 131 numbers are variant-only), so
            # dropping it loses nothing.
            if RE_FFS_VARIANT.search(name) \
                    or RE_FFS_VARIANT.search(harvest.filename(doc.get("url", ""))):
                continue
            docref = harvest.ref(agency, name, doc.get("url", ""), seen,
                                 title=doc.get("preamble"), direct=True)
            if docref:
                yield docref


FFS = Agency(
    fs="ffs", name="Försvarsmakten", publisher="Försvarsmakten",
    base_url="https://www.forsvarsmakten.se",
    index_url="https://www.forsvarsmakten.se/om-forsvarsmakten/myndighetsinformation/dokument/",
    enumerate=ffs_enumerate, resolve=resolve_direct,
    params={"api_url": FFS_API, "page_ids": FFS_PAGE_IDS},
)

# indexed + DIRECT. A single static page lists the few in-force föreskrifter as
# direct /globalassets/ PDF links; the base number comes from the filename slug
# (forfattningssamling-kfs-2017-1.pdf) or a bare "(2020:1)" in the link text
# (kfs120.pdf). No consolidations published.
KFS = Agency(
    fs="kfs", name="Kommerskollegium", publisher="Kommerskollegium",
    base_url="https://www.kommerskollegium.se",
    index_url="https://www.kommerskollegium.se/uppdrag/forfattningssamling/",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href$=".pdf"][href*="kfs"]', "direct": True},
)

# indexed + DIRECT. A static "föreskrifter" page lists the in-force MIGRFS texts
# as direct /download/<node>/MIGRFS_YYYY_N.pdf links; the number comes from the
# "MIGRFS YYYY:N" link text. One row keeps the old numbering ("MIGRFS 5/2011" ->
# migrfs052011.pdf), which `harvest.ref` reads because series.json declares
# migrfs's `number_form` (harvest.LOPNUMMER_FIRST); it used to be skipped.
#
# The page's other pointer is a "Förteckning" register published as an .xlsx. It
# names 195 designations, 85 of them documents we do not hold -- and the site
# serves none of those 85. Sitevision addresses a file by node id alone, every
# delisted node answers 404 (including nodes for documents we *do* hold, such as
# MIGRFS 2013:1), and the site's own search index holds exactly the 30 MIGRFS
# files this page links. The register names no url of its own, so no enumerate,
# selector or spreadsheet reader can recover them from the publisher (#75).
MIGRFS = Agency(
    fs="migrfs", name="Migrationsverket", publisher="Migrationsverket",
    base_url="https://www.migrationsverket.se",
    index_url="https://www.migrationsverket.se/om-migrationsverket/styrning-och-uppfoljning/foreskrifter.html",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href*="migrfs" i][href$=".pdf"]', "direct": True},
)


# --------------------------------------------------------------------------
# ÅFS (Åklagarmyndigheten) -- bespoke enumerate + DIRECT. A single Sitevision
# page server-renders every numbered författning as a direct /globalassets/ PDF
# anchor (an <h2> designation + a title <p>). The generic path can't be used:
# the fs slug must transliterate å ("ÅFS" -> "aafs", NOT "afs" which collides
# with Arbetsmiljöverkets AFS; predecessor "RÅFS" -> "raafs"), and the printed
# identifier must stay "ÅFS"/"RÅFS", neither of which agency.fs.upper() yields.
# Consolidated in-force texts live on a separate page and are not harvested.
# --------------------------------------------------------------------------

RE_AAFS_DESIG = re.compile(r"\b(RÅFS|ÅFS)\s*(\d{4}):(\d+)")
# printed designation -> (fs slug transliterating å->aa, identifier prefix)
AAFS_SERIES = {"ÅFS": ("aafs", "ÅFS"), "RÅFS": ("raafs", "RÅFS")}


def aafs_enumerate(session, agency):
    """One DocRef per numbered författning off Åklagarmyndighetens single listing
    page; routes ÅFS vs its RÅFS predecessor to their own (transliterated) fs."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    seen = set()
    for a in soup.find_all("a", href=True):
        head = a.find(["h2", "h3"])
        m = RE_AAFS_DESIG.match(head.get_text(" ", strip=True)) if head else None
        if not m:
            continue
        fs, prefix = AAFS_SERIES[m.group(1)]
        year, lop = m.group(2), str(int(m.group(3)))
        title_p = next((p.get_text(" ", strip=True) for p in a.find_all("p")
                        if not re.match(r"Storlek|Publicerad", p.get_text(strip=True))), None)
        docref = direct_docref(agency, fs, year, lop,
                               harvest.absolute(agency.base_url, a["href"]), seen,
                               identifier="%s %s:%s" % (prefix, year, lop), title=title_p)
        if docref:
            yield docref


AAFS = Agency(
    fs="aafs", name="Åklagarmyndigheten", publisher="Åklagarmyndigheten",
    base_url="https://www.aklagare.se",
    index_url="https://www.aklagare.se/om-oss/dokument/forfattningssamling",
    enumerate=aafs_enumerate, resolve=resolve_direct,
    designation="ÅFS",
)


# --------------------------------------------------------------------------
# PRVFS (Patent- och registreringsverket) -- bespoke enumerate + DIRECT. The
# "Avdelning A1 - gällande grundförfattningar" page hangs the base PDFs straight
# (no landing). Each entry's designation lives in the anchor text as a bare
# "YYYY:N" ("2026:2, P:144"); two anchors are a stray second PDF in another
# entry's paragraph with empty text, whose number is only in the 2-digit-year
# filename ("25prvfs-4_p142.pdf" -> 2025:4) -- so a filename fallback is needed,
# which the generic indexed_enumerate can't do (it wants a 4-digit-year slug).
# --------------------------------------------------------------------------

RE_PRV_TEXT = re.compile(r"(\d{4}):(\d+)")
RE_PRV_FILE = re.compile(r"/(\d{2})prvfs-?(\d+)_", re.IGNORECASE)


def prvfs_enumerate(session, agency):
    """One DocRef per PRVFS författning from Avdelning A1 and from Avdelning C
    (upphävda författningar), which A1 links. Number from the anchor's bare
    "YYYY:N", else the 2-digit-year filename slug (pivot at 50: 77->1977,
    25->2025) for the stray empty-text second links.

    The anchor text is normalised first. A1 prints one row as "1977: 1, M:1",
    with a space after the colon, and the space alone dropped PRVFS 1977:1 --
    the act PRVFS 2023:1 names as the one it repeals.

    A full walk (a first harvest or ``--force``) reaches Avdelning C; an
    incremental run stops in Avdelning A1 before the queue gets to it
    (:func:`harvest.archive_links`)."""
    seen = set()

    def page_refs(soup):
        for a in soup.select('a[href*="/prvfs/"][href$=".pdf"]'):
            href = util.href(a)
            title = harvest.normalise(a.get_text(" ", strip=True))
            m = RE_PRV_TEXT.search(title)
            if m:
                year, lop = m.group(1), str(int(m.group(2)))
            else:
                fm = RE_PRV_FILE.search(href)
                if not fm:
                    continue
                yy = int(fm.group(1))
                year, lop = str(1900 + yy if yy > 50 else 2000 + yy), str(int(fm.group(2)))
            docref = direct_docref(agency, agency.fs, year, lop,
                                   harvest.absolute(agency.base_url, href), seen,
                                   title=title or None)
            if docref:
                yield docref

    urls = agency.params.get("index_urls", [agency.index_url])
    return harvest.index_refs(session, agency, page_refs, urls=urls)


PRVFS = Agency(
    fs="prvfs", name="Patent- och registreringsverket",
    publisher="Patent- och registreringsverket",
    base_url="https://www.prv.se",
    index_url="https://www.prv.se/sv/om-oss/var-verksamhet/styrdokument/"
              "prvs-forfattningssamling/avdelning-a1---gallande-grundforfattningar/",
    enumerate=prvfs_enumerate, resolve=resolve_direct,
    params={
        "index_urls": [
            "https://www.prv.se/sv/om-oss/var-verksamhet/styrdokument/"
            "prvs-forfattningssamling/avdelning-a1---gallande-grundforfattningar/",
            "https://www.prv.se/sv/om-oss/var-verksamhet/styrdokument/"
            "prvs-forfattningssamling/avdelning-a2---gallande-andringsforfattningar/",
        ],
    },
)


# --------------------------------------------------------------------------
# RA-FS / RA-MS (Riksarkivet) -- API-direct over the föreskrifter subdomain's
# Angular backend: GET api/{series}/sok?...&sokBlandGiltiga=true returns the whole
# valid corpus as `traffLista`; each PDF is fetched by api/{series}/pdf/{path}.
# One shared enumerate drives both series (two Agency instances, cf. PMFS/RPSFS).
# RA-MS (myndighetsspecifika arkivföreskrifter/gallringsbeslut) is a distinct
# numbered series agencies cite ("RA-MS 2020:x") with its own PDFs, so it is its
# own fs "rams" rather than being folded into RA-FS. Each list entry is a numbered
# act; entries whose nummer == grundforfattning are base regulations, the rest are
# amendments grouped under their base (huvuddokument typId 2 = text, 1 = consolidated).
# --------------------------------------------------------------------------

RA_API = "https://foreskrifter.riksarkivet.se/api/"
RA_SOK = ("%s%s/sok?nummer=&rubrik=&fulltext=&myndighet=&arkivbildare="
          "&sokBlandGiltiga=true")


def _ra_pdf_url(series, huvuddokument, typ_id):
    """The api/{series}/pdf/{encoded-path} URL for the first huvuddokument of a
    given typId (2 = the författning text, 1 = the konsoliderad version)."""
    for hd in huvuddokument:
        if hd.get("typId") == typ_id and hd.get("publicerad") and hd.get("path"):
            return RA_API + series + "/pdf/" + quote(hd["path"], safe="")
    return None


def ra_enumerate(session, agency):
    """One DocRef per Riksarkivet grundförfattning of ``params['series']``
    (rafs/rams), consolidation + amendments attached from the shared corpus."""
    series = agency.params["series"]
    items = request(session, "GET", RA_SOK % (RA_API, series), parse_json=True)["traffLista"]
    family = {}
    for it in items:
        family.setdefault(it.get("grundforfattning"), []).append(it)
    for it in items:
        if it.get("nummer") != it.get("grundforfattning"):
            continue                              # an amendment, listed under its base
        m = re.match(r"(\d{4}):(\d+)$", it["nummer"])
        if not m:
            continue
        year, lop = m.group(1), str(int(m.group(2)))
        hd = it.get("huvuddokument", [])
        amendments = [{"identifier": "%s %s" % (agency.designation, x["nummer"]),
                       "url": _ra_pdf_url(series, x.get("huvuddokument", []), 2)}
                      for x in family.get(it["nummer"], []) if x.get("nummer") != it["nummer"]]
        cons = _ra_pdf_url(series, hd, 1)
        yield DocRef(
            basefile="%s/%s:%s" % (agency.fs, year, lop),
            identifier="%s %s:%s" % (agency.designation, year, lop),
            url=agency.index_url, title=it.get("rubrik"),
            extra={"regulation_url": _ra_pdf_url(series, hd, 2),
                   "consolidations": [{"url": cons}] if cons else [],
                   "amendments": amendments, "title": it.get("rubrik"),
                   "source_url": agency.index_url})


RAFS = Agency(
    fs="rafs", name="Riksarkivet", publisher="Riksarkivet",
    base_url="https://foreskrifter.riksarkivet.se",
    index_url="https://foreskrifter.riksarkivet.se/rafs",
    enumerate=ra_enumerate, resolve=resolve_direct,
    params={"series": "rafs"}, designation="RA-FS",
)

RAMS = Agency(
    fs="rams", name="Riksarkivet (myndighetsspecifika föreskrifter)",
    publisher="Riksarkivet",
    base_url="https://foreskrifter.riksarkivet.se",
    index_url="https://foreskrifter.riksarkivet.se/rams",
    enumerate=ra_enumerate, resolve=resolve_direct,
    params={"series": "rams"}, designation="RA-MS",
)


# --------------------------------------------------------------------------
# RFS (Riksdagsförvaltningen) -- API-direct over riksdagen.se's open dokument-
# lista JSON API (doktyp=rfs, paginated newest-first). Each hit is a numbered RFS
# act carrying its PDF in `filbilaga.fil`; the series is published flat (base regs
# and ändringsföreskrifter each get their own RFS number and PDF, with no family
# link in the API), so -- like LMFS -- each number is its own DocRef. Non-numbered
# entries (the "RFS-register" index, rm='zz') are skipped.
# --------------------------------------------------------------------------

RFS_API = ("https://data.riksdagen.se/dokumentlista/?doktyp=rfs&utformat=json"
           "&sz=200&sort=datum&sortorder=desc&p=%d")


def rfs_enumerate(session, agency):
    """One DocRef per numbered RFS act, walking the paginated dokumentlista API."""
    seen = set()
    page = 1
    while True:
        dl = request(session, "GET", RFS_API % page, parse_json=True)["dokumentlista"]
        docs = dl.get("dokument", [])
        if not docs:
            return
        for d in docs:
            year, lop = str(d.get("rm", "")), str(d.get("beteckning", ""))
            if not (re.fullmatch(r"\d{4}", year) and lop.isdigit()):
                continue                          # register/other non-numbered entry
            lop = str(int(lop))
            basefile = "%s/%s:%s" % (agency.fs, year, lop)
            if basefile in seen:
                continue
            seen.add(basefile)
            fil = (d.get("filbilaga") or {}).get("fil") or []
            pdf = next((f["url"] for f in fil if f.get("typ") == "pdf"), None)
            yield DocRef(
                basefile=basefile, identifier="RFS %s:%s" % (year, lop),
                url=pdf or "", title=d.get("titel"),
                extra={"regulation_url": pdf, "title": d.get("titel"),
                       "source_url": "https://data.riksdagen.se/dokument/%s" % d.get("dok_id")})
        if int(dl.get("@sida", 1)) >= int(dl.get("@sidor", 1)):
            return
        page += 1


RFS = Agency(
    fs="rfs", name="Riksdagsförvaltningen", publisher="Riksdagsförvaltningen",
    base_url="https://data.riksdagen.se",
    index_url="https://data.riksdagen.se/dokumentlista/?doktyp=rfs",
    enumerate=rfs_enumerate, resolve=resolve_direct,
)

# indexed + DIRECT. A single static page lists the whole samling as direct PDF
# links under .../forfattningssamling/{agency}/*.pdf; the KRFS samling is shared
# by several culture-sector agencies (Kulturrådet, Konstnärsnämnden, MTM,
# Musikverket, Riksantikvarieämbetet), all KRFS-numbered under one fs. Every
# anchor text starts "KRFS YYYY:N", so the generic direct enumerate reads the
# number straight off it (MTM files like "2025_3-1.pdf" carry no designation in
# the filename, but the text always does).
KRFS = Agency(
    fs="krfs", name="Statens kulturråd", publisher="Statens kulturråd",
    base_url="https://www.kulturradet.se",
    index_url="https://www.kulturradet.se/om-oss/forfattningssamling/",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href*="forfattningssamling-dokument"][href$=".pdf"]',
            "direct": True},
)


# --------------------------------------------------------------------------
# BFNAR (Bokföringsnämnden) -- a flat WordPress list of direct-linked PDFs, one
# per numbered allmänt råd (grund *and* ändring alike carry their own BFNAR
# number, so every PDF is a document in its own right). The designation is
# "BFNAR", not "*FS", so the generic RE_FS_NUMBER helpers don't apply and the
# link text names the *amended* råd, not the file's own number -- the only
# reliable own-number signal is the filename slug, in three shapes
# (bfnar-2026-1 / bfnar2025-4 / bfnar17-7, the last with a 2-digit year). A
# konsoliderad ("kons") file attaches to its grund's base; there are no landing
# pages, so resolve_direct downloads straight off the listing.
# --------------------------------------------------------------------------

RE_BFNAR_NUM = re.compile(r"bfnar[-_]?(\d{2,4})[-_]?(\d{1,3})", re.IGNORECASE)


def _bfnar_number(name):
    """(year, lopnummer) a BFNAR filename names as its *own* number. Clean
    filenames start with the own number (``bfnar17-7``, ``bfnar16-5-andring-i-…``);
    the two descriptive slugs (``…-bfnar-13-4``) carry the amended råd first and
    the own number last, so take the first match when the name starts ``bfnar``,
    else the last. 2-digit years are 20YY (the series began in 2000)."""
    matches = RE_BFNAR_NUM.findall(name)
    if not matches:
        return None
    yy, lop = matches[0] if name.lower().startswith("bfnar") else matches[-1]
    year = yy if len(yy) == 4 else "20" + yy
    return year, str(int(lop))


def bfnar_enumerate(session, agency):
    """One DocRef per distinct BFNAR number, grund + konsoliderad grouped."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    families: dict = {}
    order = []
    for a in soup.select('a[href*="bfnar" i][href$=".pdf" i]'):
        href = util.href(a)
        name = harvest.filename(href).lower()
        number = _bfnar_number(name)
        if number is None:
            continue
        fam = families.setdefault(number, {"regulation": None, "consolidation": [],
                                           "title": a.get_text(" ", strip=True)})
        if number not in order:
            order.append(number)
        url = harvest.absolute(agency.base_url, href)
        if "kons" in name:
            fam["consolidation"].append({"url": url})
        elif fam["regulation"] is None:
            fam["regulation"] = url
    for year, lop in order:
        fam = families[(year, lop)]
        yield DocRef(
            basefile="bfnar/%s:%s" % (year, lop),
            identifier="BFNAR %s:%s" % (year, lop),
            url=fam["regulation"] or (fam["consolidation"][0]["url"] if fam["consolidation"] else ""),
            title=fam["title"],
            extra={"regulation_url": fam["regulation"] or
                   (fam["consolidation"][0]["url"] if fam["consolidation"] else None),
                   "consolidations": fam["consolidation"], "title": fam["title"],
                   "source_url": agency.index_url})


BFNAR = Agency(
    fs="bfnar", name="Bokföringsnämnden", publisher="Bokföringsnämnden",
    base_url="https://www.bfn.se",
    index_url="https://www.bfn.se/redovisningsregler/allmanna-rad/",
    enumerate=bfnar_enumerate, resolve=resolve_direct,
)


# --------------------------------------------------------------------------
# BOLFS (Bolagsverket) -- one Sitevision page, but structured as inline
# landing content: each base regulation is introduced by a heading
# ("Grundföreskriften BOLFS 2004:4"), its amendments and konsoliderad version
# under their own following headings ("Ändringsföreskrifter till BOLFS 2004:4
# …", "Konsoliderad version av BOLFS 2004:4"). The direct-link PDF filenames
# are unreliable (some carry no number: konsoliderad-version-av-…pdf), so the
# number and role come from the nearest heading. A bespoke enumerate walks
# headings + links in document order into resolve_direct's family payload. The
# site gates default requests -> browser UA + sv Accept-Language.
# --------------------------------------------------------------------------

RE_BOLFS = re.compile(r"BOLFS\s+(\d{4}):(\d+)")


def _bolfs_amend_id(href):
    """A BOLFS amendment's own number from its filename's *last* YYYY_N pair
    (``bolfs_2004_4_2006_3`` -> 2006:3), or None when unparseable."""
    nums = re.findall(r"(\d{4})[_-](\d{1,3})", harvest.filename(href))
    return "BOLFS %s:%s" % (nums[-1][0], str(int(nums[-1][1]))) if nums else None


def bolfs_enumerate(session, agency):
    """One DocRef per base BOLFS regulation, grund + konsoliderad + amendment
    refs read off the heading-delimited sections of the single förteckning."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    families: dict = {}
    order = []
    cur = None
    role = "regulation"
    for el in soup.find_all(["h2", "h3", "h4", "a"]):
        if el.name != "a":
            low = el.get_text(" ", strip=True).lower()
            m = RE_BOLFS.search(el.get_text(" ", strip=True))
            if "ändring" in low:
                role = "amendment"
            elif "konsolider" in low:
                role = "consolidation"
            elif m and "grundför" in low or (m and role == "regulation"):
                role = "regulation"
            else:
                continue
            if m:
                cur = (m.group(1), str(int(m.group(2))))
                if cur not in families:
                    families[cur] = {"regulation": None, "consolidation": [], "amendment": []}
                    order.append(cur)
            continue
        if not el.has_attr("href"):
            continue                    # the walk crosses non-link elements
        href = util.href(el)
        if cur is None or "/download/" not in href or ".pdf" not in href.lower():
            continue
        url = harvest.absolute(agency.base_url, href)
        fam = families[cur]
        if role == "regulation":
            if fam["regulation"] is None:
                fam["regulation"] = url
        elif role == "consolidation":
            fam["consolidation"].append({"url": url})
        else:
            fam["amendment"].append({"url": url, "identifier": _bolfs_amend_id(href)})
    for year, lop in order:
        fam = families[(year, lop)]
        yield DocRef(
            basefile="bolfs/%s:%s" % (year, lop),
            identifier="BOLFS %s:%s" % (year, lop),
            url=fam["regulation"] or (fam["consolidation"][0]["url"] if fam["consolidation"] else ""),
            extra={"regulation_url": fam["regulation"] or
                   (fam["consolidation"][0]["url"] if fam["consolidation"] else None),
                   "consolidations": fam["consolidation"], "amendments": fam["amendment"],
                   "source_url": agency.index_url})


BOLFS = Agency(
    fs="bolfs", name="Bolagsverket", publisher="Bolagsverket",
    base_url="https://bolagsverket.se",
    index_url="https://bolagsverket.se/omoss/varverksamhet/styrochplaneringsdokument/"
              "bolagsverketsforeskrifterbolfs.2161.html",
    enumerate=bolfs_enumerate, resolve=resolve_direct,
    transport=Transport(user_agent=BROWSER_UA,
                        headers={"Accept-Language": "sv-SE,sv;q=0.9"}),
)


# --------------------------------------------------------------------------
# CSNFS (Centrala studiestödsnämnden) -- a Sitevision page whose "Fulltext -
# <ämne>" sections list exactly the in-force base regulations, each as a single
# konsoliderad/fulltext PDF (the "Tryckt version" sections below hold the
# separate grund + ändrings-PDFs, folded into the fulltext already). Enumerate
# the Fulltext-section links as the base set; the base number leads each link's
# text ("2001:1 Centrala studiestödsnämndens föreskrifter…"). Direct PDFs, so
# resolve_direct downloads the fulltext as the regulation.
# --------------------------------------------------------------------------

def csnfs_enumerate(session, agency):
    """One DocRef per in-force CSNFS base regulation (its Fulltext PDF) and
    standalone repeal regulations."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    seen = set()
    for a in soup.select('a[href*="/download/"]'):
        href = util.href(a)
        if ".pdf" not in href.lower():
            continue
        text = a.get_text(" ", strip=True)
        head = a.find_previous(["h2", "h3", "h4"])
        head_text = head.get_text(" ", strip=True).lower() if head else ""
        is_fulltext = head_text.startswith("fulltext")
        is_repeal = "upphävande av" in text.lower() or "upphör" in text.lower()
        if not (is_fulltext or is_repeal):
            continue
        m = re.search(r"(\d{4}):(\d+)", text)
        if not m:
            continue
        docref = direct_docref(agency, agency.fs, m.group(1), str(int(m.group(2))),
                               harvest.absolute(agency.base_url, href), seen, title=text)
        if docref:
            yield docref


CSNFS = Agency(
    fs="csnfs", name="Centrala studiestödsnämnden", publisher="Centrala studiestödsnämnden",
    base_url="https://www.csn.se",
    index_url="https://www.csn.se/om-csn/lag-och-ratt/forfattningssamling",
    enumerate=csnfs_enumerate, resolve=resolve_direct,
)

# indexed + DIRECT + fs_from_designation. An Optimizely site listing both the
# RIFS series and its predecessor RNFS (Revisorsnämnden) on one page as direct
# /globalassets/ PDFs with clean "RIFS 2018:1" / "RNFS 1996:1" link text; each
# series keeps its own fs. RNFS base regs are listed konsoliderad-first, so
# dedup keeps the in-force text. skip_re drops the companion
# "Förarbeten"/"Hemställan" PDFs.
RIFS = Agency(
    fs="rifs", name="Revisorsinspektionen", publisher="Revisorsinspektionen",
    base_url="https://www.revisorsinspektionen.se",
    index_url="https://www.revisorsinspektionen.se/regelverk/samtliga-foreskrifter/",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href*="/regelverk/"][href$=".pdf"]', "direct": True,
            "fs_from_designation": True, "skip_re": r"Förarbeten|Hemställan"},
)


# --------------------------------------------------------------------------
# IAFFS (Inspektionen för arbetslöshetsförsäkringen) -- bespoke enumerate: the
# index rows link a landing page /lag-ratt/foreskrifter/iaffs-{year}{lop}/ with
# year+lopnummer fused into the slug (like FFFS), so the generic indexed_enumerate
# can't read the number. Each landing hangs the whole family (grund + konsoliderad
# + ändringar) as /globalassets/dokument/foreskrifter/ links -- some without a
# .pdf suffix and numbered with a hyphen in the link text ("IAFFS 2025-6"), so the
# role + number are read off the filename slug (classify_href), not the link text.
# --------------------------------------------------------------------------

# the landing slug, wherever the listing that links it sits: the archive of
# repealed regulations hangs its rows under its own path segment
# (".../foreskrifter/upphavda-foreskrifter/iaffs-20041/"), so the leading
# separator is not required
RE_IAF_BASE = re.compile(r"foreskrifter/iaffs-(\d{4})(\d+)/?$")


def iaf_enumerate(session, agency):
    """One DocRef per base regulation from IAF's förteckning and from the
    archive of repealed regulations it links (66 designations, none of which
    the in-force listing shows).

    A full walk (a first harvest or ``--force``) reaches that page; an
    incremental run stops in the in-force listing before the queue gets to it
    (:func:`harvest.archive_links`)."""
    seen = set()

    def page_refs(soup):
        for a in soup.find_all("a", href=True):
            href = util.href(a)
            title = a.get_text(" ", strip=True)
            if href.lower().endswith(".pdf") or "/globalassets/" in href:
                desig = harvest.own_designation(title)
                if not desig:
                    num_match = harvest.RE_FS_NUMBER.search(title)
                    if not num_match:
                        continue
                    desig = (num_match.group(1), num_match.group(2), num_match.group(3))
                arsutgava, lopnummer = desig[1], str(int(desig[2]))
            else:
                m = RE_IAF_BASE.search(href)
                if not m:
                    continue
                arsutgava, lopnummer = m.group(1), str(int(m.group(2)))
            basefile = "%s/%s:%s" % (agency.fs, arsutgava, lopnummer)
            if basefile in seen:
                continue
            seen.add(basefile)
            yield DocRef(basefile=basefile,
                         identifier="%s %s:%s" % (agency.fs.upper(), arsutgava, lopnummer),
                         url=harvest.absolute(agency.base_url, href),
                         title=title)

    return harvest.index_refs(session, agency, page_refs)


IAFFS = Agency(
    fs="iaffs", name="Inspektionen för arbetslöshetsförsäkringen",
    publisher="Inspektionen för arbetslöshetsförsäkringen",
    base_url="https://www.iaf.se",
    index_url="https://www.iaf.se/lag-ratt/foreskrifter/",
    enumerate=iaf_enumerate, resolve=resolve_landing,
    params={"pdf_select": 'a[href*="/globalassets/dokument/foreskrifter/"]',
            "classify": classify_href},
)

# indexed + DIRECT: the listing anchors are /link/{uuid}.aspx redirects straight
# to the PDF, and each anchor's own text carries the designation ("IMYFS 2024:1",
# "DIFS 2018:1"). No landing, no consolidations. The page also lists the
# predecessor Datainspektionen series DIFS, so fs_from_designation keeps DIFS
# documents under their own samling rather than collapsing them onto imyfs.
# Non-regulation links (Vägledning) carry no FS number and are dropped by ref.
IMYFS = Agency(
    fs="imyfs", name="Integritetsskyddsmyndigheten",
    publisher="Integritetsskyddsmyndigheten",
    base_url="https://www.imy.se",
    index_url="https://www.imy.se/om-oss/beslut-publikationer-och-remisser/"
              "foreskrifter-och-allmanna-rad/",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href*="/link/"][href$=".aspx"]', "direct": True,
            "fs_from_designation": True},
)


# --------------------------------------------------------------------------
# KAMFS (Kammarkollegiet) -- bespoke enumerate over one static index of direct
# PDF links. Kammarkollegiet hosts several rekvirerande myndigheters föreskrifter
# (Fastighetsmäklarinspektionen, Trafikanalys, Myndigheten för stöd till
# trossamfund, …); they all share the single KAMFS samling, so every document is
# keyed by its own KAMFS number. The row text names that number in a parenthesis
# ("(KAMFS 2024:1)") -- EXCEPT ändrings-/upphävande-rows, whose parenthesis cites
# the *amended* regulation; for those the own number is read from the PDF filename
# slug (kamfs_YYYY-N.pdf) instead. No landing pages, no consolidations published.
# --------------------------------------------------------------------------

RE_KAM_HREF = re.compile(r"kamfs[ _-]?(\d{4})[ _-]?(\d{1,3})", re.IGNORECASE)
RE_KAM_TEXT = re.compile(r"KAMFS\s+(\d{4}):(\d+)")
RE_KAM_AMEND = re.compile(r"ändring|andring|upphäv|upphav", re.IGNORECASE)
RE_KAM_SKIP = re.compile(r"f[öo]rteckning|skriv ut", re.IGNORECASE)


def kam_enumerate(session, agency):
    """One DocRef per KAMFS regulation from Kammarkollegiet's single index."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    seen = set()
    for a in soup.find_all("a", href=True):
        href = util.href(a)
        if not href.split("?")[0].lower().endswith(".pdf"):
            continue
        text = a.get_text(" ", strip=True)
        if RE_KAM_SKIP.search(text):
            continue
        href_num = RE_KAM_HREF.findall(harvest.filename(href))
        text_pair = (m.group(1), m.group(2)) if (m := RE_KAM_TEXT.search(text)) else None
        # an ändrings-/upphävande-row's parenthesis names the amended regulation,
        # not its own number -- take the own number from the filename slug there.
        if RE_KAM_AMEND.search(text):
            pair = href_num[-1] if href_num else text_pair
        else:
            pair = text_pair or (href_num[-1] if href_num else None)
        if pair is None:                        # a numberless companion PDF
            continue
        arsutgava, lopnummer = pair
        lopnummer = str(int(lopnummer))
        docref = direct_docref(agency, agency.fs, arsutgava, lopnummer,
                               harvest.absolute(agency.base_url, href), seen, title=text)
        if docref:
            yield docref


KAMFS = Agency(
    fs="kamfs", name="Kammarkollegiet", publisher="Kammarkollegiet",
    base_url="https://www.kammarkollegiet.se",
    index_url="https://www.kammarkollegiet.se/om-oss/kammarkollegiets-forfattningssamling-kamfs",
    enumerate=kam_enumerate, resolve=resolve_direct,
)

# indexed + DIRECT: one static page of direct PDF links under
# /forfattningssamling/kkvfs_YYYY-N.pdf. Base rows name "KKVFS YYYY:N" in the
# text, but an upphävande row names the regulation it *repeals* ("Upphävande av
# … (KKVFS 2015:2)" linking kkvfs_2021-2.pdf), which minted the repeal document
# under its target's number; the filename always names the PDF's own number, so
# ``number_from_slug`` makes it win. Which documents are in force is not read
# off the page's "Gällande …" headings: the repeal documents state it
# themselves ("… (KKVFS 2015:2) … ska upphöra att gälla"), which parse.py turns
# into upphaver relations. konkurrensverket.se sits behind a Cloudflare
# front that 403s HTTP/1.1 and only serves HTTP/2, which requests/urllib3 cannot
# speak, so this agency's transport sets ``client="httpx"``: harvest() builds
# the session with lib.net.make_http2_session (the httpx HTTP/2 client) instead
# of a requests Session, and the shared engine runs unchanged over it.
KKVFS = Agency(
    fs="kkvfs", name="Konkurrensverket", publisher="Konkurrensverket",
    base_url="https://www.konkurrensverket.se",
    index_url="https://www.konkurrensverket.se/om-oss/forfattningssamling/",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    transport=Transport(user_agent=BROWSER_UA, client="httpx"),
    params={"link_select": 'a[href*="/forfattningssamling/kkvfs"][href$=".pdf"]',
            "direct": True, "number_from_slug": True},
)


# --------------------------------------------------------------------------
# STFS (Sametinget) -- the whole samling (grund + ändring, flat, no landing
# pages) is served by a Sitevision document-bank servlet returning the result
# list as an HTML fragment inside JSON, paged by ``idx`` (10/page). Each row's
# <h3> opens with the document's own designation ("STFS 2025:1 …") and its
# linkCol anchor is the PDF itself, so it's read straight into resolve_direct.
# --------------------------------------------------------------------------

def stfs_enumerate(session, agency):
    """One DocRef per STFS document from the DocBankServlet, walking ``idx``
    pages until one returns no rows."""
    seen = set()
    idx = 1
    while True:
        data = request(session, "GET", "%s?q=&path=/dokumentbank&cat=%s&subCat=&idx=%d"
                       % (agency.params["servlet_url"], agency.params["cat"], idx),
                       parse_json=True)
        items = BeautifulSoup(data["html"], "html.parser").select("div.item")
        if not items:
            return
        for it in items:
            head, link = it.find("h3"), it.select_one("div.links a[href]")
            if not head or not link:
                continue
            text = head.get_text(" ", strip=True)
            docref = harvest.ref(agency, text, link["href"], seen, title=text, direct=True)
            if docref:
                yield docref
        idx += 1
        time.sleep(0.3)


STFS = Agency(
    fs="stfs", name="Sametinget", publisher="Sametinget",
    base_url="https://sametinget.se",
    index_url="https://sametinget.se/dokumentbank?cat=72",
    enumerate=stfs_enumerate, resolve=resolve_direct,
    params={"servlet_url": "https://sametinget.se/servlet/DocBankServlet", "cat": "72"},
    # the servlet answers the default browser UA from a client that is not a
    # browser with 429 on the first request (since 2026-09) and serves the
    # honest harvester UA -- `Transport()`'s default; measured with both
    # requests and httpx on 2026-09-27
    transport=Transport(),
)


# --------------------------------------------------------------------------
# SJÖFS (Sjöfartsverket) -- a two-level static site: the systematisk förteckning
# links ~21 subject-category subpages, each listing its in-force SJÖFS as bare
# "YYYY:N" anchors straight to the PDF under /globalassets/om-oss/lagrum/. (Most
# maritime rules moved to Transportstyrelsens TSFS in 2009; this harvests the
# SJÖFS Sjöfartsverket still publishes.) The two-level crawl is not a generic
# shape, so a thin bespoke enumerate discovers the categories then reuses ref;
# resolve_direct downloads. Pre-1970 texts with a letter lopnummer ("1952:A9")
# carry no plain YYYY:N and are skipped.
# --------------------------------------------------------------------------

def sjofs_enumerate(session, agency):
    """One direct DocRef per SJÖFS, crawling each subject-category subpage found
    on the systematisk förteckning."""
    p = agency.params
    idx = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    cats, seen_cat = [], set()
    for a in idx.select(p["category_select"]):
        raw = a.get("href") or ""
        assert isinstance(raw, str)
        href = raw.split("#")[0].rstrip("/")
        if href and not href.endswith(p["category_root"]) and href not in seen_cat:
            seen_cat.add(href)
            cats.append(href)
    seen = set()
    for cat in cats:
        soup = BeautifulSoup(request(session, "GET", harvest.absolute(agency.base_url, cat)).text,
                             "html.parser")
        for a in soup.select(p["link_select"]):
            text = a.get_text(" ", strip=True)
            docref = harvest.ref(agency, text, a.get("href", ""), seen, title=text, direct=True)
            if docref:
                yield docref
        time.sleep(0.3)


SJOFS = Agency(
    fs="sjofs", name="Sjöfartsverket", publisher="Sjöfartsverket",
    base_url="https://www.sjofartsverket.se",
    index_url="https://www.sjofartsverket.se/sv/om-oss/lagrum/systematisk-forteckning-n/",
    enumerate=sjofs_enumerate, resolve=resolve_direct, designation="SJÖFS",
    params={"category_select": 'a[href*="/systematisk-forteckning-n/"]',
            "category_root": "systematisk-forteckning-n",
            "link_select": 'a[href*="/globalassets/om-oss/lagrum/"][href$=".pdf"]'},
)


# --------------------------------------------------------------------------
# Shared enumerate for TPPVFS + VRFS: a Sitevision /download/ index whose row
# text names the *base* regulation an ändringsföreskrift amends before its own
# number ("…ändring i … (VRFS 2013:1) … (VRFS 2024:1)"), so the document's own
# designation is the LAST "XXFS YYYY:N" in the text -- not the first ref would
# otherwise take. We hand ref just that last designation; direct + resolve_direct.
# --------------------------------------------------------------------------


def last_designation_enumerate(session, agency):
    """One direct DocRef per row of a /download/ index, keyed on the LAST FS
    designation in the row text (the document's own number).

    The index page and the archive of repealed regulations it links are read
    the same way. An archive row can name its designation only in the PDF's
    filename (Pliktverket's "UPPHÄVD_TRMFS 2017_2.pdf" has a title as link
    text), so the filename is read when the text names none.

    A full walk (a first harvest or ``--force``) reaches that page; an
    incremental run stops in the in-force listing before the queue gets to it
    (:func:`harvest.archive_links`)."""
    seen = set()

    def page_refs(soup):
        for a in soup.select(agency.params["link_select"]):
            text = a.get_text(" ", strip=True)
            href = a.get("href", "")
            matches = harvest.RE_FS_NUMBER.findall(text) \
                or RE_FILE_DESIGNATION.findall(harvest.filename(href))
            if not matches:
                continue
            prefix, year, lop = matches[-1]
            docref = harvest.ref(agency, "%s %s:%s" % (prefix, year, lop),
                                 href, seen, title=text, direct=True)
            if docref:
                yield docref

    return harvest.index_refs(session, agency, page_refs)


# TPPVFS (Totalförsvarets plikt- och prövningsverk) -- tiny samling on one page;
# its rows mix the current TPPVFS with the predecessor TRMFS (Totalförsvarets
# rekryteringsmyndighet), so fs_from_designation keeps each under its own fs.
TPPVFS = Agency(
    fs="tppvfs", name="Totalförsvarets plikt- och prövningsverk",
    publisher="Totalförsvarets plikt- och prövningsverk",
    base_url="https://www.pliktverket.se",
    index_url="https://www.pliktverket.se/om-myndigheten/vart-uppdrag/lag-och-ratt/foreskrifter",
    enumerate=last_designation_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href*="/download/"][href$=".pdf"]',
            "fs_from_designation": True},
)


# VRFS (Vetenskapsrådet) -- one page, /download/ PDFs; the samling also carries
# Etikprövningsmyndighetens föreskrifter, but those are *numbered VRFS* too, so
# it is a single vrfs samling (no fs_from_designation).
VRFS = Agency(
    fs="vrfs", name="Vetenskapsrådet", publisher="Vetenskapsrådet",
    base_url="https://www.vr.se",
    index_url="https://www.vr.se/om-vetenskapsradet/styrande-dokument/vetenskapsradets-forfattningssamling.html",
    enumerate=last_designation_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href*="/download/"][href$=".pdf"]'},
)

# VALFS (Valmyndigheten) -- one page listing the samling as /download/ PDFs whose
# text carries "VALFS YYYY:N" (own number always first, no base-ref prefix), so
# the generic indexed_enumerate + direct fits; the valfs filename filter drops
# the page's external SFS/RA-MS links.
VALFS = Agency(
    fs="valfs", name="Valmyndigheten", publisher="Valmyndigheten",
    base_url="https://www.val.se",
    index_url="https://www.val.se/det-svenska-valsystemet/grunderna-i-det-svenska-valsystemet/lagar-och-regler",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href*="/download/"][href*="valfs" i]', "direct": True},
)


# --------------------------------------------------------------------------
# MEMYFS (Mediemyndigheten) -- a single static page of DIRECT PDF links, no
# landing pages and no API. One flat "Lagar, förordningar och föreskrifter" page
# hangs every föreskrift PDF (grund, ändring and upphävande alike, each its own
# record like Riksgälden's RGKFS). The page also carries two predecessor series:
# MPRTFS (Myndigheten för press, radio och tv) and MRTVFS (Myndigheten för radio
# och tv), so a bespoke enumerate reads each PDF's designation -- accepting the
# ':'/'-'/'_' separators the site mixes in link text *and* filenames -- and keeps
# each document under its own fs (like MCFFS's fs_from_designation) rather than
# collapsing the predecessors onto memyfs. Law/förordning links (riksdagen.se,
# SFS PDFs) carry no such designation and are skipped for free.
# --------------------------------------------------------------------------

RE_MEMY_DESIG = re.compile(r"(MEMYFS|MPRTFS|MRTVFS)[\s_-]*(\d{4})[:._\- ]*(\d{1,3})",
                           re.IGNORECASE)
MEMY_SERIES = {"MEMYFS", "MPRTFS", "MRTVFS"}


def memy_enumerate(session, agency):
    """One DocRef per föreskrift PDF on Mediemyndigheten's flat listing, each
    filed under its own series (MEMYFS / predecessor MPRTFS / MRTVFS).

    A row names more than one document. "Föreskrifter om upphävande av MPRTFS
    2019:3 om mediestöd (MPRTFS 2021:1)" is MPRTFS 2021:1; taking the leftmost
    designation filed it as MPRTFS 2019:3 and then dropped the real MPRTFS
    2019:3 as a duplicate basefile. :func:`harvest.own_designation` places each
    designation against the words around it. The filename
    ("...-memyfs-2025_3.pdf") is read only when the text names none."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    seen = set()
    for a in soup.select('a[href$=".pdf"], a[href$=".PDF"]'):
        href = util.href(a)
        if "/Recycle-Bin/" in href:              # trashed duplicates, often 404
            continue
        title = a.get_text(" ", strip=True)
        own = harvest.own_designation(title)
        if own is None or own[0].upper() not in MEMY_SERIES:
            # the row cites a law or another agency's föreskrift before its own
            m = RE_MEMY_DESIG.search(href)
            if not m:
                continue
            own = m.groups()
        # the three series are printed in capitals, so the filename's lowercase
        # spelling is the same designation
        designation = own[0].upper()
        arsutgava, lopnummer = own[1], str(int(own[2]))
        docref = direct_docref(agency, harvest.series_slug(designation), arsutgava, lopnummer,
                               harvest.absolute(agency.base_url, href), seen,
                               identifier="%s %s:%s" % (designation, arsutgava, lopnummer),
                               title=title)
        if docref:
            yield docref


MEMYFS = Agency(
    fs="memyfs", name="Mediemyndigheten", publisher="Mediemyndigheten",
    base_url="https://mediemyndigheten.se",
    index_url="https://mediemyndigheten.se/om-oss/lagar-forordningar-och-foreskrifter/",
    enumerate=memy_enumerate, resolve=resolve_direct,
)


# --------------------------------------------------------------------------
# MDFFS (Myndigheten för digital förvaltning, DIGG) -- a Sitevision register
# where each föreskrift's index block links three *sub-pages* (Grundförfattning,
# Konsoliderad version, Ändringsförfattning); there is no aggregate landing page
# (the föreskrift's own slug 404s). So a bespoke enumerate groups the index links
# by their shared parent path segment, reads the base number off the
# "Grundförfattning (MDFFS YYYY:N)" link, then fetches the grund sub-page for its
# /download/ PDF into resolve_direct's payload. DIGG mixes publishing formats:
# the older föreskrifter hang a /download/ PDF, the newer ones (and *every*
# konsoliderad version) are full text inline as HTML with no PDF -- so an HTML-
# only grundföreskrift yields regulation_url=None (its text stays reachable via
# the recorded source_url), and consolidations aren't downloaded (no PDF exists).
# Ändringsförfattningar are recorded as reference links (their own sub-page URL).
# --------------------------------------------------------------------------

RE_MDFFS_DESIG = re.compile(r"MDFFS\s*(\d{4}):(\d+)")
RE_MDFFS_SEG = re.compile(r"/om-oss/forfattningssamling/([^/]+)/")


def _mdffs_page_details(session, agency, href):
    """The /download/ PDF URL, real title, and HTML for a DIGG sub-page."""
    resp = request(session, "GET", harvest.absolute(agency.base_url, href))
    soup = BeautifulSoup(resp.text, "html.parser")
    a = soup.select_one('a[href*="/download/"]')
    pdf_url = harvest.absolute(agency.base_url, a["href"]) if a else None
    h1 = soup.select_one("main h1") or soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else None
    return pdf_url, title, resp.text


def mdffs_enumerate(session, agency):
    """One DocRef per DIGG grundförfattning and ändringsförfattning, its
    amendment graph read from the sub-pages the index groups under a shared
    parent slug."""
    soup = BeautifulSoup(request(session, "GET", agency.index_url).text, "html.parser")
    groups = defaultdict(list)
    for a in soup.find_all("a", href=True):
        href = util.href(a)
        m = RE_MDFFS_SEG.match(href)
        if m and a.get_text(strip=True):
            groups[m.group(1)].append(a)
    seen = set()
    for anchors in groups.values():
        grund = next((a for a in anchors if a.get_text(strip=True).startswith("Grundför")), None)
        if grund is None:
            continue
        base = RE_MDFFS_DESIG.search(grund.get_text(" ", strip=True))
        if not base:
            continue
        arsutgava, lopnummer = base.group(1), str(int(base.group(2)))
        basefile = "%s/%s:%s" % (agency.fs, arsutgava, lopnummer)
        if basefile in seen:
            continue
        seen.add(basefile)
        amendments = []
        amendment_refs = []
        for a in anchors:
            if a.get_text(" ", strip=True).startswith("Ändringsför"):
                am = RE_MDFFS_DESIG.search(a.get_text(" ", strip=True))
                if am:
                    am_ars, am_lop = am.group(1), str(int(am.group(2)))
                    am_ident = "%s %s:%s" % (agency.fs.upper(), am_ars, am_lop)
                    am_url = harvest.absolute(agency.base_url, a["href"])
                    amendments.append({"identifier": am_ident, "url": am_url})
                    am_basefile = "%s/%s:%s" % (agency.fs, am_ars, am_lop)
                    if am_basefile not in seen:
                        seen.add(am_basefile)
                        am_pdf, am_title, am_html = _mdffs_page_details(session, agency, a["href"])
                        amendment_refs.append(
                            DocRef(
                                basefile=am_basefile,
                                identifier=am_ident,
                                url=am_url,
                                title=am_title or a.get_text(" ", strip=True),
                                extra={
                                    "regulation_url": am_pdf,
                                    "html": am_html if not am_pdf else None,
                                    "consolidations": [],
                                    "amendments": [],
                                    "source_url": am_url,
                                },
                            )
                        )
        grund_url = harvest.absolute(agency.base_url, grund["href"])
        grund_pdf, grund_title, grund_html = _mdffs_page_details(session, agency, grund["href"])
        yield DocRef(
            basefile=basefile,
            identifier="%s %s:%s" % (agency.fs.upper(), arsutgava, lopnummer),
            url=grund_url, title=grund_title or grund.get_text(" ", strip=True),
            extra={"regulation_url": grund_pdf,
                   "html": grund_html if not grund_pdf else None,
                   "consolidations": [], "amendments": amendments,
                   "source_url": grund_url})
        yield from amendment_refs
        time.sleep(0.3)


def mdffs_resolve(session, agency, ref, root, delay=0.5, *, log=print, rejects=None):
    if not ref.extra.get("regulation_url"):
        fs = ref.fs or agency.fs
        html_text = ref.extra.get("html")
        if not html_text:
            resp = request(session, "GET", ref.extra.get("source_url") or ref.url)
            html_text = resp.text
        html_name = "%s.html" % slug(ref.basefile)
        compress.write_download(Path(root) / fs / html_name, html_text)
        record = {
            "fs": fs,
            "basefile": ref.basefile,
            "identifier": ref.identifier,
            "title": ref.title or ref.extra.get("title"),
            "publisher": agency.publisher,
            "url": ref.extra.get("source_url") or ref.url,
            "files": {
                "regulation": {"name": html_name, "url": ref.extra.get("source_url") or ref.url,
                               "identifier": ref.identifier},
                "consolidation": [], "amendment": [], "memo": [], "attachment": [],
            },
        }
        write_record(record_path(root, fs, ref.basefile), record)
        return record
    return resolve_direct(session, agency, ref, root, delay=delay, log=log, rejects=rejects)


MDFFS = Agency(
    fs="mdffs", name="Myndigheten för digital förvaltning",
    publisher="Myndigheten för digital förvaltning",
    base_url="https://www.digg.se",
    index_url="https://www.digg.se/om-oss/forfattningssamling",
    enumerate=mdffs_enumerate, resolve=mdffs_resolve,
)


# --------------------------------------------------------------------------
# MYHFS (Myndigheten för yrkeshögskolan) -- a Vue/Vuetify page listing DIRECT
# PDF links (assets.myh.se) under per-year headings, no landing pages. The link
# text carries no number, so the (year, lopnummer) come from the filename -- but
# the site mixes ``myhfs-YEAR-LOP`` and ``myhfs-LOP-YEAR`` orders, so a bespoke
# enumerate reads the two integers and takes the 4-digit one as the year. A few
# older föreskrifter are stored under a title-only filename with no number at
# all; those cannot be keyed to a basefile from the listing and are skipped.
# --------------------------------------------------------------------------

RE_MYHFS_TEXT = re.compile(r"MYHFS-nummer\s*[:\s]\s*(\d{4}):(\d+)", re.IGNORECASE)
RE_MYHFS_FILE = re.compile(r"myhfs-(\d{1,4})-(\d{1,4})", re.IGNORECASE)


def myh_enumerate(session, agency):
    """One DocRef per MYHFS PDF on the in-force listing and on the archive of
    repealed regulations it links (46 rows, 17 of them nowhere else); number
    parsed from the link text (preferred) or filename (either order).

    A full walk (a first harvest or ``--force``) reaches that page; an
    incremental run stops in the in-force listing before the queue gets to it
    (:func:`harvest.archive_links`)."""
    seen = set()

    def page_refs(soup):
        for a in soup.select('a[href*="assets.myh.se"][href$=".pdf"]'):
            href = util.href(a)
            title = a.get_text(" ", strip=True)
            m = RE_MYHFS_TEXT.search(title)
            if m:
                arsutgava, lopnummer = int(m.group(1)), int(m.group(2))
            else:
                m = RE_MYHFS_FILE.search(harvest.filename(href))
                if not m:                                # title-only filename, no number
                    continue
                first, second = int(m.group(1)), int(m.group(2))
                arsutgava, lopnummer = (first, second) if first > 999 else (second, first)
            docref = direct_docref(agency, agency.fs, arsutgava, lopnummer, href, seen,
                                   title=title)
            if docref:
                yield docref

    return harvest.index_refs(session, agency, page_refs)


MYHFS = Agency(
    fs="myhfs", name="Myndigheten för yrkeshögskolan",
    publisher="Myndigheten för yrkeshögskolan",
    base_url="https://www.myh.se",
    index_url="https://www.myh.se/lag-och-ratt/foreskrifter-och-allmanna-rad/"
              "gallande-foreskrifter-och-allmanna-rad",
    enumerate=myh_enumerate, resolve=resolve_direct,
)


# --------------------------------------------------------------------------
# SKOLFS (Skolverket) -- API-direct via an Angular register at
# skolfs.skolverket.se/api. /statute is capped, so enumerate year by year
# (/statute/years lists them); each year's hits carry every grund-, ändrings-
# and senaste-lydelse-post, linked by baseSkolfsNumber. A post's PDF is
# /document/{documentType}/{skolfsNumber}/pdf; a base's consolidation is its
# SENASTE_LYDELSE post (present only once the base has been amended). The single
# samling holds Skolverket, Skolinspektionen, SPSM *and* regeringen texts alike,
# so every grundförfattning/allmänna-råd post is a base regardless of issuer.
# --------------------------------------------------------------------------

RE_REPEAL_NOTICE = re.compile(
    r"^(?:F[öo]reskrifter|F[öo]rordning|Beslut)\s+om\s+upph[äa]vande\b", re.I)


def skolfs_enumerate(session, agency):
    """One DocRef per SKOLFS regulation — base, allmänna råd, and repeal notice —
    from Skolverket's register API (the whole corpus, walked per year)."""
    api = agency.params["api_url"]
    hits = []
    for year in request(session, "GET", api + "/statute/years", parse_json=True):
        data = request(session, "GET", "%s/statute?year=%s" % (api, year), parse_json=True)
        hits += [h for g in data["searchGroups"] for h in g["searchHits"]]
        time.sleep(0.3)
    amendments: dict[str, list] = {}
    consolidated = set()
    repeal_notices = []
    for h in hits:
        if h["documentType"] == "ANDRINGSFORFATTNING":
            amendments.setdefault(h["baseSkolfsNumber"], []).append(h["skolfsNumber"])
            if RE_REPEAL_NOTICE.match((h.get("statuteTitle") or "").strip()):
                repeal_notices.append(h)
        elif h["documentType"] == "SENASTE_LYDELSE":
            consolidated.add(h["baseSkolfsNumber"])
    seen = set()
    for h in hits:
        if h["documentType"] not in ("GRUNDFORFATTNING", "ALLMANNA_RAD_OVRIGT"):
            continue
        num = h["skolfsNumber"]
        year, lop = num.split(":")
        basefile = "%s/%s:%s" % (agency.fs, year, str(int(lop)))
        if basefile in seen:
            continue
        seen.add(basefile)
        pdf = "%s/document/%s/%s/pdf" % (api, h["documentType"], num)
        cons = [{"url": "%s/document/SENASTE_LYDELSE/%s/pdf" % (api, num)}] \
            if num in consolidated else []
        yield DocRef(
            basefile=basefile,
            identifier="%s %s:%s" % (agency.fs.upper(), year, str(int(lop))),
            url=pdf, title=h["statuteTitle"],
            extra={"regulation_url": pdf, "consolidations": cons,
                   "amendments": [{"identifier": "%s %s" % (agency.fs.upper(), a),
                                   "url": "%s/document/ANDRINGSFORFATTNING/%s/pdf" % (api, a)}
                                  for a in amendments.get(num, [])],
                   "title": h["statuteTitle"], "source_url": agency.index_url})
    for h in repeal_notices:
        num = h["skolfsNumber"]
        year, lop = num.split(":")
        basefile = "%s/%s:%s" % (agency.fs, year, str(int(lop)))
        if basefile in seen:
            continue
        seen.add(basefile)
        pdf = "%s/document/%s/%s/pdf" % (api, h["documentType"], num)
        yield DocRef(
            basefile=basefile,
            identifier="%s %s:%s" % (agency.fs.upper(), year, str(int(lop))),
            url=pdf, title=h["statuteTitle"],
            extra={"regulation_url": pdf, "consolidations": [],
                   "amendments": [],
                   "title": h["statuteTitle"], "source_url": agency.index_url})


SKOLFS = Agency(
    fs="skolfs", name="Statens skolverk", publisher="Statens skolverk",
    base_url="https://skolfs.skolverket.se",
    index_url="https://www.skolverket.se/styrning-och-ansvar/regler-och-ansvar/"
              "sok-forordningar-och-foreskrifter-skolfs",
    enumerate=skolfs_enumerate, resolve=resolve_direct,
    params={"api_url": "https://skolfs.skolverket.se/api"},
)

# indexed + DIRECT. One static HTML page of direct PDF links; number+designation
# come from the *link text* ("SiSFS 2025:1 ..."), the filenames being unreliable
# (a "SiSFS 2021:1" row links a 2020-1 file). The page mixes two samlingar --
# SiSFS and the SiSUVFS (ungdomsvård) series -- so fs_from_designation keeps
# each document under its own fs. Append PDFs without a designation
# (förteckning, "Övriga vårdavgifter" tables) carry no number and are dropped
# by ref; a konsoliderad version attaches to its base regulation's DocRef.
RE_SISFS_KONSOLIDERAD = re.compile(
    r"konsoliderad\s+version\s+av\s+(SiS(?:UV)?FS)\s*(\d{4}):\s*(\d+)", re.IGNORECASE)


def sisfs_enumerate(session, agency):
    """The SIS författningssamling page lists direct PDF links across two
    series: SiSFS and SiSUVFS. A consolidated version ("Konsoliderad version av
    SiSUVFS 2024:1 ...") attaches to its base regulation's DocRef rather than
    being dropped by duplicate basefile dedup.
    """
    p = agency.params
    skip = re.compile(p["skip_re"]) if p.get("skip_re") else None
    seen = set()
    refs = []
    consolidations = {}

    for item in harvest.index_soups(session, agency, urls=[agency.index_url]):
        if isinstance(item, harvest.Skip):
            yield item
            continue
        for a in item[1].select(p["link_select"]):
            text = a.get_text(" ", strip=True)
            if skip and skip.search(text):
                continue
            href = a.get("href", "")
            url = harvest.absolute(agency.base_url, href)
            konsol = RE_SISFS_KONSOLIDERAD.search(text)
            if konsol:
                fs = harvest.series_slug(konsol.group(1))
                basefile = f"{fs}/{konsol.group(2)}:{int(konsol.group(3))}"
                consolidations.setdefault(basefile, []).append({"url": url})
                continue
            docref = harvest.ref(agency, text, href, seen, title=text, direct=True)
            if docref:
                refs.append(docref)

    for docref in refs:
        if docref.basefile in consolidations:
            docref.extra["consolidations"] = consolidations[docref.basefile]
        yield docref


SISFS = Agency(
    fs="sisfs", name="Statens institutionsstyrelse",
    publisher="Statens institutionsstyrelse",
    base_url="https://www.stat-inst.se",
    index_url="https://www.stat-inst.se/om-sis/lagar-forordningar-forfattningar/"
              "sis-forfattningssamling/",
    enumerate=sisfs_enumerate, resolve=resolve_direct, designation="SiSFS",
    params={"link_select": 'a[href$=".pdf"]', "direct": True,
            # the förteckning PDF's filename date (…_250901.pdf) otherwise
            # misparses to a bogus "2509:1"; it carries no designation anyway.
            "skip_re": r"Förteckning", "fs_from_designation": True},
)


# --------------------------------------------------------------------------
# UHRFS (Universitets- och högskolerådet) -- three listings, all hanging their
# PDFs directly: "gällande föreskrifter i löpnummerordning", the "upphävda
# föreskrifter" archive it links (35 designations), and "konsoliderade
# föreskrifter", which is named in params because `harvest.archive_links` does
# not follow it -- a konsoliderad version is the in-force text, not a repealed
# document. A bespoke enumerate is needed: the link text names the *amended
# base* ("Föreskrifter om ändring i … (UHRFS 2024:2)"), so the generic direct
# ref would key an amendment by the wrong number -- the amendment's own number
# lives only in the filename (uhrfs-2026-4-….pdf). Companion PDFs
# (konsekvensutredning/promemoria/rättelse/förteckning) carry a uhrfs number in
# their filename too, so they are dropped by link text. No HSVFS predecessor
# appears on any of the three pages. Each PDF is its own document (flat, like
# LMFS -- amendments list as their own bases), plus the konsoliderad version of
# the base it names.
# --------------------------------------------------------------------------

RE_UHRFS_FILE = re.compile(r"uhrfs[-_](\d{4})[-_](\d{1,3})", re.IGNORECASE)
RE_UHRFS_SKIP = re.compile(r"Konsekvensutredning|Promemoria|Rättelse|Förteckning|Remiss")
# All 13 konsoliderad rows name their base in the same words: "Föreskrifter om
# högskoleprovet, konsoliderad version av UHRFS 2015:3 till och med UHRFS
# 2023:3". The filename cannot be read instead -- three carry no uhrfs slug at
# all ("konsoliderad-version-2013_1--2023_2.pdf"), and the rest slug the base,
# so RE_UHRFS_FILE would file the konsoliderad text of UHRFS 2019:1 as that
# föreskrift's own text.
RE_UHRFS_KONSOLIDERAD = re.compile(
    r"konsoliderad\s+version\s+av\s+UHRFS\s*(\d{4}):\s*(\d+)", re.IGNORECASE)


def uhrfs_enumerate(session, agency):
    """One DocRef per UHRFS PDF, keyed by the number in its filename slug (the
    link text names the amended base, not the file's own number), carrying the
    konsoliderad version of that base.

    All three listings are read: the in-force one, the archive of repealed
    föreskrifter it links -- whose 35 designations include every target our
    three self-repeal notices name -- and the konsoliderade page from params,
    which holds 10 of the 13 consolidations (the other 3 are in the archive,
    their bases being repealed).

    The refs are collected before any is yielded: a consolidation is listed on
    a later page than the base it belongs to, and inside the archive on a later
    row, so a ref already handed to the walk can no longer take one. Yielding
    them :func:`harvest.newest_first` is then what the incremental walk's date
    watermark needs."""
    seen: set = set()
    refs: list = []
    consolidations: dict = {}
    for item in harvest.index_soups(
            session, agency,
            urls=[agency.index_url, agency.params["konsoliderade_url"]]):
        if isinstance(item, harvest.Skip):
            yield item
            continue
        for a in item[1].select('a[href*="uhrfs"][href$=".pdf"]'):
            text = a.get_text(" ", strip=True)
            url = harvest.absolute(agency.base_url, util.href(a))
            konsoliderad = RE_UHRFS_KONSOLIDERAD.search(text)
            if konsoliderad:
                consolidations.setdefault(
                    "%s/%s:%d" % (agency.fs, konsoliderad.group(1),
                                  int(konsoliderad.group(2))), []).append({"url": url})
                continue
            if RE_UHRFS_SKIP.search(text):
                continue
            m = RE_UHRFS_FILE.search(harvest.filename(url))
            if not m:
                continue
            docref = direct_docref(agency, agency.fs, m.group(1), str(int(m.group(2))),
                                   url, seen, title=text)
            if docref:
                refs.append(docref)
    for docref in harvest.newest_first(refs):
        if docref.basefile in consolidations:
            docref.extra["consolidations"] = consolidations[docref.basefile]
        yield docref


UHRFS = Agency(
    fs="uhrfs", name="Universitets- och högskolerådet",
    publisher="Universitets- och högskolerådet",
    base_url="https://www.uhr.se",
    index_url="https://www.uhr.se/publikationer/lagar-och-regler-for-hogre-utbildning/"
              "Universitets--och-hogskoleradets-forfattningssamling/"
              "gallande-foreskrifter-i-lopnummerordning/",
    enumerate=uhrfs_enumerate, resolve=resolve_direct,
    params={"konsoliderade_url":
            "https://www.uhr.se/publikationer/lagar-och-regler-for-hogre-utbildning/"
            "Universitets--och-hogskoleradets-forfattningssamling/"
            "konsoliderade-foreskrifter/"},
)

# indexed + DIRECT. A small static page of direct PDF links with clean
# "UFS YYYY:N" link text. Its own PDFs sit under .../ufs_YYYY_N.pdf; the
# link_select's "ufs_" underscore excludes the "Tillämpningsstöd-ufs-..." helper
# PDFs (hyphen) and the cross-referenced MDFFS/DIGG documents. Five föreskrifter,
# no amendments/consolidations published.
UFS = Agency(
    fs="ufs", name="Upphandlingsmyndigheten", publisher="Upphandlingsmyndigheten",
    base_url="https://www.upphandlingsmyndigheten.se",
    index_url="https://www.upphandlingsmyndigheten.se/om-oss/"
              "upphandlingsmyndighetens-forfattningssamling/",
    enumerate=indexed_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href$=".pdf"][href*="ufs_"]', "direct": True},
)


# --------------------------------------------------------------------------
# SCBFS (Statistiska centralbyrån) -- bespoke enumerate: the register is two
# tab tables (uppgiftslämnande föreskrifter + the monthly KPI tillkännagivanden,
# both SCB-FS), each row a <th>designation</th> + <td><a>title</a></td> whose
# anchor points at a /link/{uuid}.aspx landing. The designation lives in the row,
# not the anchor text, so indexed_enumerate can't read it -- read it off the row.
# The landing hangs exactly one /contentassets/ PDF (classify_single). SCB-FS
# also carries Medlingsinstitutets föreskrifter, all under the one scbfs samling.
# --------------------------------------------------------------------------

def scb_enumerate(session, agency):
    """One DocRef per row across SCB's UL + KPI förteckning tables, yielded
    newest-first (the tables print oldest-first) so the incremental watermark's
    date-boundary stop is valid."""
    seen = set()
    refs = []
    for url in agency.params["index_urls"]:
        soup = BeautifulSoup(request(session, "GET", url).text, "html.parser")
        for row in soup.select("table tr"):
            a = row.find("a", href=True)
            if not a:
                continue
            docref = ref(agency, row.get_text(" ", strip=True), a["href"], seen,
                         title=a.get_text(" ", strip=True))
            if docref:
                refs.append(docref)
    yield from newest_first(refs)


def clean_scb_ghost_layers(xml_bytes, identifier):
    """Remove older template masthead layers from SCB-FS PDFs that overlap on page 1 (#89)."""
    root = etree.fromstring(xml_bytes, etree.XMLParser(recover=True, load_dtd=False, no_network=True))
    page1 = root.find(".//page")
    if page1 is None:
        return xml_bytes
    texts = page1.findall("text")
    mastheads = []
    for i, t in enumerate(texts):
        top, left = int(t.get("top", 0)), int(t.get("left", 0))
        txt = "".join(t.itertext()).strip()
        if top < 260 and left > 450 and "SCB-FS" in txt:
            m = re.search(r"SCB-FS\s*(\d{4}:\d+)", txt)
            if m:
                mastheads.append((i, m.group(1), top, left))
    distinct_nums = set(m[1] for m in mastheads)
    if len(distinct_nums) <= 1:
        return xml_bytes
    m_id = re.search(r"\b\d{4}:\d+\b", identifier or "")
    if not m_id:
        return xml_bytes
    ident_num = m_id.group(0)
    match_indices = [idx for idx, num, _, _ in mastheads if num == ident_num]
    if not match_indices:
        return xml_bytes
    target_idx = match_indices[-1]
    layer_start = 0
    for i in range(target_idx - 1, -1, -1):
        txt = "".join(texts[i].itertext()).strip()
        if "Statistiska centralbyråns" in txt:
            layer_start = i
            break
    layer_end = len(texts)
    for idx, num, _, _ in mastheads:
        if idx > target_idx and num != ident_num:
            for j in range(idx - 1, target_idx, -1):
                txt = "".join(texts[j].itertext()).strip()
                if "Statistiska centralbyråns" in txt:
                    layer_end = j
                    break
            break
    for t in texts[:layer_start]:
        page1.remove(t)
    for t in texts[layer_end:]:
        page1.remove(t)
    return etree.tostring(root, encoding="utf-8")


SCBFS = Agency(
    fs="scbfs", name="Statistiska centralbyrån", publisher="Statistiska centralbyrån",
    base_url="https://www.scb.se",
    index_url="https://www.scb.se/om-scb/scbs-verksamhet/regelverk-och-policyer/foreskrifter/",
    enumerate=scb_enumerate, resolve=resolve_landing,
    designation="SCB-FS",
    params={"index_urls": [
                "https://www.scb.se/om-scb/scbs-verksamhet/regelverk-och-policyer/foreskrifter/?currentpageId=98388&type=UL",
                "https://www.scb.se/om-scb/scbs-verksamhet/regelverk-och-policyer/foreskrifter/?currentpageId=98388&type=KPI"],
            # SCB serves some regulations from /contentassets/ under a friendly
            # slug with no ".pdf" suffix, which left 7 documents with no text at
            # all. Over the 202 stored landing pages the looser selector adds 8
            # links, every one of them extensionless; `fetch_pdf` sniffs the
            # magic bytes, so a link that is not a PDF costs a refused fetch.
            "pdf_select": 'a[href*="/contentassets/"]',
            "classify": classify_single,
            "xml_transform": clean_scb_ghost_layers,
            "two_digit_repeals": True},
)

# indexed + landing + filename-classify. The register moved to
# regelverk.swedac.se, a static site with one landing HTML per föreskrift
# (stafs-YYYY-N[-konsol].html). The in-force förteckning is a static,
# newest-first anchor list (link text carries the "STAFS YYYY:N" designation),
# so indexed_enumerate fits and stays newest-first for the incremental
# watermark. Each landing hangs its own relative stafs-*.pdf (skip the external
# github .md and cross-referenced agency PDFs); classify_href sorts a konsol
# landing's consolidation from a base regulation.
STAFS = Agency(
    fs="stafs", name="Styrelsen för ackreditering och teknisk kontroll",
    publisher="Styrelsen för ackreditering och teknisk kontroll (Swedac)",
    base_url="https://regelverk.swedac.se",
    index_url="https://regelverk.swedac.se/foreskrifter/",
    enumerate=indexed_enumerate, resolve=resolve_landing,
    # the archive of repealed föreskrifter that the in-force page links keeps
    # its rows under its own path segment
    # (/foreskrifter/swedac/upphavda/stafs-YYYY-N.html), so the selector matches
    # the slug wherever it sits rather than only under /swedac/ itself; 206 of
    # the archive's 208 designations were in no other listing
    params={"link_select": 'a[href*="/foreskrifter/swedac/"][href*="/stafs-"]',
            "pdf_select": 'a[href$=".pdf"]:not([href^="http"])',
            "classify": classify_href},
)


# --------------------------------------------------------------------------
# TVFS (Tillväxtverket) -- Sitevision /download/ links that ARE the PDFs (direct,
# no landing), one flat föreskrift list. The listing mixes the current TVFS with
# its Nutek predecessor NUTFS, so fs_from_designation keeps each under its own
# samling. Every anchor carries its "XXFS YYYY:N" designation in the link text;
# skip the "Årlig förteckning" list PDF.
# --------------------------------------------------------------------------

def tvv_enumerate(session, agency):
    """Tillväxtverket's flat föreskrift list re-sorted newest-first (the page
    lists them unordered) so the incremental watermark's date-boundary stop is
    valid; the list mixes TVFS with its Nutek predecessor NUTFS."""
    yield from newest_first(indexed_enumerate(session, agency))


TVFS = Agency(
    fs="tvfs", name="Tillväxtverket", publisher="Tillväxtverket",
    base_url="https://tillvaxtverket.se",
    index_url="https://tillvaxtverket.se/tillvaxtverket/omtillvaxtverket/varverksamhet/foreskrifter.595.html",
    enumerate=tvv_enumerate, resolve=resolve_direct,
    params={"link_select": 'a[href*="/download/"]', "direct": True,
            "skip_re": r"[Ff]örteckning", "fs_from_designation": True},
)


# --------------------------------------------------------------------------
# AFS (Arbetsmiljöverket) -- indexed + landing + filename-classify, but the
# PDFs hang on a per-regulation *författningshistorik* subpage, not the base
# landing (which renders the text as HTML). AV renumbered its whole samling on
# 2025-01-01: the 67 old häften were replaced by 15 new grundföreskrifter
# AFS 2023:1..15 (all dated 2023, in force 2025), so the in-force register is
# exactly those 15 base links (afs-YYYYN, year+lopnummer fused in the slug).
# The same listing also links current amendments directly as PDFs. They must
# be enumerated before the old bases, or the incremental watermark stops the
# walk before it can discover a new amendment.
# The hist subpage hangs the base PDF, its konsoliderad version and every
# ändringsföreskrift (afsYYYY-N filenames), classified by afs_classify -- the
# amendment's own number is the afsYYYY-N that is *not* the base's.
# --------------------------------------------------------------------------

# the slug, under the in-force listing or under the archive
RE_AFS_BASE = re.compile(r"afs-(\d{4})-?(\d+)|(\d{4})-(\d+)-foreskrift", re.IGNORECASE)
RE_AFS_NUM = re.compile(r"afs[-_\s]*(\d{4})[-_](\d+)", re.IGNORECASE)


def afs_classify(a, fs, base_ars, base_lop):
    """Role + number from the AFS PDF filename. Konsoliderad is flagged by a
    'konsoliderad' path segment; an ändring names two afsYYYY-N numbers (base +
    its own, in either order) so the own number is the one that isn't the base;
    a plain afsYYYY-N is the base regulation."""
    name = harvest.filename(a.get("href", "")).lower()
    if "konsekvensutred" in name or "beslutsprom" in name:
        return None
    if "konsolider" in name:
        return ("consolidation", base_ars, base_lop)
    nums = [(y, str(int(l))) for y, l in RE_AFS_NUM.findall(name)]
    if not nums:
        return None
    if re.search(r"andring|ändring", name):
        own = next((n for n in nums if n != (base_ars, base_lop)), nums[-1])
        return ("amendment", own[0], own[1])
    ars, lop = nums[-1]
    return (("regulation" if (ars, lop) == (base_ars, base_lop) else "amendment"), ars, lop)


def afs_enumerate(session, agency):
    """Current amendments as direct PDFs, followed by AFS grundföreskrifter
    whose URLs point at the författningshistorik subpage (where the PDFs live).

    Arbetsmiljöverket replaced its whole samling on 2025-01-01: AFS 2023:1..15
    repeal 71 older regulations, which the agency moved to the archive the
    in-force listing links. That page is read here too -- 47 of the 71 are in
    no other listing, and several are what the new regulations name as their
    own repeal target.

    A full walk (a first harvest or ``--force``) reaches that page; an
    incremental run stops in the in-force listing before the queue gets to it
    (:func:`harvest.archive_links`)."""
    seen = set()

    def page_refs(soup):
        amendments = []
        for a in soup.select('a[href$=".pdf"]'):
            text = a.get_text(" ", strip=True)
            own = harvest.own_designation(harvest.normalise(text))
            if own is None or own[0] != "AFS":
                continue
            docref = harvest.ref(agency, text, util.href(a), seen, title=text, direct=True)
            if docref:
                amendments.append(docref)
        yield from newest_first(amendments)
        for a in soup.find_all("a", href=True):
            href = util.href(a)
            if "/foreskrifter/" not in href:
                continue
            matches = list(RE_AFS_BASE.finditer(href))
            if not matches:
                continue
            m = matches[-1]
            arsutgava = m.group(1) or m.group(3)
            lopnummer = str(int(m.group(2) or m.group(4)))
            basefile = "%s/%s:%s" % (agency.fs, arsutgava, lopnummer)
            if basefile in seen:
                continue
            seen.add(basefile)
            if "/upphavda-foreskrifter/" in href or "upphavande" in href:
                url = harvest.absolute(agency.base_url, href)
            else:
                fused = arsutgava + lopnummer      # the slug fuses year+lopnummer
                url = harvest.absolute(agency.base_url,
                                href.rstrip("/") + "/forfattningshistorik-afs-%s/" % fused)
            yield DocRef(basefile=basefile,
                         identifier="%s %s:%s" % (agency.fs.upper(), arsutgava, lopnummer),
                         url=url, title=a.get_text(" ", strip=True))

    return harvest.index_refs(session, agency, page_refs)


AFS = Agency(
    fs="afs", name="Arbetsmiljöverket", publisher="Arbetsmiljöverket",
    base_url="https://www.av.se",
    index_url="https://www.av.se/arbetsmiljoarbete-och-inspektioner/publikationer/foreskrifter/",
    enumerate=afs_enumerate, resolve=resolve_landing,
    params={"pdf_select": 'a[href*="/globalassets/"][href$=".pdf"]',
            "classify": afs_classify},
)


# --------------------------------------------------------------------------
# TSFS (Transportstyrelsen) -- bespoke enumerate over per-year listing pages
# (ts-foreskrifter-i-nummerordning/YYYY/), landing (detail) pages, bespoke
# filename-classify. Each year page lists every föreskrift as an
# li.tsfs-item whose link carries the authoritative RuleNumber + ruleprefix in
# its href (the title text names *other* FS numbers, so the query params, not
# the text, are the number source). Grundföreskrifter (title not "om ändring")
# are enumerated; ändringar are captured as references on their base's detail
# page, which hangs the whole family: the grund PDF, its konsoliderad (a 'k'
# suffix) and every amendment (TSFS YYYY_N.pdf). Predecessor samlingar appear on
# the same register -- SJÖFS, LFS (Luftfartsstyrelsen), VVFS (Vägverket), JvSFS
# (Järnvägsstyrelsen) -- routed to their own fs by the ruleprefix.
# --------------------------------------------------------------------------

RE_TS_ROW = re.compile(r"RuleNumber=(\d{4}):(\d+)&(?:amp;)?ruleprefix=([A-Za-zÅÄÖåäö]+)",
                       re.IGNORECASE)
# Transportstyrelsen separates the year from the number with a space, an
# underscore *or* a hyphen, and marks the konsoliderad text "…113k" or "…113_k".
# Reading only the underscore form lost 136 of 2,450 linked PDFs, and a document
# whose only regulation link is hyphenated lost its whole content (#104).
# TSFS 2010:3 also has a space before the extension, preserved in its URL.
RE_TS_PDF = re.compile(r"([a-zåäö]+)[ _](\d{4})[-_ ](\d+)_?(k)?[ \t]*\.pdf$", re.IGNORECASE)


def ts_classify(a, fs, base_ars, base_lop):
    """Role + number from the TSFS PDF filename ('TSFS 2012_113.pdf', the
    konsoliderad 'TSFS 2012_113k.pdf', predecessor 'jvsfs_2008_3.pdf')."""
    m = RE_TS_PDF.search(harvest.filename(a.get("href", "")))
    if not m:
        return None
    ars, lop, kons = m.group(2), str(int(m.group(3))), m.group(4)
    if kons:
        return ("consolidation", base_ars, base_lop)
    return (("regulation" if (ars, lop) == (base_ars, base_lop) else "amendment"), ars, lop)


def ts_enumerate(session, agency):
    """One DocRef per grundföreskrift, newest year first, across the per-year
    nummerordning pages; the fs is routed off each row's ruleprefix so a
    predecessor samling (VVFS/LFS/JvSFS/SJÖFS) keeps its own identity."""
    seen = set()
    for year in range(date.today().year, 1977, -1):
        try:
            response = request(session, "GET", "%s%d/" % (agency.index_url, year))
        except requests.exceptions.HTTPError as exc:
            if is_not_found(exc):
                continue                       # a year with no register page
            raise
        soup = BeautifulSoup(response.text, "html.parser")
        for li in soup.select("li.tsfs-item"):
            a = li.find("a", href=True)
            if not a:
                continue
            href = util.href(a)
            m = RE_TS_ROW.search(href)
            if not m or "om ändring" in a.get_text(" ", strip=True).lower():
                continue
            arsutgava, lopnummer, prefix = m.group(1), str(int(m.group(2))), m.group(3)
            doc_fs = re.sub(r"[^0-9a-z]", "", util.fold_swedish(prefix).lower())
            basefile = "%s/%s:%s" % (doc_fs, arsutgava, lopnummer)
            if basefile in seen:
                continue
            seen.add(basefile)
            yield DocRef(basefile=basefile, fs=doc_fs,
                         identifier="%s %s:%s" % (prefix.upper(), arsutgava, lopnummer),
                         url=harvest.absolute(agency.base_url, href),
                         title=a.get_text(" ", strip=True))
        time.sleep(0.3)


TSFS = Agency(
    fs="tsfs", name="Transportstyrelsen", publisher="Transportstyrelsen",
    base_url="https://www.transportstyrelsen.se",
    index_url="https://www.transportstyrelsen.se/sv/om-oss/dina-rattigheter-lagar-och-regler/"
              "forfattningssamling/ts-foreskrifter-i-nummerordning/",
    enumerate=ts_enumerate, resolve=resolve_landing,
    params={"pdf_select": 'a[href*="/TSFS/"][href$=".pdf"]', "classify": ts_classify},
)


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# TRVFS (Trafikverket) -- the register is a standalone ASP.NET app
# (trvfs.ea.trafikverket.se/TRVFS) reached by POSTing the "Sök författnings-
# samling" form (Ar=Alla) for the whole collection (~670 rows, grund +
# ändring). Each row links a DocumentHistory family page; enumerate keeps the
# Grundföreskrift rows, bespoke trv_resolve fetches the family page and
# downloads its single grundföreskrift PDF (no konsoliderad versions are
# published) while recording the Ändringsförfattningar as references.
#
# The register holds four agencies' samlingar: Trafikverket's own TRVFS and
# those of the predecessors it absorbed on 2010-04-01 -- Vägverket (VVFS),
# Trafiksäkerhetsverket (TSVFS, which Vägverket had absorbed in 1993) and
# Banverket (BVFS). The document *id* does not say which: Trafikverket's app
# mints a bare "1981-22" for a predecessor document too, so routing off the id
# prefix filed 103 of 142 harvested documents under trvfs while their own
# masthead prints VVFS or TSVFS. trvfs/1981:22 is "TSVFS 1981:22 REGLER OM
# KLASSIFICERING", and its artifact recorded it as repealing tsvfs/1981:22 --
# itself, under the samling it actually belongs to.
#
# What the register does print, in the row below the id, is the issuing agency,
# and an agency publishes only into its own samling. `trv_designation` reads it
# in three steps, checked against the masthead of all 142 stored PDFs with zero
# disagreements:
#
#   1. the Rubrik opens with the issuer -- "Trafiksäkerhetsverkets regler
#      (1981:22) om klassificering" (102 of the 140 bare-numbered
#      Grundföreskrift rows);
#   2. a "Bekantgörande i andra hand" opens with its own word, and names the
#      samling it announces into: "... som upphäver en författning i Vägverkets
#      författningssamling" (33 rows);
#   3. neither, so the Ikraftträdande date decides. Trafikverket opened on
#      2010-04-01, so an earlier document is Vägverket's (5 rows: four central
#      government förordningar published into VVFS, "Förordning med särskilda
#      bestämmelser om förarbehörighet ..." = VVFS 1996:1, and one Vägverket
#      repeal of a Trafiksäkerhetsverket allmänt råd).
#
# The date cannot do the whole job, which is why it is the last step: Vägverket
# and Trafiksäkerhetsverket issued side by side until 1993, and VVFS 1986:1 sits
# among eight TSVFS of 1981-1992. Step 1 anchors at the *start* of the Rubrik
# for the same reason -- "Upphävande av Trafiksäkerhetsverkets allmänna råd ..."
# (2003:76) names TSV and prints VVFS 2003:76 on its masthead. One amendment
# still comes out wrong: 1985:94's Rubrik names no issuer, so step 3 gives VVFS
# where the truth is TSVFS. Reading the samling off the parenthesised target
# instead fixes that one and breaks 2004:144, so it is a net zero.
#
# A family page prints a number and a date for each Ändringsförfattning and no
# title at all, so the listing is the only place those can be routed from: the
# whole register's id -> designation map rides down on ``DocRef.extra["series"]``
# for trv_resolve to stamp each amendment reference with. Stamping the base
# document's own samling on them instead spelled 86 of 88 wrong, including
# "TRVFS 2006:36" for a Vägverket amendment of a Trafiksäkerhetsverket rule.
#
# Entries whose id carries a TSFS/SFS prefix are Transportstyrelsen's own
# samling (harvested separately) or statutes, and are skipped.
# --------------------------------------------------------------------------

TRV_POST = {"Dokumentbeteckning": "", "Celexnummer": "", "Ikrafttradandefrom": "",
            "Ikrafttradandetom": "", "Titel": "", "Hastforeskrift": "false",
            "Upphavda": "false", "Ar": "Alla"}
RE_TRV_ID = re.compile(r"/DocumentHistory/([A-Za-zÅÄÖ]*)(?:\s|%20)*(\d{4})-+(\d+)$",
                       re.IGNORECASE)
# fs codes on the register that are not Trafikverket's to store (own samlingar)
TRV_SKIP_PREFIX = {"TSFS", "SFS"}
# the agencies that have published into this register, and the samling each
# one's own documents carry
TRV_ISSUER_FS = {"Trafikverket": "TRVFS", "Vägverket": "VVFS",
                 "Trafiksäkerhetsverket": "TSVFS", "Banverket": "BVFS"}
# longest name first, so "Trafikverket" cannot shadow "Trafiksäkerhetsverket"
_TRV_ISSUERS = "|".join(sorted(TRV_ISSUER_FS, key=len, reverse=True))
RE_TRV_ISSUER = re.compile(r"(%s)s\b" % _TRV_ISSUERS)
RE_TRV_SAMLING = re.compile(r"\bi (%s)s författningssamling" % _TRV_ISSUERS)
RE_TRV_IKRAFT = re.compile(r"Ikraftträdande\s+(\d{4}-\d{2}-\d{2})")
# the day Trafikverket opened, so nothing in force before it is a TRVFS
TRV_OPENED = "2010-04-01"


def trv_id(href):
    """The register's own id for the document a link names, split:
    ``/DocumentHistory/VVFS2010-38`` -> ``("VVFS", "2010", "38")``, ``/1981-22``
    -> ``("", "1981", "22")``. None when the href names no document.

    The listing and a family page link the same document by this id, so
    ``"%s%s:%s" % trv_id(href)`` keys the listing's samling map from the one to
    the other. 95 of the register's 669 links percent-encode the space after the
    designation ("TRVTFS%20 2012-3"), and one repeats the separator
    ("TSFS%20 2012--74"): reading only the unencoded form dropped 3 TRVTFS
    Grundföreskrift rows and left 15 amendment references unrouted."""
    m = RE_TRV_ID.search(href)
    return m and ((m.group(1) or "").upper(), m.group(2), str(int(m.group(3))))


def trv_row(tr):
    """One register row's Rubrik and Ikraftträdande date. The listing is a flat
    run of one-cell ``<tr>``: the id, then the title, then the date. Every one of
    the 669 rows prints both, so a row that prints neither is a changed page."""
    cells = [x.get_text(" ", strip=True) for x in tr.find_next_siblings("tr")[:3]]
    date = next((m.group(1) for m in map(RE_TRV_IKRAFT.search, cells) if m), None)
    if not cells or not cells[0] or not date or RE_TRV_IKRAFT.search(cells[0]):
        raise UpstreamChanged("TRVFS register row %r prints no Rubrik or no "
                              "Ikraftträdande date" % tr.get_text(" ", strip=True))
    return cells[0], date


def trv_designation(prefix, title, ikrafttradande):
    """The författningssamling designation one register row's document carries:
    its id prefix when the id has one, else the agency its Rubrik names, else
    the samling its Ikraftträdande date puts it in."""
    if prefix:
        return prefix
    issuer = RE_TRV_ISSUER.match(title) or RE_TRV_SAMLING.search(title)
    if issuer:
        return TRV_ISSUER_FS[issuer.group(1)]
    return "TRVFS" if ikrafttradande >= TRV_OPENED else "VVFS"


def trv_enumerate(session, agency):
    """One DocRef per Grundföreskrift in Trafikverkets register, each filed under
    the samling its own row names, with the whole register's id -> designation
    map on ``extra["series"]`` for :func:`trv_resolve`."""
    soup = BeautifulSoup(
        request(session, "POST", agency.index_url, data=TRV_POST).text, "html.parser")
    rows = [(util.href(a), a.find_parent("tr"), trv_id(util.href(a)))
            for a in soup.select('a[href*="/DocumentHistory/"]')]
    series = {"%s%s:%s" % ident: trv_designation(ident[0], *trv_row(tr))
              for _href, tr, ident in rows if tr and ident}
    seen = set()
    for href, tr, ident in rows:
        if not tr or not ident or "Grundföreskrift" not in tr.get_text():
            continue
        designation = series["%s%s:%s" % ident]
        if designation in TRV_SKIP_PREFIX:
            continue
        # the two ids the register gives one document (a bare "2010-38" beside
        # "VVFS2010-38") now fold onto one basefile, which `seen` keeps once
        basefile = "%s/%s:%s" % (harvest.series_slug(designation), ident[1], ident[2])
        if basefile in seen:
            continue
        seen.add(basefile)
        yield DocRef(basefile=basefile, fs=basefile.split("/", 1)[0],
                     identifier="%s %s:%s" % (designation, ident[1], ident[2]),
                     url=harvest.absolute(agency.base_url, href),
                     extra={"series": series})


def trv_resolve(session, agency, ref, root, delay=0.5, *, log=print, rejects=None):
    """Fetch a DocumentHistory family page: download the grundföreskrift PDF and
    record its Ändringsförfattningar as amendment references (Trafikverket
    publishes no konsoliderad versions).

    An amendment is designated from the listing's ``extra["series"]`` map, not
    from the base regulation's samling: a base outlives the agency that issued
    it, so VVFS 2006:36 amends TSVFS 1981:22."""
    fs = ref.fs or agency.fs
    series = ref.extra.get("series", {})
    landing = request(session, "GET", ref.url).text
    soup = BeautifulSoup(landing, "html.parser")
    # the family page is a table of label/value <td> pairs; the title sits in the
    # <td> after the one reading "Rubrik"
    label = next((td for td in soup.find_all("td")
                  if td.get_text(strip=True) == "Rubrik"), None)
    cell = label.find_next_sibling("td") if label else None
    title = cell.get_text(" ", strip=True) if cell else None
    # A family page prints a number and a date for each Ändringsförfattning and
    # no title at all, so its samling is the one the listing gave that id. An
    # amendment the listing does not carry (the harvest POSTs Upphavda=false)
    # keeps its own id prefix, and a bare unlisted id the base's samling.
    amendments: list[dict[str, str]] = []
    for am in soup.select('a[href*="/DocumentHistory/"]'):
        ident = trv_id(am["href"])
        if not ident:
            continue
        prefix, arsutgava, lopnummer = ident
        amendments.append(
            {"identifier": "%s %s:%s"
                           % (series.get("%s%s:%s" % ident) or prefix or fs.upper(),
                              arsutgava, lopnummer),
             "url": harvest.absolute(agency.base_url, am["href"])})
    files: dict[str, Any] = {"regulation": None, "consolidation": [],
                             "amendment": amendments, "memo": [], "attachment": []}
    pdf = soup.select_one('a[href*="/TRVFS/pdf/"][href$=".pdf"]')
    if pdf:
        url = harvest.absolute(agency.base_url, pdf["href"])
        data = request(session, "GET", url).content
        if document_extension(data) == ".pdf":
            name = "%s-regulation.pdf" % slug(ref.basefile)
            compress.write_download(Path(root) / fs / name, data)
            files["regulation"] = {"name": name, "url": url, "identifier": ref.identifier}
            time.sleep(delay)
        else:
            msg = "%s %s: regulation link served a non-PDF body (%s)" % (fs, ref.basefile, url)
            log("  " + msg)
            if rejects is not None:
                rejects.append(msg)
    compress.write_download(Path(root) / fs / (slug(ref.basefile) + ".html"), landing)
    record = {"fs": fs, "basefile": ref.basefile, "identifier": ref.identifier,
              "title": ref.title or title, "publisher": agency.publisher,
              "url": ref.url, "files": files}
    write_record(record_path(root, fs, ref.basefile), record)
    return record


TRVFS = Agency(
    fs="trvfs", name="Trafikverket", publisher="Trafikverket",
    base_url="https://trvfs.ea.trafikverket.se",
    index_url="https://trvfs.ea.trafikverket.se/TRVFS/Home/SearchInDocCollection",
    enumerate=trv_enumerate, resolve=trv_resolve,
)


# --------------------------------------------------------------------------
# AFFS (Arbetsförmedlingen) -- the register is a Sitevision app-state JSON
# ("list" of gällande författningar) rendered client-side, so there are no
# anchors in the static HTML: a bespoke enumerate reads each entry's displayName
# ("AFFS 2025:1", predecessor "AMSFS 1996:7" from Arbetsmarknadsstyrelsen) and
# landing URI out of the embedded JSON. fs_from_designation keeps AMSFS under its
# own samling. Each landing hangs the one regulation PDF (classify_single).
# The Upphävda tab loads a second list through the app's public JSON endpoint.
# Queue it after the current records, like the other agencies' archive pages.
# --------------------------------------------------------------------------

RE_AFFS_ENTRY = re.compile(
    r'"displayName":"([^"]+)"[^{}]*?"URI":"([^"]+)"[^{}]*?"description":"([^"]*)"')


def affs_enumerate(session, agency):
    """Current AFFS/AMSFS records, then the app's repealed regulations.

    A caught-up incremental walk stops among the current records. First,
    ``--deep`` and ``--force`` walks reach the archive request that follows.
    The page and portlet IDs are read from the page, as Sitevision's own
    ``getStandaloneUrl`` does, rather than fixed to one app deployment.
    """
    page = request(session, "GET", agency.index_url).text
    time.sleep(POLITENESS)
    seen = set()
    current = []
    for name, uri, description in RE_AFFS_ENTRY.findall(page):
        # the displayName occasionally carries a stray space ("AFFS 2025: 2")
        docref = harvest.ref(agency, name.replace(": ", ":"), uri, seen)
        if docref:
            docref.title = description or None
            current.append(docref)
    yield from newest_first(current)

    app = BeautifulSoup(page, "html.parser").select_one(
        ".sv-sv-start-webapp-sok-forfattningssamlingar")
    page_id = re.search(r"\bpageId:\s*'([^']+)'", page)
    assert app is not None and page_id is not None, "AFFS search app is missing"
    portlet_id = str(app["id"]).removeprefix("svid").replace("_", ".", 1)
    archived = request(session, "POST", harvest.absolute(agency.base_url,
        "/appresource/%s/%s/getNewItems" % (page_id.group(1), portlet_id)),
        json={"searchValue": "", "filterList": "annulment", "sortOrder": False}).json()["data"]
    time.sleep(POLITENESS)
    refs = []
    for entry in archived:
        docref = harvest.ref(agency, entry["displayName"].replace(": ", ":"),
                            entry["URI"], seen, title=entry["description"] or None)
        if docref:
            refs.append(docref)
    yield from newest_first(refs)


AFFS = Agency(
    fs="affs", name="Arbetsförmedlingen", publisher="Arbetsförmedlingen",
    base_url="https://arbetsformedlingen.se",
    index_url="https://arbetsformedlingen.se/om-oss/var-verksamhet/styrning-och-resultat/forfattningssamling-affs",
    enumerate=affs_enumerate, resolve=resolve_landing,
    params={"classify": classify_single, "fs_from_designation": True},
)


# --------------------------------------------------------------------------
# AGVFS (Arbetsgivarverket) -- indexed + landing + single-PDF. The listing
# anchors carry the designation in their text ("AGVFS 2026:3 B3 …") and link to a
# landing that hangs the one regulation PDF. The same list carries six
# regulations from the predecessor SAVFS series under their own designation.
# Its seventh SAVFS entry announces a series split, rather than a regulation.
#
# CAVEAT: Arbetsgivarverket numbers its samling "YYYY:N Xn" (a subseries letter +
# counter, e.g. "AgVFS 2010:2 A2" and "AgVFS 2010:2 A3" -- two *distinct*
# documents sharing 2010:2). The framework's <fs>/<year>:<lop> basefile has no
# room for the Xn axis, so the two 2010:2 documents collapse to one basefile
# (only one is kept). All other AGVFS numbers are unique, so 9 of the 10 current
# documents harvest cleanly. See report.
# --------------------------------------------------------------------------

AGVFS = Agency(
    fs="agvfs", name="Arbetsgivarverket", publisher="Arbetsgivarverket",
    base_url="https://www.arbetsgivarverket.se",
    index_url="https://www.arbetsgivarverket.se/avtal-och-skrifter?category=32",
    enumerate=indexed_enumerate, resolve=resolve_landing,
    designation="AgVFS",
    params={"link_select": 'a[href*="/avtal-och-skrifter/agvfs/agvfs-"], '
                           'a[href*="/avtal-och-skrifter/agvfs/savfs-"]',
            "skip_re": r"SAVFS delas upp på två serier",
            "index_urls": [
                "https://www.arbetsgivarverket.se/avtal-och-skrifter?category=32",
                "https://www.arbetsgivarverket.se/avtal-och-skrifter?category=32&page=2",
            ],
            "pdf_select": 'a[href$=".pdf"]', "classify": classify_single},
)


# --------------------------------------------------------------------------
# FKFS (Försäkringskassan, lagrummet.forsakringskassan.se) -- the whole register
# is one embedded JSON corpus on /foreskrifter (each doc carries its own
# forfattningssamling -- FKFS or the predecessor RFFS/Riksförsäkringsverket --
# arsutgava, lopnummer and a Sitevision node id). A bespoke enumerate yields one
# DocRef per *base* regulation, routed to its own fs. The per-document detail page
# /foreskrifter/dokument?id=<id> hangs the family (grundförfattning + sammanställd
# consolidation + the change documents) as a <script data-props> JSON with real
# /download/ PDF URLs -- fkfs_resolve reads that and hands the download +
# record-writing to resolve_direct. RFFS records land under fs="rffs".
# --------------------------------------------------------------------------

RE_FKFS_DOC = re.compile(r'\{"nummer":"[^"]*".*?"samling":[^{}]*\}')


def fkfs_enumerate(session, agency):
    """One DocRef per regulation from FKFS's embedded register corpus."""
    corpus = html.unescape(request(session, "GET", agency.index_url).text)
    seen = set()
    for obj in RE_FKFS_DOC.findall(corpus):
        d = json.loads(obj)
        fs = d["forfattningssamling"].lower()          # "fkfs" or "rffs"
        lop = str(int(d["lopnummer"]))
        basefile = "%s/%s:%s" % (fs, d["arsutgava"], lop)
        if basefile in seen:
            continue
        seen.add(basefile)
        yield DocRef(
            basefile=basefile, fs=fs if fs != agency.fs else None,
            identifier="%s %s:%s" % (d["forfattningssamling"], d["arsutgava"], lop),
            url="%s/dokument?id=%s" % (agency.index_url, d["id"]),
            title=d.get("titel"))


def fkfs_resolve(session, agency, ref, root, delay=0.5, *, log=print, rejects=None):
    """Read a base regulation's family JSON off its detail page (grundförfattning +
    sammanställd + change documents, each with a real /download/ PDF URL) into
    ``ref.extra`` and delegate download + record-writing to resolve_direct."""
    page = request(session, "GET", ref.url).text
    props = next(p for p in re.findall(r'data-props="([^"]*)"', page)
                 if "baseDocument" in p)
    fam = json.loads(html.unescape(props))
    base = fam["baseDocument"]
    current = fam.get("currentDocument")     # None when there is no sammanställd version
    amendments = []
    for c in fam.get("changeDocuments", []):
        meta = c.get("metadata", {})
        nummer = meta.get("dokument_nr", {}).get("value")
        prefix = meta.get("forfattningssamling", {}).get("value") or ref.identifier.split()[0]
        amendments.append({"identifier": "%s %s" % (prefix, nummer) if nummer else None,
                           "url": harvest.absolute(agency.base_url, c["url"])})
    ref.extra = {
        "regulation_url": harvest.absolute(agency.base_url, base["url"]),
        "consolidations": [{"url": harvest.absolute(agency.base_url, current["url"])}]
                          if current and current.get("url") and current["url"] != base["url"] else [],
        "amendments": amendments,
        "title": ref.title, "source_url": ref.url,
    }
    return resolve_direct(session, agency, ref, root, delay, log=log, rejects=rejects)


FKFS = Agency(
    fs="fkfs", name="Försäkringskassan", publisher="Försäkringskassan",
    base_url="https://lagrummet.forsakringskassan.se",
    index_url="https://lagrummet.forsakringskassan.se/foreskrifter",
    enumerate=fkfs_enumerate, resolve=fkfs_resolve,
)


# --------------------------------------------------------------------------
# PFS (Pensionsmyndigheten) -- indexed + DIRECT (the listing anchor is the PDF, an
# AEM /content/dam/ file). The page mixes four series as flat PDFs: PFS (its own),
# the predecessor RFFS + FKFS föreskrifter it administers, and PRS (rättsliga
# ställningstaganden -- not författningar). PRS are dropped by skip_re;
# predecessor RFFS and FKFS regulations are enumerated and routed to rffs and
# fkfs via series_slug.
# --------------------------------------------------------------------------

def pfs_resolve(session, agency, ref, root, delay=0.5, *, log=print, rejects=None):
    """PFS listing mixes PFS with predecessor RFFS and FKFS regulations.
    FKFS's own register owns RFFS and FKFS; PFS must never overwrite an existing
    record on disk (#78). Missing predecessor regulations dropped by FK are
    downloaded with their historical publisher and clean title."""
    fs = ref.fs or agency.fs
    dest = record_path(root, fs, ref.basefile)
    if fs in ("rffs", "fkfs") and compress.exists(dest):
        return compress.read_json(dest)
    if ref.title:
        clean = re.sub(r"\s*\(\s*pdf\s*,\s*[\d.]+\s*[kKmM]?[bB]\s*\)", "", ref.title, flags=re.I).strip()
        ref.title = clean
        if ref.extra:
            ref.extra["title"] = clean
    publisher = {"rffs": "Riksförsäkringsverket", "fkfs": "Försäkringskassan"}.get(fs, agency.publisher)
    target_agency = agency
    if publisher != agency.publisher:
        target_agency = replace(agency, publisher=publisher)
    return resolve_direct(session, target_agency, ref, root, delay, log=log, rejects=rejects)


PFS = Agency(
    fs="pfs", name="Pensionsmyndigheten", publisher="Pensionsmyndigheten",
    base_url="https://www.pensionsmyndigheten.se",
    index_url="https://www.pensionsmyndigheten.se/om-pensionsmyndigheten/allmanna-handlingar/lagar-och-regler",
    enumerate=indexed_enumerate, resolve=pfs_resolve,
    params={"link_select": 'a[href*="reskrifter/"][href$=".pdf"]', "direct": True,
            "skip_re": r"\bPRS\b"},
)


# --------------------------------------------------------------------------
# Closed and browser-gated författningssamlingar. Socialstyrelsen's SOSFS is a
# closed series (no live harvester; its documents live in the corpus, and its
# successor HSLF-FS is harvested by the six scopes below). SKVFS is live but
# must use Camoufox because F5 rejects plain HTTP clients and ordinary
# Playwright Chromium alike; its transport's browser flag selects Camoufox
# without affecting any other agency. The one SKVFS register also
# enumerates the closed RSFS predecessor (cited "RSFS 1985:20", so its own code
# + URIs) into its own namespace, so RSFS needs no second sweep.
# --------------------------------------------------------------------------

def frozen_agency(fs, name, publisher, designation, site):
    """A closed/static författningssamling: a registry entry with no live
    enumerate/resolve, so nothing new is harvested -- its historical documents
    live in the corpus like any other source's. ``site`` is the agency's home
    page, kept for provenance though no harvester reads it."""
    return Agency(fs=fs, name=name, publisher=publisher, base_url=site,
                  index_url=site, designation=designation)


# SVKFS (Affärsverket svenska kraftnät) is not live-harvestable for a different
# reason: SvK has effectively delegated its regulatory output to Energimarknads-
# inspektionen (EIFS); its current SvKFS page lists a single upphävd föreskrift
# (SvKFS 2005:2, replaced by EIFS 2025:2) with no PDF and no register to scrape.
# SJVFS (Statens jordbruksverk): the register is a Sitevision search portlet
# over Jordbruksverket's public SharePoint document library (1,506 rows on 31
# pages, 2026-09). Each hit is one PDF: its own number in
# ``Ändringsföreskriftnr`` for an amendment, ``Grundföreskriftnr`` for a base
# (which an amendment carries too, as the base it amends). Numbers print bare
# ("2023:21") except for the predecessor series the register keeps -- LSFS
# (Lantbruksstyrelsen, to 1991), LBS (its kungörelser), DFS (Djurskydds-
# myndigheten, 2004-07) -- and a bare number predating SJVFS (1991) is LSFS.
# The tags Aktuell/Historik/Upphävd describe the *file* (SJVFS 2025:17's
# rättelseblad is "Aktuell" beside the "Historik" original), not the document's
# legal state, so nothing is read from them; whether a document is in force is
# what the repealing documents say (#35). When several files share a number,
# the document proper is the one whose text opens with the masthead
# ("författningssamling", the ISSN); the rest are its bilagor or corrections.
RE_SJVFS_NUMBER = re.compile(r"(?:(SJVFS|LSFS|LBS|DFS)\s+)?(\d{4}):(\d+)$")
RE_SJVFS_MASTHEAD = re.compile(r"författningssamling|ISSN", re.I)
# the predecessor series the register keeps, their years (series.json) and
# the possessive their documents' titles open with
SJVFS_PREDECESSORS = {"LBS": (0, 1979, "Lantbruksstyrelsens"),
                      "LSFS": (1980, 1990, "Lantbruksstyrelsens"),
                      "DFS": (2004, 2007, "Djurskyddsmyndighetens")}


def sjvfs_designation(tags, title=""):
    """The printed series of a register row. Its own field's designation when
    it prints one; else the base row's, if that series was still issued in the
    row's year (a bare "1986:18" amending "LSFS 1980:8" is LSFS, a bare
    "2009:19" amending "DFS 2004:22" is SJVFS); else the agency the title opens
    with, since the register drops the DFS designation on some 2004-07 rows
    ("Djurskyddsmyndighetens föreskrifter om …" under a bare "2004:19"); else
    SJVFS from 1991 and LSFS before."""
    own = RE_SJVFS_NUMBER.fullmatch(tags.get("Ändringsföreskriftnr") or tags.get("Grundföreskriftnr") or "")
    if own is None:
        return None
    year = int(own.group(2))
    base = RE_SJVFS_NUMBER.fullmatch(tags.get("Grundföreskriftnr") or "")
    designation = own.group(1)
    if not designation and base and base.group(1):
        first, last, _ = SJVFS_PREDECESSORS[base.group(1)]
        designation = base.group(1) if first <= year <= last else None
    if not designation:
        designation = next((d for d, (first, last, agency) in SJVFS_PREDECESSORS.items()
                            if first <= year <= last and title.startswith(agency)), None)
    if not designation:
        designation = "SJVFS" if year >= 1991 else "LSFS"
    return designation, own.group(2), str(int(own.group(3)))


def sjvfs_enumerate(session, agency):
    """Jordbruksverket's Sitevision proxy over its public SharePoint register."""
    request(session, "GET", agency.index_url)      # the portlet's session cookie
    rows = {}
    page = 1
    while True:
        result = request(
            session, "POST", agency.params["search_url"],
            json={"searchData": {"newSearch": False, "page": page,
                                 "refinementfilters": []},
                  "filters": "[]"}).json()["result"]["searchResult"]
        for hit in result["hits"]:
            tags = {tag["name"]: tag["value"] for tag in hit["complexTags"]}
            number = sjvfs_designation(tags, hit.get("title") or "")
            if number is None:
                continue        # the search also indexes unnumbered forms and images
            proper = bool(RE_SJVFS_MASTHEAD.search(html.unescape(hit.get("summary") or "")[:300]))
            rows.setdefault(number, []).append((proper, hit))
        if not result["pagination"].get("next"):
            break
        page += 1
        time.sleep(0.3)
    seen = set()
    refs = []
    for (designation, arsutgava, lopnummer), hits in rows.items():
        proper, hit = next(((p, h) for p, h in hits if p), hits[0])
        docref = direct_docref(agency, fs_code(designation), arsutgava, lopnummer,
                               hit["link"], seen,
                               identifier="%s %s:%s" % (designation, arsutgava, lopnummer),
                               title=hit.get("title"))
        if docref:
            refs.append(docref)
    yield from newest_first(refs)


SJVFS = Agency(
    fs="sjvfs", name="Statens jordbruksverk", publisher="Statens jordbruksverk",
    base_url="https://jordbruksverket.se",
    index_url="https://jordbruksverket.se/om-jordbruksverket/forfattningar",
    enumerate=sjvfs_enumerate, resolve=resolve_direct, designation="SJVFS",
    params={"search_url": "https://jordbruksverket.se/appresource/"
                          "4.3b03b79b16ee86d57cada45c/"
                          "12.44ec123117d9b92687e63acd/search"},
)
# the predecessor series the SJVFS register keeps, filed under their own codes
LSFS = frozen_agency("lsfs", "Lantbruksstyrelsen", "Statens jordbruksverk", "LSFS",
                     "https://jordbruksverket.se")
LBS = frozen_agency("lbs", "Lantbruksstyrelsen", "Statens jordbruksverk", "LBS",
                    "https://jordbruksverket.se")
DFS = frozen_agency("dfs", "Djurskyddsmyndigheten", "Statens jordbruksverk", "DFS",
                    "https://jordbruksverket.se")

SVKFS = frozen_agency("svkfs", "Affärsverket svenska kraftnät",
                      "Affärsverket svenska kraftnät", "SvKFS",
                      "https://www.svk.se")

# MTFS (Tillväxtanalys) sits behind the same F5/Shape JavaScript bot-defense as
# SKVFS. Its one-page Sitevision register and direct PDFs work through the same
# Camoufox transport, selected only by these two Agency configs.
MTFS = Agency(
    fs="mtfs", name="Tillväxtanalys",
    publisher="Myndigheten för tillväxtpolitiska utvärderingar och analyser",
    base_url="https://www.tillvaxtanalys.se",
    index_url=mtfs.INDEX_URL,
    enumerate=mtfs.enumerate_register,
    resolve=mtfs.resolve,
    designation="MTFS",
    # a courtesy interval, not a measured limit: this register is 16 documents
    # and Tillväxtanalys has never rate-limited the walk (rule:respect-politeness)
    transport=Transport(browser=True, browser_pace=2.0),
)

SKVFS = Agency(
    fs="skvfs", name="Skatteverket", publisher="Skatteverket",
    base_url="https://www4.skatteverket.se",
    index_url=skvfs.INDEX_URL,
    enumerate=skvfs.enumerate_register,
    resolve=skvfs.resolve,
    designation="SKVFS",
    # www4.skatteverket.se rejects everything for minutes once some 30
    # navigations land inside two -- the same rate rule `rs.download` paces for
    transport=Transport(browser=True, browser_pace=20.0),
)
RSFS = frozen_agency("rsfs", "Riksskatteverket", "Skatteverket", "RSFS",
                     "https://www.skatteverket.se")
# Statens livsmedelsverks författningssamling, the series before LIVSFS (2002);
# its documents come off Livsmedelsverket's own year pages through the LIVSFS
# scope's `fs_from_designation`, so it needs no sweep of its own
SLVFS = frozen_agency("slvfs", "Statens livsmedelsverk", "Livsmedelsverket", "SLVFS",
                      "https://www.livsmedelsverket.se")
SOSFS = frozen_agency("sosfs", "Socialstyrelsen", "Socialstyrelsen", "SOSFS",
                      "https://www.socialstyrelsen.se")


# --------------------------------------------------------------------------
# STKFA + ESVFA (Statskontoret) -- the one samling pair published as a website
# rather than as PDFs. Statskontoret took over ESV's rulemaking, and both series
# live on in the current EA-regelverket: one walk of that tree lists both, and
# `DocRef.fs` files each document under its own samling (:mod:`statskontoret`).
# --------------------------------------------------------------------------

STKFA = Agency(
    fs="stkfa", name="Statskontoret", publisher="Statskontoret",
    designation="STKFA",
    base_url="https://forum.statskontoret.se",
    index_url="https://forum.statskontoret.se/ea-regelverket/",
    enumerate=statskontoret.enumerate_regulations, resolve=statskontoret.resolve,
)
# ESVFA issues nothing new, so it has no harvester of its own -- but unlike the
# other closed series its documents are not only in the corpus: they are the
# EA-regelverket's current text and arrive through the STKFA scope above. The row
# is what gives them their own designation and issuing agency.
ESVFA = frozen_agency("esvfa", "Ekonomistyrningsverket", "Ekonomistyrningsverket",
                      "ESVFA", "https://www.esv.se")


# --------------------------------------------------------------------------
# HSLF-FS -- the one samling with several publishers. Seven agencies issue into
# Gemensamma författningssamlingen avseende hälso- och sjukvård, socialtjänst,
# läkemedel, folkhälsa m.m., each publishing on its own site, so the samling is
# six entries rather than one: they share ``fs="hslffs"`` (every document lands
# under the one samling, identified "HSLF-FS <år>:<nr>") and are told apart by
# their ``scope``, which is the registry key and the CLI scope name. The
# ``publisher`` is the agency that runs the listing; the issuing agency of a
# single document is the one its PDF masthead names, which the parser reads
# (Socialstyrelsen's list carries Rättsmedicinalverkets and E-hälsomyndighetens
# föreskrifter too).
#
# ``samlingar`` is the scope's own allow-list of what it may file: every site
# still lists the closed predecessor samling its agency took over, and each
# document goes under its own printed designation (the ``fs_from_designation``
# rule, here spelled per scope so an unexpected samling raises).
#
# The samling is slugged `hslffs` (hyphen stripped) -- the ELSÄK-FS ->
# `elsakfs` precedent and the `^[a-zåäö]+fs/…` layout locator agree; every
# entry's `designation` carries the printed "HSLF-FS" the identifier needs.
# --------------------------------------------------------------------------

HSLFFS_SOS = Agency(
    fs="hslffs", scope="hslffs-sos", name="Socialstyrelsen",
    publisher="Socialstyrelsen", designation="HSLF-FS",
    base_url="https://www.socialstyrelsen.se",
    index_url="https://www.socialstyrelsen.se/kunskapsstod-och-regler/"
              "regler-och-riktlinjer/foreskrifter-och-allmanna-rad/",
    enumerate=hslffs.sos_enumerate, resolve=hslffs.resolve_page,
    params={
        "samlingar": {"hslffs": "HSLF-FS", "sosfs": "SOSFS"},
        "konsoliderade_url": "https://www.socialstyrelsen.se/kunskapsstod-och-"
                             "regler/regler-och-riktlinjer/foreskrifter-och-"
                             "allmanna-rad/konsoliderade-foreskrifter/",
        "konsoliderade_select":
            'a.page-sub-navigation__link[href*="/konsoliderade-foreskrifter/"]',
        # the publication page links its own PDF under an artikelkatalog GUID;
        # the older `/globalassets/…/artikelkatalog/<articleNumber>.pdf` form
        # the frozen records were imported under now redirects to the
        # publication index, so the page is read rather than the URL guessed
        "body_url": hslffs.css_url(
            'a.publication-wrapper__main-doc[href$=".pdf"]'),
        # a Socialstyrelsen konsoliderad page *is* the consolidated text, and
        # its "Ladda ner" register is the only place the amendments are listed
        "consolidation_form": "page",
        "consolidation_amendments": hslffs.sos_amendments,
    },
)

HSLFFS_FOHM = Agency(
    fs="hslffs", scope="hslffs-fohm", name="Folkhälsomyndigheten",
    publisher="Folkhälsomyndigheten", designation="HSLF-FS",
    base_url="https://www.folkhalsomyndigheten.se",
    index_url="https://www.folkhalsomyndigheten.se/publikationer-och-material/"
              "publikationer/?type%5B%5D=F%C3%B6reskrifter&sort%5B%5D=date",
    enumerate=hslffs.fohm_enumerate, resolve=hslffs.resolve_page,
    params={
        "samlingar": {"hslffs": "HSLF-FS", "fohmfs": "FoHMFS", "fhifs": "FHIFS"},
        "page_url": "https://www.folkhalsomyndigheten.se/publikationer-och-"
                    "material/publikationer/?type%5B%5D=F%C3%B6reskrifter"
                    "&sort%5B%5D=date&pn={page}",
        "row_select": 'a.headline--linked[href*="/publikationsarkiv/"]',
        # 25 rows a page over 115 rows; the cap is the pager-does-not-terminate
        # trip, not the expected depth
        "page_cap": 40,
        "body_url": hslffs.css_url('a.link.file.pdf[href$=".pdf"]'),
        # a konsoliderad row publishes no PDF at all: the listed page carries a
        # "Läs publikation" button over a `?pub=<id>` view, and *that* view is
        # server-rendered with the consolidated text plus the family's printed
        # PDFs. The reader is stored as the consolidation, the same HTML route
        # Socialstyrelsen's pages take. (The button's own /pubreader/api/read
        # and /pubreader/api/download endpoints 404 a plain GET.)
        "consolidation_form": "page",
        "consolidation_page_url": hslffs.css_url("a.publication-open[href]"),
        "consolidation_amendments": hslffs.fohm_amendments,
    },
)

HSLFFS_IVO = Agency(
    fs="hslffs", scope="hslffs-ivo", name="Inspektionen för vård och omsorg",
    publisher="Inspektionen för vård och omsorg", designation="HSLF-FS",
    base_url="https://www.ivo.se",
    index_url="https://www.ivo.se/aktuellt/publikationer/foreskrifter/",
    enumerate=hslffs.enumerate_files, resolve=resolve_direct,
    params={
        "samlingar": {"hslffs": "HSLF-FS"},
        "link_select": 'a[href*="/publikationer/foreskrifter/"][href$=".pdf"]',
    },
)

# The stibodirect shop is the one known gap: HSLF-FS 2025:65 is published only
# at https://mfof.stibodirect.com/categorynav.aspx?catid=2597, which redirects
# to itself without a cookie, and is not on the page harvested here.
HSLFFS_MFOF = Agency(
    fs="hslffs", scope="hslffs-mfof",
    name="Myndigheten för familjerätt och föräldraskapsstöd",
    publisher="Myndigheten för familjerätt och föräldraskapsstöd",
    designation="HSLF-FS",
    base_url="https://www.mfof.se",
    # MFoF relaunched its site on 2026-09-10 and the old page 404s. The listing
    # is now one page under familjeratt/regler-och-riktlinjer, and its rows are
    # Sitevision /download/ links whose own text carries the whole title, the
    # designation and the role ("… (HSLF-FS 2021:64 KONSOLIDERAD VERSION)") --
    # so no enclosing row has to supply the number any more.
    index_url="https://www.mfof.se/familjeratt/regler-och-riktlinjer/"
              "foreskrifter-och-allmanna-rad",
    enumerate=hslffs.enumerate_files, resolve=resolve_direct,
    params={
        "samlingar": {"hslffs": "HSLF-FS"},
        "link_select": 'a[href*="/download/"]',
    },
)

HSLFFS_TLV = Agency(
    fs="hslffs", scope="hslffs-tlv",
    name="Tandvårds- och läkemedelsförmånsverket",
    publisher="Tandvårds- och läkemedelsförmånsverket", designation="HSLF-FS",
    base_url="https://www.tlv.se",
    index_url="https://www.tlv.se/om-tlv/regelverk/foreskrifter.html",
    enumerate=hslffs.tlv_enumerate, resolve=resolve_direct,
    params={
        "samlingar": {"hslffs": "HSLF-FS", "tlvfs": "TLVFS", "lfnfs": "LFNFS"},
        # one collapsible panel per base act, its files under the
        # "Grundföreskrift:" / "Konsoliderad:" / "Ändrad:" headings inside it
        "panel_select": "div.sv-collapsible-content",
        "link_select": 'a[href*="/download/"][href$=".pdf"]',
    },
)

HSLFFS_LV = Agency(
    fs="hslffs", scope="hslffs-lv", name="Läkemedelsverket",
    publisher="Läkemedelsverket", designation="HSLF-FS",
    base_url="https://www.lakemedelsverket.se",
    index_url="https://www.lakemedelsverket.se/sv/lagar-och-regler/foreskrifter",
    enumerate=hslffs.lv_enumerate, resolve=hslffs.resolve_page,
    params={
        # LVFS is Läkemedelsverkets own closed samling; the register also
        # carries the SOSFS föreskrifter Socialstyrelsen issued on medicines
        # before the responsibility moved (SOSFS 1991:5 is the one on the list)
        "samlingar": {"hslffs": "HSLF-FS", "lvfs": "LVFS", "sosfs": "SOSFS"},
        "feed_url": hslffs.LV_FEED_URL,
        "body_url": hslffs.lv_body_url,
        "consolidation_form": "file",
    },
)


# scope name -> Agency: the CLI's `lagen foreskrift download <scope>` names,
# and the keys `download.sync` fans out over. The scope is the fs code for the
# 76 samlingar one agency owns outright, and `hslffs-<publisher>` for the six
# sites that all publish into HSLF-FS. New agencies append here; a new *site
# shape* is a new enumerate/classify in harvest.py, not a new pipeline.
REGISTRY = {a.scope or a.fs: a for a in (
    FFFS, SSMFS, NFS, KIFS, BFS,                       # first wave (5)
    ELSAKFS, RGKFS, LMFS, KOVFS, PTSFS, MCFFS,         # second wave (10):
    LIVSFS, STEMFS, TFS, SIFS,                         #   ELSÄK-FS … SIFS
    PMFS, RPSFS,                                       # third wave: police FS (2)
    EIFS, HVMFS, SKSFS, SGUFS,                         # fourth wave: the rest of
    DVFS, KVFS, KFMFS, KBVFS,                          #   the lagrummet.se list
    FFS, KFS, MIGRFS, AAFS,
    PRVFS, RAFS, RAMS, RFS, KRFS,
    BFNAR, BOLFS, CSNFS, RIFS,
    IAFFS, IMYFS, KAMFS, KKVFS,
    STFS, SJOFS, TPPVFS, VRFS, VALFS,
    MEMYFS, MDFFS, MYHFS,
    SKOLFS, SISFS, UHRFS, UFS,
    SCBFS, STAFS, TVFS,
    AFS, TSFS, TRVFS,
    AFFS, AGVFS, FKFS, PFS,
    SJVFS,                                             # live: Sitevision/SharePoint register
    SVKFS,                                             # closed: no public documents/register
    MTFS, SKVFS,                                       # live: Camoufox for the F5 wall
    RSFS, SOSFS, SLVFS,                                # closed series; RSFS also emitted by SKVFS, SLVFS by LIVSFS
    LSFS, LBS, DFS,                                    # closed series the SJVFS register keeps
    STKFA, ESVFA,                                      # one website, two samlingar
    HSLFFS_SOS, HSLFFS_FOHM, HSLFFS_IVO,               # one samling, six publishing
    HSLFFS_MFOF, HSLFFS_TLV, HSLFFS_LV,                #   sites (fs="hslffs")
)}

# fs code -> the Agency that speaks for that samling: its printed designation
# and the org behind it. Not the same map as REGISTRY, which is keyed by scope
# -- six scopes share `hslffs`, and everything keyed by *samling* rather than by
# publisher (`model.printed_designation`, the parser's designation->slug table)
# wants one row per fs. The first scope registered for an fs is that row, so
# HSLF-FS is spoken for by Socialstyrelsen, which runs the samling.
SAMLINGAR: dict[str, Agency] = {}
for _agency in REGISTRY.values():
    SAMLINGAR.setdefault(_agency.fs, _agency)
