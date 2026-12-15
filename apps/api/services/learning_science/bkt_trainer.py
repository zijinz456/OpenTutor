"""pyBKT-powered parameter estimation for Bayesian Knowledge Tracing.

Upgrades the simplified BKT in ``knowledge_tracer.py`` by using the pyBKT
library's EM algorithm to learn (prior, learns, guesses, slips) from real
student data.  Falls back to the heuristic estimator when pyBKT is
unavailable or data is insufficient.

Phase 4: Learning Digital Twin
"""

import json
import logging
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Minimum observations per concept to justify EM fitting
MIN_OBSERVATIONS_FOR_FIT = 15

# Weekly job runs every Saturday; keep params alive through the full cycle (+1 day grace).
_CACHE_TTL_SECONDS = 8 * 24 * 60 * 60

# Durable copy of fitted params. The in-memory cache dies with the process.
_BKT_NAMESPACE = "bkt_params"
_BKT_KEY = "fitted"


def _cache_key(user_id: uuid.UUID, course_id: uuid.UUID | None) -> str:
    return f"{user_id}:{course_id or 'all'}"


class _TrainedParamsCache:
    """Internal cache for fitted BKT params.

    Encapsulates TTL handling so callers use stable get/set/invalidate APIs
    instead of mutating module-level dicts directly.
    """

    def __init__(self) -> None:
        self._params_by_key: dict[str, dict[str, dict[str, float]]] = {}
        self._updated_at_by_key: dict[str, float] = {}

    def set(
        self,
        *,
        user_id: uuid.UUID,
        course_id: uuid.UUID | None,
        fitted_params: dict[str, dict[str, float]],
        trained_at_ts: float | None = None,
    ) -> None:
        key = _cache_key(user_id, course_id)
        self._params_by_key[key] = fitted_params
        self._updated_at_by_key[key] = trained_at_ts if trained_at_ts is not None else time.time()

    def get(
        self,
        *,
        user_id: uuid.UUID,
        course_id: uuid.UUID | None,
    ) -> dict[str, dict[str, float]] | None:
        key = _cache_key(user_id, course_id)
        cached_at = self._updated_at_by_key.get(key)
        if cached_at is None:
            # Defensive cleanup: a params entry without timestamp is invalid.
            self._params_by_key.pop(key, None)
            return None
        if time.time() - cached_at > _CACHE_TTL_SECONDS:
            self._params_by_key.pop(key, None)
            self._updated_at_by_key.pop(key, None)
            return None
        return self._params_by_key.get(key)

    def invalidate(
        self,
        *,
        user_id: uuid.UUID,
        course_id: uuid.UUID | None = None,
    ) -> None:
        if course_id is not None:
            key = _cache_key(user_id, course_id)
            self._params_by_key.pop(key, None)
            self._updated_at_by_key.pop(key, None)
            return
        prefix = f"{user_id}:"
        keys = [key for key in self._params_by_key if key.startswith(prefix)]
        for key in keys:
            self._params_by_key.pop(key, None)
            self._updated_at_by_key.pop(key, None)


_trained_params_cache = _TrainedParamsCache()


def set_trained_params_cache(
    user_id: uuid.UUID,
    course_id: uuid.UUID | None,
    fitted_params: dict[str, dict[str, float]],
    *,
    trained_at_ts: float | None = None,
) -> None:
    """Persist fitted params in cache."""
    _trained_params_cache.set(
        user_id=user_id,
        course_id=course_id,
        fitted_params=fitted_params,
        trained_at_ts=trained_at_ts,
    )


def get_trained_params_cache(
    user_id: uuid.UUID,
    course_id: uuid.UUID | None,
) -> dict[str, dict[str, float]] | None:
    """Read cached fitted params for a user/course, honoring TTL."""
    return _trained_params_cache.get(user_id=user_id, course_id=course_id)


def invalidate_trained_params_cache(
    user_id: uuid.UUID,
    course_id: uuid.UUID | None = None,
) -> None:
    """Invalidate cache for one course or all courses for a user."""
    _trained_params_cache.invalidate(user_id=user_id, course_id=course_id)


