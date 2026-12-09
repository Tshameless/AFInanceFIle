"""在冻结的行情上重做股票形态代理及独立 ETF 组合。运行 python 回测.py。"""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
import swing_plan as sp

INITIAL = 1_000_000
RISK, SINGLE, EXPOSURE = .005, .10, .60
PERIODS = {"full": ("2020-01-01", "2026-11-25"), "early": ("2020-01-01", "2023-12-31"),
           "late": ("2024-01-01", "2026-11-25")}
RAW = ["open", "close", "high", "low", "volume"]


def cohort(listing):
    codes = {r[0] for r in listing["rows"] if re.fullmatch(r"(sh\.60|sz\.00)\d{4}", r[0])}
    return sorted(codes - {"sh.603109"}, key=lambda c: hashlib.sha256(f"2019-12-31/{c}".encode()).digest())[:240]


def freeze(cache, target):
    codes = cohort(json.loads((cache / "universe-20191231.json").read_bytes()))
    with ZipFile(target, "w", compression=ZIP_DEFLATED, compresslevel=8) as z:
        for c in ["universe-20191231", "sh.000300", *codes]:
            z.write(cache / (c+".json"), c+".json")


def frame(payload):
    f = pd.DataFrame(payload["rows"], columns=payload["fields"]).set_index("date")
    assert f.index.is_unique and f.index.is_monotonic_increasing and f.code.nunique() == 1
    return f.drop(columns="code").apply(pd.to_numeric)


def etf_frame(payload):
    rows = payload["rows"]
    f = pd.DataFrame([r[:6] for r in rows], columns=["date", *RAW]).set_index("date").apply(pd.to_numeric)
    f["tradestatus"], f["isST"] = 1, 0
    f["dividend"] = [payload["dividends"].get(d, 0) for d in f.index]
    f["split"] = 1.
    for day, factor in payload["splits"].items():
        if not f.index[0] <= day <= f.index[-1]:
            continue
        k = f.index.searchsorted(day)
        choices = [i for i in range(k, min(k+3,len(f)))
                   if .85 < f.open.iloc[i]*factor/f.close.iloc[i-1] < 1.15]
        assert len(choices) == 1, (day, choices)
        f.iloc[choices[0], f.columns.get_loc("split")] = factor
    f["preclose"] = (f.close.shift() - f.dividend) / f.split
    f["annotation"] = [any(isinstance(x,dict) and x for x in r[6:]) for r in rows]
    return f


@dataclass(frozen=True)
class Signal:
    t: int
    code: str
    kind: str
    cap: float
    stop: float
    old: bool


class Asset:
    def __init__(self, code, f, days, fund=False):
        self.fund, self.tick = fund, .001 if fund else .01
        f = f.reindex(days)
        good = (f.tradestatus.eq(1) & f.volume.gt(0) & f.low.gt(0) &
                f.low.le(f[["open","close"]].min(axis=1)) & f.high.ge(f[["open","close"]].max(axis=1)))
        prior = f.close.where(good).ffill().shift()
        actions = (f.preclose-prior).abs().gt(.00011) & good
        if fund:
            actions |= f.annotation.eq(True)
        self.traded, self.st, self.action = good.to_numpy(), f.isST.ne(0).to_numpy(), actions.to_numpy()
        self.open, self.close, self.high, self.low = (f[k].to_numpy() for k in RAW[:4])
        self.mark = f.close.where(good).ffill().to_numpy()
        self.pre = f.preclose.to_numpy()
        # 未知股票权益细节时，小幅参考价变化按等值现金，大幅变化按等值份额折算。
        if fund:
            div, split = f.dividend.fillna(0), f.split.fillna(1)
        else:
            large = actions & ((prior/f.preclose-1).abs() > .08)
            div = (prior-f.preclose).where(actions & ~large, 0)
            split = (prior/f.preclose).where(large, 1)
        self.div, self.split = div.to_numpy(), split.to_numpy()
        self.adj = (f.preclose / prior).where(actions, 1).fillna(1).to_numpy()
        # 当前尺度上的均线；复权因子仅使用已经发生的权益事件。
        scale = pd.Series(self.adj,index=days).cumprod()
        comparable = (f.close/scale)[good]
        self.ma10, self.ma20 = ((comparable.rolling(n).mean().reindex(days)*scale).to_numpy() for n in (10,20))
        self.q = {}
        self.signals = []
        self.valid = (good & ~actions).rolling(21).sum().eq(21).to_numpy()
        self.usable = self.valid & ~self.st & (True if fund else (self.close <= 30))
        bars = [tuple(Decimal(str(v)) for v in r) if ok else None
                for ok,r in zip(self.traded, f[RAW].to_numpy())]
        for t in np.flatnonzero(self.usable):
            q = sp.metrics(bars[t-20:t+1])
            if fund:
                q["etf_pullback"] = t >= 21 and self.valid[t-1] and sp.etf_pullback(bars[t-21:t+1])
                self.q[t] = q
            kind = "standard" if q["confirmed"] else "reclaim" if q["reclaimed"] and not fund else None
            if not kind and fund and q["etf_pullback"]:
                kind = "etf_retest"
            if kind:
                old = kind=="standard" and q["pullback_close"] >= q["pullback_mas"][1]
                stop = q["stop"] if kind=="standard" else min(q["stop"],q["low"]) if kind=="reclaim" else q["low"]
                self.signals.append(Signal(int(t), code, kind, q["close"], stop, old))


