import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_classic.retrievers import EnsembleRetriever
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.documents import Document
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.retrievers import BaseRetriever
from langchain_pinecone import PineconeVectorStore

from nexo_cloud_rag.config import PineconeConfig
from nexo_cloud_rag.ingestion import CORPUS
from nexo_cloud_rag.rag_system import RAGSystem
from nexo_cloud_rag.retriever import create_lexical_retriever, create_semantic_retriever, normalize_terms
from nexo_rag.schemas import RAGResponse


def document(identifier: str, text: str = "") -> Document:
    return Document(
        id=identifier,
        page_content=text or f"Text for {identifier}.",
        metadata={
            "id": identifier,
            "origen": f"{identifier}.md",
            "pagina": 0,
            "indice": 0,
            "corpus": CORPUS,
        },
    )


class SimulatedRetriever(BaseRetriever):
    documents: list[Document]
    calls: int = 0
    failure: bool = False

    def _get_relevant_documents(self, query, *, run_manager):
        raise AssertionError("The async retrieval path was expected")

    async def _aget_relevant_documents(self, query, *, run_manager):
        self.calls += 1
        if self.failure:
            raise ConnectionError("simulated failure")
        return self.documents


class TestHybridRetriever(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.semantic = SimulatedRetriever(documents=[document(key) for key in "abcde"])
        self.lexical = SimulatedRetriever(documents=[document(key) for key in "cbfgh"])
        self.system = RAGSystem(self.semantic, self.lexical)

    async def test_rejects_invalid_queries_without_retrieval(self):
        for query in ("", " \t", None):
            with self.subTest(query=query), self.assertRaises(ValueError):
                await self.system.retrieve(query)
        with self.assertRaises(ValueError):
            await self.system.respond(" ")
        self.assertEqual((self.semantic.calls, self.lexical.calls), (0, 0))

    def test_normalizes_accents_and_preserves_acronyms(self):
        self.assertEqual(
            normalize_terms("Diagnóstico: DNS/DHCP; MFA, SSD y HDD."),
            ["diagnostico", "dns", "dhcp", "mfa", "ssd", "y", "hdd"],
        )

    async def test_bm25_ranks_technical_terms_and_preserves_metadata(self):
        originals = [
            document("network", "Configuración DNS y DHCP."),
            document("security", "Autenticación multifactor MFA."),
            document("storage", "Diagnóstico de SSD y HDD."),
            document("server", "Disponibilidad del servidor."),
            document("monitor", "Monitorización de métricas."),
            document("incident", "Escalamiento de incidentes."),
        ]
        records = {doc.id: {**doc.metadata, "text": doc.page_content} for doc in originals}
        lexical = create_lexical_retriever(records)
        for query, expected in (("mfa", "security"), ("dNs DHCP!", "network"), ("ssd/hdd", "storage")):
            results = await lexical.ainvoke(query)
            self.assertEqual(len(results), 5)
            original = next(doc for doc in originals if doc.id == expected)
            self.assertEqual(results[0], original)

    async def test_semantic_uses_namespace_filter_and_reconstructs_documents(self):
        config = PineconeConfig("test-key", "test-index", "technical-knowledge")
        value = [0.1] * 1536
        model = SimpleNamespace(aembed_query=AsyncMock(return_value=value))
        source = document("network", "DNS")
        index = SimpleNamespace(query=AsyncMock(return_value={
            "matches": [{"id": source.id, "score": 0.99, "metadata": {**source.metadata, "text": source.page_content}}]
        }))

        @asynccontextmanager
        async def index_context():
            yield index

        store = PineconeVectorStore(
            host="https://example.invalid", pinecone_api_key="test-key", embedding=model,
        )
        with patch.object(store, "_async_index_context", index_context):
            results = await create_semantic_retriever(store, config).ainvoke("DNS")
        self.assertEqual(results, [source])
        model.aembed_query.assert_awaited_once_with("DNS")
        index.query.assert_awaited_once_with(
            vector=value, top_k=5, include_metadata=True, namespace=config.namespace,
            filter={"corpus": {"$eq": CORPUS}},
        )

    async def test_ensemble_fuses_deduplicates_and_limits_in_rank_order(self):
        self.assertIsInstance(self.system.ensemble, EnsembleRetriever)
        self.assertEqual(self.system.ensemble.weights, [0.5, 0.5])
        self.assertEqual(self.system.ensemble.id_key, "id")
        self.lexical.documents[0] = document("c", "Alternative text with the same ID.")
        results = await self.system.retrieve(" consulta ")
        self.assertEqual([doc.id for doc in results], ["c", "b", "a", "f", "d"])
        self.assertEqual(len({doc.id for doc in results}), 5)
        self.assertEqual(results[0], self.semantic.documents[2])

    async def test_reuses_async_retrievers_for_consecutive_queries(self):
        first = await self.system.retrieve("primera")
        second = await self.system.retrieve("segunda")
        self.assertEqual(first, second)
        self.assertEqual((self.semantic.calls, self.lexical.calls), (2, 2))
        self.assertIs(self.system.ensemble.retrievers[0], self.semantic)
        self.assertIs(self.system.ensemble.retrievers[1], self.lexical)

    async def test_generation_reuses_existing_chain_and_retrieves_once_during_retry(self):
        class Trace(AsyncCallbackHandler):
            calls = 0

            async def on_chat_model_start(self, serialized, messages, **kwargs):
                self.calls += 1

        trace = Trace()
        valid = json.dumps({"respuesta": "Evidence.", "referencias": ["c.md"]})
        model = FakeListChatModel(responses=["invalid", valid])
        system = RAGSystem(self.semantic, self.lexical, model=model)
        response = await system.respond("consulta", config={"callbacks": [trace]})
        self.assertIsInstance(response, RAGResponse)
        self.assertEqual(response.referencias, ["c.md"])
        self.assertEqual(trace.calls, 2)
        self.assertEqual((self.semantic.calls, self.lexical.calls), (1, 1))

    async def test_generation_preserves_abstention_without_context(self):
        empty = SimulatedRetriever(documents=[])
        model = SimpleNamespace(ainvoke=AsyncMock())
        system = RAGSystem(empty, empty, model=model)
        result = await system.respond("consulta")
        self.assertEqual(result.model_dump(), {"respuesta": "No lo sé", "referencias": []})
        model.ainvoke.assert_not_awaited()

    async def test_retrieval_errors_propagate_to_both_entry_points(self):
        self.semantic.failure = True
        model = SimpleNamespace(ainvoke=AsyncMock())
        system = RAGSystem(self.semantic, self.lexical, model=model)
        with self.assertRaisesRegex(ConnectionError, "simulated"):
            await system.retrieve("consulta")
        with self.assertRaisesRegex(ConnectionError, "simulated"):
            await system.respond("consulta")
        model.ainvoke.assert_not_awaited()

    async def test_open_keeps_pinecone_session_and_bm25_alive_until_exit(self):
        from pinecone import PineconeAsyncio

        config = PineconeConfig("test-key", "test-index", "technical-knowledge")
        source = document("network", "DNS")
        records = {source.id: {**source.metadata, "text": source.page_content}}
        client = PineconeAsyncio(api_key=config.api_key)
        index = client.IndexAsyncio(host="https://example.invalid")
        model = SimpleNamespace(aembed_query=AsyncMock(return_value=[0.1] * 1536))
        session_open = True
        close_index_session = index._api_client.close

        async def query(**kwargs):
            self.assertTrue(session_open)
            return {"matches": [
                {"id": source.id, "score": 1.0, "metadata": dict(records[source.id])}
            ]}

        async def close():
            nonlocal session_open
            await close_index_session()
            session_open = False

        with (
            patch("nexo_cloud_rag.rag_system.PineconeAsyncio", return_value=client),
            patch.object(client, "IndexAsyncio", return_value=index),
            patch.object(index, "query", side_effect=query),
            patch.object(index._api_client, "close", side_effect=close) as close_session,
            patch("nexo_cloud_rag.rag_system.describe_ready_index", return_value=SimpleNamespace(host="test")),
            patch("nexo_cloud_rag.rag_system.crear_embeddings", return_value=model),
            patch("nexo_cloud_rag.rag_system.prepare_corpus", return_value=(1, 0, records)) as prepare,
        ):
            async with RAGSystem.open(config) as system:
                self.assertEqual(await system.retrieve("DNS"), [source])
                self.assertEqual(await system.retrieve("dns"), [source])
                close_session.assert_not_awaited()
            close_session.assert_awaited_once()
            prepare.assert_called_once()
