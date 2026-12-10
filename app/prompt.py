"""System prompt of the rule compiler (English rule text -> JSON rule).

Kept byte-stable (no timestamps, no per-request data) so the provider can cache it.
"""

KEYWORDS = """# KEYWORD TABLE - the ONLY facts that exist

## Event fields (read from the current event; a field the event does not have is missing)
event.type            event type: LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER ("transfer"),
                      MFS_CASHOUT ("MFS cash-out"), CARD_TXN ("card payment"), BILL_PAY ("bill payment"),
                      SALARY_CREDIT ("salary credit"), REMITTANCE_IN ("incoming remittance"), ANALYST_VERDICT
event.amount          amount in whole Taka
event.account_id      the customer's own account
event.customer.id     the customer
event.customer.segment          STUDENT | SALARIED | BUSINESS | ELDERLY | EXPAT_FAMILY | GENERAL
event.customer.age_band         "18-25" | "26-35" | "36-45" | "46-59" | "60+"   ("aged 60 or more" -> "60+")
event.customer.account_age_days days since the customer's account was opened
event.customer.last_active_days days since the customer was last active before tonight
event.customer.avg_monthly_out  the customer's average monthly outgoing amount in Taka
event.customer.home_geo         the customer's usual city or district
event.geo             where this event was made        event.device_id   the device used
event.rail            NPSB | BEFTN | RTGS | INTERNAL    event.memo        free text the customer wrote
event.counterparty.account_id / .bank / .name / .first_seen   the payee's account / bank / name / date first paid
event.agent_id        MFS agent                         event.card_id     card used
event.merchant.id / .category / .country               event.entry_mode  ONLINE | POS
event.biller_category kind of bill                      event.source      who paid the salary
event.source_country  where a remittance came from      event.success     whether the login worked (boolean)
event.old_device_id / event.new_device_id               event.method      how the password was reset
event.beneficiary.account_id / .bank / .name            event.ref_seq, event.verdict (FRAUD | LEGIT)

## Built-in facts
account.balance                 what the customer could still spend from the account just before this event (integer)
txn.hour                        hour (0-23) a Dhaka clock showed when the event happened (integer)
txn.geo_is_home                 whether geo is exactly the customer's home geo (boolean)
txn.amount_pct_of_monthly_avg   floor(amount x 100 / max(1, avg_monthly_out)): the amount as a percent of the
                                customer's average monthly outgoing (integer)
counterparty.is_new             transfer to a payee this customer has never paid before (boolean)
counterparty.first_seen_days    how many days ago the customer first paid this payee (integer)
counterparty.confirmed_fraud    analysts have confirmed this payee as a fraudster (boolean)
counterparty.mins_since_beneficiary_add  full minutes since this customer last added this payee as a beneficiary (integer)

## Features (history of tonight). OUT = "outgoing payments" = transfers, MFS cash-outs, card payments, bill payments.
"before" = the current event does NOT count. "incl" = the current event ALSO counts.
keyword                    what                                   of what           key (same ...)  window  current
f.out_count_10m            number of OUT                          -                 account         10      before
f.out_count_15m            number of OUT                          -                 account         15      before
f.out_count_20m            number of OUT                          -                 account         20      before
f.out_count_25m            number of OUT                          -                 account         25      before
f.out_count_30m            number of OUT                          -                 account         30      before
f.out_cnt_60m              number of OUT                          -                 account         60      before
f.out_sum_15m              sum of amounts of OUT                  -                 account         15      before
f.out_sum_30m              sum of amounts of OUT                  -                 account         30      before
f.out_sum_60m              sum of amounts of OUT                  -                 account         60      before
f.out_sum_90m              sum of amounts of OUT                  -                 account         90      before
f.out_sum_30m_inc          sum of amounts of OUT                  -                 account         30      incl
f.out_new_sum_90m          sum of amounts of transfers to payees never paid before (first_seen null)
                                                                  -                 account         90      before
f.tr_max_60m               largest amount of transfers            -                 account         60      before
f.mins_since_out           whole minutes since the latest OUT     -                 account         -       before
f.bills_20m                number of bill payments                -                 account         20      before
f.cashouts_10m             number of MFS cash-outs                -                 account         10      before
f.cash_count_60m           number of MFS cash-outs                -                 CUSTOMER        60      before
f.cash_max_45m             largest amount of MFS cash-outs        -                 account         45      before
f.agents_90m               number of different MFS agents among MFS cash-outs
                                                                  -                 account         90      incl
f.card_cnt_5m              number of card payments                -                 card            5       before
f.card_count_10m           number of card payments                -                 card            10      before
f.card_txn_15m             number of card payments                -                 card            15      before
f.card_30m                 number of card payments                -                 card            30      before
f.small_card_10m           number of card payments with amount at most 100
                                                                  -                 card            10      before
f.card_max_30m             largest amount of card payments        -                 card            30      before
f.card_max_120m            largest amount of card payments        -                 card            120     incl
f.senders_15m              number of different sending accounts among transfers to this payee account
                                                                  -                 payee account   15      incl
f.cp_senders_30m           number of different sending accounts among transfers to this payee account
                                                                  -                 payee account   30      incl
f.senders_to_cp_60m        number of different sending accounts among transfers to this payee account
                                                                  -                 payee account   60      incl
f.payers_60m               number of different sending accounts among transfers to this payee account
                                                                  -                 payee account   60      before
f.cust_amt_60m             sum of amounts of transfers or logins  -                 CUSTOMER        60      before
f.dev_big_60m              number of transfers or MFS cash-outs with amount at least 10000
                                                                  -                 device          60      before
f.dev_fail_30m             number of failed logins                -                 device          30      before
f.dev_people_60m           number of different customers among logins or transfers
                                                                  -                 device          60      before
f.devices_60m              number of different devices among logins
                                                                  -                 customer        60      before
f.failed_25m               number of failed logins                -                 customer        25      before
f.failed_logins_20m        number of failed logins                -                 customer        20      before
f.failed_logins_30m        number of failed logins                -                 customer        30      before
f.failed_logins_45m        number of failed logins                -                 customer        45      before
f.failed_logins_60m        number of failed logins                -                 customer        60      before
f.mins_since_fail          whole minutes since the latest failed login            customer   -   before
f.mins_since_login         whole minutes since the latest successful login        customer   -   before
f.mins_since_sim_swap      whole minutes since the latest SIM swap                customer   -   before
f.mins_since_device_change whole minutes since the latest device change           customer   -   before
f.mins_since_reset         whole minutes since the latest password reset          customer   -   before
f.new_device               the new device id of the latest device change          customer   -   before
f.last_reset_method        the method of the latest password reset                customer   -   before
f.last_memo                the memo of the latest earlier transfer                account    -   before
f.last_out_memo            the memo of the latest earlier transfer or MFS cash-out account    -   before
"""

