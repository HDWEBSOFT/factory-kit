"""Initial factory-kit schema.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-17 00:00:00
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("root_path", sa.Text(), nullable=False),
        sa.Column("stack", sa.String(length=50), nullable=False, server_default="generic"),
        sa.Column("forge", sa.String(length=50), nullable=False, server_default="manual"),
        sa.Column("base_branch", sa.String(length=100), nullable=False, server_default="origin/dev"),
        sa.Column("policy_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("last_synced_at", sa.String(length=40), nullable=True),
        sa.Column("created_at", sa.String(length=40), nullable=False),
        sa.Column("updated_at", sa.String(length=40), nullable=False),
        sa.UniqueConstraint("slug", name="uq_projects_slug"),
        sa.UniqueConstraint("root_path", name="uq_projects_root_path"),
    )
    op.create_table(
        "jobs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_key", sa.String(length=200), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("branch", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("worktree", sa.Text(), nullable=False, server_default=""),
        sa.Column("stage", sa.String(length=50), nullable=False, server_default="spec"),
        sa.Column("round", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ui", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("decision", sa.String(length=50), nullable=True),
        sa.Column("draft_pr", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("pr_url", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("idea_slug", sa.String(length=150), nullable=True),
        sa.Column("idea_n", sa.Integer(), nullable=True),
        sa.Column("idea_m", sa.Integer(), nullable=True),
        sa.Column("current_round_head_sha", sa.String(length=64), nullable=True),
        sa.Column("verify_status", sa.String(length=30), nullable=True),
        sa.Column("verify_duration_s", sa.Integer(), nullable=True),
        sa.Column("verify_json", sa.Text(), nullable=True),
        sa.Column("active_seconds", sa.Integer(), nullable=True),
        sa.Column("wait_seconds", sa.Integer(), nullable=True),
        sa.Column("stage_durations_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("skipped_gates_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("reviews_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("history_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("started_at", sa.String(length=40), nullable=True),
        sa.Column("stage_entered_at", sa.String(length=40), nullable=True),
        sa.Column("updated_at", sa.String(length=40), nullable=True),
        sa.UniqueConstraint("project_id", "job_key", name="uq_jobs_project_job_key"),
    )
    op.create_index("ix_jobs_project_stage", "jobs", ["project_id", "stage"])
    op.create_table(
        "job_reviews",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False),
        sa.Column("reviewer", sa.String(length=50), nullable=False),
        sa.Column("verdict", sa.String(length=30), nullable=False),
        sa.Column("head_sha", sa.String(length=64), nullable=True),
        sa.Column("report_path", sa.Text(), nullable=True),
    )
    op.create_table(
        "job_checks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ac", sa.String(length=100), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("how", sa.Text(), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="open"),
        sa.Column("verified_date", sa.String(length=40), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
    )
    op.create_table(
        "events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_key", sa.String(length=200), nullable=False),
        sa.Column("ts", sa.String(length=40), nullable=False),
        sa.Column("event", sa.String(length=100), nullable=False),
        sa.Column("agent_runtime", sa.String(length=50), nullable=False, server_default="claude-code"),
        sa.Column("data_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("event_hash", sa.String(length=64), nullable=False),
        sa.UniqueConstraint("event_hash", name="uq_events_event_hash"),
    )
    op.create_index("ix_events_project_job_ts", "events", ["project_id", "job_key", "ts"])


def downgrade() -> None:
    op.drop_index("ix_events_project_job_ts", table_name="events")
    op.drop_table("events")
    op.drop_table("job_checks")
    op.drop_table("job_reviews")
    op.drop_index("ix_jobs_project_stage", table_name="jobs")
    op.drop_table("jobs")
    op.drop_table("projects")
