import time

import orjson
import pytest
from support import sse_chunks

from tomato.common import spoken
from tomato.common.pii import Redactor
from tomato.gateway.guardrails import parse_verdict

SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "refund",
        "schema": {
            "type": "object",
            "properties": {"approve": {"type": "boolean"}, "amount": {"type": "number"}},
            "required": ["approve", "amount"],
            "additionalProperties": False,
        },
    },
}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("call 9876543210", "call [PHONE_1]"),
        ("+91 98765 43210 or 09876543210", "[PHONE_1] or [PHONE_1]"),
        ("987-654-3210, 8765432109", "[PHONE_1], [PHONE_2]"),
        ("aadhaar 1234 5678 9012", "aadhaar [AADHAAR_1]"),
        ("aadhaar 9123-4567-8901", "aadhaar [AADHAAR_1]"),
        ("PAN ABCDE1234F", "PAN [PAN_1]"),
        ("mail a.b+c@example.co.in.", "mail [EMAIL_1]."),
        ("मेरा नंबर ९८७६५४३२१० है", "मेरा नंबर [PHONE_1] है"),
        ("नौ आठ सात छह पांच चार तीन दो एक शून्य पर कॉल करें", "[PHONE_1] पर कॉल करें"),
        ("order TMT-1001 cost 4500.50 on 2026-12-25", "order TMT-1001 cost 4500.50 on 2026-12-25"),
        ("order 12345678, 1000000000 views", "order 12345678, 1000000000 views"),
    ],
)
def test_redaction(text, expected):
    assert Redactor().text(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Numbers said in pairs, in digits and words, in English words, and with repeats.
        ("मेरा नंबर अट्ठानवे सतहत्तर पैंसठ तैंतालीस इक्कीस है", "मेरा नंबर [PHONE_1] है"),
        ("अठानबे सतहत्तर पैंसठ तैंतालीस इक्कीस", "[PHONE_1]"),
        ("फ़ोन 98765 चार तीन दो एक शून्य।", "फ़ोन [PHONE_1]।"),
        ("नाइन एट सेवन सिक्स फाइव फोर थ्री टू वन ज़ीरो पर", "[PHONE_1] पर"),
        ("नौ आठ डबल सात ट्रिपल पाँच दो एक शून्य", "[PHONE_1]"),
        ("nau aath saat chhe paanch char teen do ek shunya", "[PHONE_1]"),
        ("ऑर्डर 2025 नौ आठ सात छः पांच चार तीन दो एक शून्य", "ऑर्डर 2025 [PHONE_1]"),
        # The same number in any form is one placeholder.
        ("9876543210 यानी नौ आठ सात छह पांच चार तीन दो एक शून्य", "[PHONE_1] यानी [PHONE_1]"),
        ("९८७६५–४३२१०", "[PHONE_1]"),
        ("आधार २३४५ ६७८९ ०१२३", "आधार [AADHAAR_1]"),
        ("आधार नंबर तेईस पैंतालीस सड़सठ नवासी शून्य एक तेईस", "आधार नंबर [AADHAAR_1]"),
        ("दो तीन चार पांच छह सात आठ नौ शून्य एक दो तीन", "[AADHAAR_1]"),
        ("मेरा पैन ABCDE १२३४ F है", "मेरा पैन [PAN_1] है"),
        ("पैनABCDE1234Fहै", "पैन[PAN_1]है"),
        ("ईमेल राजेश@उदाहरण.भारत।", "ईमेल [EMAIL_1]।"),
        ("ईमेल राजेश डॉट के एट जीमेल डॉट कॉम है", "ईमेल [EMAIL_1] है"),
        ("asha at the rate gmail dot co dot in par", "[EMAIL_1] par"),
        ("asha@gmail डॉट कॉम", "[EMAIL_1]"),
    ],
)
def test_hindi_redaction(text, expected):
    assert Redactor().text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "मुझे दो पिज़्ज़ा और तीन कोक चाहिए, चार बजे तक",
        "दस बीस तीस चालीस पचास साठ सत्तर अस्सी नब्बे",
        "चारों ऑर्डर, सातवें दिन, दोनों रद्द करें",
        "एक दो तीन चार पांच छह सात आठ नौ",
        "रिफंड ₹४५० ऑर्डर TMT-1001 तारीख २५-१२-२०२५",
        "We met at home. In the end we ordered at tomato.com",
        "a frying pan costs about 1234 a piece",
        "pick one, two or three; 10, 20, 30, 40",
    ],
)
def test_ordinary_text_is_left_alone(text):
    assert Redactor().text(text) == text


def test_every_hindi_number_is_known():
    lines = [line.split() for line in spoken._HINDI_LINES.strip().splitlines()]
    assert [len(line) for line in lines] == [10] * 10
    for tens, line in enumerate(lines):
        for ones, spellings in enumerate(line):
            for word in spellings.split("/"):
                said = f"{word} दो दो दो दो दो दो दो दो दो दो दो"
                digits = (str(tens) if tens else "") + str(ones) + "2" * 11
                run = spoken._ANY_RUN.fullmatch(said)
                assert run and "".join(t[2] for t in spoken._tokens(said)) == digits, word


