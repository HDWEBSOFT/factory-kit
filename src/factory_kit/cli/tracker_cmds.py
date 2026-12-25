"""External ticket tracker (ClickUp, Monday) and forge PR sync CLI commands."""

from __future__ import annotations

import argparse
import json

from factory_kit.adapters.forge import sync_project
from factory_kit.cli.common import _resolve_project_from_cwd
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import sync_projects_from_config
from factory_kit.tracker_sync import (
    discover_project_tracker_lists,
    get_project_tracker_status,
    inspect_project_tracker,
    link_entity_to_tracker,
    pull_ticket_to_factory,
    set_project_tracker_mode,
    sync_project_tracker,
)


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
