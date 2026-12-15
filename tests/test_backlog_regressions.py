"""Regressions for the audited flashcard, FSRS, BKT, and tool-transaction bugs."""

import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from libs.exceptions import AppError, NotFoundError
from main import app_error_handler
from models.agent_kv import AgentKV
from models.content import CourseContentTree
from models.course import Course
from models.generated_asset import GeneratedAsset
from models.knowledge_graph import KnowledgeNode
from models.practice import PracticeProblem, PracticeResult
from models.progress import LearningProgress
from models.user import User
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import models  # noqa: F401 — register every table on Base.metadata
from database import Base, get_db
from routers.flashcards import router as flashcards_router
from services.agent.tools.quiz_tools import generate_quiz_tool, record_comprehension_tool
from services.auth.dependency import get_current_user
from services.learning_science.bkt_trainer import (
    _coerce_concepts,
    get_trained_params,
    invalidate_trained_params_cache,
    train_bkt_params,
)
from services.loom_mastery import update_concept_mastery
from services.progress.tracker import get_or_create_progress
from services.spaced_repetition.flashcards import generate_flashcards


@pytest_asyncio.fixture
async def factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield session_factory
    await engine.dispose()


def _app(session_factory, user_id=None):
    app = FastAPI()
    app.include_router(flashcards_router, prefix="/api/flashcards")
    app.add_exception_handler(AppError, app_error_handler)

    async def override_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    if user_id is not None:
        async def override_user():
            return SimpleNamespace(id=user_id)

        app.dependency_overrides[get_current_user] = override_user
    return app


def _client(session_factory, user_id=None):
    app = _app(session_factory, user_id=user_id)
    transport = ASGITransport(app=app)
    return AsyncClient(transport=transport, base_url="http://test")


# ── 1. flashcard generate auth, ownership, count ──


@pytest.mark.asyncio
async def test_generate_rejects_unbounded_count(factory):
    async with _client(factory) as client:
        response = await client.post(
            "/api/flashcards/generate",
            json={"course_id": str(uuid.uuid4()), "count": 1000},
        )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_generate_requires_auth_when_enabled(factory, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "deployment_mode", "multi_user")
    async with _client(factory) as client:
        response = await client.post(
            "/api/flashcards/generate",
            json={"course_id": str(uuid.uuid4()), "count": 5},
        )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_generate_rejects_another_users_course_and_foreign_node(factory, monkeypatch):
    async with factory() as db:
        owner = User(name="Owner")
        other = User(name="Other")
        db.add_all([owner, other])
        await db.flush()
        own_course = Course(user_id=owner.id, name="Mine")
        other_course = Course(user_id=other.id, name="Theirs")
        db.add_all([own_course, other_course])
        await db.flush()
        foreign_node = CourseContentTree(course_id=other_course.id, title="Secret", content="hidden")
        own_node = CourseContentTree(course_id=own_course.id, title="Public", content="visible")
        db.add_all([foreign_node, own_node])
        await db.commit()
        owner_id = owner.id
        own_course_id = own_course.id
        other_course_id = other_course.id
        foreign_node_id = foreign_node.id
        own_node_id = own_node.id

    monkeypatch.setattr("routers.flashcards.ensure_llm_ready", AsyncMock())
    async with _client(factory, user_id=owner_id) as client:
        denied = await client.post(
            "/api/flashcards/generate",
            json={"course_id": str(other_course_id), "count": 5},
        )
        foreign = await client.post(
            "/api/flashcards/generate",
            json={
                "course_id": str(own_course_id),
                "content_node_id": str(foreign_node_id),
                "count": 5,
            },
        )
    assert denied.status_code == 404
    assert foreign.status_code == 404

    async with factory() as db:
        with pytest.raises(NotFoundError):
            await generate_flashcards(db, own_course_id, foreign_node_id, count=100)
        # The owned node is accepted far enough to reach the LLM, and count is clamped.
        with patch("services.spaced_repetition.flashcards.get_llm_client") as llm:
            chat = AsyncMock(return_value=('[{"front":"Q","back":"A","difficulty":"easy"}]', None))
            llm.return_value.chat = chat
            cards = await generate_flashcards(db, own_course_id, own_node_id, count=100)
            prompt = chat.await_args.args[1]
    assert "Create 20 flashcards" in prompt
    assert len(cards) == 1
    assert cards[0]["course_id"] == str(own_course_id)


