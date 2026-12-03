# Changelog

All notable changes are recorded here using
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Added

- `RefreshPolicy(on_server_change=True)` refreshes a server when it announces a
  changed list of tools, resources, or prompts, through MCP subscriptions or the
  list-changed notifications of earlier protocol versions. Custom adapters report
  announcements by overriding `MCPAdapter.changes`.
- Resource templates are discovered, retrieved, and read with
  `MCPRuntime.read_resource_template`, and offered through the gateway.
- `caller_partition` and `ToolResultCacheConfig(partition=...)` keep cached results
  apart between callers, such as the authenticated clients of a gateway. The
  default partition is a SHA-256 fingerprint of the caller's whole authorization
  context, including custom claims such as a tenant or a role, and unauthenticated
  calls use the separate `"anonymous"` partition.
- Examples of the official Git, Fetch, and Everything servers, of dynamic discovery,
  of a complete LangGraph workflow with registration from a tool result, and of a
  complete deployment, with a table of the features each example shows.
- Benchmarks of retrieval and indexing from 1,000 to 100,000 capabilities.

### Changed

- Tool arguments and results are recorded on spans only with
  `OpenTelemetryConfig(capture_tool_content=True)`, and credentials in URLs are
  removed from exception messages and stack traces on spans.
- Validation errors omit the input values, and `repr` omits server targets and
  client options, so credentials do not reach logs.
- Retries apply only to connection failures, timeouts, rate limits, and unavailable
  servers.
- Bursts of change events from async iterables are merged into one refresh, as
  they are from queues.
- Server- and type-filtered retrieval avoids scanning unrelated registry entries,
  and the capabilities of removed servers leave the index.
- Adapter calls, candidate retrieval, registry filtering, interceptors, and cache
  writes receive their parameters through request objects. The request objects and
  `InMemoryResultCacheStoreConfig` and `RoutedToolConfig` validate their fields
  when created: counts must be positive integers, and time-to-live values finite,
  positive numbers, so `True`, `"5"`, `0`, NaN, and infinity raise
  `pydantic.ValidationError` without reaching a store or retriever.
- Server connections are leased, so a refresh or reconnection never closes a
  connection that a call is still using.
- The `openai` and `pyrefly` pins are raised to 3.63.0 and 1.5.2.
- `GatewayConfig` omits `server_options` and `code_mode_options` from its `repr`,
  and URLs in router errors lose their user information, query string, and fragment.
- Capability IDs are built only by the router; `Capability.capability_id`
  documents their `<server_id>:<type>:<name>` format.
- A query whose candidates are all indexed skips reconciling the whole index.
- The project no longer forces an incompatible Tenacity version into the
  Deep Agents dependency tree. Its example and integration instructions are
  removed until upstream requirements align with the runtime.

### Fixed

- `LoomRetriever.close` waits for running queries before closing the engine, closes
  it exactly once however many callers close concurrently, and reports a failed
  close to the next `close` when its caller was cancelled. A query or refresh that
  races `close` never uses a closed engine, and the runtime refuses retrievals that
  `close` overtook instead of starting a new engine.
- A failed or cancelled index update no longer leaves its documents in the
  retriever's tokenizer.
- Registering, unregistering, and refreshing the same server concurrently leaves
  the runtime consistent.
- A failed reconnection closes the connection it replaced once no call uses it, and
  a connection that fails while opening or is cancelled is closed exactly once.
- Closing a connection is one shared operation: a cancelled `close` leaves it
  running instead of reporting it complete, a later `close` waits for the same
  operation, and a failed close is reported rather than repeated.
  `FastMCPAdapter.close` reports the session closed only once the client has
  exited.
- URLs whose password contains an unencoded `/`, `?`, `#`, or `@` lose their user
  information in errors and spans, and values labelled as credentials, such as
  `Authorization: Bearer …`, `password=…`, or `"api_key": "…"`, are replaced by
  `[redacted]`.
- A close that fails after its caller was cancelled is reported by the next `close`
  of the server or runtime, once, instead of being lost; several failures are
  raised together as an `ExceptionGroup`.
- `InMemoryRegistry.list` filtered by type, or by server and type, reads secondary
  indexes instead of scanning every capability, so it costs time in proportion to
  the matches.
- The core test suite runs without the `otel` extra, because the `test` group
  includes `opentelemetry-sdk`.
- A server whose change stream ends, or does not support notifications, is not
  subscribed to again until it reconnects; transient stream errors retry with
  backoff from 1 to 30 seconds.
