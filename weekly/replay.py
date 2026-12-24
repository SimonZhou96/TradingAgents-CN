"""Offline capacity test with isolated fake scores. No Mongo writes or notifications."""

import resource
import time
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook
from pypdf import PdfReader

from .core import WEIGHTS, candidates, finalize, inputs, score, settings
from .outputs import export
from .runner import INPUT, signal_pool


def replay():
    begin = time.monotonic()
    d = date(2026, 12, 19)
    data, issues = inputs(INPUT, d)
    assert not issues
    cfg = settings({})
    assert sum(len(items) for _, items in data.values()) == 1864
    pools = {m: signal_pool(items)[1] for m, (_, items) in data.items()}
    assert {m: len(group) for m, group in pools.items()} == {"A": 29, "HK": 24, "US": 75}
    rows = [s for group in pools.values() for s in group]
    facts = {
        "E1": dict(
            date=str(d),
            text="验收用虚构资料，不代表真实观点。",
            url="https://example.org",
        )
    }
    for i, s in enumerate(rows):
        s.update(
            facts=facts,
            verified=True,
            errors=[],
            initial=score(
                dict(
                    scores=dict.fromkeys(WEIGHTS, 85 + i % 14),
                    risks=[],
                    refs=["E1"],
                    reason="模拟研究，仅用于验收。",
                    event="模拟催化",
                    risk="模拟风险",
                    invalid="虚构数据",
                    driver=True,
                ),
                facts,
            ),
        )
    deep = candidates(rows, cfg)
    for s in deep:
        s["final"] = s["initial"]
    picks = finalize(rows, cfg)
    assert len(deep) == 30 and len(picks) == 15
    with TemporaryDirectory() as tmp:
        p = Path(tmp)
        export(
            p,
            dict(
                _id="2026-12-20",
                partial=False,
                evaluated=len(rows),
                researched=len(deep),
                cost=0,
                missing=[],
                markets={
                    m: dict(unique=len(data[m][1]), eligible=len(group))
                    for m, group in pools.items()
                },
                config=cfg,
                context=[],
            ),
            rows,
            [],
            [],
        )
        wb = load_workbook(p / "明细.xlsx", read_only=True)
        assert (
            len(wb.sheetnames) == 11
            and sum(ws.max_row - 1 for ws in wb.worksheets[2:5]) == len(rows)
        )
        pdf = PdfReader(p / "周报.pdf")
        assert "每周" in pdf.pages[0].extract_text()
        print(
            "REPLAY PASS",
            len(rows),
            len(deep),
            len(picks),
            len(pdf.pages),
            len(wb.sheetnames),
            round(time.monotonic() - begin, 1),
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            flush=True,
        )


if __name__ == "__main__":
    replay()
