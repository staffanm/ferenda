"""Tests for the derived layer: the SQLite catalog and static HTML renderer."""

import hashlib
import json
import re
from datetime import date
from pathlib import Path

import pytest

from ferenda import build
from ferenda.site import browse
from ferenda.lib import (catalog, catalog_rows, compress, corpus, freshness,
                         inbound, layout, margins, page, render, stage, util)
from ferenda.lib.eu_structure import Anchors, subarticle_key
from ferenda.lib.pinpoint import pinpoint_label
from ferenda.avg import render as avg_render
from ferenda.dv import render as dv_render
from ferenda.eurlex import render as eurlex_render
from ferenda.forarbete import render as forarbete_render
from ferenda.foreskrift import render as foreskrift_render
from ferenda.sfs import render as sfs_render
from ferenda.sfs.register import resolve_omfattning
from ferenda.wiki import render as wiki_render


# the page renderers the driver hands `generate_site`: each source's own
# `render(art, site)`, read off the registry build filled when it was imported
RENDERERS = {name: src.render for name, src in build.SOURCES.items() if src.render}


# a minimal SFS-shaped artifact: one paragraph whose stycke cites another law,
# and a DV-shaped artifact: a case citing that paragraph (the inbound edge).
LAW = {
    "uri": "https://lagen.nu/1975:635",
    "metadata": {"properties": {"dcterms:title": "Räntelag (1975:635)"}},
    "structure": [
        {"type": "paragraf", "id": "P6", "ordinal": "6", "children": [
            {"type": "stycke", "id": "P6S1", "beteckning": "6 §", "text": [
                "Ränta beräknas enligt ",
                {"predicate": "dcterms:references", "text": "5 §",
                 "uri": "https://lagen.nu/1975:635#P5"}, "."]},
        ]},
    ],
}
CASE = {
    "uri": "https://lagen.nu/dom/NJA_1994_s_1",
    "court": "HDO", "court_namn": "Högsta domstolen",
    "referat": ["NJA 1994 s. 1"], "malnummer": ["T 1-94"],
    "metadata": {"sammanfattning": "Om dröjsmålsränta."},
    "structure": [
        {"type": "stycke", "text": [
            "Bolaget yrkade ränta enligt ",
            {"predicate": "dcterms:references", "text": "6 § räntelagen (1975:635)",
             "uri": "https://lagen.nu/1975:635#P6"}, "."]},
    ],
}


def build_catalog(tmp_path):
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    case = tmp_path / "case.json"
    case.write_text(json.dumps(CASE))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [case])
    return catalog.connect(db)


def test_generate_skips_vanished_artifact(tmp_path, capsys):
    # a catalog transiently ahead of the artifact tree (a source re-parsed, dropping
    # a document, but not yet re-related) must not abort a source's generate: the
    # vanished page is skipped with a warning rather than crashing the run
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    gone = tmp_path / "gone.json"
    gone.write_text(json.dumps({
        "uri": "https://lagen.nu/2099:1",
        "metadata": {"properties": {"dcterms:title": "Spöklag (2099:1)"}},
        "structure": []}))
    catalog.rebuild(db, "sfs", [law, gone])
    gone.unlink()                                 # its catalog row now dangles
    out = tmp_path / "generated"
    total, rendered = render.generate_site(db, out, RENDERERS, source="sfs",
                                           write_index=False)
    assert total == 2 and rendered == 1           # the vanished doc skipped, not fatal
    assert compress.exists(str(out / page.doc_relpath(LAW["uri"])))  # live doc rendered
    assert "vanished" in capsys.readouterr().err  # and the skip was warned


# --- catalog --------------------------------------------------------------

def test_collect_links_attributes_to_nearest_id():
    out = []
    catalog_rows.collect_links(LAW["structure"], None, None, out)
    # (anchor, page, run) -- a statute artifact carries no printed page
    assert out == [("P6S1", None,
                    {"predicate": "dcterms:references", "text": "5 §",
                     "uri": "https://lagen.nu/1975:635#P5"})]


def test_rebuild_counts(tmp_path):
    con = build_catalog(tmp_path)
    assert catalog.counts(con) == {"sfs": 1, "dv": 1}


def test_inbound_edge_crosses_sources(tmp_path):
    con = build_catalog(tmp_path)
    rows = catalog.inbound(con, "https://lagen.nu/1975:635#P6")
    # (from_uri, from_anchor, label, title, source) -- the case cites from its
    # body (no node id), so the pinpoint anchor is None
    assert rows == [("https://lagen.nu/dom/NJA_1994_s_1", None,
                     "NJA 1994 s. 1", "NJA 1994 s. 1", "dv")]


def test_relate_is_incremental(tmp_path):
    # a second relate over unchanged artifacts re-extracts nothing; a content
    # change re-extracts just that one; a vanished artifact is pruned.
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    case = tmp_path / "case.json"
    case.write_text(json.dumps(CASE))

    docs, _, changed, _ = catalog.rebuild(db, "sfs", [law, case])
    assert (docs, changed) == (2, 2)
    docs, _, changed, _ = catalog.rebuild(db, "sfs", [law, case])
    assert (docs, changed) == (2, 0)              # unchanged -> skipped

    law.write_text(json.dumps({**LAW, "metadata": {"properties":
                   {"dcterms:title": "Räntelag (1975:635), ändrad"}}}))
    _, _, changed, _ = catalog.rebuild(db, "sfs", [law, case])
    assert changed == 1                           # only the edited one

    docs, _, changed, _ = catalog.rebuild(db, "sfs", [case])   # law artifact gone
    con = catalog.connect(db)
    assert (docs, changed) == (1, 0)
    assert catalog.local(LAW["uri"]) not in {
        catalog.local(r[0]) for r in con.execute("SELECT uri FROM documents")}
    # the pruned document's outbound links went with it
    assert con.execute("SELECT COUNT(*) FROM links WHERE from_uri = ?",
                       (LAW["uri"],)).fetchone()[0] == 0


def test_scoped_dep_digests_match_batched(tmp_path):
    # page_dependency_digests_for (the `only`-scoped generate's per-uri lookup)
    # must produce byte-identical digests to the corpus-wide batched pass: the
    # digest enters the page signature stored in the manifest, so a divergence
    # would flip every scoped page's freshness. Covers all three shapes --
    # inbound-only (the law, cited by the case; its own P6S1->#P5
    # self-citation is excluded either way), outbound-only (the case), and
    # link-less (absent from both results, falling to EMPTY_DEP_DIGEST).
    con = build_catalog(tmp_path)
    batched = catalog.page_dependency_digests(con)
    uris = [LAW["uri"], CASE["uri"], "https://lagen.nu/9999:1"]
    scoped = catalog.page_dependency_digests_for(con, uris)
    assert set(batched) == {LAW["uri"], CASE["uri"]}
    assert scoped == batched


def test_dep_digest_moves_when_a_citer_repoints_within_the_same_document(tmp_path):
    """A citing document re-parsed so that it points at a *different provision*
    of the same law, from the same spot in its own text, must re-stale that law's
    page.

    This is what a lagrum-grammar fix does -- `6 §` read as `#P6` yesterday and
    `#P6a` today -- and it moves the citation from one paragraf's margin to
    another's, as well as changing the law's inbound file. The digest used to
    hash only (from_uri, from_anchor, label, title, source), all of which are
    unchanged here, so the page stayed "fresh" with the citation drawn in the
    wrong margin."""
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    case = tmp_path / "case.json"

    def cite(target):
        case.write_text(json.dumps({**CASE, "structure": [
            {"type": "stycke", "id": "domskal", "text": [
                "Bolaget yrkade ränta enligt ",
                {"predicate": "dcterms:references", "text": "6 § räntelagen",
                 "uri": target}, "."]}]}))
        catalog.rebuild(db, "sfs", [law])
        catalog.rebuild(db, "dv", [case])
        con = catalog.connect(db)
        digest = catalog.page_dependency_digests(con)[LAW["uri"]]
        assert catalog.page_dependency_digests_for(con, [LAW["uri"]]) == \
            {LAW["uri"]: digest}                 # the two passes stay in step
        con.close()
        return digest

    assert cite(LAW["uri"] + "#P6") != cite(LAW["uri"] + "#P6a")


def test_relate_survives_artifact_path_move(tmp_path):
    # a document's identity is its uri, not its on-disk path: when an artifact
    # moves to a new path (a storage-layout change) but keeps its uri, relate must
    # re-index it under the new path and NOT prune it as a "vanished" old path --
    # else the just-written row is deleted and the document silently disappears.
    db = str(tmp_path / "catalog.sqlite")
    old = tmp_path / "flat.json"
    old.write_text(json.dumps(LAW))
    docs, _, _, _ = catalog.rebuild(db, "sfs", [old])
    assert docs == 1

    new = tmp_path / "nested" / "law.json"       # same uri, different path
    new.parent.mkdir()
    new.write_text(json.dumps(LAW))
    old.unlink()
    docs, _, changed, _ = catalog.rebuild(db, "sfs", [new])
    assert (docs, changed) == (1, 1)             # survived the move, re-indexed once
    con = catalog.connect(db)
    # the stored path is data_root-relative (the catalog's own directory), so it
    # survives the move as the new relative path -- not the absolute one
    assert con.execute("SELECT path FROM documents WHERE uri = ?",
                       (LAW["uri"],)).fetchone()[0] == str(new.relative_to(tmp_path))


def test_catalog_paths_are_data_root_relative_and_portable(tmp_path):
    # the deploy guarantee: a catalog stores artifact paths relative to its own
    # directory (data_root), never absolute, so it can be rsync'd to a host with a
    # different data_root and still resolve every artifact. Build under one root,
    # then "relocate" the whole tree to another dir and confirm the render layer
    # (which resolves stored paths against catalog.data_root) opens the artifacts.
    src = tmp_path / "dev"
    src.mkdir()
    (src / "artifact").mkdir()
    law = src / "artifact" / "law.json"
    law.write_text(json.dumps(LAW))
    db = str(src / "catalog.sqlite")
    catalog.rebuild(db, "sfs", [law])

    con = catalog.connect(db)
    stored = con.execute("SELECT path FROM documents WHERE uri = ?",
                         (LAW["uri"],)).fetchone()[0]
    assert stored == "artifact/law.json"                 # relative, host-independent
    assert catalog.data_root(con) == src                 # derived from the db file

    # relocate the corpus to a different absolute path (simulating the deploy host)
    dst = tmp_path / "prod"
    (src).rename(dst)
    con = catalog.connect(str(dst / "catalog.sqlite"))
    # the render layer resolves the relative path against the new root and renders
    out = dst / "generated"
    total, rendered = render.generate_site(str(dst / "catalog.sqlite"), str(out),
                                           RENDERERS)
    assert rendered >= 1
    assert compress.exists(out / page.doc_relpath(LAW["uri"]))   # page stored precompressed


def test_generate_drops_a_colliding_page_and_carries_on(tmp_path, capsys):
    # page_relpath flattens every non-alphanumeric character to "_", so two
    # distinct begrepp uris ("Första-hjälpen-tavlor" / "Första_hjälpen-tavlor")
    # collide on one HTML file: last write wins, and under jobs>1 the twin jobs
    # race on the deterministic .tmp name. The first uri keeps the path and the
    # other is dropped -- a duplicate concept on the wiki is a data-quality
    # problem in one page, and must not cost a 300k-page generate.
    a = tmp_path / "a.json"
    a.write_text(json.dumps({"uri": "https://lagen.nu/begrepp/Första_hjälpen-tavlor",
                             "type": "begrepp", "title": "Första hjälpen-tavlor",
                             "body": []}))
    b = tmp_path / "b.json"
    b.write_text(json.dumps({"uri": "https://lagen.nu/begrepp/Första-hjälpen-tavlor",
                             "type": "begrepp", "title": "Första-hjälpen-tavlor",
                             "body": []}))
    db = str(tmp_path / "catalog.sqlite")
    catalog.rebuild(db, "begrepp", [a, b])
    out = tmp_path / "generated"

    total, rendered = render.generate_site(db, str(out), RENDERERS)

    assert total == 2 and rendered == 1        # both counted, one page written
    assert compress.exists(out / page.doc_relpath(
        "https://lagen.nu/begrepp/Första-hjälpen-tavlor"))
    warning = capsys.readouterr().err
    assert "output path collision" in warning
    assert "Första" in warning                 # names what to fold


def test_generate_writes_each_rendered_page_its_inbound_file(tmp_path):
    """The serving layer answers /document/inbound from these files, so generate
    has to leave one beside every page it writes. Here rather than in a pass of
    its own because the staleness signal is already computed: a page is rendered
    precisely when its citation relationships changed."""
    build_catalog(tmp_path).close()
    render.generate_site(str(tmp_path / "catalog.sqlite"),
                         str(tmp_path / "generated"), RENDERERS)

    rows = inbound.read(tmp_path, LAW["uri"])
    assert [r["uri"] for r in rows] == [CASE["uri"]]
    # the citation reached into the law, and the file is keyed on the law: the
    # whole point of `to_root`
    assert rows[0]["target"] == LAW["uri"] + "#P6"
    # the law's own "enligt 5 §" is its outbound navigation, not inbound context
    assert not any(r["uri"] == LAW["uri"] for r in rows)
    # nothing cites the case, so it gets no file at all
    assert not compress.exists(inbound.path(tmp_path, CASE["uri"]))


def test_generate_covers_citation_targets_the_corpus_does_not_hold(tmp_path):
    """756 105 citations -- 6.9% of the corpus' links -- land on one of 92 219
    uris with no `documents` row, headed by PUL (1998:204) with 68 736 of them.
    They get no page, so the per-render write never reaches them, and "who cites
    PUL" would go from an answer to silence. A full run covers them; a scoped one
    leaves them alone, like every other corpus-wide output."""
    citing = tmp_path / "citing.json"
    citing.write_text(json.dumps({
        "uri": "https://lagen.nu/2018:218",
        "metadata": {"properties": {"dcterms:title": "Dataskyddslag (2018:218)"}},
        "structure": [{"type": "paragraf", "id": "P1", "children": [
            {"type": "stycke", "id": "P1S1", "text": [
                "Ersätter ",
                {"predicate": "dcterms:references", "text": "9 § personuppgiftslagen",
                 "uri": "https://lagen.nu/1998:204#P9"}, "."]}]}]}))
    db = str(tmp_path / "catalog.sqlite")
    catalog.rebuild(db, "sfs", [citing])
    gone = "https://lagen.nu/1998:204"

    render.generate_site(db, str(tmp_path / "scoped"), RENDERERS,
                         source="sfs")
    assert inbound.read(tmp_path, gone) == []      # scoped: corpus-wide work skipped

    render.generate_site(db, str(tmp_path / "generated"), RENDERERS)
    rows = inbound.read(tmp_path, gone)
    assert [(r["uri"], r["target"]) for r in rows] == \
        [("https://lagen.nu/2018:218", gone + "#P9")]


def test_generate_reaps_inbound_files_the_corpus_no_longer_accounts_for(tmp_path):
    """A derived tree is only as trustworthy as its deletions. `inbound.write`
    removes a file whose citations are gone, but only for a document something
    still renders -- a document dropped from the corpus, or an uncatalogued
    target that stops being cited (which is what *fixing* the citation extraction
    does), is never visited again and would serve the previous build's answer
    forever."""
    build_catalog(tmp_path).close()
    db = str(tmp_path / "catalog.sqlite")
    render.generate_site(db, str(tmp_path / "generated"), RENDERERS)
    assert compress.exists(inbound.path(tmp_path, LAW["uri"]))

    orphan = "https://lagen.nu/1999:175"        # never in this catalog
    inbound.write(tmp_path, orphan, inbound.read(tmp_path, LAW["uri"]))
    assert compress.exists(inbound.path(tmp_path, orphan))

    render.generate_site(db, str(tmp_path / "generated"), RENDERERS)
    assert not compress.exists(inbound.path(tmp_path, orphan))
    assert compress.exists(inbound.path(tmp_path, LAW["uri"]))   # the real one stays


def test_generate_survives_a_citation_target_that_is_not_a_document_uri(
        tmp_path, capsys):
    """`set_genomforande` writes `to_uri = directive + "#" + article`, and 24
    recorded directive uris already carry an article fragment -- so 202 link rows
    have a `to_root` with a `#` in it, which a `to_root` by definition does not.
    The defect is upstream, and a full run over 92 000 targets must not die on it
    at hour three; it is skipped, and named so it can be fixed."""
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    db = str(tmp_path / "catalog.sqlite")
    catalog.rebuild(db, "sfs", [law])
    con = catalog.connect(db)
    con.execute("INSERT INTO links (from_uri, from_anchor, predicate, to_uri, "
                "to_root) VALUES (?,?,?,?,?)",
                (LAW["uri"], "P6S1", "rpubl:genomforDirektiv",
                 "https://lagen.nu/celex/31995L0046#8.4.a#2",
                 "https://lagen.nu/celex/31995L0046#8.4.a"))
    con.commit()
    con.close()

    render.generate_site(db, str(tmp_path / "generated"), RENDERERS)

    warning = capsys.readouterr().err
    assert "carry a fragment in their document uri" in warning
    assert "31995L0046#8.4.a" in warning         # names the row to fix


def test_relate_migrates_legacy_absolute_paths(tmp_path):
    # a catalog built before relative paths stored absolute ones; the next relate
    # rewrites them in place to data_root-relative (so an old catalog becomes
    # portable without a full --force rebuild)
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    catalog.rebuild(db, "sfs", [law])
    con = catalog.connect(db)
    con.execute("UPDATE documents SET path = ? WHERE uri = ?",
                (str(law), LAW["uri"]))                  # force a legacy absolute row
    con.commit()
    con.close()

    catalog.rebuild(db, "sfs", [law])                    # a plain incremental relate
    con = catalog.connect(db)
    assert con.execute("SELECT path FROM documents WHERE uri = ?",
                       (LAW["uri"],)).fetchone()[0] == "law.json"


def test_source_content_signature_tracks_catalog(tmp_path):
    # the index watermark: stable while the catalog is unchanged, moves when a
    # document's content changes (so a no-op index can be skipped wholesale)
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    catalog.rebuild(db, "sfs", [law])
    con = catalog.connect(db)
    sig = catalog.source_content_signature(con, "sfs")
    assert catalog.source_content_signature(con, "sfs") == sig      # stable

    law.write_text(json.dumps({**LAW, "metadata": {"properties":
                   {"dcterms:title": "Räntelag (1975:635), ändrad"}}}))
    catalog.rebuild(db, "sfs", [law])
    con = catalog.connect(db)
    assert catalog.source_content_signature(con, "sfs") != sig      # content moved


def test_catalog_signature_tracks_whole_catalog(tmp_path):
    # the generate gate: stable while the whole catalog is unchanged, moves when
    # any source gains/changes a document
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    catalog.rebuild(db, "sfs", [law])
    con = catalog.connect(db)
    sig = catalog.catalog_signature(con)
    assert catalog.catalog_signature(con) == sig
    case = tmp_path / "case.json"
    case.write_text(json.dumps(CASE))
    catalog.rebuild(db, "dv", [case])                # another source's doc appears
    con = catalog.connect(db)
    assert catalog.catalog_signature(con) != sig


def test_relate_skips_read_on_stat_match(tmp_path, monkeypatch):
    # §2.2: an artifact whose (size, mtime) are unchanged since the last relate is
    # not read at all -- the fast path decides "unchanged" from the stat alone.
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    catalog.rebuild(db, "sfs", [law])

    reads = []
    orig = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes",
                        lambda self: reads.append(self) or orig(self))
    _, _, changed, _ = catalog.rebuild(db, "sfs", [law])
    assert changed == 0 and reads == []              # decided by stat, never read


def test_relate_identical_rewrite_reads_once_then_stats(tmp_path):
    # §2.2: rewriting an artifact with byte-identical content bumps its mtime, so
    # the stat differs and it is read once; the content hash still matches, so it
    # is not re-extracted, and the refreshed stat lets the *next* relate skip it.
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    catalog.rebuild(db, "sfs", [law])

    st_before = law.stat().st_mtime_ns
    while law.stat().st_mtime_ns == st_before:       # force a distinct mtime
        law.write_text(json.dumps(LAW))
    _, _, changed, _ = catalog.rebuild(db, "sfs", [law])
    assert changed == 0                              # bytes unchanged -> not re-extracted

    reads = []
    orig = Path.read_bytes
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "read_bytes",
                   lambda self: reads.append(self) or orig(self))
        _, _, changed, _ = catalog.rebuild(db, "sfs", [law])
    assert changed == 0 and reads == []              # stat refreshed -> fast path again


def test_force_relate_reextracts_all(tmp_path):
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    catalog.rebuild(db, "sfs", [law])
    _, _, changed, _ = catalog.rebuild(db, "sfs", [law], force=True)
    assert changed == 1


def test_human_fragment():
    assert page.human_fragment("K2P16S5") == "2 kap. 16 § 5 st"
    assert page.human_fragment("K8P7S1N1") == "8 kap. 7 § 1 st 1 p"
    assert page.human_fragment("P6") == "6 §"
    assert page.human_fragment("sid39") == "s. 39"
    assert page.human_fragment("") == ""


def test_describe_citer_pinpoints_statutes():
    # statute: full name + pinpoint; case: just the referat (no pinpoint)
    assert page.describe_citer("u", "K2P16S5", "SFS 2010:800",
                                 "Skollag (2010:800)", "sfs") \
        == "Skollag (2010:800) 2 kap. 16 § 5 st"
    assert page.describe_citer("u", None, "NJA 1994 s. 1",
                                 "NJA 1994 s. 1", "dv") == "NJA 1994 s. 1"


def test_inbound_excludes_self_citation(tmp_path):
    # the law's §6 stycke cites its own §5 -> that internal cross-ref must NOT
    # appear as inbound on §5 (it's the law's own outbound link, not external)
    con = build_catalog(tmp_path)
    rows = catalog.inbound(con, "https://lagen.nu/1975:635#P5")
    assert rows == []
    # the collapsed query the "Hänvisat till av" panel reads likewise excludes it
    assert catalog.inbound_collapsed(con, ["https://lagen.nu/1975:635#P5"]) == []


def test_rebuild_is_idempotent(tmp_path):
    con = build_catalog(tmp_path)
    # re-relating the same source must not duplicate rows or edges
    catalog.rebuild(str(tmp_path / "catalog.sqlite"), "dv",
                    [tmp_path / "case.json"])
    con2 = catalog.connect(str(tmp_path / "catalog.sqlite"))
    assert catalog.counts(con2) == {"sfs": 1, "dv": 1}
    assert con2.execute("SELECT COUNT(*) FROM links").fetchone()[0] == 2


# --- renderer -------------------------------------------------------------

def test_href_and_relpath():
    # a statute is a top-level page at lagen.nu's bare /<sfsid> address (colon kept)
    assert page.doc_relpath("https://lagen.nu/1975:635") == "1975:635.html"
    assert page.href("https://lagen.nu/1975:635#P6") == "/1975:635#P6"
    assert page.doc_relpath("https://lagen.nu/dom/NJA_1994_s_1") \
        == "dom/dom_NJA_1994_s_1.html"
    # external (non-lagen.nu) uris are left absolute
    assert page.href("http://example.org/x") == "http://example.org/x"


