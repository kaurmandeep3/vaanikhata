"""Bridge between the browser (tap-to-talk audio) and the Gemini Live API on Vertex AI.

One Gemini session stays open across button presses. Everything the model can do goes through tools.dispatch, so the
backend still owns validation, confirmation and commit.

Env: GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION (default us-central1), GEMINI_LIVE_MODEL (default gemini-3.8-live),
     USD_INR (default 88).
Browser protocol: binary frames = 16 kHz mono PCM16 while the button is held; JSON text frames from the browser:
  {"type":"ptt_start"} / {"type":"ptt_end"} / {"type":"meta","noise":..,"scenario":..,"test_no":..} /
  {"type":"confirm_tap","txn_id":..,"version":..}.
Server sends binary 24 kHz PCM16 audio and JSON events (user_text, agent_text, tool, latency, turn_end, interrupted, info).

What is measured per attempt: first-audio latency, full time, tokens by type and the estimated cost in rupees, and
whether the agent's spoken read-back contained the amount the backend computed (read-back fidelity).
"""
import asyncio
import json
import os
import time
import traceback
from contextlib import AsyncExitStack

from google import genai
from google.genai import types

from .tools import FUNCTIONS, SYSTEM_INSTRUCTION, Session, dispatch, readback_check

MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.8-live")
USD_INR = float(os.environ.get("USD_INR", "88"))
# Vertex list prices, USD per million tokens (check the current pricing page before quoting cost in the deck)
PRICE_PER_M = {"in_audio": 3.0, "in_text": 0.75, "out_audio": 12.0, "out_text": 4.5}


def live_available():
    return bool(os.environ.get("GOOGLE_CLOUD_PROJECT"))


LANG_NOTE = {
    "hi": "SELECTED LANGUAGE: Hindi. This overrides the rule about replying in the language the user used last. "
          "Reply only in Hindi/Hinglish, including the read-back. Ask for confirmation with \"sahi hai?\".",
    "ta": "SELECTED LANGUAGE: Tamil. This overrides the rule about replying in the language the user used last: even if the "
          "user mixes Hindi or English words, reply ONLY in Tamil (Tamil script), including the read-back, the amount, "
          "the due date and every question. Only names stay as they are. Never use Hindi words such as ko, udhaar, "
          "rubai, sahi hai, haan, theek hai. Example read-back: \"முருகன், ஆட்டா ஒரு கிலோ, 42 ரூபாய் கடன், "
          "13 டிசம்பர் ஞாயிற்றுக்கிழமைக்குள் தரணும். சரியா?\" Say saved as \"பதிவு செய்தாச்சு\". "
          "For owner approval say the entry is over the limit and the owner must approve it on the dashboard, in Tamil."}

ASR_CODES = {"hi": ["hi-IN", "en-IN"], "ta": ["ta-IN", "en-IN"]}
ASR_VOCAB = ["Rakesh", "Sunita ji", "Sharma ji", "Murugan", "cheeni", "atta", "arisi", "dal", "paruppu", "tel",
             "udhaar", "kadan", "haan", "aamam"]


def _asr_config(language, hints):
    cfg = types.AudioTranscriptionConfig()
    if hints:                                    # tell the speech recogniser which language to expect (newer SDKs only)
        fields = types.AudioTranscriptionConfig.model_fields
        if "language_codes" in fields and language in ASR_CODES:
            cfg.language_codes = ASR_CODES[language]
        if "custom_vocabulary" in fields:
            cfg.custom_vocabulary = ASR_VOCAB
    return cfg


def _config(language="mixed", extras=True):
    """extras=True adds recogniser hints and sliding-window context compression (long shop sessions).
    If the service refuses them we reconnect with extras=False."""
    kw = {}
    if extras and hasattr(types, "ContextWindowCompressionConfig"):
        kw["context_window_compression"] = types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow())
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        system_instruction=SYSTEM_INSTRUCTION + "\n" + LANG_NOTE.get(language, ""),
        tools=[types.Tool(function_declarations=[types.FunctionDeclaration(**f) for f in FUNCTIONS])],
        input_audio_transcription=_asr_config(language, extras),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        **kw,
    )


# ---------- token and cost accounting ----------
def new_tokens():
    return {"in_audio": 0, "in_text": 0, "out_audio": 0, "out_text": 0, "total": 0}


