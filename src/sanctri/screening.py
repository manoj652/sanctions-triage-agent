"""Deterministic name screening and evidence comparison.

* names are normalised (case, accents, punctuation, legal-form and honorific noise words, common transliteration
  variants) and compared token by token with Jaro-Winkler, order-independent;
* every hit carries a score in [0, 1] and the list entry it matched (primary name or alias);
* `compare` lines up the secondary identifiers (date of birth, nationality, party type, country, registration
  number) and reports which ones match, conflict, or are missing. Those facts, not the model, decide whether a
  hit may be closed as a false positive.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import date

NOISE = {
    "mr",
    "mrs",
    "ms",
    "dr",
    "sheikh",
    "haji",
    "al",
    "el",
    "bin",
    "ibn",
    "de",
    "da",
    "van",
    "von",
    "llc",
    "ltd",
    "limited",
    "inc",
    "co",
    "company",
    "corp",
    "corporation",
    "plc",
    "sa",
    "gmbh",
    "fze",
    "fzco",
    "jsc",
    "ooo",
    "the",
    "and",
    "trading",
    "group",
    "holding",
    "holdings",
}
VARIANTS = [
    (r"ph", "f"),
    (r"ou", "u"),
    (r"ck", "k"),
    (r"q", "k"),
    (r"w", "v"),
    (r"y", "i"),
    (r"ee", "i"),
    (r"(.)\1", r"\1"),
]


def normalise(name: str) -> list[str]:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    out = []
    for tok in s.split():
        if tok in NOISE:
            continue
        for a, b in VARIANTS:
            tok = re.sub(a, b, tok)
        out.append(tok)
    return out


def jaro_winkler(a: str, b: str) -> float:
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if not la or not lb:
        return 0.0
    rng = max(la, lb) // 2 - 1
    ma, mb = [False] * la, [False] * lb
    m = 0
    for i, ch in enumerate(a):
        for j in range(max(0, i - rng), min(lb, i + rng + 1)):
            if not mb[j] and b[j] == ch:
                ma[i] = mb[j] = True
                m += 1
                break
    if not m:
        return 0.0
    t, k = 0, 0
    for i in range(la):
        if ma[i]:
            while not mb[k]:
                k += 1
            t += a[i] != b[k]
            k += 1
    jaro = (m / la + m / lb + (m - t / 2) / m) / 3
    p = 0
    for x, y in zip(a[:4], b[:4], strict=False):
        if x != y:
            break
        p += 1
    return jaro + p * 0.1 * (1 - jaro)


def name_score(a: str, b: str) -> float:
    """Order-independent token match: each token of the shorter name pairs with its best token in the longer."""
    ta, tb = normalise(a), normalise(b)
    if not ta or not tb:
        return 0.0
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    used: set[int] = set()
    total = 0.0
    for t in short:
        best, idx = 0.0, -1
        for j, u in enumerate(long_):
            if j in used:
                continue
            s = jaro_winkler(t, u)
            if s > best:
                best, idx = s, j
        if idx >= 0:
            used.add(idx)
        total += best
    coverage = len(short) / len(long_)  # "Ivan Petrov" vs a four-token name scores lower
    return round(total / len(short) * (0.85 + 0.15 * coverage), 4)


# --------------------------------------------------------------------------- list and parties
@dataclass
class ListEntry:
    uid: str
    name: str
    type: str  # individual | entity | vessel
    programs: list[str]
    aliases: list[str] = field(default_factory=list)
    dob: str | None = None  # YYYY-MM-DD, YYYY, or YYYY-YYYY range
    nationality: list[str] = field(default_factory=list)
    countries: list[str] = field(default_factory=list)  # addresses / registration
    reg_numbers: list[str] = field(default_factory=list)
    remarks: str = ""


@dataclass
class Party:
    id: str
    name: str
    type: str
    dob: str | None = None
    nationality: list[str] = field(default_factory=list)
    country: str | None = None
    reg_number: str | None = None


@dataclass
class Hit:
    entry_uid: str
    matched_name: str
    score: float


def screen(party_name: str, entries: list[ListEntry], threshold: float = 0.85) -> list[Hit]:
    hits = []
    for e in entries:
        best = max(((n, name_score(party_name, n)) for n in [e.name, *e.aliases]), key=lambda x: x[1])
        if best[1] >= threshold:
            hits.append(Hit(e.uid, best[0], best[1]))
    return sorted(hits, key=lambda h: -h.score)


# --------------------------------------------------------------------------- evidence
def _dob_range(s: str | None) -> tuple[date, date, str] | None:
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        d = date.fromisoformat(s)
        return d, d, "full"
    m = re.fullmatch(r"(\d{4})(?:-(\d{4}))?", s)
    if m:
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        return date(a, 1, 1), date(b, 12, 31), "year"
    return None


@dataclass
class Evidence:
    factor: str
    result: str  # match | conflict | missing
    detail: str
    weight: int = 0  # strength of a conflict as an exculpatory fact


def compare(p: Party, e: ListEntry) -> list[Evidence]:
    out: list[Evidence] = []
    etype = e.type
    if p.type != e.type:
        out.append(Evidence("party_type", "conflict", f"customer is {p.type}, list entry is {e.type}", 2))
    else:
        out.append(Evidence("party_type", "match", f"both {e.type}"))
    if etype == "individual":
        pr, er = _dob_range(p.dob), _dob_range(e.dob)
        if not pr or not er:
            out.append(Evidence("dob", "missing", f"customer {p.dob or 'none'}, list {e.dob or 'none'}"))
        elif pr[1] < er[0] or pr[0] > er[1]:
            gap = min(abs((pr[0] - er[1]).days), abs((er[0] - pr[1]).days)) // 365
            strong = pr[2] == "full" and gap >= 2
            out.append(
                Evidence(
                    "dob",
                    "conflict",
                    f"customer {p.dob}, list {e.dob} (about {gap} year{'s' if gap != 1 else ''} apart)",
                    2 if strong else 1,
                )
            )
        else:
            out.append(Evidence("dob", "match", f"customer {p.dob}, list {e.dob}"))
        if p.nationality and e.nationality:
            same = set(p.nationality) & set(e.nationality)
            out.append(
                Evidence(
                    "nationality",
                    "match" if same else "conflict",
                    f"customer {'/'.join(p.nationality)}, list {'/'.join(e.nationality)}",
                    0 if same else 1,
                )
            )
        else:
            out.append(Evidence("nationality", "missing", "not on both records"))
    else:
        if p.reg_number and e.reg_numbers:
            same = p.reg_number in e.reg_numbers
            out.append(
                Evidence(
                    "registration",
                    "match" if same else "conflict",
                    f"customer {p.reg_number}, list {', '.join(e.reg_numbers)}",
                    0 if same else 2,
                )
            )
        else:
            out.append(Evidence("registration", "missing", "not on both records"))
    if p.country and e.countries:
        same = p.country in e.countries
        out.append(
            Evidence(
                "country",
                "match" if same else "conflict",
                f"customer {p.country}, list {', '.join(e.countries)}",
                0 if same else 1,
            )
        )
    else:
        out.append(Evidence("country", "missing", "not on both records"))
    return out


def as_dicts(ev: list[Evidence]) -> list[dict]:
    return [asdict(x) for x in ev]
