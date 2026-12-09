import type { SupabaseClient } from "@supabase/supabase-js";
import { expiryStatus, type StatusChip } from "./dates.ts";
import { fetchAllRows } from "./supabasePaging.ts";

// Per-person professional registrations that carry an expiry / renewal date
// (migrations 0035, 0040). Mirrors engine/compliance/watch_deadlines.py
// TRACKED_PERSON_EXPIRY_FIELDS - same columns, and the same 60-day
// expiryStatus() threshold as the Document Vault, so the badge here and the
// reminder agree on "renew soon".
//
// `conditional` registrations (SACNASP, SAGC - 0040, audit Q5) are part of the
// record but NOT asked for on every person. Sarel, 2026-10-17: "We can
// accommodate that into the structure, but don't specifically ask for it
// unless the tender requires it." The People page shows their fields only
// when the person already holds one or a tender on the system asks for that
// body (registrationsAskedFor below); otherwise they sit behind a closed
// "add another registration" disclosure.
//
// SACAP, SACPLAN, SACQSP, SACPVP and PSIRA (audit O4) follow the SAME rule but
// are NOT columns: they live in the shared registrations catalog (0050
// registration_types + held_registrations, slug = the body in lower case),
// where a person (or the company, for PSIRA) can hold several. The People
// page shows a body's catalog entries for this person only when a tender on
// the system asks for that body, or the person already holds one; the
// expiry reminder is the catalog's own (registration_reminders.py).
export const PERSON_CREDENTIALS = [
  { body: "ECSA", numberKey: "ecsa_number", levelKey: "ecsa_level", expiryKey: "ecsa_expiry", conditional: false },
  { body: "SACPCMP", numberKey: "sacpcmp_number", levelKey: null, expiryKey: "sacpcmp_expiry", conditional: false },
  { body: "SACNASP", numberKey: "sacnasp_number", levelKey: "sacnasp_category", expiryKey: "sacnasp_expiry", conditional: true },
  { body: "SAGC", numberKey: "sagc_number", levelKey: "sagc_category", expiryKey: "sagc_expiry", conditional: true },
] as const;

export type PersonCredentialFields = {
  ecsa_level?: string | null;
  ecsa_number?: string | null;
  ecsa_expiry?: string | null;
  sacpcmp_number?: string | null;
  sacpcmp_expiry?: string | null;
  sacnasp_category?: string | null; // 0040
  sacnasp_number?: string | null;
  sacnasp_expiry?: string | null;
  sagc_category?: string | null; // 0040
  sagc_number?: string | null;
  sagc_expiry?: string | null;
};

/** Column list for selecting every credential field (0035 + 0040). */
export const PERSON_CREDENTIAL_COLUMNS =
  "ecsa_level, ecsa_number, ecsa_expiry, sacpcmp_number, sacpcmp_expiry, sacnasp_category, sacnasp_number, sacnasp_expiry, sagc_category, sagc_number, sagc_expiry";

export type CredentialExpiry = { body: string; expiry: string | null; status: StatusChip };

// One entry per registration the person actually holds (a number or level on
// file) or has an expiry recorded for. A held registration with no expiry
// recorded is grey "Renewal date not on file" - never treated as expired. A
// conditional body the person doesn't hold produces nothing, so it never
// shows up as a chip or a badge on someone it doesn't apply to.
export function credentialExpiries(p: PersonCredentialFields): CredentialExpiry[] {
  const out: CredentialExpiry[] = [];
  for (const c of PERSON_CREDENTIALS) {
    const expiry = p[c.expiryKey] ?? null;
    const held = !!p[c.numberKey] || (c.levelKey ? !!p[c.levelKey] : false);
    if (!held && !expiry) continue;
    const status = expiry
      ? expiryStatus(expiry)
      : { label: "Renewal date not on file", tone: "muted" as const };
    out.push({ body: c.body, expiry, status });
  }
  return out;
}

