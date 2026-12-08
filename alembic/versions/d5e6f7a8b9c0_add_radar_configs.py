"""add radar_configs table

Revision ID: d5e6f7a8b9c0
Revises: c4d8e9f1a2b3
Create Date: 2026-12-08 18:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d5e6f7a8b9c0"
down_revision: Union[str, Sequence[str], None] = "c4d8e9f1a2b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "radar_configs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("industry", sa.String(length=200), nullable=False),
        sa.Column("company_size", sa.String(length=100), nullable=False),
        sa.Column("offer", sa.String(length=200), nullable=False),
        sa.Column("target_location", sa.String(length=200), nullable=False),
        sa.Column("enabled_sources", sa.JSON(), nullable=False),
        sa.Column("weight_gap", sa.Integer(), nullable=False),
        sa.Column("weight_recency", sa.Integer(), nullable=False),
        sa.Column("weight_fit", sa.Integer(), nullable=False),
        sa.Column("weight_contact", sa.Integer(), nullable=False),
        sa.Column("auto_tune", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("radar_configs")