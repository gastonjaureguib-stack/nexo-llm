import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ServerDisconnectedError
from pinecone.exceptions import NotFoundException, PineconeApiException

from inicializar_pinecone import main
from nexo_cloud_rag.config import ConfigurationError, PineconeConfig, load_config
from nexo_cloud_rag.vectorstore import IncompatibleIndexError, initialize_index


ENVIRONMENT = {
    "PINECONE_API_KEY": "test-secret",
    "INDEX_NAME": "nexo-test",
    "PINECONE_NAMESPACE": "technical-knowledge",
}


class TestConfiguration(unittest.TestCase):
    def test_loads_env_file_and_preserves_process_override(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"INDEX_NAME": "override"}, clear=True
        ):
            path = Path(directory) / ".env"
            path.write_text(
                "\n".join(f"{key}={value}" for key, value in ENVIRONMENT.items()),
                encoding="utf-8",
            )
            config = load_config(path)

        self.assertEqual(config.index_name, "override")
        self.assertEqual(config.namespace, "technical-knowledge")
        self.assertEqual(config.api_key, "test-secret")
        self.assertNotIn("test-secret", repr(config))

    def test_rejects_missing_or_blank_values(self):
        for name in ENVIRONMENT:
            with self.subTest(name=name), patch.dict(
                os.environ, {**ENVIRONMENT, name: " "}, clear=True
            ), patch("nexo_cloud_rag.config.load_dotenv"):
                with self.assertRaisesRegex(ConfigurationError, name):
                    load_config()

    def test_rejects_invalid_names(self):
        for name, value in (("INDEX_NAME", "Bad_index"), ("PINECONE_NAMESPACE", "bad\nname")):
            with self.subTest(name=name), patch.dict(
                os.environ, {**ENVIRONMENT, name: value}, clear=True
            ), patch("nexo_cloud_rag.config.load_dotenv"):
                with self.assertRaisesRegex(ConfigurationError, name):
                    load_config()


class TestInitializeIndexCLI(unittest.TestCase):
    def test_disconnection_returns_safe_error_without_traceback(self):
        config = PineconeConfig("test-secret", "nexo-test", "technical-knowledge")
        stdout, stderr = StringIO(), StringIO()
        with (
            patch("inicializar_pinecone.load_config", return_value=config),
            patch("nexo_cloud_rag.vectorstore.PineconeAsyncio", autospec=True) as factory,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            client = factory.return_value.__aenter__.return_value
            client.describe_index.side_effect = ServerDisconnectedError("private response: test-secret")
            self.assertEqual(main(), 1)

        self.assertEqual(stdout.getvalue(), "No se pudo conectar con Pinecone (ServerDisconnectedError).\n")
        self.assertEqual(stderr.getvalue(), "")
        factory.return_value.__aexit__.assert_awaited_once()


def index_description(*, ready=True, **overrides):
    description = {
        "dimension": 1536,
        "metric": "cosine",
        "vector_type": "dense",
        "spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}},
        **overrides,
    }
    return SimpleNamespace(status=SimpleNamespace(ready=ready), to_dict=lambda: description)


class TestInitializeIndex(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = PineconeConfig("test-secret", "nexo-test", "technical-knowledge")
        self.factory = self.enterContext(patch("nexo_cloud_rag.vectorstore.PineconeAsyncio", autospec=True))
        self.client = self.factory.return_value.__aenter__.return_value

    async def test_creates_missing_index_and_polls_until_ready(self):
        ready = index_description()
        self.client.describe_index.side_effect = [NotFoundException(status=404), ready]
        self.client.create_index.return_value = index_description(ready=False)
        with patch("nexo_cloud_rag.vectorstore.POLL_INTERVAL", 0):
            result, created = await initialize_index(self.config)
        self.assertIs(result, ready)
        self.assertTrue(created)
        self.factory.assert_called_once_with(api_key="test-secret")
        self.client.create_index.assert_awaited_once()
        args = self.client.create_index.await_args.kwargs
        self.assertEqual(args["name"], "nexo-test")
        self.assertEqual(args["dimension"], 1536)
        self.assertEqual(args["metric"], "cosine")
        self.assertEqual(args["vector_type"], "dense")
        self.assertEqual(args["spec"].cloud, "aws")
        self.assertEqual(args["spec"].region, "us-east-1")
        self.assertEqual(self.client.describe_index.await_count, 2)

    async def test_reuses_compatible_index(self):
        self.client.describe_index.return_value = index_description()
        result, created = await initialize_index(self.config)
        self.assertTrue(result.status.ready)
        self.assertFalse(created)
        self.client.create_index.assert_not_awaited()

    async def test_rejects_incompatible_existing_index(self):
        for key, value in (
            ("dimension", 1024),
            ("metric", "dotproduct"),
            ("spec", {"pod": {}}),
            ("spec", {"serverless": {"cloud": "aws", "region": "us-west-2"}}),
        ):
            with self.subTest(key=key, value=value):
                self.client.describe_index.return_value = index_description(**{key: value})
                with self.assertRaises(IncompatibleIndexError):
                    await initialize_index(self.config)
        self.client.create_index.assert_not_awaited()
        self.client.delete_index.assert_not_awaited()

    async def test_reuses_index_created_concurrently(self):
        ready = index_description()
        self.client.describe_index.side_effect = [NotFoundException(status=404), ready]
        self.client.create_index.side_effect = PineconeApiException(status=409)
        self.assertEqual(await initialize_index(self.config), (ready, False))

    async def test_does_not_create_after_authentication_error(self):
        self.client.describe_index.side_effect = PineconeApiException(status=401)
        with self.assertRaises(PineconeApiException):
            await initialize_index(self.config)
        self.client.create_index.assert_not_awaited()

    async def test_limits_wait_for_existing_index(self):
        self.client.describe_index.return_value = index_description(ready=False)
        with self.assertRaises(TimeoutError):
            await initialize_index(self.config, timeout=0.01)
        self.client.create_index.assert_not_awaited()
        self.factory.return_value.__aexit__.assert_awaited_once()
