"""下载可复核的 ETF 行情，并用当日成分、热榜和补回的日线重放三个收盘。"""
from concurrent.futures import ThreadPoolExecutor
import argparse
from datetime import date, timedelta
import gzip
import json
from pathlib import Path
import re
import sys
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))
import industry_pool as ip
import swing_plan as sp


def load(path):
    return json.loads(path.read_bytes())


def save(name, value):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    (HERE / name).write_bytes(gzip.compress(raw, mtime=0))


def get_etf(code):
    sym = ("sz" if code.startswith("1") else "sh") + code
    records, urls = [], []
    for year in range(2019, 2027):
        first = max(f"{year}-01-01", "2019-12-01")
        last = min(f"{year}-12-31", "2026-12-08")
        url = f"https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,{first},{last},640,"
        data = json.loads(ip.download(url))
        if data.get("code") != 0 and year >= 2021:
            raise ValueError((code, year, str(data)[:80]))
        block = (data["data"] or {}).get(sym, {}).get("day", []) if isinstance(data["data"], dict) else []
        records.extend(r for r in block if first <= r[0] <= last)
        urls.append(url)
    dates = [r[0] for r in records]
    assert dates == sorted(set(dates)) and dates[-1] == "2026-12-08"
    url = f"https://fundf10.eastmoney.com/fhsp_{code}.html"
    html = BeautifulSoup(ip.download(url).decode("utf8"), "html.parser")
    cash, splits = {}, {}
    for row in html.select("tr"):
        v = [x.get_text(strip=True) for x in row.find_all("td", recursive=False)]
        if len(v)==5 and re.fullmatch(r"\d{4}-\d\d-\d\d",v[2]) and v[3].startswith("每10份派现金"):
            cash[v[2]] = float(v[3].removeprefix("每10份派现金").removesuffix("元")) / 10
        if len(v)==4 and re.fullmatch(r"\d{4}-\d\d-\d\d",v[1]) and ":" in v[3]:
            splits[v[1]] = float(v[3].split(":")[1])
    assert "拆分折算日" in html.get_text() and "除息日" in html.get_text()
    return code, dict(urls=urls, action_url=url, rows=records, dividends=cash, splits=splits)


def repair_quotes(codes, dates):
    def fetch(batch):
        try:
            quotes, missing = ip.batch_quotes(batch, dates, ip.download)
        except ip.ERRORS as exc:
            quotes, missing = {}, dict.fromkeys(batch, str(exc))
        failed = [c for c in missing if missing[c] not in ip.INCOMPARABLE]
        if len(batch)==1 and failed:
            c = batch[0]
            start = dates[0][:7].replace("-", "")+"01"
            for delta in (0, 1, 2):
                end = (date.fromisoformat(dates[-1])+timedelta(days=delta)).strftime("%Y%m%d")
                url = f"{ip.HISTORY}code=cn_{c}&start={start}&end={end}&stat=0&order=A"
                try:
                    data = json.loads(ip.download(url).decode("gb18030"))
                    record = next(r for r in data if r.get("code")=="cn_"+c and r.get("status")==0)
                    rows = [r for r in record["hq"] if dates[0]<=r[0]<=dates[-1]]
                    if not rows or rows[-1][0]!=dates[-1]:
                        continue
                    quotes[c] = ip.member_quote(rows,dates)
                    del missing[c]
                    break
                except (*ip.ERRORS, StopIteration) as exc:
                    if str(exc) in ip.INCOMPARABLE:
                        missing[c] = str(exc)
                        break
        if len(batch) > 1:
            for c in failed:
                retry, reason = fetch([c])
                quotes.update(retry)
                if c in retry:
                    del missing[c]
                else:
                    missing[c] = reason[c]
        return quotes, missing
    result, errors = {}, {}
    with ThreadPoolExecutor(5) as pool:
        for q, m in pool.map(fetch, [codes[i:i+8] for i in range(0, len(codes), 8)]):
            result.update(q)
            errors.update(m)
    return result, errors


