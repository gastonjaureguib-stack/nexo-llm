import argparse
import asyncio
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import aiosqlite
from dotenv import load_dotenv
from langchain_core.documents import Document
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from openai import AsyncOpenAI

from nexo_agent.graph import build_graph
from nexo_agent.tools import build_tools
from nexo_agent.tracing import ExecutionTrace, run_turn
from nexo_cloud_rag.config import ENV_FILE, load_config
from nexo_cloud_rag.ingestion import prepare_corpus
from nexo_cloud_rag.rag_system import RAGSystem
from nexo_rag.config import DEFAULT_CHAT_MODEL

LOCAL = Path(__file__).resolve().parent / ".nexo_agent"
THREAD_PATTERN = re.compile(r"[a-zA-Z0-9_-]{1,80}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Agente de soporte técnico de Nexo Intelligence.")
    parser.add_argument("pregunta", nargs="?")
    parser.add_argument("--thread-id", default=uuid4().hex)
    parser.add_argument("--db", type=Path, default=Path("memoria.sqlite3"),
                        help="Ruta relativa al directorio local .nexo_agent.")
    parser.add_argument("--trace", action="store_true", help="Guardar eventos JSON de cada consulta.")
    args = parser.parse_args()
    if not THREAD_PATTERN.fullmatch(args.thread_id):
        parser.error("thread-id debe tener entre 1 y 80 letras ASCII, números, guiones o guiones bajos.")
    root = LOCAL.resolve()
    if root != LOCAL or args.db.is_absolute():
        parser.error("--db debe estar dentro del directorio local .nexo_agent.")
    args.db = (root / args.db).resolve()
    if not args.db.is_relative_to(root) or args.db.suffix != ".sqlite3":
        parser.error("--db debe identificar un archivo .sqlite3 dentro de .nexo_agent.")
    return args


async def run(args: argparse.Namespace) -> None:
    load_dotenv(ENV_FILE)
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        raise ValueError("Falta OPENAI_API_KEY")
    secrets = tuple(os.getenv(name, "") for name in (
        "OPENAI_API_KEY", "PINECONE_API_KEY", "ANTHROPIC_API_KEY", "LANGSMITH_API_KEY",
    ))
    _, _, corpus = await asyncio.to_thread(prepare_corpus)
    args.db.parent.mkdir(parents=True, exist_ok=True)

    async with AsyncExitStack() as stack:
        rag: RAGSystem | None = None
        rag_lock = asyncio.Lock()

        async def search(query: str) -> list[Document]:
            nonlocal rag
            async with rag_lock:
                if rag is None:
                    rag = await stack.enter_async_context(RAGSystem.open(load_config()))
            return await rag.retrieve(query)

        client = await stack.enter_async_context(AsyncOpenAI(api_key=key, timeout=35, max_retries=0))
        model = ChatOpenAI(
            api_key=key, async_client=client.chat.completions, root_async_client=client,
            model=os.getenv("OPENAI_MODEL") or DEFAULT_CHAT_MODEL, use_responses_api=False,
            max_tokens=1200, timeout=35, max_retries=0,
        )
        connection = await stack.enter_async_context(aiosqlite.connect(args.db))
        saver = AsyncSqliteSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=()))
        graph = build_graph(model, build_tools(search, corpus), saver)
        print(f"Sesión {args.thread_id}", flush=True)
        while True:
            try:
                question = args.pregunta if args.pregunta is not None else await asyncio.to_thread(input, "Vos> ")
            except EOFError:
                return
            question = question.strip()
            if question.lower() == "salir":
                return
            if 0 < len(question) <= 3000:
                trace = ExecutionTrace(args.thread_id, question, secrets)
                try:
                    answer = await run_turn(graph, question, args.thread_id, trace)
                    print(f"Nexo> {trace.clean(answer)}")
                finally:
                    if args.trace:
                        path = trace.write(LOCAL / "traces")
                        print(f"Traza guardada en {path.relative_to(LOCAL.parent)}")
            else:
                print("La consulta debe tener entre 1 y 3000 caracteres.")
            if args.pregunta is not None:
                return


def main() -> int:
    args = parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"No se pudo ejecutar el agente ({type(error).__name__}). Revisá variables de entorno y conectividad.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
