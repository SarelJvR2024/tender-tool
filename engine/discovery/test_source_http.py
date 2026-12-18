"""
Offline tests for source_http.py's shared helpers that aren't already
exercised through a specific reader's own test file (e.g. iso_sast_closing()
is covered via lephalale.py/randwater.py/etc's own tests). No network, except
http_get()'s own size-cap test below, which needs a real response to bound -
a local loopback HTTPServer, same technique
engine/general/test_process_general_jobs.py's own
test_http_get_rejects_a_response_past_the_size_cap_instead_of_reading_it_all_into_memory()
uses for the identical guard on that sibling path.

Run: python3 engine/discovery/test_source_http.py   (exit 1 on any failure)
"""
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import source_http as sh  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


# --- strip_title_artifacts(): Batch 2B Touch-ups, Sarel's own live examples ---

check("none in, none out", sh.strip_title_artifacts(None) is None)
check("empty string unchanged", sh.strip_title_artifacts("") == "")

r = sh.strip_title_artifacts("GA Mathebula / Supply and delivery of office furniture")
check("compiler-initials prefix stripped", r == "Supply and delivery of office furniture", r)

r = sh.strip_title_artifacts("Routine road maintenance contract 2026(Re-Advert)")
check("trailing (Re-Advert) stripped, no space before it", r == "Routine road maintenance contract 2026", r)

r = sh.strip_title_artifacts("Supply of fuel tankers - 2026 (RE-ADVERT)")
check("(RE-ADVERT), upper-case and hyphen-spaced, stripped", r == "Supply of fuel tankers - 2026", r)

r = sh.strip_title_artifacts("GA Mathebula / Rehabilitation of access road (Re-Advert)")
check("both artifacts in one title stripped together", r == "Rehabilitation of access road", r)

# A real tender title that happens to start with a province code + a
# Title-Case word + "/" must NOT be mistaken for a compiler's initials.
r = sh.strip_title_artifacts("KZN Roads / Bridges Maintenance Batch 3")
check("real KZN-prefixed title is not mistaken for a compiler sign-off", r == "KZN Roads / Bridges Maintenance Batch 3", r)

r = sh.strip_title_artifacts("Supply and delivery of IBR roofing sheets for the Klipfontein Dam project")
check("an ordinary title with neither artifact is unchanged", r == "Supply and delivery of IBR roofing sheets for the Klipfontein Dam project", r)

# Three initials (not the exact two-letter shape of the real example) is
# left alone - only the literal shape seen in Sarel's own example is stripped.
r = sh.strip_title_artifacts("GAM Mathebula / Supply and delivery of office furniture")
check("3-letter initials are not treated as a compiler prefix", r == "GAM Mathebula / Supply and delivery of office furniture", r)

# --- http_get(): Finding 591 (standing QA/robustness review, discovery rotation) ---
#
# http_get() is the one shared GET every direct-buyer reader in this module
# calls (etenders_portal.py, eskom_bulletin.py, transnet_etenders.py,
# capetown_procurement.py, cidb_tenders.py, dbsa_procurement.py, kouga.py,
# lephalale.py - including its own direct batch-PDF downloads, not just
# listing-page HTML - randwater.py, sars_procurement.py,
# vaal_central_water.py, watch_tender_updates.py). It called r.read() with
# no size bound at all - the exact OOM risk assess_tender.py's own
# MAX_DOCUMENT_BYTES/_read_bounded() guard (and
# download_discovered_documents.py's own independent copy of the identical
# guard, and process_general_jobs.py's own copy, Finding 589) already exists
# to close for three sibling download paths elsewhere in this engine - never
# swept to this one, even though it is the single most widely shared of them
# all. A misconfigured or oversized buyer response (Content-Length correctly
# declaring an oversized body, or simply no Content-Length header at all with
# a large real body) used to be read entirely into memory before anything
# noticed.

# Cap shrunk for the test only (same technique the sibling guards' own tests
# use) - a real 100MB transfer per case would make this test slow for no
# extra coverage; the logic being proven doesn't depend on the cap's
# real-world value.
_real_cap = sh.MAX_RESPONSE_BYTES
sh.MAX_RESPONSE_BYTES = 1000


class _DeclaredOversized(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b"x" * (sh.MAX_RESPONSE_BYTES + 1)
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))  # correctly declared, over the cap
        self.end_headers()
        self.wfile.write(body)


class _NoContentLengthOversized(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b"y" * (sh.MAX_RESPONSE_BYTES + 1)
        self.send_response(200)
        self.end_headers()  # no Content-Length at all
        self.wfile.write(body)


class _SmallRealListing(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b"<html>a real, ordinary small listing page</html>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


try:
    for handler, name in ((_DeclaredOversized, "a correctly-declared, oversized Content-Length header"),
                           (_NoContentLengthOversized, "no Content-Length header at all, oversized body")):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/"
            try:
                sh.http_get(url, timeout=10, retries=1)
                raised = False
            except ValueError:
                raised = True
            check(f"http_get() rejects an oversized response ({name}) rather than reading it all into memory",
                  raised)
        finally:
            srv.shutdown()
            srv.server_close()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SmallRealListing)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/"
        data = sh.http_get(url, timeout=10, retries=1)
        check("a real, ordinary small listing page is still read through unchanged",
              data == b"<html>a real, ordinary small listing page</html>", data)
    finally:
        srv.shutdown()
        srv.server_close()
finally:
    sh.MAX_RESPONSE_BYTES = _real_cap


print(f"\n{len(FAILS)} failure(s)")
if FAILS:
    sys.exit(1)
