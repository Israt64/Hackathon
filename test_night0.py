import asyncio, json, sys, time
import httpx
from app import app

NIGHT = sys.argv[1] if len(sys.argv) > 1 else "/home/claude/w/problem_set/Night_Watch_Night_0.json"
GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"]

async def main():
    d = json.load(open(NIGHT))
    dels = d["deliveries"]
    tr = httpx.ASGITransport(app=app)
    ok = bad = 0
    async with httpx.AsyncClient(transport=tr, base_url="http://t", timeout=10) as c:
        r = await c.get("/health"); print("health", r.status_code, r.json())
        i = 0
        while i < len(dels):
            x = dels[i]
            if x["wave"] == "seq":
                group = [x]; i += 1
            else:
                group = []
                blk = x.get("block")
                while i < len(dels) and dels[i]["wave"] == x["wave"] and dels[i].get("block") == blk:
                    group.append(dels[i]); i += 1
            order = group
            if x["wave"] == "ooo":
                wv = d["waves"][0]["order"]
                order = sorted(group, key=lambda g: wv.index(g["event"]["seq"]))
            async def send(g, delay):
                await asyncio.sleep(delay)
                return g, await c.post("/decide", json=g["event"])
            res = await asyncio.gather(*[send(g, k * 0.02) for k, g in enumerate(order)])
            for g, r in res:
                exp = g["body"]; got = r.json()
                good = r.status_code == g["status"]
                if good and g["status"] == 200:
                    for k in GRADED:
                        if k in exp and exp[k] != got.get(k):
                            good = False; print("  diff", g["event"]["seq"], k, exp[k], got.get(k))
                elif good:
                    good = exp == got
                ok += good; bad += (not good)
                print(("OK  " if good else "FAIL"), g["event"]["seq"], g["event"]["type"], r.status_code, got.get("decision"))
    print("passed", ok, "failed", bad)
asyncio.run(main())
