import os
import io
import csv
import textwrap
import json
import re
from datetime import date, datetime, timedelta
from typing import Optional, Dict, Any
from functools import lru_cache

import pytz
import requests
from flask import Flask, request, Response, jsonify
from twilio.rest import Client
from twilio.twiml.messaging_response import MessagingResponse


# ──────────────────────────────────────────────────────────────────────────────
# Configuration & Environment
# ──────────────────────────────────────────────────────────────────────────────

# Twilio (must be set in Render → Environment for both Web and Cron services)
TWILIO_ACCOUNT_SID = os.environ["TWILIO_ACCOUNT_SID"]
TWILIO_AUTH_TOKEN = os.environ["TWILIO_AUTH_TOKEN"]
# e.g. whatsapp:+16107728845  (← set this to your new business sender)
TWILIO_WHATSAPP_FROM = os.environ["TWILIO_WHATSAPP_FROM"]

# Template SIDs (Twilio Content API HX… values) — set these in env.
TWILIO_TEMPLATE_SID_WEEKLY_BASIC   = os.environ.get("TWILIO_TEMPLATE_SID_REMINDER_BASIC", "")
TWILIO_TEMPLATE_SID_WEEKLY_HOLIDAY = os.environ.get("TWILIO_TEMPLATE_SID_REMINDER_HOLIDAY", "")
TWILIO_TEMPLATE_SID_WELCOME        = os.environ.get("TWILIO_TEMPLATE_SID_WELCOME", "")

SHEET_CSV_URL   = os.getenv("SHEET_CSV_URL", "").strip()
SHEET_COL_ADDR  = os.getenv("SHEET_COL_ADDRESS", "Street Address")
SHEET_COL_PHONE = os.getenv("SHEET_COL_PHONE", "Phone Number")
SHEET_COL_ZONE  = os.getenv("SHEET_COL_ZONE", "Zone")  # optional column in your Sheet
SHEET_COL_DAY   = os.getenv("SHEET_COL_DAY", "Collection Day")  # optional column
SHEET_COL_CONS  = os.getenv("SHEET_COL_CONSENT", "Consent to Receive Messages")
SHEET_COL_TIME  = os.getenv("SHEET_COL_TIME", "Preferred Time")
CONSENT_OK = [s.strip().lower() for s in os.getenv("SHEET_CONSENT_OK", "agree,yes,true,1").split(",")]

VALID_PREFERRED_TIMES = {"5 PM", "6 PM", "7 PM", "8 PM"}
CRON_SECRET = os.getenv("CRON_SECRET", "")

def _normalize_preferred_time(raw: str) -> str | None:
    """Normalize '8pm' / '8 pm' / '8 PM' -> '8 PM'. Returns None if invalid."""
    if not raw:
        return None
    s = raw.strip().upper().replace(" ", "")  # "8PM"
    m = re.match(r"^(\d{1,2})PM$", s)
    if m:
        hour = m.group(1)
        normalized = f"{hour} PM"
        return normalized if normalized in VALID_PREFERRED_TIMES else None
    return raw if raw in VALID_PREFERRED_TIMES else None

WEEKDAY_RX = re.compile(r"\b(Monday|Tuesday|Wednesday|Thursday|Friday)\b", re.I)
HOLIDAY_RULES_JSON     = os.getenv("HOLIDAY_RULES_JSON", "").strip()
HOLIDAY_OVERRIDES_JSON = os.getenv("HOLIDAY_OVERRIDES_JSON", "").strip()
try:
    HOLIDAY_RULES = json.loads(HOLIDAY_RULES_JSON) if HOLIDAY_RULES_JSON else {}
except Exception:
    HOLIDAY_RULES = {}
try:
    HOLIDAY_OVERRIDES = json.loads(HOLIDAY_OVERRIDES_JSON) if HOLIDAY_OVERRIDES_JSON else {}
except Exception:
    HOLIDAY_OVERRIDES = {}


# Lower Merion endpoints
TOKEN_URL  = "https://www.lowermerion.org/Home/GetToken"
SEARCH_URL = "https://flex.visioninternet.com/api/FeFlexComponent/Get"
COMPONENT_GUID     = "f05e2a62-e807-4f30-b450-c2c48770ba5c"
LIST_UNIQUE_NAME   = "VHWQOE27X21B7R8"

ZONE_URLS: Dict[str, str] = {
    "Zone 1": "https://www.lowermerion.org/departments/public-works-department/refuse-and-recycling/holiday-collection/holiday-collection-zone-one",
    "Zone 2": "https://www.lowermerion.org/departments/public-works-department/refuse-and-recycling/holiday-collection/holiday-collection-zone-two",
    "Zone 3": "https://www.lowermerion.org/departments/public-works-department/refuse-and-recycling/holiday-collection/holiday-collection-zone-three",
    "Zone 4": "https://www.lowermerion.org/departments/public-works-department/refuse-and-recycling/holiday-collection/holiday-collection-zone-four",
}

# Storage
USERS_FILE = "users.json"
SNOOZES_FILE = "snoozes.json"
UNSUBSCRIBED_FILE = "unsubscribed.json"
SUBS_CACHE_FILE = "subscribers_cache.json"  # last good sheet load, used if Google is slow/down

# Public opt-in form (optional, shown in /whatsapp_webhook help text)
FORM_URL = os.environ.get("PUBLIC_SIGNUP_URL", "https://forms.gle/your-google-form-id")

# 2026 recycling: seed the FIRST "Paper" Monday (adjust to match LM 2026 PDF).
# The LM schedule is alternate-week Paper/Commingled; holiday shifts handled separately.
# Use the first Monday that is labeled "Week Beginning" under Paper in the 2026 PDF you linked.
# The Monday for Jan 5, 2026 is a reasonable default; update once you confirm the PDF’s first Paper Monday.
RECYCLE_2026_FIRST_PAPER_ISO = os.environ.get("RECYCLE_2026_FIRST_PAPER_ISO", "2026-01-05")

# ──────────────────────────────────────────────────────────────────────────────
# Utilities
# ──────────────────────────────────────────────────────────────────────────────

def get_auth_token() -> str:
    """Fetch the JWT used by LM’s component API. Handles JSON and quoted-string responses."""
    r = requests.get(TOKEN_URL, timeout=10)
    r.raise_for_status()
    try:
        data = r.json()
        tok = data.get("access_token") or data.get("token")
        if tok:
            return tok
    except ValueError:
        pass
    return r.text.strip().strip('"').strip()

def normalize_whatsapp_number(raw: Optional[str], default_cc: str = "+1") -> str:
    """Return 'whatsapp:+1xxxxxxxxxx' from assorted inputs."""
    if not raw:
        return ""
    s = re.sub(r"[^\d+]", "", raw)
    if not s:
        return ""
    if not s.startswith("+"):
        s = default_cc + s
    return f"whatsapp:{s}"

UNIT_TOKENS = r"(?:apt|apartment|unit|ste|suite|#|fl|floor|bldg|building)"
def street_number_and_name(addr: Optional[str]) -> str:
    """Extract just 'number + street name' from a full address."""
    if not addr:
        return ""
    a = addr.strip()
    if re.search(r"\bP\.?\s*O\.?\s*Box\b", a, flags=re.I):
        return a.split(",")[0].strip()
    first = a.split(",")[0]
    first = re.sub(rf"\b{UNIT_TOKENS}\b.*$", "", first, flags=re.I).strip()
    return re.sub(r"\s{2,}", " ", first)

def build_alternating_schedule(start_monday: date, weeks: int = 53) -> Dict[date, str]:
    """Alternate Paper/Commingled by week, starting with Paper on start_monday."""
    sched: Dict[date, str] = {}
    for i in range(weeks):
        d = start_monday + timedelta(weeks=i)
        sched[d] = "Paper" if i % 2 == 0 else "Commingled"
    return sched

def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())

# ──────────────────────────────────────────────────────────────────────────────
# Lower Merion lookups
# ──────────────────────────────────────────────────────────────────────────────

# Load address lookup data from CSV (generated from township Excel file)
_ADDRESS_LOOKUP_CACHE: Optional[Dict[str, Dict[str, str]]] = None
_NORMALIZED_LOOKUP_CACHE: Optional[Dict[str, Dict[str, str]]] = None

# Map both full street-type words and their abbreviations to a single canonical
# abbreviation. Keeps "136 Fairview Road" and "136 Fairview Rd" matching the
# same CSV entry while still distinguishing them from "136 Fairview Ave".
_STREET_SUFFIX_NORM = {
    "ROAD": "RD",       "RD": "RD",
    "AVENUE": "AVE",    "AVE": "AVE",    "AV": "AVE",
    "LANE": "LN",       "LN": "LN",
    "DRIVE": "DR",      "DR": "DR",
    "CIRCLE": "CIR",    "CIR": "CIR",
    "TERRACE": "TER",   "TER": "TER",    "TERR": "TER",
    "STREET": "ST",     "ST": "ST",
    "PARKWAY": "PKWY",  "PKWY": "PKWY",
    "PLACE": "PL",      "PL": "PL",
    "COURT": "CT",      "CT": "CT",
    "BOULEVARD": "BLVD","BLVD": "BLVD",
}

