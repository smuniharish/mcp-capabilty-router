"""The configuration of `MCPRuntime`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from refresh_engine import MetricsSink, StateStore

from ._internal.model import FrozenModel, PositiveInt, instance_or_async_function
from .contracts import CapabilityRegistry, CapabilityRetriever, Interceptor, InterceptorLike
from .otel import OpenTelemetryConfig, TracingMode
from .resilience import ResiliencePolicy

type StateStoreFactory = Callable[[str], StateStore | Awaitable[StateStore]]
"""Creates the refresh state store of a server from its ID; may be async."""


class RuntimeConfig(FrozenModel):
    """Everything an `MCPRuntime` is built from.

    Every part is replaceable: the registry that stores capability metadata, the
    retriever that ranks it, the resilience policy, the interceptors, the
    metrics sink, the refresh state stores, and the tracing. A registry or
    retriever given here is owned by the runtime built from the configuration,
    which closes it, so give each runtime its own.

    Example:
        ```python
        runtime = MCPRuntime(
            RuntimeConfig(
                max_concurrency=32,
                resilience=ResiliencePolicy(operation_timeout=10.0),
                telemetry=OpenTelemetryConfig(capture_tool_content=False),
            )
        )
        ```

    Raises:
        pydantic.ValidationError: If a value is invalid.
    """

    registry: CapabilityRegistry | None = None
    """Where capability metadata is stored; an `InMemoryRegistry` when `None`."""

    retriever: CapabilityRetriever | None = None
    """How capabilities are ranked; a `LoomRetriever` with an in-memory
    RetrievalLoom engine when `None`."""

    max_concurrency: PositiveInt = 16
    """The maximum number of server operations that run at the same time, across
    all servers."""

    resilience: ResiliencePolicy = ResiliencePolicy()
    """The timeouts, retries, rate limit, circuit breakers, and per-server
    concurrency of every server registered without its own policy. By default no
    timeout, a single attempt, and in-memory circuit breakers per server."""

    interceptors: tuple[
        Annotated[InterceptorLike, instance_or_async_function(Interceptor, "interceptor")],
        ...,
    ] = ()
    """`Interceptor` instances or async functions that wrap every server
    operation, in order."""

    metrics: MetricsSink | None = None
    """A refresh-engine metrics sink that receives the counters and durations of
    server operations and refreshes."""

    state_store_factory: StateStoreFactory | None = None
    """Creates the refresh state store of each server registered without a
    `RefreshPolicy.state_store`, called with the server ID at registration. It
    may be an async function. The state lives in memory when `None`."""

    tracing: TracingMode = "router"
    """Which client spans server operations record: `"router"` records one span per
    operation and suppresses FastMCP's client spans for it, `"fastmcp"` leaves
    tracing to FastMCP, `"all"` records both, and `"off"` records neither. Spans
    are recorded only once the application configures an OpenTelemetry SDK."""

    telemetry: OpenTelemetryConfig = OpenTelemetryConfig()
    """The tracer and content capture of the router's spans. An
    `OpenTelemetryInterceptor` in `interceptors` takes their place."""
