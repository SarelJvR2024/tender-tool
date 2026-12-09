// Regression test for a real bug found 2026-11-07x (standing solution-
// architect review): all 4 of these count*() functions caught their own
// read error, logged it with console.error, and then returned a plain `0`
// anyway - so a transient Supabase/RPC failure rendered in the founder
// daily digest email as "0 new signups" / "0 active subscriptions" / "0
// tenders closing within 48h" / "0 flagged" - indistinguishable from a
// genuine zero. Fixed to return `null` on a real read failure, distinct
// from a correctly-derived zero; `founderDailyDigestEmail()`
// (lib/emailTemplatesTier3.ts) renders that `null` as its own "Couldn't
// load" value rather than "0".
import { describe, expect, it, vi } from "vitest";
import { countActiveSubscriptions, countClosingWithin48h, countNewSignups24h, countScoutBacklog } from "./send-founder-digest.ts";
import { POSTGREST_PAGE_SIZE } from "../lib/supabasePaging.ts";

/** Thenable, chainable query-builder stub good enough for every .from()
 * shape these 4 functions use (a head-count select, a direct awaited
 * chain, and a .range()-paginated chain). */
function makeBuilder(data: unknown, error: unknown, count: number | null = null) {
  const builder: Record<string, unknown> = {
    select: () => builder,
    eq: () => builder,
    gte: () => builder,
    is: () => builder,
    in: () => builder,
    order: () => builder, // Finding 548: production now calls .order("id") before .range()
    range: () => Promise.resolve({ data, error }),
    then: (resolve: (v: { data: unknown; error: unknown; count: unknown }) => unknown, reject?: (e: unknown) => unknown) =>
      Promise.resolve({ data, error, count }).then(resolve, reject),
  };
  return builder;
}

function mockSupabase(fromResponses: Record<string, { data?: unknown; error?: unknown; count?: number | null }>) {
  const from = vi.fn((table: string) => {
    const r = fromResponses[table] ?? {};
    return makeBuilder(r.data ?? null, r.error ?? null, r.count ?? null);
  });
  return { from } as unknown as Parameters<typeof countNewSignups24h>[0];
}

describe("countNewSignups24h", () => {
  it("returns null, not 0, when the read fails", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const supabase = mockSupabase({ companies: { error: { message: "connection reset" } } });
    const result = await countNewSignups24h(supabase, new Date());
    expect(result).toBeNull();
    expect(spy).toHaveBeenCalled();
    spy.mockRestore();
  });

  it("returns the real count on success, including a genuine zero", async () => {
    const supabase = mockSupabase({ companies: { count: 0 } });
    expect(await countNewSignups24h(supabase, new Date())).toBe(0);
    const supabase2 = mockSupabase({ companies: { count: 4 } });
    expect(await countNewSignups24h(supabase2, new Date())).toBe(4);
  });
});

