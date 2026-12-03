"use server";

import { createClient } from "@/lib/supabase/server";
import { redirect } from "next/navigation";
import { revalidatePath } from "next/cache";
import { isPipelineStage, OUTCOME_FIELD_KEYS } from "@/lib/pipeline";
import { isPriceSector, parsePercent, parseRand } from "@/lib/dealEconomics";
import { shouldClearWonProjectSync } from "../tenders/[id]/won-project-sync-logic";

/**
 * Finding 360: syncWonProjectToTeam() (tenders/[id]/actions.ts) only ever
 * checks the FORWARD direction - pipeline_stage === "won" - before writing a
 * confirmed team member's own project history. Nothing checks the reverse:
 * once a pack stops being "won" (moveTenderStage's own "← Back" mis-click
 * fixer, or recordOutcomeAndMoveStage's own won <-> lost correction), the
 * already-synced `projects` rows stay forever, with no later sync or UI path
 * left to even see them (WonProjectCard only renders on pipeline_stage ===
 * "won") - feeding a reverted/overturned award straight into every confirmed
 * person's next generated CV as if it were still a real completed project.
 * Shared by both writers below so the rule can't drift between them the way
 * OUTCOME_FORM_STAGES' own header already warns two hand-kept lists will.
 */
async function clearStaleWonProjectSync(
  supabase: Awaited<ReturnType<typeof createClient>>,
  packId: string,
) {
  const { error } = await supabase.from("projects").delete().eq("source_tender_pack_id", packId);
  // Best-effort, logged not gated - same "safe direction only" precedent
  // syncWonProjectToTeam()'s own existingSynced read already uses: a failed
  // delete here leaves a stale row for a later pass to catch, never removes
  // a row that's still genuinely current.
  if (error) console.error("projects delete failed clearing stale won-project sync", error);
}

/**
 * Moves one tender to a pipeline stage for the signed-in user's company
 * (tender_packs.pipeline_stage, migration 0021). Upserts on
 * (company_id, tender_id): a SANRAL feed tender this company hasn't touched
 * yet has no tender_packs row, so its first move creates one (status left at
 * its 'suggested' default - the key-person confirm gate is untouched).
 * stage_changed_at / submitted_at are stamped by the DB trigger, not here.
 */
export async function moveTenderStage(formData: FormData) {
  const supabase = await createClient();
  const { data: { user } } = await supabase.auth.getUser();
  if (!user) redirect("/login");
  const { data: membership, error: membershipError } = await supabase
    .from("company_members")
    .select("company_id")
    .eq("user_id", user.id)
    .maybeSingle();
  if (membershipError) throw new Error("Couldn't verify your company - try again.");
  if (!membership) redirect("/onboarding");

  const tenderId = formData.get("tender_id");
  const stage = formData.get("stage");
  if (typeof tenderId !== "string" || !tenderId || !isPipelineStage(stage)) {
    redirect(`/pipeline?error=${encodeURIComponent("Unknown tender or stage.")}`);
  }

  // Finding 360: read the pack's CURRENT stage before moving it, purely to
  // know whether this move is a "leaving won" one - see
  // clearStaleWonProjectSync()'s own header above for why that matters. A
  // read failure here just means "nothing to clear" (same safe-direction-
  // only precedent as syncWonProjectToTeam()'s own existingSynced read) -
  // never blocks the move itself, which is this function's one real job.
  const { data: existingPack } = await supabase
    .from("tender_packs")
    .select("id, pipeline_stage")
    .eq("company_id", membership.company_id as string)
    .eq("tender_id", tenderId as string)
    .maybeSingle();

  const { error } = await supabase
    .from("tender_packs")
    .upsert(
      { company_id: membership.company_id as string, tender_id: tenderId, pipeline_stage: stage },
      { onConflict: "company_id,tender_id" }
    );
  if (error) {
    console.error("tender_packs upsert failed for pipeline stage", error);
    redirect(`/pipeline?error=${encodeURIComponent("Could not move this tender - try again. If it keeps happening, let us know.")}`);
  }

  if (existingPack && shouldClearWonProjectSync(existingPack.pipeline_stage as string, stage)) {
    await clearStaleWonProjectSync(supabase, existingPack.id as string);
  }

  revalidatePath("/pipeline");
  revalidatePath(`/tenders/${tenderId}`);
  redirect("/pipeline");
}

