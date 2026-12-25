"""
Focused test for process_general_jobs.py's fail_stale_jobs() - added this
session as part of a wider enterprise-readiness audit (Sarel, 2026-10-20:
"make sure it is designed and build to catch all ... scenarios"). This
queue shares the pack_generation_jobs table with two sibling queues
(engine/cv/process_cv_jobs.py, engine/pack/process_pack_jobs.py), both of
which already have a fail_stale_jobs() to recover a job a crashed/killed
worker left stuck in 'generating' forever - this one didn't, confirmed by
grep before this fix. No dedicated test file existed for this module before
this; this is deliberately narrow (just fail_stale_jobs(), in isolation,
against a minimal in-memory fake client matching the real Supabase class's
select()/update() shape) rather than a full pipeline test.

Run: python3 engine/general/test_process_general_jobs.py
"""
import datetime
import json
import os
import shutil
import sys
import tempfile
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import process_general_jobs as pgj  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


class FakeClient:
    """Matches the real Supabase.select()/update() call shape exactly - no
    network, no urllib. Rows live in self.rows; update() mutates in place
    and returns the matched rows (mirrors PostgREST's own return=representation
    behaviour that the real code relies on)."""

    def __init__(self, rows):
        self.rows = rows

    def select(self, table, filters=None, order=None):
        return [r for r in self.rows if all(r.get(k) == v for k, v in (filters or {}).items())]

    def update(self, table, filters, body):
        matched = [r for r in self.rows if all(r.get(k) == v for k, v in (filters or {}).items())]
        for r in matched:
            r.update(body)
        return matched


def iso(dt):
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def test_fail_stale_jobs_recovers_a_stuck_general_job():
    print("fail_stale_jobs(): a general-engine job stuck in 'generating' is recovered")
    now = datetime.datetime(2026, 10, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)
    stale_started = now - datetime.timedelta(minutes=90)  # past STALE_AFTER_MINUTES=60
    fresh_started = now - datetime.timedelta(minutes=5)   # still well within the window

    rows = [
        {"id": "job-stale", "kind": "generate_pack", "status": "generating", "engine": "general",
         "started_at": iso(stale_started), "company_id": "co-a", "tender_id": "t-a"},
        {"id": "job-fresh", "kind": "generate_pack", "status": "generating", "engine": "general",
         "started_at": iso(fresh_started), "company_id": "co-a", "tender_id": "t-b"},
        {"id": "job-sanral", "kind": "generate_pack", "status": "generating", "engine": "sanral",
         "started_at": iso(stale_started), "company_id": "co-a", "tender_id": "t-c"},
        {"id": "job-ready", "kind": "generate_pack", "status": "ready", "engine": "general",
         "started_at": iso(stale_started), "company_id": "co-a", "tender_id": "t-d"},
        # QA Finding, 2026-10-29: a malformed started_at (a hand-edited row, a
        # bad migration backfill) used to raise straight out of this
        # function's own for loop - with no per-row guard, this ONE bad value
        # aborted the stale-reclaim sweep for every OTHER genuinely stuck job
        # too (job-stale, below, included), same bug class as watch_deadlines.
        # days_until()'s own malformed-date guard.
        {"id": "job-corrupt", "kind": "generate_pack", "status": "generating", "engine": "general",
         "started_at": "not-a-real-timestamp", "company_id": "co-a", "tender_id": "t-e"},
    ]
    client = FakeClient(rows)

    alerts = []
    real_record = pgj.system_alerts.record
    pgj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        pgj.fail_stale_jobs(client, now=now)
    finally:
        pgj.system_alerts.record = real_record

    by_id = {r["id"]: r for r in rows}
    check("a job stuck in 'generating' past the threshold is marked failed",
          by_id["job-stale"]["status"] == "failed", by_id["job-stale"])
    check("its error_message is a plain, actionable sentence (no raw internals)",
          "stopped mid-job" in by_id["job-stale"].get("error_message", ""))
    check("completed_at is set on the now-failed job", bool(by_id["job-stale"].get("completed_at")))
    check("a job still well within the stale window is left untouched",
          by_id["job-fresh"]["status"] == "generating", by_id["job-fresh"])
    check("a 'sanral'-engine row (same shared table) is NOT touched by the 'general' queue's own sweep - "
          "that's process_pack_jobs.py's own job",
          by_id["job-sanral"]["status"] == "generating", by_id["job-sanral"])
    check("an already-'ready' job is left untouched regardless of its started_at age",
          by_id["job-ready"]["status"] == "ready", by_id["job-ready"])
    check("a malformed started_at does not crash the sweep and is left generating, not guessed at",
          by_id["job-corrupt"]["status"] == "generating", by_id["job-corrupt"])
    check("exactly two alerts were recorded: the one genuinely stale job (error) and the "
          "malformed-timestamp row (warning) - the malformed row did not silently cost job-stale its own alert",
          len(alerts) == 2 and sorted(a[0][0] for a in alerts) == ["general", "general"]
          and sorted(a[0][2] for a in alerts) == ["error", "warning"], alerts)
    # Standing review, 2026-11-07 (re-verification of Finding 192's own "all
    # 6 bridges swept" claim): the malformed-started_at "warning" alert right
    # here was missed by that sweep - job.get("company_id") was already in
    # scope (the "stuck in 'generating'" error alert two lines below it
    # already used it), but this twin alert, in the same function, didn't.
    malformed_alert = next(kw for (a, kw) in alerts if a[2] == "warning")
    check("the malformed-started_at alert now carries company_id too, not just the stuck-job alert",
          malformed_alert.get("context", {}).get("company_id") == "co-a", malformed_alert)


