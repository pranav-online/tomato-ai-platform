"""Decides whether two questions that look alike really ask the same thing.

Embedding similarity alone is not safe. Measured with our model:
  "Is it safe to eat raw chicken?" vs "Is it unsafe ..."   0.984
  "Can I cancel my order?" vs "Can I not cancel ..."       0.982
  "convert USD to INR" vs "convert INR to USD"             0.976
  "Refund order 123" vs "Refund order 124"                 0.935
Real paraphrases score 0.88 to 0.99, so no threshold separates the two groups. This check does.
When unsure it says no: a miss costs a fraction of a rupee, a wrong answer costs trust.
"""
import re

_NUM = re.compile(r"[a-z]*[-#]?\d[\w.,:/%-]*")
_QUOTED = re.compile(r"[\"“`]([^\"”`]+)[\"”`]")
_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?")
_NEG = {"not", "no", "never", "without", "cannot", "neither", "nor", "none", "except", "unless", "stop", "avoid", "instead"}
_DIRECTIONAL = {"to", "from", "than", "between", "over", "under", "into", "versus", "vs", "before", "after", "by", "beats"}
_FILLER = set("""a an the is are was were be been am do does did can could would should will shall may might must i me my you your we our us
it its this that these those of in on at for with and or to from by as if so how what which who whom whose when where why please tell give
explain describe define show let know want need help get got have has had there here about just really also any some kindly could step steps
way ways name city quick quickly simple simply term terms detail details mean meaning hi hello hey thanks thank ok okay into than then
question answer say work works exactly briefly short called right us s re ll ve d m t""".split())
_VOLATILE = re.compile(
    r"\b(?:today|tonight|now|current|currently|latest|recent|yesterday|tomorrow|this (?:week|month|year)|right now|"
    r"what time|weather|news|live|stock|random|another|again|surprise|different)\b|(?:आज|अभी|कल|ताज़ा|ताजा)", re.I)
_NUMBER_WORDS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}


# Only pairs that are interchangeable in every sentence belong here.
_SAME = {"purchase": "buy", "price": "cost", "prices": "cost", "costs": "cost", "begin": "start", "large": "big",
         "colour": "color", "cancellation": "cancel", "photo": "picture", "pic": "picture"}


def volatile(text: str) -> bool:
    """Questions whose right answer changes by the hour are never cached."""
    return bool(_VOLATILE.search(text))


def _stem(w: str) -> str:
    for suf in ("ations", "ation", "ing", "ies", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def _parse(text: str):
    t = text.lower().replace("’", "'")
    nums = [n.strip(".,:") for n in _NUM.findall(t)]
    quoted = [q.strip() for q in _QUOTED.findall(t)]
    words = _WORD.findall(_NUM.sub(" ", t))
    nums += [_NUMBER_WORDS[w] for w in words if w in _NUMBER_WORDS and w != "one"]
    neg = sum(w in _NEG or w.endswith("n't") for w in words)
    plain = [w if w.endswith("n't") else w.split("'")[0] for w in words]
    content = [_SAME.get(w, _stem(w).rstrip("e")) for w in plain if w not in _FILLER and w not in _NEG
               and not w.endswith("n't") and w not in _NUMBER_WORDS]
    return sorted(nums), sorted(quoted), neg, content, set(words) & _DIRECTIONAL


def same_question(a: str, b: str) -> tuple[bool, str]:
    if a.strip().lower() == b.strip().lower():
        return True, "same text"
    if not (a.isascii() and b.isascii()) and re.search(r"[^\x00-\u024f\u2010-\u2027]", a + b):
        # The embedding model is English-first, so its similarity means little here.
        norm = lambda s: re.sub(r"[\s।?!.,]+", " ", s).strip().lower()
        return norm(a) == norm(b), "non-Latin text needs an exact match"
    na, qa, nega, ca, da = _parse(a)
    nb, qb, negb, cb, db = _parse(b)
    if na != nb:
        return False, "different numbers or IDs"
    if qa != qb:
        return False, "different quoted text"
    if nega != negb:
        return False, "one is negated"
    sa, sb = set(ca), set(cb)
    if sa == sb:
        if (da or db) and [w for w in ca if w in sb] != [w for w in cb if w in sa]:
            return False, "same words in a different direction"
        return True, "same key words"
    only_a, only_b, both = sa - sb, sb - sa, sa & sb
    if only_a and only_b:
        # "capital of France" / "capital of Germany": one frame with a swapped word.
        return False, f"different key words: {sorted(only_a)[0]} / {sorted(only_b)[0]}"
    # One side only adds detail. That usually narrows the question, so allow one extra word in a long match.
    extra = only_a or only_b
    ok = len(extra) == 1 and len(both) >= 3
    return ok, "one extra word" if ok else f"extra detail: {sorted(extra)[0]}"
