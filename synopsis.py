"""
synopsis.py - Draft a roundup post from several already-published posts.

Two kinds today, both driven entirely by WordPress tags:

  weekly  ok_weekly_synopsis -> one post tagged weekly_synopsis
  scotx   ok_scotx_synopsis  -> one post tagged scotx_synopsis

Tag the posts you want included as you review them; the scheduled run (or the
Telegram command) drafts the roundup and takes the ok_ tag off each post that
actually made it in, so the queue is drained and nothing is covered twice.

Three guarantees, in the order they matter:

  * One post at a time. If a roundup of this kind is still sitting in drafts,
    the run reports it and does nothing. That is what makes a Friday/Saturday/
    Sunday schedule safe: whichever day you happen to tag on, you get exactly
    one post.
  * Nothing is drained that did not make it in. The ok_ tag comes off AFTER the
    draft exists, and only for the posts the draft actually covers. A case the
    agent dropped stays in the queue for next time.
  * Nothing is lost if you throw the draft away. The posts that fed it are
    listed in an HTML comment inside the draft and in the run report, so
    re-tagging them is copy and paste.
"""
import datetime
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import markdown
import requests
from markdownify import markdownify as md

from agents.synopsis_agent import SynopsisDraft, SynopsisEntry, get_synopsis_agent, user_prompt
from db.connection import court_opinion_repo, opinion_tracking_repo
from instagram.content import ap_date, court_label, court_long_name
from instagram.publisher import RunReport
from post_migrator import find_case_key, get_posts_to_process, get_tag_id, update_terms
from util.loggerfactory import LoggerFactory
from util.settings import settings

logger = LoggerFactory.create_logger(__name__)

AUTH = (settings.wp_username, settings.wp_app_password)
SOURCES_START = "<!-- SYNOPSIS-SOURCES START"
SOURCES_END = "SYNOPSIS-SOURCES END -->"
PREVIEW_DIR = Path("synopsis_previews")

WEEKLY_FRAMING = (
    "Write the weekly roundup of Texas appellate decisions for family-law "
    "practitioners. These are the cases decided in the period below that are "
    "worth a practitioner's attention. Some may be criminal or civil opinions "
    "that matter procedurally in a family case; treat those on their family-law "
    "consequence, not their subject matter."
)

SCOTX_FRAMING = (
    "Write the Supreme Court of Texas roundup. Every case below comes from the "
    "state's highest civil court, so these holdings bind every court of appeals "
    "and every trial court in Texas. Say so where it matters: a point that was "
    "arguable between the districts is now settled. Do not hedge a SCOTX holding "
    "as though it were one court of appeals' view."
)


@dataclass(frozen=True)
class SynopsisKind:
    name: str
    label: str          # for reports
    ok_tag: str         # WP tag marking a post as feed material
    marker_tag: str     # WP tag marking the roundup itself
    marker_tag_name: str
    framing: str
    subtitle: str       # H2 under the title; {week_ending} is filled in here


KINDS: Dict[str, SynopsisKind] = {
    "weekly": SynopsisKind(
        name="weekly",
        label="Weekly Synopsis",
        ok_tag=settings.weekly_synopsis_ok_tag,
        marker_tag=settings.weekly_synopsis_tag,
        marker_tag_name="Weekly Synopsis",
        framing=WEEKLY_FRAMING,
        subtitle="Summary of Texas Appellate Decisions for the Week Ending {week_ending}",
    ),
    "scotx": SynopsisKind(
        name="scotx",
        label="SCOTX Synopsis",
        ok_tag=settings.scotx_synopsis_ok_tag,
        marker_tag=settings.scotx_synopsis_tag,
        marker_tag_name="SCOTX Synopsis",
        framing=SCOTX_FRAMING,
        subtitle=("Summary of Decisions from the Supreme Court of Texas "
                  "for the Week Ending {week_ending}"),
    ),
}


