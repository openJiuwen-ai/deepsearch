# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import logging
import uuid
from typing import Type

from openjiuwen.core.context_engine.base import ModelContext
from openjiuwen.core.graph.executable import Input, Output
from openjiuwen.core.session.node import Session
from openjiuwen.core.workflow.components.flow.end_comp import End
from openjiuwen.core.workflow.components.flow.start_comp import Start
from openjiuwen.core.workflow.components.flow.workflow_comp import SUB_WORKFLOW_COMPONENT
from openjiuwen.core.workflow.workflow import Workflow

from openjiuwen_deepsearch.algorithm.query_understanding.material_processing import (
    build_section_material_coverage,
    build_material_evidence_items,
    build_material_prompt_context,
    extract_material_ids,
    format_section_material_bindings,
    restore_material_analysis,
)
from openjiuwen_deepsearch.algorithm.query_understanding.planner import Planner, PlannerConfig
from openjiuwen_deepsearch.algorithm.report.config import ReportStyle, ReportFormat
from openjiuwen_deepsearch.algorithm.report.doc_prefilter import deduplicate_doc_infos
from openjiuwen_deepsearch.algorithm.report.report import Reporter
from openjiuwen_deepsearch.algorithm.source_trace.source_tracer import SourceTracer
from openjiuwen_deepsearch.common.common_constants import CHINESE
from openjiuwen_deepsearch.common.status_code import StatusCode, format_exception_info
from openjiuwen_deepsearch.framework.openjiuwen.agent.base_node import BaseNode, init_router
from openjiuwen_deepsearch.framework.openjiuwen.agent.collector_graph.collector_execution_service import (
    CollectorExecutionService,
    CollectorRunPlanConfig,
)
from openjiuwen_deepsearch.framework.openjiuwen.agent.reasoning_writing_graph.section_context import SectionContext
from openjiuwen_deepsearch.framework.openjiuwen.agent.search_context import (
    SubReportContent,
    build_research_intent_prompt_context,
    build_section_local_contract_prompt_context,
)
from openjiuwen_deepsearch.framework.openjiuwen.llm.llm_adapter import adapt_llm_model_name
from openjiuwen_deepsearch.utils.common_utils.llm_utils import messages_to_json
from openjiuwen_deepsearch.utils.common_utils.stream_utils import custom_stream_output
from openjiuwen_deepsearch.utils.constants_utils.node_constants import AgentLlmName, NodeId
from openjiuwen_deepsearch.utils.constants_utils.session_contextvars import session_context
from openjiuwen_deepsearch.utils.debug_utils.node_debug import add_debug_log_wrapper, NodeType, NodeDebugData
from openjiuwen_deepsearch.utils.log_utils.log_manager import LogManager

logger = logging.getLogger(__name__)


def _collect_doc_infos(history_plans) -> list:
    doc_infos: list = []
    for plan_idx, plan in enumerate(history_plans or []):
        steps = plan.steps if hasattr(plan, "steps") else plan.get("steps", [])
        for step_idx, step in enumerate(steps):
            retrieval_queries = (
                step.retrieval_queries
                if hasattr(step, "retrieval_queries")
                else step.get("retrieval_queries", [])
            )
            step_task = step.title if hasattr(step, "title") else step.get("title", "")
            step_id = step.id if hasattr(step, "id") else step.get("id", "")
            for query in retrieval_queries:
                query_doc_infos = query.doc_infos if hasattr(query, "doc_infos") else query.get("doc_infos", [])
                for doc_info in query_doc_infos:
                    if not isinstance(doc_info, dict):
                        continue
                    enriched_doc_info = doc_info.copy()
                    enriched_doc_info["plan_idx"] = plan_idx
                    enriched_doc_info["step_idx"] = step_idx
                    enriched_doc_info["step_task"] = step_task
                    if step_id:
                        enriched_doc_info["step_id"] = step_id
                    doc_infos.append(enriched_doc_info)
    return deduplicate_doc_infos(doc_infos)


def _plan_material_ids(plans) -> list[str]:
    ids = []
    for plan in plans:
        plan_ids = plan.get("use_material_ids") if isinstance(plan, dict) else getattr(plan, "use_material_ids", None)
        if isinstance(plan_ids, list):
            ids.extend(mid for mid in plan_ids if isinstance(mid, str) and mid)
    return ids


def _collect_step_summaries(history_plans) -> list:
    """Collect step-level summaries (description, step_result, evaluation) from history_plans.

    Used by rationale generation to ground rationales in actual collected information.
    Filters out steps with no step_result or evaluation to avoid injecting empty noise.
    """
    summaries: list = []
    for plan_idx, plan in enumerate(history_plans or []):
        steps = plan.steps if hasattr(plan, "steps") else plan.get("steps", [])
        for step_idx, step in enumerate(steps):
            description = step.description if hasattr(step, "description") else step.get("description", "")
            step_result = step.step_result if hasattr(step, "step_result") else step.get("step_result", "")
            evaluation = step.evaluation if hasattr(step, "evaluation") else step.get("evaluation", "")
            title = step.title if hasattr(step, "title") else step.get("title", "")
            # Skip steps with no collected information (non-INFO_COLLECTING or unexecuted steps)
            if not step_result and not evaluation:
                continue
            summaries.append({
                "plan_idx": plan_idx,
                "step_idx": step_idx,
                "title": title or "",
                "description": description or "",
                "step_result": step_result or "",
                "evaluation": evaluation or "",
            })
    return summaries