describe("countActiveSubscriptions", () => {
  it("returns null, not 0, when the read fails", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const supabase = mockSupabase({ company_subscriptions: { error: { message: "timeout" } } });
    expect(await countActiveSubscriptions(supabase)).toBeNull();
    spy.mockRestore();
  });

  it("returns the real count on success, excluding test companies", async () => {
    const supabase = mockSupabase({
      company_subscriptions: {
        data: [
          { company_id: "a", status: "active", companies: { is_test_company: false } },
          { company_id: "b", status: "active", companies: { is_test_company: true } },
        ],
      },
    });
    expect(await countActiveSubscriptions(supabase)).toBe(1);
  });

  it("pages through company_subscriptions beyond PostgREST's 1000-row cap - Finding (standing review, 2026-11-10)", async () => {
    // Real incident this guards against: company_subscriptions has exactly
    // one row per company (migration 0078: `company_id ... unique`), the
    // identical lockstep-with-`companies` shape Finding 255/348 already
    // fixed in scripts/send-onboarding-nudges.ts - but this file's own
    // countActiveSubscriptions() still read company_subscriptions with a
    // plain, unranged `.select()`. Past 1000 real companies, every company
    // whose active-subscription row sorts past row 1000 would silently drop
    // out of this count - a wrong "active paid subscriptions" number in
    // Sarel's own 07:00 SAST founder digest, with no error and no retry.
    //
    // Unlike makeBuilder() above (a single canned response good enough for
    // the error/small-success cases), this mock's own `.range(from, to)`
    // resolves with the REAL slice of a 1005-row dataset it is asked for -
    // genuine multi-page pagination behaviour, not a single response capped
    // the way PostgREST's real server-side db-max-rows cap would silently
    // cap an unranged `.select()` at exactly 1000.
    const allRows = Array.from({ length: POSTGREST_PAGE_SIZE + 5 }, (_, i) => ({
      company_id: `c${i}`,
      status: "active",
      companies: { is_test_company: false },
    }));
    const range = vi.fn(async (from: number, to: number) => ({ data: allRows.slice(from, to + 1), error: null }));
    const order = vi.fn(() => ({ range }));
    const eq = vi.fn(() => ({ order }));
    const select = vi.fn(() => ({ eq }));
    const from = vi.fn((table: string) => {
      if (table !== "company_subscriptions") throw new Error(`unexpected table ${table}`);
      return { select };
    });
    const supabase = { from } as unknown as Parameters<typeof countActiveSubscriptions>[0];

    const result = await countActiveSubscriptions(supabase);

    expect(result).toBe(POSTGREST_PAGE_SIZE + 5);
    expect(range).toHaveBeenCalledTimes(2); // one full 1000-row page, then the 5-row remainder
  });

  it("without a stable order, a real company can be silently dropped from the count across the page boundary - Finding 548", async () => {
    // Real incident this guards against: this query had NO `.order()` at
    // all before fetchAllRows() pages it in two separate HTTP requests.
    // Without an ORDER BY, Postgres/PostgREST make NO promise that two
    // separate statement executions return rows in the same relative
    // order - so a page boundary can land somewhere that makes the two
    // requests' own row sets overlap and leave a gap, exactly like the
    // Python-side "stable pagination tie-breaker" bug class (Findings
    // 511/513/514/515/516/517), just with no ORDER BY at all rather than a
    // merely non-unique one.
    //
    // Modelled here with a server double whose underlying row order
    // alternates between ascending and descending id on each separate call
    // - a deliberately adversarial but entirely legal "no ORDER BY" DB
    // response. 1005 rows: ids 0-4 are test companies (excluded from the
    // count either way), ids 5-999 are the 995 real active companies that
    // land safely inside page one either way, and ids 1000-1004 are 5 MORE
    // real active companies that only exist past the page boundary.
    const TOTAL = POSTGREST_PAGE_SIZE + 5;
    const row = (id: number) => ({ company_id: `c${id}`, status: "active", companies: { is_test_company: id < 5 } });
    const ascending = Array.from({ length: TOTAL }, (_, id) => row(id));
    const descending = [...ascending].reverse();
    let calls = 0;
    let orderRequested = false; // flips true only if the real code sends .order("id")
    const range = vi.fn(async (from: number, to: number) => {
      calls += 1;
      // A real ORDER BY pins every statement execution to the same order;
      // with none, Postgres is free to flip between calls - modelled here
      // as alternating ascending/descending.
      const ordered = orderRequested ? ascending : calls % 2 === 1 ? ascending : descending;
      return { data: ordered.slice(from, to + 1), error: null };
    });
    const order = vi.fn((col: string) => {
      orderRequested = col === "id";
      return { range };
    });
    const eq = vi.fn(() => ({ order, range })); // tolerate a caller that still hasn't added .order() too
    const select = vi.fn(() => ({ eq }));
    const from = vi.fn((table: string) => {
      if (table !== "company_subscriptions") throw new Error(`unexpected table ${table}`);
      return { select };
    });
    const supabase = { from } as unknown as Parameters<typeof countActiveSubscriptions>[0];

    const result = await countActiveSubscriptions(supabase);

    // True answer: 995 (ids 5-999) + 5 (ids 1000-1004) = 1000 real active
    // subscriptions. The real fix (.order("id")) must make BOTH page
    // requests read from the same, single ascending order, so this always
    // comes back 1000 regardless of how many times the fake server's own
    // "calls" counter has incremented - the production code must not be
    // able to get this right only on an odd/even number of calls.
    expect(result).toBe(1000);
    expect(order).toHaveBeenCalledWith("id");
  });
});

describe("countClosingWithin48h", () => {
  it("returns null, not 0, when the paginated read fails", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const supabase = mockSupabase({ tender_packs: { error: { message: "502" } } });
    expect(await countClosingWithin48h(supabase, new Date())).toBeNull();
    spy.mockRestore();
  });

  it("returns a genuine zero when nothing is closing soon", async () => {
    const supabase = mockSupabase({ tender_packs: { data: [] } });
    expect(await countClosingWithin48h(supabase, new Date())).toBe(0);
  });
});

describe("countScoutBacklog", () => {
  it("returns null, not 0, when the read fails", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const supabase = mockSupabase({ system_alerts: { error: { message: "RLS denied" } } });
    expect(await countScoutBacklog(supabase)).toBeNull();
    spy.mockRestore();
  });

  it("returns the real count on success, including a genuine zero", async () => {
    const supabase = mockSupabase({ system_alerts: { count: 0 } });
    expect(await countScoutBacklog(supabase)).toBe(0);
  });
});
