"""Explicit one-off delivery check with an anonymized count-only historical pool."""

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from .runner import database, INPUT
from .core import inputs, settings
from .outputs import export, deliver

from pypdf import PdfReader
from openpyxl import load_workbook


def main():
    db = database()
    cfg = settings(db.weekly_screening_config.find_one({"_id": "current"})["values"])
    week = "2026-12-20"
    data, issues = inputs(INPUT, date(2026, 12, 19))
    assert not issues and sum(len(g) for _, g in data.values()) == 1864
    run = dict(
        _id=week,
        smoke=True,
        partial=True,
        evaluated=0,
        researched=0,
        cost=0,
        missing=[],
        markets={},
        config=cfg,
        context=["历史输入验证，未调用模型。"],
        owner=cfg["owner"],
    )
    rows = []
    for m, (d, group) in data.items():
        run["markets"][m] = {"unique": len(group), "errors": len(d["failures"])}
        for row in group.values():
            rows.append(row | dict(errors=["历史池交付测试，未进行评分"]))
    with TemporaryDirectory() as tmp:
        p = Path(tmp)
        summary = export(p, run, rows, [], [])
        assert (
            "验收" in summary
            and len(load_workbook(p / "明细.xlsx", read_only=True).sheetnames) == 11
        )
        assert "验收" in PdfReader(p / "周报.pdf").pages[0].extract_text()

        if __import__("sys").argv[1:] != ["--send"]:
            print("本地验收报告", len(rows), len(summary))
            return

        class TestDB:
            weekly_screening_reports = db.weekly_screening_acceptance
            weekly_screening_runs = db.weekly_screening_acceptance_status
            weekly_screening_deliveries = db.weekly_screening_acceptance_messages

        TestDB.weekly_screening_reports.update_one(
            {"_id": week}, {"$set": dict(summary=summary)}, upsert=True
        )
        TestDB.weekly_screening_runs.update_one(
            {"_id": week}, {"$setOnInsert": dict(status="DELIVERING")}, upsert=True
        )
        if __import__("sys").argv[1:] != ["--send"]:
            print("验收报告生成成功", len(rows), len(summary))
            return
        deliver(TestDB, run, cfg, p)
        print(
            "验收",
            [
                (x["_id"].split(":")[-1], x["status"])
                for x in TestDB.weekly_screening_deliveries.find({"week": week})
            ],
        )


if __name__ == "__main__":
    main()
