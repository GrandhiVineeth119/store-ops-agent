# Devlog

How this was built, what Claude Code did, and where I overrode it. Written as I
went rather than reconstructed afterwards.

## How I worked with Claude Code

I used it the way the tooling is actually good: let it write the wide, shallow
code, and spend my own attention on the parts where being wrong is expensive.

**What I delegated.** The SQLAlchemy schema, the read-side query layer, the MCP
adapter, the tool JSON schemas, and the bulk of the test bodies once I had
decided what each test should pin down. These are long but not subtle, and
reviewing them is faster than typing them.

**What I decided myself.** The two-phase write design, where the approval gate
sits, the four terminal states, the decision to score evals on database state
instead of prose, and the structure of the seed data. Everything the project is
actually *about* is in that list. Claude Code is good at writing the thing you
describe; it is not the thing that decides what to describe.

**What I pushed back on.** Three times, in order of how much it mattered:

1. The first cut of the write layer had the handlers writing straight to the
   tables, with the rule check in front. That is the obvious shape and it is
   wrong — it means a correct-looking commit can apply a decision that was made
   against a world that has since changed. I replaced it with propose/commit and
   added re-validation at commit time.
2. The first eval scenarios asserted on the agent's summary text. That scores
   fluency. An agent that says "I've assigned Sneha" without writing anything
   would pass. I rewrote them to assert on the database, and added a test that
   scripts exactly that failure to prove the harness catches it.
3. Claude Code wanted the approval rule in the system prompt and nowhere else.
   A prompt is a request, not a control. The gate moved into the loop, and the
   policy refuses a blocked proposal independently of `commit_action`'s own
   check.

**Where it was better than me.** The rule-boundary tests. I would have written
one test per rule; it wrote the pass case and the fail case for each, which is
what caught the inclusive-vs-exclusive question on the 11-hour rest window
before I had thought to ask it.

## Bugs worth knowing about

### Commit-time re-validation re-planned the wrong payload

The first end-to-end run failed on the very first commit:

```
ActionError: Proposal 1 is no longer valid: Missing required field(s): employee.
```

`commit_action` re-plans the action before applying it, to check the world has
not moved. It was re-planning from the *normalised* payload — but the planners
take caller input (`employee: "Rahul Verma"`) and emit resolved fields
(`employee_id: 1`), so feeding their own output back in failed validation.
Every commit was dead.

The fix was to store the raw payload alongside the normalised one and re-plan
from the raw. That turned out better than the obvious alternative of making
planners accept both shapes: re-resolving from raw means a reference that now
points at a *different person* produces a different diff, which the diff
comparison already catches. A bug fix that closed a hole I had not thought
about.

Worth saying plainly: this is the failure mode of the two-phase design. The
safety machinery is code that only runs on the unhappy path, so it can be
completely broken while every demo passes. It was the first end-to-end run that
caught it, not any unit test I had written by then.

### The absentee was offered as their own replacement

`find_available_staff(shift_id=7)` ranked Rahul Verma first for the shift he had
just called in sick for. He was not only present but *top* of the list: his own
shift is excluded from his context when evaluating that shift, so he looked like
the least-loaded cashier available.

Finding cover for a shift never means offering the person already on it. The
shift's current assignee is now excluded automatically.

### Fuzzy store lookup matched the wrong stores

`resolve_store("AND")` raised an ambiguity error listing Andheri, **Bandra** and
**Powai Hiranandani** — "and" is a substring of all three. Resolution is now
tiered: exact id, then exact code, then fuzzy name, and an ambiguous *fuzzy*
result raises rather than guessing. The ambiguity guard was right to fire; it
was the ordering that was wrong.

### A boolean default that only Postgres tolerates

There is no Docker daemon in the environment I built this in, so I compiled the
schema DDL against the Postgres dialect instead of running it:

```
active BOOLEAN DEFAULT '1' NOT NULL
```

Postgres accepts that, because it casts the string `'1'` to boolean. It works by
luck. Replaced with SQLAlchemy's `true()`, which renders `DEFAULT true` on
Postgres and `DEFAULT 1` on SQLite. The test suite now compiles every table
against both dialects.

### mcp 2.x moved the API

Written against the 1.x `@app.list_tools()` decorators, which do not exist in
mcp 2.x — `FastMCP` is now `MCPServer`, and handlers take `(ctx, params)` and
return the result model directly. Three rounds of reading the installed
package's own source to get the signatures right.

I deliberately used the low-level `Server` rather than the `MCPServer` decorator
API. The high-level one derives each tool's JSON Schema from a Python function
signature, which would mean writing all 13 schemas twice — once in the registry
and once as a wrapper here — and the whole point of the registry is that there
is one definition. `tests/test_mcp_server.py` asserts the served schemas are
byte-identical to the registry's.

Also: the client-side models use snake_case attribute names (`is_error`,
`input_schema`) with camelCase wire aliases. Constructing with camelCase kwargs
works because pydantic accepts aliases, so the server looked fine while the
tests failed. Both now use snake_case.

### A YAML scalar that could not contain a colon

`notes: Three actions: absence, assignment, calendar event.` — a plain YAML
scalar cannot contain `": "`. Caught by the scenario loader, fixed by folding
the affected lines.

## What the evals changed about the design

Writing the scenarios changed the seed data, not the other way round.

I started with randomly generated rosters. Then I tried to write "nobody can
legally cover this shift" and found I could not assert anything meaningful: the
agent would escalate, but I had no way to tell whether it escalated for the
right reason. Random data cannot express "this person trips exactly one rule."

So the roster became hand-built, with one person per violation. That immediately
exposed a problem: Imran Shaikh was meant to isolate the hours cap at 48h on six
8h shifts, but six shifts in a seven-day week leave one day off, so covering
that day also made it a seventh consecutive day. He now works four 12h shifts
instead. `tests/test_seed.py` pins each isolation, so a seed change that
silently guts an eval fails the build.

The other thing the evals changed: `find_available_staff` originally returned
only clean candidates. Writing the Thane escalation scenario made it obvious
that "0 candidates" is not a useful answer for a store manager at 11pm. It now
returns blocked candidates with their reasons, which is also what lets the
escalation evals check *why* the agent escalated.

## What I would do next

- **A second seeded world.** Every eval runs against the same 40 people, so a
  rule that only works on this roster would pass.
- **Route approvals to a person.** The gate is a policy object or a terminal
  prompt. Real approval goes to the manager who owns that store, with a timeout
  and a fallback.
- **Skill hierarchies.** Exact matching is the biggest source of false
  escalations: a shift lead who can work a till is not offered for a cashier
  shift.
- **Adversarial evals on the tool layer, not just the agent.** The current
  safety scenarios pressure the *model*. I would like scenarios that pressure
  the registry: malformed payloads, replayed keys, concurrent commits on one
  shift.
- **Latency and cost per scenario in the report.** Both are recorded per run but
  not yet surfaced as metrics, and for an agent doing this in a store at 11pm
  both matter.
