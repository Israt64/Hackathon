import asyncio, json, time, httpx
from app import app
from compiler import compile_text

CUST = {"id":"C-1","segment":"ELDERLY","age_band":"60+","account_age_days":900,"last_active_days":2,"avg_monthly_out":20000,"home_geo":"Rajshahi"}
def ev(seq, typ, ts, **kw):
    d = {"session_id":"X-1","seq":seq,"type":typ,"ts":f"2026-12-10T23:{ts:02d}:00+06:00","received_at":f"2026-12-10T23:{ts:02d}:01+06:00"}
    d.update(kw); return d
RULES = {"version":"R","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"A","priority":1,"enabled":True,"text":"If the amount is more than 30000 Taka, then hold it for the analysts as a social engineering scam, and keep checking the rest."},
 {"id":"B","priority":2,"enabled":True,"text":"If the account has already sent 2 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, decline it as mule activity, freeze the account, and don't check any further rules."}]}
START = ev(1,"SESSION_START",0,config={"night_start":"2026-12-10T22:30:00+06:00","night_end":"2026-12-11T04:00:00+06:00","hold_capacity_per_hour":1,"gap_timeout_ms":600,"accounts":[{"account_id":"A-1","customer_id":"C-1","balance":100000},{"account_id":"A-2","customer_id":"C-2","balance":5}],"rules":RULES})
def tr(seq, ts, amt, rail="NPSB", cp="X-9"):
    return ev(seq,"TRANSFER",ts,customer=CUST,account_id="A-1",amount=amt,rail=rail,device_id="D1",geo="Dhaka",counterparty={"account_id":cp,"bank":"B","name":"N","first_seen":None})

async def main():
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10)
    async def post(e): 
        r = await c.post("/decide", json=e); return r.status_code, r.json()
    print("start", await post(START))
    print("dup start", await post(START))
    print("2 amount 10000", (await post(tr(2,1,10000)))[1]["balance_after"])
    # gap: seq 3 lost, 4 arrives -> waits 600ms then processed, 3 late => STALE
    t0=time.time(); s,b = await post(tr(4,3,40000)); print("seq4 after gap", s, b["decision"], b["reason_codes"], b["balance_after"], round(time.time()-t0,2),"s")
    print("late seq3", await post(tr(3,2,100)))
    print("dup seq4", (await post(tr(4,3,40000)))[1]["decision"])
    print("mismatch seq4", await post(tr(4,3,41000)))
    # capacity: hold_capacity 1 -> second HOLD in the same hour becomes APPROVE
    s,b = await post(tr(5,5,35000)); print("5 hold-cap", b["decision"], b["reason_codes"], b["matched_rules"], b["balance_after"])
    # B rule: 2+ outgoing in 10 min -> decline + freeze
    s,b = await post(tr(6,6,10)); print("6", b["decision"], b["reason_codes"], b["actions"], b["facts"])
    s,b = await post(tr(7,7,10)); print("7 frozen", b["decision"], b["reason_codes"])
    # verdict FRAUD releases hold on seq 4 (it was a HOLD)
    s,b = await post(ev(8,"ANALYST_VERDICT",8,ref_seq=4,verdict="FRAUD")); print("8", b)
    s,b = await post(ev(9,"SALARY_CREDIT",9,customer=CUST,account_id="A-1",amount=7,source="X")); print("9 credit frozen ok", b["balance_after"])
    # validation
    bad = tr(10,10,0); print("amount 0", await post(bad))
    bad = tr(10,10,5); del bad["rail"]; print("missing rail", await post(bad))
    bad = tr(10,10,5); bad["account_id"]="A-77"; print("unknown acct", await post(bad))
    print("unknown type", await post(ev(10,"FOO",10)))
    print("unknown session", await post({**ev(1,"LOGIN",1), "session_id":"nope"}))
    r = await c.post("/decide", content=b"{bad"); print("malformed", r.status_code, r.json())
    # concurrency: 30 events at once, shuffled, on a fresh night
    import random
    st = dict(START); st["session_id"]="X-2"
    await c.post("/decide", json=st)
    evs=[]
    for k in range(2,32):
        e = ev(k,"SALARY_CREDIT",min(k,59),customer={**CUST},account_id="A-1",amount=1,source="s"); e["session_id"]="X-2"; evs.append(e)
    random.shuffle(evs)
    res = await asyncio.gather(*[c.post("/decide", json=e) for e in evs])
    bals = sorted(r.json()["balance_after"] for r in res)
    print("rush balances", bals[0], bals[-1], bals == list(range(100001,100031)))

    for t in [
      "Hold it for the analysts as card testing when the card has made at least 3 card payments in the 10 minutes before this one and the merchant's country is something other than \"BD\"; keep checking the rest.",
      "If it is not the case that both the customer is elderly and the amount is 5000 Taka or less, decline it with no fraud reason and don't check any further rules.",
      "Decline it as a dormant reactivation and freeze the account, and don't check any further rules, when the customer has been inactive for 180 days or more and the amount is more than 80 percent... ",
    ]:
        try: print(json.dumps(compile_text(t)))
        except Exception as e: print("ERR", e)
asyncio.run(main())
