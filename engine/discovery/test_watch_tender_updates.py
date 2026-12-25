"""
`watch_tender_updates.py` had zero test coverage of any kind before this file
- confirmed by `ls test_*.py` in this directory (every other discovery module
with real logic has one; this 600+-line module, the one that tells an
actively-pursuing company about addenda/closing-date/briefing changes, did
not).

Standing review, 2026-11-07s: read `check_tender()`'s two source branches
side by side - SANRAL (`tender.get("source") == "sanral"`) and eTenders OCDS
(`tender.get("ocid")`) - and found they are NOT symmetric on failure. The
SANRAL branch, when the buyer's page can't be read, calls
`system_alerts.record(..., "error", ...)` - a real alert `/admin` shows and
Sarel sees. The OCDS branch, when the tender's release can't be found in any
of the day-windows `OcdsDays.find()` tries (the walk-back window is exhausted,
or the feed's own re-dating/pagination means today's windows simply don't
carry it), does NOT call `system_alerts.record()` at all - it only writes
`last_error` into `tender_watch_state`, a column nothing else in this
codebase ever reads (confirmed: `grep -rn "last_error"` across `app/` and
`engine/` turns up only this file writing it, plus one unrelated
`workflowRegistry.ts` field of the same name for a completely different
subsystem). A company actively pursuing an eTenders tender whose release
drops out of every window this watch tries would silently stop getting ANY
addendum/closing-date/briefing alert for it, forever (nothing raises, so it's
never in `run()`'s own `failed` list either) - and Sarel would never know,
unlike the exact same consequence for a SANRAL tender one branch below.

This test reproduces that gap directly: a pursued eTenders tender whose
`fetch_ocds_day` NEVER returns its ocid, in any window `OcdsDays.find()`
tries. Before the fix: `tender_watch_state.last_error` is set (so the DB
"knows"), but zero `system_alerts.record()` calls happen - red. After the
fix: exactly one alert is recorded, naming the tender, same severity ("error")
and shape as the SANRAL branch's own call just below it in the same function.

Run: python3 test_watch_tender_updates.py
"""
import datetime
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "engine", "alerts"))
import system_alerts  # noqa: E402
import watch_tender_updates as watch  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  PASS " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeClient:
    """An in-memory stand-in for company_profiles.RestClient's own
    select/update/upsert/insert/rpc shape (see its own docstring) - enough of
    it for watch_tender_updates.py's own calls, nothing more."""

    def __init__(self):
        self.tables = {}

    def select(self, table, filters=None, order=None, tie_breaker=None):
        rows = self.tables.get(table, [])
        if not filters:
            return [dict(r) for r in rows]
        out = []
        for r in rows:
            ok = True
            for k, v in filters.items():
                if isinstance(v, (list, tuple)):
                    if r.get(k) not in v:
                        ok = False
                        break
                elif r.get(k) != v:
                    ok = False
                    break
            if ok:
                out.append(dict(r))
        return out

    def update(self, table, filters, body):
        rows = self.tables.setdefault(table, [])
        updated = []
        for r in rows:
            if all(r.get(k) == v for k, v in (filters or {}).items()):
                r.update(body)
                updated.append(dict(r))
        return updated

    def upsert(self, table, rows, on_conflict):
        keys = on_conflict.split(",")
        store = self.tables.setdefault(table, [])
        out = []
        for row in rows:
            match = None
            for r in store:
                if all(r.get(k) == row.get(k) for k in keys):
                    match = r
                    break
            if match is not None:
                match.update(row)
                out.append(dict(match))
            else:
                new = dict(row)
                new.setdefault("id", f"{table}-{len(store) + 1}")
                store.append(new)
                out.append(dict(new))
        return out

    def insert(self, table, row):
        store = self.tables.setdefault(table, [])
        new = dict(row)
        new.setdefault("id", f"{table}-{len(store) + 1}")
        store.append(new)
        return dict(new)

    def rpc(self, fn, args=None):
        return []


def make_client():
    c = FakeClient()
    c.tables["tender_packs"] = [{"company_id": "c1", "tender_id": "t1", "pipeline_stage": "bidding"}]
    c.tables["tenders"] = [{"id": "t1", "ocid": "ocds-test-1", "status": None,
                           "closing_date": "2099-01-01T11:00:00+02:00", "contract_no": "T1",
                           "description": "Test tender", "document_urls": []}]
    c.tables["tender_watch_state"] = []
    c.tables["tender_watched_documents"] = []
    c.tables["tender_update_notifications"] = []
    c.tables["companies"] = [{"id": "c1", "legal_name": "Test Co"}]
    c.tables["company_members"] = []
    c.tables["discovered_opportunities"] = []
    c.tables["tender_tasks"] = []
    return c


