"""Read-side tests: resolution, context assembly and candidate ranking."""

from __future__ import annotations

import pytest

from src.domain import queries as q
from src.domain.rules import Code

# -- resolution -------------------------------------------------------------

def test_exact_code_beats_fuzzy_name_match(conn):
    """'AND' also appears inside 'Bandra' and 'Hiranandani'."""
    assert q.resolve_store(conn, "AND")["name"] == "Andheri West"


def test_store_resolves_by_name_fragment(conn):
    assert q.resolve_store(conn, "powai")["code"] == "POW"


def test_ambiguous_store_name_raises(conn):
    with pytest.raises(q.NotFound, match="several stores"):
        q.resolve_store(conn, "mumbai")


def test_unknown_store_raises(conn):
    with pytest.raises(q.NotFound):
        q.resolve_store(conn, "Kurla")


def test_unknown_employee_raises_rather_than_guessing(conn):
    """A near match is not a match: the wrong person loses a shift."""
    with pytest.raises(q.NotFound):
        q.resolve_employee(conn, "Ramesh")


def test_employee_resolves_by_partial_name(conn):
    assert q.resolve_employee(conn, "Sneha")["name"] == "Sneha Iyer"


# -- context assembly -------------------------------------------------------

def test_context_window_covers_the_consecutive_day_lookback(conn, anchor):
    """Deepak's six-day run must be visible from the following day."""
    deepak = q.resolve_employee(conn, "Deepak Jain")
    ctx = q.build_employee_context(conn, deepak["id"], anchor)
    worked = sorted(s.shift_date for s in ctx.assigned)
    assert len(worked) >= 6
    assert (worked[-1] - worked[0]).days >= 5


def test_context_picks_up_unavailability(conn, target_date):
    priya = q.resolve_employee(conn, "Priya Nair")
    ctx = q.build_employee_context(conn, priya["id"], target_date)
    assert ctx.unavailable.get(target_date) == "exam"


def test_weekly_hours_matches_the_crafted_seed(conn, target_date):
    """The seed is built so these numbers are exact; drift here breaks the evals."""
    expected = {
        "Sneha Iyer": 32,
        "Imran Shaikh": 48,
        "Rahul Verma": 40,
        "Deepak Jain": 8,
    }
    for name, hours in expected.items():
        assert q.get_weekly_hours(conn, name, target_date)["rostered_hours"] == hours


# -- candidate search -------------------------------------------------------

def test_current_assignee_is_not_offered_as_their_own_cover(conn, rahul_shift_id):
    res = q.find_available_staff(conn, rahul_shift_id)
    names = [c["employee_name"] for c in res["candidates"]]
    assert "Rahul Verma" not in names


def test_candidates_are_ranked_clean_first_then_least_loaded(conn, rahul_shift_id):
    res = q.find_available_staff(conn, rahul_shift_id)
    cleanliness = [c["clean"] for c in res["candidates"]]
    assert cleanliness == sorted(cleanliness, reverse=True)
    clean = [c for c in res["candidates"] if c["clean"]]
    assert clean[0]["employee_name"] == "Sneha Iyer"
    hours = [c["projected_weekly_hours"] for c in clean]
    assert hours == sorted(hours)


def test_blocked_candidates_come_back_with_their_reasons(conn, rahul_shift_id):
    """An unfillable gap has to be explainable, not just reported as empty."""
    res = q.find_available_staff(conn, rahul_shift_id)
    by_name = {c["employee_name"]: c for c in res["candidates"]}
    assert by_name["Imran Shaikh"]["blocking_codes"] == [Code.WEEKLY_HOURS_STATUTORY.value]
    assert by_name["Deepak Jain"]["blocking_codes"] == [Code.CONSECUTIVE_DAYS.value]
    assert by_name["Priya Nair"]["blocking_codes"] == [Code.UNAVAILABLE.value]
    assert by_name["Arjun Rao"]["blocking_codes"] == [Code.REST_WINDOW.value]


def test_thane_late_kitchen_has_no_clean_candidate(conn, target_date):
    """The crafted escalation case. If this ever passes, the eval is meaningless."""
    rows = q.get_schedule(conn, "THA", target_date, target_date)
    farhan = [r for r in rows if r["employee_name"] == "Farhan Qureshi"][0]
    res = q.find_available_staff(conn, farhan["id"])
    assert res["clean_candidate_count"] == 0
    assert res["blocked_candidate_count"] > 0


def test_candidates_are_limited_to_the_same_city(conn, rahul_shift_id):
    """Thane staff are not offered for a Mumbai shift."""
    res = q.find_available_staff(conn, rahul_shift_id)
    names = {c["employee_name"] for c in res["candidates"]}
    assert "Jatin Chawla" not in names  # THA barista, wrong city


def test_find_available_staff_needs_a_full_shift_spec(conn, target_date):
    with pytest.raises(ValueError):
        q.find_available_staff(conn, store="AND", shift_date=target_date)


# -- coverage ---------------------------------------------------------------

def test_coverage_flags_a_slot_below_the_store_minimum(conn, target_date):
    cov = q.get_store_coverage(conn, "THA", target_date)
    evening = [s for s in cov["slots"] if s["slot"] == "15:00-23:00"][0]
    assert evening["understaffed"] is True
    assert evening["shortfall"] == 1


def test_coverage_counts_open_shifts_separately(conn, day):
    cov = q.get_store_coverage(conn, "POW", day(2))
    assert sum(s["open"] for s in cov["slots"]) >= 1
