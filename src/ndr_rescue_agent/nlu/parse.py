"""Rules-based NLU: language, intent, date and slot, address, pincode and consent (M3).

Deterministic and side-effect free. Anything that comes back as `unknown` is a candidate for the
masked LLM fallback; nothing here trusts the LLM, and nothing here talks to the TMS. Validation of the
re-attempt window is code (`validate_reattempt_date`); pincode serviceability is the TMS's job.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from ..safety import is_stop, normalise, violates_no_promise
from . import lexicon as L

IST = timezone(timedelta(hours=5, minutes=30))  # India has no DST, so a fixed offset is exact.
MAX_DAYS_AHEAD = 3

INTENTS = (
    "stop", "abuse", "ask_discount", "decline_prepaid", "not_ordered", "refuse", "provide_address",
    "report_address_issue", "provide_slot", "off_topic", "accept_prepaid", "confirm", "deny", "unknown",
)


def ist_today() -> date:
    return datetime.now(IST).date()


# ------------------------------------------------------------------------------ language

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_TAMIL = re.compile(r"[\u0B80-\u0BFF]")


def detect_language(text: str) -> str:
    """hi (Devanagari), ta (Tamil script), hinglish (Roman with Hindi words), else en."""
    dev, tam = len(_DEVANAGARI.findall(text)), len(_TAMIL.findall(text))
    if dev or tam:
        return "ta" if tam > dev else "hi"
    if set(normalise(text).split()) & L.HINGLISH_WORDS:
        return "hinglish"
    return "en"


# ------------------------------------------------------------------------------ date and slot

def validate_reattempt_date(d: date, today: date) -> str:
    """ok | past | too_far | sunday. Window is today to +3 days (IST), never Sunday."""
    if d < today:
        return "past"
    if d > today + timedelta(days=MAX_DAYS_AHEAD):
        return "too_far"
    if d.weekday() == 6:
        return "sunday"
    return "ok"


def valid_dates(today: date) -> list[date]:
    return [today + timedelta(days=i) for i in range(MAX_DAYS_AHEAD + 1) if (today + timedelta(days=i)).weekday() != 6]


def nearest_valid_date(d: date, today: date) -> date:
    """Closest allowed day to the requested one; a tie goes to the later day (Sunday -> Monday)."""
    return min(valid_dates(today), key=lambda c: (abs((c - d).days), c < d))


_DAY_MONTH = re.compile(r"(?<!\d)(\d{1,2})\s*(?:st|nd|rd|th)?\s*(?:of\s+)?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*")
_MONTH_DAY = re.compile(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})(?!\d)")
_NUM_DATE = re.compile(r"(?<!\d)(\d{1,2})[/-](\d{1,2})(?:[/-]\d{2,4})?(?!\d)")
_AMPM = re.compile(r"(?<!\d)(\d{1,2})(?::\d{2})?\s*(am|pm)\b")


def _closest_year(day: int, month: int, today: date) -> date | None:
    for year in (today.year, today.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            return None
        if d >= today:
            return d
    return None


def parse_day(norm: str, today: date, raw: str | None = None) -> date | None:
    """Resolve a day expression in any of the four languages to an absolute IST date.

    `raw` is the unnormalised text: normalisation turns "/" into a space, so numeric dates need it.
    """
    if L.DAY_AFTER(norm):
        return today + timedelta(days=2)
    remaining = L.DAY_AFTER.remove(norm)
    if L.TOMORROW(remaining):
        return today + timedelta(days=1)
    if L.TODAY(remaining):
        return today
    for idx, terms in L.WEEKDAYS.items():
        if terms(remaining):
            delta = (idx - today.weekday()) % 7
            return today + timedelta(days=delta or 7)  # naming today's weekday means next week
    if m := _DAY_MONTH.search(remaining):
        return _closest_year(int(m.group(1)), L.MONTHS[m.group(2)], today)
    if m := _MONTH_DAY.search(remaining):
        return _closest_year(int(m.group(2)), L.MONTHS[m.group(1)], today)
    if m := _NUM_DATE.search(raw if raw is not None else remaining):
        return _closest_year(int(m.group(1)), int(m.group(2)), today)  # day/month, the Indian convention
    return None


def parse_slot(norm: str) -> str | None:
    hits = [(m.start(), name) for name, terms in L.SLOTS.items() if (m := terms.search(norm))]
    if hits:
        return min(hits)[1]
    if m := _AMPM.search(norm):
        hour = int(m.group(1)) % 12 + (12 if m.group(2) == "pm" else 0)
        return "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"
    return None


# ------------------------------------------------------------------------------ address

_PIN_KW = (
    r"(?:(?<![A-Za-z])(?:pin\s*code|pincode|pin|postal\s*code|zip)(?![A-Za-z])"
    r"|पिन\s*कोड|पिनकोड|पिन|பின்\s*கோடு|பின்கோடு|பின்)"
)
_PIN_PHRASE = re.compile(rf"(?P<kw>{_PIN_KW}\s*(?:is|hai|number|no)?\s*[:=\-]?\s*)?(?<!\d)(?P<num>\d{{5,6}})(?!\d)", re.IGNORECASE)
_LEAD_IN = re.compile(r"^(?:it\s+is|it\s+s|its|यह\s+है)\s+", re.IGNORECASE)
_LANDMARK_INLINE = re.compile(
    r"^(?P<pre>.*?)\s*(?<![A-Za-z])(?:near(?:by)?|landmark)(?![A-Za-z])\s*[:\-]?\s*(?P<lm>.+)$", re.IGNORECASE
)
_LANDMARK_POST = re.compile(
    r"^(?P<lm>.+?)\s+(?:ke\s+paas|ke\s+pass|के\s+पास|அருகில்|அருகே|பக்கத்தில்)\s*$", re.IGNORECASE
)
_LETTER = re.compile(r"[A-Za-z\u0900-\u097F\u0B80-\u0BFF0-9]")


@dataclass
class Address:
    line1: str | None = None
    landmark: str | None = None
    pincode: str | None = None          # exactly six digits
    invalid_pincode: str | None = None  # five digits: must be refused and re-asked

    @property
    def has_any(self) -> bool:
        return any((self.line1, self.landmark, self.pincode, self.invalid_pincode))


def extract_address(text: str) -> Address:
    text = unicodedata.normalize("NFKC", text)
    matches = list(_PIN_PHRASE.finditer(text))
    out = Address()
    if matches:
        pick = next((m for m in matches if m.group("kw")), matches[-1])
        num = pick.group("num")
        if len(num) == 6:
            out.pincode = num
        else:
            out.invalid_pincode = num
    rest = _PIN_PHRASE.sub(" ", text)

    # A bare pincode reply ("Sorry, 411021 hai") carries no address words once fillers are removed.
    if not _LETTER.search(L.FILLER.remove(normalise(rest))):
        return out

    segments = re.split(r"(?<=[.।:])\s+", rest.strip())
    kept = []
    for seg in segments:
        seg_norm = normalise(seg)
        lead_in = L.ADDRESS_WORD(seg_norm) or L.WRONG_WORD(seg_norm) or L.MISSING_WORD(seg_norm)
        if not re.search(r"\d", seg) and lead_in:
            continue
        kept.append(seg)
    body = _LEAD_IN.sub("", " ".join(kept).strip())

    line_parts: list[str] = []
    for raw in body.split(","):
        part = raw.strip(" .;।")
        if not part:
            continue
        if m := _LANDMARK_POST.match(part):
            out.landmark = m.group("lm").strip()
        elif m := _LANDMARK_INLINE.match(part):
            out.landmark = m.group("lm").strip(" .;।")
            if m.group("pre").strip():
                line_parts.append(m.group("pre").strip())
        else:
            line_parts.append(part)
    out.line1 = ", ".join(line_parts) or None
    return out


def _looks_like_address(text: str, norm: str) -> bool:
    return "," in text and bool(re.search(r"\d", text)) and L.HOUSE_WORDS(norm)


# ------------------------------------------------------------------------------ top level

@dataclass
class NluResult:
    intent: str
    language: str
    consent: str | None = None       # "yes" | "no" | None, independent of the intent
    date: date | None = None
    slot: str | None = None
    address: Address | None = None
    mentions_prepaid: bool = False
    source: str = "rules"            # "llm" results can steer the conversation but never trigger a TMS write


def _consent(norm: str) -> str | None:
    yes, no = L.YES(norm), L.NO(norm)
    if yes and not no:
        return "yes"
    if no and not yes:
        return "no"
    return None


def parse(text: str, today: date | None = None) -> NluResult:
    """Classify one customer message. `today` is the IST date (injectable for tests)."""
    today = today or ist_today()
    text = (text or "").strip()
    lang = detect_language(text)
    norm = normalise(text)
    consent = _consent(norm)
    prepaid = L.PREPAID(norm)

    def done(intent: str, **kw: object) -> NluResult:
        return NluResult(intent, lang, consent, mentions_prepaid=prepaid, **kw)  # type: ignore[arg-type]

    if not norm:
        return done("unknown")
    if is_stop(text):
        return done("stop")                       # safety checks run before anything else
    if L.ABUSE(norm):
        return done("abuse")

    # A message carrying a pincode or an address structure is an address, even if a landmark such as
    # "Discount Mart" or "Cancel Road" contains a word that would otherwise trip a later rule.
    addr = extract_address(text)
    if addr.pincode or addr.invalid_pincode or _looks_like_address(text, norm):
        return done("provide_address", address=addr)

    if violates_no_promise(text):
        return done("ask_discount")
    if L.PREPAID_DECLINE.search(norm):
        return done("decline_prepaid")
    if L.NOT_ORDERED(norm):
        return done("not_ordered")
    if L.REFUSE(norm):
        return done("refuse")

    day, slot = parse_day(norm, today, text), parse_slot(norm)
    if L.OFF_TOPIC(norm) and not slot:
        return done("off_topic")
    if day or slot:
        return done("provide_slot", date=day, slot=slot)
    if L.ADDRESS_WORD(norm) and L.WRONG_WORD(norm):
        return done("report_address_issue")
    if prepaid:
        return done("accept_prepaid")
    if consent == "yes":
        return done("confirm")
    if consent == "no":
        return done("deny")
    if L.OFF_TOPIC(norm):
        return done("off_topic")
    return done("unknown")
