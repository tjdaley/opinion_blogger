"""
source.py - Normalize a WordPress post into what the social agents need.

Works for any post. Four kinds, decided here:

  weekly_synopsis / scotx_synopsis  carries the roundup marker tag written by
                                    synopsis.py. Several cases, no case_key of
                                    its own, and its own social templates.
  opinion                           carries a ~~case_key~~ token, and picks up
                                    its court_opinions row when one exists.
  commentary                        everything else.
"""
import datetime
import html
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal, Optional

from markdownify import markdownify as md

from db.connection import court_opinion_repo
from db.models.court_opinion import CourtOpinionInDB
from post_migrator import find_case_key, get_tag_id
from util.settings import settings

Kind = Literal["opinion", "commentary", "weekly_synopsis", "scotx_synopsis"]
SYNOPSIS_KINDS = ("weekly_synopsis", "scotx_synopsis")

_GATE_BLOCK = re.compile(r"<!-- GATE-REVIEW-NOTES START -->.*?<!-- GATE-REVIEW-NOTES END -->", re.S)
# The list of posts a synopsis was drafted from (see synopsis.py). Operator
# bookkeeping, never copy: strip it before anything is written from the body.
_SYNOPSIS_SOURCES = re.compile(r"<!-- SYNOPSIS-SOURCES START.*?SYNOPSIS-SOURCES END -->", re.S)
_CASE_KEY_TOKEN = re.compile(r"~~[0-9a-fA-F-]{36}~~")
# "... for the Week Ending December 4, 2026" from the roundup subtitle, and the
# numbered case headings, so the card can state the week and the count without
# the agent being trusted to count.
_WEEK_ENDING = re.compile(r"Week Ending\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})")
_NUMBERED_HEADING = re.compile(r"^#{1,3}\s+\d+\.\s+\S", re.M)
_SOURCE_LINE = re.compile(r"^\s{2}\d+\s\|\s", re.M)


@lru_cache(maxsize=1)
def synopsis_tag_ids() -> dict[int, str]:
    """WordPress tag id -> roundup kind, for the two marker tags."""
    found = {}
    for kind, slug in (("weekly_synopsis", settings.weekly_synopsis_tag),
                       ("scotx_synopsis", settings.scotx_synopsis_tag)):
        tag_id = get_tag_id(slug)
        if tag_id:
            found[tag_id] = kind
    return found


def queue_order(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order a publishing queue: roundups first, then oldest first.

    WordPress returns newest first, which leaves old posts waiting for as long
    as new ones keep being tagged. Roundups are about one particular week, so
    they don't wait behind the backlog.
    """
    roundups = synopsis_tag_ids().keys()
    return sorted(posts, key=lambda p: (not (roundups & set(p["tags"])), p["date"]))


def _week_ending(raw: str, body: str, published: Optional[str]) -> str:
    """The roundup's week, from its own subtitle; failing that, from its date."""
    for text in (raw, body):
        found = _WEEK_ENDING.search(text)
        if found:
            return found.group(1)
    try:
        d = datetime.date.fromisoformat((published or "")[:10])
    except ValueError:
        d = datetime.date.today()
    friday = d - datetime.timedelta(days=(d.weekday() - 4) % 7)
    return f"{friday:%B} {friday.day}, {friday.year}"


@dataclass
class SourcePost:
    wp_id: int
    title: str
    link: str
    text: str            # markdown body, cleaned of pipeline tokens
    kind: Kind
    tag_ids: list[int]
    category_ids: list[int]
    case_key: Optional[str] = None
    opinion: Optional[CourtOpinionInDB] = None
    week_ending: str = ""   # roundups only, e.g. "December 4, 2026"
    case_count: int = 0     # roundups only: how many cases it covers

    @property
    def is_synopsis(self) -> bool:
        return self.kind in SYNOPSIS_KINDS


def from_wp(post: dict[str, Any]) -> SourcePost:
    raw = post["content"]["raw"]
    raw = _SYNOPSIS_SOURCES.sub("", _GATE_BLOCK.sub("", raw))
    body = md(raw, strip=["script", "style"], heading_style="ATX")
    case_key = find_case_key(body) or None
    body = _CASE_KEY_TOKEN.sub("", body).strip()

    # A roundup is identified by its marker tag, not by its content: it has no
    # case_key of its own and would otherwise pass as commentary.
    synopsis_kind = next((k for t, k in synopsis_tag_ids().items() if t in post["tags"]), None)

    opinion = None
    if case_key and not synopsis_kind:
        try:
            opinion = court_opinion_repo.select_one(condition={"case_key": case_key})
        except Exception:
            opinion = None

    week_ending = ""
    case_count = 0
    if synopsis_kind:
        week_ending = _week_ending(raw, body, post.get("date"))
        # Count what the post actually shows, so deleting a case while editing
        # is reflected; the sources note is the fallback.
        case_count = (len(_NUMBERED_HEADING.findall(body))
                      or len(_SOURCE_LINE.findall(raw)))

    return SourcePost(
        wp_id=post["id"],
        title=html.unescape(post["title"]["rendered"]),
        link=post["link"],
        text=body,
        kind=synopsis_kind or ("opinion" if case_key else "commentary"),
        tag_ids=list(post["tags"]),
        category_ids=list(post["categories"]),
        case_key=case_key,
        opinion=opinion,
        week_ending=week_ending,
        case_count=case_count,
    )
