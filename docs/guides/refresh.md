# Discovery and refresh

The registry holds a copy of what each server offers. Refreshing a server discovers
its capabilities again and reconciles the registry: new capabilities are stored,
changed ones are replaced, and removed ones are deleted.

Refreshes run through [refresh-engine](https://refresh-engine.readthedocs.io), one
engine per server. refresh-engine fingerprints every capability, so a refresh writes
only what changed, and it never deletes anything after a failed discovery.

![Refresh flow](../assets/diagrams/refresh-flow-light.png#only-light)
![Refresh flow](../assets/diagrams/refresh-flow-dark.png#only-dark)

## Refresh manually

`refresh` refreshes the servers that a `RefreshServersRequest` names concurrently,
or every registered server without a request, and returns the refresh-engine result
of each server by server ID:

```python
from mcp_capability_router import RefreshServersRequest

results = await runtime.refresh(RefreshServersRequest(server_ids=("docs",)))
result = results["docs"]
print(result.status, result.added_count, result.modified_count, result.deleted_count)

results = await runtime.refresh()
```

`refresh` runs every refresh to completion, then raises an `ExceptionGroup` with one
`RefreshError` for each server whose refresh failed as a whole, for example because
discovery failed. Each error is chained to its cause and carries the failed result
in `result`. Capabilities that could not be stored are reported in `result.errors`
with status `PARTIAL`, without raising. Handle the failures with `except*`:

```python
from mcp_capability_router import RefreshError

try:
    results = await runtime.refresh()
except* RefreshError as group:
    for error in group.exceptions:
        print(error, error.result.status)
```

`correlation_id` and `metadata` on the request reach refresh-engine's events and
results, so a refresh can be traced back to the work that asked for it.

## Refresh automatically

A `RefreshPolicy` decides when a server is refreshed without being asked:

```python
from mcp_capability_router import RefreshPolicy, RegisterServerRequest

policy = RefreshPolicy(on_register=True, on_query_miss=True, interval=300)
await runtime.register(
    RegisterServerRequest(server_id="docs", target="https://docs.example.com/mcp", refresh=policy)
)
```

| Setting | Refreshes |
| --- | --- |
| `on_register` | Before `register` returns. If this refresh fails, the registration fails. |
| `on_query_miss` | When `retrieve` finds no match. |
| `interval` | Every `interval` seconds, on a fixed schedule. |
| `on_server_change` | Whenever the server announces that its tools, resources, or prompts changed. |
| `change_events` | Whenever an item arrives on a queue or an async iterable. |

Refreshes triggered by query misses, intervals, announcements, and change events
never raise: their
failures are logged on the `mcp_capability_router` logger, and the next trigger tries
again.

### Refresh on a query miss

With `on_query_miss`, a request for something that no known capability matches
refreshes the server and retrieves again. This finds tools that a server added since
the last refresh, at the cost of latency on misses only:

```python
from mcp_capability_router import RetrieveRequest

matches = await runtime.retrieve(RetrieveRequest(query="merge two customer records", limit=3))
```

To refresh specific servers on a miss without setting the policy, pass
`refresh_servers=("crm",)` to `RetrieveRequest`. When `server_id` is given, only
that server is refreshed.

### Refresh when the server announces changes

MCP servers announce that their tool, resource, or prompt lists changed with
list-changed notifications. With `on_server_change`, the runtime listens to them and
refreshes the server in response:

```python
from mcp_capability_router import RefreshPolicy, RegisterServerRequest

await runtime.register(
    RegisterServerRequest(
        server_id="plugins",
        target="https://plugins.example.com/mcp",
        refresh=RefreshPolicy(on_register=True, on_server_change=True),
    )
)
```

![Server changes](../assets/diagrams/server-changes-light.png#only-light)
![Server changes](../assets/diagrams/server-changes-dark.png#only-dark)

- The runtime connects at registration to listen, and listens only to the lists
  whose changes the server offers to announce.
- On MCP 2026-07-28 connections, the adapter opens a `subscriptions/listen` stream.
  On earlier connections, it reads the notifications that the server sends during
  requests, and still passes every message to the `message_handler` in
  `client_options`. A prebuilt `fastmcp.Client` keeps its own message handler, so on
  earlier connections forward its notifications with `change_events` instead.
- Announcements are not replayed, so after each reconnection the runtime listens to
  the new connection and refreshes once to catch up.
- A connection that cannot announce changes, or whose announcements end, is not
  subscribed to again; the runtime listens to the next connection.
- If the stream of announcements is lost, the connection is replaced. Other
  transient failures, such as timeouts, are logged as warnings and retried after 1
  second, doubling up to 30 seconds and back to 1 second once the server announces
  again.
- Permanent failures, such as a rejected subscription or credentials, are logged
  once; the runtime listens again after the next reconnection, or once an operation
  connects the server.
- Announcements that arrive while a refresh runs trigger one more refresh, not one
  each.
- Listening bypasses the interceptors and the resilience policy, which apply to the
  refreshes that follow.

Custom adapters report announcements by overriding `MCPAdapter.changes`; see
[Extending the router](extending.md).

### Refresh on change events

`change_events` accepts an `asyncio.Queue` or any async iterable, fed by the
application, such as a deployment webhook. Each item triggers a refresh; items that
arrive while a refresh runs trigger one more refresh, not one each:

```python
import asyncio

from mcp_capability_router import RefreshPolicy, RegisterServerRequest

deployments: asyncio.Queue[str] = asyncio.Queue()
await runtime.register(
    RegisterServerRequest(
        server_id="plugins",
        target="https://plugins.example.com/mcp",
        refresh=RefreshPolicy(change_events=deployments),
    )
)
deployments.put_nowait("plugins 2.4 deployed")
```

`on_server_change` and `change_events` can be combined.

## Refresh part of a server

Refresh specific capabilities by ID, or select them with a refresh-engine selector.
Capability IDs are grouped by the server they belong to, and each of those servers
refreshes only its own. Capabilities expose their `type` and `tags` to selectors:

```python
from refresh_engine import TagSelector

from mcp_capability_router import RefreshServersRequest

await runtime.refresh(RefreshServersRequest(resource_ids=frozenset({"crm:tool:search_customers"})))
await runtime.refresh(
    RefreshServersRequest(server_ids=("crm",), selector=TagSelector("tool", key="type"))
)
await runtime.refresh(RefreshServersRequest(server_ids=("crm",), selector=TagSelector("billing")))
```

## Refresh modes

| Mode | Refreshes |
| --- | --- |
| `INCREMENTAL` | What was added, modified, or removed, and capabilities whose dependencies changed. The default. |
| `FULL` | Every discovered capability, whether it changed or not, plus removals; useful when something other than this runtime may have changed the registry. |
| `DEPENDENCY_AWARE` | The incremental changes, plus every capability that transitively depends on one. |
| `TARGETED` | Only the given IDs or selector, whether they changed or not. Used automatically when they are given. |

Set `RefreshServersRequest.mode` for a manual refresh, or set `RefreshPolicy.mode` for
automatic refreshes, which cannot be targeted.

## Tune the refresh engine

`RefreshPolicy.config` takes a refresh-engine `RefreshConfig` with the concurrency,
overlap, failure, retry, and timeout settings of the server's engine.
`RefreshPolicy.event_handlers` receive the refresh lifecycle events, such as
refresh-engine's `StructlogEventHandler`. Handlers must be async functions or
`EventHandler` subclasses. `events` accepts an application-owned `EventPublisher`;
the runtime unsubscribes its handlers on close without shutting down the publisher.
`fingerprint` accepts an async `FingerprintStrategy`.

## Restarts and shared registries

By default, each registration keeps fingerprints in memory. Its first refresh
stores every capability that the server offers, and removes the
capabilities of that server that an earlier registration stored and the server does
not offer anymore. Later refreshes write only what changed.

With the default in-memory registry, a new process starts empty. To keep capabilities
across restarts, or to share them between processes, use a durable registry; see
[Extending the router](extending.md#registries). Let one process refresh each server
of a shared registry, and keep in mind that `unregister` removes the server's
capabilities for every process that shares the registry. When other processes may
change a server's capabilities, schedule `RefreshMode.FULL` refreshes to restore them.

Supply `RefreshPolicy(state_store=store)` to keep fingerprints across restarts, or
`RuntimeConfig(state_store_factory=factory)` to create a store per server. The factory
takes the server ID and returns a refresh-engine `StateStore`, directly or
awaitably. A policy's explicit store takes precedence over the factory.
Partition state by server; do not share an unpartitioned store across unrelated
registrations. Use a durable registry alongside durable state so unchanged
capabilities remain available after restart. See the SQLite and PostgreSQL
[examples](../examples.md).

## Dependencies between capabilities

A server can declare that a capability depends on others by listing their IDs in the
`depends_on` key of the capability's MCP `_meta`. The IDs are available as
`Capability.depends_on`, and refresh-engine refreshes dependencies first.
