"""Unique (user_id, course_id, content_hash) on ingestion jobs.

NULL content_hash values stay repeatable, so in-progress rows are unaffected.
Duplicate non-null hashes are cleared (jobs are kept) before the constraint
is added. SQLite applies the same rule through sqlite_migrations when the
model constraint is missing.

Revision ID: 20261215_0027
Revises: 20261028_0026
"""

from alembic import op
import sqlalchemy as sa


revision = "20261215_0027"
down_revision = "20261028_0026"
branch_labels = None
depends_on = None

CONSTRAINT_NAME = "uq_ingestion_job_user_course_hash"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        return

    inspector = sa.inspect(bind)
    if "ingestion_jobs" not in inspector.get_table_names():
        return

    from services.sqlite_migrations import release_duplicate_ingestion_hashes

    release_duplicate_ingestion_hashes(bind)

    inspector = sa.inspect(bind)
    existing = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("ingestion_jobs")
    }
    if CONSTRAINT_NAME not in existing:
        op.create_unique_constraint(
            CONSTRAINT_NAME,
            "ingestion_jobs",
            ["user_id", "course_id", "content_hash"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        return

    inspector = sa.inspect(bind)
    if "ingestion_jobs" not in inspector.get_table_names():
        return

    existing = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("ingestion_jobs")
    }
    if CONSTRAINT_NAME in existing:
        op.drop_constraint(CONSTRAINT_NAME, "ingestion_jobs", type_="unique")
