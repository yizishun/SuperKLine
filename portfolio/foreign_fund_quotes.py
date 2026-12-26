"""Overlay exchange-local Futu snapshots on an immutable top-holdings disclosure."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import foreign_funds
import foreign_sector


_ERRORS = (OSError, TypeError, ValueError, KeyError, AttributeError, OverflowError)


def _quote(row, snapshot, fund_day):
    row["nameZh"] = foreign_sector._text(snapshot.get("sc_name"))
    if (snapshot.get("equity_valid") is not True or snapshot.get("suspension") is True
            or snapshot.get("sec_status") == "SUSPENDED"):
        return
    foreign_sector._stamp(snapshot)  # Validate data_date against the exchange-local timestamp.
    row["date"] = snapshot["data_date"]
    price = foreign_sector._number(snapshot.get("last_price"))
    previous = foreign_sector._number(snapshot.get("prev_close_price"))
    change = foreign_sector._percent(price, previous)
    row["change"] = change
    if change is not None and row["date"] == fund_day:
        # Inputs are percentage points. Do not renormalize the partial basket.
        weight = foreign_funds._weight(row.get("weight"))
        row["contribution"] = foreign_sector._number(weight * change / 100)


def enrich(fund):
    """Keep original order and signed weights, even when a market is unavailable."""
    result = deepcopy(fund)
    batches = {}
    for row in result["rows"]:
        row.update(nameZh="", date="", change=None, contribution=None)
        code = row.get("code")
        if not isinstance(code, str) or not row.get("symbol") or foreign_funds._listing(code) != row["symbol"]:
            continue
        batches.setdefault(code[:2], {}).setdefault(code, []).append(row)
    if not batches:
        return result

    # Top ten at most. One snapshot request per represented HK/US market.
    with ThreadPoolExecutor(max_workers=len(batches)) as pool:
        jobs = [(rows, pool.submit(foreign_sector._snapshots, rows)) for rows in batches.values()]
        for rows, job in jobs:
            try:
                snapshots = job.result()
            except _ERRORS:
                continue
            for code, snapshot in snapshots.items():
                for row in rows[code]:
                    try:
                        _quote(row, snapshot, result.get("quoteDate"))
                    except _ERRORS:
                        # A missing field must not invalidate other disclosures or quotes.
                        continue
    return result
