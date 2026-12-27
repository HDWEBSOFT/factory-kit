# Factory Kit — System Architecture Overview

`factory-kit` is a shared local software-factory control plane that standardizes how AI coding agents (Claude Code, Antigravity, Codex CLI, Pi/`hd-agent`) deliver features across heterogeneous repositories (`python-ts`, `dotnet`, `node-ts`, `generic`) and forges (GitHub, Azure DevOps, manual).

This document is the top-level architectural map. Detailed subsystem designs live in:

- [Always-On Daemon, Herdr Bridge, Global Verify Queue, and Companion Mod](architecture-daemon-herdr-bridge.md)
- [Multi-Runtime Role Routing & Remote Execution via Herdr (`hc`)](architecture-multi-runtime-remote.md)
- [Agent Guide & Tracker Adapter Conventions](../AGENTS.md)

---

## 1. Core Design Principles

1. **Deterministic control plane, LLM-driven workers:** Lifecycle state transitions, spec gates, review planning, affected-test discovery, verification, risk gating, tracker sync, and token accounting are deterministic Python (`factory-kit` CLI). LLMs only perform creative/judgment tasks (`spec_writer`, `builder`, `principal`, `security`, `uiux`, `e2e`).
2. **Repository as system of record:** Every project's authoritative job state lives locally inside its own `factory/` directory (`board.json`, `events.jsonl`, `jobs/<job-id>/*`, `backlog.md`, `ideas/*.adr.md`, `config.json`). The central database (`~/.factory-kit/factory.db` or PostgreSQL) is a rebuildable, cross-project query mirror populated by `ingest.py`.
3. **Isolation and PR-only delivery:** Every job runs on branch `factory/<job-id>` inside a dedicated git worktree (`.worktrees/<job-id>`). Neither orchestrators nor workers ever merge into or push `dev`/`main`; every job ends as a pull request (Draft PR when open manual checks remain).
4. **Opt-in integrations with graceful degradation:** Herdr (`hc`/`herdr-app`), remote worker machines, external trackers (ClickUp, Monday), and the background dashboard daemon are all optional. Standalone CLI usage works with zero external services.
5. **Fail-closed secrets hygiene:** API tokens never appear in `factory/config.json`, `board.json`, git bundles, HTTP API responses, or logs.

---

## 2. High-Level System Architecture

```mermaid
flowchart TB
    subgraph Orchestrators["AI Orchestrators (/factory or /factory-kit:factory)"]
        CC["Claude Code<br/>(~/.claude/skills/factory + hooks)"]
        AGY["Antigravity App & CLI<br/>(~/.gemini/config/plugins/factory-kit)"]
    end

    subgraph ControlPlane["Deterministic Control Plane (factory-kit CLI)"]
        CLI["cli/ (setup, workflow, verify, routing, tracker, usage)"]
        WF["workflow/ (lifecycle, gates, checks, locks)"]
        VER["adapters/verify/ + affected/ + verify_queue.py"]
        DISP["dispatch/ (plan-route, brief, runner, slots)"]
        REM["remote/ (machines, git_sync, verify)"]
        USAGE["token_usage/ (claude, codex, pi, agy, pricing)"]
        SYNC["tracker_sync/ + adapters/tracker/ + adapters/forge.py"]
        GUARD["guard.py (PreToolUse hook)"]
    end

    subgraph Repo["Per-Project Repo (Authoritative State)"]
        BOARD["factory/board.json + events.jsonl + tracker-links.json"]
        JOBS["factory/jobs/&lt;job-id&gt;/<br/>(spec.md, build.md, verify.md, round-N/, usage.json)"]
        WT[".worktrees/&lt;job-id&gt;/ (branch factory/&lt;job-id&gt;)"]
    end

    subgraph Dashboard["Control Plane Server & UI (127.0.0.1:8787)"]
        INGEST["ingest.py (file-locked store + incremental DB sync)"]
        DB["db/ (SQLite WAL / PostgreSQL + Alembic)"]
        API["server/ (FastAPI REST + SSE + watchfiles)"]
        WEB["web/ (React + TypeScript + Vite SPA)"]
    end

    subgraph External["Optional External Runtimes & Services"]
        HERDR["Herdr (hc / herdr-app + Companion Mod)<br/>Local &amp; Remote Workers (claude, codex, pi, agy)"]
        FORGE["Git Forges (GitHub gh / Azure DevOps az)"]
        TRACKER["Ticket Trackers (ClickUp / Monday)"]
    end

    Orchestrators -- "PreToolUse check" --> GUARD
    Orchestrators --> CLI
    CLI --> WF
    CLI --> VER
    CLI --> DISP
    CLI --> USAGE
    CLI --> SYNC
    WF --> BOARD
    WF --> JOBS
    VER --> WT
    VER --> REM
    DISP --> HERDR
    DISP --> REM
    REM -- "incremental git bundles via hc" --> HERDR
    BOARD -- "watchfiles / ingest" --> INGEST
    JOBS --> INGEST
    INGEST --> DB
    DB <--> API
    API <--> WEB
    API -- "CSRF-guarded agent controls" --> HERDR
    SYNC <--> FORGE
    SYNC <--> TRACKER
```

