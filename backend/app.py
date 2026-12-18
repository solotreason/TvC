"""
FastAPI application for Timecard Tracker & Time Off Auditor.
Provides REST endpoints and serves the modern dashboard frontend.
"""
import hmac
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .database import (
    ARCHIVE_FILE,
    _merge_paycheck_records,
    _write_archive_vault_atomic,
    clear_all_data,
    get_active_and_archived_weeks,
    get_all_audit_logs,
    get_all_corrections,
    get_all_paychecks,
    get_all_weeks,
    get_entitlements,
    get_latest_sync_status,
    get_week_details,
    init_db,
    load_archive_vault,
    reconcile_paychecks_with_weeks,
)
from .mongo_vault import (
    fetch_e2e_snapshot_blob,
    fetch_e2e_vault_blob,
    get_e2e_vault_status,
    sync_cloud_archive,
    upsert_e2e_snapshot_blob,
    upsert_e2e_vault_blob,
)
from .scraper import check_auth_status, launch_login_flow, logout_portal_session, run_timecard_sync

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(ROOT_DIR, "static")
os.makedirs(STATIC_DIR, exist_ok=True)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MAX_E2E_VAULT_CHARS = 12_000_000
_MAX_E2E_SNAPSHOT_CHARS = 1_500_000
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_DEFAULT_REPO = "solotreason/TvC"
_ALLOWED_OTA_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
    "raw.githubusercontent.com",
    "cdn.jsdelivr.net",
})


def _is_allowed_ota_url(url_str: str) -> bool:
    if not url_str or not isinstance(url_str, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url_str.strip())
    except Exception:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in _ALLOWED_OTA_HOSTS


def _load_version_metadata() -> dict:
    v_file = os.path.join(ROOT_DIR, "version.json")
    if os.path.exists(v_file):
        try:
            with open(v_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    raw_repo = str(data.get("github_repo") or _DEFAULT_REPO).strip()
                    repo = raw_repo if _GITHUB_REPO_RE.match(raw_repo) else _DEFAULT_REPO
                    default_ota_url = f"https://github.com/{repo}/releases/latest/download/ota_bundle.zip"
                    default_apk_url = f"https://github.com/{repo}/releases/latest/download/Timecard-Tracker.apk"
                    ota_url = str(data.get("ota_bundle_url") or "").strip()
                    apk_url = str(data.get("apk_url") or "").strip()
                    if not _is_allowed_ota_url(ota_url) or "raw.githubusercontent.com/" in ota_url:
                        data["ota_bundle_url"] = default_ota_url
                    if not _is_allowed_ota_url(apk_url) or "raw.githubusercontent.com/" in apk_url:
                        data["apk_url"] = default_apk_url
                    return data
        except Exception:
            pass
    return {
        "version": "2.5.4",
        "build": 2026112601,
        "github_repo": _DEFAULT_REPO,
        "ota_bundle_url": f"https://github.com/{_DEFAULT_REPO}/releases/latest/download/ota_bundle.zip",
        "apk_url": f"https://github.com/{_DEFAULT_REPO}/releases/latest/download/Timecard-Tracker.apk",
        "release_notes": "OTA Live Update Active",
    }


def _sanitize_emp_id(raw_emp_id: Optional[str]) -> Optional[str]:
    if not raw_emp_id or not isinstance(raw_emp_id, str):
        return None
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "", raw_emp_id.strip())
    return cleaned[:128] if cleaned else None


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="TvC - Timecard Viewer API",
    version=str(_load_version_metadata().get("version", "2.5.2")),
    lifespan=lifespan,
)


@app.middleware("http")
async def add_security_and_cache_headers(request, call_next):
    # Origin-based CSRF protection on state-mutating requests
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin")
        if origin:
            try:
                origin_host = (urllib.parse.urlparse(origin).hostname or "").lower()
                req_host = (request.headers.get("host") or "").split(":")[0].lower()
                allowed_hosts = {req_host, "localhost", "127.0.0.1"}
                if not origin_host or origin_host not in allowed_hosts:
                    return JSONResponse(status_code=403, content={"detail": "Cross-origin request blocked"})
            except Exception:
                return JSONResponse(status_code=403, content={"detail": "Invalid Origin header"})

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-eval'; "
        "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
        "font-src 'self' https://cdnjs.cloudflare.com; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    )
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


