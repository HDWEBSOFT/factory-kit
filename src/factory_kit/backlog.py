"""Parse factory/backlog.md and factory/ideas/*.adr.md into structured dashboard views."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from factory_kit.db.models import Job, Project

_CHECKBOX_RE = re.compile(r"^\s*-\s*\[([ xX])\]\s+(.+?)\s*$")
_SLICE_RE = re.compile(r"^\[([a-zA-Z0-9._-]+)\s+(\d+)/(\d+)\]\s+(.*)$")
_JOB_ARROW_RE = re.compile(r"\s*(?:→|->)\s*(\d{3}-[a-zA-Z0-9._-]+)\s*$")
_ADR_TAG_RE = re.compile(r"\(\s*adr:\s*([^)]+?)\s*\)", re.IGNORECASE)
_EVIDENCE_TAG_RE = re.compile(r"\(\s*evidence:\s*([^)]+?)\s*\)", re.IGNORECASE)
_TICKET_TAG_RE = re.compile(
    r"\(\s*ticket:\s*([a-zA-Z0-9_-]+):([^\s)]+)(?:\s+(https?://[^\s)]+))?\s*\)",
    re.IGNORECASE,
)
_AFTER_JOB_RE = re.compile(r"\bafter\s+(\d{3}-[a-zA-Z0-9._-]+)\s+is\s+merged\b", re.IGNORECASE)
_EVIDENCE_JOB_FILE_RE = re.compile(
    r"(?:^|[\s,(])(?:factory/)?jobs/(\d{3}-[a-zA-Z0-9._-]+)/([a-zA-Z0-9._/-]+\.(?:md|log|txt|json|xml))"
)
_HEADING_RE = re.compile(r"^\s*#\s+(.+?)\s*$")
_ADR_STATUS_RE = re.compile(r"^\s*(?:-\s*)?(?:\*\*)?Status(?:\*\*)?:\s*(.+?)\s*$", re.IGNORECASE)


def _normalize_adr_rel_path(raw: str) -> str:
    clean = raw.strip().replace("\\", "/").lstrip("/")
    if clean.startswith("factory/"):
        clean = clean[len("factory/") :]
    return clean


def _safe_factory_markdown_path(project_root: Path, rel_path: str) -> Path | None:
    """Resolve a markdown file strictly within <project_root>/factory/ideas/."""
    clean = _normalize_adr_rel_path(rel_path)
    if not clean or clean.startswith("/") or "\\" in clean:
        return None
    parts = [p for p in clean.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    if parts[0] != "ideas" or not parts[-1].lower().endswith(".md"):
        return None
    ideas_dir = (project_root / "factory" / "ideas").resolve()
    candidate = (project_root / "factory" / "/".join(parts)).resolve()
    if not candidate.is_relative_to(ideas_dir):
        return None
    if candidate.exists() and candidate.is_file():
        return candidate
    return None


def _extract_markdown_meta(path: Path) -> tuple[str | None, str | None]:
    """Read the first H1 heading and optional Status line from an ADR markdown file."""
    title: str | None = None
    status: str | None = None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    for line in text.splitlines()[:40]:
        if title is None:
            m = _HEADING_RE.match(line)
            if m:
                title = m.group(1).strip()
                continue
        if status is None:
            ms = _ADR_STATUS_RE.match(line)
            if ms:
                status = ms.group(1).strip().strip("*").strip()
        if title and status:
            break
    return title, status


def _parse_evidence_refs(raw: str) -> list[dict[str, str | None]]:
    refs: list[dict[str, str | None]] = []
    seen: set[tuple[str | None, str | None, str]] = set()
    for part in raw.split(","):
        chunk = part.strip()
        if not chunk:
            continue
        m = _EVIDENCE_JOB_FILE_RE.search(chunk)
        if m:
            job_id = m.group(1)
            artifact = m.group(2)
            key = (job_id, artifact, chunk)
            if key not in seen:
                seen.add(key)
                refs.append({"label": chunk, "job_id": job_id, "artifact": artifact})
        else:
            key = (None, None, chunk)
            if key not in seen:
                seen.add(key)
                refs.append({"label": chunk, "job_id": None, "artifact": None})
    return refs


def read_idea_document(project_root: Path, rel_path: str) -> dict[str, Any] | None:
    """Safely read an ADR markdown file from <project_root>/factory/ideas/."""
    path = _safe_factory_markdown_path(project_root, rel_path)
    if path is None:
        return None
    content = path.read_text(encoding="utf-8", errors="replace")
    title, status = _extract_markdown_meta(path)
    clean_rel = _normalize_adr_rel_path(rel_path)
    return {
        "rel_path": clean_rel,
        "title": title or path.stem,
        "status": status,
        "size": path.stat().st_size,
        "content": content,
    }


def parse_project_backlog(
    *,
    project_slug: str,
    project_name: str,
    project_root: Path,
    job_stages: dict[str, str],
    idea_slice_jobs: dict[tuple[str, int], tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Parse factory/backlog.md and factory/ideas/*.adr.md for one project."""
    backlog_file = project_root / "factory" / "backlog.md"
    ideas_dir = project_root / "factory" / "ideas"
    slice_jobs_map = dict(idea_slice_jobs or {})

    raw_items: list[dict[str, Any]] = []
    if backlog_file.exists() and backlog_file.is_file():
        try:
            lines = backlog_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        in_fence = False
        for lineno, raw_line in enumerate(lines, start=1):
            stripped = raw_line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            m = _CHECKBOX_RE.match(raw_line)
            if not m:
                continue
            done = m.group(1).lower() == "x"
            body = m.group(2).strip()
            if "<slug>" in body and "<text>" in body:
                continue

            job_id: str | None = None
            m_job = _JOB_ARROW_RE.search(body)
            if m_job:
                job_id = m_job.group(1)
                body = body[: m_job.start()].rstrip()

            adr_path: str | None = None
            m_adr = _ADR_TAG_RE.search(body)
            if m_adr:
                adr_path = _normalize_adr_rel_path(m_adr.group(1))
                body = (body[: m_adr.start()] + body[m_adr.end() :]).strip()

            evidence: list[dict[str, str | None]] = []
            for m_ev in list(_EVIDENCE_TAG_RE.finditer(body)):
                evidence.extend(_parse_evidence_refs(m_ev.group(1)))
            if evidence:
                body = _EVIDENCE_TAG_RE.sub("", body).strip()

            ticket: dict[str, str | None] | None = None
            m_tkt = _TICKET_TAG_RE.search(body)
            if m_tkt:
                ticket = {
                    "provider": m_tkt.group(1).lower(),
                    "external_id": m_tkt.group(2),
                    "url": m_tkt.group(3),
                }
                body = (body[: m_tkt.start()] + body[m_tkt.end() :]).strip()

            idea_slug: str | None = None
            slice_n: int | None = None
            slice_m: int | None = None
            m_slice = _SLICE_RE.match(body)
            if m_slice:
                idea_slug = m_slice.group(1)
                slice_n = int(m_slice.group(2))
                slice_m = int(m_slice.group(3))
                body = m_slice.group(4).strip()

            # Clean stray trailing punctuation/spaces left after stripping tags
            clean_text = re.sub(r"\s{2,}", " ", body).strip()

            # Detect explicit "after <job-id> is merged" dependencies
            depends_on_jobs = list(dict.fromkeys(_AFTER_JOB_RE.findall(clean_text)))

            job_stage = job_stages.get(job_id) if job_id else None
            if idea_slug and slice_n is not None and job_id and (idea_slug, slice_n) not in slice_jobs_map:
                slice_jobs_map[(idea_slug, slice_n)] = (job_id, job_stage or "unknown")

            adr_file = _safe_factory_markdown_path(project_root, adr_path) if adr_path else None
            raw_items.append(
                {
                    "id": f"{project_slug}:L{lineno}",
                    "project": project_slug,
                    "project_name": project_name,
                    "line": lineno,
                    "done": done,
                    "text": clean_text,
                    "idea_slug": idea_slug,
                    "slice_n": slice_n,
                    "slice_m": slice_m,
                    "adr_path": adr_path,
                    "adr_exists": adr_file is not None,
                    "job_id": job_id,
                    "job_stage": job_stage,
                    "evidence": evidence,
                    "ticket": ticket,
                    "depends_on_jobs": depends_on_jobs,
                }
            )

    # Index backlog items by (idea_slug, slice_n) for slice dependency resolution
    slice_items: dict[tuple[str, int], dict[str, Any]] = {}
    for item in raw_items:
        if item["idea_slug"] and item["slice_n"] is not None:
            slice_items[(item["idea_slug"], item["slice_n"])] = item

    first_open_assigned = False
    first_ready_assigned = False
    items: list[dict[str, Any]] = []
    for item in raw_items:
        blockers: list[dict[str, Any]] = []
        if not item["done"]:
            # 1. Check previous slice dependency (slice n > 1 requires slice n-1 merged)
            if item["idea_slug"] and item["slice_n"] is not None and item["slice_n"] > 1:
                prev_n = item["slice_n"] - 1
                prev_item = slice_items.get((item["idea_slug"], prev_n))
                prev_job = slice_jobs_map.get((item["idea_slug"], prev_n))
                if prev_item is not None and not prev_item["done"]:
                    blockers.append(
                        {
                            "type": "slice",
                            "idea_slug": item["idea_slug"],
                            "slice_n": prev_n,
                            "job_id": None,
                            "stage": "open",
                            "reason": f"Waiting for slice {prev_n}/{item['slice_m']} (still open)",
                        }
                    )
                elif prev_job is not None:
                    p_job_id, p_stage = prev_job
                    if p_stage != "merged":
                        blockers.append(
                            {
                                "type": "slice",
                                "idea_slug": item["idea_slug"],
                                "slice_n": prev_n,
                                "job_id": p_job_id,
                                "stage": p_stage,
                                "reason": f"Waiting for slice {prev_n}/{item['slice_m']} ({p_job_id}: {p_stage})",
                            }
                        )
                elif prev_item is not None and prev_item["job_id"]:
                    p_job_id = prev_item["job_id"]
                    p_stage = job_stages.get(p_job_id) or "unknown"
                    if p_stage != "merged":
                        blockers.append(
                            {
                                "type": "slice",
                                "idea_slug": item["idea_slug"],
                                "slice_n": prev_n,
                                "job_id": p_job_id,
                                "stage": p_stage,
                                "reason": f"Waiting for slice {prev_n}/{item['slice_m']} ({p_job_id}: {p_stage})",
                            }
                        )

            # 2. Check explicit "after <job-id> is merged" dependencies
            for dep_job_id in item["depends_on_jobs"]:
                dep_stage = job_stages.get(dep_job_id)
                if dep_stage != "merged":
                    blockers.append(
                        {
                            "type": "job",
                            "job_id": dep_job_id,
                            "stage": dep_stage or "unknown",
                            "reason": f"Waiting for {dep_job_id} ({dep_stage or 'not merged'})",
                        }
                    )

            is_first_open = not first_open_assigned
            first_open_assigned = True
            if blockers:
                status = "blocked"
                is_next = False
            elif not first_ready_assigned:
                status = "next"
                is_next = True
                first_ready_assigned = True
            else:
                status = "ready"
                is_next = False
        else:
            is_first_open = False
            is_next = False
            status = "done"

        item_out = {
            **item,
            "status": status,
            "is_next": is_next,
            "is_first_open": is_first_open,
            "blockers": blockers,
        }
        items.append(item_out)

    # Build idea/ADR summaries from disk + referenced ADRs
    ideas_by_slug: dict[str, dict[str, Any]] = {}
    if ideas_dir.exists() and ideas_dir.is_dir():
        for p in sorted(ideas_dir.glob("*.md")):
            if not p.is_file():
                continue
            rel = f"ideas/{p.name}"
            slug = p.name[:-7] if p.name.endswith(".adr.md") else p.stem
            title, adr_status = _extract_markdown_meta(p)
            ideas_by_slug[slug] = {
                "project": project_slug,
                "project_name": project_name,
                "slug": slug,
                "rel_path": rel,
                "title": title or slug,
                "adr_status": adr_status,
                "exists": True,
                "open_count": 0,
                "done_count": 0,
                "merged_count": 0,
                "total_count": 0,
            }

    for item in items:
        slug = item["idea_slug"]
        if not slug and item["adr_path"]:
            fname = Path(item["adr_path"]).name
            slug = fname[:-7] if fname.endswith(".adr.md") else Path(fname).stem
        if not slug:
            continue
        bucket = ideas_by_slug.get(slug)
        if bucket is None:
            rel = item["adr_path"] or f"ideas/{slug}.adr.md"
            adr_file = _safe_factory_markdown_path(project_root, rel)
            title, adr_status = _extract_markdown_meta(adr_file) if adr_file else (None, None)
            bucket = {
                "project": project_slug,
                "project_name": project_name,
                "slug": slug,
                "rel_path": rel,
                "title": title or slug,
                "adr_status": adr_status,
                "exists": adr_file is not None,
                "open_count": 0,
                "done_count": 0,
                "merged_count": 0,
                "total_count": 0,
            }
            ideas_by_slug[slug] = bucket
        bucket["total_count"] += 1
        if item["done"]:
            bucket["done_count"] += 1
            if item["job_stage"] == "merged":
                bucket["merged_count"] += 1
        else:
            bucket["open_count"] += 1

    open_count = sum(1 for i in items if not i["done"])
    done_count = sum(1 for i in items if i["done"])
    blocked_count = sum(1 for i in items if i["status"] == "blocked")
    ready_count = sum(1 for i in items if i["status"] in ("next", "ready"))

    return {
        "project": project_slug,
        "project_name": project_name,
        "root_path": str(project_root),
        "backlog_exists": backlog_file.exists(),
        "open_count": open_count,
        "done_count": done_count,
        "ready_count": ready_count,
        "blocked_count": blocked_count,
        "items": items,
        "ideas": sorted(
            ideas_by_slug.values(),
            key=lambda x: (0 if x["open_count"] > 0 else 1, x["slug"]),
        ),
    }


