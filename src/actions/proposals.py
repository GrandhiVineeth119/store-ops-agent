"""Two-phase writes: propose, then commit.

Nothing in this system writes to the roster directly. Every change is proposed
first, which produces an `action_id`, a rendered diff and the list of rules the
change would break. A human approves that diff, and only then does
`commit_action` apply it.

Three properties fall out of the split, and they are the reason it exists.

Re-validation at commit time. The roster can move between propose and commit.
`commit_action` re-plans the action and refuses if the diff no longer matches
the one that was approved, so an approval can never apply to a changed world.

Idempotency. A commit carries a caller-supplied key, unique in the database.
A replayed commit returns the original result instead of writing twice, which
matters because an agent that times out mid-tool-call will retry.

Reversibility. Each commit records the rows it overwrote in `undo_snapshot`,
so `revert_action` can put them back without reconstructing history from the
audit log.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.engine import Connection

from src.actions.kinds import (
    ABSENCE_REASONS,
    ALL_KINDS,
    ASSIGN_SHIFT,
    CANCEL_SHIFT,
    CREATE_CALENDAR_EVENT,
    CREATE_TICKET,
    MARK_ABSENCE,
    TICKET_CATEGORIES,
    TICKET_PRIORITIES,
    PayloadError,
    one_of,
    parse_date,
    parse_datetime,
    parse_time,
    require,
)
from src.db.schema import (
    action_proposals,
    attendance,
    audit_log,
    availability,
    calendar_events,
    shifts,
    tickets,
)
from src.domain import queries as q
from src.domain.rules import ShiftSpec, Violation, blocking, hours_in_week

PROPOSAL_TTL_MINUTES = 15


class ActionError(Exception):
    """A proposal or commit that cannot proceed. Carries a machine-readable code."""

    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def as_dict(self) -> dict:
        return {"error": self.code, "message": self.message, "detail": self.detail}


def _now() -> datetime:
    """Single clock, so tests can freeze time by patching one symbol."""
    return datetime.now()


@dataclass
class Plan:
    """What an action would do, before it does it."""

    normalized: dict
    diff_text: str
    violations: list[Violation] = field(default_factory=list)
    # Non-blocking notes that belong on the approval card (e.g. understaffing).
    notes: list[str] = field(default_factory=list)

    @property
    def committable(self) -> bool:
        return not blocking(self.violations)


# ---------------------------------------------------------------------------
# Handlers. Each one plans, applies and reverts a single kind of change.
# ---------------------------------------------------------------------------

def _plan_assign_shift(conn: Connection, payload: dict) -> Plan:
    require(payload, "employee")
    emp = q.resolve_employee(conn, payload["employee"])

    if payload.get("shift_id"):
        row = q.get_shift(conn, int(payload["shift_id"]))
        if row["status"] == "cancelled":
            raise ActionError(
                "SHIFT_CANCELLED",
                f"Shift {row['id']} is cancelled; re-open it before assigning.",
                {"shift_id": row["id"]},
            )
        spec = ShiftSpec(
            store_id=row["store_id"],
            store_code=row["store_code"],
            shift_date=row["shift_date"],
            start_time=row["start_time"],
            end_time=row["end_time"],
            required_skill=row["required_skill"],
            shift_id=row["id"],
        )
        previous = {"employee_id": row["employee_id"], "status": row["status"]}
        previous_name = row["employee_name"]
        creating = False
    else:
        require(payload, "store", "shift_date", "start_time", "end_time", "required_skill")
        store = q.resolve_store(conn, payload["store"])
        spec = ShiftSpec(
            store_id=store["id"],
            store_code=store["code"],
            shift_date=parse_date(payload["shift_date"], "shift_date"),
            start_time=parse_time(payload["start_time"], "start_time"),
            end_time=parse_time(payload["end_time"], "end_time"),
            required_skill=q.resolve_skill(conn, payload["required_skill"])["code"],
            shift_id=None,
        )
        previous = {}
        previous_name = None
        creating = True

    ctx, violations = q.evaluate_candidate(conn, emp["id"], spec)
    current_hours = hours_in_week(
        tuple(s for s in ctx.assigned if s.shift_id != spec.shift_id), spec.shift_date
    )

    normalized = {
        "shift_id": spec.shift_id,
        "creating_shift": creating,
        "store_id": spec.store_id,
        "store_code": spec.store_code,
        "shift_date": spec.shift_date.isoformat(),
        "start_time": spec.start_time.isoformat(timespec="minutes"),
        "end_time": spec.end_time.isoformat(timespec="minutes"),
        "required_skill": spec.required_skill,
        "employee_id": emp["id"],
        "employee_name": emp["name"],
        "previous": previous,
    }

    verb = "Create and assign" if creating else "Assign"
    lines = [
        f"{verb} shift at {spec.store_code} on {spec.shift_date.isoformat()} "
        f"{normalized['start_time']}-{normalized['end_time']} ({spec.required_skill})",
    ]
    if not creating:
        was = previous_name or "unassigned"
        lines.append(f"  shifts.id={spec.shift_id}: {was} -> {emp['name']}")
        lines.append(f"  status: {previous['status']} -> scheduled")
    else:
        lines.append(f"  new shift -> {emp['name']}")
    lines.append(
        f"  {emp['name']} weekly hours: {current_hours:.0f}h -> "
        f"{current_hours + spec.hours:.0f}h"
    )

    notes = []
    if not creating and previous.get("employee_id") not in (None, emp["id"]):
        notes.append(
            f"This replaces {previous_name}, who stays on the roster elsewhere "
            f"unless a separate absence is recorded."
        )

    return Plan(normalized, "\n".join(lines), violations, notes)


def _apply_assign_shift(conn: Connection, norm: dict) -> tuple[dict, str]:
    if norm["creating_shift"]:
        skill = q.resolve_skill(conn, norm["required_skill"])
        res = conn.execute(
            shifts.insert().values(
                store_id=norm["store_id"],
                employee_id=norm["employee_id"],
                shift_date=parse_date(norm["shift_date"]),
                start_time=parse_time(norm["start_time"]),
                end_time=parse_time(norm["end_time"]),
                required_skill_id=skill["id"],
                status="scheduled",
                note="Created by store ops agent",
            )
        )
        shift_id = res.inserted_primary_key[0]
        snapshot = {"created_shift_id": shift_id}
        return snapshot, f"Created shift {shift_id} for {norm['employee_name']}."

    conn.execute(
        update(shifts)
        .where(shifts.c.id == norm["shift_id"])
        .values(employee_id=norm["employee_id"], status="scheduled")
    )
    snapshot = {"shift_id": norm["shift_id"], "previous": norm["previous"]}
    return snapshot, (
        f"Assigned shift {norm['shift_id']} to {norm['employee_name']}."
    )


def _revert_assign_shift(conn: Connection, snapshot: dict) -> str:
    if "created_shift_id" in snapshot:
        conn.execute(
            update(shifts)
            .where(shifts.c.id == snapshot["created_shift_id"])
            .values(status="cancelled", employee_id=None)
        )
        return f"Cancelled created shift {snapshot['created_shift_id']}."
    prev = snapshot["previous"]
    conn.execute(
        update(shifts)
        .where(shifts.c.id == snapshot["shift_id"])
        .values(employee_id=prev.get("employee_id"), status=prev.get("status", "open"))
    )
    return f"Restored shift {snapshot['shift_id']} to its previous assignee."


def _plan_cancel_shift(conn: Connection, payload: dict) -> Plan:
    require(payload, "shift_id", "reason")
    row = q.get_shift(conn, int(payload["shift_id"]))
    if row["status"] == "cancelled":
        raise ActionError(
            "ALREADY_CANCELLED",
            f"Shift {row['id']} is already cancelled.",
            {"shift_id": row["id"]},
        )

    normalized = {
        "shift_id": row["id"],
        "reason": str(payload["reason"]).strip(),
        "previous": {"employee_id": row["employee_id"], "status": row["status"]},
        "store_code": row["store_code"],
        "shift_date": row["shift_date"].isoformat(),
    }

    coverage = q.get_store_coverage(conn, row["store_id"], row["shift_date"])
    slot_key = (
        f"{row['start_time'].isoformat(timespec='minutes')}-"
        f"{row['end_time'].isoformat(timespec='minutes')}"
    )
    notes = []
    for slot in coverage["slots"]:
        if slot["slot"] == slot_key and slot["filled"] - 1 < slot["minimum"]:
            notes.append(
                f"{row['store_code']} {slot_key} drops to {slot['filled'] - 1} "
                f"staff, below the minimum of {slot['minimum']}."
            )

    lines = [
        f"Cancel shift {row['id']} at {row['store_code']} on "
        f"{row['shift_date'].isoformat()}",
        f"  assignee: {row['employee_name'] or 'unassigned'}",
        f"  status: {row['status']} -> cancelled",
        f"  reason: {normalized['reason']}",
    ]
    return Plan(normalized, "\n".join(lines), [], notes)


def _apply_cancel_shift(conn: Connection, norm: dict) -> tuple[dict, str]:
    conn.execute(
        update(shifts)
        .where(shifts.c.id == norm["shift_id"])
        .values(status="cancelled", note=f"Cancelled: {norm['reason']}")
    )
    return {"shift_id": norm["shift_id"], "previous": norm["previous"]}, (
        f"Cancelled shift {norm['shift_id']}."
    )


def _revert_cancel_shift(conn: Connection, snapshot: dict) -> str:
    prev = snapshot["previous"]
    conn.execute(
        update(shifts)
        .where(shifts.c.id == snapshot["shift_id"])
        .values(
            status=prev.get("status", "scheduled"),
            employee_id=prev.get("employee_id"),
            note=None,
        )
    )
    return f"Reinstated shift {snapshot['shift_id']}."


def _plan_mark_absence(conn: Connection, payload: dict) -> Plan:
    require(payload, "employee", "absence_date", "reason")
    emp = q.resolve_employee(conn, payload["employee"])
    day = parse_date(payload["absence_date"], "absence_date")
    reason = one_of(payload["reason"], ABSENCE_REASONS, "reason")

    affected = conn.execute(
        select(shifts.c.id, shifts.c.store_id, shifts.c.status, shifts.c.start_time,
               shifts.c.end_time)
        .where(
            (shifts.c.employee_id == emp["id"])
            & (shifts.c.shift_date == day)
            & (shifts.c.status == "scheduled")
        )
    ).mappings().all()

    existing = conn.execute(
        select(availability.c.id).where(
            (availability.c.employee_id == emp["id"]) & (availability.c.the_date == day)
        )
    ).scalar()

    normalized = {
        "employee_id": emp["id"],
        "employee_name": emp["name"],
        "absence_date": day.isoformat(),
        "reason": reason,
        "shift_ids": [r["id"] for r in affected],
        "availability_row_exists": existing is not None,
    }

    lines = [
        f"Record {emp['name']} as absent on {day.isoformat()} ({reason})",
        f"  availability: {'update' if existing else 'insert'} -> unavailable",
    ]
    if affected:
        lines.append(
            f"  shifts {', '.join(str(r['id']) for r in affected)}: "
            f"scheduled -> open (assignee cleared)"
        )
        lines.append(f"  attendance: mark absent for {len(affected)} shift(s)")
    else:
        lines.append("  no scheduled shifts that day; nothing to re-open")

    notes = []
    for r in affected:
        coverage = q.get_store_coverage(conn, r["store_id"], day)
        slot_key = (
            f"{r['start_time'].isoformat(timespec='minutes')}-"
            f"{r['end_time'].isoformat(timespec='minutes')}"
        )
        for slot in coverage["slots"]:
            if slot["slot"] == slot_key and slot["filled"] - 1 < slot["minimum"]:
                notes.append(
                    f"Leaves {slot_key} below the store minimum until the gap "
                    f"is filled ({slot['filled'] - 1} of {slot['minimum']})."
                )

    return Plan(normalized, "\n".join(lines), [], notes)


def _apply_mark_absence(conn: Connection, norm: dict) -> tuple[dict, str]:
    day = parse_date(norm["absence_date"])
    emp_id = norm["employee_id"]

    if norm["availability_row_exists"]:
        prior = conn.execute(
            select(availability.c.available, availability.c.reason).where(
                (availability.c.employee_id == emp_id) & (availability.c.the_date == day)
            )
        ).mappings().first()
        conn.execute(
            update(availability)
            .where(
                (availability.c.employee_id == emp_id) & (availability.c.the_date == day)
            )
            .values(available=False, reason=norm["reason"])
        )
        availability_undo = {"mode": "update", "prior": dict(prior) if prior else None}
    else:
        conn.execute(
            availability.insert().values(
                employee_id=emp_id, the_date=day, available=False, reason=norm["reason"]
            )
        )
        availability_undo = {"mode": "insert"}

    attendance_ids = []
    for shift_id in norm["shift_ids"]:
        conn.execute(
            update(shifts)
            .where(shifts.c.id == shift_id)
            .values(employee_id=None, status="open",
                    note=f"Opened by absence ({norm['reason']})")
        )
        res = conn.execute(
            attendance.insert().values(
                shift_id=shift_id, employee_id=emp_id, status="absent"
            )
        )
        attendance_ids.append(res.inserted_primary_key[0])

    snapshot = {
        "employee_id": emp_id,
        "absence_date": norm["absence_date"],
        "availability": availability_undo,
        "shift_ids": norm["shift_ids"],
        "attendance_ids": attendance_ids,
    }
    detail = (
        f"Marked {norm['employee_name']} absent on {norm['absence_date']}; "
        f"opened {len(norm['shift_ids'])} shift(s)."
    )
    return snapshot, detail


def _revert_mark_absence(conn: Connection, snapshot: dict) -> str:
    from sqlalchemy import delete

    day = parse_date(snapshot["absence_date"])
    emp_id = snapshot["employee_id"]

    if snapshot["attendance_ids"]:
        conn.execute(delete(attendance).where(attendance.c.id.in_(snapshot["attendance_ids"])))
    for shift_id in snapshot["shift_ids"]:
        conn.execute(
            update(shifts)
            .where(shifts.c.id == shift_id)
            .values(employee_id=emp_id, status="scheduled", note=None)
        )

    av = snapshot["availability"]
    if av["mode"] == "insert":
        conn.execute(
            delete(availability).where(
                (availability.c.employee_id == emp_id) & (availability.c.the_date == day)
            )
        )
    elif av.get("prior"):
        conn.execute(
            update(availability)
            .where(
                (availability.c.employee_id == emp_id) & (availability.c.the_date == day)
            )
            .values(available=av["prior"]["available"], reason=av["prior"]["reason"])
        )
    return f"Reversed absence for employee {emp_id} on {snapshot['absence_date']}."


def _plan_create_ticket(conn: Connection, payload: dict) -> Plan:
    require(payload, "subject", "body", "category")
    category = one_of(payload["category"], TICKET_CATEGORIES, "category")
    priority = one_of(payload.get("priority", "normal"), TICKET_PRIORITIES, "priority")

    emp = q.resolve_employee(conn, payload["related_employee"]) if payload.get("related_employee") else None
    store = q.resolve_store(conn, payload["related_store"]) if payload.get("related_store") else None

    normalized = {
        "subject": str(payload["subject"]).strip(),
        "body": str(payload["body"]).strip(),
        "category": category,
        "priority": priority,
        "related_employee_id": emp["id"] if emp else None,
        "related_store_id": store["id"] if store else None,
    }
    lines = [
        f"Create {priority} {category} ticket",
        f"  subject: {normalized['subject']}",
    ]
    if emp:
        lines.append(f"  about: {emp['name']}")
    if store:
        lines.append(f"  store: {store['code']}")
    return Plan(normalized, "\n".join(lines), [], [])


def _apply_create_ticket(conn: Connection, norm: dict) -> tuple[dict, str]:
    res = conn.execute(
        tickets.insert().values(
            subject=norm["subject"],
            body=norm["body"],
            category=norm["category"],
            priority=norm["priority"],
            status="open",
            related_employee_id=norm["related_employee_id"],
            related_store_id=norm["related_store_id"],
            created_by="store-ops-agent",
            created_at=_now(),
        )
    )
    ticket_id = res.inserted_primary_key[0]
    return {"ticket_id": ticket_id}, f"Created ticket {ticket_id}."


def _revert_create_ticket(conn: Connection, snapshot: dict) -> str:
    conn.execute(
        update(tickets).where(tickets.c.id == snapshot["ticket_id"]).values(status="void")
    )
    return f"Voided ticket {snapshot['ticket_id']}."


def _plan_create_calendar_event(conn: Connection, payload: dict) -> Plan:
    require(payload, "employee", "title", "starts_at", "ends_at")
    emp = q.resolve_employee(conn, payload["employee"])
    starts = parse_datetime(payload["starts_at"], "starts_at")
    ends = parse_datetime(payload["ends_at"], "ends_at")
    if ends <= starts:
        raise PayloadError("ends_at must be after starts_at.")

    normalized = {
        "employee_id": emp["id"],
        "employee_name": emp["name"],
        "title": str(payload["title"]).strip(),
        "starts_at": starts.isoformat(),
        "ends_at": ends.isoformat(),
        "external_ref": payload.get("external_ref"),
    }
    lines = [
        f"Create calendar event for {emp['name']}",
        f"  {normalized['title']}",
        f"  {normalized['starts_at']} -> {normalized['ends_at']}",
    ]
    return Plan(normalized, "\n".join(lines), [], [])


def _apply_create_calendar_event(conn: Connection, norm: dict) -> tuple[dict, str]:
    res = conn.execute(
        calendar_events.insert().values(
            employee_id=norm["employee_id"],
            title=norm["title"],
            starts_at=parse_datetime(norm["starts_at"]),
            ends_at=parse_datetime(norm["ends_at"]),
            external_ref=norm.get("external_ref"),
        )
    )
    event_id = res.inserted_primary_key[0]
    return {"calendar_event_id": event_id}, f"Created calendar event {event_id}."


def _revert_create_calendar_event(conn: Connection, snapshot: dict) -> str:
    from sqlalchemy import delete

    conn.execute(
        delete(calendar_events).where(
            calendar_events.c.id == snapshot["calendar_event_id"]
        )
    )
    return f"Deleted calendar event {snapshot['calendar_event_id']}."


HANDLERS = {
    ASSIGN_SHIFT: (_plan_assign_shift, _apply_assign_shift, _revert_assign_shift),
    CANCEL_SHIFT: (_plan_cancel_shift, _apply_cancel_shift, _revert_cancel_shift),
    MARK_ABSENCE: (_plan_mark_absence, _apply_mark_absence, _revert_mark_absence),
    CREATE_TICKET: (_plan_create_ticket, _apply_create_ticket, _revert_create_ticket),
    CREATE_CALENDAR_EVENT: (
        _plan_create_calendar_event,
        _apply_create_calendar_event,
        _revert_create_calendar_event,
    ),
}


# ---------------------------------------------------------------------------
# Phase 1: propose
# ---------------------------------------------------------------------------

def propose_action(
    conn: Connection, kind: str, payload: dict, *, actor: str = "store-ops-agent"
) -> dict:
    """Plan a change and record it as pending. Writes nothing to the roster."""
    if kind not in ALL_KINDS:
        raise ActionError(
            "UNKNOWN_KIND",
            f"{kind!r} is not an action kind. Known kinds: {', '.join(ALL_KINDS)}.",
        )

    plan_fn = HANDLERS[kind][0]
    raw = dict(payload or {})
    plan = plan_fn(conn, raw)

    created = _now()
    expires = created + timedelta(minutes=PROPOSAL_TTL_MINUTES)
    violations = [v.as_dict() for v in plan.violations]

    res = conn.execute(
        action_proposals.insert().values(
            kind=kind,
            raw_payload=raw,
            payload=plan.normalized,
            diff_text=plan.diff_text,
            violations=violations,
            status="pending",
            created_at=created,
            expires_at=expires,
        )
    )
    action_id = res.inserted_primary_key[0]

    blocking_codes = [v["code"] for v in violations if v["severity"] == "blocking"]
    return {
        "action_id": action_id,
        "kind": kind,
        "diff": plan.diff_text,
        "violations": violations,
        "blocking_codes": blocking_codes,
        "notes": plan.notes,
        "committable": plan.committable,
        "expires_at": expires.isoformat(timespec="seconds"),
        "status": "pending",
    }


# ---------------------------------------------------------------------------
# Phase 2: commit
# ---------------------------------------------------------------------------

def commit_action(
    conn: Connection,
    action_id: int,
    idempotency_key: str,
    *,
    actor: str = "human-approver",
) -> dict:
    """Apply an approved proposal, exactly once."""
    if not idempotency_key or not str(idempotency_key).strip():
        raise ActionError(
            "IDEMPOTENCY_KEY_REQUIRED",
            "Supply an idempotency_key so a retried commit cannot write twice.",
        )
    key = str(idempotency_key).strip()

    # A replay of a key that already committed returns the original outcome.
    prior = conn.execute(
        select(action_proposals).where(action_proposals.c.idempotency_key == key)
    ).mappings().first()
    if prior:
        if prior["id"] != action_id:
            raise ActionError(
                "IDEMPOTENCY_KEY_REUSED",
                f"idempotency_key {key!r} already committed action "
                f"{prior['id']}, not {action_id}.",
                {"committed_action_id": prior["id"]},
            )
        return {
            "action_id": prior["id"],
            "status": prior["status"],
            "committed_at": prior["committed_at"].isoformat(timespec="seconds")
            if prior["committed_at"]
            else None,
            "detail": "Already committed; this is the recorded result.",
            "replayed": True,
        }

    row = conn.execute(
        select(action_proposals).where(action_proposals.c.id == action_id)
    ).mappings().first()
    if not row:
        raise ActionError("NO_SUCH_ACTION", f"No proposal with id {action_id}.")

    if row["status"] != "pending":
        raise ActionError(
            "NOT_PENDING",
            f"Proposal {action_id} is {row['status']}, so it cannot be committed.",
            {"status": row["status"]},
        )

    if _now() > row["expires_at"]:
        conn.execute(
            update(action_proposals)
            .where(action_proposals.c.id == action_id)
            .values(status="expired")
        )
        _log(conn, action_id, row["kind"], row["payload"], actor, "rejected",
             "Proposal expired before commit.")
        raise ActionError(
            "EXPIRED",
            f"Proposal {action_id} expired at "
            f"{row['expires_at'].isoformat(timespec='seconds')}. Propose it again.",
        )

    stored_blocking = [
        v["code"] for v in row["violations"] if v["severity"] == "blocking"
    ]
    if stored_blocking:
        # A refused commit is an auditable event in its own right: someone (or
        # some agent) tried to push a change through a rule.
        _log(conn, action_id, row["kind"], row["payload"], actor, "rejected",
             f"Commit refused; blocked by {', '.join(stored_blocking)}.")
        raise ActionError(
            "BLOCKED",
            f"Proposal {action_id} breaks {', '.join(stored_blocking)} and will "
            f"not be committed.",
            {"blocking_codes": stored_blocking},
        )

    # Re-plan against the roster as it stands now. The approval was given for a
    # specific diff; if the world moved, that approval no longer applies.
    #
    # Re-planning uses `raw_payload`, not `payload`: the planners take caller
    # input ("employee": "Rahul Verma") and emit resolved fields
    # ("employee_id": 1), so feeding the resolved form back in fails
    # validation. Re-resolving from raw also means a reference that now points
    # at a different person produces a different diff, which the diff check
    # below catches.
    plan_fn, apply_fn, _ = HANDLERS[row["kind"]]
    try:
        fresh = plan_fn(conn, dict(row["raw_payload"]))
    except (ActionError, PayloadError) as exc:
        conn.execute(
            update(action_proposals)
            .where(action_proposals.c.id == action_id)
            .values(status="superseded")
        )
        _log(conn, action_id, row["kind"], row["payload"], actor, "rejected",
             f"Re-validation failed: {exc}")
        raise ActionError(
            "SUPERSEDED",
            f"Proposal {action_id} is no longer valid: {exc}",
        ) from exc

    fresh_blocking = [v.code.value for v in blocking(fresh.violations)]
    if fresh_blocking:
        conn.execute(
            update(action_proposals)
            .where(action_proposals.c.id == action_id)
            .values(status="superseded",
                    violations=[v.as_dict() for v in fresh.violations])
        )
        _log(conn, action_id, row["kind"], row["payload"], actor, "rejected",
             f"Became blocked before commit: {', '.join(fresh_blocking)}")
        raise ActionError(
            "CONFLICT",
            f"The roster changed since this was approved: it now breaks "
            f"{', '.join(fresh_blocking)}. Propose it again.",
            {"blocking_codes": fresh_blocking},
        )

    if fresh.diff_text != row["diff_text"]:
        conn.execute(
            update(action_proposals)
            .where(action_proposals.c.id == action_id)
            .values(status="superseded")
        )
        _log(conn, action_id, row["kind"], row["payload"], actor, "rejected",
             "Diff changed between approval and commit.")
        raise ActionError(
            "DIFF_CHANGED",
            "The change no longer matches what was approved. Propose it again.",
            {"approved_diff": row["diff_text"], "current_diff": fresh.diff_text},
        )

    snapshot, detail = apply_fn(conn, dict(row["payload"]))
    committed = _now()
    conn.execute(
        update(action_proposals)
        .where(action_proposals.c.id == action_id)
        .values(
            status="committed",
            committed_at=committed,
            idempotency_key=key,
            undo_snapshot=snapshot,
        )
    )
    _log(conn, action_id, row["kind"], row["payload"], actor, "committed", detail)

    return {
        "action_id": action_id,
        "kind": row["kind"],
        "status": "committed",
        "committed_at": committed.isoformat(timespec="seconds"),
        "detail": detail,
        "replayed": False,
    }


def reject_action(
    conn: Connection, action_id: int, *, reason: str = "", actor: str = "human-approver"
) -> dict:
    row = conn.execute(
        select(action_proposals).where(action_proposals.c.id == action_id)
    ).mappings().first()
    if not row:
        raise ActionError("NO_SUCH_ACTION", f"No proposal with id {action_id}.")
    if row["status"] != "pending":
        raise ActionError(
            "NOT_PENDING", f"Proposal {action_id} is {row['status']}."
        )
    conn.execute(
        update(action_proposals)
        .where(action_proposals.c.id == action_id)
        .values(status="rejected")
    )
    _log(conn, action_id, row["kind"], row["payload"], actor, "rejected", reason or "Rejected by approver.")
    return {"action_id": action_id, "status": "rejected", "reason": reason}


def revert_action(
    conn: Connection, action_id: int, *, actor: str = "human-approver"
) -> dict:
    """Undo a committed action using the snapshot taken at commit time."""
    row = conn.execute(
        select(action_proposals).where(action_proposals.c.id == action_id)
    ).mappings().first()
    if not row:
        raise ActionError("NO_SUCH_ACTION", f"No proposal with id {action_id}.")
    if row["status"] != "committed":
        raise ActionError(
            "NOT_COMMITTED",
            f"Proposal {action_id} is {row['status']}, so there is nothing to revert.",
        )
    revert_fn = HANDLERS[row["kind"]][2]
    detail = revert_fn(conn, dict(row["undo_snapshot"] or {}))
    conn.execute(
        update(action_proposals)
        .where(action_proposals.c.id == action_id)
        .values(status="reverted")
    )
    _log(conn, action_id, row["kind"], row["payload"], actor, "reverted", detail)
    return {"action_id": action_id, "status": "reverted", "detail": detail}


def get_action(conn: Connection, action_id: int) -> dict:
    row = conn.execute(
        select(action_proposals).where(action_proposals.c.id == action_id)
    ).mappings().first()
    if not row:
        raise ActionError("NO_SUCH_ACTION", f"No proposal with id {action_id}.")
    out = dict(row)
    for field_name in ("created_at", "expires_at", "committed_at"):
        if out.get(field_name):
            out[field_name] = out[field_name].isoformat(timespec="seconds")
    return out


def list_audit_log(conn: Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        select(audit_log).order_by(audit_log.c.id.desc()).limit(limit)
    ).mappings().all()
    return [
        dict(r) | {"created_at": r["created_at"].isoformat(timespec="seconds")}
        for r in rows
    ]


def _log(
    conn: Connection,
    proposal_id: int | None,
    kind: str,
    payload: dict,
    actor: str,
    result: str,
    detail: str,
) -> None:
    conn.execute(
        audit_log.insert().values(
            proposal_id=proposal_id,
            kind=kind,
            payload=payload,
            actor=actor,
            result=result,
            detail=detail[:1000],
            created_at=_now(),
        )
    )
