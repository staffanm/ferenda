"""The njel (Nordic Journal of European Law) walk: the platform's one
archive page, then each issue page's article summaries, each article's own
page for its first page number, and the per-article PDFs the summaries name.

The journal is on an OJS platform, and the platform's archive page is the
whole inventory: one card per issue, with the volume and number on one line
("Vol. 9 No. 2") and the year on the next. An issue page's article summaries
carry the title, the authors and a PDF link where the platform has set
one. The new theme sets title and subtitle as one string, joined with ": ",
" : " or a space, and no page sets the subtitle apart, so the record keeps
the title the way the page states it. Records stored before the change
keep the title without its subtitle. The summaries set no
page range since the platform's theme change in 2026-11, so the first page
comes from the article page's own `citation_firstpage`.

The platform's PDF link is the article's *view* page, an HTML shell around
the PDF; the same address with `view` written `download` streams the PDF
itself, and that is the document the walk stores. A summary that names no
PDF is an article the platform has not published one for: the record keeps
it and states no document, so the parse mines nothing behind it.
"""

import re
import time

from bs4 import BeautifulSoup

from ..lib import harvest, net
from ..lib.util import normalize_space
from .journals import NJEL

__all__ = ["njel_sync"]

RE_ISSUE_HREF = re.compile(
    r"journals\.lub\.lu\.se/njel/issue/view/([^/]+)/?$")
# The issue card's volume line ("Vol. 2 No. 2"): the volume is the year
# since the journal's first volume in 2018, the number the issue within its
# year. The card states the year on its own line.
RE_ISSUE_VOLUME = re.compile(r"^Vol\.\s*(\d+)\s+No\.\s*(\d+)$")
RE_YEAR = re.compile(r"^\d{4}$")


def _card_line(card, css, what):
    element = card.select_one(css)
    if element is None:
        raise ValueError("no njel %s on the card for %s" % (what, card.get("href")))
    return normalize_space(element.get_text(" ", strip=True))


def _njel_issues(session):
    """The journal's whole issue inventory off the one archive page. Each
    issue's card states its volume and number, and its year: the card's
    title can say anything the journal sets it to (the first card says
    "Inaugural Issue"), and the platform's own id for an issue can be a word
    as well as a number (the 2019 special issue's is), so the card's volume
    and year lines are the statements that cover every card."""
    html = net.request(session, "GET", NJEL.listings[0]).text
    soup = BeautifulSoup(html, "html.parser")
    issues = []
    seen = set()
    for card in soup.select("a.issue-cover-summary"):
        href = card.get("href")
        assert isinstance(href, str)
        match = RE_ISSUE_HREF.search(href)
        if match is None or match.group(1) in seen:
            continue
        seen.add(match.group(1))
        line = _card_line(card, ".issue-cover-summary-vol", "volume line")
        volume = RE_ISSUE_VOLUME.match(line)
        if volume is None:
            raise ValueError("no njel volume and number in the line %r" % line)
        year = _card_line(card, ".issue-cover-summary-year", "year line")
        if RE_YEAR.match(year) is None:
            raise ValueError("no njel year in the line %r" % year)
        # the journal numbers its volumes by year since its first volume in
        # 2018: a card that states a volume beside a year it does not belong
        # to is a card the page has broken, and the walk says so
        if int(volume.group(1)) != int(year) - 2017:
            raise ValueError("njel card %r states a volume beside "
                             "a year it does not belong to" % href)
        issues.append({"id": match.group(1), "year": year,
                       "issue": volume.group(2)})
    if not issues:
        raise ValueError("the njel archive names no issues -- the page moved")
    return issues


def _njel_first_page(html, url):
    """The article page's `citation_firstpage`, or None when the page sets
    none. The older issues number their front matter in Roman numerals
    ("III"), and the token keeps the numeral the journal writes."""
    meta = BeautifulSoup(html, "html.parser").find(
        "meta", attrs={"name": "citation_firstpage"})
    if meta is None:
        return None
    page = normalize_space(str(meta.get("content", "")))
    if not re.fullmatch(r"\d+|[IVXLCDM]+", page):
        raise ValueError("njel %s: an unreadable first page %r" % (url, page))
    return page


