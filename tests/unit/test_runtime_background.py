from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import pytest
from refresh_engine import (
    EventHandler,
    EventKind,
    InMemoryMetrics,
    RefreshEvent,
    TriggerSource,
)

from mcp_capability_router import (
    CapabilityType,
    MCPRuntime,
    RefreshPolicy,
    RegisterServerRequest,
    RuntimeConfig,
    ServerConnectionError,
    ServerRequest,
)
from mcp_capability_router import runtime as runtime_module
from mcp_capability_router._internal.servers import ServerHandle
from tests.support import FakeAdapter, mcp_tool

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from mcp import types


class Completions(EventHandler):
    """Counts completed refreshes and wakes up waiters."""

    def __init__(self) -> None:
        self.count = 0
        self._changed = asyncio.Condition()

    async def __call__(self, event: RefreshEvent) -> None:
        if event.kind is EventKind.REFRESH_COMPLETED:
            async with self._changed:
                self.count += 1
                self._changed.notify_all()

    async def wait_for(self, count: int) -> None:
        async with asyncio.timeout(5), self._changed:
            await self._changed.wait_for(lambda: self.count >= count)


async def test_interval_refreshes_until_close() -> None:
    adapter = FakeAdapter(tools=[mcp_tool("first")])
    completions = Completions()
    runtime = MCPRuntime()
    await runtime.register(
        RegisterServerRequest(
            server_id="s",
            adapter_factory=lambda: adapter,
            refresh=RefreshPolicy(on_register=True, interval=0.02, event_handlers=(completions,)),
        )
    )
    adapter.tools.append(mcp_tool("second"))
    await completions.wait_for(2)
    assert await runtime.registry.get("s:tool:second") is not None
    await runtime.close()
    listings = adapter.calls.count(("list_tools", None))
    await asyncio.sleep(0.06)
    assert adapter.calls.count(("list_tools", None)) == listings


class GatedListing(FakeAdapter):
    """Blocks the first listing until released, so events pile up during a refresh."""

    def __init__(self) -> None:
        super().__init__(tools=[mcp_tool("first")])
        self.listing = asyncio.Event()
        self.release = asyncio.Event()

    async def list_tools(self) -> list[types.Tool]:
        self.listing.set()
        await self.release.wait()
        return await super().list_tools()


async def test_queue_bursts_during_a_refresh_cause_one_more_refresh() -> None:
    adapter = GatedListing()
    events: asyncio.Queue[str] = asyncio.Queue()
    async with MCPRuntime() as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="s",
                adapter_factory=lambda: adapter,
                refresh=RefreshPolicy(change_events=events),
            )
        )
        events.put_nowait("first")
        await adapter.listing.wait()
        for index in range(20):
            events.put_nowait(f"change {index}")
        adapter.release.set()
        async with asyncio.timeout(5):
            await events.join()
        assert adapter.calls.count(("list_tools", None)) == 2
        assert await runtime.registry.get("s:tool:first") is not None


async def test_async_iterable_bursts_during_a_refresh_cause_one_more_refresh() -> None:
    adapter = GatedListing()
    completions = Completions()
    feed: asyncio.Queue[str | None] = asyncio.Queue()

    async def changes() -> AsyncIterator[str]:
        while (item := await feed.get()) is not None:
            yield item

    async with MCPRuntime() as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="s",
                adapter_factory=lambda: adapter,
                refresh=RefreshPolicy(change_events=changes(), event_handlers=(completions,)),
            )
        )
        feed.put_nowait("first")
        await adapter.listing.wait()
        for index in range(20):
            feed.put_nowait(f"change {index}")
        await asyncio.sleep(0.01)
        adapter.release.set()
        await completions.wait_for(2)
        await asyncio.sleep(0.02)
        assert adapter.calls.count(("list_tools", None)) == 2
        feed.put_nowait("later")
        await completions.wait_for(3)


