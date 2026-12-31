"""
Playwright-based Paycheck Scraper for Dayforce Earnings & 2020-2025 Legacy Paycheck Archive.
Supports reusing an already-open Chromium Page from run_timecard_sync() to eliminate
a redundant browser cold start on paycheck days, or launching standalone when called directly.
"""
import logging
import os
import time
from typing import Any, Callable, Dict, Optional

from playwright.sync_api import BrowserContext, Page, Route, sync_playwright

from . import portal_selectors as SEL
from .database import (
    get_paycheck_ids_with_details,
    init_db,
    log_sync_complete,
    log_sync_start,
    trigger_full_vault_sync,
    upsert_paychecks,
)
from .paycheck_parser import (
    parse_dayforce_earnings_html,
    parse_dayforce_statement_detail_html,
    parse_legacy_paychecks_details_html,
    parse_legacy_paychecks_list_html,
)

logger = logging.getLogger("tvc.paychecks")


def _run_dayforce_on_page(
    page: Page,
    headless: bool,
    max_details: int,
    sync_vault: bool,
    expand_all_months: bool,
    sync_id: int,
    notify: Callable[[int, str, str, bool], None],
    portal_url: str,
    earnings_hash: str,
    goto_fn: Callable,
    dom_fragment_fn: Callable,
    scrub_fn: Callable,
) -> Dict[str, Any]:
    notify(15, "Connecting", "Opening Dayforce SSO portal...")
    goto_fn(page, portal_url, timeout=60000, retries=2, notify_fn=notify, percent=15, stage="Connecting")

    deadline = time.time() + 45.0
    reached_dayforce = False
    while time.time() < deadline:
        curr_url = (page.url or "").lower()
        if "dayforcehcm.com" in curr_url and "/mydayforce/" in curr_url:
            reached_dayforce = True
            break
        if "view-paycheck-dayforce" in curr_url:
            try:
                launched = page.evaluate("""
                    () => {
                        const links = Array.from(document.querySelectorAll('a[href]'));
                        for (const a of links) {
                            const h = (a.href || '').toLowerCase();
                            const t = (a.innerText || '').trim().toLowerCase();
                            if (h.includes('dayforcehcm.com') || h.includes('mydayforce') || t.includes('view paycheck') || t.includes('launch') || t.includes('go to dayforce')) {
                                a.removeAttribute('target');
                                window.location.href = a.href;
                                return true;
                            }
                        }
                        return false;
                    }
                """)
                if launched:
                    time.sleep(1.5)
                    continue
            except Exception:
                pass
        try:
            kmsi = page.locator(SEL.MS_KMSI_YES_BTN)
            if kmsi.count() > 0 and kmsi.first.is_visible():
                kmsi.first.click()
                time.sleep(1.0)
                continue
        except Exception:
            pass
        if headless and (
            "login.microsoftonline.com" in curr_url
            or "/welcome" in curr_url
            or page.locator("input[name='loginfmt'], input[type='password']").count() > 0
        ):
            if time.time() > deadline - 35.0:
                msg = "Session expired. Please log in first before syncing paychecks."
                notify(0, "Login Required", msg, requires_login=True)
                log_sync_complete(sync_id, "FAILED", msg, 0)
                return {"success": False, "requires_login": True, "error": msg}
        time.sleep(0.8)

    if not reached_dayforce:
        msg = "Timed out waiting for Dayforce SSO redirect."
        notify(0, "Failed", msg, requires_login=True)
        log_sync_complete(sync_id, "FAILED", msg, 0)
        return {"success": False, "requires_login": True, "error": msg}

    notify(30, "Opening Earnings", "Navigating to Dayforce Earnings statements...")
    page.evaluate(
        "(h) => { if (window.location.hash !== h) { window.location.hash = h; try { window.dispatchEvent(new HashChangeEvent('hashchange')); } catch(e) {} } }",
        earnings_hash,
    )

    try:
        page.wait_for_selector(SEL.DAYFORCE_GRID_ROW, timeout=8000)
    except Exception:
        try:
            page.evaluate("""
                () => {
                    const direct = document.querySelector('#earnings-2-anchor, #wallet-earnings-widget-view-earnings-statement');
                    if (direct) { direct.click(); return true; }
                    const els = Array.from(document.querySelectorAll('a, button, [role="button"]'));
                    for (const el of els) {
                        const t = (el.innerText || '').trim().toLowerCase();
                        if (t === 'earnings' || t === 'view earnings statement') {
                            el.click();
                            return true;
                        }
                    }
                    return false;
                }
            """)
            page.wait_for_selector("#dgrid_0 .dgrid-row", timeout=18000)
        except Exception:
            msg = "Earnings grid (#dgrid_0) did not load in time."
            notify(0, "Failed", msg)
            log_sync_complete(sync_id, "FAILED", msg, 0)
            return {"success": False, "error": msg}

    if expand_all_months:
        notify(45, "Expanding Months", "Expanding all 12 months of pay statements...")
        for _ in range(16):
            res = page.evaluate("""
                () => {
                    const before = document.querySelectorAll('#dgrid_0 .dgrid-row').length;
                    const rows = document.querySelectorAll('#dgrid_0 .dgrid-row.dgrid-collapsableRow');
                    let count = 0;
                    for (const row of rows) {
                        const collapsed = row.querySelector('.dgrid-expando-icon.ui-icon-triangle-1-e');
                        const btn = row.querySelector('button.dgrid-cell-tree-button');
                        if (collapsed && btn) {
                            btn.click();
                            count++;
                        }
                    }
                    return { clicked: count, before: before };
                }
            """)
            if not res or not res.get("clicked"):
                break
            try:
                page.wait_for_function(
                    "(prev) => document.querySelectorAll('#dgrid_0 .dgrid-row').length !== prev",
                    arg=res.get("before", 0),
                    timeout=500,
                )
            except Exception:
                pass
    else:
        notify(50, "Checking Latest Paycheck", "Scanning newest month on Dayforce...")

    grid_html = dom_fragment_fn(page, SEL.DAYFORCE_GRID_ROOT)
    statements = parse_dayforce_earnings_html(grid_html)
    upsert_paychecks(statements)
    notify(60, "Statements Loaded", f"Found {len(statements)} pay statements. Loading breakdowns...")

    existing_detail_ids = get_paycheck_ids_with_details()
    needed_statements = [
        s for s in statements[:max_details]
        if str(s.get("statement_id") or "") not in existing_detail_ids
    ]
    details_fetched = 0
    detail_target = len(needed_statements)
    for idx in range(detail_target):
        stmt = needed_statements[idx]
        pct = min(92, 60 + int(((idx + 1) / max(1, detail_target)) * 30))
        notify(pct, f"Statement {idx + 1} of {detail_target}", f"Loading breakdown for {stmt['pay_date']}...")
        try:
            clicked_row = page.evaluate("""
                (stmtId) => {
                    const btns = document.querySelectorAll('#dgrid_0 button.linkButtonClass');
                    for (const b of btns) {
                        if ((b.textContent || '').includes(stmtId)) {
                            b.click();
                            return true;
                        }
                    }
                    return false;
                }
            """, stmt["statement_id"])
            if not clicked_row:
                continue
            page.evaluate("""
                () => {
                    const tabs = Array.from(document.querySelectorAll('.slideOutPanel .dijitTab, .slideOutPanel [role="tab"]'));
                    for (const t of tabs) {
                        const tt = (t.innerText || '').trim().toLowerCase();
                        if (tt.includes('statement') || tt.includes('earnings')) {
                            t.click();
                            return true;
                        }
                    }
                    return false;
                }
            """)
            statement_img = ""
            for _ in range(8):
                time.sleep(0.5)
                img_res = page.evaluate("""
                    () => {
                        try {
                            const canvases = Array.from(document.querySelectorAll('#SlideOutPanel_2 .pdf-canvas-container canvas, .slideOutPanel .pdf-canvas-container canvas, .slideOutPanel canvas')).filter(c => c.width > 120 && c.height > 120);
                            if (!canvases.length) return '';
                            const maxW = 920;
                            let totalH = 0;
                            const drawList = [];
                            for (const c of canvases.slice(0, 3)) {
                                const scale = c.width > maxW ? (maxW / c.width) : 1;
                                const w = Math.round(c.width * scale);
                                const h = Math.round(c.height * scale);
                                drawList.push({ c, w, h });
                                totalH += h;
                            }
                            if (totalH <= 0) return '';
                            const outW = Math.max(...drawList.map(i => i.w));
                            const out = document.createElement('canvas');
                            out.width = outW;
                            out.height = totalH;
                            const ctx = out.getContext('2d');
                            ctx.fillStyle = '#ffffff';
                            ctx.fillRect(0, 0, outW, totalH);
                            let y = 0;
                            for (const item of drawList) {
                                ctx.drawImage(item.c, 0, y, item.w, item.h);
                                y += item.h;
                            }
                            try {
                                const sample = ctx.getImageData(0, 0, Math.min(outW, 400), Math.min(totalH, 400)).data;
                                let hasInk = false;
                                for (let p = 0; p < sample.length; p += 16) {
                                    if (sample[p] < 245 || sample[p + 1] < 245 || sample[p + 2] < 245) { hasInk = true; break; }
                                }
                                if (!hasInk) return '';
                            } catch (e2) {}
                            return out.toDataURL('image/jpeg', 0.72);
                        } catch (e) { return ''; }
                    }
                """)
                if isinstance(img_res, str) and img_res.startswith("data:image/"):
                    statement_img = img_res
                    break

            page.evaluate("""
                () => {
                    const tabs = Array.from(document.querySelectorAll('.slideOutPanel .dijitTab, .slideOutPanel [role="tab"]'));
                    for (const t of tabs) {
                        if ((t.innerText || '').trim().toLowerCase().includes('summary')) {
                            t.click();
                            return true;
                        }
                    }
                    return false;
                }
            """)
            try:
                page.wait_for_selector(SEL.DAYFORCE_SUMMARY_BREAKDOWN, timeout=6000)
            except Exception:
                pass
            detail_parsed = parse_dayforce_statement_detail_html(
                page.content(),
                fallback_statement_id=stmt["statement_id"],
                fallback_pay_date=stmt["pay_date"],
                fallback_check_type=stmt["check_type"],
            )
            if detail_parsed:
                if statement_img:
                    detail_parsed.setdefault("details", {})["statement_image"] = statement_img
                upsert_paychecks([detail_parsed])
                details_fetched += 1
        except Exception as det_ex:
            logger.warning("Failed fetching detail for %s: %s", stmt.get("statement_id"), scrub_fn(det_ex))

    if sync_vault:
        try:
            trigger_full_vault_sync()
        except Exception as v_ex:
            logger.warning("Paycheck vault sync warning: %s", v_ex)

    msg = f"Synced {len(statements)} paychecks ({details_fetched} full breakdowns)!"
    notify(100, "Complete", msg)
    log_sync_complete(sync_id, "SUCCESS", msg, len(statements))
    return {
        "success": True,
        "paychecks_synced": len(statements),
        "details_fetched": details_fetched,
    }


