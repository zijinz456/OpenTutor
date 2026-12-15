"""FSRS grade-handling and interval edge-case tests (issue #21).

Complements test_fsrs.py (basic scheduling, forgetting cost, urgency) and
test_fsrs_bkt_properties.py (hypothesis invariants) with the gaps called out
in the issue: the Hard grade had zero coverage, and no test pinned the
cross-grade orderings (difficulty, stability, interval) or the
overdue / interval-floor / difficulty-clamp edges.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from services.spaced_repetition.fsrs import (
    DEFAULT_W,
    FSRSCard,
    _initial_difficulty,
    _initial_stability,
    _next_stability,
    _retrievability,
    _same_day_stability,
    review_card,
)

_NOW = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)


def _review_state_card(
    stability: float = 10.0, difficulty: float = 5.0, days_since_review: int = 10
) -> FSRSCard:
    return FSRSCard(
        difficulty=difficulty,
        stability=stability,
        reps=3,
        lapses=0,
        state="review",
        last_review=_NOW - timedelta(days=days_since_review),
    )


# ── First review: all four grades ──


def test_first_review_hard_enters_learning() -> None:
    card, log = review_card(FSRSCard(), rating=2, now=_NOW)
    assert card.state == "learning"
    assert card.reps == 1 and card.lapses == 0
    assert log.scheduled_days == 1  # Learning cards come back tomorrow
    assert card.due == _NOW + timedelta(days=1)


def test_initial_difficulty_ordering_across_grades() -> None:
    # Harder recall (lower grade) must not start with lower difficulty.
    # With DEFAULT_W the Good/Easy values clamp at the 1.0 floor, so the
    # ordering is monotone non-increasing with a strict gap at the top.
    d = [_initial_difficulty(g) for g in (1, 2, 3, 4)]
    assert d[0] > d[1] >= d[2] >= d[3]
    assert all(1.0 <= x <= 10.0 for x in d)


def test_initial_stability_ordering_across_grades() -> None:
    s = [_initial_stability(g) for g in (1, 2, 3, 4)]
    assert s[0] < s[1] < s[2] < s[3]
    assert all(x >= 0.1 for x in s)


# ── Subsequent reviews: grade effects ──


def test_hard_penalty_yields_less_stability_growth_than_good() -> None:
    s_hard = _next_stability(d=5.0, s=10.0, r=0.9, rating=2)
    s_good = _next_stability(d=5.0, s=10.0, r=0.9, rating=3)
    s_easy = _next_stability(d=5.0, s=10.0, r=0.9, rating=4)
    assert s_hard < s_good < s_easy
    assert s_hard > 10.0  # Hard is still a success: stability must not shrink


def test_interval_ordering_across_grades_on_mature_card() -> None:
    intervals = {}
    for grade in (1, 2, 3, 4):
        _, log = review_card(_review_state_card(), rating=grade, now=_NOW)
        intervals[grade] = log.scheduled_days
    assert intervals[1] == 1  # Again always comes back tomorrow
    assert intervals[2] <= intervals[3] <= intervals[4]
    assert intervals[4] > 1


def test_again_on_review_card_lapses_to_relearning() -> None:
    card, _ = review_card(_review_state_card(), rating=1, now=_NOW)
    assert card.state == "relearning"
    assert card.lapses == 1
    assert card.due == _NOW + timedelta(days=1)


def test_hard_on_review_card_stays_in_review() -> None:
    card, _ = review_card(_review_state_card(), rating=2, now=_NOW)
    assert card.state == "review"
    assert card.lapses == 0


# ── Edge cases ──


def test_overdue_review_still_schedules_forward() -> None:
    # 100 days late on a 10-day-stability card: retrievability is tiny, but
    # a Good recall must still grow stability and schedule into the future
    card = _review_state_card(stability=10.0, days_since_review=100)
    updated, log = review_card(card, rating=3, now=_NOW)
    assert updated.stability > 10.0  # Successful recall after deep decay
    assert log.elapsed_days == 100
    assert updated.due > _NOW
    assert log.scheduled_days >= 1


def test_minimum_interval_floor_is_one_day() -> None:
    # Tiny stability must never produce a zero/negative interval
    card = _review_state_card(stability=0.2, days_since_review=2)
    _, log = review_card(card, rating=2, now=_NOW)
    assert log.scheduled_days >= 1


def test_difficulty_stays_clamped_under_repeated_failure() -> None:
    card = _review_state_card(difficulty=9.5, stability=5.0)
    for i in range(20):
        card, _ = review_card(card, rating=1, now=_NOW + timedelta(days=i + 1))
        assert 1.0 <= card.difficulty <= 10.0
    assert card.lapses == 20


def test_difficulty_stays_clamped_under_repeated_easy() -> None:
    card = _review_state_card(difficulty=1.5, stability=5.0)
    now = _NOW
    for i in range(20):
        now = now + timedelta(days=30)
        card, _ = review_card(card, rating=4, now=now)
        assert 1.0 <= card.difficulty <= 10.0


def test_same_day_second_review_inflates_less_than_spaced_review() -> None:
    # Two Good reviews 2 hours apart must grow stability less than the same
    # second review after 10 days (FSRS-5 same-day formula)
    same_day, _ = review_card(_review_state_card(stability=10.0), rating=3, now=_NOW)
    same_day, _ = review_card(same_day, rating=3, now=_NOW + timedelta(hours=2))

    spaced, _ = review_card(_review_state_card(stability=10.0), rating=3, now=_NOW)
    spaced, _ = review_card(spaced, rating=3, now=_NOW + timedelta(days=10))

    assert same_day.stability < spaced.stability


def test_naive_datetime_last_review_handled() -> None:
    # DB rows can round-trip naive datetimes; review_card must not crash
    card = FSRSCard(
        difficulty=5.0,
        stability=8.0,
        reps=2,
        state="review",
        last_review=datetime(2026, 6, 1, 12, 0),  # naive
    )
    updated, log = review_card(card, rating=3, now=_NOW)
    assert updated.due > _NOW
    assert log.elapsed_days == 9


# -- Invalid grades --


@pytest.mark.parametrize(
    "make_card", [FSRSCard, _review_state_card], ids=["new", "review"]
)
@pytest.mark.parametrize("grade", [0, 5, -1, 22, 99])
def test_review_card_rejects_grade_outside_1_to_4(
    make_card: Callable[[], FSRSCard], grade: int
) -> None:
    # Before the guard, grade 0 read w[-1] as the initial stability, grades
    # 5-21 were scored like Good/Easy and 22+ raised IndexError.
    card = make_card()
    before = (
        card.difficulty,
        card.stability,
        card.reps,
        card.lapses,
        card.state,
        card.last_review,
        card.due,
    )
    with pytest.raises(ValueError, match="rating"):
        review_card(card, rating=grade, now=_NOW)
    # A rejected review must leave the card untouched.
    assert before == (
        card.difficulty,
        card.stability,
        card.reps,
        card.lapses,
        card.state,
        card.last_review,
        card.due,
    )


# -- Scheduling and review history --


@pytest.mark.parametrize(
    "grade, state, days",
    [(1, "learning", 1), (2, "learning", 1), (3, "review", 2), (4, "review", 6)],
    ids=["again", "hard", "good", "easy"],
)
def test_first_review_schedule_and_history(grade: int, state: str, days: int) -> None:
    """First reviews log the original state and never count as lapses."""
    card, log = review_card(FSRSCard(), rating=grade, now=_NOW)

    assert (log.state, log.rating, log.elapsed_days) == ("new", grade, 0)
    assert (card.state, card.reps, card.lapses) == (state, 1, 0)
    assert log.scheduled_days == days
    assert card.due == _NOW + timedelta(days=days)


@pytest.mark.parametrize(
    "grade, difficulty, days",
    [(1, 5.906, 1), (2, 5.433, 16), (3, 4.960, 29), (4, 4.487, 60)],
    ids=["again", "hard", "good", "easy"],
)
def test_review_at_ninety_percent_recall(
    grade: int, difficulty: float, days: int
) -> None:
    """At ten days of elapsed time and stability, default recall is 90%."""
    card, log = review_card(_review_state_card(), rating=grade, now=_NOW)

    assert card.difficulty == pytest.approx(difficulty)
    assert log.state == "review"
    assert log.elapsed_days == 10
    assert log.scheduled_days == days
    assert card.due == _NOW + timedelta(days=days)


def test_mixed_grades_through_lapse_and_recovery() -> None:
    """Carry difficulty and lapse history across reviews on each due date."""
    card = FSRSCard()
    for grade, difficulty, days, state in [
        (2, 3.370019, 1, "learning"),
        (3, 3.346318, 4, "review"),
        (1, 4.581732, 1, "relearning"),
        (4, 4.033346, 9, "review"),
    ]:
        previous_state = card.state
        now = card.due or _NOW
        card, log = review_card(card, rating=grade, now=now)

        assert log.state == previous_state
        assert card.state == state
        assert card.difficulty == pytest.approx(difficulty, abs=1e-6)
        assert card.due == now + timedelta(days=days)

    assert (card.reps, card.lapses) == (4, 1)


@pytest.mark.parametrize("seconds_early, same_day", [(1, True), (0, False)])
def test_same_day_cutoff_uses_unrounded_elapsed_time(
    seconds_early: int, same_day: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both logs round to one day. The formula switches on the unrounded elapsed time."""
    weights = list(DEFAULT_W)
    weights[17] = 0.5
    weights[18] = 0.0
    weights[19] = 0.3
    monkeypatch.setattr("services.spaced_repetition.fsrs.DEFAULT_W", weights)

    card = _review_state_card(days_since_review=1)
    now = _NOW - timedelta(seconds=seconds_early)
    card, log = review_card(card, rating=3, now=now)

    assert log.elapsed_days == 1
    elapsed = 1 - seconds_early / 86400
    if same_day:
        expected = _same_day_stability(10.0, 3, weights)
    else:
        expected = _next_stability(5.0, 10.0, _retrievability(elapsed, 10.0, weights), 3, weights)
    assert card.stability == pytest.approx(expected)
    assert _same_day_stability(10.0, 3, weights) != pytest.approx(
        _next_stability(5.0, 10.0, _retrievability(1.0, 10.0, weights), 3, weights)
    )


