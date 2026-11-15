"""An unmodified FastAPI application (the owner's service stand-in)."""
import asyncio
import hashlib
import os

from fastapi import FastAPI, Request

app = FastAPI()


@app.get("/hello")
async def hello():
    loop = asyncio.get_running_loop()
    return {"pid": os.getpid(), "loop": f"{type(loop).__module__}.{type(loop).__name__}"}


@app.post("/webhook")
async def webhook(request: Request):
    body = await request.body()
    return {"len": len(body), "sha256": hashlib.sha256(body).hexdigest()}


@app.get("/slow")
async def slow(s: float = 3):
    await asyncio.sleep(s)
    return {"slept": s}


@app.get("/out/{kind}")
async def out(kind: str):
    try:
        if kind == "httpx":
            import httpx
            async with httpx.AsyncClient(timeout=10) as c:
                a = (await c.get("http://catalog.corp.test/x")).json()["service"]
                b = (await c.get("https://target-a-control-plane:6443/version",
                                 headers={"Authorization": "Bearer test-token"})).json()["gitVersion"]
            return {"ok": True, "result": [a, b]}
        if kind == "aiohttp":
            import aiohttp
            async with aiohttp.ClientSession() as s:
                async with s.get("http://catalog.corp.test/x") as r:
                    a = (await r.json())["service"]
                async with s.get("https://target-a-control-plane:6443/version",
                                 headers={"Authorization": "Bearer test-token"}) as r:
                    b = (await r.json())["gitVersion"]
            return {"ok": True, "result": [a, b]}
        if kind == "raw":
            r, w = await asyncio.open_connection("catalog.corp.test", 80)
            w.write(b"GET /raw HTTP/1.0\r\nHost: catalog.corp.test\r\n\r\n")
            data = await r.read()
            return {"ok": b"catalog" in data, "result": data[-60:].decode()}
        if kind == "dns":
            import dns.asyncresolver
            a = [x.address for x in await dns.asyncresolver.resolve("catalog.corp.test", "A")]
            return {"ok": a == ["10.96.0.11"], "result": a}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
    return {"ok": False, "error": "unknown kind"}
