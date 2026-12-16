"""Per-minute MCX index + ATM option OHLCV from Fyers.

For one MCX commodity and one date, fetches:
  - the underlying future's 1-minute OHLCV for the whole session ("index")
  - the per-minute ATM strike's CE OHLCV and PE OHLCV (ATM is RE-PICKED every
    minute as the underlying's close moves between strikes, not fixed once
    for the day)
  - a derived "straddle" OHLCV, the per-minute sum of that minute's ATM CE
    and PE candles (open+open, high+high, low+low, close+close,
    volume+volume) — not a fourth API call, just arithmetic on the two
    already-fetched series.

Two different Fyers APIs back this, chosen automatically per date:

  LIVE PATH   — the relevant month's contract has not expired yet. Uses the
                plain `history` endpoint, paced at ~46 calls/min (see
                _FYERS_MIN_INTERVAL below). Cheap; a volatile day touching
                several strikes costs a handful of extra calls, no real
                constraint.

  EXPIRED PATH — the relevant month's contract has already expired (its
                option chain is delisted, so the live endpoints above cannot
                see it at all). Uses Fyers' separate "Expired F&O Data" APIs
                (expiry_dates -> history_underlying_symbols ->
                fno_historical_data). Confirmed live against this account
                03-12-2026. CRITICAL constraint, confirmed from Fyers' own
                docs (fyers.in/api-docs/v3/api/market-data/expired-fo-data/,
                "Plan limits"): on the Standard plan, `fno_historical_data`
                (the candle-fetching call in that chain — NOT the symbol/
                expiry lookups, which are unlimited) is capped at 10
                requests per DAY, account-wide — shared with anything else
                on this account that touches expired F&O data, including the
                1DOR project if it ever does. A dynamic-ATM day touching
                several strikes can burn through that in one run. This
                module tracks usage in a small state file (see
                _FNO_BUDGET_FILE) and refuses new expired-path calls once the
                daily 10 are spent, returning a clear reason rather than
                silently under-fetching or crashing. Decision confirmed with
                the desk 03-12-2026: keep dynamic ATM on the expired path
                too, and just stop cleanly at the cap rather than forcing a
                cheaper fixed-ATM fallback there.

Shares the SAME Fyers account/app as the separate 1DOR project (confirmed
with the desk 03-12-2026). The pacing lock below only coordinates calls
WITHIN this one process — it has no visibility into 1DOR running at the same
time in a different process, and vice versa. Fyers enforces its rate limits
per ACCOUNT, not per process. Do not run this tool and 1DOR's Streamlit app
at the same time; running two instances of the SAME app at once caused
exactly this problem once already (confirmed live 03-12-2026 — two terminals
running 1DOR's own app.py, each correctly paced on its own, together blew
the account's 50/min cap). See README.md.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("mcx_fetch")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Symbol universe
# ---------------------------------------------------------------------------

MCX_SYMBOLS = ("CRUDEOIL", "GOLD", "GOLDM", "NATURALGAS", "SILVER", "SILVERM")

_MCX_MONTH_CODE = {1: "JAN", 2: "FEB", 3: "MAR", 4: "APR", 5: "MAY", 6: "JUN",
                   7: "JUL", 8: "AUG", 9: "SEP", 10: "OCT", 11: "NOV", 12: "DEC"}


def _as_date(value) -> date:
    """Accept a date, datetime, or common string formats."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unrecognised date: {value!r}")


# ---------------------------------------------------------------------------
# Credentials (ported from 1DOR's marketdata.py — same conventions, so a
# token issued by fyers_auth.py in this project reads back exactly the same
# way the 1DOR one does)
# ---------------------------------------------------------------------------

FYERS_CREDENTIALS_FILE = os.path.join(SCRIPT_DIR, "fyers_credentials.json")


def token_claims(token: str) -> dict:
    """The JWT payload, unverified, or {}. A plain base64 read — NOT a
    signature check, which only Fyers can do."""
    try:
        body = str(token).split(".")[1]
        body += "=" * (-len(body) % 4)
        return json.loads(base64.urlsafe_b64decode(body))
    except (IndexError, ValueError, TypeError):
        return {}


def token_kind(token: str) -> Optional[str]:
    """"access_token", "auth_code", or None if it cannot be read.

    The auth_code (single-use login voucher) and the access_token are two
    different JWTs that look alike. Pasting the code straight into
    access_token yields a token every API call rejects, confusingly."""
    return token_claims(token).get("sub") or None


def token_expiry(access_token: str) -> Optional[datetime]:
    """When the Fyers JWT stops working, or None if it cannot be read.

    Fyers tokens expire at 06:00 the following morning, not 24h after
    issue — reading the claim is the only way to say that honestly."""
    exp = token_claims(access_token).get("exp")
    return None if exp is None else datetime.fromtimestamp(exp)


