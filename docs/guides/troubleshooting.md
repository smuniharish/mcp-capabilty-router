# Troubleshooting

## Capabilities

**`CapabilityNotFoundError: no capability '...'; refresh its server first`**
: The registry does not hold the capability. Refresh its server with
  `refresh(RefreshServersRequest(server_ids=("...",)))`, or register it with
  `RefreshPolicy(on_register=True)`. Check the
  ID: it has the form `<server_id>:<type>:<name>`, and the name of a resource is its
  full URI.

**`CapabilityTypeError`**
: The ID belongs to another type of capability, for example a resource passed to
  `execute`. Use `execute` for tools, `read_resource` for resources, and `get_prompt`
  for prompts.

**`retrieve` returns nothing**
: Either the server was never refreshed, or no capability contains the words of the
  request. Set `on_query_miss` in the server's refresh policy, or name the server in
  `RetrieveRequest(refresh_servers=...)`, so that a miss refreshes it; check that the
  server's tool names and descriptions contain the words users use, or give
  `LoomRetriever` an embedder for hybrid ranking.

**The wrong tool ranks first**
: BM25 matches words, not meanings. Improve the tool names, descriptions, and tags,
  raise `limit` so that the model can choose, or give `LoomRetriever` an embedder
  for hybrid ranking and a reranker. See [Retrieval](retrieval.md).

## Refresh

**`RefreshError: refresh of server '...' failed`**
: Discovery failed. The exception is chained to the cause, and `error.result.errors`
  lists the issues. The registry keeps its previous contents. `refresh` runs every
  requested refresh to completion and then raises an `ExceptionGroup` with one
  `RefreshError` per failed server; handle it with `except*`. A refresh on
  registration raises the `RefreshError` itself.

**New tools are not discovered**
: Nothing refreshed the server. Add `change_events`, `on_query_miss`, or an
  `interval` to its refresh policy. Change notifications arrive only while the
  connection is open; `on_register` opens it at registration.

**Background refreshes fail silently**
: Refreshes triggered by query misses, intervals, and change events log their failures
  as warnings on the `mcp_capability_router` logger instead of raising. Configure
  logging to see them.

## Operations

**`CircuitOpenError`**
: The server failed repeatedly, and its circuit for that operation is open. Check
  `health(ServerRequest(server_id=...))` and the server itself. The circuit admits a
  trial call after the open period, 30 seconds by default.

**`TimeoutError`**
: An attempt exceeded `operation_timeout`. The exception note names the operation and
  the server. Raise the timeout for slow tools, or investigate the server.

**`ToolExecutionError`**
: The tool ran and reported an error, often because of invalid arguments. It is not
  retried. Compare the arguments with the tool's `input_schema`.

**`AuthenticationError` or `AuthorizationError`**
: The server rejected the credentials, or does not allow the operation. Check the
  credentials passed through the target or `client_options`. These errors are not
  retried and do not open circuits.

**`pydantic.ValidationError`**
: A configuration or request has an invalid value, such as a server ID with spaces,
  a `limit` of 0, an unknown field, or a `RegisterServerRequest` with both or neither
  of `target` and `adapter_factory`. Configurations and requests are validated when
  they are created, before the runtime is involved; the error lists each invalid
  field.

**`ConfigurationError: server '...' is already registered`**
: Server IDs are unique within a runtime. Unregister the server first, or choose
  another ID. The message says *being unregistered* while an unregistration of the
  ID is still in progress; await `unregister` before registering it again.
  `ConfigurationError` reports conflicts with the runtime's state or environment:
  a state store used by two servers, an engine that rejects its components, or a
  missing extra, such as `codemode` for a code-mode gateway.

**`ServerNotFoundError: server '...' is closed`**
: An operation was still waiting, for example for a concurrency slot, when its server
  was unregistered or its runtime closed. The runtime does not reconnect a closed
  server.

**`RuntimeClosedError`**
: The runtime was used after `close`, or closed while a registration was in progress.
  Keep the runtime open for the lifetime of the application.

## Agents

**The agent never calls a routed tool**
: Invoke the agent with `ainvoke` or `astream`; the middleware is asynchronous. Check
  that the latest user message describes the task, and that `retrieve` finds the tool
  for that message.

**`InvalidRequestError: tool name '...' is ambiguous between servers`**
: Routed tools are named `<server_id>_<tool>`. When one server ID followed by an
  underscore starts another, such as `crm` and `crm_eu`, a name can match tools of
  both. Use hyphens in server IDs, such as `crm-eu`, or scope the middleware with
  `server_id`.

## Servers

**A stdio server does not start**
: The command must be on the `PATH` of the process, such as `npx` for Node.js
  servers or `uvx` for Python servers. Start the server by hand with the same command
  to see its errors.

**Errors are hard to read in logs**
: FastMCP logs through the `fastmcp` logger. Set its level to see protocol details, or
  to silence expected rejections in tests.
