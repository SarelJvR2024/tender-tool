"""
Tests for admin_harness.py (Finding 557, standing QA/robustness review,
SANRAL pack rotation) - this source's own first test file. main()'s own
heavy machinery (run_one(), real forms-filling) is monkeypatched so this
never shells out to LibreOffice or touches a real document - same
discipline every sibling engine test already uses for its own fetch/fill
function.

Run: python3 engine/test_admin_harness.py   (exit 1 on any failure)
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import admin_harness as ah  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def test_compare_to_baseline_a_corrupted_baseline_does_not_crash_the_whole_pack_check_loop():
    # Real incident this guards against: this baseline file is written with
    # a direct json.dump(sig, open(path, "w")) - no write-to-temp-then-
    # rename - so a run killed mid-write (SIGKILL, OOM, a cancelled CI job)
    # leaves a truncated, invalid-JSON file on disk. run_pack_checks()'s
    # own try/except only wraps harness_pack.run_pack_one(), not this call,
    # so a corrupted baseline used to raise JSONDecodeError straight out of
    # compare_to_baseline() with no guard at all - losing every OTHER test
    # company/tender's own clean pack result in the same pass too.
    store = tempfile.mkdtemp()
    with open(os.path.join(store, "company-a__tender-1.json"), "w") as f:
        f.write('{"sig": {"confirmed": [')  # truncated mid-write

    try:
        status, msg = ah.compare_to_baseline(
            store, "company-a__tender-1", {"confirmed": ["x"], "assumed_default": [], "missing": []})
        check("compare_to_baseline() does not crash on a corrupted baseline file", True)
    except Exception as ex:
        check(f"compare_to_baseline() does not crash on a corrupted baseline file "
              f"(raised {type(ex).__name__}: {ex})", False)
        return
    check("a corrupted baseline degrades to 'clean' (treated as a fresh first run), not a crash",
          status == "clean", (status, msg))
    check("the message says the baseline was corrupted, not silently indistinguishable from a real first run",
          "corrupted" in msg, msg)
    with open(os.path.join(store, "company-a__tender-1.json")) as f:
        restored = json.load(f)
    check("a fresh, valid baseline was re-stored over the corrupted one",
          restored == {"confirmed": ["x"], "assumed_default": [], "missing": []}, restored)


def test_compare_to_baseline_a_missing_baseline_still_behaves_as_before():
    store = tempfile.mkdtemp()
    status, msg = ah.compare_to_baseline(store, "company-b__tender-2", {"confirmed": ["y"]})
    check("a missing baseline still reports 'first run, baseline stored'",
          (status, msg) == ("clean", "first run, baseline stored"), (status, msg))


def test_compare_to_baseline_a_real_baseline_still_matches_and_flags_correctly():
    store = tempfile.mkdtemp()
    sig = {"confirmed": ["a"], "assumed_default": [], "missing": []}
    with open(os.path.join(store, "company-c__tender-3.json"), "w") as f:
        json.dump(sig, f)
    status, msg = ah.compare_to_baseline(store, "company-c__tender-3", sig)
    check("an unchanged sig still matches its real baseline", (status, msg) == ("clean", "matches baseline"), (status, msg))
    status2, msg2 = ah.compare_to_baseline(store, "company-c__tender-3", {"confirmed": ["a", "b"], "assumed_default": [], "missing": []})
    check("a genuinely changed sig is still flagged, not silently accepted", status2 == "flagged", (status2, msg2))


def test_main_a_corrupted_baseline_does_not_crash_the_whole_forms_check_pass():
    # Same Finding 557 guard, for main()'s own inline duplicate of this
    # exact first-seen/match/flag logic (used for the forms check, as
    # opposed to compare_to_baseline() above, used for --pack). Monkeypatch
    # TEST_COMPANY_DIR/TEMPLATES_DIR/run_one() so this never touches a real
    # document or shells out to LibreOffice - two test companies, one
    # tender; company-a's own stored baseline is corrupted, company-b's is
    # a genuine match.
    company_dir = tempfile.mkdtemp()
    templates_root = tempfile.mkdtemp()
    tender_dir = os.path.join(templates_root, "tender-1")
    os.makedirs(tender_dir)
    open(os.path.join(tender_dir, "A_Forms.docx"), "w").close()
    for name in ("company-a", "company-b"):
        open(os.path.join(company_dir, f"{name}.json"), "w").write("{}")

    store = tempfile.mkdtemp()
    entries = [{"field_key": "k1", "status": "confirmed"}]
    with open(os.path.join(store, "company-a__tender-1.json"), "w") as f:
        f.write('{"counts": {"confirmed": 1}, "sig":')  # truncated mid-write
    counts, sig = ah.summarize(entries)
    with open(os.path.join(store, "company-b__tender-1.json"), "w") as f:
        json.dump({"counts": counts, "sig": sig}, f)

    real_test_dir, real_templates_dir, real_run_one = ah.TEST_COMPANY_DIR, ah.TEMPLATES_DIR, ah.run_one
    ah.TEST_COMPANY_DIR, ah.TEMPLATES_DIR, ah.run_one = company_dir, templates_root, lambda *a, **kw: entries
    try:
        result = ah.main(store_dir=store)
    except Exception as ex:
        check(f"main() does not crash when one company's own baseline is corrupted "
              f"(raised {type(ex).__name__}: {ex})", False)
        return
    finally:
        ah.TEST_COMPANY_DIR, ah.TEMPLATES_DIR, ah.run_one = real_test_dir, real_templates_dir, real_run_one

    check("main() does not crash when one company's own baseline is corrupted", True)
    run_keys = [k for k, _ in result["clean"]] + [k for k, _ in result["flagged"]]
    check("BOTH companies still produced a result - the corrupted one did not lose the other",
          sorted(run_keys) == ["company-a__tender-1", "company-b__tender-1"], run_keys)
    check("company-b's own genuine match is still reported clean, unaffected by company-a's corruption",
          ("company-b__tender-1", "matches baseline - {'confirmed': 1}") in result["clean"], result["clean"])


test_compare_to_baseline_a_corrupted_baseline_does_not_crash_the_whole_pack_check_loop()
test_compare_to_baseline_a_missing_baseline_still_behaves_as_before()
test_compare_to_baseline_a_real_baseline_still_matches_and_flags_correctly()
test_main_a_corrupted_baseline_does_not_crash_the_whole_forms_check_pass()

if FAILS:
    print(f"\n{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("\nALL PASSED")
