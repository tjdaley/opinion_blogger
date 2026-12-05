"""
synopsis_agent.py - Write a roundup post covering several already-published
posts (the weekly synopsis, or a Supreme Court of Texas synopsis).

The agent writes only editorial prose. Every fact that is already known -- case
numbers, courts, dates, permalinks, the order of the entries -- is assembled in
synopsis.py, so it cannot drift. Each entry echoes back the `ref` it was given;
that is the join key, and an entry the agent drops is left in the queue rather
than silently lost.
"""
from typing import List, Optional

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from agents.util import configure_model, get_prompt
from util.settings import settings


class SynopsisEntry(BaseModel):
    ref: str = Field(description="Echo the REF of the case this entry covers, exactly as given.")
    topic_label: str = Field(max_length=70, description="The doctrinal hook, 3-8 words, e.g. 'Rule 683 trial settings'")
    what_happened: str = Field(max_length=600, description="2-3 sentences: the posture, the question, what the court did")
    why_it_matters: str = Field(max_length=500, description="1-2 sentences of practice consequence for a Texas family lawyer")


class SynopsisDraft(BaseModel):
    headline: str = Field(max_length=100, description="The post title. No brand suffix, no clickbait.")
    intro: str = Field(max_length=900, description="2-4 sentences framing what this batch of cases adds up to")
    entries: List[SynopsisEntry] = Field(min_length=1)
    closing: str = Field(max_length=600, description="2-3 sentences: the through-line, or what to watch next")
    meta_description: str = Field(max_length=155)
    seo_focus_kw: str = Field(description="The 3-5 word search phrase for the roundup as a whole")


_agent: Optional[Agent[None, SynopsisDraft]] = None


def get_synopsis_agent() -> Agent[None, SynopsisDraft]:
    """Lazy singleton, built inside the running event loop."""
    global _agent
    if _agent is None:
        _agent = Agent(
            model=configure_model(
                mode="chat",
                no_safety=True,
                override_vendor=settings.synopsis_agent_vendor or None,
                override_model=settings.synopsis_agent_model or None,
            ),
            output_type=SynopsisDraft,
            system_prompt=get_prompt("synopsis_agent_system_prompt", raise_error=True),
            name="SynopsisAgent",
        )
    return _agent


user_prompt = get_prompt("synopsis_agent_user_prompt_template", raise_error=True)