def test_render_runs_outbound_link(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = page.render_runs(
        ["se ", {"uri": "https://lagen.nu/1975:635#P5", "text": "5 §"}, "."], site)
    assert html == 'se <a href="/1975:635#P5">5 §</a>.'


def test_celex_renders_as_external_eurlex_link(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = page.render_runs(
        ["enligt ", {"uri": "https://lagen.nu/celex/31995L0046",
                     "text": "direktiv 95/46/EG"}], site)
    assert 'class="ext"' in html
    assert ("href=\"https://eur-lex.europa.eu/legal-content/SV/TXT/"
            "?uri=CELEX:31995L0046\"") in html
    assert "noref" not in html  # external, not a dead internal link


def test_render_runs_emphasises_styled_runs(tmp_path):
    """A styled text run renders as the tag its flag names, and a styled link
    keeps the emphasis *outside* the anchor so the link is one element."""
    site = page.Site.from_catalog(build_catalog(tmp_path))
    assert page.render_runs(
        ["se ", {"text": "bilaga 1", "style": "i"}, "."], site) \
        == "se <em>bilaga 1</em>."
    assert page.render_runs([{"text": "Obs", "style": "b"}], site) \
        == "<strong>Obs</strong>"
    # innermost last: "bi" is bold outside, italic in
    assert page.render_runs([{"text": "x", "style": "bi"}], site) \
        == "<strong><em>x</em></strong>"
    assert page.render_runs(
        [{"uri": "https://lagen.nu/1975:635#P5", "text": "5 §", "style": "i"}],
        site) == '<em><a href="/1975:635#P5">5 §</a></em>'


def test_a_footnote_marker_is_still_a_footnote_not_a_styled_run(tmp_path):
    """The styled-run branch tests `"uri" not in run` and sits above the
    footnote branch, so it must not swallow a marker: a footnote run carries a
    uri (`#fn-N`) and renders as the superscript backlink pair."""
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = page.render_runs(
        [{"uri": "#fn-3", "text": "3", "kind": "footnote"}], site)
    assert html == ('<sup class="fnref" id="fnref-3">'
                    '<a href="#fn-3">3</a></sup>')


def test_render_runs_gates_absent_target(tmp_path):
    # a citation to a document not in the catalog renders as text, not a 404 link
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = page.render_runs(
        ["se ", {"uri": "https://lagen.nu/prop/1975:1#P5", "text": "prop. 1975:1"}], site)
    assert "<a " not in html
    assert '<span class="noref"' in html and "prop. 1975:1" in html


def _island(html):
    """Parse the rail's JSON island ({anchor id -> panel HTML}) out of a page."""
    m = re.search(r'id="lagen-context">(.*?)</script>', html, re.S)
    return json.loads(m.group(1)) if m else {}


def test_law_page_has_inbound_annotation(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = sfs_render.render(LAW, site)
    # the citing case is in §6's context-rail panel, linking back to the case
    panel = _island(html)["P6"]
    assert 'data-sec="dv" data-label="Rättsfall"' in panel
    assert 'href="/dom/NJA_1994_s_1"' in panel
    assert "NJA 1994 s. 1" in panel


def test_paragraf_rail_shows_amendment_history(tmp_path):
    # S1: the SFSR register's per-provision change records surface in the
    # provision's own rail panel -- "Ändrad: SFS … (Prop. …)", the SFS number
    # linking its post in the bottom-of-page register -- while other
    # provisions' changes and non-proposition förarbeten stay out
    site = page.Site.from_catalog(build_catalog(tmp_path))
    art = json.loads(json.dumps(LAW))
    art["amendments"] = [
        {"properties": {"dcterms:identifier": "SFS 1975:635"}},
        {"properties": {"dcterms:identifier": "SFS 2013:55",
                        "rpubl:andrar": "ändr. 6 §",
                        "rpubl:ersatter": ["https://lagen.nu/1975:635#P6"]},
         "forarbeten": ["Bet. 2012/13:CU6", "Prop. 2012/13:36"]},
        {"properties": {"dcterms:identifier": "SFS 2018:1",
                        "rpubl:inforsI": ["https://lagen.nu/1975:635#P4A"]}},
    ]
    panel = _island(sfs_render.render(art, site))["P6"]
    assert 'data-sec="andringar" data-label="Ändringar"' in panel
    assert 'Ändrad: <a href="#L2013:55">SFS 2013:55</a>' in panel
    assert "Prop. 2012/13:36" in panel
    assert "Bet. 2012/13:CU6" not in panel      # the register shows those; the
    assert "SFS 2018:1" not in panel            # rail line names props alone


def test_sfs_header_and_meta_placement(tmp_path):
    # C2: the eyebrow is the bare SFS id, the h1 the friendly short name; the full
    # official title moves out of the h1 into dl.meta "Titel". C1: dl.meta sits under
    # the h1 in the frontmatter (not the rail), Utfärdad is dropped and the source
    # "Källa" link is its last row.
    site = page.Site.from_catalog(build_catalog(tmp_path))
    art = json.loads(json.dumps(LAW))
    art["source_url"] = "https://beta.rkrattsbaser.gov.se/sfs/item?bet=1975:635"
    art["metadata"]["properties"]["dcterms:identifier"] = \
        "SFS 1975:635 i lydelse enligt SFS 2013:55"
    html = sfs_render.render(art, site)
    start = html.index('<header class="frontmatter" id="top">')  # not the masthead
    frontmatter = html[start:html.index("</header>", start)]
    assert '<div class="eyebrow">SFS 1975:635</div>' in frontmatter
    assert "<h1>Räntelagen</h1>" in frontmatter            # namedlaws short name
    # the dl.meta is under the h1; the full official title is its "Titel" row
    assert '<dl class="meta">' in frontmatter
    assert "<dt>Titel</dt><dd>Räntelag (1975:635)</dd>" in frontmatter
    # the cutoff row also carries the compare affordance (S1)
    assert "<dt>Ändring införd t.o.m.</dt><dd>SFS 2013:55" in frontmatter
    assert "Utfärdad" not in frontmatter                   # dropped for SFS (C1)
    # Källa is the source link, and it is the last dl row
    assert frontmatter.rstrip().endswith("</dl>")
    assert frontmatter.index("<dt>Källa</dt>") > frontmatter.index("<dt>Titel")


def test_render_document_injects_edit_meta(tmp_path):
    # render_document (the dispatcher) grafts the inline-editor <meta> + editor.js
    # onto every page: a statute is commentary-editable (kind=kommentar, ref=the
    # SFS number), a case is not (dv hosts no editable content).
    site = page.Site.from_catalog(build_catalog(tmp_path))
    law = render.render_document(LAW, "sfs", site, RENDERERS)
    assert '<meta name="lagen-doc" data-kind="kommentar" data-ref="1975:635"' in law
    # a statute is patchable, so its identity rides on the meta for the
    # "patch source" button beside the commentary one
    assert 'data-source="sfs" data-basefile="1975:635"' in law
    # editor.js rides in the single concatenated bundle now, so the page links
    # /script.js (not a per-file /editor.js tag)
    assert law.count("</head>") == 1 and '/script.js' in law
    case = render.render_document(CASE, "dv", site, RENDERERS)
    assert 'name="lagen-doc"' not in case      # court decisions are read-only
    assert '/script.js' in case                # but the bundle still loads (editor inert)


def test_expired_statute_is_marked(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    repealed = {
        "uri": "https://lagen.nu/1975:1385",
        "metadata": {"properties": {
            "dcterms:title": "Aktiebolagslag (1975:1385)",
            "rpubl:upphavandedatum": "2006-01-01",
            "rinfoex:upphavdAv": "https://lagen.nu/2005:552"}},
        "structure": [],
    }
    html = sfs_render.render(repealed, site)
    assert 'class="gr-root expired"' in html       # drives the subdue + watermark
    assert "Upphävd författning" in html
    assert 'href="/2005:552"' in html              # link to the repealing act
    assert "<dt>Upphävd</dt><dd>2006-01-01</dd>" in html   # dl.meta under the h1 (C1)
    # a *future* repeal date is still in force -> not marked
    upcoming = json.loads(json.dumps(repealed))
    upcoming["metadata"]["properties"]["rpubl:upphavandedatum"] = "2099-01-01"
    out = sfs_render.render(upcoming, site)
    assert 'class="gr-root expired"' not in out and "expired-banner" not in out


def test_dv_ursprunglig_dom_link(tmp_path):
    # R2 part C: a referat that absorbed the court's pre-referat verdict links its
    # PDF as "Ursprunglig dom" (served by /api/v1/dv-verdict); absent otherwise
    site = page.Site.from_catalog(build_catalog(tmp_path))
    case = json.loads(json.dumps(CASE))
    case["ursprunglig_dom"] = [{
        "malnummer": ["B 920-25"], "avgorandedatum": "2025-11-04",
        "url": "/api/v1/dv-verdict?court=HDO&id=abc&file=B%20920-25.pdf"}]
    html = dv_render.render(case, site)
    assert "Ursprunglig dom" in html
    assert ('href="/api/v1/dv-verdict?court=HDO&amp;id=abc&amp;file=B%20920-25.pdf"'
            in html)
    assert "B 920-25 (2025-11-04)" in html
    assert "Ursprunglig dom" not in dv_render.render(CASE, site)


def test_case_page_links_into_law(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = dv_render.render(CASE, site)
    assert 'href="/1975:635#P6"' in html
    assert "Om dröjsmålsränta." in html  # sammanfattning rendered


def test_case_page_renders_curated_groups(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    case = json.loads(json.dumps(CASE))
    case["metadata"].update({
        "lagrum": [{"text": "6 § räntelagen (1975:635)", "sfsnummer": "1975:635",
                    "runs": [{"predicate": "rpubl:lagrum",
                              "uri": "https://lagen.nu/1975:635#P6",
                              "text": "6 § räntelagen (1975:635)"}]}],
        "related": [{"text": "SvJT 1955 rf s. 76",
                     "runs": ["SvJT 1955 rf s. 76"]}],
        "litteratur": [{"text": "Ekelöf, Rättegång IV",
                        "runs": ["Ekelöf, Rättegång IV"]}],
    })
    html = dv_render.render(case, site)
    # a resolved curated lagrum links; unresolved entries stay visible as text
    assert '<section class="curated lagrum"><h2>Lagrum</h2>' in html
    assert html.count('href="/1975:635#P6"') == 2   # body + curated lagrum
    assert "SvJT 1955 rf s. 76" in html and "Rättsfall</h2>" in html
    assert "Ekelöf, Rättegång IV" in html and "Litteratur</h2>" in html
    # no förarbeten entries -> no empty section
    assert "Förarbeten</h2>" not in html


# --- föreskrift: consolidation publishing ----------------------------------

FORESKRIFT = {
    "uri": "https://lagen.nu/fffs/2013:10", "type": "foreskrift",
    "identifier": "FFFS 2013:10", "fs": "fffs",
    "metadata": {"title": "Föreskrifter om försäkring", "publisher": "FI",
                 "bemyndigande": [], "genomfor": []},
    "structure": [
        {"type": "paragraf", "id": "P1", "text": [
            "Ursprunglig hänvisning till ",
            {"predicate": "dcterms:references", "text": "gamla lagen",
             "uri": "https://lagen.nu/1975:635#P5"}, "."]}],
    "consolidations": [
        {"of": "https://lagen.nu/fffs/2013:10",
         "konsolideradTom": "https://lagen.nu/fffs/2016:13", "url": None,
         "structure": [
             {"type": "paragraf", "id": "P1", "text": [
                 "Konsoliderad hänvisning till ",
                 {"predicate": "dcterms:references", "text": "6 § räntelagen",
                  "uri": "https://lagen.nu/1975:635#P6"}, "."]}]}],
    "amendments": [
        {"identifier": "FFFS 2016:13", "uri": "https://lagen.nu/fffs/2016:13",
         "url": "https://fi.se/fffs-2016-13.pdf", "beslutsdatum": None}],
}


def test_foreskrift_links_come_from_presented_consolidation():
    # the page shows the consolidation, so the graph must carry exactly its
    # citations -- not the superseded base text's, and never both (same §§
    # would double every edge)
    out = catalog_rows.artifact_links(FORESKRIFT)
    assert [run["uri"] for _, _, run in out] == ["https://lagen.nu/1975:635#P6"]


def test_foreskrift_page_presents_consolidation(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = foreskrift_render.render(FORESKRIFT, site)
    assert "Konsoliderad version" in html               # labelled, not silent
    assert "inofficiell sammanställning" in html
    assert "FFFS 2016:13" in html                       # the cutoff amendment
    assert 'href="/fffs/2013:10/grund"' in html         # way to the base text
    assert "Konsoliderad hänvisning" in html            # consolidation body...
    assert "Ursprunglig hänvisning" not in html         # ...replaces the base
    # the ändringsförfattningar register, with the agency's own document link
    assert "Ändringsförfattningar</h2>" in html
    assert 'href="https://fi.se/fffs-2016-13.pdf"' in html


def test_foreskrift_grund_page_shows_base_text(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    grund = dict(json.loads(json.dumps(FORESKRIFT)),
                 uri=FORESKRIFT["uri"] + "/grund", version="grund",
                 consolidations=[])
    html = foreskrift_render.render(grund, site)
    assert "Ursprunglig lydelse" in html
    assert 'href="/fffs/2013:10"' in html               # way back
    assert "Ursprunglig hänvisning" in html             # the as-enacted body
    assert "Konsoliderad hänvisning" not in html
    assert "inaktuell" in html                          # subdued treatment


def test_foreskrift_page_links_unparsed_consolidation(tmp_path):
    # a konsoliderad PDF that yielded no text (image-only scan, cover sheet)
    # must not vanish: the base text renders, with the agency's PDF linked
    site = page.Site.from_catalog(build_catalog(tmp_path))
    art = json.loads(json.dumps(FORESKRIFT))
    art["consolidations"] = [{"of": art["uri"], "konsolideradTom": None,
                              "url": "https://fi.se/konsoliderad.pdf",
                              "structure": []}]
    html = foreskrift_render.render(art, site)
    assert "Ursprunglig hänvisning" in html             # base text presented
    assert "inte kunnat läsas in" in html
    assert 'href="https://fi.se/konsoliderad.pdf"' in html
    assert 'href="/fffs/2013:10/grund"' not in html     # no separate grund page


# --- föreskrift: typed relation edges (finding 05) ---------------------------

ANDRINGSFS = {
    "uri": "https://lagen.nu/aafs/2006:11", "type": "foreskrift",
    "identifier": "ÅFS 2006:11", "fs": "aafs",
    "metadata": {"title": "Föreskrifter om ändring i föreskrifterna "
                          "(ÅFS 1999:1) om expediering",
                 "andrar": ["https://lagen.nu/aafs/2005:5"],
                 "upphaver": [["https://lagen.nu/aafs/1999:1", "2006-07-01"]],
                 "genomfor": ["https://lagen.nu/celex/32011L0061"],
                 "genomfor_akt": ["https://lagen.nu/celex/32001R2580"],
                 "andradAv": ["https://lagen.nu/aafs/2007:2"]},
    "structure": [],
}

UPPHAVDFS = {
    "uri": "https://lagen.nu/aafs/1999:1", "type": "foreskrift",
    "identifier": "ÅFS 1999:1", "fs": "aafs",
    "metadata": {"title": "Föreskrifter om expediering"},
    "structure": [],
}


def _foreskrift_catalog(tmp_path):
    db = str(tmp_path / "catalog.sqlite")
    paths = []
    for art in (ANDRINGSFS, UPPHAVDFS):
        p = tmp_path / (art["uri"].rsplit("/", 2)[-2] + "-"
                        + art["uri"].rsplit("/", 1)[-1].replace(":", "-")
                        + ".json")
        p.write_text(json.dumps(art))
        paths.append(p)
    catalog.rebuild(db, "foreskrift", paths)
    return catalog.connect(db)


def test_relation_links_publishes_typed_predicates():
    # every metadata relation list becomes a stable typed edge, labelled with
    # the document's own id for the target's mirror display
    out = catalog.relation_links(ANDRINGSFS)
    assert out == [
        (None, {"uri": "https://lagen.nu/aafs/2005:5",
                "predicate": "rpubl:andrar", "text": "ÅFS 2006:11"}),
        (None, {"uri": "https://lagen.nu/aafs/1999:1",
                "predicate": "rpubl:upphaver", "text": "ÅFS 2006:11"}),
        (None, {"uri": "https://lagen.nu/celex/32011L0061",
                "predicate": "rpubl:genomforDirektiv", "text": "ÅFS 2006:11"}),
        # the EU's own implementing relation, deliberately not
        # genomforDirektiv: a genomförandeförordning carries out a regulation
        (None, {"uri": "https://lagen.nu/celex/32001R2580",
                "predicate": "rinfoex:genomforRattsakt", "text": "ÅFS 2006:11"}),
        (None, {"uri": "https://lagen.nu/aafs/2007:2",
                "predicate": "rinfoex:andradAv", "text": "ÅFS 2006:11"})]
    # sources without these metadata keys contribute nothing (SFS keeps its
    # register-prose form; the field-driven contract stays opt-in)
    assert catalog.relation_links(LAW) == []


def test_foreskrift_relation_edges_and_inbound_mirrors(tmp_path):
    con = _foreskrift_catalog(tmp_path)
    # outbound: every typed predicate lands in the links table
    preds = {row[0] for row in con.execute(
        "SELECT predicate FROM links WHERE from_uri = ?",
        (ANDRINGSFS["uri"],))}
    assert preds == {"rpubl:andrar", "rpubl:upphaver",
                     "rpubl:genomforDirektiv", "rinfoex:genomforRattsakt",
                     "rinfoex:andradAv"}
    # inbound mirror: the replaced regulation knows its replacer
    assert catalog.upphaver_inbound(con, UPPHAVDFS["uri"]) == [
        ("https://lagen.nu/aafs/2006:11", "ÅFS 2006:11",
         "Föreskrifter om ändring i föreskrifterna (ÅFS 1999:1) om expediering")]
    # typed relations stay out of the generic citation panel (they have their
    # own displays); genomforDirektiv is generic-visible on the directive page
    assert catalog.inbound(con, UPPHAVDFS["uri"]) == []
    assert con.execute(
        "SELECT from_uri FROM links WHERE to_uri = ? "
        "AND predicate = 'rpubl:genomforDirektiv'",
        ("https://lagen.nu/celex/32011L0061",)).fetchone() == (
        ANDRINGSFS["uri"],)


def test_stamp_repeal_dates_puts_the_clauses_day_on_the_repealed(tmp_path):
    # a föreskrift carries no status of its own; the repealing document's
    # clause is the evidence, and the day it names is what the listings read
    con = _foreskrift_catalog(tmp_path)
    assert catalog.stamp_repeal_dates(con) == 1
    assert con.execute("SELECT expired FROM documents WHERE uri = ?",
                       (UPPHAVDFS["uri"],)).fetchone()[0] == "2006-07-01"
    # and a repeal that has not taken effect yet does not subdue its target
    assert catalog.upphaver_targets(con, on="2006-06-30") == set()
    assert catalog.upphaver_targets(con, on="2006-07-01") == {UPPHAVDFS["uri"]}


def test_stamp_repeal_dates_falls_back_to_the_repealers_own_ikrafttradande(tmp_path):
    # 53 of 164 repeal clauses name no day. The repeal takes effect with the
    # document that states it -- never on the day it was decided, which would
    # expire a regulation while its rules were still in force.
    art = json.loads(json.dumps(ANDRINGSFS))
    art["metadata"]["upphaver"] = [["https://lagen.nu/aafs/1999:1", None]]
    art["metadata"]["ikrafttradandedatum"] = "2007-01-01"
    db = str(tmp_path / "catalog.sqlite")
    paths = []
    for doc in (art, UPPHAVDFS):
        f = tmp_path / (doc["uri"].rsplit("/", 1)[-1].replace(":", "-") + ".json")
        f.write_text(json.dumps(doc))
        paths.append(f)
    catalog.rebuild(db, "foreskrift", paths)
    con = catalog.connect(db)
    catalog.stamp_repeal_dates(con)
    assert con.execute("SELECT expired FROM documents WHERE uri = ?",
                       (UPPHAVDFS["uri"],)).fetchone()[0] == "2007-01-01"


def test_foreskrift_page_renders_relation_groups(tmp_path):
    con = _foreskrift_catalog(tmp_path)
    site = page.Site.from_catalog(con)
    html = foreskrift_render.render(ANDRINGSFS, site)
    assert "Ändrar</h2>" in html
    assert "Upphäver</h2>" in html
    # the catalogued target links; the uncatalogued one stays a plain span
    assert 'href="/aafs/1999:1"' in html
    assert '<span class="noref">' in html               # aafs/2005:5 unhosted
    # the replaced regulation's page names its replacer from the typed edge
    out = foreskrift_render.render(UPPHAVDFS, site)
    assert "Upphävs eller ersätts av</h2>" in out
    assert 'href="/aafs/2006:11"' in out and "ÅFS 2006:11" in out
    # ... and flags the status at the top: a repealed föreskrift must never
    # read as in force, even though its own artifact carries no repeal field
    assert '<div class="expired-banner"><strong>Upphävd eller ersatt</strong>' in out
    assert "Upphävd eller ersatt" not in html          # the replacer itself: no banner
    # the replacer's metadata names its repeal target with a link (not only the
    # refs section further down) -- in the dl.meta under the h1 (C1)
    assert '<dt>Upphäver</dt><dd><a href="/aafs/1999:1">' in html


def test_browse_item_basic_template():
    # I2: the basic listing entry is a <dt> with the bold linked short_id + a <dd>
    # with the short name
    html = browse._browse_item({"url": "/prop/2019/20:1", "display": "x",
                                "short_id": "Prop. 2019/20:1",
                                "short_title": "Budgetpropositionen för 2020"})
    assert html == ('<dt><a href="/prop/2019/20:1"><strong>Prop. 2019/20:1</strong>'
                    '</a></dt><dd>Budgetpropositionen för 2020</dd>')


def test_dv_listing_groups_sorts_and_formats():
    # I2/R2: Domar/Referat/Notiser headed (all three present); Domar by date desc;
    # a named case reads "namn: sammanfattning", an unnamed one just the description
    docs = [
        {"url": "/dom/nja/2019s1021", "short_id": "NJA 2019 s. 1021",
         "short_title": "Fotbollsmatchen", "description": "Om ansvar.", "variant": "referat"},
        {"url": "/dom/nja/2022/not/8", "short_id": "NJA 2022 not 8",
         "short_title": None, "description": "J.A. mot HSB.", "variant": "notis"},
        {"url": "/dom/hd/a/2026-07-14", "short_id": "HD mål Ö 1-25",
         "short_title": None, "description": None, "variant": "dom", "date": "2026-07-14"},
        {"url": "/dom/hd/b/2026-01-01", "short_id": "HD mål B 2-25",
         "short_title": None, "description": None, "variant": "dom", "date": "2026-01-01"},
    ]
    html = browse._dv_listing(docs)
    assert re.findall(r'listing-head">([^<]+)<', html) == ["Domar", "Referat", "Notiser"]
    assert html.index("Ö 1-25") < html.index("B 2-25")        # domar newest first
    assert "<dd>Fotbollsmatchen: Om ansvar.</dd>" in html      # named -> namn: desc
    assert "<dd>J.A. mot HSB.</dd>" in html                    # unnamed -> just desc
    # a single-variant bucket shows no headers
    solo = browse._dv_listing([docs[0]])
    assert "listing-head" not in solo and solo.startswith('<dl class="browse-list def">')


def test_repealed_foreskrift_is_subdued_in_the_browse_listing(tmp_path):
    from ferenda.lib import facets
    con = _foreskrift_catalog(tmp_path)
    view = facets.browse_view(con, "foreskrift")

    def docs(nodes):
        for n in nodes:
            if n.get("children"):
                yield from docs(n["children"])
            else:
                yield from n.get("documents", [])

    by_uri = {d["uri"]: d for d in docs(view["buckets"])}
    # the repealed regulation stays listed (point-in-time law needs it
    # findable) but dims; its replacer reads normally
    assert by_uri[UPPHAVDFS["uri"]].get("subdued") is True
    assert '<dt class="subdued">' in browse._browse_item(by_uri[UPPHAVDFS["uri"]])
    assert by_uri[ANDRINGSFS["uri"]].get("subdued") is None
    assert 'class="subdued"' not in browse._browse_item(by_uri[ANDRINGSFS["uri"]])


BASFS = {
    "uri": "https://lagen.nu/aafs/2005:5", "type": "foreskrift",
    "identifier": "ÅFS 2005:5", "fs": "aafs",
    "metadata": {"title": "Föreskrifter om åklagarkamrarnas lokalisering"},
    "structure": [],
}

DIFSFS = {
    "uri": "https://lagen.nu/difs/1998:2", "type": "foreskrift",
    "identifier": "DIFS 1998:2", "fs": "difs",
    "metadata": {"title": "Föreskrifter om personregister"},
    "structure": [],
}


def _fs_browse_catalog(tmp_path):
    db = str(tmp_path / "catalog.sqlite")
    paths = []
    for art in (BASFS, ANDRINGSFS, UPPHAVDFS, DIFSFS):
        p = tmp_path / (art["uri"].rsplit("/", 2)[-2] + "-"
                        + art["uri"].rsplit("/", 1)[-1].replace(":", "-")
                        + ".json")
        p.write_text(json.dumps(art))
        paths.append(p)
    catalog.rebuild(db, "foreskrift", paths)
    return catalog.connect(db)


def test_foreskrift_browse_nests_amendments_under_base(tmp_path):
    # F5: an ändringsförfattning lists under its base regulation, on the
    # base's year -- its own year bucket disappears
    from ferenda.lib import facets
    view = facets.browse_view(_fs_browse_catalog(tmp_path), "foreskrift")
    serie = next(b for b in view["buckets"] if b["key"] == "AAFS")
    assert serie["label"] == "ÅFS"                       # F1: designation, not key
    years = {y["key"]: y for y in serie["children"]}
    assert "2006" not in years                           # folded into the base's year
    base = next(d for d in years["2005"]["documents"]
                if d["uri"] == BASFS["uri"])
    assert [a["uri"] for a in base["amendments"]] == [ANDRINGSFS["uri"]]


def test_foreskrift_amendment_chain_folds_to_the_top_level_base(tmp_path):
    # an amendment amending another amendment ("… om ändring i … (ÅFS
    # 2006:11)") follows the chain to the regulation that stays listed --
    # nothing nests under a row that itself folded away, and no document
    # silently vanishes from the browse
    from ferenda.lib import facets
    chain = {"uri": "https://lagen.nu/aafs/2007:1", "type": "foreskrift",
             "identifier": "ÅFS 2007:1", "fs": "aafs",
             "metadata": {"title": "Föreskrifter om ändring i föreskrifterna "
                                   "(ÅFS 2006:11) om expediering",
                          "andrar": ["https://lagen.nu/aafs/2006:11"]},
             "structure": []}
    db = str(tmp_path / "catalog.sqlite")
    paths = []
    for art in (BASFS, ANDRINGSFS, chain):
        p = tmp_path / (art["uri"].rsplit("/", 1)[-1].replace(":", "-") + ".json")
        p.write_text(json.dumps(art))
        paths.append(p)
    catalog.rebuild(db, "foreskrift", paths)
    view = facets.browse_view(catalog.connect(db), "foreskrift")
    serie = next(b for b in view["buckets"] if b["key"] == "AAFS")
    years = {y["key"]: y for y in serie["children"]}
    assert set(years) == {"2005"}            # both amendment years folded away
    base = next(d for d in years["2005"]["documents"]
                if d["uri"] == BASFS["uri"])
    assert {a["uri"] for a in base["amendments"]} == \
        {ANDRINGSFS["uri"], chain["uri"]}


def test_foreskrift_succeeded_series_folds_into_successor(tmp_path):
    # F8: DIFS documents list under IMYFS, and the IMYFS page says so
    from ferenda.lib import facets
    view = facets.browse_view(_fs_browse_catalog(tmp_path), "foreskrift")
    keys = [b["key"] for b in view["buckets"]]
    assert "DIFS" not in keys and "IMYFS" in keys
    imyfs = next(b for b in view["buckets"] if b["key"] == "IMYFS")
    assert any(d["uri"] == DIFSFS["uri"]
               for y in imyfs["children"] for d in y["documents"])
    # I before Å in the primary axis (F1: Swedish order, ÅFS after Z)
    assert keys.index("IMYFS") < keys.index("AAFS")
    note = browse._fs_series_note(imyfs)
    assert "Datainspektionens författningssamling (DIFS)" in note
    # the registry knows RÅFS preceded ÅFS, but no RÅFS document is in the
    # bucket -- the page must not claim to list any
    aafs = next(b for b in view["buckets"] if b["key"] == "AAFS")
    assert browse._fs_series_note(aafs) == ""


def test_foreskrift_small_series_gets_one_index_page(tmp_path):
    # F2 + F3: a samling under the year-split threshold lists on one page,
    # headed by its official name (once -- the frontmatter h1 stands down)
    con = _fs_browse_catalog(tmp_path)
    out = tmp_path / "site"
    render.render_aggregates(con, out)
    browse.generate_all(str(tmp_path / "catalog.sqlite"), out, con)
    html = compress.read_text(out / "foreskrift" / "aafs" / "index.html")
    assert "Åklagarmyndighetens författningssamling (ÅFS)" in html
    assert len(re.findall(r"<h1>", html)) == 1
    assert 'href="/aafs/2005:5"' in html                 # both years, one page
    assert 'href="/aafs/1999:1"' in html
    assert not compress.exists(out / "foreskrift" / "aafs" / "2005" / "index.html")
    # the amendment reads inside its base's row, not as its own entry
    assert re.search(r'fs-andringar">Ändringar: <a href="/aafs/2006:11"', html)


def test_myndigheter_landing_links_both_collections(tmp_path):
    # T1: /myndigheter/ introduces föreskrifter and avgöranden side by side,
    # and the masthead's Myndigheter entry points at it
    con = _fs_browse_catalog(tmp_path)
    out = tmp_path / "site"
    render.render_aggregates(con, out)
    browse.generate_all(str(tmp_path / "catalog.sqlite"), out, con)
    html = compress.read_text(out / "myndigheter" / "index.html")
    assert "<h2>Föreskrifter</h2>" in html
    assert '<a href="/foreskrift/">' in html
    assert "<h2>Myndighetsavgöranden</h2>" in html
    assert '<a href="/avg/">' in html
    assert re.search(r'<a href="/myndigheter/"[^>]*>Myndigheter</a>', html)


def test_foreskrift_large_series_partitions_by_year_with_top_axis(tmp_path):
    # F4: at/over the threshold the years split into pages, selected from a
    # banner above the list (like the folkrätt Dokumenttyp axis), not the left nav
    arts = [{"uri": "https://lagen.nu/tsfs/%d:%d" % (y, i),
             "type": "foreskrift", "identifier": "TSFS %d:%d" % (y, i),
             "fs": "tsfs", "metadata": {"title": "Föreskrift nr %d" % i},
             "structure": []}
            for y in (2020, 2021) for i in range(1, 106)]          # 210 docs
    db = str(tmp_path / "catalog.sqlite")
    paths = []
    for art in arts:
        p = tmp_path / (art["uri"].rsplit("/", 1)[-1].replace(":", "-") + ".json")
        p.write_text(json.dumps(art))
        paths.append(p)
    catalog.rebuild(db, "foreskrift", paths)
    out = tmp_path / "site"
    con = catalog.connect(db)
    render.render_aggregates(con, out)
    browse.generate_all(db, out, con)
    html = compress.read_text(out / "foreskrift" / "tsfs" / "2020" / "index.html")
    assert "Transportstyrelsens författningssamling (TSFS) 2020" in html
    # the year axis is the top banner, current year marked; no year list in
    # the left facet nav (the banner is the only "År" axis on the page)
    assert len(re.findall(r'facet-axis">År<', html)) == 1
    assert html.index('facet-axis">År<') < html.index("browse-layout")
    assert re.search(r'aria-current="page">2020', html)


# --- avg: JO official_report (ämbetsberättelse) ------------------------------

def test_jo_page_shows_official_report(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    art = {"uri": "https://lagen.nu/avg/jo/1672-1987", "type": "avgorande",
           "org": "jo", "identifier": "JO dnr 1672-1987",
           "metadata": {"title": "Förföljande med polisfordon",
                        "publisher": "Justitieombudsmannen",
                        "diarienummer": ["1672-1987"],
                        "beslutsdatum": "1990-06-28",
                        "officialReport": "JO 1990/91 s. 70"},
           "structure": [{"type": "stycke", "id": "S1", "text": ["Beslut."]}]}
    html = avg_render.render(art, site)
    assert "<dt>Ämbetsberättelse</dt><dd>JO 1990/91 s. 70</dd>" in html  # dl.meta (C1)
    # a decision without one (every jk/arn, most live jo) shows no empty row
    del art["metadata"]["officialReport"]
    assert "Ämbetsberättelse" not in avg_render.render(art, site)


def test_avg_meta_drops_avgjord_av(tmp_path):
    # A3: who signed a JO decision is neither meta the reader needs nor
    # correctly labelled -- the row goes
    site = page.Site.from_catalog(build_catalog(tmp_path))
    art = {"uri": "https://lagen.nu/avg/jo/9993-2023", "type": "avgorande",
           "org": "jo", "identifier": "JO dnr 9993-2023",
           "metadata": {"title": "Kritik mot en myndighet",
                        "publisher": "Justitieombudsmannen",
                        "diarienummer": ["9993-2023"],
                        "avgjordAv": "Chefsjustitieombudsmannen Erik Nymansson"},
           "structure": [{"type": "stycke", "id": "S1", "text": ["Beslut."]}]}
    html = avg_render.render(art, site)
    assert "Avgjord av" not in html and "Nymansson" not in html


def test_imy_page_shows_the_fine_and_the_praxis_fields(tmp_path):
    # the sanktionsavgift and the praxisbeslut page's curated fields exist
    # nowhere else on imy.se, so the decision page is where a reader meets them
    site = page.Site.from_catalog(build_catalog(tmp_path))
    art = {"uri": "https://lagen.nu/avg/imy/DI-2021-5774", "type": "avgorande",
           "org": "imy", "identifier": "IMY dnr DI-2021-5774",
           "metadata": {"title": "Utbildningsnämnden – Aspuddens skola",
                        "publisher": "Integritetsskyddsmyndigheten",
                        "diarienummer": ["DI-2021-5774"],
                        "beslutsdatum": "2023-10-03",
                        "nyckelord": ["Dataskydd", "Kamerabevakning"],
                        "sanktionsavgift": "800 000 kronor",
                        "praxis": {"lagrum": "Artiklarna 6.1 c och 13.1",
                                   "overklagan": "Nej", "lagakraft": "Ja"}},
           "structure": [{"type": "stycke", "id": "S1", "text": ["Beslutet."]}]}
    html = avg_render.render(art, site)
    assert 'eyebrow">IMY dnr DI-2021-5774' in html
    assert "<dt>Sanktionsavgift</dt><dd>800 000 kronor</dd>" in html
    assert "<dt>Lagrum</dt><dd>Artiklarna 6.1 c och 13.1</dd>" in html
    assert "<dt>Vunnit laga kraft</dt><dd>Ja</dd>" in html
    # the same rows must not appear as empty ones on the organs that have none
    del art["metadata"]["sanktionsavgift"], art["metadata"]["praxis"]
    bare = avg_render.render(art, site)
    assert "Sanktionsavgift" not in bare and "Vunnit laga kraft" not in bare


def test_kkv_page_shows_the_registers_own_fields(tmp_path):
    # a competition case is known by who it was against and what kind of case it
    # was -- both are the diarium's fields, and nothing else in avg has them
    site = page.Site.from_catalog(build_catalog(tmp_path))
    art = {"uri": "https://lagen.nu/avg/kkv/558/2026", "type": "avgorande",
           "org": "kkv", "identifier": "KKV dnr 558/2026",
           "metadata": {"title": "Anmälan om företagskoncentration",
                        "publisher": "Konkurrensverket",
                        "diarienummer": ["558/2026"],
                        "beslutsdatum": "2026-07-29",
                        "motpart": "HV NEF2 Invest Ascona II AS",
                        "arendetyp": "3.2.3.2 Prövning av företagskoncentration",
                        "bransch": ["Vård och omsorg"],
                        "beslutstyp": ["Avskrivning", "Dom"],
                        "nyckelord": ["3.2.3.2 Prövning av företagskoncentration"]},
           "structure": [{"type": "stycke", "id": "S1", "text": ["Beslutet."]}]}
    html = avg_render.render(art, site)
    assert "<dt>Motpart</dt><dd>HV NEF2 Invest Ascona II AS</dd>" in html
    assert "<dt>Myndighet</dt><dd>Konkurrensverket</dd>" in html
    # the curated ärendelista's own navigation fields
    assert "<dt>Bransch</dt><dd>Vård och omsorg</dd>" in html
    assert "<dt>Typ av beslut</dt><dd>Avskrivning, Dom</dd>" in html
    # the organs that have none of these show no empty rows
    for key in ("motpart", "bransch", "beslutstyp"):
        del art["metadata"][key]
    bare = avg_render.render(art, site)
    assert "Motpart" not in bare and "Bransch" not in bare
    assert "Typ av beslut" not in bare


def test_arn_page_heads_with_first_sentence_and_keeps_preamble(tmp_path):
    # A4: the ARN "title" is the referat's preamble -- the h1 takes its first
    # sentence (abbreviation-aware: not cut at "s.k."), the whole preamble
    # reads in the sammanfattning slot above the referat text
    site = page.Site.from_catalog(build_catalog(tmp_path))
    preamble = ("Frågan gällde vilken lag som skulle tillämpas på ett s.k. "
                "blandat avtal. Nämnden fann att konsumentköplagen gällde.")
    art = {"uri": "https://lagen.nu/avg/arn/2026-01631", "type": "avgorande",
           "org": "arn", "identifier": "ARN 2026-01631",
           "metadata": {"title": preamble,
                        "publisher": "Allmänna reklamationsnämnden",
                        "diarienummer": ["2026-01631"]},
           "structure": [{"type": "stycke", "id": "S1", "text": ["Referatet."]}]}
    html = avg_render.render(art, site)
    assert ("<h1>Frågan gällde vilken lag som skulle tillämpas på ett s.k. "
            "blandat avtal.</h1>") in html
    assert re.search(r'class="sammanfattning">Frågan gällde.*'
                     r'konsumentköplagen gällde\.', html)
    # the listing name form is the same first sentence (A2)
    from ferenda.lib import labels
    lb = labels.document_labels("avg", art)
    assert lb.short_title.endswith("blandat avtal.")
    jo = {"uri": "https://lagen.nu/avg/jo/1-23", "org": "jo",
          "identifier": "JO dnr 1-23",
          "metadata": {"title": "Kritik mot en myndighet"}}
    assert labels.document_labels("avg", jo).short_title == \
        "Kritik mot en myndighet"


# --- authoritative source url ---------------------------------------------

def test_eurlex_source_url_derives_eli():
    from ferenda.lib import layout
    # sector-3 regulation/directive/decision -> ELI (number's leading zeros gone)
    assert (layout.source_url("eurlex", "32023R2854")
            == "https://eur-lex.europa.eu/eli/reg/2023/2854/oj")
    assert (layout.source_url("eurlex", "32016L0679")
            == "https://eur-lex.europa.eu/eli/dir/2016/679/oj")
    # a judgment has no ELI -> the stable CELEX legal-content url
    assert (layout.source_url("eurlex", "62019CJ0311")
            == "https://eur-lex.europa.eu/legal-content/SV/TXT/?uri=CELEX:62019CJ0311")
    # nor does a corrigendum: it is published under the corrected act's ELI, and
    # ".../eli/dir/2022/2555R(04)/oj" is a 404 on EUR-Lex
    assert (layout.source_url("eurlex", "32022L2555R(04)")
            == "https://eur-lex.europa.eu/legal-content/SV/TXT/"
               "?uri=CELEX:32022L2555R(04)")
    # sources with no rule derive nothing (their url is downloader-recorded)
    assert layout.source_url("forarbete", "prop/2024/25:1") is None


def test_sfs_source_url_derives_from_basefile():
    from ferenda.lib import layout
    # the colon in the basefile is percent-encoded into the bet= query param
    assert (layout.source_url("sfs", "2025:1506")
            == "https://beta.rkrattsbaser.gov.se/sfs/item"
               "?bet=2025%3A1506&tab=forfattningstext")


def test_dv_source_url_uses_publication_group():
    from ferenda.lib import layout
    # keyed by the record's gruppKorrelationsnummer, not derivable from basefile
    assert (layout.dv_source_url("50ca363e-bff6-4048-b68f-9409e72381b2")
            == "https://rattspraxis.etjanst.domstol.se/sok/publicering/"
               "50ca363e-bff6-4048-b68f-9409e72381b2")
    # so the by-basefile rule yields nothing for dv on its own
    assert layout.source_url("dv", "HFD/2023_ref_59") is None


def test_write_artifact_stamps_source_url(tmp_path, monkeypatch):
    from ferenda.lib import layout
    monkeypatch.setattr(layout, "ARTIFACT", tmp_path)

    # derived: eurlex gets its ELI even with nothing recorded
    out = layout.artifact("eurlex", "32023R2854")
    out.parent.mkdir(parents=True, exist_ok=True)
    stage.write_artifact("eurlex", "32023R2854", {"uri": "x", "celex": "32023R2854"})
    assert (json.loads(out.read_text())["source_url"]
            == "https://eur-lex.europa.eu/eli/reg/2023/2854/oj")

    # recorded: the downloader's landing url travels into the artifact
    out = layout.artifact("forarbete", "prop/2024/25:1")
    out.parent.mkdir(parents=True, exist_ok=True)
    stage.write_artifact("forarbete", "prop/2024/25:1", {"uri": "y"},
                         source_url="https://www.regeringen.se/x")
    assert json.loads(out.read_text())["source_url"] == "https://www.regeringen.se/x"


def test_page_renders_source_link(tmp_path):
    # the source ("Källa") link lives in the context-rail island now, not the
    # frontmatter (C1) -- so the rail always has content on load
    site = page.Site.from_catalog(build_catalog(tmp_path))
    art = dict(LAW, source_url="https://rkrattsbaser.gov.se/sfst?bet=1975:635")
    html = sfs_render.render(art, site)
    assert "https://rkrattsbaser.gov.se/sfst?bet=1975:635" in html   # in the rail
    assert "Källa" in html                                           # rail section head
    # absent source_url -> no Källa section at all
    assert "Källa" not in sfs_render.render(LAW, site)


PUNKTLAW = {
    "uri": "https://lagen.nu/2010:800",
    "metadata": {"properties": {"dcterms:title": "Skollag (2010:800)"}},
    "structure": [{"type": "paragraf", "id": "P1", "ordinal": "1", "children": [
        {"type": "stycke", "id": "P1S1", "beteckning": "1 §",
         "text": ["Regeringen får meddela"], "children": [
            {"type": "punkt", "id": "P1S1N1", "ordinal": "1",
             "text": ["föreskrifter om verkställighet, och"]},
            {"type": "punkt", "id": "P1S1N2", "ordinal": "2",
             "text": ["andra föreskrifter."]}]}]}],
}


def test_renders_stycke_punkt_children(tmp_path):
    db = str(tmp_path / "c.sqlite")
    p = tmp_path / "l.json"
    p.write_text(json.dumps(PUNKTLAW))
    catalog.rebuild(db, "sfs", [p])
    site = page.Site.from_catalog(catalog.connect(db))
    html = sfs_render.render(PUNKTLAW, site)
    assert "föreskrifter om verkställighet, och" in html  # list item now shown
    assert "andra föreskrifter." in html
    assert 'class="punkter"' in html


# a definition paragraf whose point 2 carries an a/b/c sub-list. The NF flattens
# the sub-list into document-order siblings (real 2025:1506 1 kap 2 § shape), with
# the nesting carried only by the ids (P1S1N2Na under P1S1N2) -- render must rebuild
# it into a nested <ol>. Also exercises the gutter §-numeral and the dotted marker.
NESTLAW = {
    "uri": "https://lagen.nu/2010:801",
    "metadata": {"properties": {"dcterms:title": "Testlag (2010:801)"}},
    "structure": [{"type": "paragraf", "id": "P1", "ordinal": "1", "children": [
        {"type": "stycke", "id": "P1S1", "text": ["I denna lag betyder"], "children": [
            {"type": "punkt", "id": "P1S1N1", "ordinal": "1", "text": ["första,"]},
            {"type": "punkt", "id": "P1S1N2", "ordinal": "2", "text": ["andra:"]},
            {"type": "punkt", "id": "P1S1N2Na", "ordinal": "a", "text": ["dellista a,"]},
            {"type": "punkt", "id": "P1S1N2Nb", "ordinal": "b", "text": ["dellista b, och"]},
            {"type": "punkt", "id": "P1S1N2Nc", "ordinal": "c", "text": ["dellista c,"]},
            {"type": "punkt", "id": "P1S1N3", "ordinal": "3", "text": ["tredje."]}]}]}],
}


def test_renders_nested_punkt_sublist(tmp_path):
    db = str(tmp_path / "c.sqlite")
    p = tmp_path / "l.json"
    p.write_text(json.dumps(NESTLAW))
    catalog.rebuild(db, "sfs", [p])
    site = page.Site.from_catalog(catalog.connect(db))
    html = sfs_render.render(NESTLAW, site)
    # outer list plus the nested a/b/c sublist
    assert html.count('class="punkter"') >= 2
    # a/b/c are nested under point 2 (between it and point 3), not flat siblings
    i2, ia, i3 = (html.index('id="P1S1N2"'), html.index('id="P1S1N2Na"'),
                  html.index('id="P1S1N3"'))
    assert i2 < ia < i3
    # the sublist opens inside point 2's <li> (a nested <ol> before its first child)
    assert '<ol class="punkter">' in html[i2:ia]
    # numeric markers carry the source's trailing dot; the lettered sub-item does not
    assert '<span class="num">2.</span>' in html
    assert '<span class="num">a</span>' in html
    # the §-numeral hangs in the gutter; the permalink keeps the pilcrow glyph
    assert '<span class="n">1 §</span>' in html
    assert 'aria-label="Permalänk">¶</a>' in html


def test_outbound_link_carries_no_tooltip(tmp_path):
    con = build_catalog(tmp_path)
    site = page.Site.from_catalog(con)
    # the case links to 1975:635#P6; hover preview is popover.js's job (built
    # client-side from the rendered target page), so the link must be plain --
    # a title attribute would fight the popover with a native tooltip
    html = dv_render.render(CASE, site)
    assert 'href="/1975:635#P6"' in html
    assert 'title="Ränta beräknas enligt 5 §."' not in html


def test_inbound_grouped_by_source(tmp_path):
    con = build_catalog(tmp_path)
    site = page.Site.from_catalog(con)
    html = sfs_render.render(LAW, site)   # §6 is cited by the case
    panel = _island(html)["P6"]
    assert 'class="rail-sec dv"' in panel
    assert "Rättsfall" in panel           # the source-group heading


def test_toc_collects_and_generates_anchors():
    toc = page.Toc()
    assert toc.add("K1", "1 kap.", 1) == "K1"      # existing id reused
    assert toc.add(None, "Bakgrund", 1) == "sec1"  # id-less -> generated, stable
    assert toc.add(None, "  ", 1) == "sec2"        # blank text -> no entry, still counts
    assert toc.entries == [("K1", "1 kap.", 1, ""),
                           ("sec1", "Bakgrund", 1, "")]


def test_render_toc_skips_short_documents():
    toc = page.Toc()
    toc.add("a", "One", 1)
    toc.add("b", "Two", 1)
    assert page.render_toc(toc, "SFS 2020:1") == ""   # < MIN_TOC headings


def test_render_toc_builds_nav_with_levels():
    toc = page.Toc()
    toc.add("K1", "1 kap.", 1)
    toc.add(None, "Rubrik", 2)
    toc.add("K2", "2 kap.", 1)
    html = page.render_toc(toc, "SFS 2020:1")
    assert 'class="toc"' in html and "Innehåll" in html
    # the document's own id heads the list, linking back to the frontmatter
    assert html.index('<a href="#top" class="lvl1 toc-top">SFS 2020:1</a>') \
        < html.index("#K1")
    assert '<a href="#K1" class="lvl1">1 kap.</a>' in html
    assert '<a href="#sec1" class="lvl2">Rubrik</a>' in html


def test_mobile_bar_keeps_both_drawer_buttons():
    """The bottom toolbar has the same three places on every document page: a
    page with no TOC disables that button rather than dropping it, and the
    Kontext button ships disabled for scrollspy.js to enable per section."""
    def bar(toc):
        html = page.page("Testlag", "Författning", "", "body", toc=toc)
        return html[html.index('<nav class="mobile-bar"'):html.index("</nav>",
                    html.index('<nav class="mobile-bar"'))]

    with_toc = bar(page.Markup('<nav class="toc"></nav>'))
    assert with_toc.count("<button") == 3
    assert '<button type="button" data-drawer="toc" aria-expanded="false">' \
        in with_toc
    assert 'data-drawer="rail" aria-expanded="false" disabled>' in with_toc

    without = bar("")
    assert without.count("<button") == 3
    assert 'data-drawer="toc" aria-expanded="false" disabled>' in without
    # the frontmatter is the target of the TOC's own short-id entry
    assert '<header class="frontmatter" id="top">' in page.page(
        "Testlag", "Författning", "", "body")


def test_document_page_includes_toc_and_anchors(tmp_path):
    con = build_catalog(tmp_path)  # LAW has only §6 -> no headings -> no toc
    site = page.Site.from_catalog(con)
    headed = {"uri": "https://lagen.nu/2020:1",
              "metadata": {"properties": {"dcterms:title": "Testlag (2020:1)"}},
              "structure": [
                  {"type": "kapitel", "id": "K1", "ordinal": "1", "children": [
                      {"type": "rubrik", "id": "K1R1", "level": 1,
                       "text": ["1 kap. Inledande bestämmelser"]},
                      {"type": "rubrik", "id": "K1R2", "level": 2,
                       "text": ["Tillämpningsområde"]}]},
                  {"type": "kapitel", "id": "K2", "ordinal": "2", "children": [
                      {"type": "rubrik", "id": "K2R1", "level": 1,
                       "text": ["2 kap. Senare bestämmelser"]}]}]}
    html = sfs_render.render(headed, site)
    assert '<nav class="toc">' in html
    # a chapter's title rubrik is folded into a single chapter heading under the
    # chapter's own id: one TOC entry per chapter (#K1, #K2), plus section rubriks
    assert 'href="#K1"' in html and 'href="#K1R2"' in html and 'href="#K2"' in html
    assert "Tillämpningsområde" in html
    # the merged heading carries the chapter id (the #K1 anchor target) and the
    # full title, with no redundant bare-number "1 kap." heading beside it
    assert ('<h2 id="K1" class="kaprubrik">1 kap. Inledande bestämmelser</h2>'
            in html)
    assert "1 kap.</h2>" not in html          # no bare-number duplicate heading
    # the TOC opens with the document's own id, pointing at the frontmatter
    assert '<a href="#top" class="lvl1 toc-top">SFS 2020:1</a>' in html
    assert '<header class="frontmatter" id="top">' in html


def test_mobile_bar_keeps_both_drawer_buttons(tmp_path):
    # the bottom toolbar has the same three places on every document page: a
    # page with no TOC greys its button rather than dropping it (scrollspy.js
    # greys the Kontext one per section, so it ships disabled)
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = sfs_render.render(json.loads(json.dumps(LAW)), site)   # §6 only, no toc
    assert '<nav class="toc">' not in html
    assert '<button type="button" data-drawer="toc" aria-expanded="false" disabled>' \
        in html
    assert '<button type="button" data-drawer="rail" aria-expanded="false" disabled>' \
        in html


def test_chapter_heading_flattens_self_referencing_designator(tmp_path):
    # a chapter title's leading "1 kap." is a *reference run* the projection
    # linked to the chapter's own #K1 anchor. Folded into the single chapter
    # heading it must render as plain text, not a live self-link inside its own
    # <h2>. The doc is put in the catalog so site.has() is true -- i.e. an
    # unflattened run genuinely WOULD render as <a href="/2020:1#K1">, so this
    # test fails if _strip_self_ref regresses to a no-op.
    db = str(tmp_path / "catalog.sqlite")
    doc = {"uri": "https://lagen.nu/2020:1",
           "metadata": {"properties": {"dcterms:title": "Testlag (2020:1)"}},
           "structure": [
               {"type": "kapitel", "id": "K1", "ordinal": "1", "children": [
                   {"type": "rubrik", "id": None, "level": 1, "text": [
                       {"predicate": "dcterms:references", "text": "1 kap.",
                        "uri": "https://lagen.nu/2020:1#K1"},
                       " Inledande bestämmelser"]},
                   {"type": "paragraf", "id": "K1P1", "ordinal": "1", "children": [
                       {"type": "stycke", "id": "K1P1S1",
                        "text": ["Tillämpas på allt."]}]}]}]}
    path = tmp_path / "2020-1.json"
    path.write_text(json.dumps(doc))
    catalog.rebuild(db, "sfs", [path])                  # now a hosted document...
    site = page.Site.from_catalog(catalog.connect(db))
    assert site.has("https://lagen.nu/2020:1#K1")       # ...so a run WOULD link
    html = sfs_render.render(doc, site)
    heading = re.search(r'<h2 id="K1" class="kaprubrik">(.*?)</h2>', html).group(1)
    assert heading == "1 kap. Inledande bestämmelser"   # designator de-linked
    assert "<a" not in heading and "#K1" not in heading  # no self-link survived

def test_facet_nav_omits_single_bucket_primary_axis():
    # a primary axis with one bucket is not navigable, so its heading + link are
    # dropped (HUDOC's lone 'Domar'); the secondary axis under it still shows
    view = {"levels": ["Dokumenttyp", "År"],
            "buckets": [{"key": "judgment", "label": "Domar", "slug": "judgment",
                         "count": 7, "children": [
                             {"key": "2024", "label": "2024", "slug": "2024",
                              "count": 7, "children": None}]}]}
    nav = browse._facet_nav("hudoc", view, ["judgment", "2024"])
    assert "Dokumenttyp" not in nav          # single-value primary axis suppressed
    assert '<h2 class="facet-axis">År</h2>' in nav
    # a multi-bucket primary axis is shown as before
    view["buckets"].append({"key": "decision", "label": "Beslut", "slug": "decision",
                            "count": 1, "children": [
                                {"key": "2024", "label": "2024", "slug": "2024",
                                 "count": 1, "children": None}]})
    assert "Dokumenttyp" in browse._facet_nav("hudoc", view, ["judgment", "2024"])
    # ... unless the page's cross-source banner already lists the same buckets:
    # the eurlex/edpb rail leaves the document types to the EU-rätt selector
    # above rather than offering the same choice twice
    nav = browse._facet_nav("hudoc", view, ["judgment", "2024"],
                            primary_in_banner=True)
    assert "Dokumenttyp" not in nav
    assert '<h2 class="facet-axis">År</h2>' in nav


def test_facet_nav_lists_every_level_of_a_three_deep_scheme():
    # guidance is Utgivare -> Serie -> År, and a body above `only_above` pages
    # by year. The rail used to stop at Serie, so a reader on /ecb/con/2020/ had
    # no way to reach 2019 -- the year pages existed with nothing linking them.
    year = lambda y, n: {"key": y, "label": y, "slug": y, "count": n,
                         "children": None}
    view = {"levels": ["Utgivare", "Serie", "År"],
            "buckets": [{"key": "ecb", "label": "ECB", "slug": "ecb", "count": 3,
                         "children": [
                             {"key": "con", "label": "Yttranden", "slug": "con",
                              "count": 3,
                              "children": [year("2020", 2), year("2019", 1)]}]},
                        # a body below the threshold keeps its Serie leaf
                        {"key": "edpb", "label": "EDPB", "slug": "edpb", "count": 1,
                         "children": [
                             {"key": "riktlinjer", "label": "Riktlinjer",
                              "slug": "riktlinjer", "count": 1,
                              "children": None}]}]}
    nav = browse._facet_nav("guidance", view, ["ecb", "con", "2020"],
                            primary_in_banner=True)
    assert '<h2 class="facet-axis">Serie</h2>' in nav
    assert '<h2 class="facet-axis">År</h2>' in nav
    assert '<a href="/eurlex/vagledning/ecb/con/2019/">' in nav
    assert '<a href="/eurlex/vagledning/ecb/con/2020/" aria-current="page">' in nav
    # the suppressed level adds no axis: edpb's Serie bucket is the leaf
    nav = browse._facet_nav("guidance", view, ["edpb", "riktlinjer"],
                            primary_in_banner=True)
    assert '<h2 class="facet-axis">Serie</h2>' in nav
    assert "År" not in nav


def test_a_cross_axis_selector_can_carry_more_than_one_labelled_group():
    groups = [("EU-rättsakter", [("eurlex:regulation", "Förordningar", "/a/", 3)]),
              ("EDPB:s vägledningar", [("edpb:riktlinjer", "Riktlinjer", "/b/", 2)])]
    html = render.cross_nav(groups, "edpb:riktlinjer")
    assert html.count('<h2 class="facet-axis">') == 2
    assert '<h2 class="facet-axis">EDPB:s vägledningar</h2>' in html
    assert html.count('aria-current="page"') == 1


def test_generate_browse_writes_faceted_pages(tmp_path):
    # the browse pages are generated by consuming the REST API in-process, so this
    # exercises render_aggregates end to end (frontpage + faceted browse)
    con = build_catalog(tmp_path)        # Räntelag (1975:635), one HD case
    out = tmp_path / "site"
    render.render_aggregates(con, out)
    browse.generate_all(str(tmp_path / "catalog.sqlite"), out, con)
    # the law files under its subject initial 'R' (Räntelag); the source root and
    # the bucket page both list it (root == default bucket, no redirect)
    bucket = compress.read_text(out / "sfs" / "r" / "index.html")   # pages precompressed
    assert 'href="/1975:635"' in bucket          # the bare /<sfsid> page address
    assert "som börjar på R" in bucket
    assert ('type="application/atom+xml" '
            'href="/dataset/sfs/feed.atom"') in bucket
    assert 'href="/1975:635"' in compress.read_text(out / "sfs" / "index.html")
    # every case is listed under its court; the source root resolves directly
    assert 'href="/dom/NJA_1994_s_1"' in compress.read_text(out / "dom" / "index.html")
    # The complete search shell and its client are generated with the aggregate
    # chrome; the quick palette links to it and exposes the Right Arrow shortcut.
    search_page = compress.read_text(out / "sok" / "index.html")
    assert 'class="search-page"' in search_page
    # the editor login lives on its own /admin/ page (editor.js mounts the form),
    # not as a masthead link -- the reader chrome carries no sign-in affordance
    admin_page = compress.read_text(out / "admin" / "index.html")
    assert "data-admin-login" in admin_page
    assert "Logga in" not in search_page and "ed-login" not in search_page
    # all client JS ships in one concatenated bundle, not as per-file scripts
    bundle = compress.read_text(out / render.SCRIPT_BUNDLE)
    assert not compress.exists(out / "fullsearch.js")   # folded into the bundle
    assert not compress.exists(out / "search.js")
    # the bundle carries the full-search client (fullsearch.js) ...
    assert "facetGroup('source', 'Källa'" in bundle
    assert "renderPagination" in bundle and "data.next_cursor" in bundle
    assert "api.delete('page'); api.delete('offset')" in bundle
    # ... and the ⌘K palette (search.js)
    assert "Avgränsa " in bundle and "e.key === 'ArrowRight'" in bundle
    # the refine link renders to the right of the input (S2), so input first
    assert '<input autofocus' in bundle
    assert '<a class="search-refine" href="/sok/" hidden></a>' in bundle
    assert "refine.hidden = true;" in bundle
    # fullsearch.js's own ordering guard (seq bumped before the too-short/empty-q
    # return, so either still invalidates a pending request) -- asserted against
    # the source file, where the guard is unambiguously fullsearch's, not the bundle
    fullsearch = (render.ASSETS / "fullsearch.js").read_text(encoding="utf-8")
    assert fullsearch.index("var mine = ++seq") < fullsearch.index("if (!q ||")
    # neither surface queries the API below dom.js's MIN_QUERY *as you type*: one
    # letter leaves as `N*`, which Lucene expands against the whole term
    # dictionary before any filter applies (2.6 s and 231k hits on prod), and the
    # palette's prefixes are the slowest queries the cluster records. An explicit
    # search is exempt in both -- the palette's `andGo` (Enter) and fullsearch's
    # `typed`, which only the debounced keystroke path passes.
    assert "var MIN_QUERY = 3;" in bundle
    assert "minQuery" not in bundle          # the number never leaves dom.js
    assert "if (!q || (typed && lagenDom.tooShort(q)))" in fullsearch
    assert "load(false, null, true)" in fullsearch      # the typing path, and only it
    assert fullsearch.count("load(false, null, true)") == 1
    palette = (render.ASSETS / "search.js").read_text(encoding="utf-8")
    assert "if (!andGo && lagenDom.tooShort(q))" in palette
    assert palette.index("lagenDom.tooShort(q)") < palette.index("fetch('/api/v1/search")
    # the reader is told the corpus was skipped even when local pinpoints painted
    # -- skipping the index for cost degrades the answer the way an outage does,
    # and the palette already forbids that silently. So the note is APPENDED
    # after the render call inside the too-short branch, never written only into
    # an empty list: assert the order, since presence alone still passes if the
    # write moves back inside render()'s no-hits branch.
    floor = palette[palette.index("if (!andGo && lagenDom.tooShort(q))"):]
    floor = floor[:floor.index("\n    }")]
    assert floor.index("render(local, [], null, q)") < floor.index(
        "insertAdjacentHTML('beforeend',")
    # ... and the note carries the class waitOff clears, so it cannot survive
    # into the query that clears the floor (`loading` keeps the old innerHTML)
    assert "search-note search-too-short" in palette
    assert "'.search-slow, .search-too-short'" in palette
    # Enter is named only where it reaches the corpus: with a local hit selected
    # `go()` jumps there and run(q, true) never fires
    assert "lagenDom.tooShortNote(local.length ? '' : 'Tryck Enter')" in palette
    # one sentence for both surfaces, each naming its own affordance (/sok/ has a
    # Sök button the palette lacks)
    assert "function tooShortNote(how)" in bundle
    assert "lagenDom.tooShortNote('Tryck Enter eller Sök')" in fullsearch
    assert "Skriv minst" not in palette and "Skriv minst" not in fullsearch
    # The palette also searches the page's own text, so a word query typed while
    # reading an act answers with the places in THAT act first -- the corpus
    # index ranks the whole document and links to the top of it, and an EU act's
    # recitals are not indexed as fragments at all. It runs on the corpus side of
    # the floor: a two-letter substring matches everywhere and would fill the
    # palette with noise, so the too-short branch returns before it.
    assert palette.index("if (!andGo && lagenDom.tooShort(q))") < palette.index(
        "var onPage = textHits(q, taken)")
    # a place already offered as a pinpoint hit is not offered twice ...
    assert "local.forEach(function (h) { taken[h.id] = true; });" in palette
    # ... and the on-page list is capped so the corpus answer keeps its room.
    # The cap is not silent: textHits collects one past it purely so the note
    # can say there are more.
    assert "var MAX_TEXT = 3;" in palette
    assert "while (out.length <= MAX_TEXT" in palette
    assert "moreOnPage = onPage.length > MAX_TEXT;" in palette
    assert "Fler träffar på " in palette
    # the on-page index reads the page's own document only -- the same
    # exclusions ownEl makes, or an imported split-view pane's text would be
    # searched as if it were this page's
    assert "'script, style, [data-pane], .search-overlay, '" in palette
    # the anchor labels are lib/pinpoint.py's forms, client-side: a recital is
    # "Skäl N", an EU stycke anchor is named by its article, and an id with no
    # reader form yields '' so the hit is anchored somewhere citable instead
    assert "'Skäl ' + m[1]" in palette
    assert "{ K: 'kap.', P: '§', O: 'mom.', S: 'st', N: 'p', M: 'men.' }" in palette
    # The legacy all-feeds directory and repository aliases are restored.
    feed_index = compress.read_text(out / "dataset" / "sitenews" / "index.html")
    assert "/dataset/sfs/feed.atom?rdf_type=type%2Flag" in feed_index
    assert "/dataset/dv/feed.atom" in feed_index
    assert compress.exists(out / "dataset" / "sfs" / "feed.atom")
    assert compress.exists(out / "dataset" / "forarbeten" / "feed.atom")
    assert compress.exists(out / "dataset" / "myndprax" / "feed.atom")


def test_generate_site_incremental_reuses_content_hash(tmp_path):
    # §2.1/§2.3: generate skips a page whose stored content_hash and batched
    # dependency digest are both unchanged; a content edit (new content_hash)
    # re-renders exactly that page. The fresh/record protocol mirrors build.py's,
    # reusing the catalog content_hash instead of re-reading the artifact.
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    case = tmp_path / "case.json"
    case.write_text(json.dumps(CASE))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [case])
    out = tmp_path / "site"

    manifest = {}
    rendered_uris = []

    def signature(chash, dep):
        return hashlib.sha256(((chash or "") + dep).encode()).hexdigest()

    cached = []

    def fresh(uri, out_path, art_path, dep, chash):
        # the planning loop answers existence from one scandir per directory
        # (compress.dir_cache), never a stat per page on the NFS mount
        cached.append(compress._DIRS is not None)
        return (uri in manifest and compress.exists(out_path)   # page precompressed
                and manifest[uri] == signature(chash, dep))

    def record(uri, art_path, dep, chash):
        manifest[uri] = signature(chash, dep)
        rendered_uris.append(uri)

    total, rendered = render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert total >= 2 and rendered == total          # first run renders every page
    assert cached and all(cached)
    assert LAW["uri"] in rendered_uris and CASE["uri"] in rendered_uris

    rendered_uris.clear()
    _, rendered = render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert rendered == 0 and rendered_uris == []     # nothing changed -> all skipped

    # edit the law's title (new bytes -> new content_hash), re-relate, regenerate:
    # only the law's own page re-renders (its dependency set is unchanged)
    law.write_text(json.dumps({**LAW, "metadata": {"properties":
                   {"dcterms:title": "Räntelag (1975:635), ändrad"}}}))
    catalog.rebuild(db, "sfs", [law])
    rendered_uris.clear()
    _, rendered = render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert rendered_uris == [LAW["uri"]]             # only the edited page

    # a new case citing the law changes the law's inbound set -> its dependency
    # digest moves, so the law's page re-renders though its own bytes are unchanged
    newcase = tmp_path / "newcase.json"
    newcase.write_text(json.dumps({
        "uri": "https://lagen.nu/dom/NJA_2001_s_1", "court": "HDO",
        "referat": ["NJA 2001 s. 1"], "metadata": {},
        "structure": [{"type": "stycke", "text": [
            "se ", {"predicate": "dcterms:references", "text": "6 §",
                    "uri": "https://lagen.nu/1975:635#P6"}, "."]}]}))
    catalog.rebuild(db, "dv", [case, newcase])
    rendered_uris.clear()
    _, rendered = render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert LAW["uri"] in rendered_uris               # cited page re-rendered
    assert "https://lagen.nu/dom/NJA_2001_s_1" in rendered_uris   # the new page


# the fresh/record protocol the incremental tests share: signature = own
# content_hash + the dependency digest generate_site hands over (which folds in
# the cross-document layers and the repeal status)
def _incremental_harness(manifest, rendered_uris):
    def signature(chash, dep):
        return hashlib.sha256(((chash or "") + dep).encode()).hexdigest()

    def fresh(uri, out_path, art_path, dep, chash):
        return (uri in manifest and compress.exists(out_path)
                and manifest[uri] == signature(chash, dep))

    def record(uri, art_path, dep, chash):
        manifest[uri] = signature(chash, dep)
        rendered_uris.append(uri)
    return fresh, record


KOMMENTAR = {
    # the uri grammar wiki/parse mints: BASE + "kommentar/" + basefile --
    # _kommentar_indexes recovers the identity from it (rule:fail-fast)
    "uri": "https://lagen.nu/kommentar/1975:635",
    "annotates": "https://lagen.nu/1975:635",
    "author": "testförfattare",
    "body": [{"type": "sektion", "id": "P6", "children": [
        {"type": "stycke", "text": ["Kommentar till 6 §."]}]}],
}


def test_kommentar_edit_rerenders_host_page(tmp_path):
    # kommentar prose renders onto the HOST act's page (the rail), not a page of
    # its own -- so editing it must invalidate the host page's freshness even
    # though the host's own artifact bytes and link sets are unchanged. This is
    # the site_cross_digests fold into the dependency digest; before it, only
    # --force shipped a commentary edit.
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    komm = tmp_path / "komm.json"
    komm.write_text(json.dumps(KOMMENTAR))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "kommentar", [komm])
    out = tmp_path / "site"
    manifest, rendered_uris = {}, []
    fresh, record = _incremental_harness(manifest, rendered_uris)

    render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert LAW["uri"] in rendered_uris
    html = compress.read_text(out / page.doc_relpath(LAW["uri"]))
    assert "Kommentar till 6 §." in html            # prose reached the rail

    rendered_uris.clear()
    _, rendered = render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert rendered == 0                             # unchanged -> all fresh

    # edit the commentary prose, re-relate the kommentar source, regenerate:
    # the host act's page must re-render and carry the new prose
    komm.write_text(json.dumps({**KOMMENTAR, "body": [
        {"type": "sektion", "id": "P6", "children": [
            {"type": "stycke", "text": ["Omskriven kommentar."]}]}]}))
    catalog.rebuild(db, "kommentar", [komm])
    rendered_uris.clear()
    render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert rendered_uris == [LAW["uri"]]
    html = compress.read_text(out / page.doc_relpath(LAW["uri"]))
    assert "Omskriven kommentar." in html


def test_generate_site_only_composes_with_source(tmp_path):
    # the editor's post-commit rebuild passes BOTH source= and only= (one host
    # page within a source). They must compose to exactly that page -- source
    # overriding only made every editor checkout scan (and potentially render)
    # the whole source inside the web request.
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    law2 = tmp_path / "law2.json"
    law2.write_text(json.dumps({
        "uri": "https://lagen.nu/1976:100",
        "metadata": {"properties": {"dcterms:title": "Annan lag (1976:100)"}},
        "structure": [{"type": "paragraf", "id": "P1", "ordinal": "1",
                       "children": [{"type": "stycke", "id": "P1S1",
                                     "text": ["Text."]}]}]}))
    catalog.rebuild(db, "sfs", [law, law2])
    out = tmp_path / "site"

    total, rendered = render.generate_site(db, out, RENDERERS,
                                           only={str(law)}, source="sfs")
    assert (total, rendered) == (1, 1)               # exactly the named page

    # a scope naming a document outside the source renders nothing
    total, rendered = render.generate_site(db, out, RENDERERS,
                                           only={str(law)}, source="dv")
    assert total == 0


def test_pooled_generate_matches_serial(tmp_path):
    # each source owns its renderer and the dispatch table is composed in
    # build.py, so the pool workers receive it through _render_init's initargs
    # (pickled by qualified name). A worker that resolved a *different* table --
    # or none -- would still produce plausible HTML, so the two paths are
    # compared page for page rather than merely asserted to succeed.
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    case = tmp_path / "case.json"
    case.write_text(json.dumps(CASE))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [case])

    serial, pooled = tmp_path / "serial", tmp_path / "pooled"
    assert render.generate_site(db, serial, RENDERERS, jobs=1) \
        == render.generate_site(db, pooled, RENDERERS, jobs=2)
    for uri in (LAW["uri"], CASE["uri"]):
        rel = page.doc_relpath(uri)
        assert compress.read_text(serial / rel) == compress.read_text(pooled / rel)


def test_repeal_date_passing_rerenders_page(tmp_path, monkeypatch):
    # a statute's repeal status is evaluated against *today* -- when its
    # upphavandedatum passes, the page must go stale by itself (no artifact
    # changed), or the site keeps presenting a repealed statute as in force
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps({
        **LAW, "metadata": {"properties": {
            "dcterms:title": "Räntelag (1975:635)",
            "rpubl:upphavandedatum": "2099-01-01"}}}))
    catalog.rebuild(db, "sfs", [law])
    out = tmp_path / "site"
    manifest, rendered_uris = {}, []
    fresh, record = _incremental_harness(manifest, rendered_uris)

    render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert LAW["uri"] in rendered_uris
    rendered_uris.clear()
    _, rendered = render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert rendered == 0                             # repeal not yet in force

    class _after_repeal(date):
        @classmethod
        def today(cls):
            return date(2099, 1, 2)

    monkeypatch.setattr(render, "date", _after_repeal)      # freshness fold
    monkeypatch.setattr(sfs_render, "date", _after_repeal)  # the upphävd banner
    rendered_uris.clear()
    render.generate_site(db, out, RENDERERS,
                                 fresh=fresh, record=record)
    assert LAW["uri"] in rendered_uris               # status flipped -> re-rendered
    html = compress.read_text(out / page.doc_relpath(LAW["uri"]))
    assert "pphävd" in html                          # page now marked upphävd


def test_inbound_excludes_kommentar_annotation(tmp_path):
    # a kommentar citing the paragraf is a rail annotation, not a citing page, so
    # it is excluded from the inbound panel set -- both the per-pinpoint `inbound`
    # and the collapsed `inbound_collapsed` the "Hänvisat till av" panel renders
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    case = tmp_path / "case.json"
    case.write_text(json.dumps(CASE))
    komm = tmp_path / "komm.json"
    komm.write_text(json.dumps({
        **KOMMENTAR, "body": [{"type": "sektion", "id": "P6", "children": [
            {"type": "stycke", "text": [
                "se ", {"predicate": "dcterms:references", "text": "6 §",
                        "uri": "https://lagen.nu/1975:635#P6"}, "."]}]}]}))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [case])
    catalog.rebuild(db, "kommentar", [komm])
    con = catalog.connect(db)
    rows = catalog.inbound(con, "https://lagen.nu/1975:635#P6")
    assert [r[4] for r in rows] == ["dv"]            # the case, not the kommentar
    collapsed = catalog.inbound_collapsed(con, ["https://lagen.nu/1975:635#P6"])
    assert [r[3] for r in collapsed] == ["dv"]       # one doc line, kommentar excluded


def test_document_level_inbound_for_bare_citation(tmp_path):
    # a case citing the whole law (no #fragment) shows in the law's doc-level
    # panel -- which paragraph annotations never surface
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    bare = tmp_path / "bare.json"
    bare.write_text(json.dumps({
        "uri": "https://lagen.nu/dom/NJA_2000_s_1", "court": "HDO",
        "referat": ["NJA 2000 s. 1"], "metadata": {},
        "structure": [{"type": "stycke", "text": [
            "enligt ", {"predicate": "dcterms:references", "text": "räntelagen",
                        "uri": "https://lagen.nu/1975:635"}, "."]}]}))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [bare])
    site = page.Site.from_catalog(catalog.connect(db))
    html = sfs_render.render(LAW, site)
    # it is context on the document, so it heads the rail's "Om dokumentet"
    # panel rather than sitting between the reader and the statute (S5)
    panel = _island(html)[""]
    assert "Om dokumentet" in panel
    assert "NJA 2000 s. 1" in panel


def test_document_panel_drops_the_sfs_number_half_of_a_pinpointed_citation(tmp_path):
    # S2: "6 § räntelagen (1975:635)" is two link runs from one spot -- the
    # pinpoint and the bare SFS number. The bare half says nothing the pinpoint
    # does not, so it must not make the citer look like a whole-act reference;
    # a genuine whole-act citation from another spot still shows.
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(LAW))
    case = tmp_path / "case.json"
    case.write_text(json.dumps({
        "uri": "https://lagen.nu/dom/NJA_2000_s_1", "court": "HDO",
        "referat": ["NJA 2000 s. 1"], "metadata": {},
        "structure": [{"type": "stycke", "id": "p1", "text": [
            "enligt ", {"predicate": "dcterms:references", "text": "6 §",
                        "uri": "https://lagen.nu/1975:635#P6"},
            " ", {"predicate": "dcterms:references", "text": "1975:635",
                  "uri": "https://lagen.nu/1975:635"}, "."]}]}))
    whole = tmp_path / "whole.json"
    whole.write_text(json.dumps({
        "uri": "https://lagen.nu/dom/NJA_2001_s_1", "court": "HDO",
        "referat": ["NJA 2001 s. 1"], "metadata": {},
        "structure": [{"type": "stycke", "id": "p1", "text": [
            "enligt ", {"predicate": "dcterms:references", "text": "1975:635",
                        "uri": "https://lagen.nu/1975:635"}, "."]}]}))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [case, whole])
    con = catalog.connect(db)
    kept = [r[0] for r in catalog.inbound_collapsed(
        con, ["https://lagen.nu/1975:635"], whole_document=True)]
    assert kept == ["https://lagen.nu/dom/NJA_2001_s_1"]
    # dropped from the whole-act panel, but not lost: it is in §6's own rail
    site = page.Site.from_catalog(con)
    assert "NJA 2000 s. 1" in _island(sfs_render.render(LAW, site))["P6"]


def test_document_panel_drops_a_citer_that_pinpoints_from_another_spot(tmp_path):
    # R4: the suppression is per citing *document*, not per citing spot. A
    # proposition that names the act as such in one avsnitt and pinpoints into
    # it from another has already had its reading of the act shown, in the rail
    # of the paragraf it pinpoints -- matching only the same spot left
    # Brottsbalken with 4 899 whole-document citers against 1 804 that really
    # name the act and nothing inside it.
    db = tmp_path / "c.sqlite"
    law = tmp_path / "law.json"
    law.write_text(json.dumps({
        "uri": "https://lagen.nu/1975:635", "metadata": {},
        "structure": [{"type": "paragraf", "id": "P6", "text": ["Ränta utgår."]}]}))
    split = tmp_path / "split.json"
    split.write_text(json.dumps({
        "uri": "https://lagen.nu/dom/NJA_2002_s_1", "court": "HDO",
        "referat": ["NJA 2002 s. 1"], "metadata": {},
        "structure": [
            {"type": "stycke", "id": "p1", "text": [
                "se ", {"predicate": "dcterms:references", "text": "1975:635",
                        "uri": "https://lagen.nu/1975:635"}, "."]},
            {"type": "stycke", "id": "p2", "text": [
                "jfr ", {"predicate": "dcterms:references", "text": "6 §",
                         "uri": "https://lagen.nu/1975:635#P6"}, "."]}]}))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [split])
    con = catalog.connect(db)
    assert catalog.inbound_collapsed(
        con, ["https://lagen.nu/1975:635"], whole_document=True) == []
    # still reachable where it actually says something: §6's own rail
    site = page.Site.from_catalog(con)
    assert "NJA 2002 s. 1" in _island(sfs_render.render(LAW, site))["P6"]


