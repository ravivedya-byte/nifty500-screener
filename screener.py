"""
NSE Investment Screener  v3.0
Changes from v2.9:
  FIX 1  FCF/PAT: FCF = CFO - capex (capex derived from fixed assets, CWIP and
         depreciation) instead of CFO + total investing cash flow. Ratio is
         sum(FCF)/sum(PAT) over the last 5 years instead of a mean of yearly
         ratios, which blew up in years with tiny profits.
  FIX 2  AI failures: API errors return verdict ERROR, never FAIL. Errored
         stocks go back into the queue (up to MAX_AI_ATTEMPTS) instead of being
         marked assessed and skipped forever. Credit/auth errors stop retries
         for the run and send one Telegram ops alert.
  FIX 3  Promoter pledge: missing data is labelled "unverified" and raised as
         a soft flag, instead of being shown as "0% (nil)".
  NEW    AI_PROVIDER = anthropic | copilot | off. "copilot" writes
         copilot_review_queue.md for a Copilot scheduled task, no API key needed.
  NEW    Atomic JSON writes (write to temp file, then rename).
Changes from v2.8:
  ISIN_MAP built from NSE equity CSV at startup
  BSE code lookup uses BSE search API + screener.in fallback
  Annual report fetched via ISIN (primary) or BSE code (fallback)
  All other logic unchanged
"""

import csv, io, json, logging, os, re, sys, time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
import yfinance as yf
try:
    from anthropic import Anthropic
except ImportError:  # optional when AI_PROVIDER != "anthropic"
    Anthropic = None
from bs4 import BeautifulSoup

import config as cfg

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger("screener")

NSE_EQUITY_URL   = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
NSE_NIFTY500_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
SCREENER_CONSOL  = "https://www.screener.in/company/{sym}/consolidated/"
SCREENER_ALONE   = "https://www.screener.in/company/{sym}/"
SCREENER_LINK    = "https://www.screener.in/company/{sym}/"
BSE_ANNUAL_API   = "https://api.bseindia.com/BseIndiaAPI/api/AnnualReport/w"

BSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0 Safari/537.36",
    "Referer":    "https://www.bseindia.com/",
    "Accept":     "application/json, text/plain, */*",
    "Origin":     "https://www.bseindia.com",
}

BFSI_KEYWORDS = {"bank","insurance","finance","financial services","nbfc",
    "asset management","capital markets","credit services","mortgage",
    "microfinance","housing finance","brokerage","wealth management","money market"}

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Referer": "https://www.screener.in/",
}

ALERTS_LOG_PATH      = "alerts_log.json"
WATCHLIST_LOG_PATH   = "watchlist_log.json"
NEAR_MISS_LOG_PATH   = "near_miss_log.csv"
PERFORMANCE_LOG_PATH = "performance_log.json"
AI_QUEUE_PATH        = "ai_queue.json"
AI_ASSESSMENTS_PATH  = "ai_assessments_log.json"

CRITERIA_META = {
    "Market Cap":       {"threshold": cfg.MIN_MARKET_CAP_CR,    "direction": "above"},
    "Debt / Equity":    {"threshold": cfg.MAX_DE_RATIO,          "direction": "below"},
    "ROE":              {"threshold": cfg.MIN_ROE,                "direction": "above"},
    "Revenue CAGR 5Y":  {"threshold": cfg.MIN_REVENUE_GROWTH_5Y, "direction": "above"},
    "Avg ROCE (3Y)":    {"threshold": cfg.MIN_ROCE_3Y_AVG,       "direction": "above"},
    "FCF / PAT":        {"threshold": cfg.MIN_FCF_TO_PAT,        "direction": "above"},
    "Promoter Holding": {"threshold": cfg.MIN_PROMOTER_HOLDING,  "direction": "above"},
    "Promoter Pledge":  {"threshold": cfg.MAX_PROMOTER_PLEDGE,   "direction": "below"},
    "PEG Ratio":        {"threshold": cfg.MAX_PEG_RATIO,         "direction": "below"},
}

Criterion = Dict[str, Any]

# Module-level ISIN map — populated once when NSE list is downloaded
ISIN_MAP: Dict[str, str] = {}


# ── Persistence ───────────────────────────────────────────────────────────────

def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path) as f: return json.load(f)
        except Exception as e: log.warning(f"Load {path}: {e}")
    return default

def save_json(path, data):
    tmp = f"{path}.tmp"
    try:
        d = os.path.dirname(path)
        if d: os.makedirs(d, exist_ok=True)
        with open(tmp, "w") as f: json.dump(data, f, indent=2, default=str)
        os.replace(tmp, path)  # atomic: a crash never leaves a half-written log
    except Exception as e:
        log.error(f"Save {path}: {e}")
        if os.path.exists(tmp): os.remove(tmp)


# ── Universe ──────────────────────────────────────────────────────────────────

def fetch_nse_all():
    global ISIN_MAP
    session = requests.Session()
    for url, label in [(NSE_EQUITY_URL,"NSE full"),(NSE_NIFTY500_URL,"Nifty500")]:
        try:
            session.get("https://www.nseindia.com",
                        headers={**HTTP_HEADERS,"Accept":"*/*"},timeout=10)
            time.sleep(1)
            resp = session.get(url,
                               headers={**HTTP_HEADERS,"Referer":"https://www.nseindia.com"},
                               timeout=15)
            resp.raise_for_status()
            df       = pd.read_csv(io.StringIO(resp.text))
            sym_col  = next((c for c in df.columns if "symbol" in c.lower()), None)
            isin_col = next((c for c in df.columns if "isin"   in c.lower()), None)
            if sym_col:
                syms = df[sym_col].dropna().str.strip().tolist()
                if isin_col:
                    ISIN_MAP = dict(zip(
                        df[sym_col].str.strip(),
                        df[isin_col].str.strip()
                    ))
                    log.info(f"Loaded {len(syms)} symbols + {len(ISIN_MAP)} ISINs ({label})")
                else:
                    log.info(f"Loaded {len(syms)} ({label}) — no ISIN column found")
                return syms
        except Exception as e:
            log.warning(f"{label}: {e}")
    try:
        from nsepython import nse_eq_symbols
        syms = nse_eq_symbols()
        log.info(f"nsepython: {len(syms)}")
        return syms
    except Exception as e:
        log.error(f"All universe fetches failed: {e}")
        return []


# ── Pass 1 ────────────────────────────────────────────────────────────────────

def _is_bfsi(sector, industry):
    return any(k in f"{sector} {industry}".lower() for k in BFSI_KEYWORDS)

def pass1_yfinance(symbols):
    survivors = []
    for i, sym in enumerate(symbols, 1):
        try:
            info = yf.Ticker(f"{sym}.NS").info
            if not info or not info.get("regularMarketPrice"): continue
            sector   = info.get("sector",   "") or ""
            industry = info.get("industry", "") or ""
            if _is_bfsi(sector, industry): continue
            mc_cr = (info.get("marketCap") or 0) / 1e7
            if mc_cr < cfg.MIN_MARKET_CAP_CR: continue
            pe = info.get("trailingPE") or info.get("forwardPE")
            if pe and (pe <= 0 or pe > 200): pe = None
            survivors.append({
                "symbol":        sym,
                "name":          info.get("longName", sym),
                "sector":        sector,
                "industry":      industry,
                "market_cap_cr": round(mc_cr, 1),
                "pe_yf":         round(pe, 2) if pe else None,
            })
            if i % 100 == 0:
                log.info(f"  Pass1: {i}/{len(symbols)} | {len(survivors)} alive")
            time.sleep(0.4)
        except Exception as e:
            log.debug(f"yf {sym}: {e}")
    log.info(f"Pass1: {len(survivors)}/{len(symbols)}")
    return survivors


# ── screener.in parsing ───────────────────────────────────────────────────────

def _soup_with_retry(sym, retries=3, backoff=4.0):
    for attempt in range(retries):
        for url in [SCREENER_CONSOL.format(sym=sym), SCREENER_ALONE.format(sym=sym)]:
            try:
                r = requests.get(url, headers=HTTP_HEADERS, timeout=15)
                if r.status_code == 200 and "company" in r.url:
                    return BeautifulSoup(r.text, "html.parser")
            except Exception as e:
                log.debug(f"Attempt {attempt+1} {sym}: {e}")
        if attempt < retries - 1:
            time.sleep(backoff * (2 ** attempt))
    log.warning(f"Cannot fetch {sym}")
    return None