_ARCHIVE_WRITE_LOCK = threading.Lock()
sync_lock = threading.Lock()
sync_in_progress = False
sync_state = {
    "percent": 0,
    "stage": "Idle",
    "message": "",
    "requires_login": False,
    "new_timecards": [],
    "new_audits": [],
    "option_day_alerts": [],
}


class SyncRequest(BaseModel):
    max_weeks: int = Field(default=0, ge=0, le=52)  # 0 = All available weeks (8-10 weeks)
    headless: bool = True  # Run completely in background by default
    sync_timeoff: bool = True


@app.get("/api/weeks")
def list_weeks():
    split = get_active_and_archived_weeks(limit=8)
    return {
        "weeks": split["weeks"],
        "archived_weeks": split["archived_weeks"],
    }


class ArchiveSyncPayload(BaseModel):
    emp_id: Optional[str] = Field(default=None, max_length=128)
    archived_weeks: Optional[list] = Field(default=None, max_length=600)
    week_details: Optional[dict] = None
    audit_logs: Optional[list] = Field(default=None, max_length=2500)
    corrections: Optional[list] = Field(default=None, max_length=2500)
    paychecks: Optional[list] = Field(default=None, max_length=2500)


@app.post("/api/archive/sync")
def sync_archive_vault(payload: ArchiveSyncPayload, background_tasks: BackgroundTasks, blocking: bool = False):
    """
    Receives archived weeks, punch audits, and corrections from clients, merges locally in <2ms,
    and schedules non-blocking synchronization with the MongoDB Cloud Vault so the UI never waits.
    """
    current_vault = load_archive_vault()
    emp_id = _sanitize_emp_id(payload.emp_id) or _sanitize_emp_id(current_vault.get("emp_id"))
    if not emp_id:
        ent = get_entitlements()
        emp_id = _sanitize_emp_id((ent.get("profile") or {}).get("emp_id")) or "default_user"

    merged_map = {
        w["week_end_date"]: w
        for w in current_vault.get("archived_weeks", [])
        if isinstance(w, dict) and isinstance(w.get("week_end_date"), str) and _DATE_RE.match(w["week_end_date"])
    }
    for w in (payload.archived_weeks or []):
        if isinstance(w, dict) and isinstance(w.get("week_end_date"), str) and _DATE_RE.match(w["week_end_date"]):
            merged_map[w["week_end_date"]] = w

    for w in get_all_weeks():
        if isinstance(w, dict) and w.get("week_end_date") and w["week_end_date"] not in merged_map:
            merged_map[w["week_end_date"]] = w

    sorted_weeks = sorted(merged_map.values(), key=lambda x: x.get("week_end_date", ""), reverse=True)
    merged_details = dict(current_vault.get("week_details", {})) if isinstance(current_vault.get("week_details"), dict) else {}
    if isinstance(payload.week_details, dict):
        for k, v in payload.week_details.items():
            if isinstance(k, str) and _DATE_RE.match(k) and isinstance(v, dict):
                merged_details[k] = v
    for wed in list(merged_map.keys()):
        if wed not in merged_details:
            det = get_week_details(wed)
            if det:
                merged_details[wed] = det

    # Gather local audit logs and corrections from SQLite as well
    local_audits = payload.audit_logs or []
    if not local_audits:
        local_audits = get_all_audit_logs()
    vault_audits = current_vault.get("audit_logs", [])
    merged_audits_dict = {}
    for a in vault_audits + local_audits:
        if isinstance(a, dict):
            k = f"{a.get('week_end_date')}|{a.get('date')}|{a.get('field_name')}|{a.get('old_value')}|{a.get('new_value')}"
            merged_audits_dict[k] = a
    all_merged_audits = list(merged_audits_dict.values())

    local_corrs = payload.corrections or []
    if not local_corrs:
        local_corrs = get_all_corrections()
    vault_corrs = current_vault.get("corrections", [])
    merged_corrs_dict = {}
    for c in vault_corrs + local_corrs:
        if isinstance(c, dict):
            k = f"{c.get('timestamp')}|{c.get('item')}|{c.get('old_val')}|{c.get('new_val')}"
            merged_corrs_dict[k] = c
    all_merged_corrs = list(merged_corrs_dict.values())

    local_paychecks = payload.paychecks or []
    if not local_paychecks:
        local_paychecks = get_all_paychecks(include_vault=False)
    vault_paychecks = current_vault.get("paychecks", [])
    merged_paychecks_dict = {}
    for p in vault_paychecks + local_paychecks:
        if isinstance(p, dict) and p.get("statement_id"):
            sid = str(p["statement_id"])
            merged_paychecks_dict[sid] = _merge_paycheck_records(merged_paychecks_dict.get(sid), p)
    all_merged_paychecks = sorted(
        merged_paychecks_dict.values(),
        key=lambda x: (str(x.get("pay_date") or ""), str(x.get("statement_id") or "")),
        reverse=True,
    )

    archive_data = {
        "emp_id": emp_id,
        "archived_weeks": sorted_weeks,
        "week_details": merged_details,
        "audit_logs": all_merged_audits,
        "corrections": all_merged_corrs,
        "paychecks": all_merged_paychecks,
    }

    try:
        _write_archive_vault_atomic(archive_data)
    except Exception:
        pass

    # Non-blocking cloud synchronization (only when a real emp_id is present, never shared default_user)
    if not emp_id or emp_id == "default_user":
        cloud_synced = False
    elif blocking:
        cloud_result = sync_cloud_archive(
            emp_id=emp_id,
            local_archived_weeks=sorted_weeks,
            local_week_details=merged_details,
            local_audit_logs=all_merged_audits,
            local_corrections=all_merged_corrs,
            local_paychecks=all_merged_paychecks,
        )
        cloud_synced = cloud_result.get("success", False)
    else:
        background_tasks.add_task(
            sync_cloud_archive,
            emp_id=emp_id,
            local_archived_weeks=sorted_weeks,
            local_week_details=merged_details,
            local_audit_logs=all_merged_audits,
            local_corrections=all_merged_corrs,
            local_paychecks=all_merged_paychecks,
        )
        cloud_synced = True

    return {
        "success": True,
        "emp_id": emp_id,
        "cloud_synced": cloud_synced,
        "total_archived_weeks": len(sorted_weeks),
        "archived_weeks": sorted_weeks,
        "audit_logs": all_merged_audits,
        "corrections": all_merged_corrs,
        "paychecks": all_merged_paychecks,
    }