def test_caselaw_rail_leads_with_the_most_cited_case(tmp_path):
    # D4: alphabetical by name put AD 1998 nr 7 above Fruktkniven as the lead
    # case on misshandel. How often the corpus cites a case is the closest
    # computable stand-in for how much it settles, so the rail orders by that.
    db = tmp_path / "c.sqlite"
    law = tmp_path / "law.json"
    law.write_text(json.dumps({
        "uri": "https://lagen.nu/1975:635", "metadata": {},
        "structure": [{"type": "paragraf", "id": "P6", "text": ["Ränta utgår."]}]}))

    def case(name, uri, extra_refs=()):
        f = tmp_path / (name + ".json")
        f.write_text(json.dumps({
            "uri": uri, "court": "HDO", "referat": [name], "metadata": {},
            "structure": [{"type": "stycke", "id": "p1", "text": [
                "se ", {"predicate": "dcterms:references", "text": "6 §",
                        "uri": "https://lagen.nu/1975:635#P6"}, "."]}]}))
        return f

    # "AD" sorts first alphabetically; "NJA" is the one the corpus leans on
    ad = case("AD 1998 nr 7", "https://lagen.nu/dom/ad/1998:7")
    nja = case("NJA 2011 s. 89", "https://lagen.nu/dom/nja/2011s89")
    # a third case cites NJA 2011 s. 89, giving it the authority signal
    citer = tmp_path / "citer.json"
    citer.write_text(json.dumps({
        "uri": "https://lagen.nu/dom/nja/2020s1", "court": "HDO",
        "referat": ["NJA 2020 s. 1"], "metadata": {},
        "structure": [{"type": "stycke", "id": "p1", "text": [
            "jfr ", {"predicate": "dcterms:references", "text": "NJA 2011 s. 89",
                     "uri": "https://lagen.nu/dom/nja/2011s89"}, "."]}]}))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [ad, nja, citer])
    con = catalog.connect(db)
    site = page.Site.from_catalog(con)

    sections = page._inbound_groups(site, ["https://lagen.nu/1975:635#P6"])
    dv = next(s for s in sections if s.key == "dv")
    order = re.findall(r"NJA 2011 s. 89|AD 1998 nr 7", str(dv))
    assert order[0] == "NJA 2011 s. 89"


