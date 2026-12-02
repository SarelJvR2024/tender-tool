"""
Tests for engine/discovery/boq_extraction.py - real BOQ line-item parsing off
a .xlsx/.xlsm workbook via sanral_fill.Workbook (+ its sheet_grid()/
sheet_names() extension).

No real buyer BOQ file is shipped here (none exists in this repo and a real
one would be a large, buyer-specific binary fixture) - instead every test
builds a MINIMAL, VALID .xlsx in memory with raw zipfile/XML (no openpyxl:
this repo has no spreadsheet-WRITING library either, same reasoning as
sanral_fill.py's own module docstring for why it doesn't use one for
reading). This still exercises the real path: Workbook opens real zip/XML
bytes, sheet_grid() reads them, detect_header_row()/extract_items_from_grid()
run on the real decoded cell values - nothing here is mocked.

    python3 engine/discovery/test_boq_extraction.py
"""
import io
import os
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ENGINE)
import sanral_fill  # noqa: E402
import boq_extraction as boq  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


# ---------------------------------------------------------------------------
# Minimal .xlsx builder - raw zipfile/XML, no third-party library, mirroring
# sanral_fill.py's own "no openpyxl" discipline.
# ---------------------------------------------------------------------------

class ExcelError(str):
    """Marks a cell as a real formula ERROR (t="e"), e.g. ExcelError("#DIV/0!") -
    distinct from a plain string value landing in the same spot."""


class ExcelBool:
    """Marks a cell as a real Excel BOOLEAN (t="b") - a checkbox-style
    data-validation cell, or "TRUE"/"FALSE" typed literally (Excel stores
    that as a boolean cell, not text) - distinct from a plain numeric or
    string value landing in the same spot. ExcelBool(True)/ExcelBool(False)."""
    def __init__(self, value):
        self.value = value


def _cell_xml(ref, value):
    if isinstance(value, ExcelError):
        return f'<c r="{ref}" t="e"><v>{value}</v></c>'
    if isinstance(value, ExcelBool):
        return f'<c r="{ref}" t="b"><v>{1 if value.value else 0}</v></c>'
    if isinstance(value, str):
        escaped = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return f'<c r="{ref}" t="inlineStr"><is><t>{escaped}</t></is></c>'
    return f'<c r="{ref}"><v>{value}</v></c>'


def _sheet_xml(rows):
    body = []
    for i, row in enumerate(rows, start=1):
        cells = []
        for j, value in enumerate(row):
            if value is None:
                continue
            col = sanral_fill.n2col(j + 1)
            cells.append(_cell_xml(f"{col}{i}", value))
        if cells:
            body.append(f'<row r="{i}">' + "".join(cells) + "</row>")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData>' + "".join(body) + '</sheetData></worksheet>')


