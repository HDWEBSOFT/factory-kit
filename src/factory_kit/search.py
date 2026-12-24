"""Full-text search across persisted job artifacts using SQLite FTS5 with LIKE fallback."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from factory_kit.db.models import Job, JobArtifact, Project

_TOKEN_RE = re.compile(r'"([^"]+)"|(\S+)')


def _build_fts5_match_expr(raw_query: str) -> str:
    """Convert a user search string into a safe FTS5 MATCH expression."""
    terms: list[str] = []
    for m in _TOKEN_RE.finditer(raw_query.strip()):
        phrase = m.group(1)
        word = m.group(2)
        if phrase:
            clean = phrase.replace('"', "").strip()
            if clean:
                terms.append(f'"{clean}"')
        elif word:
            clean = word.replace('"', "").strip()
            if not clean:
                continue
            # Quote tokens containing FTS operators/punctuation (hyphens, dots, slashes, colons)
            if re.search(r"[^a-zA-Z0-9_]", clean) or clean.upper() in ("AND", "OR", "NOT", "NEAR"):
                terms.append(f'"{clean}"')
            else:
                terms.append(f"{clean}*")
    return " ".join(terms)


def _extract_excerpt(content: str, needle: str, window: int = 180) -> str:
    if not content:
        return ""
    tokens = [t.strip('"') for t in needle.strip().split() if t.strip('"')]
    if not tokens:
        return content[:window].strip()
    low = content.lower()
    idx = -1
    matched_tok = tokens[0]
    for tok in tokens:
        pos = low.find(tok.lower())
        if pos != -1:
            idx = pos
            matched_tok = tok
            break
    if idx == -1:
        return content[:window].replace("\n", " ").strip()
    start = max(0, idx - window // 3)
    end = min(len(content), idx + len(matched_tok) + (window * 2) // 3)
    chunk = content[start:end].replace("\n", " ").strip()
    pattern = re.compile(re.escape(matched_tok), re.IGNORECASE)
    highlighted = pattern.sub(lambda m: f"[[{m.group(0)}]]", chunk, count=3)
    prefix = "… " if start > 0 else ""
    suffix = " …" if end < len(content) else ""
    return f"{prefix}{highlighted}{suffix}"


def search_artifacts(
    session: Session,
    query: str,
    *,
    project: str | None = None,
    exclude: list[str] | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Search persisted job artifacts across projects using SQLite FTS5 (or LIKE fallback)."""
    q = (query or "").strip()
    capped_limit = max(1, min(int(limit or 25), 100))
    excluded = [s.strip() for s in (exclude or []) if s and s.strip()]
    if not q:
        return {"query": "", "backend": "none", "total": 0, "results": []}

    bind = session.get_bind()
    dialect = bind.dialect.name if bind is not None else ""

    if dialect == "sqlite":
        fts_expr = _build_fts5_match_expr(q)
        if fts_expr:
            where_clauses = ["job_artifacts_fts MATCH :match_expr"]
            params: dict[str, Any] = {"match_expr": fts_expr, "lim": capped_limit}
            if project and project != "all":
                where_clauses.append("p.slug = :proj_slug")
                params["proj_slug"] = project
            if excluded:
                placeholders = []
                for idx, slug in enumerate(excluded):
                    key = f"ex_{idx}"
                    placeholders.append(f":{key}")
                    params[key] = slug
                where_clauses.append(f"p.slug NOT IN ({', '.join(placeholders)})")

            sql = text(
                f"""
                SELECT
                    p.slug AS project,
                    p.name AS project_name,
                    j.job_key AS job_id,
                    j.title AS job_title,
                    j.stage AS stage,
                    ja.rel_path AS rel_path,
                    ja.size_bytes AS size_bytes,
                    ja.truncated AS truncated,
                    snippet(job_artifacts_fts, 1, '[[', ']]', ' … ', 28) AS snippet,
                    bm25(job_artifacts_fts) AS rank
                FROM job_artifacts_fts
                JOIN job_artifacts ja ON ja.id = job_artifacts_fts.rowid
                JOIN jobs j ON j.id = ja.job_id
                JOIN projects p ON p.id = j.project_id
                WHERE {' AND '.join(where_clauses)}
                ORDER BY rank ASC, j.updated_at DESC
                LIMIT :lim
                """
            )
            try:
                rows = session.execute(sql, params).mappings().all()
                results = [
                    {
                        "project": str(r["project"]),
                        "project_name": str(r["project_name"]),
                        "job_id": str(r["job_id"]),
                        "job_title": str(r["job_title"]),
                        "stage": str(r["stage"]),
                        "rel_path": str(r["rel_path"]),
                        "size_bytes": int(r["size_bytes"] or 0),
                        "truncated": bool(r["truncated"]),
                        "snippet": str(r["snippet"] or ""),
                    }
                    for r in rows
                ]
                return {"query": q, "backend": "fts5", "total": len(results), "results": results}
            except OperationalError:
                # Fall through to LIKE fallback if FTS5 table missing or expression rejected
                pass

    # Portable LIKE fallback (PostgreSQL or SQLite without FTS5)
    like_pat = f"%{q}%"
    stmt = (
        select(JobArtifact, Job, Project)
        .join(Job, JobArtifact.job_id == Job.id)
        .join(Project, Job.project_id == Project.id)
        .where(
            or_(
                JobArtifact.content.ilike(like_pat),
                JobArtifact.rel_path.ilike(like_pat),
                Job.title.ilike(like_pat),
                Job.job_key.ilike(like_pat),
            )
        )
    )
    if project and project != "all":
        stmt = stmt.where(Project.slug == project)
    if excluded:
        stmt = stmt.where(Project.slug.notin_(excluded))
    rows = session.execute(stmt.order_by(Job.updated_at.desc(), JobArtifact.id.desc()).limit(capped_limit)).all()
    results = [
        {
            "project": p.slug,
            "project_name": p.name,
            "job_id": j.job_key,
            "job_title": j.title,
            "stage": j.stage,
            "rel_path": ja.rel_path,
            "size_bytes": ja.size_bytes,
            "truncated": ja.truncated,
            "snippet": _extract_excerpt(ja.content, q),
        }
        for ja, j, p in rows
    ]
    return {"query": q, "backend": "like", "total": len(results), "results": results}
