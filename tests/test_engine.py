"""Engine tests with a stub compiler (no LLM). Run: python -m pytest -q tests"""
from __future__ import annotations

import asyncio
import copy

import httpx

from app import main
from app.rules.evaluator import eval_cond, eval_leaf

# ---------------------------------------------------------------------------------------------
# stub compiler: rule text is a JSON string of the compiled rule


class StubCompiler:
    async def compile_ruleset(self, raw, release=None):
        import json
        rules = []
        for r in raw["rules"]:
            if not r.get("enabled"):
                continue
            c = json.loads(r["text"])
            rules.append({"id": r["id"], "priority": r["priority"], "enabled": True, **c})
        return {"version": raw.get("version"), "default": raw["default"], "rules": rules}, True


main.compiler = StubCompiler()

T = "2026-12-10T{}+06:00"
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "avg_monthly_out": 30000,
        "home_geo": "Dhaka", "account_age_days": 100, "last_active_days": 1}
CUST2 = dict(CUST, id="C-2")


def rule(rid, when, decision, reason="ACCOUNT_TAKEOVER", freeze=False, stop=False, priority=10, enabled=True):
    import json
    return {"id": rid, "priority": priority, "enabled": enabled,
            "text": json.dumps({"when": when, "then": {"decision": decision, "reason": reason,
                                                       "freeze": freeze}, "stop": stop})}


def start(sid, rules=(), cap=5, accounts=None, gap=1500):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": T.format("22:00:00"),
            "received_at": T.format("22:00:00"),
            "config": {"night_start": T.format("22:00:00"), "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
                       "accounts": accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                                                {"account_id": "A-2", "customer_id": "C-2", "balance": 5000}],
                       "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": list(rules)}}}


def ev(sid, seq, typ, hhmmss, **kw):
    e = {"session_id": sid, "seq": seq, "type": typ, "ts": T.format(hhmmss), "received_at": T.format(hhmmss)}
    e.update(kw)
    return e


def transfer(sid, seq, hhmmss, amount, cp="X-1", first_seen=None, rail="NPSB", acct="A-1", cust=CUST, **kw):
    return ev(sid, seq, "TRANSFER", hhmmss, customer=cust, account_id=acct, amount=amount, rail=rail,
              device_id="D-1", geo="Dhaka",
              counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen}, **kw)


def run(coro):
    return asyncio.run(coro)


async def post(client, e):
    r = await client.post("/decide", json=e)
    return r.status_code, r.json()


def client():
    main.sessions.clear()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t")


# ---------------------------------------------------------------------------------------------
# evaluator

def test_leaf_semantics():
    assert eval_leaf("neq", None, 1) is False
    assert eval_leaf("not_in", None, [1]) is False
    assert eval_leaf("is_missing", None, None) is True
    assert eval_leaf("eq", True, 1) is False          # bool is not a number
    assert eval_leaf("gte", True, 1) is False
    assert eval_leaf("neq", "1", 1) is False          # type mismatch -> false
    assert eval_leaf("in", 1, [True, "1"]) is False
    assert eval_leaf("not_in", 1, [True, "1"]) is True
    assert eval_leaf("in", 1, []) is False
    assert eval_leaf("not_in", 1, []) is True
    assert eval_leaf("contains_any", "Café BONUS", ["café"]) is True   # NFC + lower
    assert eval_leaf("contains_any", "abc", [""]) is True
    assert eval_leaf("contains_any", 5, ["5"]) is False
    assert eval_leaf("contains_any", "abc", []) is False
    get = {"a": None}.get
    assert eval_cond({"not": {"fact": "a", "op": "eq", "value": 1}}, get) is True
    assert eval_cond({"all": []}, get) is True
    assert eval_cond({"any": []}, get) is False


# ---------------------------------------------------------------------------------------------
# validation