@app.get("/api/archive")
def list_archived_weeks():
    split = get_active_and_archived_weeks(limit=8)
    return {"archived_weeks": split["archived_weeks"], "active_week_limit": 8}


@app.get("/api/weeks/{week_end_date}")
def get_week(week_end_date: str):
    if not _DATE_RE.match(week_end_date):
        raise HTTPException(status_code=400, detail="Invalid week_end_date format; expected YYYY-MM-DD")

    data = get_week_details(week_end_date)
    if not data:
        raise HTTPException(status_code=404, detail="Week not found")

    total_st_hrs = 0.0
    total_ot_hrs = 0.0
    total_dt_hrs = 0.0
    total_st_amt = 0.0
    total_ot_amt = 0.0
    total_dt_amt = 0.0
    total_late_shifts = 0

    for s in data.get("shifts") or []:
        if s.get("is_late"):
            total_late_shifts += 1
        for det in s.get("details", []):
            total_st_hrs += det.get("st_hrs", 0.0)
            total_ot_hrs += det.get("ot_hrs", 0.0)
            total_dt_hrs += det.get("dt_hrs", 0.0)
            total_st_amt += det.get("st_amt", 0.0)
            total_ot_amt += det.get("ot_amt", 0.0)
            total_dt_amt += det.get("dt_amt", 0.0)

    data["totals"] = {
        "st_hrs": round(total_st_hrs, 2),
        "ot_hrs": round(total_ot_hrs, 2),
        "dt_hrs": round(total_dt_hrs, 2),
        "st_amt": round(total_st_amt, 2),
        "ot_amt": round(total_ot_amt, 2),
        "dt_amt": round(total_dt_amt, 2),
        "late_count": total_late_shifts,
    }

    return data


