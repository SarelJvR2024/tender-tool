"""
Shared plumbing for the direct government-buyer readers (etenders_portal.py,
eskom_bulletin.py, transnet_etenders.py, capetown_procurement.py, and the
SANRAL adapter in gov_sources.py): polite HTTP with retries, SAST date
parsing, tender-reference normalisation, and the one release shape every
reader returns.

The release shape is etenders_national.normalize()'s (ocid, contract_number,
title, description, buyer, procurement_category, closing_date, is_closed,
documents[{title, url}], awards, contracts, has_award_data) - so
assess_tender.read_release()/score_release(), watch_new_tenders.fan_out() and
seed_supabase_opportunities.to_row() take a release from any source unchanged -
plus listing fields only a buyer's own listing carries:

  source, source_id, source_url     where it was read, and its id there
  status                            'advertised' | 'cancelled' | 'closed' | 'awarded' | None
  province, tender_type             as the listing states them
  briefing                          {date, compulsory, venue} or None
  published_date, modified_date     the listing's own timestamps
  listing_sources                   [{source, source_id, url}] - every source that
                                    lists this tender (gov_sources.merge() fills it)

`ocid` is the OCDS ocid for a tender published through National Treasury's
eTenders portal (ocds-9t57fa-<portal id>, the join rule confirmed in
Award-Outcomes-Findings.md section 2). A tender only a buyer's own site lists
has no OCDS ocid, so `ocid` carries a source-namespaced stable key instead
(e.g. "eskom-bulletin:73478"). It is the listing's identity everywhere the
pipeline keys on ocid (the watch's seen store, discovered_opportunities'
(company_id, ocid) upsert, tenders.ocid on pursue), so a direct-site tender
is never inserted twice. gov_sources.merge() swaps it for the portal's real
ocid when the same tender is on both.
"""
import datetime
import json
import re
import time
import urllib.error
import urllib.request

USER_AGENT = "Mozilla/5.0 (tender-tool discovery; public tender listings)"
SAST = datetime.timezone(datetime.timedelta(hours=2))


MAX_RETRY_AFTER = 30  # seconds - a cap on a 429's own Retry-After, so one
# slow/misconfigured source can't stall a whole scheduled run on its own say-so

MAX_RESPONSE_BYTES = 100 * 1024 * 1024  # 100MB - same cap and same reasoning
# as assess_tender.py's own MAX_DOCUMENT_BYTES and
# download_discovered_documents.py's own independent copy of the identical
# guard: this is the one shared GET every direct-buyer reader in this module
# calls (the module docstring's own list, plus cidb_tenders.py,
# dbsa_procurement.py, kouga.py, lephalale.py, randwater.py,
# sars_procurement.py, vaal_central_water.py, watch_tender_updates.py) -
# including lephalale.py's own direct batch-PDF downloads
# (`sh.http_get(url, ...)`), not just small listing-page HTML - and it never
# checked a size at all before reading a whole response into memory. A real
# OOM risk for the whole discovery run from one misconfigured/oversized
# buyer response, on any one of those readers' turn. Standing QA/robustness
# review, Finding 591: the guard already built independently for the two
# discovery-adjacent document-download paths, and swept to the general-engine
# side (Finding 589), never reached this shared listing/document GET that
# every direct-site reader in this module depends on.


def _read_bounded(r, max_bytes=MAX_RESPONSE_BYTES):
    """Reads at most max_bytes+1 bytes from an open response, raising
    ValueError if the real body is larger - Content-Length is checked first
    (fails fast without reading anything) but the bounded read() is what
    actually enforces the cap, since Content-Length can be absent or wrong.
    Same logic as assess_tender._read_bounded() /
    download_discovered_documents._read_bounded() /
    process_general_jobs._read_bounded()."""
    declared = r.headers.get("Content-Length")
    if declared:
        try:
            declared_n = int(declared)
        except ValueError:
            declared_n = None  # not parseable - the bounded read below is authoritative anyway
        if declared_n is not None and declared_n > max_bytes:
            raise ValueError(f"declared Content-Length {declared} exceeds the {max_bytes}-byte cap")
    data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"response exceeds the {max_bytes}-byte cap (stopped at {len(data)} bytes)")
    return data


