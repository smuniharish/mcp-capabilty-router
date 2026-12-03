"""Lifecycle of the adapter of one registered server."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..contracts import AdapterFactory, MCPAdapter
from ..errors import ConfigurationError, ServerNotFoundError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

logger = logging.getLogger("mcp_capability_router")


@dataclass(slots=True, eq=False)
class _Connection:
    """A connected adapter and the operations that hold it."""

    adapter: MCPAdapter
    leases: int = 0
    retired: asyncio.Event = field(default_factory=asyncio.Event)
    closing: bool = False
    closed: asyncio.Event = field(default_factory=asyncio.Event)


class ServerHandle:
    """Owns the adapters of one server and the operations that use them.

    The adapter is created by the registered factory and connected on first use;
    concurrent callers share one connection attempt. Every operation holds a
    lease on the adapter it uses. Replacing the adapter, by `reconnect` or
    `discard`, retires it: new operations get the next adapter, and the retired
    one is closed, exactly once, when its last lease is released. Once the handle
    is closed, it never connects again.
    """

    def __init__(self, server_id: str, factory: AdapterFactory) -> None:
        """Create a handle that connects lazily."""
        self.server_id = server_id
        self._factory = factory
        self._current: _Connection | None = None
        self._retired: set[_Connection] = set()
        self._generation = 0
        self._lock = asyncio.Lock()
        self._closed = False

    @contextlib.asynccontextmanager
    async def lease(self) -> AsyncGenerator[MCPAdapter]:
        """Hold the connected adapter, connecting first if needed.

        The adapter stays open until the lease is released, even if it is
        replaced or the handle is closed in the meantime.

        Raises:
            ServerNotFoundError: If the handle is closed.
        """
        async with self._hold() as connection:
            yield connection.adapter

    @contextlib.asynccontextmanager
    async def observe(self) -> AsyncGenerator[tuple[MCPAdapter, asyncio.Event]]:
        """Hold the connected adapter, with an event set once it is retired.

        For long-lived uses, such as watching the server's announcements, which
        release the adapter when the event is set, so that it can close.

        Raises:
            ServerNotFoundError: If the handle is closed.
        """
        async with self._hold() as connection:
            yield connection.adapter, connection.retired

    @contextlib.asynccontextmanager
    async def _hold(self) -> AsyncGenerator[_Connection]:
        connection = await self._acquire()
        try:
            yield connection
        finally:
            connection.leases -= 1
            if connection.retired.is_set() and not connection.leases:
                await self._shut(connection, report=False)

    async def connect(self) -> None:
        """Connect if not connected yet."""
        async with self.lease():
            pass

    async def reconnect(self) -> None:
        """Replace the adapter with a newly connected one.

        Operations that hold the current adapter finish on it. Callers that ask
        to reconnect while another reconnection is in progress share it.
        """
        generation = self._generation
        async with self._lock:
            self._ensure_open()
            if self._generation != generation:
                return
            retired = self._retire()
            self._current = _Connection(await self._open())
            self._generation += 1
        if retired is not None and not retired.leases:
            await self._shut(retired, report=False)

    async def discard(self, adapter: MCPAdapter) -> None:
        """Retire `adapter` if it is still current, so the next operation reconnects."""
        async with self._lock:
            current = self._current
            if current is None or current.adapter is not adapter:
                return
            self._retire()
        if not current.leases:
            await self._shut(current, report=False)

    async def close(self) -> None:
        """Refuse new operations, wait for the leased ones, and close every adapter.

        Each adapter closes once its operations finish. If `close` is cancelled
        while it waits, for example by a timeout around the shutdown, the
        adapters close immediately, under the operations that still use them.

        Raises:
            Exception: The first error raised while closing an adapter that no
                operation held.
        """
        async with self._lock:
            self._closed = True
            self._retire()
        pending = list(self._retired)
        errors = [
            error
            for connection in pending
            if not connection.leases and (error := await self._shut(connection, report=True))
        ]
        try:
            for connection in pending:
                await connection.closed.wait()
        except asyncio.CancelledError:
            for connection in pending:
                await self._shut(connection, report=False)
            raise
        if errors:
            raise errors[0]

    def _ensure_open(self) -> None:
        if self._closed:
            msg = f"server {self.server_id!r} is closed"
            raise ServerNotFoundError(msg)

    async def _acquire(self) -> _Connection:
        connection = self._current
        if connection is None:
            async with self._lock:
                self._ensure_open()
                if self._current is None:
                    self._current = _Connection(await self._open())
                    self._generation += 1
                connection = self._current
        connection.leases += 1
        return connection

    def _retire(self) -> _Connection | None:
        connection, self._current = self._current, None
        if connection is not None:
            connection.retired.set()
            self._retired.add(connection)
        return connection

    async def _shut(self, connection: _Connection, *, report: bool) -> Exception | None:
        """Close the adapter of `connection` unless another caller already does.

        Returns the error of the close when `report` is set; otherwise logs it.
        """
        if connection.closing:
            return None
        connection.closing = True
        try:
            await connection.adapter.close()
        except Exception as error:
            if report:
                return error
            logger.warning(
                "Closing a retired adapter of server %r failed", self.server_id, exc_info=True
            )
        finally:
            self._retired.discard(connection)
            connection.closed.set()
        return None

    async def _open(self) -> MCPAdapter:
        created = self._factory()
        adapter = await created if inspect.isawaitable(created) else created
        if not isinstance(adapter, MCPAdapter):
            msg = (
                f"the adapter factory of server {self.server_id!r} returned "
                f"{type(adapter).__name__}, which does not subclass MCPAdapter"
            )
            raise ConfigurationError(msg)
        try:
            await adapter.connect()
        except BaseException:
            try:
                await adapter.close()
            except Exception:
                logger.warning(
                    "Closing the adapter of server %r after its connection failed also failed",
                    self.server_id,
                    exc_info=True,
                )
            raise
        return adapter
