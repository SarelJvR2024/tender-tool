"""
engine/discovery/tender_enrichment.py - industry/discipline tag classifier
(tested across several UNRELATED industries, not just roads/civil, per
Sarel's instruction that the feature must work for ANY industry) and the
scope/pricing/BOQ/value-band extraction, including its null-when-unknown
behaviour (System-Status.md "we stop, we never guess" principle).

No network, no database - pure functions only (see module docstring: enrich()
takes plain text in, returns a plain dict out). The Finding 409 tests near the
bottom are the one exception: they exercise _tender_context()/run() against an
in-memory fake client object (no real network, no real database) to prove the
read-failure-vs-genuinely-no-documents distinction end to end.

    python3 engine/discovery/test_tender_enrichment.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ["TT_TAXONOMY_SOURCE"] = "seed"
import taxonomy  # noqa: E402
import tender_enrichment as te  # noqa: E402

FAILS = []


def check(cond, msg):
    if not cond:
        FAILS.append(msg)
        print("FAIL:", msg)


# ---------------------------------------------------------------------------
# Cross-industry classifier examples - construction/civil is deliberately
# only ONE of several, so this can't quietly be Klipcorp/roads-biased.
# ---------------------------------------------------------------------------

def test_cross_industry_tags():
    tax = taxonomy.active()

    # 1. Security services (not engineering/construction at all)
    ind, disc = te.classify_tags(
        "Appointment of a service provider for guarding and access control services",
        "The Department requires 24-hour armed guarding, access control and patrol services at "
        "its regional offices for a period of 36 months.",
        taxonomy=tax,
    )
    check("security_facilities" in ind, f"security tender should tag industry security_facilities, got {ind}")
    check(len(disc) >= 1, f"security tender should match a specific discipline, got {disc}")

    # 2. IT / software (not engineering/construction at all)
    ind, disc = te.classify_tags(
        "Request for proposal: supply, implementation and support of an ERP system",
        "The municipality requires a cloud-hosted ERP system including financial system, "
        "database and ongoing system support and maintenance.",
        taxonomy=tax,
    )
    check("it_telecoms" in ind, f"IT tender should tag industry it_telecoms, got {ind}")
    check("software_systems" in disc or "it_support_managed_services" in disc,
          f"IT tender should match a software/support discipline, got {disc}")

    # 3. Environmental (not engineering/construction at all)
    ind, disc = te.classify_tags(
        "Appointment of a specialist to conduct an environmental impact assessment",
        "An EIA and basic assessment, including a wetland and biodiversity specialist study, "
        "is required for the proposed development, together with a water use licence application.",
        taxonomy=tax,
    )
    check(len(disc) >= 1 and "environmental_assessment" in disc,
          f"environmental tender should match environmental_assessment, got {disc}")
    check("professional_services" in ind, f"environmental tender should tag industry professional_services, got {ind}")

    # 4. Professional services / consulting (not engineering/construction)
    ind, disc = te.classify_tags(
        "Appointment of a consultant to conduct a feasibility study",
        "A transaction advisory and feasibility study, including a business case and due "
        "diligence, is required to support a public private partnership.",
        taxonomy=tax,
    )
    check("professional_services" in ind, f"consulting tender should tag industry professional_services, got {ind}")
    check("feasibility_research_advisory" in disc, f"consulting tender should match feasibility study, got {disc}")

    # 5. Construction/civil - included, but only as ONE of five, not the template
    ind, disc = te.classify_tags(
        "Construction of a new access road and stormwater drainage",
        "The works comprise construction of an access road, kerbing, paving and stormwater "
        "drainage infrastructure.",
        taxonomy=tax,
    )
    check("roads_civil" in ind, f"road tender should tag industry roads_civil, got {ind}")

    # Tags are always a subset of the real taxonomy slugs, never a fabricated label
    for slugs in (ind, disc):
        for s in slugs:
            check(s in tax.by_slug, f"tag {s!r} is not a real discipline_categories slug")

    # Every matched discipline also carries its own group as an industry tag
    ind, disc = te.classify_tags("Supply and installation of CCTV cameras",
                                  "Supply, delivery and installation of a CCTV surveillance system "
                                  "including monitoring and access control.", taxonomy=tax)
    for d in disc:
        check(tax.parent_of(d) in ind, f"discipline {d} matched but its group {tax.parent_of(d)} missing from industry_tags {ind}")


def test_gibberish_text_tags_empty_not_wrong():
    ind, disc = te.classify_tags("asdkjhasd", "qweoiuqwe zxcvzxcv", taxonomy=taxonomy.active())
    check(ind == [] and disc == [], f"nonsense text should match nothing, got {ind}, {disc}")


# ---------------------------------------------------------------------------
# Pricing model
# ---------------------------------------------------------------------------

def test_pricing_model():
    check(te.extract_pricing_model("Pricing shall be on a lump sum basis.") == "lump_sum", "lump sum not detected")
    check(te.extract_pricing_model("Tenderers must price the attached Bill of Quantities.") == "boq_based",
          "BOQ not detected")
    check(te.extract_pricing_model("Payment is on a schedule of rates basis.") == "schedule_of_rates",
          "schedule of rates not detected")
    check(te.extract_pricing_model("This is a cost-reimbursable contract.") == "cost_reimbursable",
          "cost reimbursable not detected")
    check(te.extract_pricing_model("Supply of stationery to head office.") is None,
          "pricing model should be None when nothing is stated")


# ---------------------------------------------------------------------------
# BOQ presence-only detection
# ---------------------------------------------------------------------------

def test_boq_reference_never_fabricates_items():
    r = te.detect_boq_reference("Tenderers must complete the attached Bill of Quantities.")
    check(r["referenced"] is True, "BOQ mention should be detected")
    check(r["items"] == [], "BOQ items must always be empty - no line-item parser exists")
    r2 = te.detect_boq_reference("Supply of office furniture.")
    check(r2["referenced"] is False, "no BOQ mention should not be flagged as referenced")
    r3 = te.detect_boq_reference("General maintenance services.", documents=[{"title": "Bill_of_Quantities.xlsx"}])
    check(r3["referenced"] is True, "a BOQ-named document should be detected even with no text mention")


# ---------------------------------------------------------------------------
# Value band - the null-when-unknown behaviour is the important case
# ---------------------------------------------------------------------------

def test_value_band_null_when_unknown():
    band, basis, amount, note = te.estimate_value_band("Supply and delivery of office furniture to three branches.")
    check(band is None, f"no stated value should leave the band null, got {band}")
    check(basis == "unknown", f"basis should be 'unknown' when nothing is stated, got {basis}")
    check(amount is None, "raw amount should be null when nothing is stated")
    check(note, "an honest note should explain why the band is unknown")


def test_value_band_stated_amount_is_banded_correctly():
    cases = [
        ("The estimated contract value is R3 500 000.", "R0-5m"),
        ("Contract value: R15 million.", "R5-20m"),
        ("The engineer's estimate is R35,000,000.", "R20-50m"),
        ("Estimated project value of R120 million over the contract period.", "R50m+"),
        # Comma as the DECIMAL separator, space as thousands - a real, common
        # SA format (award_outcomes.py's own docstring: "R551 189,00" is
        # R551,189.00). QA-Edge-Case-Findings.md, 2026-10-18: this used to
        # come back as R150,000,000 (every comma stripped like a thousands
        # separator) - a 100x-too-high band, R50m+ instead of R0-5m.
        ("The estimated contract value is R1 500 000,00 including VAT.", "R0-5m"),
    ]
    for text, expected in cases:
        band, basis, amount, note = te.estimate_value_band(text)
        check(band == expected, f"{text!r} -> expected {expected}, got {band}")
        check(basis == "stated_in_text", f"{text!r} should have basis stated_in_text, got {basis}")
        check(amount is not None, f"{text!r} should have a parsed raw amount")


def test_value_band_single_digit_amount_still_matches():
    """Found 2026-11-01: the amount group used to require at least 2 digit
    characters (a leading AND a trailing digit), so a real, plausible SA
    tender phrasing with a single-digit amount before its multiplier suffix
    ("R5 million", "R8 billion") never matched the anchor regex at all - the
    value silently fell back to basis='unknown' as if nothing had been
    stated, even though the text plainly states one."""
    cases = [
        # R5 million lands exactly on the R0-5m/R5-20m boundary (_band_for's
        # own `< 5_000_000` check is false at exactly 5 000 000) - R4 million
        # avoids that ambiguity and tests the single-digit-amount fix alone.
        ("The estimated contract value is R4 million.", "R0-5m"),
        ("Estimated value: R8 billion over the contract period.", "R50m+"),
    ]
    for text, expected in cases:
        band, basis, amount, note = te.estimate_value_band(text)
        check(band == expected, f"{text!r} -> expected {expected}, got {band}")
        check(basis == "stated_in_text", f"{text!r} should have basis stated_in_text, got {basis}")
        check(amount is not None, f"{text!r} should have a parsed raw amount")


def test_value_band_ignores_unanchored_rand_amounts():
    """A stray Rand figure with no value/budget anchor (a document fee, a
    deposit) must NOT be read as the project value - this is the case most
    likely to produce a wrong, silently-trusted number."""
    band, basis, _, _ = te.estimate_value_band("Tender documents are obtainable on payment of a non-refundable "
                                                "deposit of R250.00 per set.")
    check(band is None, f"an unanchored document-fee amount must not be banded as a project value, got {band}")
    check(basis == "unknown", "basis should stay unknown for an unanchored amount")


# ---------------------------------------------------------------------------
# Scope summary
# ---------------------------------------------------------------------------

def test_scope_summary_from_description_is_labelled_not_a_summary():
    summary, source = te.extract_scope_summary("Road maintenance", "Routine maintenance of gravel roads in Ward 4.")
    check(summary == "Routine maintenance of gravel roads in Ward 4.", "scope summary should be the description text")
    check(source == "description_text", "scope_source should say this is raw description text, not a real summary")


def test_scope_summary_prefers_document_scope_heading_when_available():
    doc_text = "TENDER DATA\n\nSCOPE OF WORK\nThe works comprise rehabilitation of 12km of gravel road "\
               "including drainage structures and signage.\n\nRETURNABLE SCHEDULE\n..."
    summary, source = te.extract_scope_summary("Road works", "short advert text", document_text=doc_text)
    check("rehabilitation of 12km" in summary, f"should use the document's own SCOPE OF WORK text, got {summary!r}")
    check(source == "document_scope_snippet", "scope_source should say it came from the document, not the advert")


def test_scope_summary_none_when_nothing_available():
    summary, source = te.extract_scope_summary(None, None)
    check(summary is None and source is None, "no title/description/document should leave scope honestly null")


# ---------------------------------------------------------------------------
# enrich() end to end
# ---------------------------------------------------------------------------

def test_enrich_end_to_end_shape():
    result = te.enrich(
        "Appointment of a service provider for cleaning and security services",
        "Guarding, access control and cleaning services at municipal buildings for 24 months. "
        "The estimated contract value is R8 000 000, paid on a schedule of rates basis.",
        taxonomy=taxonomy.active(),
    )
    check("security_facilities" in result["industry_tags"], f"missing industry tag: {result}")
    check(result["pricing_model"] == "schedule_of_rates", f"pricing model wrong: {result['pricing_model']}")
    check(result["value_band"] == "R5-20m", f"value band wrong: {result['value_band']}")
    check(result["value_band_basis"] == "stated_in_text", "basis should be stated_in_text")
    check(result["confidence"] == "heuristic", "confidence should be heuristic with no document text supplied")
    check(result["boq_summary"]["items"] == [], "boq items should always be empty when no boq_items are supplied")
    check(result["needs_human_review"] is False, "needs_human_review should default to False")


# ---------------------------------------------------------------------------
# Real BOQ items wired into boq_summary (step 1 wiring - the parsing itself
# is tested in full in test_boq_extraction.py; this only checks enrich()
# actually plumbs a pre-parsed items list through, never fabricating or
# dropping it).
# ---------------------------------------------------------------------------

def test_enrich_wires_real_boq_items_through():
    items = [{"description": "Excavate trenches", "unit": "m3", "quantity": 120, "rate_zar": 85.5,
             "amount_zar": 10260.0}]
    result = te.enrich("Road upgrade", "Upgrade of gravel road including stormwater works.",
                       taxonomy=taxonomy.active(), boq_items=items)
    check(result["boq_summary"]["items"] == items, f"real boq_items should pass straight through, got {result['boq_summary']}")
    check(result["boq_summary"]["referenced"] is True, "boq_summary should be referenced=True when real items exist")
    check(result["confidence"] == "document_confirmed",
          "a tender with real boq_items should be document_confirmed even with no prose document_text")


def test_detect_boq_reference_never_fabricates_without_items():
    r = te.detect_boq_reference("Tenderers must complete the attached Bill of Quantities.")
    check(r["items"] == [], "no items supplied -> must stay empty, exactly as before this task")
    check("could not be confidently parsed" in r["note"] or "no matching document" in r["note"],
          f"note should explain why items are empty, got {r['note']!r}")


# ---------------------------------------------------------------------------
# LLM scope result wired into scope_summary/source_note (the LLM call/review
# loop itself is tested in full in test_scope_llm.py; this only checks
# enrich() uses it correctly - as a FALLBACK, only when the regex heading
# match didn't already succeed, and folds needs_human_review into
# source_note honestly, never silently).
# ---------------------------------------------------------------------------

def test_enrich_uses_llm_scope_result_only_as_a_fallback():
    # The regex path SUCCEEDS here (a real "SCOPE OF WORK" heading) - the
    # LLM result must be IGNORED even though one was supplied, since the
    # free/fast path already found a real answer.
    doc_text = "SCOPE OF WORK\nRehabilitation of 12km of gravel road.\n\nOTHER CLAUSES\n..."
    llm_result = ("An LLM-fabricated scope that must NOT be used", "document_scope_snippet", False, "LLM note")
    result = te.enrich("Road works", "short advert text", document_text=doc_text, taxonomy=taxonomy.active(),
                       llm_scope_result=llm_result)
    check("Rehabilitation of 12km" in result["scope_summary"],
          f"regex match should win over a supplied LLM result, got {result['scope_summary']!r}")

    # The regex path FAILS here (no heading at all) - the LLM result must be
    # used, and its needs_human_review flag folded into source_note.
    doc_text_no_heading = "TENDER DATA\n\nThe Contractor shall resurface Ward 4's internal roads over 18 months.\n"
    llm_result_flagged = ("Resurfacing of Ward 4's internal roads over 18 months.", "document_scope_snippet",
                          True, "LLM-extracted scope summary (3 review pass(es)). NEEDS HUMAN REVIEW: still unsure about scope")
    result2 = te.enrich("Road works", "short advert text", document_text=doc_text_no_heading,
                        taxonomy=taxonomy.active(), llm_scope_result=llm_result_flagged)
    check(result2["scope_summary"] == llm_result_flagged[0], f"LLM result should be used as the fallback, got {result2}")
    check(result2["scope_source"] == "document_scope_snippet", "LLM-derived scope uses the same source label as a real document read")
    check(result2["needs_human_review"] is True, "needs_human_review should be surfaced on the result")
    check("NEEDS HUMAN REVIEW" in result2["source_note"], f"the flag must be honestly recorded in source_note, got {result2['source_note']!r}")


# ---------------------------------------------------------------------------
# enrich_release() - the per-release heuristic hook for gov_sources.py
# ---------------------------------------------------------------------------

def test_enrich_release_is_heuristic_only():
    release = {
        "title": "Appointment of a service provider for guarding services",
        "description": "24-hour armed guarding and access control at regional offices for 36 months.",
        "documents": [{"title": "Bill_of_Quantities.xlsx", "url": "https://example.test/boq.xlsx"}],
        "procurement_category": None,
    }
    result = te.enrich_release(release, taxonomy=taxonomy.active())
    check("security_facilities" in result["industry_tags"], f"enrich_release should still tag industries, got {result}")
    check(result["confidence"] == "heuristic", "enrich_release never has document_text/boq_items - always heuristic")
    check(result["boq_summary"]["referenced"] is True, "a BOQ-named document should still be detected by title")
    check(result["boq_summary"]["items"] == [], "enrich_release never downloads/parses documents - items stay empty")


# ---------------------------------------------------------------------------
# Finding 409: _tender_context()/run() must not conflate "genuinely no
# discovered_opportunities row/documents" with "the read itself failed".
# ---------------------------------------------------------------------------

class _FakeClientNoDocs:
    """discovered_opportunities read for this tender succeeds, and finds
    nothing - the genuine "no documents" case."""

    def select(self, table, filters=None, order=None):
        check(table == "discovered_opportunities", f"unexpected table {table}")
        return []


class _FakeClientReadFails:
    """discovered_opportunities read for this tender raises - a transient
    Supabase/network problem, not a fact about the tender."""

    def select(self, table, filters=None, order=None):
        raise RuntimeError("GET discovered_opportunities failed: 503 Service Unavailable")


def test_tender_context_no_documents_is_not_an_error():
    ctx = te._tender_context(_FakeClientNoDocs(), {"id": "t1", "slug": "t1"}, log=lambda m: None)
    check(ctx["documents"] == [] and ctx["buyer"] is None, f"genuinely-empty context should be empty, got {ctx}")
    check(ctx["error"] is None, f"a successful (if empty) read must not be flagged as an error, got {ctx}")


def test_tender_context_read_failure_is_flagged_and_logged():
    logs = []
    ctx = te._tender_context(_FakeClientReadFails(), {"id": "t2", "slug": "t2-slug"}, log=logs.append)
    check(ctx["documents"] == [] and ctx["buyer"] is None,
          f"a failed read still degrades to an empty context (never crashes the batch), got {ctx}")
    check(ctx["error"] is not None, "a failed read must be flagged via a non-None 'error', not silently absorbed")
    check(any("t2-slug" in m and "503" in m for m in logs),
          f"the read failure must be logged (operator visibility) - got logs={logs}")


class _FakeClientRun:
    """Minimal fake of company_profiles.RestClient for run(): one tender
    whose discovered_opportunities read succeeds empty (ta), one whose read
    raises (tb). Tracks every PATCH (tags_updated_at write) and upsert
    (tender_scope_records write) so the test can assert tb is left alone."""

    def __init__(self):
        self.patched = []
        self.upserted = []
        self.tenders = [
            {"id": "ta", "slug": "ta-slug",
             "title": "Appointment of a service provider for guarding services",
             "description": "24-hour armed guarding and access control at regional offices for 36 months."},
            {"id": "tb", "slug": "tb-slug",
             "title": "Supply, implementation and support of an ERP system",
             "description": "The municipality requires a cloud-hosted ERP system including financial system."},
        ]

    def select(self, table, filters=None, order=None):
        if table == "tenders":
            return self.tenders
        if table == "discovered_opportunities":
            if (filters or {}).get("tender_id") == "tb":
                raise RuntimeError("GET discovered_opportunities failed: 503 Service Unavailable")
            return []
        return []

    def _req(self, method, path, body=None, prefer=None):
        if method == "PATCH":
            self.patched.append((path, body))
        return []

    def upsert(self, table, rows, on_conflict):
        self.upserted.extend(rows)
        return rows


def test_run_skips_a_tender_whose_document_lookup_failed():
    """The real-world shape of the bug: before the fix, a tender whose
    discovered_opportunities read raised still got silently enriched from
    the heuristic-only path AND permanently marked tags_updated_at (so a
    plain run() would never retry it) - with nothing logged. After the fix,
    that tender is skipped this run (left untagged, no scope row), while the
    other, genuinely-document-less tender is enriched normally."""
    fake = _FakeClientRun()
    orig_client = te._client
    te._client = lambda: fake
    logs = []
    try:
        te.run(log=logs.append)
    finally:
        te._client = orig_client

    patched_ids = [p[0] for p in fake.patched]
    upserted_ids = [r["tender_id"] for r in fake.upserted]
    check(any("id=eq.ta" in p for p in patched_ids), f"ta (no documents, read ok) should still be tagged, got {patched_ids}")
    check(not any("id=eq.tb" in p for p in patched_ids),
          f"tb (read failed) must NOT be permanently marked tags_updated_at, got {patched_ids}")
    check("ta" in upserted_ids, f"ta should still get a tender_scope_records row, got {upserted_ids}")
    check("tb" not in upserted_ids,
          f"tb must NOT get a (wrongly heuristic-confidence) tender_scope_records row this run, got {upserted_ids}")
    check(any("tb-slug" in m and "503" in m for m in logs), f"the read failure for tb must be logged, got logs={logs}")
    check(any("SKIPPED" in m and "tb-slug" in m for m in logs), f"tb's skip must be logged plainly, got logs={logs}")


class _FakeClientPatchFailure:
    """Three tenders, all with a genuinely empty (no error) discovered_
    opportunities read, so all three reach the PATCH loop at the end of
    run(). The SECOND tender's own PATCH raises - a real, reachable shape
    (a transient network blip, or the tender being deleted concurrently
    between the earlier SELECT and this later PATCH in a live, long-
    running batch)."""

    def __init__(self):
        self.patched = []
        self.upserted = []
        self.tenders = [
            {"id": "ta", "slug": "ta-slug", "title": "Guarding services",
             "description": "24-hour armed guarding and access control."},
            {"id": "tb", "slug": "tb-slug", "title": "Road rehabilitation",
             "description": "Rehabilitation of a provincial road."},
            {"id": "tc", "slug": "tc-slug", "title": "ERP system",
             "description": "Cloud-hosted ERP system including financial system."},
        ]

    def select(self, table, filters=None, order=None):
        if table == "tenders":
            return self.tenders
        return []

    def _req(self, method, path, body=None, prefer=None):
        if method == "PATCH":
            if "id=eq.tb" in path:
                raise RuntimeError("PATCH tenders failed: 404 Not Found (tender was deleted concurrently)")
            self.patched.append((path, body))
        return []

    def upsert(self, table, rows, on_conflict):
        self.upserted.extend(rows)
        return rows


def test_run_one_tenders_patch_failure_does_not_lose_the_rest_of_the_batch():
    """Finding 521: the per-tender tags_updated_at PATCH ran unguarded
    inside its own loop - one tender's PATCH raising used to abort the
    whole loop, losing every OTHER tender still left in it (not just the
    one that failed) AND the tender_scope_records upsert for every
    tender in this run, including ones already PATCHed successfully
    moments earlier (that upsert only runs once the PATCH loop finishes
    without raising). Every OTHER per-item failure in this module (a bad
    document, a missing API key, a transient LLM problem) already
    degrades just that one item and keeps going - this closes the one
    place that discipline wasn't followed."""
    fake = _FakeClientPatchFailure()
    orig_client = te._client
    te._client = lambda: fake
    logs = []
    raised = False
    try:
        te.run(log=logs.append, fetch_documents=False)
    except Exception:
        raised = True
    finally:
        te._client = orig_client

    check(not raised, "run() must not raise just because one tender's own PATCH failed")
    patched_ids = [p[0] for p in fake.patched]
    check("tenders?id=eq.ta" in patched_ids, f"ta (before the failure) should still be patched, got {patched_ids}")
    check("tenders?id=eq.tc" in patched_ids,
          f"tc (AFTER the failing tb in the loop) should still be patched - this is the fix, got {patched_ids}")
    check(not any("id=eq.tb" in p for p in patched_ids), "tb itself is never marked - its own PATCH genuinely failed")
    upserted_ids = [r["tender_id"] for r in fake.upserted]
    check(set(upserted_ids) == {"ta", "tb", "tc"},
          f"every tender's tender_scope_records row must still be written, including tb's and the ones after it, "
          f"got {upserted_ids}")
    check(any("tb" in m and "tag update failed" in m for m in logs), f"tb's own failure must be logged, got logs={logs}")