def _njel_records_from_page(html, issue_url, year, issue, read_article):
    """One issue page's article summaries as records, in the issue's own
    order. The title is the summary's heading, subtitle included; the page is the first page that `read_article(url)`, the article
    page's HTML, states; the document is the summary's PDF link, the
    platform's view address written as the download that streams the PDF.
    A summary without a PDF link names an article with no document, and it
    is kept as one."""
    soup = BeautifulSoup(html, "html.parser")
    records = []
    for block in soup.select("div.article-summary"):
        link = block.select_one("a.article-summary-link")
        heading = block.select_one("h3.article-summary-title")
        if link is None or heading is None:
            raise ValueError("njel %s(%s): a summary sets no title"
                             % (year, issue))
        title = normalize_space(heading.get_text(" ", strip=True))
        if not title:
            raise ValueError("njel %s(%s): a summary names no title"
                             % (year, issue))
        authors = block.select_one("div.article-summary-authors")
        fattare = normalize_space(authors.get_text(" ", strip=True)) \
            if authors is not None else None
        article_url = link.get("href")
        assert isinstance(article_url, str)
        galley = block.select_one("a.article-summary-galley")
        document_url = None
        if galley is not None:
            href = galley.get("href")
            assert isinstance(href, str)
            if "/article/view/" not in href:
                raise ValueError("njel %s(%s): an unexpected PDF link %r"
                                 % (year, issue, href))
            document_url = href.replace("/article/view/",
                                        "/article/download/")
        seq = "%02d" % (len(records) + 1)
        records.append({
            "basefile": "njel/%s-%s-%s" % (year, issue, seq),
            "journal": "njel",
            "year": year,
            "issue": issue,
            "seq": seq,
            "titel": title,
            "fattare": fattare,
            "sammanfattning": None,
            "sida": _njel_first_page(read_article(article_url), article_url),
            "source_url": issue_url,
            "document_url": document_url,
        })
    if not records:
        raise ValueError("njel %s(%s): the issue page sets no summaries"
                         % (year, issue))
    return records


def njel_sync(root, full=False, only=None, limit=None, delay=0.5):
    """The journal's whole archive: the one archive page, then the issue
    pages newest-first and every PDF the issue names. The host asks for a
    sixty-second crawl delay, so a watermark on the issue's year is what
    keeps a caught-up run to one archive read and one newest-issue-page
    read instead of re-reading the whole archive. `--only
    njel/2024-1-01` names its own issue, which is then the only issue page
    fetched and the walk stores that one document."""
    session = net.open_session(NJEL.transport)
    issues = _njel_issues(session)
    if only:
        # the basefile names its own issue, so an --only run reads that one
        # issue page instead of the archive
        year, issue, _seq = only.split("/", 1)[1].split("-")
        issues = [i for i in issues
                  if (i["year"], i["issue"]) == (year, issue)]
    # newest issue first: the journal publishes its articles in issues, so a
    # caught-up run proves its newest issue is complete and stops, and the
    # archive behind it is never re-read
    issues.sort(key=lambda i: (i["year"], i["issue"]), reverse=True)

    def read(url):
        html = net.request(session, "GET", url).text
        time.sleep(delay)
        return html

    def records(issue):
        url = "%s/issue/view/%s" % (NJEL.base, issue["id"])
        return _njel_records_from_page(read(url), url, issue["year"],
                                       issue["issue"], read)

    return harvest.issue_walk(
        root, "njel", issues, records,
        # the journal lists an article it never published a PDF for: the
        # record alone is that entry
        body=lambda record: ((lambda: net.request(
            session, "GET", record["document_url"]).content)
            if record["document_url"] else None),
        missing="the njel archive carries no article %s",
        delay=delay, full=full, only=only, limit=limit)