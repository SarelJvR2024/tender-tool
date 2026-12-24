"""
Focused test for process_onboarding_jobs.py's process_upload() storage-path
guard - no dedicated test file existed for this module before this.

Finding (2026-10-20, forty-third run, docs/specs/QA-Edge-Case-Findings.md):
the guard that checks a claimed row's storage_path really sits under that
upload's OWN company folder (defence in depth against a corrupted/forged
row pointing at another tenant's files) rejected ".." as a bare SUBSTRING
anywhere in the path, not just as a real path-traversal SEGMENT. The upload
form's own safeFileName() (app/lib/onboardingScan.ts) keeps dots in a
filename unchanged, so a perfectly ordinary file like "Report..final.pdf"
(a double dot before the extension) produced a storage_path containing
".." and got rejected with "isn't in your company's own storage folder,
so it wasn't read. Upload it again." - even though it WAS in the right
company's folder; the file would fail the exact same way on every re-upload
with no indication the real problem is the filename, not the folder.

Runs the REAL process_upload() end to end (claim -> guard -> downstream),
with supabase_request faked (no network) and client_factory() made to raise
a distinguishable marker exception right after the guard, so a test can
tell "the guard let it through" apart from "the guard rejected it" by
reading what system_alerts.record() was actually told, without needing a
real LLM call or Storage download for either case.

Run: python3 engine/onboarding/test_process_onboarding_jobs.py
"""
import os
import sys
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ENGINE, "worker"))
sys.path.insert(0, os.path.join(ENGINE, "cv"))
sys.path.insert(0, os.path.join(ENGINE, "alerts"))
# The new fail_stale_uploads()/process_upload() error-path tests below don't
# monkeypatch system_alerts.record() the way the existing guard tests do
# (they check its real side effects via FakeDB instead) - set this BEFORE
# importing so a real system_alerts.record() call never makes a real network
# attempt against this sandbox's own Supabase credentials, same documented
# escape hatch Finding 88's test file uses.
os.environ["SYSTEM_ALERTS_DISABLED"] = "1"
import process_onboarding_jobs as poj  # noqa: E402
import classify_documents as cd  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


class _ReachedClientFactory(Exception):
    """Marker: process_upload() got past the storage-path guard and called
    client_factory() - proves the guard did NOT reject this upload."""


def _fake_supabase_request(url, key, method, path, body=None):
    return [{"id": "u1"}]  # claim/patch always "succeeds" - no real DB


def _upload(storage_path, company_id="co-1", upload_id="u1"):
    return {"id": upload_id, "company_id": company_id, "storage_path": storage_path,
            "original_filename": os.path.basename(storage_path)}


def run_case(storage_path, company_id="co-1"):
    """Runs the real process_upload() and returns the system_alerts.record
    call it made (there is always exactly one on any of these paths)."""
    recorded = []
    real_record = poj.system_alerts.record
    real_request = poj.supabase_request
    poj.system_alerts.record = lambda *a, **kw: recorded.append((a, kw))
    poj.supabase_request = _fake_supabase_request
    try:
        poj.process_upload(
            "http://fake", "fake-key", _upload(storage_path, company_id),
            client_factory=lambda: (_ for _ in ()).throw(_ReachedClientFactory("reached client_factory")))
    finally:
        poj.system_alerts.record = real_record
        poj.supabase_request = real_request
    assert recorded, "process_upload must always record something on these paths"
    return recorded[0]


def test_legit_double_dot_filename_is_not_rejected_by_the_guard():
    print("a legitimate file whose name has two consecutive dots")
    (args, kw) = run_case("co-1/a1b2c3d4-Report..final.pdf")
    message = args[1]
    check("the guard let it through (reached client_factory, not the storage-folder rejection)",
          "_ReachedClientFactory" in message and "reached client_factory" in message, message)
    check("the misleading 'not in your company's own storage folder' message was NOT produced",
          "storage folder" not in message, message)


def test_real_traversal_via_dotdot_segment_is_still_rejected():
    print("a storage_path with a genuine '..' path segment (real traversal shape)")
    (args, kw) = run_case("co-1/../co-2/secret.pdf")
    message = args[1]
    check("the guard still rejects a real '..' segment",
          "storage folder" in message, message)
    check("client_factory was never reached", "_ReachedClientFactory" not in message, message)


def test_wrong_company_prefix_is_still_rejected():
    print("a storage_path under a DIFFERENT company's folder entirely")
    (args, kw) = run_case("co-OTHER/secret.pdf", company_id="co-1")
    message = args[1]
    check("the guard still rejects a path under another company's prefix",
          "storage folder" in message, message)


