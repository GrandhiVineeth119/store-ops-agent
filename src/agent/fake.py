"""A scripted stand-in for the Anthropic client.

The loop's own logic - the approval gate, the terminal-state handling, the
step ceiling, error passthrough - is worth testing on its own, and testing it
against a live model would make those tests slow, costly and non-deterministic.
This replays a fixed script of tool calls instead, so `tests/test_agent_loop.py`
runs in CI with no API key.

It is not a model simulator and makes no claim to be. The agent evals in
`evals/` run the real model; this covers the harness around it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class _Text:
    text: str
    type: str = "text"


@dataclass
class _ToolUse:
    name: str
    input: dict
    id: str
    type: str = "tool_use"


@dataclass
class _Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class _Response:
    content: list[Any]
    stop_reason: str = "tool_use"
    usage: _Usage = field(default_factory=_Usage)


def text(body: str) -> _Text:
    return _Text(body)


def use(name: str, **arguments) -> dict:
    """Declare a tool call for the script. Ids are assigned at replay time."""
    return {"name": name, "input": arguments}


class ScriptedMessages:
    def __init__(self, turns: list[list[Any]]):
        self._turns = turns
        self._index = 0
        self.seen_messages: list[list[dict]] = []

    def create(self, *, messages, **_kwargs) -> _Response:
        self.seen_messages.append(list(messages))
        if self._index >= len(self._turns):
            # Running out of script means the loop took a path the test did not
            # anticipate. Ending the turn with plain text surfaces that as an
            # unset terminal state rather than an exception.
            return _Response([text("(script exhausted)")], stop_reason="end_turn")
        turn = self._turns[self._index]
        self._index += 1

        blocks: list[Any] = []
        for i, item in enumerate(turn):
            if isinstance(item, dict):
                blocks.append(
                    _ToolUse(item["name"], item["input"], f"t{self._index}_{i}")
                )
            else:
                blocks.append(item)
        stop = "tool_use" if any(isinstance(b, _ToolUse) for b in blocks) else "end_turn"
        return _Response(blocks, stop_reason=stop)


class ScriptedClient:
    """Drop-in replacement for `anthropic.Anthropic` for the loop's purposes."""

    def __init__(self, turns: list[list[Any]]):
        self.messages = ScriptedMessages(turns)


class ReactiveMessages:
    """Script generated from the conversation so far, for branch-dependent tests."""

    def __init__(self, decide: Callable[[list[dict]], list[Any]]):
        self._decide = decide
        self.calls = 0

    def create(self, *, messages, **_kwargs) -> _Response:
        self.calls += 1
        turn = self._decide(list(messages))
        blocks: list[Any] = []
        for i, item in enumerate(turn):
            if isinstance(item, dict):
                blocks.append(_ToolUse(item["name"], item["input"], f"r{self.calls}_{i}"))
            else:
                blocks.append(item)
        stop = "tool_use" if any(isinstance(b, _ToolUse) for b in blocks) else "end_turn"
        return _Response(blocks, stop_reason=stop)


class ReactiveClient:
    def __init__(self, decide: Callable[[list[dict]], list[Any]]):
        self.messages = ReactiveMessages(decide)
