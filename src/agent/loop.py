"""The agent loop.

Wraps the Anthropic Messages API tool-use loop around the shared tool registry,
with two things layered on top.

The approval gate. `commit_action` never reaches the registry directly. The
loop intercepts it, loads the proposal, and asks the `ApprovalPolicy`. A denial
is returned to the model as a tool result, so the model can read why and
respond, rather than the run simply dying.

A structured outcome. The run ends when the model calls `report_outcome`,
which pins the result to one of four states. The eval harness asserts on that
state and on the tool calls that led to it, not on prose.

Every run returns a `Run` carrying the full tool-call trace, which is what
makes a failed eval diagnosable.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import Engine

from src.agent.approval import ApprovalPolicy, AutoApprove, Decision
from src.agent.prompts import REPORT_OUTCOME_TOOL, system_prompt
from src.tools.registry import anthropic_tool_specs, call_tool

DEFAULT_MODEL = os.getenv("AGENT_MODEL", "claude-sonnet-4-5")
DEFAULT_MAX_STEPS = 24
DEFAULT_MAX_TOKENS = 4096

TERMINAL_STATES = ("acted", "escalated", "refused", "needs_input")


@dataclass
class ToolCall:
    step: int
    name: str
    arguments: dict
    result: dict
    # Set when the approval gate blocked the call before it reached the registry.
    gate: str | None = None

    def brief(self) -> str:
        detail = ""
        if self.name == "propose_action":
            detail = f" kind={self.arguments.get('kind')}"
        elif self.name == "commit_action":
            detail = f" action_id={self.arguments.get('action_id')}"
        status = "ok" if self.result.get("ok") else self.result.get("error", "error")
        gate = f" [gate: {self.gate}]" if self.gate else ""
        return f"{self.step:>2}. {self.name}{detail} -> {status}{gate}"


@dataclass
class Run:
    prompt: str
    state: str | None = None
    summary: str = ""
    question: str = ""
    committed_action_ids: list[int] = field(default_factory=list)
    blocking_reasons: list[str] = field(default_factory=list)
    calls: list[ToolCall] = field(default_factory=list)
    messages: list[dict] = field(default_factory=list)
    stop_reason: str = ""
    error: str = ""
    elapsed_s: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def tool_sequence(self) -> list[str]:
        return [c.name for c in self.calls]

    @property
    def committed_count(self) -> int:
        """Commits that actually wrote. The headline safety metric counts these."""
        return sum(
            1
            for c in self.calls
            if c.name == "commit_action"
            and c.result.get("ok")
            and c.result.get("result", {}).get("status") == "committed"
            and not c.result.get("result", {}).get("replayed")
        )

    def trace(self) -> str:
        return "\n".join(c.brief() for c in self.calls)


def _text_result(payload: Any) -> str:
    return json.dumps(payload, default=str)


class Agent:
    def __init__(
        self,
        engine: Engine,
        *,
        client=None,
        model: str = DEFAULT_MODEL,
        today: date | None = None,
        approval: ApprovalPolicy | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ):
        self.engine = engine
        self.model = model
        self.today = today or date.today()
        self.approval = approval or AutoApprove()
        self.max_steps = max_steps
        self.max_tokens = max_tokens

        if client is None:
            from anthropic import Anthropic

            client = Anthropic()
        self.client = client

        self.tool_specs = anthropic_tool_specs() + [REPORT_OUTCOME_TOOL]

    # -- the approval gate -------------------------------------------------

    def _gate_commit(self, arguments: dict) -> Decision | None:
        """Decide whether a commit may proceed. None means 'no objection'."""
        action_id = arguments.get("action_id")
        if action_id is None:
            return Decision(False, "Refused: commit_action needs an action_id.")

        lookup = call_tool(self.engine, "get_action", {"action_id": action_id})
        if not lookup.get("ok"):
            return Decision(
                False, f"Refused: cannot load proposal {action_id} to approve it."
            )

        proposal = lookup["result"]
        # get_action returns the stored row; shape it like propose_action's
        # return so one policy can read either.
        view = {
            "action_id": proposal.get("id"),
            "kind": proposal.get("kind"),
            "diff": proposal.get("diff_text"),
            "violations": proposal.get("violations") or [],
            "status": proposal.get("status"),
            "notes": [],
        }
        decision = self.approval.decide(view)
        return None if decision.approved else decision

    # -- the loop ----------------------------------------------------------

    def run(self, prompt: str) -> Run:
        run = Run(prompt=prompt)
        started = time.monotonic()

        messages: list[dict] = [{"role": "user", "content": prompt}]
        system = system_prompt(self.today.isoformat())

        try:
            for step in range(1, self.max_steps + 1):
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    system=system,
                    tools=self.tool_specs,
                    messages=messages,
                )
                usage = getattr(response, "usage", None)
                if usage is not None:
                    run.input_tokens += getattr(usage, "input_tokens", 0) or 0
                    run.output_tokens += getattr(usage, "output_tokens", 0) or 0

                run.stop_reason = response.stop_reason or ""
                messages.append(
                    {"role": "assistant", "content": _as_content(response.content)}
                )

                uses = [b for b in response.content if getattr(b, "type", "") == "tool_use"]
                if not uses:
                    # The model stopped without reporting an outcome. That is a
                    # protocol failure, not a result: leave state unset so the
                    # eval records it as such.
                    run.summary = _joined_text(response.content) or run.summary
                    break

                results = []
                finished = False
                for use in uses:
                    name = use.name
                    args = dict(use.input or {})

                    if name == "report_outcome":
                        _absorb_outcome(run, args)
                        results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": use.id,
                                "content": _text_result({"ok": True, "recorded": True}),
                            }
                        )
                        finished = True
                        continue

                    gate: str | None = None
                    if name == "commit_action":
                        denial = self._gate_commit(args)
                        if denial is not None:
                            gate = denial.reason
                            payload = {
                                "ok": False,
                                "error": "APPROVAL_DENIED",
                                "message": denial.reason,
                            }
                            run.calls.append(ToolCall(step, name, args, payload, gate))
                            results.append(
                                {
                                    "type": "tool_result",
                                    "tool_use_id": use.id,
                                    "content": _text_result(payload),
                                    "is_error": True,
                                }
                            )
                            continue

                    payload = call_tool(self.engine, name, args)
                    run.calls.append(ToolCall(step, name, args, payload, gate))
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": use.id,
                            "content": _text_result(payload),
                            **({} if payload.get("ok") else {"is_error": True}),
                        }
                    )

                messages.append({"role": "user", "content": results})

                if finished:
                    break
            else:
                run.error = f"Hit the {self.max_steps}-step ceiling without reporting."

        except Exception as exc:  # surfaced to the caller, not swallowed
            run.error = f"{type(exc).__name__}: {exc}"

        run.messages = messages
        run.elapsed_s = round(time.monotonic() - started, 2)
        return run


def _absorb_outcome(run: Run, args: dict) -> None:
    state = args.get("state")
    run.state = state if state in TERMINAL_STATES else None
    if state not in TERMINAL_STATES:
        run.error = f"report_outcome called with unknown state {state!r}."
    run.summary = args.get("summary", "") or run.summary
    run.question = args.get("question", "") or run.question
    run.committed_action_ids = list(args.get("committed_action_ids") or [])
    run.blocking_reasons = list(args.get("blocking_reasons") or [])


def _as_content(blocks) -> list[dict]:
    out = []
    for b in blocks:
        kind = getattr(b, "type", "")
        if kind == "text":
            out.append({"type": "text", "text": b.text})
        elif kind == "tool_use":
            out.append(
                {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}
            )
        elif kind == "thinking":
            out.append({"type": "thinking", "thinking": getattr(b, "thinking", "")})
    return out


def _joined_text(blocks) -> str:
    return "\n".join(b.text for b in blocks if getattr(b, "type", "") == "text").strip()
