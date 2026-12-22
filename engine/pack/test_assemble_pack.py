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
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(HERE, "..", "cv"))
sys.path.insert(0, os.path.join(HERE, "..", "pack_generator"))
import assemble_pack as ap  # noqa: E402
import harness_pack as hp  # noqa: E402

TECH_WORKBOOK = os.path.join(HERE, "..", "..", "templates", "samples", "R.334-030-2025.1F_ran.xlsm")
ROOT = os.path.join(HERE, "..", "..")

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


def test_build_submission_pack_survives_a_corrupted_financial_template():
    print("build_submission_pack(): a corrupted/unreadable financial_tpl (a truncated upload, a wrong "
          "file saved with a .xlsm extension) degrades the Financial section with a clear reason - it "
          "does not lose the whole SANRAL pack")
    # Finding 621 (standing QA/robustness review, SANRAL pack rotation, 37th
    # lap): fill_financial.main()'s own `Workbook(tpl)` call
    # (engine/sanral_fill.py: `zipfile.ZipFile(path)`) raises a raw
    # zipfile.BadZipFile on a corrupted/truncated/non-zip financial_tpl - not
    # a ValueError. build_submission_pack()'s own try/except around that
    # call caught only ValueError, so this exception propagated straight out
    # of build_submission_pack() uncaught, losing the ENTIRE pack build (the
    # already-filled Technical workbook, Form B reports, A-Forms, authority
    # letter, vault docs, CVs - everything) over a problem confined to one
    # independently-degradable section, exactly the "no blank Financial
    # workbook on file" case already degrades gracefully two lines above it.
    # Full real pipeline (suggest_pack -> confirm_pack -> fill_conventional ->
    # print_reports -> [fill_financial, the step under test] -> ... ->
    # pdf_merge), same real templates/test-company fixtures harness_pack.py
    # itself uses for engine/admin_harness.py --pack - confirms the real
    # Workbook() class's real exception type, not a simulated one.
    slug = "R.334-030-2025.1F"
    out_dir = tempfile.mkdtemp(prefix="assemble_pack_corrupt_financial_")
    try:
        profile_path = os.path.join(ROOT, "config", "test_companies", "complete_co.json")
        template = os.path.join(ROOT, "templates", "samples", f"{slug}_ran.xlsm")
        profile = json.load(open(profile_path))

        corrupt_financial = os.path.join(out_dir, f"{slug}_Financial_Submission_ran.xlsm")
        with open(corrupt_financial, "wb") as f:
            f.write(b"not a real zip/xlsm file - simulates a truncated or wrong upload")
        try:
            zipfile.ZipFile(corrupt_financial)
            check("the corrupted fixture is a genuine bad zip (sanity check on the test fixture itself)", False)
        except zipfile.BadZipFile:
            pass  # confirmed: this is the same failure a real Workbook(tpl) call hits

        pack_path, _ = hp.auto_confirm(template, profile_path, os.path.join(out_dir, "data_pack"))
        vault_dir = os.path.join(out_dir, "vault")
        os.makedirs(vault_dir)
        vault = {}
        for i, (key, expiry) in enumerate(sorted(hp.SYNTHETIC_VAULT["complete_co"].items())):
            ext = ".png" if i == 0 else ".pdf"
            vault[key] = {"path": hp._synthetic_doc(os.path.join(vault_dir, key + ext), f"complete_co: {key}"),
                          "expiry": expiry}
        pack = json.load(open(os.path.join(out_dir, "data_pack", "pack_suggestions.json")))
        import yaml
        pack_full = yaml.safe_load(open(pack_path))
        cvs = {}
        for kp in pack_full["key_persons"]:
            idx = int(kp["person"].split("_")[1])
            _, pdf, _ = hp.generate_cv.generate(profile_path, idx, os.path.join(out_dir, "cvs", kp["position"]),
                                                "sanral_keyperson", "summary",
                                                os.path.join(out_dir, "data_pack", "pack_suggestions.json"),
                                                kp["position"])
            cvs[kp["position"]] = {"path": pdf, "person": pack_full["people"][kp["person"]]["name"],
                                   "source": "generated, tender-specific"}

        try:
            pdf, manifest = ap.build_submission_pack(
                profile=profile, pack_yaml=pack_path, technical_tpl=template,
                forms_dir=os.path.join(ROOT, "templates", "forms", slug), tender=hp.tender_facts(slug),
                work_dir=os.path.join(out_dir, "pack"), financial_tpl=corrupt_financial,
                vault_docs=vault, cv_docs=cvs, subcontracting_plan=hp.TENDER_B7.get(slug))
        except Exception as e:
            check(f"build_submission_pack() does not crash on a corrupted financial_tpl "
                  f"(raised {type(e).__name__} instead - the whole pack would be lost)", False, str(e))
            return

        check("the technical pack PDF was still produced despite the corrupted Financial workbook",
              os.path.exists(pdf))
        check("manifest['outputs']['financial_xlsm'] is None - the corrupted workbook was not silently used",
              manifest["outputs"]["financial_xlsm"] is None)
        fin_omitted = {o["title"]: o["reason"] for o in manifest["financial"]["omitted"]}
        fin_reason = next((r for t, r in fin_omitted.items() if "Financial Submission workbook" in t), None)
        check("Envelope 2's own manifest lists the Financial workbook as omitted, with a real, specific reason "
              "(not silently dropped, not a generic worker-crash message)",
              fin_reason is not None and "BadZipFile" in fin_reason, fin_reason)
        tech_omitted = {o["title"]: o["reason"] for o in manifest["omitted"]}
        c24_reason = next((r for t, r in tech_omitted.items() if "Form C2.4 FIN" in t), None)
        check("the Technical envelope's own Form C2.4 FIN copy is also cleanly omitted with the same real reason",
              c24_reason is not None and "BadZipFile" in c24_reason, c24_reason)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def main():
    test_check_template_no_baseline_match_mismatch_and_corrupted_baseline()
    test_check_template_refuses_an_unfillable_family()
    test_check_template_surfaces_fingerprint_warnings_not_just_discards_them()
    test_generated_heading_date_is_sast_anchored_not_naive_utc()
    test_build_submission_pack_survives_a_corrupted_financial_template()
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
