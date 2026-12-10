"""Engine and connection handling.

One `DATABASE_URL` drives everything: Postgres for docker-compose and the real
app, SQLite for tests and the eval harness. Nothing below this line knows
which one it is talking to.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import Connection

from src.db.schema import metadata

load_dotenv()

DEFAULT_URL = "sqlite:///./storeops.db"

_engine: Engine | None = None


def database_url() -> str:
    return os.getenv("DATABASE_URL") or DEFAULT_URL


def get_engine(url: str | None = None, *, fresh: bool = False) -> Engine:
    """Return a process-wide engine, or a throwaway one when `fresh` is set.

    The eval harness uses `fresh=True` with an in-memory SQLite URL so each
    scenario gets an isolated database.
    """
    global _engine
    url = url or database_url()

    if fresh:
        return _build_engine(url)

    if _engine is None or str(_engine.url) != url:
        _engine = _build_engine(url)
    return _engine


def _build_engine(url: str) -> Engine:
    kwargs: dict = {"future": True}
    if url.startswith("sqlite"):
        # StaticPool keeps an in-memory database alive across connections.
        if ":memory:" in url:
            from sqlalchemy.pool import StaticPool

            kwargs["poolclass"] = StaticPool
            kwargs["connect_args"] = {"check_same_thread": False}
        engine = create_engine(url, **kwargs)

        # SQLite ignores foreign keys unless told otherwise. Without this the
        # tests would silently accept writes Postgres would reject.
        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_conn, _record):  # pragma: no cover - driver hook
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        return engine

    return create_engine(url, pool_pre_ping=True, **kwargs)


def create_all(engine: Engine | None = None) -> Engine:
    engine = engine or get_engine()
    metadata.create_all(engine)
    return engine


def drop_all(engine: Engine | None = None) -> None:
    metadata.drop_all(engine or get_engine())


@contextmanager
def transaction(engine: Engine | None = None) -> Iterator[Connection]:
    """Run a block in one transaction; commit on success, roll back on error.

    Every write in `actions/` goes through here, so a commit either lands whole
    or not at all.
    """
    engine = engine or get_engine()
    with engine.begin() as conn:
        yield conn


@contextmanager
def read_only(engine: Engine | None = None) -> Iterator[Connection]:
    engine = engine or get_engine()
    with engine.connect() as conn:
        yield conn
