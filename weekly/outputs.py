import json
import os
import statistics
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from html import escape

import requests

from .core import MARKETS, TZ, WEIGHTS, sessions
from .sources import Sources


def review(db, week, cfg, end):
    prev = db.weekly_screening_runs.find_one({"_id": week, "published": True})
    if not prev:
        return
    src = Sources(db, datetime.now(TZ))
    mon = date.fromisoformat(week) + timedelta(days=1)
    for m, idx in dict(A="CSI300", HK="HSI", US="SPY").items():
        days = sessions(m, mon)
        if not days:
            continue

        def ret(sym):
            try:
                if datetime.now(TZ) >= end:
                    return {}
                bars = src.prices(sym, m, mon)
                a, b = float(bars[str(days[0])][0]), float(bars[str(days[-1])][1])
                if a > 0 and b > 0:
                    return dict(
                        open=a,
                        close=b,
                        pct=round((b / a - 1) * 100, 5),
                        net=round((b / a - 1) * 100 - 2 * cfg["cost_bps"] / 100, 5),
                    )
            except Exception:
                pass
            return {}

        c = db.weekly_screening_stocks
        rows = list(
            c.find(
                dict(week=week, market=m, frozen=True),
                {
                    "symbol": 1,
                    "review": 1,
                    "selected": 1,
                    "initial": 1,
                    "final": 1,
                    "match_count": 1,
                },
            )
        )

        def fetch(s):
            if not s.get("review"):
                s["review"] = ret(s["symbol"])
                if s["review"]:
                    c.update_one({"_id": s["_id"]}, {"$set": {"review": s["review"]}})

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(fetch, rows))

        def stats(group):
            values = [x["review"]["pct"] for x in group if x.get("review")]
            return dict(
                total=len(group),
                valid=len(values),
                mean=round(statistics.mean(values), 4) if values else None,
                win=round(sum(x > 0 for x in values) * 100 / len(values), 1)
                if values
                else None,
            )

        groups = {
            "原始池": rows,
            "深研": [s for s in rows if s.get("final")],
            "精选": [s for s in rows if s.get("selected")],
            "风险否决": [
                s
                for s in rows
                if (s.get("final") or s.get("initial") or {}).get("veto")
            ],
        }
        for s in rows:
            v = s.get("final") or s.get("initial")
            if v:
                groups.setdefault(
                    ("深研" if s.get("final") else "初评")
                    + str(int(v["score"] // 10) * 10)
                    + "分段",
                    [],
                ).append(s)
                groups.setdefault(
                    "事件 " + str(v.get("category", "未分类")), []
                ).append(s)
            groups.setdefault("规则命中" + str(s["match_count"]), []).append(s)
        metrics = {k: stats(g) for k, g in groups.items()}
        bench = ret(idx)
        for x in metrics.values():
            if x["mean"] is not None:
                x["net"] = x["mean"] - 2 * cfg["cost_bps"] / 100
                for label, y in [
                    ("vs_pool", metrics["原始池"]["mean"]),
                    ("vs_index", bench.get("pct")),
                ]:
                    if y is not None:
                        x[label] = round(x["mean"] - y, 4)
        item = dict(
            _id=week + m,
            week=week,
            market=m,
            owner=cfg["owner"],
            start=str(days[0]),
            end=str(days[-1]),
            benchmark=idx,
            benchmark_pct=bench.get("pct"),
            groups=metrics,
        )
        db.weekly_screening_reviews.replace_one({"_id": item["_id"]}, item, upsert=True)


def ordered(rows):
    return sorted(
        rows,
        key=lambda s: (
            s["market"],
            s.get("rank") or 9999,
            s.get("initial_rank") or 99999,
            s["symbol"],
        ),
    )


def detail(s):
    v = s["final"]
    parts = [
        s["name"] + " · " + s["symbol"] + " ｜ " + str(v["score"]) + " 分",
        v["reason"],
        "事件与时点 · " + v["event"],
        "风险 · " + v["risk"],
        "失效条件 · " + v["invalid"],
        "技术入池 · "
        + "、".join(x["rule_name"] for x in s["matches"])
        + " （"
        + s["bar_date"]
        + "）",
        "  ·  ".join(
            k + " " + str(n if n is not None else "缺失")
            for k, n in v["scores"].items()
        ),
        "依据 · "
        + " / ".join(
            i + " " + s["facts"][i]["date"] + " " + s["facts"][i]["text"][:70]
            for i in v["refs"][:3]
        ),
    ]
    return parts


def export(path, run, rows, reviews, usage):
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from weasyprint import HTML

    book = Workbook()
    book.remove(book.active)
    rows = ordered(rows)
    picks = [s for s in rows if s.get("selected")]
    summary = [
        "每周 AI 股票研究 ｜ "
        + run["_id"]
        + (" · 部分完成" if run["partial"] else " · 正式版"),
        f"候选 {len(rows)} 只，初评 {run['evaluated']} 只，深研 {run['researched']} 只，入选 {len(picks)} 只。预留及已用费用 {run['cost']:.3f} 元。",
        "下周各市场按当地交易日观察。资料截至周日北京时间 16:30，各股票实际采集时间见明细。",
    ]
    if run.get("smoke"):
        summary[0] = "【系统验收 · 历史技术池】" + run["_id"]
        summary[2] = "仅验证飞书附件与历史文件读取，未运行 AI 研究。请忽略测试榜单。"
    if run.get("error"):
        summary.append(run["error"])
    if run.get("partial"):
        summary.append(
            "本期数据有缺口，请先核对各市场覆盖范围。未完成分析的股票没有参与最终评选。"
        )
    if run.get("issues"):
        summary.append("输入检查 " + str(run["issues"]))
    if run["missing"]:
        summary.append("缺少市场 " + "、".join(run["missing"]))
    if run.get("review_note"):
        summary.append(run["review_note"])

    def tab(title, header, values):
        ws = book.create_sheet(title)
        ws.freeze_panes = "C2"
        ws.sheet_view.showGridLines = False
        for i, line in enumerate([header] + list(values), 1):
            for j, v in enumerate(line, 1):
                if type(v) in (list, dict):
                    v = json.dumps(v, ensure_ascii=False)
                if isinstance(v, str):
                    v = ILLEGAL_CHARACTERS_RE.sub("", v)[:30000]
                cell = ws.cell(i, j, v)
                if isinstance(v, str):
                    cell.data_type = "s"
                if i == 1:
                    cell.font = Font(color="FFFFFF", bold=True)
                    cell.fill = PatternFill("solid", fgColor="14344A")
                    ws.column_dimensions[get_column_letter(j)].width = (
                        38
                        if v
                        in [
                            "核心依据",
                            "风险",
                            "失效",
                            "事件",
                            "资料",
                            "异常原因",
                            "说明",
                            "来源",
                            "技术规则",
                        ]
                        else 17
                    )
                elif (
                    isinstance(v, str)
                    and v.startswith("https://")
                    and len(v) < 1900
                    and " " not in v
                ):
                    cell.hyperlink = v
                    cell.style = "Hyperlink"
                elif v in ("风险否决", "资料不足", "待核实", "处理失败"):
                    cell.fill = PatternFill("solid", fgColor="FFDECD")
                cell.alignment = Alignment(wrap_text=True, vertical="center")
            ws.row_dimensions[i].height = 26 if i == 1 else 49
        ws.auto_filter.ref = ws.dimensions

    tab(
        "01_本周概览",
        ["指标", "说明"],
        [["周报", s] for s in summary]
        + [[m, str(x)] for m, x in run["markets"].items()],
    )

    def state(s):
        v = s.get("final") or s.get("initial")
        if not v:
            return "处理失败" if s.get("facts") else "资料不足"
        if s.get("blocked"):
            return "待核实"
        if v["veto"]:
            return "风险否决"
        if v["coverage"] < run["config"]["coverage"]:
            return "资料不足"
        if s.get("selected"):
            return "入选"
        if s.get("final") and not s.get("verified"):
            return "驱动未核实"
        return "深研未入选" if s.get("final") else "仅初评"

    head = [
        "代码",
        "名称",
        "状态",
        "初评分",
        "初评名次",
        "深研分",
        "名次",
        "技术命中",
        "技术规则",
        "周线日期",
        "行业归属",
        "周线来源",
        *WEIGHTS,
        "风险扣分",
        "缺失扣分",
        "覆盖率%",
        "核心依据",
        "事件",
        "风险",
        "失效",
        "采集时间",
        "资料",
        "异常原因",
        "详情链接",
        "下一周开盘",
        "下一周收盘",
        "收益%",
        "超额%",
    ]

    def line(s):
        v = s.get("final") or s.get("initial") or {}
        return [
            s["symbol"],
            s["name"],
            state(s),
            (s.get("initial") or {}).get("score"),
            s.get("initial_rank"),
            (s.get("final") or {}).get("score"),
            s.get("rank"),
            s["match_count"],
            "、".join(x["rule_name"] for x in s["matches"]),
            s["bar_date"],
            s.get("industry", "待核实"),
            s["source"],
            *[v.get("scores", {}).get(k) for k in WEIGHTS],
            v.get("penalty"),
            v.get("missing"),
            v.get("coverage"),
            *[v.get(k) for k in ("reason", "event", "risk", "invalid")],
            s.get("fetched"),
            "\n".join(
                k + " " + f["date"] + " " + f["url"]
                for k, f in s.get("facts", {}).items()
            ),
            "、".join(s.get("errors", [])),
            s.get("link"),
            None,
            None,
            None,
            None,
        ]

    tab("02_最终精选", head, map(line, picks))
    pages = []

    def page(label, items):
        pages.append(
            "<section><small>TradingAgents-CN　 /　 "
            + run["_id"]
            + "</small><h1>"
            + escape(label)
            + "</h1>"
            + "".join("<p>" + escape(str(x)) + "</p>" for x in items)
            + "</section>"
        )

    page(
        "下周股票研究",
        summary
        + [
            f"{MARKETS[m]}　技术筛选 {run['markets'].get(m, {}).get('unique', '缺失')} 只"
            + (f" → 突破信号数前三档 {run['markets'][m]['eligible']} 只"
               if "eligible" in run["markets"].get(m, {}) else "")
            for m in MARKETS
        ]
        + ["仅供研究。评分用于横向比较，无法直接推算上涨概率。"],
    )
    page(
        "结论与市场环境",
        [
            *run.get("context", []),
            "观察窗口为下一个本地交易周。若市场无交易日则暂停该市场复盘。",
            "资料不足或主要驱动无法核实时，名额保留为空。",
        ],
    )
    for i, (m, name) in enumerate(MARKETS.items(), 3):
        tab(
            "0" + str(i) + "_" + name + "全量",
            head,
            (line(s) for s in rows if s["market"] == m),
        )
        lines = [
            f"第{s['rank']}名　{s['symbol']} {s['name']}　{s['final']['score']}分\n{s['final']['reason'][:90]}"
            for s in picks
            if s["market"] == m
        ]
        if not lines:
            lines = [
                "本期无入选股票。"
                + (
                    run.get("error")
                    or (
                        "文件缺失"
                        if m in run["missing"]
                        else "未满足入选条件或缺少有效证据"
                    )
                )
            ]
        summary.append(
            name + "\n" + "\n".join(x.replace("\n", "　")[:98] for x in lines)
        )
        page(name + "候选", lines)
    tab("06_深研候选", head, (line(s) for s in rows if s.get("final")))
    tab(
        "07_风险淘汰",
        head,
        (
            line(s)
            for s in rows
            if state(s) == "风险否决"
            or (s.get("final") or s.get("initial") or {}).get("risks")
        ),
    )
    tab(
        "08_事件日历",
        ["代码", "事件", "风险", "来源"],
        (
            [
                s["symbol"],
                s["final"]["event"],
                s["final"]["risk"],
                s["facts"][s["final"]["refs"][0]]["url"],
            ]
            for s in rows
            if s.get("final")
        ),
    )
    review_lines = []
    review_rows = []
    for item in reviews:
        for k, x in item["groups"].items():
            review_rows.append(
                [
                    item["market"],
                    k,
                    x["valid"],
                    x["total"],
                    x["mean"],
                    x["win"],
                    x.get("net"),
                    x.get("vs_pool"),
                    x.get("vs_index"),
                    item["benchmark"],
                    item["benchmark_pct"],
                ]
            )
        v = item["groups"]["精选"]
        review_lines.append(
            f"{item['market']} 精选 {v['valid']}/{v['total']} 有行情，收益 {v['mean']}%，相对原始池 {v.get('vs_pool')} 个百分点，基准 {item['benchmark_pct']}%".replace(
                "None%", "待核"
            ).replace("None 个百分点", "待核")
        )
    summary.append(
        "主要风险　"
        + " / ".join(s["symbol"] + " " + s["final"]["risk"][:40] for s in picks[:3])
        if picks
        else "本期没有满足全部条件的入选股票。"
    )
    summary.extend(review_lines or ["上周暂无可用冻结榜单或行情。"])
    tab(
        "09_上周复盘",
        [
            "市场",
            "组合",
            "有效数",
            "总数",
            "收益%",
            "胜率%",
            "扣费后%",
            "相对原池",
            "相对基准",
            "基准",
            "基准%",
        ],
        review_rows,
    )
    tab(
        "10_数据异常",
        head,
        (
            line(s)
            for s in rows
            if s.get("errors") or state(s) in ["资料不足", "待核实", "处理失败"]
        ),
    )
    tab(
        "11_费用统计",
        ["模型", "角色", "状态", "次数", "输入Token", "输出Token", "费用含预留（元）"],
        usage,
    )
    for s in picks:
        page(
            MARKETS[s["market"]] + " · 第" + str(s["rank"]) + "名",
            [x[:310] for x in detail(s)],
        )
    page(
        "主要风险",
        [s["symbol"] + "　" + s["final"]["risk"][:75] for s in picks]
        or ["本周未产生符合要求的候选。"],
    )
    page("上周复盘", review_lines or ["尚无可复盘数据。"])
    page(
        "方法与资料",
        [
            "六项权重　" + str(WEIGHTS),
            "技术规则数量只在综合分相同时用于排序。",
            "缺失项计50分，按缺失权重扣分。未核实的市场数据见明细表。",
            "复盘采用次周首日开盘至末日收盘，等权本币口径。缺价样本单列，未计入均值。",
            "公告来源及逐股引用见报告中心。",
            *summary[1:3],
        ],
    )
    book.save(path / "明细.xlsx")
    css = """@page {size:A4;margin:20mm;@bottom-right{content:counter(page) " / " counter(pages);color:#526575}}
    body{font:12pt 'WenQuanYi Zen Hei',sans-serif;color:#14344a;line-height:1.6}
    section{break-before:page} small{color:#00746b} h1{font-size:22pt;border-bottom:2px solid #00867a;padding-bottom:10pt}
    p{white-space:pre-wrap;overflow-wrap:anywhere;margin:10pt 0}p:first-of-type{font-weight:bold;color:#006962}"""
    HTML(
        string='<meta charset="utf-8"><style>' + css + "</style>" + "".join(pages)
    ).write_pdf(path / "周报.pdf")
    return "\n\n".join(summary)


def publish(db, run, rows, cfg, path):
    week = run["_id"]
    usage = []
    for x in db.weekly_screening_calls.aggregate(
        [
            {"$match": {"week": week}},
            {
                "$group": {
                    "_id": ["$model", "$role", "$status"],
                    "n": {"$sum": 1},
                    "p": {"$sum": "$usage.prompt_tokens"},
                    "o": {"$sum": "$usage.completion_tokens"},
                    "amount": {"$sum": "$amount"},
                }
            },
        ]
    ):
        usage.append([*x["_id"], x["n"], x["p"], x["o"], x["amount"] / 1e6])
    run["cost"] = (db.weekly_screening_costs.find_one({"_id": week}) or {}).get(
        "spent", 0
    ) / 1e6
    run["context"] = []
    for m in MARKETS:
        group = [s for s in rows if s["market"] == m]
        run["context"].append(
            f"{MARKETS[m]}　{len(group)} 只，取得公开资料 {sum(bool(s.get('facts')) for s in group)} 只，深研 {sum(bool(s.get('final')) for s in group)} 只。"
        )
    for s in rows:
        if not s.get("final") or s.get("blocked"):
            continue
        v = s["final"]
        aid = "weekly_" + week + "_" + s["symbol"]
        link = cfg["base_url"] + "/reports/view/" + aid
        s["link"] = link
        db.weekly_screening_stocks.update_one(
            {"_id": s["_id"]}, {"$set": dict(link=link)}
        )
        parts = detail(s)
        facts = "\n\n".join(
            f"[{i}] {f['date']} {f['text']} [原文]({f['url']})"
            for i, f in s["facts"].items()
        )
        a = s["steps"]
        modules = dict(
            market_report=parts[5],
            fundamentals_report=a[0] + "\n\n" + facts,
            news_report=a[1],
            bull_report=a[2] + "\n\n" + a[4],
            bear_report=a[3] + "\n\n" + a[5],
            risk_assessment=a[6],
            research_team_decision=parts[1],
            risk_management_decision=parts[3] + "\n\n" + parts[4],
            trader_investment_plan="\n\n".join(parts) + "\n\n仅供研究。",
        )
        stamp = datetime.utcnow()
        code = s["symbol"].split(".", 1)[1]
        doc = dict(
            analysis_id=aid,
            task_id=aid,
            user_id=cfg["owner"],
            stock_symbol=code,
            stock_code=code,
            stock_name=s["name"],
            market_type=MARKETS[s["market"]],
            status="completed",
            source="weekly_ai",
            engine="weekly",
            research_depth="深度",
            task_type="AnalysisTaskType.STOCK_ANALYSIS",
            analysis_date=datetime.fromisoformat(week),
            created_at=stamp,
            updated_at=stamp,
            timestamp=stamp,
            reports=modules,
            model_info="DeepSeek Flash / Pro",
            analysts=[
                "fundamentals_analyst",
                "news_analyst",
                "bull_researcher",
                "bear_researcher",
                "risk_manager",
                "trader",
            ],
            summary=v["reason"],
            recommendation=v["event"],
            decision=dict(action="观察", analysis_view="观察", reasoning=v["reason"]),
            risk_level="高" if v["veto"] or v["penalty"] >= 15 else "中等",
            key_points=parts[2:5],
            confidence_score=None,
            tokens_used=0,
            execution_time=0,
            weekly_id=week,
        )
        db.analysis_reports.update_one(
            {"analysis_id": aid, "user_id": cfg["owner"]}, {"$set": doc}, upsert=True
        )
    reviews = list(
        db.weekly_screening_reviews.find(
            {
                "week": (date.fromisoformat(week) - timedelta(days=7)).isoformat(),
                "owner": cfg["owner"],
            }
        )
    )
    summary = export(path, run, rows, reviews, usage)
    summary += "\n\n报告中心 " + cfg["base_url"] + "/api/reports/weekly/home"
    db.weekly_screening_reports.replace_one(
        {"_id": week},
        dict(
            _id=week,
            owner=cfg["owner"],
            summary=summary,
            files={
                k: (path / filename).read_bytes()
                for k, filename in [("pdf", "周报.pdf"), ("xlsx", "明细.xlsx")]
            },
        ),
        upsert=True,
    )


def notify(db, week, kind, message):
    import feishu_app_client as fs

    out = db.weekly_screening_deliveries
    ident = week + "-alert-" + kind
    if out.find_one({"_id": ident}):
        return
    try:
        out.insert_one({"_id": ident, "alert_week": week, "status": "pending"})
        ok = fs.send_text_to_chat(
            "【每周 AI 选股】" + week + " " + kind + "。" + message
        )
        out.update_one({"_id": ident}, {"$set": {"status": "sent" if ok else "failed"}})
    except Exception:
        print("飞书异常提醒结果待核", flush=True)


def deliver(db, run, cfg, path):
    if not cfg["delivery"] or (
        datetime.now(TZ).date().isoformat() == run["_id"]
        and datetime.now(TZ).strftime("%H:%M") < "17:30"
    ):
        return
    import feishu_app_client as fs

    week = run["_id"]
    runs = db.weekly_screening_runs
    rows = db.weekly_screening_deliveries
    if rows.count_documents({"week": week, "status": "sent"}) == 3:
        runs.update_one(
            {"_id": week},
            {"$set": {"status": "PARTIAL" if run["partial"] else "COMPLETED"}},
        )
        return
    token = fs.get_tenant_access_token(
        os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"]
    )
    if not token:
        runs.update_one({"_id": week}, {"$set": {"status": "DELIVERY_FAILED"}})
        return
    report = db.weekly_screening_reports.find_one({"_id": week})
    path.mkdir(parents=True, exist_ok=True)
    for kind in ["摘要", "周报.pdf", "明细.xlsx"]:
        ident = week + ":" + kind
        prev = rows.find_one({"_id": ident}) or {}
        if prev.get("status") in ("sent", "pending", "uncertain"):
            continue
        if kind == "摘要":
            content = {"text": report["summary"]}
        else:
            file = path / kind
            if not file.exists():
                file.write_bytes(report["files"][file.suffix[1:]])
            key = prev.get("file_key") or fs.upload_file(
                token, str(file), week + "-" + kind
            )
            if not key:
                runs.update_one({"_id": week}, {"$set": {"status": "DELIVERY_FAILED"}})
                continue
            rows.update_one(
                {"_id": ident}, {"$set": {"file_key": key, "week": week}}, upsert=True
            )
            content = {"file_key": key}
        uid = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL, ident + "-" + str(run.get("delivery_version", 0))
            )
        )
        rows.update_one(
            {"_id": ident},
            {
                "$set": dict(
                    week=week, status="pending", sent_at=datetime.utcnow(), uuid=uid
                )
            },
            upsert=True,
        )
        status = "uncertain"
        try:
            for i in range(3):
                r = requests.post(
                    "https://open.feishu.cn/open-apis/im/v1/messages",
                    params={"receive_id_type": "chat_id"},
                    headers={"Authorization": "Bearer " + token},
                    json={
                        "receive_id": os.environ["FEISHU_CHAT_ID"],
                        "uuid": uid,
                        "msg_type": "text" if kind == "摘要" else "file",
                        "content": json.dumps(content, ensure_ascii=False),
                    },
                    timeout=20,
                )
                if r.status_code >= 500:
                    break
                result = r.json()
                if result.get("code") == 0:
                    rows.update_one(
                        {"_id": ident},
                        {"$set": {"message_id": result["data"]["message_id"]}},
                    )
                    status = "sent"
                    break
                status = "failed"
                if r.status_code != 429 and result.get("code") not in (
                    99991400,
                    230020,
                ):
                    break
                import time

                time.sleep(2**i)
        except (requests.RequestException, KeyError, ValueError):
            status = "uncertain"
        rows.update_one({"_id": ident}, {"$set": {"status": status}})
    records = list(rows.find({"week": week}))
    state = "PARTIAL" if run["partial"] else "COMPLETED"
    if len(records) != 3 or any(x["status"] != "sent" for x in records):
        state = "DELIVERY_FAILED"
    if any(x["status"] in ["uncertain", "pending"] for x in records):
        state = "DELIVERY_UNCERTAIN"
    if state.startswith("DELIVERY_"):
        notify(db, week, state, "请在每周 AI 选股中心核对附件和发送结果。")
    runs.update_one(
        {"_id": week}, {"$set": {"status": state, "updated": datetime.now(TZ)}}
    )
