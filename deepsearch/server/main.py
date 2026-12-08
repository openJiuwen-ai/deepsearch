# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
from contextlib import asynccontextmanager
import io
import os
import sys
import logging

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from server.core.api_auth import auth_enabled, validate_bind_security
from server.core.cancel_bus import start_cancel_listener, stop_cancel_listener
from server.core.database import Base, engine
from server.core.db_sync import run_database_sync
from server.core.request_logging import add_request_logging_middleware
from server.core.report_progress_registry import report_progress_registry
from server.core.runner_init import init_runner, shutdown_runner
from server.deepsearch.core.models.mcp_server_model import McpServerModel
from server.deepsearch.core.models.report_template import ReportTemplateDB
from server.deepsearch.core.models.web_search_engine_model import WebSearchEngineModel
from server.local_retrieval.models.knowledge_base import KnowledgeBaseDB
from server.local_retrieval.models.knowledge_base_document import KnowledgeBaseDocumentDB
from server.routers import register

logger = logging.getLogger(__name__)
# 添加项目根目录到 Python 路径，以便直接运行时能找到所有模块
backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.append(backend_dir)

# Load environment variables from project root (上级目录)
project_root = backend_dir
load_dotenv(os.path.join(project_root, '.env'))

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')


@asynccontextmanager
async def lifespan_func(input_app: FastAPI):
    """管理应用初始化及关闭时的执行、取消监听和进度发布资源。

    Args:
        input_app: 当前 FastAPI 应用。

    Yields:
        应用运行阶段，退出后关闭服务资源。
    """
    # Startup
    logger.info("🚀 Starting openJiuwen-DeepSearch Server...")
    if auth_enabled():
        logger.info("🔐 API authentication enabled (API_AUTH_TOKEN).")
    else:
        logger.warning(
            "⚠️ API_AUTH_TOKEN is not configured; API authentication is DISABLED. "
            "Set API_AUTH_TOKEN (and optionally API_AUTH_ALLOWED_SPACES) to protect /api/* endpoints."
        )
    await init_runner()
    # 启动跨进程取消监听，仅在 redis checkpointer 模式下生效
    await start_cancel_listener()

    target_tables = [
        # Deepsearch table
        WebSearchEngineModel.__table__,
        McpServerModel.__table__,  # 新增
        ReportTemplateDB.__table__,
        # Local retrieval table
        KnowledgeBaseDB.__table__,
        KnowledgeBaseDocumentDB.__table__,
    ]

    if engine.url.drivername == "sqlite":
        renamed_count = 0
        for table in target_tables:
            # Skip if table has no index attribute
            if not hasattr(table, "indexes"):
                logger.warning(f"Table {table.name} has no indexes attribute, skipping...")
                continue
                # Iterate all indexes of the table
            for idx in table.indexes:
                old_idx_name = idx.name
                idx.name = f"{old_idx_name}_{table.name}"
                logger.info(f"{table.name}: Renamed index: {old_idx_name} ---> {idx.name}")
                renamed_count += 1
        logger.info(f"Duplicate index renaming completed. Total renamed indexes: {renamed_count}")

    # Create database tables with checkfirst=True to avoid creating existing indexes
    Base.metadata.create_all(
        bind=engine,
        tables=target_tables,
        checkfirst=True
    )

    # 运行数据库字段同步（添加新字段）
    run_database_sync()
    logger.info("✅ Database field sync completed")

    yield

    # Shutdown
    logger.info("🛑 Shutting down openJiuwen-DeepSearch Server...")
    # 先停止进度发布与取消监听，再关闭 Runner。
    await report_progress_registry.shutdown()
    await stop_cancel_listener()
    await shutdown_runner()
    logger.info("✅ openJiuwen-DeepSearch Server shutdown completed")


# Create FastAPI app
# 启用 API 认证时，docs/openapi 端点一并关闭（避免接口清单泄露给未认证方）
_auth_on = auth_enabled()
app = FastAPI(
    title="openJiuwen-DeepSearch API",
    description="Backend API for openJiuwen-DeepSearch",
    version="1.0.0",
    docs_url=None if _auth_on else "/api/docs",
    redoc_url=None if _auth_on else "/api/redoc",
    openapi_url=None if _auth_on else "/api/openapi.json",
    lifespan=lifespan_func,
    # 添加Swagger UI的OAuth2配置
    swagger_ui_init_oauth={
        "usePkceWithAuthorizationCodeGrant": True,
        "appName": "openJiuwen-DeepSearch API",
        "clientId": "swagger-ui",
    }
)

add_request_logging_middleware(app)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000", "http://localhost:3069", "http://127.0.0.1:3069"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
async def root():
    """返回服务欢迎信息与基础入口地址。"""
    return {
        "message": "Welcome to openJiuwen-DeepSearch Server",
        "docs": "/api/docs",
        "health": "/api/health"
    }


register.router_register(app)


def main():
    """读取运行配置并启动后端服务。"""
    # Development configuration
    config = {
        "host": os.getenv("HOST", "127.0.0.1"),
        "port": int(os.getenv("BACKEND_PORT", "8000")),
        "reload": False,
        "log_level": "info",
        "access_log": True,
        "workers": int(os.getenv("WORKER_NUM", 1)),
    }

    # fail closed：非回环绑定且未配置 API_AUTH_TOKEN 时拒绝启动（F-009/F-008）
    validate_bind_security(config["host"])

    logger.info("🚀 Starting openJiuwen-DeepSearch Server in development mode...")
    logger.info(f"📍 Server will be available at: http://{config['host']}:{config['port']}")
    logger.info(f"📚 API Documentation: http://{config['host']}:{config['port']}/api/docs")
    logger.info(f"🔍 Health Check: http://{config['host']}:{config['port']}/api/health")
    logger.info("🔄 Auto-reload enabled for development")
    logger.info("⏹️  Press Ctrl+C to stop the server")
    logger.info("-" * 60)

    # Start the server；force asyncio loop to avoid uvloop + nest_asyncio conflict
    uvicorn.run(
        "server.main:app",
        loop="asyncio",
        **config
    )


if __name__ == "__main__":
    main()
