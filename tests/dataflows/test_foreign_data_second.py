import json
from types import SimpleNamespace
from unittest.mock import MagicMock
import pandas as pd
import pytest
from tradingagents.utils.stock_utils import StockUtils
from tradingagents.dataflows.providers.us.optimized import OptimizedUSDataProvider
from tradingagents.dataflows.data_source_manager import USDataSource, USDataSourceManager


@pytest.mark.parametrize('symbol',['AAPL','BRK.B','BRK-B','US.AAPL'])
def test_us_class_share_codes_are_us(symbol):
    assert StockUtils.get_market_info(symbol)['is_us']


@pytest.mark.parametrize('symbol',['BRK.B','BRK-B'])
def test_sina_daily_normalization_and_cache(monkeypatch,symbol):
    import akshare as ak
    query=MagicMock(return_value=pd.DataFrame({'date':['2026-12-11','2026-12-10','2026-12-15'],
        'open':[11,10,12],'high':[12,11,13],'low':[10,9,11],'close':[11,10,12],'volume':[100,200,300]}))
    monkeypatch.setattr(ak,'stock_us_hist_sina',query)
    provider=object.__new__(OptimizedUSDataProvider)
    provider.us_manager=None
    provider.cache=MagicMock();provider.cache.find_cached_stock_data.return_value=None
    frame=provider.get_daily_data(symbol,'2026-12-10','2026-12-11',source='akshare')
    assert list(frame.date)==['2026-12-10','2026-12-11']
    assert query.call_args.kwargs=={'symbol':'BRK.B','period':'daily','adjust':'qfq'}
    assert provider.cache.save_stock_data.call_args.kwargs['data_source']=='akshare_sina'


def test_disabled_sources_are_not_reenabled_and_no_demo_prices(monkeypatch):
    provider=object.__new__(OptimizedUSDataProvider)
    provider.us_manager=SimpleNamespace(_get_data_source_priority_order=lambda _: [])
    provider.cache=MagicMock()
    yf=MagicMock(side_effect=AssertionError('disabled Yahoo queried'))
    monkeypatch.setattr(provider,'_get_data_from_yfinance',yf)
    result=provider.get_stock_data('AAPL','2026-12-01','2026-12-11',force_refresh=True)
    assert '[MARKET_DATA_UNAVAILABLE]' in result
    assert '模拟' not in result and '$' not in result
    yf.assert_not_called()


def test_sina_uses_warmup_before_display(monkeypatch):
    provider=object.__new__(OptimizedUSDataProvider)
    dates=pd.bdate_range('2026-01-01','2026-12-11')
    frame=pd.DataFrame({'date':dates,'open':10.0,'high':11.0,'low':9.0,'close':10.0,'volume':100})
    query=MagicMock(return_value=frame)
    monkeypatch.setattr(provider,'get_daily_data',query)
    result=provider._get_data_from_akshare('AAPL','2026-12-01','2026-12-11')
    assert query.call_args.args[1]<'2026-05-01'
    assert '实际数据日期: 2026-12-11' in result and 'AKShare/新浪' in result
    assert 'Yahoo Finance API' not in result and 'MA60: $10.00' in result


def test_akshare_only_available_when_explicitly_enabled(monkeypatch):
    from tradingagents.dataflows.providers import futu
    monkeypatch.setattr(futu,'get_futu_config',lambda _:None)
    manager=object.__new__(USDataSourceManager);manager.use_mongodb_cache=False
    manager._get_datasource_configs_from_db=lambda:{}
    manager._get_enabled_sources_from_db=lambda:[]
    assert USDataSource.AKSHARE not in manager._check_available_sources()
    manager._get_enabled_sources_from_db=lambda:['akshare']
    assert USDataSource.AKSHARE in manager._check_available_sources()


def test_hk_profile_is_cached_and_keeps_verified_industry(monkeypatch):
    import akshare as ak
    from tradingagents.dataflows.providers.hk.improved_hk import ImprovedHKStockProvider
    query=MagicMock(return_value=pd.DataFrame([{'公司名称':'小米集团','英文名称':'Xiaomi','所属行业':'电子消费品'}]))
    monkeypatch.setattr(ak,'stock_hk_company_profile_em',query)
    provider=object.__new__(ImprovedHKStockProvider)
    provider.cache={};provider.cache_ttl=3600;provider._rate_limit=MagicMock();provider._save_cache=MagicMock()
    assert provider.get_stock_info('01810')['industry']=='电子消费品'
    assert provider.get_stock_info('1810.HK')['english_name']=='Xiaomi'
    assert query.call_count==1


