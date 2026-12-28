import { describe, expect, it } from "vitest";
import { corrigendumAlertEmail, printSignCutoffEmail } from "./emailTemplatesTier1";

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

// Finding 664: printSignCutoffEmail()'s pill badge disagreed with its own
// subject line about which cutoff window (24h vs 48h) the email was for -
// the same "subject/body disagreement about status" shape Finding 657 fixed
// in founderDailyDigestEmail(), just in a different template.
describe("printSignCutoffEmail - urgency pill must agree with the subject line (Finding 664)", () => {
  const base = {
    reference: "SANRAL/N3/01",
    tenderTitle: "N3 upgrade",
    buyerShortName: "SANRAL",
    companyName: "Acme Civils",
    appUrl: "https://app.example",
    tenderId: "t1",
    deliveryLocation: "123 Main Rd",
    outstandingItems: [],
  };

  it("inside the 24h window: subject says 24h, pill must say 24h too (not 48h)", () => {
    const now = Date.now();
    // closing in 34h, 20h print + 4h transit buffer => deadline in 10h (<=24h, urgent)
    const closingDateTime = new Date(now + 34 * 60 * 60 * 1000).toISOString();
    const email = printSignCutoffEmail({
      ...base,
      closingDateTime,
      dispatch: {
        closingDate: closingDateTime,
        submissionType: "physical_box",
        estimatedPrintHours: 20,
        estimatedTransitHours: 4,
        dispatchStatus: "not_started",
      },
    });
    expect(email.subject).toContain("24h");
    expect(email.subject).not.toContain("48h");
    // The pill badge rendered in the HTML body must not claim "48H" while
    // the subject says this is the 24h-out cutoff email.
    expect(email.html).toContain("24H CUTOFF");
    expect(email.html).not.toContain("48H CUTOFF");
  });

  it("in the 48h window: subject says 48h, pill must say 48h too (not a bare generic label)", () => {
    const now = Date.now();
    // closing in 50h, 4h buffer => deadline in 46h (>24h, not urgent, the 48h reminder)
    const closingDateTime = new Date(now + 50 * 60 * 60 * 1000).toISOString();
    const email = printSignCutoffEmail({
      ...base,
      closingDateTime,
      dispatch: {
        closingDate: closingDateTime,
        submissionType: "physical_box",
        estimatedPrintHours: 2,
        estimatedTransitHours: 2,
        dispatchStatus: "not_started",
      },
    });
    expect(email.subject).toContain("48h");
    expect(email.subject).not.toContain("24h");
    expect(email.html).toContain("48H CUTOFF");
  });
});
