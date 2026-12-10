"""One test per checklist criterion not already covered in test_engine.py (stub compiler)."""
from __future__ import annotations

import asyncio
import copy
import json
import time

from app import main, pipeline
from tests.test_engine import (CUST, CUST2, T, client, ev, post, rule, run, start, transfer)


class StubCompiler2:
    """Like the engine stub, plus: text 'FAIL' -> compile failure, {'slow': s, ...} -> delay."""

    async def compile_ruleset(self, raw, release=None):
        rules, any_ok, enabled = [], False, 0
        for r in raw["rules"]:
            if not r.get("enabled"):
                continue
            enabled += 1
            if r["text"] == "FAIL":
                continue
            c = json.loads(r["text"])
            if "slow" in c:
                await asyncio.sleep(c.pop("slow"))
            any_ok = True
            rules.append({"id": r["id"], "priority": r["priority"], "enabled": True, **c})
        ok = enabled == 0 or any_ok
        return {"version": raw.get("version"), "default": raw["default"], "rules": rules}, ok


def setup_module(_):
    main.compiler = StubCompiler2()


def login(sid, seq, hhmmss, success, cust=CUST, device="D-1"):
    return ev(sid, seq, "LOGIN", hhmmss, customer=cust, device_id=device, geo="Dhaka", success=success)


# ---- Validation: a 400 does not take its seq's turn ----------------------------------------

def test_400_then_same_seq_valid():
    async def go():
        async with client() as c:
            await post(c, start("S"))
            bad = transfer("S", 2, "22:01:00", -5)
            assert await post(c, bad) == (400, {"error": "INVALID_FIELD"})
            s, b = await post(c, transfer("S", 2, "22:01:00", 500))
            assert s == 200 and b["decision"] == "APPROVE" and b["balance_after"] == 99500
            # extra unknown fields are ignored
            s, b = await post(c, transfer("S", 3, "22:02:00", 500, extra_field={"x": 1}))
            assert s == 200 and b["balance_after"] == 99000
    run(go())


# ---- Out-of-order: real 1500 ms gap, late copy >= 4 s later is STALE_SEQ ---------------------

def test_real_gap_timeout_then_stale():
    async def go():
        async with client() as c:
            await post(c, start("S"))
            t0 = time.monotonic()
            s, b = await post(c, transfer("S", 3, "22:02:00", 100))   # seq 2 dropped
            waited = time.monotonic() - t0
            assert s == 200 and 1.4 <= waited <= 2.5, waited
            await asyncio.sleep(4)
            assert await post(c, login("S", 2, "22:01:00", False)) == (409, {"error": "STALE_SEQ"})
            # the given-up event is not in history: the night continues normally
            s, b = await post(c, transfer("S", 4, "22:03:00", 100))
            assert s == 200 and b["balance_after"] == 99800
    run(go())


def test_two_consecutive_gaps_answer_within_8s():
    async def go():
        async with client() as c:
            await post(c, start("S"))
            t0 = time.monotonic()
            s, b = await post(c, transfer("S", 4, "22:03:00", 100))   # 2 and 3 dropped
            assert s == 200 and time.monotonic() - t0 < 8
    run(go())


# ---- Idempotency: duplicate after a rules change keeps the first answer ---------------------

def test_duplicate_after_rules_change():
    hold = rule("R-1", {"fact": "event.amount", "op": "gte", "value": 1}, "HOLD")
    decline = rule("R-1", {"fact": "event.amount", "op": "gte", "value": 1}, "DECLINE")

    async def go():
        async with client() as c:
            await post(c, start("S", [hold]))
            t2 = transfer("S", 2, "22:01:00", 100)
            first = await post(c, t2)
            assert first[1]["decision"] == "HOLD"
            await post(c, ev("S", 3, "RULES_UPDATE", "22:02:00",
                             rules={"version": "R-2", "default": {"decision": "APPROVE", "reason": "NONE"},
                                    "rules": [decline]}))
            assert await post(c, t2) == first
            s, b = await post(c, transfer("S", 4, "22:03:00", 100))
            assert b["decision"] == "DECLINE"
    run(go())


# ---- Isolation: two nights at once with the same account ids --------------------------------

def test_isolation_same_ids_two_sessions():
    async def go():
        async with client() as c:
            await asyncio.gather(post(c, start("N1")), post(c, start("N2")))
            r1, r2 = await asyncio.gather(post(c, transfer("N1", 2, "22:01:00", 90000)),
                                          post(c, transfer("N2", 2, "22:01:00", 1000)))
            assert r1[1]["balance_after"] == 10000 and r2[1]["balance_after"] == 99000
            # features only see their own night
            s, b = await post(c, ev("N2", 3, "SIM_SWAP", "22:02:00", customer=CUST))
            r = await post(c, transfer("N1", 3, "22:03:00", 1000))
            assert r[1]["balance_after"] == 9000
    run(go())


