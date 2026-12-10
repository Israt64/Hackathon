"""
Night Watch engine: per-night state, validation, features, rule evaluation, bank pipeline.
Everything here is synchronous and deterministic; ordering/waiting lives in app.py.
"""
import copy
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone, date

DHAKA = timezone(timedelta(hours=6))
MISSING = object()

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT
ALL_TYPES = MONEY | {"ANALYST_VERDICT", "BENEFICIARY_ADD", "DEVICE_CHANGE", "LOGIN", "PASSWORD_RESET",
                     "RULES_UPDATE", "SESSION_END", "SESSION_START", "SIM_SWAP"}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


class ApiError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")

CUSTOMER_FIELDS = {"id": str, "segment": str, "age_band": str, "account_age_days": int,
                   "last_active_days": int, "avg_monthly_out": int, "home_geo": str}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}

# field -> expected python type (bool handled separately), "obj" for blocks
FIELDS = {
    "ANALYST_VERDICT": {"ref_seq": int, "verdict": str},
    "BENEFICIARY_ADD": {"customer": "customer", "beneficiary": "beneficiary"},
    "BILL_PAY": {"customer": "customer", "account_id": str, "amount": "amount", "biller_category": str},
    "CARD_TXN": {"customer": "customer", "account_id": str, "amount": "amount", "card_id": str,
                 "merchant": "merchant", "entry_mode": str},
    "DEVICE_CHANGE": {"customer": "customer", "old_device_id": str, "new_device_id": str},
    "LOGIN": {"customer": "customer", "device_id": str, "geo": str, "success": bool},
    "MFS_CASHOUT": {"customer": "customer", "account_id": str, "amount": "amount", "agent_id": str, "geo": str},
    "PASSWORD_RESET": {"customer": "customer", "device_id": str, "method": str},
    "REMITTANCE_IN": {"customer": "customer", "account_id": str, "amount": "amount", "source_country": str},
    "RULES_UPDATE": {"rules": "rules"},
    "SALARY_CREDIT": {"customer": "customer", "account_id": str, "amount": "amount", "source": str},
    "SESSION_END": {},
    "SESSION_START": {"config": "config"},
    "SIM_SWAP": {"customer": "customer"},
    "TRANSFER": {"customer": "customer", "account_id": str, "amount": "amount", "rail": str, "device_id": str,
                 "geo": str, "counterparty": "counterparty"},
}
BLOCKS = {
    "beneficiary": {"account_id": str, "bank": str, "name": str},
    "merchant": {"id": str, "category": str, "country": str},
    "counterparty": {"account_id": str, "bank": str, "name": str, "first_seen": "date_or_null"},
}


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def parse_ts(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=DHAKA)


def _check_scalar(v, typ, name):
    if v is None:
        raise ApiError(400, "MISSING_FIELD")
    if typ is str:
        if not isinstance(v, str):
            raise ApiError(400, "INVALID_FIELD")
    elif typ is int:
        if not _is_int(v):
            raise ApiError(400, "INVALID_FIELD")
    elif typ is bool:
        if not isinstance(v, bool):
            raise ApiError(400, "INVALID_FIELD")
    elif typ == "amount":
        if not _is_int(v) or v <= 0:
            raise ApiError(400, "INVALID_FIELD")


def _check_block(v, spec):
    if v is None:
        raise ApiError(400, "MISSING_FIELD")
    if not isinstance(v, dict):
        raise ApiError(400, "INVALID_FIELD")
    for k, typ in spec.items():
        if k not in v:
            raise ApiError(400, "MISSING_FIELD")
        if typ == "date_or_null":
            fs = v[k]
            if fs is not None and (not isinstance(fs, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fs)):
                raise ApiError(400, "INVALID_FIELD")
            if fs is not None:
                try:
                    date.fromisoformat(fs)
                except ValueError:
                    raise ApiError(400, "INVALID_FIELD")
        else:
            _check_scalar(v[k], typ, k)


