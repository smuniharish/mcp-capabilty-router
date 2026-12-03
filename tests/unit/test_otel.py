from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastmcp import Client, FastMCP
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from pydantic import ValidationError

from mcp_capability_router import (
    CapabilityRequest,
    ExecuteRequest,
    GatewayConfig,
    MCPRuntime,
    OpenTelemetryConfig,
    PromptRequest,
    RefreshPolicy,
    RegisterServerRequest,
    ResourceTemplateRequest,
    RuntimeConfig,
    ServerRequest,
    ToolExecutionError,
    TracingMode,
)
from mcp_capability_router.otel import INSTRUMENTATION_NAME, OpenTelemetryInterceptor
from tests.support import FakeAdapter, mcp_prompt, mcp_resource, mcp_template, mcp_tool

if TYPE_CHECKING:
    from collections.abc import Iterator

    from mcp_capability_router import AdapterFactory

ON_REGISTER = RefreshPolicy(on_register=True)
SEARCH = "crm:tool:search"
LOOKUP = "crm:tool:lookup"


def traced(exporter: InMemorySpanExporter) -> TracerProvider:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider


def telemetry(exporter: InMemorySpanExporter, **options: Any) -> RuntimeConfig:
    return RuntimeConfig(telemetry=OpenTelemetryConfig(tracer_provider=traced(exporter), **options))


async def register(
    runtime: MCPRuntime,
    *,
    target: FastMCP | None = None,
    adapter_factory: AdapterFactory | None = None,
) -> None:
    await runtime.register(
        RegisterServerRequest(
            server_id="crm", target=target, adapter_factory=adapter_factory, refresh=ON_REGISTER
        )
    )


@pytest.fixture
def exporter() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    yield exporter
    exporter.clear()


@pytest.fixture(scope="module")
def global_spans() -> InMemorySpanExporter:
    """Spans of the global tracer provider, which FastMCP and the MCP SDK use."""
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture
def spans(global_spans: InMemorySpanExporter) -> Iterator[InMemorySpanExporter]:
    global_spans.clear()
    yield global_spans
    global_spans.clear()


def adapter() -> FakeAdapter:
    return FakeAdapter(
        tools=[mcp_tool("search", "Search records")],
        resources=[mcp_resource("file:///guide.md", "guide")],
        prompts=[mcp_prompt("summarize")],
        templates=[mcp_template("crm://{customer}", "customer")],
    )


def lookup_server(trace_ids: list[int]) -> FastMCP:
    server = FastMCP("crm")

    @server.tool
    def lookup(query: str) -> str:
        """Look up a record."""
        trace_ids.append(trace.get_current_span().get_span_context().trace_id)
        return query

    return server


def scopes(exporter: InMemorySpanExporter, name: str) -> list[tuple[str, SpanKind]]:
    return sorted(
        (
            (span.instrumentation_scope.name if span.instrumentation_scope else "", span.kind)
            for span in exporter.get_finished_spans()
            if span.name == name
        ),
        key=lambda scope: (scope[0], scope[1].name),
    )


