"""Batch snapshots from the explicitly enabled Futu data source."""

import json
from typing import Annotated

from langchain_core.tools import tool
from core.tools.base import register_tool


@tool
@register_tool(
    tool_id='get_futu_market_snapshot',
    name='Futu 港美股批量快照',
    description='查询已启用的 Futu OpenD 港美股行情快照，每批同市场最多400只，保留原始字段、更新时间及来源。',
    category='market',
    is_online=True,
    auto_register=True,
)
def get_futu_market_snapshot(
    codes: Annotated[list[str], '同市场股票代码列表，如 HK.00700 或 US.AAPL'],
) -> str:
    """返回 Futu 原始快照字段；无权限、缺配置或连接失败时说明原因。"""
    from tradingagents.dataflows.providers.futu import get_snapshot

    rows = get_snapshot(codes)
    return json.dumps({
        'source': 'futu',
        'status': 'ok' if rows else 'pending',
        'reason': None if rows else 'OpenD 未初始化或查询失败，可继续使用其他行情源',
        'data': rows or [],
    }, ensure_ascii=False)
