import asyncio
import csv
import hmac
import io
import os
import secrets
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from typing import Literal

from pydantic import BaseModel

from .engine import Engine
from .tools import Session, dispatch

STATIC = os.path.join(os.path.dirname(__file__), "..", "static")
engine = Engine(os.environ.get("VAANIKHATA_DB", "vaanikhata.db"))
# The owner PIN never has a built-in default. Set VAANIKHATA_OWNER_PIN. With none set, the app picks a random PIN and
# prints it in the terminal, unless VAANIKHATA_LOCAL_DEMO=1 is set explicitly, which allows 1234 on a local machine.
OWNER_PIN = os.environ.get("VAANIKHATA_OWNER_PIN") or (
    "1234" if os.environ.get("VAANIKHATA_LOCAL_DEMO") == "1" else f"{secrets.randbelow(10**6):06d}")
if not os.environ.get("VAANIKHATA_OWNER_PIN") and os.environ.get("VAANIKHATA_LOCAL_DEMO") != "1":
    print(f"[VaaniKhata] VAANIKHATA_OWNER_PIN is not set. Owner PIN for this run: {OWNER_PIN}", flush=True)

# Simulated-demo endpoints and the plain-HTTP confirm fallback change the real database, so they are OFF unless
# VAANIKHATA_ENABLE_DEMO=1, and even then they need the owner PIN. The real on-screen Haan goes over the voice socket,
# which is tied to the session that staged the entry.
DEMO_ENABLED = os.environ.get("VAANIKHATA_ENABLE_DEMO") == "1"


def demo_only(request: Request, x_owner_pin: str | None = Header(default=None)):
    if not DEMO_ENABLED:
        raise HTTPException(status_code=404, detail="not found")
    owner_only(request, x_owner_pin)


_FAILS = {}                     # client ip -> recent failed PIN attempt times
FAIL_LIMIT, FAIL_WINDOW_S = 5, 60


def owner_only(request: Request, x_owner_pin: str | None = Header(default=None)):
    """Owner actions (approve, undo, reset, evaluation results) need the owner PIN. Shop-side actions (speak, tap Haan)
    do not. Five wrong PINs from one address in a minute lock that address out for the rest of the minute."""
    if not x_owner_pin:                                   # no PIN sent: refuse, but do not count it as a wrong guess
        raise HTTPException(status_code=401, detail="owner PIN required")
    ip = request.client.host if request.client else "?"
    now = time.time()
    recent = [t for t in _FAILS.get(ip, []) if now - t < FAIL_WINDOW_S]
    if len(recent) >= FAIL_LIMIT:
        _FAILS[ip] = recent
        raise HTTPException(status_code=429, detail="too many wrong PINs, wait a minute")
    if not hmac.compare_digest((x_owner_pin or "").encode(), OWNER_PIN.encode()):
        _FAILS[ip] = recent + [now]
        raise HTTPException(status_code=401, detail="owner PIN required")
    _FAILS.pop(ip, None)


@asynccontextmanager
async def lifespan(app):
    async def sweeper():
        while True:
            await asyncio.sleep(5)
            engine.expire_pending()
    task = asyncio.create_task(sweeper())
    yield
    task.cancel()


