"""
HTML parser for Dayforce Earnings / Pay Statements (list grid + statement detail breakdown).
Extracts historical paychecks from #dgrid_0 and full Gross/Tax/Deduction/Net/Hours breakdowns
from the Dayforce statement detail pane with zero hardcoded corporate branding.
"""
import hashlib
import re
from datetime import datetime
from typing import Dict, Any, List, Optional
from bs4 import BeautifulSoup
from .parser import parse_float


def normalize_dayforce_date(raw_date: str) -> str:
    """Normalizes MM/DD/YYYY (or YYYY-MM-DD) into ISO YYYY-MM-DD."""
    cleaned = (raw_date or "").strip()
    if not cleaned:
        return ""
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", cleaned)
    if m_iso:
        return f"{m_iso.group(1)}-{m_iso.group(2)}-{m_iso.group(3)}"
    m_us = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", cleaned)
    if m_us:
        mm, dd, yyyy = int(m_us.group(1)), int(m_us.group(2)), int(m_us.group(3))
        try:
            return datetime(yyyy, mm, dd).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return cleaned


def _extract_statement_id(label: str, pay_date: str, check_type: str, net_pay: float) -> str:
    """Extracts the numeric statement identifier from the Dayforce row label, or generates a stable key."""
    m = re.search(r"-\s*([0-9]{4,})\b", label or "")
    if m:
        return m.group(1)
    m_any = re.search(r"\b([0-9]{6,})\b", label or "")
    if m_any:
        return m_any.group(1)
    seed = f"{pay_date}|{check_type.upper()}|{net_pay:.2f}"
    return "DF-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def parse_dayforce_earnings_html(html_content: str) -> List[Dict[str, Any]]:
    """
    Parses the Dayforce #dgrid_0 statement list into normalized paycheck summary records.
    Skips collapsed/expanded month header rows (.dgrid-collapsableRow / empty Pay Date).
    """
    soup = BeautifulSoup(html_content or "", "html.parser")
    paychecks: List[Dict[str, Any]] = []
    seen_ids = set()

    grid = soup.find(id="dgrid_0") or soup
    rows = grid.select(".dgrid-row")
    if not rows:
        rows = grid.select("table.dgrid-row-table tr")

    for row in rows:
        pay_date_el = row.select_one(".field-PayDateDisplay")
        net_pay_el = row.select_one(".field-NetPayDisplay")
        type_el = row.select_one(".field-CheckType")
        label_el = row.select_one(".field-CollapsableLabel button.linkButtonClass, .field-CollapsableLabel")

        raw_pay_date = pay_date_el.get_text(" ", strip=True) if pay_date_el else ""
        if not raw_pay_date or not re.search(r"\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2}", raw_pay_date):
            continue

        pay_date = normalize_dayforce_date(raw_pay_date)
        check_type = (type_el.get_text(" ", strip=True) if type_el else "Normal") or "Normal"
        net_pay = parse_float(net_pay_el.get_text(" ", strip=True) if net_pay_el else "0")
        raw_label = label_el.get_text(" ", strip=True) if label_el else ""
        stmt_id = _extract_statement_id(raw_label, pay_date, check_type, net_pay)

        if stmt_id in seen_ids:
            continue
        seen_ids.add(stmt_id)

        paychecks.append({
            "statement_id": stmt_id,
            "pay_date": pay_date,
            "pay_period": "",
            "check_type": check_type,
            "gross_pay": 0.0,
            "pre_tax_deductions": 0.0,
            "taxes": 0.0,
            "deductions": 0.0,
            "net_pay": round(net_pay, 2),
            "total_hours": 0.0,
            "ytd_gross": 0.0,
            "ytd_net": 0.0,
            "details": {},
        })

    paychecks.sort(key=lambda p: (p["pay_date"], p["statement_id"]), reverse=True)
    return paychecks


def _is_plausible_pay_date(date_str: str) -> bool:
    s = (date_str or "").strip()
    m = re.match(r"^(\d{4})-\d{2}-\d{2}$", s)
    if not m:
        return False
    yr = int(m.group(1))
    return 2000 <= yr <= 2100


