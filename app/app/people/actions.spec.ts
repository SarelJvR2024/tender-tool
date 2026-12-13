import { afterEach, describe, expect, it, vi } from "vitest";

// First dedicated test file for app/people/actions.ts - standing review,
// 2026-11-06. applyCvExtraction()'s project source_note embeds "today" as a
// human-readable audit-trail string ("AI-extracted, confirmed <today>"). It
// used a raw `new Date().toISOString().slice(0, 10)` - always UTC, so for
// the 00:00-01:59 SAST window every day (SAST = UTC+2, no DST) it silently
// read one calendar day early, the same established naive-UTC-"today" bug
// class already fixed elsewhere in this codebase (lib/publicHolidays.ts's
// own sastToday()). Low severity (a note string, not a stored date column
// anything does math against), but the same mechanical mistake, fixed the
// same way.
//
// Mocking technique copied from the established convention
// (app/company/registrations/actions.spec.ts and siblings): a sequential
// per-`.from()`-call response queue, a minimal thenable/chainable stub, and
// a mocked `@/lib/supabase/server`/`next/navigation`/`next/cache` - calls the
// real, unmodified exported action, not a reimplementation of its logic.

type Resp = { data: unknown; error: { message: string } | null };

function makeChain(queue: Resp[], insertCalls?: unknown[]) {
  const chain: Record<string, unknown> = {};
  const methods = ["select", "update", "delete", "eq", "order", "single", "is", "in", "limit"];
  for (const m of methods) chain[m] = () => chain;
  chain.insert = (payload: unknown) => {
    insertCalls?.push(payload);
    return chain;
  };
  chain.maybeSingle = () => chain;
  (chain as { then: unknown }).then = (resolve: (r: Resp) => void) => {
    const next = queue.shift();
    resolve(next ?? { data: null, error: null });
  };
  return chain;
}

function makeSupabase(
  fromQueues: Resp[][],
  storageOpts?: { listFiles?: Record<string, { name: string }[]>; uploadError?: { message: string } | null },
  rpcQueue: Resp[] = [],
) {
  let fromCallIndex = 0;
  let rpcCallIndex = 0;
  const insertCalls: unknown[] = [];
  const removeCalls: { bucket: string; paths: string[] }[] = [];
  const uploadCalls: { bucket: string; path: string }[] = [];
  const rpcCalls: { name: string; params: unknown }[] = [];
  return {
    client: {
      auth: { getUser: async () => ({ data: { user: { id: "user-1" } } }) },
      from: () => {
        const queue = fromQueues[fromCallIndex] ?? [];
        fromCallIndex += 1;
        return makeChain(queue, insertCalls);
      },
      // apply_cv_extraction_checked()/apply_my_cv_extraction_checked() (0123)
      // moved the read-gate-write sequence into one locked Postgres
      // transaction - from this TS-level mock's point of view that's a
      // single rpc() call, queued the same way .from() responses are.
      rpc: async (name: string, params: unknown) => {
        rpcCalls.push({ name, params });
        const next = rpcQueue[rpcCallIndex] ?? { data: null, error: null };
        rpcCallIndex += 1;
        return next;
      },
      storage: {
        from: (bucket: string) => ({
          list: async (path: string) => ({ data: storageOpts?.listFiles?.[path] ?? [], error: null }),
          upload: async (path: string) => {
            uploadCalls.push({ bucket, path });
            return { data: { path }, error: storageOpts?.uploadError ?? null };
          },
          remove: async (paths: string[]) => {
            removeCalls.push({ bucket, paths });
            return { data: null, error: null };
          },
        }),
      },
    },
    insertCalls,
    removeCalls,
    uploadCalls,
    rpcCalls,
  };
}

const supabaseState: { current: ReturnType<typeof makeSupabase>["client"] | null } = { current: null };

vi.mock("@/lib/supabase/server", () => ({
  createClient: async () => supabaseState.current,
}));

class RedirectSignal extends Error {
  url: string;
  constructor(url: string) {
    super("NEXT_REDIRECT");
    this.url = url;
  }
}

vi.mock("next/navigation", () => ({
  redirect: (url: string) => {
    throw new RedirectSignal(url);
  },
}));

vi.mock("next/cache", () => ({
  revalidatePath: () => {},
}));

// Fixed sentinel so the test can assert the real sastToday() helper was
// actually used, not a coincidentally-matching raw UTC date.
vi.mock("@/lib/publicHolidays", () => ({
  sastToday: () => "2099-01-01",
}));

function formDataWith(fields: Record<string, string>): FormData {
  const fd = new FormData();
  for (const [k, v] of Object.entries(fields)) fd.set(k, v);
  return fd;
}

async function expectRedirect(p: Promise<unknown>): Promise<string> {
  try {
    await p;
    throw new Error("expected a redirect, action returned normally");
  } catch (e) {
    if (e instanceof RedirectSignal) return e.url;
    throw e;
  }
}

afterEach(() => {
  vi.resetModules();
  supabaseState.current = null;
});

const pendingExtraction = {
  data: {
    id: "extraction-1",
    person_id: "person-1",
    review_status: "pending_review",
    proposed: { person: {}, projects: [{}] },
    cv_upload_id: "upload-1",
    cv_uploads: { original_filename: "cv.pdf" },
  },
  error: null,
};

