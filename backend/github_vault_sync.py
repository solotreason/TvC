"""
Zero-Knowledge E2E Encrypted Private GitHub Repo Vault Sync (Desktop Python).
Speaks the exact same TVC_E2E_V1 wire format (PBKDF2-HMAC-SHA256 150k + AES-256-GCM)
as Android PortalHelper.java so Android and Desktop stay 100% in sync via a private GitHub repo:
  - vault.enc                   (compact encrypted weeks, paychecks, audits, corrections)
  - snapshots/<statement_id>.enc (per-check encrypted PDF statement images)
"""
import base64
import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

E2E_PREFIX = "TVC_E2E_V1:"
PBKDF2_ITERATIONS = 150_000
SALT_BYTES = 16
IV_BYTES = 12
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_STMT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_GITHUB_API_BASE = "https://api.github.com/repos"


def _load_env_if_needed():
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


_load_env_if_needed()


def is_valid_github_repo(repo: str) -> bool:
    return bool(repo and _REPO_RE.match(repo.strip()))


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


def get_github_vault_config() -> Dict[str, Any]:
    _load_env_if_needed()
    repo = (os.environ.get("VAULT_GITHUB_REPO") or "").strip().strip("/")
    token = (os.environ.get("VAULT_GITHUB_TOKEN") or "").strip()
    passphrase = (os.environ.get("VAULT_PASSPHRASE") or "").strip()
    configured = bool(is_valid_github_repo(repo) and token and passphrase)
    return {
        "configured": configured,
        "repo": repo,
        "has_token": bool(token),
        "has_passphrase": bool(passphrase),
    }


def _github_request(
    method: str,
    url: str,
    token: str,
    body_obj: Optional[Dict[str, Any]] = None,
    timeout: float = 20.0,
) -> Tuple[int, Any]:
    data = json.dumps(body_obj).encode("utf-8") if body_obj is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "TvC-VaultSync-Desktop/2.19.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(20 * 1024 * 1024).decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        try:
            e.close()
        except Exception:
            pass
        return e.code, None


def _read_github_text_file(repo: str, path: str, token: str) -> Tuple[int, Optional[str], Optional[str]]:
    """
    Reads a text file from GitHub Contents API (with Git Blob fallback for files > 1 MB).
    Returns (http_status, text_content_or_None, sha_or_None).
    """
    status, data = _github_request("GET", f"{_GITHUB_API_BASE}/{repo}/contents/{path}", token)
    if status == 404:
        return 404, None, None
    if status != 200 or not isinstance(data, dict):
        return status, None, None

    sha = str(data.get("sha") or "") or None
    b64_content = str(data.get("content") or "").replace("\n", "").replace("\r", "").strip()
    if not b64_content and sha:
        b_status, b_data = _github_request("GET", f"{_GITHUB_API_BASE}/{repo}/git/blobs/{sha}", token)
        if b_status == 200 and isinstance(b_data, dict):
            b64_content = str(b_data.get("content") or "").replace("\n", "").replace("\r", "").strip()

    if not b64_content:
        return 200, "", sha
    text = base64.b64decode(b64_content).decode("utf-8")
    return 200, text, sha


def _write_github_text_file(
    repo: str,
    path: str,
    token: str,
    text_content: str,
    message: str,
    sha: Optional[str] = None,
) -> Tuple[int, Optional[str]]:
    """Creates or updates a file via GitHub Contents API. Returns (http_status, new_sha)."""
    payload: Dict[str, Any] = {
        "message": message,
        "content": base64.b64encode(text_content.encode("utf-8")).decode("ascii"),
    }
    if sha:
        payload["sha"] = sha
    status, data = _github_request("PUT", f"{_GITHUB_API_BASE}/{repo}/contents/{path}", token, payload)
    new_sha = None
    if isinstance(data, dict) and isinstance(data.get("content"), dict):
        new_sha = str(data["content"].get("sha") or "") or None
    return status, new_sha


def _merge_vault_dicts(local_vault: Dict[str, Any], remote_vault: Dict[str, Any]) -> Dict[str, Any]:
    from .database import _merge_paycheck_records

    emp_id = str(local_vault.get("emp_id") or remote_vault.get("emp_id") or "").strip()

    # Merge weeks by week_end_date
    weeks_map: Dict[str, Dict[str, Any]] = {}
    for w in (remote_vault.get("archived_weeks") or []) + (local_vault.get("archived_weeks") or []):
        if isinstance(w, dict) and w.get("week_end_date"):
            weeks_map[str(w["week_end_date"])] = w
    merged_weeks = sorted(weeks_map.values(), key=lambda x: str(x.get("week_end_date") or ""), reverse=True)

    # Merge week_details
    merged_details: Dict[str, Any] = {}
    for src in (remote_vault.get("week_details") or {}, local_vault.get("week_details") or {}):
        if isinstance(src, dict):
            for k, v in src.items():
                if isinstance(k, str) and isinstance(v, dict):
                    merged_details[k] = v

    # Merge audit_logs
    audits_map: Dict[str, Dict[str, Any]] = {}
    for a in (remote_vault.get("audit_logs") or []) + (local_vault.get("audit_logs") or []):
        if isinstance(a, dict):
            k = f"{a.get('week_end_date')}|{a.get('date')}|{a.get('field_name')}|{a.get('old_value')}|{a.get('new_value')}"
            audits_map[k] = a

    # Merge corrections
    corrs_map: Dict[str, Dict[str, Any]] = {}
    for c in (remote_vault.get("corrections") or []) + (local_vault.get("corrections") or []):
        if isinstance(c, dict):
            k = f"{c.get('timestamp')}|{c.get('item')}|{c.get('old_val')}|{c.get('new_val')}"
            corrs_map[k] = c

    # Merge paychecks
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


