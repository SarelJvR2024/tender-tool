// Regression test for a real bug found 2026-12-13 (standing QA/robustness
// review pass, notify rotation): unlike every OTHER sender script in this
// directory, send-corrigendum-alerts.ts read tender_update_notifications
// with a plain, unranged `.select()` and no `.order()` at all - the exact
// shape lib/supabasePaging.ts's own header comment documents silently
// hitting PostgREST's 1000-row db-max-rows cap (confirmed live project-
// wide). This read runs under the SERVICE ROLE key against a table written
// continuously, system-wide, by watch_tender_updates.py for every company x
// newly-seen document at once - not one company's own slice. Past the cap,
// whichever (company, document) rows sort past row 1000 would silently
// never get this alert at all - the exact "critical, bid-protecting
// information" this script's own header comment says must never be a
// discretionary miss.
import { describe, expect, it, vi } from "vitest";
import { corrigendumCandidateRows } from "./send-corrigendum-alerts.ts";
import { POSTGREST_PAGE_SIZE } from "../lib/supabasePaging.ts";

/** A `.from("tender_update_notifications").select(...).gte(...).order(...).order(...)[.eq(...)].range(from, to)`
 * chain whose terminal `.range()` call resolves with the real page of
 * `allRows` it asks for - so a test using this actually exercises whether
 * the caller ranges through every page, not just the first one. */
function mockNotificationsTable(allRows: Record<string, unknown>[]) {
  const range = vi.fn(async (from: number, to: number) => ({ data: allRows.slice(from, to + 1), error: null }));
  const chain: Record<string, unknown> = { range };
  chain.eq = vi.fn(() => chain);
  chain.order = vi.fn(() => chain);
  chain.gte = vi.fn(() => chain);
  chain.select = vi.fn(() => chain);
  const from = vi.fn(() => chain);
  return { client: { from } as unknown as Parameters<typeof corrigendumCandidateRows>[0], range, eq: chain.eq };
}

describe("corrigendumCandidateRows", () => {
  it("pages through .range() until every row is read, not just the first PostgREST page", async () => {
    const rows = Array.from({ length: POSTGREST_PAGE_SIZE + 5 }, (_, i) => ({
      company_id: `c${i}`,
      watched_document_id: `d${i}`,
      tender_id: `t${i}`,
      pipeline_stage: "found",
      created_at: "2026-12-01T00:00:00Z",
    }));
    const { client, range } = mockNotificationsTable(rows);

    const { rows: result, error } = await corrigendumCandidateRows(client, "2026-11-29T00:00:00Z", undefined);

    expect(error).toBeNull();
    expect(result).toHaveLength(POSTGREST_PAGE_SIZE + 5);
    expect(result[0]).toEqual(rows[0]);
    expect(result[POSTGREST_PAGE_SIZE + 4]).toEqual(rows[POSTGREST_PAGE_SIZE + 4]);
    expect(range).toHaveBeenCalledTimes(2); // one full 1000-row page, then the 5-row remainder
  });

  it("stops after a short page and never claims more rows than actually exist", async () => {
    const rows = [
      { company_id: "c0", watched_document_id: "d0", tender_id: "t0", pipeline_stage: "found", created_at: "2026-12-01T00:00:00Z" },
      { company_id: "c1", watched_document_id: "d1", tender_id: "t1", pipeline_stage: "found", created_at: "2026-12-01T00:00:00Z" },
    ];
    const { client } = mockNotificationsTable(rows);

    const { rows: result, error } = await corrigendumCandidateRows(client, "2026-11-29T00:00:00Z", undefined);

    expect(error).toBeNull();
    expect(result).toEqual(rows);
  });

  it("still scopes to a single company when --company is passed, across every page", async () => {
    const rows = Array.from({ length: POSTGREST_PAGE_SIZE + 5 }, (_, i) => ({
      company_id: "the-scoped-company",
      watched_document_id: `d${i}`,
      tender_id: `t${i}`,
      pipeline_stage: "found",
      created_at: "2026-12-01T00:00:00Z",
    }));
    const { client, eq } = mockNotificationsTable(rows);

    const { rows: result, error } = await corrigendumCandidateRows(client, "2026-11-29T00:00:00Z", "the-scoped-company");

    expect(error).toBeNull();
    expect(result).toHaveLength(POSTGREST_PAGE_SIZE + 5);
    expect(eq).toHaveBeenCalledWith("company_id", "the-scoped-company");
    // Called once per page (2 pages), not just on the first - the scope must
    // survive every .range() call, not only the first one.
    expect((eq as ReturnType<typeof vi.fn>).mock.calls.length).toBe(2);
  });
});