class SectionStartNode(Start):
    """
    起始节点，初始化inputs到子图session的section_state中
    """

    async def invoke(self, inputs: Input, session: Session, context: ModelContext) -> Output:
        """执行起始节点"""
        section_idx = inputs.get("section_idx", '1')
        self.log_prefix = f"section_idx: {section_idx} | [{self.__class__.__name__}] "
        logger.info(f"{self.log_prefix} Start {self.__class__.__name__}.")

        # 初始化section_context
        history_plans = inputs.get("history_plans") or []
        # 从 history_plans 中统计已收集的 doc_info 数量
        collected_doc_num = 0
        for plan in history_plans:
            steps = plan.steps if hasattr(plan, "steps") else plan.get("steps", [])
            for step in steps:
                queries = (
                    step.retrieval_queries
                    if hasattr(step, "retrieval_queries")
                    else step.get("retrieval_queries", [])
                ) or []
                for query in queries:
                    doc_infos = (
                        query.doc_infos
                        if hasattr(query, "doc_infos")
                        else query.get("doc_infos", [])
                    ) or []
                    collected_doc_num += len(doc_infos)

        section_context = SectionContext(
            original_query=inputs.get("original_query", ""),
            language=inputs.get("language", "zh-CN"),
            messages=inputs.get("messages", []),
            section_idx=inputs.get("section_idx", '1'),
            current_outline=inputs.get("current_outline", ""),
            report_task=inputs.get("report_task"),
            section_task=inputs.get("section_task", ""),
            section_description=inputs.get("section_description", ""),
            section_format_requirements=inputs.get("section_format_requirements", []),
            section_iscore=inputs.get("section_iscore", False),
            report_template=inputs.get("report_template", ""),
            session_id=inputs.get("session_id", ""),
            report_type_policy=inputs.get("report_type_policy") or {},
            research_intent=inputs.get("research_intent") or {},
            section_local_contract=inputs.get("section_local_contract") or {},
            material_analysis=inputs.get("material_analysis"),
            material_bindings=inputs.get("material_bindings") or [],
            bound_material_ids=inputs.get("bound_material_ids") or [],
            material_usage_mode=inputs.get("material_usage_mode", "none"),
            history_plans=history_plans,
            collected_doc_num=collected_doc_num,
        )
        config = inputs.get("config")
        session.update_global_state({"section_context": section_context.model_dump(),
                                     "config": config})

        logger.info(f"{self.log_prefix} End {self.__class__.__name__}.")

        return inputs


