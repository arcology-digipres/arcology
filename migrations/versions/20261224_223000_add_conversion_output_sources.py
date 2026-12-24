"""Index the source paths of converted outputs.

Revision ID: 00006ae71000
Revises: 00006b2d4930
"""

import sqlalchemy as sa
from alembic import op

revision = '00006ae71000'
down_revision = '00006b2d4930'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('analyses', sa.Column('output_sources_indexed', sa.Boolean(),
                                      nullable=False, server_default=sa.false()))
    op.create_table(
        'conversion_output_sources',
        sa.Column('analysis_id', sa.Integer(), sa.ForeignKey('analyses.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('ordinal', sa.Integer(), primary_key=True),
        sa.Column('filename_digest', sa.String(64), nullable=False),
        sa.Column('filename', sa.Text(), nullable=False),
        sa.Column('source_file', sa.Text(), nullable=False),
    )
    op.create_index('ix_conversion_output_sources_filename_digest',
                    'conversion_output_sources', ['filename_digest'])


def downgrade():
    op.drop_table('conversion_output_sources')
    op.drop_column('analyses', 'output_sources_indexed')
