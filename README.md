# factory-kit

Shared local software factory control plane, stack-aware repo initializer, agent guardrails, deterministic verification pipeline, and multi-project dashboard (SQLite by default, PostgreSQL-ready).

## Inspiration

This project is inspired by **[Build a Better Software Factory with Claude Code](https://www.youtube.com/watch?v=RiaTyJ2POVo)** by **ZazenCodes** — bringing an orchestrated, multi-stage coding-agent pipeline (spec → build → deterministic verification → review → risk gate → PR) into a reusable, multi-project local toolkit that works across repositories, stacks, and agent runtimes.

## Features

- **Multi-project control plane & live dashboard:** Tracks jobs across all registered repositories in one Kanban board and job detail drawer (FastAPI + SQLAlchemy/Alembic + React/Vite + live SSE via `watchfiles`).
- **Stack-aware `init` & forge sync:** Auto-detects repository stack (`dotnet`, `python-ts`, `generic`), git forge (`github`, `azure`, `manual`), and base branch, keeping `factory/` and `.worktrees/` isolated in `.git/info/exclude`.
- **Shared agent templates & PreToolUse guardrails:** Installs `/factory` skills, specialized subagents (`spec-writer`, `builder`, `principal`, `security`, `uiux`, `e2e`), and deterministic PreToolUse guardrails for **Claude Code** (`~/.claude`) and **Antigravity** (`~/.gemini/config/plugins/factory-kit`).
- **Deterministic workflow & verification gates:** Spec gate, round-based review planning, deterministic risk gate, known-failure matching, singleton app lock, and manual acceptance-check tracking (`verify-check`, `fail-check`, `verify-all`).
- **Cross-repo Global Verify Queue:** Serializes heavy test/build runs across repositories using `fcntl.flock` slots (`max_concurrent = 1` by default; bypassable per run with `--no-queue`) to avoid CPU/RAM saturation.
- **Persistent job artifacts & Ticket Tracker Sync (ClickUp, monday.com):** Persists text/log artifacts (`spec.md`, `build.md`, reviews, verify logs) in SQLite/PostgreSQL with disk-first / DB-fallback serving, and syncs ADRs + per-slice specs to ClickUp or monday.com with zero LLM token usage (supports `auto` and `manual` sync modes).
- **Always-on background daemon (macOS `launchd`):** Run the dashboard continuously at `http://127.0.0.1:8787` with `factory-kit daemon install` and open it anytime via `factory-kit open`.
- **Optional Herdr integration (`hc` + `herdr-app`) & native Companion Mod:**
  - Automatically detects `herdr-core` (`hc`) + `herdr-app` (with legacy `herdr` fallback) to bind jobs to live agent terminals, stream output, send audited quick keys/prompts, focus panes, and deliver stage notifications.
  - Bundles a native GPUI **Herdr.app Companion Mod** (open as an overlay, tab, or split pane right inside Herdr) while keeping `factory-kit` **100% standalone** if you do not use Herdr (`[herdr] enabled = false`).

## Prerequisites

- Python `>= 3.12` and [`uv`](https://docs.astral.sh/uv/)
- Node.js & `npm` (for building the React dashboard in `web/`)
- `git` (and optionally `gh` or `az` CLI for PR sync)
- Optional: [`Herdr`](https://herdr.dev) (`herdr-core` `hc` + `herdr-app`) for live terminal agent bridge and the native Companion Mod

## Quick Start

### 1. Build & install globally

```bash
git clone https://github.com/quynhlv/factory-kit.git
cd factory-kit

# Build the React dashboard
npm --prefix web ci
npm --prefix web run build

# Install the CLI globally in editable mode
uv tool install -e . --python 3.12
```

### 2. Install global agent templates & guardrails

```bash
# Claude Code (~/.claude/)
factory-kit install

# Antigravity plugin (~/.gemini/config/plugins/factory-kit/)
factory-kit install --target antigravity

# Both Claude Code and Antigravity
factory-kit install --target all
```

### 3. Register or initialize repositories

```bash
# Initialize factory/ files in a repo (auto-detects stack, forge, base branch)
cd /path/to/your-repo
factory-kit init

# Or register an existing factory repo without modifying it
factory-kit register /path/to/existing-repo --slug my-repo --name "My Repo"
```

### 4. Start the dashboard

Run directly in the foreground:

```bash
factory-kit serve
```

Or install as an always-on macOS `launchd` background service (`http://127.0.0.1:8787`):

```bash
factory-kit daemon install
factory-kit daemon status
factory-kit open
```

Check your overall environment, registered repos, daemon, Herdr status, and verify queue at any time:

```bash
factory-kit doctor
```

## Optional: Herdr Integration & Companion Mod

`factory-kit` works completely standalone without Herdr. If you use `Herdr.app` (`herdr-core` `hc` + `herdr-app`), you can additionally install the native GPUI Companion Mod:

```bash
# Install and run `herdr-app check`
factory-kit herdr install-mod

# Check install status or live Herdr connection
factory-kit herdr mod-status
factory-kit herdr status

# Remove the mod cleanly
factory-kit herdr uninstall-mod
```

Once installed, open the Companion Mod directly inside `Herdr.app` via the Command Palette (`Cmd+Shift+P` → search **`Factory Kit`**) or from the shell:

```bash
herdr-app do mod.open --name factory-kit                      # Overlay (Esc to close)
herdr-app do tab.new --name "Factory Kit" --mod factory-kit   # Dedicated tab
herdr-app do pane.split --direction right --mod factory-kit   # Split pane beside terminal
```

> Legacy `herdr` CLI users can also generate a sidebar snippet via `factory-kit herdr snippet`.

## Configuration (`~/.factory-kit/config.toml`)

```toml
database_url = "sqlite:////Users/<you>/.factory-kit/factory.db"

[server]
host = "127.0.0.1"
port = 8787

[herdr]
enabled = true          # Set to false for strict standalone mode (hides Herdr UI & skips CLI calls)
binary = "auto"         # Auto-detects `hc` (herdr-core), falls back to legacy `herdr`
notify_stages = ["needs-human", "pr-open", "failed"]
notify_verify_fail = true

[verify]
max_concurrent = 1      # Cross-repo Global Verify Queue slot limit
queue_poll_ms = 1000

[[projects]]
slug = "my-repo"
name = "My Repo"
root_path = "/path/to/my-repo"
stack = "python-ts"
forge = "github"
base_branch = "origin/dev"
```

## CLI Overview

| Command | Purpose |
| --- | --- |
| `factory-kit init` / `register` | Initialize `factory/` in a repo or register an existing repo |
| `factory-kit install --target <claude\|antigravity\|all>` | Install shared agents, `/factory` skill, and PreToolUse guard hook |
| `factory-kit serve` | Run the FastAPI dashboard and live SSE server in the foreground |
| `factory-kit daemon <install\|status\|restart\|logs\|uninstall>` | Manage the always-on macOS `launchd` background service |
| `factory-kit open` | Open the dashboard in your default browser |
| `factory-kit version [--remotes] [--json]` | Show version, commit SHA, install mode, and compare against remote `hc` machines |
| `factory-kit doctor` | Inspect toolchains, DB, projects, daemon, Herdr bridge/mod, and verify queue |
| `factory-kit stats` / `list-checks` | View cross-project job metrics and open manual checks |
| `factory-kit verify <job_id> --worktree <path> [--full\|--affected] [--local\|--machine <id>]` | Run stack-aware verification (`full` or diff-`affected`, local or remote `hc` machine) |
| `factory-kit verify-suite [--local\|--machine <id>] [--ref <ref>] [--components <list>]` | Explicitly run the full test suite on `HEAD`, a git ref, or a worktree (writes `factory/suite-runs/`) |
| `factory-kit herdr <status\|install-mod\|mod-status\|uninstall-mod\|snippet>` | Manage Herdr bridge diagnostics and the native Herdr.app Companion Mod |
| `factory-kit tracker <status\|mode\|discover\|inspect\|pull\|sync\|link\|link-adr>` | Pull tickets (`from-ticket`), toggle `auto`/`manual`, and sync ADRs & specs (ClickUp, Monday) |
| `factory-kit search "<query>" [--project <slug>]` | Full-text search across all persisted job artifacts via SQLite FTS5 (also `Cmd+K` in Dashboard) |

## Scoped Verification (`affected` vs `full`) & `verify-suite`

Large repositories can keep per-task verification fast by opting into `"scope": "affected"` in `factory/config.json`, while running full regression suites explicitly on demand (locally or on a remote `hc` machine):

- **`python-ts`**: runs full `ruff check` / `ruff format --check` and `npm run lint` / `type-check`, then selects affected `pytest` files via static Python AST reverse-import graph + word-boundary stem/migration matching and runs `npx vitest related --run --passWithNoTests` for `frontend`.
- **`dotnet`**: always runs `dotnet build <solution> --no-restore`, then filters `dotnet test --no-build --filter` to C# test classes referencing changed types, fixtures, or stems.
- **`node-ts`** *(Vitest monorepos)*: runs only workspaces whose `watch_globs` match the diff, using fast static 2-hop ESM/TS reverse-import graph + stem matching (`npx vitest run <targets>`), while preserving workspace `env` and `pre_checks`.
- **Repo-local verifier (`factory/cli.py`)**: forwards `--full`, `--affected`, and `--standalone-out` seamlessly.

Enable opt-in per-task affected mode in `factory/config.json`:

```json
"verify": {
  "kind": "python-ts",
  "scope": "affected",
  "components": ["backend", "frontend"],
  "pytest_workers": "3",
  "vitest_workers": "50%"
}
```

Usage:

```bash
# Per-task verify (uses verify.scope from factory/config.json; offloads to remote.verify_machine if set)
factory-kit verify <job-id> --worktree .worktrees/<job-id>

# Override scope for a single job
factory-kit verify <job-id> --worktree .worktrees/<job-id> --full
factory-kit verify <job-id> --worktree .worktrees/<job-id> --affected --local

# Standalone full regression suite (writes factory/suite-runs/<timestamp>-<sha>/ and latest.md)
factory-kit verify-suite                                    # full suite on HEAD (remote if configured, else local)
factory-kit verify-suite --local                            # force local full suite
factory-kit verify-suite --machine <id>                     # run full suite on a remote hc machine
factory-kit verify-suite --ref origin/dev --no-baseline     # verify base branch health
factory-kit verify-suite --components backend               # run full suite for one component only
```

## Ticket Tracker Sync (ClickUp & Monday.com)

Projects can sync ADRs and per-job specs into **ClickUp** or **monday.com** (adapter-based so Linear/Jira can be added later):

- **Multi-slice idea with ADR (`m > 1`)**: creates 1 parent Task/Item for the ADR (with a live slice progress table) and 1 Subtask/Subitem per slice with `spec.md` and manual checks.
- **Single-slice idea with ADR (`1/1`)**: collapses into 1 combined Task/Item containing both the ADR and `spec.md` (`collapse_single_slice: true` by default).
- **Standalone job**: creates 1 top-level Task/Item with `spec.md`.
- **Safe in-place updates**: ClickUp updates a managed section inside `markdown_description`; monday.com creates and updates a dedicated HTML Item Update in-place (`edit_update`), leaving PM-authored updates untouched.
- **Zero LLM tokens & flexible trigger modes**: Runs purely as deterministic Python HTTP/GraphQL calls (`httpx`) with SHA-256 content-hash deduplication. Set `"sync_mode": "auto"` to sync automatically on configured `sync_on` transitions (non-blocking, never breaks builds/PRs), or `"sync_mode": "manual"` to sync only via CLI or Dashboard/Herdr Mod buttons.

Add a `"tracker"` section to the repo's `factory/config.json` (never put API tokens in `factory/config.json`):

**ClickUp example:**
```json
"tracker": {
  "provider": "clickup",
  "enabled": true,
  "workspace_id": "<optional-workspace-id>",
  "list_id": "<your-clickup-list-id>",
  "token_env": "CLICKUP_API_TOKEN",
  "token_file": "backend/.env",
  "sync_mode": "auto",
  "sync_on": ["spec-review", "pr-open", "merged"],
  "collapse_single_slice": true,
  "tags": ["factory-kit"],
  "stage_map": {
    "spec": "backlog",
    "spec-review": "ready",
    "build": "in progress",
    "pr-open": "review",
    "merged": "in qa"
  }
}
```

**monday.com example:**
```json
"tracker": {
  "provider": "monday",
  "enabled": true,
  "board_id": "<your-monday-board-id>",
  "group_id": "topics",
  "status_column_id": "status",
  "token_env": "MONDAY_API_TOKEN",
  "sync_mode": "auto",
  "sync_on": ["spec-review", "pr-open", "merged"],
  "collapse_single_slice": true,
  "stage_map": {
    "spec": "Backlog",
    "spec-review": "Ready",
    "build": "Working on it",
    "pr-open": "In Review",
    "merged": "Done"
  }
}
```

Set `CLICKUP_API_TOKEN` / `MONDAY_API_TOKEN` in your shell environment, point `token_file` to a local `.env`, or store tokens in `~/.factory-kit/credentials.toml` (`chmod 600`):

```toml
[tracker.clickup]
token = "pk_..."

[tracker.monday]
token = "eyJ..."
```

Then discover boards/lists, inspect valid statuses, preview with `--dry-run`, pull an existing ticket, or sync:

```bash
factory-kit tracker discover --project <slug>
factory-kit tracker inspect --project <slug>
factory-kit tracker mode manual --project <slug>           # or: auto
factory-kit tracker pull "https://app.clickup.com/t/<id>"  # or Monday pulse URL -> init-job + auto-link
factory-kit tracker sync --project <slug> --active-only --dry-run
factory-kit tracker sync --project <slug> --job <job-id>
```

## LLM Token Usage & Cost Tracking

`factory-kit` tracks per-job and cross-project LLM token usage and API-equivalent USD cost across **Claude Code**, **Codex CLI**, **Pi (`hd-agent`)**, and **Antigravity CLI (`agy`)** with zero extra LLM calls:

- **Automatic capture**:
  - **Claude Code**: `factory-kit install --target claude` registers `Stop` and `SubagentStop` hooks (`factory-kit usage-hook --runtime claude`) to record main-session and subagent (`spec_writer`, `builder`, `principal`, `security`, `uiux`, `e2e`) turns into `factory/jobs/<job-id>/usage.json`.
  - **Herdr dispatch & workflow milestones**: local `claude` / `codex` / `pi` dispatches and stage transitions (`spec-review`, `review`, `pr-open`, `merged`, `close-round`) scan local transcripts idempotently (deduplicated by message/turn ID and cumulative token deltas).
- **Exact token breakdown**: separates `input`, `cache_write`, `cache_read`, and `output` tokens per model and role/round, and computes API-equivalent USD cost.
- **Dashboard & CLI**: shown in each job's **Usage** tab (with a **Scan Transcripts** button), compact board badges, **Analytics** (by model & by project), and `factory-kit usage` / `factory-kit stats`:

```bash
# Backfill / scan local Claude Code, Codex, and Pi transcripts for all registered jobs
factory-kit usage --sync

# Inspect one job's breakdown by model and role/round
factory-kit usage <job-id> --project <slug> [--sync] [--json]
```

Optional custom model pricing (USD per 1M tokens) can be configured in `~/.factory-kit/config.toml`:

```toml
[pricing."my-custom-model"]
input = 2.0
cache_write = 2.5
cache_read = 0.2
output = 10.0
```

## Development & Testing

```bash
# Run Python test suite & linter
uv run pytest
uv run ruff check src tests

# Rebuild web frontend
npm --prefix web run build
```

## Architecture

- [System Architecture Overview](docs/ARCHITECTURE.md)
- [Always-On Daemon, Herdr Bridge, Global Verify Queue, and Companion Mod](docs/architecture-daemon-herdr-bridge.md)
- [Multi-Runtime Role Routing & Remote Execution via Herdr (`hc`)](docs/architecture-multi-runtime-remote.md)
- [Agent Guide & Tracker Adapter Conventions](AGENTS.md)
