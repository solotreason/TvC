"""
Zero-Knowledge E2E Encrypted MongoDB Cloud Vault Sync Client (Desktop Python).

Canonical Wire Format (MUST stay in lockstep with Android PortalHelper.java):
  TVC_E2E_V1:<salt_b64_16B>:<iv_b64_12B>:<ciphertext_and_16B_gcm_tag_b64>
  - KDF: PBKDF2-HMAC-SHA256, 150,000 iterations, 256-bit key, UTF-8 passphrase
  - Cipher: AES-256-GCM, 12-byte IV, 16-byte authentication tag, empty AAD
Verified against a pinned Known-Answer Test vector in tests/test_mongo_cloud_sync.py.
"""
import base64
import hashlib
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

E2E_PREFIX = "TVC_E2E_V1:"
PBKDF2_ITERATIONS = 150_000
SALT_BYTES = 16
IV_BYTES = 12
_STMT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


from .env_loader import load_env_if_needed as _load_env_if_needed

_load_env_if_needed()


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        passphrase.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
        dklen=32,
    )


def encrypt_e2e(plaintext: str, passphrase: str) -> str:
    """Encrypts UTF-8 plaintext into TVC_E2E_V1:<salt_b64>:<iv_b64>:<ct_b64>."""
    if not passphrase:
        raise ValueError("Vault passphrase is required for E2E encryption")
    salt = os.urandom(SALT_BYTES)
    iv = os.urandom(IV_BYTES)
    key = _derive_key(passphrase, salt)
    ct = AESGCM(key).encrypt(iv, plaintext.encode("utf-8"), None)
    return (
        E2E_PREFIX
        + base64.b64encode(salt).decode("ascii")
        + ":"
        + base64.b64encode(iv).decode("ascii")
        + ":"
        + base64.b64encode(ct).decode("ascii")
    )


def decrypt_e2e(blob: str, passphrase: str) -> str:
    """Decrypts a TVC_E2E_V1 ciphertext blob using the user's passphrase."""
    if not blob or not blob.startswith(E2E_PREFIX):
        raise ValueError("Invalid E2E ciphertext format")
    if not passphrase:
        raise ValueError("Vault passphrase is required for E2E decryption")
    parts = blob[len(E2E_PREFIX):].split(":")
    if len(parts) != 3:
        raise ValueError("Malformed E2E ciphertext envelope")
    salt = base64.b64decode(parts[0])
    iv = base64.b64decode(parts[1])
    ct = base64.b64decode(parts[2])
    if len(salt) != SALT_BYTES or len(iv) != IV_BYTES or len(ct) < 17:
        raise ValueError("Invalid E2E cryptographic parameters")
    key = _derive_key(passphrase, salt)
    pt = AESGCM(key).decrypt(iv, ct, None)
    return pt.decode("utf-8")


def _is_allowed_sync_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and bool(host):
        return True
    return parsed.scheme == "http" and host in ("127.0.0.1", "localhost")


def get_cloud_sync_config() -> Dict[str, Any]:
    _load_env_if_needed()
    url = (os.environ.get("CLOUD_VAULT_URL") or "").strip().rstrip("/")
    token = (os.environ.get("VAULT_SYNC_TOKEN") or "").strip()
    passphrase = (os.environ.get("VAULT_PASSPHRASE") or "").strip()
    configured = bool(url and token and passphrase and _is_allowed_sync_url(url))
    return {
        "configured": configured,
        "has_url": bool(url),
        "has_token": bool(token),
        "has_passphrase": bool(passphrase),
    }


