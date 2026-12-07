"""Read a full embedded JSON sail registry without executing page JavaScript.

An unfamiliar compact schema is accepted only when certificate numbers and the
other fields independently match the existing validated historical snapshot.
"""
import json
import logging
import re
from collections import Counter
from html import unescape

from bs4 import BeautifulSoup
from utils.validation import SCHEMAS, validate_update

logger = logging.getLogger(__name__)
FIELDS = SCHEMAS['sails'][1]
CERT = 'Certificate No.'
ALIASES = {
    'Hull': {'hull', 'hullnumber', 'certshull', 'h'},
    'Purchaser': {'purchaser', 'owner', 'ownername', 'name', 'certsowner', 'p'},
    CERT: {'certificateno', 'certificatenumber', 'certificate', 'cert', 'certnum', 'certscertnum', 'c'},
    'Sailmaker': {'sailmaker', 'maker', 'certssailmaker', 'm'},
    'Delivery Date': {'deliverydate', 'delivdate', 'date', 'certsdelivdate', 'd'},
    'Sail Type': {'sailtype', 'type', 'certssailtype', 't'},
    'Fleet': {'fleet', 'fleetno', 'fleetnumber', 'certsfleet', 'f'},
    'Notes': {'notes', 'note', 'comments', 'certsnotes', 'n'},
}


def scalar(value):
    if value is None:
        return ''
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return unescape(str(value)).replace('\u00a0', ' ').strip()
    return None


def normalized_key(key):
    return re.sub(r'[^a-z0-9]', '', str(key).lower())


def candidate_arrays(html, minimum):
    """Decode JSON array literals from scripts, including assignments or nested objects."""
    decoder = json.JSONDecoder()
    soup = BeautifulSoup(html, 'html.parser')
    scripts = soup.find_all('script')
    logger.info("Registry scripts: %d; largest inline script lengths: %s",
                len(scripts), sorted((len(s.string or s.get_text()) for s in scripts), reverse=True)[:5])
    for script in scripts:
        body = script.string or script.get_text()
        if not body or len(body) < minimum * 10:
            continue
        end = 0
        for match in re.finditer(r'\[\s*(?=[{\[])', body):
            if match.start() < end:
                continue
            try:
                value, end = decoder.raw_decode(body, match.start())
            except ValueError:
                continue
            if isinstance(value, list) and len(value) >= minimum:
                yield value


def row_mapping(rows, previous):
    first = rows[0]
    if isinstance(first, dict):
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("Mixed embedded row types")
        keys = set(first)
        for row in rows:
            keys.intersection_update(row)
        keys = sorted(keys)
        get = lambda row, key: row[key]
    elif isinstance(first, list):
        if not all(isinstance(row, list) for row in rows):
            raise ValueError("Mixed embedded row types")
        keys = list(range(min(map(len, rows))))
        get = lambda row, key: row[key]
    else:
        raise ValueError("Embedded data is not a row array")
    logger.info("Embedded candidate: %d rows, %d common fields, %s layout",
                len(rows), len(keys), type(first).__name__)
    if len(keys) < len(FIELDS):
        raise ValueError("Too few embedded fields")
    if FIELDS.issubset(keys):
        mapping = {field: field for field in FIELDS}
        return mapping, get
    if not previous:
        raise ValueError("Cannot verify an unfamiliar schema without a previous snapshot")

    # Reused certificates are deliberately excluded from schema calibration.
    old_counts = Counter(scalar(row[CERT]) for row in previous)
    old = {scalar(row[CERT]): row for row in previous
           if scalar(row[CERT]) and old_counts[scalar(row[CERT])] == 1}
    if len(old) < 10:
        raise ValueError("Too few distinct historical certificates to verify the schema")
    scores = {key: sum(scalar(get(row, key)) in old for row in rows) for key in keys}
    cert_key = max(keys, key=scores.get)
    if scores[cert_key] < len(old) * .8 or sum(v == scores[cert_key] for v in scores.values()) != 1:
        raise ValueError("Embedded certificate column cannot be verified")
    new_counts = Counter(scalar(get(row, cert_key)) for row in rows)
    pairs = [(row, old[cert]) for row in rows
             if (cert := scalar(get(row, cert_key))) in old and new_counts[cert] == 1]
    if len(pairs) < len(old) * .8:
        raise ValueError("Insufficient unambiguous historical certificate matches")

    mapping = {CERT: cert_key}
    for field in sorted(FIELDS - {CERT}):
        eligible = []
        for key in keys:
            if key == cert_key:
                continue
            matches = sum(scalar(get(row, key)) == scalar(oldrow[field]) for row, oldrow in pairs)
            populated = [(row, oldrow) for row, oldrow in pairs if scalar(oldrow[field])]
            nonempty_matches = sum(scalar(get(row, key)) == scalar(oldrow[field])
                                   for row, oldrow in populated)
            if matches >= len(pairs) * .9 and (
                    not populated or nonempty_matches >= len(populated) * .8):
                eligible.append(key)
        named = [key for key in eligible if normalized_key(key) in ALIASES[field]]
        if len(named) == 1:
            mapping[field] = named[0]
        elif len(eligible) == 1:
            mapping[field] = eligible[0]
        else:
            raise ValueError(f"Cannot unambiguously verify embedded field: {field}")
    if len(set(mapping.values())) != len(FIELDS):
        raise ValueError("Embedded fields do not map one-to-one")
    logger.info("Verified embedded field mapping using %d historical certificates", len(pairs))
    return mapping, get


def extract_embedded_registry(html, previous):
    minimum = max(1, int(len(previous or []) * .8))
    for rows in candidate_arrays(html, minimum):
        try:
            mapping, get = row_mapping(rows, previous)
            data = [{field: scalar(get(row, key)) for field, key in mapping.items()} for row in rows]
            validate_update(data, previous, 'sails')
            # A recognized source must retain at least 80% of existing certificate identities,
            # independently of the existing record count and hull coverage checks.
            if previous:
                old = {scalar(row[CERT]) for row in previous}
                new = {row[CERT] for row in data}
                if len(old & new) < len(old) * .8:
                    raise ValueError("Embedded registry lost too many historical certificates")
            logger.info("Extracted %d sail registrations from embedded JSON", len(data))
            return data
        except (ValueError, TypeError, KeyError, IndexError) as error:
            logger.warning("Rejected embedded registry candidate: %s", error)
    return []
