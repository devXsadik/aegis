"""cross-camera track label (pipeline subjects: armed person, associate); plate columns 20 → 40

A whole Bangladeshi plate is 17-22+ characters ("চট্টগ্রামমেট্রোখ112233"); in VARCHAR(20) PostgreSQL
refused the insert and the alert was lost.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-02
"""
from alembic import op
import sqlalchemy as sa

revision = '0023'
down_revision = '0022'
branch_labels = None
depends_on = None


PLATE_COLUMNS = (('alerts', 'plate_number'), ('events', 'plate_number'), ('vehicle_detections', 'license_plate'))


def upgrade() -> None:
    with op.batch_alter_table('cross_camera_tracks') as batch:
        batch.add_column(sa.Column('label', sa.String(120), nullable=True))
    for table, col in PLATE_COLUMNS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column(col, type_=sa.String(40), existing_type=sa.String(20), existing_nullable=True)


def downgrade() -> None:
    for table, col in PLATE_COLUMNS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column(col, type_=sa.String(20), existing_type=sa.String(40), existing_nullable=True)
    with op.batch_alter_table('cross_camera_tracks') as batch:
        batch.drop_column('label')
