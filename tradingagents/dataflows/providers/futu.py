"""Futu 可选行情源，复用统一 Provider 和缓存，隔离 SDK 连接生命周期。"""

from datetime import date
import asyncio
import hashlib
import json
import logging
import re
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlparse

import numpy as np
import pandas as pd

from .base_provider import BaseStockDataProvider

logger = logging.getLogger(__name__)
_lock = threading.Lock()


def normalize_code(symbol: str) -> str:
    code = str(symbol).strip().upper()
    explicit_hk = code.startswith('HK.') or code.endswith('.HK')
    if code.startswith('HK.'):
        code = code[3:]
    if code.endswith('.HK'):
        code = code[:-3]
    if re.fullmatch(r'\d{1,5}', code):
        return 'HK.' + code.zfill(5)
    if explicit_hk:
        raise ValueError('无效的港股代码')
    if code.startswith('US.'):
        code = code[3:]
    if re.fullmatch(r'[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*', code):
        return 'US.' + code
    raise ValueError('Futu 首版仅支持港股和美股代码')


def get_futu_config(market: str) -> Optional[Dict[str, Any]]:
    """Only an explicitly enabled configuration can opt in to this source."""
    try:
        from app.core.database import get_mongo_db_sync

        config = get_mongo_db_sync().system_configs.find_one(
            {'is_active': True}, sort=[('version', -1)]
        ) or {}
        aliases = {'HK': {'hk_stocks', '港股'}, 'US': {'us_stocks', '美股'}}[market]
        sources = [s for s in config.get('data_source_configs', [])
                   if s.get('type') == 'futu' and s.get('enabled', False)
                   and (not s.get('market_categories') or aliases.intersection(s['market_categories']))]
        return max(sources, key=lambda s: s.get('priority', 0)) if sources else None
    except Exception as exc:
        logger.debug('Futu 配置不可用: %s', exc)
        return None


def connection_options(config: Dict[str, Any]) -> Dict[str, Any]:
    endpoint = urlparse(config.get('endpoint') or 'tcp://127.0.0.1:11111')
    if (endpoint.scheme != 'tcp' or not endpoint.hostname or endpoint.username
            or endpoint.password or endpoint.path not in ('', '/') or endpoint.query or endpoint.fragment):
        raise ValueError('OpenD 端点格式应为 tcp://host:11111')
    return {'host': endpoint.hostname, 'port': endpoint.port or 11111,
            'timeout': max(1, min(int(config.get('timeout', 30)), 120))}


def query(config, operation, **params):
    """A subprocess bounds even an SDK constructor that keeps reconnecting."""
    options = connection_options(config)
    request = {**options, 'operation': operation, **params}
    identity = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()[:16]
    symbol = params.get('code') or (params.get('codes') or ['futu'])[0]
    source = f'futu_{identity}'
    max_age_hours = 1 if operation == 'history' else 1 / 60
    with _lock:
        cache = None
        if operation != 'status':
            try:
                from tradingagents.dataflows.cache import get_cache
                cache = get_cache()
                key = cache.find_cached_stock_data(
                    symbol=symbol, data_source=source, max_age_hours=max_age_hours,
                )
                cached = cache.load_stock_data(key) if key else None
                if cached:
                    return json.loads(cached)
            except Exception as exc:
                logger.debug('Futu 缓存读取失败，继续查询: %s', exc)
        try:
            process = subprocess.run(
                [sys.executable, '-m', __name__], input=json.dumps(request),
                capture_output=True, text=True, timeout=options['timeout'],
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"OpenD 查询超时（{options['timeout']} 秒）") from exc
        lines = process.stdout.strip().splitlines()
        if process.returncode or not lines:
            raise RuntimeError('Futu SDK 不可用或查询进程异常，请安装项目的 futu 可选依赖')
        try:
            result = json.loads(lines[-1])
        except ValueError as exc:
            raise RuntimeError('OpenD 查询返回格式错误') from exc
        if not result.get('ok'):
            raise RuntimeError(result.get('error', 'OpenD 查询失败'))
        if cache is not None:
            try:
                cache.save_stock_data(symbol=symbol, data=json.dumps(result['data']), data_source=source)
            except Exception as exc:
                logger.debug('Futu 缓存保存失败，保留查询结果: %s', exc)
        return result['data']