def test_rail_sections_open_the_highest_priority_one_only():
    # C3: one accordion row per kind of context, ranked by RAIL_SECTION_ORDER,
    # and exactly the first present opens -- a rail with a hundred citations
    # still reads at a glance
    html = page.render_rail_sections([
        page.RailSection("sfs", "Lagrumshänvisningar hit", 4, "<ul></ul>"),
        page.RailSection("kommentar", "Kommentar", 1, "<p>x</p>"),
        page.RailSection("dv", "Rättsfall", 7, "<ul></ul>")])
    order = [html.index('data-sec="kommentar"'), html.index('data-sec="dv"'),
             html.index('data-sec="sfs"')]
    assert order == sorted(order)
    assert html.count(" open>") == 1
    assert 'data-sec="kommentar" data-label="Kommentar" data-n="1" open>' in html
    # the count rides the row for the client's collapsed summary line (C4);
    # a lone item counts itself, so no number is printed for it
    assert '<span class="rail-sec-n">7</span>' in html
    assert '<span class="rail-sec-n">1</span>' not in html


def test_rail_sections_of_the_same_kind_merge():
    # a panel covering a paragraf *and* its folded first stycke can be handed
    # two of a kind; two rows with one heading would read as a rendering bug
    merged = page.merge_rail_sections([
        page.RailSection("kommentar", "Kommentar", 1, "<p>a</p>"),
        page.RailSection("kommentar", "Kommentar", 2, "<p>b</p>"),
        page.RailSection("aldre-rattsfall", "Äldre rättsfall (4 §)", 1, "<p>c</p>"),
        page.RailSection("aldre-rattsfall", "Äldre rättsfall (5 §)", 1, "<p>d</p>")])
    assert [(s.key, s.count, s.html) for s in merged] == [
        ("kommentar", 3, "<p>a</p><p>b</p>"),
        # distinct labels name distinct provisions, so they stay apart
        ("aldre-rattsfall", 1, "<p>c</p>"),
        ("aldre-rattsfall", 1, "<p>d</p>")]


