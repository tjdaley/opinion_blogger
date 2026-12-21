"""
redraft.py - Re-draft blog posts that were written from a truncated opinion.

Some drafts were generated when the blog path read only the first few pages of
an opinion. Because a court's reasoning sits at the end, those posts say things
like "the supplied excerpt does not" reach the holding. The opinion text is now
read in full, so those cases can be drafted again from the whole document.

Three phases, deliberately separate -- pushing a hundred live posts off one
unreviewed generation is the failure this is meant to avoid:

    survey    classify the affected posts and locate them on both sites.
              Writes nothing but a manifest.
    generate  re-draft the cases worth re-drafting, into preview files and the
              tracking row. Touches neither site.
    apply     push approved re-drafts in place, keeping every URL.

In place means in place. The blog post keeps its id, slug, permalink, publish
date, categories, tags, author and featured image, and WordPress files a
revision. The opinion library page is a court_opinions row rendered at
/opinions/<slug>, so its slug is frozen and the URL cannot move.
"""
import argparse
import asyncio
import datetime
import json
import os
from typing import Any, Dict, List, Optional

import fitz  # pyright: ignore[reportMissingTypeStubs]
import requests
from requests.auth import HTTPBasicAuth

from core import POSTS_LOCAL_PATH, get_opinion_pdf_path, is_site_chrome
from db.connection import court_opinion_repo, opinion_tracking_repo
from util.loggerfactory import LoggerFactory
from util.settings import settings

logger = LoggerFactory.create_logger(__name__)

WP_BASE_URL = settings.wp_base_url
WP_AUTH = HTTPBasicAuth(settings.wp_username, settings.wp_app_password)

MANIFEST_PATH = os.path.join(POSTS_LOCAL_PATH, "redraft_manifest.json")

# Phrases a draft uses when it knows it only saw part of the opinion. Matched
# against the stored body, so this finds the symptom rather than guessing from
# page counts which posts were actually harmed.
FRAGMENT_TELLS = (
    "supplied excerpt", "supplied text", "the excerpt", "excerpt does not",
    "excerpt provided", "provided text", "text provided", "available text",
    "supplied opinion", "portion of the opinion", "truncated",
)

# bfa8405 (2026-12-03) widened the blog read from 5 pages / 12,000 characters
# to 40 pages / 80,000. Drafts either side of it were starved differently, so
# the estimate of what a draft could have seen depends on when it was written.
BUDGET_WIDENED = datetime.date(2026, 12, 3)
PRE_FIX_PAGES, PRE_FIX_CHARS = 5, 12000
POST_FIX_PAGES, POST_FIX_CHARS = 40, 80000

# 4b2ebb8 (2026-04-23) added the materiality threshold. Before it the scraper
# kept mandamus denials and appeals dismissed for briefing failures, so a thin
# post from that era is reporting a thin opinion and has nothing to recover.
SUBSTANCE_GATE = datetime.date(2026, 4, 23)

# An opinion this short has no hidden analysis to recover, whatever it was fed.
TRIVIAL_PAGES = 6


# Below this ratio a re-draft would reword rather than inform.
WIN_RATIO = 2.0
MODEST_RATIO = 1.2

# Phrases that mark a court speaking for itself -- its reasoning and its
# disposition, which always sit at the end of an opinion. Bulk is a poor
# measure of harm: In re L.N.C. lost only a third of its characters but all of
# its analysis, because the Standard of Review heading fell on page 39 of 62.
# So the verdict asks what was missed rather than how much.
HOLDING_MARKERS = (
    "standard of review", "we conclude", "we hold", "we affirm", "we reverse",
    "we overrule", "we sustain", "having concluded", "we deny", "we dismiss",
    "we therefore", "accordingly, we",
)


def is_fragment_draft(body: Optional[str]) -> List[str]:
    """Return the fragment tells present in a drafted body."""
    low = (body or "").lower()
    return [t for t in FRAGMENT_TELLS if t in low]


def drafted_on(row: Dict[str, Any]) -> datetime.date:
    """Best available date for when the body was generated.

    created_at, not updated_at: the row and its draft are made in the same
    pipeline run, whereas updated_at records any later touch. A bulk migration
    on 2026-06-19 stamped that column across the whole table, so trusting it
    would date a February draft to June and score it against the wrong budget.
    """
    for field in ("created_at", "opinion_date"):
        stamp = row.get(field)
        if stamp:
            try:
                return datetime.date.fromisoformat(str(stamp)[:10])
            except ValueError:
                continue
    return datetime.date.today()


