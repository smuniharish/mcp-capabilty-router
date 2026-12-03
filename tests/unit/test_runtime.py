from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import pytest
import refresh_engine
from mcp import types
from purgatory import AsyncCircuitBreakerFactory
from pydantic import ValidationError
from refresh_engine import RefreshMode, RefreshRequest, RefreshStatus, TagSelector, TriggerSource

from mcp_capability_router import (
    AdapterToolRequest,
    Capability,
    CapabilityNotFoundError,
    CapabilityRequest,
    CapabilityTypeError,
    ConfigurationError,
    ExecuteRequest,
    HealthState,
    InMemoryRegistry,
    InvalidRequestError,
    LoomRetriever,
    MCPRuntime,
    PromptRequest,
    RefreshError,
    RefreshPolicy,
    RefreshServersRequest,
    RegisterServerRequest,
    RegistryListRequest,
    ResiliencePolicy,
    ResolveToolRequest,
    ResourceTemplate,
    ResourceTemplateRequest,
    RetrieveRequest,
    RoutedTool,
    RoutedToolConfig,
    RouteToolsRequest,
    RuntimeClosedError,
    RuntimeConfig,
    ServerConnectionError,
    ServerNotFoundError,
    ServerRequest,
    Tool,
    ToolRequest,
)
from tests.support import (
    FakeAdapter,
    Gate,
    capability_ids,
    mcp_prompt,
    mcp_resource,
    mcp_template,
    mcp_tool,
    settle,
    tool,
)

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Callable,
        Collection,
        Iterable,
        Mapping,
        Sequence,
    )

    from mcp_capability_router import MCPAdapter


ON_REGISTER = RefreshPolicy(on_register=True)


def catalog() -> FakeAdapter:
    return FakeAdapter(
        tools=[
            mcp_tool("search", "Search records"),
            mcp_tool("delete", "Delete a record"),
        ],
        resources=[mcp_resource("file:///guide.md", "guide", "User guide")],
        prompts=[
            mcp_prompt(
                "summarize",
                "Summarize text",
                arguments=[types.PromptArgument(name="text", required=True)],
            )
        ],
    )


def broken() -> FakeAdapter:
    adapter = catalog()
    adapter.failures["list_tools"] = [ServerConnectionError("down")]
    return adapter


class Factory:
    """Creates adapters on demand and remembers them."""

    def __init__(self) -> None:
        self.adapters: list[FakeAdapter] = []

    def __call__(self) -> FakeAdapter:
        self.adapters.append(catalog())
        return self.adapters[-1]


async def register(
    runtime: MCPRuntime,
    server_id: str,
    factory: Callable[[], MCPAdapter] | None = None,
    **fields: Any,
) -> None:
    await runtime.register(
        RegisterServerRequest(server_id=server_id, adapter_factory=factory or Factory(), **fields)
    )


def request(server_id: str) -> ServerRequest:
    return ServerRequest(server_id=server_id)


def retrieve(query: str, **fields: Any) -> RetrieveRequest:
    return RetrieveRequest(query=query, **fields)


def execute(capability_id: str, arguments: Mapping[str, Any] | None = None) -> ExecuteRequest:
    return ExecuteRequest(capability_id=capability_id, arguments=arguments or {})


@pytest.fixture
async def runtime() -> AsyncIterator[MCPRuntime]:
    async with MCPRuntime() as instance:
        yield instance


class TestConstruction:
    @pytest.mark.parametrize("argument", ["registry", "retriever", "metrics"])
    def test_rejects_objects_without_the_contract(self, argument: str) -> None:
        fields: dict[str, Any] = {argument: object()}
        with pytest.raises(ValidationError, match=argument):
            RuntimeConfig(**fields)

    async def test_defaults_and_custom_collaborators(self) -> None:
        async with MCPRuntime() as default:
            assert isinstance(default.registry, InMemoryRegistry)
            assert isinstance(default.retriever, LoomRetriever)
            assert default.config == RuntimeConfig()
            assert default.servers == ()
            assert not default.closed
        assert default.closed
        registry, retriever = InMemoryRegistry(), LoomRetriever()
        config = RuntimeConfig(registry=registry, retriever=retriever)
        async with MCPRuntime(config) as custom:
            assert custom.registry is registry
            assert custom.retriever is retriever
            assert custom.config is config


