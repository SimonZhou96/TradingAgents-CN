"""Owner-scoped weekly reports, registered under /api/reports."""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, Response

from ..core.database import get_mongo_db
from .auth_db import get_current_user

weekly_router = APIRouter(prefix="/weekly")


def owner(user=Depends(get_current_user)):
    return str(user["id"])


def admin(user=Depends(get_current_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "仅管理员可操作")
    return str(user["id"])


def valid(k):
    try:
        if date.fromisoformat(k).isoformat() != k:
            raise ValueError
    except ValueError:
        raise HTTPException(400, "日期无效")
    return k


async def find_run(k, uid):
    run = await get_mongo_db().weekly_screening_runs.find_one(
        {"_id": valid(k), "owner": uid}, {"config": 0}
    )
    if not run:
        raise HTTPException(404, "查无周报")
    return run


@weekly_router.get("/runs")
async def history(uid=Depends(owner)):
    db = get_mongo_db()
    return (
        await db.weekly_screening_runs.find({"owner": uid}, {"config": 0})
        .sort("_id", -1)
        .limit(260)
        .to_list(260)
    )


@weekly_router.get("/runs/{week}")
async def status(week: str, uid=Depends(owner)):
    return await find_run(week, uid)


@weekly_router.get("/runs/{week}/stocks")
async def stocks(week: str, market: str = "", page: int = 1, uid=Depends(owner)):
    run = await find_run(week, uid)
    q = {"week": week, "frozen": True}
    if market:
        q["market"] = market
    cursor = (
        get_mongo_db()
        .weekly_screening_stocks.find(q, {"steps": 0, "facts": 0})
        .sort([("selected", -1), ("rank", 1), ("initial_rank", 1), ("symbol", 1)])
    )
    return (
        await cursor.skip(max(page - 1, 0) * 100).limit(100).to_list(100)
        if run.get("published")
        else []
    )


@weekly_router.get("/runs/{week}/report")
async def report(week: str, uid=Depends(owner)):
    run = await find_run(week, uid)
    doc = await get_mongo_db().weekly_screening_reports.find_one(
        {"_id": week, "owner": uid}, {"files": 0}
    )
    if not doc or not run.get("published"):
        raise HTTPException(404, "报告尚未发布")
    return doc


@weekly_router.get("/runs/{week}/files/{kind}")
async def attachment(week: str, kind: str, uid=Depends(owner)):
    if kind not in ["pdf", "xlsx"]:
        raise HTTPException(404)
    await report(week, uid)
    doc = await get_mongo_db().weekly_screening_reports.find_one(
        {"_id": week, "owner": uid}, {"files." + kind: 1}
    )
    return Response(
        content=doc["files"][kind],
        media_type="application/pdf"
        if kind == "pdf"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="weekly-{week}.{kind}"',
            "Cache-Control": "private, no-store",
        },
    )


@weekly_router.get("/runs/{week}/costs")
async def costs(week: str, uid=Depends(owner)):
    await find_run(week, uid)
    db = get_mongo_db()
    return dict(
        ledger=await db.weekly_screening_costs.find_one({"_id": week}),
        calls=await db.weekly_screening_calls.find({"week": week}, {"result": 0})
        .limit(5000)
        .to_list(5000),
    )


@weekly_router.get("/reviews")
async def reviews(uid=Depends(owner)):
    return (
        await get_mongo_db()
        .weekly_screening_reviews.find({"owner": uid})
        .sort("week", -1)
        .limit(156)
        .to_list(156)
    )


@weekly_router.get("/config")
async def config_view(uid=Depends(admin)):
    doc = await get_mongo_db().weekly_screening_config.find_one(
        {"_id": "current", "values.owner": uid}
    )
    if not doc:
        raise HTTPException(404)
    return doc["values"]


@weekly_router.put("/config")
async def configure(values: dict, uid=Depends(admin)):
    from weekly.core import settings

    cfg = await config_view(uid)
    if not set(values) <= set(cfg) - {"owner", "base_url", "prices"}:
        raise HTTPException(422, "配置字段不可修改")
    try:
        cfg = settings(cfg | values)
    except (TypeError, ValueError, KeyError) as exc:
        raise HTTPException(422, str(exc))
    await get_mongo_db().weekly_screening_config.update_one(
        {"_id": "current", "values.owner": uid}, {"$set": {"values": cfg}}
    )
    return cfg


@weekly_router.post("/runs/{week}/retry")
async def retry(week: str, uid=Depends(admin)):
    run = await find_run(week, uid)
    if run.get("published") or run["status"] != "PARTIAL":
        raise HTTPException(409, "仅允许重试未冻结的部分任务")
    await get_mongo_db().weekly_screening_runs.update_one(
        {"_id": week, "owner": uid, "published": {"$ne": True}},
        {"$unset": {"retry_after": "", "prepared": "", "refreshed": ""}},
    )
    return {"queued": True}


@weekly_router.post("/runs/{week}/redeliver")
async def redeliver(week: str, uid=Depends(admin)):
    await report(week, uid)
    db = get_mongo_db()
    if await db.weekly_screening_deliveries.count_documents(
        {"week": week, "status": "pending"}
    ):
        raise HTTPException(409, "请先核实发送中消息")
    await db.weekly_screening_deliveries.update_many(
        {"week": week, "status": {"$ne": "pending"}}, {"$set": {"status": "manual"}}
    )
    await db.weekly_screening_runs.update_one(
        {"_id": week, "owner": uid},
        {"$inc": {"delivery_version": 1}, "$set": {"status": "DELIVERING"}},
    )
    return {"queued": True}


@weekly_router.get("/home", response_class=HTMLResponse)
async def home():
    from pathlib import Path

    return HTMLResponse(
        (Path(__file__).parent / "weekly.html").read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )
