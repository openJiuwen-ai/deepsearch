# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import logging
import re

from openjiuwen_codesearch.algorithm.search_tools.registry import ToolOutcome, ToolSpec

logger = logging.getLogger(__name__)

DELETE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "delete_snippets",
        "description": (
            "Delete irrelevant snippet IDs from your memory. Provide a reasoning for "
            "why they are irrelevant to guide your future searches."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "snippet_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Copy the snippet IDs to delete from memory as decimal strings.",
                },
                "reasoning": {
                    "type": "string",
                    "description": (
                        "Explanation of why these snippets are not useful, "
                        "which will help you plan your next move."
                    ),
                },
            },
            "required": ["snippet_ids", "reasoning"],
        },
    },
}

SUBMIT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "submit_final_snippets",
        "description": (
            "Submit the final list of snippet IDs that are most relevant to solving "
            "the issue. This concludes the search."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "snippet_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Copy the snippet IDs as decimal strings, most relevant first.",
                }
            },
            "required": ["snippet_ids"],
        },
    },
}


def _parse_snippet_ids(values: list) -> list[int]:
    """解析片段 ID，兼容仍在 JSON 安全整数范围内的旧调用。"""
    ids = []
    for value in values:
        if isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]{0,18}", value):
            ids.append(int(value))
        elif type(value) is int and 0 <= value < 2**53:
            ids.append(value)
    return ids


async def execute_delete(env, args: dict) -> ToolOutcome:
    requested_ids = args.get("snippet_ids")
    if not isinstance(requested_ids, list):
        return ToolOutcome(message="Provide snippet_ids as a list of decimal strings.")
    snippet_ids = _parse_snippet_ids(requested_ids)
    reasoning = args.get("reasoning", "")
    deleted = env.working_memory.delete(snippet_ids)
    logger.info("Agent deleted %d snippets. Reasoning: %s", deleted, reasoning)
    logger.info(
        "   🗑️  Agent delete_snippets [%d/%d turns]: deleted=%d ids=%s reasoning=%s",
        env.turn,
        env.config.agent.max_turns,
        deleted,
        snippet_ids,
        reasoning,
    )
    message = (
        f"Successfully deleted {deleted} snippets from your CURRENT SAVED SNIPPETS memory."
        f"\nYour Reasoning: {reasoning}"
    )
    return ToolOutcome(message=message)


async def execute_submit(env, args: dict) -> ToolOutcome:
    requested_ids = args.get("snippet_ids")
    if not isinstance(requested_ids, list):
        return ToolOutcome(message="Provide snippet_ids as a list of decimal strings.")
    saved = env.working_memory.saved
    snippet_ids = [sid for sid in _parse_snippet_ids(requested_ids) if sid in saved][:env.search_topk]
    if requested_ids and not snippet_ids:
        return ToolOutcome(message="Copy at least one saved snippet ID exactly as a decimal string.")
    logger.info("   ✅ Agent submitted %d final snippets.", len(snippet_ids))

    # Merge submitted snippets from working memory into persistent memory
    for sid in snippet_ids:
        env.memory.add_ranges(env.working_memory.cache[sid], saved[sid])

    if hasattr(env, "past_queries"):
        recorded_query = env.query if getattr(env, "issue_text", None) else "Initial Issue Search"
        env.past_queries.append(
            f"Query: '{recorded_query}' -> Submitted Snippets: {snippet_ids}"
        )

    return ToolOutcome(submitted_ids=snippet_ids)


DELETE_SPEC = ToolSpec(name="delete_snippets", schema=DELETE_SCHEMA, executor=execute_delete)
SUBMIT_SPEC = ToolSpec(name="submit_final_snippets", schema=SUBMIT_SCHEMA, executor=execute_submit)
