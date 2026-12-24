"""Unit tests for the upfront step plans the outer progress bar reads its
total from -- `corpus.build_invocation_plan` for `lagen all rebuild`/`all`,
`corpus.plan_verb_steps` for a single-verb run like `lagen all relate` -- over
a synthetic source, no real corpus."""

import dataclasses

import pytest

from ferenda.lib import corpus, freshness, layout, runlog
from ferenda.lib.stage import RunOptions, Source, Stage, set_run


@pytest.fixture(autouse=True)
def reset_run():
    set_run(RunOptions())
    freshness.recipe_version.cache_clear()
    yield
    set_run(RunOptions())


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """Redirect every build state file into tmp_path, like test_build.py's
    `wire` fixture -- kept local so this file has no dependency on it."""
    bd = tmp_path / ".build"
    monkeypatch.setattr(freshness, "RUNS", bd / "runs.ndjson")
    monkeypatch.setattr(freshness, "MANIFEST", bd / "manifest.json")
    monkeypatch.setattr(freshness, "MANIFEST_DB", bd / "manifest.sqlite")
    monkeypatch.setattr(freshness, "FINGERPRINTS", bd / "fingerprints.json")
    monkeypatch.setattr(freshness, "_MANIFEST_CACHE", None)
    monkeypatch.setattr(freshness, "_FINGERPRINTS_CACHE", None)
    monkeypatch.setattr(layout, "CATALOG", tmp_path / "corpus" / "catalog.sqlite")
    return tmp_path


def _source(tmp_path, basefiles=("a", "b"), *, artifacts=None):
    """A one-stage (parse) synthetic source; `artifacts` defaults to one file
    per basefile under tmp_path (so relate/index/dump/generate plan a step)."""
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)

    def art(bf):
        return out / ("%s.json" % bf)

    for bf in basefiles:
        art(bf).write_text("{}")

    return Source("syn", lambda: list(basefiles), {
        "parse": Stage("parse", lambda bf: None, art, inputs=lambda bf: []),
    }, artifacts=(artifacts if artifacts is not None else
                 lambda: [art(bf) for bf in basefiles]))


def _by(plan, source, verb):
    return next(s for s in plan if s.source == source and s.verb == verb)


def test_unbuilt_source_plans_parse_as_not_skipped(wired):
    source = _source(wired)
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    step = _by(plan, "syn", "parse")
    assert step.skip is False
    assert step.secs > 0    # the ledger default for a step never timed


def test_fresh_source_plans_parse_as_skipped(wired):
    # the planner never runs the per-basefile staleness scan (a stat pass
    # too expensive to pay twice) -- it predicts a skip from the run ledger's
    # own record of what happened last time this (step, source) ran
    source = _source(wired)
    runlog.emit_run_start(freshness.RUNS, "run1", ["lagen"], 1, t="2026-07-04T10:00:00Z")
    runlog.emit_segment(freshness.RUNS, "run1", "parse", "syn", 0.0,
                        ran=0, status="skipped", t="2026-07-04T10:00:01Z")
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    step = _by(plan, "syn", "parse")
    assert step.skip is True and step.secs == 0.0


def test_a_run_that_actually_built_is_not_predicted_as_skipped(wired):
    source = _source(wired)
    runlog.emit_run_start(freshness.RUNS, "run1", ["lagen"], 1, t="2026-07-04T10:00:00Z")
    runlog.emit_segment(freshness.RUNS, "run1", "parse", "syn", 12.0,
                        total=2, ran=2, status="ok", t="2026-07-04T10:00:12Z")
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    step = _by(plan, "syn", "parse")
    assert step.skip is False and step.secs == pytest.approx(12.0)


def test_planning_never_runs_the_staleness_scan(wired, monkeypatch):
    # the scan stats every input file of every basefile -- exactly the cost
    # that made planning itself a felt delay before rebuild's first printed
    # line. The plan predicts a skip off the ledger and never lists a source
    def _boom(*a, **kw):
        raise AssertionError("build_invocation_plan must not scan a source")

    monkeypatch.setattr(freshness, "_scan", _boom)
    monkeypatch.setattr(freshness, "_cheaply_fresh", _boom)
    source = _source(wired)
    source.list_basefiles = _boom
    corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)


def test_relate_is_always_planned_as_will_run(wired):
    # relate's own gate (file_fingerprint over every artifact) is a stat pass
    # per source -- too expensive to pay twice just to predict a skip, so the
    # plan always shows it as running, timed from history alone. Confirmed
    # here even with the catalog present and relate's real gate already
    # recorded fresh (the state under which a live run *would* skip it) --
    # the plan must not call source.artifacts() to notice that
    source = _source(wired)
    layout.CATALOG.parent.mkdir(parents=True, exist_ok=True)
    layout.CATALOG.touch()
    store = freshness.load_fingerprints()
    wm = freshness.file_fingerprint(source.artifacts())
    freshness.record_step(store, "relate", "syn", wm, corpus.RELATE_CODE)
    freshness.save_fingerprints(store)
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    assert _by(plan, "syn", "relate").skip is False


