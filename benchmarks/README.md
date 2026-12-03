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

`--scale` registers catalogs of 1,000 to 100,000 capabilities in two layouts: 50
servers, and one server. It runs `MCPRuntime.retrieve` end to end and reports the
environment, unfiltered/type/server-and-type registry listing, first query (which
indexes the catalog), median global/server/type/server-and-type queries, the
queries after one capability changed, 1% changed, and 1% were deleted, 16
concurrent queries, 1% upsert, server removal, total retained memory, and the
memory attributable to secondary registry indexes. Memory is measured in a
separate run, because tracing every allocation slows indexing severalfold.

## End-to-end results

The following run used CPython 3.14.4 on Windows 11 (AMD64, 20 logical CPUs),
mcp-capability-router 3.0.0, and RetrievalLoom 1.0.0. Other test and example
processes ran concurrently, so timings are indicative rather than controlled
comparisons. The run preceded the final request-representation and optional
registry-list-default adjustments; the retrieval and index algorithms measured
are the same.

All times are milliseconds; query columns show medians, and the 16-query
column is the elapsed time for the whole concurrent batch.

| Servers | Capabilities | List all | List type | List server + type | First query | Global | Server | Type | Server + type | 16 queries |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 | 1,000 | 0.004 | 0.001 | 0.001 | 2,101 | 17.565 | 8.782 | 13.456 | 8.552 | 436.432 |
| 50 | 10,000 | 0.040 | 0.004 | 0.001 | 8,101 | 21.580 | 22.778 | 24.685 | 16.912 | 330.081 |
| 50 | 50,000 | 0.547 | 0.027 | 0.001 | 45,667 | 47.280 | 68.117 | 46.864 | 72.046 | 584.903 |
| 50 | 100,000 | 1.012 | 0.047 | 0.001 | 107,486 | 78.124 | 81.168 | 59.828 | 73.203 | 1,303.216 |
| 1 | 1,000 | 0.003 | 0.001 | 0.001 | 2,683 | 23.774 | 27.124 | 21.810 | 21.491 | 404.697 |
| 1 | 10,000 | 0.050 | 0.005 | 0.005 | 13,050 | 27.562 | 28.854 | 29.688 | 26.904 | 461.148 |
| 1 | 50,000 | 0.368 | 0.017 | 0.017 | 50,257 | 49.463 | 50.299 | 41.501 | 44.965 | 865.257 |
| 1 | 100,000 | 0.925 | 0.030 | 0.030 | 98,054 | 77.583 | 70.586 | 53.734 | 52.430 | 1,270.516 |

Update columns include the next global query and index reconciliation; registry
upsert and server-removal columns measure those operations alone. Memory is
MiB retained after collection, and index overhead is the difference from a plain
capability dictionary.

| Servers | Capabilities | One changed ms | 1% changed ms | 1% deleted ms | Upsert 1% ms | Remove server ms | Total MiB | Indexes MiB |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 | 1,000 | 96.242 | 131.754 | 100.774 | 0.026 | 0.034 | 5.310 | 0.094 |
| 50 | 10,000 | 75.306 | 131.987 | 87.878 | 0.149 | 0.152 | 32.552 | 0.885 |
| 50 | 50,000 | 125.068 | 706.658 | 297.364 | 0.829 | 0.823 | 162.510 | 4.586 |
| 50 | 100,000 | 227.126 | 1,367.403 | 1,247.460 | 2.220 | 1.968 | 338.690 | 9.147 |
| 1 | 1,000 | 121.629 | 121.511 | 108.405 | 0.033 | 0.453 | 4.800 | 0.082 |
| 1 | 10,000 | 100.765 | 173.502 | 121.870 | 0.223 | 5.079 | 31.788 | 0.645 |
| 1 | 50,000 | 185.558 | 765.221 | 368.155 | 1.650 | 42.519 | 163.492 | 5.699 |
| 1 | 100,000 | 181.137 | 1,495.066 | 828.011 | 2.621 | 72.232 | 338.027 | 11.397 |

## Earlier baseline

The following table is the pre-index baseline, measured with Python 3.14.4 on
Windows 11 (AMD64, 20 logical CPUs), mcp-capability-router 3.0.0 and RetrievalLoom
1.0.0. It does not measure the implementation in the current revision:

| Capabilities | List | Index | Query | One server | Prompts | 1 changed | 1% changed | 1% deleted | 16 concurrent | Memory |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 0.0 ms | 1.7 s | 13 ms | 6 ms | 8 ms | 53 ms | 60 ms | 46 ms | 206 ms | 5 MB |
| 10,000 | 0.0 ms | 7.7 s | 16 ms | 17 ms | 21 ms | 69 ms | 123 ms | 123 ms | 256 ms | 32 MB |
| 50,000 | 0.4 ms | 38 s | 39 ms | 49 ms | 47 ms | 115 ms | 515 ms | 288 ms | 650 ms | 159 MB |
| 100,000 | 1.0 ms | 85 s | 71 ms | 77 ms | 96 ms | 213 ms | 1.3 s | 1.3 s | 1.4 s | 332 MB |

Indexing in this baseline grows with the catalog; later refreshes index only what
changed. RetrievalLoom writes each
batch of documents in a few statements, so the cost is Python work per document
(validating, hashing and serializing its versions, lineage and index coverage),
not database round trips. Queries scoped to a server or a capability type list only
that slice of the registry through the default registry's secondary indexes. A
filtered listing costs O(k) for k returned capabilities; an unfiltered listing
costs O(N) for N stored capabilities. The indexes add O(N) entries. Global
retrieval still needs all candidates, and RetrievalLoom's search cost depends on
the query terms, indexed documents, and filter evaluation. The retriever skips
reconciling the whole index when every candidate is already indexed.

`bench_runtime.py` refreshes a server with 1,000 and 10,000 tools twice (the
second refresh finds nothing changed) and reports the median latency of
`MCPRuntime.execute` through the whole resilience pipeline.