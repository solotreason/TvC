"""
MongoDB Cloud Vault Client for Timecard Tracker.
Provides seamless cloud sync for multi-user historical timecard archives,
ensuring past months and years are permanently preserved across phone switches (Android <-> iPhone).
"""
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

DEFAULT_MONGO_URI = os.environ.get("MONGODB_URI", "")
DB_NAME = os.environ.get("MONGODB_DB_NAME", "timecard_tracker")
COLLECTION_NAME = "archive_vault"


def get_mongo_client():
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is not None:
            return _client
        try:
            uri = os.environ.get("MONGODB_URI", DEFAULT_MONGO_URI)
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
            # Ensure O(1) unique index on emp_id
            try:
                db_name = os.environ.get("MONGODB_DB_NAME", DB_NAME)
                _client[db_name][COLLECTION_NAME].create_index("emp_id", unique=True)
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

        # 1. Fetch existing cloud record for this employee
        doc = coll.find_one({"emp_id": emp_id}) or {}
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

        # 5. Upsert back to MongoDB
        coll.update_one(
            {"emp_id": emp_id},
            {
                "$set": {
                    "emp_id": emp_id,
                    "archived_weeks": sorted_weeks,
                    "week_details": merged_details,
                    "audit_logs": merged_audits,
                    "corrections": merged_corrs,
                    "paychecks": merged_paychecks,
                    "last_synced_at": datetime.now(timezone.utc).isoformat()
                }
            },
            upsert=True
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
    """Fetches cloud archive records for emp_id if available."""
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
            return doc
    except Exception as e:
        print(f"[MongoDB] Fetch error: {_sanitize_error(e)}")
    return None


# ---- Zero-Knowledge End-to-End Encrypted Cloud Vault (Android / Multi-Device) ----
E2E_VAULT_COLLECTION = "archive_vault_e2e"
E2E_SNAPSHOTS_COLLECTION = "paycheck_snapshots_e2e"
_E2E_INDEXES_READY = False


def _ensure_e2e_indexes(db) -> None:
    global _E2E_INDEXES_READY
    if _E2E_INDEXES_READY:
        return
    try:
        db[E2E_VAULT_COLLECTION].create_index("vault_id", unique=True)
        db[E2E_SNAPSHOTS_COLLECTION].create_index(
            [("vault_id", 1), ("statement_id", 1)],
            unique=True,
        )
        _E2E_INDEXES_READY = True
    except Exception:
        pass


def get_e2e_vault_status(vault_id: str) -> Dict[str, Any]:
    client = get_mongo_client()
    if client is None:
        return {"connected": False, "error": "MongoDB client unavailable"}
    try:
        db = client[os.environ.get("MONGODB_DB_NAME", DB_NAME)]
        _ensure_e2e_indexes(db)
        doc = db[E2E_VAULT_COLLECTION].find_one(
            {"vault_id": vault_id},
            {"_id": 0, "updated_at": 1, "cipher_bytes": 1},
        )
        snap_cursor = db[E2E_SNAPSHOTS_COLLECTION].find(
            {"vault_id": vault_id},
            {"_id": 0, "statement_id": 1},
        )
        snap_ids = sorted(
            str(s["statement_id"]) for s in snap_cursor if isinstance(s, dict) and s.get("statement_id")
        )
        return {
            "connected": True,
            "has_vault": bool(doc),
            "updated_at": (doc or {}).get("updated_at", ""),
            "cipher_bytes": int((doc or {}).get("cipher_bytes") or 0),
            "snapshot_ids": snap_ids,
            "snapshot_count": len(snap_ids),
        }
    except Exception as e:
        return {"connected": False, "error": _sanitize_error(e)}


def upsert_e2e_vault_blob(vault_id: str, ciphertext: str) -> Dict[str, Any]:
    client = get_mongo_client()
    if client is None:
        return {"success": False, "error": "MongoDB client unavailable"}
    try:
        db = client[os.environ.get("MONGODB_DB_NAME", DB_NAME)]
        _ensure_e2e_indexes(db)
        now_iso = datetime.now(timezone.utc).isoformat()
        db[E2E_VAULT_COLLECTION].update_one(
            {"vault_id": vault_id},
            {
                "$set": {
                    "vault_id": vault_id,
                    "ciphertext": ciphertext,
                    "cipher_bytes": len(ciphertext),
                    "updated_at": now_iso,
                }
            },
            upsert=True,
        )
        return {"success": True, "updated_at": now_iso, "cipher_bytes": len(ciphertext)}
    except Exception as e:
        return {"success": False, "error": _sanitize_error(e)}


def fetch_e2e_vault_blob(vault_id: str) -> Dict[str, Any]:
    client = get_mongo_client()
    if client is None:
        return {"success": False, "error": "MongoDB client unavailable"}
    try:
        db = client[os.environ.get("MONGODB_DB_NAME", DB_NAME)]
        _ensure_e2e_indexes(db)
        doc = db[E2E_VAULT_COLLECTION].find_one(
            {"vault_id": vault_id},
            {"_id": 0, "ciphertext": 1, "updated_at": 1},
        )
        snap_cursor = db[E2E_SNAPSHOTS_COLLECTION].find(
            {"vault_id": vault_id},
            {"_id": 0, "statement_id": 1},
        )
        snap_ids = sorted(
            str(s["statement_id"]) for s in snap_cursor if isinstance(s, dict) and s.get("statement_id")
        )
        return {
            "success": True,
            "ciphertext": (doc or {}).get("ciphertext", ""),
            "updated_at": (doc or {}).get("updated_at", ""),
            "snapshot_ids": snap_ids,
        }
    except Exception as e:
        return {"success": False, "error": _sanitize_error(e)}


def upsert_e2e_snapshot_blob(vault_id: str, statement_id: str, ciphertext: str) -> Dict[str, Any]:
    client = get_mongo_client()
    if client is None:
        return {"success": False, "error": "MongoDB client unavailable"}
    try:
        db = client[os.environ.get("MONGODB_DB_NAME", DB_NAME)]
        _ensure_e2e_indexes(db)
        now_iso = datetime.now(timezone.utc).isoformat()
        db[E2E_SNAPSHOTS_COLLECTION].update_one(
            {"vault_id": vault_id, "statement_id": statement_id},
            {
                "$set": {
                    "vault_id": vault_id,
                    "statement_id": statement_id,
                    "ciphertext": ciphertext,
                    "cipher_bytes": len(ciphertext),
                    "updated_at": now_iso,
                }
            },
            upsert=True,
        )
        return {"success": True, "statement_id": statement_id, "updated_at": now_iso}
    except Exception as e:
        return {"success": False, "error": _sanitize_error(e)}


def fetch_e2e_snapshot_blob(vault_id: str, statement_id: str) -> Dict[str, Any]:
    client = get_mongo_client()
    if client is None:
        return {"success": False, "error": "MongoDB client unavailable"}
    try:
        db = client[os.environ.get("MONGODB_DB_NAME", DB_NAME)]
        _ensure_e2e_indexes(db)
        doc = db[E2E_SNAPSHOTS_COLLECTION].find_one(
            {"vault_id": vault_id, "statement_id": statement_id},
            {"_id": 0, "ciphertext": 1, "updated_at": 1},
        )
        return {
            "success": True,
            "statement_id": statement_id,
            "ciphertext": (doc or {}).get("ciphertext", ""),
            "updated_at": (doc or {}).get("updated_at", ""),
        }
    except Exception as e:
        return {"success": False, "error": _sanitize_error(e)}