def _normalize_lookup_key(addr: str) -> str:
    """Uppercase, collapse spaces, and canonicalize the trailing street suffix."""
    if not addr:
        return ""
    parts = addr.strip().upper().split()
    if parts and parts[-1] in _STREET_SUFFIX_NORM:
        parts[-1] = _STREET_SUFFIX_NORM[parts[-1]]
    return " ".join(parts)

def _load_address_lookup() -> Dict[str, Dict[str, str]]:
    """Load address lookup data from CSV file into memory."""
    global _ADDRESS_LOOKUP_CACHE
    if _ADDRESS_LOOKUP_CACHE is not None:
        return _ADDRESS_LOOKUP_CACHE

    lookup = {}
    csv_path = os.path.join(os.path.dirname(__file__), "address_lookup.csv")

    if not os.path.exists(csv_path):
        print(f"Warning: {csv_path} not found. Address lookup will not work.")
        _ADDRESS_LOOKUP_CACHE = {}
        return _ADDRESS_LOOKUP_CACHE

    try:
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                addr = row['address'].strip().upper()
                lookup[addr] = {
                    'zone': row['zone'],
                    'collection_day': row['collection_day']
                }
        print(f"Loaded {len(lookup)} addresses from lookup file")
    except Exception as e:
        print(f"Error loading address lookup: {e}")
        lookup = {}

    _ADDRESS_LOOKUP_CACHE = lookup
    return _ADDRESS_LOOKUP_CACHE

def _load_normalized_address_lookup() -> Dict[str, Dict[str, str]]:
    """Suffix-normalized view of the CSV lookup, for direct keyed access."""
    global _NORMALIZED_LOOKUP_CACHE
    if _NORMALIZED_LOOKUP_CACHE is not None:
        return _NORMALIZED_LOOKUP_CACHE
    base = _load_address_lookup()
    _NORMALIZED_LOOKUP_CACHE = {_normalize_lookup_key(k): v for k, v in base.items()}
    return _NORMALIZED_LOOKUP_CACHE

def lookup_zone_by_address(address: str) -> Optional[Dict[str, str]]:
    """
    Return {'zone': 'Zone 1', 'collection_day': 'Monday'} for a given address.
    Uses local address_lookup.csv file generated from township data.

    Returns None if the address is unknown OR if multiple CSV rows match
    (e.g. "136 Fairview" with no suffix matches both "136 FAIRVIEW AVE"
    (Zone 1) and "136 FAIRVIEW RD" (Zone 3)). Ambiguous lookups must be
    resolved by the subscriber providing a fuller address — silently
    picking one would risk wrong-zone reminders.
    """
    if not address:
        return None

    base_lookup = _load_address_lookup()
    if not base_lookup:
        return None
    normalized_lookup = _load_normalized_address_lookup()

    addr_normalized = _normalize_lookup_key(street_number_and_name(address))

    # Exact match against suffix-normalized keys
    if addr_normalized in normalized_lookup:
        return normalized_lookup[addr_normalized]

    # Fuzzy fallback (for inputs that omit the suffix, e.g. "229 Ardleigh"):
    # require an EXACT match on the street-name word so "229 Ardleigh" doesn't
    # also pull in "229 Ardmore Ave". Collect every candidate that matches and
    # only return if they unanimously agree on (zone, day) — otherwise we'd
    # risk silently assigning the wrong zone.
    addr_parts = addr_normalized.split()
    if len(addr_parts) < 2:
        return None
    street_num = addr_parts[0]
    street_name_word = addr_parts[1]

    candidates: list[Dict[str, str]] = []
    for lookup_addr, data in base_lookup.items():
        if not lookup_addr.startswith(street_num + " "):
            continue
        lookup_parts = lookup_addr.split()
        if len(lookup_parts) >= 2 and lookup_parts[1] == street_name_word:
            candidates.append(data)

    if not candidates:
        return None
    first = candidates[0]
    if all(c["zone"] == first["zone"] and c["collection_day"] == first["collection_day"]
           for c in candidates):
        return first
    return None  # Ambiguous — refuse to guess

