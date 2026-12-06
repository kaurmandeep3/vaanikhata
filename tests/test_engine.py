import time
import pytest
from app.engine import Engine, is_affirmative, percentile
from app.tools import Session, dispatch


@pytest.fixture
def e():
    return Engine()


def bal(e, cid):
    return e.db.execute("SELECT balance FROM customers WHERE id=?", (cid,)).fetchone()[0]


def stock(e, iid):
    return e.db.execute("SELECT stock FROM items WHERE id=?", (iid,)).fetchone()[0]


def test_correction_then_confirm_commits_once(e):
    r = e.stage_credit_sale("Sharma ji", "cheeni", 2)
    assert r["state"] == "VALIDATED" and r["amount"] == 90
    r2 = e.stage_credit_sale("Sharma ji", "cheeni", 3, txn_id=r["txn_id"])      # "nahi, teen kilo"
    assert r2["txn_id"] == r["txn_id"] and r2["version"] == 2 and r2["amount"] == 135
    assert bal(e, "c1") == 850                                                  # nothing saved yet
    c = e.confirm(r["txn_id"], 2, "haan", "k1")
    assert c["state"] == "COMMITTED"
    assert bal(e, "c1") == 985 and stock(e, "cheeni") == 37
    # repeated confirm (retry or user repeats) must not double write
    c2 = e.confirm(r["txn_id"], 2, "haan", "k1")
    c3 = e.confirm(r["txn_id"], 2, "haan", "other-key")
    assert c2["state"] == c3["state"] == "COMMITTED"
    assert bal(e, "c1") == 985 and stock(e, "cheeni") == 37
    assert e.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 1


def test_stale_version_confirm_rejected(e):
    r = e.stage_credit_sale("Sharma ji", "cheeni", 2)
    e.stage_credit_sale("Sharma ji", "cheeni", 3, txn_id=r["txn_id"])
    c = e.confirm(r["txn_id"], 1, "haan")                                       # confirms the old read-back
    assert c["error"] == "stale_version"
    assert bal(e, "c1") == 850


def test_confirmation_must_be_affirmative(e):
    r = e.stage_credit_sale("Sharma ji", "cheeni", 2)
    assert e.confirm(r["txn_id"], 1, "nahi nahi")["error"] == "not_confirmed"
    assert e.confirm(r["txn_id"], 1, "")["error"] == "not_confirmed"
    assert bal(e, "c1") == 850
    assert e.confirm(r["txn_id"], 1, "haan sahi hai")["state"] == "COMMITTED"


def test_affirmative_lexicon():
    assert is_affirmative("haan") and is_affirmative("Seri") and is_affirmative("ஆமாம்")
    assert not is_affirmative("nahi sahi nahi") and not is_affirmative("illai") and not is_affirmative("hmm")


def test_over_limit_needs_owner_approval_then_commits(e):
    r = e.stage_credit_sale("Rakesh", "atta", 40)            # 500 + 1680 > 2000
    assert r["requires_approval"] and r["flags"]["over_limit"]
    c = e.confirm(r["txn_id"], 1, "haan")
    assert c["state"] == "PENDING_APPROVAL" and bal(e, "c2") == 500
    d = e.decide_approval(r["txn_id"], True)
    assert d["state"] == "COMMITTED" and bal(e, "c2") == 2180


def test_owner_decline_cancels(e):
    r = e.stage_credit_sale("Rakesh", "atta", 40)
    e.confirm(r["txn_id"], 1, "haan")
    assert e.decide_approval(r["txn_id"], False)["state"] == "CANCELLED"
    assert bal(e, "c2") == 500 and e.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0


def test_approval_timeout_cancels(e):
    r = e.stage_credit_sale("Rakesh", "atta", 40)
    e.confirm(r["txn_id"], 1, "haan")
    assert e.expire_pending(now=time.time() + 400) == [r["txn_id"]]
    row = e.db.execute("SELECT state FROM transactions WHERE id=?", (r["txn_id"],)).fetchone()
    assert row[0] == "CANCELLED"


def test_edit_after_pending_approval_resets_and_drops_request(e):
    r = e.stage_credit_sale("Rakesh", "atta", 40)
    e.confirm(r["txn_id"], 1, "haan")
    r2 = e.stage_credit_sale("Rakesh", "atta", 5, txn_id=r["txn_id"])
    assert r2["state"] == "VALIDATED" and not r2["requires_approval"]
    assert e.snapshot()["approvals"] == []


def test_atomic_commit_rolls_back_on_failure(e):
    r = e.stage_credit_sale("Sharma ji", "cheeni", 3)
    e.fault = "after_ledger"
    c = e.confirm(r["txn_id"], 1, "haan")
    assert c["error"] == "commit_failed"
    assert e.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0     # ledger write rolled back
    assert bal(e, "c1") == 850 and stock(e, "cheeni") == 40
    assert e.db.execute("SELECT COUNT(*) FROM reminders").fetchone()[0] == 0
    e.fault = None
    assert e.confirm(r["txn_id"], 1, "haan")["state"] == "COMMITTED"           # retry after fix is safe
    assert bal(e, "c1") == 985


