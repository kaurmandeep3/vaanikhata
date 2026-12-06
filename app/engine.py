"""Transaction engine for VaaniKhata.

The backend, not the model, owns validation, authorization and commit.

State machine (credit sale):
  DRAFT -> VALIDATED -> (user confirms) -> CONFIRMED -> COMMITTED
  VALIDATED -> (user confirms, rule hit) -> PENDING_APPROVAL -> APPROVED -> COMMITTED
  Any edit returns to DRAFT. Decline or timeout -> CANCELLED. Undo -> REVERSED.

Payments received (record_payment) use the same states: DRAFT/VALIDATED -> CONFIRMED -> COMMITTED, undo -> REVERSED.

Storage is SQLite for the local prototype. The same interface maps to Firestore
transactions in production; the atomic commit below is one SQL transaction.
"""
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone

SHOP_ID = "shop-1"
SHOP_NAME = "Lakshmi Kirana"
MAX_QTY = 100
MAX_PAYMENT = 100000
APPROVAL_AMOUNT = 2500        # amounts above this need owner approval
DUPLICATE_WINDOW_S = 120
APPROVAL_TTL_S = 300
EDITABLE = ("DRAFT", "VALIDATED", "CONFIRMED", "PENDING_APPROVAL")

AFFIRM = {"haan", "han", "ha", "haa", "sahi", "theek", "thik", "ok", "okay", "yes", "yeah", "yep", "correct", "right",
          "confirm", "aamam", "aama", "aam", "seri", "sari", "sariya", "हाँ", "हां", "हा", "सही", "ठीक", "होय", "हो",
          "ஆமாம்", "ஆமா", "ஆம்", "ஆமாங்க", "சரிங்க", "சரி", "சரியா", "అవును", "సరే", "ಹೌದು", "ಸರಿ"}
# words that may sit beside a yes ("haan ji, sahi hai"). A confirmation is accepted only if EVERY word is in
# AFFIRM or FILLER, so a sentence that merely contains "ji" or "ok" (a new sale, a question) never counts as yes.
FILLER = {"ji", "jee", "hai", "hain", "bilkul", "please", "pls", "kar", "karo", "kardo", "do", "dijiye", "kijiye",
          "bhai", "sir", "boss", "that", "is", "it", "its", "thats", "all", "जी", "है", "बिलकुल", "कर", "करो", "दो",
          "दीजिए", "இருக்கு", "சார்", "बिल्कुल", "हम्म", "तो", "தான்", "ங்க", "உம்", "hmm", "hm", "ji", "सर"}
NEGATE = {"nahi", "nahin", "no", "nope", "illai", "illa", "vendam", "mat", "ruko", "wait", "cancel", "galat", "stop",
          "wrong", "नहीं", "नही", "ग़लत", "गलत", "रुको", "இல்லை", "వద్దు", "కాదు", "ಇಲ್ಲ", "ಬೇಡ", "வேண்டாம்"}
MAX_YES_WORDS = 4

SEED_CUSTOMERS = [
    ("c1", "Sharma ji", '["sharma ji","sharmaji"]', 2000, 850, "hi"),
    ("c2", "Rakesh", '["rakesh","rakesh bhai"]', 2000, 500, "hi"),
    ("c3", "Murugan", '["murugan","murugan anna"]', 3000, 1200, "ta"),
    ("c4", "Sunita Sharma", '["sunita sharma","sunita"]', 1500, 0, "hi"),
]
SEED_ITEMS = [
    ("cheeni", "cheeni (sugar)", '["cheeni","sugar","sakkarai","chini","shakkar","cheni","चीनी","शुगर","शक्कर","சர்க்கரை"]', "kg", 45, 40),
    ("atta", "atta", '["atta","aata","aatta","wheat flour","maavu","gehu","आटा","गेहूं","மாவு"]', "kg", 42, 120),
    ("arisi", "arisi (rice)", '["arisi","arsi","rice","chawal","chaawal","चावल","அரிசி"]', "kg", 60, 80),
    ("dal", "toor dal", '["dal","daal","toor dal","paruppu","arhar","दाल","பருப்பு"]', "kg", 140, 30),
    ("tel", "sunflower oil", '["tel","oil","ennai","sunflower oil","तेल","எண்ணெய்"]', "L", 150, 25),
]

SCHEMA = """
CREATE TABLE customers(id TEXT PRIMARY KEY, name TEXT, aliases TEXT, credit_limit REAL, balance REAL, lang TEXT);
CREATE TABLE items(id TEXT PRIMARY KEY, name TEXT, aliases TEXT, unit TEXT, price REAL, stock REAL);
CREATE TABLE transactions(
  id TEXT PRIMARY KEY, shop_id TEXT, customer_id TEXT, item_id TEXT, qty REAL, amount REAL,
  due_date TEXT, due_suggested INTEGER, state TEXT, flags TEXT, requires_approval INTEGER,
  version INTEGER, simulated INTEGER DEFAULT 0, created_at REAL, updated_at REAL, committed_at REAL,
  kind TEXT DEFAULT 'SALE');
CREATE TABLE ledger(id INTEGER PRIMARY KEY AUTOINCREMENT, txn_id TEXT UNIQUE, reverses_txn_id TEXT UNIQUE,
  customer_id TEXT, delta REAL, ts REAL);
CREATE TABLE approvals(txn_id TEXT PRIMARY KEY, status TEXT, requested_at REAL, decided_at REAL, decided_by TEXT);
CREATE TABLE reminders(txn_id TEXT PRIMARY KEY, customer_id TEXT, due_date TEXT, message TEXT, status TEXT, ts REAL);
CREATE TABLE idempotency(key TEXT PRIMARY KEY, result TEXT);
CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, txn_id TEXT, actor TEXT, type TEXT, detail TEXT, simulated INTEGER DEFAULT 0);
CREATE TABLE attempts(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, language TEXT, noise TEXT, scenario TEXT,
  first_audio_s REAL, full_s REAL, outcome TEXT, corrected INTEGER, approval INTEGER, unclear INTEGER,
  needs_recovery INTEGER, txn_id TEXT, notes TEXT, test_no INTEGER, result TEXT, result_note TEXT,
  tokens TEXT, cost_inr REAL, readback_ok INTEGER);
"""


