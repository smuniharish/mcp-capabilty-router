"""End-to-end tests against real MCP servers running in process through FastMCP."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.client.client import CallToolResult
from mcp import types
from mcp.client.subscriptions import ResourceUpdated, SubscriptionLost, ToolsListChanged
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError
from refresh_engine import RefreshMode, RefreshStatus

from mcp_capability_router import (
    AdapterPromptRequest,
    AdapterToolRequest,
    CapabilityRequest,
    CapabilityType,
    ExecuteRequest,
    FastMCPAdapter,
    FastMCPConfig,
    HealthState,
    InvalidRequestError,
    MCPAdapter,
    MCPRuntime,
    PromptRequest,
    RefreshError,
    RefreshPolicy,
    RefreshServersRequest,
    RegisterServerRequest,
    RegistryListRequest,
    ResiliencePolicy,
    Resource,
    ResourceTemplate,
    ResourceTemplateRequest,
    RetrieveRequest,
    RuntimeConfig,
    ServerConnectionError,
    ServerRequest,
    ToolExecutionError,
)
from mcp_capability_router._internal.servers import ServerHandle
from tests.support import capability_ids, demo_server

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator


@pytest.fixture
async def adapter() -> AsyncIterator[FastMCPAdapter]:
    instance = FastMCPAdapter(FastMCPConfig(target=demo_server()))
    await instance.connect()
    yield instance
    await instance.close()


class TestFastMCPAdapter:
    async def test_implements_the_adapter_contract(self, adapter: FastMCPAdapter) -> None:
        assert isinstance(adapter, MCPAdapter)
        assert isinstance(adapter.client, Client)
        await adapter.connect()

    async def test_uses_a_prebuilt_client_as_is(self) -> None:
        client = Client(demo_server())
        assert FastMCPAdapter(FastMCPConfig(target=client)).client is client

    async def test_passes_client_options_to_the_client(self) -> None:
        with pytest.raises(TypeError, match="not_an_option"):
            FastMCPAdapter(FastMCPConfig(target=demo_server(), client_options={"not_an_option": 1}))

    async def test_config_rejects_client_options_for_a_prebuilt_client(self) -> None:
        with pytest.raises(ValidationError, match=r"prebuilt fastmcp\.Client"):
            FastMCPConfig(target=Client(demo_server()), client_options={"timeout": 5})
        with pytest.raises(ValidationError, match=r"prebuilt fastmcp\.Client"):
            RegisterServerRequest(
                server_id="demo", target=Client(demo_server()), client_options={"timeout": 5}
            )
        with pytest.raises(ValidationError):
            FastMCPConfig(target=demo_server(), extra=1)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            FastMCPConfig(target=42)  # type: ignore[arg-type]

    async def test_lists_metadata_only(self, adapter: FastMCPAdapter) -> None:
        tools = await adapter.list_tools()
        resources = await adapter.list_resources()
        prompts = await adapter.list_prompts()
        assert sorted(tool.name for tool in tools) == ["add", "fail"]
        assert {resource.uri for resource in resources} == {
            "resource://notes/readme",
            "resource://images/pixel",
        }
        assert all(isinstance(resource, types.Resource) for resource in resources)
        assert [prompt.name for prompt in prompts] == ["summarize"]

    async def test_calls_tools(self, adapter: FastMCPAdapter) -> None:
        result = await adapter.call_tool(
            AdapterToolRequest(name="add", arguments={"a": 2, "b": 40})
        )
        assert isinstance(result, CallToolResult)
        assert not result.is_error
        assert (result.data, result.structured_content) == (42, {"result": 42})
        assert [block.text for block in result.content] == ["42"]  # type: ignore[union-attr]
        with pytest.raises(ToolExecutionError, match="no such record"):
            await adapter.call_tool(
                AdapterToolRequest(name="fail", arguments={"reason": "no such record"})
            )
        with pytest.raises(ToolExecutionError):
            await adapter.call_tool(AdapterToolRequest(name="add", arguments={"a": "not a number"}))
        with pytest.raises(ToolExecutionError, match="Unknown tool: 'missing'"):
            await adapter.call_tool(AdapterToolRequest(name="missing", arguments={}))

    async def test_reads_resources_and_renders_prompts(self, adapter: FastMCPAdapter) -> None:
        [text] = await adapter.read_resource("resource://notes/readme")
        assert isinstance(text, types.TextResourceContents)
        assert (text.text, text.mime_type) == ("# Hello", "text/markdown")
        [blob] = await adapter.read_resource("resource://images/pixel")
        assert isinstance(blob, types.BlobResourceContents)
        assert base64.b64decode(blob.blob) == b"\x89PNG\r\n"
        rendered = await adapter.get_prompt(
            AdapterPromptRequest(name="summarize", arguments={"topic": "MCP"})
        )
        assert isinstance(rendered, types.GetPromptResult)
        assert rendered.messages[0].content.text == "Summarize MCP in a neutral tone."  # type: ignore[union-attr]
        with pytest.raises(InvalidRequestError, match="Resource not found"):
            await adapter.read_resource("resource://missing")
        with pytest.raises(InvalidRequestError, match="Unknown prompt"):
            await adapter.get_prompt(AdapterPromptRequest(name="missing", arguments={}))

    async def test_lists_and_reads_resource_templates(self) -> None:
        server = FastMCP("weather")

        @server.resource("weather://{city}/current", mime_type="application/json")
        def current(city: str) -> dict[str, Any]:
            """Current weather for a city."""
            return {"city": city, "temp": 21}

        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="wx", target=server, refresh=RefreshPolicy(on_register=True)
                )
            )
            template = await runtime.resolve(
                CapabilityRequest(capability_id="wx:resource_template:weather://{city}/current")
            )
            assert isinstance(template, ResourceTemplate)
            assert (template.name, template.description, template.mime_type) == (
                "current",
                "Current weather for a city.",
                "application/json",
            )
            [contents] = await runtime.read_resource_template(
                ResourceTemplateRequest(
                    capability_id=template.capability_id, arguments={"city": "Oslo"}
                )
            )
            assert json.loads(contents.text) == {"city": "Oslo", "temp": 21}
        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        await adapter.connect()
        assert await adapter.list_resource_templates() == []
        await adapter.close()

    async def test_errors_without_text_name_the_tool(self) -> None:
        async def call_tool(*args: Any, **kwargs: Any) -> CallToolResult:
            return CallToolResult(content=[], structured_content=None, meta=None, is_error=True)

        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        adapter._client = SimpleNamespace(call_tool=call_tool)  # type: ignore[assignment]
        with pytest.raises(ToolExecutionError) as raised:
            await adapter.call_tool(AdapterToolRequest(name="broken", arguments={}))
        assert str(raised.value) == "tool 'broken' failed"

    async def test_passes_arguments_named_like_client_parameters(self) -> None:
        server = FastMCP("echo")

        @server.tool
        def apply(config: dict[str, int], timeout: str, name: str) -> dict[str, Any]:
            """Return the arguments."""
            return {"config": config, "timeout": timeout, "name": name}

        adapter = FastMCPAdapter(FastMCPConfig(target=server))
        await adapter.connect()
        arguments = {"config": {"replicas": 3}, "timeout": "x", "name": "n"}
        result = await adapter.call_tool(AdapterToolRequest(name="apply", arguments=arguments))
        assert result.structured_content == arguments
        await adapter.close()

    async def test_lists_only_the_kinds_a_server_offers(self) -> None:
        listed: list[str] = []

        async def resources() -> list[types.Resource]:
            listed.append("resources")
            return []

        async def prompts() -> list[types.Prompt]:
            raise MCPError(types.METHOD_NOT_FOUND, "Method not found")

        async def tools() -> list[types.Tool]:
            raise MCPError(types.INVALID_PARAMS, "bad cursor")

        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        adapter._client = SimpleNamespace(  # type: ignore[assignment]
            server_capabilities=types.ServerCapabilities(tools=None),
            list_tools=tools,
            list_resources=resources,
            list_prompts=prompts,
        )
        assert await adapter.list_tools() == []
        adapter._client.server_capabilities = None  # type: ignore[misc]
        assert await adapter.list_resources() == []
        assert await adapter.list_prompts() == []
        assert listed == ["resources"]
        with pytest.raises(InvalidRequestError, match="bad cursor"):
            await adapter.list_tools()

    async def test_reloads_tool_definitions_after_reconnecting(self) -> None:
        server = demo_server()
        adapter = FastMCPAdapter(FastMCPConfig(target=Client(server)))
        await adapter.connect()
        await adapter.list_tools()
        await adapter.call_tool(AdapterToolRequest(name="add", arguments={"a": 1, "b": 1}))
        await adapter.close()
        await adapter.close()
        await adapter.connect()
        message = await adapter.call_tool(
            AdapterToolRequest(name="add", arguments={"a": 1, "b": 2})
        )
        assert message.structured_content == {"result": 3}
        await adapter.close()

    async def test_session_is_shared_across_tasks(self) -> None:
        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        await asyncio.create_task(adapter.connect())
        results = await asyncio.gather(
            *(
                adapter.call_tool(
                    AdapterToolRequest(name="add", arguments={"a": index, "b": index})
                )
                for index in range(5)
            )
        )
        assert [message.data for message in results] == [2 * index for index in range(5)]
        await asyncio.create_task(adapter.close())
        assert not adapter.client.is_connected()


class _GatedExit:
    """Wraps a client's exit to block on `release` first, counting the exits."""

    def __init__(self, client: Client[Any], failure: Exception | None = None) -> None:
        self.exit = client.__aexit__
        self.failure = failure
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, *exc_info: object) -> None:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        if self.failure is not None:
            raise self.failure
        await self.exit(*exc_info)


