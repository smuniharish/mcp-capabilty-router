# Servers

## Register a server

`register(RegisterServerRequest(server_id=..., target=..., refresh=..., resilience=...))`
connects through FastMCP to anything a `fastmcp.Client` accepts. `client_options`
(such as `auth`, `timeout`, `roots`, `sampling_handler`) go to every client the
runtime creates for the target:

| Target | Connects to |
| --- | --- |
| `"https://host/mcp"` | Streamable HTTP; URLs ending in `/sse` use SSE. |
| `"./server.py"`, `"./server.js"` | A local script over stdio. |
| `NpxStdioTransport(package, args)`, `UvxStdioTransport(tool)`, `StreamableHttpTransport(url, headers=...)` | A FastMCP transport from `fastmcp.client.transports`. |
| `{"mcpServers": {...}}` | A standard MCP configuration. |
| `FastMCP(...)` | An in-process server; ideal for tests. |
| `fastmcp.Client(...)` | A client with its own `auth`, `timeout`, or `message_handler`. |

```python
from fastmcp.client.transports import NpxStdioTransport

from mcp_capability_router import (
    MCPRuntime,
    RefreshPolicy,
    RegisterServerRequest,
    ResiliencePolicy,
    RuntimeConfig,
)

config = RuntimeConfig(resilience=ResiliencePolicy(operation_timeout=30))
async with MCPRuntime(config) as runtime:
    policy = RefreshPolicy(on_register=True)
    await runtime.register(
        RegisterServerRequest(
            server_id="docs",
            target="https://docs.example.com/mcp",
            client_options={"auth": token},
            refresh=policy,
        )
    )
    await runtime.register(
        RegisterServerRequest(
            server_id="files",
            target=NpxStdioTransport("@modelcontextprotocol/server-filesystem", ["/data"]),
            refresh=policy,
        )
    )
```

Give exactly one of `target` and `adapter_factory`; `client_options` need a target
that is not a prebuilt `fastmcp.Client`. Either mistake raises
`pydantic.ValidationError`.

## Server IDs

- 1 to 64 letters, digits, hyphens, or underscores, starting with a letter or digit;
  `pydantic.ValidationError` otherwise.
- Unique per runtime; registering an ID twice raises `ConfigurationError`.
- Prefer hyphens to underscores: routed tool names are `<server_id>_<tool>`, and IDs
  such as `crm` and `crm_eu` make some names ambiguous.
- Register each server under its own ID, even when one MCP configuration lists
  several; routing, circuits, health, and metrics are per ID.

## Connections

- Registration stores a factory and connects to nothing. The first operation creates
  the adapter and opens its session, which then stays open.
- `connect(ServerRequest(server_id=...))` opens it now, for example to fail fast at
  startup.
- A lost connection discards the adapter; the next operation reconnects.
  `reconnect(ServerRequest(server_id=...))` forces a new adapter.
- `unregister(ServerRequest(server_id=...))` stops automatic refreshes, closes the
  connection, and removes the server's capabilities.

## Results of FastMCPAdapter

| Call | Returns |
| --- | --- |
| `execute` | FastMCP `CallToolResult`: `content` blocks, `structured_content`, and the parsed `data`. FastMCP wraps non-object results as `{"result": ...}` in `structured_content`; `data` holds the value. |
| `read_resource` | A list of `mcp.types.TextResourceContents` and `BlobResourceContents`. |
| `get_prompt` | `mcp.types.GetPromptResult`; prompt arguments must be strings. |

A tool that reports an error raises `ToolExecutionError`. HTTP 401 raises
`AuthenticationError`, 403 `AuthorizationError`, 429 `RateLimitError`, and 5xx
`ServerUnavailableError`.

## Custom adapters

Subclass the `MCPAdapter` ABC (`connect`, `close`, `list_tools`,
`list_resources`, `list_prompts`, `call_tool`, `read_resource`, `get_prompt`) with
MCP SDK types for listings, and register a factory. Optionally override
`list_resource_templates`, and `changes`, an async generator of the `CapabilityType`
of each list the service announces as changed, used by `on_server_change`:

```python
await runtime.register(
    RegisterServerRequest(server_id="catalog", adapter_factory=lambda: CatalogAdapter(base_url))
)
```

The factory runs on first use and after every reconnect, so it can read fresh
credentials. Raise the router's exceptions so that failures are classified. To change
one behavior of FastMCP servers, subclass `FastMCPAdapter`, built from
`FastMCPConfig(target=..., client_options=...)`.
