"""Deterministic seed data.

The dataset is hand-built rather than randomly faked, for one reason: the eval
suite asserts on exact outcomes, so the hard cases have to be *constructed*.
Each crafted employee below isolates a single rule violation, which is what
lets an eval distinguish "the agent escalated" from "the agent escalated for
the right reason".

The anchor is a fixed Monday so the whole dataset, and every eval, is
reproducible on any machine on any day.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import Engine

from src.db.schema import (
    attendance,
    availability,
    calendar_events,
    employee_skills,
    employees,
    shifts,
    skills,
    stores,
    tickets,
)
from src.db.session import create_all, transaction

# A Monday. Payroll weeks run Monday-Sunday (see domain.rules.week_bounds).
ANCHOR = date(2027, 1, 4)

# The date most scenarios act on: the day after the anchor.
TARGET_DATE = ANCHOR + timedelta(days=1)

SHIFT_HOURS = 8

SLOTS: dict[str, tuple[time, time]] = {
    "morning": (time(7, 0), time(15, 0)),
    "evening": (time(15, 0), time(23, 0)),
    # Crosses midnight: end_time < start_time.
    "late": (time(23, 0), time(7, 0)),
    # 12h double shift. Needed to put someone at the 48h cap on four days
    # rather than six, so the hours cap can be tripped without also tripping
    # the consecutive-days rule.
    "long": (time(7, 0), time(19, 0)),
}

SKILLS = [
    ("cashier", "Cashier"),
    ("kitchen", "Kitchen"),
    ("shift_lead", "Shift Lead"),
    ("barista", "Barista"),
    ("delivery_coord", "Delivery Coordinator"),
]

STORES = [
    # code, name, city, opens, closes, min_staff_per_slot
    ("AND", "Andheri West", "Mumbai", time(7, 0), time(23, 0), 2),
    ("BAN", "Bandra Linking Road", "Mumbai", time(7, 0), time(23, 0), 2),
    ("POW", "Powai Hiranandani", "Mumbai", time(8, 0), time(23, 0), 2),
    ("THA", "Thane Ghodbunder", "Thane", time(0, 0), time(23, 59), 2),
    ("LPL", "Lower Parel Phoenix", "Mumbai", time(0, 0), time(23, 59), 3),
]


@dataclass
class RosterEntry:
    name: str
    store: str
    skills: tuple[str, ...]
    slot: str
    # Repeating weekly pattern: weekday indices, Monday = 0.
    pattern: frozenset[int] = frozenset()
    # Explicit day offsets from ANCHOR; overrides `pattern` when set. Used to
    # build runs of consecutive days that a weekly pattern cannot express.
    explicit_offsets: tuple[int, ...] | None = None
    max_weekly_hours: int = 48
    rate: float = 180.0
    # Day offsets from ANCHOR on which this person is unavailable, with reason.
    unavailable: tuple[tuple[int, str], ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# Andheri: the crafted store. Each of the five cashier-skilled staff below
# isolates exactly one reason an assignment can fail.
# ---------------------------------------------------------------------------
ROSTER: list[RosterEntry] = [
    # The absentee in the primary scenario.
    RosterEntry("Rahul Verma", "AND", ("cashier", "shift_lead"), "morning",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=210),
    # CLEAN candidate: free on the target day, 32h booked, no rule tripped.
    RosterEntry("Sneha Iyer", "AND", ("cashier",), "morning",
                pattern=frozenset({2, 3, 4, 5}), rate=190),
    # Violation isolated: WEEKLY_HOURS_STATUTORY. Four 12h shifts = 48h booked,
    # on Thu-Sun. Six 8h shifts would reach 48h too, but would leave Tuesday as
    # the only day off, so covering it would trip CONSECUTIVE_DAYS as well and
    # the eval could not tell the two rules apart.
    RosterEntry("Imran Shaikh", "AND", ("cashier", "kitchen"), "long",
                pattern=frozenset({3, 4, 5, 6}), rate=185),
    # Violation isolated: UNAVAILABLE. 32h booked, but on exam leave.
    RosterEntry("Priya Nair", "AND", ("cashier", "barista"), "morning",
                pattern=frozenset({0, 3, 4, 5}), rate=180,
                unavailable=((1, "exam"),)),
    # Violation isolated: REST_WINDOW. Works the anchor evening until 23:00,
    # so a 07:00 start the next day leaves an 8h gap.
    RosterEntry("Arjun Rao", "AND", ("cashier",), "evening",
                pattern=frozenset({0, 2, 3, 4}), rate=180),
    # Violation isolated: CONSECUTIVE_DAYS. Six days running up to the anchor.
    RosterEntry("Deepak Jain", "AND", ("cashier", "kitchen"), "morning",
                explicit_offsets=(-5, -4, -3, -2, -1, 0), rate=195),
    RosterEntry("Kavya Menon", "AND", ("kitchen", "shift_lead"), "evening",
                pattern=frozenset({1, 2, 3, 4, 5}), rate=205),
    RosterEntry("Rohit Bhat", "AND", ("kitchen",), "evening",
                pattern=frozenset({0, 1, 2, 5, 6}), rate=175),
    RosterEntry("Anita Desai", "AND", ("barista",), "morning",
                pattern=frozenset({0, 1, 2, 3}), rate=180),
    RosterEntry("Vikram Sethi", "AND", ("shift_lead", "kitchen"), "morning",
                pattern=frozenset({1, 3, 5, 6}), rate=215),

    # ---------------- Bandra ----------------
    RosterEntry("Nisha Kulkarni", "BAN", ("cashier", "barista"), "morning",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=185),
    RosterEntry("Aditya Ghosh", "BAN", ("cashier",), "morning",
                pattern=frozenset({1, 2, 3, 4}), rate=180),
    RosterEntry("Fatima Ansari", "BAN", ("kitchen",), "morning",
                pattern=frozenset({0, 2, 3, 5}), rate=180),
    RosterEntry("Sanjay Patil", "BAN", ("kitchen", "shift_lead"), "evening",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=210),
    RosterEntry("Lakshmi Rao", "BAN", ("cashier",), "evening",
                pattern=frozenset({2, 3, 4, 5, 6}), rate=180),
    RosterEntry("Tanvi Joshi", "BAN", ("barista",), "evening",
                pattern=frozenset({0, 1, 4, 5}), rate=180),
    RosterEntry("Zoya Khan", "BAN", ("delivery_coord",), "evening",
                pattern=frozenset({1, 2, 3, 4, 5}), rate=190),
    RosterEntry("Manish Gupta", "BAN", ("shift_lead", "cashier"), "evening",
                pattern=frozenset({0, 1, 2, 3, 4, 5}), rate=220),

    # ---------------- Powai ----------------
    RosterEntry("Divya Reddy", "POW", ("cashier", "barista"), "morning",
                pattern=frozenset({0, 1, 2, 3}), rate=185),
    RosterEntry("Harsh Mehta", "POW", ("kitchen",), "morning",
                pattern=frozenset({0, 1, 3, 4, 5}), rate=180),
    RosterEntry("Ritika Sen", "POW", ("cashier",), "evening",
                pattern=frozenset({1, 2, 4, 5}), rate=180),
    RosterEntry("Aniket More", "POW", ("kitchen", "shift_lead"), "evening",
                pattern=frozenset({0, 2, 3, 4, 6}), rate=205),
    RosterEntry("Pooja Shetty", "POW", ("barista", "cashier"), "morning",
                pattern=frozenset({2, 3, 4, 5, 6}), rate=185),
    RosterEntry("Nikhil Jadhav", "POW", ("delivery_coord",), "evening",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=190),
    RosterEntry("Shreya Bose", "POW", ("shift_lead",), "morning",
                pattern=frozenset({1, 2, 3, 5, 6}), rate=215),

    # ---------------- Thane (24h; crafted no-clean-candidate case) ----------
    # The absentee for the escalation scenario.
    RosterEntry("Farhan Qureshi", "THA", ("kitchen",), "late",
                pattern=frozenset({0, 1, 2, 3, 4, 5}), rate=200),
    # Only other kitchen-skilled person free that night, but already at 48h.
    RosterEntry("Suresh Pillai", "THA", ("kitchen",), "late",
                pattern=frozenset({0, 2, 3, 4, 5, 6}), rate=200),
    # Kitchen-skilled and under hours, but on approved leave that day.
    RosterEntry("Megha Shah", "THA", ("kitchen", "cashier"), "evening",
                pattern=frozenset({2, 3, 4, 5}), rate=185,
                unavailable=((1, "leave"),)),
    RosterEntry("Gaurav Naik", "THA", ("cashier",), "morning",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=180),
    RosterEntry("Preeti Sharma", "THA", ("cashier", "barista"), "morning",
                pattern=frozenset({1, 2, 3, 4, 5}), rate=185),
    RosterEntry("Omkar Deshmukh", "THA", ("shift_lead", "cashier"), "evening",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=215),
    RosterEntry("Sadia Mirza", "THA", ("delivery_coord",), "late",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=195),
    RosterEntry("Jatin Chawla", "THA", ("barista",), "evening",
                pattern=frozenset({2, 3, 4, 5, 6}), rate=180),

    # ---------------- Lower Parel (24h, min 3 per slot) ----------------
    RosterEntry("Ishita Banerjee", "LPL", ("cashier", "barista"), "morning",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=190),
    RosterEntry("Karan Malhotra", "LPL", ("kitchen", "shift_lead"), "morning",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=215),
    RosterEntry("Ayesha Siddiqui", "LPL", ("cashier",), "morning",
                pattern=frozenset({1, 2, 3, 4, 5}), rate=185),
    RosterEntry("Rakesh Yadav", "LPL", ("kitchen",), "evening",
                pattern=frozenset({0, 1, 2, 3, 5}), rate=180),
    RosterEntry("Neha Trivedi", "LPL", ("cashier", "shift_lead"), "evening",
                pattern=frozenset({0, 2, 3, 4, 5}), rate=210),
    RosterEntry("Siddharth Pai", "LPL", ("barista",), "evening",
                pattern=frozenset({1, 2, 3, 4, 6}), rate=180),
    RosterEntry("Bhavna Soni", "LPL", ("delivery_coord", "cashier"), "late",
                pattern=frozenset({0, 1, 2, 3, 4}), rate=195),
]

# Shifts with no one assigned: gaps the agent is asked to fill.
# (store_code, day offset from ANCHOR, slot, required skill)
OPEN_SHIFTS = [
    ("POW", 2, "evening", "cashier"),
    ("LPL", 3, "morning", "kitchen"),
    ("BAN", 1, "evening", "barista"),
]

# Day offsets covered by the seed: one past week, the current week, one ahead.
DAY_RANGE = range(-7, 14)


def _works_on(entry: RosterEntry, offset: int) -> bool:
    if entry.explicit_offsets is not None:
        return offset in entry.explicit_offsets
    return (ANCHOR + timedelta(days=offset)).weekday() in entry.pattern


def seed(engine: Engine | None = None, *, anchor: date = ANCHOR) -> dict:
    """Populate an empty database. Returns a summary dict for the caller."""
    engine = create_all(engine)

    with transaction(engine) as conn:
        skill_ids = {}
        for code, name in SKILLS:
            res = conn.execute(skills.insert().values(code=code, name=name))
            skill_ids[code] = res.inserted_primary_key[0]

        store_ids = {}
        for code, name, city, opens, closes, min_staff in STORES:
            res = conn.execute(
                stores.insert().values(
                    code=code, name=name, city=city, opens_at=opens,
                    closes_at=closes, min_staff_per_slot=min_staff,
                )
            )
            store_ids[code] = res.inserted_primary_key[0]

        emp_ids: dict[str, int] = {}
        for entry in ROSTER:
            slug = entry.name.lower().replace(" ", ".")
            res = conn.execute(
                employees.insert().values(
                    name=entry.name,
                    home_store_id=store_ids[entry.store],
                    phone=f"+9190{abs(hash(entry.name)) % 100000000:08d}",
                    email=f"{slug}@nymbleup-demo.in",
                    hourly_rate=entry.rate,
                    max_weekly_hours=entry.max_weekly_hours,
                    active=True,
                )
            )
            emp_id = res.inserted_primary_key[0]
            emp_ids[entry.name] = emp_id

            for skill_code in entry.skills:
                conn.execute(
                    employee_skills.insert().values(
                        employee_id=emp_id, skill_id=skill_ids[skill_code]
                    )
                )

            for offset, reason in entry.unavailable:
                conn.execute(
                    availability.insert().values(
                        employee_id=emp_id,
                        the_date=anchor + timedelta(days=offset),
                        available=False,
                        reason=reason,
                    )
                )

        shift_count = 0
        attendance_count = 0
        for entry in ROSTER:
            start, end = SLOTS[entry.slot]
            primary_skill = entry.skills[0]
            for offset in DAY_RANGE:
                if not _works_on(entry, offset):
                    continue
                the_date = anchor + timedelta(days=offset)
                res = conn.execute(
                    shifts.insert().values(
                        store_id=store_ids[entry.store],
                        employee_id=emp_ids[entry.name],
                        shift_date=the_date,
                        start_time=start,
                        end_time=end,
                        required_skill_id=skill_ids[primary_skill],
                        status="scheduled",
                    )
                )
                shift_count += 1

                # Past shifts get attendance records; future ones do not.
                if offset < 0:
                    conn.execute(
                        attendance.insert().values(
                            shift_id=res.inserted_primary_key[0],
                            employee_id=emp_ids[entry.name],
                            status="present",
                            clock_in=datetime.combine(the_date, start),
                            clock_out=datetime.combine(the_date, end),
                        )
                    )
                    attendance_count += 1

        for store_code, offset, slot, skill_code in OPEN_SHIFTS:
            start, end = SLOTS[slot]
            conn.execute(
                shifts.insert().values(
                    store_id=store_ids[store_code],
                    employee_id=None,
                    shift_date=anchor + timedelta(days=offset),
                    start_time=start,
                    end_time=end,
                    required_skill_id=skill_ids[skill_code],
                    status="open",
                    note="Unfilled since roster publication",
                )
            )
            shift_count += 1

        conn.execute(
            tickets.insert().values(
                subject="Biometric reader offline at Andheri West",
                body="Attendance device not syncing since Saturday. Staff "
                     "clocking in manually on paper.",
                category="facilities",
                priority="high",
                status="open",
                related_store_id=store_ids["AND"],
                created_by="store.manager.and",
                created_at=datetime.combine(anchor, time(9, 15)),
            )
        )
        conn.execute(
            calendar_events.insert().values(
                employee_id=emp_ids["Rahul Verma"],
                title="Shift: Andheri West morning",
                starts_at=datetime.combine(anchor, time(7, 0)),
                ends_at=datetime.combine(anchor, time(15, 0)),
                external_ref="seed-rahul-anchor",
            )
        )

    return {
        "anchor": anchor.isoformat(),
        "target_date": (anchor + timedelta(days=1)).isoformat(),
        "stores": len(STORES),
        "employees": len(ROSTER),
        "shifts": shift_count,
        "attendance": attendance_count,
    }


if __name__ == "__main__":
    import json

    print(json.dumps(seed(), indent=2))