def test_validation_codes():
    async def go():
        async with client() as c:
            r = await c.post("/decide", content=b"{not json")
            assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
            r = await c.post("/decide", content=b"[1,2]")
            assert r.json() == {"error": "MALFORMED_JSON"}
            assert await post(c, ev("S", 2, "LOGIN", "22:01:00", customer=CUST, device_id="D", geo="G",
                                    success=True)) == (400, {"error": "UNKNOWN_SESSION"})
            assert (await post(c, start("S")))[0] == 200
            assert (await post(c, ev("S", 2, "NOPE", "22:01:00")))[1] == {"error": "UNKNOWN_TYPE"}
            bad = transfer("S", 2, "22:01:00", 0)
            assert (await post(c, bad))[1] == {"error": "INVALID_FIELD"}
            bad = transfer("S", 2, "22:01:00", 10, rail="SWIFT")
            assert (await post(c, bad))[1] == {"error": "INVALID_FIELD"}
            bad = transfer("S", 2, "22:01:00", 10)
            bad["ts"] = "2026-12-10 22:01:00"
            assert (await post(c, bad))[1] == {"error": "INVALID_FIELD"}
            bad = transfer("S", 2, "22:01:00", 10)
            del bad["counterparty"]["first_seen"]
            assert (await post(c, bad))[1] == {"error": "MISSING_FIELD"}
            bad = transfer("S", 2, "22:01:00", 10)
            bad["device_id"] = None
            assert (await post(c, bad))[1] == {"error": "MISSING_FIELD"}
            bad = transfer("S", 2, "22:01:00", 10, acct="A-9")
            assert (await post(c, bad))[1] == {"error": "UNKNOWN_ACCOUNT"}
            bad = transfer("S", 2, "22:01:00", 10, rail="INTERNAL", cp="A-9")
            assert (await post(c, bad))[1] == {"error": "UNKNOWN_ACCOUNT"}
            bad = transfer("S", 2, "22:01:00", 10, memo=None)   # memo may be null
            assert (await post(c, bad))[0] == 200
    run(go())


# ---------------------------------------------------------------------------------------------
# ordering, gap, duplicates

def test_out_of_order_gap_stale_and_duplicates():
    async def go():
        async with client() as c:
            await post(c, start("S", gap=300))
            login = ev("S", 2, "LOGIN", "22:01:00", customer=CUST, device_id="D", geo="G", success=False)
            t3 = transfer("S", 3, "22:02:00", 1000)
            # 3 arrives first, 2 a moment later: both processed in order
            r3, r2 = await asyncio.gather(post(c, t3), asyncio.sleep(0.05, result=None))
            assert r3[1]["decision"] == "APPROVE"
            # seq 2 never arrived in time -> given up, so a late copy is stale
            assert await post(c, login) == (409, {"error": "STALE_SEQ"})
            # duplicate of 3 returns the stored answer; changed payload is a mismatch
            assert await post(c, t3) == r3
            t3b = copy.deepcopy(t3)
            t3b["amount"] = 999
            assert await post(c, t3b) == (409, {"error": "PAYLOAD_MISMATCH"})
            # duplicate with a different received_at is still a duplicate
            t3c = copy.deepcopy(t3)
            t3c["received_at"] = T.format("22:09:00")
            assert await post(c, t3c) == r3
    run(go())


def test_reorder_within_gap():
    async def go():
        async with client() as c:
            await post(c, start("S"))
            t2 = transfer("S", 2, "22:01:00", 60000)
            t3 = transfer("S", 3, "22:02:00", 60000)

            async def late():
                await asyncio.sleep(0.08)
                return await post(c, t2)
            r3, r2 = await asyncio.gather(post(c, t3), late())
            assert r2[1]["decision"] == "APPROVE" and r2[1]["balance_after"] == 40000
            assert r3[1]["reason_codes"] == ["INSUFFICIENT_FUNDS"] and r3[1]["balance_after"] == 40000
    run(go())


def test_rush_concurrency():
    async def go():
        async with client() as c:
            await post(c, start("S"))
            evs = [transfer("S", i, f"22:{10 + i // 60:02d}:{i % 60:02d}", 10000) for i in range(2, 32)]
            res = await asyncio.gather(*(post(c, e) for e in reversed(evs)))
            approved = [b for s, b in res if b["decision"] == "APPROVE"]
            assert len(approved) == 10
            assert min(b["balance_after"] for s, b in res) == 0
    run(go())


# ---------------------------------------------------------------------------------------------
# bank mechanics