def _http_json(
    method: str,
    url: str,
    token: str,
    body_obj: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
    max_retries: int = 2,
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """HTTP JSON helper with bounded retry + jitter on transient 502/503/504 or network errors."""
    data = json.dumps(body_obj).encode("utf-8") if body_obj is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "TvC-Desktop/2.27.0",
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"

    last_code = 0
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(14 * 1024 * 1024).decode("utf-8")
                return resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            last_code = e.code
            try:
                e.close()
            except Exception:
                pass
            if e.code in (502, 503, 504) and attempt < max_retries:
                time.sleep(0.5 * (2 ** attempt) + random.uniform(0.05, 0.25))
                continue
            return e.code, None
        except urllib.error.URLError:
            if attempt < max_retries:
                time.sleep(0.5 * (2 ** attempt) + random.uniform(0.05, 0.25))
                continue
            return 0, None
    return last_code, None


def _merge_vault_dicts(local_vault: Dict[str, Any], remote_vault: Dict[str, Any]) -> Dict[str, Any]:
    from .database import _merge_paycheck_records

    emp_id = str(local_vault.get("emp_id") or remote_vault.get("emp_id") or "").strip()

    weeks_map: Dict[str, Dict[str, Any]] = {}
    for w in (remote_vault.get("archived_weeks") or []) + (local_vault.get("archived_weeks") or []):
        if isinstance(w, dict) and w.get("week_end_date"):
            weeks_map[str(w["week_end_date"])] = w
    merged_weeks = sorted(weeks_map.values(), key=lambda x: str(x.get("week_end_date") or ""), reverse=True)

    merged_details: Dict[str, Any] = {}
    for src in (remote_vault.get("week_details") or {}, local_vault.get("week_details") or {}):
        if isinstance(src, dict):
            for k, v in src.items():
                if isinstance(k, str) and isinstance(v, dict):
                    merged_details[k] = v

    audits_map: Dict[str, Dict[str, Any]] = {}
    for a in (remote_vault.get("audit_logs") or []) + (local_vault.get("audit_logs") or []):
        if isinstance(a, dict):
            k = f"{a.get('week_end_date')}|{a.get('date')}|{a.get('field_name')}|{a.get('old_value')}|{a.get('new_value')}"
            audits_map[k] = a

    corrs_map: Dict[str, Dict[str, Any]] = {}
    for c in (remote_vault.get("corrections") or []) + (local_vault.get("corrections") or []):
        if isinstance(c, dict):
            c_clean = dict(c)
            ed = str(c_clean.get("edited_by") or "").strip()
            if ed.lower() in ("more_vert", "more vert"):
                ed = ""
            c_clean["edited_by"] = ed
            k = f"{c_clean.get('timestamp')}|{c_clean.get('item')}|{c_clean.get('old_val')}|{c_clean.get('new_val')}"
            prev = corrs_map.get(k)
            prev_ed = str((prev or {}).get("edited_by") or "").strip()
            if not prev or (ed and not prev_ed):
                corrs_map[k] = c_clean

    pc_map: Dict[str, Dict[str, Any]] = {}
    for p in (remote_vault.get("paychecks") or []) + (local_vault.get("paychecks") or []):
        if isinstance(p, dict) and p.get("statement_id"):
            sid = str(p["statement_id"]).strip()
            pc_map[sid] = _merge_paycheck_records(pc_map.get(sid), p)
    merged_paychecks = sorted(
        pc_map.values(),
        key=lambda x: (str(x.get("pay_date") or ""), str(x.get("statement_id") or "")),
        reverse=True,
    )

    return {
        "emp_id": emp_id,
        "archived_weeks": merged_weeks,
        "week_details": merged_details,
        "audit_logs": list(audits_map.values()),
        "corrections": list(corrs_map.values()),
        "paychecks": merged_paychecks,
    }


def sync_with_cloud_vault() -> Dict[str, Any]:
    """
    Bidirectionally syncs the local Desktop archive vault & per-check PDF snapshots
    with the Vercel + MongoDB Atlas Zero-Knowledge Cloud Vault API.
    """
    _load_env_if_needed()
    base_url = (os.environ.get("CLOUD_VAULT_URL") or "").strip().rstrip("/")
    token = (os.environ.get("VAULT_SYNC_TOKEN") or "").strip()
    passphrase = (os.environ.get("VAULT_PASSPHRASE") or "").strip()

    if not (base_url and token and passphrase):
        return {"success": False, "configured": False, "error": "Cloud sync not configured in .env"}
    if not _is_allowed_sync_url(base_url):
        return {"success": False, "configured": False, "error": "CLOUD_VAULT_URL must use https://"}

    from .database import (
        _write_archive_vault_atomic,
        load_archive_vault,
        upsert_paychecks,
        upsert_week,
    )

    local_vault = load_archive_vault()
    remote_vault: Dict[str, Any] = {}
    remote_snap_ids: set = set()

    try:
        status, data = _http_json("GET", f"{base_url}/api/v1/vault", token)
        if status != 200 or not isinstance(data, dict):
            return {"success": False, "configured": True, "error": f"Cloud pull failed (HTTP {status})"}
        remote_snap_ids = set(str(s) for s in (data.get("snapshot_ids") or []) if s)
        ct = str(data.get("ciphertext") or "").strip()
        if ct:
            remote_vault = json.loads(decrypt_e2e(ct, passphrase))
    except Exception as ex:
        return {"success": False, "configured": True, "error": f"Cloud pull/decrypt failed: {type(ex).__name__}"}

    merged = _merge_vault_dicts(local_vault, remote_vault)

    snaps_uploaded = 0
    snaps_downloaded = 0
    local_paychecks_by_id: Dict[str, Dict[str, Any]] = {}
    for p in merged.get("paychecks") or []:
        sid = str(p.get("statement_id") or "").strip()
        if sid:
            local_paychecks_by_id[sid] = p

    for sid, p in local_paychecks_by_id.items():
        if not _STMT_ID_RE.match(sid):
            continue
        det = p.get("details") if isinstance(p.get("details"), dict) else {}
        img = det.get("statement_image") if isinstance(det.get("statement_image"), str) else ""
        if img.startswith("data:image/") and sid not in remote_snap_ids:
            try:
                enc_snap = encrypt_e2e(img, passphrase)
                st_put, _ = _http_json("PUT", f"{base_url}/api/v1/snapshots/{sid}", token, {"ciphertext": enc_snap})
                if st_put == 200:
                    snaps_uploaded += 1
                    remote_snap_ids.add(sid)
            except Exception:
                pass

    for sid in remote_snap_ids:
        if not _STMT_ID_RE.match(sid) or sid not in local_paychecks_by_id:
            continue
        p = local_paychecks_by_id[sid]
        det = p.get("details") if isinstance(p.get("details"), dict) else {}
        existing_img = det.get("statement_image") if isinstance(det.get("statement_image"), str) else ""
        if not existing_img.startswith("data:image/"):
            try:
                st_get, sdata = _http_json("GET", f"{base_url}/api/v1/snapshots/{sid}", token)
                if st_get == 200 and isinstance(sdata, dict) and sdata.get("ciphertext"):
                    img_plain = decrypt_e2e(str(sdata["ciphertext"]), passphrase)
                    if img_plain.startswith("data:image/"):
                        det["statement_image"] = img_plain
                        det["has_snapshot"] = True
                        p["details"] = det
                        snaps_downloaded += 1
            except Exception:
                pass

    try:
        _write_archive_vault_atomic(merged)
        if merged.get("paychecks"):
            upsert_paychecks(merged["paychecks"])
        for w in (merged.get("archived_weeks") or [])[:8]:
            if isinstance(w, dict) and w.get("week_end_date"):
                upsert_week({
                    "week_end_date": w.get("week_end_date"),
                    "status": w.get("status") or "Final",
                    "gross_pay": float(w.get("gross_pay") or 0.0),
                    "total_hours": float(w.get("total_hours") or 0.0),
                    "last_updated_source": w.get("last_updated_source") or "Cloud Vault",
                })
    except Exception:
        pass

    slim_paychecks: List[Dict[str, Any]] = []
    for p in merged.get("paychecks") or []:
        pc = dict(p)
        det = dict(pc.get("details") or {}) if isinstance(pc.get("details"), dict) else {}
        if isinstance(det.get("statement_image"), str) and det["statement_image"].startswith("data:image/"):
            det["has_snapshot"] = True
            det.pop("statement_image", None)
        pc["details"] = det
        slim_paychecks.append(pc)
    upload_vault = dict(merged, paychecks=slim_paychecks)

    try:
        enc_vault = encrypt_e2e(json.dumps(upload_vault, separators=(",", ":")), passphrase)
        st_v, _ = _http_json("PUT", f"{base_url}/api/v1/vault", token, {"ciphertext": enc_vault})
        if st_v != 200:
            return {"success": False, "configured": True, "error": f"Cloud push failed (HTTP {st_v})"}
    except Exception as ex:
        return {"success": False, "configured": True, "error": f"Cloud push failed: {type(ex).__name__}"}

    return {
        "success": True,
        "configured": True,
        "weeks": len(merged.get("archived_weeks") or []),
        "paychecks": len(merged.get("paychecks") or []),
        "snapshots_uploaded": snaps_uploaded,
        "snapshots_downloaded": snaps_downloaded,
    }
