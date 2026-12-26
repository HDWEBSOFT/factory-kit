# Architecture: Always-On Daemon, Herdr Bridge, and Global Verify Queue

This document records the architecture of the `factory-kit` local control plane enhancements (Phase 1 + Phase 2). For the full system overview, see [System Architecture Overview](ARCHITECTURE.md).

1. **Always-on macOS `launchd` daemon** for `factory-kit serve` (`http://127.0.0.1:8787`).
2. **Optional Herdr integration** supporting **`herdr-core` (`hc` + `herdr-app`)** as the primary backend (with legacy `herdr 0.9.x` fallback) — providing terminal labels/metadata, notifications, and two-way interactive agent control from the web dashboard.
3. **Cross-repo Global Verify Queue** using kernel-managed `fcntl.flock` slots to prevent CPU saturation when multiple projects verify concurrently.

`factory-kit` remains **100% usable standalone without Herdr**. All Herdr hooks degrade silently when `HERDR_ENV` is unset, `herdr` is absent, or `[herdr] enabled = false` is configured in `~/.factory-kit/config.toml`.

---

## 1. High-Level Architecture

```mermaid
flowchart LR
    subgraph Repos["Registered Project Repos"]
        WF["factory-kit CLI<br/>(init-job / transition / verify)"]
        BOARD["factory/board.json<br/>+ events.jsonl"]
        WF --> BOARD
    end

    subgraph Daemon["launchd: dev.factory-kit.server (127.0.0.1:8787)"]
        SRV["FastAPI Server<br/>+ watchfiles + SSE"]
        DB["~/.factory-kit/factory.db<br/>(SQLite WAL / Postgres)"]
        HB["HerdrAdapter<br/>(src/factory_kit/adapters/herdr/)"]
        VQ["Global Verify Queue<br/>(~/.factory-kit/verify-slots/*.lock)"]
        SRV <--> DB
        SRV <--> HB
        SRV -. reads state .-> VQ
    end

    subgraph Herdr["Herdr 0.9.5 (Optional)"]
        SIDEBAR["Sidebar Metadata<br/>($factory_job, $factory_stage)"]
        TOAST["Toast / Sound<br/>(needs-human, pr-open, fail)"]
        PANES["Agent Panes<br/>(Claude / Codex / ...)"]
    end

    subgraph UI["Web Dashboard (React + SSE)"]
        KANBAN["BoardView<br/>(live agent + queue badges)"]
        DRAWER["JobDrawer → Agent Tab<br/>(live output, prompt, keys, focus)"]
    end

    WF -- "metadata + notify<br/>(best-effort when HERDR_ENV=1)" --> Herdr
    WF -- "flock acquire / release" --> VQ
    BOARD -- "watchfiles" --> SRV
    HB -- "agent list/read/prompt/send-keys/focus" --> PANES
    SRV <--> UI
```

---

## 2. Global Configuration (`~/.factory-kit/config.toml`)

`save_global_config()` in `src/factory_kit/config/global_cfg.py` preserves `[server]`, `[herdr]`, and `[verify]` sections alongside `database_url` and `[[projects]]`:

```toml
[server]
host = "127.0.0.1"
port = 8787

[herdr]
enabled = true
binary = "auto"   # auto-detects `hc` / `herdr-core` first, falls back to legacy `herdr`
session = ""
notify_stages = ["needs-human", "pr-open", "failed"]
notify_verify_fail = true
notify_position = "bottom-right"
metadata_ttl_ms = 0

[verify]
max_concurrent = 1
queue_poll_ms = 1000
```

Setting `[herdr] enabled = false` disables all `herdr` subprocess invocations and hides the Herdr status pill in the dashboard header.

---

## 3. Phase 1 — Always-On Daemon & Herdr Native Hooks

### 3.1. macOS `launchd` Daemon (`src/factory_kit/daemon.py`)

