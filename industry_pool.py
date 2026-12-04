"""中证全指行业强度、成分广度及五个交易日的容量股观察池。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
import json
import math
import re
from statistics import median
from time import sleep
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import BadZipFile

from swing_plan import is_st


BENCH = "000985"
# 全指行业编制方案附录的 32 个二级指数，加上仅有一个二级行业的三个一级指数。
INDUSTRIES = {
    "932077": "能源", "H30187": "化工", "931936": "有色金属", "931935": "钢铁",
    "931934": "非金属材料", "931937": "造纸与包装", "932143": "航空航天与国防",
    "931931": "建筑装饰", "931932": "电力设备", "H30166": "机械制造", "931933": "环保",
    "H30170": "商业服务与用品", "H30171": "交通运输", "H30164": "乘用车及零部件",
    "H30196": "耐用消费品", "931938": "纺织服装与珠宝", "H30173": "消费者服务",
    "H30175": "零售业", "H30177": "食品、饮料与烟草", "930910": "农牧渔",
    "931939": "家庭与个人用品", "931940": "医疗", "H30179": "医药", "399986": "银行",
    "931941": "其他金融", "H30211": "资本市场", "H30186": "保险", "H30182": "计算机",
    "H30183": "电子", "H30184": "半导体", "932144": "电信服务",
    "932145": "通信设备及技术服务", "H30174": "传媒", "932086": "公用事业", "931775": "房地产",
}
PERF = "https://www.csindex.com.cn/csindex-home/exportExcel/downloadindex-perf?language=CH"
CONS = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/{}cons.xls"
HISTORY = "https://q.stock.sohu.com/hisHq?"
TENURE = 5
PER_SECTOR = 3
ERRORS = (OSError, ValueError, TypeError, IndexError, KeyError, ImportError, BadZipFile)
INCOMPARABLE = {"日线缺日或停牌", "涨跌额与前收不连续"}


def download(url, body=None):
    request = Request(url, data=json.dumps(body).encode() if body is not None else None,
                      headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=15) as response:
                return response.read()
        except OSError:
            if attempt == 2:
                raise
            sleep(attempt + 1)


def prices(values):
    closes = [float(x) for x in values]
    if len(closes) != 21 or not all(math.isfinite(x) and x > 0 for x in closes):
        raise ValueError("须有 21 个对齐交易日的有效收盘价")
    return dict(close=closes[-1], ma20=sum(closes[-20:]) / 20,
                r5=(closes[-1] / closes[-6] - 1) * 100, r20=(closes[-1] / closes[0] - 1) * 100)


def index_quotes(dates, read):
    import openpyxl
    compact = [d.replace("-", "") for d in dates]
    groups = {c: [] for c in (BENCH, *INDUSTRIES)}
    query = [dict(indexCode=c, startDate=compact[0], endDate=compact[-1]) for c in groups]
    book = openpyxl.load_workbook(BytesIO(read(PERF, query)), read_only=True)
    try:
        sheet = book.active
        sheet.reset_dimensions()  # 中证导出文件的 declared dimension 为 A1。
        rows = sheet.values
        header = next(rows, ())
        if len(header) < 15 or "Close" not in header[9] or "亿元" not in header[13]:
            raise ValueError("中证行情导出列或成交额单位变更")
        for row in rows:
            if row[1] in groups:
                groups[row[1]].append(row)
    finally:
        book.close()
    quotes, errors = {}, {}
    for c, rows in groups.items():
        rows.sort(key=lambda r: str(r[0]))
        try:
            sessions = [str(r[0]) for r in rows]
            if not sessions:
                raise ValueError("中证行情导出未返回该指数的数据")
            if sessions[-1] < compact[-1]:
                latest = datetime.strptime(sessions[-1], "%Y%m%d").date()
                raise ValueError(f"中证日线最新为 {latest}，{dates[-1]} 收盘数据待发布")
            if sessions != compact:
                raise ValueError("中证日线窗口有缺日、重复或额外日期，无法按相同交易日排名")
            last = rows[-1]
            quotes[c] = {**prices(r[9] for r in rows), "members": int(last[14]),
                         "amount_yi": float(last[13]) if last[13] is not None else None}
        except ERRORS as exc:
            errors[c] = str(exc)
    return quotes, errors


def constituents(code, day, expected, read):
    import xlrd
    try:
        sheet = xlrd.open_workbook(file_contents=read(CONS.format(code))).sheet_by_index(0)
    except xlrd.XLRDError as exc:
        raise ValueError("成分表格式无效") from exc
    members = {}
    for row in list(sheet.get_rows())[1:]:
        stamp, index, _, _, symbol, name = (str(c.value).strip() for c in row[:6])
        if (stamp != day.replace("-", "") or index != code or not re.fullmatch(r"\d{6}", symbol)
                or not name or symbol in members):
            raise ValueError("成分日期、代码或名称不符")
        members[symbol] = name
    if len(members) != expected or not members:
        raise ValueError("成分数与当日指数记录不符")
    return members


def member_quote(rows, dates):
    if [r[0] for r in rows] != dates:
        raise ValueError("日线缺日或停牌")
    q = prices(r[2] for r in rows)
    amounts = []
    for prev, r in zip(rows, rows[1:]):
        # 未复权收盘与来源涨跌额须连贯，避免除权被计作趋势涨跌。
        if abs(float(r[2]) - float(prev[2]) - float(r[3])) > .00501:
            raise ValueError("涨跌额与前收不连续")
        try:
            low, high, lots, amount = map(float, r[5:9])
            yuan = amount * 10000  # 搜狐成交额为万元，成交量取整至手。
            if not (math.isfinite(yuan) and yuan > 0 and 0 < low <= high
                    and low * max(lots - 1, 0) * 100 - 51 <= yuan <= high * (lots + 1) * 100 + 51):
                continue
            amounts.append(yuan)
        except (ValueError, TypeError):
            continue
    return {**q, "median_amount": median(amounts) if len(amounts) == 20 else None}


def batch_quotes(codes, dates, read):
    url = HISTORY + urlencode(dict(code=",".join("cn_" + c for c in codes),
                                   start=dates[0].replace("-", ""), end=dates[-1].replace("-", ""),
                                   stat=0, order="A"), safe=",")
    rows = json.loads(read(url).decode("gb18030"))
    if not isinstance(rows, list):
        raise ValueError("搜狐日线批次缺失")
    if not any(r.get("status") == 0 and r.get("hq") and r["hq"][-1][0] == dates[-1] for r in rows):
        raise ValueError("该批次尚无目标交易日收盘")
    quotes, missing = {}, dict.fromkeys(codes, "日线未返回")
    for record in rows:
        code = str(record.get("code", "")).removeprefix("cn_")
        if code not in missing or record.get("status") != 0:
            continue
        try:
            quotes[code] = member_quote(record["hq"], dates)
            del missing[code]
        except ERRORS as exc:
            missing[code] = str(exc)
    return quotes, missing


def read_many(keys, reader, workers=8):
    def one(key):
        try:
            return key, reader(key), ""
        except ERRORS as exc:
            return key, None, str(exc)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, keys))


def rank_sectors(sectors, benchmark):
    strong, starting = [], []
    for period in (5, 20):
        field = f"r{period}"
        ranked = sorted(sectors, key=lambda c: (-sectors[c][field], c))
        for rank, code in enumerate(ranked, 1):
            row = sectors[code]
            row[f"rank{period}"] = rank
            row[f"excess{period}"] = row[field] - benchmark[field]
    # 百分位取向上整数，代码为同值时的稳定次序。
    top20, top5 = math.ceil(len(sectors) * .2), math.ceil(len(sectors) * .1)
    for code, row in sorted(sectors.items(), key=lambda pair: pair[1]["rank20"]):
        if row["rank20"] <= top20 and row["excess20"] > 0 and row["close"] > row["ma20"]:
            strong.append(code)
        if row["rank20"] > top20 and row["rank5"] <= top5 and row["excess5"] > 0:
            starting.append(code)
    return strong, sorted(starting, key=lambda c: sectors[c]["rank5"])


def eligible(code, name, q):
    return code.startswith(("60", "00")) and not is_st(name) and q["close"] <= 30


def assess_sector(row, members, quotes):
    valid = [c for c in members if c in quotes]
    above = [c for c in valid if quotes[c]["close"] > quotes[c]["ma20"]]
    candidates = [c for c in above if eligible(c, members[c], quotes[c]) and quotes[c]["r20"] >= row["r20"]]
    ranked = sorted((c for c in candidates if quotes[c]["median_amount"] is not None),
                    key=lambda c: (-quotes[c]["median_amount"], c))
    row.update(valid=len(valid), above=len(above), amount_missing=[c for c in candidates if c not in ranked])
    row["leaders5"] = [{"code": c, "name": members[c], "r5": quotes[c]["r5"]}
                       for c in sorted(valid, key=lambda c: (-quotes[c]["r5"], c))[:3]]
    return bool(valid and len(above) * 2 >= len(valid)), ranked[:PER_SECTOR]


def follow(dates, old, picks, sectors, members, quotes):
    day = dates[-1]
    active, pending, exits = {}, {}, {}
    for code, saved in old.items():
        sector = saved["sector"]
        q, index = quotes.get(code), sectors.get(sector)
        reason = ""
        if saved["since"] not in dates[-TENURE:]:
            reason = "五个交易日到期"
        elif index and index["close"] < index["ma20"]:
            reason = "行业收盘跌破 MA20"
        elif sector in members and code not in members[sector]:
            reason = "已调出行业指数"
        elif q and q["close"] < q["ma20"]:
            reason = "个股收盘跌破 MA20"
        elif not q or not index or sector not in members:
            pending[code] = saved
            continue
        elif not eligible(code, members[sector][code], q):
            reason = "当日主板、名称或价格资格不符"
        elif saved.get("verified") != dates[-2]:
            reason = "跟踪期间缺少连续收盘核验"
        if reason:
            exits[code] = dict(sector=sector, since=saved["since"], reason=reason)
        else:
            active[code] = {**saved, "verified": day, "screen_close": q["close"]}
    for code, pick in picks.items():
        if code not in active:
            active[code] = {**pick, "since": day, "verified": day, "screen_close": quotes[code]["close"]}
            pending.pop(code, None)
    return active, pending, exits


def collect(dates, previous, limits, read=download):
    if len(dates) != 21 or dates != sorted(set(dates)):
        raise ValueError("行业筛选需要 21 个有序且唯一的交易日期")
    try:
        sectors, errors = index_quotes(dates, read)
    except ERRORS as exc:
        sectors, errors = {}, {"指数行情导出": str(exc)}
    benchmark = sectors.pop(BENCH, None)
    ranked = bool(benchmark and len(sectors) == len(INDUSTRIES))
    front, starting = rank_sectors(sectors, benchmark) if ranked else ([], [])
    old = {**previous.get("pending", {}), **previous.get("active", {})}
    needed = set(front + starting)
    needed.update(r["sector"] for r in old.values() if r["since"] in dates[-TENURE:])
    members = {}
    for c, data, error in read_many(sorted(needed & sectors.keys()),
                                   lambda c: constituents(c, dates[-1], sectors[c]["members"], read)):
        if error:
            errors[c] = error
        else:
            members[c] = data
    codes = sorted({c for sector in front + starting for c in members.get(sector, {})} |
                   {c for c, r in old.items() if c in members.get(r["sector"], {})})
    chunks = [codes[i:i+30] for i in range(0, len(codes), 30)]
    quotes, missing = {}, {}
    for batch, data, error in read_many(chunks, lambda batch: batch_quotes(batch, dates, read), workers=3):
        if error:
            missing.update(dict.fromkeys(batch, error))
        else:
            quotes.update(data[0])
            missing.update(data[1])
    strong, picks = [], {}
    strength_complete = ranked
    for sector in front + starting:
        if sector not in members:
            if sector in front:
                strength_complete = False
            continue
        names, row = members[sector], sectors[sector]
        breadth_ok, top = assess_sector(row, names, quotes)
        row["constituents"] = {c: {"name": name, **quotes.get(c, {})} for c, name in names.items()}
        if sector in starting:
            row["catalysts"] = [{"code": r["code"], "name": names[r["code"]], "reason": r["reason"],
                                 "source": r["reason_url"]} for r in limits
                                if r["code"] in names and r.get("reason_status") == "available"]
        else:
            unresolved = any(c in missing and missing[c] not in INCOMPARABLE for c in names)
            if unresolved or not row["valid"]:
                strength_complete = False
            elif breadth_ok:
                strong.append(sector)
            if sector in strong and not row["amount_missing"]:
                for rank, code in enumerate(top, 1):
                    picks[code] = dict(sector=sector, name=names[code], rank=rank,
                                       median_amount=quotes[code]["median_amount"])
    active, pending, exits = follow(dates, old, picks, sectors, members, quotes)
    # 逐股窗口不可比属于有记录的排除；接口空白需要再核。
    incomplete = (errors or pending or any(reason not in INCOMPARABLE for reason in missing.values())
                  or any(not sectors[c].get("valid") or sectors[c].get("amount_missing") for c in front + starting))
    strong_label = "、".join(INDUSTRIES[c] for c in strong) or ("暂无" if strength_complete else "待核实")
    starting_label = "、".join(INDUSTRIES[c] for c in starting) or ("暂无" if ranked else "待核实")
    summary = (f"行业指数覆盖 {len(sectors)}/{len(INDUSTRIES)}，中证全指基准{'已核实' if benchmark else '待核实'}。"
               f"强势行业为{strong_label}。启动观察为{starting_label}。")
    if len(errors) == len(INDUSTRIES) + 1 and len(set(errors.values())) == 1:
        summary += f"基准和全部行业的返回结果一致：{errors[BENCH]}。"
    return dict(date=dates[-1], benchmark=benchmark, sectors=sectors, ranked=ranked, strong=strong,
                strength_complete=strength_complete, summary=summary,
                starting=starting, active=active, pending=pending, exits=exits, errors=errors,
                missing=missing, complete=not incomplete, index_source=PERF, constituents_source=CONS, stock_source=HISTORY)
