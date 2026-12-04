"""收盘时采集东方财富全 A 人气前百，并对符合条件的股票逐只复盘。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import math
import re

from swing_plan import bars_url


RANK = "https://emappdata.eastmoney.com/stockrank/"
THS = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/"
STOCK_HEAT = THS + "stock?stock_type=a&type=day&list_type=normal"
SURGE = 50
ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError)


def rank_data(fetch, method, **params):
    result = fetch(RANK + method, {"appId": "appId01", "globalId": "786e4c21-70dc-435a-93bb-38",
                                  "marketType": "000003", **params})
    if result.get("status") != 0:
        raise ValueError("东方财富人气接口返回错误")
    return result["data"]


def top_list(fetch, day):
    records = rank_data(fetch, "getAllCurrentList", pageNo=1, pageSize=100)
    rows = sorted(((int(r["rk"]), r["sc"]) for r in records), key=lambda r: r[0])
    if ([r for r, _ in rows] != list(range(1, 101)) or len({s for _, s in rows}) != 100
            or any(not re.fullmatch(r"(?:SH|SZ|BJ)\d{6}", s) for _, s in rows)):
        raise ValueError("全市场前百名次或股票代码不完整")
    latest = rank_data(fetch, "getCurrentLatest", srcSecurityCode=rows[0][1])
    stamp = datetime.fromisoformat(latest["calcTime"])
    if stamp.date() != day or stamp.hour < 15:
        raise ValueError("尚未取得当日收盘后的人气数据")
    return rows, latest["calcTime"]


def extract_stock(day, quote_data, symbol):
    """当日名称与未复权收盘价独立于均线所需的 21 日历史窗口。"""
    raw = quote_data["data"][symbol.lower()]
    quote = raw["qt"][symbol.lower()]
    name = quote[1].strip()
    if quote[2] != symbol[2:] or not name or name == symbol[2:]:
        raise ValueError("个股名称或代码待核实")
    if re.match(r"^(?:XD|XR|DR)?S?\*?ST", name.upper().replace(" ", "")):
        return name, None, "ST"
    bar = raw["day"][-1]
    if bar[0] != day.isoformat() or not str(quote[30]).startswith(day.strftime("%Y%m%d")):
        raise ValueError("当日行情缺失或停牌")
    close = float(bar[2])
    if not math.isfinite(close) or close <= 0:
        raise ValueError("收盘价待核实")
    return name, close, "超过30元" if close > 30 else ""


def collect(day, top, stamp, fetch, daily_fetch, previous, limit_stocks, captured):
    market_context, warnings = {}, []
    for kind, url, group, key in [
        ("个股", STOCK_HEAT, "stock_list", "code"),
        ("行业", THS + "plate?type=industry", "plate_list", "name"),
        ("概念", THS + "plate?type=concept", "plate_list", "name"),
    ]:
        try:
            result = fetch(url)
            if result.get("status_code") != 0 or not result["data"][group]:
                raise ValueError("榜单为空或返回错误")
            market_context[kind] = {r[key]: r for r in result["data"][group]}
        except ERRORS as error:
            market_context[kind] = {}
            warnings.append(f"{kind}同花顺热榜待核实（{error}）")
    limits = {r["code"]: r for r in limit_stocks}

    def inspect(pair):
        rank, symbol = pair
        code = symbol[2:]
        row = {"rank": rank, "code": code, "symbol": symbol}
        if not symbol.startswith(("SH60", "SZ00")):
            return {**row, "excluded": "非沪深主板"}
        try:
            name, close, exclusion = extract_stock(day, daily_fetch(bars_url(day, code)), symbol)
        except ERRORS as error:
            return {**row, "pending": str(error)}
        row.update(name=name, close=close)
        if exclusion:
            return {**row, "excluded": exclusion}
        row["sources"] = {"腾讯日线": bars_url(day, code),
                          "东方财富人气": "https://guba.eastmoney.com/rank/stock?code=" + symbol}
        issues = row["issues"] = []
        try:
            history = rank_data(fetch, "getHisList", srcSecurityCode=symbol)
            positions = {r["calcTime"]: int(r["rank"]) for r in history}
            prior = positions[previous]
            if prior < 1:
                raise ValueError("无有效前排名")
            row.update(prior=prior, climb=prior-rank, new=prior > 100, focus=prior-rank >= SURGE)
        except ERRORS:
            issues.append("前一交易日人气日榜待核实")
        related = market_context["个股"].get(code, {})
        tags = set((related.get("tag") or {}).get("concept_tag") or [])
        row["tags"] = sorted(tags)
        if related:
            row["sources"]["同花顺个股热榜"] = STOCK_HEAT
        row["analysis"] = " ".join(str(related.get("analyse") or "").split())[:420]
        limit = limits.get(code, {})
        if limit.get("reason_status") == "available":
            row["limit_reason"] = limit["reason"]
            row["sources"]["同花顺涨停归因"] = limit["reason_url"]
        secid = ("1." if symbol.startswith("SH") else "0.") + code
        board_url = ("https://push2.eastmoney.com/api/qt/slist/get?spt=3&secid=" + secid
                     + "&fields=f12,f14,f3&pn=1&pz=150&fltt=2&np=1")
        try:
            boards = fetch(board_url)["data"]["diff"]
            if not isinstance(boards, list) or not boards:
                raise ValueError("无板块数据")
            tags.update(b["f14"] for b in boards)
            row["boards"] = [{"name": b["f14"], "change": b.get("f3")} for b in boards[:3]]
            row["sources"]["东方财富所属板块"] = board_url
        except ERRORS:
            issues.append("东方财富所属板块待核实")
        row["heat"] = []
        for kind, param in [("行业", "industry"), ("概念", "concept")]:
            matches = sorted((r for name, r in market_context[kind].items() if name in tags),
                             key=lambda r: int(r["order"]))
            row["heat"].extend({"type": kind, "name": r["name"], "rank": r["order"],
                                "change": r.get("rise_and_fall"), "breadth": r.get("tag")} for r in matches)
            if matches:
                row["sources"][f"同花顺{kind}热榜"] = THS + "plate?type=" + param
        notice_url = ("https://np-anotice-stock.eastmoney.com/api/security/ann?sr=-1&page_size=8"
                      "&page_index=1&ann_type=A&stock_list=" + code)
        try:
            notices = []
            for n in fetch(notice_url)["data"]["list"]:
                when = str(n.get("display_time") or "")[:19]
                if (not when or not (str(day-timedelta(days=7)) <= when <= captured[:19].replace("T", " "))
                        or not any(c["stock_code"] == code for c in n["codes"])):
                    continue
                notices.append({"time": when, "title": n["title"], "url":
                                f"https://data.eastmoney.com/notices/detail/{code}/{n['art_code']}.html"})
            row["notices"] = notices[:3]
        except ERRORS:
            issues.append("近期公告待核实")
        return row

    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(inspect, top))
    rows = [r for r in records if "excluded" not in r and "pending" not in r]
    rows.sort(key=lambda r: (not r.get("focus", False), -r.get("climb", 0) if r.get("focus") else 0, r["rank"]))
    return {"date": str(day), "captured": captured, "rank_time": stamp, "previous": previous, "rows": rows,
            "excluded": [r for r in records if "excluded" in r], "pending": [r for r in records if "pending" in r],
            "warnings": warnings}


def markdown(report, market):
    rows = report["rows"]
    lines = [f"# {report['date']} 收盘人气榜复盘", "",
             f"前百名单采集于 {report.get('rank_captured', report['captured'])}。人气源更新时间抽查为 "
             f"{report['rank_time']}，逐股核对起始于 {report['captured']}（北京时间）。",
             f"全市场前 100 中，符合条件 {len(rows)} 只，剔除 {len(report['excluded'])} 只，"
             f"资格待核 {len(report['pending'])} 只。排名较 {report['previous'] or '上一交易日'} 日榜"
             f"上升至少 {SURGE} 位的有 {sum(bool(r.get('focus')) for r in rows)} 只。", "",
             *report["warnings"]]
    focus = [r for r in rows if r.get("focus")]
    if focus:
        summary = ["| 重点个股 | 上一交易日 → 本次 | 收盘 | 个股当日涨跌 | 匹配的热门板块 |",
                   "|---|---:|---:|---:|---|"]
        for r in focus:
            q = market["quotes"].get(r["code"])
            change = f"{q['change_1']:+.2f}%" if q else "待核实"
            heat = "、".join(f"{b['name']}（第 {b['rank']}）" for b in r["heat"][:3]) or "暂无同名匹配"
            summary.append(f"| {r['name']} | {r['prior']} → {r['rank']} | {r['close']:.2f} | {change} | {heat} |")
        lines.append("\n".join(summary))
    for r in rows:
        code = r["code"]
        climb = f"{r['prior']} → {r['rank']}（{r['climb']:+d} 位）" if "prior" in r else f"当日第 {r['rank']}，前值待核"
        prefix = "重点 · " if r.get("focus") else ""
        lines.extend(["", f"## {prefix}{r['name']}（{code}）", "",
                      f"收盘 {r['close']:.2f} 元。人气 {climb}{'，新进前百' if r.get('new') else ''}。"])
        if r["analysis"]:
            lines.append("同花顺热榜解读节选：" + r["analysis"])
        if r.get("limit_reason"):
            lines.append("同花顺当日涨停归因：" + r["limit_reason"])
        if not r["analysis"] and not r.get("limit_reason"):
            lines.append("热度变化原因待核实。")
        for n in r.get("notices", []):
            timing = "，收盘后披露" if n["time"] > report["date"] + " 15:00:00" else ""
            lines.append(f"公告线索（{n['time']}{timing}）[{n['title']}]({n['url']})。")
        if r.get("boards"):
            lines.append("所属板块当日表现：" + "、".join(f"{b['name']} {b['change']}%" for b in r["boards"]) + "。")
        if r["tags"]:
            lines.append("同花顺概念标签：" + "、".join(r["tags"]) + "。")
        if r["heat"]:
            lines.append("同名板块热榜：" + "、".join(f"{b['name']}（{b['type']}第 {b['rank']}，"
                         f"{b['change']}%，{b['breadth'] or '涨停数待核'}）" for b in r["heat"]) + "。")
        else:
            lines.append("采集到的行业与概念热榜中未匹配到同名板块。")
        q = market["quotes"].get(code)
        if q:
            volume = q["volume_lots"]
            lines.append(f"当日涨跌 {q['change_1']:+.2f}%，20 个交易日涨跌 {q['return_20']:+.2f}%，"
                         f"较近 20 日最高价 {q['from_high_20']:+.2f}%。MA5 / MA10 / MA20 为 "
                         f"{q['ma5']:.2f} / {q['ma10']:.2f} / {q['ma20']:.2f} 元，今日量为昨日的 "
                         f"{volume[-1]/volume[-2]:.2f} 倍。" + ("两日回踩已确认。" if q["confirmed"] else "未形成两日回踩确认。"))
            if r.get("focus"):
                if q["change_1"] < 0:
                    lines.append("排名跃升当天股价下跌，重点核对风险披露和放量抛售。")
                elif r["heat"]:
                    leader = r["heat"][0]
                    lines.append(f"排名跃升当天个股上涨；同时关注的{leader['name']}当日涨跌 "
                                 f"{leader['change']}%，可据此核对板块方向与个股是否一致。")
        else:
            lines.append("历史走势待核实：" + market["missing"].get(code, "日线缺失") + "。")
        lines.extend(r["issues"])
        lines.append(" · ".join(f"[{label}]({url})" for label, url in r["sources"].items()))
    if report["pending"]:
        lines.extend(["", "## 资格待核", ""] + [f"- 第 {r['rank']} 名 {r['symbol']}：{r['pending']}" for r in report["pending"]])
    return "\n\n".join(line for line in lines if line) + "\n"