class BasePlanReasoningNode(BaseNode):

    def __init__(self):
        super().__init__()
        self.prompt: str = "planner"
        self.planner_class: Type[Planner] = Planner  # 默认planner类
        self.log_prefix = ""

    def _pre_handle(self, inputs: Input, session: Session, context: ModelContext):
        # 获取搜索规划在运行上下文中所需信息
        section_idx = session.get_global_state("section_context.section_idx") or 1
        self.log_prefix = f"section_idx: {section_idx} | [{self.__class__.__name__}] "
        logger.info(f"{self.log_prefix} | Start {self.__class__.__name__}")
        # 封装入参
        rtp = session.get_global_state("section_context.report_type_policy") or {}
        research_intent = session.get_global_state("section_context.research_intent") or {}
        section_local_contract = session.get_global_state("section_context.section_local_contract") or {}
        current_inputs = {
            "original_query": session.get_global_state("section_context.original_query") or "",
            "query": (
                session.get_global_state("section_context.section_task")
                or session.get_global_state("section_context.original_query")
                or ""
            ),
            "report_task": session.get_global_state("section_context.report_task") or "",
            "section_task": session.get_global_state("section_context.section_task") or "",
            "section_description": session.get_global_state(
                "section_context.section_description"
            ) or "",
            "section_idx": section_idx,
            "language": session.get_global_state("section_context.language"),
            "messages": session.get_global_state("section_context.messages"),
            "plan_executed_num": session.get_global_state("section_context.plan_executed_num"),
            "max_step_num": session.get_global_state("config.planner_max_step_num"),
            "max_retry_num": session.get_global_state("config.planner_max_retry_num"),
            "max_plan_executed_num": session.get_global_state("config.workflow_max_plan_executed_num"),
            "collected_doc_num": session.get_global_state("section_context.collected_doc_num"),
            "warning_infos": session.get_global_state("section_context.warning_infos"),
            "exception_infos": session.get_global_state("section_context.exception_infos"),
            "agent_name": AgentLlmName.PLAN_REASONING.value,
            "llm_model_name": adapt_llm_model_name(session, NodeId.PLAN_REASONING.value),
            "api_tools_config": session.get_global_state("config.api_tools_config") or {},
            "report_type": rtp.get("report_type", "professional"),
            "require_summary_first": rtp.get("require_summary_first", False),
            "require_methodology_and_risk": rtp.get("require_methodology_and_risk", False),
            "audience_role": research_intent.get("audience_role", ""),
            "tone": research_intent.get("tone", ""),
            "section_local_contract": section_local_contract,
        }
        current_inputs.update(
            build_section_local_contract_prompt_context(section_local_contract)
        )
        # Pass global research intent (task_type, comparison_targets, required_dimensions)
        # so the planner can generate search steps that contribute evidence toward global objectives.
        current_inputs.update(
            build_research_intent_prompt_context(research_intent)
        )
        # 注入已在 IntentRecognition 节点完成筛选的素材清单。
        material_analysis = restore_material_analysis(
            session.get_global_state("section_context.material_analysis")
        )
        material_context = build_material_prompt_context(
            material_analysis,
            include_analysis=False,
        )
        if material_context.get("has_materials"):
            current_inputs.update(material_context)
            # 供 generate_plan 工具 schema 生成 use_material_ids 字段及其合法性校验
            binding_ids = [
                binding.get("material_id")
                for binding in session.get_global_state("section_context.material_bindings") or []
                if isinstance(binding, dict) and binding.get("material_id")
            ]
            bound_ids = session.get_global_state("section_context.bound_material_ids") or binding_ids
            bound_ids = list(dict.fromkeys(bound_ids))
            current_inputs["use_material_ids"] = bound_ids or extract_material_ids(material_context)
            current_inputs["bound_material_ids"] = bound_ids
            bindings = session.get_global_state("section_context.material_bindings") or []
            coverage = build_section_material_coverage(material_analysis, bindings)
            current_inputs["section_material_bindings_text"] = format_section_material_bindings(
                bindings, bound_ids or None
            )
            current_inputs["section_material_coverage_text"] = coverage["text"]
            current_inputs["material_coverage_sufficient"] = coverage["is_sufficient"]
            current_inputs["material_usage_mode"] = (
                session.get_global_state("section_context.material_usage_mode") or "supplementary"
            )
            current_inputs["material_first"] = current_inputs["material_usage_mode"] == "required"
            bound_evidence = build_material_evidence_items(material_analysis, bound_ids)
            current_inputs["bound_materials_analysis_text"] = "\n\n".join(
                f"[{item['material_id']}] {item['title']}\n{item['original_content'][:1200]}"
                for item in bound_evidence
            )
        return current_inputs

    async def _do_invoke(self, inputs: Input, session: Session, context: ModelContext) -> Output:
        session_context.set(session)
        current_input = self._pre_handle(inputs, session, context)
        logger.info(f"{self.log_prefix}current input: {'*' if LogManager.is_sensitive() else current_input}")

        # 最大plan次数
        max_plan_executed_num = current_input.get("max_plan_executed_num", 3)
        # 已经执行次数
        plan_executed_num = current_input.get("plan_executed_num", 0)
        logger.info(f"{self.log_prefix}current plan executed num = {plan_executed_num}")
        # Section收集的信息数量
        collected_doc_num = current_input.get("collected_doc_num", 0)

        # 达到最大次数
        if plan_executed_num >= max_plan_executed_num:
            limited_msg = f"Plan reasoning reached the max_plan_executed_num = {max_plan_executed_num} set."
            if self.prompt == "dep_driving_planner":
                return dict(next_node=NodeId.END.value)
            if collected_doc_num > 0:
                # 已收集到信息，跳转子报告撰写
                next_node = NodeId.SUB_REPORTER.value
                logger.info(f"{self.log_prefix} {limited_msg} "
                            f"Section have collected doc_infos_num = {collected_doc_num} infos, go to {next_node}.")
                logger.info(f"{self.log_prefix} End {self.__class__.__name__}.")
            else:
                # 未收集到信息，跳转到End结束工作流
                next_node = NodeId.END.value
                error_msg = format_exception_info(
                    StatusCode.SECTION_INFOS_EMPTY, limited_msg, prefix=self.log_prefix
                )
                _handle_warning_exception_info(session, added_warning=error_msg, added_exception=error_msg)
                logger.info(f"{self.log_prefix} End {self.__class__.__name__}.")
            return dict(next_node=next_node)

        # 初始化planner（动态选择Planner）
        planner = self.planner_class(
            PlannerConfig(
                prompt=self.prompt,
                max_retry_num=current_input.get("max_retry_num", 2),
                llm_model_name=current_input.get("llm_model_name")
            )
        )

        # 执行planner
        planner_result = await planner.generate_plan(current_input)

        # For an explicit material-first request, a complete deterministic
        # coverage review is sufficient evidence.  Do not spend web budget
        # merely because the planner defaults to further collection.
        should_skip_web = planner_result.plan_success and planner_result.plan is not None
        if should_skip_web:
            should_skip_web = bool(
                current_input.get("material_first")
                and current_input.get("material_coverage_sufficient")
            )
        if should_skip_web:
            plan = planner_result.plan
            plan.is_research_completed = True
            plan.steps = []
            # 覆盖判定依赖全部绑定素材，跳过检索时写作也需要这些证据。
            bound_ids = current_input.get("bound_material_ids") or []
            plan.use_material_ids = list(dict.fromkeys([*plan.use_material_ids, *bound_ids]))

        # 手动流式输出plan结果
        if planner_result.plan_success:
            plan = planner_result.plan
            stream_meta = {"plan_idx": str(plan_executed_num + 1)}
            await custom_stream_output(session, str(uuid.uuid4()), plan.model_dump_json(), NodeId.PLAN_REASONING.value,
                                       stream_meta)

        # 封装算法结果
        algorithm_output = dict(
            success=planner_result.plan_success,
            plan=planner_result.plan,
            response_messages=planner_result.response_messages,
            error_msg=planner_result.error_msg,
            extra_body=planner_result.extra_body,
        )

        result = self._post_handle(inputs, algorithm_output, session, context)
        logger.info(f"{self.log_prefix}End {self.__class__.__name__}.")
        return result

    def _post_handle(self, inputs: Input, algorithm_output: dict, session: Session, context: ModelContext):
        plan_executed_num = session.get_global_state("section_context.plan_executed_num") + 1
        messages = session.get_global_state("section_context.messages")
        plan = algorithm_output.get("plan")
        plan_success = algorithm_output.get("success", False)
        response_messages = algorithm_output.get("response_messages")
        error_detail = algorithm_output.get('error_msg')

        log_prefix = f"{self.log_prefix} plan_executed_num = {plan_executed_num}"
        if plan_success and plan:
            plan.id = f"{plan_executed_num}"
            if not plan.is_research_completed:
                next_node = NodeId.INFO_COLLECTOR.value
                logger.info(
                    f"{log_prefix} Research not completed, go to {next_node}")
            else:
                next_node = NodeId.END.value
                logger.info(
                    f"{log_prefix} Research completed, go to {next_node}")
        else:
            error_msg = error_detail or format_exception_info(
                StatusCode.PLANNER_GENERATE_ERROR, prefix=log_prefix
            )
            _handle_warning_exception_info(session, added_warning=error_msg, added_exception=error_msg)
            next_node = NodeId.END.value

        # 运行上下文中添加规划结果
        session.update_global_state({
            "section_context.current_plan": plan,
            "section_context.messages": messages + response_messages,
            "section_context.plan_executed_num": plan_executed_num,
        })
        logger.info(f"{log_prefix} End {self.__class__.__name__}.")

        return dict(next_node=next_node)