@app.get("/api/timeoff")
def get_timeoff_data():
    return get_entitlements()


@app.get("/api/audit-history")
def get_audit_history():
    logs = get_all_audit_logs()
    # Also include archived audit logs from permanent vault
    vault = load_archive_vault()
    vault_audits = vault.get("audit_logs", [])
    if vault_audits:
        seen = {
            f"{l.get('week_end_date')}|{l.get('date')}|{l.get('field_name')}|{l.get('old_value')}|{l.get('new_value')}": l
            for l in logs
        }
        for a in vault_audits:
            if not isinstance(a, dict):
                continue
            k = f"{a.get('week_end_date')}|{a.get('date')}|{a.get('field_name')}|{a.get('old_value')}|{a.get('new_value')}"
            if k not in seen:
                seen[k] = a
        logs = list(seen.values())
        logs.sort(key=lambda x: str(x.get("detected_at") or x.get("date") or ""), reverse=True)
    return {"audit_logs": logs}


@app.get("/api/corrections")
def list_corrections():
    corrections = get_all_corrections()
    # Also include archived corrections from permanent vault
    vault = load_archive_vault()
    vault_corrs = vault.get("corrections", [])
    if vault_corrs:
        seen = {f"{c.get('timestamp')}|{c.get('item')}|{c.get('old_val')}|{c.get('new_val')}": c for c in corrections}
        for c in vault_corrs:
            if not isinstance(c, dict):
                continue
            k = f"{c.get('timestamp')}|{c.get('item')}|{c.get('old_val')}|{c.get('new_val')}"
            if k not in seen:
                seen[k] = c
        corrections = list(seen.values())
        corrections.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    return {"corrections": corrections}


class PaycheckSyncRequest(BaseModel):
    headless: bool = True
    max_details: int = Field(default=6, ge=0, le=52)


class E2EBlobPayload(BaseModel):
    vault_id: str = Field(default="primary", max_length=64)
    ciphertext: str = Field(default="")


def _verify_cloud_vault_token(authorization: Optional[str]) -> None:
    expected = os.environ.get("VAULT_SYNC_TOKEN", "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Cloud Vault API is disabled (VAULT_SYNC_TOKEN not configured on server).",
        )
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    provided = authorization[7:].strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid Bearer token")


def _validate_safe_id(val: str, label: str = "id") -> str:
    cleaned = (val or "").strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return cleaned


@app.get("/api/cloud-vault/status")
def cloud_vault_status(
    vault_id: str = "primary",
    authorization: Optional[str] = Header(default=None),
):
    _verify_cloud_vault_token(authorization)
    vid = _validate_safe_id(vault_id, "vault_id")
    res = get_e2e_vault_status(vid)
    if not res.get("connected"):
        raise HTTPException(status_code=503, detail=res.get("error") or "MongoDB unavailable")
    return res


@app.get("/api/cloud-vault/blob")
def cloud_vault_get_blob(
    vault_id: str = "primary",
    authorization: Optional[str] = Header(default=None),
):
    _verify_cloud_vault_token(authorization)
    vid = _validate_safe_id(vault_id, "vault_id")
    res = fetch_e2e_vault_blob(vid)
    if not res.get("success"):
        raise HTTPException(status_code=503, detail=res.get("error") or "MongoDB unavailable")
    return res


