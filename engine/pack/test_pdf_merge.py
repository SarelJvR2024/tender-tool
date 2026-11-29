"""
Focused tests for the naive-UTC "today" bug (Finding 37/38's own bug class -
a bridge worker container has no TZ set and runs in UTC by default, so a
naive datetime.date.today() is one calendar day behind the real SAST date
for the 00:00-01:59 SAST window every day) in two engine/pack/ call sites,
neither of which had a dedicated test file before this.

Run: python3 engine/pack/test_pdf_merge.py
"""
import datetime as real_datetime
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ENGINE, "cv"))
sys.path.insert(0, os.path.join(ENGINE, "pack_generator"))
sys.path.insert(0, os.path.join(ENGINE, "general"))
sys.path.insert(0, ENGINE)
import pdf_merge  # noqa: E402
import process_pack_jobs as ppj  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


class FixedDateTime(real_datetime.datetime):
    """The system clock at UTC 2026-10-20 23:30 (= SAST 2026-10-21 01:30,
    inside the 00:00-01:59 SAST bad window)."""
    @classmethod
    def now(cls, tz=None):
        base = real_datetime.datetime(2026, 10, 20, 23, 30, tzinfo=real_datetime.timezone.utc)
        return base.astimezone(tz) if tz else base


class FixedDate(real_datetime.date):
    """What a naive datetime.date.today() would read under the same fake
    UTC clock as FixedDateTime above - patched too (not just .datetime.now)
    so these tests still catch a regression to the OLD naive form, not just
    a hypothetical one that happens to keep using datetime.now."""
    @classmethod
    def today(cls):
        return real_datetime.date(2026, 10, 20)


def _patch_clock(mod):
    """Patches mod.datetime.datetime AND mod.datetime.date; returns the
    (real_datetime, real_date) pair to restore."""
    real_dt, real_date = mod.datetime.datetime, mod.datetime.date
    mod.datetime.datetime, mod.datetime.date = FixedDateTime, FixedDate
    return real_dt, real_date


def _restore_clock(mod, saved):
    mod.datetime.datetime, mod.datetime.date = saved


def test_expiry_warning_catches_a_document_expired_real_yesterday():
    print("expiry_warning(): a document that expired exactly 'real yesterday'")
    # Finding (2026-10-21): `exp < today`'s naive `today` fallback still read
    # 2026-10-20 inside the bad window (the same as the real "yesterday"), so
    # a document whose expiry is 2026-10-20 was never flagged EXPIRED -
    # silently missing from the assembled submission pack's own warnings.
    saved = _patch_clock(pdf_merge)
    try:
        warning = pdf_merge.expiry_warning("2026-10-20", None)
    finally:
        _restore_clock(pdf_merge, saved)
    check("a document expired real-yesterday is flagged EXPIRED, not silently valid",
          warning is not None and "EXPIRED 2026-10-20" in warning, warning)


def test_expiry_warning_does_not_false_flag_a_document_valid_today():
    print("expiry_warning(): a document expiring exactly on the real SAST today (mirror case)")
    saved = _patch_clock(pdf_merge)
    try:
        warning = pdf_merge.expiry_warning("2026-10-21", None)
    finally:
        _restore_clock(pdf_merge, saved)
    check("a document expiring ON the real SAST today is still valid, not falsely flagged",
          warning is None, warning)


class FakeClient:
    """.select/.update/.insert, the exact shape sync_position_suggestions()
    calls. No filters applied beyond what the function itself needs -
    this fake exists only to drive its control flow, not model real
    PostgREST filtering."""

    def __init__(self, tables):
        self.tables = tables
        self.inserts = []

    def select(self, table, filters=None, order=None):
        return list(self.tables.get(table, []))

    def update(self, table, filters, body):
        raise AssertionError("not expected in this test")

    def insert(self, table, body):
        self.inserts.append(body)


def test_sync_position_suggestions_skips_a_tender_closed_real_yesterday():
    print("sync_position_suggestions(): a SANRAL tender that closed exactly 'real yesterday'")
    # Finding (2026-10-21): the naive `today` fallback kept re-ranking a
    # tender whose closing_date was real-yesterday for one extra cycle
    # inside the bad window, since `closing_date < naive_today` was False
    # (both read 2026-10-20).
    tables = {
        "tender_requirements": [{"tender_id": "t1", "company_id": None, "is_alternate": False,
                                 "position_code": "PL", "position_description": "Project Leader"}],
        "tenders": [{"id": "t1", "family": "Conventional Consultant Tender", "closing_date": "2026-10-20"}],
        "tender_packs": [{"id": "pk1", "tender_id": "t1", "company_id": "co1"}],
        "people": [], "projects": [], "tender_pack_assignments": [],
    }
    client = FakeClient(tables)
    saved = _patch_clock(ppj)
    try:
        written = ppj.sync_position_suggestions(client, today=None)
    finally:
        _restore_clock(ppj, saved)
    check("a tender closed real-yesterday is skipped (no wasted re-ranking), not re-scored",
          written == 0 and client.inserts == [], (written, client.inserts))