@dataclass
class Feeder:
    """One already-published post that feeds the roundup."""
    wp_id: int
    title: str
    link: str
    ref: str                                  # join key the agent echoes back
    case_name: str
    case_number: Optional[str] = None
    court: Optional[str] = None
    opinion_date: Optional[datetime.date] = None
    legal_issue: str = ""
    holding: str = ""
    takeaway: str = ""
    category: str = ""
    tag_ids: List[int] = field(default_factory=list)

    @property
    def citation_line(self) -> str:
        """Court, number and date -- computed here, never written by the agent."""
        parts = []
        if self.court:
            parts.append(court_long_name(self.court))
        if self.case_number:
            parts.append(f"No. {self.case_number}")
        if self.opinion_date:
            parts.append(ap_date(self.opinion_date))
        return " &middot; ".join(parts)

    def prompt_block(self) -> str:
        # The post title is always included: it names the holding the published
        # analysis leads with, and an opinion often has several. Without it the
        # roundup entry can feature a different point than the post it links to.
        lines = [f"REF: {self.ref}", f"Case: {self.case_name}",
                 f"Published post title: {self.title}"]
        if self.court:
            lines.append(f"Court: {court_label(self.court)}")
        if self.opinion_date:
            lines.append(f"Decided: {ap_date(self.opinion_date)}")
        if self.category:
            lines.append(f"Category: {self.category}")
        if self.legal_issue:
            lines.append(f"Issue: {self.legal_issue}")
        if self.holding:
            lines.append(f"Holding: {self.holding}")
        if self.takeaway:
            lines.append(f"Litigation takeaway: {self.takeaway}")
        if not (self.legal_issue or self.holding or self.takeaway):
            # No case data behind this post (commentary, or not yet analyzed):
            # the title above is all there is, and nothing may be invented.
            lines.append("No case analysis on file: work only from the title.")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# WordPress plumbing
# --------------------------------------------------------------------------

def site_root() -> str:
    return settings.wp_base_url.split("/wp-json")[0].rstrip("/")


def edit_link(wp_id: int) -> str:
    return f"{site_root()}/wp-admin/post.php?post={wp_id}&action=edit"


def ensure_tag(slug: str, name: str) -> Optional[int]:
    """The id of a tag, creating it if WordPress doesn't have it yet."""
    existing = get_tag_id(slug)
    if existing:
        return existing
    r = requests.post(f"{settings.wp_base_url}/tags", json={"name": name, "slug": slug},
                      auth=AUTH, timeout=30)
    if r.status_code in (200, 201):
        tag_id = r.json().get("id")
        logger.info("Created WordPress tag '%s' (id %s)", slug, tag_id)
        return tag_id
    try:
        # A 400 term_exists carries the id of the term that already exists.
        existing_id = (r.json().get("data") or {}).get("term_id")
    except ValueError:
        existing_id = None
    if existing_id:
        return int(existing_id)
    logger.error("Could not create tag '%s': %s %s", slug, r.status_code, r.text[:300])
    return None


def category_id(slug: str) -> Optional[int]:
    if not slug:
        return None
    found = requests.get(f"{settings.wp_base_url}/categories", params={"slug": slug},
                         auth=AUTH, timeout=30).json()
    return found[0]["id"] if found else None


def unreviewed_drafts(kind: SynopsisKind) -> List[dict]:
    """Roundups of this kind that haven't been published yet.

    get_posts_to_process falls back to tags=0 for a tag WordPress does not
    have, which filters nothing -- so an absent marker tag would otherwise
    make every unpublished draft on the site look like a blocking roundup.
    """
    marker_id = get_tag_id(kind.marker_tag)
    if not marker_id:
        return []
    return [p for p in get_posts_to_process(kind.marker_tag, status="draft,pending,future")
            if marker_id in p["tags"]]


# --------------------------------------------------------------------------
# Collecting the queue
# --------------------------------------------------------------------------

def _court_rank(court: Optional[str]) -> int:
    return 0 if (court or "").upper() == "SCOTX" else 1


def collect(kind: SynopsisKind) -> List[Feeder]:
    """Every published post tagged for this roundup, in presentation order.

    SCOTX first, then most recent decision first: the order the agent is told
    to keep, so the layout and the prose can never disagree.
    """
    feeders: List[Feeder] = []
    for post in get_posts_to_process(kind.ok_tag):
        wp_id = post["id"]
        title = post["title"]["rendered"]
        body = md(post["content"]["raw"], strip=["script", "style"])
        case_key = find_case_key(body)

        tracking = None
        opinion = None
        if case_key:
            try:
                tracking = opinion_tracking_repo.select_one(condition={"case_key": case_key})
                opinion = court_opinion_repo.select_one(condition={"case_key": case_key})
            except Exception as e:
                logger.warning("Lookup failed for case_key %s (post %s): %s", case_key, wp_id, e)

        feeders.append(Feeder(
            wp_id=wp_id,
            title=title,
            link=post["link"],
            ref=(tracking.case_number if tracking and tracking.case_number else f"POST-{wp_id}"),
            case_name=(tracking.case_name if tracking and tracking.case_name
                       else opinion.case_name if opinion else title),
            case_number=tracking.case_number if tracking else None,
            court=tracking.court if tracking else (opinion.court if opinion else None),
            opinion_date=tracking.opinion_date if tracking else (opinion.date if opinion else None),
            legal_issue=(tracking.legal_issue if tracking else "") or "",
            holding=(tracking.holding if tracking else "") or "",
            takeaway=(opinion.litigation_takeaway if opinion else "") or "",
            category=(opinion.category if opinion else "") or "",
            tag_ids=list(post["tags"]),
        ))

    feeders.sort(key=lambda f: (_court_rank(f.court),
                                -(f.opinion_date.toordinal() if f.opinion_date else 0),
                                f.ref))
    return feeders