class ResearchPlanReasoningNode(BasePlanReasoningNode):

    def __init__(self):
        super().__init__()
        self.prompt = "planner"
        self.log_prefix = ""

    def _pre_handle(self, inputs: Input, session: Session, context: ModelContext):
        current_inputs = super()._pre_handle(inputs, session, context)
        section_idx = session.get_global_state("section_context.section_idx") or 0
        current_inputs["section_idx"] = section_idx
        # 完成计划不会进入采集节点，历史证据和本轮可引用的素材需分别校验。
        background = session.get_global_state("section_context.sub_report_background_knowledge") or []
        has_evidence = bool(current_inputs["collected_doc_num"]) or Reporter.has_usable_background_knowledge(background)
        if current_inputs.get("has_materials"):
            analysis = restore_material_analysis(session.get_global_state("section_context.material_analysis"))
            evidence_ids = [
                item["material_id"] for item in build_material_evidence_items(analysis) if item["material_id"]
            ]
            current_inputs["evidence_material_ids"] = evidence_ids
            # 素材优先模式还会在规划后跳过检索，确保绑定的素材均有可用正文。
            if current_inputs["material_coverage_sufficient"]:
                current_inputs["material_coverage_sufficient"] = all(
                    mid in evidence_ids for mid in current_inputs["bound_material_ids"]
                )
            if not has_evidence:
                history_ids = _plan_material_ids(session.get_global_state("section_context.history_plans") or [])
                has_evidence = any(mid in evidence_ids for mid in history_ids)
        current_inputs["has_writing_evidence"] = has_evidence
        self.log_prefix = f"section_idx: {section_idx} | [{self.__class__.__name__}] "
        return current_inputs

    async def _do_invoke(self, inputs: Input, session: Session, context: ModelContext) -> Output:
        result = await super()._do_invoke(inputs, session, context)
        return result

    def _post_handle(self, inputs: Input, algorithm_output: dict, session: Session, context: ModelContext):
        plan_executed_num = session.get_global_state("section_context.plan_executed_num") + 1
        collected_doc_num = session.get_global_state("section_context.collected_doc_num")
        messages = session.get_global_state("section_context.messages")
        plan = algorithm_output.get("plan")
        response_messages = algorithm_output.get("response_messages")
        plan_success = algorithm_output.get("success", False)

        log_prefix = f"{self.log_prefix} plan_executed_num = {plan_executed_num}"
        # 1. plan生成成功时
        if plan_success and plan:
            plan.id = f"{plan_executed_num}"
            debug_info = messages_to_json(response_messages)
            if not plan.is_research_completed:
                # 信息不充足
                next_node = NodeId.INFO_COLLECTOR.value
                logger.info(
                    f"{log_prefix} Research not completed, go to {next_node}")
            else:
                # 信息充足
                next_node = NodeId.SUB_REPORTER.value
                logger.info(
                    f"{log_prefix} Research completed, go to {next_node}")
        # 2. plan生成失败时
        else:
            debug_info = algorithm_output.get("error_msg")
            failed_info = debug_info or format_exception_info(
                StatusCode.PLANNER_GENERATE_ERROR, prefix=log_prefix
            )
            if collected_doc_num > 0:
                # 已经收集到信息
                _handle_warning_exception_info(session, added_warning=failed_info)
                next_node = NodeId.SUB_REPORTER.value
                logger.info(f"{log_prefix} Section have collected {collected_doc_num} infos, go to {next_node}")
            else:
                # 未收集到信息
                _handle_warning_exception_info(session, added_warning=failed_info, added_exception=failed_info)
                error_msg = format_exception_info(
                    StatusCode.SECTION_INFOS_EMPTY, failed_info, prefix=log_prefix
                )
                _handle_warning_exception_info(session, added_warning=error_msg, added_exception=error_msg)
                next_node = NodeId.END.value

        # 添加ResearchPlanReasoningNode debug日志
        add_debug_log_wrapper(session, NodeDebugData(NodeId.PLAN_REASONING.value, 0, NodeType.SUB.value,
                              output_content=debug_info))

        # 运行上下文中添加规划结果
        session.update_global_state({
            "section_context.current_plan": plan,
            "section_context.messages": messages + response_messages,
            "section_context.plan_executed_num": plan_executed_num
        })

        logger.info(f"{self.log_prefix} End {self.__class__.__name__}.")
        return dict(next_node=next_node)


