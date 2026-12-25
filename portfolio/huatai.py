"""Read Huatai ordinary-account statements without retaining the workbook."""

import io
import re
import zipfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from contextlib import closing

import openpyxl

from holdings import Statement


def number(value):
    raw = str(value).strip()
    if not re.fullmatch(r"[+-]?(?:\d{1,16}|\d{1,3}(?:,\d{3}){1,5})(?:\.\d{1,10})?", raw):
        raise ValueError("金额、价格或数量格式错误，请检查原始账单。")
    return Decimal(raw.replace(",", ""))


def fmt(value):
    return format(number(value).normalize(), "f")


def symbol(raw):
    code = str(raw).strip()
    if isinstance(raw, int):
        code = code.zfill(6)
    if re.fullmatch(r"(?:00|30|15|16|18)\d{4}", code):
        return code + ".XSHE"
    if re.fullmatch(r"(?:60|68|50|51|52|53|56|58)\d{4}", code):
        return code + ".XSHG"
    raise ValueError("存在暂不支持的证券代码，仅支持沪深人民币股票与常见场内基金。")


def day(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    raw = str(value).strip()
    if not re.fullmatch(r"\d{8}", raw):
        raise ValueError("日期格式不符。")
    return datetime.strptime(raw, "%Y%m%d").date().isoformat()


def parse(raw):
    if len(raw) > 16 * 1024**2:
        raise ValueError("对账单超过 16 MB。")
    try:
        buf = io.BytesIO(raw)
        with zipfile.ZipFile(buf) as z:
            if sum(i.file_size for i in z.infolist()) > 80 * 1024**2:
                raise ValueError("工作簿过大。")
        with closing(openpyxl.load_workbook(buf, read_only=True, data_only=True, keep_links=False)) as wb:
            if len(wb.sheetnames) != 1:
                raise ValueError("请选择原版普通账户电子对账单。")
            sheet = wb.active
            if (sheet.max_row or 0) > 50000:
                raise ValueError("账单行数过多，请分月导入。")
            rows = [
                tuple(v.strip() if isinstance(v, str) else v for v in row)
                for row in sheet.iter_rows(max_col=13, values_only=True)
            ]
    except Exception as exc:
        raise ValueError("无法读取，请使用华泰原始未加密的单表 XLSX。") from exc
    try:
        return extract(rows)
    except (IndexError, InvalidOperation, TypeError, OverflowError) as exc:
        raise ValueError("账单格式异常，未导入。") from exc


def extract(rows):
    def locate(title, col=0):
        hits = [i for i, row in enumerate(rows) if row[col] == title]
        if len(hits) != 1:
            raise ValueError(f"未找到唯一的「{title}」，请检查账单类型。")
        return hits[0]

    locate("普通账户电子对账单")
    owner = rows[locate("客户号：")][1]
    if not owner:
        raise ValueError("缺少客户号，无法核对账户。")
    period = rows[locate("账单周期：", 4)][5]
    dates = re.findall(r"\d{4}年\d{1,2}月\d{1,2}日", str(period))
    if len(dates) != 2:
        raise ValueError("无法识别账单周期。")
    start, end = [datetime.strptime(s, "%Y年%m月%d日").date().isoformat() for s in dates]
    if start > end:
        raise ValueError("账单起止时间错误。")

    def section(title, until, labels):
        header = locate(title) + 1
        if [x for x in rows[header] if x] != labels.split():
            raise ValueError(f"「{title}」列结构已变化，请先核对。")
        body = []
        for row in rows[header + 1 : locate(until)]:
            if row[0] == "合计":
                if row[1] != "人民币":
                    raise ValueError("不支持的合计币种。")
                return body, row
            if any(x not in (None, "") for x in row):
                body.append(row)
        raise ValueError(f"「{title}」缺少合计，无法确认是否完整。")

    ledger, sums = section(
        "流水明细",
        "股票持仓",
        "日期 币种 股东账号 证券代码 证券名称 摘要 成交数量 成交均价 佣金 印花税 其他费 发生金额 资金余额",
    )
    stocks, totals = section(
        "股票持仓", "基金持仓", "日期 股东账号 股票代码 股票名称 持仓数 市值 成本价 现价 持仓盈亏 币种"
    )
    if any(
        row[0] not in (None, "", "合计") and row[1]
        for row in rows[locate("基金持仓") + 2 : locate("配号信息")]
    ):
        raise ValueError("账单包含单独的场外基金持仓，暂不支持，未写入。")
    for body, subtotal, columns in [(stocks, totals, (7, 11)), (ledger, sums, (8, 9, 10, 11))]:
        for col in columns:
            if sum(number(r[col]) for r in body) != number(subtotal[col]):
                raise ValueError("持仓或流水合计不符，未写入。")

    positions, trades = [], []
    seen = set()
    for r in stocks:
        code, qty = symbol(r[3]), number(r[6])
        if day(r[0]) != end or r[12] != "人民币" or code in seen or not r[4]:
            raise ValueError("持仓日期、币种、代码或名称异常。")
        if (
            qty <= 0
            or qty != int(qty)
            or number(r[10]) < 0
            or abs(qty * number(r[10]) - number(r[7])) > Decimal("0.01")
        ):
            raise ValueError("持仓数量与参考市值不符。")
        seen.add(code)
        positions.append((code, str(r[4]), "CNY", int(qty), fmt(r[9]), fmt(r[10]), fmt(r[7]), fmt(r[11])))
    for r in ledger:
        dt = day(r[0])
        if not start <= dt <= end or r[1] != "人民币":
            raise ValueError("流水日期或币种异常。")
        side = {"证券买入": "buy", "证券卖出": "sell"}.get(r[5])
        if side is None:
            if number(r[6]) != 0 or "买入" in str(r[5]) or "卖出" in str(r[5]):
                raise ValueError("出现暂不支持的证券变动类型，未写入。")
            continue  # No account transfers, balances or bank identifiers.
        qty, price = abs(number(r[6])), number(r[7])
        net = number(r[11])
        if (
            qty == 0
            or int(qty) != qty
            or price <= 0
            or (side == "buy" and net >= 0)
            or (side == "sell" and net <= 0)
        ):
            raise ValueError("成交数量、均价或收支方向异常。")
        trades.append((dt, symbol(r[3]), side, int(qty), *(fmt(x) for x in r[7:12]), "CNY"))
    return Statement("huatai", start, end, positions, trades, str(owner))
