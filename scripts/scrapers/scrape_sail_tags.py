import requests
from bs4 import BeautifulSoup
import time
from tqdm import tqdm
import sys
from pathlib import Path
from typing import List, Dict, Optional, Any

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.logger import setup_logger
from utils.data_loader import load_json, save_json
from utils.http_client import fetch_text
from utils.validation import SCHEMAS, validate_update
from utils.path_utils import SAILS_FILE

# Setup logging
logger = setup_logger(__name__)

def clean_text(text: str) -> str:
    """Clean text by removing non-breaking spaces and stripping whitespace."""
    return text.replace('\u00a0', ' ').strip()

# URL of the website to scrape and headers to mimic a browser visit
URL = 'https://archive.j105.org/members/sail_tag_list.php'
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

def table_rows(table: Any) -> List[Any]:
    """Return only rows belonging to this table, not nested layout tables."""
    return [row for row in table.find_all('tr') if row.find_parent('table') is table]


def row_headers(row: Any) -> List[str]:
    return [clean_text(cell.get_text()) for cell in row.find_all(['th', 'td'], recursive=False)]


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
        if len(cols) != len(headers):
            raise ValueError("Unexpected sail registration row width; keeping the previous snapshot")
        data_list.append(dict(zip(headers, (clean_text(col.get_text()) for col in cols))))
    return data_list

def main():
    """Main execution function."""
    logger.info("Starting sail tags scraper")
    
    try:
        html_content = fetch_url(URL, HEADERS)
        table = parse_html(html_content)
        
        if table:
            data = extract_table_data(table)
            if data:
                previous = load_json(SAILS_FILE) if SAILS_FILE.exists() else None
                validate_update(data, previous, 'sails')
                save_json(data, SAILS_FILE)
                logger.info(f"Successfully scraped {len(data)} sail tag records")
            else:
                raise ValueError("No sail records extracted; keeping the previous snapshot")
        else:
            raise ValueError("Sail table not found; keeping the previous snapshot")
            
    except Exception as e:
        logger.error(f"Script failed: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