describe("applyCvExtraction - source_note's 'today' is SAST-anchored, not a naive UTC date", () => {
  it("stamps the project's source_note from sastToday(), not new Date().toISOString().slice(0, 10)", async () => {
    const { client, rpcCalls } = makeSupabase(
      [
        [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId's company_members lookup
        [pendingExtraction], // cv_extraction_results select
        [{ data: [{ id: "existing-job" }], error: null }], // queueStandardCvs' own "already queued" check - skips the insert branch entirely
      ],
      undefined,
      [{ data: null, error: null }], // apply_cv_extraction_checked (0123) - succeeds
    );
    supabaseState.current = client;

    const { applyCvExtraction } = await import("./actions");

    const fd = formDataWith({
      person_id: "person-1",
      extraction_id: "extraction-1",
      p0_use: "on",
      p0_client_and_number: "City of Tshwane / C-123",
    });
    const url = await expectRedirect(applyCvExtraction(fd));

    expect(url).toContain("/people/person-1");
    expect(url).not.toContain("error=");

    expect(rpcCalls).toHaveLength(1);
    expect(rpcCalls[0].name).toBe("apply_cv_extraction_checked");
    const params = rpcCalls[0].params as { p_project_rows: Array<{ source_note: string }> };
    expect(params.p_project_rows).toHaveLength(1);
    expect(params.p_project_rows[0].source_note).toContain("confirmed 2099-01-01");
  });
});

// savePerson() edit path - "plain update twin" shape (no destructive
// consequence, but a real silent-false-success): `supabase.from("people").
// update(row).eq("id", id)` checked only `error`. Found alongside this
// pass's own deletePerson() re-read (standing review, 2026-11-06).
describe("savePerson - edit path, membership revoked mid-request (update matches zero rows)", () => {
  it("does not report success when the update matches zero rows", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: { ecsa_level: null, highest_level: null }, error: null }], // current-value read (ecsa_level/highest_level changed-value check)
      [{ data: null, error: null }], // people update().select("id").maybeSingle() - 0 rows
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1", name: "Jane Doe" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).not.toBe("/people/person-1");
    expect(url).toContain("/people/person-1?error=");
  });
});

describe("savePerson - edit path, real update still succeeds", () => {
  it("saves normally and redirects to the person's page", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { ecsa_level: null, highest_level: null }, error: null }], // current-value read (ecsa_level/highest_level changed-value check)
      [{ data: { id: "person-1" }, error: null }], // real match
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1", name: "Jane Doe" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toBe("/people/person-1");
  });
});

// Finding 218 (standing review, 2026-11-08) - generalizing Finding 217's shape
// ("a hard-validation gate checks only PART of what it should, because a
// same-purpose sibling was hardened and this one wasn't told") across every
// "is this a real X" validator in the codebase. people.id_number is, per
// 0001_init_schema.sql's own column comment, "a South African ID number" -
// the exact same real-world field company_principals.id_number is (0050),
// whose own save path, savePrincipal() (app/company/principals/actions.ts),
// already hard-gates with isValidSaId() ("That ID number isn't a valid
// 13-digit South African ID number."). savePerson() had NO validation on
// id_number at all - not a digit-count check, not isValidSaId(), nothing -
// so a value the sibling gate already correctly refuses sailed straight onto
// people.id_number, from which it is later printed verbatim onto real
// government tender forms (engine/fill_tender.py, engine/fill_conventional.py,
// engine/general/fill_flat_pdf.py's SBD4 "representative_id_number") and onto
// the person's generated CV (engine/cv/generate_cv.py's "ID Number:" line).
describe("savePerson - id_number is validated the same way its sibling savePrincipal() already does (Finding 218)", () => {
  it("refuses to save a person whose id_number isn't a real South African ID number", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    // "abc123def0123" is not 13 digits at all; isValidSaId() (run live, see
    // this finding's own write-up) correctly returns false for it.
    const fd = formDataWith({ id: "new", name: "Jane Doe", id_number: "abc123def0123" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/new?error=");
    expect(url).toContain(encodeURIComponent("valid 13-digit South African ID number"));
    expect(insertCalls).toHaveLength(0);
  });

  it("still saves normally when id_number is a genuinely valid South African ID number", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "person-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    // "8601205135087" is genuinely valid per isValidSaId() (Luhn-correct,
    // plausible 1986-01-20 birth date, citizenship digit 0) - the same
    // fixture engine/cv/process_cv_jobs.py already uses as its own "Test
    // Person".
    const fd = formDataWith({ id: "new", name: "Jane Doe", id_number: "8601205135087" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toBe("/people/person-1");
    expect(insertCalls).toHaveLength(1);
  });

  it("still allows leaving id_number blank (not every person needs one on file)", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "person-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "new", name: "Jane Doe" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toBe("/people/person-1");
    expect(insertCalls).toHaveLength(1);
  });
});

// Finding 478 (standing solution-architect review): Finding 466 switched
// people/[id]/page.tsx's ecsa_level/highest_level inputs to a <select>
// constrained to ECSA_LEVELS/QUALIFICATION_LEVELS, but deliberately left
// savePerson() itself with no server-side check at all (documented reason:
// a hard rejection would also break an UNCHANGED legacy non-canonical
// value's own fallback-option round-trip). Finding 467 then added the
// server-side check to savePerson()'s own self-service twin,
// saveMyDetails(), but never back to this function. A direct POST (a
// Server Action may never trust the browser's own <select>) could still
// set either column to any string, which engine/sanral_fill.py's
// set_dropdown_for() later hard-fails a real pack build on. Fixed with the
// same changed-value carve-out Finding 466's write-up described but never
// built, so the legacy round-trip Finding 466 was protecting still works.
describe("savePerson - ecsa_level/highest_level are validated against SANRAL's own option lists for a CHANGED value, mirroring saveMyDetails() (Finding 478)", () => {
  it("refuses a changed, non-canonical ecsa_level (direct POST bypassing the <select>)", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: { ecsa_level: "Professional Engineer", highest_level: null }, error: null }], // current-value read
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1", name: "Jane Doe", ecsa_level: "Pr Eng" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent("ECSA level: choose one of SANRAL's options."));
  });

  it("refuses a changed, non-canonical highest_level (direct POST bypassing the <select>)", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { ecsa_level: null, highest_level: "Masters Degree" }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1", name: "Jane Doe", highest_level: "Honours degree-ish" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent("Highest qualification level: choose one of SANRAL's options."));
  });

  it("still allows resubmitting the SAME non-canonical ecsa_level already on file (the fallback-option round-trip Finding 466 protects)", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { ecsa_level: "Pr Eng", highest_level: null }, error: null }], // legacy, non-canonical, already stored
      [{ data: { id: "person-1" }, error: null }], // update succeeds
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    // Same value as currently on file (what the <select>'s own fallback
    // <option> re-submits when the admin edits this form for an unrelated
    // field, e.g. just a phone number) - must not be rejected.
    const fd = formDataWith({ id: "person-1", name: "Jane Doe", ecsa_level: "Pr Eng" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toBe("/people/person-1");
  });

  it("still saves normally for a genuinely canonical new ecsa_level/highest_level", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { ecsa_level: null, highest_level: null }, error: null }],
      [{ data: { id: "person-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({
      id: "person-1",
      name: "Jane Doe",
      ecsa_level: "Professional Engineer",
      highest_level: "Masters Degree",
    });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toBe("/people/person-1");
  });

  it("validates a brand-new person's ecsa_level too (no legacy value to protect)", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId - insert path skips the current-value read entirely
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "new", name: "Jane Doe", ecsa_level: "Pr Eng" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/new?error=");
    expect(url).toContain(encodeURIComponent("ECSA level: choose one of SANRAL's options."));
    expect(insertCalls).toHaveLength(0);
  });
});

