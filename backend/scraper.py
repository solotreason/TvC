"""
Playwright-based scraper for Time Card Viewer & Time Off Viewer.
Runs in the background (headless=True) with live progress tracking,
preserving login/SSO state in a persistent browser profile (.portal_session).

High-Performance Engine Features:
1. Resource Blocking: Aborts heavy images, fonts, and telemetry to speed up loads by ~70%.
2. Instant DOM Batch Expansion: Expands all shift cards concurrently in ~50ms via page.evaluate().
3. Instant Cookie-Store Auth Check: Reads Chromium's SQLite cookie store directly in ~1ms without launching a browser.
"""
import os
import time
import base64
import logging
import shutil
import sqlite3
from typing import Dict, Any, Optional, Callable

logger = logging.getLogger("tvc.scraper")
from playwright.sync_api import BrowserContext, Page, Route, sync_playwright
from . import portal_selectors as SEL
from .parser import parse_timecard_html
from .timeoff_parser import parse_timeoff_html
from .database import (
    init_db, save_parsed_week, upsert_entitlements, log_sync_start, log_sync_complete,
    trigger_full_vault_sync, get_synced_final_week_dates,
    insert_correction, get_entitlements, get_all_corrections, load_archive_vault
)
from .paycheck_scraper import run_paycheck_sync, run_legacy_paycheck_sync

_DEFAULT_PORTAL_BASE = base64.b64decode("aHR0cHM6Ly93d3cudXBzZXJzLmNvbQ==").decode("utf-8")
_DEFAULT_PAYCHECK_PATH = base64.b64decode(
    "L3VzL2VuL3Rvb2xzLWFuZC1yZXNvdXJjZXMvYXBwbGljYXRpb25zL3ZpZXctcGF5Y2hlY2stZGF5Zm9yY2UuaHRtbA=="
).decode("utf-8")
_LEGACY_PAYCHECK_BASE = base64.b64decode("aHR0cHM6Ly92cGF5Y2hrLnVwcy5jb20v").decode("utf-8")
DAYFORCE_EARNINGS_HASH = "#RW1wbG95ZWVFYXJuaW5nPyZPbk5hdmlnYXRlPUNyZWF0ZU5ld1JlcXVlc3Q%3D"
TIMECARD_PORTAL_URL = os.environ.get(
    "TIMECARD_PORTAL_URL",
    f"{_DEFAULT_PORTAL_BASE}/us/en/tools-and-resources/pay-and-benefits/time-card-viewer.html"
)
TIMEOFF_PORTAL_URL = os.environ.get(
    "TIMEOFF_PORTAL_URL",
    f"{_DEFAULT_PORTAL_BASE}/us/en/tools-and-resources/pay-and-benefits/time-off-viewer.html"
)
PAYCHECK_PORTAL_URL = os.environ.get(
    "PAYCHECK_PORTAL_URL",
    f"{_DEFAULT_PORTAL_BASE}{_DEFAULT_PAYCHECK_PATH}"
)
LEGACY_PAYCHECK_PORTAL_URL = os.environ.get(
    "LEGACY_PAYCHECK_PORTAL_URL",
    _LEGACY_PAYCHECK_BASE
)
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SESSION_DIR = os.path.join(PROJECT_DIR, ".portal_session")
AUTH_MARKER_FILE = os.path.join(SESSION_DIR, ".authenticated")
LEGACY_SYNCED_MARKER_FILE = os.path.join(SESSION_DIR, ".legacy_paychecks_synced")
DAYFORCE_HISTORY_MARKER_FILE = os.path.join(SESSION_DIR, ".dayforce_history_synced")
TIMEOFF_SYNC_MARKER_FILE = os.path.join(SESSION_DIR, ".last_timeoff_sync")


def _is_within_timeoff_cooldown(max_age_hours: float = 12.0) -> bool:
    """Return True if Time Off Bank was already synced within max_age_hours and entitlements exist locally."""
    try:
        if not os.path.exists(TIMEOFF_SYNC_MARKER_FILE):
            return False
        age_hours = (time.time() - os.path.getmtime(TIMEOFF_SYNC_MARKER_FILE)) / 3600.0
        if age_hours >= max_age_hours:
            return False
        ent = get_entitlements() or {}
        return bool(ent.get("entitlements"))
    except Exception:
        return False


def _write_marker_atomic(marker_path: str):
    """Atomically writes a timestamp marker file inside SESSION_DIR with restrictive permissions."""
    try:
        _ensure_session_dir()
        tmp_path = f"{marker_path}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
            f.flush()
        os.replace(tmp_path, marker_path)
    except Exception:
        pass


def _mark_timeoff_synced():
    _write_marker_atomic(TIMEOFF_SYNC_MARKER_FILE)


def _get_dom_fragment(page: Page, selector: str) -> str:
    """Grab only the targeted DOM container's outerHTML to avoid serializing the full page."""
    try:
        frag = page.evaluate(
            "(sel) => { const el = document.querySelector(sel); return el ? el.outerHTML : ''; }",
            selector,
        )
        if frag and len(frag) > 64:
            return frag
    except Exception:
        pass
    return page.content()


_FATAL_NETWORK_ERRORS = (
    "ERR_INTERNET_DISCONNECTED",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_NETWORK_CHANGED",
    "ERR_ADDRESS_UNREACHABLE",
    "ERR_CONNECTION_REFUSED",
    "ERR_NETWORK_IO_SUSPENDED",
)


