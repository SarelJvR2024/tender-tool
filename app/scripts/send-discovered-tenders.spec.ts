// Regression test for a real bug found 2026-11-07 (standing solution-
// architect review): processDiscoveredTenderCompany() used to claim every
// candidate row (claim_notification()) BEFORE looking up
// operationalRecipients() for that company - and worse, the claim used to
// happen for ALL companies' rows up front, before grouping by company at
// all. A company with zero opted-in recipients at the moment this script
// ran would have every one of its newly-discovered tenders permanently
// claimed with nothing ever sent - even once that company later opted a
// member in. Flagged for this file specifically on 2026-11-06 (see
// docs/specs/System-Status.md's "Did NOT re-open ..." entry that pass) and
// left for a dedicated fix rather than overridden on the spot.
import { describe, expect, it } from "vitest";
import { processAllDiscoveredTenderCompanies, processDiscoveredTenderCompany } from "./send-discovered-tenders.ts";
import type { DiscoveredOpportunityRow } from "../lib/discoveredTendersDigest.ts";

type Call = { table?: string; name?: string; kind: "rpc" | "from"; params?: Record<string, unknown> };

/** Thenable, chainable query-builder stub good enough for the one .from() shape this function uses (a .maybeSingle() company-name lookup) - same technique scripts/send-operational-alerts.spec.ts already established. */
function makeBuilder(data: unknown, error: unknown = null) {
  const builder: Record<string, unknown> = {
    select: () => builder,
    eq: () => builder,
    maybeSingle: () => Promise.resolve({ data, error }),
  };
  return builder;
}

function mockSupabase(opts: {
  companyRow?: { legal_name: string } | null;
  rpcResponses: Record<string, { data: unknown; error: unknown } | { data: unknown; error: unknown }[]>;
}) {
  const calls: Call[] = [];
  const cursors: Record<string, number> = {};
  const rpc = (name: string, params: Record<string, unknown>) => {
    calls.push({ name, kind: "rpc", params });
    const queued = opts.rpcResponses[name];
    if (!queued) return Promise.resolve({ data: null, error: null });
    if (Array.isArray(queued)) {
      const i = cursors[name] ?? 0;
      cursors[name] = i + 1;
      return Promise.resolve(queued[Math.min(i, queued.length - 1)]);
    }
    return Promise.resolve(queued);
  };
  const from = (table: string) => {
    calls.push({ table, kind: "from" });
    return makeBuilder(opts.companyRow ?? { legal_name: "Reviewer Civils (Pty) Ltd" });
  };
  return { rpc, from, calls } as unknown as { rpc: typeof rpc; from: typeof from; calls: Call[] };
}

function row(overrides: Partial<DiscoveredOpportunityRow> = {}): DiscoveredOpportunityRow {
  return {
    id: "opp-1",
    company_id: "company-1",
    contract_number: "N.007-030-2026/1F",
    buyer: "SANRAL",
    title: "Upgrade of road",
    description: null,
    etenders_category: "Civil Engineering",
    categories: null,
    closing_date: "2026-12-01",
    verdict: "strong_fit",
    ...overrides,
  };
}

