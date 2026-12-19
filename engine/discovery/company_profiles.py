"""
Every company's own fit profile, for scoring a discovered tender per company.

Sarel, 2026-10-17 (Hardcoded-Assumptions-Audit Q4): "It should score for all
companies in the app. Nothing must be klipcorp specific, they are just a
company, not a benchmark, treat all processing for all companies and not
specific to anything we upload as a sample."

So the national Discovery feed (watch_new_tenders.py) no longer reads one
shared profile JSON. It reads every company in the system and builds each
one's profile from that company's OWN rows - the same shape and the same
sources the intake/bridge path already used for one company
(engine/general/process_general_jobs.py, which now calls
profile_from_company_rows() below instead of its own copy):

  disciplines      union of the company's tagged Experience Library items
                   (experience_items.disciplines where tagged_at is set)
  has_cidb_grading companies.cidb_grading (0018)
  bee_level, black_ownership_pct   companies (0001)
  offices          company_offices (0015), else derived from the registered
                   address (assess_tender.offices_from_company)

`client` is anything with .select(table, filters) - the bridge's Supabase
REST client, or bridge_selftest.PsqlClient against a scratch Postgres.

A profile JSON file (config/test_companies/*.json, or a real company's
exported profile) is still accepted by profiles_from_files() - for a local run
without Supabase, and only ever as the profile of the company it names, never
as a stand-in for every company.
"""
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assess_tender  # noqa: E402


def profile_from_company_rows(client, company_id, company=None):
    """assess_tender's profile shape, from one company's own rows."""
    company = company or (client.select("companies", {"id": company_id}) or [{}])[0]
    items = client.select("experience_items", {"company_id": company_id})
    disciplines = sorted({d for i in items if i.get("tagged_at") for d in (i.get("disciplines") or [])})
    offices = [{k: o.get(k) for k in ("province", "district_municipality", "local_municipality", "town", "office_kind")}
               for o in client.select("company_offices", {"company_id": company_id})]
    if not offices:
        offices = assess_tender.offices_from_company({"registered_address": company.get("registered_address")})
    return {"disciplines": disciplines, "bee_level": company.get("bee_level"),
            "black_ownership_pct": company.get("black_ownership_pct"),
            "has_cidb_grading": bool(company.get("cidb_grading")), "offices": offices}


def all_company_profiles(client, include_test_companies=True, log=print):
    """[{company_id, legal_name, key, profile}] for every company in the
    system, synthetic test companies (companies.is_test_company, 0007)
    included. Sarel, 2026-10-17 (audit follow-up (a)): "Yes, let it for now,
    let it come up in the discovery results." include_test_companies=False
    (the watch's --exclude-test-companies) leaves them out again.

    One company's profile failing to build (a transient DB read error on
    its own experience_items/company_offices rows, found live via a direct
    repro) is logged and skipped, never fatal - the same "one bad X never
    stops the whole run" discipline gov_sources.fetch_all() and
    attach_scope_enrichment() already use. Before this, profile_from_company_rows()
    ran straight inside this loop with no guard: one company's own transient
    fetch failure raised uncaught, crashing this entire call before ANY
    company's profile was built - the whole national Discovery watch run lost
    for every company that cycle, not just the one with the failing read."""
    rows = client.select("companies")
    out = []
    for c in sorted(rows, key=lambda r: (r.get("legal_name") or "", r["id"])):
        if c.get("is_test_company") and not include_test_companies:
            continue
        try:
            profile = profile_from_company_rows(client, c["id"], c)
        except Exception as e:
            log(f"  WARNING: company profile for {c.get('legal_name') or c['id']} failed: {e}")
            continue
        out.append({"company_id": c["id"], "legal_name": c.get("legal_name"), "key": c["id"], "profile": profile})
    return out


def profile_fingerprint(profile):
    """sha256 of a profile's canonical JSON - recorded with each seen-store
    verdict (discovery_seen_releases.profile_fingerprint, 0038).
    watch_new_tenders.fan_out() re-scores a release for a company whose
    current fingerprint differs from the stored one (its profile changed
    since it was scored - Sarel, 2026-10-17)."""
    return hashlib.sha256(json.dumps(profile, sort_keys=True, default=str).encode()).hexdigest()


