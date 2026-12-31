"""
Database layer for Timecard Tracker using SQLite.
Stores weeks, shifts, shift breakdowns, corrections, time off entitlements,
and audit logs for tracking mid-week punch and pay changes.
"""
import sqlite3
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

logger = logging.getLogger("tvc.database")
DB_SCHEMA_VERSION = 1
ACTIVE_WEEK_LIMIT = 8
DB_FILE = os.environ.get(
    "TIMECARD_DB_FILE",
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "timecard.db")
)
ARCHIVE_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "archive", "timecard_archive.json")


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE, timeout=15.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA cache_size = -8000;")  # 8MB memory page cache for fast lookups
        conn.execute("PRAGMA temp_store = MEMORY;")
        return conn
    except Exception:
        conn.close()
        raise


def optimize_db():
    """Runs SQLite query-planner optimization after sync writes."""
    conn = None
    try:
        conn = get_connection()
        conn.execute("PRAGMA optimize;")
    except Exception as ex:
        logger.debug("PRAGMA optimize skipped: %s", ex)
    finally:
        if conn is not None:
            conn.close()


def init_db():
    conn = get_connection()
    try:
        with conn:
            conn.executescript("""
        CREATE TABLE IF NOT EXISTS weeks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            week_end_date TEXT UNIQUE NOT NULL,
            status TEXT DEFAULT 'Final',
            gross_pay REAL DEFAULT 0.0,
            total_hours REAL DEFAULT 0.0,
            last_updated_source TEXT,
            synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            week_end_date TEXT NOT NULL,
            date TEXT NOT NULL,
            day_name TEXT,
            pay_code TEXT,
            start_time_dec REAL,
            start_time_clock TEXT,
            is_late INTEGER DEFAULT 0,
            end_time_dec REAL,
            end_time_clock TEXT,
            meal_unpaid_hours REAL DEFAULT 0.0,
            pay_rate REAL DEFAULT 0.0,
            total_hours REAL DEFAULT 0.0,
            gross_pay REAL DEFAULT 0.0,
            UNIQUE(week_end_date, date),
            FOREIGN KEY (week_end_date) REFERENCES weeks(week_end_date) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS shift_details (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shift_date TEXT NOT NULL,
            trans_type TEXT,
            op_type TEXT,
            center TEXT,
            sort TEXT,
            activity TEXT,
            rate REAL DEFAULT 0.0,
            st_hrs REAL DEFAULT 0.0,
            st_amt REAL DEFAULT 0.0,
            ot_hrs REAL DEFAULT 0.0,
            ot_amt REAL DEFAULT 0.0,
            dt_hrs REAL DEFAULT 0.0,
            dt_amt REAL DEFAULT 0.0,
            eq_type TEXT,
            griev_num TEXT,
            flat_amt REAL DEFAULT 0.0
        );

        CREATE TABLE IF NOT EXISTS corrections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            card_type TEXT,
            action TEXT,
            item TEXT,
            old_val TEXT,
            new_val TEXT,
            edited_by TEXT,
            reason_code TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(timestamp, item, old_val, new_val, edited_by)
        );

        CREATE TABLE IF NOT EXISTS sync_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            finished_at TIMESTAMP,
            status TEXT NOT NULL,
            message TEXT,
            weeks_synced INTEGER DEFAULT 0
        );

        -- Audit log for detecting retroactive/mid-week punch or pay modifications
        CREATE TABLE IF NOT EXISTS shift_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            week_end_date TEXT NOT NULL,
            date TEXT NOT NULL,
            field_name TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            diff_num REAL DEFAULT 0.0,
            detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- Entitlements Bank (Vacation, Sick, Option Week, Option Day, etc.)
        CREATE TABLE IF NOT EXISTS entitlements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timeoff_type TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            available_time REAL DEFAULT 0.0,
            time_basis TEXT,
            next_earn_date TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS employee_profile (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            emp_id TEXT,
            emp_name TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS paychecks (
            statement_id TEXT PRIMARY KEY,
            pay_date TEXT NOT NULL,
            pay_period TEXT DEFAULT '',
            check_type TEXT DEFAULT 'Normal',
            gross_pay REAL DEFAULT 0.0,
            pre_tax_deductions REAL DEFAULT 0.0,
            taxes REAL DEFAULT 0.0,
            deductions REAL DEFAULT 0.0,
            net_pay REAL DEFAULT 0.0,
            total_hours REAL DEFAULT 0.0,
            ytd_gross REAL DEFAULT 0.0,
            ytd_net REAL DEFAULT 0.0,
            details_json TEXT DEFAULT '{}',
            synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- Performance Indexes
        CREATE INDEX IF NOT EXISTS idx_shifts_week ON shifts(week_end_date);
        CREATE INDEX IF NOT EXISTS idx_shift_details_date ON shift_details(shift_date);
        CREATE INDEX IF NOT EXISTS idx_shift_audit_date ON shift_audit_log(date);
        CREATE INDEX IF NOT EXISTS idx_shift_audit_week ON shift_audit_log(week_end_date);
        CREATE INDEX IF NOT EXISTS idx_corrections_time ON corrections(timestamp);
        CREATE INDEX IF NOT EXISTS idx_paychecks_pay_date ON paychecks(pay_date);
        """)
            _apply_schema_migrations(conn)
    finally:
        conn.close()


def _apply_schema_migrations(conn: sqlite3.Connection):
    """Lightweight PRAGMA user_version migration runner for safe forward schema updates."""
    cur_ver = int(conn.execute("PRAGMA user_version;").fetchone()[0] or 0)
    if cur_ver < DB_SCHEMA_VERSION:
        # Version 1: Baseline schema + indexes established above.
        # Add future incremental ALTER TABLE migrations here gated by `if cur_ver < 2: ...`
        conn.execute(f"PRAGMA user_version = {DB_SCHEMA_VERSION};")
        logger.info("SQLite schema initialized/migrated from v%d to v%d.", cur_ver, DB_SCHEMA_VERSION)


def upsert_week(week_data: Dict[str, Any], conn: Optional[sqlite3.Connection] = None):
    """Insert or update week record (reuses caller's transaction connection when provided)."""
    sql = """
        INSERT INTO weeks (week_end_date, status, gross_pay, total_hours, last_updated_source, synced_at)
        VALUES (:week_end_date, :status, :gross_pay, :total_hours, :last_updated_source, CURRENT_TIMESTAMP)
        ON CONFLICT(week_end_date) DO UPDATE SET
            status = excluded.status,
            gross_pay = excluded.gross_pay,
            total_hours = excluded.total_hours,
            last_updated_source = excluded.last_updated_source,
            synced_at = CURRENT_TIMESTAMP
    """
    if conn is not None:
        conn.execute(sql, week_data)
        return
    local_conn = get_connection()
    try:
        with local_conn:
            local_conn.execute(sql, week_data)
    finally:
        local_conn.close()


