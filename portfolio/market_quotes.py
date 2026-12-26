"""Batch quotes for the public Shanghai/Shenzhen universe, independent of accounts."""

import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from threading import Lock

import company
from tools import cn_quotes, free_sources

_lock = Lock()
_pool = ThreadPoolExecutor(max_workers=4)
_saved = None


def _parse(text, expected, now):
    for key, raw in re.findall(r'v_((?:sh|sz)[0-9]{6})="([^"]+)"', text or ""):
        fields = raw.split("~")
        if key not in expected or len(fields) < 36 or fields[2] != key[2:]:
            continue
        try:
            stamp = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=cn_quotes.ZONE)
            last, previous = (company._number(fields[i]) for i in (3, 4))
            if stamp > now + timedelta(minutes=1) or not last or last < 0 or not previous or previous < 0:
                continue
            # The combined price / volume / turnover field is in yuan. Field 37 is rounded in 万元.
            amount = company._number(fields[35].split("/")[2])
            if not amount or amount < 0:
                continue
        except (ValueError, IndexError, OverflowError):
            continue
        yield expected[key], stamp, dict(close=last, change=100 * (last / previous - 1), amount=amount)


def _batch(keys):
    return free_sources._http_get_text(free_sources.TENCENT_SOURCE_URL + "/q=" + ",".join(keys))


def latest(symbols, refresh=False):
    """Share one session across periods. Drop incomplete batches instead of mixing dates."""
    global _saved
    keys = {("sh" if s.endswith("XSHG") else "sz") + s[:6]: s for s in symbols if company._STOCK.fullmatch(s)}
    if not keys:
        return {}
    with _lock:
        now = datetime.now(cn_quotes.ZONE)
        if _saved and keys == _saved[0] and now.date() == _saved[1]:
            if time.monotonic() - _saved[2] < (5 if refresh else 60):
                return _saved[3]
        tickers = list(keys)
        futures = [_pool.submit(_batch, tickers[i:i+700]) for i in range(0, len(keys), 700)]
        done, pending = wait(futures, timeout=6)
        for future in pending:
            future.cancel()
        quotes = {}
        for future in done:
            for key, stamp, data in _parse(future.result(), keys, now):
                quotes[key] = stamp, data
        result = {}
        if quotes:
            day = max(stamp.date() for stamp, _ in quotes.values())
            rows = {s: row for s, (stamp, row) in quotes.items() if stamp.date() == day}
            if len(rows) >= .95 * len(keys):
                first = min(stamp for stamp, _ in quotes.values() if stamp.date() == day)
                result = dict(date=day.isoformat(), time=first.strftime("%H:%M"), quotes=rows)
        _saved = keys, now.date(), time.monotonic(), result
        return result