- **Plist:** `~/Library/LaunchAgents/dev.factory-kit.server.plist` (`Label = dev.factory-kit.server`).
- **Lifecycle:** `RunAtLoad = true`, `KeepAlive = { SuccessfulExit = false }`, `ThrottleInterval = 5`.
- **Environment:** Explicitly exports `PATH` including `~/.local/bin`, `/opt/homebrew/bin`, and `/usr/local/bin` so `herdr`, `gh`, `git`, `uv`, and `node` remain resolvable under `launchd`.
- **Logs:** `~/.factory-kit/logs/server.stdout.log` and `server.stderr.log`.
- **CLI commands:**
  - `factory-kit daemon install [--host 127.0.0.1] [--port 8787] [--database-url ...]`
  - `factory-kit daemon uninstall`
  - `factory-kit daemon restart`
  - `factory-kit daemon status`
  - `factory-kit daemon logs [--lines 100] [--stream stderr|stdout] [--follow]`
  - `factory-kit open`

### 3.2. Herdr Terminal Labels & Notifications (`src/factory_kit/adapters/herdr/`)

- **Backend auto-detection (`binary = "auto"`):** Prefers `hc` / `herdr-core` (used by `Herdr.app`) and falls back to legacy `herdr 0.9.x` if present.
- **Context capture:** `workflow_init_job()` and `workflow_transition()` capture `$HC_TERMINAL_ID` (under `herdr-core`) or `HERDR_ENV=1` + `HERDR_PANE_ID` (under legacy `herdr`) into `job["runtime"]`.
- **Labels / metadata:**
  - Under `herdr-core`: pushes labels via `hc label <id> factory_project=... factory_job=... factory_stage=... factory_round=R...` (cleared via `key=` when `merged`/`failed`).
  - Under legacy `herdr`: pushes display tokens via `herdr pane report-metadata --source factory-kit <pane_id> ...`.
- **Interactive controls:**
  - Under `herdr-core`: `hc ls --json`, `hc read`, `hc send`, `hc keys`, and `herdr-app do agent.focus --terminal <id>` (fallback `pane.focus`).
  - Under legacy `herdr`: `herdr agent list|read|prompt|send-keys|focus`.
- **Notifications:** `notify_stage_transition()` fires only when `old_stage != new_stage` and `new_stage` is in `notify_stages` (uses native macOS `osascript` notifications under `herdr-core`, or `herdr notification show` under legacy `herdr`). `cmd_verify` also notifies on verification failure when `notify_verify_fail = true`.

---

## 4. Phase 2 — Interactive Agent Bridge & Global Verify Queue

### 4.1. Schema & Persistence

- **`board.json`:** Additive optional `runtime` object on each job entry (`kind`, `session`, `workspace_id`, `tab_id`, `pane_id`, `agent_name`, `updated_at`).
- **Database (`Job.runtime_json`):** Added via Alembic revision `0002_add_job_runtime_json` and applied idempotently in `init_db()` (`ALTER TABLE jobs ADD COLUMN runtime_json TEXT` if missing) for zero-downtime SQLite upgrades.

### 4.2. Interactive Agent Bridge API (`src/factory_kit/server/`)

| Endpoint | Purpose | Protection |
| :--- | :--- | :--- |
| `GET /api/csrf-token` | Return per-boot CSRF token for same-origin clients | Local `Host` + `Origin` |
| `GET /api/herdr/status` | Herdr reachability (`enabled`, `available`, `version`, `agents`) | Read-only (2s cache) |
| `GET /api/verify-queue` | Active & queued cross-repo verify slots | Read-only |
| `GET /api/jobs/{project}/{job}/agent` | Resolved binding (`bound` / `inferred` / `unbound`) + live status + candidate panes | Read-only |
| `GET /api/jobs/{project}/{job}/agent/stream` | SSE terminal snapshot stream (`herdr agent read`, 1.5s poll, diff-hashed) | Read-only, bound pane only |
| `POST /api/jobs/{project}/{job}/agent/bind` | Bind or unbind `pane_id` in `board.json` + DB + Herdr metadata | Host + Origin + `X-Factory-Token` |
| `POST /api/jobs/{project}/{job}/agent/prompt` | Submit prompt (`409 agent_blocked` if blocked, `409 agent_working` unless `force=true`) | Host + Origin + `X-Factory-Token` |
| `POST /api/jobs/{project}/{job}/agent/keys` | Send allowlisted keypresses (`y`, `n`, `enter`, `esc`, `tab`, `space`, arrows, `1`–`9`, `ctrl+c`) | Host + Origin + `X-Factory-Token` |
| `POST /api/jobs/{project}/{job}/agent/focus` | Focus the bound pane in Herdr | Host + Origin + `X-Factory-Token` |

