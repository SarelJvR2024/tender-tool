"""
Regression test for fill_company_front()'s own C33 "Verification
Certificate Attached?" check (standing QA/robustness review, SANRAL pack
rotation).

Before this fix, `valid` was computed with a raw STRING comparison
(`str(expiry)[:10] >= str(closing_date)[:10]`), never going through
validityAtClosing() (app/lib/tenderCompliance.ts) or this module's own
sibling pattern (pdf_merge.expiry_warning()). A non-ISO bee_proof_expiry -
confirmed real and reachable, companyProfileUpdate.ts's own writer had no
format check at all until this same pass - read as "valid" by sheer
lexicographic luck and wrote "Verification Certificate" (CERT_YES) onto the
real, submitted SANRAL TEND 1X form for a company whose real B-BBEE proof
expiry can't actually be determined.

Uses a real committed SANRAL sample (templates/samples/), the same
convention test_sanral_fill.py already uses.

Run: python3 engine/test_sanral_fill_company_front.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from sanral_fill import Workbook, fill_company_front, _parse_iso_date  # noqa: E402

SAMPLE = os.path.join(HERE, "..", "templates", "samples", "R.334-030-2025.1F_ran.xlsm")

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


class FakeLog:
    def __init__(self):
        self.calls = []

    def confirmed(self, key, value):
        self.calls.append(("confirmed", key, value, None))

    def assumed_default(self, key, value, reason):
        self.calls.append(("assumed", key, value, reason))

    def missing(self, key, reason):
        self.calls.append(("missing", key, None, reason))


def cert_call(co, closing_date=None):
    wb = Workbook(SAMPLE)
    log = FakeLog()
    fill_company_front(wb, co, closing_date=closing_date, log=log)
    return next(c for c in log.calls if c[1] == "tend1x.verification_certificate")


print("_parse_iso_date(): never a raw string compare")
check("a malformed date reads as None, not a truthy comparison target",
      _parse_iso_date("not-a-real-date") is None)
check("a real ISO date parses to a real date object",
      _parse_iso_date("2026-12-20") is not None)
check("None/empty read as None", _parse_iso_date(None) is None and _parse_iso_date("") is None)

print("\nfill_company_front(): C33 'Verification Certificate Attached?'")

co_malformed = {"name": "Co", "bee_proof_type": "certificate", "bee_proof_expiry": "not-a-real-date"}
kind, key, value, reason = cert_call(co_malformed, closing_date="2026-12-20")
check("a malformed bee_proof_expiry is NEVER read as a valid certificate (the real bug this fix closes)",
      value != "Verification Certificate", detail=f"got {kind}/{value}")
check("...and is reported as 'No Valid Certificate' instead", value == "No Valid Certificate", detail=value)

co_lexical_trap = {"name": "Co", "bee_proof_type": "certificate", "bee_proof_expiry": "01/01/2020"}
kind, key, value, reason = cert_call(co_lexical_trap, closing_date="2026-12-20")
check("a non-ISO-but-plausible date that would lexicographically sort >= closing is still refused",
      value == "No Valid Certificate", detail=f"got {kind}/{value}")

co_valid = {"name": "Co", "bee_proof_type": "certificate", "bee_proof_expiry": "2027-06-30"}
kind, key, value, reason = cert_call(co_valid, closing_date="2026-12-20")
check("a genuinely valid, real ISO expiry still reads as a valid certificate (no regression)",
      value == "Verification Certificate", detail=f"got {kind}/{value}")

co_expired = {"name": "Co", "bee_proof_type": "certificate", "bee_proof_expiry": "2026-01-01"}
kind, key, value, reason = cert_call(co_expired, closing_date="2026-12-20")
check("a genuinely expired real ISO date still reads as invalid (no regression)",
      value == "No Valid Certificate", detail=f"got {kind}/{value}")

print(f"\n{len(FAILS)} failure(s)" if FAILS else "\n0 failures")
sys.exit(1 if FAILS else 0)
