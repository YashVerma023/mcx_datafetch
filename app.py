"""MCX / Index per-minute data fetch dashboard.

Pick one or more MCX commodities and/or NIFTY/BANKNIFTY/SENSEX, and a date, fetch:
  - the underlying future's 1-minute OHLCV ("Index")
  - the per-minute dynamic-ATM CE OHLCV and PE OHLCV
  - the derived straddle (CE+PE) OHLCV

and view each as a candlestick chart or download the lot as one Excel
workbook / per-series CSVs.

Run via run.bat, or directly with `streamlit run app.py` once a token has
been issued by `python fyers_auth.py`.
"""

from __future__ import annotations

import io
import logging
import zipfile
from datetime import date, datetime, timedelta

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import dor_export
import mcx_fetch as mf

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

st.set_page_config(page_title="MCX / Index Data Fetch", layout="wide")

STATE_RESULTS = "mcx_results"          # {symbol: MCXDayResult}
STATE_FETCHED_DAY = "mcx_fetched_day"  # date actually used for the above
STATE_CHAIN_VOLUME = "mcx_chain_volume"  # {symbol: ([["HH:MM", vol], ...], reason)}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def candles_to_df(candles: list) -> pd.DataFrame:
    """[[epoch,o,h,l,c,v], ...] -> a time-indexed OHLCV DataFrame.

    Fyers candle timestamps read back correctly as local (IST) time via a
    plain fromtimestamp() on this project's one supported deployment
    (run locally, system clock in IST) — same convention already used
    throughout the 1DOR project's own Fyers code."""
    if not candles:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
    rows = [{
        "time": datetime.fromtimestamp(c[0]),
        "open": c[1], "high": c[2], "low": c[3], "close": c[4], "volume": c[5],
    } for c in candles]
    return pd.DataFrame(rows).sort_values("time").reset_index(drop=True)


def candlestick(df: pd.DataFrame, title: str) -> go.Figure:
    fig = go.Figure(data=[go.Candlestick(
        x=df["time"], open=df["open"], high=df["high"], low=df["low"], close=df["close"],
        name=title)])
    fig.update_layout(title=title, height=380, margin=dict(l=10, r=10, t=40, b=10),
                      xaxis_rangeslider_visible=False)
    return fig


def result_to_frames(result: "mf.MCXDayResult") -> dict:
    """{sheet/series name: DataFrame} for one symbol's fetched result —
    shared by the on-screen tabs and the Excel/CSV export, so they can
    never drift apart."""
    frames = {"Index": candles_to_df(result.underlying)}
    for strike, legs in sorted(result.option_candles.items()):
        frames[f"{strike} CE"] = candles_to_df(legs.get("CE") or [])
        frames[f"{strike} PE"] = candles_to_df(legs.get("PE") or [])
    frames["Straddle (ATM)"] = candles_to_df(result.straddle)
    atm_df = pd.DataFrame(
        sorted(result.atm_strike_by_minute.items()), columns=["epoch", "atm_strike"])
    if not atm_df.empty:
        atm_df["time"] = atm_df["epoch"].map(datetime.fromtimestamp)
        frames["ATM strike by minute"] = atm_df[["time", "atm_strike"]]
    return frames


def build_symbol_workbook(symbol: str, result: "mf.MCXDayResult") -> bytes:
    """One .xlsx for ONE symbol — one sheet per series (Index, each CE/PE
    strike, Straddle, ATM-by-minute) — straight from the exact same frames
    shown on screen."""
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        if result.error:
            pd.DataFrame({"error": [result.error]}).to_excel(
                writer, sheet_name="error", index=False)
        else:
            for name, frame in result_to_frames(result).items():
                sheet = name[:31].replace("/", "-")
                (frame if not frame.empty else pd.DataFrame({"note": ["no data"]})).to_excel(
                    writer, sheet_name=sheet, index=False)
    buf.seek(0)
    return buf.getvalue()


