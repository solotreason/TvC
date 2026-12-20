import base64
import json
import unittest

from fastapi.testclient import TestClient

from backend.app import app as desktop_app
from backend.github_vault_sync import (
    E2E_PREFIX,
    IV_BYTES,
    SALT_BYTES,
    decrypt_e2e,
    encrypt_e2e,
    is_valid_github_repo,
)


class TestGithubVaultE2ECrypto(unittest.TestCase):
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

    def test_repo_validation(self):
        self.assertTrue(is_valid_github_repo("solotreason/TvC-Vault"))
        self.assertTrue(is_valid_github_repo("user_1/repo.name"))
        self.assertFalse(is_valid_github_repo(""))
        self.assertFalse(is_valid_github_repo("https://github.com/solotreason/TvC-Vault"))
        self.assertFalse(is_valid_github_repo("owner/repo/extra"))
        self.assertFalse(is_valid_github_repo("owner/repo?foo=bar"))


class TestGithubVaultApiRoute(unittest.TestCase):
    def test_status_endpoint(self):
        client = TestClient(desktop_app)
        res = client.get("/api/github-vault/status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("configured", data)
        self.assertIsInstance(data["configured"], bool)


if __name__ == "__main__":
    unittest.main()
