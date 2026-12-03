# Refresh

Discovery lists a server's capabilities into the registry. The runtime runs it through
refresh-engine, one engine per server, which writes only what was added, modified, or
removed. A failed discovery never removes capabilities.

## Choose a policy

`RefreshPolicy` decides when a server refreshes without being asked:

| Setting | Use it when |
| --- | --- |
| `on_register=True` | The server must be ready when registration returns. A failed refresh fails the registration and leaves nothing registered. |
| `on_query_miss=True` | Requests may need tools that were added since the last refresh. |
| `interval=seconds` | As a safety net; every refresh lists the whole server. |
| `on_server_change=True` | The server announces list changes with MCP notifications. |
| `change_events=queue_or_async_iterable` | Another system, such as a deployment webhook, announces changes. |

Without a policy, the application must call `refresh`.

```python
from mcp_capability_router import RefreshPolicy, RegisterServerRequest

policy = RefreshPolicy(on_register=True, on_query_miss=True, interval=900)
await runtime.register(
    RegisterServerRequest(server_id="docs", target="https://docs.example.com/mcp", refresh=policy)
)
```

Refreshes triggered by query misses, intervals, announcements, and change events
never raise; they log failures as warnings on the `mcp_capability_router` logger.

## Refresh on list_changed notifications

```python
await runtime.register(
    RegisterServerRequest(
        server_id="plugins",
        target="https://plugins.example.com/mcp",
        refresh=RefreshPolicy(on_register=True, on_server_change=True),
    )
)
```

- The runtime connects at registration and listens: through `subscriptions/listen` on
  MCP 2026-07-28, and through the client's message handler on earlier connections.
  A `message_handler` in `client_options` still receives every message.
- A prebuilt `fastmcp.Client` on an earlier connection reports nothing; forward its
  notifications to a queue passed as `change_events` instead.
- After each reconnection the runtime listens again and refreshes once to catch up.
  A connection that cannot announce changes is not subscribed to again. A lost stream
  replaces the connection; other transient failures retry with backoff from 1 to 30
  seconds, logged as warnings. Permanent failures wait for the next connection.
- Announcements or change events that arrive during a refresh trigger one more
  refresh, not one each.
- Custom adapters report announcements by overriding `MCPAdapter.changes`.

## Manual and targeted refreshes

```python
from refresh_engine import RefreshMode, TagSelector

from mcp_capability_router import RefreshServersRequest

results = await runtime.refresh(RefreshServersRequest(server_ids=("crm",)))
result = results["crm"]
await runtime.refresh(RefreshServersRequest(resource_ids={"crm:tool:search_customers"}))
await runtime.refresh(
    RefreshServersRequest(server_ids=("crm",), selector=TagSelector("tool", key="type"))
)
await runtime.refresh(RefreshServersRequest(server_ids=("crm",), mode=RefreshMode.FULL))
results = await runtime.refresh()
```

- `refresh` returns a refresh-engine `RefreshResult` per server ID (`status`,
  `added_count`, `modified_count`, `deleted_count`, `unchanged_count`, `errors`).
  Servers refresh concurrently; without a request, every registered server does.
- `resource_ids` refresh the servers that hold those capabilities; give them or
  `server_ids`, not both.
- Capabilities expose `type` and `tags` to refresh-engine selectors.
- Modes: `INCREMENTAL` (default), `FULL` (rewrite everything), `DEPENDENCY_AWARE`, and
  `TARGETED` (implied by `resource_ids` or `selector`; not allowed in policies).
- A server whose refresh fails as a whole contributes a `RefreshError`, chained to the
  discovery failure and carrying `result`; `refresh` raises an `ExceptionGroup` of
  them after all servers finish. Catch it with `except* RefreshError`.

## Restarts and several processes

- Each registration keeps its refresh fingerprints in memory. Its first refresh stores
  every capability and removes the server's capabilities that an earlier registration
  stored and the server no longer offers; later refreshes write only changes.
- The default registry lives in memory. Pass a durable `registry` to the runtime to
  keep capabilities across restarts or share them between processes, and let one
  process refresh each server.
- Closing a runtime leaves a durable registry's contents in place;
  `unregister` removes the server's capabilities for every process.
- When other processes may change a server's capabilities, schedule
  `RefreshMode.FULL` refreshes with `RefreshPolicy(mode=RefreshMode.FULL, interval=...)`.

## Tuning

`RefreshPolicy.config` takes a refresh-engine `RefreshConfig` (concurrency, overlap,
failure, retry, and timeout of the server's engine). `event_handlers` receive refresh
lifecycle events such as `REFRESH_COMPLETED`.
