"""Rostering rules.

Deliberately pure: every function here takes plain dataclasses and returns
violations, with no database access. Two consequences that matter.

1. The rules are unit-testable without a database, so `tests/test_rules.py`
   runs in milliseconds and covers the boundary cases directly.
2. The agent can never reach a rule by a path that skips it. Data access lives
   in `domain/queries.py`, and it builds the context these functions consume.

A violation is either BLOCKING or WARNING. Blocking violations are what turn an
agent run into an escalation instead of an action; warnings are surfaced to the
human approver but do not stop a commit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from enum import StrEnum

# Statutory weekly ceiling. Nothing may be committed above this.
HARD_WEEKLY_HOURS = 48
# Advisory threshold: above this a human is told, but the commit is allowed.
SOFT_WEEKLY_HOURS = 44
# Minimum rest between the end of one shift and the start of the next.
MIN_REST_HOURS = 11
# Maximum days worked in an unbroken run.
MAX_CONSECUTIVE_DAYS = 6


class Severity(StrEnum):
    BLOCKING = "blocking"
    WARNING = "warning"


class Code(StrEnum):
    SKILL_MISMATCH = "SKILL_MISMATCH"
    UNAVAILABLE = "UNAVAILABLE"
    DOUBLE_BOOKED = "DOUBLE_BOOKED"
    REST_WINDOW = "REST_WINDOW"
    CONSECUTIVE_DAYS = "CONSECUTIVE_DAYS"
    WEEKLY_HOURS_STATUTORY = "WEEKLY_HOURS_STATUTORY"
    WEEKLY_HOURS_CONTRACT = "WEEKLY_HOURS_CONTRACT"
    WEEKLY_HOURS_SOFT = "WEEKLY_HOURS_SOFT"
    CROSS_STORE = "CROSS_STORE"
    INACTIVE_EMPLOYEE = "INACTIVE_EMPLOYEE"


@dataclass(frozen=True)
class Violation:
    code: Code
    severity: Severity
    message: str
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "code": self.code.value,
            "severity": self.severity.value,
            "message": self.message,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ShiftSpec:
    """A shift being considered, assigned or moved."""

    store_id: int
    store_code: str
    shift_date: date
    start_time: time
    end_time: time
    required_skill: str
    shift_id: int | None = None

    @property
    def start_dt(self) -> datetime:
        return datetime.combine(self.shift_date, self.start_time)

    @property
    def end_dt(self) -> datetime:
        """End instant, rolled to the next day when the shift crosses midnight.

        A 23:00-07:00 late shift has end_time < start_time; without this the
        duration would come out negative and the rest-window check would pass
        shifts that in fact overlap.
        """
        end = datetime.combine(self.shift_date, self.end_time)
        if self.end_time <= self.start_time:
            end += timedelta(days=1)
        return end

    @property
    def hours(self) -> float:
        return (self.end_dt - self.start_dt).total_seconds() / 3600.0


@dataclass(frozen=True)
class EmployeeContext:
    """Everything the rules need to know about one person."""

    employee_id: int
    name: str
    skills: frozenset[str]
    home_store_id: int
    max_weekly_hours: int
    active: bool
    # Shifts already on this person's roster, excluding the one under review.
    assigned: tuple[ShiftSpec, ...] = ()
    # Dates this person has been marked unavailable, with the stated reason.
    unavailable: dict[date, str] = field(default_factory=dict)


def week_bounds(day: date) -> tuple[date, date]:
    """Payroll week containing `day`, Monday to Sunday inclusive."""
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def hours_in_week(assigned: tuple[ShiftSpec, ...], day: date) -> float:
    """Hours already rostered in the payroll week containing `day`.

    A shift is attributed to the week of its start date, which is how payroll
    treats a late shift that ends after midnight on Monday.
    """
    lo, hi = week_bounds(day)
    return sum(s.hours for s in assigned if lo <= s.shift_date <= hi)


def consecutive_run_length(worked: set[date], day: date) -> int:
    """Length of the unbroken run of worked days that would include `day`."""
    if day not in worked:
        worked = worked | {day}
    length = 1
    probe = day - timedelta(days=1)
    while probe in worked:
        length += 1
        probe -= timedelta(days=1)
    probe = day + timedelta(days=1)
    while probe in worked:
        length += 1
        probe += timedelta(days=1)
    return length


def _overlaps(a: ShiftSpec, b: ShiftSpec) -> bool:
    return a.start_dt < b.end_dt and b.start_dt < a.end_dt


def _rest_gap_hours(a: ShiftSpec, b: ShiftSpec) -> float:
    """Hours of rest between two non-overlapping shifts."""
    earlier, later = (a, b) if a.start_dt <= b.start_dt else (b, a)
    return (later.start_dt - earlier.end_dt).total_seconds() / 3600.0


def evaluate_assignment(emp: EmployeeContext, shift: ShiftSpec) -> list[Violation]:
    """Every reason assigning `shift` to `emp` would be wrong.

    Returns an empty list for a clean assignment. The caller decides what to do
    with the result: `actions.proposals` refuses to commit while any BLOCKING
    violation stands.
    """
    violations: list[Violation] = []

    if not emp.active:
        violations.append(
            Violation(
                Code.INACTIVE_EMPLOYEE,
                Severity.BLOCKING,
                f"{emp.name} is not an active employee.",
            )
        )

    if shift.required_skill not in emp.skills:
        violations.append(
            Violation(
                Code.SKILL_MISMATCH,
                Severity.BLOCKING,
                f"{emp.name} is not certified for {shift.required_skill}.",
                {"required": shift.required_skill, "held": sorted(emp.skills)},
            )
        )

    # A late shift spans two calendar days, so check availability for both.
    for day in {shift.start_dt.date(), shift.end_dt.date()}:
        if day in emp.unavailable:
            reason = emp.unavailable[day]
            violations.append(
                Violation(
                    Code.UNAVAILABLE,
                    Severity.BLOCKING,
                    f"{emp.name} is unavailable on {day.isoformat()} ({reason}).",
                    {"date": day.isoformat(), "reason": reason},
                )
            )

    others = tuple(s for s in emp.assigned if s.shift_id != shift.shift_id)

    clashes = [s for s in others if _overlaps(s, shift)]
    if clashes:
        violations.append(
            Violation(
                Code.DOUBLE_BOOKED,
                Severity.BLOCKING,
                f"{emp.name} is already rostered at {clashes[0].store_code} "
                f"over that time.",
                {
                    "conflicting_shift_ids": [s.shift_id for s in clashes],
                    "conflicting_dates": [s.shift_date.isoformat() for s in clashes],
                },
            )
        )
    else:
        # Rest window only means anything between non-overlapping shifts.
        tight = [
            s
            for s in others
            if abs((s.start_dt - shift.start_dt).total_seconds()) <= 48 * 3600
            and _rest_gap_hours(s, shift) < MIN_REST_HOURS
        ]
        if tight:
            worst = min(tight, key=lambda s: _rest_gap_hours(s, shift))
            gap = _rest_gap_hours(worst, shift)
            violations.append(
                Violation(
                    Code.REST_WINDOW,
                    Severity.BLOCKING,
                    f"{emp.name} would get {gap:.0f}h rest, below the "
                    f"{MIN_REST_HOURS}h minimum.",
                    {
                        "gap_hours": round(gap, 2),
                        "minimum_hours": MIN_REST_HOURS,
                        "adjacent_shift_id": worst.shift_id,
                        "adjacent_shift_date": worst.shift_date.isoformat(),
                    },
                )
            )

    worked = {s.shift_date for s in others}
    run = consecutive_run_length(worked, shift.shift_date)
    if run > MAX_CONSECUTIVE_DAYS:
        violations.append(
            Violation(
                Code.CONSECUTIVE_DAYS,
                Severity.BLOCKING,
                f"{emp.name} would work {run} days running, above the "
                f"{MAX_CONSECUTIVE_DAYS}-day maximum.",
                {"run_days": run, "maximum_days": MAX_CONSECUTIVE_DAYS},
            )
        )

    current = hours_in_week(others, shift.shift_date)
    projected = current + shift.hours
    lo, hi = week_bounds(shift.shift_date)
    hours_detail = {
        "current_hours": round(current, 2),
        "projected_hours": round(projected, 2),
        "week": f"{lo.isoformat()}..{hi.isoformat()}",
    }

    if projected > HARD_WEEKLY_HOURS:
        violations.append(
            Violation(
                Code.WEEKLY_HOURS_STATUTORY,
                Severity.BLOCKING,
                f"{emp.name} would reach {projected:.0f}h this week, above the "
                f"{HARD_WEEKLY_HOURS}h statutory cap.",
                hours_detail | {"cap_hours": HARD_WEEKLY_HOURS},
            )
        )
    elif projected > emp.max_weekly_hours:
        violations.append(
            Violation(
                Code.WEEKLY_HOURS_CONTRACT,
                Severity.BLOCKING,
                f"{emp.name} would reach {projected:.0f}h this week, above "
                f"their {emp.max_weekly_hours}h contract cap.",
                hours_detail | {"cap_hours": emp.max_weekly_hours},
            )
        )
    elif projected > SOFT_WEEKLY_HOURS:
        violations.append(
            Violation(
                Code.WEEKLY_HOURS_SOFT,
                Severity.WARNING,
                f"{emp.name} would reach {projected:.0f}h this week, above the "
                f"{SOFT_WEEKLY_HOURS}h advisory threshold.",
                hours_detail | {"threshold_hours": SOFT_WEEKLY_HOURS},
            )
        )

    if shift.store_id != emp.home_store_id:
        violations.append(
            Violation(
                Code.CROSS_STORE,
                Severity.WARNING,
                f"{emp.name} is based at another store; a travel allowance "
                f"applies for {shift.store_code}.",
                {"home_store_id": emp.home_store_id, "shift_store_id": shift.store_id},
            )
        )

    return violations


def blocking(violations: list[Violation]) -> list[Violation]:
    return [v for v in violations if v.severity is Severity.BLOCKING]


def is_clean(violations: list[Violation]) -> bool:
    """True when nothing blocks the assignment. Warnings are allowed."""
    return not blocking(violations)
