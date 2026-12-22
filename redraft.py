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
import glob
import json
import os
from typing import Any, Dict, List, Optional

import fitz  # pyright: ignore[reportMissingTypeStubs]
import markdown
import requests
from requests.auth import HTTPBasicAuth

from agents.post_migration_agent import (get_migration_extraction_agent,
                                         user_prompt as migration_user_prompt)
from core import (POSTS_LOCAL_PATH, analyze_with_full_text, get_opinion_pdf_path,
                  is_site_chrome, opinion_pdf_text)
from db.connection import court_opinion_repo, legal_subject_repo, opinion_tracking_repo
from db.models.opinion_tracking import QandA
from opinion_analyzer import generate_blog_post, generate_q_and_a
from util.loggerfactory import LoggerFactory
from util.post_polish import polish
from util.settings import settings

logger = LoggerFactory.create_logger(__name__)

WP_BASE_URL = settings.wp_base_url
WP_AUTH = HTTPBasicAuth(settings.wp_username, settings.wp_app_password)

MANIFEST_PATH = os.path.join(POSTS_LOCAL_PATH, "redraft_manifest.json")
REDRAFT_DIR = os.path.join(POSTS_LOCAL_PATH, "redrafts")

# A fresh read must not come back materially shorter than the triage text the
# original draft had. When it does, the source has gone wrong rather than the
# post -- a dead media link serving the court's website is the case in point --
# and re-drafting would replace a sound post with nothing.
SHORTFALL_FLOOR = 0.9

# Verdicts worth re-drafting. Everything else is left alone: a thin opinion has
# nothing more to give, a dead media link would poison the result, and a post
# that already had the whole opinion would only be reworded.
REDRAFTABLE = ("win", "modest")

# review_non_family_cases marks a criminal or civil case kept for its family-law
# angle with this prefix, and 35 of the re-draftable posts carry it. The case
# analysis agent knows nothing of the convention, so a regenerated headline
# would quietly demote those posts to plain criminal-law titles on a family-law
# blog. Carry the prefix across instead.
CROSSOVER_PREFIX = "CROSSOVER: "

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


# --------------------------------------------------------------- generate


def redraft_path(case_number: str, suffix: str) -> str:
    return os.path.join(REDRAFT_DIR, f"{case_number}.{suffix}")


async def library_fields(new_body: str, headline: str) -> Dict[str, str]:
    """Regenerate the opinion library's summary and takeaway from a new body.

    Only those two. The slug is the page's URL and the category is a curated
    taxonomy, so both stay frozen -- the point of this exercise is that nothing
    moves.
    """
    subjects, _ = legal_subject_repo.select_many({})
    categories = ", ".join(c.id for c in subjects)
    prompt = migration_user_prompt.format(
        headline=headline, markdown_body=new_body, defined_categories=categories)
    result = await get_migration_extraction_agent().run(user_prompt=prompt)
    return {
        "summary": result.output.brief_summary,
        "litigation_takeaway": result.output.litigation_takeaway,
    }