def load_fyers_credentials(path: Optional[str] = None) -> dict:
    """{'client_id', 'access_token'}, or {} with the reason logged.

    A token is refused — not passed on to fail confusingly at the API —
    when it is the auth_code rather than the access token, or when it has
    expired."""
    path = path or FYERS_CREDENTIALS_FILE
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.error("fyers_credentials.json unreadable (%s)", exc)
        return {}
    creds = {k: str(data.get(k, "")).strip() for k in ("client_id", "access_token")}
    if not all(creds.values()):
        return {}
    if token_kind(creds["access_token"]) == "auth_code":
        logger.error("fyers_credentials.json holds the AUTH CODE, not the "
                     "access token — run `python fyers_auth.py`, which does "
                     "the exchange for you.")
        return {}
    expiry = token_expiry(creds["access_token"])
    if expiry and expiry <= datetime.now():
        logger.error("Fyers access_token expired at %s — run "
                     "`python fyers_auth.py`", expiry.strftime("%d-%m-%Y %H:%M"))
        return {}
    return creds


def make_client(creds: dict):
    """A fyersModel.FyersModel ready to call, or raises ValueError with a
    message fit to show the user directly."""
    from fyers_apiv3 import fyersModel
    try:
        # log_path="" per Fyers' own sample code -- otherwise the SDK writes
        # fyersApi.log/fyersRequests.log into this folder on every run.
        return fyersModel.FyersModel(client_id=creds["client_id"],
                                     token=creds["access_token"], is_async=False,
                                     log_path="")
    except Exception as exc:                                   # noqa: BLE001
        raise ValueError(f"Fyers client failed to start ({type(exc).__name__}: {exc})")


# ---------------------------------------------------------------------------
# Pacing — ported verbatim in spirit from 1DOR's marketdata.py (that
# implementation was tuned live against real rate-limit errors; no reason to
# redesign it here)
# ---------------------------------------------------------------------------

_FYERS_MIN_INTERVAL = 1.3          # ~46 calls/min, inside the 50/min Standard-plan ceiling
_FYERS_RETRIES = 5

_last_fyers_call = 0.0
_fyers_call_lock = threading.Lock()

# Fyers has used at least three different spellings for "you hit the rate
# limit" (HTTP 429, app code -429, app code -360) all with the same message
# shape — matched on the MESSAGE text, which has stayed stable, rather than
# chasing each new code number.
_RATE_LIMIT_CODES = {-360, -429, 429}
_RATE_LIMIT_WORDS = ("rate limit", "requests/second", "requests/minute",
                     "requests/day", "upgrade to prime")


def _is_rate_limit(resp: dict) -> bool:
    if resp.get("code") in _RATE_LIMIT_CODES:
        return True
    text = str(resp.get("message") or "").lower()
    return any(w in text for w in _RATE_LIMIT_WORDS)


def _throttled(call, *args) -> dict:
    """One Fyers Data-API call: globally paced, then retried past a real
    rate limit AND past one-off blips.

    The WHOLE attempt-and-retry sequence is one critical section (the lock
    is held across the 60s backoff sleep too), so a second concurrent call
    IN THIS PROCESS cannot slip in during that cooldown and draw another
    strike. This provides no protection against a SEPARATE process (see the
    module docstring) — only Fyers' own per-account limiter does."""
    global _last_fyers_call
    resp: dict = {}
    rate_limit_backoffs = 0
    with _fyers_call_lock:
        for attempt in range(_FYERS_RETRIES):
            wait_for_pace = _FYERS_MIN_INTERVAL - (time.monotonic() - _last_fyers_call)
            if wait_for_pace > 0:
                time.sleep(wait_for_pace)
            resp = call(*args) or {}
            _last_fyers_call = time.monotonic()
            if resp.get("s") != "error":
                return resp
            if _is_rate_limit(resp):
                rate_limit_backoffs += 1
                if rate_limit_backoffs > 2:
                    logger.error("fyers rate limit (code %s) hit again after "
                                 "backing off twice — stopping rather than "
                                 "risking an account-wide block", resp.get("code"))
                    return resp
                logger.warning("fyers rate limit (code %s: %s) — backing off "
                               "60s (%d/2)", resp.get("code"), resp.get("message"),
                               rate_limit_backoffs)
                time.sleep(60)
                continue
            wait = 2 ** attempt
            logger.warning("fyers error (code %s: %s) — retrying in %ss",
                           resp.get("code"), resp.get("message"), wait)
            time.sleep(wait)
        logger.error("fyers call still failing after %d retries (code %s: %s)",
                     _FYERS_RETRIES, resp.get("code"), resp.get("message"))
        return resp


