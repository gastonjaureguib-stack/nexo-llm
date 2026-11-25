import asyncio

from nexo_cloud_rag.config import DIMENSION, ConfigurationError, load_config
from nexo_cloud_rag.ingestion import IngestionError, ingest_documents
from nexo_cloud_rag.vectorstore import IncompatibleIndexError


def main() -> int:
    try:
        config = load_config()
        result = asyncio.run(ingest_documents(config))
    except (ConfigurationError, IncompatibleIndexError, IngestionError) as error:
        print(f"Ingesta fallida. {error}")
        return 1
    except Exception as error:
        print(
            f"Ingesta fallida ({type(error).__name__}). "
            "Revisá el corpus, la conectividad y los permisos de Pinecone y OpenAI."
        )
        return 1

    print(f"Índice: {config.index_name} | Namespace: {config.namespace} | Dimensiones: {DIMENSION}")
    print(f"Documentos procesados: {result.documents}")
    print(f"Documentos vacíos omitidos: {result.empty_documents}")
    print(f"Embeddings generados: {result.generated}")
    print(f"Fragmentos con metadatos actualizados: {result.metadata_updated}")
    print(f"Fragmentos sin cambios: {result.unchanged}")
    print(f"Fragmentos obsoletos eliminados: {result.removed}")
    print(f"Fragmentos del corpus verificados: {result.stored}")
    print(f"Vectores visibles en el namespace: {result.namespace_total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