def parse_dayforce_statement_detail_html(
    html_content: str,
    fallback_statement_id: Optional[str] = None,
    fallback_pay_date: Optional[str] = None,
    fallback_check_type: str = "Normal",
) -> Optional[Dict[str, Any]]:
    """
    Parses the Dayforce statement detail pane (overview cards + table.breakdown + earning details)
    for the currently selected paycheck.
    """
    soup = BeautifulSoup(html_content or "", "html.parser")

    pay_period = ""
    pay_date = ""
    pay_frequency = ""
    overview_net = 0.0

    for title_el in soup.select(".overview-title"):
        label = title_el.get_text(" ", strip=True).lower()
        parent = title_el.parent
        if not parent:
            continue
        full_txt = parent.get_text(" | ", strip=True)
        val = full_txt.replace(title_el.get_text(" ", strip=True), "", 1).strip(" |:-")
        if label == "pay period" and val and val not in ("-", "0"):
            pay_period = val
        elif label == "pay date" and val:
            cand = normalize_dayforce_date(val)
            if _is_plausible_pay_date(cand):
                pay_date = cand
        elif label == "pay frequency" and val and val not in ("-", "0"):
            pay_frequency = val
        elif label == "net pay":
            m_amt = re.search(r"-?\$[\d,]+\.\d{2}", full_txt)
            if m_amt:
                overview_net = parse_float(m_amt.group(0))

    gross_pay = 0.0
    pre_tax_deductions = 0.0
    taxes = 0.0
    post_tax_deductions = 0.0
    net_pay = overview_net
    total_hours = 0.0
    ytd_gross = 0.0
    ytd_net = 0.0
    ytd_taxes = 0.0
    ytd_deductions = 0.0
    deductions_seen = 0

    for bd in soup.select("table.breakdown"):
        for tr in bd.find_all("tr"):
            if tr.find("table"):
                continue
            th = tr.find("th")
            if not th:
                continue
            row_label = th.get_text(" ", strip=True).lower()
            num_cells = [td.get_text(" ", strip=True) for td in tr.select("td.number")]
            if not num_cells:
                continue
            cur_val = parse_float(num_cells[0]) if len(num_cells) >= 1 and num_cells[0] else 0.0
            ytd_val = parse_float(num_cells[1]) if len(num_cells) >= 2 and num_cells[1] else 0.0

            if row_label == "earnings":
                if cur_val > 0 or gross_pay == 0.0:
                    gross_pay = cur_val
                if ytd_val > 0 or ytd_gross == 0.0:
                    ytd_gross = ytd_val
            elif row_label == "pre-tax deductions":
                if cur_val != 0 or pre_tax_deductions == 0.0:
                    pre_tax_deductions = abs(cur_val)
            elif row_label == "taxes":
                if cur_val != 0 or taxes == 0.0:
                    taxes = abs(cur_val)
                if ytd_val != 0 or ytd_taxes == 0.0:
                    ytd_taxes = abs(ytd_val)
            elif row_label == "deductions":
                deductions_seen += 1
                # Dayforce breakdown has an outer summary "Deductions" (total) and a "Post-Tax / Deductions" line
                if "borderBottomThick" in (th.get("class") or []) or deductions_seen >= 2:
                    if cur_val != 0 or post_tax_deductions == 0.0:
                        post_tax_deductions = abs(cur_val)
                    if ytd_val != 0 or ytd_deductions == 0.0:
                        ytd_deductions = abs(ytd_val)
                elif post_tax_deductions == 0.0 and cur_val != 0:
                    post_tax_deductions = abs(cur_val)
            elif row_label == "net pay":
                if cur_val != 0 or net_pay == 0.0:
                    net_pay = cur_val
                if ytd_val != 0 or ytd_net == 0.0:
                    ytd_net = ytd_val
            elif row_label == "hours":
                if 0.0 < cur_val <= 200.0:
                    total_hours = cur_val

    # Parse Earning details lines (Earning details | Hours/Units | Rate | Amount)
    earning_lines: List[Dict[str, Any]] = []
    for tbl in soup.find_all("table"):
        if tbl.find("table"):
            continue
        headers = [th.get_text(" ", strip=True).lower() for th in tbl.find_all("th")]
        if "earning details" in headers and "amount" in headers:
            for tr in tbl.find_all("tr"):
                if "k-grid-norecords" in (tr.get("class") or []) or tr.find("table"):
                    continue
                tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                if len(tds) >= 4 and tds[0]:
                    if tds[0].strip().lower() in ("total", "totals"):
                        continue
                    line_hrs = parse_float(tds[1])
                    earning_lines.append({
                        "description": tds[0],
                        "hours": line_hrs if 0.0 <= line_hrs <= 200.0 else 0.0,
                        "rate": parse_float(tds[2]),
                        "amount": parse_float(tds[3]),
                    })

    norm_fallback = normalize_dayforce_date(fallback_pay_date) if fallback_pay_date else ""
    if _is_plausible_pay_date(norm_fallback):
        pay_date = norm_fallback
    elif not _is_plausible_pay_date(pay_date) and norm_fallback:
        pay_date = norm_fallback

    # If neither summary nor detail numbers were populated, return None
    if not pay_date and gross_pay == 0.0 and net_pay == 0.0:
        return None

    # Compute total hours from earning lines if Hours breakdown row was empty
    if total_hours <= 0.0 and earning_lines:
        total_hours = round(sum(item["hours"] for item in earning_lines), 2)

    stmt_id = fallback_statement_id or _extract_statement_id("", pay_date, fallback_check_type, net_pay)

    return {
        "statement_id": stmt_id,
        "pay_date": pay_date,
        "pay_period": pay_period,
        "check_type": fallback_check_type or "Normal",
        "gross_pay": round(gross_pay, 2),
        "pre_tax_deductions": round(pre_tax_deductions, 2),
        "taxes": round(taxes, 2),
        "deductions": round(post_tax_deductions, 2),
        "net_pay": round(net_pay, 2),
        "total_hours": round(total_hours, 2),
        "ytd_gross": round(ytd_gross, 2),
        "ytd_net": round(ytd_net, 2),
        "details": {
            "pay_frequency": pay_frequency,
            "ytd_taxes": round(ytd_taxes, 2),
            "ytd_deductions": round(ytd_deductions, 2),
            "earning_lines": earning_lines,
        },
    }


