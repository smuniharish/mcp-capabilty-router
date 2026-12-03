"""Capability retrieval: the default RetrievalLoom retriever and the embedder contract."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import hashlib
import heapq
import re
from abc import ABC, abstractmethod
from collections import Counter
from typing import TYPE_CHECKING, Self

import pydantic
import retrievalloom
from pydantic import InstanceOf, model_validator
from retrievalloom import (
    And,
    ChannelsConfig,
    Components,
    DeleteRequest,
    DocumentInput,
    EngineConfig,
    EngineResources,
    EngineSetup,
    FusionConfig,
    FuzzyConfig,
    In,
    IndexChannelConfig,
    IngestionRequest,
    MethodConfig,
    Not,
    RerankingConfig,
    RetrievalConfig,
    RetrievalEngine,
    RetrievalExecutionConfig,
    RetrievalRequest,
    Scope,
    SourceDescriptor,
    TextRepresentation,
)
from retrievalloom.contracts.component import ComponentInfo, make_info
from retrievalloom.contracts.models import EmbeddingModelABC, TokenizerABC
from retrievalloom.domain.reports import IngestOutcome

from ._internal.concurrency import consume_outcome
from ._internal.model import FrozenModel, PositiveInt, Text
from .contracts import CandidateRetrievalRequest, CapabilityRetriever
from .errors import ConfigurationError
from .models import Capability, Resource, ResourceTemplate

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

    from retrievalloom import FilterExpression

_SEPARATORS = re.compile(r"[\W_]+")
_CAMEL_CASE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "with",
    }
)
_NAME_WEIGHT = 3
_TAG_WEIGHT = 2
_TEXT_WEIGHT = 1
_STEM_LENGTH = 5
_STEM_SHARE = 0.5
_INDEXED = frozenset(
    {
        IngestOutcome.CREATED,
        IngestOutcome.UPDATED,
        IngestOutcome.UNCHANGED,
        IngestOutcome.REVIVED,
        IngestOutcome.REPLAYED,
    }
)
_CONFIGURATION_ERRORS = (
    retrievalloom.ConfigurationError,
    retrievalloom.ComponentContractError,
    retrievalloom.EmbeddingValidationError,
    retrievalloom.ValidationError,
    pydantic.ValidationError,
)


class Embedder(ABC):
    """Turns text into dense vectors for `LoomRetriever`.

    Implement it for any embedding model or service.
    `mcp_capability_router.integrations.langchain.LangChainEmbedder` adapts every
    LangChain `Embeddings`, for example `OpenAIEmbeddings`.

    Example:
        ```python
        class MyEmbedder(Embedder):
            async def embed_documents(self, texts):
                return await my_service.embed(list(texts))

            async def embed_query(self, text):
                [vector] = await my_service.embed([text])
                return vector
        ```
    """

    @abstractmethod
    async def embed_documents(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        """Return one vector per text, in the order of `texts`."""

    @abstractmethod
    async def embed_query(self, text: str) -> Sequence[float]:
        """Return the vector of a search query."""


def _words(text: str) -> Iterator[str]:
    """Split identifiers and prose into lowercase words.

    `read_text_file`, `readTextFile`, and `read-text-file` all yield `read`,
    `text`, and `file`.
    """
    for chunk in _SEPARATORS.split(text):
        if chunk.isascii():
            yield from (word.lower() for word in _CAMEL_CASE.findall(chunk))
        else:
            yield chunk.casefold()


def _terms(text: str) -> Iterator[tuple[str, float]]:
    """Yield the keyword terms of `text` with the share of a match each carries.

    Every word that is not a stop word is a term, with a trailing plural `s`
    dropped. A word longer than five characters also yields its five-character
    stem at half weight, so `navigation` partly matches `navigate`.
    """
    for word in _words(text):
        if word in _STOP_WORDS:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        yield word, 1.0
        if len(word) > _STEM_LENGTH:
            yield f"~{word[:_STEM_LENGTH]}", _STEM_SHARE


def _address(capability: Capability) -> str:
    """The URI of a resource, or the URI template of a resource template."""
    if isinstance(capability, Resource):
        return capability.uri
    if isinstance(capability, ResourceTemplate):
        return capability.uri_template
    return ""


def _fields(capability: Capability) -> tuple[tuple[int, str], ...]:
    return (
        (_NAME_WEIGHT, f"{capability.name} {capability.title or ''}"),
        (_TAG_WEIGHT, " ".join(sorted(capability.tags))),
        (_TEXT_WEIGHT, f"{capability.description} {_address(capability)}"),
    )


def document_text(capability: Capability) -> str:
    """Return the text that represents `capability` to an embedding model."""
    name = " ".join(_words(capability.name)) or capability.name
    lines = [f"{capability.title or name} ({capability.type}: {capability.name})"]
    if capability.description:
        lines.append(capability.description)
    if capability.tags:
        lines.append("Tags: " + ", ".join(sorted(capability.tags)))
    if address := _address(capability):
        lines.append(f"URI: {address}")
    return "\n".join(lines)


@functools.lru_cache(maxsize=65_536)
def _document_id(capability_id: str) -> str:
    """Return the RetrievalLoom document ID of a capability.

    Capability IDs can hold resource URIs of any length, and document IDs are
    limited to 256 characters, so the ID is a digest of the capability ID.
    """
    return hashlib.sha256(capability_id.encode()).hexdigest()


def _query_tokens(text: str) -> list[str]:
    return list(dict.fromkeys(term for term, _ in _terms(text)))


def _document_tokens(capability: Capability) -> list[str]:
    tokens: list[str] = []
    for weight, text in _fields(capability):
        for term, share in _terms(text):
            tokens.extend([term] * round(2 * weight * share))
    return tokens


class _CapabilityTokenizer(TokenizerABC):
    """Tokenizes capability texts for keyword ranking, weighting fields by repetition.

    The engine tokenizes documents and queries with the same call, so the
    retriever registers the tokens of every document text it indexes; any other
    text is a query. BM25 counts each query term once, so query tokens are
    unique, while document tokens repeat by the weight of the field they come
    from.
    """

    def __init__(self) -> None:
        self._documents: dict[str, list[str]] = {}
        self._references: Counter[str] = Counter()
        self._info = make_info(
            component="tokenizer",
            implementation="mcp-capability-router",
            version="1",
            config={
                "name": _NAME_WEIGHT,
                "tags": _TAG_WEIGHT,
                "text": _TEXT_WEIGHT,
                "stem": _STEM_LENGTH,
            },
        )

    @property
    def info(self) -> ComponentInfo:
        """Component identity."""
        return self._info

    def add(self, text: str, capability: Capability) -> None:
        self._documents.setdefault(text, _document_tokens(capability))
        self._references[text] += 1

    def discard(self, text: str) -> None:
        self._references[text] -= 1
        if self._references[text] <= 0:
            del self._references[text]
            del self._documents[text]

    async def tokenize(self, texts: Sequence[str]) -> Sequence[Sequence[str]]:
        """Return the weighted tokens of documents and the unique tokens of queries."""
        return [self._documents.get(text) or _query_tokens(text) for text in texts]


def _default_config(*, embeds: bool, reranks: bool) -> EngineConfig:
    """Return the engine configuration of a retriever given no `config`.

    Keyword ranking is BM25 alone: fuzzy matching and keyword dictionaries
    would rank raw text and ignore the field weights. A ranking of BM25 alone
    keeps its scores, so equal scores stay equal and are ordered by capability
    ID; BM25 and embeddings are fused by reciprocal rank fusion.
    """
    return EngineConfig(
        retrieval=RetrievalConfig(
            channels=ChannelsConfig(
                index=IndexChannelConfig(
                    keyword=MethodConfig(enabled=False), fuzzy=FuzzyConfig(enabled=False)
                )
            ),
            method_fusion=FusionConfig(method="rrf" if embeds else "weighted_score"),
            channel_fusion=FusionConfig(method="weighted_score"),
            reranking=RerankingConfig(enabled=reranks),
        )
    )


class _EmbeddingModel(EmbeddingModelABC):
    """Adapts an `Embedder` to the RetrievalLoom embedding contract."""

    def __init__(self, embedder: Embedder, dimensions: int) -> None:
        self._embedder = embedder
        self._dimensions = dimensions
        kind = type(embedder)
        self._info = make_info(
            component="embedding",
            implementation=kind.__qualname__,
            version="1",
            model_identity=f"{kind.__module__}.{kind.__qualname__}",
            dimensions=dimensions,
        )

    @property
    def info(self) -> ComponentInfo:
        """Component identity."""
        return self._info

    @property
    def dimensions(self) -> int:
        """Embedding dimensionality."""
        return self._dimensions

    async def embed_documents(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        """Embed document texts with the wrapped embedder."""
        return await self._embedder.embed_documents(texts)

    async def embed_query(self, text: str) -> Sequence[float]:
        """Embed a query with the wrapped embedder."""
        return await self._embedder.embed_query(text)


class LoomRetrieverConfig(FrozenModel):
    """How `LoomRetriever` builds its RetrievalLoom engine and queries it.

    `config`, `components`, `resources`, and `engine_id` are the fields of the
    engine's `retrievalloom.EngineSetup`, so every RetrievalLoom component can be
    replaced: durable stores, a reranker such as a cross-encoder in
    `components.reranker`, an access policy, a cache, or a provenance recorder.
    `principal`, `claims`, and `execution` are passed with every request, so an
    access policy sees who asks.

    Raises:
        pydantic.ValidationError: If a value is invalid, or an embedding model is
            given both as `embedder` and as `components.embedding`.
    """

    embedder: Embedder | None = None
    """Embeds capabilities and queries for dense ranking."""

    config: EngineConfig | None = None
    """The engine configuration. When `None`, BM25 alone, fused with the
    embeddings when there are any, and reranking only with a reranker."""

    components: InstanceOf[Components] | None = None
    """RetrievalLoom components, such as durable stores or a reranker. The
    retriever never closes components it is given."""

    resources: InstanceOf[EngineResources] | None = None
    """RetrievalLoom engine resources. A `data_dir` keeps the index in files, kept
    across restarts."""

    engine_id: Text | None = None
    """The ID of the engine in RetrievalLoom's logs, metrics, and provenance."""

    scope: Scope = Scope(tenant_id="mcp-capability-router", collection="capabilities")
    """The RetrievalLoom tenant, namespace, and collection that hold the
    capabilities. Give each runtime that indexes a different catalog in a shared
    store its own collection."""

    principal: Text | None = None
    """The principal of every ingestion, deletion, and query, for access policies."""

    claims: tuple[Text, ...] = ()
    """The claims of every query, for access policies."""

    execution: RetrievalExecutionConfig = RetrievalExecutionConfig()
    """Per-query overrides of the engine configuration, such as a timeout or the
    ranking methods. Empty by default, so the engine configuration applies."""

    fetch_limit: PositiveInt = 50
    """How many matches to fetch from the engine before ties are broken; at least
    the requested limit."""

    max_documents: PositiveInt = 50_000
    """Number of capabilities to keep indexed. When exceeded, the capabilities seen
    least recently are dropped; the candidates of the current query are always
    kept."""

    @model_validator(mode="after")
    def _one_embedding_model(self) -> Self:
        components = self.components
        if (
            self.embedder is not None
            and components is not None
            and components.embedding is not None
        ):
            msg = "give the embedder either as embedder or as components.embedding, not both"
            raise ValueError(msg)
        return self


