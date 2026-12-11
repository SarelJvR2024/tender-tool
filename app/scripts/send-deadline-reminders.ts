#!/usr/bin/env node
// Deadline-reminder email: "closing in 3 days / 24 hours", triggered off
// the exact same facts lib/notifications.ts's getNotifications() already
// surfaces to the topbar bell (same tenders+tender_packs join,
// DEADLINE_WINDOW_DAYS=14, daysUntil() math) - see lib/deadlineReminders.ts.
//
// A STANDALONE SCRIPT, not a Next.js route, run on a schedule by
// .github/workflows/deadline-reminders.yml - the same architecture this
// repo already uses for any genuinely cross-tenant backend job (see
// engine/notify/daily_digest.py + daily-digest.yml), because this task
// needs to read every company's closing tenders and members' emails in one
// run, which needs the Supabase SERVICE ROLE key - and this Next.js app
// itself never holds that key (see supabase/migrations/0077's own header
// comment: "this Next.js app never holds the Supabase service-role key...
// only engine/*, the bridge workers, do"). This script is the Node/
// TypeScript equivalent of that same rule for this one job, run outside
// the deployed app, same as the Python digest sender.
//
// Consent: a closing deadline on a tender this company is still actively
// pursuing is critical, bid-protecting information, not a discretionary
// digest - Sarel's own call (2026-10-30) after finding that gating it on
// company_members.daily_digest_opt_in (migration 0073, "opt-in, never
// opt-out") meant 32 of 33 real companies in production had never seen one,
// because that flag's own UI frames it as a generic "daily digest" nobody
// had a reason to turn on. Recipients resolved via
// lib/notificationRecipients.ts's criticalBidRecipients() instead -
// EVERY registered company_members email, unconditionally, deliberately
// bypassing that flag. Candidate selection (deadlineReminderCandidates(),
// lib/deadlineReminders.ts) excludes submitted/briefing_shortlisted/won/lost
// so this never fires once the deadline it's warning about no longer
// applies.
//
// Recipient emails resolved via lib/notificationRecipients.ts's
// criticalBidRecipients() (company_notification_recipients() RPC, migration
// 0094/0095) - NOT company_member_labels() (0033), which this script called
// until 2026-10-24: that RPC gates on auth.uid(), NULL for this script's
// service-role caller, so it silently returned zero rows every run - this
// script was very likely sending nobody a deadline reminder. Real bug,
// found and fixed same day Sarel asked for it - see
// docs/specs/System-Status.md.
//
// Run: node --experimental-strip-types scripts/send-deadline-reminders.ts
// Needs: NEXT_PUBLIC_SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, RESEND_API_KEY
// (missing RESEND_API_KEY: this run exits early and claims NOTHING via
// record_deadline_reminder_sent - that claim is one-time-only, so claiming
// it without actually sending would permanently waste it; see main()).
import type { SupabaseClient } from "@supabase/supabase-js";
import { createClient } from "@supabase/supabase-js";
import { daysUntil } from "../lib/dates.ts";
import { deadlineReminderCandidates, tendersWithCancellationNotice, type DeadlineReminderCandidate, type DeadlineReminderTenderRow, type DeadlineWatchedDocRow } from "../lib/deadlineReminders.ts";
import { deadlineReminderEmail } from "../lib/emailTemplates.ts";
import { sendTransactionalEmail } from "../lib/resendEmail.ts";
import { criticalBidRecipients } from "../lib/notificationRecipients.ts";
import { fetchAllRows } from "../lib/supabasePaging.ts";

type SupabaseService = SupabaseClient;

/**
 * Sends (or skips) every candidate, each independently claimed/dedupe-gated.
 * Split out from main() so the ordering below is independently testable with
 * a mocked Supabase client - this exact ordering is the fix for a real bug
 * found 2026-11-06 (see this function's own recipients-before-claim comment).
 */