@app.post("/api/cloud-vault/blob")
def cloud_vault_put_blob(
    payload: E2EBlobPayload,
    authorization: Optional[str] = Header(default=None),
):
    _verify_cloud_vault_token(authorization)
    vid = _validate_safe_id(payload.vault_id, "vault_id")
    ct = (payload.ciphertext or "").strip()
    if not ct or not ct.startswith("TVC_E2E_V1:"):
        raise HTTPException(status_code=400, detail="Payload must be client-encrypted (TVC_E2E_V1)")
    if len(ct) > _MAX_E2E_VAULT_CHARS:
        raise HTTPException(status_code=413, detail="Encrypted vault exceeds size limit")
    res = upsert_e2e_vault_blob(vid, ct)
    if not res.get("success"):
        raise HTTPException(status_code=503, detail=res.get("error") or "MongoDB write failed")
    return res


@app.get("/api/cloud-vault/snapshots/{statement_id}")
def cloud_vault_get_snapshot(
    statement_id: str,
    vault_id: str = "primary",
    authorization: Optional[str] = Header(default=None),
):
    _verify_cloud_vault_token(authorization)
    vid = _validate_safe_id(vault_id, "vault_id")
    sid = _validate_safe_id(statement_id, "statement_id")
    res = fetch_e2e_snapshot_blob(vid, sid)
    if not res.get("success"):
        raise HTTPException(status_code=503, detail=res.get("error") or "MongoDB unavailable")
    return res


@app.post("/api/cloud-vault/snapshots/{statement_id}")
def cloud_vault_put_snapshot(
    statement_id: str,
    payload: E2EBlobPayload,
    authorization: Optional[str] = Header(default=None),
):
    _verify_cloud_vault_token(authorization)
    vid = _validate_safe_id(payload.vault_id, "vault_id")
    sid = _validate_safe_id(statement_id, "statement_id")
    ct = (payload.ciphertext or "").strip()
    if not ct or not ct.startswith("TVC_E2E_V1:"):
        raise HTTPException(status_code=400, detail="Snapshot must be client-encrypted (TVC_E2E_V1)")
    if len(ct) > _MAX_E2E_SNAPSHOT_CHARS:
        raise HTTPException(status_code=413, detail="Encrypted snapshot exceeds size limit")
    res = upsert_e2e_snapshot_blob(vid, sid, ct)
    if not res.get("success"):
        raise HTTPException(status_code=503, detail=res.get("error") or "MongoDB write failed")
    return res


@app.get("/api/paychecks")
def list_paychecks():
    """Returns all synced & archived Dayforce paychecks reconciled against TvC timecard weeks."""
    paychecks = get_all_paychecks(include_vault=True)
    split = get_active_and_archived_weeks(limit=8)
    weeks_map = {}
    for w in (split.get("archived_weeks") or []) + (split.get("weeks") or []):
        if isinstance(w, dict) and w.get("week_end_date"):
            weeks_map[w["week_end_date"]] = w
    reconciled = reconcile_paychecks_with_weeks(paychecks, list(weeks_map.values()))

    total_net = round(sum(float(p.get("net_pay") or 0.0) for p in reconciled), 2)
    total_gross = round(sum(float(p.get("gross_pay") or 0.0) for p in reconciled if float(p.get("gross_pay") or 0.0) > 0), 2)
    years = sorted({str(p.get("pay_date") or "")[:4] for p in reconciled if len(str(p.get("pay_date") or "")) >= 4}, reverse=True)
    return {
        "paychecks": reconciled,
        "summary": {
            "total_count": len(reconciled),
            "total_net": total_net,
            "total_gross": total_gross,
            "latest_paycheck": reconciled[0] if reconciled else None,
            "years": years,
        },
    }


def _execute_paycheck_sync(headless: bool, max_details: int):
    global sync_in_progress
    with sync_lock:
        sync_in_progress = True
        update_sync_progress(5, "Starting Paycheck Sync", "Connecting to Dayforce Earnings portal...")
        try:
            from .scraper import run_paycheck_sync
            run_paycheck_sync(
                headless=headless,
                max_details=max_details,
                progress_callback=update_sync_progress,
            )
        except Exception as e:
            from .scraper import _scrub_portal_url
            update_sync_progress(0, "Error", _scrub_portal_url(e), False)
        finally:
            sync_in_progress = False