class RaisingOnFirstUpdate(FakeClient):
    """The identical shape as RaisingOnSecondUpdate below, just inverted: the
    FIRST update() call (marking the first stale job in the sweep as failed)
    itself raises; every later update() call succeeds normally. Models a
    transient Supabase failure (a network blip, a 500) hitting one stale
    row's own write, not a malformed value on the row itself - the write-side
    gap fail_stale_jobs() never got, unlike process_job()'s own mark-failed
    write (Finding 188's RaisingOnSecondUpdate test below)."""
    def __init__(self, rows):
        super().__init__(rows)
        self.updates = 0

    def update(self, table, filters, body):
        self.updates += 1
        if self.updates == 1:
            raise RuntimeError("simulated transient Supabase failure marking a stale job failed")
        return super().update(table, filters, body)


def test_fail_stale_jobs_survives_a_write_failure_marking_one_stale_job_failed():
    print("fail_stale_jobs(): a write failure (transient Supabase error) marking ONE stale general "
          "job failed must not abort the sweep for every OTHER genuinely stale job - the write-side "
          "half of the 2026-10-29 QA pass's own bug class, never applied to this function's own "
          "client.update() call (only its read-side started_at parse was guarded)")
    now = datetime.datetime(2026, 11, 12, 12, 0, 0, tzinfo=datetime.timezone.utc)
    stale_started = now - datetime.timedelta(minutes=90)  # past STALE_AFTER_MINUTES=60
    rows = [
        {"id": "job-first", "kind": "generate_pack", "status": "generating", "engine": "general",
         "started_at": iso(stale_started), "company_id": "co-a", "tender_id": "t-a"},
        {"id": "job-second", "kind": "generate_pack", "status": "generating", "engine": "general",
         "started_at": iso(stale_started), "company_id": "co-b", "tender_id": "t-b"},
    ]
    client = RaisingOnFirstUpdate(rows)
    alerts = []
    real_record = pgj.system_alerts.record
    pgj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        pgj.fail_stale_jobs(client, now=now)
    finally:
        pgj.system_alerts.record = real_record
    by_id = {r["id"]: r for r in rows}
    check("the job whose own mark-failed write failed is reported, not silently stuck forever",
          any("Could not mark" in a[1] for a, kw in alerts), alerts)
    check("the OTHER stale job, queued after the one whose write failed, is still reached and "
          "marked failed - the sweep does not abort on the first row's own write failure",
          by_id["job-second"]["status"] == "failed", by_id["job-second"])
    check("completed_at is set on the job that was actually marked failed",
          bool(by_id["job-second"].get("completed_at")))


class FixedDateTime(datetime.datetime):
    """Freezes datetime.datetime.now() to a given instant, same pattern as
    engine/pack/test_pdf_merge.py / engine/cv/test_generate_cv.py's own
    FixedDateTime - needed to land squarely inside the 00:00-01:59 SAST
    window (22:00-23:59 UTC the day before)."""
    _frozen = None

    @classmethod
    def now(cls, tz=None):
        base = cls._frozen
        return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)


def test_within_missing_closing_date_uses_real_sast_today_not_naive_utc():
    print("\n_within(): a window_years rule with no tender closing date must use the real "
          "SAST calendar day, not _now()'s UTC one, during the 00:00-01:59 SAST window")
    # 00:30 SAST on 2026-10-21 == 22:30 UTC on 2026-10-20 (QA Finding, 2026-10-21: process_general_jobs.py's
    # own _now() is correctly UTC for its OTHER job - timestamping real DB rows - but _within() reused it
    # as a calendar-day fallback too, which is one day behind real SAST "today" in exactly this window).
    FixedDateTime._frozen = datetime.datetime(2026, 10, 20, 22, 30, 0, tzinfo=datetime.timezone.utc)
    real_datetime = pgj.datetime.datetime
    pgj.datetime.datetime = FixedDateTime
    try:
        rule = {"window_years": 5}
        # Real SAST today is 2026-10-21, so a 5-year window's cutoff is 2021-10-21.
        # This item is dated exactly ONE DAY before that cutoff - genuinely outside the
        # window - but lands exactly ON the buggy, one-day-early UTC cutoff (2021-10-20),
        # so the old code wrongly let it through as "recent enough".
        stale_item = {"id": "exp-stale", "completion_date": "2021-10-20"}
        check("a tender with no closing date, during the 00:00-01:59 SAST window, still excludes "
              "experience older than the real (SAST) window cutoff",
              pgj._within(stale_item, rule, None) is False)
        # One day younger - genuinely inside the real window either way - must stay included.
        fresh_item = {"id": "exp-fresh", "completion_date": "2021-10-21"}
        check("an item exactly on the REAL cutoff day is still included (fix didn't over-correct)",
              pgj._within(fresh_item, rule, None) is True)
    finally:
        pgj.datetime.datetime = real_datetime


