// Tier 0 trial lifecycle - candidate selection only. Every company gets a
// company_subscriptions row the moment it's created (migration 0078's own
// trigger), status defaulting to 'trialing' with trial_ends_at = signup + 14
// days - these 3 triggers read exactly that row, nothing invented. Payment
// cancellation needs no separate step here: apply_payfast_itn (0078) flips
// status away from 'trialing' the moment a payment succeeds, and every
// function below only ever selects status = 'trialing' rows in the first
// place - see lib/emailTemplatesTier0.ts's own header comment on why that's
// enough.

export type TrialSubscriptionRow = {
  company_id: string;
  status: string;
  trial_ends_at: string | null;
};

// A 14-day trial's own midpoint-plus check-in - "day 7" means exactly 7
// days left, not "7 days have passed" (both describe the same moment for a
// 14-day trial, but trial_ends_at - not a stored trial_starts_at - is the
// only column that actually exists, so counting down from it is what this
// can honestly compute).
export const TRIAL_DAY_7_AT_DAYS_LEFT = 7;

// Hour-precision, not day-precision, for the other two - same reasoning
// lib/dispatchTriage.ts's own printSignDeadline()/hoursUntilPrintSignDeadline()
// give for why a 48-hour threshold needs real hours, not a ceil()'d day
// count that could fire anywhere from just-over-24h to a full 48h out.
export const TRIAL_EXPIRING_HOURS_THRESHOLD = 48;

// Standing QA/robustness review, 2026-12-02 (notify rotation, 17th lap):
// this used to floor its own window with `daysUntilFn(trial_ends_at) > 2`
// (daysUntilFn = lib/dates.ts's own daysUntil() in production) - a range,
// not the ORIGINAL exact-match bug (2026-11-11, see git history), so it
// already had retry safety. But daysUntil() truncates its answer to the
// SAST CALENDAR DAY (closingDayOf(), built for a tender's own CLOSING
// DATE, a genuine calendar-day concept where the time-of-day is a cutoff
// convention, not the identity of the moment) - while trial_ends_at
// (migration 0078: `trial_ends_at timestamptz`, literally signup-time + 14
// days) is a precise moment whose time-of-day is whatever time the company
// happened to sign up, almost never midnight. The old floor assumed
// daysUntil()'s calendar-day answer of "2" always meant "<=48 real hours
// left", so trialExpiringCandidates() (below) could safely take over from
// there - demonstrably false. Confirmed live: a company that signed up at
// 23:00 SAST (trial_ends_at also 23:00 SAST, 14 days later - nothing
// unusual, most real signups aren't at midnight), checked once daily at
// this script's own registered 06:30 SAST cadence
// (app/lib/workflowRegistry.ts), hits daysUntil()===2 (floor excluded) with
// a REAL 64.5 hours left - past trialExpiringCandidates()'s own 48-hour
// window too. Neither function fires that day: a genuine one-day gap in
// the day-7 -> 48h-expiring handoff, the opposite failure from the one this
// function's own header comment (now corrected) claimed to have closed -
// "floored just above trialExpiringCandidates()'s own 48-hour window so the
// two never compete for the same day" was true about never COMPETING, but
// not about never leaving a day uncovered. Fixed by switching this function
// to the SAME real-hour precision as its own two true siblings below,
// abutting TRIAL_EXPIRING_HOURS_THRESHOLD exactly instead of a calendar-day
// floor that was never actually aligned with it - now: `now`, not an
// injected daysUntilFn, since there's no calendar-day truncation left to
// stub out (same `now: Date` injection shape trialExpiringCandidates/
// trialExpiredCandidates already use). Widening/narrowing this window still
// changes no dedupe logic: send-onboarding-nudges.ts's own idempotency key
// for this notification (`trial-day-7-<company_id>-<user_id>`) has no day/
// threshold component at all, so claim_notification()'s one-time-ever claim
// (migration 0092) is what prevents a double-send, not this function's own
// boundary.
export function trialDay7Candidates<T extends TrialSubscriptionRow>(subs: T[], now: Date = new Date()): T[] {
  return subs.filter((s) => {
    if (s.status !== "trialing" || !s.trial_ends_at) return false;
    const hoursLeft = (new Date(s.trial_ends_at).getTime() - now.getTime()) / (1000 * 60 * 60);
    return hoursLeft > TRIAL_EXPIRING_HOURS_THRESHOLD && hoursLeft <= TRIAL_DAY_7_AT_DAYS_LEFT * 24;
  });
}

export function trialExpiringCandidates<T extends TrialSubscriptionRow>(subs: T[], now: Date = new Date()): T[] {
  return subs.filter((s) => {
    if (s.status !== "trialing" || !s.trial_ends_at) return false;
    const hoursLeft = (new Date(s.trial_ends_at).getTime() - now.getTime()) / (1000 * 60 * 60);
    return hoursLeft > 0 && hoursLeft <= TRIAL_EXPIRING_HOURS_THRESHOLD;
  });
}

export function trialExpiredCandidates<T extends TrialSubscriptionRow>(subs: T[], now: Date = new Date()): T[] {
  return subs.filter((s) => {
    if (s.status !== "trialing" || !s.trial_ends_at) return false;
    return new Date(s.trial_ends_at).getTime() <= now.getTime();
  });
}
