// Finding 609 (standing solution-architect review, notify rotation): before
// this fix, main()'s own per-candidate loop body had no try/catch at all -
// the identical "batch non-isolation" bug class already closed elsewhere
// this window (Findings 521, 577, 581-586, 588, 590, 592, 597, 598, 599,
// 603), left unclaimed on this sibling (flagged by Finding 590's own
// original sweep, and again by Finding 603's own forward note). One row's
// own criticalBidRecipients() call rejecting (a real supabase-js rpc()
// network failure) crashed straight out of the loop, silently discarding
// every other corrigendum/addendum alert that run.
import { describe, expect, it, vi } from "vitest";
import { processCorrigendumCandidates, type CorrigendumCandidateRow } from "./send-corrigendum-alerts.ts";

function row(overrides: Partial<CorrigendumCandidateRow> = {}): CorrigendumCandidateRow {
  return {
    company_id: "company-a",
    watched_document_id: "doc-a",
    tender_id: "tender-a",
    pipeline_stage: "building",
    created_at: "2026-12-01T00:00:00Z",
    ...overrides,
  };
}

const watchedDoc = { id: "doc-a", kind: "addendum", title: "Addendum 1", summary: "Scope amended", changes: null };
const tender = { id: "tender-a", contract_no: "N.007-030-2026/1F", description: "Upgrade of road", buyer: "SANRAL" };

/** Thenable, chainable .from() builder - same technique this file's own sibling specs use, returning a different maybeSingle() row per table. */
function makeFromBuilder(data: unknown) {
  const builder: Record<string, unknown> = {
    select: () => builder,
    eq: () => builder,
    maybeSingle: () => Promise.resolve({ data, error: null }),
  };
  return builder;
}

describe("processCorrigendumCandidates (Finding 609)", () => {
  it("one candidate's own recipients lookup throwing does not stop the next candidate's corrigendum alert", async () => {
    const claimedFor: string[] = [];
    const rpc = vi.fn(async (name: string, params?: Record<string, unknown>) => {
      if (name === "company_notification_recipients") {
        if (params?.p_company_id === "company-a") throw new Error("simulated network failure for company-a");
        return { data: [{ email: "bids@reviewer-civils.co.za" }], error: null };
      }
      if (name === "claim_notification") {
        claimedFor.push(params?.p_idempotency_key as string);
        return { data: true, error: null };
      }
      if (name === "record_notification_sent") return { data: null, error: null };
      return { data: null, error: null };
    });
    const from = vi.fn((table: string) => {
      if (table === "tender_watched_documents") return makeFromBuilder({ ...watchedDoc, id: "doc-a" });
      if (table === "tenders") return makeFromBuilder(tender);
      if (table === "companies") return makeFromBuilder({ legal_name: "Reviewer Civils (Pty) Ltd" });
      return makeFromBuilder(null);
    });
    const supabase = { rpc, from } as never;

    const rowA = row();
    const rowB = row({ company_id: "company-b", watched_document_id: "doc-b", tender_id: "tender-b" });

    const result = await processCorrigendumCandidates(supabase, [rowA, rowB], "https://app.example", {
      dryRun: false,
      testRecipient: null,
    });

    expect(result.sent).toBe(1);
    expect(claimedFor).toEqual(["corrigendum-doc-b-company-b-bids@reviewer-civils.co.za"]);
  });

  it("one candidate's own tenders read throwing does not stop the next candidate's corrigendum alert", async () => {
    const claimedFor: string[] = [];
    const rpc = vi.fn(async (name: string, params?: Record<string, unknown>) => {
      if (name === "company_notification_recipients") return { data: [{ email: "bids@reviewer-civils.co.za" }], error: null };
      if (name === "claim_notification") {
        claimedFor.push(params?.p_idempotency_key as string);
        return { data: true, error: null };
      }
      if (name === "record_notification_sent") return { data: null, error: null };
      return { data: null, error: null };
    });
    const from = vi.fn((table: string) => {
      if (table === "tender_watched_documents") return makeFromBuilder({ ...watchedDoc, id: "doc-a" });
      if (table === "tenders") {
        const builder: Record<string, unknown> = {
          select: () => builder,
          eq: (_col: string, val: string) => {
            if (val === "tender-a") {
              return {
                maybeSingle: () => Promise.reject(new Error("simulated network failure reading tender-a")),
              };
            }
            return builder;
          },
          maybeSingle: () => Promise.resolve({ data: tender, error: null }),
        };
        return builder;
      }
      if (table === "companies") return makeFromBuilder({ legal_name: "Reviewer Civils (Pty) Ltd" });
      return makeFromBuilder(null);
    });
    const supabase = { rpc, from } as never;

    const rowA = row();
    const rowB = row({ company_id: "company-b", watched_document_id: "doc-b", tender_id: "tender-b" });

    const result = await processCorrigendumCandidates(supabase, [rowA, rowB], "https://app.example", {
      dryRun: false,
      testRecipient: null,
    });

    expect(result.sent).toBe(1);
    expect(claimedFor).toEqual(["corrigendum-doc-b-company-b-bids@reviewer-civils.co.za"]);
  });
});
