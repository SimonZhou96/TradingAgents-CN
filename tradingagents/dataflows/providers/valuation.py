"""港美股供应商估值序列；缓存完整原始比率，再按调用方日期窗口裁剪。"""

import json
import math
import time
from datetime import datetime, timedelta

import pandas as pd

from tradingagents.dataflows.cache import get_cache
from tradingagents.utils.stock_utils import StockUtils


class AKShareValuationProvider:
    """复用现有来源配置及缓存，不根据股价和当前EPS拼造历史估值。"""

    def get_history(self, symbol: str, metric: str, lookback_years: int = 5, as_of_date: str = None) -> dict:
        metric = {'pb_mrq': 'pb'}.get(metric, metric)
        indicators = {'pe_ttm': '市盈率(TTM)', 'pe': '市盈率(静)', 'pb': '市净率', 'pcf': '市现率'}
        result = {'status': 'pending', 'symbol': symbol, 'metric': metric,
                  'data_source': 'akshare_baidu', 'records': [], 'warnings': []}
        if metric not in indicators:
            return {**result, 'reason': 'unsupported_metric'}
        market = StockUtils.get_market_info(symbol)
        if not (market.get('is_hk') or market.get('is_us')):
            return {**result, 'reason': 'unsupported_market'}
        try:
            if market.get('is_hk'):
                from tradingagents.dataflows.interface import _get_enabled_hk_data_sources
                enabled = 'akshare' in _get_enabled_hk_data_sources()
                native = str(symbol).upper().removesuffix('.HK').zfill(5)
                market_code = 'hk'
            else:
                from tradingagents.dataflows.data_source_manager import get_us_data_source_manager
                enabled = any(source.value == 'akshare' for source in get_us_data_source_manager()._get_data_source_priority_order(symbol))
                native = str(symbol).upper().removeprefix('US.').replace('-', '.')
                market_code = 'us'
        except Exception as exc:
            return {**result, 'reason': 'source_configuration_unavailable',
                    'warnings': [f'来源配置暂不可用：{type(exc).__name__}']}
        result['symbol'] = native
        if not enabled:
            return {**result, 'reason': 'source_not_configured'}
        try:
            end = datetime.strptime((as_of_date or datetime.now().strftime('%Y-%m-%d'))[:10], '%Y-%m-%d')
            lookback_years = max(1, min(int(lookback_years), 15))
        except (TypeError, ValueError):
            return {**result, 'reason': 'invalid_window'}
        source = f'akshare_baidu_valuation_{market_code}_{metric}'
        payload = None
        try:
            cache = get_cache()
            key = cache.find_cached_stock_data(symbol=native, data_source=source, max_age_hours=24)
            cached = cache.load_stock_data(key) if key else None
            cached = json.loads(cached) if cached else None
            if isinstance(cached, dict) and cached.get('symbol') == native and cached.get('metric') == metric:
                if cached.get('status') == 'success' or time.time() - cached.get('timestamp', 0) < 60:
                    payload = cached
        except Exception:
            cache = None
        if payload is None:
            try:
                import akshare as ak
                query = ak.stock_hk_valuation_baidu if market_code == 'hk' else ak.stock_us_valuation_baidu
                frame = query(symbol=native, indicator=indicators[metric], period='全部')
                if frame is None or not {'date', 'value'}.issubset(frame.columns):
                    raise ValueError('供应商估值序列缺少日期或比率')
                frame = frame[['date', 'value']].copy()
                frame['date'] = pd.to_datetime(frame['date'], errors='coerce').dt.strftime('%Y-%m-%d')
                frame['value'] = pd.to_numeric(frame['value'], errors='coerce')
                frame = frame.dropna()
                frame = frame[frame['value'].map(math.isfinite)].sort_values('date', ascending=False).drop_duplicates('date')
                if frame.empty:
                    raise ValueError('供应商估值序列为空')
                payload = {**result, 'status': 'success', 'timestamp': time.time(),
                           'records': json.loads(frame.to_json(orient='records'))}
            except Exception as exc:
                payload = {**result, 'timestamp': time.time(), 'reason': 'provider_unavailable',
                           'warnings': [f'供应商估值查询失败：{type(exc).__name__}']}
            if cache is not None:
                try:
                    cache.save_stock_data(symbol=native, data=json.dumps(payload, ensure_ascii=False), data_source=source)
                except Exception:
                    pass
        start = (end - timedelta(days=365 * lookback_years)).strftime('%Y-%m-%d')
        end_date = end.strftime('%Y-%m-%d')
        records = [row for row in payload.get('records', []) if start <= row['date'] <= end_date]
        warnings = list(payload.get('warnings') or []) + ['供应商历史原始比率；未证明历史时点可得性，不作为无前视回测依据。']
        if records and records[-1]['date'] > (end - timedelta(days=365 * lookback_years - 10)).strftime('%Y-%m-%d'):
            warnings.append(f'供应商未覆盖完整{lookback_years}年窗口，仅按实际样本计算。')
        return {**payload, 'status': 'success' if records else 'pending', 'records': records,
                'window': {'start': start, 'end': end_date}, 'warnings': warnings,
                'coverage': {'sample_count': len(records), 'first_date': records[-1]['date'] if records else None,
                             'last_date': records[0]['date'] if records else None},
                'reason': payload.get('reason') if not records else None}