def _parse_date(txt: str, year: int) -> date | None:
    """Accept 'Monday, December 25, 2025' or 'December 25, 2025'."""
    txt = " ".join(txt.split())
    for fmt in ("%A, %B %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(txt, fmt).date()
        except ValueError:
            pass
    # remove leading weekday and try again
    m = re.sub(r"^[A-Za-z]+,\s*", "", txt)
    try:
        return datetime.strptime(m, "%B %d, %Y").date()
    except ValueError:
        return None

@lru_cache(maxsize=16)
def _scrape_zone_index(zone: str, year: int) -> list[dict]:
    """
    Load holiday collection schedule using rule-based system.
    Returns: [{'date': date, 'name': 'Christmas Day', 'weekday': 'Friday'}, ...]

    Uses the official Lower Merion Township holiday shift chart:
    - If holiday falls on Monday/Tuesday/etc., collection shifts per zone rules
    - Rules are defined in holiday_rules.py based on township chart
    """
    try:
        from holiday_rules import get_all_holidays_for_year, get_shifted_collection_day
    except ImportError:
        print("Warning: holiday_rules.py not found, returning empty holiday list")
        return []

    # Get the official holidays for this year
    holidays = get_all_holidays_for_year(year)
    if not holidays:
        print(f"Warning: No holiday data for year {year}")
        return []

    entries: list[dict] = []

    for holiday in holidays:
        holiday_date = holiday["date"]
        holiday_name = holiday["name"]

        # Use the chart rules to determine shifted collection day
        shifted_day = get_shifted_collection_day(holiday_date, zone)

        entries.append({
            "date": holiday_date,
            "name": holiday_name,
            "weekday": shifted_day
        })

    return entries

def get_next_holiday_shift(zone: str | None, ref_date: date | None = None) -> str | None:
    """
    Return 'Christmas Day: collection on Friday.' for the ISO week that contains ref_date.
    Scrapes the public Zone page. No tokens. No address lookup.
    """
    if not zone or zone not in ZONE_URLS:
        return None
    if ref_date is None:
        ref_date = datetime.now(pytz.timezone("US/Eastern")).date()

    wk_mon = ref_date - timedelta(days=ref_date.weekday())
    wk_sun = wk_mon + timedelta(days=6)

    # Build or fetch the index for this zone/year
    idx = _scrape_zone_index(zone, ref_date.year)
    # Find any entry whose date falls in the same ISO week
    for r in idx:
        if wk_mon <= r["date"] <= wk_sun:
            holiday_name = r['name']
            holiday_date = r['date']
            shifted_day = r["weekday"]

            from holiday_rules import format_holiday_label
            label = format_holiday_label(holiday_name, holiday_date)
            if shifted_day:
                return f"{label}. Pickup shifted to {shifted_day} this week."
            else:
                return f"{holiday_name} this week. Your regular pickup schedule is unchanged."

    # No holiday this week
    return None

# ──────────────────────────────────────────────────────────────────────────────
# Recycling schedule (2025 fallback + 2026 generated by seed)
# ──────────────────────────────────────────────────────────────────────────────

# If you still want the published 2025 map, keep it here (truncated example):
# RECYCLING_SCHEDULE_2025 = {date(2025,1,6):"Paper", date(2025,1,13):"Commingled", ...}

def parse_iso(d: str) -> date:
    y, m, d_ = d.split("-")
    return date(int(y), int(m), int(d_))

# Seed 2026 alternating schedule from first Paper-Monday
try:
    FIRST_PAPER_2026 = parse_iso(RECYCLE_2026_FIRST_PAPER_ISO)
except Exception:
    FIRST_PAPER_2026 = date(2026, 1, 5)  # safe default; adjust if LM PDF differs

RECYCLING_SCHEDULE: Dict[date, str] = {
    # **Optionally** include 2025 fallback here if you want two-year horizon.
    # **Else** rely on 2026 generator + future-year extension via the same pattern.
    **build_alternating_schedule(FIRST_PAPER_2026, weeks=53),
}

def get_recycling_type_for_date(d: date) -> str:
    """Return 'Paper' or 'Commingled' for the Monday of the week containing date d."""
    monday = monday_of(d)
    return RECYCLING_SCHEDULE.get(monday, "Paper")  # default to Paper if missing

# ──────────────────────────────────────────────────────────────────────────────
# Messaging helpers
# ──────────────────────────────────────────────────────────────────────────────

_twilio_client = None
def twilio_client() -> Client:
    global _twilio_client
    if _twilio_client is None:
        _twilio_client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
    return _twilio_client

def send_whatsapp_template(to: str, template_sid: str, variables: Optional[Dict[str, Any]] = None):
    """Send a WhatsApp *template* via Twilio Content API."""
    if not template_sid:
        raise RuntimeError("Template SID not configured in environment.")
    payload = {
        "from_": TWILIO_WHATSAPP_FROM,
        "to": to,
        "content_sid": template_sid,
        "content_variables": json.dumps(variables or {}),
    }
    return twilio_client().messages.create(**payload)

# ──────────────────────────────────────────────────────────────────────────────
# Persistence
# ──────────────────────────────────────────────────────────────────────────────

def load_users() -> list[dict]:
    if os.path.exists(USERS_FILE):
        with open(USERS_FILE, "r") as f:
            try:
                return json.load(f)
            except Exception:
                return []
    return []

def save_users(users: list[dict]) -> None:
    with open(USERS_FILE, "w") as f:
        json.dump(users, f, indent=2)

USERS: list[dict] = load_users()


def load_snoozes() -> list[dict]:
    """Load pending snooze requests from disk."""
    if os.path.exists(SNOOZES_FILE):
        with open(SNOOZES_FILE, "r") as f:
            try:
                return json.load(f)
            except Exception:
                return []
    return []


def save_snoozes(snoozes: list[dict]) -> None:
    """Persist snooze requests to disk."""
    with open(SNOOZES_FILE, "w") as f:
        json.dump(snoozes, f, indent=2)


def load_unsubscribed() -> set[str]:
    """Load unsubscribed phone numbers (whatsapp:+1...) from disk."""
    if os.path.exists(UNSUBSCRIBED_FILE):
        with open(UNSUBSCRIBED_FILE, "r") as f:
            try:
                return {p.lower() for p in json.load(f)}
            except Exception:
                return set()
    return set()


def save_unsubscribed(phones: set[str]) -> None:
    """Persist unsubscribed phone numbers to disk."""
    with open(UNSUBSCRIBED_FILE, "w") as f:
        json.dump(sorted(phones), f, indent=2)


# ──────────────────────────────────────────────────────────────────────────────
# CSV loader and 'where to get subscribers' helper
# ──────────────────────────────────────────────────────────────────────────────
def load_users_from_sheet(csv_url: str, timeout: float = 15) -> list[dict]:
    if not csv_url:
        return []
    resp = requests.get(csv_url, timeout=timeout)
    resp.raise_for_status()
    rdr = csv.DictReader(io.StringIO(resp.text))
    users = []
    for row in rdr:
        addr    = (row.get(SHEET_COL_ADDR, "")  or "").strip()
        phone   = (row.get(SHEET_COL_PHONE, "") or "").strip()
        consent = (row.get(SHEET_COL_CONS, "")  or "").strip().lower()
        zone_in = (row.get(SHEET_COL_ZONE, "")  or "").strip().title()  # "Zone 3" or ""
        day_in  = (row.get(SHEET_COL_DAY, "")   or "").strip().title()  # "Monday" or ""
        time_in = (row.get(SHEET_COL_TIME, "")  or "").strip()         # "5 PM" or "8pm"

        if not addr or not phone:
            continue
        # accept blank consent or any value containing an allowed token
        if consent and not any(tok in consent for tok in CONSENT_OK):
            continue

        # normalize "Zone X" and collection day from sheet
        zone = zone_in if zone_in in {"Zone 1","Zone 2","Zone 3","Zone 4"} else None
        collection_day = day_in if day_in in {"Monday","Tuesday","Wednesday","Thursday","Friday"} else None
        # normalize preferred time: "8pm" -> "8 PM", "5 PM" -> "5 PM"
        preferred_time = _normalize_preferred_time(time_in)

        # Fill in missing zone/collection_day from address lookup
        if not zone or not collection_day:
            try:
                lookup_result = lookup_zone_by_address(addr)
                if lookup_result:
                    if not zone:
                        zone = lookup_result.get("zone")
                    if not collection_day:
                        collection_day = lookup_result.get("collection_day")
            except Exception as e:
                print(f"Zone lookup failed for {addr}: {e}")

        user_dict = {
            "phone": normalize_whatsapp_number(phone),
            "street_address": addr,
            "street_label": street_number_and_name(addr),
        }
        if zone:
            user_dict["zone"] = zone
        if collection_day:
            user_dict["collection_day"] = collection_day
        if preferred_time:
            user_dict["preferred_time"] = preferred_time

        users.append(user_dict)
    return users

def load_subs_cache() -> list[dict]:
    """Load the last subscriber list successfully read from the sheet."""
    if os.path.exists(SUBS_CACHE_FILE):
        with open(SUBS_CACHE_FILE, "r") as f:
            try:
                return json.load(f)
            except Exception:
                return []
    return []


def save_subs_cache(subs: list[dict]) -> None:
    """Persist the subscriber list (write-then-rename so the other worker never reads half a file)."""
    tmp = SUBS_CACHE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(subs, f, indent=2)
    os.replace(tmp, SUBS_CACHE_FILE)


def current_subscribers(timeout: float = 6, attempts: int = 2) -> tuple[list[dict], str]:
    """Return (subscribers, source) from the Sheet if configured.
    Retries the sheet download; if Google is slow or down, falls back to the last good
    copy ('cache'), then to in-memory USERS ('memory').
    Filters out phones that have replied STOP (tracked in unsubscribed.json).
    """
    blocked = load_unsubscribed()

    def _not_blocked(u: dict) -> bool:
        p = (u.get("phone") or u.get("phone_number") or "").lower()
        return p not in blocked

    if SHEET_CSV_URL:
        for attempt in range(1, attempts + 1):
            try:
                subs = load_users_from_sheet(SHEET_CSV_URL, timeout=timeout)
                if subs:
                    try:
                        save_subs_cache(subs)
                    except Exception as e:
                        print(f"save_subs_cache error: {e}")
                    return [u for u in subs if _not_blocked(u)], "sheet"
                print(f"⚠️ SHEET_CSV_URL returned no subscribers (attempt {attempt}/{attempts})")
            except Exception as e:
                print(f"⚠️ Failed to load SHEET_CSV_URL (attempt {attempt}/{attempts}): {e}")
        cached = load_subs_cache()
        if cached:
            print(f"⚠️ Using cached subscriber list ({len(cached)} subs)")
            return [u for u in cached if _not_blocked(u)], "cache"
    # fallback: in-memory (from / webhook)
    return [u for u in (USERS or []) if _not_blocked(u)], "memory"

# ──────────────────────────────────────────────────────────────────────────────
# holiday helpers 
# ──────────────────────────────────────────────────────────────────────────────
def holiday_note_from_overrides(zone: str | None, d: date) -> Optional[str]:
    if not zone:
        return None
    return (HOLIDAY_OVERRIDES.get(d.isoformat(), {}) or {}).get(zone)

def us_holiday_in_week(d: date) -> Optional[str]:
    wk_mon = d - timedelta(days=d.weekday())
    wk_sun = wk_mon + timedelta(days=6)
    y = wk_mon.year
    def in_week(m, dd):
        t = date(y, m, dd)
        return wk_mon <= t <= wk_sun
    # fixed
    if in_week(1,1):   return "New Year's Day"
    if in_week(6,19):  return "Juneteenth"
    if in_week(7,4):   return "Independence Day"
    if in_week(11,11): return "Veterans Day"
    if in_week(12,25): return "Christmas Day"
    # floating
    import calendar
    def nth_weekday(month, weekday, n):
        days = [dt for dt in calendar.Calendar().itermonthdates(y, month) if dt.month==month and dt.weekday()==weekday]
        return days[n-1]
    def last_weekday(month, weekday):
        days = [dt for dt in calendar.Calendar().itermonthdates(y, month) if dt.month==month and dt.weekday()==weekday]
        return days[-1]
    if wk_mon <= nth_weekday(1,0,3)  <= wk_sun: return "Martin Luther King Jr. Day"
    if wk_mon <= nth_weekday(2,0,3)  <= wk_sun: return "Presidents Day"
    if wk_mon <= last_weekday(5,0)   <= wk_sun: return "Memorial Day"
    if wk_mon <= nth_weekday(9,0,1)  <= wk_sun: return "Labor Day"
    if wk_mon <= nth_weekday(10,0,2) <= wk_sun: return "Columbus/Indigenous Peoples Day"
    # Thanksgiving: 4th Thu of Nov
    if wk_mon <= nth_weekday(11,3,4) <= wk_sun: return "Thanksgiving Day"
    return None

def get_holiday_date_in_week(d: date) -> Optional[tuple[str, date]]:
    """Return (holiday_name, observed_holiday_date) for the week containing d, or None.

    Fixed-date holidays falling on Saturday/Sunday are returned at their OBSERVED
    weekday (Sat → Fri, Sun → Mon) so the chart's weekday shift rules apply
    correctly. Lower Merion's refuse division follows federal observance.
    """
    wk_mon = d - timedelta(days=d.weekday())
    wk_sun = wk_mon + timedelta(days=6)
    y = wk_mon.year
    from holiday_rules import observed_date as _obs
    def in_week(m, dd):
        t = _obs(date(y, m, dd))
        return (wk_mon <= t <= wk_sun, t)
    # fixed
    is_in, dt = in_week(1,1)
    if is_in: return ("New Year's Day", dt)
    is_in, dt = in_week(6,19)
    if is_in: return ("Juneteenth", dt)
    is_in, dt = in_week(7,4)
    if is_in: return ("Independence Day", dt)
    is_in, dt = in_week(11,11)
    if is_in: return ("Veterans Day", dt)
    is_in, dt = in_week(12,25)
    if is_in: return ("Christmas Day", dt)
    # floating
    import calendar
    def nth_weekday(month, weekday, n):
        days = [dt for dt in calendar.Calendar().itermonthdates(y, month) if dt.month==month and dt.weekday()==weekday]
        return days[n-1]
    def last_weekday(month, weekday):
        days = [dt for dt in calendar.Calendar().itermonthdates(y, month) if dt.month==month and dt.weekday()==weekday]
        return days[-1]

    mlk = nth_weekday(1,0,3)
    if wk_mon <= mlk <= wk_sun: return ("Martin Luther King Jr. Day", mlk)
    pres = nth_weekday(2,0,3)
    if wk_mon <= pres <= wk_sun: return ("Presidents Day", pres)
    mem = last_weekday(5,0)
    if wk_mon <= mem <= wk_sun: return ("Memorial Day", mem)
    labor = nth_weekday(9,0,1)
    if wk_mon <= labor <= wk_sun: return ("Labor Day", labor)
    columbus = nth_weekday(10,0,2)
    if wk_mon <= columbus <= wk_sun: return ("Columbus/Indigenous Peoples Day", columbus)
    thanks = nth_weekday(11,3,4)
    if wk_mon <= thanks <= wk_sun: return ("Thanksgiving Day", thanks)
    return None

def holiday_note_from_rules(zone: str | None, d: date) -> Optional[str]:
    if not zone:
        return None
    holiday_info = get_holiday_date_in_week(d)
    if not holiday_info:
        return None
    name, holiday_date = holiday_info
    wd = (HOLIDAY_RULES.get(zone, {}) or {}).get(name)  # e.g., "Friday"
    if wd:
        from holiday_rules import format_holiday_label
        return f"{format_holiday_label(name, holiday_date)}. Pickup shifted to {wd} this week."
    else:
        return f"{name} this week. Your regular pickup schedule is unchanged."

def get_actual_collection_day_for_week(normal_collection_day: str, zone: str, ref_date: date) -> tuple[str, str | None]:
    """
    Determine the actual collection day for the week containing ref_date.

    Args:
        normal_collection_day: User's normal collection day (e.g., "Thursday")
        zone: User's zone (e.g., "Zone 3")
        ref_date: Date to check (usually tomorrow)

    Returns:
        Tuple of (actual_collection_day, holiday_note)
        - actual_collection_day: "Thursday" or "Wednesday" (if shifted)
        - holiday_note: Holiday message if shift occurred, None otherwise

    Example:
        - Zone 3, normal collection Thursday, holiday on Thursday
        - Chart says Thursday → Wednesday for Zone 3
        - Returns ("Wednesday", "Christmas Day on Thursday. Pickup shifted to Wednesday this week.")
    """
    if not zone or not normal_collection_day:
        return (normal_collection_day, None)

    # Check if there's a holiday in this week
    holiday_info = get_holiday_date_in_week(ref_date)
    if not holiday_info:
        # No holiday this week, use normal day
        return (normal_collection_day, None)

    holiday_name, holiday_date = holiday_info
    holiday_weekday = holiday_date.strftime("%A")  # e.g., "Thursday"

    # Try to get the note using the primary method first (more accurate)
    try:
        holiday_note = get_next_holiday_shift(zone, ref_date=ref_date)
    except Exception as e:
        print(f"get_next_holiday_shift error for {zone}:", e)
        # Fallback to rules-based method
        holiday_note = holiday_note_from_rules(zone, ref_date)

    # Check if the holiday falls on a weekday and get shifted day from chart
    from holiday_rules import HOLIDAY_SHIFT_RULES
    zone_rules = HOLIDAY_SHIFT_RULES.get(zone, {})
    shifted_day = zone_rules.get(holiday_weekday)  # e.g., "Wednesday"

    if not shifted_day:
        # Holiday falls on weekend or no shift rule - no change
        return (normal_collection_day, None)

    # The chart's shifted_day is the actual collection day for this zone in
    # weeks containing a holiday on `holiday_weekday`. If it differs from the
    # user's normal day, their collection IS shifted — even when the holiday
    # isn't on their normal pickup day. Example: Zone 3 normal Thursday with
    # Juneteenth on Friday → chart says collection happens Wednesday → shift.
    if shifted_day != normal_collection_day:
        # If we couldn't get a shift-aware note above (scrape failed and
        # HOLIDAY_RULES_JSON isn't populated), build one from the chart so
        # the message accurately reflects the actual shift.
        if not holiday_note or "unchanged" in holiday_note:
            from holiday_rules import format_holiday_label
            holiday_note = (
                f"{format_holiday_label(holiday_name, holiday_date)}. "
                f"Pickup shifted to {shifted_day} this week."
            )
        return (shifted_day, holiday_note)
    else:
        # Chart's day equals user's normal day — no actual shift for this zone.
        return (
            normal_collection_day,
            f"{holiday_name} this week. Your regular pickup schedule is unchanged.",
        )


# ──────────────────────────────────────────────────────────────────────────────
# Interactive messaging helpers
# ──────────────────────────────────────────────────────────────────────────────

def parse_message_intent(message: str) -> str:
    """
    Parse incoming message to detect user intent.

    Returns: "snooze", "pickup", "recycling", "help", or "unknown"
    """
    msg = message.lower().strip()

    # Snooze / remind-later keywords (checked first so "remind me later" doesn't match pickup)
    if any(phrase in msg for phrase in ["remind me later", "remind me in the morning",
                                        "remind later", "snooze", "remind me tomorrow",
                                        "remind me", "remind"]):
        return "snooze"

    # Recycling keywords (before pickup so "recycling day?" answers with the recycling type)
    if any(word in msg for word in ["recycling", "recycle", "paper", "commingled"]):
        return "recycling"

    # Pickup/collection keywords. Checked before help: almost every question ends in "?",
    # so "?" must never count as a help request.
    if any(word in msg for word in ["pickup", "pick up", "pick-up", "collect", "trash",
                                    "garbage", "bin", "when", "day", "schedule"]):
        return "pickup"

    # Help keywords
    if any(word in msg for word in ["help", "commands", "command"]):
        return "help"

    return "unknown"

def get_next_pickup_info(zone: str, collection_day: str, today: date) -> str:
    """
    Get next pickup day info (with date) and holiday awareness.

    Returns formatted messages like:
    - "Pickup: today (Thursday, May 1)"
    - "Pickup: tomorrow (Thursday, May 1)"
    - "Pickup: Thursday, May 7"
    - "Pickup: Wednesday, Dec 24 - Christmas Day shift"
    """
    for i in range(7):
        check_date = today + timedelta(days=i)
        check_weekday = check_date.strftime("%A")

        actual_day, holiday_note = get_actual_collection_day_for_week(
            collection_day, zone, check_date
        )

        if check_weekday != actual_day:
            continue

        date_str = f"{check_date.strftime('%A, %B')} {check_date.day}"

        if i == 0:
            base = f"Pickup: today ({date_str})"
        elif i == 1:
            base = f"Pickup: tomorrow ({date_str})"
        else:
            base = f"Pickup: {date_str}"

        if holiday_note:
            # Matches both "Christmas Day on Thursday." and the federal-observance
            # form "Christmas Day (observed Friday)." so the shift suffix survives.
            m = re.match(r"(.*?)(?: on \w+| \(observed \w+\))\.", holiday_note)
            if m:
                return f"{base} - {m.group(1)} shift"

        return base

    # Fallback if no pickup found in the 7-day window
    return f"Pickup: {collection_day}"

def get_recycling_info(today: date) -> str:
    """
    Get recycling type for current week.

    Returns formatted message like: "Recycling: Paper this week"
    """
    try:
        recycling_type = get_recycling_type_for_date(today)
        return f"Recycling: {recycling_type} this week"
    except Exception as e:
        print(f"Error getting recycling type: {e}")
        return "Recycling: Check your local schedule"

def get_help_message() -> str:
    """Return help message with available commands."""
    return (
        "Ask me questions like:\n"
        "• When is pickup? / When is collection? / Trash day?\n"
        "• What is recycling? / Recycling this week?\n"
        "• Remind me later / Remind me in the morning"
    )


# ──────────────────────────────────────────────────────────────────────────────
# Flask app & routes
# ──────────────────────────────────────────────────────────────────────────────

app = Flask(__name__)

@app.route("/", methods=["GET", "HEAD", "POST"])
def webhook():
    """
    Health check (GET/HEAD) or Google Form webhook (POST).
    POST: { street_address, phone_number, consent, zone?, collection_day? }
    Upsert subscriber; save zone/collection_day if provided; lookup if missing; send WELCOME only on first subscribe.
    """
    # Health check for GET/HEAD requests
    if request.method in ["GET", "HEAD"]:
        return jsonify({"status": "ok", "service": "trash-reminder-bot"}), 200

    # Webhook handler for POST requests
    try:
        data = request.get_json(force=True) or {}
    except Exception:
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400

    # 1) pull fields
    raw_phone = (data.get("phone_number") or data.get("phone") or "").strip()
    address   = (data.get("street_address") or data.get("address") or "").strip()
    consent   = (data.get("consent") or "").strip().lower()
    zone_in   = (data.get("zone") or "").title()  # e.g., "Zone 3" (may be "")
    day_in    = (data.get("collection_day") or "").title()  # e.g., "Monday" (may be "")

    if not raw_phone or not address:
        return jsonify({"status": "error", "message": "Missing phone or address"}), 400
    if "agree" not in consent:
        return jsonify({"status": "error", "message": "Consent not granted"}), 400

    # 2) normalize + derive
    phone        = normalize_whatsapp_number(raw_phone)       # -> 'whatsapp:+1…'
    if not phone:
        return jsonify({"status": "error", "message": "Invalid phone"}), 400
    street_label = street_number_and_name(address)

    # 3) normalize/validate zone and collection_day
    zone = zone_in if zone_in in {"Zone 1","Zone 2","Zone 3","Zone 4"} else None
    collection_day = day_in if day_in in {"Monday","Tuesday","Wednesday","Thursday","Friday"} else None

    # 3b) If zone or collection_day missing, try lookup
    if not zone or not collection_day:
        try:
            lookup_result = lookup_zone_by_address(address)
            if lookup_result:
                if not zone:
                    zone = lookup_result.get("zone")
                if not collection_day:
                    collection_day = lookup_result.get("collection_day")
        except Exception as e:
            print(f"⚠️ Zone lookup failed for {address}: {e}")

    # 4) clear any prior unsubscribe (re-signup re-enables reminders)
    try:
        blocked = load_unsubscribed()
        if phone.lower() in blocked:
            blocked.discard(phone.lower())
            save_unsubscribed(blocked)
            print(f"Removed {phone} from unsubscribed blocklist (re-signup)")
    except Exception as e:
        print(f"unsubscribe-clear error: {e}")

    # 5) upsert by phone (avoid duplicates)
    existing = next((u for u in USERS
                     if (u.get("phone") == phone or u.get("phone_number") == phone)), None)
    is_new = existing is None

    if existing:
        existing["phone"] = phone
        existing["street_address"] = address
        existing["street_label"] = street_label
        if zone:
            existing["zone"] = zone
        if collection_day:
            existing["collection_day"] = collection_day
    else:
        rec = {"phone": phone, "street_address": address, "street_label": street_label}
        if zone:
            rec["zone"] = zone
        if collection_day:
            rec["collection_day"] = collection_day
        USERS.append(rec)

    try:
        save_users(USERS)
    except Exception as e:
        print("Error saving USERS:", e)

    # 5) send WELCOME only once (first subscribe)
    if is_new and TWILIO_TEMPLATE_SID_WELCOME:
        try:
            msg = send_whatsapp_template(
                to=phone,
                template_sid=TWILIO_TEMPLATE_SID_WELCOME,
                variables={"1": street_label}
            )
            print(f"📩 welcome sid={msg.sid} to {phone} with address={street_label}")
        except Exception as e:
            print("⚠️ Welcome template send failed:", e)

    return jsonify({
        "status": "ok",
        "zone": zone or "",
        "collection_day": collection_day or ""
    })
    
@app.route("/whatsapp_webhook", methods=["POST"])
def whatsapp_webhook():
    """
    Inbound WhatsApp messages webhook.
    Handles: help, pickup questions, recycling questions, unsubscribe.
    """
    form = dict(request.form)
    print("Twilio incoming webhook:", form)
    from_number = (form.get("From") or "").strip()  # e.g., 'whatsapp:+1...'
    body = (form.get("Body") or "").strip()
    resp = MessagingResponse()

    if not from_number:
        resp.message("Missing sender.")
        return Response(str(resp), mimetype="application/xml")

    # Normalize phone number for lookup
    normalized_phone = normalize_whatsapp_number(from_number)
    if not normalized_phone:
        normalized_phone = from_number

    # Handle unsubscribe commands
    lower = body.lower()
    if lower in {"stop", "stop all", "cancel", "unsubscribe", "quit", "end"}:
        # Persist to blocklist so the user is filtered from sheet-loaded subscribers
        try:
            blocked = load_unsubscribed()
            blocked.add(normalized_phone.lower())
            save_unsubscribed(blocked)
            print(f"Added {normalized_phone} to unsubscribed blocklist")
        except Exception as e:
            print(f"save_unsubscribed error: {e}")

        # Also remove from in-memory list (if still used)
        removed = False
        for i in range(len(USERS) - 1, -1, -1):
            p = USERS[i].get("phone") or USERS[i].get("phone_number")
            if p and p.lower() == normalized_phone.lower():
                USERS.pop(i)
                removed = True
        if removed:
            try:
                save_users(USERS)
            except Exception as e:
                print("save_users STOP error:", e)
        resp.message("You are unsubscribed from trash & recycling reminders.")
        return Response(str(resp), mimetype="application/xml")

    # Parse message intent
    intent = parse_message_intent(body)

    # Look up user from current subscribers. One short attempt, then the cached
    # copy: Twilio drops the reply if we take longer than 15 seconds.
    try:
        subs, _src = current_subscribers(timeout=4, attempts=1)
        user = next((u for u in subs if (u.get("phone") or u.get("phone_number", "")).lower() == normalized_phone.lower()), None)
    except Exception as e:
        print(f"Error loading subscribers: {e}")
        user = None

    tz = pytz.timezone("US/Eastern")
    today = datetime.now(tz).date()

    # Handle different intents
    if intent == "help":
        resp.message(get_help_message())
        return Response(str(resp), mimetype="application/xml")

    elif intent == "recycling":
        # Anyone can ask about recycling
        msg = get_recycling_info(today)
        resp.message(msg)
        return Response(str(resp), mimetype="application/xml")

    elif intent == "snooze":
        if not user:
            resp.message("Please sign up first to use reminders.")
            return Response(str(resp), mimetype="application/xml")

        # Build a text reminder to resend at 6 AM tomorrow morning
        addr_full = (user.get("street_address") or user.get("address") or "").strip()
        street_label = (user.get("street_label") or street_number_and_name(addr_full)).strip()
        tomorrow = today + timedelta(days=1)
        recycling_type = get_recycling_type_for_date(tomorrow)

        reminder_text = (
            f"Good morning! Reminder: trash and {recycling_type.lower()} recycling "
            f"pickup is today for {street_label}. Don't forget to put your bins out!"
        )

        # Save snooze request
        snoozes = load_snoozes()
        # Replace any existing snooze for this phone number
        snoozes = [s for s in snoozes if s.get("phone") != normalized_phone]
        snoozes.append({
            "phone": normalized_phone,
            "reminder_text": reminder_text,
            "requested_at": datetime.now(tz).isoformat(),
        })
        save_snoozes(snoozes)
        print(f"Snooze saved for {normalized_phone}, will resend at 6 AM")

        resp.message("Got it! I'll remind you again at 6 AM tomorrow morning.")
        return Response(str(resp), mimetype="application/xml")

    elif intent == "pickup":
        # Need to be a subscriber to get pickup info
        if not user:
            resp.message("Please sign up first to get pickup information.")
            return Response(str(resp), mimetype="application/xml")

        zone = (user.get("zone") or "").title()
        collection_day = (user.get("collection_day") or "").title()

        if not collection_day:
            resp.message("Your collection day is not set. Please update your information.")
            return Response(str(resp), mimetype="application/xml")

        msg = get_next_pickup_info(zone, collection_day, today)
        resp.message(msg)
        return Response(str(resp), mimetype="application/xml")

    else:
        # Unknown intent - show help
        resp.message(get_help_message())
        return Response(str(resp), mimetype="application/xml")

@app.route("/process_snoozes", methods=["GET"])
def process_snoozes():
    """Send snoozed reminders (called by 6 AM cron job)."""
    if CRON_SECRET and request.headers.get("X-Cron-Secret") != CRON_SECRET:
        return jsonify({"error": "unauthorized"}), 403

    snoozes = load_snoozes()
    if not snoozes:
        return jsonify({"count": 0, "results": []})

    results = []
    for s in snoozes:
        phone = s.get("phone", "")
        text = s.get("reminder_text", "")
        if not phone or not text:
            continue
        try:
            msg = twilio_client().messages.create(
                from_=TWILIO_WHATSAPP_FROM,
                to=phone,
                body=text,
            )
            results.append({"phone": phone, "sid": msg.sid, "status": "sent"})
            print(f"Snooze reminder sent to {phone}, sid={msg.sid}")
        except Exception as e:
            results.append({"phone": phone, "sid": None, "status": "error", "error": str(e)})
            print(f"Snooze send failed for {phone}: {e}")

    # Clear all processed snoozes
    save_snoozes([])
    return jsonify({"count": len(results), "results": results})


@app.route("/run_reminders_now", methods=["GET"])
def run_reminders_now():
    """Manually trigger the reminder job and always return JSON (never 500 on None)."""
    # Auth check
    if CRON_SECRET and request.headers.get("X-Cron-Secret") != CRON_SECRET:
        return jsonify({"error": "unauthorized"}), 403

    # Parse preferred time filter
    time_param = (request.args.get("time") or "").strip()
    preferred_time = time_param if time_param in VALID_PREFERRED_TIMES else None

    try:
        results = send_weekly_reminders(preferred_time=preferred_time)
    except Exception as e:
        # If the worker itself blew up, return a JSON error instead of a 500 stacktrace
        print("send_weekly_reminders raised:", e)
        return jsonify({"count": 0, "results": [], "error": str(e)}), 500

    if not isinstance(results, list):
        # If the worker returned None or something unexpected, coerce to [] so len() is safe
        print(f"send_weekly_reminders returned {type(results)}; coercing to []")
        results = []

    tz = pytz.timezone("US/Eastern")
    now_et = datetime.now(tz)
    tomorrow = now_et.date() + timedelta(days=1)
    # Any failed send (Twilio rejection, missing template) -> 500 so cron-job.org flags the run
    failed = [r for r in results
              if r.get("status") == "error" or r.get("error") == "missing_template_sid"]
    return jsonify({
        "count": len(results),
        "failed": len(failed),
        "results": results,
        "preferred_time": preferred_time or "all",
        "now_et": now_et.isoformat(),
        "tomorrow": tomorrow.isoformat(),
        "tomorrow_weekday": tomorrow.strftime("%A"),
    }), (500 if failed else 200)

# ──────────────────────────────────────────────────────────────────────────────
# Reminder engine (called by cron; not scheduled in-process here)
# ──────────────────────────────────────────────────────────────────────────────

def send_weekly_reminders(preferred_time: str | None = None) -> list[dict]:
    """
    Sends reminders to current subscribers.
    Uses saved 'zone' and 'collection_day' on each subscriber; DOES NOT call township lookups here.
    Only sends reminder if tomorrow matches the user's collection_day.
    Holiday note order: per-date overrides -> scrape by zone -> local rules.
    If preferred_time is specified, only sends to subscribers with that preferred time.
    Returns a list of outcome dicts for debugging.
    """
    results: list[dict] = []

    # Load subs (sheet, cached sheet, or memory). Let failures raise so the cron
    # endpoint returns 500 instead of a misleading "count: 0" success.
    subs, subs_source = current_subscribers()

    print(f"[DIAG] send_weekly_reminders: source={subs_source}, total_subs={len(subs)}, preferred_time_filter={preferred_time}")

    if SHEET_CSV_URL and subs_source == "memory":
        raise RuntimeError("Could not load the subscriber sheet and no cached copy exists")

    if not subs:
        print("No subscribers found.")
        return results

    # Filter by preferred time if specified
    if preferred_time:
        subs = [u for u in subs if (u.get("preferred_time") or "8 PM") == preferred_time]
        print(f"Filtered to {len(subs)} subscribers for preferred_time={preferred_time}")
        if not subs:
            print(f"No subscribers found for preferred_time={preferred_time}")
            return results

    tz = pytz.timezone("US/Eastern")
    now_et = datetime.now(tz)
    tomorrow = now_et.date() + timedelta(days=1)
    tomorrow_weekday = tomorrow.strftime("%A")  # "Monday", "Tuesday", etc.
    print(f"[DIAG] now_et={now_et.isoformat()}, tomorrow={tomorrow.isoformat()} ({tomorrow_weekday})")

    seen: set[str] = set()
    for u in subs:
        # ---- normalize basic fields
        phone_raw = (u.get("phone") or u.get("phone_number") or "").strip()
        phone = normalize_whatsapp_number(phone_raw) if phone_raw else ""
        addr_full = (u.get("street_address") or u.get("address") or "").strip()
        street_label = (u.get("street_label") or street_number_and_name(addr_full)).strip()
        zone = (u.get("zone") or "").title()  # "Zone X" if stored
        collection_day = (u.get("collection_day") or "").title()  # "Monday", "Tuesday", etc.

        if not phone or phone in seen:
            continue
        seen.add(phone)
        if not addr_full:
            results.append({"phone": phone, "status": "skipped", "error": "missing_address"})
            continue

        # ---- CRITICAL: Check if tomorrow is this user's collection day (accounting for holiday shifts)
        if not collection_day:
            print(f"[DIAG] {phone}: SKIP - missing collection_day (zone={zone}, addr={street_label})")
            results.append({"phone": phone, "status": "skipped", "error": "missing_collection_day"})
            continue

        # Get the actual collection day for this week (may be shifted due to holiday)
        actual_collection_day, holiday_note_from_shift = get_actual_collection_day_for_week(
            collection_day, zone, tomorrow
        )

        print(f"[DIAG] {phone}: collection_day={collection_day}, zone={zone}, "
              f"actual_collection_day={actual_collection_day}, tomorrow_weekday={tomorrow_weekday}, "
              f"match={actual_collection_day == tomorrow_weekday}")

        if actual_collection_day != tomorrow_weekday:
            # Tomorrow is not collection day (neither normal nor shifted) - skip silently
            continue

        # If we're here, tomorrow IS collection day (either normal or shifted)

        # ---- recycling type for the week
        try:
            recycling_type = get_recycling_type_for_date(tomorrow)
        except Exception as e:
            print("get_recycling_type_for_date error:", e)
            recycling_type = "Recycling"

        # ---- build holiday note WITHOUT any live zone lookup
        # Start with the note from get_actual_collection_day_for_week if available
        holiday_note = holiday_note_from_shift

        if zone in {"Zone 1", "Zone 2", "Zone 3", "Zone 4"} and holiday_note is None:
            # 1) explicit per-date override (optional, if you added HOLIDAY_OVERRIDES_JSON)
            try:
                holiday_note = holiday_note_from_overrides(zone, tomorrow)
            except NameError:
                holiday_note = None

            # 2) try public page scrape by zone (your bs4 parser)
            if holiday_note is None:
                try:
                    holiday_note = get_next_holiday_shift(zone, ref_date=tomorrow)
                except Exception as e:
                    print(f"get_next_holiday_shift error for {zone}:", e)
                    holiday_note = None

            # 3) local rules fallback (HOLIDAY_RULES_JSON)
            if holiday_note is None:
                try:
                    holiday_note = holiday_note_from_rules(zone, tomorrow)
                except NameError:
                    holiday_note = None

        # ---- choose template (BASIC vs HOLIDAY) and map variables
        template_basic   = os.environ.get("TWILIO_TEMPLATE_SID_REMINDER_BASIC", "")
        template_holiday = os.environ.get("TWILIO_TEMPLATE_SID_REMINDER_HOLIDAY", "")
        template_sid = template_holiday if (holiday_note and template_holiday) else template_basic

        outcome = {"phone": phone, "template": template_sid, "sid": None,
                   "status": "skipped", "error": None}
        if not template_sid:
            outcome["error"] = "missing_template_sid"
            results.append(outcome)
            continue

        # Build variable map based on template type
        # BASIC: {{1}}=address, {{2}}=recycling_type
        # HOLIDAY: {{1}}=address, {{2}}=holiday_note, {{3}}=recycling_type
        if holiday_note:
            vars_map = {"1": street_label, "2": holiday_note, "3": recycling_type}
        else:
            vars_map = {"1": street_label, "2": recycling_type}

        # ---- send
        try:
            msg = send_whatsapp_template(to=phone, template_sid=template_sid, variables=vars_map)
            outcome.update({"sid": getattr(msg, "sid", None), "status": "queued"})
            print(f"Queued reminder sid={outcome['sid']} to {phone} vars={vars_map}")
        except Exception as e:
            outcome.update({"status": "error", "error": str(e)})
            print(f"❌ send failed for {phone}: {e}")

        results.append(outcome)

    return results

@app.route("/reminder_preview")
def reminder_preview():
    """
    Dry-run the reminder engine: shows exactly what would happen without sending.
    Usage: /reminder_preview           (uses real 'tomorrow')
           /reminder_preview?iso=YYYY-MM-DD  (pretend tomorrow is this date)
           /reminder_preview?time=7+PM       (filter by preferred time)
    """
    tz = pytz.timezone("US/Eastern")
    now_et = datetime.now(tz)

    iso = (request.args.get("iso") or "").strip()
    if iso:
        try:
            tomorrow = datetime.strptime(iso, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"error": "Invalid date format. Use YYYY-MM-DD."}), 400
    else:
        tomorrow = now_et.date() + timedelta(days=1)

    tomorrow_weekday = tomorrow.strftime("%A")

    time_param = (request.args.get("time") or "").strip()
    preferred_time = time_param if time_param in VALID_PREFERRED_TIMES else None

    try:
        subs, subs_source = current_subscribers()
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    if preferred_time:
        subs = [u for u in subs if (u.get("preferred_time") or "8 PM") == preferred_time]

    preview = []
    for u in subs:
        phone_raw = (u.get("phone") or u.get("phone_number") or "").strip()
        phone = normalize_whatsapp_number(phone_raw) if phone_raw else ""
        zone = (u.get("zone") or "").title()
        collection_day = (u.get("collection_day") or "").title()
        pref_time = u.get("preferred_time") or "(none)"
        street = (u.get("street_label") or u.get("street_address") or "").strip()

        if not collection_day:
            preview.append({"phone": phone, "street": street, "zone": zone,
                            "collection_day": None, "actual_day": None,
                            "tomorrow": tomorrow_weekday, "would_send": False,
                            "reason": "missing_collection_day", "preferred_time": pref_time})
            continue

        actual_day, holiday_note = get_actual_collection_day_for_week(collection_day, zone, tomorrow)
        would_send = actual_day == tomorrow_weekday

        preview.append({
            "phone": phone, "street": street, "zone": zone,
            "collection_day": collection_day, "actual_day": actual_day,
            "tomorrow": tomorrow_weekday, "would_send": would_send,
            "holiday_note": holiday_note, "preferred_time": pref_time,
        })

    return jsonify({
        "now_et": now_et.isoformat(),
        "tomorrow": tomorrow.isoformat(),
        "tomorrow_weekday": tomorrow_weekday,
        "subs_source": subs_source,
        "total_subs": len(subs),
        "preferred_time_filter": preferred_time or "all",
        "would_send_count": sum(1 for p in preview if p["would_send"]),
        "subscribers": preview,
    })