// Finding 481 (standing solution-architect review): savePerson()'s own
// manual "add/edit person" form had NO server-side format check at all on
// ecsa_date/sacpcmp_date/highest_graduated/initial_graduated - unlike this
// exact 4-column set's own sibling writer, applyCvExtraction()'s per-field
// confirm loop above, which already refuses a malformed value for every
// EXTRACTED_PERSON_FIELDS entry whose `kind` is "date" (`if (v && f.kind ===
// "date" && !ISO_DATE.test(v)) back(...)`) - and that list names exactly
// these four people columns as "date" fields (lib/cvExtraction.ts). People's
// own edit page only ever renders these as `<input type="date">`
// (people/[id]/page.tsx), but per this file's own established rule for every
// sibling of this shape (id_number, Finding 218; ecsa_level/highest_level,
// Finding 478; start_date/end_date, Finding 479) a Server Action may never
// trust that alone - a direct POST can still submit any string. All four are
// then written straight onto a real SANRAL Form B2.1 experience row via
// engine/fill_tender.py/engine/fill_conventional.py's own
// `wb.set_date(T, ..., q["ecsa_date"])` etc. (engine/sanral_fill.py's
// `set_date()`), which only accepts a strict YYYY-MM-DD string and raises a
// ValueError naming the cell and the bad value for anything else - so a
// garbage date typed here (bypassing the date picker) used to save silently
// and only surface much later as a confusing real-pack-build failure instead
// of an immediate, actionable one at the point of entry.
describe("savePerson - ecsa_date/sacpcmp_date/highest_graduated/initial_graduated are validated as real yyyy-mm-dd dates, mirroring applyCvExtraction()'s per-field check (Finding 481)", () => {
  it("refuses a malformed ecsa_date", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: { ecsa_level: null, highest_level: null }, error: null }], // current-value read (ecsa_level/highest_level changed-value check)
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1", name: "Jane Doe", ecsa_date: "15/03/2020" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent('isn\'t a date (yyyy-mm-dd)'));
    expect(insertCalls).toHaveLength(0);
  });

  it("refuses a malformed sacpcmp_date", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { ecsa_level: null, highest_level: null }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1", name: "Jane Doe", sacpcmp_date: "not a date" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent('"not a date" isn\'t a date'));
    expect(insertCalls).toHaveLength(0);
  });

  it("refuses a malformed highest_graduated", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { ecsa_level: null, highest_level: null }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1", name: "Jane Doe", highest_graduated: "2020/01/01" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent('isn\'t a date (yyyy-mm-dd)'));
    expect(insertCalls).toHaveLength(0);
  });

  it("refuses a malformed initial_graduated", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // insert path (id="new") skips the current-value read
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "new", name: "Jane Doe", initial_graduated: "garbage" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/new?error=");
    expect(url).toContain(encodeURIComponent('"garbage" isn\'t a date'));
    expect(insertCalls).toHaveLength(0);
  });

  it("still saves normally with genuinely valid yyyy-mm-dd dates for all four fields", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "person-1" }, error: null }], // insert
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({
      id: "new",
      name: "Jane Doe",
      ecsa_date: "2005-04-12",
      sacpcmp_date: "2006-05-13",
      highest_graduated: "2000-12-01",
      initial_graduated: "1998-11-01",
    });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toBe("/people/person-1");
    expect(insertCalls).toHaveLength(1);
  });

  it("still allows leaving all four date fields blank", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "person-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "new", name: "Jane Doe" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toBe("/people/person-1");
    expect(insertCalls).toHaveLength(1);
  });
});

