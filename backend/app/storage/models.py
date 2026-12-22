"""PatchScope SQLite ORM 数据表模型定义模块。

严格对齐《2-4 数据库说明书》，共定义 8 张核心表：
repositories、indexed_files、code_symbols、symbol_edges、
repair_tasks、patch_attempts、trace_spans、eval_runs。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.database import Base


def utc_now_iso() -> str:
    """生成标准 ISO-8601 UTC 时间戳字符串。

    参数:
        无
    返回值:
        str: 例如 `2026-12-22T09:45:00Z`
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RepositoryModel(Base):
    """已注册目标 Git 仓库表（repositories）。"""

    __tablename__ = "repositories"

    repo_id: Mapped[str] = mapped_column(String(64), primary_key=True)  # 仓库唯一 ID
    name: Mapped[str] = mapped_column(String(128), nullable=False)  # 仓库展示名称
    local_path: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)  # 规范化本地路径
    python_executable: Mapped[str] = mapped_column(String(512), nullable=False)  # 靶场 Python 解释器路径
    default_test_dir: Mapped[str] = mapped_column(String(256), default="tests", nullable=False)  # 默认测试目录
    head_commit: Mapped[str] = mapped_column(String(64), nullable=False)  # 最近索引的 HEAD Commit
    index_status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)  # 索引状态
    symbol_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 符号总数
    edge_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 依赖调用边总数
    created_at: Mapped[str] = mapped_column(String(32), default=utc_now_iso, nullable=False)  # 创建时间
    updated_at: Mapped[str] = mapped_column(String(32), default=utc_now_iso, nullable=False)  # 更新时间


class IndexedFileModel(Base):
    """文件增量哈希缓存表（indexed_files），用于按 SHA-256 跳过未变更文件。"""

    __tablename__ = "indexed_files"
    __table_args__ = (
        UniqueConstraint("repo_id", "rel_path", name="uq_indexed_files_repo_path"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 自增主键
    repo_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("repositories.repo_id", ondelete="CASCADE"), nullable=False
    )  # 所属仓库 ID
    rel_path: Mapped[str] = mapped_column(String(512), nullable=False)  # 仓库内相对路径（正斜杠）
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)  # 文件内容 SHA-256 指纹
    language: Mapped[str] = mapped_column(String(32), default="python", nullable=False)  # 源码语言
    line_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 文件总行数
    indexed_at: Mapped[str] = mapped_column(String(32), default=utc_now_iso, nullable=False)  # 解析时间


class CodeSymbolModel(Base):
    """代码符号定义表（code_symbols），记录模块、类、函数、方法与 FastAPI 路由。"""

    __tablename__ = "code_symbols"
    __table_args__ = (
        Index("idx_symbols_repo_file", "repo_id", "file_path"),
        Index("idx_symbols_repo_module", "repo_id", "module_name"),
    )

    symbol_id: Mapped[str] = mapped_column(String(512), primary_key=True)  # 确定性符号主键
    repo_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("repositories.repo_id", ondelete="CASCADE"), nullable=False
    )  # 所属仓库 ID
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)  # 所在文件相对路径
    module_name: Mapped[str] = mapped_column(String(256), nullable=False)  # 点分模块路径
    qualname: Mapped[str] = mapped_column(String(256), nullable=False)  # 符号限定名
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # module/class/function/method/route
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)  # 起始行号（1-based）
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)  # 结束行号（1-based）
    signature: Mapped[str] = mapped_column(Text, default="", nullable=False)  # 符号签名文本
    docstring: Mapped[str] = mapped_column(Text, default="", nullable=False)  # 提取的文档注释
    decorators_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)  # 装饰器 JSON 列表