def run_watch(fetch_ocds_day):
    client = make_client()
    alerts = []
    system_alerts.set_sink(lambda payload: alerts.append(payload))
    work_dir = tempfile.mkdtemp(prefix="watch-test-")
    try:
        today = datetime.date(2026, 11, 7)
        report = watch.run(client, today=today, fetch_ocds_day=fetch_ocds_day,
                           fetch_sanral=None, fetch_doc=None, work_dir=work_dir, log=lambda *a, **k: None)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        system_alerts.set_sink(None)
    return client, report, alerts


def test_ocds_release_not_found_is_alerted():
    # The OCDS feed never has this tender's ocid, in any window the search
    # tries (same real-world shape as the release simply dropping out of
    # every day-window checked: a walk-back exhausted, or a re-dating this
    # watch's own windows don't cover).
    client, report, alerts = run_watch(fetch_ocds_day=lambda day: [])

    state = client.select("tender_watch_state", {"tender_id": "t1"})
    check(len(state) == 1 and state[0].get("last_error") and "not found" in state[0]["last_error"],
          f"tender_watch_state.last_error is set when the release can't be found ({state})")
    check(report == [], "no updates reported (nothing new to tell anyone) - consistent before and after the fix")

    ocds_alerts = [a for a in alerts if a["p_source"] == "tender_updates" and "ocds" in a["p_message"].lower()
                  and ("not found" in a["p_message"].lower() or "could not be found" in a["p_message"].lower())]
    check(len(ocds_alerts) == 1,
          f"a pursued eTenders tender whose release can't be found gets a system_alerts.record() call, "
          f"the same way the SANRAL branch already does on its own failure (got {len(alerts)} alert(s) total, "
          f"{len(ocds_alerts)} matching) - THIS IS THE FIX THIS TEST EXISTS FOR")
    if ocds_alerts:
        check(ocds_alerts[0]["p_severity"] == "error", f"same severity as the SANRAL branch's own call ({ocds_alerts[0]['p_severity']})")
        check(ocds_alerts[0]["p_context"].get("tender_id") == "t1", "the alert names which tender")


def test_sanral_failure_still_alerted_unchanged():
    """The SANRAL branch's own existing behaviour - untouched by this fix,
    checked here so a future change to this function can't silently remove
    it while "fixing" the OCDS side."""
    client = make_client()
    client.tables["tenders"][0] = {"id": "t1", "source": "sanral", "slug": "r-test-1", "status": None,
                                   "closing_date": "2099-01-01T11:00:00+02:00", "contract_no": "T1",
                                   "description": "Test SANRAL tender", "document_urls": []}
    alerts = []
    system_alerts.set_sink(lambda payload: alerts.append(payload))
    work_dir = tempfile.mkdtemp(prefix="watch-test-")

    def fetch_sanral_fails(slug):
        raise RuntimeError("404")

    try:
        today = datetime.date(2026, 11, 7)
        watch.run(client, today=today, fetch_ocds_day=lambda day: [], fetch_sanral=fetch_sanral_fails,
                 fetch_doc=None, work_dir=work_dir, log=lambda *a, **k: None)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        system_alerts.set_sink(None)

    sanral_alerts = [a for a in alerts if "SANRAL" in a["p_message"]]
    check(len(sanral_alerts) == 1, f"the SANRAL failure path still alerts, unchanged ({len(alerts)} total)")