async def test_operations_are_traced_by_default(exporter: InMemorySpanExporter) -> None:
    async with MCPRuntime(telemetry(exporter)) as runtime:
        await register(runtime, adapter_factory=adapter)
        await runtime.connect(ServerRequest(server_id="crm"))
        await runtime.execute(ExecuteRequest(capability_id=SEARCH, arguments={"q": "secret"}))
        await runtime.read_resource(
            CapabilityRequest(capability_id="crm:resource:file:///guide.md")
        )
        await runtime.get_prompt(PromptRequest(capability_id="crm:prompt:summarize"))
        await runtime.read_resource_template(
            ResourceTemplateRequest(
                capability_id="crm:resource_template:crm://{customer}",
                arguments={"customer": "ada@example.com"},
            )
        )
    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert set(spans) == {
        "initialize crm",
        "discover crm",
        "tools/call search",
        "resources/read file:///guide.md",
        "prompts/get summarize",
        "resources/read crm://{customer}",
    }
    template = dict(spans["resources/read crm://{customer}"].attributes or {})
    assert template["mcp_capability_router.resource.uri_template"] == "crm://{customer}"
    assert "ada@example.com" not in str(template)
    call = spans["tools/call search"]
    assert call.kind is SpanKind.CLIENT
    assert call.instrumentation_scope is not None
    assert call.instrumentation_scope.name == INSTRUMENTATION_NAME
    assert dict(call.attributes or {}) == {
        "mcp.method.name": "tools/call",
        "mcp_capability_router.server_id": "crm",
        "mcp_capability_router.operation": "call_tool",
        "gen_ai.tool.name": "search",
        "gen_ai.operation.name": "execute_tool",
        "mcp_capability_router.capability_id": "crm:tool:search",
    }
    attributes = spans["resources/read file:///guide.md"].attributes or {}
    assert attributes["mcp.resource.uri"] == "file:///guide.md"
    assert (spans["prompts/get summarize"].attributes or {})["gen_ai.prompt.name"] == "summarize"


async def test_failures_are_recorded(exporter: InMemorySpanExporter) -> None:
    failing = adapter()
    failing.failures["call_tool"] = [ToolExecutionError("bad input")]
    async with MCPRuntime(telemetry(exporter)) as runtime:
        await register(runtime, adapter_factory=lambda: failing)
        with pytest.raises(ToolExecutionError):
            await runtime.execute(ExecuteRequest(capability_id=SEARCH))
    span = next(s for s in exporter.get_finished_spans() if s.name == "tools/call search")
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == "bad input"
    assert (span.attributes or {})["error.type"] == "ToolExecutionError"
    assert [event.name for event in span.events] == ["exception"]
    assert "gen_ai.tool.call.arguments" not in (span.attributes or {})


async def test_recorded_failures_keep_url_credentials_out(
    exporter: InMemorySpanExporter,
) -> None:
    error = ToolExecutionError("failed at https://user:s3cr3t@crm.example.com/mcp?key=s3cr3t")
    error.__cause__ = OSError("cannot reach https://user:s3cr3t@crm.example.com/mcp")
    failing = adapter()
    failing.failures["call_tool"] = [error]
    async with MCPRuntime(telemetry(exporter)) as runtime:
        await register(runtime, adapter_factory=lambda: failing)
        with pytest.raises(ToolExecutionError):
            await runtime.execute(ExecuteRequest(capability_id=SEARCH))
    span = next(s for s in exporter.get_finished_spans() if s.name == "tools/call search")
    [event] = span.events
    attributes = dict(event.attributes or {})
    assert attributes["exception.message"] == "failed at https://crm.example.com/mcp"
    stacktrace = attributes["exception.stacktrace"]
    assert isinstance(stacktrace, str)
    assert "cannot reach https://crm.example.com/mcp" in stacktrace
    assert "s3cr3t" not in str(attributes)
    assert span.status.description == "failed at https://crm.example.com/mcp"


@pytest.mark.parametrize("capture", [True, False])
async def test_fastmcp_tool_content_capture(exporter: InMemorySpanExporter, capture: bool) -> None:
    async with MCPRuntime(telemetry(exporter, capture_tool_content=capture)) as runtime:
        await register(runtime, target=lookup_server([]))
        result = await runtime.execute(
            ExecuteRequest(capability_id=LOOKUP, arguments={"query": "acme"})
        )
    span = next(s for s in exporter.get_finished_spans() if s.name == "tools/call lookup")
    attributes = span.attributes or {}
    if capture:
        arguments = attributes["gen_ai.tool.call.arguments"]
        result_json = attributes["gen_ai.tool.call.result"]
        assert isinstance(arguments, str)
        assert isinstance(result_json, str)
        assert json.loads(arguments) == {"query": "acme"}
        output = json.loads(result_json)
        assert output["content"][0]["text"] == "acme"
        assert output["is_error"] is False
    else:
        assert "gen_ai.tool.call.arguments" not in attributes
        assert "gen_ai.tool.call.result" not in attributes
    assert result.content[0].text == "acme"