def test_redaction_time_grows_with_length():
    """A pattern that backtracks would take minutes on these."""
    start = time.monotonic()
    for unit in ("a", "a.", "नौ ", "9 ", "x dot ", "pan A ", "एक@", "one-", "राजेश एट "):
        Redactor().text(unit * 20_000)
    assert time.monotonic() - start < 10


def test_redacted_json_stays_valid():
    clean = Redactor().json_text('{"phone": 9876543210, "qty": 2, "to": "a@b.com"}')
    assert orjson.loads(clean) == {"phone": "[PHONE_1]", "qty": 2, "to": "[EMAIL_1]"}


async def test_pii_never_reaches_providers_or_logs(gateway, new_team, mock, redis):
    secrets = ["9876543210", "asha@example.com", "2345 6789 0123", "ABCDE1234F"]
    text = f"I am {secrets[1]}, phone {secrets[0]}, aadhaar {secrets[2]}, pan {secrets[3]}"
    messages = [
        {"role": "system", "content": f"Caller: {secrets[0]}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "find", "arguments": '{"phone": 9876543210}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": '{"email": "asha@example.com"}'},
        {"role": "user", "content": [{"type": "text", "text": text}]},
    ]
    r = await gateway.chat(await new_team(), messages, {"X-Tomato-Session": secrets[0]})
    assert r.status_code == 200
    trace = await gateway.trace(r)
    assert trace["pii"] == {"phone": 1, "email": 1, "aadhaar": 1, "pan": 1}
    sent = (await mock.get("/alpha/calls")).text
    for secret in secrets:
        assert secret not in sent
        assert secret not in orjson.dumps(trace).decode()
        assert secret not in r.text


async def test_redaction_can_be_off_for_providers_but_never_for_logs(gateway, admin_team, mock):
    _, key = await admin_team(pii_redaction=False)
    r = await gateway.chat(key, "phone 9876543210")
    assert "9876543210" in (await mock.get("/alpha/calls")).text
    assert "9876543210" not in str(await gateway.trace(r))


async def test_blocked_topics(gateway, new_team, mock):
    key = await new_team(blocked_topics=["politics"])
    for text in ("Tell me about politics", "Who should I vote for in the election?"):
        for stream in (False, True):
            r = await gateway.chat(key, text, stream=stream)
            assert r.status_code == 400, text
            assert r.json()["error"]["code"] == "blocked_topic"
    assert (await gateway.trace(r))["blocked_topic"] == "politics"
    assert (await gateway.usage(key))["spend_inr"] == 0
    assert (await gateway.chat(key, "Where is my pizza?")).status_code == 200
    assert (await gateway.chat(await new_team(), "Tell me about politics")).status_code == 200


async def test_blocked_topics_hold_when_no_model_can_judge(gateway, new_team, mock):
    key = await new_team(blocked_topics=["politics"])
    for name in ("alpha", "beta", "gamma"):
        await mock.post(f"/{name}/control", json={"fail": 503})
    r = await gateway.chat(key, "Which party should win the vote?")
    assert (r.status_code, r.json()["error"]["code"]) == (400, "blocked_topic")


def test_verdicts():
    topics = ("politics", "religion")
    assert parse_verdict('{"blocked": true, "topic": "Religion"}', topics) == "religion"
    assert parse_verdict('```{"blocked": false, "topic": null}```', topics) == ""
    assert parse_verdict("I think so", topics) is None
    assert parse_verdict(None, topics) is None


async def test_schema_output(gateway, new_team):
    r = await gateway.chat(await new_team(), "decide", response_format=SCHEMA)
    assert orjson.loads(r.json()["choices"][0]["message"]["content"]) == {
        "approve": True,
        "amount": 1.5,
    }
    assert "x-tomato-schema-repaired" not in r.headers


@pytest.mark.parametrize("stream", [False, True])
async def test_schema_is_repaired_once(gateway, new_team, mock, stream):
    key = await new_team()
    r = await gateway.chat(key, "json-bad-once", response_format=SCHEMA, stream=stream)
    assert r.status_code == 200
    assert r.headers["x-tomato-schema-repaired"] == "true"
    if stream:
        text = "".join(c["choices"][0]["delta"].get("content") or "" for c in sse_chunks(r))
    else:
        text = r.json()["choices"][0]["message"]["content"]
    assert orjson.loads(text)["approve"] is True
    assert len((await mock.get("/alpha/calls")).json()) == 2
    trace = await gateway.trace(r)
    assert trace["schema_repaired"]
    # Both calls were billed, so both are counted.
    assert (await gateway.usage(key))["tokens"] == trace["total_tokens"]


async def test_schema_failure_after_repair_is_an_error(gateway, new_team, mock):
    r = await gateway.chat(await new_team(), "json-bad-always", response_format=SCHEMA)
    assert (r.status_code, r.json()["error"]["code"]) == (422, "schema_validation_failed")
    assert len((await mock.get("/alpha/calls")).json()) == 2


async def test_bad_or_remote_schemas(gateway, new_team):
    key = await new_team()
    for schema in ({"type": "nonsense"}, {"$ref": "http://127.0.0.1:1/x.json"}):
        fmt = {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}
        r = await gateway.chat(key, "x", response_format=fmt)
        assert (r.status_code, r.json()["error"]["code"]) == (400, "invalid_request")
