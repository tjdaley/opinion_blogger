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
MAX_BLOG_OPINION_SIZE = settings.max_blog_opinion_size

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

def get_pdf_text(filepath: str, page_limit: int = 5, max_chars: int = MAX_OPINION_SIZE) -> str:
    """
    Extracts text from the PDF for AI analysis, subject to a page cap and a
    character cap. Both caps are silent to the LLM, so anything dropped here is
    simply invisible downstream -- hence the warnings when either one bites.

    Arguments:
        filepath -- path to the PDF file
        page_limit -- maximum number of pages to read. The default of 5 is the
                      scraping budget (enough to classify the case and pull the
                      caption data); the blog/Q&A stage reads far more.
        max_chars -- hard character cap. Defaults to MAX_OPINION_SIZE, the
                     scraping budget; the blog/Q&A stage passes
                     MAX_BLOG_OPINION_SIZE.

    Returns:
        Extracted text from the PDF, truncated to max_chars
    """
    text = ""
    try:
        with fitz.open(filepath) as doc:
            page_count = doc.page_count  # type: ignore
            for page in doc[:page_limit]:
                text += page.get_text()  # type: ignore
        if page_count > page_limit:
            logger.warning(
                "Opinion %s is %d pages; read only the first %d.",
                os.path.basename(filepath), page_count, page_limit
            )
    except Exception as e:
        logger.error("Error reading PDF %s: %s", filepath, e)
    if len(text) > max_chars:
        logger.warning(
            "Opinion %s truncated for the LLM: kept %d of %d characters (cap %d).",
            os.path.basename(filepath), max_chars, len(text), max_chars
        )
    return text[:max_chars]  # type: ignore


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

def opinion_text(row: OpinionTrackingInDB, page_limit: int = 5,
                 max_chars: int = MAX_OPINION_SIZE) -> str:
    """
    Retrieves the opinion text for a given case row. Tries to read from local PDF first;
    if not available, tries to find the opinion text in the database. If neither is available,
    returns an empty string.

    Arguments:
        row -- An instance of OpinionTrackingInDB representing a case
        page_limit -- maximum number of pages to read (default 5 for scraping; the
                      blog/Q&A stage reads far more)
        max_chars -- hard character cap on the returned text
    Returns:
        Extracted opinion text
    """
    pdf_path = os.path.join(OPINION_LOCAL_PATH, f"{row.case_number}.pdf")
    _text = get_pdf_text(pdf_path, page_limit=page_limit, max_chars=max_chars) if os.path.exists(pdf_path) else ""

    if not _text and row.opinion_text:
        # Fallback: the cached column was written by the scraper at the 5-page
        # default, so it is materially shorter than a fresh read of the PDF.
        logger.warning(
            "No local PDF for %s; falling back to the cached opinion_text column "
            "(%d characters, scraped at the 5-page default).",
            row.case_number, len(row.opinion_text)
        )
        _text = row.opinion_text

    return _text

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
        opinion_txt = opinion_text(row)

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