async def test_unserializable_content_does_not_break_tool_calls(
    exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    value = object()
    async with MCPRuntime(telemetry(exporter, capture_tool_content=True)) as runtime:
        await register(runtime, adapter_factory=adapter)
        with caplog.at_level(logging.WARNING, logger="mcp_capability_router"):
            result = await runtime.execute(
                ExecuteRequest(capability_id=SEARCH, arguments={"value": value})
            )
    assert result["arguments"]["value"] is value
    span = next(s for s in exporter.get_finished_spans() if s.name == "tools/call search")
    assert "gen_ai.tool.call.arguments" not in (span.attributes or {})
    assert "gen_ai.tool.call.result" not in (span.attributes or {})
    assert len([r for r in caplog.records if "Could not serialize tool content" in r.message]) == 2


async def test_custom_adapter_content_supports_datetime(exporter: InMemorySpanExporter) -> None:
    timestamp = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    async with MCPRuntime(telemetry(exporter, capture_tool_content=True)) as runtime:
        await register(runtime, adapter_factory=adapter)
        result = await runtime.execute(
            ExecuteRequest(capability_id=SEARCH, arguments={"at": timestamp})
        )
    assert result["arguments"]["at"] == timestamp
    span = next(s for s in exporter.get_finished_spans() if s.name == "tools/call search")
    attributes = span.attributes or {}
    arguments = attributes["gen_ai.tool.call.arguments"]
    assert isinstance(arguments, str)
    assert json.loads(arguments) == {"at": "2026-01-02T03:04:05Z"}


async def test_explicit_interceptor_controls_its_content_capture(
    exporter: InMemorySpanExporter,
) -> None:
    config = OpenTelemetryConfig(tracer_provider=traced(exporter), capture_tool_content=True)
    interceptor = OpenTelemetryInterceptor(config)
    assert interceptor.config is config
    async with MCPRuntime(RuntimeConfig(interceptors=[interceptor])) as runtime:
        await register(runtime, adapter_factory=adapter)
        await runtime.execute(ExecuteRequest(capability_id=SEARCH, arguments={"q": "private"}))
    span = next(s for s in exporter.get_finished_spans() if s.name == "tools/call search")
    assert (span.attributes or {})["gen_ai.tool.call.arguments"] == '{"q":"private"}'
    assert "gen_ai.tool.call.result" in (span.attributes or {})


async def test_an_explicit_interceptor_replaces_the_default(
    exporter: InMemorySpanExporter,
) -> None:
    default = InMemorySpanExporter()
    explicit = OpenTelemetryInterceptor(
        OpenTelemetryConfig(tracer=traced(exporter).get_tracer("my-agent"))
    )
    config = RuntimeConfig(
        interceptors=[explicit],
        telemetry=OpenTelemetryConfig(tracer_provider=traced(default)),
    )
    async with MCPRuntime(config) as runtime:
        await register(runtime, adapter_factory=adapter)
        await runtime.execute(ExecuteRequest(capability_id=SEARCH))
    assert [span.name for span in exporter.get_finished_spans()] == [
        "discover crm",
        "tools/call search",
    ]
    assert default.get_finished_spans() == ()


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("router", [(INSTRUMENTATION_NAME, SpanKind.CLIENT)]),
        ("fastmcp", [("fastmcp", SpanKind.CLIENT), ("fastmcp", SpanKind.SERVER)]),
        (
            "all",
            [
                ("fastmcp", SpanKind.CLIENT),
                ("fastmcp", SpanKind.SERVER),
                (INSTRUMENTATION_NAME, SpanKind.CLIENT),
            ],
        ),
        ("off", []),
    ],
)
async def test_tracing_modes_choose_the_operation_spans(
    spans: InMemorySpanExporter,
    mode: TracingMode,
    expected: list[tuple[str, SpanKind]],
) -> None:
    trace_ids: list[int] = []
    async with MCPRuntime(RuntimeConfig(tracing=mode)) as runtime:
        await register(runtime, target=lookup_server(trace_ids))
        await runtime.execute(ExecuteRequest(capability_id=LOOKUP, arguments={"query": "acme"}))
    assert scopes(spans, "tools/call lookup") == expected
    # The MCP SDK's transport span is recorded in every mode.
    assert scopes(spans, "MCP send tools/call lookup") == [("mcp-python-sdk", SpanKind.CLIENT)]
    [transport] = [s for s in spans.get_finished_spans() if s.name == "MCP send tools/call lookup"]
    assert transport.context is not None
    assert trace_ids == [transport.context.trace_id]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("off", [(INSTRUMENTATION_NAME, SpanKind.CLIENT)]),
        (
            "fastmcp",
            [
                ("fastmcp", SpanKind.CLIENT),
                ("fastmcp", SpanKind.SERVER),
                (INSTRUMENTATION_NAME, SpanKind.CLIENT),
            ],
        ),
    ],
)
async def test_an_explicit_interceptor_traces_in_every_mode(
    spans: InMemorySpanExporter,
    mode: TracingMode,
    expected: list[tuple[str, SpanKind]],
) -> None:
    config = RuntimeConfig(tracing=mode, interceptors=[OpenTelemetryInterceptor()])
    async with MCPRuntime(config) as runtime:
        await register(runtime, target=lookup_server([]))
        await runtime.execute(ExecuteRequest(capability_id=LOOKUP, arguments={"query": "acme"}))
    assert scopes(spans, "tools/call lookup") == expected


