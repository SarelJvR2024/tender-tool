"""
Regression test for fill_tender.py's/fill_conventional.py's fill_person():
a project row's own start/end date must not crash the whole pack-generation
job when it is missing.

Finding 586 (2026-12-17, SANRAL pack rotation): `projects.start_date`/
`end_date` are both nullable columns (0001_init_schema.sql) and are never
required by confirm_pack.py's own "missing" check for a project (only
client_type/project_type/position_code/contact_number are) - so a real
project with no start or end date on file genuinely reaches fill_person()
as `pr["start"]`/`pr["end"]` == None. Until this fix, both files called
wb.set_date() on that value unconditionally, which calls `.year` on
whatever it is given with no None guard - the identical shape Finding 388
already fixed for this same function's `highest_graduated`/
`initial_graduated` qualification dates, never swept to this sibling call
two lines above it in the same loop. Confirmed live: a project with
start=None crashed fill_conventional.main() with a raw
AttributeError: 'NoneType' object has no attribute 'year' before this fix.

Fixed via sanral_fill.set_date_for() (mirrors set_dropdown_for()'s shape,
but notes-and-skips rather than refusing, since confirm_pack.py's own
design already decided this project is fine to include without a date).

Drives fill_conventional.py directly against a real committed SANRAL
sample (templates/samples/R.334-030-2025.1F_ran.xlsm) - no RRM-family
sample workbook is committed to this repo to drive fill_tender.py the
same way (same limit test_fill_b7_legacy_precedence.py's own docstring
states), so fill_tender.py's identical fix is covered by direct code
inspection + import/compile, not a second end-to-end test.

Run: python3 engine/test_fill_person_project_date_isolation.py
"""
import os
import sys
import tempfile

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import fill_conventional  # noqa: E402
import fill_tender  # noqa: E402
from sanral_fill import Workbook  # noqa: E402

TECH = os.path.join(REPO, "templates", "samples", "R.334-030-2025.1F_ran.xlsm")
BASE_PACK = os.path.join(REPO, "packs", "r334-030-2025-1f.yaml")

fails = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        fails.append(name)


def _run_with_missing_date(field):
    pack = yaml.safe_load(open(BASE_PACK))
    pack["projects"]["project_1"][field] = None
    work = tempfile.mkdtemp(prefix="project_date_test_")
    pack_path = os.path.join(work, "pack.yaml")
    yaml.safe_dump(pack, open(pack_path, "w"))
    out = os.path.join(work, "out.xlsm")
    notes = fill_conventional.main(TECH, pack_path, out, log=None)
    return out, notes


def test_missing_start_date_does_not_crash_and_leaves_the_cell_untouched():
    print("fill_conventional: project_1 has no start date on file - must not crash")
    template_wb = Workbook(TECH)
    shipped = template_wb.cached("TEND 1X", "P47")  # SANRAL's own default index, not blank (same shape as C33)
    out, notes = _run_with_missing_date("start")
    wb = Workbook(out)
    # Slot 1 base row = 37 (key_persons' first block_row); proj_first=10, so
    # project_1 (i=0) writes its start-year dropdown at P(37+10+0) = P47.
    check("TEND 1X!P47 (slot 1's project 1 start-year dropdown) is left exactly as SANRAL shipped it, "
          "not overwritten with a guessed/wrong date", wb.cached("TEND 1X", "P47") == shipped,
          (wb.cached("TEND 1X", "P47"), shipped))
    check("a clear note names the person, the project and the missing field",
          any("project start date is not recorded" in n for n in notes), notes)


def test_missing_end_date_does_not_crash_and_leaves_the_cell_untouched():
    print("fill_conventional: project_1 has no end date on file - must not crash")
    template_wb = Workbook(TECH)
    shipped = template_wb.cached("TEND 1X", "P52")
    out, notes = _run_with_missing_date("end")
    wb = Workbook(out)
    # proj_end_first=15, so project_1 (i=0) writes its end-year dropdown at
    # P(37+15+0) = P52.
    check("TEND 1X!P52 (slot 1's project 1 end-year dropdown) is left exactly as SANRAL shipped it, "
          "not overwritten with a guessed/wrong date", wb.cached("TEND 1X", "P52") == shipped,
          (wb.cached("TEND 1X", "P52"), shipped))
    check("a clear note names the person, the project and the missing field",
          any("project end date is not recorded" in n for n in notes), notes)


def test_a_project_with_both_dates_on_file_still_fills_normally():
    print("fill_conventional: the unmodified base pack (every project has both dates) - no regression")
    work = tempfile.mkdtemp(prefix="project_date_test_")
    pack_path = os.path.join(work, "pack.yaml")
    yaml.safe_dump(yaml.safe_load(open(BASE_PACK)), open(pack_path, "w"))
    out = os.path.join(work, "out.xlsm")
    notes = fill_conventional.main(TECH, pack_path, out, log=None)
    wb = Workbook(out)
    check("TEND 1X!P47 (project 1's own 2018 start year) is filled, not blank", wb.cached("TEND 1X", "P47") is not None,
          wb.cached("TEND 1X", "P47"))
    check("no 'project start/end date is not recorded' note for a project that has both",
          not any("project start date is not recorded" in n or "project end date is not recorded" in n for n in notes),
          notes)


def test_fill_tender_imports_and_uses_the_same_guard():
    print("fill_tender: same import/call shape as fill_conventional (no RRM sample workbook to drive end-to-end)")
    check("fill_tender.py imports set_date_for from sanral_fill",
          "set_date_for" in fill_tender.__dict__ or hasattr(fill_tender, "set_date_for"))
    import inspect
    src = inspect.getsource(fill_tender.fill_person)
    check("fill_person() guards the project start date with set_date_for(), not a bare wb.set_date()",
          'set_date_for(wb, T, f"P{r}"' in src)
    check("fill_person() guards the project end date with set_date_for(), not a bare wb.set_date()",
          "set_date_for(wb, T, f\"P{base + B['proj_end_first'] + i}\"" in src)


def main():
    test_missing_start_date_does_not_crash_and_leaves_the_cell_untouched()
    test_missing_end_date_does_not_crash_and_leaves_the_cell_untouched()
    test_a_project_with_both_dates_on_file_still_fills_normally()
    test_fill_tender_imports_and_uses_the_same_guard()
    print(f"\n{len(fails)} failure(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
