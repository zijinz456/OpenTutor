"""Preference cascade resolver (Git Config pattern).

7-layer cascade: temporary → course_scene → course → global_scene → global → template → system_default.
Scene-scoped prefs (course_scene/global_scene) use UserPreference.scene_type to match the active scene.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.preference import UserPreference
from schemas.preference import ResolvedPreferences

# System defaults — baseline preferences when nothing is configured
SYSTEM_DEFAULTS: dict[str, str] = {
    "note_format": "bullet_point",
    "detail_level": "balanced",
    "language": "en",
    "layout_preset": "balanced",
    "explanation_style": "step_by_step",
    "quiz_difficulty": "adaptive",
    "visual_preference": "auto",
}

# Priority order: later scopes override earlier ones (Git Config pattern)
# Applied in order: system_default → template → global → global_scene → course → course_scene → temporary
# So 'temporary' has highest priority (last applied wins)
SCOPE_PRIORITY = [
    "template",
    "global",
    "global_scene",
    "course",
    "course_scene",
    "temporary",
]


async def resolve_preferences(
    db: AsyncSession,
    user_id: uuid.UUID,
    course_id: uuid.UUID | None = None,
    scene: str | None = None,
) -> ResolvedPreferences:
    """Resolve all preferences using the 7-layer cascade.

    For each dimension, apply scopes in priority order.
    Last match wins (highest priority last).
    """
    # Layer 7: Start with system defaults
    resolved: dict[str, str] = dict(SYSTEM_DEFAULTS)
    sources: dict[str, str] = {k: "system_default" for k in SYSTEM_DEFAULTS}

    # Load all user preferences in one query
    query = select(UserPreference).where(UserPreference.user_id == user_id)
    result = await db.execute(query)
    all_prefs = result.scalars().all()

    # Group by scope
    by_scope: dict[str, list[UserPreference]] = {scope: [] for scope in SCOPE_PRIORITY}
    for pref in all_prefs:
        if pref.scope in by_scope:
            by_scope[pref.scope].append(pref)

    # Apply in priority order (template first → temporary last = highest priority)
    for scope in SCOPE_PRIORITY:
        for pref in by_scope[scope]:
            if pref.dismissed_at is not None:
                continue
            # Course-scoped prefs apply only when a matching course context exists.
            if scope in ("course", "course_scene"):
                if not course_id:
                    continue
                if pref.course_id != course_id:
                    continue

            # Scene-scoped prefs only apply if scene matches
            if scope in ("course_scene", "global_scene"):
                if not scene:
                    continue
                if pref.scene_type != scene:
                    continue

            resolved[pref.dimension] = pref.value
            sources[pref.dimension] = scope

    return ResolvedPreferences(preferences=resolved, sources=sources)


async def save_preference(
    db: AsyncSession,
    user_id: uuid.UUID,
    dimension: str,
    value: str,
    scope: str = "global",
    course_id: uuid.UUID | None = None,
    source: str = "behavior",
    confidence: float = 0.5,
    scene: str | None = None,
) -> UserPreference:
    """Save or update a preference at a specific scope level.

    SQLite ignores SELECT ... FOR UPDATE, so two concurrent saves could both
    insert. The generated course_key/scene_key unique constraint collapses
    NULL course and scene values, and ON CONFLICT updates the existing row.
    """
    stmt = (
        sqlite_insert(UserPreference)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            course_id=course_id,
            scope=scope,
            dimension=dimension,
            value=value,
            source=source,
            confidence=confidence,
            scene_type=scene,
        )
        .on_conflict_do_update(
            index_elements=[
                "user_id",
                "dimension",
                "scope",
                "course_key",
                "scene_key",
            ],
            set_={
                "value": value,
                "source": source,
                "confidence": confidence,
                "updated_at": func.now(),
            },
        )
        .returning(UserPreference)
    )
    # A conflict updates the row already present in this session. Without
    # populate_existing the identity map would keep the pre-update value.
    result = await db.execute(stmt.execution_options(populate_existing=True))
    return result.scalar_one()
