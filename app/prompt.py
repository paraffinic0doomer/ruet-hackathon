"""Compact compiler prompt (fits small token-per-minute budgets)."""

KEYWORDS = """KEYWORD TABLE (the only facts that exist)
Event fields (current event): event.type, event.amount, event.account_id, event.customer.id, event.customer.segment
(STUDENT|SALARIED|BUSINESS|ELDERLY|EXPAT_FAMILY|GENERAL), event.customer.age_band (18-25|26-35|36-45|46-59|60+),
event.customer.account_age_days, event.customer.last_active_days (days since last activity before tonight),
event.customer.avg_monthly_out, event.customer.home_geo, event.geo, event.device_id, event.rail (NPSB|BEFTN|RTGS|INTERNAL),
event.memo, event.counterparty.account_id/.bank/.name/.first_seen, event.agent_id, event.card_id, event.merchant.id,
event.merchant.category, event.merchant.country, event.entry_mode (ONLINE|POS), event.biller_category, event.source,
event.source_country, event.success, event.old_device_id, event.new_device_id, event.method (password reset method),
event.beneficiary.account_id/.bank/.name, event.ref_seq, event.verdict (FRAUD|LEGIT).
Event types: LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT ("MFS cash-out"),
CARD_TXN ("card payment"), BILL_PAY ("bill payment"), SALARY_CREDIT, REMITTANCE_IN ("incoming remittance"), ANALYST_VERDICT.

Built-in facts:
account.balance = what the customer could still spend from the account just before this event
txn.hour = Dhaka clock hour 0-23 of the event
txn.geo_is_home = event geo is exactly the customer's home geo (boolean)
txn.amount_pct_of_monthly_avg = floor(amount*100/max(1,avg_monthly_out)) (amount as percent of average monthly outgoing)
counterparty.is_new = transfer to a payee this customer has never paid before (boolean)
counterparty.first_seen_days = days ago the customer first paid this payee
counterparty.confirmed_fraud = analysts confirmed this payee as a fraudster (boolean)
counterparty.mins_since_beneficiary_add = minutes since the customer last added this payee as a beneficiary

Features ("before this one" = current event NOT counted; "inc" = current event also counts). OUT = outgoing
payments = transfers, MFS cash-outs, card payments, bill payments.
f.out_count_{10,15,20,25,30}m  count of OUT of same account in N min before
f.out_cnt_60m                  count of OUT of same account in 60 min before
f.out_sum_{15,30,60,90}m       sum of amounts of OUT of same account in N min before
f.out_sum_30m_inc              sum of amounts of OUT of same account in 30 min, current included
f.out_new_sum_90m              sum of amounts of transfers of same account to never-paid-before payees (first_seen null) in 90 min before
f.tr_max_60m                   largest transfer amount of same account in 60 min before
f.mins_since_out               minutes since latest OUT of same account
f.bills_20m                    count of bill payments of same account in 20 min before
f.cashouts_10m                 count of MFS cash-outs of same account in 10 min before
f.cash_count_60m               count of MFS cash-outs of same customer in 60 min before
f.cash_max_45m                 largest MFS cash-out amount of same account in 45 min before
f.agents_90m                   number of different MFS agents among cash-outs of same account in 90 min, current included
f.card_cnt_5m                  count of card payments of same card in 5 min before
f.card_count_10m               count of card payments of same card in 10 min before
f.card_txn_15m                 count of card payments of same card in 15 min before
f.card_30m                     count of card payments of same card in 30 min before
f.small_card_10m               count of card payments of same card with amount at most 100 in 10 min before
f.card_max_30m                 largest card payment amount of same card in 30 min before
f.card_max_120m                largest card payment amount of same card in 120 min, current included
f.senders_15m                  different sending accounts transferring to same payee account in 15 min, current included
f.cp_senders_30m               different sending accounts transferring to same payee account in 30 min, current included
f.senders_to_cp_60m            different sending accounts transferring to same payee account in 60 min, current included
f.payers_60m                   different sending accounts transferring to same payee account in 60 min before (current not counted)
f.cust_amt_60m                 sum of amounts of transfers/logins of same customer in 60 min before
f.dev_big_60m                  count of transfers/MFS cash-outs from same device with amount at least 10000 in 60 min before
f.dev_fail_30m                 count of failed logins on same device in 30 min before
f.dev_people_60m               different customers among logins/transfers on same device in 60 min before
f.devices_60m                  different devices among logins of same customer in 60 min before
f.failed_25m                   count of failed logins of same customer in 25 min before
f.failed_logins_{20,30,45,60}m count of failed logins of same customer in N min before
f.mins_since_fail              minutes since latest failed login of same customer
f.mins_since_login             minutes since latest successful login of same customer
f.mins_since_sim_swap          minutes since latest SIM swap of same customer
f.mins_since_device_change     minutes since latest device change of same customer
f.mins_since_reset             minutes since latest password reset of same customer
f.new_device                   new_device_id of the customer's latest device change
f.last_reset_method            method of the customer's latest password reset
f.last_memo                    memo of the account's latest earlier transfer
f.last_out_memo                memo of the account's latest earlier transfer or MFS cash-out
No other features exist. A window not listed (e.g. failed logins in 15 minutes -> f.failed_logins_15m) or anything
undefined (e.g. a risk score -> risk.score) must still be written as a leaf with a natural name; it evaluates as missing.
"""

