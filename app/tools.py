"""Tool layer between Gemini function calls and the engine.

The model can read, stage, ask for confirmation and undo. It cannot commit: the engine commits only after
a confirmation that the backend itself verified (affirmative user words against the current draft version).
"""
import re
import time

SYSTEM_INSTRUCTION = """You are VaaniKhata, a voice assistant for a small shop's udhaar (credit) ledger and stock.
The speaker is the shopkeeper or an assistant at a noisy counter. They speak Hindi, Tamil, Telugu, Kannada,
Marathi or English, often mixed in one sentence. Reply in the language they used last, in short spoken sentences.

Rules you must follow:
1. Never say an entry is saved until confirm_transaction returns state COMMITTED.
2. For every credit sale call stage_credit_sale. If the user corrects themselves ("nahi, teen kilo") call
   stage_credit_sale again with the same txn_id and the corrected values.
3. After staging, read the entry back in the user's own language: customer, item, quantity, amount, and the due
   date exactly as the tool's read-back text gives it. Never invent or change a due date. Ask "sahi hai?" and stop.
   At this point the entry is NOT saved; do not say "saved", "done" or "entry ho gayi" until rule 1 is met.
4. Only when the user then clearly says yes, call confirm_transaction with the txn_id and the version you read back.
4b. Item names are spelled many ways: chini, cheeni, shakkar, sugar, शुगर, चीनी all mean cheeni (sugar). If an item or
   customer is not found, call check_stock or find_customer yourself with another spelling. Never ask the user to
   look something up; ask only a short question if still unsure.
4d. The read-back text from the tool is in English. Say it aloud in the user's language with the same customer, item,
   quantity, amount and due date. Do not change any number or name.
4e. If one sale names two different items ("atta arisi") or two customers, do not pick one: ask which one they mean.
4f. After a sale is COMMITTED and more sales from the user's earlier request are waiting, do not ask "next one?".
   Immediately call stage_credit_sale for the next sale so its read-back appears, then read it back.
4g. If stage_credit_sale returns requires_approval true, you MUST say aloud, right after the read-back and before asking
   for confirmation, that this is over the credit limit or a large amount and the owner has to approve it on the
   dashboard after the user confirms. Say it in the user's language.
4c. If the user gives several sales in one breath, handle only the first one now, say you will do the next after it
   is confirmed, and ask for the rest afterwards. One sale at a time.
4h. If confirm_transaction returns not_confirmed, the backend did not hear a clear yes. Never call it a technical
   problem. Ask once for a plain "haan" (or to tap Haan), and do not stage the entry again.
4i. If a sale or payment is blocked as a possible duplicate, ask exactly one clear question: "Record it again? Haan = record again,
   Nahi = do not record" (in the user's language). If the user says it was a mistake (galti, ghalat, mistake, nahi, mat, cancel,
   வேண்டாம்) do NOT record it: say nothing was saved. Only call stage again with allow_duplicate=true after a clear "record again".
5. If a tool returns an error, ambiguity or blocked_reason, tell the user plainly and ask one short question.
   If the audio is unclear or a name, item or number is uncertain, ask again. Never guess a number.
6. If the state is PENDING_APPROVAL tell the user the owner must approve and that you will tell them the result.
7. One tool call per step. Use values exactly as the user said them; the backend validates everything.
8. To undo, call list_recent_transactions, confirm which one with the user, then undo_transaction with its txn_id.
8b. If the customer bought AND paid in the same breath ("Rakesh bought 2 kg sugar and paid", "cash mein diya",
   "paisa de diya", "UPI kar diya"), call stage_credit_sale with paid_now=true. Then it is not udhaar: say the entry is
   paid, never say udhaar or a due date. If the user says nothing about paying, leave paid_now false (udhaar).
   Paying an old balance ("Sharma ji ne 500 diye", nothing bought) is record_payment, not this.
9. Payments received ("Sharma ji ne 500 diye"): call record_payment, read it back (customer, amount, balance after), and
   confirm exactly like a sale. Never say it is saved before confirm_transaction returns COMMITTED.
10. confirm_transaction works only after you have read the entry back AND the user has answered in a NEW turn.
   Never call it in the same turn as stage_credit_sale or record_payment.
11. Do not send messages to customers. Reminders are logged by the backend."""

