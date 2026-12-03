"""Follow servers whose capabilities change while the application runs.

Shows, with in-process servers:

- refreshes driven by the server's own list-changed announcements, with
  `RefreshPolicy(on_server_change=True)`, for an added and a disabled tool;
- servers registered and unregistered at runtime, which retrieval follows;
- a burst of change events that causes a single refresh;
- a resource template, discovered and read with its variables filled in.
"""

import asyncio

from common import billing_server, crm_server, docs_server
from refresh_engine import EventHandler, EventKind, RefreshEvent

from mcp_capability_router import (
    CapabilityType,
    MCPRuntime,
    RefreshPolicy,
    RegisterServerRequest,
    ResourceTemplateRequest,
    RetrieveRequest,
    ServerRequest,
)


class Refreshes(EventHandler):
    """Counts the completed refreshes of a server, and wakes up waiters."""

    def __init__(self) -> None:
        self.count = 0
        self._changed = asyncio.Condition()

    async def __call__(self, event: RefreshEvent) -> None:
        if event.kind is EventKind.REFRESH_COMPLETED:
            async with self._changed:
                self.count += 1
                self._changed.notify_all()

    async def wait_for(self, count: int) -> None:
        async with asyncio.timeout(10), self._changed:
            await self._changed.wait_for(lambda: self.count >= count)


async def ids(runtime: MCPRuntime, query: str, kind: CapabilityType | None = None) -> list[str]:
    matches = await runtime.retrieve(RetrieveRequest(query=query, type=kind, limit=3))
    return [match.capability_id for match in matches]


async def main() -> None:
    crm = crm_server()

    @crm.resource("crm://customers/{customer_id}/notes", description="Notes about a customer")
    def customer_notes(customer_id: str) -> str:
        return f"{customer_id}: renewal call booked for Monday."

    crm_refreshes = Refreshes()
    async with MCPRuntime() as runtime:
        await runtime.register(
            RegisterServerRequest(
                server_id="crm",
                target=crm,
                refresh=RefreshPolicy(
                    on_register=True, on_server_change=True, event_handlers=(crm_refreshes,)
                ),
            )
        )
        await crm_refreshes.wait_for(1)
        print("crm tools:", await ids(runtime, "customer", kind=CapabilityType.TOOL))

        def merge_customers(source_id: str, target_id: str) -> str:
            """Merge two customer records into one."""
            return f"merged {source_id} into {target_id}"

        crm.add_tool(merge_customers)
        await crm.notify_tools_changed()
        await crm_refreshes.wait_for(2)
        print("after an announced addition:", await ids(runtime, "merge two customers"))

        crm.disable(names={"merge_customers"})
        await crm.notify_tools_changed()
        await crm_refreshes.wait_for(3)
        print(
            "after an announced removal:",
            await ids(runtime, "merge two customers", kind=CapabilityType.TOOL),
        )

        await runtime.register(
            RegisterServerRequest(
                server_id="billing",
                target=billing_server(),
                refresh=RefreshPolicy(on_register=True),
            )
        )
        print("\nwith billing registered:", await ids(runtime, "refund an invoice"))
        await runtime.unregister(ServerRequest(server_id="billing"))
        print("after billing unregistered:", await ids(runtime, "refund an invoice"))

        docs_refreshes = Refreshes()
        deployments: asyncio.Queue[str] = asyncio.Queue()
        for index in range(20):
            deployments.put_nowait(f"docs build {index}")
        await runtime.register(
            RegisterServerRequest(
                server_id="docs",
                target=docs_server(),
                refresh=RefreshPolicy(change_events=deployments, event_handlers=(docs_refreshes,)),
            )
        )
        async with asyncio.timeout(10):
            await deployments.join()
        print(f"\n20 change events in a burst: {docs_refreshes.count} refresh")

        [template] = await runtime.retrieve(
            RetrieveRequest(
                query="notes about a customer", type=CapabilityType.RESOURCE_TEMPLATE, limit=1
            )
        )
        print(f"\ntemplate: {template.capability_id}")
        [contents] = await runtime.read_resource_template(
            ResourceTemplateRequest(
                capability_id=template.capability_id, arguments={"customer_id": "c-100"}
            )
        )
        print(contents.text)


if __name__ == "__main__":
    asyncio.run(main())
