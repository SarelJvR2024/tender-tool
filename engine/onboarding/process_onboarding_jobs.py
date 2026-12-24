"""
Queue runner for the bulk onboarding document scan (migration 0063). Same
claim/process/store shape as engine/cv/extract_cv_fields.py's own queue
plumbing - the Supabase REST helper (`supabase_request`) is the identical
function imported from engine/cv/process_cv_jobs.py, not re-written.

Pipeline per claimed row (onboarding_uploads.status
'classification_requested' -> 'classifying' -> 'classified'/
'classification_failed'):
  1. claim the row (atomic conditional update, same pattern as cv_uploads).
  2. download the file from the private 'onboarding-documents' bucket.
  3. classify_documents.extract_from_file() - OCR fallback, one LLM call,
     quote-verification (see that module's own docstring for the detail).
  4. store the result as an onboarding_document_results row,
     review_status 'pending_review'.
A missing/invalid API key puts the row back in the queue (SetupError) rather
than failing it, exactly like extract_cv_fields.py - nobody has to re-upload
once a key is set.

Usage:
    python3 process_onboarding_jobs.py [--once]
    python3 process_onboarding_jobs.py --loop [--interval 30]
"""
import argparse
import datetime
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ENGINE, "worker"))
sys.path.insert(0, os.path.join(ENGINE, "cv"))

from poll_loop import poll_forever, DEFAULT_INTERVAL_SECONDS, system_alerts  # noqa: E402
from process_cv_jobs import supabase_request  # noqa: E402  (same REST helper, same env vars)
from extract_cv_fields import storage_download as _storage_download  # noqa: E402  (same Storage download helper)
import classify_documents as cd  # noqa: E402
# classify_documents.py's own SetupError/TransientError are subclasses of
# these (`class SetupError(cvx.SetupError): pass` etc.) so that its own
# call_llm() raises the cd.* name - but storage_download() above is
# extract_cv_fields.py's OWN function, imported directly, not wrapped by
# classify_documents.py at all: its missing-key path (cd.default_llm_client()
# is a bare `return cvx.default_llm_client()` passthrough, never translating
# the exception) and its network-failure path (see that function's own fix,
# same QA pass) both raise the cvx.* BASE class, never the cd.* subclass.
# `except (cd.SetupError, cd.TransientError)` below used to only match the
# narrower subclass, which a cvx.* base-class instance never satisfies
# (isinstance only works superclass<-subclass, not the other way): a missing
# ANTHROPIC_API_KEY, or a storage timeout/connection failure, fell through
# every specific except clause in process_upload() below into the generic
# `except Exception` instead, permanently marking EVERY queued upload
# 'classification_failed' ("upload this file again or file it manually")
# rather than leaving them queued/retried - exactly the resurrection-proof,
# re-queue-on-setup-problem behaviour this module's own docstring promises
# ("nobody has to re-upload once a key is set"). It also meant poll_once()'s
# own `except cd.SetupError: raise` (and run()'s matching handler) never
# fired either, so a missing key silently exited 0, not 1. Confirmed real by
# reproducing it directly: with no ANTHROPIC_API_KEY set, every pending
# onboarding_upload in a 1-row queue was marked classification_failed instead
# of staying classification_requested, and poll_once() returned normally
# instead of raising. Fixed by matching on the cvx.* base classes throughout
# this file - a strict superset of the cd.* subclasses, so nothing already
# correctly caught changes.
import extract_cv_fields as cvx  # noqa: E402

PAGE = 1000  # PostgREST's own db-max-rows cap on a response with no explicit
             # limit/offset (same cap Finding 252 fixed in process_general_jobs.py's
             # Supabase.select()/process_pack_jobs.py's SupabaseRest.select(), and
             # Finding 253 fixed in process_narrative_jobs.py's/process_cv_jobs.py's
             # own supabase_request() helper). Finding 252's own write-up had already
             # named fail_stale_uploads()'s stuck-row read and poll_once()'s own
             # job-queue read below as the identical bounded-queue shape through
             # this file's imported supabase_request() and deliberately left them
             # for Sarel's own future-scale judgment call - resolved here, same fix,
             # for consistency with every other instance of this bug class already
             # closed unconditionally. Defined locally (not imported from
             # process_cv_jobs) so this file's own test suite's existing
             # `poj.supabase_request = stub` convention still reaches every call this
             # makes - the name resolved at call time is this module's own global.


