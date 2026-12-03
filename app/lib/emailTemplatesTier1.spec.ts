import { describe, expect, it } from "vitest";
import { corrigendumAlertEmail } from "./emailTemplatesTier1";

// Finding 446: corrigendumAlerts.ts's changesForDoc() now produces a
// { kind: "briefing", date: null, cancelled: true, ... } TenderChange for a
// buyer addendum that cancels (or makes non-compulsory) a briefing session -
// a real sentinel, not "no briefing information at all". This file's own
// row-mapping used to assume every "briefing"/"closing_date" TenderChange
// carries a real date string (new Date(c.date), escapeHtml(formatDate(c.date)
// ?? c.date)) - escapeHtml() calls `.replace()` directly on its argument with
// no null guard, so rendering a cancelled briefing's `date: null` would throw
// a real TypeError (`Cannot read properties of null (reading 'replace')`),
// not just render wrong. No test exercised this shape at all before this
// fix (no app/lib/emailTemplatesTier1.spec.ts existed).
describe("corrigendumAlertEmail - briefing cancellation (Finding 446)", () => {
  const base = {
    reference: "SANRAL/N3/01", tenderTitle: "N3 upgrade", buyerShortName: "SANRAL",
    companyName: "Acme Civils", appUrl: "https://app.example", tenderId: "t1",
  };

  it("renders a cancelled briefing without throwing, with a clear 'cancelled' message - not a date", () => {
    const email = corrigendumAlertEmail({
      ...base,
      changes: [{ kind: "briefing", date: null, previousDate: null, quote: "the compulsory briefing is hereby cancelled", cancelled: true }],
    });
    expect(email.html).toContain("Cancelled or no longer compulsory");
    expect(email.text).toContain("Cancelled or no longer compulsory");
    // Never a raw "null" or an "Invalid Date" leaking into the real email.
    expect(email.html).not.toMatch(/null/i);
    expect(email.html).not.toMatch(/invalid date/i);
  });

  it("renders a cancelled briefing alongside a real closing_date change in the same addendum, without losing either fact", () => {
    const email = corrigendumAlertEmail({
      ...base,
      changes: [
        { kind: "closing_date", date: "2026-12-01", previousDate: "2026-11-15", quote: "closing moved" },
        { kind: "briefing", date: null, previousDate: null, quote: "briefing cancelled", cancelled: true },
      ],
    });
    expect(email.text).toContain("Closing date");
    expect(email.text).toContain("Briefing date: Cancelled or no longer compulsory");
  });
});

// QA Edge-Case pass: tender_updates.py's classify_document() computes a real
// "same" direction (closing.py:264 - `direction = ... "same" if new == base ...`)
// for an addendum that RESTATES the closing date already on file (a common
// real shape: an addendum changes something else and merely repeats the
// existing closing date for context, or a later addendum re-confirms a date
// an earlier addendum already applied). tenderUpdates.ts's own
// closingDateLine() (the live Tender Workspace card) already reads that real
// `direction` field and renders "Closing date confirmed as X." for it - but
// changesForDoc() never propagates `direction` into the TenderChange this
// email renders, and corrigendumAlertEmail()'s own row-mapping re-derives a
// direction purely from `previousDate`/`date` with only two branches (later/
// earlier) - no equality case at all. So previousDate === date (the ONLY
// signal this function has for a restated/unchanged date) falls through to
// the "moved earlier" branch: a company would be told a deadline moved
// earlier when it is byte-for-byte unchanged.
describe("corrigendumAlertEmail - closing date restated unchanged (no real change)", () => {
  const base = {
    reference: "SANRAL/N3/01", tenderTitle: "N3 upgrade", buyerShortName: "SANRAL",
    companyName: "Acme Civils", appUrl: "https://app.example", tenderId: "t1",
  };

  it("never claims the closing date 'moved earlier' when previousDate equals date", () => {
    const email = corrigendumAlertEmail({
      ...base,
      changes: [{ kind: "closing_date", date: "2026-12-01", previousDate: "2026-12-01", quote: "closing date remains 1 December 2026" }],
    });
    expect(email.text).not.toMatch(/moved earlier/i);
    expect(email.text).not.toMatch(/moved later/i);
  });
});
