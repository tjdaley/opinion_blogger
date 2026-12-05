"""
instagram_roundup_agent.py - Turn a published roundup post into the editorial
text of a carousel: a cover, one slide per featured case, and a caption.

Same division of labor as instagram_agent.py. The agent chooses which cases
carry the week and writes the one line that fits on a slide; the court labels,
case numbers, dates, slide count, alt text and the fixed caption lines are
computed in instagram/roundup_content.py from the post itself.

Each slide echoes the REF it was given, so a slide can always be matched back
to the case it came from -- the same join the blog roundup uses.
"""
from typing import Annotated, List, Optional

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from agents.util import configure_model, get_prompt
from util.settings import settings


class RoundupSlideDraft(BaseModel):
    ref: str = Field(description="Echo the REF of the case this slide covers, exactly as given.")
    short_case_name: str = Field(max_length=40, description="Short form, e.g. 'In re McDowell' or 'Patel v. Ron Hoover'")
    topic_label: str = Field(max_length=40, description="The doctrinal hook, 2-5 words, as the slide's heading")
    takeaway: str = Field(max_length=170, description="The one thing a practitioner must know. One or two sentences.")


class InstagramRoundupDraft(BaseModel):
    topic_label: str = Field(max_length=26, description="2-3 words naming what the batch is about, e.g. 'Appellate Traps'")
    hook: str = Field(max_length=90, description="Cover headline: the through-line across the cases, in plain English")
    slides: List[RoundupSlideDraft] = Field(min_length=3, max_length=6)
    caption_body: str = Field(max_length=1200, description="Caption WITHOUT link-in-bio, disclaimer, or hashtags")
    hashtags: List[Annotated[str, Field(pattern=r"^#[A-Za-z0-9]{2,30}$")]] = Field(min_length=3, max_length=5)


_agent: Optional[Agent[None, InstagramRoundupDraft]] = None


def get_instagram_roundup_agent() -> Agent[None, InstagramRoundupDraft]:
    """Lazy singleton so the agent is built inside the running event loop."""
    global _agent
    if _agent is None:
        _agent = Agent(
            model=configure_model(
                mode="chat",
                no_safety=True,
                override_vendor=settings.instagram_agent_vendor or None,
                override_model=settings.instagram_agent_model or None,
            ),
            output_type=InstagramRoundupDraft,
            system_prompt=get_prompt("instagram_roundup_agent_system_prompt", raise_error=True),
            name="InstagramRoundupAgent",
            retries=2,
        )
    return _agent


user_prompt = get_prompt("instagram_roundup_agent_user_prompt_template", raise_error=True)