@app.get("/api/paychecks/{statement_id}/snapshot")
def get_paycheck_snapshot(statement_id: str):
    """Returns the paycheck PDF snapshot image on-demand for a given statement_id."""
    paychecks = get_all_paychecks(include_vault=True)
    for p in paychecks:
        if isinstance(p, dict) and str(p.get("statement_id") or "") == str(statement_id):
            det = p.get("details") if isinstance(p.get("details"), dict) else {}
            img = det.get("statement_image") if isinstance(det.get("statement_image"), str) else ""
            return {"statement_id": statement_id, "statement_image": img}
    return {"statement_id": statement_id, "statement_image": ""}


@app.post("/api/paychecks/sync")
def trigger_paycheck_sync(background_tasks: BackgroundTasks, req: Optional[PaycheckSyncRequest] = None):
    if sync_in_progress:
        return JSONResponse(status_code=409, content={"message": "A sync is already in progress"})
    headless = True if req is None else req.headless
    max_details = 6 if req is None else req.max_details
    background_tasks.add_task(_execute_paycheck_sync, headless, max_details)
    return {
        "message": "Paycheck sync started in background",
        "headless": headless,
        "max_details": max_details,
    }


def _execute_legacy_paycheck_sync(headless: bool):
    global sync_in_progress
    with sync_lock:
        sync_in_progress = True
        update_sync_progress(5, "Starting Legacy Sync", "Connecting to Legacy Paycheck Archive...")
        try:
            from .scraper import run_legacy_paycheck_sync
            run_legacy_paycheck_sync(
                headless=headless,
                batch_size=25,
                progress_callback=update_sync_progress,
            )
        except Exception as e:
            from .scraper import _scrub_portal_url
            update_sync_progress(0, "Error", _scrub_portal_url(e), False)
        finally:
            sync_in_progress = False


@app.post("/api/paychecks/sync-legacy")
def trigger_legacy_paycheck_sync(background_tasks: BackgroundTasks, req: Optional[PaycheckSyncRequest] = None):
    if sync_in_progress:
        return JSONResponse(status_code=409, content={"message": "A sync is already in progress"})
    headless = True if req is None else req.headless
    background_tasks.add_task(_execute_legacy_paycheck_sync, headless)
    return {
        "message": "Legacy paycheck archive sync started in background",
        "headless": headless,
    }


@app.get("/api/auth/status")
def auth_status():
    """Checks if active login session exists in .portal_session."""
    return check_auth_status()


def _execute_login():
    global sync_in_progress
    with sync_lock:
        sync_in_progress = True
        update_sync_progress(10, "Awaiting Login", "Opening browser window... Please complete your portal login/2FA.", True)
        try:
            res = launch_login_flow(timeout_seconds=180)
            if res.get("success"):
                # On first login (no weeks synced yet), automatically sync all 8+ weeks
                if len(get_all_weeks()) == 0:
                    update_sync_progress(20, "Logged In — Syncing All Weeks", "Login complete! Automatically syncing all 8+ weeks...", False)
                    run_timecard_sync(
                        max_weeks=0,
                        headless=True,
                        sync_timeoff=True,
                        progress_callback=update_sync_progress,
                    )
                else:
                    update_sync_progress(100, "Logged In", "Session saved! You are now authenticated.", False)
            else:
                update_sync_progress(0, "Login Incomplete", res.get("error", "Login incomplete"), True)
        finally:
            sync_in_progress = False


class LogoutRequest(BaseModel):
    clear_data: bool = True


@app.post("/api/auth/logout")
def logout_session(req: Optional[LogoutRequest] = None):
    """Logs out of portal session and optionally clears synced local data."""
    if sync_in_progress:
        return JSONResponse(status_code=409, content={"message": "Cannot log out while a sync is in progress"})
    res = logout_portal_session()
    should_clear = True if req is None else req.clear_data
    if should_clear:
        clear_all_data()
    sync_state["new_timecards"] = []
    sync_state["new_audits"] = []
    sync_state["option_day_alerts"] = []
    update_sync_progress(0, "Logged Out", "Logged out of portal session.", False)
    return res