def _paced_once(call, *args) -> dict:
    """One Fyers Data-API call: paced, same as _throttled(), but with NO
    retry on a non-rate-limit error — for resolve_mcx_underlying()'s
    candidate walk, where most candidates are EXPECTED to fail fast."""
    global _last_fyers_call
    with _fyers_call_lock:
        wait_for_pace = _FYERS_MIN_INTERVAL - (time.monotonic() - _last_fyers_call)
        if wait_for_pace > 0:
            time.sleep(wait_for_pace)
        resp = call(*args) or {}
        _last_fyers_call = time.monotonic()
        return resp


def _candles(resp: dict) -> List[list]:
    """Fyers history candles, deduplicated by timestamp, in time order.

    Fyers has been observed (confirmed in 1DOR 20-08-2026) to return the
    same session twice for some symbols on some days — the later copy for a
    given minute is the more complete one, so the last row for a timestamp
    wins."""
    by_time = {}
    for row in resp.get("candles") or []:
        if len(row) >= 6:
            by_time[row[0]] = row
    return [by_time[k] for k in sorted(by_time)]


# {(root, day): symbol or None}
_mcx_underlying_cache: Dict[Tuple[str, date], Optional[str]] = {}


def resolve_mcx_underlying(client, root: str, day: Optional[date] = None) -> Optional[str]:
    """The nearest CURRENTLY-listed MCX:<ROOT>{YY}{MMM}FUT symbol for one of
    MCX_SYMBOLS, or None if nothing in the next few months resolves.

    Only ever finds a symbol that is listed TODAY — used purely as an
    identifying "key" for the expiry/contract lookups in resolve_contract()
    below, never as the actual contract to fetch, since for a historical
    date the contract that was actually current THEN may since have
    expired (see the module docstring's LIVE vs EXPIRED split)."""
    day = _as_date(day) if day else date.today()
    cache_key = (root, day)
    if cache_key in _mcx_underlying_cache:
        return _mcx_underlying_cache[cache_key]
    resolved = None
    y, m = day.year, day.month
    for _ in range(4):
        candidate = f"MCX:{root}{str(y % 100).zfill(2)}{_MCX_MONTH_CODE[m]}FUT"
        resp = _paced_once(client.optionchain,
                           {"symbol": candidate, "strikecount": 1, "timestamp": ""})
        data = resp.get("data") or {}
        if resp.get("s") != "error" and (data.get("expiryData") or data.get("optionsChain")):
            resolved = candidate
            break
        m += 1
        if m > 12:
            m = 1
            y += 1
    _mcx_underlying_cache[cache_key] = resolved
    if resolved:
        logger.info("MCX %s: resolved underlying %s", root, resolved)
    else:
        logger.warning("MCX %s: no dated FUT symbol in the next few months "
                       "resolved against Fyers' optionchain", root)
    return resolved


# ---------------------------------------------------------------------------
# Expired-F&O-data daily budget — enforces the 10-calls/day Standard-plan
# cap on `fno_historical_data` ourselves, so a run fails with a clear
# message instead of a confusing mid-fetch API error, and so later runs
# today know how much is left. Persisted to a small JSON file since a
# Streamlit rerun/restart must not reset an already-spent budget.
# ---------------------------------------------------------------------------

_FNO_BUDGET_FILE = os.path.join(SCRIPT_DIR, ".fno_budget.json")
FNO_DAILY_CAP = 10
_fno_budget_lock = threading.Lock()


def _read_fno_budget() -> int:
    """Calls already used today against the expired-data cap."""
    today = date.today().isoformat()
    try:
        with open(_FNO_BUDGET_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return 0
    if data.get("date") != today:
        return 0
    return int(data.get("used", 0))


def fno_calls_remaining() -> int:
    """How many of today's 10 expired-data candle calls are left."""
    return max(0, FNO_DAILY_CAP - _read_fno_budget())


def _record_fno_call() -> None:
    """Count one `fno_historical_data` attempt against today's budget —
    recorded on every attempt, success or failure, since Fyers' own 10/day
    counter almost certainly works the same way (a quota on REQUESTS, not
    on successful ones)."""
    with _fno_budget_lock:
        used = _read_fno_budget() + 1
        tmp = _FNO_BUDGET_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"date": date.today().isoformat(), "used": used}, fh)
        os.replace(tmp, _FNO_BUDGET_FILE)
        logger.info("expired-data budget: %d/%d used today", used, FNO_DAILY_CAP)


