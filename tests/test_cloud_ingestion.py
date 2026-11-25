import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import tiktoken

from nexo_cloud_rag.config import DIMENSION, PineconeConfig
from nexo_cloud_rag.ingestion import CORPUS, IngestionError, ingest_documents, prepare_corpus


ENCODING = tiktoken.Encoding(
    name="test-bytes",
    pat_str=r"(?s).",
    mergeable_ranks={bytes([value]): value for value in range(256)},
    special_tokens={},
)
VALUES = [0.1] * DIMENSION
NAMESPACE = "technical-knowledge"


class SimulatedIndex:
    def __init__(self):
        self.namespaces = {}
        self.events = []

    async def list(self, *, namespace):
        yield list(self.namespaces.get(namespace, {}))

    async def fetch(self, *, ids, namespace):
        records = self.namespaces.get(namespace, {})
        return SimpleNamespace(vectors={key: records[key] for key in ids if key in records})

    async def upsert(self, *, vectors, namespace):
        self.events.append(("upsert", namespace))
        records = self.namespaces.setdefault(namespace, {})
        for vector in vectors:
            records[vector["id"]] = SimpleNamespace(**vector)
        return SimpleNamespace(upserted_count=len(vectors))

    async def delete(self, *, ids, namespace):
        self.events.append(("delete", namespace))
        for key in ids:
            del self.namespaces[namespace][key]


