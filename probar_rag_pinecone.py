import argparse
import asyncio
import json

from langchain_core.callbacks import AsyncCallbackHandler

from nexo_cloud_rag.config import ConfigurationError, load_config
from nexo_cloud_rag.rag_system import RAGSystem
from nexo_cloud_rag.retriever import HYBRID_TAG, LEXICAL_TAG, SEMANTIC_TAG, TOP_K
from nexo_cloud_rag.vectorstore import IncompatibleIndexError


class Diagnostics(AsyncCallbackHandler):
    def __init__(self):
        self.rankings = {}
        self.chat_calls = 0
        self.chat_replies = []

    async def on_retriever_end(self, documents, *, tags=None, **kwargs):
        for tag, label in (
            (SEMANTIC_TAG, "pinecone"),
            (LEXICAL_TAG, "bm25"),
            (HYBRID_TAG, "ensemble"),
        ):
            if tag in (tags or ()):
                ranked = documents[:TOP_K] if tag == HYBRID_TAG else documents
                self.rankings[label] = [
                    {"id": doc.metadata["id"], "origen": doc.metadata["origen"], "indice": doc.metadata["indice"]}
                    for doc in ranked
                ]
                break

    async def on_chat_model_start(self, serialized, messages, **kwargs):
        self.chat_calls += 1

    async def on_llm_end(self, response, **kwargs):
        for batch in response.generations:
            for generation in batch:
                metadata = generation.message.response_metadata
                self.chat_replies.append({
                    "modelo": metadata.get("model_name"),
                    "fin": metadata.get("finish_reason"),
                })


async def show_response(system: RAGSystem, question: str, diagnostics: bool) -> None:
    if diagnostics:
        trace = Diagnostics()
        result = await system.respond(question, config={"callbacks": [trace]})
        print(json.dumps({
            "pregunta": question,
            "rankings": trace.rankings,
            "invocaciones_chat": trace.chat_calls,
            "respuestas_chat": trace.chat_replies,
            **result.model_dump(),
        }, ensure_ascii=False), flush=True)
        return

    result = await system.respond(question)
    print(result.respuesta)
    for reference in result.referencias:
        print(f"- {reference}")


async def run(questions: list[str], diagnostics: bool) -> None:
    async with RAGSystem.open(load_config()) as system:
        if questions:
            for question in questions:
                await show_response(system, question, diagnostics)
            return

        print("Nexo Intelligence. Escribí salir para finalizar.")
        while True:
            try:
                question = input("Pregunta: ").strip()
            except EOFError:
                return
            if question.lower() == "salir":
                return
            if not question:
                print("La consulta no puede estar vacía.")
                continue
            try:
                await show_response(system, question, diagnostics)
            except Exception as error:
                print(f"No se pudo procesar la consulta ({type(error).__name__}).")


def main() -> int:
    parser = argparse.ArgumentParser(description="Consultas con el RAG híbrido de Nexo Intelligence.")
    parser.add_argument("--diagnostico", action="store_true", help="Muestra los rankings y las invocaciones al chat.")
    parser.add_argument("preguntas", nargs="*", help="Consultas a ejecutar. Si se omiten, abre el modo interactivo.")
    args = parser.parse_args()
    try:
        asyncio.run(run(args.preguntas, args.diagnostico))
    except KeyboardInterrupt:
        return 130
    except (ConfigurationError, IncompatibleIndexError) as error:
        print(error)
        return 1
    except Exception as error:
        print(f"No se pudo ejecutar el RAG híbrido ({type(error).__name__}).")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