def test_hold_capacity_verdicts_freeze_internal():
    hold_big = rule("R-H", {"fact": "event.amount", "op": "gte", "value": 1000}, "HOLD")
    decline = rule("R-D", {"fact": "event.amount", "op": "eq", "value": 777}, "DECLINE",
                   freeze=True, stop=True, priority=1)

    async def go():
        async with client() as c:
            await post(c, start("S", [hold_big, decline], cap=2))
            s, b = await post(c, transfer("S", 2, "22:01:00", 1000, rail="INTERNAL", cp="A-2"))
            assert b["decision"] == "HOLD" and b["balance_after"] == 99000
            s, b = await post(c, transfer("S", 3, "22:02:00", 2000))
            assert b["decision"] == "HOLD" and b["balance_after"] == 97000
            s, b = await post(c, transfer("S", 4, "22:03:00", 3000))   # capacity used up
            assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
            assert b["matched_rules"] == ["R-H"] and b["balance_after"] == 94000
            s, b = await post(c, transfer("S", 5, "23:00:00", 1000))   # new hour
            assert b["decision"] == "HOLD"
            # verdicts: LEGIT on the INTERNAL hold credits A-2; FRAUD releases seq 3
            assert (await post(c, ev("S", 6, "ANALYST_VERDICT", "23:01:00", ref_seq=2, verdict="LEGIT")))[1]["decision"] == "ACK"
            await post(c, ev("S", 7, "ANALYST_VERDICT", "23:02:00", ref_seq=3, verdict="FRAUD"))
            await post(c, ev("S", 8, "ANALYST_VERDICT", "23:02:30", ref_seq=3, verdict="LEGIT"))  # already resolved
            s, b = await post(c, ev("S", 9, "SALARY_CREDIT", "23:03:00", customer=CUST2, account_id="A-2",
                                    amount=1, source="X"))
            assert b == {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                         "balance_after": 6001, "explanation": b["explanation"]}
            s, b = await post(c, transfer("S", 10, "23:04:00", 777))
            assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
            assert b["balance_after"] == 93000 + 2000   # 94000 - 1000 hold(seq5) + 2000 released
            s, b = await post(c, transfer("S", 11, "23:05:00", 5))
            assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
            s, b = await post(c, ev("S", 12, "REMITTANCE_IN", "23:06:00", customer=CUST, account_id="A-1",
                                    amount=10, source_country="AE"))
            assert b["decision"] == "APPROVE" and b["balance_after"] == 95010
    run(go())


def test_confirmed_fraud_and_features():
    r = rule("R-F", {"any": [{"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                             {"fact": "f.out_count_10m", "op": "gte", "value": 99},
                             {"fact": "f.dev_fail_30m", "op": "gte", "value": 99},
                             {"fact": "f.card_30m", "op": "gte", "value": 99},
                             {"fact": "f.cp_senders_30m", "op": "gte", "value": 99},
                             {"fact": "f.mins_since_login", "op": "gte", "value": 99},
                             {"fact": "event.amount", "op": "gte", "value": 10 ** 12},
                             {"fact": "UNDEFINED.risk", "op": "gte", "value": 1}]}, "DECLINE",
             reason="MULE_ACTIVITY")

    async def go():
        async with client() as c:
            await post(c, start("S", [r]))
            await post(c, ev("S", 2, "LOGIN", "22:00:00", customer=CUST, device_id="D-1", geo="G", success=False))
            s, b = await post(c, transfer("S", 3, "22:10:00", 100, cp="X-9"))
            assert b["decision"] == "APPROVE"
            f = b["facts"]
            assert f["counterparty.confirmed_fraud"] is False
            assert f["f.out_count_10m"] == 0
            assert f["f.dev_fail_30m"] == 1
            assert f["f.card_30m"] is None            # transfer has no card_id -> missing
            assert f["f.cp_senders_30m"] == 1          # current counts
            assert f["f.mins_since_login"] is None     # no successful login
            assert "UNDEFINED.risk" not in f and "event.amount" not in f
            # 10-minute window is inclusive at both ends
            s, b = await post(c, transfer("S", 4, "22:20:00", 100, cp="X-8"))
            assert b["facts"]["f.out_count_10m"] == 1
            await post(c, ev("S", 5, "ANALYST_VERDICT", "22:21:00", ref_seq=3, verdict="FRAUD"))
            s, b = await post(c, transfer("S", 6, "22:22:00", 100, cp="X-9"))
            assert b["decision"] == "DECLINE" and b["facts"]["counterparty.confirmed_fraud"] is True
            assert b["reason_codes"] == ["MULE_ACTIVITY"]
    run(go())