def test_double_slash_is_still_rejected():
    print("a storage_path with a double slash")
    (args, kw) = run_case("co-1//evil.pdf")
    message = args[1]
    check("the guard still rejects a double slash", "storage folder" in message, message)


# ---------------------------------------------------------------------------
# claim_upload()/release_upload()/fail_stale_uploads()/process_upload()'s own
# happy and error paths - every existing test above uses _fake_supabase_request,
# which ignores the querystring entirely (any GET/PATCH "succeeds" on every
# row regardless of filter), so none of these had ever been exercised against
# the real atomic-claim contract this bridge depends on. Same FakeDB shape
# as engine/narrative/test_process_narrative_jobs.py's own Finding-87 fix.
# QA pass, 2026-10-29.
# ---------------------------------------------------------------------------

def _parse_filters(qs):
    import urllib.parse
    filters = []
    for key, vals in urllib.parse.parse_qs(qs).items():
        if key in ("select", "order", "limit"):
            continue
        val = vals[0]
        if val.startswith("eq."):
            filters.append((key, val[3:]))
    return filters


def _row_matches(row, filters):
    return all(str(row.get(col)) == val for col, val in filters)


class FakeDB:
    def __init__(self, rows):
        self.tables = {"onboarding_uploads": list(rows)}
        self.calls = []

    def __call__(self, url, key, method, path, body=None):
        self.calls.append((method, path, body))
        resource, _, qs = path.partition("?")
        rows = self.tables.setdefault(resource, [])
        matched = [r for r in rows if _row_matches(r, _parse_filters(qs))]
        if method == "GET":
            return matched
        if method == "PATCH":
            for r in matched:
                r.update(body)
            return matched
        if method == "POST":
            rows.append(dict(body))
            return [body]
        raise ValueError(f"FakeDB does not support {method}")


def test_claim_upload_is_atomic_a_second_claim_on_the_same_row_fails():
    db = FakeDB([{"id": "u1", "status": "classification_requested"}])
    original = poj.supabase_request
    poj.supabase_request = db
    try:
        first = poj.claim_upload("url", "key", {"id": "u1"})
        second = poj.claim_upload("url", "key", {"id": "u1"})
    finally:
        poj.supabase_request = original
    check("the first claim on a 'classification_requested' row succeeds", first is True)
    check("a second claim on the SAME row (now 'classifying') fails, not re-claimed", second is False)
    check("the row really did move to 'classifying'", db.tables["onboarding_uploads"][0]["status"] == "classifying")
    check("classification_claimed_at was stamped by the successful claim",
          db.tables["onboarding_uploads"][0].get("classification_claimed_at") is not None)


def test_fail_stale_uploads_marks_old_classifying_rows_failed_and_leaves_fresh_ones_alone():
    import datetime
    now = datetime.datetime(2026, 10, 29, 12, 0, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(minutes=30)).isoformat()   # past STALE_AFTER_MINUTES=10
    fresh = (now - datetime.timedelta(minutes=2)).isoformat()  # well within it
    db = FakeDB([
        {"id": "stuck", "status": "classifying", "classification_claimed_at": old},
        {"id": "running", "status": "classifying", "classification_claimed_at": fresh},
        # QA Finding, 2026-10-29: a malformed classification_claimed_at on
        # ANY one stuck row used to raise straight out of this function's
        # own for loop, with no per-row guard - one bad value aborted the
        # stale-reclaim sweep for every OTHER genuinely stuck upload too
        # (same bug class as watch_deadlines.days_until()'s own
        # malformed-date guard).
        {"id": "corrupt", "status": "classifying", "classification_claimed_at": "not-a-real-timestamp"},
    ])
    alerts = []
    original, original_record = poj.supabase_request, poj.system_alerts.record
    poj.supabase_request = db
    poj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        poj.fail_stale_uploads("url", "key", now=now)
    finally:
        poj.supabase_request = original
        poj.system_alerts.record = original_record
    rows = {r["id"]: r for r in db.tables["onboarding_uploads"]}
    check("a row stuck 'classifying' for longer than STALE_AFTER_MINUTES is marked failed",
          rows["stuck"]["status"] == "classification_failed", rows["stuck"])
    check("...with a customer-facing reason, not left blank", bool(rows["stuck"].get("classification_error")))
    check("a row that only just started is left alone, not prematurely failed",
          rows["running"]["status"] == "classifying", rows["running"])
    check("a malformed classification_claimed_at does not crash the sweep and is left classifying, not guessed at",
          rows["corrupt"]["status"] == "classifying", rows["corrupt"])
    check("both the real stale row and the malformed row got their own alert, each correctly severed",
          sorted((a[0][0], a[0][2]) for a in alerts) == [("onboarding_scan", "error"), ("onboarding_scan", "warning")],
          alerts)


