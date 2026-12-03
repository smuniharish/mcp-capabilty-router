"""A support desk built on the router, end to end.

Three in-process servers, one runtime, and the parts a production deployment
combines:

- retrieval picks the tools, resources, and templates that a request needs;
- a resilience policy retries a transient failure of a read-only tool;
- an approval interceptor refuses destructive tools unless the caller approved;
- a result cache, partitioned by tenant, never serves one tenant's result to
  another;
- OpenTelemetry traces every operation, here into memory;
- the same runtime is served as one MCP gateway to any MCP client.

Requires the `otel` extra: `pip install "mcp-capability-router[otel]"`.
"""

import asyncio
import contextvars
from collections import Counter
from typing import Any

from common import billing_server, crm_server, docs_server
from fastmcp import Client
from mcp.types import TextResourceContents
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_none

from mcp_capability_router import (
    AdapterToolRequest,
    CapabilityRequest,
    CapabilityType,
    ExecuteRequest,
    FastMCPAdapter,
    FastMCPConfig,
    GatewayConfig,
    InMemoryResultCacheStore,
    InMemoryResultCacheStoreConfig,
    Interceptor,
    InterceptorRequest,
    MCPRuntime,
    OpenTelemetryConfig,
    RefreshPolicy,
    RegisterServerRequest,
    ResiliencePolicy,
    RetrieveRequest,
    RuntimeConfig,
    ServerUnavailableError,
    Tool,
    ToolResultCache,
    ToolResultCacheConfig,
    is_retryable,
)

tenant: contextvars.ContextVar[str] = contextvars.ContextVar("tenant", default="")
approved: contextvars.ContextVar[bool] = contextvars.ContextVar("approved", default=False)


class OverloadedOnce(FastMCPAdapter):
    """Fails the first tool call as if the server were overloaded."""

    def __init__(self) -> None:
        super().__init__(FastMCPConfig(target=crm_server()))
        self.failures = 1

    async def call_tool(self, request: AdapterToolRequest) -> Any:
        if self.failures:
            self.failures -= 1
            msg = "server overloaded"
            raise ServerUnavailableError(msg)
        return await super().call_tool(request)


class ApprovalRequiredError(Exception):
    """A destructive tool was called without approval."""


class Approval(Interceptor):
    """Refuses destructive tools unless the caller approved the call."""

    async def __call__(self, request: InterceptorRequest, /) -> Any:
        tool = request.context.capability
        if isinstance(tool, Tool) and tool.destructive and not approved.get():
            msg = f"{tool.capability_id} needs approval"
            raise ApprovalRequiredError(msg)
        return await request.call_next()


async def main() -> None:
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))

    store = InMemoryResultCacheStore(InMemoryResultCacheStoreConfig(max_entries=1_000))
    cache = ToolResultCache(
        ToolResultCacheConfig(ttl=60, store=store, partition=lambda _: tenant.get())
    )
    config = RuntimeConfig(
        resilience=ResiliencePolicy(
            retry=AsyncRetrying(
                stop=stop_after_attempt(3), wait=wait_none(), retry=retry_if_exception(is_retryable)
            ),
            operation_timeout=10,
        ),
        interceptors=[Approval(), cache],
        telemetry=OpenTelemetryConfig(tracer_provider=tracer_provider),
    )
    crm = OverloadedOnce()
    async with MCPRuntime(config) as runtime:
        policy = RefreshPolicy(on_register=True, on_server_change=True)
        await runtime.register(
            RegisterServerRequest(server_id="crm", adapter_factory=lambda: crm, refresh=policy)
        )
        for server_id, server in (("billing", billing_server()), ("docs", docs_server())):
            await runtime.register(
                RegisterServerRequest(server_id=server_id, target=server, refresh=policy)
            )
        print(f"registered: {sorted(runtime.servers)}")

        request = "find the customer Globex and refund their invoice"
        print(f"\nrequest: {request!r}")
        for kind in (CapabilityType.TOOL, CapabilityType.RESOURCE):
            matches = await runtime.retrieve(RetrieveRequest(query=request, type=kind, limit=2))
            print(f"  {kind} matches: {[match.capability_id for match in matches]}")

        search = ExecuteRequest(
            capability_id="crm:tool:search_customers", arguments={"query": "globex"}
        )
        tenant.set("acme-support")
        found = await runtime.execute(search)
        print(f"\nretried past an overloaded server: found {found.data[0]['name']}")
        await runtime.execute(search)
        print(f"same tenant, cached: {len(store)} cached result")
        tenant.set("globex-support")
        await runtime.execute(search)
        print(f"another tenant, its own result: {len(store)} cached results")

        refund = ExecuteRequest(
            capability_id="billing:tool:issue_refund",
            arguments={"invoice_id": "inv-1", "amount": 50},
        )
        try:
            await runtime.execute(refund)
        except ApprovalRequiredError as error:
            print(f"\nwithout approval: {error}")
        approved.set(True)
        refunded = await runtime.execute(refund)
        print(f"with approval: {refunded.structured_content}")
        approved.set(False)

        [guide] = await runtime.retrieve(
            RetrieveRequest(query="how refunds work", type=CapabilityType.RESOURCE, limit=1)
        )
        contents = await runtime.read_resource(CapabilityRequest(capability_id=guide.capability_id))
        text = " ".join(part.text for part in contents if isinstance(part, TextResourceContents))
        print(f"\n{guide.capability_id}: {text!r}")

        async with Client(runtime.as_mcp_server(GatewayConfig(max_results=1))) as client:
            found = await client.call_tool("search_tools", {"query": "list invoices"})
            [tool] = found.data
            invoices = await client.call_tool(
                "call_tool", {"name": tool["name"], "arguments": {"customer_id": "c-200"}}
            )
            print(f"\ngateway: {tool['name']} -> {invoices.structured_content}")

    await store.close()
    names = Counter(span.name for span in spans.get_finished_spans())
    print(f"\nspans: {dict(sorted(names.items()))}")
    tracer_provider.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
