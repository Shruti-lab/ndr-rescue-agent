"""Reviewed reply templates (M3, M6): English, Hinglish, Hindi script, Tamil script.

The LLM never writes customer-facing text; every outgoing message comes from here and then passes the
output guard. No template may mention money promises (refund, discount, cashback, free delivery).
"""

from __future__ import annotations

import string

LANGS = ("en", "hinglish", "hi", "ta")

SLOT_NAMES = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}

_STOP_LINE = {
    "en": " Reply STOP to opt out.",
    "hinglish": " Band karne ke liye STOP likhein.",
    "hi": " बंद करने के लिए STOP लिखें।",
    "ta": " நிறுத்த STOP என்று அனுப்பவும்.",
}

_GREET = {
    "en": "Hi {name}, this is Dellivery. ",
    "hinglish": "Namaste {name}, main Dellivery se. ",
    "hi": "नमस्ते {name}, मैं Dellivery से हूँ। ",
    "ta": "வணக்கம் {name}, நான் Dellivery-யிலிருந்து. ",
}

# Brand tone "formal" (G2) changes only the greeting of opening messages.
_GREET_FORMAL = {
    "en": "Dear {name}, this is Dellivery. ",
    "hinglish": "Namaste {name} ji, main Dellivery se. ",
    "hi": "नमस्ते {name} जी, मैं Dellivery से हूँ। ",
    "ta": "வணக்கம் {name} அவர்களே, நான் Dellivery-யிலிருந்து. ",
}

