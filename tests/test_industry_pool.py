from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import industry_pool as pool
import swing_plan
import sync_limit_up as app


class IndustryPoolTests(unittest.TestCase):
    def test_index_export_distinguishes_late_close_gap_and_empty_series(self):
        from openpyxl import Workbook
        book = Workbook()
        header = [""] * 15
        header[9], header[13] = "Close", "成交额（亿元）"
        book.active.append(header)
        codes = list(pool.INDUSTRIES)[:3]
        dates = [str(date(2026, 11, 1) + timedelta(days=i)) for i in range(21)]
        for i, day in enumerate(dates):
            for c in [pool.BENCH, *codes[:2]]:
                if (c == codes[0] and i == 20) or (c == codes[1] and i == 3):
                    continue
                row = [None] * 15
                row[0], row[1], row[9], row[13], row[14] = day.replace("-", ""), c, 10, 1, 2
                book.active.append(row)
        export = BytesIO()
        book.save(export)
        quotes, errors = pool.index_quotes(dates, lambda *_: export.getvalue())
        self.assertIn(pool.BENCH, quotes)
        self.assertIn(dates[-2], errors[codes[0]])
        self.assertIn("缺日", errors[codes[1]])
        self.assertIn("未返回", errors[codes[2]])

    def test_seventh_and_fourth_boundaries_and_separate_starting_list(self):
        sectors = {str(i): dict(r20=40-i, r5=0, close=11, ma20=10) for i in range(1, 36)}
        for i in range(7, 12):
            sectors[str(i)]["r5"] = 20-i
        strong, starting = pool.rank_sectors(sectors, {"r20": 0, "r5": 0})
        self.assertEqual(strong, list(map(str, range(1, 8))))
        self.assertEqual(starting, ["8", "9", "10"])
        self.assertEqual(len(pool.INDUSTRIES), 35)

    def test_breadth_precedes_stock_filters_and_top_three_use_amount(self):
        names = {"600001": "甲", "000002": "乙", "000003": "丙", "000004": "丁",
                 "920001": "北交", "688001": "科创", "300001": "创业", "600005": "XD*ST甲",
                 "600006": "高价", "600007": "停牌", "000008": "低相对强度"}
        quotes = {c: dict(close=30, ma20=20, median_amount=i+1, r5=1, r20=2) for i, c in enumerate(names)}
        del quotes["600007"]
        quotes["600006"]["close"] = 30.01
        quotes["000008"]["r20"] = 1.99
        row = {"r20": 2}
        ok, selected = pool.assess_sector(row, names, quotes)
        self.assertTrue(ok)
        self.assertEqual((row["above"], row["valid"]), (10, 10))
        self.assertEqual(selected, ["000004", "000003", "000002"])
        for c in ["920001", "688001", "300001", "600005", "600006"]:
            quotes[c]["close"] = 10
        self.assertTrue(pool.assess_sector(row, names, quotes)[0])
        quotes["000008"]["close"] = 10
        self.assertFalse(pool.assess_sector(row, names, quotes)[0])

    def test_turnover_median_uses_twenty_actual_days_and_no_estimate(self):
        dates = [str(date(2026, 11, 1) + timedelta(days=i)) for i in range(21)]
        rows = [[d, 10, 10, 0, 0, 10, 10, n*10, n] for n, d in enumerate(dates, 1)]
        self.assertEqual(pool.member_quote(rows, dates)["median_amount"], 115000)
        rows[-1][8] = ""
        self.assertIsNone(pool.member_quote(rows, dates)["median_amount"])
        with self.assertRaises(ValueError):
            pool.member_quote(rows[:-1], dates)
        rows[-1][3] = -1
        with self.assertRaises(ValueError):
            pool.member_quote(rows, dates)

    def test_same_day_reruns_fifth_session_expiry_and_early_exits(self):
        dates = ["2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
        code, sector = "600001", "H30184"
        old = {code: {"sector": sector, "since": dates[0], "verified": dates[3]}}
        index, names, qs = {sector: {"ma20": 10, "close": 10}}, {sector: {code: "甲"}}, {code: {"ma20": 10, "close": 10}}
        def run(window, previous):
            return pool.follow(window, previous, {}, index, names, qs)
        fifth, pending, exits = run(dates[:-1], old)
        self.assertEqual((pending, exits), ({}, {}))
        self.assertEqual(fifth[code]["since"], dates[0])
        self.assertEqual(run(dates[:-1], old)[0], fifth)
        self.assertIn("到期", run(dates, fifth)[2][code]["reason"])
        qs[code]["close"] = 9
        self.assertIn("个股", run(dates[:-1], old)[2][code]["reason"])
        index[sector]["close"] = 9
        self.assertIn("行业", run(dates[:-1], old)[2][code]["reason"])

    def test_index_outage_preserves_tracking_but_cannot_generate_new_picks(self):
        dates = [str(date(2026, 11, 1) + timedelta(days=i)) for i in range(21)]
        old = {"600001": dict(sector="H30184", since=dates[-2], verified=dates[-2])}
        with patch.object(pool, "index_quotes", side_effect=OSError("行情待发布")):
            result = pool.collect(dates, {"active": old}, [])
        self.assertEqual(result["pending"], old)
        self.assertEqual(result["active"], {})
        self.assertFalse(result["ranked"] or result["complete"])

    def test_dynamic_capacity_and_hot_rank_produce_one_entry_without_etf(self):
        q = dict(close=20, ma5=18, ma10=17, ma20=16, stop=19, confirmed=True,
                 volume_lots=[10, 8, 12], amount_floor=5e8)
        record = dict(code="600001", name="样本", rank=3, close=20, capacity_sector="H30164",
                      capacity_name="乘用车及零部件", capacity_reason="成交额中位数行业第一")
        rotation = dict(active={"600001": {}}, strong=["H30164"], strength_complete=True, summary="行业已核验")
        market = dict(quotes={"600001": q}, industry_pool=rotation,
                      hot_review=dict(rows=[record], capacity_rows=[], pending=[]))
        items = swing_plan.plan_items(market)
        entry, = [i for i in items if i.get("code")]
        self.assertIn("第 3 名", entry["expectation"])
        self.assertIn("乘用车及零部件", entry["expectation"])
        market["hot_review"].update(rows=[], capacity_rows=[{**record, "rank": None}])
        self.assertEqual([i["code"] for i in swing_plan.plan_items(market) if i.get("code")], ["600001"])
        self.assertEqual(swing_plan.review_item(items[0], market)["status"], "兑现")

    def test_late_supplement_is_unique_and_preserves_original_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-12-03.json"
            initial = dict(source="盘后", industry_pending=True, target_date="2026-12-04", comparisons=[],
                           items=[dict(id="entry_600001", code="600001", cap=10, expectation="人气入围"),
                                  dict(id="industry_strength")])
            app.archive_once(path, initial)
            first = path.read_bytes()
            extra = dict(captured="2026-12-03T21:30:00+08:00", summary="行业已齐", target_date="2026-12-04",
                         items=[dict(id="entry_600001", code="600001", cap=11, capacity_basis="通信设备容量观察池"),
                                dict(id="entry_600002", code="600002"),
                                dict(id="industry_strength")], comparisons=[])
            app.archive_once(path.parent / "行业补充" / path.name, extra)
            read = app.read_plan(path)
            self.assertEqual([i["id"] for i in read["items"]], ["entry_600001", "entry_600002", "industry_strength"])
            self.assertEqual(read["items"][0]["cap"], 10)
            self.assertIn("通信设备容量观察池", read["items"][0]["expectation"])
            self.assertEqual(path.read_bytes(), first)

    def test_supplement_replaces_no_entry_only_with_formal_signal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-12-04.json"
            watch = dict(id="wide_stop_600001", code="600001")
            base = dict(source="盘后", target_date="2026-12-07", industry_pending=True,
                        items=[dict(id="entry", complete=False)], comparisons=[watch])
            app.archive_once(path, base)
            extra = dict(captured="2026-12-04T18:30:00+08:00", summary="补核", target_date=base["target_date"],
                         items=[dict(id="industry_strength")], comparisons=[watch])
            supplement = path.parent / "行业补充" / path.name
            app.archive_once(supplement, extra)
            read = app.read_plan(path)
            self.assertFalse(read["industry_pending"])
            self.assertIn("entry", [i["id"] for i in read["items"]])
            extra["items"].append(dict(id="entry_600002", code="600002"))
            supplement.write_text(json.dumps(extra), encoding="utf-8")
            read = app.read_plan(path)
            self.assertEqual([i["id"] for i in read["items"]], ["industry_strength", "entry_600002"])
            self.assertEqual(read["comparisons"], [watch])

    def test_known_incomparable_capacity_stock_does_not_block_others(self):
        records = [dict(code=c, capacity_sector="930910") for c in ("600001", "600002")]
        market = dict(industry_pool=dict(complete=True, active={r["code"]: {} for r in records}),
                      hot_review=dict(rows=[], capacity_rows=records), quotes={"600001": {}},
                      missing={"600002": "窗口内有除权等附注，待核对可比价格"})
        self.assertTrue(app.capacity_ready(market))
        market["missing"]["600002"] = "连接超时"
        self.assertFalse(app.capacity_ready(market))