async def test_finite_event_sources_are_consumed_to_the_end() -> None:
    adapter = FakeAdapter(tools=[mcp_tool("first")])

    async def changes() -> AsyncIterator[str]:
        yield "created"
        yield "updated"

    async with MCPRuntime() as runtime:
        await runtime.register(
            RegisterServerRequest(server_id="s", adapter_factory=lambda: adapter)
        )
        await runtime._watch("s", changes())
        assert adapter.calls.count(("list_tools", None)) == 1


async def test_cancelling_a_watch_stops_reading_events() -> None:
    feed: asyncio.Queue[str] = asyncio.Queue()
    closed = asyncio.Event()

    async def changes() -> AsyncIterator[str]:
        try:
            while True:
                yield await feed.get()
        finally:
            closed.set()

    async with MCPRuntime() as runtime:
        await runtime.register(RegisterServerRequest(server_id="s", adapter_factory=FakeAdapter))
        watching = asyncio.create_task(runtime._watch("s", changes()))
        await asyncio.sleep(0.01)
        watching.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watching
        assert closed.is_set()


async def test_failing_event_sources_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def broken() -> AsyncIterator[str]:
        raise RuntimeError("stream closed")
        yield "never"

    with caplog.at_level(logging.ERROR, logger="mcp_capability_router"):
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="s",
                    adapter_factory=FakeAdapter,
                    refresh=RefreshPolicy(change_events=broken()),
                )
            )
            await asyncio.sleep(0.05)
    assert "The change events of server 's' failed" in caplog.text


async def test_failed_background_refreshes_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> FakeAdapter:
        adapter = FakeAdapter()
        adapter.failures["list_tools"] = [ServerConnectionError("down")]
        return adapter

    events: asyncio.Queue[str] = asyncio.Queue()
    with caplog.at_level(logging.WARNING, logger="mcp_capability_router"):
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="s",
                    adapter_factory=broken,
                    refresh=RefreshPolicy(change_events=events),
                )
            )
            events.put_nowait("changed")
            async with asyncio.timeout(5):
                await events.join()

            async def boom(*args: object, **kwargs: object) -> None:
                raise ValueError("unexpected")

            runtime._refresh = boom  # type: ignore[method-assign]
            await runtime._background_refresh("s", TriggerSource.EVENT)
            await runtime._background_refresh("missing", TriggerSource.EVENT)
    assert "Automatic event refresh of server 's' failed" in caplog.text
    assert "unexpected" in caplog.text


class Recorder(EventHandler):
    """Records every event it receives."""

    def __init__(self) -> None:
        self.events: list[RefreshEvent] = []

    async def __call__(self, event: RefreshEvent) -> None:
        self.events.append(event)


async def test_event_handlers_and_metrics_observe_refreshes() -> None:
    received: list[RefreshEvent] = []

    async def record(event: RefreshEvent) -> None:
        received.append(event)

    metrics = InMemoryMetrics()
    async with MCPRuntime(RuntimeConfig(metrics=metrics)) as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="s",
                adapter_factory=lambda: FakeAdapter(tools=[mcp_tool("first")]),
                refresh=RefreshPolicy(on_register=True, event_handlers=(record,)),
            )
        )
    assert EventKind.REFRESH_COMPLETED in {event.kind for event in received}
    counters, _ = metrics.snapshot()
    assert (
        counters[
            "refresh_engine.refreshes{mode=incremental,server_id=s,status=success,trigger=manual}"
        ]
        == 1
    )
    assert (
        counters["mcp_capability_router.operations{operation=discover,outcome=success,server_id=s}"]
        == 1
    )


async def test_event_handlers_work_without_metrics() -> None:
    recorder = Recorder()
    async with MCPRuntime() as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="s",
                adapter_factory=FakeAdapter,
                refresh=RefreshPolicy(on_register=True, event_handlers=(recorder,)),
            )
        )
    assert EventKind.REFRESH_COMPLETED in {event.kind for event in recorder.events}