def test_foreign_valuation_uses_native_ratios_and_never_a_share(monkeypatch):
    from tradingagents.dataflows.providers.valuation import AKShareValuationProvider
    monkeypatch.setattr(AKShareValuationProvider,'get_history',lambda *a,**k:{'records':[],'warnings':[]})
    from core.skill_runtime import standard_financial_apis as api
    from tradingagents.dataflows.providers import futu
    monkeypatch.setattr(futu,'get_futu_config',lambda _: {})
    # use truthy config, empty dict is deliberately treated as not configured
    monkeypatch.setattr(futu,'get_futu_config',lambda _: {'enabled':True})
    monkeypatch.setattr(futu,'get_snapshot',lambda _: [{'code':'HK.01810','name':'小米集团','last_price':24.1,
        'pe_ratio':20,'pe_ttm_ratio':-1,'pb_ratio':2.3,'update_time':'2026-12-11 16:08:00'}])
    monkeypatch.setattr(api,'get_stock_basic_info',MagicMock(side_effect=AssertionError('A股目录')))
    result=api.get_current_valuation_snapshot('01810')
    assert result['metrics']['pe']==20 and result['metrics']['pe_ttm'] is None
    assert result['currency']=='HKD' and result['trade_date']=='2026-12-11'


def test_optional_valuation_failure_returns_pending(monkeypatch):
    from tradingagents.dataflows.providers.valuation import AKShareValuationProvider
    monkeypatch.setattr(AKShareValuationProvider,'get_history',lambda *a,**k:{'records':[],'warnings':[]})
    from core.skill_runtime import standard_financial_apis as api
    from tradingagents.dataflows.providers import futu
    monkeypatch.setattr(futu,'get_futu_config',lambda _: None)
    query=MagicMock(side_effect=AssertionError('OpenD not enabled'))
    monkeypatch.setattr(futu,'get_snapshot',query)
    result=api.get_current_valuation_snapshot('BRK.B')
    assert result['status']=='pending' and result['symbol']=='BRK.B'
    query.assert_not_called()


def test_hk_peers_do_not_query_a_share_industry(monkeypatch):
    from core.skill_runtime import standard_financial_apis as api
    monkeypatch.setattr(api,'get_industry_peer_basic_info',MagicMock(side_effect=AssertionError('A股同行')))
    from tradingagents.dataflows.providers.fundamentals import EastmoneyFundamentalsProvider
    monkeypatch.setattr(EastmoneyFundamentalsProvider,'get_peers',lambda *args,**kwargs:{'status':'success','peers':[{'symbol':'00992'}]})
    assert api.get_peer_group('01810')['peers'][0]['symbol']=='00992'


def test_news_company_name_does_not_enter_a_share_lookup(monkeypatch):
    from core.tools.implementations.news import stock_news as news
    from core.skill_runtime import standard_financial_apis as api
    monkeypatch.setattr(api,'get_security_master',lambda _: {'status':'success','name':'小米集团'})
    assert news._get_company_name('01810')=='小米集团'


@pytest.mark.parametrize('html,status',[('<html>No results found</html>','empty'),('<html>unusual traffic</html>','request_failed'),('<html>unknown markup</html>','request_failed')])
def test_news_empty_and_network_failure_are_distinct(monkeypatch,html,status):
    from tradingagents.dataflows.news import google_news
    from core.tools.implementations.news import stock_news as news
    response=SimpleNamespace(text=html,content=html.encode(),raise_for_status=lambda:None)
    monkeypatch.setattr(google_news.requests,'get',lambda *a,**k:response)
    diagnostic={}
    assert news._fetch_google_news_candidates('01810 小米','2026-12-01','2026-12-11',diagnostics=diagnostic)==[]
    assert diagnostic['status']==status


def test_failed_news_status_reaches_output(monkeypatch):
    from tradingagents.dataflows import interface
    monkeypatch.setattr(interface,'_get_enabled_hk_data_sources',lambda:[])
    from core.tools.implementations.news import stock_news as news
    monkeypatch.setattr(news,'_get_company_name',lambda _:'小米集团')
    queries=[]
    def fetch(**kwargs):
        queries.append(kwargs['query']);kwargs['diagnostics']['status']='request_failed';return []
    monkeypatch.setattr(news,'_fetch_google_news_candidates',fetch)
    result=news.get_stock_news_unified.invoke({'ticker':'01810','curr_date':'2026-12-14'})
    assert queries==['01810 小米集团 港股']
    assert 'request_failed' in result


def test_disabled_daily_sources_are_not_reenabled(monkeypatch):
    from tradingagents.dataflows.providers.us import optimized
    provider=object.__new__(OptimizedUSDataProvider)
    provider.us_manager=SimpleNamespace(_get_data_source_priority_order=lambda _: [])
    monkeypatch.setattr(optimized.yf,'Ticker',MagicMock(side_effect=AssertionError('disabled source')))
    assert provider.get_daily_data('AAPL','2026-12-01','2026-12-11') is None


