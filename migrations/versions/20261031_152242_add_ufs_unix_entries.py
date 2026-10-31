"""Add UFS and Unix directory-entry metadata.

Revision ID: 00006ae607c2
Revises: 00006ae51872
"""

import sqlalchemy as sa
from alembic import op

revision = '00006ae607c2'
down_revision = '00006ae51872'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.execute(sa.text("ALTER TYPE filesystemtype ADD VALUE IF NOT EXISTS 'UFS'"))
    op.add_column('extracted_files', sa.Column('entry_type', sa.String(16), nullable=True))
    op.add_column('extracted_files', sa.Column('unix_metadata', sa.JSON(), nullable=True))


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(sa.text("UPDATE partitions SET filesystem = 'UNKNOWN' WHERE filesystem = 'UFS'"))
    op.drop_column('extracted_files', 'unix_metadata')
    op.drop_column('extracted_files', 'entry_type')


# vim: ts=4 sw=4 et
