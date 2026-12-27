"""Say when an operator was told an owner had asked for a plan.

`contact alert` announced a stranger's enquiry and never a customer's own
request to buy, which waited in `plan_change_requests` until somebody ran the
command that lists it. The alert now carries both, and this column does here
what `o2alert` did for enquiries: a request is announced once.

Nullable with no backfill, for the reason `o2alert` gives. The first run after
deploying announces the requests still open; the ones already decided were read
by whoever decided them.

Revision ID: y1planask
Revises: x11qsrc
Create Date: 2026-12-27
"""
import sqlalchemy as sa
from alembic import op

revision = "y1planask"
down_revision = "x11qsrc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("plan_change_requests",
                  sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("plan_change_requests", "notified_at")
