"""The corpus-wide verbs: relate, index, dump, generate and the composites.

Everything a build does *across* sources once their documents are parsed --
building the shared catalog from the artifacts on disk, syncing the search
index, writing the bulk dumps, rendering the static site -- plus the status
verbs that report on it and the run instrumentation they share.

The verbs know no source. Every source-specific step a verb needs is a field
the source filled in when it registered (`lib/stage.py`): `artifacts` lists
what to read, `render` renders a page, `extra_pages` adds pages that are not
catalog rows, `write_pages` writes a source whose pages are not catalog rows
at all, `relate_cross` contributes to relate's cross-document block, and
`after[verb]` hangs arbitrary work off a verb. `build.py` composes the
registry and passes it in as each verb's first argument; no verb reads it as a
global (rule:lib-never-imports-vertical).

The pages generated through the REST API in-process (the faceted browse tree,
the subdomain projections) are the one thing a caller must still supply, as
`cmd_generate`'s `aggregates` callable: the API lives a layer above lib/.
"""

import contextlib
import hashlib
import os
import statistics
import sys
import time
import traceback
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from opensearchpy.exceptions import OpenSearchException

from .. import config
from . import (
    annstore,
    catalog,
    compress,
    dump,
    freshness,
    harvest,
    hierarki,
    labels,
    layout,
    pathgraph,
    render,
    runlog,
    search,
    sqlcache,
    unitindex,
    util,
    writerlock,
)
from . import stage as protocol

# the ferenda package root -- this module sits one level down, in lib/, so
# every recipe path below resolves to the same file a source's own
# `source.py` names
PKG = Path(__file__).parent.parent

DATA = config.DATA                            # corpus location (config.yml: data_root)
DUMPS = DATA / "dumps"                         # NDJSON bulk exports


# --------------------------------------------------------------------------
# derived layer: relate (catalog) + generate (static site). Corpus-wide verbs,
# not per-document Stages, for two reasons: relate writes shared catalog rows
# (not one output file per basefile), and a doc's generated HTML has a
# *data-dependent* prerequisite set -- its own artifact plus the artifacts of
# exactly the documents that cite it (its inbound set, read from the catalog).
# That set is not expressible in the static
# Stage.inputs(basefile) protocol. For now both rebuild whole; a per-doc
# incremental generate would key off that inbound set.
# --------------------------------------------------------------------------


# relate's per-source extraction (the documents/links it derives per artifact)
# lives wholly in catalog.py; index's unit shape + body extraction in
# search.py + text.py. A change to these re-stales the corresponding step the same
# way a parser edit re-stales parse (recipe-version rule).
# A recipe-version tuple must cover every first-party module whose edit can
# change the stage's output, not just the head module -- else editing an
# imported helper leaves the step "up to date -- skipped" and ships stale
# output until --force. catalog.py's per-artifact extraction lives in
# catalog_rows (the rows and edges one artifact becomes) and imports begrepp
# (alias synthesis), text (run flattening), markdown (begrepp uris),
# eu_structure (the eurlex description a row carries) and pinpoint (the
# provision label a row carries); a change to any re-stales relate.
RELATE_CODE = (PKG / "lib" / "catalog.py", PKG / "lib" / "catalog_rows.py",
               PKG / "lib" / "begrepp.py",
               PKG / "lib" / "text.py", PKG / "lib" / "markdown.py",
               PKG / "lib" / "labels.py",
               PKG / "lib" / "eu_structure.py", PKG / "lib" / "pinpoint.py")
# index reads the catalog rows (source signature, inbound-count ranking) it
# denormalises onto the search units, so a change to catalog.py re-stales it too.
INDEX_CODE = (PKG / "lib" / "search.py", PKG / "lib" / "text.py",
              PKG / "lib" / "catalog.py", PKG / "lib" / "catalog_rows.py",
              # the row fields catalog_rows derives through these two reach the
              # search unit the same way they reach the catalog row
              PKG / "lib" / "eu_structure.py", PKG / "lib" / "pinpoint.py",
              # doc_actions stores the case number through malnummer.normalize,
              # so a change to the shape changes what is indexed
              PKG / "lib" / "malnummer.py")
DUMP_CODE = (PKG / "lib" / "dump.py",)


def _swap_catalog(scratch, dest):
    """Atomically replace `dest` with the freshly built `scratch`, durably.

    First quiesce the *old* catalog's write-ahead log: a live `dest` is in WAL
    mode (any incremental relate leaves it so, and the serving layer keeps the
    sidecars present), and a stale `dest-wal` left beside the swapped-in file would
    be silently re-applied by the next reader onto the new base -- a corrupt old/new
    mix (`catalog.quiesce_wal`). Then the swap: the scratch was built with fsync off
    for speed (a crashed rebuild is discarded, not recovered), so this is its one
    durable moment -- fsync the finished file, rename it over `dest` (atomic within
    the directory, which is why scratch and dest must share one), then fsync the
    directory so the rename itself survives a host crash rather than leaving `dest`
    pointing at a half-synced inode."""
    catalog.quiesce_wal(dest)
    fd = os.open(scratch, os.O_RDONLY)
    os.fsync(fd)
    os.close(fd)
    os.replace(scratch, dest)
    dfd = os.open(dest.parent, os.O_RDONLY)
    os.fsync(dfd)
    os.close(dfd)


def cmd_compact():
    """Rewrite the live catalog contiguously: `VACUUM INTO` a sibling scratch,
    then swap it in like a full rebuild's (`_swap_catalog`).

    A full relate leaves every table and index scattered one page at a time
    across the file (the cited-by index: 399,000 pages in 294,000 runs on the
    2026-09-07 production catalog), and the disk under it streams at 50 MB/s
    but seeks at a few hundred per second -- so a cold index scan in the relate
    cross-passes ran for minutes where a contiguous one takes seconds (inbound
    counts: 468 s against 57 s). Incremental relates fragment slowly; the
    weekly cron job (docs/operating) keeps the layout close to contiguous.

    The pipeline's writer lease (build._dispatch) keeps this off a running
    relate and a relate off this; the copy reads one consistent snapshot, and
    serving connections open per request, so they pick the new file up at
    the next request. Prints the elapsed time and both sizes."""
    dest = layout.CATALOG
    assert dest.exists(), "no catalog at %s" % dest
    scratch = dest.with_name(dest.name + ".compact")
    if scratch.exists():
        scratch.unlink()                   # a crashed earlier run's leftover
    t0 = time.perf_counter()
    before = dest.stat().st_size
    con = catalog.connect_ro(dest)
    con.execute("VACUUM INTO ?", (str(scratch),))
    con.close()
    _swap_catalog(scratch, dest)
    print("compact: catalog rewritten contiguously -- %.1f GB -> %.1f GB "
          "(%.0fs)" % (before / 1e9, dest.stat().st_size / 1e9,
                       time.perf_counter() - t0))


# the lib code the relate cross-passes run -- their own recipe, apart from
# RELATE_CODE: an edit here re-runs only the __corr__ block (cheap), where an
# entry in RELATE_CODE re-extracts every document of every source. Each
# source's own cross-pass code joins through `Source.cross_code`.
CORR_CODE = (PKG / "lib" / "hierarki.py",)


def _layers(sources):
    """Every side file outside the catalog that a source's pages or
    cross-passes read (`Source.layers`): authored .ann/.corr layers, the
    versions-stage sidecars, the artifacts of a source that catalogues none.
    Sorted, deduplicated, so the fingerprint over them is stable."""
    return sorted({p for s in sources.values() if s.layers for p in s.layers()})


def _corr_watermark(sources, jobs=1):
    """The fingerprint over what the relate cross-passes read: every source's
    layers and the cross-pass code (CORR_CODE + each `Source.cross_code`) --
    the gate for re-running them, shared by cmd_relate and the targeted relate
    check (build._catalog_current_for), so both notice the same layer or code
    edits. 270,000 paths; `jobs` stat them in parallel. Only the catalogued
    sources' layers count: the cross-passes join catalog rows, and a source
    with none (site, remisser) declares its layers for generate's gate alone.
    Counted here, a sitenews push made the next relate run every cross-pass
    (930 s on production, 2026-09-29)."""
    return freshness.file_fingerprint(
        _layers({n: s for n, s in sources.items() if s.artifacts}) + list(CORR_CODE)
        + [p for s in sources.values() for p in s.cross_code],
        label="relate cross-passes", jobs=jobs)


# how many artifacts one hash job reads: at 13-44 ms an artifact on the
# production NFS mount a job is a few seconds, and the status line moves
HASH_CHUNK = 200


def _hash_job(chunk):
    # one hash job: catalog.content_hashes over one chunk of paths
    return list(catalog.content_hashes(chunk).items())


def pooled_content_hashes(paths, jobs, label):
    """`catalog.rebuild`'s `digests` callback: ``{str(path): content hash or
    None}`` for `paths`, `HASH_CHUNK` artifacts per job across `jobs`
    processes. Each artifact read is an OPEN+READ+CLOSE round trip on the
    production NFS mount, 13 ms (eurlex) to 44 ms (förarbete), and after a
    sync that moved every artifact's mtime relate read all of them: 2213 s
    for förarbete, 431 s for eurlex, serially (2026-09-06). Reports as
    "hashing rewritten artifacts" under `label` as chunks land."""
    report = util.status_throttle()
    hashes = {}
    for part in util.pooled(_hash_job, paths, jobs, chunk=HASH_CHUNK):
        hashes.update(part)
        report(len(hashes), len(paths), "%s  hashing rewritten artifacts" % label)
    return hashes


# how many dangling anchors relate names individually before the count stands
# alone; a systematic break shows itself in the first few
DANGLING_REPORT = 20
# The sources the anchor audit can answer for -- named by the document a link
# points *at*, not by the one citing it. Both render every provision through
# `page.provision_section`, which anchors on the artifact's own node id, so a
# fragment that names no node really is a dead link. No other source is on this
# list, because every other one mints anchors at render time that no `structure`
# node holds: sfs a change-act anchor per amendment (`1999:1229#L2007:1419`),
# eurlex an article and stycke alias (`32009R1107#29.6`), forarbete a page
# marker (`prop/1975:103#sid355`), coe a sub-paragraph pinpoint
# (`coe/005#A5P1Ld`), and `page.Toc` a generated anchor for any heading with no
# id at all. Asked of every source the audit reports 1 612 832 live links as
# broken. Adding a source here is a claim about its renderer -- read it first.
ANCHOR_EXACT = ("icrc", "untc")


def _plan_artifact_verb(verb, sources, names, destination):
    """What an artifact-reading corpus verb *would* do to each named source,
    for --dry-run: one line per source in the same "would" wording `report`
    uses for a per-document plan. A plan reads the artifact listers and
    nothing else -- it opens no catalog, no index and no output file."""
    for name in names:
        if sources[name].artifacts is None:
            continue
        print("%s %s: would read %d artifact(s) -> %s"
              % (verb, name, len(sources[name].artifacts()), destination(name)))


def _relates_any(sources, names):
    """Whether a relate over `names` has a catalogued source to relate. One
    that names only uncatalogued sources (site, stats, remisser) relates no
    document and changes nothing the cross-passes read (`_corr_watermark`),
    so it returns before their gate's stat pass over 270,000 paths."""
    return any(sources[name].artifacts for name in names)