# A separator that starts a trailing clause: a colon or pipe, or a dash with
# space around it. Intra-word hyphens ("Court-Ordered") are deliberately not
# separators.
_TAIL_SEP = re.compile(r"(?:\s*[:|]\s*|\s+[-\u2013\u2014]\s+)")
_MONTHS = r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_MONTH_DAY = re.compile(r"\b(?:" + _MONTHS + r")[a-z]*\.?\s*\d", re.I)


def strip_headline_date(headline: str) -> Tuple[str, bool]:
    """Drop a trailing date clause from the headline.

    The week belongs in the subtitle, not the title tag, where it costs
    keyword room and dates the post for every later reader. The prompt says
    so; this makes it true even when the writer slips.
    """
    for m in _TAIL_SEP.finditer(headline):
        tail = headline[m.end():]
        if len(tail) <= 45 and (_YEAR.search(tail) or _MONTH_DAY.search(tail)):
            return headline[:m.start()].rstrip(" :|-\u2013\u2014"), True
    return headline, False


def week_ending(feeders: List[Feeder]) -> datetime.date:
    """The Friday the batch belongs to: the latest decision date, carried
    forward to Friday unless it already is one.

    Courts hand opinions down midweek as well as on Fridays, so the week a
    roundup covers is named by its closing Friday rather than by whichever
    day the last opinion happened to issue.
    """
    dates = [f.opinion_date for f in feeders if f.opinion_date]
    latest = max(dates) if dates else datetime.date.today()
    return latest + datetime.timedelta(days=(4 - latest.weekday()) % 7)


def long_date(d: datetime.date) -> str:
    """December 4, 2026 -- spelled out, unlike the AP style used on slides."""
    return f"{d:%B} {d.day}, {d.year}"


def subtitle_for(kind: SynopsisKind, feeders: List[Feeder]) -> str:
    return kind.subtitle.format(week_ending=long_date(week_ending(feeders)))


def date_range(feeders: List[Feeder]) -> str:
    """AP-style span of the decisions in this batch."""
    dates = sorted(f.opinion_date for f in feeders if f.opinion_date)
    if not dates:
        return "not available"
    first, last = dates[0], dates[-1]
    if first == last:
        return ap_date(first)
    if (first.year, first.month) == (last.year, last.month):
        return f"{ap_date(first)[:-6].rstrip()}–{last.day}, {last.year}"
    if first.year == last.year:
        return f"{ap_date(first)[:-6].rstrip()} – {ap_date(last)}"
    return f"{ap_date(first)} – {ap_date(last)}"


# --------------------------------------------------------------------------
# Drafting
# --------------------------------------------------------------------------

async def write_synopsis(kind: SynopsisKind, feeders: List[Feeder]) -> SynopsisDraft:
    prompt = user_prompt.format(
        kind_framing=kind.framing,
        case_count=len(feeders),
        date_range=date_range(feeders),
        case_blocks="\n\n".join(f.prompt_block() for f in feeders),
    )
    logger.info("Generating %s from %d post(s)", kind.label, len(feeders))
    return (await get_synopsis_agent().run(user_prompt=prompt)).output


Pair = Tuple[Feeder, SynopsisEntry]


def reconcile(draft: SynopsisDraft, feeders: List[Feeder]) -> Tuple[List[Pair], List[Feeder], List[str]]:
    """Join the agent's entries back to the posts they came from.

    Returns (pairs in presentation order, feeders the agent skipped, unknown
    refs). A skipped feeder is NOT drained: it comes back next run.
    """
    by_ref = {f.ref: f for f in feeders}
    seen: Dict[str, SynopsisEntry] = {}
    unknown: List[str] = []
    for entry in draft.entries:
        ref = (entry.ref or "").strip()
        if ref not in by_ref:
            unknown.append(ref or "(blank)")
            continue
        if ref in seen:
            logger.warning("Agent emitted two entries for %s; keeping the first", ref)
            continue
        seen[ref] = entry
    pairs = [(f, seen[f.ref]) for f in feeders if f.ref in seen]
    missed = [f for f in feeders if f.ref not in seen]
    return pairs, missed, unknown


