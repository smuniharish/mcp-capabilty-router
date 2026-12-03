# Downstream customization

The router accepts application-owned downstream objects instead of hiding their
configuration behind another settings layer. Each one is passed through a single,
immutable configuration object; an invalid value raises `pydantic.ValidationError`
when the object is created.

## Extension inventory

| Dependency | Customization | Router entry point |
| --- | --- | --- |
| refresh-engine | `StateStore`, including durable stores | `RefreshPolicy.state_store` or `RuntimeConfig.state_store_factory` |
| refresh-engine | Async `FingerprintStrategy` | `RefreshPolicy.fingerprint` |
| refresh-engine | `EventPublisher`, async handlers | `RefreshPolicy.events` and `RefreshPolicy.event_handlers` |
| refresh-engine | Concurrency, overlap, failures, retries, timeouts | `RefreshPolicy.config` (`RefreshConfig`) |
| refresh-engine | Async `MetricsSink` | `RuntimeConfig.metrics` |
| purgatory | Thresholds, TTL, exclusions, unit of work | `ResiliencePolicy.circuit_breaker` |
| tenacity | Attempt limits, waits, retry callbacks and predicates | `ResiliencePolicy.retry` (`AsyncRetrying`) |
| aiolimiter | Quotas and periods | `ResiliencePolicy.rate_limiter` (`AsyncLimiter`) |
| FastMCP | Auth, timeout, roots, sampling, elicitation, progress and message handlers | `RegisterServerRequest.client_options`, `FastMCPConfig.client_options`, or a prebuilt `Client` |
| Any MCP client | `MCPAdapter` subclass | `RegisterServerRequest.adapter_factory` |
| FastMCP | Server name, instructions, auth, middleware, lifespan, transforms, providers | `GatewayConfig.name` and `GatewayConfig.server_options` |
| FastMCP | Search tool names, always-visible tools, result serializer | `GatewayConfig.search_options` or `RouterSearchConfig.search_options` |
| FastMCP | Code mode sandbox, tool names, call limits, timeouts | `GatewayConfig.code_mode_options` |
| RetrievalLoom | Engine configuration, fusion, rerankers, stores (such as Qdrant), resources | `LoomRetrieverConfig` (`config`, `components`, `resources`, `engine_id`) |
| RetrievalLoom | Tenant and collection, access-policy identity, per-query execution | `LoomRetrieverConfig` (`scope`, `principal`, `claims`, `execution`) |
| Any embedding model | `Embedder` subclass | `LoomRetrieverConfig.embedder` |
| LangChain (`langchain` extra) | Embeddings, `VectorStore`, document compressor | `LangChainEmbedder`, `VectorStoreRetrieverConfig` |
| LangChain (`langchain` extra) | Model, tool policy, agent middleware | Application-owned agent plus `CapabilityRoutingMiddleware(CapabilityRoutingConfig(...))` |
| OpenTelemetry | Tracer, tracer provider, tool content capture | `RuntimeConfig.telemetry` (`OpenTelemetryConfig`) and `RuntimeConfig.tracing` |
| OpenTelemetry | Interceptor position in the chain | `OpenTelemetryInterceptor(OpenTelemetryConfig(...))` in `RuntimeConfig.interceptors` |
| OpenTelemetry | Meter, providers and exporters | refresh-engine's `OpenTelemetryMetricsSink` as `RuntimeConfig.metrics` |
| Any cache backend | `ResultCacheStore` subclass, TTL, cacheable tools | `ToolResultCacheConfig` (`store`, `ttl`, `cacheable`) |
| Any middleware | `Interceptor` subclasses or async functions | `RuntimeConfig.interceptors` |

`mcp`, `httpx2`, and `anyio` support transport types and error handling. These are
implementation dependencies rather than independently configurable services. Logging uses the standard Python logger.

## Ownership

The runtime closes its registry and retriever, adapters from registered factories,
and clients it creates. A prebuilt FastMCP `Client`, RetrievalLoom component, external vector store,
refresh StateStore, event publisher, cache store, circuit factory, Redis client,
or telemetry provider remains application-owned. Close these after all runtimes
using them have stopped. An `AsyncExitStack` is useful for shared resources.

## The runtime

`RuntimeConfig` holds every part of an `MCPRuntime`:

```python
from refresh_engine import InMemoryMetrics, InMemoryStateStore

from mcp_capability_router import (
    InMemoryRegistry,
    LoomRetriever,
    MCPRuntime,
    ResiliencePolicy,
    RuntimeConfig,
)


def state_store(server_id: str) -> InMemoryStateStore:
    return InMemoryStateStore()


runtime = MCPRuntime(
    RuntimeConfig(
        registry=InMemoryRegistry(),
        retriever=LoomRetriever(),
        max_concurrency=32,
        resilience=ResiliencePolicy(operation_timeout=10.0),
        interceptors=(),
        metrics=InMemoryMetrics(),
        state_store_factory=state_store,
    )
)
```

| Field | Default | Purpose |
| --- | --- | --- |
| `registry` | `InMemoryRegistry` | Where capability metadata is stored |
| `retriever` | `LoomRetriever` with an in-memory engine | How capabilities are ranked |
| `max_concurrency` | `16` | Server operations running at the same time, across all servers |
| `resilience` | `ResiliencePolicy()` | Timeouts, retries, rate limit, circuit breakers, and per-server concurrency of servers registered without their own policy |
| `interceptors` | `()` | `Interceptor` instances or async functions wrapping every server operation, in order |
| `metrics` | `None` | refresh-engine `MetricsSink` for operation and refresh metrics |
| `state_store_factory` | `None` (in memory) | Creates the refresh state store of each server registered without `RefreshPolicy.state_store`; called with the server ID, and may be async |
| `tracing` | `"router"` | Which spans server operations record: `"router"`, `"fastmcp"`, `"all"`, or `"off"` |
| `telemetry` | `OpenTelemetryConfig()` | Tracer, tracer provider, and tool content capture of the router's spans |

Give each runtime its own registry and retriever: the runtime owns and closes them.
A state store returned by `state_store_factory` must not be shared between servers.

## FastMCP client options

```python
from mcp_capability_router import RegisterServerRequest

await runtime.register(
    RegisterServerRequest(
        server_id="catalog",
        target="https://catalog.example.com/mcp",
        client_options={"timeout": 30, "roots": ["/srv/catalog"]},
    )
)
```

`client_options` are forwarded to FastMCP's `Client` constructor without narrowing its
extension surface: `auth`, `timeout`, `init_timeout`, `client_info`, `roots`, and the
sampling, elicitation, logging, progress, and message handlers. Do not combine client
options with a prebuilt `Client`: configure that client directly instead.

To build the adapter yourself, pass `adapter_factory` instead of `target`. It returns
any `MCPAdapter`, may be async, and is called on first use and again after
`reconnect` or a lost connection. `FastMCPAdapter(FastMCPConfig(...))` takes the same
`target` and `client_options`:

```python
from mcp_capability_router import FastMCPAdapter, FastMCPConfig, RegisterServerRequest


def catalog_adapter() -> FastMCPAdapter:
    return FastMCPAdapter(
        FastMCPConfig(
            target="https://catalog.example.com/mcp",
            client_options={"timeout": 30},
        )
    )


await runtime.register(RegisterServerRequest(server_id="catalog", adapter_factory=catalog_adapter))
```