def test_first_stycke_context_folds_into_its_paragrafs_panel(tmp_path):
    # C2: a paragraf and its first stycke are the same provision. Two rail
    # targets a line apart cannot both be read, so the stycke's citers join the
    # paragraf's panel -- collapsed to one line per citing document, and the
    # stycke keeps no data-rail of its own.
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps({
        "uri": "https://lagen.nu/2020:100",
        "metadata": {"properties": {"dcterms:title": "Testlag (2020:100)"}},
        "structure": [{"type": "paragraf", "id": "P1", "ordinal": "1", "children": [
            {"type": "stycke", "id": "P1S1", "text": ["Ett."]},
            {"type": "stycke", "id": "P1S2", "text": ["Två."]}]}]}))
    citer = tmp_path / "citer.json"
    citer.write_text(json.dumps({
        "uri": "https://lagen.nu/dom/NJA_2000_s_1", "court": "HDO",
        "referat": ["NJA 2000 s. 1"], "metadata": {},
        "structure": [{"type": "stycke", "id": "p1", "text": [
            {"predicate": "dcterms:references", "text": "1 §",
             "uri": "https://lagen.nu/2020:100#P1"}, " och ",
            {"predicate": "dcterms:references", "text": "1 § 1 st",
             "uri": "https://lagen.nu/2020:100#P1S1"}, "."]}]}))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [citer])
    site = page.Site.from_catalog(catalog.connect(db))
    html = sfs_render.render(json.loads(law.read_text()), site)
    island = _island(html)
    assert "P1" in island and "P1S1" not in island
    assert 'data-rail="P1"' in html and 'data-rail="P1S1"' not in html
    # one line for the citing case, not one per anchor it cites
    assert island["P1"].count("NJA 2000 s. 1") == 1


def test_first_punkt_folds_in_too_and_leaves_the_paragraf_reachable(tmp_path):
    """The stycke fold one level deeper. Where a paragraf opens with a lead-in
    and then a numbered list (1 kap. 20 § YGL), the first punkt starts a line or
    two below the § -- the same unreadable pair the stycke fold prevents. It
    folds onto the *paragraf*, since by then the stycke has no panel of its own.

    And the § keeps its own rail marker, which is what was actually broken: the
    page script used to drop any marked element that contained another, so a §
    with a second stycke or a numbered list lost its rail entirely -- 49 of
    YGL's panels, 277 of brottsbalkens, and always the paragraf-level ones a
    citation is most likely to name."""
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps({
        "uri": "https://lagen.nu/2020:100",
        "metadata": {"properties": {"dcterms:title": "Testlag (2020:100)"}},
        "structure": [{"type": "paragraf", "id": "P1", "ordinal": "1", "children": [
            {"type": "stycke", "id": "P1S1", "text": ["Följande gäller:"],
             "children": [
                 {"type": "punkt", "id": "P1S1N1", "text": ["ett,"]},
                 {"type": "punkt", "id": "P1S1N2", "text": ["två."]}]},
            {"type": "stycke", "id": "P1S2", "text": ["Två."]}]}]}))
    citer = tmp_path / "citer.json"
    citer.write_text(json.dumps({
        "uri": "https://lagen.nu/dom/NJA_2000_s_1", "court": "HDO",
        "referat": ["NJA 2000 s. 1"], "metadata": {},
        "structure": [{"type": "stycke", "id": "p1", "text": [
            {"predicate": "dcterms:references", "text": "1 §",
             "uri": "https://lagen.nu/2020:100#P1"}, ", ",
            {"predicate": "dcterms:references", "text": "1 § 1 st 1 p",
             "uri": "https://lagen.nu/2020:100#P1S1N1"}, " och ",
            {"predicate": "dcterms:references", "text": "1 § 1 st 2 p",
             "uri": "https://lagen.nu/2020:100#P1S1N2"}, "."]}]}))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [citer])
    site = page.Site.from_catalog(catalog.connect(db))
    html = sfs_render.render(json.loads(law.read_text()), site)
    island = _island(html)
    # the § and its first punkt are one panel; the second punkt is its own
    assert "P1" in island and "P1S1" not in island and "P1S1N1" not in island
    assert "P1S1N2" in island
    assert island["P1"].count("NJA 2000 s. 1") == 1
    # ... and the § still carries its marker even though marked nodes sit inside
    # it, which is what makes the panel reachable at all
    assert 'data-rail="P1"' in html
    assert 'data-rail="P1S1N1"' not in html and 'data-rail="P1S1N2"' in html


def test_no_rail_element_opens_with_another_rail_element(tmp_path):
    """The invariant `scrollspy.js` now relies on, asserted over every container
    shape that carries a marker rather than the one the fold was written for.

    The script used to skip any marked element containing another, to stop a
    provision and the sub-unit starting on its own first line showing as two
    entries at the same height. That skip cost the § its rail wherever it had a
    second stycke or a numbered list. It is safe to drop *because* `Rail.add`
    folds exactly those first sub-units away -- so the thing to hold is that the
    fold fires for every container, not that one document renders right."""
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps({
        "uri": "https://lagen.nu/2020:100",
        "metadata": {"properties": {"dcterms:title": "Testlag (2020:100)"}},
        "structure": [{"type": "kapitel", "id": "K1", "ordinal": "1",
                       "rubrik": "Inledande bestämmelser", "children": [
            # a § whose first stycke leads into a numbered list
            {"type": "paragraf", "id": "K1P1", "ordinal": "1", "children": [
                {"type": "stycke", "id": "K1P1S1", "text": ["Följande gäller:"],
                 "children": [
                     {"type": "punkt", "id": "K1P1S1N1", "text": ["ett,"]},
                     {"type": "punkt", "id": "K1P1S1N2", "text": ["två."]}]},
                {"type": "stycke", "id": "K1P1S2", "text": ["Vidare."]}]},
            # ... and one with plain stycken only
            {"type": "paragraf", "id": "K1P2", "ordinal": "2", "children": [
                {"type": "stycke", "id": "K1P2S1", "text": ["Ett."]},
                {"type": "stycke", "id": "K1P2S2", "text": ["Två."]}]}]}]}))
    citer = tmp_path / "citer.json"
    cited = ["K1", "K1P1", "K1P1S1", "K1P1S1N1", "K1P1S1N2", "K1P1S2",
             "K1P2", "K1P2S1", "K1P2S2"]
    citer.write_text(json.dumps({
        "uri": "https://lagen.nu/dom/NJA_2000_s_1", "court": "HDO",
        "referat": ["NJA 2000 s. 1"], "metadata": {},
        "structure": [{"type": "stycke", "id": "p1", "text": [
            {"predicate": "dcterms:references", "text": a,
             "uri": "https://lagen.nu/2020:100#" + a} for a in cited]}]}))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "dv", [citer])
    site = page.Site.from_catalog(catalog.connect(db))
    html = sfs_render.render(json.loads(law.read_text()), site)
    ids = set(re.findall(r'data-rail="([^"]+)"', html))
    # every citation above reached *some* panel: none was silently dropped
    assert set(_island(html)) == ids
    # and no unit that opens another carries a marker of its own -- a first
    # stycke, or the first punkt of one, is always folded into what it opens.
    # The chain matters: a paragraf's first punkt is *two* hops down ("S1N1"),
    # and its stycke is folded away, so testing one hop below each marker would
    # never reach it -- which is exactly the regression this guards.
    assert not ids & {i + suffix for i in ids
                      for suffix in ("S1", "N1", "S1N1")}
    # the containers keep their own markers even though marked units sit inside
    assert {"K1", "K1P1", "K1P2"} <= ids
    assert "K1P1S1" not in ids and "K1P1S1N1" not in ids and "K1P2S1" not in ids


def test_inbound_uses_descriptive_short_name(tmp_path):
    # I1: a citing SFS appears in the inbound panel by its short descriptive name
    # ("räntelagen"), not its full official title ("Räntelag (1975:635)").
    db = str(tmp_path / "catalog.sqlite")
    target = tmp_path / "target.json"
    target.write_text(json.dumps({
        "uri": "https://lagen.nu/2020:100",
        "metadata": {"properties": {"dcterms:title": "Måltestlag (2020:100)"}},
        "structure": [{"type": "paragraf", "id": "P1", "ordinal": "1"}]}))
    citer = tmp_path / "citer.json"     # 1975:635 == räntelagen in namedlaws.json
    citer.write_text(json.dumps({
        "uri": "https://lagen.nu/1975:635",
        "metadata": {"properties": {"dcterms:title": "Räntelag (1975:635)"}},
        "structure": [{"type": "paragraf", "id": "P9", "ordinal": "9", "children": [
            {"type": "stycke", "id": "P9S1", "text": [
                "jämför ", {"predicate": "dcterms:references", "text": "1 §",
                            "uri": "https://lagen.nu/2020:100#P1"}, "."]}]}]}))
    catalog.rebuild(db, "sfs", [target, citer])
    con = catalog.connect(db)
    assert con.execute("SELECT descriptive FROM documents WHERE uri = ?",
                       ("https://lagen.nu/1975:635",)).fetchone()[0] == "räntelagen"
    site = page.Site.from_catalog(con)
    target_art = json.loads(target.read_text())
    panel = _island(sfs_render.render(target_art, site))["P1"]
    # a single pinpoint makes the citer one link, name and place together (S3)
    assert ">räntelagen 9 § 1 st<" in panel             # the descriptive short name
    assert "Räntelag (1975:635)" not in panel           # not the full official title


# --- collapsed inbound panel + own-förarbeten section --------------------

def test_forarbete_pinpoint_maps_anchor_to_human_form():
    # (pinpoint, the anchor it links to)
    assert page.forarbete_pinpoint("a14.3") == ("avsnitt 14.3", "a14.3")
    assert page.forarbete_pinpoint("a1-17") == ("avsnitt 1", "a1-17")  # clash dropped
    assert page.forarbete_pinpoint("sid39") == ("s. 39", "sid39")
    assert page.forarbete_pinpoint("sec7") == ("", "sec7")   # generated, no number


def test_citer_name_prefers_full_title_by_kind():
    # a förarbete carries its full title on its number; a lagrådsremiss by title
    # alone; an sfs/dv citer already stores a human title
    assert page.citer_name("forarbete", "prop", "Prop. 2025/26:116",
                             "En ny funktion") == "Prop. 2025/26:116: En ny funktion"
    assert page.citer_name("forarbete", "lr", "Lr 1", "En ny lag") \
        == "Lagrådsremiss: En ny lag"
    assert page.citer_name("sfs", "law", "SFS 2010:800",
                             "Skollag (2010:800)") == "Skollag (2010:800)"


def test_citer_line_collapses_pinpoints_and_caps_at_five():
    # one line per document: full-title name + up to five avsnitt (shared category
    # word written once, each number its own link), then " m.fl." beyond five
    row = ("https://lagen.nu/prop/2025/26:123", "Prop. 2025/26:123",
           "Explosiva varor", "forarbete", "prop", "2025-01-01",
           "a18.4.1@,a15.2@,a16.7@,a2@,a9@,a11@",  # six avsnitt, out of order
           "Prop. 2025/26:123", None)              # descriptive, no source_url
    li = page._citer_line(row)
    assert 'href="/prop/2025/26:123">Prop. 2025/26:123: Explosiva varor</a>' in li
    assert "avsnitt <a" in li                             # category word once
    assert li.index("2</a>") < li.index("9</a>") < li.index("15.2</a>")  # natural sort
    assert li.endswith(" m.fl.</li>")                     # >5 -> m.fl.
    assert 'href="/prop/2025/26:123#a15.2">15.2</a>' in li


def test_citer_line_with_one_pinpoint_is_a_single_link():
    # S3: a lone pinpoint completes the citation, so name and place are one
    # anchor landing on the pinpoint -- not a link to the document beside a link
    # to the stycke, which offers a choice the reader has no basis to make
    li = page._citer_line(
        ("https://lagen.nu/2009:1464", "SFS 2009:1464",
         "Förordning med instruktion för Statens jordbruksverk", "sfs",
         "forordning", "2009-12-01", "P22S2@",
         "Förordning med instruktion för Statens jordbruksverk", None))
    assert li == ('<li><a href="/2009:1464#P22S2">Förordning med instruktion '
                  'för Statens jordbruksverk 22 § 2 st</a></li>')
    # a förarbete locator is an aside on where in the document it sits, so it
    # takes a comma where a statute designator reads on without one
    li = page._citer_line(
        ("https://lagen.nu/prop/2016/17:156", "Prop. 2016/17:156",
         "En skyldighet att erbjuda lovskola", "forarbete", "prop",
         "2017-01-01", "a6.7@39", "Prop. 2016/17:156", None))
    assert "En skyldighet att erbjuda lovskola, avsnitt 6.7</a>" in li


def test_citer_line_keeps_the_local_link_when_source_url_is_set():
    # the catalog records a publisher page for nearly every document (sfs,
    # forarbete, eurlex, ...). Only a style marked `external` may divert the
    # line off-site; every other citer keeps linking its page here.
    li = page._citer_line(
        ("https://lagen.nu/2009:1464", "SFS 2009:1464",
         "Förordning med instruktion för Statens jordbruksverk", "sfs",
         "forordning", "2009-12-01", "P22S2@",
         "Förordning med instruktion för Statens jordbruksverk",
         "https://svenskforfattningssamling.se/doc/20091464.html"))
    assert 'href="/2009:1464#P22S2"' in li
    assert "svenskforfattningssamling" not in li


def test_forarbete_pinpoint_falls_back_to_the_printed_page():
    # S4: a generated "secN" anchor is a heading with no section number, so
    # there is no avsnitt to name -- the page the citation sits on is how a
    # reader would cite it anyway. Nothing citable at all names the doc alone.
    assert page.forarbete_pinpoint("a14.3", 39) == ("avsnitt 14.3", "a14.3")
    assert page.forarbete_pinpoint("sid39") == ("s. 39", "sid39")
    # the page is a real anchor on the rendered page, so it is also the target
    assert page.forarbete_pinpoint("sec17", 39) == ("s. 39", "sid39")
    assert page.forarbete_pinpoint("sec17") == ("", "sec17")
    li = page._citer_line(
        ("https://lagen.nu/prop/2016/17:156", "Prop. 2016/17:156",
         "En skyldighet att erbjuda lovskola", "forarbete", "prop",
         "2017-01-01", "sec17@39", "Prop. 2016/17:156", None))
    assert 'href="/prop/2016/17:156#sid39">' in li     # the page's own anchor
    assert "En skyldighet att erbjuda lovskola, s. 39</a>" in li


def test_collect_links_carries_the_enclosing_page(tmp_path):
    # S4: the page travels with the edge, so an inbound line can say "s. 45" for
    # an anchor with no citable designator of its own
    out = []
    catalog_rows.collect_links(
        [{"type": "avsnitt", "id": "a6", "page": 37, "children": [
            {"type": "avsnitt", "id": "sec17", "children": [
                {"type": "stycke", "page": 39, "text": [
                    {"predicate": "dcterms:references", "text": "6 §",
                     "uri": "https://lagen.nu/1975:635#P6"}]}]}]}],
        None, None, out)
    assert out[0][0] == "sec17" and out[0][1] == 39


FORARB_LAW = {
    "uri": "https://lagen.nu/2020:100",
    "metadata": {"properties": {"dcterms:title": "Testlag (2020:100)"}},
    "amendments": [
        {"forarbeten": ["Prop. 2019/20:5", "SOU 2018:9", "Bet. 2019/20:XX1"]},
        {"forarbeten": ["Prop. 2021/22:7"]},
    ],
    "structure": [{"type": "paragraf", "id": "P1", "ordinal": "1", "children": [
        {"type": "stycke", "id": "P1S1", "text": ["Text."]}]}],
}


def _citer(uri, ident, title, dt, anchors):
    """A förarbete artifact citing the whole Testlag from each of `anchors`."""
    return {"uri": uri, "doctype": "prop" if "prop" in uri else "sou",
            "identifier": ident, "title": title, "date": dt,
            "structure": [{"type": "avsnitt", "id": a, "children": [
                {"type": "stycke", "text": [
                    "se ", {"predicate": "dcterms:references", "text": "lagen",
                            "uri": "https://lagen.nu/2020:100"}, "."]}]}
                for a in anchors]}


def build_forarb_catalog(tmp_path):
    db = str(tmp_path / "catalog.sqlite")
    files = {
        "law": FORARB_LAW,
        # own preparatory works (in the register): a prop + a SOU, both citing the law
        "propown": _citer("https://lagen.nu/prop/2019/20:5", "Prop. 2019/20:5",
                          "Ursprungspropositionen", "2020-02-01", ["a5.2", "a5.3"]),
        "souown": _citer("https://lagen.nu/sou/2018:9", "SOU 2018:9",
                         "Utredningen", "2018-06-01", ["a3.1"]),
        # a later, unrelated prop citing the law -- stays in the panel
        "propother": _citer("https://lagen.nu/prop/2023/24:9", "Prop. 2023/24:9",
                            "Senare proposition", "2024-03-01", ["a1.1"]),
    }
    for name, art in files.items():
        (tmp_path / (name + ".json")).write_text(json.dumps(art))
    catalog.rebuild(db, "sfs", [tmp_path / "law.json"])
    catalog.rebuild(db, "forarbete", [tmp_path / f for f in
                                      ("propown.json", "souown.json", "propother.json")])
    return catalog.connect(db)


def test_inbound_collapsed_aggregates_pinpoints_and_excludes(tmp_path):
    con = build_forarb_catalog(tmp_path)
    uri = "https://lagen.nu/2020:100"
    rows = catalog.inbound_collapsed(con, [uri])
    # one row per citing document (the two-avsnitt prop is a single row)
    by_uri = {r[0]: r for r in rows}
    # each anchor travels as "id@page"; these props carry no page
    assert set(anchor for anchor in by_uri
               ["https://lagen.nu/prop/2019/20:5"][6].split(",")) == {"a5.2@",
                                                                     "a5.3@"}
    # excluding the law's own förarbeten drops them, keeps the unrelated prop
    kept = catalog.inbound_collapsed(con, [uri], exclude_from={
        "https://lagen.nu/prop/2019/20:5", "https://lagen.nu/sou/2018:9"})
    assert [r[0] for r in kept] == ["https://lagen.nu/prop/2023/24:9"]


def test_forarbeten_section_lists_own_works_and_excludes_from_panel(tmp_path):
    site = page.Site.from_catalog(build_forarb_catalog(tmp_path))
    section, own = sfs_render.forarbeten_section(site, FORARB_LAW)
    # hosted own works link under their full-title label
    assert "Prop. 2019/20:5: Ursprungspropositionen" in section
    assert "SOU 2018:9: Utredningen" in section
    # bet./rskr. are dropped from the display (T2), but hosted own works still
    # populate `own` so they don't reappear in the citation panel below
    assert "Bet. 2019/20:XX1" not in section
    assert own == {"https://lagen.nu/prop/2019/20:5", "https://lagen.nu/sou/2018:9"}
    # the citation panel below excludes them; only the unrelated prop remains
    panel = page.render_rail_sections(
        page.document_inbound(site, "https://lagen.nu/2020:100", own))
    assert "Prop. 2023/24:9: Senare proposition" in panel
    assert "Prop. 2019/20:5" not in panel and "SOU 2018:9" not in panel


def test_forarbeten_section_top_billed_above_citation_panel(tmp_path):
    site = page.Site.from_catalog(build_forarb_catalog(tmp_path))
    html = sfs_render.render(FORARB_LAW, site)
    # the act's own preparatory works read in the column; everything that merely
    # cites the act is rail context, so the column carries no citation panel (S5)
    assert '<section class="forarbeten">' in html
    assert "Prop. 2023/24:9" not in html[:html.index('id="lagen-context"')]


def _law_amended_by(uri, title, sfsnr, andrar, paragraf_uris, prop_ident,
                    extra_amendment=None):
    """A minimal SFS artifact: one grundförfattning row (no Omfattning), then
    one change act citing `prop_ident` with the given Omfattning breakdown."""
    amendments = [{"properties": {"dcterms:identifier": "SFS " + uri.rsplit("/", 1)[-1]}}]
    if extra_amendment:
        amendments.append(extra_amendment)
    amendments.append({
        "forarbeten": [prop_ident],
        "properties": {"dcterms:identifier": "SFS " + sfsnr, "rpubl:andrar": andrar,
                       "rpubl:ersatter": paragraf_uris}})
    return {"uri": uri, "metadata": {"properties": {"dcterms:title": title}},
            "amendments": amendments}


def test_forarbeten_section_drops_a_same_prop_follow_up_change(tmp_path):
    # one prop substantially amends "huvudlagen" (3 paragrafs) and only
    # tangentially touches "bilagen" (1 paragraf) as a follow-up
    huvudlagen = _law_amended_by(
        "https://lagen.nu/2020:301", "Huvudlagen (2020:301)", "2022:1",
        "ändr. 1, 2, 3 §§", ["https://lagen.nu/2020:301#P1",
                             "https://lagen.nu/2020:301#P2",
                             "https://lagen.nu/2020:301#P3"],
        "Prop. 2021/22:50")
    bilagen = _law_amended_by(
        "https://lagen.nu/2020:302", "Bilagen (2020:302)", "2022:2",
        "ändr. 5 §", ["https://lagen.nu/2020:302#P5"], "Prop. 2021/22:50")
    # cites both laws it amended, so the demoted bilagen link is a genuine
    # citation edge -- not just an entry in `amendments`
    prop = {"uri": "https://lagen.nu/prop/2021/22:50", "doctype": "prop",
           "identifier": "Prop. 2021/22:50", "title": "Den stora reformen",
           "date": "2022-01-01",
           "structure": [{"type": "avsnitt", "id": "a1.1", "children": [
               {"type": "stycke", "text": [
                   "se ", {"predicate": "dcterms:references", "text": "huvudlagen",
                           "uri": "https://lagen.nu/2020:301"}, " och ",
                   {"predicate": "dcterms:references", "text": "bilagen",
                    "uri": "https://lagen.nu/2020:302"}, "."]}]}]}

    db = str(tmp_path / "catalog.sqlite")
    for name, art in (("huvudlagen", huvudlagen), ("bilagen", bilagen)):
        (tmp_path / (name + ".json")).write_text(json.dumps(art))
    (tmp_path / "prop.json").write_text(json.dumps(prop))
    catalog.rebuild(db, "sfs", [tmp_path / "huvudlagen.json", tmp_path / "bilagen.json"])
    catalog.rebuild(db, "forarbete", [tmp_path / "prop.json"])
    con = catalog.connect(db)
    assert resolve_omfattning(con) == 1

    site = page.Site.from_catalog(con)
    huvud_section, huvud_own = sfs_render.forarbeten_section(site, huvudlagen)
    bilaga_section, bilaga_own = sfs_render.forarbeten_section(site, bilagen)
    assert "Prop. 2021/22:50" in huvud_section
    assert "Prop. 2021/22:50" not in bilaga_section
    # huvudlagen: shown here, so excluded from its own citation panel below
    assert huvud_own == {"https://lagen.nu/prop/2021/22:50"}
    # bilagen: demoted, not in own_uris -- a real citation, so it must still
    # surface in the generic citation panel rather than vanishing outright
    assert bilaga_own == set()
    panel = page.render_rail_sections(
        page.document_inbound(site, "https://lagen.nu/2020:302", bilaga_own))
    assert "Prop. 2021/22:50" in panel


