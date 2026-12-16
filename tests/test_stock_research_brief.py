from app.models.analysis import SingleAnalysisRequest
from core.workflow.templates.v2_stock_analysis_workflow import (
    V2_STOCK_ANALYSIS_WORKFLOW,
    build_stock_research_brief_workflow,
)
from core.workflow.validator import WorkflowValidator


def test_single_analysis_defaults_to_research_brief():
    assert SingleAnalysisRequest(symbol="600519").uses_research_brief()
    assert not SingleAnalysisRequest(
        symbol="600519", parameters={"research_brief": False}
    ).uses_research_brief()


def test_research_brief_bypasses_opinion_nodes_and_preserves_full_workflow():
    brief = build_stock_research_brief_workflow()

    assert WorkflowValidator().validate(brief).is_valid
    assert {node.agent_id for node in brief.nodes if node.agent_id} == {
        "market_analyst_v2", "fundamentals_analyst_v2", "news_analyst_v2", "trader_v2",
    }
    assert [(edge.source, edge.target) for edge in brief.get_edges_to("trader_v2")] == [
        ("merge_analysts", "trader_v2"),
    ]
    assert brief.get_node("trader_v2").config["research_brief"] is True
    assert V2_STOCK_ANALYSIS_WORKFLOW.get_node("risk_manager_v2") is not None
    assert "research_brief" not in V2_STOCK_ANALYSIS_WORKFLOW.get_node("trader_v2").config


def test_workflow_api_runs_brief_graph_or_saved_full_graph(monkeypatch):
    from core.api import workflow_api

    executions = []

    class Engine:
        last_execution = None

        def __init__(self, **kwargs):
            pass

        def load(self, definition):
            executions.append(definition)

        def execute(self, inputs, **kwargs):
            return {
                "trader_investment_plan": "研究证据",
                "final_trade_decision": "完整流程兼容输出",
            }

    api = workflow_api.WorkflowAPI.__new__(workflow_api.WorkflowAPI)
    monkeypatch.setattr(api, "get", lambda workflow_id: V2_STOCK_ANALYSIS_WORKFLOW.to_dict())
    monkeypatch.setattr(api, "_prepare_inputs", lambda inputs: inputs)
    monkeypatch.setattr(workflow_api, "WorkflowEngine", Engine)

    brief = api.execute("v2_stock_analysis", {"research_brief": True})
    full = api.execute("v2_stock_analysis", {"research_brief": False})

    assert brief["result"] == {"trader_investment_plan": "研究证据"}
    assert executions[0].get_node("risk_manager_v2") is None
    assert full["result"]["final_trade_decision"] == "完整流程兼容输出"
    assert executions[1].get_node("risk_manager_v2") is not None


def test_compiled_brief_waits_for_all_three_reports(monkeypatch):
    from core.workflow.builder import WorkflowBuilder

    builder = WorkflowBuilder(legacy_config={"selected_analysts": ["market", "fundamentals", "news"]})
    ran = []
    reports = {
        "market_analyst_v2": "market_report",
        "fundamentals_analyst_v2": "fundamentals_report",
        "news_analyst_v2": "news_report",
    }

    def fake_agent(node):
        def run(state):
            ran.append(node.id)
            if node.id == "trader_v2":
                assert all(state.get(field) == "证据" for field in reports.values())
                return {"trader_investment_plan": "研究简报"}
            return {reports[node.id]: "证据"}
        return run

    monkeypatch.setattr(builder, "_create_agent_node", fake_agent)
    monkeypatch.setattr(
        builder._legacy_provider, "get_tool_nodes",
        lambda: dict.fromkeys(("market", "fundamentals", "news"), lambda state: {}),
    )
    graph = builder.build(build_stock_research_brief_workflow())

    assert graph.invoke({"ticker": "600519"})["trader_investment_plan"] == "研究简报"
    assert set(ran[:-1]) == reports.keys()
    assert ran[-1] == "trader_v2"