// Finding 483 (standing solution-architect review): Finding 481's own loop
// above swept only 4 of this form's 8 real `type="date"` inputs that write
// straight onto `people` - it missed ecsa_expiry/sacpcmp_expiry
// (people/[id]/page.tsx lines ~541/547) and sacnasp_expiry/sagc_expiry (the
// same file's ConditionalRegistration component, `name={`${key}_expiry`}`,
// line ~224). None of these four has a CV-extraction sibling at all
// (lib/cvExtraction.ts's EXTRACTED_PERSON_FIELDS has no entry for any of
// them), so nothing anywhere ever validated them. Confirmed real and
// reachable: engine/cv/generate_cv.py prints each one verbatim onto the
// person's generated CV ("ECSA registration expiry:", etc. -
// `q.get("ecsa_expiry") or "MISSING"`, no date parsing at all), and
// app/lib/tenderCompliance.ts's checkRegistration() feeds
// sacpcmp_expiry/sacnasp_expiry/sagc_expiry straight into
// registrationValidity() for the real compliance check shown on Pack
// Review/Submission Plan - so a garbage value here doesn't just fail late
// at pack-build time like the sibling four above, it saves silently and
// then prints verbatim on an actual generated CV document.
describe("savePerson - ecsa_expiry/sacpcmp_expiry/sacnasp_expiry/sagc_expiry are validated as real yyyy-mm-dd dates too (Finding 483)", () => {
  it("refuses a malformed ecsa_expiry", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { ecsa_level: null, highest_level: null }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1", name: "Jane Doe", ecsa_expiry: "15/03/2030" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent('ECSA registration expiry: "15/03/2030" isn\'t a date (yyyy-mm-dd).'));
    expect(insertCalls).toHaveLength(0);
  });

  it("refuses a malformed sacpcmp_expiry", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { ecsa_level: null, highest_level: null }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1", name: "Jane Doe", sacpcmp_expiry: "not a date" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent('SACPCMP registration expiry: "not a date" isn\'t a date'));
    expect(insertCalls).toHaveLength(0);
  });

  it("refuses a malformed sacnasp_expiry", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "new", name: "Jane Doe", sacnasp_expiry: "garbage" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/new?error=");
    expect(url).toContain(encodeURIComponent('SACNASP registration expiry: "garbage" isn\'t a date'));
    expect(insertCalls).toHaveLength(0);
  });

  it("refuses a malformed sagc_expiry", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "new", name: "Jane Doe", sagc_expiry: "2030-13-40bad" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toContain("/people/new?error=");
    expect(url).toContain(encodeURIComponent('SAGC registration expiry: "2030-13-40bad" isn\'t a date'));
    expect(insertCalls).toHaveLength(0);
  });

  it("still saves normally with genuinely valid yyyy-mm-dd dates for all four expiry fields", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "person-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({
      id: "new",
      name: "Jane Doe",
      ecsa_expiry: "2030-04-12",
      sacpcmp_expiry: "2030-05-13",
      sacnasp_expiry: "2030-06-01",
      sagc_expiry: "2030-07-01",
    });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toBe("/people/person-1");
    expect(insertCalls).toHaveLength(1);
  });

  it("still allows leaving all four expiry fields blank", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "person-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { savePerson } = await import("./actions");

    const fd = formDataWith({ id: "new", name: "Jane Doe" });
    const url = await expectRedirect(savePerson(fd));

    expect(url).toBe("/people/person-1");
    expect(insertCalls).toHaveLength(1);
  });
});

// Finding 432 (standing solution-architect review, 2026-11-11): the SAME
// column this Finding-218/219 block above already hard-gates with
// isValidSaId() for the manual savePerson() edit path has a SECOND write
// path - applyCvExtraction()'s own id_number row (EXTRACTED_PERSON_FIELDS,
// kind "secret") - rendered as a plain editable text input
// (people/[id]/cv-review.tsx's ValueInput, type="password") that a reviewer
// can freely retype before ticking "use" and saving, with no check of any
// kind on what they typed. Finding 219's own write-up explicitly concluded
// "the CV-extraction AUTOMATED write path ... is NOT affected" - true only
// of the value the AI itself proposes (extract_cv_fields.py's own
// _plausible_sa_id() already gates that); nobody checked the human-edited
// override, which bypasses that gate entirely and reaches the exact same
// people.id_number column printed verbatim onto real government tender
// forms and generated CVs.
describe("applyCvExtraction - id_number is validated via isValidSaId(), the same gate savePerson() already has (Finding 432)", () => {
  it("refuses a ticked id_number that isn't a real South African ID number", async () => {
    const { client, rpcCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [pendingExtraction], // cv_extraction_results select
    ]);
    supabaseState.current = client;

    const { applyCvExtraction } = await import("./actions");

    const fd = formDataWith({
      person_id: "person-1",
      extraction_id: "extraction-1",
      use_id_number: "on",
      f_id_number: "abc123def0123",
    });
    const url = await expectRedirect(applyCvExtraction(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent("valid 13-digit South African ID number"));
    expect(rpcCalls).toHaveLength(0);
  });

  it("still saves normally when the ticked id_number is genuinely valid", async () => {
    const { client, rpcCalls } = makeSupabase(
      [
        [{ data: { company_id: "company-1" }, error: null }],
        [pendingExtraction],
        [{ data: [{ id: "existing-job" }], error: null }], // queueStandardCvs - already queued, skip insert
      ],
      undefined,
      [{ data: null, error: null }],
    );
    supabaseState.current = client;

    const { applyCvExtraction } = await import("./actions");

    const fd = formDataWith({
      person_id: "person-1",
      extraction_id: "extraction-1",
      use_id_number: "on",
      f_id_number: "8601205135087",
    });
    const url = await expectRedirect(applyCvExtraction(fd));

    expect(url).toContain("/people/person-1");
    expect(url).not.toContain("error=");
    expect(rpcCalls).toHaveLength(1);
    const params = rpcCalls[0].params as { p_person_fields: Record<string, string> };
    expect(params.p_person_fields).toEqual({ id_number: "8601205135087" });
  });
});

