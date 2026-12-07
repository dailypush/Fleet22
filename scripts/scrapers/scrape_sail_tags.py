import requests
from bs4 import BeautifulSoup
import time
from tqdm import tqdm
import sys
from pathlib import Path
from typing import List, Dict, Optional, Any
from copy import copy

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.logger import setup_logger
from utils.data_loader import load_json, save_json
from utils.http_client import fetch_text
from utils.validation import SCHEMAS, validate_update
from utils.path_utils import SAILS_FILE
from scripts.scrapers.sail_registry_payload import extract_embedded_registry

# Setup logging
logger = setup_logger(__name__)

def clean_text(text: str) -> str:
    """Clean text by removing non-breaking spaces and stripping whitespace."""
    return text.replace('\u00a0', ' ').strip()

# URL of the website to scrape and headers to mimic a browser visit
URL = 'https://archive.j105.org/members/sail_tag_list.php'
LEGACY_URL = URL + '?fleet_no=&orderby=certs_cert_num'
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/58.0.3029.110 Safari/537.3'
}

def fetch_url(url: str, headers: Dict[str, str]) -> str:
    """
    Fetch content from a URL with error handling.
    
    Args:
        url: The URL to fetch
        headers: Request headers
        
    Returns:
        The response text content
        
    Raises:
        requests.RequestException: If the request fails
    """
    try:
        # Throttle requests to be polite to the server
        time.sleep(1)
        logger.info(f'Requesting {url}')
        
        return fetch_text(url, headers)
    except requests.exceptions.RequestException as e:
        logger.error(f'Request failed: {e}')
        raise

def fetch_rendered_html(url: str) -> str:
    """Wait for the public JavaScript registry to populate its data table."""
    from playwright.sync_api import TimeoutError as BrowserTimeout, sync_playwright

    logger.info("Loading JavaScript-rendered sail registry")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.on('pageerror', lambda error: logger.warning("Registry JavaScript error: %s", str(error)[:300]))
            page.on('requestfailed', lambda request: logger.warning(
                "Registry request failed: %s (%s)", request.url.split('?')[0], request.failure))
            page.on('response', lambda response: logger.warning(
                "Registry HTTP %s: %s", response.status, response.url.split('?')[0])
                if response.status >= 400 else None)
            response = page.goto(url, wait_until='domcontentloaded', timeout=60000)
            if response is None or not response.ok:
                raise ValueError("Sail registry browser navigation failed")
            try:
                page.wait_for_function(
                    """expected => {
                        const label = cell => {
                            const copy = cell.cloneNode(true);
                            copy.querySelectorAll('input, select, textarea, script, style').forEach(e => e.remove());
                            return copy.textContent.replace(/\\s+/g, ' ').trim();
                        };
                        for (const table of document.querySelectorAll('table')) {
                            const rows = Array.from(table.rows);
                            for (let i = 0; i < Math.min(rows.length, 20); i++) {
                                const headers = Array.from(rows[i].cells, label);
                                if (headers.length !== expected.length ||
                                    !expected.every(h => headers.includes(h))) continue;
                                const hull = headers.indexOf('Hull');
                                const cert = headers.indexOf('Certificate No.');
                                const populated = rows.slice(i + 1).filter(r =>
                                    r.cells.length === headers.length &&
                                    /^\\d+$/.test(r.cells[hull].textContent.trim()) &&
                                    r.cells[cert].textContent.trim());
                                const summary = document.body.innerText.match(/Showing\\s+([\\d,]+)\\s+of\\s+([\\d,]+)\\s+sail tags/i);
                                if (summary) {
                                    const total = Number(summary[2].replace(/,/g, ''));
                                    if (total > 0 && populated.length >= total) return true;
                                } else if (populated.length > 0) {
                                    return true;
                                }
                            }
                        }
                        return false;
                    }""",
                    arg=sorted(SCHEMAS['sails'][1]), timeout=60000,
                )
            except BrowserTimeout:
                logger.warning("Browser readiness condition timed out; inspecting final DOM")
            html = page.content()
            log_table_diagnostics(html, "browser")
            return html
        finally:
            browser.close()


def table_rows(table: Any) -> List[Any]:
    """Return only rows belonging to this table, not nested layout tables."""
    return [row for row in table.find_all('tr') if row.find_parent('table') is table]


