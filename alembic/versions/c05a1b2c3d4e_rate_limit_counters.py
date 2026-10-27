"""rate_limit_counters

Revision ID: c05a1b2c3d4e
Revises: bbf73163566c
Create Date: 2026-10-26 12:00:00

Contador compartilhado de limites (C05) e bloqueio de login (C14)
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c05a1b2c3d4e'
down_revision: Union[str, Sequence[str], None] = 'bbf73163566c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # create_all do startup ja pode ter criado a tabela
    if "rate_limit_counters" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        'rate_limit_counters',
        sa.Column('key', sa.String(), nullable=False),
        sa.Column('count', sa.Integer(), nullable=False),
        sa.Column('reset_at', sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint('key'),
    )
    op.create_index(op.f('ix_rate_limit_counters_reset_at'), 'rate_limit_counters', ['reset_at'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_rate_limit_counters_reset_at'), table_name='rate_limit_counters')
    op.drop_table('rate_limit_counters')