describe("processDiscoveredTenderCompany", () => {
  it("never claims claim_notification for a company with zero opted-in recipients", async () => {
    const supabase = mockSupabase({
      rpcResponses: { company_notification_recipients: { data: [], error: null } },
    });

    const result = await processDiscoveredTenderCompany(supabase as never, "company-1", [row()], "https://app.example", {
      dryRun: false,
      testRecipient: null,
    });

    expect(result).toEqual({ claimedCount: 0, sent: 0, skippedNoRecipients: 1, dryRunRow: null });
    // The real bug: this RPC call used to happen regardless (and for every
    // company up front, before this one was even known to have no recipients).
    expect(supabase.calls.some((c) => c.name === "claim_notification")).toBe(false);
  });

  it("looks up recipients BEFORE claiming when the company has a real opted-in recipient, and claims every row", async () => {
    const supabase = mockSupabase({
      rpcResponses: {
        company_notification_recipients: { data: [{ email: "bids@reviewer-civils.co.za", daily_digest_opt_in: true }], error: null },
        claim_notification: { data: true, error: null },
        record_notification_sent: { data: null, error: null },
      },
    });

    const result = await processDiscoveredTenderCompany(
      supabase as never,
      "company-1",
      [row({ id: "opp-1" }), row({ id: "opp-2" })],
      "https://app.example",
      { dryRun: false, testRecipient: null },
    );

    expect(result.skippedNoRecipients).toBe(0);
    expect(result.claimedCount).toBe(2);
    // Recipients must be resolved BEFORE any claim - the whole point of the fix.
    const recipientsIdx = supabase.calls.findIndex((c) => c.name === "company_notification_recipients");
    const firstClaimIdx = supabase.calls.findIndex((c) => c.name === "claim_notification");
    expect(recipientsIdx).toBeGreaterThanOrEqual(0);
    expect(recipientsIdx).toBeLessThan(firstClaimIdx);
  });

  it("claims nothing and sends nothing when every row was already claimed by an earlier run", async () => {
    const supabase = mockSupabase({
      rpcResponses: {
        company_notification_recipients: { data: [{ email: "bids@reviewer-civils.co.za", daily_digest_opt_in: true }], error: null },
        claim_notification: { data: false, error: null }, // already claimed
      },
    });

    const result = await processDiscoveredTenderCompany(supabase as never, "company-1", [row()], "https://app.example", {
      dryRun: false,
      testRecipient: null,
    });

    expect(result).toEqual({ claimedCount: 0, sent: 0, skippedNoRecipients: 0, dryRunRow: null });
  });

  it("--dry-run never claims, and shows the recipients-empty status without skipping", async () => {
    const supabase = mockSupabase({
      rpcResponses: { company_notification_recipients: { data: [], error: null } },
    });

    const result = await processDiscoveredTenderCompany(supabase as never, "company-1", [row()], "https://app.example", {
      dryRun: true,
      testRecipient: null,
    });

    expect(supabase.calls.some((c) => c.name === "claim_notification")).toBe(false);
    expect(result.dryRunRow?.status).toBe("Skipped (no opted-in recipients)");
  });

  // Finding 347: --test-recipient is documented (lib/senderCliArgs.ts's own
  // header) as safe specifically because "using the real key here would
  // permanently burn that one-time claim, and the real recipient would
  // never get the real notification later" - but the CLAIM call itself
  // (the one that actually inserts the permanent notification_claims row)
  // used the real, untouched discoveredTenderIdempotencyKey() regardless of
  // testRecipient; only the later record_notification_sent call used
  // testIdempotencyKey(). A --test-recipient run therefore permanently
  // burns the real company's real one-shot "discovered tender" claim for
  // this opportunity - the exact outcome the design comment says this flag
  // exists to prevent.
  it("--test-recipient must claim under the TEST-prefixed key, never the real one (Finding 347)", async () => {
    const supabase = mockSupabase({
      rpcResponses: {
        company_notification_recipients: { data: [{ email: "bids@reviewer-civils.co.za", daily_digest_opt_in: true }], error: null },
        claim_notification: { data: true, error: null },
        record_notification_sent: { data: null, error: null },
      },
    });

    await processDiscoveredTenderCompany(supabase as never, "company-1", [row({ id: "opp-1" })], "https://app.example", {
      dryRun: false,
      testRecipient: "qa@example.com",
    });

    const claimCall = supabase.calls.find((c) => c.name === "claim_notification");
    expect(claimCall).toBeDefined();
    const claimedKey = claimCall!.params!.p_idempotency_key as string;
    expect(claimedKey.startsWith("test-")).toBe(true);
    expect(claimedKey).not.toBe("discovered-tender-opp-1");
  });
});

// Finding 590 (standing QA/robustness review, notify rotation): main()'s own
// byCompany loop called processDiscoveredTenderCompany() with no try/catch -
// the same "batch non-isolation" shape already fixed elsewhere (Findings
// 577/583 and others). A Supabase client exception for one company (a real
// possibility: the underlying fetch layer can throw rather than resolve to
// `{error}` on a genuine network failure) crashed the whole run, silently
// skipping every company that would have iterated after the broken one in
// Map order - none of those real, ready digests were ever claimed or sent
// that day, with nothing in the logs but the one stack trace for the
// company that actually failed.
describe("processAllDiscoveredTenderCompanies (Finding 590 - per-company isolation)", () => {
  it("still claims and sends a later company's digest when an earlier company's own call throws", async () => {
    const byCompany = new Map<string, DiscoveredOpportunityRow[]>([
      ["company-A-broken", [row({ company_id: "company-A-broken", id: "opp-a" })]],
      ["company-B-fine", [row({ company_id: "company-B-fine", id: "opp-b" })]],
    ]);
    // One client, shared across the whole run (exactly as main() passes a
    // single `supabase` to every company) - rpc() throws only for
    // company-A-broken's own calls, mirroring a real per-request network
    // failure (not a global outage), and resolves normally for company-B-fine.
    const supabase = {
      rpc: (name: string, params: Record<string, unknown>) => {
        if ((params as { p_company_id?: string }).p_company_id === "company-A-broken") {
          throw new Error("simulated network-level exception, not a {error} response");
        }
        if (name === "company_notification_recipients") return Promise.resolve({ data: [{ email: "bids@fine-co.co.za", daily_digest_opt_in: true }], error: null });
        if (name === "claim_notification") return Promise.resolve({ data: true, error: null });
        if (name === "record_notification_sent") return Promise.resolve({ data: null, error: null });
        return Promise.resolve({ data: null, error: null });
      },
      from: () => ({
        select: function () {
          return this;
        },
        eq: function () {
          return this;
        },
        maybeSingle: () => Promise.resolve({ data: { legal_name: "Co" }, error: null }),
      }),
    };

    const result = await processAllDiscoveredTenderCompanies(supabase as never, byCompany, "https://app.example", {
      dryRun: false,
      testRecipient: null,
    });

    // The real regression: company B (iterated second, same Map insertion
    // order main() uses) must still be claimed and sent despite company A
    // (iterated first) throwing instead of returning a Supabase {error}.
    expect(result.companiesSent).toBe(1);
    expect(result.companiesClaimed).toBe(1);
    expect(result.totalClaimed).toBe(1);
  });
});