FUNCTIONS = [
    {"name": "find_customer", "description": "Look up a customer by name and return limit and balance.",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "check_stock", "description": "Check stock and price of an item.",
     "parameters": {"type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"]}},
    {"name": "check_credit_limit", "description": "Check whether an amount keeps a customer within credit limit.",
     "parameters": {"type": "object", "properties": {"customer": {"type": "string"}, "amount": {"type": "number"}},
                    "required": ["customer", "amount"]}},
    {"name": "stage_credit_sale",
     "description": "Create or update a draft credit sale. Pass txn_id to correct an existing draft. "
                    "Returns the read-back text, version and any exceptions. Nothing is saved yet.",
     "parameters": {"type": "object", "properties": {
         "customer": {"type": "string"}, "item": {"type": "string"},
         "quantity": {"type": "number", "description": "quantity in the item's unit"},
         "due_date": {"type": "string", "description": "ISO date YYYY-MM-DD if the user gave one"},
         "txn_id": {"type": "string", "description": "existing draft to correct"},
         "allow_duplicate": {"type": "boolean", "description": "true only if the user clearly said to record it AGAIN. Never true if they said it was a mistake, wrong, or no."},
         "paid_now": {"type": "boolean", "description": "true if the customer paid at the time of buying (cash, UPI, "
                      "'paid', 'paisa de diya', 'kuduthaar'). The sale is then not udhaar and the balance is unchanged."}},
         "required": ["customer", "item", "quantity"]}},
    {"name": "record_payment",
     "description": "Create or update a draft payment received from a customer. Nothing is saved until "
                    "confirm_transaction. Pass txn_id to correct an existing draft.",
     "parameters": {"type": "object", "properties": {
         "customer": {"type": "string"}, "amount": {"type": "number", "description": "rupees received"},
         "txn_id": {"type": "string", "description": "existing draft to correct"}},
         "required": ["customer", "amount"]}},
    {"name": "confirm_transaction",
     "description": "Call after the user said yes to the read-back. The backend verifies the confirmation.",
     "parameters": {"type": "object", "properties": {"txn_id": {"type": "string"}, "version": {"type": "integer"}},
                    "required": ["txn_id", "version"]}},
    {"name": "list_recent_transactions", "description": "List recent transactions with their IDs.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "undo_transaction", "description": "Reverse one committed transaction by its txn_id.",
     "parameters": {"type": "object", "properties": {"txn_id": {"type": "string"}}, "required": ["txn_id"]}},
]


class Session:
    """Per-conversation context held by the backend (never trusted from the model)."""

    def __init__(self, simulated=False):
        self.last_user_transcript = ""
        self.simulated = int(simulated)
        self.txn_ids = []
        self.reasks = 0
        self.corrections = 0
        self.press_seq = 0          # incremented by the bridge each time the user starts speaking
        self.staged = {}            # txn_id -> {"version", "press"}: when each read-back was produced

    def new_user_turn(self):
        self.press_seq += 1
        self.last_user_transcript = ""


def _note_staged(ctx, res, edited):
    if res.get("ok"):
        if edited:
            ctx.corrections += 1
        elif res["txn_id"] not in ctx.txn_ids:
            ctx.txn_ids.append(res["txn_id"])
        if res.get("state") == "VALIDATED":
            ctx.staged[res["txn_id"]] = {"version": res["version"], "press": ctx.press_seq}
        else:
            ctx.staged.pop(res["txn_id"], None)
    else:
        ctx.reasks += 1


def readback_matches(amount, spoken_text):
    """True if the rupee amount the backend computed appears as a number in what the agent said."""
    nums = re.findall(r"\d+(?:\.\d+)?", (spoken_text or "").replace(",", ""))
    return any(abs(float(x) - float(amount)) < 0.005 for x in nums)


def readback_check(amount, spoken_text):
    """True/False when the agent's transcript contains digits to compare; None when it spoke the amount in words
    (or said nothing), because the check cannot tell a wrong amount from a spelled-out right one."""
    nums = re.findall(r"\d+(?:\.\d+)?", (spoken_text or "").replace(",", ""))
    if not nums:
        return None
    return any(abs(float(x) - float(amount)) < 0.005 for x in nums)


