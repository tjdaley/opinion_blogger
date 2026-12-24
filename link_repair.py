"""
link_repair.py - Re-point opinion links whose media id has gone dead.

search.txcourts.gov hands out a MediaVersionID per document, and those ids do
not live forever. When one dies the URL still answers 200 with a valid PDF --
the Texas Judicial Branch website rendered to four pages, navigation menus
where an opinion should be. Nothing downstream can tell the difference by size
or status code, so a dead link quietly becomes a blog post about nothing.

The case's own docket page still lists its documents, so the current id can be
read straight off Case.aspx and the stored link repaired.

    python link_repair.py --scan                 find cases whose PDF is site chrome
    python link_repair.py --case 05-24-00312-CV  look up one case, change nothing
    python link_repair.py --scan --apply         repair every case found

Nothing is written without --apply.
"""
import argparse
import glob
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

import fitz  # pyright: ignore[reportMissingTypeStubs]
import requests
from bs4 import BeautifulSoup

from core import BROWSER_HEADERS, OPINION_LOCAL_PATH, http, is_site_chrome
from db.connection import court_opinion_repo, opinion_tracking_repo
from util.loggerfactory import LoggerFactory
from util.settings import settings

logger = LoggerFactory.create_logger(__name__)

BASE_URL = settings.coa_base_url

# "[ PDF/271 KB ]" -- the bigger file is the opinion, not the notice that one
# issued, which is why size breaks the tie between same-named documents.
_SIZE = re.compile(r"PDF\s*/\s*([\d.]+)\s*(KB|MB)", re.I)


def court_param(court: str) -> Optional[str]:
    """Map a stored court code to the coa query parameter Case.aspx expects."""
    court = (court or "").strip().upper()
    if court.startswith("COA") and court[3:].isdigit():
        return f"coa{int(court[3:]):02d}"
    logger.warning("No Case.aspx mapping for court %r; only the courts of appeals "
                   "are handled here.", court)
    return None


def _pdf_size_kb(text: str) -> float:
    m = _SIZE.search(text or "")
    if not m:
        return 0.0
    size = float(m.group(1))
    return size * 1024 if m.group(2).upper() == "MB" else size


