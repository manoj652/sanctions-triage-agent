"""Intake: screen each payment's parties and countries, raise alerts, and hold any payment with an open alert."""

from __future__ import annotations

from .audit import AuditLog
from .policy import EMBARGOED
from .screening import ListEntry, screen
from .store import Store


def _party(store: Store, p: dict, role: str) -> dict:
    ref = p[role]
    if "customer_id" in ref:
        c = store.customer(ref["customer_id"])
        if c is None:
            raise ValueError(f"{p['id']}: unknown customer {ref['customer_id']}")
        return c | {"role": role, "is_customer": True}
    country = p.get(f"{role}_country")
    return {
        "id": role,
        "name": ref["name"],
        "type": ref.get("type", "unknown"),
        "dob": None,
        "nationality": [],
        "country": country,
        "role": role,
        "is_customer": False,
    }


def screen_payments(
    store: Store, run_id: str, payments: list[dict], audit: AuditLog, threshold: float = 0.85
) -> dict:
    entries = [ListEntry(**w) for w in store.watchlist()]
    stats = {"payments": 0, "alerts": 0, "released": 0, "held": 0, "duplicates": 0}
    for p in payments:
        if not store.add_payment(p):
            stats["duplicates"] += 1
            audit.write("payment_duplicate", run_id, payment=p["id"])
            continue
        stats["payments"] += 1
        raised = 0
        for role in ("debtor", "creditor"):
            party = _party(store, p, role)
            for h in screen(party["name"], entries, threshold):
                key = f"{p['id']}/{party['id']}/{h.entry_uid}"
                if store.add_alert(
                    {
                        "key": key,
                        "run_id": run_id,
                        "kind": "name",
                        "payment_id": p["id"],
                        "party": party,
                        "entry_uid": h.entry_uid,
                        "matched_name": h.matched_name,
                        "score": h.score,
                    }
                ):
                    raised += 1
                    audit.write("alert_raised", run_id, key=key, score=h.score)
        for field, label in (("creditor_country", "creditor"), ("creditor_bank_country", "creditor_bank")):
            c = p.get(field)
            if c in EMBARGOED:
                key = f"{p['id']}/{label}/{c}"
                party = _party(store, p, "creditor") | {"country": c}
                if store.add_alert(
                    {
                        "key": key,
                        "run_id": run_id,
                        "kind": "country",
                        "payment_id": p["id"],
                        "party": party,
                        "entry_uid": None,
                        "matched_name": c,
                        "score": 1.0,
                    }
                ):
                    raised += 1
                    audit.write("alert_raised", run_id, key=key, kind="country")
        status = "held" if raised else "released"
        store.set_payment(p["id"], status)
        stats["alerts"] += raised
        stats[status] += 1
    return stats


def settle_payment(store: Store, payment_id: str) -> str:
    """Release a payment once none of its alerts is open or escalated; block it if any was confirmed."""
    alerts = store.alerts(payment_id=payment_id)
    if any(a["status"] == "confirmed" for a in alerts):
        status = "blocked"
    elif any(a["status"] in ("open", "escalated", "closed_qa") for a in alerts):
        status = "held"
    else:
        status = "released"
    store.set_payment(payment_id, status)
    return status
