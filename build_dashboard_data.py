"""
build_dashboard_data.py  (runs in GitHub Actions after screener.py)

Bundles everything the Copilot dashboard needs into one small file,
dashboard_data.json, so Power Automate only has to copy one file to OneDrive
and Copilot reads pre-computed numbers instead of large raw logs.
"""
import csv, json, os
from datetime import date


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


METRICS = ["roe", "de_ratio", "roce_3y_avg", "revenue_growth_5y", "fcf_to_pat",
           "fcf_method", "promoter_holding", "promoter_pledge", "peg_ratio", "pe_ratio"]


def data_checks(m):
    flags = []
    if (m.get("fcf_to_pat") or 0) > 5:
        flags.append("FCF/PAT above 5")
    if (m.get("roe") or 0) > 50:
        flags.append("ROE above 50%")
    peg = m.get("peg_ratio")
    if peg is not None and 0 <= peg < 0.1:
        flags.append("PEG below 0.1")
    return flags


def build():
    site = load("data/watchlist.json", {})
    queue = load("ai_queue.json", {"pending": [], "assessed": {}})
    wl_log = load("watchlist_log.json", {})

    run_dates = sorted(wl_log)
    latest = run_dates[-1] if run_dates else None
    prev = run_dates[-2] if len(run_dates) > 1 else None
    today_set = set(wl_log.get(latest, [])) if latest else set()
    prev_set = set(wl_log.get(prev, [])) if prev else set()

    # metrics for every stock we know about: pending queue entries carry full data
    details = {}
    for e in queue.get("pending", []):
        m = {k: e.get("data", {}).get(k) for k in METRICS}
        details[e["sym"]] = {
            "name": e.get("name"),
            "sector": e.get("basic", {}).get("sector"),
            "industry": e.get("basic", {}).get("industry"),
            "market_cap_cr": e.get("basic", {}).get("market_cap_cr"),
            "metrics": m,
            "criteria": e.get("criteria"),
            "soft_flags": e.get("soft_flags") or [],
            "ai": {"status": "PENDING"},
            "data_checks": data_checks(m),
        }
    for sym, a in queue.get("assessed", {}).items():
        d = details.setdefault(sym, {"name": a.get("company_name") or sym, "metrics": {},
                                     "soft_flags": [], "data_checks": []})
        d["ai"] = {"status": "ASSESSED", "verdict": a.get("verdict"), "score": a.get("score"),
                   "date": a.get("date_assessed"), "moat": a.get("moat_category"),
                   "summary": (a.get("snapshot") or a.get("reasoning") or "")[:600]}

    watchlist = []
    for s in site.get("stocks", []):
        sym = s.get("symbol")
        row = {"symbol": sym, "date_added": s.get("date_added"),
               "on_latest_run": sym in today_set}
        row.update(details.get(sym, {"name": s.get("name"), "metrics": s.get("metrics") or {},
                                     "soft_flags": [], "data_checks": [], "ai": {"status": "NONE"}}))
        watchlist.append(row)

    near = []
    if os.path.exists("near_miss_log.csv"):
        with open("near_miss_log.csv", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        hdr, body = rows[0], rows[1:]
        last = max((r[0] for r in body), default=None)
        for r in body:
            if r[0] == last and len(r) >= 6 and r[3] == "1":
                near.append({"date": r[0], "symbol": r[1], "name": r[2],
                             "failed_rule": r[4], "value": r[5],
                             "threshold_or_note": r[6] if len(r) > 6 else ""})

    out = {
        "generated": date.today().isoformat(),
        "last_run": site.get("last_updated"),
        "total_scanned": site.get("total_scanned"),
        "total_qualified": site.get("total_qualified"),
        "new_this_run": sorted(today_set - prev_set),
        "exits_this_run": sorted(prev_set - today_set),
        "pending_ai_reviews": len(queue.get("pending", [])),
        "completed_ai_reviews": len(queue.get("assessed", {})),
        "run_history": [{"date": d, "qualified": len(wl_log[d])} for d in run_dates],
        "watchlist": watchlist,
        "near_misses_latest_run": near,
        "portfolio": load("performance_log.json", {}),
        "rules": {"market_cap_cr": ">= 500", "de_ratio": "<= 1", "roe": ">= 15",
                  "roce_3y_avg": ">= 18", "revenue_growth_5y": ">= 10",
                  "fcf_to_pat": ">= 0.75", "promoter_holding": ">= 45",
                  "promoter_pledge": "<= 5", "peg_ratio": "<= 1"},
    }
    with open("dashboard_data.json", "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1, default=str)
    print(f"dashboard_data.json: {len(watchlist)} watchlist stocks, {len(near)} near misses")


if __name__ == "__main__":
    build()