def _concept_stubs(con):
    """The uris of the begrepp stubs: document rows with no artifact."""
    return {uri for (uri,) in con.execute(
        "SELECT uri FROM documents WHERE source = 'begrepp' AND path = ''")}


def _relate_pass(label, fn, *args, **kwargs):
    """Name and time each cross-pass without adding outer invocation steps."""
    util.status(0, None, "relate cross-passes: %s" % label)
    start = time.perf_counter()
    result = fn(*args, **kwargs)
    sys.stderr.write("\n")
    print("relate: %s finished in %.1f s" % (label, time.perf_counter() - start))
    return result


def cmd_relate(sources, names, force=None, jobs=1):
    """(Re)build each named source's rows in the shared catalog from its
    artifacts on disk -- documents + the citation edges they carry inline.
    Incremental on artifact content (unchanged artifacts are skipped); editing
    the extraction code (catalog.py) or passing --force re-extracts every
    artifact of the affected source. `force=None` reads the run's --force;
    a targeted generate passes False so its override stays local. `jobs`
    processes share the stat pass over the artifacts and the read + hash of
    the ones whose stat mark moved; the catalog writes stay single-process."""
    if not _relates_any(sources, names):
        print("relate: %s catalogue(s) no documents -- nothing to relate"
              % ", ".join(names))
        return
    if protocol.RUN.dry_run:
        _plan_artifact_verb("relate", sources, names, lambda _name: layout.CATALOG)
        print("relate: would run the cross-document passes (norm chain, "
              "delegation edges, regleringshierarki, concept stubs)")
        return
    force = protocol.RUN.force if force is None else force
    store = freshness.load_fingerprints()
    # a missing catalog invalidates every fingerprint -- the rows it claims are
    # current don't exist, so nothing may be skipped (matches stale_sources())
    catalog_missing = not layout.CATALOG.exists()
    # a full rebuild rewrites every row anyway: a missing catalog, or --force over
    # the whole corpus. Build it in a scratch file opened EXCLUSIVE (holds the lock
    # once instead of per statement -- the round-trip cost that dominates a
    # million-row rebuild, and the local-vs-NFS gap -- and drops the journal +
    # fsync), then swap it in atomically. Live readers keep serving the old catalog
    # untouched until the rename. Under --force the per-source `up_to_date` check
    # already returns False, and a missing catalog forbids skipping, so the scratch
    # is guaranteed to receive every requested source (never a partial catalog).
    published = {name for name, s in sources.items() if s.artifacts}
    full_rebuild = catalog_missing or (force and published <= set(names))
    layout.CATALOG.parent.mkdir(parents=True, exist_ok=True)
    # the scratch carries this run's id, so a run never writes -- or deletes --
    # a file another run could have chosen. The writer lease (build.main) is
    # what makes a second run impossible in the first place; this is the second
    # line, and it is also what makes an abandoned scratch nameable.
    if full_rebuild:
        # No fallback name for a missing run id: every name a lease-less caller
        # could choose is a name a second one chooses too, and `sweep_scratch`
        # would then delete a live rebuild's scratch as its own. A run id is
        # also exactly what says `build.main` minted this run -- and so that
        # the writer lease is held (rule:fail-fast).
        assert freshness.RUN_ID, \
            "a full relate needs a run id: it is what names the scratch " \
            "catalog and what says the writer lease is held"
        target = writerlock.scratch_name(layout.CATALOG, freshness.RUN_ID)
        for stale in writerlock.sweep_scratch(layout.CATALOG, freshness.RUN_ID):
            print("relate: discarded %s, left by an aborted rebuild" % stale.name)
        target.unlink(missing_ok=True)
    else:
        target = layout.CATALOG
    dirty = False
    touched = set()          # the document uris this run wrote or dropped
    # before any catalog write: a mark a stopped run left behind means the
    # documents it wrote were never named to the unit index
    unit_backlog = layout.CATALOG.exists() and unitindex.begin(layout.CATALOG)
    for name in names:
        source = sources[name]
        if source.artifacts is None:
            continue
        with util.step("%s relate" % name):
            # the artifact walk and its size+mtime pass are the whole gate, and
            # on a 200k-artifact source they are the first tens of seconds of
            # the step -- announced, not silent (see `util.checking`)
            util.checking("%s relate" % name)
            paths = source.artifacts()
            records = freshness.stat_records(paths, label="%s relate" % name, jobs=jobs)
            wm = freshness.fingerprint_of(records)
            if not catalog_missing and freshness.up_to_date(store, "relate", name, wm,
                                                  RELATE_CODE):
                print("relate %s: up to date (%d artifacts unchanged) -- skipped"
                      % (name, len(paths)))
                freshness._emit_segment("relate", name, 0.0, total=len(paths), ran=0,
                              skipped_fresh=len(paths), status="skipped")
                continue

            def progress(seen, total, changed, current, name=name):
                util.status(seen, total, "relate %s  %d changed  %s"
                            % (name, changed, current), actual=changed)

            recode = freshness.code_changed(store, "relate", name, RELATE_CODE)
            if recode and not force:
                print("relate %s: extraction code changed -- re-extracting all" % name)
            t0 = time.perf_counter()
            docs, edges, changed, written = catalog.rebuild(
                target, name, paths, progress=progress, force=force or recode,
                data_root=DATA, exclusive=full_rebuild,
                stats={p: (size, mtime_ns) for p, size, mtime_ns in records},
                digests=lambda stale, name=name: pooled_content_hashes(
                    stale, jobs, "relate %s" % name))
            touched |= written
            freshness._emit_segment("relate", name, time.perf_counter() - t0, total=docs,
                          ran=changed, status="ok")
            freshness.record_step(store, "relate", name, wm, RELATE_CODE)
            dirty = True
            sys.stderr.write("\n")
            print("relate %s: %d documents, %d links (%d re-extracted this run)"
                  % (name, docs, edges, changed))

    # cross-document post-passes (need the whole catalog, so they run last):
    # each source's own `relate_cross` contribution, then the corpus-wide ones
    # -- the norm chain, the delegation edges, the regleringshierarki ladders, a
    # stub begrepp node for every defined term / nyckelord the corpus
    # references. Their inputs are the catalog (changed only if a source was
    # re-related above) and the authored layers (the .corr and .ann files a
    # source reads), so a no-op run skips them too -- gated on a fingerprint
    # over all of them.
    # one step of a multi-step run whichever way the gate falls, so the
    # outer bar counts the same sequence it planned
    with util.step("relate cross-passes"):
        corr_wm = _corr_watermark(sources, jobs)
        if dirty or force or not freshness.fingerprint_fresh(store, "relate", "__corr__",
                                                   corr_wm):
            t0 = time.perf_counter()
            sqlcache.prewarm(target)
            con = sqlcache.batch_cache(
                catalog.connect(target, data_root=DATA, exclusive=full_rebuild), target)
            # This single batch writer repeatedly joins the same metadata.
            # Keep its working pages and temporary sorts off the slow disk;
            # serving connections retain their small per-request cache.
            con.execute("PRAGMA temp_store=MEMORY")
            # the concept stubs are the only document rows these passes write
            # (synthesize_concepts, hierarki's ladder stubs): the ones added or
            # removed join what the unit index compares
            stubs = _concept_stubs(con)
            # each source's own contribution first (pinning a genomför-direktiv
            # statement to the paragraf it transposes, loading the .corr layers,
            # auditing a commentary's anchors): they read and write their own rows
            # and are independent of each other and of the corpus-wide passes below
            counts, warnings = {}, []
            for s in sources.values():
                if s.relate_cross:
                    more, lines = _relate_pass(s.name, s.relate_cross, con, jobs)
                    counts.update(more)
                    warnings += lines
            folded = _relate_pass("concept canonicalization", catalog.canonicalize_concepts, con)
            concepts = _relate_pass("concept stubs", catalog.synthesize_concepts, con)
            # No later pass changes links. Count now, while their index is
            # warm: the hierarchy's artifact reads can evict it from the OS
            # cache. Any ladder-only stubs minted later have zero citations.
            stamped = _relate_pass("inbound counts", catalog.stamp_inbound_counts, con)
            # the repeal relations are links, so this reads them here too: a
            # föreskrift's repeal date lives on the relation its repealer
            # states, and every listing reads it off the target's `expired`
            expired = _relate_pass("repeal dates", catalog.stamp_repeal_dates, con)
            # the norm hierarchy: which rule derives its authority from which. Needs
            # every source related (a chain crosses EU -> lag -> förordning ->
            # föreskrift), so it runs here rather than per source.
            chain = _relate_pass("norm chain", catalog.rebuild_norm_chain, con)
            # ordering invariant: rebuild_norm_chain DELETEs its table, so the
            # derived delegation edges always re-insert after it; the ladder rows
            # store canonical concept uris, so they build after
            # canonicalize_concepts (above) -- never join its UPDATE loop
            delegated, deleg_dup = _relate_pass(
                "delegation", hierarki.derive_delegation_edges, con)
            ladder_stats = _relate_pass(
                "regleringshierarki", hierarki.rebuild_regleringshierarki,
                con, curated=hierarki.hierarki_layers(), jobs=jobs)
            # The same question the kommentar anchor audit asks of one commentary
            # and its host act, asked of the whole citation graph: a link whose
            # fragment names no node in the document it points at. Its home is here
            # because relate is what writes the `links` rows -- the graph exists for
            # the first time, and the catalog is already open.
            #
            # Worth the pass: run by hand it found 126 treaty references pointing
            # at an `#A42` on a Hague Convention that anchors its Regulations'
            # articles under `#Annex42`, and every count involved -- links written,
            # documents related -- looked healthy throughout.
            # one pass, not two: the scan reads every anchored link and parses each
            # distinct target artifact, so calling it again only to count them cost
            # the whole walk twice inside the nightly build
            dangling = _relate_pass("anchor audit", catalog.dangling_anchors,
                                   con, ANCHOR_EXACT)
            touched |= stubs ^ _concept_stubs(con)
            con.commit()
            con.close()
            freshness._emit_segment("relate", "__corr__", time.perf_counter() - t0, status="ok")
            freshness.record_fingerprint(store, "relate", "__corr__", corr_wm)
            dirty = True
            print("relate: %d norm-chain relations" % chain)
            print("relate: %d förordning->lag delegation edges derived from the "
                  "title pair and the delegation clauses (%d already stated)"
                  % (delegated, deleg_dup))
            print("relate: %d regleringshierarki rows over %d ladders "
                  "(verbatim %d, aligned labels %d, genomförande %d; %d chain "
                  "documents offer no concept, %d definitions sit off the chain, "
                  "%d lone ladders dropped)"
                  % (ladder_stats["rows"], ladder_stats["ladders"],
                     ladder_stats["verbatim"], ladder_stats["aligned_labels"],
                     ladder_stats["genomforande"],
                     ladder_stats["chain_docs_no_concept"],
                     ladder_stats["defs_off_chain"],
                     ladder_stats["single_dropped"]))
            # the sources' own counts, in registration order
            for label, value in counts.items():
                print("relate: %d %s" % (value, label))
            print("relate: %d inflected concept variants folded onto canonical begrepp"
                  % folded)
            print("relate: %d concept stubs minted from defined terms + nyckelord"
                  % concepts)
            print("relate: inbound counts stamped on %d cited documents" % stamped)
            print("relate: repeal date stamped on %d repealed documents" % expired)
            # ... and their warnings, which a hook hands over already worded
            for line in warnings:
                print("relate: %s" % line)
            print("relate: %d link(s) point at an anchor their target does not "
                  "have (%s -- the sources whose pages offer exactly their "
                  "artifact's anchors)" % (len(dangling), ", ".join(ANCHOR_EXACT)))
            for from_uri, to_uri, count in dangling[:DANGLING_REPORT]:
                print("relate: WARNING %s -> %s (%d) -- the document is held, the "
                      "anchor is not in it" % (from_uri, to_uri, count))
        else:
            print("relate: nothing changed -- cross-document passes skipped")
            freshness._emit_segment("relate", "__corr__", 0.0, status="skipped")
    # publish the freshly built scratch over the live catalog atomically -- only now,
    # after every source + the cross-document passes have landed, so a reader never
    # sees a half-built catalog. (Guarded on existence for the degenerate case where
    # no artifact-backed source was requested and nothing was written.)
    if full_rebuild and target.exists():
        _swap_catalog(target, layout.CATALOG)
    if dirty and layout.CATALOG.exists():
        # the stamp is what `stats compute` is gated on: the corpus measurements
        # are facts about the whole catalog, whose 7 GB no stage can hash per
        # run, and every change to it comes through here (parse -> relate)
        catalog.write_stamp(layout.CATALOG)
        # the /api/v1/path graph as a sidecar beside the catalog (rsync'd with
        # it): the serving process then loads arrays in under a second instead
        # of scanning 15.6M link rows -- which on prod's ~80-IOPS disk is the
        # difference between a warm start and hours (lib/pathgraph)
        t0 = time.perf_counter()
        n, m = pathgraph.write_sidecar(layout.CATALOG)
        print("relate: path graph sidecar written -- %d documents, %d edges "
              "(%.1fs)" % (n, m, time.perf_counter() - t0))
    # the unit store and filter behind /api/v1/range/{prefix} and /range/filter:
    # it compares only the documents this run wrote or dropped, or every one
    # after a --force or a full rebuild, and returns at once when there are none
    # (it also builds a missing store, a first run after deploy)
    if layout.CATALOG.exists():
        t0 = time.perf_counter()
        units, rewritten = unitindex.update(
            layout.CATALOG, {n: s.pinpoints for n, s in protocol.SOURCES.items()}, jobs,
            ignore_code=protocol.RUN.ignore_code_changes,
            withheld=protocol.withheld(),
            changed=None if force or full_rebuild or unit_backlog else touched)
        print("relate: unit index written -- %d units, %d documents rewritten (%.1fs)"
              % (units, rewritten, time.perf_counter() - t0))
    if dirty:
        freshness.save_fingerprints(store)
    print("catalog: %s" % layout.CATALOG)


