"""FastAPI 全局统一异常处理模块。

将业务异常 `PatchScopeError`、FastAPI 参数校验异常及未捕获的 500 内部异常
统一转换为对齐《2-2 接口设计说明书》的标准 JSON 响应，严禁泄露堆栈或密钥。
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.exceptions import PatchScopeError

logger = logging.getLogger(__name__)


def _request_id_of(request: Request) -> str:
    """从请求上下文中读取由中间件注入的 request_id。"""
    return str(getattr(request.state, "request_id", ""))


def register_exception_handlers(app: FastAPI) -> None:
    """向 FastAPI 应用注册全部全局异常处理器。

    参数:
        app: FastAPI 应用实例
    返回值:
        None
    """

    @app.exception_handler(PatchScopeError)
    async def handle_patchscope_error(request: Request, exc: PatchScopeError) -> JSONResponse:
        """处理系统显式抛出的结构化业务异常。"""
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "code": exc.code,
                "message": exc.message,
                "request_id": _request_id_of(request),
                "details": exc.details,
            },
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        """处理 Pydantic 请求参数校验失败异常。"""
        return JSONResponse(
            status_code=400,
            content={
                "code": "INVALID_ARGUMENT",
                "message": "请求参数校验失败，请检查输入字段格式",
                "request_id": _request_id_of(request),
                "details": {"errors": exc.errors()},
            },
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        """兜底处理未预期内部错误，仅写服务端日志而不向客户端泄露敏感堆栈。"""
        logger.exception("未捕获的接口异常: path=%s err=%s", request.url.path, type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={
                "code": "INTERNAL_ERROR",
                "message": "服务端发生未预期异常，请查看本地运行日志",
                "request_id": _request_id_of(request),
                "details": {},
            },
        )
