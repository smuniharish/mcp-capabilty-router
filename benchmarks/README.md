# Benchmarks

The benchmarks measure the router's own overhead with in-memory adapters, so the
numbers exclude network and server time. They are not part of the test suite.

```bash
uv run python benchmarks/bench_retrieval.py   # start, indexing, and query latency of LoomRetriever
uv run python benchmarks/bench_retrieval.py --scale   # MCPRuntime.retrieve over 1k to 100k capabilities
uv run python benchmarks/bench_runtime.py     # refresh and execute dispatch
```

`bench_retrieval.py` ranks synthetic tool catalogs of 100 to 10,000 capabilities
in the lexical (BM25) and hybrid modes. It reports the RetrievalLoom engine's cold
start, the first query, which indexes the catalog, and the median latency of the
queries that follow. The hybrid mode uses a hash function instead of a model, so it
measures the retriever, not the embedding model. Set
`MCP_ROUTER_EXAMPLE_EMBEDDINGS`, as for the examples, such as
`sentence-transformers:models/bge-m3` with the `models` dependency group, to add a
mode with a real embedding model on catalogs of 100 and 1,000 capabilities.

`--scale` registers 50 servers that share 1,000 to 100,000 capabilities and runs
`MCPRuntime.retrieve` end to end. It reports the time to list the registry, the
first query (which indexes the catalog), the median query over the whole catalog
and over one server, a query after 1% of the capabilities changed, 16 concurrent
queries, and the memory that indexing allocated. One run on a Windows laptop with
Python 3.14 (index times are inflated by `tracemalloc`):

| Capabilities | List | Index | Query | One server | After 1% changed | 16 concurrent | Memory |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 0.0 ms | 3.4 s | 23 ms | 13 ms | 95 ms | 309 ms | 7 MB |
| 10,000 | 0.1 ms | 24.6 s | 24 ms | 21 ms | 168 ms | 367 ms | 34 MB |
| 50,000 | 0.4 ms | 127 s | 48 ms | 49 ms | 595 ms | 777 ms | 168 MB |
| 100,000 | 1.5 ms | 227 s | 101 ms | 71 ms | 1.6 s | 2.2 s | 330 MB |

Indexing is a one-time cost per capability, dominated by RetrievalLoom's document
store; later refreshes index only what changed. Queries scoped to a few servers
filter on the server instead of listing every candidate capability.

`bench_runtime.py` refreshes a server with 1,000 and 10,000 tools twice (the
second refresh finds nothing changed) and reports the median latency of
`MCPRuntime.execute` through the whole resilience pipeline.