def profiles_from_files(paths):
    """[{company_id: None, legal_name, key, profile}] from profile JSON files,
    one entry per file, each the profile of the company that file names."""
    out = []
    for p in paths:
        data = json.load(open(p))
        legal = (data.get("company") or {}).get("legal_name") or os.path.splitext(os.path.basename(p))[0]
        out.append({"company_id": None, "legal_name": legal, "key": f"file:{legal}",
                    "profile": assess_tender.load_company_profile(p)})
    return out


class RestClient:
    """The slice of Supabase PostgREST the Discovery scripts need (select,
    upsert, insert), service-role key from the environment - same env vars and
    same urllib approach as every other engine/ writer. Never the anon key:
    discovered_opportunities has no client insert policy (0004)."""

    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    @classmethod
    def from_env(cls):
        url, key = os.environ.get("NEXT_PUBLIC_SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        return cls(url, key) if url and key else None

    def _req(self, method, path, body=None, prefer=None):
        import urllib.request
        import urllib.error
        h = {"apikey": self.key, "Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}
        if prefer:
            h["Prefer"] = prefer
        req = urllib.request.Request(self.url + "/rest/v1/" + path, method=method, headers=h,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                text = r.read()
                return json.loads(text) if text else []
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path.split('?')[0]} failed: {e.code} {e.read().decode(errors='replace')[:300]}")

    PAGE = 1000  # Supabase's PostgREST returns at most 1000 rows per request (max_rows)

    def select(self, table, filters=None, order=None, tie_breaker="id"):
        """filters: {column: value} -> eq; {column: [values]} -> in.(...)
        (each value double-quoted, so a contract number with a comma or a
        slash is one value - PostgREST's own quoting rule).

        Every page is read (limit/offset, PAGE rows at a time): Supabase caps
        one response at 1000 rows, and a seen store read that silently
        stopped at row 1000 would re-score and re-report everything after it.
        Pass `order` for a stable order across pages.

        QA pass, 2026-11-26 (Finding 513 - the same bug class Finding 511
        already fixed in watch_deadlines.supabase_request()): no `order` at
        all left pagination relying on Postgres's own default row order,
        which is explicitly undefined/unstable across repeated query
        executions with no ORDER BY - worse than a non-unique one. And when
        a caller DID pass an `order` of its own, it was used verbatim with
        no tie-breaker, exactly the gap Finding 511 closed for the other
        helper - real callers here pass genuinely non-unique columns
        (`tender_enrichment.py`'s `order="created_at.asc"` on `tenders` -
        many tenders discovered in the same batch run share an identical
        timestamp; `discovery_downgrades.py`'s `order="downgraded_at.asc"`).
        Reproduced directly against the real, unmodified function: a tied
        `created_at.asc` paged across a boundary returned rows
        `[1, 2, 2, 4, 5]` - row 3 skipped, row 2 duplicated. `id.asc` is now
        the default tie-breaker: appended to the caller's own order, or used
        alone when none was given.

        `tie_breaker`: this method is shared across many different tables,
        not all of which have an `id` column at all - found the SAME day
        this default was added (still the same QA pass), before the first
        version of this fix ever reached `main`: `digest_readiness_seen` and
        `deadline_reminders_seen` (0041, PK `(company_id, ...)`-shaped, no
        `id` column) and `discovery_seen_releases` (0038, PK
        `(company_id, release_key)`) are each read through this exact
        method (`daily_digest.py`'s `load_readiness_seen_db()`,
        `watch_deadlines.py`'s `load_seen_db()`, `watch_new_tenders.py`'s
        own seen-store read) - blindly appending `,id.asc` for these would
        have sent PostgREST an `order=` naming a column that does not exist
        on that table, 400ing every one of those three real reads the
        moment this fix landed, not just leaving the original tie-break gap
        half-closed. `taxonomy.py`'s two `discipline_categories` reads
        (`order="sort_order.asc"`/`"sort_order.desc"`) are the same problem
        with a different real fix available: that table's own PK is
        `slug` (text), not `id` - so those two callers pass
        `tie_breaker="slug"` instead of disabling it outright. Passing
        `tie_breaker=None` skips the forced append entirely - for a caller
        whose own `order` already names a column set that is unique on its
        own (typically the table's full composite PK, as for the three
        `company_id`-scoped seen-store reads above) there is nothing left
        to break the tie, so forcing one in would only risk referencing a
        column the table doesn't have. Every OTHER real caller of this
        method passes no `tie_breaker` at all and keeps the original,
        unchanged `id.asc` default - this is additive, not a behaviour
        change for any table that actually has an `id` column."""
        import urllib.parse

        def cond(k, v):
            if isinstance(v, (list, tuple)):
                vals = ",".join('"' + str(x).replace("\\", "\\\\").replace('"', '\\"') + '"' for x in v)
                return f"{k}=in.{urllib.parse.quote('(' + vals + ')', safe='')}"
            return f"{k}=eq.{urllib.parse.quote(str(v), safe='')}"
        parts = [cond(k, v) for k, v in (filters or {}).items()]
        parts.append("select=*")
        if tie_breaker:
            parts.append(f"order={order},{tie_breaker}.asc" if order else f"order={tie_breaker}.asc")
        elif order:
            parts.append(f"order={order}")
        out, offset = [], 0
        while True:
            page = self._req("GET", f"{table}?{'&'.join(parts)}&limit={self.PAGE}&offset={offset}")
            out += page
            if len(page) < self.PAGE:
                return out
            offset += self.PAGE

    def upsert(self, table, rows, on_conflict):
        return self._req("POST", f"{table}?on_conflict={on_conflict}", rows,
                         "return=representation,resolution=merge-duplicates")

    def insert(self, table, row):
        out = self._req("POST", table, row, "return=representation")
        return out[0] if out else None

    def update(self, table, filters, body):
        """PATCH rows matching eq filters (watch_tender_updates.mark_digested)."""
        import urllib.parse
        q = "&".join(f"{k}=eq.{urllib.parse.quote(str(v), safe='')}" for k, v in (filters or {}).items())
        return self._req("PATCH", f"{table}?{q}", body, "return=representation")

    def rpc(self, fn, args=None):
        """POST /rest/v1/rpc/<fn> (company_member_labels, 0033/0048)."""
        return self._req("POST", f"rpc/{fn}", args or {})

    def upload(self, bucket, path, data, content_type="application/octet-stream"):
        """Uploads raw bytes to Supabase Storage (not PostgREST - a separate
        /storage/v1/ endpoint, same service-role key). x-upsert overwrites a
        path already there, same as engine/general/process_general_jobs.py's
        Supabase.upload(), so a re-run that re-downloads a document never
        fails on "already exists". Used by
        engine/discovery/download_discovered_documents.py (migration 0071) -
        the only Discovery writer that needs Storage, not just PostgREST."""
        import urllib.request
        import urllib.error
        import urllib.parse
        h = {"apikey": self.key, "Authorization": f"Bearer {self.key}", "Content-Type": content_type,
             "x-upsert": "true"}
        req = urllib.request.Request(self.url + "/storage/v1/object/" + bucket + "/" + urllib.parse.quote(path),
                                     method="POST", headers=h, data=data)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                r.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"upload {bucket}/{path} failed: {e.code} {e.read().decode(errors='replace')[:300]}")


# ---------------------------------------------------------------------------
# Who a company member is, for the engine's reports (tender-update alerts,
# daily digest). company_members has only user_id; company_member_labels()
# (0033 - the Tender Workspace activity log's own lookup - answering the
# service role since 0048) gives each member's e-mail.
# ---------------------------------------------------------------------------

def member_labels(client, log=print):
    """{user_id: e-mail} from company_member_labels(). {} (and a warning) when
    the client has no RPC or the call fails - a report must still go out."""
    try:
        rows = client.rpc("company_member_labels", {}) or []
    except Exception as e:  # noqa: BLE001 - reported, not fatal
        log(f"WARNING: member e-mails could not be read (company_member_labels: {e}) - members shown without them.")
        return {}
    return {str(r["user_id"]): r.get("label") for r in rows if r.get("user_id")}


def member_entry(member, labels):
    """One company_members row as the reports show it: e-mail when known."""
    label = labels.get(str(member.get("user_id")))
    email = label if label and "@" in label else None
    return {"user_id": member.get("user_id"), "email": email,
            # company_member_labels() says 'a team member' when auth.users has
            # no e-mail; either way, never the raw user id.
            "label": email or "a team member (no e-mail found)",
            "tender_role": member.get("tender_role")}
