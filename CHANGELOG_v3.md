# v3.0 changes

| # | Fix | Why it mattered |
|---|-----|-----------------|
| 1 | **FCF/PAT** = sum(CFO - capex) / sum(PAT) over 5 years. Capex = change in fixed assets + change in CWIP + depreciation. Falls back to CFO + CFI only if those rows are missing, and flags it. | v2.9 subtracted *all* investing cash flow, so buying mutual funds or FDs counted as capex. It also averaged yearly ratios, so one tiny-profit year could dominate (some qualifiers showed 6.9x to 10.5x). FCF/PAT is the #1 near-miss failure (1,472 logs), so this rule is the one most affected. |
| 2 | **AI errors** return `ERROR`, not `FAIL / 0`. Re-queued up to 3 times, transient errors retried with backoff, one Telegram ops alert on billing/auth failure. `repair_queue.py` cleans up history. | 16 of 27 "assessed" stocks (CEINSYS, GPTINFRA, HBLENGINE, POWERICA...) were fake FAILs from a credit error and were never assessed again. |
| 3 | **Promoter pledge**: missing data passes but is labelled "Unverified" and raised as a soft flag. | Pledge was missing for all 34 queued qualifiers, because Screener.in's public page doesn't show it. Failing those would empty the watchlist; calling it "0% (nil)" was misleading. |
| + | `AI_PROVIDER` = copilot / anthropic / off (default copilot). Atomic JSON writes. 27 offline tests. Anthropic is now an optional dependency. | |

Not yet re-run against live data: FCF values will change on the next run, so
expect watchlist membership to shift.
