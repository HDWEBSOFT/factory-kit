# Architecture: Multi-Runtime Routing & Remote Execution (Phase 1 + Phase 1.5)

This document specifies the design of `factory-kit`'s opt-in **Multi-Runtime Role Routing** (Phase 1) and **Remote Machine Execution via `herdr-core` (`hc --on <machine>`)** (Phase 1.5), covering both **Remote Agent Dispatch** and **Remote Verify Offloading**. For the full system overview, see [System Architecture Overview](ARCHITECTURE.md).

---

## 1. Design Goals & Non-Goals

### Goals
1. **Opt-in by default (`inline` + local):** Repositories without `[runtimes.*]`, `"routing"`, or `"remote"` config behave identically to single-agent local execution with zero overhead.
2. **Heterogeneous model routing per role:** Allow each of the 6 factory roles (`spec_writer`, `builder`, `principal`, `security`, `uiux`, `e2e`) to run either `inline` (native subagent) or via an external CLI agent (`claude`, `codex --no-daemon`, `agy`, `hd-agent`/Pi, `gemini`) inside `herdr-core` (`hc`).
3. **Flexible override hierarchy:** Configure once globally (`~/.factory-kit/config.toml`), define named profiles per project (`factory/config.json`), and override per job at `init-job`, `/factory ready`, `/factory rework`, or `verify` time.
4. **Low RAM footprint on host laptops (16 GB / 8 cores):**
   - Ephemeral worker terminals (`close_pane_on_done = true`) cleaned up immediately via `hc kill` + `hc rm`.
   - Cross-repo worker slot concurrency cap (`max_active_workers = 2`).
   - Offload heavy `verify` test suites (`pytest`, `vitest`, `dotnet test`) and/or agent roles to a stronger remote machine over SSH/Tailscale using `hc --on <machine>`.
5. **Zero WIP pushes to GitHub/Azure:** Synchronize uncommitted/unpushed branch commits between local and remote machines via **incremental `git bundle` transfers over `hc`**, keeping origin clean until Risk Gate / Open PR.

### Non-Goals (Deferred to Phase 2)
- Splitting `builder` into sequential `builder_backend` → `builder_frontend` sub-phases.
- Parsing `(profile: ...)` tags in `factory/backlog.md` or auto-suggesting profiles at Spec Gate.
- Syncing `.env` files, secrets, or user credentials to remote machines (remote environments manage their own local test config).

---

## 2. High-Level Architecture

```mermaid
flowchart LR
    subgraph Local["Local Host (Orchestrator + Control Plane)"]
        CLI["factory-kit CLI<br/>plan-route / dispatch / verify"]
        BOARD["factory/board.json<br/>+ jobs/<id>/"]
        Q_LOCAL["Local Queues<br/>verify-slots/ & dispatch-slots/"]
        Q_REMOTE["Per-Machine Queues<br/>verify-slots/<machine>/"]
        DB["SQLite + Dashboard<br/>(127.0.0.1:8787)"]
        CLI --> BOARD
        CLI --> Q_LOCAL
        CLI --> Q_REMOTE
        BOARD --> DB
    end

    subgraph HC["herdr-core (hc) Transport Layer"]
        HC_LOCAL["Local Terminals<br/>hc run --bg / wait / kill / rm"]
        HC_REM["Remote Machine (--on <machine>)<br/>hc exec / file read|write / run --bg"]
    end

    subgraph Remote["Remote Worker Machine (LAN / Tailscale SSH)"]
        REPO["Cloned Repo<br/>(remote_root)"]
        WT["Warm Worktree<br/>.worktrees/_verify-runner<br/>or .worktrees/fk-<job>"]
        AGENTS["Remote CLI Agents<br/>(claude / codex / agy / hd-agent)"]
        RUNNER["Remote Verify Runner<br/>(factory-kit --standalone or raw cmds)"]
        REPO --> WT
        WT --> AGENTS
        WT --> RUNNER
    end

    CLI --> HC_LOCAL
    CLI -- "incremental git bundle<br/>+ self-contained brief" --> HC_REM
    HC_REM --> Remote
    Remote -- "verify.md / verify.log /<br/>deliverable + outbound bundle" --> HC_REM
```