class LoomRetriever(CapabilityRetriever):
    """Ranks capabilities with a RetrievalLoom engine.

    The default retriever of `MCPRuntime`. Without a configuration it keeps an
    in-memory engine, needs no model and no service, and ranks with BM25. Give
    it an `Embedder` to rank by meaning as well: BM25 and the embeddings are
    fused by reciprocal rank fusion. Give it a RetrievalLoom reranker in
    `components` to reorder the fused matches with a cross-encoder, durable
    stores, for example a Qdrant vector store, to keep the index in a service
    shared between processes, or `EngineResources` with a `data_dir` to keep it
    in files across restarts. A `config` replaces the engine configuration,
    including the ranking methods and their fusion.

    Keyword ranking matches words in capability metadata, including words in
    identifiers and related word forms.

    Capabilities are indexed on first sight and re-indexed only when their text
    changes; the engine skips documents it already holds unchanged, so a
    durable store is not embedded again after a restart. Each query searches
    only the candidates it is given.

    Example:
        ```python
        from retrievalloom import Components
        from retrievalloom.index.vector import QdrantVectorStore

        retriever = LoomRetriever(
            LoomRetrieverConfig(
                embedder=my_embedder,
                components=Components(
                    reranker=my_reranker,
                    vector_store=QdrantVectorStore(url="http://localhost:6333"),
                ),
            )
        )
        runtime = MCPRuntime(RuntimeConfig(retriever=retriever))
        ```
    """

    def __init__(self, config: LoomRetrieverConfig | None = None) -> None:
        """Create a retriever; `LoomRetrieverConfig()` when `config` is `None`."""
        config = config if config is not None else LoomRetrieverConfig()
        components = config.components
        self._settings = config
        self._embeds = config.embedder is not None or (
            components is not None and components.embedding is not None
        )
        self._engine_config = (
            config.config
            if config.config is not None
            else _default_config(
                embeds=self._embeds,
                reranks=components is not None and components.reranker is not None,
            )
        )
        # Only an engine of its own, kept in memory, holds just what this
        # retriever indexed, so a query may skip or invert the candidate filter.
        self._private = components is None and (
            config.resources is None or config.resources.data_dir is None
        )
        self._engine: RetrievalEngine | None = None
        self._tokenizer = _CapabilityTokenizer()
        self._texts: dict[str, str] = {}
        # Document IDs of the indexed capabilities, both ways, and the indexed
        # capabilities of each server and type, which narrow a query's filter.
        self._ids: dict[str, str] = {}
        self._keys: dict[str, str] = {}
        self._groups: dict[tuple[str, str], set[str]] = {}
        self._groups_by_server: dict[str, set[tuple[str, str]]] = {}
        self._groups_by_type: dict[str, set[tuple[str, str]]] = {}
        # The capability object each text was computed from: the same object,
        # which a registry returns while it is unchanged, needs no new text.
        self._sources: dict[str, Capability] = {}
        self._seen: dict[str, int] = {}
        self._queries = 0
        # Serializes engine startup, ingestion, deletion, and the start of `close`;
        # engine queries run concurrently outside it, each holding a lease.
        self._lock = asyncio.Lock()
        self._leases = 0
        self._idle = asyncio.Event()
        self._idle.set()
        # The close of a detached engine, kept until a caller has seen its outcome.
        self._closing: asyncio.Task[None] | None = None

    @property
    def config(self) -> LoomRetrieverConfig:
        """The configuration of the retriever."""
        return self._settings

    @property
    def engine(self) -> RetrievalEngine | None:
        """The RetrievalLoom engine, created by the first query and dropped by `close`."""
        return self._engine

    @property
    def scope(self) -> Scope:
        """The RetrievalLoom scope that holds the capabilities."""
        return self._settings.scope

    async def retrieve(self, request: CandidateRetrievalRequest) -> list[Capability]:
        """Return at most `limit` of `candidates` that match `query`, best first.

        Equal scores are ordered by capability ID, so rankings do not depend on
        the order in which capabilities were indexed. A blank query, or one
        without usable words when nothing embeds it, returns the candidates in
        capability-ID order.

        Raises:
            ConfigurationError: If the engine rejects its configuration or
                components.
        """
        candidates = request.candidates
        if not candidates:
            return []
        by_id = {capability.capability_id: capability for capability in candidates}
        engine, indexed = await self._index(by_id)
        try:
            return await self._rank(engine, request, by_id, indexed)
        finally:
            self._leases -= 1
            if not self._leases:
                self._idle.set()

    async def _rank(
        self,
        engine: RetrievalEngine,
        request: CandidateRetrievalRequest,
        by_id: dict[str, Capability],
        indexed: int,
    ) -> list[Capability]:
        limit = request.limit
        query = request.query[: self._engine_config.retrieval.max_query_chars]
        if not query.strip() or (not self._embeds and not _query_tokens(query)):
            return heapq.nsmallest(limit, by_id.values(), key=lambda c: c.capability_id)
        top_k = min(
            max(limit, self._settings.fetch_limit),
            len(by_id),
            self._engine_config.retrieval.default_tenant_policy.max_top_k,
        )
        try:
            result = await engine.retrieve(
                RetrievalRequest(
                    query=query,
                    scope=self._settings.scope,
                    top_k=top_k,
                    filters=self._filter(by_id, indexed),
                    claims=self._settings.claims,
                    principal=self._settings.principal,
                    execution=self._settings.execution,
                )
            )
        except _CONFIGURATION_ERRORS as error:
            raise ConfigurationError(str(error)) from error
        # A durable store may hold documents of capabilities this retriever
        # never indexed; they are not candidates.
        scores: dict[str, float] = {}
        for evidence in result.evidence:
            keys = (self._keys.get(source.document_id, "") for source in evidence.sources)
            for key in filter(by_id.__contains__, keys):
                scores.setdefault(key, evidence.score)
        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        return [by_id[key] for key, _ in ranked[:limit]]

    async def close(self) -> None:
        """Close the engine; components given to the retriever stay open.

        Queries already running finish on the engine before it closes, and
        queries that arrive meanwhile wait for the close, then start a new engine.
        The engine closes once, in a task of its own: concurrent calls wait for
        the same close, and a call that is cancelled leaves it running. Its error
        is raised by the calls that waited for it or, if every one was cancelled,
        by the next call.

        Raises:
            Exception: The error of the engine close.
        """
        async with self._lock:
            engine, self._engine = self._engine, None
            if engine is not None:
                closing = asyncio.get_running_loop().create_task(
                    self._release(engine, self._closing),
                    name="mcp-capability-router:retriever:close",
                )
                closing.add_done_callback(consume_outcome)
                self._closing = closing
            closing = self._closing
        if closing is None:
            return
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            # A close that this call did not see finish stays for the next call.
            if closing.cancelled() and self._closing is closing:
                self._closing = None
            raise
        except BaseException:
            if self._closing is closing:
                self._closing = None
            raise
        if self._closing is closing:
            self._closing = None

    async def _release(self, engine: RetrievalEngine, previous: asyncio.Task[None] | None) -> None:
        """Close `engine` once its queries finish, with any unreported earlier close."""
        errors: list[BaseException] = []
        if previous is not None:
            await asyncio.wait((previous,))
            if not previous.cancelled() and (error := previous.exception()) is not None:
                errors.append(error)
        await self._idle.wait()
        self._tokenizer = _CapabilityTokenizer()
        for index in (
            self._texts,
            self._ids,
            self._keys,
            self._groups,
            self._groups_by_server,
            self._groups_by_type,
            self._sources,
            self._seen,
        ):
            index.clear()
        try:
            await engine.close()
        except Exception as error:
            errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            msg = "errors while closing the retriever"
            raise BaseExceptionGroup(msg, errors)

    async def forget(self, capability_ids: Collection[str]) -> None:
        """Delete removed capabilities from the index."""
        async with self._lock:
            engine = self._engine
            known = [key for key in capability_ids if key in self._texts]
            if engine is None or not known:
                return
            await self._delete(engine, known)

    def _filter(self, by_id: dict[str, Capability], indexed: int) -> FilterExpression | None:
        """Restrict a query to the candidates, with the smallest filter that does.

        The engine checks every value of a filter against each document it
        scores, so the filter names as few values as it can: the candidates,
        the indexed capabilities that are not candidates, or the candidates'
        servers and types and those of their indexed capabilities that are not
        candidates. `indexed` counts the candidates in the index: when it counts
        every indexed capability, the query needs no filter.
        """
        ids = self._ids
        if not self._private:
            return In(field="_id", values=tuple(map(_document_id, by_id)))
        if indexed == len(self._texts):
            return None
        # Some indexed capabilities are not candidates, so `excluded` is never empty.
        excluded = self._texts.keys() - by_id.keys()
        servers = {capability.server_id for capability in by_id.values()}
        types = {capability.type for capability in by_id.values()}
        groups = self._groups
        by_server, by_type = self._groups_by_server, self._groups_by_type
        clauses: list[FilterExpression] = []
        named = 0
        if len(servers) < len(by_server):
            clauses.append(In(field="server_id", values=tuple(sorted(servers))))
            named += len(servers)
        if len(types) < len(by_type):
            clauses.append(In(field="type", values=tuple(sorted(types))))
            named += len(types)
        if clauses:
            server_cost = sum(len(by_server.get(server_id, ())) for server_id in servers)
            type_cost = sum(len(by_type.get(kind, ())) for kind in types)
            selected = (
                (group for server_id in servers for group in by_server.get(server_id, ()))
                if server_cost <= type_cost
                else (group for kind in types for group in by_type.get(kind, ()))
            )
            others = [
                key
                for server_id, kind in selected
                if server_id in servers and kind in types
                for key in groups[(server_id, kind)]
                if key not in by_id
            ]
            if named + len(others) < min(len(excluded), len(by_id)):
                if others:
                    clauses.append(
                        Not(clause=In(field="_id", values=tuple(ids[key] for key in others)))
                    )
                return clauses[0] if len(clauses) == 1 else And(clauses=tuple(clauses))
        if len(excluded) < len(by_id):
            return Not(clause=In(field="_id", values=tuple(ids[key] for key in excluded)))
        return In(field="_id", values=tuple(ids.get(key) or _document_id(key) for key in by_id))

    async def _index(self, by_id: dict[str, Capability]) -> tuple[RetrievalEngine, int]:
        """Index the candidates that changed; return the engine and the indexed count."""
        async with self._lock:
            engine = await self._start()
            self._queries += 1
            query, sources, texts, seen = self._queries, self._sources, self._texts, self._seen
            changed: list[tuple[str, Capability, str]] = []
            for key, capability in by_id.items():
                if sources.get(key) is capability:
                    seen[key] = query
                    continue
                text = document_text(capability)
                if texts.get(key) == text:
                    sources[key] = capability
                    seen[key] = query
                else:
                    changed.append((key, capability, text))
            missing = 0
            if changed:
                await self._ingest(engine, changed)
                for key, _, _ in changed:
                    if key in texts:
                        seen[key] = query
                    else:
                        missing += 1
            await self._evict(engine)
            self._leases += 1
            self._idle.clear()
            return engine, len(by_id) - missing

    async def _start(self) -> RetrievalEngine:
        if self._engine is not None:
            return self._engine
        if self._closing is not None:
            # A new engine starts only once the previous one has closed.
            await asyncio.wait((self._closing,))
        settings = self._settings
        components = settings.components or Components()
        tokenizer = self._tokenizer if components.tokenizer is None else components.tokenizer
        embedding = components.embedding
        if settings.embedder is not None:
            probe = await settings.embedder.embed_query("capability")
            if not probe:
                msg = "the embedder returned an empty vector"
                raise ConfigurationError(msg)
            embedding = _EmbeddingModel(settings.embedder, len(probe))
        try:
            engine = RetrievalEngine(
                EngineSetup(
                    config=self._engine_config,
                    components=dataclasses.replace(
                        components, tokenizer=tokenizer, embedding=embedding
                    ),
                    resources=settings.resources or EngineResources(),
                    engine_id=settings.engine_id,
                )
            )
            try:
                await engine.initialize()
            except BaseException:
                await engine.close()
                raise
        except _CONFIGURATION_ERRORS as error:
            raise ConfigurationError(str(error)) from error
        self._engine = engine
        return engine

    async def _ingest(
        self, engine: RetrievalEngine, changed: list[tuple[str, Capability, str]]
    ) -> None:
        size = self._engine_config.ingestion.limits.max_documents_per_call
        for start in range(0, len(changed), size):
            batch = changed[start : start + size]
            for _, capability, text in batch:
                self._tokenizer.add(text, capability)
            documents = tuple(
                DocumentInput(
                    id=_document_id(key),
                    metadata={
                        "capability_id": key,
                        "server_id": capability.server_id,
                        "type": capability.type,
                    },
                    source=SourceDescriptor(
                        title=capability.title or capability.name,
                        uri=capability.uri if isinstance(capability, Resource) else None,
                    ),
                    representations=(TextRepresentation(text=text),),
                )
                for key, capability, text in batch
            )
            try:
                report = await engine.ingest(
                    IngestionRequest(
                        documents=documents,
                        scope=self._settings.scope,
                        principal=self._settings.principal,
                    )
                )
            except BaseException as error:
                for _, _, text in batch:
                    self._tokenizer.discard(text)
                if isinstance(error, _CONFIGURATION_ERRORS):
                    raise ConfigurationError(str(error)) from error
                raise
            indexed = {
                result.document_id for result in report.documents if result.outcome in _INDEXED
            }
            for key, indexed_capability, text in batch:
                if _document_id(key) not in indexed:
                    self._tokenizer.discard(text)
                    continue
                previous = self._texts.get(key)
                if previous is not None:
                    self._tokenizer.discard(previous)
                self._texts[key] = text
                self._sources[key] = indexed_capability
                document_id = _document_id(key)
                self._ids[key] = document_id
                self._keys[document_id] = key
                group = (indexed_capability.server_id, indexed_capability.type)
                members = self._groups.setdefault(group, set())
                if not members:
                    self._groups_by_server.setdefault(group[0], set()).add(group)
                    self._groups_by_type.setdefault(group[1], set()).add(group)
                members.add(key)

    async def _evict(self, engine: RetrievalEngine) -> None:
        overflow = len(self._texts) - self._settings.max_documents
        if overflow <= 0:
            return
        idle = [key for key, seen in self._seen.items() if seen < self._queries]
        stale = heapq.nsmallest(overflow, idle, key=self._seen.__getitem__)
        if stale:
            await self._delete(engine, stale)

    async def _delete(self, engine: RetrievalEngine, keys: Sequence[str]) -> None:
        await engine.delete(
            DeleteRequest(
                document_ids=tuple(map(_document_id, keys)),
                scope=self._settings.scope,
                principal=self._settings.principal,
            )
        )
        for key in keys:
            self._tokenizer.discard(self._texts.pop(key))
            source = self._sources.pop(key)
            self._seen.pop(key, None)
            del self._keys[self._ids.pop(key)]
            group = (source.server_id, source.type)
            indexed = self._groups[group]
            indexed.discard(key)
            if not indexed:
                del self._groups[group]
                for index, key in (
                    (self._groups_by_server, group[0]),
                    (self._groups_by_type, group[1]),
                ):
                    indexed_groups = index[key]
                    indexed_groups.remove(group)
                    if not indexed_groups:
                        del index[key]