def test_out_of_stock_blocked(e):
    r = e.stage_credit_sale("Sharma ji", "cheeni", 50)
    assert r["state"] == "DRAFT" and "stock" in r["blocked_reason"]
    assert e.confirm(r["txn_id"], 1, "haan")["error"] == "not_validated"


def test_duplicate_flagged_until_allowed(e):
    a = e.stage_credit_sale("Sharma ji", "cheeni", 2)
    e.confirm(a["txn_id"], 1, "haan")
    b = e.stage_credit_sale("Sharma ji", "cheeni", 2)
    assert b["flags"]["duplicate"] and b["state"] == "DRAFT"
    c = e.stage_credit_sale("Sharma ji", "cheeni", 2, txn_id=b["txn_id"], allow_duplicate=True)
    assert c["state"] == "VALIDATED"


def test_ambiguous_and_unknown_customer(e):
    assert e.stage_credit_sale("sharma", "cheeni", 1)["error"] == "ambiguous_customer"
    assert e.stage_credit_sale("nobody", "cheeni", 1)["error"] == "unknown_customer"
    assert e.stage_credit_sale("Sharma ji", "cheeni", 1)["ok"]


def test_model_values_are_validated(e):
    assert e.stage_credit_sale("Sharma ji", "cheeni", -3)["error"] == "bad_quantity"
    assert e.stage_credit_sale("Sharma ji", "cheeni", "lots")["error"] == "bad_quantity"
    assert e.stage_credit_sale("Sharma ji", "cheeni", 5000)["error"] == "bad_quantity"


def test_due_date_suggested_when_missing_and_reminder_only_logged_after_commit(e):
    r = e.stage_credit_sale("Murugan", "arisi", 5)
    assert r["due_date_suggested"]
    assert e.snapshot()["reminders"] == []                                      # no reminder before commit
    e.confirm(r["txn_id"], 1, "aamam")
    rem = e.snapshot()["reminders"]
    assert len(rem) == 1 and rem[0]["status"] == "LOGGED" and "கடன்" in rem[0]["message"]


def test_undo_by_transaction_id_is_exact_and_idempotent(e):
    a = e.stage_credit_sale("Sharma ji", "cheeni", 2)
    e.confirm(a["txn_id"], 1, "haan")
    b = e.stage_credit_sale("Murugan", "arisi", 5)
    e.confirm(b["txn_id"], 1, "haan")
    assert e.undo_transaction(a["txn_id"])["state"] == "REVERSED"               # not "the last one"
    assert bal(e, "c1") == 850 and stock(e, "cheeni") == 40 and bal(e, "c3") == 1500
    assert e.undo_transaction(a["txn_id"])["state"] == "REVERSED"
    assert bal(e, "c1") == 850
    assert e.undo_transaction("T-NOPE")["error"] == "unknown_transaction"
    assert e.snapshot()["reminders"][-1]["status"] in ("CANCELLED", "LOGGED")


def test_model_cannot_fake_confirmation(e):
    ctx = Session()
    ctx.new_user_turn()
    r = dispatch(e, "stage_credit_sale", {"customer": "Sharma ji", "item": "cheeni", "quantity": 3}, ctx)
    # model tries to confirm in the same turn: refused, the user has not answered the read-back
    c = dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": 1}, ctx)
    assert c["error"] == "wait_for_user"
    ctx.new_user_turn()                                   # user presses the button again but nothing is transcribed
    c = dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": 1}, ctx)
    assert c["error"] == "no_user_confirmation_heard"
    ctx.last_user_transcript = "nahi ruko"
    assert dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": 1}, ctx)["error"] == "not_confirmed"
    ctx.last_user_transcript = "haan"
    assert dispatch(e, "confirm_transaction", {"txn_id": r["txn_id"], "version": 1}, ctx)["state"] == "COMMITTED"


def test_metrics_percentiles_and_rates(e):
    assert e.metrics() == {"n": 0}
    for i, (fa, fu, out, appr) in enumerate([(0.6, 6.0, "success", 0), (0.9, 7.5, "success", 0),
                                             (1.4, 12.0, "success", 1), (0.8, 8.0, "failed", 0)]):
        e.record_attempt(language="hi", noise="shop", first_audio_s=fa, full_s=fu, outcome=out, approval=appr)
    m = e.metrics()
    assert m["n"] == 4 and m["success_rate"] == 0.75
    assert m["first_audio_p50"] == 0.8 and m["first_audio_p95"] == 1.4
    assert m["automation_rate"] == pytest.approx(2 / 3) and m["exception_rate"] == 0.25
    assert percentile([], 50) is None


