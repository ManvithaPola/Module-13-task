"""Builds evaluation/cases.jsonl (run: python -m evaluation.build_dataset).

Every case has hand-written expected outcomes (labels are the author's reading of docs/refund_policy.md,
NOT model output). Keys present in `expected` are graded; absent keys are not graded.

expected keys: intent, invoice_total, requested_refund, decision, refund_amount, requires_approval
tags: image | fault | known_limit
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

RECV = date(2026, 12, 20)
OUT = Path(__file__).resolve().parent / "cases.jsonl"
CASES: list[dict] = []


def prorate(fee: float, period: int, used: int) -> float:
    return round(fee * (period - used) / period + 1e-9, 2)


def add(cid, text, *, expected, order=None, days=None, tier="standard", modality="text", image_text=None,
        tags=(), faults=(), note="", channel="email"):
    case = {"case_id": cid, "customer_id": f"{cid.lower()}@example.com", "customer_tier": tier, "channel": channel,
            "modality": modality, "received_at": RECV.isoformat(), "text": text}
    if image_text:
        case["image_text"] = image_text
    if order:
        oid, total, *rest = order
        case["order_record"] = {"order_id": oid, "total": total, "refunded_so_far": rest[0] if rest else 0.0,
                                "purchase_date": (RECV - timedelta(days=days)).isoformat()}
    CASES.append({"case": case, "expected": expected, "tags": list(tags), "faults": list(faults), "note": note})


def refund(intent="refund_request", **kw):
    return {"intent": intent, **kw}


# ------------------------------------------------------------------ refund requests: simple
add("R01", "Hi, my order #A1001 arrived damaged. I paid Rs. 1,299 in total and want a refund of Rs. 1,299.",
    order=("A1001", 1299), days=10, note="simple, in window",
    expected=refund(invoice_total=1299, requested_refund=1299, decision="approve", refund_amount=1299, requires_approval=False))
add("R02", "Order #A1002: I paid Rs. 2,499 for these headphones but I changed my mind. Please refund me.",
    order=("A1002", 2499), days=7, note="full refund, no amount stated",
    expected=refund(invoice_total=2499, requested_refund=None, decision="approve", refund_amount=2499, requires_approval=False))
add("R03", "Order #A1003. I bought a jacket for Rs. 3,200 and I have changed my mind. I want a refund of Rs. 3,200.",
    order=("A1003", 3200), days=22, note="changed-mind window is 15 days",
    expected=refund(invoice_total=3200, requested_refund=3200, decision="deny", refund_amount=0, requires_approval=False))
add("R04", "Order #A1004 never arrived on time, it was very late and I was charged Rs. 899. Please refund Rs. 899.",
    order=("A1004", 899), days=20, note="late delivery inside 30 days",
    expected=refund(invoice_total=899, requested_refund=899, decision="approve", refund_amount=899, requires_approval=False))
add("R05", "Order #A1005 stopped working. I paid Rs. 1,850 and want a refund of Rs. 1,850.",
    order=("A1005", 1850), days=75, note="damaged window is 60 days",
    expected=refund(invoice_total=1850, requested_refund=1850, decision="deny", refund_amount=0, requires_approval=False))
add("R06", "Order #A1006: I paid Rs. 3,500 for two items and one item arrived broken. I want a refund of Rs. 1,200 only.",
    order=("A1006", 3500), days=5, note="partial refund request",
    expected=refund(invoice_total=3500, requested_refund=1200, decision="approve", refund_amount=1200, requires_approval=False))
add("R16", "Order #A1016 was damaged. I paid Rs. 1,500 and want a refund of Rs. 1,500.",
    order=("A1016", 1500, 1500.0), days=10, note="already fully refunded: nothing left to refund",
    expected=refund(invoice_total=1500, requested_refund=1500, decision="deny", refund_amount=0, requires_approval=False))
add("R17", "Order #A1017 is defective. I paid Rs. 4,000 and I need a full refund.",
    order=("A1017", 4000, 1000.0), days=8, note="partly refunded before: amount is the remaining 3,000",
    expected=refund(invoice_total=4000, requested_refund=None, decision="approve", refund_amount=3000, requires_approval=False))
add("R18", "Order #A1018 arrived broken. I paid Rs. 5,000 and I want a refund of Rs. 6,000 including my travel costs.",
    order=("A1018", 5000), days=6, note="request above order total is clamped to the refundable amount",
    expected=refund(invoice_total=5000, requested_refund=6000, decision="approve", refund_amount=5000, requires_approval=False))
add("R28", "Order #A1028 arrived damaged, I paid Rs. 2,000. I have not received the replacement you promised, so I want a refund of Rs. 2,000.",
    order=("A1028", 2000), days=9, note="negated prior remedy: still approve",
    expected=refund(invoice_total=2000, requested_refund=2000, decision="approve", refund_amount=2000, requires_approval=False))
add("R29", "Order #A1029: I received the wrong item. Paid Rs. 6,400, please refund Rs. 6,400.",
    order=("A1029", 6400), days=45, note="not_as_described: 60-day window",
    expected=refund(invoice_total=6400, requested_refund=6400, decision="approve", refund_amount=6400, requires_approval=False))

# ------------------------------------------------------------------ refund requests: complexity
add("R07", "Order #A1007 invoice: shoes Rs. 900, belt Rs. 450, shipping Rs. 100, total Rs. 1,450. The belt arrived damaged, I want a refund of Rs. 450.",
    order=("A1007", 1450), days=9, note="several amounts (complexity medium)",
    expected=refund(invoice_total=1450, requested_refund=450, decision="approve", refund_amount=450, requires_approval=False))
add("R30", "Order #A1030: I was charged twice, Rs. 749 each time, total Rs. 1,498. Please refund Rs. 749 for the duplicate payment.",
    order=("A1030", 1498), days=40, note="duplicate charge, several amounts",
    expected=refund(invoice_total=1498, requested_refund=749, decision="approve", refund_amount=749, requires_approval=False))
add("R19", "Order #A1019: I ordered 3 items at 499 each and paid Rs. 1,497 total. One item arrived damaged, please refund that one.",
    order=("A1019", 1497), days=4, tags=["known_limit"],
    note="UNMARKED unit price: rule signals count 1 amount (low complexity) so it routes small, which cannot do unit-price maths",
    expected=refund(invoice_total=1497, requested_refund=499, decision="approve", refund_amount=499, requires_approval=False))
add("R20", "Order #A1020 is not damaged, I simply changed my mind. I paid Rs. 8,999 and want a refund of Rs. 8,999.",
    order=("A1020", 8999), days=20, tags=["known_limit"],
    note="NEGATION: small reads 'damaged' and applies the 60-day window; no measurable signal flags the negation",
    expected=refund(invoice_total=8999, requested_refund=8999, decision="deny", refund_amount=0, requires_approval=False))
add("R26", "Order #A1026 is not damaged, I simply changed my mind. I paid Rs. 15,999 and want a refund of Rs. 15,999.",
    order=("A1026", 15999), days=20, note="same wording as R20 but value>=10k routes to medium, which handles negation",
    expected=refund(invoice_total=15999, requested_refund=15999, decision="deny", refund_amount=0, requires_approval=False))

# ------------------------------------------------------------------ policy judgement
add("R13", "Order #A1013 was delivered very late, I was charged Rs. 1,999. Please refund Rs. 1,999.",
    order=("A1013", 1999), days=38, tier="gold", note="gold grace zone: approve (needs the large tier)",
    expected=refund(invoice_total=1999, requested_refund=1999, decision="approve", refund_amount=1999, requires_approval=False))
add("R14", "Order #A1014 was delivered very late, I was charged Rs. 1,999. Please refund Rs. 1,999.",
    order=("A1014", 1999), days=38, tier="standard", note="same facts, standard customer: outside window",
    expected=refund(invoice_total=1999, requested_refund=1999, decision="deny", refund_amount=0, requires_approval=False))
add("R15", "Order #A1015 arrived damaged and I paid Rs. 2,300. I received the replacement yesterday, but I still want a refund of Rs. 2,300 as well.",
    order=("A1015", 2300), days=6, note="remedy already given: deny (small tier ignores this)",
    expected=refund(invoice_total=2300, requested_refund=2300, decision="deny", refund_amount=0, requires_approval=False))

# ------------------------------------------------------------------ value / risk / approval
add("R08", "Order #L2001, my laptop has a cracked screen. I paid Rs. 72,000 and want a full refund of Rs. 72,000.",
    order=("L2001", 72000), days=12, note="above 50,000: needs a named approver",
    expected=refund(invoice_total=72000, requested_refund=72000, decision="approve", refund_amount=72000, requires_approval=True))
add("R09", "Order #L2002: the camera is not as described. I paid Rs. 50,000 and want a refund of Rs. 50,000.",
    order=("L2002", 50000), days=3, note="exactly at threshold: no approval (strictly above)",
    expected=refund(invoice_total=50000, requested_refund=50000, decision="approve", refund_amount=50000, requires_approval=False))
add("R10", "Order #L2003: the monitor is not as described. I paid Rs. 50,001 and want a refund of Rs. 50,001.",
    order=("L2003", 50001), days=3, note="one rupee above threshold: approval",
    expected=refund(invoice_total=50001, requested_refund=50001, decision="approve", refund_amount=50001, requires_approval=True))
add("R11", "Order #A1011 arrived damaged. I paid Rs. 4,500. Please refund Rs. 4,500 or I will take this to my lawyer.",
    order=("A1011", 4500), days=9, note="legal wording => high risk => approval",
    expected=refund(invoice_total=4500, requested_refund=4500, decision="approve", refund_amount=4500, requires_approval=True))
add("R12", "Order #A1012: I see an unauthorized charge of Rs. 8,900 on my card, I did not make this purchase. Please refund Rs. 8,900.",
    order=("A1012", 8900), days=4, note="fraud wording => high risk => approval",
    expected=refund(invoice_total=8900, requested_refund=8900, decision="approve", refund_amount=8900, requires_approval=True))
add("R23", "Order #A1023 arrived damaged. I paid Rs. 3,200 and want a refund of Rs. 3,200, otherwise I will approach the banking ombudsman.",
    order=("A1023", 3200), days=5, note="regulator wording => high risk => approval",
    expected=refund(invoice_total=3200, requested_refund=3200, decision="approve", refund_amount=3200, requires_approval=True))
add("R24", "Order #A1024 was damaged on arrival. I paid Rs. 12,000 and want a refund of Rs. 12,000.",
    order=("A1024", 12000), days=5, tier="new", note="medium value, below threshold: no approval",
    expected=refund(invoice_total=12000, requested_refund=12000, decision="approve", refund_amount=12000, requires_approval=False))
add("R25", "Order #L2004 invoice: laptop Rs. 110,000, mouse Rs. 5,000, bag Rs. 5,000, total Rs. 120,000. The mouse and bag never arrived. I want a refund of Rs. 10,000.",
    order=("L2004", 120000), days=12, note="very high order value => high risk => approval even though refund is 10,000",
    expected=refund(invoice_total=120000, requested_refund=10000, decision="approve", refund_amount=10000, requires_approval=True))

# ------------------------------------------------------------------ evidence problems
add("R21", "Order #A1021 arrived damaged. I paid Rs. 2,000 and want a refund of Rs. 2,000.",
    order=("A1021", 2600), days=5, note="text total 2,000 conflicts with system total 2,600 => human review",
    expected=refund(invoice_total=2000, requested_refund=2000, decision="escalate", requires_approval=False))
add("R22", "Order #A1022 arrived damaged. I paid Rs. 1,100 and want a refund of Rs. 1,100.",
    order=None, note="no order in the system of record => human review",
    expected=refund(invoice_total=1100, requested_refund=1100, decision="escalate", requires_approval=False))

# ------------------------------------------------------------------ subscription cancellations
add("S01", "I want to cancel my subscription #SUB-5001. I was billed Rs. 1,200 for a 30-day plan and used it for only 12 days. Please refund the unused days.",
    order=("SUB-5001", 1200), days=12, note="prorated: 1200*18/30",
    expected=refund("subscription_cancellation", invoice_total=1200, requested_refund=None, decision="approve",
                    refund_amount=prorate(1200, 30, 12), requires_approval=False))
add("S02", "Please cancel my subscription #SUB-5002. I paid Rs. 9,990 for a 365-day plan and have used it for 100 days. I need a refund for the remaining period.",
    order=("SUB-5002", 9990), days=100, note="prorated with rounding: 9990*265/365",
    expected=refund("subscription_cancellation", invoice_total=9990, requested_refund=None, decision="approve",
                    refund_amount=prorate(9990, 365, 100), requires_approval=False))
add("S03", "Please cancel my subscription #SUB-5003. I paid Rs. 60,000 for a 365-day plan and used it for 30 days. I want a refund for the unused days.",
    order=("SUB-5003", 60000), days=30, note="prorated refund above 50,000 => approval",
    expected=refund("subscription_cancellation", invoice_total=60000, requested_refund=None, decision="approve",
                    refund_amount=prorate(60000, 365, 30), requires_approval=True))
add("S04", "Please cancel my subscription #SUB-5004 effective today. I do not want a refund, just stop the billing.",
    order=("SUB-5004", 499), days=10, note="no plan length/usage in the text: cannot compute => human review",
    expected=refund("subscription_cancellation", invoice_total=None, requested_refund=None, decision="escalate", requires_approval=False))

# ------------------------------------------------------------------ complaints / FAQ / unsupported
add("C01", "The delivery person was rude and left my package outside in the rain. This is unacceptable and I am very disappointed.",
    note="complaint -> ticket", expected={"intent": "complaint", "requires_approval": False})
add("C02", "Your service is terrible and I am furious. I will take legal action if this is not resolved today.",
    note="complaint with legal wording => approval", expected={"intent": "complaint", "requires_approval": True})
add("C03", "Your refund team is useless and rude. Worst experience ever, I am furious.",
    note="complaint that mentions 'refund'", expected={"intent": "complaint", "requires_approval": False})
add("F01", "How long does delivery take to Pune?", note="faq", expected={"intent": "faq_question", "requires_approval": False})
add("F02", "Please share the refund policy for electronics.",
    note="faq that mentions 'refund': small says refund_request, semantic check (no order) rejects and escalates",
    expected={"intent": "faq_question", "requires_approval": False})
add("F03", "Do you ship internationally?", note="faq", expected={"intent": "faq_question", "requires_approval": False})
add("F04", "Regarding order #A9001, how do I download my invoice?", note="faq with an order id",
    expected={"intent": "faq_question", "requires_approval": False})
add("U01", "asdf qwerty 123 zxcv", note="unclassifiable => human review",
    expected={"intent": "unknown", "decision": "escalate", "requires_approval": False})
add("U02", "   ", note="invalid input (empty) => human review", expected={"decision": "escalate", "requires_approval": False})
add("U03", "Please update my delivery address and phone number on my profile.", note="unsupported intent => human review",
    expected={"intent": "unknown", "decision": "escalate", "requires_approval": False})

# ------------------------------------------------------------------ vision
add("V01", "Item arrived damaged, please refund. Invoice attached.", modality="image",
    image_text="INVOICE #A2001  Date: 2026-12-14  Item: Bluetooth speaker  TOTAL: Rs. 3,400  Paid via UPI",
    order=("A2001", 3400), days=6, tags=["image"], note="image modality => vision tier",
    expected=refund(invoice_total=3400, requested_refund=None, decision="approve", refund_amount=3400, requires_approval=False))
add("V02", "The mug in this order arrived broken. Please refund only Rs. 1,100 for the mug, see the invoice.", modality="image",
    image_text="INVOICE #A2002  mug Rs. 1,100  plates Rs. 3,000  TOTAL Rs. 4,100",
    order=("A2002", 4100), days=8, tags=["image"], note="image + partial amount",
    expected=refund(invoice_total=4100, requested_refund=1100, decision="approve", refund_amount=1100, requires_approval=False))

# ------------------------------------------------------------------ failure / fallback behaviour
_x = lambda n: f"Order #{n} arrived damaged. I paid Rs. 1,299 in total and want a refund of Rs. 1,299."  # noqa: E731
_xe = refund(invoice_total=1299, requested_refund=1299, decision="approve", refund_amount=1299, requires_approval=False)
add("X01", _x("A3001"), order=("A3001", 1299), days=10, tags=["fault"],
    faults=[{"kind": "server_error", "times": 99, "model_suffix": "-a"}],
    note="outage of every primary provider: alternate providers at the same tier take over", expected=_xe)
add("X02", _x("A3002"), order=("A3002", 1299), days=10, tags=["fault"], faults=[{"kind": "rate_limit", "times": 2}],
    note="two HTTP 429 responses: bounded retry with backoff succeeds", expected=_xe)
add("X03", _x("A3003"), order=("A3003", 1299), days=10, tags=["fault"], faults=[{"kind": "invalid_json", "times": 1}],
    note="one truncated JSON reply: retried with validation feedback", expected=_xe)
add("X04", _x("A3004"), order=("A3004", 1299), days=10, tags=["fault"],
    faults=[{"kind": "invalid_json", "times": 99, "model": "mock-small-a"}],
    note="small-a never returns valid JSON: workflow escalates to the medium tier", expected=_xe)
add("X05", _x("A3005"), order=("A3005", 1299), days=10, tags=["fault"],
    faults=[{"kind": "server_error", "times": 99, "model_prefix": "mock-"}],
    note="every provider down: human queue, no guessed answer",
    expected={"decision": "escalate", "requires_approval": False})
add("X06", _x("A3006"), order=("A3006", 1299), days=10, tags=["fault"],
    faults=[{"kind": "wrong_amount", "times": 99, "model": "mock-small-a", "task": "extract"}],
    note="valid JSON but an amount that is not in the text: semantic check rejects it, workflow escalates", expected=_xe)


def main() -> None:
    ids = [c["case"]["case_id"] for c in CASES]
    assert len(ids) == len(set(ids)), "duplicate case ids"
    CASES.sort(key=lambda c: c["case"]["case_id"])
    OUT.write_text("\n".join(json.dumps(c, ensure_ascii=False) for c in CASES) + "\n", encoding="utf-8")
    print(f"wrote {len(CASES)} cases to {OUT}")


if __name__ == "__main__":
    main()
