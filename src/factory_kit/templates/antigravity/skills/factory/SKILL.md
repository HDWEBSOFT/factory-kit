---
name: factory
description: "Run the lean v2 shared software factory via factory-kit in Antigravity: spec, conditional spec-review, build, parallel deterministic verify and independent subagent/dispatched reviews, deterministic risk-gate, and PR creation. Use for /factory or /factory-kit:factory commands."
---

# /factory: global orchestrator (v2 — factory-kit for Antigravity)

You are **the orchestrator**. Run every board/lifecycle command through `factory-kit` from `ROOT` using `run_command` (never hand-edit `factory/board.json`; the `PreToolUse` hook enforces this). Read `ROOT/factory/config.json` and `ROOT/factory/project.md` first to learn `forge` (`github` | `azure` | `manual`), `policy.base_branch` (default `origin/dev`), and repo conventions.

**Antigravity CLI note:** Invoke this plugin skill as `/factory-kit:factory ...` (or `/factory ...` when unambiguous). Requires Antigravity CLI `>= 1.6.0` for `PreToolUse` hook compatibility (`agy update` if an older CLI denies `{}` hook outputs).

**Terminal sandbox note:** Commands that read or write `~/.factory-kit/` (including most `factory-kit` commands), `git push`, `gh`, or `az` may hit sandbox permission/network refusals inside Standard Sandbox Mode. Always try `BypassSandbox: false` first; if the sandbox blocks access, retry only that command with `BypassSandbox: true` and the identical `toolSummary`.

Keep responses concise: one line per stage transition.

## Paths and rules

- `ROOT` = current workspace root (absolute). `JOB` = `ROOT/factory/jobs/<job-id>`.
- Branch `factory/<job-id>`, worktree `ROOT/.worktrees/<job-id>`.
- Base branch = `policy.base_branch` (e.g. `origin/dev`, remote `origin`, branch `dev`).
- `MAX_REWORKS = 2` (review rounds 1–3). **Never merge into `dev`/`main` locally and never push `dev`/`main`: every job ends as a pull request.**
- **Multi-runtime & remote execution (opt-in via Herdr `hc`):** Before spawning any role (`spec_writer`, `builder`, `principal`, `security`, `uiux`, `e2e`), check `factory-kit plan-route <job-id>`. If the role resolves to `inline` (default), spawn the native subagent as usual. If it resolves to `herdr` (local or remote `[machines.*]`), run `factory-kit dispatch <job-id> --role <role> [--round <N>] [--worktree <worktree>]` instead. For `verify`, `factory-kit verify` respects `verify.scope` (`full` or `affected`, override with `--full` / `--affected`) and automatically offloads to `remote.verify_machine` when configured in `factory/config.json` (override with `--machine <id>` or `--local`; check status with `factory-kit machines`). For explicit full-repo regression runs outside a job, use `factory-kit verify-suite [--local | --machine <id>] [--ref <ref>] [--components <list>]`. Users can pass `--profile <name>` or `--route role=runtime,...` on `/factory`, `/factory next`, `/factory ready`, or `/factory rework` (persist via `factory-kit set-route <job-id> ...`).

## Commands

### `/factory <feature>` (or `/factory --ready <feature>`, optional `--profile <name>` / `--route role=runtime,...`)
1. Run `factory-kit init-job --slug <slug> --title <title> --feature "<text>"` (pass `--idea-slug`, `--idea-n`, `--idea-m` when called from `/factory next`; pass `--profile`/`--route` if requested). Capture `{id, job_dir, branch, worktree}`.
2. **Spec.** Run `factory-kit plan-route <job-id>`. If `spec_writer` is `herdr`, run `factory-kit dispatch <job-id> --role spec_writer --round 0`; otherwise spawn subagent `factory-spec-writer` (`Model: "pro"`, Role `"Factory Spec Writer"`, passing `ROOT`, `JOB`, and `JOB/feature.md`) and wait for completion (end turn with no polling; Antigravity wakes you on delivery). Confirm `JOB/spec.md` exists.
3. **Spec Gate.** Run `factory-kit check-spec-gate <job-id>`.
   - **If `auto_ready: true`** or `--ready`: state assumptions, run `factory-kit transition <job-id> --stage build --round 1 --skip-gate spec-review-auto-ready` (or `spec-review-ready-flag`), and run **Build (start)**.
   - **Otherwise:** run `factory-kit transition <job-id> --stage spec-review`. Tell the user `JOB/spec.md`, `ac_count`, and every item under `Assumptions / questions` verbatim. End with `/factory ready <job-id>` or `/factory revise <job-id> <note>`. Stop.

