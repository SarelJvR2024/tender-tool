"""
Dedicated tests for tender_changes.py's own logic, beyond what test_gov_sources.py's
test_changes() already covers (parsing real portal/Eskom/Transnet rows into releases,
first-sighting document detection, closing/briefing moves, cancellations, re-advertisements,
re-listings, bidders lists - see that file). This file exists specifically to close a gap
flagged repeatedly across several standing QA/robustness review passes (eleventh through
twenty-third runs, docs/specs/QA-Edge-Case-Findings.md): tender_changes.py had no dedicated
test file of its own.

Focus here: _event()'s dedupe_key construction - the mechanism that is supposed to make
"a re-run never records the same change twice" (the module's own docstring) without ever
silently dropping a GENUINELY new change. Finding (2026-10-19, twenty-fifth run): a
closing/briefing/title date that revisits an earlier value (extended, reverted, extended
again - three separate, real events) used to collapse the third occurrence into the
first's dedupe_key and silently drop it, because the key was built from the new value
alone with no notion of time. Fixed by bucketing the fallback key by the day the change
was detected - this still dedupes a same-day retry (the actual scenario the mechanism
exists for: two runs racing against the same stale, not-yet-persisted snapshot) without
collapsing two genuinely separate occurrences of the same value that are days or weeks
apart, which is how real tender extensions/reversions are spaced in practice.

Usage: python3 engine/discovery/test_tender_changes.py
"""
import datetime as real_datetime
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "alerts"))
import tender_changes as tc  # noqa: E402
import source_http as sh  # noqa: E402
import system_alerts  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def _release(closing_date=None, title="Road resurfacing", briefing_date=None,
             ocid="ocds-test-0001", contract_number="X.001-001-2026/1F"):
    return sh.release(
        ocid=ocid, contract_number=contract_number, title=title,
        buyer="Test Department", documents=[], source="etenders_portal", source_id="1",
        source_url="https://portal/1", status="advertised", closing_date=closing_date,
        briefing={"date": briefing_date} if briefing_date else None,
    )


class _FrozenDay(real_datetime.datetime):
    """Lets a test pin tender_changes.py's own `datetime.datetime.now(sh.SAST)` calls to
    a specific day, so a sequence of detect()/save() runs can simulate real elapsed time
    (days or weeks apart) without actually waiting."""
    _now = None

    @classmethod
    def now(cls, tz=None):
        return cls._now if tz is None else cls._now.astimezone(tz)


def _run_on(store, day, release):
    """One detect()+save() cycle for `release`, as if it happened on 2026-10-<day>."""
    return _run_at(store, day, 9, release)


def _run_at(store, day, hour, release):
    """Same as _run_on, but at a specific hour on 2026-10-<day> - lets a test place two
    runs within the same calendar day (distinct hours) or the same minute (same hour)."""
    real_dt = tc.datetime.datetime
    tc.datetime.datetime = _FrozenDay
    _FrozenDay._now = real_datetime.datetime(2026, 10, day, hour, 0, tzinfo=sh.SAST)
    try:
        snaps = store.load_snapshots([release["ocid"] or release["source"]])
        events, new_snaps = tc.detect([release], snaps)
        return store.save(new_snaps, events)
    finally:
        tc.datetime.datetime = real_dt


def test_oscillating_closing_date_every_occurrence_reported():
    print("a closing date extended, reverted, then extended again to the SAME value - "
          "every occurrence must be reported, not just the first")
    tmp = tempfile.mkdtemp()
    try:
        store = tc.LocalStore(os.path.join(tmp, "snaps.json"), os.path.join(tmp, "changes.json"))
        A, B = "2026-11-01T12:00:00+02:00", "2026-11-15T12:00:00+02:00"

        new1 = _run_on(store, 1, _release(closing_date=A))
        check("day 1: first sighting reports nothing yet (no prior snapshot to diff against)",
              new1 == [])

        new2 = _run_on(store, 5, _release(closing_date=B))
        check("day 5: A->B extension reported", len(new2) == 1 and new2[0]["change_type"] == "closing_date_changed"
              and new2[0]["new_value"] == B)

        new3 = _run_on(store, 10, _release(closing_date=A))
        check("day 10: B->A reversion reported", len(new3) == 1 and new3[0]["new_value"] == A)

        new4 = _run_on(store, 15, _release(closing_date=B))
        check("day 15: A->B again (the SAME new value as day 5, weeks later) is still reported, "
              "not silently dropped as 'already recorded'",
              len(new4) == 1 and new4[0]["new_value"] == B)
    finally:
        shutil.rmtree(tmp)


