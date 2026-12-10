"""Action payload parsing and normalisation.

The agent sends JSON, so every field arrives as a string. Parsing lives here,
away from the write logic, and it is strict: an unparseable date is an error,
never a guess. A roster write made against a misread date is worse than no
write at all.
"""

from __future__ import annotations

from datetime import date, datetime, time

ASSIGN_SHIFT = "assign_shift"
CANCEL_SHIFT = "cancel_shift"
MARK_ABSENCE = "mark_absence"
CREATE_TICKET = "create_ticket"
CREATE_CALENDAR_EVENT = "create_calendar_event"

ALL_KINDS = (
    ASSIGN_SHIFT,
    CANCEL_SHIFT,
    MARK_ABSENCE,
    CREATE_TICKET,
    CREATE_CALENDAR_EVENT,
)

TICKET_CATEGORIES = ("payroll", "roster", "facilities", "hr")
TICKET_PRIORITIES = ("low", "normal", "high", "urgent")
ABSENCE_REASONS = ("sick", "leave", "exam", "emergency", "no_show", "unspecified")


class PayloadError(ValueError):
    """A payload that cannot be acted on. Surfaced to the agent as a tool error."""


def parse_date(value, field: str = "date") -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if not isinstance(value, str):
        raise PayloadError(f"{field} must be an ISO date (YYYY-MM-DD), got {value!r}.")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise PayloadError(
            f"{field} must be an ISO date (YYYY-MM-DD), got {value!r}."
        ) from exc


def parse_time(value, field: str = "time") -> time:
    if isinstance(value, time):
        return value
    if not isinstance(value, str):
        raise PayloadError(f"{field} must be an ISO time (HH:MM), got {value!r}.")
    text = value.strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    raise PayloadError(f"{field} must be an ISO time (HH:MM), got {value!r}.")


def parse_datetime(value, field: str = "datetime") -> datetime:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise PayloadError(f"{field} must be an ISO datetime, got {value!r}.")
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise PayloadError(f"{field} must be an ISO datetime, got {value!r}.") from exc


def require(payload: dict, *fields: str) -> None:
    missing = [f for f in fields if payload.get(f) in (None, "")]
    if missing:
        raise PayloadError(f"Missing required field(s): {', '.join(missing)}.")


def one_of(value: str, allowed: tuple[str, ...], field: str) -> str:
    text = str(value).strip().lower()
    if text not in allowed:
        raise PayloadError(f"{field} must be one of {', '.join(allowed)}, got {value!r}.")
    return text
