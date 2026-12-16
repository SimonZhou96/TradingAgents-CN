import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from tradingagents.dataflows.providers.fundamentals import EastmoneyFundamentalsProvider
from core.skill_runtime import data_access, standard_financial_apis as api
from core.tools.implementations.fundamentals.valuation.dcf_valuation import get_foreign_dcf_valuation,get_dcf_valuation


@pytest.fixture
def provider(): return EastmoneyFundamentalsProvider()


@pytest.fixture
def dcf_inputs(monkeypatch):
    data={'status':'estimated','currency':'CNY','fcff':100.,'net_debt':20.,'total_shares':10.,
          'minority_interest':5.,'report_period':'20251231','shares_date':'2026-11-30',
          'records':[{'year':2025,'revenue':110},{'year':2024,'revenue':100}], 'warnings':[], 'missing_inputs':[]}
    monkeypatch.setattr(EastmoneyFundamentalsProvider,'get_dcf_inputs',lambda self,symbol:data)
    return data


def test_fcff_formula_net_debt_and_currency(dcf_inputs):
    result=get_foreign_dcf_valuation('01810',growth_rate=.05,wacc=.1,terminal_growth_rate=.02)
    flows=[100*1.05**i for i in range(1,6)]
    ev=sum(f/(1.1**i) for i,f in enumerate(flows,1))+(flows[-1]*1.02/.08)/(1.1**5)
    assert result['valuation']['enterprise_value']==pytest.approx(ev)
    assert result['valuation']['per_share_value']==pytest.approx((ev-20-5)/10)
    assert result['currency']=='CNY' and result['valuation']['upside_pct'] is None
    assert result['cashflow_basis']=='FCFF'


@pytest.mark.parametrize('kwargs',[{'wacc':.02,'terminal_growth_rate':.03},{'growth_rate':float('nan')},
    {'wacc':float('inf')},{'total_shares':0},{'forecast_years':0},{'growth_rate':-1}])
def test_invalid_parameters_do_not_generate_values(dcf_inputs,kwargs):
    assert get_foreign_dcf_valuation('AAPL',**kwargs)['status']=='error'


def test_scenario_invalid_spread_is_not_negative_terminal(dcf_inputs):
    result=get_foreign_dcf_valuation('AAPL',wacc=.04,terminal_growth_rate=.03)
    assert result['scenarios']['bull']['status']=='invalid_discount_spread'
    assert result['scenarios']['bull']['per_share_value'] is None


def test_negative_fcff_not_replaced_by_cfo(dcf_inputs):
    dcf_inputs.update(fcff=-10,operating_cashflow=100,net_profit=100)
    assert get_foreign_dcf_valuation('AAPL')['reason']=='nonpositive_fcff'


def test_missing_equity_inputs_preserve_enterprise_value(dcf_inputs):
    dcf_inputs.update(net_debt=None,total_shares=None)
    result=get_foreign_dcf_valuation('01810')
    assert result['status']=='partial' and result['valuation']['enterprise_value']>0
    assert result['valuation']['equity_value'] is None and result['valuation']['per_share_value'] is None


def test_overrides_and_no_implicit_currency_conversion(dcf_inputs):
    result=get_foreign_dcf_valuation('01810',base_fcf=200,net_debt=-10,total_shares=20)
    assert result['data_quality']['base_fcf_source']=='parameter_override_fcff'
    assert result['valuation']['net_debt_adjustment']==-10
    assert get_foreign_dcf_valuation('01810',reporting_currency='USD')['status']=='error'


def test_disabled_source_and_negative_cache(monkeypatch,provider):
    from tradingagents.dataflows import interface
    from tradingagents.dataflows.providers import fundamentals
    from tests.dataflows.test_us_financial_valuation import MemoryCache
    monkeypatch.setattr(fundamentals,'get_cache',lambda:MemoryCache())
    network=MagicMock(side_effect=OSError('offline'));monkeypatch.setattr(fundamentals.requests,'get',network)
    monkeypatch.setattr(interface,'_get_enabled_hk_data_sources',lambda:[])
    assert provider._query('01810','r','f')==[]
    network.assert_not_called()
    cache=MemoryCache();monkeypatch.setattr(fundamentals,'get_cache',lambda:cache)
    monkeypatch.setattr(interface,'_get_enabled_hk_data_sources',lambda:['akshare'])
    assert provider._query('01810','r','f')==[] and provider._query('01810','r','f')==[]
    assert network.call_count==1


