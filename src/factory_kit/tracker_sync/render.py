"""ADR/spec resolution, status derivation, managed markdown rendering, and payload hashing."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from factory_kit.adapters.tracker.base import render_managed_block
from factory_kit.db.models import Job, JobArtifact

_PUBLISHED_COMMENT_RE = re.compile(r"<!--\s*published\s+as\s+([^\s]+)\s+in\s+", re.IGNORECASE)
_ADR_NUM_RE = re.compile(r"^(\d{3,4})-")
_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_ADR_TITLE_PREFIX_RE = re.compile(r"^ADR[-\s]?\d+\s*[:—-]\s*", re.IGNORECASE)


@dataclass(slots=True)
class ResolvedAdr:
    slug: str
    number: str | None
    title: str
    rel_path: str
    content: str
    is_draft: bool

    @property
    def label(self) -> str:
        return f"ADR-{self.number}" if self.number else "ADR"


def _clean_adr_title(raw_title: str, slug: str) -> str:
    cleaned = _ADR_TITLE_PREFIX_RE.sub("", raw_title.strip()).strip()
    return cleaned or slug.replace("-", " ").title()


def _extract_heading(content: str, fallback: str) -> str:
    m = _HEADING_RE.search(content)
    if m:
        return m.group(1).strip()
    return fallback


def resolve_adr_for_idea(root: Path, policy: dict[str, Any], idea_slug: str) -> ResolvedAdr | None:
    """Locate the published ADR in policy.adr_dir or fallback to factory/ideas/<slug>.adr.md."""
    slug = idea_slug.strip()
    if not slug:
        return None

    adr_dir_rel = str(policy.get("adr_dir") or "docs/adr").strip("/")
    adr_dir = (root / adr_dir_rel).resolve()
    draft_path = (root / "factory" / "ideas" / f"{slug}.adr.md").resolve()

    published_path: Path | None = None
    if draft_path.exists() and draft_path.is_file():
        draft_head = draft_path.read_text(encoding="utf-8", errors="replace")[:500]
        m_pub = _PUBLISHED_COMMENT_RE.search(draft_head)
        if m_pub:
            candidate = (root / m_pub.group(1).strip()).resolve()
            if candidate.exists() and candidate.is_file() and candidate.is_relative_to(root.resolve()):
                published_path = candidate

    if published_path is None and adr_dir.exists() and adr_dir.is_dir():
        matches = sorted(adr_dir.glob(f"*-{slug}.md"))
        if matches:
            published_path = matches[0].resolve()
        else:
            exact = (adr_dir / f"{slug}.md").resolve()
            if exact.exists() and exact.is_file():
                published_path = exact

    if published_path is not None and published_path.exists():
        content = published_path.read_text(encoding="utf-8", errors="replace").strip()
        m_num = _ADR_NUM_RE.match(published_path.name)
        num = m_num.group(1) if m_num else None
        raw_title = _extract_heading(content, slug.replace("-", " ").title())
        return ResolvedAdr(
            slug=slug,
            number=num,
            title=_clean_adr_title(raw_title, slug),
            rel_path=published_path.relative_to(root.resolve()).as_posix(),
            content=content,
            is_draft=False,
        )

    if draft_path.exists() and draft_path.is_file():
        content = draft_path.read_text(encoding="utf-8", errors="replace").strip()
        raw_title = _extract_heading(content, slug.replace("-", " ").title())
        return ResolvedAdr(
            slug=slug,
            number=None,
            title=_clean_adr_title(raw_title, slug),
            rel_path=draft_path.relative_to(root.resolve()).as_posix(),
            content=content,
            is_draft=True,
        )

    return None


def resolve_spec_for_job(session: Session | None, root: Path, job_row: Job | None, job_key: str) -> str | None:
    """Read spec.md from disk first, falling back to persisted DB artifact snapshot."""
    spec_path = (root / "factory" / "jobs" / job_key / "spec.md").resolve()
    if spec_path.exists() and spec_path.is_file():
        return spec_path.read_text(encoding="utf-8", errors="replace").strip()
    if session is not None and job_row is not None:
        art = session.execute(
            select(JobArtifact).where(JobArtifact.job_id == job_row.id, JobArtifact.rel_path == "spec.md")
        ).scalar_one_or_none()
        if art is not None and art.content.strip():
            return art.content.strip()
    return None


def _job_prefix(job_key: str) -> str:
    prefix = job_key.split("-", 1)[0]
    return prefix if prefix.isdigit() else job_key


def _format_checks_md(checks: list[dict[str, Any]]) -> str:
    if not checks:
        return ""
    lines = ["### Verification Checks", ""]
    for c in checks:
        st = str(c.get("status") or "open").lower()
        mark = "x" if st == "verified" else " "
        ac = str(c.get("ac") or "").strip()
        text = str(c.get("text") or "").strip()
        suffix = f" _(failed: {c.get('note') or 'needs fix'})_" if st == "failed" else ""
        lines.append(f"- [{mark}] **{ac}**: {text}{suffix}")
    return "\n".join(lines)


def _derive_adr_stage(sibling_jobs: list[dict[str, Any]], expected_total: int) -> str:
    if not sibling_jobs:
        return "spec"
    stages = [str(j.get("stage") or "spec") for j in sibling_jobs]
    merged_count = sum(1 for s in stages if s == "merged")
    if merged_count >= max(expected_total, len(stages)):
        return "merged"
    if any(s in ("needs-human", "failed") for s in stages):
        return "needs-human"
    if any(s in ("pr-open", "approve") for s in stages):
        return "pr-open"
    if any(s in ("build", "review") for s in stages):
        return "build"
    if any(s == "spec-review" for s in stages):
        return "spec-review"
    return "spec"


def _map_status(stage: str, stage_map: dict[str, Any], fallback_map: dict[str, Any] | None = None) -> str | None:
    if stage in stage_map and str(stage_map[stage] or "").strip():
        return str(stage_map[stage]).strip()
    if fallback_map and stage in fallback_map and str(fallback_map[stage] or "").strip():
        return str(fallback_map[stage]).strip()
    return None


def _render_adr_parent_body(
    *,
    project_slug: str,
    adr: ResolvedAdr,
    sibling_jobs: list[dict[str, Any]],
    expected_total: int,
    include_html_comments: bool = True,
) -> str:
    merged_cnt = sum(1 for j in sibling_jobs if j.get("stage") == "merged")
    total_cnt = max(expected_total, len(sibling_jobs))
    meta_lines = [
        f"- **Project:** `{project_slug}`",
        f"- **Idea:** `{adr.slug}`",
        f"- **ADR file:** `{adr.rel_path}` ({'draft' if adr.is_draft else 'published'})",
        f"- **Slice progress:** {merged_cnt}/{total_cnt} merged",
    ]
    sections: list[str] = ["\n".join(meta_lines)]

    if sibling_jobs:
        ordered = sorted(
            sibling_jobs,
            key=lambda j: (int((j.get("idea") or {}).get("n") or 0), str(j.get("id") or "")),
        )
        rows = ["### Slices", "", "| Slice | Job | Stage | PR |", "| --- | --- | --- | --- |"]
        for j in ordered:
            idea = j.get("idea") if isinstance(j.get("idea"), dict) else {}
            n = idea.get("n") or "?"
            m = idea.get("m") or total_cnt
            jid = str(j.get("id") or "")
            stage = str(j.get("stage") or "spec")
            pr = str(j.get("pr") or "")
            pr_col = f"[PR]({pr})" if pr else "—"
            rows.append(f"| {n}/{m} | `{jid}` — {j.get('title') or jid} | `{stage}` | {pr_col} |")
        sections.append("\n".join(rows))

    sections.append(f"### Architecture Decision Record\n\n{adr.content}")
    return render_managed_block("\n\n".join(sections), include_html_comments=include_html_comments)


def _render_job_body(
    *,
    project_slug: str,
    job: dict[str, Any],
    spec_md: str | None,
    adr: ResolvedAdr | None,
    include_adr_inline: bool,
    include_spec: bool,
    include_html_comments: bool = True,
) -> str:
    job_id = str(job.get("id") or "")
    stage = str(job.get("stage") or "spec")
    rnd = int(job.get("round") or 0)
    branch = str(job.get("branch") or "")
    pr_url = str(job.get("pr") or "")
    verify = job.get("verify") if isinstance(job.get("verify"), dict) else {}
    verify_status = str(verify.get("status") or "—")
    checks = job.get("checks") if isinstance(job.get("checks"), list) else []
    open_checks = sum(1 for c in checks if isinstance(c, dict) and c.get("status") in ("open", "failed"))

    meta_lines = [
        f"- **Project:** `{project_slug}`",
        f"- **Job:** `{job_id}`",
        f"- **Stage:** `{stage}` (round {rnd})",
    ]
    if branch:
        meta_lines.append(f"- **Branch:** `{branch}`")
    if pr_url:
        draft_note = " (draft)" if job.get("draft_pr") else ""
        meta_lines.append(f"- **Pull Request:** {pr_url}{draft_note}")
    if verify_status != "—":
        meta_lines.append(f"- **Verify:** `{verify_status}`")
    if checks:
        meta_lines.append(f"- **Checks:** {len(checks) - open_checks}/{len(checks)} verified")
    idea = job.get("idea") if isinstance(job.get("idea"), dict) else None
    if idea and idea.get("slug"):
        meta_lines.append(f"- **Idea slice:** `{idea['slug']}` ({idea.get('n', 1)}/{idea.get('m', 1)})")
    if adr is not None:
        meta_lines.append(f"- **ADR:** `{adr.rel_path}` ({adr.label})")

    sections: list[str] = ["\n".join(meta_lines)]

    checks_md = _format_checks_md([c for c in checks if isinstance(c, dict)])
    if checks_md:
        sections.append(checks_md)

    if include_adr_inline and adr is not None:
        sections.append(f"### Architecture Decision Record\n\n{adr.content}")

    if include_spec and spec_md:
        sections.append(f"### Specification\n\n{spec_md}")

    return render_managed_block("\n\n".join(sections), include_html_comments=include_html_comments)


def _payload_sha(
    *,
    name: str,
    status: str | None,
    parent_id: str | None,
    managed_block: str,
    tags: list[str],
) -> str:
    canonical = json.dumps(
        {
            "name": name,
            "status": status or "",
            "parent_id": parent_id or "",
            "managed_block": managed_block,
            "tags": sorted(str(t) for t in tags),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _looks_like_factory_title(name: str) -> bool:
    stripped = (name or "").strip()
    return stripped.startswith("[")
