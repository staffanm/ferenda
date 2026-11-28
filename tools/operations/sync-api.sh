#!/usr/bin/env bash
# Sync minimal corpus state from lagen.nu to an API/MCP-only Ferenda instance.
#
# Pulls only what the API + MCP server needs (no downloaded/, no generated/ HTML,
# no dumps/, no cache/, no lagen-wiki/):
#   1. artifact/            (~7.6 GB, incremental rsync)
#   2. catalog.sqlite       (~7.4 GB, atomic swap -> zero downtime)
#      + graph-edges.bin    (~54 MB, for /api/v1/path)
#      + range-units.sqlite + range-filter.bin (~11 GB, optional --with-range)
#   3. OpenSearch index     (incremental `lagen all index`, optional --no-index)
#
# Also ensures an empty generated/ directory exists so GET /healthz passes.
#
# Two transport modes:
#   - SSH (default): pulls artifact/ and catalog.sqlite + graph-edges.bin from
#     $REMOTE, then runs incremental `lagen all index`.
#   - Rsync daemon (--daemon rsync://<user>@lagen.nu/artifact/): no SSH needed;
#     pulls artifact/ over TCP 873, then runs local `lagen all relate` and
#     `lagen all index`.
#
# Usage:
#   ./tools/operations/sync-api.sh                          # SSH sync + incremental index
#   ./tools/operations/sync-api.sh -n / --dry-run           # preview without writing
#   ./tools/operations/sync-api.sh --with-range             # also sync range-units.sqlite + filter
#   ./tools/operations/sync-api.sh --no-index               # skip OpenSearch indexing
#   ./tools/operations/sync-api.sh --daemon rsync://u@lagen.nu/artifact/   # no-SSH mode
#
# Environment overrides:
#   REMOTE          SSH host (default: staffan@lagen.nu)
#   REMOTE_DATA     remote data_root (default: /mnt/forstor/ferenda)
#   REMOTE_CATALOG  remote catalog_root (default: /mnt/data/ferenda)
#   DATA_ROOT       local data_root (default: <repo>/site/data)
#   CATALOG_ROOT    local catalog_root (default: $DATA_ROOT)
#   LAGEN_BIN       path to `lagen` CLI (default: <repo>/.venv/bin/lagen)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
REMOTE="${REMOTE:-staffan@lagen.nu}"
REMOTE_DATA="${REMOTE_DATA:-/mnt/forstor/ferenda}"
REMOTE_CATALOG="${REMOTE_CATALOG:-/mnt/data/ferenda}"
DATA_ROOT="${DATA_ROOT:-$REPO/site/data}"
CATALOG_ROOT="${CATALOG_ROOT:-$DATA_ROOT}"
LAGEN_BIN="${LAGEN_BIN:-$REPO/.venv/bin/lagen}"

DRY_RUN=""
WITH_RANGE=""
NO_INDEX=""
DAEMON_URL=""

usage() {
  sed -n '2,34p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    -n|--dry-run)    DRY_RUN=1 ;;
    --with-range)    WITH_RANGE=1 ;;
    --no-index)      NO_INDEX=1 ;;
    --daemon)        shift; DAEMON_URL="${1:?--daemon requires rsync://... URL}" ;;
    -h|--help)       usage; exit 0 ;;
    *) echo "sync-api: unknown argument: $1 (run --help)" >&2; exit 2 ;;
  esac
  shift
done

RSYNC_OPTS=(
  -a --partial --partial-dir=.rsync-partial --info=progress2 -h
  -z --skip-compress=br/gz/pdf/zip/bin/sqlite
)
[ -n "$DRY_RUN" ] && RSYNC_OPTS+=(--dry-run)

mkdir -p "$DATA_ROOT/artifact" "$DATA_ROOT/generated" "$CATALOG_ROOT"