def test_hk_peers_filter_self_duplicates_and_market(monkeypatch,provider):
    rows=[dict(SECUCODE='01810.HK',CORRE_SECUCODE=code+'.HK',CORRE_SECURITY_CODE=code,CORRE_SECURITY_NAME='n',TYPE_ID='a',TYPE_NAME='hardware',
               REPORT_DATE='2026-12-14',PE_TTM=pe,PB_MQR=1) for code,pe in [('01810',20),('00992',10),('00992',10),('09999',-1)]]
    rows += [dict(rows[1],CORRE_SECUCODE='AAPL.O',CORRE_SECURITY_CODE='AAPL'),dict(rows[1],CORRE_SECURITY_CODE='00001',TYPE_ID='b')]
    monkeypatch.setattr(provider,'_query',lambda *args,**kwargs:rows)
    result=provider.get_peers('01810')
    assert [p['symbol'] for p in result['peers']]==['00992','09999']
    assert result['peers'][1]['pe_ttm'] is None and result['target']['pe_ttm']==20


def test_relative_valuation_never_uses_a_share_database(monkeypatch):
    monkeypatch.setattr(api,'get_stock_basic_info',MagicMock(side_effect=AssertionError('A股目录')))
    monkeypatch.setattr(EastmoneyFundamentalsProvider,'get_peers',lambda *a,**k:{'industry':'hardware','symbol':'AAPL',
        'target':{'pe_ttm':20,'pb':2},'peers':[{'pe_ttm':10,'pb':1},{'pe_ttm':30,'pb':3}]})
    result=api.get_peer_relative_valuation('AAPL')
    assert result['status']=='success' and result['metrics']['pe_ttm']['peer_percentile']==50


@pytest.fixture
def financial_record(monkeypatch,provider):
    from tradingagents.dataflows import interface
    from tradingagents.dataflows.providers.hk import improved_hk
    monkeypatch.setattr(interface,'_get_enabled_hk_data_sources',lambda:['akshare'])
    monkeypatch.setattr(improved_hk,'get_improved_hk_provider',lambda:SimpleNamespace(get_stock_info=lambda _:{'industry':'硬件'}))
    rows={
      '利润表':[('004010999','经营溢利',100),('004012001','税项',20),('004011999','除税前溢利',100)],
      '现金流量表':[('001009','加:折旧及摊销',10),('001999','营运资金变动前经营溢利',100),
        ('002001','存货(增加)减少',-5),('002999','经营产生现金',95)],
      '资产负债表':[('004011010','短期贷款',10),('004020001','长期贷款',20),('004027999','少数股东权益',2)]}
    record={'report_period':'20251231','operate_profit':100,'capex':20,'money_cap':5,'raw_data':{kind:[
       {'项目代码':c,'项目名称':n,'金额':v} for c,n,v in items] for kind,items in rows.items()}}
    monkeypatch.setattr(data_access,'get_stock_financial_periods',lambda *a,**k:[record])
    def query(symbol,report,*args,**kwargs):
        if 'SUMMARY' in report:return [{'REPORT_LIST':[{'SECUCODE':'01810.HK','REPORT_DATE':'2025-12-31','CURRENCY':'人民币','NOTICE_DATE':'2026-03-01'}]}]
        return [{'SECURITY_CODE':'01810','CHANGE_DATE':'2026-12-01','NOTICE_DATE':'2026-12-02','TOTAL_SHARES':2000000000}]
    monkeypatch.setattr(provider,'_query',query)
    return record


def test_hk_input_mapping_reconciles_and_uses_actual_share_units(provider,financial_record):
    result=provider.get_dcf_inputs('01810')
    assert result['fcff']==65 and result['net_debt']==25 and result['minority_interest']==2
    assert result['currency']=='CNY' and result['total_shares']==2000000000


def test_missing_and_conflicting_fields_never_become_zero(provider,financial_record):
    financial_record['raw_data']['现金流量表'][2]['金额']=-10
    assert provider.get_dcf_inputs('01810')['fcff'] is None
    financial_record['raw_data']['利润表'].append({'项目代码':'004012001','项目名称':'税项','金额':30})
    assert provider.get_dcf_inputs('01810')['missing_inputs']==['conflicting_statement_items']


def test_foreign_source_failure_is_pending_not_exception(monkeypatch):
    monkeypatch.setattr(EastmoneyFundamentalsProvider,'get_dcf_inputs',MagicMock(side_effect=OSError('offline')))
    result=json.loads(get_dcf_valuation.invoke({'symbol':'AAPL'}))
    assert result['status']=='pending'