export function credentialChipLabel(c: CredentialExpiry): string {
  if (!c.expiry) return `${c.body}: renewal date not on file`;
  const d = new Date(c.expiry).toLocaleDateString("en-ZA", { day: "numeric", month: "short", year: "numeric" });
  if (c.status.label === "Expired") return `${c.body} expired ${d}`;
  if (c.status.label === "Renew soon") return `${c.body} renew by ${d}`;
  return `${c.body} valid to ${d}`;
}

/** Does the person hold (any field of) this conditional registration? */
export function holdsRegistration(p: PersonCredentialFields, body: ConditionalBody): boolean {
  const c = PERSON_CREDENTIALS.find((x) => x.body === body)!;
  return !!p[c.numberKey] || !!p[c.expiryKey] || (c.levelKey ? !!p[c.levelKey] : false);
}

export type ConditionalBody = "SACNASP" | "SAGC";
export const CONDITIONAL_BODIES: ConditionalBody[] = ["SACNASP", "SAGC"];

/** The people columns of a column-held conditional body (0040). */
export function bodyKeys(body: ConditionalBody) {
  const k = body.toLowerCase() as Lowercase<ConditionalBody>;
  return { category: `${k}_category` as const, number: `${k}_number` as const, expiry: `${k}_expiry` as const };
}
/** The SACNASP / SAGC columns, as a literal so supabase-js can type a select. */
export const CONDITIONAL_REGISTRATION_COLUMNS = "sacnasp_category, sacnasp_number, sacnasp_expiry, sagc_category, sagc_number, sagc_expiry" as const;

// Catalog-held bodies (0050 registration_types.slug = lower-case body).
export type CatalogBody = "SACAP" | "SACPLAN" | "SACQSP" | "SACPVP" | "PSIRA";
export const CATALOG_BODIES: CatalogBody[] = ["SACAP", "SACPLAN", "SACQSP", "SACPVP", "PSIRA"];
export const catalogSlug = (b: CatalogBody) => b.toLowerCase();
/** Any body a tender can ask for that is NOT on every person's record. */
export type RequiredBody = ConditionalBody | CatalogBody;
export const REQUIRED_BODIES: RequiredBody[] = [...CONDITIONAL_BODIES, ...CATALOG_BODIES];
export const isColumnBody = (b: string): b is ConditionalBody => (CONDITIONAL_BODIES as string[]).includes(b);
export const isCatalogBody = (b: string): b is CatalogBody => (CATALOG_BODIES as string[]).includes(b);
export const isRequiredBody = (b: string): b is RequiredBody => isColumnBody(b) || isCatalogBody(b);

/** One catalog registration a person holds (held_registrations + its type's slug). */
export type HeldCatalogRegistration = {
  id: string;
  person_id: string | null;
  slug: string;
  registration_number: string | null;
  category: string | null;
  expiry_date: string | null;
};
/** held_registrations rows for these people, with the type's slug (0050). */
export async function loadHeldCatalogRegistrations(supabase: SupabaseClient, personIds: string[]): Promise<HeldCatalogRegistration[]> {
  if (personIds.length === 0) return [];
  const { data } = await supabase
    .from("held_registrations")
    .select("id, person_id, registration_number, category, expiry_date, registration_types!inner(slug)")
    .in("person_id", personIds);
  return ((data ?? []) as unknown as (Omit<HeldCatalogRegistration, "slug"> & { registration_types: { slug: string } })[]).map((r) => ({
    id: r.id,
    person_id: r.person_id,
    slug: r.registration_types.slug,
    registration_number: r.registration_number,
    category: r.category,
    expiry_date: r.expiry_date,
  }));
}

