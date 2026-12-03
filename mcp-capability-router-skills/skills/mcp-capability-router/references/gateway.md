# Gateway

`runtime.as_mcp_server(GatewayConfig(name=..., mode="search", max_results=5, ...))`
returns a FastMCP server that serves every registered server through the
runtime, so resilience, interceptors, caching, and metrics apply to every client.
Without a configuration it uses `GatewayConfig()`.

| Mode | Client sees |
| --- | --- |
| `"search"` (default) | `search_tools(query)`, ranked by the runtime's retriever, and `call_tool(name, arguments)` |
| `"catalog"` | Every tool of every server, named `<server_id>_<tool>` |
| `"code"` (experimental, `codemode` extra) | `search`, `get_schema`, and `execute`, which runs Python calling `await call_tool(name, arguments)` in FastMCP's sandbox provider |

Resources and prompts are listed in every mode.

```python
from fastmcp import Client

from mcp_capability_router import GatewayConfig

gateway = runtime.as_mcp_server(GatewayConfig(name="support-gateway", max_results=3))
async with Client(gateway) as client:  # in process
    found = await client.call_tool("search_tools", {"query": "refund an invoice"})
    result = await client.call_tool(
        "call_tool", {"name": "billing_issue_refund", "arguments": {"invoice_id": "inv-1"}}
    )

await gateway.run_async(transport="http", host="127.0.0.1", port=8000)  # served
```

- `server_options` go to `FastMCP`: `instructions`, `transforms` (such as
  `Namespace`), `providers`, auth, and so on. `search_options` go to the search
  transform and `code_mode_options` to code mode.
- Serve over HTTP only behind authentication; the gateway can call every
  registered tool. Prefer one gateway per trust boundary. `ToolResultCache`
  partitions by a fingerprint of the caller's whole authorization context
  (client, subject, scopes, resource, and claims such as tenant or role), so
  callers with different authorizations never share cached results;
  unauthenticated calls share the `"anonymous"` partition.
- `repr(GatewayConfig)` leaves out `server_options` and `code_mode_options`.
- Code mode raises `ConfigurationError` without the `codemode` extra. Its default
  sandbox (Monty) is an in-process interpreter, not an OS or container boundary:
  pass a `sandbox_provider` for stronger isolation, and keep write policies in
  interceptors.
- Building blocks: `RouterProvider(runtime)` (the runtime's capabilities as FastMCP
  components) and `RouterSearchTransform(RouterSearchConfig(runtime=runtime))`
  (search mode).