def test_cache_failure_keeps_valid_sina_data(monkeypatch):
    import akshare as ak
    monkeypatch.setattr(ak,'stock_us_hist_sina',lambda **kwargs:pd.DataFrame([
        {'date':'2026-12-11','open':10,'high':11,'low':9,'close':10,'volume':100}]))
    provider=object.__new__(OptimizedUSDataProvider);provider.us_manager=None
    provider.cache=MagicMock();provider.cache.find_cached_stock_data.side_effect=OSError('cache unavailable')
    provider.cache.save_stock_data.side_effect=OSError('cache unavailable')
    assert len(provider.get_daily_data('AAPL','2026-12-01','2026-12-11',source='akshare'))==1


def test_news_http_error_is_failure_not_empty(monkeypatch):
    from tradingagents.dataflows.news import google_news
    from core.tools.implementations.news import stock_news as news
    import requests
    response=SimpleNamespace(raise_for_status=MagicMock(side_effect=requests.HTTPError('503')))
    monkeypatch.setattr(google_news.requests,'get',lambda *a,**k:response)
    diagnostic={}
    assert news._fetch_google_news_candidates('AAPL','2026-12-01','2026-12-11',diagnostics=diagnostic)==[]
    assert diagnostic['status']=='request_failed'


def test_akshare_priority_reflects_disabling_without_restart(monkeypatch):
    from app.core import database
    from tradingagents.dataflows.providers import futu
    groups=MagicMock();groups.find.return_value.sort.return_value=[{'data_source_name':'akshare'}]
    monkeypatch.setattr(database,'get_mongo_db_sync',lambda:SimpleNamespace(datasource_groupings=groups))
    monkeypatch.setattr(futu,'get_futu_config',lambda _:None)
    manager=object.__new__(USDataSourceManager);manager.available_sources=[]
    manager._get_enabled_sources_from_db=lambda:['akshare']
    assert manager._get_data_source_priority_order()==[USDataSource.AKSHARE]
    manager._get_enabled_sources_from_db=lambda:[]
    assert manager._get_data_source_priority_order()==[]


def test_us_alias_groups_do_not_repeat_provider(monkeypatch):
    from app.core import database
    from tradingagents.dataflows.providers import futu
    groups=MagicMock();groups.find.return_value.sort.return_value=[
        {'data_source_name':'Yahoo Finance'},{'data_source_name':'yahoo_finance'}]
    monkeypatch.setattr(database,'get_mongo_db_sync',lambda:SimpleNamespace(datasource_groupings=groups))
    monkeypatch.setattr(futu,'get_futu_config',lambda _:None)
    manager=object.__new__(USDataSourceManager);manager.available_sources=[USDataSource.YFINANCE]
    manager._get_enabled_sources_from_db=lambda:['yfinance']
    assert manager._get_data_source_priority_order()==[USDataSource.YFINANCE]


def test_explicit_us_dates_are_not_overwritten_by_default_lookback(monkeypatch):
    from tradingagents.dataflows.providers.us import optimized
    provider=SimpleNamespace(get_stock_data=MagicMock(return_value='real data'))
    monkeypatch.setattr(optimized,'get_optimized_us_data_provider',lambda:provider)
    optimized.get_us_stock_data_cached('AAPL','2026-12-01','2026-12-14')
    assert provider.get_stock_data.call_args.args[1:3]==('2026-12-01','2026-12-14')


def test_global_disabled_source_overrides_stale_enabled_group(monkeypatch):
    from app.core import database
    groups=MagicMock();groups.find.return_value=[{'data_source_name':'AKShare'}]
    configs=MagicMock();configs.find_one.return_value={'data_source_configs':[
        {'name':'AKShare','type':'akshare','enabled':False,'market_categories':['us_stocks']} ]}
    monkeypatch.setattr(database,'get_mongo_db_sync',lambda:SimpleNamespace(datasource_groupings=groups,system_configs=configs))
    manager=object.__new__(USDataSourceManager)
    assert manager._get_enabled_sources_from_db()==[]
    configs.find_one.return_value['data_source_configs'][0]['enabled']=True
    assert manager._get_enabled_sources_from_db()==['akshare']


