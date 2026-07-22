"""US-location detection for scoring and notification eligibility.

Job locations are free text from many boards ("Los Angeles, USA",
"Shanghai, China", "San Francisco, CA", "Remote - USA", multi-office
"Los Angeles, USA; Sydney, Australia"). We only need a coarse, high-precision
"could this be a US-based role?" signal to decide whether to spend scoring
budget on it, and whether to include it in Discord notifications.

Rules:
- We parse locations per-office (split by ';' and '/').
- ANY listed office in the US -> US-eligible (multi-office posts with a US
  option count as US; you could take the US office).
- Each office is checked for US signals (bounded US tokens, exact state/abbrev
  matches, bounded city hints) and foreign markers.
- A foreign marker (e.g. "canada", "united kingdom") in an office overrides
  city hints for that office.
- Note: A bare "Vancouver, CA" is matched as California due to the exact "CA"
  abbreviation match (a known limitation without more data).
- Present but no US signal -> not US.
- Empty / unknown -> US (fail open: never silently drop a possibly-US role).
"""
import re

US_STATES = frozenset({
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming",
})

# Two-letter USPS abbreviations (matched only as a standalone comma/slash
# segment, e.g. "San Francisco, CA"). "CA" collides with Canada; an explicit
# "canada" in the string is guarded below, but a bare "City, CA" is read as
# California (the corpus has no bare-CA Canadian entries). A rare false positive
# costs a scoring call, but a false negative can suppress a notification (though
# the job remains visible in the dashboard).
US_ABBREVS = frozenset({
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id",
    "il", "in", "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms",
    "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok",
    "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv",
    "wi", "wy", "dc",
})

# Major US metros that appear in this corpus without a state/USA suffix.
US_CITY_HINTS = frozenset({
    "san francisco", "new york", "seattle", "bay area", "los angeles",
    "mountain view", "sunnyvale", "austin", "boston", "chicago", "denver",
    "atlanta", "mercer island", "palo alto", "redwood city", "san jose",
    "san mateo", "cupertino", "washington dc",
})

FOREIGN_MARKERS = frozenset({
    "canada", "canadian", "australia", "china", "singapore", "united kingdom",
    "germany", "switzerland", "greece", "france", "japan", "india", "netherlands",
    "ireland", "mexico", "brazil", "spain", "italy", "sweden", "poland", "costa rica",
})


def _office_is_us(office: str) -> bool:
    nodot = office.replace(".", "")
    if re.search(r"\bunited states\b", nodot) or re.search(r"\b(usa|us)\b", nodot):
        return True
    
    # Word-bounded so a marker inside a US place name does NOT false-match:
    # "india" must not fire on "Indianapolis", nor "china" on "Chinatown".
    if any(re.search(rf"\b{re.escape(marker)}\b", office) for marker in FOREIGN_MARKERS):
        return False
        
    segs = [s.strip() for s in office.split(",")]
    if any(s in US_STATES or s in US_ABBREVS for s in segs):
        return True
        
    if any(re.search(rf"\b{re.escape(st)}\b", office) for st in US_STATES):
        return True
        
    if any(re.search(rf"\b{re.escape(city)}\b", office) for city in US_CITY_HINTS):
        return True
        
    return False


def is_us_location(loc: str | None) -> bool:
    if not loc or not loc.strip():
        return True  # unknown -> fail open
    t = loc.lower()

    offices = [o.strip() for o in re.split(r"[;/]", t)]
    offices = [o for o in offices if o]

    return any(_office_is_us(office) for office in offices)