def test_same_day_retry_still_deduplicates():
    print("two detect()/save() calls on the same day against the same stale snapshot "
          "(the real scenario the dedupe mechanism exists for) still count as one change")
    tmp = tempfile.mkdtemp()
    try:
        store = tc.LocalStore(os.path.join(tmp, "snaps.json"), os.path.join(tmp, "changes.json"))
        _run_on(store, 1, _release(closing_date="2026-11-01T12:00:00+02:00"))
        new_first = _run_on(store, 5, _release(closing_date="2026-11-20T12:00:00+02:00"))
        check("first call on day 5 reports the change", len(new_first) == 1)
        # A second, identical call the SAME day against the snapshot the first call just
        # persisted: nothing changed any more (prev == now), so no event at all - the
        # structural guarantee this whole mechanism relies on (snapshot already advanced).
        new_second = _run_on(store, 5, _release(closing_date="2026-11-20T12:00:00+02:00"))
        check("a second call the same day, after the snapshot already advanced, reports nothing",
              new_second == [])
    finally:
        shutil.rmtree(tmp)


def test_different_listings_never_collide_on_dedupe_key():
    print("two different tenders changing to the same new closing date on the same day "
          "are two separate events, never merged into one")
    tmp = tempfile.mkdtemp()
    try:
        store = tc.LocalStore(os.path.join(tmp, "snaps.json"), os.path.join(tmp, "changes.json"))
        same_new_date = "2026-11-20T12:00:00+02:00"
        _run_on(store, 1, _release(ocid="ocds-aaa", closing_date="2026-11-01T12:00:00+02:00"))
        _run_on(store, 1, _release(ocid="ocds-bbb", contract_number="Y.002-002-2026/1F", closing_date="2026-11-02T12:00:00+02:00"))
        snaps = store.load_snapshots(["ocds-aaa", "ocds-bbb"])
        events, new_snaps = tc.detect([
            _release(ocid="ocds-aaa", closing_date=same_new_date),
            _release(ocid="ocds-bbb", contract_number="Y.002-002-2026/1F", closing_date=same_new_date),
        ], snaps)
        _FrozenDay._now = real_datetime.datetime(2026, 10, 5, 9, 0, tzinfo=sh.SAST)
        real_dt = tc.datetime.datetime
        tc.datetime.datetime = _FrozenDay
        try:
            new = store.save(new_snaps, events)
        finally:
            tc.datetime.datetime = real_dt
        check("both tenders' changes are reported, not deduplicated against each other",
              len(new) == 2 and {e["ocid"] for e in new} == {"ocds-aaa", "ocds-bbb"})
    finally:
        shutil.rmtree(tmp)


def test_disagreement_dedupe_also_time_bucketed():
    print("a cross-source closing-date disagreement that recurs on a later date is "
          "reported again too, same fix as closing_date_changed")
    tmp = tempfile.mkdtemp()
    try:
        store = tc.LocalStore(os.path.join(tmp, "snaps.json"), os.path.join(tmp, "changes.json"))

        def with_disagreement(value, base_value):
            r = _release(closing_date=value)
            r["source_disagreements"] = [{"field": "closing_date", "source": "sanral", "value": value,
                                          "base_source": "etenders_portal", "base_value": base_value}]
            return r

        new1 = _run_on(store, 1, with_disagreement("2026-11-20T12:00:00+02:00", "2026-11-01T12:00:00+02:00"))
        check("day 1: disagreement reported", len(new1) == 1 and new1[0]["change_type"] == "sources_disagree")
        new2 = _run_on(store, 20, with_disagreement("2026-11-20T12:00:00+02:00", "2026-11-01T12:00:00+02:00"))
        check("day 20: the SAME disagreement recurring weeks later is reported again, not dropped",
              len(new2) == 1 and new2[0]["change_type"] == "sources_disagree")
    finally:
        shutil.rmtree(tmp)


def test_same_day_multiple_real_oscillations_all_reported():
    print("a closing date flipping A->B->A->B three real times within ONE calendar day "
          "(not just weeks apart) - every occurrence still reported, not just the first two "
          "(standing QA review, twenty-seventh run: day-level bucketing alone still collided "
          "on this narrower, same-day version of the original bug)")
    tmp = tempfile.mkdtemp()
    try:
        store = tc.LocalStore(os.path.join(tmp, "snaps.json"), os.path.join(tmp, "changes.json"))
        A, B = "2026-11-01T12:00:00+02:00", "2026-11-15T12:00:00+02:00"
        new0 = _run_at(store, 5, 8, _release(closing_date=A))
        check("hour 8: first sighting reports nothing yet", new0 == [])
        new1 = _run_at(store, 5, 9, _release(closing_date=B))
        check("hour 9: A->B reported", len(new1) == 1 and new1[0]["new_value"] == B)
        new2 = _run_at(store, 5, 10, _release(closing_date=A))
        check("hour 10: B->A reported", len(new2) == 1 and new2[0]["new_value"] == A)
        new3 = _run_at(store, 5, 11, _release(closing_date=B))
        check("hour 11: A->B again, same day as hour 9's identical new_value - still reported, "
              "not silently dropped", len(new3) == 1 and new3[0]["new_value"] == B)
    finally:
        shutil.rmtree(tmp)