# A source whose catalog rows are internal registry rather than reader-facing
# pages declares `searchable=False`: its rows stay in `documents` (relate and
# the source's own verbs read them), the index holds no units for it, and a
# prior index's units are purged. Composed as a field on the source, because a
# search hit that leads nowhere is a property of the source, not of search.
def cmd_index(sources, names, jobs=1):
    """Sync the OpenSearch full-text index for each named source from the catalog
    + artifacts -- a whole-document unit plus one fragment per § node, the
    paragraph-precise search behind the killer feature. Incremental: only new or
    content-changed documents are (re)indexed and vanished ones dropped, so a
    re-run with nothing changed is cheap. Editing the index code (search.py /
    text.py) or passing --force reindexes every document of the affected source.
    `relate` is its prerequisite (run that first). `jobs>1` fans the bulk
    round-trips across threads. Needs a running OpenSearch (OPENSEARCH_URL,
    default http://localhost:9200)."""
    if protocol.RUN.dry_run:
        # named before any connection is opened: a plan must reach neither the
        # cluster nor the catalog
        for name in names:
            if sources[name].artifacts is None:
                continue
            print("index %s: would %s search index '%s' on %s"
                  % (name,
                     "sync the" if sources[name].searchable else "purge its units from the",
                     search.INDEX, config.OPENSEARCH_URL))
        return False
    store = freshness.load_fingerprints()
    dirty = had_errors = False
    # one keep-alive connection per bulk thread, or the pool discards and
    # re-handshakes on every round-trip
    index = search.SearchIndex(pool_maxsize=jobs)
    con = catalog.connect(layout.CATALOG)
    # a dropped index invalidates every fingerprint -- skipping would leave the
    # source's docs unindexed, so nothing may be skipped until it's rebuilt
    index_present = index.exists()
    # the corpus-wide inbound-count map is ~7s to build over a 10M-row link table
    # and identical for every source -- build it once, not once per source
    inbound_counts = catalog.document_inbound_counts(con)
    for name in names:
        source = sources[name]
        if source.artifacts is None:
            continue
        # an unsearched source's step also fingerprints its own registration
        # module (`<package>/source.py`), where `searchable` is declared -- so
        # flipping the flag restales exactly that source's step (the recorded
        # recipe no longer matches), instead of "up to date" leaving stale
        # units indexed indefinitely
        assert source.searchable or source.registration, (
            "%s declares searchable=False but no registration module, so "
            "flipping the flag back would leave stale units indexed" % name)
        code = INDEX_CODE + (() if source.searchable else source.registration)
        with util.step("%s index" % name):
            # the catalog signature is one aggregate query over every row of
            # this source -- seconds on the big ones, and the only thing
            # happening until it answers
            util.checking("%s index" % name)
            wm = catalog.source_content_signature(con, name)
            if index_present and freshness.up_to_date(store, "index", name, wm, code):
                print("index %s: up to date (catalog unchanged) -- skipped" % name)
                freshness._emit_segment("index", name, 0.0, ran=0, status="skipped")
                continue
            if not source.searchable:
                t0 = time.perf_counter()
                index.wait_for_task(index.delete_source_async(name),
                                    "purge %s" % name)
                freshness._emit_segment("index", name, time.perf_counter() - t0, total=0,
                              ran=0, status="ok")
                freshness.record_step(store, "index", name, wm, code)
                dirty = True
                print("index %s: not a search source -- stale units purged" % name)
                continue

            def progress(seen, total, current="", name=name):
                util.status(seen, total, "index %s  %s" % (name, current))
            recode = freshness.code_changed(store, "index", name, code)
            if recode and not protocol.RUN.force:
                print("index %s: index code changed -- reindexing all" % name)
            t0 = time.perf_counter()
            docs, indexed, errors, missing, skipped, deleted = index.index_source(
                con, name, progress=progress, jobs=jobs, force=protocol.RUN.force or recode,
                inbound_counts=inbound_counts)
            freshness._emit_segment("index", name, time.perf_counter() - t0, total=docs,
                          ran=indexed, errors=len(errors), skipped_fresh=skipped,
                          status="errors" if errors else "ok")
            freshness.record_step(store, "index", name, wm, code)
            dirty = True
            had_errors |= bool(errors)
            sys.stderr.write("\n")
            print("index %s: %d documents -> %d units indexed, %d up to date, "
                  "%d deleted, %d errors"
                  % (name, docs, indexed, skipped, deleted, len(errors)))
            if errors:
                _report_index_errors(name, errors)
            if missing:
                print("index %s: %d catalogued artifacts gone from disk, skipped "
                      "(run `lagen %s relate` to prune): %s"
                      % (name, len(missing), name, ", ".join(missing[:5])
                         + (" ..." if len(missing) > 5 else "")))
    con.close()
    if dirty:
        freshness.save_fingerprints(store)
    print("search index '%s' on %s" % (search.INDEX, config.OPENSEARCH_URL))
    return had_errors


INDEX_ERROR_SAMPLES = 3         # distinct reasons shown per failing index run


def _report_index_errors(name, errors):
    """Print what the cluster actually rejected, grouped by reason.

    The bulk helper hands back the failed items in full; the count alone used to
    be all that survived, so a run that lost 70,909 units left nothing to say
    *why* -- the reason had to be re-derived from cluster stats that a restart had
    already rolled over. Grouped rather than dumped: a rejection is systemic (one
    breaker trip fails a whole chunk), so a handful of distinct reasons covers
    tens of thousands of items, and one id per reason is enough to go look."""
    reasons = {}
    for item in errors:
        # the helper reports one {op_type: {_id, status, error}} per failed item;
        # it is untyped, so the shape is read rather than assumed
        info: dict = next(iter(item.values()), {})
        err = info.get("error") or {}
        key = (info.get("status"),
               err.get("type") if isinstance(err, dict) else str(err)[:60])
        seen, sample = reasons.get(key, (0, None))
        reasons[key] = (seen + 1, sample or info.get("_id"))
    for (status, kind), (count, sample) in sorted(
            reasons.items(), key=lambda kv: -kv[1][0])[:INDEX_ERROR_SAMPLES]:
        print("index %s:   %d x [%s] %s (e.g. %s)"
              % (name, count, status, kind, sample))
    if len(reasons) > INDEX_ERROR_SAMPLES:
        print("index %s:   ... and %d more distinct reasons"
              % (name, len(reasons) - INDEX_ERROR_SAMPLES))


def _dump_targets(source):
    """The `(file_stem, step_kind, lister)` targets `cmd_dump` writes for
    `source`: its main `<name>.ndjson.gz` dump, plus `<name>-versions.ndjson.gz`
    when the source keeps historical consolidations (`version_artifacts`).
    `step_kind` is `"dump"` for the main dump and `"dump-versions"` for the
    companion, so both keep their own fingerprint gate and ledger segment while
    recording under the real source name (`source.name`) on `/ops`. A source
    registered with `republished=False` has no target: its text is not ours to
    republish."""
    if source.artifacts is None or not source.republished:
        return ()
    targets = [(source.name, "dump", source.artifacts)]
    if source.version_artifacts is not None:
        targets.append(("%s-versions" % source.name, "dump-versions",
                        source.version_artifacts))
    return targets


def _dump_one(store, source_name, stem, kind, lister, jobs):
    out = DUMPS / ("%s.ndjson.gz" % stem)
    dump.migrate_records(out)
    util.checking("%s dump" % stem)
    paths = lister()
    records = freshness.stat_records(paths, label="%s dump" % stem, jobs=jobs)
    wm = freshness.fingerprint_of(records)
    if out.exists() and freshness.up_to_date(store, kind, source_name, wm, DUMP_CODE):
        print("dump %s: up to date (%d artifacts unchanged) -- skipped"
              % (stem, len(paths)))
        freshness._emit_segment(kind, source_name, 0.0, total=len(paths), ran=0,
                                skipped_fresh=len(paths), status="skipped")
        return False

    def progress(seen, total, stem=stem):
        util.status(seen, total, "dump %s" % stem)
    t0 = time.perf_counter()
    # documents new to the dump are appended as one more gzip member;
    # a document that changed in place or vanished, a code change or
    # --force rewrite the file, so no uri ever appears twice
    new = (None if protocol.RUN.force or not out.exists()
           or freshness.code_changed(store, kind, source_name, DUMP_CODE)
           else dump.appendable(dump.read_records(out), records))
    if new:
        lines = dump.append_to_dump(new, out, progress=progress, jobs=jobs)
        what = "%d new document(s) appended" % lines
    else:
        lines = dump.dump_source(paths, out, progress=progress, jobs=jobs)
        what = "%d documents" % lines
    dump.write_records(out, records)
    freshness._emit_segment(kind, source_name, time.perf_counter() - t0,
                            total=len(paths), ran=lines, status="ok")
    freshness.record_step(store, kind, source_name, wm, DUMP_CODE)
    sys.stderr.write("\n")
    print("dump %s: %s -> %s" % (stem, what, out))
    return True