def test_overdue_review_uses_last_review_and_reschedules_from_now() -> None:
    """An overdue card accrues the full delay and gets a fresh due date."""
    card = _review_state_card(days_since_review=40)
    card.due = _NOW - timedelta(days=30)
    card, log = review_card(card, rating=3, now=_NOW)

    assert log.elapsed_days == 40
    _, on_time = review_card(_review_state_card(), rating=3, now=_NOW)
    assert log.scheduled_days > on_time.scheduled_days
    assert card.last_review == log.review_time == _NOW
    assert card.due == _NOW + timedelta(days=log.scheduled_days)


def test_long_interval_reaches_last_representable_due_date() -> None:
    """With no interval cap, a same-day review can schedule up to datetime.max."""
    latest = datetime.max.replace(tzinfo=UTC)
    now = latest - timedelta(days=36_500)
    card = FSRSCard(state="review", reps=20, stability=36_500, last_review=now)
    card, log = review_card(card, rating=3, now=now)

    assert log.scheduled_days == 36_500
    assert card.due == latest


def test_same_day_review_floors_zero_rounded_interval() -> None:
    """A successful review with sub-half-day stability still schedules tomorrow."""
    card = _review_state_card(stability=0.4, days_since_review=0)
    card, log = review_card(card, rating=3, now=_NOW)

    assert round(card.stability) == 0
    assert log.scheduled_days == 1
    assert card.due == _NOW + timedelta(days=1)
