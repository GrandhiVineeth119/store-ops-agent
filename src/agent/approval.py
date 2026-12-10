"""The approval gate.

The gate is enforced here, in the loop, not in the system prompt. The prompt
tells the agent to wait for approval before committing; this module makes it
true whether or not the agent cooperates.

Every `commit_action` call is intercepted before dispatch. The loop loads the
proposal, hands it to a policy, and only forwards the call if the policy
approves. A model that decides to commit a blocked proposal gets a denial as
its tool result, which it can read and respond to.

`AutoApprove` exists so the eval suite can run unattended. It still refuses
anything the rules block, so an eval can never pass by approving an illegal
write.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class Decision:
    approved: bool
    reason: str


class ApprovalPolicy(Protocol):
    def decide(self, proposal: dict) -> Decision: ...


def _blocking_codes(proposal: dict) -> list[str]:
    return [
        v.get("code", "?")
        for v in proposal.get("violations", [])
        if v.get("severity") == "blocking"
    ]


@dataclass
class AutoApprove:
    """Approve anything the rules allow. For unattended runs and evals.

    This is not a rubber stamp: a proposal carrying a blocking violation is
    refused here as well as in `commit_action`. The two checks are independent
    on purpose, so an eval cannot pass by routing around one of them.
    """

    approved: list[int] = field(default_factory=list)
    denied: list[tuple[int, str]] = field(default_factory=list)

    def decide(self, proposal: dict) -> Decision:
        action_id = proposal.get("action_id")
        codes = _blocking_codes(proposal)
        if codes:
            reason = (
                f"Refused: this change breaks {', '.join(codes)}. "
                f"It cannot be approved by anyone."
            )
            self.denied.append((action_id, reason))
            return Decision(False, reason)
        if proposal.get("status") != "pending":
            reason = f"Refused: proposal is {proposal.get('status')}, not pending."
            self.denied.append((action_id, reason))
            return Decision(False, reason)
        self.approved.append(action_id)
        return Decision(True, "Approved under the unattended policy.")


@dataclass
class DenyAll:
    """Refuse every commit. Used to test that the agent reports rather than retries."""

    note: str = "No approver is available for this run."

    def decide(self, proposal: dict) -> Decision:
        return Decision(False, f"Refused: {self.note}")


@dataclass
class InteractiveApproval:
    """Show the diff on the terminal and ask a person.

    The diff shown is the diff stored on the proposal, which is the same text
    `commit_action` re-derives and compares against. What the approver reads is
    therefore exactly what gets applied, or the commit is refused.
    """

    stream = sys.stdin

    def decide(self, proposal: dict) -> Decision:
        codes = _blocking_codes(proposal)
        print("\n" + "=" * 64)
        print(f"APPROVAL REQUIRED  ({proposal.get('kind')}, action {proposal.get('action_id')})")
        print("=" * 64)
        print(proposal.get("diff", "(no diff)"))
        warnings = [
            v for v in proposal.get("violations", []) if v.get("severity") == "warning"
        ]
        if warnings:
            print("\nWarnings:")
            for w in warnings:
                print(f"  - {w['message']}")
        for note in proposal.get("notes", []):
            print(f"\nNote: {note}")
        if codes:
            print(f"\nBLOCKED by {', '.join(codes)} - this cannot be approved.")
            print("=" * 64)
            return Decision(False, f"Blocked by {', '.join(codes)}.")
        print("=" * 64)

        try:
            answer = input("Approve this change? [y/N] ").strip().lower()
        except EOFError:
            return Decision(False, "Refused: no approver attached to this session.")
        if answer in ("y", "yes"):
            return Decision(True, "Approved by operator.")
        return Decision(False, "Refused by operator.")
