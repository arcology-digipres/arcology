"""Add Acorn FileStore filesystem type.

Revision ID: 00006ae51872
Revises: 00006a4bb4b0
"""

import sqlalchemy as sa
from alembic import op

revision = '00006ae51872'
down_revision = '00006a4bb4b0'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.execute(sa.text("ALTER TYPE filesystemtype ADD VALUE IF NOT EXISTS 'AFS'"))


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(sa.text("UPDATE partitions SET filesystem = 'UNKNOWN' WHERE filesystem = 'AFS'"))


# vim: ts=4 sw=4 et
