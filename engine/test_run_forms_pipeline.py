"""
Standing QA/robustness review, SANRAL pack rotation (Finding 661):
specialism_note_from_pack()'s confirmed_person mapping used a raw
`kp["position"]` subscript over every entry in pack.yaml's own `key_persons`
list - but `key_persons` entries have TWO real, documented shapes (see
fill_tender.py's/fill_conventional.py's own key_persons loop: `bases =
[a["block_row"]] if a.get("block_row") else blocks_for(wb, a["position"])`,
and docs/specs/SANRAL-Tender-Automation-Specification.md's own table:
"`key_persons[]` = `{block_row: <int>, person: <key>}` or `{position:
<code>, person: <key>}`"). A `block_row`-only entry has no "position" key
at all - not missing/None, simply absent - so `kp["position"]` raised a raw
KeyError, not something this function's own prior fix (Finding 642, the
pack_suggestions.json sidecar read a few lines above) ever touched.

`block_row`-shaped key_persons is not a hypothetical: `packs/r334-030-
2025-1f.yaml`, the one real committed SANRAL sample pack this codebase's
own tests (test_fill_conventional.py, test_fill_b7_legacy_precedence.py,
test_fill_key_persons_malformed.py) drive fill_conventional.py/
fill_tender.py against, uses `block_row` for every one of its key_persons
entries, with no "position" key anywhere in it - confirm_pack.py's own
output is always `{"position": code, "person": ...}`, but a hand-edited or
manually-assembled pack.yaml (the documented alternate shape, needed for a
"combined tender" scenario where the SAME position code recurs across
bundled contracts for genuinely different people - confirm_pack.py's own
one-person-per-code `selections` map can't express that at all) is real,
tested-for input to this exact pipeline.

Confirmed reachable: `run_forms_pipeline.main()` always passes `pack_path`
to `specialism_note_from_pack()` (not optional, see `assemble_pack.py`'s
own step-5 call `run_forms_pipeline.main(forms_dir, profile_path, forms_out,
contract_label, nra_ref or "", pack_yaml)`), and every real pack-build job
writes a `pack_suggestions.json` sidecar into the SAME directory before
`pack.yaml` (suggest_pack.py runs before confirm_pack.py in
process_pack_jobs.py/harness_pack.py) - so a `block_row`-shaped pack.yaml
placed into that same directory (a hand-edited override for a combined-
tender scenario) crashes on this line via the leftover sidecar, losing the
WHOLE forms pipeline step (C.1.1.1, C.1.2.3, A-Forms, ACTIONS_TO_SIGN.md)
over one optional, cosmetic "specialism judgment call" note.

Fixed by reading each key_persons entry's "position" with `.get("position")`
and skipping any entry without one (a `block_row`-only entry has no
position code to compare against suggestions.json, which is itself keyed
by position code - it simply can't ever match a specialism warning, exactly
like a `position` entry whose code happens not to appear in suggestions.json
already silently doesn't match today).

Run: python3 engine/test_run_forms_pipeline.py
"""
import os
import sys
import json
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_forms_pipeline as rfp  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


POSITION_PACK_YAML = """\
company:
  name: Test Co
key_persons:
  - position: PL
    person: p1
people:
  p1:
    name: Jane Doe
"""

BLOCK_ROW_PACK_YAML = """\
company:
  name: Test Co
key_persons:
  - block_row: 37
    person: p1
  - block_row: 137
    person: p1
people:
  p1:
    name: Jane Doe
"""

MIXED_PACK_YAML = """\
company:
  name: Test Co
key_persons:
  - position: PL
    person: p1
  - block_row: 1037
    person: p1
people:
  p1:
    name: Jane Doe
"""


def _write(d, name, content):
    path = os.path.join(d, name)
    with open(path, "w") as f:
        f.write(content)
    return path


def _suggestions_with_warning():
    return {
        "contract_no": "R.334-030-2025/1F",
        "closing_date": "2026-01-01",
        "positions": {
            "PL": {"candidates": [{"person_id": "p1", "name": "Jane Doe",
                                   "specialism_warning": "no confirmed specialism match on file"}]}
        },
    }


def test_block_row_only_key_persons_does_not_crash():
    print("a block_row-only key_persons list (the real combined-tender shape packs/r334-030-2025-1f.yaml "
          "uses) doesn't raise a raw KeyError when a pack_suggestions.json sidecar is present")
    with tempfile.TemporaryDirectory() as d:
        pack_path = _write(d, "pack.yaml", BLOCK_ROW_PACK_YAML)
        _write(d, "pack_suggestions.json", json.dumps(_suggestions_with_warning()))
        try:
            note = rfp.specialism_note_from_pack(pack_path)
            check("no crash; no position code to match -> no note", note is None)
        except KeyError as e:
            check("no crash; no position code to match -> no note", False, f"raised raw KeyError{e!r} instead")


def test_mixed_key_persons_still_finds_the_position_based_warning():
    print("a mix of position-based and block_row-based entries still surfaces the position-based one's "
          "specialism warning, and the block_row one is simply skipped (it has no position code to check)")
    with tempfile.TemporaryDirectory() as d:
        pack_path = _write(d, "pack.yaml", MIXED_PACK_YAML)
        _write(d, "pack_suggestions.json", json.dumps(_suggestions_with_warning()))
        note = rfp.specialism_note_from_pack(pack_path)
        check("position-based entry's own specialism warning is still found", note and "PL" in note and "Jane Doe" in note,
              detail=repr(note))


def test_well_formed_position_based_pack_unaffected_control():
    print("control: an ordinary, fully position-based pack.yaml behaves exactly as before (no warning on file)")
    with tempfile.TemporaryDirectory() as d:
        pack_path = _write(d, "pack.yaml", POSITION_PACK_YAML)
        sugg = _suggestions_with_warning()
        sugg["positions"]["PL"]["candidates"][0]["specialism_warning"] = None
        _write(d, "pack_suggestions.json", json.dumps(sugg))
        note = rfp.specialism_note_from_pack(pack_path)
        check("no specialism_warning on file -> None", note is None)


if __name__ == "__main__":
    test_block_row_only_key_persons_does_not_crash()
    test_mixed_key_persons_still_finds_the_position_based_warning()
    test_well_formed_position_based_pack_unaffected_control()
    if FAILS:
        print(f"\n{len(FAILS)} failure(s): {FAILS}")
        sys.exit(1)
    print("\nALL PASSED")