def test_fail_stale_uploads_self_heals_a_row_whose_result_was_already_written():
    print("fail_stale_uploads(): a stale row whose onboarding_document_results row already exists "
          "is recovered to classified, not wrongly marked failed")
    # Found 2026-11-01 (worker/job-queue rotation). process_upload() does the
    # real work in two separate REST calls, no shared transaction: POST the
    # result, THEN PATCH the upload to 'classified'. A worker killed in that
    # exact gap (a crash, an OOM kill, an ungraceful redeploy - exactly what
    # this stale-reclaim sweep exists to catch) used to leave the row marked
    # "classification_failed" ("Upload this file again") even though its
    # result was already written and fully reviewable - the document-scan
    # page would show the same document as both "to review" and "couldn't be
    # read" at once, permanently (reviewing a result never touches the
    # upload row's own status).
    import datetime
    now = datetime.datetime(2026, 11, 1, 12, 0, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(minutes=30)).isoformat()
    db = FakeDB([
        {"id": "raced", "status": "classifying", "classification_claimed_at": old},
        {"id": "dead", "status": "classifying", "classification_claimed_at": old},
    ])
    db.tables["onboarding_document_results"] = [{"id": "r1", "onboarding_upload_id": "raced", "review_status": "pending_review"}]
    alerts = []
    original, original_record = poj.supabase_request, poj.system_alerts.record
    poj.supabase_request = db
    poj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        poj.fail_stale_uploads("url", "key", now=now)
    finally:
        poj.supabase_request = original
        poj.system_alerts.record = original_record
    rows = {r["id"]: r for r in db.tables["onboarding_uploads"]}
    check("the row with an already-written result is self-healed to classified, not failed",
          rows["raced"]["status"] == "classified", rows["raced"])
    check("...with no misleading 'upload again' error left on it", rows["raced"].get("classification_error") is None)
    check("a genuinely dead row with NO result is still correctly marked failed (negative control)",
          rows["dead"]["status"] == "classification_failed", rows["dead"])
    check("the self-heal is recorded as a warning (recovered), not an error (lost)",
          any(a[0][0] == "onboarding_scan" and a[0][2] == "warning" and "self-healed" in a[0][1] for a in alerts), alerts)


def test_fail_stale_uploads_alerts_carry_company_id():
    print("fail_stale_uploads(): its own 3 system_alerts all carry company_id, like every other "
          "onboarding_scan alert in this file")
    # Finding (standing review, 2026-11-07, engine/onboarding/ sibling-comparison pass): every
    # OTHER system_alerts.record("onboarding_scan", ...) call site in this file that has an
    # onboarding_uploads row in hand includes "company_id" in its context - process_upload()'s own
    # 3 alerts (context={"onboarding_upload_id": upload["id"], "company_id": upload.get("company_id")})
    # - because app/app/admin/page.tsx resolves context.company_id into the System Alerts page's own
    # "tenant: <company>" badge (SystemAlertRow.tsx); with no company_id in context, the badge
    # silently never appears. fail_stale_uploads() was the one exception in this file: its own GET
    # only ever selected "id,classification_claimed_at" - never company_id - so none of its 3 alerts
    # (malformed classification_claimed_at, self-healed, genuinely failed) could carry one, with no
    # comment anywhere explaining the gap. Same bug class, same fix shape, as Finding 186
    # (engine/cv/extract_cv_fields.py's own fail_stale_uploads(), fixed the same pass) - found
    # independently in this sibling file, not yet covered by that pass's own scope.
    import datetime
    now = datetime.datetime(2026, 11, 7, 12, 0, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(minutes=30)).isoformat()
    db = FakeDB([
        {"id": "corrupt", "company_id": "c-malformed", "status": "classifying", "classification_claimed_at": "not-a-real-timestamp"},
        {"id": "raced", "company_id": "c-healed", "status": "classifying", "classification_claimed_at": old},
        {"id": "dead", "company_id": "c-dead", "status": "classifying", "classification_claimed_at": old},
    ])
    db.tables["onboarding_document_results"] = [{"id": "r1", "onboarding_upload_id": "raced", "review_status": "pending_review"}]
    alerts = []
    original, original_record = poj.supabase_request, poj.system_alerts.record
    poj.supabase_request = db
    poj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        poj.fail_stale_uploads("url", "key", now=now)
    finally:
        poj.supabase_request = original
        poj.system_alerts.record = original_record
    check("all 3 cases (malformed/self-healed/genuinely failed) each raised their own alert",
          len(alerts) == 3, alerts)
    by_upload = {}
    for a, kw in alerts:
        ctx = kw.get("context") or {}
        by_upload[ctx.get("onboarding_upload_id")] = ctx
    check("the malformed-timestamp alert carries the upload's own company_id",
          by_upload.get("corrupt", {}).get("company_id") == "c-malformed", by_upload.get("corrupt"))
    check("the self-healed alert carries the upload's own company_id",
          by_upload.get("raced", {}).get("company_id") == "c-healed", by_upload.get("raced"))
    check("the genuinely-failed alert carries the upload's own company_id",
          by_upload.get("dead", {}).get("company_id") == "c-dead", by_upload.get("dead"))


