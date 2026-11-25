import re
import unicodedata

from langchain_community.retrievers.bm25 import BM25Retriever
from langchain_core.documents import Document
from langchain_core.vectorstores import VectorStoreRetriever
from langchain_pinecone import PineconeVectorStore

from .config import PineconeConfig
from .ingestion import CORPUS, Metadata

CANDIDATES = 5
TOP_K = 5
SEMANTIC_TAG = "pinecone-semantico"
LEXICAL_TAG = "bm25-lexico"
HYBRID_TAG = "ensemble-hibrido"
TECHNICAL_WORDS = re.compile(r"[^\W_]+", re.UNICODE)


def normalize_terms(text: str) -> list[str]:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    normalized = "".join(char for char in decomposed if not unicodedata.combining(char))
    return TECHNICAL_WORDS.findall(normalized)


def create_lexical_retriever(records: dict[str, Metadata]) -> BM25Retriever:
    documents = [
        Document(
            id=identifier,
            page_content=record["text"],
            metadata={key: value for key, value in record.items() if key != "text"},
        )
        for identifier, record in records.items()
    ]
    if not documents:
        raise ValueError("El corpus está vacío. BM25 requiere al menos un fragmento.")
    return BM25Retriever.from_documents(
        documents, k=CANDIDATES, preprocess_func=normalize_terms, tags=[LEXICAL_TAG]
    )


def create_semantic_retriever(store: PineconeVectorStore, config: PineconeConfig) -> VectorStoreRetriever:
    return store.as_retriever(
        search_type="similarity",
        search_kwargs={
            "k": CANDIDATES,
            "namespace": config.namespace,
            "filter": {"corpus": {"$eq": CORPUS}},
        },
        tags=[SEMANTIC_TAG],
    )