# ---- 422 paths --------------------------------------------------------------------------------

def test_422_session_start_uses_default_and_duplicate_422():
    async def go():
        async with client() as c:
            st = start("S", [{"id": "R-X", "priority": 1, "enabled": True, "text": "FAIL"}])
            st["config"]["rules"]["default"] = {"decision": "HOLD", "reason": "MULE_ACTIVITY"}
            assert await post(c, st) == (422, {"error": "COMPILATION_FAILED"})
            assert await post(c, st) == (422, {"error": "COMPILATION_FAILED"})   # duplicate
            s, b = await post(c, transfer("S", 2, "22:01:00", 100))   # night goes on with default
            assert b["decision"] == "HOLD" and b["reason_codes"] == ["MULE_ACTIVITY"]
    run(go())


def test_422_rules_update_keeps_previous():
    hold = rule("R-1", {"fact": "event.amount", "op": "gte", "value": 1}, "HOLD")

    async def go():
        async with client() as c:
            await post(c, start("S", [hold]))
            upd = ev("S", 2, "RULES_UPDATE", "22:01:00",
                     rules={"version": "R-2", "default": {"decision": "APPROVE", "reason": "NONE"},
                            "rules": [{"id": "R-9", "priority": 1, "enabled": True, "text": "FAIL"}]})
            assert await post(c, upd) == (422, {"error": "COMPILATION_FAILED"})
            s, b = await post(c, transfer("S", 3, "22:02:00", 100))
            assert b["decision"] == "HOLD"
    run(go())


