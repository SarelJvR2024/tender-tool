// Regression test for a real bug found 2026-11-07 (standing solution-
// architect review): lifecycleRecipients() and unsubscribeUrlFor() both
// discarded a real company_notification_recipients()/
// lifecycle_unsubscribe_token_for() RPC error with no console.error at all -
// unlike every sibling recipient resolver (operationalRecipients()/
// criticalBidRecipients(), lib/notificationRecipients.ts), which both log
// this exact RPC's own error. A transient read failure for one company was
// silently indistinguishable from "every member genuinely opted out" (or
// "this user genuinely has no unsubscribe token"), with nothing in the logs
// to tell the two apart. Worst case: trialDay7Candidates() (lib/
// trialLifecycle.ts) is an exact-day match (daysUntil(trial_ends_at) === 7),
// not a retried window - a company that hits this failure on its one
// qualifying day never gets the trial_day_7_milestone nudge at all, since
// the very next day's run no longer matches, and nothing in the logs would
// ever show why.
import { describe, expect, it, vi } from "vitest";
import { lifecycleRecipients, unsubscribeUrlFor, allCompanies, companySubscriptions, sendToRecipients } from "./send-onboarding-nudges.ts";
import { POSTGREST_PAGE_SIZE } from "../lib/supabasePaging.ts";

function mockSupabase(rpcResponses: Record<string, { data: unknown; error: unknown }>) {
  const rpc = vi.fn(async (name: string) => rpcResponses[name] ?? { data: null, error: null });
  return { rpc } as unknown as Parameters<typeof lifecycleRecipients>[0];
}

/** A `.from("companies").select(...).eq(...).range(from, to)` chain whose
 * terminal `.range()` call resolves with the page of `allRows` it asks for -
 * real pagination behaviour, not a single canned response, so a test using
 * this actually exercises whether a caller ranges through every page or
 * silently stops at the first one. */
function mockCompaniesTable(allRows: Record<string, unknown>[]) {
  const range = vi.fn(async (from: number, to: number) => ({ data: allRows.slice(from, to + 1), error: null }));
  const eq = vi.fn(() => ({ range }));
  const select = vi.fn(() => ({ eq }));
  const from = vi.fn(() => ({ select }));
  return { client: { from } as unknown as Parameters<typeof allCompanies>[0], range };
}

describe("allCompanies", () => {
  it("pages through .range() until every row is read, not just the first PostgREST page", async () => {
    // Real incident this guards against (Finding, intake rotation 2026-11-09):
    // runVaultKickstart()/runFirstTender() both used to read `companies` with
    // a plain, unranged `.select()` - past PostgREST's 1000-row cap
    // (lib/supabasePaging.ts), every company created after the 1000th
    // silently never appeared in either candidate list again, with no error
    // and no retry.
    const rows = Array.from({ length: POSTGREST_PAGE_SIZE + 5 }, (_, i) => ({ id: `c${i}` }));
    const { client, range } = mockCompaniesTable(rows);
    const { rows: result, error } = await allCompanies(client, "id");
    expect(error).toBeNull();
    expect(result).toHaveLength(POSTGREST_PAGE_SIZE + 5);
    expect(result[0]).toEqual({ id: "c0" });
    expect(result[POSTGREST_PAGE_SIZE + 4]).toEqual({ id: `c${POSTGREST_PAGE_SIZE + 4}` });
    expect(range).toHaveBeenCalledTimes(2); // one full 1000-row page, then the 5-row remainder
  });

  it("stops after a short page and never claims more rows than actually exist", async () => {
    const rows = [{ id: "c0" }, { id: "c1" }];
    const { client } = mockCompaniesTable(rows);
    const { rows: result, error } = await allCompanies(client, "id");
    expect(error).toBeNull();
    expect(result).toEqual(rows);
  });
});

