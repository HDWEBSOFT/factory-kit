"""Setup, daemon, Herdr integration, diagnostics, reporting, and search CLI commands."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import select

from factory_kit import __version__
from factory_kit.adapters.herdr import herdr_status
from factory_kit.cleanup import cleanup_all_projects, cleanup_repo_worktrees
from factory_kit.cli.common import _ensure_git_info_exclude, _format_duration, _resolve_repo_for_cli, _templates_root
from factory_kit.config import (
    build_repo_config_dict,
    detect_project,
    get_config_path,
    get_database_url,
    get_home_dir,
    get_server_config,
    register_project_in_config,
)
from factory_kit.daemon import (
    daemon_status,
    install_daemon,
    open_dashboard,
    read_daemon_logs,
    restart_daemon,
    uninstall_daemon,
)
from factory_kit.db.models import Job, JobArtifact, JobCheck, JobTokenUsage, Project
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.dispatch.slots import get_dispatch_queue_state
from factory_kit.herdr_mod import herdr_mod_status, install_herdr_mod, uninstall_herdr_mod
from factory_kit.ingest import ingest_all, ingest_project, sync_projects_from_config
from factory_kit.search import search_artifacts
from factory_kit.token_usage.queries import aggregate_usage_stats, summarize_job_usage_compact
from factory_kit.verify_queue import get_verify_queue_state
from factory_kit.version import check_remote_versions, get_version_info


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


def _merge_usage_hooks(settings: dict[str, Any], usage_hook_cmd: str) -> tuple[dict[str, Any], bool]:
    hooks = settings.setdefault("hooks", {})
    changed = False
    for hook_event in ("SubagentStop", "Stop"):
        ev_list = hooks.setdefault(hook_event, [])
        if not isinstance(ev_list, list):
            ev_list = []
            hooks[hook_event] = ev_list
        already = any(
            isinstance(entry, dict)
            and any(
                isinstance(h, dict)
                and (
                    "factory-kit usage-hook" in str(h.get("command", ""))
                    or "factory_kit.cli usage-hook" in str(h.get("command", ""))
                )
                for h in (entry.get("hooks") or [])
            )
            for entry in ev_list
        )
        if not already:
            ev_list.append(
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": usage_hook_cmd,
                        }
                    ]
                }
            )
            changed = True
    return settings, changed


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
    usage_hook_cmd = (
        hook_cmd.replace(" guard", " usage-hook --runtime claude", 1)
        if " guard" in hook_cmd
        else "factory-kit usage-hook --runtime claude"
    )
    updated_settings, usage_hooks_added = _merge_usage_hooks(updated_settings, usage_hook_cmd)
    if hook_added:
        actions.append({"kind": "hook", "dst": str(settings_path), "command": hook_cmd})
    if usage_hooks_added:
        actions.append({"kind": "usage-hook", "dst": str(settings_path), "command": usage_hook_cmd})
    if hook_added or usage_hooks_added:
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
    agy_usage_hook_cmd = (
        hook_cmd.replace(" guard", " usage-hook --runtime antigravity", 1)
        if " guard" in hook_cmd
        else "factory-kit usage-hook --runtime antigravity"
    )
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
        },
        "factory-kit-usage": {
            "Stop": [
                {
                    "type": "command",
                    "command": agy_usage_hook_cmd,
                    "timeout": 10,
                }
            ]
        },
    }
    hooks_path = plugin_dir / "hooks.json"
    actions.append({"kind": "hook", "dst": str(hooks_path), "command": agy_hook_cmd})
    actions.append({"kind": "usage-hook", "dst": str(hooks_path), "command": agy_usage_hook_cmd})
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

    # Copy SKILL.md as a regular file (Antigravity `agy plugin list` skips symlinked SKILL.md entries).
    actions.append({"kind": "copy", "src": str(skill_src), "dst": str(skill_dst)})
    if not dry_run:
        skill_dst.parent.mkdir(parents=True, exist_ok=True)
        if skill_dst.is_symlink() or skill_dst.exists():
            skill_dst.unlink()
        shutil.copyfile(skill_src, skill_dst)

    return actions


_AGY_MIN_HOOK_VERSION: tuple[int, int, int] = (1, 6, 0)


def _parse_agy_version(raw: str | None) -> tuple[str | None, bool | None]:
    if not raw:
        return None, None
    m = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", str(raw))
    if not m:
        return None, None
    ver_str = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    ver_tuple = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return ver_str, ver_tuple >= _AGY_MIN_HOOK_VERSION


def _detect_agy_version(agy_bin: str | None) -> tuple[str | None, bool | None]:
    if not agy_bin:
        return None, None
    try:
        proc = subprocess.run([agy_bin, "--version"], capture_output=True, text=True, timeout=3.0, check=False)
        if proc.returncode == 0:
            return _parse_agy_version(proc.stdout.strip() or proc.stderr.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None, None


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
    for binary in ("factory-kit", "agy", "hc", "herdr-app", "python3", "uv", "git", "gh", "az", "dotnet", "node", "npm"):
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
    agy_skill_path = agy_dir / "skills" / "factory" / "SKILL.md"
    agy_skill = agy_skill_path.exists()
    agy_skill_symlink = agy_skill_path.is_symlink()
    agy_hooks = (agy_dir / "hooks.json").exists()
    agy_manifest = (agy_dir / "plugin.json").exists()
    agy_version, agy_hook_ok = _detect_agy_version(tools.get("agy"))
    agy_warnings: list[str] = []
    if agy_hook_ok is False:
        agy_warnings.append(
            f"Antigravity CLI {agy_version} denies empty PreToolUse hook outputs ({{}}). "
            "Run `agy update` to upgrade to >= 1.6.0."
        )
    if agy_skill_symlink:
        agy_warnings.append(
            "Antigravity plugin SKILL.md is a symlink (`agy plugin list` may hide symlinked skills). "
            "Re-run `factory-kit install --target antigravity`."
        )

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

    vinfo = get_version_info()
    report = {
        "version": __version__,
        "version_display": vinfo["display"],
        "commit": vinfo["commit"],
        "commit_short": vinfo["commit_short"],
        "dirty": vinfo["dirty"],
        "install_mode": vinfo["install_mode"],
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
            "skill_is_symlink": agy_skill_symlink,
            "agents": agy_agents,
            "agy_binary": tools.get("agy"),
            "agy_version": agy_version,
            "agy_hook_compatible": agy_hook_ok,
            "warnings": agy_warnings,
        },
        "daemon": daemon_status(),
        "herdr": {k: v for k, v in herdr_status().items() if k != "agents"}
        | {"agent_count": len(herdr_status().get("agents", []))},
        "herdr_mod": herdr_mod_status(),
        "verify_queue": get_verify_queue_state(),
        "dispatch_queue": get_dispatch_queue_state(),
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

        job_ids = [j.id for j, _ in rows]
        checks_map: dict[int, int] = {}
        for job_id in job_ids:
            cnt = len(
                session.execute(
                    select(JobCheck.id).where(JobCheck.job_id == job_id, JobCheck.status.in_(("open", "failed")))
                )
                .scalars()
                .all()
            )
            checks_map[job_id] = cnt

        usage_by_job: dict[int, list[JobTokenUsage]] = {jid: [] for jid in job_ids}
        if job_ids:
            for urow in session.execute(select(JobTokenUsage).where(JobTokenUsage.job_id.in_(job_ids))).scalars().all():
                usage_by_job.setdefault(urow.job_id, []).append(urow)
        usage_agg = aggregate_usage_stats(session, project=args.project)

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
                "usage": summarize_job_usage_compact(usage_by_job.get(j.id, [])),
                "pr": j.pr_url,
            }
            for j, p in rows
        ]

    if args.json:
        print(json.dumps({"total_jobs": len(out_rows), "usage": usage_agg, "jobs": out_rows}, indent=2))
        return 0

    if not out_rows:
        print("No jobs registered. Run `factory-kit register <repo>` or `factory-kit init`.")
        return 0

    from factory_kit.cli.usage_cmds import format_tokens, format_usd

    usage_hdr = (
        f" | llm={format_tokens(usage_agg['total_tokens'])} tok (~{format_usd(usage_agg['estimated_cost_usd'])})"
        if usage_agg["total_tokens"] > 0
        else ""
    )
    print(f"Factory Kit stats: {len(out_rows)} job(s){usage_hdr}")
    for r in out_rows:
        dur = (
            f"active={_format_duration(r['active_seconds'])} (wait={_format_duration(r['wait_seconds'])})"
            if r["active_seconds"] is not None
            else "active=-"
        )
        draft = " [DRAFT]" if r["draft_pr"] else ""
        ver = f" | verify={r['verify_status']}" if r["verify_status"] else ""
        u = r.get("usage")
        usg = f" | llm={format_tokens(u['total_tokens'])} (~{format_usd(u['estimated_cost_usd'])})" if u else ""
        pr = f" {r['pr']}" if r["pr"] else ""
        print(
            f"  [{r['project']}] {r['id']} | stage={r['stage']}{draft} | rounds={r['round']} | "
            f"decision={r['decision'] or '-'}{ver} | {dur}{usg} | open_checks={r['open_checks']}{pr}"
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


def cmd_cleanup(args: argparse.Namespace) -> int:
    include_failed = bool(getattr(args, "include_failed", False))
    include_remote = bool(getattr(args, "remote", False))
    delete_branches = bool(getattr(args, "delete_branches", False))
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    if getattr(args, "all_projects", False):
        out = cleanup_all_projects(
            include_failed=include_failed,
            include_remote=include_remote,
            delete_branches=delete_branches,
            dry_run=dry_run,
        )
        if as_json:
            print(json.dumps(out, indent=2))
            return 0
        tag = " [DRY-RUN]" if dry_run else ""
        print(
            f"Factory Kit cleanup{tag}: {out['total_local_removed']} local worktree(s), "
            f"{out['total_remote_removed']} remote worktree(s), "
            f"{out['total_branches_deleted']} branch(es)."
        )
        for p in out["projects"]:
            rem_cnt = sum(len(m["removed"]) for m in p["remote"])
            if p["local_removed"] or p["local_skipped"] or rem_cnt or p["branches_deleted"] or p["errors"]:
                print(
                    f"  [{p['project']}] local_removed={len(p['local_removed'])} "
                    f"local_skipped={len(p['local_skipped'])} remote_removed={rem_cnt} "
                    f"branches_deleted={len(p['branches_deleted'])}"
                )
        return 0

    root = _resolve_repo_for_cli(args.root, getattr(args, "project", None))
    out = cleanup_repo_worktrees(
        root,
        include_failed=include_failed,
        include_remote=include_remote,
        delete_branches=delete_branches,
        dry_run=dry_run,
    )
    if as_json:
        print(json.dumps(out, indent=2))
        return 0
    tag = " [DRY-RUN]" if dry_run else ""
    rem_cnt = sum(len(m["removed"]) for m in out["remote"])
    print(
        f"Cleanup{tag} ({root.name}): local_removed={len(out['local_removed'])}, "
        f"local_skipped={len(out['local_skipped'])}, remote_removed={rem_cnt}, "
        f"branches_deleted={len(out['branches_deleted'])}"
    )
    for item in out["local_removed"]:
        print(f"  - local worktree: {item['job_id']} ({item['stage']})")
    for item in out["local_skipped"]:
        print(f"  ! skipped local: {item['job_id']} ({item['reason']})")
    for m in out["remote"]:
        for item in m["removed"]:
            print(f"  - remote [{m['machine']}]: {item['job_id']} ({item['stage']})")
        for err in m["errors"]:
            print(f"  ! remote [{m['machine']}] error: {err}")
    for err in out["errors"]:
        print(f"  ! error: {err}")
    return 0


def cmd_version(args: argparse.Namespace) -> int:
    info = get_version_info()
    remotes: list[dict[str, Any]] | None = None
    if getattr(args, "remotes", False):
        root: Path | None = None
        try:
            root = _resolve_repo_for_cli(args.root, getattr(args, "project", None))
        except Exception:
            root = None
        remotes = check_remote_versions(info, root=root)

    if getattr(args, "json", False):
        payload: dict[str, Any] = dict(info)
        if remotes is not None:
            payload["remotes"] = remotes
        print(json.dumps(payload, indent=2))
        return 0

    print(f"factory-kit {info['display']}")
    print(f"  install_mode: {info['install_mode']}")
    if info.get("commit"):
        dirty_tag = " (dirty)" if info.get("dirty") else ""
        print(f"  commit:       {info['commit']}{dirty_tag}")
    print(f"  python:       {info['python']}")
    print(f"  package:      {info['package_path']}")

    if remotes is not None:
        if not remotes:
            print("  remotes:      none configured")
        else:
            print("  remotes:")
            for r in remotes:
                if not r["online"]:
                    print(f"    - {r['id']} (hc={r['hc_machine']}): {r['status']}")
                    continue
                sync_label = (
                    "in_sync"
                    if r["in_sync"] is True
                    else ("out_of_sync" if r["in_sync"] is False else "unknown")
                )
                print(f"    - {r['id']} (hc={r['hc_machine']}): {r['display']} [{sync_label}]")
                if r.get("upgrade_cmd"):
                    print(f"      upgrade: {r['upgrade_cmd']}")
    return 0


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
