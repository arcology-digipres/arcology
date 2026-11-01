"""Add automatic historical filesystem recovery jobs.

Revision ID: 00006ae6554a
Revises: 00006ae607c2
"""

import sqlalchemy as sa
from alembic import op

revision = '00006ae6554a'
down_revision = '00006ae607c2'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.execute(sa.text("ALTER TYPE analysistype ADD VALUE IF NOT EXISTS 'FILESYSTEM_RECOVERY'"))


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(sa.text("""UPDATE artefacts SET derived_from_analysis_id = NULL
            WHERE derived_from_analysis_id IN
            (SELECT id FROM analyses WHERE analysis_type = 'FILESYSTEM_RECOVERY')"""))
        op.execute(sa.text("DELETE FROM analyses WHERE analysis_type = 'FILESYSTEM_RECOVERY'"))


# vim: ts=4 sw=4 et