def cmd_dump(sources, names, jobs=1):
    """Write a gzipped NDJSON bulk dump per named source -- every artifact, one
    compact JSON per line, byte-equivalent to the on-disk artifact (the citation
    graph is already inline, so each line is self-contained), plus a companion
    `<source>-versions.ndjson.gz` for sources that keep historical consolidations
    (sfs, eurlex). The machine-readable corpus export that replaces the retired
    RDF/Fuseki dumps. `jobs` processes share the stat pass that gates each
    source."""
    if protocol.RUN.dry_run:
        for name in names:
            for stem, _kind, lister in _dump_targets(sources[name]):
                print("dump %s: would read %d artifact(s) -> %s"
                      % (stem, len(lister()), DUMPS / ("%s.ndjson.gz" % stem)))
        return
    DUMPS.mkdir(parents=True, exist_ok=True)
    store = freshness.load_fingerprints()
    dirty = False
    for name in names:
        targets = _dump_targets(sources[name])
        if not targets:
            continue
        with util.step("%s dump" % name):
            for stem, kind, lister in targets:
                dirty |= _dump_one(store, name, stem, kind, lister, jobs)
    if dirty:
        freshness.save_fingerprints(store)


def _harvest_counts(result):
    """`(seen, changed)` from what a harvest returned, or `(None, None)`.

    Every harvest returns that pair -- documents the sweep enumerated upstream,
    and documents it actually wrote -- summing its own scopes first, because
    only the harvest knows whether its numbers are per agency, per sector or per
    doctype. A dry run returns nothing and counts nothing.

    The pair reaches the ledger as a segment's (total, ran), the same measures
    every other step reports: how much there was, and how much did work."""
    if result is None:
        return None, None
    seen, changed = result
    return seen, changed


HARVEST_KEY = "all"     # errors.json basefile of a full discovery harvest


def _run_harvest(source, scopes):
    """Run one source's bulk discovery harvest, banner and ledger segment
    included; True when it failed. `scopes` narrows the sweep to named
    sub-corpora (forarbete doctypes, eurlex sectors) and is empty for a full
    discovery run. The one home of the harvest call, shared by `cmd_download_all`
    and the single-source dispatch so the two can't drift."""
    name = source.name
    if source.origin and not source.self_banner:
        label = "%s %s" % (name, "/".join(scopes)) if scopes else name
        util.harvest_start("%s download" % label, source.origin)
    # the errors.json key of a harvest failure: the harvest has no basefile,
    # so the scopes it swept stand in for one ("sfs/download/all")
    key = "/".join(scopes) or HARVEST_KEY
    t0 = time.perf_counter()
    try:
        # every source computed "N seen, M changed" and printed it; the ledger
        # recorded neither, so the dashboard could not say what a nightly
        # download brought in (all 70 prod segments carried total=null, ran=null)
        harvest.UNREAD_LISTINGS.clear()
        seen, changed = _harvest_counts(source.harvest(scopes))
        unread = list(harvest.UNREAD_LISTINGS)
        freshness._emit_segment("download", name, time.perf_counter() - t0,
                      total=seen, ran=changed, errors=len(unread),
                      status="errors" if unread else "ok")
        if unread:
            freshness._apply_outcomes(name, [(
                "download", key, "listing not read: " + "; ".join(unread), "")], [])
            return True
        freshness._apply_outcomes(name, [], [("download", key)])
    except Exception as e:  # noqa: BLE001 — per-source resilience point: one source's harvest failure must not abort the remaining sources; printed + nonzero exit at end (rule:no-catch-log-continue)
        traceback.print_exc()
        freshness._emit_segment("download", name, time.perf_counter() - t0,
                      status="errors", errors=1)
        # the traceback above goes to the cron log on the host, which a reader
        # of the ledger (`lagen all runs`, an agent in the container) cannot see
        freshness._apply_outcomes(name, [(
            "download", key, "%s: %s" % (type(e).__name__, e),
            traceback.format_exc())], [])
        return True
    return False


def cmd_download_all(sources, names, jobs):
    """Upstream discovery + fetch for each named source: the bulk harvest where a
    source has one (sweeping in newly-published documents), else its per-document
    download stage over the ids it already knows. The slow, network-bound head of
    the pipeline -- kept separate from `rebuild` so the offline rebuild stays fast.
    A source derived from another's dump (kommentar/begrepp) has nothing to fetch
    and is skipped."""
    had_errors = False
    for name in names:
        source = sources[name]
        if not runs_step(source, "download"):
            continue
        with util.step("%s download" % name):
            if source.harvest is not None:
                had_errors |= _run_harvest(source, [])   # [] = full discovery
            else:
                basefiles = source.list_basefiles()
                result = freshness.run_action(source, "download", basefiles, jobs)
                report(source, "download", result, basefiles, full_source=True)
                had_errors |= bool(result.errors)
            run_after(sources, [name], "download")
    return had_errors


def _run_stage_full(source, step, jobs):
    """Run a per-document stage (parse/versions) over a whole source: list its
    keys once, then `freshness.run_action`, whose scan books every fresh key
    without a worker and sends the stale ones to the pool as it finds them.
    Shared by `cmd_all` and the single-source dispatch so a direct
    `lagen <src> parse` behaves the same. Returns whether any document errored.

    The scan is the gate: a source with nothing stale prints "up to date --
    skipped" and emits a skipped segment, as the retired whole-source
    fingerprint used to, but it costs one pass over the tree and no worker
    round-trips instead of two passes and one round-trip per fresh document.
    The listing itself is announced first: on a cold cache it is the seconds
    that used to read as a hang before the first counter appeared.

    The source's `after[step]` hooks run here too, and only when the stage
    ran: a skipped stage left every artifact as it was, so a hook that
    derives from them (dv's case-number snapshot, the versions sidecars)
    can only rewrite what it wrote last time -- dv's used to sweep 200k
    artifacts to do exactly that on every "up to date -- skipped" rebuild.
    A hook that crashes is owed: the gate store keeps a `__hooks__` mark for
    the stage from before the hooks run until they finish, and a later run
    that finds nothing stale still runs them while the mark stands."""
    util.status(0, None, "%s %s  listing basefiles" % (source.name, step))
    run_before(source, step)
    basefiles = protocol.stage_basefiles(source, step)
    result = freshness.run_action(source, step, basefiles, jobs)
    store = freshness.load_fingerprints()
    owed = freshness.manifest_key(step, "__hooks__", source.name)
    if not result.planned and not result.errors and owed not in store:
        print("%s %s: up to date -- skipped" % (step, source.name))
        # the fresh keys still heal their ledger entries, the way `report`
        # folds them in; the segment says skipped so the run detail shows
        # the whole pipeline (§2) and the planner's skip prediction holds
        freshness._apply_outcomes(source.name, [], result.fresh)
        freshness._emit_segment(step, source.name, 0.0, total=len(basefiles),
                                ran=0, skipped_fresh=len(basefiles),
                                status="skipped")
        return False
    report(source, step, result, basefiles, full_source=True)
    if not protocol.RUN.dry_run:
        store[owed] = {"since": util.now_iso()}
        freshness.save_fingerprints(store)
    _after_hooks(source, step)
    freshness.forget_stats()          # the hooks may have written sidecars
    store.pop(owed, None)
    freshness.save_fingerprints(store)
    return bool(result.errors)


def run_before(source, step):
    """Run the source's `before[step]` hooks, which bring what it lists its
    documents from up to date with the download tree."""
    for hook in source.before.get(step, ()):
        hook()


def _after_hooks(source, verb):
    # a dry run does no work at all: the versions hooks parse and write
    # whatever the (unbuilt) fan-out left missing, so under -n they would do
    # the whole stage's work serially in the main process
    if protocol.RUN.dry_run:
        return
    for hook in source.after.get(verb, ()):
        hook()


def run_after(sources, names, verb):
    """Run each named source's corpus-level `after[verb]` hooks -- the work a
    source hangs off a standard verb (dv reconciles its artifact tree and
    refreshes the case-number snapshot once its parse sweep is through). Called
    with the whole run's names after each corpus verb, and with one name after
    a targeted per-document run; a full-source parse/versions run fires its
    own hooks from `_run_stage_full`, and only when the stage ran."""
    for name in names:
        _after_hooks(sources[name], verb)
    freshness.forget_stats()          # a hook may have written layers or artifacts


def run_phase(sources, names, verb, jobs):
    """Run every stage of the named sources that declares `phase == verb` -- a
    per-document stage that belongs after a corpus verb rather than in the
    leading parse/versions loop (`stats compute` measures the catalog relate has
    just rebuilt). True when one of them errored."""
    had_errors = False
    for name in names:
        source = sources[name]
        for stage_name, stage in source.stages.items():
            if stage.phase != verb:
                continue
            basefiles = protocol.stage_basefiles(source, stage_name)
            result = freshness.run_action(source, stage_name, basefiles, jobs)
            report(source, stage_name, result, basefiles, full_source=True)
            had_errors |= bool(result.errors)
    return had_errors


@dataclass(frozen=True)
class PlannedStep:
    """One step of an upfront `build_invocation_plan` -- a source's parse, or
    one of the corpus-wide verbs, before it runs. `skip` is a best-effort
    prediction: for parse/versions, whether the run ledger's last recorded
    segment for this (step, source) was itself a skip (a heuristic, not the
    real gate -- see `build_invocation_plan`); always False for relate/index/
    dump/generate, which are always planned as "will run". `secs` is the
    predicted duration if it runs, 0.0 if predicted to skip."""
    source: str      # "" for a step naming no single source (a whole-corpus generate)
    verb: str
    skip: bool
    secs: float

    @property
    def label(self):
        return "%s %s" % (self.source, self.verb) if self.source else self.verb


PLANNER_DEFAULT_SECS = 5.0   # a (verb, source) the ledger has never timed


def _history_secs(history, verb, source):
    """A step's predicted duration: the run ledger's own median *wall* seconds
    for this exact (verb, source) key (`runlog.duration_history`'s `wall`
    list -- not `secs`, which a parallel stage reports as the sum of its
    workers' seconds, 32x the wall on a 32-worker box; and not its
    rate-scaled `median`/`vals`, which need a fresh document count to turn
    back into seconds, and getting one cheaply is exactly what this plan
    cannot do; see the module docstring), or `PLANNER_DEFAULT_SECS` for a
    step that has never run. An estimate for the outer bar's ETA, not a
    promise -- `InvocationBar` re-paces it on how fast the finished steps ran
    against their predictions, so a corpus that has grown since the last
    measurement just makes the ETA read a little low until a step finishes."""
    entry = history.get((verb, source))
    return (statistics.median(entry["wall"]) if entry and entry["wall"]
            else PLANNER_DEFAULT_SECS)


