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
import { lifecycleRecipients, unsubscribeUrlFor, allCompanies, allTenderPackCompanyIds, companySubscriptions } from "./send-onboarding-nudges.ts";
import { POSTGREST_PAGE_SIZE } from "../lib/supabasePaging.ts";

function mockSupabase(rpcResponses: Record<string, { data: unknown; error: unknown }>) {
  const rpc = vi.fn(async (name: string) => rpcResponses[name] ?? { data: null, error: null });
  return { rpc } as unknown as Parameters<typeof lifecycleRecipients>[0];
}

/** A `.from("companies").select(...).eq(...).order(...).range(from, to)` chain
 * whose terminal `.range()` call resolves with the page of `allRows` it asks
 * for - real pagination behaviour, not a single canned response, so a test
 * using this actually exercises whether a caller ranges through every page or
 * silently stops at the first one. */
function mockCompaniesTable(allRows: Record<string, unknown>[]) {
  const range = vi.fn(async (from: number, to: number) => ({ data: allRows.slice(from, to + 1), error: null }));
  const order = vi.fn(() => ({ range }));
  const eq = vi.fn(() => ({ order }));
  const select = vi.fn(() => ({ eq }));
  const from = vi.fn(() => ({ select }));
  return { client: { from } as unknown as Parameters<typeof allCompanies>[0], range };
}

/** Thenable-free `.from(...).select(...)[.eq(...)].order(...).range(from, to)`
 * chain modelling a legal "no stable ORDER BY" PostgREST response - returns
 * the SAME rows in ascending order on odd `.range()` calls and descending on
 * even calls, UNLESS the query actually sends `.order()` with the given
 * column name, same technique scripts/send-returnables-digest.spec.ts's own
 * makeTiedBuilder() uses for Finding 564. */
function makeTiedBuilder(ascending: unknown[], tieBreakerColumn: string) {
  const descending = [...ascending].reverse();
  let calls = 0;
  let orderRequested = false;
  const builder: Record<string, unknown> = {
    select: () => builder,
    eq: () => builder,
  };
  builder.order = (col: string) => {
    orderRequested = col === tieBreakerColumn;
    return builder;
  };
  builder.range = (from: number, to: number) => {
    calls += 1;
    const ordered = orderRequested ? ascending : calls % 2 === 1 ? ascending : descending;
    return Promise.resolve({ data: ordered.slice(from, to + 1), error: null });
  };
  return builder;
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

  it("without a stable order, a real company at the page boundary can be silently dropped - Finding 568", async () => {
    // Real incident this guards against: this read had no .order() at all
    // before .range() - the same "stable pagination tie-breaker" gap
    // Findings 554/556/558/560/561/564 already fixed for this script's own
    // siblings, one step worse here since there wasn't even a non-unique
    // order to start from. Modelled with a 1005-row companies table
    // (ids 0-1004) that returns the SAME rows in ascending id order on odd
    // calls and descending order on even calls - UNLESS the query actually
    // sends .order("id").
    const TOTAL = POSTGREST_PAGE_SIZE + 5;
    const rows = Array.from({ length: TOTAL }, (_, i) => ({ id: `c${i}` }));
    const builder = makeTiedBuilder(rows, "id");
    const client = { from: () => builder } as unknown as Parameters<typeof allCompanies>[0];

    const { rows: result, error } = await allCompanies(client, "id");

    expect(error).toBeNull();
    // The real fix (.order("id")) must make BOTH page requests read from the
    // same, single ascending order, so a company right at the boundary
    // (c1000) survives regardless of the fake server's alternating calls.
    expect(result.some((r) => r.id === "c1000")).toBe(true);
    expect(result).toHaveLength(TOTAL);
  });
});

describe("allTenderPackCompanyIds", () => {
  it("without a stable order, a real company's tender_packs row can be silently dropped - Finding 568", async () => {
    // Same gap as allCompanies() above - this read also had no .order() at
    // all before .range().
    const TOTAL = POSTGREST_PAGE_SIZE + 5;
    const rows = Array.from({ length: TOTAL }, (_, i) => ({ id: `tp${i}`, company_id: `c${i}` }));
    const builder = makeTiedBuilder(rows, "id");
    const supabase = { from: () => builder } as unknown as Parameters<typeof allTenderPackCompanyIds>[0];

    const { companyIds, error } = await allTenderPackCompanyIds(supabase);

    expect(error).toBeNull();
    expect(companyIds).toContain(`c${POSTGREST_PAGE_SIZE}`);
    expect(companyIds).toHaveLength(TOTAL);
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
    const subsOrder = vi.fn(() => ({ range: subsRange }));
    const subsSelect = vi.fn(() => ({ order: subsOrder }));
    const packsRange = vi.fn(async () => ({ data: [], error: null }));
    const packsOrder = vi.fn(() => ({ range: packsRange }));
    const packsSelect = vi.fn(() => ({ order: packsOrder }));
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

  it("without a stable order, a real company's subscription row can be silently dropped - Finding 568", async () => {
    // Same gap as allCompanies()/allTenderPackCompanyIds() - this read also
    // had no .order() at all before .range().
    const TOTAL = POSTGREST_PAGE_SIZE + 5;
    const subRows = Array.from({ length: TOTAL }, (_, i) => ({
      company_id: `c${i}`,
      status: "trialing",
      trial_ends_at: "2026-11-20T00:00:00Z",
      companies: { legal_name: `Company ${i}` },
    }));
    const subsBuilder = makeTiedBuilder(subRows, "company_id");
    const packsBuilder = makeTiedBuilder([], "id");
    const from = vi.fn((table: string) => {
      if (table === "company_subscriptions") return subsBuilder;
      if (table === "tender_packs") return packsBuilder;
      throw new Error(`unexpected table ${table}`);
    });
    const supabase = { from } as unknown as Parameters<typeof companySubscriptions>[0];

    const { rows } = await companySubscriptions(supabase);

    expect(rows).toHaveLength(TOTAL);
    expect(rows.some((r) => r.company_id === `c${POSTGREST_PAGE_SIZE}`)).toBe(true);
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
