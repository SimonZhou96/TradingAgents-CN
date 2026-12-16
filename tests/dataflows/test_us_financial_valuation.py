import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest
from tradingagents.dataflows.providers.us.optimized import OptimizedUSDataProvider
from tradingagents.dataflows.data_source_manager import USDataSource
from core.skill_runtime import data_access, standard_financial_apis as api


class MemoryCache:
    def __init__(self): self.values={}
    def find_cached_stock_data(self,symbol,data_source,**kwargs):
        key=(symbol,data_source)
        return key if key in self.values else None
    def load_stock_data(self,key): return self.values[key]
    def save_stock_data(self,symbol,data,data_source,**kwargs): self.values[(symbol,data_source)]=data


@pytest.fixture
def us_financial(monkeypatch):
    import akshare as ak
    from tradingagents.dataflows.providers.us import optimized
    # FY2026来自真实探测；FY2025同值仅用于期间/排序单测，不作为历史研究数据。
    meta=pd.DataFrame([{'REPORT_DATE':date,'NOTICE_DATE':notice,'REPORT_TYPE':year+'/FY',
        'CURRENCY':'美元','CURRENCY_ABBR':'USD','SECURITY_NAME_ABBR':'苹果','ORGTYPE':'一般企业',
        'ROE_AVG':142.25,'CURRENT_RATIO':1.0232} for date,notice,year in [
        ('2026-09-26','2026-11-03','2026'),('2025-09-27','2025-10-31','2025')]])
    fields={
        '综合损益表':[('004001999','营业收入',478834000000),('004015999','归属于母公司股东净利润',132175000000)],
        '资产负债表':[('004005999','总资产',404548000000),('004011999','总负债',292455000000),('004013999','归属于母公司股东权益',112093000000)],
        '现金流量表':[('003999','经营活动产生的现金流量净额',145097000000),('005002','购买固定资产',-9041000000)]}
    tables={kind:pd.DataFrame([{'报告期':date,'报告类型':'年报','报告期名称':year+'/FY',
        '项目代码':code,'项目名称':name,'金额':value} for date,year in [('2026-09-26','2026'),('2025-09-27','2025')]
        for code,name,value in rows]) for kind,rows in fields.items()}
    query=MagicMock(side_effect=lambda **kwargs:tables[kwargs['indicator']].copy())
    indicators=MagicMock(return_value=meta)
    monkeypatch.setattr(ak,'stock_financial_us_report_em',query)
    monkeypatch.setattr(ak,'stock_financial_us_analysis_indicator_em',indicators)
    from tradingagents.dataflows.providers.fundamentals import EastmoneyFundamentalsProvider
    monkeypatch.setattr(EastmoneyFundamentalsProvider,'get_company_profile',lambda *args:{})
    provider=object.__new__(OptimizedUSDataProvider)
    provider.cache=MemoryCache();provider._wait_for_rate_limit=MagicMock()
    provider.us_manager=SimpleNamespace(_get_data_source_priority_order=lambda _:[USDataSource.AKSHARE])
    monkeypatch.setattr(optimized,'get_optimized_us_data_provider',lambda:provider)
    return provider,query,indicators


def test_us_fiscal_year_currency_and_cashflow_mapping(us_financial):
    series=api.get_historical_financial_annual_series('AAPL',years=2)
    rows=series['records']
    assert [r['year'] for r in rows]==[2026,2025]
    assert rows[0]['report_period']=='20260926' and rows[0]['ann_date']=='20261103'
    assert rows[0]['currency']=='美元'
    assert rows[0]['revenue']==478834000000
    assert rows[0]['capex']==9041000000 and rows[0]['free_cashflow']==136056000000
    assert rows[0]['expense_ratio'] is None and rows[0]['roe']==142.25
    again=api.get_cashflow_quality_trend('AAPL',years=2)
    assert len(again['trend'])==2
    assert us_financial[1].call_count==3 and us_financial[2].call_count==1


def test_us_period_cache_and_limit_are_independent(us_financial):
    provider,query,indicators=us_financial
    assert len(provider.get_financial_statements('AAPL','利润表',1)['records'])==2
    provider.get_financial_statements('AAPL','利润表',8)
    assert query.call_count==1
    provider.get_financial_statements('AAPL','利润表',1,period='单季报')
    assert query.call_count==2 and indicators.call_count==2