class FutuProvider(BaseStockDataProvider):
    """按既有 Provider 合同返回空结果，将可选源故障交给调用方降级。"""

    def __init__(self):
        super().__init__('futu')

    async def connect(self) -> bool:
        config = get_futu_config('HK') or get_futu_config('US')
        if config is None:
            return False
        try:
            await asyncio.to_thread(query, config, 'status')
            self.connected = True
        except Exception as exc:
            self.connected = False
            self.logger.warning('OpenD 初始化失败，跳过该数据源: %s', exc)
        return self.connected

    async def get_stock_basic_info(self, symbol: Optional[str] = None) -> Optional[Dict[str, Any]]:
        quote = await self.get_stock_quotes(symbol) if symbol else None
        return self.standardize_basic_info(quote) if quote else None

    async def get_stock_quotes(self, symbol: str) -> Optional[Dict[str, Any]]:
        rows = await asyncio.to_thread(get_snapshot, [symbol])
        if not rows:
            return None
        raw = rows[0]
        quote = self.standardize_quotes({
            **raw, 'close': raw.get('last_price'), 'open': raw.get('open_price'),
            'high': raw.get('high_price'), 'low': raw.get('low_price'),
            'pre_close': raw.get('prev_close_price'), 'amount': raw.get('turnover'),
            'trade_date': str(raw.get('update_time', ''))[:10],
        })
        quote['name'] = raw.get('name')
        return quote

    async def get_historical_data(
        self, symbol: str, start_date: Union[str, date], end_date: Union[str, date, None] = None,
    ) -> Optional[pd.DataFrame]:
        return await asyncio.to_thread(self.get_daily_data, symbol, str(start_date), str(end_date or date.today()))

    def get_daily_data(self, symbol: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
        try:
            return _get_daily_data(symbol, start_date, end_date)
        except Exception as exc:
            self.logger.warning('Futu 日线不可用，继续其他来源: %s', exc)
            return None

    def _determine_market_info(self, raw_data):
        code = raw_data.get('code') or raw_data.get('symbol', '')
        market = 'HK' if str(code).startswith('HK.') else 'US'
        return {'market': market, 'currency': 'HKD' if market == 'HK' else 'USD',
                'timezone': 'Asia/Hong_Kong' if market == 'HK' else 'America/New_York'}


def _get_daily_data(symbol, start_date, end_date):
    code = normalize_code(symbol)
    config = get_futu_config(code[:2])
    if config is None:
        raise RuntimeError('Futu 数据源未配置或未启用')
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    if start > end:
        raise ValueError('开始日期晚于结束日期')
    rows = query(config, 'history', code=code, start=str(start), end=str(end))
    frame = pd.DataFrame(rows)
    required = ['time_key', 'open', 'high', 'low', 'close', 'volume']
    if frame.empty or any(field not in frame for field in required):
        raise ValueError('OpenD 日线缺少 OHLCV 或时间字段')
    frame['date'] = pd.to_datetime(frame.time_key, errors='raise').dt.date
    frame = frame.loc[frame.date.between(start, end)].sort_values('date').drop_duplicates('date', keep='last')
    numeric = frame[required[1:]].apply(pd.to_numeric, errors='coerce')
    if (frame.empty or not np.isfinite(numeric).all().all()
            or not numeric[['open', 'high', 'low', 'close']].gt(0).all().all()
            or not numeric.volume.ge(0).all()):
        raise ValueError('OpenD 返回空日线或无效价格／成交量')
    frame[required[1:]] = numeric
    return frame


def get_stock_data(symbol: str, start_date: str, end_date: str) -> Optional[str]:
    frame = FutuProvider().get_daily_data(symbol, start_date, end_date)
    if frame is None:
        return None
    code = normalize_code(symbol)
    from core.tools.implementations.technical.indicators import add_all_indicators

    frame = add_all_indicators(frame, close_col='close', high_col='high', low_col='low')
    timezone = 'Asia/Hong_Kong' if code.startswith('HK.') else 'America/New_York'
    currency = 'HKD' if code.startswith('HK.') else 'USD'
    return (f'# {code} 行情\n\n来源: Futu OpenD\n'
            f'实际数据日期: {frame.date.iloc[-1]}\n'
            f'复权: 前复权；时区: {timezone}；币种: {currency}\n'
            '成交量为股数，换手率若提供则为百分数。正常交易时段日线。\n\n'
            f'```csv\n{frame.tail(60).to_csv(index=False)}```\n')


def get_snapshot(codes: List[str]) -> Optional[List[Dict[str, Any]]]:
    try:
        return _get_snapshot(codes)
    except Exception as exc:
        logger.warning('Futu 快照不可用，跳过该数据源: %s', exc)
        return None


def _get_snapshot(codes):
    normalized = list(dict.fromkeys(normalize_code(code) for code in codes))
    if not 1 <= len(normalized) <= 400:
        raise ValueError('快照每批需要 1 至 400 个代码')
    markets = {code[:2] for code in normalized}
    if len(markets) != 1:
        raise ValueError('请按港股、美股分别查询快照')
    config = get_futu_config(normalized[0][:2])
    if config is None:
        raise RuntimeError('Futu 数据源未配置或未启用')
    return query(config, 'snapshot', codes=normalized)


def _worker(request):
    import futu as ft

    context = ft.OpenQuoteContext(host=request['host'], port=request['port'])
    try:
        operation = request['operation']
        if operation == 'status':
            ret, data = context.get_global_state()
            if ret != ft.RET_OK or not isinstance(data, dict) or not data.get('qot_logined'):
                raise RuntimeError('OpenD 未完成行情登录')
            return {'qot_logined': True}
        if operation == 'snapshot':
            ret, data = context.get_market_snapshot(request['codes'])
            if ret != ft.RET_OK:
                raise RuntimeError(str(data))
            if data is None or data.empty:
                raise RuntimeError('OpenD 快照为空')
            return json.loads(data.to_json(orient='records'))
        if operation != 'history':
            raise ValueError('不支持的 OpenD 操作')
        rows = []
        page = None
        seen_pages = set()
        for _ in range(10):
            ret, data, page = context.request_history_kline(
                request['code'], start=request['start'], end=request['end'],
                ktype=ft.KLType.K_DAY, autype=ft.AuType.QFQ,
                max_count=1000, page_req_key=page, extended_time=False,
            )
            if ret != ft.RET_OK:
                raise RuntimeError(str(data))
            rows.extend(json.loads(data.to_json(orient='records')))
            if not page:
                return rows
            if page in seen_pages:
                raise RuntimeError('OpenD 返回重复分页标记')
            seen_pages.add(page)
        raise RuntimeError('OpenD 日线超过 10 页，请缩短查询区间')
    finally:
        context.close()


if __name__ == '__main__':
    try:
        result = {'ok': True, 'data': _worker(json.loads(sys.stdin.read()))}
    except Exception as exc:
        result = {'ok': False, 'error': str(exc)[:300]}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False), flush=True)
