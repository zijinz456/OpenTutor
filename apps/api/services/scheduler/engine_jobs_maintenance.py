"""Scheduler maintenance jobs — core agent loop and infrastructure tasks.

Jobs:
- agenda_tick_job       — unified proactive agent loop (every 2 hours)
- weekly_prep_job       — weekly study prep (Monday 8:00 AM)
- scrape_refresh_job    — auto-scrape refresh (every hour)
- memory_consolidation_job — dedup/decay/categorize (every 6 hours)
- timing_analysis_job   — no-op stub
- escalation_check_job  — no-op stub
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone, timedelta

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from config import settings
from database import async_session
from models.agent_task import AgentTask
from models.study_goal import StudyGoal
from services.activity.engine import submit_task
from services.provenance import build_provenance
from services.scheduler.engine_helpers import _get_user_ids, _push_notification

logger = logging.getLogger(__name__)


# ── Weekly prep helpers ──────────────────────────────────────────────


async def _get_or_create_weekly_review_goal(
    db,
    user_id: uuid.UUID,
    week_start: datetime,
) -> StudyGoal:
    result = await db.execute(
        select(StudyGoal)
        .where(
            StudyGoal.user_id == user_id,
            StudyGoal.status == "active",
            StudyGoal.course_id.is_(None),
        )
        .order_by(StudyGoal.created_at.asc())
    )
    goals = result.scalars().all()
    for goal in goals:
        metadata = goal.metadata_json or {}
        if metadata.get("goal_kind") == "weekly_review":
            goal.target_date = week_start + timedelta(days=6)
            goal.metadata_json = {
                **metadata,
                "system_managed": True,
            }
            await db.commit()
            await db.refresh(goal)
            return goal

    goal = StudyGoal(
        user_id=user_id,
        course_id=None,
        title="Stay on track this week",
        objective="Refresh priorities every week, review deadlines, and keep one clear next study action active.",
        success_metric="Complete a weekly review and keep the next action current.",
        current_milestone="Weekly review queue initialized",
        next_action="Review this week's queued study task.",
        status="active",
        confidence="system",
        target_date=week_start + timedelta(days=6),
        metadata_json={"goal_kind": "weekly_review", "system_managed": True},
    )
    db.add(goal)
    await db.commit()
    await db.refresh(goal)
    return goal


async def _has_scheduled_weekly_task(
    db,
    user_id: uuid.UUID,
    goal_id: uuid.UUID,
    week_start: datetime,
) -> bool:
    result = await db.execute(
        select(AgentTask)
        .where(
            AgentTask.user_id == user_id,
            AgentTask.goal_id == goal_id,
            AgentTask.task_type == "weekly_prep",
            AgentTask.source == "scheduler",
            AgentTask.created_at >= week_start,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


# ── Jobs ─────────────────────────────────────────────────────────────


async def weekly_prep_job():
    """Weekly prep job — triggers WF-2 for all users every Monday."""
    logger.info("Running weekly prep job...")
    now = datetime.now(timezone.utc)
    week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)

    user_ids = await _get_user_ids()
    for user_id in user_ids:
        try:
            async with async_session() as db:
                goal = await _get_or_create_weekly_review_goal(db, user_id, week_start)
                if await _has_scheduled_weekly_task(db, user_id, goal.id, week_start):
                    continue
                await submit_task(
                    user_id=user_id,
                    goal_id=goal.id,
                    task_type="weekly_prep",
                    title=f"Weekly review for {week_start.date().isoformat()}",
                    summary="Scheduler queued a weekly review to refresh your study plan and next action.",
                    source="scheduler",
                    input_json={
                        "trigger": "weekly_scheduler",
                        "week_start": week_start.date().isoformat(),
                    },
                    metadata_json={
                        "provenance": build_provenance(
                            workflow="weekly_prep",
                            generated=True,
                            source_labels=["workflow", "generated", "scheduler"],
                            scheduler_trigger="weekly_scheduler",
                        ),
                        "scheduler": {
                            "job": "weekly_prep",
                            "week_start": week_start.date().isoformat(),
                        },
                    },
                    max_attempts=2,
                )
            await _push_notification(
                user_id,
                "Weekly Review Queued",
                "OpenTutor queued your weekly review task. Approve or inspect it from the activity panel once it starts.",
                category="weekly_prep",
            )
        except (ValueError, RuntimeError, ConnectionError, TimeoutError, OSError) as e:
            logger.exception("Weekly prep failed for user %s", user_id)


def _recent_chat_user_ids_stmt(cutoff: datetime):
    """Users with a chat row at or after ``cutoff``.

    ``chat_message_logs`` is keyed by ``session_id``. The owning user lives on
    ``chat_sessions``, so the inactivity skip has to join the two tables.
    """
    from models.chat_message import ChatMessageLog
    from models.chat_session import ChatSession

    return (
        select(ChatSession.user_id)
        .join(ChatMessageLog, ChatMessageLog.session_id == ChatSession.id)
        .where(ChatMessageLog.created_at >= cutoff)
        .distinct()
    )


async def _recently_active_user_ids(
    db,
    *,
    now: datetime | None = None,
) -> set[uuid.UUID]:
    """User ids with chat activity in the last 7 days, as UUID objects.

    ORM UUID columns come back as strings from some drivers. Coerce every
    value so membership tests against ``_get_user_ids()`` succeed.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=7)
    result = await db.execute(_recent_chat_user_ids_stmt(cutoff))
    active: set[uuid.UUID] = set()
    for row in result.all():
        value = row[0]
        if isinstance(value, uuid.UUID):
            active.add(value)
            continue
        if value is None:
            continue
        try:
            active.add(uuid.UUID(str(value)))
        except (TypeError, ValueError):
            logger.warning(
                "Ignoring chat session user id that is not a UUID: %r",
                value,
            )
    return active


