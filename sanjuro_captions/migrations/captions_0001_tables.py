"""Captions' tables

`caption_work_choices` and `caption_series_choices` say what to make for a video or a series' videos when it isn't
as the library says. The queue is the core's (`queue_jobs`).

Revision ID: captions_0001
Revises:
Create Date: 2026-12-25
"""
import sqlalchemy as sa
from alembic import op

revision = "captions_0001"
down_revision = None
branch_labels = ("captions",)
# No `depends_on` a core revision: a plugin's migrations run only once the core's are done.
depends_on = None


def upgrade():
    op.create_table(
        "caption_work_choices",
        sa.Column("video_id", sa.Integer(), sa.ForeignKey("videos.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("captions", sa.String(16), nullable=False),
    )
    op.create_table(
        "caption_series_choices",
        sa.Column("series_id", sa.Integer(), sa.ForeignKey("series.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("captions", sa.String(16), nullable=False),
    )


def downgrade():
    op.drop_table("caption_series_choices")
    op.drop_table("caption_work_choices")