def parse_legacy_paychecks_list_html(html_content: str) -> List[Dict[str, Any]]:
    """
    Parses the legacy ViewPayChecks list table (#tableBodyData tr.checkPayNumberRow)
    into normalized DTOs: { CheckNumber, CheckDt, PayEndDt, statement_id, pay_date, pay_period }.
    """
    soup = BeautifulSoup(html_content or "", "html.parser")
    items: List[Dict[str, Any]] = []
    seen = set()

    for row in soup.select("#tableBodyData tr.checkPayNumberRow, tr.checkPayNumberRow"):
        hidden = row.select_one('input[type="hidden"]')
        raw_val = (hidden.get("value") or "").strip() if hidden else ""
        parts = [p.strip() for p in raw_val.split(",")] if raw_val else []
        if len(parts) < 3:
            tds = [td.get_text(" ", strip=True) for td in row.find_all("td")]
            if len(tds) >= 4:
                parts = [tds[3], tds[1], tds[2]]
        if len(parts) < 3 or not parts[0]:
            continue
        chk_no, chk_dt, pay_end = parts[0], parts[1], parts[2]
        if chk_no in seen:
            continue
        seen.add(chk_no)
        items.append({
            "CheckNumber": chk_no,
            "CheckDt": chk_dt,
            "PayEndDt": pay_end,
            "statement_id": chk_no,
            "pay_date": normalize_dayforce_date(chk_dt),
            "pay_period": pay_end,
        })
    return items


