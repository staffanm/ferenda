"""Unit tests for the incremental build driver's freshness engine
(ferenda.build), exercised through a synthetic two-stage source over
temp files -- no real corpus, no JVM, fast."""


import contextlib
import dataclasses
import gzip
import hashlib
import json
import os
import shutil
import signal
import socket
import sqlite3
import threading
import time
from concurrent.futures import Future, ProcessPoolExecutor
from urllib.parse import urlparse

import pytest
import requests
from opensearchpy.exceptions import ConnectionError as OpenSearchConnectionError

from ferenda import build, config
from ferenda.dv import source as dv_source
from ferenda.forarbete import soukb as fa_soukb
from ferenda.forarbete import source as forarbete_source
from ferenda.foreskrift import parse as foreskrift_parse
from ferenda.foreskrift import source as foreskrift_source
from ferenda.foreskrift.agencies import SAMLINGAR
from ferenda.foreskrift.model import Consolidation, Regulation
from ferenda.lib import (
    annstore,
    catalog,
    compress,
    corpus,
    dump,
    freshness,
    harvest,
    layout,
    net,
    runlog,
    stage,
    util,
    writerlock,
)
from ferenda.lib.errors import SkipDocument
from ferenda.lib.freshness import build_one, is_fresh
from ferenda.lib.stage import (
    RunOptions,
    Source,
    Stage,
    split_fanout_key,
    stage_basefiles,
)
from ferenda.remisser import ai_analyze
from ferenda.remisser import source as remisser_source
from ferenda.sfs import source as sfs_source
from ferenda.site import source as site_source
from ferenda.wiki import source as wiki_source


@pytest.fixture(autouse=True)
def reset_run():
    stage.set_run(RunOptions())
    freshness.recipe_version.cache_clear()
    registered = dict(stage.SOURCES)   # the synthetic sources a test registers go at its end
    yield
    stage.set_run(RunOptions())
    stage.SOURCES.clear()
    stage.SOURCES.update(registered)


def make_source(tmp_path, version_file=None):
    """A download->parse source: download copies a 'remote' string to a
    file, parse uppercases it. `version_file` (if given) is the parse
    stage's recipe-version input."""
    remote = {"a": "hello", "b": "world"}
    (tmp_path / "in").mkdir()
    (tmp_path / "dl").mkdir()
    (tmp_path / "out").mkdir()

    def dl_out(bf):
        return tmp_path / "dl" / ("%s.txt" % bf)

    def out(bf):
        return tmp_path / "out" / ("%s.txt" % bf)

    def dl_run(bf):
        dl_out(bf).write_text(remote[bf])

    def parse_run(bf):
        out(bf).write_text(dl_out(bf).read_text().upper())

    code = (version_file,) if version_file else ()
    src = Source("syn", lambda: sorted(remote), {
        "download": Stage("download", dl_run, dl_out),
        "parse": Stage("parse", parse_run, out, depends="download",
                       inputs=lambda bf: [dl_out(bf)], code=code),
    })
    stage.SOURCES[src.name] = src      # a scan job finds its source by name; reset_run restores
    return remote, src


def apply(manifest, res):
    manifest.update(res.updates)


def test_stage_basefiles_defaults_to_the_source_s_own_lister(tmp_path):
    _, src = make_source(tmp_path)
    assert stage_basefiles(src, "parse") == sorted(("a", "b"))


def test_stage_basefiles_uses_the_stage_s_own_override_when_set():
    # a stage whose real unit of work is finer than "one basefile" (sfs/eurlex
    # versions: one archived consolidation, not one statute) dispatches over
    # its own key instead -- every other stage is unaffected (see the test
    # above, which has no override and falls through to the source's)
    src = Source("syn", lambda: ["should-not-be-used"], {
        "versions": Stage("versions", lambda k: None, lambda k: k,
                          list_basefiles=lambda: ["a@1", "a@2", "b@1"]),
    })
    assert stage_basefiles(src, "versions") == ["a@1", "a@2", "b@1"]


def test_manifest_get_update_and_json_migration(tmp_path, monkeypatch):
    # the SQLite manifest mirrors the dict the JSON manifest loaded into:
    # get/update roundtrip, upsert on re-update, None for an absent key
    m = freshness.Manifest(tmp_path / "m.sqlite")
    assert m.get("syn/parse/a") is None
    m.update({"syn/parse/a": {"inputs": "x", "version": "1", "secs": 2.5}})
    assert m.get("syn/parse/a") == {"inputs": "x", "version": "1", "secs": 2.5}
    m.update({"syn/parse/a": {"inputs": "y", "version": "2"}})
    assert m.get("syn/parse/a") == {"inputs": "y", "version": "2"}

    # first load_manifest with only the legacy JSON present migrates it into
    # the DB -- entries preserved verbatim -- and removes the JSON so it
    # cannot rot beside the live store
    legacy = {"syn/parse/b": {"inputs": "z", "version": "3"}}
    _isolate_manifest(tmp_path, monkeypatch)
    freshness.MANIFEST.write_text(json.dumps(legacy))
    migrated = freshness.load_manifest()
    assert migrated.get("syn/parse/b") == legacy["syn/parse/b"]
    assert not freshness.MANIFEST.exists()


def test_manifest_get_many_reads_a_chunk_of_keys_in_a_few_statements(tmp_path):
    # one `get` is one transaction -- four lock round trips on the production
    # NFS mount -- so the scan reads a chunk's keys at once, a few hundred per
    # statement (SQLite's variable ceiling), and hears nothing of the missing
    m = freshness.Manifest(tmp_path / "m.sqlite")
    m.update({"syn/parse/%d" % i: {"secs": i} for i in range(2000)})
    keys = ["syn/parse/%d" % i for i in range(1900)] + ["syn/parse/missing", "x"]
    statements = []
    con = m.con
    con.set_trace_callback(statements.append)
    found = m.get_many(keys)
    con.set_trace_callback(None)
    assert len(found) == 1900 and found["syn/parse/7"] == {"secs": 7}
    assert "syn/parse/missing" not in found
    assert len([s for s in statements if s.startswith("SELECT")]) == 3   # 900+900+102
    assert m.get_many([]) == {}


def test_build_then_skip(tmp_path):
    _, src = make_source(tmp_path)
    manifest = {}

    res = build_one(src, "parse", "a", manifest)
    apply(manifest, res)
    assert [s for s, _ in res.planned] == ["download", "parse"]  # dep first
    assert src.stages["parse"].output("a").read_text() == "HELLO"

    res2 = build_one(src, "parse", "a", manifest)
    assert res2.planned == []  # everything fresh -> nothing to do


def test_fresh_recheck_skips_the_content_hash_when_inputs_are_untouched(tmp_path, monkeypatch):
    # the real cost this guards against: eurlex's own per-document freshness
    # recheck read + decompressed + sha256'd every input file, every run, for
    # all 170,000+ documents -- even the 99.999% nothing had touched since the
    # last one (2026-09-03). A cheap size+mtime check must rule that out
    # without ever calling hash_files at all.
    _, src = make_source(tmp_path)
    manifest = {}
    apply(manifest, build_one(src, "parse", "a", manifest))
    calls = []
    real_hash_files = freshness.hash_files
    monkeypatch.setattr(freshness, "hash_files",
                        lambda paths: (calls.append(1), real_hash_files(paths))[1])
    res2 = build_one(src, "parse", "a", manifest)
    assert res2.planned == []
    assert calls == []                      # never recomputed
    assert manifest["syn/parse/a"]["inputs_wm"]  # recorded for the cache to use


def test_stale_input_is_still_caught_despite_the_cheap_precheck(tmp_path):
    # the cheap size+mtime signal is only ever a reason to *skip* the real
    # hash, never a reason to trust staleness it didn't actually check --
    # a genuinely changed input must still restale the document
    _, src = make_source(tmp_path)
    manifest = {}
    apply(manifest, build_one(src, "parse", "a", manifest))
    (tmp_path / "dl" / "a.txt").write_text("hello again, a longer body")
    res2 = build_one(src, "parse", "a", manifest)
    assert [s for s, _ in res2.planned] == ["parse"]
    assert src.stages["parse"].output("a").read_text() == "HELLO AGAIN, A LONGER BODY"


def test_a_manifest_entry_from_before_this_cache_existed_still_works(tmp_path):
    # every entry recorded before inputs_wm existed lacks the field entirely;
    # the first recheck after upgrading must fall back to a real hash (proven
    # fresh, not a KeyError) and then start caching from there
    _, src = make_source(tmp_path)
    manifest = {}
    apply(manifest, build_one(src, "parse", "a", manifest))
    del manifest["syn/parse/a"]["inputs_wm"]           # simulate a pre-upgrade entry
    res2 = build_one(src, "parse", "a", manifest)
    assert res2.planned == []
    apply(manifest, res2)
    assert manifest["syn/parse/a"]["inputs_wm"]         # now present, going forward


def test_fresh_skip_heals_stale_error(tmp_path, monkeypatch):
    """A doc skipped as fresh has a valid, up-to-date artifact, so a stale error
    from an earlier transient failure (e.g. an input momentarily missing) must be
    healed on the next incremental run -- without a --force re-parse."""
    _, src = make_source(tmp_path)
    manifest = {}
    apply(manifest, build_one(src, "parse", "a", manifest))   # now fresh on disk

    monkeypatch.setattr(freshness, "ERRORS", tmp_path / "errors.json")
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(freshness, "STATUS", tmp_path / "status.json")
    monkeypatch.setattr(freshness, "RUN_ID", "run-2")
    # an earlier transient run recorded a failure for this (now-fresh) doc
    runlog.apply_outcomes(freshness.ERRORS, "syn",
                          [("parse", "a", "OSError: gone", "tb")], [], "run-1")
    assert "syn/parse/a" in runlog.read_errors(freshness.ERRORS)

    res2 = build_one(src, "parse", "a", manifest)
    assert res2.planned == [] and ("parse", "a") in res2.fresh   # skipped as fresh
    corpus.report(src, "parse", res2, ["a"], True)               # folds fresh -> clear
    assert "syn/parse/a" not in runlog.read_errors(freshness.ERRORS)


def _isolate_gates(tmp_path, monkeypatch):
    monkeypatch.setattr(freshness, "FINGERPRINTS", tmp_path / "fingerprints.json")
    monkeypatch.setattr(freshness, "_FINGERPRINTS_CACHE", None)


def test_a_source_with_nothing_stale_is_skipped_by_the_scan(tmp_path, monkeypatch,
                                                              capsys):
    """The scan is the gate (shared by cmd_all and single-source `lagen sfs
    parse`): a re-run with unchanged inputs books every key fresh without a
    worker and answers "up to date -- skipped"; an input change re-runs, and
    only the changed document."""
    _, src = make_source(tmp_path)
    _isolate_manifest(tmp_path, monkeypatch)
    _isolate_gates(tmp_path, monkeypatch)
    assert corpus._run_stage_full(src, "parse", 1) is False      # first run builds
    out = capsys.readouterr().out
    # each document's download stage runs ahead of its parse: four builds
    assert "ran 4" in out and "up to date -- skipped" not in out

    assert corpus._run_stage_full(src, "parse", 1) is False      # nothing stale
    assert "parse syn: up to date -- skipped" in capsys.readouterr().out

    (tmp_path / "dl" / "a.txt").write_text("CHANGED")
    assert corpus._run_stage_full(src, "parse", 1) is False
    out = capsys.readouterr().out
    assert "ran 1, skipped (fresh) 1" in out


def test_before_hooks_run_ahead_of_the_listing(tmp_path, monkeypatch, capsys):
    """A source whose listing is derived from the download tree refreshes it in
    `before`: a document that only the hook reveals is parsed in the same run,
    full-source or named."""
    _, src = make_source(tmp_path)
    _isolate_manifest(tmp_path, monkeypatch)
    _isolate_gates(tmp_path, monkeypatch)
    listed, everything = [], src.list_basefiles()
    src = dataclasses.replace(
        src, list_basefiles=lambda: list(listed),
        before={"parse": (lambda: listed.__setitem__(slice(None), everything),)})

    assert corpus._run_stage_full(src, "parse", 1) is False
    assert "ran 4" in capsys.readouterr().out    # two downloads, two parses

    listed.clear()
    build._stage_keys(src, "parse", everything[:1])
    assert listed == everything


def test_dv_parse_indexes_records_that_came_without_a_harvest(tmp_path, monkeypatch):
    """`sync-down` brings decisions but no identity index. The rebuild after it
    parsed the 23,746 cases the old index listed, reported 0 errors, and left
    out 295 new ones (2026-12-24)."""
    dom, index = tmp_path / "downloaded" / "dom", tmp_path / "index.json"
    legacy = tmp_path / "downloaded" / "dv"
    (dom / "HGO").mkdir(parents=True)
    legacy.mkdir()
    _isolate_gates(tmp_path, monkeypatch)
    monkeypatch.setattr(layout, "DATA", tmp_path)
    monkeypatch.setattr(layout, "DOM_INDEX", index)
    monkeypatch.setattr(dv_source, "DV_INDEX", index)
    monkeypatch.setattr(dv_source, "DOM_DOWNLOADED", dom)
    monkeypatch.setattr(dv_source, "DV_LEGACY_DOWNLOADED", legacy)
    built = []
    reindex = dv_source.dv_reindex
    monkeypatch.setattr(dv_source, "dv_reindex", lambda: (built.append(1), reindex()))
    dv = dv_source.SOURCES[0]

    def arrive(number):
        (dom / "HGO" / ("%d.json" % number)).write_text(json.dumps({
            "id": "id-%d" % number, "typ": "DOM_ELLER_BESLUT",
            "domstol": {"domstolKod": "HGO"}, "avgorandedatum": "2026-03-05",
            "malNummerLista": ["B %d-25" % number],
            "referatNummerLista": ["RH 2026:%d" % number], "innehall": "<p>x</p>"}))
        freshness.forget_stats()

    try:
        arrive(8)
        corpus.run_before(dv, "parse")
        assert len(dv.list_basefiles()) == 1
        (dom / ".watermark.json").write_text("{}")   # the harvest's own marker
        corpus.run_before(dv, "parse")
        assert len(built) == 1                       # nothing new: not rebuilt
        arrive(9)
        corpus.run_before(dv, "parse")
        assert (len(built), len(dv.list_basefiles())) == (2, 2)
    finally:
        dv_source.paths.cases.cache_clear()          # tmp cases must not leak
        dv_source._dv_grupps.cache_clear()


def test_after_hooks_fire_only_when_the_stage_ran(tmp_path, monkeypatch, capsys):
    """A skipped stage left every artifact as it was, so its `after` hook
    (dv's case-number sweep) can only rewrite what it wrote last time -- it
    used to run on every "up to date -- skipped" rebuild. A hook that crashes
    is owed: the next run fires the hooks again even with nothing stale."""
    _, src = make_source(tmp_path)
    _isolate_manifest(tmp_path, monkeypatch)
    _isolate_gates(tmp_path, monkeypatch)
    fired = []
    src = dataclasses.replace(src, after={"parse": (lambda: fired.append("parse"),)})

    assert corpus._run_stage_full(src, "parse", 1) is False
    assert fired == ["parse"]
    assert corpus._run_stage_full(src, "parse", 1) is False
    assert fired == ["parse"]                                # skipped: no hook
    assert "parse syn: up to date -- skipped" in capsys.readouterr().out

    (tmp_path / "dl" / "a.txt").write_text("CHANGED")

    def crash():
        raise RuntimeError("hook crashed")

    crashing = dataclasses.replace(src, after={"parse": (crash,)})
    with pytest.raises(RuntimeError, match="hook crashed"):
        corpus._run_stage_full(crashing, "parse", 1)
    # the document was rebuilt before the hook crashed, so nothing is stale
    # now -- and the hooks still run, because they are owed
    assert corpus._run_stage_full(src, "parse", 1) is False
    assert fired == ["parse", "parse"]
    assert "up to date -- skipped" not in capsys.readouterr().out
    assert corpus._run_stage_full(src, "parse", 1) is False   # paid: skipped again
    assert fired == ["parse", "parse"]


def test_a_dry_run_plans_and_leaves_the_stage_stale(tmp_path, monkeypatch, capsys):
    """A dry run does no work, so the real run that follows must still find
    every document stale. It did not always: `lagen eurlex parse -n` after a
    parser edit once recorded the new recipe version, and the real run
    answered "up to date -- skipped" over the whole stale artifact tree."""
    _, src = make_source(tmp_path)
    _isolate_manifest(tmp_path, monkeypatch)
    _isolate_gates(tmp_path, monkeypatch)
    monkeypatch.setattr(stage.RUN, "dry_run", True)
    assert corpus._run_stage_full(src, "parse", 1) is False
    assert "would run 4" in capsys.readouterr().out       # download + parse, per document

    monkeypatch.setattr(stage.RUN, "dry_run", False)
    assert corpus._run_stage_full(src, "parse", 1) is False
    out = capsys.readouterr().out
    assert "ran 4" in out and "up to date -- skipped" not in out