class RaisingOnFirstMatchingCall(FakeDB):
    """Raises a simulated transient Supabase failure on the FIRST call whose
    (method, path, body) matches `match`; every other call (including later
    ones that also match) behaves normally. Models a transient Supabase
    failure (a network blip, a 500) hitting exactly ONE of
    fail_stale_uploads()'s own three read/write sites for one stuck row -
    its self-heal check's own GET, the self-heal PATCH, or the mark-failed
    PATCH - none of which had any try/except around them at all (unlike the
    read-side started_at/claimed_at parse right above them, already guarded
    by the 2026-10-29 QA pass)."""
    def __init__(self, rows, match):
        super().__init__(rows)
        self._match = match
        self._raised = False

    def __call__(self, url, key, method, path, body=None):
        if not self._raised and self._match(method, path, body):
            self._raised = True
            raise RuntimeError("simulated transient Supabase failure")
        return super().__call__(url, key, method, path, body)


def test_fail_stale_uploads_survives_a_read_failure_checking_for_an_existing_result():
    print("fail_stale_uploads(): a read failure (transient Supabase error) checking ONE stale row's "
          "own self-heal condition must not abort the sweep for every OTHER genuinely stale row - this "
          "GET, and the two PATCH writes below it, had no try/except at all, unlike the read-side "
          "classification_claimed_at parse right above them")
    import datetime
    now = datetime.datetime(2026, 11, 12, 12, 0, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(minutes=30)).isoformat()  # past STALE_AFTER_MINUTES=10
    db = RaisingOnFirstMatchingCall(
        [
            {"id": "row-a", "company_id": "co-a", "status": "classifying", "classification_claimed_at": old},
            {"id": "row-b", "company_id": "co-b", "status": "classifying", "classification_claimed_at": old},
        ],
        match=lambda method, path, body: method == "GET" and path.startswith("onboarding_document_results"),
    )
    alerts = []
    original, original_record = poj.supabase_request, poj.system_alerts.record
    poj.supabase_request = db
    poj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        poj.fail_stale_uploads("url", "key", now=now)
    finally:
        poj.supabase_request = original
        poj.system_alerts.record = original_record
    rows = {r["id"]: r for r in db.tables["onboarding_uploads"]}
    check("the row whose own self-heal check failed to read is reported, not silently stuck forever",
          any("Could not check" in a[1] for a, kw in alerts), alerts)
    check("that row is left 'classifying' (untouched), not wrongly marked anything",
          rows["row-a"]["status"] == "classifying", rows["row-a"])
    check("the OTHER stale row, queued after it, is still reached and marked failed - the sweep does "
          "not abort on the first row's own read failure",
          rows["row-b"]["status"] == "classification_failed", rows["row-b"])


def test_fail_stale_uploads_survives_a_self_heal_write_failure():
    print("fail_stale_uploads(): a write failure (transient Supabase error) self-healing ONE stale row "
          "(whose result was already written) must not abort the sweep for every OTHER genuinely stale row")
    import datetime
    now = datetime.datetime(2026, 11, 12, 12, 0, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(minutes=30)).isoformat()
    db = RaisingOnFirstMatchingCall(
        [
            {"id": "row-a", "company_id": "co-a", "status": "classifying", "classification_claimed_at": old},
            {"id": "row-b", "company_id": "co-b", "status": "classifying", "classification_claimed_at": old},
        ],
        match=lambda method, path, body: method == "PATCH" and (body or {}).get("status") == "classified",
    )
    db.tables["onboarding_document_results"] = [
        {"id": "r1", "onboarding_upload_id": "row-a", "review_status": "pending_review"},
        {"id": "r2", "onboarding_upload_id": "row-b", "review_status": "pending_review"},
    ]
    alerts = []
    original, original_record = poj.supabase_request, poj.system_alerts.record
    poj.supabase_request = db
    poj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        poj.fail_stale_uploads("url", "key", now=now)
    finally:
        poj.supabase_request = original
        poj.system_alerts.record = original_record
    rows = {r["id"]: r for r in db.tables["onboarding_uploads"]}
    check("the row whose own self-heal write failed is reported, not silently stuck forever",
          any("Could not self-heal" in a[1] for a, kw in alerts), alerts)
    check("that row is left 'classifying' (untouched), not wrongly marked failed either",
          rows["row-a"]["status"] == "classifying", rows["row-a"])
    check("the OTHER stale row, with its own result already written too, is still reached and "
          "self-healed to classified - the sweep does not abort on the first row's own write failure",
          rows["row-b"]["status"] == "classified", rows["row-b"])


