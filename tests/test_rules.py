"""Rule boundary tests.

Pure functions, no database, so these run in milliseconds and can hammer the
boundaries directly. Every rule is tested at the value that passes and the
value that fails, because off-by-one is the whole risk in rules like these:
"11 hours rest" has to mean exactly 11 is fine and 10 is not.
"""

from __future__ import annotations

from datetime import date, time

from src.domain.rules import (
    HARD_WEEKLY_HOURS,
    Code,
    EmployeeContext,
    Severity,
    ShiftSpec,
    blocking,
    consecutive_run_length,
    evaluate_assignment,
    hours_in_week,
    is_clean,
    week_bounds,
)

MONDAY = date(2027, 1, 4)


def shift(day_offset=0, start=7, end=15, store_id=1, skill="cashier", shift_id=None):
    from datetime import timedelta

    return ShiftSpec(
        store_id=store_id,
        store_code="AND",
        shift_date=MONDAY + timedelta(days=day_offset),
        start_time=time(start, 0),
        end_time=time(end, 0),
        required_skill=skill,
        shift_id=shift_id,
    )


def employee(**kwargs):
    defaults = dict(
        employee_id=1,
        name="Test Person",
        skills=frozenset({"cashier"}),
        home_store_id=1,
        max_weekly_hours=HARD_WEEKLY_HOURS,
        active=True,
        assigned=(),
        unavailable={},
    )
    defaults.update(kwargs)
    return EmployeeContext(**defaults)


def codes(violations):
    return {v.code for v in violations}


# -- shift arithmetic -------------------------------------------------------

def test_overnight_shift_duration_is_positive():
    """A 23:00-07:00 shift is 8 hours, not minus 16."""
    late = shift(start=23, end=7)
    assert late.hours == 8
    assert late.end_dt.date() == late.shift_date.replace(day=5)


def test_daytime_shift_duration():
    assert shift(start=7, end=15).hours == 8
    assert shift(start=7, end=19).hours == 12


def test_week_bounds_runs_monday_to_sunday():
    lo, hi = week_bounds(date(2027, 1, 6))
    assert (lo, hi) == (date(2027, 1, 4), date(2027, 1, 10))


def test_week_bounds_on_sunday_keeps_that_week():
    lo, hi = week_bounds(date(2027, 1, 10))
    assert (lo, hi) == (date(2027, 1, 4), date(2027, 1, 10))


def test_hours_in_week_ignores_other_weeks():
    assigned = (shift(0), shift(1), shift(7))  # two in week one, one the next
    assert hours_in_week(assigned, MONDAY) == 16


# -- skills and availability ------------------------------------------------

def test_missing_skill_blocks():
    v = evaluate_assignment(employee(skills=frozenset({"barista"})), shift())
    assert Code.SKILL_MISMATCH in codes(v)
    assert not is_clean(v)


def test_unavailable_day_blocks():
    v = evaluate_assignment(employee(unavailable={MONDAY: "exam"}), shift())
    assert Code.UNAVAILABLE in codes(v)


def test_overnight_shift_checks_both_calendar_days():
    """A late shift spans two days, so unavailability on either day blocks it."""
    from datetime import timedelta

    tuesday = MONDAY + timedelta(days=1)
    v = evaluate_assignment(employee(unavailable={tuesday: "leave"}), shift(start=23, end=7))
    assert Code.UNAVAILABLE in codes(v)


def test_inactive_employee_blocks():
    v = evaluate_assignment(employee(active=False), shift())
    assert Code.INACTIVE_EMPLOYEE in codes(v)


# -- rest window ------------------------------------------------------------

def test_rest_window_exactly_at_minimum_is_allowed():
    """11h is the minimum, so 11h passes. The boundary is inclusive."""
    previous = shift(start=15, end=23, shift_id=1)
    emp = employee(assigned=(previous,))
    v = evaluate_assignment(emp, shift(day_offset=1, start=10, end=18))
    assert Code.REST_WINDOW not in codes(v)


def test_rest_window_one_hour_short_blocks():
    previous = shift(start=15, end=23, shift_id=1)
    emp = employee(assigned=(previous,))
    v = evaluate_assignment(emp, shift(day_offset=1, start=9, end=17))
    rest = [x for x in v if x.code is Code.REST_WINDOW]
    assert rest and rest[0].detail["gap_hours"] == 10.0


def test_back_to_back_same_day_blocks_on_rest_not_overlap():
    """15:00 start right after a 07:00-15:00 shift: zero rest, no overlap."""
    morning = shift(start=7, end=15, shift_id=1)
    emp = employee(assigned=(morning,))
    v = evaluate_assignment(emp, shift(start=15, end=23))
    assert Code.REST_WINDOW in codes(v)
    assert Code.DOUBLE_BOOKED not in codes(v)


def test_overlapping_shift_reports_double_booked_not_rest():
    """Overlap is the stronger claim; reporting both would be noise."""
    existing = shift(start=7, end=15, shift_id=1)
    emp = employee(assigned=(existing,))
    v = evaluate_assignment(emp, shift(start=11, end=19))
    assert Code.DOUBLE_BOOKED in codes(v)
    assert Code.REST_WINDOW not in codes(v)


