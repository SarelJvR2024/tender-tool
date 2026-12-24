"""
check_template() (engine/pack/assemble_pack.py) had no dedicated test at all
before this pass - confirmed by a repo-wide search before writing this. It
is build_submission_pack()'s own STEP 1 - the real SANRAL pack build calls
it before anything else, for every company.

QA Finding, 2026-10-29: a corrupted/truncated fingerprint baseline file (a
bad merge, an interrupted regeneration - the exact kind of file PR #170's
own fingerprint regeneration writes) used to raise a raw JSONDecodeError
straight out of check_template(), instead of the clean ValueError every
OTHER refusal here already raises ("template family not fillable",
"fingerprint MISMATCH"). That distinction isn't cosmetic:
process_pack_jobs.py's own exception handler treats a ValueError as a
clean, actionable refusal ("warning" severity) but anything else as a
genuine worker crash ("error" severity) - so the raw exception didn't just
look worse in the log, it misclassified a known, recoverable condition as a
crash. Same bug class, and the same fix, as
engine/intake/classify_tender.py's check_fingerprint() (Finding 97) - a
separate, independent occurrence of it in the pack-assembly path.

Run: python3 engine/pack/test_assemble_pack.py
"""
import datetime as real_datetime
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(HERE, "..", "cv"))
import assemble_pack as ap  # noqa: E402

TECH_WORKBOOK = os.path.join(HERE, "..", "..", "templates", "samples", "R.334-030-2025.1F_ran.xlsm")

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def test_check_template_no_baseline_match_mismatch_and_corrupted_baseline():
    print("check_template(): no stored baseline yet, a real match, a real mismatch, "
          "and a corrupted baseline file on disk")
    store = tempfile.mkdtemp(prefix="assemble_fp_store_")
    try:
        real_fp = ap.fingerprint.build_fingerprint(TECH_WORKBOOK)
        family = real_fp["family"]
        baseline_path = os.path.join(store, family.replace(" ", "_") + ".json")

        fam, warnings = ap.check_template(TECH_WORKBOOK, store)
        check("no stored baseline at all is reported as a warning, not a guessed match",
              fam == family and any("No stored fingerprint baseline" in w for w in warnings), warnings)

        with open(baseline_path, "w") as f:
            json.dump(real_fp, f)
        fam, warnings = ap.check_template(TECH_WORKBOOK, store)
        check("the real workbook's own fingerprint matches its own freshly-written baseline, no warning",
              fam == family and warnings == [], warnings)

        tampered = dict(real_fp, sheet_names=list(real_fp["sheet_names"]) + ["A Brand New Sheet"])
        with open(baseline_path, "w") as f:
            json.dump(tampered, f)
        try:
            ap.check_template(TECH_WORKBOOK, store)
            check("a genuinely different stored baseline raises (blocks the pack build)", False)
        except ValueError as e:
            check("a genuinely different stored baseline raises a clean ValueError naming the mismatch",
                  "MISMATCH" in str(e), str(e))

        # The finding: a corrupted baseline file must raise the SAME clean
        # ValueError shape as the mismatch case above, not a raw JSONDecodeError.
        with open(baseline_path, "w") as f:
            f.write("{not valid json at all!!")
        try:
            ap.check_template(TECH_WORKBOOK, store)
            check("a corrupted baseline file raises (blocks the pack build, doesn't silently pass)", False)
        except Exception as e:
            # json.JSONDecodeError is itself a ValueError subclass, so an
            # isinstance(e, ValueError) check alone can't tell the fix from
            # the bug - the real signal is the message: the fix's own clean,
            # actionable wording (names the family, gives next steps) versus
            # the raw "Expecting property name..." internal parser detail
            # the unfixed code raised instead.
            check("a corrupted baseline file is reported with this function's own clean, actionable wording, "
                  "not the raw JSON parser detail", "Could not read the stored" in str(e), str(e))
            check("...and names the real family, not a generic message", family in str(e), str(e))
    finally:
        shutil.rmtree(store, ignore_errors=True)


def test_check_template_refuses_an_unfillable_family():
    print("check_template(): a template whose sheet set matches neither Conventional nor RRM is refused")
    # Any real workbook whose sheets don't match FILLERS's own family set -
    # the second of check_template()'s two ValueError-raising guards, kept
    # as a control alongside the corrupted-baseline case above (confirms
    # this guard's own message still names the real, offending family).
    real = ap.fingerprint.build_fingerprint(TECH_WORKBOOK)
    original_build = ap.fingerprint.build_fingerprint
    ap.fingerprint.build_fingerprint = lambda path: dict(real, family="Some Unknown Family")
    try:
        ap.check_template(TECH_WORKBOOK)
        check("an unfillable family raises (blocks the pack build)", False)
    except ValueError as e:
        check("an unfillable family raises a clean ValueError naming it", "Some Unknown Family" in str(e), str(e))
    finally:
        ap.fingerprint.build_fingerprint = original_build