# ── 4. review persists against the real batch id and card index ──


@pytest.mark.asyncio
async def test_due_cards_round_trip_fsrs_state(factory):
    async with factory() as db:
        user = User(name="Owner")
        db.add(user)
        await db.flush()
        course = Course(user_id=user.id, name="Cards")
        db.add(course)
        await db.flush()
        batch_id = uuid.uuid4()
        asset = GeneratedAsset(
            user_id=user.id,
            course_id=course.id,
            asset_type="flashcards",
            title="Set",
            batch_id=batch_id,
            content={
                "cards": [
                    {"id": "c0", "front": "Q0", "back": "A0", "course_id": str(course.id)},
                    {"id": "c1", "front": "Q1", "back": "A1", "course_id": str(course.id)},
                ]
            },
        )
        db.add(asset)
        await db.commit()
        user_id = user.id
        course_id = course.id
        asset_row_id = asset.id
        assert asset_row_id != batch_id

    async with _client(factory, user_id=user_id) as client:
        due = await client.get(f"/api/flashcards/due/{course_id}")
        assert due.status_code == 200
        cards = due.json()["cards"]
        assert [card["batch_id"] for card in cards] == [str(batch_id), str(batch_id)]
        assert [card["card_index"] for card in cards] == [0, 1]
        assert cards[0]["batch_id"] != str(asset_row_id)

        reviewed = await client.post(
            "/api/flashcards/review",
            json={"card": cards[1], "rating": 3, "batch_id": cards[1]["batch_id"], "card_index": 1},
        )
        assert reviewed.status_code == 200
        assert reviewed.json()["card"]["fsrs"]["reps"] == 1

    async with factory() as db:
        stored = await db.get(GeneratedAsset, asset_row_id)
        assert stored.content["cards"][0].get("fsrs") in (None, {})
        assert stored.content["cards"][1]["fsrs"]["reps"] == 1

    async with _client(factory, user_id=user_id) as client:
        fallback = await client.post(
            "/api/flashcards/review",
            json={
                "card": {"id": "c0", "front": "Q0", "back": "A0", "course_id": str(course_id)},
                "rating": 4,
                "batch_id": str(asset_row_id),
                "card_index": 0,
            },
        )
    assert fallback.status_code == 200

    async with factory() as db:
        stored = await db.get(GeneratedAsset, asset_row_id)
        assert stored.content["cards"][0]["fsrs"]["reps"] == 1
        assert stored.content["cards"][1]["fsrs"]["reps"] == 1


# ── 9. comprehension probes and cross-course labels use real columns ──


@pytest.mark.asyncio
async def test_record_comprehension_uses_existing_progress_columns(factory):
    async with factory() as db:
        user = User(name="Owner")
        db.add(user)
        await db.flush()
        course = Course(user_id=user.id, name="Calc")
        db.add(course)
        await db.flush()
        node = CourseContentTree(course_id=course.id, title="Chain Rule", content="derivative of a composition")
        db.add(node)
        await db.commit()
        ctx = SimpleNamespace(user_id=user.id, course_id=course.id)
        result = await record_comprehension_tool.run(
            {
                "topic": "Chain Rule",
                "understood": False,
                "probe_type": "misconception",
                "misconception_type": "confused_similar",
                "notes": "mixed up product rule",
            },
            ctx,
            db,
        )
        assert result.success is True
        await db.commit()
        progress = (await db.execute(select(LearningProgress))).scalars().one()
        assert progress.content_node_id == node.id
        assert progress.last_reviewed_at is not None
        probes = progress.metadata_json["comprehension_probes"]
        assert probes[-1]["concept"] == "Chain Rule"
        assert probes[-1]["understood"] is False
        assert not hasattr(progress, "content_node_title") or "content_node_title" not in progress.__table__.columns
        assert "last_activity_at" not in progress.__table__.columns


