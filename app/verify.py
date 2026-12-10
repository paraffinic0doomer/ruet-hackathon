"""Deterministic cross-checks of an LLM-compiled rule against its English text.

The desk's conventions (Rule Language §1.7) make parts of every text machine-checkable:

* the outcome is always said with fixed words (approve/hold/decline, the five reason phrases,
  "freeze the account", "don't check any further rules" / "keep checking the rest");
* numbers are always written in digits, exactly as in the rule;
* open text values are always in double quotes, exactly.

So we (1) read the outcome straight from the text and let it override the LLM when the text is
unambiguous, and (2) reject a compiled condition whose numbers / quoted strings don't account for
the ones in the text (a dropped or invented condition), so the compiler retries or votes.
"""
from __future__ import annotations

import re

from .features import KNOWN_KEYWORDS, window_of

_QUOTED = re.compile(r"[\"“”]([^\"“”]*)[\"“”]")
_NUM = re.compile(r"(?<![\w.])-?\d+(?!\w|\.\d)")
_MINUTES_NUM = re.compile(r"(?<![\w.])(\d+)\s*(?:-\s*)?minutes?\b", re.I)
# numbers that are part of a feature's own definition, said with it
FEATURE_CONSTANTS = {"f.small_card_10m": {100}, "f.dev_big_60m": {10000}}
_DIGITS = re.compile(r"-?\d+")

DECISION_WORDS = {"approve": "APPROVE", "hold": "HOLD", "decline": "DECLINE"}
REASON_PHRASES = {
    "account takeover": "ACCOUNT_TAKEOVER",
    "mule activity": "MULE_ACTIVITY",
    "social engineering scam": "SOCIAL_ENGINEERING_SCAM",
    "card testing": "CARD_TESTING",
    "dormant reactivation": "DORMANT_REACTIVATION",
    "no fraud reason": "NONE",
}
# Published enum values that may appear unquoted in a compiled rule (said in plain words).
ENUM_VALUES = {
    "NPSB", "BEFTN", "RTGS", "INTERNAL", "STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY",
    "GENERAL", "18-25", "26-35", "36-45", "46-59", "60+", "ONLINE", "POS", "FRAUD", "LEGIT",
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN", "MFS_CASHOUT",
    "PASSWORD_RESET", "REMITTANCE_IN", "SALARY_CREDIT", "SIM_SWAP", "TRANSFER",
}


def quoted_strings(text: str) -> list[str]:
    return _QUOTED.findall(text)


def _unquoted(text: str) -> str:
    return _QUOTED.sub(' "" ', text)


def text_outcome(text: str) -> dict:
    """Outcome parts the text states unambiguously; a key is absent when unsure."""
    t = _unquoted(text).lower().replace("’", "'")
    out: dict = {}
    decs = {DECISION_WORDS[w] for w in re.findall(r"\b(approve|hold|decline)\b", t)}
    if len(decs) == 1:
        out["decision"] = decs.pop()
    reasons = {v for k, v in REASON_PHRASES.items() if k in t}
    if len(reasons) == 1:
        out["reason"] = reasons.pop()
    # the only way the desk says freeze is "and freeze the account" (Rule Language: "Otherwise nothing is said");
    # any other "freeze" is part of a condition, so the translation decides
    if re.search(r"\bfreeze the account\b", t):
        out["freeze"] = True
    elif not re.search(r"\bfreez", t):
        out["freeze"] = False
    keep = "keep checking" in t
    stop = bool(re.search(r"(don't|do not|never) check any (further|more|other) rules?|no further rules", t))
    if keep != stop:
        out["stop"] = stop
    return out


def _leaves(c, out: list):
    if not isinstance(c, dict):
        return
    for k in ("all", "any"):
        if k in c and isinstance(c[k], list):
            for x in c[k]:
                _leaves(x, out)
            return
    if "not" in c:
        _leaves(c["not"], out)
        return
    if "fact" in c:
        out.append(c)


def _scalars(v):
    if isinstance(v, list):
        for x in v:
            yield from _scalars(x)
    else:
        yield v


def check(text: str, rule: dict) -> list[str]:
    """Problems found when comparing the compiled rule with its text ([] = consistent)."""
    problems: list[str] = []
    leaves: list[dict] = []
    _leaves(rule.get("when"), leaves)

    ints: set[int] = set()
    strs: set[str] = set()
    for leaf in leaves:
        if leaf.get("op") == "is_missing":
            continue
        for v in _scalars(leaf.get("value")):
            if isinstance(v, bool) or v is None:
                continue
            if isinstance(v, int):
                ints.add(v)
            elif isinstance(v, str):
                strs.add(v)
    facts = [str(leaf.get("fact", "")) for leaf in leaves]
    windows = {w for f in facts if (w := window_of(f)) is not None}
    for f in facts:
        windows |= FEATURE_CONSTANTS.get(f, set())
    if any(f not in KNOWN_KEYWORDS for f in facts):
        # an undefined fact may carry a window the table lacks ("in the 15 minutes before this one")
        windows |= {int(n) for n in _MINUTES_NUM.findall(_unquoted(text))}

    quoted = quoted_strings(text)
    text_nums = {int(n) for n in _NUM.findall(_unquoted(text))}

    # every quoted value of the text is used, and nothing invented
    for q in quoted:
        if q not in strs:
            problems.append(f"quoted value {q!r} not used")
    for s in strs:
        if s not in quoted and s not in ENUM_VALUES:
            problems.append(f"string {s!r} not in text")

    # every number of the text is accounted for, and no number is invented
    # digits inside a string value; "18-25" holds 18 and 25 (not -25)
    nums_in_strs = {abs(int(d)) for s in strs for d in _DIGITS.findall(s)} | {int(d) for s in strs for d in _DIGITS.findall(s)}
    for n in text_nums:
        if n not in ints and n not in windows and n not in nums_in_strs:
            problems.append(f"number {n} of the text not used")
    for n in ints:
        if n not in text_nums and str(n) not in quoted:
            problems.append(f"number {n} not in text")
    for f in facts:
        w = window_of(f)
        if w is not None and f in KNOWN_KEYWORDS and w not in text_nums:
            problems.append(f"window {w}m of {f} not in text")

    # the outcome said in words must match
    said = text_outcome(text)
    for k, v in said.items():
        if rule.get(k) != v:
            problems.append(f"{k}: text says {v}, rule has {rule.get(k)}")
    return problems
