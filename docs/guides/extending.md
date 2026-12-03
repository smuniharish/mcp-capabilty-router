# Extending the router

Subclass the relevant abstract base class and implement its async methods.
Registries, retrievers, and interceptors are checked when their configuration is
created, and invalid objects raise `pydantic.ValidationError`; adapters are checked
when their factories run, and an invalid adapter raises `ConfigurationError`.
Interceptors may be an `Interceptor` subclass or a plain async function.

| Extension | Contract | Supplied with |
| --- | --- | --- |
| Capability metadata | `CapabilityRegistry` | `RuntimeConfig(registry=...)` |
| Candidate rankings | `CapabilityRetriever` | `RuntimeConfig(retriever=...)` |
| Server transport | `MCPAdapter` | `RegisterServerRequest(server_id=..., adapter_factory=...)` |
| Operation middleware | `Interceptor` or async function | `RuntimeConfig(interceptors=[...])` |
| Cached tool results | `ResultCacheStore` | `ToolResultCache(ToolResultCacheConfig(store=...))` |
| Refresh state | refresh-engine `StateStore` | `RefreshPolicy.state_store` or `RuntimeConfig.state_store_factory` |

## Registries

A `CapabilityRegistry` implements `upsert_many`, `remove`, `remove_server`, `get`,
and `list`. The default `get_many` calls `get` for each ID; override it with a
batched query for database-backed stores. The default `close` is a no-op.

Store every field of `Tool`, `Resource`, and `Prompt`, including schemas, hints,
dependencies, and metadata. Support concurrent reads and writes. Make `list`
fast: it runs before retrieval. Close connections owned by your registry without
deleting durable records. Shared pools remain application-owned.

The [SQLite](../examples.md#a-durable-registry-on-sqlite) and
[PostgreSQL](../examples.md#a-registry-shared-through-postgresql) examples provide
complete implementations, including refresh StateStores. Only one process should
refresh a given server in a shared registry.

## Retrievers

Subclass `CapabilityRetriever` and implement
`async retrieve(request: CandidateRetrievalRequest)`. Return no more than `request.limit` records,
best first, and only records from the supplied candidates. Candidates are already
filtered by server, type, predicate, and health.

For hybrid ranking, use the built-in implementation: `LoomRetriever` fuses BM25 and
dense rankings with RetrievalLoom. To rank with another embedding model or service,
subclass `Embedder` instead of `CapabilityRetriever`:

```python
from mcp_capability_router import (
    Embedder,
    LoomRetriever,
    LoomRetrieverConfig,
    MCPRuntime,
    RuntimeConfig,
)


class ServiceEmbedder(Embedder):
    async def embed_documents(self, texts):
        return await embedding_service.embed(list(texts))

    async def embed_query(self, text):
        [vector] = await embedding_service.embed([text])
        return vector


retriever = LoomRetriever(LoomRetrieverConfig(embedder=ServiceEmbedder()))
runtime = MCPRuntime(RuntimeConfig(retriever=retriever))
```

See [Retrieval](retrieval.md) for durable and shared indexes, LangChain vector stores, and
rerankers.

## Adapters

Subclass `MCPAdapter`; see [Write a custom adapter](servers.md#write-a-custom-adapter).
Pass the factory as `RegisterServerRequest.adapter_factory`. Factories take no
arguments and may return an adapter directly or awaitably.
`FastMCPAdapter` can be subclassed when only one transport behavior needs changing.
Raise the router's classified exceptions so retry and circuit policies work.

## Interceptors

An interceptor receives an `InterceptorRequest` containing the context and `call_next`, returning the result
or raising an exception. It runs once around the whole operation, outside retries
and circuit breaking but inside concurrency limits.

```python
import logging
import time
from typing import Any

from mcp_capability_router import (
    Interceptor,
    InterceptorRequest,
    MCPRuntime,
    RuntimeConfig,
)

audit_log = logging.getLogger("audit")


class Audit(Interceptor):
    async def __call__(self, request: InterceptorRequest, /) -> Any:
        context = request.context
        started = time.perf_counter()
        try:
            return await request.call_next()
        finally:
            audit_log.info(
                "%s on %s took %.3fs",
                context.operation,
                context.server_id,
                time.perf_counter() - started,
            )


runtime = MCPRuntime(RuntimeConfig(interceptors=[Audit()]))
```

Use `AuthorizationError` to reject a call. The runtime adds the
built-in `OpenTelemetryInterceptor` for tracing, configured by `RuntimeConfig.telemetry`;
use `ToolResultCache` for read-only caching;
see [Observability](observability.md) and [Customization](customization.md).

## Conformance tests

The async suites in `mcp_capability_router.testing` exercise registries,
retrievers, adapters, and result-cache stores. Run them on each custom
implementation before connecting it to a runtime; see [Testing](testing.md).
