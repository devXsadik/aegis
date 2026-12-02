"""camera geo_source / geo_accuracy_m: where a camera's position came from and how exact it is

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-02
"""
from alembic import op
import sqlalchemy as sa

revision = '0024'
down_revision = '0023'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('cameras') as batch:
        batch.add_column(sa.Column('geo_source', sa.String(12), nullable=True))
        batch.add_column(sa.Column('geo_accuracy_m', sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('cameras') as batch:
        batch.drop_column('geo_accuracy_m')
        batch.drop_column('geo_source')
