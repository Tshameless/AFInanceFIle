"""每日涨停池、盘后波段筛选与静态页面生成。"""
from __future__ import annotations

import argparse
from bisect import bisect_right
import calendar
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import swing_plan
import hot_review
import industry_pool
import workbench_assets

BASE_DIR = Path(__file__).resolve().parent
CHINA = timezone(timedelta(hours=8))
POOL_API = "https://push2ex.eastmoney.com/getTopicZTPool"
REASON_API = "https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool"
PAGE_PATHS = (
    "index.html",
    "股票分析工作台.html",
    "半导体股票分析/A股AI产业链全景图谱_低价精选.html",
)


def fetch_json(url: str, body=None) -> dict:
    referer = "https://quote.eastmoney.com/"
    if "10jqka.com.cn/" in url:
        referer = "https://data.10jqka.com.cn/"
    elif url.startswith("https://www.szse.cn/"):
        referer = "https://www.szse.cn/"
    elif url.startswith(hot_review.RANK):
        referer = "https://guba.eastmoney.com/"
    for attempt in range(3):
        try:
            request = Request(url, data=json.dumps(body).encode() if body is not None else None, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": referer,
                "Content-Type": "application/json",
            })
            with urlopen(request, timeout=20) as response:
                return json.loads(response.read().decode("utf-8-sig"))
        except (OSError, ValueError) as exc:
            if (attempt == 0 and isinstance(exc, HTTPError) and exc.code in (501, 502, 503, 504)
                    and url.startswith("https://ifzq.gtimg.cn/")):
                url = url.replace("https://ifzq.", "https://web.ifzq.", 1)
                continue
            if attempt == 2:
                raise
            time.sleep(attempt + 1)
    raise RuntimeError("请求失败")


def pool_url(day: date) -> str:
    return POOL_API + "?" + urlencode({
        "ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt",
        "Pageindex": 0, "pagesize": 1000, "sort": "fbt:asc",
        "date": day.strftime("%Y%m%d"),
    })


def fetch_pool(day: date) -> tuple[list[dict] | None, str]:
    url = pool_url(day)
    result = fetch_json(url)
    if result.get("rc") != 0:
        raise ValueError(f"东方财富接口错误: {result.get('rc')}")
    data = result.get("data")
    # 空数据不能当作成功获取的零涨停交易日。
    if data is None:
        return None, url
    # qdate 在历史查询中也可能是接口当前交易日，不能据此重标历史数据。
    try:
        quote_day = datetime.strptime(str(data.get("qdate")), "%Y%m%d").date()
    except ValueError as error:
        raise ValueError("涨停池返回日期无效") from error
    if quote_day < day or quote_day > datetime.now(CHINA).date():
        raise ValueError("涨停池返回日期异常")
    if day == datetime.now(CHINA).date() and quote_day != day:
        raise ValueError("今日涨停池返回日期不一致")
    rows = data.get("pool")
    if not isinstance(rows, list) or int(data.get("tc", -1)) != len(rows):
        raise ValueError("涨停池数量不完整，停止更新以保留原快照")
    codes = [str(row.get("c", "")) for row in rows]
    if len(set(codes)) != len(codes) or any(not re.fullmatch(r"\d{6}", c) for c in codes):
        raise ValueError("涨停池股票代码无效或重复")
    return rows or None, url


