---
name: factory
description: Run the shared software factory loop (spec → conditional spec-review → build in isolated worktree → parallel verify + picked reviewers → deterministic risk-gate → PR into base branch → post-merge sync). Delegates board/DB/verify/sync mutations to factory-kit (or local factory/cli.py when present).
---

# /factory (shared factory-kit workflow)

Read `factory/config.json` and `factory/project.md` in the current repo root first.
- All state mutations (`init-job`, `transition`, `plan-review`, `set-review`, `close-round`, `risk-gate`, `verify`, `sync`, checks) must go through `python3 factory/cli.py ...` (if present in the repo) or `factory-kit ...`. Never hand-edit `factory/board.json`.
- Always check `factory-kit doctor` or `factory-kit serve` (`http://127.0.0.1:8787`) for the multi-project dashboard and live `verify.log` streaming.

## Core loop
1. **Spec:** Spawn `factory-spec-writer` (`JOB/spec.md`), then run `check-spec-gate`. Pause in `spec-review` for standalone jobs or any `Q` items; auto-advance ADR/brief-backed slices with zero `Q` items.
2. **Build:** Work inside `.worktrees/<job-id>` on `factory/<job-id>`. On slice `1` of an ADR idea, publish `docs/adr/NNNN-<slug>.md` (bootstrapping `docs/adr/` if needed) and update `docs/adr/README.md`; on final slice `m`, mark it `Accepted; implemented`. Spawn `factory-builder` (narrow tests only).
3. **Review round N:** Run `plan-review`, then run `verify` in parallel with ONLY the `picked` reviewers (`Picked reviewers: <list>` passed in each prompt). Rework failed checks/reviews up to `MAX_REWORKS = 2`.
4. **Risk gate & PR:** Run deterministic `risk-gate`. On `APPROVE` (or `/factory approve`), catch up with base branch, re-run `verify` if merged, register unchecked manual ACs as open checks (opening a Draft PR if any remain), push `factory/<job-id>`, and open PR into base branch (`dev`/`main`).
5. **Sync:** Run `/factory sync` (`factory-kit sync` or `python3 factory/cli.py sync`) to clean merged worktrees and prompt on remaining open checks.
