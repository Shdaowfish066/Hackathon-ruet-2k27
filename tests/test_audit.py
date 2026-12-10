"""Deep-audit tests: the real Compiler (fake LLM call), outcome parsing, late-rule patching."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time

from app import main, pipeline
from app.rules import compiler as cmod
from app.rules.compiler import parse_outcome, soft_check, validate_rule
from tests.test_checklist import StubCompiler2
from tests.test_engine import client, post, run, start, transfer


def teardown_module(_):
    main.compiler = StubCompiler2()


# ---- outcome parsing -------------------------------------------------------------------------

def test_freeze_parse_only_on_the_verb():
    yes = parse_outcome("Decline it as an account takeover and freeze the account when x, and don't check any further rules.")
    assert yes["freeze"] is True and yes["decision"] == "DECLINE" and yes["stop"] is True
    no = parse_outcome("Hold it for the analysts as mule activity when x, and keep checking the rest.")
    assert no["freeze"] is False and no["stop"] is False
    # "frozen" inside a condition must not force a freeze: left to the model
    cond = parse_outcome("Decline it as card testing when the account is frozen, and keep checking the rest.")
    assert "freeze" not in cond
    # a quoted memo word never counts
    q = parse_outcome('Approve it with no fraud reason when the memo contains any of these, ignoring case: "freeze", and keep checking the rest.')
    assert q["freeze"] is False and q["decision"] == "APPROVE" and q["reason"] == "NONE"


def test_unlisted_event_path_is_soft_not_hard():
    text = "Hold it for the analysts as mule activity when the event's channel is missing or null, and keep checking the rest."
    rule = {"when": {"fact": "event.channel", "op": "is_missing"},
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}
    assert validate_rule(text, rule) == []
    assert any("event.channel" in e for e in soft_check(text, rule))


# ---- real Compiler with a fake LLM ---------------------------------------------------------

FAST = "Decline it as card testing when the rail is one of these: \"RTGS\", and keep checking the rest."
SLOW = "Hold it for the analysts as mule activity when the rail is one of these: \"NPSB\", and keep checking the rest."
FLAKY = "Decline it as mule activity when the rail is one of these: \"BEFTN\", and keep checking the rest."


def _answer(text):
    rail = text.split('"')[1]
    dec = {"RTGS": ("DECLINE", "CARD_TESTING"), "NPSB": ("HOLD", "MULE_ACTIVITY"),
           "BEFTN": ("DECLINE", "MULE_ACTIVITY")}[rail]
    return json.dumps({"when": {"fact": "event.rail", "op": "in", "value": [rail]},
                       "then": {"decision": dec[0], "reason": dec[1], "freeze": False}, "stop": False})


class FakeLLMCompiler(cmod.Compiler):
    def __init__(self, delays):
        super().__init__()
        self.cache = {}
        self.delays = delays
        self.calls = {}

    async def _call(self, user_content):
        text = user_content.split("Text: ", 1)[1].split("\nJSON:", 1)[0]
        n = self.calls[text] = self.calls.get(text, 0) + 1
        if text == FLAKY and n == 1:
            raise TimeoutError("simulated timeout")
        await asyncio.sleep(self.delays.get(text, 0.01))
        return _answer(text)


def test_late_rule_joins_and_flaky_call_retries(monkeypatch):
    monkeypatch.setattr(cmod, "CACHE_FILE", os.path.join(tempfile.mkdtemp(), "c.json"))
    monkeypatch.setattr(cmod, "BATCH", False)             # one call per text in this test
    monkeypatch.setattr(cmod, "TOTAL_CAP_S", 10)          # hard cap far away ...
    monkeypatch.setattr(pipeline, "REPLY_BUDGET_S", 0.2)
    monkeypatch.setattr(pipeline, "WAIT_BUDGET_S", 0.3)    # ... a waiting event releases the session
    comp = FakeLLMCompiler({SLOW: 1.2})
    main.compiler = comp

    def r(rid, text):
        return {"id": rid, "priority": 1, "enabled": True, "text": text}

    async def go():
        async with client() as c:
            s, b = await post(c, start("L", rules=[r("R-F", FAST), r("R-S", SLOW), r("R-B", FLAKY)]))
            assert s == 200 and b["decision"] == "ACK"          # early ACK, never 422
            # R-S is still compiling: it does not match yet, the other rules work
            t0 = time.monotonic()
            s, b = await post(c, transfer("L", 2, "22:01:00", 100, rail="NPSB"))
            assert b["decision"] == "APPROVE" and b["matched_rules"] == []
            assert time.monotonic() - t0 < 0.8                    # released, not stuck behind R-S
            s, b = await post(c, transfer("L", 3, "22:01:10", 100, rail="BEFTN"))
            assert b["decision"] == "DECLINE" and b["matched_rules"] == ["R-B"]   # retried after a timeout
            await asyncio.sleep(1.3)
            s, b = await post(c, transfer("L", 4, "22:02:00", 100, rail="NPSB"))
            assert b["decision"] == "HOLD" and b["matched_rules"] == ["R-S"]      # joined late
    run(go())
    assert comp.calls[FLAKY] == 2


# ---- batching: one call for a whole ruleset, single retry only for a bad answer --------------

class BatchFakeCompiler(cmod.Compiler):
    def __init__(self):
        super().__init__()
        self.cache = {}
        self.contents = []

    async def _call(self, user_content, max_tokens=8000):
        import re
        self.contents.append(user_content)
        texts = re.findall(r"^Text \d+: (.*)$", user_content, re.M)
        if texts:  # batched call: answer FLAKY with a keyword that does not exist
            rules = [json.loads(_answer(t)) for t in texts]
            for t, r in zip(texts, rules):
                if t == FLAKY:
                    r["when"]["fact"] = "f.no_such_keyword"
            return json.dumps({"rules": rules})
        text = user_content.split("Text: ", 1)[1].split("\nJSON:", 1)[0]
        return _answer(text)


def test_batch_one_call_then_single_retry(monkeypatch):
    monkeypatch.setattr(cmod, "CACHE_FILE", os.path.join(tempfile.mkdtemp(), "c.json"))
    monkeypatch.setattr(cmod, "BATCH", True)
    comp = BatchFakeCompiler()
    raw = {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"},
           "rules": [{"id": f"R-{i}", "priority": i, "enabled": True, "text": t}
                     for i, t in enumerate([FAST, SLOW, FLAKY, FAST])]}

    async def go():
        return await comp.compile_ruleset(raw)
    compiled, ok = run(go())
    assert ok and all(r["when"] is not None for r in compiled["rules"])
    assert compiled["rules"][2]["when"]["fact"] == "event.rail"          # fixed by its own retry
    batched = [c for c in comp.contents if "Text 1:" in c]
    single = [c for c in comp.contents if "Text 1:" not in c]
    assert len(batched) == 1 and batched[0].count("Text ") == 3          # duplicates sent once
    assert len(single) == 1 and "f.no_such_keyword" in single[0]         # only FLAKY retried


# ---- organizers' clarification: strictest decision, reasons only from the winning decision ----

def test_reasons_only_from_rules_with_winning_decision():
    from tests.test_engine import rule
    main.compiler = StubCompiler2()
    amt = {"fact": "event.amount", "op": "gte", "value": 1}
    rules = [rule("R-1", amt, "APPROVE", "NONE", priority=1),
             rule("R-2", amt, "HOLD", "MULE_ACTIVITY", priority=2),
             rule("R-3", amt, "DECLINE", "CARD_TESTING", priority=3),
             rule("R-4", amt, "HOLD", "SOCIAL_ENGINEERING_SCAM", priority=4),
             rule("R-5", amt, "DECLINE", "ACCOUNT_TAKEOVER", priority=5)]

    async def go():
        async with client() as c:
            await post(c, start("W", rules))
            _, b = await post(c, transfer("W", 2, "22:01:00", 100))
            assert b["decision"] == "DECLINE"
            assert b["reason_codes"] == ["CARD_TESTING", "ACCOUNT_TAKEOVER"]          # DECLINE rules only
            assert b["matched_rules"] == ["R-1", "R-2", "R-3", "R-4", "R-5"]          # every match listed
            await post(c, {**start("W2", rules[:2] + rules[3:4])})
            _, b = await post(c, transfer("W2", 2, "22:01:00", 100))
            assert b["decision"] == "HOLD" and b["reason_codes"] == ["MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM"]
    run(go())
