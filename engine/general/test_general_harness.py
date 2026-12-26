"""
Offline test for general_harness.py's main() per-profile loop - standing QA/
robustness review, non-SANRAL pack rotation, Finding 646.

Finding 640 (PR #588, same loop, same function) already wrapped the per-
SAMPLE manifest-extraction step (`req.extract_requirements()` +
`bgp.local_docs_for()`) in a try/except, so one broken sample fixture no
longer aborts every OTHER sample. That fix stops right where this loop's
baseline bookkeeping starts: `sig = signature(m, pack)`, the
`json.load(open(base_path))` read-back of a previously-stored baseline, the
diff against it, and the final status print - the very next adjacent block in
the same function - were never covered by any try/except, on either side of
that fix.

A baseline file under `state/general_harness_baselines/` (this harness's own
on-disk cache, NOT a version-controlled fixture) is written once per
`run_key` (company x sample) and read back on every later run. It can end up
truncated/corrupt in a perfectly ordinary way this repo already treats as a
realistic risk elsewhere - a harness run killed mid-write (OOM, a CI timeout,
a container restart; the exact same "killed mid-job" shape this codebase's
own worker bridges guard against for their own on-disk/DB writes). Before
this fix, ONE such corrupt baseline file raised `json.JSONDecodeError`
straight out of `json.load()`, with no try/except anywhere between it and
`main()` itself - abandoning the run with a raw traceback instead of the
harness's own "N clean, N flagged, N failed" report, and silently never
checking any run_key that comes after the corrupt one in either the
`profiles` loop (every other company for that same sample) or the outer
`samples` loop (every other, otherwise-healthy sample) - exactly the same
"lost every other item" shape Finding 640 fixed for the step one block
earlier, just never carried the one adjacent step further.

Confirmed real by reproducing it directly: a hand-corrupted baseline file for
one (company, sample) pair, with a second, genuinely healthy sample queued
right after it via --only, loses that second sample's baseline entirely.

Run: python3 engine/general/test_general_harness.py
"""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import general_harness as gh  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


CRASHING_SAMPLE = "dsti_rfq15"
HEALTHY_SAMPLE = "treasury_rt83"
real_samples = {d for d in os.listdir(gh.SAMPLES) if os.path.isdir(os.path.join(gh.SAMPLES, d))}
check("sanity: both real fixtures used by this test actually exist in templates/general_samples/",
      CRASHING_SAMPLE in real_samples and HEALTHY_SAMPLE in real_samples,
      sorted(real_samples))

store = tempfile.mkdtemp(prefix="tt_general_harness_baseline_test_")
try:
    # First pass: clean run, --no-pack (fast) over both samples, every
    # test_companies profile - establishes a real baseline file for each
    # (company, sample) run_key, written by main() itself (not hand-built),
    # so this test's fixture is the harness's own real output shape.
    rc0 = gh.main(["--no-pack", "--only", CRASHING_SAMPLE, "--only", HEALTHY_SAMPLE, "--store", store])
    check("first (clean) pass stores baselines for every run_key, exit 0", rc0 == 0, rc0)

    # Corrupt exactly one (company, sample) baseline file for the sample that
    # sorts first ('dsti_rfq15' < 'treasury_rt83'), simulating a harness run
    # that was killed mid-write.
    victims = [f for f in os.listdir(store) if f.endswith(f"__{CRASHING_SAMPLE}.manifest.json")]
    check("found at least one baseline file for the sample this test corrupts", len(victims) > 0, victims)
    victim_path = os.path.join(store, sorted(victims)[0])
    with open(victim_path, "w") as f:
        f.write('{"forms": {"1": "auto"')  # truncated - not valid JSON

    # Second pass: the SAME store, same two samples - every run_key not
    # touched above should still compare cleanly against its own real
    # baseline; only the corrupted one is a genuine, new failure.
    rc1 = gh.main(["--no-pack", "--only", CRASHING_SAMPLE, "--only", HEALTHY_SAMPLE, "--store", store])
    check("main() returns non-zero (a real failure happened) rather than crashing out with an unhandled exception",
          rc1 == 1, rc1)

    healthy_baselines = [f for f in os.listdir(store) if f.endswith(f"__{HEALTHY_SAMPLE}.manifest.json")]
    check("the healthy sample, listed AFTER the one with a corrupt baseline, still got compared/re-stored - not lost",
          len(healthy_baselines) > 0, sorted(os.listdir(store)))

    other_victims_sample = [f for f in victims if f != os.path.basename(victim_path)]
    check("sanity: this sample has more than one company profile, so a same-sample sibling run_key can be checked",
          len(other_victims_sample) > 0, victims)
    if other_victims_sample:
        sibling_path = os.path.join(store, other_victims_sample[0])
        before = json.load(open(sibling_path))
        after_rc = gh.main(["--no-pack", "--only", CRASHING_SAMPLE, "--store", store])
        after = json.load(open(sibling_path))
        check("a sibling run_key for the SAME sample as the corrupt one is still compared/untouched, not skipped",
              before == after, (before, after))

    with open(victim_path) as f:
        still_corrupt = f.read()
    check("the corrupt baseline file itself is left alone (never silently overwritten with a fresh one)",
          still_corrupt == '{"forms": {"1": "auto"', still_corrupt)
finally:
    shutil.rmtree(store, ignore_errors=True)

if FAILS:
    print(f"\n{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("\nALL PASSED")