---

## 3. Job Lifecycle & Deterministic Gates

Valid job stages are defined in `VALID_STAGES` (`src/factory_kit/workflow/lifecycle.py`):

```mermaid
stateDiagram-v2
    [*] --> spec: init-job / tracker pull
    spec --> spec_review: check-spec-gate (Q items or standalone)
    spec --> build: check-spec-gate (auto_ready or --ready)
    spec_review --> spec: /factory revise
    spec_review --> build: /factory ready
    build --> review: plan-review + parallel verify & reviewers
    review --> build: FAIL or CHANGES (round <= 2)
    review --> needs_human: FAIL or CHANGES (round >= 3)
    review --> approve: risk-gate APPROVE (or human approve)
    review --> needs_human: risk-gate ESCALATE
    needs_human --> build: /factory rework
    needs_human --> approve: /factory approve
    approve --> pr_open: PR created (--pr url)
    pr_open --> merged: sync detects merged PR
    pr_open --> build: /factory rework
    spec --> failed
    build --> failed
    review --> failed
    needs_human --> failed

    state "spec-review" as spec_review
    state "needs-human" as needs_human
    state "pr-open" as pr_open
```

### Key Anti-Bypass Gates (`src/factory_kit/workflow/gates.py`)

| Gate Command | Purpose |
| :--- | :--- |
| `check-spec-gate` | Inspects `spec.md` for ACs and `Assumptions / questions`. Auto-approves ADR/brief-backed slices with zero open `Q` items; otherwise requires human review. |
| `plan-review` | Computes changed files against `policy.base_branch` and selects required reviewers (`principal` always; `security`, `uiux`, `e2e` conditionally from repo policy globs and Playwright evidence readiness). Records `current_round_head_sha` and writes `round-N/skipped.md`. |
| `close-round` | Binds reviewer verdicts (`PASS` / `CHANGES` / `SKIP`) and `verify.md` to the exact `head_sha` so stale reviews cannot approve newer commits. |
| `risk-gate` | Deterministic merge-readiness decision (`APPROVE` vs `ESCALATE`) based on diff size, `escalate_globs` (auth, billing, migrations, CI, infra), `NEEDS_HUMAN` flags in reviews, and verification status. Writes `decision.md`. |
| `lock` (`workflow/locks.py`) | Singleton `fcntl.flock` app lock (`factory/app.lock`) preventing port/database collisions when running live Playwright evidence capture. |

---

## 4. Repository & Package Layout

Every major domain in `src/factory_kit/` is organized as a focused package with a backward-compatible `__init__.py` facade:

