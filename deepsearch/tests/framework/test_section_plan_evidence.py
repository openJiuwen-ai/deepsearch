# -*- coding: UTF-8 -*-
"""Verify the evidence passed from the section planner to the writer."""
from unittest.mock import AsyncMock, Mock

import pytest

from openjiuwen_deepsearch.algorithm.query_understanding import planner
from openjiuwen_deepsearch.algorithm.query_understanding.material_processing import (
    resolve_material_evidence,
)
from openjiuwen_deepsearch.framework.openjiuwen.agent.reasoning_writing_graph import (
    editor_team_nodes as nodes,
)
from openjiuwen_deepsearch.utils.constants_utils.node_constants import NodeId


def _response(completed, material_ids=()):
    args = {
        "title": "潜在需求与消费决策逻辑", "language": "zh-CN", "thought": "",
        "is_research_completed": completed, "use_material_ids": list(material_ids),
        "steps": [] if completed else [
            {"type": "info_collecting", "title": "消费决策", "description": "检索消费决策相关调查"},
        ],
    }
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": "plan-1", "name": "generate_plan", "args": args},
    ]}


@pytest.fixture
def section(monkeypatch):
    state = {
        "section_context.section_idx": "4", "section_context.messages": [],
        "section_context.language": "zh-CN", "section_context.plan_executed_num": 0,
        "section_context.collected_doc_num": 0, "section_context.history_plans": [],
        "section_context.warning_infos": [], "section_context.exception_infos": [],
        "config.planner_max_retry_num": 2, "config.workflow_max_plan_executed_num": 2,
        "config.planner_max_step_num": 2, "config.llm_config": {"general": {"model_name": "basic"}},
        "config.llm_config.general.model_name": "basic",
    }
    session = Mock()
    session.get_global_state.side_effect = state.get
    session.update_global_state.side_effect = state.update
    invoke = AsyncMock()
    monkeypatch.setattr(planner, "ainvoke_llm_with_stats", invoke)
    monkeypatch.setattr(planner, "llm_context", Mock(get=lambda: {"basic": Mock()}))
    monkeypatch.setattr(nodes, "custom_stream_output", AsyncMock())
    monkeypatch.setattr(nodes, "add_debug_log_wrapper", Mock())
    return state, session, invoke


@pytest.mark.asyncio
@pytest.mark.parametrize("summary, expected", [("   ", NodeId.INFO_COLLECTOR), ("已有研究结论", NodeId.SUB_REPORTER)])
async def test_section_retries_before_writing_without_evidence(section, summary, expected):
    state, session, invoke = section
    state["section_context.sub_report_background_knowledge"] = [{"content_summary": summary}]
    invoke.side_effect = [_response(True), _response(False)]
    result = await nodes.ResearchPlanReasoningNode()._do_invoke({}, session, None)

    assert result["next_node"] == expected.value
    assert invoke.await_count == (1 if summary.strip() else 2)
    assert state["section_context.plan_executed_num"] == 1
    assert not state["section_context.exception_infos"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["bound", "selected", "history", "empty", "unselected"])
async def test_section_only_accepts_material_available_to_writer(section, source):
    state, session, invoke = section
    state["section_context.material_analysis"] = {"items": [{
        "material_id": "M1", "summary_kind": "summary", "summary": " " if source == "empty" else "用户访谈",
    }]}
    if source == "bound":
        state["section_context.material_bindings"] = [{"material_id": "M1"}]
    if source == "history":
        state["section_context.history_plans"] = [{"use_material_ids": ["M1"]}]
    invoke.side_effect = [_response(True, ["M1"] if source in ("selected", "empty") else []), _response(False)]
    result = await nodes.ResearchPlanReasoningNode()._do_invoke({}, session, None)

    if source in ("empty", "unselected"):
        assert result["next_node"] == NodeId.INFO_COLLECTOR.value
        return
    assert result["next_node"] == NodeId.SUB_REPORTER.value
    writer_inputs = nodes.SubReporterNode()._pre_handle({}, session, None)
    assert [item["material_id"] for item in resolve_material_evidence(writer_inputs)] == ["M1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", ["none", "documents", "background"])