# 1. Sync artifact/ (incremental, mirror deletions)
echo "=== [1/3] Syncing artifact/ ==="
if [ -n "$DAEMON_URL" ]; then
  rsync "${RSYNC_OPTS[@]}" --delete \
    "${DAEMON_URL%/}/" "$DATA_ROOT/artifact/"
else
  rsync "${RSYNC_OPTS[@]}" --delete \
    "$REMOTE:$REMOTE_DATA/artifact/" "$DATA_ROOT/artifact/"
fi

# 2. Sync or rebuild catalog.sqlite (+ graph-edges.bin, optional range-units)
echo "=== [2/3] Updating catalog ==="
if [ -n "$DAEMON_URL" ]; then
  if [ -n "$DRY_RUN" ]; then
    echo "(dry-run) would run: $LAGEN_BIN all relate"
  else
    "$LAGEN_BIN" all relate
  fi
else
  # Refuse to copy a live catalog while a writer holds the corpus lease.
  if [ -z "$DRY_RUN" ]; then
    if ssh "$REMOTE" "test -e '$REMOTE_DATA/.build/writer.lock'"; then
      echo "sync-api: $REMOTE holds $REMOTE_DATA/.build/writer.lock — retry after the nightly finishes" >&2
      exit 1
    fi
  fi

  # Copy to sibling .new file, then atomically rename into place (zero downtime).
  rsync "${RSYNC_OPTS[@]}" \
    "$REMOTE:$REMOTE_CATALOG/catalog.sqlite" "$CATALOG_ROOT/catalog.sqlite.new"
  if [ -z "$DRY_RUN" ]; then
    mv -f "$CATALOG_ROOT/catalog.sqlite.new" "$CATALOG_ROOT/catalog.sqlite"
    rm -f "$CATALOG_ROOT/catalog.sqlite-wal" "$CATALOG_ROOT/catalog.sqlite-shm"
  fi

  # Path-graph sidecar for /api/v1/path (small, atomic swap)
  rsync "${RSYNC_OPTS[@]}" --ignore-missing-args \
    "$REMOTE:$REMOTE_CATALOG/graph-edges.bin" "$CATALOG_ROOT/graph-edges.bin.new" || true
  if [ -z "$DRY_RUN" ] && [ -f "$CATALOG_ROOT/graph-edges.bin.new" ]; then
    mv -f "$CATALOG_ROOT/graph-edges.bin.new" "$CATALOG_ROOT/graph-edges.bin"
  fi

  if [ -n "$WITH_RANGE" ]; then
    rsync "${RSYNC_OPTS[@]}" --ignore-missing-args \
      "$REMOTE:$REMOTE_CATALOG/range-units.sqlite" "$CATALOG_ROOT/range-units.sqlite.new" || true
    rsync "${RSYNC_OPTS[@]}" --ignore-missing-args \
      "$REMOTE:$REMOTE_CATALOG/range-filter.bin" "$CATALOG_ROOT/range-filter.bin.new" || true
    if [ -z "$DRY_RUN" ]; then
      [ -f "$CATALOG_ROOT/range-units.sqlite.new" ] && \
        mv -f "$CATALOG_ROOT/range-units.sqlite.new" "$CATALOG_ROOT/range-units.sqlite"
      [ -f "$CATALOG_ROOT/range-filter.bin.new" ] && \
        mv -f "$CATALOG_ROOT/range-filter.bin.new" "$CATALOG_ROOT/range-filter.bin"
    fi
  fi
fi

# 3. Incremental OpenSearch index update
if [ -n "$NO_INDEX" ]; then
  echo "=== [3/3] Skipping OpenSearch index (--no-index) ==="
elif [ -n "$DRY_RUN" ]; then
  echo "=== [3/3] (dry-run) would run: $LAGEN_BIN all index ==="
else
  echo "=== [3/3] Updating OpenSearch index (incremental) ==="
  "$LAGEN_BIN" all index
fi

echo "=== sync-api: done ==="
