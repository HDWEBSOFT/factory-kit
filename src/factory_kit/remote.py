"""Phase 1.5 remote execution engine via herdr-core (`hc --on <machine>`):
- Zero-WIP-push incremental Git bundle sync (local <-> remote)
- Remote warm worktree management (`git clean -fd` preserves .venv/node_modules/bin/obj)
- Remote Verify offloading (standalone `factory-kit` or zero-install shell runner fallback)
"""

from __future__ import annotations

import json
import posixpath
import re
import secrets
import shlex
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import (
    HerdrError,
    exec_remote,
    get_machine_status,
    get_terminal,
    job_terminal_name,
    kill_terminal,
    list_machines,
    read_agent_output,
    read_remote_bytes,
    read_remote_file,
    remote_path_exists,
    resolve_herdr_backend,
    spawn_worker_terminal,
    wait_terminal,
    write_remote_bytes,
    write_remote_file,
)
from factory_kit.config import (
    get_machines_config,
    load_remote_config,
    load_repo_policy,
    resolve_project_slug,
    utc_now_iso,
)
from factory_kit.ingest import RepoBoardStore, atomic_write_text
from factory_kit.verify_queue import acquire_verify_slot


class RemoteExecutionError(RuntimeError):
    """Raised when a remote machine preflight, sync, or execution step fails."""


def resolve_remote_machine(root: Path, machine_id: str) -> dict[str, Any]:
    """Merge global `[machines.<id>]` and project `remote.machines.<id>` settings."""
    clean_id = str(machine_id or "").strip()
    if not clean_id:
        raise ValueError("Machine ID cannot be empty")
    global_machines = get_machines_config()
    project_remote = load_remote_config(root)

    g_entry = global_machines.get(clean_id)
    p_entry = (project_remote.get("machines") or {}).get(clean_id)
    if p_entry is None or not str(p_entry.get("root_path") or "").strip():
        raise ValueError(
            f"Project '{root.name}' does not define remote.machines.{clean_id}.root_path in factory/config.json"
        )

    hc_machine = str((g_entry or {}).get("hc_machine") or clean_id).strip()
    fk_bin = (
        str(p_entry.get("factory_kit_bin") or "").strip()
        or str((g_entry or {}).get("factory_kit_bin") or "factory-kit").strip()
        or "factory-kit"
    )
    fallback_local = bool(
        (g_entry or {}).get("fallback_to_local", False) or project_remote.get("fallback_to_local", False)
    )
    return {
        "id": clean_id,
        "hc_machine": hc_machine,
        "root_path": str(p_entry["root_path"]).strip(),
        "warm_worktree": str(p_entry.get("warm_worktree") or ".worktrees/_verify-runner").strip(),
        "verify_max_concurrent": int((g_entry or {}).get("verify_max_concurrent") or 2),
        "dispatch_max_workers": int((g_entry or {}).get("dispatch_max_workers") or 2),
        "pytest_workers": (g_entry or {}).get("pytest_workers"),
        "vitest_workers": (g_entry or {}).get("vitest_workers"),
        "fallback_to_local": fallback_local,
        "factory_kit_bin": fk_bin,
        "global_configured": g_entry is not None,
    }


def check_remote_machine(root: Path, machine_id: str) -> dict[str, Any]:
    """Preflight check: config present, `hc` available, and remote machine online."""
    info = resolve_remote_machine(root, machine_id)
    backend = resolve_herdr_backend()
    if not backend or backend[0] != "hc":
        return {
            **info,
            "hc_ready": False,
            "online": False,
            "status": "hc_unavailable",
            "error": "herdr-core (`hc`) is unavailable or disabled",
        }
    try:
        st = get_machine_status(info["hc_machine"])
    except HerdrError as exc:
        return {
            **info,
            "hc_ready": True,
            "online": False,
            "status": "error",
            "error": str(exc),
        }
    err: str | None = None
    if not st["configured"]:
        err = f"Machine '{info['hc_machine']}' is not configured in `hc machine ls` (run `hc machine add`)"
    elif not st["online"]:
        err = f"Machine '{info['hc_machine']}' is offline (status={st['status']})"
    return {
        **info,
        "hc_ready": True,
        "online": bool(st["online"]),
        "status": st["status"],
        "error": err,
    }


