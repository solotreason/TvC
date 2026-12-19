"""
Unit and integration tests for Dayforce Paycheck parsing, SQLite + Permanent Vault
storage, Timecard-vs-Paycheck reconciliation, and /api/paychecks endpoint.
"""
import json
import os
import tempfile
import unittest
from fastapi.testclient import TestClient

from backend import database
from backend.app import app
from backend.paycheck_parser import (
    normalize_dayforce_date,
    parse_dayforce_earnings_html,
    parse_dayforce_statement_detail_html,
    parse_legacy_paychecks_list_html,
    parse_legacy_paychecks_details_html,
)


FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "test_data",
    "sample_dayforce_earnings.html",
)


class TestDayforcePaychecks(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_db_file = database.DB_FILE
        self.orig_archive_file = database.ARCHIVE_FILE
        database.DB_FILE = os.path.join(self.tmpdir.name, "test_timecard.db")
        database.ARCHIVE_FILE = os.path.join(self.tmpdir.name, "timecard_archive.json")
        database.init_db()

        with open(FIXTURE_PATH, "r", encoding="utf-8") as f:
            self.sample_html = f.read()

    def tearDown(self):
        database.DB_FILE = self.orig_db_file
        database.ARCHIVE_FILE = self.orig_archive_file
        self.tmpdir.cleanup()

    def test_normalize_dayforce_date(self):
        self.assertEqual(normalize_dayforce_date("12/04/2026"), "2026-12-04")
        self.assertEqual(normalize_dayforce_date("2026-11-27"), "2026-11-27")
        self.assertEqual(normalize_dayforce_date("1/5/2026"), "2026-01-05")
        self.assertEqual(normalize_dayforce_date(""), "")

    def test_parse_dayforce_earnings_grid_and_detail(self):
        rows = parse_dayforce_earnings_html(self.sample_html)
        self.assertGreaterEqual(len(rows), 2)
        # Ensure month header rows (.dgrid-collapsableRow) were skipped
        for r in rows:
            self.assertRegex(r["pay_date"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertGreater(r["net_pay"], 0.0)

        detail = parse_dayforce_statement_detail_html(
            self.sample_html,
            fallback_statement_id=rows[0]["statement_id"],
            fallback_pay_date=rows[0]["pay_date"],
            fallback_check_type=rows[0]["check_type"],
        )
        self.assertIsNotNone(detail)
        self.assertGreater(detail["gross_pay"], 0.0)
        self.assertGreater(detail["taxes"], 0.0)
        self.assertGreater(detail["net_pay"], 0.0)
        self.assertGreater(detail["total_hours"], 0.0)
        self.assertTrue(len(detail["details"].get("earning_lines", [])) >= 1)

    def test_upsert_preserves_breakdown_and_survives_logout_via_vault(self):
        detail = parse_dayforce_statement_detail_html(
            self.sample_html,
            fallback_statement_id="90001001",
            fallback_pay_date="2026-12-04",
            fallback_check_type="Normal",
        )
        added = database.upsert_paychecks([detail])
        self.assertEqual(added, ["90001001"])

        # Simulate a subsequent summary-only #dgrid_0 refresh (gross_pay=0)
        summary_refresh = {
            "statement_id": "90001001",
            "pay_date": "2026-12-04",
            "check_type": "Normal",
            "gross_pay": 0.0,
            "net_pay": detail["net_pay"],
        }
        added2 = database.upsert_paychecks([summary_refresh])
        self.assertEqual(added2, [])

        stored = database.get_all_paychecks(include_vault=False)
        self.assertEqual(len(stored), 1)
        self.assertAlmostEqual(stored[0]["gross_pay"], detail["gross_pay"], places=2)
        self.assertAlmostEqual(stored[0]["taxes"], detail["taxes"], places=2)
        self.assertEqual(stored[0]["pay_period"], detail["pay_period"])

        # Persist to permanent archive vault and clear active SQLite data (simulating logout)
        vault_res = database.trigger_full_vault_sync(emp_id="EMP0001")
        self.assertEqual(vault_res["total_paychecks"], 1)

        database.clear_all_data()
        self.assertEqual(len(database.get_all_paychecks(include_vault=False)), 0)

        # Vault must still return the preserved paycheck
        restored = database.get_all_paychecks(include_vault=True)
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["statement_id"], "90001001")
        self.assertAlmostEqual(restored[0]["gross_pay"], detail["gross_pay"], places=2)

    def test_reconcile_paychecks_with_weeks(self):
        weeks = [
            {"week_end_date": "2026-11-28", "status": "Final", "gross_pay": 1650.00, "total_hours": 44.50},
            {"week_end_date": "2026-11-21", "status": "Final", "gross_pay": 1500.00, "total_hours": 40.00},
        ]
        paychecks = [
            {
                "statement_id": "101",
                "pay_date": "2026-12-04",
                "pay_period": "11/22/2026 - 11/28/2026",
                "check_type": "Normal",
                "gross_pay": 1650.00,
                "net_pay": 1210.50,
                "total_hours": 44.50,
            },
            {
                "statement_id": "102",
                "pay_date": "2026-11-27",
                "pay_period": "",
                "check_type": "Normal",
                "gross_pay": 1450.00,
                "net_pay": 1050.00,
                "total_hours": 39.00,
            },
            {
                "statement_id": "103",
                "pay_date": "2026-11-27",
                "pay_period": "",
                "check_type": "Additional",
                "gross_pay": 200.00,
                "net_pay": 150.00,
                "total_hours": 0.0,
            },
        ]
        reconciled = database.reconcile_paychecks_with_weeks(paychecks, weeks)
        by_id = {p["statement_id"]: p for p in reconciled}

        self.assertEqual(by_id["101"]["reconcile_status"], "matched")
        self.assertEqual(by_id["101"]["matched_week_end"], "2026-11-28")
        self.assertAlmostEqual(by_id["101"]["gross_diff"], 0.0, places=2)

        self.assertEqual(by_id["102"]["reconcile_status"], "discrepancy")
        self.assertEqual(by_id["102"]["matched_week_end"], "2026-11-21")
        self.assertAlmostEqual(by_id["102"]["gross_diff"], -50.0, places=2)

        self.assertEqual(by_id["103"]["reconcile_status"], "unmatched")

    def test_api_paychecks_endpoint(self):
        database.upsert_week({
            "week_end_date": "2026-11-28",
            "status": "Final",
            "gross_pay": 1650.00,
            "total_hours": 44.50,
            "last_updated_source": "test",
        })
        detail = parse_dayforce_statement_detail_html(
            self.sample_html,
            fallback_statement_id="90001001",
            fallback_pay_date="2026-12-04",
            fallback_check_type="Normal",
        )
        database.upsert_paychecks([detail])

        client = TestClient(app)
        resp = client.get("/api/paychecks")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("paychecks", body)
        self.assertIn("summary", body)
        self.assertEqual(body["summary"]["total_count"], 1)
        self.assertEqual(body["paychecks"][0]["statement_id"], "90001001")

    def test_1969_epoch_zero_shift_date_repaired(self):
        from backend.parser import resolve_valid_shift_date
        # Repairs 1969-12-31 from cell text
        self.assertEqual(
            resolve_valid_shift_date("1969-12-31", "Mon 11/02/2026", "2026-11-07", "Mon"),
            "2026-11-02",
        )
        # Repairs 1969-12-31 from week_end_date + day_name when cell text has no date
        self.assertEqual(
            resolve_valid_shift_date("1969-12-31", "Tue", "2026-11-07", "Tue"),
            "2026-11-03",
        )
        # Keeps valid >= 2000 date untouched
        self.assertEqual(
            resolve_valid_shift_date("2026-11-04", "Wed 11/04/2026", "2026-11-07", "Wed"),
            "2026-11-04",
        )

    def test_parse_legacy_paychecks_list_and_batch_details(self):
        list_html = """
        <table>
          <tbody id="tableBodyData">
            <tr class="checkPayNumberRow">
              <td><input type="hidden" value="0700001001,12/26/2025,12/20/2025" /></td>
              <td>0700001001</td><td>12/26/2025</td><td>12/20/2025</td>
            </tr>
            <tr class="checkPayNumberRow">
              <td><input type="hidden" value="0700001002,12/19/2025,12/13/2025" /></td>
              <td>0700001002</td><td>12/19/2025</td><td>12/13/2025</td>
            </tr>
          </tbody>
        </table>
        """
        dtos = parse_legacy_paychecks_list_html(list_html)
        self.assertEqual(len(dtos), 2)
        self.assertEqual(dtos[0]["CheckNumber"], "0700001001")
        self.assertEqual(dtos[0]["pay_date"], "2025-12-26")
        self.assertEqual(dtos[1]["PayEndDt"], "12/13/2025")

        details_html = """
        <div>
          <div class="page-break-up">
            <span id="adviceNoLit">0700001001</span>
            <span id="adviceDt">12/26/2025</span>
            <span id="periodBegin">12/14/2025</span>
            <span id="periodEnd">12/20/2025</span>
            <span id="totEarned">1,520.00</span>
            <span id="totTaxes">280.50</span>
            <span id="totDeducted">95.25</span>
            <span id="netAmount">1,144.25</span>
            <span textmode="multiline">
- REGULAR PAY             35.00    40.00      1,400.00
- OVERTIME                52.50     2.29        120.00
  TOTAL HOURS WORKED  42.29
  Y-T-D TOTALS        1,940.00   65,400.00
            </span>
          </div>
          <div class="page-break-up">
            <span id="adviceNoLit">0700001002</span>
            <span id="adviceDt">12/19/2025</span>
            <span id="periodBegin">12/07/2025</span>
            <span id="periodEnd">12/13/2025</span>
            <span id="totEarned">1,400.00</span>
            <span id="totTaxes">250.00</span>
            <span id="totDeducted">80.00</span>
            <span id="netAmount">1,070.00</span>
            <span textmode="multiline">
- REGULAR PAY             35.00    40.00      1,400.00
  TOTAL HOURS WORKED  40.00
  Y-T-D TOTALS        1,897.71   63,880.00
            </span>
          </div>
        </div>
        """
        records = parse_legacy_paychecks_details_html(details_html)
        self.assertEqual(len(records), 2)
        first = records[0]
        self.assertEqual(first["statement_id"], "0700001001")
        self.assertEqual(first["pay_date"], "2025-12-26")
        self.assertEqual(first["pay_period"], "12/14/2025 - 12/20/2025")
        self.assertAlmostEqual(first["gross_pay"], 1520.00, places=2)
        self.assertAlmostEqual(first["taxes"], 280.50, places=2)
        self.assertAlmostEqual(first["deductions"], 95.25, places=2)
        self.assertAlmostEqual(first["net_pay"], 1144.25, places=2)
        self.assertAlmostEqual(first["total_hours"], 42.29, places=2)
        self.assertAlmostEqual(first["ytd_gross"], 65400.00, places=2)
        self.assertIn("REGULAR PAY", first["details"].get("statement_text", ""))
        self.assertGreaterEqual(len(first["details"].get("earning_lines", [])), 2)

        added = database.upsert_paychecks(records)
        self.assertEqual(len(added), 2)
        detail_ids = database.get_paycheck_ids_with_details()
        self.assertIn("0700001001", detail_ids)
        self.assertIn("0700001002", detail_ids)

    def test_dayforce_pdf_only_1969_summary_tab_preserves_fallback_pay_date(self):
        """Dayforce Summary tab renders 12/31/1969 and Pay Period '0' for PDF-only migrated checks (Jan-May 2026)."""
        from backend.paycheck_parser import parse_dayforce_statement_detail_html

        epoch_summary_html = """
        <div id="SlideOutPanel_2" class="Earning slideOutPanel">
          <div class="overview">
            <div class="overview-cell"><div class="text"><span class="overview-title">Pay Period</span><br>0</div></div>
            <div class="overview-cell"><div class="text"><span class="overview-title">Pay Date</span><br>12/31/1969</div></div>
            <div class="overview-cell"><div class="text"><span class="overview-title">Pay Frequency</span><br>0</div></div>
          </div>
        </div>
        """
        parsed = parse_dayforce_statement_detail_html(
            epoch_summary_html,
            fallback_statement_id="390000123",
            fallback_pay_date="2026-03-13",
            fallback_check_type="Normal",
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["statement_id"], "390000123")
        self.assertEqual(parsed["pay_date"], "2026-03-13")
        self.assertEqual(parsed["pay_period"], "")


if __name__ == "__main__":
    unittest.main()
