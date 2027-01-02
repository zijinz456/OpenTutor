"""Quiz-generation callers must consume QuizExtractionOutcome.problems, not treat it as a list."""

import os
import tempfile
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from database import Base
from models.content import CourseContentTree
from models.course import Course
from models.practice import PracticeProblem
from models.user import User
from services.parser.quiz import QuizExtractionOutcome
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool


@pytest_asyncio.fixture
async def session_factory():
    fd, db_path = tempfile.mkstemp(prefix="opentutor-quiz-outcome-", suffix=".db")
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


async def _seed_course_with_node(
    session: AsyncSession,
) -> tuple[User, Course, CourseContentTree]:
    user = User(name="Quiz learner", email=f"{uuid.uuid4()}@example.com")
    session.add(user)
    await session.flush()
    course = Course(user_id=user.id, name="Networks")
    session.add(course)
    await session.flush()
    node = CourseContentTree(
        course_id=course.id,
        parent_id=None,
        title="OSI model",
        content=(
            "The OSI model has seven layers: Physical, Data Link, Network, Transport, "
            "Session, Presentation, and Application. TCP/IP collapses these into four "
            "layers: Link, Internet, Transport, and Application."
        ),
        level=0,
        order_index=0,
        source_type="manual",
        content_category="lecture",
    )
    session.add(node)
    await session.commit()
    return user, course, node


def _outcome(
    course_id: uuid.UUID, node_id: uuid.UUID, count: int = 3
) -> QuizExtractionOutcome:
    problems = [
        PracticeProblem(
            course_id=course_id,
            content_node_id=node_id,
            question_type="mc",
            question=f"Question {i}: which OSI layer?",
            options={"A": "Physical", "B": "Network", "C": "Transport", "D": "Session"},
            correct_answer="B",
            explanation="Network layer handles addressing and routing.",
            order_index=i,
            source="extracted",
        )
        for i in range(count)
    ]
    return QuizExtractionOutcome(problems=problems, validated_count=count)


@pytest.mark.asyncio
async def test_auto_generate_quiz_persists_outcome_problems(session_factory):
    from services.ingestion.auto_generation.practice import auto_generate_quiz

    async with session_factory() as session:
        _user, course, node = await _seed_course_with_node(session)
        course_id, node_id = course.id, node.id

    async def fake_extract(content, title, course_id, content_node_id=None, **kwargs):
        return _outcome(course_id, content_node_id or node_id, count=3)

    with patch("services.parser.quiz.extract_questions", side_effect=fake_extract):
        added = await auto_generate_quiz(session_factory, course_id, question_count=2)

    assert added == 2
    async with session_factory() as session:
        stored = (
            await session.execute(
                select(func.count())
                .select_from(PracticeProblem)
                .where(PracticeProblem.course_id == course_id)
            )
        ).scalar()
    assert stored == 2


@pytest.mark.asyncio
async def test_dispatch_generate_quiz_persists_outcome_problems(session_factory):
    from services.activity.engine_dispatch import _dispatch_generate_quiz

    async with session_factory() as session:
        user, course, node = await _seed_course_with_node(session)
        user_id, course_id, node_id = user.id, course.id, node.id

    async def fake_extract(content, title, course_id, content_node_id=None, **kwargs):
        return _outcome(course_id, node_id, count=3)

    with (
        patch(
            "services.search.hybrid.hybrid_search",
            new=AsyncMock(
                return_value=[{"content": "OSI layers content", "title": "OSI model"}]
            ),
        ),
        patch("services.parser.quiz.extract_questions", side_effect=fake_extract),
    ):
        async with session_factory() as db:
            result, _message = await _dispatch_generate_quiz(
                db, user_id, {"course_id": str(course_id), "count": 2}
            )

    assert result["count"] == 2
    assert len(result["problem_ids"]) == 2
    async with session_factory() as session:
        stored = (
            await session.execute(
                select(func.count())
                .select_from(PracticeProblem)
                .where(PracticeProblem.course_id == course_id)
            )
        ).scalar()
    assert stored == 2


@pytest.mark.asyncio
async def test_quiz_tool_generate_persists_outcome_problems(session_factory):
    from types import SimpleNamespace

    from services.agent.tools.quiz_tools import _generate_quiz

    async with session_factory() as session:
        _user, course, node = await _seed_course_with_node(session)
        course_id, node_id = course.id, node.id

    async def fake_extract(content, title, course_id, content_node_id=None, **kwargs):
        return _outcome(course_id, node_id, count=3)

    ctx = SimpleNamespace(
        course_id=course_id,
        actions=[],
        emit_progress=lambda *args, **kwargs: None,
    )
    with (
        patch(
            "services.search.hybrid.hybrid_search",
            new=AsyncMock(
                return_value=[{"content": "OSI layers content", "title": "OSI model"}]
            ),
        ),
        patch("services.parser.quiz.extract_questions", side_effect=fake_extract),
    ):
        async with session_factory() as db:
            result = await _generate_quiz({"topic": "OSI", "count": 2}, ctx, db)
            await db.commit()

    assert result.success is True
    async with session_factory() as session:
        stored = (
            await session.execute(
                select(func.count())
                .select_from(PracticeProblem)
                .where(PracticeProblem.course_id == course_id)
            )
        ).scalar()
    assert stored == 2
