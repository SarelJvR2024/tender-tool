"""
run_forms_pipeline.py had no dedicated test file at all before this pass -
confirmed by a repo-wide search before writing this (same situation
test_fill_a_forms.py's own header comment records for that file).

Standing QA/robustness review, SANRAL pack rotation (Finding 642):
specialism_note_from_pack() reads pack_suggestions.json - a SEPARATE file
from the confirmed pack.yaml, written earlier in the pipeline by
pack_generator/suggest_pack.py via a bare `open(..., "w")` + `json.dump()`
with no temp-file/atomic-rename and no fsync - and only guarded
`except FileNotFoundError: return None`. suggest_pack.py's own write can be
interrupted (worker OOM-kill, container restart, disk full) mid-dump,
leaving a truncated/invalid-JSON file on disk that persists in storage and
is downloaded again, unchanged, by a LATER pack-build job - the exact
"corrupted-but-present" shape this codebase has already found and guarded
against for its sibling optional-state files (e.g.
discovery/watch_new_tenders.py's load_seen(): `except (OSError,
json.JSONDecodeError): return {}`) and even for this engine's OWN
fingerprint-baseline read (engine/pack/assemble_pack.py's check_template()).
json.JSONDecodeError is a ValueError, not a FileNotFoundError, so it was not
caught here at all - it propagated straight out of specialism_note_from_pack(),
out of run_forms_pipeline.main() (before generate_action_checklist.main() on
the very next line ever ran), and from there into
engine/pack/assemble_pack.py's step 5 (`run_forms_pipeline.main(...)`, no
try/except around that call site on `main` as of this pass - Finding 574/
PR #499 fixes exactly that call site but is itself still unmerged) -
crashing the WHOLE SANRAL pack build over one optional, cosmetic
"specialism judgment call" note, not just losing the note itself.

Confirmed real by reproducing it directly with a truncated
pack_suggestions.json (`{"positions": {"PL": {"candidates": [` - exactly
what a process killed mid-`json.dump()` leaves): raised
`json.JSONDecodeError: Expecting value: line 1 column 38 (char 37)`
before this fix.

Fixed by widening the except clause to `(OSError, json.JSONDecodeError)` -
OSError also covers FileNotFoundError, so the existing "no suggestions file"
behaviour (no specialism note, no crash) is unchanged; a corrupted file now
degrades the exact same way a missing one already did, instead of crashing
the whole pack.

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


PACK_YAML = """\
company:
  name: Test Co
key_persons:
  - position: PL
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


def test_no_suggestions_file_returns_none_control():
    print("control: no pack_suggestions.json at all returns None, same as today")
    with tempfile.TemporaryDirectory() as d:
        pack_path = _write(d, "pack.yaml", PACK_YAML)
        note = rfp.specialism_note_from_pack(pack_path)
        check("no suggestions file -> None, no crash", note is None)


def test_corrupted_suggestions_file_does_not_crash_the_whole_pack():
    print("a pack_suggestions.json truncated mid-write (worker OOM-kill/restart, disk full) "
          "degrades like a missing file instead of crashing the whole pack build")
    with tempfile.TemporaryDirectory() as d:
        pack_path = _write(d, "pack.yaml", PACK_YAML)
        # Exactly what a process killed mid-json.dump() leaves on disk.
        _write(d, "pack_suggestions.json", '{"positions": {"PL": {"candidates": [')
        try:
            note = rfp.specialism_note_from_pack(pack_path)
            check("corrupted suggestions file -> None, no crash", note is None)
        except Exception as e:
            check("corrupted suggestions file -> None, no crash", False, f"{type(e).__name__}: {e}")


def test_valid_suggestions_file_still_produces_the_real_note():
    print("regression: a genuinely valid pack_suggestions.json with a specialism warning on the "
          "confirmed candidate still produces the real note, unaffected by the wider except clause")
    with tempfile.TemporaryDirectory() as d:
        pack_path = _write(d, "pack.yaml", PACK_YAML)
        suggestions = {
            "positions": {
                "PL": {
                    "candidates": [
                        {"person_id": "p1", "name": "Jane Doe", "specialism_warning": "no confirmed specialism match"},
                    ]
                }
            }
        }
        _write(d, "pack_suggestions.json", json.dumps(suggestions))
        note = rfp.specialism_note_from_pack(pack_path)
        check("a confirmed candidate with a specialism_warning still produces the note",
              bool(note) and "PL" in note and "Jane Doe" in note, repr(note))


def main():
    test_no_suggestions_file_returns_none_control()
    test_corrupted_suggestions_file_does_not_crash_the_whole_pack()
    test_valid_suggestions_file_still_produces_the_real_note()
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
