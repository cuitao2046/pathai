"""Split calibration run into fit + background grid phases."""
from alembic import op
import sqlalchemy as sa

revision = "0017_calibration_grid_state"
down_revision = "0016_nav_trusted_streak"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("calibration_runs", sa.Column("grid_state", sa.String(length=16), nullable=True))
    op.add_column("calibration_runs", sa.Column("grid_error", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("calibration_runs", "grid_error")
    op.drop_column("calibration_runs", "grid_state")
