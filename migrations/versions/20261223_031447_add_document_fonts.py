"""Add document_fonts for per-document font usage

Records the fonts referenced by converted documents/source files (Impression
text styles, DrawFile text objects). Missing-font reports are derived by
comparing this intrinsic usage against the current worker font manifest.

Revision ID: 00006b2b3ca7
Revises: 00006b297896
Create Date: 2026-12-23 03:14:47 UTC
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = '00006b2b3ca7'
down_revision = '00006b297896'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'document_fonts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('artefact_id', sa.Integer(), nullable=False),
        sa.Column('file_path', sa.String(length=1000), nullable=True),
        sa.Column('converter', sa.String(length=64), nullable=True),
        sa.Column('font_name', sa.String(length=255), nullable=False),
        sa.Column('family', sa.String(length=255), nullable=True),
        sa.Column('weight', sa.String(length=32), nullable=True),
        sa.Column('slant', sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(['artefact_id'], ['artefacts.id'], ondelete='CASCADE'),
    )
    op.create_index(
        'ix_document_fonts_artefact_path', 'document_fonts',
        ['artefact_id', 'file_path'])
    op.create_index(
        'ix_document_fonts_font_name', 'document_fonts', ['font_name'])


def downgrade():
    op.drop_index('ix_document_fonts_font_name', table_name='document_fonts')
    op.drop_index('ix_document_fonts_artefact_path', table_name='document_fonts')
    op.drop_table('document_fonts')

# vim: ts=4 sw=4 et
