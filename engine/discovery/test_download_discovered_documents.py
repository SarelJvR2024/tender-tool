"""
Offline test for download_discovered_documents.py: synthetic HTTP fixtures
(file:// URLs serving real small files committed under this test's own
tempdir), no live network call, against an in-memory fake of the Supabase
PostgREST + Storage API (same pattern as engine/general/test_general_bridge.py's
`Fake`), so this proves the real behaviour without a live Supabase project -
none exists in this environment.

Covers:
  1. a release with two documents (direct, unauthenticated URLs, like
     etenders_portal/eskom_bulletin/...) - both downloaded, uploaded to the
     'discovered-tender-documents' bucket, and recorded with status
     'downloaded', content_hash and byte_size.
  2. a SANRAL release whose document has url=None (gov_sources.sanral_releases()'s
     own shape) - never downloaded, never given a row at all (not even a
     'failed' one) - the human-click-through case must stay visible, not
     turned into a confusing database row.
  3. a release with one dead link - recorded as a 'failed' row with the
     reason, the run does not raise, and the OTHER documents in the same run
     (including the two from case 1) are still downloaded - "one bad link
     must not take out the whole run".
  4. idempotency: running download_for_releases() a SECOND time over the
     exact same releases does not re-download or re-upload anything (no new
     storage POSTs, no new HTTP GETs on the fixture files) and the summary
     counts show everything as already-seen (downloaded + failed both
     skipped, not retried).
  5. two companies' report-worthy results for the SAME release (fan_out()'s
     shape) must not cause the same document to be downloaded twice - proven
     by running against a releases list where the same release_key/url
     appears via two separate release dicts (the same shape
     seed_supabase_opportunities.seed() tolerates, one dict per report-worthy
     company) and checking only one row/upload happened.
  6. a relative/scheme-less document URL (QA-Edge-Case-Findings.md,
     2026-10-19: confirmed reachable from sars_procurement.py's own
     fetch_documents(), which used to store a raw regex-captured href with
     no absolute-URL resolution at all) is recorded as a 'failed' row with
     a reason, not an uncaught ValueError taking out the whole run - and the
     OTHER documents in the same run are still processed normally.
  9/10. the final `client.insert(TABLE, row)` after a successful
     download+upload can itself fail. A genuine, non-duplicate failure (DB
     connectivity, a constraint this table doesn't actually have, etc.) must
     be visible exactly like a download/upload failure - counted in
     `failed`/`failures` and raising the run's one summary system_alerts
     entry - not silently swallowed as a console-only NOTE, which is what
     this function used to do for EVERY insert exception alike, with no
     check of the error at all (Finding, 2026-11-11: the inline comment
     above the `except` only ever explained the one case - a concurrent
     run's own 23505 unique-constraint race, a real, expected, harmless
     case this exact codebase already has an established way to recognise
     - process_pack_jobs.py's claim_job()/record-provenance retries and
     process_narrative_jobs.py's claim_job() both check for '23505' /
     'duplicate key value violates unique constraint' before treating an
     insert's own RuntimeError as benign - but the code here never actually
     checked for it, so a 23505 and a genuinely different failure (a typo'd
     column, a dropped connection, RLS misconfigured for the service role)
     were handled identically: logged to the console only, in a background
     job nobody watches (this module's own docstring: "no human needing to
     prompt"), and then silently retried - and silently swallowed again -
     on every future run, forever, with the already-downloaded file sitting
     orphaned in Storage each time and NO record of why. Case 9 proves a
     genuine failure is now surfaced; case 10 proves the original, correct
     23505 case still stays silent (not a false alarm on every concurrent
     run).

Run: python3 engine/discovery/test_download_discovered_documents.py
"""
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import company_profiles  # noqa: E402
import download_discovered_documents as ddd  # noqa: E402
import system_alerts  # noqa: E402

ALERTS = []
system_alerts.set_sink(lambda payload: ALERTS.append(payload) or "test-alert")

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


