"""Store analysis progress counters as 64-bit integers.

Revision ID: 00006b2fef00
Revises: 00006b2d4930
"""

import sqlalchemy as sa
from alembic import op

revision = '00006b2fef00'
down_revision = '00006b2d4930'
branch_labels = None
depends_on = None


def upgrade():
    dialect = op.get_bind().dialect.name
    if dialect == 'sqlite':
        # SQLite INTEGER already holds signed 64-bit values. Recreating the
        # table could clear references from artefacts with foreign keys enabled.
        return
    if dialect == 'postgresql':
        # Change both columns in one statement so PostgreSQL rewrites the table once.
        op.execute(
            'ALTER TABLE analyses ALTER COLUMN progress_current TYPE BIGINT, '
            'ALTER COLUMN progress_total TYPE BIGINT'
        )
        return

    with op.batch_alter_table('analyses') as batch:
        batch.alter_column('progress_current', existing_type=sa.Integer(), type_=sa.BigInteger())
        batch.alter_column('progress_total', existing_type=sa.Integer(), type_=sa.BigInteger())


def downgrade():
    dialect = op.get_bind().dialect.name
    if dialect == 'sqlite':
        return
    if dialect == 'postgresql':
        # PostgreSQL rejects the downgrade if either column has an out-of-range value.
        op.execute(
            'ALTER TABLE analyses ALTER COLUMN progress_current TYPE INTEGER, '
            'ALTER COLUMN progress_total TYPE INTEGER'
        )
        return

    with op.batch_alter_table('analyses') as batch:
        batch.alter_column('progress_current', existing_type=sa.BigInteger(), type_=sa.Integer())
        batch.alter_column('progress_total', existing_type=sa.BigInteger(), type_=sa.Integer())