def fetch_reasons(day: date) -> tuple[dict, str]:
    params = {
        "page": 1, "limit": 200,
        "field": "199112,10,9001,9002,330329,133971,133970,1968584,3475914,9003,9004",
        "filter": "HS,GEM2STAR", "date": day.strftime("%Y%m%d"),
        "order_field": "199112", "order_type": 0,
    }
    reasons = {}
    source = REASON_API + "?" + urlencode(params)
    page_count = 1
    page_number = 1
    expected_total = None
    while page_number <= page_count:
        params["page"] = page_number
        result = fetch_json(REASON_API + "?" + urlencode(params))
        if result.get("status_code") != 0:
            raise ValueError(f"同花顺原因接口错误: {result.get('status_msg')}")
        data = result.get("data") or {}
        if str(data.get("date")) != day.strftime("%Y%m%d"):
            raise ValueError("原因数据日期不一致，不跨日关联")
        rows = data.get("info")
        pagination = data.get("page") or {}
        if not isinstance(rows, list) or "total" not in pagination:
            raise ValueError("同花顺原因数据结构异常")
        total = int(pagination["total"])
        if expected_total is not None and total != expected_total:
            raise ValueError("原因池分页期间数量发生变化，请稍后重试")
        expected_total = total
        page_count = max(1, math.ceil(total / int(pagination.get("limit") or 200)))
        if page_count > 50:
            raise ValueError("原因接口分页异常")
        for row in rows:
            code = str(row.get("code", ""))
            if not re.fullmatch(r"\d{6}", code) or code in reasons:
                raise ValueError("原因池股票代码无效或重复")
            reasons[code] = row
        page_number += 1
    if len(reasons) != expected_total:
        raise ValueError("原因池分页数量不完整")
    return reasons, source


def number(value, divisor=1):
    try:
        value = float(value) / divisor
        return value if math.isfinite(value) else None
    except (ValueError, TypeError):
        return None


def clock_text(value):
    try:
        raw = f"{int(value):06d}"
        datetime.strptime(raw, "%H%M%S")
        return f"{raw[:2]}:{raw[2:4]}:{raw[4:]}"
    except (ValueError, TypeError):
        return None


def normalize(row: dict, reasons: dict, reason_url: str) -> dict:
    code = str(row["c"])
    reason_row = reasons.get(code, {})
    reason = str(reason_row.get("reason_type") or "").strip()
    if reason in ("--", "-", "暂无", "暂无涨停原因"):
        reason = ""
    streak = number(row.get("lbc"))
    # 只能按连续板数 lbc 分类，不能用 zttj.ct 或同花顺 high_days 的 N 天 M 板替代。
    streak = int(streak) if streak is not None and streak >= 1 and streak.is_integer() else None
    group = str(streak) if streak in (1, 2, 3) else "4+" if streak else "unknown"
    return {
        "code": code, "name": str(row.get("n") or code),
        "streak": streak, "group": group, "price": number(row.get("p"), 1000),
        "change_pct": number(row.get("zdp")), "turnover_pct": number(row.get("hs")),
        "amount": number(row.get("amount")), "seal_amount": number(row.get("fund")),
        "first_limit_time": clock_text(row.get("fbt")),
        "last_limit_time": clock_text(row.get("lbt")),
        "open_count": number(row.get("zbc")), "industry": str(row.get("hybk") or "未提供"),
        "reason": reason or "待核实（来源暂未提供）",
        "reason_status": "available" if reason else "missing",
        "reason_source": "同花顺涨停原因标签" if reason else "暂无来源",
        "reason_url": reason_url if reason else None,
        "source_pattern": str(reason_row.get("high_days") or ""),
    }


def collect(day: date, allow_fallback: bool) -> dict:
    requested = day
    pool = None
    for offset in range(15 if allow_fallback else 1):
        candidate = requested - timedelta(days=offset)
        print(f"获取涨停池: {candidate.isoformat()}")
        pool, source = fetch_pool(candidate)
        if pool:
            day = candidate
            break
    if not pool:
        raise ValueError("所选日期没有可用涨停池（可能休市、尚未开盘或超出接口历史范围），保留现有数据")
    warnings = []
    try:
        reasons, reason_source = fetch_reasons(day)
    except (OSError, ValueError, KeyError, TypeError) as error:
        reasons, reason_source = {}, ""
        warnings.append(f"涨停原因抓取失败: {error}；缺失原因均标注待核实。")
    # 历史池的 qdate 不可靠，要求另一来源明确确认日期与个股，避免跨日污染。
    if day < datetime.now(CHINA).date():
        for row in pool:
            matched = reasons.get(str(row["c"]))
            if matched is None:
                raise ValueError("历史涨停池无法通过同花顺同日股票代码交叉校验，保留已有快照")
            expected = number(matched.get("latest"))
            actual = number(row.get("p"), 1000)
            if expected is not None and actual is not None and abs(expected - actual) > 0.011:
                raise ValueError("历史涨停池与同日原因池价格不一致，停止发布")
    rows = [normalize(row, reasons, reason_source) for row in pool]
    rows.sort(key=lambda row: (-(row["streak"] or 0), row["first_limit_time"] or "99", row["code"]))
    now = datetime.now(CHINA)
    intraday = day == now.date() and now.hour * 60 + now.minute < 15 * 60 + 15
    return {
        "date": day.isoformat(), "requested_date": requested.isoformat(),
        "fetched_at": now.isoformat(timespec="seconds"),
        "session": "盘中快照" if intraday else "盘后抓取快照",
        "pool_source": source, "reason_source": reason_source,
        "warnings": warnings, "stocks": rows,
    }


