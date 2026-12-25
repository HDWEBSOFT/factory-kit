"""Dispatch brief rendering and remote job context staging."""

from __future__ import annotations

import posixpath
from importlib import resources
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import write_remote_file
from factory_kit.dispatch.routing import REVIEW_ROLES, ROLE_TEMPLATES, normalize_role
from factory_kit.ingest import atomic_write_text


def _strip_frontmatter(text: str) -> str:
    if not text.startswith("---"):
        return text.strip()
    parts = text.split("---", 2)
    if len(parts) == 3:
        return parts[2].strip()
    return text.strip()


def _load_role_instructions(root: Path, role: str) -> str:
    norm = normalize_role(role)
    template_name = ROLE_TEMPLATES[norm]
    local_candidate = root / ".claude" / "agents" / template_name
    if local_candidate.exists():
        return _strip_frontmatter(local_candidate.read_text(encoding="utf-8"))

    pkg_dir = Path(__file__).resolve().parent.parent / "templates" / "agents" / template_name
    if pkg_dir.exists():
        return _strip_frontmatter(pkg_dir.read_text(encoding="utf-8"))

    res_path = resources.files("factory_kit").joinpath("templates", "agents", template_name)
    return _strip_frontmatter(res_path.read_text(encoding="utf-8"))


def render_dispatch_brief(
    *,
    root: Path,
    job_id: str,
    job: dict[str, Any],
    role: str,
    round_num: int,
    worktree: Path | None,
    target_output: Path,
    sentinel_path: Path,
    picked_reviewers: list[str] | None = None,
    extra_note: str | None = None,
    remote_paths: dict[str, str] | None = None,
) -> Path:
    """Write a self-contained brief file under JOB/dispatches/ for external CLI agents."""
    norm = normalize_role(role)
    job_dir = root / "factory" / "jobs" / job_id
    dispatches_dir = job_dir / "dispatches"
    dispatches_dir.mkdir(parents=True, exist_ok=True)
    brief_path = dispatches_dir / f"r{round_num}-{norm}.brief.md"

    role_body = _load_role_instructions(root, norm)
    branch = str(job.get("branch") or f"factory/{job_id}")
    if remote_paths:
        eff_root = remote_paths["root"]
        eff_job_dir = remote_paths["job_dir"]
        wt_str = remote_paths["worktree"]
        eff_config = posixpath.join(eff_root, "factory", "config.json")
        round_dir_str = posixpath.join(eff_job_dir, f"round-{max(1, round_num)}")
        eff_target_output = remote_paths["target_output"]
        eff_sentinel = remote_paths["sentinel_path"]
        feature_str = posixpath.join(eff_job_dir, "feature.md")
        spec_notes_str = posixpath.join(eff_job_dir, "spec-notes.md")
    else:
        eff_root = str(root)
        eff_job_dir = str(job_dir)
        wt_str = (
            str(worktree.resolve())
            if worktree
            else str((root / str(job.get("worktree") or f".worktrees/{job_id}")).resolve())
        )
        eff_config = str(root / "factory" / "config.json")
        round_dir = job_dir / f"round-{max(1, round_num)}"
        if norm in REVIEW_ROLES:
            round_dir.mkdir(parents=True, exist_ok=True)
        round_dir_str = str(round_dir)
        eff_target_output = str(target_output)
        eff_sentinel = str(sentinel_path)
        feature_str = str(job_dir / "feature.md")
        spec_notes_str = str(job_dir / "spec-notes.md")

    context_lines = [
        f"# Factory Dispatch Brief — `{job_id}` (`{norm}`, round {round_num})",
        "",
        "## Job Context",
        f"- **ROOT**: `{eff_root}`",
        f"- **JOB**: `{eff_job_dir}`",
        f"- **TITLE**: {job.get('title') or job_id}",
        f"- **BRANCH**: `{branch}`",
        f"- **WORKTREE**: `{wt_str}`",
        f"- **CONFIG**: `{eff_config}`",
        f"- **ROUND**: `{round_num}`",
    ]
    if norm == "spec_writer":
        context_lines.append(f"- **FEATURE**: `{feature_str}`")
        if (job_dir / "spec-notes.md").exists():
            context_lines.append(f"- **REVISION NOTES**: `{spec_notes_str}`")
    if norm in REVIEW_ROLES:
        context_lines.append(f"- **ROUND_DIR**: `{round_dir_str}`")
        if picked_reviewers:
            context_lines.append(f"- **Picked reviewers**: {', '.join(picked_reviewers)}")
    if extra_note:
        context_lines.append(f"- **ORCHESTRATOR NOTE**: {extra_note}")

    completion_lines = [
        "",
        "## Strict Completion Contract",
        f"1. Write your complete deliverable to `{eff_target_output}` following the exact format required by the role instructions below.",
    ]
    if norm == "builder":
        completion_lines.append(
            f"2. Commit your work on branch `{branch}` inside `{wt_str}` (never push, never merge, never touch `ROOT`)."
        )
        completion_lines.append(
            f"3. After `{eff_target_output}` is written and committed, write a single line `DONE` to `{eff_sentinel}` to signal completion."
        )
    else:
        completion_lines.append(
            f"2. After `{eff_target_output}` is written and saved, write a single line `DONE` to `{eff_sentinel}` to signal completion."
        )
    completion_lines.extend(
        [
            "4. Do NOT launch subagents, do NOT mutate `factory/board.json`, and do NOT run `git push`.",
            "",
            "---",
            "",
            "## Role Instructions",
            "",
            role_body,
            "",
        ]
    )

    atomic_write_text(brief_path, "\n".join(context_lines + completion_lines))
    return brief_path


def _stage_remote_job_context(
    hc_machine: str,
    local_job_dir: Path,
    remote_job_dir: str,
) -> list[str]:
    """Copy relevant local job markdown artifacts to the remote staging job folder."""
    copied: list[str] = []
    if not local_job_dir.exists():
        return copied
    top_files = (
        "feature.md",
        "spec.md",
        "spec-notes.md",
        "build.md",
        "verify.md",
        "human-note.md",
        "decision.md",
    )
    for fname in top_files:
        p = local_job_dir / fname
        if p.exists() and p.is_file():
            write_remote_file(
                hc_machine,
                posixpath.join(remote_job_dir, fname),
                p.read_text(encoding="utf-8", errors="replace"),
            )
            copied.append(fname)
    for rdir in sorted(local_job_dir.glob("round-*")):
        if not rdir.is_dir():
            continue
        for md in sorted(rdir.glob("*.md")):
            rel = f"{rdir.name}/{md.name}"
            write_remote_file(
                hc_machine,
                posixpath.join(remote_job_dir, rel),
                md.read_text(encoding="utf-8", errors="replace"),
            )
            copied.append(rel)
    return copied