async def test_the_router_span_parents_the_transport_and_the_server(
    spans: InMemorySpanExporter,
) -> None:
    trace_ids: list[int] = []
    async with MCPRuntime() as runtime:
        await register(runtime, target=lookup_server(trace_ids))
        await runtime.execute(ExecuteRequest(capability_id=LOOKUP, arguments={"query": "acme"}))
    finished = {span.name: span for span in spans.get_finished_spans()}
    router, transport = finished["tools/call lookup"], finished["MCP send tools/call lookup"]
    assert router.context is not None
    assert transport.parent is not None
    assert transport.parent.span_id == router.context.span_id
    assert trace_ids == [router.context.trace_id]


async def test_the_gateway_keeps_its_server_spans(spans: InMemorySpanExporter) -> None:
    async with MCPRuntime() as runtime:
        await register(runtime, target=lookup_server([]))
        spans.clear()
        async with Client(runtime.as_mcp_server(GatewayConfig(mode="catalog"))) as client:
            await client.call_tool("crm_lookup", {"query": "acme"})
    assert scopes(spans, "tools/call crm_lookup") == [
        ("fastmcp", SpanKind.CLIENT),
        ("fastmcp", SpanKind.SERVER),
    ]
    assert scopes(spans, "tools/call lookup") == [(INSTRUMENTATION_NAME, SpanKind.CLIENT)]


def test_the_default_configuration() -> None:
    assert OpenTelemetryInterceptor().config == OpenTelemetryConfig()
    config = RuntimeConfig()
    assert (config.tracing, config.telemetry.capture_tool_content) == ("router", False)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"tracer": object()}, "tracer"),
        ({"tracer_provider": object()}, "tracer_provider"),
        ({"capture_tool_content": "false"}, "capture_tool_content"),
        ({"capture_tool_content": 1}, "capture_tool_content"),
        ({"unknown": 1}, "unknown"),
    ],
)
def test_telemetry_options_are_validated(options: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        OpenTelemetryConfig(**options)


def test_the_tracing_mode_is_validated() -> None:
    with pytest.raises(ValidationError, match="tracing"):
        RuntimeConfig(tracing="verbose")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="telemetry"):
        RuntimeConfig(telemetry=object())  # type: ignore[arg-type]
