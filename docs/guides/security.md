# Isolation and security

MCP servers reach real systems on behalf of models. This guide covers how the router
keeps tenants apart, how to handle credentials, and how to limit what agents can do.

## Isolate tenants with runtimes

A runtime owns everything it uses: servers and their connections, the registry,
retrieval caches, circuit breakers, rate limits, schedulers, and background tasks.
Runtimes share nothing, so create one per tenant, agent, or trust boundary:

![Isolation](../assets/diagrams/isolation-light.png#only-light)
![Isolation](../assets/diagrams/isolation-dark.png#only-dark)

```python
async with MCPRuntime() as tenant_a, MCPRuntime() as tenant_b:
    await tenant_a.register(RegisterServerRequest(server_id="crm", target=crm_for(tenant="a")))
    await tenant_b.register(RegisterServerRequest(server_id="crm", target=crm_for(tenant="b")))
```

A tenant can retrieve and call only the capabilities of its own runtime. Sharing is
always explicit: a durable registry or shared circuit-breaker storage passed to
several runtimes. Share them only within one trust boundary, such as between replicas
of the same service.

## Handle credentials

- Pass credentials through the registration request, such as
  `client_options={"auth": token}`, a `Client(url, auth=token)` target, or transport
  headers. Never put them in tool arguments,
  prompts, or capability metadata, which models can see.
- Give each tenant its own credentials in its own runtime.
- For short-lived tokens, register a factory that reads the current token. The runtime
  calls it again on `reconnect` and after a lost connection:

```python
from fastmcp import Client

from mcp_capability_router import FastMCPAdapter, FastMCPConfig, RegisterServerRequest


def crm_adapter() -> FastMCPAdapter:
    client = Client("https://crm.example.com/mcp", auth=vault.token("crm"))
    return FastMCPAdapter(FastMCPConfig(target=client))


await runtime.register(RegisterServerRequest(server_id="crm", adapter_factory=crm_adapter))
```

The router keeps credentials out of what it reports:

- Validation errors name the invalid fields without repeating their values.
- The `repr` of `RegisterServerRequest` and `FastMCPConfig` leaves out `target` and
  `client_options`; the `repr` of `GatewayConfig` leaves out `server_options` and
  `code_mode_options`, which hold gateway authentication; the `repr` of requests and
  of `OperationContext` leaves out tool and prompt arguments.
- Transport errors, such as an HTTP 401 or a refused connection, lose the user
  information, query strings, and fragments of the URLs in their messages, and
  values labelled as credentials, such as `Authorization: Bearer …`, `password=…`,
  or `"api_key": "…"`, become `[redacted]`. When a chained cause would still show
  such a value, the router error drops the chain. A URL ends at whitespace, so a
  password with a literal space cannot be recognized.
- Router spans record server targets and resource URIs without user information,
  query strings, or fragments, and record tool arguments and results only with
  `OpenTelemetryConfig(capture_tool_content=True)`.
- Log messages and metrics carry identifiers such as server IDs, operation names,
  outcomes, and states, never targets, tool arguments, or results.

What the router cannot redact:

- Error messages of tools, resources, and prompts, and errors that a server returns,
  reach the caller as the server wrote them.
- Libraries log on their own: HTTP clients can log request URLs, query strings
  included, and MCP servers launched over stdio write their own stderr. Keep secrets
  out of URLs, raise the level of loggers such as `httpx2` to `WARNING`, and
  configure redaction and access controls in your logging and collector.

See [Observability](observability.md) for details.

## Restrict tools

MCP tools can declare annotations, such as `readOnlyHint` and `destructiveHint`. The
router exposes them as the `read_only`, `destructive`, `idempotent`, and `open_world`
properties of `Tool`, so that policies can act on them. An interceptor enforces a
policy for every caller, agent, application, or [gateway](gateway.md) client:

<!-- test -->
```python
import asyncio
from typing import Any

from fastmcp import FastMCP

from mcp_capability_router import (
    AuthorizationError,
    ExecuteRequest,
    InterceptorRequest,
    MCPRuntime,
    Operation,
    RefreshPolicy,
    RegisterServerRequest,
    RuntimeConfig,
    Tool,
)

crm = FastMCP("crm")


@crm.tool(annotations={"readOnlyHint": True})
def find_customer(name: str) -> str:
    """Find a customer by name."""
    return f"found {name}"


@crm.tool
def delete_customer(name: str) -> str:
    """Delete a customer."""
    return f"deleted {name}"


async def read_only(request: InterceptorRequest) -> Any:
    context = request.context
    capability = context.capability
    if (
        context.operation is Operation.CALL_TOOL
        and isinstance(capability, Tool)
        and not capability.read_only
    ):
        msg = f"{capability.capability_id} may change data"
        raise AuthorizationError(msg)
    return await request.call_next()


async def main() -> None:
    async with MCPRuntime(RuntimeConfig(interceptors=[read_only])) as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="crm", target=crm, refresh=RefreshPolicy(on_register=True)
            )
        )
        result = await runtime.execute(
            ExecuteRequest(capability_id="crm:tool:find_customer", arguments={"name": "Acme"})
        )
        print(result.data)
        try:
            await runtime.execute(
                ExecuteRequest(capability_id="crm:tool:delete_customer", arguments={"name": "Acme"})
            )
        except AuthorizationError as error:
            print(f"rejected: {error}")


asyncio.run(main())
```

```text
found Acme
rejected: crm:tool:delete_customer may change data
```

`AuthorizationError` is not retried and does not count toward the circuit breaker, so
a rejected call leaves the server healthy. Annotations are hints from the server:
enforce policies on servers that you trust, and use explicit allow-lists of capability
IDs where it matters.

Other controls:

- Scope an agent to the servers it needs with `RouteToolsRequest(server_id=...)`,
  `CapabilityRoutingConfig(runtime=runtime, server_id=...)`, or a separate runtime.
- Hide tools from routing with `where`, such as `where=lambda tool: not tool.destructive`.
- Require a human approval for destructive tools with LangChain's
  `HumanInTheLoopMiddleware`; see
  [Agent frameworks](integrations.md#combine-with-langchain-middleware).
- Serve a [gateway](gateway.md) over HTTP only behind authentication; it can call
  every registered tool.
- Bound the damage of runaway agents with `max_concurrency`, `rate_limiter`, and
  `operation_timeout`.

## Keep cached results apart

`ToolResultCache` shares results only between calls in the same partition. By
default the partition is the authorization context of the caller of an
authenticated gateway, as `caller_partition` returns it: a SHA-256 fingerprint of
the access token's client ID, original client ID, subject, scopes, resource, and
every claim, such as a tenant or a role, except the per-token `exp`, `iat`, `nbf`,
and `jti`. Two callers whose tokens differ in any of these never share cached
results, even with the same client, subject, and scopes. The fingerprint never
contains the token or its claim values. Unauthenticated calls share the
`"anonymous"` partition, which no authenticated caller's partition equals.

When one runtime serves several users in another way, partition by their identity, so a
result fetched with one user's permissions never reaches another:

```python
from mcp_capability_router import ToolResultCache, ToolResultCacheConfig

cache = ToolResultCache(ToolResultCacheConfig(partition=lambda context: current_user.get()))
```

Here `current_user` is a `contextvars.ContextVar` that your application sets for each
request.

## Treat server content as untrusted

Tool descriptions, resource contents, prompt templates, and tool results come from
servers and reach models. A compromised or malicious server can use them for prompt
injection.

- Register only servers that you trust, and pin the versions of local servers.
- Automatic refreshes add new tools as soon as a server offers them. For servers
  outside your control, refresh manually after reviewing their changes, or filter
  capabilities with an allow-list.
- Local servers launched over stdio run with the permissions of your process. Scope
  them, for example the Filesystem server to one directory, and run them in a
  container when they need more.

## Report a vulnerability

Report security issues privately, as described in the
[security policy](https://github.com/smuniharish/mcp-capabilty-router/blob/master/SECURITY.md).