@pytest.mark.parametrize("summary, expected", [("   ", NodeId.INFO_COLLECTOR), ("用户访谈", NodeId.SUB_REPORTER)])
async def test_material_first_requires_usable_content_to_skip_collection(section, summary, expected, existing):
    state, session, invoke = section
    if existing == "documents":
        state["section_context.collected_doc_num"] = 1
        state["section_context.plan_executed_num"] = 1
    elif existing == "background":
        state["section_context.sub_report_background_knowledge"] = [{"content_summary": "已有研究结论"}]
    state["section_context.material_usage_mode"] = "required"
    state["section_context.material_bindings"] = [{"material_id": "M1", "claims_to_use": "购买动机"}]
    state["section_context.material_analysis"] = {
        "items": [{"material_id": "M1", "summary_kind": "summary", "summary": summary}],
        "relevance_map": [{"material_id": "M1", "relevance": "direct"}],
    }
    node = nodes.ResearchPlanReasoningNode()
    inputs = node._pre_handle({}, session, None)
    assert inputs["evidence_material_ids"] == (["M1"] if summary.strip() else [])
    assert inputs["has_writing_evidence"] == (existing != "none")
    assert inputs["material_coverage_sufficient"] == bool(summary.strip())
    assert ("material content unavailable" in inputs["section_material_coverage_text"]) == (not summary.strip())
    invoke.return_value = _response(False)
    result = await node._do_invoke({}, session, None)

    assert result["next_node"] == expected.value
    assert bool(state["section_context.current_plan"].steps) == (expected == NodeId.INFO_COLLECTOR)


@pytest.mark.asyncio
async def test_collected_documents_allow_completion_with_unusable_bound_material(section):
    state, session, invoke = section
    state["section_context.collected_doc_num"] = 1
    state["section_context.plan_executed_num"] = 1
    state["section_context.material_bindings"] = [{"material_id": "M1"}]
    state["section_context.material_analysis"] = {
        "items": [{"material_id": "M1", "summary_kind": "summary", "summary": "   "}],
    }
    invoke.return_value = _response(True, ["M1"])
    result = await nodes.ResearchPlanReasoningNode()._do_invoke({}, session, None)

    assert result["next_node"] == NodeId.SUB_REPORTER.value
    assert invoke.await_count == 1
    assert state["section_context.current_plan"].use_material_ids == ["M1"]
    assert not state["section_context.warning_infos"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, completed, selected, expected", [
    ("required", False, ["M1"], ["M1", "M2"]),
    ("required", True, ["M1"], ["M1", "M2"]),
    ("required", False, [], ["M1", "M2"]),
    ("supplementary", True, ["M1"], ["M1"]),
])
async def test_writer_receives_materials_used_to_skip_collection(section, mode, completed, selected, expected):
    state, session, invoke = section
    ids = ["M1", "M2"]
    state["section_context.material_usage_mode"] = mode
    state["section_context.material_bindings"] = [
        {"material_id": mid, "claims_to_use": f"结论 {mid}"} for mid in ids
    ]
    state["section_context.material_analysis"] = {
        "items": [{"material_id": mid, "summary_kind": "summary", "summary": f"证据 {mid}"} for mid in ids],
        "relevance_map": [{"material_id": mid, "relevance": "direct"} for mid in ids],
    }
    invoke.return_value = _response(completed, selected)
    result = await nodes.ResearchPlanReasoningNode()._do_invoke({}, session, None)

    assert result["next_node"] == NodeId.SUB_REPORTER.value
    plan = state["section_context.current_plan"]
    assert plan.is_research_completed and not plan.steps
    assert plan.use_material_ids == expected
    writer_inputs = nodes.SubReporterNode()._pre_handle({}, session, None)
    assert [item["material_id"] for item in resolve_material_evidence(writer_inputs)] == expected


@pytest.mark.asyncio
async def test_no_evidence_after_retries_ends_section_before_writing(section):
    state, session, invoke = section
    invoke.return_value = _response(True)
    result = await nodes.ResearchPlanReasoningNode()._do_invoke({}, session, None)

    assert invoke.await_count == 2
    assert result["next_node"] == NodeId.END.value
    assert state["section_context.current_plan"] is None
    assert state["section_context.exception_infos"]
