"""
`watch_new_tenders.py`'s own `save_seen_db()` had zero test coverage before
this file - confirmed by `ls test_*.py` in this directory (`test_discovery_
fanout.py` covers `fan_out()`'s scoring logic via a real/scratch-Postgres
integration test, but never exercises `save_seen_db()`'s own chunked-write
path with a failure injected).

Standing QA pass (discovery rotation, 15th lap, Finding 610): `save_seen_db()`
writes its rows to `discovery_seen_releases` in chunks of `SEEN_CHUNK` (100),
with no try/except around each chunk's own `client.upsert()` call. On a
transient failure partway through (a real possibility - the same class of
failure `load_seen_db()`'s own `_chunks()` read side already tolerates one
level up in `run()`'s caller), the exception propagated straight out of
`save_seen_db()`, which `run()` never caught either - so `main()` never
reached its own `seed_supabase_opportunities.seed()` call, the step that
actually writes a `discovered_opportunities` row (the real `/discovery` page
write, and what the report email is built from).

The real damage isn't just "this run's write didn't happen": an EARLIER
chunk, already durably committed before the failing one, marks those
releases' (release, company) pairs "seen" in the database. Since `main()`
never gets past the raised exception to seed/report them, those already-
scored, already-report-worthy releases are now marked seen with nothing ever
shown to the company - and `load_seen_db()`'s own fingerprint/verdict match
means EVERY later run skips re-scoring them too (confirmed: `loaded.get((k,
company_id)) == (verdict, fp)` matches on the next run and the release is
filtered out of `_pending()`'s own list before `fan_out()` ever revisits it).
A real, already-known report-worthy tender for a real company is lost
silently, forever, by a single transient chunk failure - not merely delayed.

This test reproduces the chunk failure directly against the real, unmodified
`save_seen_db()`, with a FakeClient whose `upsert()` raises on exactly one
chunk out of several. Before the fix: the exception propagates, discarding
the fact that the earlier chunk(s) already committed. After the fix: the
failed chunk's own rows are excluded from `loaded` (so they're correctly
re-scored, not silently skipped, next run), one `system_alerts.record()`
call names the failure, and every other chunk's rows are written and
returned exactly as before.

Run: python3 test_watch_new_tenders.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "engine", "alerts"))
import system_alerts  # noqa: E402
import watch_new_tenders as watch  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  PASS " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeClient:
    """An in-memory stand-in for the RestClient shape save_seen_db() needs -
    just upsert(), with an optional hook to make specific calls raise."""

    def __init__(self, fail_on_calls=()):
        self.tables = {}
        self.upsert_calls = 0
        self.fail_on_calls = set(fail_on_calls)

    def upsert(self, table, rows, on_conflict):
        self.upsert_calls += 1
        if self.upsert_calls in self.fail_on_calls:
            raise RuntimeError(f"simulated transient Supabase failure on upsert call {self.upsert_calls}")
        store = self.tables.setdefault(table, [])
        out = []
        for row in rows:
            new = dict(row)
            store.append(new)
            out.append(new)
        return out


def make_companies(n):
    return [{"key": f"c{i}", "company_id": f"c{i}", "profile": {"name": f"Company {i}"}} for i in range(n)]


def make_seen(n_releases, company_key="c0"):
    seen = {}
    for i in range(n_releases):
        k = f"rel-{i}"
        seen[k] = {"first_seen": "2026-01-01T00:00:00Z", "ocid": k, "contract_number": k, "title": k,
                   "companies": {company_key: "report_worthy"}, "fingerprints": {company_key: "fp-fixed"}}
    return seen


def test_red_unmodified_shape_would_propagate():
    """Confirms the predicted failure shape directly: with no chunk isolation
    at all (modeled by calling client.upsert() per chunk with no try/except,
    the exact shape save_seen_db() had before this fix), a failure on chunk 2
    propagates and chunk 1's rows are left stranded as already-committed."""
    client = FakeClient(fail_on_calls={2})
    rows = [{"company_id": "c0", "release_key": f"rel-{i}"} for i in range(250)]
    chunks = list(watch._chunks(rows))
    check(len(chunks) == 3, f"250 rows chunk into 3 batches of <=100 (got {len(chunks)})")
    raised = False
    try:
        for chunk in chunks:
            client.upsert(watch.SEEN_TABLE, chunk, "company_id,release_key")
    except RuntimeError:
        raised = True
    check(raised, "RED: an unguarded per-chunk upsert loop propagates on the failing chunk")
    check(len(client.tables.get(watch.SEEN_TABLE, [])) == 100,
          "RED: chunk 1's 100 rows are already durably committed when the propagation happens")


def test_chunk_failure_is_isolated_not_fatal():
    client = FakeClient(fail_on_calls={2})
    companies = make_companies(1)
    seen = make_seen(250)
    loaded = {}
    orig_record = system_alerts.record
    recorded = []
    system_alerts.record = lambda *a, **kw: recorded.append((a, kw))
    try:
        written = watch.save_seen_db(client, seen, loaded, companies)
    finally:
        system_alerts.record = orig_record
    check(written == 150, f"GREEN: the two successful chunks' 150 rows are written (got {written})")
    check(len(recorded) == 1, f"GREEN: exactly one alert recorded for the failed chunk (got {len(recorded)})")
    if recorded:
        args = recorded[0][0]
        check(args[0] == "discovery", f"GREEN: alert area is 'discovery' (got {args[0]!r})")
        check("1 chunk(s)" in args[1] and "100 row(s)" in args[1],
              f"GREEN: alert names exactly the failed chunk's own size (got: {args[1]!r})")


def test_failed_chunks_rows_stay_unseen_for_correct_retry():
    """The rows in the chunk that failed to write must NOT be added to
    `loaded` - if they were, the next run's load_seen_db() would wrongly
    believe they were already scored and skip them forever, compounding the
    loss instead of fixing it."""
    client = FakeClient(fail_on_calls={2})
    companies = make_companies(1)
    seen = make_seen(250)
    loaded = {}
    watch.save_seen_db(client, seen, loaded, companies)
    # The chunk order follows dict iteration order of `seen` (rel-0..rel-249);
    # chunk 2 (rows 100-199) is the one FakeClient fails on.
    failed_release = "rel-150"
    succeeded_release = "rel-0"
    check((failed_release, "c0") not in loaded,
          "GREEN: a release whose chunk failed to write is NOT marked loaded/seen")
    check((succeeded_release, "c0") in loaded,
          "GREEN: a release whose chunk succeeded IS marked loaded/seen, same as before this fix")


def test_no_failure_writes_everything_exactly_as_before():
    client = FakeClient()
    companies = make_companies(1)
    seen = make_seen(150)
    loaded = {}
    written = watch.save_seen_db(client, seen, loaded, companies)
    check(written == 150, f"GREEN: no failure writes every row (got {written})")
    check(len(loaded) == 150, f"GREEN: no failure marks every (release, company) pair loaded (got {len(loaded)})")


if __name__ == "__main__":
    test_red_unmodified_shape_would_propagate()
    test_chunk_failure_is_isolated_not_fatal()
    test_failed_chunks_rows_stay_unseen_for_correct_retry()
    test_no_failure_writes_everything_exactly_as_before()
    if FAILS:
        print(f"\n{len(FAILS)} failure(s):")
        for f in FAILS:
            print(f"  - {f}")
        sys.exit(1)
    print("\n0 failure(s)")
