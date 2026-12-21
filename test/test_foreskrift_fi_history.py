"""FI's one search register, read as the bases in force and then the repealed ones."""

from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup

from ferenda.foreskrift import agencies, harvest
from ferenda.lib import compress
from ferenda.lib.harvest import write_record
from ferenda.lib.util import record_path

FILES = Path(__file__).parent / "files" / "foreskrift"
REGISTER = "https://www.fi.se/sv/regler/fis-forfattningssamling-fffs/sok-fffs/"
HISTORICAL_URL = REGISTER + "2001/20015/"
BFFS_URL = REGISTER + "198722/"
PDF_URL = "https://www.fi.se/contentassets/48819e0fc0ae49868ac486f9e82abeb8/fffs0105.pdf"


def _serve(monkeypatch):
    pages = {
        agencies.FFFS.index_url: (FILES / "fi-current-base-register.html").read_text(),
        agencies.FFFS.params["archive_url"]: (FILES / "fi-repealed-base-register.html").read_text(),
        HISTORICAL_URL: (FILES / "fi-historical-2001-5.html").read_text(),
        BFFS_URL: (FILES / "fi-bffs-1987-22.html").read_text(),
    }
    asked, pauses = [], []

    def request(_session, _method, url, **_kwargs):
        asked.append(url)
        if url.endswith(".pdf"):
            return SimpleNamespace(content=b"%PDF-1.4 official historical regulation")
        return SimpleNamespace(text=pages[url], content=pages[url].encode())

    monkeypatch.setattr(harvest, "request", request)
    monkeypatch.setattr(harvest.time, "sleep", pauses.append)
    monkeypatch.setattr(harvest, "set_deadline", lambda *_args: None)
    return asked, pauses


@pytest.mark.parametrize(("url", "fixture"), [
    (agencies.FFFS.index_url, "fi-current-base-register.html"),
    (agencies.FFFS.params["archive_url"], "fi-repealed-base-register.html")])
def test_fi_queries_state_every_flag_the_answering_form_shows(url, fixture):
    # the form FI answered with echoes the filter it applied
    form = BeautifulSoup((FILES / fixture).read_text(), "html.parser").find("form")
    flags = {box["name"]: "true" if box.has_attr("checked") else "false"
             for box in form.select('input[type="checkbox"]')}
    query = parse_qs(urlsplit(url).query)
    assert flags == {key: query[key][0] for key in flags}
    assert flags["grundforfattning"] == "true" and flags["andringsforfattning"] == "false"
    assert flags["active"] != flags["canceled"]


def test_fi_enumerates_bases_in_force_then_the_repealed_ones(monkeypatch):
    asked, pauses = _serve(monkeypatch)
    refs = list(agencies.fi_enumerate(None, agencies.FFFS))
    assert [(ref.basefile, ref.identifier) for ref in refs] == [
        ("fffs/2026:38", "FFFS 2026:38"),
        ("fffs/2023:22", "FFFS 2023:22"),      # a title slug, no number in the URL
        ("fffs/1991:16", "FFFS 1991:16"),
        ("bffs/1991:16", "BFFS 1991:16"),      # the same number, another document
        ("fffs/2011:23", "FFFS 2011:23"),      # nested under FFFS 2009:3 in the URL
        ("fffs/2001:5", "FFFS 2001:5"),
        ("bffs/1987:22", "BFFS 1987:22")]
    assert refs[5].url == HISTORICAL_URL
    assert asked == [agencies.FFFS.index_url, agencies.FFFS.params["archive_url"]]
    assert pauses[0] >= 0.3


def test_a_bffs_act_keeps_its_text_though_fi_labels_the_file_fffs(tmp_path, monkeypatch):
    _serve(monkeypatch)
    [ref] = [r for r in agencies.fi_enumerate(None, agencies.FFFS) if r.basefile == "bffs/1987:22"]
    record = agencies.FFFS.resolve(None, agencies.FFFS, ref, tmp_path, delay=0)
    assert (record["fs"], record["identifier"]) == ("bffs", "BFFS 1987:22")
    assert record["files"]["regulation"]["url"].endswith("/bffs8722.pdf")
    assert (tmp_path / "bffs" / "bffs-1987-22-regulation.pdf").exists()


def test_fi_deep_harvest_fills_a_historical_gap_without_refetching_held_documents(tmp_path, monkeypatch):
    asked, _ = _serve(monkeypatch)
    held = []
    for basefile in ["fffs/2026:38", "fffs/2023:22", "fffs/2011:23", "fffs/1991:16",
                     "bffs/1991:16", "bffs/1987:22"]:
        fs, number = basefile.split("/")
        path = record_path(tmp_path, fs, basefile)
        write_record(path, {"identifier": "%s %s" % (fs.upper(), number)})
        held.append((path, compress.stat(path).st_mtime_ns))
    harvest.HarvestWatermark(tmp_path / "fffs" / ".watermark.json").save("2026-10-17")

    # The current base already ends an ordinary incremental run. The archive
    # stays lazy until an operator requests a deep walk.
    result = harvest._harvest_session(agencies.FFFS, tmp_path, None, False, False,
                                      None, None, 0, lambda _msg: None)
    assert result[1] == 0
    assert asked == [agencies.FFFS.index_url]
    asked.clear()
    result = harvest._harvest_session(agencies.FFFS, tmp_path, None, False, True,
                                      None, None, 0, lambda _msg: None)
    assert result[1] == 1
    assert asked == [agencies.FFFS.index_url, agencies.FFFS.params["archive_url"],
                     HISTORICAL_URL, PDF_URL]
    record = compress.read_json(record_path(tmp_path, "fffs", "fffs/2001:5"))
    assert record["identifier"] == "FFFS 2001:5"
    assert record["files"]["regulation"]["url"] == PDF_URL
    assert all(compress.stat(path).st_mtime_ns == stamp for path, stamp in held)
    assert not compress.read_json(tmp_path / "fffs" / ".watermark.json")["dirty"]


def test_a_link_that_reads_as_the_bare_file_name_is_the_regulation():
    # sok-fffs/1996/199618/ (2026-12-21); a promemoria's name is not enough
    def link(text, name):
        return BeautifulSoup('<a href="/contentassets/x/%s">%s</a>' % (name, text), "lxml").a
    assert agencies.fi_classify(link("FFFS9618.pdf", "fffs9618.pdf"), "fffs", "1996", "18") \
        == ("regulation", "1996", "18")
    assert agencies.fi_classify(link("Missivbrev", "fffs0420_missiv.pdf"), "fffs", "2004", "20") is None