class SubReporterNode(BaseNode):

    def __init__(self):
        super().__init__()
        self.log_prefix = ""

    def _pre_handle(self, inputs: Input, session: Session, context: ModelContext):
        section_idx = session.get_global_state("section_context.section_idx") or "1"
        self.log_prefix = f"section_idx: {section_idx} | [{self.__class__.__name__}] "
        logger.info(f"{self.log_prefix} Start [{self.__class__.__name__}].")

        rtp = session.get_global_state("section_context.report_type_policy") or {}
        research_intent = session.get_global_state("section_context.research_intent") or {}
        section_local_contract = session.get_global_state("section_context.section_local_contract") or {}
        # 直接进入写作的完成计划尚未追加到 history_plans，保留其声明的素材。
        history = session.get_global_state("section_context.history_plans") or []
        current_plan = session.get_global_state("section_context.current_plan")
        use_material_ids = _plan_material_ids([*history, current_plan])
        if not use_material_ids:
            use_material_ids.extend(
                binding.get("material_id")
                for binding in session.get_global_state("section_context.material_bindings") or []
                if isinstance(binding, dict) and binding.get("material_id")
            )
        use_material_ids = list(dict.fromkeys(use_material_ids))

        return dict(
            thread_id=session.get_global_state("section_context.session_id"),
            has_template=bool(session.get_global_state("section_context.report_template")),
            language=session.get_global_state("section_context.language") or CHINESE,
            report_template=session.get_global_state("section_context.report_template"),
            report_format=session.get_global_state("section_context.report_format") or ReportFormat.MARKDOWN,
            report_style=session.get_global_state("config.report_style") or ReportStyle.SCHOLARLY.value,
            section_idx=section_idx,  # 章节序号,
            original_query=session.get_global_state("section_context.original_query") or "",
            report_task=session.get_global_state("section_context.report_task"),  # 总报告标题
            section_task=session.get_global_state("section_context.section_task"),  # 当前章节标题
            section_iscore=session.get_global_state("section_context.section_iscore") or False,  # 是否核心章节
            section_description=session.get_global_state("section_context.section_description"),  # 章节描述
            section_format_requirements=session.get_global_state(
                "section_context.section_format_requirements"
            ) or [],
            passages=_collect_doc_infos(session.get_global_state("section_context.history_plans")),
            step_summaries=_collect_step_summaries(session.get_global_state("section_context.history_plans")),
            current_outline=session.get_global_state("section_context.current_outline")
            if session.get_global_state("section_context.current_outline") else "",
            max_generate_retry_num=session.get_global_state("config.report_max_generate_retry_num") or 3,
            classify_doc_infos_res_top_k_num=session.get_global_state(
                "config.sub_report_classify_doc_infos_res_top_k_num") or 15,
            professional_report_adaptive_rationales=bool(
                session.get_global_state(
                    "config.professional_report_adaptive_rationales"
                )
            ),
            llm_model_name=adapt_llm_model_name(session, NodeId.SUB_REPORTER.value),
            sub_report_background_knowledge=session.get_global_state(
                "section_context.sub_report_background_knowledge") or [],
            visualization_enable=session.get_global_state("config.visualization_enable"),
            # 会话缺键时 get_global_state 返回 None，归一回默认开启，
            # 避免消费端 .get(key, True) 命中键存在值 None 而误关闭。
            coverage_rule_block_enable=(
                True
                if session.get_global_state("config.coverage_rule_block_enable") is None
                else bool(session.get_global_state("config.coverage_rule_block_enable"))
            ),
            # 禁引约束总开关，默认关（缺键时也按关处理）
            exclusion_constraint_enable=bool(
                session.get_global_state("config.exclusion_constraint_enable")
            ),
            report_type=rtp.get("report_type", "professional"),
            paragraph_style=rtp.get("paragraph_style", "detailed"),
            require_summary_first=rtp.get("require_summary_first", False),
            require_methodology_and_risk=rtp.get("require_methodology_and_risk", False),
            audience_role=research_intent.get("audience_role", ""),
            tone=research_intent.get("tone", ""),
            research_intent=research_intent,
            section_local_contract=section_local_contract,
            use_material_ids=use_material_ids,
            material_bindings=session.get_global_state("section_context.material_bindings") or [],
            material_analysis=session.get_global_state("section_context.material_analysis"),
        )

    async def _do_invoke(self, inputs: Input, session: Session, context: ModelContext) -> Output:
        session_context.set(session)
        updating_state = self._pre_handle(inputs, session, context)
        logger.info(f"{self.log_prefix} current node inputs is "
                    f"{'*' if LogManager.is_sensitive() else updating_state.get('current_outline')}")

        reporter = Reporter(updating_state.get('llm_model_name'))
        try:
            success, msg, sub_report_content, classified_content = await reporter.generate_sub_report(updating_state)
        except (TypeError, ValueError, AttributeError, KeyError) as e:
            # Last-resort guard: LLM-returned data may contain unexpected types
            # that escape inner try/except blocks. Fail this section gracefully
            # instead of crashing the entire session.
            logger.error(
                f"{self.log_prefix} generate_sub_report raised {type(e).__name__}: {e}. "
                f"Section will be marked as failed.",
                exc_info=True,
            )
            success, msg, sub_report_content, classified_content = (
                False,
                format_exception_info(StatusCode.SUB_REPORT_GENERATE_ERROR, e),
                "", [],
            )

        algorithm_output = dict(success=success, msg=msg,
                                classified_content=classified_content,
                                sub_report_content=sub_report_content,
                                doc_selection_debug=updating_state.get("doc_selection_debug"))
        updating_state.update(algorithm_output)

        return self._post_handle(inputs, updating_state, session, context)

    def _post_handle(self, inputs: Input, algorithm_output: dict, session: Session, context: ModelContext):
        passages = algorithm_output.get("passages") or []
        detail_msg = (
            f"{algorithm_output.get('msg')}, passages_num:{len(passages)}, "
            f"classified_content_num:{len(algorithm_output.get('classified_content', []))}"
        )
        if algorithm_output.get("success") and algorithm_output.get("sub_report_content"):
            next_node = NodeId.SUB_SOURCE_TRACER.value
            logger.info(f"{self.log_prefix} Success to generate sub_report, detail: {detail_msg}, go to {next_node}")
        else:
            msg = algorithm_output.get("msg", "")
            if msg.startswith(f"[{StatusCode.SUB_REPORT_GENERATE_ERROR.code}]"):
                error_msg = msg
            else:
                error_msg = format_exception_info(
                    StatusCode.SUB_REPORT_GENERATE_ERROR, detail_msg, prefix=self.log_prefix
                )
            _handle_warning_exception_info(session, added_warning=error_msg, added_exception=error_msg)
            next_node = NodeId.END.value

        sub_report_debug_info_input = dict(
            section_idx=algorithm_output.get("section_idx"),
            report_task=algorithm_output.get("report_task"),
            section_task=algorithm_output.get("section_task"),
            passages=passages,
        )
        sub_report_content = SubReportContent(
            classified_content=algorithm_output.get("classified_content", []),
            sub_report_content_text=algorithm_output.get("sub_report_content", ""),
            sub_report_content_summary=algorithm_output.get("sub_report_summary", ""),
            sub_report_chapter_sidecar=algorithm_output.get("sub_report_chapter_sidecar"),
        )
        sidecar_warning = algorithm_output.get("sub_report_sidecar_warning", "")
        if sidecar_warning:
            _handle_warning_exception_info(session, added_warning=sidecar_warning)
        sub_report_debug_info_output = sub_report_content.model_dump()
        # 添加SubReporterNode debug日志
        add_debug_log_wrapper(session, NodeDebugData(NodeId.SUB_REPORTER.value, 0, NodeType.SUB.value,
                              input_content=str(sub_report_debug_info_input).replace("\\n", "\n"),
                              output_content=str(sub_report_debug_info_output).replace("\\n", "\n")))

        # 更新上下文子报告内容信息
        session.update_global_state({"section_context.sub_report_content": sub_report_content})
        # 更新上下文文档选择调试信息
        doc_selection_debug = algorithm_output.get("doc_selection_debug")
        if doc_selection_debug:
            session.update_global_state({"section_context.doc_selection_debug": doc_selection_debug})

        logger.info(f"{self.log_prefix} End {self.__class__.__name__}.")
        return dict(next_node=next_node)