export const REGISTRATION_BODY_INFO: Record<RequiredBody, { name: string; categories: string[]; example: string }> = {
  SACNASP: {
    name: "SA Council for Natural Scientific Professions",
    categories: ["Pr.Sci.Nat (Professional Natural Scientist)", "Cand.Sci.Nat (Candidate)", "Cert.Sci.Nat (Certificated)"],
    example: "e.g. an Engineering Geologist (SANRAL C3.1.11: Pr Sci.Nat)",
  },
  SAGC: {
    name: "SA Geomatics Council",
    categories: ["Professional Land Surveyor", "Professional Surveyor", "Geomatics Technologist", "Geomatics Technician", "Candidate"],
    example: "e.g. a Surveyor (SANRAL C3.1.11: SAGC)",
  },
  // Catalog-held (0050) - categories as each council registers them.
  SACAP: {
    name: "SA Council for the Architectural Profession",
    categories: ["Professional Architect", "Professional Senior Architectural Technologist", "Professional Architectural Technologist", "Professional Architectural Draughtsperson", "Candidate"],
    example: "e.g. an architect on a building or PSP tender",
  },
  SACPLAN: {
    name: "SA Council for Planners",
    categories: ["Professional Planner", "Technical Planner", "Candidate Planner"],
    example: "e.g. a town planner (DLRRD NC 001: \"registered with SACPLAN as a Professional Planner\")",
  },
  SACQSP: {
    name: "SA Council for the Quantity Surveying Profession",
    categories: ["Professional Quantity Surveyor", "Candidate Quantity Surveyor"],
    example: "e.g. a Quantity Surveyor (SANRAL N.011-010-2027-1F C3.1.11: SACQSP)",
  },
  SACPVP: {
    name: "SA Council for the Property Valuers Profession",
    categories: ["Professional Valuer", "Professional Associated Valuer", "Candidate Valuer"],
    example: "e.g. a valuer (Maluti TVET: \"a Professional Valuer registered with the SACPVP\")",
  },
  PSIRA: {
    name: "Private Security Industry Regulatory Authority",
    categories: ["Grade A", "Grade B", "Grade C", "Grade D", "Grade E"],
    example: "e.g. security officers on a guarding tender",
  },
};

// The same wording the compliance check uses to decide a position needs the
// body (tenderCompliance.ts checkMinimumRequirement): a SANRAL position whose
// own SETUP description names an Engineering Geologist -> SACNASP, a
// (land/engineering) Surveyor -> SAGC. "Quantity surveyor" is a different
// profession (SACQSP), never SAGC.
export const SACNASP_POSITION_RE = /geolog|natural\s+scien|pr\.?\s*sci\.?\s*nat/i;
export const SAGC_POSITION_RE = /(?<!quantity\s)surveyor|geomatic|land\s+survey/i;
// Catalog bodies, by the profession a SANRAL position names. Quantity
// surveyor -> SACQSP (never SAGC); a landscape architect is SACLAP, not SACAP.
export const SACQSP_POSITION_RE = /quantity\s+surveyor|\bQS\b/i;
export const SACAP_POSITION_RE = /(?<!landscape\s)architect(?!ural\s+engineer)/i;
export const SACPLAN_POSITION_RE = /\bplanner\b|town\s+planning|urban\s+planning/i;
export const SACPVP_POSITION_RE = /\bvaluer\b|valuation/i;
export const PSIRA_POSITION_RE = /security\s+(?:officer|guard|manager|supervisor)|\bguards?\b/i;
export const POSITION_BODY_RES: [RequiredBody, RegExp][] = [
  ["SACNASP", SACNASP_POSITION_RE],
  ["SACQSP", SACQSP_POSITION_RE],
  ["SAGC", SAGC_POSITION_RE],
  ["SACAP", SACAP_POSITION_RE],
  ["SACPLAN", SACPLAN_POSITION_RE],
  ["SACPVP", SACPVP_POSITION_RE],
  ["PSIRA", PSIRA_POSITION_RE],
];

export type AskedFor = Record<RequiredBody, string[]>;