def add_usage(tok, um):
    """Add one usage_metadata message to the running totals. Tokens are summed per message, which assumes each
    message reports its own turn; compare the sum with the Cloud Billing report before quoting it."""
    def kind(modality):
        return "audio" if "AUDIO" in str(modality).upper() else "text"
    for d in (getattr(um, "prompt_tokens_details", None) or []):
        tok["in_" + kind(d.modality)] += d.token_count or 0
    for d in (getattr(um, "response_tokens_details", None) or []):
        tok["out_" + kind(d.modality)] += d.token_count or 0
    tok["out_text"] += getattr(um, "thoughts_token_count", 0) or 0
    tok["total"] += getattr(um, "total_token_count", 0) or 0


def cost_inr(tok):
    if not any(tok[k] for k in PRICE_PER_M):
        return None
    usd = sum(tok[k] * PRICE_PER_M[k] for k in PRICE_PER_M) / 1_000_000
    return round(usd * USD_INR, 3)


async def run_bridge(ws, engine, language="mixed", noise="quiet"):
    client = genai.Client(vertexai=True, project=os.environ["GOOGLE_CLOUD_PROJECT"],
                          location=os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1"))
    ctx = Session(simulated=False)
    st = {"t_release": None, "t_first_release": None, "first_audio": [], "waiting_first_audio": False,
          "ptt": False, "noise": noise, "scenario": None, "test_no": None,
          "tok": new_tokens(), "expect": None, "agent_buf": "", "rb": []}
    loop = asyncio.get_running_loop()

    async with AsyncExitStack() as stack:
        try:
            session = await stack.enter_async_context(
                client.aio.live.connect(model=MODEL, config=_config(language, True)))
        except Exception:                        # hints or compression not accepted: connect without them
            traceback.print_exc()
            session = await stack.enter_async_context(
                client.aio.live.connect(model=MODEL, config=_config(language, False)))

        def on_state(txn_id, state):                      # owner decided in the dashboard
            msg = f"[system] Owner {'approved' if state == 'COMMITTED' else 'declined or timed out'} " \
                  f"transaction {txn_id}. State: {state}. Tell the user the result."
            asyncio.run_coroutine_threadsafe(session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part(text=msg)]), turn_complete=True), loop)
            asyncio.run_coroutine_threadsafe(ws.send_text(json.dumps({"type": "state", "txn_id": txn_id,
                                                                      "state": state})), loop)
            if state in ("COMMITTED", "CANCELLED"):
                finish(txn_id, state)

        engine.listeners.append(on_state)

        def finish(txn_id, state):
            print(f"[attempt] recording {state} {txn_id}", flush=True)
            full = (time.time() - st["t_first_release"]) if st["t_first_release"] else None
            fa = sorted(st["first_audio"])[len(st["first_audio"]) // 2] if st["first_audio"] else None
            tok = st["tok"]
            engine.record_attempt(
                language=language, noise=st["noise"], scenario=st["scenario"], test_no=st["test_no"],
                first_audio_s=fa, full_s=full, outcome="success" if state == "COMMITTED" else "cancelled",
                corrected=ctx.corrections > 0,
                approval=bool(engine.db.execute("SELECT 1 FROM approvals WHERE txn_id=?", (txn_id,)).fetchone()),
                unclear=ctx.reasks > 0, needs_recovery=False, txn_id=txn_id,
                tokens=json.dumps(tok), cost_inr=cost_inr(tok),
                readback_ok=(all(st["rb"]) if st["rb"] else None))
            st["t_first_release"], st["first_audio"] = None, []
            st["tok"], st["rb"] = new_tokens(), []
            ctx.corrections = ctx.reasks = 0

        async def from_browser():
            try:
                while True:
                    m = await ws.receive()
                    if m.get("type") == "websocket.disconnect":
                        return
                    if m.get("bytes"):
                        if not st["ptt"]:                     # mic audio only counts while the button is held
                            continue
                        await session.send_realtime_input(
                            audio=types.Blob(data=m["bytes"], mime_type="audio/pcm;rate=16000"))
                    elif m.get("text"):
                        ev = json.loads(m["text"])
                        kind = ev.get("type")
                        if kind == "meta":
                            st["noise"] = ev.get("noise") or st["noise"]
                            st["scenario"] = ev.get("scenario") or None
                            st["test_no"] = int(ev["test_no"]) if str(ev.get("test_no") or "").isdigit() else None
                        elif kind == "readback_shown":          # the card with the read-back is now on the screen
                            if ctx.staged.get(ev.get("txn_id"), {}).get("version") == ev.get("version"):
                                await asyncio.to_thread(engine.mark_readback, ev["txn_id"], ev["version"])
                        elif kind == "ptt_start":
                            st["ptt"] = True
                            ctx.new_user_turn()                # a new user turn: only now may a read-back be confirmed
                        elif kind == "ptt_end":
                            st["ptt"] = False
                            st["t_release"] = time.time()
                            st["t_first_release"] = st["t_first_release"] or st["t_release"]
                            st["waiting_first_audio"] = True
                            await session.send_realtime_input(audio_stream_end=True)
                        elif kind == "confirm_tap":            # on-screen Haan button
                            if ctx.staged.get(ev.get("txn_id"), {}).get("version") != ev.get("version"):
                                await ws.send_text(json.dumps({"type": "tool", "name": "confirm_tap", "result": {
                                    "ok": False, "error": "not_this_session"}}))      # only an entry this session staged
                                continue
                            res = await asyncio.to_thread(engine.confirm_tap, ev["txn_id"], ev["version"])
                            await ws.send_text(json.dumps({"type": "tool", "name": "confirm_tap", "result": res}))
                            if res.get("state") == "COMMITTED":
                                finish(ev["txn_id"], "COMMITTED")
                            await session.send_client_content(turns=types.Content(role="user", parts=[types.Part(
                                text=f"[system] User confirmed on screen. Result: {json.dumps(res)}. Tell the user.")]),
                                turn_complete=True)
            except Exception:
                traceback.print_exc()
                return

        async def from_model():
            while True:                                   # receive() ends after every turn; keep one session alive
                async for msg in session.receive():
                    if msg.usage_metadata:
                        add_usage(st["tok"], msg.usage_metadata)
                    if getattr(msg, "go_away", None):     # service is about to close the session: let the page reconnect
                        await ws.send_text(json.dumps({"type": "info", "text": "Session refreshing, press again"}))
                        return
                    sc = msg.server_content
                    if sc:
                        if sc.input_transcription and sc.input_transcription.text:
                            ctx.last_user_transcript += sc.input_transcription.text
                            await ws.send_text(json.dumps({"type": "user_text", "text": sc.input_transcription.text}))
                        if sc.output_transcription and sc.output_transcription.text:
                            st["agent_buf"] += sc.output_transcription.text
                            await ws.send_text(json.dumps({"type": "agent_text", "text": sc.output_transcription.text}))
                        if sc.turn_complete:
                            # Read-back fidelity: did the agent say the right amount? Only judged once the agent has
                            # actually spoken (a turn that ends with just a tool call has no speech yet), and only when
                            # the transcript has digits to compare. Amounts spoken in words are not judged.
                            if st["expect"] is not None and st["agent_buf"].strip():
                                v = readback_check(st["expect"], st["agent_buf"])
                                if v is not None:
                                    st["rb"].append(v)
                                st["expect"] = None
                            st["agent_buf"] = ""
                            await ws.send_text(json.dumps({"type": "turn_end"}))
                        if sc.interrupted:
                            await ws.send_text(json.dumps({"type": "interrupted"}))
                        if sc.model_turn:
                            for part in sc.model_turn.parts:
                                if part.inline_data and part.inline_data.data:
                                    if st["waiting_first_audio"] and st["t_release"]:
                                        lat = time.time() - st["t_release"]
                                        st["first_audio"].append(lat)
                                        st["waiting_first_audio"] = False
                                        await ws.send_text(json.dumps({"type": "latency", "first_audio_s": round(lat, 3)}))
                                    await ws.send_bytes(part.inline_data.data)
                    if msg.tool_call:
                        responses = []
                        for fc in msg.tool_call.function_calls:
                            res = await asyncio.to_thread(dispatch, engine, fc.name, dict(fc.args or {}), ctx)
                            await ws.send_text(json.dumps({"type": "tool", "name": fc.name,
                                                           "args": dict(fc.args or {}), "result": res}))
                            if fc.name in ("stage_credit_sale", "record_payment") and res.get("ok") \
                                    and res.get("state") == "VALIDATED":
                                st["expect"], st["agent_buf"] = res["amount"], ""   # speech after this tool result is the read-back
                            if fc.name == "confirm_transaction" and res.get("state") == "COMMITTED":
                                finish(fc.args.get("txn_id"), "COMMITTED")
                            responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=res))
                        await session.send_tool_response(function_responses=responses)

        tasks = [asyncio.create_task(from_browser()), asyncio.create_task(from_model())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            if on_state in engine.listeners:
                engine.listeners.remove(on_state)
