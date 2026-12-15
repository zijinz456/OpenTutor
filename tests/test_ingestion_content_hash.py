"""URL content hashes, duplicate lookup, and course sync change detection."""

import asyncio
import os
import tempfile
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
import xxhash
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from database import Base
from models.course import Course
from models.ingestion import IngestionJob
from models.user import User
from services.ingestion.pipeline import _claim_content_hash, run_ingestion_pipeline


TEXT_V1 = (
    "# Derivatives\n"
    "Rates of change describe how one quantity responds to another quantity."
)
TEXT_V2 = (
    "# Integrals\n"
    "Accumulation describes the total change across an interval of the domain."
)


@pytest_asyncio.fixture
async def session_factory():
    fd, db_path = tempfile.mkstemp(prefix="opentutor-hash-", suffix=".db")
    os.close(fd)
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()
    os.unlink(db_path)


def _hash(text: str) -> str:
    return xxhash.xxh64(text.encode("utf-8")).hexdigest()


async def _seed_course(session: AsyncSession) -> tuple[User, Course]:
    user = User(name="Hash learner", email=f"{uuid.uuid4()}@example.com")
    session.add(user)
    await session.flush()
    course = Course(user_id=user.id, name="Calculus")
    session.add(course)
    await session.commit()
    return user, course


def _track_tasks():
    tasks = []

    def _track(task):
        tasks.append(task)
        name = getattr(task.get_coro(), "__name__", "")
        if name != "_embed_sentinel":
            task.cancel()
        return task

    return tasks, _track


@pytest.mark.asyncio
async def test_duplicate_lookup_limits_to_one_row(session_factory):
    """Two completed rows with a NULL course must not raise MultipleResultsFound."""
    async with session_factory() as session:
        user, _course = await _seed_course(session)
        shared = "duplicate-hash"
        older = IngestionJob(
            user_id=user.id,
            source_type="file",
            content_hash=shared,
            course_id=None,
            status="completed",
            course_preset=False,
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        newer = IngestionJob(
            user_id=user.id,
            source_type="file",
            content_hash=shared,
            course_id=None,
            status="completed",
            course_preset=False,
            created_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
        )
        session.add_all([older, newer])
        await session.commit()

        found = await _claim_content_hash(
            session,
            user_id=user.id,
            content_hash=shared,
            course_id=None,
        )

        assert found is not None
        assert found.id == older.id
        assert found.status == "completed"


@pytest.mark.asyncio
async def test_content_hash_unique_per_user_and_course(session_factory):
    async with session_factory() as session:
        user, course = await _seed_course(session)
        user_id, course_id = user.id, course.id
        session.add(
            IngestionJob(
                user_id=user.id,
                course_id=course.id,
                source_type="url",
                content_hash="same",
                status="completed",
                course_preset=True,
            )
        )
        await session.commit()
        session.add(
            IngestionJob(
                user_id=user.id,
                course_id=course.id,
                source_type="url",
                content_hash="same",
                status="embedding",
                course_preset=True,
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

        # Failed and in-progress rows may share a NULL hash.
        session.add_all(
            [
                IngestionJob(
                    user_id=user_id,
                    course_id=course_id,
                    source_type="url",
                    content_hash=None,
                    status="failed",
                    course_preset=True,
                ),
                IngestionJob(
                    user_id=user_id,
                    course_id=course_id,
                    source_type="url",
                    content_hash=None,
                    status="extracting",
                    course_preset=True,
                ),
            ]
        )
        await session.commit()
        count = await session.scalar(
            select(func.count())
            .select_from(IngestionJob)
            .where(
                IngestionJob.course_id == course_id,
                IngestionJob.content_hash.is_(None),
            )
        )
        assert count == 2


@pytest.mark.asyncio
async def test_failed_job_releases_hash_for_retry(session_factory):
    async with session_factory() as session:
        user, course = await _seed_course(session)
        failed = IngestionJob(
            user_id=user.id,
            course_id=course.id,
            source_type="file",
            content_hash="retry-me",
            status="failed",
            course_preset=True,
        )
        session.add(failed)
        await session.commit()

        found = await _claim_content_hash(
            session,
            user_id=user.id,
            content_hash="retry-me",
            course_id=course.id,
        )
        await session.commit()

        assert found is None
        await session.refresh(failed)
        assert failed.content_hash is None


@pytest.mark.asyncio
async def test_file_reingest_returns_existing_completed_job(session_factory):
    payload = b"lecture-bytes"
    digest = xxhash.xxh64(payload).hexdigest()
    async with session_factory() as session:
        user, course = await _seed_course(session)
        existing = IngestionJob(
            user_id=user.id,
            course_id=course.id,
            source_type="file",
            original_filename="lecture.pdf",
            content_hash=digest,
            status="completed",
            course_preset=True,
        )
        session.add(existing)
        await session.commit()

        async def _unexpected(*_args, **_kwargs):
            raise AssertionError("duplicate file should not be extracted again")

        with patch(
            "services.ingestion.pipeline.extract_content_with_title",
            new=_unexpected,
        ):
            job = await run_ingestion_pipeline(
                db=session,
                user_id=user.id,
                file_path="/tmp/lecture.pdf",
                filename="lecture.pdf",
                course_id=course.id,
                file_bytes=payload,
            )

        assert job.id == existing.id
        total = await session.scalar(
            select(func.count())
            .select_from(IngestionJob)
            .where(IngestionJob.content_hash == digest)
        )
        assert total == 1


@pytest.mark.asyncio
async def test_sync_reports_url_change_and_skips_embeddings_when_unchanged(session_factory):
    from routers.courses_sync import sync_course

    async with session_factory() as session:
        user, course = await _seed_course(session)
        tasks, track = _track_tasks()
        extracts = {"text": TEXT_V1}

        async def _extract(*_args, **_kwargs):
            return ("Lesson", extracts["text"])

        async def _embed_sentinel(*_args, **_kwargs):
            return None

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

        with (
            patch("services.ingestion.pipeline.extract_content_with_title", new=_extract),
            patch("services.agent.background_runtime.track_background_task", side_effect=track),
            patch("routers.upload._background_embed", new=_embed_sentinel),
        ):
            first = await run_ingestion_pipeline(
                db=session,
                user_id=user.id,
                url="https://example.com/lesson",
                filename="lesson.html",
                course_id=course.id,
            )
            assert first.content_hash == _hash(TEXT_V1)
            assert first.status == "embedding"
            for task in tasks:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            tasks.clear()

            unchanged = await sync_course(course.id, request, user, session)
            assert unchanged["content_changed"] is False
            assert unchanged["unchanged_files"] == 1
            assert tasks == []

            extracts["text"] = TEXT_V2
            changed = await sync_course(course.id, request, user, session)

        assert changed["content_changed"] is True
        assert changed["unchanged_files"] == 0
        assert changed["job_status"] == "embedding"
        embed_tasks = [
            task for task in tasks
            if getattr(task.get_coro(), "__name__", "") == "_embed_sentinel"
        ]
        assert len(embed_tasks) == 1
        for task in tasks:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        stored = (
            await session.scalars(
                select(IngestionJob.content_hash).where(
                    IngestionJob.course_id == course.id,
                    IngestionJob.content_hash.isnot(None),
                )
            )
        ).all()
        assert set(stored) == {_hash(TEXT_V1), _hash(TEXT_V2)}