def opinion_links(case_number: str, court: str) -> List[Tuple[float, str, str]]:
    """Every opinion document the case's docket page currently offers.

    Returns (size_kb, label, url), largest first. Rows whose document type is
    not an opinion -- briefs, mandates, judgments, and the notices that say an
    opinion issued -- are left out.
    """
    coa = court_param(court)
    if not coa:
        return []
    url = f"{BASE_URL}Case.aspx?cn={case_number}&coa={coa}"
    try:
        resp = http.get(url, headers=BROWSER_HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        logger.error("Could not reach the docket page for %s: %s", case_number, e)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    found: List[Tuple[float, str, str]] = []
    for a in soup.find_all("a", href=lambda x: x and "SearchMedia.aspx" in x):
        href = a["href"]  # type: ignore
        if "DT=Opinion" not in href:
            continue
        row = a.find_parent("tr")
        cells = [c.get_text(" ", strip=True) for c in row.find_all("td")] if row else []
        label = next((c for c in cells if "opinion" in c.lower()), "")
        if not label:
            continue
        link = href if href.startswith("http") else BASE_URL.rstrip("/") + "/" + href.lstrip("/")
        found.append((_pdf_size_kb(a.get_text()), label, link))
    found.sort(reverse=True)
    return found


def verify_opinion(url: str, case_number: str) -> Tuple[bool, str, bytes]:
    """Fetch a candidate link and decide whether it really is the opinion."""
    try:
        resp = requests.get(url, headers={**BROWSER_HEADERS, "Accept": "application/pdf,*/*"},
                            timeout=40)
        resp.raise_for_status()
    except Exception as e:
        return False, f"download failed: {e}", b""

    try:
        with fitz.open(stream=resp.content, filetype="pdf") as doc:
            pages = doc.page_count
            text = "".join(p.get_text() for p in doc)
    except Exception as e:
        return False, f"not a readable PDF: {e}", b""

    if is_site_chrome(text):
        return False, "still the court website", resp.content
    if not text.strip():
        return False, "no text layer", resp.content
    # The opinion names its own cause number; a document that does not is some
    # other case's paperwork.
    bare = case_number.replace("-", "")
    flat = re.sub(r"[^0-9A-Za-z]", "", text)
    if bare.upper() not in flat.upper():
        return False, f"does not mention {case_number}", resp.content
    return True, f"{pages} pages, {len(text):,} chars", resp.content


def chrome_cases() -> List[str]:
    """Case numbers whose stored PDF is the court website rather than an opinion."""
    hits: List[str] = []
    for path in sorted(glob.glob(os.path.join(OPINION_LOCAL_PATH, "*.pdf"))):
        try:
            with fitz.open(path) as doc:
                text = "".join(p.get_text() for p in doc)
        except Exception:
            continue
        if is_site_chrome(text):
            hits.append(os.path.basename(path)[:-4])
    return hits


def repair(case_number: str, apply_changes: bool) -> Dict[str, str]:
    """Find a live opinion link for one case and, with --apply, store it."""
    row = opinion_tracking_repo.select_one(condition={"case_number": case_number})
    if not row:
        return {"case": case_number, "result": "no tracking row"}

    candidates = opinion_links(case_number, row.court)
    if not candidates:
        return {"case": case_number, "result": "no opinion document on the docket page"}

    for size_kb, label, url in candidates:
        ok, detail, content = verify_opinion(url, case_number)
        if not ok:
            logger.info("%s: rejected %s (%.0f KB) -- %s", case_number, label, size_kb, detail)
            continue
        if url == (row.opinion_link or ""):
            return {"case": case_number, "result": f"stored link is already live ({detail})"}
        if not apply_changes:
            return {"case": case_number, "result": f"WOULD REPAIR -> {label} ({detail})",
                    "url": url}

        path = os.path.join(OPINION_LOCAL_PATH, f"{case_number}.pdf")
        with open(path, "wb") as f:
            f.write(content)
        row.opinion_link = url
        opinion_tracking_repo.update(row.id, row.model_dump(mode="json"))
        logger.info("%s: repaired -> %s", case_number, url)
        return {"case": case_number, "result": f"REPAIRED ({detail})", "url": url}

    return {"case": case_number,
            "result": "every opinion document on the docket page failed verification"}


# ---------------------------------------------------------------------------
# The coa= parameter the old scraper never evaluated.
#
# Until the txcourts site rebuild, the scraper copied the opinion href straight
# off an ASP.NET page whose coa value is built in JavaScript, and stored the
# unevaluated expression:
#
#     ...&coa=" + this.CurrentWebState.CurrentCourt + @"&DT=Opinion
#
# SearchMedia.aspx resolves by MediaID and ignores coa, so these URLs do serve
# the right PDF -- byte identical to the repaired form. This is cosmetic: it
# only matters because a reader who hovers or copies the link sees the junk.
# ---------------------------------------------------------------------------
ARTIFACT = "CurrentWebState"
_COA_PARAM = re.compile(r"coa=[^&<>]*CurrentWebState[^&<>]*")


def repair_coa_param(text: Optional[str], court: str) -> Tuple[Optional[str], int]:
    """Swap the unevaluated coa expression for the court's real parameter."""
    if not text or ARTIFACT not in text:
        return text, 0
    param = court_param(court)
    if not param:
        return text, 0
    fixed, n = _COA_PARAM.subn("coa=" + param, text)
    return fixed, n


def _all_rows(client, table: str, columns: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    off = 0
    while True:
        got = client.table(table).select(columns).range(off, off + 999).execute()
        if not got.data:
            return rows
        rows += got.data
        off += 1000


def coa_param_targets() -> Dict[str, List[Dict[str, Any]]]:
    """Every stored field still carrying the unevaluated expression."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for repo, table, cols, fields in (
        (court_opinion_repo, "court_opinions",
         "id,case_key,court,opinion_link,blog_post", ("opinion_link", "blog_post")),
        (opinion_tracking_repo, "opinion_tracking",
         "id,case_key,court,case_number,opinion_link,body", ("opinion_link", "body")),
    ):
        rows = _all_rows(repo.manager.client, table, cols)
        for field in fields:
            hits = []
            for row in rows:
                fixed, n = repair_coa_param(row.get(field), row.get("court"))
                if n:
                    hits.append({"id": row["id"], "case_key": row.get("case_key"),
                                 "court": row.get("court"), "field": field,
                                 "before": row[field], "after": fixed})
            if hits:
                out[f"{table}.{field}"] = hits
    return out


def _patch_wp_body(case_key: str, court: str, apply: bool) -> str:
    """Patch the live post's HTML in place, leaving everything else alone."""
    from util.settings import settings as _s
    from requests.auth import HTTPBasicAuth
    base, auth = _s.wp_base_url, HTTPBasicAuth(_s.wp_username, _s.wp_app_password)
    r = requests.get(f"{base}/posts", params={
        "search": case_key, "status": "publish,draft,pending,future,private",
        "per_page": 5, "_fields": "id,status",
    }, auth=auth, timeout=30)
    if r.status_code != 200 or not r.json():
        return f"post not found (HTTP {r.status_code})"
    post_id = r.json()[0]["id"]
    g = requests.get(f"{base}/posts/{post_id}", params={"context": "edit",
                     "_fields": "content"}, auth=auth, timeout=30)
    html = (g.json().get("content") or {}).get("raw") or ""
    if ARTIFACT not in html:
        return f"#{post_id} already clean"
    fixed, n = repair_coa_param(html, court)
    if not apply:
        return f"would patch #{post_id} ({n} link(s))"
    # content only: no slug, status or date, so the permalink cannot move.
    w = requests.post(f"{base}/posts/{post_id}", json={"content": fixed},
                      auth=auth, timeout=60)
    return (f"patched #{post_id} ({n} link(s))" if w.status_code == 200
            else f"#{post_id} HTTP {w.status_code}")


def fix_coa_param(apply: bool) -> None:
    """Report, and optionally repair, every unevaluated coa= expression."""
    targets = coa_param_targets()
    if not targets:
        print("No stored link carries the unevaluated coa expression.")
        return

    print()
    print("{} the coa= expression{}".format(
        "Repairing" if apply else "Checking", ""
        if apply else "  (dry run -- nothing will be written)"))
    print("-" * 92)
    total = 0
    for where, hits in targets.items():
        print("  {:<34} {:>6} row(s)".format(where, len(hits)))
        total += len(hits)
    sample = next(iter(targets.values()))[0]
    print()
    print("  before: ...{}".format(sample["before"][
        max(0, sample["before"].find(ARTIFACT) - 46):][:104]))
    print("  after : ...{}".format(sample["after"][
        max(0, sample["after"].find("coa=") - 46):][:104]))
    print("-" * 92)

    if not apply:
        print("  {} row(s) would change; re-run with --apply".format(total))
        return

    done = 0
    for where, hits in targets.items():
        table, field = where.split(".")
        repo = court_opinion_repo if table == "court_opinions" else opinion_tracking_repo
        client = repo.manager.client
        for h in hits:
            try:
                client.table(table).update({field: h["after"]}).eq("id", h["id"]).execute()
                done += 1
            except Exception as e:
                logger.error("%s id=%s: %s", where, h["id"], str(e)[:120])
        print("  {:<34} {:>6} written".format(where, len(hits)))

    bodies = targets.get("court_opinions.blog_post", [])
    if bodies:
        print()
        print("  live posts:")
        for h in bodies:
            print("    {:<40} {}".format(
                (h.get("case_key") or "")[:38],
                _patch_wp_body(h["case_key"], h["court"], apply)))
    print("-" * 92)
    print("  {} database row(s) repaired".format(done))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--case", action="append", default=[],
                        help="Case number to repair; repeatable")
    parser.add_argument("--scan", action="store_true",
                        help="Find every stored PDF that is site chrome")
    parser.add_argument("--fix-coa-param", action="store_true",
                        help="Repair stored links whose coa= holds unevaluated JavaScript")
    parser.add_argument("--apply", action="store_true",
                        help="Write the repaired link and PDF (default is a dry run)")
    args = parser.parse_args()

    if args.fix_coa_param:
        fix_coa_param(args.apply)
        sys.exit(0)

    cases: List[str] = list(args.case)
    if args.scan:
        logger.info("Scanning stored PDFs for site chrome...")
        found = chrome_cases()
        logger.info("Found %d.", len(found))
        cases.extend(c for c in found if c not in cases)
    if not cases:
        if args.scan:
            print("No stored PDF is site chrome: nothing to repair.")
        else:
            parser.print_help()
        sys.exit(0)

    print()
    print("{} {} case(s){}".format(
        "Repairing" if args.apply else "Checking", len(cases),
        "" if args.apply else "  (dry run -- nothing will be written)"))
    print("-" * 92)
    results = [repair(c, args.apply) for c in cases]
    for r in results:
        print("  {:<17} {}".format(r["case"], r["result"]))
        if r.get("url"):
            print("  {:<17} {}".format("", r["url"]))
    print("-" * 92)
    fixed = sum(1 for r in results if r["result"].startswith(("REPAIRED", "WOULD REPAIR")))
    print("  {} of {} recoverable".format(fixed, len(results)))
    if fixed and not args.apply:
        print("  re-run with --apply to write them")


if __name__ == "__main__":
    main()