@app.route("/subs_debug")
def subs_debug():
    info = {"source": "memory", "env": {}, "count": 0, "sample": []}
    try:
        info["env"] = {
            "SHEET_CSV_URL": bool(os.getenv("SHEET_CSV_URL")),
            "SHEET_COL_ADDRESS": os.getenv("SHEET_COL_ADDRESS"),
            "SHEET_COL_PHONE": os.getenv("SHEET_COL_PHONE"),
            "SHEET_COL_CONSENT": os.getenv("SHEET_COL_CONSENT"),
            "SHEET_CONSENT_OK": os.getenv("SHEET_CONSENT_OK", "agree,yes,true,1"),
        }
        subs, sub_source = current_subscribers()
        info["source"] = sub_source
        info["count"] = len(subs)
        info["sample"] = subs
    except Exception as e:
        info["error"] = str(e)
    return info

@app.route("/csv_debug")
def csv_debug():
    url = os.getenv("SHEET_CSV_URL")
    out = {"has_url": bool(url), "status": None, "headers": [], "first_rows": []}
    if not url:
        return out
    try:
        r = requests.get(url, timeout=10)
        out["status"] = r.status_code
        txt = r.text
        # show first 5 lines to inspect headers
        lines = txt.splitlines()
        out["first_rows"] = lines[:5]
        # parse headers as DictReader sees them
        rdr = csv.reader(io.StringIO(txt))
        out["headers"] = next(rdr, [])
    except Exception as e:
        out["error"] = str(e)
    return out

