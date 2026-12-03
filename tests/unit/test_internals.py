from __future__ import annotations

import asyncio
import logging
import random
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from mcp import types
from refresh_engine import (
    InMemoryMetrics,
    MetricsSink,
    PlanAction,
    RefreshRequest,
    Resource,
    ResourceSnapshot,
)

from mcp_capability_router import (
    Capability,
    ConfigurationError,
    DiscoveryError,
    InMemoryRegistry,
    PromptArgument,
    ServerNotFoundError,
    Tool,
)
from mcp_capability_router import (
    Resource as ResourceCapability,
)
from mcp_capability_router._internal.concurrency import gather_or_cancel
from mcp_capability_router._internal.discovery import discover_capabilities
from mcp_capability_router._internal.metrics import ServerScopedSink, increment, observe
from mcp_capability_router._internal.servers import ServerHandle
from mcp_capability_router._internal.sources import CapabilitySource, RegistryOperation
from tests.support import FakeAdapter, mcp_prompt, mcp_resource, mcp_tool, tool

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence


class TestDiscovery:
    async def test_maps_tools_resources_and_prompts(self) -> None:
        adapter = FakeAdapter(
            tools=[
                mcp_tool(
                    "read_file",
                    "Read a file",
                    annotations=types.ToolAnnotations(title="Reader", read_only_hint=True),
                    output_schema={"type": "object"},
                    meta={"fastmcp": {"tags": ["fs", "read"]}, "depends_on": ["x:y:z"]},
                ),
                mcp_tool("titled", title="Explicit"),
            ],
            resources=[
                mcp_resource(
                    "file:///notes.md",
                    "notes",
                    "My notes",
                    mime_type="text/markdown",
                    annotations=types.Annotations(priority=0.5),
                )
            ],
            prompts=[
                mcp_prompt(
                    "plan",
                    "Plan a change",
                    arguments=[
                        types.PromptArgument(name="goal", required=True),
                        types.PromptArgument(name="style", description="Tone"),
                    ],
                )
            ],
        )
        capabilities = {c.capability_id: c for c in await discover_capabilities(adapter, "s")}

        reader = capabilities["s:tool:read_file"]
        assert isinstance(reader, Tool)
        assert reader.title == "Reader"
        assert reader.description == "Read a file"
        assert reader.tags == frozenset({"fs", "read"})
        assert reader.depends_on == frozenset({"x:y:z"})
        assert reader.metadata["annotations"] == {
            "title": "Reader",
            "read_only_hint": True,
        }
        assert reader.metadata["meta"]["fastmcp"] == {"tags": ["fs", "read"]}
        assert reader.output_schema == {"type": "object"}
        assert capabilities["s:tool:titled"].title == "Explicit"
        assert capabilities["s:tool:titled"].metadata == {}

        notes = capabilities["s:resource:file:///notes.md"]
        assert isinstance(notes, ResourceCapability)
        assert (notes.uri, notes.mime_type, notes.name) == (
            "file:///notes.md",
            "text/markdown",
            "notes",
        )
        assert notes.metadata == {"annotations": {"priority": 0.5}}

        plan = capabilities["s:prompt:plan"]
        assert plan.arguments == (  # type: ignore[attr-defined]
            PromptArgument(name="goal", required=True),
            PromptArgument(name="style", description="Tone"),
        )

    async def test_rejects_duplicates_and_foreign_types(self) -> None:
        duplicated = FakeAdapter(tools=[mcp_tool("x"), mcp_tool("x")])
        with pytest.raises(DiscoveryError, match="more than once"):
            await discover_capabilities(duplicated, "s")
        foreign = FakeAdapter()
        foreign.tools = [{"name": "x"}]  # type: ignore[list-item]
        with pytest.raises(DiscoveryError, match=r"expected mcp\.types\.Tool"):
            await discover_capabilities(foreign, "s")

    @pytest.mark.parametrize("value", ["x:y:z", 42])
    async def test_rejects_malformed_dependencies(self, value: object) -> None:
        adapter = FakeAdapter(tools=[mcp_tool("x", meta={"depends_on": value})])
        with pytest.raises(DiscoveryError, match="depends_on"):
            await discover_capabilities(adapter, "s")

    @pytest.mark.parametrize("meta", [{"fastmcp": "tags"}, {"fastmcp": {"tags": "fs"}}])
    async def test_ignores_malformed_tags(self, meta: dict[str, object]) -> None:
        adapter = FakeAdapter(tools=[mcp_tool("x", meta=meta)])
        [capability] = await discover_capabilities(adapter, "s")
        assert capability.tags == frozenset()