#### Security Guardrails
1. **Localhost-only enforcement:** Mutating agent endpoints validate `Host` (`127.0.0.1`, `localhost`, `::1`) and `Origin` (rejects cross-origin requests).
2. **Per-boot CSRF token:** FastAPI generates a random secret per boot, injects `<meta name="factory-csrf" content="...">` into `index.html` (`Cache-Control: no-store`), and verifies `X-Factory-Token` with `hmac.compare_digest`.
3. **Explicit binding required:** Panes inferred only by working directory (`binding_mode: "inferred"`) cannot receive prompts or keys until explicitly bound by the user.
4. **Audit trail:** Every `bind`, `unbind`, `prompt`, `keys`, and `focus` action records an event in `factory/events.jsonl` (`agent.bound`, `agent.unbound`, `agent.prompted`, `agent.keys_sent`, `agent.focused`).
5. **Low-overhead live updates:** `_runtime_watch_loop()` polls Herdr and the verify queue every 3s **only while at least one SSE client is connected** and broadcasts `runtime.updated` only when the state digest changes.

### 4.3. Global Verify Queue (`src/factory_kit/verify_queue.py`)

- Uses non-blocking `fcntl.flock` locks across `~/.factory-kit/verify-slots/slot-0.lock` .. `slot-(N-1).lock` (default `N = 1`).
- Completely independent of `factory-kit serve`; kernel automatically releases locks if a verify process crashes or is `SIGKILL`ed.
- `state.json` records active and waiting jobs and prunes dead PIDs on every read/mutation.
- Wraps `cmd_verify()` in `src/factory_kit/cli/verify_cmds.py`, covering built-in verifiers (`dotnet`, `python-ts`, `node-ts`, `generic`) as well as repo-local `factory/cli.py` hooks. Pass `--no-queue` to bypass when needed.

## 5. Optional Herdr.app Companion Mod (`gpui-kit`)

- `Herdr.app` renders mods natively using GPUI (`gpui-kit` / `gpui-shell`) rather than HTML/WebView.
- `factory-kit` bundles an optional, compact Companion Mod under `src/factory_kit/templates/herdr_mod/` (`mod.json` + `main.js`) that talks directly to the always-on daemon (`http://127.0.0.1:8787`) over localhost HTTP and uses Herdr's live `agents()`, `spaces()`, `panes()`, and `run("agent.focus", ...)` APIs.
- Capabilities:
  - Cross-project job list sorted by urgency with project & active filters, Verify Queue status pill, and live agent status badges.
  - 1-click **Focus in Herdr** (`agent.focus`) and **Peek** (`terminal.peek`), plus audited **Bind / Unbind**, **Quick Keys**, and **Send Prompt** via the daemon's CSRF-protected endpoints.
  - Built-in read-only Markdown/JSON artifact preview (`spec.md`, `build.md`, `review-*.md`, `decision.md`) and 1-click manual check verification.
  - Open on demand from the Command Palette as an overlay (`mod.open --name factory-kit`), a tab (`tab.new --mod factory-kit`), or a split pane (`pane.split --direction right --mod factory-kit`).
- Lifecycle CLI (`src/factory_kit/herdr_mod.py`):
  - `factory-kit herdr install-mod [--herdr-app-home PATH] [--api-base URL] [--no-check]`
  - `factory-kit herdr mod-status`
  - `factory-kit herdr uninstall-mod`
- Remains 100% opt-in: users without Herdr never need to install the mod and continue using the standalone web dashboard.

