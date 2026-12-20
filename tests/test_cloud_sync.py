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


def _load_cloud_sync_module():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    mod_path = os.path.join(root, "cloud_sync", "main.py")
    spec = importlib.util.spec_from_file_location("cloud_sync_main", mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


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

    def test_unique_salt_and_iv_per_encryption(self):
        b1 = encrypt_e2e("same-plaintext", "pass-123")
        b2 = encrypt_e2e("same-plaintext", "pass-123")
        self.assertNotEqual(b1, b2)

    def test_wrong_passphrase_fails_closed(self):
        blob = encrypt_e2e("secret-paycheck-data", "right-passphrase")
        with self.assertRaises(Exception):
            decrypt_e2e(blob, "wrong-passphrase")

    def test_tampered_ciphertext_fails_closed(self):
        blob = encrypt_e2e("secret-paycheck-data", "right-passphrase")
        prefix_and_meta, ct_b64 = blob.rsplit(":", 1)
        ct_bytes = bytearray(base64.b64decode(ct_b64))
        ct_bytes[0] ^= 0xFF
        tampered = f"{prefix_and_meta}:{base64.b64encode(bytes(ct_bytes)).decode('ascii')}"
        with self.assertRaises(Exception):
            decrypt_e2e(tampered, "right-passphrase")

    def test_rejects_malformed_envelope(self):
        with self.assertRaises(ValueError):
            decrypt_e2e("PLAINTEXT_NOT_ENCRYPTED", "pass")
        with self.assertRaises(ValueError):
            decrypt_e2e("TVC_E2E_V1:onlyonepart", "pass")


class TestCloudSyncMicroservice(unittest.TestCase):
    def setUp(self):
        self._orig_token = os.environ.get("VAULT_SYNC_TOKEN")
        self._orig_mongo = os.environ.get("MONGODB_URI")
        os.environ.pop("MONGODB_URI", None)
        self.mod = _load_cloud_sync_module()
        self.client = TestClient(self.mod.app)

    def tearDown(self):
        if self._orig_token is None:
            os.environ.pop("VAULT_SYNC_TOKEN", None)
        else:
            os.environ["VAULT_SYNC_TOKEN"] = self._orig_token
        if self._orig_mongo is None:
            os.environ.pop("MONGODB_URI", None)
        else:
            os.environ["MONGODB_URI"] = self._orig_mongo

    def test_health_endpoint(self):
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertIn("ok", res.json())

    def test_bearer_auth_enforcement(self):
        os.environ.pop("VAULT_SYNC_TOKEN", None)
        res_unconf = self.client.get("/api/v1/vault")
        self.assertEqual(res_unconf.status_code, 503)

        os.environ["VAULT_SYNC_TOKEN"] = "super-secret-token-xyz"
        res_missing = self.client.get("/api/v1/vault")
        self.assertEqual(res_missing.status_code, 401)

        res_wrong = self.client.get("/api/v1/vault", headers={"Authorization": "Bearer wrong-token"})
        self.assertEqual(res_wrong.status_code, 403)

    def test_rejects_plaintext_and_invalid_statement_ids(self):
        os.environ["VAULT_SYNC_TOKEN"] = "super-secret-token-xyz"
        headers = {"Authorization": "Bearer super-secret-token-xyz"}

        res_plain = self.client.put(
            "/api/v1/vault",
            headers=headers,
            json={"ciphertext": "not-encrypted-plaintext-payload-1234567890"},
        )
        self.assertEqual(res_plain.status_code, 400)

        res_bad_id = self.client.get("/api/v1/snapshots/bad$id!", headers=headers)
        self.assertEqual(res_bad_id.status_code, 400)

        res_bad_snap = self.client.put(
            "/api/v1/snapshots/chk_12345",
            headers=headers,
            json={"ciphertext": "plaintext-snapshot-should-be-rejected-12345"},
        )
        self.assertEqual(res_bad_snap.status_code, 400)


class TestDesktopCloudSyncRoute(unittest.TestCase):
    def test_desktop_status_endpoint(self):
        client = TestClient(desktop_app)
        res = client.get("/api/cloud-sync/status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("configured", data)
        self.assertIsInstance(data["configured"], bool)


if __name__ == "__main__":
    unittest.main()
