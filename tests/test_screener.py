import json
import pytest
import screener as s
import repair_queue

# ── helpers ──────────────────────────────────────────────────────────────────
def good_data(**over):
    d = dict(de_ratio=0.3, roe=20.0, revenue_growth_5y=15.0, roce_3y_avg=25.0,
             fcf_to_pat=0.9, promoter_holding=60.0, promoter_pledge=0.0,
             peg_ratio=0.8, inventory_ratio=None, receivables_ratio=None,
             promoter_trend="stable", margin_contracting=False,
             fcf_method="cfo_minus_capex")
    d.update(over); return d

BASIC = {"symbol": "TEST", "market_cap_cr": 2000, "sector": "X", "industry": "Y"}

def crit(data, basic=BASIC):
    passed, criteria, flags = s.quant_filter(data, basic)
    return passed, criteria, flags

# ── FIX 1: FCF/PAT ───────────────────────────────────────────────────────────
def test_fcf_uses_capex_not_treasury_investments():
    # CFO 100/yr, PAT 100/yr, flat fixed assets, dep 20 -> capex 20, FCF 80
    # CFI is -150 because the company parks cash in mutual funds.
    n = 6
    v, m = s.compute_fcf_to_pat([100]*n, [100]*n, [500]*n, [0]*n, [20]*n, [-150]*n)
    assert m == "cfo_minus_capex" and v == 0.8   # v2.9 would have said -0.5

def test_fcf_counts_growth_capex():
    fa = [100, 150, 200, 250, 300, 350]          # +50/yr net block
    v, _ = s.compute_fcf_to_pat([100]*6, [100]*6, fa, [0]*6, [10]*6, [0]*6)
    assert v == 0.4                               # 100 - (50+10) = 40

def test_fcf_is_sum_based_not_mean_of_ratios():
    # One year with PAT 1 used to produce ratio 100 and dominate the mean
    pat = [100, 100, 100, 100, 1, 100]
    v, _ = s.compute_fcf_to_pat([100]*6, pat, [0]*6, [0]*6, [0]*6, [0]*6)
    assert v == round(500 / 401, 2)

def test_fcf_falls_back_when_balance_sheet_missing():
    v, m = s.compute_fcf_to_pat([100]*5, [100]*5, [None]*5, [None]*5, [None]*5, [-20]*5)
    assert m == "cfo_plus_cfi_fallback" and v == 0.8

def test_fcf_unavailable_with_losses():
    v, m = s.compute_fcf_to_pat([10]*5, [-5]*5, [None]*5, [None]*5, [None]*5, [0]*5)
    assert v is None and m == "unavailable"

def test_align_handles_different_year_columns():
    assert s._align([1, 2], ["Mar 2024", "Mar 2025"], ["Mar 2025", "Mar 2026"]) == [2, None]

# ── FIX 3: pledge ────────────────────────────────────────────────────────────
def test_missing_pledge_passes_but_is_flagged_and_labelled():
    passed, c, flags = crit(good_data(promoter_pledge=None))
    assert passed
    assert c["Promoter Pledge"]["label"] == "Unverified"
    assert any("pledge unverified" in f.lower() for f in flags)

def test_high_pledge_fails():
    passed, c, _ = crit(good_data(promoter_pledge=12.0))
    assert not passed and not c["Promoter Pledge"]["pass"]

# ── thresholds: exact boundaries pass, just outside fails ────────────────────
@pytest.mark.parametrize("key,ok,bad,crit_name", [
    ("roe", 15.0, 14.9, "ROE"),
    ("de_ratio", 1.0, 1.01, "Debt / Equity"),
    ("revenue_growth_5y", 10.0, 9.9, "Revenue CAGR 5Y"),
    ("roce_3y_avg", 18.0, 17.9, "Avg ROCE (3Y)"),
    ("fcf_to_pat", 0.75, 0.74, "FCF / PAT"),
    ("promoter_holding", 45.0, 44.9, "Promoter Holding"),
    ("peg_ratio", 1.0, 1.01, "PEG Ratio"),
])
def test_threshold_boundaries(key, ok, bad, crit_name):
    assert crit(good_data(**{key: ok}))[1][crit_name]["pass"]
    assert not crit(good_data(**{key: bad}))[1][crit_name]["pass"]

def test_negative_debt_equity_fails():
    assert not crit(good_data(de_ratio=-0.2))[1]["Debt / Equity"]["pass"]

def test_market_cap_boundary():
    assert crit(good_data(), {**BASIC, "market_cap_cr": 500})[1]["Market Cap"]["pass"]
    assert not crit(good_data(), {**BASIC, "market_cap_cr": 499})[1]["Market Cap"]["pass"]