class AnnouncingAdapter(FakeAdapter):
    """Announces the changes, or raises the errors, put in `announcements`."""

    def __init__(self, tools: list[types.Tool]) -> None:
        super().__init__(tools=tools)
        self.announcements: asyncio.Queue[CapabilityType | Exception] = asyncio.Queue()
        self.listening = asyncio.Event()
        self.subscriptions = 0

    async def changes(self) -> AsyncGenerator[CapabilityType, None]:
        self.subscriptions += 1
        self.listening.set()
        while True:
            item = await self.announcements.get()
            if isinstance(item, Exception):
                raise item
            yield item


class Connections:
    """An adapter factory that creates a new `AnnouncingAdapter` for each connection."""

    def __init__(self) -> None:
        self.adapters: list[AnnouncingAdapter] = []
        self._created = asyncio.Condition()

    async def __call__(self) -> AnnouncingAdapter:
        async with self._created:
            self.adapters.append(AnnouncingAdapter([mcp_tool("first")]))
            self._created.notify_all()
        return self.adapters[-1]

    async def listening(self, count: int) -> AnnouncingAdapter:
        async with asyncio.timeout(5):
            async with self._created:
                await self._created.wait_for(lambda: len(self.adapters) >= count)
            await self.adapters[count - 1].listening.wait()
        return self.adapters[count - 1]


def watching(connections: Connections, completions: Completions) -> RegisterServerRequest:
    return RegisterServerRequest(
        server_id="s",
        adapter_factory=connections,
        refresh=RefreshPolicy(
            on_register=False, on_server_change=True, event_handlers=(completions,)
        ),
    )


