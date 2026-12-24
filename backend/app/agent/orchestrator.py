"""PatchScope 单模块缺陷修复主状态机编排器（Orchestrator）。

串联 L1–L4 全部能力，严格按状态机流转执行：
QUEUED -> INDEXING -> SCOPE_CHECK -> LOCALIZING -> PATCHING -> AST_CHECKING
-> TESTING (最多 3 轮自修复) -> REPORTING (100% 影响面与回滚) -> SUCCEEDED / FAILED / SCOPE_REJECTED。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agent.context_expander import (
    ContextExpander,
    precheck_single_module_scope,
)
from app.agent.fault_localizer import FaultLocalizer
from app.agent.llm_client import LLMClientProtocol
from app.agent.patch_planner import PatchPlanner
from app.agent.traceback_parser import parse_traceback
from app.config import Settings
from app.observability.tracer import TaskTracer
from app.storage.repository import PatchScopeRepository
from app.understanding.call_graph import RepoIndexer, get_git_head_commit
from app.understanding.hybrid_index import SymbolHybridIndex
from app.understanding.lsp_client import StdioLspClient
from app.verification.ast_guard import AstPatchGuard
from app.verification.impact_analyzer import ImpactAndRollbackGenerator
from app.verification.pr_exporter import export_pr_markdown_file
from app.verification.worktree_runner import (
    WorktreeTestRunner,
    get_git_status_porcelain,
    infer_local_tests,
)


@dataclass
class RepairRequest:
    """一次单模块缺陷修复任务的输入参数包。"""

    repo_id: str
    target_module: str
    issue_title: str
    issue_body: str
    traceback_text: str = ""
    target_tests: list[str] = field(default_factory=list)
    mode: str = "agentic_graph"
    max_repair_rounds: int = 3
    use_lsp_enrichment: bool = True
    export_pr: bool = True


@dataclass
class RepairOutcome:
    """单模块缺陷修复任务的完整最终交付对象。"""

    task_id: str
    status: str  # succeeded / scope_rejected / failed
    message: str
    hypotheses: list[dict[str, Any]] = field(default_factory=list)
    unified_diff: str = ""
    impact_report: dict[str, Any] = field(default_factory=dict)
    rollback_plan: dict[str, Any] = field(default_factory=dict)
    pr_markdown_path: str = ""
    scope_rejection_details: dict[str, Any] = field(default_factory=dict)
    rounds_used: int = 0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    duration_ms: int = 0
    main_repo_clean: bool = True


class RepairOrchestrator:
    """PatchScope 单模块代码理解与缺陷修复主编排器。"""

    def __init__(
        self,
        settings: Settings,
        repository: PatchScopeRepository,
        llm_client: LLMClientProtocol,
    ) -> None:
        """初始化主编排器及全部子组件。

        参数:
            settings: 全局运行配置
            repository: SQLite 数据仓储
            llm_client: 大模型客户端（支持注入离线 Mock 客户端）
        返回值:
            None
        """
        self.settings = settings
        self.repository = repository
        self.indexer = RepoIndexer(repository)
        self.context_expander = ContextExpander(max_context_tokens=settings.max_context_tokens)
        self.localizer = FaultLocalizer(llm_client)
        self.patch_planner = PatchPlanner(llm_client)
        self.ast_guard = AstPatchGuard()
        self.worktree_runner = WorktreeTestRunner(
            worktree_root=settings.worktree_root,
            pytest_timeout_seconds=settings.pytest_timeout_seconds,
        )
        self.impact_generator = ImpactAndRollbackGenerator(artifacts_dir=settings.artifacts_dir)

    def run_repair(
        self,
        request: RepairRequest,
        event_callback: Any = None,
    ) -> RepairOutcome:
        """端到端执行单模块缺陷定位、补丁生成、隔离回归与影响面/回滚交付。

        参数:
            request: 修复任务输入参数
            event_callback: 可选 SSE 事件推送回调函数
        返回值:
            RepairOutcome: 最终交付状态、补丁、影响面、回滚方案与统计指标
        """
        start_ts = time.perf_counter()
        repo = self.repository.get_repository(request.repo_id)
        repo_root = Path(repo.local_path).resolve()
        base_commit = get_git_head_commit(repo_root)
        # 记录任务开始前的主仓库 git 状态，结束时核验零污染
        status_before = get_git_status_porcelain(repo_root)

        # 若未显式指定局部测试，自动按模块名映射关联测试文件
        target_tests = (
            list(request.target_tests)
            if request.target_tests
            else infer_local_tests(repo_root, request.target_module, repo.default_test_dir)
        )
        full_issue_body = request.issue_body
        if request.traceback_text and request.traceback_text not in full_issue_body:
            full_issue_body = f"{full_issue_body}\n\n{request.traceback_text}".strip()

        task = self.repository.create_task(
            repo_id=repo.repo_id,
            base_commit=base_commit,
            target_module=request.target_module,
            issue_title=request.issue_title,
            issue_body=full_issue_body,
            target_tests=target_tests,
            mode=request.mode,
        )
        tracer = TaskTracer(task.task_id, self.repository, event_callback=event_callback)

        # ===== 阶段 1：前置单模块范围预检 =====
        with tracer.span(
            "scope_check",
            tool_name="precheck_single_module_scope",
            input_summary=f"target={request.target_module} | title={request.issue_title}",
        ) as sp:
            decision = precheck_single_module_scope(
                repo_root=repo_root,
                target_module=request.target_module,
                issue_title=request.issue_title,
                issue_body=full_issue_body,
            )
            sp.output_summary = "allowed" if decision.allowed else f"rejected: {decision.reason}"

        if not decision.allowed:
            duration_ms = int((time.perf_counter() - start_ts) * 1000)
            details = {
                "reason": decision.reason,
                "violated_files": decision.mentioned_out_of_scope_files,
                "split_suggestions": decision.split_suggestions,
            }
            tracer.emit("scope_rejected", details)
            self.repository.update_task_result(
                task_id=task.task_id,
                status="scope_rejected",
                impact_report={"scope_rejection": details},
                duration_ms=duration_ms,
            )
            return RepairOutcome(
                task_id=task.task_id,
                status="scope_rejected",
                message=decision.reason,
                scope_rejection_details=details,
                duration_ms=duration_ms,
                main_repo_clean=(get_git_status_porcelain(repo_root) == status_before),
            )

        # ===== 阶段 2：确保 L1 仓库地图与混合检索就绪 =====
        with tracer.span("index", tool_name="RepoIndexer", input_summary=repo.local_path) as sp:
            summary, call_graph = self.indexer.build_index(repo.repo_id, full_rebuild=False)
            all_symbols = [
                {"symbol_id": nid, **attrs} for nid, attrs in call_graph.graph.nodes(data=True)
            ]
            hybrid_index = SymbolHybridIndex(
                enable_dense_embedding=self.settings.enable_dense_embedding,
                embedding_model=self.settings.embedding_model,
            )
            indexed_n = hybrid_index.build(all_symbols, repo_root=repo_root)
            sp.output_summary = (
                f"files={summary.total_files}, symbols={indexed_n}, edges={summary.edge_count}"
            )

        # ===== 阶段 3：报错栈解析与双模式上下文展开 =====
        with tracer.span("context_expand", tool_name=request.mode, input_summary=request.issue_title) as sp:
            parsed_tb = parse_traceback(full_issue_body, repo_root)
            tb_symbol_ids: list[str] = []
            for frame in parsed_tb.frames:
                sym = call_graph.find_symbol_at_line(frame.file_path, frame.line)
                if sym is not None and sym["symbol_id"] not in tb_symbol_ids:
                    tb_symbol_ids.append(sym["symbol_id"])

            query_text = (
                f"{request.issue_title} {parsed_tb.exception_type} "
                f"{parsed_tb.exception_message} {request.issue_body[:400]}"
            )
            if request.mode == "naive_rag":
                expanded = self.context_expander.expand_naive_rag(
                    repo_root=repo_root,
                    target_module=request.target_module,
                    query_text=query_text,
                )
            else:
                expanded = self.context_expander.expand_agentic_graph(
                    call_graph=call_graph,
                    hybrid_index=hybrid_index,
                    target_module=request.target_module,
                    query_text=query_text,
                    traceback_symbol_ids=tb_symbol_ids,
                )
            sp.output_summary = (
                f"mode={expanded.mode}, entries={len(expanded.entry_symbols)}, "
                f"est_tokens={expanded.estimated_tokens}"
            )

        # ===== 阶段 4：故障假设排序（Top-3） =====
        with tracer.span("localize", tool_name="FaultLocalizer", input_summary=request.issue_title) as sp:
            loc_res = self.localizer.localize(
                issue_title=request.issue_title,
                issue_body=full_issue_body,
                target_module=request.target_module,
                expanded_context=expanded,
            )
            sp.prompt_tokens = loc_res.prompt_tokens
            sp.completion_tokens = loc_res.completion_tokens
            sp.output_summary = f"candidates={len(loc_res.candidates)}, cross_module={loc_res.is_cross_module_refactor}"

        tracer.emit("hypotheses_ready", {"candidates": loc_res.candidates})
        if loc_res.is_cross_module_refactor:
            duration_ms = int((time.perf_counter() - start_ts) * 1000)
            reason_msg = loc_res.scope_note or "定位阶段判定该缺陷需跨多模块重构，已按范围约束拦截"
            loc_details: dict[str, Any] = {
                "reason": reason_msg,
                "violated_files": [],
                "split_suggestions": [f"请将修改收敛回单模块 `{request.target_module}` 后重新提交。"],
            }
            tracer.emit("scope_rejected", loc_details)
            self.repository.update_task_result(
                task_id=task.task_id,
                status="scope_rejected",
                hypotheses=loc_res.candidates,
                impact_report={"scope_rejection": loc_details},
                total_prompt_tokens=tracer.total_prompt_tokens,
                total_completion_tokens=tracer.total_completion_tokens,
                duration_ms=duration_ms,
            )
            return RepairOutcome(
                task_id=task.task_id,
                status="scope_rejected",
                message=reason_msg,
                hypotheses=loc_res.candidates,
                scope_rejection_details=loc_details,
                total_prompt_tokens=tracer.total_prompt_tokens,
                total_completion_tokens=tracer.total_completion_tokens,
                duration_ms=duration_ms,
                main_repo_clean=(get_git_status_porcelain(repo_root) == status_before),
            )

        # ===== 阶段 4.5：渐进式按需精读（仅正式模式，按定位候选强制补拉目标方法原文与关键依赖） =====
        if request.mode != "naive_rag" and loc_res.candidates:
            with tracer.span(
                "context_hydrate",
                tool_name="ContextExpander.hydrate_candidates",
                input_summary=f"candidates={len(loc_res.candidates)}",
            ) as sp:
                expanded, hydrated_names = self.context_expander.hydrate_candidates(
                    expanded=expanded,
                    call_graph=call_graph,
                    candidates=loc_res.candidates,
                    target_module=request.target_module,
                )
                sp.output_summary = (
                    f"hydrated={len(hydrated_names)}, est_tokens={expanded.estimated_tokens}"
                )

        # ===== 阶段 5：有界补丁生成 -> AST 三重守卫 -> git worktree 回归闭环（≤3 轮） =====
        max_rounds = max(1, min(request.max_repair_rounds, self.settings.max_repair_rounds))
        feedback_history: list[str] = []
        rounds_used = 0

        for round_no in range(1, max_rounds + 1):
            rounds_used = round_no

            # 5.1 规划本轮 Search-Replace 结构化补丁
            with tracer.span(
                "patch_gen",
                tool_name="PatchPlanner",
                input_summary=f"round={round_no}, feedback_items={len(feedback_history)}",
            ) as sp:
                plan = self.patch_planner.plan_patch(
                    issue_title=request.issue_title,
                    issue_body=full_issue_body,
                    target_module=request.target_module,
                    expanded_context=expanded,
                    hypotheses=loc_res.candidates,
                    previous_feedback=feedback_history,
                    round_no=round_no,
                )
                sp.prompt_tokens = plan.prompt_tokens
                sp.completion_tokens = plan.completion_tokens
                sp.output_summary = f"edits={len(plan.edits)}, rationale={plan.rationale[:120]}"

            # 5.2 AST 三重静态守卫校验
            with tracer.span("ast_guard", tool_name="AstPatchGuard", input_summary=f"round={round_no}") as sp:
                guard = self.ast_guard.validate_and_build(
                    repo_root=repo_root,
                    target_module=request.target_module,
                    edits=plan.edits,
                    call_graph=call_graph,
                )
                sp.output_summary = "ok" if guard.ok else f"{guard.error_code}: {guard.error_message}"
                if not guard.ok:
                    sp.status = "error"

            edits_serialized = [
                {
                    "file_path": e.file_path,
                    "target_symbol": e.target_symbol,
                    "search_block": e.search_block,
                    "replace_block": e.replace_block,
                }
                for e in plan.edits
            ]

            if not guard.ok:
                failure_msg = f"[{guard.error_code}] {guard.error_message}"
                self.repository.add_patch_attempt(
                    task_id=task.task_id,
                    round_no=round_no,
                    rationale=plan.rationale,
                    edits=edits_serialized,
                    unified_diff=guard.unified_diff,
                    ast_valid=guard.ast_valid,
                    scope_valid=guard.scope_valid,
                    contract_valid=guard.contract_valid,
                    test_passed=False,
                    test_summary={},
                    failure_reason=failure_msg,
                )
                tracer.emit(
                    "patch_attempt",
                    {
                        "round": round_no,
                        "ast_valid": guard.ast_valid,
                        "scope_valid": guard.scope_valid,
                        "test_passed": False,
                        "error": failure_msg,
                    },
                )
                refocus_note = ""
                if (
                    request.mode != "naive_rag"
                    and guard.error_code == "INVALID_ARGUMENT"
                    and "search_block" in guard.error_message
                ):
                    expanded, refocus_note = self.context_expander.refocus_on_anchor_miss(
                        expanded=expanded,
                        call_graph=call_graph,
                        target_module=request.target_module,
                        failed_edits=plan.edits,
                    )
                extra_hint = f"\n{refocus_note}，请直接从最新上下文逐字符复制 search_block。" if refocus_note else ""
                feedback_history.append(f"第 {round_no} 轮静态校验未通过：{failure_msg}{extra_hint}")
                continue

            # 5.3 在隔离 git worktree 中运行局部 pytest 回归
            with tracer.span(
                "worktree_test",
                tool_name="WorktreeTestRunner",
                input_summary=f"round={round_no}, tests={target_tests}",
            ) as sp:
                reg = self.worktree_runner.run_regression(
                    repo_root=repo_root,
                    base_commit=base_commit,
                    python_executable=repo.python_executable,
                    updated_files=guard.updated_files,
                    target_tests=target_tests,
                    task_tag=task.task_id,
                )
                sp.output_summary = (
                    f"passed={reg.passed}, ok={reg.passed_count}, fail={reg.failed_count}, "
                    f"dur={reg.duration_sec:.2f}s"
                )
                if not reg.passed:
                    sp.status = "error"

            self.repository.add_patch_attempt(
                task_id=task.task_id,
                round_no=round_no,
                rationale=plan.rationale,
                edits=edits_serialized,
                unified_diff=guard.unified_diff,
                ast_valid=True,
                scope_valid=True,
                contract_valid=True,
                test_passed=reg.passed,
                test_summary=reg.to_summary_dict(),
                failure_reason="" if reg.passed else "LOCAL_PYTEST_FAILED",
            )
            tracer.emit(
                "patch_attempt",
                {
                    "round": round_no,
                    "ast_valid": True,
                    "scope_valid": True,
                    "test_passed": reg.passed,
                    "passed_count": reg.passed_count,
                    "failed_count": reg.failed_count,
                    "diff": guard.unified_diff,
                },
            )

            if not reg.passed:
                tb_note = ""
                if request.mode != "naive_rag":
                    expanded, tb_note = self.context_expander.refocus_on_test_traceback(
                        expanded=expanded,
                        call_graph=call_graph,
                        target_module=request.target_module,
                        pytest_output=reg.output_excerpt,
                    )
                tb_suffix = f"\n{tb_note}" if tb_note else ""
                feedback_history.append(
                    f"第 {round_no} 轮局部测试未通过（passed={reg.passed_count}, failed={reg.failed_count}）：\n"
                    f"{reg.output_excerpt[-2200:]}{tb_suffix}"
                )
                continue

            # ===== 阶段 6：局部测试通过 -> 100% 确定性影响面与一键回滚生成 =====
            with tracer.span("impact_report", tool_name="ImpactAndRollbackGenerator") as sp:
                lsp_client: StdioLspClient | None = None
                try:
                    if request.use_lsp_enrichment:
                        lsp_client = StdioLspClient(
                            repo_root=repo_root,
                            timeout_seconds=self.settings.lsp_timeout_seconds,
                            cache_dir=self.settings.data_dir / "lsp_cache",
                        )
                        if not lsp_client.start():
                            lsp_client = None
                            sp.status = "degraded"
                    impact_report, rollback_plan = self.impact_generator.generate(
                        task_id=task.task_id,
                        target_module=request.target_module,
                        call_graph=call_graph,
                        guard_result=guard,
                        regression_result=reg,
                        indexer=self.indexer,
                        lsp_client=lsp_client,
                    )
                finally:
                    if lsp_client is not None:
                        lsp_client.close()

                pr_path_str = ""
                if request.export_pr:
                    pr_file = export_pr_markdown_file(
                        artifacts_dir=self.settings.artifacts_dir,
                        task_id=task.task_id,
                        issue_title=request.issue_title,
                        rationale=plan.rationale,
                        unified_diff=guard.unified_diff,
                        impact_report=impact_report,
                        rollback_plan=rollback_plan,
                    )
                    pr_path_str = str(pr_file)

                sp.output_summary = (
                    f"1hop={len(impact_report['direct_callers_1hop'])}, "
                    f"2hop={len(impact_report['upstream_entries_2hop'])}"
                )

            duration_ms = int((time.perf_counter() - start_ts) * 1000)
            tracer.emit("impact_ready", {"impact_report": impact_report, "rollback_plan": rollback_plan})
            tracer.emit(
                "task_completed",
                {
                    "status": "succeeded",
                    "rounds_used": round_no,
                    "duration_ms": duration_ms,
                },
            )
            self.repository.update_task_result(
                task_id=task.task_id,
                status="succeeded",
                hypotheses=loc_res.candidates,
                impact_report=impact_report,
                rollback_plan=rollback_plan,
                total_prompt_tokens=tracer.total_prompt_tokens,
                total_completion_tokens=tracer.total_completion_tokens,
                duration_ms=duration_ms,
            )
            return RepairOutcome(
                task_id=task.task_id,
                status="succeeded",
                message=f"第 {round_no} 轮修复通过局部测试，已生成影响面说明与一键回滚方案",
                hypotheses=loc_res.candidates,
                unified_diff=guard.unified_diff,
                impact_report=impact_report,
                rollback_plan=rollback_plan,
                pr_markdown_path=pr_path_str,
                rounds_used=round_no,
                total_prompt_tokens=tracer.total_prompt_tokens,
                total_completion_tokens=tracer.total_completion_tokens,
                duration_ms=duration_ms,
                main_repo_clean=(get_git_status_porcelain(repo_root) == status_before),
            )

        # 达到最大自修复轮次仍未通过，诚实收敛并保留全过程失败证据
        duration_ms = int((time.perf_counter() - start_ts) * 1000)
        tracer.emit("task_failed", {"status": "failed", "rounds_used": rounds_used})
        self.repository.update_task_result(
            task_id=task.task_id,
            status="failed",
            hypotheses=loc_res.candidates,
            impact_report={"failure_history": feedback_history},
            total_prompt_tokens=tracer.total_prompt_tokens,
            total_completion_tokens=tracer.total_completion_tokens,
            duration_ms=duration_ms,
        )
        return RepairOutcome(
            task_id=task.task_id,
            status="failed",
            message=f"达到最大修复轮次（{max_rounds} 轮）仍未通过局部测试，已保留完整尝试记录",
            hypotheses=loc_res.candidates,
            rounds_used=rounds_used,
            total_prompt_tokens=tracer.total_prompt_tokens,
            total_completion_tokens=tracer.total_completion_tokens,
            duration_ms=duration_ms,
            main_repo_clean=(get_git_status_porcelain(repo_root) == status_before),
        )
