# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CLI 入口：索引 / 检索单个本地仓库。

    python main.py index --repo /path/to/repo --collection my_repo
    python main.py search --query "issue text..." --collection my_repo --top-k 10

Retropus (``--engine retropus``) dumps KG + BM25 under
``RETROPUS_INDEX_DIR`` / ``--index-dir`` so a later ``search`` can reload
without rebuilding.
"""

import argparse
import asyncio
import logging
import sys

from openjiuwen_codesearch import CodeSearchConfig, CodeSearchRetriever
from openjiuwen_codesearch.config.agent import DEFAULT_ENGINE

logger = logging.getLogger(__name__)


def _positive_top_k(value: str) -> int:
    """解析 CLI 搜索结果上限。"""
    limit = int(value)
    if limit < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return limit


async def _run(args: argparse.Namespace) -> int:
    config = CodeSearchConfig.from_env()
    if args.milvus_host:
        config.milvus.host = args.milvus_host
    if args.milvus_port:
        config.milvus.port = args.milvus_port
    config.agent.engine = args.engine
    if getattr(args, "index_dir", None):
        config.retropus.index_dir = args.index_dir

    if args.command == "index":
        if args.max_files is not None:
            config.index.max_num_files_per_repo = args.max_files
        if args.no_trigram:
            if config.agent.engine == "retropus":
                logger.warning("--no-trigram is ignored for engine=retropus")
            else:
                config.index.enable_trigram = False

    if config.agent.engine == "retropus" and (args.milvus_host or args.milvus_port):
        logger.warning("--milvus-host/--milvus-port are ignored for engine=retropus")

    retriever = CodeSearchRetriever(config=config, collection_name=args.collection)

    if args.command == "index":
        report = await retriever.index_repository(
            args.repo, revision=args.revision, reset=args.reset
        )
        logger.info(
            "Indexed %d files (%d new, %d reused), %d chunks inserted.",
            report.files_total,
            report.files_new,
            report.files_reused,
            report.chunks_inserted,
        )
        if config.agent.engine == "retropus" and config.retropus.index_dir:
            logger.info(
                "Retropus dump: %s/%s/", config.retropus.index_dir, args.collection
            )
        return 0

    if args.command == "coder":
        query = args.query
        if not query and args.query_file:
            with open(args.query_file, "r", encoding="utf-8") as f:
                query = f.read()
        if not query:
            logger.error("Provide --query or --query-file")
            return 2

        import subprocess
        try:
            diff_check = subprocess.run(
                ["git", "diff", "--cached", "--quiet"], cwd=args.repo_dir, capture_output=True
            )
            if diff_check.returncode != 0:
                # 索引里已有用户的暂存内容。finalize 阶段改为 git diff HEAD + 未跟踪文件，
                # 不再需要（也不再允许）清空索引，这里只提示不修改。
                logger.warning(
                    "Repo-dir '%s' already has staged changes; they will not be modified.",
                    args.repo_dir,
                )
        except Exception as e:
            logger.warning("Could not inspect staged changes in '%s': %s", args.repo_dir, e)

        from openjiuwen_codesearch.api.coder import CodeResolver
        resolver = CodeResolver(
            retriever=retriever,
            repo_dir=args.repo_dir,
            config=config,
        )
        patch = await resolver.resolve(query, commit=args.revision, max_turns=args.max_turns)
        logger.info("\n--- GENERATED PATCH ---\n\n%s", patch)
        return 0

    query = args.query
    if not query and args.query_file:
        with open(args.query_file, "r", encoding="utf-8") as f:
            query = f.read()
    if not query:
        logger.error("Provide --query or --query-file")
        return 2

    result = await retriever.search(query, revision=args.revision, top_k=args.top_k)
    logger.info(
        "Termination: %s | turns=%d | tokens=%din/%dout",
        result.termination.value,
        result.turns,
        result.total_input_tokens,
        result.total_output_tokens,
    )
    if result.error:
        logger.error("Error: %s", result.error)
    for i, hit in enumerate(result.hits, 1):
        logger.info("%2d. %s (L%d-L%d)", i, hit.file_path, hit.start_line, hit.end_line)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="codesearch")
    parser.add_argument("--milvus-host", default="", help="Milvus host (default localhost)")
    parser.add_argument("--milvus-port", default="", help="Milvus port (default 19530)")
    parser.add_argument(
        "--engine",
        default=DEFAULT_ENGINE,
        choices=["react", "graph", "retropus"],
        help=f"SearchAgentConfig.engine (default: {DEFAULT_ENGINE})",
    )
    parser.add_argument(
        "--index-dir",
        default="",
        help="Retropus on-disk index root (overrides RETROPUS_INDEX_DIR)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_index = sub.add_parser("index", help="Index a local repository")
    p_index.add_argument("--repo", required=True)
    p_index.add_argument("--collection", default="local_repo")
    p_index.add_argument("--revision", default="local")
    p_index.add_argument("--reset", action="store_true")
    p_index.add_argument("--max-files", type=int, default=None,
                         help="Cap the number of files indexed (space control for pilots)")
    p_index.add_argument("--no-trigram", action="store_true",
                         help="Skip trigram field (~7x text size); disables substring search")

    p_search = sub.add_parser("search", help="Run the agentic retriever")
    p_search.add_argument("--query", default="")
    p_search.add_argument("--query-file", default="")
    p_search.add_argument("--collection", default="local_repo")
    p_search.add_argument("--revision", default="local")
    p_search.add_argument(
        "--top-k",
        type=_positive_top_k,
        default=20,
        help="Maximum number of search results (positive integer)",
    )

    p_coder = sub.add_parser("coder", help="Run the agentic issue resolver")
    p_coder.add_argument("--query", default="")
    p_coder.add_argument("--query-file", default="")
    p_coder.add_argument("--collection", default="local_repo")
    p_coder.add_argument("--revision", default="local")
    p_coder.add_argument("--repo-dir", required=True, help="Local path to the repository directory")
    p_coder.add_argument("--max-turns", type=int, default=40)

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
