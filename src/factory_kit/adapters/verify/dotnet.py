"""Deterministic verification adapter for .NET solutions (with optional frontend commands)."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from factory_kit.adapters.verify import runner
from factory_kit.adapters.verify.parsers import parse_trx_results
from factory_kit.affected import discover_affected_dotnet_tests
from factory_kit.config import load_repo_policy, resolve_project_slug, utc_now_iso
from factory_kit.ingest import RepoBoardStore, atomic_write_text


def _render_dotnet_verify_md(
    verdict: str,
    head_sha: str,
    base: str,
    elapsed: int,
    build_res: dict[str, Any] | None,
    test_results: list[dict[str, Any]],
    frontend_results: list[dict[str, Any]] | None,
    regressions: list[str],
    pre_existing_unlisted: list[str],
    known_matched: list[str],
    errors: list[str],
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
    fe_results = frontend_results or []
    if build_res or test_results or fe_results:
        lines.extend(["", "## Checks"])
    if build_res:
        b_st = (
            "FAIL (TIMEOUT)"
            if build_res.get("timed_out")
            else ("PASS" if build_res["exit_code"] == 0 else f"FAIL (exit {build_res['exit_code']})")
        )
        lines.append(f"- `{build_res['command']}` → {b_st}")
        if build_res.get("output"):
            lines.append("```\n" + build_res["output"] + "\n```")
    for test_res in test_results:
        aff = test_res.get("affected")
        if test_res.get("scope") == "affected" and isinstance(aff, dict):
            cls_list = aff.get("selected_classes") or []
            tot_files = int(aff.get("total_test_files") or 0)
            sel_files = int(aff.get("selected_test_files") or 0)
            rsn = aff.get("reasons") or {}
            cap_note = " (capped)" if aff.get("capped") else ""
            lines.append(
                f"- Scope: `affected` ({sel_files}/{tot_files} test files, {len(cls_list)} class(es){cap_note}; "
                f"direct={rsn.get('direct', 0)}, refs={rsn.get('symbol_ref', 0)}, "
                f"stem={rsn.get('stem_match', 0)}, always={rsn.get('always_include', 0)})"
            )
            if cls_list:
                preview = ", ".join(f"`{c}`" for c in cls_list[:12])
                extra = f" (+{len(cls_list) - 12} more)" if len(cls_list) > 12 else ""
                lines.append(f"- Selected classes: {preview}{extra}")
        t_suf = " [TIMEOUT]" if test_res.get("timed_out") else ""
        detail = (
            f" (known: {len(known_matched)}, baseline-unlisted: {len(pre_existing_unlisted)}, regressions: {len(regressions)})"
            if test_res.get("failed_ids")
            else ""
        )
        lines.append(
            f"- `{test_res['command']}` → {test_res['passed']} passed / {test_res['failed']} failed / {test_res['skipped']} skipped{detail}{t_suf}"
        )
        if test_res.get("raw_tail"):
            lines.append("```\n" + test_res["raw_tail"] + "\n```")
    for fe_res in fe_results:
        f_st = (
            "FAIL (TIMEOUT)"
            if fe_res.get("timed_out")
            else ("PASS" if fe_res["exit_code"] == 0 else f"FAIL (exit {fe_res['exit_code']})")
        )
        lines.append(f"- `{fe_res['command']}` → {f_st}")
        if fe_res.get("output"):
            lines.append("```\n" + fe_res["output"] + "\n```")

    if errors:
        lines.extend(["", "## Build / runner errors"])
        lines.extend(f"- {e}" for e in errors)
    if regressions:
        lines.extend(["", "## Regressions (MUST FIX)"])
        lines.extend(f"- `{r}`" for r in regressions)
    if pre_existing_unlisted:
        lines.extend(["", "## Pre-existing failures (also failed on base, unlisted in known-failures.txt)"])
        lines.extend(f"- `{p}`" for p in pre_existing_unlisted)
    if known_matched:
        lines.extend(["", f"## Known failures matched ({len(known_matched)})"])
        lines.extend(f"- `{k}`" for k in known_matched)

    timed_out_any = bool(
        (build_res and build_res.get("timed_out"))
        or any(tr.get("timed_out") for tr in test_results)
        or any(fr.get("timed_out") for fr in fe_results)
    )
    if timed_out_any and verify_log.exists():
        tail = verify_log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        lines.extend(["", "## Last 40 lines of verify.log", "```", *tail, "```"])

    return "\n".join(lines) + "\n"


def run_dotnet_verify(
    root: Path,
    job_id: str,
    worktree: Path,
    base_override: str | None = None,
    no_baseline: bool = False,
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
    policy = load_repo_policy(store.root, stack_hint="dotnet")
    verify_cfg = policy.get("verify") or {}
    base = base_override or policy["base_branch"]
    solution = str(verify_cfg.get("solution") or f"{root.name}.sln")
    eff_scope = (
        "affected"
        if str(scope or verify_cfg.get("scope") or "full").strip().lower() == "affected"
        else "full"
    )
    affected_max_classes = int(verify_cfg.get("affected_max_classes") or 80)
    raw_always = verify_cfg.get("affected_always_include")
    dotnet_always_include: list[str] = []
    if isinstance(raw_always, list):
        dotnet_always_include = [str(x).strip() for x in raw_always if str(x).strip()]
    elif isinstance(raw_always, dict):
        items = raw_always.get("dotnet") or raw_always.get("backend") or []
        if isinstance(items, list):
            dotnet_always_include = [str(x).strip() for x in items if str(x).strip()]

    test_projects_cfg = verify_cfg.get("test_projects")
    if isinstance(test_projects_cfg, list) and [str(p).strip() for p in test_projects_cfg if str(p).strip()]:
        test_projects = [str(p).strip() for p in test_projects_cfg if str(p).strip()]
    else:
        test_projects = [str(verify_cfg.get("test_project") or "tests/")]

    frontend_dir = str(verify_cfg.get("frontend_dir") or "").strip("/")
    frontend_commands = [str(c).strip() for c in (verify_cfg.get("frontend_commands") or []) if str(c).strip()]
    if allow_uncapped_workers and vitest_workers is not None:
        eff_vitest_workers, _vitest_clamped = str(vitest_workers).strip() or "50%", False
    else:
        eff_vitest_workers, _vitest_clamped = runner._resolve_capped_workers(
            vitest_workers,
            verify_cfg.get("vitest_workers"),
            default="50%",
        )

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

    if diff_error and eff_scope == "affected":
        return runner.fail_verify_on_diff_error(
            store,
            job_id,
            job_dir,
            verify_path,
            verify_log,
            head_sha=head_sha,
            base=base,
            scope=eff_scope,
            started=started,
            err_msg=f"git diff '{base}...HEAD' failed (cannot compute affected tests): {diff_error}",
            standalone_out=standalone_out,
            error_field="errors",
            heading="Build / runner errors",
        )

    docs_only = (diff_error is None) and len(changed) > 0 and all(f.endswith(".md") or f.startswith("docs/") for f in changed)

    if docs_only:
        elapsed = int(time.monotonic() - started)
        atomic_write_text(
            verify_path,
            f"VERDICT: PASS\n\nVerified commit `{head_sha}` in {elapsed}s (docs-only change; dotnet suite skipped).\n",
        )
        summary = {
            "status": "PASS",
            "scope": eff_scope,
            "head_sha": head_sha,
            "regressions": [],
            "known_failures": 0,
            "pre_existing_unlisted": [],
            "errors": [],
            "duration_seconds": elapsed,
        }
        runner.persist_verify_summary(store, job_id, job_dir, summary, standalone_out=standalone_out)
        return {"job_id": job_id, **summary, "verify_file": str(verify_path)}

    fe_prefix = f"{frontend_dir}/" if frontend_dir else ""
    non_doc_changed = [f for f in changed if not (f.endswith(".md") or f.startswith("docs/"))]
    run_frontend = bool(frontend_commands) and (
        not non_doc_changed or (bool(fe_prefix) and any(f.startswith(fe_prefix) for f in non_doc_changed))
    )
    run_dotnet = (
        (not frontend_commands)
        or (not non_doc_changed)
        or (not fe_prefix)
        or any(not f.startswith(fe_prefix) for f in non_doc_changed)
    )

    components: list[str] = []
    if run_dotnet:
        components.append("`dotnet build` and `dotnet test`")
    if run_frontend:
        components.append("frontend verify commands")

    atomic_write_text(verify_log, f"verify started at {utc_now_iso()} (pid={os.getpid()}) commit={head_sha}\n")
    atomic_write_text(
        verify_path,
        _render_dotnet_verify_md(
            "RUNNING",
            head_sha,
            base,
            0,
            None,
            [],
            [],
            [],
            [],
            [],
            [],
            verify_log,
            in_progress_note=f"Started at {utc_now_iso()} (pid {os.getpid()}). Running {' + '.join(components) or 'verify'}.",
            scope=eff_scope,
        ),
    )

    errors: list[str] = []
    known_matched: list[str] = []
    pre_existing_unlisted: list[str] = []
    regressions: list[str] = []
    build_res: dict[str, Any] | None = None
    test_results: list[dict[str, Any]] = []
    frontend_results: list[dict[str, Any]] = []

    with runner._verify_pid_guard(job_dir), tempfile.TemporaryDirectory(prefix=f"verify-{job_id}-") as tmp_str:
        tmp_dir = Path(tmp_str)
        if run_dotnet:
            build_cmd = ["dotnet", "build", solution, "--no-restore"]
            b_proc = runner.run_cmd(build_cmd, wt, timeout=min(300, timeout), log_file=verify_log)
            build_res = {
                "command": " ".join(build_cmd),
                "exit_code": b_proc.returncode,
                "timed_out": b_proc.timed_out,
                "output": b_proc.stdout.strip()[-2000:] if b_proc.returncode != 0 else "",
            }
            if b_proc.timed_out:
                errors.append(f"dotnet build timed out after {min(300, timeout)}s")
            elif b_proc.returncode != 0:
                errors.append(f"dotnet build failed (exit {b_proc.returncode})")
            else:
                atomic_write_text(
                    verify_path,
                    _render_dotnet_verify_md(
                        "RUNNING",
                        head_sha,
                        base,
                        int(time.monotonic() - started),
                        build_res,
                        [],
                        [],
                        [],
                        [],
                        [],
                        errors,
                        verify_log,
                        in_progress_note=f"Build succeeded. Running {len(test_projects)} test project(s)...",
                        scope=eff_scope,
                    ),
                )

                known_entries = load_known_entries(kf_path)
                unlisted_by_project: dict[str, list[str]] = {}
                seen_known: set[str] = set()

                for idx, test_proj in enumerate(test_projects):
                    trx_path = tmp_dir / f"results-{idx}.trx"
                    aff_dotnet: dict[str, Any] | None = None
                    filter_expr = ""
                    if eff_scope == "affected":
                        aff_dotnet = discover_affected_dotnet_tests(
                            wt,
                            test_proj,
                            changed,
                            always_include=dotnet_always_include,
                            max_classes=affected_max_classes,
                        )
                        filter_expr = str(aff_dotnet.get("filter_expr") or "")
                        if not filter_expr:
                            test_results.append(
                                {
                                    "command": f"dotnet test {test_proj} --no-build (skipped: 0 affected test classes)",
                                    "scope": "affected",
                                    "affected": aff_dotnet,
                                    "exit_code": 0,
                                    "timed_out": False,
                                    "passed": 0,
                                    "failed": 0,
                                    "skipped": 0,
                                    "failed_ids": [],
                                    "collection_or_runtime_error": False,
                                    "raw_tail": "",
                                }
                            )
                            continue

                    test_cmd = [
                        "dotnet",
                        "test",
                        test_proj,
                        "--no-build",
                    ]
                    if filter_expr:
                        test_cmd.extend(["--filter", filter_expr])
                    test_cmd.extend(["--logger", f"trx;LogFileName={trx_path}"])
                    t_proc = runner.run_cmd(test_cmd, wt, timeout=timeout, log_file=verify_log)
                    parsed = parse_trx_results(trx_path, t_proc.returncode)
                    if t_proc.timed_out:
                        parsed["collection_or_runtime_error"] = True
                        errors.append(f"dotnet test ({test_proj}) timed out after {timeout}s")
                    elif parsed["collection_or_runtime_error"]:
                        errors.append(f"dotnet test ({test_proj}) exited {t_proc.returncode} with no parsed failed tests")

                    cmd_label = (
                        f"dotnet test {test_proj} --no-build --filter <{len(aff_dotnet['selected_classes'])} affected classes>"
                        if (aff_dotnet and filter_expr)
                        else f"dotnet test {test_proj} --no-build"
                    )
                    test_results.append(
                        {
                            "command": cmd_label,
                            "scope": eff_scope,
                            "affected": aff_dotnet,
                            "exit_code": t_proc.returncode,
                            "timed_out": t_proc.timed_out,
                            "raw_tail": t_proc.stdout.strip()[-2000:]
                            if (parsed["collection_or_runtime_error"] or t_proc.timed_out)
                            else "",
                            **parsed,
                        }
                    )

                    for fid in parsed["failed_ids"]:
                        if fid in known_entries:
                            if fid not in seen_known:
                                seen_known.add(fid)
                                known_matched.append(fid)
                        else:
                            unlisted_by_project.setdefault(test_proj, []).append(fid)

                if unlisted_by_project:
                    if effective_no_baseline:
                        for fids in unlisted_by_project.values():
                            regressions.extend(fids)
                    else:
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
                            runner.run_cmd(["dotnet", "restore", solution], baseline_wt, timeout=min(300, timeout), log_file=verify_log)
                            runner.run_cmd(
                                ["dotnet", "build", solution, "--no-restore"],
                                baseline_wt,
                                timeout=min(300, timeout),
                                log_file=verify_log,
                            )
                            for b_idx, (test_proj, proj_unlisted) in enumerate(unlisted_by_project.items()):
                                filter_terms = "|".join(f"FullyQualifiedName~{u.split('(', 1)[0]}" for u in proj_unlisted)
                                base_trx = tmp_dir / f"baseline-{b_idx}.trx"
                                runner.run_cmd(
                                    [
                                        "dotnet",
                                        "test",
                                        test_proj,
                                        "--no-build",
                                        "--filter",
                                        filter_terms,
                                        "--logger",
                                        f"trx;LogFileName={base_trx}",
                                    ],
                                    baseline_wt,
                                    timeout=timeout,
                                    log_file=verify_log,
                                )
                                base_failed = set(parse_trx_results(base_trx)["failed_ids"])
                                for u in proj_unlisted:
                                    if u in base_failed:
                                        pre_existing_unlisted.append(u)
                                    else:
                                        regressions.append(u)
                        finally:
                            if baseline_wt.exists():
                                subprocess.run(
                                    ["git", "-C", str(store.root), "worktree", "remove", "--force", str(baseline_wt)],
                                    capture_output=True,
                                    text=True,
                                )

        if run_frontend:
            if frontend_dir:
                runner._prepare_frontend_node_modules(store.root / frontend_dir, wt / frontend_dir, log_file=verify_log)
            atomic_write_text(
                verify_path,
                _render_dotnet_verify_md(
                    "RUNNING",
                    head_sha,
                    base,
                    int(time.monotonic() - started),
                    build_res,
                    test_results,
                    frontend_results,
                    regressions,
                    pre_existing_unlisted,
                    known_matched,
                    errors,
                    verify_log,
                    in_progress_note="Running frontend verify commands...",
                    scope=eff_scope,
                ),
            )
            for cmd in frontend_commands:
                run_cmd_str = runner._inject_vitest_workers(cmd, eff_vitest_workers)
                f_proc = runner.run_cmd(run_cmd_str, wt, timeout=timeout, log_file=verify_log, shell=True)
                frontend_results.append(
                    {
                        "command": run_cmd_str,
                        "exit_code": f_proc.returncode,
                        "timed_out": f_proc.timed_out,
                        "output": f_proc.stdout.strip()[-2000:] if (f_proc.returncode != 0 or f_proc.timed_out) else "",
                    }
                )
                if f_proc.timed_out:
                    errors.append(f"`{run_cmd_str}` timed out after {timeout}s")
                elif f_proc.returncode != 0:
                    errors.append(f"`{run_cmd_str}` exited {f_proc.returncode}")

    elapsed = int(time.monotonic() - started)
    status = "PASS" if (not errors and not regressions) else "FAIL"

    atomic_write_text(
        verify_path,
        _render_dotnet_verify_md(
            status,
            head_sha,
            base,
            elapsed,
            build_res,
            test_results,
            frontend_results,
            regressions,
            pre_existing_unlisted,
            known_matched,
            errors,
            verify_log,
            scope=eff_scope,
        ),
    )

    dotnet_affected_summary: dict[str, Any] = {}
    for tr in test_results:
        if tr.get("scope") == "affected" and isinstance(tr.get("affected"), dict):
            aff = tr["affected"]
            dotnet_affected_summary[tr["command"]] = {
                "selected_test_files": int(aff.get("selected_test_files") or 0),
                "total_test_files": int(aff.get("total_test_files") or 0),
                "selected_classes": len(aff.get("selected_classes") or []),
                "reasons": aff.get("reasons") or {},
            }

    summary = {
        "status": status,
        "scope": eff_scope,
        "head_sha": head_sha,
        "regressions": regressions,
        "known_failures": len(known_matched),
        "pre_existing_unlisted": pre_existing_unlisted,
        "errors": errors,
        "duration_seconds": elapsed,
    }
    if dotnet_affected_summary:
        summary["affected"] = dotnet_affected_summary
    runner.persist_verify_summary(store, job_id, job_dir, summary, standalone_out=standalone_out)
    return {"job_id": job_id, **summary, "verify_file": str(verify_path), "verify_log": str(verify_log)}
