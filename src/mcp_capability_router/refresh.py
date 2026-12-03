"""Policies for refreshing the capabilities of a server automatically."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable
from typing import Annotated, Any

from pydantic import InstanceOf, field_validator
from refresh_engine import (
    EventHandler,
    EventHandlerLike,
    EventPublisher,
    FingerprintStrategy,
    RefreshConfig,
    RefreshMode,
    StateStore,
)

from ._internal.model import Flag, FrozenModel, PositiveSeconds, instance_or_async_function

type RefreshEventSource = asyncio.Queue[Any] | AsyncIterable[Any]
"""A source of change notifications: an `asyncio.Queue` or any async iterable."""


class RefreshPolicy(FrozenModel):
    """When and how the runtime refreshes the capabilities of one server.

    Without a policy, registration is lazy and capabilities are refreshed only when
    the application calls `MCPRuntime.refresh`, or `MCPRuntime.retrieve` with
    `refresh_servers`.

    Every refresh-engine part of the server's `refresh_engine.RefreshEngine` can be
    replaced: its `config`, `state_store`, `fingerprint`, and `events` publisher.

    Without a state store, each registration keeps the fingerprints of its last
    refresh in memory, so the first refresh of a registration stores every
    capability, and later refreshes write only what changed. A policy without a
    state store can be shared by several servers.

    Raises:
        pydantic.ValidationError: If a value is invalid.
    """

    on_register: Flag = False
    """Refresh before `MCPRuntime.register` returns. A failure of this refresh fails
    the registration."""

    on_query_miss: Flag = False
    """Refresh when `MCPRuntime.retrieve` finds no match."""

    interval: PositiveSeconds | None = None
    """Refresh every `interval` seconds on a fixed schedule."""

    change_events: RefreshEventSource | None = None
    """Refresh whenever an item arrives. Items that arrive in a burst while a refresh
    runs trigger one more refresh, not one each."""

    on_server_change: Flag = False
    """Refresh when the server announces that its tools, resources, or prompts
    changed, through MCP list-changed notifications. The runtime connects at
    registration to listen, listens again after each reconnection, and refreshes
    then, since announcements made in the meantime are lost. A connection that
    cannot announce changes, or fails permanently, is not subscribed to again;
    transient failures retry with backoff. Announcements that arrive in a burst
    while a refresh runs trigger one more refresh."""

    mode: RefreshMode = RefreshMode.INCREMENTAL
    """The refresh mode of automatic refreshes. `TARGETED` is not allowed, because
    automatic refreshes have no targets."""

    config: InstanceOf[RefreshConfig] | None = None
    """Concurrency, overlap, failure, retry, and timeout settings of the server's
    refresh engine; refresh-engine's defaults when `None`."""

    event_handlers: tuple[
        Annotated[EventHandlerLike, instance_or_async_function(EventHandler, "event handler")],
        ...,
    ] = ()
    """Handlers that receive the refresh lifecycle events of the server:
    `refresh_engine.EventHandler` instances, such as
    `refresh_engine.StructlogEventHandler`, or async functions."""

    state_store: StateStore | None = None
    """Where the server's refresh state, the fingerprints of its capabilities, is
    kept. Takes precedence over `RuntimeConfig.state_store_factory`. When neither is
    set, the state lives in memory. A durable store lets a restarted process skip
    capabilities that did not change. A store holds the state of one server, so it
    cannot be used by two registered servers at once."""

    fingerprint: FingerprintStrategy | None = None
    """How capabilities are fingerprinted to detect changes; refresh-engine's
    `CompositeHash` when `None`."""

    events: EventPublisher | None = None
    """The publisher that delivers the server's refresh events, for example one
    shared with the rest of the application; a new
    `refresh_engine.AsyncEventPublisher` when `None`. The runtime subscribes
    `event_handlers` and its metrics handler to it, and unsubscribes them when the
    server is unregistered."""

    @field_validator("mode")
    @classmethod
    def _untargeted(cls, mode: RefreshMode) -> RefreshMode:
        if mode is RefreshMode.TARGETED:
            msg = "automatic refreshes cannot use RefreshMode.TARGETED"
            raise ValueError(msg)
        return mode
