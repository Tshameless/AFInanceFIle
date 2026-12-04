from datetime import date
import unittest

import hot_review as hot


class HotReviewTests(unittest.TestCase):
    def test_close_change_without_comparable_trend(self):
        day = date(2026, 12, 4)
        quote = [""] * 33
        quote[2:5] = ["603030", "3.13", "3.48"]
        quote[30], quote[32] = "20261204150000", "-10.06"
        checked = hot.session_change(day, quote, "603030", 3.13)
        self.assertEqual(checked["change_1"], -10.06)
        row = dict(code="603030", name="全筑股份", rank=5, close=3.13, focus=True, heat=[], tags=[],
                   analysis="", issues=[], sources={}, **checked)
        report = dict(date=str(day), rows=[row], excluded=[], pending=[], previous="2026-12-03",
                      rank_time="", captured="", warnings=[])
        md = hot.markdown(report, {"quotes": {}, "missing": {"603030": "交易日期未对齐"}})
        self.assertIn("| -10.06% |", md)
        self.assertIn("行情参考前收 3.48 元", md)
        self.assertIn("交易日期未对齐", md)
        for field, value in ((30, "20261203150000"), (30, "20261204145959"), (4, ""), (4, "0"),
                             (32, "10.06"), (3, "3.14"), (2, "603031")):
            with self.subTest(field=field, value=value):
                changed = list(quote)
                changed[field] = value
                self.assertEqual(hot.session_change(day, changed, "603030", 3.13), {})

    def test_matching_snapshots_and_outside_lower_bound(self):
        ranks = [(i, f"SZ{i:06}") for i in range(1, 101)]
        snapshot = {"top": ranks, "captured": "2026-12-04T15:32:30+08:00"}
        previous = "2026-12-04"
        positions = hot.comparable_ranks(snapshot, previous)
        def unavailable(*args):
            raise OSError("历史日榜断档")
        same = hot.rank_change(2, "SZ000052", previous, positions, unavailable)
        self.assertTrue(same["focus"])
        self.assertEqual(same["rank_basis"], "同期快照")
        entrant = hot.rank_change(51, "SH600001", previous, positions, unavailable)
        self.assertTrue(entrant["new"] and entrant["focus"])
        self.assertEqual(entrant["min_climb"], 50)
        self.assertNotIn("prior", entrant)
        self.assertIsNone(hot.comparable_ranks({**snapshot, "captured": "2026-12-04T16:30:00+08:00"}, previous))
        self.assertIsNone(hot.comparable_ranks({**snapshot, "top": ranks[1:]}, previous))
    def test_filter_entire_cohort_before_prioritizing_and_skip_late_notices(self):
        day = date(2026, 12, 7)
        symbols = [(1, "SH688001"), (2, "SZ300001"), (3, "BJ920001"), (4, "SZ000004"),
                   (5, "SZ000005"), (6, "SH600006"), (7, "SZ002007"), (8, "SZ000008")]
        def bars(url):
            symbol = next(s.lower() for _, s in symbols if s.lower() in url)
            code = symbol[2:]
            price = 30.01 if code.endswith("5") else 30
            name = "*ST甲" if code.endswith("4") else "样本" + code
            quote = ["", name, code] + [""] * 27 + ["20261207150000"]
            last = "2026-12-04" if code.endswith("8") else str(day)
            return {"data": {symbol: {"qt": {symbol: quote}, "day": [[last, 29, price]]}}}
        def fetch(url, body=None):
            if "getHisList" in url:
                return {"status": 0, "data": [{"calcTime": "2026-12-04",
                        "rank": 150 if body["srcSecurityCode"] == "SZ002007" else 5},
                        {"calcTime": "2026-12-06", "rank": 1}]}
            if "/ann?" in url:
                return {"data": {"list": [{"display_time": "2026-12-07 16:00:00", "title": "稍后披露"}]}}
            if "/slist/" in url:
                return {"data": {"diff": [{"f14": "家电", "f3": 2}]}}
            if "/stock?" in url:
                return {"status_code": 0, "data": {"stock_list": [{"code": "002007", "analyse": "热榜线索"}]}}
            return {"status_code": 0, "data": {"plate_list": [{"name": "家电", "order": 2, "rise_and_fall": 2}]}}
        report = hot.collect(day, symbols, "2026-12-07 15:30:00", fetch, bars, "2026-12-04", [],
                             "2026-12-07T15:30:10+08:00")
        self.assertEqual([r["code"] for r in report["rows"]], ["002007", "600006"])
        first = report["rows"][0]
        self.assertEqual((first["close"], first["climb"], first["focus"], first["new"]), (30, 143, True, True))
        self.assertEqual(report["rows"][1]["climb"], -1)
        self.assertEqual(len(report["excluded"]), 5)
        self.assertEqual([r["code"] for r in report["pending"]], ["000008"])
        self.assertEqual(first["heat"][0]["rank"], 2)
        self.assertEqual(first["notices"], [])

    def test_current_list_must_be_complete_and_after_close(self):
        day = date(2026, 12, 4)
        records = [{"sc": f"SZ{i:06}", "rk": i} for i in range(1, 101)]
        stamp = "2026-12-04 15:25:00"
        def fetch(url, body):
            return {"status": 0, "data": records if "AllCurrent" in url else {"calcTime": stamp}}
        self.assertEqual(len(hot.top_list(fetch, day)[0]), 100)
        stamp = "2026-12-04 14:45:00"
        with self.assertRaises(ValueError):
            hot.top_list(fetch, day)
        records.pop()
        with self.assertRaises(ValueError):
            hot.top_list(fetch, day)