# ---------------------------------------------------------------------------
# Fake Supabase: GET (eq./in. filters), POST insert, Storage GET/POST.
# Same shape as engine/general/test_general_bridge.py's `Fake`, extended with
# `in.(...)` filter parsing (existing_urls() reads release_key with `in`).
# ---------------------------------------------------------------------------

class Fake:
    def __init__(self):
        self.tables, self.storage, self.lock = {}, {}, threading.Lock()
        self.storage_posts = 0  # counts real upload POSTs, for the idempotency check
        self.get_requests = {}  # {table: count} - for the chunking check (Finding 35)
        fake = self

        def parse_filters(query):
            filters = {}
            for k, vs in urllib.parse.parse_qs(query).items():
                if k in ("select", "order"):
                    continue
                v = vs[0]
                if v.startswith("eq."):
                    filters[k] = ("eq", v[3:])
                elif v.startswith("in."):
                    inner = v[3:].strip("()")
                    vals = [p.strip('"') for p in inner.split(",") if p.strip('"')]
                    filters[k] = ("in", vals)
            return filters

        def row_matches(row, filters):
            for k, (op, v) in filters.items():
                if op == "eq" and str(row.get(k)) != v:
                    return False
                if op == "in" and str(row.get(k)) not in v:
                    return False
            return True

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, payload, raw=None):
                body = raw if raw is not None else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                if u.path.startswith("/storage/v1/object/"):
                    key = urllib.parse.unquote(u.path[len("/storage/v1/object/"):])
                    data = fake.storage.get(key)
                    return self._send(200, None, data) if data is not None else self._send(404, {"message": "not found"})
                table = u.path.split("/rest/v1/", 1)[1]
                filters = parse_filters(u.query)
                with fake.lock:
                    fake.get_requests[table] = fake.get_requests.get(table, 0) + 1
                    rows = [dict(r) for r in fake.tables.get(table, []) if row_matches(r, filters)]
                self._send(200, rows)

            def do_POST(self):
                u = urllib.parse.urlparse(self.path)
                data = self._body()
                if u.path.startswith("/storage/v1/object/"):
                    key = urllib.parse.unquote(u.path[len("/storage/v1/object/"):])
                    with fake.lock:
                        fake.storage[key] = data
                        fake.storage_posts += 1
                    return self._send(200, {"Key": key})
                table = u.path.split("/rest/v1/", 1)[1].split("?")[0]
                rows = json.loads(data)
                if isinstance(rows, dict):
                    rows = [rows]
                with fake.lock:
                    t = fake.tables.setdefault(table, [])
                    for row in rows:
                        t.append(dict(row))
                self._send(201, rows)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def rows(self, table):
        with self.lock:
            return [dict(r) for r in self.tables.get(table, [])]


# ---------------------------------------------------------------------------
# Fixture documents (real small files on disk, served over file:// - the
# same "file:// as a stand-in for a live HTTP link" trick
# test_discovery_fanout.py already uses for assess_tender.fetch_pdf_text).
# ---------------------------------------------------------------------------

