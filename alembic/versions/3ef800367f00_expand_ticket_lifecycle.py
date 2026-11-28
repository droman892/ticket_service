"""expand the ticket lifecycle and record resolution decisions

Revision ID: 3ef800367f00
Revises: acdf05552367
Create Date: 2026-11-14 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '3ef800367f00'
down_revision: Union[str, Sequence[str], None] = 'acdf05552367'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW_STATUSES = ('new', 'open', 'in_progress', 'awaiting_customer', 'on_hold', 'resolved', 'closed')
OLD_STATUSES = ('open', 'in_progress', 'closed')


def _swap_status_type(values: tuple[str, ...], using: str) -> None:
    """Postgres can add values to an enum but never rename or remove one,
    so the type is rebuilt: rename the old one aside, create the new one,
    convert the column with an explicit mapping, then drop the old type."""
    op.execute("ALTER TYPE status RENAME TO status_old")
    sa.Enum(*values, name='status').create(op.get_bind())
    op.execute(f"ALTER TABLE tickets ALTER COLUMN status TYPE status USING ({using})::status")
    op.execute("DROP TYPE status_old")


def upgrade() -> None:
    """Upgrade schema."""
    # Every status after new now means an agent has claimed the ticket, so
    # an unassigned open or in_progress ticket can't keep its status and
    # becomes new. Everything else keeps the status it had.
    _swap_status_type(
        NEW_STATUSES,
        "CASE WHEN status::text IN ('open', 'in_progress') AND assigned_agent_id IS NULL "
        "THEN 'new' ELSE status::text END",
    )

    op.create_table('ticket_resolutions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('ticket_id', sa.Integer(), nullable=False),
    sa.Column('decision', sa.Enum('accepted', 'rejected', name='resolution_decision'), nullable=False),
    sa.Column('note', sa.String(length=2000), nullable=True),
    sa.Column('decided_by_id', sa.Integer(), nullable=False),
    sa.Column('decided_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint(
        "decision <> 'rejected' OR (note IS NOT NULL AND length(trim(note)) > 0)",
        name='ck_ticket_resolutions_rejection_note',
    ),
    sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], ),
    sa.ForeignKeyConstraint(['decided_by_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_ticket_resolutions_ticket_id'), 'ticket_resolutions', ['ticket_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema. Lossy: the old lifecycle has no equivalent for
    new, awaiting_customer, on_hold or resolved, so each maps to the
    nearest old status, and the resolution history is dropped."""
    op.drop_index(op.f('ix_ticket_resolutions_ticket_id'), table_name='ticket_resolutions')
    op.drop_table('ticket_resolutions')
    sa.Enum(name='resolution_decision').drop(op.get_bind(), checkfirst=True)

    _swap_status_type(
        OLD_STATUSES,
        "CASE status::text WHEN 'new' THEN 'open' WHEN 'open' THEN 'open' WHEN 'closed' THEN 'closed' "
        "ELSE 'in_progress' END",
    )