def test_transient_day_fetch_failure_does_not_poison_other_pursued_tenders():
    """Finding 410, 2026-11-11: `OcdsDays.releases()` used to cache a day's
    FAILED fetch as `[]` - the identical value a day that was genuinely read
    and genuinely had nothing on it produces. `today` is always every
    pursued eTenders tender's own first candidate day (`find()`'s own
    RECENT_DAYS window) - so that cache entry is shared, for the whole run,
    across every tender this watch checks. Two pursued eTenders tenders, t1
    and t2, both with their one true release sitting on `today` (the only
    day either can be found on). `fetch_ocds_day` raises on its first call
    (today's fetch, made while checking t1 - always first, by `tender_packs`
    insertion order) and succeeds on every call after that - a real,
    one-off, transient read blip, not a persistently broken feed.

    Before the fix: t1 fails to find its release this run regardless (it was
    genuinely unlucky enough to hit the live failure) - unavoidable and not
    what this test checks. t2, checked right after, reuses `today`'s cached
    `[]` from t1's failure without ever calling `fetch_ocds_day` again, so it
    ALSO wrongly reports "release not found", even though a fresh fetch
    (which a real retry moments later would make) finds it immediately -
    red. After the fix: the failed fetch is not cached, so t2's own lookup
    retries `today` fresh, finds its real release, and is never wrongly
    reported as missing - green.

    Run: python3 test_watch_tender_updates.py
    """
    client = make_client()
    client.tables["tender_packs"].append({"company_id": "c1", "tender_id": "t2", "pipeline_stage": "bidding"})
    client.tables["tenders"].append({"id": "t2", "ocid": "ocds-test-2", "status": None,
                                     "closing_date": "2099-01-01T11:00:00+02:00", "contract_no": "T2",
                                     "description": "Test tender 2", "document_urls": []})

    today = datetime.date(2026, 11, 7)
    calls = {"n": 0}

    def fetch_ocds_day(day):
        if day != today:
            return []
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient network blip")
        return [{"ocid": "ocds-test-1", "tender": {"documents": []}},
                {"ocid": "ocds-test-2", "tender": {"documents": []}}]

    alerts = []
    system_alerts.set_sink(lambda payload: alerts.append(payload))
    work_dir = tempfile.mkdtemp(prefix="watch-test-")
    try:
        watch.run(client, today=today, fetch_ocds_day=fetch_ocds_day, fetch_sanral=None, fetch_doc=None,
                 work_dir=work_dir, log=lambda *a, **k: None)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        system_alerts.set_sink(None)

    not_found_alerts = [a for a in alerts if a["p_source"] == "tender_updates" and "not found" in a["p_message"].lower()]
    reported_missing = {a["p_context"].get("tender_id") for a in not_found_alerts}
    check("t1" in reported_missing, "t1 (the tender actually hit by the transient failure) still gets its own "
                                    f"'not found' alert, unchanged ({reported_missing})")
    check("t2" not in reported_missing,
          f"t2's own release - genuinely findable with a fresh fetch - must not be wrongly reported as 'not found' "
          f"just because t1's transient failure poisoned today's cache first (tenders reported missing: "
          f"{reported_missing}) - THIS IS THE FIX THIS TEST EXISTS FOR")

    t2_state = client.select("tender_watch_state", {"tender_id": "t2"})
    check(len(t2_state) == 1 and not t2_state[0].get("last_error") and t2_state[0].get("last_found_at"),
          f"t2's own watch state shows its release genuinely found this run, not a false 'not found' ({t2_state})")
    check(calls["n"] == 2, f"today's feed was fetched exactly twice - once that failed (checking t1), once that "
                          f"succeeded (checking t2) - a failed fetch must never be cached as a genuine empty day "
                          f"(calls={calls['n']})")


