from __future__ import annotations

import asyncio
import logging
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
    from collections.abc import Collection, Sequence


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
                raise RuntimeError("down")

            async def observe(self, *args: object) -> None:
                raise RuntimeError("down")

        with caplog.at_level(logging.ERROR, logger="mcp_capability_router"):
            await increment(Broken(), "x", 1, {})
            await observe(Broken(), "y", 1.0, {})
        assert [record.getMessage() for record in caplog.records] == [
            "Metrics sink failed to record x",
            "Metrics sink failed to record y",
        ]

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
        with pytest.raises(RuntimeError, match="final"):
            await handle.close()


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
