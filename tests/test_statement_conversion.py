from contextlib import redirect_stdout
from datetime import datetime
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import main
from statement_conversion import build_statement_workbook, XLSX_MIME
from tests.test_providus_engine import create_providus_statement
from tests.test_wema_cover_engine import create_statement


class StatementConversionTests(unittest.TestCase):
    def setUp(self):
        buckets = patch.object(main, "request_buckets", {})
        buckets.start()
        self.addCleanup(buckets.stop)

    def post_pdf(self, path, **fields):
        with TestClient(main.app) as client, redirect_stdout(StringIO()):
            return client.post("/convert", data=fields, files={
                "file": ("synthetic-statement.pdf", path.read_bytes(), "application/pdf"),
            })

    def test_single_plain_workbook_with_typed_source_columns(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "example.pdf"
            create_statement(source)
            with patch("main.categorize_transactions", side_effect=AssertionError("Categorization must not run")):
                response = self.post_pdf(source)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], XLSX_MIME)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["x-transaction-count"], "2")
        self.assertEqual(response.headers["x-statement-check"], "matched")
        workbook = load_workbook(BytesIO(response.content))
        self.assertEqual(workbook.sheetnames, ["Transactions"])
        sheet = workbook.active
        self.assertEqual(sheet["B2"].value, "0001234567")
        self.assertEqual([c.value for c in sheet[11]], [
            "Transaction Date", "Cheque / Transaction No.", "Narration", "Debit", "Credit", "Balance",
        ])
        self.assertEqual(sheet["A12"].value, datetime(2025, 1, 6))
        self.assertEqual(sheet["B12"].value, "0000042")
        self.assertEqual(sheet["E12"].value, 1500.5)
        self.assertEqual(sheet["E12"].number_format, "#,##0.000")
        self.assertEqual(sheet["C13"].value, "Supplier payment\nAdditional narration")
        self.assertTrue(all(c.fill.patternType is None for row in sheet for c in row))
        workbook.close()

    def test_providus_right_aligned_pdf_keeps_original_grid(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "synthetic-providus.pdf"
            for bank, printed_currency in (("auto", False), ("providus", True)):
                with self.subTest(bank=bank):
                    create_providus_statement(source, printed_currency=printed_currency)
                    response = self.post_pdf(source, bank=bank)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["x-transaction-count"], "3")
                    self.assertEqual(response.headers["x-statement-check"], "matched")
                    workbook = load_workbook(BytesIO(response.content))
                    try:
                        self.assertEqual(workbook.sheetnames, ["Transactions"])
                        rows = list(workbook.active.values)
                        header = rows.index(("TXN DATE", "VAL DATE", "REMARKS", "DEBIT", "CREDIT", "BALANCE"))
                        summary = {row[0]: row[1] for row in rows[:header] if row[0] is not None}
                        self.assertEqual(summary.get("Currency"), "NGN" if printed_currency else None)
                        self.assertEqual(rows[header + 1], (
                            datetime(2025, 2, 3), datetime(2025, 2, 4), "Supplier payment\nWrapped reference 000042",
                            12345678.90, None, 7654321.10,
                        ))
                        self.assertEqual(rows[header + 2][3:], (None, 9876543.21, 17530864.31))
                        self.assertTrue(all(c.fill.patternType is None for row in workbook.active for c in row))
                    finally:
                        workbook.close()

    def test_providus_right_aligned_pdf_blocks_unverified_output(self):
        with TemporaryDirectory() as tmp:
            for problem in ("broken_balance", "missing_value_date", "wrong_totals"):
                with self.subTest(problem=problem):
                    source = Path(tmp) / f"{problem}.pdf"
                    create_providus_statement(source, **{problem: True})
                    response = self.post_pdf(source, bank="providus")
                    self.assertEqual(response.status_code, 422)
                    self.assertEqual(response.json()["detail"]["code"], "statement_mismatch")
                    self.assertNotIn("content-disposition", response.headers)

    def test_providus_final_notice_keeps_all_rows_and_printed_summary(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "synthetic-providus-notice.pdf"
            create_providus_statement(source, compact_summary=True, extra_page="terminal_notice")
            for bank in ("auto", "providus"):
                with self.subTest(bank=bank):
                    response = self.post_pdf(source, bank=bank)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["x-transaction-count"], "3")
                    self.assertEqual(response.headers["x-statement-check"], "unavailable")
                    workbook = load_workbook(BytesIO(response.content))
                    try:
                        self.assertEqual(workbook.sheetnames, ["Transactions"])
                        rows = list(workbook.active.values)
                        header = rows.index(("TXN DATE", "VAL DATE", "REMARKS", "DEBIT", "CREDIT", "BALANCE"))
                        summary = {row[0]: row[1] for row in rows[:header] if row[0] is not None}
                        self.assertEqual(summary, {
                            "Account name": "SYNTHETIC SERVICES", "Account number": "0000000007",
                            "Account type": "CURRENT A/C", "Statement period": "01-Feb-2025 to 28-Feb-2025",
                            "Closing balance": 17530859.26,
                        })
                        self.assertEqual([row[2] for row in rows[header + 1:]], [
                            "Supplier payment\nWrapped reference 000042", "Transfer received", "Account fee",
                        ])
                        self.assertTrue(all(c.fill.patternType is None for row in workbook.active for c in row))
                    finally:
                        workbook.close()

    def test_providus_notice_does_not_hide_unverified_ledger_content(self):
        with TemporaryDirectory() as tmp:
            for variant in (
                {"extra_page": "blank"}, {"extra_page": "interior_notice"},
                {"extra_page": "statement_amount"}, {"extra_page": "scanned_rows"}, {"extra_page": "vector_rows"},
                {"extra_page": "terminal_notice", "printed_closing": False},
                {"extra_page": "terminal_notice", "broken_balance": True},
            ):
                with self.subTest(variant=variant):
                    source = Path(tmp) / "unverified-providus.pdf"
                    create_providus_statement(source, compact_summary=True, **variant)
                    response = self.post_pdf(source, bank="providus")
                    self.assertEqual(response.status_code, 422)
                    self.assertEqual(response.json()["detail"]["code"], "statement_mismatch")
                    self.assertNotIn("content-disposition", response.headers)

    def test_password_required_wrong_then_correct(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "locked.pdf"
            create_statement(source, password="test-only-password")
            for fields in ({}, {"password": "incorrect"}):
                response = self.post_pdf(source, **fields)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["detail"]["code"], "pdf_password_required")
            self.assertEqual(self.post_pdf(source, password="test-only-password").status_code, 200)

    def test_do_not_download_unreconciled_rows(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "broken.pdf"
            create_statement(source, broken_balance=True)
            response = self.post_pdf(source)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["code"], "statement_mismatch")
        self.assertNotIn("content-disposition", response.headers)

    def test_invalid_bank_file_type_and_size(self):
        with TestClient(main.app) as client:
            file = ("sample.pdf", b"not-a-pdf", "application/pdf")
            self.assertEqual(client.post("/convert", files={"file": file}).status_code, 400)
            self.assertEqual(client.post("/convert", files={"file": file}, data={"bank": "invalid"}).status_code, 400)
            with patch.object(main, "MAX_UPLOAD_BYTES", 6):
                self.assertEqual(client.post("/convert", files={"file": file}).status_code, 413)

    def test_converter_rate_limit_still_applies_within_one_client_bucket(self):
        with TemporaryDirectory() as tmp, patch.object(main, "ANALYZE_RATE_LIMIT", 1):
            source = Path(tmp) / "example.pdf"
            create_statement(source)
            self.assertEqual(self.post_pdf(source).status_code, 200)
            blocked = self.post_pdf(source)
            self.assertEqual(blocked.status_code, 429)
            self.assertGreater(int(blocked.headers["retry-after"]), 0)

    def test_reconciliation_analysis_and_report_routes_remain_available(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "example.pdf"
            upload_dir = root / "uploads"
            download_dir = root / "downloads"
            upload_dir.mkdir()
            download_dir.mkdir()
            create_statement(source)
            with (
                patch.object(main, "UPLOAD_DIR", upload_dir),
                patch.object(main, "DOWNLOAD_DIR", download_dir),
                TestClient(main.app) as client,
                redirect_stdout(StringIO()),
            ):
                response = client.post("/analyze", files={
                    "file": ("synthetic-statement.pdf", source.read_bytes(), "application/pdf"),
                })
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(payload["summary"]["transactionCount"], 2)
                self.assertTrue(payload["summary"]["totalsMatch"])
                self.assertEqual(client.get(payload["downloadUrl"]).status_code, 200)
                self.assertEqual(client.post("/classify-analysis", json={}).status_code, 422)
                self.assertEqual(client.post("/analysis-narrative", json={}).status_code, 422)

    def test_multiple_accounts_stay_on_one_sheet_and_formulas_are_text(self):
        data = [{"metadata": {"account_name": "=1+1", "account_type": label},
                 "transactions": [{"date": "01-Jan-2025", "description": "=1+1",
                                   "debit": 1, "credit": 0, "balance": 10}]} for label in ("Wallet", "Savings")]
        workbook = load_workbook(BytesIO(build_statement_workbook(data)))
        self.assertEqual(workbook.sheetnames, ["Transactions"])
        values = [cell for row in workbook.active for cell in row if cell.value == "=1+1"]
        self.assertEqual(len(values), 4)
        self.assertTrue(all(cell.data_type == "s" for cell in values))
        workbook.close()


if __name__ == "__main__":
    unittest.main()
