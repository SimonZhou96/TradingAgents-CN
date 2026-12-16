from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
import asyncio
from app.routers import analysis
from app.services.config_service import config_service

@pytest.mark.parametrize('symbol,source,category', [('00700','yahoo_finance','hk_stocks'),('AAPL','yahoo_finance','us_stocks')])
def test_foreign_market_does_not_require_a_share_catalog(monkeypatch, symbol, source, category):
    config=SimpleNamespace(data_source_configs=[SimpleNamespace(type=source,enabled=True,market_categories=[category])])
    monkeypatch.setattr(config_service,'get_system_config',AsyncMock(return_value=config))
    monkeypatch.setattr(analysis,'get_mongo_db',MagicMock(side_effect=AssertionError('A-share catalog queried')))
    result=asyncio.run(analysis.precheck_analysis(symbol=symbol,user={}))
    assert result['can_submit'] and result['reason']=='on_demand'

def test_foreign_market_requires_applicable_source(monkeypatch):
    config=SimpleNamespace(data_source_configs=[SimpleNamespace(type='baostock',enabled=True,market_categories=['a_shares'])])
    monkeypatch.setattr(config_service,'get_system_config',AsyncMock(return_value=config))
    result=asyncio.run(analysis.precheck_analysis(symbol='AAPL',user={}))
    assert not result['can_submit'] and result['reason']=='no_datasource'

def test_a_share_still_requires_basics(monkeypatch):
    config=SimpleNamespace(data_source_configs=[SimpleNamespace(type='akshare',enabled=True,market_categories=['a_shares'])])
    monkeypatch.setattr(config_service,'get_system_config',AsyncMock(return_value=config))
    coll=SimpleNamespace(count_documents=AsyncMock(return_value=0))
    monkeypatch.setattr(analysis,'get_mongo_db',lambda:{'stock_basic_info':coll})
    result=asyncio.run(analysis.precheck_analysis(symbol='600519',user={}))
    assert not result['can_submit'] and result['reason']=='no_basics'