// applyCvExtraction()'s own people-update/projects-insert/mark-applied
// sequence used to be three separate, unlocked writes, the last of which
// never re-checked review_status in its own .eq() chain - a genuine two-
// concurrent-invocations race (double-click, two tabs on the same pending
// review card) that silently duplicated real `projects` rows with no error
// to either caller, found by the standing review's own systematic sweep of
// Server Actions for the Finding-178/180 read-then-write/TOCTOU-gate shape
// (2026-11-07). Moved into one locked SQL transaction
// (apply_cv_extraction_checked, 0123) - from this TS-level mock's point of
// view, the people update / projects insert / mark-applied write is now a
// single rpc() call, and any failure path (the row no longer pending_review,
// the caller no longer a company member, a genuine DB error) comes back as
// one rpc error instead of three separately-checked zero-row writes.
const extractionTickedPersonField = {
  person_id: "person-1",
  extraction_id: "extraction-1",
  use_ecsa_level: "on",
  f_ecsa_level: "Professional Engineer",
};

describe("applyCvExtraction - apply_cv_extraction_checked rpc reports a failure", () => {
  it("does not report success, and does not go on to queue standard CVs", async () => {
    const { client, rpcCalls } = makeSupabase(
      [
        [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
        [pendingExtraction], // cv_extraction_results select
      ],
      undefined,
      [{ data: null, error: { message: "These extracted fields were already saved or discarded." } }],
    );
    supabaseState.current = client;

    const { applyCvExtraction } = await import("./actions");
    const url = await expectRedirect(applyCvExtraction(formDataWith(extractionTickedPersonField)));

    expect(url).not.toContain("cv_applied=");
    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent("already saved or discarded"));
    // queueStandardCvs() must not run at all once the rpc itself failed -
    // no further .from() call beyond the two reads above.
    expect(rpcCalls).toHaveLength(1);
  });
});

describe("applyCvExtraction - apply_cv_extraction_checked rpc succeeds", () => {
  it("succeeds normally and passes the ticked person fields through to the rpc call", async () => {
    const { client, rpcCalls } = makeSupabase(
      [
        [{ data: { company_id: "company-1" }, error: null }],
        [pendingExtraction],
        [{ data: [{ id: "existing-job" }], error: null }], // queueStandardCvs' "already queued" check
      ],
      undefined,
      [{ data: null, error: null }],
    );
    supabaseState.current = client;

    const { applyCvExtraction } = await import("./actions");
    const url = await expectRedirect(applyCvExtraction(formDataWith(extractionTickedPersonField)));

    expect(url).toContain("/people/person-1?cv_applied=");
    expect(url).not.toContain("error=");
    expect(rpcCalls).toHaveLength(1);
    expect(rpcCalls[0].name).toBe("apply_cv_extraction_checked");
    const params = rpcCalls[0].params as { p_person_fields: Record<string, string> };
    expect(params.p_person_fields).toEqual({ ecsa_level: "Professional Engineer" });
  });
});

// queueStandardCvs()'s own "already queued?" check (called from
// applyCvExtraction()) had no error capture - standing review, 2026-11-06.
// Unlike requestTenderCv()'s equivalent dedupe check, this one has NO
// database-level unique-index backstop (migration 0075 deliberately scoped
// its index to tender-specific requests only), so a transient read failure
// here used to fall through to "nothing pending" and queue a second,
// duplicate set of 4 standard-CV jobs. Now fails closed instead.
describe("applyCvExtraction - queueStandardCvs' own pending-check read fails", () => {
  it("does not queue a duplicate set of standard CVs, and reports the failure rather than silently proceeding", async () => {
    const { client, insertCalls } = makeSupabase(
      [
        [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
        [pendingExtraction], // cv_extraction_results select
        [{ data: null, error: { message: "read failed" } }], // queueStandardCvs' own pending check - errors
      ],
      undefined,
      [{ data: null, error: null }], // apply_cv_extraction_checked - succeeds
    );
    supabaseState.current = client;

    const { applyCvExtraction } = await import("./actions");

    const url = await expectRedirect(applyCvExtraction(formDataWith(extractionTickedPersonField)));

    expect(url).toContain("/people/person-1?error=");
    expect(url).not.toContain("cv_applied=");
    // No generated_cvs insert should have happened - the pending-check's own
    // read failure must not be treated as "nothing pending, go ahead".
    expect(insertCalls).toHaveLength(0);
  });
});

describe("discardCvExtraction - matches zero rows (revoked mid-request, or already moved on)", () => {
  it("does not redirect as if the discard happened", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: null, error: null }], // update().select("id").maybeSingle() - zero-row match
    ]);
    supabaseState.current = client;

    const { discardCvExtraction } = await import("./actions");
    const url = await expectRedirect(discardCvExtraction(formDataWith({ person_id: "person-1", extraction_id: "extraction-1" })));

    expect(url).toContain("/people/person-1?error=");
  });
});