def test_fail_stale_uploads_survives_a_mark_failed_write_failure():
    print("fail_stale_uploads(): a write failure (transient Supabase error) marking ONE stale row "
          "failed (no result on file) must not abort the sweep for every OTHER genuinely stale row - "
          "the write-side half of the 2026-10-29 QA pass's own bug class, never applied to this "
          "function's own mark-failed PATCH")
    import datetime
    now = datetime.datetime(2026, 11, 12, 12, 0, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(minutes=30)).isoformat()
    db = RaisingOnFirstMatchingCall(
        [
            {"id": "row-a", "company_id": "co-a", "status": "classifying", "classification_claimed_at": old},
            {"id": "row-b", "company_id": "co-b", "status": "classifying", "classification_claimed_at": old},
        ],
        match=lambda method, path, body: method == "PATCH" and (body or {}).get("status") == "classification_failed",
    )
    alerts = []
    original, original_record = poj.supabase_request, poj.system_alerts.record
    poj.supabase_request = db
    poj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        poj.fail_stale_uploads("url", "key", now=now)
    finally:
        poj.supabase_request = original
        poj.system_alerts.record = original_record
    rows = {r["id"]: r for r in db.tables["onboarding_uploads"]}
    check("the row whose own mark-failed write failed is reported, not silently stuck forever",
          any("Could not mark" in a[1] for a, kw in alerts), alerts)
    check("that row is left 'classifying' (untouched), not left in some half-updated state",
          rows["row-a"]["status"] == "classifying", rows["row-a"])
    check("the OTHER stale row, queued after it, is still reached and marked failed - the sweep does "
          "not abort on the first row's own write failure",
          rows["row-b"]["status"] == "classification_failed", rows["row-b"])


def test_safe_update_alert_carries_company_id():
    # Finding 188 (2026-11-07): same gap, same fix shape, found independently
    # in this file's own _safe_update() - identical to extract_cv_fields.py's
    # sibling helper, fixed the same pass. `upload` is the full row dict
    # every real caller passes in (release_upload/fail_upload's own
    # wrapping lambdas), so company_id was always available, just never
    # included.
    alerts = []
    real_record = poj.system_alerts.record
    poj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        poj._safe_update(lambda: (_ for _ in ()).throw(RuntimeError("simulated write failure")),
                         {"id": "up1", "company_id": "c-safe-update"}, "release back to the queue")
    finally:
        poj.system_alerts.record = real_record
    check("the write failure raised its own alert", len(alerts) == 1, alerts)
    if alerts:
        ctx = alerts[0][1].get("context") or {}
        check("the alert carries the upload's own company_id", ctx.get("company_id") == "c-safe-update", ctx)


def test_process_upload_happy_path_writes_classified_with_every_result_field():
    db = FakeDB([{"id": "u1", "company_id": "co-1", "storage_path": "co-1/doc.pdf", "original_filename": "doc.pdf",
                 "status": "classification_requested"}])
    original_db, original_download, original_extract = poj.supabase_request, poj.storage_download, cd.extract_from_file
    poj.supabase_request = db
    poj.storage_download = lambda *a, **k: None
    cd.extract_from_file = lambda *a, **k: (
        {"document_kind": "cidb_certificate", "document_kind_reason": "heading match", "fields": {"grade": "7CE"}},
        ["a warning"],
        {"text_method": "native", "source_pages": 2, "source_text_chars": 400, "model": "claude-x", "usage": {}},
    )
    try:
        result = poj.process_upload("url", "key", db.tables["onboarding_uploads"][0], client_factory=lambda: object())
    finally:
        poj.supabase_request, poj.storage_download, cd.extract_from_file = original_db, original_download, original_extract
    check("process_upload returns True on a successful classification", result is True)
    row = db.tables["onboarding_uploads"][0]
    check("status moved all the way to classified", row["status"] == "classified", row)
    check("classification_error was cleared", row.get("classification_error") is None, row)
    results = db.tables.get("onboarding_document_results", [])
    check("exactly one onboarding_document_results row was written", len(results) == 1, results)
    if results:
        check("document_kind/fields/warnings were all recorded",
              results[0]["document_kind"] == "cidb_certificate" and results[0]["fields"] == {"grade": "7CE"}
              and results[0]["warnings"] == ["a warning"], results[0])


