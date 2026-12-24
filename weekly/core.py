"""Weekly research rules. Prices and accounting calculations stay outside the LLM."""

import fcntl
import json
import re
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
MARKETS = {"A": "A股", "HK": "港股", "US": "美股"}
DEFAULT = dict(
    threshold=100,
    deep=10,
    top=5,
    extra=2,
    minimum=75,
    coverage=70,
    limit=50,
    batch=10,
    concurrency=3,
    cost_bps=0,
    enabled=False,
    delivery=False,
    owner="",
    base_url="",
    prices={"flash": [2, 8], "pro": [9, 27]},
)
WEIGHTS = dict(
    zip(["催化", "行业", "盈利", "资金", "基本面", "情绪"], [30, 20, 15, 15, 10, 10])
)
RISKS = {
    "监管": (15, 30),
    "下修": (10, 25),
    "财报": (5, 15),
    "估值": (5, 10),
    "否决": (0, 0),
}


def settings(custom):
    if set(custom) - set(DEFAULT):
        raise ValueError("配置项未知")
    cfg = DEFAULT | custom
    for k, high in dict(
        threshold=5000,
        deep=100,
        top=5,
        extra=10,
        minimum=100,
        coverage=100,
        limit=10000,
        batch=10,
        concurrency=4,
        cost_bps=500,
    ).items():
        if (
            type(cfg[k]) != int
            or not (0 if k in ("extra", "cost_bps") else 1) <= cfg[k] <= high
        ):
            raise ValueError(k)
    if cfg["coverage"] < 70 or cfg["minimum"] < 50:
        raise ValueError("关键资料覆盖率至少70%，最低分至少50")
    if cfg["top"] > cfg["deep"]:
        raise ValueError("深研数量小于榜单数量")
    for k in ("enabled", "delivery"):
        if type(cfg[k]) != bool:
            raise ValueError(k)
    for k in ("flash", "pro"):
        price = cfg["prices"][k]
        if (
            price[0] < DEFAULT["prices"][k][0]
            or price[1] < DEFAULT["prices"][k][1]
            or len(price) != 2
            or not all(type(x) in (int, float) and 0 < x <= 1000 for x in price)
        ):
            raise ValueError("单价")
    return cfg


@lru_cache(maxsize=128)
def sessions(market, monday):
    import exchange_calendars as xc

    cal = xc.get_calendar(dict(A="XSHG", HK="XHKG", US="XNYS")[market])
    # SSE 2026-12-23, 上证函〔2026〕4229号. Calendar package currently stops in 2026.
    closed = {
        "0101",
        "0205",
        "0208",
        "0209",
        "0210",
        "0211",
        "0212",
        "0405",
        "0503",
        "0504",
        "0505",
        "0609",
        "0915",
        "1001",
        "1004",
        "1005",
        "1006",
        "1007",
    }
    days = [monday + timedelta(days=i) for i in range(5)]
    return [
        d
        for d in days
        if (
            d.weekday() < 5 and d.strftime("%m%d") not in closed
            if market == "A" and d.year == 2027
            else cal.is_session(str(d))
        )
    ]


def week_start(day):
    return day - timedelta(days=day.weekday())


def symbol(raw, market):
    prefix, code = raw.strip().upper().split(".", 1)
    if market == "A" and prefix in ("SH", "SZ") and re.fullmatch("[0-9]{6}", code):
        return prefix + "." + code
    if market == "HK" and prefix == "HK" and re.fullmatch("[0-9]{1,5}", code):
        return "HK." + code.zfill(5)
    if (
        market == "US"
        and prefix == "US"
        and re.fullmatch("[A-Z][A-Z0-9.-]{0,15}", code)
    ):
        return "US." + code
    raise ValueError("市场或代码异常")


def normalize(d, target):
    m = d["market"]
    if (
        m not in MARKETS
        or d.get("validation_sample", True)
        or d["status"]
        not in ("completed", "partial", "notification_failed", "delivery_failed")
    ):
        raise ValueError("市场、样本或状态不合格")
    if (
        d["processed"] != d["total"]
        or d["passed"] != len(d["stocks"])
        or not 0 <= d["passed"] <= d["total"]
    ):
        raise ValueError("数量不符")
    errors = {x.get("code") for x in d["failures"] if x.get("stage") != "delivery"}
    if None in errors or len(errors) > d["total"] * 0.05:
        raise ValueError("异常比例过高")
    rows = {}
    for s in d["stocks"]:
        if date.fromisoformat(s["bar_date"]) != target:
            raise ValueError("周线过期")
        code = symbol(s["code"], m)
        if (
            s["match_count"] != len({x["rule_key"] for x in s["matches"]})
            or not s["match_count"]
        ):
            raise ValueError("规则数不符")
        if (
            not isinstance(s["name"], str)
            or not isinstance(s["source"], str)
            or any(not isinstance(x["rule_name"], str) for x in s["matches"])
        ):
            raise ValueError("名称或来源异常")
        row = dict(s, market=m, symbol=code)
        if code in rows and rows[code] != row:
            raise ValueError("重复代码内容冲突")
        rows[code] = row
    return rows