def test_eurlex_parse_hashes_the_notice_it_reads_the_repeal_from():
    """The repeal date lives in notice.ttl and nowhere else, and refreshing the
    metadata rewrites the notice while leaving the content file untouched.
    Without the notice in the freshness inputs, `parse` reads such a document as
    fresh -- measured: a notice rewritten to a different end-of-validity left
    the artifact's `expired` on the old date, with `parse` reporting "skipped
    (fresh) 1". `depends="download"` does not cover it: it recurses into the
    upstream stage but never hashes its output."""
    inputs = build.SOURCES["eurlex"].stages["parse"].inputs
    assert layout.eurlex_dir("31995L0046") / "notice.ttl" \
        in inputs("31995L0046")
    # a corrigendum takes its date from the act it corrects, so repealing the
    # act has to restale the corrigendum too
    corr = inputs("32016R0900R(01)")
    assert layout.eurlex_dir("32016R0900R(01)") / "notice.ttl" in corr
    assert layout.eurlex_dir("32016R0900") / "notice.ttl" in corr


def test_orphan_errors_reconciled_only_on_full_source(tmp_path, monkeypatch):
    """A full-source run drops error entries for basefiles the source no longer
    lists (orphans that fresh-skip healing can never reach); a targeted run must
    NOT -- else parsing one doc would nuke every other doc's recorded error."""
    _, src = make_source(tmp_path)                       # lists "a", "b"
    monkeypatch.setattr(freshness, "ERRORS", tmp_path / "errors.json")
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(freshness, "STATUS", tmp_path / "status.json")
    monkeypatch.setattr(freshness, "RUN_ID", "run-2")
    # an orphan (basefile with '/', no longer listed) + a different source's entry
    runlog.apply_outcomes(freshness.ERRORS, "syn",
                          [("parse", "gone/x", "KeyError: 'type'", "tb")], [], "r1")
    runlog.apply_outcomes(freshness.ERRORS, "other",
                          [("parse", "z", "KeyError", "tb")], [], "r1")

    # targeted run (full_source=False): reconcile must NOT fire
    corpus.report(src, "parse", freshness.Result(), ["a"], False)
    assert "syn/parse/gone/x" in runlog.read_errors(freshness.ERRORS)

    # full-source run: the orphan is dropped, other sources untouched
    corpus.report(src, "parse", freshness.Result(), ["a", "b"], True)
    errs = runlog.read_errors(freshness.ERRORS)
    assert "syn/parse/gone/x" not in errs
    assert "other/parse/z" in errs                       # never touches another source


def test_reconcile_keeps_a_fan_out_stage_s_failures(tmp_path, monkeypatch):
    """A versions stage records its failures under "<basefile>@<version>", a
    key the source's basefile list never holds. Reconciling against that list
    dropped every such failure the moment it was written; the reconcile must
    use the stage's own keys."""
    _, src = make_source(tmp_path)
    src.stages["versions"] = Stage("versions", lambda bf: None,
                                   lambda bf: tmp_path / "out" / ("%s.v" % bf),
                                   list_basefiles=lambda: ["a@1", "b@1"])
    monkeypatch.setattr(freshness, "ERRORS", tmp_path / "errors.json")
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(freshness, "STATUS", tmp_path / "status.json")
    monkeypatch.setattr(freshness, "RUN_ID", "r1")
    runlog.apply_outcomes(freshness.ERRORS, "syn",
                          [("versions", "a@1", "ValueError", "tb"),
                           ("versions", "gone@1", "ValueError", "tb"),
                           ("parse", "a", "ValueError", "tb")], [], "r1")
    corpus.report(src, "versions", freshness.Result(), ["a@1", "b@1"], True)
    errs = runlog.read_errors(freshness.ERRORS)
    assert "syn/versions/a@1" in errs          # a dispatched key: kept
    assert "syn/versions/gone@1" not in errs   # not dispatched any more: an orphan
    assert "syn/parse/a" in errs               # another stage's failure: not this run's to judge
    # and the mirror: a full parse run leaves the versions failures alone
    corpus.report(src, "parse", freshness.Result(), ["a", "b"], True)
    assert "syn/versions/a@1" in runlog.read_errors(freshness.ERRORS)


def test_reconcile_reaches_the_stages_a_run_depends_on(tmp_path, monkeypatch):
    """A full parse run brings each basefile's download up to date first and
    records that failure under the download stage, same key -- so the parse
    run is what proves a departed document's download entry an orphan too."""
    _, src = make_source(tmp_path)                       # parse depends on download
    monkeypatch.setattr(freshness, "ERRORS", tmp_path / "errors.json")
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(freshness, "STATUS", tmp_path / "status.json")
    monkeypatch.setattr(freshness, "RUN_ID", "r1")
    runlog.apply_outcomes(freshness.ERRORS, "syn",
                          [("download", "a", "OSError", "tb"),
                           ("download", "gone", "OSError", "tb")], [], "r1")
    corpus.report(src, "parse", freshness.Result(), ["a", "b"], True)
    errs = runlog.read_errors(freshness.ERRORS)
    assert "syn/download/a" in errs
    assert "syn/download/gone" not in errs


def test_report_failing_count_is_source_scoped(tmp_path, monkeypatch, capsys):
    """The `docs failing` line counts only the reported source -- `lagen dv parse`
    must not surface another source's errors."""
    _, src = make_source(tmp_path)                       # source "syn"
    monkeypatch.setattr(freshness, "ERRORS", tmp_path / "errors.json")
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(freshness, "STATUS", tmp_path / "status.json")
    monkeypatch.setattr(freshness, "RUN_ID", "r1")
    runlog.apply_outcomes(freshness.ERRORS, "syn",
                          [("parse", "a", "E", "tb")], [], "r0")
    runlog.apply_outcomes(freshness.ERRORS, "other",     # a different source, 3 errors
                          [("parse", x, "E", "tb") for x in ("x", "y", "z")], [], "r0")

    corpus.report(src, "parse", freshness.Result(), ["a"], False)   # targeted: no reconcile
    out = capsys.readouterr().out
    assert "1 docs failing in syn" in out                  # only syn's error counted
    assert "overall" not in out                            # no misleading global count


def test_content_change_rebuilds_not_mtime(tmp_path):
    remote, src = make_source(tmp_path)
    manifest = {}
    apply(manifest, build_one(src, "parse", "a", manifest))

    # touch the downloaded input without changing content -> still fresh
    dl = src.stages["download"].output("a")
    dl.write_text(dl.read_text())
    assert is_fresh(manifest, src, src.stages["parse"], "a")

    # real content change -> stale
    dl.write_text("CHANGED")
    assert not is_fresh(manifest, src, src.stages["parse"], "a")
    res = build_one(src, "parse", "a", manifest)
    assert ["parse"] == [s for s, _ in res.planned]  # only parse, dl fresh


def test_force_rebuilds_named_stage_only(tmp_path):
    _, src = make_source(tmp_path)
    manifest = {}
    apply(manifest, build_one(src, "parse", "a", manifest))

    stage.RUN.force = True
    res = build_one(src, "parse", "a", manifest)
    # force hits the named stage; its fresh dependency is not re-run
    assert [s for s, _ in res.planned] == ["parse"]


def test_recipe_version_invalidates(tmp_path):
    vfile = tmp_path / "recipe.py"
    vfile.write_text("VERSION = 1")
    _, src = make_source(tmp_path, version_file=vfile)
    manifest = {}
    apply(manifest, build_one(src, "parse", "a", manifest))
    assert is_fresh(manifest, src, src.stages["parse"], "a")

    # editing the recipe's own code re-stales the output (no --force needed)
    freshness.recipe_version.cache_clear()
    vfile.write_text("VERSION = 2")
    assert not is_fresh(manifest, src, src.stages["parse"], "a")


def test_sfs_graphics_is_part_of_parse_recipe():
    assert any(path.name == "graphics.py" for path in sfs_source.SFS_CODE)


def test_sfs_conventions_are_part_of_parse_recipe():
    assert "parallelappendix.py" in {path.name for path in sfs_source.SFS_CODE}


def _isolate_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(freshness, "MANIFEST", tmp_path / "manifest.json")
    monkeypatch.setattr(freshness, "MANIFEST_DB", tmp_path / "manifest.sqlite")
    monkeypatch.setattr(freshness, "_MANIFEST_CACHE", None)


def test_targeted_generate_refreshes_parse_and_relate(tmp_path, monkeypatch):
    _, src = make_source(tmp_path)
    src.name = "sfs"
    stage.SOURCES["sfs"] = src         # the scan job looks it up by its new name
    # a published source (one that registers an artifacts lister) is the only
    # kind whose targeted generate falls back to relate
    src.artifacts = lambda: []
    _isolate_manifest(tmp_path, monkeypatch)
    # no catalog in this synthetic world: the targeted gate
    # (_catalog_current_for) must report stale, so relate still runs
    monkeypatch.setattr(layout, "CATALOG", tmp_path / "catalog.sqlite")
    related = []
    monkeypatch.setattr(corpus, "cmd_relate",
                        lambda sources, names, force=None, jobs=1: related.append(names))

    assert not build._prepare_targeted_generate(src, ["a"], 1)
    assert src.stages["parse"].output("a").read_text() == "HELLO"
    assert related == [["sfs"]]


def test_targeted_generate_skips_relate_when_catalog_current(tmp_path, monkeypatch):
    # the headline of the targeted gate: with the requested documents' rows
    # current, _prepare_targeted_generate runs the parse prerequisites but
    # never falls back to the whole-source relate
    _, src = make_source(tmp_path)
    src.name = "sfs"
    stage.SOURCES["sfs"] = src         # the scan job looks it up by its new name
    _isolate_manifest(tmp_path, monkeypatch)
    monkeypatch.setattr(build, "_catalog_current_for", lambda name, bfs: True)
    monkeypatch.setattr(corpus, "cmd_relate",
                        lambda sources, names, force=None, jobs=1:
                        pytest.fail("must not relate when current"))

    assert not build._prepare_targeted_generate(src, ["a"], 1)
    assert src.stages["parse"].output("a").read_text() == "HELLO"


def test_targeted_generate_expands_a_fan_out_stage_and_runs_its_hook(
        tmp_path, monkeypatch):
    # `lagen sfs generate 1999:1229` refreshes the versions prerequisite over
    # the statute's own fan-out keys, never the bare name (whose inputs
    # callable cannot even split it -- it raised ValueError before rendering
    # anything), and then assembles the sidecar through the source's hook
    _, src = make_source(tmp_path)
    _isolate_manifest(tmp_path, monkeypatch)
    built, hooked = [], []
    src.stages["versions"] = Stage(
        "versions", lambda k: built.append(k),
        lambda k: tmp_path / "out" / (k.replace("@", "_") + ".v"),
        inputs=lambda k: [tmp_path / "dl" / ("%s.txt" % split_fanout_key(k)[0])],
        list_basefiles=lambda: ["a@1", "a@2", "b@1"])
    src.after = {"versions": (lambda: hooked.append(1),)}
    monkeypatch.setattr(build, "SOURCES", {"syn": src})
    assert not build._prepare_targeted_generate(src, ["a"], 1)
    assert sorted(built) == ["a@1", "a@2"]
    assert hooked == [1]


def test_catalog_current_for_matches_rows_against_artifacts(tmp_path, monkeypatch):
    # the targeted relate gate: a document whose catalog row content_hash equals
    # its artifact bytes is current (relate skipped); changed bytes, a missing
    # row, or an edited cross-pass layer make it stale. The relate-code check is
    # stubbed current (it has its own test, test_code_version_gate_for_relate_
    # index) and the fingerprint machinery is stubbed so nothing reads the real
    # dev store or annstore tree -- the module promises no real corpus.
    art = tmp_path / "doc.json"
    art.write_text(json.dumps({"uri": "https://lagen.nu/1999:1",
                               "metadata": {"properties": {}}, "structure": []}))
    db = tmp_path / "catalog.sqlite"
    catalog.rebuild(str(db), "sfs", [art])
    monkeypatch.setattr(layout, "CATALOG", db)
    monkeypatch.setattr(build.layout, "artifact", lambda source, bf: art)
    monkeypatch.setattr(freshness, "load_fingerprints", lambda: {})
    monkeypatch.setattr(freshness, "code_changed", lambda *a: False)
    monkeypatch.setattr(corpus, "_corr_watermark", lambda sources, jobs=1: "wm")
    monkeypatch.setattr(freshness, "fingerprint_fresh", lambda *a: True)

    assert build._catalog_current_for("sfs", ["1999:1"])
    # an authored .corr/.ann layer (stale __corr__ fingerprint) stales the gate
    # even though the row still matches -- the cross-passes must run
    monkeypatch.setattr(freshness, "fingerprint_fresh", lambda *a: False)
    assert not build._catalog_current_for("sfs", ["1999:1"])
    monkeypatch.setattr(freshness, "fingerprint_fresh", lambda *a: True)

    art.write_text(art.read_text() + " ")        # bytes drift from the row
    assert not build._catalog_current_for("sfs", ["1999:1"])
    art.unlink()                                 # unparsed -> stale
    assert not build._catalog_current_for("sfs", ["1999:1"])


def test_targeted_generate_no_deps_leaves_parse_untouched(tmp_path, monkeypatch):
    _, src = make_source(tmp_path)
    src.name = "sfs"
    stage.SOURCES["sfs"] = src         # the scan job looks it up by its new name
    _isolate_manifest(tmp_path, monkeypatch)
    monkeypatch.setattr(corpus, "cmd_relate",
                        lambda sources, names, force=None, jobs=1:
                        pytest.fail("must not relate with --no-deps"))
    monkeypatch.setattr(stage.RUN, "no_deps", True)

    assert not build._prepare_targeted_generate(src, ["a"], 1)
    assert not src.stages["parse"].output("a").exists()


def test_code_version_gate_for_relate_index(tmp_path):
    # the recipe-version rule extended to relate/index (which are incremental on
    # data content, not via the per-doc manifest): editing their extraction/index
    # code re-stales the whole source, per source, suppressed by ignore-code-changes
    vfile = tmp_path / "extract.py"
    vfile.write_text("v1")
    code = (vfile,)
    manifest = {}

    assert freshness.code_changed(manifest, "relate", "sfs", code)      # no record yet
    freshness.record_code_version(manifest, "relate", "sfs", code)
    freshness.recipe_version.cache_clear()
    assert not freshness.code_changed(manifest, "relate", "sfs", code)  # now current
    assert freshness.code_changed(manifest, "relate", "dv", code)       # per-source

    vfile.write_text("v2")                                          # edit the code
    freshness.recipe_version.cache_clear()
    assert freshness.code_changed(manifest, "relate", "sfs", code)
    stage.RUN.ignore_code_changes = True                           # pinned fresh
    assert not freshness.code_changed(manifest, "relate", "sfs", code)
    stage.RUN.ignore_code_changes = False

    # relate and index are independent namespaces
    freshness.record_code_version(manifest, "relate", "sfs", code)
    freshness.recipe_version.cache_clear()
    assert freshness.code_changed(manifest, "index", "sfs", code)


def test_file_fingerprint_detects_add_remove_modify(tmp_path):
    a = tmp_path / "a.json"; a.write_text("1")
    b = tmp_path / "b.json"; b.write_text("2")
    base = freshness.file_fingerprint([a, b])
    assert freshness.file_fingerprint([a, b]) == base          # stable when untouched
    b.write_text("22")                                   # modify -> new size/mtime
    assert freshness.file_fingerprint([a, b]) != base
    assert freshness.file_fingerprint([a]) != base             # remove one
    c = tmp_path / "c.json"; c.write_text("3")
    assert freshness.file_fingerprint([a, b, c]) != base       # add one