# ---------------------------------------------------------------------------
# Index symbols — NIFTY/BANKNIFTY/SENSEX, alongside the MCX commodities.
#
# Unlike MCX, these have a real, static, evergreen underlying (the index
# itself never expires), confirmed live 03-12-2026 via the same symbols
# already proven in 1DOR's marketdata.py. But the regular `history()`
# endpoint still only serves roughly the trailing year of 1-minute data —
# for an older date, there is no way to pull raw INDEX candles at all
# (confirmed live 03-12-2026: `fno_historical_data` on "NSE:NIFTY50-INDEX"
# for an old date returns -50 "Invalid input" — that endpoint is
# documented as expired CONTRACTS only, and a plain index has no expiry to
# be "expired" FROM). So for an old date, the "Index" series for these
# three is the matching month's INDEX FUTURE instead (NIFTY/BANKNIFTY/
# SENSEX futures do expire, so they ARE valid `fno_historical_data`
# contracts) — a close, standard proxy for the index level, not the index
# itself. This mirrors MCX exactly, which has only ever had a futures-based
# underlying.
#
# Also unlike MCX: NIFTY and SENSEX currently list WEEKLY option expiries
# alongside monthly ones; BANKNIFTY currently lists monthly only (confirmed
# live 03-12-2026 — this has changed industry-wide before and may again).
# None of that needs special-casing here: the nearest listed expiry on/
# after target_date is used exactly as for MCX, and Fyers returns the real
# symbol string either way (weekly or monthly format) — this module never
# constructs an option symbol by hand, only the underlying FUT/index key.
INDEX_SYMBOLS = {
    "NIFTY": "NSE:NIFTY50-INDEX",
    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
    "SENSEX": "BSE:SENSEX-INDEX",
}

ALL_SYMBOLS = tuple(MCX_SYMBOLS) + tuple(INDEX_SYMBOLS)


# ---------------------------------------------------------------------------
# Contract resolution — picks LIVE vs EXPIRED path per the module docstring
# ---------------------------------------------------------------------------

@dataclass
class ContractInfo:
    root: str
    expiry: date
    path: str                                   # "live" or "expired"
    underlying_symbol: str                       # dated MCX FUT, or the static index/its FUT
    option_symbols: Dict[int, Dict[str, str]] = field(default_factory=dict)  # strike -> {"CE": sym, "PE": sym}
    underlying_candles: List[list] = field(default_factory=list)  # pre-fetched by the live probe, if any

    @property
    def strikes(self) -> List[int]:
        return sorted(k for k, v in self.option_symbols.items() if "CE" in v and "PE" in v)


def _day_payload(symbol: str, day: date) -> dict:
    return {"symbol": symbol, "resolution": "1", "date_format": "1",
           "range_from": day.isoformat(), "range_to": day.isoformat(), "cont_flag": "1"}


def _listed_expiries(chain_resp: dict) -> List[Tuple[date, str]]:
    """[(date, stamp), ...] sorted, from one optionchain response's
    expiryData — `stamp` is what a follow-up optionchain call needs in
    `timestamp` to get THAT specific expiry's strikes, as opposed to
    whichever one an empty timestamp happens to default to."""
    out = []
    for entry in (chain_resp.get("data") or {}).get("expiryData") or []:
        try:
            out.append((_as_date(str(entry["date"]).replace("-", "/")), entry.get("expiry") or ""))
        except (KeyError, ValueError):
            continue
    out.sort()
    return out


def _option_symbols_from_rows(rows: List[dict]) -> Dict[int, Dict[str, str]]:
    option_symbols: Dict[int, Dict[str, str]] = {}
    for row in rows:
        strike = row.get("strike_price")
        sym = row.get("symbol") or ""
        if strike in (None, -1) or not sym:
            continue
        slot = option_symbols.setdefault(int(round(strike)), {})
        if sym.endswith("CE"):
            slot["CE"] = sym
        elif sym.endswith("PE"):
            slot["PE"] = sym
    return option_symbols


def resolve_contract(client, root: str, target_date: date) -> Tuple[Optional[ContractInfo], Optional[str]]:
    """(ContractInfo, None) or (None, reason) for the contract that was/is
    current for `root` on `target_date` — root may be any of MCX_SYMBOLS or
    INDEX_SYMBOLS.

    The only thing that differs between the two kinds is how the lookup key
    symbol is obtained (a resolved dated MCX future vs. a static index
    symbol) — everything after that is identical, and is kept as ONE
    function rather than two near-duplicates on purpose: two separately
    maintained copies of this logic already diverged once by accident (see
    _resolve_from_key's docstring) and silently broke GOLD/GOLDM/SILVER/
    SILVERM, confirmed live 07-12-2026."""
    if root in INDEX_SYMBOLS:
        return _resolve_from_key(client, root, INDEX_SYMBOLS[root], target_date)
    if root in MCX_SYMBOLS:
        key_symbol = resolve_mcx_underlying(client, root)
        if not key_symbol:
            return None, f"{root}: no currently-listed contract to use as a lookup key"
        return _resolve_from_key(client, root, key_symbol, target_date)
    return None, f"{root}: not a recognised MCX or index symbol"