- The complete LangGraph example reports failed retrieval, discovery,
  registration, and execution as the answer of the request.

## [3.0.0]

### Changed

- Every public operation and component takes a single input object. `MCPRuntime`
  takes a `RuntimeConfig`; runtime operations take request models such as
  `RegisterServerRequest`, `ServerRequest`, `RefreshServersRequest`,
  `RetrieveRequest`, `CapabilityRequest`, `ExecuteRequest`, `PromptRequest`,
  `ToolRequest`, `RouteToolsRequest`, and `ResolveToolRequest`.
- Components are configured with `FastMCPConfig`, `GatewayConfig`,
  `RouterSearchConfig`, `LoomRetrieverConfig`, `ToolResultCacheConfig`,
  `OpenTelemetryConfig`, `CapabilityRoutingConfig`, and
  `VectorStoreRetrieverConfig`. Invalid values raise `pydantic.ValidationError`.
- `MCPRuntime.register` registers every server, from a FastMCP target or an
  adapter factory, and `MCPRuntime.refresh` refreshes one, several, or all servers
  and returns the result of each server by ID.
- `RuntimeConfig` exposes the downstream customization points: the FastMCP client
  options of each server, the refresh-engine state store, the RetrievalLoom engine
  configuration, components, resources, and execution scope, the gateway's search,
  code-mode, and FastMCP server options, and the OpenTelemetry tracer and tracer
  provider.
- `RefreshPolicy` and `ResiliencePolicy` are immutable Pydantic models.
- The RetrievalLoom reranker is configured through `Components(reranker=...)`.
- Added `capability_server_id`.
- Raised every dependency to its latest stable release.
- The model examples create and close their HTTP clients inside the event loop.

### Added

- Live PyPI download badges and a link to interactive download charts.

## [2.0.1]

### Changed

- Simplified public architecture diagrams and lifecycle explanations while retaining
  integration and operational contracts.
- Clarified lazy connections and the default capture of tool content in traces.
- Aligned package metadata and installation guidance with the supported Python
  3.12–3.14 range required by RetrievalLoom.
- Rechecked declared dependencies against stable PyPI releases and corrected skill
  compatibility metadata.
- Documented the unresolved Deep Agents and refresh-engine dependency conflict.
- Made the OpenTelemetry example's concurrent sibling spans print in a stable order.

## [2.0.0]

### Changed

