"""
Actually sends the daily digest JSON that engine/notify/daily_digest.py
builds, as a real email, to the real person it names - the one piece this
family of scripts never had at all. An earlier audit confirmed (by grep)
that there is no smtplib/sendgrid/resend/nodemailer/send_email anywhere in
this repo, and daily_digest.py's own docstring says plainly it only
ASSEMBLES a report. This module is the missing send step, and nothing else:
it does not score tenders, does not decide who's opted in (daily_digest.py's
filter_opted_in() already dropped everyone who hasn't - see that module's
docstring for migration 0073), and does not re-read Supabase.

Provider: Resend (https://resend.com), chosen because sending is a single
authenticated HTTPS POST (https://resend.com/docs/api-reference/emails/send-email)
with no SMTP setup. Nothing else about Resend is assumed or hardcoded beyond
that one endpoint.

REQUIRED SETUP (not done yet - this repo has no email-sending env var at
all, confirmed by grep before writing this module):
  1. Sign up at https://resend.com
  2. Verify a sending domain under Domains (add the DNS records Resend gives
     you - SPF/DKIM - to whichever DNS host the tender-tool.* domain uses).
     Sending from an unverified domain is rejected by Resend itself, not by
     this script.
  3. Create an API key under API Keys (sending permission is enough - this
     script never reads anything back from Resend).
  4. Add RESEND_API_KEY to the environment the daily_digest.py cron/worker
     actually runs in (same place NEXT_PUBLIC_SUPABASE_URL and
     SUPABASE_SERVICE_ROLE_KEY already live for that job - .env on the host,
     or that host's secrets manager).
  5. Also set DIGEST_FROM_ADDRESS (e.g. "Tender Tool <digest@yourdomain.com>")
     once step 2's domain is verified - see DEFAULT_FROM below for what
     happens if this is left unset.

If RESEND_API_KEY is missing, this script DOES NOT send anything, DOES NOT
crash, and DOES NOT pretend to have sent anything - every run logs exactly
how many people it would have emailed and why it stopped, with a loud
single warning rather than one line per person (same "don't flood Sarel"
philosophy as the discovery/compliance watches' system_alerts). A
transient Resend failure (timeout, 5xx, rate limit) on ONE person's email
never aborts the rest of the run - same "one bad item never aborts the
batch" rule as watch_new_tenders.py's document fetch and
discovered_opportunity_documents' downloads (migration 0071).

Usage:
    python3 daily_digest.py --mode live --out digest_report.json --seen-pending-out digest_seen_pending.json
    python3 send_digest_emails.py digest_report.json --seen-pending digest_seen_pending.json
        (requires RESEND_API_KEY; DIGEST_FROM_ADDRESS strongly recommended.
        --seen-pending writes daily_digest.py's deadline-reminder/readiness-
        change seen-store rows for real, once this confirms a digest
        actually reached each row's own company - see mark_seen_rows_delivered().
        Omit it (or the matching --seen-pending-out on the build step) and
        those two sections are simply never marked seen at all, so they're
        reported again every run until that's wired up - safe, if noisy.)

    python3 send_digest_emails.py digest_report.json --dry-run
        (never POSTs to Resend, regardless of RESEND_API_KEY - prints what
        would have been sent; use this to check a run before real customers
        are opted in)
"""
import os
import sys
import json
import time
import argparse
import urllib.request
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "alerts"))
import system_alerts  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "discovery"))
import company_profiles  # noqa: E402
import discovery_downgrades  # noqa: E402
import watch_tender_updates  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "compliance"))
import watch_deadlines  # noqa: E402

RESEND_ENDPOINT = "https://api.resend.com/emails"