def test_within_real_closing_date_uses_its_own_sast_day_not_a_naive_utc_slice():
    print("\n_within(): a REAL tender closing date must go through the same SAST conversion as "
          "the 'no closing date' fallback above - not a naive [:10] slice of the raw UTC string")
    # Finding 291 (2026-11-09): closing_date "2026-10-20T22:30:00+00:00" is 00:30 SAST on
    # 2026-10-21 - the true SAST ref day is 2026-10-21, so a 5-year window's cutoff is
    # 2021-10-21. The old code sliced the raw string's first 10 characters ("2026-10-20",
    # the UTC day) and got a one-day-early cutoff (2021-10-20).
    closing = "2026-10-20T22:30:00+00:00"
    rule = {"window_years": 5}
    # Genuinely ONE DAY before the real cutoff - outside the window either way - but lands
    # exactly ON the buggy, one-day-early cutoff, so the old naive-slice code wrongly let
    # it through as "recent enough".
    stale_item = {"id": "exp-stale-real-closing", "completion_date": "2021-10-20"}
    check("an item one day before the REAL SAST-based cutoff is excluded, not let through by "
          "a naive UTC-day reading of the real closing date",
          pgj._within(stale_item, rule, closing) is False)
    # One day younger - genuinely inside the real window - must stay included.
    fresh_item = {"id": "exp-fresh-real-closing", "completion_date": "2021-10-21"}
    check("an item exactly on the REAL cutoff day is still included (fix didn't over-correct)",
          pgj._within(fresh_item, rule, closing) is True)
    # A malformed real closing date must still fall back to today (unchanged behaviour),
    # not crash.
    bad_result = pgj._within({"id": "exp-x", "completion_date": "2020-01-01"}, {"window_years": 5}, "not-a-real-date")
    check("a malformed (but truthy) closing date falls back to today, doesn't crash",
          bad_result is False, bad_result)


def test_within_malformed_completion_date_alert_carries_company_id():
    print("_within(): a malformed completion_date's own alert carries the item's company_id too")
    # Finding 188 (2026-11-07): client.select()'s own "select=*" means `item`
    # always carries company_id (confirmed: gather_pack_inputs() filters
    # experience_items by company_id in the first place) - just never
    # included in this alert's own context, unlike every genuinely-stale
    # job alert elsewhere in this file.
    alerts = []
    real_record = pgj.system_alerts.record
    pgj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        result = pgj._within({"id": "exp-1", "company_id": "c-exp", "completion_date": "not-a-real-date"},
                             {"window_years": 5}, None)
    finally:
        pgj.system_alerts.record = real_record
    check("a malformed completion_date is treated as not-within, not a crash", result is False, result)
    check("exactly one alert fired", len(alerts) == 1, alerts)
    if alerts:
        check("the alert carries the experience item's own company_id",
              alerts[0][1]["context"].get("company_id") == "c-exp", alerts[0])


def test_fail_stale_jobs_could_not_mark_failed_alert_carries_company_id():
    print("fail_stale_jobs(): 'could not mark a failed general job as failed' alert carries company_id too")
    # Finding 188 (2026-11-07): same shape as process_pack_jobs.py's own
    # identical nested-except gap, fixed the same pass.
    rows = [{"id": "job-1", "company_id": "c-nested", "kind": "generate_pack", "status": "requested", "engine": "general"}]

    class RaisingOnSecondUpdate(FakeClient):
        def __init__(self, rows):
            super().__init__(rows)
            self.updates = 0

        def update(self, table, filters, body):
            self.updates += 1
            if self.updates == 1:
                return super().update(table, filters, body)
            raise RuntimeError("simulated transient Supabase failure marking the job failed")

    client = RaisingOnSecondUpdate(rows)
    alerts = []
    real_run, real_record = pgj.run_pack, pgj.system_alerts.record
    pgj.run_pack = lambda client, job, work_root, fetch: (_ for _ in ()).throw(RuntimeError("synthetic crash"))
    pgj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        pgj.process_job(client, rows[0], tempfile.mkdtemp(), fetch=None)
    finally:
        pgj.run_pack = real_run
        pgj.system_alerts.record = real_record
    check("both alerts fired (the crash itself, then failing to even mark it failed)", len(alerts) == 2, alerts)
    nested = next((kw for a, kw in alerts if "Could not mark" in a[1]), None)
    check("the nested alert carries the job's own company_id",
          nested is not None and nested["context"].get("company_id") == "c-nested", alerts)


