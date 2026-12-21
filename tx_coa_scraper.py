from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from uuid import uuid4

from core import download_pdf, get_pdf_text, http, BROWSER_HEADERS, MAX_OPINION_SIZE, TRIAGE_PAGE_LIMIT
from db.models.opinion_tracking import OpinionTracking
from db.connection import opinion_tracking_repo
from util.loggerfactory import LoggerFactory
from util.settings import settings

logger = LoggerFactory.create_logger(__name__, "DEBUG")

# --- CONFIGURATION ---
BASE_URL = settings.coa_base_url
COA_LIST = [f"coa{i:02d}" for i in range(1, 15)]
LOOKBACK_DAYS = settings.coa_lookback_days


@dataclass
class CoaHealth:
    """Per-run health of the COA scrape, so a site change cannot fail silently.

    In early December 2026 txcourts rebuilt search.txcourts.gov off Telerik
    RadGrid onto plain ASP.NET GridViews, changing every table id this parser
    keyed on. The scrape returned zero opinions for eight days and said nothing
    louder than a log warning. These counters exist so the operator is told.
    """
    courts_checked: int = 0
    date_grid_found: list[str] = field(default_factory=list)
    date_grid_missing: list[str] = field(default_factory=list)
    unreachable: list[str] = field(default_factory=list)
    docket_grid_missing: list[str] = field(default_factory=list)
    dockets_processed: int = 0
    cases_inserted: int = 0

    @property
    def blind(self) -> bool:
        """True when not one court yielded a parseable date grid."""
        return self.courts_checked > 0 and not self.date_grid_found

    @property
    def degraded(self) -> bool:
        """True when any court failed, even if others came through."""
        return bool(self.date_grid_missing or self.docket_grid_missing or self.unreachable)

    def summary(self) -> str:
        return (f"COA grids {len(self.date_grid_found)}/{self.courts_checked}, "
                f"dockets {self.dockets_processed}, new cases {self.cases_inserted}")


def _find_grid(soup, name: str):
    """Locate an ASP.NET grid by control name, tolerating both site generations.

    The current site renders a plain GridView whose id ends with the control
    name. The pre-December-2026 Telerik RadGrid nested the real table one level
    down under a '_ctl00' suffix. Try the modern shape first.
    """
    for suffix in (name, name + "_ctl00"):
        table = soup.find("table", id=lambda x, s=suffix: bool(x) and x.endswith(s))
        if table:
            return table
    return None


def _data_rows(table):
    """Return the grid's own rows, excluding those of nested control tables.

    GridView rows carry no CSS class (the old RadGrid marked them rgRow /
    rgAltRow), so rows are found structurally instead. Each row nests a judges
    dropdown container table, whose rows and cells must not be mistaken for the
    grid's own.
    """
    body = table.find("tbody", recursive=False) or table
    rows = body.find_all("tr", recursive=False)
    return rows or table.find_all("tr")


async def _process_date_links(soup: BeautifulSoup, coa: str, label: str, health: "CoaHealth") -> bool:
    """Process docket dates inside the lookback window.

    Returns True when the date grid itself parsed, whether or not any of its
    dates were recent. False means the markup did not match -- a defect, not a
    quiet week.
    """
    date_table = _find_grid(soup, 'grdDocketDates')
    if not date_table:
        logger.error("(%s) Date grid not found for %s; the page markup may have changed.", label, coa)
        logger.error("(%s) Tables present: %s", label,
                     [t.get('id') for t in soup.find_all('table', id=True)])
        return False

    links = date_table.find_all('a', href=lambda x: x and "FullDate=" in x)  # type: ignore
    if not links:
        logger.warning("(%s) No navigable date links found for %s.", label, coa)
        return True

    for link in links:  # type: ignore
        date_text = link.get_text(strip=True)  # type: ignore
        if not date_text:
            continue
        if is_recent(date_text):  # type: ignore
            docket_url = urljoin(BASE_URL, link['href'])  # type: ignore
            logger.info("(%s) %s: processing docket for %s (%s)", label, coa, date_text, docket_url)
            health.dockets_processed += 1
            await process_docket_page(coa, docket_url, date_text, health)  # type: ignore
        else:
            logger.debug("(%s) Skipping %s: outside the %d-day lookback.", label, date_text, LOOKBACK_DAYS)
    return True


def is_recent(date_str: str) -> bool:
    """Checks if the date string (MM/DD/YYYY) is within the 10-day lookback window."""
    try:
        date_obj = datetime.strptime(date_str, "%m/%d/%Y")
        return datetime.now() - date_obj <= timedelta(days=LOOKBACK_DAYS)
    except ValueError:
        return False

