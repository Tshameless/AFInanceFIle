"""收盘波段观察池、次日预案与按原条件验收。仅使用截至指定交易日的日线。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from functools import lru_cache
import re
from urllib.parse import urlencode


BENCHMARK = "510300", "沪深300ETF"
SECTORS = {"512720": "计算机ETF", "512480": "半导体ETF", "516020": "化工ETF", "159928": "主要消费ETF"}
NAMES = {BENCHMARK[0]: BENCHMARK[1], **SECTORS}
# 同一份未复权日线重试仍不可比较，这两类记录只展示可独立核实的收盘行情。
INCOMPARABLE_WINDOWS = {"窗口内有除权等附注，待核对可比价格", "与宽基的 21 个交易日期未对齐"}


def is_st(name):
    return bool(re.match(r"^(?:XD|XR|DR)?S?\*?ST", name.upper().replace(" ", "")))


def low_board_candidates(stocks, max_price=30, streaks=(1, 2)):
    rows = []
    seen = set()
    for s in stocks or []:
        code = str(s.get("code", ""))
        name = s.get("name", "")
        price = s.get("price")
        streak = s.get("streak")
        if (not code.startswith(("60", "00")) or is_st(name) or code in seen
                or price is None or price <= 0 or price > max_price
                or streak not in streaks):
            continue
        seen.add(code)
        rows.append({
            "code": code,
            "name": name,
            "close": float(price),
            "rank": None,
            "low_board_streak": int(streak),
            "industry": s.get("industry", ""),
        })
    return rows


def bars_url(day, code):
    symbol = ("sh" if code.startswith(("5", "6")) else "sz") + code
    start = day - timedelta(days=65)
    return "https://ifzq.gtimg.cn/appstock/app/fqkline/get?" + urlencode(
        {"param": f"{symbol},day,{start},{day},64,"})


def read_bars(day, code, fetch, window=21):
    symbol = ("sh" if code.startswith(("5", "6")) else "sz") + code
    start = day - timedelta(days=65)
    url = bars_url(day, code)
    result = fetch(url)
    rows = result["data"][symbol]["day"] if result["code"] == 0 else []
    dates = [r[0] for r in rows]
    if (len(rows) < window or dates != sorted(set(dates)) or dates[0] < start.isoformat()
            or dates[-1] != day.isoformat()):
        raise ValueError("日线日期、顺序或窗口不完整")
    bars = []
    for row in rows[-window:]:
        if any(isinstance(flag, dict) and flag for flag in row[6:]):
            raise ValueError("窗口内有除权等附注，待核对可比价格")
        opening, close, high, low, volume = map(Decimal, row[1:6])
        if not (all(v.is_finite() for v in (opening, close, high, low, volume))
                and 0 < low <= min(opening, close) <= max(opening, close) <= high and volume > 0):
            raise ValueError("日线价格或成交量无效")
        bars.append((opening, close, high, low, volume))
    return url, dates[-window:], bars


def metrics(bars):
    opening, close, high, low, volume = bars[-1]
    _, prev, prev_high, prev_low, prev_vol = bars[-2]
    closes = [b[1] for b in bars]
    ma5, ma10, ma20 = (sum(closes[-n:]) / n for n in (5, 10, 20))
    p5, p10, p20 = (sum(closes[-n-1:-1]) / n for n in (5, 10, 20))
    retest = (any(prev_low <= line <= prev_high for line in (p5, p10, p20))
              and prev >= p20 and prev_vol < bars[-3][4])
    confirmation = retest and close > ma5 > ma10 > ma20 and close > opening and close > prev and volume > prev_vol
    return {
        "open": float(opening), "high": float(high), "low": float(low), "close": float(close),
        "ma5": float(ma5), "ma10": float(ma10), "ma20": float(ma20),
        "change_1": float((close / prev - 1) * 100),
        "from_high_20": float((close / max(b[2] for b in bars[-20:]) - 1) * 100),
        "return_20": float((close / closes[-21] - 1) * 100),
        "ma10_deviation": float((close / ma10 - 1) * 100),
        "confirmed": confirmation and low > prev_low, "stop": float(prev_low),
        "reclaimed": confirmation and low <= prev_low < close and 2 * close >= high + low,
        "pullback_close": float(prev), "pullback_high": float(prev_high),
        "pullback_mas": [float(line) for line in (p5, p10, p20)],
        "volume_lots": [float(b[4]) for b in bars[-3:]],
        # 腾讯日线量单位为手。最低价乘股数给出当日成交额可证明的下界。
        "amount_floor": float(low * volume * 100),
    }


def etf_pullback(bars):
    closes = [b[1] for b in bars]
    ma10 = [sum(closes[j-9:j+1]) / 10 for j in range(len(bars)-3, len(bars))]
    ma20 = [sum(closes[j-19:j+1]) / 20 for j in range(len(bars)-3, len(bars))]
    return (all(c >= max(a, b) for c, a, b in zip(closes[-3:], ma10, ma20))
            and ma20[-1] > ma20[-2] and bars[-2][3] > ma10[-2]
            and bars[-1][3] <= ma10[-1] and closes[-1] > ma10[-1])


def actual_amount(day, code, raw, bar):
    """腾讯盘口字段 35 为 价/手/元，以成交量、成交价范围核实元口径。"""
    try:
        quote = raw["qt"][("sh" if code.startswith(("5", "6")) else "sz") + code]
        last, lots, yuan = map(Decimal, quote[35].split("/"))
        _, close, high, low, volume = bar
        if (quote[2] == code and str(quote[30])[:8] == day.strftime("%Y%m%d")
                and str(quote[30])[8:12] >= "1500" and last == close and lots == volume
                and yuan.is_finite() and low * volume * 100 <= yuan <= high * volume * 100):
            return float(yuan)
    except (KeyError, TypeError, IndexError, ValueError, InvalidOperation, AttributeError):
        pass
    return None


def collect_market(day, fetch, extra_codes=(), fund_market=None):
    fetch = lru_cache(maxsize=None)(fetch)
    def read(code):
        try:
            return code, read_bars(day, code, fetch), None
        except (OSError, ValueError, TypeError, KeyError, IndexError, InvalidOperation) as error:
            return code, None, str(error)

    codes = dict.fromkeys(extra_codes) if fund_market else dict.fromkeys([*NAMES, *extra_codes])
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(read, (c for c in codes if not fund_market or c not in NAMES)))
    reference = (fund_market["dates"] if fund_market else
                 next((data[1] for code, data, _ in results if code == BENCHMARK[0] and data), None))
    quotes = dict(fund_market["quotes"]) if fund_market else {}
    missing = dict(fund_market["missing"]) if fund_market else {}
    for code, data, error in results:
        if not data:
            missing[code] = error
        elif not reference:
            missing[code] = "宽基的交易日期窗口待补核"
        elif data[1] != reference:
            missing[code] = "与宽基的 21 个交易日期未对齐"
        else:
            symbol = ("sh" if code.startswith(("5", "6")) else "sz") + code
            quotes[code] = {**metrics(data[2]), "source": data[0]}
            quotes[code]["amount"] = actual_amount(day, code, fetch(data[0])["data"][symbol], data[2][-1])
    if reference and not fund_market:
        # 对照形态多需一根日线；缺少预热日只影响 ETF 对照。
        etf_dates = None
        for code in NAMES:
            if code not in quotes:
                continue
            try:
                _, dates, bars = read_bars(day, code, fetch, window=22)
                if code == BENCHMARK[0]:
                    etf_dates = dates
                if dates == etf_dates:
                    quotes[code]["etf_pullback"] = etf_pullback(bars)
            except (OSError, ValueError, TypeError, KeyError, IndexError, InvalidOperation):
                continue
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


def amount_text(q):
    if q.get("amount") is not None:
        return f"当日实际成交额 {q['amount']/1e8:.3f} 亿元（腾讯，元口径）。"
    return (f"当日成交额下界 {q['amount_floor']/1e8:.3f} 亿元。" +
            ("已确认达到 5 亿元。" if q["amount_floor"] >= 500_000_000 else "是否达到 5 亿元待核实。"))


def entry_item(code, q, sector, stock=None, variant="baseline", executable=None):
    cap, stop = q["close"], q["stop"]
    labels = {"baseline": "回踩确认", "premium": "收盘价加 1%", "reclaim": "破底收回",
              "etf_retest": "ETF 回踩 MA10", "pullback_limit": "回踩低吸"}
    if variant == "premium":
        cap = float(min(Decimal("30"), (Decimal(str(cap)) * Decimal("1.01")).quantize(Decimal(".01"), rounding=ROUND_DOWN)))
    elif variant == "reclaim":
        stop = min(stop, q["low"])
    elif variant == "etf_retest":
        stop = q["low"]
    elif variant == "pullback_limit":
        if q.get("reclaimed") and not q.get("confirmed"):
            stop = min(stop, q["low"])
        cap = float(min(Decimal("30"), (Decimal(str(stop)) / Decimal("0.92")).quantize(Decimal(".01"), rounding=ROUND_DOWN)))
    risk = Decimal(str(cap)) - Decimal(str(stop))
    distance = risk / Decimal(str(cap)) * 100
    origin = f"入选行业为{NAMES[sector]}。" if sector else "宽基 ETF 独立筛选。"
    capacity_basis = ""
    if stock:
        origin = f"东方财富人气第 {stock['rank']} 名。" if stock.get("rank") else ""
        if not stock.get("rank") and stock.get("low_board_streak"):
            industry = stock.get("industry") or "主板"
            origin += f"涨停池低位 {stock['low_board_streak']} 板（{industry}）。"
        if stock.get("capacity_sector"):
            name = stock.get("capacity_name") or NAMES.get(stock["capacity_sector"], stock["capacity_sector"])
            capacity_basis = f"{name}容量观察池，{stock['capacity_reason']}。"
            origin += capacity_basis
        origin += amount_text(q)
    prior, pullback, confirm = q["volume_lots"]
    shape = (f"回踩日量为前一日的 {pullback/prior:.2%}，确认日量为回踩日的 {confirm/pullback:.2%}。"
             if variant != "etf_retest" else "近三日收盘守住 MA10/20，MA20 上升，前日离开 MA10 后今日触线收回。")
    if variant == "reclaim" or (variant == "pullback_limit" and q.get("reclaimed") and not q.get("confirmed")):
        shape += "确认日下探回踩低点，收回该价并收于日内上半区，失效价取两日最低。"
    if variant == "pullback_limit":
        shape += f"确认日收 {q['close']:g} 元振幅偏大，次日不追高，仅限回踩至 {cap:g} 元及以下低吸。"
    if variant == "premium":
        shape += f"基准上限 {q['close']:g} 元。"
    if "change_1" in q:
        shape += f"确认日涨跌 {q['change_1']:+.2f}%，相对 MA10 乖离 {q['ma10_deviation']:+.2f}%。"
    if variant in ("baseline", "reclaim", "etf_retest") and executable is not False and distance > 8:
        return {
            "id": "wide_stop_" + code, "code": code, "variant": "wide_stop",
            **({"capacity_basis": capacity_basis} if capacity_basis else {}),
            "title": f"{stock['name'] if stock else NAMES[code]}（{code}）{labels[variant]}，仅观察",
            "cap": cap, "stop": stop, "signal_close": q["close"], "risk_pct": float(distance), "wide_stop": True,
            "planned_quantity": 0,
            "expectation": origin + shape + f"确认收盘 {cap:g} 元，失效价 {stop:g} 元，止损距离 {distance:.2f}%，超过 8% 上限。",
            "check": "下一交易日记录形态表现。本次计划开仓数量为零，后续按新的收盘信号重新筛选。",
        }
    watch = (variant != "baseline") if executable is None else (not executable)
    return {
        "id": ("entry" if not watch else variant) + "_" + code, "code": code,
        **({"capacity_basis": capacity_basis} if capacity_basis else {}),
        "variant": variant, "cap": cap, "stop": stop, "signal_close": q["close"],
        "risk_pct": float(distance), "wide_stop": distance > 8,
        "title": f"{stock['name'] if stock else NAMES[code]}（{code}）{labels[variant]}",
        "expectation": origin + shape
                       + f"最高价对应止损距离 {distance:.2f}%。" + ("列入宽止损组。" if distance > 8 else "")
                       + f"收 {q['close']:g}，MA5 / MA10 / MA20 分别为 {q['ma5']:.3f} / {q['ma10']:.3f} / {q['ma20']:.3f}。",
        "check": f"仅下一交易日。最新成交价与有量卖一均须高于 {stop:g} 元且不超过 {cap:g} 元，"
                 + ("仅记录对照窗口。" if watch else "核对可成交数量后限价买入。")
                 + f"首次触及 {stop:g} 元即取消未成交部分，收盘余单到期。",
        "sizing": f"按最高接受价计算，每股或每份计划价差 {risk:f} 元。数量上限取单笔风险预算除以该价差、"
                  f"可用买入金额除以 {cap:g} 的较小值。预留费用和滑点，按交易单位向下取整。预算未定或不足一个交易单位时跳过。",
        "exit": f"从买入当日收盘起，收盘 ≤ {stop:g} 元或收盘 < 当日 MA20，下一可卖时点清仓。"
                "其余情形首次收盘 < 当日 MA10 减半，同一笔只减一次。清仓优先，部分成交仅续办剩余目标。",
    }


def climax_check(current_zt, prev_zts, threshold=1.5):
    valid = [int(n) for n in prev_zts if n is not None and n >= 0][-5:]
    if len(valid) < 3 or current_zt is None:
        return {"is_climax": False, "current": current_zt, "avg_prev": None, "ratio": None, "summary": "历史涨停样本不足，暂不判定情绪脉冲。"}
    avg = sum(valid) / len(valid)
    ratio = (current_zt / avg) if avg > 0 else None
    is_climax = ratio is not None and ratio >= threshold
    if is_climax:
        summary = f"情绪脉冲高潮：昨日涨停 {current_zt} 家，为前 {len(valid)} 日均值 {avg:.1f} 家的 {ratio:.2f} 倍（≥ {threshold:g} 倍），次日优先防守、慎追早盘，开仓延至尾盘 14:30 后确认。"
    else:
        ratio_text = f"{ratio:.2f} 倍" if ratio is not None else "待核实"
        summary = f"情绪温度常态：昨日涨停 {current_zt} 家，前 {len(valid)} 日均值 {avg:.1f} 家（{ratio_text}），未触发脉冲高潮警示。"
    return {"is_climax": is_climax, "current": int(current_zt), "avg_prev": round(avg, 2),
            "ratio": round(ratio, 2) if ratio is not None else None, "summary": summary}


def plan_items(market, comparisons=False):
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
    rotation = market.get("industry_pool")
    if rotation is not None:
        items.insert(0, {"id": "industry_strength", "title": "全市场强势行业与启动观察",
                         "leaders": rotation["strong"], "complete": rotation["strength_complete"],
                         "expectation": rotation["summary"],
                         "check": "次日收盘按相同中证行业排名、均线和成分广度逐项核验。"})
    sentiment = market.get("sentiment")
    if sentiment and sentiment.get("is_climax"):
        items.insert(0, {"id": "sentiment_guard", "title": "情绪脉冲高潮防守提示",
                         "expectation": sentiment["summary"],
                         "check": "次日早盘避免追高开仓，优先观察持仓承接与 14:30–14:55 尾盘确认。"})
    universe = {**{c: c for c in strong}, BENCHMARK[0]: None}
    hot = market.get("hot_review", {})
    stocks = {row["code"]: row for row in hot.get("rows", [])}
    extras = hot.get("capacity_rows", [])
    use_rotation = rotation is not None and rotation.get("strength_complete")
    stocks.update({r["code"]: r for r in extras if not (r.get("excluded") or r.get("pending"))
                   and (r["code"] in rotation["active"] if use_rotation else r["capacity_sector"] in strong)})
    for row in market.get("low_board_rows", []):
        stocks.setdefault(row["code"], row)
    universe.update(dict.fromkeys(stocks))
    studies = []
    for code, sector in universe.items():
        q = quotes.get(code)
        if not q:
            continue
        if code in stocks and (q["close"] > 30 or q["close"] != stocks[code]["close"]):
            continue
        stock = stocks.get(code)
        if q["confirmed"]:
            baseline = entry_item(code, q, sector, stock)
            if baseline["wide_stop"]:
                studies.append(baseline)
                if stock and baseline["risk_pct"] <= 13 and not comparisons:
                    pb = entry_item(code, q, sector, stock, "pullback_limit", executable=True)
                    if not pb["wide_stop"] and pb["cap"] > pb["stop"]:
                        items.append(pb)
            else:
                items.append(baseline)
        elif stock and q.get("reclaimed"):
            if comparisons:
                studies.append(entry_item(code, q, sector, stock, "reclaim", executable=False))
            else:
                reclaim_item = entry_item(code, q, sector, stock, "reclaim", executable=True)
                if reclaim_item["wide_stop"]:
                    studies.append(reclaim_item)
                    if reclaim_item["risk_pct"] <= 13:
                        pb = entry_item(code, q, sector, stock, "pullback_limit", executable=True)
                        if not pb["wide_stop"] and pb["cap"] > pb["stop"]:
                            items.append(pb)
                else:
                    items.append(reclaim_item)
        elif not stock and q.get("etf_pullback"):
            if comparisons:
                studies.append(entry_item(code, q, sector, variant="etf_retest", executable=False))
            else:
                etf_item = entry_item(code, q, sector, variant="etf_retest", executable=True)
                if etf_item["wide_stop"]:
                    studies.append(etf_item)
                else:
                    items.append(etf_item)
        if comparisons and stock and q["confirmed"]:
            studies.append(entry_item(code, q, sector, stock, "premium"))
    if comparisons:
        return studies
    if not any(i.get("code") for i in items):
        complete = (bool(hot) and hot.get("rank_count", 100) == 100 and not hot["pending"]
                    and not any(r.get("pending") for r in extras) and len(ranking) == len(SECTORS)
                    and all(c in quotes for c in universe) and not market.get("screening_incomplete"))
        items.append({
            "id": "entry", "title": "次日新开仓观察", "complete": complete,
            "expectation": "观察范围内没有符合全部开仓条件的候选。" if complete else "选股范围待补核，已核实范围内没有符合全部开仓条件的候选。",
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
    elif key == "sentiment_guard":
        status, actual, action = "已提示", item["expectation"], "持续用近 5 日相对脉冲口径跟踪情绪温度。"
    elif key == "industry_strength":
        current = market.get("industry_pool", {})
        action = "下一收盘继续按中证全指相对强度与行业广度核验。"
        if not item["complete"] or not current.get("strength_complete"):
            actual = "原案或目标交易日缺少行业排名或广度。"
        elif not item["leaders"]:
            status, actual = "未触发", "原案没有符合条件的行业。"
        else:
            kept = set(item["leaders"]) & set(current["strong"])
            status = "兑现" if len(kept) == len(item["leaders"]) else "部分兑现" if kept else "未兑现"
            actual = f"原案强势行业延续 {len(kept)}/{len(item['leaders'])}。"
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
    elif item.get("variant") == "wide_stop":
        q = quotes.get(item["code"])
        status = "未触发"
        actual = "事前止损距离超过 8%，本次计划开仓数量为零。"
        if q:
            actual += f"目标日最低 {q['low']:g}、最高 {q['high']:g}、收盘 {q['close']:g} 元。"
        action = "按下一次独立收盘信号复核风险距离。"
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
            if item.get("variant") == "premium":
                if item["cap"] == item["signal_close"]:
                    actual += "受 30 元限价约束，两组上限相同。"
                elif item["signal_close"] < q["low"] <= item["cap"]:
                    actual += "全天最低价仅进入上浮组，基准上限未触及。"
                elif q["open"] > item["stop"] and q["low"] <= item["signal_close"]:
                    actual += "两组上限当日都可触及。"
    problem = {"证据不足": "所需证据尚未齐全。", "未触发": "原案没有满足触发条件。",
               "未兑现": "原行业未延续筛选优势。", "部分兑现": "部分行业掉出原筛选条件。",
               "已提示": "仅作次日早盘防守提示，不直接替代个股止损。",
               "兑现": "只验收行业相对强弱，交易盈亏另计。"}[status]
    return {"status": status, "actual": actual, "problem": problem, "next_time": action}