def test_slow_compile_replies_early_and_next_event_waits():
    slow = {"id": "R-S", "priority": 1, "enabled": True,
            "text": json.dumps({"slow": 7.5, "when": {"fact": "event.amount", "op": "gte", "value": 1},
                                "then": {"decision": "DECLINE", "reason": "NONE", "freeze": False}, "stop": False})}

    async def go():
        async with client() as c:
            await post(c, start("S"))
            t0 = time.monotonic()
            upd = ev("S", 2, "RULES_UPDATE", "22:01:00",
                     rules={"version": "R-2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [slow]})
            assert (await post(c, upd))[1]["decision"] == "ACK"
            assert time.monotonic() - t0 < 7.0
            s, b = await post(c, transfer("S", 3, "22:02:00", 100))   # must see the new rule
            assert b["decision"] == "DECLINE" and b["matched_rules"] == ["R-S"]
    run(go())


# ---- Rule engine: priority ties, disabled rules, stop, facts ---------------------------------

def test_priority_tie_disabled_stop_and_facts():
    a = rule("R-b", {"fact": "f.out_count_10m", "op": "gte", "value": 0}, "HOLD", reason="MULE_ACTIVITY", priority=5)
    b = rule("R-a", {"fact": "f.mins_since_sim_swap", "op": "is_missing", "value": None}, "APPROVE",
             reason="NONE", priority=5, stop=True)
    off = rule("R-off", {"fact": "f.tr_max_60m", "op": "gte", "value": 0}, "DECLINE", enabled=False)

    async def go():
        async with client() as c:
            await post(c, start("S", [a, b, off]))
            s, r = await post(c, transfer("S", 2, "22:01:00", 100))
            # R-a (id < R-b) runs first, matches and stops
            assert r["matched_rules"] == ["R-a"] and r["decision"] == "APPROVE" and r["reason_codes"] == ["NONE"]
            # facts: every fact read by enabled rules (even R-b, not evaluated); disabled rule's facts absent
            assert set(r["facts"]) == {"f.out_count_10m", "f.mins_since_sim_swap"}
            assert r["facts"]["f.mins_since_sim_swap"] is None
    run(go())


# ---- Features & built-ins -------------------------------------------------------------------

def test_features_and_builtins():
    keys = ["f.agents_90m", "f.cash_count_60m", "f.cash_max_45m", "f.cashouts_10m", "f.last_out_memo",
            "f.last_memo", "f.mins_since_out", "f.out_sum_30m_inc", "f.out_sum_30m", "f.out_cnt_60m",
            "f.dev_big_60m", "f.devices_60m", "f.mins_since_login", "f.mins_since_fail", "f.new_device",
            "f.mins_since_device_change", "f.last_reset_method", "f.mins_since_reset", "f.dev_people_60m",
            "f.cust_amt_60m", "f.out_new_sum_90m", "f.tr_max_60m", "f.payers_60m", "f.senders_to_cp_60m",
            "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
            "counterparty.is_new", "counterparty.first_seen_days", "counterparty.mins_since_beneficiary_add",
            "f.card_max_120m", "f.small_card_10m", "f.bills_20m"]
    reader = rule("R-read", {"any": [{"fact": k, "op": "is_missing", "value": "x"} for k in keys]}, "APPROVE",
                  reason="NONE")

    async def go():
        async with client() as c:
            await post(c, start("S", [reader]))
            seq = iter(range(2, 100))
            cash = lambda hh, amt, agent, memo=None: ev("S", next(seq), "MFS_CASHOUT", hh, customer=CUST,  # noqa
                                                         account_id="A-1", amount=amt, agent_id=agent,
                                                         geo="Dhaka", **({"memo": memo} if memo else {}))
            await post(c, login("S", next(seq), "22:00:00", True))
            await post(c, login("S", next(seq), "22:01:00", False, device="D-2"))
            await post(c, ev("S", next(seq), "DEVICE_CHANGE", "22:02:00", customer=CUST, old_device_id="D-1",
                             new_device_id="D-2"))
            await post(c, ev("S", next(seq), "PASSWORD_RESET", "22:03:00", customer=CUST, device_id="D-1",
                             method="SMS_OTP"))
            await post(c, ev("S", next(seq), "BENEFICIARY_ADD", "22:04:00", customer=CUST,
                             beneficiary={"account_id": "X-1", "bank": "B", "name": "N"}))
            await post(c, transfer("S", next(seq), "22:05:00", 20000, memo="rent"))          # new payee X-1
            await post(c, login("S", next(seq), "22:06:00", True, cust=CUST2))                # other customer, D-1
            await post(c, transfer("S", next(seq), "22:07:00", 500, cp="X-1", acct="A-2", cust=CUST2,
                                   first_seen="2026-01-01"))
            s, b = await post(c, cash("22:10:00", 3000, "AG-1", memo="cash"))
            f = b["facts"]
            assert f["f.agents_90m"] == 1                 # current counts
            assert f["f.cash_count_60m"] == 0 and f["f.cash_max_45m"] is None and f["f.cashouts_10m"] == 0
            assert f["f.last_out_memo"] == "rent" and f["f.last_memo"] == "rent"
            assert f["f.mins_since_out"] == 5
            assert f["f.out_sum_30m_inc"] == 23000 and f["f.out_sum_30m"] == 20000
            assert f["f.dev_big_60m"] is None              # MFS cash-out has no device_id
            assert f["txn.geo_is_home"] is True and f["txn.hour"] == 22
            assert f["account.balance"] == 80000
            assert f["txn.amount_pct_of_monthly_avg"] == 10
            assert f["counterparty.is_new"] is None        # not a transfer
            assert f["f.mins_since_login"] == 10 and f["f.mins_since_fail"] == 9
            assert f["f.new_device"] == "D-2" and f["f.mins_since_device_change"] == 8
            assert f["f.last_reset_method"] == "SMS_OTP" and f["f.mins_since_reset"] == 7
            assert f["f.card_max_120m"] is None and f["f.small_card_10m"] is None   # no card_id
            s, b = await post(c, cash("22:20:00", 1000, "AG-2"))
            assert b["facts"]["f.agents_90m"] == 2 and b["facts"]["f.cashouts_10m"] == 1
            assert b["facts"]["f.last_out_memo"] == "cash"
            assert b["facts"]["f.cash_max_45m"] == 3000
            s, b = await post(c, transfer("S", next(seq), "22:30:00", 15000, cp="X-1"))
            f = b["facts"]
            assert f["f.last_out_memo"] is None            # latest (cash-out) has no memo: no fallback
            assert f["f.last_memo"] == "rent"
            assert f["counterparty.mins_since_beneficiary_add"] == 26
            assert f["counterparty.is_new"] is True and f["counterparty.first_seen_days"] is None
            assert f["f.dev_people_60m"] == 2              # C-1 and C-2 used D-1
            assert f["f.devices_60m"] == 2                 # C-1 logged in from D-1 and D-2
            assert f["f.cust_amt_60m"] == 20000            # transfers + logins of C-1 (logins skipped)
            assert f["f.out_new_sum_90m"] == 20000
            assert f["f.tr_max_60m"] == 20000
            assert f["f.payers_60m"] == 2 and f["f.senders_to_cp_60m"] == 2
            assert f["f.dev_big_60m"] == 1
            assert f["f.out_cnt_60m"] == 3
            s, b = await post(c, transfer("S", next(seq), "22:31:00", 10, cp="X-5", first_seen="2026-12-01"))
            assert b["facts"]["counterparty.first_seen_days"] == 9
            assert b["facts"]["counterparty.mins_since_beneficiary_add"] is None
    run(go())


# ---- Memory cleanup does not break duplicates of a live night --------------------------------

def test_session_cleanup():
    async def go():
        async with client() as c:
            await post(c, start("S"))
            end = ev("S", 2, "SESSION_END", "22:05:00")
            assert (await post(c, end))[1]["decision"] == "ACK"
            assert (await post(c, end))[1]["decision"] == "ACK"     # duplicate still answered
            main.cleanup_sessions(now=time.monotonic() + 10 ** 6)
            assert "S" not in main.sessions
    run(go())