def test_process_upload_setup_error_releases_and_reraises_but_transient_error_releases_quietly():
    """Both 'not this upload's fault' exceptions release the row back to
    classification_requested - but SetupError re-raises (a missing API key
    stops this worker hammering every other queued upload with the same
    doomed call), while TransientError is swallowed so the loop carries on."""
    def _run(exc_cls):
        db = FakeDB([{"id": "u1", "company_id": "co-1", "storage_path": "co-1/doc.pdf",
                     "original_filename": "doc.pdf", "status": "classification_requested"}])
        original_db, original_factory = poj.supabase_request, None
        poj.supabase_request = db
        try:
            raised = False
            try:
                poj.process_upload("url", "key", db.tables["onboarding_uploads"][0],
                                   client_factory=lambda: (_ for _ in ()).throw(exc_cls("boom")))
            except exc_cls:
                raised = True
        finally:
            poj.supabase_request = original_db
        return db.tables["onboarding_uploads"][0]["status"], raised

    status, raised = _run(cd.TransientError)
    check("TransientError releases the row back to 'classification_requested'", status == "classification_requested", status)
    check("...and does not raise out of process_upload", raised is False)

    status, raised = _run(cd.SetupError)
    check("SetupError also releases the row back to 'classification_requested'", status == "classification_requested", status)
    check("...but DOES raise out of process_upload", raised is True)


def test_process_upload_catches_the_cvx_base_class_too_not_just_cds_own_subclass():
    """Standing QA/robustness review: classify_documents.py's own
    SetupError/TransientError (cd.SetupError/cd.TransientError) are
    subclasses of extract_cv_fields.py's (cvx.SetupError/cvx.TransientError)
    - `class SetupError(cvx.SetupError): pass`. But cd.default_llm_client()
    is a bare `return cvx.default_llm_client()` passthrough, and
    process_onboarding_jobs.py's own storage_download() wraps
    extract_cv_fields.storage_download() directly - BOTH raise the cvx.*
    BASE class, never the cd.* subclass. `except (cd.SetupError,
    cd.TransientError)` used to only match the narrower subclass (isinstance
    only works superclass<-subclass, not the reverse), so a raw cvx.*
    exception from either of those two real call sites fell through into
    the generic `except Exception` below instead - permanently marking the
    upload 'classification_failed' ("upload this file again") on a missing
    API key or a storage network blip, rather than leaving/releasing it
    queued for an automatic retry once the real cause clears. The sibling
    test right above this one already covers the cd.* subclass directly -
    this one is the real, reachable path that actually broke."""
    def _run(exc_cls):
        db = FakeDB([{"id": "u1", "company_id": "co-1", "storage_path": "co-1/doc.pdf",
                     "original_filename": "doc.pdf", "status": "classification_requested"}])
        original_db = poj.supabase_request
        poj.supabase_request = db
        try:
            raised = False
            try:
                poj.process_upload("url", "key", db.tables["onboarding_uploads"][0],
                                   client_factory=lambda: (_ for _ in ()).throw(exc_cls("boom")))
            except exc_cls:
                raised = True
        finally:
            poj.supabase_request = original_db
        return db.tables["onboarding_uploads"][0]["status"], raised

    status, raised = _run(poj.cvx.TransientError)
    check("cvx.TransientError (base class) also releases the row back to 'classification_requested'",
          status == "classification_requested", status)
    check("...and does not raise out of process_upload", raised is False)

    status, raised = _run(poj.cvx.SetupError)
    check("cvx.SetupError (base class) also releases the row back to 'classification_requested'",
          status == "classification_requested", status)
    check("...but DOES raise out of process_upload (so poll_once() stops the whole pass)", raised is True)


def test_poll_once_propagates_a_raw_cvx_setup_error_from_the_real_default_client_factory():
    """End-to-end version of the test above: with no client_factory override
    at all (poll_once()'s own real default, cd.default_llm_client), a
    missing ANTHROPIC_API_KEY must leave the queued upload untouched
    (classification_requested) and stop the whole pass - exactly the
    contract this module's own docstring promises ("nobody has to re-upload
    once a key is set"). Confirmed broken before this fix: poll_once()
    returned normally (handled=1) with the row wrongly marked
    classification_failed."""
    real_key = os.environ.pop("ANTHROPIC_API_KEY", None)
    db = FakeDB([{"id": "u1", "company_id": "co-1", "storage_path": "co-1/doc.pdf",
                 "original_filename": "doc.pdf", "status": "classification_requested"}])
    original_db = poj.supabase_request
    poj.supabase_request = db
    try:
        raised = False
        try:
            poj.poll_once("url", "key")
        except poj.cvx.SetupError:
            raised = True
    finally:
        poj.supabase_request = original_db
        if real_key is not None:
            os.environ["ANTHROPIC_API_KEY"] = real_key
    row = db.tables["onboarding_uploads"][0]
    check("a missing ANTHROPIC_API_KEY (the real default client_factory) stops the whole pass", raised is True)
    check("...and leaves the queued upload untouched, not permanently failed",
          row["status"] == "classification_requested" and row.get("classification_error") is None, row)


