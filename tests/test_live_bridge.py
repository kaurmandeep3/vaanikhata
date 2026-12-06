"""The live bridge against a scripted fake Gemini session (no network): press gating, tool dispatch, attempt logging,
read-back fidelity and token cost are all exercised exactly as a real session would drive them."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import pytest

from app import live
from app.engine import Engine


def msg(**kw):
    base = dict(usage_metadata=None, server_content=None, tool_call=None, go_away=None)
    base.update(kw)
    return NS(**base)


def sc(**kw):
    base = dict(input_transcription=None, output_transcription=None, turn_complete=False, interrupted=False,
                model_turn=None)
    base.update(kw)
    return NS(**base)


class FakeSession:
    """Plays a script: each user press (audio_stream_end) or tool response releases the next group of messages."""

    def __init__(self, script):
        self.script, self.q, self.step = script, asyncio.Queue(), 0

    def _release(self):
        if self.step < len(self.script):
            for m in self.script[self.step]:
                self.q.put_nowait(m)
            self.step += 1

    async def send_realtime_input(self, audio=None, audio_stream_end=False):
        if audio_stream_end:
            self._release()

    async def send_tool_response(self, function_responses):
        self.last_tool_response = function_responses
        self._release()

    async def send_client_content(self, **kw):
        pass

    async def receive(self):
        while True:
            m = await self.q.get()
            yield m
            if m.server_content is not None and m.server_content.turn_complete:
                return


class FakeWS:
    def __init__(self, inbox):
        self.inbox, self.out = asyncio.Queue(), []
        for m in inbox:
            self.inbox.put_nowait(m)

    async def receive(self):
        while True:
            m = await self.inbox.get()
            if "wait" in m:                      # a real user pauses between presses; let the model answer first
                await asyncio.sleep(m["wait"])
                continue
            return m

    async def send_text(self, t):
        self.out.append(json.loads(t))

    async def send_bytes(self, b):
        self.out.append({"type": "audio"})


def tool_call(name, args, id_="1"):
    return msg(tool_call=NS(function_calls=[NS(name=name, args=args, id=id_)]))


def usage():
    return NS(prompt_tokens_details=[NS(modality="AUDIO", token_count=500), NS(modality="TEXT", token_count=1500)],
              response_tokens_details=[NS(modality="AUDIO", token_count=100), NS(modality="TEXT", token_count=40)],
              thoughts_token_count=0, total_token_count=2140)


def run(monkeypatch, engine, script, browser):
    session = FakeSession(script)

    @asynccontextmanager
    async def connect(**kw):
        yield session

    fake_client = NS(aio=NS(live=NS(connect=connect)))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "x")
    monkeypatch.setattr(live.genai, "Client", lambda **kw: fake_client)
    ws = FakeWS(browser)

    async def go():
        t = asyncio.create_task(live.run_bridge(ws, engine, "hi", "quiet"))
        await asyncio.sleep(0.6)
        ws.inbox.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(t, 3)

    asyncio.run(go())
    return ws


def press(meta=None):
    out = [{"text": json.dumps({"type": "meta", "noise": "market", "scenario": "Noisy", "test_no": "7"})}] if meta else []
    return out + [{"text": json.dumps({"type": "ptt_start"})}, {"bytes": b"\x00\x01" * 50},
                  {"text": json.dumps({"type": "ptt_end"})}]


def audio_part():
    return NS(inline_data=NS(data=b"\x01\x02"))


def test_two_press_sale_is_logged_with_metadata_and_fidelity(monkeypatch):
    e = Engine()
    script = [
        # press 1: user speaks the sale; model stages it
        [msg(server_content=sc(input_transcription=NS(text="Rakesh ko ek kilo cheeni udhaar"))),
         tool_call("stage_credit_sale", {"customer": "Rakesh", "item": "cheeni", "quantity": 1})],
        # after the tool result: the model speaks the read-back
        [msg(server_content=sc(output_transcription=NS(text="Rakesh, cheeni 1 kg, ₹45 udhaar. Sahi hai?"),
                               model_turn=NS(parts=[audio_part()]))),
         msg(usage_metadata=usage(), server_content=sc(turn_complete=True))],
        # press 2: the user says haan; the model confirms
        [msg(server_content=sc(input_transcription=NS(text="haan"))), tool_call("confirm_transaction", {"txn_id": "?", "version": 1}, "2")],
        [msg(server_content=sc(output_transcription=NS(text="Ho gaya."), model_turn=NS(parts=[audio_part()]))),
         msg(usage_metadata=usage(), server_content=sc(turn_complete=True))],
    ]
    # the confirm call needs the real txn id: patch dispatch to inject it
    real_dispatch = live.dispatch
    state = {}

    def dispatch(engine, name, args, ctx):
        r = real_dispatch(engine, name, {**args, "txn_id": state["id"]} if name == "confirm_transaction" else args, ctx)
        if name == "stage_credit_sale":
            state["id"] = r["txn_id"]
        return r

    monkeypatch.setattr(live, "dispatch", dispatch)
    ws = run(monkeypatch, e, script, press(meta=True) + [{"wait": 0.3}] + press())
    a = e.snapshot()["attempts"]
    assert len(a) == 1, ws.out
    a = a[0]
    assert a["outcome"] == "success" and a["scenario"] == "Noisy" and a["test_no"] == 7 and a["noise"] == "market"
    assert a["readback_ok"] == 1 and a["first_audio_s"] is not None and a["cost_inr"] > 0
    assert e.find_customer("Rakesh")["customer"]["balance"] == 545
    kinds = [m["type"] for m in ws.out]
    assert "latency" in kinds and kinds.count("turn_end") == 2


def test_confirm_in_same_press_is_refused_and_nothing_saved(monkeypatch):
    e = Engine()
    seen = {}
    real = live.dispatch

    def dispatch(engine, name, args, ctx):
        r = real(engine, name, args, ctx)
        if name == "stage_credit_sale":
            seen["id"] = r["txn_id"]
        if name == "confirm_transaction":
            seen["confirm"] = r
        return r

    monkeypatch.setattr(live, "dispatch", dispatch)
    script = [
        [msg(server_content=sc(input_transcription=NS(text="Rakesh ko ek kilo cheeni udhaar"))),
         tool_call("stage_credit_sale", {"customer": "Rakesh", "item": "cheeni", "quantity": 1})],
        [tool_call("confirm_transaction", {"txn_id": "x", "version": 1}, "2")],      # model tries to confirm at once
        [msg(server_content=sc(turn_complete=True))],
    ]
    monkeypatch.setattr(live, "dispatch", lambda eng, n, a, c: dispatch(eng, n, {**a, "txn_id": seen.get("id", "x")}
                                                                       if n == "confirm_transaction" else a, c))
    run(monkeypatch, e, script, press())
    assert seen["confirm"]["error"] == "wait_for_user"
    assert e.find_customer("Rakesh")["customer"]["balance"] == 500 and e.snapshot()["attempts"] == []


def test_audio_is_ignored_when_button_not_held(monkeypatch):
    e = Engine()
    sent = []

    class Spy(FakeSession):
        async def send_realtime_input(self, audio=None, audio_stream_end=False):
            if audio is not None:
                sent.append(audio)

    @asynccontextmanager
    async def connect(**kw):
        yield Spy([])

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "x")
    monkeypatch.setattr(live.genai, "Client", lambda **kw: NS(aio=NS(live=NS(connect=connect))))
    ws = FakeWS([{"bytes": b"\x00" * 100}, {"text": json.dumps({"type": "ptt_start"})}, {"bytes": b"\x00" * 100},
                 {"text": json.dumps({"type": "ptt_end"})}, {"bytes": b"\x00" * 100}])

    async def go():
        t = asyncio.create_task(live.run_bridge(ws, e, "hi", "quiet"))
        await asyncio.sleep(0.4)
        ws.inbox.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(t, 3)

    asyncio.run(go())
    assert len(sent) == 1                       # only the frame sent while the button was held


def test_config_builds_with_hints_and_without():
    c = live._config("ta", True)
    assert c.input_audio_transcription is not None
    assert live._config("ta", False).context_window_compression is None
    assert "SELECTED LANGUAGE: Tamil" in live._config("ta").system_instruction
