"""Bounded public book polling for the local simulator, independent of Codex."""

import asyncio
import time
from contextlib import asynccontextmanager, suppress

import paper_market
import paper_store

_signal = None
_loop_owner = None
_error = ""


def wake():
    if _signal is not None:
        _signal.set()


def wake_from_thread():
    owner = _loop_owner
    if owner is not None and not owner.is_closed():
        owner.call_soon_threadsafe(wake)


def health():
    return _error


async def tick(seen, ts):
    held, resting = await asyncio.to_thread(paper_store.targets, ts)
    for symbol in set(seen) - held - resting:
        del seen[symbol]
    if not held and not resting:
        return 30
    session = paper_market.session(ts)
    if not session["live"]:
        # One closing valuation per position after 15:01 or on a cold start.
        # No order ever sees an after-hours snapshot as executable depth.
        if ts >= session["opens"]:  # Lunch break.
            return 5
        # The simulator rolls to the next session at 14:57. Give the closing
        # auction another four minutes before sampling the end-of-day mark.
        if paper_market.session(ts - 4 * 60)["day"] != session["day"]:
            return 5
        cutoff = session["day"]
        due = sorted(s for s in held if seen.get(s) != cutoff)[:4]
        if due:
            await asyncio.gather(*(asyncio.to_thread(paper_store.refresh, s, valuation=True) for s in due))
            # Even a failed attempt must not poll a closed market all night.
            # The last successful mark keeps its original as-of time.
            for symbol in due:
                seen[symbol] = cutoff
        return 5 if len(due) == 4 else min(30, max(1, session["opens"] - ts))
    due = []
    for symbol in held | resting:
        last = seen.get(symbol)
        deadline = last + (5 if symbol in resting else 30) if isinstance(last, int) else 0
        if deadline <= ts:
            due.append((deadline, symbol))
    batch = [s for _, s in sorted(due)[:4]]
    await asyncio.gather(*(asyncio.to_thread(paper_store.refresh, s) for s in batch))
    for symbol in batch:
        seen[symbol] = ts
    return 1 if len(due) > len(batch) else 5


async def _loop(signal):
    global _error
    seen = {}
    while True:
        signal.clear()
        try:
            delay = await tick(seen, int(time.time()))
            _error = ""
        except Exception:
            _error = "模拟撮合暂不可用，正在重试。请核对委托与成交记录。"
            delay = 10
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(signal.wait(), timeout=delay)


@asynccontextmanager
async def lifespan(app):
    global _signal, _error, _loop_owner
    _loop_owner = asyncio.get_running_loop()
    _signal, _error = asyncio.Event(), ""
    task = asyncio.create_task(_loop(_signal))
    try:
        yield
    finally:
        _loop_owner = None
        _signal = None
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
