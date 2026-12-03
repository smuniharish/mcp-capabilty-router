"""Tests of the MCP gateway: the router served as one MCP server."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
from typing import TYPE_CHECKING, Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.server.transforms import Namespace
from fastmcp.utilities.tests import asgi_server
from fastmcp.utilities.types import Image
from mcp import types
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError

from mcp_capability_router import (
    ConfigurationError,
    GatewayConfig,
    InterceptorRequest,
    MCPRuntime,
    RefreshPolicy,
    RegisterServerRequest,
    RouterProvider,
    RouterSearchConfig,
    RouterSearchTransform,
    RuntimeClosedError,
    RuntimeConfig,
    ServerRequest,
    ToolResultCache,
)
from mcp_capability_router.gateway import _describe
from tests.support import (
    FakeAdapter,
    demo_server,
    mcp_prompt,
    mcp_resource,
    mcp_template,
    mcp_tool,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


CATALOG = GatewayConfig(mode="catalog")


def files_server() -> FastMCP:
    server = FastMCP("files")

    @server.tool(annotations={"readOnlyHint": True})
    def read_text_file(path: str) -> str:
        """Read the contents of a text file."""
        return f"contents of {path}"

    @server.resource("resource://notes/readme", mime_type="text/plain")
    def readme() -> str:
        return "files readme"

    return server


def weather_server() -> FastMCP:
    server = FastMCP("weather")

    @server.tool
    def get_forecast(city: str) -> dict[str, Any]:
        """Weather forecast for a city."""
        return {"city": city, "temp": 21}

    @server.tool
    def radar(city: str) -> Image:
        """Radar image for a city."""
        return Image(data=b"\x89PNG", format="png")

    @server.resource("weather://{city}/current{?units}", mime_type="application/json")
    def current(city: str, units: str = "c") -> dict[str, Any]:
        """Current weather for a city."""
        return {"city": city, "units": units}

    return server


@pytest.fixture
async def runtime() -> AsyncIterator[MCPRuntime]:
    async with MCPRuntime() as instance:
        policy = RefreshPolicy(on_register=True)
        for server_id, server in (
            ("demo", demo_server()),
            ("files", files_server()),
            ("weather", weather_server()),
        ):
            await instance.register(
                RegisterServerRequest(server_id=server_id, target=server, refresh=policy)
            )
        yield instance


class TestCatalogMode:
    async def test_lists_every_capability(self, runtime: MCPRuntime) -> None:
        async with Client(runtime.as_mcp_server(CATALOG)) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
            assert list(tools) == [
                "demo_add",
                "demo_fail",
                "files_read_text_file",
                "weather_get_forecast",
                "weather_radar",
            ]
            add = tools["demo_add"]
            assert add.description == "Add two integers."
            assert add.annotations is not None
            assert add.annotations.read_only_hint is True
            assert add.input_schema["required"] == ["a", "b"]
            assert add.meta is not None
            assert add.meta["mcp_capability_router"] == {
                "capability_id": "demo:tool:add",
                "server_id": "demo",
            }
            assert add.meta["fastmcp"]["tags"] == ["math"]
            resources = await client.list_resources()
            assert [(r.uri, r.mime_type) for r in resources] == [
                ("resource://images/pixel", "image/png"),
                ("resource://notes/readme", "text/markdown"),
            ]
            prompts = await client.list_prompts()
            assert [(p.name, [a.name for a in p.arguments or []]) for p in prompts] == [
                ("demo_summarize", ["topic", "tone"])
            ]
            assert prompts[0].arguments is not None
            assert [a.required for a in prompts[0].arguments] == [True, False]

    async def test_serves_resource_templates_through_the_runtime(self, runtime: MCPRuntime) -> None:
        await runtime.register(
            RegisterServerRequest(
                server_id="mirror",
                target=weather_server(),
                refresh=RefreshPolicy(on_register=True),
            )
        )
        async with Client(runtime.as_mcp_server(CATALOG)) as client:
            [template] = await client.list_resource_templates()
            assert (template.uri_template, template.mime_type) == (
                "weather://{city}/current{?units}",
                "application/json",
            )
            assert template.meta is not None
            assert template.meta["mcp_capability_router"]["server_id"] == "weather"
            [contents] = await client.read_resource("weather://Oslo/current?units=f")
            assert isinstance(contents, types.TextResourceContents)
            assert json.loads(contents.text) == {"city": "Oslo", "units": "f"}
            await runtime.unregister(ServerRequest(server_id="weather"))
            await runtime.unregister(ServerRequest(server_id="mirror"))
            with pytest.raises(MCPError):
                await client.read_resource("weather://Oslo/current")

    async def test_calls_tools_through_the_runtime(self, runtime: MCPRuntime) -> None:
        async with Client(runtime.as_mcp_server(CATALOG)) as client:
            result = await client.call_tool("demo_add", {"a": 2, "b": 40})
            assert (result.data, result.structured_content) == (42, {"result": 42})
            result = await client.call_tool("weather_radar", {"city": "Oslo"})
            [image] = result.content
            assert isinstance(image, types.ImageContent)
            assert (image.mime_type, base64.b64decode(image.data)) == ("image/png", b"\x89PNG")
            failed = await client.call_tool(
                "demo_fail", {"reason": "out of stock"}, raise_on_error=False
            )
            assert failed.is_error
            assert failed.content[0].text == (  # type: ignore[union-attr]
                "ToolExecutionError: Error calling tool 'fail': out of stock"
            )
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool("demo_missing", {})

    async def test_reads_resources_and_renders_prompts(self, runtime: MCPRuntime) -> None:
        async with Client(runtime.as_mcp_server(CATALOG)) as client:
            [text] = await client.read_resource("resource://notes/readme")
            assert isinstance(text, types.TextResourceContents)
            assert (text.text, text.mime_type) == ("# Hello", "text/markdown")
            [blob] = await client.read_resource("resource://images/pixel")
            assert isinstance(blob, types.BlobResourceContents)
            assert base64.b64decode(blob.blob) == b"\x89PNG\r\n"
            rendered = await client.get_prompt("demo_summarize", {"topic": "MCP"})
            assert rendered.messages[0].role == "user"
            assert rendered.messages[0].content.text == "Summarize MCP in a neutral tone."  # type: ignore[union-attr]
            with pytest.raises(MCPError, match="Resource not found"):
                await client.read_resource("resource://missing")
            with pytest.raises(MCPError, match="Unknown prompt"):
                await client.get_prompt("demo_missing", {})
            with pytest.raises(MCPError, match="InvalidRequestError"):
                await client.get_prompt("demo_summarize", {})

    async def test_follows_the_registry(self, runtime: MCPRuntime) -> None:
        async with Client(runtime.as_mcp_server(CATALOG)) as client:
            await runtime.unregister(ServerRequest(server_id="weather"))
            names = [tool.name for tool in await client.list_tools()]
            assert "weather_get_forecast" not in names
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool("weather_get_forecast", {"city": "Oslo"})


class TestOtherAdapters:
    async def test_serves_results_that_are_not_mcp_objects(self) -> None:
        adapter = FakeAdapter(
            tools=[mcp_tool("echo", "Echo the arguments.")],
            resources=[mcp_resource("memo://a", "a")],
            prompts=[mcp_prompt("greet", arguments=[types.PromptArgument(name="who")])],
            templates=[mcp_template("memo://{name}", "memo")],
        )
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="fake",
                    adapter_factory=lambda: adapter,
                    refresh=RefreshPolicy(on_register=True),
                )
            )
            async with Client(runtime.as_mcp_server(CATALOG)) as client:
                result = await client.call_tool("fake_echo", {"x": 1})
                assert result.content[0].text == '{"tool":"echo","arguments":{"x":1}}'  # type: ignore[union-attr]
                [contents] = await client.read_resource("memo://a")
                assert isinstance(contents, types.TextResourceContents)
                assert (contents.text, contents.mime_type) == ("contents of memo://a", "text/plain")
                rendered = await client.get_prompt("fake_greet", {"who": "Ada"})
                assert rendered.messages[0].content.text == "prompt greet with {'who': 'Ada'}"  # type: ignore[union-attr]
                [contents] = await client.read_resource("memo://b")
                assert isinstance(contents, types.TextResourceContents)
                assert contents.text == "contents of memo://b"
                adapter.failures["read_resource"] = [TimeoutError(), TimeoutError()]
                with pytest.raises(MCPError, match="TimeoutError"):
                    await client.read_resource("memo://a")
                with pytest.raises(MCPError, match="TimeoutError"):
                    await client.read_resource("memo://b")

    async def test_serves_resource_lists_of_any_contents(self) -> None:
        class Listing(FakeAdapter):
            async def read_resource(self, uri: str) -> Any:
                return [
                    types.TextResourceContents(uri=uri, text="text", mime_type="text/csv"),
                    types.BlobResourceContents(uri=uri, blob=base64.b64encode(b"\x00").decode()),
                    "plain",
                ]

        adapter = Listing(resources=[mcp_resource("memo://a", "a", mime_type="text/x-memo")])
        async with MCPRuntime() as runtime:
            await runtime.register(
                RegisterServerRequest(
                    server_id="fake",
                    adapter_factory=lambda: adapter,
                    refresh=RefreshPolicy(on_register=True),
                )
            )
            async with Client(runtime.as_mcp_server(CATALOG)) as client:
                text, blob, plain = await client.read_resource("memo://a")
                assert isinstance(text, types.TextResourceContents)
                assert (text.text, text.mime_type) == ("text", "text/csv")
                assert isinstance(blob, types.BlobResourceContents)
                assert (base64.b64decode(blob.blob), blob.mime_type) == (b"\x00", "text/x-memo")
                assert isinstance(plain, types.TextResourceContents)
                assert (plain.text, plain.mime_type) == ("plain", "text/x-memo")

    async def test_first_registered_server_serves_a_shared_uri(self) -> None:
        first = FakeAdapter(resources=[mcp_resource("memo://shared", "first")])
        second = FakeAdapter(resources=[mcp_resource("memo://shared", "second")])
        async with MCPRuntime() as runtime:
            policy = RefreshPolicy(on_register=True)
            await runtime.register(
                RegisterServerRequest(
                    server_id="b_first", adapter_factory=lambda: first, refresh=policy
                )
            )
            await runtime.register(
                RegisterServerRequest(
                    server_id="a_second", adapter_factory=lambda: second, refresh=policy
                )
            )
            async with Client(runtime.as_mcp_server(CATALOG)) as client:
                [listed] = await client.list_resources()
                assert listed.name == "first"
                await client.read_resource("memo://shared")
            assert first.calls[-1] == ("read_resource", "memo://shared")
            assert ("read_resource", "memo://shared") not in second.calls

    async def test_ambiguous_tool_names_are_unknown(self) -> None:
        async with MCPRuntime() as runtime:
            policy = RefreshPolicy(on_register=True)
            await runtime.register(
                RegisterServerRequest(
                    server_id="a",
                    adapter_factory=lambda: FakeAdapter(tools=[mcp_tool("b_c")]),
                    refresh=policy,
                )
            )
            await runtime.register(
                RegisterServerRequest(
                    server_id="a_b",
                    adapter_factory=lambda: FakeAdapter(tools=[mcp_tool("c")]),
                    refresh=policy,
                )
            )
            async with Client(runtime.as_mcp_server(CATALOG)) as client:
                with pytest.raises(ToolError, match="Unknown tool"):
                    await client.call_tool("a_b_c", {})


class TestSearchMode:
    async def test_finds_and_calls_tools(self, runtime: MCPRuntime) -> None:
        async with Client(runtime.as_mcp_server(GatewayConfig(max_results=2))) as client:
            names = [tool.name for tool in await client.list_tools()]
            assert names == ["search_tools", "call_tool"]
            found = await client.call_tool("search_tools", {"query": "read a text file"})
            assert found.structured_content is not None
            matches = found.structured_content["result"]
            assert len(matches) <= 2
            assert matches[0]["name"] == "files_read_text_file"
            called = await client.call_tool(
                "call_tool",
                {"name": "files_read_text_file", "arguments": {"path": "a.txt"}},
            )
            assert called.content[0].text == "contents of a.txt"  # type: ignore[union-attr]
            direct = await client.call_tool("weather_get_forecast", {"city": "Oslo"})
            assert direct.structured_content == {"city": "Oslo", "temp": 21}

    async def test_finds_nothing_without_tools(self) -> None:
        async with MCPRuntime() as runtime, Client(runtime.as_mcp_server()) as client:
            found = await client.call_tool("search_tools", {"query": "anything"})
            assert found.structured_content == {"result": []}

    async def test_transform_accepts_search_options(self, runtime: MCPRuntime) -> None:
        config = RouterSearchConfig(
            runtime=runtime,
            max_results=1,
            search_options={"search_tool_name": "find", "always_visible": ["demo_add"]},
        )
        transform = RouterSearchTransform(config)
        assert transform.config is config
        server = FastMCP("custom", providers=[RouterProvider(runtime)], transforms=[transform])
        async with Client(server) as client:
            names = [tool.name for tool in await client.list_tools()]
            assert names == ["demo_add", "find", "call_tool"]
            found = await client.call_tool("find", {"query": "weather forecast"})
            assert found.structured_content is not None
            assert [m["name"] for m in found.structured_content["result"]] == [
                "weather_get_forecast"
            ]


class TestCodeMode:
    async def test_needs_the_codemode_extra(
        self, runtime: MCPRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        find_spec = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util,
            "find_spec",
            lambda name, *args: None if name == "pydantic_monty" else find_spec(name, *args),
        )
        with pytest.raises(ConfigurationError, match=r"mcp-capability-router\[codemode\]"):
            runtime.as_mcp_server(GatewayConfig(mode="code"))

    async def test_runs_code_that_calls_tools(self, runtime: MCPRuntime) -> None:
        async with Client(runtime.as_mcp_server(GatewayConfig(mode="code"))) as client:
            names = [tool.name for tool in await client.list_tools()]
            assert names == ["search", "get_schema", "execute"]
            found = await client.call_tool("search", {"query": "weather forecast"})
            assert "weather_get_forecast" in found.content[0].text  # type: ignore[union-attr]
            code = "return await call_tool('weather_get_forecast', {'city': 'Rome'})"
            result = await client.call_tool("execute", {"code": code})
            assert "Rome" in result.content[0].text  # type: ignore[union-attr]


class TestPolicies:
    """Interceptors of the runtime apply to every call that reaches the gateway."""

    @staticmethod
    async def guarded() -> tuple[MCPRuntime, list[str]]:
        seen: list[str] = []

        async def deny_failures(request: InterceptorRequest) -> Any:
            context = request.context
            target = context.capability.capability_id if context.capability else ""
            seen.append(target)
            if target in {"demo:tool:fail", "demo:prompt:summarize"} or (
                target.startswith("weather:resource_template:")
            ):
                msg = f"policy denies {target}"
                raise PermissionError(msg)
            return await request.call_next()

        runtime = MCPRuntime(RuntimeConfig(interceptors=[deny_failures]))
        policy = RefreshPolicy(on_register=True)
        for server_id, server in (("demo", demo_server()), ("weather", weather_server())):
            await runtime.register(
                RegisterServerRequest(server_id=server_id, target=server, refresh=policy)
            )
        return runtime, seen

    @pytest.mark.parametrize(
        ("config", "call"),
        [
            (CATALOG, ("demo_fail", {"reason": "x"})),
            (
                GatewayConfig(),
                ("call_tool", {"name": "demo_fail", "arguments": {"reason": "x"}}),
            ),
            pytest.param(
                GatewayConfig(mode="code"),
                ("execute", {"code": "return await call_tool('demo_fail', {'reason': 'x'})"}),
                marks=pytest.mark.skipif(
                    importlib.util.find_spec("pydantic_monty") is None,
                    reason="needs the codemode extra",
                ),
            ),
        ],
        ids=["catalog", "search", "code"],
    )
    async def test_every_mode_runs_tool_calls_through_the_interceptors(
        self, config: GatewayConfig, call: tuple[str, dict[str, Any]]
    ) -> None:
        runtime, seen = await self.guarded()
        async with runtime, Client(runtime.as_mcp_server(config)) as client:
            result = await client.call_tool(*call, raise_on_error=False)
            assert result.is_error
            assert "policy denies demo:tool:fail" in result.content[0].text  # type: ignore[union-attr]
        assert "demo:tool:fail" in seen

    async def test_resources_and_prompts_run_through_the_interceptors(self) -> None:
        runtime, seen = await self.guarded()
        async with runtime, Client(runtime.as_mcp_server(CATALOG)) as client:
            await client.read_resource("resource://notes/readme")
            with pytest.raises(MCPError, match="policy denies"):
                await client.read_resource("weather://Oslo/current")
            with pytest.raises(MCPError, match="policy denies"):
                await client.get_prompt("demo_summarize", {"topic": "MCP"})
        assert [target for target in seen if target] == [
            "demo:resource:resource://notes/readme",
            "weather:resource_template:weather://{city}/current{?units}",
            "demo:prompt:summarize",
        ]


class TestClients:
    """Callers of one gateway stay apart, and closing its runtime ends their calls."""

    async def test_authenticated_callers_never_share_cached_results(self) -> None:
        counter = FastMCP("counter")
        calls = 0

        @counter.tool(annotations={"readOnlyHint": True})
        def lookup(key: str) -> str:
            """Look up a key."""
            nonlocal calls
            calls += 1
            return f"{key}#{calls}"

        tokens = {
            "alice-token": {"client_id": "app", "sub": "alice", "scopes": []},
            "bob-token": {"client_id": "app", "sub": "bob", "scopes": []},
        }
        runtime = MCPRuntime(RuntimeConfig(interceptors=[ToolResultCache()]))
        await runtime.register(
            RegisterServerRequest(
                server_id="counter", target=counter, refresh=RefreshPolicy(on_register=True)
            )
        )
        gateway = runtime.as_mcp_server(
            GatewayConfig(mode="catalog", server_options={"auth": StaticTokenVerifier(tokens)})
        )
        async with runtime, asgi_server(gateway) as served:
            async with (
                served.client(auth="alice-token") as alice,
                served.client(auth="bob-token") as bob,
            ):
                first = await asyncio.gather(
                    alice.call_tool("counter_lookup", {"key": "k"}),
                    bob.call_tool("counter_lookup", {"key": "k"}),
                )
                again = await asyncio.gather(
                    alice.call_tool("counter_lookup", {"key": "k"}),
                    bob.call_tool("counter_lookup", {"key": "k"}),
                )
            assert [result.data for result in again] == [result.data for result in first]
            assert sorted(result.data for result in first) == ["k#1", "k#2"]
            assert calls == 2
            with pytest.raises(MCPError, match="error response"):
                async with served.client(auth="mallory-token") as mallory:
                    await mallory.list_tools()

    async def test_callers_with_different_claims_never_share_cached_results(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        counter = FastMCP("counter")
        calls = 0

        @counter.tool(annotations={"readOnlyHint": True})
        def lookup(key: str) -> str:
            """Look up a key."""
            nonlocal calls
            calls += 1
            return f"{key}#{calls}"

        identity = {"client_id": "app", "sub": "alice", "scopes": ["read"]}
        tokens = {
            "acme-reader-token": identity | {"tenant": "acme", "role": "reader"},
            "globex-reader-token": identity | {"tenant": "globex", "role": "reader"},
            "acme-admin-token": identity | {"tenant": "acme", "role": "admin"},
            "acme-reader-again-token": identity | {"tenant": "acme", "role": "reader"},
        }
        runtime = MCPRuntime(RuntimeConfig(interceptors=[ToolResultCache()]))
        await runtime.register(
            RegisterServerRequest(
                server_id="counter", target=counter, refresh=RefreshPolicy(on_register=True)
            )
        )
        gateway = runtime.as_mcp_server(
            GatewayConfig(mode="catalog", server_options={"auth": StaticTokenVerifier(tokens)})
        )
        caplog.set_level("DEBUG")
        async with runtime, asgi_server(gateway) as served:
            results = []
            for token in tokens:
                async with served.client(auth=token) as client:
                    results.append((await client.call_tool("counter_lookup", {"key": "k"})).data)
        # Equal authorization contexts share a result, different claims never do.
        assert results == ["k#1", "k#2", "k#3", "k#1"]
        assert calls == 3
        assert not any(token in caplog.text for token in tokens)

    async def test_closing_the_runtime_finishes_active_calls_and_refuses_new_ones(
        self,
    ) -> None:
        slow = FastMCP("slow")
        started, release = asyncio.Event(), asyncio.Event()

        @slow.tool
        async def wait() -> str:
            """Wait until released."""
            started.set()
            await release.wait()
            return "done"

        runtime = MCPRuntime()
        await runtime.register(
            RegisterServerRequest(
                server_id="slow", target=slow, refresh=RefreshPolicy(on_register=True)
            )
        )
        async with Client(runtime.as_mcp_server(CATALOG)) as client:
            active = asyncio.create_task(client.call_tool("slow_wait", {}))
            await started.wait()
            closing = asyncio.create_task(runtime.close())
            await asyncio.sleep(0)
            assert not closing.done()
            release.set()
            assert (await active).data == "done"
            await closing
            refused = await client.call_tool("slow_wait", {}, raise_on_error=False)
            assert refused.is_error
            assert "Unknown tool" in refused.content[0].text  # type: ignore[union-attr]


class TestServerOptions:
    async def test_passes_options_to_fastmcp(self, runtime: MCPRuntime) -> None:
        extra = FastMCP("extra")

        @extra.tool
        def ping() -> str:
            """Answer pong."""
            return "pong"

        server = runtime.as_mcp_server(
            GatewayConfig(
                name="gateway",
                mode="catalog",
                server_options={
                    "instructions": "Use the tools.",
                    "transforms": [Namespace("gw")],
                    "providers": [extra.providers[0]],
                },
            )
        )
        assert server.name == "gateway"
        assert server.instructions == "Use the tools."
        async with Client(server) as client:
            names = [tool.name for tool in await client.list_tools()]
            assert "gw_demo_add" in names
            assert "gw_ping" in names
            result = await client.call_tool("gw_demo_add", {"a": 1, "b": 2})
            assert result.data == 3

    async def test_provider_exposes_the_runtime(self, runtime: MCPRuntime) -> None:
        assert RouterProvider(runtime).runtime is runtime

    async def test_needs_an_open_runtime(self) -> None:
        runtime = MCPRuntime()
        await runtime.close()
        with pytest.raises(RuntimeClosedError):
            runtime.as_mcp_server()


class TestGatewayConfig:
    @pytest.mark.parametrize(
        ("options", "message"),
        [
            ({"mode": "everything"}, "mode"),
            ({"max_results": 0}, "max_results"),
            ({"max_results": True}, "max_results"),
            ({"name": ""}, "name"),
            ({"unknown": 1}, "unknown"),
            (
                {"mode": "catalog", "search_options": {"always_visible": ["a"]}},
                "search_options apply only to search mode",
            ),
            (
                {"mode": "code", "search_options": {"always_visible": ["a"]}},
                "search_options apply only to search mode",
            ),
            (
                {"mode": "search", "code_mode_options": {"max_tool_calls": 3}},
                "code_mode_options apply only to code mode",
            ),
            (
                {"mode": "catalog", "code_mode_options": {"max_tool_calls": 3}},
                "code_mode_options apply only to code mode",
            ),
            (
                {"search_options": {"max_results": 3}},
                "search_options cannot set max_results",
            ),
            (
                {"mode": "code", "code_mode_options": {"discovery_tools": []}},
                "code_mode_options cannot set discovery_tools",
            ),
            ({"server_options": {"name": "other"}}, "server_options cannot set name"),
        ],
    )
    def test_rejects_invalid_options(self, options: dict[str, Any], message: str) -> None:
        with pytest.raises(ValidationError, match=message):
            GatewayConfig(**options)

    def test_accepts_options_of_its_mode(self) -> None:
        search = GatewayConfig(search_options={"search_tool_name": "find"})
        assert (search.mode, search.max_results) == ("search", 5)
        code = GatewayConfig(mode="code", code_mode_options={"max_tool_calls": 3})
        assert code.code_mode_options == {"max_tool_calls": 3}
        with pytest.raises(ValidationError, match="frozen"):
            search.mode = "catalog"  # type: ignore[misc]


class TestRouterSearchConfig:
    async def test_validates_its_values(self) -> None:
        async with MCPRuntime() as runtime:
            config = RouterSearchConfig(runtime=runtime)
            assert (config.max_results, dict(config.search_options)) == (5, {})
            with pytest.raises(ValidationError, match="search_options cannot set max_results"):
                RouterSearchConfig(runtime=runtime, search_options={"max_results": 2})
            with pytest.raises(ValidationError, match="max_results"):
                RouterSearchConfig(runtime=runtime, max_results=0)
            with pytest.raises(ValidationError, match="runtime"):
                RouterSearchConfig(runtime="not a runtime")  # type: ignore[arg-type]


def test_describe_errors() -> None:
    plain = ValueError()
    assert _describe(plain) == "ValueError"
    noted = ValueError()
    noted.add_note("first")
    noted.add_note("second")
    assert _describe(noted) == "ValueError: first; second"
    assert _describe(ValueError("detail")) == "ValueError: detail"
