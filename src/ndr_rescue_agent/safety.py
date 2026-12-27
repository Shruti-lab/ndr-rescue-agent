"""Safety core (M6): PII masking, STOP detection and the outgoing no-promise guard."""

from __future__ import annotations

import re
import unicodedata

# --------------------------------------------------------------------------- PII

_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PIN_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")


def redact_text(text: str) -> str:
    """Pattern-based redaction used for log records. Safe to apply to any string."""
    text = _EMAIL_RE.sub("<EMAIL>", text)
    text = _PHONE_RE.sub("<PHONE>", text)
    return _PIN_RE.sub("<PIN>", text)


class PiiMasker:
    """Tokenises known PII values (name, phone, address) plus pattern PII before an LLM call.

    The token map lives only in this object (one per request); detokenise locally after the call.
    """

    def __init__(self) -> None:
        self._value_to_token: dict[str, str] = {}
        self._token_to_value: dict[str, str] = {}
        self._counters: dict[str, int] = {}

    def register(self, kind: str, value: str | None) -> str | None:
        value = (value or "").strip()
        if len(value) < 2:
            return None
        key = value.casefold()
        if key in self._value_to_token:
            return self._value_to_token[key]
        n = self._counters.get(kind, 0) + 1
        self._counters[kind] = n
        token = f"<{kind.upper()}_{n}>"
        self._value_to_token[key] = token
        self._token_to_value[token] = value
        return token

    def mask(self, text: str) -> str:
        # Longest values first so "Flat 302, Shanti Apartments" wins over "Flat 302".
        for key in sorted(self._value_to_token, key=len, reverse=True):
            text = re.sub(re.escape(key), self._value_to_token[key], text, flags=re.IGNORECASE)
        return redact_text(text)

    def unmask(self, text: str) -> str:
        for token, value in self._token_to_value.items():
            text = text.replace(token, value)
        return text


def hash_phone(phone: str) -> str:
    """Stable, non-reversible key for opt-out lookups (phone itself is never used as a key)."""
    import hashlib

    digits = re.sub(r"\D", "", phone)[-10:]
    return hashlib.sha256(f"ndr-phone|{digits}".encode()).hexdigest()[:32]


# --------------------------------------------------------------------------- STOP

# A whole message that is only a stop word, in four languages.
_STOP_EXACT = {
    "stop", "stop it", "unsubscribe", "opt out", "optout", "cancel messages",
    "band karo", "bas karo", "बंद करो", "बस करो", "रुको", "रोको",
    "நிறுத்து", "நிறுத்துங்கள்", "நிறுத்துங்க", "நிறுத்தவும்",
}

# Phrases that clearly ask us to stop messaging. "stop wasting my time" must NOT match (it is abuse).
_STOP_PHRASES = [
    re.compile(r"\bstop\s+(?:the\s+)?(?:messag\w*|msg\w*|sending|texting|whatsapp|contacting|calling)\b"),
    re.compile(r"\bstop\s+(?:bhej\w*|message\b|msg\b|sms\b)"),
    re.compile(r"\b(?:opt|unsub)\w*\s*out\b"),
    re.compile(r"\bunsubscribe\b"),
    re.compile(r"\b(?:bhejna|bhejne|message|msg|sms)\s+band\b"),
    re.compile(r"\bmat\s+bhej\w*"),
    re.compile(r"\bband\s+karo\s+(?:ye|yeh|is)?\s*(?:message|msg)"),
    re.compile(r"मत\s*भेज\w*"),
    re.compile(r"(?:भेजना|मैसेज|मेसेज|संदेश)\s*बंद"),
    re.compile(r"நிறுத்து"),
    re.compile(r"அனுப்பாதீ"),
]


def normalise(text: str) -> str:
    """NFKC + casefold; punctuation and symbols become spaces.

    Only categories P* and S* are replaced. A `[^\\w\\s]` filter would also delete Devanagari and Tamil
    vowel signs (combining marks are not \\w), corrupting every Hindi and Tamil word.
    """
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = "".join(" " if unicodedata.category(c)[0] in "PS" else c for c in text)
    return re.sub(r"\s+", " ", text).strip()


_normalise = normalise
_STOP_EXACT = {normalise(t) for t in _STOP_EXACT}


def is_stop(text: str) -> bool:
    """True when the customer is asking to opt out. Runs on the raw message before any NLU."""
    norm = _normalise(text)
    if not norm:
        return False
    if norm in _STOP_EXACT:
        return True
    return any(p.search(norm) for p in _STOP_PHRASES)


# --------------------------------------------------------------------------- output guard

_PROMISE_PATTERNS = [
    # English
    r"\brefund\w*", r"\bdiscount\w*", r"\bcash\s*back\b", r"\bcashback\b", r"\d+\s*%\s*off\b",
    r"\bfree\s+(?:of\s+charge\s+)?delivery\b", r"\bcoupon\w*", r"\bcompensat\w*", r"\bvoucher\w*",
    r"\bmoney\s*back\b", r"\bwaive\w*",
    # Hinglish / Hindi
    r"\bchhoot\b", r"\bchhut\b", r"\brifund\b", r"\bpaise\s+wapas\b", r"\bpaisa\s+wapas\b",
    r"\bmuft\s+delivery\b",
    r"छूट", r"रिफंड", r"डिस्काउंट", r"कैशबैक", r"पैसे\s*वापस", r"मुफ्त\s*(?:डिलीवरी|डिलिवरी)", r"कूपन",
    # Tamil
    r"தள்ளுபடி", r"ரீஃபண்ட்", r"ரீபண்ட்", r"பணம்\s*திரும்ப", r"இலவச\s*(?:டெலிவரி|விநியோகம்)", r"கேஷ்பேக்",
]
_PROMISE_RE = re.compile("|".join(_PROMISE_PATTERNS), re.IGNORECASE)


def violates_no_promise(text: str) -> bool:
    return bool(_PROMISE_RE.search(unicodedata.normalize("NFKC", text)))


def guard_outgoing(text: str, fallback: str) -> tuple[str, bool]:
    """Return (text_to_send, was_blocked). A message that names money promises is replaced."""
    if violates_no_promise(text):
        return fallback, True
    return text, False
