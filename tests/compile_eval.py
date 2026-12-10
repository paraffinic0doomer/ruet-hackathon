"""Evaluate the LLM rule compiler on hand-written texts that follow Rule Language §1.7.

Usage: python -m tests.compile_eval [--no-cache]
Prints accuracy and latency per case. Uses real API calls (needs ANTHROPIC_API_KEY).
"""
import asyncio
import json
import os
import sys
import time

os.environ.setdefault("NW_CACHE", os.path.join(os.path.dirname(__file__), "_eval_cache.json"))
if "--no-cache" in sys.argv and os.path.exists(os.environ["NW_CACHE"]):
    os.remove(os.environ["NW_CACHE"])

from app.compiler import _llm_once, canonical  # noqa: E402
from app.features import KNOWN_KEYWORDS  # noqa: E402

F = lambda f, o, v=None: {"fact": f, "op": o, "value": v}  # noqa: E731

CASES = [
    ("Hold it for the analysts as card testing and keep checking the rest when the same card already made 3 or more "
     "card payments in the 5 minutes before this one and the merchant's country is none of these: \"BD\".",
     {"when": {"all": [F("f.card_cnt_5m", "gte", 3), F("event.merchant.country", "not_in", ["BD"])]},
      "decision": "HOLD", "reason": "CARD_TESTING", "freeze": False, "stop": False}),
    ("If the memo contains any of these, ignoring case: \"lottery\", \"prize\", \"পুরস্কার\", and the customer is one "
     "of the elderly customers, decline it as a social engineering scam and don't check any further rules.",
     {"when": {"all": [F("event.memo", "contains_any", ["lottery", "prize", "পুরস্কার"]),
                       F("event.customer.segment", "eq", "ELDERLY")]},
      "decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": True}),
    ("Approve it with no fraud reason and don't check any further rules if the transfer is sent by RTGS and it is not "
     "the case that both the payee is new to this customer and the amount is more than 200000 Taka.",
     {"when": {"all": [F("event.rail", "eq", "RTGS"),
                       {"not": {"all": [F("counterparty.is_new", "eq", True), F("event.amount", "gt", 200000)]}}]},
      "decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": True}),
    ("When the customer's last activity before tonight was at least 365 days ago and the account has sent 100000 Taka or "
     "more in outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 30 minutes before this "
     "one, including this one, decline it as a dormant reactivation, freeze the account, and keep checking the rest.",
     {"when": {"all": [F("event.customer.last_active_days", "gte", 365), F("f.out_sum_30m_inc", "gte", 100000)]},
      "decision": "DECLINE", "reason": "DORMANT_REACTIVATION", "freeze": True, "stop": False}),
    ("If 3 or more different sending accounts made transfers to this payee in the 60 minutes before this event, not "
     "counting this one, hold it as mule activity and keep checking the rest.",
     {"when": F("f.payers_60m", "gte", 3), "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("Decline it as an account takeover and don't check any further rules if the customer's risk score is at least 80.",
     {"when": F("risk.score", "gte", 80), "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": True}),
    ("If the payee has been confirmed as a fraudster by the bank's analysts equals the number 1, decline it as mule "
     "activity and keep checking the rest.",
     {"when": F("counterparty.confirmed_fraud", "eq", 1), "decision": "DECLINE", "reason": "MULE_ACTIVITY",
      "freeze": False, "stop": False}),
    ("Hold it for the analysts as an account takeover and keep checking the rest when either the method of the "
     "customer's latest password reset is \"CALL_CENTER\" or the memo is missing or null.",
     {"when": {"any": [F("f.last_reset_method", "eq", "CALL_CENTER"), {"fact": "event.memo", "op": "is_missing", "value": None}]},
      "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}),
    ("If the event type is one of an empty list of values, which is never true, decline it as card testing and don't "
     "check any further rules.",
     {"when": F("event.type", "in", []), "decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False, "stop": True}),
    ("Approve it with no fraud reason and keep checking the rest when all of an empty list of conditions are met, "
     "which is always true.",
     {"when": {"all": []}, "decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": False}),
    ("If the customer is aged 60 or more, the payee was first paid by this customer less than 2 days ago, and the "
     "amount is at least 300 percent of the customer's average monthly outgoing amount, hold it as a social "
     "engineering scam and keep checking the rest.",
     {"when": {"all": [F("event.customer.age_band", "eq", "60+"), F("counterparty.first_seen_days", "lt", 2),
                       F("txn.amount_pct_of_monthly_avg", "gte", 300)]},
      "decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": False}),
    ("Decline it as mule activity, freeze the account, and don't check any further rules when the same account cashed "
     "out through 3 or more different MFS agents in the 90 minutes before this event, this one included, and the "
     "cash-out was made somewhere other than the customer's home city.",
     {"when": {"all": [F("f.agents_90m", "gte", 3), F("txn.geo_is_home", "eq", False)]},
      "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True, "stop": True}),
    # ---- traps: a near-miss keyword must NOT be substituted (wrong key / window / inclusion)
    ("If the same account made 2 or more MFS cash-outs in the 60 minutes before this one, hold it as mule activity "
     "and keep checking the rest.",
     {"when": F("undefined.x", "gte", 2), "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("If the customer has failed to log in 3 or more times in the 15 minutes before this event, decline it as an "
     "account takeover, freeze the account, and don't check any further rules.",
     {"when": F("undefined.x", "gte", 3), "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True,
      "stop": True}),
    ("Hold it for the analysts as mule activity when 4 or more different sending accounts made transfers to this "
     "payee account in the 60 minutes before this event, this one included. Keep checking the rest.",
     {"when": F("f.senders_to_cp_60m", "gte", 4), "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False,
      "stop": False}),
    ("If the amount equals the string \"7000\", approve it with no fraud reason and keep checking the rest.",
     {"when": F("event.amount", "eq", "7000"), "decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": False}),
    ("Decline it as card testing and don't check any further rules when any one of these holds: the same card made 5 "
     "or more card payments of 100 Taka or less in the 10 minutes before this one; or it is an online card payment "
     "and it is not the case that the merchant's category is one of these: \"GROCERY\", \"PHARMACY\".",
     {"when": {"any": [F("f.small_card_10m", "gte", 5),
                       {"all": [F("event.type", "eq", "CARD_TXN"), F("event.entry_mode", "eq", "ONLINE"),
                                {"not": F("event.merchant.category", "in", ["GROCERY", "PHARMACY"])}]}]},
      "decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False, "stop": True}),
    ("If the largest card payment on the same card in the 120 minutes before this one, this one included, is more "
     "than 20000 Taka and the device's failed logins in the 30 minutes before this one are 1 or more, hold it as card "
     "testing and keep checking the rest.",
     {"when": {"all": [F("f.card_max_120m", "gt", 20000), F("f.dev_fail_30m", "gte", 1)]},
      "decision": "HOLD", "reason": "CARD_TESTING", "freeze": False, "stop": False}),
]


def canon_when(c):
    """Order-insensitive canonical form for all/any children."""
    if isinstance(c, dict):
        if "all" in c or "any" in c:
            k = "all" if "all" in c else "any"
            return {k: sorted((canon_when(x) for x in c[k]), key=lambda x: json.dumps(x, sort_keys=True))}
        if "not" in c:
            return {"not": canon_when(c["not"])}
        fact = c.get("fact")
        if fact is not None and fact not in KNOWN_KEYWORDS:
            fact = "<undefined>"  # any name the table lacks evaluates as missing: all equivalent
        if c.get("op") == "is_missing":
            return {"fact": fact, "op": "is_missing"}
        return dict(c, fact=fact)
    return c


async def main():
    async def one(text, exp):
        t0 = time.perf_counter()
        try:
            got = await _llm_once(text)
        except Exception as e:
            return text, exp, {"error": repr(e)}, time.perf_counter() - t0
        return text, exp, got, time.perf_counter() - t0

    res = await asyncio.gather(*[one(t, e) for t, e in CASES])
    ok = 0
    for text, exp, got, dt in res:
        e2 = dict(exp, when=canon_when(exp["when"]))
        g2 = dict(got, when=canon_when(got.get("when"))) if "when" in got else got
        good = canonical(e2) == canonical(g2)
        ok += good
        print(f"{'OK ' if good else 'BAD'} {dt:5.1f}s  {text[:80]}")
        if not good:
            print("      expected:", canonical(exp))
            print("      got     :", canonical(got))
    print(f"\n{ok}/{len(CASES)} correct")


if __name__ == "__main__":
    asyncio.run(main())
