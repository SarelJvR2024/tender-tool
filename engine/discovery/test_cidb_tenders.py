"""
Tests for cidb_tenders.py (standing QA/robustness review, discovery
rotation) - this source's own first test file. Nothing here hits the real
network: fetch_feed() is monkeypatched directly, same discipline every
sibling discovery test already uses for its own fetch function.

Run: python3 engine/discovery/test_cidb_tenders.py   (exit 1 on any failure)
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cidb_tenders as c  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def _row(**over):
    base = {
        "tender_ID": 1, "bid_number": "cidb 001 2526", "description": "Supply and delivery of valves",
        "realstatus": "Open", "tender_advert_file": None, "tender_briefing_file": None,
        "tender_advert_date_time": "2026-11-01T00:00:00", "tender_awards_date_time": None,
    }
    base.update(over)
    return base


def test_normalize_handles_a_non_string_description_without_crashing():
    # Real, reachable shape: this JSON feed's own "description" field is
    # not reliably a string - a non-empty, non-string value (e.g. an int)
    # is truthy, so the old `not description` guard let it straight through
    # to `"<" not in description`, which raises TypeError on anything not a
    # string. Confirmed real by reproducing it directly against the real,
    # unmodified normalize() before this fix.
    row = _row(description=12345)
    try:
        rel = c.normalize(row)
        check("normalize() does not crash on a non-string description", True)
        check("the coerced description is still usable as plain text", rel["description"] == "12345", rel["description"])
    except Exception as ex:
        check(f"normalize() does not crash on a non-string description (raised {type(ex).__name__}: {ex})", False)


def test_normalize_handles_a_non_string_realstatus_without_crashing():
    # Same bug class as the description fix above - a non-string truthy
    # realstatus (e.g. a bool) used to reach `.lower()` directly and raise
    # AttributeError.
    row = _row(realstatus=True)
    try:
        rel = c.normalize(row)
        check("normalize() does not crash on a non-string realstatus", True)
    except Exception as ex:
        check(f"normalize() does not crash on a non-string realstatus (raised {type(ex).__name__}: {ex})", False)


def test_normalize_still_extracts_a_real_embedded_link_from_a_genuine_html_description():
    # Regression guard: the fix must not silently drop a GENUINE embedded
    # link while fixing the non-string crash - this feed really does embed
    # <a href=...> links in some rows' own description field (see this
    # module's own header comment).
    row = _row(description='Supply of pumps. <a href="https://cidb.org.za/files/x.xlsx">Click here</a> to download the Pricing Schedule.')
    rel = c.normalize(row)
    check("the embedded link is pulled out into documents", any(d["url"].endswith("x.xlsx") for d in rel["documents"]), rel["documents"])
    check("the markup is stripped from the plain description", "<a" not in (rel["description"] or ""), rel["description"])


def test_fetch_releases_does_not_lose_other_rows_when_one_fails_to_normalise():
    # Real incident this guards against: normalize()/the realstatus filter
    # used to run unguarded inside a single list comprehension - one bad
    # row ANYWHERE in a real ~34-row feed raised straight out, losing every
    # OTHER already-processed row too, not just the bad one. The two crash
    # shapes fixed above (non-string description/realstatus) are now both
    # safe, so this test instead monkeypatches normalize() itself to raise
    # for one specific row - standing in for "any other, still-unknown way
    # a future row could fail to normalise", which this per-row try/except
    # exists to contain regardless of the specific cause.
    good1 = _row(tender_ID=1, bid_number="cidb 001 2526")
    bad = _row(tender_ID=2, bid_number="cidb 002 2526")
    good2 = _row(tender_ID=3, bid_number="cidb 003 2526")

    real_fetch_feed, real_normalize = c.fetch_feed, c.normalize

    def _normalize_or_raise(row):
        if row["tender_ID"] == 2:
            raise RuntimeError("boom")
        return real_normalize(row)

    c.fetch_feed = lambda: {"tm_tenders": [good1, bad, good2], "tender_count": 3}
    c.normalize = _normalize_or_raise
    logged = []
    try:
        out = c.fetch_releases(log=logged.append)
    finally:
        c.fetch_feed, c.normalize = real_fetch_feed, real_normalize

    check("both good rows survive even though the middle one failed to normalise",
          len(out) == 2, [r["source_id"] for r in out])
    check("the surviving rows are exactly the two good ones, in order",
          [r["source_id"] for r in out] == ["1", "3"], [r["source_id"] for r in out])
    check("the failure was logged by tender_ID, not silently swallowed",
          any("2" in line and "WARNING" in line for line in logged), logged)


def test_fetch_releases_still_filters_to_open_only():
    # Pre-existing behaviour (already correct before this fix) - kept here
    # as a regression check now that this module finally has a test file.
    open_row = _row(tender_ID=1, realstatus="Open")
    closed_row = _row(tender_ID=2, realstatus="Closed")

    real_fetch_feed = c.fetch_feed
    c.fetch_feed = lambda: {"tm_tenders": [open_row, closed_row], "tender_count": 2}
    try:
        out = c.fetch_releases(log=lambda *_: None)
    finally:
        c.fetch_feed = real_fetch_feed

    check("only the Open row is returned", [r["source_id"] for r in out] == ["1"], [r["source_id"] for r in out])


test_normalize_handles_a_non_string_description_without_crashing()
test_normalize_handles_a_non_string_realstatus_without_crashing()
test_normalize_still_extracts_a_real_embedded_link_from_a_genuine_html_description()
test_fetch_releases_does_not_lose_other_rows_when_one_fails_to_normalise()
test_fetch_releases_still_filters_to_open_only()

if FAILS:
    print(f"\n{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("\nALL PASSED")