def inspect_all_machines(root: Path | None = None) -> dict[str, Any]:
    """Summarize configured global machines, project mappings, and live `hc machine ls` status."""
    backend = resolve_herdr_backend()
    hc_ready = bool(backend and backend[0] == "hc")
    live_by_name: dict[str, dict[str, Any]] = {}
    hc_error: str | None = None
    if hc_ready:
        try:
            for item in list_machines():
                live_by_name[item["name"]] = item
        except HerdrError as exc:
            hc_error = str(exc)

    g_machines = get_machines_config()
    p_remote = load_remote_config(root) if root is not None else {"verify_machine": "", "machines": {}}
    p_machines = p_remote.get("machines") or {}

    all_ids = sorted(set(g_machines.keys()) | set(p_machines.keys()) | set(live_by_name.keys()))
    rows: list[dict[str, Any]] = []
    for mid in all_ids:
        g = g_machines.get(mid) or {}
        p = p_machines.get(mid) or {}
        hc_name = str(g.get("hc_machine") or mid)
        live = live_by_name.get(hc_name)
        rows.append(
            {
                "id": mid,
                "hc_machine": hc_name,
                "online": bool(live["online"]) if live else False,
                "status": live["status"] if live else ("hc_unavailable" if not hc_ready else "not_in_hc"),
                "global_configured": mid in g_machines,
                "project_root_path": p.get("root_path"),
                "verify_max_concurrent": g.get("verify_max_concurrent"),
                "pytest_workers": g.get("pytest_workers"),
                "vitest_workers": g.get("vitest_workers"),
                "fallback_to_local": bool(g.get("fallback_to_local", False)),
            }
        )
    return {
        "hc_ready": hc_ready,
        "hc_error": hc_error,
        "project_verify_machine": p_remote.get("verify_machine") or "",
        "machines": rows,
    }


# ---------------------------------------------------------------------------
# Incremental Git bundle sync (local <-> remote)
# ---------------------------------------------------------------------------