async def agenda_tick_job():
    """Unified agenda tick — the core proactive agent loop.

    Replaces: fsrs_review_job, daily_suggestion_job, progress_driven_review_job,
    inactivity_alert_job, study_reminder_job.

    For each user, runs the agenda service which:
    1. Collects signals (goals, deadlines, forgetting risk, weak areas, inactivity)
    2. Ranks deterministically (no LLM)
    3. Deduplicates to avoid spam
    4. Materialises a single AgentTask if warranted
    5. Optionally notifies the user

    UPGRADED (Phase 1): After the deterministic tick, runs an LLM-enhanced
    Ambient Study Monitor (OpenClaw Heartbeat pattern) that can make richer
    decisions: trigger goal pursuit, generate reports, or craft personalised
    notifications.
    """
    from models.course import Course
    from services.agent.agenda import run_agenda_tick

    import time as _time

    _start = _time.monotonic()
    logger.info("Running agenda tick job...")
    ticks_run = 0
    tasks_created = 0
    ambient_actions = 0
    skipped_users = 0
    sem = asyncio.Semaphore(5)

    user_ids = await _get_user_ids()

    # Skip users with no chat activity in the last 7 days.
    active_user_ids: list[uuid.UUID] = []
    try:
        async with async_session() as _db:
            recent_active = await _recently_active_user_ids(_db)
            for uid in user_ids:
                uid_key = uid if isinstance(uid, uuid.UUID) else uuid.UUID(str(uid))
                if uid_key in recent_active:
                    active_user_ids.append(uid)
                else:
                    skipped_users += 1
    except (SQLAlchemyError, ImportError, ValueError) as e:
        active_user_ids = list(user_ids)  # Fallback: process everyone
        logger.warning(
            "Activity filter skipped (table may not exist): %s",
            e,
            exc_info=True,
        )

    if skipped_users:
        logger.info("Agenda tick: skipping %d inactive users", skipped_users)

    async def _process_user(user_id: uuid.UUID) -> tuple[int, int, int]:
        """Process a single user's agenda ticks + ambient monitor."""
        u_ticks = 0
        u_tasks = 0
        u_ambient = 0

        async with sem, async_session() as db:
            course_result = await db.execute(
                select(Course.id).where(Course.user_id == user_id)
            )
            course_ids = [row[0] for row in course_result.all()]

            # Also run a cross-course tick (course_id=None) for inactivity, etc.
            tick_targets = [None] + course_ids

            for course_id in tick_targets:
                try:
                    run = await run_agenda_tick(
                        user_id=user_id,
                        course_id=course_id,
                        trigger="scheduler",
                        db=db,
                        notify=True,
                    )
                    u_ticks += 1
                    if run.status not in ("noop", "failed"):
                        u_tasks += 1
                except (ValueError, RuntimeError, ConnectionError, TimeoutError, OSError) as e:
                    logger.exception(
                        "Agenda tick failed for user=%s course=%s",
                        user_id, course_id,
                    )

            # --- Ambient Study Monitor (LLM deliberation layer) ---
            if not settings.ambient_monitor_enabled:
                return u_ticks, u_tasks, u_ambient
            try:
                from services.agent.ambient_monitor import (
                    gather_learning_state,
                    llm_deliberate,
                    execute_ambient_decision,
                )
                from services.agent.agenda_signals import collect_signals

                all_signals = await collect_signals(user_id, course_id=None, db=db)
                state = await gather_learning_state(user_id, all_signals, db)
                decision = await llm_deliberate(state)

                if decision and decision.get("action") != "silent":
                    status = await execute_ambient_decision(user_id, decision, db)
                    u_ambient += 1
                    logger.info(
                        "Ambient monitor for user=%s: action=%s status=%s reason=%s",
                        user_id, decision.get("action"), status, decision.get("reason", ""),
                    )
            except (ValueError, RuntimeError, ConnectionError, TimeoutError, OSError) as e:
                logger.exception("Ambient monitor skipped for user %s", user_id)

        return u_ticks, u_tasks, u_ambient

    results = await asyncio.gather(
        *[_process_user(uid) for uid in active_user_ids],
        return_exceptions=True,
    )
    for r in results:
        if isinstance(r, tuple):
            ticks_run += r[0]
            tasks_created += r[1]
            ambient_actions += r[2]
        elif isinstance(r, Exception):
            logger.error("Agenda tick outer loop failed: %s", r)

    _elapsed = (_time.monotonic() - _start) * 1000
    logger.info(
        "Agenda tick complete: ticks=%d tasks_created=%d ambient_actions=%d "
        "active_users=%d skipped=%d elapsed=%.0fms",
        ticks_run, tasks_created, ambient_actions,
        len(active_user_ids), skipped_users, _elapsed,
    )