def build_invocation_plan(sources, names, *, whole_corpus, download=False):
    """The step sequence `cmd_all` is about to run over `names`, predicted up
    front for the outer invocation bar: which steps its own freshness gates
    will skip, and how long the rest are likely to take. One `PlannedStep` per
    call `cmd_all` actually makes -- per-(name, parse/versions) and
    per-(name, generate) when not `whole_corpus`, matching the granularity
    `cmd_all` already loops at; one aggregate step each for relate/index/dump
    (each a single call over every name) and for a whole-corpus generate.

    This function's own cost is the point: it runs *before* the first line of
    a `lagen all rebuild` prints, so every one of its checks has to be cheap
    regardless of corpus size, or the plan itself becomes the reason a run
    sits there doing nothing visible. Two things that look cheap are not, and
    neither is used here:

    * the per-document staleness scan (`freshness._scan`, parse/versions'
      own gate) walks every basefile and stats every one of its input files
      -- exactly what makes it trustworthy for the real run's skip decision,
      and exactly why running it a second time, for every source, before
      printing anything, was a felt delay (doubling a cost `_run_stage_full`
      pays once for real). Skip prediction here instead reads
      `runlog.last_segments`: was
      the most recent recorded run of this (step, source) a skip? A stale
      heuristic (a code edit or a newly-downloaded document since that run
      would flip the real answer) is the trade for a lookup in an
      already-loaded dict instead of a disk pass -- and a wrong prediction
      only skews the bar's total, per `_history_secs`.
    * `source.artifacts()` (relate's own gate, and the document-count divisor
      a rate-scaled prediction would need for index/dump/generate)
      walks the parsed-artifact tree on disk. Also not called: relate/index/
      dump/generate are planned as "will run" unconditionally, timed from
      `_history_secs`'s ledger wall seconds, which needs no document count
      at all -- see its own docstring.

    Download's own steps are planned when the run has one (`lagen all all`):
    each is one `util.step` inside `cmd_download_all` like any other, and its
    predicted seconds come from the ledger the same way. The prediction is
    weaker than the rest -- a harvest's cost is network-bound, not a function
    of the corpus on disk -- but `InvocationBar.finish` re-paces the ETA on
    real elapsed time regardless, so a wrong guess costs a skewed ETA early in
    the run and nothing else."""
    last = runlog.last_segments(freshness.RUNS)
    history = runlog.duration_history(freshness.RUNS)
    steps = []
    if download:
        steps += _download_steps(sources, names, history)
    for step in ("parse", "versions"):
        for name in names:
            source = sources[name]
            if step not in source.stages:
                continue
            seg = last.get((step, name))
            if seg is not None and seg["status"] == "skipped":
                steps.append(PlannedStep(name, step, True, 0.0))
                continue
            steps.append(PlannedStep(name, step, False,
                                     _history_secs(history, step, name)))
    # relate/index/dump each run one step per artifact-backed source, plus
    # relate's cross-document passes over the whole catalog -- exactly the
    # `util.step` calls their own loops make
    steps += _artifact_verb_steps(sources, names, "relate", history)
    if _relates_any(sources, names):
        steps.append(PlannedStep("", "relate cross-passes", False,
                                 _history_secs(history, "relate", "__corr__")))
    for verb in ("index", "dump"):
        steps += _artifact_verb_steps(sources, names, verb, history)
    if whole_corpus:
        steps += generate_steps(sources, history)
    else:
        # every named source gets a generate call regardless of `artifacts`
        # (site/stats/remisser have none but still write pages -- see
        # `Source.artifacts`'s docstring), unlike relate/index/dump above,
        # which cmd_all's own loops (inside cmd_relate/cmd_index/cmd_dump)
        # skip for exactly those sources
        for name in names:
            steps.append(PlannedStep(name, "generate", False,
                                     _history_secs(history, "generate", name)))
    return steps


def runs_step(source, verb):
    """Whether a single-verb run over `verb` visits `source` at all -- the one
    predicate `plan_verb_steps` and `build._dispatch`'s own loop share, so the
    plan counts exactly the steps the run enters. relate/index/dump skip a
    source that catalogues no artifacts; download skips one with neither a
    bulk harvest nor a per-document download stage (kommentar/begrepp derive
    from another source's dump and fetch nothing); every other verb is
    whichever stages and actions the source registers. `status` reads what is
    on disk and so answers for every source."""
    if verb == "download":
        return source.harvest is not None or "download" in source.stages
    if verb == "dump":
        return source.artifacts is not None and source.republished
    if verb in ("relate", "index"):
        return source.artifacts is not None
    if verb == "status":
        return True
    return verb in source.stages or verb in source.actions


def _artifact_verb_steps(sources, names, verb, history):
    """One step per name `cmd_relate`/`cmd_index`/`cmd_dump` will visit --
    they all skip a source with no artifacts of its own (`artifacts is
    None`), so the plan skips it too."""
    return [PlannedStep(name, verb, False, _history_secs(history, verb, name))
            for name in names if runs_step(sources[name], verb)]


def _download_steps(sources, names, history):
    """One step per name a download run will visit: a source with a bulk
    harvest, or one whose per-document download stage refetches what it
    already knows. A source derived from another's dump has neither and is
    skipped -- the same condition `cmd_download_all` loops on."""
    return [PlannedStep(name, "download", False,
                        _history_secs(history, "download", name))
            for name in names if runs_step(sources[name], "download")]


def generate_steps(sources, history=None):
    """The steps `cmd_generate` opens on a full run: "generate" (the
    corpus-wide checks and reads), one "<source> generate" per source with
    pages, and "site generate" (the corpus-wide pages)."""
    if history is None:
        history = runlog.duration_history(freshness.RUNS)
    return ([PlannedStep("", "generate", False,
                         _history_secs(history, "generate", "__site__"))]
            + [PlannedStep(name, "generate", False,
                           _history_secs(history, "generate", name))
               for name in sorted(sources) if sources[name].render]
            + [PlannedStep("site", "generate", False,
                           _history_secs(history, "generate", "site"))])


def plan_verb_steps(sources, names, verb):
    """The step sequence a *single-verb* run over `names` will make -- what
    `build_invocation_plan` is to `lagen all rebuild`, this is to `lagen all
    relate`, `lagen all download`, `lagen all parse`. One `PlannedStep` per
    `util.step` the verb's own loop enters, so `build._dispatch` can open the
    same outer bar over it.

    A verb the plan does not know by name (a per-document stage, a source's
    own `ai-*` action) runs once per name that offers it. `status` plans
    nothing: it reads what is on disk and prints, in seconds, and writes no
    ledger segment a prediction could come from -- a bar over it would show
    twenty made-up ETAs. A run that plans fewer than two steps opens no bar at
    all -- `util.invocation_bar` decides that itself."""
    if verb == "status":
        return []
    history = runlog.duration_history(freshness.RUNS)
    if verb == "download":
        return _download_steps(sources, names, history)
    if verb in ("relate", "index", "dump"):
        steps = _artifact_verb_steps(sources, names, verb, history)
        if verb == "relate" and _relates_any(sources, names):
            steps.append(PlannedStep("", "relate cross-passes", False,
                                     _history_secs(history, "relate", "__corr__")))
        return steps
    return [PlannedStep(name, verb, False, _history_secs(history, verb, name))
            for name in names if runs_step(sources[name], verb)]


def cmd_all(sources, names, jobs, *, whole_corpus, download=False, aggregates):
    """Run the build pipeline for the named sources. The offline core (action
    `rebuild`) is parse -> relate -> index -> dump -> generate; action `all`
    prepends the network-bound download. Each step is independently
    incremental, so a re-run with nothing changed is cheap.

    parse runs over each source's already-downloaded basefiles (bringing only
    missing/stale parses up to date; with `download=False` it discovers nothing
    new, so it makes no network calls). relate/index/dump act on the named
    sources; generate rebuilds the whole corpus when the run targets `all`
    sources, else just the named sources' pages.

    A source hangs its own work off any of these verbs: a per-document stage
    whose `phase` names the verb (run right after it), and an `after[verb]`
    hook (run once per source). Both are fields on the registration; this
    function knows neither what they do nor which source has one.

    The whole run happens inside a `util.invocation_bar`, opened over
    `build_invocation_plan`'s predicted step sequence: a second, outer
    progress line naming the current source+step, steps remaining, and a
    whole-invocation ETA -- next to the existing per-document line each step
    already draws (which nests beneath it automatically; see `util.status`).
    Each step announces itself with `util.step`, from wherever its own loop
    lives: here for parse/versions/generate, inside `cmd_download_all`,
    `cmd_relate`, `cmd_index` and `cmd_dump` for the rest."""
    had_errors = False
    plan = build_invocation_plan(sources, names, whole_corpus=whole_corpus,
                                 download=download)
    plan_by = {(s.source, s.verb): s for s in plan}
    with util.invocation_bar({s.label: s.secs for s in plan},
                             desc="lagen all %s" % ("rebuild" if not download
                                                    else "all")):
        if download:
            had_errors = cmd_download_all(sources, names, jobs)
        for step in ("parse", "versions"):
            for name in names:
                source = sources[name]
                if step not in source.stages:
                    continue
                with util.step(plan_by[(name, step)].label):
                    had_errors |= _run_stage_full(source, step, jobs)
        cmd_relate(sources, names, jobs=jobs)
        run_after(sources, names, "relate")
        # a bulk item the cluster rejected is a *unit missing from search*, so it
        # belongs in the run's verdict like a failed parse -- one rebuild dropped
        # 1,497 eurlex and 241 förarbete documents from the index and still exited 0
        had_errors |= _run_index_step(sources, names, jobs)
        cmd_dump(sources, names, jobs)
        run_after(sources, names, "dump")
        # a stage that must run after the catalog and the dumps exist, not in the
        # parse loop above -- it reads what relate and dump have just written. The
        # stage says so itself (`phase="dump"`); a run that does not name its source
        # never pays for it (see the stats registration for the worked example).
        had_errors |= run_phase(sources, names, "dump", jobs)
        if whole_corpus:
            # opens its own steps: "generate", one "<source> generate" per
            # source with pages, "site generate"
            cmd_generate(sources, jobs=jobs, aggregates=aggregates)
        else:
            for name in names:
                with util.step(plan_by[(name, "generate")].label):
                    cmd_generate(sources, source=name, jobs=jobs,
                                 aggregates=aggregates)
        run_after(sources, names, "generate")
    return had_errors


def _run_index_step(sources, names, jobs):
    """The index step of `cmd_all`: `cmd_index` plus its after-hooks, and True
    when anything in it failed -- a rejected bulk item, or the step as a whole.

    A cluster that isn't up (or won't take the schema) surfaces as one exception
    from `cmd_index` before any source is synced, since every source shares the
    connection: the first failure already says the rest can't succeed either, so
    there is nothing to retry per source. But dump and generate read the catalog
    and the artifacts, not the index, so the run carries on and the missed step
    is recorded under `__cluster__` -- the exit code then names it, where an
    uncaught exception used to end the run with dump and generate never
    reached. Only the client's own exceptions are the cluster's fault
    (`OpenSearchException`: a connection refused, a transport error on the
    schema); a KeyError from an artifact projection or an sqlite error from
    the catalog is a bug and still ends the run (rule:narrow-what-you-catch)."""
    t0 = time.perf_counter()
    try:
        had_errors = cmd_index(sources, names, jobs)
    except OpenSearchException:  # step-level resilience point: an index step that can't reach the cluster must not abort dump and generate, which don't need it; printed + recorded as a failed segment + nonzero exit at end (rule:no-catch-log-continue)
        traceback.print_exc()
        freshness._emit_segment("index", "__cluster__", time.perf_counter() - t0,
                                status="errors", errors=1)
        print("index: step failed -- dump and generate continue without it")
        return True
    run_after(sources, names, "index")
    return had_errors


