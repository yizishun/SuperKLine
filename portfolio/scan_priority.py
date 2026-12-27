"""Local scanner inputs. A chart's automatically seeded holdings are not stars."""

import sqlite3
from contextlib import closing

import holdings
from scan_feeds import market_for
from tools.fetch import _canonical_market_symbol


def _path():
    return holdings.HOME / "monitor-watchlist.sqlite3"


def _symbol(value):
    if not isinstance(value, str) or not value.isascii():
        return None
    symbol = _canonical_market_symbol(value)
    return symbol if market_for(symbol) else None


def _read(path, sql, args=()):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        return db.execute(sql, args).fetchall()


def load_priority():
    """One row per security, across brokers, using each broker's latest statement."""
    positions = _read(holdings.DATABASE, """
        SELECT h.symbol, h.name FROM holdings h
        WHERE h.as_of=(SELECT MAX(s.end) FROM statements s WHERE s.broker=h.broker)
        ORDER BY h.symbol, h.broker
    """)
    stars = _read(_path(), "SELECT symbol, name FROM stars ORDER BY rowid DESC")
    result = {}
    for kind, rows in (("holding", positions), ("watchlist", stars)):
        for raw, name in rows:
            symbol = _symbol(raw)
            if symbol and symbol not in result:
                result[symbol] = dict(symbol=symbol, name=name or symbol, kind=kind)
    return list(result.values())


def restore(watchlist, broker):
    """Put explicit stars back into the current broker's initial chart group."""
    try:
        saved = _read(_path(), "SELECT symbol, name FROM stars WHERE broker=? ORDER BY rowid DESC", (broker,))
    except (OSError, sqlite3.Error):
        # The scanner reports storage failures. A chart must still be usable.
        return
    held = {_symbol(item["symbol"]) for item in watchlist["items"]}
    extras = [dict(symbol=symbol, name=name, groupId=broker)
              for symbol, name in saved if symbol not in held]
    watchlist["items"] = (extras + watchlist["items"])[:240]


def _entries(watchlist):
    # Match the rail's WATCHLIST_MAX_ITEMS. An edit cannot remove invisible rows.
    return {symbol: item["name"] for item in watchlist["items"][:200]
            if (symbol := _symbol(item["symbol"]))}


def _update(broker, before, after):
    # A second window can have an older, separately seeded watchlist. Only apply
    # actual membership changes; never replace the shared set with a UI snapshot.
    old, new = _entries(before), _entries(after)
    if old.keys() == new.keys():
        return
    path = _path()
    if not path.is_file() and not (new.keys() - old.keys()):
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS stars (
            broker TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT NOT NULL,
            PRIMARY KEY (broker, symbol))""")
        db.executemany("DELETE FROM stars WHERE broker=? AND symbol=?",
                       [(broker, symbol) for symbol in old if symbol not in new])
        db.executemany("INSERT OR IGNORE INTO stars (broker, symbol, name) VALUES (?, ?, ?)",
                       [(broker, symbol, new[symbol]) for symbol in reversed(new) if symbol not in old])


class WatchlistMixin:
    """Extend only the portfolio panel's validated chart saves, never the MCP store."""

    def save_watchlist(self, context_ref, watchlist, *, app_instance):
        state = self._state(context_ref)
        before = state.watchlist
        result = super().save_watchlist(context_ref, watchlist, app_instance=app_instance)
        if result["ok"]:
            try:
                _update(state.portfolio_broker, before, state.watchlist)
            except (OSError, sqlite3.Error):
                state.watchlist = before
                return dict(ok=False, error="watchlist_storage_unavailable", persistent=False)
        return result
