"""
Providus Bank Dedicated Table Extractor
"""
import pdfplumber
import math
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Tuple, Any

import fitz


RIGHT_ALIGNED_METHOD = "providus_right_aligned"
_RIGHT_HEADER = ("txn", "date", "val", "date", "remarks", "debit", "credit", "balance")
_DATE_FORMATS = ("%d-%b-%Y", "%d-%b-%y", "%d-%B-%Y", "%d-%B-%y", "%d/%m/%Y", "%d/%m/%y",
                 "%d-%m-%Y", "%d-%m-%y", "%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y")
_DATE_TOKEN = re.compile(r"(?:\d{1,2}[-/.](?:[a-zA-Z]{3,9}|\d{1,2})[-/.]\d{2,4}|\d{4}-\d{1,2}-\d{1,2})")
_AMOUNT = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2,3}"
_AMOUNT_TOKEN = re.compile(rf"(?:{_AMOUNT}|\({_AMOUNT}\))(?:[CD]R)?", re.I)
_PAGE_LABEL = re.compile(r"page\s+\d+(?:\s*(?:of|/)\s*\d+)?", re.I)
_NOTICE_MARKERS = (
    re.compile(r"providus", re.I),
    re.compile(r"enquir|inquir|contact|call us|customer service|customer care|complaint|support", re.I),
    re.compile(r"statement|disclaimer|confidential|privacy|computer.generated|discrepanc", re.I),
)
_SUMMARY_FIELDS = (
    ("account_name", re.compile(r"(?:(?:cust(?:omer)?|acc(?:t|ount)?)(?:\.\s*|\s+))?name\s*:?\s*(.+)", re.I)),
    ("account_number", re.compile(r"acc(?:t|ount)?(?:\.\s*|\s+)(?:no\.?|number)\s*:?\s*(\d{6,20})", re.I)),
    ("account_type", re.compile(r"acc(?:t|ount)?(?:\.\s*|\s+)type\s*:?\s*(.+)", re.I)),
)
_SUMMARY_CONTROL = re.compile(r"(start date|end date|opening bal(?:ance)?\.?|closing bal(?:ance)?\.?)\s*:?\s*(.*)", re.I)
_CURRENCY_PREFIX = re.compile(r"^(?:NGN|N|\u20a6)\s*", re.I)
_CENT = Decimal("0.01")


def _lines(page):
    lines = []
    for word in sorted(page.get_text("words"), key=lambda item: (item[1], item[0])):
        if not lines or abs(lines[-1][0][1] - word[1]) > 2.1:
            lines.append([word])
        else:
            lines[-1].append(word)
    return [sorted(line, key=lambda word: word[0]) for line in lines]


def _right_aligned_header(lines):
    for index, line in enumerate(lines):
        if tuple(w[4].lower().strip(":.") for w in line) == _RIGHT_HEADER:
            return index, line
    return None