def main():
    tmp = tempfile.mkdtemp(prefix="ddd_test_")
    doc_a = os.path.join(tmp, "notice_a.pdf")
    doc_b = os.path.join(tmp, "book1.xlsx")
    open(doc_a, "wb").write(b"%PDF-1.4 fake notice A content\n" * 5)
    open(doc_b, "wb").write(b"PK fake xlsx content B\n" * 5)
    url_a, url_b = "file://" + doc_a, "file://" + doc_b
    dead_url = "file://" + os.path.join(tmp, "does_not_exist.pdf")

    fake = Fake()
    client = company_profiles.RestClient(fake.url, "test-key")

    releases = [
        {"ocid": "ocds-release-1", "contract_number": "RFQ-01/2026", "buyer": "City of Cape Town",
         "title": "Supply of office furniture", "source": "capetown_procurement",
         "documents": [{"url": url_a, "title": "Notice.pdf"}, {"url": url_b, "title": "Book1.xlsx"}]},
        {"ocid": "sanral:some-slug", "contract_number": "NRA 2026/0999", "buyer": "SANRAL",
         "title": "Routine road maintenance", "source": "sanral",
         "documents": [{"title": "Technical Submission.pdf", "url": None}]},
        {"ocid": "ocds-release-2", "contract_number": "E3999GXTEST", "buyer": "Eskom",
         "title": "Switchgear upgrade", "source": "eskom_bulletin",
         "documents": [{"url": dead_url, "title": "DeadLink.pdf"}]},
    ]

    summary1 = ddd.download_for_releases(releases, client)

    check("case 1: 2 documents downloaded this run", summary1["downloaded"] == 2, summary1)
    check("case 1: both bytes stored in the fake bucket", fake.storage_posts == 2, fake.storage_posts)
    rows = fake.rows(ddd.TABLE)
    check("case 1: one row per real document attempted (2 downloaded here), not per release",
          sum(1 for r in rows if r["release_key"] == "ocds-release-1") == 2,
          [r["document_url"] for r in rows])
    row_a = next(r for r in rows if r["document_url"] == url_a)
    check("case 1: row carries release identity", row_a["release_key"] == "ocds-release-1" and row_a["buyer"] == "City of Cape Town")
    check("case 1: status downloaded + storage_path + content_hash + byte_size set",
          row_a["status"] == "downloaded" and row_a["storage_path"] and row_a["content_hash"] and row_a["byte_size"] > 0)
    check("case 1: content actually matches what was downloaded",
          fake.storage.get(f"{ddd.BUCKET}/{row_a['storage_path']}") == open(doc_a, "rb").read())

    check("case 2: SANRAL no-URL document gets NO row at all", summary1["skipped_no_url"] == 1)
    check("case 2: no row exists for the SANRAL release", not any(r["release_key"] == "sanral:some-slug" for r in rows))

    check("case 3: dead link recorded as failed, not raised", summary1["failed"] == 1)
    failed_row = next((r for r in rows if r["release_key"] == "ocds-release-2"), None)
    check("case 3: failed row has status=failed and a reason", bool(failed_row) and failed_row["status"] == "failed"
          and bool(failed_row.get("error")))
    check("case 3: a summary system_alerts entry was raised for the failure",
          any(a["p_source"] == "discovery" and "failed to download" in a["p_message"] for a in ALERTS))

    # --- idempotency: run again over the exact same releases ---------------
    posts_before = fake.storage_posts
    rows_before = len(fake.rows(ddd.TABLE))
    summary2 = ddd.download_for_releases(releases, client)
    check("idempotent: second run downloads nothing new", summary2["downloaded"] == 0, summary2)
    check("idempotent: second run's existing counts cover both the downloaded and the failed doc",
          summary2["skipped_existing"] == 3, summary2)  # 2 downloaded + 1 failed, all already on file
    check("idempotent: no new storage upload happened", fake.storage_posts == posts_before)
    check("idempotent: no new row was inserted", len(fake.rows(ddd.TABLE)) == rows_before)

    # --- same release/document seen via two companies' separate dicts ------
    # (fan_out()'s real shape: one release dict per report-worthy company,
    # same ocid/documents, e.g. from two entries in new_releases that share
    # a release but differ in company_results.)
    fake2 = Fake()
    client2 = company_profiles.RestClient(fake2.url, "test-key")
    two_company_releases = [
        {"ocid": "ocds-shared", "contract_number": "RFQ-02/2026", "buyer": "Transnet",
         "title": "Shared release", "source": "transnet_etenders",
         "documents": [{"url": url_a, "title": "Notice.pdf"}]},
        {"ocid": "ocds-shared", "contract_number": "RFQ-02/2026", "buyer": "Transnet",
         "title": "Shared release", "source": "transnet_etenders",
         "documents": [{"url": url_a, "title": "Notice.pdf"}]},
    ]
    summary3 = ddd.download_for_releases(two_company_releases, client2)
    check("two company-result dicts for the same release: downloaded once", summary3["downloaded"] == 1, summary3)
    check("two company-result dicts for the same release: second is skipped_existing",
          summary3["skipped_existing"] == 1, summary3)
    check("two company-result dicts for the same release: only one row/upload total",
          len(fake2.rows(ddd.TABLE)) == 1 and fake2.storage_posts == 1)

    # --- a relative/scheme-less URL must degrade, never crash the run ------
    fake3 = Fake()
    client3 = company_profiles.RestClient(fake3.url, "test-key")
    relative_url_releases = [
        {"ocid": "ocds-relative", "contract_number": "RFP-14/2026", "buyer": "South African Revenue Service",
         "title": "ICT infrastructure audit", "source": "sars_procurement",
         "documents": [{"url": "/files/tender/RFP14-2026-spec.pdf", "title": "Specification.pdf"},
                       {"url": url_a, "title": "Notice.pdf"}]},
    ]
    summary4 = ddd.download_for_releases(relative_url_releases, client3)
    check("case 6: run does not raise on a relative URL", summary4["failed"] == 1, summary4)
    check("case 6: the OTHER document on the same release still downloads",
          summary4["downloaded"] == 1, summary4)
    rel_row = next(r for r in fake3.rows(ddd.TABLE) if r["document_url"] == "/files/tender/RFP14-2026-spec.pdf")
    check("case 6: the relative URL got a failed row with a reason, not a crash",
          rel_row["status"] == "failed" and bool(rel_row.get("error")))

    # --- migration 0071 not applied yet (table/bucket don't exist): the
    # whole run must degrade, never crash watch_new_tenders.py - confirmed
    # live 2026-10-19, this exact scenario took down a run whose scoring and
    # seeding had already succeeded.
    class NotMigratedHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = json.dumps({"code": "PGRST205", "message": "Could not find the table "
                                "'public.discovered_opportunity_documents' in the schema cache"}).encode()
            self.send_response(400)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    not_migrated_srv = ThreadingHTTPServer(("127.0.0.1", 0), NotMigratedHandler)
    threading.Thread(target=not_migrated_srv.serve_forever, daemon=True).start()
    client4 = company_profiles.RestClient(f"http://127.0.0.1:{not_migrated_srv.server_address[1]}", "test-key")
    ALERTS.clear()
    summary5 = ddd.download_for_releases(
        [{"ocid": "ocds-release-1", "contract_number": "RFQ-01/2026", "buyer": "City of Cape Town",
          "title": "Supply of office furniture", "source": "capetown_procurement",
          "documents": [{"url": url_a, "title": "Notice.pdf"}]}],
        client4)
    check("case 7: run does not raise when the documents table/bucket isn't migrated yet",
          summary5.get("skipped_not_migrated") is True, summary5)
    check("case 7: nothing reported as downloaded/failed - it never even tried", summary5["downloaded"] == 0 and summary5["failed"] == 0)
    check("case 7: exactly one summary alert raised, not a crash", len(ALERTS) == 1, ALERTS)
    not_migrated_srv.shutdown()
    not_migrated_srv.server_close()

    # --- a large backfill's release-key lookup must be chunked, not built as
    # one unbounded in.(...) query (Finding 35, 2026-10-20: confirmed live, a
    # 3,521-key backfill got a flat 400 Bad Request - fe6cd1d's own fix had
    # no persisted test, so this closes that gap) -----------------------
    fake5 = Fake()
    client5 = company_profiles.RestClient(fake5.url, "test-key")
    n_keys = ddd.KEY_CHUNK * 2 + 37  # deliberately not a clean multiple of KEY_CHUNK
    many_releases = []
    for i in range(n_keys):
        key, url = f"RFQ-{i:05d}/2026", f"{url_a}#{i}"
        fake5.tables.setdefault(ddd.TABLE, []).append({
            "release_key": key, "document_url": url, "status": "downloaded",
        })
        many_releases.append({"ocid": None, "contract_number": key, "buyer": "City of Cape Town",
                               "title": f"Backfill release {i}", "source": "capetown_procurement",
                               "documents": [{"url": url, "title": "Notice.pdf"}]})
    summary6 = ddd.download_for_releases(many_releases, client5)
    check(f"case 8: a {n_keys}-key lookup is chunked into multiple queries, not one unbounded in.(...)",
          fake5.get_requests.get(ddd.TABLE, 0) >= 3, fake5.get_requests)
    check("case 8: every one of the pre-existing keys was actually found across the chunks "
          "(not silently dropped past the first chunk)",
          summary6["skipped_existing"] == n_keys and summary6["downloaded"] == 0 and summary6["failed"] == 0,
          summary6)
    fake5.stop()

    fake.stop()
    fake2.stop()
    fake3.stop()

    # --- case 9: a genuine (non-duplicate) insert failure after a real
    # download+upload must be surfaced like any other failure, not silently
    # swallowed -----------------------------------------------------------
    class FailingInsertClient:
        """Wraps a real client; insert() raises the given RuntimeError
        message for one document_url, passes everything else (select,
        upload, and inserts for other rows) straight through unchanged."""
        def __init__(self, inner, fail_url, message):
            self._inner, self._fail_url, self._message = inner, fail_url, message

        def select(self, *a, **kw):
            return self._inner.select(*a, **kw)

        def upload(self, *a, **kw):
            return self._inner.upload(*a, **kw)

        def insert(self, table, row):
            if row.get("document_url") == self._fail_url:
                raise RuntimeError(self._message)
            return self._inner.insert(table, row)

    fake6 = Fake()
    client6 = company_profiles.RestClient(fake6.url, "test-key")
    failing_client = FailingInsertClient(
        client6, url_a,
        'POST discovered_opportunity_documents failed: 500 '
        '{"code":"XX000","message":"connection to server lost"}')
    ALERTS.clear()
    summary7 = ddd.download_for_releases(
        [{"ocid": "ocds-insert-fail", "contract_number": "RFQ-09/2026", "buyer": "City of Cape Town",
          "title": "Insert failure case", "source": "capetown_procurement",
          "documents": [{"url": url_a, "title": "Notice.pdf"}]}],
        failing_client)
    check("case 9: a genuine insert failure is counted as failed, not silently swallowed",
          summary7["failed"] == 1, summary7)
    check("case 9: the file was still actually uploaded to storage (only the DB row failed)",
          fake6.storage_posts == 1)
    check("case 9: no row ended up in the table at all for it (insert genuinely failed)",
          not any(r["document_url"] == url_a for r in fake6.rows(ddd.TABLE)))
    check("case 9: the insert failure is in `failures`, with its own reason, for alerting",
          any(f["document_url"] == url_a and "connection to server lost" in f["error"] for f in summary7["failures"]),
          summary7["failures"])
    check("case 9: a summary system_alerts entry was raised for it - not just a console NOTE",
          any(a["p_source"] == "discovery" and "failed to download" in a["p_message"] for a in ALERTS),
          ALERTS)
    fake6.stop()

    # --- case 10: the original, correct behaviour for a REAL 23505 duplicate
    # -key race (another concurrent run's own row winning first) must stay
    # silent - this is not a false alarm every time two runs overlap --------
    fake7 = Fake()
    client7 = company_profiles.RestClient(fake7.url, "test-key")
    duplicate_client = FailingInsertClient(
        client7, url_b,
        'POST discovered_opportunity_documents failed: 409 '
        '{"code":"23505","message":"duplicate key value violates unique constraint '
        '\\"discovered_opportunity_documents_release_key_document_url_key\\""}')
    ALERTS.clear()
    summary8 = ddd.download_for_releases(
        [{"ocid": "ocds-dup-race", "contract_number": "RFQ-10/2026", "buyer": "City of Cape Town",
          "title": "Duplicate race case", "source": "capetown_procurement",
          "documents": [{"url": url_b, "title": "Book1.xlsx"}]}],
        duplicate_client)
    check("case 10: a genuine 23505 duplicate-key race stays NOT counted as failed",
          summary8["failed"] == 0, summary8)
    check("case 10: no system_alerts entry fires for the benign duplicate race",
          len(ALERTS) == 0, ALERTS)
    fake7.stop()

    # --- case 11: a genuine connection-level failure (never an HTTPError -
    # no HTTP response was ever received) during upload() must not take out
    # the whole run either, same as case 9's own insert-side proof
    # (Finding 617) -------------------------------------------------------
    class FailingUploadClient:
        """Wraps a real client; upload() raises the given connection-level
        exception on its FIRST call only (the only document in this test's
        first release), passes every later call straight through
        unchanged."""
        def __init__(self, inner, exc):
            self._inner, self._exc, self._calls = inner, exc, 0

        def select(self, *a, **kw):
            return self._inner.select(*a, **kw)

        def upload(self, *a, **kw):
            self._calls += 1
            if self._calls == 1:
                raise self._exc
            return self._inner.upload(*a, **kw)

        def insert(self, *a, **kw):
            return self._inner.insert(*a, **kw)

    fake8 = Fake()
    client8 = company_profiles.RestClient(fake8.url, "test-key")
    conn_fail_client = FailingUploadClient(client8, urllib.error.URLError("Connection reset by peer"))
    ALERTS.clear()
    summary9 = ddd.download_for_releases(
        [{"ocid": "ocds-conn-fail", "contract_number": "RFQ-11/2026", "buyer": "City of Cape Town",
          "title": "Connection failure case", "source": "capetown_procurement",
          "documents": [{"url": url_a, "title": "Notice.pdf"}]},
         {"ocid": "ocds-conn-fail-sibling", "contract_number": "RFQ-12/2026", "buyer": "City of Cape Town",
          "title": "Sibling release, same run", "source": "capetown_procurement",
          "documents": [{"url": url_b, "title": "Book1.xlsx"}]}],
        conn_fail_client)
    check("case 11: a connection-level upload failure (URLError, no HTTP response) does not crash "
          "download_for_releases() - it is reported like any other failure",
          summary9["failed"] == 1 and summary9["downloaded"] == 1, summary9)
    check("case 11: the OTHER release in the SAME run is still fully processed, not skipped",
          any(f["document_url"] == url_a for f in summary9["failures"])
          and not any(f["document_url"] == url_b for f in summary9["failures"]),
          summary9["failures"])
    check("case 11: the connection error's own message reaches `failures`, not swallowed",
          any(f["document_url"] == url_a and "Connection reset by peer" in f["error"] for f in summary9["failures"]),
          summary9["failures"])
    fake8.stop()

    # --- case 12: the identical connection-level shape on insert() (the
    # gap confirmed reachable live: company_profiles.RestClient._req() only
    # ever converts urllib.error.HTTPError to RuntimeError - a dropped
    # connection or timeout during insert() is neither, and this file's own
    # call site used to catch RuntimeError alone) ---------------------------
    fake9 = Fake()
    client9 = company_profiles.RestClient(fake9.url, "test-key")
    conn_fail_insert_client = FailingInsertClient(client9, url_a, "placeholder")
    conn_fail_insert_client.insert = lambda table, row, _c=client9, _u=url_a: (
        (_ for _ in ()).throw(TimeoutError("timed out")) if row.get("document_url") == _u else _c.insert(table, row))
    ALERTS.clear()
    summary10 = ddd.download_for_releases(
        [{"ocid": "ocds-conn-fail-2", "contract_number": "RFQ-13/2026", "buyer": "City of Cape Town",
          "title": "Insert timeout case", "source": "capetown_procurement",
          "documents": [{"url": url_a, "title": "Notice.pdf"}]},
         {"ocid": "ocds-conn-fail-2-sibling", "contract_number": "RFQ-14/2026", "buyer": "City of Cape Town",
          "title": "Sibling release, same run", "source": "capetown_procurement",
          "documents": [{"url": url_b, "title": "Book1.xlsx"}]}],
        conn_fail_insert_client)
    check("case 12: a connection-level insert failure (TimeoutError, no HTTP response) does not crash "
          "download_for_releases() either",
          summary10["failed"] == 1, summary10)
    check("case 12: the OTHER release in the SAME run is still fully processed",
          not any(f["document_url"] == url_b for f in summary10["failures"]), summary10["failures"])
    fake9.stop()

    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nAll checks passed.")
    if FAILS:
        sys.exit(1)


if __name__ == "__main__":
    main()