def stale_sources(sources, jobs=1):
    """Sources whose artifacts have changed since the catalog was last built
    (make's rule: a prerequisite newer than the target). A missing catalog
    makes every source stale; --force re-relates all. `jobs` processes share
    the stat pass (every artifact of every source)."""
    if protocol.RUN.force or not layout.CATALOG.exists():
        return [name for name, s in sources.items() if s.artifacts]
    cutoff = layout.CATALOG.stat().st_mtime_ns
    # artifacts are stored precompressed (.json.br); the listers yield logical
    # .json names, so stat the real backing file (stat_records goes through
    # compress.stat) -- a plain p.stat() would raise FileNotFoundError on every
    # compressed tree
    return [name for name, s in sources.items() if s.artifacts
            and any(mtime_ns > cutoff for _p, _size, mtime_ns
                    in freshness.stat_records(s.artifacts(), jobs=jobs))]


# a page's rendered HTML is a function of the render/query code plus the
# artifacts in its prerequisite set (computed per page from the catalog)
# generate renders the per-document pages (each source's renderer + the lib/page
# kit it walks the artifact with) AND, via the sanctioned in-process API
# inversion, the faceted browse pages -- so facets.py (the bucket rules) and
# api/app.py (the /browse projection) are part of generate's recipe: a facet-rule
# edit must re-stale the browse pages, not leave them "up to date -- skipped".
# page.py's margin builders (the rail's cross-document context) live in
# margins.py, and catalog's row/snippet building in catalog_rows.py: both are
# part of what a page's HTML is a function of, so both must be listed here.
GENERATE_CODE = (PKG / "lib" / "page.py", PKG / "lib" / "margins.py",
                 PKG / "lib" / "catalog.py", PKG / "lib" / "catalog_rows.py",
                 PKG / "lib" / "text.py", PKG / "lib" / "feeds.py",
                 PKG / "lib" / "markdown.py", PKG / "lib" / "layout.py",
                 # page.py builds its Site indexes (and wiki/render.py its
                 # ladders) through hierarki; a top-level lib module the
                 # */render.py glob does not reach
                 PKG / "lib" / "hierarki.py",
                 PKG / "lib" / "history.py", PKG / "lib" / "casenaming.py",
                 PKG / "lib" / "eu_structure.py", PKG / "lib" / "facets.py",
                 PKG / "lib" / "labels.py", PKG / "lib" / "tpl.py",
                 # generate also writes each page's inbound-citation file
                 # (render._write_inbound), so a change to what goes in one or
                 # how it is ordered has to re-stale the pages that carry it
                 PKG / "lib" / "inbound.py",
                 # generate stores the located SFS graphics as site files
                 # (render.write_graphics) and the pages link them by name --
                 # a name that carries this module's two crop-DPI constants, so
                 # raising one has to re-render every page that names a crop
                 PKG / "lib" / "facsimile.py",
                 PKG / "api" / "app.py", PKG / "stats" / "charts.py",
                 # every page renderer: each source's own (`Source.render`),
                 # lib's site-assembly one, plus the editorial and statistics
                 # ones. Globbed rather than listed -- a new source's renderer
                 # joins the recipe by existing, not by someone remembering to
                 # add it here. Forgetting one would not fail loudly; it would
                 # silently stop re-staling that source's pages.
                 *sorted(PKG.glob("*/render.py")),
                 # site/browse.py owns the faceted-browse markup and
                 # site/subdomains.py the definite-form subdomain projections.
                 # Neither is named render.py, so the */render.py glob above
                 # does not reach them; both must re-stale generate the way
                 # facets.py and api/app.py do. namedlaws.json/namedacts.json
                 # are deliberately not listed: one combined recipe hash covers
                 # every page, and a 200-row lookup edit must not force a full
                 # corpus re-render (write_sub_tree runs on every full generate
                 # anyway).
                 PKG / "site" / "browse.py",
                 PKG / "site" / "subdomains.py",
                 # the shipped static chrome (incl. the self-hosted fonts):
                 # a stylesheet/script/font edit must re-stale generate
                 # exactly like a renderer edit
                 *sorted(p for p in (PKG / "lib" / "assets").rglob("*")
                         if p.is_file()),
                 # the Jinja templates every page renders through: a template
                 # edit is a renderer edit (rule:artifact-is-truth for pages).
                 # api/templates is deliberately out -- those are the admin/ops
                 # screens, which no generated page renders through, and an edit
                 # to one must not cost a ~300k-page regenerate. PKG is absolute,
                 # so the package-relative first segment is what names the owner.
                 *sorted(p for p in PKG.glob("*/templates/**/*.html")
                         if p.relative_to(PKG).parts[0] != "api"))


def generate_fingerprint(sources, jobs=1):
    """The coarse gate for a full-corpus generate, joined from
    `generate_fingerprint_parts`. Unchanged (with the render code) ⟹ every
    page is fresh, so the ~460k-page freshness scan can be skipped wholesale."""
    return _join_fingerprint(*generate_fingerprint_parts(sources, jobs))


def _join_fingerprint(sig, sides, own, expired):
    return hashlib.sha256(
        (sig + "\x1f" + sides + "\x1f" + own + "\x1f" + expired).encode()).hexdigest()


def generate_fingerprint_parts(sources, jobs=1):
    """The three inputs of the coarse generate gate, separately: the
    whole-catalog content signature, the .corr/.ann LLM layers (lib.annstore)
    and .versions.json sidecars that relate doesn't fold into content_hash,
    and the set of currently-effective repeal dates. Kept apart so a run
    whose only moved part is the catalog signature can render just the
    documents it parsed and the pages that show them (`_run_dirty_pages`)."""
    con = catalog.connect(layout.CATALOG)
    sig = catalog.catalog_signature(con)
    # a statute's repeal is presented against *today* (page watermark, browse
    # listings), so the day an upphavandedatum passes the gate must reopen even
    # though no file changed -- fold the currently-expired uri set in
    # (rule:respect-source-temporality)
    expired = "\x1f".join(sorted(
        catalog.expired_uris(con, date.today().isoformat())))
    con.close()
    # the side files no catalog row records -- each source's `layers`: the
    # LLM layers in the curated store (lib.annstore, WIKI_ROOT/ann), the
    # versions-stage sidecars, the remiss answers and the site artifacts. A
    # layer that rides another document's rail enters that page's dependency
    # digest per page (page.site_cross_digests); here it reopens the coarse gate
    # the layers split in two: a curated .ann/.corr layer renders onto other
    # documents' pages (cross), a .versions.json sidecar only onto its own
    # statute's (own), so a changed sidecar names the one page to re-render
    cross = freshness.file_fingerprint(
        [p for p in _layers(sources) if not _own_layer(p)], label="generate", jobs=jobs)
    own = freshness.stat_records(_own_layers(sources), jobs=jobs)
    return sig, cross, freshness.fingerprint_of(own), hashlib.sha256(expired.encode()).hexdigest()


def _own_layer(path):
    return str(path).endswith(".versions.json")


def _own_layers(sources):
    return [p for p in _layers(sources) if _own_layer(p)]


# the stat records of the own-page sidecars the last full generate saw: what
# tells a later run which statutes' version panels moved
OWN_LAYER_RECORDS = config.DATA / ".build" / "generate-own-layers.records"


GENERATE_PARTS_KEY = freshness.manifest_key("generate", "__parts__", "__site__")


def _run_dirty_pages(sources, store, sides, expired):
    """The pages a full generate must render when only the catalog signature
    and the own-page sidecars moved since the last full generate: the
    documents this run parsed (`freshness.RUN_REBUILT`) and every document
    whose page shows one of them -- the citing and the cited, both ends of
    every link -- plus the statutes whose `.versions.json` sidecar changed
    (their version panel; the sidecar records are kept at
    `OWN_LAYER_RECORDS`), as the uris and artifact paths `generate_site`'s
    `only` takes. None when the run cannot prove that is the whole set, and
    the per-page scan over the corpus runs instead: a cross-document layer, a
    repeal date or the render code changed too; a published source's parse
    did not run in this run; an earlier run parsed documents no full generate
    has seen (`freshness.generate_caught_up`); or no full generate has
    recorded its parts and sidecar records yet.

    The neighbourhood is exactly what `catalog.page_dependency_digests_for`
    reads: a page's digest is its inbound rows and its outbound targets, so
    a document outside it cannot have a changed digest."""
    if store.get(GENERATE_PARTS_KEY) != {"sides": sides, "expired": expired}:
        return None
    moved = freshness.changed_stat_records(
        freshness.read_stat_records(OWN_LAYER_RECORDS),
        freshness.stat_records(_own_layers(sources)))
    if moved is None:
        return None
    published = [name for name, s in sources.items() if s.artifacts and "parse" in s.stages]
    if any((name, "parse") not in freshness.RUN_REBUILT for name in published):
        return None
    if freshness.code_changed(store, "generate", "__site__", GENERATE_CODE):
        return None
    if not freshness.generate_caught_up():
        return None
    con = catalog.connect(layout.CATALOG)
    root = catalog.data_root(con)
    rebuilt = {str(Path(sources[name].stages["parse"].output(bf)).relative_to(root))
               for name in published for bf in freshness.RUN_REBUILT[(name, "parse")]}
    # a sidecar's owner is the artifact beside it: <stem>.versions.json -> <stem>.json
    owners = {str(Path(p[:-len(".versions.json")] + ".json").relative_to(root))
              for group in moved for p in group}
    uris = {uri for (uri,) in util.select_in(
        con, "SELECT uri FROM documents WHERE path IN (%s)", sorted(rebuilt))}
    if not uris and not owners:  # the signature moved, but not through this run's parse
        con.close()
        return None
    around = set()
    for uri in uris:
        around.update(u for (u,) in con.execute(
            "SELECT from_uri FROM links WHERE to_root = ?", (uri,)))
        around.update(u for (u,) in con.execute(
            "SELECT to_root FROM links WHERE from_uri = ?", (uri,)))
    around -= uris
    around.update(uri for (uri,) in util.select_in(
        con, "SELECT uri FROM documents WHERE path IN (%s)", sorted(owners)))
    only = set()
    for uri, path in util.select_in(
            con, "SELECT uri, path FROM documents WHERE uri IN (%s)", sorted(uris | around)):
        only.add(uri)
        if path:
            only.add(str(root / path))
    con.close()
    print("generate: %d document(s) parsed this run, %d page(s) that show them "
          "and %d statute(s) with a changed version panel -- rendering those, "
          "not scanning the corpus" % (len(uris), len(around) - len(owners), len(owners)))
    return only


def write_source_pages(sources):
    """Let every source that publishes pages of its own -- not catalog rows --
    write them into the generated tree. Part of a full-corpus run, so a source
    whose artifact does not exist yet writes nothing rather than raising: a
    corpus that has never run the source's own producing action simply has no
    such page. Asking for those pages by name (`lagen stats generate`) takes the
    other path in `cmd_generate` and does raise."""
    for s in sources.values():
        if s.write_pages:
            s.write_pages(layout.GENERATED, whole_corpus=True)