def run_paycheck_sync(
    headless: bool = True,
    max_details: int = 6,
    progress_callback: Optional[Callable[[int, str, str, bool], None]] = None,
    sync_vault: bool = True,
    expand_all_months: bool = True,
    existing_page: Optional[Page] = None,
) -> Dict[str, Any]:
    """
    Navigates through the portal SSO entry URL to Dayforce Earnings, expands months in #dgrid_0,
    extracts statement summaries and breakdowns, and persists to SQLite + Vault.
    Reuses `existing_page` when supplied to avoid a second Chromium cold start.
    """
    from .scraper import (
        DAYFORCE_EARNINGS_HASH,
        PAYCHECK_PORTAL_URL,
        SESSION_DIR,
        _get_dom_fragment,
        _goto_with_retry,
        _scrub_portal_url,
    )

    def notify(percent: int, stage: str, message: str, requires_login: bool = False):
        logger.info("[Paychecks %d%%] %s: %s", percent, stage, message)
        if progress_callback:
            try:
                progress_callback(percent, stage, message, requires_login)
            except Exception:
                pass

    init_db()
    sync_id = log_sync_start()
    os.makedirs(SESSION_DIR, exist_ok=True)

    if existing_page is not None:
        try:
            return _run_dayforce_on_page(
                page=existing_page,
                headless=headless,
                max_details=max_details,
                sync_vault=sync_vault,
                expand_all_months=expand_all_months,
                sync_id=sync_id,
                notify=notify,
                portal_url=PAYCHECK_PORTAL_URL,
                earnings_hash=DAYFORCE_EARNINGS_HASH,
                goto_fn=_goto_with_retry,
                dom_fragment_fn=_get_dom_fragment,
                scrub_fn=_scrub_portal_url,
            )
        except Exception as e:
            err_msg = f"Paycheck sync error: {_scrub_portal_url(e)}"
            notify(0, "Error", err_msg)
            log_sync_complete(sync_id, "FAILED", err_msg, 0)
            return {"success": False, "error": err_msg}

    notify(5, "Starting Paycheck Sync", "Launching background engine for Dayforce Earnings...")
    with sync_playwright() as p:
        try:
            context: BrowserContext = p.chromium.launch_persistent_context(
                user_data_dir=SESSION_DIR,
                headless=headless,
                viewport={"width": 1280, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as launch_err:
            msg = f"Failed to launch browser engine: {_scrub_portal_url(launch_err)}"
            notify(0, "Error", msg)
            log_sync_complete(sync_id, "FAILED", msg, 0)
            return {"success": False, "error": msg}

        page: Page = context.pages[0] if context.pages else context.new_page()

        def route_filter(route: Route):
            if route.request.resource_type in ["image", "media", "font"]:
                route.abort()
            else:
                route.continue_()

        page.route("**/*", route_filter)
        try:
            return _run_dayforce_on_page(
                page=page,
                headless=headless,
                max_details=max_details,
                sync_vault=sync_vault,
                expand_all_months=expand_all_months,
                sync_id=sync_id,
                notify=notify,
                portal_url=PAYCHECK_PORTAL_URL,
                earnings_hash=DAYFORCE_EARNINGS_HASH,
                goto_fn=_goto_with_retry,
                dom_fragment_fn=_get_dom_fragment,
                scrub_fn=_scrub_portal_url,
            )
        except Exception as e:
            err_msg = f"Paycheck sync error: {_scrub_portal_url(e)}"
            notify(0, "Error", err_msg)
            log_sync_complete(sync_id, "FAILED", err_msg, 0)
            return {"success": False, "error": err_msg}
        finally:
            try:
                context.close()
            except Exception:
                pass


def _run_legacy_on_page(
    page: Page,
    headless: bool,
    batch_size: int,
    sync_vault: bool,
    sync_id: int,
    notify: Callable[[int, str, str, bool], None],
    legacy_url: str,
    goto_fn: Callable,
    scrub_fn: Callable,
) -> Dict[str, Any]:
    notify(12, "Connecting", "Opening Legacy Paycheck Archive...")
    goto_fn(page, legacy_url, timeout=60000, retries=2, notify_fn=notify, percent=12, stage="Connecting")

    deadline = time.time() + 45.0
    list_ready = False
    while time.time() < deadline:
        curr_url = (page.url or "").lower()
        if page.locator(SEL.LEGACY_CHECK_ROW).count() > 0:
            list_ready = True
            break
        try:
            kmsi = page.locator(SEL.MS_KMSI_YES_BTN)
            if kmsi.count() > 0 and kmsi.first.is_visible():
                kmsi.first.click()
                time.sleep(1.0)
                continue
        except Exception:
            pass
        if headless and (
            "login.microsoftonline.com" in curr_url
            or page.locator("input[name='loginfmt'], input[type='password']").count() > 0
        ):
            if time.time() > deadline - 35.0:
                msg = "Session expired. Please log in first before syncing legacy paychecks."
                notify(0, "Login Required", msg, requires_login=True)
                log_sync_complete(sync_id, "FAILED", msg, 0)
                return {"success": False, "requires_login": True, "error": msg}
        time.sleep(0.8)

    if not list_ready:
        msg = "Timed out waiting for Legacy Paycheck Archive list to load."
        notify(0, "Failed", msg, requires_login=True)
        log_sync_complete(sync_id, "FAILED", msg, 0)
        return {"success": False, "requires_login": True, "error": msg}

    list_html = page.content()
    all_dtos = parse_legacy_paychecks_list_html(list_html)
    existing_detail_ids = get_paycheck_ids_with_details()
    missing_dtos = [
        d for d in all_dtos
        if str(d.get("statement_id") or d.get("CheckNumber") or "") not in existing_detail_ids
    ]
    total_found = len(all_dtos)
    total_missing = len(missing_dtos)
    if total_missing == 0:
        msg = f"All {total_found} legacy paychecks are already saved in Archive!"
        notify(100, "Complete", msg)
        log_sync_complete(sync_id, "SUCCESS", msg, total_found)
        return {"success": True, "paychecks_synced": 0, "total_available": total_found}

    notify(22, "Legacy Archive Loaded", f"Found {total_found} historical paychecks ({total_missing} new to sync)...")
    synced_total = 0
    step = max(1, min(int(batch_size or 25), 50))
    for start in range(0, total_missing, step):
        chunk = missing_dtos[start:start + step]
        payload_dtos = [
            {
                "CheckNumber": d["CheckNumber"],
                "CheckDt": d["CheckDt"],
                "PayEndDt": d["PayEndDt"],
            }
            for d in chunk
        ]
        end = min(start + step, total_missing)
        pct = min(94, 24 + int((end / max(1, total_missing)) * 68))
        notify(pct, "Syncing Legacy Paychecks", f"Fetching paychecks {start + 1}-{end} of {total_missing}...")
        try:
            batch_html = page.evaluate(
                """
                async (dtos) => {
                    const r1 = await fetch('/ViewPayCheckDetails/LoadPage', {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: {
                            'Content-Type': 'application/json; charset=utf-8',
                            'X-Requested-With': 'XMLHttpRequest'
                        },
                        body: JSON.stringify({ checkDetailsItemDtos: dtos, sDate: '', tDate: '' })
                    });
                    const data = await r1.json();
                    if (!data || !data.redirectTo) return '';
                    const r2 = await fetch(data.redirectTo, { method: 'GET', credentials: 'same-origin' });
                    return await r2.text();
                }
                """,
                payload_dtos,
            )
            if isinstance(batch_html, str) and batch_html.strip():
                parsed_records = parse_legacy_paychecks_details_html(batch_html)
                if parsed_records:
                    upsert_paychecks(parsed_records)
                    synced_total += len(parsed_records)
        except Exception as batch_ex:
            logger.warning("Legacy batch %d-%d warning: %s", start + 1, end, scrub_fn(batch_ex))

    if sync_vault:
        try:
            trigger_full_vault_sync()
        except Exception as v_ex:
            logger.warning("Legacy vault sync warning: %s", v_ex)

    msg = f"Synced {synced_total} legacy paycheck(s) into Archive ({total_found} total available)!"
    notify(100, "Complete", msg)
    log_sync_complete(sync_id, "SUCCESS", msg, synced_total)
    return {
        "success": True,
        "paychecks_synced": synced_total,
        "total_available": total_found,
    }


def run_legacy_paycheck_sync(
    headless: bool = True,
    batch_size: int = 25,
    progress_callback: Optional[Callable[[int, str, str, bool], None]] = None,
    sync_vault: bool = True,
    existing_page: Optional[Page] = None,
) -> Dict[str, Any]:
    """
    Syncs historical paychecks (2020-2025) from the legacy paycheck archive portal in fast batches.
    Reuses `existing_page` when supplied to avoid a redundant Chromium cold start.
    """
    from .scraper import (
        LEGACY_PAYCHECK_PORTAL_URL,
        SESSION_DIR,
        _goto_with_retry,
        _scrub_portal_url,
    )

    def notify(percent: int, stage: str, message: str, requires_login: bool = False):
        logger.info("[Legacy Paychecks %d%%] %s: %s", percent, stage, message)
        if progress_callback:
            try:
                progress_callback(percent, stage, message, requires_login)
            except Exception:
                pass

    init_db()
    sync_id = log_sync_start()
    os.makedirs(SESSION_DIR, exist_ok=True)

    if existing_page is not None:
        try:
            return _run_legacy_on_page(
                page=existing_page,
                headless=headless,
                batch_size=batch_size,
                sync_vault=sync_vault,
                sync_id=sync_id,
                notify=notify,
                legacy_url=LEGACY_PAYCHECK_PORTAL_URL,
                goto_fn=_goto_with_retry,
                scrub_fn=_scrub_portal_url,
            )
        except Exception as e:
            err_msg = f"Legacy paycheck sync error: {_scrub_portal_url(e)}"
            notify(0, "Error", err_msg)
            log_sync_complete(sync_id, "FAILED", err_msg, 0)
            return {"success": False, "error": err_msg}

    notify(5, "Starting Legacy Sync", "Connecting to Legacy Paycheck Archive...")
    with sync_playwright() as p:
        try:
            context: BrowserContext = p.chromium.launch_persistent_context(
                user_data_dir=SESSION_DIR,
                headless=headless,
                viewport={"width": 1280, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as launch_err:
            msg = f"Failed to launch browser engine: {_scrub_portal_url(launch_err)}"
            notify(0, "Error", msg)
            log_sync_complete(sync_id, "FAILED", msg, 0)
            return {"success": False, "error": msg}

        page: Page = context.pages[0] if context.pages else context.new_page()

        def route_filter(route: Route):
            if route.request.resource_type in ["image", "media", "font"]:
                route.abort()
            else:
                route.continue_()

        page.route("**/*", route_filter)
        try:
            return _run_legacy_on_page(
                page=page,
                headless=headless,
                batch_size=batch_size,
                sync_vault=sync_vault,
                sync_id=sync_id,
                notify=notify,
                legacy_url=LEGACY_PAYCHECK_PORTAL_URL,
                goto_fn=_goto_with_retry,
                scrub_fn=_scrub_portal_url,
            )
        except Exception as e:
            err_msg = f"Legacy paycheck sync error: {_scrub_portal_url(e)}"
            notify(0, "Error", err_msg)
            log_sync_complete(sync_id, "FAILED", err_msg, 0)
            return {"success": False, "error": err_msg}
        finally:
            try:
                context.close()
            except Exception:
                pass
