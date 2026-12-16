from types import SimpleNamespace
from unittest.mock import MagicMock
import json
import pandas as pd
import pytest
from core.skill_runtime import data_access, standard_financial_apis as api
from tradingagents.dataflows.providers.hk.improved_hk import ImprovedHKStockProvider


@pytest.fixture
def hk_provider(monkeypatch):
    from tradingagents.dataflows import interface
    from tradingagents.dataflows.providers.hk import improved_hk
    # 01810 ECS 2025年报缓存的原始项目及金额；另加2024合成数据验证排序，不作为历史研究数据。
    amounts = {
        '利润表': [('004001001', '营业额', 457286687000), ('004025002', '股东应占溢利', 41643389000)],
        '资产负债表': [('004009999', '总资产', 508095967000), ('004025999', '总负债', 241772698000)],
        '现金流量表': [('003999', '经营业务现金净额', 34142377000), ('005005', '购建固定资产', -12769155000)],
    }
    payloads = {statement: {'currency': '人民币', 'records': [
        {'报告期': year + '-12-31', '项目代码': code, '项目名称': name, '金额': amount}
        for year in ('2024', '2025') for code, name, amount in rows
    ]} for statement, rows in amounts.items()}
    provider = SimpleNamespace(_normalize_hk_symbol=lambda _: '01810',
                               get_financial_statements=MagicMock(side_effect=lambda symbol, statement, limit, **kwargs: payloads[statement]))
    monkeypatch.setattr(improved_hk, 'get_improved_hk_provider', lambda: provider)
    monkeypatch.setattr(interface, '_get_enabled_hk_data_sources', lambda: ['akshare'])
    return payloads, provider


def test_hk_annual_mapping_and_cashflow_quality(hk_provider):
    series = api.get_historical_financial_annual_series('01810', years=2)
    assert series['symbol'] == '01810'
    assert [r['year'] for r in series['records']] == [2025, 2024]
    latest = series['records'][0]
    assert latest['revenue'] == 457286687000
    assert latest['operating_cashflow'] == 34142377000
    assert latest['capex'] == 12769155000
    assert latest['free_cashflow'] == 21373222000
    assert latest['currency'] == '人民币'
    assert latest['expense_ratio'] is None
    assert latest['roe'] is None
    assert any('FCFF' in warning for warning in series['warnings'])
    trend = api.get_cashflow_quality_trend('01810', years=2)
    assert trend['trend'][0]['ocf_to_net_profit'] == pytest.approx(34142377000 / 41643389000)


def test_conflicting_or_wrong_item_is_not_a_number(hk_provider):
    payloads, _ = hk_provider
    payloads['利润表']['records'].append({'报告期': '2025-12-31', '项目代码': '004001001', '项目名称': '营业额', '金额': 123})
    payloads['资产负债表']['records'][0]['项目名称'] = '其他不相关项目'
    series = api.get_historical_financial_annual_series('01810', years=2)
    assert series['records'][0]['revenue'] is None
    assert series['records'][1]['total_assets'] is None
    assert any('冲突' in message for message in series['warnings'])


def test_us_never_enters_a_share_financial_database(monkeypatch):
    from tradingagents.dataflows.providers.us import optimized
    monkeypatch.setattr(optimized,'get_optimized_us_data_provider',lambda:SimpleNamespace(get_financial_statements=lambda *a,**k:{}))
    monkeypatch.setattr(data_access, '_get_sources', MagicMock(side_effect=AssertionError('A股源被调用')))
    assert api.get_historical_financial_annual_series('BRK.B')['records'] == []


def test_a_share_preserves_existing_database_route(monkeypatch):
    monkeypatch.setattr(data_access, '_get_sources', lambda: ['tushare'])
    query = MagicMock(return_value=[{'symbol': '600519', 'report_period': '20251231'}])
    monkeypatch.setattr(data_access, '_query_financial_period_documents', query)
    assert data_access.get_stock_financial_periods('600519')[0]['symbol'] == '600519'
    query.assert_called_once_with('600519', 'tushare', 20)


def test_period_cache_is_separate(monkeypatch):
    import akshare as ak
    query = MagicMock(return_value=pd.DataFrame({'报告期': ['2025-06-30'], '项目名称': ['营业额'], '金额': [10], '财年截止日': ['2025-12-31']}))
    monkeypatch.setattr(ak, 'stock_financial_hk_report_em', query)
    provider = object.__new__(ImprovedHKStockProvider)
    provider.cache = {}; provider.cache_ttl = 3600
    provider._rate_limit = MagicMock(); provider._save_cache = MagicMock()
    annual = provider.get_financial_statements('01810', '利润表')
    interim = provider.get_financial_statements('01810', '利润表', period='报告期')
    provider.get_financial_statements('01810', '利润表', period='报告期')
    assert query.call_count == 2
    assert annual['period'] == '年度' and interim['period'] == '报告期'
    assert interim['records'][0]['财年截止日'] == '2025-12-31'


def test_hk_dcf_does_not_use_a_share_defaults(monkeypatch):
    from core.tools.implementations.fundamentals.valuation.dcf_valuation import get_dcf_valuation
    monkeypatch.setattr(api, 'get_historical_financial_annual_series', MagicMock(side_effect=AssertionError('不应计算DCF')))
    from tradingagents.dataflows.providers.fundamentals import EastmoneyFundamentalsProvider
    monkeypatch.setattr(EastmoneyFundamentalsProvider,'get_dcf_inputs',lambda *args:{'missing_inputs':['annual_statements']})
    result = json.loads(get_dcf_valuation.invoke({'symbol': '01810'}))
    assert result['status'] == 'pending'


def test_annual_tool_passes_standard_data_to_existing_prefetch(hk_provider):
    from core.tools.implementations.fundamentals.stock_fundamentals import get_financial_statements
    result = json.loads(get_financial_statements.invoke({'ticker': '01810', 'limit': 2}))
    assert result['standardized_annual_series']['records'][0]['revenue'] == 457286687000


@pytest.mark.parametrize('symbol', ['SH600519', '600519.SH', '600519'])
def test_a_share_annual_keeps_prefix_compatibility(monkeypatch, symbol):
    query = MagicMock(return_value=[])
    monkeypatch.setattr(api, 'get_stock_financial_periods', query)
    result = api.get_historical_financial_annual_series(symbol, years=2)
    assert result['symbol'] == '600519'
    assert query.call_args.args[0] == '600519'
