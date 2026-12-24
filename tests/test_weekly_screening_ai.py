from datetime import date, datetime
from unittest.mock import Mock

import pytest

from weekly import runner
from weekly.core import (
    TZ,
    WEIGHTS,
    candidates,
    finalize,
    normalize,
    score,
    sessions,
    settings,
)
from weekly.research import Research, cost


def sample(n):
    return [
        dict(
            symbol="US.A" + str(i),
            market="US",
            match_count=1,
            verified=True,
            facts={"E1": dict(text="测试数据", date="2026-12-19", detail=True)},
            name="样本",
            errors=[],
            matches=[dict(rule_name="上游规则")],
            source="test",
            bar_date="2026-12-14",
        )
        for i in range(n)
    ]


def result():
    return dict(
        scores=dict.fromkeys(WEIGHTS, 85),
        risks=[],
        refs=["E1"],
        reason="示例",
        event="公告",
        risk="风险",
        invalid="待核",
        driver=True,
        driver_refs=["E1"],
        dimension_refs={k: ["E1"] for k in WEIGHTS},
    )


@pytest.mark.parametrize("n", [0, 1, 99, 100, 101, 1864, 5000])
def test_route(n):
    rows = sample(n)
    for i, s in enumerate(rows):
        s["market"] = ["A", "HK", "US"][i % 3]
        s["initial"] = score(result(), s["facts"])
    todo = candidates(rows, settings({}))
    assert len(todo) == (n if n <= 100 else 30)
    for s in todo:
        s["final"] = s["initial"]
    assert len(finalize(rows, settings({}))) == min(15, n)


@pytest.mark.parametrize("counts, expected", [
    ([], []), ([2, 2, 1], [2, 2, 1]), ([1, 4, 7, 4, 6, 2], [4, 7, 4, 6]),
])
def test_signal_pool(counts, expected):
    items = {i: dict(match_count=n) for i, n in enumerate(counts)}
    levels, selected = runner.signal_pool(items)
    assert levels == sorted(set(expected), reverse=True)
    assert [s["match_count"] for s in selected] == expected


def test_risk():
    v = result()
    v["risks"] = [
        dict(kind="监管", event_id="E1", points=20, refs=["E1"]),
        dict(kind="财报", event_id="E1", points=10, refs=["E1"]),
    ]
    assert score(v, ["E1"])["score"] == 65
    with pytest.raises(ValueError):
        score(v, ["E2"])
    v["risks"] = []
    rows = sample(3)
    for x in rows:
        x["final"] = score(v, ["E1"])
    rows[1]["match_count"] = 4
    rows[2]["verified"] = False
    assert finalize(rows, settings({})) == rows[:2] and rows[1]["rank"] == 1
    for x in rows:
        x["final"]["score"] = 74
    assert not finalize(rows, settings({}))


def test_holidays():
    assert sessions("A", date(2026, 12, 28))[-1] == date(2026, 12, 31)
    assert sessions("A", date(2027, 2, 8)) == []
    assert sessions("US", date(2026, 12, 21))[-1] == date(2026, 12, 24)


def test_pool():
    s = sample(1)[0] | dict(code="US.A", matches=[dict(rule_key="a", rule_name="规则")])
    d = dict(
        market="US",
        validation_sample=False,
        status="partial",
        total=100,
        processed=100,
        passed=1,
        stocks=[s],
        failures=[dict(code="US.Z")],
    )
    assert len(normalize(d, date(2026, 12, 14))) == 1
    for bad in [
        dict(validation_sample=True),
        dict(processed=99),
        dict(passed=2),
        dict(status="running"),
        dict(failures=[dict(code=str(i)) for i in range(6)]),
    ]:
        with pytest.raises(ValueError):
            normalize(d | bad, date(2026, 12, 14))
    with pytest.raises(ValueError):
        normalize(d, date(2026, 12, 7))


def test_cost():
    assert cost(settings({}), "flash", 1200, 180) == 3840
    assert cost(settings({}), "pro", 8000, 2000) == 126000
    with pytest.raises(ValueError):
        settings(dict(top=6))


def test_eight_roles(monkeypatch):
    r = Research.__new__(Research)
    r.week = "2026-12-20"
    calls = []

    def infer(model, role, rows, maximum):
        calls.append((model, len(rows[0]["opinions"])))
        return (
            {"items": [result() | {"symbol": "US.A0"}]}
            if len(calls) == 8
            else {"text": "[E1]模拟"}
        )

    monkeypatch.setattr(r, "call", infer)
    rows = sample(1)
    assert r.evaluate(rows, True)["US.A0"]["score"] == 85
    assert [i[1] for i in calls] == [0, 0, 2, 2, 4, 4, 6, 7]


def test_pipeline(monkeypatch, tmp_path):
    mock = pytest.importorskip("mongomock")
    db = mock.MongoClient().db
    rows = sample(3)
    cfg = settings(
        {"owner": "test", "base_url": "https://example.org", "enabled": True}
    )
    db.weekly_screening_config.insert_one({"_id": "current", "values": cfg})
    pool = {
        m: (
            dict(
                stocks=[s], run_id=m, passed=1, failures=[], status="completed", total=1
            ),
            {s["symbol"]: s},
        )
        for m, s in zip(["A", "HK", "US"], rows)
    }
    for m, (d, x) in pool.items():
        d["stocks"][0]["market"] = m
    monkeypatch.setattr(runner, "database", lambda: db)
    monkeypatch.setattr(runner, "inputs", lambda *a: (pool, {}))
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "available", lambda k: None)
    monkeypatch.setattr(runner.Sources, "collect", lambda _, s, deep: (s["facts"], []))

    def evaluate(self, stocks, deep):
        assert deep
        stocks[0]["steps"] = ["test"] * 7
        return {s["symbol"]: score(result(), s["facts"]) for s in stocks}

    monkeypatch.setattr(Research, "evaluate", evaluate)
    pub = Mock()
    monkeypatch.setattr(runner, "publish", pub)
    for d, h in [(19, 9), (19, 10), (20, 14), (20, 17), (20, 18)]:
        monkeypatch.setattr(runner, "now", lambda: datetime(2026, 12, d, h, tzinfo=TZ))
        runner.main()
    assert pub.call_count == 1
    assert (
        db.weekly_screening_stocks.count_documents({"selected": True, "frozen": True})
        == 3
    )
