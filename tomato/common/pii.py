"""PII redaction for English, Hindi and Hinglish text.

Runs before the provider call and before anything is logged. It deliberately does not
check the Aadhaar checksum: leaking a real number costs more than masking a fake one.
"""
import re
from collections import Counter

# Devanagari and full-width digits -> ASCII. Each maps 1:1, so match offsets stay valid.
_DIGITS = {ord(c): str(i % 10) for i, c in enumerate("०१२३४५६७८९０１２３４５６７８９")}
_DIGITS[ord("＠")] = "@"

_SEP = r"[\s.\-–—()\u200b\u200c\u200d\u00a0]"
# ASCII on purpose: Hindi text often touches the number with no space ("9876543210है").
_NOT_DIGIT_BEFORE = r"(?<![A-Za-z0-9_.])"
_NOT_DIGIT_AFTER = r"(?![A-Za-z0-9_])(?![.\-]\d)"

EMAIL = re.compile(r"[\w.+%\-]+@[\w\-]+(?:\.[\w\-]+)+", re.U)
UPI = re.compile(r"(?<![\w@])[\w.\-]{2,}@[a-z]{2,}(?![\w.@])", re.I)
EMAIL_SPOKEN = re.compile(
    r"[a-z0-9._%+\-]+\s*(?:\(at\)|\[at\]|\bat\b|एट|ऐट)\s*[a-z0-9\-]+\s*(?:\(dot\)|\[dot\]|\bdot\b|डॉट)\s*"
    r"(?:com|in|org|net|co|edu|gov|io|कॉम|इन)\b(?:\s*(?:\bdot\b|डॉट)\s*(?:in|इन))?", re.I)
PAN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{5}[\s\-]?[0-9]{4}[\s\-]?[A-Z](?![A-Za-z0-9])", re.I)
CARD = re.compile(_NOT_DIGIT_BEFORE + r"\d{4}[ \-]?\d{4}[ \-]?\d{4}[ \-]?\d{4}" + _NOT_DIGIT_AFTER)
AADHAAR = re.compile(_NOT_DIGIT_BEFORE + r"\d{4}[\s\-.]{0,2}\d{4}[\s\-.]{0,2}\d{4}" + _NOT_DIGIT_AFTER)
# Indian mobile, 10 digits starting 6-9 in any grouping, with optional +91 / 91 / 0.
PHONE_IN = re.compile(_NOT_DIGIT_BEFORE + r"(?:\(?\+?91\)?" + _SEP + r"{0,3}|0" + _SEP + r"?)?[6-9](?:" + _SEP + r"{0,2}\d){9}" + _NOT_DIGIT_AFTER)
PHONE_INTL = re.compile(r"(?<!\w)\+\d{1,3}(?:" + _SEP + r"{0,2}\d){7,12}" + _NOT_DIGIT_AFTER)
PHONE_LANDLINE = re.compile(_NOT_DIGIT_BEFORE + r"0\d{2,4}[\s\-]\d{6,8}" + _NOT_DIGIT_AFTER)
# Any 10-digit number that the text itself calls a phone number.
PHONE_CUED = re.compile(
    r"(?:\bph|\bmob|\btel|\bcell|phone|mobile|contact|call|whats\s?app|number|नंबर|नम्बर|फ़ोन|फोन|मोबाइल|मोबाईल)[^\d\n]{0,20}(\d(?:" + _SEP + r"{0,2}\d){9})" + _NOT_DIGIT_AFTER, re.I)

_WORD_DIGITS = {
    "शून्य": 0, "जीरो": 0, "ज़ीरो": 0, "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "छः": 6, "छे": 6,
    "सात": 7, "आठ": 8, "नौ": 9, "zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "shunya": 0, "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5,
    "chhah": 6, "chhe": 6, "che": 6, "saat": 7, "sat": 7, "aath": 8, "nau": 9, "double": None, "triple": None, "डबल": None,
}
_W = "|".join(sorted(map(re.escape, _WORD_DIGITS), key=len, reverse=True))
SPOKEN = re.compile(rf"(?<![\w\u0900-\u097f])(?:(?:{_W}|\d)[\s,\-]+){{7,}}(?:{_W}|\d)(?![\w\u0900-\u097f])", re.I)

