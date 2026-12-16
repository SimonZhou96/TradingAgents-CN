import logging
from types import SimpleNamespace
from unittest.mock import MagicMock
import pandas as pd
import pytest
from app.services.task_analysis_service import TaskAnalysisService
from tradingagents.dataflows.providers.hk.improved_hk import ImprovedHKStockProvider

@pytest.fixture
def service():
    obj=object.__new__(TaskAnalysisService)
    obj.logger=logging.getLogger('repair-test')
    return obj

def test_structured_decision_overrides_discussion(service):
    r=service._extract_decision_from_text('乐观情景仍待验证。\n```json\n{"analysis_view":"中性","confidence":0.46,"risk_score":0.74,"summary":"数据不足"}\n```')
    assert r['action']=='中性' and r['confidence']==0.46 and r['risk_score']==0.74

def test_unstructured_scenarios_do_not_imply_optimism(service):
    r=service._extract_decision_from_text('乐观和审慎情景均缺证据。研究结论：中性')
    assert r['action']=='中性' and r['confidence'] is None and r['risk_score'] is None

def test_missing_conclusion_is_pending(service):
    r=service._format_decision_dict(service._extract_decision_from_text('乐观情景讨论，暂无证据'))
    assert r['action']=='待核' and r['confidence'] is None

def test_hk_renamed_api_filters_dates(monkeypatch):
    import akshare as ak
    api=MagicMock(return_value=pd.DataFrame({'日期':['2026-12-10','2026-12-11','2026-12-15'],'开盘':[10,11,12],'最高':[12,12,13],'最低':[9,10,11],'收盘':[11,12,12],'成交量':[100,200,300]}))
    monkeypatch.setattr(ak,'stock_hk_hist_sina',api)
    provider=object.__new__(ImprovedHKStockProvider)
    data=provider.get_daily_data('1810.HK','2026-12-10','2026-12-11')
    assert list(data.date)==['2026-12-10','2026-12-11']
    assert list(data.close)==[11,12]
    assert api.call_args.kwargs['symbol']=='01810'

def test_yahoo_alias_participates_in_hk_sources(monkeypatch):
    from app.core import database
    from tradingagents.dataflows import interface
    col=MagicMock();col.find_one.return_value={'data_source_configs':[{'type':'yahoo_finance','enabled':True,'market_categories':['hk_stocks'],'priority':1}]}
    monkeypatch.setattr(database,'get_mongo_db_sync',lambda:SimpleNamespace(system_configs=col))
    assert interface._get_enabled_hk_data_sources()==['yfinance']

def test_special_financial_tools_do_not_query_a_share_for_hk(monkeypatch):
    from core.tools.implementations.fundamentals import financial_tools
    provider=MagicMock();monkeypatch.setattr(financial_tools,'_get_tushare_provider',provider)
    assert financial_tools._get_financial_data_from_cache_or_api('01810') is None
    provider.assert_not_called()

def test_chip_does_not_call_a_share_for_hk(monkeypatch):
    from core.tools import chip_distribution_tools as chip
    provider=MagicMock();monkeypatch.setattr(chip,'get_chip_distribution_akshare',provider)
    assert '待核' in chip.get_chip_distribution_unified('01810','2026-12-11')
    provider.assert_not_called()

@pytest.mark.parametrize('value',[None,'未知',float('nan'),-1,300])
def test_invalid_scores_are_missing(service,value):
    r=service._format_decision_dict({'analysis_view':'中性','confidence':value,'risk_score':value})
    assert r['confidence'] is None and r['risk_score'] is None

def test_quarterly_financials_check_market_before_a_share_normalization(monkeypatch):
    from core.tools.implementations.fundamentals import stock_fundamentals as module
    normalize=MagicMock();monkeypatch.setattr(module,'_normalize_china_ticker',normalize)
    r=module._load_recent_financial_data('01810')
    assert r['market_info']['is_hk'] and r['data_source']=='unsupported_market'
    normalize.assert_not_called()

def test_report_format_missing_scores_and_failed_market_are_not_positive(service):
    task=SimpleNamespace(task_params={'symbol':'01810','analysis_date':'2026-12-14'},execution_time=1,tokens_used=0)
    raw={'action_advice':{'analysis_view':'乐观','confidence':.7},'market_report':'[MARKET_DATA_UNAVAILABLE] 行情不可用'}
    r=service._format_analysis_result(raw,task)
    assert r['decision']['action']=='待核' and r['decision']['confidence'] is None
    assert r['risk_level']=='待核'

