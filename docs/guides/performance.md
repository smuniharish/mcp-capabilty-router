# Performance

The router adds little to the cost of an MCP call: the network and the server
dominate. These measurements show the router's own overhead, with in-memory adapters
and no network.

## Benchmark results

Measured with CPython 3.14.4 on a Windows 11 laptop (AMD64, 20 logical CPUs) with
mcp-capability-router 3.0.0 and RetrievalLoom 1.0.0. Treat the numbers as
indicative, and run the benchmarks on your own hardware with
`python benchmarks/bench_retrieval.py`, `python benchmarks/bench_retrieval.py --scale`
and `python benchmarks/bench_runtime.py` from the repository.

### Retrieval

Median latency of one query with `LoomRetriever` and its in-memory index:

| Capabilities | BM25 | Hybrid |
| ---: | ---: | ---: |
| 100 | 18 ms | 30 ms |
| 1,000 | 24 ms | 62 ms |
| 10,000 | 60 ms | 210 ms |

The engine starts on the first query, which takes 1 to 2.5 s while RetrievalLoom
inspects the host. The first query over 10,000 capabilities also indexes them,
which takes about 10 s for BM25 and 22 s for hybrid ranking. Later queries index
only the capabilities that changed. The hybrid benchmark uses a hash `Embedder`
instead of a model, so it measures the search; a real embedding model adds one
embedding call per query, and one per new or changed capability. With `BAAI/bge-m3`
on a CPU, indexing 1,000 capabilities takes about 56 s and a query about 62 ms.

### Large catalogs

`MCPRuntime.retrieve` end to end, with 50 servers sharing the catalog and one
capability in ten a prompt. "Changed" and "deleted" are the next query after that
many capabilities changed or were removed, so they include the incremental index
update:

| Capabilities | Index | Query | One server | Prompts only | 1 changed | 1% changed | 1% deleted | 16 concurrent | Memory |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 1.7 s | 13 ms | 6 ms | 8 ms | 53 ms | 60 ms | 46 ms | 206 ms | 5 MB |
| 10,000 | 7.7 s | 16 ms | 17 ms | 21 ms | 69 ms | 123 ms | 123 ms | 256 ms | 32 MB |
| 50,000 | 38 s | 39 ms | 49 ms | 47 ms | 115 ms | 515 ms | 288 ms | 650 ms | 159 MB |
| 100,000 | 85 s | 71 ms | 77 ms | 96 ms | 213 ms | 1.3 s | 1.3 s | 1.4 s | 332 MB |

Listing the registry takes under 2 ms even at 100,000 capabilities; the query time
is the search itself. A query scoped to one server or one capability type still
costs more than its share of the catalog, because RetrievalLoom evaluates the
filter for every matching posting of the query terms.

### Refresh and execution

| Measurement | 1,000 tools | 10,000 tools |
| --- | ---: | ---: |
| First refresh | 26 ms | 326 ms |
| Refresh with nothing changed | 19 ms | 198 ms |
| `execute` through the full pipeline, median | 19 µs | 18 µs |

## Tuning advice

**Narrow the candidates.** Retrieval time grows with the number of candidates.
Pass `type` and `server_id` when you know them, and scope agents to the
servers they need. `LoomRetriever` indexes each capability once and again only
when its text changes, and searches only the candidates of each query.

**Prefer change notifications to short intervals.** Every refresh lists the whole
server, even when nothing changed. Refresh on `list_changed` notifications or on query
misses, and keep intervals long as a safety net.

**Keep connections open.** The runtime holds one session per server for its whole
lifetime. Avoid calling `reconnect` or recreating runtimes per request; create runtimes
per tenant and reuse them.

**Size the concurrency limit.** `RuntimeConfig.max_concurrency` bounds the operations in flight
across all servers. Raise it for many fast servers; lower it to protect slow ones, or
limit them separately with `ResiliencePolicy.max_concurrency`.

**Set timeouts.** A server that stops answering holds a concurrency slot until the
operation times out. `ResiliencePolicy.operation_timeout` frees it.

**Embed once.** With an embedder, `LoomRetriever` embeds each capability once and
again only when its text changes. Keep one retriever per runtime, and size
`LoomRetrieverConfig.max_documents` to your catalog, so that capabilities are not evicted and embedded
again. Give it `EngineResources` with a `data_dir`, or a durable vector store, so that a restarted process
does not embed its catalog again.

**Cold start.** The RetrievalLoom engine starts with the first query, and takes a
second or two; create runtimes once per process, not per request. Importing the
package does not import LangChain, which is loaded only through
`mcp_capability_router.integrations.langchain`.
