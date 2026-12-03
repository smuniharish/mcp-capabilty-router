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


def _consume(task: asyncio.Task[None]) -> None:
    # Every waiter receives the error; this marks it retrieved when none waits.
    if not task.cancelled():
        task.exception()


class ServerHandle:
    """Owns the adapters of one server and the operations that use them.

    Each adapter has one owner at a time: the connection attempt that creates
    it, then the handle. The adapter is created by the registered factory and
    connected on first use by one attempt that concurrent callers share; the
    attempt runs as a task of the handle, so a caller that is cancelled while
    waiting does not cancel it for the others. An attempt that fails closes its
    adapter before reporting the error.

    Every operation holds a lease on the adapter it uses. Replacing the adapter,
    by `reconnect` or `discard`, retires it at once: new operations get the
    next adapter, and the retired one is closed, exactly once, when its last
    lease is released, whether or not its replacement connects. Once the handle
    is closed, it never connects again.
    """

    def __init__(self, server_id: str, factory: AdapterFactory) -> None:
        """Create a handle that connects lazily."""
        self.server_id = server_id
        self._factory = factory
        self._current: _Connection | None = None
        self._retired: set[_Connection] = set()
        self._connecting: asyncio.Task[None] | None = None
        self._replacement: asyncio.Task[None] | None = None
        # Set, and replaced, whenever an adapter connects or the handle closes.
        self._changed = asyncio.Event()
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

    async def connected(self) -> None:
        """Wait until an adapter is connected, without connecting one.

        Raises:
            ServerNotFoundError: If the handle is closed.
        """
        while True:
            self._ensure_open()
            if self._current is not None:
                return
            await self._changed.wait()

    async def reconnect(self) -> None:
        """Replace the adapter with a newly connected one.

        Operations that hold the current adapter finish on it, and it closes
        after them even if the new connection fails. Callers that ask to
        reconnect while a replacement is in progress share it; a first
        connection in progress is replaced once it finishes.

        Raises:
            ServerNotFoundError: If the handle is closed.
        """
        while True:
            self._ensure_open()
            attempt = self._connecting
            if attempt is None:
                retired = self._retire()
                attempt = self._replacement = self._attempt()
                if retired is not None and not retired.leases:
                    await self._shut(retired, report=False)
                break
            if attempt is self._replacement:
                break
            # A first connection is in progress; replace what it connects.
            with contextlib.suppress(Exception):
                await self._wait(attempt)
        await self._wait(attempt)
        self._ensure_open()

    async def discard(self, adapter: MCPAdapter) -> None:
        """Retire `adapter` if it is still current, so the next operation reconnects."""
        current = self._current
        if current is None or current.adapter is not adapter:
            return
        self._retire()
        if not current.leases:
            await self._shut(current, report=False)

    async def close(self) -> None:
        """Refuse new operations, wait for the leased ones, and close every adapter.

        A connection attempt in progress is cancelled, and closes its adapter.
        Each connected adapter closes once its operations finish. If `close` is
        cancelled while it waits, for example by a timeout around the shutdown,
        the adapters close immediately, under the operations that still use
        them. Calling `close` again waits for the same adapters.

        Raises:
            Exception: The first error raised while closing an adapter that no
                operation held.
        """
        self._closed = True
        self._notify()
        self._retire()
        attempt = self._connecting
        if attempt is not None:
            attempt.cancel()
        pending = list(self._retired)
        try:
            if attempt is not None:
                await asyncio.wait((attempt,))
            errors = [
                error
                for connection in pending
                if not connection.leases and (error := await self._shut(connection, report=True))
            ]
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
        while True:
            self._ensure_open()
            connection = self._current
            if connection is not None:
                connection.leases += 1
                return connection
            await self._wait(self._attempt())

    def _attempt(self) -> asyncio.Task[None]:
        """Return the connection attempt in progress, starting one if there is none."""
        attempt = self._connecting
        if attempt is None:
            attempt = asyncio.get_running_loop().create_task(
                self._connect(), name=f"mcp-capability-router:{self.server_id}:connect"
            )
            attempt.add_done_callback(_consume)
            self._connecting = attempt
        return attempt

    async def _connect(self) -> None:
        try:
            adapter = await self._open()
        finally:
            self._connecting = None
        # `close` cancels the attempt, so the handle is still open here.
        self._current = _Connection(adapter)
        self._notify()

    def _notify(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    @staticmethod
    async def _wait(attempt: asyncio.Task[None]) -> None:
        """Wait for `attempt` without cancelling it if the caller is cancelled.

        Raises:
            Exception: The error of the attempt. An attempt cancelled by `close`
                raises nothing here; the caller finds the handle closed.
        """
        await asyncio.wait((attempt,))
        if not attempt.cancelled() and (error := attempt.exception()) is not None:
            raise error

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