class TestGatherOrCancel:
    async def test_returns_results_in_order(self) -> None:
        async def value(item: int) -> int:
            await asyncio.sleep(0)
            return item

        assert await gather_or_cancel(value(1), value(2)) == [1, 2]

    async def test_cancels_the_others_when_one_fails(self) -> None:
        cancelled = asyncio.Event()

        async def slow() -> None:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def fail() -> None:
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            await gather_or_cancel(slow(), fail())
        assert cancelled.is_set()


class TestMetrics:
    async def test_none_sink_is_ignored_and_failures_are_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        await increment(None, "x", 1, {})
        await observe(None, "x", 1.0, {})

        class Broken(MetricsSink):
            async def increment(self, *args: object) -> None:
                raise RuntimeError("api_key=private")

            async def observe(self, *args: object) -> None:
                raise RuntimeError("api_key=private")

        with caplog.at_level(logging.ERROR, logger="mcp_capability_router"):
            await increment(Broken(), "x", 1, {})
            await observe(Broken(), "y", 1.0, {})
        assert [record.getMessage() for record in caplog.records] == [
            "Metrics sink failed to record x: api_key=[redacted]",
            "Metrics sink failed to record y: api_key=[redacted]",
        ]
        assert "private" not in caplog.text

    async def test_server_scoped_sink_adds_the_server(self) -> None:
        sink = InMemoryMetrics()
        scoped = ServerScopedSink(sink, "fs")
        await scoped.increment("refreshes")
        await scoped.increment("refreshes", 2, {"status": "success"})
        await scoped.observe("duration", 0.5)
        counters, observations = sink.snapshot()
        assert counters == {
            "refreshes{server_id=fs}": 1,
            "refreshes{server_id=fs,status=success}": 2,
        }
        assert observations == {"duration{server_id=fs}": (0.5,)}


async def _current(handle: ServerHandle) -> FakeAdapter:
    async with handle.lease() as adapter:
        assert isinstance(adapter, FakeAdapter)
        return adapter


async def _settled(handle: ServerHandle) -> None:
    """Wait for the closes in progress, with no `close` call waiting for them."""
    closes = [c.closing for c in handle._retired if c.closing is not None]
    await asyncio.wait(closes)


