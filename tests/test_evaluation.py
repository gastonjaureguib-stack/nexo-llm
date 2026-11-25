import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

from nexo_cloud_rag.evaluation import (
    EvaluationRow,
    GoldenQuestion,
    RetrievalScore,
    evaluate,
    load_golden_set,
    precision_at_k,
    recall_at_k,
    score_documents,
    summarize,
)
from nexo_cloud_rag.rag_system import RAGSystem
from nexo_cloud_rag.retriever import LEXICAL_TAG, SEMANTIC_TAG

SOURCE = "a" * 64
OTHER_SOURCE = "b" * 64
RELEVANT = "c" * 64
SECOND = "d" * 64


def question() -> GoldenQuestion:
    return GoldenQuestion(
        id="dns",
        pregunta="DNS?",
        documento_id_esperado=SOURCE,
        fragmentos_relevantes=[RELEVANT, SECOND],
        justificacion="The two passages address DNS.",
    )


def document(identifier: str, source: str) -> Document:
    return Document(page_content="passage", metadata={"id": identifier, "documento_id": source})


class TestMetrics(unittest.TestCase):
    def test_perfect_recovery(self):
        ids = [str(i) for i in range(5)]
        self.assertEqual(precision_at_k(ids, ids), 1)
        self.assertEqual(recall_at_k(ids, ids), 1)

    def test_partial_and_cutoff(self):
        self.assertEqual(precision_at_k(["a", "x", "b"], ["a", "b"], k=2), 0.5)
        self.assertEqual(recall_at_k(["a", "x", "b"], ["a", "b"], k=2), 0.5)

    def test_empty_results_and_relevance(self):
        for retrieved, relevant in (([], ["a"]), (["x"], ["a"]), (["a"], []), ([], [])):
            with self.subTest(retrieved=retrieved, relevant=relevant):
                self.assertEqual(precision_at_k(retrieved, relevant), 0)
                self.assertEqual(recall_at_k(retrieved, relevant), 0)

    def test_duplicates_without_backfill_and_short_lists(self):
        self.assertEqual(precision_at_k(["a", "a", "b"], ["a", "a", "b"], k=2), 0.5)
        self.assertEqual(recall_at_k(["a", "a", "b"], ["a", "a", "b"], k=2), 0.5)
        self.assertEqual(precision_at_k(["a"], ["a"]), 0.2)
        self.assertEqual(recall_at_k(["a"], ["a"]), 1)

    def test_invalid_k(self):
        for metric in (precision_at_k, recall_at_k):
            with self.assertRaises(ValueError):
                metric([], [], k=0)

    def test_source_hit_is_independent_of_fragment_hit(self):
        same_source = document("unannotated", SOURCE)
        other_source = document("unrelated", OTHER_SOURCE)
        self.assertEqual(score_documents(question(), [same_source]), RetrievalScore(0, 0, True))
        self.assertEqual(score_documents(question(), [other_source, same_source], k=1), RetrievalScore(0, 0, False))

    def test_macro_averages_per_strategy(self):
        case = question()
        rows = [
            EvaluationRow(case, "hibrido", [], RetrievalScore(0.2, 1.0, True)),
            EvaluationRow(case, "hibrido", [], RetrievalScore(0, 0, False)),
            EvaluationRow(case, "bm25", [], RetrievalScore(0.4, 1.0, True)),
        ]
        results = summarize(rows)
        hybrid = results["hibrido"]
        self.assertEqual((hybrid.precision, hybrid.recall, hybrid.document_hits, hybrid.questions), (0.1, 0.5, 1, 2))
        self.assertEqual(hybrid.document_hit_rate, 0.5)
        self.assertEqual(results["bm25"].precision, 0.4)


class TestGoldenSet(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "golden_set.json"
        self.corpus = {
            RELEVANT: {"documento_id": SOURCE},
            SECOND: {"documento_id": SOURCE},
            OTHER_SOURCE: {"documento_id": OTHER_SOURCE},
        }
        self.records = [
            {**question().model_dump(), "id": str(i), "pregunta": f"Question {i}?"}
            for i in range(5)
        ]

    def load(self):
        self.path.write_text(json.dumps(self.records), encoding="utf-8")
        return load_golden_set(self.path, self.corpus)

    def test_accepts_five_annotations(self):
        self.assertEqual(len(self.load()), 5)

    def test_rejects_duplicate_questions_and_fragments(self):
        self.records[0]["id"] = self.records[1]["id"]
        with self.assertRaises(ValueError):
            self.load()
        self.records[0]["id"] = "0"
        self.records[0]["fragmentos_relevantes"] = [RELEVANT, RELEVANT]
        with self.assertRaises(ValueError):
            self.load()

    def test_rejects_missing_ids_and_wrong_source(self):
        self.records[0]["fragmentos_relevantes"] = ["e" * 64]
        with self.assertRaisesRegex(ValueError, "Fragmento anotado"):
            self.load()
        self.records[0]["fragmentos_relevantes"] = [RELEVANT]
        self.records[0]["documento_id_esperado"] = OTHER_SOURCE
        with self.assertRaisesRegex(ValueError, "carece"):
            self.load()
        self.records[0]["documento_id_esperado"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "Documento esperado"):
            self.load()


class SimulatedRetriever(BaseRetriever):
    documents: list[Document]
    calls: int = 0

    def _get_relevant_documents(self, query, *, run_manager):
        self.calls += 1
        return self.documents


class TestEvaluation(unittest.IsolatedAsyncioTestCase):
    async def test_uses_same_branch_rankings_and_never_calls_chat(self):
        a = document(RELEVANT, SOURCE)
        b = document(SECOND, SOURCE)
        pinecone = SimulatedRetriever(documents=[a], tags=[SEMANTIC_TAG])
        bm25 = SimulatedRetriever(documents=[b], tags=[LEXICAL_TAG])
        model = SimpleNamespace(ainvoke=AsyncMock(side_effect=AssertionError("Unexpected chat call")))
        rows = await evaluate(RAGSystem(pinecone, bm25, model=model), [question()])
        self.assertEqual([row.strategy for row in rows], ["pinecone", "bm25", "hibrido"])
        self.assertEqual([row.score.recall for row in rows], [0.5, 0.5, 1.0])
        self.assertEqual(rows[-1].documents, [a, b])
        self.assertEqual((pinecone.calls, bm25.calls), (1, 1))
        model.ainvoke.assert_not_awaited()