def charge(value, day, fund, sell, free):
    if free:
        return 0.
    transfer = 0 if fund else .00002 if day < "2022-04-29" else .00001
    tax = 0 if fund or not sell else .001 if day < "2023-08-28" else .0005
    return max(5., value*.00025) + value*(transfer+tax)


def entry(s, a, t, intraday, slip):
    if not a.traded[t] or a.st[t] or a.action[t]:
        return "unavailable", 0
    op, low = a.open[t], a.low[t]
    if op <= s.stop:
        return "open_invalid", 0
    # 用全部一价上涨及涨停开盘代理买盘排队。对 ETF 不套用个股 10% 限制。
    upper = not a.fund and op >= math.floor(a.pre[t]*1.1*100+.5000001)/100-1e-8
    if upper or (a.high[t]==low and op>a.pre[t]):
        return "queue", 0
    if op <= s.cap:
        price = math.ceil(op*(1+slip)/a.tick-1e-8)*a.tick
        return "open", min(s.cap,a.high[t],price)
    if low > s.cap:
        return "above", 0
    if low <= s.stop:
        return "intraday_order_unknown", 0
    if low == s.cap:
        return "touch_only", 0
    return ("intraday", s.cap) if intraday else ("intraday_skipped", 0)


def affordable(budget, cap, lot, day, fund, free):
    shares = int(budget/cap/lot)*lot
    if shares and shares*cap+charge(shares*cap,day,fund,False,free) > budget+1e-7:
        shares -= lot
    return shares


def trade_mean_interval(ledger, curve):
    # 按平仓月整体抽样，同月重复或重叠的交易一起进出样本。
    months = {row[0][:7]: [0.,0] for row in curve}
    for trade in ledger:
        group = months[trade["exit"][:7]]
        group[0] += trade["net"]
        group[1] += 1
    values = np.array(list(months.values()))
    rng = np.random.default_rng(20261209)
    draws = values[rng.integers(len(values),size=(3000,len(values)))].sum(axis=1)
    valid = draws[:,1]>0
    if not valid.any():
        return None
    return np.quantile(draws[valid,0]/draws[valid,1],[.025,.975]).tolist()