def replay(frozen=None, fill_gaps=False, top_rank=7, per_sector=3, tenure=5):
    previous = {}
    evidence, summaries = {}, []
    directory = ROOT / "复盘笔记" / "热榜"
    for path in sorted(directory.glob("2026-12-*.partial.json")):
        market = load(path)
        day, dates = market["date"], market["dates"]
        ranks = load(directory / f"{day}.ranks.json")
        hot = market["hot_review"]
        rankmap = {symbol[2:]: rank for rank, symbol in ranks["top"]}
        assert len(rankmap) == 100 and all(rankmap[r["code"]] == r["rank"] for r in hot["rows"])
        rotation = market["industry_pool"]
        sectors = rotation["sectors"]
        front, _ = ip.rank_sectors(sectors, rotation["benchmark"])
        front = [c for c in front if sectors[c]["rank20"] <= top_rank]
        previous = {c:r for c,r in previous.items() if r["since"] in dates[-tenure:]}
        members, quotes = {}, {}
        for sector, row in sectors.items():
            if "constituents" in row:
                cons = row["constituents"]
                assert len(cons) == row["members"]
                members[sector] = {c: q["name"] for c, q in cons.items()}
                quotes.update({c: q for c, q in cons.items() if "ma20" in q})
        # 只接纳同日期官方表，避免用现行成分补历史缺口。
        member_gaps = []
        additional_members = {}
        saved = frozen[day] if frozen else {}
        for sector in sorted({r["sector"] for r in previous.values()} - members.keys()):
            try:
                if sector in saved.get("added_members", {}):
                    members[sector] = saved["added_members"][sector]
                elif frozen and not fill_gaps:
                    raise KeyError(sector)
                else:
                    members[sector] = ip.constituents(sector, day, sectors[sector]["members"], ip.download)
                additional_members[sector] = members[sector]
            except ip.ERRORS:
                member_gaps.append(sector)
        extra = {c for c in previous if c in members.get(previous[c]["sector"], {}) and c not in quotes}
        missing = {c for c, reason in rotation["missing"].items() if reason not in ip.INCOMPARABLE}
        fixed, errors = (saved["repaired"],saved["errors"]) if frozen else repair_quotes(sorted(missing | extra), dates)
        if fill_gaps:
            retry = sorted({c for c, reason in errors.items() if reason not in ip.INCOMPARABLE} |
                           (extra-fixed.keys()-errors.keys()))
            more, gaps = repair_quotes(retry,dates)
            for c in more:
                errors.pop(c,None)
            fixed.update(more)
            errors.update(gaps)
        quotes.update(fixed)
        picks, strong, unresolved = {}, [], []
        for sector in front:
            names = members.get(sector, {})
            row = sectors[sector]
            ok, top = ip.assess_sector(row, names, quotes)
            if not row["valid"] or any(c in names and reason not in ip.INCOMPARABLE for c, reason in errors.items()):
                unresolved.append(sector)
            elif ok:
                strong.append(sector)
                if row["amount_missing"]:
                    unresolved.append(sector)
                else:
                    for i, c in enumerate(top[:per_sector], 1):
                        picks[c] = dict(sector=sector, name=names[c], rank=i, median_amount=quotes[c]["median_amount"])
        active, pending, _ = ip.follow(dates, previous, picks, sectors, members, quotes)
        previous = {**pending, **active}
        rotation.update(active=active, strong=strong)
        known = {r["code"]: r for r in hot["rows"]}
        symbols = sorted(set(known) | active.keys() | sp.NAMES.keys())
        raw = {}
        def download(code):
            url = sp.bars_url(date.fromisoformat(day), code)
            return code, json.loads(ip.download(url))
        raw.update(saved.get("raw",{}))
        if not frozen or fill_gaps:
            with ThreadPoolExecutor(7) as pool:
                for c, payload in pool.map(download, sorted(set(symbols)-raw.keys())):
                    sym = ("sh" if c.startswith(("5","6")) else "sz") + c
                    raw[c] = payload["data"].get(sym, {}).get("day", [])
        def cached(url):
            from urllib.parse import parse_qs, urlparse
            sym = parse_qs(urlparse(url).query)["param"][0].split(",")[0]
            return {"code": 0, "data": {sym: {"day": raw[sym[2:]]}}}
        fresh = sp.collect_market(date.fromisoformat(day), cached, symbols)
        assert fresh["dates"] == dates
        hot["capacity_rows"] = []
        for c, pick in active.items():
            if c in known or c not in fresh["quotes"] or fresh["quotes"][c]["close"] != pick["screen_close"]:
                continue
            hot["capacity_rows"].append(dict(code=c, close=pick["screen_close"], name=pick["name"],
                                             capacity_sector=pick["sector"], capacity_name=ip.INDUSTRIES[pick["sector"]],
                                             capacity_reason=f"行业容量第 {pick['rank']} 名"))
        fresh.update(hot_review=hot, industry_pool=rotation, screening_incomplete=True)
        items = sp.plan_items(fresh)
        studies = sp.plan_items(fresh, comparisons=True)
        target = load(ROOT / "复盘笔记" / "预案" / f"{day}.json")["target_date"]
        summaries.append(dict(day=day, target=target, hot=len(known),
                              comparable=sum(c in fresh["quotes"] for c in known), active=len(active),
                              known_capacity=sum(c in fresh["quotes"] and fresh["quotes"][c]["close"]==v["screen_close"] for c,v in active.items()),
                              pending_capacity=pending, unresolved_sectors=unresolved, missing_members=member_gaps,
                              ranks_captured=ranks["captured"], entries=[i for i in items if i.get("code")],
                              wide=[i for i in studies if i["variant"]=="wide_stop"], missing=fresh["missing"],
                              rankings=sp.sector_ranking(fresh["quotes"],sp.SECTORS,sp.BENCHMARK[0]),
                              etf_retests=[c for c in sp.NAMES if fresh["quotes"].get(c,{}).get("etf_pullback")]))
        evidence[day] = dict(repaired=fixed, errors=errors, added_members=additional_members, active=active, raw=raw)
        print(day, len(active), len(pending), unresolved, [i["id"] for i in items], flush=True)
    if not frozen or fill_gaps:
        save("三日重放依据.json.gz", evidence)
    if (top_rank, per_sector, tenure)==(7,3,5):
        (HERE / "三日重放.json").write_text(json.dumps(summaries, ensure_ascii=False, indent=2), encoding="utf8")
    return summaries


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh",action="store_true",help="联网重取行情及缺失行业数据")
    parser.add_argument("--fill-gaps",action="store_true",help="保留成功的历史查询，只重试缺失数据")
    args = parser.parse_args()
    if args.refresh:
        with ThreadPoolExecutor(5) as pool:
            save("ETF未复权行情.json.gz", dict(pool.map(get_etf, sp.NAMES)))
        replay()
    else:
        replay(json.loads(gzip.decompress((HERE/"三日重放依据.json.gz").read_bytes())),args.fill_gaps)
    inputs = json.loads(gzip.decompress((HERE/"三日重放依据.json.gz").read_bytes()))
    checks = {}
    for label,params in [("行业前5",dict(top_rank=5)),("行业容量前2",dict(per_sector=2)),("仅当日有效",dict(tenure=1))]:
        rows = replay(inputs,**params)
        checks[label] = [dict(day=r["day"],active=r["active"],pending=len(r["pending_capacity"]),
                              entries=[i["code"] for i in r["entries"]]) for r in rows]
    (HERE/"三日容量参数对照.json").write_text(json.dumps(checks,ensure_ascii=False,indent=2),encoding="utf8")