# Finding, 2026-11-06 (standing solution-architect review): this module's
# own urllib.request.Request carried no User-Agent header at all - unlike
# every other urllib caller in this codebase (engine/discovery/source_http.py,
# watch_tender_updates.py, tender_enrichment.py, assess_tender.py,
# download_discovered_documents.py, process_general_jobs.py, etc., every one
# of which sets an explicit User-Agent, several of them specifically because
# a site's WAF blocked the bare urllib default - see
# engine/discovery/vaal_central_water.py's own "WAF/User-Agent story").
# Python's unset-header default ("Python-urllib/3.x") is exactly what
# Resend's own edge WAF blocks - confirmed live, 2026-11-06: a bare POST to
# RESEND_ENDPOINT with no User-Agent (even with a deliberately bogus API
# key, to isolate the edge from Resend's own auth layer) came back
# `HTTPError 403 b'error code: 1010\n'` - byte-for-byte the same failure
# seen in every daily-digest GitHub Actions run for at least 4 consecutive
# days (2026-11-03 through 2026-11-06, confirmed via `gh run view --log` on
# each day's real run) - `digest_send error: 1 of 1 daily digest email(s)
# failed to send: Resend rejected the send to 'sareljvr101@gmail.com':
# HTTP 403 error code: 1010`, invisible to `gh run list`/the workflow's own
# "success" status since this module deliberately never raises past a send
# failure (see module docstring). Adding ANY real User-Agent header made
# the identical bogus-key request reach Resend's real auth layer instead
# (a proper `{"message":"API key is invalid",...}` 401) - confirmed this is
# an edge-level block on the request shape, not a RESEND_API_KEY validity
# problem (separately confirmed valid: scripts/send-founder-digest.ts, via
# the `resend` npm package - which sets its own non-default User-Agent -
# sends successfully through the exact same key every day). This directly
# answers the long-standing "is RESEND_API_KEY still valid" backlog
# question: yes - the key was never the problem, this header was.
USER_AGENT = "TenderTool-DailyDigest/1.0 (+https://tenderready.app)"

# Same cap and reasoning as engine/discovery/source_http.py's own 429 retry
# (confirmed live 2026-10-19/20: treating a rate limit identically to a
# permanent 4xx meant one source/recipient hitting it lost that item for the
# whole run with zero retry) - one bounded retry per recipient, not an
# unbounded backoff loop, since this runs inside a loop over potentially many
# recipients and a stuck retry here would delay everyone after it.
MAX_RETRY_AFTER = 30

# A generic sender only works if/until Resend's shared pool is used, which
# Resend itself may restrict for volume/deliverability. DIGEST_FROM_ADDRESS
# (step 5 above) should be set to an address on a verified domain as soon as
# one exists - this default exists only so a --dry-run / first real test can
# run before that domain work is done.
DEFAULT_FROM = "Tender Ready Daily Digest <onboarding@resend.dev>"

# Spec v3 §19: every email needs "one primary action to the exact signed-in
# item" - same env var name/fallback scripts/send-deadline-reminders.ts
# already uses for this, so both the TypeScript and Python senders agree on
# one convention rather than inventing a second one here.
APP_URL = os.environ.get("APP_URL") or "https://tender-ready.vercel.app"

# Sections in the order they should read in the email, each with the label
# shown above it. Matches daily_digest.build_digest_for_person()'s own keys -
# not re-declared there, so a role-visibility change there needs no change here.
SECTION_LABELS = [
    ("new_tenders", "New matching tenders"),
    ("submission_due", "Closing soon"),
    ("document_expiry", "Documents & registrations due"),
    ("tender_tasks", "Tasks due"),
    ("readiness_changes", "Readiness changes"),
    ("tender_updates", "Tender updates"),
    ("listing_changes", "Listing changes"),
    ("reassessed_tenders", "Re-assessed tenders"),
]


def section_count(value):
    """A section is either a list of items, or (role=viewer) a
    {"count": N, ...} summary dict - daily_digest.build_digest_for_person()
    decides which per role. Either way, this is how many items it holds."""
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict):
        return int(value.get("count") or 0)
    return 0


def has_content(digest):
    """Quiet on zero results (same rule the recommended trigger below must
    also follow): a digest with nothing in any section is not sent at all -
    there is no value in emailing someone "nothing happened today", and it
    trains people to ignore the digest."""
    return any(section_count(digest.get(key)) for key, _ in SECTION_LABELS)


