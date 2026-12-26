"""Issuer disclosures only. Material references never identify the issuer's counterparties."""

import asyncio
import re

import chain_directory
import company
import counterparties


def _stock(symbol):
    return isinstance(symbol, str) and company._STOCK.fullmatch(symbol)


def _offerings(info):
    group = info.get("business", {}).get("groups", {}).get("product", {})
    # A reported sales segment is not a named customer or a purchased input.
    names = [r["name"] for r in group.get("rows", []) if not re.match(
        r"^(?:其他|其它|抵销|抵消|内部交易|分部间|合计|总计|其中|调整)", r["name"]
    ) and (r.get("amount") is None or r["amount"] > 0)]
    if names:
        return group["date"], list(dict.fromkeys(names))[:6]
    return "", [p for p in info.get("profile", {}).get("products", "").split("、") if p][:6]


async def _parties(records, refresh):
    # The source cache belongs to counterparties. Work on copies so identity
    # matches never leak into another response, side, issuer or reporting period.
    keys = ("suppliers", "customers")
    names = {r["name"] for k in keys for r in (records.get(k) or {}).get("rows", [])
             if not r["anonymous"] and len(r["name"]) >= 6}
    matches = await chain_directory.resolve(names, refresh=refresh) if names else {}
    result = dict(records)
    for side in keys:
        group = records.get(side)
        if not group:
            continue
        rows = []
        for row in group["rows"]:
            listing = None if row["anonymous"] else matches.get(row["name"])
            if listing and (listing["fullName"] != row["name"] or listing["symbol"] == records["symbol"]):
                listing = None
            rows.append(dict(row, listing=listing))
        result[side] = dict(group, rows=rows)
    return result


async def fetch(symbol, refresh=False):
    if not _stock(symbol):
        return {"ok": False}
    profile, disclosure = await asyncio.gather(
        company.fetch(symbol, refresh=refresh, page="chain"),
        counterparties.fetch(symbol, refresh=refresh),
    )
    if disclosure.get("symbol") != symbol or profile.get("symbol") != symbol:
        return {"ok": False}
    records = dict(disclosure)
    products = dict(records.pop("products", None) or {})
    company_info = profile.get("profile", {})
    product_date, offerings = _offerings(profile)
    number = symbol[:6]
    market = "SH" if symbol.endswith(".XSHG") else "SZ"
    products.update(url=f"https://basic.10jqka.com.cn/{number}/operate.html#observe",
                    stale=records.get("stale", False))

    async def reference():
        date = products.get("date")
        if date and (products.get("up") or products.get("down")):
            if date == records.get("date") and records.get("reportUrl"):
                return {k: records[k] for k in ("reportUrl", "reportTitle", "reportPublished") if k in records}
            return await counterparties.report(symbol, date, refresh=refresh)
        return {}

    parties, report = await asyncio.gather(_parties(records, refresh), reference())
    products.update(report)
    return dict(ok=bool(profile.get("ok") or parties.get("ok") or parties.get("reason") == "empty"
                        or products.get("up") or products.get("down")),
                symbol=symbol, name=company_info.get("shortName", ""), fullName=company_info.get("name", ""),
                business=company_info.get("business", ""), offerings=offerings, productDate=product_date,
                businessUrl=f"{company._F10}/BusinessAnalysis/Index?code={market}{number}&type=web",
                stale=bool(profile.get("stale")), parties=parties, products=products)


async def related(symbol, product):
    """Look up public product names locally, never constructing supplier edges."""
    if not _stock(symbol) or not isinstance(product, str) or not 2 <= len(product) <= 40:
        return {"ok": False}
    matches = await chain_directory.related(product, exclude=symbol)
    if matches is None:
        return dict(ok=False, symbol=symbol, product=product, reason="unavailable")
    return dict(ok=True, symbol=symbol, product=product, matches=matches)
