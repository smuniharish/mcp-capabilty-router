"""Framework-agnostic, asyncio-first capability routing for MCP tools, resources, and prompts.

Every public name of the core is importable from this package. The OpenTelemetry
interceptor lives in `mcp_capability_router.otel`, framework integrations in
`mcp_capability_router.integrations` (for example the `langchain` extra), and the
conformance tests in `mcp_capability_router.testing`.
"""

import logging

from ._internal.version import VERSION
from .adapters import FastMCPAdapter, FastMCPConfig, FastMCPTarget
from .config import RuntimeConfig, StateStoreFactory
from .contracts import (
    AdapterFactory,
    CallNext,
    CapabilityRegistry,
    CapabilityRetriever,
    Interceptor,
    InterceptorFunction,
    InterceptorLike,
    MCPAdapter,
    Operation,
    OperationContext,
)
from .errors import (
    AuthenticationError,
    AuthorizationError,
    CapabilityNotFoundError,
    CapabilityTypeError,
    CircuitOpenError,
    ConfigurationError,
    DiscoveryError,
    InvalidRequestError,
    MCPCapabilityRouterError,
    PromptRetrievalError,
    ProtocolError,
    RateLimitError,
    RefreshError,
    ResourceReadError,
    RuntimeClosedError,
    ServerConnectionError,
    ServerError,
    ServerNotFoundError,
    ServerUnavailableError,
    ToolExecutionError,
)
from .gateway import (
    GatewayConfig,
    GatewayMode,
    RouterProvider,
    RouterSearchConfig,
    RouterSearchTransform,
)
from .inputs import (
    CapabilityFilter,
    CapabilityRequest,
    ExecuteRequest,
    PromptRequest,
    RefreshServersRequest,
    RegisterServerRequest,
    ResolveToolRequest,
    ResourceTemplateRequest,
    RetrieveRequest,
    RouteToolsRequest,
    ServerRequest,
    ToolFilter,
    ToolRequest,
)
from .interceptors import (
    InMemoryResultCacheStore,
    ResultCacheStore,
    ToolResultCache,
    ToolResultCacheConfig,
    caller_partition,
)
from .models import (
    Capability,
    CapabilityType,
    HealthState,
    Prompt,
    PromptArgument,
    Resource,
    ResourceTemplate,
    Tool,
    capability_server_id,
    make_capability_id,
)
from .otel import OpenTelemetryConfig, TracingMode
from .refresh import RefreshEventSource, RefreshPolicy
from .registry import InMemoryRegistry
from .resilience import (
    TRANSIENT_FAILURES,
    FailureCategory,
    ResiliencePolicy,
    categorize_failure,
    is_retryable,
)
from .retrieval import Embedder, LoomRetriever, LoomRetrieverConfig, document_text
from .runtime import MCPRuntime
from .tools import RoutedTool

__version__ = VERSION

logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = [
    "TRANSIENT_FAILURES",
    "AdapterFactory",
    "AuthenticationError",
    "AuthorizationError",
    "CallNext",
    "Capability",
    "CapabilityFilter",
    "CapabilityNotFoundError",
    "CapabilityRegistry",
    "CapabilityRequest",
    "CapabilityRetriever",
    "CapabilityType",
    "CapabilityTypeError",
    "CircuitOpenError",
    "ConfigurationError",
    "DiscoveryError",
    "Embedder",
    "ExecuteRequest",
    "FailureCategory",
    "FastMCPAdapter",
    "FastMCPConfig",
    "FastMCPTarget",
    "GatewayConfig",
    "GatewayMode",
    "HealthState",
    "InMemoryRegistry",
    "InMemoryResultCacheStore",
    "Interceptor",
    "InterceptorFunction",
    "InterceptorLike",
    "InvalidRequestError",
    "LoomRetriever",
    "LoomRetrieverConfig",
    "MCPAdapter",
    "MCPCapabilityRouterError",
    "MCPRuntime",
    "OpenTelemetryConfig",
    "Operation",
    "OperationContext",
    "Prompt",
    "PromptArgument",
    "PromptRequest",
    "PromptRetrievalError",
    "ProtocolError",
    "RateLimitError",
    "RefreshError",
    "RefreshEventSource",
    "RefreshPolicy",
    "RefreshServersRequest",
    "RegisterServerRequest",
    "ResiliencePolicy",
    "ResolveToolRequest",
    "Resource",
    "ResourceReadError",
    "ResourceTemplate",
    "ResourceTemplateRequest",
    "ResultCacheStore",
    "RetrieveRequest",
    "RouteToolsRequest",
    "RoutedTool",
    "RouterProvider",
    "RouterSearchConfig",
    "RouterSearchTransform",
    "RuntimeClosedError",
    "RuntimeConfig",
    "ServerConnectionError",
    "ServerError",
    "ServerNotFoundError",
    "ServerRequest",
    "ServerUnavailableError",
    "StateStoreFactory",
    "Tool",
    "ToolExecutionError",
    "ToolFilter",
    "ToolRequest",
    "ToolResultCache",
    "ToolResultCacheConfig",
    "TracingMode",
    "__version__",
    "caller_partition",
    "capability_server_id",
    "categorize_failure",
    "document_text",
    "is_retryable",
    "make_capability_id",
]