describe("companySubscriptions", () => {
  it("pages through company_subscriptions beyond PostgREST's 1000-row cap - Finding (standing review, 2026-11-10)", async () => {
    // Real incident this guards against: company_subscriptions has exactly
    // one row per company (migration 0078: `company_id ... unique`), the
    // identical shape allCompanies()/allTenderPackCompanyIds() were already
    // fixed for in this same file (Finding 255) - but companySubscriptions()
    // itself still read company_subscriptions with a plain, unranged
    // `.select()`. Past 1000 companies, every company whose subscription row
    // sorts past row 1000 would silently drop out of ALL THREE trial-
    // lifecycle nudges (trial_day_7_milestone, trial_expiring_48h,
    // trial_expired) with no error and no retry.
    const subRows = Array.from({ length: POSTGREST_PAGE_SIZE + 5 }, (_, i) => ({
      company_id: `c${i}`,
      status: "trialing",
      trial_ends_at: "2026-11-20T00:00:00Z",
      companies: { legal_name: `Company ${i}` },
    }));
    const subsRange = vi.fn(async (from: number, to: number) => ({ data: subRows.slice(from, to + 1), error: null }));
    const subsSelect = vi.fn(() => ({ range: subsRange }));
    const packsRange = vi.fn(async () => ({ data: [], error: null }));
    const packsSelect = vi.fn(() => ({ range: packsRange }));
    const from = vi.fn((table: string) => {
      if (table === "company_subscriptions") return { select: subsSelect };
      if (table === "tender_packs") return { select: packsSelect };
      throw new Error(`unexpected table ${table}`);
    });
    const supabase = { from } as unknown as Parameters<typeof companySubscriptions>[0];

    const { rows } = await companySubscriptions(supabase);

    expect(rows).toHaveLength(POSTGREST_PAGE_SIZE + 5);
    expect(rows[POSTGREST_PAGE_SIZE + 4]).toEqual({
      company_id: `c${POSTGREST_PAGE_SIZE + 4}`,
      status: "trialing",
      trial_ends_at: "2026-11-20T00:00:00Z",
      legal_name: `Company ${POSTGREST_PAGE_SIZE + 4}`,
    });
  });
});

describe("lifecycleRecipients", () => {
  it("logs the real RPC error instead of discarding it silently", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const supabase = mockSupabase({
      company_notification_recipients: { data: null, error: { message: "connection reset" } },
    });
    const result = await lifecycleRecipients(supabase, "company-1");
    expect(result).toEqual([]);
    expect(spy).toHaveBeenCalledWith(expect.stringContaining("company-1"), { message: "connection reset" });
    spy.mockRestore();
  });

  it("does not log anything when the RPC genuinely returns zero/opted-out rows", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const supabase = mockSupabase({
      company_notification_recipients: { data: [{ user_id: "u1", email: "a@x.com", lifecycle_email_opt_out: true }], error: null },
    });
    const result = await lifecycleRecipients(supabase, "company-1");
    expect(result).toEqual([]);
    expect(spy).not.toHaveBeenCalled();
    spy.mockRestore();
  });

  it("returns every non-opted-out member with a real email on success", async () => {
    const supabase = mockSupabase({
      company_notification_recipients: {
        data: [
          { user_id: "u1", email: "a@x.com", lifecycle_email_opt_out: false },
          { user_id: "u2", email: "b@x.com", lifecycle_email_opt_out: true },
          { user_id: "u3", email: null, lifecycle_email_opt_out: false },
        ],
        error: null,
      },
    });
    const result = await lifecycleRecipients(supabase, "company-1");
    expect(result).toEqual([{ userId: "u1", email: "a@x.com" }]);
  });
});

