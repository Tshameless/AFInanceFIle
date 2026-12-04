"""收盘波段观察池、次日预案与按原条件验收。仅使用截至指定交易日的日线。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode


BENCHMARK = "510300", "沪深300ETF"
SECTORS = {"512720": "计算机ETF", "512480": "半导体ETF", "516020": "化工ETF", "159928": "主要消费ETF"}
NAMES = {BENCHMARK[0]: BENCHMARK[1], **SECTORS}


def bars_url(day, code):
    symbol = ("sh" if code.startswith(("5", "6")) else "sz") + code
    start = day - timedelta(days=65)
    return "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?" + urlencode(
        {"param": f"{symbol},day,{start},{day},64,"})


def read_bars(day, code, fetch):
    symbol = ("sh" if code.startswith(("5", "6")) else "sz") + code
    start = day - timedelta(days=65)
    url = bars_url(day, code)
    result = fetch(url)
    rows = result["data"][symbol]["day"] if result["code"] == 0 else []
    dates = [r[0] for r in rows]
    if (len(rows) < 21 or dates != sorted(set(dates)) or dates[0] < start.isoformat()
            or dates[-1] != day.isoformat()):
        raise ValueError("日线日期、顺序或窗口不完整")
    bars = []
    for row in rows[-21:]:
        if any(isinstance(flag, dict) and flag for flag in row[6:]):
            raise ValueError("窗口内有除权等附注，待核对可比价格")
        opening, close, high, low, volume = map(Decimal, row[1:6])
        if not (all(v.is_finite() for v in (opening, close, high, low, volume))
                and 0 < low <= min(opening, close) <= max(opening, close) <= high and volume > 0):
            raise ValueError("日线价格或成交量无效")
        bars.append((opening, close, high, low, volume))
    return url, dates[-21:], bars


def metrics(bars):
    opening, close, high, low, volume = bars[-1]
    _, prev, prev_high, prev_low, prev_vol = bars[-2]
    closes = [b[1] for b in bars]
    ma5, ma10, ma20 = (sum(closes[-n:]) / n for n in (5, 10, 20))
    p5, p10, p20 = (sum(closes[-n-1:-1]) / n for n in (5, 10, 20))
    retest = (any(prev_low <= line <= prev_high for line in (p5, p10, p20))
              and prev >= max(p10, p20) and prev_vol < bars[-3][4])
    confirmed = (retest and close > ma5 > ma10 > ma20 and close > opening and close > prev
                 and volume > prev_vol and low > prev_low)
    return {
        "open": float(opening), "high": float(high), "low": float(low), "close": float(close),
        "ma5": float(ma5), "ma10": float(ma10), "ma20": float(ma20),
        "change_1": float((close / prev - 1) * 100),
        "from_high_20": float((close / max(b[2] for b in bars[-20:]) - 1) * 100),
        "return_20": float((close / closes[0] - 1) * 100),
        "confirmed": confirmed, "stop": float(prev_low),
        "pullback_close": float(prev), "pullback_high": float(prev_high),
        "pullback_mas": [float(line) for line in (p5, p10, p20)],
        "volume_lots": [float(b[4]) for b in bars[-3:]],
        # 腾讯日线量单位为手。最低价乘股数给出当日成交额可证明的下界。
        "amount_floor": float(low * volume * 100),
    }


def collect_market(day, fetch, extra_codes=()):
    def read(code):
        try:
            return code, read_bars(day, code, fetch), None
        except (OSError, ValueError, TypeError, KeyError, IndexError, InvalidOperation) as error:
            return code, None, str(error)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(read, dict.fromkeys([*NAMES, *extra_codes])))
    reference = next((data[1] for code, data, _ in results if code == BENCHMARK[0] and data), None)
    quotes, missing = {}, {}
    for code, data, error in results:
        if not data:
            missing[code] = error
        elif not reference or data[1] != reference:
            missing[code] = "与宽基的 21 个交易日期未对齐"
        else:
            quotes[code] = {**metrics(data[2]), "source": data[0]}
    return {"date": day.isoformat(), "dates": reference or [], "quotes": quotes, "missing": missing}


def sector_ranking(quotes, sectors, benchmark):
    bench = quotes.get(benchmark)
    if not bench:
        return []
    rows = [(code, quotes[code]["return_20"] - bench["return_20"]) for code in sectors if code in quotes]
    return sorted(rows, key=lambda row: (-row[1], row[0]))


def strong_sectors(quotes, ranking, expected):
    if len(ranking) != expected:
        return []
    return [code for code, excess in ranking[:2] if excess > 0 and quotes[code]["close"] > quotes[code]["ma20"]]


def entry_item(code, q, sector, stock=None):
    cap, stop = q["close"], q["stop"]
    risk = Decimal(str(cap)) - Decimal(str(stop))
    origin = f"入选行业为{NAMES[sector]}。" if sector else "宽基 ETF 独立筛选。"
    if stock:
        floor = q["amount_floor"] / 100_000_000
        origin = (f"东方财富人气第 {stock['rank']} 名，当日成交额下界 {floor:.3f} 亿元。" +
                   ("已确认达到 5 亿元。" if q["amount_floor"] >= 500_000_000 else "是否达到 5 亿元待核实。"))
    prior, pullback, confirm = q["volume_lots"]
    return {
        "id": "entry_" + code, "code": code, "title": f"{stock['name'] if stock else NAMES[code]}（{code}）回踩确认",
        "cap": cap, "stop": stop,
        "expectation": origin + f"回踩日量为前一日的 {pullback/prior:.2%}，确认日量为回踩日的 {confirm/pullback:.2%}。"
                       f"收 {cap:g}，MA5 / MA10 / MA20 分别为 {q['ma5']:.3f} / {q['ma10']:.3f} / {q['ma20']:.3f}。",
        "check": f"仅下一交易日。最新成交价与有量卖一均须高于 {stop:g} 元且不超过 {cap:g} 元，"
                 f"核对可成交数量后限价买入。首次触及 {stop:g} 元即取消未成交部分，收盘余单到期。",
        "sizing": f"按最高接受价计算，每股或每份计划价差 {risk:f} 元。数量上限取单笔风险预算除以该价差、"
                  f"可用买入金额除以 {cap:g} 的较小值。预留费用和滑点，按交易单位向下取整。预算未定或不足一个交易单位时跳过。",
        "exit": f"从买入当日收盘起，收盘 ≤ {stop:g} 元或收盘 < 当日 MA20，下一可卖时点清仓。"
                "其余情形首次收盘 < 当日 MA10 减半，同一笔只减一次。清仓优先，部分成交仅续办剩余目标。",
    }


def plan_items(market):
    quotes = market["quotes"]
    ranking = sector_ranking(quotes, SECTORS, BENCHMARK[0])
    strong = strong_sectors(quotes, ranking, len(SECTORS))
    ranks = "，".join(f"{NAMES[c]} {excess:+.2f}" for c, excess in ranking)
    coverage = f"行业覆盖 {len(ranking)}/{len(SECTORS)}。"
    items = [{
        "id": "sectors", "title": "行业 ETF 相对沪深300ETF 的强弱",
        "expectation": coverage + (f"20 日超额收益（百分点，强到弱）为 {ranks}。" if ranks else "排名待核实。")
                       + "符合主线条件：" + ("、".join(NAMES[c] for c in strong) or "暂无可确认行业") + "。",
        "check": "下一收盘重新排名。原行业仍在四只行业 ETF 的前二、超额收益为正且收盘>MA20，计为延续。",
        "leaders": strong, "complete": len(ranking) == len(SECTORS),
        "sectors": {code: NAMES[code] for code in SECTORS}, "benchmark": BENCHMARK[0],
    }]
    universe = {**{c: c for c in strong}, BENCHMARK[0]: None}
    hot = market.get("hot_review", {})
    stocks = {row["code"]: row for row in hot.get("rows", [])}
    universe.update(dict.fromkeys(stocks))
    for code, sector in universe.items():
        q = quotes.get(code)
        if not q or not q["confirmed"]:
            continue
        if code in stocks and (q["close"] > 30 or q["close"] != stocks[code]["close"]):
            continue
        items.append(entry_item(code, q, sector, stocks.get(code)))
    if len(items) == 1:
        complete = bool(hot) and not hot["pending"] and len(ranking) == len(SECTORS) and all(c in quotes for c in universe)
        items.append({
            "id": "entry", "title": "次日新开仓观察", "complete": complete,
            "expectation": "观察范围内没有符合全部条件的候选。" if complete else "覆盖不全，已核实范围内没有确认候选。",
            "check": "本原案没有可执行的开仓条目。下一收盘重新筛选。",
        })
    return items


def review_item(item, market):
    key = item["id"]
    quotes = market.get("quotes", {})
    status = "证据不足"
    action = "补核当时的报价、可卖数量及账户成交回报。"
    if key == "holdings":
        actual = "持仓、初始失效价、既往减仓及实际退出须用账户记录逐笔核对。"
    elif key == "sectors":
        sectors = item["sectors"]
        ranking = sector_ranking(quotes, sectors, item["benchmark"])
        action = "按同一宽基、行业名单与日期窗口复核排名。"
        if not item["complete"]:
            actual = "原案行业日线覆盖不足，缺少可验收的完整排名。"
        elif not item["leaders"]:
            status, actual = "未触发", "原案没有符合条件的行业。"
        elif len(ranking) != len(sectors):
            actual = f"目标日行业覆盖 {len(ranking)}/{len(sectors)}，排名待核实。"
        else:
            leaders = strong_sectors(quotes, ranking, len(sectors))
            kept = [c for c in item["leaders"] if c in leaders]
            status = "兑现" if len(kept) == len(item["leaders"]) else "部分兑现" if kept else "未兑现"
            names = "、".join(sectors[c] for c in kept) or "无"
            actual = f"原案行业延续 {len(kept)}/{len(item['leaders'])}（{names}）。"
    elif key == "entry":
        status = "未触发" if item["complete"] else "证据不足"
        actual, action = item["expectation"], "到期后按下一份原案跟踪。"
    else:
        q = quotes.get(item["code"])
        if not q:
            actual = "缺少目标日可比日线。"
        else:
            actual = f"目标日开 {q['open']:g}、低 {q['low']:g}、高 {q['high']:g}、收 {q['close']:g}。"
            if q["open"] <= item["stop"] or q["low"] > item["cap"]:
                status = "未触发"
                actual += "开盘已失效或全天最低成交价高于上限。"
            else:
                actual += "日线与观察区间相交，卖一数量、盘中先后及账户成交待核实。"
    problem = {"证据不足": "所需证据尚未齐全。", "未触发": "原案没有满足触发条件。",
               "未兑现": "原行业未延续筛选优势。", "部分兑现": "部分行业掉出原筛选条件。",
               "兑现": "只验收行业相对强弱，交易盈亏另计。"}[status]
    return {"status": status, "actual": actual, "problem": problem, "next_time": action}