@app.route("/run_reminders_for_date")
def run_reminders_for_date():
    """
    Test the reminder pipeline as if tomorrow were a specific date.
    Call: /run_reminders_for_date?iso=YYYY-MM-DD
          (optional) &zone=Zone%203  ← for ad-hoc testing only
    Returns JSON with queued Twilio SIDs.
    """
    iso = (request.args.get("iso") or "").strip()
    if not iso:
        return jsonify({"error": "Provide ?iso=YYYY-MM-DD"}), 400
    try:
        fake = datetime.strptime(iso, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"error": "Invalid date format. Use YYYY-MM-DD."}), 400

    # Auth check
    if CRON_SECRET and request.headers.get("X-Cron-Secret") != CRON_SECRET:
        return jsonify({"error": "unauthorized"}), 403

    # Optional per-request zone override (testing only)
    zone_param = (request.args.get("zone") or "").title()
    if zone_param not in {"Zone 1", "Zone 2", "Zone 3", "Zone 4"}:
        zone_param = None

    # Optional preferred time filter
    time_param = (request.args.get("time") or "").strip()
    preferred_time = time_param if time_param in VALID_PREFERRED_TIMES else None

    results: list[dict] = []
    try:
        subs, _src = current_subscribers()

        # Filter by preferred time if specified
        if preferred_time:
            subs = [u for u in subs if (u.get("preferred_time") or "8 PM") == preferred_time]

        seen: set[str] = set()

        for u in subs:
            phone = normalize_whatsapp_number(u.get("phone") or u.get("phone_number", ""))
            if not phone or phone in seen:
                continue
            seen.add(phone)

            addr = (u.get("street_address") or "").strip()
            label = (u.get("street_label") or street_number_and_name(addr)).strip()

            # ---- use saved zone (or testing override); DO NOT live-lookup here
            zone_saved = (u.get("zone") or "").title()
            zone = zone_param or (zone_saved if zone_saved in {"Zone 1","Zone 2","Zone 3","Zone 4"} else None)

            # ---- check if tomorrow (fake) matches user's collection day (accounting for holiday shifts)
            collection_day = (u.get("collection_day") or "").strip()
            fake_weekday = fake.strftime("%A")  # "Monday", "Tuesday", etc.

            if not collection_day:
                results.append({"phone": phone, "status": "skipped", "error": "missing_collection_day"})
                continue

            # Get the actual collection day for this week (may be shifted due to holiday)
            actual_collection_day, holiday_note_from_shift = get_actual_collection_day_for_week(
                collection_day, zone, fake
            )

            if actual_collection_day != fake_weekday:
                # Tomorrow is not collection day (neither normal nor shifted) - skip silently
                print(f"Skipping {phone}: collection_day={collection_day}, actual={actual_collection_day}, fake day={fake_weekday}")
                continue

            # If we're here, tomorrow IS collection day (either normal or shifted)

            # ---- build holiday note: overrides -> scrape -> local rules
            # Start with the note from get_actual_collection_day_for_week if available
            holiday_note = holiday_note_from_shift

            if zone and holiday_note is None:
                # 1) explicit per-date override (if you wired HOLIDAY_OVERRIDES_JSON)
                try:
                    holiday_note = holiday_note_from_overrides(zone, fake)
                except NameError:
                    holiday_note = None
                # 2) scrape the zone's holiday page (bs4 parser)
                if holiday_note is None:
                    try:
                        holiday_note = get_next_holiday_shift(zone, ref_date=fake)
                    except Exception as e:
                        print(f"get_next_holiday_shift error for {zone}:", e)
                        holiday_note = None
                # 3) fallback rules (HOLIDAY_RULES_JSON)
                if holiday_note is None:
                    try:
                        holiday_note = holiday_note_from_rules(zone, fake)
                    except NameError:
                        holiday_note = None

            # ---- choose template
            tpl_basic   = os.environ.get("TWILIO_TEMPLATE_SID_REMINDER_BASIC", "")
            tpl_holiday = os.environ.get("TWILIO_TEMPLATE_SID_REMINDER_HOLIDAY", "")
            template_sid = tpl_holiday if (holiday_note and tpl_holiday) else tpl_basic
            print(f"📅 {phone}: zone={zone}, fake={fake}, holiday_note={'YES' if holiday_note else 'NO'}, template={'HOLIDAY' if template_sid == tpl_holiday else 'BASIC'}")
            if not template_sid:
                results.append({"phone": phone, "status": "skipped", "error": "missing_template_sid"})
                continue

            # ---- variables: BASIC {{1}}=address, {{2}}=recycling; HOLIDAY {{1}}=address, {{2}}=holiday, {{3}}=recycling
            rtype = get_recycling_type_for_date(fake)
            if holiday_note:
                vars_map = {"1": label, "2": holiday_note, "3": rtype}
            else:
                vars_map = {"1": label, "2": rtype}

            try:
                msg = send_whatsapp_template(to=phone, template_sid=template_sid, variables=vars_map)
                results.append({
                    "phone": phone,
                    "template": template_sid,
                    "vars": vars_map,
                    "sid": getattr(msg, "sid", None),
                    "status": "queued"
                })
            except Exception as e:
                results.append({
                    "phone": phone,
                    "template": template_sid,
                    "vars": vars_map,
                    "sid": None,
                    "status": "failed",
                    "error": str(e)
                })

    except Exception as e:
        return jsonify({"error": str(e), "results": results}), 500

    return jsonify({"count": len(results), "results": results, "preferred_time": preferred_time or "all"})