def _num(text):
    if not text: return None
    t = re.sub(r"[₹Rs,%\s]", "", str(text)).replace(",", "")
    t = re.sub(r"Cr\.?", "", t).strip()
    if "/" in t: t = t.split("/")[0].strip()
    try: return float(t)
    except: return None

def _fmt(val, suffix="", decimals=1, fallback="N/A"):
    if val is None: return fallback
    try:
        import math
        f = float(val)
        if math.isnan(f) or math.isinf(f): return fallback
        return f"{f:.{decimals}f}{suffix}"
    except: return fallback

def _parse_ratios(soup):
    out = {}
    box = soup.find(id="top-ratios")
    if not box: return out
    for li in box.find_all("li"):
        n = li.find(class_="name"); v = li.find(class_="number")
        if n and v:
            key = n.text.strip().rstrip("+").strip().lower()
            out[key] = v.text.strip()
    for alias in ["return on equity","roe","return on equity %","return on equity(%)"]:
        if alias in out: out["return on equity"] = out[alias]; break
    for alias in ["stock p/e","p/e","pe ratio","price to earnings"]:
        if alias in out: out["stock p/e"] = out[alias]; break
    for alias in ["debt to equity","d/e","debt/equity"]:
        if alias in out: out["debt to equity"] = out[alias]; break
    return out

def _parse_table(soup, section_id):
    data, years = {}, []
    sec = soup.find(id=section_id)
    if not sec: return data, years
    tbl = sec.find("table")
    if not tbl: return data, years
    thead = tbl.find("thead")
    if thead: years = [th.text.strip() for th in thead.find_all("th")][1:]
    tbody = tbl.find("tbody")
    if tbody:
        for tr in tbody.find_all("tr"):
            cells = tr.find_all("td")
            if not cells: continue
            row_name = cells[0].text.strip().rstrip("+").strip()
            if row_name:
                data[row_name] = {
                    years[i]: cells[i+1].text.strip().replace(",", "")
                    for i in range(min(len(years), len(cells)-1))
                }
    return data, years

def _parse_shareholding(soup):
    result = {"promoter_holding": None, "promoter_pledge": None, "promoter_trend": None}
    sec = soup.find(id="shareholding")
    if not sec: return result
    for tbl in sec.find_all("table"):
        tbody = tbl.find("tbody")
        if not tbody: continue
        for tr in tbody.find_all("tr"):
            cells = tr.find_all("td")
            if not cells: continue
            label = cells[0].text.strip().lower()
            vals  = [_num(c.text.strip()) for c in cells[1:] if c.text.strip()]
            vals  = [v for v in vals if v is not None]
            if not vals: continue
            if label == "promoters" or (label.startswith("promoter") and "pledge" not in label):
                result["promoter_holding"] = vals[-1]
                if len(vals) >= 2:
                    d = vals[-1] - vals[-2]
                    result["promoter_trend"] = (
                        "increasing" if d > 0.5 else "decreasing" if d < -0.5 else "stable"
                    )
            elif "pledge" in label or "pledged" in label:
                result["promoter_pledge"] = vals[-1]
    return result

def _series(table, years, *row_names):
    row = {}
    for name in row_names:
        if name in table: row = table[name]; break
    return [_num(row.get(y, "")) for y in years]

def _cagr(series, n=5):
    valid = [(i, v) for i, v in enumerate(series) if v is not None and v > 0]
    if len(valid) < 2: return None
    n = min(n, len(valid) - 1)
    start, end = valid[-(n+1)][1], valid[-1][1]
    if start <= 0: return None
    return ((end / start) ** (1 / n) - 1) * 100

def lookup_bse_code(sym: str, company_name: str,
                    soup: Optional[BeautifulSoup] = None) -> Optional[str]:
    """
    Look up BSE 6-digit code for a given NSE symbol.
    Method 1: BSE search API by NSE symbol, then by company name.
    Method 2: screener.in page links (fallback).
    """
    for query in [sym, company_name[:30]]:
        try:
            resp = requests.get(
                "https://api.bseindia.com/BseIndiaAPI/api/fetchComp/w",
                params={"strSearch": query, "industry": "0",
                        "segment": "Equity", "indexFlag": "0", "flag": ""},
                headers=BSE_HEADERS, timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list) and data:
                    for item in data:
                        code = (item.get("SCRIP_CD") or item.get("scripcode")
                                or item.get("ScripCode"))
                        if code and str(code).isdigit() and len(str(code)) == 6:
                            log.debug(f"BSE code {code} found via API for {sym}")
                            return str(code)
                if isinstance(data, dict):
                    for item in (data.get("Table") or data.get("data") or []):
                        code = (item.get("SCRIP_CD") or item.get("scripcode"))
                        if code and str(code).isdigit() and len(str(code)) == 6:
                            return str(code)
        except Exception as e:
            log.debug(f"BSE API search failed for {query}: {e}")
        time.sleep(0.5)

    if soup:
        try:
            for a in soup.find_all("a", href=True):
                if "bseindia.com" in a["href"]:
                    match = re.search(r"/(\d{6})(?:/|$)", a["href"])
                    if match:
                        return match.group(1)
            match = re.search(r"BSE[:\s#]+(\d{6})", soup.get_text())
            if match:
                return match.group(1)
        except Exception as e:
            log.debug(f"screener.in BSE extraction: {e}")

    return None

def _align(series, from_years, to_years):
    """Re-index a series onto another table's year columns (tables can differ)."""
    m = dict(zip(from_years, series))
    return [m.get(y) for y in to_years]


def compute_fcf_to_pat(cfo, pat, fixed_assets, cwip, depreciation,
                       cfi, years=5, min_years=3):
    """
    FCF / PAT over the last `years` years, as sum(FCF) / sum(PAT).

    capex_t = (FixedAssets_t - FixedAssets_t-1) + (CWIP_t - CWIP_t-1) + Dep_t
    FCF_t   = CFO_t - max(capex_t, 0)

    Why not CFO + CFI (v2.9)? Investing cash flow also includes buying mutual
    funds, FDs and other treasury investments, so cash-rich companies that park
    surplus cash were wrongly penalised.

    Falls back to CFO + CFI only when the balance-sheet rows are missing, and
    reports which method was used. All inputs are aligned to the cash-flow years.
    """
    n = len(cfo)
    fcf_sum = pat_sum = 0.0
    used = 0
    for i in range(max(1, n - years), n):
        o, p = cfo[i], pat[i]
        fa, fa0 = fixed_assets[i], fixed_assets[i - 1]
        cw, cw0 = (cwip[i] or 0), (cwip[i - 1] or 0)
        dep = depreciation[i]
        if o is None or p is None or fa is None or fa0 is None or dep is None:
            continue
        capex = max((fa - fa0) + (cw - cw0) + dep, 0.0)
        fcf_sum += o - capex
        pat_sum += p
        used += 1
    if used >= min_years and pat_sum > 0:
        return round(fcf_sum / pat_sum, 2), "cfo_minus_capex"

    # Fallback: v2.9 proxy, but sum-based so one tiny-profit year cannot dominate
    pairs = [(o, fi, p) for o, fi, p in zip(cfo[-years:], cfi[-years:], pat[-years:])
             if o is not None and fi is not None and p is not None]
    if len(pairs) >= min_years:
        ps = sum(p for _, _, p in pairs)
        if ps > 0:
            return round(sum(o + fi for o, fi, _ in pairs) / ps, 2), "cfo_plus_cfi_fallback"
    return None, "unavailable"


