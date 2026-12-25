#!/usr/bin/env node
// Tier 1 - Buyer Corrigenda / Addenda Alert (notification engine migration
// brief, 2026-10-27). Wires the orphaned corrigendumAlertEmail() template
// (lib/emailTemplatesTier1.ts) - it existed, with a header comment already
// describing the intended data source, but no sender script ever called it.
// The "legacy" mechanism this replaces: the Claude-scheduled "Tender
// update/addendum watch" check-in running engine/discovery/watch_tender_updates.py
// and e-mailing a plain-text report via a Gmail connector by hand.
//
// Deliberately does NOT re-implement that script's detection logic (reading
// eTenders/SANRAL, classifying documents, extracting closing/briefing-date
// changes) in TypeScript - that logic lives in engine/, already works, and
// duplicating it here would be the exact wrong-layer rebuild this project's
// own conventions warn against (see lib/savingsEstimateCalculator.ts's
// header for the same "one formula, checked once" principle applied
// elsewhere). Instead, this script reads what that Python watch already
// writes - tender_update_notifications (migration 0039/0048), one row per
// (company, newly-seen document) - and is purely the render-and-send half.
//
// Dedup: tender_update_notifications.alerted_at/digested_at serve the
// Python watch's OWN purposes (alerted_at = included in its own report;
// digested_at = carried by the Python daily digest) and are left untouched
// here. This script uses its own, independent claim via
// claim_notification() (migration 0093), keyed per (document, company,
// recipient) - safe to run on every row every time; a row already sent
// through this exact key is a no-op claim, not a re-send.
//
// Submission-suppression: tender_update_notifications.pipeline_stage is the
// stage AT THE TIME the update was found (denormalised by watch_tender_updates.py's
// own notify()). 'won'/'lost' are genuinely terminal - skipped. 'submitted'
// is deliberately NOT suppressed: watch_tender_updates.py's own header
// comment is explicit that an addendum before closing can still require a
// resubmission even after a company has submitted, so stopping alerts at
// 'submitted' would reintroduce the exact gap this feature was built to
// close. (This app's real pipeline_stage enum - found/assessing/building/
// submitted/briefing_shortlisted/won/lost, migrations 0021/0105 - has no
// 'dispatched'/'awarded'/'declined' value; a literal filter against those
// strings would silently match nothing.)
//
// Consent: bypasses company_members.daily_digest_opt_in on purpose (Sarel,
// 2026-10-30) - an addendum on a tender this company is actively pursuing
// is critical, bid-protecting information, not a discretionary digest.
// Recipients resolved via lib/notificationRecipients.ts's
// criticalBidRecipients() - every registered company_members email,
// unconditionally. Stage filtering (keeps everything except won/lost, see
// above) is UNCHANGED from before this - only the recipient gate moved.
//
// Run: node --experimental-strip-types scripts/send-corrigendum-alerts.ts
// Needs: NEXT_PUBLIC_SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, RESEND_API_KEY
import type { SupabaseClient } from "@supabase/supabase-js";
import { createClient } from "@supabase/supabase-js";
import { corrigendumAlertEmail } from "../lib/emailTemplatesTier1.ts";
import { sendTransactionalEmail } from "../lib/resendEmail.ts";
import { criticalBidRecipients } from "../lib/notificationRecipients.ts";
import { changesForDoc, isCorrigendumCandidate, type WatchedDocRow } from "../lib/corrigendumAlerts.ts";
import { parseSenderCliArgs, printDryRunTable, testIdempotencyKey, type DryRunRow } from "../lib/senderCliArgs.ts";

type SupabaseService = SupabaseClient;

export type CorrigendumSendContext = {
  watchedDocumentId: string;
  companyId: string;
  tenderId: string;
  contractNo: string;
  subject: string;
  html: string;
  text: string;
};

export type CorrigendumSendResult = { sent: number; skippedAlreadySent: number };