def update_sync_progress(percent: int, stage: str, message: str, requires_login: bool = False):
    sync_state["percent"] = percent
    sync_state["stage"] = stage
    sync_state["message"] = message
    sync_state["requires_login"] = requires_login


@app.get("/api/status")
def sync_status():
    latest = get_latest_sync_status()
    return {
        "sync_in_progress": sync_in_progress,
        "percent": sync_state.get("percent", 0),
        "stage": sync_state.get("stage", "Idle"),
        "message": sync_state.get("message", ""),
        "requires_login": sync_state.get("requires_login", False),
        "new_timecards": sync_state.get("new_timecards", []),
        "new_audits": sync_state.get("new_audits", []),
        "option_day_alerts": sync_state.get("option_day_alerts", []),
        "latest_log": latest,
    }


def _execute_sync(max_weeks: int, headless: bool, sync_timeoff: bool):
    global sync_in_progress
    with sync_lock:
        sync_in_progress = True
        sync_state["new_timecards"] = []
        sync_state["new_audits"] = []
        sync_state["option_day_alerts"] = []
        update_sync_progress(5, "Starting", "Initializing background sync engine...")
        try:
            res = run_timecard_sync(
                max_weeks=max_weeks,
                headless=headless,
                sync_timeoff=sync_timeoff,
                progress_callback=update_sync_progress,
            )
            if isinstance(res, dict):
                if res.get("new_timecards"):
                    sync_state["new_timecards"] = res["new_timecards"]
                if res.get("new_audits"):
                    sync_state["new_audits"] = res["new_audits"]
                if res.get("option_day_alerts"):
                    sync_state["option_day_alerts"] = res["option_day_alerts"]
        except Exception as e:
            from .scraper import _scrub_portal_url
            update_sync_progress(0, "Error", _scrub_portal_url(e), False)
        finally:
            sync_in_progress = False


@app.post("/api/auth/login")
def start_login_session(background_tasks: BackgroundTasks):
    """Launches visible browser window so user can authenticate upfront."""
    if sync_in_progress:
        return JSONResponse(status_code=409, content={"message": "A browser task is already in progress"})
    background_tasks.add_task(_execute_login)
    return {"message": "Login window launched. Complete 2FA in the browser."}


@app.post("/api/sync")
def trigger_sync(req: SyncRequest, background_tasks: BackgroundTasks):
    if sync_in_progress:
        return JSONResponse(status_code=409, content={"message": "A sync is already in progress"})

    background_tasks.add_task(_execute_sync, req.max_weeks, req.headless, req.sync_timeoff)
    return {
        "message": f"Sync started in background ({'Headless' if req.headless else 'Headed'})",
        "headless": req.headless,
        "max_weeks": req.max_weeks,
    }


@app.get("/api/ota/status")
def get_ota_status():
    return _load_version_metadata()


_ORIG_URLOPEN = urllib.request.urlopen


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _fetch_remote_ota_json(url: str, headers: dict, timeout: float = 4.0) -> Optional[dict]:
    current_url = url
    open_fn = _NO_REDIRECT_OPENER.open if urllib.request.urlopen is _ORIG_URLOPEN else urllib.request.urlopen
    for _ in range(5):
        if not _is_allowed_ota_url(current_url):
            return None
        req = urllib.request.Request(current_url, headers=headers)
        try:
            with open_fn(req, timeout=timeout) as resp:
                final_url_getter = getattr(resp, "geturl", None)
                if callable(final_url_getter):
                    final_url = final_url_getter()
                    if final_url and not _is_allowed_ota_url(final_url):
                        return None
                remote = json.loads(resp.read(65536).decode("utf-8"))
                return remote if isinstance(remote, dict) else None
        except urllib.error.HTTPError as http_err:
            try:
                if http_err.code in (301, 302, 303, 307, 308) and http_err.headers:
                    loc = http_err.headers.get("Location")
                    if loc:
                        current_url = urllib.parse.urljoin(current_url, loc.strip())
                        continue
                return None
            finally:
                try:
                    http_err.close()
                except Exception:
                    pass
        except Exception:
            return None
    return None