def test_forarbeten_section_keeps_a_single_law_props_own_small_change(tmp_path):
    # a prop that amended only this one law is always its own preparatory
    # work, however small the change -- there is no sibling to compare against
    law = _law_amended_by(
        "https://lagen.nu/2020:303", "Enslagen (2020:303)", "2022:3",
        "ändr. 1 §", ["https://lagen.nu/2020:303#P1"], "Prop. 2021/22:60")
    prop = _citer("https://lagen.nu/prop/2021/22:60", "Prop. 2021/22:60",
                  "Den lilla justeringen", "2022-02-01", ["a1.1"])

    db = str(tmp_path / "catalog.sqlite")
    (tmp_path / "law.json").write_text(json.dumps(law))
    (tmp_path / "prop.json").write_text(json.dumps(prop))
    catalog.rebuild(db, "sfs", [tmp_path / "law.json"])
    catalog.rebuild(db, "forarbete", [tmp_path / "prop.json"])
    con = catalog.connect(db)
    resolve_omfattning(con)

    site = page.Site.from_catalog(con)
    section, _ = sfs_render.forarbeten_section(site, law)
    assert "Prop. 2021/22:60" in section


def test_forarbeten_section_keeps_the_creating_prop_despite_follow_ups_elsewhere(tmp_path):
    # the same prop both creates "nyalagen" outright (no Omfattning on that
    # row -- nothing to compare a creation against) and substantially amends
    # "huvudlagen" elsewhere: the creating law must still show its own prop
    nyalagen = {"uri": "https://lagen.nu/2020:304",
               "metadata": {"properties": {"dcterms:title": "Nyalagen (2020:304)"}},
               "amendments": [{"forarbeten": ["Prop. 2021/22:70"],
                               "properties": {"dcterms:identifier": "SFS 2020:304"}}]}
    huvudlagen = _law_amended_by(
        "https://lagen.nu/2020:305", "Huvudlagen (2020:305)", "2022:4",
        "ändr. 1, 2, 3 §§", ["https://lagen.nu/2020:305#P1",
                             "https://lagen.nu/2020:305#P2",
                             "https://lagen.nu/2020:305#P3"],
        "Prop. 2021/22:70")
    prop = _citer("https://lagen.nu/prop/2021/22:70", "Prop. 2021/22:70",
                  "Den nya lagen, med följdändring", "2022-03-01", ["a1.1"])

    db = str(tmp_path / "catalog.sqlite")
    for name, art in (("nyalagen", nyalagen), ("huvudlagen", huvudlagen)):
        (tmp_path / (name + ".json")).write_text(json.dumps(art))
    (tmp_path / "prop.json").write_text(json.dumps(prop))
    catalog.rebuild(db, "sfs", [tmp_path / "nyalagen.json", tmp_path / "huvudlagen.json"])
    catalog.rebuild(db, "forarbete", [tmp_path / "prop.json"])
    con = catalog.connect(db)
    resolve_omfattning(con)

    site = page.Site.from_catalog(con)
    section, _ = sfs_render.forarbeten_section(site, nyalagen)
    assert "Prop. 2021/22:70" in section


def test_forarbeten_section_names_the_preceding_sou(tmp_path):
    law_uri = "https://lagen.nu/2020:306"
    law = _law_amended_by(
        law_uri, "Sourlagen (2020:306)", "2022:5",
        "ändr. 1 §", ["https://lagen.nu/2020:306#P1"], "Prop. 2021/22:80")
    prop = _citer("https://lagen.nu/prop/2021/22:80", "Prop. 2021/22:80",
                  "Förslaget", "2022-04-01", ["a1.1"])
    prop["beredning"] = {"identifier": "SOU 2020:44",
                         "uri": "https://lagen.nu/sou/2020:44"}
    # the SOU also cites the law directly (the ordinary case: an utredning
    # quotes/discusses the exact provisions it proposes to change) -- must not
    # then double-list, once here and again in the generic citation panel
    sou = {"uri": "https://lagen.nu/sou/2020:44", "doctype": "sou",
          "identifier": "SOU 2020:44", "title": "Utredningens betänkande",
          "date": "2020-09-01",
          "structure": [{"type": "avsnitt", "id": "a2.1", "children": [
              {"type": "stycke", "text": [
                  "se ", {"predicate": "dcterms:references", "text": "lagen",
                          "uri": law_uri}, "."]}]}]}

    db = str(tmp_path / "catalog.sqlite")
    (tmp_path / "law.json").write_text(json.dumps(law))
    (tmp_path / "prop.json").write_text(json.dumps(prop))
    (tmp_path / "sou.json").write_text(json.dumps(sou))
    catalog.rebuild(db, "sfs", [tmp_path / "law.json"])
    catalog.rebuild(db, "forarbete", [tmp_path / "prop.json", tmp_path / "sou.json"])
    con = catalog.connect(db)
    resolve_omfattning(con)

    site = page.Site.from_catalog(con)
    section, own = sfs_render.forarbeten_section(site, law)
    assert ('<a href="/prop/2021/22:80">Prop. 2021/22:80: Förslaget</a> '
           '(<a href="/sou/2020:44">SOU 2020:44</a>)') in section
    # the SOU is shown here, so it must be excluded from the citation panel
    # below rather than appearing a second time as its own inbound row
    assert own == {"https://lagen.nu/prop/2021/22:80", "https://lagen.nu/sou/2020:44"}
    panel = page.render_rail_sections(page.document_inbound(site, law_uri, own))
    assert "SOU 2020:44" not in panel


def test_inbound_panel_overflow_is_expandable(tmp_path, monkeypatch):
    # citers past PANEL_CAP go behind a <details> "+N fler" disclosure (no JS)
    monkeypatch.setattr(page, "PANEL_CAP", 1)
    site = page.Site.from_catalog(build_forarb_catalog(tmp_path))
    panel = page.render_rail_sections(
        page.document_inbound(site, "https://lagen.nu/2020:100"))
    # three förarbete citers, one shown, the other two disclosed
    assert '<details class="more"><summary>+2 fler</summary>' in panel


def test_forarbete_inbound_sorted_by_kind_then_date(tmp_path):
    # in the citation panel förarbeten order prop→sou, each block oldest-first:
    # the document_date column (populated at relate) drives the chronology
    site = page.Site.from_catalog(build_forarb_catalog(tmp_path))
    panel = page.render_rail_sections(
        page.document_inbound(site, "https://lagen.nu/2020:100"))
    order = [panel.index("Prop. 2019/20:5"),   # prop, 2020-02
             panel.index("Prop. 2023/24:9"),   # prop, 2024-03 (later)
             panel.index("SOU 2018:9")]         # sou after every prop, despite 2018
    assert order == sorted(order)


# --- förarbete genomför-direktiv references -------------------------------

# a proposition whose författningskommentar transposes a directive article,
# and the EU directive it points at (article 21 is a citation target).
PROP = {
    "uri": "https://lagen.nu/prop/2023/24:1",
    "doctype": "prop", "identifier": "Prop. 2023/24:1", "title": "Cybersäkerhetslag",
    "structure": [
        {"type": "avsnitt", "id": "sec1", "level": 1, "page": 100,
         "text": ["Författningskommentar"], "children": [
            {"type": "stycke", "page": 100,
             "text": ["Paragrafen genomför artikel 21."]}]},
    ],
    "implements": [{
        "predicate": "rpubl:genomforDirektiv",
        "directive": "https://lagen.nu/celex/32022L2555",
        "articles": ["21"], "pinpoints": ["21.1", "21.2"],
        "uris": ["https://lagen.nu/celex/32022L2555#21"],
        "partial": False, "law": "Cybersäkerhetslag", "chapter": "2",
        "paragraf": "1", "page": 100,
        "sentence": "Paragrafen genomför artikel 21.1-21.2 i NIS 2-direktivet"}],
}
DIRECTIVE = {
    "uri": "https://lagen.nu/celex/32022L2555",
    "celex": "32022L2555", "doctype": "directive", "title": "NIS 2-direktivet",
    "structure": [{"type": "article", "id": "21", "num": "21",
                   "text": ["Riskhanteringsåtgärder"], "children": []}],
}


def build_eu_catalog(tmp_path):
    db = str(tmp_path / "catalog.sqlite")
    prop = tmp_path / "prop.json"
    prop.write_text(json.dumps(PROP))
    direc = tmp_path / "dir.json"
    direc.write_text(json.dumps(DIRECTIVE))
    catalog.rebuild(db, "forarbete", [prop])
    catalog.rebuild(db, "eurlex", [direc])
    return catalog.connect(db)


def test_implements_links_emits_genomfor_edges():
    # one edge per transposed article, anchored to the förarbete page (#sid{N})
    # and carrying that printed page as the citation's own (S4)
    assert catalog_rows.implements_links(PROP) == [
        ("sid100", 100,
         {"uri": "https://lagen.nu/celex/32022L2555#21",
          "predicate": "rpubl:genomforDirektiv",
          "text": "Paragrafen genomför artikel 21.1-21.2 i NIS 2-direktivet"})]


def test_genomfor_edge_is_inbound_on_directive_article(tmp_path):
    # the killer feature for EU law: the directive article shows which Swedish
    # förarbete implements it, pinpointed to the page of the statement
    con = build_eu_catalog(tmp_path)
    assert catalog.inbound(con, "https://lagen.nu/celex/32022L2555#21") == [
        ("https://lagen.nu/prop/2023/24:1", "sid100",
         "Prop. 2023/24:1", "Cybersäkerhetslag", "forarbete")]


def test_prop_page_renders_genomforande_panel(tmp_path):
    site = page.Site.from_catalog(build_eu_catalog(tmp_path))
    html = forarbete_render.render(PROP, site)
    assert "Genomför EU-direktiv" in html
    assert "2 kap. 1 § genomför artikel 21.1, 21.2" in html
    # links to the directive's article on our EU page (we host it)
    assert 'href="/celex/32022L2555#21"' in html


def test_directive_article_shows_implementing_forarbete(tmp_path):
    site = page.Site.from_catalog(build_eu_catalog(tmp_path))
    html = eurlex_render.render(DIRECTIVE, site)
    # article 21's rail panel shows the implementing förarbete
    panel = _island(html)["21"]
    assert 'data-sec="forarbete" data-label="Förarbeten"' in panel
    # the collapsed citer line carries the förarbete's full-title label and, being
    # the only pinpoint, links name and page ("s. 100") as one anchor (S3)
    assert 'href="/prop/2023/24:1#sid100">'
    assert "Prop. 2023/24:1: Cybersäkerhetslag, s. 100</a>" in panel


def test_genomforande_panel_absent_without_implements(tmp_path):
    site = page.Site.from_catalog(build_eu_catalog(tmp_path))
    html = forarbete_render.render({"uri": "https://lagen.nu/prop/x", "doctype": "prop",
                                    "identifier": "Prop. X", "body": []}, site)
    assert "Genomför EU-direktiv" not in html
    # regression (type->doctype rename): the Typ meta row reads the doctype key;
    # a missed consumer made _meta_dl silently drop the row, with no failure
    assert "Typ" in html and "Proposition" in html


# --- genomför-direktiv pinned to SFS paragrafs ----------------------------

DIR = "https://lagen.nu/celex/32022L2555"


def _impl(law, chapter, paragraf, pinpoint, partial=False):
    return {"predicate": "rpubl:genomforDirektiv", "directive": DIR,
            "articles": ["21"], "pinpoints": [pinpoint], "uris": [DIR + "#21"],
            "partial": partial, "law": law, "chapter": chapter,
            "paragraf": paragraf, "page": 50, "sentence": "genomför artikel 21"}


# one proposition exercising all three resolution paths
PROP_PIN = {
    "uri": "https://lagen.nu/prop/2021/22:9", "doctype": "prop",
    "identifier": "Prop. 2021/22:9", "date": "2021-10-01",
    "body": [{"type": "rubrik", "level": 1, "page": 50,
              "text": ["Författningskommentar"]}],
    "implements": [
        _impl("5.1 Förslaget till lag om ändring i testlagen (1999:100)",
              None, "3", "21.1"),                    # Case 1: amending (SFS in rubrik)
        _impl("5.2 Förslaget till cybersäkerhetslag", "2", "1", "21.2", True),  # Case 2 unique
        _impl("5.3 Förslaget till konsumentköplag", None, "4", "21.3"),  # Case 2 tie-break
    ],
    # the per-paragraf FK commentary layer (forarbete.fk), resolved by the
    # same law paths: an amending-law entry, a combined-designator entry on a
    # chaptered new law, and a law-level entry (no designators -> anchor '')
    "kommentarer": [
        {"law": "5.1 Förslaget till lag om ändring i testlagen (1999:100)",
         "chapter": None, "paragrafer": ["3"], "page": 51,
         "kommentar": "Paragrafen ändras så att kraven skärps."},
        {"law": "5.2 Förslaget till cybersäkerhetslag",
         "chapter": "2", "paragrafer": ["1"], "page": 52,
         "kommentar": "Paragrafen är ny och genomför direktivet."},
        {"law": "5.1 Förslaget till lag om ändring i testlagen (1999:100)",
         "chapter": None, "paragrafer": [], "page": 53,
         "kommentar": "De ändringar som föreslås i lagen är följdändringar."},
    ],
}


def _sfs_art(uri, title, ikraft):
    return {"uri": uri, "metadata": {"properties": {
        "dcterms:title": title, "rpubl:ikrafttradandedatum": ikraft}},
        "structure": [
            {"type": "paragraf", "id": "P3", "ordinal": "3", "children": []},
            {"type": "paragraf", "id": "P4", "ordinal": "4", "children": []},
            {"type": "kapitel", "id": "K2", "ordinal": "2", "children": [
                {"type": "paragraf", "id": "K2P1", "ordinal": "1", "children": []}]}]}


SFS_LAWS = [
    _sfs_art("https://lagen.nu/1999:100", "Testlag (1999:100)", "2000-01-01"),
    _sfs_art("https://lagen.nu/2021:500", "Cybersäkerhetslag (2021:500)", "2022-01-01"),
    # konsumentköplag: an older retired law and the new one replacing it
    _sfs_art("https://lagen.nu/1990:932", "Konsumentköplag (1990:932)", "1991-01-01"),
    _sfs_art("https://lagen.nu/2022:260", "Konsumentköplag (2022:260)", "2022-06-01"),
]


def _primed_margin(site, sfs_uri, anchor):
    # the renderer primes the memo in render_sfs (with the consolidation's
    # live anchors); a direct margin call primes it the same way
    site.caselaw_memo[sfs_uri] = catalog.caselaw_anchored(site.con, sfs_uri)
    return page.render_rail_sections(
        margins.eu_caselaw_margin(site, sfs_uri, anchor))


def build_pin_catalog(tmp_path, extra_eurlex=()):
    from ferenda.forarbete import fk, genomforande
    db = str(tmp_path / "catalog.sqlite")
    prop = tmp_path / "prop.json"
    prop.write_text(json.dumps(PROP_PIN))
    sfs_paths = []
    for art in SFS_LAWS:
        p = tmp_path / (catalog.local(art["uri"]).replace(":", "_") + ".json")
        p.write_text(json.dumps(art))
        sfs_paths.append(p)
    eu_paths = []
    for i, art in enumerate((DIRECTIVE, *extra_eurlex)):
        p = tmp_path / ("eu%d.json" % i)
        p.write_text(json.dumps(art))
        eu_paths.append(p)
    catalog.rebuild(db, "forarbete", [prop])
    catalog.rebuild(db, "sfs", sfs_paths)
    catalog.rebuild(db, "eurlex", eu_paths)
    con = catalog.connect(db)
    genomforande.resolve(con)
    fk.resolve(con)
    return con


def test_norm_title_drops_sfs_number():
    assert catalog.norm_title("Lag (2015:671) om alternativ tvistlösning") \
        == catalog.norm_title("lag om alternativ tvistlösning")


def test_genomfor_resolves_all_three_paths(tmp_path):
    con = build_pin_catalog(tmp_path)
    pins = {(s, a): (d, art) for s, a, d, art, *_ in con.execute(
        "SELECT sfs_uri, sfs_anchor, directive, article FROM genomforande")}
    # Case 1: amending -> SFS number straight from the rubrik, fragment P3
    assert ("https://lagen.nu/1999:100", "P3") in pins
    # Case 2 unique: new law matched by title; chaptered fragment K2P1
    assert ("https://lagen.nu/2021:500", "K2P1") in pins
    # Case 2 tie-break: the new konsumentköplag (ikraft after the prop), not the old
    assert ("https://lagen.nu/2022:260", "P4") in pins
    assert not any(s == "https://lagen.nu/1990:932" for s, a in pins)


def test_genomfor_partial_flag_preserved(tmp_path):
    con = build_pin_catalog(tmp_path)
    rows = catalog.genomfor_for(con, "https://lagen.nu/2021:500", "K2P1")
    assert rows and rows[0][5] == 1   # partial


def test_scoped_site_matches_full_for_target(tmp_path):
    # a Site built for specific target uris (the `only`-scoped generate) must
    # carry exactly the full build's cross-content for those hosts -- the rails
    # render from it AND site_cross_digests signs the page from it, so any
    # divergence would either drop rail content or flip the page's freshness.
    # The scoping itself must also be real: the other statute's FK rows stay out.
    uri = "https://lagen.nu/2021:500"
    con = build_pin_catalog(tmp_path)
    full = page.Site.from_catalog(con)
    scoped = page.Site.from_catalog(con, target_uris=[uri])
    assert {k: v for k, v in full.fk.items() if k[0] == uri} \
        == {k: v for k, v in scoped.fk.items()}     # this statute: identical
    assert any(k[0] != uri for k in full.fk)        # the fixture has other hosts
    assert page.site_cross_digests(scoped).get(uri) \
        == page.site_cross_digests(full).get(uri)


def test_paragraf_rail_shows_eu_caselaw_via_genomforande(tmp_path):
    # the acid test for the EU information architecture: an ECJ judgment citing
    # artikel 21 i direktivet appears in the rail of the statute paragraf that
    # transposes artikel 21 (2 kap. 1 § cybersäkerhetslagen here) -- while an
    # AG opinion citing the same article does not (an opinion is not practice)
    judgment = {
        "uri": "https://lagen.nu/celex/62020CJ0001",
        "celex": "62020CJ0001", "doctype": "judgment",
        "title": "Domstolens dom i mål C-1/20", "date": "2021-05-06",
        "structure": [{"type": "paragraph", "id": "p30", "text": [
            "Enligt ", {"predicate": "dcterms:references",
                        "text": "artikel 21", "uri": DIR + "#21"},
            " i direktivet gäller följande."], "children": []}]}
    opinion = {
        "uri": "https://lagen.nu/celex/62020CC0002",
        "celex": "62020CC0002", "doctype": "opinion",
        "title": "Förslag till avgörande i mål C-2/20", "date": "2021-01-01",
        "structure": [{"type": "paragraph", "id": "p5", "text": [
            {"predicate": "dcterms:references", "text": "artikel 21",
             "uri": DIR + "#21"}], "children": []}]}
    con = build_pin_catalog(tmp_path, extra_eurlex=(judgment, opinion))
    site = page.Site.from_catalog(con)
    margin = _primed_margin(site, "https://lagen.nu/2021:500", "K2P1")
    assert "EU-domstolens praxis" in margin
    assert "C-1/20" in margin or "62020CJ0001" in margin   # the judgment shows
    assert "om artikel 21" in margin                       # with its article
    assert "C-2/20" not in margin and "62020CC0002" not in margin  # no opinion
    # a paragraf with no genomförande rows renders no case-law section
    assert _primed_margin(site, "https://lagen.nu/2022:260", "P9") == ""


def test_paragraf_rail_joins_subarticle_pinpoints_not_prefixes(tmp_path):
    # a judgment on artikel 21.4 is practice on artikel 21: no paragraf claims
    # punkt 4, so it attaches to the article family's first claimant (K2P1,
    # the only one here; `catalog.caselaw_anchored` routes a claimed punkt to
    # its claiming paragraf -- see test_eurlex_correspond) -- while #210 is a
    # different article and must not leak in
    subarticle = {
        "uri": "https://lagen.nu/celex/62020CJ0003",
        "celex": "62020CJ0003", "doctype": "judgment",
        "title": "Domstolens dom i mål C-3/20", "date": "2021-05-06",
        "structure": [{"type": "paragraph", "id": "p12", "text": [
            {"predicate": "dcterms:references", "text": "artikel 21.4",
             "uri": DIR + "#21.4"}], "children": []}]}
    other_article = {
        "uri": "https://lagen.nu/celex/62020CJ0004",
        "celex": "62020CJ0004", "doctype": "judgment",
        "title": "Domstolens dom i mål C-4/20", "date": "2021-06-01",
        "structure": [{"type": "paragraph", "id": "p9", "text": [
            {"predicate": "dcterms:references", "text": "artikel 210",
             "uri": DIR + "#210"}], "children": []}]}
    con = build_pin_catalog(tmp_path, extra_eurlex=(subarticle, other_article))
    site = page.Site.from_catalog(con)
    margin = _primed_margin(site, "https://lagen.nu/2021:500", "K2P1")
    assert "62020CJ0003" in margin
    assert "62020CJ0004" not in margin


def test_paragraf_rail_renders_every_case_overflow_collapsed(tmp_path):
    # the rail used to publish only the first EU_CASELAW_CAP cases and drop the
    # rest behind a dead "+N till" line. Since the order is newest-first, that
    # silently omitted precisely the foundational judgments -- LOU 17 kap. has
    # 41 cases per paragraf and showed 5. Every case must be on the page; the
    # overflow only starts collapsed.
    judgments = tuple(
        {"uri": "https://lagen.nu/celex/62020CJ%04d" % n,
         "celex": "62020CJ%04d" % n, "doctype": "judgment",
         "title": "Domstolens dom i mål C-%d/20" % n,
         "date": "20%02d-05-06" % (10 + n),
         "structure": [{"type": "paragraph", "id": "p30", "text": [
             {"predicate": "dcterms:references", "text": "artikel 21",
              "uri": DIR + "#21"}], "children": []}]}
        for n in range(1, 9))                     # 8 cases, cap is 5
    con = build_pin_catalog(tmp_path, extra_eurlex=judgments)
    site = page.Site.from_catalog(con)
    margin = _primed_margin(site, "https://lagen.nu/2021:500", "K2P1")

    for n in range(1, 9):                         # every one is in the HTML
        assert "62020CJ%04d" % n in margin
    assert "<details class=\"more\">" in margin
    assert "+3 till" in margin                    # 8 - 5 collapsed
    # the oldest (C-1/20, 2011) sorts last, so it is inside the disclosure --
    # present rather than dropped, which is the whole point
    assert "62020CJ0001" in margin.split('<details class="more"')[1]


def test_statute_page_shows_genomfor_margin(tmp_path):
    con = build_pin_catalog(tmp_path)
    site = page.Site.from_catalog(con)
    html = sfs_render.render(SFS_LAWS[1], site)   # cybersäkerhetslag 2021:500
    # the genomför-direktiv block rides in the transposing paragraf's rail panel
    rail = "".join(_island(html).values())
    assert "Genomför EU-rätt" in rail
    assert 'href="/celex/32022L2555#21"' in rail
    assert "genomför delvis artikel 21.2" in rail
    assert "Prop. 2021/22:9" in rail              # provenance


def test_directive_article_inbound_shows_statute(tmp_path):
    con = build_pin_catalog(tmp_path)
    inbound = catalog.inbound(con, DIR + "#21")
    sources = {src for _u, _a, _l, _t, src in inbound}
    # the directive article is now cited by both the proposition and the statutes
    assert "forarbete" in sources and "sfs" in sources


# --- per-paragraf författningskommentar pinned to SFS paragrafs -----------

def test_fk_resolves_to_statute_anchors(tmp_path):
    con = build_pin_catalog(tmp_path)
    rows = {(s, a): text for s, a, _pu, _pl, _pd, _pg, text in
            catalog.fk_kommentar_all(con)}
    # amending law: SFS number from the rubrik, flat fragment
    assert rows[("https://lagen.nu/1999:100", "P3")].startswith(
        "Paragrafen ändras")
    # new law by title, chaptered fragment
    assert rows[("https://lagen.nu/2021:500", "K2P1")].startswith(
        "Paragrafen är ny")
    # a law-level entry (no designators) lands on anchor '' (the document rail)
    assert rows[("https://lagen.nu/1999:100", "")].startswith("De ändringar")
    # no FK edge in links: a prop's own FK is display, not a citation
    assert not con.execute("SELECT 1 FROM links WHERE predicate LIKE '%fk%'"
                           ).fetchall()


def test_statute_paragraf_rail_shows_fk_commentary(tmp_path):
    con = build_pin_catalog(tmp_path)
    site = page.Site.from_catalog(con)
    html = sfs_render.render(SFS_LAWS[1], site)   # cybersäkerhetslag 2021:500
    panel = _island(html)["K2P1"]
    assert "Författningskommentar" in panel
    assert "Paragrafen är ny och genomför direktivet." in panel
    # provenance links the prop's FK page pinpoint
    assert 'href="/prop/2021/22:9#sid52">Prop. 2021/22:9</a>' in panel


def test_law_level_fk_lands_on_document_rail(tmp_path):
    con = build_pin_catalog(tmp_path)
    site = page.Site.from_catalog(con)
    html = sfs_render.render(SFS_LAWS[0], site)   # testlagen 1999:100
    panel = _island(html)[""]
    assert "De ändringar som föreslås i lagen är följdändringar." in panel