def test_gather_pack_inputs_signatory_fallback():
    print("gather_pack_inputs(): signatory falls back to the company's own designated signatory")
    job = {"company_id": "co-a", "tender_id": "t-a"}
    tender = {"id": "t-a"}
    manifest = {"experience_evidence": {}, "roles": []}
    company = {"id": "co-a", "legal_name": "Mzansi Roads & Civils (Pty) Ltd"}

    # No tender_answers.signatory_person_id for THIS tender, but a person on
    # file has a signatory capacity - the real Mzansi/RFP165 incident,
    # 2026-10-28: "Not on file" even though a Director was on record.
    rows = [
        company,
        {"id": "p-engineer", "company_id": "co-a", "name": "A Candidate", "signatory_capacity": None,
         "id_number": "1", "created_at": "2026-01-01T00:00:00Z"},
        {"id": "p-director", "company_id": "co-a", "name": "Lindiwe Dlamini", "signatory_capacity": "Director",
         "id_number": "9001015000087", "created_at": "2026-01-02T00:00:00Z"},
    ]
    client = FakeClient(rows)
    company_r, answers, files, signatory, evidence, cvs = pgj.gather_pack_inputs(client, job, tender, manifest, "/tmp")
    check("falls back to the person with a signatory capacity on file, not left blank",
          signatory is not None and signatory["name"] == "Lindiwe Dlamini", signatory)
    check("carries that person's real capacity through, not a guessed one",
          signatory["capacity"] == "Director", signatory)
    check("carries that person's ID number through (e.g. for SBD4's representative ID field)",
          signatory["id_number"] == "9001015000087", signatory)

    # An explicit per-tender answer still wins over the fallback.
    rows2 = list(rows) + [{"field_key": "signatory_person_id", "company_id": "co-a", "tender_id": "t-a",
                           "value": "p-engineer"}]
    rows2[1] = dict(rows2[1], signatory_capacity="Candidate")  # give the explicit pick its own capacity too
    client2 = FakeClient(rows2)
    _, _, _, signatory2, _, _ = pgj.gather_pack_inputs(client2, job, tender, manifest, "/tmp")
    check("an explicit tender_answers.signatory_person_id is never overridden by the fallback",
          signatory2 is not None and signatory2["name"] == "A Candidate", signatory2)

    # Nobody at the company has a signatory capacity on file at all: stays
    # honestly missing, never fabricated.
    rows3 = [company, {"id": "p-nobody", "company_id": "co-a", "name": "Nobody", "signatory_capacity": None}]
    client3 = FakeClient(rows3)
    _, _, _, signatory3, _, _ = pgj.gather_pack_inputs(client3, job, tender, manifest, "/tmp")
    check("no person at the company has a signatory capacity on file -> stays None, not fabricated",
          signatory3 is None, signatory3)

    # A DANGLING explicit pick (the person no longer resolves at this
    # company - a stale/corrupted reference; migration 0044's own deletion
    # trigger is supposed to clean this up when a person is actually
    # deleted, but nothing guarantees it in every path) - confirmed,
    # genuinely untested until now, that `if sid:` short-circuits past the
    # company-wide fallback entirely: the signatory stays None even though
    # a real Director IS on file at this exact company. This is the "never
    # silently substitute a different person than the one explicitly
    # picked" choice, not a crash - worth knowing, not fixed here (a
    # design call, same as every other "flag, don't silently decide for
    # Sarel" case in this session), but now locked in by a real test
    # instead of being an accidental, undocumented side effect.
    rows4 = [company,
            {"id": "p-director", "company_id": "co-a", "name": "Lindiwe Dlamini", "signatory_capacity": "Director",
             "id_number": "9001015000087", "created_at": "2026-01-02T00:00:00Z"},
            {"field_key": "signatory_person_id", "company_id": "co-a", "tender_id": "t-a", "value": "p-ghost"}]
    client4 = FakeClient(rows4)
    _, answers4, _, signatory4, _, _ = pgj.gather_pack_inputs(client4, job, tender, manifest, "/tmp")
    check("answers still records the dangling pick as-is (not silently dropped)",
          answers4.get("signatory_person_id") == "p-ghost", answers4)
    check("a dangling explicit pick does NOT fall back to the company's own Director - stays None, "
          "does not crash", signatory4 is None, signatory4)


