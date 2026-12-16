import asyncio
import time

import pytest
from pymongo.errors import AutoReconnect, NetworkTimeout

from app.core import mongo

_OUTAGE_WINDOW_SECONDS = 0.05


@pytest.fixture
def short_outage_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mongo, "DATABASE_RETRY_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(mongo, "DATABASE_OUTAGE_WAIT_SECONDS", _OUTAGE_WINDOW_SECONDS)


async def test_an_operation_is_retried_after_the_database_drops_out(
    short_outage_window: None,
) -> None:
    attempts = 0

    async def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise AutoReconnect("primary unreachable")
        return "stored"

    assert await mongo.retry_while_database_unreachable(operation) == "stored"
    assert attempts == 2


async def test_a_network_timeout_counts_as_the_database_being_unreachable(
    short_outage_window: None,
) -> None:
    attempts = 0

    async def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise NetworkTimeout("socket timed out")
        return "stored"

    assert await mongo.retry_while_database_unreachable(operation) == "stored"
    assert attempts == 2


async def test_the_last_error_is_raised_once_the_outage_window_has_elapsed(
    short_outage_window: None,
) -> None:
    raised: list[AutoReconnect] = []

    async def operation() -> None:
        raised.append(AutoReconnect(f"attempt {len(raised) + 1}"))
        raise raised[-1]

    started_at = time.monotonic()
    with pytest.raises(AutoReconnect) as excinfo:
        await asyncio.wait_for(mongo.retry_while_database_unreachable(operation), timeout=5)

    assert time.monotonic() - started_at >= _OUTAGE_WINDOW_SECONDS
    assert len(raised) > 1
    assert excinfo.value is raised[-1]


async def test_the_outage_window_is_counted_from_the_first_error(
    short_outage_window: None,
) -> None:
    attempts = 0

    async def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await asyncio.sleep(_OUTAGE_WINDOW_SECONDS * 2)
            raise AutoReconnect("primary unreachable")
        return "stored"

    assert await mongo.retry_while_database_unreachable(operation) == "stored"
    assert attempts == 2


async def test_any_other_error_propagates_without_a_retry(short_outage_window: None) -> None:
    attempts = 0

    async def operation() -> None:
        nonlocal attempts
        attempts += 1
        raise ValueError("bad query")

    with pytest.raises(ValueError, match="bad query"):
        await mongo.retry_while_database_unreachable(operation)
    assert attempts == 1