def test_prop_page_highlights_fk_commentary_blocks(tmp_path):
    # blocks the FK extractor stamped `fk` render inside one fk-komm box per
    # run; quoted lagtext and ordinary prose stay outside
    con = build_pin_catalog(tmp_path)
    site = page.Site.from_catalog(con)
    art = {"uri": "https://lagen.nu/prop/2021/22:9", "doctype": "prop",
           "identifier": "Prop. 2021/22:9", "structure": [
               {"type": "rubrik", "level": 1, "text": ["16 Författningskommentar"]},
               {"type": "paragraf", "num": "1", "text": ["1 § Lagtext här."]},
               {"type": "stycke", "text": ["Paragrafen är ny."], "fk": 1},
               {"type": "stycke", "text": ["Övervägandena finns i avsnitt 5."],
                "fk": 1},
               {"type": "stycke", "text": ["Paragrafen ändras."], "fk": 2},
               {"type": "stycke", "text": ["2 § Mera lagtext."]}]}
    html = forarbete_render.render(art, site)
    # one box per entry: the two fk=1 blocks share a box, fk=2 gets its own
    assert html.count('<div class="fk-komm">') == 2
    boxed = html.split('<div class="fk-komm">')[1].split("</div>")[0]
    assert "Paragrafen är ny." in boxed
    assert "Övervägandena finns i avsnitt 5." in boxed
    assert "Paragrafen ändras." not in boxed
    assert "Mera lagtext" not in boxed


# --- EU act editorial layer: recital groups + article<->recital rail ------

# a small regulation: two grouped recitals, an article with a numbered paragraph
# and a lettered point, plus the .ann editorial layer linking them both ways
ACT = {
    "uri": "https://lagen.nu/celex/32099R0001", "celex": "32099R0001",
    "doctype": "regulation", "title": "Testförordning",
    "structure": [
        {"type": "recital", "num": "1", "text": ["Bakgrund."]},
        {"type": "recital", "num": "2", "text": ["Syfte."]},
        {"type": "article", "id": "4", "num": "4", "text": ["Artikel 4 – Skyldigheter"],
         "children": [
            {"type": "paragraph", "num": "1",
             "text": ["Datahållaren ska göra data tillgänglig."], "children": [
                {"type": "point", "num": "a", "text": ["på ett säkert sätt."]},
                # a point nested inside point a (a definition's own sub-list)
                {"type": "point", "num": "i", "depth": 2,
                 "text": ["i synnerhet krypterat."]},
                # a further stycke of the same paragraph
                {"type": "stycke", "num": "2",
                 "text": ["Detta gäller inte små företag."]}]}]},
    ],
}
LAYER = {
    "recitalGroups": [
        {"id": "rg", "label": "Bakgrund och syfte", "range": [1, 2],
         "articleRefs": ["4"]}],
    # deliberately the legacy parenthesised sub-article form, to prove the loader
    # normalises it to the canonical dotted grammar ("4(1)(a)" -> "4.1.a")
    "articleToRecitals": {"4": [1, 2], "4(1)": [1], "4(1)(a)": [2]},
}


def _render_act(monkeypatch, tmp_path):
    monkeypatch.setattr(eurlex_render, "_load_editorial",
                        lambda celex: eurlex_render.Editorial(LAYER))
    db = str(tmp_path / "catalog.sqlite")
    act = tmp_path / "act.json"
    act.write_text(json.dumps(ACT))
    catalog.rebuild(db, "eurlex", [act])
    return eurlex_render.render(ACT, page.Site.from_catalog(catalog.connect(db)))


def test_editorial_indexes_both_directions():
    ed = eurlex_render.Editorial(LAYER)
    assert ed.group_start[1]["label"] == "Bakgrund och syfte"
    assert ed.group_of[2]["id"] == "rg"
    # recital 2 is cited by article 4 (whole) and sub-point 4.1.a -> article {4}
    assert ed.recital_articles[2] == ["4"]
    assert ed.recitals_for("4.1.a") == [2]      # legacy "4(1)(a)" normalised on load


def test_subarticle_key_grammar():
    assert subarticle_key("paragraph", "1", "4", None) == "4.1"
    assert subarticle_key("point", "a", "4", "1") == "4.1.a"
    assert subarticle_key("point", "a", "4", None) == "4.a"
    assert subarticle_key("point", "ii", "1", "1", "f") == "1.1.f.ii"
    assert subarticle_key("paragraph", "1", None, None) is None


def test_act_page_indents_and_anchors_a_nested_point(monkeypatch, tmp_path):
    html = _render_act(monkeypatch, tmp_path)
    # a point directly under the paragraph, then one nested inside it: the nested
    # one hangs its anchor under its parent and steps its indent in by one graded
    # level (`sub2`; the step saturates at `sub4`, since points nest to seven)
    assert '<p id="4.1.a" class="point hang"' in html
    assert '<p id="4.1.a.i" class="point hang sub2"' in html
    # the graded classes and the stylesheet's rules are one pair: every class the
    # renderer can emit has a rule, and the deepest one saturates rather than
    # walking the text off the page
    css = (Path(page.__file__).parent / "assets" / "style.css").read_text()
    for depth in range(2, eurlex_render.SUB_INDENT_MAX + 1):
        assert "p.point.sub%d {" % depth in css
    assert "p.point.sub%d {" % (eurlex_render.SUB_INDENT_MAX + 1) not in css


def test_act_page_anchors_a_paragraph_and_its_stycken(monkeypatch, tmp_path):
    html = _render_act(monkeypatch, tmp_path)
    # "artikel 4.1" and "artikel 4.1 första stycket" name the same run of text but
    # are distinct citations, so the paragraph carries both ids -- its own on the
    # block, the first stycke's on the text (the SFS <p id="P2S1"> shape)
    assert '<p id="4.1" class="paragraph hang"' in html
    assert '<span id="4.1.S1">Datahållaren ska göra data tillgänglig.</span>' in html
    # a further stycke is its own block, anchored and unmarked (the act prints no
    # number beside it either)
    assert '<p id="4.1.S2" class="stycke">Detta gäller inte små företag.</p>' in html


def test_anchors_track_nesting_and_close_at_a_heading():
    a = Anchors()
    assert a.key("article", "1", "1") == "1"
    assert a.key("paragraph", "1") == "1.1"
    assert a.key("point", "e") == "1.1.e"
    # two sibling sub-lists under one paragraph both start at "i)": each nested
    # point hangs under its own parent, so the two do not collide on one id
    assert a.key("point", "i", None, 2) == "1.1.e.i"
    assert a.key("point", "ii", None, 2) == "1.1.e.ii"
    assert a.key("point", "f") == "1.1.f"
    assert a.key("point", "i", None, 2) == "1.1.f.i"
    # an annex heading ends the enacting terms: its own lettered list is not the
    # last article's points ("BILAGA I ... a)" must not anchor as "1.a")
    assert a.key("heading", None) is None
    assert a.key("point", "a") is None


def test_act_page_renders_recital_group_heading(monkeypatch, tmp_path):
    html = _render_act(monkeypatch, tmp_path)
    # a compact, subdued single-line editorial label (not a prominent heading)
    assert '<p id="rg" class="recital-group">' in html
    assert "Skäl 1–2:" in html and "<b>Bakgrund och syfte</b>" in html
    assert "(jfr art " in html and 'href="#4"' in html
    # recitals become anchorable targets and drive the rail
    assert '<p id="recital-1" class="recital hang" data-rail="recital-1">' in html


def test_act_rail_links_articles_and_subarticles_to_recitals(monkeypatch, tmp_path):
    html = _render_act(monkeypatch, tmp_path)
    island = _island(html)
    # article -> its recitals (forward)
    assert 'href="#recital-1"' in island["4"] and 'href="#recital-2"' in island["4"]
    # the sub-article paragraph and point each link to their own recitals
    # (dotted node ids -- the "4.1"/"4.1.a" grammar the renderer mints)
    assert island["4.1"] and 'href="#recital-1"' in island["4.1"]
    assert island["4.1.a"] and 'href="#recital-2"' in island["4.1.a"]
    # recital -> back to the articles it underpins, shown inline (no fold) as
    # a flat section; the thematic group is NOT repeated in the rail -- the
    # group heading inserted in the recital text already says it
    assert 'href="#4"' in island["recital-1"]
    assert "rail-sec-flat" in island["recital-1"]
    assert "Relevant artikel" in island["recital-1"]
    assert "Bakgrund och syfte" not in island["recital-1"]
    assert "<details" not in island["recital-1"]


def test_act_toc_has_preamble_section_with_group_titles(monkeypatch, tmp_path):
    html = _render_act(monkeypatch, tmp_path)
    nav = re.search(r'<nav class="toc">.*?</nav>', html, re.S)
    assert nav, "act page should have a TOC"
    nav = nav.group(0)
    # a "Preambel" parent listing the group titles (linked to each group anchor)
    assert ">Preambel</a>" in nav
    assert ">Bakgrund och syfte</a>" in nav and 'href="#rg"' in nav
    # just the titles -- no recital numbers, no "jfr art" article refs in the TOC
    assert "Skäl" not in nav and "jfr art" not in nav


# an act divided Kapitel > Avsnitt > Artikel, which is how the GDPR writes its
# chapters III, IV, VI and VII -- and how any EU act with a section level does
DIVIDED_ACT = {
    "uri": "https://lagen.nu/celex/32099R0002", "celex": "32099R0002",
    "doctype": "regulation", "title": "Indelad testförordning",
    "structure": [
        {"type": "heading", "level": 1, "label": "KAPITEL I",
         "text": ["Allmänna bestämmelser"], "children": [
             {"type": "article", "id": "1", "num": "1", "label": "Artikel 1",
              "text": ["Syfte"]}]},
        {"type": "heading", "level": 1, "label": "KAPITEL II",
         "text": ["Den registrerades rättigheter"], "children": [
             {"type": "heading", "level": 2, "label": "Avsnitt 1",
              "text": ["Insyn och villkor"], "children": [
                  {"type": "article", "id": "2", "num": "2",
                   "label": "Artikel 2", "text": ["Insyn"]}]},
             {"type": "heading", "level": 2, "label": "Avsnitt 2",
              "text": ["Rättelse"], "children": [
                  {"type": "article", "id": "3", "num": "3",
                   "label": "Artikel 3", "text": ["Rättelse"]}]}]},
        {"type": "heading", "level": 1, "label": "KAPITEL III",
         "text": ["Slutbestämmelser"], "children": [
             {"type": "article", "id": "4", "num": "4", "label": "Artikel 4",
              "text": ["Ikraftträdande"]}]},
    ],
}


def test_act_toc_nests_articles_under_their_section(tmp_path):
    # The Avsnitt between a Kapitel and its articles is a level of the act's own
    # outline. The article's TOC level was fixed at 2, so "Avsnitt 1" listed
    # beside "Artikel 2" instead of over it -- 33 sections of the GDPR alone read
    # as siblings of the articles they head.
    db = str(tmp_path / "catalog.sqlite")
    act = tmp_path / "act.json"
    act.write_text(json.dumps(DIVIDED_ACT))
    catalog.rebuild(db, "eurlex", [act])
    html = eurlex_render.render(DIVIDED_ACT,
                                page.Site.from_catalog(catalog.connect(db)))
    nav = re.search(r'<nav class="toc">.*?</nav>', html, re.S).group(0)
    # the entry text without the article span a division entry also prints
    # (test_toc_scope.py pins the span itself)
    entries = [(m.group(2), re.sub(r"\s*<span.*", "", m.group(3))) for m in
               re.finditer(r'<a href="([^"]+)" class="(lvl\d)[^"]*">(.*?)</a>',
                           nav)]
    assert entries == [
        ("lvl1", "32099R0002"),                      # the document's own short id
        ("lvl1", "Kapitel I Allmänna bestämmelser"),
        ("lvl2", "Artikel 1 Syfte"),                 # straight under the chapter
        ("lvl1", "Kapitel II Den registrerades rättigheter"),
        ("lvl2", "Avsnitt 1 Insyn och villkor"),
        ("lvl3", "Artikel 2 Insyn"),                 # ... and under the section
        ("lvl2", "Avsnitt 2 Rättelse"),
        ("lvl3", "Artikel 3 Rättelse"),
        ("lvl1", "Kapitel III Slutbestämmelser"),
        ("lvl2", "Artikel 4 Ikraftträdande"),        # the next chapter resets it
    ]
    # the body says the same thing with its heading levels: chapter h2, section h3
    assert '<h2 id="sec1" class="rubrik">' in html
    assert '<h3 id="sec3" class="rubrik">' in html


def test_act_without_annotation_has_no_recital_groups(tmp_path):
    # default _load_editorial: no .ann sidecar for this synthetic celex -> plain page
    db = str(tmp_path / "catalog.sqlite")
    act = tmp_path / "act.json"
    act.write_text(json.dumps(ACT))
    catalog.rebuild(db, "eurlex", [act])
    html = eurlex_render.render(ACT, page.Site.from_catalog(catalog.connect(db)))
    # the editorial grouping (group headings + the article<->recital back-links) is
    # absent without a .ann
    assert "recital-group" not in html
    assert "Tematisk grupp" not in html and "Relevanta skäl" not in html
    # but a numbered recital still gets its stable `#recital-N` citation anchor, so
    # it can be cited and commented on even with no editorial layer
    assert 'id="recital-1"' in html
    # every numbered sub-article is addressable (a stable id + a permalink marker)
    # even with nothing to show in the rail -- but without context it does NOT ride
    # the rail, so ubiquitous ids don't litter the margin with markers
    assert '<p id="4.1.a"' in html and '<a class="num" href="#4.1.a">a)</a>' in html
    assert 'id="4.1.a" class="point hang"' in html          # no data-rail attribute


def test_act_structural_markers_and_hanging_indent(monkeypatch, tmp_path):
    # the artifact stores bare structural tokens ("1", "a"); the renderer supplies
    # the presentational punctuation and the .hang class that hangs the marker in
    # the left margin. Every numbered sub-article is addressable, and its marker
    # doubles as the permalink: a recital "(1)", a numbered paragraph "1.", a
    # lettered point "a)"
    html = _render_act(monkeypatch, tmp_path)
    assert '<p id="recital-1" class="recital hang"' in html
    assert '<a class="num" href="#recital-1">(1)</a>' in html   # recital
    assert '<p id="4.1" class="paragraph hang"' in html
    assert '<a class="num" href="#4.1">1.</a>' in html          # numbered paragraph
    assert '<p id="4.1.a" class="point hang"' in html           # every point has an id
    assert '<a class="num" href="#4.1.a">a)</a>' in html        # lettered point


# --- EU act inbound rail: one accordion per kind of citing document -------

# an act shaped like the GDPR's artikel 6.1 (a numbered paragraph with lettered
# points), and the six kinds of document that cite an EU act in the real corpus
CITED_ACT = {
    "uri": "https://lagen.nu/celex/32099R0003", "celex": "32099R0003",
    "doctype": "regulation", "title": "Testförordning om behandling",
    "date": "2099-04-27",
    "structure": [
        {"type": "article", "id": "6", "num": "6", "text": ["Artikel 6 – Laglighet"],
         "children": [
             {"type": "paragraph", "num": "1", "text": ["Behandling är laglig om"],
              "children": [
                  {"type": "point", "num": "c", "text": ["rättslig förpliktelse."]},
                  {"type": "point", "num": "e", "text": ["allmänt intresse."]}]}]}]}
ACT_URI = CITED_ACT["uri"]


def _eu_citer(uri, doctype, label, date, targets, **extra):
    """A eurlex-shaped citing artifact whose single block cites `targets`."""
    return {"uri": uri, "celex": uri.rsplit("/", 1)[-1], "doctype": doctype,
            "label": label, "title": label, "date": date,
            "structure": [{"type": "paragraph", "id": "p1", "num": "1", "text": [
                "se ", *[{"predicate": "dcterms:references", "text": t.rsplit("#", 1)[-1],
                          "uri": t} for t in targets], "."]}], **extra}


def _build_eu_inbound_catalog(tmp_path):
    db = str(tmp_path / "catalog.sqlite")

    def w(name, art):
        p = tmp_path / name
        p.write_text(json.dumps(art))
        return p

    catalog.rebuild(db, "eurlex", [
        w("act.json", CITED_ACT),
        # two judgments, the older one first on disk -- the panel must still read
        # newest-first (a case number sorts alphabetically into nonsense)
        w("j20.json", _eu_citer("https://lagen.nu/celex/62099CJ0002", "judgment",
                                "C-2/20", "2020-06-01", [ACT_URI + "#6.1"])),
        w("j24.json", _eu_citer("https://lagen.nu/celex/62099CJ0001", "judgment",
                                "C-1/24", "2024-06-01", [ACT_URI + "#6.1"])),
        w("ag.json", _eu_citer("https://lagen.nu/celex/62099CC0001", "opinion",
                               "", "2024-01-15", [ACT_URI + "#6.1"],
                               shortname="Generaladvokatens förslag i C-1/24")),
        w("reg.json", _eu_citer("https://lagen.nu/celex/32099R0004", "regulation",
                                "(EU) 2099/4 om ändring", "2099-01-01",
                                [ACT_URI + "#6.1"])),
    ])
    # a Swedish statute citing artikel 6.1 c *and* the regulation as such from the
    # same stycke -- the SFS 2018:218 shape (dataskyddslagen 3 kap. 2 §)
    catalog.rebuild(db, "sfs", [w("sfs.json", {
        "uri": "https://lagen.nu/2099:218",
        "metadata": {"properties": {"dcterms:title": "Kompletteringslag (2099:218)"}},
        "structure": [{"type": "paragraf", "id": "K2P1", "ordinal": "1", "children": [
            {"type": "stycke", "id": "K2P1S1", "text": [
                "Personuppgifter får behandlas med stöd av ",
                {"predicate": "dcterms:references", "text": "artikel 6.1 c",
                 "uri": ACT_URI + "#6.1.c"}, " i ",
                {"predicate": "dcterms:references", "text": "testförordningen",
                 "uri": ACT_URI}, "."]}]}]})])
    catalog.rebuild(db, "forarbete", [w("prop.json", {
        "uri": "https://lagen.nu/prop/2099/00:1", "doctype": "prop",
        "identifier": "Prop. 2099/00:1", "title": "En kompletteringslag",
        "date": "2099-03-01",
        "body": [{"type": "stycke", "id": "a1", "text": [
            "jfr ", {"predicate": "dcterms:references", "text": "artikel 6.1",
                     "uri": ACT_URI + "#6.1"}, "."]}]})])
    catalog.rebuild(db, "dv", [w("dom.json", {
        "uri": "https://lagen.nu/dom/HFD_2099_ref_1", "court": "HFD",
        "referat": ["HFD 2099 ref. 1"], "avgorandedatum": "2099-05-05",
        "structure": [{"type": "stycke", "text": [
            "enligt ", {"predicate": "dcterms:references", "text": "artikel 6.1",
                        "uri": ACT_URI + "#6.1"}, "."]}]})])
    return catalog.connect(db)


def _act_island(tmp_path):
    con = _build_eu_inbound_catalog(tmp_path)
    return _island(eurlex_render.render(CITED_ACT, page.Site.from_catalog(con)))


def test_inbound_group_splits_eurlex_by_kind():
    # a source is normally one group; eurlex splits, because its corpus holds
    # both the acts and the Court's own case law
    assert page.inbound_group("eurlex", "judgment") == "eu-caselaw"
    assert page.inbound_group("eurlex", "opinion") == "eu-forslag"
    assert page.inbound_group("eurlex", "regulation") == "eurlex"
    assert page.inbound_group("dv", "case") == "dv"


def test_act_article_rail_groups_citers_by_document_kind(tmp_path):
    # the EU article's rail is one accordion row per kind of citing document --
    # the judgments interpreting it kept apart from the acts that merely cite it
    panel = _act_island(tmp_path)["6.1"]
    rows = dict(re.findall(r'data-label="([^"]+)" data-n="(\d+)"', panel))
    assert rows == {"Rättsfall": "1", "EU-domstolens praxis": "2",
                    "Generaladvokatens förslag till avgörande": "1",
                    "Förarbeten": "1", "EU-rätt": "1"}
    # each is a real accordion row keyed by its slug, so the client's collapsed
    # stub and the CSS find it
    assert 'class="rail-sec eu-caselaw" data-sec="eu-caselaw"' in panel
    # a judgment never falls back into the generic EU-rätt pile
    eurattt = panel.split('data-sec="eurlex"')[1]
    assert "C-1/24" not in eurattt and "2099/4" in eurattt


def test_act_article_caselaw_reads_newest_first(tmp_path):
    # case law is ordered by date, newest first (the order eu_caselaw_margin
    # already uses); the case numbers would sort alphabetically into nonsense
    section = _act_island(tmp_path)["6.1"].split('data-sec="eu-caselaw"')[1]
    section = section.split("</details>")[0]
    assert section.index("C-1/24") < section.index("C-2/20")


def test_act_subarticle_citation_lands_on_the_point_not_the_document(tmp_path):
    # pinpoint-aware placement: a statute citing "artikel 6.1 c" (and the
    # regulation as such from the same stycke) shows at the point it cites, and
    # its whole-document half is dropped there rather than repeated (S2)
    island = _act_island(tmp_path)
    assert "Lagrumshänvisningar hit" in island["6.1.c"]
    assert "Kompletteringslag" in island["6.1.c"]
    # that whole-document half was this act's only document-level citer, so no
    # "Om dokumentet" panel is written at all -- rather than one repeating a
    # citation the point's own panel already shows
    assert "" not in island


def test_defined_term_links_to_begrepp_page(tmp_path):
    # a definition's lead term links to the corpus begrepp page for that concept,
    # folding the inflected form onto its canonical page via the alias graph
    # ("personuppgifter" -> /begrepp/Personuppgift); a term with no page stays a
    # plain <dfn>
    db = str(tmp_path / "catalog.sqlite")
    concept = tmp_path / "c.json"
    concept.write_text(json.dumps({
        "uri": "https://lagen.nu/begrepp/Personuppgift", "type": "begrepp",
        "title": "Personuppgift", "body": [],
        "aliases": ["https://lagen.nu/begrepp/Personuppgifter"]}))
    catalog.rebuild(db, "begrepp", [concept])
    act = {
        "uri": "https://lagen.nu/celex/32099R0002", "celex": "32099R0002",
        "doctype": "regulation", "title": "T",
        "structure": [
            {"type": "article", "id": "4", "num": "4", "text": ["Artikel 4"],
             "children": [
                {"type": "paragraph", "num": "1", "id": "4.1",
                 "defines": "personuppgifter",
                 "text": ["personuppgifter: varje upplysning."]},
                {"type": "paragraph", "num": "2", "id": "4.2",
                 "defines": "kverkställighet",
                 "text": ["kverkställighet: något som saknar begreppssida."]}]}]}
    actp = tmp_path / "a.json"
    actp.write_text(json.dumps(act))
    catalog.rebuild(db, "eurlex", [actp])
    con = catalog.connect(db)
    catalog.canonicalize_concepts(con)     # folds the alias graph into concept_alias
    html = eurlex_render.render(act, page.Site.from_catalog(con))
    assert ('<a href="/begrepp/Personuppgift"><dfn>personuppgifter</dfn></a>'
            in html)
    assert "<dfn>kverkställighet</dfn>" in html               # no page -> no link
    assert '<a href="/begrepp/Kverkställighet"' not in html


def test_genomfor_pinpoints_split_per_article(tmp_path):
    # a single statement transposing two articles (2 and 26): each genomforande
    # row shows only its own article's pinpoints, not the whole statement's
    from ferenda.forarbete import genomforande
    db = str(tmp_path / "catalog.sqlite")
    prop = tmp_path / "prop.json"
    prop.write_text(json.dumps({
        "uri": "https://lagen.nu/prop/2025/26:28", "doctype": "prop",
        "identifier": "Prop. 2025/26:28", "date": "2025-10-14",
        "body": [{"type": "rubrik", "level": 1, "page": 1,
                  "text": ["Författningskommentar"]}],
        "implements": [{
            "predicate": "rpubl:genomforDirektiv", "directive": DIR,
            "articles": ["2", "26"], "pinpoints": ["2.1", "2.2 f", "26.1 c"],
            "uris": [DIR + "#2", DIR + "#26"], "partial": True,
            "law": "15.1 Förslaget till cybersäkerhetslag",
            "chapter": "1", "paragraf": "3", "page": 1, "sentence": "genomför"}]}))
    sfs = tmp_path / "sfs.json"
    sfs.write_text(json.dumps(_sfs_art("https://lagen.nu/2025:1506",
                                       "Cybersäkerhetslag (2025:1506)", "2026-01-15")))
    direc = tmp_path / "dir.json"
    direc.write_text(json.dumps(DIRECTIVE))
    catalog.rebuild(db, "forarbete", [prop])
    catalog.rebuild(db, "sfs", [sfs])
    catalog.rebuild(db, "eurlex", [direc])
    con = catalog.connect(db)
    genomforande.resolve(con)
    pins = {a: pin for _d, a, _pu, _pl, pin, _pa, _sp
            in catalog.genomfor_for(con, "https://lagen.nu/2025:1506", "K1P3")}
    assert pins == {"2": "2.1, 2.2 f", "26": "26.1 c"}


def test_genomfor_sfs_pinpoint_kept_when_minted_disregarded_when_not(tmp_path):
    # a reference's Swedish-side stycke pinpoint ("sfs": "S1") survives into the
    # genomforande table only when the published law mints that element id;
    # a pinpoint the paragraf doesn't have (the model said "S5" on a two-stycke
    # paragraf) is disregarded and the paragraf-level reference stands (the
    # reference itself is never dropped -- forgiving by design)
    from ferenda.forarbete import genomforande
    db = str(tmp_path / "catalog.sqlite")
    prop = tmp_path / "prop.json"
    law_rubrik = "15.1 Förslaget till lag om ändring i testlagen (1999:100)"
    prop.write_text(json.dumps({
        "uri": "https://lagen.nu/prop/2025/26:28", "doctype": "prop",
        "identifier": "Prop. 2025/26:28", "date": "2025-10-14",
        "body": [{"type": "rubrik", "level": 1, "page": 1,
                  "text": ["Författningskommentar"]}],
        "implements": [
            {**_impl(law_rubrik, None, "3", "21.1"), "sfs": "S1"},
            {**_impl(law_rubrik, None, "4", "21.2"), "sfs": "S5"}]}))
    sfs = tmp_path / "sfs.json"
    art = _sfs_art("https://lagen.nu/1999:100", "Testlag (1999:100)", "2000-01-01")
    art["structure"][0]["children"] = [           # P3 has exactly two stycken
        {"type": "stycke", "id": "P3S1", "children": []},
        {"type": "stycke", "id": "P3S2", "children": []}]
    sfs.write_text(json.dumps(art))
    direc = tmp_path / "dir.json"
    direc.write_text(json.dumps(DIRECTIVE))
    catalog.rebuild(db, "forarbete", [prop])
    catalog.rebuild(db, "sfs", [sfs])
    catalog.rebuild(db, "eurlex", [direc])
    con = catalog.connect(db)
    genomforande.resolve(con)
    by_anchor = {a: sp for _d, a, sp in con.execute(
        "SELECT directive, sfs_anchor, sfs_pinpoint FROM genomforande")}
    assert by_anchor == {"P3": "S1",              # minted -> kept
                         "P4": ""}                # not minted -> disregarded
    # and the margin spells the kept pinpoint out as citation prose
    site = page.Site.from_catalog(con)
    margin = page.render_rail_sections(
        margins.genomfor_margin(site, "https://lagen.nu/1999:100", "P3"))
    assert "första stycket genomför artikel 21.1" in margin