@app.route("/env_check")
def env_check():
    return jsonify({
        "sender": os.environ.get("TWILIO_WHATSAPP_FROM"),
        "sid_basic_set": bool(os.environ.get("TWILIO_TEMPLATE_SID_REMINDER_BASIC")),
        "sid_holiday_set": bool(os.environ.get("TWILIO_TEMPLATE_SID_REMINDER_HOLIDAY")),
        "welcome_set": bool(os.environ.get("TWILIO_TEMPLATE_SID_WELCOME")),
        "sheet_csv_url_set": bool(os.environ.get("SHEET_CSV_URL")),
        "sheet_cols": {
            "address": os.environ.get("SHEET_COL_ADDRESS"),
            "phone":   os.environ.get("SHEET_COL_PHONE"),
            "consent": os.environ.get("SHEET_COL_CONSENT"),
            "consent_ok": os.environ.get("SHEET_CONSENT_OK", "agree,yes,true,1"),
        },
        "account_sid_prefix": (os.environ.get("TWILIO_ACCOUNT_SID") or "")[:10] + "…"
    })

@app.route("/holiday_debug")
def holiday_debug():
    iso  = request.args.get("iso", "").strip()
    zone = (request.args.get("zone", "") or "").title()  # e.g., Zone 3
    if not iso or not zone:
        return jsonify({"error": "Use ?iso=YYYY-MM-DD&zone=Zone%203"}), 400
    try:
        fake = datetime.strptime(iso, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"error": "Bad iso date"}), 400
    note = get_next_holiday_shift(zone, ref_date=fake)
    return jsonify({"iso": iso, "zone": zone, "holiday_note": note})

