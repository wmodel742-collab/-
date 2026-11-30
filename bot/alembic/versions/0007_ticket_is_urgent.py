"""ticket is_urgent flag for manual alarms

Revision ID: 0007_ticket_is_urgent
Revises: 0006_stage6_automation
Create Date: 2026-11-30

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_ticket_is_urgent"
down_revision: Union[str, None] = "0006_stage6_automation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tickets",
        sa.Column(
            "is_urgent",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_index("ix_tickets_is_urgent", "tickets", ["is_urgent"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_tickets_is_urgent", table_name="tickets")
    op.drop_column("tickets", "is_urgent")
