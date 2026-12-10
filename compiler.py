"""
Night Watch rule compiler: spoken English (Rule Language 1.7) -> compiled rule.

Pipeline for one rule text:
  1. strip parentheticals, protect "quoted strings"
  2. find comparison phrases ("50000 Taka or more", "is one of ...") -> leaf placeholders
  3. extract the outcome (decision, reason, freeze, stop) and remove its words
  4. split what is left on connectives into clauses; map each clause to a keyword
  5. parse the connective structure (both/either/all of these/any one of these/not)

If something cannot be understood the compiler raises CompileError and the caller
may try the optional LLM fallback (llm_fallback.py).
"""
import re
import unicodedata

ENUM_SEGMENTS = {
    "student": "STUDENT", "students": "STUDENT",
    "salaried": "SALARIED",
    "business": "BUSINESS",
    "elderly": "ELDERLY",
    "expat family": "EXPAT_FAMILY", "expat-family": "EXPAT_FAMILY",
    "general": "GENERAL",
}
RAILS = ["NPSB", "BEFTN", "RTGS", "INTERNAL"]
EVENT_TYPES = {
    "login": "LOGIN", "device change": "DEVICE_CHANGE", "sim swap": "SIM_SWAP",
    "password reset": "PASSWORD_RESET", "beneficiary add": "BENEFICIARY_ADD",
    "transfer": "TRANSFER", "mfs cash-out": "MFS_CASHOUT", "mfs cashout": "MFS_CASHOUT",
    "card payment": "CARD_TXN", "bill payment": "BILL_PAY", "salary credit": "SALARY_CREDIT",
    "incoming remittance": "REMITTANCE_IN", "analyst verdict": "ANALYST_VERDICT",
}
REASONS = [
    (r"as an? account takeover", "ACCOUNT_TAKEOVER"),
    (r"as mule activity", "MULE_ACTIVITY"),
    (r"as an? social engineering scam|as a social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    (r"as card testing", "CARD_TESTING"),
    (r"as an? dormant reactivation|as a dormant reactivation", "DORMANT_REACTIVATION"),
    (r"with no fraud reason", "NONE"),
]


class CompileError(Exception):
    pass


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
NUM = r"-?\d+"
QS = r"\u27e6s(\d+)\u27e7"          # protected quoted string placeholder
ITEM = rf"(?:{NUM}|\u27e6s\d+\u27e7)"
LIST = rf"{ITEM}(?:\s*(?:,|;)\s*(?:and |or )?{ITEM}|\s+(?:and|or)\s+{ITEM})*"


class Ctx:
    def __init__(self):
        self.strings = []
        self.leaves = []       # list of dict(op, value) or full condition

    def new_leaf(self, op, value):
        self.leaves.append({"op": op, "value": value})
        return f"\u27e6L{len(self.leaves) - 1}\u27e7"


def _unstr(ctx, tok):
    m = re.fullmatch(QS, tok)
    if m:
        return ctx.strings[int(m.group(1))]
    return int(tok)


def _parse_list(ctx, text):
    items = re.findall(ITEM, text)
    return [_unstr(ctx, i) for i in items]


def _scalar(ctx, text):
    """parse a scalar value phrase: number | "str" | true | false | null | the number N | the string "x" """
    t = text.strip()
    m = re.fullmatch(rf"(?:the )?(?:number|integer) ({NUM})", t)
    if m:
        return int(m.group(1))
    m = re.fullmatch(rf"(?:the )?string ({QS})", t)
    if m:
        return _unstr(ctx, m.group(1))
    m = re.fullmatch(QS, t)
    if m:
        return _unstr(ctx, t)
    if re.fullmatch(NUM, t):
        return int(t)
    if t.lower() == "true":
        return True
    if t.lower() == "false":
        return False
    if t.lower() == "null":
        return None
    raise CompileError(f"bad scalar {text!r}")


SCALAR = rf"(?:(?:the )?(?:number|integer) {NUM}|(?:the )?string {QS}|{QS}|{NUM}|true|false|null)"


def _ago(ctx, m, op):
    tok = ctx.new_leaf(op, int(m.group(1)))
    if re.search(r"minutes? ago|days? ago", m.group(0), re.I):
        ctx.leaves[-1]["ago"] = True
    return tok


def _extract_comparisons(ctx, text):
    """Replace every comparison phrase with a leaf placeholder."""

    def sub(pattern, fn, flags=re.I):
        nonlocal text
        text = re.sub(pattern, fn, text, flags=flags)

    # age band said in words: "aged 60 or more" -> "60+"  (must run before numeric cmp)
    def agefn(m):
        return ctx.new_leaf("__age__", m.group(1) + "+") + " "
    sub(rf"\baged? ({NUM}) or more\b", agefn)
    sub(rf"\baged ({NUM}) to ({NUM})\b", lambda m: ctx.new_leaf("__age__", f"{m.group(1)}-{m.group(2)}") + " ")
    sub(rf"\baged ({NUM})-({NUM})\b", lambda m: ctx.new_leaf("__age__", f"{m.group(1)}-{m.group(2)}") + " ")

    # lists
    sub(rf"\bcontains any of these,?\s*ignoring case\s*[:,]?\s*({LIST})",
        lambda m: ctx.new_leaf("contains_any", [str(x) for x in _parse_list(ctx, m.group(1))]))
    sub(rf"\bis (?:none of|not one of)(?: these)?\s*[:,]?\s*({LIST})",
        lambda m: ctx.new_leaf("not_in", _parse_list(ctx, m.group(1))))
    sub(rf"\bis one of(?: these)?\s*[:,]?\s*({LIST})",
        lambda m: ctx.new_leaf("in", _parse_list(ctx, m.group(1))))
    sub(r"\bis one of an empty list of values,? which is never true",
        lambda m: ctx.new_leaf("in", []))
    sub(r"\bis none of an empty list of values,? which is always true",
        lambda m: ctx.new_leaf("not_in", []))
    sub(r"\bis missing or null\b", lambda m: ctx.new_leaf("is_missing", None))

    # equality / inequality
    sub(rf"\bis (?:not equal to|something other than)\s+({SCALAR})",
        lambda m: ctx.new_leaf("neq", _scalar(ctx, m.group(1))))
    sub(rf"\b(?:is equal to|is exactly|equals|is)\s+({SCALAR})(?![\w\u27e7])(?!\s*(?:or (?:more|less)|minutes|taka|times))",
        lambda m: ctx.new_leaf("eq", _scalar(ctx, m.group(1)))
        if re.search(r"true|false|null|number|string|\u27e6s", m.group(1)) or re.search(r"equal|exactly|equals", m.group(0), re.I)
        else m.group(0))

    # numeric
    sub(rf"({NUM})(?: (?:Taka|minutes?(?: ago)?|percent|%|days?(?: ago)?))? or more\b", lambda m: _ago(ctx, m, "gte"))
    sub(rf"({NUM})(?: (?:Taka|minutes?(?: ago)?|percent|%|days?(?: ago)?))? or less\b", lambda m: _ago(ctx, m, "lte"))
    sub(rf"\bat least ({NUM})\b", lambda m: ctx.new_leaf("gte", int(m.group(1))))
    sub(rf"\bno more than ({NUM})\b", lambda m: ctx.new_leaf("lte", int(m.group(1))))
    sub(rf"\bat most ({NUM})\b", lambda m: ctx.new_leaf("lte", int(m.group(1))))
    sub(rf"\bmore than ({NUM})\b", lambda m: ctx.new_leaf("gt", int(m.group(1))))
    sub(rf"\bless than ({NUM})\b", lambda m: ctx.new_leaf("lt", int(m.group(1))))
    return text


# ---------------------------------------------------------------------------
# outcome
# ---------------------------------------------------------------------------
def _extract_outcome(text):
    t = text
    decision = None
    for pat, dec in [(r"\bapprove it\b", "APPROVE"),
                     (r"\bhold it(?: for the analysts)?\b", "HOLD"),
                     (r"\bdecline it\b", "DECLINE")]:
        m = re.search(pat, t, re.I)
        if m:
            decision = dec
            t = t[:m.start()] + " " + t[m.end():]
            break
    if decision is None:
        raise CompileError("no decision")
    reason = None
    for pat, r in REASONS:
        m = re.search(pat, t, re.I)
        if m:
            reason = r
            t = t[:m.start()] + " " + t[m.end():]
            break
    if reason is None:
        raise CompileError("no reason")
    freeze = False
    m = re.search(r"\band freeze the account\b|\bfreeze the account\b", t, re.I)
    if m:
        freeze = True
        t = t[:m.start()] + " " + t[m.end():]
    stop = None
    m = re.search(r"\band don'?t check any further rules\b|\bdon'?t check any further rules\b", t, re.I)
    if m:
        stop = True
        t = t[:m.start()] + " " + t[m.end():]
    else:
        m = re.search(r"\band keep checking the rest\b|\bkeep checking the rest\b", t, re.I)
        if m:
            stop = False
            t = t[:m.start()] + " " + t[m.end():]
    if stop is None:
        raise CompileError("no stop flag")
    return t, {"decision": decision, "reason": reason, "freeze": freeze}, stop


# ---------------------------------------------------------------------------
# clause -> keyword
# ---------------------------------------------------------------------------
def _win(c):
    m = re.search(r"(\d+) minutes?(?: (?:before|prior to))", c)
    return int(m.group(1)) if m else None


def _has(c, *pats):
    return all(re.search(p, c) for p in pats)


def _classify(clause, leaf, ctx):
    """Return a condition dict for a clause that holds exactly one comparison leaf."""
    c = clause.lower()
    c = re.sub(r"\u27e6l\d+\u27e7", " ", c)
    c = re.sub(r"\s+", " ", c)
    op, val = leaf["op"], leaf["value"]
    W = _win(c)

    def cond(fact, op_=None, val_=None):
        return {"fact": fact, "op": op_ or op, "value": val if val_ is None and op_ is None else val_}

    # --- age band said in words
    if op == "__age__":
        return {"fact": "event.customer.age_band", "op": "eq", "value": val}

    ago = leaf.get("ago") or "minutes ago" in c or re.search(r"\bminutes? (?:have )?passed", c) or "ago" in c

    # --- minutes since ...
    if ago or "since" in c:
        if re.search(r"sim", c) and re.search(r"swap", c):
            return cond("f.mins_since_sim_swap")
        if re.search(r"device", c) and re.search(r"chang", c):
            return cond("f.mins_since_device_change")
        if re.search(r"password", c) and re.search(r"reset", c):
            return cond("f.mins_since_reset")
        if re.search(r"fail", c) and re.search(r"log", c):
            return cond("f.mins_since_fail")
        if re.search(r"(?:successful|successfully|last login|logged in|latest login)", c):
            return cond("f.mins_since_login")
        if re.search(r"beneficiar", c):
            return cond("counterparty.mins_since_beneficiary_add")
        if re.search(r"outgoing payment|last payment|latest payment|payment", c) and "log" not in c:
            return cond("f.mins_since_out")
        if re.search(r"first paid|first sent|first_seen|paid this payee", c):
            pass

    # --- first seen days
    if re.search(r"first paid|first sent|started paying", c) and "days" in c:
        return cond("counterparty.first_seen_days")

    # --- counterparty booleans
    if re.search(r"never paid before|never paid|not paid before|new payee|payee is new", c) and re.search(r"payee", c):
        if op in ("eq", "neq") or True:
            if op == "__bool__":
                pass
        return {"fact": "counterparty.is_new", "op": op, "value": val}
    if re.search(r"confirmed (?:as )?(?:a )?fraud", c):
        return {"fact": "counterparty.confirmed_fraud", "op": op, "value": val}
    if re.search(r"home", c) and re.search(r"geo|place|city|made|location|home", c) and op in ("eq", "neq"):
        if re.search(r"customer'?s? (?:usual|home)|home (?:place|city|district|location)|usual (?:place|city)|at home|is home", c):
            return {"fact": "txn.geo_is_home", "op": op, "value": val}

    # --- explicit features with windows
    f = _feature_leaf(c, W, op, val)
    if f:
        return f

    # --- built-ins
    if re.search(r"balance", c):
        return cond("account.balance")
    if re.search(r"hour", c) and re.search(r"clock|dhaka|hour", c) and "ago" not in c:
        return cond("txn.hour")
    if re.search(r"monthly (?:average|avg)|average monthly", c) and re.search(r"percent|%|times|share|of", c) and "average monthly outgoing amount" not in c.replace("percent", "") or "percent of" in c:
        return cond("txn.amount_pct_of_monthly_avg")

    # --- event fields
    ev = _event_leaf(c, op, val, ctx)
    if ev:
        return ev

    # unknown subject: reads a missing fact (spec 1.6 item 5)
    return {"fact": "__unknown__", "op": op, "value": val}


def _feature_leaf(c, W, op, val):
    def L(fact):
        return {"fact": fact, "op": op, "value": val}

    outgoing = re.search(r"outgoing payment|outgoing", c) is not None
    amount_sum = re.search(r"\b(?:sum|total|combined|altogether|worth)\b", c) is not None
    largest = re.search(r"largest|biggest|highest|maximum|max\b", c) is not None
    includes = re.search(r"including this|counting this|this one included|this event included|also counts|including the current", c) is not None

    # failed logins
    if re.search(r"fail", c) and re.search(r"log ?in", c):
        if re.search(r"same device|this device|the device", c):
            return L("f.dev_fail_30m") if W in (None, 30) else None
        if W == 25:
            return L("f.failed_25m")
        if W in (20, 30, 45, 60):
            return L(f"f.failed_logins_{W}m")
    # devices of a customer
    if re.search(r"different devices|distinct devices|devices", c) and re.search(r"log", c):
        return L("f.devices_60m")
    # people on a device
    if re.search(r"different (?:customers|people|users)|distinct (?:customers|people)", c) and re.search(r"device", c):
        return L("f.dev_people_60m")
    if re.search(r"device", c) and re.search(r"10000", c) and re.search(r"transfer|cash", c):
        return L("f.dev_big_60m")
    # agents
    if re.search(r"different agents|distinct agents|agents", c) and re.search(r"cash", c):
        return L("f.agents_90m")
    # sender / payer counts on a payee
    if re.search(r"different (?:accounts|senders|payers)|distinct (?:accounts|senders|payers)|senders|payers", c) and re.search(r"payee|same account|paid", c):
        if W == 15:
            return L("f.senders_15m")
        if W == 30:
            return L("f.cp_senders_30m")
        if W == 60:
            return L("f.senders_to_cp_60m") if includes or "already" not in c and "earlier" not in c and "before" not in c.split("minutes")[0] else L("f.payers_60m")
    # card
    if re.search(r"card", c):
        if largest:
            if W == 30:
                return L("f.card_max_30m")
            if W == 120:
                return L("f.card_max_120m")
        if re.search(r"100", c) and re.search(r"small|at most|or less|no more", c) and W == 10:
            return L("f.small_card_10m")
        m = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
        if W in m:
            return L(m[W])
    # bills
    if re.search(r"bill payment|bill", c) and W == 20 and not re.search(r"biller", c):
        return L("f.bills_20m")
    # cash-outs
    if re.search(r"cash-?outs?", c) and not outgoing:
        if largest and W == 45:
            return L("f.cash_max_45m")
        if W == 60 and re.search(r"customer", c) and not re.search(r"account", c):
            return L("f.cash_count_60m")
        if W == 10:
            return L("f.cashouts_10m")
        if W == 60:
            return L("f.cash_count_60m")
    # transfers
    if re.search(r"transfer", c):
        if re.search(r"new payee|never paid|first paid|first time", c) and amount_sum and W == 90:
            return L("f.out_new_sum_90m")
        if largest and W == 60:
            return L("f.tr_max_60m")
        if amount_sum and re.search(r"customer", c) and re.search(r"log", c) and W == 60:
            return L("f.cust_amt_60m")
    # outgoing payments
    if outgoing or re.search(r"payments?", c):
        if amount_sum or re.search(r"taka (?:sent|paid|moved)|amount", c) and W:
            if W == 30 and includes:
                return L("f.out_sum_30m_inc")
            if W in (15, 30, 60, 90):
                return L(f"f.out_sum_{W}m")
        if W == 60:
            return L("f.out_cnt_60m")
        if W in (10, 15, 20, 25, 30):
            return L(f"f.out_count_{W}m")
    # memos / methods / devices (latest)
    if re.search(r"memo", c) and re.search(r"latest|last|previous|most recent|earlier", c):
        if re.search(r"cash-?out", c):
            return L("f.last_out_memo")
        return L("f.last_memo")
    if re.search(r"reset", c) and re.search(r"method", c):
        return L("f.last_reset_method")
    if re.search(r"new device|moved (?:to|onto)|changed to", c) and re.search(r"latest|last|most recent|device change", c):
        return L("f.new_device")
    return None


def _event_leaf(c, op, val, ctx):
    def L(fact):
        return {"fact": fact, "op": op, "value": val}

    m = re.search(r"\bis (?:a|an) ([a-z -]+)$", c)
    if op == "__bool__":
        pass
    if re.search(r"customer'?s? segment|segment", c):
        return L("event.customer.segment")
    if re.search(r"age band|aged", c):
        return L("event.customer.age_band")
    if re.search(r"account (?:is|has been open|was opened)|account age|days old|open for", c):
        return L("event.customer.account_age_days")
    if re.search(r"inactive|last active|last been active|dormant for|silent", c):
        return L("event.customer.last_active_days")
    if re.search(r"average monthly|monthly outgoing|avg", c):
        return L("event.customer.avg_monthly_out")
    if re.search(r"usual|home (?:place|city|district)", c) and re.search(r"geo|place|city|district", c):
        return L("event.customer.home_geo")
    if re.search(r"merchant", c) and re.search(r"countr", c):
        return L("event.merchant.country")
    if re.search(r"merchant", c) and re.search(r"categor|kind|type|sells", c):
        return L("event.merchant.category")
    if re.search(r"merchant", c) and re.search(r"\bid\b|identif", c):
        return L("event.merchant.id")
    if re.search(r"payee'?s? bank|bank of the payee|payee bank", c):
        return L("event.counterparty.bank")
    if re.search(r"payee'?s? name|name of the payee", c):
        return L("event.counterparty.name")
    if re.search(r"payee'?s? account|payee account", c):
        return L("event.counterparty.account_id")
    if re.search(r"beneficiar", c) and re.search(r"name", c):
        return L("event.beneficiary.name")
    if re.search(r"beneficiar", c) and re.search(r"bank", c):
        return L("event.beneficiary.bank")
    if re.search(r"beneficiar", c) and re.search(r"account", c):
        return L("event.beneficiary.account_id")
    if re.search(r"memo", c):
        return L("event.memo")
    if re.search(r"biller|kind of bill|bill category|type of bill|bill is", c):
        return L("event.biller_category")
    if re.search(r"agent", c):
        return L("event.agent_id")
    if re.search(r"entry mode|how the card was used|used online|used at a point|paid (?:online|in person)", c):
        return L("event.entry_mode")
    if re.search(r"rail|sent (?:by|over|through)|channel", c):
        return L("event.rail")
    if re.search(r"remittance", c) and re.search(r"countr|from", c):
        return L("event.source_country")
    if re.search(r"salary", c) and re.search(r"paid by|source|employer|from", c):
        return L("event.source")
    if re.search(r"reset", c) and re.search(r"method|way|by", c):
        return L("event.method")
    if re.search(r"old device|device before|previous device", c):
        return L("event.old_device_id")
    if re.search(r"new device|device after", c):
        return L("event.new_device_id")
    if re.search(r"verdict", c):
        return L("event.verdict")
    if re.search(r"login", c) and re.search(r"worked|succeed|success|failed", c):
        return L("event.success")
    if re.search(r"device", c):
        return L("event.device_id")
    if re.search(r"card", c) and re.search(r"\bcard (?:id|used)|which card|the card is|card number", c):
        return L("event.card_id")
    if re.search(r"geo|place|city|district|location|made from|made in|from the place", c):
        return L("event.geo")
    if re.search(r"customer'?s? id|customer is|customer id", c):
        return L("event.customer.id")
    if re.search(r"amount|worth|sum of money|taka", c):
        return L("event.amount")
    if re.search(r"payment type|kind of event|type of event|event type", c):
        return L("event.type")
    return None


# implicit-boolean / enum clauses that have no comparison phrase
IMPLICIT = [
    (r"(?:it(?:'s| is)|this is) a transfer to a payee (?:they|this customer|the customer|who|that) (?:has|have|had) never paid(?: before)?",
     ("counterparty.is_new", "eq", True)),
    (r"(?:it(?:'s| is)|this is) a transfer to a payee (?:they|this customer|the customer) (?:has|have|had) (?:already )?paid before",
     ("counterparty.is_new", "eq", False)),
    (r"(?:it(?:'s| is)|this is) a transfer to a (?:new|first-time) payee", ("counterparty.is_new", "eq", True)),
    (r"(?:it(?:'s| is)|this is) a transfer to a known payee", ("counterparty.is_new", "eq", False)),
    (r"the payee (?:has been |is |was )?confirmed (?:as )?(?:a )?fraudster", ("counterparty.confirmed_fraud", "eq", True)),
    (r"the payee (?:has not been|hasn't been|is not|isn't) confirmed (?:as )?(?:a )?fraudster", ("counterparty.confirmed_fraud", "eq", False)),
    (r"(?:the )?(?:event|payment|transfer|cash-out)(?: is| was)? (?:made )?(?:from|at) the customer'?s? (?:usual|home) (?:place|city|district|location)", ("txn.geo_is_home", "eq", True)),
    (r"(?:the )?(?:event|payment|transfer|cash-out)(?: is| was)? (?:made )?(?:away from|outside|not (?:from|at|in)) the customer'?s? (?:usual|home) (?:place|city|district|location)", ("txn.geo_is_home", "eq", False)),
    (r"(?:the )?login (?:failed|did not work|didn't work|was unsuccessful)", ("event.success", "eq", False)),
    (r"(?:the )?login (?:worked|succeeded|was successful)", ("event.success", "eq", True)),
    (r"(?:it(?:'s| is)|this is) a (?:an )?(transfer|login|mfs cash-?out|card payment|bill payment|sim swap|device change|password reset|beneficiary add|salary credit|incoming remittance|analyst verdict)\b",
     ("event.type", "eq", "__TYPE__")),
    (r"(?:it(?:'s| is)|this is) sent by (npsb|beftn|rtgs|internal)\b", ("event.rail", "eq", "__RAIL__")),
    (r"(?:it(?:'s| is)|this is) (?:an? )?(npsb|beftn|rtgs|internal) transfer", ("event.rail", "eq", "__RAIL__")),
    (r"(?:the customer is|customers? (?:is|are)|it(?:'s| is) (?:for )?)(?:an? )?(elderly|student|salaried|business|general|expat[- ]family)(?: customers?)?", ("event.customer.segment", "eq", "__SEG__")),
    (r"(?:the )?(?:customer|account holder) is (?:an? )?(elderly|student|salaried|business|general|expat[- ]family)(?: customer)?", ("event.customer.segment", "eq", "__SEG__")),
    (r"(?:the )?(?:card is|payment is|card was) (?:used )?(online|at a point of sale)", ("event.entry_mode", "eq", "__ENTRY__")),
]


def _extract_implicit(ctx, text):
    def make(m, spec):
        fact, op, val = spec
        if val == "__TYPE__":
            val = EVENT_TYPES[re.sub(r"\s+", " ", m.group(1).lower()).replace("mfs cashout", "mfs cash-out")]
        elif val == "__RAIL__":
            val = m.group(1).upper()
        elif val == "__SEG__":
            val = ENUM_SEGMENTS[m.group(1).lower().replace("-", " ")]
        elif val == "__ENTRY__":
            val = "ONLINE" if m.group(1).lower() == "online" else "POS"
        ctx.leaves.append({"full": {"fact": fact, "op": op, "value": val}})
        return f" \u27e6L{len(ctx.leaves) - 1}\u27e7 "

    for pat, spec in IMPLICIT:
        text = re.sub(pat, lambda m, spec=spec: make(m, spec), text, flags=re.I)
    return text


# ---------------------------------------------------------------------------
# structure
# ---------------------------------------------------------------------------
TOKEN_RE = re.compile(
    r"(?P<LEAF>\u27e6L\d+\u27e7)"
    r"|(?P<NOT>it is not the case that|it's not the case that)"
    r"|(?P<ANYLIST>any one of (?:these|the following)(?: things| conditions)?\s*:?|at least one of (?:these|the following)\s*:?|any one of (?:these )?(?:two|three|four|five|six|\d+) things(?: is true)?\s*:?)"
    r"|(?P<ALLLIST>all of (?:these|the following)(?: things| conditions)?\s*:?|(?:two|three|four|five|six|\d+) things(?: all)?(?: come together| are true| hold| happen together| must (?:all )?hold)?\s*:?)"
    r"|\b(?P<BOTH>both)\b"
    r"|\b(?P<EITHER>either)\b"
    r"|\b(?P<AND>and on top of (?:both|all) of those|on top of (?:both|all) of those|and|plus)\b"
    r"|\b(?P<OR>or)\b"
    r"|(?P<SEP>[,;:])",
    re.I,
)


def _tokenize(text):
    toks = []
    for m in TOKEN_RE.finditer(text):
        kind = m.lastgroup
        if kind == "LEAF":
            toks.append(("LEAF", int(re.search(r"\d+", m.group()).group())))
        elif kind == "SEP":
            toks.append(("SEP", m.group()))
        else:
            toks.append((kind, m.group()))
    return toks


class Parser:
    def __init__(self, toks, leaves):
        self.t = toks
        self.i = 0
        self.leaves = leaves

    def peek(self):
        return self.t[self.i][0] if self.i < len(self.t) else None

    def eat(self):
        x = self.t[self.i]
        self.i += 1
        return x

    def skip_seps(self):
        while self.peek() == "SEP":
            self.i += 1

    def parse(self):
        node = self.seq(top=True)
        self.skip_seps()
        if self.i != len(self.t):
            raise CompileError(f"unparsed tokens {self.t[self.i:]}")
        return node

    def seq(self, top=False, stop_on=()):
        """items joined by AND / OR (one kind per level)."""
        self.skip_seps()
        items = [self.item()]
        conns = []
        while True:
            self.skip_seps()
            k = self.peek()
            if k in ("AND", "OR") and k not in stop_on:
                # lookahead: connective must be followed by an item
                save = self.i
                self.eat()
                self.skip_seps()
                if self.peek() in ("LEAF", "BOTH", "EITHER", "NOT", "ALLLIST", "ANYLIST", "AND", "OR"):
                    while self.peek() in ("AND", "OR"):
                        self.eat()
                        self.skip_seps()
                    conns.append(k)
                    items.append(self.item())
                    continue
                self.i = save
                break
            elif k in ("LEAF", "BOTH", "EITHER", "NOT", "ALLLIST", "ANYLIST") and top:
                # items separated only by commas
                conns.append("AND")
                items.append(self.item())
            else:
                break
        return self.combine(items, conns)

    @staticmethod
    def combine(items, conns):
        if len(items) == 1:
            return items[0]
        if all(c == "AND" for c in conns):
            return {"all": items}
        if all(c == "OR" for c in conns):
            return {"any": items}
        # mixed without grouping (the desk never does this): AND binds tighter
        groups, cur = [], [items[0]]
        for c, it in zip(conns, items[1:]):
            if c == "AND":
                cur.append(it)
            else:
                groups.append(cur)
                cur = [it]
        groups.append(cur)
        ors = [g[0] if len(g) == 1 else {"all": g} for g in groups]
        return {"any": ors}

    def item(self):
        self.skip_seps()
        k = self.peek()
        if k == "LEAF":
            return self.leaf(self.eat()[1])
        if k == "NOT":
            self.eat()
            self.skip_seps()
            return {"not": self.item()}
        if k == "BOTH":
            self.eat()
            a = self.item()
            self.skip_seps()
            if self.peek() != "AND":
                raise CompileError("both without and")
            self.eat()
            b = self.item()
            return {"all": [a, b]}
        if k == "EITHER":
            self.eat()
            a = self.item()
            self.skip_seps()
            if self.peek() != "OR":
                raise CompileError("either without or")
            self.eat()
            b = self.item()
            return {"any": [a, b]}
        if k in ("ALLLIST", "ANYLIST"):
            self.eat()
            items = self.list_items()
            return {"all": items} if k == "ALLLIST" else {"any": items}
        raise CompileError(f"unexpected token {self.t[self.i] if self.i < len(self.t) else 'END'}")

    def list_items(self):
        items = [self.item()]
        while True:
            self.skip_seps()
            if self.peek() in ("AND", "OR"):
                save = self.i
                self.eat()
                self.skip_seps()
                if self.peek() in ("LEAF", "BOTH", "EITHER", "NOT", "ALLLIST", "ANYLIST"):
                    items.append(self.item())
                    continue
                self.i = save
                break
            elif self.peek() in ("LEAF", "BOTH", "EITHER", "NOT", "ALLLIST", "ANYLIST"):
                items.append(self.item())
            else:
                break
        return items

    def leaf(self, idx):
        return self.leaves[idx]


# ---------------------------------------------------------------------------
# main entry
# ---------------------------------------------------------------------------
def _strip_parens(text):
    prev = None
    while prev != text:
        prev = text
        text = re.sub(r"\([^()]*\)", " ", text)
    return text


def compile_text(text):
    """Return (when_condition, then, stop) or raise CompileError."""
    ctx = Ctx()
    t = unicodedata.normalize("NFC", text).strip()
    t = t.replace("\u2019", "'").replace("\u2018", "'")
    # protect quoted strings (before anything else, exact content)
    def keep(m):
        ctx.strings.append(m.group(1) if m.group(1) is not None else m.group(2))
        return f"\u27e6s{len(ctx.strings) - 1}\u27e7"
    t = re.sub(r'"([^"]*)"|\u201c([^\u201d]*)\u201d', keep, t)
    t = _strip_parens(t)
    # inline two-kind lists would confuse the connective split
    t = re.sub(r"transfers or MFS cash-outs", "transfers/MFS cash-outs", t, flags=re.I)
    t = re.sub(r"transfers or logins", "transfers/logins", t, flags=re.I)
    t = re.sub(r"logins or transfers", "logins/transfers", t, flags=re.I)
    t = re.sub(r"MFS cash-outs or transfers", "MFS cash-outs/transfers", t, flags=re.I)
    t = _extract_implicit(ctx, t)
    t = _extract_comparisons(ctx, t)
    t, then, stop = _extract_outcome(t)

    # leaves: classify each clause
    # split into clauses on connective tokens while keeping tokens
    pieces = []
    pos = 0
    skeleton = []
    for m in TOKEN_RE.finditer(t):
        if m.lastgroup == "LEAF":
            continue
        pieces.append(t[pos:m.start()])
        skeleton.append(m)
        pos = m.end()
    pieces.append(t[pos:])

    # A leaf's clause = text of the piece(s) around its placeholder up to the nearest connective
    built = []
    for pi, piece in enumerate(pieces):
        for lm in re.finditer(r"\u27e6L(\d+)\u27e7", piece):
            idx = int(lm.group(1))
            leaf = ctx.leaves[idx]
            if "full" in leaf:
                built.append((idx, leaf["full"]))
                continue
            built.append((idx, _classify(piece, leaf, ctx)))
    compiled_leaves = {idx: c for idx, c in built}

    # remove everything that is not a token, keep the order of tokens and leaves
    toks = []
    for m in TOKEN_RE.finditer(t):
        k = m.lastgroup
        if k == "LEAF":
            toks.append(("LEAF", int(re.search(r"\d+", m.group()).group())))
        elif k == "SEP":
            toks.append(("SEP", m.group()))
        else:
            toks.append((k, m.group()))
    # drop leading/trailing connectives
    while toks and toks[0][0] in ("AND", "OR", "SEP"):
        toks.pop(0)
    while toks and toks[-1][0] in ("AND", "OR", "SEP"):
        toks.pop()
    if not toks:
        raise CompileError("empty condition")
    cond = Parser(toks, compiled_leaves).parse()
    return cond, then, stop


def compile_rule(rule):
    when, then, stop = compile_text(rule["text"])
    return {
        "id": rule["id"],
        "priority": rule.get("priority", 0),
        "enabled": bool(rule.get("enabled", True)),
        "when": when,
        "then": then,
        "stop": stop,
        "text": rule["text"],
    }


def compile_ruleset(rs, llm=None):
    rules = []
    for r in rs.get("rules", []):
        if not r.get("enabled", True):
            rules.append({"id": r["id"], "priority": r.get("priority", 0), "enabled": False,
                          "when": {"all": []}, "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
                          "stop": False, "text": r.get("text", "")})
            continue
        try:
            cr = compile_rule(r)
            if _has_unknown(cr["when"]) and llm is not None:
                raise CompileError("unknown subject; ask llm")
        except CompileError:
            if llm is None:
                raise
            cr = llm(r)
        rules.append(cr)
    return {"version": rs.get("version"), "default": rs["default"], "rules": rules}


def _has_unknown(c):
    if "fact" in c:
        return c["fact"] == "__unknown__"
    for k in ("all", "any"):
        if k in c:
            return any(_has_unknown(x) for x in c[k])
    if "not" in c:
        return _has_unknown(c["not"])
    return False
