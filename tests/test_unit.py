from collections import Counter

import pytest

from tomato.common.pii import redact
from tomato.gateway.cache_guard import same_question, volatile
from tomato.gateway.guardrails import _lexical, validate
from tomato.gateway.service import parse_chaos, read_usage


@pytest.mark.parametrize("text,label", [
    ("call 9876543210 now", "PHONE"), ("+91 98765 43210", "PHONE"), ("+91-9876543210", "PHONE"), ("98765-43210", "PHONE"),
    ("919876543210", "PHONE"), ("नंबर9876543210है", "PHONE"), ("मेरा नंबर ९८७६५४३२१० है", "PHONE"), ("+1 415 555 2671", "PHONE"),
    ("नौ आठ सात छह पांच चार तीन दो एक शून्य", "PHONE"), ("nine eight double seven six five four three two one", "PHONE"),
    ("aadhaar 1234 5678 9012", "AADHAAR"), ("234567890123", "AADHAAR"), ("9876-5432-1012", "AADHAAR"),
    ("PAN ABCDE1234F", "PAN"), ("abcde1234f", "PAN"), ("a.b+c@x.co.in", "EMAIL"), ("ravi at gmail dot com", "EMAIL"),
    ("rahul@okhdfc", "UPI"), ("4111 1111 1111 1111", "CARD"), ("मेरा नाम राहुल शर्मा है", "NAME"), ("mera naam Rahul hai", "NAME"),
    ("मेरा पता 12 गांधी नगर, दिल्ली है", "ADDRESS")])
def test_pii_found(text, label):
    c = Counter()
    out = redact(text, c)
    assert c == {label: 1}, out
    assert redact(out) == out


@pytest.mark.parametrize("text", ["order TOM-10023 for 450 rupees on 2026-12-26 at 14:32", "ts 1766739120", "do one two things", "price 1,299.00",
                                  "pi is 3.14159265358979", "version 1.2.3", "@team hello", "ORD9876543210"])
def test_pii_left_alone(text):
    assert redact(text) == text


@pytest.mark.parametrize("a,b", [
    ("What is the capital of France?", "Tell me the capital of France"), ("What is the capital of France?", "What's France's capital city?"),
    ("How do I reset my password?", "What are the steps to reset my password?"), ("What is your refund policy?", "Can you explain the refund policy?"),
    ("How do I get a refund for a late order?", "My order arrived late, how can I get a refund?")])
def test_paraphrases_match(a, b):
    assert same_question(a, b)[0] and same_question(b, a)[0]


@pytest.mark.parametrize("a,b", [
    ("Is it safe to eat raw chicken?", "Is it unsafe to eat raw chicken?"), ("Can I cancel my order?", "Can I not cancel my order?"),
    ("Refund order 123", "Refund order 124"), ("convert USD to INR", "convert INR to USD"), ("capital of France", "capital of Germany"),
    ("How do I enable alerts?", "How do I disable alerts?"), ("pizza recipe", "vegan pizza recipe"), ("two plates of momos", "three plates of momos"),
    ("मेरा ऑर्डर कहाँ है?", "मुझे रिफंड चाहिए"), ('translate "hello"', 'translate "goodbye"')])
def test_lookalikes_do_not_match(a, b):
    assert not same_question(a, b)[0] and not same_question(b, a)[0]


def test_small_helpers():
    assert volatile("what is the weather today") and not volatile("what is photosynthesis")
    assert parse_chaos("fail-provider=Gemini") == {"gemini"}
    assert parse_chaos("fail-provider=a, b") == {"a", "b"} and parse_chaos("junk") == set()
    assert read_usage({"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 27}) == (5, 22)   # hidden thinking tokens
    assert validate('Sure! ```json\n{"a": 1}\n```', {"type": "object", "required": ["a"]}) == ('{"a": 1}', [])
    assert _lexical("who should I vote for", ["politics"]) and not _lexical("aap kaise ho, refund please", ["politics", "finance"])


def test_payloads_for_real_providers(monkeypatch):
    """What the live catalogue sends upstream. These rules exist because providers reject or misbehave otherwise."""
    import yaml

    from tomato.common.config import ROOT, build_catalogue
    from tomato.gateway.providers import build_payload
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("GROQ_API_KEY", "q")
    cat = build_catalogue(yaml.safe_load((ROOT / "config" / "models.yaml").read_text()))
    assert {"gemini", "groq"} <= {m.provider for m in cat.values()}
    call = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    history = [{"role": "user", "content": "x"}, {"role": "assistant", "content": None, "tool_calls": [
        {**call, "extra_content": {"google": {"thought_signature": "sig"}}}], "reasoning": "hidden"}, {"role": "tool", "tool_call_id": "c", "content": "1"}]
    groq = build_payload(cat["gpt-oss-20b"], {"max_tokens": 10, "tomato_prompt": {}, "junk": 1}, history, True)
    assert groq["model"] == "openai/gpt-oss-20b" and groq["max_tokens"] == 522 and "junk" not in groq and "tomato_prompt" not in groq
    assert groq["stream_options"] == {"include_usage": True} and groq["messages"][1] == {"role": "assistant", "content": None, "tool_calls": [call]}
    gem = lambda h: build_payload(cat["gemini-3.8-flash"], {}, h, False)["messages"][1]["tool_calls"][0]["extra_content"]["google"]["thought_signature"]
    assert gem(history) == "sig"
    assert gem([history[0], {"role": "assistant", "tool_calls": [call]}, history[2]]) == "skip_thought_signature_validator"
    assert "extra_content" not in json_str(build_payload(cat["gemini-2.5-flash-lite"], {}, history, False))
    p = build_payload(cat["gemini-2.5-flash-lite"], {"response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "object"}}}}, history[:1], False)
    assert p["response_format"] == {"type": "json_object"} and "JSON Schema" in p["messages"][0]["content"]


def test_scheduled_price_change(monkeypatch):
    import datetime

    from tomato.common import config
    m = config.Model("m", "p", "m", "", "", 0.75, 3.75, 1, 1, frozenset(), price_changes=((datetime.date(2027, 1, 1), 1.5, 7.5),))

    class Day(datetime.date):
        now = datetime.date(2026, 12, 31)

        @classmethod
        def today(cls):
            return cls.now
    monkeypatch.setattr(config, "date", Day)
    assert m.prices() == (0.75, 3.75)
    Day.now = datetime.date(2027, 1, 1)
    assert m.prices() == (1.5, 7.5)


def json_str(x):
    import json
    return json.dumps(x)
