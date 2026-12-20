"""
MongoDB Cloud Vault Client for Timecard Tracker.
Provides seamless cloud sync for multi-user historical timecard archives,
ensuring past months and years are permanently preserved across phone switches (Android <-> iPhone).
"""
import base64
import json
import os
import re
import threading
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

_client = None
_client_lock = threading.Lock()


def _sanitize_error(err: Any) -> str:
    """Redacts any embedded MongoDB credentials from error messages."""
    return re.sub(r"(mongodb(?:\+srv)?://)[^@\s]+@", r"\1***@", str(err))

def _load_env_file():
    root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_file = os.path.join(root_dir, ".env")
    if os.path.exists(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'").strip('"')
                        if k and k not in os.environ:
                            os.environ[k] = v
        except Exception:
            pass

_load_env_file()

DB_NAME = os.environ.get("MONGODB_DB_NAME", "timecard_tracker")
COLLECTION_NAME = "archive_vault"
SNAPSHOTS_COLLECTION = "paycheck_snapshots"
PAYLOAD_ENC_PREFIX = "TVC_GCM_V1:"
_GCM_NONCE_BYTES = 12


def generate_payload_key() -> str:
    """Generates a new 32-byte base64 AES-256-GCM key for MONGODB_ENCRYPTION_KEY."""
    return base64.b64encode(os.urandom(32)).decode("ascii")


def resolve_payload_key() -> Optional[bytes]:
    """Resolves the 32-byte AES-256-GCM key from MONGODB_ENCRYPTION_KEY if configured."""
    _load_env_file()
    raw = (os.environ.get("MONGODB_ENCRYPTION_KEY") or "").strip()
    if not raw:
        return None
    try:
        key = base64.b64decode(raw)
        if len(key) != 32:
            print("[MongoDB] MONGODB_ENCRYPTION_KEY must decode to exactly 32 bytes")
            return None
        return key
    except Exception:
        print("[MongoDB] Invalid base64 in MONGODB_ENCRYPTION_KEY")
        return None


def encrypt_payload_aes_gcm(obj: Any, key: bytes) -> str:
    """Encrypts a JSON-serializable object into TVC_GCM_V1:<nonce_b64>:<ct_b64> using AES-256-GCM."""
    if not key or len(key) != 32:
        raise ValueError("AES-256-GCM requires a 32-byte key")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(_GCM_NONCE_BYTES)
    plaintext = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    ct = AESGCM(key).encrypt(nonce, plaintext, None)
    return (
        PAYLOAD_ENC_PREFIX
        + base64.b64encode(nonce).decode("ascii")
        + ":"
        + base64.b64encode(ct).decode("ascii")
    )


def decrypt_payload_aes_gcm(blob: str, key: bytes) -> Any:
    """Decrypts a TVC_GCM_V1:<nonce_b64>:<ct_b64> blob back into the original Python object."""
    if not blob or not blob.startswith(PAYLOAD_ENC_PREFIX):
        raise ValueError("Invalid AES-GCM payload format")
    if not key or len(key) != 32:
        raise ValueError("AES-256-GCM requires a 32-byte key")
    parts = blob[len(PAYLOAD_ENC_PREFIX):].split(":")
    if len(parts) != 2:
        raise ValueError("Malformed AES-GCM payload envelope")
    nonce = base64.b64decode(parts[0])
    ct = base64.b64decode(parts[1])
    if len(nonce) != _GCM_NONCE_BYTES or len(ct) < 17:
        raise ValueError("Invalid AES-GCM nonce or ciphertext length")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    pt = AESGCM(key).decrypt(nonce, ct, None)
    return json.loads(pt.decode("utf-8"))


def _unpack_archive_doc(doc: Dict[str, Any], payload_key: Optional[bytes]) -> Dict[str, Any]:
    """Unpacks either an AES-GCM encrypted archive doc or a legacy plaintext doc."""
    if not isinstance(doc, dict):
        return {}
    enc_blob = doc.get("encrypted_data")
    if isinstance(enc_blob, str) and enc_blob.startswith(PAYLOAD_ENC_PREFIX):
        if not payload_key:
            raise ValueError("Encrypted MongoDB vault found but MONGODB_ENCRYPTION_KEY is not set")
        unpacked = decrypt_payload_aes_gcm(enc_blob, payload_key)
        if isinstance(unpacked, dict):
            unpacked.setdefault("emp_id", doc.get("emp_id"))
            if doc.get("last_synced_at"):
                unpacked.setdefault("last_synced_at", doc.get("last_synced_at"))
            return unpacked
        return {}
    return doc


def generate_mongo_key() -> str:
    """Generates a new URL-safe base64 Fernet encryption key for MONGODB_URI_ENC."""
    from cryptography.fernet import Fernet
    return Fernet.generate_key().decode("ascii")


def encrypt_mongo_uri(uri: str, key: str) -> str:
    """Encrypts a MongoDB connection URI using Fernet (AES-128-CBC + HMAC-SHA256)."""
    if not uri or not key:
        raise ValueError("Both URI and key are required")
    from cryptography.fernet import Fernet
    return Fernet(key.encode("ascii")).encrypt(uri.encode("utf-8")).decode("ascii")


def decrypt_mongo_uri(enc_uri: str, key: str) -> str:
    """Decrypts MONGODB_URI_ENC using MONGODB_KEY."""
    if not enc_uri or not key:
        raise ValueError("Both encrypted URI and key are required")
    from cryptography.fernet import Fernet
    return Fernet(key.encode("ascii")).decrypt(enc_uri.encode("ascii")).decode("utf-8")


def resolve_mongo_uri() -> str:
    """
    Resolves the MongoDB URI in memory.
    Prefers Fernet-encrypted MONGODB_URI_ENC + MONGODB_KEY from .env / OS environment;
    falls back to plaintext MONGODB_URI only if MONGODB_URI_ENC is not configured.
    """
    _load_env_file()
    enc_uri = (os.environ.get("MONGODB_URI_ENC") or "").strip()
    key = (os.environ.get("MONGODB_KEY") or "").strip()
    if enc_uri and key:
        try:
            return decrypt_mongo_uri(enc_uri, key).strip()
        except Exception as e:
            print(f"[MongoDB] Could not decrypt MONGODB_URI_ENC: {type(e).__name__}")
            return ""
    return (os.environ.get("MONGODB_URI") or "").strip()


def get_mongo_client():
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is not None:
            return _client
        try:
            uri = resolve_mongo_uri()
            if not uri:
                return None
            from pymongo import MongoClient
            _client = MongoClient(
                uri,
                serverSelectionTimeoutMS=4000,
                maxPoolSize=10,
                minPoolSize=1,
                maxIdleTimeMS=30000
            )
            # Ensure O(1) unique indexes
            try:
                db_name = os.environ.get("MONGODB_DB_NAME", DB_NAME)
                _client[db_name][COLLECTION_NAME].create_index("emp_id", unique=True)
                _client[db_name][SNAPSHOTS_COLLECTION].create_index(
                    [("emp_id", 1), ("statement_id", 1)], unique=True
                )
            except Exception:
                pass
            return _client
        except Exception as e:
            print(f"[MongoDB] Could not initialize client: {_sanitize_error(e)}")
            return None


def sync_cloud_archive(
    emp_id: str,
    local_archived_weeks: List[Dict[str, Any]],
    local_week_details: Dict[str, Any],
    local_audit_logs: Optional[List[Dict[str, Any]]] = None,
    local_corrections: Optional[List[Dict[str, Any]]] = None,
    local_paychecks: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Bi-directionally merges local archived weeks, punch audits, corrections, and paychecks
    with MongoDB cloud collection for `emp_id`.
    Returns the combined, deduplicated records.
    """
    if not emp_id:
        emp_id = "default_user"

    client = get_mongo_client()
    if client is None:
        return {
            "success": False,
            "error": "MongoDB client unavailable",
            "archived_weeks": local_archived_weeks,
            "week_details": local_week_details,
            "audit_logs": local_audit_logs or [],
            "corrections": local_corrections or [],
            "paychecks": local_paychecks or [],
        }

    try:
        db_name = os.environ.get("MONGODB_DB_NAME", DB_NAME)
        db = client[db_name]
        coll = db[COLLECTION_NAME]

        # 1. Fetch existing cloud record for this employee (supports encrypted & legacy plaintext docs)
        payload_key = resolve_payload_key()
        raw_doc = coll.find_one({"emp_id": emp_id}) or {}
        doc = _unpack_archive_doc(raw_doc, payload_key)
        cloud_weeks = doc.get("archived_weeks", [])
        cloud_details = doc.get("week_details", {})
        cloud_audits = doc.get("audit_logs", [])
        cloud_corrs = doc.get("corrections", [])
        cloud_paychecks = doc.get("paychecks", [])

        # 2. Merge weeks (deduplicate by week_end_date)
        merged_weeks_map: Dict[str, Dict[str, Any]] = {}
        for w in cloud_weeks:
            if isinstance(w, dict) and w.get("week_end_date"):
                merged_weeks_map[w["week_end_date"]] = w

        for w in local_archived_weeks:
            if isinstance(w, dict) and w.get("week_end_date"):
                merged_weeks_map[w["week_end_date"]] = w

        sorted_weeks = sorted(merged_weeks_map.values(), key=lambda x: x.get("week_end_date", ""), reverse=True)

        merged_details = dict(cloud_details) if isinstance(cloud_details, dict) else {}
        if isinstance(local_week_details, dict):
            merged_details.update(local_week_details)

        # 3. Merge punch audits (deduplicate by week_end_date + date + field_name + old_value + new_value)
        audit_keys = set()
        merged_audits: List[Dict[str, Any]] = []

        for a in (local_audit_logs or []) + cloud_audits:
            if not isinstance(a, dict):
                continue
            k = f"{a.get('week_end_date')}|{a.get('date')}|{a.get('field_name')}|{a.get('old_value')}|{a.get('new_value')}"
            if k not in audit_keys:
                audit_keys.add(k)
                merged_audits.append(a)

        merged_audits.sort(key=lambda x: str(x.get("detected_at") or x.get("date") or ""), reverse=True)

        # 4. Merge corrections (deduplicate by timestamp + item + old_val + new_val)
        corr_keys = set()
        merged_corrs: List[Dict[str, Any]] = []

        for c in (local_corrections or []) + cloud_corrs:
            if not isinstance(c, dict):
                continue
            k = f"{c.get('timestamp')}|{c.get('item')}|{c.get('old_val')}|{c.get('new_val')}"
            if k not in corr_keys:
                corr_keys.add(k)
                merged_corrs.append(c)

        merged_corrs.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)

        # 4b. Merge paychecks (deduplicate by statement_id, preferring richer breakdown data)
        paycheck_map: Dict[str, Dict[str, Any]] = {}
        for p in cloud_paychecks + (local_paychecks or []):
            if not isinstance(p, dict) or not p.get("statement_id"):
                continue
            sid = str(p["statement_id"])
            prev = paycheck_map.get(sid)
            if not prev:
                paycheck_map[sid] = dict(p)
            else:
                merged_p = dict(prev)
                for k, v in p.items():
                    if k == "details" and isinstance(v, dict):
                        det = dict(merged_p.get("details") or {})
                        for dk, dv in v.items():
                            if dv or dk not in det:
                                det[dk] = dv
                        merged_p["details"] = det
                    elif isinstance(v, (int, float)):
                        if abs(float(v)) > 0.0001 or not merged_p.get(k):
                            merged_p[k] = v
                    elif v:
                        merged_p[k] = v
                paycheck_map[sid] = merged_p

        merged_paychecks = sorted(
            paycheck_map.values(),
            key=lambda x: (str(x.get("pay_date") or ""), str(x.get("statement_id") or "")),
            reverse=True,
        )

        # 4c. Store heavy per-check PDF snapshots in dedicated paycheck_snapshots collection (encrypted when key is set)
        snaps_coll = db[SNAPSHOTS_COLLECTION]
        compact_paychecks: List[Dict[str, Any]] = []
        now_iso = datetime.now(timezone.utc).isoformat()
        for p in merged_paychecks:
            pc = dict(p)
            sid = str(pc.get("statement_id") or "").strip()
            det = dict(pc.get("details") or {}) if isinstance(pc.get("details"), dict) else {}
            img = det.get("statement_image") if isinstance(det.get("statement_image"), str) else ""
            if sid and img.startswith("data:image/"):
                try:
                    if payload_key:
                        snaps_coll.update_one(
                            {"emp_id": emp_id, "statement_id": sid},
                            {
                                "$set": {
                                    "emp_id": emp_id,
                                    "statement_id": sid,
                                    "encrypted_data": encrypt_payload_aes_gcm(img, payload_key),
                                    "updated_at": now_iso,
                                },
                                "$unset": {"statement_image": ""},
                            },
                            upsert=True,
                        )
                    else:
                        snaps_coll.update_one(
                            {"emp_id": emp_id, "statement_id": sid},
                            {
                                "$set": {
                                    "emp_id": emp_id,
                                    "statement_id": sid,
                                    "statement_image": img,
                                    "updated_at": now_iso,
                                }
                            },
                            upsert=True,
                        )
                except Exception:
                    pass
                det["has_snapshot"] = True
                det.pop("statement_image", None)
            pc["details"] = det
            compact_paychecks.append(pc)

        # 5. Upsert compact archive back to MongoDB (AES-256-GCM encrypted when MONGODB_ENCRYPTION_KEY is set)
        if payload_key:
            encrypted_blob = encrypt_payload_aes_gcm(
                {
                    "archived_weeks": sorted_weeks,
                    "week_details": merged_details,
                    "audit_logs": merged_audits,
                    "corrections": merged_corrs,
                    "paychecks": compact_paychecks,
                },
                payload_key,
            )
            coll.update_one(
                {"emp_id": emp_id},
                {
                    "$set": {
                        "emp_id": emp_id,
                        "encrypted_data": encrypted_blob,
                        "last_synced_at": now_iso,
                    },
                    "$unset": {
                        "archived_weeks": "",
                        "week_details": "",
                        "audit_logs": "",
                        "corrections": "",
                        "paychecks": "",
                    },
                },
                upsert=True,
            )
        else:
            coll.update_one(
                {"emp_id": emp_id},
                {
                    "$set": {
                        "emp_id": emp_id,
                        "archived_weeks": sorted_weeks,
                        "week_details": merged_details,
                        "audit_logs": merged_audits,
                        "corrections": merged_corrs,
                        "paychecks": compact_paychecks,
                        "last_synced_at": now_iso,
                    }
                },
                upsert=True,
            )

        return {
            "success": True,
            "emp_id": emp_id,
            "total_archived_weeks": len(sorted_weeks),
            "archived_weeks": sorted_weeks,
            "week_details": merged_details,
            "audit_logs": merged_audits,
            "corrections": merged_corrs,
            "paychecks": merged_paychecks,
        }
    except Exception as e:
        clean_err = _sanitize_error(e)
        print(f"[MongoDB] Cloud sync warning: {clean_err}")
        return {
            "success": False,
            "error": clean_err,
            "archived_weeks": local_archived_weeks,
            "week_details": local_week_details,
            "audit_logs": local_audit_logs or [],
            "corrections": local_corrections or [],
            "paychecks": local_paychecks or [],
        }


def fetch_cloud_archive(emp_id: str) -> Optional[Dict[str, Any]]:
    """Fetches cloud archive records for emp_id, transparently decrypting AES-256-GCM payloads."""
    if not emp_id:
        emp_id = "default_user"
    client = get_mongo_client()
    if client is None:
        return None
    try:
        db_name = os.environ.get("MONGODB_DB_NAME", DB_NAME)
        db = client[db_name]
        coll = db[COLLECTION_NAME]
        doc = coll.find_one({"emp_id": emp_id})
        if doc:
            doc.pop("_id", None)
            return _unpack_archive_doc(doc, resolve_payload_key())
    except Exception as e:
        print(f"[MongoDB] Fetch error: {_sanitize_error(e)}")
    return None

