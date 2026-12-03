"""OpenTelemetry tracing of server operations.

The runtime traces every server operation by default, through the
`OpenTelemetryInterceptor` that it adds for its `RuntimeConfig.tracing` mode. Tracing uses only
the OpenTelemetry API, so it records nothing until the application configures an
OpenTelemetry SDK; provider configuration and shutdown remain application-owned.
For metrics, pass a `refresh_engine.otel.OpenTelemetryMetricsSink` (the `otel`
extra) as `RuntimeConfig.metrics`.
"""

from __future__ import annotations

import logging
import traceback
from typing import Any, Literal

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode, Tracer, TracerProvider
from pydantic import TypeAdapter

from ._internal.model import Flag, FrozenModel
from ._internal.translation import redact_secrets
from ._internal.version import VERSION
from .contracts import Interceptor, InterceptorRequest, Operation
from .models import Prompt, Resource, ResourceTemplate, Tool

__all__ = [
    "INSTRUMENTATION_NAME",
    "OpenTelemetryConfig",
    "OpenTelemetryInterceptor",
    "TracingMode",
]

INSTRUMENTATION_NAME = "mcp_capability_router"
"""The instrumentation scope of the router's spans."""

logger = logging.getLogger("mcp_capability_router")

type TracingMode = Literal["router", "fastmcp", "all", "off"]
"""Which spans the runtime's server operations record.

- `"router"`: one router span per operation, such as `tools/call search_docs`.
  FastMCP's own spans within the operation are suppressed, so the trace has no
  duplicates; this includes the server spans of in-process servers.
- `"fastmcp"`: FastMCP's own spans only, as without the router.
- `"all"`: the router span with FastMCP's spans nested in it, for debugging.
- `"off"`: neither router nor FastMCP spans.

In every mode the trace context is propagated to servers, so the spans that a
remote server records nest under the operation. The MCP SDK's transport spans
(`MCP send ...`) and the spans of the gateway's incoming requests are recorded
as configured by the MCP SDK and FastMCP.
"""

_METHODS = {
    Operation.CONNECT: "initialize",
    Operation.DISCOVER: "discover",
    Operation.CALL_TOOL: "tools/call",
    Operation.READ_RESOURCE: "resources/read",
    Operation.GET_PROMPT: "prompts/get",
}
_JSON_ADAPTER = TypeAdapter(Any)


def _record_content(span: trace.Span, attribute: str, value: Any) -> None:
    try:
        content = _JSON_ADAPTER.dump_json(value, by_alias=True).decode("utf-8")
    except (TypeError, ValueError, RecursionError, OverflowError):
        logger.warning("Could not serialize tool content for span attribute %s", attribute)
    else:
        span.set_attribute(attribute, content)


class OpenTelemetryConfig(FrozenModel):
    """How `OpenTelemetryInterceptor` records spans.

    Raises:
        pydantic.ValidationError: If a value is invalid.
    """

    tracer: Tracer | None = None
    """The tracer; the `mcp_capability_router` tracer of `tracer_provider` when
    `None`."""

    tracer_provider: TracerProvider | None = None
    """The provider of the default tracer; the global tracer provider when `None`.
    Ignored when `tracer` is given."""

    capture_tool_content: Flag = False
    """Record tool arguments and results as JSON in the `gen_ai.tool.call.arguments`
    and `gen_ai.tool.call.result` span attributes. Off by default, as the
    OpenTelemetry conventions require, since they can contain sensitive data."""


class OpenTelemetryInterceptor(Interceptor):
    """Records a client span for every server operation.

    Spans follow the OpenTelemetry semantic conventions for MCP: they are named
    after the MCP method and its target, as in `tools/call search_docs`, and carry
    `mcp.method.name`, `gen_ai.tool.name`, `gen_ai.prompt.name`, or
    `mcp.resource.uri`, along with `mcp_capability_router.server_id`. A failed
    operation sets the span status to error, records the exception, and sets
    `error.type`; URLs in the recorded messages and stack traces lose their user
    information and query strings, which may hold credentials. Tool arguments and
    results can contain sensitive data, so they are recorded only with
    `OpenTelemetryConfig(capture_tool_content=True)`.

    The runtime adds one, configured by `RuntimeConfig.telemetry`, as its
    outermost interceptor in the `"router"` and `"all"` tracing modes, so its
    span covers the other interceptors and every attempt of the operation. Pass
    one among `RuntimeConfig.interceptors` to choose its position instead; the
    runtime then adds none.

    Example:
        ```python
        from opentelemetry import trace

        interceptor = OpenTelemetryInterceptor(
            OpenTelemetryConfig(tracer=trace.get_tracer("my-agent"))
        )
        runtime = MCPRuntime(RuntimeConfig(interceptors=[interceptor]))
        ```
    """

    def __init__(self, config: OpenTelemetryConfig | None = None) -> None:
        """Create an interceptor; `OpenTelemetryConfig()` when `config` is `None`."""
        config = config if config is not None else OpenTelemetryConfig()
        self._config = config
        self._tracer = (
            config.tracer
            if config.tracer is not None
            else trace.get_tracer(INSTRUMENTATION_NAME, VERSION, config.tracer_provider)
        )

    @property
    def config(self) -> OpenTelemetryConfig:
        """The configuration of the interceptor."""
        return self._config

    async def __call__(self, request: InterceptorRequest, /) -> Any:
        """Run the operation inside a span."""
        context, call_next = request.context, request.call_next
        method = _METHODS[context.operation]
        attributes: dict[str, str] = {
            "mcp.method.name": method,
            "mcp_capability_router.server_id": context.server_id,
            "mcp_capability_router.operation": str(context.operation),
        }
        target = context.server_id
        capability = context.capability
        if isinstance(capability, Tool):
            attributes["gen_ai.tool.name"] = capability.name
            attributes["gen_ai.operation.name"] = "execute_tool"
            target = capability.name
        elif isinstance(capability, Prompt):
            attributes["gen_ai.prompt.name"] = capability.name
            target = capability.name
        elif isinstance(capability, Resource):
            # Servers may put credentials in the user information or query of a URI.
            attributes["mcp.resource.uri"] = redact_secrets(capability.uri)
            target = attributes["mcp.resource.uri"]
        elif isinstance(capability, ResourceTemplate):
            # The template, not the URI it expands to, which may carry the values
            # of its variables.
            attributes["mcp_capability_router.resource.uri_template"] = capability.uri_template
            target = capability.uri_template
        if capability is not None:
            attributes["mcp_capability_router.capability_id"] = redact_secrets(
                capability.capability_id
            )
        with self._tracer.start_as_current_span(
            f"{method} {target}",
            kind=SpanKind.CLIENT,
            attributes=attributes,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            capture = (
                self._config.capture_tool_content
                and context.operation is Operation.CALL_TOOL
                and span.is_recording()
            )
            if capture:
                _record_content(span, "gen_ai.tool.call.arguments", context.arguments)
            try:
                result = await call_next()
            except BaseException as error:
                span.set_attribute("error.type", type(error).__qualname__)
                message = redact_secrets(str(error))
                stacktrace = "".join(traceback.format_exception(error))
                span.record_exception(
                    error,
                    attributes={
                        "exception.message": message,
                        "exception.stacktrace": redact_secrets(stacktrace),
                    },
                )
                span.set_status(Status(StatusCode.ERROR, message or None))
                raise
            if capture:
                _record_content(span, "gen_ai.tool.call.result", result)
            return result