class SymbolEdgeModel(Base):
    """依赖与调用关系边表（symbol_edges），支撑正向调用探索与反向影响面分析。"""

    __tablename__ = "symbol_edges"
    __table_args__ = (
        Index("idx_edges_src", "repo_id", "src_symbol_id"),
        Index("idx_edges_dst", "repo_id", "dst_symbol_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 自增主键
    repo_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("repositories.repo_id", ondelete="CASCADE"), nullable=False
    )  # 所属仓库 ID
    src_symbol_id: Mapped[str] = mapped_column(String(512), nullable=False)  # 调用方/导入方符号 ID
    dst_symbol_id: Mapped[str] = mapped_column(String(512), nullable=False)  # 被调用/被引用符号 ID
    edge_type: Mapped[str] = mapped_column(String(32), nullable=False)  # IMPORTS/DEFINES/CALLS/REFERENCES/FASTAPI_DEPENDS
    call_line: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 调用发生行号
    edge_source: Mapped[str] = mapped_column(String(32), nullable=False)  # tree_sitter/lsp_verified/fastapi_rule


class RepairTaskModel(Base):
    """单模块缺陷修复任务表（repair_tasks）。"""

    __tablename__ = "repair_tasks"
    __table_args__ = (
        Index("idx_tasks_repo_status", "repo_id", "status", "created_at"),
    )

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)  # 任务唯一 ID
    repo_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("repositories.repo_id", ondelete="CASCADE"), nullable=False
    )  # 目标仓库 ID
    base_commit: Mapped[str] = mapped_column(String(64), nullable=False)  # 基线 Commit SHA
    target_module: Mapped[str] = mapped_column(String(512), nullable=False)  # 允许修改的单个目标模块路径
    target_tests_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)  # 局部 pytest 用例列表 JSON
    issue_title: Mapped[str] = mapped_column(String(256), nullable=False)  # Issue 标题
    issue_body: Mapped[str] = mapped_column(Text, nullable=False)  # Issue 详情与报错栈
    mode: Mapped[str] = mapped_column(String(32), default="agentic_graph", nullable=False)  # agentic_graph/naive_rag
    status: Mapped[str] = mapped_column(String(32), default="queued", nullable=False)  # 任务终态或运行态
    hypotheses_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)  # Top-3 故障假设 JSON
    impact_report_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)  # 影响面报告 JSON
    rollback_plan_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)  # 一键回滚方案 JSON
    total_prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 累计输入 Token
    total_completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 累计输出 Token
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 端到端总耗时（毫秒）
    created_at: Mapped[str] = mapped_column(String(32), default=utc_now_iso, nullable=False)  # 创建时间
    finished_at: Mapped[str | None] = mapped_column(String(32), nullable=True)  # 完成时间


class PatchAttemptModel(Base):
    """补丁生成与回归尝试记录表（patch_attempts），记录每轮自修复证据。"""

    __tablename__ = "patch_attempts"
    __table_args__ = (
        UniqueConstraint("task_id", "round_no", name="uq_patch_attempts_task_round"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 自增主键
    task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("repair_tasks.task_id", ondelete="CASCADE"), nullable=False
    )  # 关联修复任务 ID
    round_no: Mapped[int] = mapped_column(Integer, nullable=False)  # 尝试轮次（1..3）
    rationale: Mapped[str] = mapped_column(Text, default="", nullable=False)  # 模型修复理由
    edits_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)  # Search-Replace 锚定块 JSON
    unified_diff: Mapped[str] = mapped_column(Text, default="", nullable=False)  # 合成的标准 Unified Diff
    ast_valid: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # AST 语法校验结果（0/1）
    scope_valid: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 单模块范围守卫结果（0/1）
    contract_valid: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 接口契约检查结果（0/1）
    test_passed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 局部 pytest 是否通过（0/1）
    test_summary_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)  # 测试统计与输出摘要
    failure_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)  # 失败原因与错误码
    created_at: Mapped[str] = mapped_column(String(32), default=utc_now_iso, nullable=False)  # 记录时间


class TraceSpanModel(Base):
    """全链路可观测 Span 表（trace_spans）。"""

    __tablename__ = "trace_spans"
    __table_args__ = (
        Index("idx_spans_task_time", "task_id", "created_at"),
    )

    span_id: Mapped[str] = mapped_column(String(64), primary_key=True)  # Span 唯一 ID
    task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("repair_tasks.task_id", ondelete="CASCADE"), nullable=False
    )  # 关联修复任务 ID
    parent_span_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 父级 Span ID
    stage_name: Mapped[str] = mapped_column(String(64), nullable=False)  # 阶段名称
    tool_name: Mapped[str] = mapped_column(String(64), default="", nullable=False)  # 工具或调用名
    input_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)  # 脱敏截断后的输入摘要
    output_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)  # 脱敏截断后的输出摘要
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 本步输入 Token
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 本步输出 Token
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 本步耗时（毫秒）
    status: Mapped[str] = mapped_column(String(32), default="ok", nullable=False)  # ok/error/degraded
    created_at: Mapped[str] = mapped_column(String(32), default=utc_now_iso, nullable=False)  # 创建时间


class EvalRunModel(Base):
    """离线基准评测与消融对比记录表（eval_runs）。"""

    __tablename__ = "eval_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)  # 评测运行唯一 ID
    repo_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("repositories.repo_id", ondelete="CASCADE"), nullable=False
    )  # 靶场仓库 ID
    eval_type: Mapped[str] = mapped_column(String(32), nullable=False)  # symbol_loc/bug_repair
    mode: Mapped[str] = mapped_column(String(32), nullable=False)  # agentic_graph/naive_rag
    benchmark_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # 评测集文件 SHA-256 指纹
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)  # 使用的模型名
    metrics_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)  # 汇总指标 JSON
    details_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)  # 逐题评测明细 JSON
    created_at: Mapped[str] = mapped_column(String(32), default=utc_now_iso, nullable=False)  # 运行时间