def test_artifacts_excludes_index_sidecars(tmp_path, monkeypatch):
    # layout.artifacts() is the single home for a source's artifact list, and
    # the dv/kommentar `artifacts` listers delegate to it. The non-document json
    # that shares a source's artifact dir -- the case-law identity index, the
    # AI-guidance index, the sfs .versions.json layers -- must never surface as a
    # document, else relate tries to index a JSON list (art["uri"] on a list).
    monkeypatch.setattr(layout, "ARTIFACT", tmp_path)

    dom = tmp_path / "dom"; dom.mkdir()
    case = dom / "NJA_2020_s_1.json"; case.write_text("{}")
    (dom / layout.DOM_INDEX.name).write_text("[]")               # not a document
    assert layout.artifacts("dv") == [case]
    assert build.SOURCES["dv"].artifacts() == [case]             # build delegates

    komm = tmp_path / "kommentar" / "sfs"; komm.mkdir(parents=True)
    note = komm / "2009_400.json"; note.write_text("{}")
    (tmp_path / "kommentar" / layout.GUIDANCE_INDEX.name).write_text("{}")
    assert layout.artifacts("kommentar") == [note]
    assert build.SOURCES["kommentar"].artifacts() == [note]

    sfs = tmp_path / "sfs" / "2020"; sfs.mkdir(parents=True)
    law = sfs / "1.json"; law.write_text("{}")
    (sfs / "1.versions.json").write_text("[]")                   # not a document
    assert layout.artifacts("sfs") == [law]

    fs = tmp_path / "foreskrift" / "fffs"; fs.mkdir(parents=True)
    reg = fs / "2013-10.json"; reg.write_text("{}")
    (fs / "2013-10.grund.json").write_text("{}")                 # not a document
    assert layout.artifacts("foreskrift") == [reg]


def test_foreskrift_parse_run_retires_grund_projection(tmp_path, monkeypatch):
    # the /grund page is a derived projection of the sidecar: when a re-parse
    # stops presenting a consolidation, the sidecar AND the generated page must
    # both go -- generate only plans pages whose sidecar exists, so a surviving
    # page would keep serving as an unrefreshable orphan
    monkeypatch.setattr(layout, "ARTIFACT", tmp_path / "artifact")
    monkeypatch.setattr(layout, "GENERATED", tmp_path / "generated")
    record = tmp_path / "record.json"; record.write_text("{}")
    monkeypatch.setattr(foreskrift_source, "foreskrift_record", lambda bf: record)

    def reg(consolidations):
        return Regulation(
            uri="https://lagen.nu/fffs/2013:10", identifier="FFFS 2013:10",
            fs="fffs", arsutgava="2013", lopnummer="10",
            structure=[{"id": "P1"}], consolidations=consolidations)

    cons = Consolidation(of="https://lagen.nu/fffs/2013:10",
                         structure=[{"id": "P1"}])
    monkeypatch.setattr(foreskrift_parse, "parse_record",
                        lambda record, root: reg([cons]))
    foreskrift_source.foreskrift_parse_run("fffs/2013:10")
    sidecar = layout.foreskrift_grund_artifact("fffs/2013:10")
    assert compress.exists(sidecar)
    page = layout.GENERATED / "fffs" / "2013_10_grund.html"
    page.parent.mkdir(parents=True); page.write_text("<html>")

    monkeypatch.setattr(foreskrift_parse, "parse_record",
                        lambda record, root: reg([]))
    foreskrift_source.foreskrift_parse_run("fffs/2013:10")
    assert not compress.exists(sidecar)
    assert not page.exists()


def test_foreskrift_grund_pages_enumerates_sidecars(tmp_path, monkeypatch):
    # the /grund sidecars become generate's extra page rows (the föreskrift
    # counterpart of sfs_version_pages): uri, source, path, title
    monkeypatch.setattr(layout, "ARTIFACT", tmp_path)
    fs = tmp_path / "foreskrift" / "fffs"; fs.mkdir(parents=True)
    (fs / "2013-10.json").write_text("{}")
    (fs / "2013-10.grund.json").write_text("{}")
    assert layout.foreskrift_grund_pages() == [
        ("https://lagen.nu/fffs/2013:10/grund", "foreskrift",
         str(fs / "2013-10.grund.json"),
         "FFFS 2013:10 i ursprunglig lydelse")]
    # a series slug outside the -fs suffix convention (BFNAR, RA-MS) is still
    # a valid föreskrift identity -- the slug grammar carries the exceptions
    bfnar = tmp_path / "foreskrift" / "bfnar"; bfnar.mkdir()
    (bfnar / "2002-1.grund.json").write_text("{}")
    assert layout.foreskrift_grund_pages()[0] == (
        "https://lagen.nu/bfnar/2002:1/grund", "foreskrift",
        str(bfnar / "2002-1.grund.json"), "BFNAR 2002:1 i ursprunglig lydelse")
    # a sidecar name that does not decode to a föreskrift identity is a
    # layout bug, not a page -- refuse, never guess
    (fs / "trasig.grund.json").write_text("{}")
    with pytest.raises(ValueError):
        layout.foreskrift_grund_pages()


def test_layout_grammar_covers_every_registered_fs():
    # the layout slug grammar (an -fs suffix plus named exceptions) must accept
    # every registered författningssamling -- a slug it misses falls through to
    # the SFS page branch and crashes grund-sidecar decoding, as bfnar and rams
    # once did. New series: extend layout._FS_SLUG's exceptions if needed.
    # SAMLINGAR, not REGISTRY: a registry key is a harvest *scope*
    # ("hslffs-ivo"), which is never a document's fs.
    for fs in SAMLINGAR:
        assert layout.page_relpath("https://lagen.nu/%s/2020:1" % fs) \
            == "%s/2020_1.html" % fs, fs
        assert layout.page_relpath("https://lagen.nu/%s/2020:1/grund" % fs) \
            == "%s/2020_1_grund.html" % fs, fs


def test_the_scan_books_a_fresh_document_without_a_worker(tmp_path, monkeypatch):
    # a fresh document used to cost a worker round-trip to learn it was fresh
    # (172,000 of them, 43-52 s, on an eurlex parse with nothing to parse);
    # the scan books it on the spot, dependency chain included, so `report`
    # heals the same ledger entries `ensure` would have
    _, src = make_source(tmp_path)
    _isolate_manifest(tmp_path, monkeypatch)
    first = freshness.run_action(src, "parse", ["a", "b"], 1)
    assert sorted(first.done) == [("download", "a"), ("download", "b"),
                                  ("parse", "a"), ("parse", "b")]

    again = freshness.run_action(src, "parse", ["a", "b"], 1)
    assert again.planned == [] and again.done == []
    assert sorted(set(again.fresh)) == [("download", "a"), ("download", "b"),
                                        ("parse", "a"), ("parse", "b")]

    (tmp_path / "dl" / "b.txt").write_text("HELLO AGAIN")      # rewrite one input
    lines = []
    monkeypatch.setattr(freshness.util, "status",
                        lambda done, total, msg, **kw: lines.append((done, total, msg)))
    third = freshness.run_action(src, "parse", ["a", "b"], 1)
    assert [bf for _, bf in third.planned] == ["b"]
    assert ("parse", "a") in third.fresh and ("parse", "b") not in third.fresh
    # the counter counts documents -- "a" booked fresh by the scan, then "b"
    # built -- not the (stage, basefile) pairs `fresh` holds per stage of a
    # chain, which are three by the time "b" is absorbed
    assert (2, 2, "syn parse  ran 1  err 0  b") in lines


def test_the_scan_sends_a_document_whose_bytes_did_not_change_to_the_worker(
        tmp_path, monkeypatch):
    # the scan compares size+mtime only; a file rewritten with the same
    # content (a compression migration) is "maybe stale" to it, and the
    # worker's content hash is what finds it fresh -- exactly as before
    _, src = make_source(tmp_path)
    _isolate_manifest(tmp_path, monkeypatch)
    freshness.run_action(src, "parse", ["a"], 1)
    path = tmp_path / "dl" / "a.txt"
    path.write_text(path.read_text())
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 5))
    res = freshness.run_action(src, "parse", ["a"], 1)
    assert res.done == [] and ("parse", "a") in res.fresh       # found fresh there
    # ... which shows in the manifest: the worker recorded the new mark, so
    # the next scan books it fresh without a worker
    key = freshness.manifest_key("syn", "parse", "a")
    assert key in res.updates
    again = freshness.run_action(src, "parse", ["a"], 1)
    assert again.updates == {} and ("parse", "a") in again.fresh


def _flat_source(tmp_path, n):
    """A one-stage source over `n` documents whose parse writes nothing --
    every document is stale forever, so a scan over it is all scan."""
    remote = ["doc%04d" % i for i in range(n)]
    (tmp_path / "dl").mkdir()
    for bf in remote:
        (tmp_path / "dl" / ("%s.txt" % bf)).write_text(bf)
    src = Source("syn", lambda: sorted(remote), {
        "parse": Stage("parse", lambda bf: None,
                       lambda bf: tmp_path / ("%s.out" % bf),
                       inputs=lambda bf: [tmp_path / "dl" / ("%s.txt" % bf)]),
    })
    stage.SOURCES[src.name] = src
    return sorted(remote), src


