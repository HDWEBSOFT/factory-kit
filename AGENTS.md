# Agent Instructions — factory-kit

This file guides coding agents working on `factory-kit` itself. For the end-to-end system map, lifecycle gates, data flow, and trust boundaries, read [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Repository Layout

- `src/factory_kit/cli/`: CLI entrypoint (`factory-kit ...`) split by domain (`parser.py`, `setup_cmds.py`, `verify_cmds.py`, `workflow_cmds.py`, `tracker_cmds.py`, `dispatch_cmds.py`, `usage_cmds.py`).
- `src/factory_kit/config/`: Global `~/.factory-kit/config.toml` (`global_cfg.py`), stack presets (`presets.py`), per-repo detection & `factory/config.json` loaders (`repo.py`), and secret token resolution (`secrets.py`).
- `src/factory_kit/affected/`: Stack-aware affected test discovery (`common.py`, `python.py`, `js.py`, `dotnet.py`).
- `src/factory_kit/remote/`: Remote machine resolution (`machines.py`), incremental Git bundle sync (`git_sync.py`), and remote verify offloading (`verify.py`).
- `src/factory_kit/db/`: SQLAlchemy 2 models (`models.py`), WAL SQLite / PostgreSQL session helpers (`session.py`), and Alembic migrations (`alembic/versions/`).
- `src/factory_kit/ingest.py`: File-locked `RepoBoardStore` (`board.json`, `events.jsonl`) and incremental DB ingestor (jobs, reviews, checks, artifacts, tracker links, token usage).
- `src/factory_kit/workflow/`: Deterministic job lifecycle transitions (`lifecycle.py`), manual checks (`checks.py`), spec/review/risk gates (`gates.py`), and singleton app lock (`locks.py`).
- `src/factory_kit/dispatch/`: Multi-runtime role routing (`routing.py`), brief rendering (`brief.py`), worker dispatch runner (`runner.py`), and dispatch slot locks (`slots.py`).
- `src/factory_kit/token_usage/`: Token usage models, pricing, Claude/Codex/Pi parsers, storage, and query aggregation.
- `src/factory_kit/server/`: FastAPI REST + SSE backend (`http://127.0.0.1:8787`) serving the built React SPA (`web/dist`), split into `app.py`, `schemas.py`, `security.py`, `serializers.py`, `watchers.py`, `routes_projects.py`, `routes_jobs.py`, `routes_agents.py`.
- `src/factory_kit/adapters/`:
  - `forge.py`: GitHub (`gh`) / Azure DevOps (`az`) PR sync.
  - `verify/`: Stack-aware verification runners (`runner.py`, `python_ts.py`, `node_ts.py`, `dotnet.py`, `generic.py`, `common.py`).
  - `herdr/`: Optional `herdr-core` (`hc`) + `herdr-app` bridge (`core.py`, `notify.py`, `agents.py`, `terminals.py`, `remote.py`).
  - `tracker/`: External ticket tracker sync adapters (`base.py`, `registry.py`, `clickup.py`, `monday.py`).
- `src/factory_kit/tracker_sync/`: Provider-neutral ADR/Spec sync engine (`engine.py`, `rendering.py`, `linking.py`, `status.py`).
- `src/factory_kit/templates/`: Installed Claude/Antigravity skills, subagents, ADR templates, and the native GPUI Herdr Companion Mod (`herdr_mod/main.js`).
- `web/`: React + TypeScript + Vite dashboard frontend.

## Ticket Tracker Sync Adapters

All tracker sync logic is deterministic Python (`httpx`) and must never invoke LLMs or mutate repo code.

### Contract (`src/factory_kit/adapters/tracker/base.py`)

Every provider adapter subclasses `TrackerAdapter` and implements:
- `inspect_target() -> TrackerListInfo`: Read-only check returning target list/board name and valid status labels.
- `get_task(external_id: str) -> TrackerTask | None`: Read remote task/item (`None` on 404).
- `create_task(payload: TrackerTaskPayload) -> TrackerTask`: Create top-level task/item or subtask/subitem when `payload.parent_id` is set.
- `update_task(external_id: str, payload: TrackerTaskPayload) -> TrackerTask`: Update existing task/item idempotently.
- Optional `discover_lists(workspace_id: str | None = None) -> dict[str, Any]`: Read-only discovery of boards/lists and statuses for `factory-kit tracker discover`.

Adapter capability flags on `TrackerAdapter`:
- `supports_html_comments` (`bool`, default `True`): Set `False` for trackers that escape/display HTML comments visibly (e.g., ClickUp, Monday).
- `uses_managed_updates` (`bool`, default `False`): Set `True` for trackers without a long Markdown description field where synced content lives in a dedicated managed comment/update edited in-place (e.g., monday.com `edit_update`).

### Invariants When Adding or Modifying a Sync Adapter

1. **Preserve user/PM content:** Never overwrite PM-authored descriptions, titles on manually linked tasks, or unrelated comments/updates. Use `merge_managed_block()` for description-based trackers or a dedicated managed update/comment for update-based trackers.
2. **Idempotency & zero-write no-ops:** `tracker_sync/` computes a SHA-256 content hash (`last_synced_sha`) and persists links in both `tracker_links` (DB) and repo-local `factory/board.json` + `factory/tracker-links.json` so DB rebuilds never create duplicate remote tickets.
3. **Topology rules:**
   - Multi-slice idea with ADR (`m > 1`): 1 parent task/item for the ADR + 1 subtask/subitem per slice.
   - Single-slice idea with ADR (`1/1`): 1 combined top-level task/item containing both ADR and `spec.md` when `collapse_single_slice` is `true` (default).
   - Standalone job (no ADR): 1 top-level task/item with `spec.md`.
4. **Non-blocking auto-sync:** `maybe_auto_sync_job()` runs only when `tracker.enabled == true`, `tracker.sync_mode == "auto"`, and the new stage is in `tracker.sync_on`. It must catch all exceptions so tracker outages never block `transition` or PR sync.
5. **Secrets hygiene:** Never store API tokens in `factory/config.json`, never log tokens, and never return tokens from any CLI or FastAPI endpoint. Resolve tokens exclusively through `resolve_tracker_token()` (env var → optional repo `token_file` → `~/.factory-kit/credentials.toml`).
6. **Registration checklist for a new provider (e.g., Linear, Jira):**
   - Add `<provider>.py` under `src/factory_kit/adapters/tracker/`.
   - Export it in `src/factory_kit/adapters/tracker/__init__.py` and register it in `SUPPORTED_TRACKER_PROVIDERS` + `build_tracker_adapter()` in `registry.py`.
   - Add its default env var to `default_env_map` in `src/factory_kit/config/secrets.py`.
   - Add provider badge label in `web/src/components/BoardView.tsx` and `src/factory_kit/templates/herdr_mod/main.js`.
   - Add offline `httpx.MockTransport` tests in `tests/test_tracker_<provider>.py` (never make live network calls in pytest).

## Verification & Local Deployment

```bash
# Python tests & lint
.venv/bin/pytest
.venv/bin/ruff check src tests

# Frontend typecheck & production bundle
npm --prefix web run build

# After changing dependencies in pyproject.toml
uv tool install --reinstall -e .

# Reload local background daemon & Herdr Companion Mod
factory-kit daemon restart
factory-kit herdr install-mod
```

- Any new SQLAlchemy table or column must include both an Alembic migration under `alembic/versions/` and an additive check in `src/factory_kit/db/session.py` (`_ensure_additive_columns`) if adding columns to an existing table.
- All mutating local FastAPI endpoints (`/api/jobs/.../agent/*`, `/api/.../tracker/sync|link`) must enforce `_enforce_local_mutation(request, active_csrf_token)`.