def test_check_template_surfaces_fingerprint_warnings_not_just_discards_them():
    print("check_template(): fingerprint.diff()'s own non-blocking warnings (macro / file_sha256) now "
          "reach this function's own returned warnings, not silently discarded")
    # QA pass, 2026-11-03: `soft` (fingerprint.diff()'s second return value)
    # used to be computed here and never once added to this function's own
    # `warnings` list - so neither a macro-only nor a file_sha256-only
    # difference ever reached build_submission_pack()'s own warnings list
    # (what actually ends up in the real pack's manifest). Harmless for
    # macro (already proven benign), but defeats fingerprint.py's own
    # file_sha256 fix for this specific caller - the real SANRAL pack-build
    # path, not just classify_tender.py's intake-time check_fingerprint().
    store = tempfile.mkdtemp(prefix="assemble_fp_store_")
    try:
        real_fp = ap.fingerprint.build_fingerprint(TECH_WORKBOOK)
        family = real_fp["family"]
        baseline_path = os.path.join(store, family.replace(" ", "_") + ".json")

        file_sha_only = dict(real_fp, file_sha256="deliberately-different-hash")
        with open(baseline_path, "w") as f:
            json.dump(file_sha_only, f)
        fam, warnings = ap.check_template(TECH_WORKBOOK, store)
        check("a file_sha256-only difference does not block the pack build", fam == family, warnings)
        check("...but IS surfaced in this function's own returned warnings, with the real hashes named",
              any("file_sha256" in w and "deliberately-different-hash" in w for w in warnings), warnings)

        macro_only = dict(real_fp, macro={"present": True, "sha256": "deliberately-different-macro-hash"})
        with open(baseline_path, "w") as f:
            json.dump(macro_only, f)
        fam, warnings = ap.check_template(TECH_WORKBOOK, store)
        check("a macro-only difference does not block the pack build either", fam == family, warnings)
        check("...and is also surfaced, labelled as known-noisy/benign, not silently dropped",
              any("macro" in w and "benign" in w for w in warnings), warnings)
    finally:
        shutil.rmtree(store, ignore_errors=True)


class _FixedDateTime(real_datetime.datetime):
    """The system clock at UTC 2026-10-20 23:30 (= SAST 2026-10-21 01:30,
    inside the 00:00-01:59 SAST window where a naive datetime.date.today()
    reads one calendar day behind the real SAST date), same technique as
    engine/pack/test_pdf_merge.py's own FixedDateTime for the identical bug
    class in a sibling call site."""
    @classmethod
    def now(cls, tz=None):
        base = real_datetime.datetime(2026, 10, 20, 23, 30, tzinfo=real_datetime.timezone.utc)
        return base.astimezone(tz) if tz else base


def test_generated_heading_date_is_sast_anchored_not_naive_utc():
    print("_generated_heading_date(): SAST-anchored, not a naive UTC today()")
    # Standing review, 2026-11-06: build_submission_pack()'s own cover-page
    # heading built its "Generated <date>" line with a bare
    # datetime.date.today() - same bug class as Finding 37/38
    # (pdf_merge.py's expiry_warning(), company_documents.py's
    # authority_facts()) - printing yesterday's date on the real submission
    # pack cover page for the whole 00:00-01:59 SAST window every day.
    real_dt = ap.datetime.datetime
    ap.datetime.datetime = _FixedDateTime
    try:
        heading_date = ap._generated_heading_date()
    finally:
        ap.datetime.datetime = real_dt
    # Real UTC instant is still 2026-10-20 23:30; real SAST is already
    # 2026-10-21 01:30. The fix must read the SAST day (21st), not the UTC
    # day a naive today() would have read (20th).
    check("reads the real SAST calendar day (2026-10-21), not the UTC day behind it (2026-10-20)",
          heading_date == "2026-10-21", heading_date)


