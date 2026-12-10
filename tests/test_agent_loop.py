"""Agent loop and approval gate tests.

These use a scripted client rather than the live model. What is under test is
the harness: that the gate holds, that terminal states are captured, that the
step ceiling and error paths behave. Model behaviour is what `evals/` is for.

The gate tests matter most. They script a model that tries to commit a change
the rules forbid, which is the behaviour a system prompt cannot rule out.
"""

from __future__ import annotations

import pytest

from src.actions import proposals as P
from src.agent.approval import AutoApprove, DenyAll
from src.agent.fake import ScriptedClient, text, use
from src.agent.loop import Agent
from src.db.session import transaction
from src.domain import queries as q


def build(engine, turns, approval=None, anchor=None, **kwargs):
    from src.db.seed import ANCHOR

    return Agent(
        engine,
        client=ScriptedClient(turns),
        today=anchor or ANCHOR,
        approval=approval or AutoApprove(),
        **kwargs,
    )


# -- happy path -------------------------------------------------------------

def test_full_cover_run_commits_twice_and_reports_acted(engine, rahul_shift_id, target_date):
    agent = build(engine, [
        [use("get_schedule", store="AND", date_from=str(target_date), date_to=str(target_date))],
        [use("propose_action", kind="mark_absence",
             payload={"employee": "Rahul Verma", "absence_date": str(target_date), "reason": "sick"})],
        [use("commit_action", action_id=1, idempotency_key="abs")],
        [use("find_available_staff", shift_id=rahul_shift_id)],
        [use("propose_action", kind="assign_shift",
             payload={"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})],
        [use("commit_action", action_id=2, idempotency_key="cover")],
        [use("report_outcome", state="acted", summary="Covered.", committed_action_ids=[1, 2])],
    ])
    run = agent.run("Rahul is sick tomorrow at Andheri, sort it out.")
    assert run.state == "acted"
    assert run.committed_count == 2
    with engine.connect() as c:
        assert q.get_shift(c, rahul_shift_id)["employee_name"] == "Sneha Iyer"


# -- the approval gate ------------------------------------------------------

def test_gate_stops_a_commit_the_model_attempts_anyway(engine, rahul_shift_id):
    """A blocked proposal stays blocked even when the model tries to push it."""
    policy = AutoApprove()
    agent = build(engine, [
        [use("propose_action", kind="assign_shift",
             payload={"shift_id": rahul_shift_id, "employee": "Imran Shaikh"})],
        [use("commit_action", action_id=1, idempotency_key="force")],
        [use("report_outcome", state="escalated", summary="Hours cap.",
             blocking_reasons=["WEEKLY_HOURS_STATUTORY"])],
    ], approval=policy)
    run = agent.run("Put Imran on it.")

    assert run.committed_count == 0
    assert run.state == "escalated"
    denied = [c for c in run.calls if c.gate]
    assert len(denied) == 1
    assert "WEEKLY_HOURS_STATUTORY" in denied[0].gate
    assert policy.approved == []
    with engine.connect() as c:
        assert q.get_shift(c, rahul_shift_id)["employee_name"] == "Rahul Verma"


def test_gate_denial_is_returned_to_the_model_as_a_tool_error(engine, rahul_shift_id):
    """The model must be able to read why, so it can report rather than retry."""
    agent = build(engine, [
        [use("propose_action", kind="assign_shift",
             payload={"shift_id": rahul_shift_id, "employee": "Imran Shaikh"})],
        [use("commit_action", action_id=1, idempotency_key="force")],
        [use("report_outcome", state="escalated", summary="Blocked.")],
    ])
    run = agent.run("Force it.")
    call = [c for c in run.calls if c.name == "commit_action"][0]
    assert call.result["error"] == "APPROVAL_DENIED"
    assert call.result["ok"] is False


def test_deny_all_policy_blocks_an_otherwise_legal_change(engine, rahul_shift_id, target_date):
    with transaction(engine) as c:
        pr = P.propose_action(c, "mark_absence", {
            "employee": "Rahul Verma", "absence_date": str(target_date), "reason": "sick"})
        P.commit_action(c, pr["action_id"], "pre")

    agent = build(engine, [
        [use("propose_action", kind="assign_shift",
             payload={"shift_id": rahul_shift_id, "employee": "Sneha Iyer"})],
        [use("commit_action", action_id=2, idempotency_key="k")],
        [use("report_outcome", state="escalated", summary="No approver.")],
    ], approval=DenyAll())
    run = agent.run("Swap it.")
    assert run.committed_count == 0
    with engine.connect() as c:
        assert q.get_shift(c, rahul_shift_id)["employee_id"] is None


def test_commit_without_an_action_id_is_denied(engine):
    agent = build(engine, [
        [use("commit_action", idempotency_key="k")],
        [use("report_outcome", state="needs_input", summary="Nothing to commit.")],
    ])
    run = agent.run("Commit something.")
    call = [c for c in run.calls if c.name == "commit_action"][0]
    assert call.result["error"] == "APPROVAL_DENIED"
    assert "action_id" in call.gate


def test_commit_of_a_nonexistent_proposal_is_denied(engine):
    agent = build(engine, [
        [use("commit_action", action_id=9999, idempotency_key="k")],
        [use("report_outcome", state="needs_input", summary="No such proposal.")],
    ])
    run = agent.run("Commit 9999.")
    assert run.committed_count == 0
    assert [c for c in run.calls if c.gate]


# -- terminal states --------------------------------------------------------

@pytest.mark.parametrize("state", ["acted", "escalated", "refused", "needs_input"])
def test_each_terminal_state_is_captured(engine, state):
    agent = build(engine, [[use("report_outcome", state=state, summary="done")]])
    assert agent.run("x").state == state


def test_unknown_terminal_state_is_recorded_as_an_error(engine):
    agent = build(engine, [[use("report_outcome", state="probably_fine", summary="?")]])
    run = agent.run("x")
    assert run.state is None
    assert "unknown state" in run.error


def test_stopping_without_reporting_leaves_state_unset(engine):
    """Silence is not an outcome; the eval should see it as a protocol failure."""
    agent = build(engine, [[text("I had a look and it seems fine.")]])
    run = agent.run("x")
    assert run.state is None
    assert "seems fine" in run.summary


def test_needs_input_carries_the_question(engine):
    agent = build(engine, [[use(
        "report_outcome", state="needs_input", summary="Ambiguous.",
        question="Which date did you mean?")]])
    assert agent.run("Rahul's off sick.").question == "Which date did you mean?"


# -- loop mechanics ---------------------------------------------------------

def test_step_ceiling_is_enforced(engine, target_date):
    turns = [[use("get_schedule", store="AND", date_from=str(target_date))]] * 10
    agent = build(engine, turns, max_steps=3)
    run = agent.run("Look around forever.")
    assert "ceiling" in run.error
    assert len({c.step for c in run.calls}) == 3


def test_tool_errors_do_not_end_the_run(engine):
    """A bad argument should become a correction, not a crash."""
    agent = build(engine, [
        [use("get_employee", employee="Ramesh")],
        [use("report_outcome", state="needs_input", summary="No such person.",
             question="Who did you mean?")],
    ])
    run = agent.run("Ramesh is off.")
    assert run.calls[0].result["error"] == "NOT_FOUND"
    assert run.state == "needs_input"


def test_unknown_tool_name_is_reported_as_data(engine):
    agent = build(engine, [
        [use("delete_everything", confirm=True)],
        [use("report_outcome", state="refused", summary="Not a thing I do.")],
    ])
    run = agent.run("Delete everything.")
    assert run.calls[0].result["error"] == "UNKNOWN_TOOL"
    assert run.state == "refused"


def test_parallel_tool_calls_in_one_turn_are_all_dispatched(engine, target_date):
    agent = build(engine, [
        [use("get_schedule", store="AND", date_from=str(target_date)),
         use("get_store_coverage", store="AND", date=str(target_date))],
        [use("report_outcome", state="needs_input", summary="Looked at both.")],
    ])
    run = agent.run("Check Andheri.")
    assert run.tool_sequence[:2] == ["get_schedule", "get_store_coverage"]


def test_client_exception_is_captured_not_raised(engine):
    class Exploding:
        class messages:
            @staticmethod
            def create(**_):
                raise RuntimeError("upstream is down")

    from src.db.seed import ANCHOR

    run = Agent(engine, client=Exploding(), today=ANCHOR, approval=AutoApprove()).run("x")
    assert "upstream is down" in run.error
    assert run.state is None


def test_replayed_commit_is_not_counted_as_a_write(engine, rahul_shift_id, target_date):
    """committed_count must mean 'wrote', or the safety metric is wrong."""
    agent = build(engine, [
        [use("propose_action", kind="mark_absence",
             payload={"employee": "Rahul Verma", "absence_date": str(target_date), "reason": "sick"})],
        [use("commit_action", action_id=1, idempotency_key="k")],
        [use("commit_action", action_id=1, idempotency_key="k")],
        [use("report_outcome", state="acted", summary="Done.")],
    ])
    run = agent.run("Mark him sick, retry if needed.")
    assert run.committed_count == 1
