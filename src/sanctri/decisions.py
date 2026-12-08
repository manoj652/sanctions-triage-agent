"""Human decisions. The agent closes clear false positives within policy; people decide everything else.

* L2 analyst: confirm a potential match (the payment is blocked and a report is due) or clear it (the payment is
  released when no other alert holds it, and the clearance is remembered for this exact party and entry);
* QA reviewer: agree with an agent closure (the payment can go) or disagree (the alert goes to L2).

Decision makers must be named people, never the agent or another machine identity; SANCTRI_ANALYSTS can
restrict who may decide.
"""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timezone

from .audit import AuditLog
from .intake import settle_payment
from .policy import party_hash
from .store import Store

_MACHINE = re.compile(r"(^|[^a-z])(agent|bot|system|service|svc|auto|automation|robot|ai)([^a-z]|$)", re.I)
AGENT = "sanctri-agent"


class DecisionError(ValueError):
    pass


def check_person(name: str) -> str:
    n = (name or "").strip()
    if not n or n.lower() == AGENT or _MACHINE.search(n):
        raise DecisionError("decisions need a named person, not the agent or another machine identity")
    allowed = {c.strip().lower() for c in os.environ.get("SANCTRI_ANALYSTS", "").split(",") if c.strip()}
    if allowed and n.lower() not in allowed:
        raise DecisionError(f"{n} is not an authorised analyst")
    return n


def decide(store: Store, alert_id: str, analyst: str, decision: str, note: str, audit: AuditLog) -> dict:
    a = store.alert(alert_id)
    if a is None:
        raise DecisionError(f"unknown alert {alert_id}")
    if a["status"] != "escalated":
        raise DecisionError(f"{alert_id} is {a['status']}; only escalated alerts take an L2 decision")
    who = check_person(analyst)
    if decision not in ("true_match", "false_positive"):
        raise DecisionError("decision must be true_match or false_positive")
    if len(note.strip()) < 10:
        raise DecisionError("record the basis for the decision (at least 10 characters)")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    disp = a["disposition"] | {"l2": {"by": who, "decision": decision, "note": note, "at": now}}
    if decision == "true_match":
        disp["report_due"] = True
        store.set_alert(alert_id, "confirmed", disp)
    else:
        store.set_alert(alert_id, "cleared", disp)
        if a["party"].get("is_customer") and a["entry_uid"]:
            store.add_decision(
                {
                    "party_id": a["party"]["id"],
                    "entry_uid": a["entry_uid"],
                    "decision": "false_positive",
                    "decided_by": who,
                    "decided_on": date.today().isoformat(),
                    "note": note,
                    "party_hash": party_hash(a["party"]),
                }
            )
    status = settle_payment(store, a["payment_id"])
    audit.write(
        "l2_decision", a["run_id"], alert=alert_id, analyst=who, decision=decision, payment_status=status
    )
    return {"alert": alert_id, "decision": decision, "payment": a["payment_id"], "payment_status": status}


def qa_review(store: Store, alert_id: str, reviewer: str, agree: bool, note: str, audit: AuditLog) -> dict:
    a = store.alert(alert_id)
    if a is None or a["status"] != "closed_qa":
        raise DecisionError(f"{alert_id} is not waiting for QA")
    who = check_person(reviewer)
    disp = a["disposition"] | {"qa": {"by": who, "agree": agree, "note": note}}
    store.set_alert(alert_id, "closed" if agree else "escalated", disp)
    status = settle_payment(store, a["payment_id"])
    audit.write("qa_review", a["run_id"], alert=alert_id, reviewer=who, agree=agree, payment_status=status)
    return {"alert": alert_id, "agree": agree, "payment_status": status}
