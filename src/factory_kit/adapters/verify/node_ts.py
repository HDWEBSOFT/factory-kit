"""Deterministic verification adapter for Node/TypeScript Vitest monorepos (`kind: "node-ts"`)."""

from __future__ import annotations

import fnmatch
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from factory_kit.adapters.verify import runner
from factory_kit.adapters.verify.parsers import parse_vitest_json
from factory_kit.adapters.verify.python_ts import _render_python_ts_verify_md
from factory_kit.affected import discover_affected_js_tests
from factory_kit.config import load_repo_policy, resolve_project_slug, utc_now_iso
from factory_kit.ingest import RepoBoardStore, atomic_write_text


def _matches_any_glob(path_posix: str, globs: list[str]) -> bool:
    for pat in globs:
        clean = str(pat).strip()
        if not clean:
            continue
        if clean.endswith("/**"):
            prefix = clean[:-3].rstrip("/") + "/"
            if path_posix.startswith(prefix):
                return True
        if fnmatch.fnmatch(path_posix, clean):
            return True
    return False


def _normalize_node_ts_components(verify_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    raw = verify_cfg.get("components")
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, str) and item.strip():
            name = item.strip()
            out.append(
                {
                    "name": name,
                    "dir": name,
                    "env": {},
                    "pre_checks": [],
                    "exclude_globs": [],
                    "watch_globs": [f"{name}/**"],
                    "package_map": {},
                    "config_file": None,
                }
            )
        elif isinstance(item, dict):
            name = str(item.get("name") or item.get("dir") or "").strip()
            comp_dir = str(item.get("dir") or name).strip().strip("/")
            if not name or not comp_dir:
                continue
            watch_globs = [str(g).strip() for g in (item.get("watch_globs") or [f"{comp_dir}/**"]) if str(g).strip()]
            out.append(
                {
                    "name": name,
                    "dir": comp_dir,
                    "env": dict(item.get("env") or {}) if isinstance(item.get("env"), dict) else {},
                    "pre_checks": list(item.get("pre_checks") or []),
                    "exclude_globs": [str(g).strip() for g in (item.get("exclude_globs") or []) if str(g).strip()],
                    "watch_globs": watch_globs,
                    "package_map": dict(item.get("package_map") or {}) if isinstance(item.get("package_map"), dict) else {},
                    "config_file": str(item.get("config_file") or "").strip() or None,
                }
            )
    return out