/**
 * Which conditional registrations a tender on the system actually asks for,
 * and which tenders (labels to show). Read from each tender's OWN
 * requirements, never assumed:
 *  - SANRAL: tender_requirements.position_description (the tender's SETUP
 *    sheet) naming an Engineering Geologist / Surveyor;
 *  - general tenders: tenders.document_requirements.person_registrations,
 *    which engine/general/requirements.py fills when the tender's documents
 *    require registration with one of these bodies.
 * Only tenders still open (or with no closing date) count. RLS decides which
 * tenders the user can see.
 *
 * Both reads are paginated via fetchAllRows(), not a plain `.select()` -
 * `tenders`/`tender_requirements` are the shared/public tables (0001: "daily
 * discovery pipeline's one feed serves every tenant", readable by every
 * authenticated user regardless of company - confirmed in 0001's own RLS
 * policies, "readable by authenticated users") fed daily by a dozen+
 * discovery scrapers that already return 268-292 rows EACH from a single
 * buyer in this session's own live-tests (System-Status.md).
 *
 * "Still open" is filtered server-side on `closing_date` (`is null or >=
 * 'now'`, the special Postgres timestamptz literal - deliberately NOT a
 * client-side `new Date()`/`Date.now()`, which this file's own "'now' only
 * after the request-time reads" rule below exists to avoid), NEVER on
 * `tenders.status` (Finding 300, 2026-11-09, standing review). That column
 * is a one-time, insert-only computation - every insert site (pursue_
 * discovered_opportunity 0018, manual/private-doc load 0024/0032,
 * government-listing-changes 0051) sets it once from closing_date at that
 * moment and nothing anywhere ever revisits it. Confirmed live in a
 * disposable scratch database: a tender whose closing_date has since
 * passed still reads status='open' forever (no sweep ever flips it), AND a
 * tender whose closing_date was later extended by an accepted corrigendum
 * (accept_tender_update_date(), 0111, which updates closing_date but never
 * status) can keep reading status='closed' even though it is genuinely
 * open again - the exact direction that would have made this function
 * silently UNDER-promote "this tender asks for X registration" for a
 * freshly-reopened tender, the opposite of the "never a false claim that
 * nothing needs it" safety margin this file's own comments elsewhere rely
 * on. `tenders.status` itself is left untouched by this fix - whether to
 * ever maintain it live is a separate, bigger call (System-Status.md
 * standing items).
 *
 * Filtering on closing_date instead of status also fetches a WIDER row set
 * (every tender with a non-null, future-or-open closing_date, not just the
 * subset some insert path happened to tag 'open') - still bounded by
 * fetchAllRows()'s own 20,000-row cap and still well short of PostgREST's
 * 1000-rows-per-page db-max-rows cap that cap exists to page past
 * (lib/supabasePaging.ts, confirmed live 2026-10-23; same bug class as
 * lib/marketPricing.ts PR #111, lib/discoveryPagination.ts,
 * lib/companyReadinessData.ts) - a real but smaller cost than returning a
 * wrong answer for every tender this status drift affects.
 */
