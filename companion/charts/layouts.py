"""Charts window layouts. Pure. A layout is untrusted input (it comes back from a page): only known
fields are kept and a bad value refuses the whole layout.

    {"grid": 4, "cells": [{"symbol": "NVDA" or None, "tf": "5m", "studies": [...], "volume": True}]}

symbol None means a following cell: it shows the active symbol. cells may be longer than the grid
(up to 6): the grid shows the first ones.
"""
from __future__ import annotations

from .agg import DAILY, TIMEFRAMES
from .studies import clean_specs, default_specs
from .symbols import clean_symbol

GRIDS = (1, 2, 4, 6)
WINDOWS = ("main", "chart", "1", "2", "3", "4")      # "chart": the main page's chart, detached into its own window
SOLO = ("main", "chart")                             # one cell that follows the selected stock position


def clean_cell(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("a cell must be an object")
    sym = raw.get("symbol")
    if sym is not None:
        sym = clean_symbol(sym)
        if sym is None:
            raise ValueError("a cell's symbol must be a stock, ETF or index symbol, or empty to follow")
    tf = raw.get("tf", "5m")
    if tf not in TIMEFRAMES:
        raise ValueError("unknown timeframe")
    volume = raw.get("volume", True)
    if not isinstance(volume, bool):
        raise ValueError("volume is on or off")
    studies = raw.get("studies")
    return {"symbol": sym, "tf": tf, "volume": volume,
            "studies": default_specs(tf in DAILY) if studies is None else clean_specs(studies)}


def clean_layout(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("a layout must be an object")
    grid = raw.get("grid")
    if grid not in GRIDS or isinstance(grid, bool):
        raise ValueError("the grid is 1, 2, 4 or 6 cells")
    cells = raw.get("cells")
    if not isinstance(cells, list) or len(cells) > max(GRIDS):
        raise ValueError("cells must be a short list")
    # Every cell is kept, also those a smaller grid does not show: going back to a larger grid
    # brings them back as they were.
    out = [clean_cell(c) for c in cells]
    while len(out) < grid:
        out.append(clean_cell({}))
    return {"grid": grid, "cells": out}


def starter(win: str) -> dict:
    """What a window shows the first time: the main page one following chart, a Charts window four."""
    if win in SOLO:
        return clean_layout({"grid": 1, "cells": [{"tf": "1m"}]})
    return clean_layout({"grid": 4, "cells": [{"tf": "1m"}, {"tf": "5m"}, {"tf": "D"}, {"symbol": "SPY", "tf": "5m"}]})


def clean_all(raw) -> dict[str, dict]:
    """Every window's saved layout; one this version cannot read is left out (the starter shows)."""
    out: dict[str, dict] = {}
    if isinstance(raw, dict):
        for win in WINDOWS:
            try:
                if win in raw:
                    out[win] = clean_layout(raw[win])
            except ValueError:
                continue
    return out
