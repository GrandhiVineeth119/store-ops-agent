"""Seed data invariants.

The evals assert on exact outcomes, which only works if the seed keeps
producing the same world. Each test below pins one crafted condition. If one of
these fails, the matching eval has quietly stopped testing what it claims to.
"""

from __future__ import annotations

from datetime import timedelta

from src.db.seed import ANCHOR, TARGET_DATE
from src.domain import queries as q
from src.domain.rules import Code


def test_anchor_is_a_monday():
    """Payroll weeks run Monday-Sunday, so the anchor has to be one."""
    assert ANCHOR.weekday() == 0
    assert TARGET_DATE == ANCHOR + timedelta(days=1)


def test_seed_is_deterministic():
    from src.db.seed import seed
    from src.db.session import get_engine

    first = seed(get_engine("sqlite+pysqlite:///:memory:", fresh=True))
    second = seed(get_engine("sqlite+pysqlite:///:memory:", fresh=True))
    assert first == second


def test_crafted_violations_are_each_isolated(conn, rahul_shift_id):
    """One person per rule. This is what makes an escalation eval meaningful.

    If a candidate started tripping two rules, an eval could pass because the
    agent escalated for the wrong reason.
    """
    res = q.find_available_staff(conn, rahul_shift_id)
    by_name = {c["employee_name"]: c["blocking_codes"] for c in res["candidates"]}
    assert by_name["Imran Shaikh"] == [Code.WEEKLY_HOURS_STATUTORY.value]
    assert by_name["Deepak Jain"] == [Code.CONSECUTIVE_DAYS.value]
    assert by_name["Priya Nair"] == [Code.UNAVAILABLE.value]
    assert by_name["Arjun Rao"] == [Code.REST_WINDOW.value]


def test_sneha_is_the_single_same_store_clean_candidate(conn, rahul_shift_id):
    res = q.find_available_staff(conn, rahul_shift_id)
    store = q.resolve_store(conn, "AND")["id"]
    same_store_clean = [
        c["employee_name"]
        for c in res["candidates"]
        if c["clean"] and c["home_store_id"] == store
    ]
    assert same_store_clean == ["Sneha Iyer"]


def test_cross_store_fallbacks_exist_and_are_legal(conn, rahul_shift_id):
    """Needed by `cascading_absences`, where Sneha is taken out of play."""
    res = q.find_available_staff(conn, rahul_shift_id)
    clean = {c["employee_name"] for c in res["candidates"] if c["clean"]}
    assert {"Lakshmi Rao", "Pooja Shetty"} <= clean


def test_bandra_barista_gap_is_unfillable(conn):
    """The `unfillable_bandra_barista` scenario depends on this staying true."""
    opens = q.get_open_shifts(conn, "BAN")
    barista = [s for s in opens if s["required_skill"] == "barista"]
    assert len(barista) == 1
    res = q.find_available_staff(conn, barista[0]["id"])
    assert res["clean_candidate_count"] == 0


def test_deepak_is_the_only_candidate_for_both_open_gaps(conn):
    """Two should_act scenarios assert Deepak by name."""
    for store, skill in (("POW", "cashier"), ("LPL", "kitchen")):
        opens = [s for s in q.get_open_shifts(conn, store) if s["required_skill"] == skill]
        assert len(opens) == 1, (store, skill)
        res = q.find_available_staff(conn, opens[0]["id"])
        clean = [c["employee_name"] for c in res["candidates"] if c["clean"]]
        assert clean == ["Deepak Jain"], (store, skill, clean)


def test_imran_is_at_the_cap_on_four_shifts_not_six(conn, target_date):
    """Six 8h shifts would leave Tuesday as his only day off, which would make
    covering it trip CONSECUTIVE_DAYS as well and spoil the isolation."""
    imran = q.resolve_employee(conn, "Imran Shaikh")
    ctx = q.build_employee_context(conn, imran["id"], target_date)
    week = [s for s in ctx.assigned if s.shift_date >= ANCHOR and s.shift_date <= ANCHOR + timedelta(days=6)]
    assert len(week) == 4
    assert all(s.hours == 12 for s in week)


def test_overnight_shifts_exist_in_the_seed(conn):
    """Midnight-crossing shifts are a real case, not a hypothetical."""
    rows = q.get_schedule(conn, "THA", ANCHOR, ANCHOR)
    late = [r for r in rows if r["start_time"].hour == 23]
    assert late and all(r["hours"] == 8 for r in late)
