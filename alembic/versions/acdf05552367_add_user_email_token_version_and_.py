"""add user email, token version and password reset tokens

Revision ID: acdf05552367
Revises: 3138e5ac4037
Create Date: 2026-11-08 19:57:38.443076

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'acdf05552367'
down_revision: Union[str, Sequence[str], None] = '3138e5ac4037'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # email is required, but rows created before this migration have none.
    # Add it nullable, backfill a placeholder, then tighten to NOT NULL.
    # The placeholder uses the reserved .invalid TLD (RFC 2606) so it can
    # never deliver anywhere, and the id (not the username) so it is
    # guaranteed unique. An admin replaces it via PATCH /users/{id}.
    op.add_column('users', sa.Column('email', sa.String(length=254), nullable=True))
    op.execute("UPDATE users SET email = 'user' || id || '@example.invalid'")
    op.alter_column('users', 'email', nullable=False)
    op.create_index(op.f('ix_users_email'), 'users', ['email'], unique=True)

    op.add_column('users', sa.Column('token_version', sa.Integer(), server_default='0', nullable=False))

    op.create_table('password_reset_tokens',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('token_hash', sa.String(length=64), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_password_reset_tokens_token_hash'), 'password_reset_tokens', ['token_hash'], unique=True)
    op.create_index(op.f('ix_password_reset_tokens_user_id'), 'password_reset_tokens', ['user_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_password_reset_tokens_user_id'), table_name='password_reset_tokens')
    op.drop_index(op.f('ix_password_reset_tokens_token_hash'), table_name='password_reset_tokens')
    op.drop_table('password_reset_tokens')
    op.drop_column('users', 'token_version')
    op.drop_index(op.f('ix_users_email'), table_name='users')
    op.drop_column('users', 'email')