def test_paid_sale_is_not_udhaar(e):
    r = e.stage_credit_sale("Rakesh", "cheeni", 2, paid_now=True)
    assert r["kind"] == "CASH_SALE" and "udhaar" in r["readback"] and "no udhaar" in r["readback"]
    assert "payment by" not in r["readback"] and not r["requires_approval"]
    before_bal, before_stock = bal(e, "c2"), stock(e, "cheeni")
    assert e.confirm(r["txn_id"], r["version"], "haan", "k-cash")["state"] == "COMMITTED"
    assert bal(e, "c2") == before_bal                      # balance untouched
    assert stock(e, "cheeni") == before_stock - 2          # stock reduced
    assert e.snapshot()["reminders"] == []                 # nothing owed, so no reminder
    assert e.undo_transaction(r["txn_id"])["state"] == "REVERSED"
    assert bal(e, "c2") == before_bal and stock(e, "cheeni") == before_stock


def test_paid_sale_over_limit_amount_needs_no_approval(e):
    r = e.stage_credit_sale("Rakesh", "dal", 15, paid_now=True)     # Rs 2100 would be over his credit limit as udhaar
    assert not r["requires_approval"] and r["state"] == "VALIDATED"
    assert e.confirm(r["txn_id"], r["version"], "haan", "k2")["state"] == "COMMITTED"


def test_correction_can_switch_udhaar_to_paid(e):
    r = e.stage_credit_sale("Rakesh", "cheeni", 2)
    r2 = e.stage_credit_sale("Rakesh", "cheeni", 2, txn_id=r["txn_id"], paid_now=True)
    assert r["kind"] == "SALE" and r2["kind"] == "CASH_SALE" and "no udhaar" in r2["readback"]


def test_hindi_danda_does_not_break_yes():
    for ok in ("हाँ।", "हाँ, सही है।", "सही है।", "ठीक है।", "जी हाँ।", "हाँ ।"):
        assert is_affirmative(ok), ok
    for no in ("नहीं।", "नहीं, सही है।", "Sunita ji ko 1 litre tel udhaar।"):
        assert not is_affirmative(no), no


def test_restaging_after_unconfirmed_draft_is_not_a_duplicate(e):
    a = e.stage_credit_sale("Sunita Sharma", "tel", 1)
    b = e.stage_credit_sale("Sunita Sharma", "tel", 1)          # agent re-stages after a failed confirm
    assert not b["flags"]["duplicate"] and b["state"] == "VALIDATED"
    assert e.confirm(b["txn_id"], b["version"], "हाँ।", "k-dev")["state"] == "COMMITTED"
    c = e.stage_credit_sale("Sunita Sharma", "tel", 1)          # now a real duplicate of a committed entry
    assert c["flags"]["duplicate"]


def test_tap_gate_opens_only_when_screen_reports_display(e):
    r = e.stage_credit_sale("Murugan", "arisi", 1)
    assert e.confirm_tap(r["txn_id"], r["version"])["error"] == "not_read_back"       # staged, not yet displayed
    assert e.mark_readback(r["txn_id"], r["version"] + 1)["ok"] is False              # wrong version
    assert e.mark_readback("T-NOPE", 1)["ok"] is False
    assert e.mark_readback(r["txn_id"], r["version"])["ok"] is True
    r2 = e.stage_credit_sale("Murugan", "arisi", 2, txn_id=r["txn_id"])               # edited: new version, new read-back
    assert e.confirm_tap(r["txn_id"], r2["version"])["error"] == "not_read_back"
    assert e.mark_readback(r["txn_id"], r2["version"])["ok"] is True
    assert e.confirm_tap(r["txn_id"], r2["version"])["state"] == "COMMITTED"


def test_duplicate_override_needs_clear_record_again():
    from app.tools import duplicate_override_ok
    assert duplicate_override_ok("Haan, dobara likho")
    assert duplicate_override_ok("हाँ दोबारा")
    assert not duplicate_override_ok("Haan, yeh galti se dusri entry hai")
    assert not duplicate_override_ok("nahi, mat likho")
    assert not duplicate_override_ok("இல்லை வேண்டாம்")
    assert not duplicate_override_ok("")


def test_duplicate_override_rejects_plain_sale_sentence_and_substrings():
    from app.tools import duplicate_override_ok
    assert not duplicate_override_ok("Sunita ji ko 1 L tel udhaar.")
    assert not duplicate_override_ok("Kya ye duplicate hai?")
    assert not duplicate_override_ok("book")           # 'ok' inside a word is not a yes
    assert duplicate_override_ok("ok")


def test_model_cannot_force_duplicate_with_flag(e):
    ctx = Session()
    a = e.stage_credit_sale("Sunita Sharma", "tel", 1)
    e.confirm(a["txn_id"], a["version"], "haan", "kd1")
    ctx.last_user_transcript = "Sunita ji ko 1 L tel udhaar."          # plain sale sentence, not "record again"
    r = dispatch(e, "stage_credit_sale", {"customer": "Sunita Sharma", "item": "tel", "quantity": 1,
                                          "allow_duplicate": True}, ctx)
    assert r["flags"]["duplicate"] and r["state"] == "DRAFT"
