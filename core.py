import datetime
import os
from typing import List, Optional, Union
import requests
import fitz  # pyright: ignore[reportMissingTypeStubs] # PyMuPDF
from urllib3.util.retry import Retry
from requests.adapters import HTTPAdapter
from util.settings import settings

from db.models.opinion_tracking import OpinionTrackingInDB
from db.connection import opinion_tracking_repo
from agents.family_angle_agent import get_family_angle_agent, user_prompt as family_angle_user_prompt, FamilyAngle
from agents.case_analysis_agent import get_case_analysis_agent, user_prompt as case_analysis_user_prompt, CaseAnalysis, CaseLegalAnalysis
from agents.case_info_extraction_agent import get_case_info_extraction_agent, user_prompt as case_info_extraction_user_prompt, CaseInfo
from util.loggerfactory import LoggerFactory

logger = LoggerFactory.create_logger(__name__)

# --- CONFIGURATION ---
OPINION_LOCAL_PATH = settings.opinion_local_path
POSTS_LOCAL_PATH = settings.posts_local_path
SCOTX_URL = settings.scotx_url
MAX_OPINION_SIZE = settings.max_opinion_size

# --- READ DEPTH ---
# Reading the whole document is the default. Truncation has to be asked for,
# because a call site that forgets a limit should cost tokens rather than
# quietly hollow out the analysis. The blog path spent months reading the first
# 5 pages, then the first 40, of opinions whose reasoning sits in the last
# third: in a 62-page termination opinion the Standard of Review heading fell
# on page 39 and the 40-page window stopped one page into it.
#
# TRIAGE_PAGE_LIMIT is the cheap read: enough to tell family law from not and
# to pull the caption data, used on every opinion scraped including the ~40%
# that are rejected outright.
TRIAGE_PAGE_LIMIT = 5

# Ten times the largest opinion yet observed (82 pages / 155,244 characters
# across 2,606 stored PDFs). Nothing this size is an opinion: it is a wrong
# link, a clerk's record, or OCR noise. This exists to notice, not to trim --
# nothing is truncated on account of it.
OVERSIZE_PAGES = 400
OVERSIZE_CHARS = 1_500_000

# SearchMedia.aspx sometimes answers with the Texas Judicial Branch site itself
# rendered to PDF: navigation menus where an opinion should be. It opens as a
# valid four-page PDF of plausible size, so neither the oversize guard nor any
# length check notices, and a blog post gets written about nothing. Five of the
# 2,686 stored PDFs are this document, each one a case whose MediaVersionID has
# since gone dead.
SITE_CHROME_MARKERS = (
    "Skip to main content", "Click to expand submenu", "Texas Judicial\nBranch",
)

# Appended to by get_pdf_text, read by the pipeline's end-of-run report.
oversize_reads: List[str] = []

# Cases that reached analysis with no obtainable PDF. Each one is a family-law
# opinion that silently never becomes a blog post, so the run reports them
# rather than leaving the evidence in the log.
missing_pdf_cases: List[str] = []

# --- BROWSER HEADERS ---
# Shared Chrome 143 headers to bypass bot detection (e.g. Azure Application Gateway)
BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
    'Accept-Language': 'en-US,en;q=0.9',
    'Accept-Encoding': 'gzip, deflate, br, zstd',
    'DNT': '1',
    'Sec-CH-UA': '"Google Chrome";v="143", "Chromium";v="143", "Not A(Brand";v="24"',
    'Sec-CH-UA-Mobile': '?0',
    'Sec-CH-UA-Platform': '"Windows"',
    'Sec-Fetch-Dest': 'document',
    'Sec-Fetch-Mode': 'navigate',
    'Sec-Fetch-Site': 'none',
    'Sec-Fetch-User': '?1',
}

# --- SESSION SETUP ---
def get_robust_session() -> requests.Session:
    session = requests.Session()
    # Retry strategy:
    # total=5 (try 5 times), backoff_factor=1 (wait 1s, 2s, 4s, 8s...)
    # status_forcelist (retry on these specific server errors)
    retry_strategy = Retry(
        total=5,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "OPTIONS"]
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session

# Initialize global session
http = get_robust_session()

def ensure_directories():
    """Creates output directories if they don't exist."""
    for path in [OPINION_LOCAL_PATH, POSTS_LOCAL_PATH]:
        if not os.path.exists(path):
            os.makedirs(path)

