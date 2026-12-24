"""Add ACORN_1WP artefact type

Revision ID: 00006b2c61e1
Revises: 00006b2c3fd0
Create Date: 2026-12-24 00:05:53 UTC
"""

import sqlalchemy as sa
from alembic import op

revision = '00006b2c61e1'
down_revision = '00006b2c3fd0'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.execute(sa.text("ALTER TYPE artefacttype ADD VALUE IF NOT EXISTS 'ACORN_1WP'"))


def downgrade():
    # Keep the uploaded files and make them recognisable on future reanalysis.
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(sa.text("UPDATE artefacts SET artefact_type = 'UNKNOWN' WHERE artefact_type = 'ACORN_1WP'"))
