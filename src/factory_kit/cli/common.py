"""Shared CLI helpers (argument parsing, repo/project resolution, git excludes)."""

from __future__ import annotations

import argparse
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any

from sqlalchemy import select

from factory_kit.db.models import Project
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import sync_projects_from_config
from factory_kit.workflow import resolve_repo_root


def parse_bool_flag(raw: str) -> bool:
    val = raw.strip().lower()
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    raise argparse.ArgumentTypeError(f"Expected true/false boolean, got '{raw}'")


def _templates_root() -> Path:
    pkg_dir = Path(__file__).resolve().parent.parent / "templates"
    if pkg_dir.exists():
        return pkg_dir
    return Path(str(resources.files("factory_kit").joinpath("templates")))


def _format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "-"
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    mins, rem_s = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {rem_s}s"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}h {rem_m}m"


def _ensure_git_info_exclude(root: Path, patterns: list[str]) -> bool:
    git_dir_proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
    )
    if git_dir_proc.returncode != 0:
        return False
    raw_git_dir = Path(git_dir_proc.stdout.strip())
    git_dir = raw_git_dir if raw_git_dir.is_absolute() else (root / raw_git_dir)
    exclude_path = git_dir / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
    existing_lines = {line.strip() for line in existing.splitlines()}
    missing = [p for p in patterns if p not in existing_lines]
    if not missing:
        return False
    addition = "\n".join(missing) + "\n"
    if existing and not existing.endswith("\n"):
        addition = "\n" + addition
    exclude_path.write_text(existing + addition, encoding="utf-8")
    return True


def _resolve_repo_for_cli(explicit_root: str | None, project_slug: str | None) -> Path:
    if explicit_root:
        return Path(explicit_root).expanduser().resolve()
    if project_slug:
        engine = create_db_engine()
        init_db(engine)
        with session_scope(engine) as session:
            sync_projects_from_config(session)
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise KeyError(f"Project '{project_slug}' is not registered")
            return Path(proj.root_path).resolve()
    return resolve_repo_root(None)


def _resolve_project_from_cwd(session: Any, explicit_slug: str | None, explicit_root: str | None = None) -> Project:
    if explicit_slug:
        proj = session.execute(select(Project).where(Project.slug == explicit_slug)).scalar_one_or_none()
        if proj is None:
            raise KeyError(f"Project '{explicit_slug}' is not registered")
        return proj

    target_root = Path(explicit_root).expanduser().resolve() if explicit_root else Path.cwd().resolve()
    projects = session.execute(select(Project)).scalars().all()
    best: Project | None = None
    best_len = -1
    for p in projects:
        proot = Path(p.root_path).resolve()
        if target_root == proot or proot in target_root.parents:
            if len(str(proot)) > best_len:
                best = p
                best_len = len(str(proot))
    if best is None:
        raise ValueError("Could not infer project from current working directory; pass --project <slug> or --root <path>")
    return best