def get_pdf_text(filepath: str, page_limit: Optional[int] = None,
                 max_chars: Optional[int] = None) -> str:
    """
    Extracts text from a PDF.

    Reads the entire document by default. Callers that only need a cheap look
    -- classification and triage -- pass page_limit=TRIAGE_PAGE_LIMIT
    explicitly. Anything doing real analysis should take the whole thing: the
    court's reasoning and disposition are at the end, so a front-truncated
    opinion loses precisely the part worth writing about.

    Arguments:
        filepath -- path to the PDF
        page_limit -- maximum pages to read; None reads every page
        max_chars -- hard character cap; None applies no cap
    Returns:
        Extracted opinion text
    """
    text = ""
    page_count = 0
    try:
        with fitz.open(filepath) as doc:
            page_count = doc.page_count
            for page in (doc if page_limit is None else doc[:page_limit]):
                text += page.get_text()
        if page_limit is not None and page_count > page_limit:
            logger.warning(
                "Opinion %s is %d pages; read only the first %d.",
                os.path.basename(filepath), page_count, page_limit
            )
    except Exception as e:
        logger.error("Error reading PDF %s: %s", filepath, e)

    # Not an opinion. Say so loudly instead of feeding it to a model.
    if page_count > OVERSIZE_PAGES or len(text) > OVERSIZE_CHARS:
        note = f"{os.path.basename(filepath)} ({page_count} pages, {len(text):,} chars)"
        logger.error(
            "Oversize document %s exceeds the %d-page / %d-character tripwire; "
            "this is unlikely to be an opinion -- check the source link.",
            note, OVERSIZE_PAGES, OVERSIZE_CHARS
        )
        if note not in oversize_reads:
            oversize_reads.append(note)

    if max_chars is not None and len(text) > max_chars:
        logger.warning(
            "Opinion %s truncated for the LLM: kept %d of %d characters (cap %d).",
            os.path.basename(filepath), max_chars, len(text), max_chars
        )
        return text[:max_chars]

    return text

def format_opinion_date(opinion_date: Union[datetime.date, str, None]) -> str:
    """
    Renders the opinion date for a prompt, unambiguously.

    The scrapers take this date from the court's own release list, so it is
    authoritative -- unlike a year inferred from the case number, which encodes
    when the APPEAL was filed.
    """
    if not opinion_date:
        return ("not supplied -- use the filing date stated in the opinion text, and if "
                "the text states none, omit the year rather than guessing one")
    if isinstance(opinion_date, str):
        try:
            opinion_date = datetime.datetime.strptime(opinion_date[:10], "%Y-%m-%d").date()
        except ValueError:
            return opinion_date
    return f"{opinion_date:%B} {opinion_date.day}, {opinion_date.year} (four-digit year: {opinion_date.year})"

async def analyze_with_full_text(
    case_name: str,
    full_text: str,
    opinion_date: Optional[datetime.date] = None,
) -> CaseAnalysis:
    """
    Uses the actual opinion text to extract professional legal data.

    Arguments:
        case_name -- Name of the case
        full_text -- Full text of the court opinion
        opinion_date -- Date the opinion issued, from the court's release record.
                        Passed to the analysis agent so the year in the headline
                        and meta description is known rather than inferred.

    Returns:
        Instance of CaseAnalysis
    """
    # Extract simple fields with the case info extraction agent first
    info_prompt = case_info_extraction_user_prompt.format(opinion_text=full_text)
    info_result = await get_case_info_extraction_agent().run(user_prompt=info_prompt)
    case_info: CaseInfo = info_result.output

    prompt = case_analysis_user_prompt.format(
        opinion_text=full_text,
        opinion_date=format_opinion_date(opinion_date),
    )
    result = await get_case_analysis_agent().run(user_prompt=prompt)
    legal_analysis: CaseLegalAnalysis = result.output

    return CaseAnalysis(
        family_law=case_info.family_law,
        headline=legal_analysis.headline,
        legal_issue=legal_analysis.legal_issue,
        holding=legal_analysis.holding,
        case_name=case_info.case_name,
        lower_court_name=case_info.lower_court_name,
        seo_title="",
        seo_focus_kw=legal_analysis.seo_focus_kw,
        meta_description=legal_analysis.meta_description,
        has_substance=case_info.has_substance
    )

async def get_opinion_pdf_path(opinion: OpinionTrackingInDB) -> Optional[str]:
    """
    Returns the local path to the opinion PDF, downloading it from the web only
    if it isn't already cached at OPINION_LOCAL_PATH/<case_number>.pdf.

    :param opinion: The OpinionTrackingInDB entry containing case information
    :return: The local file path of the PDF or None if it could not be obtained
    """
    local_path = os.path.join(OPINION_LOCAL_PATH, f"{opinion.case_number}.pdf")
    if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
        logger.info("Using cached PDF for case %s at %s", opinion.case_number, local_path)
        return local_path

    if not opinion.opinion_link:
        logger.warning("No opinion link for case %s, cannot download PDF.", opinion.case_number)
        return None
    try:
        response = http.get(opinion.opinion_link, headers=BROWSER_HEADERS, timeout=30)
        response.raise_for_status()
        with open(local_path, 'wb') as f:
            f.write(response.content)
        logger.info("Downloaded PDF for case %s to %s", opinion.case_number, local_path)
        return local_path
    except Exception as e:
        logger.error("Error downloading PDF for case %s: %s", opinion.case_number, e)
        logger.exception(e)
        return None


