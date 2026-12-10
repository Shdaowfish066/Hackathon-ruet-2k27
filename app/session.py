"""Per-night session: reorder buffer, gap timeout, duplicates (Problem Statement §6, §8.4).

All work for a session runs on the single asyncio event loop. A slot is created for every
accepted seq; the drain loop processes slots strictly in seq order. A gap (missing seq while
later seqs wait) is given up after config.gap_timeout_ms.
"""
from __future__ import annotations

import asyncio
import logging
import time

from . import journal
from .pipeline import Bank
from .util import canonical

log = logging.getLogger("nightwatch.session")


def payload_key(ev: dict) -> str:
    return canonical({k: v for k, v in ev.items() if k != "received_at"})


def err(code: str, status: int):
    return status, {"error": code}


class Slot:
    __slots__ = ("seq", "event", "key", "future", "arrived")

    def __init__(self, seq, event, key, future):
        self.arrived = time.monotonic()
        self.seq = seq
        self.event = event
        self.key = key
        self.future = future

    def reply(self, status: int, body: dict):
        if not self.future.done():
            self.future.set_result((status, body))


class Session:
    def __init__(self, session_id: str, config: dict, compiler):
        self.id = session_id
        self.gap = max(0, config.get("gap_timeout_ms", 1500)) / 1000.0
        self.bank = Bank(config, compiler)
        self.bank.oldest_waiting = self._oldest_waiting
        self.slots: dict[int, Slot] = {}
        self.max_seq = 0
        self.next_seq = 1
        self.given_up: set[int] = set()
        self.draining = False
        self.gap_handle: asyncio.TimerHandle | None = None
        self.last_activity = time.monotonic()
        self.ended = False

    @property
    def accounts(self):
        return self.bank.accounts

    async def submit(self, ev: dict):
        self.last_activity = time.monotonic()
        if ev["type"] == "SESSION_END":
            self.ended = True
        seq = ev["seq"]
        key = payload_key(ev)
        slot = self.slots.get(seq)
        if slot is not None:
            if slot.key != key:
                return err("PAYLOAD_MISMATCH", 409)
            return await asyncio.shield(slot.future)
        if seq in self.given_up or seq < self.next_seq:
            return err("STALE_SEQ", 409)
        loop = asyncio.get_running_loop()
        slot = Slot(seq, ev, key, loop.create_future())
        self.slots[seq] = slot
        self.max_seq = max(self.max_seq, seq)
        self._kick()
        return await asyncio.shield(slot.future)

    @classmethod
    async def restore(cls, session_id: str, records: list, compiler) -> "Session":
        """Rebuild a night from its journal (see app/journal.py)."""
        sess = cls(session_id, records[0]["ev"]["config"], compiler)
        loop = asyncio.get_running_loop()
        for rec in records:
            if "gave_up" in rec:
                sess.given_up.add(rec["gave_up"])
                sess.next_seq = max(sess.next_seq, rec["gave_up"] + 1)
                continue
            ev, seq = rec["ev"], rec["seq"]
            fut = loop.create_future()
            fut.set_result((rec["status"], rec["body"]))
            sess.slots[seq] = Slot(seq, ev, payload_key(ev), fut)
            await sess.bank.restore(ev, rec["status"], rec["body"])
            sess.max_seq = max(sess.max_seq, seq)
            sess.next_seq = max(sess.next_seq, seq + 1)
            if ev["type"] == "SESSION_END":
                sess.ended = True
        return sess

    def _oldest_waiting(self):
        """Arrival time of the oldest slot queued behind the one being processed."""
        times = [s.arrived for q, s in self.slots.items() if q > self.next_seq and not s.future.done()]
        return min(times) if times else None

    # ---- ordering ------------------------------------------------------------------------

    def _kick(self):
        if self.draining:
            return
        if self.next_seq in self.slots:
            self.draining = True
            asyncio.get_running_loop().create_task(self._drain())
        else:
            self._arm_gap()

    async def _drain(self):
        try:
            while True:
                slot = self.slots.get(self.next_seq)
                if slot is None:
                    break
                self._cancel_gap()
                try:
                    await self.bank.process(slot)
                except Exception:  # never leave a request hanging
                    log.exception("processing failed for %s seq %s", self.id, slot.seq)
                    slot.reply(200, {"decision": "ACK", "reason_codes": ["NONE"],
                                     "matched_rules": [], "actions": []})
                status, body = slot.future.result()
                journal.append(self.id, {"seq": slot.seq, "ev": slot.event, "status": status, "body": body})
                self.next_seq += 1
        finally:
            self.draining = False
        self._arm_gap()

    def _cancel_gap(self):
        if self.gap_handle is not None:
            self.gap_handle.cancel()
            self.gap_handle = None

    def _arm_gap(self):
        """Start the gap timer if later events are waiting on a missing next_seq."""
        if self.gap_handle is not None or self.draining:
            return
        if self.max_seq > self.next_seq and self.next_seq not in self.slots:
            loop = asyncio.get_running_loop()
            self.gap_handle = loop.call_later(self.gap, self._gap_fire, self.next_seq)

    def _gap_fire(self, seq: int):
        self.gap_handle = None
        if self.draining or self.next_seq != seq or seq in self.slots:
            self._kick()
            return
        log.info("session %s: giving up seq %s", self.id, seq)
        self.given_up.add(seq)
        journal.append(self.id, {"gave_up": seq})
        self.next_seq += 1
        self._kick()
