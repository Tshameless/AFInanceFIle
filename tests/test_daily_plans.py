import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sync_limit_up as app
import swing_plan as swing


class DailyPlanTests(unittest.TestCase):
    def test_two_sectors_can_have_different_outcomes(self):
        item = {"promotion_groups": {"甲组": ["000001"], "乙组": ["000002"]}}
        stocks = {"000001": {"name": "甲", "streak": 2}}
        self.assertEqual(app.review_first_boards(item, stocks, True)["status"], "部分兑现")
        stocks["000002"] = {"name": "乙", "streak": None}
        self.assertEqual(app.review_first_boards(item, stocks, True)["status"], "证据不足")

    def test_calendar_crosses_month_and_skips_holiday(self):
        september = {"data": [{"jyrq": "2026-09-30", "jybz": "0"}]}
        october = {"data": [{"jyrq": f"2026-10-{day:02}", "jybz": str(int(day == 8))}
                            for day in range(1, 9)]}
        with patch.object(app, "fetch_json", side_effect=[september, october]):
            self.assertEqual(app.next_trading_day(date(2026, 9, 29)), date(2026, 10, 8))
        with patch.object(app, "fetch_json", return_value={"data": []}), self.assertRaises(ValueError):
            app.next_trading_day(date(2026, 9, 29))

    def test_plan_lifecycle_cannot_see_intraday_or_overwrite_original(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            notes = root / "复盘笔记"
            before, after = "2026-11-25", "2026-11-26"
            source = "https://example.org/pool"
            a = {"code": "000001", "name": "甲", "streak": 3, "first_limit_time": "09:33:00"}
            b = {"code": "000002", "name": "乙", "streak": 1, "first_limit_time": "09:35:00"}
            snapshot = {"date": before, "pool_source": source, "session": "盘中快照", "stocks": [a, b]}
            market = {"date": before, "quotes": {}, "missing": {"510300": "日线缺失"},
                      "hot_review": {"rows": [], "pending": []}}
            with patch.object(app, "datetime") as clock, patch.object(app, "next_trading_day", return_value=date.fromisoformat(after)), \
                    patch.object(app, "hot_market", return_value=market) as collect:
                clock.now.return_value.date.return_value = date.fromisoformat(before)
                app.save_daily_plan(snapshot, root)
                self.assertFalse(notes.exists())
                collect.assert_not_called()
                notes.mkdir()
                (notes / f"{before}.md").write_text(
                    '```swing-holdings\n{"600001":{"initial_stop":8,"reduced":false}}\n```', encoding="utf-8")
                snapshot["session"] = "盘后抓取快照"
                app.save_daily_plan(snapshot, root)
                collect.assert_called_once_with(date.fromisoformat(before), notes, [a, b])
                original = notes / "预案" / f"{before}.json"
                saved = original.read_bytes()
                plan = json.loads(saved)
                self.assertEqual([i["id"] for i in plan["items"]], ["sectors", "entry"])
                app.save_daily_plan({**snapshot, "stocks": [b]}, root)
                self.assertEqual(original.read_bytes(), saved)
                clock.now.return_value.date.return_value = date.fromisoformat(after)
                app.save_daily_plan({**snapshot, "date": "2026-11-24"}, root)
                self.assertFalse((original.parent / "2026-11-24.json").exists())
            following = {"date": after, "pool_source": source, "session": "盘中快照", "stocks": [{**a, "streak": 4}]}
            def read():
                return app.load_plans(notes, {before: snapshot, after: following})[before]
            self.assertFalse(read()["closed"])
            self.assertEqual(read()["review"], {})
            following["session"] = "盘后抓取快照"
            self.assertEqual(read()["review"]["entry"]["status"], "证据不足")
            self.assertFalse(read()["evidence"])
            self.assertEqual(original.read_bytes(), saved)

    def test_legacy_review_keeps_its_original_criteria(self):
        with tempfile.TemporaryDirectory() as temp:
            notes = Path(temp)
            before, after = "2026-11-25", "2026-11-26"
            source = "https://example.org/pool"
            snapshot = {"pool_source": source}
            following = {"pool_source": source, "session": "盘后抓取快照",
                         "stocks": [{"code": "000001", "name": "甲", "streak": 4}]}
            original = notes / "预案" / f"{before}.json"
            original.parent.mkdir()
            original.write_text(json.dumps({"target_date": after, "items": [
                {"id": "leaders", "required_streak": 4, "watch": {"000001": "甲"}},
                {"id": "firsts", "required_streak": 2, "watch": {"000002": "乙"}}]}), encoding="utf-8")
            saved = original.read_bytes()
            def read():
                return app.load_plans(notes, {before: snapshot, after: following})[before]
            self.assertEqual(read()["review"]["leaders"]["status"], "兑现")
            self.assertEqual(read()["review"]["firsts"]["status"], "未兑现")
            following["pool_source"] = "https://example.org/other"
            self.assertEqual(read()["review"]["firsts"]["status"], "证据不足")
            folder = notes / "预案回顾"
            folder.mkdir()
            findings = {"leaders": {"status": "部分兑现", "actual": "核实分时", "problem": "盘中分歧", "next_time": "查看首次回封"}}
            (folder / f"{after}.json").write_text(json.dumps({"plan_date": before, "items": findings}), encoding="utf-8")
            self.assertEqual(read()["review"]["leaders"], findings["leaders"])
            self.assertEqual(original.read_bytes(), saved)

    def test_pullback_needs_prior_touch_and_next_close_and_volume(self):
        d = Decimal
        bars = [(d(i), d(i), d(i + 1), d(i - 1), d(10)) for i in range(10, 31)]
        bars[-2] = (d(29), d(28), d(30), d(25), d(8))
        bars[-1] = (d(29), d(30), d(31), d(29), d(10))
        q = swing.metrics(bars)
        self.assertTrue(q["confirmed"])
        self.assertEqual(q["stop"], 25)
        bars[-1] = (*bars[-1][:4], d(8))
        self.assertFalse(swing.metrics(bars)["confirmed"])

    def test_universe_price_cap_etf_exemption_and_evidence(self):
        quotes = {c: {"return_20": 1, "close": 31, "ma5": 29, "ma10": 28, "ma20": 27, "confirmed": True,
                      "volume_lots": [100, 70, 110], "amount_floor": 0, "stop": 29} for c in swing.NAMES}
        quotes["516020"]["return_20"] = 8
        quotes["002407"] = {**quotes["510300"], "close": 30}
        market = {"quotes": quotes, "hot_review": {"rows": [
            {"code": "002407", "name": "多氟多", "close": 30, "rank": 8}], "pending": []}}
        items = swing.plan_items(market)
        self.assertEqual({i["code"] for i in items if "code" in i}, {"510300", "516020", "002407"})
        self.assertEqual(swing.review_item(items[0], market)["status"], "兑现")
        del quotes["512720"]
        self.assertEqual(swing.review_item(items[0], market)["status"], "证据不足")
        self.assertEqual([i["code"] for i in swing.plan_items(market) if "code" in i], ["510300", "002407"])
        entry = next(i for i in items if i.get("code") == "002407")
        self.assertEqual((entry["stop"], entry["cap"]), (29, 30))
        self.assertIn("高于 29 元且不超过 30 元", entry["check"])
        self.assertIn("计划价差 1 元", entry["sizing"])
        self.assertIn("收盘 ≤ 29 元", entry["exit"])
        self.assertIn("MA10 减半", entry["exit"])
        q = quotes["002407"]
        q.update(open=31, low=30.5, high=32)
        self.assertEqual(swing.review_item(entry, market)["status"], "未触发")
        q["low"] = 27
        self.assertEqual(swing.review_item(entry, market)["status"], "证据不足")
        q.update(open=25, low=25)
        self.assertEqual(swing.review_item(entry, market)["status"], "未触发")

    def test_archived_swing_holdings_item_can_still_be_reviewed(self):
        with tempfile.TemporaryDirectory() as temp:
            notes = Path(temp)
            original = notes / "预案" / "2026-12-02.json"
            original.parent.mkdir()
            original.write_text(json.dumps({"strategy": "swing_v1", "target_date": "2026-12-03",
                                            "items": [{"id": "holdings", "expectation": "旧案记录"}]}), encoding="utf-8")
            data = {"2026-12-03": {"session": "盘后抓取快照", "stocks": []}}
            archive = app.load_plans(notes, data)["2026-12-02"]
            self.assertEqual(archive["items"][0]["expectation"], "旧案记录")
            self.assertEqual(archive["review"]["holdings"]["status"], "证据不足")

    def test_capacity_without_rank_and_separate_premium_study(self):
        quote = {"return_20": 1, "close": 29.99, "ma5": 29, "ma10": 28, "ma20": 27, "confirmed": False,
                 "volume_lots": [100, 70, 110], "amount_floor": 4e8, "amount": 5.2e8, "stop": 25}
        quotes = {c: dict(quote) for c in swing.NAMES}
        quotes["516020"]["return_20"] = 8
        quotes["002407"] = {**quote, "confirmed": True}
        record = {"name": "多氟多", "code": "002407", "capacity_sector": "516020", "capacity_reason": "氟化工",
                  "rank": None, "close": 29.99}
        market = {"quotes": quotes, "hot_review": {"rows": [], "capacity_rows": [record], "pending": []}}
        self.assertFalse(any(i.get("code") for i in swing.plan_items(market)))
        watch, study = swing.plan_items(market, comparisons=True)
        self.assertEqual((watch["variant"], watch["planned_quantity"], study["variant"]), ("wide_stop", 0, "premium"))
        self.assertEqual((watch["cap"], study["cap"], watch["stop"], study["stop"]), (29.99, 30, 25, 25))
        self.assertIn("5.200 亿元", watch["expectation"])
        self.assertIn("开仓数量为零", swing.review_item(watch, {"quotes": {}})["actual"])
        self.assertIn("仅进入上浮组", swing.review_item(study, {"quotes": {"002407":
                      {"open": 30, "low": 30, "high": 31, "close": 30.1}}})["actual"])
        quotes["516020"]["return_20"] = 1
        self.assertFalse(swing.plan_items(market, comparisons=True))

    def test_eight_percent_boundary_uses_exact_distance(self):
        q = dict(close=20, stop=18.40, return_20=1, ma5=19.9, ma10=19.8, ma20=19.7,
                 volume_lots=[100, 80, 110], confirmed=True)
        market = {"quotes": {"510300": q}, "hot_review": {"rows": [], "pending": []}}
        self.assertEqual([i["risk_pct"] for i in swing.plan_items(market) if i.get("code")], [8])
        q["stop"] = 18.399
        self.assertEqual([i["id"] for i in swing.plan_items(market)], ["sectors", "entry"])
        watch, = swing.plan_items(market, comparisons=True)
        self.assertEqual((watch["variant"], watch["risk_pct"]), ("wide_stop", 8.005))

    def test_reclaim_and_etf_require_a_fresh_pullback(self):
        d = Decimal
        bars = [(d(i), d(i), d(i+1), d(i-1), d(10)) for i in range(9, 31)]
        bars[-2] = (d(29), d(28), d(30), d(25), d(8))
        bars[-1] = (d(27), d(30), d(31), d(24), d(10))
        q = swing.metrics(bars)
        self.assertTrue(q["reclaimed"])
        self.assertFalse(q["confirmed"])
        item = swing.entry_item("600001", q, None, {"name": "样本", "rank": 9}, "reclaim")
        self.assertEqual(item["stop"], 24)
        bars[-1] = (d(27), d(30), d(40), d(24), d(10))
        self.assertFalse(swing.metrics(bars)["reclaimed"])
        bars[-2] = (d(28), d(29), d(30), d(28), d(8))
        self.assertTrue(swing.etf_pullback(bars))
        bars[-2] = (d(28), d(29), d(30), d(24), d(8))
        self.assertFalse(swing.etf_pullback(bars))

    def test_amount_requires_same_session_volume_and_yuan(self):
        d = Decimal
        bar = tuple(map(d, (9, 10, 11, 9, 12)))
        quote = [""] * 36
        quote[2], quote[30], quote[35] = "600001", "20261204150000", "10/12/12000"
        raw = {"qt": {"sh600001": quote}}
        day = date(2026, 12, 4)
        self.assertEqual(swing.actual_amount(day, "600001", raw, bar), 12000)
        for value in ("10/12/1.2", "10/10/12000", "10/12/NaN"):
            quote[35] = value
            self.assertIsNone(swing.actual_amount(day, "600001", raw, bar))

    def test_reject_stale_unordered_or_ex_rights_bars(self):
        day = date(2026, 12, 3)
        rows = [[str(day - timedelta(days=i)), 10, 10, 11, 9, 50] for i in reversed(range(21))]
        def read():
            return swing.read_bars(day, "510300", lambda _: {"code": 0, "data": {"sh510300": {"day": rows}}})
        self.assertEqual(len(read()[2]), 21)
        rows[0].append({"cqr": rows[0][0]})
        with self.assertRaises(ValueError):
            read()
        rows[0].pop()
        rows[-1][0] = rows[-2][0]
        with self.assertRaises(ValueError):
            read()

    def test_reclaim_and_etf_promote_to_formal_entries_within_eight_percent(self):
        base = {"return_20": 1, "close": 20, "ma5": 19.9, "ma10": 19.8, "ma20": 19.7,
                "low": 19.2, "high": 20.1, "open": 19.3, "change_1": 2.0, "ma10_deviation": 1.0,
                "amount_floor": 6e8, "volume_lots": [100, 80, 110], "confirmed": False, "stop": 19.4}
        quotes = {c: dict(base) for c in swing.NAMES}
        quotes["512480"].update(return_20=6, etf_pullback=True, low=19.6)
        quotes["600171"] = {**base, "reclaimed": True, "low": 19.0, "stop": 19.4}
        market = {"quotes": quotes, "hot_review": {
            "rows": [{"code": "600171", "name": "上海贝岭", "close": 20, "rank": 12}], "pending": []}}
        items = swing.plan_items(market)
        ids = {i["id"]: i for i in items}
        self.assertIn("entry_512480", ids)
        self.assertIn("entry_600171", ids)
        self.assertEqual(ids["entry_512480"]["variant"], "etf_retest")
        self.assertEqual(ids["entry_600171"]["variant"], "reclaim")
        self.assertEqual(ids["entry_600171"]["stop"], 19.0)
        self.assertIn("限价买入", ids["entry_600171"]["check"])
        self.assertIn("限价买入", ids["entry_512480"]["check"])

    def test_capacity_falls_back_to_strong_sectors_when_industry_pool_incomplete(self):
        base = {"return_20": 1, "close": 20, "ma5": 19.9, "ma10": 19.8, "ma20": 19.7,
                "low": 19.2, "high": 20.1, "open": 19.3, "change_1": 2.0, "ma10_deviation": 1.0,
                "amount_floor": 6e8, "volume_lots": [100, 80, 110], "confirmed": False, "stop": 19.0}
        quotes = {c: dict(base) for c in swing.NAMES}
        quotes["512480"]["return_20"] = 6
        quotes["600171"] = {**base, "confirmed": True, "close": 20.0, "stop": 19.0}
        record = {"name": "上海贝岭", "code": "600171", "capacity_sector": "512480", "capacity_reason": "半导体设备",
                  "rank": None, "close": 20.0}
        market = {
            "quotes": quotes,
            "hot_review": {"rows": [], "capacity_rows": [record], "pending": []},
            "industry_pool": {"strong": [], "active": set(), "strength_complete": False, "summary": "待核实"},
        }
        items = swing.plan_items(market)
        ids = {i["id"]: i for i in items}
        self.assertIn("entry_600171", ids)

    def test_wide_stop_stock_within_13pct_emits_pullback_limit_entry(self):
        base = {"return_20": 1, "close": 20, "ma5": 19.9, "ma10": 19.8, "ma20": 19.7,
                "low": 19.2, "high": 20.1, "open": 19.3, "change_1": 2.0, "ma10_deviation": 1.0,
                "amount_floor": 6e8, "volume_lots": [100, 80, 110], "confirmed": False, "stop": 19.0}
        quotes = {c: dict(base) for c in swing.NAMES}
        quotes["600877"] = {**base, "confirmed": True, "close": 11.32, "stop": 10.14, "change_1": 10.01}
        market = {"quotes": quotes, "hot_review": {
            "rows": [{"code": "600877", "name": "电科芯片", "close": 11.32, "rank": 25}], "pending": []}}
        items = swing.plan_items(market)
        ids = {i["id"]: i for i in items}
        self.assertIn("entry_600877", ids)
        entry = ids["entry_600877"]
        self.assertEqual(entry["variant"], "pullback_limit")
        self.assertEqual(entry["cap"], 11.02)
        self.assertEqual(entry["stop"], 10.14)
        self.assertLessEqual(entry["risk_pct"], 8.0)
        studies = swing.plan_items(market, comparisons=True)
        self.assertTrue(any(s["variant"] == "wide_stop" and s["code"] == "600877" for s in studies))

    def test_sentiment_climax_guard_uses_relative_impulse(self):
        climax = swing.climax_check(86, [50, 40, 48, 50])
        self.assertTrue(climax["is_climax"])
        self.assertAlmostEqual(climax["ratio"], 1.83, places=2)
        steady = swing.climax_check(86, [82, 85, 80, 88, 84])
        self.assertFalse(steady["is_climax"])
        base = {"return_20": 1, "close": 20, "ma5": 19.9, "ma10": 19.8, "ma20": 19.7,
                "low": 19.2, "high": 20.1, "open": 19.3, "change_1": 2.0, "ma10_deviation": 1.0,
                "amount_floor": 6e8, "volume_lots": [100, 80, 110], "confirmed": False, "stop": 19.0}
        quotes = {c: dict(base) for c in swing.NAMES}
        market = {"quotes": quotes, "hot_review": {"rows": [], "pending": []}, "sentiment": climax}
        items = swing.plan_items(market)
        self.assertEqual(items[0]["id"], "sentiment_guard")
        self.assertIn("1.83 倍", items[0]["expectation"])
        self.assertEqual(swing.review_item(items[0], {"quotes": {}})["status"], "已提示")

    def test_low_board_candidates_feed_plan_without_duplicating_hot_rank(self):
        raw = [
            {"code": "002101", "name": "广东鸿图", "price": 8.01, "streak": 1, "industry": "汽车零部"},
            {"code": "300123", "name": "创业板", "price": 10.0, "streak": 1, "industry": "软件"},
            {"code": "600001", "name": "ST样本", "price": 5.0, "streak": 1, "industry": "化工"},
            {"code": "600002", "name": "高价样本", "price": 35.0, "streak": 1, "industry": "半导体"},
            {"code": "000573", "name": "粤宏远", "price": 6.14, "streak": 4, "industry": "地产"},
        ]
        low_rows = swing.low_board_candidates(raw)
        self.assertEqual([r["code"] for r in low_rows], ["002101"])
        base = {"return_20": 1, "close": 20, "ma5": 19.9, "ma10": 19.8, "ma20": 19.7,
                "low": 19.2, "high": 20.1, "open": 19.3, "change_1": 2.0, "ma10_deviation": 1.0,
                "amount_floor": 6e8, "volume_lots": [100, 80, 110], "confirmed": False, "stop": 19.0}
        quotes = {c: dict(base) for c in swing.NAMES}
        quotes["002101"] = {**base, "confirmed": True, "close": 8.01, "stop": 7.12, "change_1": 10.03}
        market = {"quotes": quotes, "hot_review": {"rows": [], "pending": []}, "low_board_rows": low_rows}
        items = swing.plan_items(market)
        ids = [i["id"] for i in items if i.get("code") == "002101"]
        self.assertEqual(ids, ["entry_002101"])
        entry = next(i for i in items if i["id"] == "entry_002101")
        self.assertEqual((entry["variant"], entry["cap"], entry["stop"]), ("pullback_limit", 7.73, 7.12))
        self.assertIn("涨停池低位 1 板", entry["expectation"])
        # Deduplicated when also present in Eastmoney top-100
        market["hot_review"]["rows"] = [{"code": "002101", "name": "广东鸿图", "close": 8.01, "rank": 40}]
        ids2 = [i["id"] for i in swing.plan_items(market) if i.get("code") == "002101"]
        self.assertEqual(ids2, ["entry_002101"])