def cmd_generate(sources, only=None, source=None, jobs=1, force=False, *,
                 aggregates):
    """Render every catalogued document to static HTML, with live outbound
    links and inbound annotations queried from the catalog, plus a frontpage.
    Auto-runs `relate` first for any source whose artifacts are newer than the
    catalog -- relate is generate's upstream dependency.

    Incremental like parse: a page is re-rendered only when its prerequisite
    artifacts (itself + the documents citing it + the documents it cites) or the
    render code changed. `--force` rebuilds all; `--ignore-code-changes` ignores
    the render-code version (rebuild only on data changes).

    `source` restricts the run to one source's pages (`lagen <source> generate`);
    `only`, a set of artifact path strings, restricts it to those documents
    (`lagen <source> generate <id>`). Either scoping leaves the corpus-wide
    aggregate pages as they are and uses the catalog as-is (no auto-relate).

    `--aggregates-only` rewrites just the corpus-wide pages (frontpage + browse
    indexes) from the current catalog, skipping the per-document render -- a
    seconds-long refresh after a frontpage/browse change, not a full rebuild.

    `--assets-only` copies only the static chrome (style.css + the scripts) --
    the minimal refresh after a CSS/JS change, which the HTML links by URL and so
    never has to be re-rendered for. Needs no catalog and no relate.

    `force=True` (the editor's post-commit rebuild) renders the scoped pages
    unconditionally: they are dirty by construction (the request just committed
    an edit onto them), so the freshness check is skipped rather than trusted.

    `aggregates(con, *, full)` writes the corpus-wide pages this module cannot:
    they are rendered through the REST API in-process, which lives a layer above
    `lib/`, so the caller supplies them. `full=False` is the `--aggregates-only`
    subset."""
    if protocol.RUN.dry_run:
        # before the auto-relate, the coarse gate and the catalog connection
        # each of the branches below opens
        if protocol.RUN.assets_only:
            print("generate: would copy the static assets (style.css + "
                  "scripts) -> %s" % layout.GENERATED)
        elif only is not None:
            print("generate: would render %d requested document(s) -> %s"
                  % (len(only), layout.GENERATED))
        elif source is not None:
            print("generate %s: would render the source's pages -> %s"
                  % (source, layout.GENERATED))
        elif protocol.RUN.aggregates_only:
            print("generate: would render the frontpage + browse indexes + "
                  "site pages -> %s" % layout.GENERATED)
        else:
            print("generate: would render every catalogued page, the frontpage "
                  "+ browse indexes, the subdomain projections and the site "
                  "pages -> %s" % layout.GENERATED)
        return
    # The run log gets one generate entry per source, as parse does. A full
    # run adds two: "__site__" for the corpus-wide checks and reads every page
    # needs (and the entry `freshness.generate_caught_up` looks for), and
    # "site" for the corpus-wide pages.
    t0 = time.perf_counter()
    if source is not None and sources[source].write_pages is not None:
        # `lagen site generate` / `lagen stats generate`: the source's pages are
        # not catalog rows (editorial chrome, one measurement artifact), so the
        # generic per-document/aggregate paths below have nothing of theirs to
        # render -- its own writer is the whole of it. `whole_corpus=False`
        # tells the writer this run asked for those pages by name, so a missing
        # artifact is an error rather than a page the corpus does not have yet.
        sources[source].write_pages(layout.GENERATED, whole_corpus=False)
        print("generate: rebuilt %s pages -> %s" % (source, layout.GENERATED))
        freshness._emit_segment("generate", source, time.perf_counter() - t0, status="ok")
        return
    if protocol.RUN.assets_only:
        render.write_assets(layout.GENERATED)
        print("generate: copied static assets (style.css + scripts) -> %s" % layout.GENERATED)
        freshness._emit_segment("generate", "__site__", time.perf_counter() - t0, status="ok")
        return
    # a source may own the frontpage (site's curated one), in which case the
    # generic corpus-stats index.html is suppressed
    write_index = not any(s.owns_frontpage() for s in sources.values()
                          if s.owns_frontpage)
    if protocol.RUN.aggregates_only:
        con = catalog.connect(layout.CATALOG)
        render.render_aggregates(con, layout.GENERATED, write_index=write_index)
        aggregates(con, full=False)
        con.close()
        write_source_pages(sources)
        print("generate: rebuilt frontpage + browse indexes + site pages -> %s" % layout.GENERATED)
        freshness._emit_segment("generate", "__site__", time.perf_counter() - t0, status="ok")
        return

    # a full generate auto-relates any stale source first (relate is its upstream
    # dependency); a scoped render skips that corpus-wide scan and uses the catalog
    # as-is -- run `lagen <source> relate` to refresh it
    scoped = only is not None or source is not None
    # `only` names documents: the editor's post-commit rebuild of one page or
    # a `lagen <source> generate <id>`. Those stay quiet per source.
    targeted = only is not None
    # a full run says where its time went; a scoped one (the editor's
    # post-commit rebuild of one page) stays quiet
    mark = (lambda phase: None) if scoped else util.phase_timer("generate")
    # A full run is several steps of the outer `lagen all` bar, as parse is:
    # "generate" (the corpus-wide checks and reads every page needs), one
    # "<source> generate" per source with pages, and "site generate" (the
    # corpus-wide pages). A scoped run is one step, which `cmd_all` opens
    # around the call.
    step = contextlib.nullcontext if scoped else util.step
    code_version = freshness.recipe_version(GENERATE_CODE)
    updates = {}
    own_hash = {}                # artifact path -> content hash, memoized per run

    def page_signature(art_path, dep_digest, content_hash):
        # only the page's OWN artifact enters the signature (it changes when the doc
        # is re-parsed); its neighbours enter via dep_digest as a set of
        # relationships, not their contents -- an immutable case re-appearing
        # unchanged must not invalidate every law it cites. The artifact's bytes are
        # NOT re-read here: relate already stored their sha256 as the catalog's
        # `content_hash`, so generate reuses it instead of re-hashing all ~6.3 GB in
        # the single-threaded planning loop (§2.1). Only the page's own LLM layers
        # (lib.annstore, mirrored under WIKI_ROOT/ann) are read from disk (they
        # aren't catalogued), so authoring or editing one re-renders just that
        # page: `.ann` (eurlex ai-annotate) and `.corr` (sfs
        # ai-correspond, the new statute's corresponding-cases margin). Content that
        # renders onto OTHER documents' pages (kommentar prose/.ann, remiss .ann,
        # the old-law side of `.corr`) enters via `dep_digest`, which generate_site
        # folds page.site_cross_digests into per host uri.
        p = str(art_path)
        if p not in own_hash:
            # a synthesized concept stub has no artifact on disk (empty path) and so
            # no sibling layers; an uncatalogued page (sfs historical consolidation)
            # has an artifact but no catalog content_hash, so its bytes are hashed
            # directly. .versions.json is the sfs versions-stage sidecar: an archived
            # consolidation appearing re-renders the statute's page (its version
            # panel lists the new lydelse).
            fp = Path(p) if p else None
            sides = ((annstore.for_artifact(fp), annstore.for_artifact(fp, ".corr"),
                      fp.with_suffix(".versions.json")) if fp else ())
            base = content_hash if content_hash is not None else (
                catalog.content_hash(compress.read_bytes(fp))
                if fp and compress.exists(fp) else "")
            # compress.exists answers from generate_site's directory cache
            own_hash[p] = hashlib.sha256(base.encode() + b"".join(
                s.read_bytes() if compress.exists(s) else b"" for s in sides)).hexdigest()
        return hashlib.sha256((own_hash[p] + dep_digest).encode()).hexdigest()

    def fresh(uri, out_path, art_path, dep_digest, content_hash):
        # `force` (the editor's dirty-by-construction pages) and --force both
        # bypass the signature check entirely
        if force or protocol.RUN.force or not compress.exists(out_path):  # page stored precompressed
            return False
        entry = manifest.get(freshness.manifest_key("generate", "page", uri))
        return bool(entry) \
            and entry["inputs"] == page_signature(art_path, dep_digest, content_hash) \
            and (protocol.RUN.ignore_code_changes or entry["version"] == code_version)

    def record(uri, art_path, dep_digest, content_hash):
        updates[freshness.manifest_key("generate", "page", uri)] = {
            "inputs": page_signature(art_path, dep_digest, content_hash),
            "version": code_version}

    def progress(name, done, total, current="", rendered=0):
        util.status(done, total, "%s generate  %d rendered  %s"
                    % (name, rendered, current), actual=rendered)

    # each source's own page renderer, by catalog source key: `render_source`
    # renders a document through the renderer its source registered. A source
    # with none publishes no page of its own and its rows are dropped.
    renderers = {name: s.render for name, s in sources.items() if s.render}

    with step("generate"):
        if not scoped:
            # stale_sources() stats every artifact of every source and
            # generate_fingerprint() below signs the whole catalog -- minutes on a
            # cold cache, and until now not a single line said so (`lagen all
            # generate` looked hung before it had printed anything at all)
            util.checking("generate")
        stale = [] if scoped else stale_sources(sources, jobs)
        if stale:
            print("catalog stale for %s -- relating first" % ", ".join(stale))
            cmd_relate(sources, stale, jobs=jobs)
        mark("staleness of the sources")

        # full-corpus generate: a coarse gate over the whole catalog + .corr/.ann
        # layers + render code. All unchanged since the last full generate ⟹ every
        # page is fresh, so skip the per-page scan entirely (the manifest, big, isn't
        # even loaded). A scoped render keeps the per-page path.
        site_wm = None
        up_to_date = False
        if not scoped:
            store = freshness.load_fingerprints()
            util.checking("generate")
            sig, sides, own, expired = generate_fingerprint_parts(sources, jobs)
            site_wm = _join_fingerprint(sig, sides, own, expired)
            up_to_date = freshness.up_to_date(store, "generate", "__site__",
                                              site_wm, GENERATE_CODE)
        if up_to_date:
            print("generate: up to date -- skipped (%s)" % layout.GENERATED)
            freshness._emit_segment("generate", "__site__", 0.0, ran=0, status="skipped")
        else:
            if not scoped:
                mark("site fingerprint")
                # every page to render reads the catalog: in order into the page
                # cache first, where the random reads that follow find it -- after
                # the gate, so a run with nothing to render reads nothing
                sqlcache.prewarm(layout.CATALOG)
                mark("catalog into the page cache")
                if not (force or protocol.RUN.force):
                    only = _run_dirty_pages(sources, store, sides, expired)
                    mark("dirty pages")
            manifest = freshness.load_manifest()
            mark("manifest")
            # the pages a source publishes beside its catalogued documents -- the
            # sfs and EU-act lydelser, the föreskrift /grund text -- ride along
            # whenever the run covers that source: the whole corpus, the source
            # itself, or specific documents of it (`only`, which the source
            # filters its own rows by)
            extra = []
            for name, s in sources.items():
                if s.extra_pages and (only is not None or source in (None, name)):
                    extra += s.extra_pages(only)
            plan = render.prepare_site(layout.CATALOG, layout.GENERATED, renderers,
                                       only=only, source=source, extra=extra,
                                       mark=mark)
            if not scoped:
                # the corpus-wide checks and reads: what every source's pages
                # below share
                freshness._emit_segment("generate", "__site__",
                                        time.perf_counter() - t0, status="ok")
    if up_to_date:
        # every page is fresh: each source still gets its step and its
        # "no changes" entry in the run log, as a parse that has nothing to do
        for name in sorted(renderers):
            with step("%s generate" % name):
                freshness._emit_segment("generate", name, 0.0, ran=0, status="skipped")
        with step("site generate"):
            freshness._emit_segment("generate", "site", 0.0, ran=0, status="skipped")
        return

    # one step per source, as parse: a full run visits every source with pages
    # (a source with no catalogued rows reports 0 pages); a scoped one only the
    # sources its rows belong to
    total = rendered = 0
    try:
        for name in sorted(renderers if not scoped else plan.rows):
            with step("%s generate" % name):
                t1 = time.perf_counter()
                pages, done = render.render_source(
                    plan, name, fresh=fresh, record=record,
                    progress=None if targeted else progress, jobs=jobs)
                total += pages
                rendered += done
                freshness._emit_segment("generate", name, time.perf_counter() - t1,
                                        total=pages, ran=done, status="ok")
                if not targeted:
                    sys.stderr.write("\n")
                    print("%s generate (%d pages): rendered %d, fresh %d"
                          % (name, pages, done, pages - done))
    except BaseException:
        plan.close()             # stop the workers; no corpus-wide pages
        raise

    with step("site generate"):
        t1 = time.perf_counter()
        render.finish_site(plan, write_index=write_index, verbose=not targeted,
                           mark=mark)
        if not scoped:                   # editorial pages ride a full-corpus run
            # the faceted browse tree and the subdomain projections: generated as a
            # client of the REST API, which lives a layer above lib/, so the caller
            # hands them in
            con = catalog.connect(layout.CATALOG)
            aggregates(con, full=True)
            con.close()
            mark("browse tree and subdomain projections")
            # ... and each source that publishes pages of its own rather than
            # catalog rows (the editorial chrome, /statistik), which the
            # per-source render above never reaches. Without this a rebuild
            # recomputed the corpus measurements and then published the previous
            # run's page -- fresh numbers on disk, stale numbers on screen.
            write_source_pages(sources)
            mark("source pages")
        if updates:
            manifest.update(updates)
        if not scoped:                   # record the site fingerprint for next time
            freshness.record_step(store, "generate", "__site__", site_wm, GENERATE_CODE)
            store[GENERATE_PARTS_KEY] = {"sides": sides, "expired": expired}
            OWN_LAYER_RECORDS.parent.mkdir(parents=True, exist_ok=True)
            freshness.write_stat_records(OWN_LAYER_RECORDS,
                                         freshness.stat_records(_own_layers(sources)))
            freshness.save_fingerprints(store)
            # the corpus-wide pages, under the source that owns the site's
            # own pages
            freshness._emit_segment("generate", "site", time.perf_counter() - t1,
                                    status="ok")
        mark("manifest and fingerprints written")
    if only is not None and not total:
        print("generate: no catalogued document matched %d requested id(s) -- "
              "parse/relate them first" % len(only))
        return
    print("generate: %d pages (%d rendered, %d fresh)%s -> %s"
          % (total, rendered, total - rendered,
             " [scoped; aggregates untouched]" if scoped else "", layout.GENERATED))
    if not scoped:
        print("serve with: lagen all serve   (then open http://localhost:8000/)")


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------