def build_download_all_zip(results: dict, fetched_day: date,
                           chain_volume: dict | None = None) -> bytes:
    """One .zip: each selected symbol's own .xlsx (unchanged from the
    per-symbol download), plus a combined 1DOR-ready premium workbook, plus
    — only when the sidebar's whole-chain-volume option was used for this
    fetch — a combined 1DOR-ready volume workbook. Pure assembly from
    already-fetched data; no Fyers calls happen here, so this is safe to
    rebuild on every Streamlit rerun (e.g. as a download button's `data=`)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for symbol, result in results.items():
            zf.writestr(f"mcx_{symbol}_{fetched_day:%Y%m%d}.xlsx",
                        build_symbol_workbook(symbol, result))
        zf.writestr(f"1DOR_premium_workbook_{fetched_day:%Y%m%d}.xlsx",
                    dor_export.build_premium_workbook(results))
        if chain_volume:
            zf.writestr(f"1DOR_volume_workbook_{fetched_day:%Y%m%d}.xlsx",
                        dor_export.build_volume_workbook(chain_volume))
    buf.seek(0)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Sidebar — inputs + account/token status
# ---------------------------------------------------------------------------

st.sidebar.header("Fetch")
selected_symbols = st.sidebar.multiselect(
    "Symbols", options=list(mf.ALL_SYMBOLS), default=[])
target_date = st.sidebar.date_input(
    "Date", value=date.today(), max_value=date.today())
fetch_chain_volume_opt = st.sidebar.checkbox(
    "Also fetch whole-chain option volume for 1DOR",
    value=False,
    help="Only needed if you plan to upload this data's volume into 1DOR's "
         "\"Index option volume workbook\" box, which expects the FULL "
         "option chain's traded quantity — a different, much bigger number "
         "than the ATM-only Straddle volume this page already shows. "
         "SLOW: roughly one extra minute per symbol (one paced Fyers call "
         "per CE+PE leg across the whole chain). On an already-expired "
         "contract it also spends from the same 10-calls/day budget shown "
         "below, shared with everything else fetched today.")
fetch_clicked = st.sidebar.button("Fetch", type="primary", disabled=not selected_symbols)

st.sidebar.divider()
st.sidebar.subheader("Account status")
creds = mf.load_fyers_credentials()
if not creds:
    st.sidebar.error("No valid Fyers token. Run `python fyers_auth.py` in this "
                     "project's folder, then reload this page.")
else:
    expiry = mf.token_expiry(creds["access_token"])
    if expiry:
        left_h = (expiry - datetime.now()).total_seconds() / 3600
        st.sidebar.success(f"Token valid ({left_h:.1f}h left)")
    st.sidebar.metric("Expired-data budget left today",
                      f"{mf.fno_calls_remaining()} / {mf.FNO_DAILY_CAP}")
    st.sidebar.caption(
        "Only spent on dates whose contract has already expired — recent/"
        "live-contract dates don't touch this. Shared account-wide with "
        "anything else on this Fyers app, including the 1DOR project. Don't "
        "run this and 1DOR's app at the same time.")

if STATE_FETCHED_DAY in st.session_state:
    st.sidebar.caption(f"Last fetched: {', '.join(st.session_state.get(STATE_RESULTS, {}))} "
                       f"on {st.session_state[STATE_FETCHED_DAY]:%d-%b-%Y}")


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

if fetch_clicked:
    if not creds:
        st.error("Cannot fetch without a valid Fyers token — see Account status in the sidebar.")
    else:
        client = mf.make_client(creds)
        results = {}
        progress = st.progress(0.0, text="Starting…")
        for i, symbol in enumerate(selected_symbols):
            progress.progress(i / len(selected_symbols), text=f"Fetching {symbol}…")
            results[symbol] = mf.fetch_symbol_day(client, symbol, target_date)
        progress.progress(1.0, text="Done")
        progress.empty()
        st.session_state[STATE_RESULTS] = results
        st.session_state[STATE_FETCHED_DAY] = target_date

        chain_volume = {}
        if fetch_chain_volume_opt:
            vol_progress = st.progress(0.0, text="Starting whole-chain volume…")
            for i, symbol in enumerate(selected_symbols):
                vol_progress.progress(
                    i / len(selected_symbols),
                    text=f"Whole-chain option volume for {symbol} — this is the "
                         "slow one, often a minute or more…")
                points, reason = mf.fetch_chain_volume(
                    client, symbol, target_date, seed_result=results[symbol])
                chain_volume[symbol] = (points, reason)
                if reason:
                    st.warning(f"{symbol} whole-chain volume: {reason}")
            vol_progress.progress(1.0, text="Done")
            vol_progress.empty()
        st.session_state[STATE_CHAIN_VOLUME] = chain_volume


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

results = st.session_state.get(STATE_RESULTS)
fetched_day = st.session_state.get(STATE_FETCHED_DAY)

if not results:
    st.info("Pick symbols and a date in the sidebar, then click Fetch.")
else:
    st.subheader(f"Results — {fetched_day:%d %b %Y}")
    chain_volume = st.session_state.get(STATE_CHAIN_VOLUME) or {}
    st.caption(
        "One click downloads a .zip with each symbol's own .xlsx, plus a "
        "combined 1DOR-ready premium workbook"
        + (" and a combined 1DOR-ready volume workbook" if chain_volume else "")
        + " — drop those straight into 1DOR's matching upload boxes, no "
          "reshaping needed.")
    st.download_button(
        "⬇ Download All (.zip)",
        data=build_download_all_zip(results, fetched_day, chain_volume),
        file_name=f"mcx_fetch_{fetched_day:%Y%m%d}.zip",
        mime="application/zip", key="zip_all", type="primary")
    if not chain_volume:
        st.caption("Tip: tick \"Also fetch whole-chain option volume for "
                  "1DOR\" in the sidebar before Fetch to also include a "
                  "1DOR-ready volume workbook here (adds real fetch time).")

    for symbol, result in results.items():
        with st.expander(f"{symbol} — {result.path or '?'} path"
                         f"{f', expiry {result.expiry:%d-%b-%Y}' if result.expiry else ''}",
                         expanded=True):
            if result.error:
                st.error(result.error)
                continue
            for note in result.notes:
                st.warning(note)

            frames = result_to_frames(result)
            strikes_touched = sorted(result.option_candles)
            tab_names = ["Index", "Straddle (ATM)"] + \
                [n for s in strikes_touched for n in (f"{s} CE", f"{s} PE")]
            tabs = st.tabs(tab_names)
            for tab, name in zip(tabs, tab_names):
                with tab:
                    df = frames.get(name, pd.DataFrame())
                    if df.empty:
                        st.caption("No data for this series.")
                        continue
                    st.plotly_chart(candlestick(df, f"{symbol} {name}"),
                                    use_container_width=True)
                    st.dataframe(df, use_container_width=True, height=200)
                    st.download_button(
                        f"Download {name} as CSV", data=df.to_csv(index=False),
                        file_name=f"mcx_{symbol}_{name.replace(' ', '_')}_{fetched_day:%Y%m%d}.csv",
                        mime="text/csv", key=f"csv_{symbol}_{name}")

            atm_df = frames.get("ATM strike by minute")
            if atm_df is not None and not atm_df.empty:
                st.caption(f"ATM strike touched {len(strikes_touched)} distinct level(s) "
                          f"during the session: {strikes_touched}")
