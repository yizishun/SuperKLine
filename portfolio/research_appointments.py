"""One fresh check for an expired, never-started single-symbol appointment."""

from datetime import datetime

import research_calendar as calendar
import research_store as store
import scan_store


def prepare(db, w, lead, at, ts, *, changed=0):
    """Run inside the watch transaction. Keep the old job and its evidence intact."""
    old = db.execute(
        """SELECT j.id,j.status,j.message,j.started,j.expires,e.arrived,e.kind,
                  json_extract(e.data,'$.trigger') AS trigger
           FROM evidence e JOIN jobs j ON j.id=e.job WHERE e.key=? AND j.symbol=?""",
        (lead["key"], w["symbol"]),
    ).fetchone()
    if not old:
        return lead["kind"] != "watch" or at > w["lastTrigger"]
    if (
        old["kind"] != lead["kind"] or old["trigger"] != "time"
        or old["status"] != "dropped" or old["message"] != store.EXPIRED or old["started"]
        or old["expires"] > ts or old["arrived"] < max(changed, w["since"])
        or (lead["kind"] == "watch" and old["id"] != w["lastJob"])
    ):
        return False

    # Another research call may already have covered this symbol. Never supersede
    # a fresh plan or spend again after a timeout, crash, or missing report.
    key = lead["key"] + ":retry"
    if db.execute("SELECT 1 FROM evidence WHERE key=?", (key,)).fetchone():
        return False
    if db.execute("SELECT 1 FROM jobs WHERE symbol=? AND started>=?", (w["symbol"], old["arrived"])).fetchone():
        return False
    market = w["market"]
    day = datetime.fromtimestamp(ts, scan_store.ZONES[market]).date()
    start, _ = scan_store.window(market, ts)
    if not start or scan_store.day(market, at) != day.isoformat():
        return False
    close, _, closed = calendar.window(market, day, "post", calendar.RANGES[market]["post"][0])
    # This new check needs a live quote. Pause only its own clock at lunch.
    expires = min(scan_store.market_expiry(market, ts), w["until"], close)
    if closed or expires <= ts + 15:  # P1 waits 15 seconds for same-symbol evidence.
        return False
    budget = store.budget(db, store.config(db)["settings"], ts, reserve_pending=True)
    if store.no_budget(budget, "P1"):
        return False
    if db.execute("SELECT 1 FROM dispatch_pauses WHERE lane IN ('all','normal') AND until_ts>?", (ts,)).fetchone():
        return False
    lead.update(key=key, retryOf=old["id"], stamp=ts, expires=expires, title="补查 · " + lead["title"])
    return True