class _FakeClientScopeUpsertFailure:
    """Three tenders, all with a genuinely empty (no error) discovered_
    opportunities read, so all three reach the end-of-run tender_scope_
    records write. The SECOND tender's own row fails to upsert - a real,
    reachable shape (a transient network blip, or a single row's own
    content tripping a column constraint)."""

    def __init__(self):
        self.patched = []
        self.upserted = []
        self.tenders = [
            {"id": "ta", "slug": "ta-slug", "title": "Guarding services",
             "description": "24-hour armed guarding and access control."},
            {"id": "tb", "slug": "tb-slug", "title": "Road rehabilitation",
             "description": "Rehabilitation of a provincial road."},
            {"id": "tc", "slug": "tc-slug", "title": "ERP system",
             "description": "Cloud-hosted ERP system including financial system."},
        ]

    def select(self, table, filters=None, order=None):
        if table == "tenders":
            return self.tenders
        return []

    def _req(self, method, path, body=None, prefer=None):
        if method == "PATCH":
            self.patched.append((path, body))
        return []

    def upsert(self, table, rows, on_conflict):
        if any(r["tender_id"] == "tb" for r in rows):
            raise RuntimeError("POST tender_scope_records failed: 500 Internal Server Error")
        self.upserted.extend(rows)
        return rows


