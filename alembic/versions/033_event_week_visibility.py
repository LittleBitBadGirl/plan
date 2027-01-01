"""Скрытие с дашборда без отмены брони."""
import sqlalchemy as sa
from alembic import op
from migration_utils import add_column_if_missing, column_exists, table_exists

revision = "033_event_week_visibility"
down_revision = "032_task_recurring_link"
branch_labels = depends_on = None


def upgrade():
    if table_exists("events"):
        add_column_if_missing("events", sa.Column("hidden_from_week", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    if table_exists("events") and column_exists("events", "hidden_from_week"):
        op.drop_column("events", "hidden_from_week")