class TestServerHandle:
    async def test_connects_lazily_once_and_reconnects(self) -> None:
        adapters: list[FakeAdapter] = []

        def factory() -> FakeAdapter:
            adapters.append(FakeAdapter())
            adapters[-1].delay = 0.01
            return adapters[-1]

        handle = ServerHandle("s", factory)
        assert adapters == []
        first, second = await asyncio.gather(_current(handle), _current(handle))
        assert first is second is adapters[0]
        assert adapters[0].connects == 1
        await handle.connect()
        assert len(adapters) == 1
        await handle.reconnect()
        assert adapters[0].closes == 1
        assert await _current(handle) is adapters[1]
        await handle.close()
        await handle.close()
        assert adapters[1].closes == 1
        with pytest.raises(ServerNotFoundError, match="server 's' is closed"):
            await _current(handle)
        with pytest.raises(ServerNotFoundError, match="server 's' is closed"):
            await handle.reconnect()
        assert len(adapters) == 2

    async def test_discard_only_retires_the_current_adapter(self) -> None:
        adapters: list[FakeAdapter] = []

        def factory() -> FakeAdapter:
            adapters.append(FakeAdapter())
            return adapters[-1]

        handle = ServerHandle("s", factory)
        stale = await _current(handle)
        await handle.reconnect()
        await handle.discard(stale)
        assert adapters[1].closes == 0
        assert await _current(handle) is adapters[1]
        await handle.discard(adapters[1])
        assert adapters[1].closes == 1
        assert await _current(handle) is adapters[2]

    async def test_awaits_async_factories(self) -> None:
        adapter = FakeAdapter()

        async def factory() -> FakeAdapter:
            return adapter

        handle = ServerHandle("s", factory)
        assert await _current(handle) is adapter
        await handle.close()

    async def test_rejects_factories_that_return_no_adapter(self) -> None:
        handle = ServerHandle("s", lambda: object())  # type: ignore[arg-type,return-value]
        with pytest.raises(ConfigurationError, match="does not subclass MCPAdapter"):
            await handle.connect()

    @pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
    async def test_a_failed_connection_is_closed_and_can_be_retried(
        self, asynchronous: bool
    ) -> None:
        adapters: list[FakeAdapter] = []

        def create() -> FakeAdapter:
            adapters.append(FakeAdapter())
            if len(adapters) == 1:
                adapters[-1].failures["connect"] = [ConnectionError("refused")]
            return adapters[-1]

        async def create_async() -> FakeAdapter:
            return create()

        handle = ServerHandle("s", create_async if asynchronous else create)
        with pytest.raises(ConnectionError, match="refused"):
            await handle.connect()
        assert adapters[0].closes == 1
        assert await _current(handle) is adapters[1]
        await handle.close()
        assert [adapter.closes for adapter in adapters] == [1, 1]

    async def test_a_failing_cleanup_keeps_the_connection_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        adapter = FakeAdapter()
        adapter.failures["connect"] = [ConnectionError("refused")]
        adapter.failures["close"] = [RuntimeError("stuck")]
        handle = ServerHandle("s", lambda: adapter)
        with (
            caplog.at_level(logging.WARNING, logger="mcp_capability_router"),
            pytest.raises(ConnectionError, match="refused"),
        ):
            await handle.connect()
        assert "after its connection failed also failed" in caplog.text

    async def test_a_reconnect_waits_for_the_operations_on_the_old_adapter(self) -> None:
        adapters: list[FakeAdapter] = []

        def factory() -> FakeAdapter:
            adapters.append(FakeAdapter())
            return adapters[-1]

        handle = ServerHandle("s", factory)
        async with handle.lease() as held:
            await handle.reconnect()
            assert held is adapters[0]
            assert adapters[0].closes == 0
            assert await _current(handle) is adapters[1]
        assert adapters[0].closes == 1
        await handle.discard(adapters[0])
        assert [adapter.closes for adapter in adapters] == [1, 0]
        async with handle.lease() as held:
            await handle.discard(held)
            assert adapters[1].closes == 0
        assert adapters[1].closes == 1
        await handle.close()

    async def test_concurrent_reconnects_share_one_connection(self) -> None:
        adapters: list[FakeAdapter] = []

        def factory() -> FakeAdapter:
            adapters.append(FakeAdapter())
            adapters[-1].delay = 0.01
            return adapters[-1]

        handle = ServerHandle("s", factory)
        await handle.connect()
        await asyncio.gather(*(handle.reconnect() for _ in range(5)))
        assert len(adapters) == 2
        assert adapters[0].closes == 1
        await handle.close()

    async def test_close_waits_for_leased_operations(self) -> None:
        adapter = FakeAdapter()
        handle = ServerHandle("s", lambda: adapter)
        leased = asyncio.Event()
        release = asyncio.Event()

        async def operation() -> None:
            async with handle.lease():
                leased.set()
                await release.wait()

        running = asyncio.create_task(operation())
        await leased.wait()
        closing = asyncio.create_task(handle.close())
        await asyncio.sleep(0)
        with pytest.raises(ServerNotFoundError, match="is closed"):
            await handle.connect()
        assert adapter.closes == 0
        assert not closing.done()
        release.set()
        await asyncio.gather(running, closing)
        assert adapter.closes == 1

    async def test_a_cancelled_close_closes_adapters_still_in_use(self) -> None:
        adapter = FakeAdapter()
        handle = ServerHandle("s", lambda: adapter)
        leased = asyncio.Event()

        async def operation() -> None:
            async with handle.lease():
                leased.set()
                await asyncio.Event().wait()

        running = asyncio.create_task(operation())
        await leased.wait()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await handle.close()
        await handle.close()
        assert adapter.closes == 1
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert adapter.closes == 1

    async def test_close_reports_and_retirement_logs_close_errors(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        first, second = FakeAdapter(), FakeAdapter()
        first.failures["close"] = [RuntimeError("retired")]
        second.failures["close"] = [RuntimeError("final")]
        handle = ServerHandle("s", iter([first, second]).__next__)
        await handle.connect()
        with caplog.at_level(logging.WARNING, logger="mcp_capability_router"):
            await handle.reconnect()
        assert "Closing a retired adapter of server 's' failed" in caplog.text
        with pytest.raises(ExceptionGroup) as raised:
            await handle.close()
        assert [str(error) for error in raised.value.exceptions] == ["final", "retired"]
        await handle.close()
        assert (first.closes, second.closes) == (1, 1)

    async def test_a_failed_reconnect_closes_the_unleased_adapter(self) -> None:
        adapters = _Adapters(fail_from=2)
        handle = ServerHandle("s", adapters)
        await handle.connect()
        with pytest.raises(ConnectionError, match="refused"):
            await handle.reconnect()
        assert [adapter.closes for adapter in adapters] == [1, 1]
        assert handle._retired == set()
        adapters.fail_from = None
        assert await _current(handle) is adapters[2]
        await handle.close()
        assert [adapter.closes for adapter in adapters] == [1, 1, 1]

    async def test_a_failed_reconnect_closes_a_leased_adapter_after_its_operations(
        self,
    ) -> None:
        adapters = _Adapters(fail_from=2)
        handle = ServerHandle("s", adapters)
        async with handle.lease() as held:
            with pytest.raises(ConnectionError, match="refused"):
                await handle.reconnect()
            assert held is adapters[0]
            assert adapters[0].closes == 0
        assert [adapter.closes for adapter in adapters] == [1, 1]
        assert handle._retired == set()
        await handle.close()

    async def test_consecutive_failed_reconnects_close_every_adapter_once(self) -> None:
        adapters = _Adapters(fail_from=2)
        handle = ServerHandle("s", adapters)
        await handle.connect()
        for _ in range(3):
            with pytest.raises(ConnectionError, match="refused"):
                await handle.reconnect()
        assert [adapter.closes for adapter in adapters] == [1, 1, 1, 1]
        await handle.close()
        assert [adapter.closes for adapter in adapters] == [1, 1, 1, 1]

    async def test_a_reconnect_during_the_first_connection_replaces_it(self) -> None:
        gate = asyncio.Event()
        adapters = _Adapters(gate=gate)
        handle = ServerHandle("s", adapters)
        connecting = asyncio.create_task(handle.connect())
        await adapters.started.wait()
        reconnecting = asyncio.create_task(handle.reconnect())
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(connecting, reconnecting)
        assert len(adapters) == 2
        assert adapters[0].closes == 1
        assert await _current(handle) is adapters[1]
        await handle.close()

    async def test_close_during_a_reconnect_closes_both_adapters(self) -> None:
        gate = asyncio.Event()
        adapters = _Adapters(gate=gate, gate_from=2)
        handle = ServerHandle("s", adapters)
        await handle.connect()
        reconnecting = asyncio.create_task(handle.reconnect())
        await adapters.started.wait()
        await handle.close()
        with pytest.raises(ServerNotFoundError, match="is closed"):
            await reconnecting
        assert [adapter.closes for adapter in adapters] == [1, 1]
        assert adapters[1].connects == 0
        assert handle._connecting is None
        with pytest.raises(ServerNotFoundError, match="is closed"):
            await handle.connect()

    async def test_a_partially_initialized_adapter_is_closed_when_connecting_fails(
        self,
    ) -> None:
        class Partial(FakeAdapter):
            def __init__(self) -> None:
                super().__init__()
                self.session: object | None = None

            async def connect(self) -> None:
                self.session = object()
                raise ConnectionError("handshake failed")

            async def close(self) -> None:
                await super().close()
                self.session = None

        adapter = Partial()
        handle = ServerHandle("s", lambda: adapter)
        with pytest.raises(ConnectionError, match="handshake failed"):
            await handle.connect()
        assert (adapter.closes, adapter.session) == (1, None)
        assert handle._current is None

    async def test_a_cancelled_waiter_does_not_cancel_the_shared_connection(self) -> None:
        gate = asyncio.Event()
        adapters = _Adapters(gate=gate)
        handle = ServerHandle("s", adapters)
        cancelled = asyncio.create_task(handle.connect())
        waiting = asyncio.create_task(handle.connect())
        await adapters.started.wait()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        gate.set()
        await waiting
        assert len(adapters) == 1
        assert adapters[0].connects == 1
        await handle.close()
        assert adapters[0].closes == 1

    async def test_close_cancels_a_connection_in_progress_and_closes_its_adapter(
        self,
    ) -> None:
        adapters = _Adapters(gate=asyncio.Event())
        handle = ServerHandle("s", adapters)
        connecting = asyncio.create_task(handle.connect())
        await adapters.started.wait()
        await handle.close()
        with pytest.raises(ServerNotFoundError, match="is closed"):
            await connecting
        assert (adapters[0].connects, adapters[0].closes) == (0, 1)

    async def test_a_cancelled_close_neither_completes_nor_repeats_the_adapter_close(
        self,
    ) -> None:
        adapter = _GatedClose()
        handle = ServerHandle("s", lambda: adapter)
        await handle.connect()
        first = asyncio.create_task(handle.close())
        await adapter.started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert adapter.cleaned == 0
        assert len(handle._retired) == 1
        second = asyncio.create_task(handle.close())
        adapter.release.set()
        await second
        assert (adapter.attempts, adapter.cleaned) == (1, 1)
        assert handle._retired == set()
        await handle.close()
        assert (adapter.attempts, adapter.cleaned) == (1, 1)

    async def test_concurrent_closes_share_one_adapter_close(self) -> None:
        adapter = _GatedClose()
        handle = ServerHandle("s", lambda: adapter)
        await handle.connect()
        closes = [asyncio.create_task(handle.close()) for _ in range(3)]
        await adapter.started.wait()
        adapter.release.set()
        await asyncio.gather(*closes)
        assert (adapter.attempts, adapter.cleaned) == (1, 1)

    async def test_a_cancelled_waiter_does_not_stop_the_shared_close(self) -> None:
        adapter = _GatedClose()
        handle = ServerHandle("s", lambda: adapter)
        await handle.connect()
        cancelled = asyncio.create_task(handle.close())
        waiting = asyncio.create_task(handle.close())
        await adapter.started.wait()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not waiting.done()
        adapter.release.set()
        await waiting
        assert (adapter.attempts, adapter.cleaned) == (1, 1)

    async def test_a_failed_close_is_reported_logged_and_not_retried(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        adapter = _GatedClose(failure=RuntimeError("socket stuck"))
        handle = ServerHandle("s", lambda: adapter)
        await handle.connect()
        adapter.release.set()
        with (
            caplog.at_level(logging.WARNING, logger="mcp_capability_router"),
            pytest.raises(RuntimeError, match="socket stuck"),
        ):
            await handle.close()
        assert "Closing a retired adapter of server 's' failed" in caplog.text
        assert (adapter.attempts, adapter.cleaned) == (1, 0)
        assert handle._retired == set()
        await handle.close()
        assert adapter.attempts == 1

    async def test_a_close_failing_after_its_waiter_is_cancelled_is_reported_later(
        self,
    ) -> None:
        adapter = _GatedClose(failure=RuntimeError("socket stuck"))
        handle = ServerHandle("s", lambda: adapter)
        await handle.connect()
        first = asyncio.create_task(handle.close())
        await adapter.started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        adapter.release.set()
        await _settled(handle)
        assert handle._retired == set()
        with pytest.raises(RuntimeError, match="socket stuck"):
            await handle.close()
        await handle.close()
        assert (adapter.attempts, adapter.cleaned) == (1, 0)

    async def test_concurrent_closes_all_report_the_shared_failure(self) -> None:
        adapter = _GatedClose(failure=RuntimeError("socket stuck"))
        handle = ServerHandle("s", lambda: adapter)
        await handle.connect()
        closes = [asyncio.create_task(handle.close()) for _ in range(3)]
        await adapter.started.wait()
        adapter.release.set()
        outcomes = await asyncio.gather(*closes, return_exceptions=True)
        assert [str(outcome) for outcome in outcomes] == ["socket stuck"] * 3
        await handle.close()
        assert adapter.attempts == 1

    async def test_repeated_cancellations_neither_restart_nor_lose_the_close(self) -> None:
        adapter = _GatedClose(failure=RuntimeError("socket stuck"))
        handle = ServerHandle("s", lambda: adapter)
        await handle.connect()
        for _ in range(3):
            waiter = asyncio.create_task(handle.close())
            await adapter.started.wait()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert not adapter.finished.is_set()
        survivor = asyncio.create_task(handle.close())
        adapter.release.set()
        with pytest.raises(RuntimeError, match="socket stuck"):
            await survivor
        await handle.close()
        assert adapter.attempts == 1

    async def test_a_leased_adapter_failing_to_close_after_a_reconnect_is_reported(
        self,
    ) -> None:
        old = _GatedClose(failure=RuntimeError("old adapter stuck"))
        new = FakeAdapter()
        handle = ServerHandle("s", iter([old, new]).__next__)
        async with handle.lease():
            await handle.reconnect()
            assert not old.started.is_set()
            old.release.set()
        assert old.finished.is_set()
        with pytest.raises(RuntimeError, match="old adapter stuck"):
            await handle.close()
        assert (old.attempts, new.closes) == (1, 1)

    async def test_a_cancelled_close_under_a_lease_reports_the_failure_later(self) -> None:
        adapter = _GatedClose(failure=RuntimeError("socket stuck"))
        handle = ServerHandle("s", lambda: adapter)
        retired: list[asyncio.Event] = []
        leased = asyncio.Event()
        release = asyncio.Event()

        async def operation() -> None:
            async with handle.observe() as (_, event):
                retired.append(event)
                leased.set()
                await release.wait()

        running = asyncio.create_task(operation())
        await leased.wait()
        closing = asyncio.create_task(handle.close())
        await retired[0].wait()
        assert not adapter.started.is_set()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        # Cancelling the wait starts the close under the operation.
        await adapter.started.wait()
        adapter.release.set()
        await _settled(handle)
        release.set()
        await running
        with pytest.raises(RuntimeError, match="socket stuck"):
            await handle.close()
        assert adapter.attempts == 1

    async def test_mixed_close_outcomes_report_every_failure_once(self) -> None:
        adapters = [
            _GatedClose(),
            _GatedClose(failure=RuntimeError("second")),
            _GatedClose(),
            _GatedClose(failure=RuntimeError("fourth")),
        ]
        for adapter in adapters:
            adapter.release.set()
        handle = ServerHandle("s", iter(adapters).__next__)
        await handle.connect()
        for _ in range(3):
            await handle.reconnect()
        with pytest.raises(ExceptionGroup) as raised:
            await handle.close()
        assert sorted(str(error) for error in raised.value.exceptions) == ["fourth", "second"]
        await handle.close()
        assert [(a.attempts, a.cleaned) for a in adapters] == [(1, 1), (1, 0), (1, 1), (1, 0)]

    async def test_a_close_cancelled_from_outside_starts_again(self) -> None:
        adapter = _GatedClose()
        handle = ServerHandle("s", lambda: adapter)
        await handle.connect()
        closing = asyncio.create_task(handle.close())
        await adapter.started.wait()
        (connection,) = handle._retired
        assert connection.closing is not None
        connection.closing.cancel()
        while adapter.attempts < 2:
            await adapter.restarted.wait()
            adapter.restarted.clear()
        assert not closing.done()
        adapter.release.set()
        await closing
        assert (adapter.attempts, adapter.cleaned) == (2, 1)
        assert handle._retired == set()

    async def test_a_retired_adapter_closes_after_its_last_lease(self) -> None:
        adapters: list[_GatedClose] = []

        def factory() -> _GatedClose:
            adapters.append(_GatedClose())
            adapters[-1].release.set()
            return adapters[-1]

        handle = ServerHandle("s", factory)
        async with handle.lease() as held:
            await handle.reconnect()
            assert held is adapters[0]
            assert not adapters[0].started.is_set()
        assert (adapters[0].attempts, adapters[0].cleaned) == (1, 1)
        assert handle._retired == set()
        await handle.close()
        assert [adapter.cleaned for adapter in adapters] == [1, 1]

    async def test_concurrent_lifecycle_operations_close_every_adapter_once(self) -> None:
        rng = random.Random(7)
        for _ in range(25):
            adapters = _Adapters()
            handle = ServerHandle("s", adapters)
            release = asyncio.Event()

            async def operation(
                handle: ServerHandle = handle, release: asyncio.Event = release
            ) -> None:
                async with handle.lease():
                    await release.wait()

            async def discard(handle: ServerHandle = handle) -> None:
                async with handle.lease() as adapter:
                    pass
                await handle.discard(adapter)

            actions = [operation, discard, handle.reconnect, handle.connect] * 3
            rng.shuffle(actions)
            tasks = [asyncio.create_task(action()) for action in actions]
            for _ in range(rng.randrange(4)):
                await asyncio.sleep(0)
            for task in rng.sample(tasks, k=4):
                task.cancel()
            closing = asyncio.create_task(handle.close())
            release.set()
            async with asyncio.timeout(5):
                await asyncio.gather(*tasks, return_exceptions=True)
                await closing
            assert all(adapter.closes == 1 for adapter in adapters)
            assert handle._retired == set()
            assert handle._current is None
            assert handle._connecting is None

    async def test_concurrent_discards_reconnects_and_close_close_each_adapter_once(
        self,
    ) -> None:
        adapters = _Adapters()
        handle = ServerHandle("s", adapters)
        current = await _current(handle)
        await asyncio.gather(
            handle.discard(current),
            handle.discard(current),
            handle.reconnect(),
            handle.reconnect(),
        )
        await asyncio.gather(handle.close(), handle.close())
        assert all(adapter.closes == 1 for adapter in adapters)


class _GatedClose(FakeAdapter):
    """An adapter whose close blocks on `release` before it cleans up.

    `attempts` counts calls of `close`, and `cleaned` the cleanups that
    completed; with `failure`, the close raises it instead of cleaning up.
    """

    def __init__(self, failure: Exception | None = None) -> None:
        super().__init__()
        self.failure = failure
        self.attempts = 0
        self.cleaned = 0
        self.started = asyncio.Event()
        self.restarted = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()

    async def close(self) -> None:
        self.attempts += 1
        self.started.set()
        self.restarted.set()
        try:
            await self.release.wait()
            if self.failure is not None:
                raise self.failure
            self.cleaned += 1
        finally:
            self.finished.set()


class _Adapters:
    """An adapter factory that records its adapters.

    Adapters from the `fail_from`-th on fail to connect; from the `gate_from`-th
    on, connecting waits for `gate`, after setting `started`.
    """

    def __init__(
        self,
        *,
        fail_from: int | None = None,
        gate: asyncio.Event | None = None,
        gate_from: int = 1,
    ) -> None:
        self.created: list[FakeAdapter] = []
        self.fail_from = fail_from
        self.gate = gate
        self.gate_from = gate_from
        self.started = asyncio.Event()

    def __call__(self) -> FakeAdapter:
        number = len(self.created) + 1
        factory = self

        class Adapter(FakeAdapter):
            async def connect(self) -> None:
                if factory.gate is not None and number >= factory.gate_from:
                    factory.started.set()
                    await factory.gate.wait()
                await super().connect()

        adapter = Adapter()
        if self.fail_from is not None and number >= self.fail_from:
            adapter.failures["connect"] = [ConnectionError("refused")]
        self.created.append(adapter)
        return adapter

    def __getitem__(self, index: int) -> FakeAdapter:
        return self.created[index]

    def __iter__(self) -> Iterator[FakeAdapter]:
        return iter(self.created)

    def __len__(self) -> int:
        return len(self.created)


class TestSources:
    async def test_discover_and_snapshot(self) -> None:
        capabilities: list[Capability] = [
            tool("s", "a", tags=frozenset({"x", "w"})),
            tool("s", "b"),
        ]
        capabilities.append(tool("s", "c", depends_on=frozenset({"s:tool:a"})))
        reconciled: list[list[Capability]] = []

        async def discover() -> list[Capability]:
            return capabilities

        async def reconcile(discovered: Sequence[Capability]) -> None:
            reconciled.append(list(discovered))

        source = CapabilitySource(discover, reconcile)
        result = await source.discover()
        await source.discover()
        assert reconciled == [capabilities]
        resources = list(result.resources)  # type: ignore[arg-type]
        assert [resource.resource_id for resource in resources] == [
            "s:tool:a",
            "s:tool:b",
            "s:tool:c",
        ]
        assert resources[0].metadata["tags"] == ("w", "x")
        assert resources[0].metadata["type"] == "tool"
        assert resources[0].dependencies is None
        assert resources[2].dependencies == frozenset({"s:tool:a"})
        snapshot = await source.snapshot(resources[0])
        assert snapshot.content is capabilities[0]
        assert source.take_error() is None

    async def test_remembers_the_last_discovery_error(self) -> None:
        async def discover() -> list[Capability]:
            raise ValueError("down")

        async def reconcile(discovered: Sequence[Capability]) -> None:
            raise AssertionError

        source = CapabilitySource(discover, reconcile)
        with pytest.raises(ValueError, match="down"):
            await source.discover()
        error = source.take_error()
        assert isinstance(error, ValueError)
        assert source.take_error() is None

    async def test_retries_reconciliation_until_it_succeeds(self) -> None:
        attempts: list[Sequence[Capability]] = []

        async def discover() -> list[Capability]:
            return [tool("s", "a")]

        async def reconcile(discovered: Sequence[Capability]) -> None:
            attempts.append(discovered)
            if len(attempts) == 1:
                raise OSError("registry unavailable")

        source = CapabilitySource(discover, reconcile)
        with pytest.raises(OSError, match="registry unavailable"):
            await source.discover()
        assert isinstance(source.take_error(), OSError)
        await source.discover()
        await source.discover()
        assert len(attempts) == 2

    async def test_registry_operation_applies_plans(self) -> None:
        registry = InMemoryRegistry()
        forgotten: list[str] = []

        async def forget(capability_ids: Collection[str]) -> None:
            forgotten.extend(capability_ids)

        operation = RegistryOperation(registry, forget)
        capability = tool("s", "a")
        resource = Resource("s:tool:a")
        request = RefreshRequest(requested_at=datetime.now(UTC))
        await operation(
            resource,
            ResourceSnapshot("s:tool:a", content=capability),
            PlanAction.REFRESH,
            request,
        )
        assert await registry.get("s:tool:a") is capability
        await operation(resource, None, PlanAction.DELETE, request)
        assert await registry.get("s:tool:a") is None
        assert forgotten == ["s:tool:a"]
        with pytest.raises(RuntimeError, match="no snapshot"):
            await operation(resource, None, PlanAction.REFRESH, request)
