"""
post_polish.py - Deterministic tidy-up applied to a drafted post just before it
goes to WordPress.

Deliberately NOT a quality gate: no LLM, no judgment, no rewriting of prose.
Each rule fixes a mechanical defect whose correct answer is already known from
the database, and each one is a no-op when the draft is already right.

1. The year in a trailing "(YYYY)" headline token. The headline is written by
   the classifier, whose prompt contains only the opinion text; when the text
   carries no filing date it tends to infer the year from the case number,
   which encodes when the APPEAL was filed, not when the opinion issued.
2. A leading H1 repeating the headline. WordPress renders the title itself, so
   the duplicate shows up twice on the page.
"""
import datetime
import re
from typing import Optional, Tuple

from util.loggerfactory import LoggerFactory

logger = LoggerFactory.create_logger(__name__)

# "(2025)" at the very end of the headline - the house citation convention.
# Anchored so a year inside the headline (a statute, an older case) is left alone.
_TRAILING_YEAR = re.compile(r"\((19|20)\d{2}\)\s*$")

_LEADING_H1 = re.compile(r"\A\s*#\s+(?P<text>[^\n]+)\n*")


def _norm(text: str) -> str:
    """Loose comparison key: case, punctuation and whitespace don't count."""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def fix_headline_year(headline: str, opinion_date: Optional[datetime.date]) -> Tuple[str, bool]:
    """Force a trailing (YYYY) to the year the opinion issued."""
    if not headline or not opinion_date:
        return headline, False
    match = _TRAILING_YEAR.search(headline.strip())
    if not match or int(match.group(0)[1:5]) == opinion_date.year:
        return headline, False
    fixed = headline.strip()[: match.start()] + f"({opinion_date.year})"
    return fixed, True


def strip_duplicate_h1(body: str, headline: str) -> Tuple[str, bool]:
    """Drop a leading H1 that just repeats the headline.

    Only the first heading, and only when it matches: an H1 that says something
    different is the writer's own structure and is left alone.
    """
    if not body or not headline:
        return body, False
    match = _LEADING_H1.match(body)
    if not match:
        return body, False
    h1 = _norm(match.group("text"))
    title = _norm(headline)
    if not (h1 == title or h1 in title or title in h1):
        return body, False
    return body[match.end():].lstrip("\n"), True


def polish(headline: str, body: str, opinion_date: Optional[datetime.date],
           case_number: str = "") -> Tuple[str, str, list[str]]:
    """Apply every rule. Returns (headline, body, names of rules that fired)."""
    applied: list[str] = []
    headline, changed = fix_headline_year(headline, opinion_date)
    if changed:
        applied.append("headline-year")
    body, changed = strip_duplicate_h1(body, headline)
    if changed:
        applied.append("duplicate-h1")
    if applied:
        logger.info("Polished %s: %s", case_number or "draft", ", ".join(applied))
    return headline, body, applied
