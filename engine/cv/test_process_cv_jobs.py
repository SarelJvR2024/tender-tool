"""
engine/cv/process_cv_jobs.py had no test file at all before this pass.

Covers one real bug found by the standing solution-architect review
(2026-10-28): process_job()'s own main exception handler marked a crashed
CV job 'failed' without ever setting completed_at - unlike every other
failure path in this file (fail_stale_jobs()) and every sibling
process_*_jobs.py bridge (pack/general/narrative/onboarding), which all set
their own completion timestamp on failure too. Two real, reachable
consequences this left behind: (1) app/supabase/migrations/0101's
platform_admin_engine_telemetry() RPC counts a CV as "failed in the last
24h" only when completed_at >= now() - 24h - a null completed_at never
matches, so a real crash (the common failure path) never appeared on the
admin Telemetry page, only the rare worker-died-mid-job stale-timeout case
did; (2) app/lib/tenderActivity.ts's own tender activity feed only shows a
CV ready/failed event when `cv.completed_at` is set - so a genuinely failed
CV request silently never appeared in the tender's own activity feed either.

Run: python3 engine/cv/test_process_cv_jobs.py
"""
import datetime
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import process_cv_jobs as pcj  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


class StubSupabase:
    """Captures every call; GET for the claim-check returns a truthy row so
    claim_job() succeeds, letting process_job() reach its own try block."""
    def __init__(self):
        self.calls = []

    def __call__(self, url, key, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "PATCH" and path.startswith("generated_cvs") and "status=eq.requested" in path:
            return [{"id": "job-1"}]  # claim succeeds
        return []


def test_crash_sets_completed_at():
    stub = StubSupabase()
    original_request = pcj.supabase_request
    original_fetch = pcj.fetch_job_context
    pcj.supabase_request = stub
    # Force the real failure path: any exception inside process_job()'s own
    # try block, same as a bad profile field or a LibreOffice crash would.
    pcj.fetch_job_context = lambda url, key, job: (_ for _ in ()).throw(RuntimeError("synthetic crash"))
    try:
        result = pcj.process_job("https://x", "key", {"id": "job-1", "format": "sanral_keyperson", "detail": "full",
                                                        "company_id": "c1", "person_id": "p1"}, "/tmp")
    finally:
        pcj.supabase_request = original_request
        pcj.fetch_job_context = original_fetch

    check("process_job() returns True even on a handled crash", result is True)
    # Finding 627: this write now carries its own status=eq.generating filter
    # (the same race-safety fix Finding 607 already gave this function's
    # sibling 'ready' completion PATCH), so its path is no longer the bare
    # id=eq.<id> it used to be.
    failed_patches = [c for c in stub.calls
                      if c[0] == "PATCH" and c[1] == "generated_cvs?id=eq.job-1&status=eq.generating"]
    check("exactly one failure PATCH sent", len(failed_patches) == 1, f"got {len(failed_patches)}")
    if failed_patches:
        body = failed_patches[0][2]
        check("failure PATCH sets status='failed'", body.get("status") == "failed")
        check("failure PATCH sets completed_at (the bug this test guards)", body.get("completed_at") is not None,
              f"body={body}")


class RaisingOnSecondPatch:
    """Claim succeeds; the crash-handling PATCH (marking the job 'failed')
    itself raises - the one path that reaches the nested except Exception as
    e2 block ("Could not mark a failed CV job as failed")."""
    def __init__(self):
        self.patches = 0

    def __call__(self, url, key, method, path, body=None):
        if method == "PATCH" and "status=eq.requested" in path:
            return [{"id": "job-1"}]  # claim succeeds
        if method == "PATCH":
            self.patches += 1
            raise RuntimeError("simulated transient Supabase failure marking the job failed")
        return []


def test_could_not_mark_a_failed_cv_job_as_failed_alert_carries_company_id():
    # Finding 188 (2026-11-07): this nested alert's own context never
    # carried company_id at all - unlike the outer "CV generation job
    # failed" alert raised just above it in the same except block, which
    # already does. Reachable for real: a transient Supabase blip hitting
    # exactly the PATCH that marks a crashed job 'failed'.
    stub = RaisingOnSecondPatch()
    original_request, original_fetch, original_record = pcj.supabase_request, pcj.fetch_job_context, pcj.system_alerts.record
    alerts = []
    pcj.supabase_request = stub
    pcj.fetch_job_context = lambda url, key, job: (_ for _ in ()).throw(RuntimeError("synthetic crash"))
    pcj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        pcj.process_job("https://x", "key", {"id": "job-1", "format": "sanral_keyperson", "detail": "full",
                                              "company_id": "c-nested", "person_id": "p1"}, "/tmp")
    finally:
        pcj.supabase_request = original_request
        pcj.fetch_job_context = original_fetch
        pcj.system_alerts.record = original_record

    check("both alerts fired (the crash itself, then failing to even mark it failed)", len(alerts) == 2, alerts)
    nested = next((kw for _, kw in alerts if "Could not mark" in _[1]), None)
    check("the nested 'could not mark as failed' alert carries the job's own company_id",
          nested is not None and nested["context"].get("company_id") == "c-nested", alerts)


class RowDb:
    """A minimal fake PostgREST that actually tracks one row's state, so a
    status=eq.<x> filter in a PATCH path can genuinely succeed or fail
    depending on the row's CURRENT status - unlike StubSupabase/
    RaisingOnSecondPatch above, which only ever check the path string, not a
    real row. Needed here because the bug this guards only shows up when the
    row's status has already moved on by the time the failure PATCH runs."""
    def __init__(self, rows):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.calls = []

    def __call__(self, url, key, method, path, body=None):
        self.calls.append((method, path, body))
        m = re.search(r"id=eq\.([^&]+)", path)
        job_id = m.group(1) if m else None
        if method == "PATCH":
            row = self.rows.get(job_id)
            if row is None:
                return []
            sm = re.search(r"status=eq\.([^&]+)", path)
            if sm and row.get("status") != sm.group(1):
                return []
            row.update(body)
            return [row]
        return []


def test_crash_failure_write_does_not_resurrect_a_row_a_stale_sweep_already_resolved():
    print("process_job(): the except-block 'failed' PATCH does not overwrite a row a "
          "concurrent stale-reclaim sweep already resolved (Finding 627)")
    # Same race, same file, same function as Finding 607 (PR #554) already
    # fixed for this function's OWN 'ready' completion PATCH a few lines
    # above - just the sibling 'failed' write in the except block below it,
    # independently missed by that fix. A job that legitimately runs past
    # STALE_AFTER_MINUTES while this worker is still alive (slow, not
    # crashed) can have its row flipped to 'failed' by a DIFFERENT
    # invocation's fail_stale_jobs() sweep, with its own specific reason -
    # and if THIS worker's own try block then hits an unrelated, later
    # exception and reaches this except block, the old unconditional PATCH
    # (status, by id only) silently re-overwrote that already-failed row
    # with a generic "Could not generate this CV" message, discarding the
    # real stale-sweep reason (a silent-diagnostic overwrite, Finding 608's
    # exact shape, on a different write site).
    db = RowDb([{"id": "job-race", "status": "requested", "error_message": None, "completed_at": None,
                "company_id": "c1", "person_id": "p1"}])

    def fetch_stub(url, key, job):
        # Simulate the concurrent stale-reclaim sweep landing while this
        # worker (already past claim_job(), now status='generating') is
        # still working, then force THIS worker's own unrelated crash.
        db.rows["job-race"]["status"] = "failed"
        db.rows["job-race"]["error_message"] = "The CV builder stopped mid-job (no result after 60 minutes)."
        raise RuntimeError("synthetic unrelated crash")

    original_request, original_fetch, original_record = pcj.supabase_request, pcj.fetch_job_context, pcj.system_alerts.record
    alerts = []
    pcj.supabase_request = db
    pcj.fetch_job_context = fetch_stub
    pcj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        result = pcj.process_job("https://x", "key", {"id": "job-race", "format": "sanral_keyperson",
                                                       "detail": "full", "company_id": "c1", "person_id": "p1"},
                                 "/tmp")
    finally:
        pcj.supabase_request = original_request
        pcj.fetch_job_context = original_fetch
        pcj.system_alerts.record = original_record

    row = db.rows["job-race"]
    check("process_job() still returns True (handled)", result is True)
    check("the real stale-sweep reason is NOT overwritten with the generic crash message (the bug this guards)",
          row["error_message"] == "The CV builder stopped mid-job (no result after 60 minutes).", row)
    check("the row's status stays 'failed' (from the stale sweep), not re-set to 'failed' with a new timestamp",
          row["status"] == "failed", row)
    check("completed_at from the stale sweep is left alone, not clobbered by this worker's own PATCH",
          row["completed_at"] is None, row)
    check("the mismatch is alerted instead of silently discarded",
          any("no longer 'generating'" in a[0][1] for a in alerts), alerts)


def test_crash_failure_write_still_succeeds_when_the_row_genuinely_is_still_generating():
    print("process_job(): negative control - the except-block 'failed' PATCH still marks a "
          "genuinely-still-generating row failed, status filter included")
    db = RowDb([{"id": "job-normal", "status": "requested", "error_message": None, "completed_at": None,
                "company_id": "c1", "person_id": "p1"}])

    def fetch_stub(url, key, job):
        raise RuntimeError("synthetic unrelated crash")

    original_request, original_fetch = pcj.supabase_request, pcj.fetch_job_context
    pcj.supabase_request = db
    pcj.fetch_job_context = fetch_stub
    try:
        result = pcj.process_job("https://x", "key", {"id": "job-normal", "format": "sanral_keyperson",
                                                       "detail": "full", "company_id": "c1", "person_id": "p1"},
                                 "/tmp")
    finally:
        pcj.supabase_request = original_request
        pcj.fetch_job_context = original_fetch

    row = db.rows["job-normal"]
    check("process_job() returns True", result is True)
    check("the row is genuinely marked failed (negative control, no regression)", row["status"] == "failed", row)
    check("error_message is the generic customer-facing message", "Could not generate this CV" in
          (row["error_message"] or ""), row)
    check("completed_at is set", row["completed_at"] is not None, row)


class FakeQueue:
    """Minimal GET/PATCH stand-in scoped to fail_stale_jobs()'s own exact
    call shapes (a plain status=eq.generating GET, a PATCH keyed on
    id=eq.<id>&status=eq.generating) - no general filter parsing needed."""
    def __init__(self, rows):
        self.rows = rows

    def __call__(self, url, key, method, path, body=None):
        if method == "GET":
            return [dict(r) for r in self.rows if r["status"] == "generating"]
        if method == "PATCH":
            job_id = path.split("id=eq.")[1].split("&")[0]
            for r in self.rows:
                if r["id"] == job_id and r["status"] == "generating":
                    r.update(body)
            return []
        raise ValueError(f"FakeQueue does not support {method}")


def test_fail_stale_jobs_survives_a_malformed_claimed_at():
    # QA Finding, 2026-10-29: a malformed claimed_at on ANY one stuck row
    # used to raise straight out of this function's own for loop, with no
    # per-row guard - one bad value aborted the stale-reclaim sweep for
    # every OTHER genuinely stuck CV job too (same bug class as
    # watch_deadlines.days_until()'s own malformed-date guard).
    now = datetime.datetime(2026, 10, 29, 12, 0, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(minutes=90)).isoformat()   # past STALE_AFTER_MINUTES=60
    fresh = (now - datetime.timedelta(minutes=5)).isoformat()
    rows = [
        {"id": "stuck", "company_id": "c-stuck", "status": "generating", "claimed_at": old},
        {"id": "running", "company_id": "c-running", "status": "generating", "claimed_at": fresh},
        {"id": "corrupt", "company_id": "c-corrupt", "status": "generating", "claimed_at": "not-a-real-timestamp"},
    ]
    queue = FakeQueue(rows)
    alerts = []
    original_request, original_record = pcj.supabase_request, pcj.system_alerts.record
    pcj.supabase_request = queue
    pcj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        pcj.fail_stale_jobs("https://x", "key", now=now)
    finally:
        pcj.supabase_request = original_request
        pcj.system_alerts.record = original_record

    by_id = {r["id"]: r for r in rows}
    check("a job stuck 'generating' past the threshold is marked failed",
          by_id["stuck"]["status"] == "failed", by_id["stuck"])
    check("a job still within the window is left untouched",
          by_id["running"]["status"] == "generating", by_id["running"])
    check("a malformed claimed_at does not crash the sweep and is left generating, not guessed at",
          by_id["corrupt"]["status"] == "generating", by_id["corrupt"])
    check("both the real stale job and the malformed row got their own alert, each correctly severed",
          sorted((a[0][0], a[0][2]) for a in alerts) == [("cv", "error"), ("cv", "warning")], alerts)
    # Finding 188 (2026-11-07): the malformed-claimed_at alert's own context
    # never carried company_id, unlike the genuinely-stale one right below it
    # in the same function - the identical gap Finding 186 found in
    # extract_cv_fields.py's sibling, never swept into this file either.
    by_severity = {kw["context"].get("job_id"): kw["context"] for _, kw in alerts}
    check("the real-stale alert carries the row's own company_id",
          by_severity.get("stuck", {}).get("company_id") == "c-stuck", by_severity.get("stuck"))
    check("the malformed-claimed_at alert ALSO carries the row's own company_id",
          by_severity.get("corrupt", {}).get("company_id") == "c-corrupt", by_severity.get("corrupt"))


class RaisingOnFirstStaleWrite(FakeQueue):
    """The identical shape as RaisingOnSecondPatch above, just inverted and
    scoped to fail_stale_jobs() instead of process_job(): the FIRST
    mark-failed PATCH (for the first stale job the sweep reaches) itself
    raises; every later PATCH succeeds normally. Models a transient
    Supabase failure (a network blip, a 500) hitting one stale row's own
    write, not a malformed value on the row itself - the write-side gap
    fail_stale_jobs() never got, unlike process_job()'s own mark-failed
    write above (Finding 188's RaisingOnSecondPatch test)."""
    def __init__(self, rows):
        super().__init__(rows)
        self.patches = 0

    def __call__(self, url, key, method, path, body=None):
        if method == "PATCH":
            self.patches += 1
            if self.patches == 1:
                raise RuntimeError("simulated transient Supabase failure marking a stale job failed")
        return super().__call__(url, key, method, path, body)


def test_fail_stale_jobs_survives_a_write_failure_marking_one_stale_job_failed():
    print("fail_stale_jobs(): a write failure (transient Supabase error) marking ONE stale CV job "
          "failed must not abort the sweep for every OTHER genuinely stale job - the write-side "
          "half of the 2026-10-29 QA pass's own bug class, never applied to this function's own "
          "mark-failed PATCH call")
    now = datetime.datetime(2026, 11, 12, 12, 0, tzinfo=datetime.timezone.utc)
    stale = (now - datetime.timedelta(minutes=90)).isoformat()  # past STALE_AFTER_MINUTES=60
    rows = [
        {"id": "job-first", "company_id": "co-a", "person_id": "p-a", "status": "generating", "claimed_at": stale},
        {"id": "job-second", "company_id": "co-b", "person_id": "p-b", "status": "generating", "claimed_at": stale},
    ]
    queue = RaisingOnFirstStaleWrite(rows)
    alerts = []
    original_request, original_record = pcj.supabase_request, pcj.system_alerts.record
    pcj.supabase_request = queue
    pcj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        pcj.fail_stale_jobs("https://x", "key", now=now)
    finally:
        pcj.supabase_request = original_request
        pcj.system_alerts.record = original_record

    by_id = {r["id"]: r for r in rows}
    check("the job whose own mark-failed write failed is reported, not silently stuck forever",
          any("Could not mark" in a[1] for a, kw in alerts), alerts)
    check("the OTHER stale job, queued after the one whose write failed, is still reached and "
          "marked failed - the sweep does not abort on the first row's own write failure",
          by_id["job-second"]["status"] == "failed", by_id["job-second"])
    check("completed_at is set on the job that was actually marked failed",
          bool(by_id["job-second"].get("completed_at")))


def test_adapt_person_row_carries_sacpcmp_date_through():
    print("adapt_person_row: a person's own confirmed SACPCMP registration date reaches "
          "generate_cv.py's profile dict, not just the number")
    # Finding 120 (2026-11-03): people.sacpcmp_date is a real column (same
    # migration as sacpcmp_number, 0001_init_schema.sql) this bridge's own
    # sibling adapters already read correctly (process_pack_jobs.adapt_person(),
    # confirmed by grep) - but this adapter only ever carried sacpcmp_number
    # through, dropping the date before it ever reached generate_cv.py's
    # build_sanral_keyperson(), regardless of that function's own display fix.
    person_row = {"name": "Jane Doe", "sacpcmp_number": "SACPCMPREG12345", "sacpcmp_date": "2018-06-01"}
    person = pcj.adapt_person_row(person_row, [])
    check("sacpcmp_number still carried through (unchanged)",
          person["qualifications"]["sacpcmp_number"] == "SACPCMPREG12345", person["qualifications"])
    check("sacpcmp_date is now carried through too (the bug this test guards)",
          person["qualifications"].get("sacpcmp_date") == "2018-06-01", person["qualifications"])


def test_adapt_person_row_carries_ecsa_and_sacpcmp_expiry_through():
    print("adapt_person_row: a person's own ECSA/SACPCMP registration EXPIRY reaches "
          "generate_cv.py's profile dict, not just the registration date")
    # Finding 121 (2026-11-03): people.ecsa_expiry/sacpcmp_expiry are real
    # columns (migration 0035) watch_deadlines.py already watches for
    # compliance reminders - same shape as Finding 120's sacpcmp_date, just
    # for the expiry side, and for both bodies this bridge's own adapter had
    # missed (sacnasp_expiry/sagc_expiry were already present here).
    person_row = {"name": "Jane Doe", "ecsa_number": "20150155", "ecsa_expiry": "2028-01-15",
                  "sacpcmp_number": "SACPCMPREG12345", "sacpcmp_expiry": "2027-09-30"}
    person = pcj.adapt_person_row(person_row, [])
    check("ecsa_expiry is now carried through (the bug this test guards)",
          person["qualifications"].get("ecsa_expiry") == "2028-01-15", person["qualifications"])
    check("sacpcmp_expiry is now carried through too",
          person["qualifications"].get("sacpcmp_expiry") == "2027-09-30", person["qualifications"])


def test_poll_once_does_not_abort_the_whole_pass_when_one_jobs_claim_fails():
    print("poll_once(): a crash on one job's own claim does not skip every OTHER pending job")
    # Finding 134 (2026-11-05): process_job()'s own claim (claim_job()) sits
    # BEFORE its try block, and process_job() itself never re-raises (its own
    # blanket except Exception always marks the job failed and returns True) -
    # so the only way a job could still raise here is that claim call itself
    # (a network blip, a 500). Before this fix, that propagated straight out
    # of poll_once()'s own for loop, aborting the whole pass: every OTHER
    # pending CV job was skipped that cycle too, not just the one whose claim
    # failed - same bug class as Finding 123 (run_bridges.py), Finding 126
    # (extract_cv_fields.py) and Finding 128's own sweep (pack/general/
    # narrative/onboarding) - missed for THIS bridge at the time.
    jobs = [{"id": "job-flaky", "format": "sanral_keyperson", "detail": "full", "company_id": "c1", "person_id": "p1"},
            {"id": "job-ok", "format": "sanral_keyperson", "detail": "full", "company_id": "c1", "person_id": "p2"}]

    def flaky_request(url, key, method, path, body=None):
        if method == "GET" and path.startswith("generated_cvs?status=eq.requested"):
            return list(jobs)
        if method == "GET" and path.startswith("generated_cvs?status=eq.generating"):
            return []
        if method == "PATCH" and "id=eq.job-flaky" in path and "status=eq.requested" in path:
            raise RuntimeError("simulated transient Supabase failure while claiming job-flaky")
        if method == "PATCH" and "id=eq.job-ok" in path and "status=eq.requested" in path:
            return [{"id": "job-ok"}]
        return []

    original_request, original_fetch = pcj.supabase_request, pcj.fetch_job_context
    pcj.supabase_request = flaky_request
    pcj.fetch_job_context = lambda url, key, job: (_ for _ in ()).throw(RuntimeError("stop before real work"))
    alerts = []
    original_record = pcj.system_alerts.record
    pcj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        n = pcj.poll_once("u", "k", "/tmp/test_poll_once_work_root")
    finally:
        pcj.supabase_request, pcj.fetch_job_context = original_request, original_fetch
        pcj.system_alerts.record = original_record
    check("poll_once() returns the count of jobs it actually handled, no crash", n == 1, n)
    check("the failing job's own claim failure is reported as its own alert, not silently lost",
          any(a[0][0] == "cv" and a[0][2] == "error" and "job-flaky" in a[0][1] for a in alerts), alerts)


def test_supabase_request_all_paginates_past_postgrests_own_db_max_rows_cap():
    print("supabase_request_all(): a table with more matching rows than PostgREST's own "
          "db-max-rows cap (same bug class as Finding 252 - process_general_jobs.py's "
          "Supabase.select()/process_pack_jobs.py's SupabaseRest.select() - never checked "
          "before for THIS file's own separate supabase_request() helper, which "
          "fail_stale_jobs() and poll_once()'s own job-queue read both call with no "
          "limit/offset at all).")
    all_rows = [{"id": i} for i in range(2500)]

    def fake_req(url, key, method, path, body=None):
        qs = urllib.parse.parse_qs(path.split("?", 1)[1] if "?" in path else "")
        requested_limit = int(qs["limit"][0]) if "limit" in qs else 10**9
        offset = int(qs["offset"][0]) if "offset" in qs else 0
        # Faithful PostgREST stand-in: caps at its own db-max-rows (1000)
        # regardless of what (or whether) a limit was asked for - exactly
        # what let the pre-fix, no-limit-at-all call silently truncate.
        return all_rows[offset: offset + min(requested_limit, 1000)] if method == "GET" else []

    original = pcj.supabase_request
    pcj.supabase_request = fake_req
    try:
        got = pcj.supabase_request_all("https://example.test", "k", "generated_cvs?status=eq.requested&select=*")
    finally:
        pcj.supabase_request = original
    check("supabase_request_all() returns EVERY matching row, not just PostgREST's own first 1000-row page",
          len(got) == len(all_rows), f"got {len(got)} of {len(all_rows)}")
    check("rows come back in order, nothing dropped or duplicated across pages",
          [r["id"] for r in got] == list(range(2500)), [r["id"] for r in got[:3]] + ["..."])


class FakeDoc:
    """Stands in for the real python-docx Document build_sanral_keyperson()
    returns - just needs a working .save()."""
    def save(self, path):
        with open(path, "wb") as f:
            f.write(b"fake docx")


def test_process_job_cleans_up_storage_when_a_later_upload_fails():
    print("process_job(): a .docx already uploaded to Storage is cleaned up when the PDF "
          "upload that follows it in the same job then fails")
    # Finding 396 (standing solution-architect review, 2026-11-11): before this
    # fix, nothing in process_job() ever deleted a file it had already
    # uploaded when a LATER step in the SAME job then failed. A job whose
    # .docx upload succeeded but whose .pdf upload (or the final 'ready'
    # PATCH) then failed left that .docx sitting in the 'cv-documents' bucket
    # forever: the PATCH that would have recorded its path on the
    # generated_cvs row never ran (the job is marked 'failed' with no
    # storage_path_docx at all), and no other code anywhere in this repo ever
    # sweeps that bucket for orphans - the identical Storage-leak shape
    # Finding 391 already fixed for app/app/tenders/new/actions.ts's manual-
    # tender uploads, found here independently in a bridge that had no
    # storage-delete capability of its own at all before this.
    job = {"id": "job-cleanup", "format": "sanral_keyperson", "detail": "full",
           "company_id": "c1", "person_id": "p1"}

    def claim_stub(url, key, method, path, body=None):
        if method == "PATCH" and path.startswith("generated_cvs") and "status=eq.requested" in path:
            return [{"id": "job-cleanup"}]
        return []

    uploads, removed = [], []

    def upload_stub(url, key, bucket, object_path, local_path, content_type):
        uploads.append(object_path)
        if object_path.endswith(".pdf"):
            raise RuntimeError("simulated transient Storage failure uploading the PDF")

    def remove_stub(url, key, bucket, object_paths):
        removed.append(list(object_paths))

    original_request = pcj.supabase_request
    original_fetch = pcj.fetch_job_context
    original_builder = pcj.generate_cv.build_sanral_keyperson
    original_convert = pcj.generate_cv._convert_to_pdf
    original_upload = pcj.storage_upload
    original_remove = pcj.storage_remove
    pcj.supabase_request = claim_stub
    pcj.fetch_job_context = lambda url, key, job: (
        {"company": {"legal_name": "Klipcorp"}, "key_people": [{"name": "Jane Doe"}]}, None)
    pcj.generate_cv.build_sanral_keyperson = lambda *a, **kw: FakeDoc()
    pcj.generate_cv._convert_to_pdf = lambda docx_local, out_dir: docx_local.replace(".docx", ".pdf")
    pcj.storage_upload = upload_stub
    pcj.storage_remove = remove_stub
    try:
        result = pcj.process_job("https://x", "key", job, "/tmp")
    finally:
        pcj.supabase_request = original_request
        pcj.fetch_job_context = original_fetch
        pcj.generate_cv.build_sanral_keyperson = original_builder
        pcj.generate_cv._convert_to_pdf = original_convert
        pcj.storage_upload = original_upload
        pcj.storage_remove = original_remove

    check("process_job() handled the failure (returns True)", result is True)
    check("both the .docx and the .pdf uploads were attempted, in that order", len(uploads) == 2 and
          uploads[0].endswith(".docx") and uploads[1].endswith(".pdf"), uploads)
    check("the already-uploaded .docx was cleaned up (the bug this test guards)",
          len(removed) == 1 and removed[0] == [uploads[0]], (uploads, removed))


test_crash_sets_completed_at()
test_crash_failure_write_does_not_resurrect_a_row_a_stale_sweep_already_resolved()
test_crash_failure_write_still_succeeds_when_the_row_genuinely_is_still_generating()
test_fail_stale_jobs_survives_a_malformed_claimed_at()
test_fail_stale_jobs_survives_a_write_failure_marking_one_stale_job_failed()
test_could_not_mark_a_failed_cv_job_as_failed_alert_carries_company_id()
test_adapt_person_row_carries_sacpcmp_date_through()
test_adapt_person_row_carries_ecsa_and_sacpcmp_expiry_through()
test_poll_once_does_not_abort_the_whole_pass_when_one_jobs_claim_fails()
test_supabase_request_all_paginates_past_postgrests_own_db_max_rows_cap()
test_process_job_cleans_up_storage_when_a_later_upload_fails()

print(f"\n{len(FAILS)} failure(s)")
if FAILS:
    sys.exit(1)
