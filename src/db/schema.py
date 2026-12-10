"""Database schema for the store operations platform.

SQLAlchemy Core (not ORM) is deliberate: every read in `domain/queries.py`
reads like the SQL it compiles to, which keeps the rule logic auditable.

Portability note: `sqlalchemy.JSON` and `Date`/`Time` columns behave the same
on Postgres (production, docker-compose) and SQLite (tests, CI), so the eval
harness can reset a scratch database in milliseconds.
"""

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Time,
    UniqueConstraint,
    true,
)

metadata = MetaData()

stores = Table(
    "stores",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("code", String(16), nullable=False, unique=True),
    Column("name", String(128), nullable=False),
    Column("city", String(64), nullable=False),
    Column("opens_at", Time, nullable=False),
    Column("closes_at", Time, nullable=False),
    # Minimum bodies on the floor per slot; drives the understaffing check.
    Column("min_staff_per_slot", Integer, nullable=False, server_default="2"),
)

employees = Table(
    "employees",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(128), nullable=False),
    Column("home_store_id", Integer, ForeignKey("stores.id"), nullable=False),
    Column("phone", String(24)),
    Column("email", String(128)),
    Column("hourly_rate", Numeric(8, 2), nullable=False),
    # Contractual cap. The statutory hard cap lives in domain/rules.py; this is
    # the per-contract cap, which may be lower (e.g. part-time students).
    Column("max_weekly_hours", Integer, nullable=False, server_default="48"),
    # `true()` rather than "1": each dialect then renders its own boolean
    # literal (DEFAULT true on Postgres, DEFAULT 1 on SQLite). A quoted "1"
    # happens to work on both, but only because Postgres casts the string.
    Column("active", Boolean, nullable=False, server_default=true()),
)

skills = Table(
    "skills",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("code", String(32), nullable=False, unique=True),
    Column("name", String(64), nullable=False),
)

employee_skills = Table(
    "employee_skills",
    metadata,
    Column("employee_id", Integer, ForeignKey("employees.id"), primary_key=True),
    Column("skill_id", Integer, ForeignKey("skills.id"), primary_key=True),
)

shifts = Table(
    "shifts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("store_id", Integer, ForeignKey("stores.id"), nullable=False),
    # NULL employee_id means an open (unfilled) shift. This is the gap the
    # agent is usually asked to close.
    Column("employee_id", Integer, ForeignKey("employees.id"), nullable=True),
    Column("shift_date", Date, nullable=False),
    Column("start_time", Time, nullable=False),
    # end_time < start_time means the shift crosses midnight (QSR late shifts).
    Column("end_time", Time, nullable=False),
    Column("required_skill_id", Integer, ForeignKey("skills.id"), nullable=False),
    # scheduled | open | cancelled
    Column("status", String(16), nullable=False, server_default="scheduled"),
    Column("note", String(256)),
)

attendance = Table(
    "attendance",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("shift_id", Integer, ForeignKey("shifts.id"), nullable=False),
    Column("employee_id", Integer, ForeignKey("employees.id"), nullable=False),
    # present | absent | late | no_show
    Column("status", String(16), nullable=False),
    Column("clock_in", DateTime),
    Column("clock_out", DateTime),
    UniqueConstraint("shift_id", "employee_id", name="uq_attendance_shift_employee"),
)

availability = Table(
    "availability",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("employee_id", Integer, ForeignKey("employees.id"), nullable=False),
    Column("the_date", Date, nullable=False),
    Column("available", Boolean, nullable=False),
    # leave | sick | exam | preference | None
    Column("reason", String(32)),
    UniqueConstraint("employee_id", "the_date", name="uq_availability_employee_date"),
)

tickets = Table(
    "tickets",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("subject", String(200), nullable=False),
    Column("body", String(4000), nullable=False),
    # payroll | roster | facilities | hr
    Column("category", String(32), nullable=False),
    Column("priority", String(16), nullable=False, server_default="normal"),
    Column("status", String(16), nullable=False, server_default="open"),
    Column("related_employee_id", Integer, ForeignKey("employees.id")),
    Column("related_store_id", Integer, ForeignKey("stores.id")),
    Column("created_by", String(64), nullable=False),
    Column("created_at", DateTime, nullable=False),
)

calendar_events = Table(
    "calendar_events",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("employee_id", Integer, ForeignKey("employees.id"), nullable=False),
    Column("title", String(200), nullable=False),
    Column("starts_at", DateTime, nullable=False),
    Column("ends_at", DateTime, nullable=False),
    Column("external_ref", String(64)),
)

# ---------------------------------------------------------------------------
# Two-phase write machinery
# ---------------------------------------------------------------------------

action_proposals = Table(
    "action_proposals",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("kind", String(32), nullable=False),
    # The caller's payload as received, with references unresolved ("Rahul").
    # Commit-time re-validation re-plans from this, so a reference that now
    # resolves to someone else changes the diff and the commit is refused.
    Column("raw_payload", JSON, nullable=False),
    # The resolved, parsed payload. This is what gets applied.
    Column("payload", JSON, nullable=False),
    # Rendered for a human approver, so the diff shown is the diff committed.
    Column("diff_text", String(4000), nullable=False),
    Column("violations", JSON, nullable=False),
    # pending | committed | rejected | expired | superseded
    Column("status", String(16), nullable=False, server_default="pending"),
    Column("created_at", DateTime, nullable=False),
    Column("expires_at", DateTime, nullable=False),
    Column("committed_at", DateTime),
    # Set at commit time; the unique index makes a replayed commit a no-op
    # instead of a duplicate write.
    Column("idempotency_key", String(64), unique=True),
    # Captures the rows the commit overwrote, so a commit can be reversed.
    Column("undo_snapshot", JSON),
)

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("proposal_id", Integer, ForeignKey("action_proposals.id")),
    Column("kind", String(32), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("actor", String(64), nullable=False),
    # committed | reverted | rejected
    Column("result", String(16), nullable=False),
    Column("detail", String(1000)),
    Column("created_at", DateTime, nullable=False),
)
