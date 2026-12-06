from fastapi.testclient import TestClient
from app.main import app, engine

c = TestClient(app)
PIN = {"X-Owner-Pin": "1234"}


def setup_function():
    engine.reset()


def test_pages_and_state():
    assert c.get("/").status_code == 200 and c.get("/dashboard").status_code == 200
    s = c.get("/api/state", headers=PIN).json()
    assert s["metrics"] == {"n": 0} and len(s["customers"]) == 4


def test_correction_scenario_commits_once_and_marks_sim():
    r = c.post("/api/demo/correction", headers=PIN).json()
    assert r["simulated"] and r["steps"][-1]["result"]["state"] == "COMMITTED"
    s = c.get("/api/state", headers=PIN).json()
    assert [x["balance"] for x in s["customers"] if x["id"] == "c1"] == [985]
    assert all(e["simulated"] for e in s["events"]) and s["metrics"] == {"n": 0}      # sim excluded from metrics
    assert s["reminders"][0]["status"] == "LOGGED"


def test_over_limit_flow_through_owner_api():
    r = c.post("/api/demo/over_limit", headers=PIN).json()
    txn = r["steps"][-1]["result"]["txn_id"]
    assert r["steps"][-1]["result"]["state"] == "PENDING_APPROVAL"
    assert len(c.get("/api/state", headers=PIN).json()["approvals"]) == 1
    d = c.post(f"/api/approvals/{txn}", json={"approve": True}, headers=PIN).json()
    assert d["state"] == "COMMITTED"
    assert c.post(f"/api/undo/{txn}", headers=PIN).json()["state"] == "REVERSED"


def test_tap_confirm_and_attempt_metrics():
    from app.tools import Session, dispatch
    ctx = Session()
    r = dispatch(engine, "stage_credit_sale", {"customer": "Murugan", "item": "arisi", "quantity": 2}, ctx)
    c.post(f"/api/readback_shown/{r['txn_id']}", json={"version": r["version"]}, headers=PIN)
    res = c.post(f"/api/confirm/{r['txn_id']}", json={"version": r["version"]}, headers=PIN).json()
    assert res["state"] == "COMMITTED"
    c.post("/api/attempts", json={"language": "ta", "noise": "shop", "first_audio_s": 0.9, "full_s": 7.0}, headers=PIN)
    assert c.get("/api/state", headers=PIN).json()["metrics"]["n"] == 1
    assert "first_audio_s" in c.get("/api/attempts.csv", headers=PIN).text


def test_owner_actions_need_pin():
    r = c.post("/api/demo/over_limit", headers=PIN).json()
    txn = r["steps"][-1]["result"]["txn_id"]
    assert c.post(f"/api/approvals/{txn}", json={"approve": True}).status_code == 401
    assert c.post(f"/api/approvals/{txn}", json={"approve": True}, headers={"X-Owner-Pin": "0000"}).status_code == 401
    assert c.post("/api/reset").status_code == 401
    assert c.post("/api/undo/T-X").status_code == 401
    assert c.post("/api/reset", headers=PIN).json()["ok"]


def test_attempt_ground_truth_and_demo_scenarios():
    a = c.post("/api/attempts", json={"language": "hi", "noise": "quiet", "scenario": "Normal", "test_no": 1,
                                      "first_audio_s": 1.5, "full_s": 9.0, "cost_inr": 1.8, "readback_ok": True},
                headers=PIN).json()
    assert c.patch(f"/api/attempts/{a['id']}", json={"result": "OK"}, headers=PIN).json()["ok"]
    assert c.patch(f"/api/attempts/{a['id']}", json={"result": "MAYBE"}, headers=PIN).status_code == 422
    m = c.get("/api/state", headers=PIN).json()["metrics"]
    assert m["verified_accuracy"] == 1.0 and m["readback_fidelity"] == 1.0 and m["cost_avg_inr"] == 1.8
    f = c.post("/api/demo/commit_failure", headers=PIN).json()["steps"]
    assert f[2]["result"]["ledger_entries"] == 0 and f[2]["result"]["balance_after_failure"] == f[2]["result"]["balance_before"]
    assert f[-1]["result"]["ledger_entries"] == 1 and f[3]["result"]["state"] == "COMMITTED"
    n = c.post("/api/demo/no_fake_yes", headers=PIN).json()["steps"]
    assert n[1]["result"]["error"] == "wait_for_user" and n[2]["result"]["error"] == "not_confirmed"
    assert c.post("/api/demo/payment", headers=PIN).json()["steps"][-1]["result"]["state"] == "COMMITTED"


