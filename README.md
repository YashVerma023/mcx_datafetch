# MCX / Index Data Fetch

Per-minute underlying + ATM option data from Fyers: pick one or more MCX
commodities and/or NIFTY / BANKNIFTY / SENSEX, and a date, get the
underlying's OHLCV, the per-minute dynamic-ATM CE and PE OHLCV, and a
derived straddle (CE+PE) OHLCV — as charts in a dashboard, and as a single
**Download All** .zip (one .xlsx per symbol, plus a combined 1DOR-ready
premium workbook — see "Exporting to 1DOR" below) plus per-series CSVs.

NIFTY/BANKNIFTY/SENSEX work exactly like the MCX commodities, with one
difference worth knowing: for an OLD (expired-contract) date, there is no
way to pull the raw INDEX level itself that far back — Fyers' expired-data
API only serves expired CONTRACTS (futures/options), and a plain index has
no expiry to be "expired" from (confirmed live 03-12-2026). So on an old
date, the "Index" series for these three is that month's INDEX FUTURE
instead — a close, standard proxy for the index level, not the index
itself. For a recent date (still within the live contract's life), the
real index is used, exactly as expected.

## Running it

Double-click `run.bat`, or from a terminal:

```
run.bat
```

First run: creates `.venv`, installs `requirements.txt`, then walks you
through the Fyers login (opens a URL, you log in, paste back the redirect
URL) before starting the dashboard. Later runs: token already valid, so it
skips straight to `streamlit run app.py`.

The Fyers access token expires at 06:00 every morning — run `run.bat` again
each day before fetching.

Manual commands, if you need them directly:

```
.venv\Scripts\activate
python fyers_auth.py            # refresh today's token
python fyers_auth.py --check    # is the link healthy right now?
python fyers_auth.py --net      # can this machine reach Fyers at all?
streamlit run app.py
```

## What "dynamic ATM" means here

The ATM strike is re-picked every minute as the underlying's close moves —
not fixed once for the whole day. A volatile session can touch several
strikes; each one needs its own CE/PE fetch. The straddle series is just
the per-minute sum of whichever CE/PE pair was ATM at that minute — no
extra API call, pure arithmetic on data already fetched.

## Two different Fyers APIs, picked automatically

- **Recent dates** (the relevant month's contract hasn't expired yet): the
  plain `history` endpoint, paced to stay under Fyers' Standard-plan
  50-requests/minute cap. Cheap — a few extra strikes from a volatile day
  cost nothing meaningful.
- **Older dates** (contract already expired, delisted from the live chain):
  Fyers' separate "Expired F&O Data" APIs. This is the one with a real
  constraint:

  > **On the Standard plan, the actual candle-fetching call in that chain
  > (`fno_historical_data`) is capped at 10 requests per day — account-wide,
  > not per symbol.** Dynamic ATM across several strikes/commodities for an
  > old date can burn through that in one run. This app tracks usage in
  > `.fno_budget.json` and refuses new expired-path calls once today's 10
  > are spent, with a clear message, rather than failing confusingly
  > mid-fetch. The sidebar always shows how many are left today.

  Symbol/expiry *lookups* in that same chain (`expiry_dates`,
  `history_underlying_symbols`) are NOT capped this way — only the actual
  candle fetch is.

- Separately, the plain `history` endpoint itself only serves roughly the
  trailing 1 year of intraday (1-minute) data on the Standard plan — a date
  older than that automatically falls to the expired-data path above
  (which goes back much further, just metered at 10/day).

## Exporting to 1DOR (added 16-12-2026)

The **Download All** button's .zip always includes, alongside each symbol's
own .xlsx, a combined **`1DOR_premium_workbook_<date>.xlsx`** — one sheet
per fetched symbol (lowercase name), `time | premium`, built from the
already-fetched dynamic-ATM straddle's CLOSE (call + put combined, the same
quantity 1DOR's own `premium_fetcher.py` calls "Synthetic Premium"). Zero
extra Fyers calls. This file matches 1DOR's `index_io.read_index_sheets()`
shape exactly, so it drops straight into 1DOR's "premium workbook" upload
box — no reshaping, no changes needed on 1DOR's side.

Tick **"Also fetch whole-chain option volume for 1DOR"** in the sidebar
*before* clicking Fetch to also get a combined
**`1DOR_volume_workbook_<date>.xlsx`** in the same zip. This is a
deliberately different, much bigger number than the Straddle sheet's own
volume column: it sums traded quantity across **every strike** of the
option chain, matching 1DOR's existing "Index option volume" convention
(`fyer_code/volume_fetcher.py` there) rather than just the handful of ATM
strikes the underlying actually touched that day.

This is **slow and, on an old date, limited**:

- One extra paced Fyers call per CE+PE leg across the *whole* chain
  (often 40-100+ strikes) — roughly an extra minute per symbol on a recent
  (live-contract) date.
- On an already-expired contract, every one of those calls is an
  `fno_historical_data` call sharing the **same 10-calls/day account-wide
  budget** as everything else this tool fetches (see "Two different Fyers
  APIs" above). A full chain can burn through that almost immediately, so
  most genuinely old dates will come back with a **partial** volume total
  and a clear warning naming how many legs were missed — never a silently
  wrong full-looking number. Leave the checkbox off unless you specifically
  need this file; the per-symbol and premium exports never touch this
  budget.

Leave it unticked (the default) for a quick look at the charts, or when you
only need 1DOR's premium line.

## Shares the Fyers account with the 1DOR project

This project was seeded with the **same** Fyers app/account (`client_id`)
as the separate 1DOR project, by design — same account, same quotas.

**Do not run this dashboard and 1DOR's Streamlit app at the same time.**
Each one paces its own calls correctly in isolation, but the pacing only
coordinates calls *within one process* — it cannot see a second process
also calling Fyers, and Fyers enforces its limits per account, not per
process. Running two instances of the same app at once already caused
exactly this failure once (two terminals, each individually well-paced,
together blowing the account's 50/min cap) — running this tool alongside
1DOR is the same risk.

## Files

| File | Purpose |
| --- | --- |
| `mcx_fetch.py` | All Fyers logic: pacing, contract resolution (live vs expired path), candle fetching, dynamic-ATM/straddle assembly, whole-chain volume (for 1DOR export), the 10/day budget tracker. |
| `dor_export.py` | Pure (no Fyers calls) builders for the 1DOR-compatible premium/volume workbooks bundled into the Download All zip. |
| `fyers_auth.py` | Daily token refresh / health check (adapted from 1DOR's own script). |
| `app.py` | Streamlit dashboard. |
| `fyers_credentials.json` | `client_id` / `secret_key` / `redirect_uri` (same Fyers app as 1DOR) + today's `access_token`. Gitignored — don't commit it. |
| `.fno_budget.json` | Today's expired-data call count. Auto-created/reset daily. |
