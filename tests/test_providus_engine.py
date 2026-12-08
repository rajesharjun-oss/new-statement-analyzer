from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest

import fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from pdf_extractor import extract_transactions
from providus_engine import RIGHT_ALIGNED_METHOD
from validation import validate_totals


def _right(page, x, y, text):
    width = fitz.get_text_length(text, fontname="helv", fontsize=9)
    page.insert_text((x - width, y), text, fontsize=9)


def create_providus_statement(path, *, broken_balance=False, missing_value_date=False, wrong_totals=False,
                              printed_currency=True, compact_summary=False, extra_page=None, printed_closing=True):
    """Synthetic right-aligned data; no bank statement values or identifiers are used."""
    with fitz.open() as doc:
        page = doc.new_page()
        fields = (
            "Counterparty: ACCESS BANK", "Account Name: SYNTHETIC SERVICES", "Account Number: 0000000007",
            *(("Currency: NGN",) if printed_currency else ()), "Statement Period: 01-Feb-2025 to 28-Feb-2025",
            "Opening Balance: 20,000,000.00", "Closing Balance: 17,530,859.26",
            "Total Debit: 12,345,683.96" if wrong_totals else "Total Debit: 12,345,683.95",
            "Total Credit: 9,876,543.22" if wrong_totals else "Total Credit: 9,876,543.21",
        )
        if compact_summary:
            page.insert_text((32, 55), "Synthetic statement", fontsize=9)
            for index, (left, right) in enumerate((
                ("Cust. Name: SYNTHETIC SERVICES", "Start Date: 01-Feb-2025"),
                ("Acc. No: 0000000007", "End Date: 28-Feb-2025"),
                ("Acc. Type: CURRENT A/C", "Opening Bal: -"),
                ("", "Closing Bal: 17,530,859.26" if printed_closing else "Closing Bal: -"),
            )):
                y = 81 + index * 13
                if left:
                    page.insert_text((32, y), left, fontsize=9)
                page.insert_text((376, y), right, fontsize=9)
        else:
            for index, line in enumerate(fields):
                page.insert_text((32, 55 + index * 13), line, fontsize=9)
        for x, label in ((44, "TXN DATE"), (106, "VAL DATE"), (169, "REMARKS")):
            page.insert_text((x, 205), label, fontsize=9)
        for x, label in ((390, "DEBIT"), (454, "CREDIT"), (540, "BALANCE")):
            _right(page, x, 205, label)

        page.insert_text((44, 222), "03-Feb-2025", fontsize=9)
        page.insert_text((106, 222), "04-Feb-2025", fontsize=9)
        page.insert_text((169, 222), "Supplier payment", fontsize=9)
        _right(page, 390, 222, "12,345,678.90")
        _right(page, 540, 222, "7,654,321.10")
        page.insert_text((169, 233), "Wrapped reference 000042", fontsize=9)
        page.insert_text((169, 244), "Page 1 of 2", fontsize=9)

        page = doc.new_page()
        entries = (
            ("04-Feb-2025", "05-Feb-2025", "Transfer received", None, "9,876,543.21",
             "17,530,865.31" if broken_balance else "17,530,864.31"),
            ("05-Feb-2025", "05-Feb-2025", "Account fee", "5.05", None, "17,530,859.26"),
        )
        for index, (date, val, remarks, debit, credit, balance) in enumerate(entries):
            y = 90 + index * 20
            page.insert_text((44, y), date, fontsize=9)
            if index != 0 or not missing_value_date:
                page.insert_text((106, y), val, fontsize=9)
            page.insert_text((169, y), remarks, fontsize=9)
            if debit is not None:
                _right(page, 390, y, debit)
            if credit is not None:
                _right(page, 454, y, credit)
            _right(page, 540, y, balance)

        if extra_page:
            _add_extra_page(doc, extra_page)
        doc.save(path)


def _add_extra_page(doc, kind):
    page = doc.new_page(pno=1 if kind == "interior_notice" else -1)
    if kind == "blank":
        return
    page.insert_text((32, 66), "Providus Bank", fontsize=9)
    page.insert_text((32, 90), "For enquiries about this statement, contact customer service.", fontsize=9)
    page.insert_text((32, 104), "This statement is confidential.", fontsize=9)
    if kind == "statement_amount":
        _right(page, 454, 132, "42.00")
    if kind == "scanned_rows":
        pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 25, 25), False)
        pixmap.clear_with(40)
        page.insert_image(fitz.Rect(40, 260, 540, 585), pixmap=pixmap)
    if kind == "vector_rows":
        page.draw_line((40, 350), (540, 350), width=1)


class ProvidusEngineTests(unittest.TestCase):
    def test_both_routes_read_right_edges_and_headerless_page(self):
        with TemporaryDirectory() as directory:
            pdf = Path(directory) / "synthetic.pdf"
            create_providus_statement(pdf)
            for bank in ("auto", "providus"):
                with self.subTest(bank=bank), redirect_stdout(StringIO()):
                    result, = extract_transactions(pdf, bank, source_only=True)
                    metadata, rows = result["metadata"], result["transactions"]
                    self.assertEqual(metadata["bank"], "providus")
                    self.assertEqual(metadata["method"], RIGHT_ALIGNED_METHOD)
                    self.assertNotIn("extraction_issue", metadata)
                    self.assertTrue(validate_totals(rows, metadata)["totals_match"])
                    self.assertEqual([row["_page"] for row in rows], [1, 2, 2])
                    self.assertEqual(rows[0]["value_date"], "2025-02-04")
                    self.assertEqual(rows[0]["remarks"], "Supplier payment\nWrapped reference 000042")
                    self.assertEqual(rows[0]["debit"], Decimal("12345678.90"))
                    self.assertIsNone(rows[0]["credit"])
                    self.assertIsNone(rows[1]["debit"])
                    self.assertEqual(rows[1]["credit"], Decimal("9876543.21"))
                    self.assertEqual(rows[2]["balance"], Decimal("17530859.26"))


if __name__ == "__main__":
    unittest.main()
