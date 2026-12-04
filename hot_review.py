"""收盘时采集东方财富全 A 人气前百，并对符合条件的股票逐只复盘。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import math
import re

from swing_plan import SECTORS, amount_text, bars_url, is_st, plan_items
from industry_pool import INDUSTRIES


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
    if is_st(name):
        return name, None, "ST"
    bar = raw["day"][-1]
    if bar[0] != day.isoformat() or not str(quote[30]).startswith(day.strftime("%Y%m%d")):
        raise ValueError("当日行情缺失或停牌")
    close = float(bar[2])
    if not math.isfinite(close) or close <= 0:
        raise ValueError("收盘价待核实")
    return name, close, "超过30元" if close > 30 else ""


def comparable_ranks(snapshot, day):
    """只比较 15:30 起五分钟内实际采集的完整前百。"""
    if not snapshot:
        return None
    try:
        captured = datetime.fromisoformat(snapshot["captured"])
        if captured.tzinfo is None:
            return None
        captured = captured.astimezone(timezone(timedelta(hours=8)))
        rows = snapshot["top"]
        if (str(captured.date()) != str(day) or captured.hour != 15 or not 30 <= captured.minute < 35
                or sorted(rank for rank, _ in rows) != list(range(1, 101))):
            return None
        ranks = {symbol: rank for rank, symbol in rows}
        if len(ranks) == 100 and all(re.fullmatch(r"(?:SH|SZ|BJ)\d{6}", s) for s in ranks):
            return ranks
    except (ValueError, KeyError, TypeError):
        pass
    return None


def session_change(day, quote, code, close):
    """用当日收盘盘口独立核实涨跌，复牌日使用行情源给出的参考前收。"""
    try:
        stamp = str(quote[30])
        if not re.fullmatch(r"\d{14}", stamp):
            return {}
        timestamp = datetime.strptime(stamp, "%Y%m%d%H%M%S")
        last, previous, reported = map(float, (quote[3], quote[4], quote[32]))
        if (quote[2] == code and timestamp.date() == day and timestamp.hour >= 15
                and last == close and last > 0 and previous > 0
                and all(math.isfinite(v) for v in (last, previous, reported))
                and abs((last / previous - 1) * 100 - reported) <= .005001):
            return {"previous_close": previous, "change_1": reported, "quote_time": stamp}
    except (TypeError, ValueError, IndexError, KeyError):
        pass
    return {}


def rank_change(rank, symbol, previous, prior_ranks, fetch):
    if prior_ranks is not None and symbol in prior_ranks:
        prior = prior_ranks[symbol]
        return dict(prior=prior, climb=prior-rank, focus=prior-rank >= SURGE, new=False, rank_basis="同期快照")
    # 完整快照能证明新进及最小升幅；日榜偶尔与 15:30 快照相反。
    result = {}
    if prior_ranks is not None:
        result.update(new=True, min_climb=101-rank, focus=101-rank >= SURGE, rank_basis="同期快照前百之外")
    try:
        history = rank_data(fetch, "getHisList", srcSecurityCode=symbol)
        prior = next((int(r["rank"]) for r in history if r["calcTime"] == previous), 0)
        if prior > 0:
            if prior_ranks is None or prior > 100:
                result.update(prior=prior, climb=prior-rank, focus=prior-rank >= SURGE,
                              new=prior > 100, rank_basis="上一交易日历史日榜补值")
            else:
                result["daily_prior"] = prior
    except ERRORS:
        pass
    return result


def collect(day, top, stamp, fetch, daily_fetch, previous, limit_stocks, captured,
            prior_ranks=None, capacity=None):
    capacity = capacity or {}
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
            data = daily_fetch(bars_url(day, code))
            name, close, exclusion = extract_stock(day, data, symbol)
        except ERRORS as error:
            return {**row, "pending": str(error)}
        row.update(name=name, close=close)
        if exclusion:
            return {**row, "excluded": exclusion}
        quote = data["data"][symbol.lower()]["qt"][symbol.lower()]
        row.update(session_change(day, quote, code, close))
        row["sources"] = {"腾讯日线": bars_url(day, code),
                          "东方财富人气": "https://guba.eastmoney.com/rank/stock?code=" + symbol}
        issues = row["issues"] = []
        if code in capacity:
            pick = capacity[code]
            sector = pick["sector"]
            if close == pick["screen_close"]:
                row.update(capacity_sector=sector, registered=pick["since"], capacity_name=INDUSTRIES[sector],
                           capacity_reason=f"{pick['since']} 入池时近 20 日实际成交额中位数 "
                                           f"{pick['median_amount']/1e8:.2f} 亿元，行业合格股第 {pick['rank']} 名")
            elif rank is None:
                return {**row, "pending": "搜狐与腾讯收盘价不一致"}
            else:
                issues.append("容量入口收盘价跨来源不一致，保留已核实的人气入口")
        if rank is not None:
            row.update(rank_change(rank, symbol, previous, prior_ranks, fetch))
            if "rank_basis" not in row:
                issues.append("前一交易日人气待核实")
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

    ranked = {symbol[2:] for _, symbol in top}
    extra = [(None, ("SH" if c.startswith("60") else "SZ") + c) for c in capacity if c not in ranked]
    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(inspect, [*top, *extra]))
    capacity_rows = records[len(top):]
    records = records[:len(top)]
    rows = [r for r in records if "excluded" not in r and "pending" not in r]
    rows.sort(key=lambda r: (not r.get("focus", False), -r.get("climb", r.get("min_climb", 0)) if r.get("focus") else 0, r["rank"]))
    return {"date": str(day), "captured": captured, "rank_time": stamp, "previous": previous, "rows": rows,
            "excluded": [r for r in records if "excluded" in r], "pending": [r for r in records if "pending" in r],
            "capacity_rows": capacity_rows, "warnings": warnings}


def markdown(report, market, saved_plan=None):
    rows = report["rows"]
    extras = report.get("capacity_rows", [])
    eligible_extras = [r for r in extras if not (r.get("excluded") or r.get("pending"))]
    pool = market.get("industry_pool")
    capacity = f"容量池另入围 {len(eligible_extras)} 只。"
    if pool and not pool["complete"]:
        capacity = (f"容量池已核实另入围 {len(eligible_extras)} 只，其余资格待补核。"
                    if eligible_extras else "容量池待补核。")
    lines = [f"# {report['date']} 收盘人气榜复盘", "",
             f"前百名单采集于 {report.get('rank_captured', report['captured'])}。人气源更新时间抽查为 "
             f"{report['rank_time']}，逐股核对起始于 {report['captured']}（北京时间）。",
             f"全市场前百取得 {report.get('rank_count', 100)} 个名次，符合条件 {len(rows)} 只，剔除 {len(report['excluded'])} 只，"
             f"资格待核 {len(report['pending'])} 只。{capacity}排名较 {report['previous'] or '上一交易日'} "
             f"上升至少 {SURGE} 位的有 {sum(bool(r.get('focus')) for r in rows)} 只。", "",
             *report["warnings"]]
    if pool:
        lines.extend(["## 全市场行业与容量观察池", pool["summary"]])
        if pool.get("checked_at"):
            lines.append(f"中证数据核对时间为 {pool['checked_at']}（北京时间）。")
        if pool["ranked"]:
            table = ["| 行业 | 20 日超额 / 排名 | 5 日超额 / 排名 | 站上 MA20 / 有效 / 全部成分 |",
                     "|---|---:|---:|---:|"]
            for c, q in sorted(pool["sectors"].items(), key=lambda pair: pair[1]["rank20"]):
                breadth = f"{q['above']} / {q['valid']} / {q['members']}" if "valid" in q else "—"
                table.append(f"| {INDUSTRIES[c]} | {q['excess20']:+.2f} / {q['rank20']} | "
                             f"{q['excess5']:+.2f} / {q['rank5']} | {breadth} |")
            lines.append("\n".join(table))
        for c in pool["starting"]:
            q = pool["sectors"][c]
            leaders = "、".join(f"{s['name']}（{s['r5']:+.2f}%）" for s in q.get("leaders5", []))
            catalysts = "、".join(f"[{s['name']}]({s['source']}) {s['reason']}" for s in q.get("catalysts", []))
            amount = f"{q['amount_yi']:.2f} 亿元" if q.get("amount_yi") is not None else "待核实"
            lines.append(f"**启动观察 · {INDUSTRIES[c]}**　当日成交额 {amount}。近五日领涨为"
                         f"{leaders or '待核实'}。成分股涨停催化线索为{catalysts or '待核实'}。")
        for c, r in pool["exits"].items():
            lines.append(f"{c} 结束 {r['since']} 起的观察，原因为{r['reason']}。")
        if pool["pending"]:
            lines.append("容量股留池资格待核：" + "、".join(pool["pending"]) + "。")
        if not pool["complete"]:
            lines.append(f"行业筛选仍有数据待核。指数或成分表待核 {len(pool['errors'])} 项，"
                         f"个股窗口缺失或不可比 {len(pool['missing'])} 只。逐项原因见同日 JSON。")
    focus = [r for r in rows if r.get("focus")]
    if focus:
        summary = ["| 重点个股 | 上一交易日 → 本次 | 收盘 | 个股当日涨跌 | 匹配的热门板块 |",
                   "|---|---:|---:|---:|---|"]
        for r in focus:
            q = market["quotes"].get(r["code"])
            pct = r.get("change_1", q.get("change_1") if q else None)
            change = f"{pct:+.2f}%" if pct is not None else "待核实"
            heat = "、".join(f"{b['name']}（第 {b['rank']}）" for b in r["heat"][:3]) or "暂无同名匹配"
            summary.append(f"| {r['name']} | {r.get('prior', '百名外')} → {r['rank']}（{r.get('rank_basis', '历史日榜')}） | {r['close']:.2f} | {change} | {heat} |")
        lines.append("\n".join(summary))
    for r in rows + eligible_extras:
        if r["code"] in market["missing"]:
            lines.append(f"{r['name']}的 21 日趋势待核，原因是{market['missing'][r['code']]}。")
    for r in rows + eligible_extras:
        code = r["code"]
        climb = f"{r['prior']} → {r['rank']}（{r['climb']:+d} 位）" if "prior" in r else f"当日第 {r['rank']}，前值待核"
        if "min_climb" in r and "prior" not in r:
            climb = f"百名外 → {r['rank']}（至少上升 {r['min_climb']} 位）"
        prefix = "重点 · " if r.get("focus") else ""
        lines.extend(["", f"## {prefix}{r['name']}（{code}）", "",
                      f"收盘 {r['close']:.2f} 元。"])
        if r["rank"] is not None:
            lines.append(f"人气 {climb}{'，新进前百' if r.get('new') else ''}。依据为{r.get('rank_basis', '历史日榜或待核')}。")
        if r.get("capacity_sector"):
            name = r.get("capacity_name") or SECTORS.get(r["capacity_sector"], r["capacity_sector"])
            lines.append(f"{name}容量观察池，{r['capacity_reason']}。")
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
            lines.append(amount_text(q))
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
            if "change_1" in r:
                lines.append(f"当日涨跌 {r['change_1']:+.2f}%，行情参考前收 {r['previous_close']:.2f} 元。")
            lines.append("历史走势待核实：" + market["missing"].get(code, "日线缺失") + "。")
        lines.extend(r["issues"])
        lines.append(" · ".join(f"[{label}]({url})" for label, url in r["sources"].items()))
    if report["pending"]:
        lines.extend(["", "## 资格待核", ""] + [f"- 第 {r['rank']} 名 {r['symbol']}：{r['pending']}" for r in report["pending"]])
    for r in extras:
        if r.get("excluded") or r.get("pending"):
            lines.append(f"容量池 {r['symbol']}：{r.get('excluded') or r['pending']}。")
    if "capacity_rows" in report and "hot_review" in market:
        for study, title in [(False, "次日正式预案"), (True, "次日研究对照")]:
            items = (saved_plan.get("comparisons" if study else "items", []) if saved_plan is not None
                     else plan_items(market, comparisons=study))
            entries = [i for i in items if i.get("code") and "risk_pct" in i]
            qualifier = "（范围待补齐）" if market.get("screening_incomplete") else ""
            observed = [i for i in entries if i.get("variant") == "wide_stop"]
            if observed:
                lines.append("## 次日仅观察（止损距离超过 8%）")
                lines.extend(f"- {i['title']}，确认收盘 {i['cap']:g} 元，回踩低点 {i['stop']:g} 元，"
                             f"止损距离 {i['risk_pct']:.2f}%，计划开仓数量为零。" for i in observed)
            entries = [i for i in entries if i.get("variant") != "wide_stop"]
            lines.append("## " + title + qualifier)
            for wide in (False, True):
                group = [i for i in entries if i["wide_stop"] == wide]
                if wide and group:
                    lines.append("### 止损距离超过 8%")
                lines.extend(f"- {i['title']}，上限 {i['cap']:g}，失效价 {i['stop']:g}，"
                             f"止损距离 {i['risk_pct']:.2f}%。" for i in group)
            if not entries:
                lines.append("已核实范围内暂无可执行的新开仓条目。" if not study else "已核实范围内暂无研究对照。")
        if market.get("comparison_review"):
            lines.extend(["## 上一交易日观察与研究对照回顾", *[f"- {i['title']}。{i['actual']}" for i in market["comparison_review"]]])
    return "\n\n".join(line for line in lines if line) + "\n"
