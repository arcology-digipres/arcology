"""Index the extracted-file content hash used in similarity queries.

Revision ID: 00006b2d4930
Revises: 00006b2c61e1
Create Date: 2026-12-24 16:30:00 UTC
"""

import sqlalchemy as sa
from alembic import op

revision = '00006b2d4930'
down_revision = '00006b2c61e1'
branch_labels = None
depends_on = None

INDEX = 'ix_extracted_files_content_hash_partition'
TABLE = 'extracted_files'


def upgrade():
    bind = op.get_bind()
    columns = [sa.text('coalesce(sha256, md5)'), 'partition_id']
    if bind.dialect.name == 'postgresql':
        migration = op.get_context()
        with migration.autocommit_block():
            if not migration.as_sql:
                # PostgreSQL can leave an invalid index after an interrupted build.
                valid = bind.scalar(sa.text("""
                    SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)
                """), {'name': INDEX})
                if valid:
                    return
                if valid is False:
                    op.drop_index(INDEX, table_name=TABLE, postgresql_concurrently=True)
            op.create_index(
                INDEX, TABLE, columns, postgresql_concurrently=True,
                postgresql_where=sa.text('is_directory IS FALSE'),
            )
    else:
        op.create_index(INDEX, TABLE, columns, sqlite_where=sa.text('is_directory IS 0'))


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.drop_index(INDEX, table_name=TABLE, postgresql_concurrently=True, if_exists=True)
    else:
        op.drop_index(INDEX, table_name=TABLE)