def test_us_tools_use_existing_prefetch_and_do_not_request_a_share(us_financial,monkeypatch):
    from core.tools.implementations.fundamentals.stock_fundamentals import get_financial_statements,get_stock_fundamentals_unified
    from core.agents.adapters.fundamentals_analyst_v2 import FundamentalsAnalystAgentV2
    monkeypatch.setattr(data_access,'_get_sources',MagicMock(side_effect=AssertionError('A股入口')))
    monkeypatch.setattr(api,'get_peer_relative_valuation',lambda *args,**kwargs:{'status':'success','metrics':{}})
    monkeypatch.setattr(api,'get_historical_valuation_percentile',lambda *args,**kwargs:{'status':'success','metrics':{'pe_ttm':{'percentile':60}}})
    result=json.loads(get_financial_statements.invoke({'ticker':'AAPL','limit':2}))
    assert result['standardized_annual_series']['records'][0]['year']==2026
    unified=get_stock_fundamentals_unified.invoke({'ticker':'AAPL','curr_date':'2026-12-14'})
    assert '美元' in unified and '历史估值分位' in unified and 'percentile' in unified
    agent=object.__new__(FundamentalsAnalystAgentV2);agent._langchain_tools=[object()]
    monkeypatch.setattr(agent,'_invoke_prefetch_tool',lambda name,args:'美股财务数据')
    message,names=agent._build_prefetched_tool_message('AAPL','2026-12-14',{})
    assert names==['get_stock_fundamentals_unified','get_financial_statements','get_cash_flow_statement']


def test_us_company_name_from_indicator_metadata(us_financial,monkeypatch):
    monkeypatch.setattr(api,'get_stock_basic_info',MagicMock(side_effect=AssertionError('A股目录')))
    result=api.get_security_master('AAPL')
    assert result['status']=='success' and result['name']=='苹果' and result['currency']=='USD'
    assert result['industry'] is None


def test_us_disabled_financial_source_does_not_query(us_financial):
    provider,query,indicators=us_financial
    provider.us_manager=SimpleNamespace(_get_data_source_priority_order=lambda _:[])
    assert provider.get_financial_statements('AAPL','利润表')=={}
    query.assert_not_called();indicators.assert_not_called()


def test_us_failure_negative_cache_avoids_repeated_queries(us_financial):
    provider,query,_=us_financial
    query.side_effect=OSError('unavailable')
    assert provider.get_financial_statements('AAPL','利润表')=={}
    assert provider.get_financial_statements('AAPL','利润表')=={}
    assert query.call_count==1


@pytest.fixture
def valuation(monkeypatch):
    import akshare as ak
    from tradingagents.dataflows.providers import valuation
    from tradingagents.dataflows import interface
    from tradingagents.dataflows.data_source_manager import get_us_data_source_manager
    cache=MemoryCache()
    monkeypatch.setattr(valuation,'get_cache',lambda:cache)
    monkeypatch.setattr(interface,'_get_enabled_hk_data_sources',lambda:['akshare'])
    from tradingagents.dataflows import data_source_manager
    monkeypatch.setattr(data_source_manager,'get_us_data_source_manager',lambda:SimpleNamespace(_get_data_source_priority_order=lambda _:[USDataSource.AKSHARE]))
    frame=pd.DataFrame({'date':pd.date_range('2026-08-01',periods=120),'value':list(range(1,121))})
    query=MagicMock(return_value=frame)
    monkeypatch.setattr(ak,'stock_hk_valuation_baidu',query)
    monkeypatch.setattr(ak,'stock_us_valuation_baidu',query)
    return valuation.AKShareValuationProvider(),query,frame


def test_valuation_cache_shared_across_current_and_history_windows(valuation):
    provider,query,_=valuation
    one=provider.get_history('01810','pe_ttm',1,'2026-12-11')
    five=provider.get_history('01810','pe_ttm',5,'2026-12-11')
    assert one['records']==five['records']
    assert query.call_count==1
    assert any('完整5年' in item for item in five['warnings'])


def test_valuation_asof_excludes_future_dates(valuation):
    provider,_,_=valuation
    result=provider.get_history('AAPL','pb',1,'2026-09-01')
    assert result['records'][0]['date']=='2026-09-01'
    assert all(r['date']<='2026-09-01' for r in result['records'])