def collect_backlog(
    session: Session,
    *,
    project: str | None = None,
    exclude: list[str] | None = None,
    status: str = "all",
    q: str | None = None,
) -> dict[str, Any]:
    """Collect parsed backlog items and ADRs across registered projects."""
    stmt = select(Project).order_by(Project.slug)
    if project and project != "all":
        stmt = stmt.where(Project.slug == project)
    if exclude:
        stmt = stmt.where(Project.slug.notin_(exclude))
    projects = session.execute(stmt).scalars().all()

    proj_ids = [p.id for p in projects]
    jobs_by_proj: dict[int, list[Job]] = {pid: [] for pid in proj_ids}
    if proj_ids:
        for job in session.execute(select(Job).where(Job.project_id.in_(proj_ids))).scalars().all():
            jobs_by_proj.setdefault(job.project_id, []).append(job)

    needle = (q or "").strip().lower()
    all_items: list[dict[str, Any]] = []
    all_ideas: list[dict[str, Any]] = []
    project_summaries: list[dict[str, Any]] = []
    total_open = 0
    total_done = 0
    total_ready = 0
    total_blocked = 0

    for proj in projects:
        proj_jobs = jobs_by_proj.get(proj.id, [])
        job_stages = {j.job_key: j.stage for j in proj_jobs}
        idea_slice_jobs = {
            (j.idea_slug, int(j.idea_n)): (j.job_key, j.stage)
            for j in proj_jobs
            if j.idea_slug and j.idea_n is not None
        }
        parsed = parse_project_backlog(
            project_slug=proj.slug,
            project_name=proj.name,
            project_root=Path(proj.root_path),
            job_stages=job_stages,
            idea_slice_jobs=idea_slice_jobs,
        )
        total_open += parsed["open_count"]
        total_done += parsed["done_count"]
        total_ready += parsed["ready_count"]
        total_blocked += parsed["blocked_count"]

        project_summaries.append(
            {
                "slug": proj.slug,
                "name": proj.name,
                "root_path": proj.root_path,
                "backlog_exists": parsed["backlog_exists"],
                "open_count": parsed["open_count"],
                "done_count": parsed["done_count"],
                "ready_count": parsed["ready_count"],
                "blocked_count": parsed["blocked_count"],
            }
        )
        all_ideas.extend(parsed["ideas"])

        for item in parsed["items"]:
            if status == "open" and item["done"]:
                continue
            if status == "done" and not item["done"]:
                continue
            if status == "ready" and item["status"] not in ("next", "ready"):
                continue
            if status == "blocked" and item["status"] != "blocked":
                continue
            if needle:
                hay = " ".join(
                    [
                        item["project"],
                        item["project_name"],
                        item["text"],
                        item["idea_slug"] or "",
                        item["job_id"] or "",
                        item["adr_path"] or "",
                    ]
                ).lower()
                if needle not in hay:
                    continue
            all_items.append(item)

    return {
        "counts": {
            "open": total_open,
            "done": total_done,
            "ready": total_ready,
            "blocked": total_blocked,
            "total": total_open + total_done,
        },
        "projects": project_summaries,
        "ideas": all_ideas,
        "items": all_items,
    }
