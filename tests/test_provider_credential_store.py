import json
import os
import tempfile
import unittest
from pathlib import Path

from providers.credential_store import (
    CredentialStoreError,
    ProviderCredentialStore,
)


class FakeProtector:
    def protect(self, value: bytes) -> bytes:
        return b"test-encrypted:" + value[::-1]

    def unprotect(self, value: bytes) -> bytes:
        prefix = b"test-encrypted:"
        if not value.startswith(prefix):
            raise ValueError("bad ciphertext")
        return value[len(prefix):][::-1]


class ProviderCredentialStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "providers.json"
        self.store = ProviderCredentialStore(self.path, protector=FakeProtector())

    def tearDown(self):
        self.temp.cleanup()

    def provider(self):
        return {
            "id": "custom-openai",
            "name": "My Provider",
            "baseUrl": "https://api.example.test/v1",
            "defaultModel": "example-model",
            "apiKey": "super-secret-provider-key",
            "customHeader": "X-Provider-Token",
            "customHeaderValue": "another-secret",
        }

    def test_round_trip_encrypts_secrets_and_lists_public_metadata(self):
        public = self.store.save(self.provider())
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("super-secret-provider-key", raw)
        self.assertNotIn("another-secret", raw)
        self.assertTrue(public["has_api_key"])
        self.assertEqual(public["storage"], "windows-dpapi")

        loaded = self.store.get("custom-openai")
        self.assertEqual(loaded["api_key"], "super-secret-provider-key")
        self.assertEqual(loaded["custom_header_value"], "another-secret")
        self.assertEqual(self.store.list()[0]["id"], "custom-openai")

    def test_delete_removes_provider(self):
        self.store.save(self.provider())
        self.assertTrue(self.store.delete("custom-openai"))
        self.assertFalse(self.store.delete("custom-openai"))
        self.assertEqual(self.store.list(), [])

    def test_rejects_remote_http_provider(self):
        data = self.provider()
        data["baseUrl"] = "http://api.example.test/v1"
        with self.assertRaises(ValueError):
            self.store.save(data)

    def test_allows_local_http_provider(self):
        data = self.provider()
        data["baseUrl"] = "http://127.0.0.1:1234/v1"
        self.store.save(data)
        self.assertEqual(self.store.get("custom-openai")["base_url"], data["baseUrl"])

    def test_rejects_missing_api_key(self):
        data = self.provider()
        data["apiKey"] = ""
        with self.assertRaises(ValueError):
            self.store.save(data)


    @unittest.skipUnless(os.name == "nt", "Windows DPAPI integration test")
    def test_real_windows_dpapi_round_trip(self):
        store = ProviderCredentialStore(self.path)
        public = store.save(self.provider())
        self.assertEqual(public["storage"], "windows-dpapi")
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("super-secret-provider-key", raw)
        loaded = store.get("custom-openai")
        self.assertEqual(loaded["api_key"], "super-secret-provider-key")

    def test_missing_provider_fails_closed(self):
        with self.assertRaises(CredentialStoreError):
            self.store.get("missing")


if __name__ == "__main__":
    unittest.main()