async def opinion_pdf_text(opinion: OpinionTrackingInDB,
                           page_limit: Optional[int] = None,
                           max_chars: Optional[int] = None) -> str:
    """
    Returns the opinion's text, read from its PDF.

    The PDF is the only source. The opinion_text column is deliberately not
    consulted: it holds the triage read -- the first TRIAGE_PAGE_LIMIT pages,
    enough to classify a case and nowhere near enough to analyse one -- and
    quietly standing in for a missing PDF is how drafts came to announce that
    "the supplied excerpt does not" reach the court's holding.

    Returns "" when no usable PDF can be obtained, so the caller skips the case
    rather than working from a fragment. Such cases are recorded in
    missing_pdf_cases for the end-of-run report.

    Arguments:
        opinion -- the case row
        page_limit -- maximum pages to read; None (the default) reads every page
        max_chars -- hard character cap; None applies no cap
    Returns:
        Extracted opinion text, or "" if the PDF could not be read
    """
    local_path = await get_opinion_pdf_path(opinion)
    if not local_path:
        logger.error(
            "No PDF available for case %s; skipping rather than analysing the "
            "%d-character triage cache.",
            opinion.case_number, len(opinion.opinion_text or "")
        )
        _record_missing_pdf(opinion, "no PDF")
        return ""

    text = get_pdf_text(local_path, page_limit=page_limit, max_chars=max_chars)
    if not text:
        logger.error(
            "PDF for case %s produced no text (corrupt, or a scan with no text layer?).",
            opinion.case_number
        )
        _record_missing_pdf(opinion, "PDF unreadable")
        return text

    if is_site_chrome(text):
        # The court's own navigation, not its opinion. Analysing this would
        # produce a confident post about nothing, so refuse it outright: the
        # case is reported as unreadable and skipped.
        logger.error(
            "PDF for case %s is the court website, not an opinion -- the media link "
            "has probably gone dead. Refusing to analyse it.",
            opinion.case_number
        )
        _record_missing_pdf(opinion, "site chrome, not an opinion")
        return ""

    return text


def is_site_chrome(text: str) -> bool:
    """True when this text is the court website rather than an opinion."""
    return sum(1 for m in SITE_CHROME_MARKERS if m in text) >= 2


def _record_missing_pdf(opinion: OpinionTrackingInDB, reason: str) -> None:
    """Note a case that reached analysis without usable opinion text."""
    note = f"{opinion.case_number} ({opinion.court or '?'}) -- {reason}"
    if note not in missing_pdf_cases:
        missing_pdf_cases.append(note)


async def review_non_family_cases():
    """
    Reviews 'pending-family-review' cases (including Criminal) for Family Law relevance.
    """
    records, _ = opinion_tracking_repo.select_many(
        condition={"status": "pending-family-review", 'is_family_law': False}
    )
    records: List[OpinionTrackingInDB]

    for row in records:
        case_name = row.headline
        # Full text: this decides whether a case becomes a blog post at all, and
        # a crossover family-law angle is usually buried in the analysis.
        opinion_txt = await opinion_pdf_text(row)
        if not opinion_txt:
            # Leave the status alone so the case comes back round rather than
            # being rejected on the strength of no evidence at all.
            logger.warning(
                "No opinion text for case %s; leaving it in pending-family-review.",
                row.case_number
            )
            continue

        try:
            # We use the updated strategist prompt here
            prompt = family_angle_user_prompt.format(
                case_name=case_name,
                opinion_text=opinion_txt
            )
            result = await get_family_angle_agent().run(user_prompt=prompt)

            review: FamilyAngle = result.output

            if review.is_procedurally_relevant:
                row.status = "pending-blog"
                # We store the specific "angle" in the headline or a dedicated metadata field
                row.headline = f"CROSSOVER: {review.new_headline}"
                logger.info("Upgraded %s (Court: %s) to pending-blog.", row.case_number, row.court)
            else:
                row.status = "rejected"
                logger.info("Permanently rejected %s.", row.case_number)

        except Exception as e:
            # Handle Gemini content filter blocks or other API errors
            logger.error("Error analyzing case %s: %s. Marking for manual review.", row.case_number, e)
            row.status = "pending-family-review"  # Keep in pending-family-review for manual review
            continue

        opinion_tracking_repo.update(row.id, row.model_dump(mode="json"))

def download_pdf(url: str, case_number: str) -> str | None:
    """
    Downloads the PDF opinion from the given URL.

    Arguments:
        url -- URL of the PDF
        case_number -- Case number to name the file
    Returns:
        Full path to the downloaded PDF or None if failed
    """
    filename = f"{case_number}.pdf"
    full_path = os.path.join(OPINION_LOCAL_PATH, filename)

    headers = {**BROWSER_HEADERS, 'Accept': 'application/pdf,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8', 'Sec-Fetch-Site': 'same-origin'}

    response = http.get(url, headers=headers, timeout=15)
    if response.status_code == 200:
        with open(full_path, 'wb') as f:
            f.write(response.content)
        return full_path
    logger.error("Failed to download PDF from %s for case %s. Status code: %d", url, case_number, response.status_code)
    return None
