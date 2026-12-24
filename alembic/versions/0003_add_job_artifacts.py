"""Add job_artifacts table for persistent artifact storage.

Revision ID: 0003_add_job_artifacts
Revises: 0002_add_job_runtime_json
Create Date: 2026-12-24 10:06:00
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0003_add_job_artifacts"
down_revision = "0002_add_job_runtime_json"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_artifacts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rel_path", sa.String(length=500), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("mtime", sa.Float(), nullable=False, server_default="0"),
        sa.Column("sha256", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("truncated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_at", sa.String(length=40), nullable=False),
        sa.UniqueConstraint("job_id", "rel_path", name="uq_job_artifacts_job_rel_path"),
    )
    op.create_index("ix_job_artifacts_job_id", "job_artifacts", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_job_artifacts_job_id", table_name="job_artifacts")
    op.drop_table("job_artifacts")