def get_fundamentals(sym):
    page = _soup_with_retry(sym)
    if not page: return None

    ratios     = _parse_ratios(page)
    pl, pl_yrs = _parse_table(page, "profit-loss")
    bs, bs_yrs = _parse_table(page, "balance-sheet")
    cf, cf_yrs = _parse_table(page, "cash-flow")
    holding    = _parse_shareholding(page)

    sales   = _series(pl, pl_yrs, "Sales")
    net_p   = _series(pl, pl_yrs, "Net Profit")
    eps     = _series(pl, pl_yrs, "EPS in Rs")
    op_prof = _series(pl, pl_yrs, "Operating Profit")
    equity  = _series(bs, bs_yrs, "Equity Capital")
    reserv  = _series(bs, bs_yrs, "Reserves")
    borrow  = _series(bs, bs_yrs, "Borrowings")
    inv     = _series(bs, bs_yrs, "Inventories", "Inventory")
    debtor  = _series(bs, bs_yrs, "Debtors", "Trade Receivables", "Accounts Receivable")
    cfo     = _series(cf, cf_yrs, "Cash from Operating Activity", "Operating Activity")
    cfi     = _series(cf, cf_yrs, "Cash from Investing Activity", "Investing Activity")
    fixed_a = _series(bs, bs_yrs, "Fixed Assets", "Net Block")
    cwip    = _series(bs, bs_yrs, "CWIP", "Capital Work in Progress")
    deprec  = _series(pl, pl_yrs, "Depreciation")

    roce_hist = []
    for o, e, r, b in zip(op_prof, equity, reserv, borrow):
        if o is not None and e is not None:
            cap = (e or 0) + (r or 0) + (b or 0)
            roce_hist.append(round((o / cap) * 100, 1) if cap > 0 else None)
        else:
            roce_hist.append(None)
    roce_valid  = [v for v in roce_hist[-3:] if v is not None]
    roce_3y_avg = round(sum(roce_valid) / len(roce_valid), 1) if roce_valid else None

    opm_hist = []
    for o, s in zip(op_prof, sales):
        if o is not None and s and s > 0:
            opm_hist.append(round((o / s) * 100, 1))
        else:
            opm_hist.append(None)
    opm_recent = [v for v in opm_hist[-3:] if v is not None]
    margin_contracting = (
        len(opm_recent) >= 3
        and sum(1 for i in range(1, len(opm_recent)) if opm_recent[i] < opm_recent[i-1]) >= 2
    )

    de = _num(ratios.get("debt to equity", ""))
    if de is None:
        b_lat = next((v for v in reversed(borrow) if v is not None), None)
        e_lat = next((v for v in reversed(equity) if v is not None), None)
        r_lat = next((v for v in reversed(reserv) if v is not None), None)
        if b_lat is not None and e_lat is not None:
            eq_total = (e_lat or 0) + (r_lat or 0)
            de = round(b_lat / eq_total, 2) if eq_total > 0 else None

    eps_g5 = _cagr(eps,    5)
    rev_g5 = _cagr(sales,  5)
    rev_g3 = _cagr(sales,  3)
    inv_g3 = _cagr(inv,    3)
    rec_g3 = _cagr(debtor, 3)

    inv_ratio = (
        round(inv_g3 / rev_g3, 2)
        if inv_g3 is not None and rev_g3 and rev_g3 > 0 else None
    )
    rec_ratio = (
        round(rec_g3 / rev_g3, 2)
        if rec_g3 is not None and rev_g3 and rev_g3 > 0 else None
    )
    fcf_to_pat, fcf_method = compute_fcf_to_pat(
        cfo, _align(net_p, pl_yrs, cf_yrs),
        _align(fixed_a, bs_yrs, cf_yrs), _align(cwip, bs_yrs, cf_yrs),
        _align(deprec, pl_yrs, cf_yrs), cfi)

    pe  = _num(ratios.get("stock p/e", ""))
    peg = round(pe / eps_g5, 2) if pe and eps_g5 and eps_g5 > 0 else None

    name_el  = page.find("h1")
    about_el = page.find(id="about")

    # Look up BSE code
    name_el_text = name_el.text.strip() if name_el else sym
    bse_code = lookup_bse_code(sym, name_el_text, page)

    return {
        "company_name":      name_el_text,
        "about":             about_el.get_text(" ", strip=True)[:2000] if about_el else "",
        "bse_code":          bse_code,
        "roe":               _num(ratios.get("return on equity", "")),
        "de_ratio":          de,
        "pe_ratio":          pe,
        "peg_ratio":         peg,
        "eps_growth_5y":     round(eps_g5, 1) if eps_g5 else None,
        "revenue_growth_5y": round(rev_g5, 1) if rev_g5 else None,
        "roce_3y_avg":       roce_3y_avg,
        "roce_history":      roce_hist[-6:],
        "fcf_to_pat":        fcf_to_pat,
        "fcf_method":        fcf_method,
        "promoter_holding":  holding["promoter_holding"],
        "promoter_pledge":   holding["promoter_pledge"],
        "promoter_trend":    holding["promoter_trend"],
        "inventory_ratio":   inv_ratio,
        "receivables_ratio": rec_ratio,
        "margin_contracting":margin_contracting,
        "_sales_cr":         [round(v, 0) if v else None for v in sales[-5:]],
        "_eps":              eps[-5:],
        "_roce":             roce_hist[-5:],
        "_opm":              opm_hist[-3:],
    }


# ══════════════════════════════════════════════════════════════════════════════
# BSE ANNUAL REPORT PIPELINE
# ══════════════════════════════════════════════════════════════════════════════

def fetch_annual_report_url(bse_code: str) -> Optional[str]:
    """Query BSE API by BSE code to get latest annual report PDF URL."""
    try:
        resp = requests.get(
            BSE_ANNUAL_API,
            params={"scripcode": bse_code, "type": "EQ", "pageno": "1"},
            headers=BSE_HEADERS,
            timeout=15,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, list) or not data:
            return None
        entry = data[0]
        for field in ["ATTACHMENT", "FILE_PATH", "PDF_PATH", "DOCUMENT_PATH", "Link"]:
            url = entry.get(field, "")
            if url and "http" in url:
                return url
    except Exception as e:
        log.debug(f"BSE annual report API (code) failed: {e}")
    return None


def get_annual_report_context(sym: str,
                              bse_code: Optional[str] = None) -> Dict[str, str]:
    """
    Full BSE annual report pipeline.
    Primary:  ISIN from NSE equity list -> BSE annual report API
    Fallback: BSE code -> BSE annual report API
    Returns extracted sections dict or empty dict on any failure.
    """
    isin = ISIN_MAP.get(sym)

    if not isin and not bse_code:
        log.info(f"  No ISIN or BSE code for {sym} — skipping annual report")
        return {}

    log.info(f"  Annual report lookup — ISIN: {isin or 'N/A'}  BSE: {bse_code or 'N/A'}")

    pdf_url = None

    # Primary: ISIN-based lookup
    if isin:
        try:
            resp = requests.get(
                BSE_ANNUAL_API,
                params={"isin": isin, "type": "EQ", "pageno": "1"},
                headers=BSE_HEADERS,
                timeout=15,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list) and data:
                    entry = data[0]
                    for field in ["ATTACHMENT", "FILE_PATH", "PDF_PATH",
                                  "DOCUMENT_PATH", "Link"]:
                        url = entry.get(field, "")
                        if url and "http" in url:
                            pdf_url = url
                            break
        except Exception as e:
            log.debug(f"ISIN BSE API failed for {sym}: {e}")

    # Fallback: BSE code lookup
    if not pdf_url and bse_code:
        pdf_url = fetch_annual_report_url(bse_code)

    if not pdf_url:
        log.info(f"  Annual report URL not found for {sym}")
        return {}

    log.info(f"  Annual report URL found — downloading PDF…")
    full_text = download_and_extract_pdf(pdf_url)
    if not full_text:
        log.info(f"  Could not extract text from PDF for {sym}")
        return {}

    sections = extract_ar_sections(full_text)
    log.info(f"  Sections extracted: {list(sections.keys())}")
    return sections


def download_and_extract_pdf(pdf_url: str, max_size_mb: int = 20) -> Optional[str]:
    """Download PDF and extract text via pdfplumber. Caps at max_size_mb."""
    try:
        import pdfplumber
        resp = requests.get(pdf_url, headers=BSE_HEADERS, timeout=45, stream=True)
        if resp.status_code != 200:
            log.debug(f"PDF download {resp.status_code}")
            return None

        content_length = int(resp.headers.get("Content-Length", 0))
        if content_length > max_size_mb * 1024 * 1024:
            log.warning(f"PDF too large ({content_length/1024/1024:.0f}MB), skipping")
            return None

        chunks = []
        downloaded = 0
        limit = max_size_mb * 1024 * 1024
        for chunk in resp.iter_content(chunk_size=65536):
            chunks.append(chunk)
            downloaded += len(chunk)
            if downloaded > limit:
                log.warning(f"PDF size cap reached at {max_size_mb}MB")
                break
        pdf_bytes = b"".join(chunks)

        full_text = ""
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            pages_to_read = min(len(pdf.pages), 100)
            for page in pdf.pages[:pages_to_read]:
                try:
                    text = page.extract_text()
                    if text:
                        full_text += text + "\n"
                except Exception:
                    continue

        log.info(f"  Extracted {len(full_text):,} chars from PDF")
        return full_text if full_text.strip() else None

    except ImportError:
        log.warning("pdfplumber not installed — skipping annual report")
        return None
    except Exception as e:
        log.debug(f"PDF extraction error: {e}")
        return None