def http_get(url, timeout=90, retries=3, backoff=2.0, headers=None):
    """Bytes of a GET. Retries on network errors and 5xx (government sites
    drop connections under load - seen on etenders.gov.za and nra.co.za)
    and on 429 (rate-limited, not broken - confirmed live 2026-10-20 that
    treating it identically to a permanent 4xx meant one source hitting its
    own rate limit lost that source's listings for the whole run with zero
    retry); any other 4xx is raised at once (it won't fix itself). Raises
    ValueError, not retried, if the body exceeds MAX_RESPONSE_BYTES - a cap
    violation is a misconfigured/wrong response, not a transient failure."""
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                return _read_bounded(r, MAX_RESPONSE_BYTES)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                last = e
                retry_after = e.headers.get("Retry-After") if e.headers else None
                try:
                    wait = min(float(retry_after), MAX_RETRY_AFTER) if retry_after else backoff * (attempt + 1)
                except ValueError:
                    wait = backoff * (attempt + 1)  # Retry-After can be an HTTP-date, not just seconds
                time.sleep(max(wait, 0))
                continue
            if e.code < 500:
                raise
            last = e
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = e
        time.sleep(backoff * (attempt + 1))
    raise RuntimeError(f"GET {url.split('?')[0]} failed after {retries} attempts: {last}")


def http_json(url, **kw):
    return json.loads(http_get(url, **kw).decode("utf-8", errors="replace"))


_US_DT = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AP]M)?)?$", re.I)

_MONTH_ABBR = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
# "23 Oct 2026 16:00" (Rand Water's own ASPxNewsControl date format, confirmed
# from a real saved page, 2026-10-20) - day, English month abbreviation, year,
# 24-hour time. Distinct from the three formats already handled above: no
# slashes, month is a name not a number, so it can't collide with _US_DT or
# the ISO/`/`-normalised path below. The month group also accepts a full name
# ("11 September 2026", "08 SEPTEMBER 2026" - Vaal Central Water's own
# "Date uploaded"/"Closing date" fields, confirmed from a real saved page,
# 2026-10-20, mixing full-name and abbreviated months on the same listing) -
# only the first 3 letters are looked up, so both forms resolve the same way.
_DMY_DT = re.compile(r"^(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})(?:\s+(\d{1,2}):(\d{2}))?$")


def parse_sast(value):
    """A listing's date/time -> aware datetime in SAST, or None. Accepts ISO
    ('2026-11-16T12:00:00', with or without fraction/offset), US-style
    ('11/30/2026 3:00:00 PM', Transnet), '2026/10/28' (Cape Town) and
    '23 Oct 2026 16:00' (Rand Water) and '11 September 2026' / '08 SEPTEMBER
    2026' (Vaal Central Water, full month name, either case). A naive value
    is SAST (every SA government listing states local time). Year 1 (the
    portal's '0001-01-01' placeholder) is None."""
    if not value:
        return None
    s = str(value).strip()
    dt = None
    dmy = _DMY_DT.match(s)
    us = _US_DT.match(s) if not dmy else None
    if dmy:
        d, mon, y, hh, mm = dmy.groups()
        month = _MONTH_ABBR.get(mon[:3].lower())
        if month is None:
            return None  # an unrecognised month name - unreadable, same as a malformed ISO value
        try:
            dt = datetime.datetime(int(y), month, int(d), int(hh or 0), int(mm or 0))
        except ValueError:
            return None
    elif us:
        mo, d, y, hh, mm, ss, ap = us.groups()
        hh = int(hh or 0)
        if ap:
            hh = hh % 12 + (12 if ap.upper() == "PM" else 0)
        # The regex only checks digit counts, so "13/45/2026" or "11/30/2026
        # 25:00" reached datetime() and raised - out of every merge/change loop
        # over the whole feed (gov_sources, tender_changes), so one buyer's
        # typo dropped every other listing too. Unreadable = None, the same as
        # an unreadable ISO value just below.
        try:
            dt = datetime.datetime(int(y), int(mo), int(d), hh, int(mm or 0), int(ss or 0))
        except ValueError:
            return None
    else:
        s2 = s.replace("/", "-").replace("Z", "+00:00")
        s2 = re.sub(r"(\.\d{6})\d+", r"\1", s2)  # .9495246 -> .949524 (7-digit .NET fractions)
        try:
            dt = datetime.datetime.fromisoformat(s2)
        except ValueError:
            return None
    if dt.year < 1900:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SAST)
    return dt.astimezone(SAST)


def parse_utc(value):
    """A system timestamp (a document's or a cancellation's dateModified) ->
    aware datetime, or None. The eTenders portal gives these naive; its own
    OCDS export publishes the identical values with a 'Z', so a naive value
    here is UTC. (Closing, briefing and publish dates are local SAST -
    parse_sast - because OCDS's 'Z' on '...T12:00:00Z' closing times is
    plainly wrong: tenders close at local noon.)"""
    if not value:
        return None
    s = re.sub(r"(\.\d{6})\d+", r"\1", str(value).strip().replace("Z", "+00:00"))
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.year < 1900:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)).astimezone(SAST)


def iso_utc(value):
    dt = parse_utc(value)
    return dt.isoformat() if dt else None


def iso_sast(value):
    dt = parse_sast(value) if not isinstance(value, datetime.datetime) else value
    return dt.isoformat() if dt else None


