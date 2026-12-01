"""Add directional (four-orientation) fingerprint sectors."""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018_fingerprint_sectors"
down_revision = "0017_calibration_grid_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "fingerprint_library_sectors",
        sa.Column("version", sa.String(length=40), primary_key=True),
        sa.Column("fp_id", sa.String(length=32), primary_key=True),
        sa.Column("orientation", sa.String(length=1), primary_key=True),
        sa.Column("floor_id", sa.String(length=16), nullable=False),
        sa.Column("x", sa.Float(), nullable=False),
        sa.Column("y", sa.Float(), nullable=False),
        sa.Column("record_count", sa.Integer(), nullable=False),
        sa.Column("beacon_count", sa.Integer(), nullable=False),
        sa.Column("vector_json", sa.Text(), nullable=False),
    )
    op.create_index(
        "ix_fingerprint_library_sectors_version",
        "fingerprint_library_sectors",
        ["version"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_fingerprint_library_sectors_version",
        table_name="fingerprint_library_sectors",
    )
    op.drop_table("fingerprint_library_sectors")