def test_hk_news_filters_entity_window_and_reuses_cache(monkeypatch):
    import akshare as ak
    from tradingagents.dataflows.providers.hk.improved_hk import ImprovedHKStockProvider
    def row(title,date,url='https://finance.example.com/news'):
        return {'新闻标题':title,'新闻内容':title,'发布时间':date,'文章来源':'证券时报','新闻链接':url}
    query=MagicMock(return_value=pd.DataFrame([
        row('小米集团01810回购','2026-12-11 21:08:00'),
        row('小米集团未来消息','2026-12-15 10:00:00'),
        row('小米集团旧消息','2026-11-01 10:00:00'),
        row('其他公司600000新闻','2026-12-10 10:00:00'),
        row('小米集团无链接','2026-12-10 10:00:00','javascript:invalid')]))
    monkeypatch.setattr(ak,'stock_news_em',query)
    provider=object.__new__(ImprovedHKStockProvider)
    provider.cache={};provider.cache_ttl=3600;provider._rate_limit=MagicMock();provider._save_cache=MagicMock()
    provider.get_stock_info=lambda _: {'name':'小米集团','english_name':'XIAOMI CORPORATION'}
    result=provider.get_company_news('01810','2026-12-08','2026-12-14',1)
    assert result['status']=='ok' and len(result['items'])==1
    assert result['query']=='小米集团 01810'
    provider.get_company_news('01810','2026-12-08','2026-12-14',20)
    assert query.call_count==1


def test_hk_news_reaches_existing_agent_without_google(monkeypatch):
    from core.tools.implementations.news import stock_news as news
    from core.agents.adapters.news_analyst_v2 import NewsAnalystV2
    from tradingagents.dataflows import interface
    from tradingagents.dataflows.providers.hk import improved_hk
    monkeypatch.setattr(interface,'_get_enabled_hk_data_sources',lambda:['akshare'])
    monkeypatch.setattr(news,'_get_company_name',lambda _:'小米集团')
    provider=SimpleNamespace(get_company_news=lambda *a,**k:{'status':'ok','items':[
        {'title':'小米集团01810回购','summary':'回购公告','content':'回购公告','publish_time':'2026-12-11 21:08:00',
         'url':'https://finance.example.com/news','source':'证券时报','data_source':'akshare_eastmoney_hk_news'}]})
    monkeypatch.setattr(improved_hk,'get_improved_hk_provider',lambda:provider)
    monkeypatch.setattr(news,'_fetch_google_news_candidates',MagicMock(side_effect=AssertionError('不应查询Google')))
    agent=object.__new__(NewsAnalystV2)
    agent._langchain_tools=[news.get_stock_news_headlines_unified,news.get_stock_news_details_unified]
    message,names=agent._build_prefetched_tool_message('01810','2026-12-14')
    assert '小米集团01810回购' in message.content
    assert 'get_stock_news_headlines_unified' in names


@pytest.mark.parametrize('failed',[False,True])
def test_hk_news_failure_is_not_valid_empty(monkeypatch,failed):
    import akshare as ak
    from tradingagents.dataflows.providers.hk.improved_hk import ImprovedHKStockProvider
    query=MagicMock(side_effect=OSError('network')) if failed else MagicMock(return_value=pd.DataFrame(columns=['新闻标题','新闻内容','发布时间','文章来源','新闻链接']))
    monkeypatch.setattr(ak,'stock_news_em',query)
    provider=object.__new__(ImprovedHKStockProvider)
    provider.cache={};provider.cache_ttl=3600;provider._rate_limit=MagicMock();provider._save_cache=MagicMock()
    provider.get_stock_info=lambda _:{'name':'小米集团'}
    result=provider.get_company_news('01810','2026-12-08','2026-12-14')
    assert result['status']==('request_failed' if failed else 'empty')


def test_foreign_formatted_cache_cannot_leak_another_date_window(monkeypatch):
    provider=object.__new__(OptimizedUSDataProvider)
    provider.us_manager=SimpleNamespace(_get_data_source_priority_order=lambda _:[USDataSource.AKSHARE])
    provider.cache=MagicMock();provider.cache.load_stock_data.return_value='数据期间: 2026-10-15 至 2026-12-14'
    provider._wait_for_rate_limit=lambda:None
    fetch=MagicMock(return_value='数据期间: 2026-12-01 至 2026-12-14')
    monkeypatch.setattr(provider,'_get_data_from_akshare',fetch)
    result=provider.get_stock_data('AAPL','2026-12-01','2026-12-14')
    assert '2026-10-15' not in result
    fetch.assert_called_once()


def test_sina_structured_cache_checks_requested_dates(monkeypatch):
    import akshare as ak
    provider=object.__new__(OptimizedUSDataProvider);provider.us_manager=None
    provider.cache=MagicMock();provider.cache.load_stock_data.return_value=json.dumps({'start_date':'2025-01-01',
        'end_date':'2025-02-01','records':[{'date':'2025-01-10','open':1,'high':2,'low':1,'close':1,'volume':10}]})
    query=MagicMock(return_value=pd.DataFrame([{'date':'2026-12-11','open':10,'high':11,'low':9,'close':10,'volume':100}]))
    monkeypatch.setattr(ak,'stock_us_hist_sina',query)
    result=provider.get_daily_data('AAPL','2026-12-01','2026-12-14',source='akshare')
    assert result.date.iloc[-1]=='2026-12-11'
    query.assert_called_once()