export async function processDeadlineReminderCandidates(
  supabase: SupabaseService,
  candidates: DeadlineReminderCandidate[],
  appUrl: string,
): Promise<{ sent: number; skippedAlreadySent: number; skippedNoMembers: number }> {
  let sent = 0;
  let skippedAlreadySent = 0;
  let skippedNoMembers = 0;

  for (const { tender, companyId, daysLeft, threshold } of candidates) {
    // Recipients looked up and checked BEFORE the one-time claim, not after
    // (standing review, 2026-11-06 - the same "claim before something that
    // can genuinely fail/be empty" bug class scripts/send-returnables-digest.ts
    // was already fixed for, 2026-10-30, just under a different RPC name
    // - record_deadline_reminder_sent, not claim_notification - so the prior
    // pass's grep for claim_notification callers never found this one).
    // record_deadline_reminder_sent's own claim is a one-time-ever token
    // (this file's own header comment); claiming it for a company with zero
    // registered members, then never sending because of that, would
    // permanently waste this exact tender/company/threshold reminder - even
    // after that company later adds a member, days before the same tender's
    // closing date.
    const recipients = await criticalBidRecipients(supabase, companyId);
    if (recipients.length === 0) {
      skippedNoMembers++;
      continue;
    }

    const { data: claimed, error: claimError } = await supabase.rpc("record_deadline_reminder_sent", {
      p_tender_id: tender.id,
      p_company_id: companyId,
      p_threshold_days: threshold,
    });
    if (claimError) {
      console.error(`record_deadline_reminder_sent failed for tender ${tender.id}, company ${companyId}`, claimError);
      continue;
    }
    if (!claimed) {
      skippedAlreadySent++;
      continue;
    }

    const contractLabel = tender.contract_no || tender.description || "Tender";
    const { subject, html, text } = deadlineReminderEmail({
      contractLabel,
      closingDate: tender.closing_date!,
      daysLeft,
      appUrl,
      tenderId: tender.id,
    });

    for (const email of recipients) {
      const result = await sendTransactionalEmail({ to: email, subject, html, text });
      if (result.status === "sent") sent++;
      else console.log(`  ${result.status} -> ${email} (${contractLabel})`);
      const { error: logError } = await supabase.rpc("record_notification_sent", {
        p_idempotency_key: `deadline-reminder-${tender.id}-${companyId}-${threshold}-${email}`,
        p_notification_type: "deadline_reminder",
        p_recipient_email: email,
        p_company_id: companyId,
        p_tender_id: tender.id,
        p_subject: subject,
        p_status: result.status,
        p_resend_id: result.status === "sent" ? result.resendId : null,
        p_error: result.status === "failed" ? result.error : null,
      });
      if (logError) console.error("record_notification_sent failed for deadline_reminder", logError);
    }
  }

  return { sent, skippedAlreadySent, skippedNoMembers };
}

/**
 * QA finding (2026-11-12, this track's own pass): drops every candidate
 * whose tender has at least one `tender_watched_documents` row with
 * `kind === "cancellation"` - see `tendersWithCancellationNotice()`'s own
 * header (`lib/deadlineReminders.ts`) for the full reasoning (the same
 * shape Finding 448 fixed for `briefingReminders.ts`, a different signal
 * and a different consumer). Scoped to just the tender ids already in
 * play (typically a handful per run, not a full-table scan) - same shape
 * as `runBriefingReminders()`'s own identical secondary query
 * (`scripts/send-operational-alerts.ts`). Split out so this ordering is
 * independently testable with a mocked Supabase client, same convention as
 * `processDeadlineReminderCandidates()` above. Read-only - never writes
 * `tenders.closing_date` or `tender_watched_documents` itself. Fails OPEN
 * on a read error: logs and returns every candidate unfiltered, same
 * behaviour as before this fix existed, rather than risk silently losing a
 * real "closing in 3 days" warning over a flaky secondary query.
 */
export async function filterCancelledTenders(
  supabase: SupabaseService,
  candidates: DeadlineReminderCandidate[],
): Promise<DeadlineReminderCandidate[]> {
  if (candidates.length === 0) return candidates;
  const tenderIds = Array.from(new Set(candidates.map((c) => c.tender.id)));
  const { rows: docRows, error } = await fetchAllRows<DeadlineWatchedDocRow>(
    (from, to) =>
      supabase
        .from("tender_watched_documents")
        .select("tender_id, kind")
        .in("tender_id", tenderIds)
        .eq("kind", "cancellation")
        // .order("id") - standing QA/robustness review, notify rotation,
        // Finding 558: this read had no .order() at all before .range() -
        // the same "stable pagination tie-breaker" gap Finding 548/550/554
        // already fixed for this script's own siblings. With no ORDER BY,
        // Postgres/PostgREST make no promise that two separate paginated
        // requests return rows in the same relative order -
        // tender_watched_documents.id is this table's own primary key,
        // always available as a tie-breaker.
        .order("id")
        .range(from, to),
    20_000,
  );
  if (error) {
    console.error("deadline reminders: could not read tender_watched_documents for cancellation check", error);
    return candidates;
  }
  const cancelledTenderIds = tendersWithCancellationNotice(docRows);
  return candidates.filter((c) => !cancelledTenderIds.has(c.tender.id));
}

