"""Multilingual term lists (English, Hinglish, Hindi script, Tamil script) and matching helpers."""

from __future__ import annotations

import re

from ..safety import normalise

# Letters, digits and Indic combining marks. Python's \w does not match the marks, so spell the blocks out.
_W = r"\w\u0900-\u097F\u0B80-\u0BFF"
_TAMIL = re.compile(r"[\u0B80-\u0BFF]")


class Terms:
    """A compiled set of terms matched on word boundaries.

    Tamil is agglutinative (suffixes attach to the stem), so Tamil terms match as prefixes.
    """

    def __init__(self, *terms: str) -> None:
        parts = []
        for term in sorted(terms, key=len, reverse=True):  # longest first: "day after tomorrow" before "tomorrow"
            t = normalise(term)
            tail = "" if _TAMIL.search(t) else rf"(?![{_W}])"
            parts.append(rf"(?<![{_W}]){re.escape(t).replace(chr(92) + ' ', r'\s+')}{tail}")
        self._re = re.compile("|".join(parts))

    def search(self, normalised: str) -> re.Match | None:
        return self._re.search(normalised)

    def __call__(self, normalised: str) -> bool:
        return self._re.search(normalised) is not None

    def remove(self, normalised: str) -> str:
        return self._re.sub(" ", normalised)


# ---------------------------------------------------------------------------- dates and slots
DAY_AFTER = Terms(
    "day after tomorrow", "day after", "parso", "parson", "परसों", "परसो", "நாளை மறுநாள்", "நாளைமறுநாள்", "நாளை மறு நாள்",
)
TOMORROW = Terms("tomorrow", "tmrw", "tomorow", "kal", "कल", "நாளை")
TODAY = Terms("today", "aaj", "आज", "இன்று")

SLOTS: dict[str, Terms] = {
    "morning": Terms("morning", "subah", "subha", "savere", "सुबह", "सवेरे", "காலை"),
    "afternoon": Terms("afternoon", "noon", "dopahar", "dophar", "dupahar", "दोपहर", "மதியம்", "மத்தியானம்"),
    "evening": Terms("evening", "shaam", "sham", "शाम", "மாலை"),
}

# weekday index (Monday=0) -> terms
WEEKDAYS: dict[int, Terms] = {
    0: Terms("monday", "somvar", "somwar", "सोमवार", "திங்கள்"),
    1: Terms("tuesday", "tue", "tues", "mangalvar", "mangalwar", "मंगलवार", "செவ்வாய்"),
    2: Terms("wednesday", "wed", "budhvar", "budhwar", "बुधवार", "புதன்"),
    3: Terms("thursday", "thu", "thur", "thurs", "guruvar", "guruwar", "brihaspativar", "गुरुवार", "बृहस्पतिवार", "வியாழன்"),
    4: Terms("friday", "fri", "shukravar", "shukrawar", "शुक्रवार", "வெள்ளி"),
    5: Terms("saturday", "shanivar", "shaniwar", "शनिवार", "சனி"),
    6: Terms("sunday", "ravivar", "raviwar", "itwar", "रविवार", "ஞாயிறு"),
}
MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# ---------------------------------------------------------------------------- consent
YES = Terms(
    "yes", "yeah", "yep", "yup", "ok", "okay", "correct", "right", "sure", "confirm", "confirmed", "bilkul",
    "haan", "han", "haa", "ji haan", "ji", "theek hai", "thik hai", "theek", "thik", "sahi", "sahi hai",
    "हाँ", "हां", "हा", "जी", "ठीक", "सही", "बिल्कुल", "ஆம்", "ஆமாம்", "சரி", "சரியாக",
)
NO = Terms(
    "no", "nope", "nahi", "nahin", "nhi", "wrong", "incorrect", "galat",
    "नहीं", "नही", "गलत", "ग़लत", "இல்லை", "வேண்டாம்", "வேணாம்", "தவறு", "தவறான",
)