def parse_legacy_paychecks_details_html(html_content: str) -> List[Dict[str, Any]]:
    """
    Parses single or multi-paycheck HTML returned by /ViewPayCheckDetails/ViewDetails.
    Extracts Advice No, Advice Date, Period Begin/End, Total Earned, Total Taxes,
    Total Deducted, Net Amount, Hours, YTD Gross, Earning lines, and monospace statement text.
    """
    soup = BeautifulSoup(html_content or "", "html.parser")
    advice_nodes = soup.select("#adviceNoLit, span[id='adviceNoLit']")
    pay_dt_nodes = soup.select("#adviceDt, span[id='adviceDt']")
    beg_nodes = soup.select("#periodBegin, span[id='periodBegin']")
    end_nodes = soup.select("#periodEnd, span[id='periodEnd']")
    earned_nodes = soup.select("#totEarned, span[id='totEarned']")
    taxes_nodes = soup.select("#totTaxes, span[id='totTaxes']")
    ded_nodes = soup.select("#totDeducted, span[id='totDeducted']")
    net_nodes = soup.select("#netAmount, span[id='netAmount']")
    pre_nodes = soup.select('span[textmode="multiline"]')

    count = max(len(advice_nodes), len(net_nodes))
    results: List[Dict[str, Any]] = []
    seen = set()

    def _txt(nodes, idx):
        return nodes[idx].get_text(" ", strip=True) if idx < len(nodes) else ""

    for i in range(count):
        stmt_id = _txt(advice_nodes, i)
        pay_date = normalize_dayforce_date(_txt(pay_dt_nodes, i))
        p_beg = _txt(beg_nodes, i)
        p_end = _txt(end_nodes, i)
        pay_period = f"{p_beg} - {p_end}".strip(" -") if (p_beg or p_end) else ""
        gross_pay = parse_float(_txt(earned_nodes, i))
        taxes = abs(parse_float(_txt(taxes_nodes, i)))
        deductions = abs(parse_float(_txt(ded_nodes, i)))
        net_pay = parse_float(_txt(net_nodes, i))

        raw_pre = pre_nodes[i].get_text() if i < len(pre_nodes) else ""
        total_hours = 0.0
        ytd_gross = 0.0
        earning_lines: List[Dict[str, Any]] = []

        if raw_pre:
            m_hrs = re.search(r"TOTAL\s+HOURS\s+WORKED\s+([\d,]+\.\d+)", raw_pre, re.IGNORECASE)
            if m_hrs:
                total_hours = parse_float(m_hrs.group(1))
            m_ytd = re.search(r"Y-T-D\s+TOTALS\s+[\d,]+\.\d+\s+([\d,]+\.\d+)", raw_pre, re.IGNORECASE)
            if m_ytd:
                ytd_gross = parse_float(m_ytd.group(1))
            for line in raw_pre.splitlines():
                m_earn = re.match(
                    r"^\s*-\s+([A-Z][A-Z0-9 /.-]{1,18}?)\s+([\d.]+)\s+([\d.]+)\s+([\d,]+\.\d{2})\b",
                    line,
                )
                if m_earn:
                    desc = m_earn.group(1).strip()
                    if desc.upper() not in ("CURRENT TOTALS", "Y-T-D TOTALS", "TOTAL HOURS WORKED"):
                        earning_lines.append({
                            "description": desc,
                            "rate": parse_float(m_earn.group(2)),
                            "hours": parse_float(m_earn.group(3)),
                            "amount": parse_float(m_earn.group(4)),
                        })

        if not stmt_id:
            stmt_id = _extract_statement_id("", pay_date, "Legacy", net_pay)
        if not pay_date or stmt_id in seen:
            continue
        seen.add(stmt_id)

        results.append({
            "statement_id": stmt_id,
            "pay_date": pay_date,
            "pay_period": pay_period,
            "check_type": "Normal",
            "gross_pay": round(gross_pay, 2),
            "pre_tax_deductions": 0.0,
            "taxes": round(taxes, 2),
            "deductions": round(deductions, 2),
            "net_pay": round(net_pay, 2),
            "total_hours": round(total_hours, 2),
            "ytd_gross": round(ytd_gross, 2),
            "ytd_net": 0.0,
            "details": {
                "source": "legacy_vpaychk",
                "earning_lines": earning_lines,
                "statement_text": raw_pre.strip(),
            },
        })

    results.sort(key=lambda p: (p["pay_date"], p["statement_id"]), reverse=True)
    return results