def is_excluded_alert_pay_code(pay_code: Optional[str], details: Optional[List[Dict[str, Any]]] = None) -> bool:
    """Returns True for pay codes that must never trigger alerts (e.g., VACATION - EMPLOYEE PREPAID)."""
    raw = (pay_code or "").strip().upper()
    if "VACATION - EMPLOYEE PREPAID" in raw or ("VACATION" in raw and "PREPAID" in raw):
        return True
    if details:
        for det in details:
            if not isinstance(det, dict):
                continue
            t = f"{det.get('trans_type', '')} {det.get('activity', '')}".strip().upper()
            if "VACATION - EMPLOYEE PREPAID" in t or ("VACATION" in t and "PREPAID" in t):
                return True
    return False


def is_option_day_pay_code(pay_code: Optional[str], details: Optional[List[Dict[str, Any]]] = None) -> bool:
    """Returns True if the shift pay_code or detail rows indicate an Option Day or Option Week."""
    if is_excluded_alert_pay_code(pay_code, details):
        return False
    raw = (pay_code or "").strip().upper()
    if (
        any(tok in raw for tok in ("OPTION", "OPT DAY", "OPTDAY", "OPT WK", "OPT WEEK"))
        or raw in ("OPT", "OPW")
        or raw.startswith(("OPT ", "OPW "))
    ):
        return True
    if details:
        for det in details:
            if not isinstance(det, dict):
                continue
            trans_code = str(det.get("trans_type") or "").strip().upper()
            act_code = str(det.get("activity") or "").strip().upper()
            t = f"{trans_code} {act_code}".strip()
            if (
                trans_code in ("OPT", "OPW")
                or act_code in ("OPT", "OPW")
                or any(tok in t for tok in ("OPTION", "OPT DAY", "OPTDAY", "OPT WK", "OPT WEEK"))
                or t in ("OPT", "OPW")
                or t.startswith(("OPT ", "OPW "))
            ):
                return True
    return False


def is_holiday_pay_code(pay_code: Optional[str], details: Optional[List[Dict[str, Any]]] = None) -> bool:
    """Returns True if the shift pay_code or detail rows indicate Holiday / Holiday Pay."""
    if is_excluded_alert_pay_code(pay_code, details):
        return False
    raw = (pay_code or "").strip().upper()
    if (
        any(tok in raw for tok in ("HOLIDAY", "HOL PAY", "PAID HOL", "NON-WORKED HOL"))
        or raw == "HOL"
        or raw.startswith("HOL ")
    ):
        return True
    if details:
        for det in details:
            if not isinstance(det, dict):
                continue
            trans_code = str(det.get("trans_type") or "").strip().upper()
            act_code = str(det.get("activity") or "").strip().upper()
            t = f"{trans_code} {act_code}".strip()
            if (
                trans_code == "HOL"
                or act_code == "HOL"
                or any(tok in t for tok in ("HOLIDAY", "HOL PAY", "PAID HOL", "NON-WORKED HOL"))
                or t == "HOL"
                or t.startswith("HOL ")
            ):
                return True
    return False


def is_shift_completed(shift_row: Optional[Dict[str, Any]]) -> bool:
    """Returns True when a worked shift has start & end punches + hours > 0, OR is a UPS paid Holiday Day Off (non-worked)."""
    if not shift_row:
        return False
    if is_excluded_alert_pay_code(shift_row.get("pay_code"), shift_row.get("details")):
        return False
    has_worked_punches = (
        shift_row.get("start_time_dec") is not None
        and shift_row.get("end_time_dec") is not None
    )
    if has_worked_punches and (shift_row.get("total_hours") or 0.0) > 0.005:
        return True
    # Only alert as UPS Holiday Day Off when it's a non-worked paid holiday (no clock-in/out punches)
    if (
        not has_worked_punches
        and shift_row.get("start_time_dec") is None
        and shift_row.get("end_time_dec") is None
        and is_holiday_pay_code(shift_row.get("pay_code"), shift_row.get("details"))
        and ((shift_row.get("total_hours") or 0.0) > 0.005 or (shift_row.get("gross_pay") or 0.0) > 0.005)
    ):
        return True
    return False