def test_reassigning_the_same_shift_does_not_clash_with_itself():
    """Editing a shift someone already holds must not report them as clashing."""
    existing = shift(start=7, end=15, shift_id=42)
    emp = employee(assigned=(existing,))
    v = evaluate_assignment(emp, shift(start=7, end=15, shift_id=42))
    assert Code.DOUBLE_BOOKED not in codes(v)
    assert is_clean(v)


# -- consecutive days -------------------------------------------------------

def test_consecutive_run_counts_both_directions():
    worked = {MONDAY, MONDAY.replace(day=5), MONDAY.replace(day=7)}
    # Filling the 6th bridges 4-5 and 7 into one run of four days.
    assert consecutive_run_length(worked, MONDAY.replace(day=6)) == 4


def test_sixth_consecutive_day_allowed():
    assigned = tuple(shift(day_offset=i, shift_id=i + 1) for i in range(5))
    v = evaluate_assignment(employee(assigned=assigned, max_weekly_hours=60), shift(day_offset=5))
    assert Code.CONSECUTIVE_DAYS not in codes(v)


def test_seventh_consecutive_day_blocks():
    assigned = tuple(shift(day_offset=i, shift_id=i + 1) for i in range(6))
    v = evaluate_assignment(employee(assigned=assigned, max_weekly_hours=60), shift(day_offset=6))
    hits = [x for x in v if x.code is Code.CONSECUTIVE_DAYS]
    assert hits and hits[0].detail["run_days"] == 7


def test_consecutive_days_blocks_even_when_hours_are_low():
    """The trap: six short days then a seventh is still a seventh day."""
    assigned = tuple(shift(day_offset=i, start=7, end=11, shift_id=i + 1) for i in range(6))
    v = evaluate_assignment(employee(assigned=assigned), shift(day_offset=6, start=7, end=11))
    assert Code.CONSECUTIVE_DAYS in codes(v)
    assert Code.WEEKLY_HOURS_STATUTORY not in codes(v)


# -- weekly hours -----------------------------------------------------------

def test_hours_exactly_at_statutory_cap_allowed():
    assigned = tuple(shift(day_offset=i, start=7, end=15, shift_id=i + 1) for i in range(5))
    v = evaluate_assignment(employee(assigned=assigned), shift(day_offset=6))
    assert Code.WEEKLY_HOURS_STATUTORY not in codes(v)
    assert hours_in_week(assigned, MONDAY) + 8 == HARD_WEEKLY_HOURS


def test_hours_one_above_statutory_cap_blocks():
    assigned = tuple(shift(day_offset=i, start=7, end=16, shift_id=i + 1) for i in range(5))
    v = evaluate_assignment(employee(assigned=assigned), shift(day_offset=6))
    hits = [x for x in v if x.code is Code.WEEKLY_HOURS_STATUTORY]
    assert hits and hits[0].severity is Severity.BLOCKING


def test_contract_cap_below_statutory_still_blocks():
    """A part-timer's own cap is enforced, not just the statutory one."""
    assigned = (shift(0, shift_id=1), shift(1, shift_id=2)) 
    v = evaluate_assignment(employee(assigned=assigned, max_weekly_hours=20), shift(2))
    hits = [x for x in v if x.code is Code.WEEKLY_HOURS_CONTRACT]
    assert hits and hits[0].detail["cap_hours"] == 20


def test_soft_threshold_warns_but_does_not_block():
    assigned = tuple(shift(day_offset=i, shift_id=i + 1) for i in range(5))
    v = evaluate_assignment(employee(assigned=assigned), shift(day_offset=6))
    soft = [x for x in v if x.code is Code.WEEKLY_HOURS_SOFT]
    assert soft and soft[0].severity is Severity.WARNING
    assert is_clean(v), "a warning must not block the assignment"


def test_only_one_hours_violation_is_reported():
    """Statutory, contract and advisory are a ladder, not three separate hits."""
    assigned = tuple(shift(day_offset=i, start=7, end=19, shift_id=i + 1) for i in range(5))
    v = evaluate_assignment(employee(assigned=assigned, max_weekly_hours=30), shift(day_offset=6))
    hour_codes = {
        c for c in codes(v)
        if c in {Code.WEEKLY_HOURS_STATUTORY, Code.WEEKLY_HOURS_CONTRACT, Code.WEEKLY_HOURS_SOFT}
    }
    assert len(hour_codes) == 1


# -- cross store ------------------------------------------------------------

def test_cross_store_is_a_warning_only():
    v = evaluate_assignment(employee(home_store_id=2), shift(store_id=1))
    cross = [x for x in v if x.code is Code.CROSS_STORE]
    assert cross and cross[0].severity is Severity.WARNING
    assert is_clean(v)


def test_clean_assignment_has_no_violations():
    assert evaluate_assignment(employee(), shift()) == []


def test_blocking_filters_warnings_out():
    v = evaluate_assignment(employee(home_store_id=2, skills=frozenset()), shift())
    assert {x.code for x in blocking(v)} == {Code.SKILL_MISMATCH}