async def scrape_refresh_job():
    """Auto-scrape refresh job — re-scrape enabled URLs with change detection."""
    logger.info("Running auto-scrape refresh job...")
    try:
        from services.scraper.runner import run_scrape_refresh

        async with async_session() as db:
            result = await run_scrape_refresh(db)
            await db.commit()
            logger.info(
                "Scrape refresh: scraped=%d skipped=%d failed=%d",
                result["scraped"], result["skipped"], result["failed"],
            )
    except (SQLAlchemyError, ImportError, KeyError, OSError):
        logger.exception("Scrape refresh job failed")


async def memory_consolidation_job():
    """Memory consolidation job — dedup, decay, and categorize memories.

    Runs the MemoryConsolidationAgent pipeline (OpenClaw cron lane pattern):
    1. Deduplication (word overlap + same-type matching)
    2. Recency decay (type-aware half-life)
    3. Categorization (memU 3-layer pattern via LLM)

    Runs every 6 hours for all users.
    """
    logger.info("Running memory consolidation job...")
    user_ids = await _get_user_ids()

    total_deduped = 0
    total_decayed = 0
    total_categorized = 0

    for user_id in user_ids:
        try:
            async with async_session() as db:
                from services.agent.memory_agent import run_full_consolidation
                consolidation = await run_full_consolidation(db, user_id)
                total_deduped += consolidation.get("deduped", 0)
                total_decayed += consolidation.get("decayed", 0)
                total_categorized += consolidation.get("categorized", 0)

        except (ValueError, RuntimeError, ConnectionError, TimeoutError, OSError) as e:
            logger.exception("Memory consolidation failed for user %s", user_id)

    logger.info(
        "Memory consolidation complete: deduped=%d decayed=%d categorized=%d",
        total_deduped, total_decayed, total_categorized,
    )


