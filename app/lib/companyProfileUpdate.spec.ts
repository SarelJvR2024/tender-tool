/**
 * First test file for buildCompanyUpdate() (none existed before this).
 * Added alongside the real fix, 2026-10-29: CIDB registration (grading,
 * expiry, registration number, contractor name) existed on `companies` and
 * was already read everywhere (ComplianceDocumentsSection, BeeCidbSection)
 * but had no manual-entry path at all - unlike every sibling document type
 * on this page (COID/SARS/PI/ISO/BEE), which were all already editable.
 *
 * Run: npx vitest run lib/companyProfileUpdate.spec.ts
 */
import { describe, expect, it } from "vitest";
import { buildCompanyUpdate, COMPANY_DATE_FIELDS, COMPANY_TEXT_FIELDS } from "./companyProfileUpdate";

function form(fields: Record<string, string>): FormData {
  const fd = new FormData();
  for (const [k, v] of Object.entries(fields)) fd.set(k, v);
  return fd;
}

describe("buildCompanyUpdate", () => {
  it("CIDB fields are now accepted - real gap this pass closed (previously not in either allowlist)", () => {
    expect(COMPANY_TEXT_FIELDS).toContain("cidb_grading");
    expect(COMPANY_TEXT_FIELDS).toContain("cidb_registration_number");
    expect(COMPANY_TEXT_FIELDS).toContain("cidb_contractor_name");
    expect(COMPANY_DATE_FIELDS).toContain("cidb_expiry");
  });

  it("writes CIDB grading/registration number/contractor name/expiry straight through, same shape as every other text/date field", () => {
    const { update, error } = buildCompanyUpdate(
      form({
        cidb_grading: "7CE",
        cidb_registration_number: "123456",
        cidb_contractor_name: "Mzansi Roads & Civils (Pty) Ltd",
        cidb_expiry: "2027-06-30",
      }),
    );
    expect(error).toBeNull();
    expect(update.cidb_grading).toBe("7CE");
    expect(update.cidb_registration_number).toBe("123456");
    expect(update.cidb_contractor_name).toBe("Mzansi Roads & Civils (Pty) Ltd");
    expect(update.cidb_expiry).toBe("2027-06-30");
  });

  it("a blank CIDB field is written as null, not an empty string, same as every other optional field", () => {
    const { update, error } = buildCompanyUpdate(form({ cidb_grading: "  " }));
    expect(error).toBeNull();
    expect(update.cidb_grading).toBeNull();
  });

  it("a field not present in the submitted FormData at all is left untouched (never nulls out the rest of the row)", () => {
    const { update, error } = buildCompanyUpdate(form({ legal_name: "Mzansi Roads & Civils (Pty) Ltd" }));
    expect(error).toBeNull();
    expect(update.legal_name).toBe("Mzansi Roads & Civils (Pty) Ltd");
    expect("cidb_grading" in update).toBe(false);
  });
});

// Finding: COMPANY_DATE_FIELDS (coid_letter_of_good_standing_expiry,
// sars_tcs_pin_expiry, pi_insurance_expiry, iso_9001_expiry,
// bank_confirmation_letter_date, bee_proof_expiry, cidb_expiry) had NO
// server-side ISO_DATE format check at all - the one shared writer for all
// three real Server Actions that edit a company's own profile. Confirmed
// real and severe: engine/sanral_fill.py's own C33 check does a raw string
// comparison on bee_proof_expiry, not validityAtClosing() - a non-ISO value
// reads as "valid" and prints onto the real SANRAL TEND 1X form.
describe("buildCompanyUpdate - COMPANY_DATE_FIELDS are validated as real yyyy-mm-dd dates", () => {
  it("refuses a malformed bee_proof_expiry", () => {
    const { update, error } = buildCompanyUpdate(form({ bee_proof_expiry: "not-a-date" }));
    expect(error).toContain('"bee proof expiry" isn\'t a date');
    expect("bee_proof_expiry" in update).toBe(false);
  });

  it("refuses a malformed date in every other COMPANY_DATE_FIELDS entry too", () => {
    for (const field of COMPANY_DATE_FIELDS) {
      const { error } = buildCompanyUpdate(form({ [field]: "31/12/2026" }));
      expect(error).toContain(`"${field.replace(/_/g, " ")}" isn't a date`);
    }
  });

  it("still accepts a genuinely valid yyyy-mm-dd date for every COMPANY_DATE_FIELDS entry", () => {
    for (const field of COMPANY_DATE_FIELDS) {
      const { update, error } = buildCompanyUpdate(form({ [field]: "2027-03-15" }));
      expect(error).toBeNull();
      expect(update[field]).toBe("2027-03-15");
    }
  });

  it("still writes a blank date field as null, not an empty string or an error", () => {
    const { update, error } = buildCompanyUpdate(form({ bee_proof_expiry: "   " }));
    expect(error).toBeNull();
    expect(update.bee_proof_expiry).toBeNull();
  });
});
