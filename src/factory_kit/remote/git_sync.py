"""Incremental Git bundle sync and warm worktree management between local and remote machines."""

from __future__ import annotations

import posixpath
import re
import secrets
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import (
    HerdrError,
    exec_remote,
    read_remote_bytes,
    write_remote_bytes,
    write_remote_file,
)
from factory_kit.remote.machines import RemoteExecutionError, _pkg_attr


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
    res = _pkg_attr("exec_remote", exec_remote)(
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
    run_remote = _pkg_attr("exec_remote", exec_remote)
    write_bytes = _pkg_attr("write_remote_bytes", write_remote_bytes)
    write_file = _pkg_attr("write_remote_file", write_remote_file)
    mk_bundle = _pkg_attr("create_git_bundle", create_git_bundle)

    hc_machine = machine_info["hc_machine"]
    remote_root = machine_info["root_path"]
    wt_rel = worktree_rel or machine_info["warm_worktree"]
    remote_wt = _resolve_remote_worktree_path(remote_root, wt_rel)
    token = secrets.token_hex(6)
    remote_bundle = f"/tmp/fk-bundle-{token}.bundle"

    remote_tips = _list_remote_commit_tips(hc_machine, remote_root, remote_wt=remote_wt)
    bundle = mk_bundle(local_worktree, base_ref, exclude_commits=remote_tips, force_full=False)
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
            write_bytes(hc_machine, remote_bundle, bundle_bytes, timeout=90.0)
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
        return run_remote(hc_machine, ["sh", "-c", script], cwd=remote_root, timeout=120.0)

    try:
        res = _run_remote_checkout(
            bundle["bytes"],
            already_present=bool(bundle.get("already_present")),
            bundled_refs=bundle.get("bundled_refs"),
        )
        if not res["ok"] and bundle["incremental"]:
            # Fallback to full HEAD+base bundle (streamed in 2 MiB chunks) if delta prerequisites are missing
            full_bundle = mk_bundle(local_worktree, base_ref, force_full=True)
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
        run_remote(hc_machine, ["rm", "-f", remote_bundle], timeout=15.0)

    # Confirm the base commit is actually present on remote; fall back to merge-base if base was an unref'd local SHA
    effective_base_sha = base_sha
    if base_sha:
        chk = run_remote(
            hc_machine,
            ["git", "-C", remote_root, "cat-file", "-e", f"{base_sha}^{{commit}}"],
            timeout=15.0,
        )
        if not chk["ok"]:
            if merge_base_sha:
                mb_chk = run_remote(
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
            write_file(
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
    run_remote = _pkg_attr("exec_remote", exec_remote)
    read_bytes = _pkg_attr("read_remote_bytes", read_remote_bytes)

    hc_machine = machine_info["hc_machine"]
    wt = local_worktree.expanduser().resolve()
    head_res = run_remote(hc_machine, ["git", "-C", remote_worktree, "rev-parse", "HEAD"], timeout=20.0)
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
        mk_res = run_remote(
            hc_machine,
            ["git", "-C", remote_worktree, "bundle", "create", remote_out_bundle, f"{prev_head_sha}..HEAD"],
            timeout=60.0,
        )
        if not mk_res["ok"]:
            raise RemoteExecutionError(
                f"Failed to create outbound bundle on {hc_machine}: {mk_res['stderr'].strip()}"
            )
        bundle_bytes = read_bytes(hc_machine, remote_out_bundle, timeout=90.0)
    finally:
        run_remote(hc_machine, ["rm", "-f", remote_out_bundle], timeout=15.0)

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