def test_planning_never_calls_a_source_s_artifacts_lister(wired):
    # source.artifacts() walks the parsed-artifact tree on disk -- for a real
    # corpus, expensive enough that calling it once per named source before
    # printing anything is a felt delay at the start of `lagen all rebuild`.
    def _boom():
        raise AssertionError("build_invocation_plan must not call artifacts()")

    source = _source(wired, artifacts=_boom)
    corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)


def test_relate_index_and_dump_plan_one_step_per_source(wired):
    # cmd_relate/cmd_index/cmd_dump each announce one util.step per source
    # they visit, so the plan counts the same sequence -- one step per source,
    # plus relate's cross-document passes over the finished catalog
    a, b = _source(wired, ("a",)), _source(wired, ("b",))
    b = dataclasses.replace(b, name="syn2")   # Source is frozen on `name`
    plan = corpus.build_invocation_plan({"syn": a, "syn2": b}, ["syn", "syn2"],
                                        whole_corpus=False)
    for verb in ("relate", "index", "dump"):
        assert [s.source for s in plan if s.verb == verb] == ["syn", "syn2"]
    assert _by(plan, "", "relate cross-passes").skip is False


def test_download_steps_are_planned_only_for_a_run_that_downloads(wired):
    source = _source(wired)
    offline = corpus.build_invocation_plan({"syn": source}, ["syn"],
                                           whole_corpus=False)
    assert not [s for s in offline if s.verb == "download"]
    # the synthetic source has neither a harvest nor a download stage, so even
    # a downloading run plans no step for it -- the same condition
    # cmd_download_all's own loop skips on
    online = corpus.build_invocation_plan({"syn": source}, ["syn"],
                                          whole_corpus=False, download=True)
    assert not [s for s in online if s.verb == "download"]
    assert corpus.runs_step(source, "download") is False


def test_generate_step_per_source_when_not_whole_corpus(wired):
    source = _source(wired)
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    step = _by(plan, "syn", "generate")
    assert step.label == "syn generate"


def test_whole_corpus_generate_plans_a_step_per_source_with_pages(wired):
    """A full generate reports per source, as parse does: the corpus-wide
    checks, one step per source that renders pages, the corpus-wide pages. A
    source with no renderer (kommentar, lawreview) gets no step."""
    pages = dataclasses.replace(_source(wired), name="pages", render=lambda art, site: "")
    plan = corpus.build_invocation_plan({"syn": _source(wired), "pages": pages},
                                        ["syn", "pages"], whole_corpus=True)
    assert [s.label for s in plan if s.verb == "generate"] == [
        "generate", "pages generate", "site generate"]


def test_generate_step_survives_a_source_with_no_artifacts(wired):
    # site/stats/remisser register no `artifacts` lister but still get a
    # generate call from cmd_all -- the plan must not KeyError building it
    source = dataclasses.replace(_source(wired), artifacts=None)
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    step = _by(plan, "syn", "generate")
    assert step.skip is False
    # no artifacts lister -> no relate/index/dump step (cmd_relate/index/dump
    # skip such sources outright), but generate is still planned
    assert not [s for s in plan if s.verb in ("relate", "index", "dump")
               and s.source == "syn"]


def test_history_uses_the_ledger_s_median_wall_seconds(wired):
    # no document-count scaling: that would need a fresh list_basefiles()/
    # artifacts() call per source, which is exactly the cost this plan must
    # not pay. The prediction is just "how long did this take last time" --
    # in wall-clock seconds off the stamps, not the segment's own `secs`,
    # which a parallel stage reports as the sum over its workers (a 32-worker
    # forarbete parse says 42,000 s for a 5,600 s wall)
    source = _source(wired)
    runlog.emit_run_start(freshness.RUNS, "run1", ["lagen"], 1, t="2026-07-04T10:00:00Z")
    runlog.emit_segment(freshness.RUNS, "run1", "generate", "syn", 42000.0,
                        total=2, ran=2, status="ok", t="2026-07-04T10:00:04Z")
    runlog.emit_segment(freshness.RUNS, "run1", "generate", "syn", 6.0,
                        total=3, ran=3, status="ok", t="2026-07-04T10:00:10Z")
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    step = _by(plan, "syn", "generate")
    assert step.secs == pytest.approx(5.0)   # median of the walls [4.0, 6.0]


def test_history_without_a_wall_falls_back_to_the_default(wired):
    # a segment whose run-start was pruned away has no base to count from
    source = _source(wired)
    runlog.emit_segment(freshness.RUNS, "run1", "generate", "syn", 4.0,
                        total=2, ran=2, status="ok", t="2026-07-04T10:00:04Z")
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    assert _by(plan, "syn", "generate").secs == corpus.PLANNER_DEFAULT_SECS


def test_planning_never_calls_list_basefiles(wired):
    # _history_secs' estimate is the run ledger's own wall seconds -- no
    # document count needed at all, for any step, so no reason left to call
    # list_basefiles() during planning either
    source = _source(wired)
    called = []
    real_list = source.list_basefiles
    source.list_basefiles = lambda: (called.append(1), real_list())[1]
    corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    assert not called


