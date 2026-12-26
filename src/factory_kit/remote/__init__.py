"""Phase 1.5 remote execution engine via herdr-core (`hc --on <machine>`):
- Zero-WIP-push incremental Git bundle sync (local <-> remote)
- Remote warm worktree management (`git clean -fd` preserves .venv/node_modules/bin/obj)
- Remote Verify offloading (standalone `factory-kit` or zero-install shell runner fallback)
"""

from __future__ import annotations

from factory_kit.adapters.herdr import (
    exec_remote,
    get_machine_status,
    get_terminal,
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
from factory_kit.remote.git_sync import (
    _build_bundle_fetch_refspecs,
    _filter_local_commits,
    _git_run,
    _list_remote_commit_tips,
    _resolve_remote_worktree_path,
    _warm_worktree_for_slot,
    create_git_bundle,
    pull_builder_commits_from_remote,
    sync_worktree_to_remote,
)
from factory_kit.remote.machines import (
    RemoteExecutionError,
    check_remote_machine,
    inspect_all_machines,
    resolve_remote_machine,
)
from factory_kit.remote.verify import (
    _build_remote_fallback_verify_script,
    _extract_fallback_commands,
    run_remote_verify,
)

__all__ = [
    "RemoteExecutionError",
    "_build_bundle_fetch_refspecs",
    "_build_remote_fallback_verify_script",
    "_extract_fallback_commands",
    "_filter_local_commits",
    "_git_run",
    "_list_remote_commit_tips",
    "_resolve_remote_worktree_path",
    "_warm_worktree_for_slot",
    "check_remote_machine",
    "create_git_bundle",
    "exec_remote",
    "get_machine_status",
    "get_terminal",
    "inspect_all_machines",
    "kill_terminal",
    "list_machines",
    "pull_builder_commits_from_remote",
    "read_agent_output",
    "read_remote_bytes",
    "read_remote_file",
    "remote_path_exists",
    "resolve_herdr_backend",
    "resolve_remote_machine",
    "run_remote_verify",
    "spawn_worker_terminal",
    "sync_worktree_to_remote",
    "wait_terminal",
    "write_remote_bytes",
    "write_remote_file",
]
