"""Replay a Night file (e.g. Night_Watch_Night_0.json) against a running service and diff.

usage: python tests/replay.py NIGHT_FILE [--base http://localhost:8000] [--fresh]
--fresh gives the session ids a unique suffix so a night can be replayed repeatedly.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
import time
import uuid

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def diff(expected_status, expected_body, status, body) -> list[str]:
    problems = []
    if status != expected_status:
        problems.append(f"status {status} != {expected_status}")
    if expected_status != 200:
        if body.get("error") != expected_body.get("error"):
            problems.append(f"error {body.get('error')} != {expected_body.get('error')}")
        return problems
    for k in GRADED:
        if k in expected_body and body.get(k) != expected_body[k]:
            problems.append(f"{k}: got {body.get(k)!r}, expected {expected_body[k]!r}")
    for k, v in (expected_body.get("facts") or {}).items():
        got = (body.get("facts") or {}).get(k, "<absent>")
        if got != v or type(got) is not type(v):
            problems.append(f"facts[{k}]: got {got!r}, expected {v!r}")
    return problems


async def run(path: str, base: str, fresh: bool) -> int:
    night = json.load(open(path, encoding="utf-8"))
    deliveries = copy.deepcopy(night["deliveries"])
    if fresh:
        suffix = "-" + uuid.uuid4().hex[:6]
        for d in deliveries:
            d["event"]["session_id"] += suffix
    ooo_orders = [w["order"] for w in night.get("waves", []) if w.get("kind") == "ooo"]

    # Group deliveries: sequential ones alone, ooo blocks together (sent concurrently).
    groups, i = [], 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave") == "ooo":
            block = d.get("block")
            j = i
            while j < len(deliveries) and deliveries[j].get("wave") == "ooo" and deliveries[j].get("block") == block:
                j += 1
            items = deliveries[i:j]
            order = ooo_orders[block] if block is not None and block < len(ooo_orders) else None
            if order:
                items.sort(key=lambda x: order.index(x["event"]["seq"]) if x["event"]["seq"] in order else 99)
            groups.append(items)
            i = j
        else:
            groups.append([d])
            i += 1

    fails = total = 0
    async with httpx.AsyncClient(base_url=base, timeout=15) as client:
        r = await client.get("/health")
        print("health:", r.status_code, r.text)

        async def send(d, delay):
            await asyncio.sleep(delay)
            t0 = time.monotonic()
            r = await client.post("/decide", json=d["event"])
            return d, r, time.monotonic() - t0

        for g in groups:
            results = await asyncio.gather(*(send(d, k * 0.05) for k, d in enumerate(g)))
            for d, r, dt in results:
                total += 1
                body = r.json()
                problems = diff(d["status"], d["body"], r.status_code, body)
                tag = "OK " if not problems else "BAD"
                ev = d["event"]
                print(f"{tag} seq={ev['seq']:<3} {ev['type']:<16} {r.status_code} {dt*1000:6.0f}ms "
                      f"{body.get('decision', body.get('error'))}")
                for p in problems:
                    print("      ", p)
                if problems:
                    fails += 1
                    print("       body:", json.dumps(body, ensure_ascii=False))
    print(f"\n{total - fails}/{total} deliveries match")
    return 1 if fails else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("night")
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--fresh", action="store_true")
    a = ap.parse_args()
    sys.exit(asyncio.run(run(a.night, a.base, a.fresh)))