---

## 3. Configuration Schema

### 3.1 Global Configuration (`~/.factory-kit/config.toml`)

```toml
[dispatch]
max_active_workers = 2
queue_poll_ms = 1000
default_timeout_s = 1200
startup_timeout_s = 60
close_pane_on_done = true
show_tab = false
fallback_to_inline = false

# Local runtimes
[runtimes.claude-opus]
argv = ["claude", "--model", "opus"]
kind = "claude"

[runtimes.codex]
argv = ["codex", "--no-daemon"]
kind = "codex"

[runtimes.agy]
argv = ["agy", "--mode", "auto"]
kind = "agy"

[runtimes.hd-agent]
argv = ["hd-agent"]
kind = "pi"

# Remote machine definitions (Phase 1.5)
[machines.worker-box]
hc_machine = "worker-box"          # Name shown in `hc machine ls`
verify_max_concurrent = 2          # Independent remote verify queue capacity
dispatch_max_workers = 2           # Independent remote agent capacity
pytest_workers = "6"               # Remote CPU ceiling (overrides local laptop cap)
vitest_workers = "4"
fallback_to_local = false          # If true and remote is offline, degrade to local

# Optional remote runtime pinning to a configured machine
[runtimes.codex-remote]
argv = ["codex", "--no-daemon"]
kind = "codex"
machine = "worker-box"
```

### 3.2 Per-Project Configuration (`factory/config.json`)

```json
{
  "routing": {
    "default_profile": "inline",
    "profiles": {
      "inline": {},
      "cross-review": {
        "principal": "codex"
      },
      "remote-review": {
        "principal": "codex-remote"
      }
    }
  },
  "remote": {
    "verify_machine": "",
    "fallback_to_local": false,
    "machines": {
      "worker-box": {
        "root_path": "/Users/q/workspace/projects/labs/poc/hdxhome/landlord-admin",
        "warm_worktree": ".worktrees/_verify-runner",
        "factory_kit_bin": "factory-kit"
      }
    }
  }
}
```

Precedence rules:
- **Routing:** `inline` → project `routing.default_profile` → saved `JOB/route.json` → CLI `--profile` / `--route`.
- **Verify target:** local default → project `remote.verify_machine` → CLI `--machine <id>` or `--local`.

---

## 4. Zero-WIP-Push Git Bundle Sync Protocol

To avoid pushing unfinished `factory/<job-id>` commits to GitHub or Azure DevOps before Review / Risk Gate, all remote operations use **incremental Git bundles** transferred over `hc exec --on <machine> -i`:

```mermaid
sequenceDiagram
    participant L as Local Worktree
    participant HC as hc (--on machine)
    participant R as Remote Repo + Warm Worktree

    L->>L: git bundle create in.bundle <base>..HEAD<br/>(fallback: full HEAD bundle)
    L->>HC: base64(in.bundle) -> hc exec -i python3 decode
    HC->>R: /tmp/fk-sync-<token>/in.bundle
    L->>HC: hc exec --cwd remote_root sync script
    HC->>R: git fetch bundle HEAD<br/>reset --hard + clean -fd (keeps .venv/node_modules)<br/>checkout --detach FETCH_HEAD
    Note over R: Execute Verify OR Remote Agent
    alt Remote Verify
        R-->>HC: verify.md + verify.log
        HC-->>L: hc file read -> local JOB/verify.md & verify.log
    else Remote Read-Only Role (spec/review)
        R-->>HC: deliverable.md + .done sentinel
        HC-->>L: hc file read -> local JOB/<deliverable>
    else Remote Builder (writes commits)
        R->>R: git bundle create out.bundle <prev_sha>..HEAD
        R-->>HC: base64(out.bundle) + build.md
        HC-->>L: git fetch out.bundle HEAD && merge --ff-only FETCH_HEAD
        HC-->>L: hc file read -> local JOB/build.md
    end
```

