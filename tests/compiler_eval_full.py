"""Live, broad check of the LLM compiler: every feature, built-in fact and desk phrasing.

Compares by BEHAVIOUR, not by JSON shape: both trees are evaluated on many fact assignments
built from the values the trees mention (plus missing/null and neighbours). Any UNDEFINED.*
fact is always missing, so differently named undefined facts are equivalent.

usage: NIGHTWATCH_CACHE=<scratch file> python -m tests.compiler_eval_full [--single]
  default: the whole list is compiled as one ruleset (batched calls, as in production)
  --single: one call per text
"""
from __future__ import annotations

import asyncio
import itertools
import json
import random
import sys
import time

from app.rules.compiler import Compiler
from app.rules.evaluator import eval_cond, facts_read


def L(f, op, v=None):
    return {"fact": f, "op": op, "value": v}


def ALL(*c):
    return {"all": list(c)}


def ANY(*c):
    return {"any": list(c)}


def NOT(c):
    return {"not": c}


def T(dec, reason, freeze=False):
    return {"decision": dec, "reason": reason, "freeze": freeze}


H_ATO, H_MULE = T("HOLD", "ACCOUNT_TAKEOVER"), T("HOLD", "MULE_ACTIVITY")
D_CT, D_ATO = T("DECLINE", "CARD_TESTING"), T("DECLINE", "ACCOUNT_TAKEOVER")
K = "and keep checking the rest."
OUT4 = "outgoing payments (transfers, MFS cash-outs, card payments or bill payments)"

