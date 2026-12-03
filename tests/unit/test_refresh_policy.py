from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError
from refresh_engine import RefreshConfig, RefreshMode

from mcp_capability_router import RefreshPolicy

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


async def record(event: object) -> None:
    """Accept an event."""


async def test_accepts_queues_async_iterables_and_mode_names() -> None:
    async def events() -> AsyncIterator[str]:
        yield "changed"

    queue: asyncio.Queue[str] = asyncio.Queue()
    assert RefreshPolicy(change_events=queue).change_events is queue
    RefreshPolicy(change_events=events())
    policy = RefreshPolicy(
        interval=0.5,
        mode="full",  # type: ignore[arg-type]
        config=RefreshConfig(max_concurrency=2),
        event_handlers=(record,),
    )
    assert policy.mode is RefreshMode.FULL
    assert policy.event_handlers == (record,)


@pytest.mark.parametrize("interval", [0, -1, float("inf"), float("nan"), True, "5"])
def test_rejects_invalid_intervals(interval: object) -> None:
    with pytest.raises(ValidationError, match="interval"):
        RefreshPolicy(interval=interval)  # type: ignore[arg-type]


def test_rejects_invalid_values() -> None:
    with pytest.raises(ValidationError, match="change_events"):
        RefreshPolicy(change_events=[1, 2])  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="mode"):
        RefreshPolicy(mode="sometimes")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="TARGETED"):
        RefreshPolicy(mode=RefreshMode.TARGETED)
    with pytest.raises(ValidationError, match="event_handlers"):
        RefreshPolicy(event_handlers=(42,))  # type: ignore[arg-type]
