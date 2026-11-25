from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Annotated

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.documents import Document
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, field_validator

from .ingestion import Metadata
from .rag_system import RAGSystem
from .retriever import LEXICAL_TAG, SEMANTIC_TAG, TOP_K

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
STRATEGIES = ("pinecone", "bm25", "hibrido")


class GoldenSetError(ValueError):
    pass


class GoldenQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: NonEmpty
    pregunta: NonEmpty
    documento_id_esperado: Sha256
    fragmentos_relevantes: list[Sha256] = Field(min_length=1)
    justificacion: NonEmpty

    @field_validator("fragmentos_relevantes")
    @classmethod
    def unique_fragments(cls, ids: list[str]) -> list[str]:
        if len(ids) != len(set(ids)):
            raise ValueError("Los IDs relevantes deben ser únicos.")
        return ids


def load_golden_set(path: Path, corpus: dict[str, Metadata]) -> list[GoldenQuestion]:
    questions = TypeAdapter(list[GoldenQuestion]).validate_json(path.read_bytes())
    if len(questions) != 5 or len({question.id for question in questions}) != 5:
        raise GoldenSetError("El Golden Set requiere cinco preguntas con IDs únicos.")
    if len({question.pregunta.casefold() for question in questions}) != 5:
        raise GoldenSetError("El Golden Set requiere cinco preguntas distintas.")

    document_ids = {record["documento_id"] for record in corpus.values()}
    for question in questions:
        if question.documento_id_esperado not in document_ids:
            raise GoldenSetError(f"Documento esperado ausente del corpus en {question.id}.")
        if not set(question.fragmentos_relevantes) <= corpus.keys():
            raise GoldenSetError(f"Fragmento anotado ausente del corpus en {question.id}.")
        if not any(
            corpus[identifier]["documento_id"] == question.documento_id_esperado
            for identifier in question.fragmentos_relevantes
        ):
            raise GoldenSetError(f"El documento esperado carece de fragmentos anotados en {question.id}.")
    return questions


def precision_at_k(retrieved: Sequence[str], relevant: Iterable[str], k: int = TOP_K) -> float:
    if k <= 0:
        raise ValueError("k debe ser positivo.")
    return len(set(retrieved[:k]).intersection(relevant)) / k


def recall_at_k(retrieved: Sequence[str], relevant: Iterable[str], k: int = TOP_K) -> float:
    if k <= 0:
        raise ValueError("k debe ser positivo.")
    relevant_ids = set(relevant)
    return len(set(retrieved[:k]) & relevant_ids) / len(relevant_ids) if relevant_ids else 0.0


@dataclass(frozen=True)
class RetrievalScore:
    precision: float
    recall: float
    document_hit: bool


@dataclass(frozen=True)
class EvaluationRow:
    question: GoldenQuestion
    strategy: str
    documents: list[Document]
    score: RetrievalScore


@dataclass(frozen=True)
class EvaluationSummary:
    precision: float
    recall: float
    document_hits: int
    questions: int

    @property
    def document_hit_rate(self) -> float:
        return self.document_hits / self.questions


def score_documents(question: GoldenQuestion, documents: list[Document], k: int = TOP_K) -> RetrievalScore:
    top = documents[:k]
    ids = [document.metadata["id"] for document in top]
    return RetrievalScore(
        precision_at_k(ids, question.fragmentos_relevantes, k),
        recall_at_k(ids, question.fragmentos_relevantes, k),
        any(doc.metadata["documento_id"] == question.documento_id_esperado for doc in top),
    )


def summarize(rows: Sequence[EvaluationRow]) -> dict[str, EvaluationSummary]:
    summaries = {}
    for strategy in STRATEGIES:
        scores = [row.score for row in rows if row.strategy == strategy]
        if scores:
            summaries[strategy] = EvaluationSummary(
                mean(score.precision for score in scores),
                mean(score.recall for score in scores),
                sum(score.document_hit for score in scores),
                len(scores),
            )
    return summaries


class BranchRankings(AsyncCallbackHandler):
    def __init__(self):
        self.rankings: dict[str, list[Document]] = {}

    async def on_retriever_end(self, documents, *, tags=None, **kwargs):
        for tag, strategy in ((SEMANTIC_TAG, "pinecone"), (LEXICAL_TAG, "bm25")):
            if tag in (tags or ()):
                self.rankings[strategy] = documents[:TOP_K]


async def evaluate(system: RAGSystem, questions: Sequence[GoldenQuestion]) -> list[EvaluationRow]:
    rows = []
    for question in questions:
        trace = BranchRankings()
        hybrid = await system.retrieve(question.pregunta, config={"callbacks": [trace]})
        if not {"pinecone", "bm25"} <= trace.rankings.keys():
            raise RuntimeError("No se registraron los dos rankings usados en la fusión.")
        rankings = {**trace.rankings, "hibrido": hybrid}
        for strategy in STRATEGIES:
            documents = rankings[strategy]
            rows.append(EvaluationRow(question, strategy, documents, score_documents(question, documents)))
    return rows