describe("discardCvExtraction - real update still succeeds", () => {
  it("redirects back to the person's page with no error when the discard genuinely matches", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "extraction-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { discardCvExtraction } = await import("./actions");
    const url = await expectRedirect(discardCvExtraction(formDataWith({ person_id: "person-1", extraction_id: "extraction-1" })));

    expect(url).toBe("/people/person-1");
  });
});

describe("retryCvExtraction - matches zero rows (membership revoked mid-request, or already moved on)", () => {
  it("does not redirect as if the retry was queued", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: null, error: null }], // update().select("id").maybeSingle() - zero-row match
    ]);
    supabaseState.current = client;

    const { retryCvExtraction } = await import("./actions");
    const url = await expectRedirect(
      retryCvExtraction(formDataWith({ person_id: "person-1", cv_upload_id: "upload-1" })),
    );

    expect(url).toContain("/people/person-1?error=");
  });
});

describe("retryCvExtraction - real update still succeeds", () => {
  it("redirects back to the person's page with no error when the retry genuinely matches", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "upload-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { retryCvExtraction } = await import("./actions");
    const url = await expectRedirect(
      retryCvExtraction(formDataWith({ person_id: "person-1", cv_upload_id: "upload-1" })),
    );

    expect(url).toBe("/people/person-1");
  });
});

// Finding 479 (standing solution-architect review): saveProject()'s own
// manual "add project" form had NO server-side format check on start_date/
// end_date at all - unlike this exact column pair's sibling writer,
// applyCvExtraction()'s own per-project confirm loop, which already refuses
// a malformed date for the SAME two projects.start_date/end_date columns
// (ISO_DATE.test()). people/[id]/page.tsx only ever renders these as
// `<input type="date">`, but a Server Action may never trust that alone -
// the same rule already established for this file's other sibling gaps
// (id_number, ecsa_level/highest_level).
describe("saveProject - start_date/end_date are validated as real yyyy-mm-dd dates, mirroring applyCvExtraction()'s per-project check (Finding 479)", () => {
  it("refuses a malformed start_date", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
    ]);
    supabaseState.current = client;

    const { saveProject } = await import("./actions");

    const fd = formDataWith({ person_id: "person-1", client_and_number: "Client A/123", start_date: "15/03/2020" });
    const url = await expectRedirect(saveProject(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent('isn\'t a date (yyyy-mm-dd)'));
    expect(insertCalls).toHaveLength(0);
  });

  it("refuses a malformed end_date", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
    ]);
    supabaseState.current = client;

    const { saveProject } = await import("./actions");

    const fd = formDataWith({ person_id: "person-1", client_and_number: "Client A/123", end_date: "not a date" });
    const url = await expectRedirect(saveProject(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent('"not a date" isn\'t a date'));
    expect(insertCalls).toHaveLength(0);
  });

  it("still saves normally with genuinely valid yyyy-mm-dd dates", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: null, error: null }], // projects insert
    ]);
    supabaseState.current = client;

    const { saveProject } = await import("./actions");

    const fd = formDataWith({
      person_id: "person-1",
      client_and_number: "Client A/123",
      start_date: "2020-01-01",
      end_date: "2021-06-30",
    });
    const url = await expectRedirect(saveProject(fd));

    expect(url).toBe("/people/person-1");
    expect(insertCalls).toHaveLength(1);
  });

  it("still allows leaving both dates blank", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: null, error: null }],
    ]);
    supabaseState.current = client;

    const { saveProject } = await import("./actions");

    const fd = formDataWith({ person_id: "person-1", client_and_number: "Client A/123" });
    const url = await expectRedirect(saveProject(fd));

    expect(url).toBe("/people/person-1");
    expect(insertCalls).toHaveLength(1);
  });
});

// deleteProject() used to check NOTHING at all on the delete - not even
// `error` (the same "worst instance" shape experience/actions.ts's
// deleteExperience() had before its own fix). No destructive consequence
// (projects have no attached storage file), so this only needs an `error`
// check, not a full rows-matched gate.
describe("deleteProject - the delete's own error is now actually checked", () => {
  it("surfaces a real delete error instead of silently reporting success", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: null, error: { message: "boom" } }], // projects delete fails
    ]);
    supabaseState.current = client;

    const { deleteProject } = await import("./actions");

    const fd = formDataWith({ project_id: "project-1", person_id: "person-1" });
    const url = await expectRedirect(deleteProject(fd));

    expect(url).toContain("/people/person-1?error=");
  });

  it("still redirects cleanly when the delete genuinely succeeds", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: null, error: null }],
    ]);
    supabaseState.current = client;

    const { deleteProject } = await import("./actions");

    const fd = formDataWith({ project_id: "project-1", person_id: "person-1" });
    const url = await expectRedirect(deleteProject(fd));

    expect(url).toBe("/people/person-1");
  });
});

