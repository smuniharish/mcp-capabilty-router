# Getting started

This guide builds a complete integration step by step: connect a server, discover
its capabilities, route requests to them, and hand the right tools to an agent.

## Install

```bash
pip install mcp-capability-router
```

The package supports Python 3.12 through 3.14 and installs FastMCP, RetrievalLoom,
refresh-engine, and the resilience libraries. It needs no agent framework. For
LangChain agents, install the `langchain` extra and the LangChain integration of your
model provider:

```bash
pip install "mcp-capability-router[langchain]" langchain-openai
```

## Create a runtime

`MCPRuntime` is the entry point. It owns the servers you register, their
connections, the capability registry, the retriever, the circuit breakers, and every
background task. Use it as an asynchronous context manager so that everything is
released when you are done:

```python
from mcp_capability_router import MCPRuntime

async with MCPRuntime() as runtime:
    ...
```

Create one runtime per tenant, agent, or trust boundary; runtimes share nothing.

## Register servers

`register` takes a `RegisterServerRequest` and registers any server that
[FastMCP](https://gofastmcp.com) can reach:

```python
from fastmcp.client.transports import NpxStdioTransport

from mcp_capability_router import RegisterServerRequest

await runtime.register(
    RegisterServerRequest(server_id="docs", target="https://docs.example.com/mcp")
)
await runtime.register(RegisterServerRequest(server_id="local", target="./servers/inventory.py"))
await runtime.register(
    RegisterServerRequest(
        server_id="files",
        target=NpxStdioTransport("@modelcontextprotocol/server-filesystem", ["/data"]),
    )
)
```

`server_id` is the server ID: 1 to 64 letters, digits, hyphens, or
underscores, starting with a letter or a digit. Registration connects to nothing.
The runtime opens a connection when an operation first needs the server, and keeps
it open until the server is unregistered or the runtime closes.

## Discover capabilities

`refresh` lists the tools, resources, and prompts of the servers that a
`RefreshServersRequest` names, every registered server by default, and stores their
metadata in the registry. Each capability gets an ID of the form
`<server_id>:<type>:<name>`, such as `docs:tool:search_docs`, where the name of a
resource is its URI. To discover a server as soon as it is registered, pass a refresh
policy instead:

```python
from mcp_capability_router import RefreshPolicy, RegisterServerRequest

await runtime.register(
    RegisterServerRequest(
        server_id="docs",
        target="https://docs.example.com/mcp",
        refresh=RefreshPolicy(on_register=True),
    )
)
```

Refresh policies can also refresh on a schedule, on change notifications, or when a
query finds nothing; see [Discovery and refresh](guides/refresh.md).

## Retrieve and use capabilities

Every operation takes one request model. `retrieve` ranks the stored metadata against
a `RetrieveRequest` without calling any server.
`execute` calls a tool, `read_resource` reads a resource, and `get_prompt` renders a
prompt; `route_tools` ranks tools and returns them ready to call. This program puts it all together with an in-process server:

<!-- test -->
```python
import asyncio

from fastmcp import FastMCP

from mcp_capability_router import (
    CapabilityRequest,
    CapabilityType,
    MCPRuntime,
    PromptRequest,
    RefreshServersRequest,
    RegisterServerRequest,
    RetrieveRequest,
    RouteToolsRequest,
)

support = FastMCP("support")
TICKETS = {"T-1": "Printer offline", "T-2": "VPN drops every hour"}


@support.tool(tags={"tickets"})
def search_tickets(text: str) -> list[str]:
    """Search support tickets by their summary."""
    return [key for key, summary in TICKETS.items() if text.lower() in summary.lower()]


@support.tool(tags={"tickets"})
def close_ticket(ticket_id: str) -> str:
    """Close a support ticket."""
    return f"closed {ticket_id}"


@support.resource("support://runbooks/vpn", description="How to fix VPN problems")
def vpn_runbook() -> str:
    return "Restart the VPN client, then renew the certificate."


@support.prompt(description="Draft a reply to a customer")
def reply(ticket_id: str) -> str:
    return f"Write a short, friendly reply about ticket {ticket_id}."


async def main() -> None:
    async with MCPRuntime() as runtime:
        await runtime.register(RegisterServerRequest(server_id="support", target=support))
        results = await runtime.refresh(RefreshServersRequest(server_ids=("support",)))
        print(f"discovered {results['support'].added_count} capabilities")

        [tool] = await runtime.route_tools(
            RouteToolsRequest(query="search tickets about the VPN", limit=1)
        )
        result = await tool({"text": "vpn"})
        print(f"{tool.name}: {result.data}")

        [runbook] = await runtime.retrieve(
            RetrieveRequest(query="vpn", type=CapabilityType.RESOURCE, limit=1)
        )
        [contents] = await runtime.read_resource(
            CapabilityRequest(capability_id=runbook.capability_id)
        )
        print(f"{runbook.name}: {contents.text}")

        prompt = await runtime.get_prompt(
            PromptRequest(capability_id="support:prompt:reply", arguments={"ticket_id": "T-2"})
        )
        print(f"prompt: {prompt.messages[0].content.text}")


asyncio.run(main())
```

Running the program prints:

```text
discovered 4 capabilities
support_search_tickets: ['T-2']
vpn_runbook: Restart the VPN client, then renew the certificate.
prompt: Write a short, friendly reply about ticket T-2.
```

Tool calls return FastMCP's `CallToolResult`: `content` holds the content blocks of
the result, `structured_content` the structured content, and `data` the parsed value.
Routed tools are named `<server_id>_<tool>` so that tools of different servers never
collide.
`read_resource` returns the MCP resource contents, and `get_prompt` returns the MCP
prompt result. A tool that reports an error raises `ToolExecutionError`.

## Make operations resilient

Every server operation runs through the resilience pipeline. Each server gets a
circuit breaker for each kind of operation by default; add a timeout and a retry
policy for production:

```python
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from mcp_capability_router import (
    MCPRuntime,
    ResiliencePolicy,
    RuntimeConfig,
    is_retryable,
)

runtime = MCPRuntime(
    RuntimeConfig(
        resilience=ResiliencePolicy(
            operation_timeout=30,
            retry=AsyncRetrying(
                stop=stop_after_attempt(3),
                wait=wait_exponential_jitter(multiplier=0.2, max=5),
                retry=retry_if_exception(is_retryable),
            ),
        ),
    )
)
```

`is_retryable` retries only failures that can succeed on another attempt, such as a
lost connection or an overloaded server, and never repeats a tool call that the tool
itself rejected. Tool retries also require `readOnlyHint` or `idempotentHint` unless
the application explicitly sets `retry_unsafe_tools=True`. See [Resilience](guides/resilience.md).

## Give an agent routed tools

Each routed tool has a `name`, a `description`, and the JSON schema of its arguments
in `input_schema`: show them to a model in any framework, and await the tool with the
arguments the model chose. See [Agent frameworks](guides/integrations.md).

With the `langchain` extra, `CapabilityRoutingMiddleware` turns a LangChain agent into
a router: before each model call, it routes the tools that match the latest user
message and adds them to the call. Tool calls run through the runtime:

```python
from langchain.agents import create_agent

from mcp_capability_router.integrations.langchain import (
    CapabilityRoutingConfig,
    CapabilityRoutingMiddleware,
)

agent = create_agent(
    "openai:gpt-5.4-mini",
    tools=[],
    middleware=[CapabilityRoutingMiddleware(CapabilityRoutingConfig(runtime=runtime, limit=5))],
    system_prompt="You are a support assistant. Use the tools to answer.",
)
result = await agent.ainvoke(
    {"messages": [{"role": "user", "content": "Which tickets mention the VPN?"}]}
)
```

For a fixed set of tools, such as in a LangGraph workflow, `to_langchain_tool` turns
a routed tool into a LangChain tool. To give the router to any MCP client instead,
serve it as an [MCP gateway](guides/gateway.md).

## Next steps

- [Concepts](concepts.md) explains how the pieces fit together.
- [Connecting MCP servers](guides/servers.md) covers transports, authentication, and
  custom adapters.
- [Production checklist](guides/production.md) lists what to verify before going
  live.