def atomic_write(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def next_trading_day(written: date) -> date:
    """深交所月历覆盖跨周末、节假日和年末；缺失日期时停止推算。"""
    candidate = written + timedelta(days=1)
    for _ in range(2):
        url = f"https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month={candidate:%Y-%m}"
        flags = {row["jyrq"]: row["jybz"] for row in fetch_json(url)["data"]}
        last = candidate.replace(day=calendar.monthrange(candidate.year, candidate.month)[1])
        while candidate <= last:
            flag = str(flags.get(candidate.isoformat()))
            if flag == "1":
                return candidate
            if flag != "0":
                raise ValueError(f"交易日历缺少有效标记: {candidate}")
            candidate += timedelta(days=1)
    raise ValueError("交易日历未返回下一交易日")


def archive_once(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     suffix=".tmp", delete=False) as temp:
        temporary = Path(temp.name)
        json.dump(record, temp, ensure_ascii=False, indent=2, allow_nan=False)
        temp.write("\n")
    try:
        os.link(temporary, path)
    except FileExistsError:
        pass
    finally:
        temporary.unlink(missing_ok=True)


def read_plan(path):
    plan = json.loads(path.read_text(encoding="utf-8"))
    supplement = path.parent / "行业补充" / path.name
    if not plan.get("industry_pending") or not supplement.exists():
        return plan
    extra = json.loads(supplement.read_text(encoding="utf-8"))
    if extra["target_date"] != plan["target_date"]:
        raise ValueError("行业补充与首版的目标交易日不符")
    plan["source"] += f" 行业补充归档于 {extra['captured']}。{extra['summary']}"
    if "market" in extra:
        plan["market"]["quotes"].update(extra["market"]["quotes"])
        plan["market"]["missing"] = {c: why for c, why in plan["market"]["missing"].items()
                                     if c not in plan["market"]["quotes"]}
        plan["market"]["industry_pool"] = extra["market"]["industry_pool"]
    for group in ("items", "comparisons"):
        # 首版已发布的个股、ETF 和各自价位保留原样。
        if group == "items":
            replaced = {i["id"] for i in extra[group]} & {"industry_strength", "entry"}
            plan[group] = [i for i in plan[group] if i["id"] not in replaced]
        seen = {i["id"]: i for i in plan[group]}
        for item in extra[group]:
            prior = seen.get(item["id"])
            if prior is None:
                plan[group].append(item)
            elif item.get("capacity_basis") and not prior.get("capacity_basis"):
                prior["capacity_basis"] = item["capacity_basis"]
                prior["expectation"] += " 当晚补核：" + item["capacity_basis"]
    if any(i.get("code") for i in plan["items"]):
        plan["items"] = [i for i in plan["items"] if i["id"] != "entry"]
    plan["industry_supplement"] = extra["captured"]
    plan["industry_pending"] = False
    return plan


def hot_market(written, directory, stocks):
    now = datetime.now(CHINA)
    if written != now.date() or (now.hour, now.minute) < (15, 30):
        raise ValueError("热榜复盘需在当日北京时间 15:30 起采集")
    path = directory / "热榜" / f"{written}.json"
    plan_path = directory / "预案" / f"{written}.json"
    def write_report(market):
        saved = read_plan(plan_path) if plan_path.exists() else None
        atomic_write(path.with_suffix(".md"), hot_review.markdown(market["hot_review"], market, saved))
    if not path.exists():
        daily_fetch = lru_cache(maxsize=160)(fetch_json)
        # 宽基交易日期同时防止周末、休市和过期行情生成盘后报告。
        partial_path = path.with_suffix(".partial.json")
        partial = json.loads(partial_path.read_text(encoding="utf-8")) if partial_path.exists() else {}
        if partial.get("date") == str(written) and partial.get("dates", [])[-1:] == [str(written)]:
            dates = partial["dates"]
        else:
            _, dates, _ = swing_plan.read_bars(written, swing_plan.BENCHMARK[0], daily_fetch)
        previous = dates[-2]
        rank_path = path.with_suffix(".ranks.json")
        rank_snapshot = {"top": [], "rank_time": "待核实", "captured": now.isoformat(timespec="seconds")}
        rank_error = ""
        try:
            if not rank_path.exists():
                captured = datetime.now(CHINA).isoformat(timespec="seconds")
                top, stamp = hot_review.top_list(fetch_json, written)
                archive_once(rank_path, {"top": top, "rank_time": stamp, "captured": captured})
            rank_snapshot = json.loads(rank_path.read_text(encoding="utf-8"))
        except hot_review.ERRORS as exc:
            rank_error = f"东财前百待核实（{exc}）"
        prior_ranks = None
        prior_path = path.with_name(previous + ".ranks.json")
        if hot_review.comparable_ranks(rank_snapshot, written) and prior_path.exists():
            try:
                prior_ranks = hot_review.comparable_ranks(json.loads(prior_path.read_text(encoding="utf-8")), previous)
            except (OSError, ValueError):
                pass
        fund_market = swing_plan.collect_market(written, daily_fetch)
        previous_pool = {}
        for suffix in (".json", ".partial.json"):
            previous_file = path.with_name(previous + suffix)
            if previous_file.exists():
                previous_pool = json.loads(previous_file.read_text(encoding="utf-8")).get("industry_pool", {})
                break
        rotation = partial.get("industry_pool", {})
        if not rotation.get("complete"):
            rotation = industry_pool.collect(dates, previous_pool, stocks)
            rotation["checked_at"] = datetime.now(CHINA).isoformat(timespec="seconds")
        report = hot_review.collect(written, rank_snapshot["top"], rank_snapshot["rank_time"],
                                    fetch_json, daily_fetch, previous, stocks, datetime.now(CHINA).isoformat(timespec="seconds"),
                                    prior_ranks, rotation["active"])
        report["rank_count"] = len(rank_snapshot["top"])
        if rank_error:
            report["warnings"].append(rank_error)
        report["rank_captured"] = rank_snapshot["captured"]
        codes = [r["code"] for r in report["rows"] + report["capacity_rows"] if not (r.get("excluded") or r.get("pending"))]
        low_boards = swing_plan.low_board_candidates(stocks)
        base_codes = set(codes)
        codes = list(dict.fromkeys(codes + [r["code"] for r in low_boards]))
        prior_plan = directory / "预案" / f"{previous}.json"
        prior = {}
        if prior_plan.exists():
            prior = read_plan(prior_plan)
            if prior["target_date"] == str(written):
                codes.extend(i["code"] for i in prior["items"] + prior.get("comparisons", []) if i.get("code"))
        market = swing_plan.collect_market(written, daily_fetch, codes, fund_market)
        if partial.get("date") == str(written) and partial.get("dates") == dates:
            market["dates"] = dates
            market["quotes"] = {**partial["quotes"], **market["quotes"]}
            market["missing"] = {c: why for c, why in market["missing"].items() if c not in market["quotes"]}
        market["hot_review"] = report
        market["industry_pool"] = rotation
        market["low_board_rows"] = low_boards
        # 这些窗口有确定的排除原因，重复请求无法补回停牌日或消除除权附注。
        low_board_only = {r["code"] for r in low_boards} - base_codes
        retry_quotes = any(why not in swing_plan.INCOMPARABLE_WINDOWS
                           for c, why in market["missing"].items() if c not in low_board_only)
        market["screening_incomplete"] = bool(
            report["rank_count"] != 100 or retry_quotes or not rotation["complete"] or report["pending"]
            or any(r.get("pending") for r in report["capacity_rows"]))
        if prior.get("target_date") == str(written):
            market["comparison_review"] = [
                {"id": i["id"], "title": i["title"], **swing_plan.review_item(i, market)}
                for i in prior.get("comparisons", [])]
        # 缺少资格数据时保留本次报告，当天重跑可补核。
        if (market["screening_incomplete"] or report["warnings"] or any(r.get("pending") or r.get("issues")
                for r in report["rows"] + report["capacity_rows"])):
            if not path.exists():
                atomic_write(path.with_suffix(".partial.json"), json.dumps(market, ensure_ascii=False, indent=2))
                write_report(market)
                return market
        else:
            archive_once(path, market)
    market = json.loads(path.read_text(encoding="utf-8"))
    write_report(market)
    path.with_suffix(".partial.json").unlink(missing_ok=True)
    return market


def save_daily_plan(snapshot, root=BASE_DIR):
    written = date.fromisoformat(snapshot["date"])
    directory = root / "复盘笔记"
    path = directory / "预案" / f"{written}.json"
    if snapshot["session"] != "盘后抓取快照" or written != datetime.now(CHINA).date():
        return
    # 当天行情也用于验收昨日原案，即使今日原案已存在也允许补齐缺失的目标日行情。
    market = hot_market(written, directory, snapshot["stocks"])
    prev_zts = []
    days_dir = root / "data" / "limit-up"
    for p in sorted(days_dir.glob("????-??-??.json")) if days_dir.exists() else []:
        if p.stem < str(written):
            try:
                prev_zts.append(len(json.loads(p.read_text(encoding="utf-8")).get("stocks", [])))
            except Exception:
                pass
    sentiment = swing_plan.climax_check(len(snapshot["stocks"]), prev_zts[-5:])
    market["sentiment"] = sentiment
    snapshot["swing_market"] = {k: market[k] for k in ("date", "quotes", "missing")}
    snapshot["swing_market"]["sentiment"] = sentiment
    rotation = market.get("industry_pool")
    if rotation is not None:
        snapshot["swing_market"]["industry_pool"] = {
            k: rotation[k] for k in ("strength_complete", "strong", "summary")}
    items = swing_plan.plan_items(market)
    if path.exists():
        original = read_plan(path)
        if original.get("industry_pending") and not original.get("industry_supplement") and capacity_ready(market):
            captured = datetime.now(CHINA).isoformat(timespec="seconds")
            groups = {}
            for key, candidates in (("items", items), ("comparisons", swing_plan.plan_items(market, comparisons=True))):
                groups[key] = [i for i in candidates if i["id"] in ("entry", "industry_strength")
                               or i.get("code") in rotation["active"]]
            archive_once(path.parent / "行业补充" / path.name, {
                "target_date": original["target_date"], "captured": captured, "summary": rotation["summary"],
                "market": {"quotes": {c: market["quotes"][c] for c in rotation["active"] if c in market["quotes"]},
                           "industry_pool": snapshot["swing_market"]["industry_pool"]}, **groups})
            atomic_write(directory / "热榜" / f"{written}.md",
                         hot_review.markdown(market["hot_review"], market, read_plan(path)))
        return
    covered = len(market["quotes"])
    industry_pending = rotation is not None and not capacity_ready(market)
    extra_count = sum(not (r.get("excluded") or r.get("pending")) for r in market["hot_review"].get("capacity_rows", []))
    capacity_text = "容量池待补核" if industry_pending and not extra_count else f"容量池补入 {extra_count} 只"
    plan = {"strategy": "swing_v1", "target_date": next_trading_day(written).isoformat(),
            "source": f"{written} 盘后腾讯未复权日线。"
                      + ("容量池行业以中证全指为基准，ETF 以沪深300ETF 为基准。" if rotation else "ETF 以沪深300ETF 为基准。")
                      + f"人气池 {len(market['hot_review']['rows'])} 只，{capacity_text}，"
                      f"日线覆盖 {covered}/{covered + len(market['missing'])}。"
                      + ("选股范围待补齐，本次预案仅覆盖已核实标的。" if market.get("screening_incomplete") else ""),
            "industry_pending": industry_pending,
            "heat_report": True, "market": snapshot["swing_market"], "items": items,
            "comparisons": swing_plan.plan_items(market, comparisons=True)}
    archive_once(path, plan)


def capacity_ready(market):
    pool = market.get("industry_pool", {})
    if not pool.get("complete"):
        return False
    report = market["hot_review"]
    rows = {r["code"]: r for r in report["rows"] + report.get("capacity_rows", [])}
    return all(c in rows and rows[c].get("capacity_sector")
               and (c in market["quotes"] or market["missing"].get(c) in swing_plan.INCOMPARABLE_WINDOWS)
               for c in pool["active"])


def review_promotion(item, stocks, same_pool):
    required = item["required_streak"]
    watched = [stocks[code] for code in item["watch"] if code in stocks]
    hits = [s["name"] for s in watched if (s["streak"] or 0) >= required]
    unknown = sum(s["streak"] is None for s in watched)
    if not same_pool or (not hits and unknown):
        return {"status": "证据不足", "actual": "收录口径不同或存在板数待核实的股票。",
                "problem": "现有涨停池无法可靠判定整组晋级情况。", "next_time": "逐只核对连续两个交易日的收盘价和涨停状态。"}
    return {"status": "兑现" if hits else "未兑现",
            "actual": f"原组 {len(item['watch'])} 只，收盘达到 {required} 板的有 {len(hits)} 只"
                      + (f"（{'、'.join(hits)}）。" if hits else "。")
                      + (f"另有 {unknown} 只板数待确认。" if unknown else ""),
            "problem": "组内出现晋级，仅验证了最低家数；组内个股的接力结果仍需分开看。" if hits
                       else "按前一日板数或首封顺序选出的这一组，未能延续到目标日收盘。",
            "next_time": "对照晋级与掉队个股的同题材跟随和首次开板后的表现，再判断筛选条件是否有区分度。"}


def review_first_boards(item, stocks, same_pool):
    results = {}
    facts = []
    for name, codes in item["promotion_groups"].items():
        cohort = {"required_streak": 2, "watch": codes}
        finding = review_promotion(cohort, stocks, same_pool)
        results[name] = finding["status"]
        facts.append(name + "：" + finding["actual"])
    statuses = set(results.values())
    if "证据不足" in statuses:
        status = "证据不足"
    elif len(statuses) == 1:
        status = statuses.pop()
    else:
        status = "部分兑现"
    return {"status": status, "actual": " ".join(facts),
            "problem": "两组仅各选三只首板。晋级家数可以检验所选样本，无法衡量全行业上涨家数或确认谁带动谁。",
            "next_time": "分别记录两组晋级率，把高位股封板时间与同业首次封板先后对照，再评价带动关系。"}


def load_plans(directory: Path, days: dict) -> dict:
    plans = {}
    saved_dates = sorted(days)
    targets = set()
    for path in sorted((directory / "预案").glob("*.json")):
        plan = read_plan(path)
        written = date.fromisoformat(path.stem)
        target = date.fromisoformat(plan["target_date"])
        items = plan["items"] + plan.get("comparisons", [])
        ids = {item["id"] for item in items}
        if written >= target or not items or len(ids) != len(items):
            raise ValueError(f"预案日期或条目标识无效: {path}")
        following = bisect_right(saved_dates, written.isoformat())
        if following < len(saved_dates) and saved_dates[following] < target.isoformat():
            raise ValueError(f"预案目标跨过已保存的交易日: {path}")
        evidence = {}
        review = {}
        snapshot = days.get(plan["target_date"], {})
        closed = snapshot.get("session") in {"盘后抓取快照", "历史补抓快照"}
        if closed:
            stocks = {stock["code"]: stock for stock in snapshot["stocks"]}
            origin = days.get(path.stem, {}).get("pool_source", "").split("?")[0]
            same_pool = bool(origin) and origin == snapshot.get("pool_source", "").split("?")[0]
            for item in items:
                if plan.get("strategy") == "swing_v1":
                    market = snapshot.get("swing_market") or {}
                    if market.get("date") != plan["target_date"]:
                        market = {}
                    review[item["id"]] = swing_plan.review_item(item, market)
                    continue
                facts = []
                for code, name in item["watch"].items():
                    stock = stocks.get(code)
                    if not stock or stock["streak"] is None:
                        result = "本日涨停池未收录" if not stock else "板数待核实"
                    else:
                        result = f'{stock["streak"]}板'
                        if stock.get("last_limit_time"):
                            result += f'，末封 {stock["last_limit_time"]}'
                    facts.append(f"{name}：{result}")
                evidence[item["id"]] = facts
                if "required_streak" in item:
                    review[item["id"]] = review_promotion(item, stocks, same_pool)
                elif "promotion_groups" in item:
                    review[item["id"]] = review_first_boards(item, stocks, same_pool)
            review_path = directory / "预案回顾" / f"{target}.json"
            if review_path.exists():
                record = json.loads(review_path.read_text(encoding="utf-8"))
                findings = record["items"]
                if record["plan_date"] != path.stem or not set(findings).issubset(ids):
                    raise ValueError(f"回顾与原预案不匹配: {review_path}")
                for result in findings.values():
                    if result["status"] not in {"兑现", "部分兑现", "未兑现", "未触发", "证据不足"} or not all(
                        result.get(field) for field in ("actual", "problem", "next_time")
                    ):
                        raise ValueError(f"预案回顾缺少结论或复盘依据: {review_path}")
                review.update(findings)
        if target in targets:
            raise ValueError(f"同一交易日对应多份原预案: {target}")
        targets.add(target)
        plans[path.stem] = {**plan, "closed": closed, "evidence": evidence, "review": review}
    return plans


def publish(snapshot=None, root=BASE_DIR):
    with workbench_assets.publish_lock(root):
        return _publish(snapshot, root)


def _publish(snapshot, root):
    directory = root / "data" / "limit-up"
    days = workbench_assets.Snapshots(directory, snapshot)
    if snapshot:
        # 历史回退或日线源临时断档时，保留此前同日盘后已验证的波段证据。
        snapshot_path = days.paths[snapshot["date"]]
        previous = days.read(snapshot["date"]).get("swing_market", {}) if snapshot_path.exists() else {}
        if previous.get("date") == snapshot["date"] and snapshot["session"] == "盘后抓取快照":
            current = snapshot.get("swing_market")
            if not current:
                snapshot["swing_market"] = previous
            else:
                current["quotes"] = {**previous["quotes"], **current["quotes"]}
                if previous.get("industry_pool", {}).get("strength_complete") and not current.get("industry_pool", {}).get("strength_complete"):
                    current["industry_pool"] = previous["industry_pool"]
                current["missing"] = {c: reason for c, reason in current["missing"].items()
                                      if c not in current["quotes"]}
    payload = {"latest_date": max(days) if days else None, "days": days}
    review_dir = root / "复盘笔记"
    # 同日有图文版时优先打开 HTML，只有日报原文时直接打开 Markdown。
    payload["review_files"] = {
        path.stem: path.name
        for pattern in ("*.md", "*.html")
        for path in sorted(review_dir.glob(pattern))
        if path.stem in days and path.is_file()
    }
    payload["plans"] = load_plans(review_dir, days)
    payload["heat"] = {}
    heat_dir = review_dir / "热榜"
    for path in sorted(heat_dir.glob("????-??-??*.json")):
        day = path.name[:10]
        if day not in days or day in payload["heat"] or path.name not in (day + ".json", day + ".partial.json"):
            continue
        market = json.loads(path.read_text(encoding="utf-8"))
        report = market["hot_review"]
        if market["date"] != day or report["date"] != day:
            raise ValueError(f"热榜归档日期不符: {path.name}")
        quotes = market["quotes"]
        payload["heat"][day] = {
            "rank_count": report["rank_count"], "rank_captured": report["rank_captured"],
            "pending": len(report["pending"]), "industry": market["industry_pool"]["summary"],
            "rows": [{**{k: r[k] for k in ("rank", "code", "name", "close", "focus", "climb", "min_climb",
                                             "prior", "rank_basis", "heat", "analysis", "limit_reason", "notices", "issues") if k in r},
                      "change_1": r.get("change_1", quotes.get(r["code"], {}).get("change_1")),
                      "trend_issue": market["missing"].get(r["code"])}
                     for r in report["rows"]]}
    # 补抓报告的逐日条目来自指数交易日历，含抓取失败的日期，不能用相邻快照代替。
    next_sessions = {}
    for report_path in sorted((root / "data" / "backfill").glob("report_*.json")):
        report = json.loads(report_path.read_text(encoding="utf-8"))
        sessions = [entry["date"] for entry in report["entries"]]
        if sessions == sorted(set(sessions)):
            next_sessions.update(zip(sessions, sessions[1:]))
    next_sessions.update({day: plan["target_date"] for day, plan in payload["plans"].items()})
    payload["next_sessions"] = next_sessions
    template = (root / "limit-up.template.html").read_text(encoding="utf-8")
    if template.count("__CATALOG__") != 1:
        raise ValueError("页面模板数据目录占位符异常")
    if snapshot:
        workbench_assets.write_changed(snapshot_path, json.dumps(snapshot, ensure_ascii=False, indent=2, allow_nan=False) + "\n", atomic_write)
    workbench_assets.publish_assets(root, payload, snapshot is None, atomic_write)
    for relative in PAGE_PATHS:
        entry = root / relative
        review_base = Path(os.path.relpath(review_dir, entry.parent)).as_posix()
        catalog = Path(os.path.relpath(root / "data/workbench/catalog.js", entry.parent)).as_posix()
        page = template.replace("__REVIEW_BASE__", review_base).replace("__CATALOG__", catalog)
        workbench_assets.write_changed(entry, page, atomic_write)
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, help="指定交易日 YYYY-MM-DD；不跨日回退")
    parser.add_argument("--render-only", action="store_true", help="仅用已保存快照重新生成页面，不访问网络")
    parser.add_argument("--hot-review", action="store_true", help="独立运行当日收盘人气复盘与次日预案")
    args = parser.parse_args(argv)
    if sum(bool(flag) for flag in (args.render_only, args.date, args.hot_review)) > 1:
        parser.error("--date、--hot-review 与 --render-only 分别使用")
    try:
        if args.hot_review:
            now = datetime.now(CHINA)
            day = now.date()
            calendar_url = f"https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month={day:%Y-%m}"
            trading = {r["jyrq"]: str(r["jybz"]) for r in fetch_json(calendar_url)["data"]}[str(day)]
            if trading == "0":
                print(f"{day} 休市。")
                return 0
            if trading != "1" or (now.hour, now.minute) < (15, 30):
                raise ValueError("尚未到交易日盘后复盘时间")
            stocks = []
            try:
                reasons, url = fetch_reasons(day)
                stocks = [normalize({"c": code}, reasons, url) for code in reasons]
            except (OSError, ValueError, TypeError, KeyError) as exc:
                print(f"同花顺涨停标签待核实：{exc}", file=sys.stderr)
            evidence = {"date": str(day), "session": "盘后抓取快照", "stocks": stocks}
            save_daily_plan(evidence)
            day_path = BASE_DIR / "data" / "limit-up" / f"{day}.json"
            if day_path.exists() and "swing_market" in evidence:
                snapshot = json.loads(day_path.read_text(encoding="utf-8"))
                if snapshot.get("session") == "盘后抓取快照":
                    publish({**snapshot, "swing_market": evidence["swing_market"]})
            print(f"已生成当日复盘：复盘笔记/热榜/{day}.md")
            if not (BASE_DIR / "复盘笔记" / "热榜" / f"{day}.json").exists():
                print("部分来源待补核，保留盘后名单供重试。", file=sys.stderr)
                return 1
            return 0
        if args.date and args.date > datetime.now(CHINA).date():
            raise ValueError("不能抓取未来日期")
        snapshot = None if args.render_only else collect(args.date or datetime.now(CHINA).date(), not args.date)
        if snapshot:
            try:
                save_daily_plan(snapshot)
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f"次日预案未生成（可在今日收盘后重试）: {error}", file=sys.stderr)
        publish(snapshot)
        if snapshot:
            available = sum(row["reason_status"] == "available" for row in snapshot["stocks"])
            print(f"完成: {snapshot['date']}，涨停 {len(snapshot['stocks'])} 只，已有原因 {available} 只。")
            for warning in snapshot["warnings"]:
                print(f"提示: {warning}")
        else:
            print("已按本地快照生成页面。")
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"更新失败: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