def row_headers(row: Any) -> List[str]:
    headers = []
    for cell in row.find_all(['th', 'td'], recursive=False):
        label = copy(cell)
        for control in label.select('input, select, textarea, script, style'):
            control.decompose()
        headers.append(' '.join(clean_text(label.get_text()).split()))
    return headers


def is_sail_header(row: Any) -> bool:
    headers = row_headers(row)
    expected = SCHEMAS['sails'][1]
    return len(headers) == len(expected) and set(headers) == expected


def parse_html(html: str) -> Optional[Any]:
    """Locate the registration table by its schema, not its position in the page."""
    soup = BeautifulSoup(html, 'html.parser')
    for table in soup.find_all('table'):
        if any(is_sail_header(row) for row in table_rows(table)):
            return table
    return None


def extract_table_data(table: Any) -> List[Dict[str, str]]:
    """Extract rows following the registration header, keeping column order."""
    rows = table_rows(table)
    for index, row in enumerate(rows):
        if is_sail_header(row):
            headers = row_headers(row)
            break
    else:
        return []

    data_list = []
    for row in tqdm(rows[index + 1:], desc="Processing Rows"):
        if is_sail_header(row):
            continue
        cols = row.find_all('td', recursive=False)
        if not cols:
            continue
        if row.find(['input', 'select', 'textarea']) and all(
            not clean_text(col.get_text()) or col.find(['input', 'select', 'textarea'])
            for col in cols
        ):
            continue  # Dedicated filter-controls row, not a sail record.
        if len(cols) != len(headers):
            raise ValueError("Unexpected sail registration row width; keeping the previous snapshot")
        data_list.append(dict(zip(headers, (clean_text(col.get_text()) for col in cols))))
    return data_list

def log_table_diagnostics(html: str, source: str) -> None:
    """Log structural information, not individual purchaser records."""
    soup = BeautifulSoup(html, 'html.parser')
    tables = soup.find_all('table')
    logger.info("%s: %d HTML characters; %d tables", source, len(html), len(tables))
    for index, table in enumerate(tables[:20]):
        rows = table_rows(table)
        header_candidates = []
        for row in rows[:5]:
            headers = row_headers(row)
            if set(headers) & SCHEMAS['sails'][1]:
                # Only emit known field labels; avoid printing personal data.
                header_candidates.append([h if h in SCHEMAS['sails'][1] else '<other>' for h in headers])
        logger.info("Table %d: %d rows; matching header candidates: %s",
                    index, len(rows), header_candidates)


def parse_and_validate(html: str, previous: Any, source: str) -> List[Dict[str, str]]:
    table = parse_html(html)
    if table is None:
        data = extract_embedded_registry(html, previous)
        if not data:
            log_table_diagnostics(html, source)
            raise ValueError("Sail registration table or verified embedded registry not found")
    else:
        data = extract_table_data(table)
    validate_update(data, previous, 'sails')
    # A rendered registry can report its exact total; do not accept a filtered or partial DOM.
    import re
    summary = re.search(r'Showing\s+([\d,]+)\s+of\s+([\d,]+)\s+sail tags',
                        BeautifulSoup(html, 'html.parser').get_text(' ', strip=True), re.I)
    if summary and len(data) != int(summary.group(2).replace(',', '')):
        raise ValueError("Sail record count does not match the registry total")
    return data


def main():
    """Main execution function."""
    logger.info("Starting sail tags scraper")
    
    try:
        previous = load_json(SAILS_FILE) if SAILS_FILE.exists() else None
        errors = []
        for label, fetch in (
            ('current HTTP page', lambda: fetch_url(URL, HEADERS)),
            ('legacy all-fleets HTML view', lambda: fetch_url(LEGACY_URL, HEADERS)),
            ('rendered browser page', lambda: fetch_rendered_html(URL)),
        ):
            try:
                data = parse_and_validate(fetch(), previous, label)
            except Exception as error:
                errors.append(f"{label}: {error}")
                logger.warning("Sail source failed (%s): %s", label, error)
                continue
            save_json(data, SAILS_FILE)
            logger.info("Successfully scraped %d sail tag records from %s", len(data), label)
            return
        raise ValueError("All sail sources failed; keeping the previous snapshot: " + "; ".join(errors))

    except Exception as e:
        logger.error(f"Script failed: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
