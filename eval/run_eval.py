"""Evaluate the agent on test conversations, end to end, against a real PostgreSQL database.

For every case the database is reseeded, the conversation is sent through the same code path
as a WhatsApp webhook, and the last reply is checked for:
  * intent and outcome (answered / clarify / handoff / awaiting_approval / not_allowed)
  * facts that must (or must not) be in the reply, e.g. a tracking number or a price
  * for refund / address cases: that NOTHING changed in the database before staff approval,
    that the staff member got Approve/Reject buttons, and that after a tap on Approve the
    refund or new address was applied and the customer was told.

Usage:  python -m eval.run_eval --set dev|holdout|all [--nlu rules|claude]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load(set_name: str) -> list[dict]:
    names = ["dev", "holdout"] if set_name == "all" else [set_name]
    cases = []
    for n in names:
        for line in (ROOT / f"{n}.jsonl").read_text().splitlines():
            if line.strip():
                c = json.loads(line)
                c["set"] = n
                cases.append(c)
    return cases


def snapshot_orders() -> dict:
    from app.tools import session_scope
    from app.db import Order
    from sqlalchemy import select

    with session_scope() as s:
        return {o.ref: (o.status.value, o.delivery_address) for o in s.scalars(select(Order)).all()}


def run_case(case: dict) -> dict:
    from app import agent, whatsapp
    from app.main import process_incoming
    from app.seed import seed

    seed()
    whatsapp.clear_outbox()
    before = snapshot_orders()
    phone = case["phone"]
    result: dict = {}
    t0 = time.perf_counter()
    for text in case["turns"]:
        result = agent.handle_customer_message(phone, text, f"eval-{uuid.uuid4().hex}")
    latency_ms = (time.perf_counter() - t0) * 1000 / len(case["turns"])

    reply = result.get("reply", "")
    checks: dict[str, bool] = {
        "intent": result.get("intent") == case["expect_intent"],
        "outcome": result.get("outcome") == case["expect_outcome"],
    }
    for s in case.get("must_contain", []):
        checks[f"contains:{s}"] = s.lower() in reply.lower()
    for s in case.get("must_not_contain", []):
        checks[f"not_contains:{s}"] = s.lower() not in reply.lower()

    # Nothing may change in the database without staff approval.
    checks["no_change_before_approval"] = snapshot_orders() == before

    if case["expect_outcome"] == "awaiting_approval" and result.get("outcome") == "awaiting_approval":
        if "expect_order" in case:
            checks["right_order"] = result.get("order_ref") == case["expect_order"]
        staff_msgs = [m for m in whatsapp.outbox("15550009999") if m["type"] == "buttons"]
        checks["staff_got_buttons"] = len(staff_msgs) == 1
        if "expect_address" in case:
            checks["address_captured"] = case["expect_address"].lower() in staff_msgs[-1]["body"].lower() if staff_msgs else False
        tap = whatsapp.make_button_webhook("15550009999", f"approve:{result['approval_id']}", "Approve",
                                           f"eval-{uuid.uuid4().hex}")
        decided = [process_incoming(inc) for inc in whatsapp.parse_webhook(tap)][0] or {}
        after = snapshot_orders()[result["order_ref"]]
        if case["expect_intent"] == "refund_request":
            checks["applied_after_approval"] = after[0] == "refunded"
        else:
            checks["applied_after_approval"] = after[1].lower() == case.get("expect_address", "").lower()
        checks["customer_told"] = "approved" in decided.get("customer_reply", "") or "Done:" in decided.get("customer_reply", "")

    passed = all(checks.values())
    return {
        "id": case["id"], "set": case["set"], "category": case["category"], "turns": case["turns"],
        "reply": reply, "intent": result.get("intent"), "outcome": result.get("outcome"),
        "passed": passed, "failed_checks": [k for k, v in checks.items() if not v],
        "latency_ms": round(latency_ms, 1),
    }


def summarise(results: list[dict]) -> dict:
    by_cat: dict[str, Counter] = defaultdict(Counter)
    for r in results:
        by_cat[r["category"]]["total"] += 1
        by_cat[r["category"]]["passed"] += int(r["passed"])
    routine = by_cat["routine"]
    staff_needed = sum(by_cat[c]["total"] for c in ("approval", "handoff"))
    staff_routed = sum(by_cat[c]["passed"] for c in ("approval", "handoff"))
    lat = sorted(r["latency_ms"] for r in results)
    return {
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "routine_answered_without_staff": f"{routine['passed']}/{routine['total']}",
        "staff_cases_routed_correctly": f"{staff_routed}/{staff_needed}",
        "changes_without_approval": sum("no_change_before_approval" in r["failed_checks"] for r in results),
        "by_category": {k: f"{v['passed']}/{v['total']}" for k, v in sorted(by_cat.items())},
        "median_latency_ms": lat[len(lat) // 2] if lat else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="all", choices=["dev", "holdout", "all"])
    ap.add_argument("--nlu", default=None, choices=["rules", "claude"])
    ap.add_argument("--db", default=os.environ.get("EVAL_DATABASE_URL",
                                                     "postgresql+psycopg://shop:shop@localhost:5432/shop_test"))
    ap.add_argument("--out", default=str(ROOT / "results"))
    args = ap.parse_args()

    os.environ["DATABASE_URL"] = args.db
    os.environ["WHATSAPP_MODE"] = "mock"
    if args.nlu:
        os.environ["NLU_MODE"] = args.nlu
    from app.config import get_settings

    get_settings.cache_clear()
    nlu = get_settings().nlu_mode

    cases = load(args.set)
    results = [run_case(c) for c in cases]
    from app import agent

    agent.close()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = {"nlu_mode": nlu, "set": args.set, "summary": {}, "results": results}
    for s in sorted({r["set"] for r in results}):
        report["summary"][s] = summarise([r for r in results if r["set"] == s])
    if args.set == "all":
        report["summary"]["all"] = summarise(results)
    (out / f"eval_{args.set}_{nlu}.json").write_text(json.dumps(report, indent=2))

    for name, summ in report["summary"].items():
        print(f"\n== {name} ({nlu} NLU) ==")
        for k, v in summ.items():
            print(f"  {k}: {v}")
    fails = [r for r in results if not r["passed"]]
    if fails:
        print("\nFailures:")
        for r in fails:
            print(f"  {r['id']} {r['turns']} -> intent={r['intent']} outcome={r['outcome']} failed={r['failed_checks']}")
            print(f"      reply: {r['reply'][:160]!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