/**
 * Every tender with a closing_date on file, joined to its own tender_packs
 * (one row per tender per tracking company). Split out from main() so this
 * read is independently testable with a mocked Supabase client, same reason
 * processDeadlineReminderCandidates() was split out above.
 *
 * Paginated via fetchAllRows(), not a plain `.select()` - this runs under
 * the SERVICE ROLE key (RLS bypassed entirely) against `tenders`, the
 * shared/public table fed daily by every discovery scraper (0001: "not
 * tenant-scoped"), joined has-many to EVERY company's own tender_packs at
 * once (not one company's worth - deadlineReminderCandidates()'s own doc
 * comment is explicit that a tender tracked by several companies yields
 * several rows here). That is exactly the shape that silently hits
 * PostgREST's 1000-row db-max-rows cap (lib/supabasePaging.ts, confirmed
 * live 2026-10-23; same bug class as lib/marketPricing.ts PR #111,
 * lib/discoveryPagination.ts, lib/companyReadinessData.ts) well before any
 * single company's own data would - it sums EVERY company's tracked
 * tenders together. Past that cap this script would silently stop sending
 * "closing in 3 days / 24 hours" reminders for whichever tender/company
 * pairs sort past row 1000 - a missed bid deadline, not a cosmetic gap.
 *
 * .order("id") - standing QA/robustness review, notify rotation, Finding
 * 558: this read also had no .order() at all before .range() - the same
 * "stable pagination tie-breaker" gap fixed above for filterCancelledTenders().
 * tenders.id is this table's own primary key, already confirmed to hold
 * ~39,536 rows (lib/supabasePaging.ts's own header comment) - not a
 * hypothetical future-growth risk.
 */
export async function fetchDeadlineTenderRows(supabase: SupabaseService) {
  return fetchAllRows<DeadlineReminderTenderRow>(
    (from, to) =>
      supabase
        .from("tenders")
        .select("id, contract_no, description, closing_date, tender_packs!inner(company_id, pipeline_stage)")
        .not("closing_date", "is", null)
        .order("id")
        .range(from, to),
    20_000,
  );
}

async function main() {
  const url = process.env.NEXT_PUBLIC_SUPABASE_URL;
  const serviceKey = process.env.SUPABASE_SERVICE_ROLE_KEY;
  if (!url || !serviceKey) {
    console.error("NEXT_PUBLIC_SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must both be set.");
    process.exit(1);
  }
  const appUrl = process.env.APP_URL || "https://tender-ready.vercel.app";

  // Checked up front, not per-candidate: if RESEND_API_KEY isn't set yet,
  // this run must NOT claim any reminder via record_deadline_reminder_sent -
  // that claim is a one-time-only token (the table's own unique constraint),
  // so claiming it now would permanently waste it even though nothing was
  // actually emailed, and a later run (once a real key is added) could never
  // send that specific 3-day/24-hour reminder at all. Logged once, like
  // engine/notify/send_digest_emails.py's own identical rule for the daily
  // digest - never a crash, never a false "sent".
  if (!process.env.RESEND_API_KEY) {
    console.log("RESEND_API_KEY not set - not sending or claiming any reminder this run (will retry once a key is added).");
    return;
  }

  const supabase = createClient(url, serviceKey);

  const { rows: tenderRows, error: tenderError } = await fetchDeadlineTenderRows(supabase);
  if (tenderError) {
    console.error("Could not read tenders", tenderError);
    process.exit(1);
  }

  // One entry per (tender, COMPANY, threshold) - tender_packs!inner above is
  // a has-many embed, so a tender tracked by several companies yields
  // several entries here, each handled (and dedupe-claimed) independently.
  // See deadlineReminderCandidates()'s own doc comment for why this can't
  // just be tender.tender_packs[0] (QA Finding, 2026-10-22).
  const candidates = deadlineReminderCandidates(tenderRows, daysUntil);

  if (candidates.length === 0) {
    console.log("No tenders at a 3-day or 24-hour reminder threshold today.");
    return;
  }

  // QA finding (2026-11-12): drop any candidate whose tender the buyer has
  // already cancelled outright - see filterCancelledTenders()'s own header.
  const liveCandidates = await filterCancelledTenders(supabase, candidates);
  if (liveCandidates.length === 0) {
    console.log(
      `No tenders at a 3-day or 24-hour reminder threshold today (${candidates.length} candidate(s) suppressed - every one was for a tender with a cancellation notice on file).`
    );
    return;
  }

  const { sent, skippedAlreadySent, skippedNoMembers } = await processDeadlineReminderCandidates(supabase, liveCandidates, appUrl);

  console.log(
    `Deadline reminders: ${sent} sent, ${skippedAlreadySent} already sent today, ${skippedNoMembers} with no registered company member, out of ${liveCandidates.length} candidate tender/company/threshold pair(s) (${candidates.length - liveCandidates.length} suppressed for a cancelled tender).`
  );
}

// Only runs main() when this file is executed directly (`node
// --experimental-strip-types scripts/send-deadline-reminders.ts`), not when
// a test file imports processDeadlineReminderCandidates() above - otherwise
// every test run would also fire off a real (doomed, since test env vars
// aren't real Supabase credentials) network call and `process.exit(1)`.
if (import.meta.url === `file://${process.argv[1]}`) {
  main().catch((e) => {
    console.error("send-deadline-reminders failed", e);
    process.exit(1);
  });
}