// deletePerson() - reordered 2026-11-06. Previously the row delete ran LAST,
// checked only by `error`, AFTER every CV/generated-CV/registration-
// certificate storage file had already been unconditionally destroyed. A
// membership-revoked-mid-request race (another admin's removeMember(), 0114,
// at any point during this function's own earlier reads/listings - a real,
// multi-round-trip window, not a narrow one) meant PostgREST's real "0 rows,
// error: null" response on that final delete went undetected, while every
// real file this person's rows pointed at was already gone and the person
// row itself was never actually deleted. The delete now runs FIRST, checked
// with `.select("id").maybeSingle()`, and all storage removal is gated on it
// having actually matched.
describe("deletePerson - membership revoked mid-request (people delete matches zero rows)", () => {
  it("does not report success and does not delete any of this person's files", async () => {
    const { client, removeCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: { id: "person-1" }, error: null }], // up-front existence check
      [{ data: [{ storage_path: "company-1/people/person-1/uploads/cv1.pdf" }], error: null }], // cv_uploads select
      [{ data: [], error: null }], // generated_cvs select
      [{ data: [{ storage_path: "company-1/registrations/person-1/cert.pdf" }], error: null }], // held_registrations select
      [{ data: null, error: null }], // people delete().select("id").maybeSingle() - membership revoked -> 0 rows
    ]);
    supabaseState.current = client;

    const { deletePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1" });
    const url = await expectRedirect(deletePerson(fd));

    expect(url).not.toBe("/people");
    expect(url).toContain("/people/person-1?error=");
    // Nothing should have been removed from storage - the row was never
    // actually deleted.
    expect(removeCalls).toHaveLength(0);
  });
});

describe("deletePerson - real delete still succeeds", () => {
  it("deletes the person and then cleans up all of their real files", async () => {
    const { client, removeCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "person-1" }, error: null }],
      [{ data: [{ storage_path: "company-1/people/person-1/uploads/cv1.pdf" }], error: null }],
      [{ data: [], error: null }],
      [{ data: [{ storage_path: "company-1/registrations/person-1/cert.pdf" }], error: null }],
      [{ data: { id: "person-1" }, error: null }], // real match
    ]);
    supabaseState.current = client;

    const { deletePerson } = await import("./actions");

    const fd = formDataWith({ id: "person-1" });
    const url = await expectRedirect(deletePerson(fd));

    expect(url).toBe("/people");
    const cvRemove = removeCalls.find((c) => c.bucket === "cv-documents");
    const regRemove = removeCalls.find((c) => c.bucket === "company-documents");
    expect(cvRemove?.paths).toContain("company-1/people/person-1/uploads/cv1.pdf");
    expect(regRemove?.paths).toContain("company-1/registrations/person-1/cert.pdf");
  });
});

// Finding 325: saveRoleEligibility()'s own toRemove delete had the same
// "plain delete twin discards a zero-row RLS match" bug as this bug class's
// other confirmed sites (officeActions.ts's deleteCompanyOffice(),
// comment-actions.ts's deleteTenderComment(), etc.) - "person_role_eligibility:
// tenant isolation" (migration 0016) is `using (is_company_member(company_id))`,
// the same USING-only, re-evaluated-at-write-time shape. Every matched row
// shares the same company_id, so the race is all-or-nothing: the delete
// either removes every role_code in toRemove, or (membership revoked
// mid-request) none of them - never a partial match.
describe("saveRoleEligibility - membership revoked mid-request (person_role_eligibility delete matches zero rows)", () => {
  it("does not report success when the delete matches zero rows", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: [{ role_code: "position_a" }, { role_code: "position_b" }], error: null }], // current read
      [{ data: [], error: null }], // delete(...).select("role_code") - zero-row RLS match
    ]);
    supabaseState.current = client;

    const { saveRoleEligibility } = await import("./actions");

    // Unchecking position_b only - toRemove = ["position_b"], toAdd = [].
    const fd = formDataWith({ person_id: "person-1", role_code: "position_a" });
    const url = await expectRedirect(saveRoleEligibility(fd));

    expect(url).not.toContain("roles_saved=1");
    expect(url).toContain("/people/person-1?error=");
  });
});

describe("saveRoleEligibility - real delete still succeeds", () => {
  it("saves normally when the delete genuinely matches every removed row", async () => {
    const { client } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: [{ role_code: "position_a" }, { role_code: "position_b" }], error: null }],
      [{ data: [{ role_code: "position_b" }], error: null }], // real match
    ]);
    supabaseState.current = client;

    const { saveRoleEligibility } = await import("./actions");

    const fd = formDataWith({ person_id: "person-1", role_code: "position_a" });
    const url = await expectRedirect(saveRoleEligibility(fd));

    expect(url).toBe("/people/person-1?roles_saved=1");
  });
});