async def _collect_response_data(
    db: AsyncSession,
    user_id: uuid.UUID,
    course_id: uuid.UUID | None = None,
    days: int = 90,
) -> list[dict]:
    """Collect answer history from learning_events and practice_results.

    Returns list of dicts: [{concept, correct, timestamp}, ...]
    """
    from sqlalchemy import text as sa_text

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    # practice_results stores the answer time in answered_at, not created_at.
    # Raw SQL also returns knowledge_points as text on SQLite, so parse it.
    rows = await db.execute(
        sa_text("""
            SELECT
                pr.is_correct,
                pr.answered_at,
                pp.knowledge_points,
                pp.content_node_id
            FROM practice_results pr
            JOIN practice_problems pp ON pr.problem_id = pp.id
            WHERE pr.user_id = :user_id
              AND pr.answered_at >= :cutoff
              AND (:course_id IS NULL OR pp.course_id = :course_id)
            ORDER BY pr.answered_at ASC
        """),
        {
            "user_id": str(user_id),
            "cutoff": cutoff,
            "course_id": str(course_id) if course_id else None,
        },
    )

    data = []
    for row in rows.fetchall():
        for concept in _coerce_concepts(row.knowledge_points, row.content_node_id):
            data.append({
                "concept": concept,
                "correct": bool(row.is_correct),
                "timestamp": row.answered_at,
            })

    return data


def _coerce_concepts(raw: Any, content_node_id: Any) -> list[str]:
    """Turn a knowledge_points value into concept names.

    ORM JSON columns come back parsed, but this trainer reads them with
    text() so SQLite hands back the JSON string.
    """
    concepts = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            concepts = []
        else:
            try:
                concepts = json.loads(text)
            except json.JSONDecodeError:
                concepts = [text]
    if concepts is None:
        concepts = []
    if isinstance(concepts, str):
        concepts = [concepts]
    if not isinstance(concepts, (list, tuple)):
        concepts = []
    names = [str(item) for item in concepts if item not in (None, "")]
    if not names and content_node_id:
        names = [str(content_node_id)]
    return names


def _fit_with_pybkt(data: list[dict]) -> dict[str, dict[str, float]]:
    """Fit BKT parameters per concept using pyBKT EM algorithm.

    Returns {concept: {prior, learns, guesses, slips}} for concepts with
    enough data.
    """
    # Group by concept
    concept_data: dict[str, list[bool]] = {}
    for d in data:
        concept_data.setdefault(d["concept"], []).append(d["correct"])

    # No concept has enough data to justify EM fitting.
    if all(len(responses) < MIN_OBSERVATIONS_FOR_FIT for responses in concept_data.values()):
        return {}

    try:
        from pyBKT.models import Model
    except (ImportError, RuntimeError, OSError) as exc:
        logger.info("pyBKT unavailable — using heuristic BKT params (%s)", exc)
        return {}

    fitted = {}
    for concept, responses in concept_data.items():
        if len(responses) < MIN_OBSERVATIONS_FOR_FIT:
            continue

        try:
            # pyBKT expects data in a specific DataFrame format
            import pandas as pd

            df = pd.DataFrame({
                "user_id": [1] * len(responses),  # Single student
                "skill_name": [concept] * len(responses),
                "correct": [int(r) for r in responses],
                "order_id": list(range(1, len(responses) + 1)),
            })

            model = Model(seed=42)
            model.fit(data=df)

            # Extract learned parameters
            params = model.params()
            if params is not None and concept in params.index:
                row = params.loc[concept]
                fitted[concept] = {
                    "prior": float(row.get("prior", 0.1)),
                    "learns": float(row.get("learns", 0.2)),
                    "guesses": float(row.get("guesses", 0.25)),
                    "slips": float(row.get("slips", 0.1)),
                }
        except (ValueError, KeyError, RuntimeError, TypeError) as e:
            logger.warning("pyBKT fit failed for concept '%s': %s", concept, e)

    return fitted


async def train_bkt_params(
    db: AsyncSession,
    user_id: uuid.UUID,
    course_id: uuid.UUID | None = None,
) -> dict[str, dict[str, float]]:
    """Train BKT parameters from student history.

    Called by weekly cron job.  Results are cached and used by
    ``compute_mastery_with_trained_params()``.
    """
    data = await _collect_response_data(db, user_id, course_id)
    if not data:
        return {}

    # pyBKT's EM fit is synchronous and CPU-bound. Run it off the event loop.
    import asyncio
    fitted = await asyncio.to_thread(_fit_with_pybkt, data)

    trained_at = time.time()
    set_trained_params_cache(user_id, course_id, fitted, trained_at_ts=trained_at)
    await _persist_trained_params(db, user_id, course_id, fitted, trained_at)

    logger.info(
        "BKT training complete: user=%s course=%s concepts_fitted=%d",
        user_id, course_id, len(fitted),
    )
    return fitted