def test_process_upload_classification_failed_marks_the_row_failed_without_raising():
    db = FakeDB([{"id": "u1", "company_id": "co-1", "storage_path": "co-1/doc.pdf", "original_filename": "doc.pdf",
                 "status": "classification_requested"}])
    original_db = poj.supabase_request
    poj.supabase_request = db
    try:
        result = poj.process_upload("url", "key", db.tables["onboarding_uploads"][0],
                                    client_factory=lambda: (_ for _ in ()).throw(cd.ClassificationFailed("not readable")))
    finally:
        poj.supabase_request = original_db
    row = db.tables["onboarding_uploads"][0]
    check("process_upload returns True (handled, not a crash) on ClassificationFailed", result is True)
    check("status moves to classification_failed with the real reason",
          row["status"] == "classification_failed" and row.get("classification_error") == "not readable", row)


def test_process_upload_also_catches_cvx_extraction_failed_not_just_cds_own_classification_failed():
    """storage_download() (process_onboarding_jobs.py's own, which wraps
    extract_cv_fields.storage_download() directly) raises cvx.ExtractionFailed
    on a real HTTP error fetching the file from Storage (e.g. 404) - an
    entirely independent class from this module's own
    cd.ClassificationFailed, not a subclass of it. Before this fix, that fell
    through to the generic `except Exception` below, which still correctly
    marks the row failed but with a misleading 'unexpected error
    (ExtractionFailed)' message instead of storage_download()'s own clear,
    customer-facing reason."""
    db = FakeDB([{"id": "u1", "company_id": "co-1", "storage_path": "co-1/doc.pdf", "original_filename": "doc.pdf",
                 "status": "classification_requested"}])
    original_db, original_download = poj.supabase_request, poj.storage_download
    poj.supabase_request = db
    poj.storage_download = lambda *a, **k: (_ for _ in ()).throw(
        poj.cvx.ExtractionFailed("The uploaded file couldn't be fetched from storage (404). Upload it again."))
    try:
        result = poj.process_upload("url", "key", db.tables["onboarding_uploads"][0], client_factory=lambda: object())
    finally:
        poj.supabase_request, poj.storage_download = original_db, original_download
    row = db.tables["onboarding_uploads"][0]
    check("process_upload returns True (handled, not a crash) on cvx.ExtractionFailed", result is True)
    check("status moves to classification_failed with storage_download()'s own real reason, not a generic one",
          row["status"] == "classification_failed"
          and row.get("classification_error") == "The uploaded file couldn't be fetched from storage (404). Upload it again.",
          row)


def test_poll_once_does_not_abort_the_whole_pass_when_one_uploads_claim_fails():
    print("poll_once(): a crash on one upload's own claim does not skip every OTHER pending upload")
    # Finding (2026-11-04): process_upload()'s own claim_upload() sits
    # BEFORE its try block - so the only way an upload could still raise
    # here (other than a deliberate cd.SetupError, covered separately
    # below) is that claim call itself (a network blip, a 500). Before
    # this fix, that propagated straight out of poll_once()'s own for
    # loop, aborting the whole pass: every OTHER pending onboarding upload
    # was skipped that cycle too, not just the one whose claim failed -
    # same bug class as Finding 123 (run_bridges.py) and Finding 126
    # (extract_cv_fields.py).
    db = FakeDB([
        {"id": "upload-flaky", "company_id": "co-1", "status": "classification_requested"},
        {"id": "upload-ok", "company_id": "co-1", "status": "classification_requested"},
    ])
    original_db, original_process_upload = poj.supabase_request, poj.process_upload
    poj.supabase_request = db
    attempted = []

    def flaky_process_upload(url, key, upload, client_factory=None):
        attempted.append(upload["id"])
        if upload["id"] == "upload-flaky":
            raise RuntimeError("simulated transient Supabase failure while claiming upload-flaky")
        return True
    poj.process_upload = flaky_process_upload
    alerts = []
    real_record = poj.system_alerts.record
    poj.system_alerts.record = lambda *a, **kw: alerts.append((a, kw)) or "test-alert"
    try:
        n = poj.poll_once("url", "key")
    finally:
        poj.supabase_request, poj.process_upload = original_db, original_process_upload
        poj.system_alerts.record = real_record
    check("poll_once() returns the count of uploads it actually handled, no crash", n == 1, n)
    check("BOTH uploads were attempted - upload-ok was not skipped because upload-flaky's claim failed",
          sorted(attempted) == ["upload-flaky", "upload-ok"], attempted)
    check("the failing upload's own claim failure is reported as its own alert, not silently lost",
          any(a[0][0] == "onboarding_scan" and a[0][2] == "error" and "upload-flaky" in a[0][1] for a in alerts), alerts)


