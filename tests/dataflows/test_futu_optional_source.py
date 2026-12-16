"""Optional-source regressions without market requests or API credentials."""

import asyncio
import json
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from tradingagents.dataflows.providers import futu


CONFIG = {'type': 'futu', 'enabled': True, 'endpoint': 'tcp://localhost:11111', 'timeout': 1}
ROW = {'time_key': '2026-12-11 00:00:00', 'open': 100, 'high': 102,
       'low': 99, 'close': 101, 'volume': 10000}


@pytest.mark.parametrize('symbol,expected', [
    ('0700.HK', 'HK.00700'), ('HK.00700', 'HK.00700'), ('700', 'HK.00700'),
    ('AAPL', 'US.AAPL'), ('US.AAPL', 'US.AAPL'), ('BRK.B', 'US.BRK.B'),
])
def test_normalizes_supported_market_codes(symbol, expected):
    assert futu.normalize_code(symbol) == expected


def test_missing_configuration_skips_all_sdk_calls(monkeypatch):
    monkeypatch.setattr(futu, 'get_futu_config', lambda market: None)
    request = Mock(side_effect=AssertionError('SDK must not be called'))
    monkeypatch.setattr(futu, 'query', request)
    provider = futu.FutuProvider()
    assert not asyncio.run(provider.connect())
    assert futu.get_stock_data('AAPL', '2026-12-01', '2026-12-11') is None
    assert futu.get_snapshot(['HK.00700']) is None
    request.assert_not_called()


def test_disabled_configuration_is_not_selected(monkeypatch):
    from app.core import database

    configs = Mock()
    configs.find_one.return_value = {'data_source_configs': [
        {**CONFIG, 'enabled': False, 'market_categories': ['hk_stocks', 'us_stocks']},
    ]}
    monkeypatch.setattr(database, 'get_mongo_db_sync', lambda: SimpleNamespace(system_configs=configs))
    assert futu.get_futu_config('HK') is None
    assert futu.get_futu_config('US') is None


def test_snapshot_tool_reports_pending_without_breaking_analysis(monkeypatch):
    from core.tools.implementations.market.futu_snapshot import get_futu_market_snapshot

    monkeypatch.setattr(futu, 'get_snapshot', lambda codes: None)
    result = json.loads(get_futu_market_snapshot.invoke({'codes': ['US.AAPL']}))
    assert result['status'] == 'pending'
    assert result['data'] == []


def test_a_share_entry_retains_existing_provider(monkeypatch):
    from core.tools.implementations.market import stock_market_data
    from tradingagents.dataflows import interface

    monkeypatch.setattr(stock_market_data, '_ensure_fresh_china_data', lambda code: None)
    monkeypatch.setattr(stock_market_data, '_resolve_china_actual_data_date', lambda *args: ('2026-12-11', '2026-12-11', None))
    monkeypatch.setattr(interface, 'get_china_stock_data_unified', lambda *args: 'A-share archived quote')
    monkeypatch.setattr(futu, 'query', Mock(side_effect=AssertionError('A shares must keep existing source')))
    report = stock_market_data.get_stock_market_data_unified.invoke({
        'ticker': '600519', 'start_date': '2026-12-11', 'end_date': '2026-12-11',
    })
    assert 'A-share archived quote' in report
    futu.query.assert_not_called()


@pytest.mark.parametrize('error', [RuntimeError('not logged in'), RuntimeError('quota'), ImportError('futu')])
def test_optional_query_failure_returns_empty_result(monkeypatch, error):
    monkeypatch.setattr(futu, 'get_futu_config', lambda market: CONFIG)
    monkeypatch.setattr(futu, 'query', Mock(side_effect=error))
    provider = futu.FutuProvider()
    assert not asyncio.run(provider.connect())
    assert asyncio.run(provider.get_historical_data('AAPL', '2026-12-01', '2026-12-11')) is None
    assert asyncio.run(provider.get_stock_quotes('AAPL')) is None


@pytest.mark.parametrize('symbol', ['0700.HK', 'AAPL'])
def test_history_filters_future_rows_and_keeps_real_data_date(monkeypatch, symbol):
    monkeypatch.setattr(futu, 'get_futu_config', lambda market: CONFIG)
    monkeypatch.setattr(futu, 'query', lambda *args, **kwargs: [
        ROW, {**ROW, 'time_key': '2026-12-14 00:00:00'},
    ])
    provider = futu.FutuProvider()
    frame = provider.get_daily_data(symbol, '2026-12-01', '2026-12-11')
    assert len(frame) == 1
    assert str(frame.date.iloc[0]) == '2026-12-11'
    report = futu.get_stock_data(symbol, '2026-12-01', '2026-12-11')
    assert '2026-12-14' not in report
    assert 'Asia/Hong_Kong' in report if symbol.endswith('.HK') else 'America/New_York' in report


@pytest.mark.parametrize('rows', [[], [{**ROW, 'close': float('inf')}], [{**ROW, 'close': -1}]])
def test_invalid_history_is_unavailable(monkeypatch, rows):
    monkeypatch.setattr(futu, 'get_futu_config', lambda market: CONFIG)
    monkeypatch.setattr(futu, 'query', lambda *args, **kwargs: rows)
    assert futu.get_stock_data('AAPL', '2026-12-01', '2026-12-11') is None