def test_contents_docx_survives_a_control_character_in_tender_text():
    print("_contents_docx(): a control character anywhere in a tender's own text must not crash the contents page")
    # Finding (2026-11-04): heading_lines/rows[]['title']/rows[]['note']/notes
    # all ultimately trace back to a tender's own buyer-published/OCR'd text
    # - the same uncontrolled source engine/make_envelope_covers.py's sibling
    # fix (2026-11-04) already found capable of a stray control character,
    # which python-docx rejects with a raw ValueError. This is the one
    # contents-page builder BOTH the general and SANRAL pack pipelines call.
    import tempfile
    rows = [{"envelope": "Company documents", "title": "A doc\x0btitle", "status": "not_included",
             "note": "reason with a \x0bcontrol char", "start": 0, "end": 0}]
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "contents.docx")
        try:
            pdf_merge._contents_docx(path, ["Heading with a \x0bcontrol char"], rows, ["a note with \x0bcontrol too"])
            ok = os.path.exists(path)
        except ValueError:
            ok = False
        check("a control character in heading/row/note text does not crash docx generation", ok)


def test_write_guide_survives_a_control_character_in_tender_text():
    print("build_general_pack.write_guide(): a control character in the tender's own description/buyer must not crash the completion guide")
    import tempfile

    import build_general_pack as bgp
    manifest = {"forms": []}
    ctx = {"tender": {"contract_no": "C1", "buyer": "A \x0bbuyer", "description": "a desc\x0bription"},
           "company": {}, "answers": {}, "signatory": {}}
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "guide.docx")
        try:
            bgp.write_guide(path, manifest, ctx, {}, [])
            ok = os.path.exists(path)
        except ValueError:
            ok = False
        check("a control character in contract_no/buyer/description does not crash the completion guide", ok)


def test_write_guide_survives_a_control_character_in_a_forms_label_or_by_hand_reason():
    print("build_general_pack.write_guide(): a control character in a form's own label/title or a "
          "by_hand reason (traced back to an uploaded document's own filename) must not crash the completion guide")
    # Finding (2026-11-06): the sibling test above only ever exercised write_guide()'s
    # top-level tender fields (contract_no/buyer/description) - manifest["forms"] was
    # always [] and by_hand always [] there, so the per-form loop (writing f['label']/
    # f['title']) and the "STILL TO DO BY HAND" loop (writing by_hand's own title/
    # reason, which traces back through requirements.py to an uploaded document's own
    # filename) were never actually run under this control-character test at all.
    import tempfile

    import build_general_pack as bgp
    manifest = {"forms": [{"code": "1", "label": "SBD\x0b1", "title": "Invitation to bid\x0b", "status": "manual"}]}
    ctx = {"tender": {"contract_no": "C1", "buyer": "A buyer", "description": "a description"},
           "company": {}, "answers": {}, "signatory": {}}
    by_hand = [{"title": "SBD 4", "reason": "Only a scanned PDF edition was published (scan\x0b.pdf, read by OCR) - "
                                            "nothing can be typed onto a scan."}]
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "guide2.docx")
        try:
            bgp.write_guide(path, manifest, ctx, {}, by_hand)
            ok = os.path.exists(path)
        except ValueError:
            ok = False
        check("a control character in a form's label/title or a by_hand reason does not crash the completion guide", ok)


def test_stamp_renders_a_smart_quote_en_dash_as_the_real_glyph_not_a_question_mark():
    print("_stamp()/_pdf_text(): a smart quote/en-dash in the stamp text must render as the real character")
    # Finding 131 (2026-11-05, same bug class as engine/general/fill_flat_pdf.py's
    # own _pdf_str() fix): the stamp's overlay font declares /Encoding
    # /WinAnsiEncoding (cp1252), but _pdf_text() used to encode with "latin-1" -
    # a different single-byte encoding that silently replaces a smart quote/
    # en-dash (U+2019/U+2013) with "?" instead of the real cp1252 glyph.
    # stamp_label is normally just a plain contract number, but _pdf_text()
    # itself is general-purpose, so this proves the fix directly, not via a
    # caller that happens never to pass one of these characters today.
    import tempfile

    import pdfplumber
    from pypdf import PageObject, PdfWriter

    page = PageObject.create_blank_page(width=300, height=100)
    pdf_merge._stamp(page, "O’Brien–Smith Civils")
    writer = PdfWriter()
    writer.add_page(page)
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "stamp.pdf")
        with open(out, "wb") as fh:
            writer.write(fh)
        with pdfplumber.open(out) as pdf:
            text = pdf.pages[0].extract_text() or ""
    check("the real right single quote (’) is on the stamped page, not a '?' placeholder", "’" in text, repr(text))
    check("the real en dash (–) is on the stamped page, not a '?' placeholder", "–" in text, repr(text))
    check("no '?' placeholder leaked into the stamp in place of the real punctuation", "?" not in text, repr(text))