def _resolve_from_key(client, root: str, key_symbol: str,
                      target_date: date) -> Tuple[Optional[ContractInfo], Optional[str]]:
    """LIVE vs EXPIRED is decided EMPIRICALLY, not by comparing dates:
    `key_symbol` itself (NOT a symbol rebuilt from an options expiry's own
    month — that was the bug: GOLD/GOLDM/SILVER/SILVERM's options currently
    settle into a futures contract several months later than the options'
    own expiry month, e.g. GOLD options expiring 31-Dec settle into the FEB
    future, so "MCX:GOLD{options expiry's YY+MMM}FUT" built a symbol that
    does not exist at all) is probed directly against the real `history()`
    endpoint for target_date itself. If that returns real candles,
    target_date genuinely falls within this contract's trading life, so
    it's used as-is (the probe's own candles are reused for the underlying
    fetch, costing nothing extra). Comparing target_date to "today" or to
    a listed expiry cannot tell LIVE from EXPIRED by itself — a target_date
    in the past can still be well within the CURRENT contract's life (it
    started trading before today), while the same calendar comparison
    would wrongly also match any long-past date against that same
    still-listed, far-future expiry. Confirmed live 03-12-2026: that exact
    false-positive happened before this function probed instead of
    comparing dates."""
    probe = _paced_once(client.history, _day_payload(key_symbol, target_date))
    if probe.get("s") == "ok" and probe.get("candles"):
        candles = _candles(probe)
        chain = _throttled(client.optionchain,
                           {"symbol": key_symbol, "strikecount": 1, "timestamp": ""})
        if chain.get("s") == "ok":
            live_expiries = _listed_expiries(chain)
            match = next((p for p in live_expiries if p[0] >= target_date), None)
            if match:
                expiry_date, stamp = match
                return _finish_live(client, root, key_symbol, expiry_date, stamp, candles)
        return None, f"{root}: live underlying data found but no matching live option expiry"

    return _resolve_expired_tail(client, root, key_symbol, target_date)


def _finish_live(client, root: str, underlying_symbol: str, expiry: date, stamp: str,
                 underlying_candles: List[list]) -> Tuple[Optional[ContractInfo], Optional[str]]:
    chain = _throttled(client.optionchain,
                       {"symbol": underlying_symbol, "strikecount": 50, "timestamp": stamp})
    if chain.get("s") != "ok":
        return None, f"{root}: live chain for {underlying_symbol} @ {expiry} failed ({chain.get('message')})"
    option_symbols = _option_symbols_from_rows((chain.get("data") or {}).get("optionsChain") or [])
    info = ContractInfo(root, expiry, "live", underlying_symbol, option_symbols)
    info.underlying_candles = underlying_candles
    if not info.strikes:
        return None, f"{root}: live contract {underlying_symbol} listed but has no usable strikes"
    # The symbol logged by resolve_mcx_underlying() is only a LOOKUP KEY —
    # its own expiry is not necessarily the one actually used (GOLD's key
    # is a Feb future while its nearest OPTIONS expiry, used here, is
    # 31-Dec — confirmed live 07-12-2026, source of real user confusion).
    # This is the line that states what's actually being fetched.
    logger.info("%s: using LIVE options expiry %s (%d strikes, lookup key %s)",
               root, expiry, len(info.strikes), underlying_symbol)
    return info, None


def _resolve_expired_tail(client, root: str, key_symbol: str,
                          target_date: date) -> Tuple[Optional[ContractInfo], Optional[str]]:
    """The expiry_dates() lookup shared by MCX and index roots once the
    live path has been ruled out — `key_symbol` is either a currently-
    listed MCX dated-FUT (used only to identify the root) or an index's
    static symbol; expiry_dates() accepts both per Fyers' own docs."""
    lo = target_date - timedelta(days=45)
    hi = min(target_date + timedelta(days=45), date.today() - timedelta(days=1))
    if lo > hi:
        return None, f"{root}: {target_date:%d-%b-%Y} is not covered by any listed or expired contract"
    resp = _throttled(client.expiry_dates,
                      {"symbol": key_symbol, "range_from": lo.isoformat(),
                       "range_to": hi.isoformat(), "date_format": "1"})
    if resp.get("s") != "ok":
        return None, f"{root}: expiry lookup failed ({resp.get('message') or resp.get('code')})"
    calendar = (resp.get("data") or {}).get("expiry_dates") or {}
    options_expiries = sorted(_as_date(e) for e in calendar.get("options") or [])
    futures_expiries = sorted(_as_date(e) for e in calendar.get("futures") or [])
    options_expiry = next((e for e in options_expiries if e >= target_date), None)
    futures_expiry = next((e for e in futures_expiries if e >= target_date), None)
    if options_expiry is None:
        return None, (f"{root}: no listed or expired options expiry covers {target_date:%d-%b-%Y}"
                      f"{_expiry_hint(client, key_symbol, options_expiries, target_date)}")
    if futures_expiry is None:
        return None, (f"{root}: no listed or expired futures expiry covers {target_date:%d-%b-%Y}"
                      f"{_expiry_hint(client, key_symbol, futures_expiries, target_date)}")
    return _resolve_expired(client, root, key_symbol, options_expiry, futures_expiry)


