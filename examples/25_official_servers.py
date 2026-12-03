"""Route across the official Git, Fetch, and Everything MCP servers.

Launches three reference servers over stdio: Git and Fetch with uvx, and
Everything with npx. The router discovers the tools, resources, resource
templates, and prompts of all three into one registry, then:

- retrieves and calls the Git tool that shows the commit history of this
  repository;
- retrieves and calls the Fetch tool on a web page;
- reads a resource of an Everything resource template, expanded by the router;
- asks Everything to announce a changed tool list, which refreshes it through
  `RefreshPolicy(on_server_change=True)`.

Requires uv with uvx, Node.js with npx, and network access:

    MCP_ROUTER_EXAMPLE_OFFICIAL_SERVERS=1

Behind a TLS-intercepting proxy, set `SSL_CERT_FILE` to a bundle that includes
the proxy's root certificate; the servers receive it with the `UV_`, `SSL_`, and
proxy variables.
"""

import asyncio
import os
from pathlib import Path

from fastmcp.client.transports import NpxStdioTransport, UvxStdioTransport
from refresh_engine import EventKind, RefreshEvent

from mcp_capability_router import (
    CapabilityType,
    ExecuteRequest,
    MCPRuntime,
    RefreshPolicy,
    RegisterServerRequest,
    RegistryListRequest,
    ResiliencePolicy,
    ResourceTemplateRequest,
    RetrieveRequest,
    RuntimeConfig,
)

REPOSITORY = Path(__file__).resolve().parent.parent
# Stdio servers start with a minimal environment; pass on what uv needs to reach
# package indexes through the system's certificates and proxies.
UV_ENVIRONMENT = {
    name: value
    for name, value in os.environ.items()
    if name.startswith(("UV_", "SSL_", "HTTP_", "HTTPS_", "NO_PROXY"))
}


async def main() -> None:
    refreshed = asyncio.Event()

    async def on_refresh(event: RefreshEvent) -> None:
        if event.kind is EventKind.REFRESH_COMPLETED:
            refreshed.set()

    servers = {
        "git": UvxStdioTransport(
            "mcp-server-git", tool_args=["--repository", str(REPOSITORY)], env_vars=UV_ENVIRONMENT
        ),
        "fetch": UvxStdioTransport("mcp-server-fetch", env_vars=UV_ENVIRONMENT),
        "everything": NpxStdioTransport("@modelcontextprotocol/server-everything", ["stdio"]),
    }
    config = RuntimeConfig(resilience=ResiliencePolicy(operation_timeout=180))
    async with MCPRuntime(config) as runtime:
        for server_id, transport in servers.items():
            await runtime.register(
                RegisterServerRequest(
                    server_id=server_id,
                    target=transport,
                    refresh=RefreshPolicy(
                        on_register=True,
                        on_server_change=server_id == "everything",
                        event_handlers=(on_refresh,) if server_id == "everything" else (),
                    ),
                )
            )
        for server_id in servers:
            counts = {
                kind: len(
                    await runtime.registry.list(RegistryListRequest(server_id=server_id, type=kind))
                )
                for kind in CapabilityType
            }
            print(server_id, ", ".join(f"{count} {kind}" for kind, count in counts.items()))

        [history] = await runtime.retrieve(
            RetrieveRequest(
                query="show the commit log history",
                server_id="git",
                type=CapabilityType.TOOL,
                limit=1,
            )
        )
        print(f"\nselected: {history.capability_id}")
        log = await runtime.execute(
            ExecuteRequest(
                capability_id=history.capability_id,
                arguments={"repo_path": str(REPOSITORY), "max_count": 1},
            )
        )
        print(next(line for line in log.content[0].text.splitlines() if line.startswith("Commit:")))

        [fetch] = await runtime.retrieve(
            RetrieveRequest(query="fetch a web page from a URL", type=CapabilityType.TOOL, limit=1)
        )
        print(f"\nselected: {fetch.capability_id}")
        page = await runtime.execute(
            ExecuteRequest(
                capability_id=fetch.capability_id,
                arguments={"url": "https://modelcontextprotocol.io", "max_length": 200},
            )
        )
        print(page.content[0].text.splitlines()[0])

        [template] = await runtime.retrieve(
            RetrieveRequest(
                query="dynamic text resource",
                server_id="everything",
                type=CapabilityType.RESOURCE_TEMPLATE,
                limit=1,
            )
        )
        print(f"\nselected: {template.capability_id}")
        [contents] = await runtime.read_resource_template(
            ResourceTemplateRequest(
                capability_id=template.capability_id, arguments={"resourceId": "7"}
            )
        )
        print(contents.text)

        refreshed.clear()
        await runtime.execute(
            ExecuteRequest(
                capability_id="everything:tool:trigger-list-changed", arguments={"list": "tools"}
            )
        )
        async with asyncio.timeout(60):
            await refreshed.wait()
        print("\neverything announced a changed tool list, and was refreshed")


if __name__ == "__main__":
    asyncio.run(main())
