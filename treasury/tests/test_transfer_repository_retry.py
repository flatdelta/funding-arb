"""Unit spec for the SERIALIZABLE retry wrapper - deterministic, no DB."""

from __future__ import annotations

import psycopg.errors
import pytest
from sqlalchemy.exc import DBAPIError

from treasury.infrastructure.persistence.repositories.transfer_repository import (
    SqlAlchemyTransferRepository,
)


pytestmark = pytest.mark.asyncio


class _FakeOrigError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _dbapi_error(sqlstate: str) -> DBAPIError:
    return DBAPIError("stmt", {}, _FakeOrigError(sqlstate))


class _FakeSession:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False
        self.closed = False

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True

    async def close(self) -> None:
        self.closed = True


class _FakeFactory:
    def __init__(self) -> None:
        self.sessions: list[_FakeSession] = []

    def __call__(self) -> _FakeSession:
        s = _FakeSession()
        self.sessions.append(s)
        return s


def _repo(factory: _FakeFactory, *, max_retries: int = 5) -> SqlAlchemyTransferRepository:
    return SqlAlchemyTransferRepository(factory, max_retries=max_retries)  # type: ignore[arg-type]


async def test_retries_on_serialization_failure_then_succeeds() -> None:
    factory = _FakeFactory()
    calls = {"n": 0}

    async def work(_session: object) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise _dbapi_error("40001")
        return "ok"

    result = await _repo(factory)._run_serializable(work)

    assert result == "ok"
    assert calls["n"] == 2  # one failed attempt + one success
    assert len(factory.sessions) == 2
    assert factory.sessions[0].rolled_back is True
    assert factory.sessions[1].committed is True


async def test_non_serialization_dbapi_error_is_not_retried() -> None:
    factory = _FakeFactory()

    async def work(_session: object) -> str:
        raise _dbapi_error("23505")  # unique violation - not retryable

    with pytest.raises(DBAPIError):
        await _repo(factory)._run_serializable(work)
    assert len(factory.sessions) == 1  # no retry
    assert factory.sessions[0].rolled_back is True


async def test_retry_exhaustion_reraises() -> None:
    factory = _FakeFactory()

    async def work(_session: object) -> str:
        raise _dbapi_error("40001")  # always conflicts

    with pytest.raises(DBAPIError):
        await _repo(factory, max_retries=3)._run_serializable(work)
    assert len(factory.sessions) == 3  # exhausted all attempts


async def test_generic_exception_rolls_back_and_propagates() -> None:
    factory = _FakeFactory()

    async def work(_session: object) -> str:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await _repo(factory)._run_serializable(work)
    assert factory.sessions[0].rolled_back is True
    assert factory.sessions[0].closed is True


class _PgcodeOrigError(Exception):
    """A driver error exposing `pgcode` but not `sqlstate`."""

    def __init__(self, pgcode: str) -> None:
        super().__init__(pgcode)
        self.pgcode = pgcode


async def test_detects_real_psycopg_serialization_failure() -> None:
    # The actual psycopg3 error class - its `.sqlstate` is "40001".
    exc = DBAPIError("stmt", {}, psycopg.errors.SerializationFailure("could not serialize access"))
    assert SqlAlchemyTransferRepository._is_serialization_failure(exc) is True


async def test_detects_via_pgcode_fallback_when_no_sqlstate() -> None:
    exc = DBAPIError("stmt", {}, _PgcodeOrigError("40001"))
    assert SqlAlchemyTransferRepository._is_serialization_failure(exc) is True


async def test_real_serialization_failure_is_retried_end_to_end() -> None:
    factory = _FakeFactory()
    calls = {"n": 0}

    async def work(_session: object) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise DBAPIError("stmt", {}, psycopg.errors.SerializationFailure("conflict"))
        return "ok"

    assert await _repo(factory)._run_serializable(work) == "ok"
    assert calls["n"] == 2  # retried once on the real psycopg error shape
