"""Deterministic verification adapter for Python + TypeScript monorepos (`kind: "python-ts"`)."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from factory_kit.adapters.verify import runner
from factory_kit.adapters.verify.parsers import parse_pytest_results, parse_vitest_json
from factory_kit.affected import discover_affected_pytest_targets, discover_affected_vitest_targets
from factory_kit.config import load_repo_policy, resolve_project_slug, utc_now_iso
from factory_kit.ingest import RepoBoardStore, atomic_write_text


def _detect_py_ts_components(changed_files: list[str], configured: list[str] | None = None) -> list[str]:
    order = tuple(configured) if configured else ("backend", "frontend")
    touched = {f.split("/", 1)[0] for f in changed_files if "/" in f}
    return [c for c in order if c in touched]


def _build_pytest_cmd(
    junit_out: Path,
    pytest_workers: str | None = None,
    targets: list[str] | None = None,
) -> list[str]:
    cmd = ["uv", "run", "pytest"]
    eff_workers = "0" if (targets is not None and len(targets) == 1) else pytest_workers
    if eff_workers is not None:
        cmd.extend(["-n", str(eff_workers)])
    cmd.extend(["--tb=no", "-q", "-r", "fE", f"--junitxml={junit_out}"])
    if targets:
        cmd.extend(targets)
    return cmd


def _format_pytest_cmd_label(
    pytest_cmd: list[str],
    targets: list[str] | None = None,
) -> str:
    base_parts = [a for a in pytest_cmd if not a.startswith("--junitxml=") and (not targets or a not in targets)]
    if not targets:
        return " ".join(base_parts)
    if len(targets) <= 3:
        return " ".join([*base_parts, *targets])
    return f"{' '.join(base_parts)} <{len(targets)} affected test files>"


def _build_vitest_cmd(
    json_out: Path,
    vitest_workers: str | None = "50%",
    targets: list[str] | None = None,
) -> list[str]:
    cmd = ["npx", "vitest", "run"]
    if targets:
        cmd.extend(targets)
    if vitest_workers is not None and str(vitest_workers).strip():
        cmd.extend(["--maxWorkers", str(vitest_workers).strip()])
    cmd.extend(["--reporter=dot", "--reporter=json", f"--outputFile.json={json_out}"])
    return cmd


def _build_vitest_related_cmd(
    json_out: Path,
    related_inputs: list[str],
    vitest_workers: str | None = "50%",
) -> list[str]:
    cmd = ["npx", "vitest", "related", *related_inputs, "--run", "--passWithNoTests"]
    if vitest_workers is not None and str(vitest_workers).strip():
        cmd.extend(["--maxWorkers", str(vitest_workers).strip()])
    cmd.extend(["--reporter=dot", "--reporter=json", f"--outputFile.json={json_out}"])
    return cmd


def _format_vitest_related_label(
    test_cmd: list[str],
    related_inputs: list[str],
) -> str:
    opts = [
        a
        for a in test_cmd
        if not a.startswith("--outputFile") and a not in related_inputs and a not in ("npx", "vitest", "related")
    ]
    if len(related_inputs) <= 3:
        return " ".join(["npx", "vitest", "related", *related_inputs, *opts])
    return f"npx vitest related <{len(related_inputs)} changed files> {' '.join(opts)}".strip()


def _format_check_cmd(comp_dir: Path, changed_rel_files: list[str]) -> list[str] | None:
    """Check only the files of this diff, so that older unformatted files do not fail the job."""
    try:
        package = json.loads((comp_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if "prettier" not in str((package.get("scripts") or {}).get("format:check", "")):
        return None
    files = [f for f in changed_rel_files if (comp_dir / f).is_file()]
    return ["npx", "prettier", "--check", "--ignore-unknown", *files] if files else None


def _run_py_ts_component_suite(
    component: str,
    comp_dir: Path,
    tmp_dir: Path,
    pytest_workers: str | None = None,
    vitest_workers: str | None = "50%",
    timeout: int = 900,
    pre_check_timeout: int | None = None,
    log_file: Path | None = None,
    scope: str = "full",
    changed_rel_files: list[str] | None = None,
    always_include: list[str] | None = None,
    affected_max_depth: int = 2,
) -> dict[str, Any]:
    pre_checks: list[dict[str, Any]] = []
    pre_timeout = min(int(pre_check_timeout or 360), timeout)
    eff_scope = "affected" if str(scope or "full").strip().lower() == "affected" else "full"

    if component == "frontend":
        frontend_checks = [
            ("lint", ["npm", "run", "lint"]),
            ("type-check", ["npm", "run", "type-check"]),
        ]
        format_cmd = _format_check_cmd(comp_dir, changed_rel_files or [])
        if format_cmd:
            frontend_checks.append(("format", format_cmd))
        for label, cmd in frontend_checks:
            proc = runner.run_cmd(cmd, comp_dir, timeout=pre_timeout, log_file=log_file)
            pre_checks.append(
                {
                    "name": label,
                    "command": " ".join(cmd),
                    "exit_code": proc.returncode,
                    "timed_out": proc.timed_out,
                    "output": proc.stdout.strip()[-2000:] if proc.returncode != 0 else "",
                }
            )
        json_out = tmp_dir / "frontend-vitest.json"
        affected_info: dict[str, Any] | None = None
        if eff_scope == "affected":
            affected_info = discover_affected_vitest_targets(
                comp_dir,
                changed_rel_files or [],
                always_include=always_include,
            )
            rel_inputs = list(affected_info.get("related_inputs") or [])
            if not rel_inputs:
                return {
                    "component": component,
                    "scope": "affected",
                    "affected": affected_info,
                    "pre_checks": pre_checks,
                    "test_command": "npx vitest related (skipped: 0 related source/test files in diff)",
                    "test_exit_code": 0,
                    "timed_out": False,
                    "passed": 0,
                    "failed": 0,
                    "skipped": 0,
                    "failed_ids": [],
                    "collection_or_runtime_error": False,
                    "raw_tail": "",
                }
            test_cmd = _build_vitest_related_cmd(json_out, rel_inputs, vitest_workers=vitest_workers)
            cmd_label = _format_vitest_related_label(test_cmd, rel_inputs)
        else:
            test_cmd = _build_vitest_cmd(json_out, vitest_workers=vitest_workers)
            cmd_label = " ".join(a for a in test_cmd if not a.startswith("--outputFile"))

        proc = runner.run_cmd(test_cmd, comp_dir, timeout=timeout, log_file=log_file)
        if json_out.exists() and not proc.timed_out:
            parsed = parse_vitest_json(json_out, comp_dir)
        else:
            parsed = {
                "passed": 0,
                "failed": 0,
                "skipped": 0,
                "failed_ids": [],
                "collection_or_runtime_error": proc.returncode != 0 or proc.timed_out,
            }
        return {
            "component": component,
            "scope": eff_scope,
            "affected": affected_info,
            "pre_checks": pre_checks,
            "test_command": cmd_label,
            "test_exit_code": proc.returncode,
            "timed_out": proc.timed_out,
            **parsed,
            "raw_tail": proc.stdout.strip()[-2000:] if (parsed["collection_or_runtime_error"] or proc.timed_out) else "",
        }

    for label, cmd in (
        ("ruff-check", ["uv", "run", "ruff", "check", "."]),
        ("ruff-format", ["uv", "run", "ruff", "format", "--check", "."]),
    ):
        proc = runner.run_cmd(cmd, comp_dir, timeout=pre_timeout, log_file=log_file)
        pre_checks.append(
            {
                "name": label,
                "command": " ".join(cmd),
                "exit_code": proc.returncode,
                "timed_out": proc.timed_out,
                "output": proc.stdout.strip()[-2000:] if proc.returncode != 0 else "",
            }
        )

    affected_info = None
    py_targets: list[str] | None = None
    if eff_scope == "affected":
        affected_info = discover_affected_pytest_targets(
            comp_dir,
            changed_rel_files or [],
            always_include=always_include,
            max_depth=affected_max_depth,
        )
        py_targets = list(affected_info.get("targets") or [])
        if not py_targets:
            return {
                "component": component,
                "scope": "affected",
                "affected": affected_info,
                "pre_checks": pre_checks,
                "test_command": "uv run pytest (skipped: 0 affected test files matched)",
                "test_exit_code": 0,
                "timed_out": False,
                "passed": 0,
                "failed": 0,
                "skipped": 0,
                "failed_ids": [],
                "collection_or_runtime_error": False,
                "raw_tail": "",
            }

    junit_out = tmp_dir / f"{component}-junit.xml"
    pytest_cmd = _build_pytest_cmd(junit_out, pytest_workers=pytest_workers, targets=py_targets)
    proc = runner.run_cmd(pytest_cmd, comp_dir, timeout=timeout, log_file=log_file)
    parsed = parse_pytest_results(proc.stdout, proc.stderr, junit_out, proc.returncode)
    if proc.timed_out:
        parsed["collection_or_runtime_error"] = True
    return {
        "component": component,
        "scope": eff_scope,
        "affected": affected_info,
        "pre_checks": pre_checks,
        "test_command": _format_pytest_cmd_label(pytest_cmd, targets=py_targets),
        "test_exit_code": proc.returncode,
        "timed_out": proc.timed_out,
        **parsed,
        "raw_tail": proc.stdout.strip()[-2000:] if (parsed["collection_or_runtime_error"] or proc.timed_out) else "",
    }


def _baseline_recheck_py_ts(
    component: str,
    baseline_root: Path,
    worktree_root: Path,
    new_ids: list[str],
    tmp_dir: Path,
    vitest_workers: str | None = "50%",
    timeout: int = 900,
    log_file: Path | None = None,
) -> tuple[list[str], list[str]]:
    base_comp = baseline_root / component
    wt_comp = worktree_root / component
    if not base_comp.exists():
        return [], list(new_ids)

    if component == "frontend":
        wt_nm = wt_comp / "node_modules"
        base_nm = base_comp / "node_modules"
        if wt_nm.exists() and not base_nm.exists() and runner._files_identical(wt_comp / "package-lock.json", base_comp / "package-lock.json"):
            os.symlink(wt_nm, base_nm)
        elif not base_nm.exists():
            runner.run_cmd(["npm", "ci"], base_comp, timeout=timeout, log_file=log_file)

        target_files = sorted({tid.split(" > ", 1)[0] for tid in new_ids})
        existing_targets = [f for f in target_files if (base_comp / f).exists()]
        if not existing_targets:
            return [], list(new_ids)
        json_out = tmp_dir / "baseline-vitest.json"
        runner.run_cmd(
            _build_vitest_cmd(json_out, vitest_workers=vitest_workers, targets=existing_targets),
            base_comp,
            timeout=timeout,
            log_file=log_file,
        )
        if not json_out.exists():
            return [], list(new_ids)
        base_failed = set(parse_vitest_json(json_out, base_comp)["failed_ids"])
        pre_existing = [tid for tid in new_ids if tid in base_failed]
        regressions = [tid for tid in new_ids if tid not in base_failed]
        return pre_existing, regressions

    wt_venv = wt_comp / ".venv"
    base_venv = base_comp / ".venv"
    if wt_venv.exists() and not base_venv.exists() and runner._files_identical(wt_comp / "uv.lock", base_comp / "uv.lock"):
        os.symlink(wt_venv, base_venv)
    elif not base_venv.exists():
        runner.run_cmd(["uv", "sync"], base_comp, timeout=timeout, log_file=log_file)

    existing_nodes = [nid for nid in new_ids if (base_comp / nid.split("::", 1)[0]).exists()]
    if not existing_nodes:
        return [], list(new_ids)
    junit_out = tmp_dir / f"baseline-{component}-junit.xml"
    proc = runner.run_cmd(
        ["uv", "run", "pytest", *existing_nodes, "--tb=no", "-q", "-r", "fE", f"--junitxml={junit_out}"],
        base_comp,
        timeout=timeout,
        log_file=log_file,
    )
    base_failed = set(parse_pytest_results(proc.stdout, proc.stderr, junit_out, proc.returncode)["failed_ids"])
    pre_existing = [nid for nid in new_ids if nid in base_failed]
    regressions = [nid for nid in new_ids if nid not in base_failed]
    return pre_existing, regressions


def _render_python_ts_verify_md(
    verdict: str,
    head_sha: str,
    base: str,
    elapsed: int,
    results: list[dict[str, Any]],
    all_regressions: list[str],
    all_pre_existing: list[str],
    all_known: list[str],
    pre_check_failures: list[str],
    verify_log: Path,
    in_progress_note: str | None = None,
    scope: str = "full",
) -> str:
    lines = [
        f"VERDICT: {verdict}",
        "",
        f"Commit `{head_sha}` against `{base}` ({elapsed}s) | Scope: `{scope}`. Live log: `{verify_log}`.",
    ]
    if in_progress_note:
        lines.extend(["", in_progress_note])
    if results:
        lines.extend(["", "## Components"])
    for r in results:
        lines.append(f"### {r['component']}")
        comp_scope = r.get("scope") or scope
        aff = r.get("affected")
        if comp_scope == "affected" and isinstance(aff, dict):
            if aff.get("mode") == "vitest-related":
                rel_in = aff.get("related_inputs") or []
                lines.append(f"- Scope: `affected` (`vitest related` on {len(rel_in)} changed file(s))")
                if rel_in:
                    preview = ", ".join(f"`{p}`" for p in rel_in[:10])
                    extra = f" (+{len(rel_in) - 10} more)" if len(rel_in) > 10 else ""
                    lines.append(f"- Related inputs: {preview}{extra}")
            else:
                sel = int(aff.get("selected_count") or 0)
                tot = int(aff.get("total_test_files") or 0)
                rsn = aff.get("reasons") or {}
                lines.append(
                    f"- Scope: `affected` ({sel}/{tot} test files; "
                    f"direct={rsn.get('direct', 0)}, imports={rsn.get('import_graph', 0)}, "
                    f"stem={rsn.get('stem_match', 0)}, always={rsn.get('always_include', 0)})"
                )
                targets = aff.get("targets") or []
                if targets:
                    preview = ", ".join(f"`{t}`" for t in targets[:12])
                    extra = f" (+{len(targets) - 12} more)" if len(targets) > 12 else ""
                    lines.append(f"- Selected tests: {preview}{extra}")
        else:
            lines.append(f"- Scope: `{comp_scope}`")
        for pc in r["pre_checks"]:
            if pc.get("timed_out"):
                st = "FAIL (TIMEOUT)"
            elif pc["exit_code"] == 0:
                st = "PASS"
            else:
                st = f"FAIL (exit {pc['exit_code']})"
            lines.append(f"- `{pc['command']}` → {st}")
            if pc["output"]:
                lines.append("```\n" + pc["output"] + "\n```")
        t_suffix = " [TIMEOUT]" if r.get("timed_out") else ""
        detail = (
            f" (known: {len(r['known'])}, baseline-unlisted: {len(r['pre_existing_unlisted'])}, regressions: {len(r['regressions'])})"
            if r["failed_ids"]
            else ""
        )
        lines.append(
            f"- `{r['test_command']}` → {r['passed']} passed / {r['failed']} failed / {r['skipped']} skipped{detail}{t_suffix}"
        )
        if r["raw_tail"]:
            lines.append("```\n" + r["raw_tail"] + "\n```")

    if pre_check_failures:
        lines.extend(["", "## Check / runner errors"])
        lines.extend(f"- {err}" for err in pre_check_failures)
    if all_regressions:
        lines.extend(["", "## Regressions (MUST FIX)"])
        lines.extend(f"- `{reg}`" for reg in all_regressions)
    if all_pre_existing:
        lines.extend(["", "## Pre-existing failures (also failed on base, unlisted in known-failures.txt)"])
        lines.extend(f"- `{p}`" for p in all_pre_existing)
    if all_known:
        lines.extend(["", f"## Known failures matched ({len(all_known)})"])
        lines.extend(f"- `{k}`" for k in all_known)

    if any(r.get("timed_out") or any(pc.get("timed_out") for pc in r["pre_checks"]) for r in results) and verify_log.exists():
        tail_lines = verify_log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        lines.extend(["", "## Last 40 lines of verify.log", "```", *tail_lines, "```"])

    return "\n".join(lines) + "\n"


def run_python_ts_verify(
    root: Path,
    job_id: str,
    worktree: Path,
    base_override: str | None = None,
    components_override: list[str] | None = None,
    no_baseline: bool = False,
    pytest_workers: str | None = None,
    vitest_workers: str | None = None,
    timeout: int = 900,
    project_slug: str | None = None,
    standalone_out: Path | None = None,
    allow_uncapped_workers: bool = False,
    scope: str | None = None,
) -> dict[str, Any]:
    from factory_kit.workflow import git_diff_files, git_output, load_known_entries

    store = RepoBoardStore(root, project_slug=project_slug or resolve_project_slug(root))
    if standalone_out is None:
        store.get_job(job_id)
    policy = load_repo_policy(store.root, stack_hint="python-ts")
    verify_cfg = policy.get("verify") or {}
    base = base_override or policy["base_branch"]
    configured_components = [str(c).strip() for c in (verify_cfg.get("components") or []) if str(c).strip()] or None
    if allow_uncapped_workers and vitest_workers is not None:
        eff_vitest_workers, vitest_clamped = str(vitest_workers).strip() or "50%", False
    else:
        eff_vitest_workers, vitest_clamped = runner._resolve_capped_workers(
            vitest_workers,
            verify_cfg.get("vitest_workers"),
            default="50%",
        )
    if allow_uncapped_workers and pytest_workers is not None:
        eff_pytest_workers, pytest_clamped = str(pytest_workers).strip() or None, False
    else:
        eff_pytest_workers, pytest_clamped = runner._resolve_capped_workers(
            pytest_workers,
            verify_cfg.get("pytest_workers"),
            default=None,
        )
    sequential_components = bool(verify_cfg.get("sequential_components", True))
    eff_pre_check_timeout = int(verify_cfg["pre_check_timeout"]) if verify_cfg.get("pre_check_timeout") else None
    affected_max_depth = int(verify_cfg.get("affected_max_depth") or 2)
    wt = worktree.expanduser().resolve()
    kf_path = store.factory_dir / "known-failures.txt"

    started = time.monotonic()
    head_sha = git_output(wt, ["rev-parse", "HEAD"])
    base_sha = ""
    try:
        base_sha = git_output(wt, ["rev-parse", base])
    except subprocess.CalledProcessError:
        base_sha = ""
    effective_no_baseline = bool(no_baseline or (base_sha and base_sha == head_sha))

    job_dir = standalone_out.expanduser().resolve() if standalone_out is not None else (store.factory_dir / "jobs" / job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    verify_path = job_dir / "verify.md"
    verify_log = job_dir / "verify.log"

    changed: list[str] = []
    diff_error: str | None = None
    try:
        changed = git_diff_files(wt, f"{base}...HEAD")
    except subprocess.CalledProcessError as exc:
        diff_error = (exc.stderr or exc.stdout or str(exc)).strip()

    configured_scope = (
        "affected"
        if (scope or str(verify_cfg.get("scope") or "full")).strip().lower() == "affected"
        else "full"
    )
    needs_diff = (not components_override) or (
        configured_scope == "affected"
        or any(runner._resolve_component_scope(verify_cfg, c, scope) == "affected" for c in (components_override or []))
    )
    if diff_error and needs_diff:
        return runner.fail_verify_on_diff_error(
            store,
            job_id,
            job_dir,
            verify_path,
            verify_log,
            head_sha=head_sha,
            base=base,
            scope=configured_scope,
            started=started,
            err_msg=f"git diff '{base}...HEAD' failed (cannot detect changed components/tests): {diff_error}",
            standalone_out=standalone_out,
        )

    if components_override:
        components = [c.strip() for c in components_override if c.strip()]
    else:
        components = _detect_py_ts_components(changed, configured=configured_components)

    comp_scopes = {c: runner._resolve_component_scope(verify_cfg, c, scope) for c in components}
    unique_scopes = sorted(set(comp_scopes.values()))
    if len(unique_scopes) == 1:
        overall_scope = unique_scopes[0]
    elif unique_scopes:
        overall_scope = "mixed"
    else:
        overall_scope = configured_scope

    if not components:
        elapsed = int(time.monotonic() - started)
        atomic_write_text(
            verify_path,
            f"VERDICT: PASS\n\nVerified commit `{head_sha}` in {elapsed}s | Scope: `{overall_scope}`.\n\nNo testable component directories touched (docs/config only).\n",
        )
        summary = {
            "status": "PASS",
            "scope": overall_scope,
            "head_sha": head_sha,
            "regressions": [],
            "known_failures": 0,
            "pre_existing_unlisted": [],
            "pre_check_failures": [],
            "duration_seconds": elapsed,
        }
        runner.persist_verify_summary(store, job_id, job_dir, summary, standalone_out=standalone_out)
        return {"job_id": job_id, **summary, "verify_file": str(verify_path)}

    runnable = [c for c in components if (wt / c).exists()]
    run_parallel = (not sequential_components) and len(runnable) > 1
    comp_logs = (
        {c: job_dir / f"verify-{c}.log" for c in runnable}
        if run_parallel
        else {c: verify_log for c in runnable}
    )

    if run_parallel:
        live_logs_desc = ", ".join(f"{c}: `{comp_logs[c].name}`" for c in runnable)
        initial_note = (
            f"Started at {utc_now_iso()} (pid {os.getpid()}). "
            f"Running in parallel (scope={overall_scope}): {', '.join(runnable)} (live logs: {live_logs_desc})."
        )
    elif len(runnable) > 1:
        initial_note = (
            f"Started at {utc_now_iso()} (pid {os.getpid()}). "
            f"Running sequentially (scope={overall_scope}): {', '.join(runnable)}."
        )
    else:
        initial_note = (
            f"Started at {utc_now_iso()} (pid {os.getpid()}). "
            f"Running (scope={overall_scope}): {', '.join(runnable or components)}."
        )

    clamp_notes: list[str] = []
    if pytest_clamped:
        clamp_notes.append(
            f"[verify] clamped --pytest-workers {pytest_workers} -> {eff_pytest_workers} (factory/config.json cap)\n"
        )
    if vitest_clamped:
        clamp_notes.append(
            f"[verify] clamped --vitest-workers {vitest_workers} -> {eff_vitest_workers} (factory/config.json cap)\n"
        )
    atomic_write_text(
        verify_log,
        f"verify started at {utc_now_iso()} (pid={os.getpid()}) commit={head_sha} scope={overall_scope} components={','.join(components)}\n"
        + "".join(clamp_notes),
    )
    atomic_write_text(
        verify_path,
        _render_python_ts_verify_md(
            verdict="RUNNING",
            head_sha=head_sha,
            base=base,
            elapsed=0,
            results=[],
            all_regressions=[],
            all_pre_existing=[],
            all_known=[],
            pre_check_failures=[],
            verify_log=verify_log,
            in_progress_note=initial_note,
            scope=overall_scope,
        ),
    )

    results: list[dict[str, Any]] = []
    all_known: list[str] = []
    all_pre_existing: list[str] = []
    all_regressions: list[str] = []
    pre_check_failures: list[str] = []

    with runner._verify_pid_guard(job_dir), tempfile.TemporaryDirectory(prefix=f"verify-{job_id}-") as tmp_str:
        tmp_dir = Path(tmp_str)
        pending_baseline: list[tuple[str, list[str]]] = []
        results_by_comp: dict[str, dict[str, Any]] = {}
        remaining = list(runnable)
        lock = threading.Lock()

        def record_component_result(comp: str, res: dict[str, Any]) -> None:
            known_entries = load_known_entries(kf_path, comp)
            with lock:
                for pc in res["pre_checks"]:
                    if pc.get("timed_out"):
                        pre_check_failures.append(f"{comp} {pc['name']} timed out")
                    elif pc["exit_code"] != 0:
                        pre_check_failures.append(f"{comp} {pc['name']} (exit {pc['exit_code']})")
                if res.get("timed_out"):
                    pre_check_failures.append(f"{comp} test suite timed out after {timeout}s")
                elif res["collection_or_runtime_error"]:
                    pre_check_failures.append(f"{comp} test runner exited {res['test_exit_code']} with no parsed failures")

                comp_known = [fid for fid in res["failed_ids"] if fid in known_entries]
                comp_new = [fid for fid in res["failed_ids"] if fid not in known_entries]
                res["known"] = comp_known
                res["new"] = comp_new
                res["pre_existing_unlisted"] = []
                res["regressions"] = []
                all_known.extend(f"{comp}: {k}" for k in comp_known)
                results_by_comp[comp] = res
                if comp in remaining:
                    remaining.remove(comp)

                if comp_new:
                    if effective_no_baseline:
                        res["regressions"] = comp_new
                        all_regressions.extend(f"{comp}: {r}" for r in comp_new)
                    else:
                        pending_baseline.append((comp, comp_new))

                done_list = [c for c in runnable if c in results_by_comp]
                ordered_results = [results_by_comp[c] for c in done_list]
                if len(runnable) > 1:
                    with verify_log.open("a", encoding="utf-8", errors="replace") as vfh:
                        vfh.write(
                            f"[{utc_now_iso()}] Finished {comp}: {res['passed']} passed / {res['failed']} failed / {res['skipped']} skipped\n"
                        )
                if remaining:
                    if len(runnable) > 1:
                        rem_desc = ", ".join(f"{c} (`{comp_logs[c].name}`)" for c in remaining)
                        note = f"Completed {', '.join(done_list)}. Still running: {rem_desc}..."
                    else:
                        note = f"Completed {', '.join(done_list)}. Continuing..."
                else:
                    note = f"Completed {', '.join(done_list)}. Finalizing..."

                atomic_write_text(
                    verify_path,
                    _render_python_ts_verify_md(
                        verdict="RUNNING",
                        head_sha=head_sha,
                        base=base,
                        elapsed=int(time.monotonic() - started),
                        results=ordered_results,
                        all_regressions=all_regressions,
                        all_pre_existing=all_pre_existing,
                        all_known=all_known,
                        pre_check_failures=pre_check_failures,
                        verify_log=verify_log,
                        in_progress_note=note,
                        scope=overall_scope,
                    ),
                )

        if "frontend" in runnable:
            runner._prepare_frontend_node_modules(store.root / "frontend", wt / "frontend", log_file=verify_log)

        def _comp_changed_files(comp_name: str) -> list[str]:
            prefix = f"{comp_name}/"
            return [f[len(prefix) :] for f in changed if f.startswith(prefix)]

        if not run_parallel:
            for comp in runnable:
                res = _run_py_ts_component_suite(
                    comp,
                    wt / comp,
                    tmp_dir,
                    pytest_workers=eff_pytest_workers,
                    vitest_workers=eff_vitest_workers,
                    timeout=timeout,
                    pre_check_timeout=eff_pre_check_timeout,
                    log_file=comp_logs[comp],
                    scope=comp_scopes.get(comp, overall_scope),
                    changed_rel_files=_comp_changed_files(comp),
                    always_include=runner._resolve_component_always_include(verify_cfg, comp),
                    affected_max_depth=affected_max_depth,
                )
                record_component_result(comp, res)
        else:
            for comp in runnable:
                atomic_write_text(
                    comp_logs[comp],
                    f"verify ({comp}) started at {utc_now_iso()} (pid={os.getpid()}) commit={head_sha} scope={comp_scopes.get(comp, overall_scope)}\n",
                )
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(runnable)) as executor:
                future_to_comp = {
                    executor.submit(
                        _run_py_ts_component_suite,
                        comp,
                        wt / comp,
                        tmp_dir,
                        pytest_workers=eff_pytest_workers,
                        vitest_workers=eff_vitest_workers,
                        timeout=timeout,
                        pre_check_timeout=eff_pre_check_timeout,
                        log_file=comp_logs[comp],
                        scope=comp_scopes.get(comp, overall_scope),
                        changed_rel_files=_comp_changed_files(comp),
                        always_include=runner._resolve_component_always_include(verify_cfg, comp),
                        affected_max_depth=affected_max_depth,
                    ): comp
                    for comp in runnable
                }
                for fut in concurrent.futures.as_completed(future_to_comp):
                    comp = future_to_comp[fut]
                    record_component_result(comp, fut.result())

            with verify_log.open("a", encoding="utf-8", errors="replace") as vfh:
                for comp in runnable:
                    clog = comp_logs[comp]
                    if clog.exists():
                        vfh.write(f"\n=== [COMPONENT LOG: {comp}] ({clog.name}) ===\n")
                        vfh.write(clog.read_text(encoding="utf-8", errors="replace"))

        results = [results_by_comp[c] for c in runnable if c in results_by_comp]

        if pending_baseline:
            baseline_wt = store.root / ".worktrees" / f".verify-baseline-{job_id}"
            try:
                if baseline_wt.exists():
                    subprocess.run(
                        ["git", "-C", str(store.root), "worktree", "remove", "--force", str(baseline_wt)],
                        capture_output=True,
                        text=True,
                    )
                subprocess.run(
                    ["git", "-C", str(store.root), "worktree", "add", "--detach", str(baseline_wt), base],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                for comp, comp_new in pending_baseline:
                    pre_ex, regs = _baseline_recheck_py_ts(
                        comp,
                        baseline_wt,
                        wt,
                        comp_new,
                        tmp_dir,
                        vitest_workers=eff_vitest_workers,
                        timeout=timeout,
                        log_file=verify_log,
                    )
                    target_res = next(r for r in results if r["component"] == comp)
                    target_res["pre_existing_unlisted"] = pre_ex
                    target_res["regressions"] = regs
                    all_pre_existing.extend(f"{comp}: {p}" for p in pre_ex)
                    all_regressions.extend(f"{comp}: {r}" for r in regs)
            finally:
                if baseline_wt.exists():
                    subprocess.run(
                        ["git", "-C", str(store.root), "worktree", "remove", "--force", str(baseline_wt)],
                        capture_output=True,
                        text=True,
                    )

    elapsed = int(time.monotonic() - started)
    status = "PASS" if (not pre_check_failures and not all_regressions) else "FAIL"

    atomic_write_text(
        verify_path,
        _render_python_ts_verify_md(
            verdict=status,
            head_sha=head_sha,
            base=base,
            elapsed=elapsed,
            results=results,
            all_regressions=all_regressions,
            all_pre_existing=all_pre_existing,
            all_known=all_known,
            pre_check_failures=pre_check_failures,
            verify_log=verify_log,
            scope=overall_scope,
        ),
    )

    affected_summary: dict[str, Any] = {}
    for r in results:
        if r.get("scope") == "affected" and isinstance(r.get("affected"), dict):
            aff = r["affected"]
            if aff.get("mode") == "vitest-related":
                affected_summary[r["component"]] = {
                    "mode": "vitest-related",
                    "selected_count": int(aff.get("selected_count") or 0),
                    "related_inputs": list(aff.get("related_inputs") or []),
                }
            else:
                affected_summary[r["component"]] = {
                    "mode": "affected",
                    "selected_count": int(aff.get("selected_count") or 0),
                    "total_test_files": int(aff.get("total_test_files") or 0),
                    "reasons": aff.get("reasons") or {},
                }

    summary = {
        "status": status,
        "scope": overall_scope,
        "head_sha": head_sha,
        "regressions": all_regressions,
        "known_failures": len(all_known),
        "pre_existing_unlisted": all_pre_existing,
        "pre_check_failures": pre_check_failures,
        "duration_seconds": elapsed,
    }
    if affected_summary:
        summary["affected"] = affected_summary
    runner.persist_verify_summary(store, job_id, job_dir, summary, standalone_out=standalone_out)
    return {"job_id": job_id, **summary, "verify_file": str(verify_path), "verify_log": str(verify_log)}