def simulation(assets, grouped, days, index, period, threshold=8, intraday=False,
               old=False, slip=.0005, free=False, premium=False, standard_only=False, hash_order=False):
    start, end = PERIODS[period]
    times = np.flatnonzero((days>=start)&(days<=end))
    cash, book, orders = float(INITIAL), {}, []
    ledger, curve, raw, allocated = [], [], Counter(), Counter()
    patterns, fill_patterns = Counter(), Counter()
    signals_days = set()
    full_fees = slips = 0.
    delay = actions = four_week = 0
    for t in times:
        day = days[t]
        for code,p in list(book.items()):
            a = assets[code]
            if a.action[t]:
                actions += 1
                amt = p["qty"]*a.div[t]
                cash += amt
                p["received"] += amt
                p["qty"] *= a.split[t]
                p["pending"] *= a.split[t]
                p["stop"] *= a.adj[t]
            if p["pending"]<=0:
                continue
            # 开盘无可验证买方时，整日顺延，后续收盘仍可升级为清仓。
            floor = math.floor(a.pre[t]*(.95 if a.st[t] else .90)*100+.5000001)/100 if np.isfinite(a.pre[t]) else 0
            if (not a.traded[t] or (not a.fund and a.open[t]<=floor+1e-8)
                    or (a.high[t]==a.low[t] and a.open[t]<a.pre[t])):
                delay += 1
                continue
            price = max(a.low[t],math.floor(a.open[t]*(1-slip)/a.tick+1e-8)*a.tick)
            qty = p["pending"]
            fee = charge(qty*price,day,a.fund,True,free)
            received = price*qty-fee
            full_fees += fee
            slips += (a.open[t]-price)*qty
            cash += received
            p["received"] += received
            p["qty"] -= qty
            p["pending"] = 0
            p["sales"].append([day,qty,price,fee])
            if p["qty"]<1e-6:
                p["exit"] = day
                p["net"] = p["received"]/p["cost"]-1
                ledger.append(p)
                del book[code]
        for s,qty in orders:
            a = assets[s.code]
            outcome, price = entry(s,a,t,intraday,slip)
            allocated[outcome] += 1
            if not price:
                continue
            fee = charge(qty*price,day,a.fund,False,free)
            cost = qty*price+fee
            assert s.code not in book and cash+1e-6 >= cost and s.stop < price <= s.cap
            cash -= cost
            full_fees += fee
            if outcome=="open":
                slips += qty*(price-a.open[t])
            fill_patterns[s.kind] += 1
            book[s.code] = dict(code=s.code, signal=days[s.t], buy=day, entry_index=t, kind=s.kind, cap=s.cap,
                                initial_stop=s.stop, stop=s.stop, qty=qty, initial_qty=qty, pending=0., half=False,
                                received=0., cost=cost, price=price, buy_fee=fee, sales=[])
        holding = 0.
        for c,p in book.items():
            a = assets[c]
            holding += p["qty"]*a.mark[t]
            if t-p["entry_index"]==19:
                four_week += 1
            if not a.traded[t]:
                continue
            if a.close[t] <= p["stop"]+1e-9 or a.close[t] < a.ma20[t]-1e-9:
                p["pending"] = p["qty"]
            elif a.close[t]<a.ma10[t]-1e-9 and not p["half"] and not p["pending"]:
                p["pending"] = int((p["qty"]/2+1e-9)/100)*100
                p["half"] = True
        nav = cash+holding
        curve.append([day,nav,holding/nav])
        orders = []
        if t==times[-1]:
            continue
        budget = max(0,min(cash,EXPOSURE*nav-holding))
        candidates = grouped.get(t,[])
        if hash_order:
            candidates = sorted(candidates,key=lambda s: hashlib.sha256(f"{day}/{s.code}".encode()).digest())
        for s in candidates:
            if old and not s.old or standard_only and s.kind!="standard":
                continue
            if premium:
                cap = min(30.,math.floor(s.cap*1.01*100+1e-7)/100)
                s = Signal(s.t,s.code,s.kind,cap,s.stop,s.old)
            if s.cap<=s.stop or (s.cap-s.stop)*100>threshold*s.cap+1e-9:
                continue
            a = assets[s.code]
            patterns[s.kind] += 1
            signals_days.add(t)
            # 次日行情只用于事后计数，不回流到同日委托排序或资金分配。
            raw[entry(s,a,t+1,intraday,slip)[0]] += 1
            if s.code in book:
                allocated["already_held"] += 1
                continue
            limit = min(budget,nav*SINGLE,nav*RISK*s.cap/(s.cap-s.stop))
            qty = affordable(limit,s.cap,100,day,a.fund,free)
            if not qty:
                allocated["budget"] += 1
                continue
            budget -= qty*s.cap+charge(qty*s.cap,day,a.fund,False,free)
            orders.append((s,qty))
    eq = np.array([r[1] for r in curve])
    dd = eq/np.maximum.accumulate(eq)-1
    returns = np.array([p["net"] for p in ledger])
    weights = np.array([r[2] for r in curve])
    idx = index[times]
    equity_year, year_end = {}, INITIAL
    for y in sorted({r[0][:4] for r in curve}):
        last = next(r[1] for r in reversed(curve) if r[0].startswith(y))
        equity_year[y] = last/year_end-1
        year_end = last
    total = sum(raw.values())
    assert sum(allocated.values())==total and sum(fill_patterns.values())==len(ledger)+len(book)
    closed_pnl = sum(p["received"]-p["cost"] for p in ledger)
    open_pnl = sum(p["received"]+p["qty"]*assets[c].mark[times[-1]]-p["cost"] for c,p in book.items())
    assert abs(eq[-1]-INITIAL-closed_pnl-open_pnl)<.01
    assert all(p["buy"] > p["signal"] and all(sale[0] > p["buy"] for sale in p["sales"])
               for p in [*ledger,*book.values()])
    by_kind = {}
    for k in sorted(patterns):
        subset = [p["net"] for p in ledger if p["kind"]==k]
        by_kind[k] = dict(signals=patterns[k], fills=fill_patterns[k], closed=len(subset),
                          avg=np.mean(subset) if subset else None, win=np.mean(np.array(subset)>0) if subset else None)
    summary = dict(start=curve[0][0], end=curve[-1][0], sessions=len(times), signal_days=len(signals_days),
                   signals=total, price_outcomes=raw, portfolio_outcomes=allocated, fills=sum(fill_patterns.values()),
                   closed=len(ledger), open=len(book), open_mark=eq[-1]-cash, net=eq[-1]/INITIAL-1,
                   max_dd=dd.min(), trough=curve[dd.argmin()][0], fees=full_fees, slip_cost=slips,
                   exposure=weights.mean(), benchmark=idx[-1]/idx[0]-1,
                   exposure_benchmark=np.prod(1+weights[:-1]*np.diff(idx)/idx[:-1])-1,
                   win=float((returns>0).mean()) if len(returns) else None,
                   mean=float(returns.mean()) if len(returns) else None,
                   median=float(np.median(returns)) if len(returns) else None,
                   delays=delay, held_actions=actions, week_four=four_week, by_kind=by_kind, yearly=equity_year)
    return summary, dict(curve=curve, closed=ledger, open=list(book.values()))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--freeze-stock-cache",type=Path)
    args = ap.parse_args()
    bundle = HERE/"股票原始行情.zip"
    if args.freeze_stock_cache:
        freeze(args.freeze_stock_cache,bundle)
    with ZipFile(bundle) as z:
        get = lambda c: json.loads(z.read(c+".json"))
        codes = cohort(get("universe-20191231"))
        bench = frame(get("sh.000300"))
        days = bench.index.to_numpy(dtype=str)
        stocks = {c: Asset(c, frame(get(c)), days) for c in codes}
    funds = {c: Asset(c, etf_frame(p),days,True) for c,p in
             json.loads(gzip.decompress((HERE/"ETF未复权行情.json.gz").read_bytes())).items()}
    setups = {}
    for group, assets in (("stock",stocks),("etf",funds)):
        grouped = defaultdict(list)
        for c,a in sorted(assets.items()):
            for s in a.signals:
                if group=="etf" and c in sp.SECTORS:
                    q = {k:v.q[s.t] for k,v in funds.items() if s.t in v.q}
                    rank = sp.sector_ranking(q,sp.SECTORS,sp.BENCHMARK[0])
                    if c not in sp.strong_sectors(q,rank,len(sp.SECTORS)):
                        continue
                grouped[s.t].append(s)
        setups[group] = grouped
    results, detail = {}, {}
    for g,assets in (("stock",stocks),("etf",funds)):
        results[g], detail[g] = {}, {}
        for period in PERIODS:
            grid = {"base":{}, "intraday":{"intraday":True}, "old":{"old":True}, "free":{"free":True,"slip":0.},
                    "double_slip":{"slip":.001}, "risk6":{"threshold":6}, "risk10":{"threshold":10}}
            if g=="stock":
                grid.update(standard=dict(standard_only=True), premium_standard=dict(standard_only=True,premium=True),
                            hash_order=dict(hash_order=True))
            results[g][period] = {}
            for case,params in grid.items():
                summary, audit = simulation(assets,setups[g],days,bench.close.to_numpy(),period,**params)
                results[g][period][case] = summary
                if case=="base":
                    detail[g][period] = audit
                    summary["trade_mean_month_ci95"] = trade_mean_interval(audit["closed"],audit["curve"])
        print(g,[(p,round(results[g][p]["base"]["net"],4)) for p in PERIODS],flush=True)
    results["coverage"] = dict(stocks=len(stocks),from_date=days[0],to_date=days[-1],
                               last_before_end=[c for c,a in stocks.items() if not a.traded[-1]],
                               stock_action_bars=sum(int(a.action.sum()) for a in stocks.values()),
                               common_etf_first=days[next(t for t in range(len(days)) if all(t in a.q for a in funds.values()))],
                               frozen_input_sha256=hashlib.sha256(bundle.read_bytes()).hexdigest())
    dump = lambda x: x.item() if isinstance(x,np.generic) else str(x)
    (HERE/"回测结果.json").write_text(json.dumps(results,ensure_ascii=False,indent=2,default=dump,allow_nan=False),encoding="utf8")
    (HERE/"逐日净值与交易.json.gz").write_bytes(gzip.compress(json.dumps(detail,ensure_ascii=False,default=dump,allow_nan=False).encode(),mtime=0))


if __name__=="__main__":
    main()
