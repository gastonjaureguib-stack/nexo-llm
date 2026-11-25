import asyncio

from aiohttp import ServerDisconnectedError
from pinecone.exceptions import PineconeApiException, PineconeException

from nexo_cloud_rag.config import EMBEDDING_MODEL, ConfigurationError, load_config
from nexo_cloud_rag.vectorstore import IncompatibleIndexError, initialize_index


def main() -> int:
    try:
        config = load_config()
        index, created = asyncio.run(initialize_index(config))
    except (ConfigurationError, IncompatibleIndexError) as error:
        print(error)
        return 1
    except TimeoutError:
        print("Se agotó el tiempo de espera de Pinecone. Volvé a ejecutar para revisar el estado.")
        return 1
    except PineconeApiException as error:
        status = error.status
        if status == 401:
            print("Pinecone rechazó la autenticación (HTTP 401). Revisá PINECONE_API_KEY.")
        elif status in (400, 402, 403, 422):
            print(
                f"Pinecone rechazó la operación (HTTP {status}). "
                "Revisá los permisos, los límites y la disponibilidad de AWS us-east-1 en el plan."
            )
        else:
            print(f"Pinecone devolvió un error (HTTP {status}).")
        return 1
    except (PineconeException, OSError, ServerDisconnectedError) as error:
        print(f"No se pudo conectar con Pinecone ({type(error).__name__}).")
        return 1

    description = index.to_dict()
    deployment = description["spec"]["serverless"]
    action = "creado" if created else "reutilizado"
    print(f"Índice {config.index_name} {action} y listo.")
    print(
        f"Serverless | {deployment['cloud']} {deployment['region']} | "
        f"{description['dimension']} dimensiones | métrica {description['metric']}"
    )
    print(f"Namespace configurado: {config.namespace} | Embeddings previstos: {EMBEDDING_MODEL}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
