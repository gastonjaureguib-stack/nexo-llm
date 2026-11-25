import asyncio
from pathlib import Path

from pydantic import ValidationError

from nexo_cloud_rag.config import ConfigurationError, load_config
from nexo_cloud_rag.evaluation import GoldenSetError, evaluate, load_golden_set, summarize
from nexo_cloud_rag.ingestion import prepare_corpus
from nexo_cloud_rag.rag_system import RAGSystem
from nexo_cloud_rag.vectorstore import IncompatibleIndexError

GOLDEN_SET = Path(__file__).resolve().parent / "evaluation" / "golden_set.json"


async def run() -> None:
    _, _, corpus = await asyncio.to_thread(prepare_corpus)
    questions = load_golden_set(GOLDEN_SET, corpus)
    config = load_config()
    async with RAGSystem.open(config) as system:
        rows = await evaluate(system, questions)

    expected_sources = {record["documento_id"]: record["origen"] for record in corpus.values()}
    for question in questions:
        print(f"\n[{question.id}] {question.pregunta}")
        print(f"Documento esperado: {expected_sources[question.documento_id_esperado]} ({question.documento_id_esperado})")
        for identifier in question.fragmentos_relevantes:
            record = corpus[identifier]
            print(f"  Relevante: {record['origen']} #{record['indice']} | {identifier}")
        for row in rows:
            if row.question.id != question.id:
                continue
            score = row.score
            print(
                f"  {row.strategy} | Precision@5={score.precision:.2f} | "
                f"Recall@5={score.recall:.2f} | Documento: {'sí' if score.document_hit else 'no'}"
            )
            for rank, document in enumerate(row.documents, 1):
                metadata = document.metadata
                print(f"    {rank}. {metadata['origen']} #{int(metadata['indice'])} | {metadata['id']}")

    print("\nPromedios (evaluación principal: híbrido)")
    summaries = summarize(rows)
    for strategy in ("hibrido", "pinecone", "bm25"):
        result = summaries[strategy]
        print(
            f"{strategy} | Precision@5={result.precision:.2f} | Recall@5={result.recall:.2f} | "
            f"Documento={result.document_hits}/{result.questions} ({result.document_hit_rate:.0%})"
        )


def main() -> int:
    try:
        asyncio.run(run())
    except ValidationError as error:
        for item in error.errors(include_input=False, include_url=False, include_context=False):
            print(f"Golden Set inválido en {item['loc']}: {item['type']}.")
        return 1
    except (ConfigurationError, GoldenSetError, IncompatibleIndexError) as error:
        print(error)
        return 1
    except Exception as error:
        print(f"Evaluación fallida ({type(error).__name__}).")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