def extract_ar_sections(full_text: str) -> Dict[str, str]:
    """Extract key sections from annual report text by keyword search."""
    sections: Dict[str, str] = {}
    lower = full_text.lower()

    # MD&A — 12,000 chars
    for pattern in [
        "management discussion and analysis",
        "management's discussion and analysis",
        "management discussion & analysis",
        "management discussion",
    ]:
        idx = lower.find(pattern)
        if idx != -1:
            sections["mda"] = full_text[idx:idx + 12000].strip()
            break

    # Auditor's Report — 4,000 chars
    for pattern in [
        "independent auditor's report",
        "independent auditors' report",
        "independent auditors report",
        "report of the independent auditor",
    ]:
        idx = lower.find(pattern)
        if idx != -1:
            sections["auditor"] = full_text[idx:idx + 4000].strip()
            break

    # Related Party Transactions — 3,000 chars
    for pattern in [
        "related party transactions",
        "transactions with related parties",
        "related party disclosures",
    ]:
        idx = lower.find(pattern)
        if idx != -1:
            sections["rpt"] = full_text[idx:idx + 3000].strip()
            break

    # Key Audit Matters — 2,000 chars
    for pattern in ["key audit matter", "critical audit matter"]:
        idx = lower.find(pattern)
        if idx != -1:
            sections["key_audit"] = full_text[idx:idx + 2000].strip()
            break

    return sections


# ── Quant Filter ──────────────────────────────────────────────────────────────

def _check(value, condition, label):
    return {"value": value, "pass": condition, "label": label}

def miss_pct(actual, criterion_key):
    meta = CRITERIA_META.get(criterion_key)
    if not meta or actual is None: return None
    threshold = meta["threshold"]; direction = meta["direction"]
    if threshold == 0: return None
    if direction == "above":
        return round(((threshold - actual) / abs(threshold)) * 100, 1)
    else:
        return round(((actual - threshold) / abs(threshold)) * 100, 1)

def quant_filter(data, basic):
    r = {}
    mc = basic["market_cap_cr"]
    r["Market Cap"] = _check(mc, mc >= cfg.MIN_MARKET_CAP_CR, f"Rs{mc:,.0f}Cr")
    de = data["de_ratio"]
    r["Debt / Equity"] = _check(
        de, de is not None and 0 <= de <= cfg.MAX_DE_RATIO,
        _fmt(de, decimals=2) if de is not None else "N/A")
    roe = data["roe"]
    r["ROE"] = _check(
        roe, roe is not None and roe >= cfg.MIN_ROE,
        _fmt(roe, "%") if roe is not None else "N/A")
    rg = data["revenue_growth_5y"]
    r["Revenue CAGR 5Y"] = _check(
        rg, rg is not None and rg >= cfg.MIN_REVENUE_GROWTH_5Y,
        _fmt(rg, "%") if rg is not None else "N/A")
    ra = data["roce_3y_avg"]
    r["Avg ROCE (3Y)"] = _check(
        ra, ra is not None and ra >= cfg.MIN_ROCE_3Y_AVG,
        _fmt(ra, "%") if ra is not None else "N/A")
    fp = data["fcf_to_pat"]
    r["FCF / PAT"] = _check(
        fp, fp is not None and fp >= cfg.MIN_FCF_TO_PAT,
        _fmt(fp, decimals=2) if fp is not None else "N/A")
    ph = data["promoter_holding"]
    r["Promoter Holding"] = _check(
        ph, ph is not None and ph >= cfg.MIN_PROMOTER_HOLDING,
        _fmt(ph, "%") if ph is not None else "N/A")
    pp = data["promoter_pledge"]
    # Screener.in's public page rarely exposes a pledge row, so None is the
    # norm. Fail-closed would empty the watchlist (all 34 v2.9 qualifiers had
    # None). Pass, but label honestly and raise a soft flag below.
    r["Promoter Pledge"] = _check(
        pp, pp is None or pp <= cfg.MAX_PROMOTER_PLEDGE,
        _fmt(pp, "%") if pp is not None else "Unverified")
    peg = data["peg_ratio"]
    r["PEG Ratio"] = _check(
        peg, peg is not None and peg <= cfg.MAX_PEG_RATIO,
        _fmt(peg, decimals=2) if peg is not None else "N/A")

    soft_flags = []
    if pp is None:
        soft_flags.append("Promoter pledge unverified (check NSE/BSE filings)")
    if data.get("fcf_method") == "cfo_plus_cfi_fallback":
        soft_flags.append("FCF/PAT uses investing-cash-flow fallback")
    ir = data["inventory_ratio"]
    if ir is not None and ir > cfg.MAX_INVENTORY_RATIO:
        soft_flags.append(f"Inventory growing {_fmt(ir, 'x', 2)} revenue")
    rr = data["receivables_ratio"]
    if rr is not None and rr > cfg.MAX_RECEIVABLES_RATIO:
        soft_flags.append(f"Receivables growing {_fmt(rr, 'x', 2)} revenue")
    if data.get("promoter_trend") == "decreasing":
        soft_flags.append(
            f"Promoter holding declining QoQ ({_fmt(data['promoter_holding'], '%')})"
        )
    if data.get("margin_contracting"):
        soft_flags.append("Operating margin contracting over last 3 years")

    return all(v["pass"] for v in r.values()), r, soft_flags

def classify_fails(criteria):
    real, data_f = [], []
    for k, v in criteria.items():
        if not v["pass"]:
            if v["label"] == "N/A":
                data_f.append((k, v["label"], None))
            else:
                gap = miss_pct(v["value"], k)
                real.append((k, v["label"], gap))
    return real, data_f


# ── AI Queue ──────────────────────────────────────────────────────────────────

def queue_add(sym, name, data, basic, criteria, soft_flags, ai_queue):
    pending_syms = [e["sym"] for e in ai_queue.get("pending", [])]
    if sym in ai_queue.get("assessed", {}) or sym in pending_syms:
        return False
    ai_queue.setdefault("pending", []).append({
        "sym":        sym,
        "name":       name,
        "date_added": date.today().strftime("%Y-%m-%d"),
        "data":       data,
        "basic":      basic,
        "criteria":   {
            k: {"value": v["value"], "pass": v["pass"], "label": v["label"]}
            for k, v in criteria.items()
        },
        "soft_flags": soft_flags,
    })
    return True

def queue_pop_next(ai_queue):
    pending = ai_queue.get("pending", [])
    if not pending: return None
    entry = pending.pop(0)
    ai_queue["pending"] = pending
    return entry

def queue_peek_next(ai_queue):
    pending = ai_queue.get("pending", [])
    return pending[0]["name"] if pending else None

def queue_mark_assessed(sym, ai_result, ai_queue):
    ai_queue.setdefault("assessed", {})[sym] = {
        "date_assessed": date.today().strftime("%Y-%m-%d"),
        **ai_result,
    }


# ── Claude AI Assessment ──────────────────────────────────────────────────────

FATAL_AI_MARKERS = ("credit balance", "invalid x-api-key", "authentication",
                    "permission", "401", "403")


def is_fatal_ai_error(err) -> bool:
    """Billing/auth errors: retrying won't help, stop for this run."""
    msg = str(err).lower()
    return any(m in msg for m in FATAL_AI_MARKERS)


def ai_error(err) -> Dict:
    """An operational failure. Never a FAIL verdict, never score 0."""
    return {"verdict": "ERROR", "score": None, "ar_used": False,
            "error": str(err)[:300], "fatal": is_fatal_ai_error(err),
            "snapshot": ""}


def _call_with_retry(fn, attempts=3, base_delay=4.0):
    """Exponential backoff for transient errors (timeouts, 429, 5xx)."""
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            if is_fatal_ai_error(e) or i == attempts - 1:
                raise
            delay = base_delay * (2 ** i)
            log.warning(f"  AI transient error ({e}); retry in {delay:.0f}s")
            time.sleep(delay)


def queue_requeue_failed(entry, ai_result, ai_queue, max_attempts):
    """Put an errored entry back in the queue instead of marking it assessed."""
    entry["attempts"] = entry.get("attempts", 0) + 1
    entry["last_error"] = ai_result.get("error", "")
    if entry["attempts"] >= max_attempts:
        ai_queue.setdefault("failed", {})[entry["sym"]] = entry
        log.warning(f"  {entry['sym']}: gave up after {entry['attempts']} attempts")
        return False
    ai_queue.setdefault("pending", []).append(entry)  # back of the line
    return True


