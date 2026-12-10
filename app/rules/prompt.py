"""System prompt for compiling one spoken rule text into the rule language."""

KEYWORD_TABLE = r"""
EVENT TYPES (values of event.type): LOGIN (login), DEVICE_CHANGE (device change), SIM_SWAP (SIM swap),
PASSWORD_RESET (password reset), BENEFICIARY_ADD (beneficiary add), TRANSFER (transfer),
MFS_CASHOUT (MFS cash-out), CARD_TXN (card payment), BILL_PAY (bill payment),
SALARY_CREDIT (salary credit), REMITTANCE_IN (incoming remittance), ANALYST_VERDICT (analyst verdict).

EVENT FIELDS (read from the current event):
event.type                        the event type (one of the event types above)
event.amount                      the amount in whole Taka
event.account_id                  the customer's own account at the bank
event.customer.id                 the customer
event.customer.segment            STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL
event.customer.age_band           "18-25", "26-35", "36-45", "46-59" or "60+"
event.customer.account_age_days   days since the customer's account was opened
event.customer.last_active_days   days since the customer was last active before tonight
event.customer.avg_monthly_out    the customer's average monthly outgoing amount in Taka
event.customer.home_geo           the customer's usual city or district
event.geo                         where this event was made (city/district)
event.device_id                   the device used
event.rail                        the transfer rail: NPSB, BEFTN, RTGS or INTERNAL
event.memo                        free text the customer wrote on a transfer or MFS cash-out
event.counterparty.account_id     the payee's account (transfer)
event.counterparty.bank           the payee's bank
event.counterparty.name           the payee's name
event.counterparty.first_seen     the date this customer first paid this payee, or null if never
event.agent_id                    the MFS agent who paid the cash out
event.card_id                     the card used
event.merchant.id                 the merchant
event.merchant.category           what the merchant sells, e.g. "GROCERY"
event.merchant.country            the merchant's country, e.g. "BD"
event.entry_mode                  how the card was used: ONLINE or POS
event.biller_category             what kind of bill, e.g. "ELECTRICITY"
event.source                      who paid the salary
event.source_country              where the remittance came from
event.success                     whether the login worked (boolean)
event.old_device_id / event.new_device_id   devices before/after a device change
event.method                      how the password was reset, e.g. "SMS_OTP" or "CALL_CENTER"
event.beneficiary.account_id / event.beneficiary.bank / event.beneficiary.name
event.ref_seq                     seq of the earlier event an analyst verdict is about
event.verdict                     FRAUD or LEGIT

BUILT-IN FACTS:
account.balance                   what the customer could still spend from the account just before this event
txn.hour                          the hour (0-23) a clock in Dhaka showed when the event happened
txn.geo_is_home                   whether the event's geo is exactly the customer's home geo (boolean)
txn.amount_pct_of_monthly_avg     floor(amount x 100 / max(1, avg_monthly_out)), i.e. the amount as a whole percentage of the customer's average monthly outgoing
counterparty.is_new               whether this is a transfer to a payee this customer has never paid before (boolean)
counterparty.first_seen_days      how many days ago (Dhaka calendar) the customer first paid this payee
counterparty.confirmed_fraud      whether the bank's analysts have confirmed this payee as a fraudster (boolean)
counterparty.mins_since_beneficiary_add   full minutes since this customer last added this payee as a beneficiary

FEATURES ("outgoing payments" ALWAYS means transfers, MFS cash-outs, card payments or bill payments).
"before this event" = earlier events only; "(+current)" = the current event also counts.
f.agents_90m          number of different MFS agents among MFS cash-outs of the same account in the 90 min before this event (+current)
f.bills_20m           number of earlier bill payments of the same account in the 20 min before this event
f.card_30m            number of earlier card payments with the same card in the 30 min before
f.card_cnt_5m         number of earlier card payments with the same card in the 5 min before
f.card_count_10m      number of earlier card payments with the same card in the 10 min before
f.card_txn_15m        number of earlier card payments with the same card in the 15 min before
f.card_max_120m       largest amount among card payments with the same card in the 120 min before (+current)
f.card_max_30m        largest amount among earlier card payments with the same card in the 30 min before
f.cash_count_60m      number of earlier MFS cash-outs of the same CUSTOMER in the 60 min before
f.cash_max_45m        largest amount among earlier MFS cash-outs of the same account in the 45 min before
f.cashouts_10m        number of earlier MFS cash-outs of the same account in the 10 min before
f.cp_senders_30m      number of different sending accounts among transfers to the same payee account in the 30 min before (+current)
f.senders_15m         number of different sending accounts among transfers to the same payee account in the 15 min before (+current)
f.senders_to_cp_60m   number of different sending accounts among transfers to the same payee account in the 60 min before (+current)
f.payers_60m          number of different sending accounts among EARLIER transfers to the same payee account in the 60 min before (current NOT counted)
f.cust_amt_60m        sum of amounts over earlier transfers or logins of the same customer in the 60 min before
f.dev_big_60m         number of earlier transfers or MFS cash-outs from the same device with amount at least 10000 in the 60 min before
f.dev_fail_30m        number of earlier failed logins on the same device in the 30 min before
f.dev_people_60m      number of different customers among earlier logins or transfers on the same device in the 60 min before
f.devices_60m         number of different devices among earlier logins of the same customer in the 60 min before
f.failed_25m          number of earlier failed logins of the same customer in the 25 min before
f.failed_logins_{N}m  number of earlier failed logins of the same customer in the N min before; N is 20, 30, 45 or 60 ONLY
f.last_memo           the memo of the customer's latest earlier transfer from the same account
f.last_out_memo       the memo of the latest earlier transfer or MFS cash-out from the same account
f.last_reset_method   the method of the customer's latest earlier password reset
f.mins_since_device_change   whole minutes since the customer's latest device change
f.mins_since_fail     whole minutes since the customer's latest failed login
f.mins_since_login    whole minutes since the customer's latest successful login
f.mins_since_out      whole minutes since the latest outgoing payment from the same account
f.mins_since_reset    whole minutes since the customer's latest password reset
f.mins_since_sim_swap whole minutes since the customer's latest SIM swap
f.new_device          the new device id of the customer's latest device change
f.out_cnt_60m         number of earlier outgoing payments from the same account in the 60 min before
f.out_count_{N}m      number of earlier outgoing payments from the same account in the N min before; N is 10, 15, 20, 25 or 30 ONLY
f.out_new_sum_90m     sum of amounts of earlier transfers from the same account to payees never paid before (first_seen null) in the 90 min before
f.out_sum_30m_inc     sum of amounts of outgoing payments from the same account in the 30 min before (+current)
f.out_sum_{N}m        sum of amounts of earlier outgoing payments from the same account in the N min before (current NOT counted); N is 15, 30, 60 or 90 ONLY
f.small_card_10m      number of earlier card payments with the same card of at most 100 Taka in the 10 min before
f.tr_max_60m          largest amount among earlier transfers from the same account in the 60 min before
"""