def _await_transcript(ctx, first_wait=2.5, more_wait=1.0, step=0.05):
    from .engine import is_affirmative
    waited = 0.0
    while not ctx.last_user_transcript and waited < first_wait:
        time.sleep(step)
        waited += step
    waited = 0.0
    while ctx.last_user_transcript and not is_affirmative(ctx.last_user_transcript) and waited < more_wait:
        time.sleep(step)
        waited += step
    return ctx.last_user_transcript


_DUP_NO = {"galti", "ghalat", "mistake", "wrong", "nahi", "nahin", "nhi", "mat", "cancel", "no", "dont", "don't", "not",
           "गलती", "गलत", "नहीं", "मत", "रद्द", "தவறு", "வேண்டாம்", "இல்லை", "வேணாம்"}
_DUP_YES = {"haan", "han", "ha", "yes", "yeah", "ok", "okay", "dobara", "dubara", "again", "phir", "second", "dusri",
            "हाँ", "हां", "दोबारा", "फिर", "दूसरी", "ஆமா", "ஆமாம்", "மறுபடியும்", "மீண்டும்"}


def duplicate_override_ok(text):
    """A duplicate may be re-staged only when the user's own words say 'record it again' and nothing says it was a
    mistake or a no. The model's allow_duplicate flag alone is never enough: a plain new sale sentence is not a yes."""
    toks = set(re.findall(r"[a-z\u0900-\u097f\u0b80-\u0bff']+", (text or "").lower()))
    if toks & _DUP_NO:
        return False
    return bool(toks & _DUP_YES)


def dispatch(engine, name, args, ctx, idempotency_key=None):
    sim = ctx.simulated
    if name == "find_customer":
        return engine.find_customer(args.get("query"))
    if name == "check_stock":
        return engine.check_stock(args.get("item"))
    if name == "check_credit_limit":
        return engine.check_credit_limit(args.get("customer"), args.get("amount"))
    if name == "stage_credit_sale":
        allow_dup = bool(args.get("allow_duplicate"))
        if allow_dup and not duplicate_override_ok(_await_transcript(ctx)):
            allow_dup = False   # user did not clearly say "record again" (or said it was a mistake)
        res = engine.stage_credit_sale(args.get("customer"), args.get("item"), args.get("quantity"),
                                       args.get("due_date"), args.get("txn_id"),
                                       allow_dup, sim, bool(args.get("paid_now")))
        _note_staged(ctx, res, bool(args.get("txn_id")))
        return res
    if name == "record_payment":
        res = engine.stage_payment(args.get("customer"), args.get("amount"), args.get("txn_id"), sim)
        _note_staged(ctx, res, bool(args.get("txn_id")))
        return res
    if name == "confirm_transaction":
        txn_id = args.get("txn_id")
        # A confirmation counts only if (1) this entry was read back, (2) the user then spoke in a LATER turn, and
        # (3) the backend's own transcript of that turn is a short yes. The model cannot supply or fake any of them.
        st = ctx.staged.get(txn_id)
        if not st:
            return {"ok": False, "error": "not_read_back", "note": "Stage the entry and read it back first."}
        if ctx.press_seq <= st["press"]:
            return {"ok": False, "error": "wait_for_user",
                    "note": "The user has not answered the read-back yet. Ask, then wait for their reply."}
        # The transcript of the user's speech can arrive after the model has already called this tool. Wait briefly for it
        # (up to 2.5 s if nothing yet, up to 1 s more if what we have is not yet a clear yes) instead of failing.
        utterance = _await_transcript(ctx)
        if not utterance:
            return {"ok": False, "error": "no_user_confirmation_heard",
                    "note": "No speech was transcribed. Ask the user once to say 'haan' or tap Haan."}
        key = idempotency_key or f"{txn_id}:{args.get('version')}"
        return engine.confirm(txn_id, args.get("version", -1), utterance, key, "voice")
    if name == "list_recent_transactions":
        return engine.list_recent_transactions()
    if name == "undo_transaction":
        return engine.undo_transaction(args.get("txn_id"))
    return {"ok": False, "error": "unknown_tool"}