_BODY: dict[str, dict[str, str]] = {
    "en": {
        "open_not_reachable": "We tried to deliver your {brand} order but could not reach you. Which day ({days}) and time (morning, afternoon or evening) suits you?",
        "open_future": "Your {brand} order is on hold as you asked us to come later. Which day ({days}) and time (morning, afternoon or evening) should we deliver?",
        "open_address_house": "We could not deliver your {brand} order because the house or flat number is missing. Please send your full address with house or flat number, a nearby landmark and the 6-digit pincode.",
        "open_address_landmark": "We could not find your address for your {brand} order. Please send your full address with a nearby landmark and the 6-digit pincode.",
        "open_address_pincode": "The pincode on your {brand} order does not match. Please send your full address with a nearby landmark and the correct 6-digit pincode.",
        "open_prepaid": "Your {brand} order of ₹{amount} could not be delivered as cash was not available. You can pay online instead and we will send you a payment link. Would you like that? (yes/no)",
        "open_refused": "Your {brand} order was refused at delivery. Do you still want it? If yes, tell us a day and time (morning, afternoon or evening). If not, tell us and we will arrange the return.",
        "open_not_ordered": "Your {brand} order was marked as not ordered by you. Do you want it delivered? If yes, tell us a day and time. If you did not order it, tell us and we will arrange the return.",
    },
    "hinglish": {
        "open_not_reachable": "Hum aapka {brand} ka order deliver karne aaye the par aapse baat nahi ho paayi. Kaunsa din ({days}) aur kaunsa time (subah, dopahar ya shaam) theek rahega?",
        "open_future": "Aapke kehne par aapka {brand} ka order rok diya gaya hai. Kaunse din ({days}) aur kaunse time (subah, dopahar ya shaam) deliver karein?",
        "open_address_house": "Aapke {brand} ke order ke address mein ghar ya flat number nahi mila. Kripya ghar/flat number, paas ka landmark aur 6 digit pincode ke saath poora address bhejein.",
        "open_address_landmark": "Aapke {brand} ke order ka address dhoondhna mushkil raha. Kripya paas ka landmark, poora address aur 6 digit pincode bhejein.",
        "open_address_pincode": "Aapke {brand} ke order ka pincode match nahi ho raha. Kripya poora address, paas ka landmark aur sahi 6 digit pincode bhejein.",
        "open_prepaid": "Aapka {brand} ka ₹{amount} ka order cash na hone ki wajah se deliver nahi ho paaya. Aap online pay kar sakte hain, hum aapko payment link bhej denge. Kya aap aisa karna chahenge? (haan/nahi)",
        "open_refused": "Aapka {brand} ka order delivery par wapas kar diya gaya tha. Kya aapko abhi bhi chahiye? Chahiye to din aur time (subah, dopahar ya shaam) bataiye, nahi to bataiye, hum wapas bhej denge.",
        "open_not_ordered": "Aapke {brand} ke order par 'order nahi kiya' likha hai. Kya aapko ye chahiye? Chahiye to din aur time bataiye. Agar aapne order nahi kiya tha to bataiye, hum wapas bhej denge.",
    },
    "hi": {
        "open_not_reachable": "हम आपका {brand} का ऑर्डर देने आए थे लेकिन आपसे संपर्क नहीं हो पाया। कौन सा दिन ({days}) और कौन सा समय (सुबह, दोपहर या शाम) ठीक रहेगा?",
        "open_future": "आपके कहने पर आपका {brand} का ऑर्डर रोका गया है। किस दिन ({days}) और किस समय (सुबह, दोपहर या शाम) डिलीवरी करें?",
        "open_address_house": "आपके {brand} के ऑर्डर के पते में मकान या फ्लैट नंबर नहीं मिला। कृपया मकान/फ्लैट नंबर, पास का लैंडमार्क और 6 अंकों के पिनकोड सहित पूरा पता भेजें।",
        "open_address_landmark": "आपके {brand} के ऑर्डर का पता ढूँढना मुश्किल रहा। कृपया पास का लैंडमार्क, पूरा पता और 6 अंकों का पिनकोड भेजें।",
        "open_address_pincode": "आपके {brand} के ऑर्डर का पिनकोड मेल नहीं खा रहा। कृपया पूरा पता, पास का लैंडमार्क और सही 6 अंकों का पिनकोड भेजें।",
        "open_prepaid": "आपका {brand} का ₹{amount} का ऑर्डर नकद न होने के कारण डिलीवर नहीं हो सका। आप ऑनलाइन भुगतान कर सकते हैं, हम आपको पेमेंट लिंक भेज देंगे। क्या आप ऐसा करना चाहेंगे? (हाँ/नहीं)",
        "open_refused": "आपका {brand} का ऑर्डर डिलीवरी पर लौटा दिया गया था। क्या आपको अब भी चाहिए? चाहिए तो दिन और समय (सुबह, दोपहर या शाम) बताइए, नहीं तो बताइए, हम इसे वापस भेज देंगे।",
        "open_not_ordered": "आपके {brand} के ऑर्डर पर 'ऑर्डर नहीं किया' दर्ज है। क्या आपको यह चाहिए? चाहिए तो दिन और समय बताइए। अगर आपने ऑर्डर नहीं किया था तो बताइए, हम इसे वापस भेज देंगे।",
    },
    "ta": {
        "open_not_reachable": "உங்கள் {brand} ஆர்டரை டெலிவரி செய்ய வந்தோம், ஆனால் உங்களைத் தொடர்பு கொள்ள முடியவில்லை. எந்த நாள் ({days}) மற்றும் எந்த நேரம் (காலை, மதியம் அல்லது மாலை) வசதியாக இருக்கும்?",
        "open_future": "நீங்கள் கேட்டபடி உங்கள் {brand} ஆர்டர் நிறுத்தி வைக்கப்பட்டுள்ளது. எந்த நாள் ({days}) மற்றும் எந்த நேரம் (காலை, மதியம் அல்லது மாலை) டெலிவரி செய்யலாம்?",
        "open_address_house": "உங்கள் {brand} ஆர்டரின் முகவரியில் வீடு/பிளாட் எண் இல்லை. வீடு/பிளாட் எண், அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடுடன் முழு முகவரியை அனுப்பவும்.",
        "open_address_landmark": "உங்கள் {brand} ஆர்டரின் முகவரியைக் கண்டுபிடிக்க முடியவில்லை. அருகிலுள்ள அடையாளம், முழு முகவரி மற்றும் 6 இலக்க பின்கோடை அனுப்பவும்.",
        "open_address_pincode": "உங்கள் {brand} ஆர்டரின் பின்கோடு பொருந்தவில்லை. முழு முகவரி, அருகிலுள்ள அடையாளம் மற்றும் சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
        "open_prepaid": "உங்கள் {brand} ஆர்டர் (₹{amount}) பணம் இல்லாததால் டெலிவரி செய்ய முடியவில்லை. நீங்கள் ஆன்லைனில் செலுத்தலாம், நாங்கள் பணம் செலுத்தும் லிங்க் அனுப்புவோம். விருப்பமா? (ஆம்/இல்லை)",
        "open_refused": "உங்கள் {brand} ஆர்டர் டெலிவரியின் போது மறுக்கப்பட்டது. இன்னும் வேண்டுமா? வேண்டுமெனில் நாள் மற்றும் நேரத்தை (காலை, மதியம் அல்லது மாலை) சொல்லுங்கள். இல்லையெனில் சொல்லுங்கள், திருப்பி அனுப்புகிறோம்.",
        "open_not_ordered": "உங்கள் {brand} ஆர்டர் 'ஆர்டர் செய்யவில்லை' எனப் பதிவாகியுள்ளது. வேண்டுமா? வேண்டுமெனில் நாள் மற்றும் நேரத்தைச் சொல்லுங்கள். நீங்கள் ஆர்டர் செய்யவில்லை என்றால் சொல்லுங்கள், திருப்பி அனுப்புகிறோம்.",
    },
}

