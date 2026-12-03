import json
import unittest
from unittest.mock import patch

from providers.openai_compatible import OpenAICompatibleProvider


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit):
        return json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "ok"}}]
        }).encode("utf-8")


class FakeOpener:
    def __init__(self):
        self.request = None
        self.timeout = None

    def open(self, request, timeout):
        self.request = request
        self.timeout = timeout
        return FakeResponse()


class OpenAICompatibleProviderTests(unittest.TestCase):
    def test_remote_provider_uses_validated_pinned_transport(self):
        opener = FakeOpener()
        config = {
            "base_url": "https://api.example.test/v1",
            "api_key": "secret-test-key",
        }
        with patch("server.validate_target", return_value=(None, "api.example.test", 443, "/v1")), patch(
            "server.OPENER", opener
        ):
            result = OpenAICompatibleProvider(config).chat(
                model="example-model",
                messages=[{"role": "user", "content": "hello"}],
            )
        self.assertEqual(result["content"], "ok")
        self.assertEqual(opener.request.full_url, "https://api.example.test/v1/chat/completions")
        self.assertEqual(opener.request.get_header("Authorization"), "Bearer secret-test-key")
        self.assertGreaterEqual(opener.timeout, 5)

    def test_loopback_http_provider_is_explicitly_local(self):
        opener = FakeOpener()
        config = {
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "local-key",
        }
        with patch("urllib.request.build_opener", return_value=opener):
            result = OpenAICompatibleProvider(config).chat(
                model="local-model",
                messages=[{"role": "user", "content": "hello"}],
            )
        self.assertEqual(result["content"], "ok")
        self.assertEqual(opener.request.full_url, "http://127.0.0.1:1234/v1/chat/completions")


if __name__ == "__main__":
    unittest.main()