@app.post("/api/ota/check")
def check_ota_updates():
    """
    Read-only OTA update check against GitHub version metadata without mutating local files or state.
    """
    local_meta = get_ota_status()
    local_version = str(local_meta.get("version", "2.5.4"))
    try:
        local_build = int(local_meta.get("build", 0) or 0)
    except (TypeError, ValueError):
        local_build = 0
    try:
        local_apk_build = int(local_meta.get("apk_build", local_build) or local_build)
    except (TypeError, ValueError):
        local_apk_build = local_build

    raw_repo = str(local_meta.get("github_repo") or _DEFAULT_REPO).strip()
    repo = raw_repo if _GITHUB_REPO_RE.match(raw_repo) else _DEFAULT_REPO

    ts = int(time.time() * 1000)
    candidate_urls = [
        f"https://github.com/{repo}/releases/latest/download/version.json?t={ts}",
        f"https://raw.githubusercontent.com/{repo}/main/version.json?t={ts}",
        f"https://cdn.jsdelivr.net/gh/{repo}@main/version.json?t={ts}",
    ]
    req_headers = {
        "User-Agent": f"TvC-Web/{local_version}",
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
    }
    default_ota_url = f"https://github.com/{repo}/releases/latest/download/ota_bundle.zip"
    default_apk_url = f"https://github.com/{repo}/releases/latest/download/Timecard-Tracker.apk"

    for url in candidate_urls:
        try:
            remote = _fetch_remote_ota_json(url, req_headers, timeout=4.0)
            if not isinstance(remote, dict):
                continue
            remote_build = int(remote.get("build", 0) or 0)
            remote_apk_build = int(remote.get("apk_build", 0) or 0)
            apk_update_available = remote_apk_build > local_apk_build
            remote_ota_url = str(remote.get("ota_bundle_url") or "").strip()
            remote_apk_url = str(remote.get("apk_url") or "").strip()
            resolved_ota_url = remote_ota_url if _is_allowed_ota_url(remote_ota_url) else default_ota_url
            resolved_apk_url = remote_apk_url if _is_allowed_ota_url(remote_apk_url) else default_apk_url
            if remote_build > local_build:
                return {
                    "status": "OK",
                    "checked_remote": True,
                    "update_available": True,
                    "up_to_date": False,
                    "apk_update_available": apk_update_available,
                    "version": remote.get("version") or local_version,
                    "build": remote_build,
                    "apk_build": remote_apk_build,
                    "current_version": local_version,
                    "current_build": local_build,
                    "ota_bundle_url": resolved_ota_url,
                    "apk_url": resolved_apk_url,
                    "ota_sha256": remote.get("ota_sha256", ""),
                    "apk_sha256": remote.get("apk_sha256", ""),
                    "notes": remote.get("release_notes", ""),
                }
            return {
                "status": "OK",
                "checked_remote": True,
                "update_available": False,
                "up_to_date": True,
                "apk_update_available": apk_update_available,
                "apk_url": resolved_apk_url,
                "version": local_version,
                "build": local_build,
            }
        except Exception:
            continue

    return {
        "status": "OK",
        "checked_remote": False,
        "update_available": False,
        "up_to_date": True,
        "apk_update_available": False,
        "version": local_version,
        "build": local_build,
    }


@app.get("/sw.js")
def serve_service_worker():
    sw_file = os.path.join(STATIC_DIR, "sw.js")
    if os.path.exists(sw_file):
        return FileResponse(
            sw_file,
            media_type="application/javascript",
            headers={
                "Service-Worker-Allowed": "/",
                "Cache-Control": "no-cache, must-revalidate",
            },
        )
    raise HTTPException(status_code=404, detail="Service worker not found")


# Mount static assets
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def serve_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        return FileResponse(index_file)
    return {"message": "Timecard Tracker API is running."}