def _date(token):
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(token, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _amount(token):
    suffix = token[-2:].upper()
    raw = token[:-2] if suffix in {"DR", "CR"} else token
    negative = suffix == "DR" or raw.startswith("(")
    value = Decimal(raw.strip("()").replace(",", ""))
    return -abs(value) if negative else value


def _compact_summary(page, lines):
    """Read the labeled two-column summary only when its statement dates are present."""
    fields = {}
    controls = {}
    for line in lines:
        left = " ".join(word[4] for word in line if word[0] < page.rect.width * 0.6)
        right = " ".join(word[4] for word in line if word[0] >= page.rect.width * 0.6)
        for field, pattern in _SUMMARY_FIELDS:
            match = pattern.fullmatch(left)
            if match:
                fields[field] = match[1].strip()
                break
        match = _SUMMARY_CONTROL.fullmatch(right)
        if match:
            controls[match[1].lower().split()[0]] = match[2].strip()

    start = controls.get("start", "")
    end = controls.get("end", "")
    if not _date(start) or not _date(end):
        return {}
    fields["statement_period"] = f"{start} to {end}"
    for bound in ("opening", "closing"):
        token = _CURRENCY_PREFIX.sub("", controls.get(bound, ""))
        if _AMOUNT_TOKEN.fullmatch(token):
            fields[f"{bound}_balance"] = _amount(token)
    return fields


def _terminal_notice(page, lines, first_page, remarks_start):
    """Require recognizable notice text and rule out visible or scanned ledger content."""
    if not lines:
        return False
    words = [word for line in lines for word in line]
    text = " ".join(word[4] for word in words)
    if not all(pattern.search(text) for pattern in _NOTICE_MARKERS):
        return False

    # This notice variant has header/footer content but no marks in the ledger area.
    top, bottom = page.rect.height * 0.28, page.rect.height * 0.8
    if any(
        (word[3] >= top and word[1] <= bottom)
        or (word[0] < remarks_start and _DATE_TOKEN.fullmatch(word[4]))
        or _AMOUNT_TOKEN.fullmatch(_CURRENCY_PREFIX.sub("", word[4]))
        for word in words
    ):
        return False
    if any(item["rect"].y1 >= top and item["rect"].y0 <= bottom for item in page.get_drawings()):
        return False
    first_images = {image["digest"] for image in first_page.get_image_info(hashes=True)}
    for image in page.get_image_info(hashes=True):
        box = fitz.Rect(image["bbox"])
        if (image["digest"] not in first_images or box.get_area() >= page.rect.get_area() * 0.06
                or (box.y1 >= top and box.y0 <= bottom)):
            return False
    return True


def _balances_match(rows, metadata):
    opening = metadata.get("opening_balance")
    closing = metadata.get("closing_balance")

    def check(ordered):
        balance = Decimal(str(opening)) if opening is not None else None
        for row in ordered:
            if balance is not None and abs(balance - (row["debit"] or 0) + (row["credit"] or 0) - row["balance"]) >= _CENT:
                return False
            balance = row["balance"]
        return closing is None or abs(balance - Decimal(str(closing))) < _CENT

    return check(rows) or check(reversed(rows))


def extract_providus_right_aligned(pdf_path: Path, metadata: Dict[str, Any], max_pages=None):
    """Extract the six-column TXN DATE / VAL DATE statement without reclassifying amounts."""
    transactions = []
    incomplete = False
    with fitz.open(pdf_path) as document:
        if not len(document):
            return [], {}
        first_lines = _lines(document[0])
        header = _right_aligned_header(first_lines)
        if header is None:
            return [], {}
        header_index, headings = header

        for page_index in range(min(len(document), max_pages) if max_pages else len(document)):
            lines = first_lines if page_index == 0 else _lines(document[page_index])
            page_header = header if page_index == 0 else _right_aligned_header(lines)
            if (page_header is None and page_index == len(document) - 1 and transactions
                    and _terminal_notice(document[page_index], lines, document[0], headings[4][0] - 1)):
                printed_summary = _compact_summary(document[0], first_lines[:header_index])
                if printed_summary.get("closing_balance", metadata.get("closing_balance")) is not None:
                    metadata = {**metadata, **printed_summary}
                    continue
            if page_header is not None:
                index, headings = page_header
                lines = lines[index + 1:]
            value_date_start = headings[2][0]
            remarks_start = headings[4][0] - 1
            remarks_end = headings[5][0] - 5
            # Amounts share the header's right edge even when wider than its label.
            money_edges = tuple(zip(("debit", "credit", "balance"), (word[2] for word in headings[5:])))
            row = None
            last_y = None
            page_rows = 0
            for line in lines:
                y = line[0][1]
                dates = [w for w in line if w[2] < remarks_start and _DATE_TOKEN.fullmatch(w[4])]
                amounts = {}
                amount_indices = set()
                duplicate = False
                for index, word in enumerate(line):
                    if not _AMOUNT_TOKEN.fullmatch(word[4]):
                        continue
                    for field, edge in money_edges:
                        if abs(word[2] - edge) <= 2.5:
                            duplicate |= field in amounts
                            amounts[field] = _amount(word[4])
                            amount_indices.add(index)
                            break

                if dates:
                    has_date_pair = len(dates) == 2 and dates[0][2] < value_date_start <= dates[1][0]
                    if not amounts and not has_date_pair:
                        continue
                    row = None
                    if duplicate or not has_date_pair or "balance" not in amounts or not amounts.keys() & {"debit", "credit"}:
                        incomplete = True
                        continue
                    date, value_date = (_date(word[4]) for word in dates)
                    if not date or not value_date:
                        incomplete = True
                        continue
                    remarks = " ".join(w[4] for i, w in enumerate(line)
                                       if i not in amount_indices and remarks_start <= w[0] < remarks_end)
                    row = {
                        "date": date, "value_date": value_date, "description": remarks, "remarks": remarks,
                        "debit": amounts.get("debit"), "credit": amounts.get("credit"), "balance": amounts["balance"],
                        "category": "Uncategorized", "_page": page_index + 1, "_row": page_rows + 1,
                    }
                    transactions.append(row)
                    last_y = y
                    page_rows += 1
                elif row is not None and not amounts and 0 < y - last_y <= 15:
                    if all(remarks_start <= word[0] and word[2] < remarks_end for word in line):
                        continuation = " ".join(word[4] for word in line)
                        if not _PAGE_LABEL.fullmatch(continuation):
                            row["description"] = row["remarks"] = "\n".join(filter(None, (row["remarks"], continuation)))
                            last_y = y
            incomplete |= not page_rows

    if not transactions:
        return [], {}
    metadata = {**metadata, "bank": "providus", "method": RIGHT_ALIGNED_METHOD, "validation_tolerance": "0"}
    if incomplete or any(not row["remarks"] for row in transactions):
        metadata["partial_extraction"] = True
        metadata["extraction_issue"] = "One or more Providus statement rows or pages could not be read completely."
    elif not _balances_match(transactions, metadata):
        metadata["extraction_issue"] = "The Providus running balances do not reconcile."
    return transactions, metadata


def detect_providus_columns(words: List[Dict[str, Any]]) -> Dict[str, Tuple[float, float]] | None:
    """
    Detect column boundaries for Providus Bank (TXN DATE | VAL DATE | REMARKS | DEBIT | CREDIT | BALANCE)
    """
    header_keywords = ["TXN", "DATE", "VAL", "REMARKS", "DEBIT", "CREDIT", "BALANCE", "DESCRIPTION", "DETAILS", "NARRATION"]
    
    header_words = []
    for w in words:
        txt = w["text"].upper().strip()
        if any(k in txt for k in header_keywords):
            header_words.append(w)
            
    if len(header_words) < 3:
        return None
        
    # Group by Y to find the main header line (typically around top=153)
    # Using a simple Y tolerance grouping
    tops = [w['top'] for w in header_words]
    tops.sort()
    
    best_band = []
    for t in set([round(x, 1) for x in tops]):
        band = [w for w in header_words if abs(w['top'] - t) < 3.0]
        if len(band) > len(best_band):
            best_band = band
            
    if len(best_band) < 3:
        return None

    def find_col(sub: str):
        for w in best_band:
            if sub in w["text"].upper():
                return w["x0"], w["x1"]
        return None, None

    # Providus columns can vary slightly (REMARKS, DESCRIPTION, DETAILS, NARRATION)
    x_txn_l, x_txn_r   = find_col("TXN")
    x_val_l, x_val_r   = find_col("VAL")
    x_rem_l, x_rem_r   = find_col("REMARKS")
    if x_rem_l is None: x_rem_l, x_rem_r = find_col("DESCRIPTION")
    if x_rem_l is None: x_rem_l, x_rem_r = find_col("DETAILS")
    if x_rem_l is None: x_rem_l, x_rem_r = find_col("NARRATION")
    
    x_deb_l, x_deb_r   = find_col("DEBIT")
    x_cred_l, x_cred_r = find_col("CREDIT")
    x_bal_l, x_bal_r   = find_col("BALANCE")

    if x_txn_l is None:
        return None

    cols = [("date", x_txn_l, x_txn_r if x_txn_r else x_txn_l + 50)]
    
    if x_val_l is not None:
        cols.append(("value_date", x_val_l, x_val_r if x_val_r else x_val_l + 50))
    if x_rem_l is not None:
        cols.append(("description", x_rem_l, x_rem_r if x_rem_r else x_rem_l + 60))
    if x_deb_l is not None:
        cols.append(("debit", x_deb_l, x_deb_r if x_deb_r else x_deb_l + 40))
    if x_cred_l is not None:
        cols.append(("credit", x_cred_l, x_cred_r if x_cred_r else x_cred_l + 40))
    if x_bal_l is not None:
        cols.append(("balance", x_bal_l, x_bal_r if x_bal_r else x_bal_l + 40))
        
    cols = sorted(cols, key=lambda x: x[1])
    
    # Calculate cuts intelligently
    cut_points = []
    for i in range(len(cols) - 1):
        name1, l1, r1 = cols[i]
        name2, l2, r2 = cols[i+1]
        
        # Give previous column maximum space by cutting right before the next column starts
        mid = l2 - 3
        
        cut_points.append(mid)

    cuts = {}
    for i, (name, l, r) in enumerate(cols):
        start = cut_points[i-1] if i > 0 else -math.inf
        end = cut_points[i] if i < len(cut_points) else math.inf
        cuts[name] = (start, end)
        
    return cuts

def extract_providus_via_tables(pdf_path: Path, metadata: Dict[str, Any], pdf: pdfplumber.PDF = None) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    from pdf_extractor import parse_date_smart, first_money, is_noise_row
    txns = []
    
    # If pdf handle is provided, use it, otherwise open
    if pdf is None:
        _pdf_handle = pdfplumber.open(pdf_path)
        _auto_close = True
    else:
        _pdf_handle = pdf
        _auto_close = False
        
    try:
        # Step 1: Find the global table cuts across all pages using the first page
        words = _pdf_handle.pages[0].extract_words()
        cuts = detect_providus_columns(words)
        
        if not cuts:
             print("WARN: Could not detect Providus column bounds")
             return [], {}
             
        print(f"DEBUG: Active Providus Cuts: {cuts}")
        
        # Build column bounds list for easy lookup
        # Each item is (name, min_x, max_x)
        col_list = []
        for name, bounds in cuts.items():
             col_list.append((name, bounds[0], bounds[1]))
             
        for pg_num, page in enumerate(_pdf_handle.pages):
            words = page.extract_words()
            
            # Group words by Y coordinate (lines)
            rows_dict = {}
            for w in words:
                y = round(w['top'] / 3) * 3 # 3pt tolerance
                if y not in rows_dict:
                    rows_dict[y] = []
                rows_dict[y].append(w)
                
            for y in sorted(rows_dict.keys()):
                row_words = rows_dict[y]
                
                # Assign words to columns
                row_dict = {name: [] for name, _, _ in col_list}
                for w in sorted(row_words, key=lambda w: w['x0']):
                    for name, min_x, max_x in col_list:
                        if min_x <= w['x0'] < max_x:
                            row_dict[name].append(w['text'])
                            break
                            
                # Join words in each column
                for name in row_dict:
                    row_dict[name] = " ".join(row_dict[name]).strip()
                    
                # Check if it's a valid date row or continuation row
                if not any(row_dict.values()):
                    continue
                    
                date_str = row_dict.get("date", "")
                parsed_date = parse_date_smart(date_str)
                
                desc = row_dict.get("description", "")
                
                if parsed_date:
                    # New transaction
                    debit_str = first_money(row_dict.get("debit", ""))
                    credit_str = first_money(row_dict.get("credit", ""))
                    bal_str = first_money(row_dict.get("balance", ""))
                    
                    debit = float(debit_str.replace(",", "")) if debit_str else 0.0
                    credit = float(credit_str.replace(",", "")) if credit_str else 0.0
                    bal = float(bal_str.replace(",", "")) if bal_str else 0.0
                    
                    # Extract reference if present (often /digits at the end)
                    ref = ""
                    ref_match = re.search(r'/(\d{10,})$', desc.strip())
                    if ref_match:
                        ref = ref_match.group(1)
                    
                    txn = {
                        "date": parsed_date,
                        "value_date": parse_date_smart(row_dict.get("value_date", "")) or parsed_date,
                        "description": desc,
                        "reference": ref, 
                        "debit": debit,
                        "credit": credit,
                        "balance": bal,
                        "category": "Uncategorized",
                        "remarks": desc
                    }
                    
                    if not is_noise_row(txn):
                        txns.append(txn)
                        
                elif txns and desc and not any([row_dict.get("debit"), row_dict.get("credit")]):
                    # Continuation row: merge description into the last transaction
                    txns[-1]["description"] += " " + desc
                    txns[-1]["remarks"] = txns[-1]["description"]

    finally:
        if _auto_close:
            _pdf_handle.close()

    return txns, metadata
