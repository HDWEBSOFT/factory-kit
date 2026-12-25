"""Shared CLI entry point for factory-kit."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import secrets
import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path
from typing import Any

from sqlalchemy import select

from factory_kit import __version__
from factory_kit.adapters.forge import sync_project
from factory_kit.adapters.herdr import (
    HerdrError,
    current_herdr_context,
    herdr_sidebar_snippet,
    herdr_status,
    notify,
    report_job_metadata,
)
from factory_kit.adapters.tracker.base import TrackerError
from factory_kit.adapters.verify import (
    run_dotnet_verify,
    run_generic_verify,
    run_node_ts_verify,
    run_python_ts_verify,
)
from factory_kit.config import (
    build_repo_config_dict,
    detect_project,
    get_config_path,
    get_database_url,
    get_herdr_config,
    get_home_dir,
    get_server_config,
    load_remote_config,
    load_repo_policy,
    register_project_in_config,
    resolve_project_slug,
    utc_now_iso,
)
from factory_kit.daemon import (
    daemon_status,
    install_daemon,
    open_dashboard,
    read_daemon_logs,
    restart_daemon,
    uninstall_daemon,
)
from factory_kit.db.models import Job, JobArtifact, JobCheck, Project
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.dispatch import (
    VALID_ROLES,
    dispatch_role,
    parse_route_overrides,
    plan_route,
)
from factory_kit.guard import run_guard_stdin
from factory_kit.herdr_mod import herdr_mod_status, install_herdr_mod, uninstall_herdr_mod
from factory_kit.ingest import (
    RepoBoardStore,
    atomic_write_text,
    ingest_all,
    ingest_project,
    sync_projects_from_config,
)
from factory_kit.remote import (
    RemoteExecutionError,
    check_remote_machine,
    inspect_all_machines,
    run_remote_verify,
)
from factory_kit.search import search_artifacts
from factory_kit.tracker_sync import (
    discover_project_tracker_lists,
    get_project_tracker_status,
    inspect_project_tracker,
    link_entity_to_tracker,
    pull_ticket_to_factory,
    set_project_tracker_mode,
    sync_project_tracker,
)
from factory_kit.verify_queue import acquire_verify_slot, get_verify_queue_state
from factory_kit.workflow import (
    git_diff_files,
    resolve_repo_root,
    sync_repo_to_db,
    workflow_add_check,
    workflow_auth_refresh,
    workflow_check_evidence_ready,
    workflow_check_known_failures,
    workflow_check_spec_gate,
    workflow_close_round,
    workflow_init_job,
    workflow_lock_acquire,
    workflow_lock_record_pids,
    workflow_lock_release,
    workflow_plan_review,
    workflow_risk_gate,
    workflow_set_review,
    workflow_transition,
    workflow_update_check,
    workflow_verify_all,
)


def parse_bool_flag(raw: str) -> bool:
    val = raw.strip().lower()
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    raise argparse.ArgumentTypeError(f"Expected true/false boolean, got '{raw}'")


def _templates_root() -> Path:
    pkg_dir = Path(__file__).resolve().parent / "templates"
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


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.path or args.root or ".").expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"Target path does not exist: {root}")

    detected = detect_project(root)
    if args.stack:
        detected["stack"] = args.stack
    if args.forge:
        detected["forge"] = args.forge
    if args.base:
        detected["base_branch"] = args.base
    if args.slug:
        detected["slug"] = args.slug
    if args.name:
        detected["name"] = args.name

    factory_dir = root / "factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    created: list[str] = []

    cfg_path = factory_dir / "config.json"
    if not cfg_path.exists() or args.force:
        cfg_data = build_repo_config_dict(detected)
        cfg_path.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
        created.append("factory/config.json")

    tmpl_root = _templates_root()
    proj_md = factory_dir / "project.md"
    if not proj_md.exists() or args.force:
        src_md = tmpl_root / "project_md" / f"{detected['stack']}.md"
        if not src_md.exists():
            src_md = tmpl_root / "project_md" / "generic.md"
        body = src_md.read_text(encoding="utf-8")
        body = body.replace("{{SOLUTION}}", detected.get("solution") or f"{detected['name']}.sln")
        body = body.replace("{{TEST_PROJECT}}", detected.get("test_project") or "tests/")
        proj_md.write_text(body, encoding="utf-8")
        created.append("factory/project.md")

    backlog_path = factory_dir / "backlog.md"
    if not backlog_path.exists():
        backlog_path.write_text(
            "# Factory backlog\n\nAdd slices or standalone tasks below (`- [ ] ...`).\n",
            encoding="utf-8",
        )
        created.append("factory/backlog.md")

    kf_path = factory_dir / "known-failures.txt"
    if not kf_path.exists():
        kf_path.write_text(
            "# Pre-existing test failures on the base branch (one exact test ID per line).\n",
            encoding="utf-8",
        )
        created.append("factory/known-failures.txt")

    board_path = factory_dir / "board.json"
    if not board_path.exists():
        board_path.write_text(json.dumps({"jobs": []}, indent=2) + "\n", encoding="utf-8")
        created.append("factory/board.json")

    if args.with_adr:
        adr_dir = root / "docs" / "adr"
        adr_dir.mkdir(parents=True, exist_ok=True)
        for fname in ("TEMPLATE.md", "README.md"):
            dest = adr_dir / fname
            if not dest.exists():
                shutil.copyfile(tmpl_root / "docs" / "adr" / fname, dest)
                created.append(f"docs/adr/{fname}")

    if args.local:
        agents_dst = root / ".claude" / "agents"
        skills_dst = root / ".claude" / "skills" / "factory"
        agents_dst.mkdir(parents=True, exist_ok=True)
        skills_dst.mkdir(parents=True, exist_ok=True)
        for agent_file in (tmpl_root / "agents").glob("factory-*.md"):
            shutil.copyfile(agent_file, agents_dst / agent_file.name)
            created.append(f".claude/agents/{agent_file.name}")
        shutil.copyfile(tmpl_root / "skills" / "factory" / "SKILL.md", skills_dst / "SKILL.md")
        created.append(".claude/skills/factory/SKILL.md")

    excluded = False
    if not args.no_exclude:
        patterns = ["factory/", ".worktrees/"]
        if args.local:
            patterns.append(".claude/")
        excluded = _ensure_git_info_exclude(root, patterns)

    register_project_in_config(
        {
            "slug": detected["slug"],
            "name": detected["name"],
            "root_path": str(root),
            "stack": detected["stack"],
            "forge": detected["forge"],
            "base_branch": detected["base_branch"],
        }
    )

    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        projects = sync_projects_from_config(session)
        target = next(p for p in projects if p.slug == detected["slug"])
        ingest_summary = ingest_project(session, target)

    print(
        json.dumps(
            {
                "detected": {
                    "slug": detected["slug"],
                    "name": detected["name"],
                    "stack": detected["stack"],
                    "forge": detected["forge"],
                    "base_branch": detected["base_branch"],
                },
                "created": created,
                "git_info_exclude_updated": excluded,
                "ingested": ingest_summary,
                "config_file": str(get_config_path()),
            },
            indent=2,
        )
    )
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    root = Path(args.path).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"Repository path does not exist: {root}")
    detected = detect_project(root)
    if args.slug:
        detected["slug"] = args.slug
    if args.name:
        detected["name"] = args.name
    if args.stack:
        detected["stack"] = args.stack
    if args.forge:
        detected["forge"] = args.forge
    if args.base:
        detected["base_branch"] = args.base

    cfg_path = register_project_in_config(
        {
            "slug": detected["slug"],
            "name": detected["name"],
            "root_path": str(root),
            "stack": detected["stack"],
            "forge": detected["forge"],
            "base_branch": detected["base_branch"],
        }
    )

    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        projects = sync_projects_from_config(session)
        target = next(p for p in projects if p.slug == detected["slug"])
        ingest_summary = ingest_project(session, target)

    print(
        json.dumps(
            {
                "registered": {
                    "slug": detected["slug"],
                    "name": detected["name"],
                    "root_path": str(root),
                    "stack": detected["stack"],
                    "forge": detected["forge"],
                    "base_branch": detected["base_branch"],
                },
                "config_file": str(cfg_path),
                "ingested": ingest_summary,
            },
            indent=2,
        )
    )
    return 0


def _merge_pretooluse_hook(settings: dict[str, Any], hook_cmd: str) -> tuple[dict[str, Any], bool]:
    hooks = settings.setdefault("hooks", {})
    pre_list = hooks.setdefault("PreToolUse", [])
    if not isinstance(pre_list, list):
        pre_list = []
        hooks["PreToolUse"] = pre_list

    for entry in pre_list:
        if not isinstance(entry, dict):
            continue
        inner = entry.get("hooks") or []
        if any(
            isinstance(h, dict)
            and ("factory-kit guard" in str(h.get("command", "")) or "factory_kit.cli guard" in str(h.get("command", "")))
            for h in inner
        ):
            return settings, False

    pre_list.append(
        {
            "matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit|Read",
            "hooks": [
                {
                    "type": "command",
                    "command": hook_cmd,
                }
            ],
        }
    )
    return settings, True


def _install_claude(claude_dir: Path, tmpl_root: Path, hook_cmd: str, dry_run: bool) -> list[dict[str, str]]:
    actions: list[dict[str, str]] = []
    agents_src = tmpl_root / "agents"
    agents_dst = claude_dir / "agents"
    skill_src = tmpl_root / "skills" / "factory" / "SKILL.md"
    skill_dst = claude_dir / "skills" / "factory" / "SKILL.md"

    for src in sorted(agents_src.glob("factory-*.md")):
        dst = agents_dst / src.name
        actions.append({"kind": "symlink", "src": str(src), "dst": str(dst)})
        if not dry_run:
            agents_dst.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink() or dst.exists():
                dst.unlink()
            dst.symlink_to(src)

    actions.append({"kind": "symlink", "src": str(skill_src), "dst": str(skill_dst)})
    if not dry_run:
        skill_dst.parent.mkdir(parents=True, exist_ok=True)
        if skill_dst.is_symlink() or skill_dst.exists():
            skill_dst.unlink()
        skill_dst.symlink_to(skill_src)

    settings_path = claude_dir / "settings.json"
    settings_data: dict[str, Any] = {}
    if settings_path.exists():
        raw = settings_path.read_text(encoding="utf-8").strip()
        if raw:
            settings_data = json.loads(raw)
    updated_settings, hook_added = _merge_pretooluse_hook(settings_data, hook_cmd)
    if hook_added:
        actions.append({"kind": "hook", "dst": str(settings_path), "command": hook_cmd})
        if not dry_run:
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            if settings_path.exists():
                shutil.copyfile(settings_path, settings_path.with_suffix(".json.bak"))
            settings_path.write_text(json.dumps(updated_settings, indent=2) + "\n", encoding="utf-8")

    return actions


def _install_antigravity(plugin_dir: Path, tmpl_root: Path, hook_cmd: str, dry_run: bool) -> list[dict[str, str]]:
    actions: list[dict[str, str]] = []
    agy_root = tmpl_root / "antigravity"
    agents_src = agy_root / "agents"
    agents_dst = plugin_dir / "agents"
    skill_src = agy_root / "skills" / "factory" / "SKILL.md"
    skill_dst = plugin_dir / "skills" / "factory" / "SKILL.md"

    manifest = {
        "name": "factory-kit",
        "displayName": "Factory Kit",
        "version": __version__,
        "description": "Shared software factory orchestrator (/factory), spec/build/review subagents, deterministic verification, and guardrails.",
        "repository": "https://github.com/quynhlv/factory-kit",
        "suggestedPrompts": [
            "/factory idea Explore architecture and slice a new feature into factory/backlog.md",
            "/factory next Run the next backlog slice through spec, build, parallel verify/review, and PR",
            "/factory stats Show cross-project factory job stats and open manual checks",
        ],
    }
    manifest_path = plugin_dir / "plugin.json"
    actions.append({"kind": "write", "dst": str(manifest_path)})
    if not dry_run:
        plugin_dir.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    agy_hook_cmd = hook_cmd if "--runtime" in hook_cmd else f"{hook_cmd} --runtime antigravity"
    hooks_cfg = {
        "factory-kit-guard": {
            "PreToolUse": [
                {
                    "matcher": "run_command|write_file|edit_file|read_file",
                    "hooks": [
                        {
                            "type": "command",
                            "command": agy_hook_cmd,
                            "timeout": 10,
                        }
                    ],
                }
            ]
        }
    }
    hooks_path = plugin_dir / "hooks.json"
    actions.append({"kind": "hook", "dst": str(hooks_path), "command": agy_hook_cmd})
    if not dry_run:
        plugin_dir.mkdir(parents=True, exist_ok=True)
        hooks_path.write_text(json.dumps(hooks_cfg, indent=2) + "\n", encoding="utf-8")

    for src in sorted(agents_src.glob("factory-*.md")):
        dst = agents_dst / src.name
        actions.append({"kind": "symlink", "src": str(src), "dst": str(dst)})
        if not dry_run:
            agents_dst.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink() or dst.exists():
                dst.unlink()
            dst.symlink_to(src)

    actions.append({"kind": "symlink", "src": str(skill_src), "dst": str(skill_dst)})
    if not dry_run:
        skill_dst.parent.mkdir(parents=True, exist_ok=True)
        if skill_dst.is_symlink() or skill_dst.exists():
            skill_dst.unlink()
        skill_dst.symlink_to(skill_src)

    return actions


def cmd_install(args: argparse.Namespace) -> int:
    target = getattr(args, "target", "claude") or "claude"
    tmpl_root = _templates_root()
    dry_run = bool(args.dry_run)
    fk_bin = shutil.which("factory-kit")
    default_hook_cmd = f"{fk_bin} guard" if fk_bin else f"{sys.executable} -m factory_kit.cli guard"
    hook_cmd = args.hook_command or default_hook_cmd

    out: dict[str, Any] = {"target": target, "dry_run": dry_run}
    actions: list[dict[str, str]] = []

    if target in ("claude", "all"):
        claude_dir = Path(args.claude_dir or (Path.home() / ".claude")).expanduser().resolve()
        out["claude_dir"] = str(claude_dir)
        actions.extend(_install_claude(claude_dir, tmpl_root, hook_cmd, dry_run))

    if target in ("antigravity", "all"):
        agy_dir = Path(
            getattr(args, "antigravity_dir", None) or (Path.home() / ".gemini" / "config" / "plugins" / "factory-kit")
        ).expanduser().resolve()
        out["antigravity_dir"] = str(agy_dir)
        actions.extend(_install_antigravity(agy_dir, tmpl_root, hook_cmd, dry_run))

    out["actions"] = actions
    print(json.dumps(out, indent=2))
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    tools: dict[str, str | None] = {}
    for binary in ("factory-kit", "hc", "herdr-app", "herdr", "python3", "uv", "git", "gh", "az", "dotnet", "node", "npm"):
        tools[binary] = shutil.which(binary)

    claude_dir = Path.home() / ".claude"
    global_agents = (
        sorted(p.name for p in (claude_dir / "agents").glob("factory-*.md"))
        if (claude_dir / "agents").exists()
        else []
    )
    global_skill = (claude_dir / "skills" / "factory" / "SKILL.md").exists()

    agy_dir = Path.home() / ".gemini" / "config" / "plugins" / "factory-kit"
    agy_agents = (
        sorted(p.name for p in (agy_dir / "agents").glob("factory-*.md"))
        if (agy_dir / "agents").exists()
        else []
    )
    agy_skill = (agy_dir / "skills" / "factory" / "SKILL.md").exists()
    agy_hooks = (agy_dir / "hooks.json").exists()
    agy_manifest = (agy_dir / "plugin.json").exists()

    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        projects = sync_projects_from_config(session)
        job_count = len(session.execute(select(Job.id)).scalars().all())
        artifact_count = len(session.execute(select(JobArtifact.id)).scalars().all())
        project_rows = [
            {
                "slug": p.slug,
                "name": p.name,
                "stack": p.stack,
                "forge": p.forge,
                "exists": Path(p.root_path).exists(),
            }
            for p in projects
        ]

    report = {
        "version": __version__,
        "home_dir": str(get_home_dir()),
        "config_file": str(get_config_path()),
        "database_url": get_database_url(),
        "total_jobs_in_db": job_count,
        "total_artifacts_in_db": artifact_count,
        "projects": project_rows,
        "claude_global": {
            "agents": global_agents,
            "skill_installed": global_skill,
        },
        "antigravity_plugin": {
            "plugin_dir": str(agy_dir),
            "installed": agy_manifest,
            "hooks_installed": agy_hooks,
            "skill_installed": agy_skill,
            "agents": agy_agents,
        },
        "daemon": daemon_status(),
        "herdr": {k: v for k, v in herdr_status().items() if k != "agents"}
        | {"agent_count": len(herdr_status().get("agents", []))},
        "herdr_mod": herdr_mod_status(),
        "verify_queue": get_verify_queue_state(),
        "tools": tools,
    }
    print(json.dumps(report, indent=2))
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        if args.project:
            sync_projects_from_config(session)
            proj = session.execute(select(Project).where(Project.slug == args.project)).scalar_one_or_none()
            if proj is None:
                raise KeyError(f"Project '{args.project}' not found")
            res = [ingest_project(session, proj)]
        else:
            res = ingest_all(session)
    print(json.dumps({"ingested": res}, indent=2))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from factory_kit.server import create_app

    srv_cfg = get_server_config()
    host = args.host or str(srv_cfg.get("host") or "127.0.0.1")
    port = int(args.port if args.port is not None else (srv_cfg.get("port") or 8787))
    app = create_app(database_url=args.database_url, watch=not args.no_watch)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    action = args.daemon_action
    if action == "install":
        out = install_daemon(host=args.host, port=args.port, database_url=args.database_url)
        print(json.dumps(out, indent=2))
        return 0 if out.get("installed") else 1
    if action == "uninstall":
        print(json.dumps(uninstall_daemon(), indent=2))
        return 0
    if action == "restart":
        out = restart_daemon()
        print(json.dumps(out, indent=2))
        return 0 if out.get("running") else 1
    if action == "status":
        print(json.dumps(daemon_status(), indent=2))
        return 0
    if action == "logs":
        if args.follow:
            log_path = Path(daemon_status()["log_dir"]) / (
                "server.stdout.log" if args.stream == "stdout" else "server.stderr.log"
            )
            if not log_path.exists():
                print(f"Log file does not exist yet: {log_path}", file=sys.stderr)
                return 1
            proc = subprocess.run(["tail", "-n", str(args.lines), "-f", str(log_path)], check=False)
            return proc.returncode
        print(read_daemon_logs(lines=int(args.lines), stream=args.stream))
        return 0
    raise ValueError(f"Unknown daemon action: {action}")


def cmd_open(args: argparse.Namespace) -> int:
    out = open_dashboard(host=args.host, port=args.port)
    print(json.dumps(out, indent=2))
    return 0


def cmd_herdr(args: argparse.Namespace) -> int:
    action = args.herdr_action
    if action == "snippet":
        print(herdr_sidebar_snippet(), end="")
        return 0
    if action == "status":
        print(json.dumps(herdr_status(), indent=2))
        return 0
    if action == "install-mod":
        out = install_herdr_mod(
            herdr_app_home=args.herdr_app_home,
            api_base=args.api_base,
            run_check=not args.no_check,
        )
        print(json.dumps(out, indent=2))
        chk = out.get("check") or {}
        if chk.get("ran") and chk.get("ok") is False:
            return 1
        return 0
    if action == "uninstall-mod":
        print(json.dumps(uninstall_herdr_mod(herdr_app_home=args.herdr_app_home), indent=2))
        return 0
    if action == "mod-status":
        print(json.dumps(herdr_mod_status(herdr_app_home=args.herdr_app_home), indent=2))
        return 0
    raise ValueError(f"Unknown herdr action: {action}")


def cmd_stats(args: argparse.Namespace) -> int:
    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        ingest_all(session)
        q = select(Job, Project).join(Project, Job.project_id == Project.id)
        if args.project:
            q = q.where(Project.slug == args.project)
        rows = session.execute(q.order_by(Project.slug, Job.job_key)).all()

        checks_map: dict[int, int] = {}
        for job_id in [j.id for j, _ in rows]:
            cnt = len(
                session.execute(
                    select(JobCheck.id).where(JobCheck.job_id == job_id, JobCheck.status.in_(("open", "failed")))
                )
                .scalars()
                .all()
            )
            checks_map[job_id] = cnt

        out_rows = [
            {
                "project": p.slug,
                "id": j.job_key,
                "stage": j.stage,
                "round": j.round,
                "decision": j.decision,
                "verify_status": j.verify_status,
                "draft_pr": j.draft_pr,
                "active_seconds": j.active_seconds,
                "wait_seconds": j.wait_seconds,
                "skipped_gates": json.loads(j.skipped_gates_json),
                "open_checks": checks_map.get(j.id, 0),
                "pr": j.pr_url,
            }
            for j, p in rows
        ]

    if args.json:
        print(json.dumps({"total_jobs": len(out_rows), "jobs": out_rows}, indent=2))
        return 0

    if not out_rows:
        print("No jobs registered. Run `factory-kit register <repo>` or `factory-kit init`.")
        return 0

    print(f"Factory Kit stats: {len(out_rows)} job(s)")
    for r in out_rows:
        dur = (
            f"active={_format_duration(r['active_seconds'])} (wait={_format_duration(r['wait_seconds'])})"
            if r["active_seconds"] is not None
            else "active=-"
        )
        draft = " [DRAFT]" if r["draft_pr"] else ""
        ver = f" | verify={r['verify_status']}" if r["verify_status"] else ""
        pr = f" {r['pr']}" if r["pr"] else ""
        print(
            f"  [{r['project']}] {r['id']} | stage={r['stage']}{draft} | rounds={r['round']} | "
            f"decision={r['decision'] or '-'}{ver} | {dur} | open_checks={r['open_checks']}{pr}"
        )
    return 0


def cmd_list_checks(args: argparse.Namespace) -> int:
    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        ingest_all(session)
        statuses = ("open", "failed", "verified") if args.status == "all" else ("open", "failed")
        q = (
            select(JobCheck, Job, Project)
            .join(Job, JobCheck.job_id == Job.id)
            .join(Project, Job.project_id == Project.id)
            .where(JobCheck.status.in_(statuses))
        )
        if args.project:
            q = q.where(Project.slug == args.project)
        rows = session.execute(q.order_by(Project.slug, Job.job_key, JobCheck.id)).all()

        items = [
            {
                "project": p.slug,
                "job_id": j.job_key,
                "stage": j.stage,
                "pr": j.pr_url,
                "ac": c.ac,
                "status": c.status,
                "text": c.text,
                "how": c.how,
            }
            for c, j, p in rows
        ]

    if args.json:
        print(json.dumps({"checks": items}, indent=2))
        return 0

    if not items:
        print("No matching checks.")
        return 0

    for item in items:
        pr = f" ({item['pr']})" if item["pr"] else ""
        print(f"[{item['project']}] {item['job_id']} [{item['stage']}]{pr}")
        print(f"  - [{item['status']}] {item['ac']}: {item['text']}")
        if item["how"]:
            print(f"    how: {item['how']}")
    return 0


def cmd_init_job(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    route_overrides = parse_route_overrides(args.route)
    out = workflow_init_job(
        root,
        slug=args.slug,
        title=args.title,
        idea_slug=args.idea_slug,
        idea_n=args.idea_n,
        idea_m=args.idea_m,
        feature_file=args.feature_file,
        feature=args.feature,
        ui=bool(args.ui),
        profile=args.profile,
        route_overrides=route_overrides or None,
    )
    print(json.dumps(out))
    return 0


def cmd_plan_route(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    overrides = parse_route_overrides(args.route)
    out = plan_route(
        root,
        job_id=args.job_id,
        profile=args.profile,
        route_overrides=overrides or None,
        save=bool(args.save),
    )
    print(json.dumps(out, indent=2))
    return 0 if out.get("ready") else 1


def cmd_set_route(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    overrides = parse_route_overrides(args.route)
    out = plan_route(
        root,
        job_id=args.job_id,
        profile=args.profile,
        route_overrides=overrides or None,
        save=True,
    )
    print(json.dumps(out, indent=2))
    return 0 if out.get("ready") else 1


def cmd_dispatch(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    overrides = parse_route_overrides(args.route)
    picked = [p.strip() for p in args.picked_reviewers.split(",") if p.strip()] if args.picked_reviewers else None
    keep_pane: bool | None = True if args.keep_pane else (False if args.close_pane else None)
    show_tab: bool | None = True if args.show_tab else None
    out = dispatch_role(
        root,
        args.job_id,
        role=args.role,
        round_num=args.round,
        worktree=Path(args.worktree) if args.worktree else None,
        profile=args.profile,
        route_overrides=overrides or None,
        picked_reviewers=picked,
        extra_note=args.note,
        timeout_s=args.timeout,
        keep_pane=keep_pane,
        show_tab=show_tab,
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(out, indent=2))
    return 0 if out.get("ok") else 1


def cmd_transition(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_transition(
        root,
        job_id=args.job_id,
        stage=args.stage,
        round_num=args.round,
        decision=args.decision,
        pr=args.pr,
        draft_pr=args.draft_pr,
        note=args.note,
        clear_note=bool(args.clear_note),
        skip_gate=args.skip_gate,
    )
    print(json.dumps(out))
    return 0


def cmd_set_review(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_set_review(root, args.job_id, args.reviewer, args.verdict)
    print(json.dumps(out))
    return 0


def cmd_close_round(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_close_round(root, args.job_id, head_sha=args.head_sha)
    print(json.dumps(out))
    return 0


def cmd_add_check(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_add_check(root, args.job_id, args.ac, args.text, args.how)
    print(json.dumps(out))
    return 0


def cmd_update_check(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_update_check(root, args.job_id, args.ac, args.status, note=args.note)
    print(json.dumps(out))
    return 0


def cmd_verify_check(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_update_check(root, args.job_id, args.ac, "verified", note=args.note)
    print(json.dumps(out))
    return 0


def cmd_fail_check(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_update_check(root, args.job_id, args.ac, "failed", note=args.note)
    print(json.dumps(out))
    return 0


def cmd_verify_all(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_verify_all(root, args.job_id, note=args.note)
    print(json.dumps(out))
    return 0


def cmd_check_spec_gate(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_check_spec_gate(root, args.job_id)
    print(json.dumps(out))
    return 0


def cmd_plan_review(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_plan_review(root, args.job_id, Path(args.worktree), args.round, base_override=args.base)
    print(json.dumps(out))
    return 0


def cmd_risk_gate(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_risk_gate(root, args.job_id, Path(args.worktree), base_override=args.base)
    print(json.dumps(out))
    return 0


def cmd_check_known_failures(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    stdin_text = sys.stdin.read() if args.stdin else None
    out = workflow_check_known_failures(root, tests=args.tests, component=args.component, stdin_text=stdin_text)
    print(json.dumps(out))
    return 0


def cmd_tracker(args: argparse.Namespace) -> int:
    action = getattr(args, "tracker_action", None) or "status"
    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        sync_projects_from_config(session)
        proj = _resolve_project_from_cwd(session, args.project, explicit_root=args.root)
        if action == "status":
            out = get_project_tracker_status(session, proj)
        elif action == "mode":
            out = set_project_tracker_mode(session, proj, args.sync_mode)
        elif action == "discover":
            out = discover_project_tracker_lists(proj, workspace_id=args.workspace_id)
        elif action == "inspect":
            out = inspect_project_tracker(proj)
        elif action == "pull":
            pull_mode = "preview" if args.dry_run else ("backlog" if args.backlog else "init-job")
            out = pull_ticket_to_factory(
                session,
                proj,
                args.ticket,
                mode=pull_mode,
                slug=args.slug,
                dry_run=bool(args.dry_run),
            )
        elif action == "sync":
            out = sync_project_tracker(
                session,
                proj,
                job_id=args.job,
                active_only=bool(args.active_only),
                dry_run=bool(args.dry_run),
                force=bool(args.force),
                recreate=bool(args.recreate),
            )
        elif action == "link":
            out = link_entity_to_tracker(
                session,
                proj,
                entity_type="job",
                entity_key=args.job_id,
                external_id=args.external_id,
                external_url=args.url,
                parent_external_id=args.parent_id,
            )
        elif action == "link-adr":
            out = link_entity_to_tracker(
                session,
                proj,
                entity_type="adr",
                entity_key=args.idea_slug,
                external_id=args.external_id,
                external_url=args.url,
            )
        else:
            raise ValueError(f"Unknown tracker action '{action}'")
    print(json.dumps(out, indent=2))
    return 0 if int(out.get("error_count", 0)) == 0 else 1


def cmd_search(args: argparse.Namespace) -> int:
    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        out = search_artifacts(
            session,
            args.query,
            project=args.project,
            limit=int(args.limit),
        )
    print(json.dumps(out, indent=2))
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        projects = sync_projects_from_config(session)
        if args.root:
            targets = [_resolve_project_from_cwd(session, args.project, explicit_root=args.root)]
        elif args.project:
            targets = [p for p in projects if p.slug == args.project]
            if not targets:
                raise KeyError(f"Project '{args.project}' not found")
        elif args.mark_merged:
            targets = [_resolve_project_from_cwd(session, None)]
        else:
            targets = list(projects)

        results = [
            sync_project(
                session,
                p,
                dry_run=bool(args.dry_run),
                mark_merged=args.mark_merged,
                pr_url=args.pr,
            )
            for p in targets
        ]
    print(json.dumps({"results": results}, indent=2))
    return 0


def _resolve_verify_scope_arg(args: argparse.Namespace) -> str | None:
    force_full = bool(getattr(args, "full", False))
    force_affected = bool(getattr(args, "affected", False))
    if force_full and force_affected:
        raise ValueError("Cannot pass both --full and --affected")
    if force_full:
        return "full"
    if force_affected:
        return "affected"
    raw = getattr(args, "scope", None)
    if raw:
        clean = str(raw).strip().lower()
        if clean not in ("full", "affected"):
            raise ValueError(f"Invalid verify scope '{raw}' (expected 'full' or 'affected')")
        return clean
    return None


def _execute_verify(args: argparse.Namespace, root: Path, worktree: Path) -> int:
    local_cli = root / "factory" / "cli.py"
    policy = load_repo_policy(root)
    verify_cfg = policy.get("verify") or {}
    standalone_out = Path(args.standalone_out).expanduser().resolve() if getattr(args, "standalone_out", None) else None
    allow_uncapped = bool(getattr(args, "uncapped_workers", False))
    scope_override = _resolve_verify_scope_arg(args)
    project_slug = getattr(args, "project", None) or resolve_project_slug(root)

    if local_cli.exists():
        cmd = [sys.executable, str(local_cli), "--root", str(root), "verify", args.job_id, "--worktree", str(worktree)]
        if args.base:
            cmd.extend(["--base", args.base])
        if args.no_baseline:
            cmd.append("--no-baseline")
        if args.timeout:
            cmd.extend(["--timeout", str(args.timeout)])
        if args.components:
            cmd.extend(["--components", args.components])
        if args.pytest_workers is not None:
            cmd.extend(["--pytest-workers", str(args.pytest_workers)])
        if args.no_xdist:
            cmd.append("--no-xdist")
        if args.vitest_workers is not None:
            cmd.extend(["--vitest-workers", str(args.vitest_workers)])
        if scope_override == "full":
            cmd.append("--full")
        elif scope_override == "affected":
            cmd.append("--affected")
        if standalone_out is not None:
            cmd.extend(["--standalone-out", str(standalone_out)])
        proc = subprocess.run(cmd, cwd=str(root))
        if standalone_out is None:
            sync_repo_to_db(root)
        return proc.returncode

    if verify_cfg.get("kind") == "dotnet":
        out = run_dotnet_verify(
            root=root,
            job_id=args.job_id,
            worktree=worktree,
            base_override=args.base,
            no_baseline=bool(args.no_baseline),
            vitest_workers=args.vitest_workers,
            timeout=int(args.timeout or verify_cfg.get("timeout") or 900),
            project_slug=project_slug,
            standalone_out=standalone_out,
            allow_uncapped_workers=allow_uncapped,
            scope=scope_override,
        )
        print(json.dumps(out))
        return 0 if out["status"] == "PASS" else 1

    if verify_cfg.get("kind") == "node-ts":
        comps_override = [c.strip() for c in args.components.split(",") if c.strip()] if args.components else None
        out = run_node_ts_verify(
            root=root,
            job_id=args.job_id,
            worktree=worktree,
            base_override=args.base,
            components_override=comps_override,
            no_baseline=bool(args.no_baseline),
            vitest_workers=args.vitest_workers,
            timeout=int(args.timeout or verify_cfg.get("timeout") or 900),
            project_slug=project_slug,
            standalone_out=standalone_out,
            allow_uncapped_workers=allow_uncapped,
            scope=scope_override,
        )
        print(json.dumps(out))
        return 0 if out["status"] == "PASS" else 1

    if verify_cfg.get("kind") == "python-ts":
        comps_override = [c.strip() for c in args.components.split(",") if c.strip()] if args.components else None
        p_workers = args.pytest_workers if args.pytest_workers is not None else ("0" if args.no_xdist else None)
        out = run_python_ts_verify(
            root=root,
            job_id=args.job_id,
            worktree=worktree,
            base_override=args.base,
            components_override=comps_override,
            no_baseline=bool(args.no_baseline),
            pytest_workers=p_workers,
            vitest_workers=args.vitest_workers,
            timeout=int(args.timeout or verify_cfg.get("timeout") or 900),
            project_slug=project_slug,
            standalone_out=standalone_out,
            allow_uncapped_workers=allow_uncapped,
            scope=scope_override,
        )
        print(json.dumps(out))
        return 0 if out["status"] == "PASS" else 1

    commands = list(verify_cfg.get("commands") or [])
    base = args.base or policy["base_branch"]
    store = RepoBoardStore(root, project_slug=project_slug)
    if standalone_out is None:
        store.get_job(args.job_id)
    job_dir = standalone_out if standalone_out is not None else (store.factory_dir / "jobs" / args.job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    verify_md = job_dir / "verify.md"
    verify_log = job_dir / "verify.log"

    head_proc = subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"], capture_output=True, text=True)
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else "HEAD"

    docs_only = False
    try:
        changed = git_diff_files(worktree, f"{base}...HEAD")
        docs_only = len(changed) > 0 and all(f.endswith(".md") or f.startswith("docs/") for f in changed)
    except subprocess.CalledProcessError:
        changed = []

    if docs_only:
        atomic_write_text(
            verify_md,
            f"VERDICT: PASS\n\nVerified commit `{head_sha}` in 0s (docs-only change; verify commands skipped).\n",
        )
        res = {"status": "PASS", "head_sha": head_sha, "errors": [], "duration_seconds": 0}
    else:
        res = run_generic_verify(
            worktree,
            commands,
            verify_md,
            verify_log,
            head_sha=head_sha,
            base=base,
            timeout=int(args.timeout or verify_cfg.get("timeout") or 600),
        )

    summary = {
        "status": res["status"],
        "head_sha": res["head_sha"],
        "regressions": [],
        "known_failures": 0,
        "pre_existing_unlisted": [],
        "errors": res.get("errors", []),
        "duration_seconds": res.get("duration_seconds", 0),
    }
    if standalone_out is not None:
        atomic_write_text(job_dir / "verify-summary.json", json.dumps(summary, indent=2) + "\n")
    else:
        store.update_job(args.job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
        store.emit_event(args.job_id, "verify.completed", summary)
        sync_repo_to_db(store.root)
    print(json.dumps({"job_id": args.job_id, **summary, "verify_file": str(verify_md)}))
    return 0 if res["status"] == "PASS" else 1


def cmd_verify(args: argparse.Namespace) -> int:
    worktree = Path(args.worktree).expanduser().resolve()
    root = _resolve_repo_for_cli(args.root, args.project)
    project_slug = args.project or resolve_project_slug(root)
    scope_override = _resolve_verify_scope_arg(args)
    herdr_ctx = current_herdr_context()
    pane_id = str((herdr_ctx or {}).get("pane_id") or "")

    def _on_queue_wait(_active: list[dict[str, Any]]) -> None:
        if pane_id:
            report_job_metadata(
                pane_id,
                project_slug=project_slug,
                job_id=args.job_id,
                stage="verify",
                stage_label="verify(queued)",
            )

    remote_cfg = load_remote_config(root)
    force_local = bool(getattr(args, "local", False) or getattr(args, "standalone_out", None))
    target_machine = "" if force_local else str(getattr(args, "machine", None) or remote_cfg.get("verify_machine") or "").strip()

    if target_machine:
        m_status = check_remote_machine(root, target_machine)
        if not m_status["online"]:
            if m_status.get("fallback_to_local"):
                print(
                    f"[verify-remote] Machine '{target_machine}' unavailable ({m_status.get('error')}); falling back to local verify.",
                    file=sys.stderr,
                    flush=True,
                )
                target_machine = ""
            else:
                raise RemoteExecutionError(
                    m_status.get("error") or f"Remote verify machine '{target_machine}' is offline (pass --local to run locally)"
                )

    if target_machine:
        if pane_id:
            report_job_metadata(
                pane_id,
                project_slug=project_slug,
                job_id=args.job_id,
                stage="verify",
                stage_label=f"verify@{target_machine}",
            )
        comps_override = [c.strip() for c in args.components.split(",") if c.strip()] if args.components else None
        p_workers = args.pytest_workers if args.pytest_workers is not None else ("0" if args.no_xdist else None)
        out = run_remote_verify(
            root=root,
            job_id=args.job_id,
            worktree=worktree,
            machine_id=target_machine,
            base_override=args.base,
            no_baseline=bool(args.no_baseline),
            components_override=comps_override,
            pytest_workers=p_workers,
            vitest_workers=args.vitest_workers,
            timeout=args.timeout,
            no_queue=bool(getattr(args, "no_queue", False)),
            keep_pane=bool(getattr(args, "keep_pane", False)),
            project_slug=project_slug,
            on_queue_wait=_on_queue_wait,
            scope=scope_override,
        )
        print(json.dumps(out))
        rc = 0 if out.get("status") == "PASS" else 1
    elif getattr(args, "no_queue", False):
        if pane_id:
            report_job_metadata(pane_id, project_slug=project_slug, job_id=args.job_id, stage="verify")
        rc = _execute_verify(args, root, worktree)
    else:
        with acquire_verify_slot(project_slug, args.job_id, worktree, on_wait=_on_queue_wait):
            if pane_id:
                report_job_metadata(pane_id, project_slug=project_slug, job_id=args.job_id, stage="verify")
            rc = _execute_verify(args, root, worktree)

    if pane_id:
        report_job_metadata(
            pane_id,
            project_slug=project_slug,
            job_id=args.job_id,
            stage="verify",
            stage_label="verify(PASS)" if rc == 0 else "verify(FAIL)",
        )
    if rc != 0 and get_herdr_config().get("notify_verify_fail", True):
        notify(
            f"Factory: verify FAIL ({project_slug})",
            f"{args.job_id} failed verification",
            sound="request",
        )
    return rc


def cmd_verify_suite(args: argparse.Namespace) -> int:
    """Run the full verification suite explicitly on HEAD, a git ref, or a worktree (locally or remotely)."""
    root = _resolve_repo_for_cli(args.root, args.project)
    project_slug = args.project or resolve_project_slug(root)
    policy = load_repo_policy(root)
    verify_cfg = policy.get("verify") or {}

    if args.worktree and args.ref:
        raise ValueError("Cannot pass both --worktree and --ref")

    temp_wt: Path | None = None
    try:
        if args.worktree:
            worktree = Path(args.worktree).expanduser().resolve()
            if not worktree.exists():
                raise FileNotFoundError(f"Worktree path does not exist: {worktree}")
        elif args.ref:
            token = secrets.token_hex(4)
            temp_wt = root / ".worktrees" / f".suite-{token}"
            temp_wt.parent.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                ["git", "-C", str(root), "worktree", "add", "--detach", str(temp_wt), args.ref],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Failed to create temporary worktree for ref '{args.ref}': {proc.stderr.strip()}")
            worktree = temp_wt
        else:
            worktree = root

        head_proc = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        head_sha = head_proc.stdout.strip()
        short_sha = head_sha[:8]
        suite_id = f"suite-{short_sha}"

        ts_label = dt.datetime.now(dt.UTC).strftime("%Y%m%d-%H%M%S")
        custom_out = bool(getattr(args, "out", None))
        out_dir = (
            Path(args.out).expanduser().resolve()
            if custom_out
            else (root / "factory" / "suite-runs" / f"{ts_label}-{short_sha}")
        )
        out_dir.mkdir(parents=True, exist_ok=True)

        # Full suite always tests ALL configured components unless --components restricts it
        if args.components:
            comps_override = [c.strip() for c in args.components.split(",") if c.strip()]
        elif verify_cfg.get("kind") == "python-ts":
            configured = [str(c).strip() for c in (verify_cfg.get("components") or ["backend", "frontend"]) if str(c).strip()]
            comps_override = [c for c in configured if (worktree / c).exists()] or configured
        elif verify_cfg.get("kind") == "node-ts":
            raw_comps = verify_cfg.get("components") or []
            names: list[str] = []
            for item in raw_comps:
                if isinstance(item, str) and item.strip():
                    names.append(item.strip())
                elif isinstance(item, dict):
                    nm = str(item.get("name") or item.get("dir") or "").strip()
                    rel = str(item.get("dir") or nm).strip().strip("/")
                    if nm and (worktree / rel).exists():
                        names.append(nm)
            comps_override = names or None
        else:
            comps_override = None

        remote_cfg = load_remote_config(root)
        force_local = bool(getattr(args, "local", False))
        target_machine = "" if force_local else str(getattr(args, "machine", None) or remote_cfg.get("verify_machine") or "").strip()

        if target_machine:
            m_status = check_remote_machine(root, target_machine)
            if not m_status["online"]:
                if m_status.get("fallback_to_local"):
                    print(
                        f"[verify-suite] Machine '{target_machine}' unavailable ({m_status.get('error')}); falling back to local full suite.",
                        file=sys.stderr,
                        flush=True,
                    )
                    target_machine = ""
                else:
                    raise RemoteExecutionError(
                        m_status.get("error")
                        or f"Remote verify machine '{target_machine}' is offline (pass --local to run locally)"
                    )

        p_workers = args.pytest_workers if args.pytest_workers is not None else ("0" if args.no_xdist else None)

        if target_machine:
            out = run_remote_verify(
                root=root,
                job_id=suite_id,
                worktree=worktree,
                machine_id=target_machine,
                base_override=args.base,
                no_baseline=bool(args.no_baseline),
                components_override=comps_override,
                pytest_workers=p_workers,
                vitest_workers=args.vitest_workers,
                timeout=args.timeout,
                no_queue=bool(getattr(args, "no_queue", False)),
                keep_pane=bool(getattr(args, "keep_pane", False)),
                project_slug=project_slug,
                scope="full",
                standalone_out=out_dir,
            )
            print(json.dumps(out))
            rc = 0 if out.get("status") == "PASS" else 1
        else:
            exec_args = argparse.Namespace(
                job_id=suite_id,
                project=project_slug,
                base=args.base,
                no_baseline=bool(args.no_baseline),
                timeout=args.timeout,
                components=",".join(comps_override) if comps_override else None,
                pytest_workers=args.pytest_workers,
                no_xdist=bool(args.no_xdist),
                vitest_workers=args.vitest_workers,
                standalone_out=str(out_dir),
                uncapped_workers=False,
                full=True,
                affected=False,
                scope="full",
            )
            if getattr(args, "no_queue", False):
                rc = _execute_verify(exec_args, root, worktree)
            else:
                with acquire_verify_slot(project_slug, suite_id, worktree):
                    rc = _execute_verify(exec_args, root, worktree)

        latest_md = root / "factory" / "suite-runs" / "latest.md"
        verify_md = out_dir / "verify.md"
        if not custom_out and verify_md.exists():
            atomic_write_text(latest_md, verify_md.read_text(encoding="utf-8", errors="replace"))

        if rc != 0 and get_herdr_config().get("notify_verify_fail", True):
            notify(
                f"Factory: full suite FAIL ({project_slug})",
                f"verify-suite ({short_sha}) failed",
                sound="request",
            )
        return rc
    finally:
        if temp_wt is not None and temp_wt.exists():
            subprocess.run(
                ["git", "-C", str(root), "worktree", "remove", "--force", str(temp_wt)],
                capture_output=True,
                text=True,
            )


def cmd_machines(args: argparse.Namespace) -> int:
    root: Path | None = None
    try:
        root = _resolve_repo_for_cli(args.root, args.project)
    except Exception:
        root = None
    out = inspect_all_machines(root)
    if args.json:
        print(json.dumps(out, indent=2))
        return 0
    if not out["machines"]:
        print("No remote machines configured in ~/.factory-kit/config.toml, factory/config.json, or `hc machine ls`.")
        return 0
    if out["project_verify_machine"]:
        print(f"Project default verify machine: {out['project_verify_machine']}")
    for m in out["machines"]:
        state = "online" if m["online"] else m["status"]
        rp = f" | root={m['project_root_path']}" if m.get("project_root_path") else ""
        pw = f" | pytest={m['pytest_workers']}" if m.get("pytest_workers") else ""
        print(f"  - {m['id']} (hc={m['hc_machine']}): {state}{pw}{rp}")
    return 0


def cmd_check_evidence_ready(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_check_evidence_ready(root)
    print(json.dumps(out))
    return 0


def cmd_lock_acquire(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    rc, out = workflow_lock_acquire(
        root,
        job_id=args.job_id,
        agent=args.agent,
        owner_pid=args.owner_pid,
        stale_seconds=int(args.stale_seconds),
    )
    print(json.dumps(out))
    return rc


def cmd_lock_record_pids(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    pids = [int(p.strip()) for p in args.pids.split(",") if p.strip()]
    out = workflow_lock_record_pids(root, job_id=args.job_id, pids=pids)
    print(json.dumps(out))
    return 0


def cmd_lock_release(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    rc, out = workflow_lock_release(
        root,
        job_id=args.job_id,
        kill_servers=bool(args.kill_servers),
        force=bool(args.force),
    )
    print(json.dumps(out))
    return rc


def cmd_auth_refresh(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    rc, out = workflow_auth_refresh(
        root,
        role=args.role,
        base_url=args.base_url,
        out_path_arg=args.out,
    )
    if out:
        print(json.dumps(out))
    return rc


def cmd_guard(args: argparse.Namespace) -> int:
    return run_guard_stdin(runtime=getattr(args, "runtime", "auto"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="factory-kit", description="Shared multi-project factory control plane")
    parser.add_argument("--version", action="version", version=f"factory-kit {__version__}")
    parser.add_argument("--root", help="Explicit target repository root")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Auto-detect stack/forge and initialize factory/ in a repo")
    p_init.add_argument("path", nargs="?", default=".", help="Target repo path (default: .)")
    p_init.add_argument("--stack", choices=("python-ts", "dotnet", "generic"))
    p_init.add_argument("--forge", choices=("github", "azure", "manual"))
    p_init.add_argument("--base", help="Base branch (e.g. origin/dev or origin/main)")
    p_init.add_argument("--slug")
    p_init.add_argument("--name")
    p_init.add_argument("--with-adr", action="store_true", help="Create docs/adr/TEMPLATE.md and README.md if missing")
    p_init.add_argument("--local", action="store_true", help="Also copy .claude/agents and skills into the repo")
    p_init.add_argument("--no-exclude", action="store_true", help="Do not update .git/info/exclude")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config.json / project.md")

    p_reg = sub.add_parser("register", help="Register an existing factory repo into ~/.factory-kit without editing it")
    p_reg.add_argument("path")
    p_reg.add_argument("--slug")
    p_reg.add_argument("--name")
    p_reg.add_argument("--stack", choices=("python-ts", "dotnet", "generic"))
    p_reg.add_argument("--forge", choices=("github", "azure", "manual"))
    p_reg.add_argument("--base")

    p_ins = sub.add_parser("install", help="Install shared agents, skill, and guard hook globally")
    p_ins.add_argument("--target", choices=("claude", "antigravity", "all"), default="claude")
    p_ins.add_argument("--claude-dir", help="Target Claude config dir (default: ~/.claude)")
    p_ins.add_argument(
        "--antigravity-dir",
        help="Target Antigravity plugin dir (default: ~/.gemini/config/plugins/factory-kit)",
    )
    p_ins.add_argument("--hook-command", help="Override guard command placed in hook configs")
    p_ins.add_argument("--dry-run", action="store_true")

    sub.add_parser("doctor", help="Check local toolchains, DB health, and Claude setup")

    p_ing = sub.add_parser("ingest", help="Re-ingest board.json + events.jsonl into the shared database")
    p_ing.add_argument("--project")

    p_srv = sub.add_parser("serve", help="Run FastAPI dashboard + live SSE server")
    p_srv.add_argument("--host")
    p_srv.add_argument("--port", type=int)
    p_srv.add_argument("--database-url")
    p_srv.add_argument("--no-watch", action="store_true")

    p_dm = sub.add_parser("daemon", help="Manage macOS launchd background service for `factory-kit serve`")
    dm_sub = p_dm.add_subparsers(dest="daemon_action", required=True)
    p_dm_ins = dm_sub.add_parser("install", help="Install and start launchd service")
    p_dm_ins.add_argument("--host")
    p_dm_ins.add_argument("--port", type=int)
    p_dm_ins.add_argument("--database-url")
    dm_sub.add_parser("uninstall", help="Stop and remove launchd service")
    dm_sub.add_parser("restart", help="Restart launchd service")
    dm_sub.add_parser("status", help="Show daemon status and health")
    p_dm_log = dm_sub.add_parser("logs", help="View daemon stdout/stderr logs")
    p_dm_log.add_argument("--lines", type=int, default=100)
    p_dm_log.add_argument("--stream", choices=("stderr", "stdout"), default="stderr")
    p_dm_log.add_argument("--follow", "-f", action="store_true")

    p_open = sub.add_parser("open", help="Open the running dashboard in default browser")
    p_open.add_argument("--host")
    p_open.add_argument("--port", type=int)

    p_hd = sub.add_parser("herdr", help="Herdr integration and Companion Mod helpers")
    hd_sub = p_hd.add_subparsers(dest="herdr_action", required=True)
    hd_sub.add_parser("snippet", help="Print ~/.config/herdr/config.toml sidebar snippet")
    hd_sub.add_parser("status", help="Show Herdr connection and live agent list")
    p_hd_ins = hd_sub.add_parser("install-mod", help="Install the Factory Kit Companion Mod into Herdr.app")
    p_hd_ins.add_argument("--herdr-app-home", help="Target Herdr.app config directory (default: ~/.config/herdr-app)")
    p_hd_ins.add_argument("--api-base", help="Override daemon URL stored in mod config.json")
    p_hd_ins.add_argument("--no-check", action="store_true", help="Skip running `herdr-app check` after install")
    p_hd_un = hd_sub.add_parser("uninstall-mod", help="Remove the Factory Kit Companion Mod from Herdr.app")
    p_hd_un.add_argument("--herdr-app-home", help="Target Herdr.app config directory (default: ~/.config/herdr-app)")
    p_hd_ms = hd_sub.add_parser("mod-status", help="Show Factory Kit Companion Mod installation status")
    p_hd_ms.add_argument("--herdr-app-home", help="Target Herdr.app config directory (default: ~/.config/herdr-app)")

    p_st = sub.add_parser("stats", help="Show cross-project job statistics")
    p_st.add_argument("--project")
    p_st.add_argument("--json", action="store_true")

    p_lc = sub.add_parser("list-checks", help="List open/failed manual checks across projects")
    p_lc.add_argument("--project")
    p_lc.add_argument("--status", choices=("open", "all"), default="open")
    p_lc.add_argument("--json", action="store_true")

    p_ij = sub.add_parser("init-job", help="Create a new factory job in board.json")
    p_ij.add_argument("--project")
    p_ij.add_argument("--slug", required=True)
    p_ij.add_argument("--title", required=True)
    p_ij.add_argument("--idea-slug")
    p_ij.add_argument("--idea-n", type=int)
    p_ij.add_argument("--idea-m", type=int)
    p_ij.add_argument("--feature-file")
    p_ij.add_argument("--feature")
    p_ij.add_argument("--ui", action="store_true")
    p_ij.add_argument("--profile", help="Optional multi-runtime routing profile (e.g. inline, cross-review)")
    p_ij.add_argument("--route", action="append", help="Per-role runtime override (e.g. principal=codex,builder=agy-gemini)")

    p_plrt = sub.add_parser("plan-route", help="Resolve role->runtime routing plan and run preflight checks")
    p_plrt.add_argument("job_id", nargs="?")
    p_plrt.add_argument("--project")
    p_plrt.add_argument("--profile", help="Override routing profile name")
    p_plrt.add_argument("--route", action="append", help="Override role=runtime (repeatable or comma-separated)")
    p_plrt.add_argument("--save", action="store_true", help="Persist resolved route to JOB/route.json and board.json")

    p_srt = sub.add_parser("set-route", help="Persist routing profile/overrides for a job (e.g. at spec-review or rework)")
    p_srt.add_argument("job_id")
    p_srt.add_argument("--project")
    p_srt.add_argument("--profile", help="Routing profile name")
    p_srt.add_argument("--route", action="append", help="Override role=runtime (repeatable or comma-separated)")

    p_disp = sub.add_parser("dispatch", help="Dispatch one factory role to an external CLI runtime via Herdr (`hc`)")
    p_disp.add_argument("job_id")
    p_disp.add_argument("--role", required=True, help=f"Factory role ({', '.join(VALID_ROLES)})")
    p_disp.add_argument("--round", type=int, help="Round number (0 for spec_writer, 1+ for build/review)")
    p_disp.add_argument("--worktree", help="Worktree path (required for build/review roles; defaults to job.worktree)")
    p_disp.add_argument("--project")
    p_disp.add_argument("--profile", help="Temporary routing profile override for this dispatch")
    p_disp.add_argument("--route", action="append", help="Temporary role=runtime override for this dispatch")
    p_disp.add_argument("--picked-reviewers", help="Comma-separated picked reviewers list (passed into review brief)")
    p_disp.add_argument("--note", help="Optional one-line note appended to the brief")
    p_disp.add_argument("--timeout", type=int, help="Override dispatch timeout in seconds")
    p_disp.add_argument("--keep-pane", action="store_true", help="Keep the Herdr terminal alive after completion")
    p_disp.add_argument("--close-pane", action="store_true", help="Force-close the Herdr terminal after completion")
    p_disp.add_argument("--show-tab", action="store_true", help="Promote background child terminal into a visible Herdr tab")
    p_disp.add_argument("--dry-run", action="store_true", help="Generate brief and print launch plan without invoking hc")

    p_tr = sub.add_parser("transition", help="Transition a job stage and log duration/event")
    p_tr.add_argument("job_id")
    p_tr.add_argument("--project")
    p_tr.add_argument("--stage", required=True)
    p_tr.add_argument("--round", type=int)
    p_tr.add_argument("--decision")
    p_tr.add_argument("--pr")
    p_tr.add_argument("--draft-pr", type=parse_bool_flag)
    p_tr.add_argument("--note")
    p_tr.add_argument("--clear-note", action="store_true")
    p_tr.add_argument("--skip-gate")

    p_sr = sub.add_parser("set-review", help="Record reviewer verdict on current round")
    p_sr.add_argument("job_id")
    p_sr.add_argument("--project")
    p_sr.add_argument("--reviewer", required=True)
    p_sr.add_argument("--verdict", required=True)

    p_cr = sub.add_parser("close-round", help="Close current review round into history")
    p_cr.add_argument("job_id")
    p_cr.add_argument("--project")
    p_cr.add_argument("--head-sha")

    p_ac = sub.add_parser("add-check", help="Register a post-build manual check on a job")
    p_ac.add_argument("job_id")
    p_ac.add_argument("--project")
    p_ac.add_argument("--ac", required=True)
    p_ac.add_argument("--text", required=True)
    p_ac.add_argument("--how", required=True)

    p_uc = sub.add_parser("update-check", help="Update a manual check status")
    p_uc.add_argument("job_id")
    p_uc.add_argument("--project")
    p_uc.add_argument("--ac", required=True)
    p_uc.add_argument("--status", required=True)
    p_uc.add_argument("--note")

    p_vc = sub.add_parser("verify-check", help="Mark one open check verified")
    p_vc.add_argument("job_id")
    p_vc.add_argument("ac")
    p_vc.add_argument("--project")
    p_vc.add_argument("--note")

    p_fc = sub.add_parser("fail-check", help="Mark one check failed")
    p_fc.add_argument("job_id")
    p_fc.add_argument("ac")
    p_fc.add_argument("--project")
    p_fc.add_argument("--note")

    p_va = sub.add_parser("verify-all", help="Mark all open checks on a job verified")
    p_va.add_argument("job_id")
    p_va.add_argument("--project")
    p_va.add_argument("--note")

    p_sg = sub.add_parser("check-spec-gate", help="Evaluate whether a job auto-advances past spec-review")
    p_sg.add_argument("job_id")
    p_sg.add_argument("--project")

    p_pr = sub.add_parser("plan-review", help="Deterministically pick reviewers for round N")
    p_pr.add_argument("job_id")
    p_pr.add_argument("--project")
    p_pr.add_argument("--worktree", required=True)
    p_pr.add_argument("--round", type=int, required=True)
    p_pr.add_argument("--base")

    p_rg = sub.add_parser("risk-gate", help="Run deterministic risk gate and write decision.md")
    p_rg.add_argument("job_id")
    p_rg.add_argument("--project")
    p_rg.add_argument("--worktree", required=True)
    p_rg.add_argument("--base")

    p_kf = sub.add_parser("check-known-failures", help="Match failed test IDs against known-failures.txt")
    p_kf.add_argument("--project")
    p_kf.add_argument("--component")
    p_kf.add_argument("--tests", nargs="*")
    p_kf.add_argument("--stdin", action="store_true")

    p_sy = sub.add_parser("sync", help="Sync PR states across registered repos")
    p_sy.add_argument("--project")
    p_sy.add_argument("--dry-run", action="store_true")
    p_sy.add_argument("--mark-merged")
    p_sy.add_argument("--pr")

    p_tr_cmd = sub.add_parser("tracker", help="Sync ADR tasks and slice specs with external ticket trackers (ClickUp, Monday)")
    tr_sub = p_tr_cmd.add_subparsers(dest="tracker_action", required=True)

    p_tr_st = tr_sub.add_parser("status", help="Show tracker configuration and link counts for a project")
    p_tr_st.add_argument("--project")

    p_tr_md = tr_sub.add_parser("mode", help="Switch tracker sync_mode between auto and manual")
    p_tr_md.add_argument("sync_mode", choices=("auto", "manual"))
    p_tr_md.add_argument("--project")

    p_tr_di = tr_sub.add_parser("discover", help="Read-only discovery of remote tracker lists/boards and statuses")
    p_tr_di.add_argument("--project")
    p_tr_di.add_argument("--workspace-id")

    p_tr_in = tr_sub.add_parser("inspect", help="Inspect remote tracker list/board and print valid status names")
    p_tr_in.add_argument("--project")

    p_tr_pl = tr_sub.add_parser("pull", help="Pull a ClickUp/Monday ticket into a new factory job (or backlog)")
    p_tr_pl.add_argument("ticket", help="ClickUp/Monday task URL or external ID")
    p_tr_pl.add_argument("--project")
    p_tr_pl.add_argument("--slug", help="Override generated job slug")
    p_tr_pl.add_argument("--backlog", action="store_true", help="Append to factory/backlog.md instead of init-job")
    p_tr_pl.add_argument("--dry-run", action="store_true", help="Preview extracted ticket markdown without writing")

    p_tr_sy = tr_sub.add_parser("sync", help="Sync ADR parent tasks and slice/standalone job specs to tracker")
    p_tr_sy.add_argument("--project")
    p_tr_sy.add_argument("--job", help="Sync only a single job ID (and its parent ADR if multi-slice)")
    p_tr_sy.add_argument("--active-only", action="store_true", help="Only sync jobs not yet merged/failed")
    p_tr_sy.add_argument("--dry-run", action="store_true", help="Preview tasks/subtasks without calling write APIs")
    p_tr_sy.add_argument("--force", action="store_true", help="Force update even when content hash is unchanged")
    p_tr_sy.add_argument("--recreate", action="store_true", help="Recreate remote task if linked external_id is 404")

    p_tr_lk = tr_sub.add_parser("link", help="Link an existing tracker task ID to a job")
    p_tr_lk.add_argument("job_id")
    p_tr_lk.add_argument("external_id")
    p_tr_lk.add_argument("--url")
    p_tr_lk.add_argument("--parent-id")
    p_tr_lk.add_argument("--project")

    p_tr_la = tr_sub.add_parser("link-adr", help="Link an existing tracker task ID to an idea ADR")
    p_tr_la.add_argument("idea_slug")
    p_tr_la.add_argument("external_id")
    p_tr_la.add_argument("--url")
    p_tr_la.add_argument("--project")

    p_vf = sub.add_parser("verify", help="Run verification suite for a job (affected or full; locally or on a remote hc machine)")
    p_vf.add_argument("job_id")
    p_vf.add_argument("--worktree", required=True)
    p_vf.add_argument("--project")
    p_vf.add_argument("--base")
    p_vf.add_argument("--no-baseline", action="store_true")
    p_vf.add_argument("--timeout", type=int)
    p_vf.add_argument("--components", help="Comma-separated components override")
    p_vf.add_argument("--pytest-workers", help="Pass pytest -n workers")
    p_vf.add_argument("--no-xdist", action="store_true", help="Disable pytest-xdist (-n 0)")
    p_vf.add_argument("--vitest-workers", help="Pass vitest --maxWorkers")
    p_vf.add_argument("--scope", choices=("full", "affected"), help="Override verify scope (default from factory/config.json, else full)")
    p_vf.add_argument("--full", action="store_true", help="Shorthand for --scope full (run complete test suites)")
    p_vf.add_argument("--affected", action="store_true", help="Shorthand for --scope affected (run only tests affected by diff)")
    p_vf.add_argument("--no-queue", action="store_true", help="Bypass cross-repo Global Verify Queue")
    p_vf.add_argument("--machine", help="Run verification on a configured remote `hc` machine")
    p_vf.add_argument("--local", action="store_true", help="Force local verification even if remote.verify_machine is set")
    p_vf.add_argument("--keep-pane", action="store_true", help="Keep remote verify hc terminal alive after completion")
    p_vf.add_argument("--standalone-out", help="Internal: write verify.md/log/summary into a standalone dir without board.json mutation")
    p_vf.add_argument("--uncapped-workers", action="store_true", help="Internal: honor remote machine worker overrides")

    p_vs = sub.add_parser("verify-suite", help="Explicitly run the full test suite on HEAD, a git ref, or a worktree (locally or remotely)")
    p_vs.add_argument("--project")
    p_vs.add_argument("--worktree", help="Run full suite on an existing worktree path (default: repo root)")
    p_vs.add_argument("--ref", help="Checkout a temporary detached worktree at this git ref (e.g. origin/dev) and run full suite")
    p_vs.add_argument("--base", help="Base ref for baseline comparison (default: policy.base_branch)")
    p_vs.add_argument("--components", help="Comma-separated components to run (default: all configured components)")
    p_vs.add_argument("--no-baseline", action="store_true", help="Skip baseline re-check (compare against known-failures.txt only)")
    p_vs.add_argument("--timeout", type=int)
    p_vs.add_argument("--pytest-workers", help="Pass pytest -n workers")
    p_vs.add_argument("--no-xdist", action="store_true", help="Disable pytest-xdist (-n 0)")
    p_vs.add_argument("--vitest-workers", help="Pass vitest --maxWorkers")
    p_vs.add_argument("--machine", help="Run full suite on a configured remote `hc` machine")
    p_vs.add_argument("--local", action="store_true", help="Force local full suite even if remote.verify_machine is set")
    p_vs.add_argument("--no-queue", action="store_true", help="Bypass cross-repo Global Verify Queue")
    p_vs.add_argument("--keep-pane", action="store_true", help="Keep remote verify hc terminal alive after completion")
    p_vs.add_argument("--out", help="Write suite report into this directory instead of factory/suite-runs/<timestamp>-<sha>")

    p_mc = sub.add_parser("machines", help="Inspect configured remote machines and live `hc machine ls` status")
    p_mc.add_argument("--project")
    p_mc.add_argument("--json", action="store_true")

    p_ce = sub.add_parser("check-evidence-ready", help="Check whether valid Playwright storageState exists")
    p_ce.add_argument("--project")

    p_la = sub.add_parser("lock-acquire", help="Acquire singleton local app lock")
    p_la.add_argument("job_id")
    p_la.add_argument("--agent", required=True)
    p_la.add_argument("--owner-pid", type=int)
    p_la.add_argument("--stale-seconds", type=int, default=3600)
    p_la.add_argument("--project")

    p_lp = sub.add_parser("lock-record-pids", help="Record started app server PIDs in factory/app.lock")
    p_lp.add_argument("job_id")
    p_lp.add_argument("--pids", required=True)
    p_lp.add_argument("--project")

    p_lr = sub.add_parser("lock-release", help="Release singleton local app lock")
    p_lr.add_argument("job_id")
    p_lr.add_argument("--kill-servers", action="store_true")
    p_lr.add_argument("--force", action="store_true")
    p_lr.add_argument("--project")

    p_ar = sub.add_parser("auth-refresh", help="Refresh Playwright storageState using factory/auth-refresh.mjs")
    p_ar.add_argument("--role", default="admin")
    p_ar.add_argument("--base-url", default="http://localhost:5180")
    p_ar.add_argument("--out")
    p_ar.add_argument("--project")

    p_gd = sub.add_parser("guard", help="Run PreToolUse guardrail hook from stdin")
    p_gd.add_argument("--runtime", choices=("auto", "claude", "antigravity"), default="auto")

    p_se = sub.add_parser("search", help="Full-text search across persisted job artifacts (SQLite FTS5)")
    p_se.add_argument("query", help="Search keywords or quoted phrases")
    p_se.add_argument("--project", help="Restrict search to one project slug")
    p_se.add_argument("--limit", type=int, default=20)
    return parser


DISPATCH = {
    "init": cmd_init,
    "register": cmd_register,
    "install": cmd_install,
    "doctor": cmd_doctor,
    "ingest": cmd_ingest,
    "serve": cmd_serve,
    "daemon": cmd_daemon,
    "open": cmd_open,
    "herdr": cmd_herdr,
    "stats": cmd_stats,
    "list-checks": cmd_list_checks,
    "init-job": cmd_init_job,
    "plan-route": cmd_plan_route,
    "set-route": cmd_set_route,
    "dispatch": cmd_dispatch,
    "transition": cmd_transition,
    "set-review": cmd_set_review,
    "close-round": cmd_close_round,
    "add-check": cmd_add_check,
    "update-check": cmd_update_check,
    "verify-check": cmd_verify_check,
    "fail-check": cmd_fail_check,
    "verify-all": cmd_verify_all,
    "check-spec-gate": cmd_check_spec_gate,
    "plan-review": cmd_plan_review,
    "risk-gate": cmd_risk_gate,
    "check-known-failures": cmd_check_known_failures,
    "sync": cmd_sync,
    "tracker": cmd_tracker,
    "search": cmd_search,
    "verify": cmd_verify,
    "verify-suite": cmd_verify_suite,
    "machines": cmd_machines,
    "check-evidence-ready": cmd_check_evidence_ready,
    "lock-acquire": cmd_lock_acquire,
    "lock-record-pids": cmd_lock_record_pids,
    "lock-release": cmd_lock_release,
    "auth-refresh": cmd_auth_refresh,
    "guard": cmd_guard,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return DISPATCH[args.command](args)
    except (KeyError, ValueError, FileNotFoundError, PermissionError, TrackerError, HerdrError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
