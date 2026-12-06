import sqlite3
import pytest
from app.engine import Engine, is_affirmative
from app.tools import Session, dispatch, readback_matches, readback_check


@pytest.fixture
def e():
    return Engine()


def bal(e, cid):
    return e.db.execute("SELECT balance FROM customers WHERE id=?", (cid,)).fetchone()[0]


@pytest.mark.parametrize("text", ["haan", "Haan ji", "haan sahi hai", "हां", "हाँ जी", "ஆமாம்", "சரி", "అవును", "yes that is right", "ok"])
def test_short_yes_accepted(text):
    assert is_affirmative(text)


@pytest.mark.parametrize("text", [
    "Sharma ji ko do kilo cheeni udhaar",     # a new sale that merely contains "ji"
    "ok so how much is it", "ji", "haan nahi", "wait haan", "ho gaya", "", "hmm", "haan haan haan haan haan"])
def test_long_or_mixed_utterances_are_not_a_yes(text):
    assert not is_affirmative(text)


def test_sale_sentence_cannot_confirm_even_in_a_later_turn(e):
    ctx = Session()
    ctx.new_user_turn()
    r = dispatch(e, "stage_credit_sale", {"customer": "Sharma ji", "item": "cheeni", "quantity": 2}, ctx)
    ctx.new_user_turn()
    ctx.last_user_transcript = "Sharma ji ko do kilo cheeni udhaar"
    assert dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]}, ctx)["error"] == "not_confirmed"
    assert bal(e, "c1") == 850


def test_unread_entry_cannot_be_confirmed(e):
    ctx = Session()
    r = e.stage_credit_sale("Sharma ji", "cheeni", 2)          # staged outside this session's read-back record
    ctx.new_user_turn()
    ctx.last_user_transcript = "haan"
    assert dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": 1}, ctx)["error"] == "not_read_back"


def test_correction_requires_a_fresh_confirmation_turn(e):
    ctx = Session()
    ctx.new_user_turn()
    r = dispatch(e, "stage_credit_sale", {"customer": "Rakesh", "item": "atta", "quantity": 3}, ctx)
    ctx.new_user_turn(); ctx.last_user_transcript = "nahi do kilo"
    r2 = dispatch(e, "stage_credit_sale", {"customer": "Rakesh", "item": "atta", "quantity": 2, "txn_id": r["txn_id"]}, ctx)
    assert dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": r2["version"]}, ctx)["error"] == "wait_for_user"
    ctx.new_user_turn(); ctx.last_user_transcript = "haan"
    assert dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": r2["version"]}, ctx)["state"] == "COMMITTED"
    assert bal(e, "c2") == 584


def test_payment_flow_commit_undo_and_limits(e):
    ctx = Session()
    ctx.new_user_turn()
    p = dispatch(e, "record_payment", {"customer": "Sharma ji", "amount": 500}, ctx)
    assert p["state"] == "VALIDATED" and p["balance_after"] == 350 and bal(e, "c1") == 850
    ctx.new_user_turn(); ctx.last_user_transcript = "haan"
    assert dispatch(e, "confirm_transaction", {"txn_id": p["txn_id"], "version": 1}, ctx)["state"] == "COMMITTED"
    assert bal(e, "c1") == 350
    assert e.db.execute("SELECT delta FROM ledger WHERE txn_id=?", (p["txn_id"],)).fetchone()[0] == -500
    assert e.undo_transaction(p["txn_id"])["state"] == "REVERSED" and bal(e, "c1") == 850
    assert e.snapshot()["reminders"] == []                       # payments create no reminder
    over = e.stage_payment("Rakesh", 5000)
    assert over["state"] == "DRAFT" and "owes only" in over["blocked_reason"]
    assert e.stage_payment("Rakesh", -5)["error"] == "bad_amount"


def test_duplicate_payment_blocked(e):
    e.confirm(e.stage_payment("Murugan", 300)["txn_id"], 1, "haan")
    assert "moments ago" in e.stage_payment("Murugan", 300)["blocked_reason"]


def test_rounding_keeps_balances_clean(e):
    for _ in range(10):
        r = e.stage_credit_sale("Sunita", "cheeni", 0.1, allow_duplicate=True)
        assert e.confirm(r["txn_id"], 1, "haan")["state"] == "COMMITTED"
    assert bal(e, "c4") == 45.0
    assert e.db.execute("SELECT stock FROM items WHERE id='cheeni'").fetchone()[0] == 39.0


