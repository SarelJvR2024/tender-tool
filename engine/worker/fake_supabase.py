"""
A small in-memory stand-in for the slice of Supabase's REST + Storage API that
engine/cv/process_cv_jobs.py talks to. Test-only: used by
engine/worker/test_poll_loop.py to prove the --loop mode really loops (picks up
a job, sleeps, picks up a second job that only appeared after the sleep)
without a live Supabase project - none exists in this environment.

It understands only the exact URL shapes process_cv_jobs.py sends
(`table?col=eq.value&col2=eq.value&select=...` for GET/PATCH, and
`/storage/v1/object/<bucket>/<path>` for uploads), plus the
`rpc/record_system_alert` call every bridge makes on a failure (0042), kept
in `tables["system_alerts"]`. It is not a general
PostgREST emulator and is never used outside tests.

Every request is recorded in `server.request_log` as (method, path) so a test
can compare one run's request sequence against another's.
"""
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _parse_filters(query):
    filters = {}
    for k, vs in urllib.parse.parse_qs(query).items():
        if k in ("select", "order"):
            continue
        v = vs[0]
        if v.startswith("eq."):
            filters[k] = v[3:]
        elif v == "is.null":
            filters[k] = IS_NULL
    return filters


IS_NULL = object()


def _parse_range(query):
    """(limit, offset) from PostgREST's own `limit=`/`offset=` query params -
    the pagination shape every supabase_request_all()-style helper in this
    project sends (`limit=1000&offset=N`, PAGE=1000) to page past PostgREST's
    own db-max-rows response cap. Found 2026-12-11 (worker/job-queue
    rotation): this fake server used to silently drop both params entirely
    (treated the same as any other unrecognised filter value - _parse_filters()
    only ever recognises `eq.`/`is.null`, so a bare "1000"/"0" value matched
    neither and was dropped with no error) and always returned EVERY matching
    row on every single request, regardless of what page was asked for - a
    real, demonstrable divergence from real PostgREST that doesn't just
    silently pass (unlike the `order=` gap this same file was already fixed
    for, 2026-11-09): confirmed directly, seeding 1005 rows and calling
    process_cv_jobs.supabase_request_all() through this fake server hung
    forever, not just returned the wrong thing. The caller's own pagination
    loop keeps requesting the next page while `len(page) >= PAGE`; since this
    fake always returned the SAME full 1005-row set regardless of `offset`,
    that condition never went false, so the loop never terminated - a real
    trap for the next test that seeds >=1000 rows to verify a sibling
    bridge's own stable-pagination-tie-breaker fix (the exact test shape this
    whole rotation has been writing all window) through this shared fake."""
    qs = urllib.parse.parse_qs(query)
    limit = qs.get("limit")
    offset = qs.get("offset")
    return (int(limit[0]) if limit else None), (int(offset[0]) if offset else 0)


def _parse_order(query):
    """("col.asc"/"col.desc"/bare "col") -> (column, reverse) or None - PostgREST's
    own `order=` syntax, the one piece of it process_cv_jobs.py's own queue reads
    (`order=requested_at.asc`, oldest job first) actually rely on. Found 2026-11-09
    (worker/job-queue rotation): this fake server used to silently drop `order`
    entirely (treated the same as any other unrecognised filter value, never
    sorting) and always returned rows in INSERTION order instead - harmless for
    every existing test (each only ever queues one 'requested' row at a time), but
    a real, demonstrable divergence from Supabase's own behaviour that would have
    let the real worker's FIFO ordering silently regress with no test able to
    catch it."""
    vs = urllib.parse.parse_qs(query).get("order")
    if not vs:
        return None
    col, _, direction = vs[0].partition(".")
    return col, direction == "desc"


def _match(row, filters):
    return all(row.get(k) is None if v is IS_NULL else str(row.get(k)) == v for k, v in filters.items())


class FakeSupabase:
    def __init__(self):
        self.tables = {}          # table name -> list of row dicts
        self.storage = {}         # "bucket/path" -> bytes
        self.request_log = []
        self.lock = threading.Lock()
        handler = self._make_handler()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def insert(self, table, row):
        with self.lock:
            self.tables.setdefault(table, []).append(dict(row))

    def rows(self, table):
        with self.lock:
            return [dict(r) for r in self.tables.get(table, [])]

    def _make_handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def do_GET(self):
                fake.request_log.append(("GET", self.path))
                parsed = urllib.parse.urlparse(self.path)
                table = parsed.path.split("/rest/v1/", 1)[-1]
                filters = _parse_filters(parsed.query)
                with fake.lock:
                    rows = [dict(r) for r in fake.tables.get(table, []) if _match(r, filters)]
                order = _parse_order(parsed.query)
                if order:
                    col, reverse = order
                    rows.sort(key=lambda r: (r.get(col) is None, r.get(col)), reverse=reverse)
                limit, offset = _parse_range(parsed.query)
                rows = rows[offset:offset + limit] if limit is not None else rows[offset:]
                self._send(200, rows)

            def do_PATCH(self):
                fake.request_log.append(("PATCH", self.path))
                parsed = urllib.parse.urlparse(self.path)
                table = parsed.path.split("/rest/v1/", 1)[-1]
                filters = _parse_filters(parsed.query)
                patch = json.loads(self._body() or b"{}")
                updated = []
                with fake.lock:
                    for r in fake.tables.get(table, []):
                        if _match(r, filters):
                            r.update(patch)
                            updated.append(dict(r))
                self._send(200, updated)

            def do_POST(self):
                fake.request_log.append(("POST", self.path))
                data = self._body()
                if self.path.startswith("/storage/v1/object/"):
                    key = self.path[len("/storage/v1/object/"):]
                    with fake.lock:
                        fake.storage[key] = data
                    self._send(200, {"Key": key})
                elif self.path.startswith("/rest/v1/rpc/record_system_alert"):
                    # engine/alerts/system_alerts.py's write (0042): one row per
                    # open fingerprint, repeats counted - the SQL function's rule.
                    p = json.loads(data or b"{}")
                    with fake.lock:
                        rows = fake.tables.setdefault("system_alerts", [])
                        hit = next((r for r in rows if r["fingerprint"] == p["p_fingerprint"]
                                    and not r.get("resolved_at")), None)
                        if hit:
                            hit["occurrences"] += 1
                            hit["detail"] = p.get("p_detail") or hit.get("detail")
                            hit["context"] = p.get("p_context") or {}
                        else:
                            hit = {"id": f"alert-{len(rows) + 1}", "source": p["p_source"], "severity": p["p_severity"],
                                   "message": p["p_message"], "detail": p.get("p_detail"),
                                   "context": p.get("p_context") or {}, "fingerprint": p["p_fingerprint"],
                                   "occurrences": 1, "reported_at": None, "reported_occurrences": 0,
                                   "resolved_at": None}
                            rows.append(hit)
                    self._send(200, hit["id"])
                else:
                    self._send(404, {"message": "not handled by FakeSupabase"})

        return Handler
