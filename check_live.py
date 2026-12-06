"""Quick check that your project can open a Gemini Live session. Run: python check_live.py
Needs: GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION (optional), GEMINI_LIVE_MODEL (optional)."""
import asyncio
import os
import sys

from google import genai
from google.genai import types

MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.8-live")
PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT")
LOCATION = os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1")


async def main():
    if not PROJECT:
        sys.exit("Set GOOGLE_CLOUD_PROJECT first.")
    client = genai.Client(vertexai=True, project=PROJECT, location=LOCATION)
    print(f"Connecting: project={PROJECT} location={LOCATION} model={MODEL}")
    cfg = types.LiveConnectConfig(response_modalities=[types.Modality.AUDIO],
                                  output_audio_transcription=types.AudioTranscriptionConfig())
    async with client.aio.live.connect(model=MODEL, config=cfg) as session:
        await session.send_client_content(
            turns=types.Content(role="user", parts=[types.Part(text="Say hello in Hindi in one short sentence.")]),
            turn_complete=True)
        audio, text = 0, ""
        async for msg in session.receive():
            sc = msg.server_content
            if sc and sc.model_turn:
                audio += sum(len(p.inline_data.data) for p in sc.model_turn.parts if p.inline_data)
            if sc and sc.output_transcription and sc.output_transcription.text:
                text += sc.output_transcription.text
            if sc and sc.turn_complete:
                break
    print(f"OK: received {audio} bytes of audio. Transcript: {text!r}")


asyncio.run(main())