def test_commentary_shows_in_paragraph_rail_not_as_page(tmp_path):
    # wiki SFS commentary is an annotation -- its prose shows in the statute
    # paragraph's context rail, side-by-side; there is no kommentar page
    ad = tmp_path / "art"
    ad.mkdir()
    law = ad / "law.json"
    law.write_text(json.dumps({
        "uri": "https://lagen.nu/1962:700",
        "metadata": {"properties": {"dcterms:title": "Brottsbalk"}},
        "structure": [{"type": "paragraf", "id": "K3P1", "ordinal": "1",
                       "text": ["Den som berövar annan livet döms för mord."]}]}))
    komm = ad / "komm.json"
    komm.write_text(json.dumps({
        "uri": "https://lagen.nu/kommentar/1962:700", "type": "kommentar",
        "annotates": "https://lagen.nu/1962:700", "author": "Foo Bar",
        "body": [{"type": "sektion", "id": "K3P1", "heading": "3 kap. 1 §",
                  "text": ["3 kap. 1 §"],
                  "children": [{"text": ["Bestämmelsen kräver uppsåt."]}]}]}))
    db = str(tmp_path / "catalog.sqlite")
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "kommentar", [komm])
    con = catalog.connect(db)
    site = page.Site.from_catalog(con)
    assert site.commentary[("https://lagen.nu/1962:700", "K3P1")]  # indexed

    html = sfs_render.render(json.loads(law.read_text()), site)
    island = re.search(r'id="lagen-context">(.*?)</script>', html, re.S).group(1)
    assert "rail-sec kommentar" in island               # rail section emitted
    assert "Bestämmelsen kräver uppsåt." in island     # the prose, side-by-side
    assert "Foo Bar" in island                         # author byline

    # the statute's inbound never lists commentary as a citing document
    assert catalog.inbound(con, "https://lagen.nu/1962:700#K3P1") == []


# --- render_chapter (PRD-subdomains.md section 6, the chapter kind) -------

CHAPTERED_LAW = {
    "uri": "https://lagen.nu/1970:994",
    "metadata": {"properties": {"dcterms:title": "Jordabalk (1970:994)"}},
    "structure": [
        {"type": "kapitel", "id": "K11", "ordinal": "11", "children": [
            {"type": "rubrik", "level": 1, "text": ["11 kap. Annat kapitel"]},
            {"type": "paragraf", "id": "K11P1", "ordinal": "1", "children": [
                {"type": "stycke", "id": "K11P1S1", "beteckning": "1 §",
                 "text": ["Text i ett helt annat kapitel."]},
            ]},
        ]},
        {"type": "kapitel", "id": "K12", "ordinal": "12", "children": [
            {"type": "rubrik", "level": 1, "text": ["12 kap. Hyra"]},
            {"type": "paragraf", "id": "K12P1", "ordinal": "1", "children": [
                {"type": "stycke", "id": "K12P1S1", "beteckning": "1 §",
                 "text": ["Detta kapitel gäller hyra av fast egendom."]},
            ]},
        ]},
    ],
}


HYRESLAGEN_REASON = ("Hyreslagen är inte en egen lag, utan jordabalkens "
                     "tolfte kapitel, om hyra.")


def test_render_chapter_shows_only_the_target_chapter(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = sfs_render.render_chapter(CHAPTERED_LAW, site, "K12", "K12",
                                     "hyreslagen", HYRESLAGEN_REASON)
    assert "12 kap. Hyra" in html
    assert "hyra av fast egendom" in html
    assert "Annat kapitel" not in html                  # the sibling stays out
    assert "helt annat kapitel" not in html
    assert "Hyreslagen" in html                          # the popular name, as H1
    assert "Jordabalk" in html                           # the act's own name, in the meta panel


def test_render_chapter_names_why_the_span_carries_its_name(tmp_path):
    # the naming's own rationale (namedlaws.json's `spans` entry) renders as
    # a note banner, with a link back to the full act at the first real node
    # -- not commentary on what the provision means (PRD-subdomains.md
    # section 6)
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = sfs_render.render_chapter(CHAPTERED_LAW, site, "K12", "K12",
                                     "hyreslagen", HYRESLAGEN_REASON)
    assert HYRESLAGEN_REASON in html
    assert 'href="/1970:994#K12">Se bestämmelserna i sitt sammanhang' in html


def test_render_chapter_omits_whole_act_sections(tmp_path):
    # the amendment register / förarbeten / äldre-lydelse banner are about the
    # whole act's history, not this excerpt -- PRD-subdomains.md section 6
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = sfs_render.render_chapter(CHAPTERED_LAW, site, "K12", "K12",
                                     "hyreslagen", HYRESLAGEN_REASON)
    assert "Ändringar och övergångsbestämmelser" not in html
    assert 'id="dokument"' in html


def test_render_chapter_unknown_node_names_the_act(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    with pytest.raises(ValueError, match="1970:994.*K99"):
        sfs_render.render_chapter(CHAPTERED_LAW, site, "K99", "K99", "x", "x")


def test_render_chapter_renders_a_range_of_whole_siblings(tmp_path):
    # a hypothetical arrendelagen-shaped span covering two whole chapters --
    # both real, unrelated siblings show, not just the range's own text
    site = page.Site.from_catalog(build_catalog(tmp_path))
    html = sfs_render.render_chapter(CHAPTERED_LAW, site, "K11", "K12",
                                     "testlagen", "En span över två hela kapitel.")
    assert "11 kap. Annat kapitel" in html
    assert "helt annat kapitel" in html
    assert "12 kap. Hyra" in html
    assert "hyra av fast egendom" in html


def test_render_chapter_range_out_of_order_raises(tmp_path):
    site = page.Site.from_catalog(build_catalog(tmp_path))
    with pytest.raises(ValueError, match="K12.*K11"):
        sfs_render.render_chapter(CHAPTERED_LAW, site, "K12", "K11", "x", "x")


def test_render_chapter_shows_a_kommentar_on_the_chapter_node(tmp_path):
    # the PRD's "editorial explanation that this is part of a larger law" --
    # the existing per-node kommentar mechanism, unchanged, now reached by
    # rendering just the K12 node instead of the whole document
    ad = tmp_path / "art"
    ad.mkdir()
    law = ad / "law.json"
    law.write_text(json.dumps(CHAPTERED_LAW))
    komm = ad / "komm.json"
    komm.write_text(json.dumps({
        "uri": "https://lagen.nu/kommentar/1970:994", "type": "kommentar",
        "annotates": "https://lagen.nu/1970:994", "author": "Foo Bar",
        "body": [{"type": "sektion", "id": "K12", "heading": "12 kap.",
                  "text": ["12 kap."],
                  "children": [{"text": ["Kallas i dagligt tal hyreslagen."]}]}]}))
    db = str(tmp_path / "catalog.sqlite")
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "kommentar", [komm])
    site = page.Site.from_catalog(catalog.connect(db))
    html = sfs_render.render_chapter(CHAPTERED_LAW, site, "K12", "K12",
                                     "hyreslagen", HYRESLAGEN_REASON)
    island = re.search(r'id="lagen-context">(.*?)</script>', html, re.S).group(1)
    assert "Kallas i dagligt tal hyreslagen." in island
    assert "Foo Bar" in island


def test_law_level_commentary_is_the_rail_default_panel(tmp_path):
    # commentary before the first section heading is about the statute as a whole;
    # it becomes the rail's default panel (key '') -- shown when no paragraph is
    # in focus, e.g. at the top of the document
    ad = tmp_path / "art"
    ad.mkdir()
    law = ad / "law.json"
    law.write_text(json.dumps({
        "uri": "https://lagen.nu/1915:218",
        "metadata": {"properties": {"dcterms:title": "Avtalslag"}},
        "structure": [{"type": "paragraf", "id": "P1", "ordinal": "1",
                       "text": ["Anbud om slutande av avtal …"]}]}))
    komm = ad / "komm.json"
    komm.write_text(json.dumps({
        "uri": "https://lagen.nu/kommentar/1915:218", "type": "kommentar",
        "annotates": "https://lagen.nu/1915:218", "author": "Ellinor",
        "body": [{"type": "stycke", "text": ["Lagen reglerar avtalsslutande."]},
                 {"type": "sektion", "id": "P1", "heading": "1 §", "text": ["1 §"],
                  "children": [{"text": ["Om anbud och accept."]}]}]}))
    db = str(tmp_path / "catalog.sqlite")
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "kommentar", [komm])
    con = catalog.connect(db)
    site = page.Site.from_catalog(con)
    assert ("https://lagen.nu/1915:218", None) in site.commentary  # preamble indexed

    island = _island(sfs_render.render(json.loads(law.read_text()), site))
    assert "Lagen reglerar avtalsslutande." in island[""]   # law-level default panel
    assert "Om dokumentet" in island[""]
    assert "Om anbud och accept." in island["P1"]            # per-paragraph still works


def test_temporal_state_marks_the_variant_that_is_not_in_force():
    # D1: around an amendment boundary a consolidated statute prints both
    # variants. BrB 3 kap. 6 § stood as "/Upphör att gälla: 2026-08-01/ …
    # lägst fem år" directly above "/Träder i kraft: 2026-08-01/ … lägst sex
    # år", so a reader could not tell which penalty was law that day.
    expired = {"upphor": "2026-08-01"}
    pending = {"ikrafttrader": "2026-08-01"}
    assert page.temporal_state(expired, "2026-08-02") == "expired"
    assert page.temporal_state(pending, "2026-07-31") == "pending"
    # on the day itself the repeal has taken effect and the successor is law
    assert page.temporal_state(expired, "2026-08-01") == "expired"
    assert page.temporal_state(pending, "2026-08-01") == ""
    # before the boundary the outgoing text is still law
    assert page.temporal_state(expired, "2026-07-31") == ""


def test_temporal_state_ignores_an_open_authorization_phrase():
    # "den dag som regeringen bestämmer" names no moment, so nothing can be
    # said about whether the variant is in force
    assert page.temporal_state(
        {"ikrafttrader": "den dag som regeringen bestämmer"}, "2026-08-02") == ""
    assert page.temporal_state({}, "2026-08-02") == ""


def test_pinpoint_label_reads_every_anchor_grammar():
    # the reader-facing pinpoint for each of the three anchor grammars the corpus
    # mints. The EU form is decided by shape and never falls through to the
    # Swedish reading: `human_fragment`'s segment scan matches the "S2" inside
    # "9.2.S2" and would render a stycke anchor as the bare "2 st"
    assert pinpoint_label("9.2.S2") == "artikel 9.2 andra stycket"
    assert pinpoint_label("8.S2") == "artikel 8 andra stycket"
    assert pinpoint_label("6.1.c") == "artikel 6.1 c"
    assert pinpoint_label("6.1") == "artikel 6.1"
    assert pinpoint_label("32") == "artikel 32"
    # an uppercase list marker keeps its case
    assert pinpoint_label("5.1.A") == "artikel 5.1 A"
    # ... and the Swedish and CoE forms are untouched
    assert pinpoint_label("K2P16S5") == "2 kap. 16 § 5 st"
    assert pinpoint_label("sid39") == "s. 39"
    assert pinpoint_label("A6P3Lc") == "artikel 6 punkt 3 led c"
    # a recital is a citable place of its own: the preamble numbers it "(15)"
    # and everyone citing it writes "skäl 15", which is what the search pin and
    # the graph node print now that "GDPR (15" resolves to one
    assert pinpoint_label("recital-15") == "skäl 15"


def test_pinpoint_label_refuses_prose_it_cannot_write():
    # past the ordinal table there is no Swedish for it -- "trettionde stycket"
    # is not what anyone writes, and "30 st" is the wrong grammar entirely. The
    # same refusal lib.page makes for an SFS stycke pinpoint.
    assert pinpoint_label("5.3.S12") == "artikel 5.3 tolfte stycket"
    assert pinpoint_label("5.3.S30") == ""


# --------------------------------------------------------------------------
# begrepp: a concept page with no curated description
# --------------------------------------------------------------------------

CONCEPT = {"uri": "https://lagen.nu/begrepp/Dröjsmålsränta",
           "type": "begrepp", "title": "Dröjsmålsränta", "body": []}

# a statute that *defines* the term: the dcterms:subject link a parenthesised
# legaldefinition mints (markdown.begrepp_uri), which is what a concept
# page with no description is an index of
DEFINING_LAW = {
    "uri": "https://lagen.nu/1975:635",
    "metadata": {"properties": {"dcterms:title": "Räntelag (1975:635)"}},
    "structure": [
        {"type": "paragraf", "id": "P6", "ordinal": "6", "children": [
            {"type": "stycke", "id": "P6S1", "beteckning": "6 §", "text": [
                "Ränta enligt denna lag utgår som ",
                {"kind": "term", "predicate": "dcterms:subject",
                 "text": "dröjsmålsränta",
                 "uri": "https://lagen.nu/begrepp/Dröjsmålsränta"},
                ". Detta gäller även i andra fall."]},
        ]},
    ],
}


def _concept_site(tmp_path):
    """A catalog whose statute defines the concept, so its page has a real
    occurrence to list."""
    db = str(tmp_path / "catalog.sqlite")
    law = tmp_path / "law.json"
    law.write_text(json.dumps(DEFINING_LAW))
    concept = tmp_path / "concept.json"
    concept.write_text(json.dumps(CONCEPT))
    catalog.rebuild(db, "sfs", [law])
    catalog.rebuild(db, "begrepp", [concept])
    return page.Site.from_catalog(catalog.connect(db))


def test_concept_without_description_lists_its_occurrences_in_the_body(tmp_path):
    """Only 568 of ~28,900 concepts carry a written description, and that is the
    design: the page is an index of where a term is used. So the occurrences
    render in the reading column, not in the context rail beside an empty one."""
    site = _concept_site(tmp_path)
    html = wiki_render.render(json.loads(json.dumps(CONCEPT)), site)
    assert '<section class="occurrences' in html
    # the rail would otherwise print the same list a second time
    assert 'id="lagen-context"' not in html
    # ... and the page leads with what it holds, never with what it lacks
    assert "ännu ingen beskrivning" not in html


def test_a_concept_prints_what_each_act_says_the_term_means(tmp_path):
    """The link alone tells a reader where to look, not what they would find.
    So the page carries the act's own sentence -- the one carrying the term, not
    the whole stycke around it -- and links straight to the provision."""
    site = _concept_site(tmp_path)
    html = wiki_render.render(json.loads(json.dumps(CONCEPT)), site)
    assert '<section class="occurrences definitions">' in html
    assert "Ränta enligt denna lag utgår som dröjsmålsränta." in html
    assert "Detta gäller även i andra fall" not in html      # the next sentence
    # a local path, not the canonical uri: internal links stay on-site
    # (adjudicated 2026-08-28 when the ladder links surfaced the fault)
    assert '<a href="/1975:635#P6S1">6 § 1 st räntelagen</a>' in html


def test_a_defining_act_is_not_listed_twice(tmp_path):
    """The definitions section *is* the sfs listing, with the text added. Left in
    the rail (or in a second body group) the same act prints twice."""
    site = _concept_site(tmp_path)
    html = wiki_render.render(json.loads(json.dumps(CONCEPT)), site)
    assert html.count('"/1975:635#P6S1"') == 1
    assert "Legaldefinitioner" in html and html.count("Legaldefinitioner") == 1


def test_a_long_definition_list_collapses_like_the_rail_row_it_replaced(
        tmp_path, monkeypatch):
    """The section replaces a rail group that showed `PANEL_CAP` documents with
    the rest behind a disclosure, so it inherits the cap along with the content:
    "allmän dataskyddsförordning" is coined in 173 acts, and uncapped it puts
    65 kB of prose where a 20-line panel stood. The cap decides what is
    collapsed, never what is published -- every act is still in the page.

    Driven through `render` rather than the template, so it also proves the cap
    is actually handed over: rendering the template directly would pass either
    way."""
    site = _concept_site(tmp_path)
    many = [{"act": "https://lagen.nu/1975:635", "ladder": None,
             "href": "https://lagen.nu/1975:635#P%d" % i,
             "citation": "%d § räntelagen" % i, "term": "dröjsmålsränta",
             "sentence": "Definition %d." % i} for i in range(5)]
    monkeypatch.setattr(wiki_render, "_definitions", lambda uri, site: many)
    monkeypatch.setattr(wiki_render, "PANEL_CAP", 3)
    html = wiki_render.render(json.loads(json.dumps(CONCEPT)), site)
    assert '<details class="more"><summary>+2 fler</summary>' in html
    for i in range(5):                           # nothing is dropped
        assert "Definition %d." % i in html


def test_a_described_concept_shows_the_legaldefinition_under_its_description(tmp_path):
    """Our own description and the lagstiftarens definition are different things
    and both belong on the page -- the definition below the description, in the
    reading column rather than in the margin."""
    site = _concept_site(tmp_path)
    described = json.loads(json.dumps(CONCEPT))
    described["body"] = [{"type": "stycke", "text": ["Ränta vid dröjsmål."]}]
    html = wiki_render.render(described, site)
    assert html.index("Ränta vid dröjsmål.") \
        < html.index("Ränta enligt denna lag utgår som dröjsmålsränta.")


def test_concept_lede_never_denies_the_list_below_it(tmp_path):
    """`uses` counts the rättskällor only, so a term reached solely from our own
    commentary has uses == 0 while the listing is not empty. Branching the lede
    on `uses` printed "förekommer inte i något dokument" directly above that
    term's own occurrences."""
    site = _concept_site(tmp_path)
    html = wiki_render.render(json.loads(json.dumps(CONCEPT)), site)
    if '<section class="occurrences' in html:
        assert "förekommer inte i" not in html


def test_concept_page_names_the_statute_group_for_what_it_is(tmp_path):
    # "Lagrumshänvisningar hit" describes the margin it was written for; in the
    # body these rows are the acts that give the term a legal definition
    site = _concept_site(tmp_path)
    html = wiki_render.render(json.loads(json.dumps(CONCEPT)), site)
    assert "Lagrumshänvisningar hit" not in html


def test_concept_stub_styles_are_reachable_css():
    """The lede shipped unstyled once: a comment closed with `*/` and three more
    prose lines followed, so CSS read them as a selector and swallowed the
    `.stub-lede` rule that came after."""
    css = (Path("ferenda/lib/assets/style.css")).read_text()
    depth, stray = 0, []
    for i, line in enumerate(css.splitlines(), 1):
        depth += line.count("/*") - line.count("*/")
        if depth < 0:
            stray.append(i)
            depth = 0
    assert not stray, "unbalanced CSS comment at line(s) %s" % stray
    assert ".stub-lede {" in css


def test_every_page_serving_vhost_has_a_matomo_site_id():
    """The 2026-09-05 cutover moved the pages from ferenda.lagen.nu to lagen.nu
    and nobody moved `lib/assets/matomo.js`'s hostname table with them. The
    snippet returns before loading anything when it does not recognise the
    host, so the only symptom was two days of empty reports.

    The nginx vhosts are the repo's own record of which hostnames serve pages,
    so they are what the table is checked against: a server block whose
    `location /` proxies to the app serves pages and must have a site id; one
    that only returns a redirect (ferenda.lagen.nu since the cutover) must not,
    since no page is served under it to run the snippet in.

    The subdomain projections (`docker/nginx/subdomains.conf`) serve pages from
    a root rather than the app, so `location /` says nothing about them. They
    report as site 2 since 2026-09-08, matched by a zone regex rather than by
    name -- the second half of this test checks that regex against the zones
    that vhost's own `server_name` names."""
    sites = re.search(r"var SITES = (\{[^}]*\})",
                      Path("ferenda/lib/assets/matomo.js").read_text())
    assert sites, "matomo.js no longer declares a SITES table"
    tracked = set(json.loads(sites.group(1)))

    serving, redirecting = set(), set()
    conf = Path("docker/nginx/ferenda.lagen.nu.conf").read_text()
    # each `server { ... }` block, split on the top-level keyword: the file
    # nests only locations, so the keyword at column 0 starts a new block
    for block in re.split(r"^server\s*\{", conf, flags=re.M)[1:]:
        names = re.search(r"^\s*server_name\s+([^;]+);", block, re.M)
        if not names:
            continue
        # the root location in either shape the file writes it -- a braced
        # block, or the one-liner the redirect vhosts use -- and, failing
        # both, a server-scope `return`, which is how the 443 redirect vhost
        # answers everything without a location at all
        root = re.search(r"^\s*location / \{(.*?)^\s*\}", block, re.M | re.S) \
            or re.search(r"^\s*location / \{([^}]*)\}", block, re.M) \
            or re.search(r"^\s{4}(return\s+30\d\b[^;]*);", block, re.M)
        if not root:
            continue
        target = serving if "proxy_pass" in root.group(1) else redirecting
        target.update(names.group(1).split())

    # a hostname has both a :80 and a :443 block; the plain-http one redirects
    # to https, so serving anywhere is what counts
    redirecting -= serving
    # both halves need a staleness guard: an empty set here would make the
    # assertion below a no-op that still passes, which is worse than no test
    assert serving, "no page-serving vhost found -- the parse above went stale"
    assert redirecting, "no redirect-only vhost found -- the parse went stale"
    assert serving <= tracked, (
        "these hostnames serve pages but have no Matomo site id in "
        "lib/assets/matomo.js: %s" % ", ".join(sorted(serving - tracked)))
    assert not (tracked & redirecting), (
        "these hostnames only redirect, so no page is served under them to run "
        "the snippet: %s" % ", ".join(sorted(tracked & redirecting)))

    # the subdomain vhost matches its hosts by regex, and so does the snippet:
    # compare the zone alternation the two write, not the regexes themselves
    zones = re.search(r"server_name\s+~\^\[a-z0-9-\]\+\\\.\(([^)]+)\)",
                      Path("docker/nginx/subdomains.conf").read_text())
    assert zones, "subdomains.conf no longer matches its hosts by zone regex"
    snippet = re.search(r"var ZONES = /\^\[a-z0-9-\]\+\\\.\(([^)]+)\)",
                        Path("ferenda/lib/assets/matomo.js").read_text())
    assert snippet, "matomo.js no longer declares a ZONES regex"
    assert set(zones.group(1).split("|")) == set(snippet.group(1).split("|")), (
        "matomo.js tracks the zones %s, subdomains.conf serves %s"
        % (snippet.group(1), zones.group(1)))
    # nginx prefers an exact server_name over that regex, so the hosts other
    # vhosts claim must be excluded by name even though they match the shape
    excluded = set(re.findall(
        r'"([^"]+)": 1', re.search(
            r"var NOT_A_PAGE = \{([^}]*)\}",
            Path("ferenda/lib/assets/matomo.js").read_text()).group(1)))
    assert redirecting <= excluded, (
        "these hostnames only redirect but the zone regex would track them: "
        "%s" % ", ".join(sorted(redirecting - excluded)))


def test_full_generate_reports_each_source_like_parse(tmp_path, monkeypatch):
    """`lagen all generate` used to record one run-log entry for the whole
    site, so the ops page and `lagen all runs` could not say what happened to
    any one source. A full run now records the corpus-wide checks
    (`__site__`), one entry per source with pages, counted in that source's
    own pages, and the corpus-wide pages (`site`)."""
    build_catalog(tmp_path).close()
    bd = tmp_path / ".build"
    # the page signature reads each artifact's own layers, mirrored from its
    # place under the artifact tree; the fixture artifacts sit in tmp_path
    monkeypatch.setattr(layout, "ARTIFACT", tmp_path)
    monkeypatch.setattr(layout, "CATALOG", tmp_path / "catalog.sqlite")
    monkeypatch.setattr(layout, "GENERATED", tmp_path / "generated")
    for name in ("RUNS", "ERRORS", "STATUS", "MANIFEST", "FINGERPRINTS"):
        monkeypatch.setattr(freshness, name, bd / getattr(freshness, name).name)
    monkeypatch.setattr(freshness, "MANIFEST_DB", bd / "manifest.sqlite")
    monkeypatch.setattr(freshness, "_MANIFEST_CACHE", None)
    monkeypatch.setattr(freshness, "_FINGERPRINTS_CACHE", None)
    monkeypatch.setattr(corpus, "OWN_LAYER_RECORDS", bd / "own-layers.records")
    monkeypatch.setattr(corpus, "stale_sources", lambda sources, jobs: [])
    freshness.start_run(4242)
    try:
        corpus.cmd_generate(build.SOURCES, aggregates=lambda con, *, full: None)
        segments = [ev for ev in util.read_json_lines(freshness.RUNS)
                    if ev["event"] == "segment" and ev["step"] == "generate"]
    finally:
        freshness.start_run()
    by_source = {ev["source"]: ev for ev in segments}
    assert {"__site__", "site", "sfs", "dv"} <= set(by_source)
    assert (by_source["sfs"]["total"], by_source["sfs"]["ran"]) == (1, 1)
    assert (by_source["dv"]["total"], by_source["dv"]["ran"]) == (1, 1)
    # every source with pages is reported, also one with nothing in the catalog
    assert set(by_source) - {"__site__", "site"} == set(RENDERERS)
    assert [ev["source"] for ev in segments][0] == "__site__"
    assert [ev["source"] for ev in segments][-1] == "site"