export async function registrationsAskedFor(supabase: SupabaseClient): Promise<AskedFor> {
  const out: AskedFor = { SACNASP: [], SAGC: [], SACAP: [], SACPLAN: [], SACQSP: [], SACPVP: [], PSIRA: [] };
  const [{ rows: reqRows, error: reqRowsErr }, { rows: generalRows, error: generalRowsErr }] = await Promise.all([
    fetchAllRows<{ position_code: string; position_description: string | null; tenders: { id: string; contract_no: string | null; title: string | null; status: string; closing_date: string | null }[] }>(
      (from, to) =>
        supabase
          .from("tender_requirements")
          .select("position_code, position_description, tenders!inner(id, contract_no, title, status, closing_date)")
          .or("closing_date.is.null,closing_date.gte.now", { referencedTable: "tenders" })
          // .order("id") - standing QA/robustness review, Finding 550: this
          // read had no `.order()` at all before `.range()`, the same
          // "stable pagination tie-breaker" gap Finding 548 already fixed
          // for send-founder-digest.ts's own fetchAllRows() calls. With no
          // ORDER BY, Postgres/PostgREST make no promise that two separate
          // paginated requests return rows in the same relative order -
          // past 1000 real `tender_requirements` rows (confirmed live
          // elsewhere in this same file's own header comment: "a dozen+
          // discovery scrapers that already return 268-292 rows EACH from
          // a single buyer"), a row past the page boundary can be silently
          // skipped, dropping that tender's own "asks for X registration"
          // label with no error - `tender_requirements.id` is this table's
          // own primary key, always available as a tie-breaker.
          .order("id")
          .range(from, to),
      20_000,
    ),
    fetchAllRows<{ id: string; contract_no: string | null; title: string | null; closing_date: string | null; document_requirements: { person_registrations?: { body: string }[] } | null }>(
      (from, to) =>
        supabase
          .from("tenders")
          .select("id, contract_no, title, closing_date, document_requirements")
          .or("closing_date.is.null,closing_date.gte.now")
          .not("document_requirements->person_registrations", "is", null)
          // Same Finding 550 fix as the tender_requirements read above -
          // `tenders.id` is this table's own primary key.
          .order("id")
          .range(from, to),
      20_000,
    ),
  ]);
  // Standing review, 2026-11-06: 4th sweep blind spot, one layer removed -
  // fetchAllRows() already returns its own `error` alongside `rows`
  // (supabasePaging.ts), but this array-destructure (invisible to the
  // sweep's "const { data" grep either way, same root cause as every
  // other find this pass) threw that signal away without capturing it.
  // Safe direction: a failed read just under-promotes a registration's
  // real demand (fewer "this tender asks for X" badges on the People
  // page), never a false claim that nothing needs it. Logged.
  if (reqRowsErr) console.error("tender_requirements paginated read failed (registrationsAskedFor)", reqRowsErr);
  if (generalRowsErr) console.error("tenders paginated read failed (registrationsAskedFor)", generalRowsErr);
  // "now" only after the (request-time) reads above - Cache Components
  // refuses a current-time value before any dynamic data access.
  //
  // Date-object comparison, not a string compare - `closing_date` is a
  // `timestamptz` and PostgREST returns it with its own explicit numeric
  // UTC offset (e.g. "+02:00" for the SAST-tagged rows gov_sources.py's
  // iso_sast()/process_general_jobs.py's SANRAL intake write, "+00:00"/"Z"
  // for the UTC-tagged rows watch_tender_updates.apply_closing_date() writes
  // straight from a raw OCDS feed) - BOTH conventions are confirmed to
  // genuinely coexist in real `tenders.closing_date` data (Finding 72). A
  // plain `>=` string compare against `new Date().toISOString()` (always
  // "Z") is wrong whenever the two sides carry different offsets, exactly
  // around each day's own SAST-midnight rollover - the same bug class
  // Finding 72 already found and fixed in watch_deadlines.py's closing-day
  // math, just not yet in this file's own "is this tender still open" gate.
  // Same "never a confident wrong answer" rule as isPast()/daysUntil()
  // elsewhere: an unparseable closing_date reads as still open, not
  // silently excluded.
  const nowMs = Date.now();
  const open = (closing: string | null) => {
    if (!closing) return true;
    const t = new Date(closing).getTime();
    return Number.isNaN(t) || t >= nowMs;
  };
  const add = (body: RequiredBody, label: string) => {
    if (!out[body].includes(label)) out[body].push(label);
  };
  type T = { contract_no: string | null; title: string | null; closing_date: string | null };
  const labelOf = (t: T) => t.contract_no || t.title || "a tender";
  for (const r of (reqRows ?? []) as unknown as { position_code: string; position_description: string | null; tenders: T }[]) {
    if (!r.tenders || !open(r.tenders.closing_date)) continue;
    const d = r.position_description ?? "";
    for (const [body, re] of POSITION_BODY_RES) if (re.test(d)) add(body, `${labelOf(r.tenders)} (${r.position_code})`);
  }
  for (const t of (generalRows ?? []) as unknown as (T & { document_requirements: { person_registrations?: { body: string }[] } | null })[]) {
    if (!open(t.closing_date)) continue;
    for (const pr of t.document_requirements?.person_registrations ?? []) {
      if (isRequiredBody(pr.body)) add(pr.body, labelOf(t));
    }
  }
  return out;
}