# NOTE: The following jobs have been consolidated into agenda_tick_job:
# - inactivity_alert_job  → inactivity signal
# - daily_suggestion_job  → forgetting_risk signal
# - progress_driven_review_job → weak_area signal
# - study_reminder_job    → active_goal + deadline signals
# - fsrs_review_job       → forgetting_risk signal


async def canvas_session_keepalive_job():
    """Keep Canvas sessions alive by periodically visiting the check URL.

    Canvas sessions expire after ~30 minutes of inactivity.  This job runs
    every 20 minutes and makes a lightweight HTTP request with the saved
    session cookies, which causes the Canvas server to reset the cookie
    expiry (Set-Cookie headers with renewed max-age).

    If a session is found to have expired (401 / redirect to login), it is
    marked invalid so the user knows to re-authenticate.
    """
    import json

    import httpx
    from sqlalchemy import select

    from models.scrape import AuthSession
    from services.browser.session_manager import SessionManager, _encrypt_data

    logger.info("Running Canvas session keep-alive job...")
    kept_alive = 0
    expired = 0
    skipped = 0

    try:
        async with async_session() as db:
            result = await db.execute(
                select(AuthSession).where(
                    AuthSession.is_valid.is_(True),
                    AuthSession.check_url.isnot(None),
                )
            )
            sessions = result.scalars().all()

            for session in sessions:
                state_path = SessionManager.state_file(session.session_name)
                if not state_path.exists():
                    skipped += 1
                    continue

                try:
                    state = SessionManager._load_state_json(state_path)
                    cookie_jar = {
                        c["name"]: c["value"] for c in state.get("cookies", [])
                    }
                    if not cookie_jar:
                        skipped += 1
                        continue

                    async with httpx.AsyncClient(
                        cookies=cookie_jar,
                        follow_redirects=True,
                        timeout=10.0,
                    ) as client:
                        # Lightweight ping — Canvas /api/v1/users/self returns small JSON
                        ping_url = (
                            session.check_url.rstrip("/") + "/api/v1/users/self"
                            if "/api/v1" not in session.check_url
                            else session.check_url
                        )
                        resp = await client.get(ping_url)

                    final_url = str(resp.url).lower()
                    if resp.status_code in (401, 403) or "login" in final_url:
                        logger.info(
                            "Canvas session expired (status=%d url=%s): %s",
                            resp.status_code, final_url, session.session_name,
                        )
                        session.is_valid = False
                        expired += 1
                    else:
                        # Merge any refreshed cookies back into the saved state
                        refreshed = dict(resp.cookies)
                        if refreshed:
                            for cookie in state.get("cookies", []):
                                if cookie["name"] in refreshed:
                                    cookie["value"] = refreshed[cookie["name"]]
                            state_path.write_text(
                                _encrypt_data(json.dumps(state, indent=2))
                            )
                            state_path.chmod(0o600)

                        session.last_validated_at = datetime.now(timezone.utc)
                        kept_alive += 1
                        logger.debug(
                            "Canvas session kept alive: %s", session.session_name
                        )

                except (OSError, RuntimeError, ConnectionError, TimeoutError) as e:
                    logger.warning(
                        "Canvas keep-alive failed for %s: %s",
                        session.session_name, e,
                    )
                    skipped += 1
                except Exception as e:  # httpx errors
                    if "httpx" in type(e).__module__ or "anyio" in type(e).__module__:
                        logger.warning(
                            "Canvas keep-alive HTTP error for %s: %s",
                            session.session_name, e,
                        )
                        skipped += 1
                    else:
                        raise

            await db.commit()

    except (SQLAlchemyError, ImportError, OSError) as e:
        logger.exception("Canvas keep-alive job failed")

    logger.info(
        "Canvas session keep-alive: kept_alive=%d expired=%d skipped=%d",
        kept_alive, expired, skipped,
    )


async def timing_analysis_job():
    """Timing analysis — no-op stub (notification system removed in Phase 1.1)."""
    logger.debug("Timing analysis job skipped (notification system removed)")


async def escalation_check_job():
    """Escalation check — no-op stub (notification system removed in Phase 1.1)."""
    logger.debug("Escalation check job skipped (notification system removed)")