def status_scan(source, manifest, errors):
    """Structured per-stage status for one source: {total, fresh, stale, missing,
    empty, failed} per stage, `failed` a list of the basefiles with a live
    errors.json entry (so "failed" ≠ "never tried"). `empty` counts zero-byte
    outputs -- the SkipDocument marker (a deliberately empty document), the stat
    already paid by the exists-check. `errors` is the errors.json store keyed
    "<source>/<stage>/<basefile>". Lives here (not lib) with the `status` verb
    that prints it; the freshness rules it reads live in `lib/freshness`."""
    basefiles = source.list_basefiles()
    out = {}
    for name, stage in source.stages.items():
        fresh = stale = missing = empty = 0
        failed = []
        for bf in basefiles:
            if errors.get("%s/%s/%s" % (source.name, name, bf)):
                failed.append(bf)
            output = stage.output(bf)
            if not compress.exists(output):  # the output may be stored precompressed
                missing += 1
            elif compress.stat(output).st_size == 0:
                empty += 1
            elif freshness.is_fresh(manifest, source, stage, bf):
                fresh += 1
            else:
                stale += 1
        out[name] = {"total": len(basefiles), "fresh": fresh, "stale": stale,
                     "missing": missing, "empty": empty, "failed": failed}
    return out


def cmd_status(source):
    """Full, authoritative recompute of `source`'s per-stage health, printed and
    written to status.json as the exact snapshot cells (the CLI-only exact writer;
    the cheap per-segment writer in report() covers full-source pipeline runs)."""
    manifest = freshness.load_manifest()
    scan = status_scan(source, manifest, runlog.read_errors(freshness.ERRORS))
    total = next(iter(scan.values()))["total"] if scan else 0
    print("%s: %d basefiles" % (source.name, total))
    for name, st in scan.items():
        print("  %-10s %6d fresh  %6d stale  %6d missing  %6d failed  %6d empty"
              % (name, st["fresh"], st["stale"], st["missing"],
                 len(st["failed"]), st["empty"]))
        runlog.update_status_cell(freshness.STATUS, source.name, name, {
            "total": st["total"], "fresh": st["fresh"], "stale": st["stale"],
            "missing": st["missing"], "failed": len(st["failed"]),
            "empty": st["empty"], "run": freshness.RUN_ID})


def cmd_status_document(source, basefile):
    """`lagen status <source> <basefile>` -- the per-document troubleshooting view:
    each stage's freshness (fresh/stale/missing/empty, and whether its last run is
    recorded as failed) for this one basefile, plus, from the parsed artifact, its
    identity (uri, source_url) and the four reader-facing name forms (lib.labels)
    so a label surprise on the page can be diagnosed without opening the artifact."""
    manifest = freshness.load_manifest()
    errors = runlog.read_errors(freshness.ERRORS)
    print("%s %s" % (source.name, basefile))
    for name, stage in source.stages.items():
        output = stage.output(basefile)
        if not compress.exists(output):
            state = "missing"
        elif compress.stat(output).st_size == 0:
            state = "empty"
        elif freshness.is_fresh(manifest, source, stage, basefile):
            state = "fresh"
        else:
            state = "stale"
        failed = "  (last run FAILED)" \
            if errors.get("%s/%s/%s" % (source.name, name, basefile)) else ""
        print("  %-10s %-8s%s" % (name, state, failed))
    art_path = layout.artifact(source.name, basefile)
    if not compress.exists(art_path):
        print("  (no artifact on disk -- not parsed yet)")
        return
    art = compress.read_json(art_path)
    lb = labels.document_labels(source.name, art)
    print("  uri             %s" % art.get("uri"))
    print("  source_url      %s" % (art.get("source_url") or "-"))
    print("  short_id        %s" % lb.short_id)
    print("  short_title     %s" % (lb.short_title or "-"))
    print("  descriptive     %s" % lb.descriptive_label)
    print("  official_title  %s" % lb.official_title)


def cmd_ann_status():
    """`lagen ann status` -- inventory the curated LLM-layer store (lib.annstore):
    every `.ann`/`.corr`/`.graphics` layer with its status, model, authoring date
    and staleness. Stale = the recorded input hashes no longer match the
    artifacts on disk: a *generated* or *derived* layer can simply be re-run; a
    *verified* one has hand curation authored against drifted data and needs
    human re-review -- it is never regenerated mechanically (--force overrides)."""
    rows = 0
    counts = Counter()
    for p in annstore.entries():
        meta = annstore.read_meta(p)     # the store's status policy, one home
        drift = annstore.drifted(meta.get("inputs", {}))
        counts[meta["status"]] += 1
        if drift:
            counts["stale"] += 1
        rows += 1
        print("%-9s %-10s %s%s"
              % (meta["status"], meta.get("generated", "-"),
                 p.relative_to(annstore.ROOT),
                 "  STALE: %s" % ", ".join(drift) if drift else ""))
    print("ann status: %d layer(s) in %s -- %s, %d stale"
          % (rows, annstore.ROOT,
             ", ".join("%d %s" % (counts[st], st) for st in annstore.STATUSES),
             counts["stale"]))


def report(source, action, result, basefiles, full_source):
    """Print one action's outcome and fold it into the run instrumentation:
    emit the (action, source) segment, apply the per-doc outcomes to errors.json
    and -- only when the run covered the whole source (`full_source`, no explicit
    basefile args) -- write the cheap status.json cell. `basefiles` is what the
    run dispatched over (a fan-out stage's "<basefile>@<version>" keys), the
    set the error ledger is reconciled against. All emissions are no-ops
    without a run id (--dry-run, non-pipeline verbs)."""
    requested = len(basefiles)
    verb = "would run" if protocol.RUN.dry_run else "ran"
    # planned already contains every errored basefile (ensure() plans before it
    # runs), so subtract the *union* -- subtracting both sets double-counted
    # errored docs and undercounted "skipped (fresh)" (negative on error-heavy runs)
    skipped = requested - len({bf for _, bf in result.planned}
                              | {bf for _, bf, _, _ in result.errors})
    print("%s %s (%d basefiles): %s %d, skipped (fresh) %d, errors %d" % (
        source.name, action, requested, verb, len(result.planned),
        skipped, len(result.errors)))
    for stage, bf, msg, _tb in result.errors[:20]:
        print("  ERROR %s %s: %s" % (stage, bf, msg))
    secs = sum(s for _, _, s in result.timings)
    slowest = sorted(((bf, s) for _, bf, s in result.timings),
                     key=lambda x: x[1], reverse=True)
    freshness._emit_segment(action, source.name, secs, total=requested,
                  ran=len(result.done), errors=len(result.errors),
                  skipped_fresh=skipped, skipdoc=len(result.skips),
                  status="errors" if result.errors else "ok", slowest=slowest)
    # clear stale errors for docs (re)built this run AND for docs skipped as
    # fresh -- both mean the doc now has a valid artifact and is not failing
    freshness._apply_outcomes(source.name, result.errors, result.done + result.fresh)
    # a full-source run proves the current key set is complete, so error
    # entries for keys it no longer lists are orphans (a doc left the corpus,
    # or an enumerator bug once emitted it) -- drop them, since they are never
    # re-run and fresh-skip healing can't reach them. The keys the run
    # dispatched over, for this stage and the stages it depends on: a parse
    # run brings each key's download up to date first (`freshness.ensure`)
    # and records that failure under the download stage with the same key,
    # so the parse run is the one that proves it gone. Never the whole
    # source: a fan-out stage (sfs/eurlex versions) records its failures
    # under "<basefile>@<version>", which the source's own basefile list
    # never holds -- reconciling against that list dropped every versions
    # failure the moment it was written, and the ledger named no document
    # for the two 2026-09-05 failures.
    if full_source:
        stage = action
        while stage:
            freshness._reconcile_orphans(source.name, stage, basefiles)
            stage = source.stages[stage].depends if stage in source.stages else None
    if freshness.RUN_ID is not None:
        # scope the failing count to THIS source -- a `lagen dv parse` must not
        # report another source's errors (the store holds every source's)
        prefix = source.name + "/"
        failing = sum(1 for k in runlog.read_errors(freshness.ERRORS)
                      if k.startswith(prefix))
        print("%d docs failing in %s" % (failing, source.name))
    # cheap cell: a full-source run proves the source -- everything planned+done
    # is now fresh, nothing missing (§1c). A targeted run must NOT touch the cell.
    if full_source:
        freshness._update_status_cell(source.name, action, {
            "total": requested, "fresh": requested - len(result.errors),
            "stale": 0, "missing": 0, "failed": len(result.errors),
            "empty": len(result.skips), "run": freshness.RUN_ID})