def supabase_request_all(url, service_key, path):
    """GET every page of `path` past PostgREST's own db-max-rows cap - same
    limit=&offset= loop as company_profiles.RestClient.select() / the sibling
    bridges' Supabase.select()/SupabaseRest.select()/supabase_request_all()
    (Findings 252/253)."""
    sep = "&" if "?" in path else "?"
    out, offset = [], 0
    while True:
        page = supabase_request(url, service_key, "GET", f"{path}{sep}limit={PAGE}&offset={offset}")
        out += page
        if len(page) < PAGE:
            return out
        offset += PAGE

# Lowered from 30 (UX audit, 2026-10-23, same root cause as
# extract_cv_fields.py's own STALE_AFTER_MINUTES: 30 minutes was itself the
# problem, not just the worst case). Generous above the LLM call's own
# explicit timeout (classify_documents.cd.default_llm_client ->
# extract_cv_fields.default_llm_client, LLM_TIMEOUT_SECONDS=180) and the
# Supabase REST calls' own 30s timeouts.
STALE_AFTER_MINUTES = 10  # one API call + a text pull; this long means the worker died
BUCKET = "onboarding-documents"


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def storage_download(url, key, object_path, dest):
    _storage_download(url, key, BUCKET, object_path, dest)


def claim_upload(url, key, upload):
    claimed = supabase_request(
        url, key, "PATCH", f"onboarding_uploads?id=eq.{upload['id']}&status=eq.classification_requested",
        {"status": "classifying", "classification_claimed_at": _now_iso(), "classification_error": None})
    return bool(claimed)


def release_upload(url, key, upload):
    supabase_request(url, key, "PATCH", f"onboarding_uploads?id=eq.{upload['id']}&status=eq.classifying",
                     {"status": "classification_requested", "classification_claimed_at": None})


def fail_upload(url, key, upload, reason):
    supabase_request(url, key, "PATCH", f"onboarding_uploads?id=eq.{upload['id']}", {
        "status": "classification_failed", "classification_error": reason, "classification_completed_at": _now_iso()})