- `LoomRetriever` is the default retriever. It ranks with a [RetrievalLoom](https://pypi.org/project/retrievalloom/)
  engine: BM25 without arguments, BM25 and dense rankings fused by reciprocal rank
  fusion with an `Embedder`, and optionally reordered by a RetrievalLoom reranker.
- The ranking methods and their fusion are configured with a RetrievalLoom `EngineConfig` through
  `LoomRetriever(config=...)`.
- Supported Python versions are 3.12 through 3.14.
- The retriever conformance suite in `mcp_capability_router.testing` closes the
  retriever after each test.
- Example `18_durable_index.py` shows a capability index kept in a data
  directory, or in a Qdrant server, that a restarted process does not embed again.
- Examples 08 and 18 load a LangChain embedding model or a local sentence-transformers
  model, and example 08 an optional cross-encoder reranker.
- `qdrant-client` is installed through RetrievalLoom.
- Minimum dependency versions are raised to their latest compatible releases:
  fastmcp 4.2.1, httpx2 2.16.2, refresh-engine 1.0.1, langchain-core 1.8.2,
  zensical 0.1.2, deepagents 0.7.39, langchain-openai 1.8.1, langgraph 1.2.22,
  openai 3.55.0, and the build backend uv-build 0.13.9.
- The architecture and retrieval documentation describe the runtime's behavior at
  the level that integrations need, and the refresh flow diagram is simplified.

### Added

- The Agent Skills guide lists the skills that RetrievalLoom, refresh-engine,
  FastMCP, and LangChain publish, and how to install them.
- `LoomRetriever(reranker=...)` reorders the fused matches, for example with a
  cross-encoder.
- `LoomRetriever(resources=EngineResources(data_dir=...))` keeps the index in files
  across restarts.
- A `models` dependency group with sentence-transformers and CPU-only PyTorch for
  the examples, benchmarks, and live tests that use local models.
- The RetrievalLoom engine starts with the first query and inspects the host, so
  create one runtime per process rather than per request.

## [1.0.2]

### Added

- Router tool spans capture arguments and results by default. Set
  `capture_tool_content=False` on `MCPRuntime` or an explicitly supplied
  `OpenTelemetryInterceptor` to omit them.

## [1.0.1]

### Added

- The runtime traces every server operation with OpenTelemetry by default. The
  OpenTelemetry API is a core dependency, so tracing needs no extra; spans are
  recorded once the application configures an SDK.
- `MCPRuntime(tracing=...)` chooses the recorded spans with a `TracingMode`:
  `"router"` (the default) records one router span per operation and suppresses
  FastMCP's spans within it, `"fastmcp"` records FastMCP's spans only, `"all"`
  records both, and `"off"` records neither. Each call appears once in a trace.
- `MCPRuntime(tracer_provider=...)` and
  `OpenTelemetryInterceptor(tracer_provider=...)` record spans with an
  application-owned provider instead of the global one.
- `mcp_capability_router.otel.INSTRUMENTATION_NAME`, the scope of the router's
  spans.

### Changed

- Router spans carry the package version in their instrumentation scope.
- Dependencies are updated to their latest releases, including FastMCP 4.1.8 and
  Redis 8.1.
- The PyPI page shows the project logo.

## [1.0.0]

### Added

- A framework-agnostic core: `route_tools` returns awaitable `RoutedTool` objects
  with JSON schemas for any agent framework or application, and `resolve_tool` finds
  the tool that a model called.
- The LangChain and LangGraph integration in
  `mcp_capability_router.integrations.langchain`, through the `langchain` extra:
  routing middleware, LangChain tools, and embeddings for hybrid ranking.
- `QdrantRetriever`, the default retriever: in-process or server Qdrant with BM25,
  dense, and hybrid ranking with reciprocal rank or distribution-based fusion, and an
  `Embedder` ABC for any embedding model. `VectorStoreRetriever` accepts any
  LangChain vector store.
- An MCP gateway: `as_mcp_server` serves every registered server as one FastMCP
  server, in search, catalog, or code mode (through the `codemode` extra).
- FastMCP as the MCP client, with every client option, such as authentication,
  sampling, elicitation, roots, and progress handlers, and application-owned clients.
- Python 3.12 through 3.15 support, uv_build packaging, and Pyrefly type checking.
- ABC contracts for adapters, registries, retrievers, interceptors, and cache stores,
  with reusable async conformance suites in `mcp_capability_router.testing`.
- Refresh-engine 1.0 integration: policy-owned StateStores, per-server store factories,
  application-owned event publishers, async handlers and metrics, and fingerprints.
- Runtime-wide and per-server `ResiliencePolicy`, per-server concurrency limits,
  safe-tool retry gating, and unhealthy-server exclusion with an explicit override.
- Read-only result caching with TTL, bounded LRU storage, single-flight requests,
  per-server invalidation, and a replaceable `ResultCacheStore`.
- OpenTelemetry MCP client spans and refresh-engine metrics through the `otel`
  extra; shared purgatory circuit state through the `redis` extra.
- Examples for SQLite and PostgreSQL durable registries and StateStores, Redis
  sharing, OTLP export, Qdrant servers, hybrid retrieval, caching, the gateway, and
  LangChain and OpenAI SDK agents.
- Zensical documentation, current dependency groups, a core-only CI job, and two
  versioned Agent Skills with executable templates and evaluation cases.

## [0.2.0] - 2026-10-05

### Added

- FastMCP transports, LangChain agent middleware, refresh policies, ranked
  retrieval, classified failures, circuit health, metrics, and runnable examples.

## [0.1.0] - 2026-09-24

### Added

- Initial release.

[3.0.0]: https://github.com/smuniharish/mcp-capabilty-router/compare/v2.0.1...v3.0.0
[2.0.1]: https://github.com/smuniharish/mcp-capabilty-router/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/smuniharish/mcp-capabilty-router/compare/v1.0.2...v2.0.0
[1.0.2]: https://github.com/smuniharish/mcp-capabilty-router/compare/v1.0.1...v1.0.2
[1.0.1]: https://github.com/smuniharish/mcp-capabilty-router/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/smuniharish/mcp-capabilty-router/releases/tag/v1.0.0
[0.2.0]: https://github.com/smuniharish/mcp-capabilty-router/releases/tag/v0.2.0
[0.1.0]: https://pypi.org/project/mcp-capability-router/0.1.0/