def inputs(folder, day):
    start = week_start(day)
    targets = {}
    for m in MARKETS:
        t = start
        for _ in range(5):
            if sessions(m, t):
                break
            t -= timedelta(days=7)
        targets[m] = t
    accepted = {}
    issues = {}
    with (folder / "weekly-screening.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        for f in sorted(
            folder.glob("*-weekly-*.json"),
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        ):
            m = f.name.split("-")[0]
            when = datetime.fromtimestamp(f.stat().st_mtime, TZ)
            if (
                m not in MARKETS
                or m in accepted
                or not start + timedelta(days=5) <= when.date() <= day
            ):
                continue
            try:
                d = json.loads(f.read_text())
                if (
                    d["market"] != m
                    or f.stem != m + "-weekly-" + d["run_id"]
                    or d.get("validation_sample")
                ):
                    continue
                rows = normalize(d, targets[m])
                accepted[m] = (d, rows)
            except (KeyError, TypeError, ValueError, AttributeError):
                issues[m] = "存在不合格文件"
    return accepted, issues


def score(result, ids):
    dims = result["scores"]
    if set(dims) != set(WEIGHTS):
        raise ValueError("维度错误")

    def valid(x):
        return (
            isinstance(x, list)
            and bool(x)
            and all(isinstance(i, str) and i in ids for i in x)
        )

    if not valid(result["refs"]) or not all(
        isinstance(result[k], str) and result[k].strip()
        for k in ("reason", "risk", "event", "invalid")
    ):
        raise ValueError("缺少依据")
    covered = 0
    raw = 0
    for k, w in WEIGHTS.items():
        v = dims[k]
        if v is None:
            raw += 50 * w
        else:
            if type(v) != int or not 0 <= v <= 100:
                raise ValueError("分数错误")
            raw += v * w
            covered += w
    penalties = {}
    for risk in result["risks"]:
        lo, hi = RISKS[risk["kind"]]
        if (
            not valid(risk["refs"])
            or not lo <= risk["points"] <= hi
            or risk["event_id"] not in risk["refs"]
        ):
            raise ValueError("风险错误")
        key = risk["event_id"]
        penalties[key] = max(penalties.get(key, 0), risk["points"])
    deduction = sum(penalties.values())
    return dict(
        result,
        coverage=covered,
        raw=raw / 100,
        penalty=deduction,
        missing=(100 - covered) * 0.2,
        score=round(max(0, raw / 100 - deduction - (100 - covered) * 0.2), 2),
        veto=any(x["kind"] == "否决" for x in result["risks"]),
    )


def ranked(rows, stage, market, cfg):
    ok = []
    for s in rows:
        if s["market"] != market or not s.get(stage) or s.get("blocked"):
            continue
        v = s[stage]
        if v["veto"] or v["coverage"] < cfg["coverage"]:
            continue
        if stage == "final" and (
            v["score"] < cfg["minimum"] or not v.get("driver") or not s.get("verified")
        ):
            continue
        ok.append(s)
    return sorted(
        ok,
        key=lambda x: (
            -x[stage]["score"],
            -x["match_count"],
            -x[stage]["coverage"],
            x["symbol"],
        ),
    )


def candidates(rows, cfg):
    if len(rows) <= cfg["threshold"]:
        return list(rows)
    return [s for m in MARKETS for s in ranked(rows, "initial", m, cfg)[: cfg["deep"]]]


def finalize(rows, cfg):
    for s in rows:
        for k in ["rank", "initial_rank", "selected"]:
            s.pop(k, None)
    for m in MARKETS:
        for i, s in enumerate(ranked(rows, "initial", m, cfg), 1):
            s["initial_rank"] = i
        for i, s in enumerate(ranked(rows, "final", m, cfg), 1):
            s["rank"] = i
            s["selected"] = i <= cfg["top"]
    return [s for s in rows if s.get("selected")]