/**
 * Sends one rendered corrigendum/addendum alert to each address in
 * `sendTo`, independently isolated per recipient.
 *
 * Finding 644 (standing solution-architect review, notify rotation):
 * PR #557 (Finding 609) added row/candidate-level isolation around this
 * script's own per-candidate read/render/send sequence in `main()` (a
 * try/catch around the whole loop body), but that same diff's own
 * per-recipient loop - over `sendTo`, this company's full
 * `criticalBidRecipients()` list, NOT a single address - was left exactly
 * as it was before: a bare `for` loop with no isolation of its own, nested
 * one level inside the new row-level catch. The established fact every
 * sibling fix in this window relies on (see PR #557's own header comment,
 * and Findings 623/630/633/637) still applies here: `claim_notification`,
 * `sendTransactionalEmail`, and `record_notification_sent` can each
 * genuinely throw/reject rather than resolve to `{ error }` on a real
 * network failure. `criticalBidRecipients()` returns EVERY registered
 * `company_members` email for a company, unconditionally, by design (see
 * `lib/notificationRecipients.ts`'s own header) - so any company with more
 * than one registered member hits this loop on every real run. Before this
 * fix, one recipient's own transient failure (claim throwing, send
 * throwing, or the log-write throwing) propagated straight out of this
 * loop and was caught only by PR #557's own outer, per-candidate catch -
 * silently losing every OTHER recipient's alert for the exact same
 * tender/document too, not just the broken recipient's. Confirmed real
 * below with a fake client whose `claim_notification` rejects for the
 * first of two recipients: before this fix, the second recipient's own
 * claim/send/log was never even attempted.
 */
export async function sendCorrigendumAlertToRecipients(
  supabase: SupabaseService,
  sendTo: string[],
  ctx: CorrigendumSendContext,
  testRecipient: string | null,
): Promise<CorrigendumSendResult> {
  let sent = 0;
  let skippedAlreadySent = 0;
  for (const email of sendTo) {
    try {
      const realKey = `corrigendum-${ctx.watchedDocumentId}-${ctx.companyId}-${email}`;
      const idempotencyKey = testRecipient ? testIdempotencyKey(realKey) : realKey;
      const { data: claimed, error: claimError } = await supabase.rpc("claim_notification", {
        p_idempotency_key: idempotencyKey,
        p_notification_type: "corrigendum_alert",
      });
      if (claimError) {
        console.error(`claim_notification failed for ${idempotencyKey}`, claimError);
        continue;
      }
      if (!claimed) {
        skippedAlreadySent++;
        continue;
      }

      const result = await sendTransactionalEmail({ to: email, subject: ctx.subject, html: ctx.html, text: ctx.text, from: "ops" });
      if (result.status === "sent") sent++;
      else console.log(`  ${result.status} -> ${email} (${ctx.contractNo})`);

      const { error: logError } = await supabase.rpc("record_notification_sent", {
        p_idempotency_key: idempotencyKey,
        p_notification_type: "corrigendum_alert",
        p_recipient_email: email,
        p_company_id: ctx.companyId,
        p_tender_id: ctx.tenderId,
        p_subject: ctx.subject,
        p_status: result.status,
        p_resend_id: result.status === "sent" ? result.resendId : null,
        p_error: result.status === "failed" ? result.error : null,
      });
      if (logError) console.error("record_notification_sent failed for corrigendum_alert", logError);
    } catch (e) {
      console.error(
        `corrigendum alert to ${email} failed for watched_document ${ctx.watchedDocumentId}, company ${ctx.companyId} - skipping this recipient only, other recipients for the same candidate still processed`,
        e,
      );
      continue;
    }
  }
  return { sent, skippedAlreadySent };
}