### Why `git clean -fd` (without `-x`)?
- Removes untracked files left by previous jobs so every run starts from an exact Git tree matching local `HEAD`.
- **Preserves** gitignored caches (`.venv/`, `node_modules/`, `.pytest_cache/`, `bin/`, `obj/`, `.next/`), keeping remote builds and tests warm.

### Base-Commit Fallback
When creating an incremental bundle `<base>..HEAD`, the remote repo must already contain `<base>`. During remote sync:
1. Remote first checks `git cat-file -e <base_sha>^{commit}`.
2. If missing, remote attempts a best-effort `git fetch origin <base_branch>`.
3. If still missing (or if local `HEAD == <base>`), local automatically falls back to sending a self-contained single-branch `HEAD` bundle (or shallow fallback) so sync never silently breaks.

---

## 5. Remote Verify Execution (`factory-kit verify --machine <id>`)

### 5.1 Queue & Concurrency Isolation
- Local verify uses `~/.factory-kit/verify-slots/` (capped by `[verify] max_concurrent`).
- Remote verify uses `~/.factory-kit/verify-slots/machine-<id>/` (capped by `[machines.<id>] verify_max_concurrent`), allowing local and remote verifies to run concurrently without interfering with each other.
- Worker ceilings (`pytest_workers`, `vitest_workers`) on the remote machine respect `[machines.<id>]` limits rather than the local laptop cap in `factory/config.json`.

### 5.2 Dual Execution Strategy on Remote
1. **Preferred — Remote `factory-kit` standalone mode:**
   If `factory-kit` is installed on the remote machine (`factory_kit_bin`, default `factory-kit`), `factory-kit` invokes:
   ```sh
   factory-kit verify <job-id> \
     --root <remote_root> \
     --worktree <remote_warm_worktree> \
     --standalone-out <remote_stage_dir> \
     --no-queue --local \
     [--pytest-workers <cap>] [--vitest-workers <cap>] [--timeout <sec>]
   ```
   `--standalone-out <dir>` runs the full stack-specific adapter (`dotnet`, `python-ts`, or `generic` — including TRX/JUnit parsing, baseline diffs, and `known-failures.txt` filtering) and writes `verify.md`, `verify.log`, and `verify-summary.json` into `<remote_stage_dir>` **without requiring the job to exist in the remote repo's `board.json`**.
2. **Zero-install Fallback — Direct Command Runner:**
   If `factory-kit` is not installed on the remote machine, `factory-kit` uploads a self-contained POSIX shell script to `<remote_stage_dir>/run-verify.sh` executing the repo's configured verify commands inside `<remote_warm_worktree>`, writing `verify.log`, `verify.md`, and `verify-summary.json`.

### 5.3 Result Retrieval & Local Recording
- Wait for remote verify terminal completion via `hc wait <machine>/<name>` in bounded chunks up to `timeout`.
- Pull `verify.md`, `verify.log`, and `verify-summary.json` back to local `JOB/` via `hc file read --on <machine>`.
- Record `verify` summary (annotated with `"machine": "<machine_id>"`) in local `factory/board.json`, emit `verify.completed`, re-ingest SQLite/Dashboard, and clean up (`hc kill` + `hc rm` + remote `/tmp/fk-verify-*` cleanup).

---

## 6. Remote Agent Dispatch (`[runtimes.<id>] machine = "<id>"`)

1. **Preflight (`plan_route`):**
   - Verifies `[machines.<id>]` exists in `~/.factory-kit/config.toml` and `remote.machines.<id>.root_path` is configured in `factory/config.json`.
   - Verifies `hc machine ls` reports the machine as online (not `needs_login` / disconnected).
   - Verifies the configured runtime executable exists on the remote host via `hc exec --on <machine>` (cached briefly or checked on demand).
   - If offline and `fallback_to_inline = true` (or machine `fallback_to_local = true`), degrades cleanly with a warning; otherwise fails preflight with an actionable error.