# ── FIX 2: AI failure handling ───────────────────────────────────────────────
CREDIT_ERR = Exception("Error code: 400 - Your credit balance is too low")

def test_ai_error_is_never_fail():
    r = s.ai_error(CREDIT_ERR)
    assert r["verdict"] == "ERROR" and r["score"] is None and r["fatal"]

def test_transient_errors_are_not_fatal():
    assert not s.is_fatal_ai_error(Exception("Read timed out"))

def test_retry_recovers_from_transient(monkeypatch):
    monkeypatch.setattr(s.time, "sleep", lambda *_: None)
    calls = {"n": 0}
    def flaky():
        calls["n"] += 1
        if calls["n"] < 3: raise Exception("529 overloaded")
        return "ok"
    assert s._call_with_retry(flaky) == "ok" and calls["n"] == 3

def test_retry_stops_immediately_on_fatal(monkeypatch):
    monkeypatch.setattr(s.time, "sleep", lambda *_: None)
    calls = {"n": 0}
    def broke():
        calls["n"] += 1; raise CREDIT_ERR
    with pytest.raises(Exception): s._call_with_retry(broke)
    assert calls["n"] == 1

def _entry(sym="ABC"):
    return {"sym": sym, "name": sym, "data": good_data(company_name=sym, about="",
            pe_ratio=10, bse_code=None), "basic": BASIC, "criteria": {}, "soft_flags": []}

def test_snapshot_error_requeues_not_assessed(monkeypatch):
    sent = []
    monkeypatch.setattr(s, "send_whatsapp", lambda t: sent.append(t) or True)
    monkeypatch.setattr(s, "get_annual_report_context", lambda *a: None)
    monkeypatch.setattr(s, "ai_assess", lambda *a: s.ai_error(CREDIT_ERR))
    q = {"pending": [_entry()], "assessed": {}}
    s.run_ai_snapshot(q)
    assert "ABC" not in q["assessed"]
    assert q["pending"][0]["sym"] == "ABC" and q["pending"][0]["attempts"] == 1
    assert len(sent) == 1 and "ops alert" in sent[0]        # one alert, no fake snapshot

def test_gives_up_after_max_attempts():
    q = {"pending": [], "assessed": {}}
    e = _entry(); e["attempts"] = 2
    assert not s.queue_requeue_failed(e, s.ai_error(CREDIT_ERR), q, max_attempts=3)
    assert "ABC" in q["failed"] and not q["pending"]

def test_snapshot_success_marks_assessed(monkeypatch):
    monkeypatch.setattr(s, "send_whatsapp", lambda t: True)
    monkeypatch.setattr(s, "get_annual_report_context", lambda *a: None)
    monkeypatch.setattr(s, "format_company_snapshot", lambda *a: "msg")
    monkeypatch.setattr(s, "ai_assess", lambda *a: {"verdict": "PASS", "score": 7, "snapshot": "x"})
    q = {"pending": [_entry()], "assessed": {}}
    s.run_ai_snapshot(q)
    assert q["assessed"]["ABC"]["verdict"] == "PASS" and not q["pending"]

def test_copilot_queue_export(tmp_path):
    q = {"pending": [_entry("XYZ")], "assessed": {}}
    out = tmp_path / "q.md"
    s.write_copilot_review_queue(q, str(out))
    txt = out.read_text()
    assert "## XYZ" in txt and "FCF/PAT 0.9 (cfo_minus_capex)" in txt

# ── repair script: removes error verdicts, keeps genuine ones ────────────────
def test_repair_removes_only_error_verdicts():
    q = {"pending": [], "assessed": {
        "GOOD": {"verdict": "PASS", "score": 7, "reasoning": "solid"},
        "BAD1": {"verdict": "FAIL", "score": 0, "reasoning": "x"},
        "BAD2": {"verdict": "FAIL", "score": 3, "snapshot": "Assessment unavailable"},
        "REAL": {"verdict": "FAIL", "score": 3, "reasoning": "weak moat"}}}
    bad = repair_queue.repair(q)
    assert sorted(bad) == ["BAD1", "BAD2"]
    assert set(q["assessed"]) == {"GOOD", "REAL"}

def test_live_queue_has_no_error_verdicts():
    q = json.load(open("ai_queue.json"))
    assert not [k for k, v in q["assessed"].items() if repair_queue.is_poisoned(v)]

def test_atomic_save(tmp_path):
    p = tmp_path / "x.json"
    s.save_json(str(p), {"a": 1})
    assert json.load(open(p)) == {"a": 1} and not (tmp_path / "x.json.tmp").exists()