def _expiry_hint(client, key_symbol: str, expiries_in_window: List[date], target_date: date) -> str:
    """" - Expiry <date>" naming the closest expiry actually found, so a
    "no expiry covers this date" error says which contract that date
    missed falling into, not just that none was found. Prefers the nearest
    one BEFORE target_date (already in hand, free); failing that, looks at
    today's LIVE chain for the nearest one AFTER target_date (one extra
    cheap, uncapped lookup) — expiry_dates() itself cannot show that, since
    it refuses any range reaching into the future."""
    past = max((e for e in expiries_in_window if e < target_date), default=None)
    if past:
        return f" - Expiry {past:%d-%b-%Y}"
    chain = _throttled(client.optionchain, {"symbol": key_symbol, "strikecount": 1, "timestamp": ""})
    if chain.get("s") == "ok":
        future = min((e for e, _ in _listed_expiries(chain) if e > target_date), default=None)
        if future:
            return f" - Expiry {future:%d-%b-%Y}"
    return ""


def _resolve_expired(client, root: str, key_symbol: str, options_expiry: date,
                     futures_expiry: date) -> Tuple[Optional[ContractInfo], Optional[str]]:
    """options_expiry and futures_expiry are usually different dates —
    options settle into whichever futures contract is current at the time,
    not one sharing their own expiry (confirmed live 03-12-2026: SILVER's
    27-Aug-2025 options expiry has an EMPTY futures list of its own; the
    matching future is the next one out, 05-Sep-2025 — the same split
    applies to the index futures/options calendars). One lookup call
    covers both when they happen to coincide."""
    opt_resp = _throttled(client.history_underlying_symbols,
                          {"symbol": key_symbol, "expiry_date": options_expiry.isoformat()})
    if opt_resp.get("s") != "ok":
        return None, (f"{root}: expired-options lookup failed for {options_expiry:%d-%b-%Y} "
                      f"({opt_resp.get('message') or opt_resp.get('code')})")
    opts = ((opt_resp.get("data") or {}).get("contracts") or {}).get("options") or []
    option_symbols: Dict[int, Dict[str, str]] = {}
    for sym in opts:
        m = re.search(r"(\d+)(CE|PE)$", sym)
        if not m:
            continue
        slot = option_symbols.setdefault(int(m.group(1)), {})
        slot[m.group(2)] = sym
    if not option_symbols:
        return None, f"{root}: no expired strikes found for options expiry {options_expiry:%d-%b-%Y}"

    if futures_expiry == options_expiry:
        fut_resp = opt_resp
    else:
        fut_resp = _throttled(client.history_underlying_symbols,
                              {"symbol": key_symbol, "expiry_date": futures_expiry.isoformat()})
        if fut_resp.get("s") != "ok":
            return None, (f"{root}: expired-futures lookup failed for {futures_expiry:%d-%b-%Y} "
                          f"({fut_resp.get('message') or fut_resp.get('code')})")
    futs = ((fut_resp.get("data") or {}).get("contracts") or {}).get("futures") or []
    if not futs:
        return None, f"{root}: no expired future found for expiry {futures_expiry:%d-%b-%Y}"

    info = ContractInfo(root, options_expiry, "expired", futs[0], option_symbols)
    if not info.strikes:
        return None, f"{root}: no usable CE/PE pairs for options expiry {options_expiry:%d-%b-%Y}"
    logger.info("%s: using EXPIRED options expiry %s (%d strikes, underlying future %s @ %s)",
               root, options_expiry, len(info.strikes), futs[0], futures_expiry)
    return info, None


# ---------------------------------------------------------------------------
# Candle fetching — routes to the right API per ContractInfo.path
# ---------------------------------------------------------------------------

def fetch_candles(client, symbol: str, day: date, path: str) -> Tuple[List[list], Optional[str]]:
    """([[epoch, o, h, l, c, v], ...], reason). Empty list + reason on any
    failure, including a spent expired-data budget — never raises."""
    if path == "live":
        payload = {"symbol": symbol, "resolution": "1", "date_format": "1",
                   "range_from": day.isoformat(), "range_to": day.isoformat(),
                   "cont_flag": "1"}
        resp = _throttled(client.history, payload)
        if resp.get("s") == "error":
            return [], resp.get("message") or f"history call failed (code {resp.get('code')})"
        return _candles(resp), None

    if fno_calls_remaining() <= 0:
        return [], (f"Daily expired-data budget ({FNO_DAILY_CAP} calls) is used up for "
                    "today — try again tomorrow, or Fyers Prime raises this limit.")
    payload = {"symbol": symbol, "resolution": "1", "date_format": "1",
              "range_from": day.isoformat(), "range_to": day.isoformat()}
    resp = _throttled(client.fno_historical_data, payload)
    _record_fno_call()
    if resp.get("s") == "error":
        return [], resp.get("message") or f"fno_historical_data call failed (code {resp.get('code')})"
    return _candles(resp), None          # s == "no_data" -> _candles([]) == []