class TestServerChanges:
    async def test_announcements_refresh_the_server(self) -> None:
        connections = Connections()
        completions = Completions()
        async with MCPRuntime() as runtime:
            await runtime.register(watching(connections, completions))
            adapter = await connections.listening(1)
            adapter.tools.append(mcp_tool("second"))
            adapter.announcements.put_nowait(CapabilityType.TOOL)
            await completions.wait_for(1)
            assert await runtime.registry.get("s:tool:second") is not None
            await runtime.unregister(ServerRequest(server_id="s"))
        assert adapter.closes == 1
        assert len(connections.adapters) == 1

    async def test_servers_without_announcements_are_not_watched(self) -> None:
        connections = Connections()
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="s",
                    adapter_factory=connections,
                    refresh=RefreshPolicy(on_register=False),
                )
            )
            await asyncio.sleep(0.02)
            assert connections.adapters == []

    async def test_listens_to_the_new_adapter_after_a_reconnection(self) -> None:
        connections = Connections()
        completions = Completions()
        async with MCPRuntime() as runtime:
            await runtime.register(watching(connections, completions))
            first = await connections.listening(1)
            await runtime.reconnect(ServerRequest(server_id="s"))
            second = await connections.listening(2)
            # Catching up on the announcements missed while reconnecting.
            await completions.wait_for(1)
            assert first.closes == 1
            second.announcements.put_nowait(CapabilityType.PROMPT)
            await completions.wait_for(2)

    async def test_lost_announcements_reconnect_and_catch_up(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(runtime_module, "_LISTEN_RETRY_DELAY", 0.001)
        connections = Connections()
        completions = Completions()
        async with MCPRuntime() as runtime:
            await runtime.register(watching(connections, completions))
            first = await connections.listening(1)
            first.announcements.put_nowait(ServerConnectionError("stream lost"))
            await connections.listening(2)
            await completions.wait_for(1)
            assert first.closes == 1
        assert "Listening to the changes of server 's' failed" in caplog.text

    async def test_transient_failures_retry_on_the_same_adapter_with_backoff(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        delays: list[float] = []
        retried = asyncio.Event()
        sleep = asyncio.sleep

        async def recorded(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 4:
                retried.set()
            await sleep(0)

        monkeypatch.setattr(runtime_module, "_LISTEN_RETRY_MAX_DELAY", 3.0)
        connections = Connections()
        completions = Completions()
        async with MCPRuntime() as runtime:
            await runtime.register(watching(connections, completions))
            adapter = await connections.listening(1)
            monkeypatch.setattr(runtime_module.asyncio, "sleep", recorded)
            for _ in range(3):
                adapter.announcements.put_nowait(TimeoutError("announcements timed out"))
            adapter.announcements.put_nowait(CapabilityType.TOOL)
            adapter.announcements.put_nowait(TimeoutError("announcements timed out"))
            await completions.wait_for(1)
            async with asyncio.timeout(5):
                await retried.wait()
            assert delays == [1.0, 2.0, 3.0, 1.0]
            assert len(connections.adapters) == 1

    async def test_permanent_failures_stop_listening_until_a_reconnection(self) -> None:
        connections = Connections()
        completions = Completions()
        logged = Logged("cannot be watched until it reconnects")
        async with logged, MCPRuntime() as runtime:
            await runtime.register(watching(connections, completions))
            first = await connections.listening(1)
            first.announcements.put_nowait(RuntimeError("bad announcement"))
            await logged.wait()
            for _ in range(50):
                await asyncio.sleep(0)
            assert first.subscriptions == 1
            await runtime.reconnect(ServerRequest(server_id="s"))
            second = await connections.listening(2)
            second.announcements.put_nowait(CapabilityType.TOOL)
            await completions.wait_for(2)
            assert (first.subscriptions, second.subscriptions, first.closes) == (1, 1, 1)

    @pytest.mark.parametrize("then", ["connect", "unregister"])
    async def test_permanent_connection_failures_wait_for_a_connection(self, then: str) -> None:
        attempts: list[FakeAdapter] = []
        connected = AnnouncingAdapter([mcp_tool("first")])

        def factory() -> FakeAdapter:
            if not attempts:
                failing = FakeAdapter()
                failing.failures["connect"] = [RuntimeError("bad config")]
                attempts.append(failing)
                return failing
            return connected

        completions = Completions()
        logged = Logged("listening again once it connects")
        async with logged, MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="s",
                    adapter_factory=factory,
                    refresh=RefreshPolicy(
                        on_register=False, on_server_change=True, event_handlers=(completions,)
                    ),
                )
            )
            await logged.wait()
            assert attempts[0].closes == 1
            if then == "unregister":
                await runtime.unregister(ServerRequest(server_id="s"))
                assert _listener_tasks() == []
                return
            await runtime.connect(ServerRequest(server_id="s"))
            async with asyncio.timeout(5):
                await connected.listening.wait()
            connected.announcements.put_nowait(CapabilityType.TOOL)
            await completions.wait_for(1)
            assert len(attempts) == 1

    async def test_closing_a_server_ends_a_listener_waiting_for_a_connection(self) -> None:
        def factory() -> FakeAdapter:
            failing = FakeAdapter()
            failing.failures["connect"] = [RuntimeError("bad config")]
            return failing

        handle = ServerHandle("s", factory)
        logged = Logged("listening again once it connects")
        async with logged, MCPRuntime() as runtime:
            listener = asyncio.create_task(runtime._listen(handle, asyncio.Queue()))
            await logged.wait()
            await handle.close()
            async with asyncio.timeout(5):
                assert await listener is None

    async def test_ended_announcements_are_not_subscribed_again(self) -> None:
        subscribed: list[FakeAdapter] = []
        listening = asyncio.Event()

        class Ending(FakeAdapter):
            async def changes(self) -> AsyncGenerator[CapabilityType, None]:
                subscribed.append(self)
                listening.set()
                yield CapabilityType.TOOL

        completions = Completions()
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="s",
                    adapter_factory=lambda: Ending(tools=[mcp_tool("first")]),
                    refresh=RefreshPolicy(
                        on_register=False, on_server_change=True, event_handlers=(completions,)
                    ),
                )
            )
            await completions.wait_for(1)
            for _ in range(100):
                await asyncio.sleep(0)
            assert len(subscribed) == 1
            await runtime.reconnect(ServerRequest(server_id="s"))
            # The catch-up refresh after the reconnection, and one subscription each.
            await completions.wait_for(2)
            assert len(subscribed) == 2

    async def test_adapters_without_announcements_wait_for_their_successor(self) -> None:
        completions = Completions()
        adapters: list[FakeAdapter] = []
        subscribed = asyncio.Event()

        class Silent(FakeAdapter):
            subscriptions = 0

            async def changes(self) -> AsyncGenerator[CapabilityType, None]:
                type(self).subscriptions += 1
                subscribed.set()
                async for change in super().changes():
                    yield change

        def factory() -> FakeAdapter:
            adapters.append(Silent(tools=[mcp_tool("first")]))
            return adapters[-1]

        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="s",
                    adapter_factory=factory,
                    refresh=RefreshPolicy(
                        on_register=False, on_server_change=True, event_handlers=(completions,)
                    ),
                )
            )
            async with asyncio.timeout(5):
                await subscribed.wait()
            for _ in range(100):
                await asyncio.sleep(0)
            assert Silent.subscriptions == 1
            await runtime.reconnect(ServerRequest(server_id="s"))
            await completions.wait_for(1)
            assert adapters[0].closes == 1
            assert Silent.subscriptions == 2

    async def test_repeated_reconnections_keep_one_listener(self) -> None:
        connections = Connections()
        completions = Completions()
        async with MCPRuntime() as runtime:
            await runtime.register(watching(connections, completions))
            await connections.listening(1)
            for count in range(2, 6):
                await runtime.reconnect(ServerRequest(server_id="s"))
                await connections.listening(count)
                assert len(_listener_tasks()) == 3
            assert [adapter.subscriptions for adapter in connections.adapters] == [1] * 5
            assert [adapter.closes for adapter in connections.adapters] == [1, 1, 1, 1, 0]
        assert _listener_tasks() == []
        assert connections.adapters[-1].closes == 1

    async def test_closing_the_runtime_stops_a_waiting_listener(self) -> None:
        connections = Connections()
        runtime = MCPRuntime()
        await runtime.register(watching(connections, Completions()))
        await connections.listening(1)
        assert {task.get_name() for task in _listener_tasks()} == {
            "mcp-capability-router:s:server-changes",
            "mcp-capability-router:s:relay",
            "mcp-capability-router:s:relay-retired",
        }
        await runtime.close()
        assert _listener_tasks() == []
        assert connections.adapters[0].closes == 1

    async def test_listening_ends_when_the_server_closes(self) -> None:
        handle = ServerHandle("s", lambda: FakeAdapter())
        await handle.close()
        async with MCPRuntime() as runtime:
            await asyncio.wait_for(runtime._listen(handle, asyncio.Queue()), 5)


def _listener_tasks() -> list[asyncio.Task[object]]:
    names = ("server-changes", "relay", "relay-retired")
    return [
        task
        for task in asyncio.all_tasks()
        if not task.done() and task.get_name().rsplit(":", 1)[-1] in names
    ]


class Logged(logging.Handler):
    """Sets an event once the router logs a message that contains `text`."""

    def __init__(self, text: str) -> None:
        super().__init__(logging.WARNING)
        self._text = text
        self._seen = asyncio.Event()
        self._logger = logging.getLogger("mcp_capability_router")

    def emit(self, record: logging.LogRecord) -> None:
        if self._text in record.getMessage():
            self._seen.set()

    async def wait(self) -> None:
        async with asyncio.timeout(5):
            await self._seen.wait()

    async def __aenter__(self) -> Logged:
        self._logger.addHandler(self)
        return self

    async def __aexit__(self, *_: object) -> None:
        self._logger.removeHandler(self)