def test_worker_pages_and_closes_context(monkeypatch):
    context = Mock()
    context.request_history_kline.side_effect = [
        (0, pd.DataFrame([ROW]), b'page2'), (0, pd.DataFrame([ROW]), None),
    ]
    sdk = SimpleNamespace(OpenQuoteContext=Mock(return_value=context), RET_OK=0,
                          KLType=SimpleNamespace(K_DAY='day'), AuType=SimpleNamespace(QFQ='qfq'))
    monkeypatch.setitem(sys.modules, 'futu', sdk)
    rows = futu._worker({'host': 'localhost', 'port': 11111, 'operation': 'history',
                         'code': 'US.AAPL', 'start': '2026-12-01', 'end': '2026-12-11'})
    assert len(rows) == 2
    assert context.request_history_kline.call_args.kwargs['page_req_key'] == b'page2'
    assert context.request_history_kline.call_args.kwargs['autype'] == 'qfq'
    context.close.assert_called_once()


def test_query_uses_existing_cache_and_isolates_endpoints(monkeypatch):
    from tradingagents.dataflows import cache as cache_module

    stored = {}
    cache = Mock()
    cache.find_cached_stock_data.side_effect = lambda **kw: kw['data_source'] if kw['data_source'] in stored else None
    cache.load_stock_data.side_effect = lambda key: stored[key]
    cache.save_stock_data.side_effect = lambda **kw: stored.update({kw['data_source']: kw['data']})
    monkeypatch.setattr(cache_module, 'get_cache', lambda: cache)
    execute = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps({'ok': True, 'data': [ROW]})))
    monkeypatch.setattr(futu.subprocess, 'run', execute)
    params = {'code': 'US.AAPL', 'start': '2026-12-01', 'end': '2026-12-11'}
    assert futu.query(CONFIG, 'history', **params) == [ROW]
    assert futu.query(CONFIG, 'history', **params) == [ROW]
    assert execute.call_count == 1
    futu.query({**CONFIG, 'endpoint': 'tcp://otherhost:11111'}, 'history', **params)
    assert execute.call_count == 2


def test_sdk_constructor_timeout_is_bounded(monkeypatch):
    original_run = subprocess.run

    def slow_process(args, **kwargs):
        return original_run([sys.executable, '-c', 'import time; time.sleep(20)'], **kwargs)

    monkeypatch.setattr(futu.subprocess, 'run', slow_process)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match='超时'):
        futu.query(CONFIG, 'status')
    assert time.monotonic() - started < 4


@pytest.mark.parametrize('futu_result', [None, 'Futu quote data'])
def test_hk_chain_uses_optional_source_or_falls_back(monkeypatch, futu_result):
    from tradingagents.dataflows import interface

    monkeypatch.setattr(interface, '_get_enabled_hk_data_sources', lambda: ['futu', 'yfinance'])
    monkeypatch.setattr(futu, 'get_stock_data', lambda *args: futu_result)
    monkeypatch.setattr(interface, 'HK_STOCK_AVAILABLE', True)
    fallback = Mock(return_value='Yahoo quote data')
    monkeypatch.setattr(interface, 'get_hk_stock_data', fallback)
    assert interface.get_hk_stock_data_unified('0700.HK', '2026-12-01', '2026-12-11') == (futu_result or 'Yahoo quote data')
    assert fallback.call_count == (0 if futu_result else 1)


@pytest.mark.parametrize('futu_result,source', [(None, 'yfinance'), ('Futu quote data', 'futu')])
def test_us_chain_uses_optional_source_or_falls_back(monkeypatch, futu_result, source):
    from tradingagents.dataflows.data_source_manager import USDataSource
    from tradingagents.dataflows.providers.us.optimized import OptimizedUSDataProvider

    provider = OptimizedUSDataProvider.__new__(OptimizedUSDataProvider)
    provider.cache = Mock()
    provider.us_manager = SimpleNamespace(_get_data_source_priority_order=lambda symbol: [USDataSource.FUTU, USDataSource.YFINANCE])
    provider._wait_for_rate_limit = Mock()
    provider._get_data_from_yfinance = Mock(return_value='Yahoo quote data')
    monkeypatch.setattr(futu, 'get_stock_data', lambda *args: futu_result)
    assert provider.get_stock_data('AAPL', '2026-12-01', '2026-12-11', force_refresh=True) == (futu_result or 'Yahoo quote data')
    provider.cache.save_stock_data.assert_called_once()
    assert provider.cache.save_stock_data.call_args.kwargs['data_source'] == source


def test_us_priority_reflects_disabling_without_restart(monkeypatch):
    from app.core import database
    from tradingagents.dataflows.data_source_manager import USDataSource, USDataSourceManager

    groupings = Mock()
    groupings.find.return_value.sort.return_value = [
        {'data_source_name': 'My OpenD', 'source_type': 'builtin'},
        {'data_source_name': 'yfinance', 'source_type': 'builtin'},
    ]
    monkeypatch.setattr(database, 'get_mongo_db_sync', lambda: SimpleNamespace(datasource_groupings=groupings))
    monkeypatch.setattr(futu, 'get_futu_config', lambda market: {**CONFIG, 'name': 'My OpenD'})
    manager = USDataSourceManager.__new__(USDataSourceManager)
    manager.available_sources = [USDataSource.YFINANCE]
    assert manager._get_data_source_priority_order() == [USDataSource.FUTU, USDataSource.YFINANCE]
    monkeypatch.setattr(futu, 'get_futu_config', lambda market: None)
    assert manager._get_data_source_priority_order() == [USDataSource.YFINANCE]