def _norm(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def is_affirmative(utterance):
    """True only for a short utterance made entirely of yes-words and polite filler, with no negation."""
    # The Hindi full stop (danda) sits inside the Devanagari block, so "हाँ।" would otherwise be one unknown word.
    text = re.sub(r"[।॥|]", " ", _norm(utterance))
    toks = re.findall(r"[a-zऀ-ॿఀ-౿ಀ-೿஀-௿']+", text)
    if not toks or len(toks) > MAX_YES_WORDS:
        return False
    if any(t in NEGATE for t in toks):
        return False
    if not all(t in AFFIRM or t in FILLER for t in toks):
        return False
    return any(t in AFFIRM for t in toks)


def percentile(values, p):
    if not values:
        return None
    v = sorted(values)
    k = max(0, math.ceil(p / 100 * len(v)) - 1)
    return v[k]


def _short_block(msg):
    """The dashboard timeline gets a short human reason; the long instruction to the agent stays in blocked_reason."""
    if msg.startswith("Same entry"):
        return "Possible duplicate of a recent entry; user asked whether to record it again"
    if msg.startswith("This same payment"):
        return "Possible duplicate payment; not saved again"
    return msg


def today_ist():
    """Shop's calendar day (India), not the server's UTC day."""
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()


class Engine:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.readback_issued = {}      # txn_id -> version whose read-back the screen reported as displayed
        self.listeners = []
        self.fault = None            # test hook: raise inside commit after the ledger write
        has = self.db.execute("SELECT name FROM sqlite_master WHERE name='customers'").fetchone()
        if not has:                  # keep existing data when a file database is reused across restarts
            self.reset()
        else:
            self._migrate()

    MIGRATIONS = {
        "transactions": {"kind": "TEXT DEFAULT 'SALE'"},
        "attempts": {"test_no": "INTEGER", "result": "TEXT", "result_note": "TEXT", "tokens": "TEXT",
                     "cost_inr": "REAL", "readback_ok": "INTEGER"},
    }

    def _migrate(self):
        """Add columns introduced after a database file was created, so old files keep working."""
        for table, cols in self.MIGRATIONS.items():
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})").fetchall()}
            for col, decl in cols.items():
                if col not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    # ---------- setup ----------
    def reset(self):
        with self.lock:
            for t in ("customers", "items", "transactions", "ledger", "approvals", "reminders",
                      "idempotency", "events", "attempts"):
                self.db.execute(f"DROP TABLE IF EXISTS {t}")
            self.db.executescript(SCHEMA)
            self.db.executemany("INSERT INTO customers VALUES(?,?,?,?,?,?)", SEED_CUSTOMERS)
            self.db.executemany("INSERT INTO items VALUES(?,?,?,?,?,?)", SEED_ITEMS)

    # ---------- helpers ----------
    def _log(self, txn_id, actor, type_, detail="", simulated=0):
        self.db.execute("INSERT INTO events(ts,txn_id,actor,type,detail,simulated) VALUES(?,?,?,?,?,?)",
                        (time.time(), txn_id, actor, type_, detail, simulated))

    def _notify(self, txn_id, state):
        for fn in list(self.listeners):
            try:
                fn(txn_id, state)
            except Exception:
                pass

    def _row(self, table, id_):
        return self.db.execute(f"SELECT * FROM {table} WHERE id=?", (id_,)).fetchone()

    def _resolve(self, table, query):
        q = _norm(query)
        if not q:
            return "none", []
        rows = self.db.execute(f"SELECT * FROM {table}").fetchall()
        exact, partial = [], []
        for r in rows:
            names = [_norm(r["name"])] + [_norm(a) for a in json.loads(r["aliases"])]
            if q in names:
                exact.append(r)
            elif any(q in n or n in q for n in names if len(n) > 2):
                partial.append(r)
        hits = exact or partial
        if not hits and table == "customers":                  # drop spoken honorifics: "Sunitha ji", "Murugan-nnu"
            stripped = re.sub(r"[\s-]*(ji|bhai|bhaiya|anna|nnu|ku|ko)$", "", q).strip()
            if stripped and stripped != q:
                return self._resolve(table, stripped)
        if not hits and len(q) > 2:       # spelling slips in transcripts: unique close match only
            import difflib
            cand = {}
            for r in rows:
                for n in [_norm(r["name"])] + [_norm(a) for a in json.loads(r["aliases"])]:
                    cand[n] = r
            close = difflib.get_close_matches(q, list(cand), n=3, cutoff=0.8 if table == "items" else 0.85)
            found = {cand[c]["id"]: cand[c] for c in close}
            if len(found) == 1:
                hits = list(found.values())
        if len(hits) == 1:
            return "ok", hits
        if not hits:
            return "none", []
        return "ambiguous", hits

    def find_customer(self, query):
        with self.lock:
            return self._find_customer(query)

    def _find_customer(self, query):
        status, hits = self._resolve("customers", query)
        if status == "ok":
            c = hits[0]
            return {"ok": True, "customer": {"id": c["id"], "name": c["name"], "credit_limit": c["credit_limit"],
                                             "balance": c["balance"]}}
        if status == "ambiguous":
            return {"ok": False, "error": "ambiguous_customer", "candidates": [h["name"] for h in hits]}
        return {"ok": False, "error": "unknown_customer"}

    def check_stock(self, item):
        with self.lock:
            return self._check_stock(item)

    def _check_stock(self, item):
        status, hits = self._resolve("items", item)
        if status != "ok":
            return {"ok": False, "error": "unknown_item" if status == "none" else "ambiguous_item"}
        i = hits[0]
        return {"ok": True, "item": i["name"], "stock": i["stock"], "unit": i["unit"], "price": i["price"]}

    def check_credit_limit(self, customer, amount):
        with self.lock:
            return self._check_credit_limit(customer, amount)

    def _check_credit_limit(self, customer, amount):
        r = self.find_customer(customer)
        if not r["ok"]:
            return r
        c = r["customer"]
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad_amount"}
        after = c["balance"] + amount
        return {"ok": True, "limit": c["credit_limit"], "balance": c["balance"], "balance_after": after,
                "over_limit": after > c["credit_limit"]}

    # ---------- staging and validation ----------
    def stage_credit_sale(self, customer, item, qty, due_date=None, txn_id=None, allow_duplicate=False,
                          simulated=0, paid_now=False):
        with self.lock:
            try:
                qty = float(qty)
            except (TypeError, ValueError):
                return {"ok": False, "error": "bad_quantity"}
            if not (0 < qty <= MAX_QTY):
                return {"ok": False, "error": "bad_quantity", "detail": f"quantity must be between 0 and {MAX_QTY}"}
            cs, ch = self._resolve("customers", customer)
            if cs != "ok":
                return {"ok": False, "error": "unknown_customer" if cs == "none" else "ambiguous_customer",
                        "candidates": [h["name"] for h in ch]}
            is_, ih = self._resolve("items", item)
            if is_ != "ok":
                return {"ok": False, "error": "unknown_item" if is_ == "none" else "ambiguous_item",
                        "candidates": [h["name"] for h in ih]}
            cust, itm = ch[0], ih[0]
            amount = round(qty * itm["price"], 2)
            due, suggested = self._parse_due(due_date)
            now = time.time()
            kind = "CASH_SALE" if paid_now else "SALE"     # CASH_SALE: bought and paid at once, no udhaar
            if txn_id:
                t = self._row("transactions", txn_id)
                if not t:
                    return {"ok": False, "error": "unknown_transaction"}
                if t["state"] not in EDITABLE:
                    return {"ok": False, "error": "not_editable", "state": t["state"]}
                self.db.execute("UPDATE transactions SET customer_id=?,item_id=?,qty=?,amount=?,due_date=?,"
                                "due_suggested=?,kind=?,state='DRAFT',version=version+1,updated_at=? WHERE id=?",
                                (cust["id"], itm["id"], qty, amount, due, int(suggested), kind, now, txn_id))
                self.db.execute("DELETE FROM approvals WHERE txn_id=? AND status='PENDING'", (txn_id,))
                self._log(txn_id, "model", "draft_edited",
                          f"{cust['name']}, {itm['name']} {qty:g} {itm['unit']}", simulated)
            else:
                txn_id = "T" + uuid.uuid4().hex[:8].upper()
                self.db.execute("INSERT INTO transactions(id,shop_id,customer_id,item_id,qty,amount,due_date,"
                                "due_suggested,state,flags,requires_approval,version,simulated,created_at,updated_at)"
                                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (txn_id, SHOP_ID, cust["id"], itm["id"], qty, amount, due, int(suggested), "DRAFT",
                                 "{}", 0, 1, simulated, now, now))
                self.db.execute("UPDATE transactions SET kind=? WHERE id=?", (kind, txn_id))
                self._log(txn_id, "model", "draft_created",
                          f"{cust['name']}, {itm['name']} {qty:g} {itm['unit']}", simulated)
            return self._validate(txn_id, allow_duplicate)

    def _parse_due(self, due_date):
        today = today_ist()
        if due_date:
            try:
                d = date.fromisoformat(str(due_date)[:10])
                if today < d <= today + timedelta(days=90):
                    return d.isoformat(), False
            except ValueError:
                pass
        return (today + timedelta(days=7)).isoformat(), True

    def _validate(self, txn_id, allow_duplicate=False):
        t = self._row("transactions", txn_id)
        cust = self._row("customers", t["customer_id"])
        itm = self._row("items", t["item_id"])
        sim = t["simulated"]
        cash = t["kind"] == "CASH_SALE"          # money received now: no credit exposure, so no limit or approval
        flags = {
            "out_of_stock": itm["stock"] < t["qty"],
            "over_limit": (not cash) and cust["balance"] + t["amount"] > cust["credit_limit"],
            "large_amount": (not cash) and t["amount"] > APPROVAL_AMOUNT,
            "duplicate": False,
        }
        if not allow_duplicate:
            cutoff = time.time() - DUPLICATE_WINDOW_S
            dup = self.db.execute(
                "SELECT id FROM transactions WHERE id!=? AND customer_id=? AND item_id=? AND qty=? "
                "AND state IN ('PENDING_APPROVAL','APPROVED','COMMITTED') AND updated_at>?",
                (txn_id, t["customer_id"], t["item_id"], t["qty"], cutoff)).fetchone()
            flags["duplicate"] = dup is not None
        requires_approval = flags["over_limit"] or flags["large_amount"]
        blocked = None
        if flags["out_of_stock"]:
            blocked = f"Only {itm['stock']:g} {itm['unit']} in stock."
        elif flags["duplicate"]:
            blocked = ("Same entry was made moments ago. Ask ONE unambiguous question in the user's language: do they want to record it AGAIN? "
                       "Say that 'haan' means record it again and 'nahi' means do not record. Do not ask 'is this a second entry'.")
        state = "DRAFT" if blocked else "VALIDATED"
        self.db.execute("UPDATE transactions SET flags=?, requires_approval=?, state=?, updated_at=? WHERE id=?",
                        (json.dumps(flags), int(requires_approval), state, time.time(), txn_id))
        self._log(txn_id, "backend", "validated" if not blocked else "blocked",
                  (_short_block(blocked) if blocked else ("needs owner approval" if requires_approval else "rules passed")), sim)
        # Spoken form only (weekday, day, month name). A numeric date such as 2026-12-13 gets read out as "26/12/13".
        due_phrase = datetime.fromisoformat(t["due_date"]).strftime("%A, %d %B").replace(" 0", " ")
        if cash:
            readback = (f"{cust['name']}, {itm['name']} {t['qty']:g} {itm['unit']}, ₹{t['amount']:g}, "
                        f"paid now, no udhaar. Is this correct?")
        else:
            readback = (f"{cust['name']}, {itm['name']} {t['qty']:g} {itm['unit']}, ₹{t['amount']:g} udhaar, "
                        f"payment by {due_phrase}. Is this correct?")
        out = {"ok": True, "kind": t["kind"], "txn_id": txn_id, "version": t["version"], "state": state, "flags": flags,
               "requires_approval": requires_approval, "readback": readback,
               "due_date": t["due_date"], "due_date_suggested": bool(t["due_suggested"]),
               "customer": cust["name"], "item": itm["name"], "quantity": t["qty"], "amount": t["amount"]}
        if blocked:
            out["blocked_reason"] = blocked
        if requires_approval:
            out["note"] = "Over the credit limit or large amount: owner approval will be needed after the user confirms."
            out["readback"] += " This is over the credit limit or a large amount, so the owner must approve it on the dashboard after you confirm."
        return out

    # ---------- payments received (money in) ----------
    def stage_payment(self, customer, amount, txn_id=None, simulated=0):
        with self.lock:
            try:
                amount = round(float(amount), 2)
            except (TypeError, ValueError):
                return {"ok": False, "error": "bad_amount"}
            if not (0 < amount <= MAX_PAYMENT):
                return {"ok": False, "error": "bad_amount", "detail": f"amount must be between 0 and {MAX_PAYMENT}"}
            cs, ch = self._resolve("customers", customer)
            if cs != "ok":
                return {"ok": False, "error": "unknown_customer" if cs == "none" else "ambiguous_customer",
                        "candidates": [h["name"] for h in ch]}
            cust = ch[0]
            now = time.time()
            if txn_id:
                t = self._row("transactions", txn_id)
                if not t or t["kind"] != "PAYMENT":
                    return {"ok": False, "error": "unknown_transaction"}
                if t["state"] not in EDITABLE:
                    return {"ok": False, "error": "not_editable", "state": t["state"]}
                self.db.execute("UPDATE transactions SET customer_id=?,amount=?,state='DRAFT',version=version+1,"
                                "updated_at=? WHERE id=?", (cust["id"], amount, now, txn_id))
                self._log(txn_id, "model", "draft_edited", f"{cust['name']}, payment ₹{amount:g}", simulated)
            else:
                txn_id = "P" + uuid.uuid4().hex[:8].upper()
                self.db.execute("INSERT INTO transactions(id,shop_id,customer_id,item_id,qty,amount,due_date,"
                                "due_suggested,state,flags,requires_approval,version,simulated,created_at,updated_at,"
                                "kind) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (txn_id, SHOP_ID, cust["id"], None, 0, amount, today_ist().isoformat(), 0, "DRAFT",
                                 "{}", 0, 1, simulated, now, now, "PAYMENT"))
                self._log(txn_id, "model", "draft_created", f"{cust['name']}, payment ₹{amount:g}", simulated)
            return self._validate_payment(txn_id)

    def _validate_payment(self, txn_id):
        t = self._row("transactions", txn_id)
        cust = self._row("customers", t["customer_id"])
        flags = {"exceeds_balance": t["amount"] > cust["balance"], "duplicate": False}
        cutoff = time.time() - DUPLICATE_WINDOW_S
        dup = self.db.execute(
            "SELECT id FROM transactions WHERE id!=? AND kind='PAYMENT' AND customer_id=? AND amount=? "
            "AND state IN ('PENDING_APPROVAL','APPROVED','COMMITTED') AND updated_at>?",
            (txn_id, t["customer_id"], t["amount"], cutoff)).fetchone()
        flags["duplicate"] = dup is not None
        blocked = None
        if flags["exceeds_balance"]:
            blocked = f"{cust['name']} owes only ₹{cust['balance']:g}."
        elif flags["duplicate"]:
            blocked = ("This same payment was recorded moments ago, so it was not saved again. Tell the user it looks like a duplicate "
                       "and nothing new was saved. Do not ask them to confirm it again.")
        state = "DRAFT" if blocked else "VALIDATED"
        self.db.execute("UPDATE transactions SET flags=?, requires_approval=0, state=?, updated_at=? WHERE id=?",
                        (json.dumps(flags), state, time.time(), txn_id))
        self._log(txn_id, "backend", "validated" if not blocked else "blocked",
                  _short_block(blocked) if blocked else "rules passed", t["simulated"])
        after = round(cust["balance"] - t["amount"], 2)
        out = {"ok": True, "kind": "PAYMENT", "txn_id": txn_id, "version": t["version"], "state": state,
               "flags": flags, "requires_approval": False, "customer": cust["name"], "amount": t["amount"],
               "balance_after": after,
               "readback": f"{cust['name']}, payment received ₹{t['amount']:g}, balance after ₹{after:g}. Is this correct?"}
        if blocked:
            out["blocked_reason"] = blocked
        return out

    # ---------- confirmation, approval, commit ----------
    def mark_readback(self, txn_id, version):
        """Called when the shop screen reports that it has DISPLAYED this entry's read-back. Staging does not count."""
        with self.lock:
            t = self._row("transactions", txn_id)
            if not t or t["state"] != "VALIDATED" or t["version"] != version:
                return {"ok": False, "error": "nothing_to_show"}
            self.readback_issued[txn_id] = version
            self._log(txn_id, "screen", "readback_displayed", f"v{version}", t["simulated"])
            return {"ok": True}

    def confirm_tap(self, txn_id, version):
        """On-screen Haan. Accepted only for the exact version whose read-back was issued, and only while it is VALIDATED."""
        with self.lock:
            if self.readback_issued.get(txn_id) != version:
                return {"ok": False, "error": "not_read_back",
                        "note": "That entry has not been read back at this version."}
            return self.confirm(txn_id, version, "haan", f"tap:{txn_id}:{version}", "tap")

    def confirm(self, txn_id, version, utterance, idempotency_key=None, channel="voice"):
        with self.lock:
            key = f"confirm:{idempotency_key}" if idempotency_key else None
            if key:
                prior = self.db.execute("SELECT result FROM idempotency WHERE key=?", (key,)).fetchone()
                if prior:
                    return json.loads(prior["result"])
            res = self._confirm(txn_id, version, utterance, channel)
            if key and res.get("ok") and res.get("state") == "COMMITTED":
                self.db.execute("INSERT OR REPLACE INTO idempotency VALUES(?,?)", (key, json.dumps(res)))
            return res

    def _confirm(self, txn_id, version, utterance, channel):
        t = self._row("transactions", txn_id)
        if not t:
            return {"ok": False, "error": "unknown_transaction"}
        sim = t["simulated"]
        if t["state"] == "COMMITTED":
            return self._committed_result(t)        # repeated confirm never writes twice
        if t["state"] == "PENDING_APPROVAL":
            return {"ok": True, "txn_id": txn_id, "state": "PENDING_APPROVAL", "note": "Waiting for owner."}
        if int(version) != t["version"]:
            return {"ok": False, "error": "stale_version", "current_version": t["version"],
                    "note": "The entry changed after read-back. Read it back again."}
        if t["state"] in ("CONFIRMED", "APPROVED"):      # earlier commit attempt failed before saving: safe retry
            return self._commit(txn_id)
        if t["state"] != "VALIDATED":
            return {"ok": False, "error": "not_validated", "state": t["state"]}
        if not is_affirmative(utterance):
            self._log(txn_id, "backend", "confirmation_rejected", f"heard: {utterance!r}", sim)
            return {"ok": False, "error": "not_confirmed",
                    "note": "The backend did not hear a clear yes. This is not a technical fault. Do not say there is a "
                            "technical problem. Ask the user once to say just 'haan' or tap Haan on the screen."}
        self._log(txn_id, "user", "confirmed", f"via {channel}", sim)
        if t["requires_approval"]:
            self.db.execute("UPDATE transactions SET state='PENDING_APPROVAL', updated_at=? WHERE id=?",
                            (time.time(), txn_id))
            self.db.execute("INSERT OR REPLACE INTO approvals VALUES(?,?,?,?,?)",
                            (txn_id, "PENDING", time.time(), None, None))
            self._log(txn_id, "backend", "approval_requested", "sent to owner", sim)
            return {"ok": True, "txn_id": txn_id, "state": "PENDING_APPROVAL",
                    "note": "Owner approval requested. Tell the user to wait."}
        self.db.execute("UPDATE transactions SET state='CONFIRMED', updated_at=? WHERE id=?", (time.time(), txn_id))
        return self._commit(txn_id)

    def decide_approval(self, txn_id, approve, owner="owner"):
        with self.lock:
            t = self._row("transactions", txn_id)
            if not t or t["state"] != "PENDING_APPROVAL":
                return {"ok": False, "error": "not_pending"}
            sim = t["simulated"]
            self.db.execute("UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE txn_id=?",
                            ("APPROVED" if approve else "DECLINED", time.time(), owner, txn_id))
            if not approve:
                self.db.execute("UPDATE transactions SET state='CANCELLED', updated_at=? WHERE id=?",
                                (time.time(), txn_id))
                self._log(txn_id, owner, "approval_declined", "", sim)
                self._notify(txn_id, "CANCELLED")
                return {"ok": True, "txn_id": txn_id, "state": "CANCELLED"}
            self.db.execute("UPDATE transactions SET state='APPROVED', updated_at=? WHERE id=?", (time.time(), txn_id))
            self._log(txn_id, owner, "approval_granted", "", sim)
            res = self._commit(txn_id)
            self._notify(txn_id, res.get("state", "ERROR"))
            return res

    def expire_pending(self, now=None, ttl=APPROVAL_TTL_S):
        now = now or time.time()
        with self.lock:
            rows = self.db.execute("SELECT txn_id FROM approvals WHERE status='PENDING' AND requested_at<?",
                                   (now - ttl,)).fetchall()
            for r in rows:
                self.db.execute("UPDATE approvals SET status='EXPIRED', decided_at=? WHERE txn_id=?", (now, r[0]))
                self.db.execute("UPDATE transactions SET state='CANCELLED', updated_at=? WHERE id=?", (now, r[0]))
                self._log(r[0], "backend", "approval_timeout", "no owner reply, cancelled")
                self._notify(r[0], "CANCELLED")
            return [r[0] for r in rows]

    def _committed_result(self, t):
        cust = self._row("customers", t["customer_id"])
        return {"ok": True, "txn_id": t["id"], "state": "COMMITTED", "balance_after": cust["balance"],
                "note": "Already committed."}

    def _commit(self, txn_id):
        """Atomic, idempotent commit: ledger entry + balance (+ stock for sales) + state in one SQL transaction."""
        with self.lock:
            t = self._row("transactions", txn_id)
            sim = t["simulated"]
            try:
                self.db.execute("BEGIN IMMEDIATE")
                t = self._row("transactions", txn_id)
                if t["state"] == "COMMITTED":
                    self.db.execute("COMMIT")
                    return self._committed_result(t)
                if t["state"] not in ("CONFIRMED", "APPROVED"):
                    self.db.execute("ROLLBACK")
                    return {"ok": False, "error": "bad_state", "state": t["state"]}
                cust = self._row("customers", t["customer_id"])
                if t["kind"] == "PAYMENT":
                    if t["amount"] > cust["balance"]:
                        self.db.execute("ROLLBACK")
                        return self._revalidation_failed(txn_id, "balance changed: payment is more than owed", sim)
                    delta = -t["amount"]
                else:
                    itm = self._row("items", t["item_id"])
                    if itm["stock"] < t["qty"]:
                        self.db.execute("ROLLBACK")
                        return self._revalidation_failed(txn_id, "stock changed: not enough stock", sim)
                    over = t["kind"] != "CASH_SALE" and (
                        cust["balance"] + t["amount"] > cust["credit_limit"] or t["amount"] > APPROVAL_AMOUNT)
                    if over and t["state"] != "APPROVED":
                        self.db.execute("ROLLBACK")
                        return self._revalidation_failed(txn_id, "balance changed: owner approval now needed", sim)
                    delta = 0 if t["kind"] == "CASH_SALE" else t["amount"]     # a paid sale leaves the balance alone
                self.db.execute("INSERT INTO ledger(txn_id,customer_id,delta,ts) VALUES(?,?,?,?)",
                                (txn_id, t["customer_id"], delta, time.time()))
                if self.fault == "after_ledger":
                    raise RuntimeError("injected failure after ledger write")
                self.db.execute("UPDATE customers SET balance=ROUND(balance+?,2) WHERE id=?", (delta, t["customer_id"]))
                if t["kind"] != "PAYMENT":
                    self.db.execute("UPDATE items SET stock=ROUND(stock-?,3) WHERE id=?", (t["qty"], t["item_id"]))
                self.db.execute("UPDATE transactions SET state='COMMITTED', committed_at=?, updated_at=? WHERE id=?",
                                (time.time(), time.time(), txn_id))
                self.db.execute("COMMIT")
            except Exception as e:                       # pre-commit failure: nothing saved
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                self._log(txn_id, "backend", "commit_failed", str(e), sim)
                return {"ok": False, "error": "commit_failed", "state": self._row("transactions", txn_id)["state"],
                        "note": "Nothing was saved. Check the transaction ID before retrying."}
            self._log(txn_id, "backend", "committed",
                      "payment applied to ledger" if t["kind"] == "PAYMENT" else "ledger and stock updated atomically", sim)
            if t["kind"] == "SALE":
                self._schedule_reminder(txn_id)
            t = self._row("transactions", txn_id)
            return self._committed_result(t)

    def _revalidation_failed(self, txn_id, reason, sim):
        self.db.execute("UPDATE transactions SET state='DRAFT', updated_at=? WHERE id=?", (time.time(), txn_id))
        self._log(txn_id, "backend", "revalidation_failed", reason, sim)
        return {"ok": False, "error": "revalidation_failed", "detail": reason, "state": "DRAFT"}

    def _schedule_reminder(self, txn_id):
        """Reminder is logged only. No external message is sent in the prototype."""
        t = self._row("transactions", txn_id)
        cust = self._row("customers", t["customer_id"])
        itm = self._row("items", t["item_id"])
        due = datetime.fromisoformat(t["due_date"]).strftime("%d %b")
        if cust["lang"] == "ta":
            msg = (f"வணக்கம் {cust['name']}, உங்கள் கடன் ₹{cust['balance']:g} நிலுவையில் உள்ளது "
                   f"({itm['name']} {t['qty']:g} {itm['unit']}). தயவுசெய்து {due}க்குள் செலுத்தவும். - {SHOP_NAME}")
        else:
            msg = (f"Namaste {cust['name']}, aapka ₹{cust['balance']:g} udhaar baaki hai "
                   f"({itm['name']} {t['qty']:g} {itm['unit']}). Kripya {due} tak chuka dein. - {SHOP_NAME}")
        self.db.execute("INSERT OR IGNORE INTO reminders VALUES(?,?,?,?,?,?)",
                        (txn_id, cust["id"], t["due_date"], msg, "LOGGED", time.time()))
        self._log(txn_id, "backend", "reminder_logged", f"due {t['due_date']}, not sent", t["simulated"])

    # ---------- undo ----------
    def undo_transaction(self, txn_id):
        with self.lock:
            t = self._row("transactions", txn_id)
            if not t:
                return {"ok": False, "error": "unknown_transaction"}
            if t["state"] == "REVERSED":
                return {"ok": True, "txn_id": txn_id, "state": "REVERSED", "note": "Already reversed."}
            if t["state"] != "COMMITTED":
                return {"ok": False, "error": "not_committed", "state": t["state"]}
            if t["kind"] == "PAYMENT":
                delta = t["amount"]
            elif t["kind"] == "CASH_SALE":
                delta = 0
            else:
                delta = -t["amount"]                                              # reverse of what was posted
            try:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute("INSERT INTO ledger(reverses_txn_id,customer_id,delta,ts) VALUES(?,?,?,?)",
                                (txn_id, t["customer_id"], delta, time.time()))
                self.db.execute("UPDATE customers SET balance=ROUND(balance+?,2) WHERE id=?", (delta, t["customer_id"]))
                if t["kind"] != "PAYMENT":
                    self.db.execute("UPDATE items SET stock=ROUND(stock+?,3) WHERE id=?", (t["qty"], t["item_id"]))
                    self.db.execute("UPDATE reminders SET status='CANCELLED' WHERE txn_id=?", (txn_id,))
                self.db.execute("UPDATE transactions SET state='REVERSED', updated_at=? WHERE id=?",
                                (time.time(), txn_id))
                self.db.execute("COMMIT")
            except Exception as e:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                return {"ok": False, "error": "undo_failed", "detail": str(e)}
            self._log(txn_id, "user", "reversed", "reversing ledger entry written", t["simulated"])
            return {"ok": True, "txn_id": txn_id, "state": "REVERSED"}

    def ledger_count(self, txn_id):
        with self.lock:
            return self._ledger_count(txn_id)

    def _ledger_count(self, txn_id):
        return self.db.execute("SELECT COUNT(*) FROM ledger WHERE txn_id=?", (txn_id,)).fetchone()[0]

    def list_recent_transactions(self, limit=5):
        with self.lock:
            return self._list_recent_transactions(limit)

    def _list_recent_transactions(self, limit=5):
        rows = self.db.execute(
            "SELECT t.id,t.state,t.kind,t.qty,t.amount,c.name cname,i.name iname,i.unit FROM transactions t "
            "JOIN customers c ON c.id=t.customer_id LEFT JOIN items i ON i.id=t.item_id "
            "ORDER BY t.updated_at DESC LIMIT ?", (limit,)).fetchall()
        return {"ok": True, "transactions": [
            {"txn_id": r["id"], "state": r["state"], "customer": r["cname"],
             "summary": (f"payment received ₹{r['amount']:g}" if r["kind"] == "PAYMENT"
                         else f"{r['iname']} {r['qty']:g} {r['unit']}, ₹{r['amount']:g}, paid in cash" if r["kind"] == "CASH_SALE"
                         else f"{r['iname']} {r['qty']:g} {r['unit']}, ₹{r['amount']:g}")} for r in rows]}

    # ---------- attempts and metrics ----------
    def record_attempt(self, **a):
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO attempts(ts,language,noise,scenario,first_audio_s,full_s,outcome,corrected,approval,"
                "unclear,needs_recovery,txn_id,notes,test_no,result,result_note,tokens,cost_inr,readback_ok) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), a.get("language"), a.get("noise"), a.get("scenario"), a.get("first_audio_s"),
                 a.get("full_s"), a.get("outcome", "success"), int(bool(a.get("corrected"))),
                 int(bool(a.get("approval"))), int(bool(a.get("unclear"))), int(bool(a.get("needs_recovery"))),
                 a.get("txn_id"), a.get("notes"), a.get("test_no"), a.get("result"), a.get("result_note"),
                 a.get("tokens"), a.get("cost_inr"),
                 None if a.get("readback_ok") is None else int(bool(a.get("readback_ok")))))
            return {"ok": True, "id": cur.lastrowid}

    ATTEMPT_EDITABLE = ("result", "result_note", "scenario", "test_no")

    def update_attempt(self, attempt_id, **fields):
        """Ground truth from the person running the test: was the committed entry what was said?"""
        sets = {k: v for k, v in fields.items() if k in self.ATTEMPT_EDITABLE and v is not None}
        if "result" in sets and sets["result"] not in ("OK", "WRONG", "NOT_RUN", ""):
            return {"ok": False, "error": "bad_result"}
        if not sets:
            return {"ok": False, "error": "nothing_to_update"}
        with self.lock:
            cur = self.db.execute(
                "UPDATE attempts SET " + ",".join(f"{k}=?" for k in sets) + " WHERE id=?",
                (*sets.values(), attempt_id))
            return {"ok": cur.rowcount == 1}

    def metrics(self):
        with self.lock:
            return self._metrics()

    def _metrics(self):
        rows = [dict(r) for r in self.db.execute("SELECT * FROM attempts").fetchall()]
        n = len(rows)
        if n == 0:
            return {"n": 0}
        ok = [r for r in rows if r["outcome"] == "success"]
        fa = [r["first_audio_s"] for r in rows if r["first_audio_s"] is not None]
        fu = [r["full_s"] for r in rows if r["full_s"] is not None]
        eligible = [r for r in rows if not r["approval"]]      # approval-required attempts are not eligible
        auto = [r for r in eligible if r["outcome"] == "success" and not r["needs_recovery"]]
        exc = [r for r in rows if r["approval"] or r["unclear"] or r["needs_recovery"]]
        labelled = [r for r in rows if r.get("result") in ("OK", "WRONG")]
        fid = [r["readback_ok"] for r in rows if r.get("readback_ok") is not None]
        cost = [r["cost_inr"] for r in rows if r.get("cost_inr") is not None]
        by_lang, by_scn = {}, {}
        for r in rows:
            by_lang[r["language"] or "unknown"] = by_lang.get(r["language"] or "unknown", 0) + 1
            by_scn[r.get("scenario") or "unlabelled"] = by_scn.get(r.get("scenario") or "unlabelled", 0) + 1
        return {"n": n,
                "success_rate": len(ok) / n,                       # something was committed (or cancelled by design)
                "verified_accuracy": (sum(1 for r in labelled if r["result"] == "OK") / len(labelled))
                if labelled else None,                             # committed entry matched what was said (human check)
                "n_labelled": len(labelled),
                "automation_rate": (len(auto) / len(eligible)) if eligible else None,
                "exception_rate": len(exc) / n,
                "first_audio_p50": percentile(fa, 50), "first_audio_p95": percentile(fa, 95),
                "full_p50": percentile(fu, 50), "full_p95": percentile(fu, 95),
                "readback_fidelity": (sum(fid) / len(fid)) if fid else None,
                "n_readback": len(fid),
                "cost_avg_inr": (sum(cost) / len(cost)) if cost else None,
                "cost_total_inr": sum(cost) if cost else None, "n_cost": len(cost),
                "by_language": by_lang, "by_scenario": by_scn}

    # ---------- dashboard snapshot ----------
    def snapshot(self):
        with self.lock:
            q = lambda s, *a: [dict(r) for r in self.db.execute(s, a).fetchall()]
            return {
                "customers": q("SELECT id,name,credit_limit,balance FROM customers"),
                "stock": q("SELECT name,unit,stock,price FROM items"),
                "transactions": q("SELECT t.id,t.state,t.kind,t.qty,t.amount,t.due_date,t.simulated,t.requires_approval,"
                                  "c.name cname,COALESCE(i.name,'payment received') iname,COALESCE(i.unit,'') unit "
                                  "FROM transactions t JOIN customers c ON c.id=t.customer_id "
                                  "LEFT JOIN items i ON i.id=t.item_id ORDER BY t.updated_at DESC LIMIT 12"),
                "events": q("SELECT ts,txn_id,actor,type,detail,simulated FROM events ORDER BY id DESC LIMIT 40"),
                "approvals": q("SELECT a.txn_id,a.requested_at,c.name cname,i.name iname,t.qty,i.unit,t.amount,"
                               "c.balance,c.credit_limit FROM approvals a JOIN transactions t ON t.id=a.txn_id "
                               "JOIN customers c ON c.id=t.customer_id JOIN items i ON i.id=t.item_id "
                               "WHERE a.status='PENDING'"),
                "reminders": q("SELECT r.txn_id,r.message,r.status,r.due_date,r.ts,c.name cname FROM reminders r "
                               "JOIN customers c ON c.id=r.customer_id ORDER BY r.ts DESC LIMIT 10"),
                "attempts": q("SELECT * FROM attempts ORDER BY id DESC LIMIT 60"),
                "metrics": self.metrics(),
            }