class SubSourceTracerNode(BaseNode):

    def __init__(self):
        super().__init__()
        self.log_prefix = ""

    def _pre_handle(self, inputs: Input, session: Session, context: ModelContext):
        section_idx = session.get_global_state("section_context.section_idx") or 1
        self.log_prefix = f"section_idx: {section_idx} | [{self.__class__.__name__}] "
        logger.info(f"{self.log_prefix} Start [{self.__class__.__name__}].")
        research_trace_source_switch = session.get_global_state("config.source_tracer_research_trace_source_switch")
        generated_citation_switch = session.get_global_state("config.source_tracer_generated_citation_switch")

        language = session.get_global_state("section_context.language")
        llm_model_name = adapt_llm_model_name(session, NodeId.SUB_SOURCE_TRACER.value)

        # 获取子报告内容
        sub_report_content_obj = session.get_global_state("section_context.sub_report_content")
        if sub_report_content_obj and isinstance(sub_report_content_obj, SubReportContent):
            report = sub_report_content_obj.sub_report_content_text
            classified_content = sub_report_content_obj.classified_content
        else:
            report = ""
            classified_content = []

        cc_count = len(classified_content) if isinstance(classified_content, list) else 0
        cc_sample_keys = (
            sorted(list(classified_content[0].keys()))
            if cc_count > 0 and isinstance(classified_content[0], dict) else None
        )
        logger.info(
            "[TRACE_DIAG] SubSourceTracer _pre_handle: classified_content count=%d, sample_keys=%s",
            cc_count, cc_sample_keys,
        )

        return dict(
            report=report,
            classified_content=classified_content,
            research_trace_source_switch=research_trace_source_switch,
            generated_citation_switch=generated_citation_switch,
            language=language, llm_model_name=llm_model_name, section_idx=section_idx
        )

    def _skip_trace_source_handle(
            self, inputs: Input, session: Session,
            context: ModelContext, current_inputs: dict
    ) -> dict:
        """
        不需要溯源的场景直接跳到后处理
        """
        origin_report = current_inputs.get("report", "")
        algorithm_output = dict(trace_source_datas=[], modified_report=origin_report)
        result = self._post_handle(inputs, algorithm_output, session, context)
        return result

    async def _do_invoke(self, inputs: Input, session: Session, context: ModelContext) -> Output:
        current_inputs = self._pre_handle(inputs, session, context)
        research_trace_source_switch = current_inputs.get("research_trace_source_switch", True)
        generated_citation_switch = current_inputs.get("generated_citation_switch", True)

        if research_trace_source_switch is False:
            logger.info(f"{self.log_prefix} research_trace_source_switch is False, skip trace source.")
            return self._skip_trace_source_handle(inputs, session, context, current_inputs)

        source_tracer = SourceTracer(current_inputs)
        # 细粒度开关关闭时，仍保留原文已有引用，只跳过基于搜索结果生成新增引用。
        if generated_citation_switch is not False:
            # 预检查原文引用覆盖率
            pre_check_result = source_tracer.pre_check_origin_coverage()
            logger.info(f"{self.log_prefix} 溯源预检查结果: "
                        f"need_generate={pre_check_result.get('need_generate')}, "
                        f"origin_count={pre_check_result.get('origin_count')}, "
                        f"total_sentences={pre_check_result.get('total_sentences')}, "
                        f"coverage={pre_check_result.get('coverage'):.4f}, "
                        f"reason={pre_check_result.get('reason')}")

            if pre_check_result.get("need_generate") is False:
                logger.info(f"{self.log_prefix} 原文引用覆盖率达标，跳过新增引用生成。"
                            f"origin_count={pre_check_result.get('origin_count')}, "
                            f"coverage={pre_check_result.get('coverage'):.4f}")
            else:
                await source_tracer.research_trace_source()
        else:
            logger.info(
                f"{self.log_prefix} source_tracer_generated_citation_switch is False, "
                "skip generated citations and keep origin citations only."
            )
        source_tracer_result_dict = source_tracer.add_source_to_report()

        modified_report = source_tracer_result_dict.get("modified_report", "")
        datas = source_tracer_result_dict.get("datas", [])
        algorithm_output = dict(
            modified_report=modified_report,
            trace_source_datas=datas
        )
        result = self._post_handle(inputs, algorithm_output, session, context)
        return result

    def _post_handle(self, inputs: Input, algorithm_output: dict, session: Session, context: ModelContext):
        trace_source_datas = algorithm_output.get("trace_source_datas", [])
        modified_report = algorithm_output.get("modified_report", "")
        bindings = session.get_global_state("section_context.material_bindings") or []
        bound_ids = {
            binding.get("material_id") for binding in bindings
            if isinstance(binding, dict) and binding.get("material_id")
        }
        analysis = restore_material_analysis(session.get_global_state("section_context.material_analysis"))
        if bound_ids and analysis:
            missing_ids = [
                item.material_id for item in analysis.items
                if item.material_id in bound_ids and item.url and item.url not in modified_report
            ]
            if missing_ids:
                warning = "[MATERIAL_CITATION_AUDIT] missing=" + ",".join(missing_ids)
                logger.error("%s %s", self.log_prefix, warning)
                _handle_warning_exception_info(session, added_warning=warning)

        # 获取现有的 sub_report_content 对象并更新
        sub_report_content_obj = session.get_global_state("section_context.sub_report_content")
        if sub_report_content_obj and isinstance(sub_report_content_obj, SubReportContent):
            sub_report_content_obj.sub_report_content_text = modified_report
            sub_report_content_obj.sub_report_trace_source_datas = trace_source_datas
        else:
            # 如果不存在，创建新对象
            sub_report_content_obj = SubReportContent(
                sub_report_content_text=modified_report,
                sub_report_trace_source_datas=trace_source_datas
            )

        session.update_global_state({
            "section_context.sub_report_content": sub_report_content_obj
        })
        next_node = NodeId.END.value
        logger.info(f"{self.log_prefix} End {self.__class__.__name__}.")

        return dict(next_node=next_node)


