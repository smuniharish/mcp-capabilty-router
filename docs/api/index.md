# API reference

Every core name is importable from the `mcp_capability_router` package. Framework
integrations are importable from `mcp_capability_router.integrations.<framework>`,
tracing from `mcp_capability_router.otel`, and conformance suites from
`mcp_capability_router.testing`. Modules whose names start with an underscore are
internal and may change without notice.

```python
from mcp_capability_router import LoomRetriever, MCPRuntime, RefreshPolicy
from mcp_capability_router.integrations.langchain import CapabilityRoutingMiddleware
```

| Page | Contents |
| --- | --- |
| [Runtime](runtime.md) | `MCPRuntime`, `RuntimeConfig`, `RoutedTool`, and the request models such as `RegisterServerRequest` and `RetrieveRequest` |
| [Capabilities](models.md) | `Capability`, `Tool`, `Resource`, `ResourceTemplate`, `Prompt`, `PromptArgument`, `CapabilityType`, `HealthState`, `make_capability_id`, and `capability_server_id` |
| [Refresh policies](refresh.md) | `RefreshPolicy` and `RefreshEventSource` |
| [Retrieval](retrieval.md) | `LoomRetriever`, `LoomRetrieverConfig`, `Embedder`, and `document_text` |
| [Registries](registry.md) | `InMemoryRegistry` |
| [FastMCP adapter](adapters.md) | `FastMCPAdapter`, `FastMCPConfig`, and `FastMCPTarget` |
| [Gateway](gateway.md) | `GatewayMode`, `GatewayConfig`, `RouterProvider`, `RouterSearchTransform`, and `RouterSearchConfig` |
| [Integrations](integrations.md) | `CapabilityRoutingMiddleware`, `CapabilityRoutingConfig`, `to_langchain_tool`, `mcp_client_tools`, `LangChainEmbedder`, `VectorStoreRetriever`, and `VectorStoreRetrieverConfig` |
| [Extension contracts](contracts.md) | `MCPAdapter`, `CapabilityRegistry`, `CapabilityRetriever`, `Interceptor`, `Operation`, and `OperationContext` |
| [Resilience](resilience.md) | `ResiliencePolicy`, `FailureCategory`, `categorize_failure`, `is_retryable`, and `TRANSIENT_FAILURES` |
| [Caching, tracing, and testing](extensions.md) | `ToolResultCache`, `ToolResultCacheConfig`, `caller_partition`, `ResultCacheStore`, `TracingMode`, `OpenTelemetryConfig`, `OpenTelemetryInterceptor`, `INSTRUMENTATION_NAME`, and the conformance suites |
| [Exceptions](errors.md) | The exception hierarchy |

The package follows [semantic versioning](https://semver.org). The names listed in
this reference form the public API.