def validate_envelope_and_fields(ev):
    """Everything that can be checked without session state. Raises ApiError."""
    if not isinstance(ev, dict):
        raise ApiError(400, "MALFORMED_JSON")
    for k in ("session_id", "seq", "type", "ts", "received_at"):
        if k not in ev or ev[k] is None:
            raise ApiError(400, "MISSING_FIELD")
    if not isinstance(ev["session_id"], str) or not ev["session_id"]:
        raise ApiError(400, "INVALID_FIELD")
    if not _is_int(ev["seq"]) or ev["seq"] < 1:
        raise ApiError(400, "INVALID_FIELD")
    if not isinstance(ev["type"], str):
        raise ApiError(400, "INVALID_FIELD")
    if ev["type"] not in ALL_TYPES:
        raise ApiError(400, "UNKNOWN_TYPE")
    for k in ("ts", "received_at"):
        if not isinstance(ev[k], str) or not TS_RE.match(ev[k]):
            raise ApiError(400, "INVALID_FIELD")
        try:
            parse_ts(ev[k])
        except ValueError:
            raise ApiError(400, "INVALID_FIELD")
    spec = FIELDS[ev["type"]]
    # missing first (a missing field wins over a wrong type elsewhere: one problem per event anyway)
    for k in spec:
        if k not in ev or ev[k] is None:
            raise ApiError(400, "MISSING_FIELD")
    for k, typ in spec.items():
        v = ev[k]
        if typ == "customer":
            _check_customer(v)
        elif typ in BLOCKS:
            _check_block(v, BLOCKS[typ])
        elif typ == "config":
            _check_config(v)
        elif typ == "rules":
            _check_ruleset_shape(v)
        else:
            _check_scalar(v, typ, k)
    t = ev["type"]
    if t == "TRANSFER" and ev["rail"] not in RAILS:
        raise ApiError(400, "INVALID_FIELD")
    if t == "CARD_TXN" and ev["entry_mode"] not in ("ONLINE", "POS"):
        raise ApiError(400, "INVALID_FIELD")
    if t == "ANALYST_VERDICT" and ev["verdict"] not in ("FRAUD", "LEGIT"):
        raise ApiError(400, "INVALID_FIELD")
    if t in ("TRANSFER", "MFS_CASHOUT") and "memo" in ev and ev["memo"] is not None and not isinstance(ev["memo"], str):
        raise ApiError(400, "INVALID_FIELD")


def _check_customer(c):
    if not isinstance(c, dict):
        raise ApiError(400, "INVALID_FIELD")
    for k in CUSTOMER_FIELDS:
        if k not in c or c[k] is None:
            raise ApiError(400, "MISSING_FIELD")
    for k, typ in CUSTOMER_FIELDS.items():
        if typ is int:
            if not _is_int(c[k]) or c[k] < 0:
                raise ApiError(400, "INVALID_FIELD")
        elif not isinstance(c[k], str):
            raise ApiError(400, "INVALID_FIELD")
    if c["segment"] not in SEGMENTS or c["age_band"] not in AGE_BANDS:
        raise ApiError(400, "INVALID_FIELD")


def _check_config(cfg):
    if not isinstance(cfg, dict):
        raise ApiError(400, "INVALID_FIELD")
    for k in ("night_start", "night_end", "hold_capacity_per_hour", "gap_timeout_ms", "accounts", "rules"):
        if k not in cfg or cfg[k] is None:
            raise ApiError(400, "MISSING_FIELD")
    for k in ("hold_capacity_per_hour", "gap_timeout_ms"):
        if not _is_int(cfg[k]) or cfg[k] < 0:
            raise ApiError(400, "INVALID_FIELD")
    for k in ("night_start", "night_end"):
        if not isinstance(cfg[k], str) or not TS_RE.match(cfg[k]):
            raise ApiError(400, "INVALID_FIELD")
    if not isinstance(cfg["accounts"], list):
        raise ApiError(400, "INVALID_FIELD")
    for a in cfg["accounts"]:
        if not isinstance(a, dict):
            raise ApiError(400, "INVALID_FIELD")
        for k in ("account_id", "customer_id", "balance"):
            if k not in a or a[k] is None:
                raise ApiError(400, "MISSING_FIELD")
        if not isinstance(a["account_id"], str) or not isinstance(a["customer_id"], str) or not _is_int(a["balance"]):
            raise ApiError(400, "INVALID_FIELD")
    _check_ruleset_shape(cfg["rules"])