| Package / Module | Responsibility |
| :--- | :--- |
| `src/factory_kit/cli/` | Argument parser (`parser.py`) and domain handlers (`setup_cmds.py`, `workflow_cmds.py`, `verify_cmds.py`, `routing_cmds.py`, `tracker_cmds.py`, `usage_cmds.py`, `common.py`). |
| `src/factory_kit/config/` | Global `~/.factory-kit/config.toml` (`global_cfg.py`), stack presets (`presets.py`), repo detection & `factory/config.json` loaders (`repo.py`), and secret token resolution (`secrets.py`). |
| `src/factory_kit/workflow/` | State transitions (`lifecycle.py`), deterministic gates (`gates.py`), manual AC checks (`checks.py`), and Playwright app locks (`locks.py`). |
| `src/factory_kit/affected/` | Fast static affected-test discovery for Python AST/stem (`python.py`), Vitest & JS/TS (`js.py`), .NET/C# (`dotnet.py`), and shared token/glob utilities (`common.py`). |
| `src/factory_kit/adapters/verify/` | Stack-aware verification runners (`runner.py`, `python_ts.py`, `node_ts.py`, `dotnet.py`, `generic.py`, `parsers.py`) with baseline/known-failure filtering and `--standalone-out` support. |
| `src/factory_kit/adapters/herdr/` | Herdr CLI bridge powered by `herdr-core` (`hc` + `herdr-app`) (`core.py`, `notify.py`, `agents.py`, `terminals.py`, `remote.py`). |
| `src/factory_kit/adapters/tracker/` | Deterministic ticket tracker adapters (`base.py`, `registry.py`, `clickup.py`, `monday.py`). |
| `src/factory_kit/adapters/forge.py` | GitHub (`gh`) and Azure DevOps (`az`) PR status synchronization. |
| `src/factory_kit/dispatch/` | Multi-runtime routing preflight (`routing.py`), brief rendering (`brief.py`), worker execution loop including one-shot `agy -p` (`runner.py`), and per-machine worker slot locking (`slots.py`). |
| `src/factory_kit/remote/` | Remote machine config & health (`machines.py`), incremental git bundle push/pull & warm worktrees (`git_sync.py`), and remote verify orchestration (`verify.py`). |
| `src/factory_kit/token_usage/` | Schema v2 token/cost accounting (`models.py`, `pricing.py`, `store.py`, `queries.py`, `hooks.py`, `remote_collect.py`) with parsers for `claude.py`, `codex.py`, `pi.py`, and `agy.py` (Antigravity App/CLI/IDE transcripts + `agy -p` JSON). |
| `src/factory_kit/tracker_sync/` | Provider-neutral ADR/spec push (`engine.py`), Markdown rendering (`render.py`), persistent link tracking (`links.py`), and ticket-to-job intake (`pull.py`). |
| `src/factory_kit/ingest.py` | File-locked `RepoBoardStore` (`board.json`, `events.jsonl`) and incremental DB ingestor. |
| `src/factory_kit/db/` | SQLAlchemy 2 ORM (`models.py`), WAL SQLite / PostgreSQL engine + additive column checks (`session.py`), and Alembic migrations (`alembic/versions/`). |
| `src/factory_kit/server/` | FastAPI app (`app.py`), routes (`routes_projects.py`, `routes_jobs.py`, `routes_agents.py`), SSE/watchfiles context (`watchers.py`), serializers (`serializers.py`), schemas (`schemas.py`), and local CSRF guards (`security.py`). |
| `src/factory_kit/guard.py` | Cross-runtime `PreToolUse` safety guardrail for Claude Code and Antigravity. |
| `src/factory_kit/verify_queue.py` | Kernel `fcntl.flock` verify slot queue scoped per machine (`local` or `machine-<id>`). |
| `src/factory_kit/cleanup.py`, `backlog.py`, `search.py`, `daemon.py`, `herdr_mod.py`, `version.py` | Safe local/remote worktree cleanup, backlog/ADR parser, full-text artifact search, macOS `launchd` daemon manager, Herdr GPUI Companion Mod installer, and local/remote version checker. |
| `src/factory_kit/templates/` | Installed Claude Code & Antigravity skills, subagents, ADR templates, `project.md` templates, and `herdr_mod/` assets. |
| `web/` | React + TypeScript + Vite dashboard SPA (`BoardView`, `BacklogView`, `ChecksView`, `AnalyticsView`, `JobDrawer`, `SearchModal`). |

---

## 5. Data Model & Synchronization Flow

### Per-Repo Files vs. Database Mirror

- **Authoritative per-repo state:**
  - `factory/config.json`: non-secret stack, policy, verify, routing, remote, and tracker config.
  - `factory/board.json`: current job records (stage, round, reviews, checks, verify summary, runtime binding, tracker link). Mutated exclusively via `RepoBoardStore` with advisory file locks and atomic rename.
  - `factory/events.jsonl`: append-only audit log of transitions, verify runs, risk-gate decisions, dispatches, and agent bridge actions.
  - `factory/jobs/<job-id>/`: `feature.md`, `spec.md`, `build.md`, `verify.md`, `verify.log`, `decision.md`, `route.json`, `usage.json`, `round-N/review-*.md`, `dispatches/*`.
- **Database mirror (`src/factory_kit/db/models.py`):**
  - Tables: `projects`, `jobs`, `job_reviews`, `job_checks`, `job_artifacts`, `tracker_links`, `job_token_usage`, `events`.
  - Updated automatically by `watchfiles` in `server/watchers.py` (400ms debounce), on-demand via CLI `sync_repo_to_db()`, or via `POST /api/projects/{slug}/ingest`.
  - `server/app.py` broadcasts `board.updated` and `runtime.updated` over `GET /api/events/stream` (SSE) so the dashboard updates live without polling.

---

## 6. Verification, Affected Discovery & Multi-Runtime Execution

