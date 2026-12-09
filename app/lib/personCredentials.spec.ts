import { describe, expect, it } from "vitest";
import { registrationsAskedFor } from "./personCredentials.ts";

// registrationsAskedFor() had zero test coverage before this pass (confirmed
// by grep). Finding 300 (2026-11-09, standing review): this function used to
// filter both its reads on `tenders.status = 'open'` - a column that is set
// ONCE, at insert time, and never revisited (see personCredentials.ts's own
// header comment on the function, and docs/specs/QA-Edge-Case-Findings.md
// for the live scratch-database repro). Fixed to filter on `closing_date`
// (the live signal) instead, the same convention `.or("closing_date.is.null,
// closing_date.gte.now")` uses Postgres's own special 'now' timestamptz
// literal so no client-side Date.now() is needed before this file's own
// request-time reads (its "'now' only after..." Cache Components rule).
//
// Follows lib/marketPricing.spec.ts's own makeSelectChain/makeOutcomesSupabase
// convention for a minimal chainable Supabase mock, extended to also record
// every .or()/.eq() call so a regression (reintroducing the stale
// tenders.status filter) fails loudly, not just silently under-fetches.

type Resp = { data: unknown; error: null };

function makeChain(resp: Resp, calls: { method: string; args: unknown[] }[]) {
  const chain: Record<string, unknown> = {};
  for (const m of ["select", "eq", "or", "not", "order"]) {
    chain[m] = (...args: unknown[]) => {
      calls.push({ method: m, args });
      return chain;
    };
  }
  // .range() is fetchAllRows()'s own terminal call - resolve here, same
  // shape as marketPricing.spec.ts's makeSelectChain (a thenable, not a
  // real Promise, matching how supabase-js's own query builder works).
  chain.range = (...args: unknown[]) => {
    calls.push({ method: "range", args });
    return { then: (resolve: (r: Resp) => void) => resolve(resp) };
  };
  return chain;
}

function makeSupabase(reqRowsResp: Resp, tendersResp: Resp) {
  const reqCalls: { method: string; args: unknown[] }[] = [];
  const tendersCalls: { method: string; args: unknown[] }[] = [];
  const supabase = {
    from: (table: string) => {
      if (table === "tender_requirements") return makeChain(reqRowsResp, reqCalls);
      if (table === "tenders") return makeChain(tendersResp, tendersCalls);
      throw new Error(`unexpected table in test: ${table}`);
    },
  } as unknown as Parameters<typeof registrationsAskedFor>[0];
  return { supabase, reqCalls, tendersCalls };
}

