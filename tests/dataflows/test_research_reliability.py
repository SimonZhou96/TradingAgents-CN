import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.services.unified_analysis_engine import UnifiedAnalysisEngine
from app.services.task_analysis_service import TaskAnalysisService


def test_models_resolve_credentials_independently(monkeypatch):
    from app.core import database
    configs = [dict(model_name='fast', provider='deepseek', api_key='', enabled=True),
               dict(model_name='slow', provider='dashscope', api_key='', enabled=True)]
    db = SimpleNamespace(
        system_configs=SimpleNamespace(find_one=AsyncMock(return_value={'llm_configs': configs})),
        llm_providers=SimpleNamespace(find_one=AsyncMock(side_effect=lambda query: {
            'name': query['name'], 'is_active': True,
            'api_key': 'test-deepseek-key' if query['name'] == 'deepseek' else '',
        })),
    )
    monkeypatch.setattr(database, 'get_mongo_db', lambda: db)
    monkeypatch.delenv('DASHSCOPE_API_KEY', raising=False)
    engine = UnifiedAnalysisEngine()
    with pytest.raises(ValueError, match='slow.*缺少有效凭证'):
        asyncio.run(engine._build_llm_config('fast', 'slow'))
    configs[1]['api_key'] = 'test-dashscope-key'
    result = asyncio.run(engine._build_llm_config('fast', 'slow'))
    assert result['quick_api_key'] == 'test-deepseek-key'
    assert result['deep_api_key'] == 'test-dashscope-key'


@pytest.mark.parametrize('template', [None, '模板正文'])
@pytest.mark.parametrize('risk', ['上游风险原文：净现金不足', ''])
def test_risk_reaches_trader_prompt(monkeypatch, template, risk):
    from core.agents.adapters import trader_v2
    monkeypatch.setattr(trader_v2, 'StockUtils', None)
    agent = object.__new__(trader_v2.TraderV2)
    monkeypatch.setattr(agent, '_get_prompt_from_template', lambda **kwargs: template)
    prompt = agent._build_user_prompt('01810', '2026-12-14', '研究原文',
                                      {'risk_assessment': risk}, None, {})
    assert (risk or '未提供风险审阅结果') in prompt


def test_usage_is_task_scoped_and_survives_formatting(monkeypatch):
    from app.services import unified_analysis_engine as mod
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    monkeypatch.setattr(mod.AnalysisWorkflowRegistry, 'get_config', lambda _: SimpleNamespace(default_engine='llm'))
    monkeypatch.setattr(mod.AnalysisWorkflowRegistry, 'validate_params', lambda *args: (True, ''))

    async def execute(task, config, callback):
        model = GenericFakeChatModel(messages=iter([AIMessage(
            content='ok', response_metadata={'model_name': task.task_id},
            usage_metadata={'input_tokens': task.count, 'output_tokens': 2, 'total_tokens': task.count + 2},
        )]))
        await asyncio.to_thread(model.invoke, 'hello')
        return {'structured_reports': {'market_report': {'success': True, 'content': '真实行情数据报告'}}}

    engine = UnifiedAnalysisEngine()
    monkeypatch.setattr(engine, '_execute_via_llm', execute)

    async def run():
        return await asyncio.gather(*(engine.execute_task(SimpleNamespace(
            task_id=f'model-{n}', task_type='stock_analysis', task_params={}, engine_type='llm', count=n,
        )) for n in (3, 7)))
    results = asyncio.run(run())
    assert [r['tokens_used'] for r in results] == [5, 9]
    service = object.__new__(TaskAnalysisService)
    service.logger = logging.getLogger('reliability-test')
    task = SimpleNamespace(task_params={'symbol': '01810', 'selected_analysts': ['market', 'news']}, execution_time=1)
    result = service._format_analysis_result(results[0], task)
    assert result['tokens_used'] == 5
    metrics = result['performance_metrics']
    assert metrics['metering_status'] == 'observed'
    assert metrics['report_coverage']['missing_requested_reports'] == ['news_report']
    assert metrics['report_coverage']['market_data_status'] == 'unverified'


@pytest.mark.parametrize('input_key', ['test-key-long-value', 'bad'])
def test_datasource_update_never_logs_credentials(monkeypatch, caplog, input_key):
    from app.routers import config as mod
    from app.models.config import DataSourceConfig
    monkeypatch.setattr(mod, '_check_jdyun_mode_protected', lambda: None)
    stored = DataSourceConfig(type='tushare', name='tushare', api_key='stored-secret-key', api_secret='stored-api-secret')
    monkeypatch.setattr(mod.config_service, 'get_system_config', AsyncMock(return_value=SimpleNamespace(data_source_configs=[stored])))
    monkeypatch.setattr(mod.config_service, 'save_system_config', AsyncMock(return_value=True))
    monkeypatch.setattr(mod.config_service, 'get_datasource_groupings', AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, 'log_operation', AsyncMock())
    request = DataSourceConfig(type='tushare', name='tushare', api_key=input_key, api_secret='new-test-api-secret')
    with caplog.at_level(logging.INFO):
        try:
            asyncio.run(mod.update_data_source_config('tushare', request, current_user={}))
        except mod.HTTPException as exc:
            assert exc.status_code == 400
    for secret in [input_key, 'stored-secret-key', 'stored-api-secret', 'new-test-api-secret']:
        assert secret not in caplog.text


def test_parallel_debate_propagates_usage_context():
    from core.workflow.builder import WorkflowBuilder
    from langchain_core.callbacks.usage import get_usage_metadata_callback
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    builder = object.__new__(WorkflowBuilder)

    def participant(node):
        def execute(state):
            model = GenericFakeChatModel(messages=iter([AIMessage(
                content='ok', response_metadata={'model_name': node.id},
                usage_metadata={'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5},
            )]))
            model.invoke('hello')
            return {f'{node.id}_report': 'report'}
        return execute

    builder._create_node_function = participant
    node = builder._create_parallel_opening_node_func('debate', {
        'participants': ['bull', 'bear'], 'debate_key': '_debate_count', 'rounds': 1,
    }, SimpleNamespace(get_node=lambda pid: SimpleNamespace(id=pid)))
    with get_usage_metadata_callback() as callback:
        node({'investment_debate_state': {}})
    assert set(callback.usage_metadata) == {'bull', 'bear'}
    assert sum(item['total_tokens'] for item in callback.usage_metadata.values()) == 10
