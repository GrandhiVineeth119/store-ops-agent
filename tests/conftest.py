"""Shared fixtures.

Every test gets its own in-memory database, seeded from scratch. Tests that
share a database share failures, and a roster test that depends on what ran
before it is worse than no test.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from src.db.seed import ANCHOR, TARGET_DATE, seed
from src.db.session import get_engine
from src.domain import queries as q


@pytest.fixture
def engine():
    eng = get_engine("sqlite+pysqlite:///:memory:", fresh=True)
    seed(eng)
    return eng


@pytest.fixture
def conn(engine):
    with engine.connect() as c:
        yield c


@pytest.fixture
def anchor():
    return ANCHOR


@pytest.fixture
def target_date():
    return TARGET_DATE


@pytest.fixture
def day():
    """Offset helper: day(1) is the day after the anchor."""
    return lambda n: ANCHOR + timedelta(days=n)


@pytest.fixture
def rahul_shift_id(conn, target_date):
    """The Andheri morning cashier shift used across the crafted scenarios."""
    rows = q.get_schedule(conn, "AND", target_date, target_date)
    matches = [r for r in rows if r["employee_name"] == "Rahul Verma"]
    assert len(matches) == 1, "seed should give Rahul exactly one shift that day"
    return matches[0]["id"]