/**
 * Records (or corrects) the company's own submitted price, who gets credit
 * for the submission, and any commission tied to that person (items 26/27,
 * migration 0034) on this company's tender_packs row. Editable any time:
 * the final price often differs from the first figure captured. A blank
 * price clears it. The credited person must be in this company (0034's
 * trigger re-checks that). Only offered once a pack row exists (bidding or
 * later), so this is an update, never an insert.
 */
export async function saveTenderEconomics(formData: FormData) {
  const supabase = await createClient();
  const { data: { user } } = await supabase.auth.getUser();
  if (!user) redirect("/login");
  const { data: membership, error: membershipError } = await supabase
    .from("company_members")
    .select("company_id")
    .eq("user_id", user.id)
    .maybeSingle();
  if (membershipError) throw new Error("Couldn't verify your company - try again.");
  if (!membership) redirect("/onboarding");

  const back = formData.get("return_to") === "pricing" ? "/pipeline/pricing" : "/pipeline";
  const fail: (msg: string) => never = (msg) => redirect(`${back}?error=${encodeURIComponent(msg)}`);

  const tenderId = formData.get("tender_id");
  if (typeof tenderId !== "string" || !tenderId) fail("Unknown tender.");

  const price = parseRand(formData.get("price"));
  if (price === null) fail("Submitted price must be a rand amount, e.g. 1 250 000 or 1250000.00.");

  const kind = formData.get("commission_kind");
  const commissionRaw = formData.get("commission_value");
  let commissionPercent: number | null = null;
  let commissionAmount: number | null = null;
  if (kind === "percent") {
    const p = parsePercent(commissionRaw);
    if (p === null) fail("Commission percentage must be between 0 and 100.");
    commissionPercent = p ?? null;
  } else if (kind === "amount") {
    const a = parseRand(commissionRaw);
    if (a === null) fail("Commission amount must be a rand amount.");
    commissionAmount = a ?? null;
  }

  const personId = formData.get("person_id");
  const sector = formData.get("sector");
  const text = (k: string) => {
    const v = formData.get(k);
    return typeof v === "string" && v.trim() ? v.trim() : null;
  };

  const { data, error } = await supabase
    .from("tender_packs")
    .update({
      submitted_price_zar: price ?? null,
      submitted_price_incl_vat: formData.get("incl_vat") !== "excl",
      submitted_by_person_id: typeof personId === "string" && personId ? personId : null,
      commission_percent: commissionPercent,
      commission_amount_zar: commissionAmount,
      commission_note: text("commission_note"),
      price_sector: isPriceSector(sector) ? sector : null,
      price_note: text("price_note"),
      price_recorded_at: new Date().toISOString(),
    })
    .eq("company_id", membership.company_id as string)
    .eq("tender_id", tenderId as string)
    .select("id");
  if (error) {
    console.error("tender_packs update failed for tender economics", error);
    fail("Could not save this pricing - try again. If it keeps happening, let us know.");
  }
  if (!data || data.length === 0) fail("This tender isn't on your pipeline yet - start bidding on it first.");

  revalidatePath("/pipeline");
  revalidatePath("/pipeline/pricing");
  redirect(back);
}

/**
 * "Moving to Awarded/Lost opens an outcome form" (prompt 10, item 4): winning
 * company, winning price, number of bidders, reason lost. None of these 4
 * facts exist as a column anywhere in this schema (checked before writing
 * this - no migration added). Stored instead in `tender_answers` (0018's
 * generic company+tender+field_key+value table, already reused across
 * families for things like `signatory_person_id`) under the `outcome:*` keys
 * above - a real, working store, not a placeholder: nothing needs to read
 * these back except this same form and the card's own summary line. Moves
 * the pipeline stage in the same request, same upsert `moveTenderStage`
 * itself uses.
 */