def iso_sast_closing(value):
    """Like iso_sast(), but for a CLOSING date/time specifically, from a
    source confirmed to give a date only, never a time (Rand Water, Kouga,
    Vaal Central Water, Lephalale's own batch PDFs - each checked at its own
    call site). parse_sast()'s midnight default is correct there as a generic
    "no time given" marker (it also backs published_date, where midnight is
    harmless), but a real tender closing deadline is never actually midnight
    - no SA public-tender submission window runs through the night - so for
    this field specifically a bare date defaults to 11:00 SAST, the standard
    closing time, same as the General pack compiler's own placeholder
    (Batch 2B, Sarel's own live feedback). Only call this where the source is
    already known date-only; a source that can genuinely report a real
    midnight closing time should keep using iso_sast()."""
    dt = parse_sast(value) if not isinstance(value, datetime.datetime) else value
    if dt is None:
        return None
    if dt.hour == 0 and dt.minute == 0 and dt.second == 0:
        dt = dt.replace(hour=11)
    return dt.isoformat()


def is_past(value, now=None):
    dt = parse_sast(value)
    if dt is None:
        return False  # unknown is not expired - same rule as etenders_national.normalize()
    return dt <= (now or datetime.datetime.now(SAST))


_REF_PREFIX = re.compile(r"^\s*(?:CONTRACT\s+)?(?:SANRAL\s*)?(?:CONTRACT\s*)?[:\-]?\s*", re.I)


def norm_ref(ref):
    """Tender number -> a comparison key. Buyers type the same number several
    ways across their own site and the eTenders portal ("CONTRACT SANRAL:
    C.003-092-2024/1F" vs "C-003-092-2024/1F", "N.011-010-2027/1F" vs
    "N011-010-2027/1F ", trailing " - Bidders list"), so: drop a leading
    "CONTRACT [SANRAL]:" and keep only letters and digits, upper-cased."""
    if not ref:
        return ""
    s = _REF_PREFIX.sub("", str(ref))
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def clean(text):
    if text is None:
        return None
    t = re.sub(r"\s+", " ", str(text)).strip()
    return t or None


# SA province codes and common buyer/department acronyms that share the
# <2-letter initials><space><Capitalised word> shape _COMPILER_PREFIX looks
# for - excluded so a real title that happens to start with one is never
# touched (e.g. "KZN Roads Maintenance..." is a real title, not an officer's
# initials).
_SAFE_TITLE_PREFIXES = {"EC", "FS", "GP", "KZN", "LP", "MP", "NC", "NW", "WC", "DOT", "SARS"}
# A tender officer's own "<Initials> <Surname> /" typed ahead of the real
# title (sign-off bleeding into the free-text description box) - e.g.
# "GA Mathebula / Supply and delivery of..." (Batch 2B Touch-ups, Sarel's own
# live feedback). Deliberately narrow (exactly 2 capital initials, no
# periods, a Capitalised word, then "/") since no raw eTenders sample with
# this artifact was found in this repo's own fixtures to verify a looser
# pattern against.
_COMPILER_PREFIX = re.compile(r"^([A-Z]{2})\s+([A-Z][a-z]{2,})\s*/\s*")
# A re-advertised notice's own trailing marker - "...2026(Re-Advert)",
# "... (RE-ADVERT)" - never real title content.
_RE_ADVERT_SUFFIX = re.compile(r"[\s\-]*\(\s*re[\s-]?advert\s*\)\s*$", re.I)


def strip_title_artifacts(title):
    """eTenders-specific notice-header noise that leaks into the buyer's own
    free-text title/description field, not a separate structured field this
    reader already drops (see this module's own contact-person minimisation
    in etenders_portal.py) - call only on a title already read from eTenders
    (etenders_portal.py, etenders_national.py), not a different buyer's own
    site, whose title conventions this wasn't checked against."""
    if not title:
        return title
    t = title
    m = _COMPILER_PREFIX.match(t)
    if m and m.group(1) not in _SAFE_TITLE_PREFIXES and m.group(2).upper() not in _SAFE_TITLE_PREFIXES:
        t = t[m.end():]
    t = _RE_ADVERT_SUFFIX.sub("", t)
    return clean(t)


def release(**kw):
    """The common release dict, with every key present (None/[] defaults)."""
    base = {
        "ocid": None, "contract_number": None, "title": None, "description": None, "buyer": None,
        "procurement_category": None, "closing_date": None, "opening_date": None, "is_closed": False,
        "documents": [], "awards": [], "contracts": [], "has_award_data": False,
        "source": None, "source_id": None, "source_url": None, "status": None,
        "province": None, "tender_type": None, "briefing": None,
        "published_date": None, "modified_date": None, "listing_sources": [],
    }
    base.update(kw)
    if not base["listing_sources"] and base["source"]:
        base["listing_sources"] = [{"source": base["source"], "source_id": base["source_id"],
                                    "url": base["source_url"]}]
    base["is_closed"] = is_past(base["closing_date"])
    return base
