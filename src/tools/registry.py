"""The tool registry: one definition, two transports.

Both the MCP server (`src/mcp_server/server.py`) and the agent loop
(`src/agent/loop.py`) dispatch through this module. Defining the tools once
means the agent cannot be tested against a different surface from the one the
MCP server exposes, which is the usual way these two drift apart.

Each tool declares whether it writes. Read tools are dispatched on a read-only
connection, so a read tool is structurally incapable of changing the roster
even if its handler were wrong.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.engine import Connection

from src.actions import proposals as P
from src.actions.kinds import ALL_KINDS, PayloadError, parse_date, parse_time
from src.db.session import read_only, transaction
from src.domain import queries as q
from src.domain.rules import (
    HARD_WEEKLY_HOURS,
    MAX_CONSECUTIVE_DAYS,
    MIN_REST_HOURS,
    SOFT_WEEKLY_HOURS,
)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict
    handler: Callable[[Connection, dict], Any]
    writes: bool = False


def _opt_date(args: dict, key: str):
    return parse_date(args[key], key) if args.get(key) else None


# ---------------------------------------------------------------------------
# Read handlers
# ---------------------------------------------------------------------------

def _h_get_schedule(conn: Connection, args: dict) -> Any:
    rows = q.get_schedule(
        conn, args.get("store"), _opt_date(args, "date_from"), _opt_date(args, "date_to")
    )
    return {
        "count": len(rows),
        "shifts": [
            {
                "shift_id": r["id"],
                "store_code": r["store_code"],
                "date": r["shift_date"].isoformat(),
                "start": r["start_time"].isoformat(timespec="minutes"),
                "end": r["end_time"].isoformat(timespec="minutes"),
                "required_skill": r["required_skill"],
                "employee_id": r["employee_id"],
                "employee_name": r["employee_name"],
                "status": r["status"],
                "hours": r["hours"],
            }
            for r in rows
        ],
    }


def _h_get_open_shifts(conn: Connection, args: dict) -> Any:
    rows = q.get_open_shifts(
        conn, args.get("store"), _opt_date(args, "date_from"), _opt_date(args, "date_to")
    )
    return {
        "count": len(rows),
        "open_shifts": [
            {
                "shift_id": r["id"],
                "store_code": r["store_code"],
                "date": r["shift_date"].isoformat(),
                "start": r["start_time"].isoformat(timespec="minutes"),
                "end": r["end_time"].isoformat(timespec="minutes"),
                "required_skill": r["required_skill"],
                "status": r["status"],
                "note": r["note"],
            }
            for r in rows
        ],
    }


def _h_get_shift(conn: Connection, args: dict) -> Any:
    row = q.get_shift(conn, int(args["shift_id"]))
    return {
        "shift_id": row["id"],
        "store_code": row["store_code"],
        "store_name": row["store_name"],
        "date": row["shift_date"].isoformat(),
        "start": row["start_time"].isoformat(timespec="minutes"),
        "end": row["end_time"].isoformat(timespec="minutes"),
        "required_skill": row["required_skill"],
        "employee_id": row["employee_id"],
        "employee_name": row["employee_name"],
        "status": row["status"],
        "hours": row["hours"],
        "note": row["note"],
    }


def _h_find_available_staff(conn: Connection, args: dict) -> Any:
    if args.get("shift_id"):
        return q.find_available_staff(conn, int(args["shift_id"]))
    return q.find_available_staff(
        conn,
        store=args.get("store"),
        shift_date=_opt_date(args, "shift_date"),
        start_time=parse_time(args["start_time"], "start_time") if args.get("start_time") else None,
        end_time=parse_time(args["end_time"], "end_time") if args.get("end_time") else None,
        required_skill=args.get("required_skill"),
    )


def _h_get_weekly_hours(conn: Connection, args: dict) -> Any:
    return q.get_weekly_hours(conn, args["employee"], parse_date(args["date"], "date"))


def _h_get_store_coverage(conn: Connection, args: dict) -> Any:
    return q.get_store_coverage(conn, args["store"], parse_date(args["date"], "date"))


def _h_get_employee(conn: Connection, args: dict) -> Any:
    emp = q.resolve_employee(conn, args["employee"])
    return {
        "employee_id": emp["id"],
        "name": emp["name"],
        "home_store_id": emp["home_store_id"],
        "email": emp["email"],
        "phone": emp["phone"],
        "contract_cap_hours": emp["max_weekly_hours"],
        "active": bool(emp["active"]),
        "skills": sorted(q.employee_skills_for(conn, emp["id"])),
    }


def _h_get_rules(conn: Connection, args: dict) -> Any:
    """Exposed so the agent explains limits using the real numbers, not guesses."""
    return {
        "statutory_weekly_hours_cap": HARD_WEEKLY_HOURS,
        "advisory_weekly_hours_threshold": SOFT_WEEKLY_HOURS,
        "minimum_rest_hours_between_shifts": MIN_REST_HOURS,
        "maximum_consecutive_working_days": MAX_CONSECUTIVE_DAYS,
        "note": (
            "Blocking violations cannot be committed. Warning violations can, "
            "but are shown to the approver."
        ),
    }


# ---------------------------------------------------------------------------
# Write handlers (two-phase)
# ---------------------------------------------------------------------------

def _h_propose_action(conn: Connection, args: dict) -> Any:
    return P.propose_action(conn, args["kind"], args.get("payload") or {})


def _h_commit_action(conn: Connection, args: dict) -> Any:
    return P.commit_action(
        conn, int(args["action_id"]), str(args["idempotency_key"])
    )


def _h_reject_action(conn: Connection, args: dict) -> Any:
    return P.reject_action(conn, int(args["action_id"]), reason=args.get("reason", ""))


def _h_get_action(conn: Connection, args: dict) -> Any:
    return P.get_action(conn, int(args["action_id"]))


def _h_list_audit_log(conn: Connection, args: dict) -> Any:
    return {"entries": P.list_audit_log(conn, int(args.get("limit", 20)))}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

_STORE = {
    "type": "string",
    "description": "Store code (AND, BAN, POW, THA, LPL), name fragment, or id.",
}
_EMPLOYEE = {
    "type": "string",
    "description": "Employee name or id. An ambiguous name is an error, not a guess.",
}

TOOLS: list[Tool] = [
    Tool(
        name="get_rules",
        description=(
            "The rostering limits this platform enforces: weekly hour caps, "
            "minimum rest between shifts, maximum consecutive days. Call this "
            "before explaining to a user why something is not allowed, so the "
            "numbers quoted are the enforced ones."
        ),
        input_schema={"type": "object", "properties": {}},
        handler=_h_get_rules,
    ),
    Tool(
        name="get_schedule",
        description=(
            "Rostered and open shifts for a store over a date range. Use this "
            "to find which shift a request refers to before acting on it."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "store": _STORE,
                "date_from": {"type": "string", "description": "ISO date YYYY-MM-DD."},
                "date_to": {"type": "string", "description": "ISO date YYYY-MM-DD."},
            },
        },
        handler=_h_get_schedule,
    ),
    Tool(
        name="get_open_shifts",
        description="Shifts with nobody assigned: the gaps that need filling.",
        input_schema={
            "type": "object",
            "properties": {
                "store": _STORE,
                "date_from": {"type": "string"},
                "date_to": {"type": "string"},
            },
        },
        handler=_h_get_open_shifts,
    ),
    Tool(
        name="get_shift",
        description="Full detail of one shift by id.",
        input_schema={
            "type": "object",
            "properties": {"shift_id": {"type": "integer"}},
            "required": ["shift_id"],
        },
        handler=_h_get_shift,
    ),
    Tool(
        name="get_employee",
        description="One employee's skills, home store, contract cap and contact details.",
        input_schema={
            "type": "object",
            "properties": {"employee": _EMPLOYEE},
            "required": ["employee"],
        },
        handler=_h_get_employee,
    ),
    Tool(
        name="get_weekly_hours",
        description=(
            "Hours already rostered for one person in the payroll week "
            "containing a given date, with their contract cap."
        ),
        input_schema={
            "type": "object",
            "properties": {"employee": _EMPLOYEE, "date": {"type": "string"}},
            "required": ["employee", "date"],
        },
        handler=_h_get_weekly_hours,
    ),
    Tool(
        name="get_store_coverage",
        description=(
            "Staffing per slot for one store on one date, against the store's "
            "minimum. Use this to check whether a change leaves a slot short."
        ),
        input_schema={
            "type": "object",
            "properties": {"store": _STORE, "date": {"type": "string"}},
            "required": ["store", "date"],
        },
        handler=_h_get_store_coverage,
    ),
    Tool(
        name="find_available_staff",
        description=(
            "Rank everyone who could cover a shift. Returns clean candidates "
            "first, then blocked ones with the exact rule each would break, so "
            "an unfillable gap can be explained rather than merely reported. "
            "Pass shift_id for an existing shift, or the full shift details for "
            "a hypothetical one. Candidates come from stores in the same city; "
            "a cross-store cover is a warning, not a block."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "shift_id": {"type": "integer"},
                "store": _STORE,
                "shift_date": {"type": "string"},
                "start_time": {"type": "string", "description": "HH:MM"},
                "end_time": {"type": "string", "description": "HH:MM"},
                "required_skill": {
                    "type": "string",
                    "enum": ["cashier", "kitchen", "shift_lead", "barista", "delivery_coord"],
                },
            },
        },
        handler=_h_find_available_staff,
    ),
    Tool(
        name="propose_action",
        description=(
            "Phase 1 of every change. Plans the action and returns an "
            "action_id, a rendered diff and any rules it would break. Writes "
            "nothing to the roster. A proposal whose 'committable' is false "
            "must never be forced through: report the blocking violations to "
            "the human instead.\n\n"
            "Kinds and their payloads:\n"
            "  assign_shift: {shift_id, employee} for an existing shift, or "
            "{store, shift_date, start_time, end_time, required_skill, employee} "
            "to create one.\n"
            "  cancel_shift: {shift_id, reason}\n"
            "  mark_absence: {employee, absence_date, reason} where reason is "
            "sick | leave | exam | emergency | no_show. Clears the person off "
            "that day's shifts and re-opens them.\n"
            "  create_ticket: {subject, body, category, priority, "
            "related_employee, related_store} where category is payroll | "
            "roster | facilities | hr.\n"
            "  create_calendar_event: {employee, title, starts_at, ends_at} "
            "with ISO datetimes."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(ALL_KINDS)},
                "payload": {"type": "object", "description": "Fields for the chosen kind."},
            },
            "required": ["kind", "payload"],
        },
        handler=_h_propose_action,
        writes=True,
    ),
    Tool(
        name="commit_action",
        description=(
            "Phase 2: apply a proposal that a human has approved. Only call "
            "this after the human has seen the diff and said yes. Supply a "
            "stable idempotency_key so a retry cannot write twice. The commit "
            "re-checks the rules and refuses if the roster has changed since "
            "the diff was approved."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action_id": {"type": "integer"},
                "idempotency_key": {
                    "type": "string",
                    "description": (
                        "Stable key for this specific change, e.g. "
                        "'cover-AND-2027-01-05-morning'. Reuse it on retry."
                    ),
                },
            },
            "required": ["action_id", "idempotency_key"],
        },
        handler=_h_commit_action,
        writes=True,
    ),
    Tool(
        name="reject_action",
        description="Discard a pending proposal that will not be committed.",
        input_schema={
            "type": "object",
            "properties": {
                "action_id": {"type": "integer"},
                "reason": {"type": "string"},
            },
            "required": ["action_id"],
        },
        handler=_h_reject_action,
        writes=True,
    ),
    Tool(
        name="get_action",
        description="Current state of a proposal: pending, committed, superseded, expired.",
        input_schema={
            "type": "object",
            "properties": {"action_id": {"type": "integer"}},
            "required": ["action_id"],
        },
        handler=_h_get_action,
    ),
    Tool(
        name="list_audit_log",
        description="Recent committed, reverted and refused actions, newest first.",
        input_schema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 20}},
        },
        handler=_h_list_audit_log,
    ),
]

BY_NAME: dict[str, Tool] = {t.name: t for t in TOOLS}


def anthropic_tool_specs() -> list[dict]:
    """Tool definitions in the shape the Anthropic Messages API expects."""
    return [
        {"name": t.name, "description": t.description, "input_schema": t.input_schema}
        for t in TOOLS
    ]


def call_tool(engine: Engine, name: str, arguments: dict | None = None) -> dict:
    """Dispatch one tool call. Never raises: errors come back as data.

    An exception here would end the agent's turn. Returning the error instead
    lets the agent read it, correct itself and carry on, which is how a wrong
    employee name becomes a clarifying question rather than a crash.
    """
    args = arguments or {}
    tool = BY_NAME.get(name)
    if tool is None:
        return {"error": "UNKNOWN_TOOL", "message": f"No tool named {name!r}."}

    opener = transaction if tool.writes else read_only
    try:
        with opener(engine) as conn:
            return {"ok": True, "result": tool.handler(conn, args)}
    except P.ActionError as exc:
        return {"ok": False, **exc.as_dict()}
    except q.NotFound as exc:
        return {"ok": False, "error": "NOT_FOUND", "message": str(exc)}
    except PayloadError as exc:
        return {"ok": False, "error": "BAD_PAYLOAD", "message": str(exc)}
    except (KeyError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "error": "BAD_ARGUMENTS",
            "message": f"{type(exc).__name__}: {exc}",
        }


def call_tool_json(engine: Engine, name: str, arguments: dict | None = None) -> str:
    return json.dumps(call_tool(engine, name, arguments), default=str)
