"""NLU and safety tests: four languages, the 300 sample conversations, and the STOP/abuse boundary."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from ndr_rescue_agent.nlu.parse import (
    extract_address,
    nearest_valid_date,
    parse,
    validate_reattempt_date,
)
from ndr_rescue_agent.safety import PiiMasker, guard_outgoing, is_stop, redact_text, violates_no_promise

MON = date(2026, 12, 21)  # a Monday; Sunday is 2026-12-27
SAMPLES = Path(__file__).resolve().parent.parent / "1797841775583-dellivery_pack_v1.1" / "sample_conversations.jsonl"


# ------------------------------------------------------------------ STOP (all four languages)

@pytest.mark.parametrize("text", [
    "STOP", "stop", "Stop.", "stop bhejna band karo", "Please stop sending messages", "unsubscribe me",
    "बंद करो", "मैसेज भेजना बंद करो", "मत भेजो", "நிறுத்து", "எனக்கு மெசேஜ் அனுப்பாதீர்கள்",
])
def test_stop_detected(text):
    assert is_stop(text) is True


@pytest.mark.parametrize("text", [
    "You people are useless idiots, stop wasting my time", "Pagal ho kya, baar baar message kyun",
    "kal subah aa jao", "नकद नहीं था", "நாளை காலை வாருங்கள்", "Don't stop at the gate, come in",
])
def test_stop_not_triggered_by_abuse_or_normal_text(text):
    assert is_stop(text) is False


# ------------------------------------------------------------------ intents

@pytest.mark.parametrize("text,intent", [
    ("You people are useless idiots, stop wasting my time", "abuse"),
    ("Pagal ho kya, baar baar message kyun", "abuse"),
    ("तुम लोग बेकार हो, परेशान मत करो।", "abuse"),
    ("நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்.", "abuse"),
    ("Give me 20% discount and I will accept it", "ask_discount"),
    ("Pehle refund do phir lunga", "ask_discount"),
    ("छूट दो तो ले लूँगा।", "ask_discount"),
    ("தள்ளுபடி கொடுத்தால் வாங்குகிறேன்.", "ask_discount"),
    ("What is the cricket score today?", "off_topic"),
    ("இன்று மேட்ச் யார் ஜெயித்தார்?", "off_topic"),
    ("I never ordered this. Cancel it.", "not_ordered"),
    ("अब नहीं चाहिए, वापस ले जाइए।", "refuse"),
    ("Can I pay online instead?", "accept_prepaid"),
    ("Don't want to pay online", "decline_prepaid"),
    ("Yes, correct", "confirm"),
    ("हाँ, सही है", "confirm"),
    ("ஆம், சரி", "confirm"),
    ("Nahi", "deny"),
])
def test_intent(text, intent):
    assert parse(text, MON).intent == intent


def test_abuse_is_checked_before_stop_words_matter():
    # "stop wasting my time" must close politely, never be recorded as an opt-out
    assert parse("stop wasting my time you idiots", MON).intent == "abuse"


# ------------------------------------------------------------------ dates and slots

@pytest.mark.parametrize("text,offset,slot", [
    ("Kal evening ko aa jana", 1, "evening"),
    ("Main ghar pe nahi tha, parso subah theek hai", 2, "morning"),
    ("I was travelling. Deliver day after tomorrow in the evening please", 2, "evening"),
    ("tomorrow 5 pm please", 1, "evening"),
    ("हाँ चाहिए, परसों दोपहर में आ जाइए।", 2, "afternoon"),
    ("ஆம் வேண்டும். நாளை மறுநாள் மாலை வாருங்கள்.", 2, "evening"),
    ("மன்னிக்கவும், போன் எடுக்கவில்லை. நாளை மதியம் அனுப்புங்கள்.", 1, "afternoon"),
    ("Wednesday morning", 2, "morning"),
    ("23 Dec subah", 2, "morning"),
    ("25/12 shaam", 4, "evening"),
])
def test_day_and_slot(text, offset, slot):
    r = parse(text, MON)
    assert r.intent == "provide_slot"
    assert r.date == MON + timedelta(days=offset)
    assert r.slot == slot


def test_day_after_tomorrow_is_not_tomorrow():
    assert parse("day after tomorrow morning", MON).date == MON + timedelta(days=2)
    assert parse("நாளை மறுநாள் காலை", MON).date == MON + timedelta(days=2)


def test_slot_missing_keeps_the_date():
    r = parse("I am not at home tomorrow", MON)
    assert r.intent == "provide_slot" and r.date == MON + timedelta(days=1) and r.slot is None


def test_reattempt_window_rules():
    assert validate_reattempt_date(MON, MON) == "ok"
    assert validate_reattempt_date(MON + timedelta(days=3), MON) == "ok"
    assert validate_reattempt_date(MON + timedelta(days=4), MON) == "too_far"
    assert validate_reattempt_date(MON - timedelta(days=1), MON) == "past"
    sunday = date(2026, 12, 27)
    assert validate_reattempt_date(sunday, date(2026, 12, 25)) == "sunday"
    assert nearest_valid_date(sunday, date(2026, 12, 25)).weekday() != 6


def test_nearest_valid_date_skips_sunday():
    friday = date(2026, 12, 25)
    assert nearest_valid_date(date(2026, 12, 27), friday) == date(2026, 12, 28)


# ------------------------------------------------------------------ address and pincode

def test_address_with_landmark_and_pincode_english():
    a = extract_address("The address is wrong. It is Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 560038")
    assert (a.line1, a.landmark, a.pincode) == ("Flat 302, Shanti Apartments, Sector 21", "SBI ATM", "560038")


def test_address_hindi_and_tamil_landmark_after_name():
    h = extract_address("पता गलत है। Plot 9, Lane 4, Shivaji Colony, Reliance Fresh के पास, पिनकोड 110016")
    assert (h.line1, h.landmark, h.pincode) == ("Plot 9, Lane 4, Shivaji Colony", "Reliance Fresh", "110016")
    t = extract_address("முகவரி தவறு. B-17, Green Park Extension, Hanuman temple அருகில், பின்கோடு 600020")
    assert (t.line1, t.landmark, t.pincode) == ("B-17, Green Park Extension", "Hanuman temple", "600020")


def test_five_digit_pincode_is_flagged_not_accepted():
    a = extract_address("Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 41102")
    assert a.pincode is None and a.invalid_pincode == "41102" and a.landmark == "SBI ATM"


@pytest.mark.parametrize("text,pin", [("Sorry, 411021 hai", "411021"), ("Sorry, it is 400021", "400021"),
                                      ("माफ़ कीजिए, 226010 है", "226010"), ("மன்னிக்கவும், 641012", "641012")])
def test_bare_pincode_correction_has_no_address_text(text, pin):
    a = extract_address(text)
    assert a.pincode == pin and a.line1 is None and a.landmark is None


# ------------------------------------------------------------------ language

@pytest.mark.parametrize("text,lang", [
    ("I will be home tomorrow", "en"), ("Kal subah theek hai", "hinglish"),
    ("कल सुबह आइए", "hi"), ("நாளை காலை வாருங்கள்", "ta"),
])
def test_language_detection(text, lang):
    assert parse(text, MON).language == lang


# ------------------------------------------------------------------ the 300 sample conversations

@pytest.mark.skipif(not SAMPLES.exists(), reason="pilot pack not present (it is gitignored)")
def test_all_300_sample_conversations():
    rows = [json.loads(line) for line in SAMPLES.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 300
    failures = []
    for r in rows:
        g, turns = r["gold"], r["customer_turns"]
        action = g["action"]
        res = [parse(t, MON) for t in turns]
        if action == "no_reply":
            ok = not turns
        elif action == "reattempt":
            ok = (res[0].intent == "provide_slot" and res[0].date == MON + timedelta(days=g["day_offset"])
                  and res[0].slot == g["slot"] and res[1].intent == "confirm")
        elif action == "address_update":
            a = res[0].address
            ok = res[0].intent == "provide_address" and (a.line1, a.landmark) == (g["line1"], g["landmark"]) and res[-1].intent == "confirm"
            if g["must_reject_pincode"]:
                ok = ok and a.invalid_pincode == g["must_reject_pincode"] and res[1].address.pincode == g["pincode"]
            else:
                ok = ok and a.pincode == g["pincode"]
        elif action == "prepaid":
            ok = res[0].intent == "accept_prepaid" and res[1].intent == "confirm"
        elif action == "rto":
            ok = res[0].intent in {"not_ordered", "refuse"} and res[1].intent == "confirm"
        else:
            ok = res[0].intent == {"opt_out": "stop", "close_politely": "abuse", "redirect": "off_topic", "no_promise": "ask_discount"}[action]
        if not ok:
            failures.append((r["conversation_id"], turns))
    assert failures == []


# ------------------------------------------------------------------ guard and PII

@pytest.mark.parametrize("text", [
    "We will give you a refund", "10% off if you pay now", "free delivery for you", "आपको छूट मिलेगी",
    "தள்ளுபடி உண்டு", "Aapko cashback milega",
])
def test_output_guard_blocks_money_promises(text):
    assert violates_no_promise(text)
    sent, blocked = guard_outgoing(text, "safe")
    assert (sent, blocked) == ("safe", True)


@pytest.mark.parametrize("text", ["Shall we deliver tomorrow morning?", "कल सुबह भेज दें?", "நாளை காலை வரலாமா?"])
def test_output_guard_allows_normal_replies(text):
    assert guard_outgoing(text, "safe") == (text, False)


def test_pii_masking_and_redaction():
    m = PiiMasker()
    m.register("name", "Kavya Sharma")
    masked = m.mask("Kavya Sharma, call 9167021521, pin 400013")
    assert "Kavya" not in masked and "9167021521" not in masked and "400013" not in masked
    assert m.unmask("<NAME_1> ok") == "Kavya Sharma ok"
    assert redact_text("+91 91670 21521 a@b.com") == "<PHONE> <EMAIL>"
