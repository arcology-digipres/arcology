"""Add ACORN_IMPRESSION artefact type

RISC OS Impression documents (&BC5 single file and &D87 !DocData directory-mode
trees) get a first-class artefact type so uploads and extracted files route
through FORMAT_CONVERT, which extracts their text for full-text search and the
text viewer.

Revision ID: 00006b297896
Revises: 00006b28204b
Create Date: 2026-12-21 19:05:58 UTC
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = '00006b297896'
down_revision = '00006b28204b'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        # ALTER TYPE ADD VALUE cannot run inside a transaction.
        with op.get_context().autocommit_block():
            op.execute(sa.text(
                "ALTER TYPE artefacttype ADD VALUE IF NOT EXISTS 'ACORN_IMPRESSION'"
            ))


def downgrade():
    """Remap ACORN_IMPRESSION artefacts to UNKNOWN.

    PostgreSQL cannot remove enum values, and the ORM would fail with
    LookupError on rows holding a value absent from the Python enum.  Remapping
    preserves the uploaded files and analyses; UNKNOWN re-routes through
    FORMAT_IDENTIFY on re-analysis.
    """
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    op.execute(sa.text(
        "UPDATE artefacts SET artefact_type = 'UNKNOWN' "
        "WHERE artefact_type = 'ACORN_IMPRESSION'"
    ))

# vim: ts=4 sw=4 et