def test_one_companys_notification_failure_does_not_lose_another_companys_already_written_one():
    """Finding 638, standing review: `notify()` loops over EVERY company
    actively pursuing a tender (`packs`) with no per-company isolation at
    all. Two companies, c1 and c2, both pursue the same SANRAL tender t1.
    A real addendum (`Addendum.pdf`) is added after the baseline run. In the
    run that discovers it, `client.upsert("tender_update_notifications", ...)`
    succeeds for c1 (the first company in `packs`) and then raises for c2
    (the second) - a real, transient write failure, the same shape every
    other per-item isolation fix in this codebase reproduces with.

    Before the fix: c2's exception propagates straight out of `notify()`,
    out of `_watch_one()`, and is caught by `run()`'s own per-TENDER
    try/except - which means c1's row, even though it was already written
    to `tender_update_notifications` moments earlier in the SAME call,
    never makes it into this run's report (the exception happened before
    `_watch_one()` could return anything). On the NEXT run, c1's document is
    now already in `tender_update_notifications` (its own successful write
    persisted), so `notify()`'s own `already` set silently excludes it from
    `fresh` forever - c1 never sees this alert, in any run, and is never in
    any `failed` list to say why. c2, whose write genuinely failed, gets its
    alert normally on the next healthy run - so the company that experienced
    NO failure of its own is the one that silently loses its alert forever,
    which is the opposite of what 'notified' should mean.

    After the fix: c2's failure is recorded (system_alerts) and skipped,
    without touching c1's own already-successful notification or losing its
    report entry for runs after c1's write genuinely succeeds while every
    other company is still processed normally.

    Run: python3 test_watch_tender_updates.py
    """
    client = make_client()
    client.tables["tenders"][0] = {"id": "t1", "source": "sanral", "slug": "r-test-1", "status": None,
                                   "closing_date": "2099-01-01T11:00:00+02:00", "contract_no": "T1",
                                   "description": "Test SANRAL tender", "document_urls": []}
    client.tables["tender_packs"].append({"company_id": "c2", "tender_id": "t1", "pipeline_stage": "bidding"})
    client.tables["companies"].append({"id": "c2", "legal_name": "Second Co"})

    today = datetime.date(2026, 11, 7)

    def fetch_sanral_baseline(slug):
        return {"url": "http://sanral/t1", "attached_files": ["Original.pdf"], "closing_date": "2099/01/01 11:00"}

    def fetch_sanral_with_addendum(slug):
        return {"url": "http://sanral/t1", "attached_files": ["Original.pdf", "Addendum.pdf"],
               "closing_date": "2099/01/01 11:00"}

    def run_once(fetch_sanral):
        work_dir = tempfile.mkdtemp(prefix="watch-test-")
        try:
            return watch.run(client, today=today, fetch_ocds_day=lambda d: [], fetch_sanral=fetch_sanral,
                             fetch_doc=None, work_dir=work_dir, log=lambda *a, **k: None)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    # Run 1: establishes the baseline file - nothing to report yet.
    run_once(fetch_sanral_baseline)

    # Run 2: Addendum.pdf is new. c1's own upsert succeeds; c2's raises.
    orig_upsert = client.upsert
    calls = {"n": 0}

    def flaky_upsert(table, rows, on_conflict):
        if table == "tender_update_notifications":
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("transient write failure (simulated)")
        return orig_upsert(table, rows, on_conflict)

    client.upsert = flaky_upsert
    alerts = []
    system_alerts.set_sink(lambda payload: alerts.append(payload))
    try:
        report2 = run_once(fetch_sanral_with_addendum)
    finally:
        system_alerts.set_sink(None)
        client.upsert = orig_upsert

    c1_rows_after_run2 = [n for n in client.tables["tender_update_notifications"] if n["company_id"] == "c1"]
    check(len(c1_rows_after_run2) == 1,
          f"c1's own notification write genuinely succeeded and is persisted after run 2 ({c1_rows_after_run2})")
    notify_alerts = [a for a in alerts if a["p_source"] == "tender_updates" and a["p_context"].get("company_id") == "c2"]
    check(len(notify_alerts) == 1,
          f"c2's own write failure is recorded as a system alert naming c2, not silently swallowed ({alerts})")
    reported_companies_run2 = {e["company_id"] for e in report2}
    check("c1" in reported_companies_run2,
          f"c1 - whose own write succeeded in run 2 - is reported in THAT SAME run, instead of being silently "
          f"dropped just because A DIFFERENT company (c2) failed in the SAME notify() call (companies reported in "
          f"run 2: {reported_companies_run2}) - THIS IS THE FIX THIS TEST EXISTS FOR")
    check("c2" not in reported_companies_run2,
          f"c2 is correctly NOT reported in run 2 - its own write genuinely failed, so it has nothing yet "
          f"(companies reported in run 2: {reported_companies_run2})")

    # Run 3: the client is healthy again. c2 - whose write failed in run 2 -
    # must now get its alert for the SAME update c1 already got in run 2.
    # c1 must NOT be reported again (it was already reported, correctly, in
    # run 2 - this run has nothing new to tell it).
    report3 = run_once(fetch_sanral_with_addendum)
    reported_companies_run3 = {e["company_id"] for e in report3}
    check("c2" in reported_companies_run3,
          f"c2 - whose own write genuinely failed in run 2 - still gets its alert once the write succeeds "
          f"(companies reported in run 3: {reported_companies_run3})")
    check("c1" not in reported_companies_run3,
          f"c1 is correctly NOT reported again in run 3 - it was already reported in run 2 and nothing is new to "
          f"it since (companies reported in run 3: {reported_companies_run3})")


def main():
    print("watch_tender_updates.py - OCDS-vs-SANRAL failure-alerting symmetry")
    test_ocds_release_not_found_is_alerted()
    test_sanral_failure_still_alerted_unchanged()
    test_transient_day_fetch_failure_does_not_poison_other_pursued_tenders()
    test_one_companys_notification_failure_does_not_lose_another_companys_already_written_one()
    print()
    if FAILS:
        print(f"{len(FAILS)} FAILED:")
        for f in FAILS:
            print(f"  - {f}")
        sys.exit(1)
    print("ALL PASSED")


if __name__ == "__main__":
    main()