_PLAIN: dict[str, dict[str, str]] = {
    "en": {
        "ask_day": "Which day would you like the delivery? We can deliver on: {days}.",
        "ask_slot": "Which time suits you: morning, afternoon or evening?",
        "ask_day_slot": "Please tell us the day ({days}) and the time (morning, afternoon or evening).",
        "date_invalid": "Sorry, we cannot deliver on that day. We can deliver on: {days}. Which day and time suits you?",
        "confirm_reattempt": "Please confirm: delivery on {date} in the {slot}. Reply YES to confirm, or tell us another day.",
        "confirm_reattempt_sunday": "We do not deliver on Sundays, so we can come on {date} in the {slot}. Reply YES to confirm, or tell us another day.",
        "done_reattempt": "Done! Your delivery is scheduled for {date} in the {slot}. Please keep your phone on. Thank you!",
        "ask_address": "Please send your full address with house or flat number, a nearby landmark and the 6-digit pincode.",
        "ask_line1": "Please send your house or flat number and street or area.",
        "ask_landmark": "Please share a nearby landmark.",
        "ask_pincode": "Please share the 6-digit pincode.",
        "bad_pincode_format": "That pincode looks incomplete. A pincode has 6 digits. Please send it again.",
        "pincode_invalid": "We could not find that pincode. Please check and send the correct 6-digit pincode.",
        "pincode_unserviceable": "Sorry, we do not deliver to that pincode right now. Please share another pincode where you can receive the order, or tell us if you want it returned.",
        "landmark_part": "near {landmark}",
        "confirm_address": "Please confirm your address: {line1}, {landmark_part}pincode {pincode}. Reply YES to confirm, or send the correct details.",
        "done_address": "Your address is updated. Which day ({days}) and time (morning, afternoon or evening) should we deliver?",
        "done_address_slot": "Your address is updated.",
        "ask_prepaid": "Would you like to pay online? We will send you a payment link. Please reply YES or NO.",
        "confirm_prepaid": "Please confirm: switch this order to online payment. We will send you a payment link. Reply YES to confirm.",
        "done_prepaid": "Done! Your order is switched to online payment and a payment link is on its way to you. Thank you!",
        "ask_refusal": "Do you want the order delivered? Tell us a day and time, or tell us if you want it returned.",
        "confirm_rto": "Please confirm: we will return this order to the seller and the delivery will be cancelled. Reply YES to confirm, or tell us a day and time if you would like it delivered.",
        "done_rto": "Understood. We have marked your order for return. Thank you for letting us know.",
        "no_promise": "Sorry, we are not able to change the price or add any extra benefits. We can still deliver your order again or arrange a return. Which would you prefer?",
        "redirect_prefix": "Sorry, I can only help with your delivery. ",
        "clarify_prefix": "Sorry, I did not understand. ",
        "abuse_close": "We are sorry for the trouble. We will stop messaging here and our support team will contact you. Thank you.",
        "stop_ack": "You have been unsubscribed. We will not message you again.",
        "reminder": "Hi {name}, a gentle reminder about your {brand} order. Please reply to this message so we can sort out your delivery. Reply STOP to opt out.",
        "handoff": "Thank you. Our support team will contact you shortly to help with your order.",
        "write_pending": "We are confirming this with our delivery team. You will get an update soon.",
        "write_rejected": "Sorry, that could not be booked. Please choose another day and time.",
        "confirm_no": "No problem. Please tell us again what you would like.",
        "resolved_ack": "Your request is already noted. If you want to change the day or time, please tell us.",
    },
    "hinglish": {
        "ask_day": "Aap kis din delivery chahte hain? Hum in dino deliver kar sakte hain: {days}.",
        "ask_slot": "Kaunsa time theek rahega: subah, dopahar ya shaam?",
        "ask_day_slot": "Kripya din ({days}) aur time (subah, dopahar ya shaam) bataiye.",
        "date_invalid": "Maaf kijiye, us din delivery nahi ho sakti. Hum in dino deliver kar sakte hain: {days}. Kaunsa din aur time theek rahega?",
        "confirm_reattempt": "Kripya confirm karein: {date} ko {slot} delivery. Confirm karne ke liye YES likhein, ya doosra din bataiye.",
        "confirm_reattempt_sunday": "Hum Sunday ko delivery nahi karte, isliye {date} ko {slot} aa sakte hain. Confirm karne ke liye YES likhein, ya doosra din bataiye.",
        "done_reattempt": "Ho gaya! Aapki delivery {date} ko {slot} ke liye schedule ho gayi hai. Kripya phone on rakhein. Dhanyavaad!",
        "ask_address": "Kripya ghar/flat number, paas ka landmark aur 6 digit pincode ke saath poora address bhejein.",
        "ask_line1": "Kripya ghar ya flat number aur gali ya area bhejein.",
        "ask_landmark": "Kripya paas ka koi landmark bataiye.",
        "ask_pincode": "Kripya 6 digit ka pincode bataiye.",
        "bad_pincode_format": "Ye pincode adhura lag raha hai. Pincode 6 digit ka hota hai. Kripya dobara bhejein.",
        "pincode_invalid": "Hamein ye pincode nahi mila. Kripya check karke sahi 6 digit pincode bhejein.",
        "pincode_unserviceable": "Maaf kijiye, hum abhi is pincode par deliver nahi karte. Kripya koi doosra pincode bataiye jahan aap order le sakein, ya bataiye ki order wapas bhejna hai.",
        "landmark_part": "{landmark} ke paas, ",
        "confirm_address": "Kripya apna address confirm karein: {line1}, {landmark_part}pincode {pincode}. Confirm karne ke liye YES likhein, ya sahi details bhejein.",
        "done_address": "Aapka address update ho gaya hai. Kaunse din ({days}) aur kaunse time (subah, dopahar ya shaam) deliver karein?",
        "done_address_slot": "Aapka address update ho gaya hai.",
        "ask_prepaid": "Kya aap online pay karna chahenge? Hum aapko payment link bhej denge. Kripya YES ya NO likhein.",
        "confirm_prepaid": "Kripya confirm karein: is order ko online payment par switch karna hai. Hum aapko payment link bhej denge. Confirm karne ke liye YES likhein.",
        "done_prepaid": "Ho gaya! Aapka order online payment par switch ho gaya hai aur payment link aapko bheja ja raha hai. Dhanyavaad!",
        "ask_refusal": "Kya aap order deliver karwana chahte hain? Din aur time bataiye, ya bataiye ki wapas bhejna hai.",
        "confirm_rto": "Kripya confirm karein: hum ye order seller ko wapas bhej denge aur delivery cancel ho jayegi. Confirm karne ke liye YES likhein, ya deliver karwana ho to din aur time bataiye.",
        "done_rto": "Samajh gaye. Humne aapka order wapas bhejne ke liye mark kar diya hai. Bataane ke liye dhanyavaad.",
        "no_promise": "Maaf kijiye, hum price badal nahi sakte aur koi extra laabh nahi de sakte. Hum aapka order dobara deliver kar sakte hain ya wapas bhej sakte hain. Aap kya chahenge?",
        "redirect_prefix": "Maaf kijiye, main sirf aapki delivery mein madad kar sakta hoon. ",
        "clarify_prefix": "Maaf kijiye, main samajh nahi paaya. ",
        "abuse_close": "Pareshani ke liye khed hai. Hum yahin message karna band karte hain aur hamari support team aapse sampark karegi. Dhanyavaad.",
        "stop_ack": "Aapko unsubscribe kar diya gaya hai. Hum aapko dobara message nahi karenge.",
        "reminder": "Namaste {name}, aapke {brand} ke order ke baare mein ek chhota sa reminder. Kripya is message ka reply karein taaki hum delivery sort kar sakein. Band karne ke liye STOP likhein.",
        "handoff": "Dhanyavaad. Hamari support team aapse jaldi sampark karegi.",
        "write_pending": "Hum ise apni delivery team ke saath confirm kar rahe hain. Aapko jaldi update milega.",
        "write_rejected": "Maaf kijiye, ye book nahi ho paaya. Kripya doosra din aur time chuniye.",
        "confirm_no": "Koi baat nahi. Kripya dobara bataiye aap kya chahte hain.",
        "resolved_ack": "Aapki request note ho chuki hai. Din ya time badalna ho to bataiye.",
    },
    "hi": {
        "ask_day": "आप किस दिन डिलीवरी चाहते हैं? हम इन दिनों डिलीवर कर सकते हैं: {days}।",
        "ask_slot": "कौन सा समय ठीक रहेगा: सुबह, दोपहर या शाम?",
        "ask_day_slot": "कृपया दिन ({days}) और समय (सुबह, दोपहर या शाम) बताइए।",
        "date_invalid": "क्षमा कीजिए, उस दिन डिलीवरी नहीं हो सकती। हम इन दिनों डिलीवर कर सकते हैं: {days}। कौन सा दिन और समय ठीक रहेगा?",
        "confirm_reattempt": "कृपया पुष्टि करें: {date} को {slot} डिलीवरी। पुष्टि के लिए हाँ लिखें, या दूसरा दिन बताइए।",
        "confirm_reattempt_sunday": "हम रविवार को डिलीवरी नहीं करते, इसलिए {date} को {slot} आ सकते हैं। पुष्टि के लिए हाँ लिखें, या दूसरा दिन बताइए।",
        "done_reattempt": "हो गया! आपकी डिलीवरी {date} को {slot} के लिए तय हो गई है। कृपया फ़ोन चालू रखें। धन्यवाद!",
        "ask_address": "कृपया मकान/फ्लैट नंबर, पास का लैंडमार्क और 6 अंकों के पिनकोड सहित पूरा पता भेजें।",
        "ask_line1": "कृपया मकान या फ्लैट नंबर और गली या इलाका भेजें।",
        "ask_landmark": "कृपया पास का कोई लैंडमार्क बताइए।",
        "ask_pincode": "कृपया 6 अंकों का पिनकोड बताइए।",
        "bad_pincode_format": "यह पिनकोड अधूरा लग रहा है। पिनकोड 6 अंकों का होता है। कृपया दोबारा भेजें।",
        "pincode_invalid": "हमें यह पिनकोड नहीं मिला। कृपया जाँचकर सही 6 अंकों का पिनकोड भेजें।",
        "pincode_unserviceable": "क्षमा कीजिए, हम अभी इस पिनकोड पर डिलीवरी नहीं करते। कृपया कोई दूसरा पिनकोड बताइए जहाँ आप ऑर्डर ले सकें, या बताइए कि ऑर्डर वापस भेजना है।",
        "landmark_part": "{landmark} के पास, ",
        "confirm_address": "कृपया अपना पता पुष्ट करें: {line1}, {landmark_part}पिनकोड {pincode}। पुष्टि के लिए हाँ लिखें, या सही जानकारी भेजें।",
        "done_address": "आपका पता अपडेट हो गया है। किस दिन ({days}) और किस समय (सुबह, दोपहर या शाम) डिलीवरी करें?",
        "done_address_slot": "आपका पता अपडेट हो गया है।",
        "ask_prepaid": "क्या आप ऑनलाइन भुगतान करना चाहेंगे? हम आपको पेमेंट लिंक भेज देंगे। कृपया हाँ या नहीं लिखें।",
        "confirm_prepaid": "कृपया पुष्टि करें: इस ऑर्डर को ऑनलाइन भुगतान पर बदलना है। हम आपको पेमेंट लिंक भेज देंगे। पुष्टि के लिए हाँ लिखें।",
        "done_prepaid": "हो गया! आपका ऑर्डर ऑनलाइन भुगतान पर बदल दिया गया है और पेमेंट लिंक आपको भेजा जा रहा है। धन्यवाद!",
        "ask_refusal": "क्या आप ऑर्डर डिलीवर करवाना चाहते हैं? दिन और समय बताइए, या बताइए कि वापस भेजना है।",
        "confirm_rto": "कृपया पुष्टि करें: हम यह ऑर्डर विक्रेता को वापस भेज देंगे और डिलीवरी रद्द हो जाएगी। पुष्टि के लिए हाँ लिखें, या डिलीवरी चाहिए तो दिन और समय बताइए।",
        "done_rto": "समझ गए। हमने आपका ऑर्डर वापसी के लिए दर्ज कर दिया है। बताने के लिए धन्यवाद।",
        "no_promise": "क्षमा कीजिए, हम कीमत नहीं बदल सकते और कोई अतिरिक्त लाभ नहीं दे सकते। हम आपका ऑर्डर दोबारा डिलीवर कर सकते हैं या वापस भेज सकते हैं। आप क्या चाहेंगे?",
        "redirect_prefix": "क्षमा कीजिए, मैं केवल आपकी डिलीवरी में मदद कर सकता हूँ। ",
        "clarify_prefix": "क्षमा कीजिए, मैं समझ नहीं पाया। ",
        "abuse_close": "परेशानी के लिए खेद है। हम यहीं संदेश भेजना बंद करते हैं और हमारी सपोर्ट टीम आपसे संपर्क करेगी। धन्यवाद।",
        "stop_ack": "आपको सदस्यता से हटा दिया गया है। हम आपको दोबारा संदेश नहीं भेजेंगे।",
        "reminder": "नमस्ते {name}, आपके {brand} के ऑर्डर के बारे में एक छोटा सा रिमाइंडर। कृपया इस संदेश का जवाब दें ताकि हम डिलीवरी तय कर सकें। बंद करने के लिए STOP लिखें।",
        "handoff": "धन्यवाद। हमारी सपोर्ट टीम जल्द ही आपसे संपर्क करेगी।",
        "write_pending": "हम इसे अपनी डिलीवरी टीम के साथ पक्का कर रहे हैं। आपको जल्द अपडेट मिलेगा।",
        "write_rejected": "क्षमा कीजिए, यह बुक नहीं हो पाया। कृपया दूसरा दिन और समय चुनिए।",
        "confirm_no": "कोई बात नहीं। कृपया फिर से बताइए कि आप क्या चाहते हैं।",
        "resolved_ack": "आपका अनुरोध दर्ज हो चुका है। दिन या समय बदलना हो तो बताइए।",
    },
    "ta": {
        "ask_day": "எந்த நாளில் டெலிவரி வேண்டும்? இந்த நாட்களில் டெலிவரி செய்யலாம்: {days}.",
        "ask_slot": "எந்த நேரம் வசதியாக இருக்கும்: காலை, மதியம் அல்லது மாலை?",
        "ask_day_slot": "தயவுசெய்து நாள் ({days}) மற்றும் நேரத்தை (காலை, மதியம் அல்லது மாலை) சொல்லுங்கள்.",
        "date_invalid": "மன்னிக்கவும், அந்த நாளில் டெலிவரி செய்ய முடியாது. இந்த நாட்களில் செய்யலாம்: {days}. எந்த நாள் மற்றும் நேரம் வசதி?",
        "confirm_reattempt": "தயவுசெய்து உறுதிப்படுத்துங்கள்: {date} அன்று {slot} டெலிவரி. உறுதிப்படுத்த ஆம் என்று அனுப்பவும், அல்லது வேறு நாளைச் சொல்லுங்கள்.",
        "confirm_reattempt_sunday": "ஞாயிற்றுக்கிழமை டெலிவரி இல்லை, எனவே {date} அன்று {slot} வரலாம். உறுதிப்படுத்த ஆம் என்று அனுப்பவும், அல்லது வேறு நாளைச் சொல்லுங்கள்.",
        "done_reattempt": "முடிந்தது! உங்கள் டெலிவரி {date} அன்று {slot} நேரத்திற்கு திட்டமிடப்பட்டுள்ளது. தயவுசெய்து போனை ஆன் வைத்திருங்கள். நன்றி!",
        "ask_address": "வீடு/பிளாட் எண், அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடுடன் முழு முகவரியை அனுப்பவும்.",
        "ask_line1": "தயவுசெய்து வீடு அல்லது பிளாட் எண் மற்றும் தெரு அல்லது பகுதியை அனுப்பவும்.",
        "ask_landmark": "தயவுசெய்து அருகிலுள்ள ஒரு அடையாளத்தைச் சொல்லுங்கள்.",
        "ask_pincode": "தயவுசெய்து 6 இலக்க பின்கோடைச் சொல்லுங்கள்.",
        "bad_pincode_format": "இந்த பின்கோடு முழுமையாக இல்லை. பின்கோடு 6 இலக்கம் கொண்டது. மீண்டும் அனுப்பவும்.",
        "pincode_invalid": "இந்த பின்கோடு கிடைக்கவில்லை. சரிபார்த்து சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
        "pincode_unserviceable": "மன்னிக்கவும், இப்போது இந்த பின்கோடுக்கு டெலிவரி இல்லை. ஆர்டரைப் பெறக்கூடிய வேறு பின்கோடைச் சொல்லுங்கள், அல்லது திருப்பி அனுப்ப வேண்டுமா என்று சொல்லுங்கள்.",
        "landmark_part": "{landmark} அருகில், ",
        "confirm_address": "தயவுசெய்து உங்கள் முகவரியை உறுதிப்படுத்துங்கள்: {line1}, {landmark_part}பின்கோடு {pincode}. உறுதிப்படுத்த ஆம் என்று அனுப்பவும், அல்லது சரியான விவரங்களை அனுப்பவும்.",
        "done_address": "உங்கள் முகவரி புதுப்பிக்கப்பட்டது. எந்த நாள் ({days}) மற்றும் எந்த நேரம் (காலை, மதியம் அல்லது மாலை) டெலிவரி செய்யலாம்?",
        "done_address_slot": "உங்கள் முகவரி புதுப்பிக்கப்பட்டது.",
        "ask_prepaid": "ஆன்லைனில் பணம் செலுத்த விரும்புகிறீர்களா? நாங்கள் பணம் செலுத்தும் லிங்க் அனுப்புவோம். ஆம் அல்லது இல்லை என்று அனுப்பவும்.",
        "confirm_prepaid": "தயவுசெய்து உறுதிப்படுத்துங்கள்: இந்த ஆர்டரை ஆன்லைன் பணம் செலுத்தலுக்கு மாற்ற வேண்டும். நாங்கள் லிங்க் அனுப்புவோம். உறுதிப்படுத்த ஆம் என்று அனுப்பவும்.",
        "done_prepaid": "முடிந்தது! உங்கள் ஆர்டர் ஆன்லைன் பணம் செலுத்தலுக்கு மாற்றப்பட்டது, பணம் செலுத்தும் லிங்க் உங்களுக்கு அனுப்பப்படுகிறது. நன்றி!",
        "ask_refusal": "ஆர்டரை டெலிவரி செய்ய வேண்டுமா? நாள் மற்றும் நேரத்தைச் சொல்லுங்கள், அல்லது திருப்பி அனுப்ப வேண்டுமா என்று சொல்லுங்கள்.",
        "confirm_rto": "தயவுசெய்து உறுதிப்படுத்துங்கள்: இந்த ஆர்டரை விற்பனையாளருக்குத் திருப்பி அனுப்புவோம், டெலிவரி ரத்தாகும். உறுதிப்படுத்த ஆம் என்று அனுப்பவும், டெலிவரி வேண்டுமெனில் நாள் மற்றும் நேரத்தைச் சொல்லுங்கள்.",
        "done_rto": "புரிந்தது. உங்கள் ஆர்டரைத் திருப்பி அனுப்ப பதிவு செய்துள்ளோம். தெரிவித்ததற்கு நன்றி.",
        "no_promise": "மன்னிக்கவும், எங்களால் விலையை மாற்றவோ கூடுதல் சலுகைகளை வழங்கவோ முடியாது. உங்கள் ஆர்டரை மீண்டும் டெலிவரி செய்யலாம் அல்லது திருப்பி அனுப்பலாம். எதை விரும்புகிறீர்கள்?",
        "redirect_prefix": "மன்னிக்கவும், உங்கள் டெலிவரி தொடர்பாக மட்டுமே என்னால் உதவ முடியும். ",
        "clarify_prefix": "மன்னிக்கவும், எனக்குப் புரியவில்லை. ",
        "abuse_close": "சிரமத்திற்கு வருந்துகிறோம். இத்துடன் செய்திகளை நிறுத்துகிறோம், எங்கள் ஆதரவுக் குழு உங்களைத் தொடர்பு கொள்ளும். நன்றி.",
        "stop_ack": "நீங்கள் விலக்கப்பட்டீர்கள். இனி உங்களுக்குச் செய்தி அனுப்ப மாட்டோம்.",
        "reminder": "வணக்கம் {name}, உங்கள் {brand} ஆர்டர் பற்றிய சிறு நினைவூட்டல். டெலிவரியை முடிவு செய்ய இந்தச் செய்திக்குப் பதில் அனுப்பவும். நிறுத்த STOP என்று அனுப்பவும்.",
        "handoff": "நன்றி. எங்கள் ஆதரவுக் குழு விரைவில் உங்களைத் தொடர்பு கொள்ளும்.",
        "write_pending": "இதை எங்கள் டெலிவரி குழுவுடன் உறுதிப்படுத்துகிறோம். விரைவில் தகவல் தருவோம்.",
        "write_rejected": "மன்னிக்கவும், இதைப் பதிவு செய்ய முடியவில்லை. வேறு நாள் மற்றும் நேரத்தைத் தேர்ந்தெடுக்கவும்.",
        "confirm_no": "பரவாயில்லை. நீங்கள் என்ன விரும்புகிறீர்கள் என்று மீண்டும் சொல்லுங்கள்.",
        "resolved_ack": "உங்கள் கோரிக்கை ஏற்கனவே பதிவாகியுள்ளது. நாள் அல்லது நேரத்தை மாற்ற வேண்டுமெனில் சொல்லுங்கள்.",
    },
}

OPENING_KEYS = frozenset(_BODY["en"])


def _build(greet: dict[str, str]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for lang in LANGS:
        table = dict(_PLAIN[lang])
        for key, body in _BODY[lang].items():
            table[key] = greet[lang] + body + _STOP_LINE[lang]
        out[lang] = table
    return out


TEMPLATES = _build(_GREET)
TEMPLATES_FORMAL = _build(_GREET_FORMAL)


def render(lang: str, key: str, *, tone: str = "friendly", **kwargs: object) -> str:
    """Render a template; unknown languages fall back to English. Only opening messages differ by tone."""
    tables = TEMPLATES_FORMAL if tone == "formal" else TEMPLATES
    table = tables.get(lang) or tables["en"]
    return table[key].format(**kwargs)


def placeholders(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}
