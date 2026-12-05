"""
roundup_content.py - Build a RoundupCarousel for one published roundup post.

The agent (agents/instagram_roundup_agent.py) chooses which cases carry the
week and writes the line that fits on a slide. Everything else -- the court
label, the citation line, the week, the slide count, the "plus N more" note,
the alt text and the fixed caption lines -- is computed here from the post, so
the carousel cannot claim a case, a court or a number the post does not carry.
"""
from typing import List, Optional

from pydantic import BaseModel, Field

from agents.instagram_roundup_agent import (
    InstagramRoundupDraft, get_instagram_roundup_agent, user_prompt,
)
from instagram.content import (
    CAPTION_DISCLAIMER, REQUIRED_HASHTAG, SLIDE_DISCLAIMER, caption_link_line,
)
from social.roundup import RoundupEntry, parse
from social.source import SourcePost
from util.loggerfactory import LoggerFactory
from util.settings import settings

logger = LoggerFactory.create_logger(__name__)

EYEBROW = {
    "weekly_synopsis": "Weekly Roundup",
    "scotx_synopsis": "Supreme Court of Texas",
}

FRAMING = {
    "weekly_synopsis": (
        "This is the weekly roundup of Texas appellate decisions that matter to "
        "family-law practitioners. Some are criminal or civil opinions that matter "
        "procedurally in a family case; treat those on their family-law consequence."
    ),
    "scotx_synopsis": (
        "This is the Supreme Court of Texas roundup. Every case below comes from the "
        "state's highest civil court, so these holdings bind every court of appeals "
        "and every trial court in Texas. Where a point was arguable between the "
        "districts and is now settled, say so."
    ),
}


class RoundupSlideContent(BaseModel):
    number: int                 # its place in the published post
    topic_label: str
    case_name: str              # short form, from the agent
    citation_line: str          # court / number / date, from the post
    takeaway: str


class RoundupCarousel(BaseModel):
    """What one roundup carousel is rendered from."""
    eyebrow: str = Field(description="'Weekly Roundup' or 'Supreme Court of Texas'")
    topic_label: str
    week_ending: str
    hook: str = Field(max_length=90)
    case_count: int             # how many the post covers in total
    variant: str = "weekly"     # "weekly" | "scotx" -- picks the cover treatment
    featured: List[RoundupSlideContent]
    caption: str = Field(max_length=2200)
    alt_texts: List[str] = Field(default_factory=list)

    @property
    def slide_count(self) -> int:
        """Cover + one per case + the closer."""
        return len(self.featured) + 2

    @property
    def remaining(self) -> int:
        return max(0, self.case_count - len(self.featured))

    @property
    def more_note(self) -> str:
        if self.remaining:
            return (f"Plus {self.remaining} more "
                    f"{'decision' if self.remaining == 1 else 'decisions'} in the full roundup")
        return "Every decision analyzed in the full roundup"


def assemble_caption(draft: InstagramRoundupDraft, link: str = "") -> str:
    tags = list(dict.fromkeys([REQUIRED_HASHTAG] + draft.hashtags))
    caption = "\n\n".join([draft.caption_body.strip(), caption_link_line(link),
                           CAPTION_DISCLAIMER, " ".join(tags)])
    return caption[:2200]


def alt_texts(c: RoundupCarousel) -> List[str]:
    """One per slide, built from the slide's own text so it cannot drift."""
    total = c.slide_count
    out = [f"Cover slide. {c.eyebrow}, week ending {c.week_ending}. {c.topic_label}. "
           f"{c.hook} Thomas J. Daley, {settings.instagram_firm_name}."]
    for i, slide in enumerate(c.featured, start=2):
        out.append(f"Slide {i} of {total}. Case {slide.number}: {slide.topic_label}. "
                   f"{slide.case_name}, {slide.citation_line}. {slide.takeaway}")
    out.append(f"Slide {total} of {total}. {c.more_note}. Read the full roundup; the link "
               f"is in the description. {SLIDE_DISCLAIMER}")
    return out


def _join(draft: InstagramRoundupDraft, entries: List[RoundupEntry]) -> List[RoundupSlideContent]:
    """Match each slide back to the case it was written from.

    A slide whose ref is not in the post is dropped rather than rendered: it
    would otherwise carry a citation line belonging to a different case.
    """
    by_ref = {e.ref: e for e in entries}
    slides: List[RoundupSlideContent] = []
    seen: set[str] = set()
    for s in draft.slides:
        ref = (s.ref or "").strip()
        entry = by_ref.get(ref)
        if not entry:
            logger.warning("Dropping slide for unknown ref %r", s.ref)
            continue
        if ref in seen:
            logger.warning("Dropping a second slide for ref %s", ref)
            continue
        seen.add(ref)
        slides.append(RoundupSlideContent(
            number=entry.number,
            topic_label=s.topic_label.strip() or entry.topic_label,
            case_name=s.short_case_name.strip() or entry.case_name,
            citation_line=entry.citation,
            takeaway=s.takeaway.strip(),
        ))
    slides.sort(key=lambda s: s.number)   # the order the post presents them
    return slides


async def build_roundup_carousel(src: SourcePost,
                                 max_slides: Optional[int] = None) -> RoundupCarousel:
    """Run the agent on one published roundup post and return render-ready content."""
    entries = parse(src.text)
    if not entries:
        raise ValueError(f"post {src.wp_id} has no numbered cases to build slides from")

    max_slides = max_slides or settings.instagram_roundup_max_slides
    intro = src.text.split("\n##", 1)[0].strip()

    prompt = user_prompt.format(
        kind_framing=FRAMING[src.kind],
        title=src.title,
        week_ending=src.week_ending or "not stated",
        case_count=len(entries),
        max_slides=max_slides,
        intro=intro[:1500],
        case_blocks="\n\n".join(e.prompt_block() for e in entries),
    )
    logger.info("Generating Instagram roundup draft for %s (%d cases)", src.title, len(entries))
    draft: InstagramRoundupDraft = (await get_instagram_roundup_agent().run(user_prompt=prompt)).output

    featured = _join(draft, entries)[:max_slides]
    if not featured:
        raise ValueError("the agent returned no slides that match a case in the post")

    content = RoundupCarousel(
        eyebrow=EYEBROW[src.kind],
        topic_label=draft.topic_label,
        week_ending=src.week_ending,
        hook=draft.hook if draft.hook.rstrip()[-1:] in ".!?" else draft.hook.rstrip() + ".",
        case_count=len(entries),
        variant="scotx" if src.kind == "scotx_synopsis" else "weekly",
        featured=featured,
        caption=assemble_caption(draft, src.link),
    )
    content.alt_texts = alt_texts(content)
    return content