def _git_run(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _list_remote_commit_tips(
    hc_machine: str,
    remote_root: str,
    *,
    remote_wt: str | None = None,
    limit: int = 40,
) -> list[str]:
    """Query the remote repo's recent commit tips (including refs/fk-sync and warm worktree HEAD)."""
    parts: list[str] = []
    if remote_wt:
        parts.append(
            f"if [ -e {shlex.quote(remote_wt)}/.git ]; then "
            f"git -C {shlex.quote(remote_wt)} rev-parse HEAD 2>/dev/null || true; "
            "fi"
        )
    parts.append(
        f"git -C {shlex.quote(remote_root)} for-each-ref --sort=-committerdate "
        "--format='%(objectname)' refs/fk-sync refs/heads refs/remotes/origin 2>/dev/null || true"
    )
    res = exec_remote(
        hc_machine,
        ["sh", "-c", "; ".join(parts)],
        timeout=15.0,
    )
    if not res["ok"]:
        return []
    seen: set[str] = set()
    tips: list[str] = []
    for raw in (res["stdout"] or "").splitlines():
        sha = raw.strip()
        if re.fullmatch(r"[0-9a-fA-F]{40}", sha) and sha not in seen:
            seen.add(sha)
            tips.append(sha)
            if len(tips) >= limit:
                break
    return tips


def _filter_local_commits(wt: Path, shas: list[str]) -> list[str]:
    """Return subset of `shas` that exist as commits in the local repository."""
    if not shas:
        return []
    proc = subprocess.run(
        ["git", "-C", str(wt), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
        input="\n".join(shas) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    found: list[str] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[1] == "commit":
            found.append(parts[0])
    return found


def create_git_bundle(
    local_worktree: Path,
    base_ref: str,
    *,
    head_ref: str = "HEAD",
    exclude_commits: list[str] | None = None,
    force_full: bool = False,
) -> dict[str, Any]:
    """Build a minimal delta git bundle containing HEAD and (when needed) base_ref."""
    wt = local_worktree.expanduser().resolve()
    head_sha = _git_run(wt, ["rev-parse", head_ref]).stdout.strip()
    base_sha: str | None = None
    base_ref_full: str | None = None
    merge_base_sha: str | None = None
    try:
        base_sha = _git_run(wt, ["rev-parse", "--verify", f"{base_ref}^{{commit}}"]).stdout.strip()
    except subprocess.CalledProcessError:
        base_sha = None
    if base_sha:
        sym = _git_run(wt, ["rev-parse", "--symbolic-full-name", base_ref], check=False)
        if sym.returncode == 0:
            cand = sym.stdout.strip()
            if cand.startswith("refs/"):
                base_ref_full = cand
        mb = _git_run(wt, ["merge-base", base_sha, head_sha], check=False)
        if mb.returncode == 0 and mb.stdout.strip():
            merge_base_sha = mb.stdout.strip()

    common_excludes = _filter_local_commits(wt, list(exclude_commits or [])) if not force_full else []
    need_head = force_full or (head_sha not in common_excludes)
    need_base = bool(
        base_sha
        and base_ref_full
        and base_sha != head_sha
        and (force_full or (common_excludes and base_sha not in common_excludes))
    )

    if common_excludes and not need_head and (base_sha is None or base_sha in common_excludes):
        return {
            "bytes": b"",
            "size_bytes": 0,
            "head_sha": head_sha,
            "base_sha": base_sha,
            "merge_base_sha": merge_base_sha,
            "bundled_refs": [],
            "incremental": True,
            "already_present": True,
        }

    positive_refs: list[str] = []
    if need_head or not need_base:
        positive_refs.append(head_ref)
    if need_base and base_ref_full:
        positive_refs.append(base_ref_full)

    full_refs: list[str] = [head_ref]
    if base_ref_full and base_sha and base_sha != head_sha:
        full_refs.append(base_ref_full)

    bundled_refs: list[str] = []
    with tempfile.TemporaryDirectory(prefix="fk-bundle-") as tmpdir:
        bundle_path = Path(tmpdir) / "sync.bundle"
        incremental = False
        if not force_full and common_excludes:
            rev_args = [*positive_refs, *[f"^{sha}" for sha in common_excludes]]
            cnt_proc = _git_run(wt, ["rev-list", "--count", *rev_args], check=False)
            if cnt_proc.returncode == 0 and int((cnt_proc.stdout or "0").strip() or "0") > 0:
                proc = _git_run(wt, ["bundle", "create", str(bundle_path), *rev_args], check=False)
                if proc.returncode == 0 and bundle_path.exists():
                    incremental = True
                    bundled_refs = list(positive_refs)

        if not incremental and not force_full and base_sha and base_sha != head_sha and not need_base:
            # Verify there is at least one commit in base..HEAD before building incremental bundle
            cnt_proc = _git_run(wt, ["rev-list", "--count", f"{base_sha}..{head_sha}"], check=False)
            if cnt_proc.returncode == 0 and int((cnt_proc.stdout or "0").strip() or "0") > 0:
                proc = _git_run(wt, ["bundle", "create", str(bundle_path), f"{base_sha}..{head_ref}"], check=False)
                if proc.returncode == 0 and bundle_path.exists():
                    incremental = True
                    bundled_refs = [head_ref]

        if not incremental:
            _git_run(wt, ["bundle", "create", str(bundle_path), *full_refs])
            bundled_refs = list(full_refs)

        data = bundle_path.read_bytes()

    return {
        "bytes": data,
        "size_bytes": len(data),
        "head_sha": head_sha,
        "base_sha": base_sha,
        "merge_base_sha": merge_base_sha,
        "bundled_refs": bundled_refs,
        "incremental": incremental,
        "already_present": False,
    }


def _resolve_remote_worktree_path(remote_root: str, worktree_rel: str) -> str:
    if worktree_rel.startswith("/"):
        return worktree_rel
    return posixpath.normpath(posixpath.join(remote_root, worktree_rel))


def _warm_worktree_for_slot(base_rel: str, slot_index: int | None) -> str:
    clean = str(base_rel or ".worktrees/_verify-runner").rstrip("/")
    if slot_index is None or slot_index <= 0:
        return clean
    return f"{clean}-{slot_index + 1}"


def _build_bundle_fetch_refspecs(bundled_refs: list[str]) -> list[str]:
    """Map bundled refs to persistent `refs/fk-sync/*` refspecs so future syncs compute tiny deltas."""
    specs: list[str] = []
    seen: set[str] = set()
    for ref in bundled_refs:
        if ref == "HEAD":
            spec = "+HEAD:refs/fk-sync/head"
        elif ref.startswith("refs/"):
            spec = f"+{ref}:refs/fk-sync/base"
        else:
            spec = ref
        if spec not in seen:
            seen.add(spec)
            specs.append(spec)
    return specs or ["+HEAD:refs/fk-sync/head"]


def sync_worktree_to_remote(
    machine_info: dict[str, Any],
    local_worktree: Path,
    base_ref: str,
    *,
    worktree_rel: str | None = None,
    branch_name: str | None = None,
    sync_known_failures: Path | None = None,
) -> dict[str, Any]:
    """Push local worktree HEAD (and base commit) via minimal delta git bundle and update warm remote worktree."""
    hc_machine = machine_info["hc_machine"]
    remote_root = machine_info["root_path"]
    wt_rel = worktree_rel or machine_info["warm_worktree"]
    remote_wt = _resolve_remote_worktree_path(remote_root, wt_rel)
    token = secrets.token_hex(6)
    remote_bundle = f"/tmp/fk-bundle-{token}.bundle"

    remote_tips = _list_remote_commit_tips(hc_machine, remote_root, remote_wt=remote_wt)
    bundle = create_git_bundle(local_worktree, base_ref, exclude_commits=remote_tips, force_full=False)
    head_sha = bundle["head_sha"]
    base_sha = bundle["base_sha"]
    merge_base_sha = bundle.get("merge_base_sha")

    def _run_remote_checkout(
        bundle_bytes: bytes,
        *,
        already_present: bool = False,
        bundled_refs: list[str] | None = None,
    ) -> dict[str, Any]:
        # Not FETCH_HEAD: git keeps one per worktree, and the fetch below runs in the main one.
        target_ref = head_sha
        if not already_present:
            write_remote_bytes(hc_machine, remote_bundle, bundle_bytes, timeout=90.0)
        base_branch_short = base_ref.split("/", 1)[1] if base_ref.startswith("origin/") else base_ref
        checkout_stmt = (
            f"git -C {shlex.quote(remote_wt)} checkout -B {shlex.quote(branch_name)} {target_ref}"
            if branch_name
            else f"git -C {shlex.quote(remote_wt)} checkout --detach {target_ref}"
        )
        add_wt_stmt = (
            f"git -C {shlex.quote(remote_root)} worktree add -B {shlex.quote(branch_name)} {shlex.quote(remote_wt)} {target_ref}"
            if branch_name
            else f"git -C {shlex.quote(remote_root)} worktree add --detach {shlex.quote(remote_wt)} {target_ref}"
        )
        fetch_stmt = ""
        if not already_present:
            refspecs = _build_bundle_fetch_refspecs(list(bundled_refs or ["HEAD"]))
            refs_arg = " ".join(shlex.quote(r) for r in refspecs)
            fetch_stmt = (
                f"git -C {shlex.quote(remote_root)} fetch --no-tags --quiet {shlex.quote(remote_bundle)} {refs_arg}; "
            )
        ensure_base_stmt = ""
        if base_sha:
            ensure_base_stmt = (
                f"if ! git -C {shlex.quote(remote_root)} cat-file -e {shlex.quote(base_sha)}^{{commit}} 2>/dev/null; then "
                f"git -C {shlex.quote(remote_root)} fetch --quiet origin {shlex.quote(base_branch_short)} 2>/dev/null || true; "
                "fi; "
            )

        script = (
            "set -e; "
            f"{fetch_stmt}"
            f"{ensure_base_stmt}"
            f"if [ -e {shlex.quote(remote_wt)}/.git ]; then "
            f"  git -C {shlex.quote(remote_wt)} reset --hard --quiet; "
            f"  git -C {shlex.quote(remote_wt)} clean -fd -q; "
            f"  {checkout_stmt} --quiet; "
            "else "
            f"  mkdir -p {shlex.quote(posixpath.dirname(remote_wt))}; "
            f"  {add_wt_stmt}; "
            "fi; "
            f"git -C {shlex.quote(remote_wt)} rev-parse HEAD"
        )
        return exec_remote(hc_machine, ["sh", "-c", script], cwd=remote_root, timeout=120.0)

    try:
        res = _run_remote_checkout(
            bundle["bytes"],
            already_present=bool(bundle.get("already_present")),
            bundled_refs=bundle.get("bundled_refs"),
        )
        if not res["ok"] and bundle["incremental"]:
            # Fallback to full HEAD+base bundle (streamed in 2 MiB chunks) if delta prerequisites are missing
            full_bundle = create_git_bundle(local_worktree, base_ref, force_full=True)
            res = _run_remote_checkout(
                full_bundle["bytes"],
                already_present=False,
                bundled_refs=full_bundle.get("bundled_refs"),
            )
            bundle = full_bundle
        if not res["ok"]:
            raise RemoteExecutionError(
                f"Failed to sync worktree to {hc_machine}:{remote_wt}: {res['stderr'].strip() or res['stdout'].strip()}"
            )
        remote_head = (res["stdout"].strip().splitlines() or [""])[-1].strip()
        if remote_head and remote_head != head_sha:
            raise RemoteExecutionError(
                f"Remote HEAD mismatch after bundle sync on {hc_machine}: expected {head_sha}, got {remote_head}"
            )
    finally:
        exec_remote(hc_machine, ["rm", "-f", remote_bundle], timeout=15.0)

    # Confirm the base commit is actually present on remote; fall back to merge-base if base was an unref'd local SHA
    effective_base_sha = base_sha
    if base_sha:
        chk = exec_remote(
            hc_machine,
            ["git", "-C", remote_root, "cat-file", "-e", f"{base_sha}^{{commit}}"],
            timeout=15.0,
        )
        if not chk["ok"]:
            if merge_base_sha:
                mb_chk = exec_remote(
                    hc_machine,
                    ["git", "-C", remote_root, "cat-file", "-e", f"{merge_base_sha}^{{commit}}"],
                    timeout=15.0,
                )
                if mb_chk["ok"]:
                    effective_base_sha = merge_base_sha
                else:
                    raise RemoteExecutionError(
                        f"Neither base commit {base_sha} nor merge-base {merge_base_sha} exists on remote '{hc_machine}' after sync"
                    )
            else:
                raise RemoteExecutionError(
                    f"Base commit {base_sha} is not present on remote '{hc_machine}' after sync"
                )

    if sync_known_failures and sync_known_failures.exists():
        try:
            kf_content = sync_known_failures.read_text(encoding="utf-8")
            write_remote_file(
                hc_machine,
                posixpath.join(remote_root, "factory", "known-failures.txt"),
                kf_content,
                timeout=15.0,
            )
        except (OSError, HerdrError):
            pass

    return {
        "remote_worktree": remote_wt,
        "head_sha": head_sha,
        "base_sha": effective_base_sha,
        "bundle_bytes": bundle["size_bytes"],
        "incremental": bundle["incremental"],
    }


def pull_builder_commits_from_remote(
    machine_info: dict[str, Any],
    remote_worktree: str,
    local_worktree: Path,
    prev_head_sha: str,
) -> dict[str, Any]:
    """Pull commits created by a remote builder back into local worktree via fast-forward merge."""
    hc_machine = machine_info["hc_machine"]
    wt = local_worktree.expanduser().resolve()
    head_res = exec_remote(hc_machine, ["git", "-C", remote_worktree, "rev-parse", "HEAD"], timeout=20.0)
    if not head_res["ok"]:
        raise RemoteExecutionError(
            f"Unable to read remote HEAD on {hc_machine}:{remote_worktree}: {head_res['stderr'].strip()}"
        )
    remote_head = head_res["stdout"].strip()
    if remote_head == prev_head_sha:
        return {"commits_pulled": 0, "new_head_sha": prev_head_sha}

    token = secrets.token_hex(6)
    remote_out_bundle = f"/tmp/fk-out-{token}.bundle"
    try:
        mk_res = exec_remote(
            hc_machine,
            ["git", "-C", remote_worktree, "bundle", "create", remote_out_bundle, f"{prev_head_sha}..HEAD"],
            timeout=60.0,
        )
        if not mk_res["ok"]:
            raise RemoteExecutionError(
                f"Failed to create outbound bundle on {hc_machine}: {mk_res['stderr'].strip()}"
            )
        bundle_bytes = read_remote_bytes(hc_machine, remote_out_bundle, timeout=90.0)
    finally:
        exec_remote(hc_machine, ["rm", "-f", remote_out_bundle], timeout=15.0)

    local_bundle = wt / ".git-fk-pull.bundle"
    # Store outside worktree tree so git status stays clean
    with tempfile.TemporaryDirectory(prefix="fk-pull-") as tmpdir:
        local_bundle = Path(tmpdir) / "out.bundle"
        local_bundle.write_bytes(bundle_bytes)
        _git_run(wt, ["fetch", "--quiet", str(local_bundle), "HEAD"])
        ff_proc = _git_run(wt, ["merge", "--ff-only", "FETCH_HEAD"], check=False)
        if ff_proc.returncode != 0:
            preserved = wt.parent / f".fk-remote-{token}.bundle"
            preserved.write_bytes(bundle_bytes)
            raise RemoteExecutionError(
                f"Remote commits ({remote_head[:10]}) could not fast-forward onto local worktree '{wt}'. "
                f"Preserved bundle at {preserved}: {ff_proc.stderr.strip()}"
            )

    new_local_head = _git_run(wt, ["rev-parse", "HEAD"]).stdout.strip()
    cnt_proc = _git_run(wt, ["rev-list", "--count", f"{prev_head_sha}..{new_local_head}"], check=False)
    commits_pulled = int((cnt_proc.stdout or "0").strip() or "0") if cnt_proc.returncode == 0 else 1
    return {"commits_pulled": commits_pulled, "new_head_sha": new_local_head}


# ---------------------------------------------------------------------------
# Remote Verify offloading (`factory-kit verify --machine <id>`)
# ---------------------------------------------------------------------------


def _build_remote_fallback_verify_script(
    *,
    remote_wt: str,
    remote_stage: str,
    head_sha: str,
    commands: list[str],
) -> str:
    log_path = posixpath.join(remote_stage, "verify.log")
    md_path = posixpath.join(remote_stage, "verify.md")
    summary_path = posixpath.join(remote_stage, "verify-summary.json")
    done_path = posixpath.join(remote_stage, "verify.done")

    cmd_blocks: list[str] = []
    for raw_cmd in commands:
        quoted_label = shlex.quote(raw_cmd)
        cmd_blocks.append(
            f'echo "=== RUN: "{quoted_label}" ===" >> {shlex.quote(log_path)}\n'
            f"if ! ({raw_cmd}) >> {shlex.quote(log_path)} 2>&1; then\n"
            f'  STATUS="FAIL"\n'
            f'  ERRORS="$ERRORS\\nCommand failed: "{quoted_label}\n'
            "fi\n"
        )
    if not cmd_blocks:
        cmd_blocks.append(f'echo "No verify commands configured; passing." >> {shlex.quote(log_path)}\n')

    return (
        "#!/bin/sh\n"
        "set -u\n"
        f"cd {shlex.quote(remote_wt)} || exit 1\n"
        f"mkdir -p {shlex.quote(remote_stage)}\n"
        f": > {shlex.quote(log_path)}\n"
        'START_TS=$(date +%s)\n'
        'STATUS="PASS"\n'
        'ERRORS=""\n'
        + "\n".join(cmd_blocks)
        + 'END_TS=$(date +%s)\n'
        + 'ELAPSED=$((END_TS - START_TS))\n'
        + f'cat > {shlex.quote(md_path)} <<EOF_MD\n'
        + 'VERDICT: $STATUS\n\n'
        + f'Verified commit `{head_sha}` remotely in ${{ELAPSED}}s.\n'
        + '$ERRORS\n'
        + 'EOF_MD\n'
        + "python3 -c 'import json,sys; open(sys.argv[1],\"w\").write(json.dumps({\"status\":sys.argv[2],\"head_sha\":sys.argv[3],\"regressions\":[],\"known_failures\":0,\"pre_existing_unlisted\":[],\"errors\":[] if sys.argv[2]==\"PASS\" else [\"Remote verify failed\"],\"duration_seconds\":int(sys.argv[4])}, indent=2)+\"\\n\")' "
        + f'{shlex.quote(summary_path)} "$STATUS" {shlex.quote(head_sha)} "$ELAPSED"\n'
        + f'echo "$STATUS" > {shlex.quote(done_path)}\n'
        + '[ "$STATUS" = "PASS" ]\n'
    )


def _extract_fallback_commands(policy: dict[str, Any], pytest_workers: str | None, vitest_workers: str | None) -> list[str]:
    verify_cfg = policy.get("verify") or {}
    kind = str(verify_cfg.get("kind") or "generic")
    if kind == "generic":
        return [str(c).strip() for c in (verify_cfg.get("commands") or []) if str(c).strip()]
    if kind == "dotnet":
        cmds: list[str] = []
        solution = str(verify_cfg.get("solution") or "").strip()
        if solution:
            cmds.append(f"dotnet test {shlex.quote(solution)} --nologo")
        else:
            cmds.append("dotnet test --nologo")
        for fc in verify_cfg.get("frontend_commands") or []:
            if str(fc).strip():
                cmds.append(str(fc).strip())
        return cmds
    if kind == "node-ts":
        cmds = []
        vw = f"--maxWorkers={shlex.quote(str(vitest_workers))}" if vitest_workers else ""
        for item in verify_cfg.get("components") or []:
            if isinstance(item, dict):
                cdir = str(item.get("dir") or item.get("name") or "").strip().strip("/")
                if cdir:
                    cmds.append(f"cd {shlex.quote(cdir)} && npx vitest run {vw}".strip())
        return cmds
    if kind == "python-ts":
        cmds = []
        pw = f"-n {shlex.quote(str(pytest_workers))}" if pytest_workers else ""
        cmds.append(f"cd backend && if [ -x .venv/bin/pytest ]; then .venv/bin/pytest {pw}; else pytest {pw}; fi".strip())
        vw = f"--maxWorkers={shlex.quote(str(vitest_workers))}" if vitest_workers else ""
        cmds.append(f"cd frontend && npm test -- --run {vw}".strip())
        return cmds
    return []


def run_remote_verify(
    root: Path,
    job_id: str,
    worktree: Path,
    machine_id: str,
    *,
    base_override: str | None = None,
    no_baseline: bool = False,
    components_override: list[str] | None = None,
    pytest_workers: str | None = None,
    vitest_workers: str | None = None,
    timeout: int | None = None,
    no_queue: bool = False,
    keep_pane: bool = False,
    project_slug: str | None = None,
    on_queue_wait: Any | None = None,
    scope: str | None = None,
    standalone_out: Path | None = None,
) -> dict[str, Any]:
    """Run verification for a job (or standalone suite) on a remote machine via `hc --on <machine>`."""
    from factory_kit.workflow import sync_repo_to_db

    resolved_root = root.expanduser().resolve()
    wt = worktree.expanduser().resolve()
    slug = project_slug or resolve_project_slug(resolved_root)
    store = RepoBoardStore(resolved_root, project_slug=slug)
    if standalone_out is None:
        store.get_job(job_id)

    m_check = check_remote_machine(resolved_root, machine_id)
    if not m_check["online"]:
        raise RemoteExecutionError(m_check.get("error") or f"Remote machine '{machine_id}' is offline")

    policy = load_repo_policy(resolved_root)
    verify_cfg = policy.get("verify") or {}
    base = base_override or policy["base_branch"]
    eff_timeout = int(timeout or verify_cfg.get("timeout") or 1200)
    eff_pytest = pytest_workers if pytest_workers is not None else m_check.get("pytest_workers")
    eff_vitest = vitest_workers if vitest_workers is not None else m_check.get("vitest_workers")
    eff_scope = str(scope or verify_cfg.get("scope") or "").strip().lower() or None

    hc_machine = m_check["hc_machine"]
    remote_root = m_check["root_path"]
    fk_bin = m_check["factory_kit_bin"]

    job_dir = standalone_out.expanduser().resolve() if standalone_out is not None else (store.factory_dir / "jobs" / job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    local_verify_md = job_dir / "verify.md"
    local_verify_log = job_dir / "verify.log"

    def _run_body(slot_index: int | None = None) -> dict[str, Any]:
        started = time.monotonic()
        sync_info = sync_worktree_to_remote(
            m_check,
            wt,
            base,
            worktree_rel=_warm_worktree_for_slot(m_check["warm_worktree"], slot_index),
            sync_known_failures=store.factory_dir / "known-failures.txt",
        )
        remote_wt = sync_info["remote_worktree"]
        head_sha = sync_info["head_sha"]
        eff_remote_base = sync_info.get("base_sha") or base

        token = secrets.token_hex(5)
        remote_stage = f"/tmp/fk-verify-{slug}-{job_id}-{token}"
        remote_done = posixpath.join(remote_stage, "verify.done")
        remote_md = posixpath.join(remote_stage, "verify.md")
        remote_log = posixpath.join(remote_stage, "verify.log")
        remote_summary = posixpath.join(remote_stage, "verify-summary.json")

        # Detect whether `factory-kit` is installed on the remote machine
        fk_probe = exec_remote(
            hc_machine,
            ["sh", "-c", f"command -v {shlex.quote(fk_bin)} >/dev/null 2>&1"],
            timeout=15.0,
        )
        use_remote_fk = bool(fk_probe["ok"])

        if use_remote_fk:
            fk_cmd = [
                fk_bin,
                "--root",
                remote_root,
                "verify",
                job_id,
                "--worktree",
                remote_wt,
                "--standalone-out",
                remote_stage,
                "--no-queue",
                "--local",
                "--uncapped-workers",
                "--base",
                eff_remote_base,
                "--timeout",
                str(eff_timeout),
            ]
            if no_baseline:
                fk_cmd.append("--no-baseline")
            if eff_scope:
                fk_cmd.extend(["--scope", eff_scope])
            if components_override:
                fk_cmd.extend(["--components", ",".join(components_override)])
            if eff_pytest is not None:
                fk_cmd.extend(["--pytest-workers", str(eff_pytest)])
            if eff_vitest is not None:
                fk_cmd.extend(["--vitest-workers", str(eff_vitest)])
            runner_sh = (
                "#!/bin/sh\n"
                f"mkdir -p {shlex.quote(remote_stage)}\n"
                f"{' '.join(shlex.quote(a) for a in fk_cmd)}\n"
                "RC=$?\n"
                f'echo "$RC" > {shlex.quote(remote_done)}\n'
                "exit $RC\n"
            )
        else:
            fallback_cmds = _extract_fallback_commands(policy, eff_pytest, eff_vitest)
            runner_sh = _build_remote_fallback_verify_script(
                remote_wt=remote_wt,
                remote_stage=remote_stage,
                head_sha=head_sha,
                commands=fallback_cmds,
            )

        remote_script = posixpath.join(remote_stage, "run-verify.sh")
        write_remote_file(hc_machine, remote_script, runner_sh, timeout=20.0)

        term_name = job_terminal_name("fkv", job_id, token)
        terminal_addr: str | None = None
        timed_out = False

        try:
            spawned = spawn_worker_terminal(
                name=term_name,
                cwd=remote_root,
                argv=["sh", remote_script],
                machine=hc_machine,
                labels={
                    "factory_project": slug,
                    "factory_job": job_id,
                    "factory_stage": "verify",
                    "factory_machine": machine_id,
                },
                show_tab=False,
            )
            terminal_addr = str(spawned["address"])

            deadline = time.monotonic() + eff_timeout + 60.0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                wait_res = wait_terminal(terminal_addr, timeout=min(60.0, max(5.0, remaining)))
                try:
                    info = get_terminal(terminal_addr, timeout=5.0)
                    t_state = str(info.get("state") or wait_res.get("state") or "live").lower()
                except HerdrError:
                    t_state = str(wait_res.get("state") or "live").lower()

                if t_state == "finished" or remote_path_exists(hc_machine, remote_done, timeout=10.0):
                    break

            elapsed = max(0, int(round(time.monotonic() - started)))

            # Pull verify.md, verify.log, and verify-summary.json back to local JOB/
            pulled_md = ""
            try:
                pulled_md = read_remote_file(hc_machine, remote_md, timeout=30.0)
            except HerdrError:
                pulled_md = ""

            pulled_log = ""
            try:
                pulled_log = read_remote_file(hc_machine, remote_log, timeout=45.0)
            except HerdrError:
                if terminal_addr:
                    try:
                        pulled_log = str(read_agent_output(terminal_addr, lines=400).get("text") or "")
                    except HerdrError:
                        pulled_log = ""

            if pulled_log:
                atomic_write_text(local_verify_log, pulled_log)

            summary: dict[str, Any] = {
                "status": "FAIL" if timed_out else "PASS",
                "head_sha": head_sha,
                "regressions": [],
                "known_failures": 0,
                "pre_existing_unlisted": [],
                "errors": [f"Remote verify on '{machine_id}' timed out after {eff_timeout}s"] if timed_out else [],
                "duration_seconds": elapsed,
                "machine": machine_id,
                "remote_runner": "factory-kit" if use_remote_fk else "shell-fallback",
            }
            try:
                raw_sum = read_remote_file(hc_machine, remote_summary, timeout=20.0)
                parsed_sum = json.loads(raw_sum)
                if isinstance(parsed_sum, dict):
                    summary.update(parsed_sum)
                    summary["machine"] = machine_id
                    summary["remote_runner"] = "factory-kit" if use_remote_fk else "shell-fallback"
                    if timed_out:
                        summary["status"] = "FAIL"
                        summary.setdefault("errors", []).append(f"Remote verify timed out after {eff_timeout}s")
            except (HerdrError, json.JSONDecodeError):
                if pulled_md:
                    first = pulled_md.strip().splitlines()[0].upper() if pulled_md.strip() else ""
                    summary["status"] = "PASS" if ("VERDICT: PASS" in first and not timed_out) else "FAIL"
                else:
                    summary["status"] = "FAIL"
                    if not summary["errors"]:
                        summary["errors"] = [f"Remote verify on '{machine_id}' did not produce verify.md"]

            if pulled_md:
                atomic_write_text(local_verify_md, pulled_md)
            else:
                err_lines = "\n".join(f"- {e}" for e in summary.get("errors") or [])
                atomic_write_text(
                    local_verify_md,
                    f"VERDICT: {summary['status']}\n\nRemote verify on `{machine_id}` (`{head_sha}`) in {elapsed}s.\n\n{err_lines}\n",
                )

            if standalone_out is not None:
                atomic_write_text(job_dir / "verify-summary.json", json.dumps(summary, indent=2) + "\n")
            else:
                store.update_job(job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
                store.emit_event(job_id, "verify.completed", summary)
                sync_repo_to_db(resolved_root)

            return {
                "job_id": job_id,
                **summary,
                "verify_file": str(local_verify_md),
                "verify_log": str(local_verify_log),
            }
        finally:
            if terminal_addr and not keep_pane:
                kill_terminal(terminal_addr, remove=True, best_effort=True)
            exec_remote(hc_machine, ["rm", "-rf", remote_stage], timeout=15.0)

    if no_queue:
        return _run_body(None)

    with acquire_verify_slot(
        slug,
        job_id,
        wt,
        machine=machine_id,
        max_concurrent=m_check["verify_max_concurrent"],
        on_wait=on_queue_wait,
    ) as slot_index:
        return _run_body(slot_index)
