# VaaniKhata prototype (Tech Titans)

Voice-first ledger and stock agent for kirana shops. The backend, not the model, owns validation, confirmation,
approval and commit.

![tests](https://github.com/kaurmandeep3/vaanikhata/actions/workflows/tests.yml/badge.svg) MIT licensed (see LICENSE).

## Run locally
    python3 -m venv .venv && source .venv/bin/activate
    pip install -r requirements.txt
    python -m pytest -q                       # 77 tests, no network needed
    export VAANIKHATA_OWNER_PIN=<choose a PIN>   # no built-in default. If unset, a random PIN is printed in the terminal.
                                             # VAANIKHATA_LOCAL_DEMO=1 explicitly allows 1234 on your own machine only.
    python -m uvicorn app.main:app --port 8000   # run from this folder; data is kept in ./vaanikhata.db
Open http://localhost:8000/ (shop screen) and http://localhost:8000/dashboard (owner).

## Live voice with Gemini Live
    export GOOGLE_CLOUD_PROJECT=<project>  GOOGLE_CLOUD_LOCATION=us-central1  GEMINI_LIVE_MODEL=gemini-3.8-live
    gcloud auth application-default login
Hold the button to speak, release, listen to the read-back, hold again and say "haan" (or tap Haan).
Wear headphones. Say ONE sale per press. Choose Language before you start (changing it reconnects).

## What the backend enforces
- State machine: DRAFT -> VALIDATED -> CONFIRMED -> COMMITTED (owner approval between when over limit or > Rs 2,500);
  edit -> DRAFT; decline/timeout -> CANCELLED; undo -> REVERSED (a reversing ledger entry, nothing is deleted).
- A confirmation counts only if (1) that entry was read back, (2) the user then spoke in a LATER turn, and (3) the
  backend's own transcript of that turn is a short yes (4 words or fewer, every word a yes-word or polite filler, no
  negation). A new sale sentence, or the model confirming in the same turn, is refused. See the "Fake yes blocked" demo.
- Atomic, idempotent commit (ledger + balance + stock + state in one SQL transaction); stale read-back versions are
  rejected; the "Failure + retry" demo shows a crash after the ledger write rolling back, then committing once.
- Paid sales ("bought and paid"): paid_now sale, stock reduced, balance unchanged, no reminder, no approval.
- Payments received (record_payment): same states, cannot exceed what the customer owes, reversible.
- Owner PIN (type it in the box on the dashboard) on Approve / Undo / Reset and on saving test results; 5 wrong PINs from one address lock it out for a minute. On-screen Haan is accepted only after the shop screen reports that it displayed that entry's read-back, at the same version (staging alone does not open it). Shop-side actions (speaking, tapping Haan) need no PIN. There is no other login.
- Mic audio is dropped server-side unless the button is held.

## Measured per attempt (dashboard + /api/attempts.csv)
first-audio latency (button release to first model audio), full time (first release to COMMITTED, includes the human's
pauses and taps), outcome, exception flags, tokens by type and estimated cost in rupees, read-back fidelity (did the
agent say the backend's amount aloud; digits only, so an amount spoken in words counts as a miss), plus the human
ground truth: set Scenario and Test # on the shop screen before each attempt, and mark Result OK / WRONG on the
dashboard afterwards. "Verified accuracy" = OK / (OK + WRONG). "Success" alone only means something was committed.
Cost: tokens are summed per server message and priced at Vertex list prices (edit PRICE_PER_M in app/live.py, USD_INR
env var). Compare the total with the Cloud Billing report before quoting it.

## Files
app/engine.py  state machine, rules, payments, atomic commit, approvals, undo, reminders log, metrics, migration
app/tools.py   system prompt, tool declarations, dispatcher with the confirmation gate, read-back check
app/live.py    browser <-> Gemini Live bridge: latency, tokens, cost, fidelity, compression, language hints
app/main.py    FastAPI routes, owner PIN, simulated scenarios
static/        shop.html, dashboard.html, common.css
tests/         engine, API, security/payments, and the live bridge against a scripted fake Gemini session

## Known gaps (state these plainly)
- The dashboard data (/api/state, CSV) needs the owner PIN, but the PIN is one shared secret, not user accounts.
- Simulated demo buttons (/api/demo/*) and the plain-HTTP confirm fallback are OFF by default (404). Set VAANIKHATA_ENABLE_DEMO=1 to use them locally; they then need the owner PIN (a box appears in the demo card). Do not enable them on a public deployment: they change the real database. The real on-screen Haan runs over the voice socket and only works for an entry that same session staged.
- The PIN lockout is in memory (resets on restart, not shared across instances): fine for one demo instance, use a shared limiter in production.
- Voice confirmation waits up to ~3.5 s for the speech transcript. If it is still missing the agent asks for a plain haan or a tap; there is no explicit end-of-transcript signal from the service to wait on.
- Read-back fidelity compares digits only; amounts spoken in words are reported as not judged (no Hindi/Tamil number-word parser).
- SQLite stands in for Firestore; money is stored as rupees rounded to 2 decimals on every write (use integer paise in
  production).
- Reminders are logged only, nothing is sent. Owner approval is the dashboard, not WhatsApp. request_owner_approval is
  triggered by the backend after confirmation, not called by the model.
- Speaker verification is not implemented (the layered approach in the deck is a plan): anyone who can reach the shop
  screen can speak. The PIN protects owner actions only.
- Tap-to-talk (not hands-free); barge-in works by pressing the button, which stops the agent's audio.
- Long sessions: sliding-window context compression is requested; if the service closes the session the page
  reconnects on the next press and the agent must restage the open entry.
- Tamil/Hindi wording of read-backs is produced by the model from the English template and checked only for the
  amount; have a native speaker review sample outputs.

## Deploy a public demo link (Google Cloud Run)
    gcloud config set project <project>
    gcloud services enable run.googleapis.com cloudbuild.googleapis.com aiplatform.googleapis.com
    gcloud run deploy vaanikhata --source . --region us-central1 --allow-unauthenticated \
      --max-instances 1 --timeout 3600 \
      --set-env-vars GOOGLE_CLOUD_PROJECT=<project>,GOOGLE_CLOUD_LOCATION=us-central1,GEMINI_LIVE_MODEL=gemini-3.8-live,VAANIKHATA_OWNER_PIN=<your PIN>
The service account Cloud Run uses needs the "Vertex AI User" role (roles/aiplatform.user). The URL is HTTPS, which the
browser needs for the microphone. Use one instance (--max-instances 1): sessions and the PIN lockout are in memory, and
the SQLite demo data is a local file that resets when the instance restarts. Use only fake demo data.