@pytest.mark.asyncio
async def test_cross_course_linking_uses_content_node_titles(factory, monkeypatch):
    async with factory() as db:
        user = User(name="Owner")
        db.add(user)
        await db.flush()
        calculus = Course(user_id=user.id, name="Calculus")
        physics = Course(user_id=user.id, name="Physics")
        db.add_all([calculus, physics])
        await db.flush()
        calc_node = CourseContentTree(course_id=calculus.id, title="Integrals", content="area")
        phys_node = CourseContentTree(course_id=physics.id, title="Integrals", content="work")
        db.add_all([calc_node, phys_node])
        await db.flush()
        db.add_all([
            LearningProgress(
                user_id=user.id, course_id=calculus.id, content_node_id=calc_node.id, mastery_score=0.9,
            ),
            LearningProgress(
                user_id=user.id, course_id=physics.id, content_node_id=phys_node.id, mastery_score=0.2,
            ),
        ])
        await db.commit()
        user_id = user.id

    queued = []

    async def capture_task(**kwargs):
        queued.append(kwargs)
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(
        "services.scheduler.engine_jobs_proactive._get_user_ids",
        AsyncMock(return_value=[user_id]),
    )
    monkeypatch.setattr("services.scheduler.engine_jobs_proactive.async_session", factory)
    monkeypatch.setattr("services.scheduler.engine_jobs_proactive.submit_task", capture_task)

    from services.scheduler.engine_jobs_proactive import cross_course_linking_job

    await cross_course_linking_job()
    assert queued
    assert queued[0]["input_json"]["topic"] == "integrals"


# ── 13. BKT trainer query, JSON, thread, persistence ──


def test_coerce_concepts_parses_json_text():
    node_id = uuid.uuid4()
    assert _coerce_concepts('["derivatives", "limits"]', None) == ["derivatives", "limits"]
    assert _coerce_concepts(None, node_id) == [str(node_id)]
    assert _coerce_concepts(["already"], None) == ["already"]


@pytest.mark.asyncio
async def test_bkt_trainer_reads_answered_at_and_persists(tmp_path, monkeypatch):
    path = tmp_path / "bkt.db"
    url = f"sqlite+aiosqlite:///{path}"
    from config import settings

    monkeypatch.setattr(settings, "database_url", url)
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    user_id = uuid.uuid4()
    course_id = uuid.uuid4()
    node_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with session_factory() as db:
        user = User(id=user_id, name="Owner")
        course = Course(id=course_id, user_id=user_id, name="Calc")
        node = CourseContentTree(id=node_id, course_id=course_id, title="Node", content="x")
        tagged = PracticeProblem(
            course_id=course_id,
            question_type="mc",
            question="What is a derivative?",
            knowledge_points=["derivatives"],
        )
        bare = PracticeProblem(
            course_id=course_id,
            content_node_id=node_id,
            question_type="mc",
            question="Untagged",
            knowledge_points=None,
        )
        db.add_all([user, course, node, tagged, bare])
        await db.flush()
        db.add(PracticeResult(
            problem_id=tagged.id,
            user_id=user_id,
            user_answer="slope",
            is_correct=True,
            answered_at=now,
        ))
        db.add(PracticeResult(
            problem_id=tagged.id,
            user_id=user_id,
            user_answer="old",
            is_correct=False,
            answered_at=now - timedelta(days=200),
        ))
        db.add(PracticeResult(
            problem_id=bare.id,
            user_id=user_id,
            user_answer="x",
            is_correct=True,
            answered_at=now,
        ))
        await db.commit()

        seen = {}

        def fit(data):
            seen["thread"] = threading.get_ident()
            seen["concepts"] = [row["concept"] for row in data]
            return {"derivatives": {"prior": 0.2, "learns": 0.3, "guesses": 0.1, "slips": 0.05}}

        monkeypatch.setattr("services.learning_science.bkt_trainer._fit_with_pybkt", fit)
        fitted = await train_bkt_params(db, user_id, course_id)

    assert fitted["derivatives"]["prior"] == 0.2
    assert seen["thread"] != threading.get_ident()
    assert seen["concepts"].count("derivatives") == 1
    assert str(node_id) in seen["concepts"]
    assert not any(concept.startswith("[") for concept in seen["concepts"])

    invalidate_trained_params_cache(user_id, course_id)
    await engine.dispose()
    reloaded = get_trained_params(user_id, course_id, "derivatives")
    assert reloaded is not None
    assert reloaded["prior"] == 0.2
    invalidate_trained_params_cache(user_id, course_id)