def affected_rows() -> List[Dict[str, Any]]:
    """Every tracking row whose drafted body admits to working from a fragment."""
    client = opinion_tracking_repo.manager.client
    rows: List[Dict[str, Any]] = []
    page = 0
    while True:
        batch = (client.table("opinion_tracking")
                 .select("id,case_number,case_key,court,opinion_date,status,case_name,"
                         "headline,body,opinion_text,has_substance,created_at,updated_at")
                 .not_.is_("body", "null")
                 .order("opinion_date", desc=True)
                 .range(page * 500, page * 500 + 499).execute().data)
        if not batch:
            break
        rows.extend(batch)
        page += 1
        if page > 40:          # 20,000 rows; a guard, not a limit we expect to hit
            logger.warning("Stopped paging tracking rows at %d.", len(rows))
            break
    logger.info("Scanned %d drafted rows.", len(rows))
    return [r for r in rows if is_fragment_draft(r.get("body"))]


def measure_pdf(path: str) -> Dict[str, Any]:
    """Page count, total characters, and the characters in the first N pages."""
    with fitz.open(path) as doc:
        per_page = [p.get_text() for p in doc]
    return {
        "pages": len(per_page),
        "chars": sum(len(t) for t in per_page),
        "per_page": per_page,
    }


def holding_was_missed(fed_text: str, missed_text: str) -> bool:
    """True when the court's own reasoning fell outside what the draft was fed.

    Counts reasoning markers on each side of the cut. A tail that carries
    several the draft never had means the analysis itself went missing, which
    is the difference between a post that is thinner than it could be and a
    post that cannot state the holding.
    """
    if not missed_text.strip():
        return False
    low_missed, low_fed = missed_text.lower(), fed_text.lower()
    missed_hits = sum(1 for m in HOLDING_MARKERS if m in low_missed)
    fed_hits = sum(1 for m in HOLDING_MARKERS if m in low_fed)
    return missed_hits >= 2 and missed_hits > fed_hits


def classify(pages: int, full_chars: int, fed_chars: int, holding_missed: bool) -> str:
    """Decide whether re-drafting this case would tell the reader anything new."""
    if pages <= TRIVIAL_PAGES:
        return "thin"
    if not fed_chars:
        return "win"
    if holding_missed:
        # The court's reasoning was outside the draft's view, whatever the bulk.
        return "win"
    ratio = full_chars / fed_chars
    if ratio >= WIN_RATIO:
        return "win"
    if ratio >= MODEST_RATIO:
        return "modest"
    return "no-gain"


def find_wp_post(case_key: str) -> Dict[str, Any]:
    """Locate the blog post for a case by the ~~case_key~~ marker in its body."""
    try:
        resp = requests.get(f"{WP_BASE_URL}/posts", params={
            "search": case_key,
            "status": "publish,draft,pending,future,private",
            "per_page": 5,
            "_fields": "id,status,link,slug,date,modified,title",
        }, auth=WP_AUTH, timeout=30)
    except Exception as e:
        return {"state": "error", "detail": str(e)[:120]}
    if resp.status_code != 200:
        return {"state": "error", "detail": f"HTTP {resp.status_code}"}
    hits = resp.json()
    if not hits:
        return {"state": "not-found"}
    post = hits[0]
    return {
        "state": post["status"],
        "id": post["id"],
        "slug": post["slug"],
        "link": post["link"],
        "date": post["date"],
        "modified": post["modified"],
        "title": post["title"]["rendered"],
    }


def library_rows(case_keys: List[str]) -> Dict[str, Dict[str, Any]]:
    """The court_opinions rows -- the txfamlaw opinion library -- for these cases."""
    client = court_opinion_repo.manager.client
    found: Dict[str, Dict[str, Any]] = {}
    for i in range(0, len(case_keys), 50):
        chunk = case_keys[i:i + 50]
        got = (client.table("court_opinions")
               .select("id,case_key,slug,category,needs_review,google_index_requested_at")
               .in_("case_key", chunk).execute().data)
        for g in got:
            found[g["case_key"]] = g
    return found


def key_of(row: Dict[str, Any]) -> str:
    """The case_key a post is joined by, or "" when the row has none."""
    return row.get("case_key") or ""