# ---------------------------------------------------------------------------
# Full-day orchestration: index + dynamic-ATM CE/PE + straddle
# ---------------------------------------------------------------------------

@dataclass
class MCXDayResult:
    root: str
    day: date
    path: str = ""
    expiry: Optional[date] = None
    error: Optional[str] = None
    notes: List[str] = field(default_factory=list)
    underlying: List[list] = field(default_factory=list)          # [epoch,o,h,l,c,v]
    atm_strike_by_minute: Dict[int, int] = field(default_factory=dict)
    option_candles: Dict[int, Dict[str, List[list]]] = field(default_factory=dict)  # strike -> {"CE":[...], "PE":[...]}
    straddle: List[list] = field(default_factory=list)             # [epoch,o,h,l,c,v]


def _nearest_strike(value: float, strikes: List[int]) -> int:
    return min(strikes, key=lambda s: abs(s - value))


def fetch_symbol_day(client, root: str, target_date: date) -> MCXDayResult:
    """Everything for one MCX commodity, one date: index OHLCV, the dynamic
    ATM CE/PE OHLCV, and the derived straddle OHLCV."""
    result = MCXDayResult(root=root, day=target_date)

    contract, err = resolve_contract(client, root, target_date)
    if err or contract is None:
        result.error = err or f"{root}: could not resolve a contract"
        return result
    result.path = contract.path
    result.expiry = contract.expiry

    # The live path's own resolution probe already pulled the underlying's
    # candles proving target_date falls in this contract's life — reuse
    # them rather than spending a second identical call.
    if contract.underlying_candles:
        underlying, reason = contract.underlying_candles, None
    else:
        underlying, reason = fetch_candles(client, contract.underlying_symbol, target_date, contract.path)
    if not underlying:
        result.error = reason or f"{root}: no underlying candles returned"
        return result
    result.underlying = underlying

    strikes = contract.strikes
    if not strikes:
        result.notes.append(f"{root}: contract resolved but has no usable CE/PE strikes")
        return result

    atm_by_minute = {row[0]: _nearest_strike(row[4], strikes) for row in underlying}  # row[4] = close
    result.atm_strike_by_minute = atm_by_minute
    distinct_strikes = sorted(set(atm_by_minute.values()))

    fetched: Dict[int, Dict[str, List[list]]] = {}
    for strike in distinct_strikes:
        legs = contract.option_symbols.get(strike, {})
        ce_sym, pe_sym = legs.get("CE"), legs.get("PE")
        if not ce_sym or not pe_sym:
            result.notes.append(f"{root}: strike {strike} missing a CE or PE symbol, skipped")
            continue
        ce_candles, ce_reason = fetch_candles(client, ce_sym, target_date, contract.path)
        if ce_reason:
            result.notes.append(f"{root} {strike}CE: {ce_reason}")
        pe_candles, pe_reason = fetch_candles(client, pe_sym, target_date, contract.path)
        if pe_reason:
            result.notes.append(f"{root} {strike}PE: {pe_reason}")
        fetched[strike] = {"CE": ce_candles, "PE": pe_candles}
        if contract.path == "expired" and fno_calls_remaining() <= 0 and strike != distinct_strikes[-1]:
            result.notes.append(
                f"{root}: stopped after strike {strike} — today's {FNO_DAILY_CAP}-call "
                "expired-data budget ran out; some ATM minutes later in the day will "
                "be missing CE/PE/straddle values")
            break
    result.option_candles = fetched

    # Index each leg's candles by epoch once, rather than a linear scan per
    # minute — distinct_strikes x candle-count could otherwise be slow for a
    # full session.
    by_epoch: Dict[int, Dict[str, dict]] = {}
    for strike, legs in fetched.items():
        by_epoch[strike] = {
            "CE": {r[0]: r for r in legs["CE"]},
            "PE": {r[0]: r for r in legs["PE"]},
        }

    straddle_rows = []
    for row in underlying:
        epoch = row[0]
        strike = atm_by_minute[epoch]
        legs = by_epoch.get(strike)
        if not legs:
            continue
        ce_row = legs["CE"].get(epoch)
        pe_row = legs["PE"].get(epoch)
        if ce_row is None or pe_row is None:
            continue
        straddle_rows.append([
            epoch,
            ce_row[1] + pe_row[1], ce_row[2] + pe_row[2],
            ce_row[3] + pe_row[3], ce_row[4] + pe_row[4],
            ce_row[5] + pe_row[5],
        ])
    result.straddle = straddle_rows
    return result