def test_cancelled_tab_fetch_failure_alerts_sarel():
    print("standing review, 2026-11-07t: run()'s own live read of the eTenders portal's "
          "Cancelled tab (the ONLY source cancellations/re-advertisement-vs-cancelled matches "
          "come from - the OCDS feed can't show a cancellation at all, this module's own "
          "docstring) failing used to only log() a local WARNING and fall back to cancelled=[] "
          "- the dominant bug class this review tracks, one call further in than usual: nothing "
          "here ever raised, so neither of run()'s own two real callers (watch_new_tenders.py's "
          "daily fan-out, daily_digest.py) ever saw an exception to alert on themselves")
    import etenders_portal
    real_fetch = etenders_portal.fetch_releases

    def broken_fetch(*a, **k):
        raise RuntimeError("portal timed out")

    etenders_portal.fetch_releases = broken_fetch
    alerts = []
    system_alerts.set_sink(lambda payload: alerts.append(payload))
    tmp = tempfile.mkdtemp()
    try:
        store = tc.LocalStore(os.path.join(tmp, "snaps.json"), os.path.join(tmp, "changes.json"))
        res = {"releases": [_release()]}  # no 'cancelled' key -> run() must fetch it live
        new, events, had = tc.run(res, store)
        check("run() does not raise - new-tender scoring/the digest must continue even when "
              "the Cancelled tab is down", isinstance(new, list))
        check("the fetch failure is recorded as a system alert, not just a local print()",
              len(alerts) == 1, f"{len(alerts)} alert(s): {alerts}")
        if alerts:
            check("severity is 'error' (every other change type was still checked - this is a "
                  "real, run-wide capability loss, not a per-listing warning)",
                  alerts[0]["p_severity"] == "error", alerts[0]["p_severity"])
            check("alert names the real exception", "portal timed out" in alerts[0]["p_message"])
            check("alert explains what silently went undetected", "cancellation" in alerts[0]["p_message"].lower())
    finally:
        etenders_portal.fetch_releases = real_fetch
        system_alerts.set_sink(None)
        shutil.rmtree(tmp)


def test_readvertisement_duplicate_title_picks_most_recent_cancellation():
    print("two DIFFERENT cancelled tenders from the same buyer sharing the same generic "
          "title (a real, recurring-procurement pattern) - a fresh listing must match the "
          "MOST RECENT cancellation, not whichever one an implementation-detail dict-overwrite "
          "happened to keep")
    title = "Appointment of a service provider for cleaning services"
    buyer = "City of X"

    def cancelled_release(ocid, contract, cancelled_at, reason):
        r = _release(title=title, ocid=ocid, contract_number=contract)
        r["buyer"] = buyer
        r["cancellation"] = {"cancelled_at": cancelled_at, "reason": reason}
        return r

    older = cancelled_release("ocds-old-1", "OLD-001", "2026-10-01T10:00:00+02:00", "old reason")
    newer = cancelled_release("ocds-new-1", "NEW-002", "2026-11-05T10:00:00+02:00", "new reason")
    # cancelled_rels arrives "newest first" in real life (etenders_portal.fetch_releases()'s
    # own documented order) - pass it in that same order so this test exercises the real
    # input shape, not a shape that happens to dodge the bug.
    cancelled_rels = [newer, older]

    fresh = _release(title=title, ocid="ocds-fresh-1", contract_number="FRESH-003")
    fresh["buyer"] = buyer

    out = tc.readvertisements([fresh], cancelled_rels)
    check("exactly one readvertised event", len(out) == 1, out)
    if out:
        check("matched to the MORE RECENT cancellation (NEW-002), not the older one (OLD-001)",
              out[0]["old_value"]["contract_number"] == "NEW-002", out[0]["old_value"])
        check("summary carries the matched cancellation's own reason",
              "new reason" in out[0]["summary"], out[0]["summary"])

    # The genuinely-same-tender case (one cancellation, one readvertisement) must still work
    # unaffected by the grouping-into-a-list change.
    single = tc.readvertisements([fresh], [older])
    check("single matching cancellation still matches (no regression from list-grouping)",
          len(single) == 1 and single[0]["old_value"]["contract_number"] == "OLD-001", single)