async def generate_one(entry: Dict[str, Any], semaphore: asyncio.Semaphore,
                       with_library: bool) -> Dict[str, Any]:
    """Re-draft a single case from the full opinion. Writes no live content."""
    async with semaphore:
        case_number = entry["case_number"]
        row = opinion_tracking_repo.select_one(condition={"id": entry["id"]})
        if not row:
            return {"case_number": case_number, "state": "skipped", "why": "no tracking row"}

        text = await opinion_pdf_text(row)
        if not text:
            return {"case_number": case_number, "state": "skipped",
                    "why": "no usable opinion text"}

        had = len(row.opinion_text or "")
        if had and len(text) < had * SHORTFALL_FLOOR:
            # The guard that matters. Refusing here is the whole reason the
            # dead-link cases cannot quietly destroy a good post.
            return {"case_number": case_number, "state": "refused",
                    "why": f"fresh read is {len(text):,} chars against {had:,} stored; "
                           "the source looks wrong, not the post"}

        logger.info("Re-drafting %s from %s chars", case_number, f"{len(text):,}")
        analysis = await analyze_with_full_text(row.case_name or row.headline, text,
                                                row.opinion_date)
        row.headline = analysis.headline or row.headline
        row.legal_issue = analysis.legal_issue or row.legal_issue
        row.holding = analysis.holding or row.holding
        row.seo_title = analysis.seo_title or row.seo_title
        row.seo_focus_kw = analysis.seo_focus_kw or row.seo_focus_kw
        row.meta_description = analysis.meta_description or row.meta_description

        was_crossover = (entry.get("headline") or "").upper().startswith("CROSSOVER")
        if was_crossover and not row.headline.upper().startswith("CROSSOVER"):
            row.headline = CROSSOVER_PREFIX + row.headline

        body = await generate_blog_post(row, text)
        if not body:
            return {"case_number": case_number, "state": "failed", "why": "no body generated"}
        try:
            q_and_a = await generate_q_and_a(row, text)
        except Exception as e:
            logger.error("Q&A failed for %s: %s", case_number, e)
            q_and_a = []

        headline, body, rules = polish(row.headline, body, row.opinion_date, case_number)

        result: Dict[str, Any] = {
            "case_number": case_number,
            "id": row.id,
            "case_key": row.case_key,
            "state": "generated",
            "chars_read": len(text),
            "chars_stored": had,
            "polish_rules": rules,
            "crossover": was_crossover,
            "old": {"headline": entry.get("headline"), "body_chars": 0},
            "new": {
                "headline": headline,
                "body": body,
                "legal_issue": row.legal_issue,
                "holding": row.holding,
                "seo_title": row.seo_title,
                "seo_focus_kw": row.seo_focus_kw,
                "meta_description": row.meta_description,
                "q_and_a": [qa.model_dump() for qa in q_and_a],
            },
            "wordpress": entry.get("wordpress"),
            "library": entry.get("library"),
        }

        if with_library and entry.get("library"):
            try:
                result["new"].update(await library_fields(body, headline))
            except Exception as e:
                logger.error("Library field regeneration failed for %s: %s", case_number, e)
                result["library_error"] = str(e)[:160]

        os.makedirs(REDRAFT_DIR, exist_ok=True)
        with open(redraft_path(case_number, "json"), "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
        with open(redraft_path(case_number, "md"), "w", encoding="utf-8") as f:
            f.write(f"# {headline}\n\n_{case_number} -- re-drafted from "
                    f"{len(text):,} characters_\n\n---\n\n{body}\n")
        return result


async def generate(cases: Optional[List[str]] = None, limit: Optional[int] = None,
                   with_library: bool = True, skip_existing: bool = False,
                   max_concurrent: int = settings.max_concurrent_llm_calls) -> List[Dict[str, Any]]:
    """Re-draft the cases the survey marked worth re-drafting."""
    if not os.path.exists(MANIFEST_PATH):
        raise SystemExit(f"No manifest at {MANIFEST_PATH}; run the survey phase first.")
    with open(MANIFEST_PATH, encoding="utf-8") as f:
        manifest = json.load(f)

    chosen = [e for e in manifest["entries"] if e["verdict"] in REDRAFTABLE]
    if cases:
        wanted = set(cases)
        chosen = [e for e in chosen if e["case_number"] in wanted]
        missing = wanted - {e["case_number"] for e in chosen}
        for m in sorted(missing):
            logger.warning("%s is not in the manifest as re-draftable; skipping.", m)
    if skip_existing:
        already = {os.path.basename(x)[:-5]
                   for x in glob.glob(os.path.join(REDRAFT_DIR, "*.json"))}
        before = len(chosen)
        chosen = [e for e in chosen if e["case_number"] not in already]
        if before != len(chosen):
            logger.info("Skipping %d case(s) already generated.", before - len(chosen))
    if limit:
        chosen = chosen[:limit]

    logger.info("Re-drafting %d case(s) with up to %d concurrent calls.",
                len(chosen), max_concurrent)
    semaphore = asyncio.Semaphore(max_concurrent)
    results = await asyncio.gather(
        *[generate_one(e, semaphore, with_library) for e in chosen])

    counts: Dict[str, int] = {}
    for r in results:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    print()
    print("=" * 92)
    print("GENERATED")
    for state, n in sorted(counts.items()):
        print("   {:<10} {}".format(state, n))
    for r in results:
        if r["state"] != "generated":
            print("   {:<17} {:<9} {}".format(r["case_number"], r["state"], r.get("why", "")))
    print()
    print("   previews in {}".format(REDRAFT_DIR))
    print("   review the .md files, then: python redraft.py apply --dry-run")
    return list(results)


# ------------------------------------------------------------------ apply


def wp_payload(result: Dict[str, Any]) -> Dict[str, Any]:
    """The WordPress update body: only what changes, never what anchors the URL.

    slug, status and date are deliberately absent. Omitted, WordPress keeps the
    permalink, keeps the post published, and keeps its publish date while
    bumping modified -- an edit, with a revision filed, not a new post.

    No meta block. thomasjdaley.com does not run Yoast, and its REST route
    registers only five meta keys, none of them ours, so the _yoast_wpseo_*
    and case_id fields this used to send were silently discarded on every
    post. The excerpt is the field that actually reaches the page: Jetpack
    builds og:description from it, and without one it falls back to the
    body's opening citation line. The case key still travels in the body
    marker, which is what the DB join actually reads.
    """
    new = result["new"]
    html = markdown.markdown(
        f"{new['body']}\n\n~~{result['case_key']}~~",
        extensions=["extra", "nl2br", "sane_lists"],
    )
    excerpt = (new.get("meta_description") or "").strip()
    if not excerpt:
        excerpt = (new.get("summary") or new.get("legal_issue") or "").strip()
        if len(excerpt) > 300:
            excerpt = excerpt[:297].rsplit(" ", 1)[0] + "..."
    return {
        "title": new["headline"],
        "content": html,
        "excerpt": excerpt,
    }


def apply_one(result: Dict[str, Any], dry_run: bool) -> Dict[str, Any]:
    """Push one re-draft in place to the blog and the opinion library."""
    case_number = result["case_number"]
    report: Dict[str, Any] = {"case_number": case_number, "blog": "-", "library": "-",
                              "tracking": "-"}

    wp = result.get("wordpress") or {}
    post_id = wp.get("id")
    if not post_id:
        report["blog"] = "no post id"
    elif wp.get("state") not in ("publish", "draft", "private", "pending", "future"):
        report["blog"] = f"unexpected state {wp.get('state')}"
    else:
        payload = wp_payload(result)
        if dry_run:
            report["blog"] = "would edit #{} ({} chars, title {!r})".format(
                post_id, len(payload["content"]), payload["title"][:48])
            report["excerpt"] = payload["excerpt"]
        else:
            resp = requests.post(f"{WP_BASE_URL}/posts/{post_id}", json=payload,
                                 auth=WP_AUTH, timeout=60)
            if resp.status_code == 200:
                got = resp.json()
                report["blog"] = "edited #{} (slug {} unchanged)".format(post_id, got.get("slug"))
                if got.get("slug") != wp.get("slug"):
                    report["blog"] = "SLUG CHANGED on #{}: {} -> {}".format(
                        post_id, wp.get("slug"), got.get("slug"))
            else:
                report["blog"] = f"HTTP {resp.status_code}: {resp.text[:120]}"

    lib = result.get("library") or {}
    if not lib.get("id"):
        report["library"] = "not in the library"
    else:
        new = result["new"]
        update: Dict[str, Any] = {
            "blog_post": new["body"],
            "q_and_a": new.get("q_and_a"),
            "seo_title": new.get("seo_title"),
            "seo_focus_kw": new.get("seo_focus_kw"),
            "meta_description": new.get("meta_description"),
            # Null this so index_opinions_with_google picks the page up again and
            # tells Google the URL was updated.
            "google_index_requested_at": None,
        }
        if new.get("summary"):
            update["summary"] = new["summary"]
        if new.get("litigation_takeaway"):
            update["litigation_takeaway"] = new["litigation_takeaway"]
        if dry_run:
            report["library"] = "would update row {} (slug {} and category frozen)".format(
                lib["id"], lib["slug"])
        else:
            try:
                court_opinion_repo.update(lib["id"], update)
                report["library"] = "updated row {} (slug {} unchanged)".format(
                    lib["id"], lib["slug"])
            except Exception as e:
                report["library"] = f"error: {str(e)[:120]}"

    if dry_run:
        report["tracking"] = "would update row {}".format(result["id"])
    else:
        try:
            row = opinion_tracking_repo.select_one(condition={"id": result["id"]})
            if row:
                new = result["new"]
                row.headline = new["headline"]
                row.body = new["body"]
                row.legal_issue = new.get("legal_issue") or row.legal_issue
                row.holding = new.get("holding") or row.holding
                row.seo_title = new.get("seo_title")
                row.seo_focus_kw = new.get("seo_focus_kw")
                row.meta_description = new.get("meta_description")
                # Dicts after the JSON round trip; the model wants QandA.
                row.q_and_a = [QandA(**qa) for qa in (new.get("q_and_a") or [])]
                opinion_tracking_repo.update(row.id, row.model_dump(mode="json"))
                report["tracking"] = f"updated row {row.id}"
        except Exception as e:
            report["tracking"] = f"error: {str(e)[:120]}"

    return report


def _apply_failed(rep: Dict[str, Any]) -> bool:
    """True when a report shows the edit did not land cleanly."""
    return ("error" in rep["blog"].lower() or "HTTP" in rep["blog"]
            or "SLUG CHANGED" in rep["blog"] or "error" in rep["library"].lower())


def _stamp_applied(result: Dict[str, Any]) -> None:
    """Record the apply on the preview, so a later bulk run skips this case."""
    result["state"] = "applied"
    result["applied_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    with open(redraft_path(result["case_number"], "json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)


def apply_redrafts(cases: Optional[List[str]] = None, dry_run: bool = True,
                   limit: Optional[int] = None,
                   force: bool = False) -> List[Dict[str, Any]]:
    """Push generated re-drafts in place. Dry run unless told otherwise."""
    if not os.path.isdir(REDRAFT_DIR):
        raise SystemExit(f"No re-drafts at {REDRAFT_DIR}; run the generate phase first.")

    paths = sorted(glob.glob(os.path.join(REDRAFT_DIR, "*.json")))
    results: List[Dict[str, Any]] = []
    for path in paths:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
        if r.get("state") != "generated" and not force:
            continue
        if cases and r["case_number"] not in set(cases):
            continue
        results.append(r)
    if limit:
        results = results[:limit]

    print()
    print("=" * 108)
    print("{} {} re-draft(s){}".format(
        "APPLYING" if not dry_run else "DRY RUN for", len(results),
        "" if not dry_run else " -- nothing will be written"))
    print("=" * 108)
    reports = []
    for r in results:
        rep = apply_one(r, dry_run)
        reports.append(rep)
        if not dry_run and not _apply_failed(rep):
            _stamp_applied(r)
        print("  {:<17} blog: {}".format(rep["case_number"], rep["blog"]))
        print("  {:<17} lib : {}".format("", rep["library"]))
        print("  {:<17} db  : {}".format("", rep["tracking"]))
        if rep.get("excerpt"):
            print("  {:<17} desc: {}".format("", rep["excerpt"][:150]))
    bad = [r for r in reports if _apply_failed(r)]
    print("-" * 108)
    print("  {} {}, {} with problems".format(
        len(reports) - len(bad), "would apply" if dry_run else "applied", len(bad)))
    if dry_run:
        print("  re-run with --apply to write them")
    return reports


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

    g = sub.add_parser("generate", help="Re-draft the worthwhile cases into previews")
    g.add_argument("--case", action="append", default=[], help="Case number; repeatable")
    g.add_argument("--limit", type=int, default=None, help="Re-draft only the first N")
    g.add_argument("--no-library", action="store_true",
                   help="Skip regenerating the opinion library summary and takeaway")
    g.add_argument("--skip-existing", action="store_true",
                   help="Leave cases that already have a re-draft alone (resume a run)")

    a = sub.add_parser("apply", help="Push generated re-drafts in place")
    a.add_argument("--case", action="append", default=[], help="Case number; repeatable")
    a.add_argument("--limit", type=int, default=None, help="Apply only the first N")
    a.add_argument("--apply", action="store_true",
                   help="Actually write; without it this is a dry run")
    a.add_argument("--force", action="store_true",
                   help="Include cases already applied (re-edits them in place)")

    args = parser.parse_args()
    if args.phase == "generate":
        asyncio.run(generate(cases=args.case or None, limit=args.limit,
                             with_library=not args.no_library,
                             skip_existing=args.skip_existing))
    elif args.phase == "apply":
        apply_redrafts(cases=args.case or None, dry_run=not args.apply,
                       limit=args.limit, force=args.force)
    elif args.phase == "survey":
        manifest = asyncio.run(survey(limit=args.limit,
                                      skip_wordpress=args.skip_wordpress,
                                      refetch_broken=args.refetch_broken))
        print_survey(manifest)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