def test_poll_once_does_not_abort_the_whole_pass_when_one_jobs_claim_fails():
    print("poll_once(): a crash on one job's own claim does not skip every OTHER pending job")
    # Finding (2026-11-04): process_job()'s own claim (client.update(...))
    # sits BEFORE its try block, and process_job() itself never re-raises
    # (its own blanket except Exception always marks the job failed and
    # returns True) - so the only way a job could still raise here is that
    # claim call itself (a network blip, a 500). Before this fix, that
    # propagated straight out of poll_once()'s own for loop, aborting the
    # whole pass: every OTHER pending general-engine job was skipped that
    # cycle too, not just the one whose claim failed - same bug class as
    # Finding 123 (run_bridges.py) and Finding 126 (extract_cv_fields.py).
    rows = [
        {"id": "job-flaky", "status": "requested", "engine": "general", "kind": "generate_pack",
         "requested_at": "1", "company_id": "co-a", "tender_id": "t-a"},
        {"id": "job-ok", "status": "requested", "engine": "general", "kind": "generate_pack",
         "requested_at": "2", "company_id": "co-a", "tender_id": "t-b"},
    ]
    client = FakeClient(rows)
    attempted = []
    real_process_job = pgj.process_job

    def flaky_process_job(client, job, work_root, fetch=None):
        attempted.append(job["id"])
        if job["id"] == "job-flaky":
            raise RuntimeError("simulated transient Supabase failure while claiming job-flaky")
        return True
    pgj.process_job = flaky_process_job
    alerts = []
    real_record = pgj.system_alerts.record
    pgj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        n = pgj.poll_once(client, "/tmp/test_poll_once_work_root")
    finally:
        pgj.process_job = real_process_job
        pgj.system_alerts.record = real_record
    check("poll_once() returns the count of jobs it actually handled, no crash", n == 1, n)
    check("BOTH jobs were attempted - job-ok was not skipped because job-flaky's claim failed",
          sorted(attempted) == ["job-flaky", "job-ok"], attempted)
    check("the failing job's own claim failure is reported as its own alert, not silently lost",
          any(a[0][0] == "general" and a[0][2] == "error" and "job-flaky" in a[0][1] for a in alerts), alerts)


def test_supabase_select_paginates_past_postgrests_own_db_max_rows_cap():
    print("Supabase.select(): a table with more rows than PostgREST's own db-max-rows cap "
          "(Finding 252 - the same cap already fixed for app/'s .select()/.rpc() reads, "
          "QA-Edge-Case-Findings.md Findings 249-251, never checked before for this file's own "
          "Python reads over the identical REST endpoint - process_pack_jobs.py's SANRAL sibling "
          "has the same real class, same bug, same fix).")
    all_rows = [{"id": i} for i in range(2500)]
    client = pgj.Supabase("https://example.test", "k")

    def fake_req(method, path, body=None, headers=None, raw=None):
        # Same faithful PostgREST stand-in as process_pack_jobs.py's own version of
        # this test: caps at its own db-max-rows (1000) unless the client asks for
        # less via limit/offset, which real pagination past the cap relies on.
        qs = urllib.parse.parse_qs(path.split("?", 1)[1] if "?" in path else "")
        requested_limit = int(qs["limit"][0]) if "limit" in qs else 10**9
        offset = int(qs["offset"][0]) if "offset" in qs else 0
        page = all_rows[offset: offset + min(requested_limit, 1000)]
        return json.dumps(page).encode()

    client._req = fake_req
    got = client.select("tender_engine_jobs", {"status": "requested"})
    check("select() returns EVERY matching row, not just PostgREST's own first 1000-row page",
          len(got) == len(all_rows), f"got {len(got)} of {len(all_rows)}")
    check("rows come back in order, nothing dropped or duplicated across pages",
          [r["id"] for r in got] == list(range(2500)), [r["id"] for r in got[:3]] + ["..."])


class UploadFailsOnSecondFile(FakeClient):
    """Records every upload()/remove() call in order; raises on the one
    upload whose remote path ends with 'guide.docx' (the second file
    run_pack()'s own upload loop reaches), simulating a transient Storage
    failure AFTER the first file ('submission_pack.pdf') already landed."""

    def __init__(self, rows):
        super().__init__(rows)
        self.uploads = []
        self.removed = []

    def upload(self, bucket, path, local, content_type):
        self.uploads.append(path)
        if path.endswith("guide.docx"):
            raise RuntimeError("simulated transient Storage failure uploading the completion guide")

    def remove(self, bucket, paths):
        self.removed.append((bucket, list(paths)))