describe("unsubscribeUrlFor", () => {
  it("logs the real RPC error instead of discarding it silently", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const supabase = mockSupabase({
      lifecycle_unsubscribe_token_for: { data: null, error: { message: "timeout" } },
    });
    const result = await unsubscribeUrlFor(supabase, "user-1", "https://tender-ready.vercel.app");
    expect(result).toBeUndefined();
    expect(spy).toHaveBeenCalledWith(expect.stringContaining("user-1"), { message: "timeout" });
    spy.mockRestore();
  });

  it("returns the real unsubscribe URL on success, with no log noise", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const supabase = mockSupabase({
      lifecycle_unsubscribe_token_for: { data: "tok-123", error: null },
    });
    const result = await unsubscribeUrlFor(supabase, "user-1", "https://tender-ready.vercel.app");
    expect(result).toBe("https://tender-ready.vercel.app/api/unsubscribe?token=tok-123");
    expect(spy).not.toHaveBeenCalled();
    spy.mockRestore();
  });
});

// Finding 633 (standing solution-architect review, notify rotation, 35th
// lap): sendToRecipients() - shared by all 5 of this file's own onboarding/
// trial-lifecycle stages (runVaultKickstart/runFirstTender/runTrialDay7/
// runTrialExpiring48h/runTrialExpired) - had no per-recipient isolation at
// all, the same "batch non-isolation" bug class already closed for the
// PER-COMPANY loop around this exact function (Finding 616, which wraps
// each call site in its own try/catch) but never for the per-recipient loop
// INSIDE it. idempotencyKeyFor() gives every recipient their own claim key
// (not shared, unlike the Finding 623/630 shape), so this was never flagged
// by that bug class's own grep - but the underlying claim_notification()/
// record_notification_sent() rpc() call can still genuinely reject rather
// than resolve to a wrapped `{data, error}` response on a real network
// failure (the same established fact every sibling isolation fix in this
// window relies on). Before this fix, one recipient's own sendNotification()
// call throwing aborted this whole loop - every OTHER recipient of the SAME
// company, still left to iterate, never even got their own
// unsubscribeUrlFor()/sendNotification() called that run. Worst case:
// trialDay7Candidates() (lib/trialLifecycle.ts) is an exact-day match
// (daysUntil(trial_ends_at) === 7), not a retried window (this file's own
// lifecycleRecipients() header comment already states this) - a second
// (or third...) recipient at the same company who never even got attempted
// this way would never receive the trial_day_7_milestone nudge at all, with
// no tomorrow to retry it.
describe("sendToRecipients (Finding 633 - per-recipient isolation)", () => {
  it("still sends to a later recipient when an earlier recipient's own claim RPC throws", async () => {
    const recipients = [
      { userId: "user-1-broken", email: "broken@example.co.za" },
      { userId: "user-2-fine", email: "fine@example.co.za" },
    ];
    const calls: string[] = [];
    const rpc = vi.fn(async (name: string, params: Record<string, unknown>) => {
      if (name === "lifecycle_unsubscribe_token_for") return { data: "tok-123", error: null };
      if (name === "claim_notification") {
        const key = (params as { p_idempotency_key?: string }).p_idempotency_key ?? "";
        calls.push(key);
        if (key.includes("user-1-broken")) {
          throw new Error("simulated network-level exception, not a {error} response");
        }
        return { data: true, error: null };
      }
      if (name === "record_notification_sent") return { data: null, error: null };
      return { data: null, error: null };
    });
    const supabase = { rpc } as unknown as Parameters<typeof sendToRecipients>[0];

    const sent = await sendToRecipients(
      supabase,
      recipients,
      "company-1",
      "nudge_vault_kickstart",
      (userId) => `nudge-vault-kickstart-company-1-${userId}`,
      "https://tender-ready.vercel.app",
      () => ({ subject: "s", html: "<p>h</p>", text: "t" }),
    );

    // The real regression: user-2-fine (iterated second, same array order
    // every caller of sendToRecipients() uses) must still be attempted -
    // their own claim_notification() call must have actually happened -
    // despite user-1-broken (iterated first) throwing instead of returning
    // a Supabase {error}.
    expect(calls.some((k) => k.includes("user-2-fine"))).toBe(true);
    expect(sent).toBeGreaterThanOrEqual(0);
  });
});
