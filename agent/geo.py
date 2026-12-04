"""Which country does a Facebook group/page belong to?

Pure rules, no browser and no AI. Evidence, strongest first:
1. the Location / Address shown on the About page
2. a phone number's country code (or a country web address)
3. the country, a city or a clear marker in the NAME
4. the same in the description / About text

When a country was asked for, a source is kept only when there is proof for
that country. Another country, several countries without a clear winner, or no
proof at all means it is skipped.
"""
import re

# Words that exist in two countries (Hyderabad, Punjab, Kashmir, "Rs") are left out on purpose.
_COUNTRIES = {
    "india": ("India", "91", (
        "india", "indian", "indians", "bharat", "hindustan", "भारत", "🇮🇳", "₹", "inr", "nifty", "sensex",
        "maharashtra", "gujarat", "gujarati", "karnataka", "tamil nadu", "tamilnadu", "kerala", "rajasthan",
        "bihar", "uttar pradesh", "madhya pradesh", "west bengal", "haryana", "telangana", "andhra pradesh",
        "odisha", "jharkhand", "assam", "uttarakhand", "chhattisgarh",
    ), ("mumbai", "delhi", "bangalore", "bengaluru", "pune", "chennai", "kolkata", "ahmedabad", "jaipur",
        "surat", "lucknow", "indore", "nagpur", "noida", "gurgaon", "gurugram", "chandigarh", "kanpur",
        "patna", "bhopal", "vadodara", "rajkot", "nashik", "coimbatore", "kochi", "visakhapatnam",
        "ludhiana", "varanasi")),
    "pakistan": ("Pakistan", "92", (
        "pakistan", "pakistani", "pakistanis", "پاکستان", "🇵🇰", "pkr", "psx", "kse", "sindh", "balochistan",
        "khyber pakhtunkhwa",
    ), ("karachi", "lahore", "islamabad", "rawalpindi", "faisalabad", "multan", "peshawar", "quetta",
        "sialkot", "gujranwala")),
    "bangladesh": ("Bangladesh", "880", ("bangladesh", "bangladeshi", "বাংলাদেশ", "🇧🇩", "bdt"),
                   ("dhaka", "chittagong", "chattogram", "sylhet", "khulna", "rajshahi")),
    "nepal": ("Nepal", "977", ("nepal", "nepali", "nepalese", "🇳🇵", "nepse"), ("kathmandu", "pokhara")),
    "sri lanka": ("Sri Lanka", "94", ("sri lanka", "srilanka", "sri lankan", "🇱🇰", "lkr"), ("colombo", "kandy")),
    "uae": ("UAE", "971", ("uae", "united arab emirates", "emirates", "🇦🇪", "aed"),
            ("dubai", "abu dhabi", "sharjah", "ajman")),
    "saudi arabia": ("Saudi Arabia", "966", ("saudi", "saudi arabia", "ksa", "🇸🇦"),
                     ("riyadh", "jeddah", "dammam")),
    "qatar": ("Qatar", "974", ("qatar", "🇶🇦"), ("doha",)),
    "united kingdom": ("United Kingdom", "44", ("united kingdom", "uk", "british", "england", "scotland", "🇬🇧"),
                       ("london", "manchester", "birmingham", "glasgow", "leeds", "liverpool")),
    "usa": ("USA", "1", ("usa", "u.s.a", "united states", "american", "🇺🇸"),
            ("new york", "los angeles", "chicago", "houston", "dallas", "san francisco", "miami")),
    "canada": ("Canada", "1", ("canada", "canadian", "🇨🇦"), ("toronto", "vancouver", "montreal", "calgary", "ottawa")),
    "australia": ("Australia", "61", ("australia", "australian", "🇦🇺"), ("sydney", "melbourne", "brisbane", "perth")),
    "nigeria": ("Nigeria", "234", ("nigeria", "nigerian", "naija", "🇳🇬"), ("lagos", "abuja", "ibadan")),
    "kenya": ("Kenya", "254", ("kenya", "kenyan", "🇰🇪"), ("nairobi", "mombasa")),
    "south africa": ("South Africa", "27", ("south africa", "south african", "🇿🇦"),
                     ("johannesburg", "cape town", "durban", "pretoria")),
    "ghana": ("Ghana", "233", ("ghana", "ghanaian", "🇬🇭"), ("accra", "kumasi")),
    "egypt": ("Egypt", "20", ("egypt", "egyptian", "مصر", "🇪🇬"), ("cairo", "alexandria")),
    "philippines": ("Philippines", "63", ("philippines", "filipino", "pinoy", "🇵🇭"), ("manila", "cebu", "davao")),
    "indonesia": ("Indonesia", "62", ("indonesia", "indonesian", "🇮🇩"), ("jakarta", "surabaya", "bandung")),
    "malaysia": ("Malaysia", "60", ("malaysia", "malaysian", "🇲🇾"), ("kuala lumpur", "johor", "penang")),
    "singapore": ("Singapore", "65", ("singapore", "singaporean", "🇸🇬"), ()),
    "afghanistan": ("Afghanistan", "93", ("afghanistan", "afghan", "🇦🇫"), ("kabul",)),
    "turkey": ("Turkey", "90", ("turkey", "türkiye", "turkish", "🇹🇷"), ("istanbul", "ankara")),
    "germany": ("Germany", "49", ("germany", "german", "deutschland", "🇩🇪"), ("berlin", "munich", "hamburg")),
}

