"""Restart safety: a night rebuilt from its journal answers exactly as before."""
from __future__ import annotations

import tempfile

from app import journal, main
from tests.test_checklist import StubCompiler2
from tests.test_engine import client, ev, post, rule, run, start, transfer


def test_restart_restores_ledger_holds_freeze_and_duplicates(monkeypatch):
    monkeypatch.setattr(journal, "ENABLED", True)
    monkeypatch.setattr(journal, "STATE_DIR", tempfile.mkdtemp())
    main.compiler = StubCompiler2()
    hold = rule("R-H", {"fact": "event.amount", "op": "gte", "value": 1000}, "HOLD", "MULE_ACTIVITY", priority=1)
    frz = rule("R-F", {"fact": "event.amount", "op": "gte", "value": 50000}, "DECLINE", freeze=True, priority=0, stop=True)

    async def go():
        async with client() as c:
            assert (await post(c, start("J", rules=[hold, frz], cap=1)))[0] == 200
            a = await post(c, transfer("J", 2, "22:01:00", 500))                 # APPROVE 99500
            b = await post(c, transfer("J", 3, "22:02:00", 2000))                # HOLD 97500 (cap used)
            d = await post(c, transfer("J", 4, "22:03:00", 3000))                # cap full -> APPROVE 94500
            e = await post(c, ev("J", 5, "ANALYST_VERDICT", "22:04:00", ref_seq=3, verdict="FRAUD"))
            f = await post(c, transfer("J", 6, "22:05:00", 60000, rail="INTERNAL", cp="A-2"))  # DECLINE+FREEZE
            assert b[1]["decision"] == "HOLD" and d[1]["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
            assert f[1]["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
            before = {s: main.sessions["J"].bank.accounts[s].available for s in ("A-1", "A-2")}

            # ---- the process dies; a new one starts from the journal ----
            main.sessions.clear()
            assert await main.restore_sessions() == 1
            bank = main.sessions["J"].bank
            assert {s: bank.accounts[s].available for s in ("A-1", "A-2")} == before == {"A-1": 96500, "A-2": 5000}
            assert bank.accounts["A-1"].frozen and bank.capacity == {"2026-12-10T22": 1}
            assert not bank.holds[3].open                                          # released by FRAUD
            # duplicates repeat the stored answers; a changed payload is a mismatch
            for seq, amt, want in ((2, 500, a), (3, 2000, b), (4, 3000, d)):
                assert await post(c, transfer("J", seq, f"22:0{seq - 1}:00", amt)) == want
            assert await post(c, ev("J", 5, "ANALYST_VERDICT", "22:04:00", ref_seq=3, verdict="FRAUD")) == e
            assert (await post(c, transfer("J", 2, "22:01:00", 501)))[0] == 409
            # the night goes on with the restored rules and state
            g = await post(c, transfer("J", 7, "22:06:00", 100))
            assert g[1]["reason_codes"] == ["ACCOUNT_FROZEN"] and g[1]["balance_after"] == 96500
            h = await post(c, ev("J", 8, "SALARY_CREDIT", "22:07:00", customer={"id": "C-2", "segment": "SALARIED", "age_band": "26-35", "avg_monthly_out": 1, "home_geo": "Dhaka", "account_age_days": 1, "last_active_days": 1}, account_id="A-2", amount=10, source="X"))
            assert h[1]["balance_after"] == 5010
    run(go())