def test_eskom_notice_matches_the_live_relisting_not_an_arbitrary_duplicate():
    print("Finding 329: the SAME buyer reference can legitimately appear twice in `releases` "
          "- relistings() (this same module) exists specifically because a buyer can list the "
          "same bid number again under a new ocid with a later closing date, both still "
          "'Published'. eskom_notices() reads that exact same `releases` list and normalizes "
          "the exact same contract_number field, so an Eskom award/bidders-list/regret notice "
          "must attach to the MOST RECENT (live) listing, not whichever duplicate happened to "
          "come first in `releases`' own order")
    ref = "E1234GXMWP-2026"

    def dated_release(ocid, published_date, closing_date):
        r = _release(ocid=ocid, contract_number=ref, closing_date=closing_date)
        r["published_date"] = published_date
        return r

    old = dated_release("ocds-old-1", "2026-08-01T10:00:00+02:00", "2026-10-01T10:00:00+02:00")
    new = dated_release("ocds-new-2", "2026-11-01T10:00:00+02:00", "2026-12-01T10:00:00+02:00")

    notice = {"notice_kind": "award", "refers_to_reference": ref,
              "published_date": "2026-11-05T09:00:00+02:00", "title": "Award notice",
              "source_url": "https://bulletin/1", "source_id": "n1", "contract_number": ref + "award"}

    out_old_first = tc.eskom_notices([notice], [old, new])
    out_new_first = tc.eskom_notices([notice], [new, old])
    check("old-listing-first input still matches the NEW (live) release",
          out_old_first and out_old_first[0]["release_key"] == new["ocid"],
          out_old_first[0]["release_key"] if out_old_first else "no event")
    check("new-listing-first input matches the same NEW (live) release - not order-dependent",
          out_new_first and out_new_first[0]["release_key"] == new["ocid"],
          out_new_first[0]["release_key"] if out_new_first else "no event")

    # Single, non-duplicated reference must still match exactly as before.
    single = tc.eskom_notices([notice], [new])
    check("single matching release still matches (no regression from list-grouping)",
          single and single[0]["release_key"] == new["ocid"], single)

    # No matching release at all must still fall back to the notice's own identity.
    orphan = tc.eskom_notices([notice], [])
    check("no matching release falls back to the notice itself, not a crash",
          orphan and orphan[0]["release_key"] == f"None:{ref}award", orphan)


def test_one_bad_cancelled_row_does_not_lose_every_other_releases_snapshot():
    print("QA pass, 2026-12-15 (discovery rotation, Finding 577): detect()'s per-release loop "
          "already isolates snapshot_of()/diff_listing()/disagreements() per release, but its "
          "5 batch-level calls (cancellations/readvertisements/relistings/eskom_notices/"
          "portal_bidders) had no isolation of their own - a non-string buyer/title field in "
          "ONE cancelled row (the identical bug class already fixed for other scraped fields in "
          "cidb_tenders.py/transnet_etenders.py) used to raise straight out of detect(), losing "
          "every OTHER release's already-built new_snaps entry too, since detect() never "
          "reached its own return statement.")
    releases = [_release(ocid="ocds-good-1", contract_number="A.001-001-2026/1F"),
               _release(ocid="ocds-good-2", contract_number="A.002-001-2026/1F")]
    bad_cancelled = [{"ocid": "ocds-bad", "source": "etenders_portal", "contract_number": "B.999-001-2026/1F",
                      "buyer": 12345, "title": "Road works", "cancellation": {"cancelled_at": "2026-11-01T00:00:00+02:00"}}]
    alerts = []
    system_alerts.set_sink(lambda payload: alerts.append(payload))
    try:
        events, new_snaps = tc.detect(releases, {}, cancelled=bad_cancelled)
    finally:
        system_alerts.set_sink(None)
    check("detect() does not raise - a bad cancelled row must not crash the whole run", True)
    check("both OTHER releases still got their own new_snaps entry",
          {"ocds-good-1", "ocds-good-2"} <= set(new_snaps.keys()), sorted(new_snaps.keys()))
    check("the failure is recorded as a system alert, not silently swallowed",
          len(alerts) == 1, f"{len(alerts)} alert(s): {alerts}")
    if alerts:
        check("alert names the real exception", "AttributeError" in alerts[0]["p_message"], alerts[0]["p_message"])
        check("alert names which stage failed", "readvertisements" in alerts[0]["p_message"], alerts[0]["p_message"])


def main():
    test_oscillating_closing_date_every_occurrence_reported()
    test_same_day_retry_still_deduplicates()
    test_different_listings_never_collide_on_dedupe_key()
    test_disagreement_dedupe_also_time_bucketed()
    test_same_day_multiple_real_oscillations_all_reported()
    test_cancelled_tab_fetch_failure_alerts_sarel()
    test_readvertisement_duplicate_title_picks_most_recent_cancellation()
    test_eskom_notice_matches_the_live_relisting_not_an_arbitrary_duplicate()
    test_one_bad_cancelled_row_does_not_lose_every_other_releases_snapshot()
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
