"""Live check of the LLM compiler on desk-style texts (costs API calls).

usage: NIGHTWATCH_CACHE=<scratch file> python -m tests.compiler_eval
"""
from __future__ import annotations

import asyncio
import json
import sys
import time

from app.rules.compiler import Compiler


def L(f, op, v):
    return {"fact": f, "op": op, "value": v}


CASES = [
    ("Hold it for the analysts as mule activity when 3 or more different accounts have sent transfers to this same payee account in the 15 minutes before this event, counting this transfer too, and keep checking the rest.",
     {"when": L("f.senders_15m", "gte", 3), "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}),
    ("If the card has been used for 5 or more card payments of at most 100 Taka in the 10 minutes before this one, decline it as card testing, freeze the account, and don't check any further rules.",
     {"when": L("f.small_card_10m", "gte", 5), "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True}, "stop": True}),
    ("Decline it as a dormant reactivation when both the customer was last active more than 365 days before tonight and the amount as a percentage of the customer's average monthly outgoing is at least 300. Keep checking the rest.",
     {"when": {"all": [L("event.customer.last_active_days", "gt", 365), L("txn.amount_pct_of_monthly_avg", "gte", 300)]}, "then": {"decision": "DECLINE", "reason": "DORMANT_REACTIVATION", "freeze": False}, "stop": False}),
    ("If the transfer is sent by RTGS and the customer is aged 60 or more and the memo contains any of these, ignoring case: \"lottery\", \"prize\", \"লটারি\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     {"when": {"all": [L("event.rail", "eq", "RTGS"), L("event.customer.age_band", "eq", "60+"), L("event.memo", "contains_any", ["lottery", "prize", "লটারি"])]}, "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False}, "stop": False}),
    ("Approve it with no fraud reason and don't check any further rules when it is not the case that the event's place is the customer's home place.",
     {"when": {"not": L("txn.geo_is_home", "eq", True)}, "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}, "stop": True}),
    ("If the customer's risk score is at least 80, decline it as an account takeover and don't check any further rules.",
     {"when": L("UNDEFINED.risk_score", "gte", 80), "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": True}),
    ("Hold it for the analysts as an account takeover if the account made 2 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 45 minutes before this one, and keep checking the rest.",
     {"when": L("UNDEFINED.out_count_45m", "gte", 2), "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}),
    ("If whether the payee is new equals the number 1, decline it as mule activity and keep checking the rest.",
     {"when": L("counterparty.is_new", "eq", 1), "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}),
    ("Hold it for the analysts as mule activity when all of these are true: the merchant's category is none of these: \"GROCERY\", the entry mode is something other than \"POS\", and the method of the customer's latest password reset is missing or null. Keep checking the rest.",
     {"when": {"all": [L("event.merchant.category", "not_in", ["GROCERY"]), L("event.entry_mode", "neq", "POS"), L("f.last_reset_method", "is_missing", None)]}, "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}),
    ("Decline it as an account takeover and freeze the account if any one of these is true: the customer changed device 30 minutes ago or less, the customer's password was reset 15 minutes ago or less by the method \"CALL_CENTER\", or the sum of the account's outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 30 minutes before this one, counting this payment too, is more than 200000 Taka. Don't check any further rules.",
     {"when": {"any": [L("f.mins_since_device_change", "lte", 30), {"all": [L("f.mins_since_reset", "lte", 15), L("f.last_reset_method", "eq", "CALL_CENTER")]}, L("f.out_sum_30m_inc", "gt", 200000)]}, "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}),
    ("If the customer's segment is one of an empty list of values, which is never true, approve it with no fraud reason and keep checking the rest.",
     {"when": L("event.customer.segment", "in", []), "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}, "stop": False}),
    ("Hold it for the analysts as mule activity if the number of different accounts that sent transfers to this payee account in the 60 minutes before this one, not counting this transfer, is at least 4, and the payee was added as a beneficiary by this customer less than 10 minutes ago. Keep checking the rest.",
     {"when": {"all": [L("f.payers_60m", "gte", 4), L("counterparty.mins_since_beneficiary_add", "lt", 10)]}, "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}),
]


async def main():
    comp = Compiler()
    comp.cache = {}  # always compile fresh
    ok = 0

    async def one(i, text, exp):
        t0 = time.monotonic()
        try:
            got = await comp.compile_text(text)
        except Exception as e:  # noqa: BLE001
            got = {"error": str(e)}
        return i, text, exp, got, time.monotonic() - t0

    results = await asyncio.gather(*(one(i, t, e) for i, (t, e) in enumerate(CASES)))
    for i, text, exp, got, dt in results:
        good = got == exp
        ok += good
        print(f"{'OK ' if good else 'BAD'} #{i} {dt:5.2f}s  {text[:70]}...")
        if not good:
            print("   expected:", json.dumps(exp, ensure_ascii=False))
            print("   got:     ", json.dumps(got, ensure_ascii=False))
    print(f"\n{ok}/{len(CASES)} correct")
    return 0 if ok == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
