"""
roundup.py - Read a published roundup post back into its cases.

synopsis.py writes the post; this reads it. Parsing what was actually
published, rather than re-deriving it from the database, means an edit Thomas
made before publishing -- a case deleted, a heading reworded -- is what the
social posts work from.

The shape it expects is the one synopsis.assemble() writes:

    ## 3. Associate judge receivership appeals

    *[Case Name](https://link)* - Dallas Court of Appeals - No. 05-26-01134-CV - Nov. 30, 2026

    What happened...

    **Why it matters.** ...
"""
import re
from dataclasses import dataclass
from typing import List

from util.loggerfactory import LoggerFactory

logger = LoggerFactory.create_logger(__name__)

# "## 3. Associate judge receivership appeals" -- the numbered case headings
# only; the subtitle and "Bottom Line" carry no number and are skipped.
_HEADING = re.compile(r"^#{2,3}[ \t]+(\d+)\.[ \t]+(.+?)[ \t]*$", re.M)
# The citation line: an italic linked case name, then the court/number/date.
_CITATION = re.compile(
    r"\*\[(?P<name>[^\]]+)\]\((?P<link>[^)\s]+)\)\*(?:[ \t]*[—–-][ \t]*(?P<cite>.+))?"
)
_WHY = re.compile(r"\*\*Why it matters\.?\*\*[ \t]*", re.I)
_WS = re.compile(r"\s+")


def _flatten(text: str) -> str:
    """One paragraph of plain text. Editing a post in WordPress can collapse the
    blank lines between paragraphs, so the split cannot rely on them."""
    return _WS.sub(" ", text).strip()


@dataclass
class RoundupEntry:
    number: int
    topic_label: str
    case_name: str
    link: str
    citation: str      # "Dallas Court of Appeals - No. 05-26-01134-CV - Nov. 30, 2026"
    what_happened: str
    why_it_matters: str

    @property
    def ref(self) -> str:
        """Join key for the agent, which echoes it back."""
        return str(self.number)

    def prompt_block(self) -> str:
        lines = [f"REF: {self.ref}",
                 f"Topic: {self.topic_label}",
                 f"Case: {self.case_name}"]
        if self.citation:
            lines.append(f"Citation: {self.citation}")
        if self.what_happened:
            lines.append(f"What happened: {self.what_happened}")
        if self.why_it_matters:
            lines.append(f"Why it matters: {self.why_it_matters}")
        return "\n".join(lines)


def parse(body: str) -> List[RoundupEntry]:
    """Every numbered case in a roundup post, in the order it appears.

    Tolerant by design: a case whose citation line was edited away still comes
    back, with whatever text it has. Returns [] if the post has no numbered
    headings at all, which is the caller's signal to fall back.
    """
    heads = list(_HEADING.finditer(body))
    entries: List[RoundupEntry] = []

    for i, head in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
        chunk = body[head.end():end]

        citation = _CITATION.search(chunk)
        if citation:
            chunk = chunk[citation.end():]

        # Split on the "Why it matters." marker wherever it falls, rather than
        # on paragraph breaks: WordPress does not always keep those.
        why_at = _WHY.search(chunk)
        if why_at:
            what, why = _flatten(chunk[:why_at.start()]), _flatten(chunk[why_at.end():])
        else:
            what, why = _flatten(chunk), ""

        entries.append(RoundupEntry(
            number=int(head.group(1)),
            topic_label=head.group(2).strip(),
            case_name=(citation.group("name").strip() if citation else ""),
            link=(citation.group("link").strip() if citation else ""),
            citation=((citation.group("cite") or "").strip() if citation else ""),
            what_happened=what,
            why_it_matters=why,
        ))

    if not entries:
        logger.warning("No numbered case headings found in this roundup post.")
    return entries
