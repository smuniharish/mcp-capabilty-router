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
capability in ten a prompt. The following measurements use the indexed registry;
tests and examples ran concurrently, so they are indicative rather than controlled.
Times are medians, apart from the first query and the 16-query batch. Full
one-server and 50-server results, registry updates, removals, and memory overhead
are in the [benchmark results](https://github.com/smuniharish/mcp-capabilty-router/blob/master/benchmarks/README.md#end-to-end-results).

| Capabilities | First query | Global | One server | Type | Server + type | 16 concurrent | Memory |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 2.1 s | 17.6 ms | 8.8 ms | 13.5 ms | 8.6 ms | 436 ms | 5.3 MiB |
| 10,000 | 8.1 s | 21.6 ms | 22.8 ms | 24.7 ms | 16.9 ms | 330 ms | 32.6 MiB |
| 50,000 | 45.7 s | 47.3 ms | 68.1 ms | 46.9 ms | 72.0 ms | 585 ms | 162.5 MiB |
| 100,000 | 107.5 s | 78.1 ms | 81.2 ms | 59.8 ms | 73.2 ms | 1.3 s | 338.7 MiB |

`InMemoryRegistry` now maintains secondary indexes for server, capability type, and
the server/type pair. An unfiltered listing remains O(N) and returns all N
capabilities; a filtered listing takes O(k) time to copy its k matches, plus
constant-time average index selection. Upserts and removals update a fixed number
of indexes in average constant time per capability, and removing a server takes
O(k) for that server. The indexes use O(N) additional references and mapping
entries. Custom registries remain supported and determine their own filtering
complexity.

The runtime still obtains and passes a candidate sequence to RetrievalLoom, so a
global retrieval necessarily materializes all candidates. Server/type filters
avoid materializing unrelated registry entries; the retriever additionally uses
the indexed server and type metadata to narrow its RetrievalLoom filter. This does
not make the entire search O(k): RetrievalLoom's search cost depends on the query
terms, indexed documents, and filter evaluation. These timings do not establish
an end-to-end speedup against a controlled pre-index run.

### Refresh and execution

| Measurement | 1,000 tools | 10,000 tools |
| --- | ---: | ---: |
| First refresh | 26 ms | 326 ms |
| Refresh with nothing changed | 19 ms | 198 ms |
| `execute` through the full pipeline, median | 19 µs | 18 µs |

## Tuning advice

**Narrow the candidates.** Pass `type` and `server_id` when you know them, and
scope agents to the servers they need. The default in-memory registry selects
matching candidates from secondary indexes; custom registries should provide
equivalent indexed filtering when their catalogs are large. `LoomRetriever`
indexes each capability once and again only when its text changes, and searches
only the candidates of each query.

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
