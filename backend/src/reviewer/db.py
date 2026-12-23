"""Engine and session helpers."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from functools import lru_cache

from sqlalchemy import Engine, Function, create_engine, func
from sqlalchemy.orm import Session, sessionmaker

from reviewer.config import get_settings


@lru_cache
def get_engine() -> Engine:
    return create_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        connect_args={"connect_timeout": 5, "options": "-c statement_timeout=15000"},
    )


@lru_cache
def _factory() -> sessionmaker[Session]:
    return sessionmaker(get_engine(), expire_on_commit=False)


@contextmanager
def transaction() -> Iterator[Session]:
    """One unit of work: commits on success, rolls back on any exception."""
    with _factory().begin() as session:
        yield session


def db_session() -> Iterator[Session]:
    """FastAPI dependency."""
    with transaction() as session:
        yield session


def reset_engine() -> None:
    """Drop inherited connections (after fork, or when tests change settings)."""
    if get_engine.cache_info().currsize:
        get_engine().dispose(close=False)
    get_engine.cache_clear()
    _factory.cache_clear()


def interval(seconds: float) -> Function[timedelta]:
    """A PostgreSQL interval. All scheduling uses the database clock, never the worker's."""
    return func.make_interval(0, 0, 0, 0, 0, 0, seconds)
