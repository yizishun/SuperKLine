"""Pure time, quote and sizing checks for automatic mainland paper orders.

All prices and monetary amounts are integer thousandths of a yuan. No clocks,
network calls, broker state or database reads are needed here.
"""

import paper_market as market

_TTL = 30 * 60
_MORNING = 120 * 60
_AFTERNOON = 210 * 60  # 13:00, measured from 09:30 Shanghai time


def deadline(ts: int) -> int:
    """Spend 30 continuous-auction minutes, never carrying a remainder overnight."""
    session = market.session(ts)
    opening = session["opens"]
    start = max(ts, opening)
    lunch, resume = opening + _MORNING, opening + _AFTERNOON
    if start < lunch:
        if start + _TTL <= lunch:
            return start + _TTL
        return start + _TTL + (resume - lunch)
    return min(max(start, resume) + _TTL, session["closes"])


def _previous_open(opening):
    # Probe 09:30 in the same Shanghai calendar used to queue the order.
    # A holiday resolves forward to the next opening, never to itself.
    for days in range(1, 32):
        probe = opening - days * 86400
        if market.session(probe)["opens"] == probe:
            return probe
    raise ValueError("无法核对上一交易日，请更新交易日历。")


def _prices(symbol, limit, last):
    spec = market.instrument(symbol)
    if not market._price_ok(last, spec["digits"]):
        raise ValueError("最新价缺失或无效，已放弃自动委托。")
    if not market._price_ok(limit, spec["digits"]):
        raise ValueError("自动委托限价无效，请核对价格和最小变动单位。")
    return spec


def check_reference_time(stamp, ts, session):
    """Use the same quote window for orders and recorded user intentions."""
    if type(stamp) is not int or not 0 < stamp <= ts:
        raise ValueError("报价时间无效或晚于委托时间。")
    opening = session["opens"]
    if session["live"]:
        if ts - stamp > 15:
            raise ValueError("连续竞价期间盘口延迟或无效。")
    elif ts >= opening:
        close = opening + _MORNING
        if not close - 900 <= stamp <= close:
            raise ValueError("午休期间缺少当日上午收盘前 15 分钟内的有效报价。")
    else:
        # The previous session may be days ago. The vendor may restamp its close until 17:00.
        close = _previous_open(opening) + 330 * 60
        if not close - 900 <= stamp <= close + 2 * 3600:
            raise ValueError("缺少上一交易日 14:45 至 17:00 的有效收盘报价。")


def lunch_close(stamp, ts, session):
    """Expected bar end for a snapshot restamped during this lunch break."""
    close = session["opens"] + _MORNING
    if not session["live"] and type(stamp) is int and close < stamp <= ts < session["opens"] + _AFTERNOON:
        return close
    return None


def check_book(book, ts, limit):
    """Validate at actual submission time and return the verified price time."""
    session = market.session(ts)
    if not isinstance(book, dict) or book.get("halted") is not False:
        raise ValueError("标的已停牌或暂无有效报价。")
    symbol, stamp, last = book.get("symbol"), book.get("stamp"), book.get("last")
    if market.normalize(symbol) != symbol:
        raise ValueError("盘口证券代码不完整，请核对交易所。")
    close = lunch_close(stamp, ts, session)
    if close is not None:
        bar = book.get("morning_close")
        if not (
            isinstance(bar, dict) and bar.get("symbol") == symbol
            and type(bar.get("stamp")) is int and bar["stamp"] == close
            and type(bar.get("price")) is int and bar["price"] == last
        ):
            raise ValueError("午休快照与当日 11:30 分钟线收盘价不符或无法核实。")
        stamp = close
    check_reference_time(stamp, ts, session)
    spec = _prices(symbol, limit, last)
    opening = session["opens"]
    if session["live"] and not market.valid(book, ts):
        raise ValueError("连续竞价期间盘口延迟或无效。")
    if abs(limit - last) * 100 > last * 3:
        raise ValueError("自动委托限价偏离最新价超过 3%。")
    # A prior session's price band cannot constrain tomorrow's limit.
    if stamp >= opening and "band" in book:
        band = book["band"]
        if (
            not isinstance(band, (tuple, list))
            or len(band) != 2
            or not all(market._price_ok(price, spec["digits"]) for price in band)
            or not band[0] <= last <= band[1]
            or band[0] >= band[1]
        ):
            raise ValueError("盘口提供的当日价格范围无效。")
        if not market.in_band(book, limit):
            raise ValueError("自动委托限价超出当日行情允许的价格范围。")
    return stamp