def test_us_peers_one_batch_no_per_stock_financials(provider,monkeypatch):
    calls=[]
    def query(symbol,report,filters,*args,**kwargs):
        calls.append((report,kwargs))
        if report=='us_peer_quotes':return [{'f12':'AAPL','f115':20,'f23':2},{'f12':'HPQ','f115':10,'f23':1}]
        if 'SECURITY_CODE' in filters:return [{'SECUCODE':'AAPL.O','SECURITY_CODE':'AAPL','BELONG_INDUSTRY':'hardware'}]
        return [{'SECUCODE':c+market,'SECURITY_CODE':c,'BELONG_INDUSTRY':'hardware'} for c,market in [('AAPL','.O'),('HPQ','.N'),('600519','.SH')]]
    monkeypatch.setattr(provider,'_query',query)
    result=provider.get_peers('AAPL')
    assert [p['symbol'] for p in result['peers']]==['HPQ']
    assert result['peers'][0]['pe_ttm']==10 and result['target']['pe_ttm']==20
    assert len(calls)==3 and calls[-1][1]['quote_ids']==['105.AAPL','106.HPQ']


def test_us_input_mapping_does_not_treat_total_liabilities_as_debt(provider,monkeypatch):
    rows={'利润表':[('004013001','所得税',20),('004011999','持续经营税前利润',100)],
          '现金流量表':[('001001','净利润',80),('001002','折旧及摊销',10),('003001','应收账款及票据',-5)],
          '资产负债表':[('004007007','短期债务',10),('004009005','长期负债',20),('004011999','总负债',900)]}
    record={'report_period':'20260926','fiscal_year':2026,'operate_profit':100,'capex':20,'money_cap':5,'n_cashflow_act':85,
            'raw_data':{kind:[{'项目代码':c,'项目名称':n,'金额':v} for c,n,v in items] for kind,items in rows.items()}}
    monkeypatch.setattr(data_access,'get_stock_financial_periods',lambda *a,**k:[record])
    from tradingagents.dataflows.providers.us import optimized
    meta={'records':[{'REPORT_DATE':'2026-09-26','CURRENCY_ABBR':'USD','ORGTYPE':'一般企业'}]}
    monkeypatch.setattr(optimized,'get_optimized_us_data_provider',lambda:SimpleNamespace(get_financial_statements=lambda *a:meta))
    monkeypatch.setattr(provider,'_query',lambda *a,**k:[{'SECURITY_CODE':'AAPL','CHANGE_DATE':'2026-10-23','ISSUED_COMMON_SHARES':14000000000}])
    result=provider.get_dcf_inputs('AAPL')
    assert result['fcff']==65 and result['net_debt']==25
    assert result['currency']=='USD' and result['total_shares']==14000000000
    meta['records'][0]['ORGTYPE']='银行'
    assert provider.get_dcf_inputs('AAPL')['missing_inputs']==['industrial_company_model_not_applicable']


def test_a_share_dcf_keeps_existing_path(monkeypatch):
    from core.skill_runtime import standard_financial_apis as api
    monkeypatch.setattr(EastmoneyFundamentalsProvider,'get_dcf_inputs',MagicMock(side_effect=AssertionError('外股Provider')))
    monkeypatch.setattr(api,'get_historical_financial_annual_series',lambda *a,**k:{'records':[
        {'year':2025,'free_cashflow':100,'revenue':110,'total_liab':20},
        {'year':2024,'free_cashflow':90,'revenue':100}]})
    monkeypatch.setattr(data_access,'get_stock_basic_info',lambda _:{'total_share':100})
    monkeypatch.setattr(data_access,'get_latest_stock_price',lambda _:10)
    result=json.loads(get_dcf_valuation.invoke({'symbol':'600519','growth_rate':.05,'wacc':.1}))
    assert result['method']=='two_stage_dcf' and result['data_quality']['base_fcf_source']=='free_cashflow'


def test_hk_financial_company_is_not_industrial_dcf(provider,financial_record,monkeypatch):
    from tradingagents.dataflows.providers.hk import improved_hk
    monkeypatch.setattr(improved_hk,'get_improved_hk_provider',lambda:SimpleNamespace(get_stock_info=lambda _:{'industry':'银行'}))
    assert provider.get_dcf_inputs('00005')['missing_inputs']==['industrial_company_model_not_applicable']
