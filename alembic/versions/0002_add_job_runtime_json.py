"""Add runtime_json column to jobs table.

Revision ID: 0002_add_job_runtime_json
Revises: 0001_initial
Create Date: 2026-12-24 00:30:00
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0002_add_job_runtime_json"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("runtime_json", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "runtime_json")