def test_brief_result_uses_existing_summary_and_leaves_ratings_empty():
    import logging

    from app.models.analysis import AnalysisTaskType, UnifiedAnalysisTask
    from app.services.task_analysis_service import TaskAnalysisService

    service = TaskAnalysisService.__new__(TaskAnalysisService)
    service.logger = logging.getLogger(__name__)
    task = UnifiedAnalysisTask(
        task_id="brief-task",
        user_id="6915d05ac52e760d74ed36a2",
        task_type=AnalysisTaskType.STOCK_ANALYSIS,
        task_params={"symbol": "600519", "research_brief": True},
    )
    brief = "## 近期变化\n已有行情和公告可供核对。"
    raw = {
        "trader_investment_plan": brief,
        "structured_reports": {"trader_investment_plan": {"content": brief, "success": True}},
    }

    result = service._format_analysis_result(raw, task)

    assert result["summary"] == brief
    assert result["reports"]["trader_investment_plan"] == brief
    assert result["decision"] == {}
    assert result["confidence_score"] is None
    assert result["risk_level"] is None


def test_single_submission_queues_brief_by_default_and_keeps_full_options(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.routers import analysis
    from app.services import memory_state_manager, queue_service, task_analysis_service

    create_task = AsyncMock(return_value=SimpleNamespace(
        task_id="queued", status=SimpleNamespace(value="pending"), created_at=None,
    ))
    enqueue_task = AsyncMock()
    monkeypatch.setattr(analysis, "get_user_risk_preference", AsyncMock(return_value="balanced"))
    monkeypatch.setattr(task_analysis_service, "get_task_analysis_service", lambda: SimpleNamespace(
        create_task=create_task,
    ))
    monkeypatch.setattr(memory_state_manager, "get_memory_state_manager", lambda: SimpleNamespace(
        create_task=AsyncMock(),
    ))
    monkeypatch.setattr(queue_service, "get_queue_service", lambda: SimpleNamespace(
        enqueue_task=enqueue_task,
    ))

    def submit(request):
        return asyncio.run(analysis.submit_single_analysis(
            request, None, {"id": "6915d05ac52e760d74ed36a2"},
        ))

    submit(SingleAnalysisRequest(symbol="600519"))
    brief = enqueue_task.await_args.kwargs["params"]
    assert brief["research_brief"] is True
    assert brief["selected_analysts"] == ["market", "fundamentals", "news"]

    submit(SingleAnalysisRequest(
        symbol="600519",
        parameters={"research_brief": False, "workflow_id": "custom", "research_depth": "深度"},
    ))
    full = enqueue_task.await_args.kwargs["params"]
    assert full["research_brief"] is False
    assert full["workflow_id"] == "custom"
    assert full["research_depth"] == "深度"

    submit(SingleAnalysisRequest(symbol="510300", parameters={"market_type": "ETF"}))
    etf = enqueue_task.await_args.kwargs["params"]
    assert etf["research_brief"] is False
    assert etf["selected_analysts"] == ["etf", "market", "news"]


def test_brief_model_failure_keeps_evidence_and_hides_provider_payload(monkeypatch):
    from core.agents.adapters.trader_v2 import TraderV2
    from core.agents.trader import TraderAgent

    monkeypatch.setattr(
        "core.agents.execution_trace_recorder.is_trace_enabled", lambda: False,
    )
    failure = {
        "error": "Error code: 402 - Insufficient Balance (request_id: internal)",
        "success": False,
    }
    monkeypatch.setattr(TraderAgent, "execute", lambda self, state: {
        "trader_investment_plan": failure,
    })
    adapter = TraderV2.__new__(TraderV2)
    result = adapter.execute({
        "node_config": {"research_brief": True},
        "fundamentals_report": "财报证据",
        "market_report": {"success": False, "error": "timeout"},
    })
    brief = result["trader_investment_plan"]
    assert brief["brief_status"] == "degraded"
    assert "余额不足" in brief["content"]
    assert "基本面：已有报告" in brief["content"]
    assert "行情：待核" in brief["content"]
    assert "request_id" not in brief["content"]
    assert adapter.execute({})["trader_investment_plan"] == failure