# Names and addresses, only where the sentence says that is what they are.
NAME_HI = re.compile(r"(?:मेरा|मेरी|उनका|उसका)\s+(?:पूरा\s+)?नाम\s+([\u0900-\u097fA-Za-z]+(?:\s+[\u0900-\u097fA-Za-z]+){0,2}?)(?=\s+(?:है|हैं|हूँ)|[।,.\n]|$)")
NAME_HINGLISH = re.compile(r"\bmera\s+(?:pura\s+)?naam\s+([A-Za-z]+(?:\s+[A-Za-z]+){0,2}?)(?=\s+(?:hai|h)\b|[.,\n]|$)", re.I)
ADDRESS_HI = re.compile(r"(?:मेरा|घर\s+का|डिलीवरी\s+का)\s+(?:पता|एड्रेस)\s*(?:है|:)?\s*([^।\n]{6,120}?)(?=\s+है(?:\s|।|$)|[।\n]|$)")


def _spoken_len(s: str) -> int:
    n, mult = 0, 1
    for w in re.split(r"[\s,\-]+", s.lower()):
        if w in ("double", "डबल"):
            mult = 2
        elif w == "triple":
            mult = 3
        elif w.isdigit() or _WORD_DIGITS.get(w) is not None:
            n, mult = n + mult, 1
    return n


def _find(text: str):
    """Yield (start, end, label). Earlier rules win on overlap."""
    norm = text.translate(_DIGITS)
    for label, rx in (("EMAIL", EMAIL), ("EMAIL", EMAIL_SPOKEN), ("UPI", UPI), ("PAN", PAN), ("CARD", CARD)):
        for m in rx.finditer(norm):
            yield m.start(), m.end(), label
    for label, rx in (("PHONE", PHONE_IN), ("AADHAAR", AADHAAR), ("PHONE", PHONE_INTL), ("PHONE", PHONE_LANDLINE)):
        for m in rx.finditer(norm):
            digits = re.sub(r"\D", "", m.group())
            # "9876 5432 1012" is Aadhaar-shaped; a phone match inside a longer number is rejected by the lookarounds.
            if label == "PHONE" and rx is PHONE_IN and AADHAAR.fullmatch(m.group()) and not m.group().lstrip("(").startswith("+") \
                    and not digits.startswith("91"):
                continue
            yield m.start(), m.end(), label
    for m in PHONE_CUED.finditer(norm):
        yield m.start(1), m.end(1), "PHONE"
    for m in SPOKEN.finditer(norm):
        n = _spoken_len(m.group())
        if n >= 10:
            yield m.start(), m.end(), "AADHAAR" if n == 12 else "PHONE"
    for rx in (NAME_HI, NAME_HINGLISH):
        for m in rx.finditer(text):
            yield m.start(1), m.end(1), "NAME"
    for m in ADDRESS_HI.finditer(text):
        yield m.start(1), m.end(1), "ADDRESS"


def redact(text: str, counts: Counter | None = None) -> str:
    if not text:
        return text
    taken: list[tuple[int, int, str]] = []
    for s, e, label in _find(text):
        if all(e <= a or s >= b for a, b, _ in taken):
            taken.append((s, e, label))
    if not taken:
        return text
    out, pos = [], 0
    for s, e, label in sorted(taken):
        out += [text[pos:s], f"[{label}_REDACTED]"]
        pos = e
        if counts is not None:
            counts[label] += 1
    out.append(text[pos:])
    return "".join(out)


def redact_messages(messages: list[dict]) -> tuple[list[dict], Counter]:
    """Redact every text field a provider would see, including tool results and tool arguments."""
    counts: Counter = Counter()
    out = []
    for m in messages:
        m = dict(m)
        c = m.get("content")
        if isinstance(c, str):
            m["content"] = redact(c, counts)
        elif isinstance(c, list):
            m["content"] = [{**p, "text": redact(p["text"], counts)}
                            if isinstance(p, dict) and isinstance(p.get("text"), str) else p for p in c]
        if m.get("tool_calls"):
            m["tool_calls"] = [
                {**t, "function": {**t["function"], "arguments": redact(t["function"].get("arguments") or "", counts)}}
                if isinstance(t, dict) and isinstance(t.get("function"), dict) else t for t in m["tool_calls"]]
        out.append(m)
    return out, counts
