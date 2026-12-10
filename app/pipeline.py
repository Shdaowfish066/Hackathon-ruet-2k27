"""Bank state and the decision pipeline (Problem Statement §10)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass

from . import features
from .features import HistItem
from .rules.evaluator import evaluate, facts_read, ordered_rules
from .util import MONEY_IN, MONEY_OUT, get_path, ts_epoch

log = logging.getLogger("nightwatch.pipeline")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}

# How long a SESSION_START / RULES_UPDATE request may wait for compilation before we reply
# ACK and let compilation finish in the background (later events of the night wait for it).
REPLY_BUDGET_S = 6.0   # reply ACK by then even if compiling goes on
WAIT_BUDGET_S = 6.0    # a later event of the session never waits longer than this for a compile


@dataclass
class Account:
    available: int
    customer_id: str
    frozen: bool = False


@dataclass
class Hold:
    account_id: str
    amount: int
    internal_to: str | None
    open: bool = True


def _json_val(v) -> str:
    return json.dumps(v, ensure_ascii=False)


class Bank:
    def __init__(self, config: dict, compiler):
        self.compiler = compiler
        self.hold_cap = config.get("hold_capacity_per_hour", 0)
        self.accounts: dict[str, Account] = {
            a["account_id"]: Account(a["balance"], a["customer_id"]) for a in config["accounts"]
        }
        self.ruleset: dict | None = None
        self.reported: list[str] = []
        self.history: list[HistItem] = []
        self.money: dict[int, dict] = {}          # seq -> processed money event
        self.holds: dict[int, Hold] = {}
        self.capacity: dict[str, int] = {}        # "YYYY-MM-DDTHH" -> holds used
        self.confirmed_fraud: set[str] = set()
        self.oldest_waiting = lambda: None        # set by Session: monotonic arrival of the oldest waiter

    # ---- rules ---------------------------------------------------------------------------

    def _set_ruleset(self, compiled: dict):
        self.ruleset = compiled
        reported = []
        for r in ordered_rules(compiled["rules"]):
            if r.get("when") is not None:
                facts_read(r["when"], reported)
        self.reported = [k for k in reported if features.is_reported(k)]

    async def _patch_late(self, ruleset: dict, late: list):
        """Rules that missed the compile cap join the ruleset as soon as they compile."""
        for rule, task in late:
            c = await task
            if c is None:
                continue
            rule.update(when=c["when"], then=c["then"], stop=c["stop"])
            if self.ruleset is ruleset:
                self._set_ruleset(ruleset)
                log.warning("late rule %s is now active", rule["id"])

    async def _load_rules(self, slot, raw_ruleset: dict, first: bool):
        def release():
            t = self.oldest_waiting()
            return t is not None and time.monotonic() - t >= WAIT_BUDGET_S

        task = asyncio.ensure_future(self.compiler.compile_ruleset(raw_ruleset, release=release))
        replied = False
        try:
            compiled, ok = await asyncio.wait_for(asyncio.shield(task), REPLY_BUDGET_S)
        except asyncio.TimeoutError:
            log.warning("compile slow; replying ACK early (seq %s)", slot.seq)
            slot.reply(200, ACK)
            replied = True
            compiled, ok = await task
        late = compiled.pop("_late", None) or []
        if ok:
            self._set_ruleset(compiled)
            slot.reply(200, ACK)
            if late:
                asyncio.ensure_future(self._patch_late(compiled, late))
            return
        # Compilation failed (Rule Language §1.8)
        if first:
            self._set_ruleset({"version": raw_ruleset.get("version"),
                               "default": raw_ruleset["default"], "rules": []})
        if not replied:
            slot.reply(422, {"error": "COMPILATION_FAILED"})

    # ---- restart: rebuild state from a stored response (app/journal.py) -----------------

    async def restore(self, ev: dict, status: int, body: dict):
        typ, seq = ev["type"], ev["seq"]
        if typ in ("SESSION_START", "RULES_UPDATE"):
            raw = ev["config"]["rules"] if typ == "SESSION_START" else ev["rules"]
            if status == 200:
                # cached texts come back at once; anything else joins later as a late rule
                compiled, ok = await self.compiler.compile_ruleset(raw, release=lambda: True)
                late = compiled.pop("_late", None) or []
                if ok:
                    self._set_ruleset(compiled)
                    if late:
                        asyncio.ensure_future(self._patch_late(compiled, late))
            elif typ == "SESSION_START":
                self._set_ruleset({"version": raw.get("version"), "default": raw["default"], "rules": []})
        elif typ == "ANALYST_VERDICT":
            self._verdict(ev)
        elif typ in MONEY_IN:
            self.accounts[ev["account_id"]].available += ev["amount"]
            self.money[seq] = {"event": ev, "decision": "APPROVE"}
        elif typ in MONEY_OUT:
            acct_id, amount = ev["account_id"], ev["amount"]
            acct = self.accounts[acct_id]
            decision = body.get("decision")
            if any(a.get("type") == "FREEZE" for a in body.get("actions") or []):
                acct.frozen = True
            internal_to = None
            if typ == "TRANSFER" and ev.get("rail") == "INTERNAL":
                internal_to = get_path(ev, "counterparty.account_id")
            if decision == "APPROVE":
                acct.available -= amount
                if internal_to in self.accounts:
                    self.accounts[internal_to].available += amount
            elif decision == "HOLD":
                acct.available -= amount
                self.holds[seq] = Hold(acct_id, amount, internal_to)
                hour_key = ev["ts"][:13]
                self.capacity[hour_key] = self.capacity.get(hour_key, 0) + 1
            self.money[seq] = {"event": ev, "decision": decision}
        self.history.append(HistItem(seq, ts_epoch(ev["ts"]), typ, ev))

    # ---- main entry ----------------------------------------------------------------------

    async def process(self, slot):
        ev = slot.event
        typ = ev["type"]
        t = ts_epoch(ev["ts"])
        if typ == "SESSION_START":
            await self._load_rules(slot, ev["config"]["rules"], first=True)
        elif typ == "RULES_UPDATE":
            await self._load_rules(slot, ev["rules"], first=False)
        elif typ == "ANALYST_VERDICT":
            self._verdict(ev)
            slot.reply(200, ACK)
        elif typ in MONEY_IN:
            slot.reply(200, self._money_in(ev))
        elif typ in MONEY_OUT:
            slot.reply(200, self._money_out(ev, t))
        else:
            slot.reply(200, ACK)
        self.history.append(HistItem(ev["seq"], t, typ, ev))

    # ---- money ---------------------------------------------------------------------------

    def _money_in(self, ev):
        acct = self.accounts[ev["account_id"]]
        acct.available += ev["amount"]
        self.money[ev["seq"]] = {"event": ev, "decision": "APPROVE"}
        return {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                "actions": [], "balance_after": acct.available,
                "explanation": f"APPROVE: {ev['type']} of {ev['amount']} credited; money coming in "
                               f"is always credited."}

    def _money_out(self, ev, t):
        seq = ev["seq"]
        acct_id = ev["account_id"]
        acct = self.accounts[acct_id]
        amount = ev["amount"]

        def system(code, why):
            self.money[seq] = {"event": ev, "decision": "DECLINE"}
            return {"decision": "DECLINE", "reason_codes": [code], "matched_rules": [],
                    "actions": [], "balance_after": acct.available,
                    "explanation": f"DECLINE ({code}): {why}"}

        if acct.frozen:
            return system("ACCOUNT_FROZEN", f"account {acct_id} is frozen.")
        if acct.available < amount:
            return system("INSUFFICIENT_FUNDS",
                          f"available balance {acct.available} is lower than {amount}.")

        # Step 4: rule engine
        cache: dict[str, object] = {}

        def get_fact(k):
            if k not in cache:
                cache[k] = features.compute(k, ev, self, t)
            return cache[k]

        ruleset = self.ruleset or {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
        decision, reasons, matched = evaluate(ruleset, get_fact)
        facts = {k: get_fact(k) for k in self.reported}
        matched_ids = [r["id"] for r in matched]
        by = ", ".join(matched_ids) if matched_ids else "default"
        note = ""

        # Step 5: hold capacity (per Dhaka clock hour of the event)
        hour_key = ev["ts"][:13]
        if decision == "HOLD" and self.capacity.get(hour_key, 0) >= self.hold_cap:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            note = " Hold capacity for this hour was used up, so it was approved."

        # Step 6: freeze
        actions = []
        if decision == "DECLINE" and any(
                r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched):
            actions = [{"type": "FREEZE", "account_id": acct_id}]
            acct.frozen = True

        # Step 7: apply
        internal_to = None
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            internal_to = get_path(ev, "counterparty.account_id")
        if decision == "APPROVE":
            acct.available -= amount
            if internal_to in self.accounts:
                self.accounts[internal_to].available += amount
        elif decision == "HOLD":
            acct.available -= amount
            self.holds[seq] = Hold(acct_id, amount, internal_to)
            self.capacity[hour_key] = self.capacity.get(hour_key, 0) + 1
        self.money[seq] = {"event": ev, "decision": decision}

        fact_txt = ", ".join(f"{k}={_json_val(v)}" for k, v in facts.items())
        explanation = f"{decision} by {by} ({', '.join(reasons)}); facts: {fact_txt or 'none'}.{note}"
        return {"decision": decision, "reason_codes": reasons, "matched_rules": matched_ids,
                "actions": actions, "balance_after": acct.available, "facts": facts,
                "explanation": explanation}

    # ---- analyst verdicts ----------------------------------------------------------------

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        verdict = ev["verdict"]
        if ref >= ev["seq"]:
            return  # still in the future: no effect
        rec = self.money.get(ref)
        if rec is None:
            return  # never processed / given up / not a money event
        if verdict == "FRAUD" and rec["event"]["type"] == "TRANSFER":
            payee = get_path(rec["event"], "counterparty.account_id")
            if payee is not None:
                self.confirmed_fraud.add(payee)
        hold = self.holds.get(ref)
        if hold is None or not hold.open:
            return
        hold.open = False
        if verdict == "FRAUD":
            self.accounts[hold.account_id].available += hold.amount  # released
        else:  # LEGIT: captured (already deducted from available)
            if hold.internal_to in self.accounts:
                self.accounts[hold.internal_to].available += hold.amount