def test_run_pack_cleans_up_storage_when_a_later_upload_fails():
    print("run_pack(): a .pdf already uploaded to the 'submission-packs' bucket is cleaned up "
          "when the completion-guide upload that follows it in the same job then fails")
    # Finding 398 (standing solution-architect review, 2026-11-11): the exact
    # Storage-orphan shape Findings 396 (engine/cv/process_cv_jobs.py) and
    # 397 (engine/pack/process_pack_jobs.py) already fixed, found here
    # independently in this bridge's own run_pack() upload loop - both of
    # those fixes explicitly left this file noted as the same gap, not yet
    # fixed. A job whose 'submission_pack.pdf' upload succeeded but whose
    # next output-file upload (or the field_provenance upsert) then failed
    # left that PDF sitting in the 'submission-packs' bucket forever: no
    # pack_generation_jobs row is ever updated with its storage path (the
    # job is marked 'failed' instead), and no other code in this repo ever
    # sweeps that bucket for orphans.
    job = {"id": "job-cleanup", "status": "requested", "engine": "general", "kind": "generate_pack",
           "company_id": "co-a", "tender_id": "t-a"}
    client = UploadFailsOnSecondFile([dict(job)])
    tender = {"id": "t-a", "family": None, "document_requirements": {"forms": ["x"]},
              "contract_no": "C-1", "buyer": "Test buyer", "description": "Test tender",
              "closing_date": "2026-12-01T00:00:00Z"}
    work_root = tempfile.mkdtemp(prefix="test_general_pack_storage_cleanup_work_root_")

    def fake_build_general_pack(manifest, local_docs, company, signatory, answers, tender, files,
                                work_dir, out_pdf, evidence_items, cvs):
        os.makedirs(work_dir, exist_ok=True)
        open(out_pdf, "wb").close()
        guide_path = os.path.join(work_dir, "guide.docx")
        open(guide_path, "wb").close()
        return {"manifest": {"verify_problems": [], "page_count": 11, "sections": [], "omitted": [],
                             "by_hand": [], "form_results": [], "provenance_summary": [],
                             "contents_pages": [], "checklist": [], "checklist_summary": []},
                "outputs": {"guide.docx": guide_path}, "provenance": []}

    real_job_tender, real_own_pack, real_download, real_local_docs_for, real_gather, real_build, real_prov = (
        pgj.job_tender, pgj.own_pack, pgj.download_tender_documents, pgj.bgp.local_docs_for,
        pgj.gather_pack_inputs, pgj.bgp.build_general_pack, pgj.provenance_pack_id)
    pgj.job_tender = lambda client, job: tender
    pgj.own_pack = lambda client, job: None
    pgj.download_tender_documents = lambda tender, dest_dir, fetch=None, client=None, sources=None: ([], [])
    pgj.bgp.local_docs_for = lambda manifest, dirs, work_dir: {}
    pgj.gather_pack_inputs = lambda client, job, tender, manifest, work, prefer_manifest_rules=False: ({}, {}, {}, None, [], [])
    pgj.bgp.build_general_pack = fake_build_general_pack
    pgj.provenance_pack_id = lambda client, job: None
    try:
        result = pgj.process_job(client, job, work_root, fetch=None)
    finally:
        pgj.job_tender, pgj.own_pack, pgj.download_tender_documents, pgj.bgp.local_docs_for, \
            pgj.gather_pack_inputs, pgj.bgp.build_general_pack, pgj.provenance_pack_id = (
            real_job_tender, real_own_pack, real_download, real_local_docs_for,
            real_gather, real_build, real_prov)
        shutil.rmtree(work_root, ignore_errors=True)

    check("process_job() handled the failure (returns True)", result is True, result)
    check("the job was marked failed, not left 'generating'", client.rows[0]["status"] == "failed", client.rows[0])
    check("both the pdf and the guide uploads were attempted, in that order",
          len(client.uploads) == 2 and client.uploads[0].endswith("submission_pack.pdf")
          and client.uploads[1].endswith("guide.docx"), client.uploads)
    check("the already-uploaded submission_pack.pdf was cleaned up (the bug this test guards)",
          len(client.removed) == 1 and client.removed[0] == (pgj.PACK_BUCKET, [client.uploads[0]]),
          (client.uploads, client.removed))


class RecordsFieldProvenanceUpserts(FakeClient):
    """upload() is a no-op (not exercised by this test); upsert() just
    records (table, rows, on_conflict) - same minimal shape as
    engine/pack/test_process_pack_jobs.py's own FakeClient.upsert()."""

    def __init__(self, rows):
        super().__init__(rows)
        self.upserted = []

    def upload(self, bucket, path, local, content_type):
        pass

    def upsert(self, table, rows, on_conflict):
        self.upserted.append((table, rows, on_conflict))
        return rows

    def rpc(self, fn, args=None):
        # send_pack_ready_email() is best-effort and not under test here -
        # a missing rpc() would otherwise raise AttributeError from inside
        # it and show up as an unrelated alert.
        return []