# ── 14. mastery sync upserts one row per node ──


@pytest.mark.asyncio
async def test_progress_upsert_is_unique_per_node(factory):
    async with factory() as db:
        user = User(name="Owner")
        db.add(user)
        await db.flush()
        course = Course(user_id=user.id, name="Calc")
        db.add(course)
        await db.flush()
        node = CourseContentTree(course_id=course.id, title="Limits", content="x")
        db.add(node)
        await db.flush()
        first = await get_or_create_progress(db, user.id, course.id, node.id)
        second = await get_or_create_progress(db, user.id, course.id, None)
        again = await get_or_create_progress(db, user.id, course.id, node.id)
        course_level = await get_or_create_progress(db, user.id, course.id, None)
        assert first.id == again.id
        assert second.id == course_level.id
        await db.commit()

        db.add(LearningProgress(user_id=user.id, course_id=course.id, content_node_id=node.id))
        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                await db.flush()


@pytest.mark.asyncio
async def test_concept_sync_updates_only_the_linked_node(factory):
    async with factory() as db:
        user = User(name="Owner")
        db.add(user)
        await db.flush()
        course = Course(user_id=user.id, name="Calc")
        db.add(course)
        await db.flush()
        linked = CourseContentTree(course_id=course.id, title="Chain Rule", content="a")
        other = CourseContentTree(course_id=course.id, title="Product Rule", content="b")
        db.add_all([linked, other])
        await db.flush()
        linked_progress = LearningProgress(
            user_id=user.id,
            course_id=course.id,
            content_node_id=linked.id,
            mastery_score=0.4,
            fsrs_stability=2.0,
        )
        other_progress = LearningProgress(
            user_id=user.id,
            course_id=course.id,
            content_node_id=other.id,
            mastery_score=0.5,
            fsrs_stability=3.0,
        )
        concept = KnowledgeNode(
            course_id=course.id, name="Chain Rule", content_node_id=linked.id,
        )
        db.add_all([linked_progress, other_progress, concept])
        await db.commit()

        updated = await update_concept_mastery(db, user.id, "Chain Rule", course.id, correct=True)
        assert updated is not None
        await db.refresh(linked_progress)
        await db.refresh(other_progress)
        assert linked_progress.fsrs_stability != pytest.approx(2.0)
        assert other_progress.fsrs_stability == pytest.approx(3.0)
        assert other_progress.mastery_score == pytest.approx(0.5)


# ── 23. tool failure uses a savepoint ──


@pytest.mark.asyncio
async def test_quiz_tool_failure_keeps_earlier_turn_writes(factory):
    async with factory() as db:
        user = User(name="Owner")
        db.add(user)
        await db.flush()
        course = Course(user_id=user.id, name="Calc")
        db.add(course)
        await db.flush()
        marker = AgentKV(
            user_id=user.id,
            namespace="turn",
            key="earlier",
            value_json={"kept": True},
        )
        db.add(marker)
        await db.flush()
        marker_id = marker.id
        ctx = SimpleNamespace(
            user_id=user.id,
            course_id=course.id,
            actions=[],
            emit_progress=lambda *args, **kwargs: None,
        )
        with patch(
            "services.search.hybrid.hybrid_search",
            new=AsyncMock(side_effect=SQLAlchemyError("boom")),
        ):
            result = await generate_quiz_tool.run({"topic": "limits", "count": 2}, ctx, db)
        assert result.success is False
        db.expire_all()
        still = await db.get(AgentKV, marker_id)
        assert still is not None
        assert still.value_json["kept"] is True
