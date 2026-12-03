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
queries, and the memory that the registry and the index retain. Memory is measured
in a separate run, because tracing every allocation slows indexing severalfold. One
run on a Windows laptop with Python 3.14:

| Capabilities | List | Index | Query | One server | After 1% changed | 16 concurrent | Memory |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 0.0 ms | 2.1 s | 25 ms | 13 ms | 89 ms | 379 ms | 5 MB |
| 10,000 | 0.0 ms | 9.4 s | 38 ms | 38 ms | 251 ms | 570 ms | 32 MB |
| 50,000 | 0.3 ms | 42 s | 58 ms | 76 ms | 645 ms | 1.3 s | 160 MB |
| 100,000 | 1.4 ms | 92 s | 160 ms | 123 ms | 1.6 s | 2.2 s | 334 MB |

Indexing is a one-time cost per capability of under 1 ms, which grows linearly with
the catalog; later refreshes index only what changed. RetrievalLoom writes each
batch of documents in a few statements, so the cost is Python work per document
(validating, hashing and serializing its versions, lineage and index coverage),
not database round trips. Queries scoped to a few servers filter on the server
instead of listing every candidate capability.

`bench_runtime.py` refreshes a server with 1,000 and 10,000 tools twice (the
second refresh finds nothing changed) and reports the median latency of
`MCPRuntime.execute` through the whole resilience pipeline.