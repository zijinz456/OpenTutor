"""Agenda tick skips users with no chat activity in the last 7 days."""

import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.dialects import sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from database import Base
from models.chat_message import ChatMessageLog
from models.chat_session import ChatSession
from models.course import Course
from models.user import User
from services.scheduler import engine_jobs_maintenance
from services.scheduler.engine_jobs_maintenance import (
    _recent_chat_user_ids_stmt,
    _recently_active_user_ids,
    agenda_tick_job,
)


@pytest_asyncio.fixture
async def session_factory():
    fd, db_path = tempfile.mkstemp(prefix="opentutor-agenda-", suffix=".db")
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


def test_activity_query_joins_message_logs_to_sessions():
    statement = _recent_chat_user_ids_stmt(datetime(2026, 12, 15, tzinfo=timezone.utc))
    sql = str(
        statement.compile(
            dialect=sqlite.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "chat_message_logs" in sql
    assert "chat_sessions" in sql
    assert "chat_messages" not in sql.replace("chat_message_logs", "")


@pytest.mark.asyncio
async def test_recent_activity_returns_uuid_objects(session_factory):
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    async with session_factory() as session:
        active = User(name="Active")
        stale = User(name="Stale")
        silent = User(name="Silent")
        session.add_all([active, stale, silent])
        await session.flush()
        course = Course(user_id=active.id, name="Shared course")
        other = Course(user_id=stale.id, name="Old course")
        session.add_all([course, other])
        await session.flush()
        active_session = ChatSession(user_id=active.id, course_id=course.id)
        stale_session = ChatSession(user_id=stale.id, course_id=other.id)
        session.add_all([active_session, stale_session])
        await session.flush()
        session.add_all(
            [
                ChatMessageLog(
                    session_id=active_session.id,
                    role="user",
                    content="recent question",
                    created_at=now - timedelta(days=1),
                ),
                ChatMessageLog(
                    session_id=stale_session.id,
                    role="user",
                    content="old question",
                    created_at=now - timedelta(days=8),
                ),
            ]
        )
        await session.commit()

        found = await _recently_active_user_ids(session, now=now)

    assert found == {active.id}
    assert all(isinstance(item, uuid.UUID) for item in found)


@pytest.mark.asyncio
async def test_agenda_tick_skips_users_without_recent_chat(session_factory, monkeypatch):
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        active = User(name="Active")
        stale = User(name="Stale")
        silent = User(name="Silent")
        session.add_all([active, stale, silent])
        await session.flush()
        course = Course(user_id=active.id, name="Calculus")
        stale_course = Course(user_id=stale.id, name="History")
        session.add_all([course, stale_course])
        await session.flush()
        active_session = ChatSession(user_id=active.id, course_id=course.id)
        stale_session = ChatSession(user_id=stale.id, course_id=stale_course.id)
        session.add_all([active_session, stale_session])
        await session.flush()
        session.add_all(
            [
                ChatMessageLog(
                    session_id=active_session.id,
                    role="user",
                    content="today",
                    created_at=now - timedelta(hours=2),
                ),
                ChatMessageLog(
                    session_id=stale_session.id,
                    role="assistant",
                    content="last week",
                    created_at=now - timedelta(days=8),
                ),
            ]
        )
        await session.commit()
        active_id, stale_id, silent_id = active.id, stale.id, silent.id

    seen = []

    async def _user_ids():
        # String ids must still match the UUID values loaded from SQLite.
        return [str(active_id), stale_id, silent_id]

    async def _tick(**kwargs):
        seen.append(kwargs["user_id"])
        return SimpleNamespace(status="noop")

    monkeypatch.setattr(engine_jobs_maintenance, "async_session", session_factory)
    monkeypatch.setattr(engine_jobs_maintenance, "_get_user_ids", _user_ids)
    monkeypatch.setattr(engine_jobs_maintenance.settings, "ambient_monitor_enabled", False)
    monkeypatch.setattr("services.agent.agenda.run_agenda_tick", _tick)

    await agenda_tick_job()

    assert seen
    assert set(seen) == {str(active_id)}
    assert stale_id not in seen
    assert silent_id not in seen