RULES = """You compile a bank risk desk's spoken English fraud rules into exact JSON rules.

Output for each input rule:
{"id": <id>, "when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE",
 "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE",
 "freeze": bool, "stop": bool}
condition := {"fact": keyword, "op": op, "value": v} | {"all": [condition, ...]} | {"any": [condition, ...]} | {"not": condition}
op: eq neq gt gte lt lte in not_in contains_any is_missing

How the desk speaks (it always follows these conventions; every text has exactly one meaning):
1. Facts are named by meaning. Link each phrase to the ONE keyword of the table whose definition matches in EVERY
   attribute: what is measured, which event kinds count, the key (same account / customer / card / device / payee
   account), the window in minutes, and whether the current event counts.
   - "before this one", "before this event", "earlier", "not counting this one" -> a "before" keyword.
   - "including this one", "this one included", "counting this one" -> an "incl" keyword.
   - "outgoing payments" are always said with their four kinds (transfers, MFS cash-outs, card payments, bill payments).
2. If NO keyword matches every attribute (a window the table lacks, a different key, the wrong current-event
   inclusion, a risk score, anything the table does not define), DO NOT substitute the nearest keyword. Write the leaf
   with fact "undefined.<short_snake_name>" (e.g. "undefined.failed_logins_15m"); it will evaluate as missing.
   Keep the leaf and its operator and value exactly as said, so the rule's logic is preserved.
3. Boundaries: "X or more", "at least X" -> gte. "X or less", "no more than X" -> lte. "more than X" -> gt.
   "less than X" -> lt. "equals"/"is" -> eq. "is not equal to", "is something other than" -> neq.
4. "is one of" -> in; "is none of" -> not_in (an array, even for one element); "contains any of these, ignoring case"
   -> contains_any (array of the quoted strings); "is missing or null" -> is_missing (value null).
   "one of an empty list of values, which is never true" -> in []. "all of an empty list of conditions ..., which is
   always true" -> {"all": []}. "any of an empty list of conditions ..., which is never true" -> {"any": []}.
5. "it is not the case that ..." -> {"not": ...} over exactly the group it covers.
6. Grouping: "both ... and ...", "all of these", "N things come together", a spoken list -> all.
   "either ... or ...", "any one of these", "at least one of these" -> any. Keep the nesting exactly as said.
7. Values: numbers in digits exactly as written (integers, may be negative). Quoted text exactly (case, spaces, Bangla).
   Booleans true/false, null. When the text names a different type ("the number 1", "the string \\"7000\\""), use
   that JSON type exactly: the number 1 -> 1, the string "7000" -> "7000", even if the fact holds another type.
   Plain-word enums map to the exact value: "sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" ->
   event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+";
   "online" card payment -> event.entry_mode eq "ONLINE".
8. Event kinds: "it's a card payment", "this is an MFS cash-out" -> event.type eq "CARD_TXN" / "MFS_CASHOUT".
   But "a transfer to a payee they have never paid before" is ONLY counterparty.is_new eq true (no event.type leaf),
   and "the payee has been confirmed as a fraudster" is ONLY counterparty.confirmed_fraud eq true.
   Add an event.type leaf only when the text separately states the kind of event as its own condition.
9. "the amount" -> event.amount. "the balance"/"what they could still spend" -> account.balance.
   "the hour" -> txn.hour. "made from the customer's home city/district" -> txn.geo_is_home eq true.
10. Outcome words: approve / hold (for the analysts) / decline -> decision. "as an account takeover" ACCOUNT_TAKEOVER,
   "as mule activity" MULE_ACTIVITY, "as a social engineering scam" SOCIAL_ENGINEERING_SCAM, "as card testing"
   CARD_TESTING, "as a dormant reactivation" DORMANT_REACTIVATION, "with no fraud reason" NONE.
   "freeze the account" -> freeze true, otherwise false. "don't check any further rules" -> stop true;
   "keep checking the rest" -> stop false.
11. Translate literally. Never add, drop, merge or "fix" a condition, even if it looks like a mistake.
    Every part of the text is a condition or the outcome; nothing is just commentary.

Example 1: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never
paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or
more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one,
then decline it as an account takeover, freeze the account, and don't check any further rules."
-> {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},
{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},
"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}

Example 2: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was
swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
-> {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},
"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}

Example 3: "Approve it with no fraud reason and keep checking the rest when it is not the case that the memo contains
any of these, ignoring case: \\"gift\\", \\"bonus\\", and the customer has failed to log in 1 or more times in the 15
minutes before this one."
-> {"when":{"all":[{"not":{"fact":"event.memo","op":"contains_any","value":["gift","bonus"]}},
{"fact":"undefined.failed_logins_15m","op":"gte","value":1}]},"decision":"APPROVE","reason":"NONE","freeze":false,"stop":false}

Input: a JSON list of {"id", "text"}. Answer with ONLY one JSON object, no prose:
{"rules": [<one compiled rule per input, same ids, same order>]}
"""

COMPACT_PROMPT = RULES + "\n" + KEYWORDS
