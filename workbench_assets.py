"""离线工作台的月度数据、日期目录与个股检索索引。"""
from collections import defaultdict
from collections.abc import Mapping
from contextlib import contextmanager
from functools import lru_cache
import hashlib
import json
import os
import re


@contextmanager
def publish_lock(root):
    directory = root / "__pycache__"
    directory.mkdir(exist_ok=True)
    with (directory / "workbench.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield
        # 关闭文件时释放系统锁，进程中断也可继续同步。


class Snapshots(Mapping):
    def __init__(self, directory, incoming=None):
        self.paths = {p.stem: p for p in directory.glob("????-??-??.json")}
        self.incoming = incoming
        if incoming:
            self.paths[incoming["date"]] = directory / (incoming["date"] + ".json")
        self.read = lru_cache(maxsize=32)(self._read)

    def _read(self, day):
        path = self.paths[day]
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("date") != day or not isinstance(saved.get("stocks"), list):
            raise ValueError(f"历史快照格式异常: {path.name}")
        return saved

    def __getitem__(self, day):
        if self.incoming and day == self.incoming["date"]:
            return self.incoming
        return self.read(day)

    def __contains__(self, day):
        return day in self.paths

    def __iter__(self):
        return iter(self.paths)

    def __len__(self):
        return len(self.paths)


def compact(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def write_changed(path, text, write):
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        write(path, text)


def stamp(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def month_summary(days):
    counts = {}
    stocks = {}
    for day, snapshot in days.items():
        counts[day] = len(snapshot["stocks"])
        for stock in snapshot["stocks"]:
            names, hits = stocks.setdefault(stock["code"], [[], []])
            if stock["name"] not in names:
                names.append(stock["name"])
            number = int(day[-2:])
            if not hits or hits[-1] != number:
                hits.append(number)
    return {"counts": counts, "stocks": stocks}


def publish_month(folder, cache_path, month, dates, payload, rebuild, write):
    days = payload["days"]
    plans = {d: p for d, p in payload["plans"].items()
             if d.startswith(month) or p["target_date"].startswith(month)}
    heat = {d: h for d, h in payload["heat"].items() if d.startswith(month)}
    inputs = [1, {d: stamp(days.paths[d]) for d in dates}, digest(compact([plans, heat]))]
    if not rebuild and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            path = folder / f'{month}.{cached["summary"]["version"]}.js'
            if cached["inputs"] == inputs and cached["output"] == stamp(path):
                return cached["summary"]
        except (ValueError, KeyError, OSError):
            pass

    snapshots = {d: days[d] for d in dates}
    data = compact({"days": snapshots, "plans": plans, "heat": heat})
    summary = month_summary(snapshots)
    summary["version"] = digest(data)
    path = folder / f'{month}.{summary["version"]}.js'
    write_changed(path, f'window.receiveMarketAsset("{month}","{summary["version"]}",{data});\n', write)
    write_changed(cache_path, compact({"inputs": inputs, "output": stamp(path), "summary": summary}), write)
    return summary


def publish_assets(root, payload, rebuild, write):
    folder = root / "data" / "workbench"
    by_month = defaultdict(list)
    for day in sorted(payload["days"]):
        by_month[day[:7]].append(day)
    catalog = {key: payload[key] for key in ("latest_date", "review_files", "next_sessions")}
    catalog.update(counts={}, versions={}, latest_heat=max(payload["heat"], default=None))
    search = {}
    for month, dates in by_month.items():
        cache = root / "__pycache__" / "workbench" / (month + ".json")
        summary = publish_month(folder, cache, month, dates, payload, rebuild, write)
        catalog["counts"].update(summary["counts"])
        catalog["versions"][month] = summary["version"]
        search[month] = summary["stocks"]
    data = compact(search)
    version = digest(data)
    catalog["versions"]["stocks"] = version
    write_changed(folder / f"stocks.{version}.js", f'window.receiveMarketAsset("stocks","{version}",{data});\n', write)
    write_changed(folder / "catalog.js", "window.marketCatalog=" + compact(catalog) + ";\n", write)
    # 先完整写入新版资源，再原子切换目录。构建失败时旧目录仍能读取其全部月份。
    current = {f"{key}.{version}.js" for key, version in catalog["versions"].items()}
    for path in folder.glob("*.js"):
        if path.name not in current and re.fullmatch(r"(?:\d{4}-\d{2}|stocks)\.[a-f0-9]{20}\.js", path.name):
            path.unlink(missing_ok=True)
