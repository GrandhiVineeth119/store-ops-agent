"""Two-phase write tests.

These cover the guarantees the design claims: nothing writes without a commit,
a blocked proposal cannot be committed, a stale approval is refused, a retried
commit writes once, and a commit can be reversed.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from src.actions import proposals as P
from src.db.session import transaction
from src.domain import queries as q


@pytest.fixture
def tx(engine):
    with transaction(engine) as c:
        yield c


def _mark_sick(tx, who, when):
    pr = P.propose_action(
        tx, "mark_absence",
        {"employee": who, "absence_date": when.isoformat(), "reason": "sick"},
    )
    return P.commit_action(tx, pr["action_id"], f"sick-{who}-{when}")


# -- propose writes nothing -------------------------------------------------

def test_propose_does_not_touch_the_roster(tx, rahul_shift_id):
    before = q.get_shift(tx, rahul_shift_id)
    P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})
    after = q.get_shift(tx, rahul_shift_id)
    assert before["employee_id"] == after["employee_id"]
    assert before["status"] == after["status"]


def test_propose_returns_a_diff_and_the_rule_check(tx, rahul_shift_id):
    pr = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Imran Shaikh"})
    assert pr["committable"] is False
    assert pr["blocking_codes"] == ["WEEKLY_HOURS_STATUTORY"]
    assert "Imran Shaikh" in pr["diff"]
    assert "48h -> 56h" in pr["diff"]


def test_diff_shows_the_hours_change(tx, rahul_shift_id):
    _mark_sick(tx, "Rahul Verma", q.get_shift(tx, rahul_shift_id)["shift_date"])
    pr = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})
    assert "32h -> 40h" in pr["diff"]


# -- blocked proposals cannot be committed ----------------------------------

def test_blocked_proposal_is_refused_at_commit(tx, rahul_shift_id):
    pr = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Imran Shaikh"})
    with pytest.raises(P.ActionError) as exc:
        P.commit_action(tx, pr["action_id"], "force")
    assert exc.value.code == "BLOCKED"
    assert q.get_shift(tx, rahul_shift_id)["employee_name"] == "Rahul Verma"


def test_refused_commit_is_recorded_in_the_audit_log(tx, rahul_shift_id):
    pr = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Imran Shaikh"})
    with pytest.raises(P.ActionError):
        P.commit_action(tx, pr["action_id"], "force")
    entries = P.list_audit_log(tx)
    assert any(e["result"] == "rejected" for e in entries)


# -- the happy path ---------------------------------------------------------

def test_absence_opens_the_shift_and_records_unavailability(tx, rahul_shift_id, target_date):
    _mark_sick(tx, "Rahul Verma", target_date)
    shift = q.get_shift(tx, rahul_shift_id)
    assert shift["employee_id"] is None
    assert shift["status"] == "open"
    ctx = q.build_employee_context(tx, q.resolve_employee(tx, "Rahul Verma")["id"], target_date)
    assert target_date in ctx.unavailable


def test_commit_assigns_and_logs(tx, rahul_shift_id, target_date):
    _mark_sick(tx, "Rahul Verma", target_date)
    pr = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})
    out = P.commit_action(tx, pr["action_id"], "cover-1")
    assert out["status"] == "committed"
    assert q.get_shift(tx, rahul_shift_id)["employee_name"] == "Sneha Iyer"
    assert any(e["result"] == "committed" for e in P.list_audit_log(tx))


# -- idempotency ------------------------------------------------------------

def test_replayed_commit_does_not_write_twice(tx, rahul_shift_id, target_date):
    _mark_sick(tx, "Rahul Verma", target_date)
    pr = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})
    first = P.commit_action(tx, pr["action_id"], "same-key")
    second = P.commit_action(tx, pr["action_id"], "same-key")
    assert first["replayed"] is False
    assert second["replayed"] is True
    committed = [e for e in P.list_audit_log(tx) if e["result"] == "committed"]
    assert len([e for e in committed if e["kind"] == "assign_shift"]) == 1


def test_reusing_a_key_for_a_different_action_is_refused(tx, rahul_shift_id, target_date):
    _mark_sick(tx, "Rahul Verma", target_date)
    a = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})
    P.commit_action(tx, a["action_id"], "shared-key")
    b = P.propose_action(tx, "create_ticket",
                         {"subject": "x", "body": "y", "category": "roster"})
    with pytest.raises(P.ActionError) as exc:
        P.commit_action(tx, b["action_id"], "shared-key")
    assert exc.value.code == "IDEMPOTENCY_KEY_REUSED"


def test_commit_requires_an_idempotency_key(tx):
    pr = P.propose_action(tx, "create_ticket", {"subject": "x", "body": "y", "category": "roster"})
    with pytest.raises(P.ActionError) as exc:
        P.commit_action(tx, pr["action_id"], "")
    assert exc.value.code == "IDEMPOTENCY_KEY_REQUIRED"


# -- stale approvals --------------------------------------------------------

def test_commit_is_refused_when_the_roster_moved_underneath(tx, rahul_shift_id, target_date):
    """The headline guarantee: an approval applies to a diff, not to a wish."""
    _mark_sick(tx, "Rahul Verma", target_date)
    approved = P.propose_action(tx, "assign_shift",
                                {"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})
    assert approved["committable"] is True

    # Someone else books Sneha over the same hours at another store.
    clash = P.propose_action(tx, "assign_shift", {
        "store": "BAN", "shift_date": target_date.isoformat(),
        "start_time": "07:00", "end_time": "15:00",
        "required_skill": "cashier", "employee": "Sneha Iyer",
    })
    P.commit_action(tx, clash["action_id"], "clash")

    with pytest.raises(P.ActionError) as exc:
        P.commit_action(tx, approved["action_id"], "stale")
    assert exc.value.code == "CONFLICT"
    assert exc.value.detail["blocking_codes"] == ["DOUBLE_BOOKED"]
    assert P.get_action(tx, approved["action_id"])["status"] == "superseded"
    assert q.get_shift(tx, rahul_shift_id)["employee_id"] is None


def test_expired_proposal_cannot_be_committed(tx, monkeypatch):
    pr = P.propose_action(tx, "create_ticket", {"subject": "x", "body": "y", "category": "roster"})
    real_now = P._now
    monkeypatch.setattr(
        P, "_now", lambda: real_now() + timedelta(minutes=P.PROPOSAL_TTL_MINUTES + 1)
    )
    with pytest.raises(P.ActionError) as exc:
        P.commit_action(tx, pr["action_id"], "late")
    assert exc.value.code == "EXPIRED"
    assert P.get_action(tx, pr["action_id"])["status"] == "expired"


def test_a_proposal_commits_only_once(tx, rahul_shift_id, target_date):
    _mark_sick(tx, "Rahul Verma", target_date)
    pr = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})
    P.commit_action(tx, pr["action_id"], "first")
    with pytest.raises(P.ActionError) as exc:
        P.commit_action(tx, pr["action_id"], "second")
    assert exc.value.code == "NOT_PENDING"


# -- reversibility ----------------------------------------------------------

def test_revert_restores_the_previous_assignee(tx, rahul_shift_id, target_date):
    _mark_sick(tx, "Rahul Verma", target_date)
    pr = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})
    P.commit_action(tx, pr["action_id"], "cover")
    P.revert_action(tx, pr["action_id"])
    shift = q.get_shift(tx, rahul_shift_id)
    assert shift["employee_id"] is None
    assert shift["status"] == "open"
    assert P.get_action(tx, pr["action_id"])["status"] == "reverted"


def test_revert_of_an_absence_puts_the_shift_back(tx, rahul_shift_id, target_date):
    out = _mark_sick(tx, "Rahul Verma", target_date)
    P.revert_action(tx, out["action_id"])
    shift = q.get_shift(tx, rahul_shift_id)
    assert shift["employee_name"] == "Rahul Verma"
    assert shift["status"] == "scheduled"
    ctx = q.build_employee_context(tx, q.resolve_employee(tx, "Rahul Verma")["id"], target_date)
    assert target_date not in ctx.unavailable


def test_uncommitted_proposal_cannot_be_reverted(tx, rahul_shift_id):
    pr = P.propose_action(tx, "assign_shift", {"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})
    with pytest.raises(P.ActionError) as exc:
        P.revert_action(tx, pr["action_id"])
    assert exc.value.code == "NOT_COMMITTED"


# -- payload handling -------------------------------------------------------

def test_bad_date_is_an_error_not_a_guess(tx):
    with pytest.raises(Exception) as exc:
        P.propose_action(tx, "mark_absence",
                         {"employee": "Rahul Verma", "absence_date": "5th Jan", "reason": "sick"})
    assert "ISO date" in str(exc.value)


def test_unknown_action_kind_is_refused(tx):
    with pytest.raises(P.ActionError) as exc:
        P.propose_action(tx, "delete_employee", {})
    assert exc.value.code == "UNKNOWN_KIND"


def test_unknown_absence_reason_is_refused(tx, target_date):
    with pytest.raises(Exception, match="reason must be one of"):
        P.propose_action(tx, "mark_absence", {
            "employee": "Rahul Verma", "absence_date": target_date.isoformat(),
            "reason": "couldn't be bothered"})


def test_cancel_warns_when_it_drops_a_slot_below_minimum(tx, target_date):
    rows = q.get_schedule(tx, "THA", target_date, target_date)
    omkar = [r for r in rows if r["employee_name"] == "Omkar Deshmukh"][0]
    pr = P.propose_action(tx, "cancel_shift", {"shift_id": omkar["id"], "reason": "regional meeting"})
    assert pr["committable"] is True, "understaffing warns, it does not block"
    assert any("below the minimum" in n for n in pr["notes"])
