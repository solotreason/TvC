"""
Explicit TypedDict data contracts for TvC backend records (weeks, shifts, paychecks, audits, corrections, health).
"""
from typing import Any, Dict, List, Optional, TypedDict


class WeekSummary(TypedDict, total=False):
    week_end_date: str
    status: str
    gross_pay: float
    total_hours: float
    last_updated_source: str
    synced_at: str


class ShiftRecord(TypedDict, total=False):
    week_end_date: str
    date: str
    day_name: str
    pay_code: str
    start_time_dec: Optional[float]
    start_time_clock: str
    is_late: int
    end_time_dec: Optional[float]
    end_time_clock: str
    meal_unpaid_hours: float
    pay_rate: float
    total_hours: float
    gross_pay: float
    details: List[Dict[str, Any]]


class PaycheckRecord(TypedDict, total=False):
    statement_id: str
    pay_date: str
    pay_period: str
    check_type: str
    gross_pay: float
    pre_tax_deductions: float
    taxes: float
    deductions: float
    net_pay: float
    total_hours: float
    ytd_gross: float
    ytd_net: float
    details: Dict[str, Any]


class AuditLogRecord(TypedDict, total=False):
    detected_at: str
    week_end_date: str
    date: str
    field_changed: str
    old_val: str
    new_val: str
    diff_summary: str


class CorrectionRecord(TypedDict, total=False):
    timestamp: str
    card_type: str
    action: str
    item: str
    old_val: str
    new_val: str
    edited_by: str
    reason_code: str


class HealthStatus(TypedDict):
    ok: bool
    db_ok: bool
    schema_version: int
    vault_ok: bool
    version: str
    build: int
