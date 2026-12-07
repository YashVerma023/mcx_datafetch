# MCX / Index Data Fetch

Per-minute underlying + ATM option data from Fyers: pick one or more MCX
commodities and/or NIFTY / BANKNIFTY / SENSEX, and a date, get the
underlying's OHLCV, the per-minute dynamic-ATM CE and PE OHLCV, and a
derived straddle (CE+PE) OHLCV — as charts in a dashboard, and as one
downloadable Excel workbook PER SYMBOL (select 3 symbols, get 3 .xlsx
downloads, each with every CE/PE/straddle sheet for that one symbol) plus
per-series CSVs.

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
| `mcx_fetch.py` | All Fyers logic: pacing, contract resolution (live vs expired path), candle fetching, dynamic-ATM/straddle assembly, the 10/day budget tracker. |
| `fyers_auth.py` | Daily token refresh / health check (adapted from 1DOR's own script). |
| `app.py` | Streamlit dashboard. |
| `fyers_credentials.json` | `client_id` / `secret_key` / `redirect_uri` (same Fyers app as 1DOR) + today's `access_token`. Gitignored — don't commit it. |
| `.fno_budget.json` | Today's expired-data call count. Auto-created/reset daily. |
