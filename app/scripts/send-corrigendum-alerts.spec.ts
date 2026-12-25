// Finding 644 (standing solution-architect review, notify rotation):
// regression test for send-corrigendum-alerts.ts's own per-recipient
// isolation gap - the forward note left by Finding 637's own writeup,
// confirmed real against PR #557's (Finding 609) actual diff: that PR's
// row/candidate-level try/catch wraps the WHOLE candidate body, including
// the inner per-recipient `for (const email of sendTo)` loop, but never
// gives that inner loop any isolation of its own. criticalBidRecipients()
// returns every registered company_members email for a company,
// unconditionally (see lib/notificationRecipients.ts), so a company with
// more than one member hits this loop on every real run.
//
// sendCorrigendumAlertToRecipients() is the extracted, exported unit this
// test exercises directly - same shape as every other sibling fix's own
// spec file, which tests the function the bug actually lives in rather
// than main() (untestable: reads env vars, calls process.exit).
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sendCorrigendumAlertToRecipients, type CorrigendumSendContext } from "./send-corrigendum-alerts.ts";

// Forces sendTransactionalEmail() into its deterministic, no-network
// "skipped_no_api_key" branch (see lib/resendEmail.ts) so these tests never
// depend on a real (or sandbox-proxied) call to Resend's API - what's under
// test here is purely whether the per-recipient LOOP keeps going, not the
// email provider's own response.
beforeEach(() => {
  vi.stubEnv("RESEND_API_KEY", "");
});
afterEach(() => {
  vi.unstubAllEnvs();
});

function ctx(overrides: Partial<CorrigendumSendContext> = {}): CorrigendumSendContext {
  return {
    watchedDocumentId: "doc-1",
    companyId: "company-1",
    tenderId: "tender-1",
    contractNo: "N.007-030-2026/1F",
    subject: "Addendum issued",
    html: "<p>Addendum issued</p>",
    text: "Addendum issued",
    ...overrides,
  };
}

describe("sendCorrigendumAlertToRecipients", () => {
  it("still sends to a later recipient when an earlier recipient's claim_notification call throws (real network failure, not a resolved {error})", async () => {
    const rpc = vi.fn((name: string, args: Record<string, unknown>) => {
      if (name === "claim_notification") {
        if (args.p_idempotency_key === "corrigendum-doc-1-company-1-broken@example.com") {
          return Promise.reject(new Error("fetch failed - connection reset"));
        }
        return Promise.resolve({ data: true, error: null });
      }
      if (name === "record_notification_sent") return Promise.resolve({ data: null, error: null });
      throw new Error(`unexpected rpc ${name}`);
    });
    const supabase = { rpc } as unknown as Parameters<typeof sendCorrigendumAlertToRecipients>[0];

    const result = await sendCorrigendumAlertToRecipients(
      supabase,
      ["broken@example.com", "ok@example.com"],
      ctx(),
      null,
    );

    // The real bug: before isolating the per-recipient loop, the first
    // recipient's rejected rpc() call propagated out of the whole loop and
    // "ok@example.com" was never even attempted - claim_notification would
    // only ever have been called once, for "broken@example.com".
    expect(result.skippedAlreadySent).toBe(0);
    const claimCalls = rpc.mock.calls.filter(([name]) => name === "claim_notification");
    expect(claimCalls.map(([, args]) => (args as Record<string, unknown>).p_idempotency_key)).toEqual([
      "corrigendum-doc-1-company-1-broken@example.com",
      "corrigendum-doc-1-company-1-ok@example.com",
    ]);
  });

  it("still attempts a later recipient's own claim/send when an earlier recipient's record_notification_sent call throws AFTER its send already succeeded", async () => {
    const rpc = vi.fn((name: string, args: Record<string, unknown>) => {
      if (name === "claim_notification") return Promise.resolve({ data: true, error: null });
      if (name === "record_notification_sent") {
        if (args.p_recipient_email === "broken@example.com") return Promise.reject(new Error("fetch failed - connection reset"));
        return Promise.resolve({ data: null, error: null });
      }
      throw new Error(`unexpected rpc ${name}`);
    });
    const supabase = { rpc } as unknown as Parameters<typeof sendCorrigendumAlertToRecipients>[0];

    await sendCorrigendumAlertToRecipients(
      supabase,
      ["broken@example.com", "ok@example.com"],
      ctx(),
      null,
    );

    // Both recipients' sends actually go out regardless (sendTransactionalEmail
    // with no RESEND_API_KEY set in this test env short-circuits to a non-"sent"
    // status without throwing) - what this proves is that the SECOND recipient's
    // own claim_notification call still happens at all: before isolating this
    // loop, the first recipient's rejected record_notification_sent() call
    // propagated out and the second recipient was never even claimed.
    const claimCalls = rpc.mock.calls.filter(([name]) => name === "claim_notification");
    expect(claimCalls.map(([, args]) => (args as Record<string, unknown>).p_idempotency_key)).toEqual([
      "corrigendum-doc-1-company-1-broken@example.com",
      "corrigendum-doc-1-company-1-ok@example.com",
    ]);
  });

  it("keeps recipients fully independent: one already-claimed recipient doesn't block a genuinely new one", async () => {
    const rpc = vi.fn((name: string, args: Record<string, unknown>) => {
      if (name === "claim_notification") {
        const already = args.p_idempotency_key === "corrigendum-doc-1-company-1-already@example.com";
        return Promise.resolve({ data: !already, error: null });
      }
      if (name === "record_notification_sent") return Promise.resolve({ data: null, error: null });
      throw new Error(`unexpected rpc ${name}`);
    });
    const supabase = { rpc } as unknown as Parameters<typeof sendCorrigendumAlertToRecipients>[0];

    const result = await sendCorrigendumAlertToRecipients(
      supabase,
      ["already@example.com", "new@example.com"],
      ctx(),
      null,
    );

    expect(result.skippedAlreadySent).toBe(1);
    const claimCalls = rpc.mock.calls.filter(([name]) => name === "claim_notification");
    expect(claimCalls.map(([, args]) => (args as Record<string, unknown>).p_idempotency_key)).toEqual([
      "corrigendum-doc-1-company-1-already@example.com",
      "corrigendum-doc-1-company-1-new@example.com",
    ]);
  });
});
