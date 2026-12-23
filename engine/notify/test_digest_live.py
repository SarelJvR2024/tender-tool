"""
daily_digest.py --mode live: tender fit is scored per company, from each
company's own profile (engine/discovery/company_profiles.py), exactly as the
Discovery feed does - and every section of a person's digest is their own
company's (audit follow-up (e), Sarel 2026-10-17).

Before this, live mode scored nothing: it printed "live mode's national-feed
fetch needs a company profile per company" and left new_tenders /
submission_due empty, and its document-expiry / task / readiness sections
were every company's items in every person's digest.

Runs daily_digest.main() with --mode live and the Supabase env vars set, over
in-memory rows shaped like the real tables (companies, experience_items,
company_offices, company_members, people, tender_tasks, field_provenance):
  - watch_deadlines.supabase_request -> the in-memory PostgREST fake from
    engine/compliance/test_watch_deadlines_urgency.py;
  - company_profiles.RestClient -> an in-memory client over the same rows
    (the REAL all_company_profiles()/profile_from_company_rows() run on it,
    spied on to prove the path reaches them);
  - daily_digest.fetch_releases -> the two real sample tenders the fan-out
    test uses (TN051 security services, SCMU5 architectural PSP), their own
    PDFs read through assess_tender.fetch_pdf_text. Nothing else is faked.

No network, no Supabase - this is not a run against a live project (none
exists, System-Status gap 9).

    python3 engine/notify/test_digest_live.py
"""
import contextlib
import copy
import datetime
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "engine", "discovery"))
sys.path.insert(0, os.path.join(ROOT, "engine", "compliance"))
import daily_digest  # noqa: E402
REAL_FETCH_RELEASES = daily_digest.fetch_releases  # saved before the test below replaces it with a stub
import company_profiles  # noqa: E402
import watch_deadlines  # noqa: E402
import test_watch_deadlines_urgency as pgrest  # noqa: E402  (its in-memory fake_request)
import test_discovery_fanout as fanout  # noqa: E402  (the two real sample releases)

FAILS = []