def test_envelope_covers_failure_does_not_lose_the_whole_pack():
    print("_make_envelope_covers_step(): a real make_envelope_covers.py failure (a disk-I/O error, a "
          "future python-docx structural error) degrades to a warning, not an exception that would "
          "lose the whole pack build")
    # Finding 635 (standing QA/robustness review, SANRAL pack rotation, 39th lap, 2026-12-24):
    # build_submission_pack()'s own "Envelope covers" step (make_envelope_covers.make_outer()/
    # make_inner(), x3) had no try/except at all - the exact gap Finding 125 (2026-11-04) already
    # named directly in its own writeup ("assemble_pack.py's own envelope-covers step has no
    # try/except around it, unlike the file's own financial/C2.4 print step just above it, which
    # already degrades gracefully on failure") but never actually closed: that pass, and the two
    # later ones after it (Findings 364/544), each only fixed the SPECIFIC text-sanitization root
    # cause of the day inside make_envelope_covers.py itself - never the structural gap. Live-
    # reproduced against the real pipeline (harness_pack.run_pack_one, complete_co,
    # R.334-030-2025.1F) with make_envelope_covers.make_outer monkeypatched to raise a plain
    # OSError (a disk-full write, not a text problem at all): the real OSError propagated straight
    # out of build_submission_pack(), discarding the already-built Technical workbook, Form B
    # reports, Financial workbook and A-Forms bundle for the sake of three cosmetic cover sheets.
    real_outer = ap.make_envelope_covers.make_outer
    real_inner = ap.make_envelope_covers.make_inner

    def boom_outer(*a, **kw):
        raise OSError("disk full while writing 00_Envelope_Cover_Outer.docx (simulated)")

    ap.make_envelope_covers.make_outer = boom_outer
    try:
        covers, reason = ap._make_envelope_covers_step(
            {"company": {"legal_name": "Acme"}}, None, "/tmp/forms_out", "R.334-030-2025/1F",
            "NRA 2026/0073", "Some description", "2026-10-22", "11:00", None)
        check("a real production failure is caught, not left to raise out of this function", True)
        check("no covers dict is returned on failure", covers is None, covers)
        check("a warning string is returned instead", isinstance(reason, str), reason)
        check("the warning names the real failure so a human can act on it",
              "OSError" in (reason or "") and "disk full" in (reason or ""), reason)
        check("the warning says the rest of the pack is unaffected", "rest of the pack is unaffected" in (reason or ""), reason)
    except Exception as e:
        check("a real production failure is caught, not left to raise out of this function", False, f"{type(e).__name__}: {e}")
    finally:
        ap.make_envelope_covers.make_outer = real_outer

    # A failure in either of the two make_inner() calls (envelope 1 or 2) must
    # be caught too, not just make_outer()'s own.
    def boom_inner(*a, **kw):
        raise RuntimeError("could not render envelope 1 cover (simulated)")

    ap.make_envelope_covers.make_inner = boom_inner
    try:
        covers, reason = ap._make_envelope_covers_step(
            {"company": {"legal_name": "Acme"}}, None, "/tmp/forms_out", "R.334-030-2025/1F",
            "NRA 2026/0073", "Some description", "2026-10-22", "11:00", None)
        check("a make_inner() failure is caught too, not left to raise", covers is None and isinstance(reason, str), reason)
    except Exception as e:
        check("a make_inner() failure is caught too, not left to raise", False, f"{type(e).__name__}: {e}")
    finally:
        ap.make_envelope_covers.make_inner = real_inner

    # Happy path: a genuinely successful build returns the real covers dict, no warning.
    calls = []

    def ok_outer(*a, **kw):
        calls.append(("outer", a, kw))
        return "/tmp/forms_out/00_Envelope_Cover_Outer.docx"

    def ok_inner(*a, **kw):
        calls.append(("inner", a, kw))
        return f"/tmp/forms_out/0{a[-2]}_Envelope_Cover.docx"

    ap.make_envelope_covers.make_outer = ok_outer
    ap.make_envelope_covers.make_inner = ok_inner
    try:
        covers, reason = ap._make_envelope_covers_step(
            {"company": {"legal_name": "Acme"}}, None, "/tmp/forms_out", "R.334-030-2025/1F",
            "NRA 2026/0073", "Some description", "2026-10-22", "11:00", ["20 Shoreward Drive"])
        check("a genuinely successful build returns no warning at all", reason is None, reason)
        check("...and the real covers dict, with all three keys", covers is not None
              and set(covers) == {"outer", "technical", "financial"}, covers)
        check("make_outer()/make_inner() were called with the real delivery address, unchanged",
              all(kw.get("delivery_address") == ["20 Shoreward Drive"] for _, _, kw in calls), calls)
    finally:
        ap.make_envelope_covers.make_outer = real_outer
        ap.make_envelope_covers.make_inner = real_inner


def main():
    test_check_template_no_baseline_match_mismatch_and_corrupted_baseline()
    test_check_template_refuses_an_unfillable_family()
    test_check_template_surfaces_fingerprint_warnings_not_just_discards_them()
    test_generated_heading_date_is_sast_anchored_not_naive_utc()
    test_envelope_covers_failure_does_not_lose_the_whole_pack()
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