def test_the_scan_reports_progress_and_throttles(tmp_path, monkeypatch):
    # the scan reports on the usual status line (silent, it read as a hang on
    # slow storage) as each chunk of SCAN_CHUNK keys lands; a real
    # util.invocation_bar renders a full nested tqdm frame per util.status()
    # call, so it reports at most every util.REPORT_INTERVAL -- three chunks scan
    # near-instantly here. The first and last chunk always report, whatever
    # the timing.
    remote, src = _flat_source(tmp_path, 1200)
    _isolate_manifest(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(freshness.util, "status",
                        lambda done, total, msg, **kw: calls.append((done, total, msg)))
    freshness.run_action(src, "parse", remote, 1)
    scans = [c for c in calls if "checking staleness" in c[2]]
    assert len(scans) <= 3                 # per chunk at most, never per basefile
    assert scans[0][:2] == (500, 1200)     # the first chunk reports at once
    assert scans[-1] == (1200, 1200, "syn parse  checking staleness  1200 stale")


def test_scan_chunk_answers_stale_and_fresh_from_one_manifest_query(
        tmp_path, monkeypatch):
    # a chunk is the scan's unit of work: every key its chain can ask about is
    # read in one `get_many`, and the stat traffic goes through one directory
    # cache. Stale documents come back with their last build seconds (None
    # when never built), the fresh ones as the (stage, basefile) pairs
    # `report` heals, and the count of fresh documents
    _, src = make_source(tmp_path)
    _isolate_manifest(tmp_path, monkeypatch)
    stale, fresh, n_fresh = freshness._scan_chunk(src, "parse", ["a", "b"], False, False)
    assert stale == [("a", None), ("b", None)] and fresh == [] and n_fresh == 0
    freshness.run_action(src, "parse", ["a", "b"], 1)
    stale, fresh, n_fresh = freshness._scan_chunk(src, "parse", ["a", "b"], False, False)
    assert stale == [] and n_fresh == 2
    assert sorted(fresh) == [("download", "a"), ("download", "b"),
                             ("parse", "a"), ("parse", "b")]
    (tmp_path / "dl" / "b.txt").write_text("HELLO AGAIN")
    stale, fresh, n_fresh = freshness._scan_chunk(src, "parse", ["a", "b"], False, False)
    assert [bf for bf, _ in stale] == ["b"] and n_fresh == 1
    assert isinstance(stale[0][1], float)          # b was built once: its secs
    assert sorted(fresh) == [("download", "a"), ("download", "b"), ("parse", "a")]
    # --force stales everything without consulting anything
    stale, fresh, n_fresh = freshness._scan_chunk(src, "parse", ["a", "b"], True, False)
    assert [bf for bf, _ in stale] == ["a", "b"] and n_fresh == 0


class _InlineExecutor:
    """A ProcessPoolExecutor stand-in that runs each submitted job in the
    calling process and hands back a finished Future. Records what it was
    constructed with and every job, in order."""

    def __init__(self, spawned, jobs):
        self._spawned, self._jobs = spawned, jobs

    def __call__(self, **kw):
        self._spawned.append(kw)
        return self

    def submit(self, fn, job):
        self._jobs.append((fn, job))
        fut = Future()
        fut.set_result(fn(job))
        return fut

    def shutdown(self, wait=True, cancel_futures=False):
        self._spawned.append("shutdown")


def test_the_scan_fans_chunks_out_to_scan_workers(tmp_path, monkeypatch):
    # with more than one job and more than one chunk the scan runs in a pool of
    # its own: a chunk per job, in basefile order, each worker looking the
    # source up in the registry the way the build workers do and carrying the
    # run options; the parent only books what comes back. A dry run takes the
    # serial build path, so the scan pool is the only pool here.
    remote, src = _flat_source(tmp_path, 1200)
    _isolate_manifest(tmp_path, monkeypatch)
    monkeypatch.setattr(stage, "RUN", RunOptions(dry_run=True))
    spawned, jobs = [], []
    monkeypatch.setattr(util, "ProcessPoolExecutor", _InlineExecutor(spawned, jobs))
    res = freshness.run_action(src, "parse", remote, 4)
    assert [bf for _, bf in res.planned] == remote
    assert spawned[0] == {"max_workers": 3, "initializer": util._child_init,
                          "initargs": (freshness._worker_init, (stage.RUN,))}
    assert spawned[-1] == "shutdown"
    assert [list(chunk) for _fn, chunk in jobs] == [remote[:500], remote[500:1000], remote[1000:]]
    assert {(fn.func, fn.args) for fn, _chunk in jobs} == {
        (freshness._scan_job, ("syn", "parse", False, False))}
    # one job, or one chunk, and the scan stays in the parent
    spawned.clear()
    freshness.run_action(src, "parse", remote, 1)
    freshness.run_action(src, "parse", remote[:10], 4)
    assert spawned == []


def test_file_fingerprint_reports_a_labelled_staleness_scan(tmp_path, monkeypatch):
    # relate and dump open with a size+mtime pass over every artifact of the
    # source -- tens of seconds on the big ones, and silent until now, so
    # `lagen sfs relate` printed nothing at all while it ran
    paths = []
    for name in ("a", "b"):
        art = tmp_path / ("%s.json" % name)
        art.write_text("{}")
        paths.append(art)
    calls = []
    monkeypatch.setattr(freshness.util, "status",
                        lambda done, total, msg, **kw: calls.append((done, total, msg)))
    monkeypatch.setattr(freshness, "FINGERPRINT_CHUNK", 1)   # a chunk per path: one report each
    freshness.file_fingerprint(paths, label="syn relate")
    assert calls == [(1, 2, "syn relate  checking staleness"),
                     (2, 2, "syn relate  checking staleness")]


def test_stat_records_and_fingerprint_keep_the_stored_digest_stable(tmp_path):
    # the fingerprint over a file set is stored in fingerprints.json and gates
    # relate/dump/generate: splitting the stat pass out (and fanning it across
    # processes) must produce the very digest the one-pass walk did, or every
    # source re-relates once after deploy. The digest is path, size, mtime in
    # the caller's order; a compressed variant is stat'd through compress.
    a = tmp_path / "a.json"
    a.write_text("{}")
    b = tmp_path / "b.json.br"
    b.write_bytes(b"xx")
    paths = [a, tmp_path / "b.json"]
    records = freshness.stat_records(paths)
    assert records == [(str(a), 2, a.stat().st_mtime_ns),
                       (str(tmp_path / "b.json"), 2, b.stat().st_mtime_ns)]
    h = hashlib.sha256()
    for p, size, mtime_ns in records:
        h.update(("%s\x1f%d\x1f%d\x1e" % (p, size, mtime_ns)).encode())
    assert freshness.file_fingerprint(paths) == h.hexdigest()
    with pytest.raises(FileNotFoundError):
        freshness.stat_records([tmp_path / "missing.json"])


def test_file_fingerprint_stays_silent_without_a_label(tmp_path):
    # the label only adds the "checking staleness" line; the digest is the
    # same with or without it
    art = tmp_path / "a.json"
    art.write_text("{}")
    labelled = freshness.file_fingerprint([art], label="syn relate")
    assert freshness.file_fingerprint([art]) == labelled   # same digest either way


def test_up_to_date_combines_fingerprint_code_and_force(tmp_path):
    vfile = tmp_path / "code.py"; vfile.write_text("v1")
    code = (vfile,)
    manifest = {}
    wm = "wm-1"
    assert not freshness.up_to_date(manifest, "relate", "sfs", wm, code)   # no record
    freshness.record_step(manifest, "relate", "sfs", wm, code)
    freshness.recipe_version.cache_clear()
    assert freshness.up_to_date(manifest, "relate", "sfs", wm, code)       # now fresh
    assert not freshness.up_to_date(manifest, "relate", "sfs", "wm-2", code)  # data moved
    vfile.write_text("v2"); freshness.recipe_version.cache_clear()
    assert not freshness.up_to_date(manifest, "relate", "sfs", wm, code)   # code moved
    vfile.write_text("v1"); freshness.recipe_version.cache_clear()
    stage.RUN.force = True
    assert not freshness.up_to_date(manifest, "relate", "sfs", wm, code)   # --force


def test_no_deps_skips_upstream(tmp_path):
    _, src = make_source(tmp_path)
    manifest = {}

    stage.RUN.no_deps = True
    res = build_one(src, "parse", "a", manifest)  # download never run
    # parse's input (download output) is missing -> recipe errors, recorded
    assert res.errors and res.errors[0][0] == "parse"
    assert not src.stages["parse"].output("a").exists()


def test_dry_run_writes_nothing(tmp_path):
    _, src = make_source(tmp_path)
    manifest = {}

    stage.RUN.dry_run = True
    res = build_one(src, "parse", "a", manifest)
    assert [s for s, _ in res.planned] == ["download", "parse"]
    assert res.updates == {}
    assert not src.stages["parse"].output("a").exists()


# --------------------------------------------------------------------------
# run instrumentation: the ledger / errors.json / status.json written through
# lib.runlog. Driven end-to-end through main() over the synthetic source
# (registered into SOURCES, its state files redirected to tmp_path), -j1 so the
# child processes -- which re-import build fresh and wouldn't see the synthetic
# source -- are never spawned.
# --------------------------------------------------------------------------


def build_source(tmp_path, *, fail=(), skip=()):
    """A download->parse synthetic source whose parse raises ValueError for the
    basefiles in `fail` and SkipDocument for those in `skip` (both mutable sets
    so a test can toggle them and re-run)."""
    remote = {"a": "hello", "b": "world"}
    for d in ("dl", "out"):
        (tmp_path / d).mkdir(exist_ok=True)

    def dl_out(bf):
        return tmp_path / "dl" / ("%s.txt" % bf)

    def out(bf):
        return tmp_path / "out" / ("%s.txt" % bf)

    def dl_run(bf):
        dl_out(bf).write_text(remote[bf])

    def parse_run(bf):
        if bf in fail:
            raise ValueError("boom %s" % bf)
        if bf in skip:
            raise SkipDocument("empty %s" % bf)
        out(bf).write_text(dl_out(bf).read_text().upper())

    return Source("syn", lambda: sorted(remote), {
        "download": Stage("download", dl_run, dl_out),
        "parse": Stage("parse", parse_run, out, depends="download",
                       inputs=lambda bf: [dl_out(bf)]),
    })


@pytest.fixture
def wire(monkeypatch, tmp_path):
    """Register a source and redirect every build state file into tmp_path."""
    bd = tmp_path / ".build"
    mock_sources = {}
    monkeypatch.setattr(build, "SOURCES", mock_sources)
    monkeypatch.setattr(stage, "SOURCES", mock_sources)   # what a scan job looks its source up in

    def _wire(src):
        mock_sources[src.name] = src
        monkeypatch.setattr(freshness, "RUNS", bd / "runs.ndjson")
        monkeypatch.setattr(freshness, "ERRORS", bd / "errors.json")
        monkeypatch.setattr(freshness, "STATUS", bd / "status.json")
        monkeypatch.setattr(freshness, "MANIFEST", bd / "manifest.json")
        monkeypatch.setattr(freshness, "MANIFEST_DB", bd / "manifest.sqlite")
        monkeypatch.setattr(freshness, "FINGERPRINTS", bd / "fingerprints.json")
        monkeypatch.setattr(dump, "RECORDS_DIR", bd)
        monkeypatch.setattr(freshness, "_MANIFEST_CACHE", None)
        monkeypatch.setattr(freshness, "_FINGERPRINTS_CACHE", None)
        monkeypatch.setattr(freshness, "RUN_ID", None)
    return _wire


def _events(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def _materialise_downloads(src):
    """Run the download stage for every basefile so a later `parse` runs over
    ready inputs -- a cold parse would otherwise recurse into download and fold
    those extra runs into the parse segment (the documented cosmetic limit)."""
    for bf in src.list_basefiles():
        src.stages["download"].run(bf)


def test_run_writes_start_segment_end(wire, tmp_path):
    src = build_source(tmp_path)
    wire(src)
    _materialise_downloads(src)
    build.main(["syn", "parse", "-j1"])

    events = _events(freshness.RUNS)
    assert events[0]["event"] == "run-start"
    assert events[0]["argv"] == ["lagen", "syn", "parse", "-j1"]
    assert events[-1]["event"] == "run-end"
    assert events[-1]["ok"] is True and events[-1]["errors"] == 0
    (seg,) = [e for e in events if e["event"] == "segment"]
    assert seg["step"] == "parse" and seg["source"] == "syn"
    assert seg["total"] == 2 and seg["ran"] == 2 and seg["status"] == "ok"
    # a full-source run writes the cheap status cell
    cell = runlog.read_status(freshness.STATUS)["syn"]["parse"]
    assert cell["total"] == 2 and cell["fresh"] == 2 and cell["failed"] == 0


def test_failing_recipe_lands_in_errors_and_clears(wire, tmp_path):
    fail = {"b"}
    wire(build_source(tmp_path, fail=fail))
    with pytest.raises(SystemExit):        # a failed doc exits non-zero
        build.main(["syn", "parse", "-j1"])

    errors = runlog.read_errors(freshness.ERRORS)
    assert "syn/parse/b" in errors and "syn/parse/a" not in errors
    entry = errors["syn/parse/b"]
    assert entry["error"].startswith("ValueError: boom b")
    assert "ValueError" in entry["traceback"]      # a real captured traceback
    assert _events(freshness.RUNS)[-1]["ok"] is False

    # fixing the input and re-running heals the entry (self-healing store)
    fail.clear()
    build.main(["syn", "parse", "-j1"])
    assert "syn/parse/b" not in runlog.read_errors(freshness.ERRORS)


def test_failing_run_prints_a_closing_summary_naming_the_failure(wire, tmp_path,
                                                                capsys):
    # `lagen all rebuild && sync-up` sees only the exit code once the actual
    # failure has scrolled off screen -- the closing summary is what answers
    # "why" without having to scroll back or open errors.json by hand
    wire(build_source(tmp_path, fail={"b"}))
    with pytest.raises(SystemExit):
        build.main(["syn", "parse", "-j1"])
    err = capsys.readouterr().err
    assert "lagen exited with errors -- 1 step(s) failed this run:" in err
    assert "parse syn: 1 error(s)" in err
    assert "b: ValueError: boom b" in err


def test_closing_summary_says_nothing_failed_when_a_crash_left_no_segment(
        wire, tmp_path, monkeypatch, capsys):
    # an uncaught exception before any step could be tallied must not print an
    # empty (and misleadingly reassuring) step list beside the non-zero exit
    wire(build_source(tmp_path))

    def _boom(*a, **kw):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(build, "_dispatch", _boom)
    with pytest.raises(RuntimeError):
        build.main(["syn", "parse", "-j1"])
    err = capsys.readouterr().err
    assert "recorded no failed step" in err


def test_dry_run_writes_no_state_files(wire, tmp_path):
    wire(build_source(tmp_path))
    build.main(["syn", "parse", "-n", "-j1"])
    assert not freshness.RUNS.exists()
    assert not freshness.ERRORS.exists()
    assert not freshness.STATUS.exists()
    assert freshness.RUN_ID is None            # no run id minted for a dry run


def test_dry_run_plans_the_corpus_verbs_and_writes_nothing(wire, tmp_path,
                                                          monkeypatch):
    """`lagen all rebuild -n` plans the corpus verbs too. relate/index/dump/
    generate each print what they would do and return before their first write
    or network call -- they used to ignore --dry-run entirely and rebuild the
    catalog, the index, the dumps and the site for real after printing the
    parse plan."""
    src = dataclasses.replace(build_source(tmp_path), artifacts=lambda: [])
    wire(src)
    data = tmp_path / "corpus"
    monkeypatch.setattr(layout, "CATALOG", data / "catalog.sqlite")
    monkeypatch.setattr(corpus, "DUMPS", data / "dumps")
    monkeypatch.setattr(layout, "GENERATED", data / "generated")
    stage.RUN.dry_run = True

    def aggregates(con, *, full):
        raise AssertionError("a dry run must not write the aggregate pages")

    assert corpus.cmd_all({"syn": src}, ["syn"], 1, whole_corpus=True,
                          aggregates=aggregates) is False
    assert not data.exists()


def test_dry_run_after_pipeline_emits_no_second_run(wire, tmp_path):
    # RUN_ID/RUN_ERRORS reset at the top of main() so a --dry-run (or any
    # non-pipeline verb) after a real run never inherits the stale id and emits a
    # phantom second run-end into the ledger
    src = build_source(tmp_path)
    wire(src)
    _materialise_downloads(src)
    build.main(["syn", "parse", "-j1"])
    before = _events(freshness.RUNS)
    build.main(["syn", "parse", "-n", "-j1"])       # dry run
    assert _events(freshness.RUNS) == before            # nothing appended
    assert freshness.RUN_ID is None


def test_clean_run_reports_ok_despite_prior_unrelated_failures(wire, tmp_path):
    # run-end's ok/errors reflect THIS run's segment errors, not the corpus-wide
    # currently-failing count: a stale unrelated errors.json entry must not make a
    # clean targeted run read as failed
    src = build_source(tmp_path)
    wire(src)
    runlog.apply_outcomes(freshness.ERRORS, "other", [("parse", "x", "boom", "tb")],
                          [], "old-run")            # pre-existing unrelated failure
    _materialise_downloads(src)
    build.main(["syn", "parse", "-j1"])
    end = _events(freshness.RUNS)[-1]
    assert end["event"] == "run-end"
    assert end["ok"] is True and end["errors"] == 0
    # the corpus-wide failing count still lives in errors.json, untouched
    assert "other/parse/x" in runlog.read_errors(freshness.ERRORS)


def test_skipdocument_counted_as_skipdoc(wire, tmp_path):
    wire(build_source(tmp_path, skip={"b"}))
    build.main(["syn", "parse", "-j1"])
    (seg,) = [e for e in _events(freshness.RUNS) if e["event"] == "segment"]
    assert seg["skipdoc"] == 1
    # a deliberate skip is not a failure and leaves no errors.json entry
    assert "syn/parse/b" not in runlog.read_errors(freshness.ERRORS)
    assert runlog.read_status(freshness.STATUS)["syn"]["parse"]["empty"] == 1


def test_cli_expands_a_bare_name_to_a_fan_out_stage_s_own_keys(wire, tmp_path):
    # "lagen sfs versions 1999:1229" names a statute, not a literal dispatch
    # key -- a fan-out stage's real keys are "<statute>@<version>" (see
    # Stage.list_basefiles), so the CLI must expand the given name to every
    # one of that stage's own keys under it, not dispatch the literal string
    built = []
    src = Source("syn", lambda: ["1999:1229", "2003:466"], {
        "versions": Stage(
            "versions", lambda k: built.append(k),
            lambda k: tmp_path / (k.replace("@", "_") + ".out"),
            list_basefiles=lambda: ["1999:1229@a", "1999:1229@b", "2003:466@a"]),
    })
    wire(src)
    build.main(["syn", "versions", "1999:1229", "-f", "-j1"])
    assert sorted(built) == ["1999:1229@a", "1999:1229@b"]


def test_cli_rejects_a_name_a_fan_out_stage_has_no_document_for(wire, tmp_path):
    # a typo ("1999:122") matches no key; before, the one missing input
    # failed its document -- it must not become a clean zero-document run
    src = Source("syn", lambda: ["1999:1229"], {
        "versions": Stage("versions", lambda k: None, lambda k: tmp_path / "x",
                          list_basefiles=lambda: ["1999:1229@a"]),
    })
    wire(src)
    with pytest.raises(SystemExit) as exc_info:
        build.main(["syn", "versions", "1999:122", "-j1"])
    assert "no such document(s): 1999:122" in str(exc_info.value)


def test_after_hooks_do_not_run_under_dry_run(wire, tmp_path):
    # a dry run does no work at all -- the versions hooks parse and write
    # whatever the (unbuilt) fan-out left missing, so under -n they would do
    # the whole stage's work serially in the main process
    hooked = []
    src = build_source(tmp_path)
    src.after = {"parse": (lambda: hooked.append(1),)}
    wire(src)
    _materialise_downloads(src)
    build.main(["syn", "parse", "-n", "-j1"])
    assert hooked == []
    build.main(["syn", "parse", "-j1"])
    assert hooked == [1]


def test_targeted_run_leaves_status_cell_untouched(wire, tmp_path):
    wire(build_source(tmp_path))
    build.main(["syn", "parse", "-j1"])            # full run writes the cell
    before = freshness.STATUS.read_text()

    # a targeted single-basefile run must NOT clobber the source-wide cell
    build.main(["syn", "parse", "a", "-f", "-j1"])
    assert freshness.STATUS.read_text() == before
    # ... yet it still ran as its own run: the µs-resolution ids keep the two
    # back-to-back runs distinct in the ledger (newest first)
    runs = runlog.read_runs(freshness.RUNS)
    assert len(runs) == 2
    assert runs[0]["argv"] == ["lagen", "syn", "parse", "a", "-f", "-j1"]


def test_fingerprint_skipped_step_emits_skipped_segment(wire, tmp_path, monkeypatch):
    src = build_source(tmp_path)
    wire(src)
    _materialise_downloads(src)                    # stable parse inputs across runs
    # rebuild's derived steps need the real catalog/layout; stub them out so the
    # test isolates the parse fingerprint gate
    for fn in ("cmd_relate", "cmd_dump", "cmd_generate"):
        monkeypatch.setattr(corpus, fn, lambda *a, **k: None)
    # cmd_index reports whether any unit failed to index, and cmd_all folds that
    # into the run's verdict -- the stub has to honour the same contract
    monkeypatch.setattr(corpus, "cmd_index", lambda *a, **k: False)
    build.main(["syn", "rebuild", "-j1"])          # parse runs, records fingerprint
    build.main(["syn", "rebuild", "-j1"])          # unchanged -> parse skipped

    skipped = [e for e in _events(freshness.RUNS) if e["event"] == "segment"
               and e["step"] == "parse" and e["status"] == "skipped"]
    assert skipped and skipped[-1]["source"] == "syn"


def test_all_download_skips_derived_sources(wire, tmp_path, monkeypatch):
    harvest_called = []
    def harvest_run(scopes):
        harvest_called.append(scopes)

    src1 = Source("syn_harvest", lambda: [], {}, harvest=harvest_run, origin="http://example.com")
    src2 = Source("syn_derived", lambda: [], {}) # no harvest, no download stage
    
    wire(src1)
    monkeypatch.setitem(build.SOURCES, src2.name, src2)
    
    build.main(["all", "download", "-j1"])
    assert harvest_called == [[]]


def test_a_download_segment_records_what_the_harvest_found(wire, tmp_path,
                                                           monkeypatch):
    """A harvest returns `(seen, changed)` and the ledger keeps it as the
    segment's (total, ran).

    Every source computed those two numbers and printed them; `_run_harvest`
    called the harvest for its side effects and emitted the segment with
    neither, so all 70 download segments on prod carried total=null, ran=null
    and the dashboard could not say what a nightly download brought in."""
    src = Source("syn_counts", lambda: [], {}, harvest=lambda scopes: (312, 7),
                 origin="http://example.com")
    wire(src)
    build.main(["all", "download", "-j1"])
    seg = [e for e in _events(freshness.RUNS) if e["event"] == "segment"
           and e["step"] == "download" and e["source"] == "syn_counts"][-1]
    assert (seg["total"], seg["ran"]) == (312, 7)


def test_dv_harvest_fails_the_run_when_the_namedcases_refresh_fails(
        wire, tmp_path, monkeypatch):
    """A failed named-rättsfall refresh is an outcome of the harvest, so it
    fails the source. It used to be caught, logged and swallowed: the ledger
    kept a red `namedcases` segment while `lagen dv download` exited 0, so a
    snapshot that had stopped refreshing showed up on no ops surface."""
    dv = dv_source.SOURCES[0]
    wire(dv)
    monkeypatch.setattr(freshness, "RUN_ID", "test-run")
    monkeypatch.setattr(dv_source.download, "sync", lambda root, full=False: (3, 0))
    monkeypatch.setattr(dv_source, "dv_namedcases", _raise_request_error)

    assert corpus._run_harvest(dv, []) is True
    steps = [(e["step"], e["source"], e["status"]) for e in _events(freshness.RUNS)
             if e["event"] == "segment"]
    assert ("namedcases", "dv", "errors") in steps
    assert ("download", "dv", "errors") in steps


def test_a_failed_harvest_is_listed_under_its_run(wire, tmp_path, capsys):
    """A harvest failure reaches errors.json and `lagen all runs`.

    It used to reach only the traceback on stderr, which the nightly cron
    writes to a log on the host. The ledger said "download sfs: 1 error(s)"
    and nothing a reader inside the container could open said why."""
    calls = []

    def harvest(scopes):
        calls.append(scopes)
        if len(calls) == 1:
            raise requests.exceptions.ConnectTimeout("upstream timed out\nsecond line")
        return (1, 0)

    wire(Source("syn_fail", lambda: [], {}, harvest=harvest,
                origin="http://example.com"))
    with pytest.raises(SystemExit):
        build.main(["all", "download", "-j1"])
    entry = runlog.read_errors(freshness.ERRORS)["syn_fail/download/all"]
    assert entry["error"].startswith("ConnectTimeout: upstream timed out")
    assert "harvest" in entry["traceback"]

    capsys.readouterr()
    build.main(["all", "runs", "1"])
    assert ("    syn_fail/download/all: ConnectTimeout: upstream timed out\n"
            in capsys.readouterr().out)

    build.main(["all", "download", "-j1"])     # the next harvest succeeds
    assert runlog.read_errors(freshness.ERRORS) == {}


def test_a_listing_that_cannot_be_read_fails_the_harvest(wire, tmp_path):
    """`walk` carries on past a dead listing, so its harvest returned (0, 0) and
    the ledger called an upstream outage ok (kkvdomar, 2026-12-25)."""
    listings = [requests.exceptions.ConnectTimeout("upstream timed out"),
                net.BudgetExceeded("budget spent")]

    def sync(scopes):
        def rows():
            raise listings.pop(0)
            yield
        result = harvest.walk(rows(), resolve=lambda item: True,
                              item_key=lambda item: None, watermark=None)
        return result.seen, result.new

    wire(Source("syn_down", lambda: [], {}, harvest=sync,
                origin="http://example.com"))
    with pytest.raises(SystemExit):
        build.main(["all", "download", "-j1"])
    seg = [e for e in _events(freshness.RUNS) if e["event"] == "segment"][-1]
    assert (seg["status"], seg["errors"], seg["total"]) == ("errors", 1, 0)
    assert runlog.read_errors(freshness.ERRORS)["syn_down/download/all"][
        "error"].startswith("listing not read: ConnectTimeout: upstream")

    build.main(["all", "download", "-j1"])     # a spent budget is no failure
    assert runlog.read_errors(freshness.ERRORS) == {}


def _raise_request_error(*_args, **_kwargs):
    raise requests.exceptions.ConnectionError("HD's list is unreachable")


def test_a_dry_run_harvest_counts_nothing(wire, tmp_path, monkeypatch):
    """A harvest that returns nothing -- every source's `--dry-run` path --
    records null counts rather than zeroes. "Nothing was downloaded" and "we
    did not look" are different facts, and a zero would read as the first."""
    src = Source("syn_none", lambda: [], {}, harvest=lambda scopes: None,
                 origin="http://example.com")
    wire(src)
    build.main(["all", "download", "-j1"])
    seg = [e for e in _events(freshness.RUNS) if e["event"] == "segment"
           and e["step"] == "download" and e["source"] == "syn_none"][-1]
    assert (seg["total"], seg["ran"]) == (None, None)


def test_scope_totals_sum_across_sub_corpora():
    """avg sweeps five organs, rs and föreskrift their agencies, eurlex its
    sectors: each sync answers per scope and the ledger wants the run's total."""
    assert stage.sum_scope_totals(
        {"jo": (100, 3), "jk": (50, 1), "arn": (7, 0)}) == (157, 4)
    assert stage.sum_scope_totals({}) == (0, 0)


def test_all_download_contains_harvest_exceptions(wire, tmp_path, monkeypatch):
    harvests = {}
    def harvest1(scopes):
        harvests["syn1"] = scopes
        raise ValueError("syn1 harvest crash")
        
    def harvest2(scopes):
        harvests["syn2"] = scopes
        
    src1 = Source("syn1", lambda: [], {}, harvest=harvest1, origin="http://example.com")
    src2 = Source("syn2", lambda: [], {}, harvest=harvest2, origin="http://example.com")
    
    wire(src1)
    monkeypatch.setitem(build.SOURCES, src2.name, src2)
    
    with pytest.raises(SystemExit) as exc_info:
        build.main(["all", "download", "-j1"])
        
    assert exc_info.value.code == 1
    assert "syn1" in harvests
    assert "syn2" in harvests


def test_all_all_contains_harvest_exceptions(wire, tmp_path, monkeypatch):
    harvests = {}
    def harvest1(scopes):
        harvests["syn1"] = scopes
        raise ValueError("syn1 harvest crash")
        
    def harvest2(scopes):
        harvests["syn2"] = scopes
        
    src1 = Source("syn1", lambda: [], {}, harvest=harvest1, origin="http://example.com")
    src2 = Source("syn2", lambda: [], {}, harvest=harvest2, origin="http://example.com")
    
    wire(src1)
    monkeypatch.setitem(build.SOURCES, src2.name, src2)
    
    # Stub rebuild's derived steps
    for fn in ("cmd_relate", "cmd_dump", "cmd_generate"):
        monkeypatch.setattr(corpus, fn, lambda *a, **k: None)
    # cmd_index reports whether any unit failed to index, and cmd_all folds that
    # into the run's verdict -- the stub has to honour the same contract
    monkeypatch.setattr(corpus, "cmd_index", lambda *a, **k: False)
        
    with pytest.raises(SystemExit) as exc_info:
        build.main(["all", "all", "-j1"])
        
    assert exc_info.value.code == 1
    assert "syn1" in harvests
    assert "syn2" in harvests


def test_rebuild_survives_an_unreachable_cluster(wire, tmp_path, monkeypatch,
                                                 capsys):
    """`lagen all rebuild` with OpenSearch down: the index step fails once (the
    first connection attempt already says no source can be synced, so no
    per-source retry), dump and generate still run, the exit code is 1 and the
    failure summary names the step -- the run used to die on the traceback with
    dump and generate never reached."""
    src = Source("syn", lambda: [], {})
    wire(src)
    ran = []
    monkeypatch.setattr(corpus, "cmd_relate", lambda *a, **k: ran.append("relate"))
    monkeypatch.setattr(corpus, "cmd_dump", lambda *a, **k: ran.append("dump"))
    monkeypatch.setattr(corpus, "cmd_generate",
                        lambda *a, **k: ran.append("generate"))

    def dead_cluster(*a, **k):
        raise OpenSearchConnectionError("N/A", "connection refused", None)

    monkeypatch.setattr(corpus, "cmd_index", dead_cluster)
    with pytest.raises(SystemExit) as exc_info:
        build.main(["all", "rebuild", "-j1"])
    assert exc_info.value.code == 1
    assert ran == ["relate", "dump", "generate"]
    err = capsys.readouterr().err
    assert "connection refused" in err
    assert "index __cluster__: 1 error(s)" in err


def test_rebuild_does_not_absorb_a_non_cluster_index_failure(wire, tmp_path,
                                                             monkeypatch):
    # only the client's own exceptions are the cluster's fault; a KeyError
    # from an artifact projection is a bug and still ends the run
    src = Source("syn", lambda: [], {})
    wire(src)
    monkeypatch.setattr(corpus, "cmd_relate", lambda *a, **k: None)

    def broken_projection(*a, **k):
        raise KeyError("uri")

    monkeypatch.setattr(corpus, "cmd_index", broken_projection)
    with pytest.raises(KeyError):
        build.main(["all", "rebuild", "-j1"])


def test_explicit_derived_download_errors(wire, tmp_path, monkeypatch):
    src = Source("syn_derived", lambda: [], {}) # no harvest, no download stage
    wire(src)
    with pytest.raises(SystemExit) as exc_info:
        build.main(["syn_derived", "download", "-j1"])
    assert exc_info.value.code == 2


def _opensearch_up():
    u = urlparse(config.OPENSEARCH_URL)
    try:
        socket.create_connection((u.hostname, u.port or 9200), timeout=0.5).close()
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _opensearch_up(),
                    reason="cmd_index needs a running OpenSearch (OPENSEARCH_URL)")
def test_cmd_relate_index_dump_skip_non_artifact_sources(monkeypatch, tmp_path):
    # Setup build context (CATALOG, watermarks, etc. mapped to tmp_path)
    monkeypatch.setattr(build, "SOURCES", {})
    monkeypatch.setattr(layout, "CATALOG", tmp_path / "catalog.sqlite")
    monkeypatch.setattr(freshness, "FINGERPRINTS", tmp_path / "fingerprints.json")
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(freshness, "ERRORS", tmp_path / "errors.json")
    monkeypatch.setattr(freshness, "STATUS", tmp_path / "status.json")
    freshness.start_run(os.getpid())     # as `build.main` does before dispatch

    # Register a source with no `artifacts` lister (similar to remisser)
    src = Source("non_artifact_src", lambda: [], {})
    monkeypatch.setitem(build.SOURCES, src.name, src)

    # Running cmd_relate, cmd_index, cmd_dump should skip it without raising KeyError
    corpus.cmd_relate(build.SOURCES, ["non_artifact_src"])
    corpus.cmd_index(build.SOURCES, ["non_artifact_src"])
    corpus.cmd_dump(build.SOURCES, ["non_artifact_src"])


def test_cmd_dump_announces_one_step_per_source(monkeypatch, tmp_path):
    # the outer bar counts steps the verb's own loop enters, so cmd_dump has to
    # announce them itself -- the CLI only opens the bar around it
    monkeypatch.setattr(freshness, "FINGERPRINTS", tmp_path / "fingerprints.json")
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(corpus, "DUMPS", tmp_path / "dumps")
    monkeypatch.setattr(dump, "RECORDS_DIR", tmp_path / ".build")
    sources = {}
    for name in ("one", "two"):
        art = tmp_path / ("%s.json" % name)
        art.write_text('{"uri": "x"}')
        sources[name] = Source(name, lambda: [], {},
                               artifacts=lambda art=art: [art])
    labels = []
    monkeypatch.setattr(corpus.util, "step",
                        lambda label: labels.append(label) or contextlib.nullcontext())
    corpus.cmd_dump(sources, ["one", "two"])
    assert labels == ["one dump", "two dump"]


def test_cmd_dump_writes_nothing_for_a_source_not_republished(monkeypatch, tmp_path):
    # lawreview's articles belong to the journals: the source relates, but
    # `/dumps/` must never hold its full text
    monkeypatch.setattr(freshness, "FINGERPRINTS", tmp_path / "fingerprints.json")
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(corpus, "DUMPS", tmp_path / "dumps")
    monkeypatch.setattr(dump, "RECORDS_DIR", tmp_path / ".build")
    art = tmp_path / "a.json"
    art.write_text('{"uri": "x"}')
    source = Source("undumped", lambda: [], {}, artifacts=lambda: [art],
                    republished=False)
    corpus.cmd_dump({"undumped": source}, ["undumped"])
    assert not list((tmp_path / "dumps").glob("*"))
    # the plan counts no dump step for it, but still relates it
    assert not corpus.runs_step(source, "dump")
    assert corpus.runs_step(source, "relate")


def test_the_lawreview_source_is_not_republished():
    assert build.SOURCES["lawreview"].republished is False
    assert "lawreview" in stage.withheld()


def test_rebuild_after_commit_drives_the_right_stages(monkeypatch):
    # the inline editor's post-commit rebuild (build.rebuild_after_commit) runs
    # synchronously inside the commit request, so its argument-shaping glue --
    # host mapping, host_uri/page_url, layout.artifact, the only=/source= into
    # cmd_generate -- must be correct or the commit lands but the page 500s. Spy
    # the pipeline stages (their own coverage is elsewhere) and assert the glue.
    parsed, related, generated = [], [], []
    monkeypatch.setattr(wiki_source, "kommentar_parse_run", lambda bf: parsed.append(("kommentar", bf)))
    monkeypatch.setattr(wiki_source, "begrepp_parse_run", lambda bf: parsed.append(("begrepp", bf)))
    monkeypatch.setattr(site_source, "site_parse_run", lambda bf: parsed.append(("site", bf)))
    monkeypatch.setattr(corpus, "cmd_relate",
                        lambda sources, names, force=None, jobs=1: related.append(list(names)))
    monkeypatch.setattr(
        corpus, "cmd_generate",
        lambda sources, only=None, source=None, jobs=1, force=False, aggregates=None:
            generated.append((only, source, force)))

    urls = build.rebuild_after_commit([
        {"kind": "kommentar", "basefile": "1962:700"},     # SFS host
        {"kind": "kommentar", "basefile": "32024R2847"},   # eurlex host (CELEX)
        {"kind": "begrepp", "basefile": "Avtal"},
        {"kind": "site", "basefile": "om/kontakt"},
    ])

    assert parsed == [("kommentar", "1962:700"), ("kommentar", "32024R2847"),
                      ("begrepp", "Avtal"), ("site", "om/kontakt")]
    assert related == [["kommentar", "begrepp"]]           # site carries no catalog rows
    # each host page regenerated by its own source, scoped to its artifact path,
    # and FORCED: the page is dirty by construction (the request just committed
    # an edit onto it), so the freshness signature must not be consulted --
    # a fresh-judged host page would ship the response without the edit live
    assert (generated == [
        ({str(layout.artifact("sfs", "1962:700"))}, "sfs", True),
        ({str(layout.artifact("eurlex", "32024R2847"))}, "eurlex", True),
        ({str(layout.artifact("begrepp", "Avtal"))}, "begrepp", True),
        (None, "site", False),           # write_site rewrites unconditionally
    ])
    # the public URLs the endpoint reports back
    assert urls == ["/1962:700", "/celex/32024R2847", "/begrepp/Avtal", "/om/kontakt"]


# --------------------------------------------------------------------------
# catalog_root (catalog off data_root) + the full-rebuild scratch/swap
# --------------------------------------------------------------------------

def _fake_sfs_artifact(data_root):
    """A minimal SFS artifact on disk under `data_root`, returning its path."""
    art = data_root / "sfs" / "artifact" / "9999" / "1.json"
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_text(json.dumps({"uri": "https://lagen.nu/9999:1", "kind": "law",
                               "label": "9999:1", "title": "Testlag", "body": []}))
    return art


def test_catalog_records_and_resolves_separated_data_root(tmp_path):
    """When the catalog lives outside the corpus (catalog_root != data_root), a
    rebuild records the absolute corpus root so stored (relative) artifact paths
    still resolve; a colocated build records nothing and falls back to the file's
    own directory (keeping the catalog rsync-portable)."""

    data_root = tmp_path / "corpus"
    data_root.mkdir()
    art = _fake_sfs_artifact(data_root)

    # separated: catalog on its own (fast) root, corpus elsewhere
    cat_root = tmp_path / "fast"
    cat_root.mkdir()
    db = cat_root / "catalog.sqlite"
    catalog.rebuild(db, "sfs", [art], data_root=data_root, exclusive=True)
    con = catalog.connect(db)
    assert catalog.data_root(con) == data_root
    stored = con.execute("SELECT path FROM documents WHERE source='sfs'").fetchone()[0]
    assert not os.path.isabs(stored)                       # stored data_root-relative
    assert catalog.load_artifact(catalog.data_root(con), stored)["title"] == "Testlag"
    con.close()

    # colocated: no meta row, so data_root falls back to the file's parent
    db2 = data_root / "catalog.sqlite"
    catalog.rebuild(db2, "sfs", [art], data_root=data_root)
    con2 = catalog.connect(db2)
    assert con2.execute("SELECT value FROM meta WHERE key='data_root'").fetchone() is None
    assert catalog.data_root(con2) == data_root
    con2.close()


def test_cmd_relate_full_rebuild_builds_via_scratch_and_swaps(monkeypatch, tmp_path,
                                                               capsys):
    """A missing catalog and (--force + whole corpus) each trigger a full rebuild
    that builds a scratch file and atomically swaps it in, leaving no `.building`
    file behind; an incremental relate writes in place and never makes a scratch."""

    data_root = tmp_path / "corpus"
    data_root.mkdir()
    art = _fake_sfs_artifact(data_root)
    cat = tmp_path / "fast" / "catalog.sqlite"          # parent doesn't exist yet

    monkeypatch.setattr(corpus, "DATA", data_root)
    monkeypatch.setattr(layout, "CATALOG", cat)
    monkeypatch.setattr(freshness, "FINGERPRINTS", tmp_path / "wm.json")
    # a full rebuild names its scratch after the run: `build.main` mints the id
    # before it dispatches, and calling the verb directly has to do the same
    freshness.start_run(os.getpid())
    # the scratch carries the run id, so no two runs can pick the same name
    scratch = writerlock.scratch_name(cat, freshness.RUN_ID)
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(freshness, "ERRORS", tmp_path / "err.json")
    monkeypatch.setattr(freshness, "STATUS", tmp_path / "status.json")
    # the whole relatable corpus is just this one source, so `relate sfs` == "all".
    # A second, artifact-less source contributes a stub `relate_cross`, so the
    # cross-document block's (counts, warnings) contract is exercised; the
    # corpus-wide passes run over an empty annstore tree.
    sources = {"sfs": Source("sfs", lambda: [], {}, artifacts=lambda: [art]),
               "x": Source("x", lambda: [], {}, relate_cross=lambda con, jobs=1: (
                   {"stub rows contributed": 1}, ["stub warning line"]))}
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(annstore, "tree", lambda s: empty)
    # count swaps so we can tell a full rebuild (scratch+swap) from an incremental
    swaps = []
    real_swap = corpus._swap_catalog
    monkeypatch.setattr(corpus, "_swap_catalog",
                        lambda s, d: (swaps.append(d), real_swap(s, d))[1])

    # 1) missing catalog -> full rebuild via scratch+swap
    assert not cat.exists()
    corpus.cmd_relate(sources, ["sfs"])
    assert cat.exists() and not scratch.exists()
    assert len(swaps) == 1
    out = capsys.readouterr().out
    assert "relate: 1 stub rows contributed" in out
    assert "relate: stub warning line" in out
    con = catalog.connect(cat)
    assert con.execute("SELECT COUNT(*) FROM documents WHERE source='sfs'").fetchone()[0] == 1
    # separated layout -> the corpus root was recorded and resolves
    assert catalog.data_root(con) == data_root
    con.close()

    # 2) --force over the whole corpus -> full rebuild again (a second swap)
    stage.RUN.force = True
    corpus.cmd_relate(sources, ["sfs"])
    stage.RUN.force = False
    assert cat.exists() and not scratch.exists()
    assert len(swaps) == 2

    # 3) incremental (catalog present, no force) -> in place, no scratch, no swap
    corpus.cmd_relate(sources, ["sfs"])
    assert not scratch.exists()
    assert len(swaps) == 2


def test_swap_catalog_discards_stale_wal_of_old_catalog(tmp_path):
    """The atomic swap must quiesce the *old* catalog's WAL first. A live catalog is
    in WAL mode (any incremental relate leaves it so) and the serving layer keeps a
    `-wal`/`-shm` beside it; SQLite pairs a `-wal` with a database by filename, so a
    stale one left after the rename is silently re-applied onto the swapped-in file
    -- serving a corrupt old/new mix that `integrity_check` still calls "ok". Guards
    against a regression where `_swap_catalog` renames without discarding sidecars."""
    dest = tmp_path / "catalog.sqlite"
    # an old catalog in WAL mode with committed-but-uncheckpointed frames (tag OLD),
    # left open like a live serving connection so the sidecars persist through swap
    live = sqlite3.connect(dest)
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("CREATE TABLE d (uri TEXT, tag TEXT)")
    live.executemany("INSERT INTO d VALUES (?,?)", [(f"u{i}", "OLD") for i in range(200)])
    live.commit()
    assert dest.with_name("catalog.sqlite-wal").exists()   # the hazard is present
    reader = sqlite3.connect("file:%s?mode=ro" % dest, uri=True)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM d").fetchone()    # a reader mid-transaction

    # a freshly built scratch (journal OFF, single file) with tag NEW
    scratch = dest.with_name("catalog.sqlite.building")
    sc = sqlite3.connect(scratch)
    sc.execute("PRAGMA journal_mode=OFF")
    sc.execute("CREATE TABLE d (uri TEXT, tag TEXT)")
    sc.executemany("INSERT INTO d VALUES (?,?)", [(f"u{i}", "NEW") for i in range(200)])
    sc.commit()
    sc.close()

    corpus._swap_catalog(scratch, dest)

    fresh = sqlite3.connect("file:%s?mode=ro" % dest, uri=True)
    assert fresh.execute("SELECT DISTINCT tag FROM d").fetchall() == [("NEW",)]
    assert fresh.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not dest.with_name("catalog.sqlite-wal").exists()
    assert not dest.with_name("catalog.sqlite-shm").exists()
    fresh.close()
    reader.close()
    live.close()


def test_fa_soukb_scans_passes_politeness(monkeypatch):
    called = {}

    def fake_sync(root, limit=None, delay=None):
        called["delay"] = delay
        return 0, 0

    monkeypatch.setattr(fa_soukb, "sync", fake_sync)
    forarbete_source.fa_soukb_scans([])
    assert called.get("delay") == stage.POLITENESS



def _fake_pool(deliver=(), corpse=None, late=(), inflight=None):
    """A `multiprocessing.Pool` stand-in for the dead-worker paths: apply_async
    delivers the results of the basefiles in `deliver` at once, delivers each
    ``(basefile, delay)`` in `late` from a timer, and never delivers the rest
    (a worker that died mid-document). `corpse` is the basefile a dead
    worker's slot file names, written the moment it is dispatched (see
    `_worker`). `_pool` is empty: every worker is gone, so any slot is a
    corpse to attribute."""
    class FakePool:
        _pool = ()

        def __init__(self, *a, **kw):
            self.closed = self.joined = False
            self.unanswered = False
        def __enter__(self): return self
        def __exit__(self, exc_type, *_a):
            if exc_type is None:
                assert self.joined == (not self.unanswered), "join only a fully drained pool"
            return False

        def close(self):
            self.closed = True

        def join(self):
            assert self.closed
            assert not self.unanswered, "joining a pool with a lost result would hang"
            self.joined = True

        def apply_async(self, _fn, args, callback=None, error_callback=None):
            _source, _action, bf = args[0]
            if bf not in deliver and not any(name == bf for name, _ in late):
                self.unanswered = True
            if bf == corpse:
                (inflight / "99999").write_text(bf)
            if bf in deliver:
                callback((bf, freshness.Result()))
            for name, delay in late:
                if name == bf:
                    threading.Timer(delay, callback,
                                    ((bf, freshness.Result()),)).start()
    return FakePool


def _parallel(source, feed, jobs, absorb, **kw):
    return freshness._run_parallel(source, "parse", iter(feed), jobs, absorb,
                                   lambda bf: (True, 0.0), **kw)


def test_a_lost_worker_result_raises_instead_of_hanging(tmp_path, monkeypatch):
    """A worker that dies hard loses its in-flight result and the pool never
    delivers it -- observed as a förarbete parse frozen at
    "(97212/97213) ... ETA 00:00" with every worker asleep. The parent knows
    which basefiles never came back, so the wait is bounded and names them."""
    monkeypatch.setattr(freshness.multiprocessing, "Pool", _fake_pool(deliver=("a",)))
    monkeypatch.setattr(freshness, "LOST_RESULT_TIMEOUT", 0)
    monkeypatch.setattr(freshness, "WORKER_POLL", 0.01)
    monkeypatch.setattr(freshness, "INFLIGHT", tmp_path / "inflight")
    source = stage.Source("syn", lambda: ["a", "b"], {})
    with pytest.raises(RuntimeError, match=r"no worker result.*outstanding"):
        _parallel(source, ["a", "b"], 2, lambda res, bf: None)


def test_the_lost_result_error_names_the_missing_basefiles(tmp_path, monkeypatch):
    monkeypatch.setattr(freshness.multiprocessing, "Pool", _fake_pool())
    monkeypatch.setattr(freshness, "LOST_RESULT_TIMEOUT", 0)
    monkeypatch.setattr(freshness, "WORKER_POLL", 0.01)
    monkeypatch.setattr(freshness, "INFLIGHT", tmp_path / "inflight")
    source = stage.Source("syn", lambda: ["ds/2010-47"], {})
    with pytest.raises(RuntimeError, match="ds/2010-47"):
        _parallel(source, ["ds/2010-47"], 1, lambda res, bf: None)


def test_a_dead_workers_doc_is_rebuilt_in_a_subprocess(tmp_path, monkeypatch):
    """The recovery path: a slot file (see _worker) whose pid is not among the
    pool's live workers attributes the crashed worker's in-flight doc; once
    everything still outstanding is attributed, the parent stops waiting and
    rebuilds those docs in fresh subprocesses instead of raising -- the run
    completes."""
    inflight = tmp_path / "inflight"
    monkeypatch.setattr(freshness.multiprocessing, "Pool",
                        _fake_pool(deliver=("a",), corpse="b", inflight=inflight))
    monkeypatch.setattr(freshness, "WORKER_POLL", 0.01)
    monkeypatch.setattr(freshness, "INFLIGHT", inflight)
    rebuilt = []

    def fake_rebuild(source, action, bf, options):
        rebuilt.append((bf, options))
        return freshness.Result()

    monkeypatch.setattr(freshness, "_rebuild_isolated", fake_rebuild)
    monkeypatch.setattr(stage, "RUN", stage.RunOptions())
    source = stage.Source("syn", lambda: ["a", "b"], {})
    absorbed = []
    _parallel(source, ["a", "b"], 2, lambda res, bf: absorbed.append(bf), force=True)
    # the rebuilt doc runs under the same force override the pool's workers got
    assert rebuilt == [("b", stage.RunOptions(force=True))]
    assert sorted(absorbed) == ["a", "b"]


def test_a_result_delivered_after_its_workers_death_is_not_rebuilt(
        tmp_path, monkeypatch):
    """A worker can die *after* queueing its result (the observed lxml heap
    corruption strikes at frame teardown): the sweep attributes its slot, but
    when the queued result then arrives the attribution is withdrawn and
    nothing is rebuilt twice. "a"'s slot is a corpse at the first sweep
    (10 ms); its result lands at 30 ms, "b"'s at 50 ms."""
    inflight = tmp_path / "inflight"
    monkeypatch.setattr(freshness.multiprocessing, "Pool",
                        _fake_pool(corpse="a", late=(("a", 0.03), ("b", 0.05)),
                                   inflight=inflight))
    monkeypatch.setattr(freshness, "WORKER_POLL", 0.01)
    monkeypatch.setattr(freshness, "INFLIGHT", inflight)
    monkeypatch.setattr(freshness, "_rebuild_isolated",
                        lambda *a: pytest.fail("nothing should be rebuilt"))
    source = stage.Source("syn", lambda: ["a", "b"], {})
    absorbed = []
    _parallel(source, ["a", "b"], 2, lambda res, bf: absorbed.append(bf))
    assert sorted(absorbed) == ["a", "b"]


def test_a_free_worker_takes_the_most_expensive_known_document(tmp_path, monkeypatch):
    """The feed is the scan itself: what is known so far sits on a heap and
    a free worker takes its top -- a never-built document first, then the
    longest last build. With one worker and everything known before the
    first result, the dispatch order is the heap order."""
    dispatched = []

    class RecordingPool:
        _pool = ()

        def __init__(self, *a, **kw):
            self.closed = self.joined = False
        def __enter__(self): return self
        def __exit__(self, exc_type, *_a):
            if exc_type is None:
                assert self.joined, "successful workers must finalize before pool exit"
            return False

        def close(self):
            self.closed = True

        def join(self):
            assert self.closed
            self.joined = True

        def apply_async(self, _fn, args, callback=None, error_callback=None):
            dispatched.append(args[0][2])
            callback((args[0][2], freshness.Result()))

    monkeypatch.setattr(freshness.multiprocessing, "Pool", RecordingPool)
    monkeypatch.setattr(freshness, "INFLIGHT", tmp_path / "inflight")
    expected = {"quick": 1.0, "slow": 40.0, "new": None, "mid": 5.0}
    source = stage.Source("syn", lambda: list(expected), {})
    # SCAN_CHUNK covers the whole feed, so the heap is complete before the
    # first dispatch; the pool answers each at once, so one job is in flight
    # at a time and the order is the heap's
    freshness._run_parallel(source, "parse", iter(expected), 1,
                            lambda res, bf: None,
                            lambda bf: freshness._priority(expected, bf))
    assert dispatched == ["new", "slow", "mid", "quick"]


def _crash_hard(_job):
    """A worker that dies the way the heap corruption kills one: no exception,
    no result, just a dead process."""
    os.kill(os.getpid(), signal.SIGSEGV)


def test_a_segfaulted_child_is_reported_not_waited_for():
    """The premise `_rebuild_isolated` rests on, checked against a real dead
    process rather than a stand-in: ProcessPoolExecutor turns a child that
    dies without answering into BrokenProcessPool, where multiprocessing.Pool
    -- whose silence is the whole reason for the corpse sweep -- would wait
    for a result that is never coming. This is not idle: the driver already
    once assumed a ProcessPoolExecutor mechanism (max_tasks_per_child) behaved
    a way it did not, and deadlocked."""
    with ProcessPoolExecutor(max_workers=1) as pool:
        with pytest.raises(freshness.BrokenProcessPool):
            pool.submit(_crash_hard, None).result()
    # and the executor after it is unaffected -- one death costs one attempt
    with ProcessPoolExecutor(max_workers=1) as pool:
        assert pool.submit(abs, -1).result() == 1


class _OneShotPool:
    """A ProcessPoolExecutor stand-in whose single submit follows a script:
    "crash" raises BrokenProcessPool the way a segfaulted child does (the real
    thing is checked above), anything else is the (basefile, Result) a live
    worker returns. Every constructor keyword is recorded, since what the child
    is initialised with is the part a stand-in would otherwise hide."""

    def __init__(self, script, spawned, jobs=None):
        self._script, self._spawned = script, spawned
        self._jobs = [] if jobs is None else jobs

    def __call__(self, *a, **kw):        # stands in for the class itself
        self._spawned.append(kw)
        return self

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def submit(self, fn, job):
        self._jobs.append((fn, job))
        step = self._script.pop(0)
        fut = Future()
        if step == "crash":
            fut.set_exception(freshness.BrokenProcessPool("child died"))
        else:
            fut.set_result((job[2], step))
        return fut


def test_a_rebuild_that_crashes_once_is_retried_in_a_new_subprocess(monkeypatch):
    """The parallel driver's parent builds no document itself: a lost doc is
    rebuilt in a throwaway subprocess, and the heap corruption that lost it is
    not document-deterministic, so a fresh heap finishes it."""
    done = freshness.Result()
    done.done.append(("parse", "b"))
    script, spawned, jobs = ["crash", done], [], []
    monkeypatch.setattr(freshness, "ProcessPoolExecutor",
                        _OneShotPool(script, spawned, jobs))
    options = stage.RunOptions(force=True)
    source = stage.Source("syn", lambda: ["b"], {})

    res = freshness._rebuild_isolated(source, "parse", "b", options)

    assert res.done == [("parse", "b")]
    assert script == []                       # both attempts were used
    # each attempt is its own subprocess, and each carries the run options and
    # the faulthandler that makes the next crash legible
    assert [kw["initializer"] for kw in spawned] == [freshness._worker_init] * 2
    assert [kw["initargs"] for kw in spawned] == [(options,)] * 2
    # the job tuple's field order is what the child indexes into SOURCES with:
    # swap two fields and production raises KeyError inside the child
    assert jobs == [(freshness._worker, ("syn", "parse", "b"))] * 2


def test_worker_init_resets_the_inherited_invocation_bar_state(monkeypatch):
    # on Linux (this codebase's fork start method), a worker started mid-run
    # is a COW copy of the parent -- it inherits util's bar-state globals
    # verbatim unless _worker_init resets them (util.reset_worker_state).
    # invocation_bar only opens the real bar on a tty, and only for a run of
    # two or more steps; give it both.
    monkeypatch.setattr(util, "_stderr_is_a_tty", lambda: True)
    with util.invocation_bar({"syn parse": 5.0, "syn relate": 5.0}) as ib:
        ib.start("syn parse")
        util.status(1, 5, "item")
        assert util._outer is not None            # what a fork would inherit
        freshness._worker_init(stage.RunOptions())
        assert util._outer is None
        assert util._real_streams is None


def test_a_rebuild_that_always_crashes_is_an_error_not_a_dead_run(monkeypatch):
    """A second crash must cost the document, not the hours of results the
    parent is holding -- so it is recorded like any other per-doc failure."""
    script = ["crash"] * freshness.REBUILD_ATTEMPTS
    monkeypatch.setattr(freshness, "ProcessPoolExecutor", _OneShotPool(script, []))
    source = stage.Source("syn", lambda: ["b"], {})

    res = freshness._rebuild_isolated(source, "parse", "b", stage.RunOptions())

    assert res.done == []
    assert [(stage, bf) for stage, bf, _msg, _tb in res.errors] == [("parse", "b")]
    assert "BrokenProcessPool" in res.errors[0][2]


def test_an_always_stage_is_never_fresh(tmp_path):
    # a stage whose real inputs are the whole corpus cannot be freshness-gated:
    # judged on its recipe hash alone it would run once, record a manifest
    # entry, and be skipped for ever after -- silently freezing its output.
    # `stats compute` is the one such stage (see its Source registration).
    out = tmp_path / "measured.json"
    out.write_text("{}")
    code = tmp_path / "recipe.py"
    code.write_text("# recipe")
    gated = Stage("compute", lambda bf: None, lambda bf: out, code=(code,))
    always = Stage("compute", lambda bf: None, lambda bf: out, code=(code,),
                   always=True)
    source = Source("stats", lambda: ["statistik"], {"compute": always})
    # the manifest entry a completed run leaves behind
    manifest = {freshness.manifest_key("stats", "compute", "statistik"): {
        "inputs": freshness.hash_files([]),
        "version": freshness.recipe_version((code,))}}
    assert is_fresh(manifest, source, gated, "statistik") is True
    assert is_fresh(manifest, source, always, "statistik") is False


def test_the_real_stats_compute_stage_is_gated_on_the_catalog_stamp(tmp_path, monkeypatch):
    # the measurements are facts about the whole catalog, which no stage can
    # hash per run: the stage's declared input is the stamp relate writes when
    # it changed rows, so a run where relate skipped everything skips this too
    stage = build.SOURCES["stats"].stages["compute"]
    assert stage.always is False
    assert stage.inputs("statistik") == [catalog.stamp_path(layout.CATALOG)]
    db = tmp_path / "catalog.sqlite"
    catalog.write_stamp(db)
    first = catalog.stamp_path(db).read_text()
    catalog.write_stamp(db)
    assert catalog.stamp_path(db).read_text() != first
    # and the phase is what puts it after dump rather than in the rebuild's
    # leading parse loop, where it would measure the previous run's catalog
    assert stage.phase == "dump"


def test_run_phase_runs_the_stages_that_name_the_verb(tmp_path, monkeypatch):
    """`run_phase` is how a stage rides a corpus verb. It runs exactly the stages
    whose `phase` names that verb -- a source's ordinary parse stage keeps the
    default and must not run here, and a source the run does not name is never
    reached (which is what keeps `lagen sfs rebuild` from paying for the corpus
    measurement)."""
    ran = []
    out = tmp_path / "out"
    out.write_text("x")

    def source(name, phase):
        return Source(name, lambda: ["only"], {
            "parse": Stage("parse", lambda bf: ran.append((name, "parse")),
                           lambda bf: out),
            "measure": Stage("measure", lambda bf: ran.append((name, "measure")),
                             lambda bf: out, always=True, phase=phase)})

    sources = {"a": source("a", "dump"), "b": source("b", "parse")}
    _isolate_manifest(tmp_path, monkeypatch)

    stage.SOURCES.update(sources)      # a scan job finds its source by name
    assert corpus.run_phase(sources, ["a", "b"], "dump", 1) is False
    assert ran == [("a", "measure")]
    ran.clear()
    assert corpus.run_phase(sources, ["b"], "dump", 1) is False   # not named
    assert ran == []


def test_after_hooks_run_only_for_their_own_verb_and_source():
    """The corpus-level `after[verb]` hook -- what dv reconciles its artifact
    tree with once a full parse sweep is through. It fires for the named source
    on the named verb, and for nothing else."""
    fired = []
    sources = {"a": Source("a", lambda: [], {},
                           after={"parse": (lambda: fired.append("a/parse"),),
                                  "relate": (lambda: fired.append("a/relate"),)}),
               "b": Source("b", lambda: [], {})}

    corpus.run_after(sources, ["a", "b"], "parse")
    assert fired == ["a/parse"]
    corpus.run_after(sources, ["b"], "relate")           # not this source
    assert fired == ["a/parse"]
    corpus.run_after(sources, ["a"], "index")            # not this verb
    assert fired == ["a/parse"]
    corpus.run_after(sources, ["a"], "relate")
    assert fired == ["a/parse", "a/relate"]


def test_dv_registers_its_after_parse_hook():
    # the one live `after` hook: `lagen dv parse` and `lagen all rebuild` both
    # reconcile the dv artifact tree and refresh the case-number snapshot
    assert build.SOURCES["dv"].after == {"parse": (dv_source._dv_after_parse,)}


# ---- remisser ai-analyze: ärende expansion and per-answer resilience --------

def _analyze_targets(monkeypatch, expansions, outcome, tmp_path):
    """Drive `remisser_ai_analyze`, recording which basefiles it analyzed.
    `expansions` fakes `answers()`; `outcome` decides per basefile whether the
    analysis raises."""
    monkeypatch.setattr(annstore, "ROOT", tmp_path / "ann")
    monkeypatch.setattr(ai_analyze, "answers",
                        lambda arg: expansions[arg])
    # `is_arende` is the predicate `answers` pairs with -- the action asks it
    # first, and it decides by looking for a stored record on disk. Faking the
    # expansion without it left the real filesystem to answer, so these tests
    # only expanded anything on a machine whose corpus held that ärende
    monkeypatch.setattr(ai_analyze, "is_arende",
                        lambda bf: bf in expansions)
    seen = []

    def fake_analyze(basefile, force=False):
        seen.append(basefile)
        outcome(basefile)
        path = annstore.path("remisser", basefile)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
        return path

    monkeypatch.setattr(ai_analyze, "analyze", fake_analyze)
    # the helper fakes the analysis, so it must fake the length lookup and
    # analysed-index update too -- otherwise they read artifacts / ärende
    # records that this fixture never wrote.
    # Long enough to clear the floor; a test that cares overrides it after.
    monkeypatch.setattr(ai_analyze, "answer_chars", lambda _: 10_000)
    monkeypatch.setattr(ai_analyze, "mark_analysed", lambda *a, **kw: None)
    return seen


def test_remisser_ai_analyze_survives_one_unanalyzable_answer(monkeypatch, tmp_path,
                                                              capsys):
    """The model paraphrasing where it was told to quote fails one answer; the
    other 50 of the ärende must still be analyzed (the per-doc resilience
    convention), and the failure must be named and exit nonzero. `Unanalyzable`
    is the *only* tolerated failure -- a permanent fault (missing förarbete
    artifact, verified layer, corrupt artifact) propagates instead, so it is
    never advertised as retryable."""
    answers = ["sou/2026:21/a", "sou/2026:21/b", "sou/2026:21/c"]
    seen = _analyze_targets(
        monkeypatch, {"sou/2026-21": answers},
        lambda bf: (_ for _ in ()).throw(
            ai_analyze.Unanalyzable("quote is not verbatim"))
        if bf.endswith("/b") else None,
        tmp_path)

    with pytest.raises(SystemExit) as exc:
        remisser_source.remisser_ai_analyze(["sou/2026-21"])
    assert exc.value.code == 1
    assert seen == answers                       # b's failure did not stop c
    out = capsys.readouterr().out
    assert "2 layer(s) written, 1 failed in" in out
    assert "failed: sou/2026:21/b" in out
    # no layer for the failure, so a plain re-run retries exactly that one
    assert not annstore.path("remisser", "sou/2026:21/b").exists()


def test_remisser_ai_analyze_skips_already_analysed_answers_of_an_arende(
        monkeypatch, tmp_path, capsys):
    """A remiss collects answers over months: re-running an ärende analyzes the
    ones that arrived since, not all of them again."""
    answers = ["sou/2026:21/a", "sou/2026:21/b"]
    seen = _analyze_targets(monkeypatch, {"sou/2026-21": answers},
                            lambda bf: None, tmp_path)
    done = annstore.path("remisser", "sou/2026:21/a")
    done.parent.mkdir(parents=True, exist_ok=True)
    done.write_text("{}")

    remisser_source.remisser_ai_analyze(["sou/2026-21"])
    assert seen == ["sou/2026:21/b"]
    assert "1 already analysed" in capsys.readouterr().out


def test_remisser_ai_analyze_reruns_a_directly_named_answer(monkeypatch, tmp_path):
    """Naming one answer is a request to redo it -- the skip applies only to an
    expanded ärende, where it is the difference between 1 analysis and 51."""
    bf = "sou/2026-21/a"
    # no expansion mapping: a directly named answer never reaches `answers()`
    seen = _analyze_targets(monkeypatch, {}, lambda _: None, tmp_path)
    done = annstore.path("remisser", bf)
    done.parent.mkdir(parents=True, exist_ok=True)
    done.write_text("{}")

    remisser_source.remisser_ai_analyze([bf])
    assert seen == [bf]


def test_remisser_ai_analyze_does_not_swallow_a_permanent_fault(monkeypatch, tmp_path):
    """A verified layer, a missing förarbete artifact or a corrupt artifact are
    permanent: `analyze` surfaces them as ValueError/AssertionError and they must
    reach the operator, not be listed under "re-run to retry just these" --
    a promise that could never be kept."""
    seen = _analyze_targets(
        monkeypatch, {"sou/2026-21": ["sou/2026:21/a"]},
        lambda bf: (_ for _ in ()).throw(ValueError("layer is verified")),
        tmp_path)
    with pytest.raises(ValueError, match="verified"):
        remisser_source.remisser_ai_analyze(["sou/2026-21"])
    assert seen == ["sou/2026:21/a"]


def test_remisser_ai_analyze_update_refuses_named_basefiles(monkeypatch, tmp_path):
    """--update selects the ärenden itself; naming basefiles too is a mistake
    about what the flag does, not a narrowing of it. sys.exit, not assert: a CLI
    misuse check that `-O` strips would silently analyse a different set of
    ärenden at real LLM cost."""
    monkeypatch.setattr(stage.RUN, "update", True)
    with pytest.raises(SystemExit, match="don't also name basefiles"):
        remisser_source.remisser_ai_analyze(["sou/2026-21"])


def test_remisser_ai_analyze_update_with_nothing_open_is_a_no_op(monkeypatch,
                                                                 tmp_path, capsys):
    """No open ärende is the normal steady state, not a usage error -- it must
    not print the usage line and exit nonzero."""
    monkeypatch.setattr(stage.RUN, "update", True)
    monkeypatch.setattr(ai_analyze, "updatable", lambda: [])
    remisser_source.remisser_ai_analyze([])
    assert "0 analysed ärende(n) still open" in capsys.readouterr().out


def test_remisser_ai_analyze_skips_answers_under_the_length_floor(monkeypatch,
                                                                  tmp_path, capsys):
    """The pass costs the same per answer whatever its length, so the shortest
    are the worst value. Only when expanding an ärende -- and the count is
    reported, so a skipped answer is visible rather than silently absent."""
    answers = ["sou/2026:21/short", "sou/2026:21/long"]
    seen = _analyze_targets(monkeypatch, {"sou/2026-21": answers},
                            lambda _: None, tmp_path)
    monkeypatch.setattr(ai_analyze, "answer_chars",
                        lambda bf: 100 if bf.endswith("/short") else 9000)
    remisser_source.remisser_ai_analyze(["sou/2026-21"])
    assert seen == ["sou/2026:21/long"]
    assert "1 under %d chars" % ai_analyze.MIN_ANSWER_CHARS in \
        capsys.readouterr().out


def test_remisser_ai_analyze_runs_a_short_answer_named_directly(monkeypatch,
                                                                tmp_path):
    """Naming one answer is an explicit request and overrides the floor."""
    bf = "sou/2026-21/short"
    seen = _analyze_targets(monkeypatch, {}, lambda _: None, tmp_path)
    monkeypatch.setattr(ai_analyze, "answer_chars", lambda _: 100)
    remisser_source.remisser_ai_analyze([bf])
    assert seen == [bf]


def test_catalog_falls_back_to_the_configured_root_when_the_recorded_one_is_gone(
        tmp_path, monkeypatch):
    """A catalog built on dev is deliberately left unstamped so it stays
    rsync-portable; prod puts the catalog on a local disk because its data_root
    is root_squashed NFS. Rsync one to the other and the colocated default
    resolved every stored path against the catalog's own directory -- MCP text
    retrieval returned nothing for the whole corpus while the artifacts sat
    healthy one mount away. A root its own rows systematically miss is not the
    root."""
    data_root = tmp_path / "corpus"
    (data_root / "artifact" / "sfs" / "9999").mkdir(parents=True)
    arts = []
    for i in range(catalog.ROOT_SAMPLE):
        art = data_root / "artifact" / "sfs" / "9999" / ("%d.json" % i)
        art.write_text(json.dumps({"uri": "https://lagen.nu/9999:%d" % i,
                                   "kind": "law", "label": "9999:%d" % i,
                                   "title": "Testlag %d" % i, "body": []}))
        arts.append(art)

    # built colocated (nothing recorded), then "rsynced" to a separate disk
    db = data_root / "catalog.sqlite"
    catalog.rebuild(db, "sfs", arts, data_root=data_root)
    assert db.exists()
    elsewhere = tmp_path / "fast"
    elsewhere.mkdir()
    shutil.copy(db, elsewhere / "catalog.sqlite")

    monkeypatch.setattr(catalog.config, "DATA", data_root)
    monkeypatch.setattr(catalog, "_checked_roots", set())
    con = catalog.connect(elsewhere / "catalog.sqlite")
    assert catalog.data_root(con) == data_root          # not `elsewhere`
    stored = con.execute("SELECT path FROM documents LIMIT 1").fetchone()[0]
    assert catalog.load_artifact(catalog.data_root(con), stored)["title"].startswith(
        "Testlag")
    con.close()


def test_forarbete_meta_reads_a_prop_and_passes_over_a_placeholder(
        tmp_path, monkeypatch):
    # the prop/rskr metadata the sfs history-as-git export mines. A zero-byte
    # artifact is the parse's SkipDocument placeholder (the budget
    # propositions, prop 1 and prop 100); reading it as JSON aborted the export
    # with a JSONDecodeError, where "not in the corpus" is the right answer.
    monkeypatch.setattr(layout, "ARTIFACT", tmp_path)
    real = tmp_path / "forarbete" / "prop" / "2020" / "2020-21-194.json"
    real.parent.mkdir(parents=True)
    real.write_text(json.dumps({"title": "Ett starkare skydd", "structure": [
        {"type": "signatur", "text": ["Stefan Löfven"]},
        {"type": "avsnitt", "text": ["Propositionens huvudsakliga innehåll"],
         "children": [{"type": "stycke", "text": ["För att stärka skyddet."]}]},
    ]}), encoding="utf-8")
    (real.parent / "2020-21-1.json").write_bytes(b"")

    meta = build._forarbete_meta("Prop. 2020/21:194")
    assert meta["signers"] == ["Stefan Löfven"]
    assert meta["ingress"] == "För att stärka skyddet."
    assert build._forarbete_meta("Prop. 2020/21:1") is None
    assert build._forarbete_meta("Prop. 2020/21:999") is None


def test_a_dry_run_never_records_a_fingerprint_gate(tmp_path, monkeypatch):
    """`lagen … -n` prints a plan. A plan that also writes the coarse gate makes
    the next real run skip the very work it just listed."""
    store = {"parse/__fp__/sfs": {"digest": "abc"}}
    monkeypatch.setattr(freshness, "FINGERPRINTS", tmp_path / "fingerprints.json")
    monkeypatch.setattr(freshness, "_FINGERPRINTS_CACHE", None)

    monkeypatch.setattr(stage.RUN, "dry_run", True)
    freshness.save_fingerprints(store)
    assert not (tmp_path / "fingerprints.json").exists()

    monkeypatch.setattr(stage.RUN, "dry_run", False)
    freshness.save_fingerprints(store)
    assert json.loads((tmp_path / "fingerprints.json").read_text()) == store


def test_rebuild_hashes_only_what_the_stat_check_lets_through(tmp_path):
    # relate in three passes: the stat check clears the untouched artifacts
    # without a read, the `digests` callback gets exactly the ones whose mark
    # moved (the caller fans that across processes -- an NFS read each), and
    # the writer re-extracts only a document whose bytes really changed. A
    # rewrite with the same bytes only refreshes the row's stat columns.
    art = tmp_path / "artifact"
    art.mkdir()

    def write(name, uri, text):
        p = art / name
        p.write_text(json.dumps({
            "uri": uri, "metadata": {"properties": {"dcterms:title": "T"}},
            "structure": [{"type": "artikel", "id": "A1", "text": [text]}]}))
        return p

    a = write("a.json", "https://lagen.nu/icrc/1", "one")
    b = write("b.json", "https://lagen.nu/icrc/2", "two")
    db = tmp_path / "catalog.sqlite"
    asked = []

    def digests(paths):
        asked.append([p.name for p in paths])
        return catalog.content_hashes(paths)

    def stats():
        return {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in (a, b)}

    docs, _, changed, _ = catalog.rebuild(db, "icrc", [a, b], stats=stats(), digests=digests)
    assert (docs, changed, asked[-1]) == (2, 2, ["a.json", "b.json"])   # no rows yet
    docs, _, changed, _ = catalog.rebuild(db, "icrc", [a, b], stats=stats(), digests=digests)
    assert (changed, asked[-1]) == (0, [])                              # marks match: no read
    b.write_text(b.read_text())                                        # same bytes, new mtime
    os.utime(b, ns=(b.stat().st_atime_ns, b.stat().st_mtime_ns + 5_000_000_000))
    docs, _, changed, _ = catalog.rebuild(db, "icrc", [a, b], stats=stats(), digests=digests)
    assert (changed, asked[-1]) == (0, ["b.json"])
    con = catalog.connect(db)
    assert con.execute("SELECT art_mtime_ns FROM documents WHERE uri = ?",
                       ("https://lagen.nu/icrc/2",)).fetchone()[0] == b.stat().st_mtime_ns
    con.close()
    write("b.json", "https://lagen.nu/icrc/2", "three")                # bytes changed
    docs, _, changed, _ = catalog.rebuild(db, "icrc", [a, b], stats=stats(), digests=digests)
    assert (changed, asked[-1]) == (1, ["b.json"])
    a.write_text("")                                                   # a SkipDocument placeholder
    docs, _, changed, _ = catalog.rebuild(db, "icrc", [a, b], stats=stats(), digests=digests)
    assert (docs, changed, asked[-1]) == (1, 0, ["a.json"])
    # without stats/digests the serial form stats and hashes here, same answer
    assert catalog.rebuild(db, "icrc", [a, b])[2] == 0


def test_rebuild_builds_the_genomfor_partial_index_the_cross_pass_needs(tmp_path):
    # forarbete.genomforande.resolve asks which förarbeten carry a
    # genomför-direktiv link; without an index on `predicate` the planner
    # fetched every forarbete document's link rows (20+ minutes on prod's
    # disk). rebuild builds the partial index, and the query then runs as a
    # covering index scan
    art = tmp_path / "a.json"
    art.write_text(json.dumps({
        "uri": "https://lagen.nu/icrc/1", "metadata": {"properties": {"dcterms:title": "T"}},
        "structure": [{"type": "artikel", "id": "A1", "text": ["one"]}]}))
    db = tmp_path / "catalog.sqlite"
    catalog.rebuild(db, "icrc", [art])
    con = catalog.connect(db)
    assert con.execute("SELECT sql FROM sqlite_master WHERE name = 'idx_links_genomfor'"
                       ).fetchone()[0].endswith("WHERE predicate = 'rpubl:genomforDirektiv'")
    plan = [row[3] for row in con.execute(
        "EXPLAIN QUERY PLAN SELECT DISTINCT d.uri, d.path FROM links l "
        "JOIN documents d ON d.uri = l.from_uri "
        "WHERE l.predicate = 'rpubl:genomforDirektiv' AND d.source = 'forarbete'")]
    assert any("COVERING INDEX idx_links_genomfor" in step for step in plan), plan
    con.close()


def test_pooled_chunks_items_and_keeps_order(monkeypatch):
    # util.pooled: the items are cut into chunks of `chunk`, one call each; one
    # worker (or one chunk) runs inline, otherwise a process pool answers in
    # submission order
    assert list(util.pooled(sum, [1, 2, 3], 1, chunk=2)) == [3, 3]
    spawned, jobs = [], []
    monkeypatch.setattr(util, "ProcessPoolExecutor", _InlineExecutor(spawned, jobs))
    assert list(util.pooled(sum, [1, 2, 3], 2, chunk=1)) == [1, 2, 3]
    assert spawned[0]["max_workers"] == 2
    assert [chunk for _fn, chunk in jobs] == [(1,), (2,), (3,)]
    assert spawned[-1] == "shutdown"


def _sleep_chunk(chunk):
    time.sleep(sum(chunk))


def test_pooled_kills_a_hung_worker_and_raises():
    # a worker that never answers is a hang the caller hears about by name,
    # within the timeout -- not at the executor's shutdown, which waits for
    # every running job unless the workers are gone. A real pool: the
    # executor's shutdown is what a stand-in cannot reproduce.
    t0 = time.perf_counter()
    with pytest.raises(RuntimeError, match="_sleep_chunk: no result from a worker in 0 s"):
        list(util.pooled(_sleep_chunk, [30, 30, 30, 30], 2, chunk=1, timeout=0.5))
    assert time.perf_counter() - t0 < 15

def test_compact_rewrites_the_catalog_contiguously_and_keeps_every_row(tmp_path, monkeypatch):
    db = tmp_path / "catalog.sqlite"
    monkeypatch.setattr(layout, "CATALOG", db)
    con = catalog.connect(db)
    con.executemany("INSERT INTO documents (uri, source, path) VALUES (?, 'sfs', '')",
                    [("https://lagen.nu/%d" % i,) for i in range(2000)])
    con.commit()
    con.execute("DELETE FROM documents WHERE rowid % 2 = 0")   # leaves free pages
    con.commit()
    before = sorted(con.execute("SELECT uri FROM documents"))
    assert con.execute("PRAGMA freelist_count").fetchone()[0] > 0
    con.close()
    corpus.cmd_compact()
    assert not db.with_name("catalog.sqlite-wal").exists()
    assert not db.with_name("catalog.sqlite.compact").exists()
    con = catalog.connect_ro(db)
    assert sorted(con.execute("SELECT uri FROM documents")) == before
    assert con.execute("PRAGMA freelist_count").fetchone()[0] == 0
    con.close()

def test_manifest_moves_beside_the_catalog_once(tmp_path, monkeypatch):
    old = tmp_path / "data" / ".build" / "manifest.sqlite"
    new = tmp_path / "catalog" / ".build" / "manifest.sqlite"
    old.parent.mkdir(parents=True)
    freshness.Manifest(old).update({"parse/doc/a": {"inputs": "x", "version": "v"}})
    monkeypatch.setattr(freshness, "MANIFEST", tmp_path / "manifest.json")
    monkeypatch.setattr(freshness, "MANIFEST_DB", new)
    monkeypatch.setattr(freshness, "_MANIFEST_DB_ON_DATA", old)
    monkeypatch.setattr(freshness, "_MANIFEST_CACHE", None)
    assert freshness.load_manifest().get("parse/doc/a") == {"inputs": "x", "version": "v"}
    assert new.exists() and old.exists()             # copied, the old one left in place
    # a later run reads the copy, never the data-tree file again
    freshness.Manifest(old).update({"parse/doc/b": {"inputs": "y", "version": "v"}})
    monkeypatch.setattr(freshness, "_MANIFEST_CACHE", None)
    assert freshness.load_manifest().get("parse/doc/b") is None


def test_stat_records_walks_each_path_once_per_run(tmp_path, monkeypatch):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text("{}")
    b.write_text("{}")
    walked = []
    pooled = freshness.util.pooled

    def counting(fn, items, workers, **kw):
        walked.append(list(items))
        return pooled(fn, items, workers, **kw)

    monkeypatch.setattr(freshness.util, "pooled", counting)
    monkeypatch.setattr(freshness, "RUN_ID", "r1")        # the cache lives in a run
    freshness.forget_stats()
    first = freshness.stat_records([a, b])
    assert freshness.stat_records([b, a]) == first[::-1]   # served from the run's cache
    assert walked == [[str(a), str(b)], []]
    freshness.forget_stats()                               # a stage wrote files
    freshness.stat_records([a])
    assert walked[-1] == [str(a)]
    monkeypatch.setattr(freshness, "RUN_ID", None)        # outside a run: no cache
    freshness.stat_records([a])
    assert walked[-1] == [str(a)]


def test_run_action_records_what_it_rebuilt_for_the_run(tmp_path, monkeypatch):
    _isolate_manifest(tmp_path, monkeypatch)
    _, src = make_source(tmp_path)
    freshness.run_action(src, "parse", ["a", "b"], 1)
    assert freshness.RUN_REBUILT[("syn", "parse")] == {"a", "b"}
    freshness.run_action(src, "parse", ["a", "b"], 1)      # everything fresh now
    assert freshness.RUN_REBUILT[("syn", "parse")] == set()


def _ledger(path, runs):
    """A ledger of (run, documents parsed, run-end ok or None, generate status or None)."""
    lines = []
    for run, parsed, ended, generate in runs:
        lines.append({"event": "run-start", "run": run, "t": run, "argv": ["lagen"], "pid": 1})
        lines.append({"event": "segment", "run": run, "t": run, "step": "parse",
                      "source": "syn", "secs": 1, "ran": parsed, "errors": 0,
                      "status": "ok" if parsed else "skipped"})
        if generate:
            lines.append({"event": "segment", "run": run, "t": run, "step": "generate",
                          "source": "__site__", "secs": 1, "ran": 0, "errors": 0,
                          "status": generate})
        if ended is not None:
            lines.append({"event": "run-end", "run": run, "t": run, "secs": 2,
                          "ok": ended, "errors": 0})
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


def test_generate_is_caught_up_only_when_the_last_parsing_run_generated(tmp_path, monkeypatch):
    ledger = tmp_path / "runs.ndjson"
    monkeypatch.setattr(freshness, "RUNS", ledger)
    monkeypatch.setattr(freshness, "RUN_ID", None)
    _ledger(ledger, [("r1", 3, True, "ok")])
    assert freshness.generate_caught_up() is False       # no run id: never
    monkeypatch.setattr(freshness, "RUN_ID", "r9")
    assert freshness.generate_caught_up() is True
    _ledger(ledger, [("r1", 3, True, "ok"), ("r2", 0, True, "skipped")])
    assert freshness.generate_caught_up() is True        # r2 parsed nothing; r1 counts
    _ledger(ledger, [("r1", 3, None, None)])             # crashed after parsing
    assert freshness.generate_caught_up() is False
    _ledger(ledger, [("r1", 3, True, None)])             # a standalone parse run
    assert freshness.generate_caught_up() is False
    _ledger(ledger, [("r1", 0, True, None)])             # nothing parsed on record
    assert freshness.generate_caught_up() is True
    _ledger(ledger, [("r9", 5, None, None)])             # this run's own parse is not counted
    assert freshness.generate_caught_up() is True


def test_run_dirty_pages_is_the_parsed_documents_and_their_neighbours(tmp_path, monkeypatch):
    root = tmp_path / "data"
    (root / "syn").mkdir(parents=True)
    db = tmp_path / "catalog.sqlite"
    monkeypatch.setattr(layout, "CATALOG", db)
    con = catalog.connect(db, data_root=root)
    for name in "abc":
        (root / "syn" / ("%s.json" % name)).write_text("{}")
        con.execute("INSERT INTO documents (uri, source, path) VALUES (?, 'syn', ?)",
                    ("https://lagen.nu/%s" % name, "syn/%s.json" % name))
    con.execute("INSERT INTO links (from_uri, predicate, to_uri, to_root) VALUES "
                "('https://lagen.nu/a', 'dcterms:references', "
                "'https://lagen.nu/b#P1', 'https://lagen.nu/b')")
    con.commit()
    con.close()
    src = Source("syn", lambda: ["a", "b", "c"],
                 {"parse": Stage("parse", lambda bf: None,
                                 lambda bf: root / "syn" / ("%s.json" % bf))},
                 artifacts=lambda: sorted((root / "syn").glob("*.json")))
    store = {corpus.GENERATE_PARTS_KEY: {"sides": "S", "expired": "E"}}
    monkeypatch.setattr(freshness, "RUN_REBUILT", {("syn", "parse"): {"a"}})
    monkeypatch.setattr(freshness, "generate_caught_up", lambda: True)
    monkeypatch.setattr(freshness, "code_changed", lambda *a: False)
    monkeypatch.setattr(freshness, "RUN_ID", None)
    monkeypatch.setattr(corpus, "OWN_LAYER_RECORDS", tmp_path / "own.records")
    # no sidecar records from a full generate yet: the corpus scan runs
    assert corpus._run_dirty_pages({"syn": src}, store, "S", "E") is None
    freshness.write_stat_records(corpus.OWN_LAYER_RECORDS, [])
    # a: parsed; b: cited by a, its page shows a in its inbound rail; c: untouched
    assert corpus._run_dirty_pages({"syn": src}, store, "S", "E") == {
        "https://lagen.nu/a", str(root / "syn" / "a.json"),
        "https://lagen.nu/b", str(root / "syn" / "b.json")}
    # a run that parses more documents than SQLite binds variables in one
    # statement reads them in batches: "too many SQL variables" ended a
    # `lagen all rebuild` here
    connect = catalog.connect

    def one_variable(*a, **kw):
        con = connect(*a, **kw)
        con.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 1)
        return con
    monkeypatch.setattr(catalog, "connect", one_variable)
    monkeypatch.setattr(util, "IN_BATCH", 1)
    assert corpus._run_dirty_pages({"syn": src}, store, "S", "E") == {
        "https://lagen.nu/a", str(root / "syn" / "a.json"),
        "https://lagen.nu/b", str(root / "syn" / "b.json")}
    # c's version panel sidecar appeared since the records: c's own page, no neighbours
    sidecar = root / "syn" / "c.versions.json"
    sidecar.write_text("[]")
    src.layers = lambda: [sidecar]
    monkeypatch.setattr(freshness, "RUN_REBUILT", {("syn", "parse"): set()})
    assert corpus._run_dirty_pages({"syn": src}, store, "S", "E") == {
        "https://lagen.nu/c", str(root / "syn" / "c.json")}
    monkeypatch.setattr(freshness, "RUN_REBUILT", {("syn", "parse"): {"a"}})
    # a changed cross-document layer set, an unparsed source, or an uncaught-up
    # ledger: the corpus scan runs instead
    assert corpus._run_dirty_pages({"syn": src}, store, "S2", "E") is None
    monkeypatch.setattr(freshness, "generate_caught_up", lambda: False)
    assert corpus._run_dirty_pages({"syn": src}, store, "S", "E") is None
    monkeypatch.setattr(freshness, "generate_caught_up", lambda: True)
    monkeypatch.setattr(freshness, "RUN_REBUILT", {})
    assert corpus._run_dirty_pages({"syn": src}, store, "S", "E") is None


