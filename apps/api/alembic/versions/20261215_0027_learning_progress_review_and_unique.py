"""Add last_reviewed_at, probe metadata, and progress uniqueness.

Learning progress used last_studied_at as the FSRS review clock, and concept
mastery sync assumed one row per course. This adds a real review timestamp,
a JSON column for comprehension probes, and a unique key so the upsert has
something to conflict on.

SQLite applies the same shape from the models during `alembic upgrade head`.

Revision ID: 20261215_0027
Revises: 20261028_0026
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20261215_0027"
down_revision = "20261028_0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        return

    inspector = sa.inspect(bind)
    if "learning_progress" not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns("learning_progress")}
    if "last_reviewed_at" not in columns:
        op.add_column(
            "learning_progress",
            sa.Column("last_reviewed_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "metadata_json" not in columns:
        op.add_column(
            "learning_progress",
            sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        )

    # Keep the newest row when the same node was inserted twice. NULLs in
    # content_node_id compare equal in the partition, matching the partial index.
    op.execute(
        """
        DELETE FROM learning_progress
        WHERE id IN (
            SELECT id FROM (
                SELECT id, ROW_NUMBER() OVER (
                    PARTITION BY user_id, course_id, content_node_id
                    ORDER BY updated_at DESC NULLS LAST, id DESC
                ) AS rn
                FROM learning_progress
            ) ranked
            WHERE rn > 1
        )
        """
    )

    inspector = sa.inspect(bind)
    unique_names = {item["name"] for item in inspector.get_unique_constraints("learning_progress")}
    if "uq_learning_progress_user_course_node" not in unique_names:
        op.create_unique_constraint(
            "uq_learning_progress_user_course_node",
            "learning_progress",
            ["user_id", "course_id", "content_node_id"],
        )
    index_names = {item["name"] for item in inspector.get_indexes("learning_progress")}
    if "uq_learning_progress_course_level" not in index_names:
        op.create_index(
            "uq_learning_progress_course_level",
            "learning_progress",
            ["user_id", "course_id"],
            unique=True,
            postgresql_where=sa.text("content_node_id IS NULL"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        return

    inspector = sa.inspect(bind)
    if "learning_progress" not in inspector.get_table_names():
        return

    index_names = {item["name"] for item in inspector.get_indexes("learning_progress")}
    if "uq_learning_progress_course_level" in index_names:
        op.drop_index("uq_learning_progress_course_level", table_name="learning_progress")
    unique_names = {item["name"] for item in inspector.get_unique_constraints("learning_progress")}
    if "uq_learning_progress_user_course_node" in unique_names:
        op.drop_constraint(
            "uq_learning_progress_user_course_node",
            "learning_progress",
            type_="unique",
        )
    columns = {col["name"] for col in inspector.get_columns("learning_progress")}
    if "metadata_json" in columns:
        op.drop_column("learning_progress", "metadata_json")
    if "last_reviewed_at" in columns:
        op.drop_column("learning_progress", "last_reviewed_at")