# (text, when, then, stop)
CASES = [
    # ---- card features: same concept, window decides ---------------------------------------
    (f"Decline it as card testing when the card has been used for 3 or more card payments in the 5 minutes before this one, {K}",
     L("f.card_cnt_5m", "gte", 3), D_CT, False),
    (f"Decline it as card testing if the number of earlier card payments with the same card in the 10 minutes before this event is at least 4, {K}",
     L("f.card_count_10m", "gte", 4), D_CT, False),
    (f"Decline it as card testing if the number of earlier card payments with the same card in the 15 minutes before this event is more than 4, {K}",
     L("f.card_txn_15m", "gt", 4), D_CT, False),
    (f"Hold it for the analysts as card testing when the same card was used for 6 or more card payments in the 30 minutes before this one, {K}",
     L("f.card_30m", "gte", 6), T("HOLD", "CARD_TESTING"), False),
    (f"Decline it as card testing when the largest amount among the card payments with this card in the 120 minutes before this event, counting this payment too, is at least 20000 Taka, {K}",
     L("f.card_max_120m", "gte", 20000), D_CT, False),
    (f"Decline it as card testing when the largest amount among the earlier card payments with the same card in the 30 minutes before this one, not counting this one, is less than 500, {K}",
     L("f.card_max_30m", "lt", 500), D_CT, False),
    (f"If the card has been used for 5 or more card payments of at most 100 Taka in the 10 minutes before this one, decline it as card testing, freeze the account, and don't check any further rules.",
     L("f.small_card_10m", "gte", 5), T("DECLINE", "CARD_TESTING", True), True),
    # ---- cash-outs ------------------------------------------------------------------------------
    (f"Hold it for the analysts as mule activity when this customer made at least 3 MFS cash-outs in the 60 minutes before this one, {K}",
     L("f.cash_count_60m", "gte", 3), H_MULE, False),
    (f"Hold it for the analysts as mule activity when the account made 2 or more MFS cash-outs in the 10 minutes before this one, {K}",
     L("f.cashouts_10m", "gte", 2), H_MULE, False),
    (f"Hold it for the analysts as mule activity when the largest amount among this account's earlier MFS cash-outs in the 45 minutes before this one is more than 15000, {K}",
     L("f.cash_max_45m", "gt", 15000), H_MULE, False),
    (f"Hold it for the analysts as mule activity when the number of different MFS agents among this account's MFS cash-outs in the 90 minutes before this one, counting this cash-out too, is at least 3, {K}",
     L("f.agents_90m", "gte", 3), H_MULE, False),
    # ---- bills, payees -----------------------------------------------------------------------------
    (f"Hold it for the analysts as an account takeover when the account paid 5 or more bills in the 20 minutes before this one, {K}",
     L("f.bills_20m", "gte", 5), H_ATO, False),
    (f"Hold it for the analysts as mule activity when the number of different accounts that sent transfers to this payee account in the 30 minutes before this one, counting this transfer, is at least 3, {K}",
     L("f.cp_senders_30m", "gte", 3), H_MULE, False),
    (f"Hold it for the analysts as mule activity when the number of different accounts that sent transfers to this payee account in the 60 minutes before this one, counting this transfer too, is at least 5, {K}",
     L("f.senders_to_cp_60m", "gte", 5), H_MULE, False),
    (f"Hold it for the analysts as mule activity if the number of different accounts that sent transfers to this payee account in the 60 minutes before this one, not counting this transfer, is at least 4. Keep checking the rest.",
     L("f.payers_60m", "gte", 4), H_MULE, False),
    (f"Hold it for the analysts as mule activity when 3 or more different accounts have sent transfers to this same payee account in the 15 minutes before this event, counting this transfer too, {K}",
     L("f.senders_15m", "gte", 3), H_MULE, False),
    # ---- customer / device ---------------------------------------------------------------------
    (f"Hold it for the analysts as an account takeover when the total amount of this customer's earlier transfers or logins in the 60 minutes before this one is more than 100000 Taka, {K}",
     L("f.cust_amt_60m", "gt", 100000), H_ATO, False),
    (f"Hold it for the analysts as mule activity when the same device made at least 2 transfers or MFS cash-outs of 10000 Taka or more in the 60 minutes before this one, {K}",
     L("f.dev_big_60m", "gte", 2), H_MULE, False),
    (f"Decline it as an account takeover when there were 3 or more failed logins on this device in the 30 minutes before this event, {K}",
     L("f.dev_fail_30m", "gte", 3), D_ATO, False),
    (f"Hold it for the analysts as an account takeover when at least 2 different customers logged in or made transfers on this device in the 60 minutes before this one, {K}",
     L("f.dev_people_60m", "gte", 2), H_ATO, False),
    (f"Hold it for the analysts as an account takeover when the customer logged in from more than 2 different devices in the 60 minutes before this one, {K}",
     L("f.devices_60m", "gt", 2), H_ATO, False),
    (f"Hold it for the analysts as an account takeover when the customer failed to log in 3 or more times in the 25 minutes before this one, {K}",
     L("f.failed_25m", "gte", 3), H_ATO, False),
    (f"Hold it for the analysts as an account takeover when the customer failed to log in at least 4 times in the 20 minutes before this one, {K}",
     L("f.failed_logins_20m", "gte", 4), H_ATO, False),
    (f"Hold it for the analysts as an account takeover when the customer failed to log in at least 2 times in the 50 minutes before this one, {K}",
     L("UNDEFINED.failed_logins_50m", "gte", 2), H_ATO, False),
    # ---- latest-value and minutes-since ---------------------------------------------------------
    (f"Hold it for the analysts as a social engineering scam when the memo on this account's latest earlier transfer contains any of these, ignoring case: \"gift\", \"উপহার\", {K}",
     L("f.last_memo", "contains_any", ["gift", "উপহার"]), T("HOLD", "SOCIAL_ENGINEERING_SCAM"), False),
    (f"Hold it for the analysts as mule activity when the memo on this account's latest earlier transfer or MFS cash-out is \"rent\", {K}",
     L("f.last_out_memo", "eq", "rent"), H_MULE, False),
    (f"Decline it as an account takeover when the method of the customer's latest password reset is \"SMS_OTP\", {K}",
     L("f.last_reset_method", "eq", "SMS_OTP"), D_ATO, False),
    (f"Hold it for the analysts as an account takeover when the customer's latest failed login was 10 minutes ago or less, {K}",
     L("f.mins_since_fail", "lte", 10), H_ATO, False),
    (f"Hold it for the analysts as an account takeover when the customer's latest successful login was more than 5 minutes ago, {K}",
     L("f.mins_since_login", "gt", 5), H_ATO, False),
    (f"Hold it for the analysts as mule activity when this account's latest earlier outgoing payment (a transfer, MFS cash-out, card payment or bill payment) was less than 2 minutes before this one, {K}",
     L("f.mins_since_out", "lt", 2), H_MULE, False),
    (f"Decline it as an account takeover when the customer's password was reset 30 minutes ago or less, {K}",
     L("f.mins_since_reset", "lte", 30), D_ATO, False),
    (f"Decline it as an account takeover when the customer changed device 15 minutes ago or less, {K}",
     L("f.mins_since_device_change", "lte", 15), D_ATO, False),
    (f"Decline it as an account takeover when the new device of the customer's latest device change is \"D-99\", {K}",
     L("f.new_device", "eq", "D-99"), D_ATO, False),
    # ---- outgoing counts and sums --------------------------------------------------------------
    (f"Hold it for the analysts as an account takeover when the account made at least 6 {OUT4} in the 60 minutes before this one, {K}",
     L("f.out_cnt_60m", "gte", 6), H_ATO, False),
    (f"Hold it for the analysts as an account takeover when the number of {OUT4} from the same account in the 25 minutes before this one is at least 3, {K}",
     L("f.out_count_25m", "gte", 3), H_ATO, False),
    (f"Hold it for the analysts as mule activity when the sum of this account's earlier transfers to payees it had never paid before, in the 90 minutes before this one, is at least 50000 Taka, {K}",
     L("f.out_new_sum_90m", "gte", 50000), H_MULE, False),
    (f"Decline it as an account takeover when the total amount of {OUT4} from the same account in the 30 minutes before this one, counting this payment too, is more than 80000, {K}",
     L("f.out_sum_30m_inc", "gt", 80000), D_ATO, False),
    (f"Decline it as an account takeover when the total amount of {OUT4} from the same account in the 30 minutes before this one, not counting this one, is more than 80000, {K}",
     L("f.out_sum_30m", "gt", 80000), D_ATO, False),
    (f"Hold it for the analysts as an account takeover when the total amount of {OUT4} from the same account in the 90 minutes before this one is at least 200000, {K}",
     L("f.out_sum_90m", "gte", 200000), H_ATO, False),
    (f"Hold it for the analysts as mule activity when the largest earlier transfer amount from this account in the 60 minutes before this one is at least 40000, {K}",
     L("f.tr_max_60m", "gte", 40000), H_MULE, False),
    # ---- built-ins -------------------------------------------------------------------------------
    (f"Decline it as an account takeover when what the customer could still spend from the account just before this event is less than 1000 Taka, {K}",
     L("account.balance", "lt", 1000), D_ATO, False),
    (f"Hold it for the analysts as an account takeover when the hour on a clock in Dhaka is one of these: 0, 1, 2, 3, {K}",
     L("txn.hour", "in", [0, 1, 2, 3]), H_ATO, False),
    (f"Hold it for the analysts as an account takeover when whether this event was made at the customer's home place is false, {K}",
     L("txn.geo_is_home", "eq", False), H_ATO, False),
    (f"Approve it with no fraud reason and don't check any further rules when it is not the case that the event's place is the customer's home place.",
     NOT(L("txn.geo_is_home", "eq", True)), T("APPROVE", "NONE"), True),
    (f"Approve it with no fraud reason when this customer first paid the payee more than 30 days ago, {K}",
     L("counterparty.first_seen_days", "gt", 30), T("APPROVE", "NONE"), False),
    (f"Decline it as mule activity and freeze the account when the bank's analysts have confirmed the payee as a fraudster. Don't check any further rules.",
     L("counterparty.confirmed_fraud", "eq", True), T("DECLINE", "MULE_ACTIVITY", True), True),
    (f"Decline it as a dormant reactivation when both the customer was last active more than 365 days before tonight and the amount as a percentage of the customer's average monthly outgoing is at least 300. Keep checking the rest.",
     ALL(L("event.customer.last_active_days", "gt", 365), L("txn.amount_pct_of_monthly_avg", "gte", 300)), T("DECLINE", "DORMANT_REACTIVATION"), False),
    (f"Hold it for the analysts as mule activity if the payee was added as a beneficiary by this customer less than 10 minutes ago, {K}",
     L("counterparty.mins_since_beneficiary_add", "lt", 10), H_MULE, False),
    # ---- event fields, enums in plain words, types -------------------------------------------
    (f"If the transfer is sent by RTGS and the customer is aged 60 or more and the memo contains any of these, ignoring case: \"lottery\", \"prize\", \"লটারি\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     ALL(L("event.rail", "eq", "RTGS"), L("event.customer.age_band", "eq", "60+"), L("event.memo", "contains_any", ["lottery", "prize", "লটারি"])), T("HOLD", "SOCIAL_ENGINEERING_SCAM"), False),
    (f"Hold it for the analysts as a social engineering scam for elderly customers whose account is less than 30 days old, {K}",
     ALL(L("event.customer.segment", "eq", "ELDERLY"), L("event.customer.account_age_days", "lt", 30)), T("HOLD", "SOCIAL_ENGINEERING_SCAM"), False),
    (f"Decline it as card testing when the card was used online and the merchant's country is none of these: \"BD\", {K}",
     ALL(L("event.entry_mode", "eq", "ONLINE"), L("event.merchant.country", "not_in", ["BD"])), D_CT, False),
    (f"Hold it for the analysts as mule activity when the bill is for \"ELECTRICITY\" and the amount is more than 20000, {K}",
     ALL(L("event.biller_category", "eq", "ELECTRICITY"), L("event.amount", "gt", 20000)), H_MULE, False),
    (f"Hold it for the analysts as mule activity when the MFS agent who paid the cash out is \"AG-7\", {K}",
     L("event.agent_id", "eq", "AG-7"), H_MULE, False),
    (f"If the amount equals the string \"7000\", decline it as mule activity and keep checking the rest.",
     L("event.amount", "eq", "7000"), T("DECLINE", "MULE_ACTIVITY"), False),
    (f"If whether the payee is new equals the number 1, decline it as mule activity and keep checking the rest.",
     L("counterparty.is_new", "eq", 1), T("DECLINE", "MULE_ACTIVITY"), False),
    (f"Approve it with no fraud reason when the amount is more than -5, {K}",
     L("event.amount", "gt", -5), T("APPROVE", "NONE"), False),
    (f"Hold it for the analysts as a social engineering scam when the memo is missing or null and the payee's bank is \"Eastern Bank\", {K}",
     ALL(L("event.memo", "is_missing"), L("event.counterparty.bank", "eq", "Eastern Bank")), T("HOLD", "SOCIAL_ENGINEERING_SCAM"), False),
    (f"Hold it for the analysts as mule activity when the event is a transfer or an MFS cash-out and the customer is aged 18 to 25, {K}",
     ALL(L("event.type", "in", ["TRANSFER", "MFS_CASHOUT"]), L("event.customer.age_band", "eq", "18-25")), H_MULE, False),
    # ---- structure -----------------------------------------------------------------------------------
    (f"Approve it with no fraud reason when all of an empty list of conditions are met, which is always true, {K}",
     ALL(), T("APPROVE", "NONE"), False),
    (f"If the customer's segment is one of an empty list of values, which is never true, approve it with no fraud reason and keep checking the rest.",
     L("event.customer.segment", "in", []), T("APPROVE", "NONE"), False),
    (f"Hold it for the analysts as an account takeover. This applies when either both the SIM was swapped 30 minutes ago or less and the payee is new, or the amount is 100000 Taka or more. Keep checking the rest.",
     ANY(ALL(L("f.mins_since_sim_swap", "lte", 30), L("counterparty.is_new", "eq", True)), L("event.amount", "gte", 100000)), H_ATO, False),
    (f"Decline it as an account takeover when it is not the case that both the geo is \"Dhaka\" and the device is \"D-1\", {K}",
     NOT(ALL(L("event.geo", "eq", "Dhaka"), L("event.device_id", "eq", "D-1"))), D_ATO, False),
    (f"If the customer's risk score is at least 80, decline it as an account takeover and don't check any further rules.",
     L("UNDEFINED.risk_score", "gte", 80), D_ATO, True),
    (f"Hold it for the analysts as an account takeover if the account made 2 or more {OUT4} in the 45 minutes before this one, and keep checking the rest.",
     L("UNDEFINED.out_count_45m", "gte", 2), H_ATO, False),
]


# ---- behavioural equivalence ---------------------------------------------------------------

def _values(cond, out):
    if isinstance(cond, dict):
        for k in ("all", "any"):
            if k in cond:
                for c in cond[k]:
                    _values(c, out)
        if "not" in cond:
            _values(cond["not"], out)
        if "fact" in cond:
            v = cond.get("value")
            out.setdefault(cond["fact"], []).extend(v if isinstance(v, list) else [v])


def _candidates(vals):
    c = [None, True, False, 0, "", "x"]
    for v in vals:
        c.append(v)
        if type(v) is int:
            c += [v - 1, v + 1]
        if isinstance(v, str):
            c += [v.upper(), v.lower(), v + " z"]
    out = []
    for v in c:
        if not any(type(v) is type(o) and v == o for o in out):
            out.append(v)
    return out


def equivalent(a, b, trials=600) -> bool:
    vals: dict = {}
    _values(a, vals)
    _values(b, vals)
    facts = [f for f in vals if not f.startswith("UNDEFINED.")]
    cands = {f: _candidates(vals[f]) for f in facts}
    rng = random.Random(7)
    space = 1
    for f in facts:
        space *= len(cands[f])
    if space <= trials:
        combos = itertools.product(*(cands[f] for f in facts))
    else:
        combos = ([rng.choice(cands[f]) for f in facts] for _ in range(trials))
    for combo in combos:
        env = dict(zip(facts, combo))
        get = lambda k: env.get(k)  # noqa: E731  UNDEFINED.* -> None
        if eval_cond(a, get) != eval_cond(b, get):
            return False
    return True


async def main():
    single = "--single" in sys.argv
    comp = Compiler()
    comp.cache = {}
    t0 = time.monotonic()
    if single:
        async def one(t):
            try:
                return await comp.compile_text(t)
            except Exception as e:  # noqa: BLE001
                return {"error": str(e)}
        got = await asyncio.gather(*(one(c[0]) for c in CASES))
    else:
        raw = {"version": "eval", "default": {"decision": "APPROVE", "reason": "NONE"},
               "rules": [{"id": f"R-{i:02d}", "priority": i, "enabled": True, "text": c[0]}
                         for i, c in enumerate(CASES)]}
        import app.rules.compiler as cm
        cm.TOTAL_CAP_S = 300
        compiled, _ = await comp.compile_ruleset(raw)
        got = [{"when": r["when"], "then": r["then"], "stop": r["stop"]} if r["when"] is not None
               else {"error": "not compiled"} for r in compiled["rules"]]
    dt = time.monotonic() - t0
    ok = 0
    for i, ((text, when, then, stop), g) in enumerate(zip(CASES, got)):
        if "error" in g:
            good, why = False, g["error"]
        else:
            bad = []
            if not equivalent(when, g["when"]):
                bad.append("condition")
            if {**then, "freeze": then.get("freeze", False)} != g["then"]:
                bad.append("then")
            if stop != g["stop"]:
                bad.append("stop")
            good, why = not bad, ", ".join(bad)
        ok += good
        if not good:
            print(f"BAD #{i:02d} [{why}] {text[:90]}...")
            print("     want:", json.dumps({"when": when, "then": then, "stop": stop}, ensure_ascii=False))
            print("     got: ", json.dumps(g, ensure_ascii=False))
    print(f"\n{ok}/{len(CASES)} behave correctly ({dt:.1f}s total)")
    return 0 if ok == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
