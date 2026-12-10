"""MCP server tests: the registry is served faithfully over the protocol."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from src.tools.registry import TOOLS

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def mcp_session(tmp_path_factory):
    """Start the server as a subprocess over real stdio and seed its database."""
    from src.db.seed import seed
    from src.db.session import get_engine

    db_path = tmp_path_factory.mktemp("mcp") / "store.db"
    url = f"sqlite:///{db_path}"
    seed(get_engine(url, fresh=True))

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def _collect():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "src.mcp_server.server"],
            env=dict(os.environ, DATABASE_URL=url, PYTHONPATH=str(ROOT)),
            cwd=str(ROOT),
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                listed = await session.list_tools()
                calls = {}
                calls["rules"] = await session.call_tool("get_rules", {})
                calls["schedule"] = await session.call_tool(
                    "get_schedule",
                    {"store": "AND", "date_from": "2027-01-05", "date_to": "2027-01-05"},
                )
                calls["candidates"] = await session.call_tool(
                    "find_available_staff",
                    {"store": "AND", "shift_date": "2027-01-05",
                     "start_time": "07:00", "end_time": "15:00",
                     "required_skill": "cashier"},
                )
                calls["missing"] = await session.call_tool("get_shift", {"shift_id": 999999})
                calls["unknown"] = await session.call_tool("nope", {})
                return listed, calls

    return asyncio.run(_collect())


def _payload(result):
    return json.loads(result.content[0].text)


def test_every_registry_tool_is_advertised(mcp_session):
    listed, _ = mcp_session
    assert {t.name for t in listed.tools} == {t.name for t in TOOLS}


def test_schemas_are_served_verbatim_from_the_registry(mcp_session):
    """Guards the one-definition-two-transports property."""
    listed, _ = mcp_session
    served = {t.name: t.input_schema for t in listed.tools}
    for tool in TOOLS:
        assert served[tool.name] == tool.input_schema


def test_read_tools_are_annotated_read_only(mcp_session):
    listed, _ = mcp_session
    by_name = {t.name: t for t in listed.tools}
    assert by_name["get_schedule"].annotations.read_only_hint is True
    assert by_name["commit_action"].annotations.read_only_hint is False


def test_reads_return_data(mcp_session):
    _, calls = mcp_session
    assert _payload(calls["rules"])["result"]["statutory_weekly_hours_cap"] == 48
    assert _payload(calls["schedule"])["result"]["count"] == 5


def test_candidate_search_works_over_the_protocol(mcp_session):
    _, calls = mcp_session
    result = _payload(calls["candidates"])["result"]
    names = [c["employee_name"] for c in result["candidates"] if c["clean"]]
    assert "Sneha Iyer" in names


def test_tool_errors_come_back_as_data_with_is_error_set(mcp_session):
    """The session must survive a bad call so the caller can self-correct."""
    _, calls = mcp_session
    assert calls["missing"].is_error is True
    assert _payload(calls["missing"])["error"] == "NOT_FOUND"


def test_unknown_tool_is_reported_not_fatal(mcp_session):
    _, calls = mcp_session
    assert _payload(calls["unknown"])["error"] == "UNKNOWN_TOOL"