def test_old_database_file_is_migrated(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE customers(id TEXT PRIMARY KEY, name TEXT, aliases TEXT, credit_limit REAL, balance REAL, lang TEXT);
      CREATE TABLE transactions(id TEXT PRIMARY KEY, shop_id TEXT, customer_id TEXT, item_id TEXT, qty REAL, amount REAL,
        due_date TEXT, due_suggested INTEGER, state TEXT, flags TEXT, requires_approval INTEGER, version INTEGER,
        simulated INTEGER DEFAULT 0, created_at REAL, updated_at REAL, committed_at REAL);
      CREATE TABLE attempts(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, language TEXT, noise TEXT, scenario TEXT,
        first_audio_s REAL, full_s REAL, outcome TEXT, corrected INTEGER, approval INTEGER, unclear INTEGER,
        needs_recovery INTEGER, txn_id TEXT, notes TEXT);
      INSERT INTO attempts(ts,language,outcome) VALUES(1,'hi','success');""")
    db.commit(); db.close()
    e = Engine(path)
    cols = {r[1] for r in e.db.execute("PRAGMA table_info(attempts)").fetchall()}
    assert {"test_no", "result", "tokens", "cost_inr", "readback_ok"} <= cols
    assert "kind" in {r[1] for r in e.db.execute("PRAGMA table_info(transactions)").fetchall()}
    assert e.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1       # old rows kept


def test_name_and_item_spelling_variants(e):
    assert e.find_customer("Sunitha ji")["customer"]["name"] == "Sunita Sharma"
    assert e.find_customer("Murugan-nnu")["customer"]["name"] == "Murugan"
    assert e.check_stock("aata")["item"] == "atta" and e.check_stock("आटा")["item"] == "atta"
    assert e.find_customer("Sharma")["error"] == "ambiguous_customer"
    assert e.find_customer("Ramesh")["error"] == "unknown_customer"


def test_readback_fidelity_check():
    assert readback_matches(90, "Sharma ji, cheeni 2 kilo, ₹90 udhaar. sahi hai?")
    assert readback_matches(1400, "1,400 ரூபாய் கடன்")
    assert not readback_matches(90, "Sharma ji, cheeni 2 kilo, ₹80 udhaar")
    assert not readback_matches(90, "")


def test_verified_accuracy_and_cost_metrics(e):
    a = e.record_attempt(language="hi", noise="quiet", outcome="success", cost_inr=1.5, readback_ok=True)["id"]
    b = e.record_attempt(language="ta", noise="quiet", outcome="success", cost_inr=2.5, readback_ok=False)["id"]
    e.update_attempt(a, result="OK"); e.update_attempt(b, result="WRONG", result_note="heard atta not arisi")
    m = e.metrics()
    assert m["verified_accuracy"] == 0.5 and m["n_labelled"] == 2
    assert m["readback_fidelity"] == 0.5 and m["cost_avg_inr"] == 2.0 and m["cost_total_inr"] == 4.0


def test_token_accounting_and_cost():
    from types import SimpleNamespace as NS
    from app.live import add_usage, cost_inr, new_tokens
    um = NS(prompt_tokens_details=[NS(modality="AUDIO", token_count=1000), NS(modality="TEXT", token_count=2000)],
            response_tokens_details=[NS(modality="AUDIO", token_count=100), NS(modality="TEXT", token_count=50)],
            thoughts_token_count=10, total_token_count=3160)
    t = new_tokens(); add_usage(t, um)
    assert t["in_audio"] == 1000 and t["in_text"] == 2000 and t["out_audio"] == 100 and t["out_text"] == 60
    # 1000*3 + 2000*0.75 + 100*12 + 60*4.5 = 5970 micro-USD -> *88
    assert cost_inr(t) == pytest.approx(5970 / 1e6 * 88, abs=0.001)
    assert cost_inr(new_tokens()) is None


def test_readback_check_is_three_valued():
    assert readback_check(90, "cheeni 2 kilo, ₹90 udhaar") is True
    assert readback_check(90, "cheeni 2 kilo, ₹80 udhaar") is False
    assert readback_check(90, "nabbe rupaye udhaar, sahi hai?") is None     # amount spoken in words: not judged
    assert readback_check(90, "") is None
    assert readback_check(2600, "रकेश, ₹२६०० उधार") is True          # Devanagari digits are read too


def test_confirm_waits_for_a_late_transcript():
    import threading, time as _t
    from app.engine import Engine
    e = Engine()
    ctx = Session()
    r = dispatch(e, "stage_credit_sale", {"customer": "Sunita Sharma", "item": "tel", "quantity": 1}, ctx)
    ctx.new_user_turn()                                  # user speaks; the transcript has not arrived yet

    def late():
        _t.sleep(0.4)
        ctx.last_user_transcript = "हाँ।"
    threading.Thread(target=late).start()
    out = dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]}, ctx)
    assert out["state"] == "COMMITTED"


def test_confirm_with_no_speech_gives_a_plain_instruction():
    from app.engine import Engine
    import app.tools as tools
    e = Engine()
    ctx = Session()
    r = dispatch(e, "stage_credit_sale", {"customer": "Sunita Sharma", "item": "tel", "quantity": 1}, ctx)
    ctx.new_user_turn()
    orig = tools._await_transcript
    tools._await_transcript = lambda c, **k: ""          # skip the real 2.5 s wait in the test
    try:
        out = dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": r["version"]}, ctx)
    finally:
        tools._await_transcript = orig
    assert out["error"] == "no_user_confirmation_heard" and "haan" in out["note"]