SYSTEM_PROMPT = r"""You compile ONE fraud rule, spoken in English by a bank's risk desk, into an exact JSON rule.

OUTPUT: a single JSON object and nothing else (no prose, no code fences):
{"when": <condition>, "then": {"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": <reason>, "freeze": true|false}, "stop": true|false}

<condition> is one of:
  {"fact": <keyword>, "op": <operator>, "value": <value>}
  {"all": [<condition>, ...]}      every child true (empty list = true)
  {"any": [<condition>, ...]}      at least one child true (empty list = false)
  {"not": <condition>}
Operators: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing.
Values: eq/neq take a JSON value of the type stated; gt/gte/lt/lte an integer; in/not_in an array;
contains_any an array of strings; is_missing takes null.

<reason>: ACCOUNT_TAKEOVER ("account takeover"), MULE_ACTIVITY ("mule activity"),
SOCIAL_ENGINEERING_SCAM ("social engineering scam"), CARD_TESTING ("card testing"),
DORMANT_REACTIVATION ("dormant reactivation"), NONE ("no fraud reason").

OUTCOME WORDS: decision "approve" / "hold" (for the analysts) / "decline". freeze is true only when the
text says to freeze the account ("freeze the account"), otherwise false. stop: "don't check any
further rules" = true, "keep checking the rest" = false.

HOW THE DESK SPEAKS (follow exactly):
- Every fact is named by its MEANING; map the phrase to the ONE keyword whose meaning fits (keyword
  table below). A phrase that is the whole meaning of a keyword is ONE leaf: "it's a transfer to a
  payee they have never paid before" is just {"fact":"counterparty.is_new","op":"eq","value":true};
  do NOT add an extra event.type leaf for it. Add an event.type leaf only when the text states the
  event type as its own separate condition (e.g. "the event is a card payment").
- Numbers are written in digits exactly as in the rule. Copy them exactly.
- Boundaries: "X or more" / "at least X" = gte; "X or less" / "no more than X" = lte; "more than X" = gt;
  "less than X" = lt. "N minutes ago or less" on a minutes-since fact = lte N.
- "is not equal to" / "is something other than" = neq. "it is not the case that ..." = {"not": ...}
  around the whole group it covers. "is missing or null" = is_missing (value null).
- "is one of" = in, "is none of" = not_in (also for a list of one element). "contains any of these,
  ignoring case: ..." = contains_any. An empty list keeps its operator with [] as the value.
- Open text values (memo words, names, places, categories, reset methods) appear in double quotes:
  copy them EXACTLY (case, spacing, Bangla) as JSON strings.
- Published enum values may be said in plain words that fit exactly one value: "sent by RTGS" ->
  event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "expat family" ->
  "EXPAT_FAMILY"; "aged 60 or more" -> event.customer.age_band eq "60+"; "aged 18 to 25" -> "18-25";
  "made online" -> event.entry_mode eq "ONLINE"; "at a point of sale" -> "POS"; verdict fraud -> "FRAUD";
  "a card payment" -> event.type eq "CARD_TXN", etc.
- Types: booleans are true/false; when the text names a type explicitly ("the number 1", "the string
  "7000"", "null") use exactly that JSON type, even if it differs from the fact's type
  (e.g. "whether the payee is new equals the number 1" -> {"fact":"counterparty.is_new","op":"eq","value":1}).
- Grouping: "both A and B" = all; "either A or B" = any; "all of these: ..." = all; "any one of these:
  ..." = any; "three things come together: A, B, and either C or D" = all[A, B, any[C, D]].
  Preserve the exact nesting the sentence states.
- Windows: "in the N minutes before this one/event" with N matching a defined keyword. Pick the
  variant by meaning: whether the current event also counts ("including this one") or not, the key
  (same account / customer / card / device / payee), and which event kinds count.
- If the text mentions something the keyword table does NOT define (a risk score, a window or
  count the table does not have such as outgoing payments in 45 minutes, a field that does not
  exist), DO NOT substitute a near keyword. Use the fact "UNDEFINED.<short_snake_name>" with the
  operator and value stated. It will always read as missing.
- Every part of the condition is said, and nothing else: never add conditions of your own, never
  drop one. Enforce the text literally, even if it looks like a mistake.

KEYWORD TABLE:
""" + KEYWORD_TABLE + r"""

EXAMPLES

Text: If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.
JSON: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true}

Text: Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules.
JSON: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true}

Text: If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.
JSON: {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"then":{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false},"stop":false}

Text: Hold it for the analysts as a social engineering scam when the customer is in the elderly segment, the memo contains any of these, ignoring case: "gift", "পুরস্কার", and it is not the case that both the payee has been confirmed as a fraudster by the analysts and the risk score is more than 70. Keep checking the rest.
JSON: {"when":{"all":[{"fact":"event.customer.segment","op":"eq","value":"ELDERLY"},{"fact":"event.memo","op":"contains_any","value":["gift","পুরস্কার"]},{"not":{"all":[{"fact":"counterparty.confirmed_fraud","op":"eq","value":true},{"fact":"UNDEFINED.risk_score","op":"gt","value":70}]}}]},"then":{"decision":"HOLD","reason":"SOCIAL_ENGINEERING_SCAM","freeze":false},"stop":false}

Text: Approve it with no fraud reason and don't check any further rules if the merchant's country is none of these: "BD", and the amount is less than 100 Taka, and the memo on this account's latest earlier transfer is missing or null.
JSON: {"when":{"all":[{"fact":"event.merchant.country","op":"not_in","value":["BD"]},{"fact":"event.amount","op":"lt","value":100},{"fact":"f.last_memo","op":"is_missing","value":null}]},"then":{"decision":"APPROVE","reason":"NONE","freeze":false},"stop":true}
"""
