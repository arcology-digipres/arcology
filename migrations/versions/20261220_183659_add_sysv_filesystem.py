"""Add System V filesystem type.

Revision ID: 00006b28204b
Revises: 00006ae6554a
"""

import sqlalchemy as sa
from alembic import op

revision = '00006b28204b'
down_revision = '00006ae6554a'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.execute(sa.text("ALTER TYPE filesystemtype ADD VALUE IF NOT EXISTS 'SYSV'"))


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(sa.text("UPDATE partitions SET filesystem = 'UNKNOWN' WHERE filesystem = 'SYSV'"))


# vim: ts=4 sw=4 et
