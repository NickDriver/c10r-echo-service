"""
echo-service — v2 HTTP microservice for c10r.

Serves:
    GET  /health  → {"status": "ok", ...}
    POST /echo    → {"ok": true, "data": {"echoed": ...}}

If MS_ECHO_TOKEN is set, requests must include:
    Authorization: Bearer <MS_ECHO_TOKEN>
"""
from __future__ import annotations

import os
import socket
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

TOKEN = os.getenv("MS_ECHO_TOKEN")
HOSTNAME = socket.gethostname()

app = FastAPI(title="echo-service", version="2.0")


def check_auth(authorization: Optional[str]) -> None:
    # Auth disabled when no token configured — permissive for local dev.
    if not TOKEN:
        return
    if authorization != f"Bearer {TOKEN}":
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/health")
def health(authorization: Optional[str] = Header(default=None)):
    check_auth(authorization)
    return {"status": "ok", "message": "echo-service alive", "hostname": HOSTNAME}


class EchoIn(BaseModel):
    text: str


@app.post("/echo")
def echo(body: EchoIn, authorization: Optional[str] = Header(default=None)):
    check_auth(authorization)
    return {"ok": True, "data": {"echoed": body.text}}
