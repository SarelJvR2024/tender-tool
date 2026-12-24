// Finding 637 (standing solution-architect review, notify rotation, 36th
// lap): send-scout-alerts.ts's own claim-many -> send-once -> log-many
// loops (claimScoutAnomalyAlerts()/logScoutAnomalyAlerts()) had no
// try/catch at all - the identical "batch non-isolation" bug class already
// closed on every sibling sender script this window (Findings 577, 583,
// 590, 592, 597, 598, 599, 603, 609...), left unclaimed on this specific
// file. This script was previously checked for the "shared claim across
// recipients" bug class (Finding 623's own sweep) and correctly ruled out -
// there is only ONE recipient here (the admin), so that shape never
// applied - but that check never looked at whether either loop isolates
// one ALERT's own rpc() call from the next alert still left to process,
// which is the same "batch non-isolation" bug class on a different axis
// (per-item, not per-recipient).
//
// The underlying supabase-js rpc() call can genuinely reject rather than
// resolve to `{error}` on a real network failure - the same established
// fact every sibling isolation fix this window relies on.
import { describe, expect, it } from "vitest";
import { claimScoutAnomalyAlerts, logScoutAnomalyAlerts } from "./send-scout-alerts.ts";
import type { SystemAlertRow } from "../lib/scoutAnomalyAlerts.ts";

function alert(overrides: Partial<SystemAlertRow> = {}): SystemAlertRow {
  return {
    id: "alert-1",
    source: "engine.discovery",
    severity: "error",
    message: "boom",
    detail: null,
    context: {},
    occurrences: 1,
    first_seen_at: "2026-12-20T00:00:00Z",
    last_seen_at: "2026-12-24T00:00:00Z",
    resolved_at: null,
    ...overrides,
  };
}

describe("claimScoutAnomalyAlerts (Finding 637 - per-alert isolation)", () => {
  it("still claims the second alert when the first alert's own claim_notification call throws", async () => {
    const alertA = alert({ id: "alert-a" });
    const alertB = alert({ id: "alert-b" });
    let claimAttemptedForB = false;
    const rpc = async (name: string, args?: Record<string, unknown>) => {
      if (name === "claim_notification") {
        if (args?.p_idempotency_key === "scout-anomaly-alert-a-1") {
          throw new Error("simulated network failure claiming alert-a");
        }
        if (args?.p_idempotency_key === "scout-anomaly-alert-b-1") claimAttemptedForB = true;
        return { data: true, error: null };
      }
      return { data: null, error: null };
    };
    const supabase = { rpc } as never;

    const claimed = await claimScoutAnomalyAlerts(supabase, [alertA, alertB]);

    // The real bug: alert-a's own rejection used to propagate straight out
    // of the loop, so alert-b's own claim_notification call was never even
    // attempted that run.
    expect(claimAttemptedForB).toBe(true);
    expect(claimed.map((a) => a.id)).toEqual(["alert-b"]);
  });

  it("with no throws, claims every alert whose rpc call reports ok", async () => {
    const alertA = alert({ id: "alert-a" });
    const alertB = alert({ id: "alert-b" });
    const rpc = async () => ({ data: true, error: null });
    const supabase = { rpc } as never;

    const claimed = await claimScoutAnomalyAlerts(supabase, [alertA, alertB]);
    expect(claimed.map((a) => a.id)).toEqual(["alert-a", "alert-b"]);
  });
});

describe("logScoutAnomalyAlerts (Finding 637 - per-alert isolation)", () => {
  it("still writes the second alert's own notification_logs row when the first alert's own record_notification_sent call throws", async () => {
    const alertA = alert({ id: "alert-a" });
    const alertB = alert({ id: "alert-b" });
    let loggedForB = false;
    const rpc = async (name: string, args?: Record<string, unknown>) => {
      if (name === "record_notification_sent") {
        if (args?.p_idempotency_key === "scout-anomaly-alert-a-1") {
          throw new Error("simulated network failure logging alert-a");
        }
        if (args?.p_idempotency_key === "scout-anomaly-alert-b-1") loggedForB = true;
        return { data: null, error: null };
      }
      return { data: null, error: null };
    };
    const supabase = { rpc } as never;

    // Must not throw out of the caller - main() awaits this with nothing
    // downstream to catch it.
    await expect(
      logScoutAnomalyAlerts(supabase, [alertA, alertB], "sarel@tenderready.app", "Quality Scout: 2 new alerts", { status: "sent", resendId: "re_123" })
    ).resolves.toBeUndefined();

    // The real bug: alert-a's own rejection used to propagate straight out
    // of the loop, so alert-b's own already-sent, already-claimed alert
    // never got its notification_logs row written at all - a permanent
    // audit-trail gap, since the claim is already spent and there's no
    // later run that retries this write.
    expect(loggedForB).toBe(true);
  });
});