def sync_with_github_vault() -> Dict[str, Any]:
    """
    Bidirectionally syncs the local Desktop archive vault & per-check PDF snapshots
    with the user's private GitHub repository using client-side AES-256-GCM encryption.
    """
    _load_env_if_needed()
    repo = (os.environ.get("VAULT_GITHUB_REPO") or "").strip().strip("/")
    token = (os.environ.get("VAULT_GITHUB_TOKEN") or "").strip()
    passphrase = (os.environ.get("VAULT_PASSPHRASE") or "").strip()

    if not (repo and token and passphrase):
        return {"success": False, "configured": False, "error": "GitHub Vault not configured in .env"}
    if not is_valid_github_repo(repo):
        return {"success": False, "configured": False, "error": "VAULT_GITHUB_REPO must be in owner/repo format"}

    from .database import (
        _write_archive_vault_atomic,
        load_archive_vault,
        upsert_paychecks,
        upsert_week,
    )

    local_vault = load_archive_vault()
    remote_vault: Dict[str, Any] = {}
    vault_sha: Optional[str] = None

    # 1. Pull remote vault.enc (404 is normal on a brand-new empty repo)
    try:
        v_status, v_text, vault_sha = _read_github_text_file(repo, "vault.enc", token)
        if v_status not in (200, 404):
            return {"success": False, "configured": True, "error": f"GitHub read failed (HTTP {v_status})"}
        if v_status == 200 and v_text and v_text.strip():
            remote_vault = json.loads(decrypt_e2e(v_text.strip(), passphrase))
    except Exception as ex:
        return {"success": False, "configured": True, "error": f"Vault pull/decrypt failed: {type(ex).__name__}"}

    # 2. List remote snapshots/ directory (404 is normal if no snapshots uploaded yet)
    remote_snap_ids: set = set()
    try:
        s_status, s_list = _github_request("GET", f"{_GITHUB_API_BASE}/{repo}/contents/snapshots", token)
        if s_status == 200 and isinstance(s_list, list):
            for entry in s_list:
                if isinstance(entry, dict):
                    name = str(entry.get("name") or "")
                    if name.endswith(".enc"):
                        sid = name[:-4]
                        if _STMT_ID_RE.match(sid):
                            remote_snap_ids.add(sid)
    except Exception:
        pass

    # 3. Merge local + remote metadata
    merged = _merge_vault_dicts(local_vault, remote_vault)

    # 4. Sync per-check PDF snapshots (snapshots/<statement_id>.enc)
    snaps_uploaded = 0
    snaps_downloaded = 0
    local_paychecks_by_id: Dict[str, Dict[str, Any]] = {}
    for p in merged.get("paychecks") or []:
        sid = str(p.get("statement_id") or "").strip()
        if sid:
            local_paychecks_by_id[sid] = p

    # Upload local snapshots missing on GitHub
    for sid, p in local_paychecks_by_id.items():
        if not _STMT_ID_RE.match(sid):
            continue
        det = p.get("details") if isinstance(p.get("details"), dict) else {}
        img = det.get("statement_image") if isinstance(det.get("statement_image"), str) else ""
        if img.startswith("data:image/") and sid not in remote_snap_ids:
            try:
                enc_snap = encrypt_e2e(img, passphrase)
                st_put, _ = _write_github_text_file(
                    repo, f"snapshots/{sid}.enc", token, enc_snap, f"Sync snapshot {sid}"
                )
                if st_put in (200, 201):
                    snaps_uploaded += 1
                    remote_snap_ids.add(sid)
            except Exception:
                pass

    # Download remote snapshots missing locally
    for sid in remote_snap_ids:
        if not _STMT_ID_RE.match(sid) or sid not in local_paychecks_by_id:
            continue
        p = local_paychecks_by_id[sid]
        det = p.get("details") if isinstance(p.get("details"), dict) else {}
        existing_img = det.get("statement_image") if isinstance(det.get("statement_image"), str) else ""
        if not existing_img.startswith("data:image/"):
            try:
                st_get, s_text, _ = _read_github_text_file(repo, f"snapshots/{sid}.enc", token)
                if st_get == 200 and s_text and s_text.strip():
                    img_plain = decrypt_e2e(s_text.strip(), passphrase)
                    if img_plain.startswith("data:image/"):
                        det["statement_image"] = img_plain
                        det["has_snapshot"] = True
                        p["details"] = det
                        snaps_downloaded += 1
            except Exception:
                pass

    # 5. Persist merged vault locally (including downloaded snapshots) & hydrate SQLite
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
                    "last_updated_source": w.get("last_updated_source") or "GitHub Vault",
                })
    except Exception:
        pass

    # 6. Strip heavy inline statement_image before encrypting & uploading compact vault.enc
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
        st_put, _ = _write_github_text_file(
            repo, "vault.enc", token, enc_vault, "Sync encrypted timecard vault", sha=vault_sha
        )
        # Retry once if a concurrent device updated vault.enc between GET and PUT
        if st_put == 409:
            _, _, fresh_sha = _read_github_text_file(repo, "vault.enc", token)
            st_put, _ = _write_github_text_file(
                repo, "vault.enc", token, enc_vault, "Sync encrypted timecard vault", sha=fresh_sha
            )
        if st_put not in (200, 201):
            return {"success": False, "configured": True, "error": f"GitHub push failed (HTTP {st_put})"}
    except Exception as ex:
        return {"success": False, "configured": True, "error": f"Vault push failed: {type(ex).__name__}"}

    return {
        "success": True,
        "configured": True,
        "weeks": len(merged.get("archived_weeks") or []),
        "paychecks": len(merged.get("paychecks") or []),
        "snapshots_uploaded": snaps_uploaded,
        "snapshots_downloaded": snaps_downloaded,
    }