def test_poll_once_still_propagates_setup_error():
    print("poll_once(): a genuine SetupError from process_upload() still aborts the whole pass on purpose")
    db = FakeDB([{"id": "u1", "company_id": "co-1", "status": "classification_requested"}])
    original_db, original_process_upload = poj.supabase_request, poj.process_upload
    poj.supabase_request = db
    poj.process_upload = lambda url, key, upload, client_factory=None: (_ for _ in ()).throw(cd.SetupError("no API key"))
    try:
        raised = False
        try:
            poj.poll_once("url", "key")
        except cd.SetupError:
            raised = True
    finally:
        poj.supabase_request, poj.process_upload = original_db, original_process_upload
    check("SetupError still propagates out of poll_once(), not swallowed", raised is True)


def test_supabase_request_all_paginates_past_postgrests_own_db_max_rows_cap():
    print("supabase_request_all(): a table with more matching rows than PostgREST's own "
          "db-max-rows cap (same bug class as Finding 252/253 - process_general_jobs.py's "
          "Supabase.select(), process_pack_jobs.py's SupabaseRest.select(), process_narrative_jobs.py's/"
          "process_cv_jobs.py's own supabase_request() helper - Finding 252's own write-up had already "
          "named THIS file's fail_stale_uploads()/poll_once() reads as the identical bounded-queue shape "
          "through the same unfixed helper, and deliberately left them for Sarel's own future-scale "
          "judgment call rather than fixing them - resolved here for consistency with every other "
          "instance of this bug class already being closed unconditionally.")
    all_rows = [{"id": i} for i in range(2500)]

    def fake_req(url, key, method, path, body=None):
        qs = urllib.parse.parse_qs(path.split("?", 1)[1] if "?" in path else "")
        requested_limit = int(qs["limit"][0]) if "limit" in qs else 10**9
        offset = int(qs["offset"][0]) if "offset" in qs else 0
        return all_rows[offset: offset + min(requested_limit, 1000)] if method == "GET" else []

    original = poj.supabase_request
    poj.supabase_request = fake_req
    try:
        got = poj.supabase_request_all("https://example.test", "k", "onboarding_uploads?status=eq.classification_requested&select=*")
    finally:
        poj.supabase_request = original
    check("supabase_request_all() returns EVERY matching row, not just PostgREST's own first 1000-row page",
          len(got) == len(all_rows), f"got {len(got)} of {len(all_rows)}")
    check("rows come back in order, nothing dropped or duplicated across pages",
          [r["id"] for r in got] == list(range(2500)), [r["id"] for r in got[:3]] + ["..."])


def main():
    test_legit_double_dot_filename_is_not_rejected_by_the_guard()
    test_real_traversal_via_dotdot_segment_is_still_rejected()
    test_wrong_company_prefix_is_still_rejected()
    test_double_slash_is_still_rejected()
    test_claim_upload_is_atomic_a_second_claim_on_the_same_row_fails()
    test_fail_stale_uploads_marks_old_classifying_rows_failed_and_leaves_fresh_ones_alone()
    test_fail_stale_uploads_self_heals_a_row_whose_result_was_already_written()
    test_fail_stale_uploads_alerts_carry_company_id()
    test_fail_stale_uploads_survives_a_read_failure_checking_for_an_existing_result()
    test_fail_stale_uploads_survives_a_self_heal_write_failure()
    test_fail_stale_uploads_survives_a_mark_failed_write_failure()
    test_safe_update_alert_carries_company_id()
    test_process_upload_happy_path_writes_classified_with_every_result_field()
    test_process_upload_setup_error_releases_and_reraises_but_transient_error_releases_quietly()
    test_process_upload_catches_the_cvx_base_class_too_not_just_cds_own_subclass()
    test_poll_once_propagates_a_raw_cvx_setup_error_from_the_real_default_client_factory()
    test_process_upload_classification_failed_marks_the_row_failed_without_raising()
    test_process_upload_also_catches_cvx_extraction_failed_not_just_cds_own_classification_failed()
    test_poll_once_does_not_abort_the_whole_pass_when_one_uploads_claim_fails()
    test_poll_once_still_propagates_setup_error()
    test_supabase_request_all_paginates_past_postgrests_own_db_max_rows_cap()
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
