"""Tests for items of the hidden-case list (hak.md) not covered elsewhere. Stub compiler."""
from __future__ import annotations

import asyncio

from app import main
from tests.test_checklist import StubCompiler2
from tests.test_engine import CUST, T, client, ev, post, rule, run, start, transfer


def setup_module(_):
    main.compiler = StubCompiler2()


def ruleset(rules, default=("APPROVE", "NONE")):
    return {"version": "R-x", "default": {"decision": default[0], "reason": default[1]}, "rules": rules}


def card(sid, seq, hhmmss, amount, **kw):
    return ev(sid, seq, "CARD_TXN", hhmmss, customer=CUST, account_id="A-1", amount=amount, card_id="K-1",
              merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="POS", **kw)


# §7 hold capacity: Dhaka hour boundary at midnight, default HOLD uses capacity
def test_hold_capacity_midnight_and_default_hold():
    async def go():
        async with client() as c:
            st = start("S", cap=1)
            st["config"]["rules"]["default"] = {"decision": "HOLD", "reason": "NONE"}
            await post(c, st)
            s, b = await post(c, transfer("S", 2, "23:59:58", 100))
            assert b["decision"] == "HOLD" and b["matched_rules"] == []
            s, b = await post(c, transfer("S", 3, "23:59:59", 100))
            assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
            e = transfer("S", 4, "00:00:00", 100)
            e["ts"] = e["received_at"] = "2026-12-11T00:00:00+06:00"
            s, b = await post(c, e)
            assert b["decision"] == "HOLD"                    # new hour, new capacity
    run(go())