def write_copilot_review_queue(ai_queue, path="copilot_review_queue.md", limit=5):
    """
    AI_PROVIDER=copilot: export the next stocks for a Copilot scheduled task.
    Keep this folder in OneDrive so Copilot can find the file.
    """
    pending = ai_queue.get("pending", [])[:limit]
    lines = [f"# Copilot review queue ({date.today():%Y-%m-%d})", "",
             f"{len(ai_queue.get('pending', []))} stocks pending. Next {len(pending)} below.", ""]
    for e in pending:
        d, b = e["data"], e["basic"]
        lines += [f"## {e['sym']}: {e['name']}",
                  f"- Sector: {b.get('sector')} / {b.get('industry')}",
                  f"- Market cap: Rs {b.get('market_cap_cr')} Cr",
                  f"- ROE {d.get('roe')}% | D/E {d.get('de_ratio')} | ROCE 3Y {d.get('roce_3y_avg')}%",
                  f"- Revenue CAGR 5Y {d.get('revenue_growth_5y')}% | FCF/PAT {d.get('fcf_to_pat')} ({d.get('fcf_method', 'n/a')})",
                  f"- Promoter {d.get('promoter_holding')}% | PEG {d.get('peg_ratio')}",
                  f"- Soft flags: {', '.join(e.get('soft_flags') or []) or 'none'}",
                  f"- About: {(d.get('about') or 'n/a')[:600]}", ""]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    log.info(f"  Copilot review queue written: {path} ({len(pending)} stocks)")


def ai_assess(sym: str, data: Dict, basic: Dict,
              ar_context: Optional[Dict] = None) -> Dict:
    """Build prompt with financials + annual report sections where available."""

    ar_block = ""
    if ar_context:
        parts = []
        if ar_context.get("mda"):
            parts.append(
                "MANAGEMENT DISCUSSION AND ANALYSIS "
                "(from latest annual report):\n" + ar_context["mda"]
            )
        if ar_context.get("auditor"):
            parts.append(
                "AUDITOR'S REPORT (extract):\n" + ar_context["auditor"]
            )
        if ar_context.get("key_audit"):
            parts.append(
                "KEY AUDIT MATTERS:\n" + ar_context["key_audit"]
            )
        if ar_context.get("rpt"):
            parts.append(
                "RELATED PARTY TRANSACTIONS (extract):\n" + ar_context["rpt"]
            )
        if parts:
            ar_block = (
                "\n\nANNUAL REPORT EXTRACTS "
                "(ground your assessment in what management actually said):\n"
                + "\n\n".join(parts)
            )
            log.info(f"  Annual report context: {len(ar_block):,} chars added to prompt")

    prompt = f"""You are writing a concise institutional research snapshot for a value investing publication.

COMPANY: {data['company_name']} (NSE: {sym})
SECTOR:  {basic['sector']} | INDUSTRY: {basic['industry']}
MARKET CAP: Rs{basic['market_cap_cr']:,.0f} Cr
ABOUT:   {data['about'] or 'Not available'}

FINANCIALS:
  ROE {data['roe']}% | D/E {data['de_ratio']} | P/E {data['pe_ratio']}
  Revenue CAGR 5Y {data['revenue_growth_5y']}% | ROCE 3Y avg {data['roce_3y_avg']}%
  FCF/PAT {data['fcf_to_pat']} | Promoter {data['promoter_holding']}% | PEG {data['peg_ratio']}{ar_block}

TONE RULES:
  Calm, restrained, institutional. No hype.
  Never use: multibagger, hidden gem, massive upside, guaranteed, no-brainer.
  Do not use " - " (dash between words) anywhere in your response.
  Prefer: appears, currently, suggests, may indicate, stands out.
  If annual report extracts are provided, reference specific details from
  management commentary or auditor observations where relevant.

WRITE A SNAPSHOT — two paragraphs, no headers, no bullet points:

  Paragraph 1: What the business does, where it operates, key products or
  services, primary customer base. If annual report available, use
  management's own language about business segments. 3-4 sentences.

  Paragraph 2: What stands out financially. Capital efficiency, cash
  generation, balance sheet, growth trajectory. If annual report available,
  reference specific management commentary on margins, capex, or risks.
  End with one observation about the longer-term question worth monitoring.
  3-4 sentences.

Return ONLY this JSON:
{{"score": <1-10>,
"verdict": "STRONG PASS|PASS|BORDERLINE|FAIL",
"ar_used": {bool(ar_context)},
"snapshot": "<two paragraphs separated by a blank line>"}}"""

    text = ""
    try:
        if Anthropic is None:
            raise RuntimeError("anthropic package not installed")
        resp = _call_with_retry(lambda: Anthropic(api_key=cfg.ANTHROPIC_API_KEY).messages.create(
            model="claude-sonnet-4-6", max_tokens=700,
            messages=[{"role": "user", "content": prompt}]))
        text = resp.content[0].text.strip()
        text = re.sub(r"```json?\s*", "", text).replace("```", "").strip()
        text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', text)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            text_fixed = re.sub(
                r'("snapshot"\s*:\s*")(.*?)("(?:\s*[},]))',
                lambda m: (
                    m.group(1)
                    + m.group(2).replace('\n', '\\n').replace('\r', '').replace('\t', ' ')
                    + m.group(3)
                ),
                text, flags=re.DOTALL,
            )
            return json.loads(text_fixed)
    except Exception as e:
        log.error(f"AI failed {sym}: {e}\n{text[:200]}")
        return ai_error(e)


# ── Links and Helpers ─────────────────────────────────────────────────────────

def screener_url(sym): return SCREENER_LINK.format(sym=sym)
def tg_link(display, url): return f"[{display}]({url})"
def sym_link(sym): return tg_link(sym, screener_url(sym))


# ── Watchlist Helpers ─────────────────────────────────────────────────────────

def get_previous_watchlist(wl_log, today_str):
    d = datetime.strptime(today_str, "%Y-%m-%d").date()
    for i in range(1, 8):
        prev = (d - timedelta(days=i)).strftime("%Y-%m-%d")
        if prev in wl_log: return wl_log[prev]
    return []

def get_days_on_watchlist(wl_log, sym, today_str):
    d = datetime.strptime(today_str, "%Y-%m-%d").date(); count = 0
    for i in range(365):
        dd = (d - timedelta(days=i)).strftime("%Y-%m-%d")
        if sym in wl_log.get(dd, []): count += 1
        elif count > 0: break
    return count

def get_entry_date(wl_log, sym, today_str):
    d = datetime.strptime(today_str, "%Y-%m-%d").date(); entry = None
    for i in range(365):
        dd = (d - timedelta(days=i)).strftime("%Y-%m-%d")
        if sym in wl_log.get(dd, []): entry = dd
        elif entry: break
    return entry

def get_30day_eligible(wl_log, reference_date):
    counts = {}
    for i in range(30):
        d = (reference_date - timedelta(days=i+1)).strftime("%Y-%m-%d")
        for sym in wl_log.get(d, []):
            counts[sym] = counts.get(sym, 0) + 1
    return counts


# ── Near-Miss Logging ─────────────────────────────────────────────────────────