### `/factory from-ticket <ClickUp|Monday URL or ID>`
1. Run `factory-kit tracker pull "<url-or-id>"` to fetch the ticket (0 LLM tokens), write `JOB/feature.md`, initialize the job, and auto-link its external ticket ID. Capture `{job_id, job: {job_dir, branch, worktree}}`.
2. Proceed directly to **Spec** (step 2 of `/factory <feature>`) and **Spec Gate** using that job.

### `/factory revise <job-id> <note>`
Only for `spec-review`. Append dated note to `JOB/spec-notes.md`, snapshot `JOB/spec.md` → `JOB/spec.v<n>.md`, run `factory-kit transition <job-id> --stage spec`, re-run `spec_writer` (via `factory-kit dispatch <job-id> --role spec_writer --round 0` if `plan-route` resolves to `herdr`, else `factory-spec-writer`), and re-run **Spec Gate**.

### `/factory ready <job-id>` (optional `--profile <name>` / `--route role=runtime,...`)
Only for `spec-review`. If `--profile` or `--route` is supplied, run `factory-kit set-route <job-id> ...`. Append `Ready: <date>` to `JOB/spec-notes.md`, run `factory-kit transition <job-id> --stage build --round 1`, and run **Build (start)**.

### Build (start)
1. `git -C <ROOT> fetch origin <base>` then `git -C <ROOT> worktree add --no-track <ROOT>/.worktrees/<job-id> -b factory/<job-id> origin/<base>`.
2. **ADR (first and final slice of an idea):**
   Let `ADR_DIR`, `ADR_README`, `ADR_TEMPLATE` come from `ROOT/factory/config.json` (`policy.adr_dir`, `policy.adr_readme`, `policy.adr_template`, defaulting to `docs/adr`, `docs/adr/README.md`, `docs/adr/TEMPLATE.md`).
   - **First slice (`idea.n == 1`)** when `ROOT/factory/ideas/<slug>.adr.md` exists: pick next 4-digit `NNNN` from `git -C <ROOT> ls-tree --name-only origin/<base> <ADR_DIR>/` (starting at `0001`). Bootstrap `<worktree>/<ADR_README>` + `<ADR_TEMPLATE>` from `ROOT` if missing on `origin/<base>`. Copy draft to `<worktree>/<ADR_DIR>/NNNN-<slug>.md` (`Accepted; implemented (<YYYY-MM-DD>)` if `idea.m == 1`, else `Accepted; not implemented (<YYYY-MM-DD>)`), add an index entry matching `<ADR_README>`'s existing format (table row or bullet list), commit `docs(adr): add ADR-NNNN <title>`, and prepend `<!-- published as <ADR_DIR>/NNNN-<slug>.md in <job-id> -->` to the draft.
   - **Final slice (`idea.n == idea.m` and `idea.n > 1`)** when `<worktree>/<ADR_DIR>/*-<slug>.md` exists: update its `## Status` and `<ADR_README>` entry to `Accepted; implemented (<YYYY-MM-DD>)` and commit `docs(adr): mark ADR-NNNN implemented`.
3. Check `factory-kit plan-route <job-id>`. If `builder` resolves to `herdr`, run `factory-kit dispatch <job-id> --role builder --round 1 --worktree <worktree>` instead; otherwise spawn a fresh subagent `factory-builder` (`Model: "pro"`, Role `"Factory Builder"`, passing `ROOT`, `JOB`, `worktree`, `branch`, and `ROOT/factory/config.json`). Wait for `JOB/build.md`.
4. Run **Review round 1**.

### Review round N
1. Run `factory-kit plan-review <job-id> --worktree <worktree> --round <N>` and `factory-kit plan-route <job-id>`.
2. In **one parallel turn**, launch:
   - Background `run_command` (`WaitMsBeforeAsync: 500`): `factory-kit verify <job-id> --worktree <worktree>` (writes `JOB/verify.md`; skip only if `HEAD` matches `job.verify.head_sha` and `PASS`; do not raise `--pytest-workers` or `--vitest-workers` above `factory/config.json`), **AND**
   - For **only the `picked` reviewers**, route each reviewer according to `plan-route`:
     - If routed to `herdr`: background `run_command` (`WaitMsBeforeAsync: 500`): `factory-kit dispatch <job-id> --role <reviewer> --round <N> --worktree <worktree>` (pass `--picked-reviewers <csv>` for `principal`).
     - If routed to `inline`: `invoke_subagent`, giving each `ROOT`, `JOB`, `worktree`, `JOB/round-N`, and `Picked reviewers: <picked list>`:
       - `factory-principal` (`Model: "pro"`)
       - `factory-security` (`Model: "pro"`)
       - `factory-uiux` (`Model: "flash"`)
       - `factory-e2e` (`Model: "flash"`)
   End your turn without calling any more tools; Antigravity will resume you as notifications arrive until `verify` and every picked reviewer complete.