export async function recordOutcomeAndMoveStage(formData: FormData) {
  const supabase = await createClient();
  const { data: { user } } = await supabase.auth.getUser();
  if (!user) redirect("/login");
  const { data: membership, error: membershipError } = await supabase
    .from("company_members")
    .select("company_id")
    .eq("user_id", user.id)
    .maybeSingle();
  if (membershipError) throw new Error("Couldn't verify your company - try again.");
  if (!membership) redirect("/onboarding");
  const companyId = membership.company_id as string;

  const tenderId = formData.get("tender_id");
  const stage = formData.get("stage");
  if (typeof tenderId !== "string" || !tenderId || (stage !== "won" && stage !== "lost")) {
    redirect(`/pipeline?error=${encodeURIComponent("Unknown tender or outcome.")}`);
  }

  // Finding 360: same reasoning as moveTenderStage's own read above - OutcomeForm
  // renders on both 'won' and 'lost' precisely so an outcome can be corrected
  // later, which means this same form can carry a tender straight from 'won'
  // to 'lost' (or vice versa). Read first so clearStaleWonProjectSync() below
  // only fires on a genuine "was won, now isn't" correction.
  const { data: existingPack } = await supabase
    .from("tender_packs")
    .select("id, pipeline_stage")
    .eq("company_id", companyId)
    .eq("tender_id", tenderId as string)
    .maybeSingle();

  const text = (k: string) => {
    const v = formData.get(k);
    return typeof v === "string" && v.trim() ? v.trim() : null;
  };
  const winningPrice = parseRand(formData.get("winning_price"));
  if (winningPrice === null) {
    redirect(`/pipeline?error=${encodeURIComponent("Winning price must be a rand amount, e.g. 1 250 000.")}`);
  }

  const answers = [
    { field_key: OUTCOME_FIELD_KEYS.winningCompany, value: text("winning_company") },
    { field_key: OUTCOME_FIELD_KEYS.winningPriceZar, value: winningPrice != null ? String(winningPrice) : null },
    { field_key: OUTCOME_FIELD_KEYS.biddersCount, value: text("bidders_count") },
    { field_key: OUTCOME_FIELD_KEYS.reasonLost, value: text("reason_lost") },
  ].filter((a) => a.value !== null) as { field_key: string; value: string }[];

  if (answers.length > 0) {
    const { error: ansErr } = await supabase
      .from("tender_answers")
      .upsert(
        answers.map((a) => ({ company_id: companyId, tender_id: tenderId as string, field_key: a.field_key, value: a.value, answered_by: user.id })),
        { onConflict: "company_id,tender_id,field_key" },
      );
    if (ansErr) {
      console.error("tender_answers upsert failed for pipeline outcome", ansErr);
      redirect(`/pipeline?error=${encodeURIComponent("Could not save the outcome - try again. If it keeps happening, let us know.")}`);
    }
  }

  const { error } = await supabase
    .from("tender_packs")
    .upsert({ company_id: companyId, tender_id: tenderId, pipeline_stage: stage }, { onConflict: "company_id,tender_id" });
  if (error) {
    console.error("tender_packs upsert failed for pipeline outcome move", error);
    redirect(`/pipeline?error=${encodeURIComponent("Could not move this tender - try again. If it keeps happening, let us know.")}`);
  }

  if (existingPack && shouldClearWonProjectSync(existingPack.pipeline_stage as string, stage)) {
    await clearStaleWonProjectSync(supabase, existingPack.id as string);
  }

  revalidatePath("/pipeline");
  revalidatePath(`/tenders/${tenderId}`);
  redirect("/pipeline");
}

/**
 * "Dismiss" on the Pipeline debrief banner (Claude-Brief-Awards-
 * Intelligence_v2.md Phase 4, migration 0145) - hides the "Government
 * outcome published" banner for this pursuit without touching
 * pipeline_stage. Company-wide, same convention as discovered_opportunities.
 * downgrade_acknowledged_at (0055) - see 0145's own column comment for why.
 * A plain company-scoped update, same mechanism recordOutcomeAndMoveStage
 * already uses for pipeline_stage - tender_packs' existing RLS ("tenant
 * isolation", all verbs) already covers this, no new policy/RPC needed.
 */
export async function dismissDebriefBanner(formData: FormData) {
  const supabase = await createClient();
  const { data: { user } } = await supabase.auth.getUser();
  if (!user) redirect("/login");
  const { data: membership, error: membershipError } = await supabase
    .from("company_members")
    .select("company_id")
    .eq("user_id", user.id)
    .maybeSingle();
  if (membershipError) throw new Error("Couldn't verify your company - try again.");
  if (!membership) redirect("/onboarding");

  const tenderId = formData.get("tender_id");
  if (typeof tenderId !== "string" || !tenderId) redirect("/pipeline");

  const { error: dismissError } = await supabase
    .from("tender_packs")
    .update({ debrief_dismissed_at: new Date().toISOString() })
    .eq("company_id", membership.company_id as string)
    .eq("tender_id", tenderId);
  if (dismissError) {
    console.error("tender_packs update failed for debrief banner dismiss", dismissError);
    redirect(`/pipeline?error=${encodeURIComponent("Could not dismiss this - try again. If it keeps happening, let us know.")}`);
  }

  revalidatePath("/pipeline");
  redirect("/pipeline");
}
