# API and MCP-only deployment

How to run a read-only Ferenda instance that serves only the REST API (`/api/v1/`) and MCP (`/mcp`) endpoints, without the static web UI, downloading, or parsing.

## 1. Storage requirements

Every read path in `ferenda/api/` needs only a subset of `site/data/`:

| Component | Size | Needed for | Can omit? |
|---|---:|---|---|
| `catalog.sqlite` | ~7.4 GB | All API and MCP endpoints (`resolve`, `document`, `citations`, `lookup`, metadata) | No |
| `artifact/` (`.json.br`) | ~7.6 GB | Document text, pinpoints, versions, diffs, `citations/extract` (`dom/casenumbers.json`) | No |
| `graph-edges.bin` | ~54 MB | `/api/v1/path` (shortest citation path) | Optional (returns 503 if absent) |
| OpenSearch index | ~23–28 GB | `/api/v1/search` and the MCP `search` tool | Only if you drop full-text search |
| `range-units.sqlite` + `range-filter.bin` | ~11 GB + 22 MB | `/api/v1/range` (private unit lookup) | Yes (unless you need `/range`) |

Do not copy `downloaded/`, `generated/` HTML, `dumps/`, `cache/`, `inbound/`, `.build/`, or `../lagen-wiki/`. Keep an empty `generated/` directory so `GET /healthz` passes.

**Hardware sizing** (including headroom for atomic catalog swaps and OpenSearch merges):
- **Disk:** ~60 GB SSD with OpenSearch (~30 GB without search; ~75 GB with `--with-range`).
- **RAM:** 2–4 GB without OpenSearch; 16–32 GB with OpenSearch (2–4 GB JVM heap plus OS page cache for the ~23 GB index).

## 2. Software prerequisites

Install on the target host:
- **Python 3.14+** and **`uv`** (plus `git`, `rsync`, and `ssh` if syncing over SSH).
- **OpenSearch 3.7.0** (only if serving `/api/v1/search` and MCP `search`). Easiest via Docker: `docker compose -f docker-compose.dev.yml up -d` (binds `127.0.0.1:9200` only — never expose port 9200 publicly).
- **Reverse proxy (nginx or Caddy)** in front of `127.0.0.1:8000` for TLS, routing only `/api/v1/`, `/mcp`, `/healthz`, `/docs`, and `/openapi.json`. If you expose `POST /api/v1/citations/extract`, disable request/response buffering and keep request bodies out of proxy logs.

You do **not** need Java/POI, poppler, tesseract, ocrmypdf, antiword, WeasyPrint, Camoufox, or `../lagen-wiki`. Leave `editor_secret` unset so `/internal-api/v1/*` and `/ops` stay disabled (403).

## 3. Setup and start

1. Clone and install dependencies:
   ```sh
   git clone <ferenda-repo> && cd ferenda
   uv sync
   ```
2. Optional `config.yml` at the repo root (only if paths or URLs differ from defaults):
   ```yaml
   data_root: /srv/ferenda/data
   opensearch_url: http://127.0.0.1:9200
   public_base_url: https://lagen.nu   # base URL for links returned by MCP/API
   ```
3. Start OpenSearch (if using search) and run the initial sync:
   ```sh
   docker compose -f docker-compose.dev.yml up -d
   ./tools/operations/sync-api.sh
   ```
4. Serve the API and MCP endpoints (run under `systemd` for automatic restarts):
   ```sh
   .venv/bin/lagen all serve --host 127.0.0.1 --port 8000
   ```
   Verify with `curl http://127.0.0.1:8000/healthz`.

## 4. Daily updates from `lagen.nu`

[`tools/operations/sync-api.sh`](../../tools/operations/sync-api.sh) pulls only the required state and updates the running server with zero downtime:

- Syncs `artifact/` incrementally (`rsync -a --delete`).
- Checks that `lagen.nu` does not hold `.build/writer.lock`, pulls `catalog.sqlite` and `graph-edges.bin` to sibling `*.new` files, and renames them atomically into place.
- Runs incremental `lagen all index` so OpenSearch re-indexes only the documents that changed that day.

```sh
./tools/operations/sync-api.sh --dry-run                             # preview
./tools/operations/sync-api.sh                                       # SSH sync + incremental index
./tools/operations/sync-api.sh --no-index                            # without OpenSearch
./tools/operations/sync-api.sh --with-range                          # include /api/v1/range (~11 GB)
./tools/operations/sync-api.sh --daemon rsync://<user>@lagen.nu/artifact/  # no-SSH mode
```

Override paths via `DATA_ROOT`, `CATALOG_ROOT`, `REMOTE`, `REMOTE_DATA`, `REMOTE_CATALOG`, or `LAGEN_BIN`. Schedule it via cron after `lagen.nu`'s midnight nightly finishes (for example `0 6 * * *`).
