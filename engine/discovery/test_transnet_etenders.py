"""
Tests for transnet_etenders.py (standing QA/robustness review, discovery
rotation) - this source's own first test file. Nothing here hits the real
network: fetch_list()/fetch_documents() are monkeypatched directly, same
discipline every sibling discovery test already uses for its own fetch
function.

Run: python3 engine/discovery/test_transnet_etenders.py   (exit 1 on any failure)
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import transnet_etenders as te  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def _row(**over):
    base = {
        "rowKey": 1, "tenderNumber": "T-001", "nameOfTender": "Supply of valves",
        "descriptionOfTender": "Supply and delivery of valves", "tenderStatus": "Open",
        "nameOfInstitution": "TNPA", "publishedDate": "2026-11-01T00:00:00", "closingDate": None,
    }
    base.update(over)
    return base


def test_normalize_handles_a_non_string_tenderstatus_without_crashing():
    # Real, reachable shape: this JSON feed's own "tenderStatus" field is
    # not reliably a string - a non-empty, non-string value (e.g. a bool)
    # is truthy, so the old `(row.get("tenderStatus") or "").lower()` call
    # reached `.lower()` directly on it and raised AttributeError.
    # Confirmed real by reproducing it directly against the real,
    # unmodified normalize() before this fix.
    row = _row(tenderStatus=True)
    try:
        rel = te.normalize(row)
        check("normalize() does not crash on a non-string tenderStatus", True)
    except Exception as ex:
        check(f"normalize() does not crash on a non-string tenderStatus (raised {type(ex).__name__}: {ex})", False)
        return
    check("the coerced status is still usable, not 'advertised' for a non-open value",
          rel["status"] != "advertised", rel["status"])


def test_normalize_still_maps_a_real_open_status_to_advertised():
    # Regression guard: the fix must not silently break the real, common
    # case - a genuine "Open" string still maps to "advertised".
    row = _row(tenderStatus="Open")
    rel = te.normalize(row)
    check("a genuine 'Open' tenderStatus still maps to status='advertised'", rel["status"] == "advertised", rel["status"])


def test_normalize_still_maps_a_real_closed_status_through_lowercased():
    row = _row(tenderStatus="Closed")
    rel = te.normalize(row)
    check("a genuine non-open tenderStatus is still lowercased through, not dropped", rel["status"] == "closed", rel["status"])


def test_fetch_releases_does_not_lose_other_rows_when_one_fails_to_normalise():
    # Real incident this guards against: normalize() used to run unguarded
    # inside fetch_releases()'s own loop - one bad row ANYWHERE in a real
    # ~100-row feed raised straight out, losing every OTHER already-
    # processed row too, not just the bad one. The tenderStatus crash shape
    # fixed above is now safe, so this test instead monkeypatches
    # normalize() itself to raise for one specific row - standing in for
    # "any other, still-unknown way a future row could fail to normalise",
    # which this per-row try/except exists to contain regardless of cause.
    good1 = _row(rowKey=1, tenderNumber="T-001")
    bad = _row(rowKey=2, tenderNumber="T-002")
    good2 = _row(rowKey=3, tenderNumber="T-003")

    real_fetch_list, real_normalize = te.fetch_list, te.normalize

    def _normalize_or_raise(row, docs=None):
        if row["rowKey"] == 2:
            raise RuntimeError("boom")
        return real_normalize(row, docs)

    te.fetch_list = lambda: [good1, bad, good2]
    te.normalize = _normalize_or_raise
    logged = []
    try:
        out = te.fetch_releases(with_documents=False, log=logged.append)
    finally:
        te.fetch_list, te.normalize = real_fetch_list, real_normalize

    check("both good rows survive even though the middle one failed to normalise",
          len(out) == 2, [r["source_id"] for r in out])
    check("the surviving rows are exactly the two good ones, in order",
          [r["source_id"] for r in out] == ["1", "3"], [r["source_id"] for r in out])
    check("the failure was logged by tenderNumber, not silently swallowed",
          any("T-002" in line and "WARNING" in line for line in logged), logged)


def test_fetch_releases_one_rows_document_fetch_failing_still_keeps_every_row():
    # Pre-existing guard (already correct before this fix) - kept here as a
    # regression check now that this module finally has a test file at all.
    row = _row()

    def _raise(*a, **kw):
        raise RuntimeError("boom")

    real_fetch_list, real_fetch_documents = te.fetch_list, te.fetch_documents
    te.fetch_list = lambda: [row]
    te.fetch_documents = _raise
    logged = []
    try:
        out = te.fetch_releases(with_documents=True, log=logged.append)
    finally:
        te.fetch_list, te.fetch_documents = real_fetch_list, real_fetch_documents

    check("the row itself still comes through with no documents", len(out) == 1, out)
    check("the document failure was logged", any("documents" in line.lower() for line in logged), logged)


test_normalize_handles_a_non_string_tenderstatus_without_crashing()
test_normalize_still_maps_a_real_open_status_to_advertised()
test_normalize_still_maps_a_real_closed_status_through_lowercased()
test_fetch_releases_does_not_lose_other_rows_when_one_fails_to_normalise()
test_fetch_releases_one_rows_document_fetch_failing_still_keeps_every_row()

if FAILS:
    print(f"\n{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("\nALL PASSED")
