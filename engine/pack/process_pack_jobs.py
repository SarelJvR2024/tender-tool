"""
Bridge between the web app's pack_generation_jobs table
(app/supabase/migrations/0017_pack_generation_jobs.sql) and the real SANRAL
fill engines, via engine/pack/assemble_pack.py.

Same shape as engine/cv/process_cv_jobs.py, deliberately: the Tender
Workspace's "Generate submission pack" button only inserts a 'requested' row
(Vercel can't run Python or LibreOffice). This script - run by hand, cron, or
whatever scheduler drives process_cv_jobs.py - finds 'requested' rows, claims
each one (requested -> generating, conditional on it still being 'requested',
so two workers never build the same job), and then:

  1. reads the tender, the company, the tender pack and its confirmed
     positions, the people/projects, the blank SANRAL templates
     (tender_documents -> 'tender-documents' bucket: this company's own
     uploaded copy, else the buyer's shared one - never another company's
     upload, 0045), the vault documents
     ('company-documents'), and per position the newest ready generated CV
     (generated_cvs -> 'cv-documents') or else the person's newest as-is CV
     upload (cv_uploads);
  2. adapts those Supabase rows into the profile/pack shapes the CLI engines
     already read, and builds pack.yaml with engine/pack_generator/
     confirm_pack.py's own confirm() - so its human-confirmation gate
     (every position needs a confirmed person) still applies, here fed from
     tender_pack_assignments.confirmed_person_id;
  3. calls assemble_pack.build_submission_pack(), which runs the real
     fill_conventional/fill_tender, print_reports, fill_financial,
     run_forms_pipeline, fill_authority_letter and make_envelope_covers, and
     merges everything into one PDF with a contents page and page numbers;
  4. reads both merged PDFs back (pdf_merge.verify_pack) - the technical pack
     and the separate Envelope 2 (Financial) PDF; a job is only marked
     'ready' if the page count, the page-number stamps, the contents page
     entries and the bookmarks all check out in each;
  5. uploads both PDFs + filled workbooks + ACTIONS_TO_SIGN.md + manifest to
     'submission-packs' and marks the row 'ready' (or 'failed' with the
     reason - e.g. confirm_pack.py's or fingerprint.py's own refusal text),
     then fires the "Bid Pack Compilation Complete" email
     (engine/notify/send_pack_ready_email.py, notification-engine item B12).
     Standing review, 2026-11-06: B12 was built and wired into
     engine/general/process_general_jobs.py's own 'ready' branch (2026-10-27)
     and live-tested there, but never reached this, its structurally
     identical sibling on the SAME pack_generation_jobs table (engine=
     'sanral' vs 'general') - every company generating a SANRAL pack got no
     "your pack is ready" email at all, while a general-family pack already
     did. send_pack_ready_email() is called exactly the same way
     process_general_jobs.py already does: best-effort, never raises (its
     own docstring/try-except), so a problem sending this email can never
     turn a successfully-built pack into a failed job.

Every poll also records, per uploaded Technical workbook, SANRAL's Form B7
category and subcontracting matrix from its SETUP sheet
(tenders.sanral_b7_setup, sync_b7_setup) - and a pack job hard-stops when
Form B7 applies and the company hasn't answered it (sanral_b7.py).

Every poll also fills in tender_requirements for any tender whose blank
Technical workbook has been uploaded (Tender Workspace, tender_documents) but
whose key positions haven't been read yet: straight from that workbook's own
SETUP sheet (suggest_pack.read_required_positions - the same reader the pack
build's confirm gate uses), never guessed - per copy: a company's own upload
gives that company's positions only (0045). That is what lists the positions
on the Tender Workspace's Key positions card for a person to confirm.

And every poll scores each of the company's people against each of those
positions with suggest_pack.score_candidate() - the existing scorer, the one
generate_cv.py also uses - and stores the ranking on
tender_pack_assignments.candidate_scores (0031). The Key positions card narrows
it to the people tagged for the position's role and shows the best one as the
suggestion, plus up to two alternatives (sync_position_suggestions). Nothing is
confirmed by this: confirmed_person_id is only ever set by a person.

Same CLI contract as process_cv_jobs.py: one-shot (process whatever is queued,
then exit) is the default and `--once` says so explicitly - that is what
engine/worker/run_bridges.py calls; `--loop` keeps polling via the shared
engine/worker/poll_loop.py.

Usage:
    python3 engine/pack/process_pack_jobs.py [--once | --loop [--interval S] [--max-cycles N]]
                                             [--work-dir DIR] [--keep]
Env: NEXT_PUBLIC_SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY (service role - this
runs outside RLS, like every other engine/ writer).
"""
import os
import re
import sys
import json
import shutil
import argparse
import datetime
import tempfile
import urllib.parse
import urllib.request
import urllib.error

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE_DIR = os.path.abspath(os.path.join(HERE, ".."))
for p in (ENGINE_DIR, os.path.join(ENGINE_DIR, "pack_generator"), os.path.join(ENGINE_DIR, "cv"),
          os.path.join(ENGINE_DIR, "worker"), os.path.join(ENGINE_DIR, "notify"), HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import confirm_pack  # noqa: E402
from suggest_pack import read_required_positions, score_candidate, is_managerial  # noqa: E402
from sanral_fill import Workbook  # noqa: E402
import sanral_b7  # noqa: E402
from assemble_pack import build_submission_pack  # noqa: E402
from pdf_merge import verify_pack, SAST  # noqa: E402
from poll_loop import poll_forever, DEFAULT_INTERVAL_SECONDS, system_alerts  # noqa: E402
from send_pack_ready_email import send_pack_ready_email  # noqa: E402

DEFAULT_WORK_DIR = os.path.join(ENGINE_DIR, "..", "out", "pack_jobs")
# Same literal default as engine/general/process_general_jobs.py's own
# APP_URL - the link send_pack_ready_email()'s template points the reader
# back to the Tender Workspace with.
APP_URL = os.environ.get("APP_URL") or "https://tender-ready.vercel.app"
# pack_generation_jobs is the one job queue for every engine (unified-queue
# migration): this bridge takes only the SANRAL rows; engine = 'general' rows
# belong to engine/general/process_general_jobs.py.
ENGINE = "sanral"

# tender_documents.doc_type -> file name the engines expect (fill_docx_forms.py /
# run_forms_pipeline.py read these exact names from one directory).
FORM_FILES = {
    "a_forms": "A_Forms.docx",
    "c111_form_of_offer": "C.1.1.1_Form_of_Offer.docx",
    "c123_contract_data": "C.1.2.3_Contract_Data.docx",
}

# companies.<column> holding each vault document's uploaded copy (0014), keyed
# the way assemble_pack.VAULT_ORDER / ISO_KEY name them, with its expiry column.
VAULT_COLUMNS = {
    "sars_tcs_pin": ("sars_tcs_pin_document_path", "sars_tcs_pin_expiry"),
    "bee_proof": ("bee_proof_document_path", "bee_proof_expiry"),
    "pi_insurance": ("pi_insurance_document_path", "pi_insurance_expiry"),
    "bank_letter": ("bank_confirmation_letter_path", "bank_confirmation_letter_valid_until"),
    "coid_letter": ("coid_letter_document_path", "coid_letter_of_good_standing_expiry"),
    "iso_9001": ("iso_9001_document_path", "iso_9001_expiry"),
}

CONTENT_TYPES = {".pdf": "application/pdf", ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
                 ".md": "text/markdown", ".json": "application/json"}


# ============================================================================
# Supabase access (REST + Storage, service role) - same env vars and request
# pattern as process_cv_jobs.py / write_admin_harness_results.py. Kept behind
# a small interface so engine/pack/bridge_selftest.py can drive the exact same
# process_job() against a locally replayed schema.
# ============================================================================

NOT_NULL = object()


class SupabaseRest:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def _req(self, method, path, body=None, headers=None, raw=None):
        h = {"apikey": self.key, "Authorization": f"Bearer {self.key}"}
        h.update(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(f"{self.url}{path}", data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path} failed: {e.code} {e.read().decode()[:300]}")

    @staticmethod
    def _filters(filters):
        parts = []
        for col, v in (filters or {}).items():
            if v is NOT_NULL:
                parts.append(f"{col}=not.is.null")
            elif isinstance(v, (list, tuple)):
                parts.append(f"{col}=in.({','.join(urllib.parse.quote(str(x)) for x in v)})")
            else:
                parts.append(f"{col}=eq.{urllib.parse.quote(str(v))}")
        return parts

    PAGE = 1000  # PostgREST's own db-max-rows cap on a response with no explicit
                 # limit/offset (same cap already fixed for .select()/.rpc() reads
                 # across app/ - QA-Edge-Case-Findings.md Findings 249-251; never
                 # fixed here, since this file's own select() is Python, over the
                 # same REST endpoint, not a direct Postgres connection - see
                 # company_profiles.RestClient's own select(), the one place in
                 # engine/ that already paginates this exact way). Several call
                 # sites below read tables with no per-company scope at all
                 # (tender_documents by doc_type, or tender_requirements with no
                 # filter whatsoever in sync_position_suggestions()) - genuinely
                 # unbounded, cross-tenant, growing tables. Finding 252.

    def select(self, table, filters=None, order=None):
        parts = ["select=*"] + self._filters(filters) + ([f"order={order}"] if order else [])
        out, offset = [], 0
        while True:
            page = json.loads(self._req(
                "GET", f"/rest/v1/{table}?{'&'.join(parts)}&limit={self.PAGE}&offset={offset}") or b"[]")
            out += page
            if len(page) < self.PAGE:
                return out
            offset += self.PAGE

    def insert(self, table, row):
        out = self._req("POST", f"/rest/v1/{table}", row,
                        {"Content-Type": "application/json", "Prefer": "return=representation"})
        return (json.loads(out or b"[]") or [None])[0]

    def update(self, table, filters, body):
        q = self._filters(filters)
        out = self._req("PATCH", f"/rest/v1/{table}?{'&'.join(q)}", body,
                        {"Content-Type": "application/json", "Prefer": "return=representation"})
        return json.loads(out or b"[]")

    def rpc(self, fn, args=None):
        # Same shape as engine/general/process_general_jobs.py's own
        # Supabase.rpc() - send_pack_ready_email() calls company_notification_
        # recipients/claim_notification/record_notification_sent through this.
        out = self._req("POST", f"/rest/v1/rpc/{fn}", args or {},
                        {"Content-Type": "application/json"})
        return json.loads(out or b"[]")

    def upsert(self, table, rows, on_conflict):
        # Same shape as engine/general/process_general_jobs.py's own
        # Supabase.upsert() - process_job() calls this for field_provenance,
        # the SAME way its general-family sibling already does.
        out = self._req("POST", f"/rest/v1/{table}?on_conflict={on_conflict}", rows,
                        {"Prefer": "return=representation,resolution=merge-duplicates"})
        return json.loads(out) if out else []

    def download(self, bucket, path, dest):
        data = self._req("GET", f"/storage/v1/object/{bucket}/{urllib.parse.quote(path)}")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)
        return dest

    def upload(self, bucket, path, local, content_type):
        with open(local, "rb") as f:
            self._req("POST", f"/storage/v1/object/{bucket}/{urllib.parse.quote(path)}", raw=f.read(),
                      headers={"Content-Type": content_type, "x-upsert": "true"})

    def remove(self, bucket, paths):
        """Deletes one or more objects already uploaded to Storage, via
        Supabase's own bulk-delete endpoint (DELETE <url>/storage/v1/object/
        <bucket>, body {"prefixes": [...]}) - same endpoint and shape as
        engine/cv/process_cv_jobs.py's own module-level storage_remove()
        (Finding 396). Standing review, 2026-11-11 (Finding 397): used by
        process_job()'s own except block below to clean up whatever of this
        job's pdf/financial_pdf/manifest/field_provenance files already
        reached the 'submission-packs' bucket before a LATER step in the
        SAME job (a later upload in the same loop, the field_provenance
        upsert, or the final 'ready' PATCH) then failed. Before this, every
        one of those already-uploaded files was orphaned forever: the
        'ready' PATCH that would have recorded their paths on the
        pack_generation_jobs row never ran, and no other code in this repo
        ever sweeps the submission-packs bucket for orphans (confirmed by
        grep: process_general_jobs.py's own PACK_BUCKET ('submission-packs',
        shared with this bridge) has the identical gap - its own upload
        loop/provenance-upsert/'ready' update can fail after uploads too,
        with no cleanup of its own either - tracked separately, not fixed
        here, since this file's own SupabaseRest class and this file's own
        general-family sibling's Supabase class are two independent client
        implementations)."""
        self._req("DELETE", f"/storage/v1/object/{bucket}", {"prefixes": paths},
                  headers={"Content-Type": "application/json"})


# ============================================================================
# Adapters: Supabase rows -> the profile/pack shapes the CLI engines read.
# The inverse of engine/seed_supabase_company.py's mapping.
# ============================================================================

def _num(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def adapt_company(row):
    pi = None
    if row.get("pi_insurance_cover_zar") is not None and row.get("pi_insurance_policy_number"):
        # Each of these 4 columns is independently nullable (migration 0014,
        # no check constraint tying them together) - a company can genuinely
        # have the cover amount and policy number on file with the insurer
        # name or expiry date still blank. period_from already got its own
        # "not on file" placeholder for this exact reason; insurer/period_to
        # didn't, so a real company in that shape had the literal word "None"
        # printed into a field_provenance entry marked log.confirmed() below -
        # the same "prints the word None" bug class as Finding 49, just in a
        # new field. QA pass, 2026-10-25.
        pi = {"insurer": row.get("pi_insurance_insurer") or "(insurer not on file)",
              "policy_number": row["pi_insurance_policy_number"],
              "limit_of_indemnity_zar": _num(row["pi_insurance_cover_zar"]),
              "period_from": "(start date not on file)",
              "period_to": row.get("pi_insurance_expiry") or "(expiry not on file)"}
    return {
        "legal_name": row["legal_name"],
        "csd_trading_name": row.get("csd_trading_name"),
        "cipc_registration_number": row.get("cipc_registration_number") or "",
        "vat_number": row.get("vat_number"),
        "income_tax_number": row.get("income_tax_number"),
        "paye_number": row.get("paye_number"),
        "csd_supplier_number": row.get("csd_supplier_number"),
        "coid_registration_number": row.get("coid_registration_number"),
        "coid_letter_of_good_standing_number": row.get("coid_letter_of_good_standing_number"),
        "coid_letter_of_good_standing_expiry": row.get("coid_letter_of_good_standing_expiry"),
        "bee_level": row.get("bee_level"),
        "black_ownership_pct": _num(row.get("black_ownership_pct")),
        "bee_procurement_recognition_pct": _num(row.get("bee_procurement_recognition_pct")),
        "status": row.get("status"),
        "bee_proof_type": row.get("bee_proof_type"),
        "bee_proof_expiry": row.get("bee_proof_expiry"),
        "sars_tcs_pin": row.get("sars_tcs_pin"),
        "sars_tcs_pin_expiry": row.get("sars_tcs_pin_expiry"),
        "professional_indemnity_insurance": pi,
        "iso_9001": {"certified": row.get("iso_9001_certified"),
                     "certificate_number": row.get("iso_9001_certificate_number"),
                     "expiry": row.get("iso_9001_expiry")},
        "registered_address": row.get("registered_address") or "",
        "postal_address": row.get("postal_address"),
        # 0018 company contact columns - C.1.2.3 "Telephone" (company) reads these.
        "telephone": row.get("telephone"),
        "cellphone": row.get("cellphone"),
        "email": row.get("email"),
        "head_office_per_form_b3": row.get("head_office"),
        "other_offices": row.get("other_offices"),
        "ecsa_registered_staff_count": row.get("ecsa_registered_staff_count"),
        "sacpcmp_registered_staff_count": row.get("sacpcmp_registered_staff_count"),
        "total_employees": row.get("total_employees"),
        "typical_jv_share_pct": _num(row.get("typical_jv_share_pct")),
        "bank": {"bank_name": row.get("bank_name"), "branch_code": row.get("bank_branch_code"),
                 "confirmation_letter_date": row.get("bank_confirmation_letter_date")},
        "director": {"name": row.get("director_name") or ""},
    }


def adapt_person(row, projects):
    return {
        "name": row["name"],
        "id_number": row.get("id_number") or "",
        "description": row.get("description") or "",
        "role": row.get("role"),
        "signatory_capacity": row.get("signatory_capacity"),
        "phone": row.get("phone") or "",
        "email": row.get("email"),
        "employment_status": row.get("employment_status"),  # 0036; null = not recorded
        "qualifications": {k: row.get(k) for k in (
            "ecsa_level", "ecsa_number", "ecsa_date", "sacpcmp_number", "sacpcmp_date", "highest_level",
            "highest_description", "highest_institution", "highest_graduated", "initial_description",
            "initial_institution", "initial_graduated",
            # 0040: SACNASP/SAGC - process_cv_jobs.py's own adapt_person_row() already reads these
            # for the standalone CV path; this SANRAL-pack adapter never did, so a geologist's/
            # surveyor's real SACNASP/SAGC registration (exactly what SANRAL C3.1.11 asks for, per
            # 0050's own held_registrations comment) never reached a generated SANRAL pack's B2.1 at
            # all, standing review 2026-11-03.
            "sacnasp_category", "sacnasp_number", "sacnasp_expiry",
            "sagc_category", "sagc_number", "sagc_expiry")},
        "projects": [{
            "client_and_number": p["client_and_number"],
            "client_type": p.get("client_type"),
            "project_type": p.get("project_type"),
            "position_code": p.get("position_code"),
            "position_held": p.get("position_held"),
            "value_rm": _num(p.get("value_rm")),
            "contact": p.get("contact_name"),
            "contact_phone": p.get("contact_phone"),
            "contact_email": p.get("contact_email"),
            "start": p.get("start_date"),
            "end": p.get("end_date"),
        } for p in projects],
    }


UPDATE_KINDS = ("addendum", "clarification", "revised_document")


def tender_updates_on_record(client, tender_id):
    """Addenda / clarifications / revised documents the tender-updates watch
    recorded for this tender (tender_watched_documents, 0039; baseline rows
    are what was published at discovery), for Form A16. [] = watched, none
    recorded; None = couldn't be read."""
    try:
        rows = client.select("tender_watched_documents", {"tender_id": tender_id, "baseline": "false"},
                             order="date_published.asc.nullslast")
    except Exception:  # noqa: BLE001 - not readable here: A16 says "list by hand"
        return None
    return [{"date": (r.get("date_published") or r.get("first_seen_at") or "")[:10] or None,
             "title": r.get("title") or r.get("summary")}
            for r in rows if r.get("kind") in UPDATE_KINDS]


def directors_on_record(client, company_id):
    """The company's directors / members from its own register
    (company_principals, 0050: role director or both) for C.1.2.3's "Name of
    Partners, Members or Directors" table - name, appointment date, position,
    and the professional registration number of a linked person (ECSA, else
    SACPCMP). [] = register empty; None = couldn't be read (the filler then
    falls back to companies.director_name)."""
    try:
        rows = client.select("company_principals", {"company_id": company_id}, order="created_at.asc")
    except Exception:  # noqa: BLE001 - not readable here: the single director_name row is used
        return None
    rows = [r for r in rows if r.get("role") in ("director", "both")]
    linked = [r["person_id"] for r in rows if r.get("person_id")]
    people = {}
    if linked:
        try:
            people = {p["id"]: p for p in client.select("people", {"id": linked, "company_id": company_id})}
        except Exception:  # noqa: BLE001
            people = {}
    out = []
    for r in rows:
        person = people.get(r.get("person_id")) or {}
        out.append({"name": r.get("full_name"), "appointed_on": r.get("appointed_on"), "designation": r.get("position"),
                    "registration_number": person.get("ecsa_number") or person.get("sacpcmp_number")})
    return out


def _strip_nulls_for_confirm(proj):
    # confirm_pack.py checks `"client_type" not in proj` - a key present with a
    # None value would slip past that check and reach the filler as None. Drop
    # the None-valued keys so the real gate sees them as missing.
    return {k: v for k, v in proj.items() if v is not None}


# ============================================================================
# One job
# ============================================================================

def _ts():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def own_path(path, company_id, what):
    """A storage path read off a row the client can write, checked before the
    service role downloads it: it must sit under this company's own folder
    ("<company_id>/..."). The service-role key bypasses Storage RLS, so
    without this a row pointing at another company's file would copy that
    file into this company's pack (POPIA-Security-Audit.md; migration 0043
    adds the same rule as a CHECK on every such column)."""
    p = path or ""
    if not p.startswith(f"{company_id}/") or ".." in p or "//" in p:
        raise ValueError(f"{what}: the stored file path is not under this company's own folder - refusing to read it. "
                         "Upload the document again on its page.")
    return p


def load_document_templates(client, company_id, dest_dir):
    """{document_type: template} from the company's company_document_templates
    rows (0037), in the shape engine/company_documents.produce() takes. An
    uploaded copy that can't be fetched is passed with path None, so the pack
    says so instead of silently leaving the document out. A document type with
    no row is simply absent = "not set up"."""
    out = {}
    for row in client.select("company_document_templates", {"company_id": company_id}):
        t = {"mode": row["mode"], "guideline": row.get("guideline"),
             "original_filename": row.get("original_filename")}
        if row["mode"] == "uploaded":
            own_path(row["storage_path"], company_id, f"Company document '{row['document_type']}'")
            try:
                t["path"] = client.download("company-documents", row["storage_path"],
                                            os.path.join(dest_dir, row["document_type"],
                                                         os.path.basename(row["storage_path"])))
            except RuntimeError:
                t["path"] = None
        out[row["document_type"]] = t
    return out


def template_paths(rows, company_id):
    """{doc_type: storage_path} for one company from a tender's
    tender_documents rows. company_id null = the shared copy (registered by
    the service role from the buyer's own published documents); otherwise a
    company's own upload, used by that company only. The service role sees
    every company's rows, so this is where "only your own" is enforced:
    another company's upload may be its filled-in workbook (0045)."""
    out = {}
    for d in sorted(rows, key=lambda d: d.get("company_id") is not None):  # shared first, own overrides
        if d.get("company_id") in (None, company_id):
            out[d["doc_type"]] = d["storage_path"]
    return out


PLAN_KEYS = ("mode", "waiver_quote", "targeted_enterprises", "comments")


def subcontracting_plan_for(client, company_id, tender_id):
    """This company's own Form B7 answer for this tender (migration
    tender_subcontracting_plans), in sanral_b7.py's plan shape, or None."""
    rows = client.select("tender_subcontracting_plans", {"company_id": company_id, "tender_id": tender_id})
    if not rows:
        return None
    plan = {k: rows[0].get(k) for k in PLAN_KEYS}
    plan["targeted_enterprises"] = plan.get("targeted_enterprises") or []
    return plan


def pack_suggestions_positions(required, by_code, people, index_of):
    """pack_suggestions.json's "positions" dict: one entry per position this
    tender's OWN SETUP sheet currently requires (`required`), never every row
    `by_code` happens to hold. tender_pack_assignments keeps one row per
    position_code for the pack's whole lifetime (0001's unique constraint is
    (tender_pack_id, position_code), no delete on re-upload), so a company
    that re-attaches a different/corrected Technical workbook - fewer or
    differently-coded positions than an earlier one - leaves a stale,
    still-confirmed row for a position the CURRENT workbook no longer asks
    for. Iterating by_code.items() (pre-fix) picked that row up too and
    crashed with a KeyError: index_of/people are built from `required` alone
    (line ~505), so a stale position's confirmed_person_id is never in
    either. Real incident, 2026-10-28: Mzansi's SANRAL pack-assembly test hit
    this exact case (a leftover "RE" assignment from an earlier seed, the
    freshly-uploaded workbook asking only for PL/DS1)."""
    return {p["code"]: {"candidates": [{"person_id": f"person_{index_of[by_code[p['code']]['confirmed_person_id']]}",
                                        "name": people[by_code[p["code"]]["confirmed_person_id"]]["name"],
                                        "specialism_warning": bool(by_code[p["code"]].get("specialism_warning"))}]}
            for p in required if by_code.get(p["code"], {}).get("confirmed_person_id")}


def _suggested_person_label(assignment, index_of):
    """pack_selections.yaml's own "suggested_person" for one position
    (confirm_pack.py's own override-detection input: `if sel.get(
    "suggested_person") and person_id != sel["suggested_person"]`).

    Finding 167, 2026-11-07: this used to be `f"person_{index_of[sid]}"
    if sid in index_of else None` - but `index_of` is built (below, from
    `person_ids`) only from the signatory and each position's CONFIRMED
    person, never from a suggestion the human did NOT accept. So the ONE
    case this field exists to flag - a real override, where
    suggested_person_id differs from confirmed_person_id - is exactly the
    case where `sid in index_of` is usually false (the suggested-but-not-
    chosen person's row was never fetched into this job's own reduced
    people/index_of set), silently producing `suggested_person: None` and
    so a `pack.yaml` `_provenance.overrides` that always read "none - every
    position was assigned its top-suggested candidate", even when it
    wasn't. `confirm_pack.confirm()` never looks `suggested_person` up in
    its own `people` map (profile.json's key_people) - it only compares it
    to `confirmed_person` for equality and then prints/stores both as raw
    strings - so a label that doesn't resolve to a real "person_N" index
    still correctly flags the override; it is just a less pretty string in
    an already-internal note. Zero effect either way on the generated
    pack's own content (key_persons/pack_people are built from
    confirmed_person_id alone - never read this field) or on the Tender
    Workspace (it already shows "AI suggested X, you chose Y" straight
    from these same tender_pack_assignments columns) - this only fixes
    pack.yaml's own ephemeral, nothing-else-reads-it override bookkeeping."""
    sid = assignment.get("suggested_person_id")
    if not sid:
        return None
    return f"person_{index_of[sid]}" if sid in index_of else sid


def cv_download_target(work, code, g, u):
    """Which CV to use for a confirmed position (the newest ready generated
    CV if its PDF conversion actually succeeded, else the newest as-is
    upload) and where `gather()` should download it to locally. Extracted
    out of `gather()`'s own CV loop so this choice - and Finding 311's own
    fix below - is unit-testable without `gather()`'s much larger set of
    requirements (a real xlsm SETUP sheet, a confirmed signatory, B7, etc).

    Finding 311, standing review 2026-11-10: the as-is branch used to build
    its local destination filename from `u["original_filename"]` - raw,
    free-text, and NEVER length-capped on the TypeScript side (only the
    real storage path is, via safeFileName.ts's own `.slice(0, 120)` - see
    app/app/my-cv/actions.ts's/app/app/people/actions.ts's own CV-upload
    actions, which all set `original_filename: file.name` verbatim). An
    extremely long original_filename - the identical crafted-multipart-POST
    reachability Finding 306 already confirmed for company_documents.py's
    OWN unbounded-filename bug - crashed this with `OSError: File name too
    long` the instant `download()` tried to open the local destination,
    which (same as Finding 306) has no try/except around this call in
    `gather()`'s own loop, failing the whole SANRAL pack job rather than
    just that one CV. Its sibling branch immediately above (the `g` /
    generated-CV case) was never at risk - `storage_path_pdf` is an
    engine-written path, already safe - and its own general-engine sibling
    (process_general_jobs.py's run_pack(), the non-SANRAL pack build) never
    had this bug either: it already builds its local filename from
    `up[0]["storage_path"]`, not `original_filename`. This now does the
    same, for the same reason: `storage_path` is what safeFileName.ts
    actually sanitized and bounded before it was ever written to storage."""
    if g:
        return ("cv-documents", g["storage_path_pdf"],
                os.path.join(work, "cvs", code, os.path.basename(g["storage_path_pdf"])),
                f"generated {g['format']}/{g['detail']}, tender-specific")
    if u:
        return ("cv-documents", u["storage_path"],
                os.path.join(work, "cvs", code, os.path.basename(u["storage_path"])),
                "uploaded CV, used as-is")
    return None


def gather(client, job, work):
    """Downloads/reads everything for one job into `work`. Returns the kwargs
    for build_submission_pack() plus the path of the confirmed pack.yaml."""
    tender = (client.select("tenders", {"id": job["tender_id"]}) or [None])[0]
    if not tender:
        raise ValueError("tender not found")
    company = (client.select("companies", {"id": job["company_id"]}) or [None])[0]
    if not company:
        raise ValueError("company not found")
    pack_rows = client.select("tender_packs", {"id": job["tender_pack_id"]})
    if not pack_rows or pack_rows[0]["company_id"] != job["company_id"] or pack_rows[0]["tender_id"] != tender["id"]:
        raise ValueError("tender pack not found for this company")
    if tender.get("owner_company_id") not in (None, job["company_id"]):
        raise ValueError("tender not found")  # another company's private tender (0024)
    tender_pack = pack_rows[0]

    # Blank SANRAL templates for this tender: this company's own upload, else
    # the shared copy from the buyer's published documents - never another
    # company's upload (0045; POPIA-Security-Audit.md "Shared templates").
    docs = template_paths(client.select("tender_documents", {"tender_id": tender["id"]}), company["id"])
    if "technical_xlsm" not in docs:
        raise ValueError("Your company has not uploaded this tender's blank Technical Submission workbook yet "
                         "(Blank tender templates card) - nothing to fill.")
    missing_forms = [t for t in FORM_FILES if t not in docs]
    if missing_forms:
        raise ValueError(f"Blank returnable forms not uploaded by your company for this tender: {', '.join(missing_forms)}")
    tpl_dir = os.path.join(work, "templates")
    technical = client.download("tender-documents", docs["technical_xlsm"], os.path.join(tpl_dir, "technical.xlsm"))
    financial = (client.download("tender-documents", docs["financial_xlsm"], os.path.join(tpl_dir, "financial.xlsm"))
                 if "financial_xlsm" in docs else None)
    forms_dir = os.path.join(tpl_dir, "forms")
    for doc_type, fname in FORM_FILES.items():
        client.download("tender-documents", docs[doc_type], os.path.join(forms_dir, fname))

    # Confirmed positions vs. what the template's own SETUP sheet requires.
    assignments = client.select("tender_pack_assignments", {"tender_pack_id": tender_pack["id"]})
    required, _alts = read_required_positions(Workbook(technical))
    by_code = {a["position_code"]: a for a in assignments}
    unassigned = [p["code"] for p in required if not (by_code.get(p["code"]) or {}).get("confirmed_person_id")]
    if unassigned:
        raise ValueError(f"No confirmed key person for position(s) {', '.join(unassigned)} required on this "
                         "tender's SETUP sheet - confirm one for each before generating the pack.")

    # Form B7 (Targeted Enterprise subcontracting): the company's own answer
    # (tender_subcontracting_plans), checked against what THIS template's
    # SETUP sheet says (category + SANRAL's matrix) and the company's size.
    # Same hard stop as an unconfirmed position: a B7 that applies (or can't
    # be ruled out) is never generated blank or from a default.
    b7_plan = subcontracting_plan_for(client, company["id"], tender["id"])
    b7_applies = sanral_b7.applicability(sanral_b7.read_setup(Workbook(technical)), company.get("status"), b7_plan)
    if b7_applies["needs_plan"] and not b7_plan:
        raise ValueError("Form B7 (subcontracting to Targeted Enterprises) applies to this tender and hasn't been "
                         f"answered: {b7_applies['reason']}. Give your subcontracting plan on the Tender Workspace "
                         "(Form B7 card) - or, if the tender's own Book 1 says B7 is not required, record that there "
                         "- before generating the pack.")
    if b7_plan:
        b7_errors, _ = sanral_b7.check_plan(b7_plan, b7_applies)
        if b7_errors:
            raise ValueError("Form B7 subcontracting plan: " + "; ".join(b7_errors)
                             + " - correct it on the Tender Workspace (Form B7 card).")

    # People: the signatory first (fill_docx_forms.py / fill_a_forms.py read
    # key_people[0] as the signatory), then every confirmed key person.
    signatories = [p for p in client.select("people", {"company_id": company["id"],
                                                       "signatory_capacity": NOT_NULL}, order="created_at.asc")]
    if not signatories:
        raise ValueError("No person at this company has a signatory capacity set (People page) - the "
                         "Form of Offer, A-Forms and authority letter need a named signatory.")
    # Who signs THIS bid: the tender's own answer when one is recorded
    # (tender_answers 'signatory_person_id', the general flow's "Who signs
    # this bid?"), else the company's first signatory. Form-Field-Audit
    # 2026-10-18: it used to be the first signatory, silently - right for a
    # company with one signatory (Klipcorp), a guess for one with several.
    pack_notes = []
    signatory = signatories[0]
    try:
        chosen = client.select("tender_answers", {"company_id": company["id"], "tender_id": tender["id"],
                                                  "field_key": "signatory_person_id"})
    except Exception:  # noqa: BLE001 - an unreadable answer leaves the default + its note
        chosen = []
    chosen_id = (chosen[0].get("value") if chosen else None) or None
    if chosen_id and any(s["id"] == chosen_id for s in signatories):
        signatory = next(s for s in signatories if s["id"] == chosen_id)
    elif len(signatories) > 1:
        others = ", ".join(f"{s['name']} ({s['signatory_capacity']})" for s in signatories[1:])
        pack_notes.append(f"Signatory: {signatory['name']} ({signatory['signatory_capacity']}) signs every form in this "
                          f"pack because they were the first person given a signatory capacity - {others} can also "
                          "sign. Nothing on this tender says who signs; regenerate after choosing if it should be "
                          "someone else.")
    person_ids = [signatory["id"]] + [by_code[p["code"]]["confirmed_person_id"] for p in required]
    person_ids = list(dict.fromkeys(person_ids))
    # This company's people only: confirmed_person_id is written by the client
    # and the service role sees every company's people (POPIA-Security-Audit).
    people = {r["id"]: r for r in client.select("people", {"id": person_ids, "company_id": company["id"]})}
    foreign = [p["code"] for p in required if by_code[p["code"]]["confirmed_person_id"] not in people]
    if foreign:
        raise ValueError(f"The person confirmed for position(s) {', '.join(foreign)} is not one of this company's people "
                         "- confirm someone from your own People list for each before generating the pack.")
    projects = client.select("projects", {"person_id": person_ids, "company_id": company["id"]},
                             order="end_date.desc.nullslast")
    key_people, index_of = [], {}
    for pid in person_ids:
        prj = [p for p in projects if p["person_id"] == pid]
        index_of[pid] = len(key_people)
        key_people.append(adapt_person(people[pid], prj))

    # Which actual key_people entry holds the PL and which holds the DS -
    # fill_docx_forms.py's C.1.2.3 key-person table rows need this; the
    # signatory above is a separate person whenever the company's signatory
    # isn't also tendered for a position (any company bigger than a
    # one-person consultancy). Keyed by base position code ("DS1" -> "DS")
    # so the one Design Specialist row matches whichever DS slot the
    # template asks for; first match wins if a tender ever asks for more
    # than one DS position (Conventional Book 1 templates seen so far ask
    # for exactly one).
    role_people = {}
    for p in required:
        base = re.sub(r"\d+$", "", p["code"].strip().upper())
        role_people.setdefault(base, key_people[index_of[by_code[p["code"]]["confirmed_person_id"]]])
    profile = {"company": adapt_company(company), "key_people": key_people, "role_people": role_people,
               "pack_notes": pack_notes, "tender_updates": tender_updates_on_record(client, tender["id"])}
    profile["company"]["principals"] = directors_on_record(client, company["id"])

    # pack.yaml via confirm_pack.py's own confirm(), so its gates still apply.
    dp = os.path.join(work, "data_pack")
    os.makedirs(dp, exist_ok=True)
    gate_profile = {"company": profile["company"],
                    "key_people": [dict(kp, projects=[_strip_nulls_for_confirm(x) for x in kp["projects"]])
                                   for kp in key_people]}
    profile_path = os.path.join(dp, "profile.json")
    json.dump(gate_profile, open(profile_path, "w"), indent=2, default=str)
    closing = (tender.get("closing_date") or "")[:10]
    if not closing:
        raise ValueError("tender has no closing date - years of experience can't be computed")
    sugg_path = os.path.join(dp, "pack_suggestions.json")
    json.dump({"contract_no": tender.get("contract_no"), "closing_date": closing,
               "positions": pack_suggestions_positions(required, by_code, people, index_of)},
              open(sugg_path, "w"), indent=2)
    sel_path = os.path.join(dp, "pack_selections.yaml")
    yaml.safe_dump({
        "contract_no": tender.get("contract_no"),
        "confirmed_by": f"Tender Workspace (tender pack {tender_pack['id']}, confirmed by user "
                        f"{tender_pack.get('confirmed_by') or 'not recorded'})",
        "confirmed_date": (tender_pack.get("confirmed_at") or job.get("requested_at") or _ts())[:10],
        "selections": {p["code"]: {
            "suggested_person": _suggested_person_label(by_code[p["code"]], index_of),
            "confirmed_person": f"person_{index_of[by_code[p['code']]['confirmed_person_id']]}"}
            for p in required},
    }, open(sel_path, "w"), sort_keys=False)
    pack_path = os.path.join(dp, "pack.yaml")
    confirm_pack.confirm(sugg_path, sel_path, profile_path, pack_path)

    # Vault documents.
    vault = {}
    if job.get("include_vault_documents", True):
        for key, (path_col, exp_col) in VAULT_COLUMNS.items():
            sp = company.get(path_col)
            if sp:
                own_path(sp, company["id"], f"Vault document '{key}'")
                local = client.download("company-documents", sp, os.path.join(work, "vault", key + "_" + os.path.basename(sp)))
                vault[key] = {"path": local, "expiry": company.get(exp_col)}

    # CVs: newest ready generated CV for the position, else the newest as-is upload.
    cvs = {}
    if job.get("include_cvs", True):
        gen = client.select("generated_cvs", {"tender_id": tender["id"], "company_id": company["id"],
                                              "status": "ready"}, order="completed_at.desc.nullslast")
        uploads = client.select("cv_uploads", {"person_id": person_ids, "company_id": company["id"], "mode": "as_is"},
                                order="created_at.desc")
        for p in required:
            pid = by_code[p["code"]]["confirmed_person_id"]
            name = people[pid]["name"]
            g = next((g for g in gen if g["position_code"] == p["code"] and g["person_id"] == pid
                      and g.get("storage_path_pdf")), None)
            u = next((u for u in uploads if u["person_id"] == pid), None)
            target = cv_download_target(work, p["code"], g, u)
            if target:
                bucket, remote, dest, source = target
                own_path(remote, company["id"], f"{'Generated' if g else 'Uploaded'} CV for {p['code']}")
                local = client.download(bucket, remote, dest)
                cvs[p["code"]] = {"path": local, "person": name, "source": source}
            else:
                cvs[p["code"]] = {"reason": f"no ready tender CV and no as-is CV upload for {name}"}

    # Hours only from a complete human capture (financial_captures, 0001).
    hours = None
    cap = client.select("financial_captures", {"company_id": company["id"], "tender_id": tender["id"]})
    if cap and cap[0].get("status") == "complete" and (cap[0].get("raw_capture") or {}).get("hours"):
        hours = {"hours": cap[0]["raw_capture"]["hours"]}

    logo = None
    if company.get("logo_storage_path"):
        own_path(company["logo_storage_path"], company["id"], "Company logo")
        try:
            logo = client.download("company-documents", company["logo_storage_path"],
                                   os.path.join(work, "logo", os.path.basename(company["logo_storage_path"])))
        except RuntimeError:
            logo = None

    # The company's own letters/documents (0037): uploaded copies are fetched
    # here so the pack binds in the exact file; guidelines travel as text.
    profile["document_templates"] = load_document_templates(client, company["id"], os.path.join(work, "company_templates"))

    closing_time = None
    if tender.get("closing_date") and "T" in tender["closing_date"]:
        dt = datetime.datetime.fromisoformat(tender["closing_date"].replace("Z", "+00:00"))
        sast = dt.astimezone(datetime.timezone(datetime.timedelta(hours=2)))
        closing, closing_time = sast.date().isoformat(), sast.strftime("%H:%M")

    return dict(
        profile=profile, pack_yaml=pack_path, technical_tpl=technical, forms_dir=forms_dir,
        tender={"contract_no": tender.get("contract_no"), "nra_reference": tender.get("nra_reference"),
                "description": tender.get("description"), "closing_date": closing, "closing_time": closing_time,
                # read from the tender's own Tender Notice at intake (process_general_jobs)
                "delivery_address": (((tender_pack.get("intake") or {}).get("delivery_address")
                                      or (tender.get("intake") or {}).get("delivery_address")) or {}).get("lines")},
        financial_tpl=financial, financial_hours_capture=hours, logo_path=logo,
        vault_docs=vault, cv_docs=cvs, subcontracting_plan=b7_plan,
    )


def process_job(client, job, work_root, keep=False):
    claimed = client.update("pack_generation_jobs", {"id": job["id"], "status": "requested"},
                            {"status": "generating", "started_at": _ts(), "error_message": None})
    if not claimed:
        print(f"[skip] {job['id']}: already claimed by another worker")
        return None
    work = tempfile.mkdtemp(prefix=f"pack_{job['id'][:8]}_", dir=work_root)
    uploaded_paths = []  # Finding 397: cleaned up in the except block below if this
                         # job fails after uploading some but not all of its files
                         # (or after uploading everything but failing the
                         # field_provenance upsert or the final 'ready' update).
    try:
        kwargs = gather(client, job, work)
        pdf, manifest = build_submission_pack(work_dir=os.path.join(work, "pack"), **kwargs)
        problems = verify_pack(pdf, manifest)
        if problems:
            raise RuntimeError("merged PDF failed its read-back check: " + "; ".join(problems[:5]))
        fin_problems = verify_pack(manifest["outputs"]["financial_pdf"], manifest["financial"])
        if fin_problems:
            raise RuntimeError("Envelope 2 (Financial) PDF failed its read-back check: "
                               + "; ".join(fin_problems[:5]))

        prefix = f"{job['company_id']}/tenders/{job['tender_id']}/{job['id']}"
        outputs = manifest.pop("outputs")
        manifest_path = os.path.join(work, "pack", "pack_manifest.json")
        json.dump(manifest, open(manifest_path, "w"), indent=2, default=str)
        uploaded = {}
        for key, local in list(outputs.items()) + [("manifest", manifest_path)]:
            if not local or not os.path.exists(local):
                continue
            remote = f"{prefix}/{os.path.basename(local)}"
            client.upload("submission-packs", remote, local,
                          CONTENT_TYPES.get(os.path.splitext(local)[1], "application/octet-stream"))
            uploaded[key] = remote
            uploaded_paths.append(remote)
        pdf_remote = uploaded.pop("pdf")

        # Finding, standing review 2026-11-07: this SANRAL bridge has never
        # written a single field_provenance row for a real pack - only
        # merged field_provenance.json into a FILE (assemble_pack.py,
        # run_forms_pipeline.py), same as its general-family sibling used to
        # before process_general_jobs.py's own run_pack() started upserting
        # it into the DB (field_provenance table, migration 0002) on every
        # successful build. The Tender Workspace's own readiness report
        # (page.tsx), Pack Review's "Form answers" section (pack-review-
        # data.ts) and the compliance report (compliance-data.ts) all read
        # this table by tender_pack_id, expecting a real engine run to have
        # populated it - for SANRAL that has never happened outside the demo
        # seed script (seed_demo_company.py), so all three have shown
        # nothing for every real SANRAL pack since Pack Review (0059)
        # shipped. job["tender_pack_id"] is already re-derived and company/
        # tender-matched by gather() above (raises ValueError otherwise,
        # aborting before this point ever runs) - safe to reuse directly,
        # same trust boundary this function already relies on for
        # job["company_id"]/job["tender_id"] in its own except block below.
        prov_path = outputs.get("field_provenance")
        if prov_path and os.path.exists(prov_path):
            entries = json.load(open(prov_path))
            seen = {}
            for e in entries:
                seen[e["field_key"]] = e  # last write wins, same as process_general_jobs.py's own write
            if seen:
                # Finding 641 (standing review, worker/job-queue rotation):
                # this upsert's own on_conflict key (tender_pack_id,
                # field_key) is the SHARED tender pack, not this job's own
                # id - unlike every other write in this function, which is
                # scoped to job["id"] alone. A worker that is slow but still
                # alive past STALE_AFTER_MINUTES can have its row moved off
                # 'generating' by a concurrent fail_stale_jobs() sweep while
                # a brand-new retry for the SAME tender pack (a fresh row -
                # the unique index only blocks 'requested'/'generating', so
                # requesting again once this one shows 'failed' is allowed)
                # claims, builds and finishes first, writing its own correct
                # field_provenance rows for this same tender pack. Without
                # this check, the original, now-superseded worker then
                # reached this upsert unconditionally and silently
                # overwrote those fresher, already-correct rows with its own
                # stale ones - the "upsert can silently clobber a fresher
                # attempt" angle Finding 634's own write-up (process_upload()
                # /onboarding_document_results) flagged as not yet checked
                # for this file's structurally different, Storage-adjacent
                # result-artifact write. Same "check right before a write
                # that can no longer itself be filtered" discipline Finding
                # 634 already uses, and the same job row fail_stale_jobs()
                # and the claim above already gate on.
                still = client.select("pack_generation_jobs", {"id": job["id"]})
                if not still or still[0].get("status") != "generating":
                    system_alerts.record("pack", "Skipped a stale SANRAL pack job's field_provenance write - this "
                                         "job's row is no longer 'generating' (most likely a newer retry for the "
                                         "same tender pack already finished) - writing it anyway would have "
                                         "silently overwritten that fresher attempt's own, already-correct "
                                         "field_provenance rows.", "warning",
                                         context={"job_id": job["id"], "company_id": job.get("company_id"),
                                                  "tender_id": job.get("tender_id"),
                                                  "tender_pack_id": job.get("tender_pack_id")})
                else:
                    client.upsert("field_provenance", [{"tender_pack_id": job["tender_pack_id"],
                                                         **{k: e[k] for k in ("field_key", "status", "value", "reason", "source")}}
                                                        for e in seen.values()], "tender_pack_id,field_key")

        client.update("pack_generation_jobs", {"id": job["id"]}, {
            "status": "ready", "storage_path_pdf": pdf_remote, "output_files": uploaded,
            "page_count": manifest["page_count"], "manifest": manifest, "completed_at": _ts(),
        })
        print(f"[ready] {job['id']}: {manifest['page_count']} pages, {len(manifest['sections'])} sections, "
              f"{len(manifest['omitted'])} not included -> {pdf_remote}; Envelope 2: "
              f"{manifest['financial']['page_count']} pages -> {uploaded.get('financial_pdf')}")
        # Finding, standing review 2026-11-06: this SANRAL bridge never sent
        # the "Bid Pack Compilation Complete" email (B12) its general-family
        # sibling (process_general_jobs.py) has sent since 2026-10-27 - same
        # pack_generation_jobs table, same 'ready' transition, same function.
        # Best-effort: send_pack_ready_email() never raises on its own.
        send_pack_ready_email(client, job, manifest["page_count"], APP_URL)
        return manifest
    except Exception as e:
        msg = f"{type(e).__name__}: {e}" if not isinstance(e, ValueError) else str(e)
        # A ValueError is the confirm gate / a filler refusing on purpose (the
        # user can act on the message) - recorded as a warning, since a refusal
        # can hide a real bug (the MO/MA refusal did). Anything else is a crash.
        # Finding 397 (standing solution-architect review, 2026-11-11): clean
        # up whatever of this job's pdf/financial_pdf/manifest/
        # field_provenance files already reached the 'submission-packs'
        # bucket before this failure - the field_provenance upsert or the
        # final 'ready' update can still fail after every file already
        # landed in Storage. Without this, those files sat there forever:
        # the 'ready' update that would have recorded their paths on the
        # pack_generation_jobs row never ran, and nothing else in this repo
        # ever sweeps that bucket for orphans. Best-effort and silent on its
        # own failure (an alert, not a raise) - a cleanup problem must never
        # hide or replace the real failure being handled here (same shape as
        # Finding 396's identical fix in engine/cv/process_cv_jobs.py).
        if uploaded_paths:
            try:
                client.remove("submission-packs", uploaded_paths)
            except Exception as e3:
                system_alerts.record("pack", f"Could not clean up {len(uploaded_paths)} orphaned Storage file(s) "
                                     f"after a failed SANRAL pack job: {type(e3).__name__}: {e3}", "warning", exc=e3,
                                     context={"job_id": job["id"], "company_id": job.get("company_id"),
                                              "tender_id": job.get("tender_id"), "paths": uploaded_paths})
        system_alerts.record("pack", f"SANRAL pack job failed: {msg}", "warning" if isinstance(e, ValueError) else "error",
                             exc=e, context={"job_id": job["id"], "company_id": job.get("company_id"),
                                             "tender_id": job.get("tender_id")})
        try:
            client.update("pack_generation_jobs", {"id": job["id"]},
                          {"status": "failed", "error_message": msg[:2000], "completed_at": _ts()})
        except Exception as e2:  # the job row couldn't even be marked: it stays 'generating' until fail_stale_jobs
            system_alerts.record("pack", f"Could not mark a failed pack job as failed: {type(e2).__name__}: {e2}",
                                 "error", exc=e2, context={"job_id": job["id"], "company_id": job.get("company_id")})
        print(f"[failed] {job['id']}: {msg}")
        return None
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


STALE_AFTER_MINUTES = 60  # a pack takes about a minute; run_bridges.py kills a bridge pass after 30


def fail_stale_jobs(client, now=None):
    """A worker killed mid-job (OOM, host crash) leaves its row in
    'generating' forever (System-Status Gap #11). started_at makes that
    detectable here: after STALE_AFTER_MINUTES the row is marked 'failed'
    with a plain reason, so the Tender Workspace stops showing "Generating…"
    and the user can request again. Deliberately not re-queued: a job that
    crashed the worker once would crash it again in a loop.

    QA pass, 2026-10-29: a malformed started_at on ANY one stuck row used to
    raise straight out of this loop - with no per-row try/except, one bad
    value here aborted the stale-reclaim sweep for every OTHER genuinely
    stuck job too, and (since this is process_pending()'s first call) every
    real pending pack request that cycle as well, repeatedly, until a human
    fixed the one bad row by hand. Same bug class as watch_deadlines.
    days_until()'s own malformed-date guard - skip and alert on just the one
    row, never the whole run."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(minutes=STALE_AFTER_MINUTES)
    for job in client.select("pack_generation_jobs", {"status": "generating", "engine": ENGINE}):
        started = job.get("started_at")
        if not started:
            continue
        try:
            started_dt = datetime.datetime.fromisoformat(started.replace("Z", "+00:00"))
        except ValueError:
            system_alerts.record("pack", f"A SANRAL pack job's started_at ({started!r}) is not a valid "
                                 "timestamp - its stale-reclaim check was skipped, not treated as stale.",
                                 "warning", context={"job_id": job["id"], "company_id": job.get("company_id"),
                                                      "started_at": started})
            continue
        if started_dt < cutoff:
            # Standing review, 2026-11-12: the write below used to sit outside
            # any try/except - a write failure marking THIS stale job failed
            # (a transient Supabase error, a 500, same realistic failure mode
            # already guarded for process_job()'s own mark-failed write,
            # Finding 188's RaisingOnSecondUpdate test) raised straight out of
            # this loop, aborting the stale-reclaim sweep for every OTHER
            # genuinely stale job queued after it, AND - since fail_stale_
            # jobs() is process_pending()'s own first call, with no
            # try/except around it either - the entire per-job pack-build
            # loop for that whole poll cycle, repeatedly, every cycle, until
            # a human fixed it by hand. The read-side guard immediately above
            # (the malformed started_at ValueError) already protects the
            # PARSE; this protects the WRITE the same way.
            try:
                client.update("pack_generation_jobs", {"id": job["id"], "status": "generating"}, {
                    "status": "failed", "completed_at": _ts(),
                    "error_message": f"The pack builder stopped mid-job (no result after {STALE_AFTER_MINUTES} "
                                     "minutes). Nothing was produced - request the pack again."})
            except Exception as e:
                system_alerts.record("pack", f"Could not mark a stuck SANRAL pack job as failed "
                                             f"({type(e).__name__}: {e}) - it is still stuck 'generating' and will "
                                             "be retried on the next stale-reclaim sweep.", "error", exc=e,
                                     context={"job_id": job["id"], "company_id": job.get("company_id"),
                                              "tender_id": job.get("tender_id"), "started_at": started})
                print(f"[skipped] {job['id']}: could not mark stale job failed ({type(e).__name__}: {e}) - "
                      "the rest of this sweep continues")
                continue
            print(f"[failed] {job['id']}: stale 'generating' since {started}")
            system_alerts.record("pack", f"A SANRAL pack job was stuck in 'generating' for over {STALE_AFTER_MINUTES} "
                                         "minutes (the worker died mid-job) and was marked failed", "error",
                                 context={"job_id": job["id"], "company_id": job.get("company_id"),
                                          "tender_id": job.get("tender_id"), "started_at": started})


def sync_tender_requirements(client, work_root):
    """tender_requirements from each uploaded blank Technical workbook's own
    SETUP sheet, for workbooks whose positions haven't been read yet (see
    module docstring). Primary positions and their ALT slots, with SETUP's own
    description and Man/Non-Man flag. Per copy (0045): a company's own upload
    gives that company's positions (company_id set, only it sees them); the
    shared buyer-published copy gives the shared ones. Returns
    {(tender_id, company_id): [codes]} for what it wrote. A workbook that
    can't be read is reported and skipped - it never stops the pack jobs
    below."""
    written = {}
    docs = client.select("tender_documents", {"doc_type": "technical_xlsm"})
    if not docs:
        return written
    have = {(r["tender_id"], r.get("company_id"))
            for r in client.select("tender_requirements", {"tender_id": sorted({d["tender_id"] for d in docs})})}
    for d in docs:
        key = (d["tender_id"], d.get("company_id"))
        if key in have:
            continue
        local = os.path.join(work_root, "requirements", d["tender_id"], d.get("company_id") or "shared", "technical.xlsm")
        try:
            client.download("tender-documents", d["storage_path"], local)
            primary, alternates = read_required_positions(Workbook(local))
            rows = [(p, False) for p in primary] + [(a, True) for alts in alternates.values() for a in alts[:1]]
            # Finding 230: this used to be one client.insert() call PER
            # position, in a plain for-loop - each call is its own PostgREST
            # request/statement, not one shared transaction. A failure
            # partway through one workbook's positions (a transient network
            # blip, or a bad/duplicate value among several read off the same
            # SETUP sheet) left the EARLIER positions already committed. The
            # "already have positions for this tender?" check above (`have`,
            # read once per poll) is existence-based, not completeness-based
            # - ANY row for this (tender_id, company_id) key counts as done
            # - so the next poll cycle then skipped this workbook SILENTLY,
            # forever: no further alert, no retry, permanently stuck with
            # only SOME of the real SETUP sheet's positions. Confirmed live
            # against the real schema's own unique constraint
            # (tender_requirements_tender_position_company_key): a bad 2nd
            # insert in a 3-insert loop left the 1st committed; the
            # identical 3 rows sent as ONE bulk insert instead left zero
            # rows committed - Postgres makes one INSERT statement atomic.
            # Sending the whole batch in one client.insert() call (already
            # how this same file's own upsert() calls send field_provenance
            # rows) means a failure here always leaves zero rows for this
            # key, so the next poll cycle retries the whole workbook
            # cleanly instead of being stuck on a partial list forever.
            if rows:
                try:
                    client.insert("tender_requirements", [{
                        "tender_id": d["tender_id"], "company_id": d.get("company_id"), "position_code": p["code"],
                        "position_description": (str(p["description"]).strip() or None) if p.get("description") else None,
                        "managerial": is_managerial(p.get("managerial")), "is_alternate": alt} for p, alt in rows])
                except Exception as e:
                    # QA pass, 2026-11-09: a hosted worker and a hand-run
                    # --once CAN overlap (Automated-Fulfillment-Deployment.md's
                    # own documented pairing, same as pack_generation_jobs'
                    # claim below) - if a concurrent run already won this
                    # exact (tender_id, position_code, is_alternate,
                    # company_id) insert between this loop's own `have` read
                    # and this insert, the workbook WAS read and parsed fine;
                    # the unique constraint (0045's
                    # tender_requirements_tender_position_company_key) is the
                    # ONLY thing that failed, and only because the positions
                    # are already on file - a benign, self-correcting race,
                    # not a real error. Before this, it fell straight into
                    # the broad `except Exception` below and was reported as
                    # "could not read the uploaded Technical workbook's SETUP
                    # sheet" (misleading - it was read fine) with a real
                    # system_alerts "error" entry, every time this ever
                    # happened. Live-confirmed on a scratch Postgres: two
                    # concurrent real transactions inserting the identical
                    # key - one commits, the other gets exactly this
                    # Postgres error text, nothing else.
                    if "23505" in str(e) or "duplicate key value violates unique constraint" in str(e):
                        print(f"[requirements] tender {d['tender_id']}: another worker already wrote these "
                              "positions for this workbook - skipped, not an error.")
                        continue
                    raise
            written[key] = [p["code"] for p, alt in rows if not alt]
            print(f"[requirements] tender {d['tender_id']} ({'company ' + d['company_id'] if d.get('company_id') else 'shared copy'}): "
                  f"{len(primary)} position(s) from SETUP ({', '.join(written[key])}), {len(rows) - len(primary)} ALT")
        except Exception as e:
            print(f"[requirements] tender {d['tender_id']}: could not read the uploaded Technical workbook's "
                  f"SETUP sheet ({type(e).__name__}: {e})")
            system_alerts.record("pack", f"Could not read an uploaded Technical workbook's SETUP sheet "
                                         f"({type(e).__name__}: {e})", "error", exc=e,
                                 context={"tender_id": d["tender_id"], "company_id": d.get("company_id"),
                                          "storage_path": d.get("storage_path")})
        finally:
            shutil.rmtree(os.path.dirname(local), ignore_errors=True)
    return written


def sync_b7_setup(client, work_root):
    """tenders.sanral_b7_setup from an uploaded blank Technical workbook's own
    SETUP sheet (category + SANRAL's subcontracting matrix, sanral_b7.
    read_setup) - for tenders not read yet, or whose workbook was replaced
    since. That is what lets the Tender Workspace's Form B7 card say whether
    B7 applies. One copy per tender: the shared buyer-published copy when
    there is one, else the earliest company upload (0045) - the category is
    SANRAL's own value, the same in every copy. tenders is readable by every
    company, so only a hash of the copy's storage path is kept (a company's
    path carries its company id). Pack jobs re-read their own copy anyway
    (gather()). Returns {tender_id: setup}; a workbook that can't be read is
    reported and skipped."""
    import hashlib
    written = {}
    docs = client.select("tender_documents", {"doc_type": "technical_xlsm"})
    if not docs:
        return written
    chosen = {}
    for d in sorted(docs, key=lambda d: (d.get("company_id") is not None, str(d.get("downloaded_at") or ""))):
        chosen.setdefault(d["tender_id"], d)
    have = {t["id"]: t.get("sanral_b7_setup") for t in client.select("tenders", {"id": list(chosen)})}
    for tid, d in chosen.items():
        key = hashlib.sha256(d["storage_path"].encode()).hexdigest()[:16]
        if tid not in have or (have[tid] or {}).get("source_key") == key:
            continue
        local = os.path.join(work_root, "b7_setup", tid, "technical.xlsm")
        try:
            client.download("tender-documents", d["storage_path"], local)
            setup = dict(sanral_b7.read_setup(Workbook(local)), source_key=key, read_at=_ts())
            client.update("tenders", {"id": tid}, {"sanral_b7_setup": setup})
            written[tid] = setup
            print(f"[b7] tender {tid}: category {setup['category']}, subcontracting by size {setup['required_by_size']}")
        except Exception as e:
            print(f"[b7] tender {tid}: could not read the Technical workbook's SETUP sheet ({type(e).__name__}: {e})")
            system_alerts.record("pack", f"Could not read Form B7 category from an uploaded Technical workbook "
                                         f"({type(e).__name__}: {e})", "error", exc=e,
                                 context={"tender_id": tid, "company_id": d.get("company_id")})
        finally:
            shutil.rmtree(os.path.dirname(local), ignore_errors=True)
    return written


SANRAL_FAMILIES = ("Conventional Consultant Tender", "RRM Consultant Tender")
CANDIDATE_KEYS = ("person_id", "name", "score", "years_experience", "ecsa_level", "matched", "missing",
                  "specialism_warning", "rationale")


def rank_candidates(people_rows, projects, position, closing_date):
    """score_candidate() for every person against one position, highest score
    first (ties: more years' experience, then name - stated, not hidden).
    `position` = {"code", "description"} as tender_requirements holds it."""
    ranked = []
    for row in people_rows:
        person = adapt_person(row, [p for p in projects if p["person_id"] == row["id"]])
        c = score_candidate(row["id"], person, {"description": position.get("description") or ""}, closing_date)
        ranked.append({k: c.get(k) for k in CANDIDATE_KEYS})
    ranked.sort(key=lambda c: (-c["score"], -(c["years_experience"] or -1), c["name"] or ""))
    return ranked


def sync_position_suggestions(client, today=None):
    """For every SANRAL tender pack whose tender has key positions on file
    (tender_requirements, non-ALT) and hasn't closed: rank the company's
    people per position (rank_candidates) and store the ranking on that
    position's tender_pack_assignments row (created when missing, with
    confirmed_person_id left null). Written only when the ranking changed, so
    a quiet poll writes nothing. Returns the number of rows written. A failure
    on one pack is reported and skipped - it never stops the pack jobs.

    `today`'s own fallback is SAST-anchored (Finding 37/38's own bug class) -
    a naive datetime.date.today() is one calendar day behind the real SAST
    date for the 00:00-01:59 SAST window every day, which here (a) kept
    re-ranking a tender that had already closed real-yesterday for one
    extra cycle, and (b) fed the wrong closing_date into rank_candidates()'s
    own years-of-experience-at-closing scoring (the same rounding-boundary
    risk as Finding 38) for a tender with no closing date on file at all."""
    today = today or datetime.datetime.now(SAST).date()
    reqs = [r for r in client.select("tender_requirements") if not r.get("is_alternate")]
    if not reqs:
        return 0
    by_tender = {}  # tender_id -> {company_id or None: [rows]} (0045: a company's own positions, else the shared ones)
    for r in reqs:
        by_tender.setdefault(r["tender_id"], {}).setdefault(r.get("company_id"), []).append(r)
    tenders = {t["id"]: t for t in client.select("tenders", {"id": list(by_tender)})
               if t.get("family") in SANRAL_FAMILIES}
    if not tenders:
        return 0
    written = 0
    for pack in client.select("tender_packs", {"tender_id": list(tenders)}):
        tender = tenders.get(pack["tender_id"])
        if not tender:
            continue
        closing = (tender.get("closing_date") or "")[:10]
        try:
            closing_date = datetime.date.fromisoformat(closing) if closing else today
        except ValueError:
            closing_date = today
        if closing and closing_date < today:
            continue  # closed: leave its last suggestions as they were
        try:
            people_rows = client.select("people", {"company_id": pack["company_id"]}, order="created_at.asc")
            projects = client.select("projects", {"person_id": [p["id"] for p in people_rows],
                                                  "company_id": pack["company_id"]}) if people_rows else []
            existing = {a["position_code"]: a for a in client.select("tender_pack_assignments",
                                                                       {"tender_pack_id": pack["id"]})}
            sets = by_tender[pack["tender_id"]]
            for req in sets.get(pack["company_id"]) or sets.get(None) or []:
                ranked = rank_candidates(people_rows, projects,
                                         {"code": req["position_code"], "description": req.get("position_description")},
                                         closing_date)
                row = existing.get(req["position_code"])
                if row and row.get("candidate_scores") == ranked:
                    continue
                body = {"candidate_scores": ranked, "scored_at": _ts()}
                if row:
                    client.update("tender_pack_assignments", {"id": row["id"]}, body)
                else:
                    try:
                        client.insert("tender_pack_assignments", {"tender_pack_id": pack["id"],
                                                                  "position_code": req["position_code"], **body})
                    except Exception as e:
                        # QA pass, 2026-11-09 (gg): same race shape as Finding 278
                        # (sync_tender_requirements, this same file) - a concurrent
                        # worker (hosted bridge + a hand-run --once,
                        # Automated-Fulfillment-Deployment.md's own documented
                        # overlap) can win this exact (tender_pack_id,
                        # position_code) insert between this loop's own `existing`
                        # read and this insert. The ranking WAS computed fine; the
                        # unique constraint
                        # (tender_pack_assignments_tender_pack_id_position_code_key,
                        # 0001) is the ONLY thing that failed, and only because
                        # another worker's own ranking for this exact position is
                        # already on file - a benign, self-correcting race, not a
                        # real error (the next poll cycle's own `existing` read
                        # picks up the other worker's row and no-ops on it, same as
                        # any other already-current ranking). Live-confirmed on a
                        # scratch Postgres: two concurrent real transactions
                        # inserting the identical key - one commits, the other gets
                        # exactly this Postgres error text, nothing else.
                        if "23505" in str(e) or "duplicate key value violates unique constraint" in str(e):
                            print(f"[suggestions] tender pack {pack['id']}, position {req['position_code']}: "
                                  "another worker already wrote this ranking - skipped, not an error.")
                            continue
                        raise
                written += 1
        except Exception as e:
            print(f"[suggestions] tender pack {pack['id']}: could not score candidates ({type(e).__name__}: {e})")
            system_alerts.record("pack", f"Could not score key-position candidates ({type(e).__name__}: {e})", "error",
                                 exc=e, context={"tender_pack_id": pack["id"], "company_id": pack.get("company_id")})
    if written:
        print(f"[suggestions] {written} position ranking(s) updated")
    return written


def process_pending(client, work_root, keep=False, quiet_when_empty=False):
    os.makedirs(work_root, exist_ok=True)
    fail_stale_jobs(client)
    sync_tender_requirements(client, work_root)
    sync_b7_setup(client, work_root)
    sync_position_suggestions(client)
    jobs = client.select("pack_generation_jobs", {"status": "requested", "engine": ENGINE}, order="requested_at.asc")
    if not jobs and not quiet_when_empty:
        print("No pending pack_generation_jobs.")
    for job in jobs:
        # process_job()'s own claim (client.update(...)) sits BEFORE its try
        # block, and process_job() itself never re-raises (its own blanket
        # except Exception always marks the job failed and returns) - so
        # the only way a job here could still raise is that claim call
        # itself (a network blip, a 500). Before this fix, that propagated
        # straight out of this loop, aborting the whole pass: every OTHER
        # pending pack job was skipped that cycle too, not just the one
        # whose claim failed - same bug class as Finding 123
        # (run_bridges.py) and Finding 126 (extract_cv_fields.py), now
        # swept across every remaining bridge. QA pass, 2026-11-04.
        try:
            process_job(client, job, work_root, keep)
        except Exception as e:
            system_alerts.record("pack", f"Could not even attempt pack_generation_job {job['id']}: "
                                 f"{type(e).__name__}: {e}", "error", exc=e,
                                 context={"job_id": job.get("id"), "company_id": job.get("company_id")})
            print(f"[skipped] {job['id']}: {type(e).__name__}: {e} - the rest of this pass continues")
    return len(jobs)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true",
                      help="process pending jobs once and exit (the default; kept as an explicit flag)")
    mode.add_argument("--loop", "--daemon", dest="loop", action="store_true",
                      help="keep polling for requested jobs until stopped (always-on worker mode)")
    ap.add_argument("--interval", type=int, default=DEFAULT_INTERVAL_SECONDS,
                    help=f"seconds between polls in --loop mode (default {DEFAULT_INTERVAL_SECONDS})")
    ap.add_argument("--max-cycles", type=int, default=None, help="--loop mode only: stop after this many polls")
    ap.add_argument("--work-dir", default=DEFAULT_WORK_DIR)
    ap.add_argument("--keep", action="store_true", help="keep each job's working files (debugging)")
    args = ap.parse_args()
    if args.interval <= 0:
        ap.error("--interval must be a positive number of seconds")

    url = os.environ.get("NEXT_PUBLIC_SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        print("ERROR: set NEXT_PUBLIC_SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY "
              "(see app/.env.local.example) before running this.")
        sys.exit(1)
    client = SupabaseRest(url, key)
    if not args.loop:
        process_pending(client, args.work_dir, args.keep)
        return
    poll_forever(lambda: process_pending(client, args.work_dir, args.keep, quiet_when_empty=True),
                 interval=args.interval, max_cycles=args.max_cycles, name="process_pack_jobs", alert_source="pack")


if __name__ == "__main__":
    main()
