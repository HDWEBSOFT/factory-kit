"""Add tracker_links table and jobs.tracker_json column.

Revision ID: 0004_add_tracker_links
Revises: 0003_add_job_artifacts
Create Date: 2026-12-24 11:45:00
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0004_add_tracker_links"
down_revision = "0003_add_job_artifacts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("tracker_json", sa.Text(), nullable=True))
    op.create_table(
        "tracker_links",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_type", sa.String(length=20), nullable=False),
        sa.Column("entity_key", sa.String(length=200), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("external_id", sa.String(length=120), nullable=False),
        sa.Column("external_url", sa.Text(), nullable=True),
        sa.Column("parent_external_id", sa.String(length=120), nullable=True),
        sa.Column("last_synced_sha", sa.String(length=64), nullable=True),
        sa.Column("last_synced_at", sa.String(length=40), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.String(length=40), nullable=False),
        sa.UniqueConstraint("project_id", "entity_type", "entity_key", "provider", name="uq_tracker_links_entity"),
    )
    op.create_index("ix_tracker_links_project_entity", "tracker_links", ["project_id", "entity_type", "entity_key"])


def downgrade() -> None:
    op.drop_index("ix_tracker_links_project_entity", table_name="tracker_links")
    op.drop_table("tracker_links")
    op.drop_column("jobs", "tracker_json")