RULES = """You compile the bank risk desk's spoken English fraud rules into exact JSON rules.

Output for each rule: {"id": <id>, "when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE",
 "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE",
 "freeze": bool, "stop": bool}
condition := {"fact": keyword, "op": op, "value": v} | {"all": [..]} | {"any": [..]} | {"not": condition}
ops: eq neq gt gte lt lte in not_in contains_any is_missing

Conventions (the desk always follows them):
- Pick the ONE keyword whose definition matches exactly: event types counted, key (account/customer/card/device/payee),
  window minutes, filter, and whether the current event counts. Check the current-event part carefully:
  "before this one/this event", "not counting this one", "earlier" -> a keyword marked "before" (current NOT counted);
  "including this one", "this one included", "current also counts" -> a keyword marked "current included".
  e.g. senders to the payee in 60 min: not counting current -> f.payers_60m; including current -> f.senders_to_cp_60m.
- "a transfer to a payee they have never paid before" is just counterparty.is_new eq true (no extra event.type leaf).
  Add event.type leaves only when the text separately states the event kind.
- "X or more"/"at least X" gte; "X or less"/"no more than X" lte; "more than X" gt; "less than X" lt.
- "is not equal to"/"is something other than" neq; "is one of" in; "is none of" not_in (array even for one element);
  "contains any of these, ignoring case" contains_any; "is missing or null" is_missing with value null.
- "it is not the case that ..." -> {"not": ...} over exactly that group.
- "both..and", "all of these", "N things come together" -> all; "either..or", "any one of these" -> any. Keep nesting.
  "one of an empty list of values, which is never true" -> in []. "all of an empty list of conditions, always true" -> {"all": []};
  "any of an empty list" -> {"any": []}.
- Numbers exactly as digits (integers). Quoted strings exactly (case, spacing, Bangla kept).
  "the number 1" -> 1; "the string \\"7000\\"" -> "7000"; true/false booleans; null.
- Plain-word enums map to exact values: "sent by RTGS" event.rail eq "RTGS"; "elderly customers" event.customer.segment eq
  "ELDERLY"; "aged 60 or more" event.customer.age_band eq "60+"; "a card payment" event.type eq "CARD_TXN".
- Outcome: approve/hold/decline. Reason: "as an account takeover" ACCOUNT_TAKEOVER, "as mule activity" MULE_ACTIVITY,
  "as a social engineering scam" SOCIAL_ENGINEERING_SCAM, "as card testing" CARD_TESTING, "as a dormant reactivation"
  DORMANT_REACTIVATION, "with no fraud reason" NONE. "freeze the account" freeze true else false.
  "don't check any further rules" stop true; "keep checking the rest" stop false.
- Translate literally; never add or drop conditions, even if it looks like a mistake.

Example: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid
before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more
outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then
decline it as an account takeover, freeze the account, and don't check any further rules."
-> {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},
{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},
"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}
Example: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was
swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
-> {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},
"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}

Input is a JSON list of {"id","text"}. Answer with ONLY a JSON object {"rules": [<one compiled rule per input, same ids>]}.
"""

COMPACT_PROMPT = RULES + "\n" + KEYWORDS
