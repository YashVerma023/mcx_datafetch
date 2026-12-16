"""Build 1DOR-compatible "premium workbook" / "volume workbook" downloads
from this project's own fetched data.

Both outputs follow 1DOR's index_io.read_index_sheets() shape exactly: a
.xlsx with one sheet per symbol (lowercase name, e.g. "crudeoil"), each sheet
`time | <value>` with a bold header row. That is the same shape 1DOR's own
fyer_code/volume_fetcher.py and premium_fetcher.py already produce, and the
exact shape 1DOR's "Index option volume workbook" / "premium workbook"
upload boxes already parse — so a file built here drops straight into those
boxes with ZERO changes needed on the 1DOR side (confirmed with the desk
16-12-2026).

Every function here is PURE — no Fyers calls — so it is safe to call on
every Streamlit rerun (e.g. as a download button's `data=`). The one
expensive step, the whole-option-chain volume fetch, happens earlier in
app.py (via mcx_fetch.fetch_chain_volume) and its result is only formatted
here.
"""

from __future__ import annotations

import io
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from openpyxl import Workbook
from openpyxl.styles import Font

import mcx_fetch as mf

# Type alias: one symbol's formatted points plus a failure/partial reason
# (None when the symbol fetched cleanly) — the same shape
# mcx_fetch.fetch_chain_volume() and straddle_premium_points() both return.
SymbolPoints = Tuple[List[list], Optional[str]]


def straddle_premium_points(result: "mf.MCXDayResult") -> List[list]:
    """[["HH:MM", premium], ...] from an already-fetched MCXDayResult's
    dynamic-ATM straddle CLOSE (call + put combined) — the same quantity
    1DOR's own premium_fetcher.py calls "Synthetic Premium" (that script's
    own docstring: Grafana's `premium` key is "already call + put
    combined"). Zero extra Fyers calls — the straddle is already fetched by
    fetch_symbol_day()."""
    return [[datetime.fromtimestamp(row[0]).strftime("%H:%M"), float(row[4])]
            for row in result.straddle]


def _write_sheets(points_by_symbol: Dict[str, SymbolPoints], value_label: str) -> bytes:
    """One sheet per symbol, `time | value_label`, bold header, a 4th-column
    italic note for a symbol that failed or came back partial — the same
    layout 1DOR's volume_fetcher.write_workbook() uses, so a file from there
    and a file from here read identically to anyone opening both.

    A symbol with no points still gets its sheet (present-but-empty reads as
    "asked, nothing came back"; an absent sheet would read as "not asked
    for" — these are different facts and should stay distinguishable)."""
    book = Workbook()
    book.remove(book.active)
    for symbol, (points, reason) in points_by_symbol.items():
        sheet = book.create_sheet(symbol.lower()[:31])
        sheet.append(["time", value_label])
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for minute, value in points:
            sheet.append([minute, float(value)])
        sheet.column_dimensions["A"].width = 10
        sheet.column_dimensions["B"].width = 18
        sheet.freeze_panes = "A2"
        for row in sheet.iter_rows(min_row=2, min_col=2, max_col=2):
            row[0].number_format = "#,##0.00"
        if reason:
            cell = sheet.cell(row=1, column=4, value=f"no data: {reason}")
            cell.font = Font(italic=True, color="B00000")
    buf = io.BytesIO()
    book.save(buf)
    buf.seek(0)
    return buf.getvalue()


def build_premium_workbook(results: Dict[str, "mf.MCXDayResult"]) -> bytes:
    """1DOR-compatible premium workbook, one sheet per fetched symbol, from
    data ALREADY fetched (zero extra Fyers calls, safe on every rerun)."""
    points_by_symbol: Dict[str, SymbolPoints] = {}
    for symbol, result in results.items():
        if result.error:
            points_by_symbol[symbol] = ([], result.error)
            continue
        points = straddle_premium_points(result)
        points_by_symbol[symbol] = (points, None if points else "no straddle data")
    return _write_sheets(points_by_symbol, "premium")


def build_volume_workbook(points_by_symbol: Dict[str, SymbolPoints]) -> bytes:
    """1DOR-compatible whole-option-chain volume workbook from ALREADY-
    fetched points (see mcx_fetch.fetch_chain_volume, called earlier in
    app.py's Fetch handler) — pure formatting here, no Fyers calls."""
    return _write_sheets(points_by_symbol, "volume")