def assemble(draft: SynopsisDraft, pairs: List[Pair], subtitle: str = "") -> str:
    """Build the post body. The agent's prose, our structure."""
    blocks: List[str] = []
    if subtitle:
        blocks.append(f"## {subtitle}")
    blocks.append(draft.intro.strip())
    for n, (feeder, entry) in enumerate(pairs, 1):
        blocks.append(f"## {n}. {entry.topic_label.strip()}")
        cite = feeder.citation_line
        head = f"*[{feeder.case_name}]({feeder.link})*"
        blocks.append(f"{head}{' &mdash; ' + cite if cite else ''}")
        blocks.append(entry.what_happened.strip())
        blocks.append(f"**Why it matters.** {entry.why_it_matters.strip()}")
    if draft.closing.strip():
        blocks.append("## Bottom Line")
        blocks.append(draft.closing.strip())
    return "\n\n".join(blocks)


def sources_comment(pairs: List[Pair], ok_tag: str) -> str:
    """The recovery note: which posts fed this draft and what was taken off them.

    If the draft is discarded, re-tagging is copy and paste from here.
    """
    lines = [SOURCES_START,
             f"Drafted {datetime.date.today().isoformat()}. "
             f"The '{ok_tag}' tag was removed from these posts:"]
    for feeder, _ in pairs:
        lines.append(f"  {feeder.wp_id} | {feeder.ref} | {feeder.case_name} | {feeder.link}")
    lines.append(SOURCES_END)
    return "\n".join(lines)


def write_preview(kind: SynopsisKind, draft: SynopsisDraft, body_md: str,
                  pairs: List[Pair], missed: List[Feeder]) -> Path:
    """Save the drafted roundup locally. Touches neither WordPress nor the queue."""
    PREVIEW_DIR.mkdir(exist_ok=True)
    path = PREVIEW_DIR / f"{kind.name}-{datetime.date.today().isoformat()}.md"
    header = [
        f"<!-- PREVIEW ONLY: no WordPress draft was created and no tags were removed. -->",
        f"# {draft.headline}",
        f"*Title: {len(draft.headline)} chars | Meta: {len(draft.meta_description)} chars | "
        f"Focus kw: {draft.seo_focus_kw} | {len(pairs)} of {len(pairs) + len(missed)} queued cases*",
        f"*Meta description: {draft.meta_description}*",
        "---",
    ]
    footer = ["", "---", "", "Cases covered:"]
    footer += [f"  {n}. {f.case_name} ({f.ref}) -> {f.link}" for n, (f, _) in enumerate(pairs, 1)]
    if missed:
        footer += ["", "Queued but left out by the writer (would stay tagged):"]
        footer += [f"  - {f.case_name} ({f.ref})" for f in missed]
    path.write_text("\n\n".join(header) + "\n\n" + body_md + "\n" + "\n".join(footer),
                    encoding="utf-8")
    logger.info("Preview written to %s", path.resolve())
    return path


def create_draft(kind: SynopsisKind, draft: SynopsisDraft, body_md: str,
                 sources: str, marker_id: Optional[int]) -> dict:
    """Create the WordPress draft. No featured image: Thomas makes the artwork."""
    html = markdown.markdown(body_md, extensions=["extra", "nl2br", "sane_lists"])
    payload: Dict[str, object] = {
        "title": draft.headline,
        "content": f"{html}\n{sources}",
        "status": "draft",
        "author": int(settings.author_id),
        "comment_status": "closed",
        "tags": [t for t in [marker_id] if t],
        "meta": {
            "_yoast_wpseo_title": draft.headline,
            "_yoast_wpseo_metadesc": draft.meta_description[:156],
            "_yoast_wpseo_focuskw": draft.seo_focus_kw,
            "_yoast_wpseo_author": "Thomas J. Daley",
        },
    }
    cat = category_id(settings.synopsis_category)
    if cat:
        payload["categories"] = [cat]

    r = requests.post(f"{settings.wp_base_url}/posts", json=payload, auth=AUTH, timeout=60)
    if r.status_code != 201:
        raise RuntimeError(f"WordPress refused the draft: {r.status_code} {r.text[:400]}")
    return r.json()


def drain(pairs: List[Pair], ok_id: int) -> List[str]:
    """Take the ok_ tag off each post that made it into the draft.

    Runs only after the draft exists. A failure here is harmless: the post
    simply shows up in the next batch, and it is reported either way.
    """
    failures: List[str] = []
    for feeder, _ in pairs:
        try:
            update_terms(feeder.wp_id, remove_tags=[ok_id])
        except Exception as e:
            logger.error("Could not untag post %s: %s", feeder.wp_id, e)
            failures.append(f"{feeder.case_name} (post {feeder.wp_id}): {e}")
    return failures