class InfoCollectorNode(BaseNode):

    def __init__(self):
        self.log_prefix = ""
        super().__init__()

    def graph_invoker(self) -> bool:
        """
        Returns: bool
        """
        return True

    def component_type(self) -> str:
        """
        节点类型
        Returns: str
        """
        return SUB_WORKFLOW_COMPONENT

    def _pre_handle(self, inputs: Input, session: Session, context: ModelContext):
        section_idx = session.get_global_state("section_context.section_idx")
        logger.info(f"section_idx: {section_idx} | [{self.__class__.__name__}] Start {self.__class__.__name__}.")
        language = session.get_global_state("section_context.language")
        messages = session.get_global_state("section_context.messages")
        current_plan = session.get_global_state("section_context.current_plan")
        history_plans = session.get_global_state("section_context.history_plans")
        collected_doc_num = session.get_global_state("section_context.collected_doc_num")
        warning_infos = session.get_global_state("section_context.warning_infos")

        max_search_query_count = session.get_global_state("config.info_collector_max_search_query_count")
        max_research_loops = session.get_global_state("config.info_collector_max_research_loops")
        max_tool_call_turns_per_query = session.get_global_state(
            "config.info_collector_max_tool_call_turns_per_query"
        )

        return dict(messages=messages, current_plan=current_plan, section_idx=section_idx,
                    language=language, max_search_query_count=max_search_query_count,
                    max_research_loops=max_research_loops,
                    max_tool_call_turns_per_query=max_tool_call_turns_per_query,
                    history_plans=history_plans, collected_doc_num=collected_doc_num, warning_infos=warning_infos)

    async def _do_invoke(self, inputs: Input, session: Session, context: ModelContext) -> Output:
        state = self._pre_handle(inputs, session, context)
        current_plan = state.get("current_plan")
        if not current_plan:
            return dict(next_node=NodeId.PLAN_REASONING.value)

        self.log_prefix = (f"section_idx: {state.get('section_idx', 0)} | plan_idx: {current_plan.id} | "
                           f"[{self.__class__.__name__}] |")
        logger.info(f"{self.log_prefix} Current plan is: {'*' if LogManager.is_sensitive() else current_plan}")

        service = CollectorExecutionService()
        execution_result = await service.run_plan(
            plan=current_plan,
            run_config=CollectorRunPlanConfig(
                language=state.get("language", "zh-CN"),
                section_idx=state.get("section_idx", 0),
                max_search_query_count=state.get("max_search_query_count", 5),
                max_research_loops=state.get("max_research_loops", 2),
                max_tool_call_turns_per_query=state.get("max_tool_call_turns_per_query", 2),
            ),
            session=session,
            context=context
        )

        current_doc_num = execution_result.collected_doc_num
        if current_doc_num == 0:
            collector_warning = format_exception_info(
                StatusCode.INFO_COLLECTING_EMPTY, prefix=self.log_prefix
            )
            warning_infos = state.get("warning_infos", [])
            warning_infos.append(collector_warning)
            logger.warning(collector_warning)

        state["collected_doc_num"] = state.get("collected_doc_num", 0) + current_doc_num
        current_plan.steps = execution_result.collect_steps
        history_plans = state.get("history_plans", [])
        history_plans.append(current_plan)
        messages = state.get("messages", [])
        messages.extend(execution_result.messages)
        state["messages"] = messages
        result = self._post_handle(inputs, state, session, context)

        return result

    def _post_handle(self, inputs: Input, algorithm_output: dict, session: Session, context: ModelContext):
        session.update_global_state({"section_context.messages": algorithm_output.get("messages")})
        session.update_global_state({"section_context.history_plans": algorithm_output.get("history_plans")})
        session.update_global_state({"section_context.collected_doc_num": algorithm_output.get("collected_doc_num")})
        session.update_global_state({"section_context.warning_infos": algorithm_output.get("warning_infos")})
        logger.info(f"{self.log_prefix} End {self.__class__.__name__}.")

        # InfoCollectorNode debug日志
        add_debug_log_wrapper(session, NodeDebugData(NodeId.INFO_COLLECTOR.value, 0, NodeType.SUB.value,
                              output_content=str(algorithm_output).replace("\\n", "\n")))

        return dict(next_node=NodeId.PLAN_REASONING.value)