def log_near_miss(sym, name, real_fails, date_str):
    exists = os.path.exists(NEAR_MISS_LOG_PATH)
    with open(NEAR_MISS_LOG_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(["date","symbol","name","failed_count","criterion","detail","miss_pct"])
        for criterion, detail, gap in real_fails:
            w.writerow([date_str, sym, name, len(real_fails), criterion, detail, gap or ""])

def get_weekly_near_misses(today):
    if not os.path.exists(NEAR_MISS_LOG_PATH): return []
    cutoff  = today - timedelta(days=7)
    results = {}
    try:
        with open(NEAR_MISS_LOG_PATH, "r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    rd  = datetime.strptime(row["date"], "%Y-%m-%d").date()
                    if rd < cutoff: continue
                    sym = row["symbol"]
                    if sym not in results or rd > datetime.strptime(
                        results[sym]["date"], "%Y-%m-%d"
                    ).date():
                        results[sym] = {
                            "date":         row["date"],
                            "symbol":       sym,
                            "name":         row["name"],
                            "failed_count": int(row["failed_count"]),
                            "criteria":     [],
                        }
                    gap = row.get("miss_pct", "")
                    results[sym]["criteria"].append(
                        (row["criterion"], row["detail"], float(gap) if gap else None)
                    )
                except Exception:
                    pass
    except Exception as e:
        log.warning(f"NM log: {e}")

    def sort_key(nm):
        gaps = [g for _, _, g in nm["criteria"] if g is not None]
        return min(gaps) if gaps else 999
    return sorted(results.values(), key=sort_key)


# ── Dedup ─────────────────────────────────────────────────────────────────────

def was_recently_alerted(sym, alerts_log):
    if sym not in alerts_log: return False
    try:
        last = datetime.strptime(alerts_log[sym], "%Y-%m-%d").date()
        return (date.today() - last).days < cfg.ALERT_COOLDOWN_DAYS
    except Exception:
        return False

def mark_alerted(sym, alerts_log, today_str):
    alerts_log[sym] = today_str


# ── SIP Tracker ───────────────────────────────────────────────────────────────

def _fetch_price(sym, target_date):
    try:
        ts = sym if sym.startswith("^") else f"{sym}.NS"
        h  = yf.Ticker(ts).history(
            start=target_date.strftime("%Y-%m-%d"),
            end=(target_date + timedelta(days=7)).strftime("%Y-%m-%d"),
        )
        return round(float(h["Close"].iloc[0]), 2) if not h.empty else None
    except Exception:
        return None

def _fetch_current_price(sym):
    try:
        ts = sym if sym.startswith("^") else f"{sym}.NS"
        h  = yf.Ticker(ts).history(period="5d")
        return round(float(h["Close"].iloc[-1]), 2) if not h.empty else None
    except Exception:
        return None

def calculate_monthly_sip(wl_log, perf_log, today):
    month_key = today.strftime("%Y-%m")
    if month_key in [e["month"] for e in perf_log.get("sip_entries", [])]:
        log.info(f"SIP done {month_key}"); return
    eligible = get_30day_eligible(wl_log, today)
    bp       = _fetch_price(cfg.BENCHMARK_TICKER, today)
    if not eligible:
        gp    = _fetch_price(cfg.GOLD_ETF_SYMBOL, today)
        entry = {
            "month": month_key, "date": today.strftime("%Y-%m-%d"),
            "type": "gold_fallback",
            "allocations": [{
                "symbol": cfg.GOLD_ETF_SYMBOL, "name": "GOLDBEES",
                "price_entry": gp,
                "shares": round(cfg.SIP_AMOUNT_INR / gp, 4) if gp else 0,
            }],
            "amount_per_stock":      cfg.SIP_AMOUNT_INR,
            "total_deployed":        cfg.SIP_AMOUNT_INR,
            "benchmark_price_entry": bp,
        }
    else:
        ae    = cfg.SIP_AMOUNT_INR / len(eligible)
        allocs = [
            {"symbol": s, "price_entry": p, "shares": round(ae / p, 4),
             "days_on_list": eligible[s]}
            for s in eligible
            for p in [_fetch_price(s, today)]
            if p and p > 0
        ]
        entry = {
            "month": month_key, "date": today.strftime("%Y-%m-%d"),
            "type": "stocks", "allocations": allocs,
            "amount_per_stock":      round(ae, 2),
            "total_deployed":        cfg.SIP_AMOUNT_INR,
            "benchmark_price_entry": bp,
        }
    perf_log.setdefault("sip_entries", []).append(entry)
    save_json(PERFORMANCE_LOG_PATH, perf_log)
    log.info(f"SIP recorded {month_key}")

def get_portfolio_performance(perf_log):
    results = []
    bc      = _fetch_current_price(cfg.BENCHMARK_TICKER)
    for entry in perf_log.get("sip_entries", []):
        res = {
            "month":          entry["month"],
            "date":           entry["date"],
            "type":           entry["type"],
            "total_deployed": entry["total_deployed"],
            "allocations":    [],
            "total_current":  0.0,
            "return_pct":     None,
            "bench_pct":      None,
            "alpha":          None,
        }
        be = entry.get("benchmark_price_entry")
        if be and bc:
            res["bench_pct"] = round(((bc - be) / be) * 100, 2)
        tc = 0.0
        for a in entry.get("allocations", []):
            cp = _fetch_current_price(a["symbol"])
            ep = a.get("price_entry")
            sh = a.get("shares", 0)
            if cp and ep and sh:
                cv = sh * cp
                res["allocations"].append({
                    **a, "price_current": cp,
                    "current_value": round(cv, 2),
                    "pct_change":    round(((cp - ep) / ep) * 100, 2),
                })
                tc += cv
            else:
                res["allocations"].append({**a, "price_current": None})
        if tc > 0:
            res["total_current"] = round(tc, 2)
            res["return_pct"]    = round(
                ((tc - entry["total_deployed"]) / entry["total_deployed"]) * 100, 2
            )
            if res["bench_pct"] is not None:
                res["alpha"] = round(res["return_pct"] - res["bench_pct"], 2)
        results.append(res)
    return results


# ── Telegram ──────────────────────────────────────────────────────────────────

def send_whatsapp(text):
    """Telegram removed (v3.1). Saves the message to email_digest.md, which
    the Copilot scheduled task includes in your email. A new run date
    starts a fresh file."""
    from datetime import date as _d
    today = _d.today().isoformat()
    header = f"# Screener digest ({today})"
    try:
        with open("email_digest.md", encoding="utf-8") as f:
            fresh = not f.readline().startswith(header)
    except FileNotFoundError:
        fresh = True
    with open("email_digest.md", "w" if fresh else "a", encoding="utf-8") as f:
        if fresh:
            f.write(header + "\n\n")
        f.write(text.strip() + "\n\n---\n\n")
    return True


def _send_telegram_legacy(text):
    url    = f"https://api.telegram.org/bot{cfg.TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks = []
    while len(text) > 4000:
        split_at = text.rfind("\n", 0, 4000)
        if split_at == -1: split_at = 4000
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")
    chunks.append(text)
    all_sent = True
    for chunk in chunks:
        try:
            r = requests.post(url, json={
                "chat_id":                  cfg.TELEGRAM_CHAT_ID,
                "text":                     chunk,
                "parse_mode":               "Markdown",
                "disable_web_page_preview": True,
            }, timeout=15)
            if r.status_code == 200:
                log.info("Telegram sent ✅")
            else:
                log.error(f"Telegram {r.status_code}: {r.text[:200]}")
                all_sent = False
            time.sleep(1)
        except Exception as e:
            log.error(f"Telegram failed: {e}")
            all_sent = False
    return all_sent


# ── Message Formatting ────────────────────────────────────────────────────────

def format_daily_summary(run_stats, today_wl, wl_log, today_str, ai_queue):
    ts             = datetime.now().strftime("%a, %d %b %Y")
    assessed_syms  = set(ai_queue.get("assessed", {}).keys())
    pending_syms   = [e["sym"] for e in ai_queue.get("pending", [])]
    pending_count  = len(pending_syms)
    assessed_count = len(assessed_syms)

    header = (
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"ALPHA WATCH  |  {ts}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Scanned:     {run_stats.get('total', 0):,}\n"
        f"Qualified:   {len(today_wl)}\n\n"
        f"Assessment Queue:  {pending_count} pending  |  {assessed_count} assessed"
    )

    if today_wl:
        wl_lines = []
        for sym in today_wl:
            if sym in assessed_syms:
                status = "✅ Assessed"
            elif sym in pending_syms:
                pos    = pending_syms.index(sym) + 1
                status = f"⏳ Queue #{pos}"
            else:
                status = "⏳ Queue"
            wl_lines.append(f"  {sym_link(sym):<30} {status}")
        wl_block = (
            f"\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📋 WATCHLIST  ({len(today_wl)} stocks)\n\n"
            + "\n".join(wl_lines)
        )
    else:
        wl_block = (
            f"\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📋 WATCHLIST\n  No stocks currently qualify"
        )

    # Longest Active — only if >7 days
    la_block = ""
    days_map = {sym: get_days_on_watchlist(wl_log, sym, today_str) for sym in today_wl}
    longest  = sorted(today_wl, key=lambda s: days_map.get(s, 0), reverse=True)
    if longest and days_map.get(longest[0], 0) > 7:
        la_lines = "\n".join(
            f"  {sym_link(s):<30} {days_map.get(s, 1)} days"
            for s in longest[:5]
        )
        la_block = (
            f"\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📈 LONGEST ACTIVE\n\n{la_lines}"
        )

    footer = (
        f"\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"The system prioritises:\n"
        f"Earnings quality  •  Free cash flow\n"
        f"Capital efficiency  •  Reasonable valuation\n"
        f"Long-term growth durability\n\n"
        f"Not investment advice  |  SEBI RA: {cfg.SEBI_RA_NUMBER}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )

    return f"{header}{wl_block}{la_block}{footer}"


def format_exit_notice(sym, name, real_fails, days, entry_date):
    if real_fails:
        criterion, actual_val, _ = real_fails[0]
        reason_line = f"{criterion} threshold ({actual_val})"
        if len(real_fails) > 1:
            others = ", ".join(k for k, _, __ in real_fails[1:])
            reason_line += f"\nAlso: {others}"
    else:
        reason_line = "criteria no longer met"

    return (
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"❌ WATCHLIST EXIT\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{name} ({sym})\n\n"
        f"Removed after breaching:\n"
        f"{reason_line}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )


def format_company_snapshot(entry, ai, next_name):
    sym        = entry["sym"]
    name       = entry["name"]
    data       = entry["data"]
    basic      = entry["basic"]
    criteria   = entry["criteria"]
    soft_flags = entry["soft_flags"]

    mc  = basic["market_cap_cr"]
    de  = data.get("de_ratio")
    roe = data.get("roe")
    rg  = data.get("revenue_growth_5y")
    fp  = data.get("fcf_to_pat")
    ph  = data.get("promoter_holding")
    pp  = data.get("promoter_pledge")
    peg = data.get("peg_ratio")
    ra  = data.get("roce_3y_avg")
    pe  = data.get("pe_ratio")

    pp_str = _fmt(pp, "%") if pp is not None else "0% (nil)"

    qual_lines = [
        f"• {'Market Cap':<22} Rs{mc:,.0f} Cr",
        f"• {'Debt / Equity':<22} {_fmt(de, decimals=2)}",
        f"• {'ROE':<22} {_fmt(roe, '%')}",
        f"• {'Revenue CAGR 5Y':<22} {_fmt(rg, '%')}",
        f"• {'FCF / PAT':<22} {_fmt(fp, decimals=2)}",
        f"• {'Promoter Holding':<22} {_fmt(ph, '%')}",
        f"• {'Promoter Pledge':<22} {pp_str}",
        f"• {'PEG Ratio':<22} {_fmt(peg, decimals=2)}",
        f"• {'ROCE (3Y avg)':<22} {_fmt(ra, '%')}",
    ]
    if pe:
        qual_lines.append(f"• {'P/E':<22} {_fmt(pe, decimals=1)}  (reference)")
    for sf in soft_flags:
        qual_lines.append(f"⚠️  {sf}")

    ar_note = "\n_(Assessment informed by latest annual report)_" if ai.get("ar_used") else ""

    tomorrow_block = ""
    if next_name:
        tomorrow_block = (
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Tomorrow's Snapshot:\n{next_name}\n\n"
        )

    substack_url = cfg.SUBSTACK_BASE_URL.rstrip("/")
    name_link    = tg_link(name.upper(), screener_url(sym))

    return (
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"COMPANY SNAPSHOT  |  {name_link}\n"
        f"NSE: {sym}  |  {basic.get('sector', '')}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"QUALIFIED ON\n\n"
        + "\n".join(qual_lines)
        + f"\n\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"SNAPSHOT{ar_note}\n\n"
        f"{ai.get('snapshot', 'Not available')}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{tomorrow_block}"
        f"Full research note:\n{substack_url}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Not a buy recommendation  |  SEBI RA: {cfg.SEBI_RA_NUMBER}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )


def format_weekly_report(today, wl_log, perf_results, weekly_nms):
    ts = today.strftime("%d %b %Y")

    if weekly_nms:
        ones = [nm for nm in weekly_nms if nm["failed_count"] == 1]
        twos = [nm for nm in weekly_nms if nm["failed_count"] == 2]

        def nm_line(nm):
            parts = []
            for criterion, detail, gap in nm["criteria"]:
                gap_str = f" (missed by {_fmt(gap, '%', 0)})" if gap is not None else ""
                parts.append(f"{criterion}: {detail}{gap_str}")
            return f"  {sym_link(nm['symbol']):<30} {',  '.join(parts)}"

        secs = []
        if ones:
            secs.append("Missed by 1 criterion:\n" + "\n".join(nm_line(nm) for nm in ones))
        if twos:
            secs.append("Missed by 2 criteria:\n" + "\n".join(nm_line(nm) for nm in twos))
        nb = (
            "NEAR-MISSES THIS WEEK\n"
            "_(sorted closest to qualifying first)_\n\n"
            + "\n\n".join(secs)
        )
    else:
        nb = "NEAR-MISSES THIS WEEK\n  None this week."

    if not perf_results:
        pb = "PAPER PORTFOLIO\n  No SIP entries yet."
    else:
        batches = []
        td = tc = 0.0
        for res in sorted(perf_results, key=lambda x: x["month"], reverse=True):
            al_lines = []
            for a in res.get("allocations", []):
                chg   = a.get("pct_change")
                chg_s = f"{chg:+.1f}%" if chg is not None else "pending"
                al_lines.append(
                    f"    {sym_link(a['symbol']):<30} "
                    f"Rs{a.get('price_entry', '?')} to Rs{a.get('price_current', '?')}  {chg_s}"
                )
            r   = res.get("return_pct")
            b   = res.get("bench_pct")
            al2 = res.get("alpha")
            rs  = f"{r:+.1f}%" if r is not None else "pending"
            vs  = (
                f"vs Nifty50: {b:+.1f}%  |  Alpha: {al2:+.1f}%"
                if b is not None and al2 is not None else "pending"
            )
            beat  = "✅" if al2 is not None and al2 >= 0 else "❌"
            btype = "Gold" if res["type"] == "gold_fallback" else "Stocks"
            batches.append(
                f"─ {res['month']}  ({btype})\n"
                + "\n".join(al_lines)
                + f"\n  Return: *{rs}*  {beat}\n  {vs}"
            )
            td += res.get("total_deployed", 0)
            tc += res.get("total_current") or res.get("total_deployed", 0)

        ar  = (tc - td) / td * 100 if td > 0 else 0
        m   = len(perf_results)
        gm  = sum(1 for r in perf_results if r["type"] == "gold_fallback")
        at  = (
            f"─ ALL-TIME ({m} month{'s' if m != 1 else ''})\n"
            f"  Deployed: Rs{td:,.0f}  |  Value: Rs{tc:,.0f}\n"
            f"  Return: {ar:+.1f}%  |  Gold months: {gm}/{m}"
        )
        pb = (
            f"PAPER PORTFOLIO\n"
            f"Rs{cfg.SIP_AMOUNT_INR/100_000:.0f}L SIP on 1st  |  Benchmark: Nifty 50\n\n"
            + "\n\n".join(batches)
            + "\n\n" + at
        )

    return (
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"WEEKLY REPORT  |  Sat, {ts}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{nb}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{pb}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Paper portfolio only. Not investment advice.\n"
        f"SEBI RA: {cfg.SEBI_RA_NUMBER}"
    )


# ── Website Data Export ───────────────────────────────────────────────────────

def write_data_files(today_wl: List[str], wl_log: Dict,
                     ai_queue: Dict, perf_log: Dict,
                     today_str: str, total_scanned: int) -> None:
    """
    Write JSON data files for the GitHub Pages website.
    Called at the end of every run. Files committed by GitHub Actions.
    """
    os.makedirs("data", exist_ok=True)
    os.makedirs("docs", exist_ok=True)

    assessed   = ai_queue.get("assessed", {})
    pending    = ai_queue.get("pending",  [])
    pending_syms = [e["sym"] for e in pending]

    # ── watchlist.json ────────────────────────────────────────────────────────
    stocks = []
    for entry in pending:
        sym  = entry["sym"]
        data = entry.get("data", {})
        basic= entry.get("basic", {})
        m    = data if data else {}
        stocks.append({
            "symbol":         sym,
            "name":           entry.get("name", sym),
            "sector":         basic.get("sector", ""),
            "market_cap_cr":  basic.get("market_cap_cr"),
            "date_added":     entry.get("date_added", today_str),
            "metrics": {
                "de_ratio":         m.get("de_ratio"),
                "roe":              m.get("roe"),
                "revenue_cagr_5y":  m.get("revenue_growth_5y"),
                "fcf_to_pat":       m.get("fcf_to_pat"),
                "promoter_holding": m.get("promoter_holding"),
                "promoter_pledge":  m.get("promoter_pledge") or 0,
                "peg_ratio":        m.get("peg_ratio"),
                "roce_3y_avg":      m.get("roce_3y_avg"),
                "pe_ratio":         m.get("pe_ratio"),
            }
        })

    # Also include assessed stocks that are still on watchlist
    for sym, ainfo in assessed.items():
        if sym in today_wl and sym not in pending_syms:
            # find data from ai_queue or use minimal info
            stocks.insert(0, {
                "symbol":        sym,
                "name":          ainfo.get("name", sym),
                "sector":        ainfo.get("sector", ""),
                "market_cap_cr": ainfo.get("market_cap_cr"),
                "date_added":    ainfo.get("date_assessed", today_str),
                "metrics":       ainfo.get("metrics", {}),
            })

    # Sort: assessed first, then by queue order
    def sort_key(s):
        sym = s["symbol"]
        if sym in assessed: return (0, sym)
        if sym in pending_syms: return (1, pending_syms.index(sym))
        return (2, sym)
    stocks.sort(key=sort_key)

    wl_out = {
        "last_updated":    today_str,
        "total_scanned":   total_scanned,
        "total_qualified": len(today_wl),
        "stocks":          stocks,
    }
    save_json("data/watchlist.json", wl_out)

    # ── assessments.json ──────────────────────────────────────────────────────
    assess_out = {}
    for sym, ainfo in assessed.items():
        assess_out[sym] = {
            "date_assessed": ainfo.get("date_assessed", ""),
            "score":         ainfo.get("score", 0),
            "verdict":       ainfo.get("verdict", ""),
            "snapshot":      ainfo.get("snapshot", ""),
            "ar_used":       ainfo.get("ar_used", False),
            "substack_url":  ainfo.get("substack_url", ""),
        }
    save_json("data/assessments.json", assess_out)

    # ── portfolio.json ────────────────────────────────────────────────────────
    save_json("data/portfolio.json", perf_log)

    log.info(f"Website data files written — {len(stocks)} stocks, "
             f"{len(assess_out)} assessments")


# ── Saturday Mode ─────────────────────────────────────────────────────────────

def run_weekly_report_only():
    today    = date.today()
    perf_log = load_json(PERFORMANCE_LOG_PATH, {"sip_entries": []})
    wl_log   = load_json(WATCHLIST_LOG_PATH,   {})
    log.info("Saturday mode — weekly report…")
    send_whatsapp(format_weekly_report(
        today, wl_log,
        get_portfolio_performance(perf_log),
        get_weekly_near_misses(today),
    ))
    log.info("Weekly report sent ✅")


# ── Main ──────────────────────────────────────────────────────────────────────

def run_ai_snapshot(ai_queue):
    """Assess one queued stock. Errors are re-queued, never recorded as FAIL."""
    entry = queue_pop_next(ai_queue)
    if not entry:
        return None
    sym, data, basic = entry["sym"], entry["data"], entry["basic"]
    ar_context = get_annual_report_context(sym, data.get("bse_code"))
    log.info(f"\nCompany Snapshot: {sym}…")
    ai = ai_assess(sym, data, basic, ar_context)

    if ai.get("verdict") == "ERROR":
        queue_requeue_failed(entry, ai, ai_queue, getattr(cfg, "MAX_AI_ATTEMPTS", 3))
        if ai.get("fatal"):
            send_whatsapp(
                "⚠️ *Screener ops alert*\nAI assessment is failing with a "
                f"billing/auth error. {sym} was re-queued, not rejected.\n"
                f"`{ai.get('error', '')[:150]}`")
        return ai

    queue_mark_assessed(sym, ai, ai_queue)
    send_whatsapp(format_company_snapshot(entry, ai, queue_peek_next(ai_queue)))
    log.info(f"  {sym}: {ai.get('verdict', '?')} ({ai.get('score', 0)}/10) "
             f"| annual report: {'yes' if ar_context else 'no'}")
    return ai


def main():
    mode = os.getenv("SCREENER_MODE", "screener").lower()
    if mode == "weekly_report":
        run_weekly_report_only()
        return

    today     = date.today()
    today_str = today.strftime("%Y-%m-%d")
    is_first  = today.day == 1

    log.info("=" * 60)
    log.info(f"NSE Screener v3.0  |  {today.strftime('%A, %d %b %Y')}")
    log.info("=" * 60)

    alerts_log = load_json(ALERTS_LOG_PATH,      {})
    wl_log     = load_json(WATCHLIST_LOG_PATH,   {})
    perf_log   = load_json(PERFORMANCE_LOG_PATH, {"sip_entries": []})
    ai_queue   = load_json(AI_QUEUE_PATH,        {"pending": [], "assessed": {}})

    if is_first:
        log.info("\nSIP Day…")
        calculate_monthly_sip(wl_log, perf_log, today)

    log.info("\nLoading NSE universe…")
    symbols = fetch_nse_all()
    if not symbols:
        log.error("No symbols."); sys.exit(1)
    log.info(f"  {len(symbols)} symbols  |  {len(ISIN_MAP)} ISINs in map")

    log.info(f"\nPass 1 ({len(symbols)} stocks)…")
    p1 = pass1_yfinance(symbols)
    if not p1:
        log.info("None survived."); return
    log.info(f"  {len(p1)} survived")

    prev_wl     = get_previous_watchlist(wl_log, today_str)
    prev_wl_set = set(prev_wl)
    p1_set      = {b["symbol"] for b in p1}

    exits_to_send = []
    for sym in prev_wl_set - p1_set:
        days  = get_days_on_watchlist(wl_log, sym, today_str)
        entry = get_entry_date(wl_log, sym, today_str)
        exits_to_send.append({
            "sym": sym, "name": sym,
            "real_fails": [("Pass 1", "Market cap or BFSI", None)],
            "days": days, "entry": entry,
        })

    log.info(f"\nPass 2 ({len(p1)} stocks)…")
    today_wl = []

    for idx, basic in enumerate(p1, 1):
        sym = basic["symbol"]
        log.info(f"  [{idx:>3}/{len(p1)}] {sym}…")
        try:
            data = get_fundamentals(sym)
            if not data:
                time.sleep(2.5); continue
            if not data["pe_ratio"] and basic.get("pe_yf"):
                data["pe_ratio"] = basic["pe_yf"]
                if data.get("eps_growth_5y") and data["eps_growth_5y"] > 0:
                    data["peg_ratio"] = round(
                        data["pe_ratio"] / data["eps_growth_5y"], 2
                    )

            passed, criteria, soft_flags = quant_filter(data, basic)
            real_fails, data_fails       = classify_fails(criteria)

            if passed:
                log.info(f"  ✅  {sym} (BSE: {data.get('bse_code') or 'N/A'}, "
                         f"ISIN: {ISIN_MAP.get(sym) or 'N/A'})")
                today_wl.append(sym)
                queue_add(sym, data["company_name"], data, basic,
                          criteria, soft_flags, ai_queue)
            else:
                if sym in prev_wl_set:
                    days  = get_days_on_watchlist(wl_log, sym, today_str)
                    entry = get_entry_date(wl_log, sym, today_str)
                    exits_to_send.append({
                        "sym": sym, "name": data["company_name"],
                        "real_fails": real_fails, "days": days, "entry": entry,
                    })
                    prev_wl_set.discard(sym)
                if real_fails and len(real_fails) <= cfg.NEAR_MISS_MAX_FAILS:
                    all_close = all(
                        gap is not None and gap <= cfg.NEAR_MISS_MAX_GAP_PCT
                        for _, _, gap in real_fails
                    )
                    if all_close:
                        log_near_miss(sym, data["company_name"], real_fails, today_str)
        except Exception as e:
            log.error(f"  Error {sym}: {e}")
        time.sleep(2.5)

    log.info(f"\n  Pass 2: {len(today_wl)} qualified")
    wl_log[today_str] = today_wl
    save_json(WATCHLIST_LOG_PATH, wl_log)

    # ── 1. ALPHA WATCH ────────────────────────────────────────────────────────
    run_stats = {"total": len(symbols), "pass1": len(p1), "pass2": len(today_wl)}
    send_whatsapp(format_daily_summary(
        run_stats, today_wl, wl_log, today_str, ai_queue
    ))

    # ── 2. WATCHLIST EXITS ────────────────────────────────────────────────────
    for ex in exits_to_send:
        send_whatsapp(format_exit_notice(
            ex["sym"], ex["name"], ex["real_fails"], ex["days"], ex["entry"]
        ))
        time.sleep(2)

    # ── 3. COMPANY SNAPSHOT with annual report ────────────────────────────────
    provider = getattr(cfg, "AI_PROVIDER", "anthropic").lower()
    if provider == "copilot":
        write_copilot_review_queue(ai_queue)
    elif provider == "anthropic" and ai_queue.get("pending"):
        run_ai_snapshot(ai_queue)
    elif not ai_queue.get("pending"):
        log.info("\nQueue empty — no snapshot today")

    save_json(AI_QUEUE_PATH,    ai_queue)
    save_json(ALERTS_LOG_PATH,  alerts_log)

    # Write website data files
    write_data_files(today_wl, wl_log, ai_queue, perf_log, today_str, len(symbols))

    log.info(f"\n{'='*60}\nDone. Watchlist: {len(today_wl)} stocks.\n{'='*60}\n")


if __name__ == "__main__":
    main()