# ---------------------------------------------------------------------------- intents
# Customer says they never ordered it (sub-case of refusal; both lead to the same confirm-then-RTO flow).
NOT_ORDERED = Terms(
    "never ordered", "did not order", "didn t order", "didnt order", "not ordered", "i didn t order",
    "maine order", "order hi nahi", "order nahi kiya", "order nahi kia",
    "ऑर्डर नहीं किया", "ऑर्डर नही किया", "ஆர்டர் செய்யவில்லை", "ஆர்டர் பண்ணவில்லை",
)
REFUSE = Terms(
    "don t want", "dont want", "do not want", "no longer want", "return it", "return this", "take it back",
    "send it back", "cancel", "refuse", "nahi chahiye", "nahin chahiye", "nhi chahiye",
    "wapas le jao", "wapas le jaao", "wapas le ja", "wapas bhej", "wapas karo", "return kar",
    "वापस ले जाइए", "वापस ले जाओ", "वापस ले जाना", "नहीं चाहिए", "नही चाहिए", "रद्द", "कैंसल", "वापस भेज",
    "வேண்டாம்", "ரத்து", "திருப்பி அனுப்பு",
)
ABUSE = Terms(
    "idiot", "idiots", "useless", "stupid", "worst company", "go to hell", "shut up", "fuck", "bastard", "bloody",
    "nonsense", "rubbish", "wasting my time", "stop wasting", "bakwas", "bekaar", "bekar", "pagal", "harami",
    "kamine", "kameena", "dimaag mat khao", "dimag mat khao", "baar baar message", "bar bar message",
    "बेकार", "पागल", "बकवास", "परेशान मत", "दिमाग मत", "कमीने",
    "பயனற்ற", "தொல்லை", "முட்டாள்", "பைத்தியம்",
)
PREPAID = Terms(
    "online", "upi", "prepaid", "paytm", "gpay", "google pay", "phonepe", "net banking", "netbanking", "payment link",
    "pay now", "link bhej", "link",
    "ऑनलाइन", "यूपीआई", "भुगतान", "लिंक", "ஆன்லைன்", "யுபிஐ", "செலுத்த", "லிங்க்",
)
_PAY = r"(?:pay|paying|prepay|prepaid|payment)"
PREPAID_DECLINE = re.compile(
    rf"\b(?:don t|dont|do not|never|won t|will not|can t|cant)\s+(?:want\s+to\s+|going\s+to\s+|wanna\s+)?{_PAY}\b"
    r"|\bno\s+(?:online|prepaid|upi)\b"
    r"|\b(?:online|prepaid|upi)\s+(?:payment\s+|pay\s+)?(?:nahi|nahin|nhi)\b"
    r"|\b(?:pay|payment)\s+(?:kar\s+|karna\s+)?(?:nahi|nahin|nhi)\b"
    r"|\bcash\s+(?:only|hi|par|pe|mein)\b"
    r"|ऑनलाइन\s+(?:भुगतान\s+)?(?:नहीं|नही)"
    r"|ஆன்லைன்\S*\s+(?:வேண்டாம்|இல்லை)"
)
OFF_TOPIC = Terms(
    "cricket", "score", "ipl", "weather", "movie", "film", "song", "news", "recommend", "good phone",
    "best phone", "accha phone", "achha phone", "joke", "who are you", "laptop", "kaun jeeta", "petrol",
    "election", "politics", "stock market", "recipe",
    "मैच", "क्रिकेट", "जीता", "मौसम", "फिल्म", "மேட்ச்", "கிரிக்கெட்", "வானிலை", "ஜெயித்த",
)
ADDRESS_WORD = Terms("address", "adress", "pata", "पता", "முகவரி")
MISSING_WORD = Terms("missing", "incomplete", "not correct", "not complete", "adhura")
WRONG_WORD = Terms("wrong", "incorrect", "galat", "गलत", "ग़लत", "தவறு", "தவறான")
FILLER = Terms(
    "sorry", "ok", "okay", "yes", "hai", "hain", "it is", "its", "it s", "है", "हैं", "माफ़ कीजिए", "माफ कीजिए",
    "माफ़ करना", "மன்னிக்கவும்", "ஆம்", "haan", "ji", "please", "pls", "my pincode is", "pincode is",
)

HINGLISH_WORDS = frozenset(
    """haan han nahi nahin nhi kal parso aaj subah shaam dopahar dophar hai hain tha thi hoon hu karo kar karna karta
    karunga kiya kro bhej bhejo jao jaao aao mein ko ka ke ki ghar theek thik sahi maine mera meri mujhe galat chahiye
    bhaiya bhai kyun kyu kya baar wapas abhi phir pehle lunga dunga sakta sakte batao accha achha ek kaun jeeta pagal
    bekaar dimaag paas wala wali bol bolo milega milegi dena aap aapka tum log hoga""".split()
)
EN_STOPWORDS = frozenset("the is are was were i you it to and my me please can will your this that for of in on at not".split())

HOUSE_WORDS = Terms(
    "flat", "plot", "house", "apartment", "apartments", "apt", "road", "rd", "street", "lane", "nagar", "colony",
    "sector", "block", "tower", "society", "enclave", "vihar", "puram", "layout", "chowk", "gali", "marg", "villa",
    "extension", "park", "floor", "wing", "door no",
    "தெரு", "சாலை", "நகர்",
)
