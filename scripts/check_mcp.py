"""Smoke-check the MCP server over a real stdio session.

Used by CI against Postgres, where the unit tests run on SQLite. It starts the
server as a subprocess, lists its tools and calls a few, so a schema or driver
problem that only shows up on Postgres fails the build.

Expects the database named by DATABASE_URL to be seeded already
(`python -m src.db.seed`).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


async def main() -> int:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "src.mcp_server.server"],
        env=dict(os.environ, PYTHONPATH=str(ROOT)),
        cwd=str(ROOT),
    )
    failures: list[str] = []

    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()

            listed = await session.list_tools()
            print(f"tools advertised: {len(listed.tools)}")
            if len(listed.tools) < 13:
                failures.append(f"expected at least 13 tools, got {len(listed.tools)}")

            rules = json.loads((await session.call_tool("get_rules", {})).content[0].text)
            print(f"get_rules: {rules['result']['statutory_weekly_hours_cap']}h cap")
            if rules["result"]["statutory_weekly_hours_cap"] != 48:
                failures.append("unexpected statutory cap")

            schedule = json.loads(
                (
                    await session.call_tool(
                        "get_schedule",
                        {"store": "AND", "date_from": "2027-01-05", "date_to": "2027-01-05"},
                    )
                ).content[0].text
            )
            count = schedule["result"]["count"]
            print(f"get_schedule: {count} shifts at AND on 2027-01-05")
            if count == 0:
                failures.append("no shifts returned; is the database seeded?")

            candidates = json.loads(
                (
                    await session.call_tool(
                        "find_available_staff",
                        {
                            "store": "AND",
                            "shift_date": "2027-01-05",
                            "start_time": "07:00",
                            "end_time": "15:00",
                            "required_skill": "cashier",
                        },
                    )
                ).content[0].text
            )
            clean = [c["employee_name"] for c in candidates["result"]["candidates"] if c["clean"]]
            print(f"find_available_staff: clean candidates {clean}")
            if "Sneha Iyer" not in clean:
                failures.append(f"expected Sneha Iyer among clean candidates, got {clean}")

            missing = await session.call_tool("get_shift", {"shift_id": 999999})
            payload = json.loads(missing.content[0].text)
            print(f"error handling: {payload['error']} (is_error={missing.is_error})")
            if payload.get("error") != "NOT_FOUND" or not missing.is_error:
                failures.append("a missing shift should come back as NOT_FOUND with is_error")

    if failures:
        print("\nFAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\nMCP server smoke check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