Give exactly one of `target` and `adapter_factory`. `RegisterServerRequest` also takes
the server's `refresh` policy (`RefreshPolicy`) and `resilience` policy
(`ResiliencePolicy`, the runtime's when `None`).

## Retrieval engine

`LoomRetrieverConfig` exposes every part of the RetrievalLoom engine:

```python
from retrievalloom import Components, EngineResources, RetrievalExecutionConfig, Scope

from mcp_capability_router import LoomRetriever, LoomRetrieverConfig, MCPRuntime, RuntimeConfig

retriever = LoomRetriever(
    LoomRetrieverConfig(
        embedder=my_embedder,
        components=Components(reranker=my_reranker),
        resources=EngineResources(data_dir=index_dir),
        engine_id="capabilities",
        scope=Scope(tenant_id="acme", collection="capabilities"),
        principal="router",
        claims=("catalog:read",),
        execution=RetrievalExecutionConfig(timeout=2.0),
        fetch_limit=50,
        max_documents=50_000,
    )
)
runtime = MCPRuntime(RuntimeConfig(retriever=retriever))
```

| Field | Purpose |
| --- | --- |
| `embedder` | An `Embedder` for dense ranking, fused with BM25 |
| `config` | A RetrievalLoom `EngineConfig` replacing the default ranking methods and fusion |
| `components` | RetrievalLoom `Components`: a reranker in `reranker`, durable stores such as a Qdrant vector store, an access policy, a cache, or a provenance recorder |
| `resources` | RetrievalLoom `EngineResources`; a `data_dir` keeps the index in files across restarts |
| `engine_id` | The engine ID in RetrievalLoom's logs, metrics, and provenance |
| `scope` | The tenant, namespace, and collection holding the capabilities |
| `principal`, `claims` | The identity passed with every request, for access policies |
| `execution` | Per-query `RetrievalExecutionConfig` overrides, such as a timeout |
| `fetch_limit` | Matches fetched before ties are broken (default `50`) |
| `max_documents` | Capabilities kept indexed (default `50_000`) |

Give an embedding model either as `embedder` or as `components.embedding`, not both.
The retriever never closes components it is given. See
[Retrieval](retrieval.md) for ranking details.

## Gateway options

`GatewayConfig` passes options through to FastMCP:

```python
from mcp_capability_router import GatewayConfig

server = runtime.as_mcp_server(
    GatewayConfig(
        name="catalog-gateway",
        mode="search",
        max_results=8,
        search_options={"always_visible": ["catalog_search"]},
        server_options={"instructions": "Search for a tool, then call it."},
    )
)
```

`search_options` go to FastMCP's `BaseSearchTransform` in search mode,
`code_mode_options` to FastMCP's `CodeMode` in code mode, and `server_options` to
`fastmcp.FastMCP`. Options for another mode, or options that the configuration sets
itself (`max_results`, `discovery_tools`, `name`), raise `pydantic.ValidationError`.
To add router search to a FastMCP server of your own, use
`RouterSearchTransform(RouterSearchConfig(runtime=..., max_results=..., search_options=...))`.
See [the gateway](gateway.md).

## Tracing

`RuntimeConfig.tracing` chooses which spans are recorded, and `RuntimeConfig.telemetry`
configures the router's own:

```python
from opentelemetry import trace

from mcp_capability_router import MCPRuntime, OpenTelemetryConfig, RuntimeConfig

runtime = MCPRuntime(
    RuntimeConfig(
        tracing="router",
        telemetry=OpenTelemetryConfig(
            tracer=trace.get_tracer("my-service"),
            capture_tool_content=True,
        ),
    )
)
```

`OpenTelemetryConfig` takes a `tracer`, or a `tracer_provider` whose
`mcp_capability_router` tracer is used, and `capture_tool_content`, which records tool
arguments and results and is `False` by default.
To place tracing elsewhere in the interceptor chain, pass
`OpenTelemetryInterceptor(OpenTelemetryConfig(...))` among `RuntimeConfig.interceptors`;
the runtime then adds none. See [Observability](observability.md).

## Result caching

```python
from mcp_capability_router import (
    InMemoryResultCacheStore,
    InMemoryResultCacheStoreConfig,
    MCPRuntime,
    RuntimeConfig,
    ToolResultCache,
    ToolResultCacheConfig,
)

store = InMemoryResultCacheStore(InMemoryResultCacheStoreConfig(max_entries=1024))
cache = ToolResultCache(ToolResultCacheConfig(ttl=60, store=store))
runtime = MCPRuntime(RuntimeConfig(interceptors=[cache]))
await cache.invalidate("catalog")
```

Only read-only tools are cached by default. Override `cacheable` only for tools
whose results can safely be reused. Errors and `None` are not cached. Concurrent
identical calls share one in-flight request, and every caller receives its own copy
of the result. The cache runs outside circuit breaking, allowing a cached
read while the server is down.

Results are shared only within a partition. By default each authenticated gateway
caller has its own, from a fingerprint of its access token's whole authorization
context, including claims such as a tenant or a role; pass
`partition`, a function of the `OperationContext`, to separate tenants or users in
another way. See [Isolation and security](security.md#keep-cached-results-apart).

Subclass `ResultCacheStore` to replace storage; the Redis
[example](../examples.md#redis-shared-state) uses JSON serialization and Redis TTLs.
Invalidate after relevant writes. Neither TTL nor caching provides an authorization
boundary.

## Interceptors, metrics, and resilience

`RuntimeConfig.interceptors` wrap every server operation, in order; see
[Extending](extending.md). `RuntimeConfig.metrics` receives operation and refresh
metrics; see [Observability](observability.md). `ResiliencePolicy` sets
`operation_timeout`, `retry`, `retry_unsafe_tools`, `rate_limiter`,
`circuit_breaker`, and `max_concurrency`, for the runtime in `RuntimeConfig.resilience`
or for one server in `RegisterServerRequest.resilience`; see
[Resilience](resilience.md).
