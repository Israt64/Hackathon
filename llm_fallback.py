"""
Optional LLM fallback for rule texts the deterministic compiler cannot map.
Enabled only when ANTHROPIC_API_KEY is set. Output is validated against the keyword table.
"""
import json
import os
import re
import urllib.request

KEYWORDS = open(os.path.join(os.path.dirname(__file__), "keywords.txt"), encoding="utf-8").read()

PROMPT = """You compile one spoken fraud rule (English) into JSON. Use ONLY keywords from the table.
Output exactly one JSON object: {"when": condition, "then": {"decision": "APPROVE|HOLD|DECLINE", "reason": "<REASON or NONE>", "freeze": bool}, "stop": bool}
condition = {"fact": kw, "op": op, "value": v} | {"all": [..]} | {"any": [..]} | {"not": cond}
ops: eq neq gt gte lt lte in not_in contains_any is_missing.
Conventions: "X or more"/"at least X" = gte; "X or less"/"no more than X" = lte; "more than" = gt; "less than" = lt;
"is one of" = in; "is none of" = not_in; "contains any of these, ignoring case" = contains_any; "is missing or null" = is_missing.
"and freeze the account" = freeze true. "don't check any further rules" = stop true; "keep checking the rest" = stop false.
Types are strict: "the number 1" is integer 1, "the string \\"7000\\"" is a string. Booleans are true/false.
Enum plain words -> codes (elderly customers -> "ELDERLY", aged 60 or more -> "60+", sent by RTGS -> "RTGS").
If the text mentions something the table does not define, use {"fact": "__unknown__", ...} for that leaf.
Return JSON only.

KEYWORD TABLE:
""" + KEYWORDS


def make_llm():
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    model = os.environ.get("NW_MODEL", "claude-haiku-4-5")

    def call(rule):
        body = {"model": model, "max_tokens": 1200,
                "system": PROMPT, "messages": [{"role": "user", "content": rule["text"]}]}
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                                     headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                              "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read())
        txt = "".join(b.get("text", "") for b in data["content"])
        txt = re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.M).strip()
        out = json.loads(txt)
        return {"id": rule["id"], "priority": rule["priority"], "enabled": rule["enabled"],
                "when": out["when"], "then": {"decision": out["then"]["decision"], "reason": out["then"]["reason"],
                                              "freeze": bool(out["then"].get("freeze"))},
                "stop": bool(out["stop"]), "text": rule["text"]}
    return call
