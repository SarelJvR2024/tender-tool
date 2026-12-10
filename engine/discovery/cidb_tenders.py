"""
Discovery, direct buyer reader: the Construction Industry Development
Board's OWN procurement (cidb.org.za/cidb-tenders/current-tenders/) - not
the contractor-registration/grading system this product already reads
elsewhere (cidbGrading.ts), CIDB's own buying as an organisation.

The page's visible table is rendered client-side from a plain JSON feed
(cidb.org.za/tenders.json - found via the page's own JS, no API key, no
login) - checked live 2026-10-18: 34 rows total. Every row's own "status"
field reads "active" regardless of outcome (confirmed on rows the site
itself labels Awarded/Closed) - the real state is "realstatus"
("Open"/"Closed"/"Awarded"/etc, 1 Open of 34 checked). No explicit
closing-date field is published (only advert/award timestamps) -
closing_date is left unset, same "unknown is not expired" convention every
other reader in this package uses for a field its source doesn't state.

`description` is sometimes NOT plain text: checked live 2026-11-07, 8 of 25
reachable rows (Awarded, so not yet seen on an Open row, but a real,
recurring base rate on this exact feed, not a one-off) embed a raw HTML
`<a href="...">Click here</a> to download the Pricing Schedule.`/Addendum
sentence - a second real document (a pricing schedule or addendum) that
isn't in tender_advert_file or tender_briefing_file at all, and would be
silently missing from `documents` entirely. One row (cidb 005 2526) even
has a malformed tag (`href=...xlsx"` with no opening quote) - the real
site's own markup, not a hypothetical. `_extract_description_links()`
pulls any such link(s) out into `documents` and strips the markup back to
plain text for `title`/`description`, tolerating the unquoted-href case.

Usage:
    python3 cidb_tenders.py [--out FILE.json]
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import source_http as sh  # noqa: E402

SOURCE = "cidb_tenders"
BASE = "https://www.cidb.org.za"
FEED_URL = BASE + "/tenders.json"
BUYER = "Construction Industry Development Board (cidb)"

# href's value may or may not be quoted (a real row on this feed, cidb 005
# 2526, has `href=https://...xlsx"` - a missing opening quote with the
# closing one still there) - `"?` on both sides tolerates either shape.
# The captured trailing text (after the optional "to download ") becomes
# the document's title; it falls back to the anchor's own text ("Click
# here" is not useful, but better than nothing) when there is none.
_DESC_LINK_RE = re.compile(
    r'<a\s+[^>]*?href\s*=\s*"?([^"\s>]+)"?[^>]*>([^<]*)</a>\s*(?:to\s+download\s+)?([^.\r\n<]*)\.?',
    re.I,
)


def _extract_description_links(description):
    """(documents, plain_text) - any <a href=...> link(s) embedded in a
    cidb description, pulled out as real documents, with the markup
    stripped from the text so what's shown to a bidder is the real
    sentence, not literal HTML.

    Finding (standing QA/robustness review, discovery rotation): `row.get(
    "description")` from this JSON feed is not reliably a string - a
    non-empty, non-string value (e.g. an int) is truthy, so the old `not
    description` guard let it through to `"<" not in description`, which
    raises TypeError on anything not a string/iterable-of-chars. Confirmed
    real by reproducing it directly: a single such row anywhere in the feed
    crashed fetch_releases() entirely, losing every OTHER, perfectly good
    open tender too - the same "malformed JSON value from an external feed"
    bug class Finding 546 found for etenders_national.py's own category
    field. Coerced defensively before the HTML check, same as every other
    raw feed field already routed through sh.clean()."""
    if not description:
        return [], description
    if not isinstance(description, str):
        description = str(description)
    if "<" not in description:
        return [], description
    docs = []
    for m in _DESC_LINK_RE.finditer(description):
        title = sh.clean(m.group(3)) or sh.clean(m.group(2)) or "Linked document"
        docs.append({"title": title, "url": m.group(1)})
    text = re.sub(r"<a\s+[^>]*>[^<]*</a>", "", description)
    text = re.sub(r"<[^>]+>", "", text)
    return docs, text


def fetch_feed():
    return sh.http_json(FEED_URL, timeout=60)


def _realstatus(row):
    """row["realstatus"] as a lowercase string - never a raw, possibly
    non-string value. Same Finding as _extract_description_links() above:
    a non-string, truthy realstatus (confirmed reachable - the field is
    free-form on this feed) used to reach `.lower()` directly and raise
    AttributeError, crashing the whole batch."""
    return (sh.clean(row.get("realstatus")) or "").lower()


def normalize(row):
    desc_docs, plain_description = _extract_description_links(row.get("description"))
    advert = row.get("tender_advert_file")
    docs = [{"title": "Tender advert", "url": advert}] if advert else []
    briefing_doc = row.get("tender_briefing_file")
    if briefing_doc:
        docs.append({"title": "Briefing document", "url": briefing_doc})
    docs += [d for d in desc_docs if d["url"] not in {x["url"] for x in docs}]
    realstatus = _realstatus(row)
    return sh.release(
        ocid=f"cidb-tenders:{row.get('tender_ID')}",
        contract_number=sh.clean(row.get("bid_number")),
        title=sh.clean(plain_description),
        description=sh.clean(plain_description),
        buyer=BUYER,
        documents=docs,
        source=SOURCE, source_id=str(row.get("tender_ID")),
        source_url=BASE + "/cidb-tenders/current-tenders/",
        status="advertised" if realstatus == "open" else (realstatus or None),
        published_date=sh.iso_sast(row.get("tender_advert_date_time")),
        modified_date=sh.iso_sast(row.get("tender_awards_date_time")),
    )


def fetch_releases(log=print):
    # Finding (standing QA/robustness review, discovery rotation): this
    # used to be a single unguarded list comprehension - no per-row
    # isolation at all, the same architecturally-missing-resilience gap
    # Finding 549 fixed for eskom_bulletin.py's own fetch_releases(). One
    # row failing to normalize (confirmed real above - a non-string
    # description/realstatus) lost every OTHER already-processed row too,
    # not just the bad one. Each row is now isolated in its own try/except,
    # logging and continuing, matching this package's established pattern.
    data = fetch_feed()
    rows = data.get("tm_tenders") or []
    out = []
    for r in rows:
        try:
            if _realstatus(r) != "open":
                continue
            out.append(normalize(r))
        except Exception as e:
            log(f"  WARNING: cidb tender {r.get('tender_ID')} failed to normalize: {e}")
    log(f"  cidb tenders: {len(out)} open of {len(rows)} listed ({data.get('tender_count')} reported by the feed)")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    rels = fetch_releases()
    for r in rels[:15]:
        print(f"  {(r['contract_number'] or '-'):>20}  {(r['title'] or '')[:65]}")
    if args.out:
        with open(args.out, "w") as f:
            json.dump(rels, f, indent=2)
        print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