def fail_stale_uploads(url, key, now=None):
    """QA pass, 2026-10-29: a malformed classification_claimed_at on ANY one
    stuck row used to raise straight out of this loop, with no per-row
    try/except - aborting the stale-reclaim sweep for every OTHER genuinely
    stuck upload too (same bug class as watch_deadlines.days_until()'s own
    malformed-date guard). Skip and alert on just the one row, never the
    whole sweep.

    Standing review, 2026-11-07 (engine/onboarding/ sibling-comparison pass):
    this function's own GET used to select "id,classification_claimed_at"
    only, so none of its 3 alerts below could carry company_id even in
    principle - unlike every other onboarding_scan alert in this file
    (process_upload()'s own 3), which all do. Same bug class, same fix, as
    Finding 186 (engine/cv/extract_cv_fields.py's own fail_stale_uploads(),
    an independent instance of the identical gap in a true sibling file).
    app/app/admin/page.tsx resolves context.company_id into the System
    Alerts page's own "tenant: <company>" badge - with no company_id in
    context, that badge silently never appeared for a stuck/malformed/
    self-healed onboarding classification alert."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(minutes=STALE_AFTER_MINUTES)
    for up in supabase_request_all(url, key, "onboarding_uploads?status=eq.classifying&select=id,company_id,classification_claimed_at"):
        claimed = up.get("classification_claimed_at")
        if not claimed:
            continue
        try:
            claimed_dt = datetime.datetime.fromisoformat(claimed.replace("Z", "+00:00"))
        except ValueError:
            system_alerts.record("onboarding_scan", f"An onboarding classification's classification_claimed_at "
                                 f"({claimed!r}) is not a valid timestamp - its stale-reclaim check was "
                                 "skipped, not treated as stale.", "warning",
                                 context={"onboarding_upload_id": up["id"], "company_id": up.get("company_id"),
                                          "claimed_at": claimed})
            continue
        if claimed_dt < cutoff:
            # process_upload() does the real work in two separate REST calls
            # with no shared transaction - POST the onboarding_document_results
            # row, THEN PATCH this upload to 'classified'. A worker killed in
            # the gap between those two calls (a crash, an OOM kill, a
            # redeploy that doesn't wait - exactly what this stale-reclaim
            # sweep exists to catch) leaves a row stuck 'classifying' with its
            # result ALREADY written and fully reviewable. Marking it
            # "classification_failed" here, as every other stale row
            # correctly is, would be actively wrong for this one: the
            # document-scan page would show the SAME document as both "to
            # review" (the real, already-produced result) and "couldn't be
            # read - upload again" (this row) at once, permanently, since
            # reviewing a result never touches the upload row's own status.
            # Found 2026-11-01 (worker/job-queue rotation). Self-heal instead:
            # a result already exists means the work actually finished.
            # Standing review, 2026-11-12 (Finding 454's own write-side sibling
            # lead): all three calls below (this self-heal check's own GET,
            # the self-heal PATCH, and the mark-failed PATCH) used to sit
            # outside any try/except - a transient Supabase failure (a
            # network blip, a 500) hitting ANY one of them for one stuck row
            # raised straight out of this loop, aborting the stale-reclaim
            # sweep for every OTHER genuinely stuck upload queued after it.
            # The read-side guard above (the malformed claimed_at ValueError)
            # already protects the PARSE; this protects all three WRITES
            # (the GET included - it round-trips through the same REST layer
            # and can fail the identical way) the same way.
            try:
                existing = supabase_request(url, key, "GET",
                                            f"onboarding_document_results?onboarding_upload_id=eq.{up['id']}&select=id")
            except Exception as e:
                system_alerts.record("onboarding_scan", f"Could not check whether a stuck onboarding "
                                                         f"classification already had a result written "
                                                         f"({type(e).__name__}: {e}) - it is still stuck "
                                                         "'classifying' and will be retried on the next "
                                                         "stale-reclaim sweep.", "error", exc=e,
                                     context={"onboarding_upload_id": up["id"], "company_id": up.get("company_id")})
                print(f"[skipped] onboarding_upload {up['id']}: could not check for an existing result "
                      f"({type(e).__name__}: {e}) - the rest of this sweep continues")
                continue
            if existing:
                try:
                    supabase_request(url, key, "PATCH", f"onboarding_uploads?id=eq.{up['id']}&status=eq.classifying", {
                        "status": "classified", "classification_completed_at": _now_iso(), "classification_error": None})
                except Exception as e:
                    system_alerts.record("onboarding_scan", f"Could not self-heal a stuck onboarding "
                                                             f"classification to 'classified' ({type(e).__name__}: "
                                                             f"{e}) even though its result was already written - "
                                                             "it is still stuck 'classifying' and will be retried "
                                                             "on the next stale-reclaim sweep.", "error", exc=e,
                                         context={"onboarding_upload_id": up["id"], "company_id": up.get("company_id")})
                    print(f"[skipped] onboarding_upload {up['id']}: could not self-heal to classified "
                          f"({type(e).__name__}: {e}) - the rest of this sweep continues")
                    continue
                print(f"[recovered] onboarding_upload {up['id']}: stale 'classifying' since {claimed}, but its "
                      "result was already written - marked classified, not failed")
                system_alerts.record("onboarding_scan", f"An onboarding document classification was stuck "
                                                         f"'classifying' for over {STALE_AFTER_MINUTES} minutes "
                                                         "after the worker died, but its result had already been "
                                                         "written - self-healed to classified rather than wrongly "
                                                         "failed", "warning",
                                     context={"onboarding_upload_id": up["id"], "company_id": up.get("company_id")})
                continue
            try:
                supabase_request(url, key, "PATCH", f"onboarding_uploads?id=eq.{up['id']}&status=eq.classifying", {
                    "status": "classification_failed", "classification_completed_at": _now_iso(),
                    "classification_error": f"The classification worker stopped mid-job (no result after "
                                            f"{STALE_AFTER_MINUTES} minutes). Upload this file again."})
            except Exception as e:
                system_alerts.record("onboarding_scan", f"Could not mark a stuck onboarding classification as "
                                                         f"failed ({type(e).__name__}: {e}) - it is still stuck "
                                                         "'classifying' and will be retried on the next "
                                                         "stale-reclaim sweep.", "error", exc=e,
                                     context={"onboarding_upload_id": up["id"], "company_id": up.get("company_id")})
                print(f"[skipped] onboarding_upload {up['id']}: could not mark stale upload failed "
                      f"({type(e).__name__}: {e}) - the rest of this sweep continues")
                continue
            print(f"[failed] onboarding_upload {up['id']}: stale 'classifying' since {claimed}")
            system_alerts.record("onboarding_scan", f"An onboarding document classification was stuck for over "
                                                     f"{STALE_AFTER_MINUTES} minutes (the worker died mid-job) and "
                                                     "was marked failed", "error",
                                 context={"onboarding_upload_id": up["id"], "company_id": up.get("company_id")})


def process_upload(url, key, upload, client_factory=cd.default_llm_client):
    if not claim_upload(url, key, upload):
        print(f"[skipped] onboarding_upload {upload['id']}: already claimed by another worker")
        return False
    work_dir = tempfile.mkdtemp(prefix="onboarding_classify_")
    try:
        sp = upload.get("storage_path") or ""
        # ".." as a whole path SEGMENT (real traversal, e.g. "co1/../co2/x.pdf")
        # rather than ".." as a bare substring: the upload form's own
        # safeFileName() (app/lib/onboardingScan.ts) keeps dots in a filename
        # unchanged, so a perfectly legitimate file like "Report..final.pdf"
        # (a double dot before the extension - a common, harmless filename
        # shape) used to trip this check and get rejected with this exact
        # "isn't in your company's own storage folder" message, even though
        # it WAS uploaded to the right company's folder. Confirmed live
        # 2026-10-20.
        if not sp.startswith(f"{upload['company_id']}/") or ".." in sp.split("/") or "//" in sp:
            raise cd.ClassificationFailed("This upload's file isn't in your company's own storage folder, so it "
                                          "wasn't read. Upload it again.")
        client = client_factory()  # SetupError here leaves the job queued
        local = os.path.join(work_dir, os.path.basename(upload["storage_path"]))
        storage_download(url, key, upload["storage_path"], local)
        proposal, warnings, info = cd.extract_from_file(local, upload["original_filename"], work_dir, client=client)
        supabase_request(url, key, "POST", "onboarding_document_results?on_conflict=onboarding_upload_id", {
            "company_id": upload["company_id"], "onboarding_upload_id": upload["id"],
            "document_kind": proposal["document_kind"], "document_kind_reason": proposal.get("document_kind_reason"),
            "fields": proposal["fields"], "warnings": warnings, "review_status": "pending_review",
            "text_method": info["text_method"], "source_pages": info["source_pages"],
            "source_text_chars": info["source_text_chars"], "model": info.get("model"), "usage": info.get("usage"),
        })
        supabase_request(url, key, "PATCH", f"onboarding_uploads?id=eq.{upload['id']}", {
            "status": "classified", "classification_completed_at": _now_iso(), "classification_error": None})
        print(f"[classified] onboarding_upload {upload['id']}: {proposal['document_kind']} "
              f"({len(proposal['fields'])} field(s), {len(warnings)} warning(s))")
        return True
    except (cvx.SetupError, cvx.TransientError) as e:
        # Catches cvx.* directly (not just cd.SetupError/cd.TransientError,
        # which are narrower subclasses) - see the import-time comment above
        # for why: storage_download() and cd.default_llm_client()'s own
        # passthrough both raise the cvx.* base class, never caught by the
        # subclass alone.
        _safe_update(lambda: release_upload(url, key, upload), upload, "release back to the queue")
        if isinstance(e, cvx.SetupError):
            raise
        system_alerts.record("onboarding_scan", f"Onboarding document classification hit a temporary problem and "
                                                 f"will retry: {e}", "warning",
                             context={"onboarding_upload_id": upload["id"], "company_id": upload.get("company_id")})
        print(f"[retry] onboarding_upload {upload['id']}: {e}")
        return False
    except (cd.ClassificationFailed, cvx.ExtractionFailed) as e:
        # cvx.ExtractionFailed: storage_download()'s own HTTPError path
        # (extract_cv_fields.py) is an independent class from this module's
        # own cd.ClassificationFailed - same shape as the cvx.SetupError/
        # TransientError gap above, caught here too so a genuinely expected,
        # plain-words reason (e.g. "couldn't be fetched from storage (404)")
        # reaches the customer instead of the generic "unexpected error"
        # fallback below.
        _safe_update(lambda: fail_upload(url, key, upload, str(e)), upload, "mark as failed")
        alert_detail = f" ({e.detail})" if getattr(e, "detail", None) else ""
        system_alerts.record("onboarding_scan", f"Onboarding document classification refused an upload: {e}{alert_detail}", "warning",
                             context={"onboarding_upload_id": upload["id"], "company_id": upload.get("company_id")})
        print(f"[failed] onboarding_upload {upload['id']}: {e}{alert_detail}")
        return True
    except Exception as e:
        system_alerts.record("onboarding_scan", f"Onboarding document classification crashed: {type(e).__name__}: {e}",
                             "error", exc=e, context={"onboarding_upload_id": upload["id"], "company_id": upload.get("company_id")})
        _safe_update(lambda: fail_upload(url, key, upload, f"Classification hit an unexpected error ({type(e).__name__}). "
                                         "Upload this file again or file it manually."), upload, "mark as failed")
        print(f"[failed] onboarding_upload {upload['id']}: unexpected {type(e).__name__}: {e}")
        return True
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _safe_update(write, upload, what):
    """A write that reports an outcome must never itself leave the row stuck
    'classifying' if IT fails (a transient Supabase blip right as we're
    reporting a different error) - same fix as extract_cv_fields.py's own
    _safe_update, found missing here too, UX audit 2026-10-23."""
    try:
        write()
    except Exception as e2:
        system_alerts.record("onboarding_scan", f"Could not {what} for onboarding_upload {upload['id']}: "
                             f"{type(e2).__name__}: {e2}", "error", exc=e2,
                             context={"onboarding_upload_id": upload["id"], "company_id": upload.get("company_id")})


def poll_once(url, key, quiet_when_empty=False, client_factory=cd.default_llm_client):
    fail_stale_uploads(url, key)
    uploads = supabase_request_all(
        url, key, "onboarding_uploads?status=eq.classification_requested&select=*&order=created_at.asc")
    if not uploads:
        if not quiet_when_empty:
            print("No pending onboarding document classification requests.")
        return 0
    handled = 0
    for up in uploads:
        # process_upload()'s own claim_upload() sits BEFORE its try block,
        # and every exception process_upload() itself handles (TransientError/
        # ExtractionFailed/generic Exception) is already caught inside -
        # except cd.SetupError, which it deliberately re-raises (the whole
        # bridge is broken, not one bad upload). Before this fix, a
        # transient claim failure (a network blip, a 500) propagated
        # straight out of this loop, aborting the whole pass: every OTHER
        # pending onboarding upload was skipped that cycle too, not just
        # the one whose claim failed - same bug class as Finding 123
        # (run_bridges.py) and Finding 126 (extract_cv_fields.py), now
        # swept across every remaining bridge. QA pass, 2026-11-04.
        try:
            if process_upload(url, key, up, client_factory=client_factory):
                handled += 1
        except cvx.SetupError:
            # cvx.SetupError, not cd.SetupError - process_upload() re-raises
            # the exact exception client_factory() raised, which for the
            # real default (cd.default_llm_client() -> a bare
            # cvx.default_llm_client() passthrough) is the cvx.* base class,
            # not the cd.* subclass. See the import-time comment above.
            raise  # the whole bridge is broken (bad key, missing package) - not one bad item; let it propagate
        except Exception as e:
            system_alerts.record("onboarding_scan", f"Could not even attempt onboarding_upload {up['id']}: "
                                 f"{type(e).__name__}: {e}", "error", exc=e,
                                 context={"onboarding_upload_id": up.get("id"), "company_id": up.get("company_id")})
            print(f"[skipped] onboarding_upload {up['id']}: {type(e).__name__}: {e} - the rest of this pass continues")
    return handled


def run(loop=False, interval=DEFAULT_INTERVAL_SECONDS, max_cycles=None):
    url = os.environ.get("NEXT_PUBLIC_SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        print("ERROR: set NEXT_PUBLIC_SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (see app/.env.local.example) before running this.")
        return 1
    if not loop:
        try:
            poll_once(url, key)
        except cvx.SetupError as e:  # the cvx.* base class - see import-time comment above
            print(f"ERROR: {e}")
            return 1
        return 0
    poll_forever(lambda: poll_once(url, key, quiet_when_empty=True), interval=interval,
                 max_cycles=max_cycles, name="process_onboarding_jobs", alert_source="onboarding_scan")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="process queued uploads once and exit (the default)")
    mode.add_argument("--loop", "--daemon", dest="loop", action="store_true", help="keep polling until stopped")
    ap.add_argument("--interval", type=int, default=DEFAULT_INTERVAL_SECONDS)
    ap.add_argument("--max-cycles", type=int, default=None)
    args = ap.parse_args(argv)
    if args.interval <= 0:
        ap.error("--interval must be a positive number of seconds")
    return run(loop=args.loop, interval=args.interval, max_cycles=args.max_cycles)


if __name__ == "__main__":
    sys.exit(main())