def _item_date(item):
    """Spec v3 §19: a digest that drops the date it's nagging someone about
    is less useful than no digest at all. Checks every date-shaped key this
    script's own sections are CONFIRMED to use, read straight from
    watch_deadlines.py/daily_digest.py's own dict-building code:
    closing_date (new_tenders/submission_due), expiry_date (document_expiry,
    both "document" and "person_credential" item types), due_date
    (tender_tasks), updated_at (readiness_changes). listing_changes/
    tender_updates/reassessed_tenders weren't traced key-by-key here - if
    their items use a different key, this returns None for them (an omitted
    date), never a wrong one; not a full per-section audit, flagged as such
    in app/AGENTS.md."""
    for key in ("closing_date", "expiry_date", "due_date", "updated_at"):
        value = item.get(key)
        if value:
            return str(value)[:10]  # ISO date prefix only, same slice daily_digest.py's own code uses
    return None


def render_text(digest):
    lines = [f"Hi {digest['person'].get('name') or 'there'},", "",
             f"Your Tender Ready daily digest for {digest.get('company_name') or 'your company'}:", ""]
    for key, label in SECTION_LABELS:
        if key not in digest:
            continue
        n = section_count(digest[key])
        if not n:
            continue
        lines.append(f"{label}: {n}")
        items = digest[key]
        if isinstance(items, list):
            for item in items[:10]:
                # "label" (document_expiry's human text, e.g. "COID Letter of
                # Good Standing") must outrank "field" (its raw internal
                # column/slug, e.g. "coid_letter_of_good_standing_expiry" or
                # "held_registrations:psira") - found 2026-10-29: every
                # document_expiry line in every sent digest showed the raw
                # field instead, since this chain never checked "label" at
                # all. No other section sets "label" (confirmed by grep), so
                # this only changes document_expiry's own rendering.
                bit = (item.get("title") or item.get("description") or item.get("label") or item.get("field")
                       or item.get("field_key") or item.get("contract_number") or "item")
                # person_credential items (find_due_person_credentials, and
                # registration_reminders.find_due_registrations for a
                # person/principal holder) carry a "person_name" alongside
                # "label" - e.g. "ECSA professional registration" alone,
                # with two different key people each renewing one, gives the
                # reader no way to tell who to chase. watch_deadlines.py's
                # own console summary already prints the holder's name next
                # to the label (see its main(), "{company} {person} {label}");
                # this plain-text email never did. Found 2026-10-29. No
                # other section sets "person_name" (confirmed by grep), so
                # this only changes document_expiry's own person_credential
                # rendering; a company-held document (no person_name) is
                # unaffected.
                if item.get("person_name"):
                    bit = f"{item['person_name']} - {bit}"
                # listing_changes items (tender_changes.py, keyed uniquely by
                # "change_type" - confirmed by grep, no other section sets
                # it) carry the actual change as "summary" (e.g. "Closing
                # date extended: 2026-10-20 -> 2026-11-05", "Cancelled by the
                # buyer ...") alongside "title" (just the tender's own
                # title, already shown in every other section of this same
                # email). "title" wins the chain above unconditionally, so
                # every listing_changes line used to show only the generic
                # tender title - a cancellation, a closing-date move and a
                # new addendum all rendered identically, with the one fact
                # this section exists to report never appearing in the sent
                # email at all. Found 2026-11-01 following up on this
                # module's own disclosed "not a full per-section audit" gap.
                # Finding 122 (2026-11-03): reassessed_tenders items
                # (discovery_downgrades.pending_digest_downgrades()) carry
                # the exact same shape of fact in their own "summary" (e.g.
                # "No longer a good fit: was strong_fit, now possible...")
                # but never set "change_type" (confirmed by grep - that key
                # is unique to tender_changes.py's listing_changes items) -
                # so the fix above, scoped only to "change_type", silently
                # never applied to this section at all: every reassessed-
                # tender line showed just the generic tender title, with the
                # one fact this whole section exists to report (WHY it's no
                # longer a good fit) never reaching the sent email either.
                # "was_verdict" is confirmed unique to reassessed_tenders
                # items (grep) - deliberately NOT widened to a bare
                # `item.get("summary")`, which would also catch
                # tender_updates' own unrelated "summary" (a watched
                # document's own AI summary, a different meaning - see this
                # file's own test guarding that case).
                if (item.get("change_type") or item.get("was_verdict")) and item.get("summary"):
                    bit = f"{bit}: {item['summary']}"
                # Finding 132 (2026-11-05): a document_before_closing item
                # (watch_deadlines.find_documents_lapsing_before_closing(),
                # status "lapses_before_closing") carries the one fact that
                # makes it a DIFFERENT warning from an ordinary renew-soon/
                # expired line - WHICH tender it will have lapsed before,
                # and when that tender closes. Without this, it fell through
                # to the exact same generic "label (expiry_date)" rendering
                # as every other document_expiry item, with no indication
                # anywhere in the sent email of the one thing this section
                # exists to say: that the document is still "fine" by the
                # normal 60-day measure, but will already be expired by a
                # specific tender's own closing day. No other section sets
                # "tender_label" (confirmed by grep), so this only changes
                # document_before_closing's own rendering.
                #
                # Finding 140 (2026-11-06): this branch's own item is the
                # ONE document_expiry shape that carries BOTH "expiry_date"
                # (the document's own real lapse date - the one thing the
                # reader actually needs to act on) AND "closing_date" (the
                # tender's) at once - find_person_credentials_lapsing_before_
                # closing() (Finding 139) inherits the identical shape, so
                # this isn't limited to the original document case either.
                # _item_date()'s own priority order checks "closing_date"
                # BEFORE "expiry_date" (correct for new_tenders/submission_due,
                # which never set "expiry_date" at all) - so the trailing
                # "(date)" below used to silently resolve to "closing_date"
                # for this branch too, duplicating the exact date already
                # named in the sentence above it, while the document/
                # credential's own real expiry date never appeared in the
                # sent email anywhere. Confirmed directly: rendering a real
                # lapses_before_closing item printed "...closes (2027-01-05)
                # (2027-01-05)" - the same date twice - with the item's real
                # expiry_date (2027-01-15) never shown at all.
                if item.get("status") == "lapses_before_closing" and item.get("tender_label"):
                    bit = (f"{bit} (expires {item.get('expiry_date') or 'date unknown'}) - will have lapsed "
                           f"before {item['tender_label']} closes ({item.get('closing_date') or 'closing date on file'})")
                    lines.append(f"  - {bit}")
                else:
                    date = _item_date(item)
                    lines.append(f"  - {bit}" + (f" ({date})" if date else ""))
            if len(items) > 10:
                lines.append(f"  ... and {len(items) - 10} more")
        lines.append("")
    # Spec v3 §19 ("one primary action to the exact signed-in item"): a
    # single dashboard link, not a per-item deep link to each of the 8
    # section types' own different route shapes - that needs each section's
    # item ids/routes verified individually (new_tenders -> /discovery,
    # tender_tasks -> ?, listing_changes -> ?, etc.), which is a real,
    # separate piece of work, not something to guess at here and risk a
    # wrong/broken link in a customer-facing email. Flagged in AGENTS.md as
    # the honest remaining gap, not silently left as "links already work".
    lines.append(f"Open your dashboard: {APP_URL}/dashboard")
    lines.append("")
    lines.append("You're receiving this because you opted in to the daily digest at /company. "
                 "You can turn it off there at any time.")
    return "\n".join(lines)