def check(cond, msg):
    print(("  PASS " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


TODAY = datetime.date.today()


def D(n):
    return (TODAY + datetime.timedelta(days=n)).isoformat()


ROWS = {
    "companies": [
        {"id": "co-guard", "legal_name": "Digest Guarding CC", "bee_level": 1, "black_ownership_pct": 100,
         "cidb_grading": None, "registered_address": None, "is_test_company": False,
         "coid_letter_of_good_standing_expiry": D(20)},
        {"id": "co-arch", "legal_name": "Digest Architects Inc", "bee_level": 2, "black_ownership_pct": 51,
         "cidb_grading": "6GB", "registered_address": None, "is_test_company": False,
         "coid_letter_of_good_standing_expiry": D(10)},
        {"id": "co-test", "legal_name": "Digest Harness Test Co", "bee_level": None, "black_ownership_pct": None,
         "cidb_grading": None, "registered_address": None, "is_test_company": True},
    ],
    "experience_items": [
        {"id": "e1", "company_id": "co-guard", "disciplines": ["security_facilities"], "tagged_at": "2026-10-01"},
        {"id": "e2", "company_id": "co-arch", "disciplines": ["buildings", "professional_services"],
         "tagged_at": "2026-10-01"},
        {"id": "e3", "company_id": "co-test", "disciplines": ["security_facilities"], "tagged_at": "2026-10-01"},
    ],
    "company_offices": [
        {"company_id": "co-guard", "province": "Northern Cape", "office_kind": "head_office"},
        {"company_id": "co-arch", "province": "Eastern Cape", "office_kind": "head_office"},
    ],
    "company_members": [
        # daily_digest_opt_in (0073) - opt-in, not opt-out: every existing
        # fixture member below is explicitly opted IN so this file's other
        # assertions (about role/company content, unrelated to opt-in) keep
        # testing what they always tested. u-arch-not-opted-in (added below)
        # is the one row that proves the opposite - see the opt-in check
        # further down in main().
        {"user_id": "u-guard", "company_id": "co-guard", "tender_role": "full_cycle", "daily_digest_opt_in": True,
         "companies": {"legal_name": "Digest Guarding CC"}},
        {"user_id": "u-arch", "company_id": "co-arch", "tender_role": "full_cycle", "daily_digest_opt_in": True,
         "companies": {"legal_name": "Digest Architects Inc"}},
        {"user_id": "u-arch-viewer", "company_id": "co-arch", "tender_role": "viewer", "daily_digest_opt_in": True,
         "companies": {"legal_name": "Digest Architects Inc"}},
        # A member whose auth.users row has no e-mail (0048: named, never by id).
        {"user_id": "u-guard-noemail", "company_id": "co-guard", "tender_role": "validator", "daily_digest_opt_in": True,
         "companies": {"legal_name": "Digest Guarding CC"}},
        # Belongs to the architects company, same role as u-arch, but never
        # opted in (daily_digest_opt_in left at its real-world default,
        # false) - must get NO digest built at all, not just an unsent one.
        {"user_id": "u-arch-not-opted-in", "company_id": "co-arch", "tender_role": "full_cycle", "daily_digest_opt_in": False,
         "companies": {"legal_name": "Digest Architects Inc"}},
    ],
    # auth.users, as company_member_labels() (0033/0048) reads it for the
    # service role: user_id -> e-mail (coalesced to 'a team member').
    "_member_labels": [
        {"user_id": "u-guard", "label": "thandi@guarding.example"},
        {"user_id": "u-arch", "label": "pieter@architects.example"},
        {"user_id": "u-arch-viewer", "label": "lerato@architects.example"},
        {"user_id": "u-guard-noemail", "label": "a team member"},
        {"user_id": "u-arch-not-opted-in", "label": "not-opted-in@architects.example"},
    ],
    "people": [],
    "tender_tasks": [
        {"id": "t-guard", "company_id": "co-guard", "tender_id": "tn1", "description": "Site visit",
         "due_date": D(3), "status": "todo", "kind": None},
        {"id": "t-arch", "company_id": "co-arch", "tender_id": "tn1", "description": "Clarification",
         "due_date": D(4), "status": "todo", "kind": None},
    ],
    "tenders": [{"id": "tn1", "contract_no": "X1", "title": "Some tender", "closing_date": D(30), "status": "open"}],
    "tender_packs": [{"id": "pk-arch", "company_id": "co-arch", "tender_id": "tn1"}],
    "field_provenance": [{"id": "fp1", "tender_pack_id": "pk-arch", "field_key": "company.bee_level",
                          "status": "missing", "reason": "no certificate", "updated_at": "2026-10-17"}],
}


class MemClient:
    """company_profiles' client interface (.select(table, filters), .upsert)
    over ROWS - including the 0041 seen-store tables the digest now keeps in
    the database instead of state/seen_digest_readiness.json."""

    def select(self, table, filters=None, order=None, tie_breaker=None):
        rows = [dict(r) for r in ROWS.get(table, [])]
        for k, v in (filters or {}).items():
            rows = [r for r in rows if r.get(k) == v]
        return rows

    def upsert(self, table, rows, on_conflict):
        keys = on_conflict.split(",")
        store = ROWS.setdefault(table, [])
        for row in rows:
            hit = next((r for r in store if all(r.get(k) == row.get(k) for k in keys)), None)
            if hit:
                hit.update(row)
            else:
                store.append(dict(row))
        return rows

    def rpc(self, fn, args=None):
        assert fn == "company_member_labels", fn
        return [dict(r) for r in ROWS["_member_labels"]]


def main():
    pgrest.ROWS.clear()
    pgrest.ROWS.update(ROWS)
    watch_deadlines.supabase_request = pgrest.fake_request
    company_profiles.RestClient = lambda url, key: MemClient()

    calls = {"all_company_profiles": 0, "profile_from_company_rows": []}
    real_all, real_one = company_profiles.all_company_profiles, company_profiles.profile_from_company_rows

    def spy_all(client, include_test_companies=True):
        calls["all_company_profiles"] += 1
        return real_all(client, include_test_companies)

    def spy_one(client, company_id, company=None):
        calls["profile_from_company_rows"].append(company_id)
        return real_one(client, company_id, company)
    company_profiles.all_company_profiles = spy_all
    company_profiles.profile_from_company_rows = spy_one
    daily_digest.fetch_releases = lambda days=14, sources="all", with_documents=True: (
        [dict(r) for r in fanout.RELEASES], None)

    tmp = tempfile.mkdtemp()
    out_path = os.path.join(tmp, "digest.json")

    def run(*extra):
        sys.argv = ["daily_digest.py", "--mode", "live", "--out", out_path, *extra]
        os.environ["NEXT_PUBLIC_SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"] = "http://fake", "fake-key"
        daily_digest.main()
        return {d["person"]["name"]: d for d in json.load(open(out_path))}

    print("Live mode, every company scored from its own rows")
    digests = run()
    check(calls["all_company_profiles"] == 1, "live mode reaches company_profiles.all_company_profiles()")
    check(sorted(calls["profile_from_company_rows"]) == ["co-arch", "co-guard", "co-test"],
          f"each company's profile built from its own rows, test company included ({calls['profile_from_company_rows']})")

    tn051, scmu5 = (fanout.SAMPLES[k]["reference"] for k in ("dawid_kruiper_tn051", "ecdpwi_scmu5_0007"))
    check(sorted(digests) == sorted(["thandi@guarding.example", "pieter@architects.example", "lerato@architects.example",
                                      "a team member (no e-mail found)"]),
          f"every person named by e-mail (company_member_labels), none by user id ({sorted(digests)})")
    check(all(d["person"]["email"] == d["person"]["name"] for k, d in digests.items() if "@" in k)
          and digests["a team member (no e-mail found)"]["person"]["email"] is None,
          "person.email set from the label; a member with no e-mail has email null, not a user id")
    check(not any(u in json.dumps([d["person"] for d in digests.values()]) for u in ("u-guard", "u-arch")),
          "no raw user id anywhere in the digests' person blocks")
    check("not-opted-in@architects.example" not in digests,
          "opt-in gate (0073): a company_members row with daily_digest_opt_in=false gets no digest built at all, "
          "even though it's the same company/role as one that did")
    g, a, v = digests["thandi@guarding.example"], digests["pieter@architects.example"], digests["lerato@architects.example"]
    g_new = {r["contract_number"]: r["verdict"] for r in g["new_tenders"]}
    a_new = {r["contract_number"]: r["verdict"] for r in a["new_tenders"]}
    print(f"    guarding digest new_tenders:   {g_new}")
    print(f"    architects digest new_tenders: {a_new}")
    check(g_new == {tn051: "strong_fit"}, "guarding company's digest: the security tender, its own strong_fit only")
    check(a_new == {scmu5: "strong_fit"}, "architects' digest: the architectural tender, its own strong_fit only")
    check(all(r.get("score_outlook") and r.get("reasons") for r in g["new_tenders"] + a["new_tenders"]),
          "each new-tender item carries that company's own reasons and score outlook")
    g_out = json.dumps(g["new_tenders"][0]["score_outlook"], sort_keys=True)
    a_out = json.dumps(a["new_tenders"][0]["score_outlook"], sort_keys=True)
    check(g_out != a_out, "score outlooks differ per company")
    check(v["new_tenders"] == {"count": 1, "closest_closing_date": "2099-01-01T11:00:00Z"},
          f"architects' viewer: a count of the architects' own matches ({v['new_tenders']})")
    check(g["submission_due"] == [] and a["submission_due"] == [],
          "submission_due: computed from the company's own verdicts (the samples close in 2099, so none due)")

    g_docs = [(i["company_id"], i["field"]) for i in g["document_expiry"]]
    a_docs = [(i["company_id"], i["field"]) for i in a["document_expiry"]]
    check(g_docs == [("co-guard", "coid_letter_of_good_standing_expiry")],
          f"document expiry: guarding digest has only its own COID ({g_docs})")
    check(a_docs == [("co-arch", "coid_letter_of_good_standing_expiry")],
          f"document expiry: architects' digest has only its own COID ({a_docs})")
    check(len(g["tender_tasks"]) == 1 and all(t["company_id"] == "co-guard" for t in g["tender_tasks"]),
          "tender tasks: only the guarding company's own")
    check(all(t["company_id"] == "co-arch" for t in a["tender_tasks"]) and len(a["tender_tasks"]) == 1,
          "tender tasks: only the architects' own")
    check(g["readiness_changes"] == [] and [c["field_key"] for c in a["readiness_changes"]] == ["company.bee_level"],
          "readiness changes: the architects' pack change goes to the architects only")

    print("Seen stores in the database (0041), not a local file")
    dl = ROWS.get("deadline_reminders_seen", [])
    rd = ROWS.get("digest_readiness_seen", [])
    check(sorted((r["company_id"], r["kind"]) for r in dl) ==
          [("co-arch", "document"), ("co-arch", "task"), ("co-guard", "document"), ("co-guard", "task")]
          and all(r["consumer"] == "daily_digest" for r in dl),
          f"deadline items reported -> deadline_reminders_seen rows, per company, consumer daily_digest ({len(dl)})")
    check([(r["company_id"], r["field_provenance_id"], r["status"]) for r in rd] == [("co-arch", "fp1", "missing")],
          f"readiness status -> digest_readiness_seen, under the pack's company ({rd})")
    check(not os.listdir(tmp) or os.listdir(tmp) == ["digest.json"], "no local seen file written")

    print("Live mode with --exclude-test-companies (second run: seen stores read back from the database)")
    calls["profile_from_company_rows"].clear()
    digests2 = run("--exclude-test-companies")
    check(sorted(calls["profile_from_company_rows"]) == ["co-arch", "co-guard"],
          "--exclude-test-companies: the test company isn't scored")
    check(all(d["document_expiry"] == [] and d["tender_tasks"] == [] and d["readiness_changes"] == []
              for d in (digests2["thandi@guarding.example"], digests2["pieter@architects.example"])),
          "second run: nothing reported again (COIDs, tasks, readiness change all seen)")
    ROWS["field_provenance"][0]["status"] = "confirmed"
    digests3 = run()
    check([(c["previous_status"], c["status"]) for c in digests3["pieter@architects.example"]["readiness_changes"]] == [("missing", "confirmed")]
          and [r["status"] for r in ROWS["digest_readiness_seen"]] == ["confirmed"],
          "a status change is reported once (missing -> confirmed) and the stored status updated")

    print("--no-fetch-documents actually reaches gov_sources (QA-Edge-Case-Findings.md, nineteenth run)")
    # Before this fix, --no-fetch-documents's own help text promised "much
    # faster, useful for a quick local run", but fetch_releases() never
    # passed it on to gov_sources.releases_for_watch() - every source's own
    # slow per-release document/detail-page read (SANRAL's ~85 detail pages
    # at 1s apart, Eskom/Transnet's per-tender document lists) still ran in
    # full regardless of the flag. Captures what releases_for_watch() is
    # actually called with, rather than trusting the call looks right.
    real_releases_for_watch = daily_digest.gov_sources.releases_for_watch
    seen_with_documents = {}

    def spy_releases_for_watch(sources, with_documents=True, **kw):
        seen_with_documents["value"] = with_documents
        return [], {"sources": {}, "errors": {}}
    daily_digest.gov_sources.releases_for_watch = spy_releases_for_watch
    try:
        REAL_FETCH_RELEASES(days=14, sources="all", with_documents=False)
        check(seen_with_documents.get("value") is False,
              f"with_documents=False reaches gov_sources.releases_for_watch (saw {seen_with_documents.get('value')!r})")
        seen_with_documents.clear()
        REAL_FETCH_RELEASES(days=14, sources="all", with_documents=True)
        check(seen_with_documents.get("value") is True,
              f"with_documents=True (the default, --no-fetch-documents not set) also reaches it (saw {seen_with_documents.get('value')!r})")
    finally:
        daily_digest.gov_sources.releases_for_watch = real_releases_for_watch

    print("a broken listing-changes tracker is alerted, not just printed (Finding 34)")
    # Of the digest's 3 structurally identical "track something extra, a
    # failure must not cost anyone the rest of their digest" try/excepts
    # (tender updates, re-assessed tenders, listing changes), the first two
    # call system_alerts.record() on failure; listing changes only printed a
    # WARNING to stdout - invisible on an unattended scheduled run, the
    # exact silent-degradation this project's alerting exists to prevent.
    real_fetch_releases, real_run = daily_digest.fetch_releases, daily_digest.tender_changes.run
    real_record = daily_digest.system_alerts.record
    recorded = []
    daily_digest.system_alerts.record = lambda *a, **kw: recorded.append((a, kw))
    daily_digest.fetch_releases = lambda days=14, sources="all", with_documents=True: (
        [dict(r) for r in fanout.RELEASES], {"sources": {}, "errors": {}})  # non-None gov_res, so the tracker runs

    def broken_run(gov_res, store):
        raise RuntimeError("listing-changes store unreachable (simulated)")
    daily_digest.tender_changes.run = broken_run
    try:
        run()
        check(any(c[0][0] == "digest" and "listing changes" in c[0][1] for c in recorded),
              f"a broken listing-changes tracker calls system_alerts.record, not just a print ({recorded})")
    finally:
        daily_digest.fetch_releases = real_fetch_releases
        daily_digest.tender_changes.run = real_run
        daily_digest.system_alerts.record = real_record

    print("a roster entry whose own digest build crashes is alerted with its company_id, not just its own alert "
          "(standing review, 2026-11-07 - re-verification of Finding 192's own 'all 6 bridges swept' claim: this "
          "file's own per-roster-entry alert wasn't one of the 6 bridges Finding 192 covered, but is the exact "
          "same bug class - p['company_id'] was already read two lines above this alert's own try block)")
    real_build = daily_digest.build_digest_for_person
    real_record = daily_digest.system_alerts.record
    recorded = []
    daily_digest.system_alerts.record = lambda *a, **kw: recorded.append((a, kw))

    def broken_build(person, signals):
        if person.get("email") == "thandi@guarding.example":  # u-guard's own label
            raise RuntimeError("simulated bad roster entry")
        return real_build(person, signals)
    daily_digest.build_digest_for_person = broken_build
    try:
        digests = run()
        alert = next((kw for a, kw in recorded if a[0] == "digest" and "roster entry" in a[1]), None)
        check(alert is not None, f"the crashed roster entry gets its own alert ({recorded})")
        if alert is not None:
            check(alert.get("context", {}).get("company_id") == "co-guard",
                  f"...carrying that person's own company_id ({alert})")
        check("pieter@architects.example" in digests,
              "the OTHER roster entries' digests still built normally, not cost by this one's crash")
    finally:
        daily_digest.build_digest_for_person = real_build
        daily_digest.system_alerts.record = real_record

    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


def test_submission_due_signals_survives_a_non_string_closing_date():
    """submission_due_signals() reads closing_date[:10] directly - a value
    that isn't a string at all (confirmed reachable: an OCDS release field
    read from real external JSON, same class of risk watch_deadlines.
    days_until() already guards against) raised TypeError, not the
    ValueError its own try/except caught, which would have silently dropped
    that ONE roster entry's whole digest for the day (main()'s own per-entry
    isolation catches it one level up, but with no hint it was this field).
    Found 2026-11-02 (notify rotation)."""
    alerts = []
    real_record = daily_digest.system_alerts.record
    daily_digest.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        out = daily_digest.submission_due_signals([{"verdict": "strong_fit", "closing_date": 20261115}])
    finally:
        daily_digest.system_alerts.record = real_record
    check(out == [], f"a non-string closing_date is skipped, not crashed on ({out})")
    check(any(a[0][0] == "digest" and "not a string" in a[0][1] for a in alerts),
          f"...and it's reported as its own warning alert, not silently dropped ({alerts})")

    today = datetime.datetime.now(watch_deadlines.SAST).date()
    good_close = (today + datetime.timedelta(days=5)).isoformat()
    out2 = daily_digest.submission_due_signals([{"verdict": "strong_fit", "closing_date": good_close}])
    check(len(out2) == 1 and out2[0]["days_left"] == 5,
          f"a real string closing_date is completely unaffected by the new guard ({out2})")

    out3 = daily_digest.submission_due_signals([{"verdict": "strong_fit", "closing_date": "not-a-real-date"}])
    check(out3 == [], f"a malformed-but-string closing_date is still handled by the existing ValueError path ({out3})")


def test_submission_due_signals_uses_sast_calendar_day_not_a_naive_utc_slice():
    """Finding 290 (2026-11-09, standing solution-architect review, blast-radius
    follow-up on Finding 289): submission_due_signals() used to derive a
    release's own closing day with `datetime.date.fromisoformat(closing[:10])`
    - a naive truncation of the raw closing_date STRING that silently assumed
    its first 10 characters were already the true SAST calendar day. Real
    tenders.closing_date/discovered_opportunities.closing_date values come
    back from PostgREST in UTC (every closing_date fixture in this repo uses
    this shape, e.g. test_discovery_fanout.py's "2099-01-01T11:00:00Z"), so
    for any closing time whose UTC time-of-day falls in [22:00, 23:59:59] -
    SAST 00:00-01:59 the FOLLOWING day - the naive slice read the wrong,
    EARLIER UTC calendar day instead of the true, later SAST one. This is
    not a rare shape: app/lib/dates.ts's own formatClosingDateTime() docstring
    confirms a source that gives no real closing time at all is defaulted to
    SAST midnight by parse_sast() as a generic "unknown" marker - stored as
    exactly "...T22:00:00Z", squarely inside the broken window - so this hit
    every tender with an unspecified closing time, not just a theoretical
    corner case. Fixed by reusing the same shared, already-correct
    tender_updates.to_date() this engine already uses elsewhere for exactly
    this conversion (watch_tender_updates.active_pursuits()), rather than a
    second, independent (and wrong) one here."""
    today = datetime.datetime.now(watch_deadlines.SAST).date()
    # A closing instant at 23:00 UTC, two calendar days from now (UTC) - which
    # is 01:00 SAST, THREE calendar days from "today" in true SAST terms: the
    # naive [:10] slice reads the UTC day (today + 2), the correct SAST
    # conversion reads today + 3.
    utc_day = today + datetime.timedelta(days=2)
    closing_date = f"{utc_day.isoformat()}T23:00:00+00:00"
    out = daily_digest.submission_due_signals([{"verdict": "strong_fit", "closing_date": closing_date}])
    check(len(out) == 1, f"the release is still reported as closing soon ({out})")
    if out:
        check(out[0]["days_left"] == 3,
              f"days_left is the true SAST calendar-day count (3), not the naive UTC-slice count (2) ({out[0]})")


def test_orphaned_field_provenance_owner_not_silently_dropped():
    """field_provenance.tender_pack_id is NOT NULL and cascades from
    tender_packs, so in normal operation it always resolves - the one way
    it doesn't is the narrow window find_readiness_changes() leaves between
    its own two Supabase reads (field_provenance, then tender_packs): a
    tender_pack deleted in between means owners[prov::<id>] comes back
    None. QA pass, 2026-10-29: save_readiness_seen_db() used to drop that
    key with zero trace - no print, no alert, nothing - unlike
    watch_deadlines.save_seen_db()'s own message for the identical shape of
    problem (a seen entry nobody can attribute to a company)."""
    print("\nfind_readiness_changes()/save_readiness_seen_db(): an orphaned field_provenance "
          "row (its pack gone before the second read) is not silently lost with no trace")
    pgrest.ROWS.clear()
    pgrest.ROWS.update({
        "field_provenance": [{"id": "fp-orphan", "tender_pack_id": "pk-deleted-mid-run", "field_key": "x.y",
                              "status": "missing", "reason": "r", "updated_at": "2026-10-29"}],
        "tender_packs": [],  # the pack fp-orphan references no longer resolves
    })
    watch_deadlines.supabase_request = pgrest.fake_request

    seen, owners = {}, {}
    today = datetime.date(2026, 10, 29)
    changes = daily_digest.find_readiness_changes("u", "k", seen, today, owners)
    check(len(changes) == 1 and changes[0]["company_id"] is None,
          f"the orphaned row still surfaces as a change, but with no company to deliver it to ({changes})")
    check(owners.get("prov::fp-orphan") is None, f"its owner is recorded as unknown, not guessed ({owners})")

    recorded_upserts = []

    class RecordingClient:
        def upsert(self, table, rows, on_conflict):
            recorded_upserts.append((table, rows))
            return rows

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        written = daily_digest.save_readiness_seen_db(RecordingClient(), seen, {}, owners)
    out = buf.getvalue()
    check(written == 0 and not recorded_upserts, "the ownerless row is not written to digest_readiness_seen")
    check("fp-orphan" in out and "has no company" in out and "not stored" in out,
          f"...and that skip is now visible in the run's own output, not silent ({out!r})")


def test_document_expiry_signals_includes_documents_lapsing_before_a_tenders_closing():
    """Finding 132 (2026-11-05): watch_deadlines.find_documents_lapsing_before_closing()
    was built, tested (test_watch_deadlines_urgency.py) and even wired into
    watch_deadlines.py's own --out report, but daily_digest.py's live mode -
    the thing that actually reaches a real company's inbox via
    send_digest_emails.py - never called it at all. A company could have a
    document inside the normal 60-day "fine for now" window that will
    genuinely have expired by a tender's own closing date, and the one
    automated channel meant to warn them of exactly that never did."""
    print("\ndocument_expiry_signals(): a document outside the normal lead window but before a pursued tender's closing date is included")
    pgrest.ROWS.clear()
    today = datetime.date(2026, 11, 5)
    d = lambda n: (today + datetime.timedelta(days=n)).isoformat()  # noqa: E731
    pgrest.ROWS.update({
        "companies": [{"id": "co-lapse", "legal_name": "Lapsing Test Co",
                       "sars_tcs_pin_expiry": d(90)}],  # outside the 60-day window...
        "tender_packs": [{"company_id": "co-lapse", "tender_id": "t-lapse"}],
        "tenders": [{"id": "t-lapse", "contract_no": "L.001-2026", "title": "closes in 100 days",
                    "closing_date": d(100) + "T10:00:00+00:00", "status": "open"}],  # ...but before this closes
    })
    watch_deadlines.supabase_request = pgrest.fake_request

    seen = {}
    items = daily_digest.document_expiry_signals("u", "k", seen, today, watch_deadlines.DEFAULT_DOC_LEAD_DAYS)
    before = [i for i in items if i.get("status") == "lapses_before_closing"]
    check(len(before) == 1, f"the lapses-before-closing item reaches document_expiry_signals(), got {items}")
    if before:
        check(before[0]["company_id"] == "co-lapse" and before[0]["tender_id"] == "t-lapse",
              f"it names the right company and tender ({before[0]})")
        check(before[0]["tender_label"] == "L.001-2026", f"it carries the tender's own label ({before[0]})")

    # A second call with the same `seen` dict (same day) must report nothing
    # new - this function must not bypass the seen-store's own de-dup.
    items2 = daily_digest.document_expiry_signals("u", "k", seen, today, watch_deadlines.DEFAULT_DOC_LEAD_DAYS)
    check(items2 == [], f"a second run the same day reports nothing new (already seen), got {items2}")


def test_seen_store_write_failure_does_not_crash_the_whole_run():
    """Finding 625 (compliance/reminders rotation, lap 42): main()'s own
    `if mode == "live":` block used to call watch_deadlines.save_seen_db()
    and save_readiness_seen_db() with no try/except at all, sitting between
    every signal this run had already computed (document_expiry, tender_
    tasks, readiness_changes, tender_updates, reassessed, listing_changes -
    every one of which already has its own "a failure must not cost anyone
    the rest of their digest" isolation a few lines above this call site)
    and the per-person digest loop right after it. A transient Supabase
    write failure on EITHER seen table - a timeout, a dropped connection, a
    5xx - raised straight out of main() uncaught: the digests loop never
    ran, --out was never written, and EVERY roster entry on the WHOLE
    platform lost its digest for the day.

    Lap 41 (PR #566) flagged this exact call site but judged a crash here
    "low severity... a harmless duplicate re-report" - true only of what the
    seen-store write itself would have recorded (an item simply gets
    reported again tomorrow), not of the real consequence of leaving the
    call unguarded, which is a same-day, whole-platform outage of the daily
    digest, not a duplicate report next run. Confirmed live: before this
    fix, a save_seen_db() failure propagated out of daily_digest.main()
    uncaught and no digest.json was ever written, for a roster that would
    otherwise have had a complete, already-computed digest."""
    print("\na transient seen-store write failure does not cost anyone their digest (Finding 625)")

    def fresh_rows():
        # A real document-expiry item (COID inside the lead window, never
        # seen before) AND a real readiness change (field_provenance row
        # with a "missing" status, never seen before), so BOTH
        # save_seen_db() and save_readiness_seen_db() actually have a row to
        # write this run - otherwise either one returns 0 without ever
        # calling client.upsert() at all, and that half of this test would
        # pass "no crash" for a reason that has nothing to do with the fix
        # (nothing to write in the first place).
        return {
            "companies": [{"id": "co-seenfail", "legal_name": "Seen Failure Co", "bee_level": 1,
                           "black_ownership_pct": 100, "cidb_grading": None, "registered_address": None,
                           "is_test_company": False, "coid_letter_of_good_standing_expiry": D(20)}],
            "experience_items": [{"id": "e-seenfail", "company_id": "co-seenfail",
                                  "disciplines": ["security_facilities"], "tagged_at": "2026-10-01"}],
            "company_offices": [],
            "company_members": [{"user_id": "u-seenfail", "company_id": "co-seenfail", "tender_role": "full_cycle",
                                 "daily_digest_opt_in": True, "companies": {"legal_name": "Seen Failure Co"}}],
            "_member_labels": [{"user_id": "u-seenfail", "label": "nomsa@seenfail.example"}],
            "people": [],
            "tender_tasks": [],
            "tenders": [{"id": "tn-seenfail", "contract_no": "SF1", "title": "Some tender",
                        "closing_date": D(30), "status": "open"}],
            "tender_packs": [{"id": "pk-seenfail", "company_id": "co-seenfail", "tender_id": "tn-seenfail"}],
            "field_provenance": [{"id": "fp-seenfail", "tender_pack_id": "pk-seenfail",
                                  "field_key": "company.bee_level", "status": "missing",
                                  "reason": "no certificate", "updated_at": "2026-10-17"}],
        }

    class FailingSeenClient(MemClient):
        def __init__(self, fail_table):
            self.fail_table = fail_table

        def upsert(self, table, rows, on_conflict):
            if table == self.fail_table:
                raise RuntimeError(f"simulated transient Supabase failure writing {table}")
            return super().upsert(table, rows, on_conflict)

    daily_digest.fetch_releases = lambda days=14, sources="all", with_documents=True: ([], None)
    watch_deadlines.supabase_request = pgrest.fake_request

    # Snapshot the module's own big fixture before clobbering it below - it's
    # the input main() (the sibling test function) needs for the rest of this
    # file's own run, and nothing else in this file resets it afterwards.
    original_rows = copy.deepcopy(ROWS)
    try:
        for fail_table in (watch_deadlines.SEEN_TABLE, daily_digest.READINESS_TABLE):
            # Two parallel data sources back this CLI run: watch_deadlines.
            # supabase_request (-> pgrest.ROWS) for the compliance/task/
            # readiness reads, company_profiles.RestClient (-> MemClient,
            # this module's own top-level ROWS) for the Discovery scoring
            # side. Reset BOTH from the same fresh fixture each iteration -
            # same discipline as main()'s own `pgrest.ROWS.update(ROWS)` -
            # so a change this run writes in iteration 1 (e.g. the readiness
            # row, successfully written since only SEEN_TABLE failed that
            # time) can't make iteration 2 see nothing left to report.
            ROWS.clear()
            ROWS.update(fresh_rows())
            pgrest.ROWS.clear()
            pgrest.ROWS.update(ROWS)

            company_profiles.RestClient = lambda url, key, _t=fail_table: FailingSeenClient(_t)
            recorded = []
            real_record = daily_digest.system_alerts.record
            daily_digest.system_alerts.record = lambda *a, **kw: recorded.append((a, kw))
            tmp = tempfile.mkdtemp()
            out_path = os.path.join(tmp, "digest.json")
            sys.argv = ["daily_digest.py", "--mode", "live", "--out", out_path]
            os.environ["NEXT_PUBLIC_SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"] = "http://fake", "fake-key"
            try:
                digests = daily_digest.main()
            except Exception as e:
                check(False, f"a {fail_table} write failure must not crash main() ({type(e).__name__}: {e})")
                continue
            finally:
                daily_digest.system_alerts.record = real_record
            check(len(digests) == 1 and digests[0]["person"]["email"] == "nomsa@seenfail.example",
                  f"the roster entry's digest is still built despite the {fail_table} write failing ({digests})")
            check(os.path.exists(out_path), f"--out is still written despite the {fail_table} write failing")
            check(any(fail_table in a[1] for a, kw in recorded),
                  f"the {fail_table} failure is reported as its own alert, not swallowed silently ({recorded})")
    finally:
        ROWS.clear()
        ROWS.update(original_rows)


if __name__ == "__main__":
    test_submission_due_signals_survives_a_non_string_closing_date()
    test_submission_due_signals_uses_sast_calendar_day_not_a_naive_utc_slice()
    test_orphaned_field_provenance_owner_not_silently_dropped()
    test_document_expiry_signals_includes_documents_lapsing_before_a_tenders_closing()
    test_seen_store_write_failure_does_not_crash_the_whole_run()
    main()