class TestCloudIngestion(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.directory / "network.md"
        self.source.write_text("# DNS\nTest document.", encoding="utf-8")
        self.enterContext(patch("tiktoken.get_encoding", return_value=ENCODING))
        self.index = SimulatedIndex()
        self.factory = self.enterContext(patch("nexo_cloud_rag.ingestion.PineconeAsyncio", autospec=True))
        client = self.factory.return_value
        client.__aenter__.return_value = client
        client.IndexAsyncio.return_value.__aenter__.return_value = self.index
        self.describe_index = self.enterContext(
            patch("nexo_cloud_rag.ingestion.describe_ready_index", return_value=SimpleNamespace(host="test"))
        )
        self.config = PineconeConfig("test-secret", "test-index", NAMESPACE)
        self.embeddings = SimpleNamespace(
            aembed_documents=AsyncMock(side_effect=lambda texts: [VALUES for _ in texts])
        )

    async def ingest(self):
        return await ingest_documents(self.config, self.directory, embeddings=self.embeddings)

    def test_prepares_complete_metadata_and_preserves_ids(self):
        documents, empty, records = prepare_corpus(self.directory)
        key, metadata = next(iter(records.items()))
        self.assertEqual((documents, empty, len(records)), (1, 0, 1))
        self.assertEqual(metadata, {
            "id": key,
            "documento_id": metadata["documento_id"],
            "archivo": "network.md",
            "origen": "network.md",
            "indice": 0,
            "pagina": 0,
            "categoria": "redes",
            "text": "# DNS\nTest document.",
            "corpus": CORPUS,
            "embedding_model": "text-embedding-3-small",
        })
        self.assertRegex(key, r"^[a-f0-9]{64}$")
        self.source.write_text("Changed text.", encoding="utf-8")
        new_key, new_metadata = next(iter(prepare_corpus(self.directory)[2].items()))
        self.assertNotEqual(key, new_key)
        self.assertEqual(metadata["documento_id"], new_metadata["documento_id"])

    async def test_initial_ingestion_and_reingestion(self):
        first = await self.ingest()
        self.assertEqual((first.documents, first.generated, first.stored, first.namespace_total), (1, 1, 1, 1))
        self.embeddings.aembed_documents.assert_awaited_once()
        self.embeddings.aembed_documents.reset_mock()
        self.index.events.clear()
        second = await self.ingest()
        self.assertEqual((second.generated, second.unchanged, second.stored), (0, 1, 1))
        self.embeddings.aembed_documents.assert_not_awaited()
        self.assertEqual(self.index.events, [])

    async def test_rejects_wrong_dimensions_before_writing(self):
        self.embeddings.aembed_documents.side_effect = None
        self.embeddings.aembed_documents.return_value = [[0.1]]
        with self.assertRaisesRegex(IngestionError, "1536"):
            await self.ingest()
        self.assertEqual(self.index.events, [])

    async def test_updates_metadata_without_reembedding(self):
        await self.ingest()
        key, vector = next(iter(self.index.namespaces[NAMESPACE].items()))
        vector.metadata["categoria"] = "old label"
        self.embeddings.aembed_documents.reset_mock()
        result = await self.ingest()
        self.assertEqual((result.generated, result.metadata_updated), (0, 1))
        self.embeddings.aembed_documents.assert_not_awaited()
        self.assertEqual(self.index.namespaces[NAMESPACE][key].metadata["categoria"], "redes")
        self.assertEqual(self.index.namespaces[NAMESPACE][key].values, VALUES)

    async def test_removes_only_obsolete_records_owned_in_target_namespace(self):
        await self.ingest()
        namespace = self.index.namespaces[NAMESPACE]
        old_key, old_vector = next(iter(namespace.items()))
        self.index.namespaces["other"] = {old_key: old_vector}
        foreign = SimpleNamespace(id="foreign", values=VALUES, metadata={"text": "foreign"})
        namespace["foreign"] = foreign
        self.source.write_text("Replacement.", encoding="utf-8")
        self.index.events.clear()
        result = await self.ingest()
        self.assertEqual((result.generated, result.removed, result.stored, result.namespace_total), (1, 1, 1, 2))
        self.assertEqual(self.index.events, [("upsert", NAMESPACE), ("delete", NAMESPACE)])
        self.assertNotIn(old_key, namespace)
        self.assertIs(namespace["foreign"], foreign)
        self.assertIs(self.index.namespaces["other"][old_key], old_vector)

    async def test_refuses_to_overwrite_foreign_id(self):
        key = next(iter(prepare_corpus(self.directory)[2]))
        foreign = SimpleNamespace(id=key, values=VALUES, metadata={"text": "foreign"})
        self.index.namespaces[NAMESPACE] = {key: foreign}
        with self.assertRaises(IngestionError):
            await self.ingest()
        self.assertIs(self.index.namespaces[NAMESPACE][key], foreign)
        self.assertEqual(self.index.events, [])
        self.embeddings.aembed_documents.assert_not_awaited()

    async def test_preparation_failure_leaves_remote_index_untouched(self):
        self.source.write_bytes(b"\xff")
        with self.assertRaises(ValueError):
            await self.ingest()
        self.factory.assert_not_called()

    async def test_connection_failure_prevents_writes(self):
        self.describe_index.side_effect = ConnectionError("simulated")
        with self.assertRaises(ConnectionError):
            await self.ingest()
        self.assertEqual(self.index.events, [])
        self.embeddings.aembed_documents.assert_not_awaited()

    async def test_write_failure_preserves_obsolete_record(self):
        await self.ingest()
        key = next(iter(self.index.namespaces[NAMESPACE]))
        self.source.write_text("Replacement.", encoding="utf-8")
        with patch.object(self.index, "upsert", side_effect=ConnectionError("simulated")):
            with self.assertRaises(ConnectionError):
                await self.ingest()
        self.assertIn(key, self.index.namespaces[NAMESPACE])
        self.assertNotIn(("delete", NAMESPACE), self.index.events)

    async def test_verification_retries_delayed_visibility(self):
        fetch = self.index.fetch
        remaining = 1

        async def delayed_fetch(**kwargs):
            nonlocal remaining
            if self.index.events and remaining:
                remaining -= 1
                return SimpleNamespace(vectors={})
            return await fetch(**kwargs)

        with patch.object(self.index, "fetch", side_effect=delayed_fetch), patch(
            "nexo_cloud_rag.ingestion.POLL_INTERVAL", 0
        ):
            result = await self.ingest()
        self.assertEqual(remaining, 0)
        self.assertEqual(result.stored, 1)
