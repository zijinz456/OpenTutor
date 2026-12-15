"""Handlers that used to catch Exception must keep expected failures local
and let unexpected errors propagate.
"""

import json
import sys
import types
import uuid
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.exc import SQLAlchemyError

from libs.exceptions import ExternalServiceError
from routers.courses_crud import update_layout
from routers.preferences_llm import list_ollama_models
from services.agent.tools.workspace import _execute_command
from services.block_decision.preference import record_block_event
from services.ingestion.document_loader_formats import _extract_xlsx_fallback
from services.memory.pipeline import generate_teaching_state
from services.search.rag_fusion import generate_query_variants


@pytest.mark.asyncio
async def test_invalid_layout_json_becomes_an_empty_layout():
    request = SimpleNamespace(json=AsyncMock(side_effect=json.JSONDecodeError("bad", "", 0)))
    course = SimpleNamespace(metadata_={})
    db = AsyncMock()

    with patch("routers.courses_crud.get_course_or_404", new_callable=AsyncMock, return_value=course):
        result = await update_layout(uuid.uuid4(), request, SimpleNamespace(id=uuid.uuid4()), db)

    assert result == {"status": "ok", "layout": {}}
    assert course.metadata_["spaceLayout"] == {}


@pytest.mark.asyncio
async def test_layout_update_does_not_hide_unexpected_errors():
    request = SimpleNamespace(json=AsyncMock(side_effect=RuntimeError("parser bug")))

    with pytest.raises(RuntimeError, match="parser bug"):
        await update_layout(uuid.uuid4(), request, SimpleNamespace(), AsyncMock())


@pytest.mark.asyncio
async def test_ollama_http_errors_stay_external_service_errors():
    with patch(
        "routers.preferences_llm.get_ollama_models",
        new_callable=AsyncMock,
        side_effect=httpx.ConnectError("refused"),
    ):
        with pytest.raises(ExternalServiceError, match="Ollama request failed"):
            await list_ollama_models(base_url="http://127.0.0.1:11434", user=SimpleNamespace())


@pytest.mark.asyncio
async def test_ollama_listing_does_not_hide_unexpected_errors():
    with patch(
        "routers.preferences_llm.get_ollama_models",
        new_callable=AsyncMock,
        side_effect=RuntimeError("bug"),
    ):
        with pytest.raises(RuntimeError, match="bug"):
            await list_ollama_models(base_url=None, user=SimpleNamespace())


@pytest.mark.asyncio
async def test_teaching_state_database_failure_returns_none():
    with patch(
        "services.loom_graph.get_mastery_graph",
        new_callable=AsyncMock,
        side_effect=SQLAlchemyError("db down"),
    ):
        result = await generate_teaching_state(AsyncMock(), uuid.uuid4(), uuid.uuid4())

    assert result is None


@pytest.mark.asyncio
async def test_teaching_state_unexpected_error_propagates():
    with patch(
        "services.loom_graph.get_mastery_graph",
        new_callable=AsyncMock,
        side_effect=RuntimeError("graph bug"),
    ):
        with pytest.raises(RuntimeError, match="graph bug"):
            await generate_teaching_state(AsyncMock(), uuid.uuid4(), uuid.uuid4())


@pytest.mark.asyncio
async def test_block_event_database_failure_is_logged_and_swallowed():
    db = MagicMock()
    db.flush = AsyncMock(side_effect=SQLAlchemyError("db down"))

    await record_block_event(db, uuid.uuid4(), uuid.uuid4(), "view", "notes")


@pytest.mark.asyncio
async def test_block_event_unexpected_error_propagates():
    with patch("models.preference.PreferenceSignal", side_effect=RuntimeError("model bug")):
        with pytest.raises(RuntimeError, match="model bug"):
            await record_block_event(AsyncMock(), uuid.uuid4(), uuid.uuid4(), "view", "notes")


@pytest.mark.asyncio
async def test_focus_topic_rejects_invalid_ids_without_catching_db_errors():
    ctx = SimpleNamespace(course_id=uuid.uuid4(), actions=[])
    with pytest.raises(ValueError, match="Invalid node_id"):
        await _execute_command(
            "focus_topic",
            {"node_id": "not-a-uuid", "section": "notes"},
            ctx,
            MagicMock(),
        )

    db = MagicMock()
    db.get = AsyncMock(side_effect=SQLAlchemyError("db down"))
    with pytest.raises(SQLAlchemyError):
        await _execute_command(
            "focus_topic",
            {"node_id": str(uuid.uuid4()), "section": "notes"},
            ctx,
            db,
        )


@pytest.mark.asyncio
async def test_query_variants_degrade_on_llm_errors_only():
    client = AsyncMock()
    client.extract.side_effect = httpx.ConnectError("down")
    with patch("services.search.rag_fusion.get_llm_client", return_value=client):
        assert await generate_query_variants("photosynthesis") == []

    client.extract.side_effect = AttributeError("bug")
    with patch("services.search.rag_fusion.get_llm_client", return_value=client):
        with pytest.raises(AttributeError, match="bug"):
            await generate_query_variants("photosynthesis")


def test_corrupt_xlsx_returns_empty_text(tmp_path, monkeypatch):
    fake = types.ModuleType("openpyxl")

    def load_workbook(*_args, **_kwargs):
        raise zipfile.BadZipFile("not a workbook")

    fake.load_workbook = load_workbook
    monkeypatch.setitem(sys.modules, "openpyxl", fake)
    path = tmp_path / "notes.xlsx"
    path.write_bytes(b"not a zip")

    title, body = _extract_xlsx_fallback(str(path))

    assert title == "notes"
    assert body == ""


def test_xlsx_parser_bugs_propagate(tmp_path, monkeypatch):
    fake = types.ModuleType("openpyxl")

    def load_workbook(*_args, **_kwargs):
        raise RuntimeError("parser bug")

    fake.load_workbook = load_workbook
    monkeypatch.setitem(sys.modules, "openpyxl", fake)
    path = tmp_path / "notes.xlsx"
    path.write_bytes(b"PK")

    with pytest.raises(RuntimeError, match="parser bug"):
        _extract_xlsx_fallback(str(path))