# §5/§6 exact balance, zero balance, big numbers, avg_monthly_out = 0
def test_balance_edges_big_numbers_avg_zero():
    reader = rule("R-r", {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 10 ** 15}, "DECLINE")

    async def go():
        async with client() as c:
            big = 9_000_000_000_000
            await post(c, start("S", [reader], accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": big}]))
            poor = dict(CUST, avg_monthly_out=0)
            s, b = await post(c, transfer("S", 2, "22:01:00", big - 1, cust=poor))
            assert b["decision"] == "APPROVE" and b["balance_after"] == 1
            assert b["facts"]["txn.amount_pct_of_monthly_avg"] == (big - 1) * 100   # max(1, 0)
            s, b = await post(c, transfer("S", 3, "22:02:00", 1))               # exactly equal
            assert b["decision"] == "APPROVE" and b["balance_after"] == 0
            s, b = await post(c, transfer("S", 4, "22:03:00", 1))               # zero balance
            assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"] and "facts" not in b
            await post(c, ev("S", 5, "SALARY_CREDIT", "22:04:00", customer=CUST, account_id="A-1",
                             amount=5, source="ACME"))
            s, b = await post(c, transfer("S", 6, "22:05:00", 5))
            assert b["decision"] == "APPROVE" and b["balance_after"] == 0
    run(go())


# §4/§10 a late event from before a RULES_UPDATE still runs under the old rules
def test_late_event_uses_ruleset_in_force_at_its_seq():
    old = rule("R-old", {"fact": "event.amount", "op": "gte", "value": 1}, "HOLD")
    new = rule("R-new", {"fact": "event.amount", "op": "gte", "value": 1}, "DECLINE")

    async def go():
        async with client() as c:
            await post(c, start("S", [old]))
            upd = ev("S", 3, "RULES_UPDATE", "22:02:00", rules=ruleset([new]))

            async def late():
                await asyncio.sleep(0.1)
                return await post(c, transfer("S", 2, "22:01:00", 100))
            (s3, b3), (s2, b2) = await asyncio.gather(post(c, upd), late())
            assert b2["decision"] == "HOLD" and b2["matched_rules"] == ["R-old"]
            s, b = await post(c, transfer("S", 4, "22:03:00", 100))
            assert b["matched_rules"] == ["R-new"]
    run(go())


# §24 many simultaneous holds against the hourly capacity; simultaneous credits
def test_concurrent_holds_and_credits():
    hold = rule("R-h", {"fact": "event.amount", "op": "gte", "value": 1}, "HOLD")

    async def go():
        async with client() as c:
            await post(c, start("S", [hold], cap=5))
            evs = [transfer("S", i, f"22:10:{i:02d}", 100) for i in range(2, 22)]
            res = await asyncio.gather(*(post(c, e) for e in reversed(evs)))
            by_seq = {e["seq"]: b for e, (s, b) in zip(reversed(evs), res)}
            assert [by_seq[i]["decision"] for i in range(2, 22)] == ["HOLD"] * 5 + ["APPROVE"] * 15
            credits = [ev("S", i, "REMITTANCE_IN", f"22:20:{i - 22:02d}", customer=CUST, account_id="A-1",
                          amount=10, source_country="AE") for i in range(22, 32)]
            res = await asyncio.gather(*(post(c, e) for e in credits))
            assert max(b["balance_after"] for s, b in res) == 100000 - 2000 + 100
    run(go())


# §9 verdict edge cases
def test_verdict_edges():
    hold = rule("R-h", {"fact": "event.amount", "op": "gte", "value": 1}, "HOLD")
    cf = rule("R-cf", {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}, "DECLINE",
              reason="MULE_ACTIVITY", priority=1, stop=True)

    async def go():
        async with client() as c:
            await post(c, start("S", [hold, cf]))
            s, b = await post(c, card("S", 2, "22:01:00", 500))
            assert b["decision"] == "HOLD" and b["balance_after"] == 99500
            await post(c, ev("S", 3, "SIM_SWAP", "22:02:00", customer=CUST))
            for seq, ref in ((4, 3), (5, 99), (6, 77)):        # non-money ref, future ref, unknown ref
                s, b = await post(c, ev("S", seq, "ANALYST_VERDICT", "22:03:00".replace("03", f"{seq:02d}"),
                                        ref_seq=ref, verdict="FRAUD"))
                assert b["decision"] == "ACK"
            await post(c, ev("S", 7, "ANALYST_VERDICT", "22:08:00", ref_seq=2, verdict="FRAUD"))  # card hold released
            await post(c, ev("S", 8, "ANALYST_VERDICT", "22:09:00", ref_seq=2, verdict="FRAUD"))  # repeat: nothing
            s, b = await post(c, transfer("S", 9, "22:10:00", 100, cp="M"))   # card fraud never confirms a payee
            assert b["decision"] == "HOLD" and b["balance_after"] == 100000 - 100
            assert b["facts"]["counterparty.confirmed_fraud"] is False
    run(go())


# §8 two matching freeze rules -> one FREEZE action; §13/§19 empty string is present
def test_one_freeze_action_and_empty_string():
    f1 = rule("R-f1", {"fact": "event.memo", "op": "contains_any", "value": [""]}, "DECLINE", freeze=True)
    f2 = rule("R-f2", {"fact": "event.memo", "op": "is_missing", "value": None}, "DECLINE", freeze=True)
    f3 = rule("R-f3", {"fact": "event.memo", "op": "eq", "value": ""}, "DECLINE", reason="MULE_ACTIVITY", freeze=True)

    async def go():
        async with client() as c:
            await post(c, start("S", [f1, f2, f3]))
            s, b = await post(c, transfer("S", 2, "22:01:00", 100, memo=""))
            assert b["matched_rules"] == ["R-f1", "R-f3"]      # "" is present, not missing
            assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
            assert b["reason_codes"] == ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"]
    run(go())


# §3 validation details
def test_validation_details():
    async def go():
        async with client() as c:
            await post(c, start("S"))
            e = transfer("S", 2, "22:01:00", 100)
            e["ts"] = "2026-12-10T22:01:00+05:00"
            assert (await post(c, e))[1] == {"error": "INVALID_FIELD"}
            e = transfer("S", 2, "22:01:00", 100)
            e["amount"] = "100"
            assert (await post(c, e))[1] == {"error": "INVALID_FIELD"}
            e = transfer("S", 2, "22:01:00", 100)
            e["amount"] = 100.5
            assert (await post(c, e))[1] == {"error": "INVALID_FIELD"}
            e = transfer("S", 2, "22:01:00", 100)
            e["seq"] = "2"
            assert (await post(c, e))[1] == {"error": "INVALID_FIELD"}
            e = transfer("S", 2, "22:01:00", 100)
            del e["ts"]
            assert (await post(c, e))[1] == {"error": "MISSING_FIELD"}
            e = card("S", 2, "22:01:00", 100)
            e["entry_mode"] = "ATM"
            assert (await post(c, e))[1] == {"error": "INVALID_FIELD"}
            v = ev("S", 2, "ANALYST_VERDICT", "22:01:00", ref_seq=1, verdict="MAYBE")
            assert (await post(c, v))[1] == {"error": "INVALID_FIELD"}
            r = await c.post("/decide", content=b'"just a string"')
            assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}
            # after all those 400s, seq 2 is still free
            s, b = await post(c, card("S", 2, "22:01:00", 100))
            assert s == 200 and b["decision"] == "APPROVE"
    run(go())