# --------------------------------------------------------------------------
# The command
# --------------------------------------------------------------------------

async def run(kind_name: str, dry_run: bool = False, preview: bool = False) -> RunReport:
    kind = KINDS[kind_name]
    report = RunReport(label=kind.label)

    ok_id = get_tag_id(kind.ok_tag)
    if not ok_id:
        report.notes.append(f"WordPress tag '{kind.ok_tag}' not found; nothing to collect.")
        return report

    feeders = collect(kind)

    if dry_run:
        blocked = unreviewed_drafts(kind)
        for d in blocked:
            report.notes.append(f"blocked by an unpublished draft: {d['title']['rendered']} "
                                f"-> {edit_link(d['id'])}")
        if not feeders:
            report.notes.append(f"Nothing tagged '{kind.ok_tag}'.")
        for f in feeders:
            state = "ready" if (f.holding or f.legal_issue) else "no case data (title only)"
            report.deferred.append(f"{f.case_name} [{f.ref}, {state}]")
        if feeders:
            report.notes.append(f"Date range: {date_range(feeders)}")
        return report

    # One post at a time: whichever day of the weekend you tag on, you get one
    # roundup, not three. A preview is exempt -- it changes nothing.
    blocked = [] if preview else unreviewed_drafts(kind)
    if blocked:
        for d in blocked:
            report.notes.append(f"{kind.label} already drafted and awaiting review: "
                                f"{d['title']['rendered']} -> {edit_link(d['id'])}")
        report.notes.append("Publish or delete that draft and run again. Nothing was collected.")
        return report

    if not feeders:
        logger.info("Nothing tagged '%s'; no %s to draft.", kind.ok_tag, kind.label)
        return report

    try:
        draft = await write_synopsis(kind, feeders)
    except Exception as e:
        logger.exception("%s generation failed", kind.label)
        report.failed.append(f"generation failed, queue untouched: {e}")
        return report

    draft.headline, trimmed = strip_headline_date(draft.headline)
    if trimmed:
        logger.info("Trimmed the date clause from the headline: %s", draft.headline)

    pairs, missed, unknown = reconcile(draft, feeders)
    if not pairs:
        report.failed.append("the agent returned no usable entries; queue untouched")
        return report

    if preview:
        path = write_preview(kind, draft, assemble(draft, pairs, subtitle_for(kind, feeders)),
                             pairs, missed)
        report.notes.append(f"preview only, nothing published and nothing untagged: {path.resolve()}")
        report.notes.append(f"headline: {draft.headline}")
        if missed:
            report.notes.append(f"{len(missed)} queued case(s) left out: "
                                + "; ".join(f.case_name for f in missed))
        if unknown:
            report.notes.append("unrecognized ref(s): " + ", ".join(unknown))
        return report

    # The marker tag is what makes the next run see this draft and stand down.
    # An untagged roundup would be invisible to that guard, so no tag, no draft.
    marker_id = ensure_tag(kind.marker_tag, kind.marker_tag_name)
    if not marker_id:
        report.failed.append(
            f"WordPress tag '{kind.marker_tag}' is missing and could not be created; "
            "drafting would break the one-post-at-a-time guard. Queue untouched.")
        return report

    try:
        post = create_draft(kind, draft, assemble(draft, pairs, subtitle_for(kind, feeders)),
                            sources_comment(pairs, kind.ok_tag), marker_id)
    except Exception as e:
        logger.exception("Could not create the %s draft", kind.label)
        report.failed.append(f"draft not created, queue untouched: {e}")
        return report

    report.published.append(f"{draft.headline}\n    {edit_link(post['id'])}")
    report.notes.append(f"{len(pairs)} case(s) covered; set the featured image before publishing.")
    for feeder, _ in pairs:
        report.notes.append(f"  included: {feeder.case_name} ({feeder.ref})")

    failures = drain(pairs, ok_id)
    if failures:
        report.notes.append(f"could not remove '{kind.ok_tag}' from {len(failures)} post(s); "
                            "they will reappear in the next batch: " + "; ".join(failures))
    if missed:
        report.notes.append(
            f"{len(missed)} tagged post(s) were left out by the writer and kept their "
            f"'{kind.ok_tag}' tag: " + "; ".join(f.case_name for f in missed))
    if unknown:
        report.notes.append(f"writer returned {len(unknown)} unrecognized ref(s), ignored: "
                            + ", ".join(unknown))
    return report