def upsert_shift(
    shift_data: Dict[str, Any],
    new_audits_out: Optional[List[Dict[str, Any]]] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> bool:
    """
    Insert or update daily shift record (reuses caller's transaction connection when provided).
    Audits punch & pay-code changes: Start Time, End Time, Meal/Unpaid, and Pay Code.
    Returns True if this shift represents a newly completed daily timecard
    or a newly posted Option Day for a week that already had shift records.
    """
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()
    is_newly_added_timecard = False
    is_excluded = is_excluded_alert_pay_code(shift_data.get("pay_code"), shift_data.get("details"))

    def _run(c: sqlite3.Connection) -> bool:
        newly_added = False
        week_shift_count = c.execute(
            "SELECT COUNT(*) FROM shifts WHERE week_end_date = ?",
            (shift_data["week_end_date"],)
        ).fetchone()[0]

        existing = c.execute(
            "SELECT * FROM shifts WHERE week_end_date = ? AND date = ?",
            (shift_data["week_end_date"], shift_data["date"])
        ).fetchone()

        existing_dict = dict(existing) if existing else None
        existing_details: List[Dict[str, Any]] = []
        if existing_dict is not None:
            existing_details = [
                dict(r) for r in c.execute(
                    "SELECT trans_type, activity FROM shift_details WHERE shift_date = ?",
                    (shift_data["date"],)
                ).fetchall()
            ]
            existing_dict["details"] = existing_details

        was_excluded = (
            existing_dict is not None
            and is_excluded_alert_pay_code(existing_dict.get("pay_code"), existing_details)
        )
        was_complete_or_opt = (not was_excluded) and (
            is_shift_completed(existing_dict) or (
                existing_dict is not None
                and is_option_day_pay_code(existing_dict.get("pay_code"), existing_details)
            )
        )
        is_complete_or_opt_now = (not is_excluded) and (
            is_shift_completed(shift_data) or is_option_day_pay_code(
                shift_data.get("pay_code"), shift_data.get("details")
            )
        )
        if week_shift_count > 0 and (not was_complete_or_opt) and is_complete_or_opt_now:
            newly_added = True

        if existing and not is_excluded and not was_excluded:
            # 1. Start Time check
            old_start_dec = existing["start_time_dec"]
            new_start_dec = shift_data.get("start_time_dec")
            if old_start_dec is not None and new_start_dec is not None:
                if abs(old_start_dec - new_start_dec) > 0.005:
                    old_clock = existing["start_time_clock"] or f"{old_start_dec:.2f}"
                    new_clock = shift_data.get("start_time_clock") or f"{new_start_dec:.2f}"
                    diff_mins = round((new_start_dec - old_start_dec) * 60)
                    old_val_str = f"{old_clock} ({old_start_dec:.2f})"
                    new_val_str = f"{new_clock} ({new_start_dec:.2f})"
                    c.execute("""
                        INSERT INTO shift_audit_log (week_end_date, date, field_name, old_value, new_value, diff_num)
                        VALUES (?, ?, 'Start Time', ?, ?, ?)
                    """, (
                        shift_data["week_end_date"],
                        shift_data["date"],
                        old_val_str,
                        new_val_str,
                        diff_mins
                    ))
                    if new_audits_out is not None:
                        new_audits_out.append({
                            "week_end_date": shift_data["week_end_date"],
                            "date": shift_data["date"],
                            "field_name": "Start Time",
                            "old_value": old_val_str,
                            "new_value": new_val_str,
                            "diff_num": diff_mins
                        })

            # 2. End Time check
            old_end_dec = existing["end_time_dec"]
            new_end_dec = shift_data.get("end_time_dec")
            if old_end_dec is not None and new_end_dec is not None:
                if abs(old_end_dec - new_end_dec) > 0.005:
                    old_clock = existing["end_time_clock"] or f"{old_end_dec:.2f}"
                    new_clock = shift_data.get("end_time_clock") or f"{new_end_dec:.2f}"
                    diff_mins = round((new_end_dec - old_end_dec) * 60)
                    old_val_str = f"{old_clock} ({old_end_dec:.2f})"
                    new_val_str = f"{new_clock} ({new_end_dec:.2f})"
                    c.execute("""
                        INSERT INTO shift_audit_log (week_end_date, date, field_name, old_value, new_value, diff_num)
                        VALUES (?, ?, 'End Time', ?, ?, ?)
                    """, (
                        shift_data["week_end_date"],
                        shift_data["date"],
                        old_val_str,
                        new_val_str,
                        diff_mins
                    ))
                    if new_audits_out is not None:
                        new_audits_out.append({
                            "week_end_date": shift_data["week_end_date"],
                            "date": shift_data["date"],
                            "field_name": "End Time",
                            "old_value": old_val_str,
                            "new_value": new_val_str,
                            "diff_num": diff_mins
                        })

            # 3. Meal / Unpaid check (only when both old and new records are completed shifts, matching android_bridge.js)
            old_meal = existing["meal_unpaid_hours"] or 0.0
            new_meal = shift_data.get("meal_unpaid_hours") or 0.0
            if (
                old_start_dec is not None
                and new_start_dec is not None
                and old_end_dec is not None
                and new_end_dec is not None
                and abs(old_meal - new_meal) > 0.005
            ):
                diff_mins = round((new_meal - old_meal) * 60)
                old_val_str = f"{old_meal:.2f}h ({round(old_meal*60)}m)"
                new_val_str = f"{new_meal:.2f}h ({round(new_meal*60)}m)"
                c.execute("""
                    INSERT INTO shift_audit_log (week_end_date, date, field_name, old_value, new_value, diff_num)
                    VALUES (?, ?, 'Meal/Unpaid', ?, ?, ?)
                """, (
                    shift_data["week_end_date"],
                    shift_data["date"],
                    old_val_str,
                    new_val_str,
                    diff_mins
                ))
                if new_audits_out is not None:
                    new_audits_out.append({
                        "week_end_date": shift_data["week_end_date"],
                        "date": shift_data["date"],
                        "field_name": "Meal/Unpaid",
                        "old_value": old_val_str,
                        "new_value": new_val_str,
                        "diff_num": diff_mins
                    })

            # 4. Pay Code modification on an already-active shift (e.g. PAY ACTUAL -> SICK / GUARANTEE)
            inactive_codes = {"", "NO WORK", "NO CARD", "PENDING"}
            old_code = str(existing["pay_code"] or "").strip()
            new_code = str(shift_data.get("pay_code") or "").strip()
            old_had_work = (old_start_dec is not None) or float(existing["total_hours"] or 0.0) > 0.0
            new_has_work = (new_start_dec is not None) or float(shift_data.get("total_hours") or 0.0) > 0.0
            if (
                old_had_work
                and new_has_work
                and old_code.upper() not in inactive_codes
                and new_code.upper() not in inactive_codes
                and old_code.upper() != new_code.upper()
            ):
                c.execute("""
                    INSERT INTO shift_audit_log (week_end_date, date, field_name, old_value, new_value, diff_num)
                    VALUES (?, ?, 'Pay Code', ?, ?, 0)
                """, (
                    shift_data["week_end_date"],
                    shift_data["date"],
                    old_code,
                    new_code,
                ))
                if new_audits_out is not None:
                    new_audits_out.append({
                        "week_end_date": shift_data["week_end_date"],
                        "date": shift_data["date"],
                        "field_name": "Pay Code",
                        "old_value": old_code,
                        "new_value": new_code,
                        "diff_num": 0,
                    })

        c.execute("""
            INSERT INTO shifts (
                week_end_date, date, day_name, pay_code,
                start_time_dec, start_time_clock, is_late,
                end_time_dec, end_time_clock, meal_unpaid_hours,
                pay_rate, total_hours, gross_pay
            ) VALUES (
                :week_end_date, :date, :day_name, :pay_code,
                :start_time_dec, :start_time_clock, :is_late,
                :end_time_dec, :end_time_clock, :meal_unpaid_hours,
                :pay_rate, :total_hours, :gross_pay
            )
            ON CONFLICT(week_end_date, date) DO UPDATE SET
                day_name = excluded.day_name,
                pay_code = excluded.pay_code,
                start_time_dec = excluded.start_time_dec,
                start_time_clock = excluded.start_time_clock,
                is_late = excluded.is_late,
                end_time_dec = excluded.end_time_dec,
                end_time_clock = excluded.end_time_clock,
                meal_unpaid_hours = excluded.meal_unpaid_hours,
                pay_rate = excluded.pay_rate,
                total_hours = excluded.total_hours,
                gross_pay = excluded.gross_pay
        """, shift_data)
        return newly_added

    try:
        if owns_conn:
            with conn:
                is_newly_added_timecard = _run(conn)
        else:
            is_newly_added_timecard = _run(conn)
    finally:
        if owns_conn:
            conn.close()
    return is_newly_added_timecard


def replace_shift_details(
    shift_date: str,
    details_list: List[Dict[str, Any]],
    conn: Optional[sqlite3.Connection] = None,
):
    """Replaces shift breakdowns for a specific date using a single batch insert."""
    def _run(c: sqlite3.Connection):
        c.execute("DELETE FROM shift_details WHERE shift_date = ?", (shift_date,))
        if details_list:
            rows = [{**item, "shift_date": shift_date} for item in details_list]
            c.executemany("""
                INSERT INTO shift_details (
                    shift_date, trans_type, op_type, center, sort,
                    activity, rate, st_hrs, st_amt, ot_hrs, ot_amt,
                    dt_hrs, dt_amt, eq_type, griev_num, flat_amt
                ) VALUES (
                    :shift_date, :trans_type, :op_type, :center, :sort,
                    :activity, :rate, :st_hrs, :st_amt, :ot_hrs, :ot_amt,
                    :dt_hrs, :dt_amt, :eq_type, :griev_num, :flat_amt
                )
            """, rows)

    if conn is not None:
        _run(conn)
        return
    local_conn = get_connection()
    try:
        with local_conn:
            _run(local_conn)
    finally:
        local_conn.close()


def save_parsed_week(
    parsed: Dict[str, Any],
    new_audits_out: Optional[List[Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    """
    Persists a parsed week summary, its shifts, shift details, and corrections
    inside a single atomic SQLite transaction.
    Returns any newly detected daily timecard shifts for notifications.
    """
    new_timecards: List[Dict[str, Any]] = []
    week_summary = parsed.get("week_summary") or {}
    week_end_date = week_summary.get("week_end_date", "unknown")
    if week_end_date == "unknown":
        return new_timecards

    conn = get_connection()
    try:
        with conn:
            upsert_week(week_summary, conn=conn)
            for shift in parsed.get("shifts", []):
                if upsert_shift(shift, new_audits_out=new_audits_out, conn=conn):
                    new_timecards.append({
                        "week_end_date": shift.get("week_end_date") or week_end_date,
                        "date": shift.get("date"),
                        "day_name": shift.get("day_name"),
                        "pay_code": shift.get("pay_code", ""),
                        "is_option_day": is_option_day_pay_code(shift.get("pay_code"), shift.get("details")),
                        "start_time_clock": shift.get("start_time_clock"),
                        "end_time_clock": shift.get("end_time_clock"),
                        "total_hours": shift.get("total_hours", 0.0),
                        "gross_pay": shift.get("gross_pay", 0.0)
                    })
                if shift.get("details"):
                    replace_shift_details(shift["date"], shift["details"], conn=conn)

            corrections_list = parsed.get("corrections") or []
            if corrections_list:
                cleaned_corrs = []
                for c in corrections_list:
                    c_copy = dict(c)
                    ed = str(c_copy.get("edited_by") or "").strip()
                    if ed.lower() in ("more_vert", "more vert"):
                        ed = ""
                    c_copy["edited_by"] = ed
                    if ed:
                        conn.execute("""
                            DELETE FROM corrections
                            WHERE timestamp = :timestamp
                              AND item = :item
                              AND old_val = :old_val
                              AND new_val = :new_val
                              AND LOWER(TRIM(COALESCE(edited_by, ''))) IN ('', 'more_vert', 'more vert')
                        """, c_copy)
                    cleaned_corrs.append(c_copy)
                conn.executemany("""
                    INSERT OR IGNORE INTO corrections (
                        timestamp, card_type, action, item, old_val, new_val, edited_by, reason_code
                    ) VALUES (
                        :timestamp, :card_type, :action, :item, :old_val, :new_val, :edited_by, :reason_code
                    )
                """, cleaned_corrs)
    finally:
        conn.close()

    return new_timecards


def insert_correction(corr_data: Dict[str, Any]):
    """Inserts a correction log if not already present."""
    conn = get_connection()
    try:
        with conn:
            conn.execute("""
                INSERT OR IGNORE INTO corrections (
                    timestamp, card_type, action, item, old_val, new_val, edited_by, reason_code
                ) VALUES (
                    :timestamp, :card_type, :action, :item, :old_val, :new_val, :edited_by, :reason_code
                )
            """, corr_data)
    finally:
        conn.close()


def upsert_entitlements(
    entitlements_list: List[Dict[str, Any]],
    profile: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """
    Inserts or updates employee leave entitlements bank.
    Returns any Option Day / Option Week entitlements whose available balance decreased.
    """
    conn = get_connection()
    option_day_usages: List[Dict[str, Any]] = []
    try:
        with conn:
            existing_rows = conn.execute(
                "SELECT timeoff_type, title, available_time, time_basis FROM entitlements"
            ).fetchall()
            existing_map = {r["timeoff_type"]: dict(r) for r in existing_rows}

            if profile and profile.get("emp_id"):
                conn.execute("""
                    INSERT INTO employee_profile (id, emp_id, emp_name, updated_at)
                    VALUES (1, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(id) DO UPDATE SET
                        emp_id = excluded.emp_id,
                        emp_name = excluded.emp_name,
                        updated_at = CURRENT_TIMESTAMP
                """, (profile.get("emp_id"), profile.get("emp_name")))

            for item in entitlements_list:
                t_type = (item.get("timeoff_type") or "").strip().upper()
                title = (item.get("title") or "").strip()
                new_avail = float(item.get("available_time") or 0.0)
                prev = existing_map.get(t_type)
                is_opt_type = t_type in ("OPT", "OPW") or ("OPTION" in title.upper())
                if prev is not None and is_opt_type:
                    old_avail = float(prev.get("available_time") or 0.0)
                    if old_avail > new_avail + 0.005:
                        option_day_usages.append({
                            "is_option_day": True,
                            "from_entitlement_bank": True,
                            "timeoff_type": t_type,
                            "title": title or "Option Day",
                            "old_available": old_avail,
                            "new_available": new_avail,
                            "used_amount": round(old_avail - new_avail, 2),
                            "time_basis": item.get("time_basis") or prev.get("time_basis") or "Days"
                        })

                conn.execute("""
                    INSERT INTO entitlements (timeoff_type, title, available_time, time_basis, next_earn_date, updated_at)
                    VALUES (:timeoff_type, :title, :available_time, :time_basis, :next_earn_date, CURRENT_TIMESTAMP)
                    ON CONFLICT(timeoff_type) DO UPDATE SET
                        title = excluded.title,
                        available_time = excluded.available_time,
                        time_basis = excluded.time_basis,
                        next_earn_date = excluded.next_earn_date,
                        updated_at = CURRENT_TIMESTAMP
                """, item)
    finally:
        conn.close()
    return option_day_usages


def get_entitlements() -> Dict[str, Any]:
    conn = get_connection()
    try:
        prof_cur = conn.execute("SELECT emp_id, emp_name, updated_at FROM employee_profile WHERE id = 1")
        prof = prof_cur.fetchone()

        ent_cur = conn.execute("SELECT * FROM entitlements ORDER BY id ASC")
        entitlements = [dict(r) for r in ent_cur.fetchall()]

        return {
            "profile": dict(prof) if prof else None,
            "entitlements": entitlements
        }
    finally:
        conn.close()


def get_all_audit_logs() -> List[Dict[str, Any]]:
    conn = get_connection()
    try:
        cursor = conn.execute("SELECT * FROM shift_audit_log ORDER BY id DESC LIMIT 100")
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def log_sync_start() -> int:
    conn = get_connection()
    try:
        with conn:
            cursor = conn.execute("INSERT INTO sync_logs (status, message) VALUES ('IN_PROGRESS', 'Sync started')")
            return cursor.lastrowid
    finally:
        conn.close()


def log_sync_complete(sync_id: int, status: str, message: str, weeks_synced: int = 0):
    conn = get_connection()
    try:
        with conn:
            conn.execute("""
                UPDATE sync_logs
                SET finished_at = CURRENT_TIMESTAMP, status = ?, message = ?, weeks_synced = ?
                WHERE id = ?
            """, (status, message, weeks_synced, sync_id))
    finally:
        conn.close()


def get_all_weeks() -> List[Dict[str, Any]]:
    conn = get_connection()
    try:
        cursor = conn.execute("SELECT * FROM weeks ORDER BY week_end_date DESC")
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def get_synced_final_week_dates(newest_final_recheck_hours: float = 12.0) -> set:
    """
    Returns week_end_date values for Finalized weeks already stored with shift rows.
    Throttles re-checking the single newest Final week to once every `newest_final_recheck_hours`
    (default 12h) so repeat syncs during the day only touch 1 week while still catching late edits.
    """
    conn = get_connection()
    try:
        rows = conn.execute("""
            SELECT w.week_end_date, w.status, w.synced_at, COUNT(s.id) AS shift_cnt
            FROM weeks w
            LEFT JOIN shifts s ON s.week_end_date = w.week_end_date
            GROUP BY w.week_end_date
            ORDER BY w.week_end_date DESC
        """).fetchall()
        skip_dates = set()
        checked_newest_final = False
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        for r in rows:
            if r["status"] == "Pending" or (r["shift_cnt"] or 0) <= 0:
                continue
            if not checked_newest_final:
                checked_newest_final = True
                # Skip the newest Final week too if it was already synced within the cooldown window
                synced_raw = str(r["synced_at"] or "").strip()
                if synced_raw and newest_final_recheck_hours > 0:
                    try:
                        synced_dt = datetime.strptime(synced_raw[:19], "%Y-%m-%d %H:%M:%S")
                        age_hours = (now_utc - synced_dt).total_seconds() / 3600.0
                        if 0 <= age_hours < newest_final_recheck_hours:
                            skip_dates.add(r["week_end_date"])
                            continue
                    except Exception:
                        pass
                continue
            skip_dates.add(r["week_end_date"])
        return skip_dates
    finally:
        conn.close()


def get_paycheck_ids_with_details() -> set:
    """
    Returns statement_ids that are already fully synced (have non-zero gross_pay breakdown
    OR a saved PDF statement snapshot, or belong to a Finalized week with details/snapshot)
    so finalized Dayforce paychecks are never re-fetched unnecessarily.
    """
    ids = set()
    for p in get_all_paychecks(include_vault=True):
        sid = str(p.get("statement_id") or "").strip()
        if not sid:
            continue
        det = p.get("details") if isinstance(p.get("details"), dict) else {}
        has_snap = bool(
            det.get("has_snapshot") is True
            or (isinstance(det.get("statement_image"), str) and det["statement_image"].startswith("data:image/"))
        )
        has_gross = float(p.get("gross_pay") or 0.0) > 0.005
        if has_snap or has_gross:
            ids.add(sid)
    return ids


def get_active_and_archived_weeks(limit: int = ACTIVE_WEEK_LIMIT) -> Dict[str, List[Dict[str, Any]]]:
    """
    Splits all stored weeks into the newest `limit` (8) active weeks
    and monthly historical archive weeks (all weeks from previous months,
    finalized weeks, and weeks beyond the 8-week active cap), persisting
    them cumulatively to archive/timecard_archive.json so past months are never lost.
    """
    all_weeks = get_all_weeks()
    active_weeks = all_weeks[:limit]
    newest_month = all_weeks[0]["week_end_date"][:7] if all_weeks else ""
    current_archived = [
        w for idx, w in enumerate(all_weeks)
        if idx >= limit
        or (w.get("week_end_date", "")[:7] < newest_month)
        or (w.get("status") != "Pending" and len(all_weeks) > 1)
    ]

    # Cumulatively merge with persistent archive file so past months (even if purged from DB) are preserved
    saved_archive = load_archive_vault()
    merged_archived_map = {w["week_end_date"]: w for w in saved_archive.get("archived_weeks", [])}
    for w in current_archived:
        merged_archived_map[w["week_end_date"]] = w

    sorted_archived = sorted(merged_archived_map.values(), key=lambda x: x["week_end_date"], reverse=True)

    # Persist newly archived weeks without thrashing disk or re-querying on every read
    saved_details = saved_archive.get("week_details", {})
    new_archived_weeks = [w for w in current_archived if w["week_end_date"] not in saved_details]
    if new_archived_weeks and "test_timecard.db" not in DB_FILE:
        try:
            os.makedirs(os.path.dirname(ARCHIVE_FILE), exist_ok=True)
            for w in new_archived_weeks:
                wed = w["week_end_date"]
                det = get_week_details(wed)
                if det:
                    saved_details[wed] = det
            archive_payload = {
                **saved_archive,
                "archived_weeks": sorted_archived,
                "week_details": saved_details
            }
            _write_archive_vault_atomic(archive_payload)
        except Exception:
            pass

    return {
        "weeks": active_weeks,
        "archived_weeks": sorted_archived
    }


_ARCHIVE_VAULT_CACHE: Dict[str, Any] = {"key": None, "data": None}
_ARCHIVE_FILE_LOCK = threading.Lock()


def _write_archive_vault_atomic(payload: Dict[str, Any]) -> None:
    with _ARCHIVE_FILE_LOCK:
        os.makedirs(os.path.dirname(ARCHIVE_FILE), mode=0o700, exist_ok=True)
        # Maintain a rolling .bak copy of the last known-good archive before replacing primary
        bak_path = f"{ARCHIVE_FILE}.bak"
        if os.path.isfile(ARCHIVE_FILE) and os.path.getsize(ARCHIVE_FILE) > 2:
            try:
                with open(ARCHIVE_FILE, "rb") as src_fp:
                    prev_bytes = src_fp.read()
                bak_fd = os.open(bak_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(bak_fd, "wb") as bak_fp:
                    bak_fp.write(prev_bytes)
                    bak_fp.flush()
            except Exception as bak_ex:
                logger.debug("Rolling archive backup skipped: %s", type(bak_ex).__name__)

        tmp_path = f"{ARCHIVE_FILE}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
        except Exception:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
            raise
        os.replace(tmp_path, ARCHIVE_FILE)
        try:
            os.chmod(ARCHIVE_FILE, 0o600)
        except Exception:
            pass
        _ARCHIVE_VAULT_CACHE["key"] = None
        _ARCHIVE_VAULT_CACHE["data"] = None


def load_archive_vault() -> Dict[str, Any]:
    """
    Reads the permanent archive vault file (cached in memory by path + mtime_ns + size).
    Automatically recovers from rolling .bak backup if primary JSON is ever truncated/corrupted.
    """
    if os.path.exists(ARCHIVE_FILE):
        try:
            st = os.stat(ARCHIVE_FILE)
            cache_key = (ARCHIVE_FILE, st.st_mtime_ns, st.st_size)
            if _ARCHIVE_VAULT_CACHE["key"] == cache_key and isinstance(_ARCHIVE_VAULT_CACHE["data"], dict):
                return _ARCHIVE_VAULT_CACHE["data"]
            with open(ARCHIVE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    _ARCHIVE_VAULT_CACHE["key"] = cache_key
                    _ARCHIVE_VAULT_CACHE["data"] = data
                    return data
        except Exception as ex:
            logger.warning("[ArchiveVault] Failed reading primary archive vault (%s); checking .bak backup", type(ex).__name__)
            bak_path = f"{ARCHIVE_FILE}.bak"
            if os.path.isfile(bak_path):
                try:
                    with open(bak_path, "r", encoding="utf-8") as bf:
                        bak_data = json.load(bf)
                    if isinstance(bak_data, dict):
                        _write_archive_vault_atomic(bak_data)
                        logger.info("[ArchiveVault] Recovered archive vault from rolling .bak backup.")
                        return bak_data
                except Exception as bak_err:
                    logger.warning("[ArchiveVault] Rolling .bak recovery also failed: %s", type(bak_err).__name__)

    if "test_timecard.db" not in DB_FILE:
        try:
            from .mongo_vault import fetch_cloud_archive
            ent = get_entitlements()
            emp_id = (ent.get("profile") or {}).get("emp_id")
            if emp_id:
                cloud_doc = fetch_cloud_archive(emp_id)
                if cloud_doc and cloud_doc.get("archived_weeks"):
                    _write_archive_vault_atomic(cloud_doc)
                    return cloud_doc
        except Exception as ex:
            logger.debug("[ArchiveVault] Cloud fallback unavailable: %s", type(ex).__name__)

    return {"archived_weeks": [], "week_details": {}, "audit_logs": [], "corrections": [], "paychecks": []}


def trigger_full_vault_sync(emp_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Cumulatively gathers all weeks, week details, punch audits, and corrections
    from SQLite and the local archive vault, writes them to archive/timecard_archive.json,
    and bi-directionally synchronizes with MongoDB Atlas Cloud Database for emp_id.
    """
    current_vault = load_archive_vault()

    if not emp_id:
        emp_id = current_vault.get("emp_id")
    if not emp_id:
        try:
            ent = get_entitlements()
            emp_id = (ent.get("profile") or {}).get("emp_id")
        except Exception:
            pass
    if not emp_id:
        emp_id = "default_user"

    # Merge weeks (SQLite + Vault)
    all_sqlite_weeks = get_all_weeks()
    weeks_map: Dict[str, Dict[str, Any]] = {}
    for w in current_vault.get("archived_weeks", []):
        if isinstance(w, dict) and w.get("week_end_date"):
            weeks_map[w["week_end_date"]] = w
    for w in all_sqlite_weeks:
        if isinstance(w, dict) and w.get("week_end_date"):
            weeks_map[w["week_end_date"]] = w

    sorted_weeks = sorted(weeks_map.values(), key=lambda x: str(x.get("week_end_date", "")), reverse=True)

    # Merge week details
    saved_details = dict(current_vault.get("week_details", {}))
    for wed in list(weeks_map.keys()):
        if wed not in saved_details:
            det = get_week_details(wed)
            if det:
                saved_details[wed] = det

    # Merge punch audits
    sqlite_audits = get_all_audit_logs()
    vault_audits = current_vault.get("audit_logs", [])
    audits_map: Dict[str, Dict[str, Any]] = {}
    for a in vault_audits + sqlite_audits:
        if isinstance(a, dict):
            k = f"{a.get('week_end_date')}|{a.get('date')}|{a.get('field_name')}|{a.get('old_value')}|{a.get('new_value')}"
            audits_map[k] = a
    all_merged_audits = list(audits_map.values())
    all_merged_audits.sort(key=lambda x: str(x.get("detected_at") or x.get("date") or ""), reverse=True)

    # Merge corrections (preferring revealed editor names over empty/more_vert placeholders)
    sqlite_corrs = get_all_corrections()
    vault_corrs = current_vault.get("corrections", [])
    corrs_map: Dict[str, Dict[str, Any]] = {}
    for c in vault_corrs + sqlite_corrs:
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
    all_merged_corrs = list(corrs_map.values())
    all_merged_corrs.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)

    # Merge paychecks (preserving detailed breakdowns over summary-only rows)
    sqlite_paychecks = get_all_paychecks(include_vault=False)
    vault_paychecks = current_vault.get("paychecks", [])
    paychecks_map: Dict[str, Dict[str, Any]] = {}
    for p in vault_paychecks + sqlite_paychecks:
        if isinstance(p, dict) and p.get("statement_id"):
            sid = str(p["statement_id"])
            paychecks_map[sid] = _merge_paycheck_records(paychecks_map.get(sid), p)
    all_merged_paychecks = sorted(
        paychecks_map.values(),
        key=lambda x: (str(x.get("pay_date") or ""), str(x.get("statement_id") or "")),
        reverse=True,
    )

    # Save to local archive vault file
    archive_payload = {
        "emp_id": emp_id,
        "archived_weeks": sorted_weeks,
        "week_details": saved_details,
        "audit_logs": all_merged_audits,
        "corrections": all_merged_corrs,
        "paychecks": all_merged_paychecks,
    }
    try:
        _write_archive_vault_atomic(archive_payload)
    except Exception as ex:
        print(f"[Archive] Warning writing local vault: {type(ex).__name__}")

    optimize_db()

    # Synchronize with MongoDB Atlas Cloud Vault (only when a real emp_id is present)
    cloud_result = {"success": False}
    if "test_timecard.db" not in DB_FILE and emp_id and emp_id != "default_user":
        try:
            from .mongo_vault import sync_cloud_archive
            cloud_result = sync_cloud_archive(
                emp_id=emp_id,
                local_archived_weeks=sorted_weeks,
                local_week_details=saved_details,
                local_audit_logs=all_merged_audits,
                local_corrections=all_merged_corrs,
                local_paychecks=all_merged_paychecks,
            )
            if cloud_result.get("success"):
                logger.info(
                    "[MongoDB] Preserved %d weeks, %d paychecks, %d punch audits, %d corrections in MongoDB Atlas.",
                    len(sorted_weeks), len(all_merged_paychecks), len(all_merged_audits), len(all_merged_corrs),
                )
            else:
                logger.warning("[MongoDB] Cloud sync notice: %s", cloud_result.get("error"))
        except Exception as ex:
            logger.warning("[MongoDB] Cloud sync failed: %s", ex)
            cloud_result = {"success": False, "error": str(ex)}

    return {
        "success": True,
        "emp_id": emp_id,
        "cloud_synced": cloud_result.get("success", False),
        "total_weeks": len(sorted_weeks),
        "total_audits": len(all_merged_audits),
        "total_corrections": len(all_merged_corrs),
        "total_paychecks": len(all_merged_paychecks),
    }


def get_week_details(week_end_date: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    try:
        week_row = conn.execute("SELECT * FROM weeks WHERE week_end_date = ?", (week_end_date,)).fetchone()
        if week_row:
            shifts = [
                dict(s) for s in conn.execute(
                    "SELECT * FROM shifts WHERE week_end_date = ? ORDER BY date ASC",
                    (week_end_date,)
                ).fetchall()
            ]

            if shifts:
                shift_dates = [s["date"] for s in shifts]
                placeholders = ",".join("?" for _ in shift_dates)

                details_by_date: Dict[str, List[Dict[str, Any]]] = {d: [] for d in shift_dates}
                for d_row in conn.execute(
                    f"SELECT * FROM shift_details WHERE shift_date IN ({placeholders}) ORDER BY id ASC",
                    shift_dates
                ).fetchall():
                    details_by_date[d_row["shift_date"]].append(dict(d_row))

                audits_by_date: Dict[str, List[Dict[str, Any]]] = {d: [] for d in shift_dates}
                for a_row in conn.execute(
                    f"SELECT * FROM shift_audit_log WHERE date IN ({placeholders}) ORDER BY id DESC",
                    shift_dates
                ).fetchall():
                    audits_by_date[a_row["date"]].append(dict(a_row))

                for s in shifts:
                    s["details"] = details_by_date.get(s["date"], [])
                    s["audit_history"] = audits_by_date.get(s["date"], [])

            result = dict(week_row)
            result["shifts"] = shifts
            return result
    finally:
        conn.close()

    vault = load_archive_vault()
    return vault.get("week_details", {}).get(week_end_date)


def get_all_corrections() -> List[Dict[str, Any]]:
    conn = get_connection()
    try:
        cursor = conn.execute("SELECT * FROM corrections ORDER BY timestamp DESC, id DESC")
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def get_latest_sync_status() -> Optional[Dict[str, Any]]:
    conn = get_connection()
    try:
        cursor = conn.execute("SELECT * FROM sync_logs ORDER BY id DESC LIMIT 1")
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _normalize_paycheck_details(raw_details: Any) -> Dict[str, Any]:
    if isinstance(raw_details, dict):
        return raw_details
    if isinstance(raw_details, str) and raw_details.strip():
        try:
            parsed = json.loads(raw_details)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def _merge_paycheck_records(existing: Optional[Dict[str, Any]], incoming: Dict[str, Any]) -> Dict[str, Any]:
    """
    Merges two paycheck dicts for the same statement_id so a summary-only list refresh
    never overwrites previously fetched Gross/Tax/Deduction/Hours breakdown details.
    """
    base = dict(existing) if isinstance(existing, dict) else {}
    inc = dict(incoming) if isinstance(incoming, dict) else {}

    base_det = _normalize_paycheck_details(base.get("details") if "details" in base else base.get("details_json"))
    inc_det = _normalize_paycheck_details(inc.get("details") if "details" in inc else inc.get("details_json"))
    merged_det = dict(base_det)
    for k, v in inc_det.items():
        if v or k not in merged_det:
            merged_det[k] = v

    def _pick_num(field: str) -> float:
        inc_val = float(inc.get(field) or 0.0)
        base_val = float(base.get(field) or 0.0)
        if abs(inc_val) > 0.0001:
            return round(inc_val, 2)
        return round(base_val, 2)

    def _pick_str(field: str, default: str = "") -> str:
        inc_val = str(inc.get(field) or "").strip()
        base_val = str(base.get(field) or "").strip()
        return inc_val or base_val or default

    def _is_plausible_pay_date(val: str) -> bool:
        m = re.match(r"^(\d{4})-\d{2}-\d{2}$", (val or "").strip())
        return bool(m and 2000 <= int(m.group(1)) <= 2100)

    def _pick_pay_date() -> str:
        iv = str(inc.get("pay_date") or "").strip()
        bv = str(base.get("pay_date") or "").strip()
        if _is_plausible_pay_date(iv):
            return iv
        if _is_plausible_pay_date(bv):
            return bv
        return iv or bv

    def _pick_pay_period() -> str:
        iv = str(inc.get("pay_period") or "").strip()
        bv = str(base.get("pay_period") or "").strip()
        clean_i = "" if iv in ("", "0", "-") else iv
        clean_b = "" if bv in ("", "0", "-") else bv
        return clean_i or clean_b

    def _pick_hours() -> float:
        iv = float(inc.get("total_hours") or 0.0)
        bv = float(base.get("total_hours") or 0.0)
        valid_i = round(iv, 2) if 0.0001 < iv <= 200.0 else 0.0
        valid_b = round(bv, 2) if 0.0001 < bv <= 200.0 else 0.0
        return valid_i or valid_b

    return {
        "statement_id": _pick_str("statement_id"),
        "pay_date": _pick_pay_date(),
        "pay_period": _pick_pay_period(),
        "check_type": _pick_str("check_type", "Normal"),
        "gross_pay": _pick_num("gross_pay"),
        "pre_tax_deductions": _pick_num("pre_tax_deductions"),
        "taxes": _pick_num("taxes"),
        "deductions": _pick_num("deductions"),
        "net_pay": _pick_num("net_pay"),
        "total_hours": _pick_hours(),
        "ytd_gross": _pick_num("ytd_gross"),
        "ytd_net": _pick_num("ytd_net"),
        "details": merged_det,
        "synced_at": _pick_str("synced_at"),
    }


def upsert_paychecks(paychecks_list: List[Dict[str, Any]]) -> List[str]:
    """
    Inserts or merges Dayforce paycheck records into SQLite.
    Preserves existing breakdown fields when a summary-only refresh arrives.
    Returns list of newly inserted statement_ids.
    """
    if not paychecks_list:
        return []
    conn = get_connection()
    newly_added: List[str] = []
    try:
        with conn:
            for item in paychecks_list:
                if not isinstance(item, dict) or not item.get("statement_id"):
                    continue
                sid = str(item["statement_id"]).strip()
                existing_row = conn.execute(
                    "SELECT * FROM paychecks WHERE statement_id = ?", (sid,)
                ).fetchone()
                if existing_row is None:
                    newly_added.append(sid)
                    merged = _merge_paycheck_records(None, item)
                else:
                    merged = _merge_paycheck_records(dict(existing_row), item)

                conn.execute(
                    """
                    INSERT INTO paychecks (
                        statement_id, pay_date, pay_period, check_type,
                        gross_pay, pre_tax_deductions, taxes, deductions,
                        net_pay, total_hours, ytd_gross, ytd_net,
                        details_json, synced_at
                    ) VALUES (
                        :statement_id, :pay_date, :pay_period, :check_type,
                        :gross_pay, :pre_tax_deductions, :taxes, :deductions,
                        :net_pay, :total_hours, :ytd_gross, :ytd_net,
                        :details_json, CURRENT_TIMESTAMP
                    )
                    ON CONFLICT(statement_id) DO UPDATE SET
                        pay_date = excluded.pay_date,
                        pay_period = excluded.pay_period,
                        check_type = excluded.check_type,
                        gross_pay = excluded.gross_pay,
                        pre_tax_deductions = excluded.pre_tax_deductions,
                        taxes = excluded.taxes,
                        deductions = excluded.deductions,
                        net_pay = excluded.net_pay,
                        total_hours = excluded.total_hours,
                        ytd_gross = excluded.ytd_gross,
                        ytd_net = excluded.ytd_net,
                        details_json = excluded.details_json,
                        synced_at = CURRENT_TIMESTAMP
                    """,
                    {
                        **merged,
                        "details_json": json.dumps(merged.get("details") or {}),
                    },
                )
    finally:
        conn.close()
    return newly_added


def get_all_paychecks(include_vault: bool = True) -> List[Dict[str, Any]]:
    """Returns all stored paychecks merged with the permanent archive vault, newest pay_date first."""
    conn = get_connection()
    rows: List[Dict[str, Any]] = []
    try:
        cursor = conn.execute("SELECT * FROM paychecks ORDER BY pay_date DESC, statement_id DESC")
        for r in cursor.fetchall():
            d = dict(r)
            d["details"] = _normalize_paycheck_details(d.pop("details_json", "{}"))
            rows.append(d)
    finally:
        conn.close()

    merged_map: Dict[str, Dict[str, Any]] = {}
    if include_vault:
        vault = load_archive_vault()
        for vp in vault.get("paychecks", []):
            if isinstance(vp, dict) and vp.get("statement_id"):
                sid = str(vp["statement_id"])
                merged_map[sid] = _merge_paycheck_records(merged_map.get(sid), vp)

    for sp in rows:
        sid = str(sp["statement_id"])
        merged_map[sid] = _merge_paycheck_records(merged_map.get(sid), sp)

    # Filter out < 2000 epoch-zero ghosts and deduplicate synthetic DF-* IDs against real numeric IDs
    by_fp: Dict[str, Dict[str, Any]] = {}
    for p in merged_map.values():
        pd = str(p.get("pay_date") or "").strip()
        m_yr = re.match(r"^(\d{4})-\d{2}-\d{2}$", pd)
        if not m_yr or not (2000 <= int(m_yr.group(1)) <= 2100):
            continue
        fp = f"{pd}|{str(p.get('check_type') or 'Normal').lower()}|{float(p.get('net_pay') or 0.0):.2f}"
        is_syn = str(p.get("statement_id") or "").startswith("DF-")
        if fp not in by_fp:
            by_fp[fp] = p
        else:
            prev = by_fp[fp]
            prev_syn = str(prev.get("statement_id") or "").startswith("DF-")
            if prev_syn and not is_syn:
                by_fp[fp] = _merge_paycheck_records(prev, p)
            elif not prev_syn and is_syn:
                by_fp[fp] = _merge_paycheck_records(p, prev)
            else:
                by_fp[f"{fp}|{p.get('statement_id')}"] = p

    return sorted(
        by_fp.values(),
        key=lambda x: (str(x.get("pay_date") or ""), str(x.get("statement_id") or "")),
        reverse=True,
    )


def _parse_iso_date(date_str: Optional[str]) -> Optional[datetime]:
    if not date_str:
        return None
    s = str(date_str).strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m_us = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m_us:
        try:
            return datetime(int(m_us.group(3)), int(m_us.group(1)), int(m_us.group(2)))
        except ValueError:
            return None
    return None


def _extract_period_end_date(pay_period: Optional[str]) -> Optional[str]:
    if not pay_period:
        return None
    matches = re.findall(r"(\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})", str(pay_period))
    if not matches:
        return None
    dt = _parse_iso_date(matches[-1])
    return dt.strftime("%Y-%m-%d") if dt else None


def reconcile_paychecks_with_weeks(
    paychecks: List[Dict[str, Any]],
    weeks: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Matches each paycheck against synced TvC timecard weeks (by pay_period end date or
    closest week_end_date within 0-9 days before pay_date) to flag gross pay / hours discrepancies.
    """
    weeks_by_date: Dict[str, Dict[str, Any]] = {}
    parsed_weeks: List[tuple] = []
    for w in weeks or []:
        if not isinstance(w, dict) or not w.get("week_end_date"):
            continue
        wed = str(w["week_end_date"])
        weeks_by_date[wed] = w
        dt = _parse_iso_date(wed)
        if dt:
            parsed_weeks.append((dt, w))

    reconciled: List[Dict[str, Any]] = []
    for raw_p in paychecks or []:
        p = dict(raw_p)
        matched_week: Optional[Dict[str, Any]] = None
        is_normal = str(p.get("check_type") or "Normal").strip().lower() == "normal"

        # 1. Exact match on pay_period end date if available
        period_end = _extract_period_end_date(p.get("pay_period"))
        if period_end and period_end in weeks_by_date:
            matched_week = weeks_by_date[period_end]

        # 2. Otherwise, for Normal paychecks, match closest week_end_date 0..9 days before pay_date
        if matched_week is None and is_normal:
            pay_dt = _parse_iso_date(p.get("pay_date"))
            if pay_dt:
                best_delta = None
                for w_dt, w_obj in parsed_weeks:
                    delta = (pay_dt - w_dt).days
                    if 0 <= delta <= 9:
                        if best_delta is None or delta < best_delta:
                            best_delta = delta
                            matched_week = w_obj

        if matched_week:
            tc_gross = round(float(matched_week.get("gross_pay") or 0.0), 2)
            tc_hours = round(float(matched_week.get("total_hours") or 0.0), 2)
            pc_gross = round(float(p.get("gross_pay") or 0.0), 2)
            pc_hours = round(float(p.get("total_hours") or 0.0), 2)

            p["matched_week_end"] = matched_week["week_end_date"]
            p["timecard_gross"] = tc_gross
            p["timecard_hours"] = tc_hours

            if pc_gross > 0.005:
                gross_diff = round(pc_gross - tc_gross, 2)
                hours_diff = round(pc_hours - tc_hours, 2) if pc_hours > 0.005 else None
                p["gross_diff"] = gross_diff
                p["hours_diff"] = hours_diff
                p["reconcile_status"] = "matched" if abs(gross_diff) <= 1.00 else "discrepancy"
            else:
                p["gross_diff"] = None
                p["hours_diff"] = None
                p["reconcile_status"] = "summary_only"
        else:
            p["matched_week_end"] = None
            p["timecard_gross"] = None
            p["timecard_hours"] = None
            p["gross_diff"] = None
            p["hours_diff"] = None
            p["reconcile_status"] = "unmatched"

        reconciled.append(p)

    return reconciled


def clear_all_data():
    """Clears all active session timecard, time-off, paycheck, and profile records, but preserves the permanent archive vault."""
    conn = get_connection()
    try:
        with conn:
            conn.executescript("""
                DELETE FROM weeks;
                DELETE FROM shifts;
                DELETE FROM shift_details;
                DELETE FROM shift_audit_log;
                DELETE FROM corrections;
                DELETE FROM entitlements;
                DELETE FROM employee_profile;
                DELETE FROM sync_logs;
                DELETE FROM paychecks;
            """)
    finally:
        conn.close()