2. **Execution (`dispatch_role`):**
   - Syncs local `HEAD` to remote worktree (`<remote_root>/.worktrees/fk-dispatch-<job_id>` for `builder`, or warm read-only worktree for `spec_writer` / reviewers).
   - Stages remote context directory `/tmp/fk-dispatch-<job_id>-r<N>-<role>/` containing:
     - Copied local context artifacts (`feature.md`, `spec.md`, `build.md`, `verify.md`, `spec-notes.md`, `human-note.md`, latest `round-*/review-*.md`) via `hc file write --on <machine>`.
     - Rendered self-contained `brief.md` pointing to remote paths (`REMOTE_ROOT`, `REMOTE_JOB_STAGE`, `REMOTE_WORKTREE`, `REMOTE_TARGET_OUTPUT`, `REMOTE_SENTINEL`).
   - Launches `hc run --bg --on <machine> --name fk-<job>-<role>-r<N> --cwd <remote_cwd> <argv...>` with `factory_*` labels.
   - Waits via `hc wait <machine>/<addr>` + checks remote sentinel (`hc exec --on <machine>`) + notifies desktop on `blocked`.
   - On completion:
     - Pulls deliverable (`spec.md`, `build.md`, or `review-*.md`) via `hc file read --on <machine>` into local `JOB/`.
     - For `builder`: creates outbound bundle `<prev_head>..HEAD` on remote, fetches & fast-forward merges it into local worktree, verifying `local HEAD == remote HEAD`.
   - Always cleans up remote worker terminal (`hc kill` + `hc rm`, unless `--keep-pane`) and records `machine` in `job.runtime.dispatches`.

---

## 7. Security & Operational Guardrails

- **No secret exfiltration:** Bundles contain Git commits only; `.env`, `credentials.toml`, and `factory/sessions/` are never transmitted.
- **No silent remote fallback on write mismatch:** If a remote `builder` produces commits that cannot fast-forward onto the local worktree (e.g., local worktree was modified concurrently), `dispatch` fails explicitly and preserves the fetched bundle path for inspection rather than force-resetting local work.
- **Per-machine cleanup:** Remote temporary staging directories under `/tmp/fk-*` and `hc` terminals are cleaned up in `finally` blocks to prevent disk and RAM leaks.
- **Offline ergonomics:** Both `factory-kit verify --local` and `factory-kit dispatch --route <role>=inline` allow instant local execution whenever the remote machine is unavailable.

---

## 8. File Map

| Module | Responsibility |
| :--- | :--- |
| `src/factory_kit/config/` | `[machines.*]` global loader/saver (`get_machines_config()`) + per-project `load_remote_config()`. |
| `src/factory_kit/adapters/herdr/` | Remote `hc` primitives: `list_machines()`, `exec_remote()`, `write_remote_file()`, `read_remote_file()`, `write_remote_bytes()`, `read_remote_bytes()`, `remote_path_exists()`. |
| `src/factory_kit/remote/` | Incremental `git bundle` create/push/pull (`git_sync.py`), warm worktree preparation, machine online check (`machines.py`), remote verify orchestration (`verify.py`). |
| `src/factory_kit/adapters/verify/` | Standalone verify output mode (`standalone_out: Path | None`) writing `verify.md`, `verify.log`, `verify-summary.json` without mutating remote `board.json`. |
| `src/factory_kit/dispatch/` | Remote machine preflight (`routing.py`), remote context staging (`brief.py`), remote `hc run --bg --on` + one-shot `agy -p` (`runner.py`), slot locks (`slots.py`). |
| `src/factory_kit/verify_queue.py` | Optional `machine` scope so remote verify queues isolate slots per machine (`verify-slots/machine-<id>/`). |
| `src/factory_kit/cli/` | `--machine` / `--local` / `--standalone-out` on `verify` (`verify_cmds.py`), plus `factory-kit machines` (`routing_cmds.py`). |
| `web/src/types.ts` & `web/src/components/JobDrawer.tsx` | Display remote `machine` badges on Verify summary and Dispatch entries. |
