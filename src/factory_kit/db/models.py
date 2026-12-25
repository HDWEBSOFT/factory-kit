"""SQLAlchemy 2 ORM models compatible with both SQLite and PostgreSQL."""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_projects_slug"),
        UniqueConstraint("root_path", name="uq_projects_root_path"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    root_path: Mapped[str] = mapped_column(Text, nullable=False)
    stack: Mapped[str] = mapped_column(String(50), nullable=False, default="generic")
    forge: Mapped[str] = mapped_column(String(50), nullable=False, default="manual")
    base_branch: Mapped[str] = mapped_column(String(100), nullable=False, default="origin/dev")
    policy_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    last_synced_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)

    jobs: Mapped[list[Job]] = relationship(back_populates="project", cascade="all, delete-orphan")
    tracker_links: Mapped[list[TrackerLink]] = relationship(back_populates="project", cascade="all, delete-orphan")


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("project_id", "job_key", name="uq_jobs_project_job_key"),
        Index("ix_jobs_project_stage", "project_id", "stage"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    job_key: Mapped[str] = mapped_column(String(200), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    worktree: Mapped[str] = mapped_column(Text, nullable=False, default="")
    stage: Mapped[str] = mapped_column(String(50), nullable=False, default="spec")
    round: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ui: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    decision: Mapped[str | None] = mapped_column(String(50), nullable=True)
    draft_pr: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pr_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    idea_slug: Mapped[str | None] = mapped_column(String(150), nullable=True)
    idea_n: Mapped[int | None] = mapped_column(Integer, nullable=True)
    idea_m: Mapped[int | None] = mapped_column(Integer, nullable=True)
    current_round_head_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verify_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    verify_duration_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    verify_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    active_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wait_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stage_durations_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    skipped_gates_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    reviews_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    history_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    runtime_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    tracker_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    stage_entered_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    updated_at: Mapped[str | None] = mapped_column(String(40), nullable=True)

    project: Mapped[Project] = relationship(back_populates="jobs")
    reviews: Mapped[list[JobReview]] = relationship(back_populates="job", cascade="all, delete-orphan")
    checks: Mapped[list[JobCheck]] = relationship(back_populates="job", cascade="all, delete-orphan")
    artifacts: Mapped[list[JobArtifact]] = relationship(back_populates="job", cascade="all, delete-orphan")
    token_usages: Mapped[list[JobTokenUsage]] = relationship(back_populates="job", cascade="all, delete-orphan")


class JobReview(Base):
    __tablename__ = "job_reviews"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    reviewer: Mapped[str] = mapped_column(String(50), nullable=False)
    verdict: Mapped[str] = mapped_column(String(30), nullable=False)
    head_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    report_path: Mapped[str | None] = mapped_column(Text, nullable=True)

    job: Mapped[Job] = relationship(back_populates="reviews")


class JobCheck(Base):
    __tablename__ = "job_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    ac: Mapped[str] = mapped_column(String(100), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    how: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="open")
    verified_date: Mapped[str | None] = mapped_column(String(40), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    job: Mapped[Job] = relationship(back_populates="checks")


class JobArtifact(Base):
    __tablename__ = "job_artifacts"
    __table_args__ = (
        UniqueConstraint("job_id", "rel_path", name="uq_job_artifacts_job_rel_path"),
        Index("ix_job_artifacts_job_id", "job_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    rel_path: Mapped[str] = mapped_column(String(500), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mtime: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)

    job: Mapped[Job] = relationship(back_populates="artifacts")


class TrackerLink(Base):
    __tablename__ = "tracker_links"
    __table_args__ = (
        UniqueConstraint("project_id", "entity_type", "entity_key", "provider", name="uq_tracker_links_entity"),
        Index("ix_tracker_links_project_entity", "project_id", "entity_type", "entity_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(20), nullable=False)
    entity_key: Mapped[str] = mapped_column(String(200), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    external_id: Mapped[str] = mapped_column(String(120), nullable=False)
    external_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_external_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    last_synced_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_synced_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)

    project: Mapped[Project] = relationship(back_populates="tracker_links")


class JobTokenUsage(Base):
    __tablename__ = "job_token_usage"
    __table_args__ = (
        UniqueConstraint("job_id", "record_key", name="uq_job_token_usage_job_record_key"),
        Index("ix_job_token_usage_job_id", "job_id"),
        Index("ix_job_token_usage_model", "model"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    record_key: Mapped[str] = mapped_column(String(400), nullable=False)
    runtime: Mapped[str] = mapped_column(String(50), nullable=False, default="unknown")
    model: Mapped[str] = mapped_column(String(150), nullable=False, default="unknown")
    provider: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="orchestrator")
    round: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    session_id: Mapped[str] = mapped_column(String(150), nullable=False, default="")
    agent_id: Mapped[str] = mapped_column(String(150), nullable=False, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reasoning_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    turn_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    pricing_source: Mapped[str] = mapped_column(String(30), nullable=False, default="unpriced")
    started_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    finished_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)

    job: Mapped[Job] = relationship(back_populates="token_usages")


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint("event_hash", name="uq_events_event_hash"),
        Index("ix_events_project_job_ts", "project_id", "job_key", "ts"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    job_key: Mapped[str] = mapped_column(String(200), nullable=False)
    ts: Mapped[str] = mapped_column(String(40), nullable=False)
    event: Mapped[str] = mapped_column(String(100), nullable=False)
    agent_runtime: Mapped[str] = mapped_column(String(50), nullable=False, default="claude-code")
    data_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    event_hash: Mapped[str] = mapped_column(String(64), nullable=False)
