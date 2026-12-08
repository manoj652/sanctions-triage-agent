"""Triage policy, enforced in code.

An alert may be closed as a false positive by the agent only when the engine's evidence supports it:

* never for a country (embargo) alert, or when the payment touches an embargoed jurisdiction;
* never when a strong identifier matches (full date of birth, registration number);
* otherwise when the party type conflicts (a company is not a vessel), when the conflicting identifiers weigh 3 or
  more (a full date of birth two or more years apart counts 2; nationality or country 1), or when an analyst
  cleared this exact party against this exact entry within the last 12 months and the party record is unchanged.

The reasons the agent gives must be among the conflicts the engine found. Everything else goes to a human
analyst. A share of closures is sampled for QA by a person.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, timedelta


class PolicyRefused(ValueError):
    def __init__(self, rule: str, message: str):
        super().__init__(message)
        self.rule = rule


EMBARGOED = {"CU", "IR", "KP", "SY"}  # illustrative comprehensive-embargo jurisdictions
STRONG = {"dob", "registration"}


@dataclass(frozen=True)
class Policy:
    close_weight: int = 3
    prior_clearance_days: int = 365
    qa_score: float = 0.99  # closures of exact name matches always go to QA
    qa_sample_every: int = 5  # plus a deterministic 1-in-5 sample


def party_hash(party: dict) -> str:
    keys = ("name", "type", "dob", "nationality", "country", "reg_number")
    return hashlib.sha256(json.dumps({k: party.get(k) for k in keys}, sort_keys=True).encode()).hexdigest()[
        :16
    ]


def assess(alert: dict, evidence: list[dict], prior: list[dict], as_of: date, policy: Policy) -> dict:
    """Facts for the agent and the gate for closure."""
    blockers: list[str] = []
    pay = alert["payment"]
    touched = {pay.get("creditor_country"), pay.get("creditor_bank_country"), alert["party"].get("country")}
    if alert["kind"] == "country":
        blockers.append("country alert: payment touches an embargoed jurisdiction")
    elif touched & EMBARGOED:
        blockers.append(f"payment touches embargoed jurisdiction {sorted(touched & EMBARGOED)}")
    strong = [e["factor"] for e in evidence if e["result"] == "match" and e["factor"] in STRONG]
    if strong:
        blockers.append(f"strong identifier matches: {', '.join(strong)}")
    conflicts = {e["factor"]: e["weight"] for e in evidence if e["result"] == "conflict"}
    weight = sum(conflicts.values())
    reasons = sorted(conflicts)
    cleared = [
        d
        for d in prior
        if d["decision"] == "false_positive"
        and as_of - date.fromisoformat(d["decided_on"]) <= timedelta(days=policy.prior_clearance_days)
        and d.get("party_hash") in (None, party_hash(alert["party"]))
    ]
    if cleared:
        reasons.append("prior_clearance")
    supported = "party_type" in conflicts or weight >= policy.close_weight or bool(cleared)
    eligible = not blockers and supported
    if not blockers and not supported:
        blockers.append(
            f"conflicting identifiers weigh {weight}; {policy.close_weight} needed (or a party-type "
            "conflict, or a prior analyst clearance)"
        )
    return {
        "close_eligible": eligible,
        "blockers": blockers,
        "conflict_weight": weight,
        "closable_reasons": reasons if eligible else [],
        "prior_clearances": cleared,
    }


def qa_required(alert_id: str, score: float, policy: Policy) -> bool:
    h = int(hashlib.sha256(alert_id.encode()).hexdigest(), 16)
    return score >= policy.qa_score or h % policy.qa_sample_every == 0