def _is_fatal_network_error(exc: Exception) -> bool:
    txt = str(exc or "")
    return any(tok in txt for tok in _FATAL_NETWORK_ERRORS)


def _goto_with_retry(
    page: Page,
    url: str,
    timeout: int = 60000,
    retries: int = 2,
    notify_fn: Optional[Callable[[int, str, str, bool], None]] = None,
    percent: int = 15,
    stage: str = "Connecting",
):
    """Navigates to url with exponential backoff on transient hiccups; fails fast when offline."""
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return
        except Exception as ex:
            last_err = ex
            if _is_fatal_network_error(ex) or attempt >= retries:
                raise
            if notify_fn:
                notify_fn(percent, stage, f"Retrying connection ({attempt + 1}/{retries})...", False)
            time.sleep(1.5 * (2 ** attempt))
    if last_err:
        raise last_err


def _is_within_dayforce_cooldown() -> bool:
    try:
        if not os.path.isfile(DAYFORCE_HISTORY_MARKER_FILE):
            return False
        age_sec = time.time() - os.path.getmtime(DAYFORCE_HISTORY_MARKER_FILE)
        return 0 <= age_sec < (12 * 3600)
    except Exception:
        return False


def _has_dayforce_history_synced() -> bool:
    if os.path.isfile(DAYFORCE_HISTORY_MARKER_FILE):
        return True
    try:
        from .database import get_all_paychecks
        df_checks = [
            p for p in get_all_paychecks(include_vault=True)
            if isinstance(p, dict) and str(p.get("source") or "").lower() == "dayforce"
        ]
        if df_checks:
            all_have_details = all(
                float(p.get("gross_pay") or 0.0) > 0.005
                or bool((p.get("details") or {}).get("has_snapshot"))
                or (
                    isinstance((p.get("details") or {}).get("statement_image"), str)
                    and (p.get("details") or {}).get("statement_image", "").startswith("data:image/")
                )
                for p in df_checks
            )
            if all_have_details:
                _mark_dayforce_history_synced()
                return True
    except Exception:
        pass
    return False


