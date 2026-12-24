"""PatchScope REST/SSE API 请求与响应 Pydantic Schema 定义模块。

严格对齐《2-2 接口设计说明书》，规范全部输入校验与脱敏输出边界。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ApiResponse(BaseModel):
    """统一成功响应封装模型。"""

    code: str = Field(default="OK", description="标准业务状态码")
    message: str = Field(default="success", description="可读状态消息")
    request_id: str = Field(default="", description="本次请求唯一追踪 ID")
    data: Any = Field(default=None, description="业务数据负载")


class RepoCreateRequest(BaseModel):
    """注册本地代码目录（支持任意普通目录或 Git 仓库）请求体。"""

    name: str = Field(default="", max_length=128, description="项目展示名称（留空自动使用目录名）")
    local_path: str = Field(..., min_length=1, description="本地代码目录路径")
    python_executable: str = Field(
        default="",
        description="靶场仓库绑定的 Python 解释器路径（留空时自动尝试检测靶场 .venv）",
    )
    default_test_dir: str = Field(default="tests", description="默认测试目录相对路径")


class RepoIndexRequest(BaseModel):
    """触发仓库地图构建请求体。"""

    full_rebuild: bool = Field(default=False, description="是否强制忽略哈希缓存全量重建")


class SymbolReferenceRequest(BaseModel):
    """调用 LSP 查询符号定义与全仓引用的请求体。"""

    file_path: str = Field(..., min_length=1, description="文件相对仓库路径")
    line: int = Field(..., ge=1, description="光标所在行号（1-based）")
    character: int = Field(..., ge=1, description="光标所在列号（1-based）")
    include_declaration: bool = Field(default=False, description="结果是否包含定义本身")


class TaskCreateRequest(BaseModel):
    """创建单模块 Bug 定位与修复任务的请求体。"""

    repo_id: str = Field(..., min_length=1, description="已注册的目标仓库 ID")
    target_module: str = Field(..., min_length=1, description="允许修改的单个目标模块或文件路径")
    issue_title: str = Field(..., min_length=1, max_length=256, description="Issue 标题")
    issue_description: str = Field(..., min_length=1, description="Issue 详细描述")
    traceback_text: str = Field(default="", description="可选 Python 报错栈原文")
    target_tests: list[str] = Field(default_factory=list, description="可选显式指定的局部 pytest 文件列表")
    max_repair_rounds: int = Field(default=3, ge=1, le=5, description="最大有界自修复轮次")
    mode: str = Field(
        default="agentic_graph",
        pattern="^(agentic_graph|naive_rag)$",
        description="定位与上下文模式：agentic_graph（正式）或 naive_rag（消融基线）",
    )
    use_lsp_enrichment: bool = Field(default=True, description="影响面分析阶段是否启用 LSP 实时核验")
    async_run: bool = Field(
        default=False,
        description="是否放入后台线程异步运行并通过 /stream 订阅实时 SSE 进度",
    )