def _run_node_ts_component(
    comp_spec: dict[str, Any],
    root: Path,
    wt: Path,
    changed: list[str],
    tmp_dir: Path,
    *,
    scope: str,
    vitest_workers: str | None,
    always_include: list[str],
    affected_max_depth: int,
    affected_max_indirect: int,
    timeout: int,
    pre_timeout: int,
    log_file: Path | None,
) -> dict[str, Any]:
    comp_name = comp_spec["name"]
    comp_rel = comp_spec["dir"]
    comp_dir = wt / comp_rel
    comp_env = comp_spec.get("env") or None
    config_file = comp_spec.get("config_file")

    runner._prepare_frontend_node_modules(root / comp_rel, comp_dir, log_file=log_file)
    runner._copy_env_file_if_missing(root / comp_rel, comp_dir)

    pre_checks: list[dict[str, Any]] = []
    for idx, raw_pc in enumerate(comp_spec.get("pre_checks") or []):
        if isinstance(raw_pc, list) and raw_pc:
            cmd_list = [str(x) for x in raw_pc]
            label = " ".join(cmd_list)
            proc = runner.run_cmd(cmd_list, comp_dir, timeout=pre_timeout, log_file=log_file, env=comp_env)
        elif isinstance(raw_pc, str) and raw_pc.strip():
            label = raw_pc.strip()
            proc = runner.run_cmd(label, comp_dir, timeout=pre_timeout, log_file=log_file, shell=True, env=comp_env)
        else:
            continue
        pre_checks.append(
            {
                "name": f"check-{idx + 1}" if len(label) > 30 else label,
                "command": label,
                "exit_code": proc.returncode,
                "timed_out": proc.timed_out,
                "output": proc.stdout.strip()[-2000:] if (proc.returncode != 0 or proc.timed_out) else "",
            }
        )

    eff_scope = "affected" if scope == "affected" else "full"
    affected_info: dict[str, Any] | None = None
    targets: list[str] | None = None

    if eff_scope == "affected":
        prefix = f"{comp_rel}/"
        comp_changed = [f[len(prefix) :] for f in changed if f.startswith(prefix)]
        ext_tokens: list[str] = []
        for pkg_prefix, pkg_name in (comp_spec.get("package_map") or {}).items():
            clean_pref = str(pkg_prefix).strip().lstrip("./")
            if clean_pref and any(f.startswith(clean_pref) for f in changed):
                ext_tokens.append(str(pkg_name).strip())

        affected_info = discover_affected_js_tests(
            comp_dir,
            comp_changed,
            external_package_tokens=ext_tokens,
            exclude_globs=comp_spec.get("exclude_globs") or [],
            always_include=always_include,
            max_depth=affected_max_depth,
            max_indirect=affected_max_indirect,
        )
        targets = list(affected_info.get("targets") or [])
        if not targets:
            return {
                "component": comp_name,
                "scope": "affected",
                "affected": affected_info,
                "pre_checks": pre_checks,
                "test_command": "npx vitest run (skipped: 0 affected test files matched)",
                "test_exit_code": 0,
                "timed_out": False,
                "passed": 0,
                "failed": 0,
                "skipped": 0,
                "failed_ids": [],
                "collection_or_runtime_error": False,
                "raw_tail": "",
            }

    json_out = tmp_dir / f"{comp_name}-vitest.json"
    test_cmd = ["npx", "vitest", "run"]
    if config_file:
        test_cmd.extend(["-c", config_file])
    if targets:
        test_cmd.extend(targets)
    if vitest_workers is not None and str(vitest_workers).strip():
        test_cmd.extend(["--maxWorkers", str(vitest_workers).strip()])
    test_cmd.extend(["--reporter=dot", "--reporter=json", f"--outputFile.json={json_out}"])

    proc = runner.run_cmd(test_cmd, comp_dir, timeout=timeout, log_file=log_file, env=comp_env)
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

    if targets and len(targets) > 4:
        cfg_part = f" -c {config_file}" if config_file else ""
        w_part = f" --maxWorkers {vitest_workers}" if vitest_workers else ""
        cmd_label = f"npx vitest run{cfg_part} <{len(targets)} affected test files>{w_part}"
    else:
        cmd_label = " ".join(a for a in test_cmd if not a.startswith("--outputFile"))

    return {
        "component": comp_name,
        "scope": eff_scope,
        "affected": affected_info,
        "pre_checks": pre_checks,
        "test_command": cmd_label,
        "test_exit_code": proc.returncode,
        "timed_out": proc.timed_out,
        **parsed,
        "raw_tail": proc.stdout.strip()[-2000:] if (parsed["collection_or_runtime_error"] or proc.timed_out) else "",
    }


