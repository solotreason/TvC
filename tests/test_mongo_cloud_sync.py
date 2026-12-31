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
    PAYLOAD_ENC_PREFIX,
    decrypt_mongo_uri,
    decrypt_payload_aes_gcm,
    encrypt_mongo_uri,
    encrypt_payload_aes_gcm,
    generate_mongo_key,
    generate_payload_key,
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

    def test_aes_gcm_payload_roundtrip_and_tamper(self):
        key_b64 = generate_payload_key()
        key = base64.b64decode(key_b64)
        self.assertEqual(len(key), 32)
        payload = {"archived_weeks": [{"week_end_date": "2026-12-19", "gross_pay": 987.65}]}
        blob = encrypt_payload_aes_gcm(payload, key)
        self.assertTrue(blob.startswith(PAYLOAD_ENC_PREFIX))
        self.assertEqual(decrypt_payload_aes_gcm(blob, key), payload)

        wrong_key = base64.b64decode(generate_payload_key())
        with self.assertRaises(Exception):
            decrypt_payload_aes_gcm(blob, wrong_key)

    def test_tvc_e2e_v1_known_answer_vector(self):
        """Pinned cross-platform KAT vector verifying Desktop <-> Android TVC_E2E_V1 compatibility."""
        kat_blob = (
            "TVC_E2E_V1:AQIDBAUGBwgJCgsMDQ4PEA==:ERITFBUWFxgZGhsc:"
            "V/02Uuz6SJ/Omay2kLUtMSi2f13YQW0OR9VWr11AqvyDSQ=="
        )
        self.assertEqual(decrypt_e2e(kat_blob, "TvC-CrossPlatform-KAT-2026"), "tvc-kat-payload-v1")

        # Tampering with 1 byte of the ciphertext/tag must fail closed
        parts = kat_blob[len(E2E_PREFIX):].split(":")
        ct_bytes = bytearray(base64.b64decode(parts[2]))
        ct_bytes[0] ^= 0xFF
        tampered = f"{E2E_PREFIX}{parts[0]}:{parts[1]}:{base64.b64encode(bytes(ct_bytes)).decode('ascii')}"
        with self.assertRaises(Exception):
            decrypt_e2e(tampered, "TvC-CrossPlatform-KAT-2026")

    def test_sync_cloud_archive_encrypts_vault_and_snapshots_and_upgrades_legacy_plaintext(self):
        from unittest.mock import patch
        import backend.mongo_vault as mv

        class FakeColl:
            def __init__(self, initial=None):
                self.docs = list(initial or [])

            def find_one(self, query):
                for d in self.docs:
                    if all(d.get(k) == v for k, v in query.items()):
                        return dict(d)
                return None

            def update_one(self, query, update, upsert=False):
                target = None
                for d in self.docs:
                    if all(d.get(k) == v for k, v in query.items()):
                        target = d
                        break
                if target is None and upsert:
                    target = dict(query)
                    self.docs.append(target)
                if target is not None:
                    for k, v in (update.get("$set") or {}).items():
                        target[k] = v
                    for k in (update.get("$unset") or {}).keys():
                        target.pop(k, None)

        # Start with a legacy plaintext document in archive_vault
        vault_coll = FakeColl([{
            "emp_id": "E100",
            "archived_weeks": [{"week_end_date": "2026-12-12", "gross_pay": 500.0}],
            "week_details": {},
            "audit_logs": [],
            "corrections": [],
            "paychecks": [],
        }])
        snaps_coll = FakeColl()
        fake_db = {mv.COLLECTION_NAME: vault_coll, mv.SNAPSHOTS_COLLECTION: snaps_coll}
        fake_client = {mv.DB_NAME: fake_db}

        key_b64 = generate_payload_key()
        with patch.dict(os.environ, {"MONGODB_ENCRYPTION_KEY": key_b64}), \
             patch.object(mv, "get_mongo_client", return_value=fake_client):
            res = mv.sync_cloud_archive(
                emp_id="E100",
                local_archived_weeks=[{"week_end_date": "2026-12-19", "gross_pay": 750.0}],
                local_week_details={},
                local_paychecks=[{
                    "statement_id": "chk_999",
                    "pay_date": "2026-12-19",
                    "gross_pay": 750.0,
                    "details": {"statement_image": "data:image/png;base64,AAAA"},
                }],
            )
            self.assertTrue(res["success"])
            # Merged legacy 2026-12-12 + new 2026-12-19
            self.assertEqual(len(res["archived_weeks"]), 2)

            # Stored vault doc must have encrypted_data and ZERO plaintext fields
            stored_vault = vault_coll.docs[0]
            self.assertTrue(stored_vault["encrypted_data"].startswith(PAYLOAD_ENC_PREFIX))
            self.assertNotIn("archived_weeks", stored_vault)
            self.assertNotIn("paychecks", stored_vault)

            # Stored snapshot doc must have encrypted_data and NO plaintext statement_image
            stored_snap = snaps_coll.docs[0]
            self.assertTrue(stored_snap["encrypted_data"].startswith(PAYLOAD_ENC_PREFIX))
            self.assertNotIn("statement_image", stored_snap)

            # fetch_cloud_archive transparently decrypts
            fetched = mv.fetch_cloud_archive("E100")
            self.assertIsNotNone(fetched)
            self.assertEqual(len(fetched["archived_weeks"]), 2)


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

    def test_health_endpoint_and_hardened_headers(self):
        client = TestClient(desktop_app)
        res = client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["db_ok"])
        self.assertTrue(body["vault_ok"])
        self.assertGreaterEqual(body["schema_version"], 1)
        self.assertEqual(res.headers.get("cross-origin-opener-policy"), "same-origin")
        self.assertEqual(res.headers.get("cross-origin-resource-policy"), "same-origin")
        self.assertEqual(res.headers.get("x-permitted-cross-domain-policies"), "none")
        self.assertIn("no-store", res.headers.get("cache-control", ""))

    def test_cross_device_vault_conflict_merge_preserves_both_sides(self):
        from backend.cloud_sync_client import _merge_vault_dicts

        local_v = {
            "emp_id": "1234567",
            "archived_weeks": [{"week_end_date": "2026-12-26", "gross_pay": 1100.0}],
            "week_details": {"2026-12-26": {"shifts": [{"date": "2026-12-22"}]}},
            "audit_logs": [{"week_end_date": "2026-12-26", "date": "2026-12-22", "field_name": "start_time", "old_value": "16:00", "new_value": "16:15"}],
            "corrections": [{"timestamp": "22 Dec 2026 21:00", "item": "Start Time", "old_val": "16:00", "new_val": "16:15", "edited_by": "Ali, Syed"}],
            "paychecks": [{"statement_id": "P1", "pay_date": "2026-12-24", "gross_pay": 1100.0, "details": {"has_snapshot": True}}],
        }
        remote_v = {
            "emp_id": "1234567",
            "archived_weeks": [{"week_end_date": "2026-12-19", "gross_pay": 980.0}],
            "week_details": {"2026-12-19": {"shifts": [{"date": "2026-12-15"}]}},
            "audit_logs": [{"week_end_date": "2026-12-19", "date": "2026-12-15", "field_name": "end_time", "old_value": "20:00", "new_value": "20:30"}],
            "corrections": [{"timestamp": "22 Dec 2026 21:00", "item": "Start Time", "old_val": "16:00", "new_val": "16:15", "edited_by": "more_vert"}],
            "paychecks": [{"statement_id": "P2", "pay_date": "2026-12-17", "gross_pay": 980.0, "details": {}}],
        }
        merged = _merge_vault_dicts(local_v, remote_v)
        self.assertEqual([w["week_end_date"] for w in merged["archived_weeks"]], ["2026-12-26", "2026-12-19"])
        self.assertEqual(len(merged["audit_logs"]), 2)
        self.assertEqual({p["statement_id"] for p in merged["paychecks"]}, {"P1", "P2"})
        # Named editor from local must win over stale 'more_vert' from remote
        self.assertEqual(merged["corrections"][0]["edited_by"], "Ali, Syed")

    def test_archive_vault_rolling_bak_recovery(self):
        import tempfile
        import backend.database as db

        with tempfile.TemporaryDirectory() as tmp:
            fake_archive = os.path.join(tmp, "timecard_archive.json")
            orig_archive = db.ARCHIVE_FILE
            try:
                db.ARCHIVE_FILE = fake_archive
                db._ARCHIVE_VAULT_CACHE["key"] = None
                db._ARCHIVE_VAULT_CACHE["data"] = None
                good_v1 = {"archived_weeks": [{"week_end_date": "2026-12-19"}], "week_details": {}, "audit_logs": [], "corrections": [], "paychecks": []}
                good_v2 = {"archived_weeks": [{"week_end_date": "2026-12-26"}], "week_details": {}, "audit_logs": [], "corrections": [], "paychecks": []}
                db._write_archive_vault_atomic(good_v1)
                db._write_archive_vault_atomic(good_v2)
                self.assertTrue(os.path.isfile(fake_archive + ".bak"))
                # Corrupt primary archive file and verify automatic recovery from .bak
                with open(fake_archive, "w", encoding="utf-8") as f:
                    f.write("{truncated-corrupt-json")
                db._ARCHIVE_VAULT_CACHE["key"] = None
                db._ARCHIVE_VAULT_CACHE["data"] = None
                recovered = db.load_archive_vault()
                self.assertEqual(recovered["archived_weeks"][0]["week_end_date"], "2026-12-19")
            finally:
                db.ARCHIVE_FILE = orig_archive
                db._ARCHIVE_VAULT_CACHE["key"] = None
                db._ARCHIVE_VAULT_CACHE["data"] = None


if __name__ == "__main__":
    unittest.main()
