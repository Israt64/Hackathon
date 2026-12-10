"""
Night Watch - HTTP service.
GET /health, POST /decide.  One asyncio loop; all per-night state is touched only from the
loop thread, so every night is serialised without locks.
"""
import asyncio
import hashlib
import json
import logging
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import engine
from engine import ApiError, Session, parse_ts
from compiler import compile_ruleset, CompileError

try:
    from llm_fallback import make_llm
    LLM = make_llm()
except Exception:                      # optional
    LLM = None

log = logging.getLogger("nightwatch")
app = FastAPI()
SESSIONS = {}          # sid -> Night
COMPILE_CACHE = {}


class Night:
    def __init__(self, sid):
        self.sid = sid
        self.sess = Session(sid)
        self.buffer = {}               # seq -> dict(ev, compiled, failed, fut, arrived)
        self.timer = None
        self.gap_ms = 1500


def canon(ev):
    d = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(d, sort_keys=True, ensure_ascii=False)


def err(status, code):
    return JSONResponse(status_code=status, content={"error": code})


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except Exception:
        return err(400, "MALFORMED_JSON")
    if not isinstance(ev, dict):
        return err(400, "MALFORMED_JSON")
    try:
        status, body = await handle(ev)
    except ApiError as e:
        return err(e.status, e.code)
    except Exception:
        log.exception("internal error")
        return JSONResponse(status_code=500, content={"error": "INTERNAL"})
    return JSONResponse(status_code=status, content=body)


# ---------------------------------------------------------------------------
async def handle(ev):
    engine.validate_envelope_and_fields(ev)
    sid, seq, typ = ev["session_id"], ev["seq"], ev["type"]

    night = SESSIONS.get(sid)
    if night is None:
        if typ != "SESSION_START":
            raise ApiError(400, "UNKNOWN_SESSION")
        night = SESSIONS[sid] = Night(sid)
    sess = night.sess

    # state-dependent validation
    if typ in engine.MONEY and sess.config is not None:
        if ev["account_id"] not in sess.balances:
            raise ApiError(400, "UNKNOWN_ACCOUNT")
        if typ == "TRANSFER" and ev["rail"] == "INTERNAL" and ev["counterparty"]["account_id"] not in sess.balances:
            raise ApiError(400, "UNKNOWN_ACCOUNT")

    c = canon(ev)
    if seq in sess.payloads:
        if sess.payloads[seq] != c:
            raise ApiError(409, "PAYLOAD_MISMATCH")
        if seq in sess.responses:
            return sess.responses[seq]
        return await night.buffer[seq]["fut"]          # duplicate of a pending event
    if seq < sess.next_seq or seq in sess.given_up:
        raise ApiError(409, "STALE_SEQ")

    compiled, failed = None, False
    if typ in ("SESSION_START", "RULES_UPDATE"):
        rs = ev["config"]["rules"] if typ == "SESSION_START" else ev["rules"]
        compiled, failed = await compile_async(rs)

    # a first SESSION_START that races with nothing: config for the gap timer
    if typ == "SESSION_START":
        night.gap_ms = ev["config"]["gap_timeout_ms"]

    loop = asyncio.get_running_loop()
    rec = {"ev": ev, "compiled": compiled, "failed": failed, "fut": loop.create_future(), "arrived": time.monotonic()}
    night.buffer[seq] = rec
    sess.payloads[seq] = c
    drain(night)
    arm(night)
    return await rec["fut"]


async def compile_async(rs):
    key = hashlib.sha1(json.dumps(rs, sort_keys=True).encode()).hexdigest()
    if key in COMPILE_CACHE:
        return COMPILE_CACHE[key]
    loop = asyncio.get_running_loop()
    try:
        compiled = await asyncio.wait_for(
            loop.run_in_executor(None, lambda: compile_ruleset(rs, LLM)), timeout=6.0)
        res = (compiled, False)
    except (CompileError, asyncio.TimeoutError, Exception) as e:
        log.warning("compile failed: %r", e)
        res = (None, True)
    COMPILE_CACHE[key] = res
    return res


def drain(night):
    sess = night.sess
    while sess.next_seq in night.buffer:
        seq = sess.next_seq
        rec = night.buffer.pop(seq)
        try:
            status, body = engine.process(sess, rec["ev"], rec["compiled"], rec["failed"])
        except Exception:
            log.exception("processing error")
            status, body = 500, {"error": "INTERNAL"}
        sess.responses[seq] = (status, body)
        sess.next_seq = seq + 1
        if not rec["fut"].done():
            rec["fut"].set_result((status, body))


def arm(night):
    """Make sure a timer exists whenever something is waiting behind a gap."""
    if night.timer is not None or not night.buffer:
        return
    oldest = min(r["arrived"] for r in night.buffer.values())
    delay = max(0.0, oldest + night.gap_ms / 1000.0 - time.monotonic())
    loop = asyncio.get_running_loop()
    night.timer = loop.call_later(delay + 0.005, on_timer, night)


def on_timer(night):
    night.timer = None
    sess = night.sess
    if night.buffer and sess.next_seq not in night.buffer:
        # has the oldest waiter really waited long enough?
        oldest = min(r["arrived"] for r in night.buffer.values())
        if time.monotonic() - oldest >= night.gap_ms / 1000.0 - 0.001:
            lowest = min(night.buffer)
            for s in range(sess.next_seq, lowest):
                sess.given_up.add(s)
            sess.next_seq = lowest
            drain(night)
    arm(night)