def test_voice_ws_reports_not_configured():
    with c.websocket_connect("/ws/voice") as ws:
        assert "not configured" in ws.receive_text()


def test_evaluation_endpoints_need_pin_and_valid_values():
    assert c.post("/api/attempts", json={"language": "hi"}).status_code == 401
    assert c.patch("/api/attempts/1", json={"result": "OK"}).status_code == 401
    assert c.post("/api/attempts", json={"language": "hi", "result": "GREAT"}, headers=PIN).status_code == 422


def test_tap_confirm_needs_a_read_back_first():
    from app.tools import Session, dispatch
    engine.reset()
    ctx = Session()
    r = dispatch(engine, "stage_credit_sale", {"customer": "Murugan", "item": "arisi", "quantity": 1}, ctx)
    assert c.post("/api/confirm/T-NOPE", json={"version": 1}, headers=PIN).json()["error"] == "not_read_back"
    assert c.post(f"/api/confirm/{r['txn_id']}", json={"version": r["version"] + 1}, headers=PIN).json()["error"] == "not_read_back"
    # staging alone does not open the tap gate: the screen must report that the card was displayed
    assert c.post(f"/api/confirm/{r['txn_id']}", json={"version": r["version"]}, headers=PIN).json()["error"] == "not_read_back"
    assert c.post(f"/api/readback_shown/{r['txn_id']}", json={"version": r["version"] + 1}, headers=PIN).json()["ok"] is False
    assert c.post(f"/api/readback_shown/{r['txn_id']}", json={"version": r["version"]}, headers=PIN).json()["ok"] is True
    assert c.post(f"/api/confirm/{r['txn_id']}", json={"version": r["version"]}, headers=PIN).json()["state"] == "COMMITTED"


def test_wrong_pin_lockout():
    import app.main as m
    m._FAILS.clear()
    codes = [c.post("/api/reset", headers={"X-Owner-Pin": "0000"}).status_code for _ in range(6)]
    assert codes[:5] == [401] * 5 and codes[5] == 429
    assert c.post("/api/reset", headers=PIN).status_code == 429          # even the right PIN waits out the lockout
    m._FAILS.clear()
    assert c.post("/api/reset", headers=PIN).status_code == 200


def test_owner_pin_has_no_builtin_default(monkeypatch):
    import importlib
    import app.main as m
    monkeypatch.delenv("VAANIKHATA_OWNER_PIN", raising=False)
    monkeypatch.delenv("VAANIKHATA_LOCAL_DEMO", raising=False)
    importlib.reload(m)
    assert m.OWNER_PIN != "1234" and len(m.OWNER_PIN) == 6          # random, printed in the terminal
    monkeypatch.setenv("VAANIKHATA_LOCAL_DEMO", "1")
    importlib.reload(m)
    assert m.OWNER_PIN == "1234"                                      # only when explicitly asked for
    monkeypatch.setenv("VAANIKHATA_OWNER_PIN", "1234")
    monkeypatch.delenv("VAANIKHATA_LOCAL_DEMO")
    importlib.reload(m)


def test_business_data_needs_the_pin():
    assert c.get("/api/state").status_code == 401
    assert c.get("/api/attempts.csv").status_code == 401
    assert c.get("/api/state", headers=PIN).status_code == 200


def test_missing_pin_is_not_counted_as_a_wrong_guess():
    import app.main as m
    m._FAILS.clear()
    for _ in range(10):
        assert c.get("/api/state").status_code == 401                # a page polling with no PIN typed yet
    assert c.get("/api/state", headers=PIN).status_code == 200


def test_demo_and_http_confirm_are_off_unless_enabled_and_need_pin(monkeypatch):
    import importlib
    import app.main as m
    from fastapi.testclient import TestClient
    assert c.post("/api/demo/payment").status_code == 401                  # enabled, but no PIN
    assert c.post("/api/confirm/T-X", json={"version": 1}).status_code == 401
    assert c.post("/api/readback_shown/T-X", json={"version": 1}).status_code == 401
    monkeypatch.delenv("VAANIKHATA_ENABLE_DEMO", raising=False)
    importlib.reload(m)
    off = TestClient(m.app)
    try:
        assert off.get("/api/mode").json() == {"demo": False}
        for path in ("/api/demo/payment", "/api/confirm/T-X", "/api/readback_shown/T-X"):
            kw = {} if "demo" in path else {"json": {"version": 1}}
            assert off.post(path, headers=PIN, **kw).status_code == 404        # off, even with the right PIN
    finally:
        monkeypatch.setenv("VAANIKHATA_ENABLE_DEMO", "1")
        importlib.reload(m)