class TestFastMCPAdapterClose:
    async def test_a_cancelled_close_leaves_the_session_closing_until_its_exit_returns(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        await adapter.connect()
        gated = _GatedExit(adapter.client)
        monkeypatch.setattr(adapter.client, "__aexit__", gated)
        first = asyncio.create_task(adapter.close())
        await gated.started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert adapter.client.is_connected()
        assert adapter._connected
        second = asyncio.create_task(adapter.close())
        gated.release.set()
        await second
        assert not adapter.client.is_connected()
        assert not adapter._connected
        await adapter.close()
        assert gated.calls == 1

    async def test_concurrent_closes_exit_the_client_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        await adapter.connect()
        gated = _GatedExit(adapter.client)
        monkeypatch.setattr(adapter.client, "__aexit__", gated)
        closes = [asyncio.create_task(adapter.close()) for _ in range(3)]
        await gated.started.wait()
        gated.release.set()
        await asyncio.gather(*closes)
        assert gated.calls == 1
        assert not adapter.client.is_connected()

    async def test_a_failed_exit_is_reported_by_every_close(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        await adapter.connect()
        gated = _GatedExit(adapter.client, failure=RuntimeError("transport stuck"))
        gated.release.set()
        monkeypatch.setattr(adapter.client, "__aexit__", gated)
        for _ in range(2):
            with pytest.raises(RuntimeError, match="transport stuck"):
                await adapter.close()
        assert gated.calls == 1
        assert adapter._connected
        await gated.exit(None, None, None)
        assert not adapter.client.is_connected()

    async def test_an_exit_cancelled_from_outside_runs_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        await adapter.connect()
        gated = _GatedExit(adapter.client)
        monkeypatch.setattr(adapter.client, "__aexit__", gated)
        first = asyncio.create_task(adapter.close())
        await gated.started.wait()
        assert adapter._closing is not None
        adapter._closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert adapter._connected
        gated.release.set()
        await adapter.close()
        assert gated.calls == 2
        assert not adapter.client.is_connected()

    async def test_a_server_handle_closes_a_real_session_after_a_cancelled_close(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        handle = ServerHandle("demo", lambda: adapter)
        await handle.connect()
        gated = _GatedExit(adapter.client)
        monkeypatch.setattr(adapter.client, "__aexit__", gated)
        first = asyncio.create_task(handle.close())
        await gated.started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert adapter.client.is_connected()
        second = asyncio.create_task(handle.close())
        gated.release.set()
        await second
        assert gated.calls == 1
        assert not adapter.client.is_connected()


async def _collect(adapter: FastMCPAdapter, count: int) -> list[CapabilityType]:
    kinds: list[CapabilityType] = []
    async with asyncio.timeout(5), contextlib.aclosing(adapter.changes()) as changes:
        async for kind in changes:
            kinds.append(kind)
            if len(kinds) == count:
                break
    return kinds


def _announcing_server() -> FastMCP:
    server = demo_server()

    @server.tool
    async def announce(ctx: Context) -> str:
        """Announce changed tool and prompt lists from within a request."""
        await ctx.send_notification(
            types.ResourceUpdatedNotification(
                params=types.ResourceUpdatedNotificationParams(uri="resource://notes/readme")
            )
        )
        await ctx.send_notification(types.ToolListChangedNotification())
        await ctx.send_notification(types.PromptListChangedNotification())
        return "announced"

    return server


class TestServerChanges:
    async def test_reports_the_lists_that_a_server_publishes_as_changed(self) -> None:
        server = demo_server()
        adapter = FastMCPAdapter(FastMCPConfig(target=server))
        await adapter.connect()
        try:
            collecting = asyncio.create_task(_collect(adapter, 3))
            await asyncio.sleep(0.2)
            await server.notify_tools_changed()
            await server.notify_resources_changed()
            await server.notify_prompts_changed()
            assert await collecting == [
                CapabilityType.TOOL,
                CapabilityType.RESOURCE,
                CapabilityType.PROMPT,
            ]
        finally:
            await adapter.close()

    async def test_reports_announcements_on_handshake_era_connections(self) -> None:
        handled: list[str] = []

        async def handler(message: object) -> None:
            handled.append(type(message).__name__)

        adapter = FastMCPAdapter(
            FastMCPConfig(
                target=_announcing_server(),
                client_options={"mode": "legacy", "message_handler": handler},
            )
        )
        await adapter.connect()
        try:
            collecting = asyncio.create_task(_collect(adapter, 2))
            await asyncio.sleep(0.05)
            await adapter.call_tool(AdapterToolRequest(name="announce", arguments={}))
            assert await collecting == [CapabilityType.TOOL, CapabilityType.PROMPT]
            assert handled == [
                "ResourceUpdatedNotification",
                "ToolListChangedNotification",
                "PromptListChangedNotification",
            ]
        finally:
            await adapter.close()

    async def test_prebuilt_handshake_era_clients_report_no_changes(self) -> None:
        adapter = FastMCPAdapter(FastMCPConfig(target=Client(_announcing_server(), mode="legacy")))
        await adapter.connect()
        try:
            assert await _collect(adapter, 1) == []
        finally:
            await adapter.close()

    async def test_watches_only_the_lists_that_the_server_announces(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        await adapter.connect()
        try:
            monkeypatch.setattr(Client, "server_capabilities", types.ServerCapabilities())
            assert await _collect(adapter, 1) == []
        finally:
            await adapter.close()

    async def test_translates_a_lost_stream_and_skips_other_events(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = FastMCPAdapter(FastMCPConfig(target=demo_server()))
        failure: Exception = SubscriptionLost("stream closed")
        requested: list[dict[str, bool]] = []

        @contextlib.asynccontextmanager
        async def listen(**lists: bool) -> AsyncGenerator[AsyncIterator[object], None]:
            requested.append(lists)

            async def events() -> AsyncIterator[object]:
                yield ResourceUpdated(uri="resource://notes/readme")
                yield ToolsListChanged()
                raise failure

            yield events()

        monkeypatch.setattr(adapter.client, "listen", listen)
        kinds: list[CapabilityType] = []

        async def drain() -> None:
            # A loop rather than a comprehension keeps the kinds yielded before a failure.
            async for kind in adapter.changes():
                kinds.append(kind)  # noqa: PERF401

        with pytest.raises(ServerConnectionError, match="stream closed"):
            await drain()
        assert kinds == [CapabilityType.TOOL]
        assert requested == [
            {
                "tools_list_changed": True,
                "resources_list_changed": True,
                "prompts_list_changed": True,
            }
        ]
        failure = RuntimeError("unrecognized")
        with pytest.raises(RuntimeError, match="unrecognized"):
            await drain()

    async def test_the_runtime_refreshes_when_the_server_announces_a_change(self) -> None:
        server = demo_server()
        watching = RefreshPolicy(on_register=True, on_server_change=True)
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(server_id="demo", target=server, refresh=watching)
            )

            @server.tool
            def added() -> str:
                """A tool added after registration."""
                return "added"

            # Announcements sent before the subscription starts are not delivered.
            async with asyncio.timeout(10):
                while await runtime.registry.get("demo:tool:added") is None:
                    await server.notify_tools_changed()
                    await asyncio.sleep(0.05)

    async def test_announced_templates_prompts_and_removals_reach_the_registry(self) -> None:
        server = demo_server()
        watching = RefreshPolicy(on_register=True, on_server_change=True)
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(server_id="demo", target=server, refresh=watching)
            )

            @server.resource("notes://{name}", description="A note by name")
            def note(name: str) -> str:
                return f"note {name}"

            @server.prompt(description="Draft a reply")
            def reply(topic: str) -> str:
                return f"Reply about {topic}."

            server.local_provider.remove_tool("fail")

            async def current() -> tuple[list[str], list[str], list[str]]:
                return (
                    [
                        c.name
                        for c in await runtime.registry.list(
                            RegistryListRequest(type=CapabilityType.TOOL)
                        )
                    ],
                    [
                        c.name
                        for c in await runtime.registry.list(
                            RegistryListRequest(type=CapabilityType.RESOURCE_TEMPLATE)
                        )
                    ],
                    [
                        c.name
                        for c in await runtime.registry.list(
                            RegistryListRequest(type=CapabilityType.PROMPT)
                        )
                    ],
                )

            # Announcements sent before the subscription starts are not delivered.
            async with asyncio.timeout(10):
                while await current() != (["add"], ["note"], ["summarize", "reply"]):
                    await server.notify_resources_changed()
                    await server.notify_prompts_changed()
                    await server.notify_tools_changed()
                    await asyncio.sleep(0.05)

    async def test_the_runtime_subscribes_once_to_a_server_without_announcements(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        subscriptions: list[FastMCPAdapter] = []
        subscribed = [asyncio.Event(), asyncio.Event()]
        subscribe = FastMCPAdapter.changes

        def changes(self: FastMCPAdapter) -> AsyncGenerator[CapabilityType, None]:
            subscriptions.append(self)
            subscribed[min(len(subscriptions), 2) - 1].set()
            return subscribe(self)

        monkeypatch.setattr(FastMCPAdapter, "changes", changes)
        monkeypatch.setattr(Client, "server_capabilities", types.ServerCapabilities())
        watching = RefreshPolicy(on_register=False, on_server_change=True)
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(server_id="demo", target=demo_server(), refresh=watching)
            )
            async with asyncio.timeout(5):
                await subscribed[0].wait()
            for _ in range(200):
                await asyncio.sleep(0)
            assert len(subscriptions) == 1
            await runtime.reconnect(ServerRequest(server_id="demo"))
            async with asyncio.timeout(5):
                await subscribed[1].wait()
            for _ in range(200):
                await asyncio.sleep(0)
            assert len(subscriptions) == 2
        assert not any(
            task.get_name().startswith("mcp-capability-router:demo:")
            for task in asyncio.all_tasks()
            if not task.done()
        )


class TestRuntimeWithFastMCP:
    async def test_full_routing_flow(self) -> None:
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="demo",
                    target=demo_server(),
                    refresh=RefreshPolicy(on_register=True),
                )
            )
            capabilities = await runtime.retrieve(RetrieveRequest(query="", limit=10))
            assert capability_ids(capabilities) == [
                "demo:prompt:summarize",
                "demo:resource:resource://images/pixel",
                "demo:resource:resource://notes/readme",
                "demo:tool:add",
                "demo:tool:fail",
            ]
            [best] = await runtime.retrieve(RetrieveRequest(query="add two numbers", limit=1))
            assert best.capability_id == "demo:tool:add"
            assert best.tags == frozenset({"math"})
            assert best.metadata["annotations"] == {"read_only_hint": True}
            message = await runtime.execute(
                ExecuteRequest(capability_id="demo:tool:add", arguments={"a": 20, "b": 22})
            )
            assert message.structured_content == {"result": 42}
            with pytest.raises(ToolExecutionError):
                await runtime.execute(
                    ExecuteRequest(capability_id="demo:tool:fail", arguments={"reason": "nope"})
                )
            assert await runtime.health(ServerRequest(server_id="demo")) is HealthState.HEALTHY
            readme = await runtime.resolve(
                CapabilityRequest(capability_id="demo:resource:resource://notes/readme")
            )
            assert isinstance(readme, Resource)
            assert readme.mime_type == "text/markdown"
            [contents] = await runtime.read_resource(
                CapabilityRequest(capability_id=readme.capability_id)
            )
            assert contents.text == "# Hello"
            rendered = await runtime.get_prompt(
                PromptRequest(capability_id="demo:prompt:summarize", arguments={"topic": "MCP"})
            )
            assert rendered.messages[0].content.text.startswith("Summarize MCP")

    async def test_client_options_configure_the_client_of_each_connection(self) -> None:
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="demo",
                    target=demo_server(),
                    client_options={"timeout": 30},
                )
            )
            await runtime.connect(ServerRequest(server_id="demo"))
            [result] = (await runtime.refresh(RefreshServersRequest(server_ids=("demo",)))).values()
            assert result.status is RefreshStatus.SUCCESS
            message = await runtime.execute(
                ExecuteRequest(capability_id="demo:tool:add", arguments={"a": 1, "b": 2})
            )
            assert message.structured_content == {"result": 3}

    async def test_refresh_follows_server_changes(self) -> None:
        server = demo_server()
        demo = RefreshServersRequest(server_ids=("demo",))
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="demo", target=server, refresh=RefreshPolicy(on_register=True)
                )
            )

            def subtract(a: int, b: int) -> int:
                """Subtract two integers."""
                return a - b

            server.add_tool(subtract)
            result = (await runtime.refresh(demo))["demo"]
            assert (result.status, result.added_count) == (RefreshStatus.SUCCESS, 1)
            message = await runtime.execute(
                ExecuteRequest(capability_id="demo:tool:subtract", arguments={"a": 5, "b": 3})
            )
            assert message.structured_content == {"result": 2}
            full = demo.model_copy(update={"mode": RefreshMode.FULL})
            result = (await runtime.refresh(full))["demo"]
            assert result.refreshed_count == 6

    async def test_unreachable_servers_fail_with_connection_errors(self) -> None:
        config = RuntimeConfig(resilience=ResiliencePolicy(operation_timeout=30))
        async with MCPRuntime(config) as runtime:
            await runtime.register(
                RegisterServerRequest(server_id="offline", target="http://127.0.0.1:9/mcp")
            )
            with pytest.raises(ExceptionGroup) as raised:
                await runtime.refresh(RefreshServersRequest(server_ids=("offline",)))
            [error] = raised.value.exceptions
            assert isinstance(error, RefreshError)
            assert isinstance(error.__cause__, ServerConnectionError)
            health = await runtime.health(ServerRequest(server_id="offline"))
            assert health is HealthState.DEGRADED
