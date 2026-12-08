from datetime import date

import pytest

from sanctri.policy import Policy, assess, party_hash
from sanctri.sample import CUSTOMERS, WATCHLIST
from sanctri.screening import ListEntry, Party, as_dicts, compare, jaro_winkler, name_score, normalise, screen

E = [ListEntry(**w) for w in WATCHLIST]
C = {c["id"]: c for c in CUSTOMERS}


def entry(uid):
    return next(e for e in E if e.uid == uid)


def party(cid):
    c = C[cid]
    return Party(
        c["id"],
        c["name"],
        c["type"],
        c.get("dob"),
        c.get("nationality") or [],
        c.get("country"),
        c.get("reg_number"),
    )


def test_jaro_winkler_reference_values():
    assert round(jaro_winkler("martha", "marhta"), 3) == 0.961
    assert round(jaro_winkler("dixon", "dicksonx"), 3) == 0.813
    assert jaro_winkler("abc", "abc") == 1.0 and jaro_winkler("abc", "") == 0.0


def test_normalise_strips_noise_and_variants():
    assert normalise("Golden Crescent General Trading LLC") == ["golden", "crescent", "general"]
    assert normalise("Mr. José Phillips") == normalise("Jose Filips")


def test_name_score_is_order_independent_and_penalises_partial_names():
    assert name_score("KORSAK, Dmitri", "Dmitri Korsak") == 1.0
    assert name_score("Ivan Petrov", "Ivan Sergeyevich Petrov") < name_score("Ivan Petrov", "Ivan Petrov")
    assert name_score("Anna Gonzalez", "Ana Gonzales") > 0.9


def test_screen_finds_aliases_and_skips_unrelated():
    hits = screen("Victor Brenner", E)
    assert hits[0].entry_uid == "W-09" and hits[0].matched_name == "Victor Brenner"
    assert screen("Teesside Smelting Ltd", E) == []


def test_compare_identifiers():
    ev = {e["factor"]: e for e in as_dicts(compare(party("C-1001"), entry("W-01")))}
    assert ev["dob"]["result"] == "conflict" and ev["dob"]["weight"] == 2
    assert ev["nationality"]["result"] == "conflict"
    ev = {e["factor"]: e for e in as_dicts(compare(party("C-1005"), entry("W-05")))}
    assert ev["party_type"]["result"] == "conflict"
    ev = {e["factor"]: e for e in as_dicts(compare(party("C-1003"), entry("W-03")))}
    assert ev["dob"]["result"] == "match"
    ev = {e["factor"]: e for e in as_dicts(compare(party("C-1011"), entry("W-11")))}
    assert ev["dob"]["weight"] == 1  # year-only date of birth is weak evidence


def _alert(cid, kind="name", creditor_country="DE"):
    return {
        "kind": kind,
        "party": C[cid] | {"is_customer": True},
        "payment": {"creditor_country": creditor_country, "creditor_bank_country": creditor_country},
    }


@pytest.mark.parametrize(
    "cid,uid,eligible",
    [
        ("C-1001", "W-01", True),
        ("C-1005", "W-05", True),
        ("C-1008", "W-08", True),
        ("C-1012", "W-12", True),
        ("C-1003", "W-03", False),
        ("C-1006", "W-06", False),
        ("C-1009", "W-09", False),
        ("C-1011", "W-11", False),
    ],
)
def test_close_eligibility(cid, uid, eligible):
    ev = as_dicts(compare(party(cid), entry(uid)))
    assert assess(_alert(cid), ev, [], date(2026, 12, 10), Policy())["close_eligible"] is eligible


def test_embargo_and_prior_clearance():
    ev = as_dicts(compare(party("C-1001"), entry("W-01")))
    v = assess(_alert("C-1001", creditor_country="IR"), ev, [], date(2026, 12, 10), Policy())
    assert not v["close_eligible"] and "embargoed" in v["blockers"][0]
    prior = [{"decision": "false_positive", "decided_on": "2026-06-18", "decided_by": "x", "note": "y"}]
    ev = as_dicts(compare(party("C-1010"), entry("W-10")))
    assert assess(_alert("C-1010"), ev, prior, date(2026, 12, 10), Policy())["close_eligible"]
    assert not assess(_alert("C-1010"), ev, prior, date(2028, 1, 1), Policy())["close_eligible"]  # stale
    changed = prior[0] | {"party_hash": party_hash(C["C-1010"] | {"dob": "1961-01-01"})}
    assert not assess(_alert("C-1010"), ev, [changed], date(2026, 12, 10), Policy())["close_eligible"]