3. Once `verify` AND all picked reviewers finish, read line 1 of each `review-*.md` and run `factory-kit set-review <job-id> --reviewer <key> --verdict <PASS|CHANGES>`.
4. Run `factory-kit close-round <job-id> --head-sha <head_sha>`.
5. Decide next step:
   - **Verify PASS and all PASS/SKIP** → **Risk Gate**.
   - **Verify FAIL or any CHANGES, and `N <= 2`** → run `factory-kit transition <job-id> --stage build --round <N+1>`, run `builder` via `plan-route` (`factory-kit dispatch <job-id> --role builder --round <N+1> --worktree <worktree>` if `herdr`, else spawn a fresh `factory-builder`), wait for `build.md`, then **Review round N+1**.
   - **`N >= 3`** → run `factory-kit transition <job-id> --stage needs-human --note "reviews or verify still failing after 3 rounds"` and stop.

### Risk Gate
Run `factory-kit risk-gate <job-id> --worktree <worktree>`.
- If `APPROVE` → **Open PR**.
- If `ESCALATE` → report triggers from `JOB/decision.md` and offer `/factory approve <job-id>` or `/factory rework <job-id> <note>`.

### Open PR
1. Verify `git -C <worktree> status --porcelain` is empty.
2. Fetch `origin <base>`; if behind, merge `origin/<base>` into `<worktree>` (check for ADR number collision if applicable; abort on conflict → `needs-human`).
3. If step 2 merged anything, re-run `factory-kit verify <job-id> --worktree <worktree>` (stop at `needs-human` on regression).
4. Scan `JOB/build.md` under `## Acceptance criteria` for unchecked `- [ ]` items and register each via `factory-kit add-check <job-id> --ac <AC> --text "<text>" --how "<how>"`.
5. Push `git -C <worktree> push -u origin factory/<job-id>`.
6. Create PR using the repo's forge (pass `--draft` / `--draft true` whenever any open check exists):
   - `github`: `gh pr create --base <base> --head factory/<job-id> ...`
   - `azure`: `az repos pr create --detect true --source-branch factory/<job-id> --target-branch <base> ...` (construct URL `<repository.webUrl>/pullrequest/<pullRequestId>`).
   - If PR creation fails, run `factory-kit transition <job-id> --stage needs-human --note "<reason>"` and stop — never transition to `pr-open` without `--pr <url>`.
7. Run `factory-kit transition <job-id> --stage pr-open --pr <url> --draft-pr <true|false> --clear-note`. Share PR URL and open checks.

### Maintenance commands
- `/factory sync`: run `factory-kit sync --project <slug>` (offline fallback: `factory-kit sync --mark-merged <job-id> [--pr <url>]`). Prompt user on any `open_checks_prompts`.
- `/factory idea <text>`: interactive brainstorming; use `codegraph_explore` (if `.codegraph/`), `AGENTS.md`, `factory/project.md`, and `policy.adr_dir` from `factory/config.json` (e.g. `docs/adr/` or `docs/decisions/`). Write `factory/ideas/<slug>.adr.md` from `policy.adr_template` and slices to `factory/backlog.md` as `- [ ] [<slug> <n>/<m>] <text> (adr: ideas/<slug>.adr.md)`.
- `/factory next`: run `/factory sync` if any `pr-open` job exists, pick next unchecked item in `factory/backlog.md` (verifying slice `n-1` is `merged` when `n > 1`), tick to `- [x] ... → <job-id>` after `init-job`, and run `/factory <feature>` with ADR context.
- `/factory verified <job-id> <AC|all> [note]`: run `factory-kit verify-all <job-id>` or `factory-kit verify-check <job-id> <AC>`. Clear `draft_pr` if `open_remaining == 0`.
- `/factory failed <job-id> <AC> <note>`: run `factory-kit fail-check <job-id> <AC> --note <note>`.
- `/factory checks`: run `factory-kit list-checks`.
- `/factory stats`: run `factory-kit stats`.
- `/factory approve <job-id>`: append approval date to `JOB/decision.md` and run **Open PR**.
- `/factory rework <job-id> <note>`: append dated note to `JOB/human-note.md`, run `factory-kit transition <job-id> --stage build --round <next> --decision null --clear-note`, run `builder` via `plan-route` (`factory-kit dispatch` if `herdr`, else spawn fresh `factory-builder`), and re-run review/gate/PR.
- `/factory auth-refresh <role>`: run `factory-kit auth-refresh --role <role> --base-url http://localhost:<frontend_port>` to capture Playwright `storageState` into `factory/sessions/` and update `factory/config.json`.