### Fast Per-Task vs. Full Regression Verification
- **Per-task (`factory-kit verify`):** Honors `verify.scope` (`affected` or `full`, overridable via `--affected` / `--full`). In `affected` mode, `src/factory_kit/affected/` maps changed files against `policy.base_branch` to targeted pytest files, Vitest inputs/static JS/TS reverse imports, or `dotnet test --filter` classes, while falling back to full scope on core config/dependency changes or when git diff fails (fail-closed, never a false pass).
- **Explicit full regression (`factory-kit verify-suite`):** Runs the complete test suite on any git ref (`--ref`), locally (`--local`) or remotely (`--machine <id>`), outside a job.
- **Baseline & Known Failures:** Compares failures against `factory/known-failures.txt` (and optional base-branch baseline) to distinguish true regressions from pre-existing failures.
- **Concurrency control:** `verify_queue.py` caps concurrent verify runs per machine using kernel `fcntl.flock` slots (`[verify].max_concurrent` locally, `[machines.<id>].verify_max_concurrent` remotely).

### Multi-Runtime Routing & Remote Offloading
- Roles (`spec_writer`, `builder`, `principal`, `security`, `uiux`, `e2e`) default to `inline` (native subagents) and can be selectively routed per profile or per job (`--profile`, `--route`) to external CLIs defined under `[runtimes.*]` in `~/.factory-kit/config.toml`:
  - **Interactive `hc` runtimes (`claude`, `codex`, `pi`/`hd-agent`):** Spawned via `hc run --bg`, waited until ready, prompted via `hc send`, monitored via `hc wait` + sentinel file + deliverable validation, and auto-closed on completion.
  - **One-shot print mode (`agy`):** Spawned via `hc run --bg` with `agy --mode auto --add-dir <job_dir> --add-dir <root> -p "<prompt>" --print-timeout <N>s --output-format json` so execution does not depend on `hc` detecting `agy`'s TUI state, and structured JSON output captures token usage directly.
- **Remote machines (`[machines.*]`):** See [architecture-multi-runtime-remote.md](architecture-multi-runtime-remote.md) for incremental Git bundle delta sync (`refs/fk-sync/*`), chunked binary transfer under `hc`'s 8 MB RPC cap, warm remote worktrees, and builder commit pull-back.

---

## 7. Token Usage & Cost Attribution (`src/factory_kit/token_usage/`)

- **Schema v2 strict ownership:** Each job's `usage.json` stores deduplicated `UsageRecord` rows keyed by `(runtime, session, agent, round, role, model)` with separate `input_tokens`, `cache_write_tokens`, `cache_read_tokens`, `output_tokens`, and `reasoning_tokens`.
- **Sources:**
  - **Claude Code:** `Stop` / `SubagentStop` hooks (`factory-kit usage-hook --runtime claude`) plus transcript scanning in `claude.py` (reads sibling `agent-<id>.meta.json` `agentType` with strict worktree/subagent ownership).
  - **Codex & Pi (`hd-agent`):** Local session transcript parsers (`codex.py`, `pi.py`) plus remote `factory-kit usage-scan` collection (`remote_collect.py`) for remote `hc` workers.
  - **Antigravity (App, CLI `agy`, IDE):** `Stop` hook (`factory-kit usage-hook --runtime antigravity`), brain transcript scanning (`agy.py`, linking parent `invoke_subagent` `TypeName` to subagent conversations), and one-shot `agy -p --output-format json` capture (`record_agy_dispatch_usage()` in `store.py`).
- **Pricing precedence (`pricing.py`):** Explicit `[pricing."<model>"]` overrides in `~/.factory-kit/config.toml` → runtime-reported USD cost → built-in USD/1M table → `unpriced` (`0.0`).

---

## 8. Security & Trust Boundaries

1. **`PreToolUse` Guardrail (`src/factory_kit/guard.py`):**
   - Enforced on both Claude Code (`~/.claude/settings.json`) and Antigravity (`~/.gemini/config/plugins/factory-kit/hooks.json`, requiring Antigravity CLI `>= 1.6.0`).
   - Blocks direct edits to `factory/board.json` and `factory/app.lock`, blocks reading/writing/inspecting `factory/sessions/`, blocks `git push` targeting `dev`/`main` inside factory-managed repos, and restricts read-only subagents to writing inside `factory/jobs/<job-id>/`.
2. **Local-Only Dashboard Mutations (`src/factory_kit/server/security.py`):**
   - Server binds to `127.0.0.1` by default.
   - All mutating agent/tracker/usage endpoints require local `Host`, same-origin `Origin`, and a per-boot `X-Factory-Token` CSRF header verified with `hmac.compare_digest`.
   - Agent bridge `send-keys` restricts keypresses to `SAFE_KEY_ALLOWLIST` and requires explicit pane binding before sending prompts or keys.
3. **Secrets & Credentials (`src/factory_kit/config/secrets.py`):**
   - Tracker tokens resolve in order: environment variable → optional repo `token_file` → `~/.factory-kit/credentials.toml` (`chmod 600`).
   - Git bundles transfer only committed Git objects; `.env`, `credentials.toml`, and `factory/sessions/` are never transmitted to remote machines.