app = FastAPI(title="VaaniKhata prototype", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def shop():
    return FileResponse(os.path.join(STATIC, "shop.html"))


@app.get("/dashboard")
def dashboard():
    return FileResponse(os.path.join(STATIC, "dashboard.html"))


@app.get("/api/mode")
def mode():
    return {"demo": DEMO_ENABLED}


@app.get("/api/state", dependencies=[Depends(owner_only)])
def state():
    s = engine.snapshot()
    from .live import live_available
    s["live_available"] = live_available()
    return s


class Approval(BaseModel):
    approve: bool


@app.post("/api/approvals/{txn_id}", dependencies=[Depends(owner_only)])
def approve(txn_id: str, body: Approval):
    return engine.decide_approval(txn_id, body.approve)


class Confirm(BaseModel):
    version: int


@app.post("/api/readback_shown/{txn_id}", dependencies=[Depends(demo_only)])
def readback_shown(txn_id: str, body: Confirm):
    return engine.mark_readback(txn_id, body.version)


@app.post("/api/confirm/{txn_id}", dependencies=[Depends(demo_only)])
def confirm_tap(txn_id: str, body: Confirm):
    return engine.confirm_tap(txn_id, body.version)


@app.post("/api/undo/{txn_id}", dependencies=[Depends(owner_only)])
def undo(txn_id: str):
    return engine.undo_transaction(txn_id)


@app.post("/api/reset", dependencies=[Depends(owner_only)])
def reset():
    engine.reset()
    return {"ok": True}


class Attempt(BaseModel):
    language: str | None = None
    noise: str | None = None
    scenario: str | None = None
    first_audio_s: float | None = None
    full_s: float | None = None
    outcome: str = "success"
    corrected: bool = False
    approval: bool = False
    unclear: bool = False
    needs_recovery: bool = False
    txn_id: str | None = None
    notes: str | None = None
    test_no: int | None = None
    result: Literal["OK", "WRONG", "NOT_RUN"] | None = None
    result_note: str | None = None
    tokens: str | None = None
    cost_inr: float | None = None
    readback_ok: bool | None = None


@app.post("/api/attempts", dependencies=[Depends(owner_only)])
def add_attempt(a: Attempt):
    return engine.record_attempt(**a.model_dump())


class AttemptEdit(BaseModel):
    result: Literal["OK", "WRONG", "NOT_RUN", ""] | None = None          # OK or WRONG: the person's check of the committed entry
    result_note: str | None = None
    scenario: str | None = None
    test_no: int | None = None


@app.patch("/api/attempts/{attempt_id}", dependencies=[Depends(owner_only)])
def edit_attempt(attempt_id: int, body: AttemptEdit):
    return engine.update_attempt(attempt_id, **body.model_dump())


@app.get("/api/attempts.csv", dependencies=[Depends(owner_only)])
def attempts_csv():
    rows = engine.snapshot()["attempts"]
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return PlainTextResponse(buf.getvalue(), media_type="text/csv")


# ---- Simulated scenarios: scripted tool calls through the real engine. No voice, no latency data. ----
def _run(scn):
    ctx = Session(simulated=True)
    out = []

    def call(name, args):
        r = dispatch(engine, name, args, ctx)
        out.append({"tool": name, "args": args, "result": r})
        return r

    def user_says(text):         # a later user turn: the backend's own transcript of what was said
        ctx.new_user_turn()
        ctx.last_user_transcript = text

    if scn == "correction":      # Hinglish: "do kilo cheeni... nahi, teen kilo", then "haan"
        r = call("stage_credit_sale", {"customer": "Sharma ji", "item": "cheeni", "quantity": 2})
        r = call("stage_credit_sale", {"customer": "Sharma ji", "item": "cheeni", "quantity": 3, "txn_id": r["txn_id"]})
        user_says("haan")
        call("confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]})
    elif scn == "over_limit":    # second customer exceeds limit; owner must approve in the dashboard
        r = call("stage_credit_sale", {"customer": "Rakesh", "item": "atta", "quantity": 40})
        user_says("haan")
        call("confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]})
    elif scn == "tamil":         # Tamil customer and item names; reminder is logged in Tamil
        r = call("stage_credit_sale", {"customer": "Murugan anna", "item": "arisi", "quantity": 5})
        user_says("aamam")
        call("confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]})
    elif scn == "unclear":       # ambiguous name: agent must ask, nothing is staged
        call("stage_credit_sale", {"customer": "Sharma", "item": "cheeni", "quantity": 1})
    elif scn == "payment":       # money in: Sharma ji pays part of the udhaar
        r = call("record_payment", {"customer": "Sharma ji", "amount": 500})
        user_says("haan ji")
        call("confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]})
    elif scn == "no_fake_yes":   # the model tries to confirm in the same turn, and with a sale sentence as the "yes"
        ctx.last_user_transcript = "Sharma ji ko do kilo cheeni udhaar"
        r = call("stage_credit_sale", {"customer": "Sharma ji", "item": "cheeni", "quantity": 2})
        call("confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]})          # refused: same turn
        user_says("Sharma ji ko do kilo cheeni udhaar")
        call("confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]})          # refused: not a yes
    elif scn == "commit_failure":   # a crash after the ledger write: nothing is saved, retry commits exactly once
        before = engine.find_customer("Rakesh")["customer"]["balance"]
        r = call("stage_credit_sale", {"customer": "Rakesh", "item": "arisi", "quantity": 1})
        user_says("haan")
        engine.fault = "after_ledger"
        try:
            call("confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]})      # fails and rolls back
        finally:
            engine.fault = None
        mid = engine.find_customer("Rakesh")["customer"]["balance"]
        out.append({"tool": "check", "args": {}, "result": {"balance_before": before, "balance_after_failure": mid,
                                                              "ledger_entries": engine.ledger_count(r["txn_id"])}})
        call("confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]})          # retry: same idempotent commit
        out.append({"tool": "check", "args": {}, "result": {
            "balance_after_retry": engine.find_customer("Rakesh")["customer"]["balance"],
            "ledger_entries": engine.ledger_count(r["txn_id"])}})
    else:
        return {"ok": False, "error": "unknown_scenario"}
    return {"ok": True, "simulated": True, "steps": out}


@app.post("/api/demo/{scenario}", dependencies=[Depends(demo_only)])
def demo(scenario: str):
    return _run(scenario)


@app.websocket("/ws/voice")
async def ws_voice(ws: WebSocket, lang: str = "mixed", noise: str = "quiet"):
    await ws.accept()
    from .live import live_available, run_bridge
    if not live_available():
        await ws.send_text('{"type":"error","text":"Gemini Live is not configured. Set GOOGLE_CLOUD_PROJECT."}')
        await ws.close()
        return
    try:
        await run_bridge(ws, engine, lang, noise)
    finally:
        try:
            await ws.close()
        except Exception:
            pass