async def survey(limit: Optional[int] = None, skip_wordpress: bool = False,
                 refetch_broken: bool = False) -> Dict[str, Any]:
    """Classify every fragment-drafted post and locate it on both sites."""
    rows = affected_rows()
    if limit:
        rows = rows[:limit]
    logger.info("Found %d fragment-drafted posts.", len(rows))

    keys = [r["case_key"] for r in rows if r.get("case_key")]
    library = library_rows(keys)
    logger.info("Of those, %d have an opinion-library page.", len(library))

    entries: List[Dict[str, Any]] = []
    for n, row in enumerate(rows, 1):
        opinion = opinion_tracking_repo.select_one(condition={"id": row["id"]})
        path = await get_opinion_pdf_path(opinion) if opinion else None

        entry: Dict[str, Any] = {
            "id": row["id"],
            "case_number": row["case_number"],
            "case_key": row.get("case_key"),
            "court": row.get("court"),
            "case_name": row.get("case_name"),
            "headline": row.get("headline"),
            "opinion_date": str(row.get("opinion_date"))[:10],
            "drafted_on": drafted_on(row).isoformat(),
            "status": row.get("status"),
            "has_substance": row.get("has_substance"),
            "tells": is_fragment_draft(row.get("body")),
        }

        if not path:
            entry.update({"verdict": "no-pdf", "pages": 0, "full_chars": 0, "fed_chars": 0})
        else:
            m = measure_pdf(path)
            per_page = m["per_page"]
            if is_site_chrome("".join(per_page)) and refetch_broken:
                # The stored copy is the site's error page. The link may have been
                # fixed since, so take one fresh look before writing the case off.
                logger.warning("Case %s holds site chrome, not an opinion; refetching.",
                               row["case_number"])
                try:
                    os.remove(path)
                except OSError as e:
                    logger.error("Could not clear %s: %s", path, e)
                path = await get_opinion_pdf_path(opinion) if opinion else None
                if path:
                    m = measure_pdf(path)
                    per_page = m["per_page"]
            drafted = drafted_on(row)
            if drafted < BUDGET_WIDENED:
                budget_pages, budget_chars = PRE_FIX_PAGES, PRE_FIX_CHARS
            else:
                budget_pages, budget_chars = POST_FIX_PAGES, POST_FIX_CHARS
            full_text = "".join(per_page)
            if is_site_chrome(full_text):
                entry.update({
                    "pages": m["pages"], "full_chars": m["chars"], "fed_chars": 0,
                    "verdict": "broken-source", "holding_missed": True,
                    "refetched": refetch_broken,
                })
                entry["wordpress"] = ({"state": "skipped"} if skip_wordpress
                                      else find_wp_post(key_of(row)))
                lib0 = library.get(row.get("case_key") or "")
                entry["library"] = ({
                    "id": lib0["id"], "slug": lib0["slug"], "category": lib0["category"],
                    "needs_review": lib0["needs_review"],
                    "indexed": bool(lib0["google_index_requested_at"]),
                } if lib0 else None)
                entries.append(entry)
                continue
            fed_text = "".join(per_page[:budget_pages])[:budget_chars]
            fed = len(fed_text)
            missed = holding_was_missed(fed_text, full_text[fed:])
            entry.update({
                "pages": m["pages"],
                "full_chars": m["chars"],
                "fed_chars": fed,
                "budget": f"{budget_pages}p/{budget_chars}c",
                "holding_missed": missed,
                "verdict": classify(m["pages"], m["chars"], fed, missed),
            })
            entry["gain"] = round(m["chars"] / fed, 2) if fed else None

        # Where the post lives today.
        key = row.get("case_key") or ""
        entry["wordpress"] = {"state": "skipped"} if skip_wordpress else find_wp_post(key)
        lib = library.get(key)
        entry["library"] = ({
            "id": lib["id"], "slug": lib["slug"], "category": lib["category"],
            "needs_review": lib["needs_review"],
            "indexed": bool(lib["google_index_requested_at"]),
        } if lib else None)

        # Pre-threshold thin posts are a different problem: a thin opinion, kept
        # before there was a materiality test, not an opinion read too shallowly.
        if entry["verdict"] == "thin":
            entry["pre_threshold"] = drafted_on(row) < SUBSTANCE_GATE

        entries.append(entry)
        if n % 10 == 0:
            logger.info("   surveyed %d/%d", n, len(rows))

    manifest = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "budget_widened": BUDGET_WIDENED.isoformat(),
        "substance_gate": SUBSTANCE_GATE.isoformat(),
        "entries": entries,
    }
    os.makedirs(POSTS_LOCAL_PATH, exist_ok=True)
    with open(MANIFEST_PATH, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    logger.info("Wrote manifest to %s", MANIFEST_PATH)
    return manifest


def print_survey(manifest: Dict[str, Any]) -> None:
    """Human-readable triage of the manifest."""
    entries = manifest["entries"]
    order = {"broken-source": 0, "win": 1, "modest": 2, "no-gain": 3,
             "thin": 4, "no-pdf": 5}
    by_verdict: Dict[str, List[Dict[str, Any]]] = {}
    for e in entries:
        by_verdict.setdefault(e["verdict"], []).append(e)

    print()
    print("=" * 104)
    print("REDRAFT SURVEY   {} fragment-drafted posts   (budget widened {}, substance gate {})".format(
        len(entries), manifest["budget_widened"], manifest["substance_gate"]))
    print("=" * 104)

    labels = {
        "broken-source": ("DEAD MEDIA LINK -- the PDF now serves the court website. The "
                          "post was drafted from real text, so re-drafting would "
                          "replace it with nothing. Do not re-draft."),
        "win": "WIN -- the full opinion is at least twice what the draft saw",
        "modest": "MODEST -- somewhat more text available",
        "no-gain": "NO GAIN -- the draft already had nearly all of it",
        "thin": "THIN -- a short opinion with no hidden analysis to recover",
        "no-pdf": "NO PDF -- cannot be re-drafted at all",
    }
    for verdict in sorted(by_verdict, key=lambda v: order.get(v, 9)):
        group = by_verdict[verdict]
        print()
        print("--- {} ({} cases) ---".format(labels.get(verdict, verdict), len(group)))
        print("    {:<17} {:<6} {:>5} {:>9} {:>9} {:>6} {:<8} {:<7} {:<4} {}".format(
            "case", "court", "pages", "full", "draft had", "gain", "holding",
            "blog", "lib", "case name"))
        for e in sorted(group, key=lambda x: -(x.get("gain") or 0)):
            wp = e["wordpress"].get("state", "?")
            print("    {:<17} {:<6} {:>5} {:>9,} {:>9,} {:>6} {:<8} {:<7} {:<4} {}".format(
                e["case_number"], e["court"] or "?", e["pages"],
                e["full_chars"], e["fed_chars"],
                e.get("gain") if e.get("gain") is not None else "-",
                "MISSED" if e.get("holding_missed") else "seen",
                wp[:7], "yes" if e["library"] else "no",
                (e["case_name"] or "")[:28]))

    print()
    print("=" * 104)
    print("SUMMARY")
    for verdict in sorted(by_verdict, key=lambda v: order.get(v, 9)):
        print("   {:<9} {:>4}".format(verdict, len(by_verdict[verdict])))
    redraftable = [e for e in entries if e["verdict"] in ("win", "modest")]
    print()
    broken = [e for e in entries if e["verdict"] == "broken-source"]
    if broken:
        print("   dead media link          : {}  <-- must NOT be re-drafted".format(
            len(broken)))
    print("   lost the court's holding : {}".format(
        sum(1 for e in entries if e.get("holding_missed"))))
    print("   would be re-drafted      : {}".format(len(redraftable)))
    print("   of those, live on the blog: {}".format(
        sum(1 for e in redraftable if e["wordpress"].get("state") == "publish")))
    print("   of those, in the library  : {}".format(
        sum(1 for e in redraftable if e["library"])))
    thin = by_verdict.get("thin", [])
    if thin:
        print("   thin and pre-threshold   : {} of {}".format(
            sum(1 for e in thin if e.get("pre_threshold")), len(thin)))
    print("   manifest                 : {}".format(MANIFEST_PATH))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="phase")

    s = sub.add_parser("survey", help="Classify affected posts; writes only a manifest")
    s.add_argument("--limit", type=int, default=None, help="Survey only the first N")
    s.add_argument("--skip-wordpress", action="store_true",
                   help="Skip the per-case WordPress lookup")
    s.add_argument("--refetch-broken", action="store_true",
                   help="Re-download PDFs that hold site chrome instead of an opinion")

    args = parser.parse_args()
    if args.phase == "survey":
        manifest = asyncio.run(survey(limit=args.limit,
                                      skip_wordpress=args.skip_wordpress,
                                      refetch_broken=args.refetch_broken))
        print_survey(manifest)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
