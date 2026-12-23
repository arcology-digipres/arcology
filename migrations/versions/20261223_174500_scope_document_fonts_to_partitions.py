"""Scope indexed document fonts to their source partitions.

Revision ID: 00006b2c0ef4
Revises: 00006b2b3ca7
"""

import sqlalchemy as sa
from alembic import op

revision = '00006b2c0ef4'
down_revision = '00006b2b3ca7'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('document_fonts') as batch:
        batch.add_column(sa.Column('partition_id', sa.Integer(), nullable=True))
        batch.create_foreign_key(
            'fk_document_fonts_partition', 'partitions', ['partition_id'], ['id'],
            ondelete='CASCADE',
        )
        batch.drop_index('ix_document_fonts_artefact_path')
        batch.create_index(
            'ix_document_fonts_artefact_partition_path',
            ['artefact_id', 'partition_id', 'file_path'],
        )
        batch.create_index('ix_document_fonts_partition_id', ['partition_id'])


def downgrade():
    with op.batch_alter_table('document_fonts') as batch:
        batch.drop_index('ix_document_fonts_partition_id')
        batch.drop_index('ix_document_fonts_artefact_partition_path')
        batch.create_index('ix_document_fonts_artefact_path', ['artefact_id', 'file_path'])
        batch.drop_constraint('fk_document_fonts_partition', type_='foreignkey')
        batch.drop_column('partition_id')
