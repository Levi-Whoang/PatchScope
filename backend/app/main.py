"""PatchScope FastAPI 应用工厂与 HTTP 入口模块。

负责组装应用生命周期（初始化与释放 SQLite WAL 引擎）、CORS 跨域配置、
请求追踪 `X-Request-ID` 中间件、全局异常处理器与 `/api/v1` 业务路由。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api.errors import register_exception_handlers
from app.api.routes import AppRuntimeState, create_api_router
from app.config import Settings, get_settings
from app.storage.database import DatabaseManager
from app.storage.repository import PatchScopeRepository


def create_app(
    settings: Settings | None = None,
    llm_client_factory: Any = None,
) -> FastAPI:
    """创建并装配完整的 PatchScope FastAPI 应用实例。

    参数:
        settings: 可选注入配置对象（离线测试可传入临时目录配置）
        llm_client_factory: 可选大模型客户端工厂（离线测试注入 Mock 客户端）
    返回值:
        FastAPI: 可供 uvicorn 或 ASGI TestClient 运行的应用对象
    """
    cfg = settings or get_settings()
    cfg.ensure_runtime_dirs()
    db_manager = DatabaseManager(cfg.db_path)
    db_manager.init_tables()
    repo_store = PatchScopeRepository(db_manager)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        """管理应用启停阶段的数据库初始化与连接池释放。"""
        application.state.db = db_manager
        application.state.runtime = AppRuntimeState(
            settings=cfg,
            repository=repo_store,
            llm_client_factory=llm_client_factory,
        )
        try:
            yield
        finally:
            db_manager.dispose()

    application = FastAPI(
        title="PatchScope — 模块级代码理解与缺陷修复 Coding Agent",
        version=__version__,
        description="面向真实 FastAPI 仓库的单模块 AST/LSP 定位、受控补丁、Worktree 回归与影响面分析平台",
        lifespan=lifespan,
    )

    # 配置本地前端开发服务器跨域访问权限
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173", "http://127.0.0.1:3000"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.middleware("http")
    async def attach_request_id(request: Request, call_next: Any) -> Response:
        """为每个 HTTP 请求生成或透传唯一 X-Request-ID 追踪标识。"""
        req_id = request.headers.get("X-Request-ID") or f"req_{uuid.uuid4().hex[:10]}"
        request.state.request_id = req_id
        response: Response = await call_next(request)
        response.headers["X-Request-ID"] = req_id
        return response

    # 在同步测试尚未进入 lifespan 前也预先挂好 runtime，增强兼容性
    application.state.db = db_manager
    application.state.runtime = AppRuntimeState(
        settings=cfg,
        repository=repo_store,
        llm_client_factory=llm_client_factory,
    )

    register_exception_handlers(application)
    application.include_router(create_api_router())
    return application


# 供 `uvicorn app.main:app --reload` 直接加载的默认应用实例
app = create_app()