def test_native_history_does_not_use_a_share_or_current_eps(valuation,monkeypatch):
    monkeypatch.setattr(api,'get_external_valuation_data',MagicMock(side_effect=AssertionError('A股估值')))
    result=api.get_historical_valuation_percentile('01810',metrics=['pe_ttm'],as_of_date='2026-12-11')
    metric=result['metrics']['pe_ttm']
    assert metric['sample_count']==120 and metric['percentile']==100
    assert result['data_source']=='akshare_baidu'


def test_nonpositive_current_does_not_use_old_positive_valuation(valuation):
    provider,query,frame=valuation
    frame.loc[119,'value']=-1
    result=api.get_historical_valuation_percentile('01810',metrics=['pe_ttm'],as_of_date='2026-12-11')
    metric=result['metrics']['pe_ttm']
    assert metric['current_value']==-1 and metric['percentile'] is None


def test_snapshot_fills_only_missing_native_ratios(valuation,monkeypatch):
    from tradingagents.dataflows.providers import futu
    monkeypatch.setattr(futu,'get_futu_config',lambda _: {'enabled':True})
    date=datetime.now().strftime('%Y-%m-%d')
    monkeypatch.setattr(futu,'get_snapshot',lambda _:[{'code':'HK.01810','pe_ttm_ratio':10,'pb_ratio':2,'update_time':date}])
    result=api.get_current_valuation_snapshot('01810')
    assert result['metrics']['pe_ttm']==10 and result['metrics']['pb']==2
    valuation[1].assert_not_called()


def test_native_provider_failure_returns_pending(valuation):
    provider,query,_=valuation
    query.side_effect=OSError('unavailable')
    assert provider.get_history('AAPL','pb')['status']=='pending'
    assert provider.get_history('AAPL','pb')['status']=='pending'
    assert query.call_count==1


def test_config_failure_is_pending_without_data_call(valuation,monkeypatch):
    from tradingagents.dataflows import interface
    monkeypatch.setattr(interface,'_get_enabled_hk_data_sources',MagicMock(side_effect=RuntimeError('offline')))
    result=valuation[0].get_history('01810','pb')
    assert result['status']=='pending' and result['reason']=='source_configuration_unavailable'
    valuation[1].assert_not_called()


def test_insufficient_samples_has_no_percentile(valuation):
    result=api.get_historical_valuation_percentile('AAPL',metrics=['pb'],as_of_date='2026-08-10')
    assert result['metrics']['pb']['sample_count']==10
    assert result['metrics']['pb']['percentile'] is None


def test_financial_type_not_mapped_as_industrial(us_financial):
    provider,query,indicators=us_financial
    indicators.return_value.loc[:,'ORGTYPE']='银行'
    record=data_access.get_stock_financial_periods('AAPL')[0]
    assert record.get('revenue') is None and record['raw_data']
    assert any('金融类' in item for item in record['warnings'])


def test_currency_conflict_prevents_cross_statement_calculation(us_financial):
    provider,query,indicators=us_financial
    original=provider.get_financial_statements
    def load(*args,**kwargs):
        result=original(*args,**kwargs)
        if args[1]=='资产负债表':
            for row in result.get('records',[]): row['币种']='港元'
        return result
    provider.get_financial_statements=load
    record=data_access.get_stock_financial_periods('AAPL')[0]
    assert record['currency_conflict'] and record.get('revenue') is None


def test_snapshot_rejects_stale_supplier_values(valuation,monkeypatch):
    from tradingagents.dataflows.providers import futu
    monkeypatch.setattr(futu,'get_futu_config',lambda _:None)
    result=api.get_current_valuation_snapshot('AAPL')
    assert result['metrics']['pb'] is None and result['metrics']['pe_ttm'] is None
    assert any('超过7个日历日' in text for text in result['warnings'])


def test_disabled_valuation_source_does_not_make_request(valuation,monkeypatch):
    from tradingagents.dataflows import interface
    monkeypatch.setattr(interface,'_get_enabled_hk_data_sources',lambda:[])
    result=valuation[0].get_history('01810','pb')
    assert result['reason']=='source_not_configured'
    valuation[1].assert_not_called()