class SectionEndNode(End):
    """
    子图结束节点，将子图的session中的section_state的内容返回到主图
    """

    async def invoke(self, inputs: Input, session: Session, context: ModelContext) -> Output:
        """
        执行结束节点
        """
        section_idx = session.get_global_state("section_context.section_idx")
        self.log_prefix = f"section_idx: {section_idx} | [{self.__class__.__name__}] "
        logger.info(f"{self.log_prefix} Start {self.__class__.__name__}.")

        # 从 section_context 获取 sub_report_content 对象
        sub_report_content_obj = session.get_global_state("section_context.sub_report_content")
        if not sub_report_content_obj or not isinstance(sub_report_content_obj, SubReportContent):
            sub_report_content_obj = SubReportContent()

        section_state = {
            "plans": session.get_global_state("section_context.history_plans") or [],
            "sub_report_content": sub_report_content_obj,
            "sub_report_background_knowledge": session.get_global_state("section_context"
                                                                        ".sub_report_background_knowledge") or [],
            "warning_infos": session.get_global_state("section_context.warning_infos") or [],
            "exception_infos": session.get_global_state("section_context.exception_infos") or [],
            "doc_selection_debug": session.get_global_state("section_context.doc_selection_debug") or {},
        }
        logger.info(f"{self.log_prefix} End {self.__class__.__name__}.")
        return section_state


def _handle_warning_exception_info(session: Session, added_warning: str = None, added_exception: str = None):
    """统一处理异常告警信息"""
    if added_warning:
        warning_infos = session.get_global_state("section_context.warning_infos")
        warning_infos.append(added_warning)
        session.update_global_state({"section_context.warning_infos": warning_infos})
        logger.warning(f"{added_warning}")

    if added_exception:
        exception_infos = session.get_global_state("section_context.exception_infos")
        exception_infos.append(added_exception)
        session.update_global_state({"section_context.exception_infos": exception_infos})
        logger.error(f"{added_exception}")


def build_editor_team_workflow():
    """ 创建research模式下子图节点图 """
    sub_workflow = Workflow()
    sub_workflow.set_start_comp(
        NodeId.START.value,
        SectionStartNode(),
        inputs_schema={
            "original_query": "${original_query}",
            "language": "${language}",
            "messages": "${messages}",
            "section_idx": "${section_idx}",
            "current_outline": "${current_outline}",
            "report_task": "${report_task}",
            "section_task": "${section_task}",
            "section_description": "${section_description}",
            "section_format_requirements": "${section_format_requirements}",
            "section_iscore": "${section_iscore}",
            "report_template": "${report_template}",
            "config": "${config}",
            "report_type_policy": "${report_type_policy}",
            "research_intent": "${research_intent}",
            "section_local_contract": "${section_local_contract}",
            "history_plans": "${history_plans}",
            "material_analysis": "${material_analysis}",
            "material_usage_mode": "${material_usage_mode}",
            "material_bindings": "${material_bindings}",
            "bound_material_ids": "${bound_material_ids}",
            "use_material_ids": "${use_material_ids}",
        }
    )

    sub_workflow.add_workflow_comp(NodeId.PLAN_REASONING.value, ResearchPlanReasoningNode())
    sub_workflow.add_workflow_comp(NodeId.INFO_COLLECTOR.value, InfoCollectorNode())
    sub_workflow.add_workflow_comp(NodeId.SUB_REPORTER.value, SubReporterNode())
    sub_workflow.add_workflow_comp(NodeId.SUB_SOURCE_TRACER.value, SubSourceTracerNode())
    plan_reasoning_router = init_router(NodeId.PLAN_REASONING.value,
                                        [NodeId.INFO_COLLECTOR.value, NodeId.SUB_REPORTER.value,
                                         NodeId.END.value])
    sub_reporter_router = init_router(NodeId.SUB_REPORTER.value,
                                      [NodeId.SUB_SOURCE_TRACER.value, NodeId.END.value])
    sub_workflow.add_connection(NodeId.START.value, NodeId.PLAN_REASONING.value)
    sub_workflow.add_connection(NodeId.INFO_COLLECTOR.value, NodeId.PLAN_REASONING.value)
    sub_workflow.add_conditional_connection(NodeId.PLAN_REASONING.value, router=plan_reasoning_router)
    sub_workflow.add_conditional_connection(NodeId.SUB_REPORTER.value, router=sub_reporter_router)
    sub_workflow.add_connection(NodeId.SUB_SOURCE_TRACER.value, NodeId.END.value)

    sub_workflow.set_end_comp(NodeId.END.value, SectionEndNode())

    return sub_workflow
