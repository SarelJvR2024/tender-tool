"""
Tests for eskom_bulletin.py (Finding 549) - this source's own first test
file. Nothing here hits the real network: fetch_entries()/fetch_documents()
are monkeypatched directly, same discipline every sibling discovery test
already uses for its own fetch function.

Run: python3 engine/discovery/test_eskom_bulletin.py   (exit 1 on any failure)
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eskom_bulletin as eb  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def _entry(**over):
    base = {
        "TENDER_ID": 100001,
        "REFERENCE": "E1234GXMPTUT",
        "HEADER_DESC": "Supply and delivery of switchgear",
        "CLOSING_DATE": "2026-12-31T12:00:00",
        "PUBLISHEDDATE": "2026-11-01T00:00:00",
    }
    base.update(over)
    return base


def test_normalize_handles_a_whitespace_only_description_without_crashing():
    # Real, realistic shape, not a malformed one: entry.get("DESCRIPTION")
    # being a non-empty string ("   ") is truthy, but sh.clean() of it is
    # None - the old code chained .title() straight onto that with no
    # guard. Confirmed real by reproducing it directly against the real,
    # unmodified normalize() before this fix.
    entry = _entry(DESCRIPTION="   ")
    try:
        rel = eb.normalize(entry)
        check("normalize() does not crash on a whitespace-only DESCRIPTION", True)
        check("buyer falls back to plain 'ESKOM' with no department suffix", rel["buyer"] == "ESKOM", rel["buyer"])
    except Exception as ex:
        check(f"normalize() does not crash on a whitespace-only DESCRIPTION (raised {type(ex).__name__}: {ex})", False)


def test_normalize_still_appends_a_real_department_when_present():
    # Regression guard: the fix must not silently drop a GENUINE department
    # suffix while fixing the whitespace-only crash.
    entry = _entry(DESCRIPTION="transmission")
    rel = eb.normalize(entry)
    check("a real, non-blank DESCRIPTION is still title-cased onto buyer",
          rel["buyer"] == "ESKOM - Transmission", rel["buyer"])


def test_fetch_releases_does_not_lose_other_entries_when_one_fails_to_normalise():
    # Real incident this guards against: normalize() used to run unguarded
    # inside fetch_releases()'s own loop - one bad entry anywhere in a real
    # ~300-entry bulletin run raised straight out, losing every OTHER
    # already-processed entry too, not just the bad one. Deliberately NOT
    # the whitespace-DESCRIPTION shape the fix above already resolves (that
    # entry now normalises successfully and would prove nothing about this
    # separate guard) - a missing TENDER_ID (entry['TENDER_ID'] is a bracket
    # access, not .get(), so this still genuinely raises after that fix)
    # stands in for "any other, still-unknown way a future entry could fail
    # to normalise", which this per-item try/except exists to contain.
    good1 = _entry(TENDER_ID=1, REFERENCE="E1111AAA", HEADER_DESC="Tender A")
    bad = _entry(REFERENCE="E2222BBB", HEADER_DESC="Tender B")
    del bad["TENDER_ID"]
    good2 = _entry(TENDER_ID=3, REFERENCE="E3333CCC", HEADER_DESC="Tender C")

    real_fetch_entries = eb.fetch_entries
    eb.fetch_entries = lambda: [good1, bad, good2]
    logged = []
    try:
        out = eb.fetch_releases(with_documents=False, log=logged.append)
    finally:
        eb.fetch_entries = real_fetch_entries

    check("both good entries survive even though the middle one failed to normalise",
          len(out) == 2, [r["source_id"] for r in out])
    check("the surviving entries are exactly the two good ones, in order",
          [r["source_id"] for r in out] == ["1", "3"], [r["source_id"] for r in out])
    check("the failure was logged by reference, not silently swallowed",
          any("E2222BBB" in line for line in logged), logged)


def test_fetch_releases_one_entrys_document_fetch_failing_still_keeps_every_entry():
    # Pre-existing guard (already correct before this fix) - kept here as a
    # regression check now that this module finally has a test file at all.
    entry = _entry()

    def _raise(*a, **kw):
        raise RuntimeError("boom")

    real_fetch_entries, real_fetch_documents = eb.fetch_entries, eb.fetch_documents
    eb.fetch_entries = lambda: [{**entry, "DOCS": True}]
    eb.fetch_documents = _raise
    logged = []
    try:
        out = eb.fetch_releases(with_documents=True, log=logged.append)
    finally:
        eb.fetch_entries, eb.fetch_documents = real_fetch_entries, real_fetch_documents

    check("the entry itself still comes through with no documents", len(out) == 1, out)
    check("the document failure was logged", any("documents" in line.lower() for line in logged), logged)


test_normalize_handles_a_whitespace_only_description_without_crashing()
test_normalize_still_appends_a_real_department_when_present()
test_fetch_releases_does_not_lose_other_entries_when_one_fails_to_normalise()
test_fetch_releases_one_entrys_document_fetch_failing_still_keeps_every_entry()

if FAILS:
    print(f"\n{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("\nALL PASSED")