def test_run_one_tenders_scope_record_write_failure_does_not_lose_the_rest_of_the_batch():
    """Finding 631: the tender_scope_records write ran as ONE unguarded
    `client.upsert(..., scope_rows, ...)` call for the whole batch, after
    the (Finding 521-fixed) per-tender tags loop - the identical "once-up-
    front batch helper" shape, just on the write right after the loop
    instead of inside it. One bad row (or any transient failure on that
    single call) raised straight out of run(), losing EVERY tender's own
    tender_scope_records row for the entire run, including ones whose tags
    had already been committed moments earlier in the very same run."""
    fake = _FakeClientScopeUpsertFailure()
    orig_client = te._client
    te._client = lambda: fake
    logs = []
    raised = False
    try:
        te.run(log=logs.append, fetch_documents=False)
    except Exception:
        raised = True
    finally:
        te._client = orig_client

    check(not raised, "run() must not raise just because one tender's own tender_scope_records write failed")
    patched_ids = [p[0] for p in fake.patched]
    check(set(patched_ids) == {"tenders?id=eq.ta", "tenders?id=eq.tb", "tenders?id=eq.tc"},
          f"every tender's tags should still be patched regardless of the scope-record write, got {patched_ids}")
    upserted_ids = [r["tender_id"] for r in fake.upserted]
    check(set(upserted_ids) == {"ta", "tc"},
          f"ta and tc's own tender_scope_records rows must still be written even though tb's failed, "
          f"got {upserted_ids}")
    check(any("tb" in m and "tender_scope_records write failed" in m for m in logs),
          f"tb's own write failure must be logged, got logs={logs}")


def main():
    test_cross_industry_tags()
    test_gibberish_text_tags_empty_not_wrong()
    test_pricing_model()
    test_boq_reference_never_fabricates_items()
    test_value_band_null_when_unknown()
    test_value_band_stated_amount_is_banded_correctly()
    test_value_band_single_digit_amount_still_matches()
    test_value_band_ignores_unanchored_rand_amounts()
    test_scope_summary_from_description_is_labelled_not_a_summary()
    test_scope_summary_prefers_document_scope_heading_when_available()
    test_scope_summary_none_when_nothing_available()
    test_enrich_end_to_end_shape()
    test_enrich_wires_real_boq_items_through()
    test_detect_boq_reference_never_fabricates_without_items()
    test_enrich_uses_llm_scope_result_only_as_a_fallback()
    test_enrich_release_is_heuristic_only()
    test_tender_context_no_documents_is_not_an_error()
    test_tender_context_read_failure_is_flagged_and_logged()
    test_run_skips_a_tender_whose_document_lookup_failed()
    test_run_one_tenders_patch_failure_does_not_lose_the_rest_of_the_batch()
    test_run_one_tenders_scope_record_write_failure_does_not_lose_the_rest_of_the_batch()
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