def test_run_pack_does_not_clobber_a_fresher_retrys_field_provenance_once_this_job_is_stale():
    print("run_pack(): the field_provenance upsert (on_conflict=tender_pack_id,field_key) is keyed by the "
          "SHARED tender pack, not this job's own id - unlike every other write in this function (storage "
          "paths, the final 'ready'/'failed' PATCH), which are all scoped to job['id'] alone. A worker that is "
          "slow but still alive past STALE_AFTER_MINUTES can have its OWN job row moved off 'generating' by a "
          "concurrent fail_stale_jobs() sweep while a brand-new retry for the SAME tender pack (a fresh "
          "pack_generation_jobs row, since the unique index only blocks 'requested'/'generating') claims, "
          "builds and finishes first, writing its own correct field_provenance rows for the same tender pack. "
          "Before this fix, the original slow worker then reached this same upsert with none of that awareness "
          "and unconditionally overwrote those fresher, already-correct rows with its own stale values - the "
          "'upsert can silently clobber a fresher attempt' angle Finding 634's own write-up (process_upload()/"
          "onboarding_document_results) flagged as not yet checked for this file's structurally different, "
          "Storage-adjacent result-artifact write - the exact twin of engine/pack/process_pack_jobs.py's own "
          "identical gap (same fix, this bridge's own general-pack equivalent). Finding 641.")
    job = {"id": "job-1", "status": "requested", "engine": "general", "kind": "generate_pack",
           "company_id": "co-a", "tender_id": "t-a"}
    client = RecordsFieldProvenanceUpserts([dict(job)])
    tender = {"id": "t-a", "family": None, "document_requirements": {"forms": ["x"]},
              "contract_no": "C-1", "buyer": "Test buyer", "description": "Test tender",
              "closing_date": "2026-12-01T00:00:00Z"}
    work_root = tempfile.mkdtemp(prefix="test_general_pack_field_provenance_stale_work_root_")

    def fake_build_general_pack(manifest, local_docs, company, signatory, answers, tender, files,
                                work_dir, out_pdf, evidence_items, cvs):
        os.makedirs(work_dir, exist_ok=True)
        open(out_pdf, "wb").close()
        # Models the real concurrent interleaving: while THIS worker was
        # still (slowly) building, a concurrent fail_stale_jobs() sweep
        # already moved this exact job row off 'generating' - in practice
        # because a newer retry for the same tender pack already claimed
        # and finished its own, different job id and wrote its own correct
        # field_provenance rows for the same pack.
        client.rows[0]["status"] = "failed"
        return {"manifest": {"verify_problems": [], "page_count": 11, "sections": [], "omitted": [],
                             "by_hand": [], "form_results": [], "provenance_summary": [],
                             "contents_pages": [], "checklist": [], "checklist_summary": []},
                "outputs": {},
                "provenance": [{"field_key": "a_forms.A8.litigation", "status": "confirmed",
                                 "value": "stale value from the slow, superseded worker",
                                 "reason": None, "source": "fill_a_forms.py"}]}

    alerts = []
    real_job_tender, real_own_pack, real_download, real_local_docs_for, real_gather, real_build, real_prov, real_record = (
        pgj.job_tender, pgj.own_pack, pgj.download_tender_documents, pgj.bgp.local_docs_for,
        pgj.gather_pack_inputs, pgj.bgp.build_general_pack, pgj.provenance_pack_id, pgj.system_alerts.record)
    pgj.job_tender = lambda client, job: tender
    pgj.own_pack = lambda client, job: None
    pgj.download_tender_documents = lambda tender, dest_dir, fetch=None, client=None, sources=None: ([], [])
    pgj.bgp.local_docs_for = lambda manifest, dirs, work_dir: {}
    pgj.gather_pack_inputs = lambda client, job, tender, manifest, work, prefer_manifest_rules=False: ({}, {}, {}, None, [], [])
    pgj.bgp.build_general_pack = fake_build_general_pack
    pgj.provenance_pack_id = lambda client, job: "pack-xyz"  # a real pack - the write would otherwise be skipped anyway
    pgj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        pgj.process_job(client, job, work_root, fetch=None)
    finally:
        pgj.job_tender, pgj.own_pack, pgj.download_tender_documents, pgj.bgp.local_docs_for, \
            pgj.gather_pack_inputs, pgj.bgp.build_general_pack, pgj.provenance_pack_id = (
            real_job_tender, real_own_pack, real_download, real_local_docs_for,
            real_gather, real_build, real_prov)
        pgj.system_alerts.record = real_record
        shutil.rmtree(work_root, ignore_errors=True)

    check("no field_provenance upsert was made once this job's own row had moved off 'generating'",
          client.upserted == [], client.upserted)
    check("a warning alert was recorded instead of silently skipping (or silently clobbering)",
          any("field_provenance" in a[1] for a, kw in alerts), alerts)


