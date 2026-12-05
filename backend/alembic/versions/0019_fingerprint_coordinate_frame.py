"""Add coordinateFrameVersion to fingerprint library versions (spec §7.2/D17)."""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019_fingerprint_coordinate_frame"
down_revision = "0018_fingerprint_sectors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "fingerprint_library_versions",
        sa.Column("coordinate_frame_version", sa.String(length=40), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("fingerprint_library_versions", "coordinate_frame_version")
