"""
TvC Zero-Knowledge Cloud Vault Sync Serverless API (Vercel + MongoDB Atlas).
Stores ONLY client-side AES-256-GCM encrypted vault blobs and per-check PDF snapshots.
Supports encrypted MONGODB_URI_ENC + MONGODB_KEY (Fernet) or MONGODB_URI in Vercel env vars.
"""
import hmac
import os
import re
import threading
from datetime import datetime, timezone
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

_STMT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_E2E_PREFIX = "TVC_E2E_V1:"
_MAX_VAULT_BYTES = 12 * 1024 * 1024   # 12 MB ceiling (under MongoDB's 16 MB doc limit)
_MAX_SNAP_BYTES = 2 * 1024 * 1024     # 2 MB ceiling per encrypted PDF snapshot

_client = None
_client_lock = threading.Lock()


def _resolve_mongo_uri() -> str:
    enc_uri = (os.environ.get("MONGODB_URI_ENC") or "").strip()
    key = (os.environ.get("MONGODB_KEY") or "").strip()
    if enc_uri and key:
        try:
            from cryptography.fernet import Fernet
            return Fernet(key.encode("ascii")).decrypt(enc_uri.encode("ascii")).decode("utf-8").strip()
        except Exception:
            return ""
    return (os.environ.get("MONGODB_URI") or "").strip()


def _get_db():
    global _client
    uri = _resolve_mongo_uri()
    if not uri:
        return None
    if _client is None:
        with _client_lock:
            if _client is None:
                from pymongo import MongoClient
                _client = MongoClient(
                    uri,
                    serverSelectionTimeoutMS=5000,
                    maxPoolSize=5,
                    minPoolSize=0,
                    maxIdleTimeMS=30000,
                )
    db_name = (os.environ.get("MONGODB_DB_NAME") or "timecard_tracker").strip()
    return _client[db_name]


def _require_bearer_token(authorization: Optional[str] = Header(default=None)):
    expected = (os.environ.get("VAULT_SYNC_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="VAULT_SYNC_TOKEN not configured on server")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    provided = authorization[7:].strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Invalid Bearer token")


app = FastAPI(title="TvC Cloud Vault API", version="1.0.0", docs_url=None, redoc_url=None, openapi_url=None)


class EncryptedBlobPayload(BaseModel):
    ciphertext: str = Field(..., min_length=32, max_length=_MAX_VAULT_BYTES)


class EncryptedSnapshotPayload(BaseModel):
    ciphertext: str = Field(..., min_length=32, max_length=_MAX_SNAP_BYTES)


@app.get("/")
def root():
    return {"service": "TvC Cloud Vault API", "ok": True}


@app.get("/health")
def health():
    db = _get_db()
    if db is None:
        return {"ok": True, "db": "unconfigured"}
    try:
        db.command("ping")
        return {"ok": True, "db": "connected"}
    except Exception:
        return {"ok": False, "db": "unreachable"}


@app.get("/api/v1/vault", dependencies=[Depends(_require_bearer_token)])
def get_vault():
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB not configured")
    doc = db["encrypted_vaults"].find_one({"_id": "primary"}) or {}
    snap_ids = [
        str(d["_id"])
        for d in db["encrypted_snapshots"].find({}, {"_id": 1})
        if d.get("_id")
    ]
    return {
        "ciphertext": str(doc.get("ciphertext") or ""),
        "updated_at": str(doc.get("updated_at") or ""),
        "snapshot_ids": snap_ids,
    }


@app.put("/api/v1/vault", dependencies=[Depends(_require_bearer_token)])
def put_vault(payload: EncryptedBlobPayload):
    if not payload.ciphertext.startswith(_E2E_PREFIX):
        raise HTTPException(status_code=400, detail="Ciphertext must use TVC_E2E_V1 format")
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB not configured")
    now_iso = datetime.now(timezone.utc).isoformat()
    db["encrypted_vaults"].update_one(
        {"_id": "primary"},
        {"$set": {"ciphertext": payload.ciphertext, "updated_at": now_iso}},
        upsert=True,
    )
    return {"ok": True, "updated_at": now_iso}


@app.get("/api/v1/snapshots/{statement_id}", dependencies=[Depends(_require_bearer_token)])
def get_snapshot(statement_id: str):
    if not _STMT_ID_RE.match(statement_id or ""):
        raise HTTPException(status_code=400, detail="Invalid statement_id")
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB not configured")
    doc = db["encrypted_snapshots"].find_one({"_id": statement_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return {
        "statement_id": statement_id,
        "ciphertext": str(doc.get("ciphertext") or ""),
        "updated_at": str(doc.get("updated_at") or ""),
    }


@app.put("/api/v1/snapshots/{statement_id}", dependencies=[Depends(_require_bearer_token)])
def put_snapshot(statement_id: str, payload: EncryptedSnapshotPayload):
    if not _STMT_ID_RE.match(statement_id or ""):
        raise HTTPException(status_code=400, detail="Invalid statement_id")
    if not payload.ciphertext.startswith(_E2E_PREFIX):
        raise HTTPException(status_code=400, detail="Ciphertext must use TVC_E2E_V1 format")
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB not configured")
    now_iso = datetime.now(timezone.utc).isoformat()
    db["encrypted_snapshots"].update_one(
        {"_id": statement_id},
        {"$set": {"ciphertext": payload.ciphertext, "updated_at": now_iso}},
        upsert=True,
    )
    return {"ok": True, "statement_id": statement_id, "updated_at": now_iso}