def test_cmd_dump_appends_new_documents_and_rewrites_on_change(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(freshness, "FINGERPRINTS", tmp_path / "fingerprints.json")
    monkeypatch.setattr(freshness, "_FINGERPRINTS_CACHE", None)
    monkeypatch.setattr(freshness, "RUNS", tmp_path / "runs.ndjson")
    monkeypatch.setattr(corpus, "DUMPS", tmp_path / "dumps")
    monkeypatch.setattr(dump, "RECORDS_DIR", tmp_path / ".build")
    monkeypatch.setattr(freshness, "RUN_ID", None)     # files change outside a stage here
    arts = [tmp_path / "a.json", tmp_path / "b.json"]
    varts = [tmp_path / "v1.json"]
    for p in arts + varts:
        p.write_text(json.dumps({"uri": p.stem}))
    sources = {"syn": Source("syn", lambda: [], {},
                             artifacts=lambda: list(arts),
                             version_artifacts=lambda: list(varts))}
    out = tmp_path / "dumps" / "syn.ndjson.gz"
    vout = tmp_path / "dumps" / "syn-versions.ndjson.gz"

    def uris(path=out):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return [json.loads(line)["uri"] for line in fh.read().splitlines()]

    corpus.cmd_dump(sources, ["syn"])
    printed = capsys.readouterr().out
    assert uris() == ["a", "b"] and "dump syn: 2 documents" in printed
    assert uris(vout) == ["v1"] and "dump syn-versions: 1 documents" in printed
    assert (tmp_path / ".build" / "syn.ndjson.gz.records").exists()
    assert (tmp_path / ".build" / "syn-versions.ndjson.gz.records").exists()
    c = tmp_path / "c.json"
    c.write_text(json.dumps({"uri": "c"}))
    arts.append(c)
    corpus.cmd_dump(sources, ["syn"])                     # new document: appended; versions skipped
    printed = capsys.readouterr().out
    assert uris() == ["a", "b", "c"] and "1 new document(s) appended" in printed
    assert "dump syn-versions: up to date (1 artifacts unchanged) -- skipped" in printed
    arts[1].write_text(json.dumps({"uri": "b", "v": 2}))  # changed in place: rewritten
    corpus.cmd_dump(sources, ["syn"])
    assert uris() == ["a", "b", "c"] and "dump syn: 3 documents" in capsys.readouterr().out
    corpus.cmd_dump(sources, ["syn"])                     # unchanged: skipped
    assert "dump syn: up to date" in capsys.readouterr().out
