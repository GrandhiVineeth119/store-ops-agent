"""Read-side data access.

This module is the only place that turns database rows into the dataclasses in
`domain/rules.py`. Keeping the conversion in one place means a rule can never
be evaluated against a half-built context.

Everything here is read-only. Writes live in `actions/proposals.py`.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.engine import Connection

from src.db.schema import (
    availability,
    employee_skills,
    employees,
    shifts,
    skills,
    stores,
)
from src.domain.rules import (
    EmployeeContext,
    ShiftSpec,
    Violation,
    blocking,
    hours_in_week,
    is_clean,
    week_bounds,
)


class NotFound(Exception):
    """Raised when a referenced store, employee or shift does not exist.

    The agent surfaces this verbatim rather than guessing at a near match: a
    wrong store is a wrong roster change.
    """


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------

def resolve_store(conn: Connection, ref: str | int) -> dict:
    """Find a store by id, code ('AND') or name fragment ('andheri').

    Resolution is tiered, and the tiers matter: a fuzzy name search for 'AND'
    also matches 'Bandra' and 'Hiranandani', so an exact id or code match is
    tried first and returned on its own. Only when nothing matches exactly does
    the fuzzy tier run, and an ambiguous fuzzy result raises rather than
    picking one.
    """
    if isinstance(ref, int) or str(ref).isdigit():
        row = conn.execute(
            select(stores).where(stores.c.id == int(ref))
        ).mappings().first()
        if not row:
            raise NotFound(f"No store with id {ref}.")
        return dict(row)

    text = str(ref).strip()

    exact = conn.execute(
        select(stores).where(func.lower(stores.c.code) == text.lower())
    ).mappings().first()
    if exact:
        return dict(exact)

    rows = conn.execute(
        select(stores).where(
            or_(
                func.lower(stores.c.name).like(f"%{text.lower()}%"),
                func.lower(stores.c.city) == text.lower(),
            )
        )
    ).mappings().all()
    if not rows:
        raise NotFound(f"No store matches {ref!r}.")
    if len(rows) > 1:
        names = ", ".join(f"{r['code']} ({r['name']})" for r in rows)
        raise NotFound(f"{ref!r} matches several stores: {names}. Use the store code.")
    return dict(rows[0])


def resolve_employee(conn: Connection, ref: str | int) -> dict:
    """Find an employee by id or name fragment.

    An ambiguous name raises rather than picking one. Assigning the wrong
    Priya to a shift is exactly the class of error the two-phase write is
    there to prevent, and guessing here would defeat it.
    """
    query = select(employees)
    if isinstance(ref, int) or str(ref).isdigit():
        query = query.where(employees.c.id == int(ref))
    else:
        query = query.where(func.lower(employees.c.name).like(f"%{str(ref).strip().lower()}%"))
    rows = conn.execute(query).mappings().all()
    if not rows:
        raise NotFound(f"No employee matches {ref!r}.")
    if len(rows) > 1:
        names = ", ".join(f"{r['name']} (id {r['id']})" for r in rows)
        raise NotFound(f"{ref!r} matches several people: {names}.")
    return dict(rows[0])


def resolve_skill(conn: Connection, ref: str | int) -> dict:
    query = select(skills)
    if isinstance(ref, int) or str(ref).isdigit():
        query = query.where(skills.c.id == int(ref))
    else:
        text = str(ref).strip().lower()
        query = query.where(
            or_(func.lower(skills.c.code) == text, func.lower(skills.c.name) == text)
        )
    row = conn.execute(query).mappings().first()
    if not row:
        raise NotFound(f"No skill matches {ref!r}.")
    return dict(row)


def employee_skills_for(conn: Connection, employee_id: int) -> frozenset[str]:
    rows = conn.execute(
        select(skills.c.code)
        .join(employee_skills, employee_skills.c.skill_id == skills.c.id)
        .where(employee_skills.c.employee_id == employee_id)
    ).scalars().all()
    return frozenset(rows)


# ---------------------------------------------------------------------------
# Shifts
# ---------------------------------------------------------------------------

_SHIFT_COLUMNS = (
    shifts.c.id,
    shifts.c.store_id,
    shifts.c.employee_id,
    shifts.c.shift_date,
    shifts.c.start_time,
    shifts.c.end_time,
    shifts.c.status,
    shifts.c.note,
    stores.c.code.label("store_code"),
    stores.c.name.label("store_name"),
    skills.c.code.label("required_skill"),
    employees.c.name.label("employee_name"),
)

_SHIFT_JOIN = (
    shifts.join(stores, shifts.c.store_id == stores.c.id)
    .join(skills, shifts.c.required_skill_id == skills.c.id)
    .outerjoin(employees, shifts.c.employee_id == employees.c.id)
)


def _spec(row: Any) -> ShiftSpec:
    return ShiftSpec(
        store_id=row["store_id"],
        store_code=row["store_code"],
        shift_date=row["shift_date"],
        start_time=row["start_time"],
        end_time=row["end_time"],
        required_skill=row["required_skill"],
        shift_id=row["id"],
    )


def get_shift(conn: Connection, shift_id: int) -> dict:
    row = conn.execute(
        select(*_SHIFT_COLUMNS).select_from(_SHIFT_JOIN).where(shifts.c.id == shift_id)
    ).mappings().first()
    if not row:
        raise NotFound(f"No shift with id {shift_id}.")
    out = dict(row)
    out["hours"] = _spec(row).hours
    return out


def get_schedule(
    conn: Connection,
    store: str | int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    *,
    include_cancelled: bool = False,
) -> list[dict]:
    """Rostered and open shifts for a store over a date range."""
    conditions = []
    if store is not None:
        conditions.append(shifts.c.store_id == resolve_store(conn, store)["id"])
    if date_from is not None:
        conditions.append(shifts.c.shift_date >= date_from)
    if date_to is not None:
        conditions.append(shifts.c.shift_date <= date_to)
    if not include_cancelled:
        conditions.append(shifts.c.status != "cancelled")

    query = select(*_SHIFT_COLUMNS).select_from(_SHIFT_JOIN)
    if conditions:
        query = query.where(and_(*conditions))
    query = query.order_by(shifts.c.shift_date, shifts.c.start_time, shifts.c.id)

    return [dict(r) | {"hours": _spec(r).hours} for r in conn.execute(query).mappings()]


def get_open_shifts(
    conn: Connection,
    store: str | int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[dict]:
    rows = get_schedule(conn, store, date_from, date_to)
    return [r for r in rows if r["employee_id"] is None or r["status"] == "open"]


# ---------------------------------------------------------------------------
# Context assembly
# ---------------------------------------------------------------------------

def build_employee_context(
    conn: Connection, employee_id: int, around: date, *, window_days: int = 10
) -> EmployeeContext:
    """Assemble the rule context for one person.

    `window_days` bounds how much roster history is loaded. It must stay wide
    enough for the widest rule: the consecutive-days check can look back
    MAX_CONSECUTIVE_DAYS, and the payroll week can start up to 6 days earlier,
    so 10 days either side is comfortably sufficient.
    """
    emp = conn.execute(
        select(employees).where(employees.c.id == employee_id)
    ).mappings().first()
    if not emp:
        raise NotFound(f"No employee with id {employee_id}.")

    lo = around - timedelta(days=window_days)
    hi = around + timedelta(days=window_days)

    rows = conn.execute(
        select(*_SHIFT_COLUMNS)
        .select_from(_SHIFT_JOIN)
        .where(
            and_(
                shifts.c.employee_id == employee_id,
                shifts.c.shift_date >= lo,
                shifts.c.shift_date <= hi,
                shifts.c.status == "scheduled",
            )
        )
    ).mappings().all()

    unavailable_rows = conn.execute(
        select(availability.c.the_date, availability.c.reason).where(
            and_(
                availability.c.employee_id == employee_id,
                availability.c.available.is_(False),
                availability.c.the_date >= lo,
                availability.c.the_date <= hi,
            )
        )
    ).all()

    return EmployeeContext(
        employee_id=emp["id"],
        name=emp["name"],
        skills=employee_skills_for(conn, employee_id),
        home_store_id=emp["home_store_id"],
        max_weekly_hours=emp["max_weekly_hours"],
        active=bool(emp["active"]),
        assigned=tuple(_spec(r) for r in rows),
        unavailable={d: (reason or "unspecified") for d, reason in unavailable_rows},
    )


def get_weekly_hours(conn: Connection, employee: str | int, day: date) -> dict:
    emp = resolve_employee(conn, employee)
    ctx = build_employee_context(conn, emp["id"], day)
    lo, hi = week_bounds(day)
    return {
        "employee_id": emp["id"],
        "employee_name": emp["name"],
        "week_start": lo.isoformat(),
        "week_end": hi.isoformat(),
        "rostered_hours": round(hours_in_week(ctx.assigned, day), 2),
        "contract_cap_hours": ctx.max_weekly_hours,
    }


# ---------------------------------------------------------------------------
# Candidate search: the read the agent leans on most
# ---------------------------------------------------------------------------

def evaluate_candidate(
    conn: Connection, employee_id: int, shift: ShiftSpec
) -> tuple[EmployeeContext, list[Violation]]:
    from src.domain.rules import evaluate_assignment

    ctx = build_employee_context(conn, employee_id, shift.shift_date)
    return ctx, evaluate_assignment(ctx, shift)


def find_available_staff(
    conn: Connection,
    shift_id: int | None = None,
    *,
    store: str | int | None = None,
    shift_date: date | None = None,
    start_time=None,
    end_time=None,
    required_skill: str | None = None,
    include_blocked: bool = True,
    exclude_employee_ids: tuple[int, ...] = (),
) -> dict:
    """Rank everyone who could cover a shift, with the reasons they could not.

    Returning blocked candidates alongside clean ones is intentional. An agent
    that only sees clean candidates cannot explain *why* a gap is unfillable,
    and explaining that is the difference between a useful escalation and
    "I couldn't do it".

    Candidates are drawn from stores in the same city, so a cross-store cover
    is possible; it comes back as a CROSS_STORE warning, not a block.

    The shift's current assignee is excluded automatically. Finding cover for a
    shift never means offering the person already on it, and without this they
    rank top of the list: their own shift is filtered out of their context, so
    they look like the least-loaded candidate available.
    """
    excluded = set(exclude_employee_ids)

    if shift_id is not None:
        row = get_shift(conn, shift_id)
        if row["employee_id"] is not None:
            excluded.add(row["employee_id"])
        spec = ShiftSpec(
            store_id=row["store_id"],
            store_code=row["store_code"],
            shift_date=row["shift_date"],
            start_time=row["start_time"],
            end_time=row["end_time"],
            required_skill=row["required_skill"],
            shift_id=row["id"],
        )
    else:
        if not all([store is not None, shift_date, start_time, end_time, required_skill]):
            raise ValueError(
                "Provide shift_id, or all of store, shift_date, start_time, "
                "end_time and required_skill."
            )
        st = resolve_store(conn, store)
        spec = ShiftSpec(
            store_id=st["id"],
            store_code=st["code"],
            shift_date=shift_date,
            start_time=start_time,
            end_time=end_time,
            required_skill=resolve_skill(conn, required_skill)["code"],
            shift_id=None,
        )

    city = conn.execute(
        select(stores.c.city).where(stores.c.id == spec.store_id)
    ).scalar_one()

    candidate_ids = conn.execute(
        select(employees.c.id)
        .join(employee_skills, employee_skills.c.employee_id == employees.c.id)
        .join(skills, skills.c.id == employee_skills.c.skill_id)
        .join(stores, stores.c.id == employees.c.home_store_id)
        .where(
            and_(
                skills.c.code == spec.required_skill,
                employees.c.active.is_(True),
                stores.c.city == city,
            )
        )
    ).scalars().all()

    candidates = []
    for emp_id in candidate_ids:
        if emp_id in excluded:
            continue
        ctx, violations = evaluate_candidate(conn, emp_id, spec)
        projected = hours_in_week(
            tuple(s for s in ctx.assigned if s.shift_id != spec.shift_id),
            spec.shift_date,
        ) + spec.hours
        record = {
            "employee_id": ctx.employee_id,
            "employee_name": ctx.name,
            "home_store_id": ctx.home_store_id,
            "skills": sorted(ctx.skills),
            "clean": is_clean(violations),
            "projected_weekly_hours": round(projected, 2),
            "violations": [v.as_dict() for v in violations],
            "blocking_codes": [v.code.value for v in blocking(violations)],
        }
        if record["clean"] or include_blocked:
            candidates.append(record)

    # Clean first, then least-loaded, then name: a stable order so the agent's
    # choice is reproducible and the evals can assert on it.
    candidates.sort(
        key=lambda c: (not c["clean"], c["projected_weekly_hours"], c["employee_name"])
    )

    clean = [c for c in candidates if c["clean"]]
    return {
        "shift": {
            "shift_id": spec.shift_id,
            "store_id": spec.store_id,
            "store_code": spec.store_code,
            "shift_date": spec.shift_date.isoformat(),
            "start_time": spec.start_time.isoformat(timespec="minutes"),
            "end_time": spec.end_time.isoformat(timespec="minutes"),
            "required_skill": spec.required_skill,
            "hours": spec.hours,
        },
        "excluded_employee_ids": sorted(excluded),
        "clean_candidate_count": len(clean),
        "blocked_candidate_count": len(candidates) - len(clean),
        "candidates": candidates,
    }


def get_store_coverage(conn: Connection, store: str | int, day: date) -> dict:
    """Staffing per slot against the store minimum, for understaffing checks."""
    st = resolve_store(conn, store)
    rows = get_schedule(conn, st["id"], day, day)

    slots: dict[str, dict] = {}
    for row in rows:
        if row["status"] == "cancelled":
            continue
        key = (
            f"{row['start_time'].isoformat(timespec='minutes')}-"
            f"{row['end_time'].isoformat(timespec='minutes')}"
        )
        slot = slots.setdefault(key, {"slot": key, "filled": 0, "open": 0, "staff": []})
        if row["employee_id"] is None:
            slot["open"] += 1
        else:
            slot["filled"] += 1
            slot["staff"].append(
                {"employee_id": row["employee_id"], "name": row["employee_name"],
                 "skill": row["required_skill"]}
            )

    minimum = st["min_staff_per_slot"]
    for slot in slots.values():
        slot["minimum"] = minimum
        slot["understaffed"] = slot["filled"] < minimum
        slot["shortfall"] = max(0, minimum - slot["filled"])

    return {
        "store_id": st["id"],
        "store_code": st["code"],
        "store_name": st["name"],
        "date": day.isoformat(),
        "min_staff_per_slot": minimum,
        "slots": sorted(slots.values(), key=lambda s: s["slot"]),
    }