# ---------------------------------------------------------------------------
# Whole-option-chain volume — for the 1DOR-compatible export (dor_export.py),
# NOT used by fetch_symbol_day()/the on-screen tabs above, which only ever
# touch the handful of strikes the dynamic ATM actually walked through.
# ---------------------------------------------------------------------------

def _volume_points(per_epoch: Dict[int, float]) -> List[list]:
    """{epoch: volume} -> [["HH:MM", volume], ...], time-sorted. 1-minute
    candles are already unique per epoch, so no further bucketing is
    needed — this only formats and sorts."""
    return [[datetime.fromtimestamp(e).strftime("%H:%M"), v]
            for e, v in sorted(per_epoch.items())]


def fetch_chain_volume(client, root: str, target_date: date,
                       seed_result: Optional["MCXDayResult"] = None
                       ) -> Tuple[List[list], Optional[str]]:
    """([["HH:MM", volume], ...], reason) — total traded QUANTITY (CE+PE)
    summed across EVERY strike of root's option chain for target_date.

    This is 1DOR's "Index option volume" convention (see that project's
    fyer_code/volume_fetcher.py and marketdata.fetch_index_option_volume) —
    deliberately a DIFFERENT, much bigger number than fetch_symbol_day's own
    Straddle volume column, which only sums the few ATM strikes the
    underlying actually touched that day, not the whole chain. Confirmed
    with the desk 16-12-2026: the two are not meant to match.

    COST: one paced call per CE+PE leg across the WHOLE chain, often 40-100+
    strikes — roughly a minute on the LIVE path (cheap, just slow). On the
    EXPIRED path every leg is an `fno_historical_data` call sharing the SAME
    10-calls/day account-wide budget as everything else this module fetches
    (see FNO_DAILY_CAP) — a full chain burns through that almost
    immediately, so most genuinely historical dates will come back with a
    partial total and a reason explaining it, never a silently-wrong full-
    looking number.

    `seed_result`, if given, is an already-fetched MCXDayResult for the SAME
    root/date/contract (from fetch_symbol_day) — whichever strikes the
    dynamic ATM already touched are reused from it instead of being fetched
    a second time, so this only spends NEW calls on the remaining strikes."""
    contract, err = resolve_contract(client, root, target_date)
    if err or contract is None:
        return [], err or f"{root}: could not resolve a contract"
    strikes = contract.strikes
    if not strikes:
        return [], f"{root}: contract resolved but has no usable CE/PE strikes"

    already: Dict[int, Dict[str, List[list]]] = {}
    if (seed_result is not None and seed_result.path == contract.path
            and seed_result.expiry == contract.expiry):
        already = seed_result.option_candles

    per_epoch: Dict[int, float] = {}
    failed: List[str] = []
    total_legs = len(strikes) * 2
    done_legs = 0
    for strike in strikes:
        legs = contract.option_symbols.get(strike, {})
        seeded = already.get(strike, {})
        for side in ("CE", "PE"):
            sym = legs.get(side)
            if not sym:
                continue
            done_legs += 1
            if side in seeded:
                candles, reason = seeded[side], None
            else:
                candles, reason = fetch_candles(client, sym, target_date, contract.path)
            if reason:
                failed.append(f"{sym}: {reason}")
                if contract.path == "expired" and fno_calls_remaining() <= 0:
                    logger.warning("%s: chain volume stopped after %d of %d legs "
                                   "— expired-data budget exhausted", root,
                                   done_legs, total_legs)
                    return (_volume_points(per_epoch),
                            f"stopped after {done_legs} of {total_legs} legs — "
                            f"today's {FNO_DAILY_CAP}-call expired-data budget "
                            "ran out; the volume total is incomplete")
                continue
            for row in candles:
                per_epoch[row[0]] = per_epoch.get(row[0], 0.0) + float(row[5])

    if failed:
        # a partial sum is a WRONG number, not a small one — say so, same
        # rule as marketdata.fetch_index_option_volume in 1DOR
        return (_volume_points(per_epoch),
                f"{len(failed)} of {total_legs} {root} legs failed "
                f"({failed[0]}) — the volume line is incomplete")
    if not per_epoch:
        return [], f"no {root} option volume on {target_date:%d-%b-%Y}"
    total = sum(per_epoch.values())
    logger.info("%s chain volume: %d strikes (%d legs), total %s", root,
               len(strikes), total_legs, f"{total:,.0f}")
    return _volume_points(per_epoch), None
