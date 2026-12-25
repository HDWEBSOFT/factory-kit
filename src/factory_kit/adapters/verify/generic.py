"""Generic command-list verification adapter."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from factory_kit.adapters.verify import runner
from factory_kit.config import utc_now_iso
from factory_kit.ingest import atomic_write_text


def run_generic_verify(
    worktree: Path,
    commands: list[str],
    verify_md: Path,
    verify_log: Path,
    head_sha: str,
    base: str,
    timeout: int = 600,
) -> dict[str, Any]:
    started = time.monotonic()
    atomic_write_text(verify_log, f"verify started at {utc_now_iso()} commit={head_sha}\n")
    errors: list[str] = []
    lines = ["VERDICT: RUNNING", "", f"Commit `{head_sha}` against `{base}`. Live log: `{verify_log}`."]
    atomic_write_text(verify_md, "\n".join(lines) + "\n")

    results: list[str] = []
    for cmd in commands:
        proc = runner.run_cmd(cmd, worktree, timeout=timeout, log_file=verify_log, shell=True)
        if proc.timed_out:
            errors.append(f"`{cmd}` timed out after {timeout}s")
            results.append(f"- `{cmd}` → FAIL (TIMEOUT)")
        elif proc.returncode != 0:
            errors.append(f"`{cmd}` exited {proc.returncode}")
            results.append(f"- `{cmd}` → FAIL (exit {proc.returncode})")
        else:
            results.append(f"- `{cmd}` → PASS")

    elapsed = int(time.monotonic() - started)
    status = "PASS" if not errors else "FAIL"
    out_lines = [
        f"VERDICT: {status}",
        "",
        f"Commit `{head_sha}` against `{base}` ({elapsed}s). Live log: `{verify_log}`.",
        "",
        "## Checks",
        *(results or ["- No verify commands configured in `factory/config.json`."]),
    ]
    if errors:
        out_lines.extend(["", "## Errors", *(f"- {e}" for e in errors)])
    atomic_write_text(verify_md, "\n".join(out_lines) + "\n")
    return {"status": status, "head_sha": head_sha, "errors": errors, "duration_seconds": elapsed}