class TestRegistration:
    async def test_registration_is_lazy(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory)
        assert runtime.servers == ("crm",)
        assert factory.adapters == []
        assert await runtime.registry.list() == []

    async def test_rejects_taken_ids(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm")
        with pytest.raises(ConfigurationError, match="already registered"):
            await register(runtime, "crm")

    async def test_refresh_on_register(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm", refresh=ON_REGISTER)
        assert len(await runtime.registry.list()) == 4

    async def test_failed_refresh_on_register_undoes_the_registration(
        self, runtime: MCPRuntime
    ) -> None:
        with pytest.raises(RefreshError) as raised:
            await register(runtime, "crm", broken, refresh=ON_REGISTER)
        assert isinstance(raised.value.__cause__, ServerConnectionError)
        assert raised.value.result.status is RefreshStatus.FAILED
        assert runtime.servers == ()
        await register(runtime, "crm")

    async def test_cleanup_failures_are_logged_without_hiding_the_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class StickyRegistry(InMemoryRegistry):
            async def remove_server(self, server_id: str) -> None:
                raise OSError("disk full")

        async with MCPRuntime(RuntimeConfig(registry=StickyRegistry())) as runtime:
            with (
                caplog.at_level(logging.ERROR, logger="mcp_capability_router"),
                pytest.raises(RefreshError),
            ):
                await register(runtime, "crm", broken, refresh=ON_REGISTER)
        assert "failed registration of server 'crm'" in caplog.text

    async def test_unregister_forgets_capabilities_and_closes(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory, refresh=ON_REGISTER)
        await runtime.unregister(request("crm"))
        assert runtime.servers == ()
        assert await runtime.registry.list() == []
        assert factory.adapters[0].closes == 1
        with pytest.raises(ServerNotFoundError):
            await runtime.unregister(request("crm"))

    async def test_connect_and_reconnect(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory)
        await runtime.connect(request("crm"))
        await runtime.connect(request("crm"))
        assert len(factory.adapters) == 1
        await runtime.reconnect(request("crm"))
        assert len(factory.adapters) == 2
        assert factory.adapters[0].closes == 1
        with pytest.raises(ServerNotFoundError):
            await runtime.connect(request("other"))


class TestRefresh:
    async def test_refresh_reconciles_the_registry(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory)
        result = (await runtime.refresh(RefreshServersRequest(server_ids=("crm",))))["crm"]
        assert (result.status, result.added_count) == (RefreshStatus.SUCCESS, 4)
        assert result.request.trigger is TriggerSource.MANUAL
        factory.adapters[0].tools = [mcp_tool("search", "Search records and files")]
        results = await runtime.refresh(
            RefreshServersRequest(server_ids=("crm",), mode=RefreshMode.FULL)
        )
        assert (results["crm"].modified_count, results["crm"].deleted_count) == (1, 1)
        assert "crm:tool:delete" not in capability_ids(await runtime.registry.list())

    async def test_targeted_refreshes(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm")
        results = await runtime.refresh(
            RefreshServersRequest(resource_ids=frozenset({"crm:tool:search"}))
        )
        assert list(results) == ["crm"]
        assert (results["crm"].request.mode, results["crm"].refreshed_count) == (
            RefreshMode.TARGETED,
            1,
        )
        results = await runtime.refresh(
            RefreshServersRequest(server_ids=("crm",), selector=TagSelector("tool", key="type"))
        )
        assert results["crm"].refreshed_count == 2

    async def test_resource_ids_are_grouped_per_server(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm")
        await register(runtime, "erp")
        await register(runtime, "idle")
        results = await runtime.refresh(
            RefreshServersRequest(
                resource_ids=frozenset(
                    {"crm:tool:search", "crm:tool:delete", "erp:prompt:summarize"}
                ),
                correlation_id="job-1",
            )
        )
        assert sorted(results) == ["crm", "erp"]
        assert results["crm"].request.resource_ids == {"crm:tool:search", "crm:tool:delete"}
        assert results["erp"].request.resource_ids == {"erp:prompt:summarize"}
        assert results["crm"].request.correlation_id == "job-1"
        assert sorted(capability_ids(await runtime.registry.list())) == [
            "crm:tool:delete",
            "crm:tool:search",
            "erp:prompt:summarize",
        ]
        with pytest.raises(ServerNotFoundError):
            await runtime.refresh(
                RefreshServersRequest(resource_ids=frozenset({"missing:tool:search"}))
            )

    async def test_failed_discovery_raises_with_its_cause(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory)
        await runtime.connect(request("crm"))
        factory.adapters[0].failures["list_prompts"] = [ValueError("listing failed")]
        with pytest.raises(ExceptionGroup) as raised:
            await runtime.refresh(RefreshServersRequest(server_ids=("crm",)))
        [error] = raised.value.exceptions
        assert isinstance(error, RefreshError)
        assert "refresh of server 'crm' failed" in str(error)
        assert isinstance(error.__cause__, ValueError)

    async def test_failed_discovery_keeps_the_known_capabilities(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory)
        await runtime.refresh()
        known = sorted(capability_ids(await runtime.registry.list()))
        factory.adapters[0].failures["list_tools"] = [ValueError("listing failed")]
        with pytest.raises(ExceptionGroup):
            await runtime.refresh()
        assert sorted(capability_ids(await runtime.registry.list())) == known
        found = await runtime.retrieve(retrieve("search records", server_id="crm"))
        assert "crm:tool:search" in capability_ids(found)

    async def test_concurrent_refreshes_converge_on_the_catalog(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory)
        await runtime.refresh()
        adapter = factory.adapters[0]
        adapter.tools = [tool for tool in adapter.tools if tool.name != "delete"]
        adapter.tools.append(mcp_tool("merge", "Merge two records"))
        results = await asyncio.gather(*(runtime.refresh() for _ in range(5)))
        assert all(result["crm"].status is RefreshStatus.SUCCESS for result in results)
        ids = capability_ids(await runtime.registry.list())
        assert len(ids) == len(set(ids))
        assert "crm:tool:delete" not in ids
        assert "crm:tool:merge" in ids
        found = await runtime.retrieve(retrieve("delete a record", limit=10))
        assert "crm:tool:delete" not in capability_ids(found)

    async def test_cancelled_refresh_leaves_the_catalog_intact(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory)
        await runtime.refresh()
        known = sorted(capability_ids(await runtime.registry.list()))
        adapter = factory.adapters[0]
        adapter.tools.append(mcp_tool("merge", "Merge two records"))
        listing, original = asyncio.Event(), adapter.list_tools

        async def stalled() -> list[types.Tool]:
            listing.set()
            await asyncio.Event().wait()
            return await original()

        adapter.list_tools = stalled  # type: ignore[method-assign]
        refreshing = asyncio.create_task(runtime.refresh())
        await listing.wait()
        refreshing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refreshing
        assert sorted(capability_ids(await runtime.registry.list())) == known
        adapter.list_tools = original  # type: ignore[method-assign]
        await runtime.refresh()
        assert "crm:tool:merge" in capability_ids(await runtime.registry.list())

    async def test_refresh_all_servers(self, runtime: MCPRuntime) -> None:
        await register(runtime, "a")
        await register(runtime, "b")
        results = await runtime.refresh()
        assert sorted(results) == ["a", "b"]
        assert all(result.status is RefreshStatus.SUCCESS for result in results.values())
        await register(runtime, "c", broken)
        with pytest.raises(ExceptionGroup) as raised:
            await runtime.refresh()
        assert [type(error) for error in raised.value.exceptions] == [RefreshError]

    async def test_refresh_all_propagates_base_exceptions(self, runtime: MCPRuntime) -> None:
        class Abort(BaseException):
            pass

        def aborting() -> FakeAdapter:
            adapter = catalog()
            adapter.failures["list_tools"] = [Abort()]
            return adapter

        await register(runtime, "a", aborting)
        with pytest.raises(Abort):
            await runtime.refresh()

    async def test_engine_configuration_errors_are_translated(
        self, runtime: MCPRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def reject(request: RefreshRequest) -> None:
            raise refresh_engine.ConfigurationError("rejected")

        await register(runtime, "crm")
        monkeypatch.setattr(runtime._servers["crm"].engine, "refresh", reject)
        with pytest.raises(ExceptionGroup) as raised:
            await runtime.refresh()
        [error] = raised.value.exceptions
        assert isinstance(error, ConfigurationError)
        assert isinstance(error.__cause__, refresh_engine.ConfigurationError)

    async def test_refresh_of_a_closed_engine(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm")
        server = runtime._servers["crm"]
        await server.engine.close()
        with pytest.raises(ExceptionGroup) as raised:
            await runtime.refresh()
        [error] = raised.value.exceptions
        assert isinstance(error, ServerNotFoundError)
        assert "unregistered during the refresh" in str(error)
        await runtime.close()
        with pytest.raises(RuntimeClosedError):
            await runtime._refresh(server, RefreshRequest())


class TestRetrieval:
    async def test_retrieve_filters(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm", refresh=ON_REGISTER)
        assert capability_ids(await runtime.retrieve(retrieve("search records", limit=1))) == [
            "crm:tool:search"
        ]
        assert capability_ids(await runtime.retrieve(retrieve("guide", type="resource"))) == [
            "crm:resource:file:///guide.md"
        ]
        assert await runtime.retrieve(retrieve("guide", type="prompt")) == []
        with pytest.raises(ServerNotFoundError):
            await runtime.retrieve(retrieve("x", server_id="other"))

    async def test_retrieve_returns_matches_without_refreshing(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(
            runtime, "crm", factory, refresh=RefreshPolicy(on_register=True, on_query_miss=True)
        )
        calls = len(factory.adapters[0].calls)
        assert capability_ids(await runtime.retrieve(retrieve("search", limit=1))) == [
            "crm:tool:search"
        ]
        assert len(factory.adapters[0].calls) == calls

    async def test_retrieve_refreshes_policy_and_hinted_servers_on_a_miss(
        self, runtime: MCPRuntime
    ) -> None:
        await register(runtime, "a", refresh=RefreshPolicy(on_query_miss=True))
        await register(runtime, "b")
        found = await runtime.retrieve(retrieve("search", limit=5))
        assert capability_ids(found) == ["a:tool:search"]
        found = await runtime.retrieve(retrieve("delete", server_id="b", refresh_servers=("b",)))
        assert capability_ids(found) == ["b:tool:delete"]
        assert await runtime.retrieve(retrieve("nothing matches", server_id="a")) == []
        await register(runtime, "c")
        assert await runtime.retrieve(retrieve("search", server_id="c")) == []
        with pytest.raises(ServerNotFoundError):
            await runtime.retrieve(retrieve("x", refresh_servers=("missing",)))

    async def test_retrieve_logs_failed_refreshes(
        self, runtime: MCPRuntime, caplog: pytest.LogCaptureFixture
    ) -> None:
        await register(runtime, "crm", broken, refresh=RefreshPolicy(on_query_miss=True))
        with caplog.at_level(logging.WARNING, logger="mcp_capability_router"):
            assert await runtime.retrieve(retrieve("search")) == []
        assert "Automatic query refresh of server 'crm' failed" in caplog.text


class TestOperations:
    async def test_execute_read_and_render(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory, refresh=ON_REGISTER)
        assert await runtime.execute(execute("crm:tool:search", {"q": "x"})) == {
            "tool": "search",
            "arguments": {"q": "x"},
        }
        assert await runtime.execute(execute("crm:tool:search")) == {
            "tool": "search",
            "arguments": {},
        }
        contents = await runtime.read_resource(
            CapabilityRequest(capability_id="crm:resource:file:///guide.md")
        )
        assert contents == "contents of file:///guide.md"
        rendered = await runtime.get_prompt(
            PromptRequest(capability_id="crm:prompt:summarize", arguments={"text": "hello"})
        )
        assert rendered == "prompt summarize with {'text': 'hello'}"
        resolved = await runtime.resolve(CapabilityRequest(capability_id="crm:tool:search"))
        assert isinstance(resolved, Tool)
        assert factory.adapters[0].connects == 1

    async def test_type_and_argument_errors(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm", refresh=ON_REGISTER)
        with pytest.raises(CapabilityNotFoundError, match="refresh its server first"):
            await runtime.execute(execute("crm:tool:missing"))
        with pytest.raises(CapabilityTypeError, match="is a resource, not a tool"):
            await runtime.execute(execute("crm:resource:file:///guide.md"))
        with pytest.raises(CapabilityTypeError, match="not a resource"):
            await runtime.read_resource(CapabilityRequest(capability_id="crm:tool:search"))
        with pytest.raises(CapabilityTypeError, match="not a prompt"):
            await runtime.get_prompt(PromptRequest(capability_id="crm:tool:search"))
        with pytest.raises(CapabilityTypeError, match="not a resourcetemplate"):
            await runtime.read_resource_template(
                ResourceTemplateRequest(capability_id="crm:tool:search")
            )
        with pytest.raises(InvalidRequestError, match="requires the arguments"):
            await runtime.get_prompt(PromptRequest(capability_id="crm:prompt:summarize"))

    async def test_reads_resources_of_resource_templates(self, runtime: MCPRuntime) -> None:
        adapter = FakeAdapter(
            templates=[
                mcp_template(
                    "weather://{city}/current{?units}",
                    "current",
                    description="Current weather",
                    mime_type="application/json",
                    annotations=types.Annotations(priority=0.5),
                    _meta={"fastmcp": {"tags": ["weather"]}},
                ),
                mcp_template("files://{+root}/{names}", "files"),
                mcp_template("broken://{", "broken"),
            ]
        )
        await register(runtime, "wx", lambda: adapter, refresh=ON_REGISTER)
        current = await runtime.resolve(
            CapabilityRequest(capability_id="wx:resource_template:weather://{city}/current{?units}")
        )
        assert isinstance(current, ResourceTemplate)
        assert (current.uri_template, current.mime_type) == (
            "weather://{city}/current{?units}",
            "application/json",
        )
        assert current.tags == frozenset({"weather"})
        assert current.metadata["annotations"] == {"priority": 0.5}

        def read(template: str, **arguments: str | tuple[str, ...]) -> Any:
            return runtime.read_resource_template(
                ResourceTemplateRequest(
                    capability_id=f"wx:resource_template:{template}", arguments=arguments
                )
            )

        weather = "weather://{city}/current{?units}"
        assert await read(weather, city="New York") == "contents of weather://New%20York/current"
        assert await read(weather, city="Oslo", units="c") == (
            "contents of weather://Oslo/current?units=c"
        )
        assert await read("files://{+root}/{names}", root="a/b", names=("x", "y")) == (
            "contents of files://a/b/x,y"
        )
        with pytest.raises(InvalidRequestError, match=r"needs the variables \['city'\]"):
            await read(weather, units="c")
        with pytest.raises(InvalidRequestError, match=r"has no variables \['zip'\]"):
            await read(weather, city="Oslo", zip="0150")
        with pytest.raises(InvalidRequestError, match="invalid URI template"):
            await read("broken://{")
        reads = [detail for method, detail in adapter.calls if method == "read_resource"]
        assert reads == [
            "weather://New%20York/current",
            "weather://Oslo/current?units=c",
            "files://a/b/x,y",
        ]

    async def test_lost_connections_reconnect_on_next_use(self, runtime: MCPRuntime) -> None:
        factory = Factory()
        await register(runtime, "crm", factory, refresh=ON_REGISTER)
        factory.adapters[0].failures["call_tool"] = [ServerConnectionError("lost")]
        with pytest.raises(ServerConnectionError):
            await runtime.execute(execute("crm:tool:search"))
        assert factory.adapters[0].closes == 1
        await runtime.execute(execute("crm:tool:search"))
        assert len(factory.adapters) == 2

    async def test_tool(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm", refresh=ON_REGISTER)
        routed = await runtime.tool(ToolRequest(capability_id="crm:tool:search"))
        assert (routed.name, routed.description) == ("search", "Search records")
        assert (routed.capability_id, routed.server_id) == ("crm:tool:search", "crm")
        assert routed.input_schema == {"type": "object", "properties": {}}
        assert routed.output_schema is None
        assert await routed({"q": "x"}) == {"tool": "search", "arguments": {"q": "x"}}
        renamed = await runtime.tool(ToolRequest(capability_id="crm:tool:search", name="crm_find"))
        assert renamed.name == "crm_find"
        with pytest.raises(CapabilityTypeError):
            await runtime.tool(ToolRequest(capability_id="crm:resource:file:///guide.md"))

    async def test_routed_tool_descriptions_fall_back_to_title_and_name(self) -> None:
        capability = tool("crm", "lookup", title="Look up")
        async with MCPRuntime() as runtime:
            assert (
                RoutedTool(
                    RoutedToolConfig(name="lookup", capability=capability, runtime=runtime)
                ).description
                == "Look up"
            )
            untitled = RoutedTool(
                RoutedToolConfig(name="lookup", capability=tool("crm", "lookup"), runtime=runtime)
            )
            assert untitled.description == "lookup"

    async def test_route_tools_prefixes_names_across_servers(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm", refresh=ON_REGISTER)
        await register(runtime, "erp", refresh=ON_REGISTER)
        routed = await runtime.route_tools(RouteToolsRequest(query="delete a record", limit=2))
        assert sorted(item.name for item in routed) == ["crm_delete", "erp_delete"]
        only = await runtime.route_tools(
            RouteToolsRequest(query="delete a record", server_id="crm", limit=1)
        )
        assert [(item.name, item.capability_id) for item in only] == [("delete", "crm:tool:delete")]
        safe = await runtime.route_tools(
            RouteToolsRequest(
                query="delete a record", server_id="crm", where=lambda item: item.name != "delete"
            )
        )
        assert [item.name for item in safe] == ["search"]

    async def test_resolve_tool(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm", refresh=ON_REGISTER)
        await register(runtime, "crm_eu", refresh=ON_REGISTER)

        async def resolve(name: str, **fields: Any) -> RoutedTool | None:
            return await runtime.resolve_tool(ResolveToolRequest(name=name, **fields))

        resolved = await resolve("crm_eu_search")
        assert resolved is not None
        assert (resolved.name, resolved.capability_id) == ("crm_eu_search", "crm_eu:tool:search")
        scoped = await resolve("delete", server_id="crm")
        assert scoped is not None
        assert scoped.capability_id == "crm:tool:delete"
        assert await resolve("missing") is None
        assert await resolve("crm_guide") is None
        assert await resolve("crm_delete", where=lambda item: item.destructive)
        assert await resolve("crm_delete", where=lambda _: False) is None
        with pytest.raises(ServerNotFoundError):
            await resolve("search", server_id="other")

    async def test_resolve_tool_rejects_ambiguous_names(self, runtime: MCPRuntime) -> None:
        await register(
            runtime, "a", lambda: FakeAdapter(tools=[mcp_tool("b_c")]), refresh=ON_REGISTER
        )
        await register(
            runtime, "a_b", lambda: FakeAdapter(tools=[mcp_tool("c")]), refresh=ON_REGISTER
        )
        with pytest.raises(InvalidRequestError, match="ambiguous between servers: a, a_b"):
            await runtime.resolve_tool(ResolveToolRequest(name="a_b_c"))
        only = await runtime.resolve_tool(
            ResolveToolRequest(name="a_b_c", where=lambda item: item.server_id == "a")
        )
        assert only is not None
        assert isinstance(only.capability, Tool)
        assert only.capability_id == "a:tool:b_c"

    async def test_health(self, runtime: MCPRuntime) -> None:
        await register(runtime, "crm")
        assert await runtime.health(request("crm")) is HealthState.HEALTHY
        with pytest.raises(ServerNotFoundError):
            await runtime.health(request("other"))


class TestClose:
    async def test_close_waits_for_running_retrievals_and_refuses_new_ones(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        search = Gate(monkeypatch, "retrieve")
        closes = Gate(monkeypatch, "close", released=True)
        runtime = MCPRuntime()
        await register(runtime, "crm", refresh=ON_REGISTER)
        queries = [
            asyncio.create_task(runtime.retrieve(retrieve(query, limit=1)))
            for query in ("search records", "delete a record")
        ]
        await search.reached(2)
        closing = asyncio.create_task(runtime.close())
        await settle()
        assert not closing.done()
        assert closes.calls == 0
        with pytest.raises(RuntimeClosedError):
            await runtime.retrieve(retrieve("search"))
        search.release.set()
        assert [capability_ids(ranked) for ranked in await asyncio.gather(*queries)] == [
            ["crm:tool:search"],
            ["crm:tool:delete"],
        ]
        await closing
        assert closes.calls == 1
        assert isinstance(runtime.retriever, LoomRetriever)
        assert runtime.retriever.engine is None

    async def test_a_retrieval_overtaken_by_close_does_not_restart_the_retriever(self) -> None:
        class Gated(InMemoryRegistry):
            def __init__(self) -> None:
                super().__init__()
                self.listing = asyncio.Event()
                self.release = asyncio.Event()

            async def list(
                self, request: RegistryListRequest | None = None
            ) -> Sequence[Capability]:
                # Read before blocking, as a durable registry still holds rows after close.
                found = await super().list(request)
                self.listing.set()
                await self.release.wait()
                return found

        registry = Gated()
        runtime = MCPRuntime(RuntimeConfig(registry=registry))
        await registry.upsert_many([tool("crm", "search", "Search records")])
        query = asyncio.create_task(runtime.retrieve(retrieve("search", include_unhealthy=True)))
        await registry.listing.wait()
        await runtime.close()
        registry.release.set()
        with pytest.raises(RuntimeClosedError):
            await query
        assert isinstance(runtime.retriever, LoomRetriever)
        assert runtime.retriever.engine is None

    async def test_close_is_idempotent_and_final(self) -> None:
        factory = Factory()
        runtime = MCPRuntime()
        await register(runtime, "crm", factory, refresh=ON_REGISTER)
        await runtime.close()
        await runtime.close()
        assert factory.adapters[0].closes == 1
        assert runtime.servers == ()
        for call in (
            register(runtime, "x"),
            runtime.retrieve(retrieve("x")),
            runtime.resolve(CapabilityRequest(capability_id="crm:tool:search")),
            runtime.refresh(),
            runtime.unregister(request("crm")),
            runtime.health(request("crm")),
        ):
            with pytest.raises(RuntimeClosedError):
                await call
        with pytest.raises(RuntimeClosedError):
            runtime.as_mcp_server()

    async def test_external_registries_keep_capabilities(self) -> None:
        class Durable(InMemoryRegistry):
            closed = False

            async def close(self) -> None:
                self.closed = True

        registry = Durable()
        async with MCPRuntime(RuntimeConfig(registry=registry)) as runtime:
            await register(runtime, "crm", refresh=ON_REGISTER)
        assert registry.closed
        assert len(await registry.list()) == 4

    async def test_close_collects_every_error(self) -> None:
        class Failing(InMemoryRegistry):
            async def close(self) -> None:
                raise OSError("registry down")

        def sticky() -> FakeAdapter:
            adapter = catalog()
            adapter.failures["close"] = [OSError("adapter stuck")]
            return adapter

        runtime = MCPRuntime(RuntimeConfig(registry=Failing()))
        await register(runtime, "crm", sticky)
        await runtime.connect(request("crm"))
        with pytest.raises(ExceptionGroup) as raised:
            await runtime.close()
        assert sorted(str(error) for error in raised.value.exceptions) == [
            "adapter stuck",
            "registry down",
        ]

    async def test_cancelled_close_still_closes_the_registry(self) -> None:
        class Recording(InMemoryRegistry):
            closed = False

            async def close(self) -> None:
                self.closed = True

        class StuckClose(FakeAdapter):
            def __init__(self) -> None:
                super().__init__()
                self.closing = asyncio.Event()
                self.release = asyncio.Event()
                self.cleaned = 0

            async def close(self) -> None:
                self.closes += 1
                self.closing.set()
                await self.release.wait()
                self.cleaned += 1

        registry = Recording()
        breakers = AsyncCircuitBreakerFactory()
        adapter = StuckClose()
        other = catalog()
        runtime = MCPRuntime(
            RuntimeConfig(registry=registry, resilience=ResiliencePolicy(circuit_breaker=breakers))
        )
        await register(runtime, "crm", lambda: adapter)
        await register(runtime, "erp", lambda: other)
        await runtime.connect(request("crm"))
        await runtime.connect(request("erp"))
        closing = asyncio.create_task(runtime.close())
        await adapter.closing.wait()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert registry.closed
        assert breakers.listeners == {}
        assert adapter.cleaned == 0
        again = asyncio.create_task(runtime.close())
        adapter.release.set()
        await again
        assert (adapter.closes, adapter.cleaned) == (1, 1)
        assert other.closes == 1
        await runtime.close()
        assert (adapter.closes, other.closes) == (1, 1)

    async def test_a_repeated_close_reports_errors_of_the_adapters_it_waited_for(self) -> None:
        class FailingClose(FakeAdapter):
            def __init__(self) -> None:
                super().__init__()
                self.closing = asyncio.Event()
                self.release = asyncio.Event()

            async def close(self) -> None:
                self.closes += 1
                self.closing.set()
                await self.release.wait()
                raise OSError("adapter stuck")

        adapter = FailingClose()
        runtime = MCPRuntime()
        await register(runtime, "crm", lambda: adapter)
        await runtime.connect(request("crm"))
        closing = asyncio.create_task(runtime.close())
        await adapter.closing.wait()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        again = asyncio.create_task(runtime.close())
        adapter.release.set()
        with pytest.raises(ExceptionGroup) as raised:
            await again
        assert [str(error) for error in raised.value.exceptions] == ["adapter stuck"]
        assert adapter.closes == 1

    async def test_a_repeated_close_reports_failures_no_caller_waited_for(self) -> None:
        class FailingClose(FakeAdapter):
            def __init__(self, failure: Exception | None) -> None:
                super().__init__()
                self.failure = failure
                self.closing = asyncio.Event()
                self.release = asyncio.Event()
                self.finished = asyncio.Event()

            async def close(self) -> None:
                self.closes += 1
                self.closing.set()
                try:
                    await self.release.wait()
                    if self.failure is not None:
                        raise self.failure
                finally:
                    self.finished.set()

        adapters = {
            "crm": FailingClose(OSError("crm stuck")),
            "erp": FailingClose(None),
            "hr": FailingClose(OSError("hr stuck")),
        }
        runtime = MCPRuntime()
        for name, adapter in adapters.items():
            await register(runtime, name, lambda adapter=adapter: adapter)
            await runtime.connect(request(name))
        closing = asyncio.create_task(runtime.close())
        for adapter in adapters.values():
            await adapter.closing.wait()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        for adapter in adapters.values():
            adapter.release.set()
            await adapter.finished.wait()
        with pytest.raises(ExceptionGroup) as raised:
            await runtime.close()
        assert sorted(str(error) for error in raised.value.exceptions) == [
            "crm stuck",
            "hr stuck",
        ]
        await runtime.close()
        assert [adapter.closes for adapter in adapters.values()] == [1, 1, 1]


class GatedDiscovery(FakeAdapter):
    """Blocks discovery until the test releases it, then lists or fails."""

    def __init__(self, failure: BaseException | None = None) -> None:
        super().__init__(tools=[mcp_tool("search", "Search records")])
        self.discovering = asyncio.Event()
        self.release = asyncio.Event()
        self.failure = failure

    async def list_tools(self) -> list[types.Tool]:
        self.discovering.set()
        await self.release.wait()
        if self.failure is not None:
            raise self.failure
        return await super().list_tools()


class TestConcurrentLifecycle:
    @pytest.mark.parametrize(
        ("failure", "raised", "message"),
        [
            (None, ServerNotFoundError, "while it was being registered"),
            (ServerConnectionError("down"), RefreshError, "down"),
        ],
    )
    async def test_unregister_during_registration_undoes_it(
        self,
        runtime: MCPRuntime,
        failure: BaseException | None,
        raised: type[Exception],
        message: str,
    ) -> None:
        adapter = GatedDiscovery(failure)
        registering = asyncio.create_task(
            register(runtime, "crm", lambda: adapter, refresh=ON_REGISTER)
        )
        await adapter.discovering.wait()
        assert runtime.servers == ("crm",)
        unregistering = asyncio.create_task(runtime.unregister(request("crm")))
        await asyncio.sleep(0)
        assert runtime.servers == ()
        with pytest.raises(ConfigurationError, match="being unregistered"):
            await register(runtime, "crm")
        adapter.release.set()
        with pytest.raises(raised, match=message):
            await registering
        await unregistering
        assert await runtime.registry.list() == []
        assert adapter.closes == 1
        await register(runtime, "crm", refresh=ON_REGISTER)
        assert len(await runtime.registry.list()) == 4

    async def test_close_during_registration_undoes_it(self) -> None:
        adapter = GatedDiscovery()
        runtime = MCPRuntime()
        registering = asyncio.create_task(
            register(runtime, "crm", lambda: adapter, refresh=ON_REGISTER)
        )
        await adapter.discovering.wait()
        closing = asyncio.create_task(runtime.close())
        await asyncio.sleep(0)
        adapter.release.set()
        with pytest.raises(RuntimeClosedError):
            await registering
        await closing
        assert adapter.closes == 1

    async def test_operations_queued_at_close_do_not_reconnect(self) -> None:
        class SlowCalls(FakeAdapter):
            def __init__(self) -> None:
                super().__init__(tools=[mcp_tool("search", "Search records")])
                self.calling = asyncio.Event()
                self.release = asyncio.Event()

            async def call_tool(self, request: AdapterToolRequest) -> Any:
                self.calling.set()
                await self.release.wait()
                return await super().call_tool(request)

        adapters: list[SlowCalls] = []

        def factory() -> SlowCalls:
            adapters.append(SlowCalls())
            return adapters[-1]

        runtime = MCPRuntime(RuntimeConfig(max_concurrency=1))
        await register(runtime, "crm", factory, refresh=ON_REGISTER)
        first = asyncio.create_task(runtime.execute(execute("crm:tool:search")))
        await adapters[0].calling.wait()
        queued = asyncio.create_task(runtime.execute(execute("crm:tool:search")))
        for _ in range(5):
            await asyncio.sleep(0)
        closing = asyncio.create_task(runtime.close())
        for _ in range(5):
            await asyncio.sleep(0)
        assert not closing.done()
        assert adapters[0].closes == 0
        adapters[0].release.set()
        await closing
        assert adapters[0].closes == 1
        assert await first == {"tool": "search", "arguments": {}}
        with pytest.raises(ServerNotFoundError, match="server 'crm' is closed"):
            await queued
        assert len(adapters) == 1

    async def test_first_refresh_prunes_capabilities_the_server_dropped(self) -> None:
        registry = InMemoryRegistry()
        await registry.upsert_many(
            [tool("crm", "retired"), tool("crm", "search"), tool("billing", "pay")]
        )
        async with MCPRuntime(RuntimeConfig(registry=registry)) as runtime:
            await register(runtime, "crm", refresh=ON_REGISTER)
            assert capability_ids(await registry.list()) == [
                "billing:tool:pay",
                "crm:prompt:summarize",
                "crm:resource:file:///guide.md",
                "crm:tool:delete",
                "crm:tool:search",
            ]

    async def test_concurrent_registrations_of_one_id_admit_exactly_one(
        self, runtime: MCPRuntime
    ) -> None:
        outcomes = await asyncio.gather(
            *(register(runtime, "crm", refresh=ON_REGISTER) for _ in range(5)),
            return_exceptions=True,
        )
        failures = [outcome for outcome in outcomes if outcome is not None]
        assert len(failures) == 4
        assert all(
            isinstance(failure, ConfigurationError) and "already registered" in str(failure)
            for failure in failures
        )
        assert runtime.servers == ("crm",)
        assert len(await runtime.registry.list()) == 4

    async def test_unregister_waits_for_its_operations_and_spares_other_servers(
        self, runtime: MCPRuntime
    ) -> None:
        gated = GatedDiscovery()
        other = Factory()
        await register(runtime, "crm", lambda: gated)
        await register(runtime, "billing", other, refresh=ON_REGISTER)
        refreshing = asyncio.create_task(runtime.refresh(RefreshServersRequest(server_ids=["crm"])))
        await gated.discovering.wait()
        unregistering = asyncio.create_task(runtime.unregister(request("crm")))
        await asyncio.sleep(0.01)
        assert gated.closes == 0
        assert await runtime.execute(execute("billing:tool:search")) == {
            "tool": "search",
            "arguments": {},
        }
        gated.release.set()
        await asyncio.gather(refreshing, unregistering, return_exceptions=True)
        assert gated.closes == 1
        assert runtime.servers == ("billing",)
        assert other.adapters[0].closes == 0
        assert all(c.server_id == "billing" for c in await runtime.registry.list())


class ForgettingRetriever(LoomRetriever):
    """Records the capabilities the runtime asks it to forget."""

    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.forgotten: list[str] = []
        self.fail = fail

    async def forget(self, capability_ids: Collection[str]) -> None:
        self.forgotten.extend(capability_ids)
        if self.fail:
            raise RuntimeError("index unavailable")
        await super().forget(capability_ids)


async def test_removed_capabilities_are_forgotten_by_the_retriever() -> None:
    retriever = ForgettingRetriever()
    registry = InMemoryRegistry()
    await registry.upsert_many([tool("crm", "retired")])
    factory = Factory()
    async with MCPRuntime(RuntimeConfig(registry=registry, retriever=retriever)) as runtime:
        await register(runtime, "crm", factory, refresh=ON_REGISTER)
        assert retriever.forgotten == ["crm:tool:retired"]
        await runtime.retrieve(retrieve("delete record"))
        factory.adapters[0].tools = [mcp_tool("search", "Search records")]
        await runtime.refresh(RefreshServersRequest(server_ids=["crm"]))
        assert retriever.forgotten[1:] == ["crm:tool:delete"]
        assert "crm:tool:delete" not in retriever._texts
        await runtime.unregister(request("crm"))
        assert sorted(retriever.forgotten[2:]) == [
            "crm:prompt:summarize",
            "crm:resource:file:///guide.md",
            "crm:tool:search",
        ]
        assert retriever._texts == {}


async def test_retriever_failures_to_forget_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    retriever = ForgettingRetriever(fail=True)
    async with MCPRuntime(RuntimeConfig(retriever=retriever)) as runtime:
        await register(runtime, "crm", refresh=ON_REGISTER)
        with caplog.at_level(logging.WARNING, logger="mcp_capability_router"):
            await runtime.unregister(request("crm"))
    assert "failed to forget 4 removed capabilities" in caplog.text
    assert runtime.servers == ()


async def test_runtimes_are_isolated() -> None:
    first_factory, second_factory = Factory(), Factory()
    first, second = MCPRuntime(), MCPRuntime()
    await register(first, "crm", first_factory, refresh=ON_REGISTER)
    await register(second, "crm", second_factory, refresh=ON_REGISTER)
    await register(first, "dynamic", refresh=ON_REGISTER)
    assert first.servers == ("crm", "dynamic")
    assert second.servers == ("crm",)
    assert first.registry is not second.registry
    assert first.retriever is not second.retriever
    await first.close()
    assert first_factory.adapters[0].closes == 1
    assert second_factory.adapters[0].closes == 0
    assert await second.execute(execute("crm:tool:search")) == {"tool": "search", "arguments": {}}
    assert len(await second.registry.list()) == 4
    await second.close()
    assert second_factory.adapters[0].closes == 1


async def test_capability_records_survive_custom_registries() -> None:
    class Listing(InMemoryRegistry):
        def __init__(self) -> None:
            super().__init__()
            self.upserts: list[list[str]] = []

        async def upsert_many(self, capabilities: Iterable[Capability]) -> None:
            items = list(capabilities)
            self.upserts.append(capability_ids(items))
            await super().upsert_many(items)

    registry = Listing()
    async with MCPRuntime(RuntimeConfig(registry=registry)) as runtime:
        await register(runtime, "crm")
        await runtime.refresh()
        await runtime.refresh()
        assert len(registry.upserts) == 4
        await runtime.refresh(RefreshServersRequest(mode=RefreshMode.FULL))
        assert len(registry.upserts) == 8


async def test_concurrent_operations_share_one_connection() -> None:
    factory = Factory()
    async with MCPRuntime() as runtime:
        await register(runtime, "crm", factory, refresh=ON_REGISTER)
        await runtime.reconnect(request("crm"))
        factory.adapters[-1].delay = 0.01
        await asyncio.gather(*(runtime.execute(execute("crm:tool:search")) for _ in range(10)))
        assert len(factory.adapters) == 2
