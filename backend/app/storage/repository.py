"""PatchScope SQLite 数据访问仓储层（Repository）。

集中封装 8 张核心表的增删改查与增量原子更新逻辑，
遵循分层边界：不持有业务决策逻辑，不直接导入 FastAPI。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select

from app.exceptions import RepoNotFoundError
from app.storage.database import DatabaseManager
from app.storage.models import (
    CodeSymbolModel,
    EvalRunModel,
    IndexedFileModel,
    PatchAttemptModel,
    RepairTaskModel,
    RepositoryModel,
    SymbolEdgeModel,
    TraceSpanModel,
    utc_now_iso,
)


def new_id(prefix: str) -> str:
    """生成带语义前缀的唯一短标识符。

    参数:
        prefix: 业务前缀（如 repo、task、span、eval）
    返回值:
        str: 例如 `repo_8f3c1a2b4d5e`
    """
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class PatchScopeRepository:
    """PatchScope 统一持久化数据访问类。

    属性:
        db: 底层 SQLite WAL 数据库管理器实例
    """

    def __init__(self, db: DatabaseManager) -> None:
        """绑定数据库管理器实例。

        参数:
            db: 已初始化的 DatabaseManager 实例
        返回值:
            None
        """
        self.db = db

    # ===== 仓库注册与查询 =====

    def upsert_repository(
        self,
        name: str,
        local_path: str,
        python_executable: str,
        head_commit: str,
        default_test_dir: str = "tests",
    ) -> RepositoryModel:
        """注册新目标仓库或更新既有仓库元数据。

        参数:
            name: 仓库展示名称
            local_path: 仓库本地绝对路径
            python_executable: 靶场 Python 解释器路径
            head_commit: 当前 Git HEAD Commit SHA
            default_test_dir: 默认测试目录相对路径
        返回值:
            RepositoryModel: 持久化后的仓库记录对象
        """
        normalized_path = str(Path(local_path).resolve())
        with self.db.session_scope() as session:
            # 按规范化路径查重，避免同一本地目录重复注册
            existing = session.scalar(
                select(RepositoryModel).where(RepositoryModel.local_path == normalized_path)
            )
            now = utc_now_iso()
            if existing is not None:
                existing.name = name
                existing.python_executable = python_executable
                existing.default_test_dir = default_test_dir
                existing.head_commit = head_commit
                existing.updated_at = now
                session.flush()
                return existing

            repo = RepositoryModel(
                repo_id=new_id("repo"),
                name=name,
                local_path=normalized_path,
                python_executable=python_executable,
                default_test_dir=default_test_dir,
                head_commit=head_commit,
                index_status="pending",
                created_at=now,
                updated_at=now,
            )
            session.add(repo)
            session.flush()
            return repo

    def get_repository(self, repo_id: str) -> RepositoryModel:
        """按主键查询仓库记录，不存在时抛出 RepoNotFoundError。

        参数:
            repo_id: 仓库唯一 ID
        返回值:
            RepositoryModel: 仓库 ORM 记录
        异常:
            RepoNotFoundError: 找不到对应仓库时抛出
        """
        with self.db.session_scope() as session:
            repo = session.get(RepositoryModel, repo_id)
            if repo is None:
                raise RepoNotFoundError(f"未找到仓库 ID: {repo_id}", {"repo_id": repo_id})
            return repo

    def get_repository_by_path(self, local_path: str) -> RepositoryModel | None:
        """按本地绝对路径查询已注册仓库。

        参数:
            local_path: 本地仓库路径
        返回值:
            RepositoryModel | None: 找到返回模型，否则返回 None
        """
        normalized_path = str(Path(local_path).resolve())
        with self.db.session_scope() as session:
            return session.scalar(
                select(RepositoryModel).where(RepositoryModel.local_path == normalized_path)
            )

    def list_repositories(self) -> list[RepositoryModel]:
        """按更新时间倒序返回全部已注册仓库。

        参数:
            无
        返回值:
            list[RepositoryModel]: 仓库列表
        """
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(RepositoryModel).order_by(RepositoryModel.updated_at.desc())
            )
            return list(rows)

    def update_repository_index_meta(
        self,
        repo_id: str,
        head_commit: str,
        index_status: str,
        symbol_count: int,
        edge_count: int,
    ) -> None:
        """更新仓库索引状态与符号/调用边统计数。

        参数:
            repo_id: 仓库 ID
            head_commit: 本次索引对应的 Git HEAD Commit
            index_status: 索引状态（indexing/ready/failed）
            symbol_count: 符号总数
            edge_count: 调用与依赖边总数
        返回值:
            None
        """
        with self.db.session_scope() as session:
            repo = session.get(RepositoryModel, repo_id)
            if repo is None:
                raise RepoNotFoundError(f"未找到仓库 ID: {repo_id}", {"repo_id": repo_id})
            repo.head_commit = head_commit
            repo.index_status = index_status
            repo.symbol_count = symbol_count
            repo.edge_count = edge_count
            repo.updated_at = utc_now_iso()

    # ===== 文件哈希、符号与调用边增量持久化 =====

    def get_indexed_file_hashes(self, repo_id: str) -> dict[str, str]:
        """获取指定仓库所有已索引文件的 SHA-256 指纹映射。

        参数:
            repo_id: 仓库 ID
        返回值:
            dict[str, str]: `{rel_path: sha256}` 映射字典
        """
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(IndexedFileModel).where(IndexedFileModel.repo_id == repo_id)
            )
            return {row.rel_path: row.sha256 for row in rows}

    def replace_repo_graph_atomic(
        self,
        repo_id: str,
        files_meta: list[dict[str, Any]],
        symbols: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        changed_rel_paths: set[str] | None = None,
        deleted_rel_paths: set[str] | None = None,
    ) -> None:
        """在单个 SQLite 事务内原子替换全量或增量仓库符号与边数据。

        参数:
            repo_id: 仓库 ID
            files_meta: 本次需要写入的文件元数据列表
            symbols: 本次需要写入的符号字典列表
            edges: 本次需要写入的边字典列表（边在整图解析阶段统一重建以防悬空）
            changed_rel_paths: 增量更新时发生变更的文件相对路径集合；为 None 时全量替换
            deleted_rel_paths: 增量更新时被删除的文件相对路径集合
        返回值:
            None
        """
        now = utc_now_iso()
        with self.db.session_scope() as session:
            if changed_rel_paths is None:
                # 全量重建模式：先清空该仓库旧记录，再批量插入
                session.execute(
                    delete(SymbolEdgeModel).where(SymbolEdgeModel.repo_id == repo_id)
                )
                session.execute(
                    delete(CodeSymbolModel).where(CodeSymbolModel.repo_id == repo_id)
                )
                session.execute(
                    delete(IndexedFileModel).where(IndexedFileModel.repo_id == repo_id)
                )
            else:
                # 增量模式：清理变更与已删文件的旧文件哈希及旧符号，并刷新跨文件调用边
                stale_paths = set(changed_rel_paths) | set(deleted_rel_paths or set())
                if stale_paths:
                    session.execute(
                        delete(CodeSymbolModel).where(
                            CodeSymbolModel.repo_id == repo_id,
                            CodeSymbolModel.file_path.in_(stale_paths),
                        )
                    )
                    session.execute(
                        delete(IndexedFileModel).where(
                            IndexedFileModel.repo_id == repo_id,
                            IndexedFileModel.rel_path.in_(stale_paths),
                        )
                    )
                # 跨文件引用边受文件增删影响较大，每次有变更时统一在内存重连并原子覆盖
                session.execute(
                    delete(SymbolEdgeModel).where(SymbolEdgeModel.repo_id == repo_id)
                )

            # 批量写入文件哈希元数据
            for item in files_meta:
                session.add(
                    IndexedFileModel(
                        repo_id=repo_id,
                        rel_path=item["rel_path"],
                        sha256=item["sha256"],
                        language=item.get("language", "python"),
                        line_count=item.get("line_count", 0),
                        indexed_at=now,
                    )
                )

            # 批量写入代码符号定义
            for sym in symbols:
                session.add(
                    CodeSymbolModel(
                        symbol_id=sym["symbol_id"],
                        repo_id=repo_id,
                        file_path=sym["file_path"],
                        module_name=sym["module_name"],
                        qualname=sym["qualname"],
                        kind=sym["kind"],
                        start_line=sym["start_line"],
                        end_line=sym["end_line"],
                        signature=sym.get("signature", ""),
                        docstring=sym.get("docstring", ""),
                        decorators_json=json.dumps(
                            sym.get("decorators", []), ensure_ascii=False
                        ),
                    )
                )

            # 批量写入依赖与调用边
            for edge in edges:
                session.add(
                    SymbolEdgeModel(
                        repo_id=repo_id,
                        src_symbol_id=edge["src_symbol_id"],
                        dst_symbol_id=edge["dst_symbol_id"],
                        edge_type=edge["edge_type"],
                        call_line=edge.get("call_line", 0),
                        edge_source=edge.get("edge_source", "tree_sitter"),
                    )
                )

    def list_symbols(self, repo_id: str) -> list[CodeSymbolModel]:
        """查询指定仓库的全部代码符号。

        参数:
            repo_id: 仓库 ID
        返回值:
            list[CodeSymbolModel]: 符号列表
        """
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(CodeSymbolModel).where(CodeSymbolModel.repo_id == repo_id)
            )
            return list(rows)

    def list_edges(self, repo_id: str) -> list[SymbolEdgeModel]:
        """查询指定仓库的全部依赖与调用边。

        参数:
            repo_id: 仓库 ID
        返回值:
            list[SymbolEdgeModel]: 边列表
        """
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(SymbolEdgeModel).where(SymbolEdgeModel.repo_id == repo_id)
            )
            return list(rows)

    # ===== 修复任务、补丁轮次、Trace 与评测记录 =====

    def create_task(
        self,
        repo_id: str,
        base_commit: str,
        target_module: str,
        issue_title: str,
        issue_body: str,
        target_tests: list[str] | None = None,
        mode: str = "agentic_graph",
    ) -> RepairTaskModel:
        """创建一条新的单模块修复任务记录。

        参数:
            repo_id: 仓库 ID
            base_commit: 基线 Git Commit SHA
            target_module: 目标单模块路径
            issue_title: Issue 标题
            issue_body: Issue 描述与报错栈
            target_tests: 局部测试文件列表
            mode: 运行模式（agentic_graph / naive_rag）
        返回值:
            RepairTaskModel: 新建任务模型
        """
        with self.db.session_scope() as session:
            task = RepairTaskModel(
                task_id=new_id("task"),
                repo_id=repo_id,
                base_commit=base_commit,
                target_module=target_module,
                target_tests_json=json.dumps(target_tests or [], ensure_ascii=False),
                issue_title=issue_title,
                issue_body=issue_body,
                mode=mode,
                status="running",
                created_at=utc_now_iso(),
            )
            session.add(task)
            session.flush()
            return task

    def update_task_result(
        self,
        task_id: str,
        status: str,
        hypotheses: list[dict[str, Any]] | None = None,
        impact_report: dict[str, Any] | None = None,
        rollback_plan: dict[str, Any] | None = None,
        total_prompt_tokens: int = 0,
        total_completion_tokens: int = 0,
        duration_ms: int = 0,
    ) -> None:
        """更新修复任务的终态、假设排序、影响面与回滚方案。

        参数:
            task_id: 任务 ID
            status: 最终状态（succeeded/scope_rejected/failed）
            hypotheses: Top-3 故障假设列表
            impact_report: 影响面分析结果字典
            rollback_plan: 一键回滚方案字典
            total_prompt_tokens: 累计输入 Token
            total_completion_tokens: 累计输出 Token
            duration_ms: 端到端总耗时（毫秒）
        返回值:
            None
        """
        with self.db.session_scope() as session:
            task = session.get(RepairTaskModel, task_id)
            if task is None:
                raise RepoNotFoundError(f"未找到任务 ID: {task_id}", {"task_id": task_id})
            task.status = status
            if hypotheses is not None:
                task.hypotheses_json = json.dumps(hypotheses, ensure_ascii=False)
            if impact_report is not None:
                task.impact_report_json = json.dumps(impact_report, ensure_ascii=False)
            if rollback_plan is not None:
                task.rollback_plan_json = json.dumps(rollback_plan, ensure_ascii=False)
            task.total_prompt_tokens = total_prompt_tokens
            task.total_completion_tokens = total_completion_tokens
            task.duration_ms = duration_ms
            task.finished_at = utc_now_iso()

    def get_task(self, task_id: str) -> RepairTaskModel:
        """按主键查询修复任务详情。

        参数:
            task_id: 任务 ID
        返回值:
            RepairTaskModel: 任务记录
        """
        with self.db.session_scope() as session:
            task = session.get(RepairTaskModel, task_id)
            if task is None:
                raise RepoNotFoundError(f"未找到任务 ID: {task_id}", {"task_id": task_id})
            return task

    def list_tasks(self, limit: int = 50) -> list[RepairTaskModel]:
        """按创建时间倒序分页返回修复任务列表。

        参数:
            limit: 返回条数上限
        返回值:
            list[RepairTaskModel]: 任务列表
        """
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(RepairTaskModel)
                .order_by(RepairTaskModel.created_at.desc())
                .limit(limit)
            )
            return list(rows)

    def add_patch_attempt(
        self,
        task_id: str,
        round_no: int,
        rationale: str,
        edits: list[dict[str, Any]],
        unified_diff: str,
        ast_valid: bool,
        scope_valid: bool,
        contract_valid: bool,
        test_passed: bool,
        test_summary: dict[str, Any],
        failure_reason: str = "",
    ) -> PatchAttemptModel:
        """记录单轮补丁生成、静态校验与隔离测试尝试结果。

        参数:
            task_id: 任务 ID
            round_no: 尝试轮次（1..3）
            rationale: 模型给出的修改理由
            edits: Search-Replace 锚定块列表
            unified_diff: 转换后的标准 Unified Diff
            ast_valid: AST 语法是否通过
            scope_valid: 单模块范围守卫是否通过
            contract_valid: 接口契约是否通过
            test_passed: 局部 pytest 是否全部通过
            test_summary: 测试通过数与日志摘要字典
            failure_reason: 失败原因说明
        返回值:
            PatchAttemptModel: 持久化后的尝试记录
        """
        with self.db.session_scope() as session:
            attempt = PatchAttemptModel(
                task_id=task_id,
                round_no=round_no,
                rationale=rationale,
                edits_json=json.dumps(edits, ensure_ascii=False),
                unified_diff=unified_diff,
                ast_valid=1 if ast_valid else 0,
                scope_valid=1 if scope_valid else 0,
                contract_valid=1 if contract_valid else 0,
                test_passed=1 if test_passed else 0,
                test_summary_json=json.dumps(test_summary, ensure_ascii=False),
                failure_reason=failure_reason,
                created_at=utc_now_iso(),
            )
            session.add(attempt)
            session.flush()
            return attempt

    def list_patch_attempts(self, task_id: str) -> list[PatchAttemptModel]:
        """按轮次升序查询指定任务的全部补丁尝试记录。

        参数:
            task_id: 任务 ID
        返回值:
            list[PatchAttemptModel]: 尝试记录列表
        """
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(PatchAttemptModel)
                .where(PatchAttemptModel.task_id == task_id)
                .order_by(PatchAttemptModel.round_no.asc())
            )
            return list(rows)

    def add_trace_span(
        self,
        task_id: str,
        stage_name: str,
        tool_name: str = "",
        input_summary: str = "",
        output_summary: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        duration_ms: int = 0,
        status: str = "ok",
        parent_span_id: str | None = None,
    ) -> TraceSpanModel:
        """写入一条全链路可观测 Span 记录（自动截断超长文本防库膨胀）。

        参数:
            task_id: 关联任务 ID
            stage_name: 阶段名称
            tool_name: 具体工具名或 LLM 调用名
            input_summary: 输入摘要
            output_summary: 输出摘要
            prompt_tokens: 输入 Token 数
            completion_tokens: 输出 Token 数
            duration_ms: 本步耗时（毫秒）
            status: ok / error / degraded
            parent_span_id: 可选父级 Span ID
        返回值:
            TraceSpanModel: 持久化后的 Span 模型
        """
        with self.db.session_scope() as session:
            span = TraceSpanModel(
                span_id=new_id("span"),
                task_id=task_id,
                parent_span_id=parent_span_id,
                stage_name=stage_name,
                tool_name=tool_name,
                # 按《数据库说明书》第 4 节约定，单条摘要截断至 4000 字符以内
                input_summary=input_summary[:4000],
                output_summary=output_summary[:4000],
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                duration_ms=duration_ms,
                status=status,
                created_at=utc_now_iso(),
            )
            session.add(span)
            session.flush()
            return span

    def list_trace_spans(self, task_id: str) -> list[TraceSpanModel]:
        """按时间顺序查询某次任务的全部全链路 Span。

        参数:
            task_id: 任务 ID
        返回值:
            list[TraceSpanModel]: Span 列表
        """
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(TraceSpanModel)
                .where(TraceSpanModel.task_id == task_id)
                .order_by(TraceSpanModel.created_at.asc())
            )
            return list(rows)

    def add_eval_run(
        self,
        repo_id: str,
        eval_type: str,
        mode: str,
        benchmark_hash: str,
        model_name: str,
        metrics: dict[str, Any],
        details: list[dict[str, Any]],
    ) -> EvalRunModel:
        """持久化一次离线基准评测或消融实验结果。

        参数:
            repo_id: 靶场仓库 ID
            eval_type: 评测类型（symbol_loc / bug_repair）
            mode: 运行模式（agentic_graph / naive_rag）
            benchmark_hash: 评测数据集 SHA-256 指纹
            model_name: 使用的模型名称
            metrics: 汇总指标字典
            details: 逐题明细列表
        返回值:
            EvalRunModel: 评测运行模型
        """
        with self.db.session_scope() as session:
            run = EvalRunModel(
                run_id=new_id("eval"),
                repo_id=repo_id,
                eval_type=eval_type,
                mode=mode,
                benchmark_hash=benchmark_hash,
                model_name=model_name,
                metrics_json=json.dumps(metrics, ensure_ascii=False),
                details_json=json.dumps(details, ensure_ascii=False),
                created_at=utc_now_iso(),
            )
            session.add(run)
            session.flush()
            return run

    def list_eval_runs(self, limit: int = 30) -> list[EvalRunModel]:
        """按时间倒序返回历史评测运行记录。

        参数:
            limit: 返回条数上限
        返回值:
            list[EvalRunModel]: 评测记录列表
        """
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(EvalRunModel)
                .order_by(EvalRunModel.created_at.desc())
                .limit(limit)
            )
            return list(rows)
