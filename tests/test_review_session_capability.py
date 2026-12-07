"""Keep disabled LECTOR distinct from a successful empty review session."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from fastapi import HTTPException
from routers import progress_knowledge
from services import lector


@pytest.mark.asyncio
async def test_disabled_review_keeps_404_contract(monkeypatch):
    monkeypatch.setattr(progress_knowledge.settings, "enable_experimental_lector", False)
    review = AsyncMock()
    monkeypatch.setattr(lector, "get_smart_review_session", review)
    with pytest.raises(HTTPException) as exc:
        await progress_knowledge.get_review_session(
            uuid.uuid4(), user=SimpleNamespace(id=uuid.uuid4()), db=AsyncMock()
        )
    assert exc.value.status_code == 404
    review.assert_not_awaited()


@pytest.mark.asyncio
async def test_enabled_empty_review_is_a_success(monkeypatch):
    monkeypatch.setattr(progress_knowledge.settings, "enable_experimental_lector", True)
    review = AsyncMock(return_value=[])
    monkeypatch.setattr(lector, "get_smart_review_session", review)
    course_id, user_id, db = uuid.uuid4(), uuid.uuid4(), AsyncMock()
    result = await progress_knowledge.get_review_session(
        course_id, max_items=5, user=SimpleNamespace(id=user_id), db=db
    )
    assert result == {"course_id": str(course_id), "items": [], "count": 0}
    review.assert_awaited_once_with(db, user_id, course_id, max_items=5)
