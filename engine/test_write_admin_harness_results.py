"""
Tests for write_admin_harness_results.py (standing QA/robustness review,
SANRAL pack rotation) - this source's own first test file. Nothing here
writes to Supabase or shells out to LibreOffice: build_rows() is called
directly with a no-op upload() callback, same discipline every sibling
engine test already uses for its own fetch/write functions.

Run: python3 engine/test_write_admin_harness_results.py   (exit 1 on any failure)
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import write_admin_harness_results as wahr  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def test_summary_for_a_corrupted_baseline_does_not_crash_the_whole_batch():
    # Real incident this guards against: admin_harness.py writes its own
    # baseline file with a direct json.dump(sig, open(path, "w")) - no
    # write-to-temp-then-rename - so a run killed mid-write (SIGKILL, OOM, a
    # cancelled CI job) leaves a truncated, invalid-JSON file on disk.
    # build_rows() used to call summary_for() with no guard at all: ONE
    # run's corrupted baseline raised JSONDecodeError straight out of
    # build_rows()'s own loop, losing every OTHER run's row too.
    store = tempfile.mkdtemp()
    with open(os.path.join(store, "company-a__tender-1.json"), "w") as f:
        f.write('{"counts": {"ok": 5}, "sig":')  # truncated mid-write

    with open(os.path.join(store, "company-b__tender-2.json"), "w") as f:
        json.dump({"counts": {"ok": 3}, "sig": "abc"}, f)

    result = {
        "clean": [("company-a__tender-1", "clean"), ("company-b__tender-2", "clean")],
        "flagged": [], "failed": [],
    }
    try:
        rows = wahr.build_rows(result, "forms", store, 0, lambda *a: None)
        check("build_rows() does not crash when one run's baseline is corrupted", True)
    except Exception as ex:
        check(f"build_rows() does not crash when one run's baseline is corrupted "
              f"(raised {type(ex).__name__}: {ex})", False)
        return

    check("both runs still produced a row - the corrupted one did not lose the good one too",
          len(rows) == 2, [r["test_company"] for r in rows])
    corrupted_row = next(r for r in rows if r["test_company"] == "company-a")
    good_row = next(r for r in rows if r["test_company"] == "company-b")
    check("the corrupted run's own summary degrades to {} (same as a missing baseline), not a crash",
          corrupted_row["summary"] == {}, corrupted_row["summary"])
    check("the corrupted run's own status/details are still written (independent of the baseline file)",
          corrupted_row["status"] == "ok", corrupted_row)
    check("the OTHER run's real summary is still read correctly, unaffected by its sibling's corruption",
          good_row["summary"] == {"counts": {"ok": 3}, "sig": "abc"}, good_row["summary"])


def test_summary_for_a_missing_baseline_still_returns_empty_dict():
    # Regression guard: the pre-existing "no baseline yet" behaviour (a
    # brand new test company/tender pair) must stay exactly as it was.
    store = tempfile.mkdtemp()
    check("a missing baseline file returns {} without touching the filesystem",
          wahr.summary_for("nonexistent__tender", store) == {})


def test_summary_for_a_real_baseline_still_reads_through_correctly():
    store = tempfile.mkdtemp()
    with open(os.path.join(store, "company-c__tender-3.json"), "w") as f:
        json.dump({"counts": {"ok": 7}, "sig": "xyz"}, f)
    check("a genuinely valid baseline file is read through unchanged",
          wahr.summary_for("company-c__tender-3", store) == {"counts": {"ok": 7}, "sig": "xyz"})


test_summary_for_a_corrupted_baseline_does_not_crash_the_whole_batch()
test_summary_for_a_missing_baseline_still_returns_empty_dict()
test_summary_for_a_real_baseline_still_reads_through_correctly()

if FAILS:
    print(f"\n{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("\nALL PASSED")