def test_hk_statement_cache_preserves_provider_fields(monkeypatch):
    import akshare as ak
    api=MagicMock(return_value=pd.DataFrame({'REPORT_DATE':['2025-12-31','2024-12-31'],'CURRENCY':['人民币','人民币'],'AMOUNT':[100,90]}))
    monkeypatch.setattr(ak,'stock_financial_hk_report_em',api)
    p=object.__new__(ImprovedHKStockProvider);p.cache={};p.cache_ttl=3600;p._rate_limit=MagicMock();p._save_cache=MagicMock()
    a=p.get_financial_statements('01810','现金流量表',1)
    b=p.get_financial_statements('01810','现金流量表',1)
    assert a==b and len(a['records'])==1 and a['records'][0]['CURRENCY']=='人民币'
    assert api.call_count==1

def test_hk_chinese_periods_are_limited(monkeypatch):
    import akshare as ak
    api=MagicMock(return_value=pd.DataFrame({'报告期':['2025-12-31','2024-12-31'],'项目名称':['现金流','现金流'],'金额':[100,90],'机构代码':['x','x']}))
    monkeypatch.setattr(ak,'stock_financial_hk_report_em',api)
    p=object.__new__(ImprovedHKStockProvider);p.cache={};p.cache_ttl=3600;p._rate_limit=MagicMock();p._save_cache=MagicMock()
    r=p.get_financial_statements('01810','现金流量表',1)
    assert len(r['records'])==1 and r['records'][0]['报告期']=='2025-12-31'
    assert '机构代码' not in r['records'][0]

def test_empty_report_does_not_invent_scores(service):
    task=SimpleNamespace(task_params={'symbol':'01810','analysis_date':'2026-12-14'},execution_time=1)
    r=service._format_analysis_result({},task)
    assert r['decision']['action']=='待核' and r['confidence_score'] is None

def test_existing_report_markdown_view_and_scores(service):
    r=service._extract_decision_from_text('💡 研究观点\n\n观点: ⚪ 中性\n信心度: 46/100\n风险评分: 0.74\n偏乐观情景仍待验证')
    assert r['action']=='中性' and r['confidence']==.46 and r['risk_score']==.74

def test_foreign_history_does_not_query_a_share_valuation(monkeypatch):
    from core.skill_runtime import standard_financial_apis as api
    from tradingagents.dataflows.providers.valuation import AKShareValuationProvider
    monkeypatch.setattr(api, 'get_external_valuation_data', MagicMock(side_effect=AssertionError('A股估值')))
    monkeypatch.setattr(AKShareValuationProvider, 'get_history', lambda *a, **k: {'records': [], 'warnings': []})
    result=api.get_historical_valuation_percentile('01810')
    assert result['status']=='partial_or_no_data'

def test_peer_comparison_does_not_use_a_share_catalog_for_hk(monkeypatch):
    from core.tools.implementations.market import sector_market_tools as tool
    from core.tools import sector_tools as backend
    call=MagicMock();monkeypatch.setattr(backend,'get_peer_comparison_sync',call)
    r=tool.get_peer_comparison.invoke({'ticker':'01810','trade_date':'2026-12-11'})
    assert '待核' in r
    call.assert_not_called()

def test_hk_fundamentals_uses_existing_prefetch_plan(monkeypatch):
    from core.agents.adapters.fundamentals_analyst_v2 import FundamentalsAnalystAgentV2
    agent=object.__new__(FundamentalsAnalystAgentV2)
    agent._langchain_tools=[object()]
    monkeypatch.setattr(agent,'_get_market_characteristics',lambda _: {'is_china':False,'is_hk':True})
    invoke=MagicMock(return_value='港股真实数据')
    monkeypatch.setattr(agent,'_invoke_prefetch_tool',invoke)
    message,names=agent._build_prefetched_tool_message('01810','2026-12-14',{})
    assert names==['get_stock_fundamentals_unified','get_financial_statements','get_cash_flow_statement']
    assert '年度' in message.content and invoke.call_count==3

def test_market_data_failure_has_explicit_marker(monkeypatch):
    from tradingagents.dataflows import interface
    from core.tools.implementations.market.stock_market_data import get_stock_market_data_unified
    monkeypatch.setattr(interface,'get_hk_stock_data_unified',lambda *a:'❌ 获取港股数据失败: timeout')
    r=get_stock_market_data_unified.invoke({'ticker':'01810','start_date':'2026-12-01','end_date':'2026-12-14'})
    assert '[MARKET_DATA_UNAVAILABLE]' in r