def send_one(api_key, from_addr, digest, dry_run=False):
    """Returns (status, detail): status is 'sent', 'skipped_empty',
    'skipped_no_email', 'dry_run' or 'failed'. Never raises - a send failure
    is reported, not propagated, so one person's bad address/timeout never
    stops the batch (see module docstring)."""
    email = digest["person"].get("email")
    if not email or "@" not in email:
        return "skipped_no_email", "no e-mail on file for this person"
    if not has_content(digest):
        return "skipped_empty", "nothing to report today"

    subject = f"Your Tender Ready daily digest - {digest.get('company_name') or ''}".strip()
    body = render_text(digest)

    if dry_run:
        return "dry_run", f"would send to {email!r} ({len(body)} chars)"

    payload = json.dumps({"from": from_addr, "to": [email], "subject": subject, "text": body}).encode("utf-8")
    req = urllib.request.Request(
        RESEND_ENDPOINT, data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    for attempt in range(2):  # the original attempt, plus one retry on a 429 only
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
            return "sent", email
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                try:
                    wait = min(float(retry_after), MAX_RETRY_AFTER) if retry_after else 2.0
                except ValueError:
                    wait = 2.0  # Retry-After can be an HTTP-date, not just seconds
                time.sleep(max(wait, 0))
                continue
            detail = e.read().decode("utf-8", "replace")[:300]
            return "failed", f"Resend rejected the send to {email!r}: HTTP {e.code} {detail}"
        except Exception as e:
            return "failed", f"Could not send to {email!r}: {type(e).__name__}: {e}"


def mark_delivered_items(sent_digests):
    """Marks every re-assessed-tender downgrade and tender update that rode
    along (daily_digest.py's own `_delivered_downgrades`/
    `_delivered_tender_updates` keys) in a digest THIS RUN CONFIRMED SENT -
    never a digest that was skipped, failed, or merely built. This is the
    real fix for Finding, 2026-11-06: daily_digest.py used to mark both as
    digested unconditionally at build time, before this script had even
    tried to send anything - the same "claimed a one-time token before the
    send was confirmed" shape already fixed for every other notification
    type in this codebase. Moving the write here, gated on an actual `sent`
    status, closes it for these two as well.

    Never raises: a missing/unreachable Supabase credential here means the
    marks are skipped, not that sending fails - the safe direction is "carry
    it again tomorrow" (a harmless duplicate line in an already-opted-in
    person's digest), never the silent, permanent loss the old call site
    risked. One summary alert on failure, not one per item (same "don't
    flood Sarel" rule the rest of this module already follows)."""
    downgrade_ids = {oid for d in sent_digests for oid in d.get("_delivered_downgrades") or []}
    update_keys = {(u["company_id"], u["watched_document_id"])
                   for d in sent_digests for u in d.get("_delivered_tender_updates") or []}
    if not downgrade_ids and not update_keys:
        return

    client = company_profiles.RestClient.from_env()
    if client is None:
        print(f"NOTE: {len(downgrade_ids)} re-assessed tender(s) and {len(update_keys)} tender update(s) were "
              "sent today but could not be marked as digested - NEXT_PUBLIC_SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY "
              "aren't set in this step. They'll be carried again in tomorrow's digest (a harmless duplicate), "
              "never silently lost.")
        system_alerts.record(
            "digest_send",
            f"Sent {len(sent_digests)} digest(s) but could not mark {len(downgrade_ids)} re-assessed tender(s)/"
            f"{len(update_keys)} tender update(s) as digested - Supabase credentials are not set for this step. "
            "They will be carried again tomorrow (safe), but this should be fixed so marking actually happens.",
            "warning",
        )
        return

    if downgrade_ids:
        try:
            discovery_downgrades.mark_digested(client, [{"opportunity_id": oid} for oid in downgrade_ids])
            print(f"  marked {len(downgrade_ids)} re-assessed tender(s) as digested (confirmed sent today)")
        except Exception as e:
            print(f"WARNING: could not mark {len(downgrade_ids)} re-assessed tender(s) as digested ({e}) - "
                  "they will be carried again tomorrow.")
            system_alerts.record("digest_send", f"Could not mark {len(downgrade_ids)} re-assessed tender(s) "
                                 f"as digested after a confirmed send: {type(e).__name__}: {e}", "warning")

    if update_keys:
        try:
            watch_tender_updates.mark_digested(
                client, [{"company_id": cid, "watched_document_id": wid} for cid, wid in update_keys])
            print(f"  marked {len(update_keys)} tender update(s) as digested (confirmed sent today)")
        except Exception as e:
            print(f"WARNING: could not mark {len(update_keys)} tender update(s) as digested ({e}) - "
                  "they will be carried again tomorrow.")
            system_alerts.record("digest_send", f"Could not mark {len(update_keys)} tender update(s) "
                                 f"as digested after a confirmed send: {type(e).__name__}: {e}", "warning")


# This script's own source of truth for daily_digest.READINESS_TABLE
# (migration 0041) - duplicated rather than imported (importing daily_digest.py
# here for one string constant would pull in its entire, much heavier import
# chain - etenders_national/gov_sources/tender_changes/assess_tender/etc. -
# into this deliberately lightweight send script, which this module's own
# docstring already says never re-reads Supabase/scores tenders). A fixed
# Postgres table name, not business logic that could drift independently.
READINESS_SEEN_TABLE = "digest_readiness_seen"  # 0041


def mark_seen_rows_delivered(seen_pending_path, sent_digests):
    """Finding 528 (QA pass, 2026-12-01, notify rotation): daily_digest.py
    used to write deadline_reminders_seen/digest_readiness_seen rows
    unconditionally, in its own build step, the moment a document/
    registration-expiry or readiness-change reminder was found due - before
    a single digest had even been built, let alone sent by THIS script, in
    its own later, separate Actions step. The exact same "claimed a one-
    time token before the send was confirmed" shape mark_delivered_items()
    above already fixes for tender updates/re-assessed tenders - these two
    seen-stores had the identical gap and were simply never audited for it
    in that pass.

    daily_digest.py now computes the rows it WOULD write (never writing
    them) and hands them over via --seen-pending-out; this function writes
    them for real, but only the rows whose own company_id had at least one
    digest THIS RUN CONFIRMED SENT - the same per-company scope these two
    seen-stores already use everywhere else (document_expiry/
    readiness_changes are company-wide signals, shown to however many
    people at that company have a visible role for them, not a single
    recipient's own one-time token like a tender update/downgrade is) - so
    "at least one person at this company actually received this run's
    digest" is the correct granularity here, not an approximation of it.

    Never raises: a missing/unreadable --seen-pending-out file, or a
    Supabase write failure, means these rows are simply not marked seen -
    the safe direction, same as mark_delivered_items() above. Nothing here
    is written if nothing was sent (sent_digests empty) or no pending file
    was given (seen_pending_path is None) - both leave every row to be
    found due again tomorrow, a harmless duplicate, never a silent loss."""
    if not seen_pending_path or not sent_digests:
        return
    try:
        pending = json.load(open(seen_pending_path))
    except (OSError, json.JSONDecodeError) as e:
        print(f"NOTE: could not read {seen_pending_path!r} ({e}) - this run's deadline-reminder/readiness-change "
              "seen-store rows were not written. They'll be found due again tomorrow (a harmless duplicate), "
              "never silently lost.")
        system_alerts.record("digest_send", f"Could not read the pending seen-rows file ({seen_pending_path}) "
                             f"after a confirmed send: {type(e).__name__}: {e}", "warning")
        return
    seen_rows = pending.get("seen_rows") or []
    readiness_rows = pending.get("readiness_rows") or []
    if not seen_rows and not readiness_rows:
        return

    sent_company_ids = {d["_company_id"] for d in sent_digests if d.get("_company_id")}
    deliver_seen = [r for r in seen_rows if r.get("company_id") in sent_company_ids]
    deliver_readiness = [r for r in readiness_rows if r.get("company_id") in sent_company_ids]
    skipped = (len(seen_rows) - len(deliver_seen)) + (len(readiness_rows) - len(deliver_readiness))
    if skipped:
        print(f"  {skipped} pending seen-store row(s) held back (their own company had no confirmed send this "
              "run) - will be found due again, not lost.")
    if not deliver_seen and not deliver_readiness:
        return

    client = company_profiles.RestClient.from_env()
    if client is None:
        print(f"NOTE: {len(deliver_seen)} deadline-reminder and {len(deliver_readiness)} readiness-change seen-store "
              "row(s) were confirmed delivered today but could not be written - NEXT_PUBLIC_SUPABASE_URL/"
              "SUPABASE_SERVICE_ROLE_KEY aren't set in this step. They'll be found due again tomorrow (a harmless "
              "duplicate), never silently lost.")
        system_alerts.record(
            "digest_send",
            f"Confirmed delivery for {len(deliver_seen)} deadline-reminder/{len(deliver_readiness)} readiness-change "
            "seen-store row(s) but could not write them - Supabase credentials are not set for this step. They will "
            "be carried again tomorrow (safe), but this should be fixed so the write actually happens.",
            "warning",
        )
        return

    if deliver_seen:
        try:
            watch_deadlines.write_seen_rows(client, deliver_seen)
            print(f"  marked {len(deliver_seen)} deadline-reminder seen-store row(s) as reported (confirmed sent today)")
        except Exception as e:
            print(f"WARNING: could not write {len(deliver_seen)} deadline-reminder seen-store row(s) ({e}) - "
                  "they will be found due again tomorrow.")
            system_alerts.record("digest_send", f"Could not write {len(deliver_seen)} deadline-reminder seen-store "
                                 f"row(s) after a confirmed send: {type(e).__name__}: {e}", "warning")

    if deliver_readiness:
        try:
            for i in range(0, len(deliver_readiness), 200):
                client.upsert(READINESS_SEEN_TABLE, deliver_readiness[i:i + 200], "company_id,field_provenance_id")
            print(f"  marked {len(deliver_readiness)} readiness-change seen-store row(s) as reported (confirmed sent today)")
        except Exception as e:
            print(f"WARNING: could not write {len(deliver_readiness)} readiness-change seen-store row(s) ({e}) - "
                  "they will be found due again tomorrow.")
            system_alerts.record("digest_send", f"Could not write {len(deliver_readiness)} readiness-change "
                                 f"seen-store row(s) after a confirmed send: {type(e).__name__}: {e}", "warning")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("digest_json", help="the --out file daily_digest.py wrote")
    ap.add_argument("--seen-pending", default=None,
                     help="the --seen-pending-out file daily_digest.py wrote (deadline-reminder/readiness-change "
                          "seen-store rows this run found due, not yet written to Supabase) - written for real "
                          "here, only for the company(ies) this run actually confirms a digest reached. Omit to "
                          "skip writing them at all (they'll be found due again next run, never lost).")
    ap.add_argument("--dry-run", action="store_true",
                     help="never POSTs to Resend regardless of RESEND_API_KEY - just prints what would be sent")
    args = ap.parse_args()

    try:
        digests = json.load(open(args.digest_json))
    except (OSError, json.JSONDecodeError) as e:
        print(f"ERROR: could not read {args.digest_json!r} ({e}).")
        sys.exit(1)

    api_key = os.environ.get("RESEND_API_KEY")
    from_addr = os.environ.get("DIGEST_FROM_ADDRESS") or DEFAULT_FROM

    if not api_key and not args.dry_run:
        # Honest degradation (task requirement): never crash, never pretend
        # to have sent anything, log clearly why, once - not once per person.
        print(f"RESEND_API_KEY is not set - {len(digests)} digest(s) were built but NONE will be sent.")
        print("See this module's own docstring ('REQUIRED SETUP') for exactly what to add and where to get it.")
        system_alerts.record(
            "digest_send",
            f"RESEND_API_KEY is not set - {len(digests)} daily digest(s) were built but not sent. "
            "See engine/notify/send_digest_emails.py's docstring for setup.",
            "warning",
        )
        sys.exit(0)

    results = {"sent": 0, "skipped_empty": 0, "skipped_no_email": 0, "failed": 0, "dry_run": 0}
    failures = []
    sent_digests = []  # only digests this run actually confirmed sent - see mark_delivered_items() below
    for d in digests:
        # send_one()'s own try/except only guards the actual Resend call -
        # a malformed entry (e.g. no "person" key at all, from a partial/
        # corrupted --out write) raises a bare KeyError before that, which
        # used to abort every subsequent digest in the batch uncaught, with
        # no alert. Enterprise-readiness audit round 2, 2026-10-20.
        try:
            status, detail = send_one(api_key, from_addr, d, dry_run=args.dry_run)
            results[status] += 1
            label = d["person"].get("name") or d["person"].get("email") or "(unnamed)"
            print(f"  {status:<16} {label:<28} {detail}")
            if status == "failed":
                failures.append(detail)
            elif status == "sent":
                sent_digests.append(d)
        except Exception as e:
            results["failed"] += 1
            print(f"  failed           (unreadable digest entry)      {type(e).__name__}: {e}")
            failures.append(f"Could not process one digest entry: {type(e).__name__}: {e}")

    print(f"\n{results['sent']} sent, {results['skipped_empty']} skipped (nothing to report), "
          f"{results['skipped_no_email']} skipped (no e-mail on file), {results['failed']} failed"
          + (f", {results['dry_run']} dry-run" if args.dry_run else "") + ".")

    # One summary alert if anything failed - never one per person (same
    # "don't flood Sarel" rule as discovered_opportunity_documents, 0071).
    if failures and not args.dry_run:
        system_alerts.record(
            "digest_send",
            f"{len(failures)} of {len(digests)} daily digest email(s) failed to send:\n" + "\n".join(failures[:20]),
            "error",
        )

    if not args.dry_run:
        mark_delivered_items(sent_digests)
        mark_seen_rows_delivered(args.seen_pending, sent_digests)


if __name__ == "__main__":
    main()
