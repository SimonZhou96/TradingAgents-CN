"""Single-process weekly worker. One host lock covers dispatch, accounting and delivery."""

import fcntl
import hashlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time, timedelta
from pathlib import Path

import pymongo
import requests

from .core import (
    MARKETS,
    TZ,
    candidates,
    finalize,
    inputs,
    ranked,
    settings,
    week_start,
)
from .outputs import deliver, publish, review
from .research import Research, Stop, available
from .sources import Sources

ROOT = Path(os.getenv("WEEKLY_ROOT", "/data/weekly"))
INPUT = Path(os.getenv("SCREENING_INPUT", "/input"))


def database():
    def env(k):
        return os.environ["MONGODB_" + k]

    return pymongo.MongoClient(
        env("HOST"),
        int(env("PORT")),
        username=env("USERNAME"),
        password=env("PASSWORD"),
        authSource=env("AUTH_SOURCE"),
        serverSelectionTimeoutMS=8000,
        maxPoolSize=10,
    )[env("DATABASE")]


def key(db):
    return (
        db.llm_providers.find_one({"name": "deepseek", "is_active": True}) or {}
    ).get("api_key", "")


def now():
    return datetime.now(TZ)


def digest(x):
    return hashlib.sha256(
        json.dumps(x, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def pool(items, fn, limit, deadline):
    if not items:
        return
    with ThreadPoolExecutor(max_workers=limit) as work:
        it = iter(items)
        pending = set()

        def fill():
            while len(pending) < limit and now() < deadline:
                item = next(it, None)
                if item is None:
                    return
                pending.add(work.submit(fn, item))

        fill()
        while pending:
            finished = next(as_completed(pending))
            pending.remove(finished)
            finished.result()
            fill()


def process(db, run, rows, cfg, refresh, end):
    week = run["_id"]
    src = Sources(db, min(now(), end))
    model = Research(db, week, key(db), cfg, end)
    coll = db.weekly_screening_stocks

    def save(s):
        coll.replace_one({"_id": s["_id"]}, s, upsert=True)

    def collect(s, deep=False):
        facts, errors = src.collect(s, deep)
        if facts or not s.get("facts"):
            s.update(facts=facts, errors=errors)
        else:
            s["errors"] = errors + ["更新失败"]
        s["fetched"] = now().isoformat()
        s["blocked"] = not s["facts"] or "更新失败" in s["errors"]
        if deep:
            s["detail_checked"] = True
        save(s)

    def analyze(batch, deep=False):
        useful = [s for s in batch if not s.get("blocked") and s.get("facts")]
        if not useful:
            return
        stage = "final" if deep else "initial"
        try:
            result = model.evaluate(useful, deep)
        except (ValueError, KeyError, TypeError):
            result = {}
        for s in useful:
            if s["symbol"] not in result and len(useful) > 1:
                analyze([s])
                continue
            if s["symbol"] in result:
                s[stage] = result[s["symbol"]]
                if deep:
                    refs = s[stage].get("driver_refs") or []
                    s["verified"] = any(s["facts"][k].get("detail") for k in refs)
                    if not s["verified"]:
                        s["errors"].append("缺少可核验的下周催化正文")
            else:
                s["errors"].append("模型输出校验失败")
            save(s)

    def research(s):
        if not s.get("detail_checked"):
            collect(s, True)
        if not s.get("final"):
            analyze([s], True)
        if not s.get("final"):
            s["blocked"] = True
            save(s)

    def phase(name):
        db.weekly_screening_runs.update_one(
            {"_id": week}, {"$set": {"status": name, "updated": now()}}
        )

    phase("COLLECTING")

    def update(s):
        old = digest(s.get("facts"))
        collect(s, s.get("detail_checked", False))
        if old != digest(s["facts"]):
            s["changed"] = True
            for k in ["final", "initial", "steps", "verified"]:
                s.pop(k, None)
        if refresh:
            s["refreshed"] = True
        save(s)

    needed = [
        s for s in rows if not s.get("fetched") or (refresh and not s.get("refreshed"))
    ]
    pool(needed, update, 4, end)
    if now() >= end:
        raise Stop("采集阶段超时")
    if len(rows) > cfg["threshold"]:
        phase("PRELIMINARY")
        groups = []
        for m in MARKETS:
            group = [
                s
                for s in rows
                if s["market"] == m
                and not s.get("initial")
                and s.get("facts")
                and not s.get("blocked")
            ]
            for i in range(0, len(group), cfg["batch"]):
                groups.append(group[i : i + cfg["batch"]])
        pool(groups, analyze, cfg["concurrency"], end)
    phase("DEEP_RESEARCH")
    todo = candidates(rows, cfg)
    if refresh and len(rows) > cfg["threshold"]:
        for m in MARKETS:
            new = [
                x
                for x in ranked(rows, "initial", m, cfg)
                if x.get("changed") and x not in todo
            ]
            todo.extend(new[: cfg["extra"]])
    for s in rows:
        if s.get("final") and s not in todo:
            for k in ("final", "steps", "verified"):
                s.pop(k, None)
            save(s)
    pool([s for s in todo if not s.get("final")], research, 2, end)
    if now() >= end:
        raise Stop("本阶段时间截止")


def signal_pool(items):
    """One validated market at a time. Keep ties across the top three counts."""
    levels = sorted({s["match_count"] for s in items.values()}, reverse=True)[:3]
    return levels, [s for s in items.values() if s["match_count"] in levels]


def main():
    db = database()
    opt = (db.weekly_screening_config.find_one({"_id": "current"}) or {}).get(
        "values", {}
    )
    cfg = settings(opt)
    if "--init" in sys.argv:
        owners = db.analysis_reports.distinct("user_id")
        if len(owners) != 1 or not owners[0]:
            raise ValueError("报告归属不唯一")
        cfg.update(
            enabled=True,
            delivery=True,
            owner=str(owners[0]),
            base_url=os.environ["WEEKLY_URL"],
        )
        db.weekly_screening_config.update_one(
            {"_id": "current"}, {"$setOnInsert": {"values": cfg}}, upsert=True
        )
        print("配置就绪")
        return
    if "--check" in sys.argv:
        available(key(db))
        print("模型余额接口可用")
        return
    today = now().date()
    day = week_start(today) + timedelta(days=6)
    week = day.isoformat()
    if not cfg["enabled"]:
        return
    if today.weekday() < 5:
        for r in db.weekly_screening_runs.find(
            {"published": True, "status": "DELIVERING", "owner": cfg["owner"]}
        ):
            deliver(db, r, cfg, ROOT / r["_id"])
        return

    def at(d, h, minute=0):
        return datetime.combine(day - timedelta(days=d), time(h, minute), TZ)

    if now() < at(1, 8):
        return
    prev = (day - timedelta(days=7)).isoformat()
    runs = db.weekly_screening_runs
    old = runs.find_one({"_id": week})
    for pending in runs.find(
        {
            "published": True,
            "status": "DELIVERING",
            "owner": cfg["owner"],
            "_id": {"$lt": week},
        }
    ):
        deliver(db, pending, cfg, ROOT / pending["_id"])
    if old and old.get("published"):
        if old["status"] in ("COMPLETED", "PARTIAL", "DELIVERY_UNCERTAIN"):
            return
        deliver(db, old, cfg, ROOT / week)
        return
    if not old or not old.get("markets") or now() < at(0, 16, 30):
        try:
            data, issues = inputs(INPUT, today)
        except BlockingIOError:
            return
        if len(data) < 3 and now() < at(1, 12):
            return
    else:
        data, issues = {}, {}
    if not old and not data and now() < at(1, 12):
        return
    if old:
        cfg = old["config"] | {
            "delivery": cfg["delivery"],
            "limit": min(cfg["limit"], old["config"]["limit"]),
        }
    if not cfg["owner"] or not cfg["base_url"].startswith("https://"):
        raise ValueError("缺少报告归属或地址")
    path = ROOT / week
    path.mkdir(parents=True, exist_ok=True)
    run = old or dict(
        _id=week, owner=cfg["owner"], config=cfg, created=now(), markets={}, version=0
    )
    if not old:
        run["status"] = "VALIDATING"
        runs.insert_one(run)
        db.weekly_screening_cache.create_index("expires", expireAfterSeconds=0)
        db.weekly_screening_calls.create_index("expires", expireAfterSeconds=0)
        db.weekly_screening_stocks.create_index(
            [("week", 1), ("market", 1), ("rank", 1)]
        )
    coll = db.weekly_screening_stocks
    for m, (d, items) in data.items():
        levels, eligible = signal_pool(items)
        token = digest([levels, d["stocks"]])
        meta = dict(
            run_id=d["run_id"],
            passed=d["passed"],
            errors=len(d["failures"]),
            status=d["status"],
            hash=token,
            total=d["total"],
            unique=len(items),
            signal_levels=levels,
            eligible=len(eligible),
        )
        if run["markets"].get(m) == meta:
            continue
        (path / (m + "-" + token + ".json")).write_text(
            json.dumps(d, ensure_ascii=False)
        )
        for row in eligible:
            ident = week + ":" + row["symbol"]
            # Changed identity or signal metadata invalidates previous opinions.
            if coll.find_one({"_id": ident, "input_hash": {"$ne": token}}, {"_id": 1}):
                coll.replace_one({"_id": ident}, dict(row, week=week, input_hash=token))
                continue
            coll.update_one(
                {"_id": ident},
                {
                    "$set": dict(row, week=week, input_hash=token),
                    "$unset": {"frozen": "", "blocked": "", "refreshed": ""},
                },
                upsert=True,
            )
        run["markets"][m] = meta
        run.pop("retry_after", None)
        run["version"] += 1
        run.pop("prepared", None)
        run.pop("refreshed", None)
    query = {
        "week": week,
        "$or": [dict(market=m, input_hash=v["hash"]) for m, v in run["markets"].items()]
        or [{"_id": "missing"}],
    }
    rows = list(coll.find(query).sort("_id", 1))
    # Preserve the direct-research shortcut only for originally small pools.
    if sum(m["unique"] for m in run["markets"].values()) > cfg["threshold"]:
        cfg = cfg | {"threshold": 0}
    if run.get("status") == "REPORTING":
        for s in rows:
            if not s.get("refreshed"):
                s["blocked"] = True
    run.update(
        total=len(rows),
        issues=issues or run.get("issues", {}),
        missing=[m for m in MARKETS if m not in run["markets"]],
    )
    refresh = now() >= at(0, 14)
    if run.get("prepared") and not refresh:
        return
    if run.get("refreshed") and now() < at(0, 16, 30):
        return
    if (
        run.get("retry_after")
        and now().timestamp() < run["retry_after"]
        and now() < at(0, 16, 30)
    ):
        return

    def checkpoint():
        run["updated"] = now()
        runs.replace_one({"_id": week}, run)

    checkpoint()
    if not run.get("review_done") and now() < at(0, 14):
        review(db, prev, cfg, at(0, 13))
        run["review_done"] = True
        checkpoint()
    if run["missing"] and cfg["delivery"]:
        from .outputs import notify

        notify(
            db,
            week,
            "股票池缺失",
            "、".join(run["missing"]) + " 暂无有效文件，等待补跑。",
        )
    if not rows and run["missing"]:
        run["error"] = "本周无有效输入，请检查上游筛选任务"
    if rows and now() < at(0, 16, 30):
        try:
            available(key(db))
            run.pop("error", None)
            process(
                db, run, rows, cfg, refresh, at(0, 16, 30) if refresh else at(0, 13, 50)
            )
            run["status"] = "WEEKEND_REFRESH" if not refresh else "RANKING"
            run["refreshed" if refresh else "prepared"] = True
            run.pop("retry_after", None)
        except (Stop, requests.RequestException, ValueError) as exc:
            run.update(
                error=str(exc) if isinstance(exc, Stop) else type(exc).__name__,
                status="PARTIAL",
                retry_after=now().timestamp() + 3600,
            )
            print("阶段中止", run["error"], flush=True)
        checkpoint()
    if run.get("error") and now() < at(0, 16, 30) and cfg["delivery"]:
        from .outputs import notify

        notify(
            db,
            week,
            "分析暂停",
            run["error"] + "。系统将自动检查恢复情况，周日交付时列出缺口。",
        )
    if now() < at(0, 16, 30):
        return
    if not run.get("review_done"):
        run["review_note"] = "上周复盘待补"
    for s in rows:
        if not s.get("refreshed") or not (s.get("final") or s.get("initial")):
            s["blocked"] = True
    picks = finalize(rows, cfg)
    run.update(
        status="REPORTING",
        frozen=at(0, 16, 30),
        selected=len(picks),
        evaluated=sum(bool(s.get("initial")) for s in rows),
        researched=sum(bool(s.get("final")) for s in rows),
    )
    if not rows and run.get("missing"):
        run["error"] = "本周股票池缺失"
    expected = (
        len(rows) if len(rows) <= cfg["threshold"] else len(candidates(rows, cfg))
    )
    run["partial"] = bool(
        not rows
        or any(s.get("blocked") for s in rows)
        or run.get("error")
        or run["missing"]
        or not run.get("refreshed")
        or run["researched"] < expected
        or (len(rows) > cfg["threshold"] and run["evaluated"] < len(rows))
        or any(x["errors"] for x in run["markets"].values())
    )
    checkpoint()
    for s in rows:
        coll.update_one(
            {"_id": s["_id"]},
            {
                "$set": {
                    "frozen": True,
                    **{
                        k: s.get(k)
                        for k in ("rank", "selected", "initial_rank", "blocked")
                    },
                }
            },
        )
    run["notice"] = "AI研究异常。" + str(run.get("error", "")) if run["partial"] else ""
    publish(db, run, rows, cfg, path)
    run.update(published=True, status="DELIVERING")
    checkpoint()
    if now() >= at(0, 17, 30):
        deliver(db, run, cfg, path)


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main()