@app.route("/holiday_scrape_debug")
def holiday_scrape_debug():
    """
    Inspect what the holiday parser sees for a given zone/date.
    Call: /holiday_scrape_debug?iso=2025-12-25&zone=Zone%203
    """
    iso  = (request.args.get("iso") or "").strip()
    zone = (request.args.get("zone") or "").strip().title()
    if not iso or zone not in {"Zone 1","Zone 2","Zone 3","Zone 4"}:
        return jsonify({"error":"Use ?iso=YYYY-MM-DD&zone=Zone%201..4"}), 400

    try:
        d = datetime.strptime(iso, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"error":"Bad iso date"}), 400

    # Get the raw scraped data
    idx = _scrape_zone_index(zone, d.year)
    entries_serialized = [
        {
            "date": entry["date"].isoformat(),
            "name": entry["name"],
            "weekday": entry["weekday"]
        }
        for entry in idx
    ]

    note = get_next_holiday_shift(zone, ref_date=d)
    return jsonify({
        "iso": iso,
        "zone": zone,
        "year": d.year,
        "holiday_note": note,
        "all_entries": entries_serialized,
        "entry_count": len(entries_serialized)
    })

@app.route("/raw_html_debug")
def raw_html_debug():
    """
    Show the raw HTML content from the zone holiday page for debugging.
    Call: /raw_html_debug?zone=Zone%203
    Uses Playwright to bypass bot detection.
    """
    zone = (request.args.get("zone") or "").strip().title()
    if zone not in {"Zone 1","Zone 2","Zone 3","Zone 4"}:
        return jsonify({"error":"Use ?zone=Zone%201..4"}), 400

    url = ZONE_URLS[zone]

    try:
        from playwright.sync_api import sync_playwright
        from flask import Response

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, wait_until="networkidle", timeout=30000)
            html = page.content()
            browser.close()

        # Return as plain text with proper content type
        return Response(html, mimetype='text/html')
    except Exception as e:
        return jsonify({"error": str(e), "zone": zone, "url": url}), 500