def _check_ruleset_shape(rs):
    if not isinstance(rs, dict):
        raise ApiError(400, "INVALID_FIELD")
    for k in ("version", "default", "rules"):
        if k not in rs or rs[k] is None:
            raise ApiError(400, "MISSING_FIELD")
    if not isinstance(rs["rules"], list) or not isinstance(rs["default"], dict):
        raise ApiError(400, "INVALID_FIELD")
    d = rs["default"]
    if d.get("decision") not in SEVERITY or not isinstance(d.get("reason"), str):
        raise ApiError(400, "INVALID_FIELD")
    for r in rs["rules"]:
        if not isinstance(r, dict):
            raise ApiError(400, "INVALID_FIELD")
        for k in ("id", "priority", "enabled", "text"):
            if k not in r or r[k] is None:
                raise ApiError(400, "MISSING_FIELD")
        if not isinstance(r["id"], str) or not _is_int(r["priority"]) or not isinstance(r["enabled"], bool) \
                or not isinstance(r["text"], str):
            raise ApiError(400, "INVALID_FIELD")


# ---------------------------------------------------------------------------
# facts / conditions
# ---------------------------------------------------------------------------
def _type_name(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, str):
        return "str"
    return "other"


def eval_leaf(fact_val, op, value):
    if op == "is_missing":
        return fact_val is MISSING or fact_val is None
    if fact_val is MISSING or fact_val is None:
        return False
    ft = _type_name(fact_val)
    if op in ("eq", "neq"):
        if _type_name(value) != ft:
            return False
        return (fact_val == value) if op == "eq" else (fact_val != value)
    if op in ("gt", "gte", "lt", "lte"):
        if ft != "int" or _type_name(value) != "int":
            return False
        return {"gt": fact_val > value, "gte": fact_val >= value,
                "lt": fact_val < value, "lte": fact_val <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(_type_name(x) == ft and x == fact_val for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if ft != "str" or not isinstance(value, list):
            return False
        f = unicodedata.normalize("NFC", fact_val).lower()
        for x in value:
            if isinstance(x, str) and unicodedata.normalize("NFC", x).lower() in f:
                return True
        return False
    return False


def cond_facts(c, out):
    if "fact" in c:
        out.add(c["fact"])
    for k in ("all", "any"):
        if k in c:
            for x in c[k]:
                cond_facts(x, out)
    if "not" in c:
        cond_facts(c["not"], out)


def eval_cond(c, getter):
    if "fact" in c:
        return eval_leaf(getter(c["fact"]), c["op"], c.get("value"))
    if "all" in c:
        return all(eval_cond(x, getter) for x in c["all"])
    if "any" in c:
        return any(eval_cond(x, getter) for x in c["any"])
    if "not" in c:
        return not eval_cond(c["not"], getter)
    return False


# ---------------------------------------------------------------------------
# session
# ---------------------------------------------------------------------------
def _dig(ev, path):
    cur = ev
    for p in path:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            return MISSING
    return MISSING if cur is None else cur


class Session:
    def __init__(self, sid):
        self.sid = sid
        self.history = []            # processed events in seq order (dicts with extras)
        self.responses = {}          # seq -> (status, body)
        self.payloads = {}           # seq -> canonical payload json
        self.given_up = set()
        self.next_seq = 1
        self.config = None
        self.balances = {}
        self.account_customer = {}
        self.frozen = set()
        self.holds = {}              # seq -> hold record
        self.hold_used = {}          # hour key -> count
        self.fraud_payees = set()
        self.ruleset = {"version": None, "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
        self.fact_sets = []          # (rule, set of facts) for enabled rules
        self.started = False

    # ---- helpers on history
    def _same(self, e, key_fn, cur_key):
        k = key_fn(e)
        return k is not MISSING and k == cur_key

    # ---- feature computation -------------------------------------------------
    def feature(self, name, ev, t):
        """ev: current event (dict), t: datetime of ev. Returns value or MISSING."""
        H = self.history

        def window(types, keyf, W, include_current=False, extra=None):
            cur_key = keyf(ev)
            if cur_key is MISSING:
                return MISSING
            lo = t - timedelta(minutes=W)
            res = []
            for e in H:
                if e["type"] not in types:
                    continue
                et = e["_t"]
                if not (lo <= et <= t):
                    continue
                if keyf(e) != cur_key or keyf(e) is MISSING:
                    continue
                if extra and not extra(e):
                    continue
                res.append(e)
            if include_current and ev["type"] in types and (not extra or extra(ev)):
                res.append(ev)
            return res

        def latest(types, keyf):
            cur_key = keyf(ev)
            if cur_key is MISSING:
                return MISSING, None
            for e in reversed(H):
                if e["type"] in types and keyf(e) is not MISSING and keyf(e) == cur_key:
                    return e, e
            return None, None

        acct = lambda e: e.get("account_id", MISSING) if e.get("account_id") is not None else MISSING
        cust = lambda e: e["customer"]["id"] if isinstance(e.get("customer"), dict) and "id" in e["customer"] else MISSING
        card = lambda e: e.get("card_id", MISSING) if e.get("card_id") is not None else MISSING
        dev = lambda e: e.get("device_id", MISSING) if e.get("device_id") is not None else MISSING
        payee = lambda e: e["counterparty"]["account_id"] if isinstance(e.get("counterparty"), dict) else MISSING
        OUT = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

        def cnt(types, keyf, W, cur=False, extra=None):
            r = window(types, keyf, W, cur, extra)
            return MISSING if r is MISSING else len(r)

        def amts(types, keyf, W, fn, cur=False, extra=None):
            r = window(types, keyf, W, cur, extra)
            if r is MISSING:
                return MISSING
            vals = [e["amount"] for e in r if isinstance(e.get("amount"), int)]
            return fn(vals)

        def distinct(types, keyf, W, valf, cur=False):
            r = window(types, keyf, W, cur)
            if r is MISSING:
                return MISSING
            seen = []
            for e in r:
                v = valf(e)
                if v is MISSING:
                    continue
                if not any(_type_name(v) == _type_name(s) and v == s for s in seen):
                    seen.append(v)
            return len(seen)

        def mins_since(types, keyf, extra=None):
            cur_key = keyf(ev)
            if cur_key is MISSING:
                return MISSING
            for e in reversed(H):
                if e["type"] in types and keyf(e) == cur_key and (not extra or extra(e)):
                    return int((t - e["_t"]).total_seconds() // 60)
            return MISSING

        m = re.fullmatch(r"f\.failed_logins_(\d+)m", name)
        if m:
            return cnt(("LOGIN",), cust, int(m.group(1)), extra=lambda e: e.get("success") is False)
        m = re.fullmatch(r"f\.out_count_(\d+)m", name)
        if m:
            return cnt(OUT, acct, int(m.group(1)))
        m = re.fullmatch(r"f\.out_sum_(\d+)m", name)
        if m:
            return amts(OUT, acct, int(m.group(1)), sum)

        if name == "f.agents_90m":
            return distinct(("MFS_CASHOUT",), acct, 90, lambda e: e["agent_id"] if "agent_id" in e else MISSING, cur=True)
        if name == "f.bills_20m":
            return cnt(("BILL_PAY",), acct, 20)
        if name == "f.card_30m":
            return cnt(("CARD_TXN",), card, 30)
        if name == "f.card_cnt_5m":
            return cnt(("CARD_TXN",), card, 5)
        if name == "f.card_count_10m":
            return cnt(("CARD_TXN",), card, 10)
        if name == "f.card_txn_15m":
            return cnt(("CARD_TXN",), card, 15)
        if name == "f.card_max_120m":
            v = amts(("CARD_TXN",), card, 120, lambda x: max(x) if x else MISSING, cur=True)
            return v
        if name == "f.card_max_30m":
            return amts(("CARD_TXN",), card, 30, lambda x: max(x) if x else MISSING)
        if name == "f.cash_count_60m":
            return cnt(("MFS_CASHOUT",), cust, 60)
        if name == "f.cash_max_45m":
            return amts(("MFS_CASHOUT",), acct, 45, lambda x: max(x) if x else MISSING)
        if name == "f.cashouts_10m":
            return cnt(("MFS_CASHOUT",), acct, 10)
        if name == "f.cp_senders_30m":
            return distinct(("TRANSFER",), payee, 30, lambda e: e.get("account_id", MISSING), cur=True)
        if name == "f.cust_amt_60m":
            return amts(("TRANSFER", "LOGIN"), cust, 60, sum)
        if name == "f.dev_big_60m":
            return cnt(("TRANSFER", "MFS_CASHOUT"), dev, 60, extra=lambda e: isinstance(e.get("amount"), int) and e["amount"] >= 10000)
        if name == "f.dev_fail_30m":
            return cnt(("LOGIN",), dev, 30, extra=lambda e: e.get("success") is False)
        if name == "f.dev_people_60m":
            return distinct(("LOGIN", "TRANSFER"), dev, 60, lambda e: cust(e))
        if name == "f.devices_60m":
            return distinct(("LOGIN",), cust, 60, lambda e: dev(e))
        if name == "f.failed_25m":
            return cnt(("LOGIN",), cust, 25, extra=lambda e: e.get("success") is False)
        if name in ("f.last_memo", "f.last_out_memo"):
            types = ("TRANSFER",) if name == "f.last_memo" else ("TRANSFER", "MFS_CASHOUT")
            e, _ = latest(types, acct)
            if e is MISSING or e is None:
                return MISSING
            v = e.get("memo")
            return MISSING if v is None else v
        if name == "f.last_reset_method":
            e, _ = latest(("PASSWORD_RESET",), cust)
            if e is MISSING or e is None:
                return MISSING
            v = e.get("method")
            return MISSING if v is None else v
        if name == "f.mins_since_device_change":
            return mins_since(("DEVICE_CHANGE",), cust)
        if name == "f.mins_since_fail":
            return mins_since(("LOGIN",), cust, extra=lambda e: e.get("success") is False)
        if name == "f.mins_since_login":
            return mins_since(("LOGIN",), cust, extra=lambda e: e.get("success") is True)
        if name == "f.mins_since_out":
            return mins_since(OUT, acct)
        if name == "f.mins_since_reset":
            return mins_since(("PASSWORD_RESET",), cust)
        if name == "f.mins_since_sim_swap":
            return mins_since(("SIM_SWAP",), cust)
        if name == "f.new_device":
            e, _ = latest(("DEVICE_CHANGE",), cust)
            if e is MISSING or e is None:
                return MISSING
            v = e.get("new_device_id")
            return MISSING if v is None else v
        if name == "f.out_cnt_60m":
            return cnt(OUT, acct, 60)
        if name == "f.out_new_sum_90m":
            return amts(("TRANSFER",), acct, 90, sum,
                        extra=lambda e: isinstance(e.get("counterparty"), dict) and e["counterparty"].get("first_seen") is None)
        if name == "f.out_sum_30m_inc":
            return amts(OUT, acct, 30, sum, cur=True)
        if name == "f.payers_60m":
            return distinct(("TRANSFER",), payee, 60, lambda e: e.get("account_id", MISSING))
        if name == "f.senders_15m":
            return distinct(("TRANSFER",), payee, 15, lambda e: e.get("account_id", MISSING), cur=True)
        if name == "f.senders_to_cp_60m":
            return distinct(("TRANSFER",), payee, 60, lambda e: e.get("account_id", MISSING), cur=True)
        if name == "f.small_card_10m":
            return cnt(("CARD_TXN",), card, 10, extra=lambda e: isinstance(e.get("amount"), int) and e["amount"] <= 100)
        if name == "f.tr_max_60m":
            return amts(("TRANSFER",), acct, 60, lambda x: max(x) if x else MISSING)
        return MISSING

    # ---- fact getter for the rule engine -------------------------------------
    def make_getter(self, ev, t, balance_before):
        cache = {}
        is_out = ev["type"] in MONEY_OUT

        def get(name):
            if name in cache:
                return cache[name]
            cache[name] = v = self._fact(name, ev, t, balance_before, is_out)
            return v
        return get

    def _fact(self, name, ev, t, bal, is_out):
        if name.startswith("event."):
            return _dig(ev, name[6:].split("."))
        if name == "account.balance":
            return bal if is_out else MISSING
        if name == "txn.hour":
            return t.astimezone(DHAKA).hour if is_out else MISSING
        if name == "txn.geo_is_home":
            if is_out and isinstance(ev.get("geo"), str):
                return ev["geo"] == ev["customer"]["home_geo"]
            return MISSING
        if name == "txn.amount_pct_of_monthly_avg":
            if is_out:
                return (ev["amount"] * 100) // max(1, ev["customer"]["avg_monthly_out"])
            return MISSING
        if name.startswith("counterparty."):
            if ev["type"] != "TRANSFER":
                return MISSING
            cp = ev["counterparty"]
            if name == "counterparty.is_new":
                return cp.get("first_seen") is None
            if name == "counterparty.first_seen_days":
                fs = cp.get("first_seen")
                if fs is None:
                    return MISSING
                return (t.astimezone(DHAKA).date() - date.fromisoformat(fs)).days
            if name == "counterparty.confirmed_fraud":
                return cp["account_id"] in self.fraud_payees
            if name == "counterparty.mins_since_beneficiary_add":
                cid = ev["customer"]["id"]
                for e in reversed(self.history):
                    if e["type"] == "BENEFICIARY_ADD" and e["customer"]["id"] == cid \
                            and e["beneficiary"]["account_id"] == cp["account_id"]:
                        return int((t - e["_t"]).total_seconds() // 60)
                return MISSING
            return MISSING
        if name.startswith("f."):
            return self.feature(name, ev, t)
        return MISSING

    # ---- rules -----------------------------------------------------------------
    def set_ruleset(self, compiled):
        self.ruleset = compiled
        self.fact_sets = []
        for r in compiled["rules"]:
            if r["enabled"]:
                fs = set()
                cond_facts(r["when"], fs)
                self.fact_sets.append(fs)

    def run_rules(self, getter):
        rs = self.ruleset
        rules = sorted([r for r in rs["rules"] if r["enabled"]], key=lambda r: (r["priority"], r["id"]))
        matched = []
        for r in rules:
            if eval_cond(r["when"], getter):
                matched.append(r)
                if r["stop"]:
                    break
        return matched

    def facts_out(self, getter):
        names = set()
        for fs in self.fact_sets:
            names |= fs
        out = {}
        for n in sorted(names):
            if n.startswith("event.") or n == "__unknown__":
                continue
            v = getter(n)
            out[n] = None if v is MISSING else v
        return out


# ---------------------------------------------------------------------------
# processing one in-order event
# ---------------------------------------------------------------------------
def hour_key(t):
    d = t.astimezone(DHAKA)
    return d.strftime("%Y-%m-%d %H")


def process(sess, ev, compiled=None, compile_failed=False):
    """Process the next in-order valid event. Returns (status, body)."""
    t = parse_ts(ev["ts"])
    ev["_t"] = t
    typ = ev["type"]

    if typ == "SESSION_START":
        cfg = ev["config"]
        sess.config = cfg
        sess.started = True
        for a in cfg["accounts"]:
            sess.balances[a["account_id"]] = a["balance"]
            sess.account_customer[a["account_id"]] = a["customer_id"]
        if compile_failed:
            sess.set_ruleset({"version": None, "default": cfg["rules"]["default"], "rules": []})
            sess.history.append(ev)
            return 422, {"error": "COMPILATION_FAILED"}
        sess.set_ruleset(compiled)
        sess.history.append(ev)
        return 200, copy.deepcopy(ACK)

    if typ == "RULES_UPDATE":
        sess.history.append(ev)
        if compile_failed:
            return 422, {"error": "COMPILATION_FAILED"}
        sess.set_ruleset(compiled)
        return 200, copy.deepcopy(ACK)

    if typ == "ANALYST_VERDICT":
        resolve_verdict(sess, ev)
        sess.history.append(ev)
        return 200, copy.deepcopy(ACK)

    if typ in MONEY:
        body = process_money(sess, ev, t)
        sess.history.append(ev)
        return 200, body

    sess.history.append(ev)
    return 200, copy.deepcopy(ACK)


def resolve_verdict(sess, ev):
    ref = ev["ref_seq"]
    orig = None
    for e in sess.history:
        if e.get("seq") == ref:
            orig = e
            break
    # FRAUD on a TRANSFER marks the payee, whatever happened to that transfer
    if ev["verdict"] == "FRAUD" and orig is not None and orig["type"] == "TRANSFER":
        sess.fraud_payees.add(orig["counterparty"]["account_id"])
    h = sess.holds.get(ref)
    if h is None or h["open"] is False:
        return
    h["open"] = False
    if ev["verdict"] == "FRAUD":
        sess.balances[h["account_id"]] += h["amount"]
    else:
        if h["credit_to"] and h["credit_to"] in sess.balances:
            sess.balances[h["credit_to"]] += h["amount"]


def process_money(sess, ev, t):
    typ, acct, seq = ev["type"], ev["account_id"], ev["seq"]
    amount = ev["amount"]

    if typ in MONEY_IN:
        sess.balances[acct] += amount
        return {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                "balance_after": sess.balances[acct], "facts": {},
                "explanation": f"{typ} credited {amount} Taka; incoming money is always approved."}

    bal_before = sess.balances[acct]

    if acct in sess.frozen:
        return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [], "actions": [],
                "balance_after": bal_before, "facts": {},
                "explanation": "Declined: the account is frozen."}

    if bal_before < amount:
        return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [], "actions": [],
                "balance_after": bal_before, "facts": {},
                "explanation": f"Declined: available balance {bal_before} is lower than {amount}."}

    getter = sess.make_getter(ev, t, bal_before)
    matched = sess.run_rules(getter)
    facts = sess.facts_out(getter)

    default = sess.ruleset["default"]
    if matched:
        decision = max((r["then"]["decision"] for r in matched), key=lambda d: SEVERITY[d])
        reasons = []
        for r in matched:
            rc = r["then"]["reason"]
            if rc not in reasons:
                reasons.append(rc)
        if len(reasons) > 1 and "NONE" in reasons:
            reasons.remove("NONE")
    else:
        decision = default["decision"]
        reasons = [default["reason"]]
    matched_ids = [r["id"] for r in matched]

    hk = hour_key(t)
    if decision == "HOLD":
        cap = sess.config["hold_capacity_per_hour"]
        if sess.hold_used.get(hk, 0) >= cap:
            decision = "APPROVE"
            reasons = ["HOLD_CAPACITY_EXCEEDED"]
        else:
            sess.hold_used[hk] = sess.hold_used.get(hk, 0) + 1

    actions = []
    if decision == "DECLINE" and any(r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched):
        actions = [{"type": "FREEZE", "account_id": acct}]
        sess.frozen.add(acct)

    credit_to = None
    if typ == "TRANSFER" and ev["rail"] == "INTERNAL":
        credit_to = ev["counterparty"]["account_id"]

    if decision == "APPROVE":
        sess.balances[acct] -= amount
        if credit_to and credit_to in sess.balances:
            sess.balances[credit_to] += amount
    elif decision == "HOLD":
        sess.balances[acct] -= amount
        sess.holds[seq] = {"account_id": acct, "amount": amount, "credit_to": credit_to, "open": True}

    expl = (f"{decision} on {typ} of {amount} Taka; matched rules: {matched_ids or 'none'}; "
            f"reason codes: {reasons}; facts: {json.dumps(facts, ensure_ascii=False)}.")
    return {"decision": decision, "reason_codes": reasons, "matched_rules": matched_ids, "actions": actions,
            "balance_after": sess.balances[acct], "facts": facts, "explanation": expl}