_ALIASES = {
    "bharat": "india", "hindustan": "india", "pak": "pakistan", "u.a.e": "uae", "united arab emirates": "uae",
    "uk": "united kingdom", "england": "united kingdom", "great britain": "united kingdom",
    "us": "usa", "u.s": "usa", "u.s.a": "usa", "united states": "usa", "america": "usa",
    "united states of america": "usa", "ksa": "saudi arabia", "saudi": "saudi arabia",
    "srilanka": "sri lanka",
}


def resolve(text):
    """The country key for what the user typed ("" when nothing was typed).
    A country that is not in the table is matched by its typed name only."""
    key = " ".join((text or "").casefold().split()).strip(" .")
    return _ALIASES.get(key, key)


def label(key):
    return _COUNTRIES[key][0] if key in _COUNTRIES else key.title()


def cities(key, limit=8):
    """Biggest cities first: used to search city by city."""
    return [c.title() for c in _COUNTRIES[key][3][:limit]] if key in _COUNTRIES else []


def _has(text, term):
    if not term[0].isalnum():  # flags and currency signs
        return term in text
    if not term.isascii():
        return term in text
    return re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text) is not None


def mentions(text, target=""):
    """{country key: how many different markers of it appear in the text}"""
    low = (text or "").casefold()
    found = {}
    if not low:
        return found
    for key, (_name, _code, words, towns) in _COUNTRIES.items():
        n = sum(1 for t in (*words, *towns) if _has(low, t))
        if n:
            found[key] = n
    if target and target not in _COUNTRIES and _has(low, target):
        found[target] = 1
    return found


def contact_countries(text):
    """Countries proven by phone codes (+91 ...) or country web addresses."""
    found = set()
    low = (text or "").casefold()
    for m in re.finditer(r"(?<![\w+])\+\s?(\d[\d\s().-]{7,16}\d)", low):
        digits = re.sub(r"\D", "", m.group(1))
        if len(digits) < 9:
            continue
        for key, (_name, code, _w, _t) in _COUNTRIES.items():
            if code != "1" and digits.startswith(code):  # +1 is shared by USA and Canada
                found.add(key)
    if re.search(r"[a-z0-9-]\.co\.in\b", low):
        found.add("india")
    if re.search(r"[a-z0-9-]\.pk\b", low):
        found.add("pakistan")
    return found


_LOCATION_LABEL = re.compile(r"^(location|address)\b\s*:?\s*(.*)$", re.I)


def location_lines(about):
    """The text around the "Location" / "Address" label of an About page."""
    lines = [x.strip() for x in (about or "").splitlines() if x.strip()]
    out = []
    for i, line in enumerate(lines):
        m = _LOCATION_LABEL.match(line)
        if not m or len(line) > 160:
            continue
        # Facebook shows the value above or below the label, depending on the layout.
        near = [m.group(2)] + lines[max(0, i - 1):i] + lines[i + 1:i + 2]
        out += [x for x in near if x and len(x) <= 160]
    return out


def name_conflict(target, name):
    """Reason when the NAME alone already points to other countries only."""
    found = mentions(name, target)
    if found and target not in found:
        return f"other country: the name points to {', '.join(label(k) for k in found)}, not {label(target)}"
    return ""


def judge(target, name, card="", about=""):
    """(verdict, why) with verdict "yes", "other" or "unknown"."""
    want = label(target)

    def other(where, keys):
        return "other", f"other country: {where} points to {', '.join(label(k) for k in sorted(keys))}, not {want}"

    loc = mentions("\n".join(location_lines(about)), target)
    if target in loc:
        return "yes", f"location on the About page: {want}"
    if loc:
        return other("the location", loc)

    contact = contact_countries(f"{about}\n{card}")
    if target in contact:
        return "yes", f"phone or web address of {want}"
    if contact:
        return other("the phone or web address", contact)

    named = mentions(name, target)
    if list(named) == [target]:
        return "yes", f"the name points to {want}"
    if named and target not in named:
        return other("the name", named)

    text = mentions(f"{card}\n{about}", target)
    mine = text.pop(target, 0)
    if mine and mine > max(text.values(), default=0):
        return "yes", f"the description points to {want}"
    if text:
        return other("the description", text)
    if named:  # the name lists several countries and nothing settles it
        return other("the name", [k for k in named if k != target])
    return "unknown", f"country not confirmed: nothing shows it is from {want}"
