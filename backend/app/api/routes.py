"""PatchScope 核心 REST API 与 SSE 进度流路由模块。

实现《2-2 接口设计说明书》规划的全部 14 个核心接口，涵盖：
系统探活、目标仓库注册与索引、调用子图与混合检索、LSP 精确引用、
单模块修复任务执行/SSE 订阅/PR 导出、Trace 追踪查询与历史评测读取。
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from app import __version__
from app.agent.llm_client import LLMClientProtocol, OpenAILLMClient
from app.agent.orchestrator import RepairOrchestrator, RepairRequest
from app.api.schemas import (
    ApiResponse,
    RepoCreateRequest,
    RepoIndexRequest,
    SymbolReferenceRequest,
    TaskCreateRequest,
)
from app.config import Settings
from app.exceptions import IndexNotReadyError, InvalidArgumentError, RepoNotFoundError
from app.storage.repository import PatchScopeRepository
from app.understanding.call_graph import RepoIndexer, get_git_head_commit
from app.understanding.hybrid_index import SymbolHybridIndex
from app.understanding.lsp_client import StdioLspClient
from app.verification.pr_exporter import export_pr_markdown_file


class AppRuntimeState:
    """挂接在 FastAPI `app.state` 上的运行时依赖容器。

    属性:
        settings: 全局配置对象
        repository: SQLite 数据仓储
        llm_client_factory: 可注入的大模型客户端构造工厂（方便离线测试替换 Mock）
        event_queues: 异步任务的内存 SSE 事件队列映射 `{task_id: queue.Queue}`
    """

    def __init__(
        self,
        settings: Settings,
        repository: PatchScopeRepository,
        llm_client_factory: Any = None,
    ) -> None:
        """初始化 FastAPI 运行时状态容器。"""
        self.settings = settings
        self.repository = repository
        self.llm_client_factory = llm_client_factory
        self.event_queues: dict[str, queue.Queue[dict[str, Any] | None]] = {}

    def build_llm_client(self) -> LLMClientProtocol:
        """构建真实或测试注入的大模型推理客户端。"""
        if callable(self.llm_client_factory):
            return self.llm_client_factory()
        return OpenAILLMClient(
            api_key=self.settings.llm_api_key,
            base_url=self.settings.llm_base_url,
            model=self.settings.llm_model,
            timeout_seconds=self.settings.llm_timeout_seconds,
            max_retries=self.settings.llm_max_retries,
        )


def _state(request: Request) -> AppRuntimeState:
    """从 FastAPI 请求对象中提取运行时依赖容器。"""
    return request.app.state.runtime


def _ok(request: Request, data: Any, message: str = "success") -> ApiResponse:
    """构造带统一 request_id 的标准成功响应。"""
    return ApiResponse(
        code="OK",
        message=message,
        request_id=str(getattr(request.state, "request_id", "")),
        data=data,
    )


def _detect_python_executable(repo_root: Path, requested: str) -> str:
    """解析并校验靶场仓库的 Python 解释器路径（按操作系统优先检测靶场自带 .venv）。"""
    if requested.strip():
        return str(Path(requested).resolve())
    candidates = (
        (".venv/Scripts/python.exe", "venv/Scripts/python.exe")
        if os.name == "nt"
        else (".venv/bin/python", "venv/bin/python")
    )
    for rel in candidates:
        cand = repo_root / rel
        if cand.is_file():
            return str(cand.resolve())
    return sys.executable


def _resolve_local_directory(raw_path: str) -> Path:
    """解析本地代码目录路径（支持去引号、普通目录及 Docker 容器内 `/targets` 自动路径映射）。"""
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        raise InvalidArgumentError("本地代码目录路径不能为空", {"local_path": raw_path})

    direct = Path(cleaned).expanduser()
    if direct.is_dir():
        return direct.resolve()

    # Docker 容器场景兼容：若用户直接粘贴了宿主机路径（如 D:\...\targets\starlette），自动映射到挂载目录 /targets
    targets_mount = Path("/targets")
    if targets_mount.is_dir():
        norm = cleaned.replace("\\", "/").rstrip("/")
        lower = norm.lower()
        candidates: list[Path] = []
        marker = "/targets/"
        if marker in lower:
            idx = lower.rfind(marker)
            sub = norm[idx + len(marker) :].lstrip("/")
            if sub:
                candidates.append(targets_mount / sub)
        if lower.startswith("targets/"):
            candidates.append(targets_mount / norm[len("targets/") :])
        leaf = norm.split("/")[-1]
        if leaf and leaf not in (".", ".."):
            candidates.append(targets_mount / leaf)
        for cand in candidates:
            if cand.is_dir():
                return cand.resolve()

    hint = (
        "（当前运行在 Docker 容器内，请把项目放到宿主机 targets/ 目录下，填写 /targets/<目录名> 或直接粘贴宿主机 targets 下路径）"
        if targets_mount.is_dir()
        else ""
    )
    raise InvalidArgumentError(
        f"指定本地代码目录不存在或无法访问: {cleaned}{hint}",
        {"local_path": raw_path},
    )


def _check_pytest_available(python_executable: str) -> bool:
    """快速探活目标解释器是否已安装 pytest。"""
    try:
        proc = subprocess.run(
            [python_executable, "-m", "pytest", "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return proc.returncode == 0
    except OSError:
        return False


def create_api_router() -> APIRouter:
    """创建并注册全部 `/api/v1` 业务接口路由。"""
    router = APIRouter(prefix="/api/v1")

    @router.get("/health", response_model=ApiResponse, tags=["system"])
    def health_check(request: Request) -> ApiResponse:
        """系统探活接口：返回版本及 Git/Python 运行环境状态。"""
        return _ok(
            request,
            {
                "status": "healthy",
                "version": __version__,
                "git_available": shutil.which("git") is not None,
                "python_version": sys.version.split()[0],
            },
        )

    @router.post("/repos", response_model=ApiResponse, tags=["repos"])
    def register_repo(payload: RepoCreateRequest, request: Request) -> ApiResponse:
        """注册本地代码目录（支持任意普通目录或 Git 仓库）并自动探测 Python 与 pytest 环境。"""
        repo_root = _resolve_local_directory(payload.local_path)
        is_git_repo = (repo_root / ".git").exists()
        py_exec = _detect_python_executable(repo_root, payload.python_executable)
        py_valid = Path(py_exec).is_file()
        pytest_ok = _check_pytest_available(py_exec) if py_valid else False
        head_commit = get_git_head_commit(repo_root) if is_git_repo else "local-dir"
        repo_name = payload.name.strip() or repo_root.name

        repo = _state(request).repository.upsert_repository(
            name=repo_name,
            local_path=str(repo_root),
            python_executable=py_exec,
            head_commit=head_commit,
            default_test_dir=payload.default_test_dir,
        )
        return _ok(
            request,
            {
                "repo_id": repo.repo_id,
                "name": repo.name,
                "local_path": repo.local_path,
                "python_executable": repo.python_executable,
                "head_commit": repo.head_commit,
                "is_git_repo": is_git_repo,
                "index_status": repo.index_status,
                "python_valid": py_valid,
                "pytest_available": pytest_ok,
            },
        )

    @router.get("/repos", response_model=ApiResponse, tags=["repos"])
    def list_repos(request: Request) -> ApiResponse:
        """查询所有已注册目标仓库及其索引统计信息。"""
        repos = _state(request).repository.list_repositories()
        return _ok(
            request,
            [
                {
                    "repo_id": r.repo_id,
                    "name": r.name,
                    "local_path": r.local_path,
                    "head_commit": r.head_commit,
                    "index_status": r.index_status,
                    "symbol_count": r.symbol_count,
                    "edge_count": r.edge_count,
                    "updated_at": r.updated_at,
                }
                for r in repos
            ],
        )

    @router.post("/repos/{repo_id}/index", response_model=ApiResponse, tags=["understanding"])
    def trigger_repo_index(
        repo_id: str,
        request: Request,
        payload: RepoIndexRequest | None = None,
    ) -> ApiResponse:
        """触发指定仓库的全量或增量 AST 地图与调用图构建。"""
        full_rebuild = payload.full_rebuild if payload is not None else False
        indexer = RepoIndexer(_state(request).repository)
        summary, _ = indexer.build_index(repo_id=repo_id, full_rebuild=full_rebuild)
        return _ok(
            request,
            {
                "repo_id": summary.repo_id,
                "head_commit": summary.head_commit,
                "total_files": summary.total_files,
                "parsed_files": summary.parsed_files,
                "skipped_files": summary.skipped_files,
                "symbol_count": summary.symbol_count,
                "edge_count": summary.edge_count,
            },
        )

    @router.get("/repos/{repo_id}/graph", response_model=ApiResponse, tags=["understanding"])
    def get_repo_graph(
        repo_id: str,
        request: Request,
        center_symbol_id: str | None = Query(default=None, description="可选中心符号 ID"),
        module_prefix: str | None = Query(default=None, description="可选模块路径前缀"),
        max_nodes: int = Query(default=120, ge=10, le=500),
    ) -> ApiResponse:
        """获取指定仓库的依赖与调用子图（供 React Cytoscape/SVG 渲染）。"""
        repo_store = _state(request).repository
        repo = repo_store.get_repository(repo_id)
        if repo.index_status != "ready":
            raise IndexNotReadyError("仓库索引尚未就绪，请先执行 /index 接口构建地图")
        cg = RepoIndexer(repo_store).load_graph_from_db(repo_id)
        return _ok(
            request,
            cg.export_subgraph(
                center_symbol_id=center_symbol_id,
                module_prefix=module_prefix,
                max_nodes=max_nodes,
            ),
        )

    @router.get("/repos/{repo_id}/symbols/search", response_model=ApiResponse, tags=["understanding"])
    def search_repo_symbols(
        repo_id: str,
        request: Request,
        q: str = Query(..., min_length=1, description="检索关键词或报错描述"),
        module_prefix: str | None = Query(default=None),
        top_k: int = Query(default=8, ge=1, le=30),
    ) -> ApiResponse:
        """执行符号级 BM25 + 向量 RRF 混合检索。"""
        st = _state(request)
        repo = st.repository.get_repository(repo_id)
        if repo.index_status != "ready":
            raise IndexNotReadyError("仓库索引尚未就绪，请先构建仓库地图")
        cg = RepoIndexer(st.repository).load_graph_from_db(repo_id)
        all_symbols = [{"symbol_id": nid, **attrs} for nid, attrs in cg.graph.nodes(data=True)]
        idx = SymbolHybridIndex(
            enable_dense_embedding=st.settings.enable_dense_embedding,
            embedding_model=st.settings.embedding_model,
        )
        idx.build(all_symbols)
        hits = idx.search(query=q, top_k=top_k, module_prefix=module_prefix)
        return _ok(
            request,
            [
                {
                    "symbol_id": h.symbol_id,
                    "file_path": h.file_path,
                    "qualname": h.qualname,
                    "kind": h.kind,
                    "start_line": h.start_line,
                    "end_line": h.end_line,
                    "signature": h.signature,
                    "bm25_score": h.bm25_score,
                    "vector_score": h.vector_score,
                    "rrf_score": h.rrf_score,
                }
                for h in hits
            ],
        )

    @router.post("/repos/{repo_id}/symbols/references", response_model=ApiResponse, tags=["understanding"])
    def query_lsp_references(
        repo_id: str,
        payload: SymbolReferenceRequest,
        request: Request,
    ) -> ApiResponse:
        """调用 LSP 查询指定行列处符号的精确定义与全仓引用。"""
        st = _state(request)
        repo = st.repository.get_repository(repo_id)
        lsp = StdioLspClient(
            repo_root=Path(repo.local_path),
            timeout_seconds=st.settings.lsp_timeout_seconds,
            cache_dir=st.settings.data_dir / "lsp_cache",
        )
        try:
            started = lsp.start()
            defs = lsp.find_definition(payload.file_path, payload.line, payload.character) if started else []
            refs = (
                lsp.find_references(
                    payload.file_path,
                    payload.line,
                    payload.character,
                    include_declaration=payload.include_declaration,
                )
                if started
                else []
            )
        finally:
            lsp.close()

        return _ok(
            request,
            {
                "lsp_available": started,
                "definitions": [
                    {
                        "file_path": d.file_path,
                        "line": d.line,
                        "character": d.character,
                        "preview": d.preview,
                    }
                    for d in defs
                ],
                "references": [
                    {
                        "file_path": r.file_path,
                        "line": r.line,
                        "character": r.character,
                        "preview": r.preview,
                    }
                    for r in refs
                ],
            },
        )

    @router.post("/tasks", response_model=ApiResponse, tags=["tasks"])
    def create_repair_task(payload: TaskCreateRequest, request: Request) -> ApiResponse:
        """创建并执行单模块缺陷定位与修复任务（支持同步返回或后台 SSE 推送）。"""
        st = _state(request)
        # 先验证仓库存在性，避免错误延迟暴露
        st.repository.get_repository(payload.repo_id)
        llm_client = st.build_llm_client()
        orch = RepairOrchestrator(
            settings=st.settings,
            repository=st.repository,
            llm_client=llm_client,
        )
        req = RepairRequest(
            repo_id=payload.repo_id,
            target_module=payload.target_module,
            issue_title=payload.issue_title,
            issue_body=payload.issue_description,
            traceback_text=payload.traceback_text,
            target_tests=payload.target_tests,
            mode=payload.mode,
            max_repair_rounds=payload.max_repair_rounds,
            use_lsp_enrichment=payload.use_lsp_enrichment,
            export_pr=True,
        )

        if not payload.async_run:
            outcome = orch.run_repair(req)
            return _ok(
                request,
                {
                    "task_id": outcome.task_id,
                    "status": outcome.status,
                    "message": outcome.message,
                    "rounds_used": outcome.rounds_used,
                    "hypotheses": outcome.hypotheses,
                    "unified_diff": outcome.unified_diff,
                    "impact_report": outcome.impact_report,
                    "rollback_plan": outcome.rollback_plan,
                    "pr_markdown_path": outcome.pr_markdown_path,
                    "scope_rejection_details": outcome.scope_rejection_details,
                    "total_prompt_tokens": outcome.total_prompt_tokens,
                    "total_completion_tokens": outcome.total_completion_tokens,
                    "duration_ms": outcome.duration_ms,
                    "main_repo_clean": outcome.main_repo_clean,
                },
            )

        # 异步后台执行模式：创建内存事件队列供 /stream SSE 订阅
        evt_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        created_holder: dict[str, str] = {}
        ready_evt = threading.Event()

        def _worker() -> None:
            """后台异步执行单模块修复并将实时事件写入 SSE 队列。"""

            def _on_event(evt_type: str, data: dict[str, Any]) -> None:
                """将单条状态事件压入对应任务的内存事件队列。"""
                evt_queue.put({"event": evt_type, "data": data})

            try:
                outcome = orch.run_repair(req, event_callback=_on_event)
                created_holder["task_id"] = outcome.task_id
                st.event_queues[outcome.task_id] = evt_queue
                ready_evt.set()
            except Exception as exc:
                evt_queue.put({"event": "task_failed", "data": {"error": str(exc)}})
                ready_evt.set()
            finally:
                evt_queue.put(None)

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        # 最多短暂等待任务记录创建完成以拿到 task_id；若未及时回传则查最新一条
        ready_evt.wait(timeout=0.5)
        tid = created_holder.get("task_id")
        if not tid:
            latest = st.repository.list_tasks(limit=1)
            tid = latest[0].task_id if latest else "pending"
            st.event_queues[tid] = evt_queue
        return _ok(request, {"task_id": tid, "status": "running", "stream_url": f"/api/v1/tasks/{tid}/stream"})

    @router.get("/tasks", response_model=ApiResponse, tags=["tasks"])
    def list_repair_tasks(
        request: Request,
        limit: int = Query(default=30, ge=1, le=200),
    ) -> ApiResponse:
        """分页返回历史修复任务列表。"""
        tasks = _state(request).repository.list_tasks(limit=limit)
        return _ok(
            request,
            [
                {
                    "task_id": t.task_id,
                    "repo_id": t.repo_id,
                    "target_module": t.target_module,
                    "issue_title": t.issue_title,
                    "mode": t.mode,
                    "status": t.status,
                    "total_prompt_tokens": t.total_prompt_tokens,
                    "total_completion_tokens": t.total_completion_tokens,
                    "duration_ms": t.duration_ms,
                    "created_at": t.created_at,
                    "finished_at": t.finished_at,
                }
                for t in tasks
            ],
        )

    @router.get("/tasks/{task_id}", response_model=ApiResponse, tags=["tasks"])
    def get_repair_task(task_id: str, request: Request) -> ApiResponse:
        """查询单个任务的完整结果（假设、逐轮补丁尝试、影响面与一键回滚方案）。"""
        repo_store = _state(request).repository
        t = repo_store.get_task(task_id)
        attempts = repo_store.list_patch_attempts(task_id)
        return _ok(
            request,
            {
                "task_id": t.task_id,
                "repo_id": t.repo_id,
                "base_commit": t.base_commit,
                "target_module": t.target_module,
                "target_tests": json.loads(t.target_tests_json or "[]"),
                "issue_title": t.issue_title,
                "issue_body": t.issue_body,
                "mode": t.mode,
                "status": t.status,
                "hypotheses": json.loads(t.hypotheses_json or "[]"),
                "impact_report": json.loads(t.impact_report_json or "{}"),
                "rollback_plan": json.loads(t.rollback_plan_json or "{}"),
                "attempts": [
                    {
                        "round_no": a.round_no,
                        "rationale": a.rationale,
                        "unified_diff": a.unified_diff,
                        "ast_valid": bool(a.ast_valid),
                        "scope_valid": bool(a.scope_valid),
                        "contract_valid": bool(a.contract_valid),
                        "test_passed": bool(a.test_passed),
                        "test_summary": json.loads(a.test_summary_json or "{}"),
                        "failure_reason": a.failure_reason,
                        "created_at": a.created_at,
                    }
                    for a in attempts
                ],
                "total_prompt_tokens": t.total_prompt_tokens,
                "total_completion_tokens": t.total_completion_tokens,
                "duration_ms": t.duration_ms,
                "created_at": t.created_at,
                "finished_at": t.finished_at,
            },
        )

    @router.get("/tasks/{task_id}/stream", tags=["tasks"])
    async def stream_task_events(task_id: str, request: Request) -> StreamingResponse:
        """通过 Server-Sent Events 实时推送任务执行事件（已结束任务回放历史 Span）。"""
        st = _state(request)
        task = st.repository.get_task(task_id)
        q = st.event_queues.get(task_id)

        async def _event_gen():
            """异步生成器：按标准 SSE 格式输出实时任务事件或历史 Span 回放。"""
            if q is not None:
                while True:
                    try:
                        item = q.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.1)
                        continue
                    if item is None:
                        break
                    yield f"event: {item['event']}\ndata: {json.dumps(item['data'], ensure_ascii=False)}\n\n"
                st.event_queues.pop(task_id, None)
            else:
                # 若任务已同步完成，则基于数据库 Span 构造完整回放事件流
                for sp in st.repository.list_trace_spans(task_id):
                    payload = {
                        "stage": sp.stage_name,
                        "tool": sp.tool_name,
                        "output": sp.output_summary,
                        "duration_ms": sp.duration_ms,
                        "status": sp.status,
                    }
                    yield f"event: stage_completed\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                yield f"event: task_completed\ndata: {json.dumps({'status': task.status}, ensure_ascii=False)}\n\n"

        return StreamingResponse(_event_gen(), media_type="text/event-stream")

    @router.post("/tasks/{task_id}/export-pr", response_model=ApiResponse, tags=["tasks"])
    def export_task_pr(task_id: str, request: Request) -> ApiResponse:
        """根据已成功任务重新渲染并导出标准 Pull Request Markdown 审查文档。"""
        st = _state(request)
        task = st.repository.get_task(task_id)
        attempts = st.repository.list_patch_attempts(task_id)
        passed = [a for a in attempts if a.test_passed == 1]
        if not passed:
            raise RepoNotFoundError("该任务尚无通过局部测试的有效补丁，无法导出 PR")
        best = passed[-1]
        out_file = export_pr_markdown_file(
            artifacts_dir=st.settings.artifacts_dir,
            task_id=task.task_id,
            issue_title=task.issue_title,
            rationale=best.rationale,
            unified_diff=best.unified_diff,
            impact_report=json.loads(task.impact_report_json or "{}"),
            rollback_plan=json.loads(task.rollback_plan_json or "{}"),
        )
        return _ok(
            request,
            {
                "pr_markdown_path": str(out_file),
                "content": out_file.read_text(encoding="utf-8"),
            },
        )

    @router.get("/tasks/{task_id}/traces", response_model=ApiResponse, tags=["observability"])
    def get_task_traces(task_id: str, request: Request) -> ApiResponse:
        """查询指定任务的完整全链路 Trace Span 与 Token/耗时明细。"""
        repo_store = _state(request).repository
        repo_store.get_task(task_id)
        spans = repo_store.list_trace_spans(task_id)
        return _ok(
            request,
            [
                {
                    "span_id": s.span_id,
                    "stage_name": s.stage_name,
                    "tool_name": s.tool_name,
                    "input_summary": s.input_summary,
                    "output_summary": s.output_summary,
                    "prompt_tokens": s.prompt_tokens,
                    "completion_tokens": s.completion_tokens,
                    "duration_ms": s.duration_ms,
                    "status": s.status,
                    "created_at": s.created_at,
                }
                for s in spans
            ],
        )

    @router.get("/evals", response_model=ApiResponse, tags=["observability"])
    def list_eval_reports(
        request: Request,
        limit: int = Query(default=20, ge=1, le=100),
    ) -> ApiResponse:
        """查询历史离线符号定位与单模块 Bug 修复评测报告。"""
        runs = _state(request).repository.list_eval_runs(limit=limit)
        return _ok(
            request,
            [
                {
                    "run_id": r.run_id,
                    "repo_id": r.repo_id,
                    "eval_type": r.eval_type,
                    "mode": r.mode,
                    "benchmark_hash": r.benchmark_hash,
                    "model_name": r.model_name,
                    "metrics": json.loads(r.metrics_json or "{}"),
                    "created_at": r.created_at,
                }
                for r in runs
            ],
        )

    return router
