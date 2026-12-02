import { describe, expect, it } from "vitest";
import {
  trialDay7Candidates,
  trialExpiredCandidates,
  trialExpiringCandidates,
  TRIAL_DAY_7_AT_DAYS_LEFT,
  TRIAL_EXPIRING_HOURS_THRESHOLD,
  type TrialSubscriptionRow,
} from "./trialLifecycle";

const NOW = new Date("2026-10-24T12:00:00Z");
const hoursFromNow = (h: number) => new Date(NOW.getTime() + h * 60 * 60 * 1000).toISOString();

describe("trialDay7Candidates", () => {
  const sub: TrialSubscriptionRow = { company_id: "c1", status: "trialing", trial_ends_at: hoursFromNow(TRIAL_DAY_7_AT_DAYS_LEFT * 24) };

  it("fires at the day-7 threshold itself", () => {
    expect(trialDay7Candidates([sub], NOW)).toEqual([sub]);
  });

  it("never fires for a subscription that has already converted to paid", () => {
    const active = { ...sub, status: "active" };
    expect(trialDay7Candidates([active], NOW)).toEqual([]);
  });

  it("does not fire before day 7 (too early)", () => {
    const tooEarly = { ...sub, trial_ends_at: hoursFromNow(8 * 24) };
    expect(trialDay7Candidates([tooEarly], NOW)).toEqual([]);
  });

  // Standing review, 2026-11-11: this is the real fix - trialDay7Candidates()
  // used to be an EXACT match (only daysLeft === 7), the one candidate
  // function in this file with no retry safety at all. A company whose one
  // qualifying run was missed (a cron misfire, a transient read error - see
  // send-onboarding-nudges.ts's own Finding 162) never got the nudge again,
  // since daysLeft only ever passes through 7 once, going down. Now a RANGE,
  // same retry-safe shape as trialExpiringCandidates/trialExpiredCandidates
  // below - the one-time idempotency claim (not this function) is still
  // what prevents a double-send, so widening this changes no dedupe logic.
  it("still fires on any day between the 7-day mark and the 48h 'expiring' handoff - the actual fix, catching up a missed day-7 run", () => {
    expect(trialDay7Candidates([{ ...sub, trial_ends_at: hoursFromNow(6 * 24) }], NOW)).toHaveLength(1);
    expect(trialDay7Candidates([{ ...sub, trial_ends_at: hoursFromNow(5 * 24) }], NOW)).toHaveLength(1);
    expect(trialDay7Candidates([{ ...sub, trial_ends_at: hoursFromNow(3 * 24) }], NOW)).toHaveLength(1);
  });

  it("stops at the floor so it never overlaps trialExpiringCandidates()'s own 48-hour window", () => {
    expect(trialDay7Candidates([{ ...sub, trial_ends_at: hoursFromNow(48) }], NOW)).toEqual([]);
    expect(trialDay7Candidates([{ ...sub, trial_ends_at: hoursFromNow(24) }], NOW)).toEqual([]);
    expect(trialDay7Candidates([{ ...sub, trial_ends_at: hoursFromNow(-1) }], NOW)).toEqual([]);
  });

  it("never fires once trial_ends_at is not on file", () => {
    expect(trialDay7Candidates([{ ...sub, trial_ends_at: null }], NOW)).toEqual([]);
  });

  // Standing QA/robustness review, 2026-12-02 (notify rotation, 17th lap):
  // the real bug this fix closes. trial_ends_at is signup-time + 14 days
  // (migration 0078: `timestamptz`), so its time-of-day is whatever time
  // the company happened to sign up - here, late in the day (23:00 SAST),
  // an entirely ordinary signup time. Checked once daily at this
  // notification's own registered 06:30 SAST cron cadence
  // (app/lib/workflowRegistry.ts), the OLD calendar-day-floored
  // implementation (`daysUntil(trial_ends_at) > 2`) excluded this exact
  // moment (daysUntil()===2) while the REAL hours-left (64.5h) was also
  // past trialExpiringCandidates()'s own 48-hour window - a genuine one-day
  // gap with neither function firing. Confirmed live against the real
  // daysUntil()/trialDay7Candidates()/trialExpiringCandidates() trio before
  // this fix (64.5 real hours left, daysUntil()===2, both functions
  // returned no match); this test locks in the fixed behaviour - the day-7
  // window must now cover this moment since it is still 64.5 real hours
  // out, well inside (48, 168] hours.
  it("covers the real one-day gap a calendar-day floor used to leave for a late-time-of-day trial_ends_at (Finding, 2026-12-02)", () => {
    const lateSignupNow = new Date("2026-12-13T04:30:00.000Z"); // 06:30 SAST, this notification's own cadence
    const lateTrialEndsAt = "2026-12-15T21:00:00.000Z"; // 23:00 SAST, 14 days after a 23:00 SAST signup
    const realHoursLeft = (new Date(lateTrialEndsAt).getTime() - lateSignupNow.getTime()) / (1000 * 60 * 60);
    expect(realHoursLeft).toBeCloseTo(64.5, 1);
    expect(trialDay7Candidates([{ company_id: "c1", status: "trialing", trial_ends_at: lateTrialEndsAt }], lateSignupNow)).toHaveLength(1);
    expect(trialExpiringCandidates([{ company_id: "c1", status: "trialing", trial_ends_at: lateTrialEndsAt }], lateSignupNow)).toEqual([]);
  });
});

describe("trialExpiringCandidates", () => {
  it("fires within the 48-hour window", () => {
    const sub: TrialSubscriptionRow = { company_id: "c1", status: "trialing", trial_ends_at: hoursFromNow(24) };
    expect(trialExpiringCandidates([sub], NOW)).toEqual([sub]);
  });

  it("does not fire outside the window (too far out, or already passed)", () => {
    const tooFar: TrialSubscriptionRow = { company_id: "c1", status: "trialing", trial_ends_at: hoursFromNow(TRIAL_EXPIRING_HOURS_THRESHOLD + 1) };
    const passed: TrialSubscriptionRow = { company_id: "c2", status: "trialing", trial_ends_at: hoursFromNow(-1) };
    expect(trialExpiringCandidates([tooFar, passed], NOW)).toEqual([]);
  });

  it("never fires for a non-trialing subscription", () => {
    const active: TrialSubscriptionRow = { company_id: "c1", status: "active", trial_ends_at: hoursFromNow(24) };
    expect(trialExpiringCandidates([active], NOW)).toEqual([]);
  });
});

describe("trialExpiredCandidates", () => {
  it("fires once trial_ends_at has passed", () => {
    const sub: TrialSubscriptionRow = { company_id: "c1", status: "trialing", trial_ends_at: hoursFromNow(-1) };
    expect(trialExpiredCandidates([sub], NOW)).toEqual([sub]);
  });

  it("does not fire while still within the trial", () => {
    const sub: TrialSubscriptionRow = { company_id: "c1", status: "trialing", trial_ends_at: hoursFromNow(1) };
    expect(trialExpiredCandidates([sub], NOW)).toEqual([]);
  });

  it("never fires for a subscription that already converted to paid", () => {
    const active: TrialSubscriptionRow = { company_id: "c1", status: "active", trial_ends_at: hoursFromNow(-1) };
    expect(trialExpiredCandidates([active], NOW)).toEqual([]);
  });
});
