"""PatchScope 统一业务异常体系模块。

将底层引擎错误统一映射为带有标准错误码与 HTTP 状态码的业务异常，
严禁向外部接口直接泄露未捕获的内部堆栈或敏感密钥。
"""

from __future__ import annotations

from typing import Any


class PatchScopeError(Exception):
    """PatchScope 全部业务异常的统一基类。

    属性:
        code: 对齐《接口设计说明书》的标准业务错误码字符串
        message: 面向开发者与前端展示的清晰中文错误描述
        http_status: 对应的 HTTP 状态码
        details: 可选的结构化诊断上下文（如越界文件清单、语法错误行号等）
    """

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        """初始化业务异常对象。

        参数:
            code: 标准业务错误码
            message: 中文错误说明
            http_status: HTTP 状态码，默认 400
            details: 可选结构化附加诊断字典
        返回值:
            None
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}


class InvalidArgumentError(PatchScopeError):
    """请求参数非法或目标仓库路径无效异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """初始化参数非法异常（HTTP 400）。"""
        super().__init__("INVALID_ARGUMENT", message, http_status=400, details=details)


class RepoNotFoundError(PatchScopeError):
    """目标仓库或修复任务不存在异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """初始化资源未找到异常（HTTP 404）。"""
        super().__init__("REPO_NOT_FOUND", message, http_status=404, details=details)


class IndexNotReadyError(PatchScopeError):
    """目标仓库地图索引尚未就绪异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """初始化索引未就绪异常（HTTP 409）。"""
        super().__init__("INDEX_NOT_READY", message, http_status=409, details=details)


class ScopeRejectedError(PatchScopeError):
    """跨模块重构或超出单模块范围约束拦截异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """初始化单模块范围越界拦截异常（HTTP 422）。"""
        super().__init__("SCOPE_REJECTED", message, http_status=422, details=details)


class ForbiddenTestModificationError(PatchScopeError):
    """补丁试图修改测试文件规避验证的硬拦截异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """初始化禁止篡改测试文件异常（HTTP 422）。"""
        super().__init__(
            "FORBIDDEN_TEST_MODIFICATION",
            message,
            http_status=422,
            details=details,
        )


class AstSyntaxError(PatchScopeError):
    """补丁应用后存在 Tree-sitter 语法错误异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """初始化 Tree-sitter 语法错误拦截异常（HTTP 422）。"""
        super().__init__("AST_SYNTAX_ERROR", message, http_status=422, details=details)


class ContractBreakError(PatchScopeError):
    """补丁破坏公共符号接口契约且存在模块外调用方异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """初始化公共接口契约破坏拦截异常（HTTP 422）。"""
        super().__init__(
            "CONTRACT_BREAK_DETECTED",
            message,
            http_status=422,
            details=details,
        )


class LspTimeoutError(PatchScopeError):
    """LSP 语言服务器查询超时异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """初始化 LSP 查询超时异常（HTTP 504）。"""
        super().__init__("LSP_TIMEOUT", message, http_status=504, details=details)


class WorktreeExecutionError(PatchScopeError):
    """git worktree 隔离环境或 pytest 子进程执行异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """初始化隔离工作区执行异常（HTTP 500）。"""
        super().__init__(
            "WORKTREE_EXECUTION_ERROR",
            message,
            http_status=500,
            details=details,
        )