async def _persist_trained_params(
    db: AsyncSession,
    user_id: uuid.UUID,
    course_id: uuid.UUID | None,
    fitted: dict[str, dict[str, float]],
    trained_at: float,
) -> None:
    """Write fitted params to agent_kv and commit them.

    The weekly job does not commit this session itself. Without this commit
    the fit exists only in process memory and disappears on restart.
    """
    from models.agent_kv import AgentKV

    payload = {"params": fitted, "trained_at": trained_at}
    conditions = [
        AgentKV.user_id == user_id,
        AgentKV.namespace == _BKT_NAMESPACE,
        AgentKV.key == _BKT_KEY,
    ]
    if course_id is None:
        conditions.append(AgentKV.course_id.is_(None))
    else:
        conditions.append(AgentKV.course_id == course_id)
    result = await db.execute(select(AgentKV).where(*conditions))
    row = result.scalars().first()
    if row is None:
        db.add(AgentKV(
            user_id=user_id,
            course_id=course_id,
            namespace=_BKT_NAMESPACE,
            key=_BKT_KEY,
            value_json=payload,
        ))
    else:
        row.value_json = payload
        row.version = (row.version or 0) + 1
    await db.commit()


def get_trained_params(
    user_id: uuid.UUID,
    course_id: uuid.UUID | None,
    concept: str,
) -> dict[str, float] | None:
    """Get trained params for a concept, from memory or the last persisted fit."""
    params = get_trained_params_cache(user_id, course_id)
    if params is None:
        loaded = _load_persisted_params(user_id, course_id)
        if loaded is None:
            # Remember the miss so a mastery pass does not reopen the database
            # once per concept. A later train_bkt_params call overwrites this.
            set_trained_params_cache(user_id, course_id, {})
            return None
        set_trained_params_cache(
            user_id,
            course_id,
            loaded["params"],
            trained_at_ts=loaded["trained_at"],
        )
        params = get_trained_params_cache(user_id, course_id)
        if params is None:
            # Persisted fit is older than the cache TTL. Don't re-read it per concept.
            set_trained_params_cache(user_id, course_id, {})
            return None
    return params.get(concept)


def _load_persisted_params(
    user_id: uuid.UUID,
    course_id: uuid.UUID | None,
) -> dict[str, Any] | None:
    """Read the committed fit without using the async engine.

    Called from synchronous mastery code that may already be on the event
    loop, so this opens a short read-only SQLite connection of its own.
    """
    try:
        from config import settings
        from sqlalchemy.engine import make_url

        url = make_url(settings.database_url)
        if not url.drivername.startswith("sqlite"):
            return None
        database = url.database
        if not database or database == ":memory:":
            return None
        path = Path(database).expanduser()
        if not path.is_file():
            return None
        uri = "file:" + quote(str(path.resolve()), safe="/:") + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=0.5) as conn:
            if course_id is None:
                row = conn.execute(
                    """
                    SELECT value_json FROM agent_kv
                    WHERE user_id = ? AND namespace = ? AND key = ? AND course_id IS NULL
                    """,
                    (str(user_id), _BKT_NAMESPACE, _BKT_KEY),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT value_json FROM agent_kv
                    WHERE user_id = ? AND namespace = ? AND key = ? AND course_id = ?
                    """,
                    (str(user_id), _BKT_NAMESPACE, _BKT_KEY, str(course_id)),
                ).fetchone()
    except (OSError, sqlite3.Error, ValueError):
        logger.debug("Persisted BKT params unavailable", exc_info=True)
        return None
    if not row or row[0] is None:
        return None
    raw = row[0]
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, dict):
        return None
    params = raw.get("params")
    trained_at = raw.get("trained_at")
    if not isinstance(params, dict) or not isinstance(trained_at, (int, float)):
        return None
    return {"params": params, "trained_at": float(trained_at)}


def compute_mastery_with_trained_params(
    results: list[bool],
    concept: str,
    user_id: uuid.UUID,
    course_id: uuid.UUID | None = None,
    question_type: str | None = None,
) -> float:
    """Compute mastery using trained params if available, else heuristic.

    Drop-in replacement for ``knowledge_tracer.compute_mastery_from_sequence()``.
    """
    from services.learning_science.knowledge_tracer import (
        BKTParams,
        compute_mastery_from_sequence,
    )

    trained = get_trained_params(user_id, course_id, concept)
    if trained:
        params = BKTParams(
            p_l0=trained["prior"],
            p_t=trained["learns"],
            p_g=trained["guesses"],
            p_s=trained["slips"],
        )
        return compute_mastery_from_sequence(results, question_type, params=params)

    # Fallback to heuristic estimation
    return compute_mastery_from_sequence(results, question_type)
