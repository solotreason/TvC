import base64
import importlib.util
import json
import os
import unittest

from fastapi.testclient import TestClient

from backend.app import app as desktop_app
from backend.cloud_sync_client import (
    E2E_PREFIX,
    IV_BYTES,
    SALT_BYTES,
    decrypt_e2e,
    encrypt_e2e,
)
from backend.mongo_vault import (
    decrypt_mongo_uri,
    encrypt_mongo_uri,
    generate_mongo_key,
)


def _load_vercel_api_module():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    mod_path = os.path.join(root, "vercel_api", "api", "index.py")
    spec = importlib.util.spec_from_file_location("vercel_api_index", mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestMongoUriEncryption(unittest.TestCase):
    def test_fernet_uri_roundtrip(self):
        key = generate_mongo_key()
        uri = "mongodb+srv://user:pass@cluster0.example.mongodb.net/?retryWrites=true&w=majority"
        enc = encrypt_mongo_uri(uri, key)
        self.assertNotIn("user:pass", enc)
        self.assertEqual(decrypt_mongo_uri(enc, key), uri)

    def test_wrong_key_fails_closed(self):
        k1 = generate_mongo_key()
        k2 = generate_mongo_key()
        enc = encrypt_mongo_uri("mongodb+srv://secret@host", k1)
        with self.assertRaises(Exception):
            decrypt_mongo_uri(enc, k2)


class TestE2ECrypto(unittest.TestCase):
    def test_encrypt_decrypt_roundtrip(self):
        payload = json.dumps({"emp_id": "1234567", "paychecks": [{"net_pay": 1234.56, "note": "café ✓"}]})
        blob = encrypt_e2e(payload, "correct-horse-battery-staple")
        self.assertTrue(blob.startswith(E2E_PREFIX))
        parts = blob[len(E2E_PREFIX):].split(":")
        self.assertEqual(len(parts), 3)
        self.assertEqual(len(base64.b64decode(parts[0])), SALT_BYTES)
        self.assertEqual(len(base64.b64decode(parts[1])), IV_BYTES)
        self.assertEqual(decrypt_e2e(blob, "correct-horse-battery-staple"), payload)

    def test_wrong_passphrase_and_tamper_fail_closed(self):
        blob = encrypt_e2e("secret-paycheck-data", "right-passphrase")
        with self.assertRaises(Exception):
            decrypt_e2e(blob, "wrong-passphrase")
        prefix_and_meta, ct_b64 = blob.rsplit(":", 1)
        ct_bytes = bytearray(base64.b64decode(ct_b64))
        ct_bytes[0] ^= 0xFF
        tampered = f"{prefix_and_meta}:{base64.b64encode(bytes(ct_bytes)).decode('ascii')}"
        with self.assertRaises(Exception):
            decrypt_e2e(tampered, "right-passphrase")


class TestVercelApiMicroservice(unittest.TestCase):
    def setUp(self):
        self._orig_token = os.environ.get("VAULT_SYNC_TOKEN")
        self._orig_mongo = os.environ.get("MONGODB_URI")
        self._orig_enc = os.environ.get("MONGODB_URI_ENC")
        os.environ.pop("MONGODB_URI", None)
        os.environ.pop("MONGODB_URI_ENC", None)
        self.mod = _load_vercel_api_module()
        self.client = TestClient(self.mod.app)

    def tearDown(self):
        for k, v in (
            ("VAULT_SYNC_TOKEN", self._orig_token),
            ("MONGODB_URI", self._orig_mongo),
            ("MONGODB_URI_ENC", self._orig_enc),
        ):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_health_and_bearer_auth(self):
        self.assertEqual(self.client.get("/health").status_code, 200)

        os.environ.pop("VAULT_SYNC_TOKEN", None)
        self.assertEqual(self.client.get("/api/v1/vault").status_code, 503)

        os.environ["VAULT_SYNC_TOKEN"] = "test-sync-token-123"
        self.assertEqual(self.client.get("/api/v1/vault").status_code, 401)
        self.assertEqual(
            self.client.get("/api/v1/vault", headers={"Authorization": "Bearer wrong"}).status_code,
            403,
        )

    def test_rejects_plaintext_and_bad_statement_id(self):
        os.environ["VAULT_SYNC_TOKEN"] = "test-sync-token-123"
        headers = {"Authorization": "Bearer test-sync-token-123"}
        self.assertEqual(
            self.client.put(
                "/api/v1/vault",
                headers=headers,
                json={"ciphertext": "plaintext-not-allowed-12345678901234567890"},
            ).status_code,
            400,
        )
        self.assertEqual(self.client.get("/api/v1/snapshots/bad$id!", headers=headers).status_code, 400)


class TestDesktopCloudSyncRoute(unittest.TestCase):
    def test_desktop_status_endpoint(self):
        client = TestClient(desktop_app)
        res = client.get("/api/cloud-sync/status")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertIn("configured", body)
        self.assertNotIn("url", body)
        self.assertNotIn("token", body)
        self.assertNotIn("passphrase", body)


if __name__ == "__main__":
    unittest.main()