def test_history_falls_back_to_a_default_for_a_step_never_timed(wired):
    source = _source(wired)
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    assert _by(plan, "syn", "index").secs == corpus.PLANNER_DEFAULT_SECS


def test_a_large_never_built_source_does_not_inflate_the_total(wired):
    # a per-basefile fallback (the corpus mean, or 1.0s with no history at
    # all) used to be summed over every never-built basefile here,
    # so a source with no manifest history at all -- a sparse manifest after a
    # recipe-version bump, or a genuinely first build -- turned "unknown" into
    # "918410s" for a real corpus. The ledger-based estimate must not scale
    # with document count when it has nothing to go on: PLANNER_DEFAULT_SECS
    # flat, however large the source is.
    basefiles = tuple("doc%d" % i for i in range(50_000))
    source = Source("syn", lambda: list(basefiles), {
        "parse": Stage("parse", lambda bf: None, lambda bf: wired / ("%s.json" % bf),
                       inputs=lambda bf: []),
    }, artifacts=lambda: [])
    plan = corpus.build_invocation_plan({"syn": source}, ["syn"], whole_corpus=False)
    assert _by(plan, "syn", "parse").secs == corpus.PLANNER_DEFAULT_SECS


# --------------------------------------------------------------------------
# plan_verb_steps: the same thing for a single-verb run (`lagen all relate`)
# --------------------------------------------------------------------------

def test_plan_verb_steps_counts_one_step_per_source(wired):
    a, b = _source(wired, ("a",)), _source(wired, ("b",))
    b = dataclasses.replace(b, name="syn2")
    sources = {"syn": a, "syn2": b}
    assert [s.label for s in corpus.plan_verb_steps(sources, ["syn", "syn2"],
                                                    "parse")] \
        == ["syn parse", "syn2 parse"]
    assert [s.label for s in corpus.plan_verb_steps(sources, ["syn", "syn2"],
                                                    "relate")] \
        == ["syn relate", "syn2 relate", "relate cross-passes"]


def test_plan_verb_steps_skips_a_source_that_lacks_the_verb(wired):
    source = _source(wired)                      # registers parse only
    assert corpus.plan_verb_steps({"syn": source}, ["syn"], "versions") == []
    assert corpus.runs_step(source, "versions") is False
    # ... and an artifact-less source gets no relate/index/dump step
    bare = dataclasses.replace(source, artifacts=None)
    assert corpus.plan_verb_steps({"syn": bare}, ["syn"], "dump") == []


def test_a_one_source_run_plans_a_single_step(wired):
    # which is what makes `lagen sfs parse` keep the plain one-line counter:
    # invocation_bar opens no outer bar below two steps
    source = _source(wired)
    assert len(corpus.plan_verb_steps({"syn": source}, ["syn"], "parse")) == 1


def _uncatalogued(tmp_path):
    source = _source(tmp_path)
    return dataclasses.replace(source, artifacts=None)


def test_a_relate_of_only_uncatalogued_sources_plans_no_cross_passes(wired):
    # site, stats, remisser: nothing to relate, so no corpus-wide passes
    sources = {"syn": _uncatalogued(wired)}
    for plan in (corpus.plan_verb_steps(sources, ["syn"], "relate"),
                 corpus.build_invocation_plan(sources, ["syn"], whole_corpus=False)):
        assert not [s for s in plan if s.verb == "relate cross-passes"]
    both = {"syn": _source(wired), "site": _uncatalogued(wired)}
    assert [s for s in corpus.plan_verb_steps(both, ["syn", "site"], "relate")
            if s.verb == "relate cross-passes"]


def test_a_relate_of_only_uncatalogued_sources_does_nothing(wired, monkeypatch):
    def _boom(*a, **kw):
        raise AssertionError("a relate with nothing to relate must not run the cross-passes")

    monkeypatch.setattr(corpus, "_corr_watermark", _boom)
    corpus.cmd_relate({"syn": _uncatalogued(wired)}, ["syn"])
    assert not layout.CATALOG.exists()


def test_only_a_catalogued_source_s_layers_reopen_the_cross_passes(wired):
    # a sitenews edit rewrites a site artifact, which site declares as a
    # layer for generate's gate; the cross-passes never read it
    site_layer, ann = wired / "site.json", wired / "x.ann"
    site_layer.write_text("{}")
    ann.write_text("{}")
    sources = {"syn": dataclasses.replace(_source(wired), layers=lambda: [ann]),
               "site": dataclasses.replace(_uncatalogued(wired), layers=lambda: [site_layer])}
    before = corpus._corr_watermark(sources)
    # a step that writes drops the run's stat cache; so does this test
    site_layer.write_text('{"edited": true}')
    freshness.forget_stats()
    assert corpus._corr_watermark(sources) == before
    ann.write_text('{"edited": true}')
    freshness.forget_stats()
    assert corpus._corr_watermark(sources) != before
