# Connecting MCP servers

The runtime reaches MCP servers through adapters. `FastMCPAdapter` connects to every
server that [FastMCP](https://gofastmcp.com) can reach. `register` takes a
`RegisterServerRequest` with exactly one of a `target`, which the runtime reaches
through a `FastMCPAdapter`, and an `adapter_factory`, which creates any adapter.

## Choose a target

`target` accepts anything that a `fastmcp.Client` accepts:

| Target | Connects to |
| --- | --- |
| `"https://example.com/mcp"` | A remote server over Streamable HTTP. URLs ending in `/sse` use SSE. |
| `"./server.py"` or `"./server.js"` | A local Python or Node.js script, launched over stdio. |
| A FastMCP transport | Any transport, such as `NpxStdioTransport`, `UvxStdioTransport`, or `StreamableHttpTransport` with custom headers. |
| An MCP configuration dictionary | The server described by a standard `mcpServers` configuration. |
| A `FastMCP` server | A server in the same process, without network or subprocess. |
| A `fastmcp.Client` | A client that you configured yourself, with its own authentication and handlers. |

```python
from fastmcp.client.transports import NpxStdioTransport, UvxStdioTransport

from mcp_capability_router import RegisterServerRequest

await runtime.register(
    RegisterServerRequest(server_id="docs", target="https://docs.example.com/mcp")
)
await runtime.register(
    RegisterServerRequest(
        server_id="files",
        target=NpxStdioTransport("@modelcontextprotocol/server-filesystem", ["/data"]),
    )
)
await runtime.register(
    RegisterServerRequest(server_id="fetch", target=UvxStdioTransport("mcp-server-fetch"))
)
await runtime.register(
    RegisterServerRequest(
        server_id="tickets",
        target={
            "mcpServers": {
                "tickets": {
                    "url": "https://tickets.example.com/mcp",
                    "headers": {"Authorization": f"Bearer {token}"},
                }
            }
        },
    )
)
```

Register each server under its own ID. Routing, circuit breakers, health, and
metrics are tracked per server ID, and every capability ID starts with the ID of its
server.

## Authenticate

Pass credentials through the connection, never through tool arguments. For a bearer
token or OAuth, set `client_options`, the keyword arguments of the `fastmcp.Client`
that each connection to the target creates, or configure the transport or the client
yourself:

```python
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from mcp_capability_router import RegisterServerRequest

await runtime.register(
    RegisterServerRequest(
        server_id="crm",
        target="https://crm.example.com/mcp",
        client_options={"auth": crm_token, "timeout": 30},
    )
)
await runtime.register(
    RegisterServerRequest(
        server_id="billing",
        target=StreamableHttpTransport(
            "https://billing.example.com/mcp", headers={"X-Tenant": tenant_id}
        ),
    )
)
await runtime.register(
    RegisterServerRequest(
        server_id="calendar", target=Client("https://cal.example.com/mcp", auth="oauth")
    )
)
```

`client_options` also accepts `roots` and the sampling, elicitation, logging,
progress, and message handlers of `fastmcp.Client`. They apply to a target that is not
a prebuilt `fastmcp.Client`; a prebuilt client keeps its own configuration.

To add credentials to every operation, such as a short-lived token from a secret
store, use a custom adapter factory or an [interceptor](extending.md#interceptors).

## Connection lifecycle

Registration stores how to create the adapter and connects to nothing. The runtime creates
the adapter and opens its connection when the first operation needs the server, and
keeps it open for every later operation.

| Call | Effect |
| --- | --- |
| `connect(ServerRequest(server_id=...))` | Opens the connection now, for example to fail fast at startup. |
| `reconnect(ServerRequest(server_id=...))` | Closes the connection and opens a new one with a new adapter. |
| `health(ServerRequest(server_id=...))` | Returns the `HealthState` of the server, derived from its circuit breakers. |
| `unregister(ServerRequest(server_id=...))` | Stops automatic refreshes, closes the connection, and removes the capabilities of the server. |
| `close()` | Closes every server, background task, and the registry. |

When an operation fails because the connection was lost, the runtime discards the
adapter, and the next operation connects again. A connection opened on first use is
part of the operation that needed it, so it shares that operation's timeout, retries,
and circuit breaker. Explicit `connect` and `reconnect` calls run through the
resilience pipeline as `connect` operations.

## Results

`FastMCPAdapter` returns:

- from `execute`: FastMCP's `CallToolResult`. Its `content` holds the content
  blocks of the result, `structured_content` the structured content, and `data` the
  value parsed with the tool's output schema. A tool that reports an error raises
  `ToolExecutionError`.
- from `read_resource` and `read_resource_template`: the MCP resource contents, a
  list of `TextResourceContents` and `BlobResourceContents`.
- from `get_prompt`: the MCP `GetPromptResult`, whose `messages` are ready to send
  to a model.

## Write a custom adapter

Subclass the `MCPAdapter` ABC to reach a service that FastMCP cannot. Register it
with an `adapter_factory`, which the runtime calls on first use and after every
reconnect; it may be an async function:

```python
from collections.abc import Mapping
from typing import Any

from mcp import types

from mcp_capability_router import (
    AdapterPromptRequest,
    AdapterToolRequest,
    MCPAdapter,
    RegisterServerRequest,
)


class CatalogAdapter(MCPAdapter):
    """Exposes an internal service as MCP capabilities."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def list_tools(self) -> list[types.Tool]:
        return [
            types.Tool(
                name="lookup_product",
                description="Look up a product by SKU.",
                input_schema={
                    "type": "object",
                    "properties": {"sku": {"type": "string"}},
                    "required": ["sku"],
                },
            )
        ]

    async def list_resources(self) -> list[types.Resource]:
        return []

    async def list_prompts(self) -> list[types.Prompt]:
        return []

    async def call_tool(self, request: AdapterToolRequest) -> Any:
        return {"sku": request.arguments["sku"], "in_stock": True}

    async def read_resource(self, uri: str) -> Any:
        raise NotImplementedError

    async def get_prompt(self, request: AdapterPromptRequest) -> Any:
        raise NotImplementedError


assert isinstance(CatalogAdapter("https://catalog.internal"), MCPAdapter)
await runtime.register(
    RegisterServerRequest(
        server_id="catalog", adapter_factory=lambda: CatalogAdapter("https://catalog.internal")
    )
)
```

Raise the router's [exceptions](../api/errors.md), such as `ServerConnectionError`
or `ToolExecutionError`, so that the resilience pipeline classifies failures
correctly.

`MCPAdapter.list_resource_templates` returns no templates unless you override it;
the runtime reads a template's resources with `read_resource` once it has
expanded the template into a URI.

`MCPAdapter.changes` yields nothing unless you override it. Override it as an async
generator that yields the `CapabilityType` of each list that the service announces as
changed, and raises `ServerConnectionError` when the stream of announcements is lost,
so that servers registered with `RefreshPolicy(on_server_change=True)` refresh in
response; see [Discovery and refresh](refresh.md#refresh-when-the-server-announces-changes).

To change one behavior of FastMCP servers, subclass `FastMCPAdapter` and register it
with an adapter factory. Its constructor takes a `FastMCPConfig` with the `target` and
the `client_options`:

```python
from typing import Any

from mcp_capability_router import (
    AdapterToolRequest,
    FastMCPAdapter,
    FastMCPConfig,
    RegisterServerRequest,
)


class AuditedAdapter(FastMCPAdapter):
    async def call_tool(self, request: AdapterToolRequest) -> Any:
        print(f"calling {request.name}")
        return await super().call_tool(request)


config = FastMCPConfig(target="https://docs.example.com/mcp", client_options={"timeout": 30})
await runtime.register(
    RegisterServerRequest(server_id="docs", adapter_factory=lambda: AuditedAdapter(config))
)
```