def make_workbook_bytes(sheets):
    """sheets: {sheet_name: [[cell, ...], ...]} -> a minimal, valid .xlsx."""
    names = list(sheets)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            + "".join(
                f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                for i in range(len(names)))
            + "</Types>")
        z.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>')
        sheets_xml = "".join(f'<sheet name="{n}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, n in enumerate(names))
        z.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{sheets_xml}</sheets></workbook>')
        rels_xml = "".join(
            f'<Relationship Id="rId{i + 1}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i + 1}.xml"/>' for i in range(len(names)))
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + rels_xml + "</Relationships>")
        for i, name in enumerate(names):
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", _sheet_xml(sheets[name]))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_basic_boq_parsed_with_totals_excluded():
    data = make_workbook_bytes({"BOQ": [
        ["Description", "Unit", "Qty", "Rate", "Amount"],
        ["Excavate trenches in all materials", "m3", 120, 85.5, 10260],
        ["Supply and lay 300mm diameter pipe", "m", 450, 650, 292500],
        ["Sub Total", None, None, None, 302760],
        ["Backfill and compact in layers", "m3", 120, 45, 5400],
        ["Total", None, None, None, 308160],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(result["sheet"] == "BOQ", f"should parse the BOQ sheet, got {result['sheet']}")
    check(len(result["items"]) == 3, f"should extract exactly 3 real line items, got {len(result['items'])}")
    descs = [it["description"] for it in result["items"]]
    check("Sub Total" not in descs and "Total" not in descs, "subtotal/total rows must never become line items")
    first = result["items"][0]
    check(first["description"] == "Excavate trenches in all materials", f"wrong description: {first}")
    check(first["unit"] == "m3", f"unit should be read, got {first['unit']}")
    check(first["quantity"] == 120, f"quantity should be parsed as a number, got {first['quantity']}")
    check(first["rate_zar"] == 85.5, f"rate should be parsed as a number, got {first['rate_zar']}")
    check(first["amount_zar"] == 10260, f"amount should be parsed as a number, got {first['amount_zar']}")


def test_header_wording_variants_still_detected():
    """A different buyer's own template, different header wording, same real
    shape - must still be parsed, not require an exact SANRAL-style header."""
    data = make_workbook_bytes({"Pricing Schedule": [
        ["Item Description", "UOM", "Est. Qty", "Unit Rate (R)", "Total (R)"],
        ["Mobilisation and establishment", "sum", 1, 150000, 150000],
        ["Traffic accommodation for duration of works", "month", 18, 22000, 396000],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(len(result["items"]) == 2, f"should still detect the header and parse 2 items, got {result}")
    check(result["items"][1]["quantity"] == 18, f"quantity wrong: {result['items'][1]}")


def test_no_confident_header_leaves_items_empty_with_note():
    """A table with no quantity-like column at all (a returnable-schedule
    checklist, not a priced BOQ) must never be guessed at - items stays []
    with an honest explanation, not a fabricated line item."""
    data = make_workbook_bytes({"Returnables": [
        ["Document", "Required", "Submitted"],
        ["Tax clearance certificate", "Yes", "Yes"],
        ["B-BBEE certificate", "Yes", "No"],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(result["items"] == [], f"no BOQ-shaped table should ever produce items, got {result['items']}")
    check(bool(result["note"]), "an honest note must explain why nothing was parsed")
    check(result["sheet"] is None, "no sheet should be reported as the source when nothing was confidently parsed")


def test_non_numeric_quantity_column_rejected_as_false_positive():
    """A header row that happens to literally contain the words
    "description"/"quantity" but whose quantity column is text, not numbers,
    must be rejected - a coincidental header match is not a real BOQ. (Every
    row here also has no rate/amount, so the "at least one real number"
    item rule already empties it - still rejected, just honestly reported as
    "no item rows followed it" rather than a numeric-ratio failure; both are
    the same real outcome: items stay [].)"""
    data = make_workbook_bytes({"Sheet1": [
        ["Description", "Quantity"],
        ["Is a site visit compulsory", "Yes"],
        ["Is subcontracting permitted", "No"],
        ["Is a CIDB grading required", "Unclear"],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(result["items"] == [], f"a non-numeric 'quantity' column must be rejected, got {result['items']}")
    check(bool(result["note"]), "an honest note must explain why nothing was parsed")

    # The numeric-ratio rejection path specifically: a header row with a
    # genuine description+quantity match where MOST rows have a number in
    # some OTHER column (so they survive the "at least one number" item
    # rule) but the quantity column itself is not numeric for most of them.
    mixed = make_workbook_bytes({"Sheet1": [
        ["Description", "Quantity", "Amount"],
        ["Is a site visit compulsory", "Yes", 0],
        ["Is subcontracting permitted", "No", 0],
        ["Is a CIDB grading required", "Unclear", 0],
    ]})
    result2 = boq.parse_boq_workbook(io.BytesIO(mixed))
    check(result2["items"] == [], f"a non-numeric quantity column must still be rejected, got {result2['items']}")
    check("numeric quantity" in result2["note"] or "false-positive" in result2["note"] or "coincidental" in result2["note"],
          f"the note should explain the numeric-ratio rejection reason, got {result2['note']!r}")


def test_footer_note_in_the_description_column_is_not_fabricated_as_an_item():
    """A narrative note/signature line that happens to land in the same
    column as real descriptions, but carries NO number at all, must never be
    counted as a line item - every real BOQ row has at least one number."""
    data = make_workbook_bytes({"BOQ": [
        ["Description", "Unit", "Qty", "Rate", "Amount"],
        ["Excavate trenches in all materials", "m3", 120, 85.5, 10260],
        ["All rates to be read in conjunction with the specification", None, None, None, None],
        ["Signed on behalf of the Contractor: ______________", None, None, None, None],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(len(result["items"]) == 1, f"only the real, numbered row should become an item, got {result['items']}")
    check(result["items"][0]["description"] == "Excavate trenches in all materials",
          f"the one real item should be kept, got {result['items']}")


def test_skips_cover_sheet_and_finds_the_real_table_on_a_later_sheet():
    """A real BOQ workbook usually opens on an instructions/cover sheet
    before the priced schedule - the parser must try every sheet, not just
    the first, and report which one it actually used."""
    data = make_workbook_bytes({
        "Instructions": [
            ["Tenderers must complete this Bill of Quantities in full."],
            ["Prices are in South African Rand, excluding VAT."],
        ],
        "BOQ": [
            ["Description", "Unit", "Qty", "Rate", "Amount"],
            ["Supply and install streetlight poles", "no", 24, 8500, 204000],
        ],
    })
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(result["sheet"] == "BOQ", f"should skip the cover sheet and parse the real BOQ sheet, got {result['sheet']}")
    check(len(result["items"]) == 1, f"should find the one real item, got {result['items']}")


def test_unreadable_file_returns_honest_note_never_crashes():
    result = boq.parse_boq_workbook(io.BytesIO(b"this is not a zip file at all"))
    check(result["items"] == [], "an unreadable file must never produce fabricated items")
    check("opened" in result["note"], f"the note should say it couldn't be opened, got {result['note']!r}")


def test_formula_error_cell_is_null_not_a_fabricated_zero():
    """QA pass, 2026-10-24: a broken rate/amount formula (e.g. dividing by a
    blank cell) shows as #DIV/0! in the real workbook - of the standard Excel
    error codes, #DIV/0! is the only one containing a literal digit, so
    Workbook's own cell decode used to let award_outcomes.parse_rand() read
    it as the number 0.0: a BROKEN, unknown value looking exactly like a
    confirmed zero rate/amount. Quantity (a real number on this row) must
    still come through - only the broken columns go null."""
    data = make_workbook_bytes({"BOQ": [
        ["Description", "Unit", "Qty", "Rate", "Amount"],
        ["Supply and lay pipe - rate TBC", "m", 450, ExcelError("#DIV/0!"), ExcelError("#DIV/0!")],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(len(result["items"]) == 1, f"the row should still be kept (quantity is real) - got {result['items']}")
    item = result["items"][0]
    check(item["quantity"] == 450, f"quantity should be read normally, got {item['quantity']!r}")
    check(item["rate_zar"] is None, f"a #DIV/0! rate must be null, not a fabricated 0.0 - got {item['rate_zar']!r}")
    check(item["amount_zar"] is None, f"a #DIV/0! amount must be null, not a fabricated 0.0 - got {item['amount_zar']!r}")


def test_boolean_cell_in_a_numeric_column_is_null_not_a_fabricated_one_or_zero():
    """QA pass, 2026-12-02 (Finding 529): sanral_fill.Workbook.sheet_grid()
    genuinely decodes a real Excel boolean-typed cell (t="b") into a Python
    bool - the same decode rules cached() already uses. award_outcomes.
    parse_rand()'s own isinstance(raw, (int, float)) check used to accept a
    stray True/False the same as any other number (bool is a subclass of
    int in Python), silently fabricating rate_zar: 1.0 / amount_zar: 0.0
    for a cell that was never a rand amount at all - a buyer's own BOQ
    template can hold one in a Rate/Amount/Quantity column (a checkbox-
    style data-validation cell, or "TRUE"/"FALSE" typed literally). The
    exact same sibling-gap shape as the #DIV/0! fix just above: one
    malformed-cell-type guard present, the other missing."""
    data = make_workbook_bytes({"BOQ": [
        ["Description", "Unit", "Qty", "Rate", "Amount"],
        ["Excavate trenches in all materials", "m3", 120, ExcelBool(True), 10260],
        ["Supply and lay 300mm diameter pipe", "m", 450, 650, ExcelBool(False)],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(len(result["items"]) == 2, f"both rows should still be kept (quantity/rate is real on each) - "
                                      f"got {result['items']}")
    first, second = result["items"]
    check(first["quantity"] == 120, f"quantity should be read normally, got {first['quantity']!r}")
    check(first["rate_zar"] is None, f"a boolean True rate must be null, not a fabricated 1.0 - got {first['rate_zar']!r}")
    check(first["amount_zar"] == 10260, f"amount should be read normally, got {first['amount_zar']!r}")
    check(second["rate_zar"] == 650, f"rate should be read normally, got {second['rate_zar']!r}")
    check(second["amount_zar"] is None,
          f"a boolean False amount must be null, not a fabricated 0.0 - got {second['amount_zar']!r}")


def test_all_lump_sum_preliminaries_bill_is_not_rejected():
    """A genuine Preliminaries & General bill (and some smaller tenders'
    ENTIRE priced schedule) is routinely all lump-sum - a real rand Amount on
    every row, no Quantity/Rate at all (quantity is implicitly 1, left blank
    in the buyer's own template). This must still be accepted as a real
    priced schedule, not rejected as a coincidental header match the way a
    genuinely non-numeric table (test_non_numeric_quantity_column_rejected_
    as_false_positive, where every row also has a literal 0 amount) is."""
    data = make_workbook_bytes({"P and G": [
        ["Description", "Unit", "Qty", "Rate", "Amount"],
        ["Establishment of site - allow a lump sum", "sum", None, None, 85000],
        ["General overheads for duration of contract - allow a lump sum", "sum", None, None, 220000],
        ["Removal of site establishment on completion", "sum", None, None, 45000],
        ["Health and safety file compilation", "sum", None, None, 18000],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(result["sheet"] == "P and G", f"a real all-lump-sum bill must still be parsed, got {result}")
    check(len(result["items"]) == 4, f"all 4 real lump-sum lines should be items, got {result['items']}")
    check(result["items"][0]["amount_zar"] == 85000, f"amount should be read normally, got {result['items'][0]}")
    check(result["items"][0]["quantity"] is None, "quantity genuinely wasn't given - must stay null, never guessed")


def test_real_item_description_starting_with_the_word_total_is_not_dropped_as_a_subtotal_row():
    """A real, numbered BOQ line whose description happens to start with the word
    "Total" ("Total length of guardrail...", a real quantity item, not a running
    subtotal) must still be kept - the subtotal/total skip pattern must only fire
    when the description cell holds nothing but the bare total label itself."""
    data = make_workbook_bytes({"BOQ": [
        ["Description", "Unit", "Qty", "Rate", "Amount"],
        ["Total length of guardrail to be supplied and installed", "m", 850, 320, 272000],
        ["Total area of paving to be removed and relaid", "m2", 60, 410, 24600],
        ["Sub Total", None, None, None, 296600],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(len(result["items"]) == 2, f"both real 'Total ...' line items should be kept, got {result['items']}")
    descs = [it["description"] for it in result["items"]]
    check("Total length of guardrail to be supplied and installed" in descs, f"first real item dropped: {descs}")
    check("Total area of paving to be removed and relaid" in descs, f"second real item dropped: {descs}")
    check("Sub Total" not in descs, "the real 'Sub Total' row must still be excluded as a subtotal")


def test_negative_omission_credit_line_keeps_its_sign():
    """A BOQ "Omit"/credit line item - a real, if less common, row shape (an
    item being deducted from the bill, e.g. a provisional-sum adjustment) -
    text-typed here exactly as a buyer's own template would store it when
    the cell isn't a plain Excel number: either a literal minus sign or
    standard accounting parentheses notation. QA pass, 2026-11-07: this used
    to come back None (parens) or silently flip positive (minus sign) via
    award_outcomes.parse_rand()'s own bug - see that module's docstring."""
    data = make_workbook_bytes({"BOQ": [
        ["Description", "Unit", "Qty", "Rate", "Amount"],
        ["Supply and lay 300mm diameter pipe", "m", 450, 650, 292500],
        ["Omit: provisional sum for utility relocation (not required)", "sum", 1, None, "(R 45 000.00)"],
        ["Backfill and compact in layers", "m3", 120, "-45,00", "-5 400,00"],
    ]})
    result = boq.parse_boq_workbook(io.BytesIO(data))
    check(result["sheet"] == "BOQ", f"should still parse the BOQ sheet, got {result['sheet']}")
    items = {it["description"]: it for it in result["items"]}
    omit = items.get("Omit: provisional sum for utility relocation (not required)")
    check(omit is not None, f"the omission line must still be kept as a real item, got {result['items']}")
    if omit:
        check(omit["amount_zar"] == -45000.0,
              f"a parenthesised amount is accounting notation for negative, not a missing value - got {omit['amount_zar']!r}")
    backfill = items.get("Backfill and compact in layers")
    check(backfill is not None, f"the text-typed-rate/amount row must still be kept, got {result['items']}")
    if backfill:
        check(backfill["rate_zar"] == -45.0, f"a minus-signed rate must keep its sign, got {backfill['rate_zar']!r}")
        check(backfill["amount_zar"] == -5400.0, f"a minus-signed amount must keep its sign, got {backfill['amount_zar']!r}")


def main():
    test_basic_boq_parsed_with_totals_excluded()
    test_header_wording_variants_still_detected()
    test_no_confident_header_leaves_items_empty_with_note()
    test_non_numeric_quantity_column_rejected_as_false_positive()
    test_all_lump_sum_preliminaries_bill_is_not_rejected()
    test_footer_note_in_the_description_column_is_not_fabricated_as_an_item()
    test_skips_cover_sheet_and_finds_the_real_table_on_a_later_sheet()
    test_unreadable_file_returns_honest_note_never_crashes()
    test_formula_error_cell_is_null_not_a_fabricated_zero()
    test_boolean_cell_in_a_numeric_column_is_null_not_a_fabricated_one_or_zero()
    test_real_item_description_starting_with_the_word_total_is_not_dropped_as_a_subtotal_row()
    test_negative_omission_credit_line_keeps_its_sign()
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