describe("registrationsAskedFor", () => {
  it("filters both reads on closing_date, never on the write-once tenders.status column (Finding 300 regression guard)", async () => {
    const { supabase, reqCalls, tendersCalls } = makeSupabase({ data: [], error: null }, { data: [], error: null });
    await registrationsAskedFor(supabase);

    const reqOr = reqCalls.find((c) => c.method === "or");
    expect(reqOr?.args).toEqual(["closing_date.is.null,closing_date.gte.now", { referencedTable: "tenders" }]);
    expect(reqCalls.some((c) => c.method === "eq")).toBe(false);

    const tendersOr = tendersCalls.find((c) => c.method === "or");
    expect(tendersOr?.args).toEqual(["closing_date.is.null,closing_date.gte.now"]);
    expect(tendersCalls.some((c) => c.method === "eq")).toBe(false);
  });

  it("includes a general-family tender whose closing_date is in the future and excludes one in the past - the exact two cases the old status='open' filter got backwards (a status='closed' row that was later reopened by an accepted corrigendum, and a status='open' row that has since quietly closed)", async () => {
    const future = new Date(Date.now() + 10 * 86_400_000).toISOString();
    const past = new Date(Date.now() - 10 * 86_400_000).toISOString();
    const { supabase } = makeSupabase(
      { data: [], error: null },
      {
        data: [
          { id: "t-open", contract_no: "OPEN-1", title: "Still open", closing_date: future, document_requirements: { person_registrations: [{ body: "SACAP" }] } },
          { id: "t-closed", contract_no: "CLOSED-1", title: "Already closed", closing_date: past, document_requirements: { person_registrations: [{ body: "SACAP" }] } },
        ],
        error: null,
      },
    );
    const askedFor = await registrationsAskedFor(supabase);
    expect(askedFor.SACAP).toEqual(["OPEN-1"]);
  });

  it("includes a SANRAL tender (via tender_requirements.position_description) only while its own closing_date hasn't passed", async () => {
    const future = new Date(Date.now() + 10 * 86_400_000).toISOString();
    const { supabase } = makeSupabase(
      {
        data: [
          {
            position_code: "GEO01",
            position_description: "Senior Engineering Geologist",
            tenders: { id: "t-sanral", contract_no: "SANRAL-1", title: null, status: "open", closing_date: future },
          },
        ],
        error: null,
      },
      { data: [], error: null },
    );
    const askedFor = await registrationsAskedFor(supabase);
    expect(askedFor.SACNASP).toEqual(["SANRAL-1 (GEO01)"]);
  });

  it("a tender with no closing_date on file still counts as open (null, not excluded)", async () => {
    const { supabase } = makeSupabase(
      { data: [], error: null },
      {
        data: [{ id: "t-no-date", contract_no: "NODATE-1", title: null, closing_date: null, document_requirements: { person_registrations: [{ body: "PSIRA" }] } }],
        error: null,
      },
    );
    const askedFor = await registrationsAskedFor(supabase);
    expect(askedFor.PSIRA).toEqual(["NODATE-1"]);
  });

  it("without a stable order, a real tender's registration demand can be silently dropped across the page boundary - Finding 550", async () => {
    // Real incident this guards against: both reads in registrationsAskedFor()
    // paginate via fetchAllRows() but sent no `.order()` at all before
    // `.range()` - the same gap Finding 548 found and fixed for
    // send-founder-digest.ts's own fetchAllRows() calls. Without an ORDER
    // BY, Postgres/PostgREST make no promise that two separate paginated
    // requests return rows in the same relative order.
    //
    // Modelled here with a 1005-row `tenders` table (ids 0-1004) that
    // returns the SAME rows in ascending id order on odd calls and
    // descending order on even calls - UNLESS the query actually sends
    // `.order("id")`, in which case it (correctly) pins to one
    // deterministic order. Ids 0-4 each name "SACAP" (so a duplicate of
    // them changes nothing - add() already de-dupes by label); id 1000
    // alone names "PSIRA", a registration demand that exists ONLY past the
    // real page boundary and would be silently missed if that tail is
    // never actually fetched.
    const TOTAL = 1005;
    const row = (id: number) => ({
      id: `t${id}`,
      contract_no: `REF-${id}`,
      title: null,
      closing_date: null,
      document_requirements: { person_registrations: [{ body: id === 1000 ? "PSIRA" : "SACAP" }] },
    });
    const ascending = Array.from({ length: TOTAL }, (_, id) => row(id));
    const descending = [...ascending].reverse();
    let calls = 0;
    let orderRequested = false;
    const tendersChain: Record<string, unknown> = {};
    for (const m of ["select", "or", "not"]) {
      tendersChain[m] = () => tendersChain;
    }
    tendersChain.order = (col: string) => {
      orderRequested = col === "id";
      return tendersChain;
    };
    tendersChain.range = (from: number, to: number) => {
      calls += 1;
      const ordered = orderRequested ? ascending : calls % 2 === 1 ? ascending : descending;
      return { then: (resolve: (r: Resp) => void) => resolve({ data: ordered.slice(from, to + 1), error: null }) };
    };
    const supabase = {
      from: (table: string) => {
        if (table === "tender_requirements") return makeChain({ data: [], error: null }, []);
        if (table === "tenders") return tendersChain;
        throw new Error(`unexpected table in test: ${table}`);
      },
    } as unknown as Parameters<typeof registrationsAskedFor>[0];

    const askedFor = await registrationsAskedFor(supabase);

    // The real fix (.order("id")) must make BOTH page requests read from
    // the same, single ascending order, so tender id 1000's own PSIRA
    // demand is always recovered regardless of how many times the fake
    // server's own "calls" counter has incremented.
    expect(askedFor.PSIRA).toEqual(["REF-1000"]);
  });
});