async function main() {
  const { dryRun, companyId: scopeCompanyId, testRecipient } = parseSenderCliArgs(process.argv.slice(2));
  const url = process.env.NEXT_PUBLIC_SUPABASE_URL;
  const serviceKey = process.env.SUPABASE_SERVICE_ROLE_KEY;
  if (!url || !serviceKey) {
    console.error("NEXT_PUBLIC_SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must both be set.");
    process.exit(1);
  }
  const appUrl = process.env.APP_URL || "https://tender-ready.vercel.app";

  if (!dryRun && !process.env.RESEND_API_KEY) {
    console.log("RESEND_API_KEY not set - not sending or claiming any corrigendum alert this run (will retry once a key is added).");
    return;
  }

  const supabase = createClient(url, serviceKey);

  // Bounded window, not the whole table's history: a notification row this
  // old has already been through every prior run's claim attempt, so
  // nothing new to find past this horizon - same reasoning
  // deadlineReminderCandidates() bounds its own tender read.
  const sinceIso = new Date(Date.now() - 14 * 24 * 60 * 60 * 1000).toISOString();
  let query = supabase
    .from("tender_update_notifications")
    .select("company_id, watched_document_id, tender_id, pipeline_stage, created_at")
    .gte("created_at", sinceIso);
  if (scopeCompanyId) query = query.eq("company_id", scopeCompanyId);
  const { data: rows, error: rowsError } = await query;
  if (rowsError) {
    console.error("Could not read tender_update_notifications", rowsError);
    process.exit(1);
  }
  const candidates = (rows ?? []).filter(isCorrigendumCandidate);
  if (candidates.length === 0) {
    console.log("No corrigendum/addendum notifications in the last 14 days worth alerting on.");
    return;
  }

  const dryRunRows: DryRunRow[] = [];
  let sent = 0;
  let skippedAlreadySent = 0;
  let skippedNoRecipients = 0;

  for (const row of candidates) {
    const { data: doc, error: docError } = await supabase
      .from("tender_watched_documents")
      .select("id, kind, title, summary, changes")
      .eq("id", row.watched_document_id)
      .maybeSingle();
    if (docError || !doc) {
      console.error(`Could not read tender_watched_documents ${row.watched_document_id}`, docError);
      continue;
    }
    const { data: tender, error: tenderError } = await supabase
      .from("tenders")
      .select("id, contract_no, description, buyer")
      .eq("id", row.tender_id)
      .maybeSingle();
    if (tenderError || !tender) {
      console.error(`Could not read tender ${row.tender_id}`, tenderError);
      continue;
    }
    const { data: company } = await supabase.from("companies").select("legal_name").eq("id", row.company_id).maybeSingle();

    const recipients = await criticalBidRecipients(supabase, row.company_id);
    const companyName = company?.legal_name || "your company";

    const { subject, html, text } = corrigendumAlertEmail({
      reference: tender.contract_no || tender.id,
      tenderTitle: tender.description,
      buyerShortName: tender.buyer || "the buyer",
      companyName,
      changes: changesForDoc(doc as WatchedDocRow),
      appUrl,
      tenderId: tender.id,
    });

    if (dryRun) {
      dryRunRows.push({
        companyName,
        companyId: row.company_id,
        recipients,
        targetItems: tender.contract_no || tender.id,
        subject,
        status: recipients.length === 0 ? "Skipped (no recipients)" : "Simulated OK",
      });
      continue;
    }

    if (recipients.length === 0) {
      skippedNoRecipients++;
      continue;
    }

    const sendTo = testRecipient ? [testRecipient] : recipients;
    const { sent: sentThisRow, skippedAlreadySent: skippedThisRow } = await sendCorrigendumAlertToRecipients(
      supabase,
      sendTo,
      {
        watchedDocumentId: row.watched_document_id,
        companyId: row.company_id,
        tenderId: tender.id,
        contractNo: tender.contract_no ?? tender.id,
        subject,
        html,
        text,
      },
      testRecipient,
    );
    sent += sentThisRow;
    skippedAlreadySent += skippedThisRow;
  }

  if (dryRun) {
    printDryRunTable("Corrigenda / Addenda Alerts", dryRunRows);
    return;
  }

  console.log(`Corrigendum alerts: ${sent} sent, ${skippedAlreadySent} already sent before, ${skippedNoRecipients} skipped (no recipients).`);
}

if (import.meta.url === `file://${process.argv[1]}`) {
  main();
}