def test_verify_pack_catches_two_same_prefix_sections_with_swapped_page_ranges():
    print("verify_pack(): two sections sharing the same first-3-words head (every key-person-slot row on a "
          "combined/bundled tender: assemble_pack.py's own 'Forms B1-B2 - Position N (CODE)') must not let their "
          "page ranges swap on the printed contents page undetected (QA pass, 2026-11-29, Finding 523)")
    # Before this fix, verify_pack()'s own contents-page cross-check tested
    # `head in flat` and `pages in flat` as two INDEPENDENT membership tests
    # on the whole flattened contents-page text, never that `pages` sits
    # near THIS row's own `head` - so when the SAME head is shared by every
    # key-person-slot row (the real, common case on any combined/bundled
    # SANRAL tender), a real printed-contents-page bug where two rows' own
    # page ranges get swapped with each other went completely undetected:
    # `head` is trivially present (shared by every sibling row) and `pages`
    # is present too, just attached to a different row.
    class FakePage:
        def __init__(self, text=""):
            self._text = text

        def extract_text(self):
            return self._text

    class FakeOutlineItem:
        def __init__(self, title):
            self.title = title

    class FakeReader:
        def __init__(self, path, pages=None, outline=None):
            self.pages = pages
            self.outline = [FakeOutlineItem(t) for t in (outline or [])]

    manifest = {
        "page_count": 10,
        "sections": [
            {"title": "Contents", "start_page": 1, "end_page": 1},
            {"title": "Forms B1-B2 - Position 1 (PL)", "start_page": 2, "end_page": 3},
            {"title": "Forms B1-B2 - Position 2 (DS)", "start_page": 4, "end_page": 5},
            {"title": "Forms B1-B2 - Position 3 (CE)", "start_page": 6, "end_page": 10},
        ],
        "omitted": [],
        "checklist": [{"status": "included"}] * 3,
    }
    outline = ["Contents", "Forms B1-B2 - Position 1 (PL)", "Forms B1-B2 - Position 2 (DS)",
              "Forms B1-B2 - Position 3 (CE)"]

    def pages_for(contents_text):
        return ([FakePage(contents_text)] + [FakePage(f"Page {i} of 10 - stamp") for i in range(2, 11)])

    correct_text = ("Pack checklist: 3 documents included "
                    "Forms B1-B2 - Position 1 (PL) 2-3 Included "
                    "Forms B1-B2 - Position 2 (DS) 4-5 Included "
                    "Forms B1-B2 - Position 3 (CE) 6-10 Included")
    # Positions 2 and 3's own page ranges genuinely swapped on the printed
    # contents page - the ACTUAL pack (manifest["sections"] above) still has
    # the correct page assignment; only what the contents page itself PRINTS
    # to the reader is wrong, exactly the shape this check exists to catch.
    swapped_text = ("Pack checklist: 3 documents included "
                    "Forms B1-B2 - Position 1 (PL) 2-3 Included "
                    "Forms B1-B2 - Position 2 (DS) 6-10 Included "
                    "Forms B1-B2 - Position 3 (CE) 4-5 Included")

    real_reader = pdf_merge.PdfReader
    try:
        pdf_merge.PdfReader = lambda path, _p=pages_for(correct_text), _o=outline: FakeReader(path, _p, _o)
        correct_problems = [p for p in pdf_merge.verify_pack("fake.pdf", manifest) if "contents entry" in p]
        check("a correctly-paired contents page is not falsely flagged", correct_problems == [], correct_problems)

        pdf_merge.PdfReader = lambda path, _p=pages_for(swapped_text), _o=outline: FakeReader(path, _p, _o)
        swapped_problems = [p for p in pdf_merge.verify_pack("fake.pdf", manifest) if "contents entry" in p]
        check("Position 2's own swapped page range is caught", any("Position 2" in p for p in swapped_problems),
              swapped_problems)
        check("Position 3's own swapped page range is caught", any("Position 3" in p for p in swapped_problems),
              swapped_problems)
    finally:
        pdf_merge.PdfReader = real_reader


def main():
    test_expiry_warning_catches_a_document_expired_real_yesterday()
    test_expiry_warning_does_not_false_flag_a_document_valid_today()
    test_sync_position_suggestions_skips_a_tender_closed_real_yesterday()
    test_contents_docx_survives_a_control_character_in_tender_text()
    test_write_guide_survives_a_control_character_in_tender_text()
    test_write_guide_survives_a_control_character_in_a_forms_label_or_by_hand_reason()
    test_stamp_renders_a_smart_quote_en_dash_as_the_real_glyph_not_a_question_mark()
    test_verify_pack_catches_two_same_prefix_sections_with_swapped_page_ranges()
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
