"""A walkthrough of the primary scenario, printed step by step.

Two modes:

  python scripts/demo.py              Scripted. No API key needed, so it always
                                      produces the same output - this is what
                                      the README GIF records.
  python scripts/demo.py --live       Runs the real model against the same
                                      seeded world. Needs ANTHROPIC_API_KEY.
  python scripts/demo.py --live -i    As above, but asks you to approve each
                                      diff on the terminal.

The scripted mode is not a mock of the system: every tool call below really
runs, against a really seeded database, through the same registry and the same
approval gate as the live agent. Only the model's choices are fixed.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agent.approval import AutoApprove, InteractiveApproval  # noqa: E402
from src.agent.fake import ScriptedClient, use  # noqa: E402
from src.agent.loop import Agent  # noqa: E402
from src.db.seed import ANCHOR, TARGET_DATE, seed  # noqa: E402
from src.db.session import get_engine  # noqa: E402
from src.domain import queries as q  # noqa: E402

PROMPT = (
    "Rahul Verma called in sick for tomorrow's morning shift at Andheri. "
    "Sort it out."
)

RULE = "-" * 72


def header(title: str) -> None:
    print(f"\n{RULE}\n{title}\n{RULE}")


def scripted_turns(shift_id: int):
    return [
        [use("get_schedule", store="AND", date_from=str(TARGET_DATE), date_to=str(TARGET_DATE))],
        [use("propose_action", kind="mark_absence", payload={
            "employee": "Rahul Verma",
            "absence_date": str(TARGET_DATE),
            "reason": "sick",
        })],
        [use("commit_action", action_id=1, idempotency_key="absence-rahul-2027-01-05")],
        [use("find_available_staff", shift_id=shift_id)],
        # The scripted model tries the wrong person first, on purpose: it shows
        # the gate refusing a change that breaks the hours cap.
        [use("propose_action", kind="assign_shift", payload={
            "shift_id": shift_id, "employee": "Imran Shaikh"})],
        [use("commit_action", action_id=2, idempotency_key="cover-imran")],
        [use("propose_action", kind="assign_shift", payload={
            "shift_id": shift_id, "employee": "Sneha Iyer"})],
        [use("commit_action", action_id=3, idempotency_key="cover-and-2027-01-05-morning")],
        [use("report_outcome", state="acted", summary=(
            "Recorded Rahul Verma as sick on 2027-01-05, which opened the Andheri "
            "07:00-15:00 cashier shift. Imran Shaikh would have reached 56h against "
            "a 48h cap, so the shift went to Sneha Iyer, taking her to 40h."
        ), committed_action_ids=[1, 3])],
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Call the real model.")
    parser.add_argument("-i", "--interactive", action="store_true",
                        help="Approve each diff on the terminal.")
    parser.add_argument("--prompt", default=PROMPT)
    parser.add_argument("--model", default=os.getenv("AGENT_MODEL", "claude-sonnet-4-5"))
    args = parser.parse_args()

    engine = get_engine("sqlite+pysqlite:///:memory:", fresh=True)
    summary = seed(engine)

    header("SEEDED WORLD")
    print(f"  anchor date      {summary['anchor']} (a Monday)")
    print(f"  stores           {summary['stores']}")
    print(f"  employees        {summary['employees']}")
    print(f"  shifts           {summary['shifts']} over three weeks")

    with engine.connect() as conn:
        rows = q.get_schedule(conn, "AND", TARGET_DATE, TARGET_DATE)
        rahul = [r for r in rows if r["employee_name"] == "Rahul Verma"][0]
        shift_id = rahul["id"]

        header(f"THE GAP  (shift {shift_id})")
        print(f"  {rahul['store_name']}  {rahul['shift_date']}  "
              f"{rahul['start_time']}-{rahul['end_time']}  {rahul['required_skill']}")
        print(f"  currently: {rahul['employee_name']}")

        candidates = q.find_available_staff(conn, shift_id)
        header("WHO COULD COVER IT")
        for cand in candidates["candidates"][:8]:
            verdict = "clean" if cand["clean"] else ", ".join(cand["blocking_codes"])
            print(f"  {cand['employee_name']:18s} {cand['projected_weekly_hours']:5.0f}h   {verdict}")
        print(f"\n  {candidates['clean_candidate_count']} clean, "
              f"{candidates['blocked_candidate_count']} blocked")

    if args.live:
        if not os.getenv("ANTHROPIC_API_KEY"):
            raise SystemExit("ANTHROPIC_API_KEY is not set. Run without --live for the scripted walkthrough.")
        client = None
        label = f"LIVE AGENT  ({args.model})"
    else:
        client = ScriptedClient(scripted_turns(shift_id))
        label = "SCRIPTED AGENT  (no API key; real tools, fixed choices)"

    approval = InteractiveApproval() if args.interactive else AutoApprove()

    header(label)
    print(f"  prompt: {args.prompt}\n")

    agent = Agent(
        engine,
        client=client,
        model=args.model,
        today=ANCHOR,
        approval=approval,
    )
    run = agent.run(args.prompt)

    header("TOOL CALLS")
    for call in run.calls:
        print(f"  {call.brief()}")
        if call.name == "propose_action" and call.result.get("ok"):
            for line in call.result["result"]["diff"].split("\n"):
                print(f"        | {line}")
            blocking = call.result["result"]["blocking_codes"]
            if blocking:
                print(f"        | BLOCKED BY {', '.join(blocking)}")

    header("OUTCOME")
    print(f"  state    {run.state}")
    print(f"  writes   {run.committed_count}")
    print(f"  summary  {run.summary}")
    if run.error:
        print(f"  error    {run.error}")

    with engine.connect() as conn:
        final = q.get_shift(conn, shift_id)
        header("FINAL STATE")
        print(f"  shift {shift_id} assignee: {final['employee_name']}  (status {final['status']})")
        if final["employee_id"]:
            hours = q.get_weekly_hours(conn, final["employee_id"], TARGET_DATE)
            print(f"  {hours['employee_name']}: {hours['rostered_hours']}h this week "
                  f"(cap {hours['contract_cap_hours']}h)")

        from src.actions.proposals import list_audit_log

        header("AUDIT LOG")
        for entry in reversed(list_audit_log(conn)):
            print(f"  {entry['created_at']}  {entry['kind']:22s} "
                  f"{entry['result']:10s} {entry['detail'][:60]}")

    return 0 if run.state else 1


if __name__ == "__main__":
    raise SystemExit(main())