def run_node_ts_verify(
    root: Path,
    job_id: str,
    worktree: Path,
    base_override: str | None = None,
    components_override: list[str] | None = None,
    no_baseline: bool = False,
    vitest_workers: str | None = None,
    timeout: int = 900,
    project_slug: str | None = None,
    standalone_out: Path | None = None,
    allow_uncapped_workers: bool = False,
    scope: str | None = None,
) -> dict[str, Any]:
    """Deterministic verifier for Node/TypeScript Vitest monorepos (e.g. eChat)."""
    from factory_kit.workflow import git_diff_files, git_output, load_known_entries

    store = RepoBoardStore(root, project_slug=project_slug or resolve_project_slug(root))
    if standalone_out is None:
        store.get_job(job_id)
    policy = load_repo_policy(store.root)
    verify_cfg = policy.get("verify") or {}
    base = base_override or policy["base_branch"]
    comp_specs = _normalize_node_ts_components(verify_cfg)
    comp_by_name = {c["name"]: c for c in comp_specs}

    if allow_uncapped_workers and vitest_workers is not None:
        eff_vitest_workers, vitest_clamped = str(vitest_workers).strip() or "50%", False
    else:
        eff_vitest_workers, vitest_clamped = runner._resolve_capped_workers(
            vitest_workers,
            verify_cfg.get("vitest_workers"),
            default="50%",
        )

    eff_pre_timeout = min(int(verify_cfg.get("pre_check_timeout") or 360), timeout)
    affected_max_depth = int(verify_cfg.get("affected_max_depth") or 2)
    affected_max_indirect = int(verify_cfg.get("affected_max_indirect") or 80)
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
            err_msg=f"git diff '{base}...HEAD' failed (cannot detect changed workspaces/tests): {diff_error}",
            standalone_out=standalone_out,
        )

    non_doc_changed = [f for f in changed if not (f.endswith(".md") or f.startswith(("docs/", "factory/")))]

    if components_override:
        selected_names = [c.strip() for c in components_override if c.strip() in comp_by_name]
    else:
        selected_names = [
            c["name"]
            for c in comp_specs
            if any(_matches_any_glob(f, c["watch_globs"]) for f in non_doc_changed)
        ]

    comp_scopes = {name: runner._resolve_component_scope(verify_cfg, name, scope) for name in selected_names}
    unique_scopes = sorted(set(comp_scopes.values()))
    if len(unique_scopes) == 1:
        overall_scope = unique_scopes[0]
    elif unique_scopes:
        overall_scope = "mixed"
    else:
        overall_scope = configured_scope

    if not selected_names:
        elapsed = int(time.monotonic() - started)
        atomic_write_text(
            verify_path,
            f"VERDICT: PASS\n\nVerified commit `{head_sha}` in {elapsed}s | Scope: `{overall_scope}`.\n\nNo testable workspace components touched (docs/config only).\n",
        )
        summary: dict[str, Any] = {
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

    runnable = [name for name in selected_names if (wt / comp_by_name[name]["dir"]).exists()]
    clamp_note = (
        f"[verify] clamped --vitest-workers {vitest_workers} -> {eff_vitest_workers} (factory/config.json cap)\n"
        if vitest_clamped
        else ""
    )
    atomic_write_text(
        verify_log,
        f"verify started at {utc_now_iso()} (pid={os.getpid()}) commit={head_sha} scope={overall_scope} components={','.join(runnable)}\n"
        + clamp_note,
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
            in_progress_note=f"Started at {utc_now_iso()} (pid {os.getpid()}). Running (scope={overall_scope}): {', '.join(runnable)}.",
            scope=overall_scope,
        ),
    )

    runner._prepare_frontend_node_modules(store.root, wt, log_file=verify_log)
    runner._copy_env_file_if_missing(store.root, wt)

    results: list[dict[str, Any]] = []
    all_known: list[str] = []
    all_pre_existing: list[str] = []
    all_regressions: list[str] = []
    pre_check_failures: list[str] = []
    pending_baseline: list[tuple[str, list[str]]] = []

    with runner._verify_pid_guard(job_dir), tempfile.TemporaryDirectory(prefix=f"verify-{job_id}-") as tmp_str:
        tmp_dir = Path(tmp_str)
        for comp_name in runnable:
            comp_spec = comp_by_name[comp_name]
            res = _run_node_ts_component(
                comp_spec,
                store.root,
                wt,
                changed,
                tmp_dir,
                scope=comp_scopes.get(comp_name, overall_scope),
                vitest_workers=eff_vitest_workers,
                always_include=runner._resolve_component_always_include(verify_cfg, comp_name),
                affected_max_depth=affected_max_depth,
                affected_max_indirect=affected_max_indirect,
                timeout=timeout,
                pre_timeout=eff_pre_timeout,
                log_file=verify_log,
            )
            known_entries = load_known_entries(kf_path, comp_name)
            for pc in res["pre_checks"]:
                if pc.get("timed_out"):
                    pre_check_failures.append(f"{comp_name} {pc['name']} timed out")
                elif pc["exit_code"] != 0:
                    pre_check_failures.append(f"{comp_name} {pc['name']} (exit {pc['exit_code']})")
            if res.get("timed_out"):
                pre_check_failures.append(f"{comp_name} test suite timed out after {timeout}s")
            elif res["collection_or_runtime_error"]:
                pre_check_failures.append(f"{comp_name} test runner exited {res['test_exit_code']} with no parsed failures")

            comp_known = [fid for fid in res["failed_ids"] if fid in known_entries]
            comp_new = [fid for fid in res["failed_ids"] if fid not in known_entries]
            res["known"] = comp_known
            res["new"] = comp_new
            res["pre_existing_unlisted"] = []
            res["regressions"] = []
            all_known.extend(f"{comp_name}: {k}" for k in comp_known)
            results.append(res)

            if comp_new:
                if effective_no_baseline:
                    res["regressions"] = comp_new
                    all_regressions.extend(f"{comp_name}: {r}" for r in comp_new)
                else:
                    pending_baseline.append((comp_name, comp_new))

            atomic_write_text(
                verify_path,
                _render_python_ts_verify_md(
                    verdict="RUNNING",
                    head_sha=head_sha,
                    base=base,
                    elapsed=int(time.monotonic() - started),
                    results=results,
                    all_regressions=all_regressions,
                    all_pre_existing=all_pre_existing,
                    all_known=all_known,
                    pre_check_failures=pre_check_failures,
                    verify_log=verify_log,
                    in_progress_note=f"Completed {comp_name}. Continuing...",
                    scope=overall_scope,
                ),
            )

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
                runner._prepare_frontend_node_modules(store.root, baseline_wt, log_file=verify_log)
                runner._copy_env_file_if_missing(store.root, baseline_wt)
                for comp_name, comp_new in pending_baseline:
                    comp_spec = comp_by_name[comp_name]
                    comp_rel = comp_spec["dir"]
                    base_comp = baseline_wt / comp_rel
                    if not base_comp.exists():
                        pre_ex, regs = [], list(comp_new)
                    else:
                        runner._prepare_frontend_node_modules(store.root / comp_rel, base_comp, log_file=verify_log)
                        runner._copy_env_file_if_missing(store.root / comp_rel, base_comp)
                        target_files = sorted({tid.split(" > ", 1)[0] for tid in comp_new})
                        existing_targets = [f for f in target_files if (base_comp / f).exists()]
                        if not existing_targets:
                            pre_ex, regs = [], list(comp_new)
                        else:
                            b_json = tmp_dir / f"baseline-{comp_name}-vitest.json"
                            b_cmd = ["npx", "vitest", "run"]
                            if comp_spec.get("config_file"):
                                b_cmd.extend(["-c", comp_spec["config_file"]])
                            b_cmd.extend(existing_targets)
                            if eff_vitest_workers:
                                b_cmd.extend(["--maxWorkers", str(eff_vitest_workers)])
                            b_cmd.extend(["--reporter=dot", "--reporter=json", f"--outputFile.json={b_json}"])
                            runner.run_cmd(b_cmd, base_comp, timeout=timeout, log_file=verify_log, env=comp_spec.get("env") or None)
                            base_failed = set(parse_vitest_json(b_json, base_comp)["failed_ids"]) if b_json.exists() else set()
                            pre_ex = [tid for tid in comp_new if tid in base_failed]
                            regs = [tid for tid in comp_new if tid not in base_failed]
                    target_res = next(r for r in results if r["component"] == comp_name)
                    target_res["pre_existing_unlisted"] = pre_ex
                    target_res["regressions"] = regs
                    all_pre_existing.extend(f"{comp_name}: {p}" for p in pre_ex)
                    all_regressions.extend(f"{comp_name}: {r}" for r in regs)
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