async def scrape_coa_opinions() -> CoaHealth:
    """Iterates through all 14 COAs and processes recent releases."""
    logger.info("Starting COA scraper bot")
    health = CoaHealth()
    for coa in COA_LIST:
        health.courts_checked += 1
        index_url = f"{BASE_URL}DocketSrch.aspx?coa={coa}"
        logger.info("Checking court: %s at %s", coa.upper(), index_url)

        try:
            # Headers to mimic a real browser and avoid 403 blocks
            headers = {
                **BROWSER_HEADERS,
                'Cache-Control': 'no-cache',
                'Pragma': 'no-cache',
                'Upgrade-Insecure-Requests': '1',
                'Priority': 'u=0, i'
            }

            # First GET to retrieve the page and extract ViewState
            resp = http.get(index_url, headers=headers, timeout=20)
            logger.debug("GET response status: %s, content-type: %s", resp.status_code, resp.headers.get('content-type'))
            logger.debug("Response length: %d bytes", len(resp.text))

            # Debug: Save the raw HTML response for the index page to analyze structure and potential anti-scraping measures
            with open(f"debug_{coa}.html", "w", encoding="utf-8") as f:
                f.write(resp.text)  # Save the raw HTML for debugging

            initial_soup = BeautifulSoup(resp.text, 'html.parser')

            # Debug: Check for all input fields
            all_inputs = initial_soup.find_all('input', type='hidden')
            logger.debug("Found %d hidden inputs: %s", len(all_inputs), [inp.get('name') for inp in all_inputs])

            # Extract required ASP.NET fields - try both with attrs dict and direct search
            viewstate = initial_soup.find('input', {'name': '__VIEWSTATE'}) or initial_soup.find('input', id='__VIEWSTATE')
            eventvalidation = initial_soup.find('input', {'name': '__EVENTVALIDATION'}) or initial_soup.find('input', id='__EVENTVALIDATION')
            viewstategenerator = initial_soup.find('input', {'name': '__VIEWSTATEGENERATOR'}) or initial_soup.find('input', id='__VIEWSTATEGENERATOR')

            if not viewstate:
                logger.error("Could not find __VIEWSTATE for %s. Response may be redirecting or malformed.", coa)
                logger.debug("First 500 chars of response: %s", resp.text[:500])
                health.unreachable.append(coa)
                continue

            # The initial GET already returns the current-quarter docket dates
            # (the site's ddlQuarter defaults to the current quarter), so parse it directly.
            if await _process_date_links(initial_soup, coa, label="current quarter", health=health):
                health.date_grid_found.append(coa)
            else:
                health.date_grid_missing.append(coa)

            # If the lookback window crosses into the previous quarter, fetch that too via POST.
            now = datetime.now()
            current_q_month = ((now.month - 1) // 3) * 3 + 1
            days_into_quarter = (now - datetime(now.year, current_q_month, 1)).days
            if days_into_quarter < LOOKBACK_DAYS:
                if current_q_month == 1:
                    prev_year, prev_q_month = now.year - 1, 10
                else:
                    prev_year, prev_q_month = now.year, current_q_month - 3
                prev_q_label = f"{prev_year}-Q{(prev_q_month - 1) // 3 + 1}"
                logger.info("Lookback spans previous quarter; fetching %s via POST.", prev_q_label)

                post_data = {  # type: ignore
                    '__EVENTTARGET': '',
                    '__EVENTARGUMENT': '',
                    '__VIEWSTATE': viewstate.get('value', ''),
                    '__VIEWSTATEGENERATOR': viewstategenerator.get('value', '') if viewstategenerator else '',
                    '__EVENTVALIDATION': eventvalidation.get('value', '') if eventvalidation else '',
                    'ctl00$ContentPlaceHolder1$ddlYear': str(prev_year),
                    'ctl00$ContentPlaceHolder1$ddlQuarter': f'{prev_q_month:02d}-01-',
                    'ctl00$ContentPlaceHolder1$btnSearch': 'Refresh',
                    'ctl00_ContentPlaceHolder1_grdDocketDates_ClientState': ''
                }
                resp = http.post(index_url, data=post_data, headers=headers, timeout=20)  # type: ignore
                with open(f"debug_{coa}_post.html", "w", encoding="utf-8") as f:
                    f.write(resp.text)
                prev_soup = BeautifulSoup(resp.text, 'html.parser')
                await _process_date_links(prev_soup, coa, label=prev_q_label, health=health)

        except Exception as e:
            logger.error("Error reaching index for %s: %s", coa, e)
            health.unreachable.append(coa)

    logger.info("COA scrape complete: %s", health.summary())
    if health.blind:
        logger.error("COA scrape parsed no date grid at any of %d courts.", health.courts_checked)
    return health

async def process_docket_page(coa_id: str, url: str, release_date: str,
                              health: Optional[CoaHealth] = None):
    """Scrapes both Civil and Criminal tables for a specific date."""
    logger.info("Processing Docket: %s for %s (%s)", release_date, coa_id.upper(), url)
    try:
        # Use shared headers with page-specific overrides
        headers = {
            **BROWSER_HEADERS,
            'Cache-Control': 'no-cache',
            'Pragma': 'no-cache',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Site': 'same-origin',
            'Referer': f'{BASE_URL}DocketSrch.aspx?coa={coa_id}'
        }

        resp = http.get(url, headers=headers, timeout=20)
        soup = BeautifulSoup(resp.text, 'html.parser')

        # 'Civil Causes Decided' (grdDocket) and 'Criminal Causes Decided'
        # (grdDocket2). The sibling grdOrders1 / grdOrders2 grids on the same
        # page list orders rather than decided causes, so they are skipped.
        for grid in ('grdDocket', 'grdDocket2'):
            table = _find_grid(soup, grid)
            if not table:
                logger.error("Docket grid %s not found at %s; the markup may have changed.", grid, url)
                if health is not None:
                    health.docket_grid_missing.append(f"{coa_id} {release_date} {grid}")
                continue

            for row in _data_rows(table):
                tds = row.find_all('td', recursive=False)
                if len(tds) < 4: continue

                # --- METADATA EXTRACTION ---
                # Cell 0: Case Number and PDF Link
                case_link_tag = tds[0].find('a', href=lambda x: x and "Case.aspx" in x)  # type: ignore
                if not case_link_tag: continue
                case_num = case_link_tag.get_text(strip=True)

                if opinion_tracking_repo.exists("case_number", case_num):
                    logger.info("Case %s already exists. Skipping.", case_num)
                    continue

                # Locate PDF Link inside the nested docGrid table in Cell 0
                pdf_tag = tds[0].find('a', href=lambda x: x and "SearchMedia.aspx" in x)  # type: ignore
                if not pdf_tag: continue
                pdf_url = urljoin(BASE_URL, pdf_tag['href'])  # type: ignore

                # Cell 1: Style and Lower Court
                style_cell = tds[1]
                # Extract bolded text (Party names)
                case_name = style_cell.find('span').get_text(strip=True) if style_cell.find('span') else style_cell.get_text(strip=True)   # type: ignore

                # Lower court name is typically after the <br/>
                full_style_text = style_cell.get_text("|", strip=True)
                lower_court = full_style_text.split("|")[-1] if "|" in full_style_text else "Unknown"

                # Cell 2: Disposition (The ruling)
                disposition = tds[2].get_text(strip=True)

                # --- DOWNLOAD ---
                pdf_path = download_pdf(pdf_url, case_num)
                if not pdf_path:
                    logger.error("Failed to download PDF for case %s. URL: %s", case_num, pdf_url)
                    continue

                # Triage read: enough to classify and caption. The blog
                # stage re-reads the PDF in full.
                opinion_text = get_pdf_text(pdf_path, page_limit=TRIAGE_PAGE_LIMIT,
                                            max_chars=MAX_OPINION_SIZE)

                # --- DB INSERTION (status='pending-analysis' is picked up by classify_opinions) ---
                opinion = OpinionTracking(
                    case_number=case_num,
                    status="pending-analysis",
                    is_family_law=False,
                    headline=f"{case_name} ({coa_id.upper()})",
                    legal_issue=disposition,
                    holding="",
                    opinion_link=pdf_url,
                    processed_at=datetime.now(),
                    court=coa_id.upper(),
                    opinion_date=datetime.strptime(release_date, "%m/%d/%Y").date(),
                    case_name=case_name,
                    lower_court_name=lower_court,
                    case_key=str(uuid4()),
                    opinion_text=opinion_text
                )

                try:
                    opinion_tracking_repo.insert(opinion.model_dump(mode="json"))
                    logger.info("Scraped %s Case %s: %s",
                                "Criminal" if grid.endswith("2") else "Civil", case_num, case_name)
                    if health is not None:
                        health.cases_inserted += 1
                except Exception as e:
                    logger.error("Error inserting opinion for case %s: %s", case_num, e)

    except Exception as e:
        logger.error("Error processing docket page %s: %s", url, e)
