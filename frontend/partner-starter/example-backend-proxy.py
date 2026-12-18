# example-backend-proxy.py
#
# Reference only — NOT part of this repo's deployed services, and not
# wired into api_server.py. This is what to hand a JV/integration partner
# alongside resi-starter.html: the thin backend that holds their Sustaine
# partner Bearer token and proxies resi-starter.html's five relative
# calls (/coverage, /analyze, /bill-parse, /solution-questions,
# /quote-request) to the real API.
#
# Why this has to exist at all: resi-starter.html is static HTML/JS served
# to a browser. A bearer token embedded in that JS is extractable by any
# visitor via devtools — the same exposure a leaked X-API-Key would have.
# This proxy keeps the token server-side, where only the partner's own
# backend process ever sees it.
#
# Run: SUSTAINE_API_TOKEN=sk_... SUSTAINE_API_BASE=https://chargg-api.onrender.com uvicorn example-backend-proxy:app --port 4000
# Then open resi-starter.html with ?api=http://localhost:4000

import os

import httpx
from fastapi import FastAPI, Request, Response, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from typing import List, Optional

SUSTAINE_API_BASE = os.environ["SUSTAINE_API_BASE"]
SUSTAINE_API_TOKEN = os.environ["SUSTAINE_API_TOKEN"]  # never sent to the browser

app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

_auth_headers = {"Authorization": f"Bearer {SUSTAINE_API_TOKEN}"}


@app.get("/coverage")
async def coverage(utility: Optional[str] = None, state: Optional[str] = None):
    async with httpx.AsyncClient() as client:
        upstream = await client.get(
            f"{SUSTAINE_API_BASE}/v1/coverage",
            params={k: v for k, v in {"utility": utility, "state": state}.items() if v},
            headers=_auth_headers,
        )
    return Response(content=upstream.content, status_code=upstream.status_code, media_type="application/json")


@app.post("/analyze")
async def analyze(request: Request):
    body = await request.body()
    async with httpx.AsyncClient(timeout=35) as client:
        upstream = await client.post(
            f"{SUSTAINE_API_BASE}/v1/analyses",
            content=body,
            headers={**_auth_headers, "Content-Type": "application/json"},
        )
    return Response(content=upstream.content, status_code=upstream.status_code, media_type="application/json")


@app.post("/bill-parse")
async def bill_parse(files: List[UploadFile] = File(...)):
    # Forward the uploaded file(s) as multipart, same as the browser sent them.
    upstream_files = [("files", (f.filename, await f.read(), f.content_type)) for f in files]
    async with httpx.AsyncClient(timeout=35) as client:
        upstream = await client.post(
            f"{SUSTAINE_API_BASE}/v1/bill-parse",
            files=upstream_files,
            headers=_auth_headers,
        )
    # A 429 here means YOUR daily/per-minute bill-parse allowance from
    # Sustaine is used up for now — surface it to the person, don't retry
    # in a loop; every retry is another real AI call on Sustaine's bill.
    return Response(content=upstream.content, status_code=upstream.status_code, media_type="application/json")


@app.get("/solution-questions")
async def solution_questions():
    # Static per-client content — cheap to call, but resi-starter.html
    # still only calls this once per page load and caches the result, so
    # nothing here needs its own rate limiting the way bill-parse does.
    async with httpx.AsyncClient() as client:
        upstream = await client.get(
            f"{SUSTAINE_API_BASE}/v1/solution-questions",
            headers=_auth_headers,
        )
    return Response(content=upstream.content, status_code=upstream.status_code, media_type="application/json")


@app.post("/quote-request")
async def quote_request(request: Request):
    # Named singular here to match /analyze's convention on this file's own
    # relative routes — still forwards to Sustaine's actual plural path.
    body = await request.body()
    async with httpx.AsyncClient(timeout=35) as client:
        upstream = await client.post(
            f"{SUSTAINE_API_BASE}/v1/quote-requests",
            content=body,
            headers={**_auth_headers, "Content-Type": "application/json"},
        )
    return Response(content=upstream.content, status_code=upstream.status_code, media_type="application/json")