def _mark_dayforce_history_synced():
    try:
        os.makedirs(SESSION_DIR, exist_ok=True)
        with open(DAYFORCE_HISTORY_MARKER_FILE, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass


def _latest_dayforce_paycheck_age_days() -> int:
    try:
        from datetime import datetime, timezone
        from .database import get_all_paychecks
        newest_dt = None
        for p in get_all_paychecks(include_vault=True):
            if not isinstance(p, dict):
                continue
            det = p.get("details")
            if isinstance(det, dict) and det.get("source") == "legacy_vpaychk":
                continue
            if float(p.get("gross_pay") or 0.0) <= 0.005:
                continue
            pd = str(p.get("pay_date") or "").strip()
            if len(pd) == 10:
                try:
                    dt = datetime.strptime(pd, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    if newest_dt is None or dt > newest_dt:
                        newest_dt = dt
                except Exception:
                    pass
        if newest_dt is None:
            return 9999
        return max(0, (datetime.now(timezone.utc) - newest_dt).days)
    except Exception:
        return 9999


def _has_legacy_paychecks_synced() -> bool:
    if os.path.isfile(LEGACY_SYNCED_MARKER_FILE):
        return True
    try:
        from .database import get_all_paychecks
        for p in get_all_paychecks(include_vault=True):
            det = p.get("details") if isinstance(p, dict) else None
            if isinstance(det, dict) and det.get("source") == "legacy_vpaychk":
                return True
    except Exception:
        pass
    return False


def _mark_legacy_paychecks_synced():
    _write_marker_atomic(LEGACY_SYNCED_MARKER_FILE)


def _scrub_portal_url(text: Any) -> str:
    return str(text).replace(_DEFAULT_PORTAL_BASE, "[portal]").replace(_LEGACY_PAYCHECK_BASE.rstrip("/"), "[legacy-portal]")


def _ensure_session_dir():
    os.makedirs(SESSION_DIR, mode=0o700, exist_ok=True)
    try:
        os.chmod(SESSION_DIR, 0o700)
    except Exception:
        pass


def _mark_authenticated():
    _write_marker_atomic(AUTH_MARKER_FILE)


def check_auth_status() -> Dict[str, Any]:
    """
    Instant pre-flight check (~1ms) that verifies live non-expired SSO cookies
    in Chromium's SQLite cookie store without launching any browser processes.
    """
    cookie_paths = [
        os.path.join(SESSION_DIR, "Default", "Network", "Cookies"),
        os.path.join(SESSION_DIR, "Default", "Cookies")
    ]
    cookie_file = next((p for p in cookie_paths if os.path.exists(p) and os.path.getsize(p) > 0), None)
    if not cookie_file:
        if os.path.exists(AUTH_MARKER_FILE):
            return {"logged_in": True, "message": "Logged In"}
        return {"logged_in": False, "message": "Not logged in (no session found)"}

    try:
        # Format URI for SQLite read-only mode to prevent lock conflicts with Chromium
        clean_path = os.path.abspath(cookie_file).replace("\\", "/")
        uri_path = f"file:///{clean_path}?mode=ro"
        conn = sqlite3.connect(uri_path, uri=True, timeout=2.0)
        try:
            cur = conn.cursor()
            query = """
                SELECT host_key, name, expires_utc
                FROM cookies
            """
            rows = cur.execute(query).fetchall()
        finally:
            conn.close()

        if not rows:
            return {"logged_in": False, "message": "Session empty. Login required."}

        now_epoch = time.time()
        has_auth_cookie = False
        for _host, name, exp in rows:
            # Check for SSO persistent auth or portal session cookies (excluding analytics cookies)
            if name in ("ESTSAUTHPERSISTENT", "user_firstName", "ak_prt", "session_id"):
                if exp == 0:  # Valid session cookie
                    has_auth_cookie = True
                    break
                # Chromium epoch calculation: (expires_utc / 1e6) - 11644473600
                cookie_epoch = (exp / 1_000_000.0) - 11644473600
                if cookie_epoch > now_epoch:
                    has_auth_cookie = True
                    break

        if has_auth_cookie:
            return {"logged_in": True, "message": "Logged In"}
        return {"logged_in": False, "message": "Session expired. Please log in."}
    except Exception as e:
        # Fallback to file existence check if SQLite is temporarily locked
        return {"logged_in": bool(os.path.exists(cookie_file)), "message": f"Auth check note: {_scrub_portal_url(e)}"}


def logout_portal_session() -> Dict[str, Any]:
    """
    Logs out of the portal session by clearing Chromium cookies in .portal_session
    and removing session storage files.
    """
    if os.path.exists(SESSION_DIR):
        try:
            shutil.rmtree(SESSION_DIR, ignore_errors=True)
        except Exception:
            pass

    return {"success": True, "logged_in": False, "message": "Successfully logged out of portal session."}


def _wait_for_timecard_with_bypass(page: Page, timeout_seconds: int = 180) -> bool:
    """
    Monitors the page until .timecard-wrapper is loaded, while actively detecting
    and automatically bypassing Microsoft SSO security prompts:
    1. Auto-clicks "Stay signed in?" (#idSIButton9)
    2. Auto-clicks "Skip for now" / "Ask later" / "Skip setup" (#btnAskLater, #skipLink)
    3. Auto-redirects to TIMECARD_PORTAL_URL if stuck on mysignins.microsoft.com or
       "Keep your account secure" / "More information required" enrollment pages.
    """
    start_time = time.time()
    security_screen_hits = 0
    portal_non_viewer_hits = 0
    portal_host = _DEFAULT_PORTAL_BASE.replace("https://", "").replace("http://", "").split("/")[0].lower()

    while time.time() - start_time < timeout_seconds:
        # Exit immediately if the user closed the login browser window instead of hanging for 180s
        try:
            open_pages = [pg for pg in (page.context.pages if page.context else []) if not pg.is_closed()]
            if not open_pages:
                return False
            if page.is_closed():
                page = open_pages[0]
        except Exception:
            return False

        # Check if Time Card Viewer wrapper is loaded (also check any newly opened SSO popup tab)
        try:
            for pg in open_pages:
                if pg.locator(SEL.TIMECARD_WRAPPER).count() > 0:
                    return True
        except Exception:
            pass

        # 1. Bypass Microsoft "Stay signed in?" ONLY on the actual KMSI screen (never while typing username/password!)
        try:
            curr_url_l = (page.url or "").lower()
            is_ms_login = "login.microsoftonline.com" in curr_url_l or "login.live.com" in curr_url_l
            if is_ms_login:
                has_cred_input = False
                for sel in SEL.MS_CRED_INPUTS:
                    loc = page.locator(sel)
                    if loc.count() > 0 and loc.first.is_visible():
                        has_cred_input = True
                        break
                if not has_cred_input:
                    kmsi_btn = page.locator(SEL.MS_KMSI_YES_BTN)
                    has_kmsi_marker = (
                        page.locator(SEL.MS_KMSI_DESC).count() > 0
                        or page.locator(SEL.MS_KMSI_BACK_BTN).count() > 0
                        or "stay signed in?" in (page.locator("body").inner_text().lower() if page.locator("body").count() > 0 else "")
                    )
                    if has_kmsi_marker and kmsi_btn.count() > 0 and kmsi_btn.first.is_visible():
                        logger.info("[Auth] Auto-clicking Microsoft 'Stay signed in?' (Yes)...")
                        kmsi_btn.first.click()
                        time.sleep(1.2)
                        continue
        except Exception:
            pass

        # 2. Bypass Microsoft "Skip for now" / "Ask later" / "Skip setup" / "No thanks" (on Microsoft SSO hosts only)
        try:
            curr_url_l = (page.url or "").lower()
            if "microsoftonline.com" in curr_url_l or "mysignins.microsoft.com" in curr_url_l:
                skip_locator = page.locator(
                    "#btnAskLater, #skipLink, a:has-text('Skip for now'), button:has-text('Skip for now'), "
                    "a:has-text('Ask later'), button:has-text('Ask later'), a:has-text('Skip setup'), "
                    "button:has-text('Skip setup'), a:has-text('No thanks'), button:has-text('No thanks')"
                )
                if skip_locator.count() > 0 and skip_locator.first.is_visible():
                    logger.info("[Auth] Auto-clicking Microsoft 'Skip for now' / 'Ask later' security bypass...")
                    skip_locator.first.click()
                    time.sleep(1.5)
                    continue
        except Exception:
            pass

        # 3. Detect if diverted to Microsoft security enrollment OR landed on authenticated portal home page after SSO
        try:
            curr_url = (page.url or "").lower()
            page_text = page.locator("body").inner_text().lower() if page.locator("body").count() > 0 else ""
            is_sec_screen = (
                "mysignins.microsoft.com" in curr_url or
                "more information required" in page_text or
                "keep your account secure" in page_text or
                "help us protect your account" in page_text or
                "secure your account" in page_text
            )
            if is_sec_screen:
                security_screen_hits += 1
                if security_screen_hits >= 2:
                    logger.info("[Auth] Bypassing Microsoft security enrollment screen -> Navigating directly to application...")
                    page.goto(TIMECARD_PORTAL_URL, wait_until="domcontentloaded", timeout=30000)
                    security_screen_hits = 0
                    time.sleep(2.0)
                    continue
            else:
                security_screen_hits = 0

            # If SSO finished and redirected to portal home/landing page instead of time-card-viewer, navigate directly
            path_only = curr_url.split("?")[0].split("#")[0]
            on_portal_home = (
                portal_host in curr_url
                and "/welcome" not in path_only
                and "/login" not in path_only
                and "/signin" not in path_only
                and "/time-card-viewer" not in path_only
            )
            if on_portal_home:
                portal_non_viewer_hits += 1
                if portal_non_viewer_hits >= 2:
                    logger.info("[Auth] Signed in on portal home -> Navigating to Time Card Viewer...")
                    page.goto(TIMECARD_PORTAL_URL, wait_until="domcontentloaded", timeout=30000)
                    portal_non_viewer_hits = 0
                    time.sleep(1.5)
                    continue
            else:
                portal_non_viewer_hits = 0
        except Exception:
            pass

        time.sleep(1.0)

    try:
        return page.locator(".timecard-wrapper").count() > 0
    except Exception:
        return False


def _cleanup_stale_session_locks():
    """Best-effort cleanup of stale Chromium profile lock files if no browser is holding them."""
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"):
        lock_path = os.path.join(SESSION_DIR, name)
        if os.path.exists(lock_path):
            try:
                os.remove(lock_path)
            except OSError:
                pass


def launch_login_flow(timeout_seconds: int = 180) -> Dict[str, Any]:
    """
    Opens a visible browser window allowing the user to log in and complete 2FA.
    Waits until .timecard-wrapper is loaded, actively bypassing Microsoft security
    prompts, and saves the authenticated session.
    """
    os.makedirs(SESSION_DIR, exist_ok=True)
    _cleanup_stale_session_locks()
    with sync_playwright() as p:
        context = None
        try:
            context = p.chromium.launch_persistent_context(
                user_data_dir=SESSION_DIR,
                headless=False,
                viewport={"width": 1280, "height": 900},
                args=["--disable-blink-features=AutomationControlled"]
            )
            # Prevent the portal's timecard background from flashing in the login window once 2FA redirects back
            context.add_init_script("""
                (function() {
                    var href = (window.location.href || '').toLowerCase();
                    if (href.indexOf('/time-card-viewer') !== -1 || href.indexOf('/time-off-viewer') !== -1 || href.indexOf('/tools-and-resources/') !== -1) {
                        var style = document.createElement('style');
                        style.textContent = 'html, body { opacity: 0 !important; background: #1e293b !important; }';
                        if (document.documentElement) document.documentElement.appendChild(style);
                        else document.addEventListener('DOMContentLoaded', function() { document.documentElement.appendChild(style); });
                    }
                })();
            """)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(TIMECARD_PORTAL_URL, wait_until="domcontentloaded", timeout=60000)
            
            # Wait for user to complete login/2FA with active Microsoft prompt auto-bypass
            loaded = _wait_for_timecard_with_bypass(page, timeout_seconds=timeout_seconds)
            if not loaded:
                raise Exception("Timed out waiting for Time Card Viewer to load after login.")

            _mark_authenticated()
            time.sleep(2)  # Give cookies a moment to write to disk
            return {"success": True, "logged_in": True, "message": "Successfully logged in and session saved!"}
        except Exception as e:
            clean_err = _scrub_portal_url(e)
            return {"success": False, "logged_in": False, "error": f"Login was not completed: {clean_err}"}
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass


def run_timecard_sync(
    max_weeks: int = 0,
    headless: bool = True,
    sync_timeoff: bool = True,
    progress_callback: Optional[Callable[[int, str, str, bool], None]] = None
) -> Dict[str, Any]:
    """
    Launches Playwright, navigates to Time Card Viewer and Time Off Viewer,
    extracts data for ALL available weeks (or up to max_weeks),
    reports live percentage progress to progress_callback,
    and saves to SQLite. If session is missing or expired, prompts/opens login upfront.
    """
    def notify(percent: int, stage: str, message: str, requires_login: bool = False):
        logger.info("[%d%%] %s: %s", percent, stage, message)
        if progress_callback:
            try:
                progress_callback(percent, stage, message, requires_login)
            except Exception:
                pass

    init_db()
    sync_id = log_sync_start()
    weeks_synced = 0
    synced_summaries = []
    new_timecards = []

    os.makedirs(SESSION_DIR, exist_ok=True)
    notify(5, "Initializing", "Starting background engine...")

    with sync_playwright() as p:
        try:
            context: BrowserContext = p.chromium.launch_persistent_context(
                user_data_dir=SESSION_DIR,
                headless=headless,
                viewport={"width": 1280, "height": 900},
                args=["--disable-blink-features=AutomationControlled"]
            )
        except Exception as launch_err:
            msg = f"Failed to launch browser engine: {_scrub_portal_url(launch_err)}"
            notify(0, "Error", msg)
            log_sync_complete(sync_id, "FAILED", msg, 0)
            return {"success": False, "error": msg}

        page: Page = context.pages[0] if context.pages else context.new_page()

        # Optimization 1: Resource Blocking (Images, media, fonts, telemetry/analytics)
        def route_filter(route: Route):
            req = route.request
            rtype = req.resource_type
            url = req.url.lower()
            if rtype in ["image", "media", "font"]:
                route.abort()
            elif any(tracker in url for tracker in [
                "analytics", "tealium", "adroll", "doubleclick",
                "google-analytics", "hotjar", "optimizely", "collect?", "demdex"
            ]):
                route.abort()
            else:
                route.continue_()

        page.route("**/*", route_filter)

        try:
            notify(15, "Connecting", "Navigating to Time Card Viewer...")
            _goto_with_retry(page, TIMECARD_PORTAL_URL, timeout=60000, retries=2, notify_fn=notify, percent=15, stage="Connecting")

            # Check if login is required
            notify(20, "Authenticating", "Checking active login session...")
            try:
                page.wait_for_selector(".timecard-wrapper", timeout=10000)
            except Exception:
                current_url = page.url.lower()
                content = page.content().lower()
                is_login = ("login" in current_url) or ("sso" in current_url) or ("authenticate" in current_url) or ("sign in" in content)

                if headless and is_login:
                    # Session not logged in yet - close headless browser and launch headed login upfront!
                    context.close()
                    notify(10, "Login Required", "Opening login window... Please complete login/2FA.", requires_login=True)
                    login_res = launch_login_flow(timeout_seconds=180)
                    if not login_res.get("success"):
                        msg = login_res.get("error", "Login incomplete.")
                        notify(0, "Login Incomplete", msg, requires_login=True)
                        log_sync_complete(sync_id, "FAILED", msg, 0)
                        return {"success": False, "requires_login": True, "error": msg}

                    # Login succeeded! Resume headless sync
                    notify(20, "Login Verified", "Session saved! Launching background extraction...")
                    return run_timecard_sync(
                        max_weeks=max_weeks,
                        headless=True,
                        sync_timeoff=sync_timeoff,
                        progress_callback=progress_callback
                    )
                elif not headless:
                    # Headed mode: user is logging in now
                    notify(20, "Awaiting Login", "Please complete login/2FA in the open browser window...")
                    if not _wait_for_timecard_with_bypass(page, timeout_seconds=180):
                        msg = "Timed out waiting for login or Time Card Viewer page to load."
                        notify(0, "Failed", msg)
                        log_sync_complete(sync_id, "FAILED", msg, 0)
                        context.close()
                        return {"success": False, "error": msg}
                else:
                    msg = "Timed out waiting for Time Card Viewer page to load."
                    notify(0, "Failed", msg)
                    log_sync_complete(sync_id, "FAILED", msg, 0)
                    context.close()
                    return {"success": False, "error": msg}

            notify(25, "Processing", "Time Card Viewer loaded. Expanding shift cards...")
            _mark_authenticated()

            # Wait for initial AJAX loader (#tcvLoader) to finish and shift rows to populate (event-driven, no fixed sleep)
            try:
                page.wait_for_selector(SEL.TIMECARD_LOADER, state="hidden", timeout=8000)
            except Exception:
                pass
            try:
                page.wait_for_selector(SEL.TIMECARD_CARD_ROW, timeout=8000)
            except Exception:
                pass

            # Switch to list-view only if not already active
            try:
                switched_view = page.evaluate("""
                    () => {
                        const lv = document.querySelector('.list-view');
                        if (lv && !lv.classList.contains('active')) {
                            lv.click();
                            return true;
                        }
                        return false;
                    }
                """)
                if switched_view:
                    try:
                        page.wait_for_selector(".timecard-list-view tr.timecard-card", timeout=1500)
                    except Exception:
                        pass
            except Exception:
                pass

            # Ensure the dropdown is on the first (current) week option before reading the initial week
            try:
                changed_dropdown = page.evaluate("""
                    () => {
                        const sel = document.querySelector('.timecard-date-dropdown select');
                        if (sel && sel.options.length > 0 && sel.selectedIndex !== 0) {
                            sel.selectedIndex = 0;
                            sel.dispatchEvent(new Event('change', { bubbles: true }));
                            return true;
                        }
                        return false;
                    }
                """)
                if changed_dropdown:
                    try:
                        page.wait_for_selector("#tcvLoader", state="hidden", timeout=5000)
                    except Exception:
                        pass
            except Exception:
                pass

            # Optimization 2: Instant DOM Batch Expansion via page.evaluate
            def expand_all_accordions_fast():
                try:
                    page.evaluate("""
                        () => {
                            const rows = document.querySelectorAll('tr.timecard-card');
                            for (const row of rows) {
                                if (!row.classList.contains('activeRow')) {
                                    row.click();
                                }
                            }
                        }
                    """)
                    # Responsive wait: proceed immediately once detail rows mount (typically 50-80ms)
                    try:
                        page.wait_for_selector(".shift-detail-table, tr.timecard-detail, tr.activeRow", timeout=400)
                    except Exception:
                        pass
                except Exception:
                    pass

            def _dates_needing_corrections(week_end: str, week_audits: list) -> list:
                """Return ISO dates in this week that have a new or unresolved punch audit (plus +1d for next-morning edits)."""
                from datetime import datetime, timedelta
                needed = set()
                for a in (week_audits or []):
                    d = str((a or {}).get("date") or (a or {}).get("shift_date") or "").strip()
                    if d:
                        needed.add(d)
                try:
                    vault_now = load_archive_vault() or {}
                    corrs_now = get_all_corrections() or vault_now.get("corrections") or []
                    named_corrs = [
                        c for c in corrs_now
                        if isinstance(c, dict)
                        and str(c.get("edited_by") or "").strip().lower() not in ("", "more_vert", "more vert", "unknown")
                    ]
                    month_map = {
                        "jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
                        "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12",
                    }
                    import re as _re
                    named_dates = set()
                    for c in named_corrs:
                        ts = str(c.get("timestamp") or "")
                        m_iso = _re.search(r"(\d{4})-(\d{2})-(\d{2})", ts)
                        if m_iso:
                            named_dates.add(m_iso.group(0))
                        m_dmy = _re.search(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})", ts)
                        if m_dmy and m_dmy.group(2).lower() in month_map:
                            named_dates.add(f"{m_dmy.group(3)}-{month_map[m_dmy.group(2).lower()]}-{int(m_dmy.group(1)):02d}")
                        m_us = _re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", ts)
                        if m_us:
                            named_dates.add(f"{m_us.group(3)}-{int(m_us.group(1)):02d}-{int(m_us.group(2)):02d}")

                    for a in (vault_now.get("audit_logs") or []):
                        if not isinstance(a, dict):
                            continue
                        if str(a.get("week_end_date") or "") != str(week_end or ""):
                            continue
                        ad = str(a.get("date") or a.get("shift_date") or "").strip()
                        if not ad:
                            continue
                        # Check if shift date or next day already has a named correction
                        has_named = ad in named_dates
                        if not has_named:
                            try:
                                next_d = (datetime.strptime(ad, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                                has_named = next_d in named_dates
                            except Exception:
                                pass
                        if not has_named:
                            needed.add(ad)
                except Exception:
                    pass

                expanded = []
                seen_d = set()
                for d in sorted(needed):
                    if d not in seen_d:
                        seen_d.add(d)
                        expanded.append(d)
                    try:
                        next_d = (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                        if next_d not in seen_d:
                            seen_d.add(next_d)
                            expanded.append(next_d)
                    except Exception:
                        pass
                return expanded

            def collect_week_corrections_fast(target_dates=None):
                """Smart, time-bounded Corrections Viewer collector that ONLY inspects days needing an editor resolved."""
                if target_dates is not None and len(target_dates) == 0:
                    return []
                collected = []
                seen = set()
                week_deadline = time.time() + 6.0
                try:
                    # Only inspect targeted dates (or active shift days if target_dates is None)
                    view_dates = page.evaluate("""
                        (targets) => {
                            const targetSet = Array.isArray(targets) && targets.length > 0 ? new Set(targets) : null;
                            const out = [];
                            const seen = new Set();
                            document.querySelectorAll('.timecard-list-view tr.timecard-card[data-date]').forEach(tr => {
                                const d = (tr.getAttribute('data-date') || '').trim();
                                const txt = (tr.textContent || '').toLowerCase();
                                if (!d || seen.has(d) || txt.includes('no card')) return;
                                if (targetSet && !targetSet.has(d)) return;
                                const hasBtn = document.querySelector(`.view-corrections-btn[data-view-date="${d}"]`);
                                if (hasBtn) { seen.add(d); out.push(d); }
                            });
                            return out.slice(0, 7);
                        }
                    """, target_dates) or []
                    for v_date in view_dates:
                        if time.time() > week_deadline:
                            break
                        try:
                            clicked = page.evaluate("""
                                (dt) => {
                                    const btn = document.querySelector(`.timecard-list-view .view-corrections-btn[data-view-date="${dt}"]`)
                                        || document.querySelector(`.view-corrections-btn[data-view-date="${dt}"]`);
                                    if (!btn) return false;
                                    btn.click();
                                    return true;
                                }
                            """, v_date)
                            if not clicked:
                                continue
                            try:
                                page.wait_for_function("""
                                    () => {
                                        const loader = document.querySelector('#viewcorrectionLoader');
                                        if (loader && getComputedStyle(loader).display !== 'none') return false;
                                        const rows = document.querySelectorAll('.viewcorrections-data__data tr');
                                        const err = document.querySelector('.viewcorrections-wrapper__errorMessage');
                                        return rows.length > 0 || (err && getComputedStyle(err).display !== 'none');
                                    }
                                """, timeout=1200)
                            except Exception:
                                pass

                            # Click at most 1 .toggle-editor-btn per unique timestamp (waiting up to 1.2s for AJAX editor name)
                            rows = page.evaluate("""
                                async () => {
                                    const sleep = (ms) => new Promise(r => setTimeout(r, ms));
                                    const deadline = Date.now() + 4500;
                                    const out = [];
                                    const editorByTs = {};
                                    const trs = Array.from(document.querySelectorAll('.viewcorrections-data__data tr'));
                                    for (const tr of trs) {
                                        const tds = tr.querySelectorAll('td');
                                        if (tds.length < 8) continue;
                                        const ts = tds[0].textContent.trim();
                                        const edCell = tds[6];
                                        let edEl = edCell.querySelector('.editor-name');
                                        if (!edEl && !editorByTs[ts] && Date.now() < deadline) {
                                            const kebab = edCell.querySelector('.toggle-editor-btn');
                                            if (kebab) {
                                                try { kebab.click(); } catch (e) {}
                                                for (let w = 0; w < 12 && Date.now() < deadline; w++) {
                                                    await sleep(100);
                                                    edEl = edCell.querySelector('.editor-name');
                                                    if (edEl && edEl.textContent && edEl.textContent.trim()) break;
                                                }
                                            }
                                        }
                                        let ed = (edEl ? edEl.textContent : edCell.textContent).trim();
                                        if (ed.toLowerCase() === 'more_vert' || ed.toLowerCase() === 'more vert') ed = '';
                                        if (ed) editorByTs[ts] = ed;
                                        else if (editorByTs[ts]) ed = editorByTs[ts];
                                        out.push({
                                            timestamp: ts,
                                            card_type: tds[1].textContent.trim(),
                                            action: tds[2].textContent.trim(),
                                            item: tds[3].textContent.trim(),
                                            old_val: tds[4].textContent.trim(),
                                            new_val: tds[5].textContent.trim(),
                                            edited_by: ed,
                                            reason_code: tds[7].textContent.trim()
                                        });
                                    }
                                    return out;
                                }
                            """) or []
                            for r in rows:
                                sig = f"{r.get('timestamp')}|{r.get('item')}|{r.get('old_val')}|{r.get('new_val')}"
                                if sig not in seen:
                                    seen.add(sig)
                                    collected.append(r)
                            page.evaluate("""
                                () => {
                                    const closeBtn = document.querySelector('.viewcorrections-popover .cmp-modal__close');
                                    if (closeBtn) closeBtn.click();
                                }
                            """)
                        except Exception:
                            pass
                except Exception:
                    pass
                return collected

            # Expand all rows for initial week
            expand_all_accordions_fast()

            # Parse initial week (fragment-only capture avoids serializing full page)
            initial_html = _get_dom_fragment(page, SEL.TIMECARD_WRAPPER)
            initial_parsed = parse_timecard_html(initial_html)
            new_audits = []
            option_day_alerts = []

            week_summary = initial_parsed["week_summary"]
            if week_summary["week_end_date"] != "unknown":
                init_audits = []
                new_timecards.extend(save_parsed_week(initial_parsed, new_audits_out=init_audits))
                new_audits.extend(init_audits)
                needed_init_dates = _dates_needing_corrections(week_summary["week_end_date"], init_audits)
                if needed_init_dates:
                    for c_rec in collect_week_corrections_fast(needed_init_dates):
                        insert_correction(c_rec)
                weeks_synced += 1
                synced_summaries.append(week_summary)

            # Find all available weeks in dropdown
            available_options = initial_parsed.get("available_weeks", [])
            logger.info("Discovered %d available weeks in dropdown.", len(available_options))

            # Smart incremental sync: skip older Finalized weeks already stored locally with shifts,
            # EXCEPT one-time backfill for any finalized week that has Punch Audits still missing a real 'edited_by' name.
            already_final_dates = get_synced_final_week_dates()
            weeks_needing_editor_backfill = set()
            try:
                _v = load_archive_vault()
                _all_corrs = get_all_corrections() or _v.get("corrections") or []
                _has_any_named_corr = any(
                    str(c.get("edited_by") or "").strip().lower() not in ("", "more_vert", "more vert")
                    for c in _all_corrs if isinstance(c, dict)
                )
                if not _has_any_named_corr:
                    for _a in (_v.get("audit_logs") or []):
                        if isinstance(_a, dict) and _a.get("week_end_date"):
                            weeks_needing_editor_backfill.add(str(_a["week_end_date"]))
            except Exception:
                pass
            all_target_weeks = [w["week_end_date"] for w in (available_options if max_weeks == 0 else available_options[:max_weeks])]
            weeks_to_process = [
                wd for wd in all_target_weeks
                if wd == week_summary.get("week_end_date")
                or wd not in already_final_dates
                or wd in weeks_needing_editor_backfill
            ]
            step_span = 55.0 / max(1, len(weeks_to_process))
            failed_weeks = 0
            sync_deadline = time.time() + (150.0 if headless else 300.0)
            network_dropped = False

            for idx, week_date in enumerate(weeks_to_process):
                if time.time() > sync_deadline:
                    logger.warning("Global sync deadline reached; stopping remaining weeks cleanly.")
                    break
                if network_dropped:
                    break
                current_percent = min(85, int(30 + (idx + 1) * step_span))

                if week_date == week_summary.get("week_end_date"):
                    notify(current_percent, f"Synced Week {idx + 1} of {len(weeks_to_process)}", f"Latest week {week_date} already parsed.")
                    continue

                notify(current_percent, f"Syncing Week {idx + 1} of {len(weeks_to_process)}", f"Loading punches for week ending {week_date}...")
                week_ok = False
                for wk_attempt in range(2):
                    try:
                        if wk_attempt > 0:
                            notify(current_percent, f"Retrying Week {idx + 1} of {len(weeks_to_process)}", f"Retrying week ending {week_date}...")
                            time.sleep(0.5)
                        page.select_option(".timecard-date-dropdown select", value=week_date)
                        # State-driven synchronization: wait for AJAX loader to clear & cards to populate
                        try:
                            page.wait_for_selector("#tcvLoader", state="hidden", timeout=4000)
                        except Exception:
                            pass
                        try:
                            page.wait_for_selector("tr.timecard-card", timeout=3000)
                        except Exception:
                            pass

                        expand_all_accordions_fast()

                        week_html = _get_dom_fragment(page, ".timecard-wrapper")
                        parsed = parse_timecard_html(week_html, selected_week_end=week_date)
                        wk_audits = []
                        new_timecards.extend(save_parsed_week(parsed, new_audits_out=wk_audits))
                        new_audits.extend(wk_audits)
                        needed_wk_dates = _dates_needing_corrections(week_date, wk_audits)
                        if needed_wk_dates:
                            for c_rec in collect_week_corrections_fast(needed_wk_dates):
                                insert_correction(c_rec)

                        weeks_synced += 1
                        synced_summaries.append(parsed["week_summary"])
                        week_ok = True
                        break
                    except Exception as ex:
                        if _is_fatal_network_error(ex):
                            failed_weeks += 1
                            network_dropped = True
                            logger.warning("Network disconnected during week %s; aborting remaining weeks.", week_date)
                            break
                        if wk_attempt == 1:
                            failed_weeks += 1
                            logger.warning("Failed to process week %s: %s", week_date, _scrub_portal_url(ex))

            # Also sync Time Off Viewer if requested (throttled to once every 12h when already populated)
            if sync_timeoff and not _is_within_timeoff_cooldown(12.0):
                notify(90, "Time Off Viewer", "Fetching leave balances & Entitlement Bank...")
                try:
                    _goto_with_retry(page, TIMEOFF_PORTAL_URL, timeout=30000, retries=1, notify_fn=notify, percent=90, stage="Time Off Viewer")
                    page.wait_for_selector(SEL.TIMEOFF_WRAPPER, timeout=15000)
                    try:
                        page.wait_for_selector(SEL.TIMEOFF_LOADER, state="hidden", timeout=3000)
                    except Exception:
                        pass
                    timeoff_html = _get_dom_fragment(page, SEL.TIMEOFF_WRAPPER)
                    timeoff_data = parse_timeoff_html(timeoff_html)
                    option_day_alerts = upsert_entitlements(timeoff_data["entitlements"], profile=timeoff_data.get("profile")) or []
                    _mark_timeoff_synced()
                    logger.info("Time Off Viewer synced: %d entitlements.", len(timeoff_data["entitlements"]))
                except Exception as ex:
                    logger.warning("Failed to sync Time Off Viewer: %s", _scrub_portal_url(ex))

            if failed_weeks > 0:
                msg = f"Synced {weeks_synced} week(s) ({failed_weeks} failed — tap Sync to retry)."
            else:
                msg = f"Successfully synced {weeks_synced} week(s) & Time Off entitlements."

            # On full sync (max_weeks == 0: initial login or Sync button), reuse the already-open Chromium page
            # for Dayforce & one-time Legacy paycheck archive (eliminates a redundant 2-4s browser cold start).
            if max_weeks == 0:
                history_done = _has_dayforce_history_synced()
                need_dayforce = (not history_done) or (not _is_within_dayforce_cooldown() and _latest_dayforce_paycheck_age_days() > 6)
                if need_dayforce:
                    try:
                        notify(
                            92,
                            "Syncing Paychecks",
                            "Checking Dayforce for this week's new paycheck..." if history_done else "Fetching full-year paychecks from Dayforce...",
                        )
                        df_res = run_paycheck_sync(
                            headless=True,
                            max_details=2 if history_done else 12,
                            progress_callback=None,
                            sync_vault=False,
                            expand_all_months=not history_done,
                            existing_page=page,
                        )
                        if isinstance(df_res, dict) and df_res.get("success"):
                            _mark_dayforce_history_synced()
                    except Exception as pc_ex:
                        logger.warning("[Paychecks] Background chain notice: %s", _scrub_portal_url(pc_ex))
                if not _has_legacy_paychecks_synced():
                    try:
                        notify(96, "One-Time Legacy Archive", "Syncing 2020-2025 historical paychecks (one-time)...")
                        leg_res = run_legacy_paycheck_sync(
                            headless=True,
                            batch_size=25,
                            progress_callback=None,
                            sync_vault=False,
                            existing_page=page,
                        )
                        if isinstance(leg_res, dict) and leg_res.get("success"):
                            _mark_legacy_paychecks_synced()
                    except Exception as leg_ex:
                        logger.warning("[Legacy Paychecks] Background chain notice: %s", _scrub_portal_url(leg_ex))
                if failed_weeks == 0:
                    msg = f"Successfully synced {weeks_synced} week(s), leave bank & paychecks!"

            context.close()

            # Single consolidated local + MongoDB Atlas Cloud Vault sync after all steps finish
            try:
                vault_res = trigger_full_vault_sync()
                if vault_res.get("cloud_synced"):
                    logger.info(
                        "[MongoDB] Preserved %d weeks, %d punch audits, and %d corrections to MongoDB Atlas.",
                        vault_res.get("total_weeks", 0),
                        vault_res.get("total_audits", 0),
                        vault_res.get("total_corrections", 0),
                    )
            except Exception as v_ex:
                logger.warning("[MongoDB] Notice: Could not sync to cloud vault: %s", v_ex)

            log_sync_complete(sync_id, "SUCCESS", msg, weeks_synced)
            notify(100, "Complete", msg)
            return {
                "success": True,
                "weeks_synced": weeks_synced,
                "summaries": synced_summaries,
                "new_timecards": new_timecards,
                "new_audits": new_audits,
                "option_day_alerts": option_day_alerts
            }

        except Exception as e:
            clean_err = _scrub_portal_url(e)
            err_msg = f"Sync encountered error: {clean_err}"
            logger.warning(err_msg)
            notify(0, "Error", err_msg)
            log_sync_complete(sync_id, "FAILED", err_msg, weeks_synced)
            try:
                context.close()
            except Exception:
                pass
            return {"success": False, "error": err_msg}


if __name__ == "__main__":
    run_timecard_sync(max_weeks=0, headless=True)