class FailsOnFirstTenderDocumentUpsert(FakeClient):
    """register_sanral_tender(): records every upload()/remove() call;
    raises on the FIRST tender_documents upsert, simulating an ordinary
    transient Supabase write failure immediately after that doc_type's own
    template file already landed in the 'tender-documents' bucket."""

    def __init__(self, rows):
        super().__init__(rows)
        self.uploads = []
        self.removed = []
        self.upsert_calls = []

    def upload(self, bucket, path, local, content_type):
        self.uploads.append((bucket, path))

    def remove(self, bucket, paths):
        self.removed.append((bucket, list(paths)))

    def upsert(self, table, rows, on_conflict):
        self.upsert_calls.append(table)
        if table == "tender_documents":
            raise RuntimeError("simulated transient Supabase failure writing tender_documents")


def test_register_sanral_tender_cleans_up_storage_when_the_upsert_that_follows_fails():
    print("register_sanral_tender(): a template already uploaded to the 'tender-documents' bucket "
          "is cleaned up when the tender_documents write that immediately follows it then fails")
    # Finding 459 (standing solution-architect review, 2026-11-12): the same
    # Storage-orphan shape Findings 396 (engine/cv/process_cv_jobs.py), 397
    # (engine/pack/process_pack_jobs.py) and 398 (this file's own run_pack())
    # already fixed, found here independently at a DIFFERENT call site in
    # this same file - register_sanral_tender(), the real SANRAL-intake
    # write path (run_extraction() -> classify_documents() route=='sanral'),
    # never swept by Finding 398's own closing note ("third and final
    # instance... across the three process_*_jobs.py pack/CV bridges" - that
    # closure was scoped to the pack-BUILD upload loops, not this separate
    # intake-registration function). Before this fix, this function's own
    # per-doc_type loop called client.upload() then client.upsert() back to
    # back with no try/except around either: an upsert failure (an ordinary
    # transient Supabase write error - the exact same realistic failure mode
    # Findings 396/397/398 already established) right after that doc_type's
    # own upload succeeded left the file sitting in the shared
    # 'tender-documents' bucket with no tender_documents row ever pointing
    # at it, and the exception propagated straight out through
    # run_extraction() into process_job()'s own blanket except, which marks
    # the job failed - the file is never removed, since nothing else in this
    # repo sweeps this bucket for orphans either (confirmed by grep: the
    # only Storage-delete capability this class has, client.remove(), is
    # Finding 398's own addition, used only by run_pack() until now).
    real_read_setup, real_check_fingerprint = pgj.intake.read_setup, pgj.intake.check_fingerprint
    pgj.intake.read_setup = lambda tech: {"positions": []}
    pgj.intake.check_fingerprint = lambda tech, family: {"status": "ok"}
    client = FailsOnFirstTenderDocumentUpsert([])
    tender = {"id": "t-1", "slug": "t1"}
    decision = {"family": "FAM_X", "sanral_files": {
        "technical_xlsm": "/tmp/does-not-exist/technical.xlsm",
        "financial_xlsm": "/tmp/does-not-exist/financial.docx",
    }}
    try:
        try:
            pgj.register_sanral_tender(client, tender, decision, {})
            raised = False
        except RuntimeError:
            raised = True
    finally:
        pgj.intake.read_setup, pgj.intake.check_fingerprint = real_read_setup, real_check_fingerprint

    check("the original exception still propagates unchanged (process_job()'s own failure-marking logic is untouched)",
          raised)
    check("only the FIRST doc_type's template was ever uploaded - the loop stopped there, nothing to clean up for the second",
          len(client.uploads) == 1 and client.uploads[0][1] == "t1/technical_xlsm.xlsm", client.uploads)
    check("only one tender_documents write was attempted before the exception stopped the loop",
          client.upsert_calls == ["tender_documents"], client.upsert_calls)
    check("the already-uploaded technical_xlsm template was cleaned up (the bug this test guards)",
          client.removed == [(pgj.TENDER_DOCS_BUCKET, ["t1/technical_xlsm.xlsm"])], client.removed)


def main():
    test_fail_stale_jobs_recovers_a_stuck_general_job()
    test_fail_stale_jobs_survives_a_write_failure_marking_one_stale_job_failed()
    test_supabase_select_paginates_past_postgrests_own_db_max_rows_cap()
    test_within_missing_closing_date_uses_real_sast_today_not_naive_utc()
    test_within_real_closing_date_uses_its_own_sast_day_not_a_naive_utc_slice()
    test_within_malformed_completion_date_alert_carries_company_id()
    test_fail_stale_jobs_could_not_mark_failed_alert_carries_company_id()
    test_gather_pack_inputs_signatory_fallback()
    test_poll_once_does_not_abort_the_whole_pass_when_one_jobs_claim_fails()
    test_run_pack_cleans_up_storage_when_a_later_upload_fails()
    test_run_pack_does_not_clobber_a_fresher_retrys_field_provenance_once_this_job_is_stale()
    test_register_sanral_tender_cleans_up_storage_when_the_upsert_that_follows_fails()

    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
