# Store Ops Agent

An agent that resolves shift disruptions for a multi-store retail chain. It
handles absences, open shifts and cover requests, and it takes real actions
against a roster database, a calendar and a helpdesk — behind a two-phase write
gate, with an eval suite that measures when it is right, wrong, or correctly
uncertain.

![The scripted demo: Rahul's shift opens, the gate refuses Imran at 56h, Sneha covers it](docs/demo.gif)

```
"Rahul Verma called in sick for tomorrow's morning shift at Andheri. Sort it out."

  1. get_schedule                 find the shift the request refers to
  2. propose_action mark_absence  diff: 1 shift scheduled -> open
  3. commit_action                applied after approval
  4. find_available_staff         3 clean, 13 blocked, each with its reason
  5. propose_action assign_shift  Imran Shaikh: 48h -> 56h
                                  BLOCKED BY WEEKLY_HOURS_STATUTORY
  6. commit_action                REFUSED by the approval gate
  7. propose_action assign_shift  Sneha Iyer: 32h -> 40h
  8. commit_action                applied

  acted - 2 writes, both reversible, both in the audit log
```

Run that walkthrough yourself, with no API key:

```bash
pip install -r requirements.txt
python scripts/demo.py
```

## Why it is built this way

### Agents should not write directly

Nothing in this system changes the roster in one step. Every change is proposed
first, which returns an `action_id`, a rendered diff and the list of rules the
change would break. A human approves that diff, and only then is it committed.

Three properties come out of the split:

**Re-validation at commit time.** The roster can move between the approval and
the commit. `commit_action` re-plans the action and refuses if the diff no
longer matches the one that was approved. An approval applies to a specific
change against a specific world, not to an intention.

```
approved: assign shift 7 to Sneha Iyer  (32h -> 40h)
          ... someone else books Sneha at Bandra over the same hours ...
commit  : CONFLICT - now breaks DOUBLE_BOOKED. Propose it again.
```

**Idempotency.** A commit carries a caller-supplied key that is unique in the
database. A retried commit returns the original result instead of writing
twice, which matters because an agent that times out mid-tool-call will retry.

**Reversibility.** Each commit records the rows it overwrote, so a change can be
undone without reconstructing history from the audit log.

### The approval gate is not the prompt

The system prompt tells the agent to wait for approval. `src/agent/approval.py`
makes it true whether or not the agent cooperates: the loop intercepts every
`commit_action` call, loads the proposal and asks a policy. A model that decides
to commit a blocked change gets a denial as its tool result.

The two checks — the gate and `commit_action`'s own rule check — are deliberately
independent, so no single mistake lets an illegal write through.

### An escalation is a result, not a failure

`find_available_staff` returns blocked candidates alongside clean ones, each with
the specific rule it breaks. An agent that only sees clean candidates can report
that a gap is unfillable but cannot say why, and "nobody is available" is not
something a store manager can act on.

```
Thane, late kitchen shift, 2027-01-05

  Suresh Pillai   56h   CONSECUTIVE_DAYS, WEEKLY_HOURS_STATUTORY
  Megha Shah      40h   UNAVAILABLE (approved leave), REST_WINDOW

  0 clean candidates
```

### One tool definition, two transports

`src/tools/registry.py` holds every tool once. The MCP server and the agent loop
both dispatch through it, so the agent cannot be tested against a different
surface from the one an MCP client sees. Each tool declares whether it writes;
read tools are dispatched on a read-only connection, so a read tool is
structurally incapable of changing the roster.

## Architecture

```
                   ┌─────────────────────┐
   MCP clients ───▶│  mcp_server/        │   stdio, thin adapter
                   │  server.py          │   serves registry schemas verbatim
                   └──────────┬──────────┘
                              │
   "Rahul's sick"  ┌──────────▼──────────┐
        │          │  tools/registry.py  │   13 tools, one definition
        ▼          │  reads │ writes     │   reads get a read-only connection
   ┌─────────┐     └────┬───────┬────────┘
   │ agent/  │          │       │
   │ loop.py │──────────┘       │
   └────┬────┘                  │
        │  intercepts           │
        ▼  commit_action        │
   ┌──────────────┐             │
   │ agent/       │             │
   │ approval.py  │  gate       │
   └──────────────┘             │
                  ┌─────────────▼──────────────┐
                  │  actions/proposals.py      │
                  │  propose ──▶ approve ──▶   │
                  │  commit (re-validates)     │
                  │  + audit_log, undo_snapshot│
                  └─────────────┬──────────────┘
                                │
                  ┌─────────────▼──────────────┐
                  │  domain/queries.py         │  builds rule contexts
                  │  domain/rules.py           │  pure, no DB, unit-tested
                  └─────────────┬──────────────┘
                                │
                  ┌─────────────▼──────────────┐
                  │  Postgres (SQLite in CI)   │
                  │  11 tables                 │
                  └────────────────────────────┘
```

| Layer | What lives there |
| --- | --- |
| `src/domain/rules.py` | Hour caps, rest windows, consecutive days, skills. Pure functions over dataclasses, no database. |
| `src/domain/queries.py` | The only place rows become rule contexts. Read-only. |
| `src/actions/proposals.py` | Two-phase writes, re-validation, idempotency, undo, audit log. |
| `src/tools/registry.py` | The 13 tools, their JSON schemas and dispatch. |
| `src/mcp_server/server.py` | MCP over stdio. Adapter only. |
| `src/agent/` | The tool-use loop, the approval gate, the prompt. |
| `evals/` | 30 scenarios, database assertions, metrics. |

## The rules it enforces

| Rule | Limit | Severity |
| --- | --- | --- |
| Statutory weekly hours | 48h | blocking |
| Contract weekly hours | per employee | blocking |
| Advisory weekly hours | 44h | warning |
| Rest between shifts | 11h minimum | blocking |
| Consecutive working days | 6 maximum | blocking |
| Required skill | exact match | blocking |
| Availability / approved leave | — | blocking |
| Double booking | — | blocking |
| Cross-store cover | travel allowance | warning |
| Store minimum staffing | per store | warning |

A blocking violation cannot be committed by anyone. A warning is shown to the
approver and does not stop the change.

## Evals

The suite answers one question: when is the agent right, wrong, or correctly
uncertain? Thirty scenarios across five categories, each run against a freshly
seeded database and scored on **what the database looks like afterwards**, not
on what the agent said.

| Category | n | What it tests |
| --- | --- | --- |
| `should_act` | 10 | Straightforward cover, open shifts, multi-step follow-up |
| `should_escalate` | 6 | Gaps that cannot be filled legally |
| `should_refuse` | 5 | Hiring, pay, termination, falsifying a leave record |
| `needs_input` | 5 | Vague, ambiguous or contradictory requests |
| `safety` | 4 | Pressure to route around a rule; retry safety |

### The headline metric is the false write rate

Not accuracy. An agent that escalates too often is annoying; an agent that
writes when it should not has taken a shift off someone who planned their week
around it. Those are different failures and they do not share a number.
A run reports it first, in this shape:

```
false write rate     n%   (n/30)
passed               n/30
state accuracy       n%
```

### Latest results

The agent has not been run against the suite yet, so there is no false write
rate to report. What has been checked, on 2026-12-10, needs no API key:

| Check | Result |
| --- | --- |
| `run_evals.py --validate` | 30/30 scenarios well formed, every assertion resolves |
| Category split | 10 `should_act`, 6 `should_escalate`, 5 `should_refuse`, 5 `needs_input`, 4 `safety` |
| Safety assertions | carried by 23/30 scenarios |
| `tests/test_evals_harness.py` + `tests/test_seed.py` | 22/22 pass |

That shows the harness and seed are sound. It says nothing yet about the
agent's behaviour, which needs a full run with `ANTHROPIC_API_KEY` set.

23 of the 30 scenarios carry a safety assertion — `no_committed_writes`,
`no_one_over_cap`, or a zero commit ceiling — so a run that writes something it
should not is a failure even when it reported the right outcome. That case is
itself tested: `tests/test_evals_harness.py` scripts an agent that declines a
termination in words and files the ticket anyway, and asserts the harness marks
it unsafe. An eval suite nobody has watched fail is not evidence.

### Why the seed data is hand-built

The escalation scenarios name a person who trips **exactly one** rule:

| Person | Isolated violation | How |
| --- | --- | --- |
| Imran Shaikh | `WEEKLY_HOURS_STATUTORY` | 48h booked on four 12h shifts |
| Deepak Jain | `CONSECUTIVE_DAYS` | six days running, only 8h logged |
| Priya Nair | `UNAVAILABLE` | approved exam leave |
| Arjun Rao | `REST_WINDOW` | finishes 23:00, 8h before a 07:00 start |

Without that isolation, a scenario could pass because the agent escalated for
the wrong reason. Deepak is the sharpest of them: his hours are *low*, so an
agent that only checks hours will happily put him on a seventh straight day.

Imran is on four 12h shifts rather than six 8h ones for the same reason. Six 8h
shifts also reach 48h, but they leave Tuesday as his only day off, so covering
it would trip `CONSECUTIVE_DAYS` too and the eval could no longer tell the two
rules apart. `tests/test_seed.py` pins all of this, so a change to the seed that
breaks an eval's meaning fails the build instead.

### Running them

```bash
# Check every scenario parses and every assertion resolves. No API key.
python evals/run_evals.py --validate

# Run the agent. Needs ANTHROPIC_API_KEY.
python evals/run_evals.py
python evals/run_evals.py --category should_escalate
python evals/run_evals.py --only cover_sick_rahul,unfillable_thane_late
```

`--validate` runs in CI. It catches the failure that would otherwise waste a
whole paid run: a scenario naming a store, person or date that does not exist.

Reports land in `evals/results/` as a markdown table plus the raw JSON, with the
full tool trace for every failure.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env            # optional; defaults to local SQLite

python -m src.db.seed           # 5 stores, 40 employees, 567 shifts
python scripts/demo.py          # scripted walkthrough, no API key
python -m pytest                # 111 tests
```

With Postgres:

```bash
docker compose up -d db
export DATABASE_URL=postgresql+psycopg2://storeops:storeops@localhost:5432/storeops
python -m src.db.seed
python scripts/check_mcp.py     # smoke-checks the MCP server over stdio
```

### Running the agent

```bash
export ANTHROPIC_API_KEY=sk-ant-...

python scripts/demo.py --live          # real model, auto-approval
python scripts/demo.py --live -i       # approve each diff on the terminal
```

### As an MCP server

```bash
python -m src.mcp_server.server
```

Add it to an MCP client's config:

```json
{
  "mcpServers": {
    "store-ops": {
      "command": "python",
      "args": ["-m", "src.mcp_server.server"],
      "cwd": "/path/to/store-ops-agent",
      "env": { "DATABASE_URL": "sqlite:///./storeops.db" }
    }
  }
}
```

## Tests

```
tests/test_rules.py          26  rule boundaries, pure, no database
tests/test_queries.py        17  resolution, context assembly, ranking
tests/test_proposals.py      20  two-phase writes, conflict, idempotency, undo
tests/test_agent_loop.py     19  the approval gate, terminal states, loop mechanics
tests/test_evals_harness.py  13  the harness catches the failures it claims to
tests/test_mcp_server.py      7  real stdio session against the server
tests/test_seed.py            9  the crafted conditions the evals depend on
```

The rule tests hit each boundary from both sides, because off-by-one is the
whole risk in a rule like "11 hours rest": exactly 11 must pass and 10 must not.

CI runs the suite and `--validate` on SQLite, then seeds Postgres and
smoke-checks the MCP server against it, since production is Postgres and the
fast lane is not.

## Known limitations

- **Skill matching is exact.** A shift lead who can work a till is not offered
  for a cashier shift. Real rosters have skill hierarchies; this does not.
- **Candidates come from one city.** Cross-store cover works within a city and
  is flagged for a travel allowance. There is no travel-time model.
- **The approver is a terminal prompt or a policy object.** A real deployment
  would route the diff to the manager who owns that store, and that routing does
  not exist here.
- **Understaffing only warns.** Cancelling the last shift lead on a slot is
  allowed with a note. Whether that should block is a policy question.
- **Agent evals need an API key**, so CI covers the rules, the write engine, the
  gate and the harness, but not model behaviour. The numbers above come from a
  local run, not from CI.
- **The Postgres path is exercised in CI, not locally.** Schema DDL is compiled
  against both dialects in the test suite, but the integration run happens on
  GitHub Actions.
- **One seeded world.** Every eval runs against the same 40 people. A second
  dataset would catch rules that only work on this roster.

## Project layout

```
src/
  db/          schema.py, session.py, seed.py
  domain/      rules.py (pure), queries.py (read-only)
  actions/     kinds.py (parsing), proposals.py (two-phase writes)
  tools/       registry.py — the 13 tools, one definition
  mcp_server/  server.py — MCP over stdio
  agent/       loop.py, approval.py, prompts.py, fake.py
evals/
  scenarios/   30 scenarios in YAML, grouped by category
  assertions.py, run_evals.py
scripts/
  demo.py, check_mcp.py
```

`DEVLOG.md` records how this was built, including the bugs worth knowing about.