// Finding 569: held_registrations.expiry_date feeds validityAtClosing() (via
// registrationValidity(), tenderCompliance.ts) with no ISO_DATE write-side
// guard at either of its two real writers - this one, and
// /company/registrations/actions.ts's saveHeldRegistration(), fixed
// identically in the same pass. Every OTHER real caller of
// validityAtClosing()/registrationValidity() reads a companies'/people's own
// expiry column, all already covered by Findings 466-483; held_registrations
// was the one gap left.
describe("addPersonCatalogRegistration - expiry_date is validated as a real yyyy-mm-dd date, mirroring Findings 479-483 (Finding 569)", () => {
  it("refuses a malformed expiry_date", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: { id: "regtype-1" }, error: null }], // registration_types select
    ]);
    supabaseState.current = client;

    const { addPersonCatalogRegistration } = await import("./actions");

    const fd = formDataWith({ person_id: "person-1", slug: "sacap", expiry_date: "not-a-date" });
    const url = await expectRedirect(addPersonCatalogRegistration(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(url).toContain(encodeURIComponent('"not-a-date" isn\'t a date'));
    expect(insertCalls).toHaveLength(0);
  });

  it("still saves normally with a genuinely valid yyyy-mm-dd expiry_date", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "regtype-1" }, error: null }],
      [{ data: null, error: null }], // held_registrations insert
    ]);
    supabaseState.current = client;

    const { addPersonCatalogRegistration } = await import("./actions");

    const fd = formDataWith({ person_id: "person-1", slug: "sacap", expiry_date: "2030-06-30" });
    const url = await expectRedirect(addPersonCatalogRegistration(fd));

    expect(url).toBe("/people/person-1#registrations-asked");
    expect(insertCalls).toHaveLength(1);
  });

  it("still allows leaving expiry_date blank", async () => {
    const { client, insertCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }],
      [{ data: { id: "regtype-1" }, error: null }],
      [{ data: null, error: null }],
    ]);
    supabaseState.current = client;

    const { addPersonCatalogRegistration } = await import("./actions");

    const fd = formDataWith({ person_id: "person-1", slug: "sacap" });
    const url = await expectRedirect(addPersonCatalogRegistration(fd));

    expect(url).toBe("/people/person-1#registrations-asked");
    expect(insertCalls).toHaveLength(1);
  });
});

// Finding 422: uploadCv()/createPersonWithCv()/attachCvToPerson() (the
// latter shared by bulkUploadCvs()) each upload the CV file to the
// cv-documents bucket FIRST, then insert the cv_uploads row that is
// supposed to record it. Before this fix, none of the three cleaned up the
// already-uploaded file when that insert failed (a transient Supabase
// error, or an RLS/FK failure - e.g. the person being deleted by someone
// else between page load and this submit) - the file was orphaned in
// Storage forever, exactly the same bug class already fixed at
// app/app/tenders/new/actions.ts (Finding 391) and in the three
// process_*_jobs.py pack/CV bridges (Findings 396-398), just never swept
// into this file's own three CV-upload sites.
describe("uploadCv - cv_uploads insert fails after the file already uploaded (Finding 422)", () => {
  it("removes the orphaned file from storage instead of leaving it there forever", async () => {
    const { client, uploadCalls, removeCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: null, error: { message: "insert failed" } }], // cv_uploads insert
    ]);
    supabaseState.current = client;

    const { uploadCv } = await import("./actions");

    const fd = new FormData();
    fd.set("person_id", "person-1");
    fd.set("mode", "as_is");
    fd.set("file", new File(["cv-bytes"], "cv.pdf", { type: "application/pdf" }));

    const url = await expectRedirect(uploadCv(fd));

    expect(url).toContain("/people/person-1?error=");
    expect(uploadCalls).toHaveLength(1);
    expect(uploadCalls[0].bucket).toBe("cv-documents");
    expect(removeCalls).toHaveLength(1);
    expect(removeCalls[0]).toEqual({ bucket: "cv-documents", paths: [uploadCalls[0].path] });
  });
});

describe("createPersonWithCv - cv_uploads insert fails after the file already uploaded (Finding 422)", () => {
  it("removes the orphaned file from storage instead of leaving it there forever", async () => {
    const { client, uploadCalls, removeCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: { id: "person-new-1" }, error: null }], // people insert - succeeds
      [{ data: null, error: { message: "insert failed" } }], // cv_uploads insert - fails
    ]);
    supabaseState.current = client;

    const { createPersonWithCv } = await import("./actions");

    const fd = new FormData();
    fd.set("name", "Jane Doe");
    fd.set("mode", "as_is");
    fd.set("file", new File(["cv-bytes"], "cv.pdf", { type: "application/pdf" }));

    const url = await expectRedirect(createPersonWithCv(fd));

    expect(url).toContain("/people/person-new-1?error=");
    expect(uploadCalls).toHaveLength(1);
    expect(uploadCalls[0].bucket).toBe("cv-documents");
    expect(removeCalls).toHaveLength(1);
    expect(removeCalls[0]).toEqual({ bucket: "cv-documents", paths: [uploadCalls[0].path] });
  });
});

describe("bulkUploadCvs - cv_uploads insert fails after the file already uploaded (Finding 422)", () => {
  it("removes the orphaned file from storage for the failed row, same as uploadCv()", async () => {
    const { client, uploadCalls, removeCalls } = makeSupabase([
      [{ data: { company_id: "company-1" }, error: null }], // requireCompanyId
      [{ data: null, error: { message: "insert failed" } }], // cv_uploads insert, inside attachCvToPerson
    ]);
    supabaseState.current = client;

    const { bulkUploadCvs } = await import("./actions");

    const fd = new FormData();
    fd.set("count", "1");
    fd.set("mode", "as_is");
    fd.set("kind_0", "existing");
    fd.set("person_id_0", "person-1");
    fd.set("file_0", new File(["cv-bytes"], "cv.pdf", { type: "application/pdf" }));

    const result = await bulkUploadCvs(fd);

    expect(result.attached).toBe(0);
    expect(result.errors).toEqual(["cv.pdf: Could not save cv.pdf."]);
    expect(uploadCalls).toHaveLength(1);
    expect(uploadCalls[0].bucket).toBe("cv-documents");
    expect(removeCalls).toHaveLength(1);
    expect(removeCalls[0]).toEqual({ bucket: "cv-documents", paths: [uploadCalls[0].path] });
  });
});
