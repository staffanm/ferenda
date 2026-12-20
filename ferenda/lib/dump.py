"""NDJSON bulk dumps: the machine-readable corpus export.

A dump is just the source's artifacts concatenated, one compact JSON object per
line, gzipped. No transformation: a line is byte-for-byte the parsed artifact on
disk. The citation graph already lives inline in every artifact (the `text`
runs' link dicts), so each line is self-contained -- a consumer reloads the
whole corpus with `zcat sfs.ndjson.gz`, no catalog or context needed.

Empty artifacts (SkipDocument placeholders) are skipped.
"""

import functools
import gzip
import os
import re
import shutil
import tempfile
from pathlib import Path

from .. import config
from . import compress, freshness, util

RECORDS_DIR = config.DATA / ".build"

# artifacts one read job takes: at 13-44 ms an artifact on the production NFS
# mount a job is a few seconds, and the progress line moves (relate's HASH_CHUNK)
READ_CHUNK = 200

# the decompressed bytes a read job holds at once, whatever the artifact's size
BLOCK = 1 << 20

# json_canonical puts every key, and every value that is not a key's, on its own
# line after an indent, and a raw newline never occurs inside a JSON string. So
# a newline is always layout: removing it with its indent, and the space of a
# line-leading key's ": ", gives the compact one-line form byte for byte, with
# no parse
_KEY_LINE = re.compile(rb'\n *("(?:[^"\\\n]|\\.)*"): ')
_INDENT = re.compile(rb"\n *")


def _compact(text):
    return _INDENT.sub(b"", _KEY_LINE.sub(rb"\1:", text))


def _write_line(path, out):
    """Write the artifact at logical `path` to `out` as one compact NDJSON
    line. Returns False, writing nothing, for an empty one (a SkipDocument
    placeholder). Holds one block and the line it ends in, never the artifact:
    forarbete's 100 MB budget bills held whole, sixteen workers and a queue of
    results deep, took the nightly past the container's 32 GiB on 2026-12-19
    and 2026-12-20."""
    tail, wrote = b"\n", False
    for block in compress.iter_blocks(path, BLOCK):
        # a block ends mid-line; the unfinished line waits for the next, so a
        # key line is never cut between its newline and its ": "
        text = tail + block
        cut = text.rfind(b"\n")
        if cut < 0:
            tail = text
            continue
        tail = text[cut:]
        if line := _compact(text[:cut]):
            out.write(line)
            wrote = True
    if line := _compact(tail).strip():
        out.write(line)
        wrote = True
    if wrote:
        out.write(b"\n")
    return wrote


def _member_job(workdir, chunk):
    """One read job: the artifacts in `chunk` as one gzip member, written to a
    file in `workdir`. Returns its path and the number of lines in it. The
    read is the NFS round trip that made the serial writer 22 ms per document
    (forarbete: 2151 s for 97,274 on 2026-09-07); the pool overlaps the reads
    and the compression, the caller keeps the order. Only a path crosses back
    to the caller, never the text."""
    fd, part = tempfile.mkstemp(dir=workdir, suffix=".gz")
    with os.fdopen(fd, "wb") as raw, \
            gzip.GzipFile(filename="", fileobj=raw, mode="wb",
                          compresslevel=6, mtime=0) as fh:
        lines = sum(_write_line(Path(path), fh) for path in chunk)
    return part, lines


def _write_members(artifact_paths, out, jobs, progress):
    """Write `artifact_paths` to the open binary file `out` as gzip members,
    in order. Returns the number of lines written."""
    total, seen, written = len(artifact_paths), 0, 0
    with tempfile.TemporaryDirectory(prefix="dump-") as workdir:
        for part, lines in util.pooled(functools.partial(_member_job, workdir),
                                       [str(p) for p in artifact_paths], jobs,
                                       chunk=READ_CHUNK):
            with open(part, "rb") as fh:
                shutil.copyfileobj(fh, out)
            os.unlink(part)
            written += lines
            seen = min(seen + READ_CHUNK, total)
            if progress:
                progress(seen, total)
    return written


def dump_source(artifact_paths, out_path, progress=None, jobs=1):
    """Write every artifact in `artifact_paths` as one NDJSON line to the
    gzipped `out_path`. Returns the number of documents written. Each artifact
    is rewritten compactly (one line, no spaces) so the output is valid NDJSON
    whatever the on-disk indent. The artifact reads and the compression run
    across `jobs` processes, one gzip member per read job, which every gzip
    reader decompresses as one stream; the members land in the callers' order.

    Written atomically: the multi-GB stream goes to a same-directory temp file
    and is `os.replace`d into place only once complete, so an interrupted dump
    never leaves a truncated `.gz` where a consumer would read it as the corpus
    export (cf. util.write_atomic, which the in-memory writers use)."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    try:
        with open(tmp, "wb") as out:
            written = _write_members(artifact_paths, out, jobs, progress)
        os.replace(tmp, out_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return written


def append_to_dump(artifact_paths, out_path, progress=None, jobs=1):
    """Add the documents in `artifact_paths` to the existing dump at `out_path`
    as more gzip members -- every gzip reader decompresses concatenated
    members as one stream, so the file stays plain NDJSON to its consumers.
    Only for documents the dump does not hold yet (`cmd_dump` decides, from
    the recorded stat records): a document that changed in place would
    otherwise appear twice, so those rewrite the file. Returns the number of
    lines added.

    Atomic like `dump_source`: the members are appended to a same-directory
    copy that replaces the original once complete. The copy is what appending
    costs (a 1 GB file: tens of seconds) against the full rewrite it spares
    (97,000 artifact reads)."""
    out_path = Path(out_path)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    try:
        shutil.copyfile(out_path, tmp)
        with open(tmp, "ab") as out:
            written = _write_members(artifact_paths, out, jobs, progress)
        os.replace(tmp, out_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return written


def records_path(out_path):
    """The stat records of the artifacts a dump holds, under ``DATA/.build/``:
    one ``path\tsize\tmtime_ns`` line per artifact, gzipped. Kept in `.build/`
    rather than beside the file in `dumps/` so the public `/dumps/` autoindex
    serves only dumps, never internal build state or host paths. What tells the
    next run which changed artifacts are new (appendable) and which replaced or
    vanished (a rewrite)."""
    out_path = Path(out_path)
    return RECORDS_DIR / (out_path.name + ".records")


def migrate_records(out_path):
    """Relocate a pre-2026-10-21 `.records` file sitting beside `out_path` in
    `dumps/` into `RECORDS_DIR` (rule:relocate-dont-regenerate) so the public
    directory is cleaned even when the dump itself is up to date and skipped."""
    out_path = Path(out_path)
    target = records_path(out_path)
    legacy = out_path.with_name(out_path.name + ".records")
    if legacy != target and legacy.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            os.replace(legacy, target)
        else:
            legacy.unlink()


def write_records(out_path, records):
    migrate_records(out_path)
    freshness.write_stat_records(records_path(out_path), records)


def read_records(out_path):
    """The recorded stat records, or None when the dump has none (a dump
    written before records were kept, or none at all)."""
    migrate_records(out_path)
    return freshness.read_stat_records(records_path(out_path))


def appendable(previous, current):
    """The artifacts to append when `current` (this run's stat records) differs
    from `previous` (the dump's) only by additions: their paths, in `current`'s
    order. None when a recorded artifact changed or vanished, or when there is
    no record -- the dump must then be rewritten."""
    diff = freshness.changed_stat_records(previous, current)
    if diff is None:
        return None
    new, changed, gone = diff
    return None if changed or gone else new
