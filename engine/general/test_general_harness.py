"""
Offline test for general_harness.py's main() loop isolation - standing QA/
robustness review, non-SANRAL pack rotation: the per-sample manifest-
extraction step (`req.extract_requirements()`, plus `bgp.local_docs_for()`
right after it) used to sit outside any try/except, unlike the per-profile
pack build a few lines below in the same loop (already wrapped) and unlike
this file's own SANRAL-side sibling, admin_harness.py's main() (wraps its own
per-tender run_one() call the same way). One sample's extraction raising -
requirements.py still has real, reachable unguarded paths that can raise
(e.g. read_document()'s own txt branch, its own per-document read loop) -
used to abort the WHOLE harness run straight out of the `for sample in
samples` loop: every OTHER sample, including ones already known-good, was
silently never run at all, no baseline stored for any of them, and the
harness exited via a raw, uncaught traceback instead of its own
"N clean, N flagged, N failed" report.

This test monkeypatches `general_harness.req.extract_requirements` to raise
for exactly one real sample ('dsti_rfq15') and runs the real, unmodified
`main()` against that sample plus a second, genuinely healthy one
('treasury_rt83') via --only - proving the healthy sample's baseline is
still stored and counted, not lost, and that the crashing sample is recorded
as a failure rather than aborting the run.

Run: python3 engine/general/test_general_harness.py
"""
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

real_extract = gh.req.extract_requirements


def flaky_extract(paths, **kwargs):
    # paths[0] is the sample's own directory under templates/general_samples/.
    if os.path.basename(paths[0].rstrip("/")) == CRASHING_SAMPLE:
        raise RuntimeError("simulated: a corrupt/newly-broken fixture makes extract_requirements() raise")
    return real_extract(paths, **kwargs)


store = tempfile.mkdtemp(prefix="tt_general_harness_isolation_test_")
try:
    gh.req.extract_requirements = flaky_extract
    rc = gh.main(["--no-pack", "--only", CRASHING_SAMPLE, "--only", HEALTHY_SAMPLE, "--store", store])
finally:
    gh.req.extract_requirements = real_extract

check("main() returns non-zero (a real failure happened) rather than crashing out with an unhandled exception",
      rc == 1, rc)
# main() doesn't return its internal clean/flagged/failed lists, so the real
# proof the healthy sample wasn't lost is its own baseline file landing on
# disk - exactly what the loop writes for every sample it actually reaches.
healthy_baselines = [f for f in os.listdir(store) if f.endswith(f"__{HEALTHY_SAMPLE}.manifest.json")]
check("the healthy sample, listed AFTER the crashing one, still got its own baseline(s) stored - not lost",
      len(healthy_baselines) > 0, sorted(os.listdir(store)))
crashing_baselines = [f for f in os.listdir(store) if f.endswith(f"__{CRASHING_SAMPLE}.manifest.json")]
check("the crashing sample itself never reached the point of storing a baseline (it genuinely failed, not skipped)",
      len(crashing_baselines) == 0, crashing_baselines)

shutil.rmtree(store, ignore_errors=True)

if FAILS:
    print(f"\n{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("\nALL PASSED")