@app.route("/holiday_trace")
def holiday_trace():
    """
    Deep-dive trace of the holiday logic for a given address/date/zone.
    Usage examples:
      /holiday_trace?address=230%20Ardleigh%20Rd,%20Penn%20Valley,%20PA&iso=2025-12-25
      /holiday_trace?iso=2025-12-25&zone=Zone%203
    Returns JSON describing each step:
      - token fetch & status
      - zone source (param/cache/lookup) and value
      - holiday page URL for that zone
      - parsed holiday row for the ISO week
      - final 'holiday_note' string (the {{3}} value)
    """
    iso  = (request.args.get("iso") or "").strip()
    addr = (request.args.get("address") or "").strip()
    zone_param = (request.args.get("zone") or "").strip().title()

    out = {
        "inputs": {"iso": iso, "address": addr, "zone_param": zone_param},
        "token": {"status": None, "error": None},
        "zone": {"value": None, "source": None, "error": None},
        "holiday_page": {"url": None},
        "parse": {"match_week": None, "holiday_name": None, "new_weekday": None, "error": None},
        "holiday_note": None
    }

    # 1) Parse date
    if not iso:
        return jsonify({"error": "Provide ?iso=YYYY-MM-DD"}), 400
    try:
        ref_date = datetime.strptime(iso, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"error": "Invalid iso format, use YYYY-MM-DD"}), 400

    # 2) Resolve zone (param beats cache beats lookup)
    zone = None
    if zone_param in {"Zone 1", "Zone 2", "Zone 3", "Zone 4"}:
        zone = zone_param
        out["zone"]["source"] = "param"
    else:
        # Try to find in USERS cache if an address matches
        if addr:
            cache = next((u for u in USERS
                          if (u.get("street_address","").strip().lower() == addr.strip().lower())
                          and u.get("zone")), None)
            if cache and cache.get("zone") in {"Zone 1","Zone 2","Zone 3","Zone 4"}:
                zone = cache.get("zone")
                out["zone"]["source"] = "cache"

        # If still missing, try live lookup (may 403 on Render)
        if not zone and addr:
            try:
                token = get_auth_token()
                out["token"]["status"] = "ok" if token else "empty"
                lookup_result = lookup_zone_by_address(addr)
                if lookup_result:
                    zone = lookup_result.get("zone")
                out["zone"]["source"] = "lookup"
            except Exception as e:
                out["token"]["status"] = "error"
                out["token"]["error"] = str(e)
                out["zone"]["error"] = "address lookup failed (token/site blocked)"

    out["zone"]["value"] = zone

    # Abort early if we still don't have a zone
    if zone not in {"Zone 1","Zone 2","Zone 3","Zone 4"}:
        out["holiday_note"] = None
        return jsonify(out)

    # 3) Build zone page URL
    page_url = ZONE_URLS.get(zone)
    out["holiday_page"]["url"] = page_url

    # 4) Ask the parser for this week
    try:
        note = get_next_holiday_shift(zone, ref_date=ref_date)
        out["holiday_note"] = note
        if note:
            # Try to extract "Holiday Name" and "Weekday" for reporting
            m = re.search(r"^(.*?):\s*collection on\s*(Monday|Tuesday|Wednesday|Thursday|Friday)\.?$", note, re.I)
            if m:
                out["parse"]["holiday_name"] = m.group(1)
                out["parse"]["new_weekday"] = m.group(2).title()
        else:
            out["parse"]["error"] = "no holiday shift found for this ISO week"
    except Exception as e:
        out["parse"]["error"] = str(e)

    return jsonify(out)

@app.route("/health")
def health():
    """Simple health check endpoint for monitoring."""
    return jsonify({"status": "ok"}), 200

#######################

# Note: no if __name__ == '__main__' run-loop here; the Web service should not
# run a scheduler. Your Render Cron should import this module and call
# send_weekly_reminders() at 8:00 PM ET (via a small `cron.py`).