def minimum_buy_pct(symbol, limit, equity):
    """Smallest whole sizePct covering one minimum order, including commission."""
    from paper_store import fees

    spec = market.instrument(symbol)
    if not market._price_ok(limit, spec["digits"]) or type(equity) is not int or equity <= 0:
        raise ValueError("无法计算最低买入比例。")
    gross = limit * spec["minimum"]
    return ((gross + fees(gross)) * 100 + equity - 1) // equity


def _buy_qty(limit, last, size_pct, equity, cash, held, max_buy_pct, max_position_pct, spec):
    from paper_store import fees

    if not 1 <= max_buy_pct <= 100 or not 1 <= max_position_pct <= 100:
        raise ValueError("请检查单次买入和单只证券的仓位上限。")
    if not 1 <= size_pct <= max_buy_pct:
        raise ValueError(f"单次模拟买入比例须在 1% 至 {max_buy_pct}% 之间。")
    budget = min(cash, equity * size_pct // 100)
    room = equity * max_position_pct // (100 * max(last, limit)) - held
    minimum, step = spec["minimum"], spec["step"]
    unit = "份" if spec["kind"] == "etf" else "股"
    if room < minimum:
        raise ValueError(f"单只证券剩余仓位不足一手，最少需要 {minimum} {unit}。")
    # Find the largest whole increment whose limit value and cumulative
    # commission fit both budgets, including the minimum commission.
    low, high = 0, min(room, budget // limit) // step
    while low < high:
        mid = (low + high + 1) // 2
        gross = limit * mid * step
        if gross + fees(gross) <= budget:
            low = mid
        else:
            high = mid - 1
    qty = low * step
    if qty < minimum:
        raise ValueError(f"按买入比例和可用资金预留手续费后不足一手，最少需要 {minimum} {unit}。")
    return qty


def quantity(
    symbol, side, limit, size_pct, *, equity, cash, held, sellable, last, max_buy_pct, max_position_pct
):
    """Round down within the relevant limits. Never increase a proposed order."""
    from paper_store import fees

    spec = _prices(symbol, limit, last)
    values = (size_pct, equity, cash, held, sellable, max_buy_pct, max_position_pct)
    if (
        any(type(value) is not int for value in values)
        or min(equity, cash, held, sellable) < 0
        or sellable > held
    ):
        raise ValueError("请核对模拟账户的资金、持仓和委托比例。")
    if side == "buy":
        qty = _buy_qty(limit, last, size_pct, equity, cash, held, max_buy_pct, max_position_pct, spec)
    elif side == "sell":
        if not 1 <= size_pct <= 100:
            raise ValueError("模拟卖出比例须在 1% 至 100% 之间。")
        if not sellable:
            raise ValueError("暂无可卖数量，请检查当日买入限制和已冻结的证券。")
        if size_pct == 100:
            qty = sellable
        else:
            step = spec["step"]
            qty = sellable * size_pct // (100 * step) * step
            if qty < spec["minimum"]:
                raise ValueError("按卖出比例折算后不足一手，仅全部卖出时可处理零股。")
        gross = qty * limit
        if gross <= fees(gross, sell_stock=spec["kind"] == "stock"):
            raise ValueError("卖出金额不足以支付模拟费用。")
    else:
        raise ValueError("请选择模拟买入或卖出。")
    market.validate(symbol, side, limit, qty, sellable=sellable)
    return qty
