"""PatchScope Typer 命令行接口（CLI）模块。

提供 `index`、`search`、`impact`、`fix`、`serve` 五个子命令，
方便开发者本地直接接入工作流、截图演示以及批跑基准评测集。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import typer
import uvicorn
from rich.console import Console
from rich.table import Table

from app.agent.llm_client import OpenAILLMClient
from app.agent.orchestrator import RepairOrchestrator, RepairRequest
from app.config import get_settings
from app.storage.database import DatabaseManager
from app.storage.repository import PatchScopeRepository
from app.understanding.call_graph import RepoIndexer, get_git_head_commit
from app.understanding.hybrid_index import SymbolHybridIndex

app = typer.Typer(
    name="patchscope",
    help="PatchScope — 面向真实仓库的模块级代码理解与缺陷修复 Coding Agent CLI",
    no_args_is_help=True,
)
console = Console()


def _bootstrap_repo(repo_path: Path, python_exec: str = "") -> tuple[PatchScopeRepository, str]:
    """初始化本地 SQLite 并注册/获取目标仓库 ID。"""
    settings = get_settings()
    db = DatabaseManager(settings.db_path)
    db.init_tables()
    store = PatchScopeRepository(db)
    resolved = repo_path.resolve()

    # 按当前操作系统自动探测靶场自带 .venv 解释器，避免 Linux 容器误用 Windows .exe
    py_path = python_exec
    if not py_path:
        candidates = (
            (".venv/Scripts/python.exe", "venv/Scripts/python.exe")
            if os.name == "nt"
            else (".venv/bin/python", "venv/bin/python")
        )
        for rel in candidates:
            cand = resolved / rel
            if cand.is_file():
                py_path = str(cand)
                break
    py_path = py_path or sys.executable

    repo = store.upsert_repository(
        name=resolved.name,
        local_path=str(resolved),
        python_executable=py_path,
        head_commit=get_git_head_commit(resolved),
    )
    return store, repo.repo_id


@app.command("index")
def cmd_index(
    repo: Path = typer.Option(..., "--repo", exists=True, file_okay=False, help="本地 Git 仓库路径"),
    full: bool = typer.Option(False, "--full", help="强制全量重建索引，忽略 SHA-256 缓存"),
) -> None:
    """扫描目标仓库并构建 Tree-sitter + NetworkX 依赖调用图。"""
    store, repo_id = _bootstrap_repo(repo)
    summary, _ = RepoIndexer(store).build_index(repo_id=repo_id, full_rebuild=full)
    table = Table(title="PatchScope 仓库地图索引结果")
    table.add_column("指标", style="cyan")
    table.add_column("值", style="green")
    table.add_row("Repo ID", summary.repo_id)
    table.add_row("HEAD Commit", summary.head_commit[:12])
    table.add_row("扫描源码文件数", str(summary.total_files))
    table.add_row("本次解析 / 缓存跳过", f"{summary.parsed_files} / {summary.skipped_files}")
    table.add_row("提取代码符号数", str(summary.symbol_count))
    table.add_row("构建依赖调用边数", str(summary.edge_count))
    console.print(table)


@app.command("search")
def cmd_search(
    repo: Path = typer.Option(..., "--repo", exists=True, file_okay=False, help="本地 Git 仓库路径"),
    query: str = typer.Option(..., "--query", "-q", help="检索关键词或报错描述"),
    module: str = typer.Option("", "--module", help="可选模块路径前缀过滤"),
    top_k: int = typer.Option(8, "--top-k", "-k", help="返回候选符号数"),
) -> None:
    """在已索引仓库上执行符号级 BM25 + 向量 RRF 混合检索。"""
    store, repo_id = _bootstrap_repo(repo)
    _, cg = RepoIndexer(store).build_index(repo_id=repo_id, full_rebuild=False)
    all_symbols = [{"symbol_id": nid, **attrs} for nid, attrs in cg.graph.nodes(data=True)]
    idx = SymbolHybridIndex(enable_dense_embedding=get_settings().enable_dense_embedding)
    idx.build(all_symbols)
    hits = idx.search(query=query, top_k=top_k, module_prefix=module or None)

    table = Table(title=f"混合检索结果（Top-{len(hits)}）")
    table.add_column("#", justify="right")
    table.add_column("文件:行号", style="cyan")
    table.add_column("符号限定名", style="magenta")
    table.add_column("BM25", justify="right")
    table.add_column("Vec", justify="right")
    table.add_column("RRF", justify="right", style="green")
    for i, h in enumerate(hits, start=1):
        table.add_row(
            str(i),
            f"{h.file_path}:{h.start_line}",
            h.qualname,
            f"{h.bm25_score:.3f}",
            f"{h.vector_score:.3f}",
            f"{h.rrf_score:.5f}",
        )
    console.print(table)


@app.command("impact")
def cmd_impact(
    repo: Path = typer.Option(..., "--repo", exists=True, file_okay=False, help="本地 Git 仓库路径"),
    symbol: str = typer.Option(..., "--symbol", help="目标符号子串，如 fastapi_users/jwt.py::generate_jwt"),
    depth: int = typer.Option(2, "--depth", help="反向影响面追踪跳数（1 或 2）"),
) -> None:
    """基于调用图查询指定符号的上游 1-hop / 2-hop 影响面。"""
    store, repo_id = _bootstrap_repo(repo)
    _, cg = RepoIndexer(store).build_index(repo_id=repo_id, full_rebuild=False)
    matched = [nid for nid in cg.graph.nodes if symbol in nid]
    if not matched:
        console.print(f"[red]未找到匹配符号: {symbol}[/red]")
        raise typer.Exit(code=1)

    target_sid = matched[0]
    callers = cg.get_callers(target_sid, max_depth=depth)
    table = Table(title=f"影响面分析：{target_sid}")
    table.add_column("跳数", justify="center")
    table.add_column("上游文件:行号", style="cyan")
    table.add_column("调用方符号", style="yellow")
    table.add_column("边类型", style="green")
    for c in callers:
        table.add_row(str(c["depth"]), f"{c['file_path']}:{c['call_line']}", c["qualname"], c["edge_type"])
    console.print(table)


@app.command("fix")
def cmd_fix(
    repo: Path = typer.Option(..., "--repo", exists=True, file_okay=False, help="本地 Git 仓库路径"),
    module: str = typer.Option(..., "--module", help="允许修改的目标单模块路径"),
    title: str = typer.Option(..., "--title", help="Issue 标题"),
    issue_file: Path = typer.Option(..., "--issue-file", exists=True, help="包含 Issue 描述与报错栈的文本文件"),
    mode: str = typer.Option("agentic_graph", "--mode", help="agentic_graph 或 naive_rag"),
    max_rounds: int = typer.Option(3, "--max-rounds", help="最大自修复轮次"),
) -> None:
    """执行端到端单模块 Bug 定位、AST 守卫、Worktree 局部回归与影响面/回滚输出。"""
    settings = get_settings()
    store, repo_id = _bootstrap_repo(repo)
    llm = OpenAILLMClient(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        timeout_seconds=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
    )
    orch = RepairOrchestrator(settings=settings, repository=store, llm_client=llm)
    outcome = orch.run_repair(
        RepairRequest(
            repo_id=repo_id,
            target_module=module,
            issue_title=title,
            issue_body=issue_file.read_text(encoding="utf-8"),
            mode=mode,
            max_repair_rounds=max_rounds,
        )
    )
    console.print_json(
        json.dumps(
            {
                "task_id": outcome.task_id,
                "status": outcome.status,
                "message": outcome.message,
                "rounds_used": outcome.rounds_used,
                "duration_ms": outcome.duration_ms,
                "pr_markdown_path": outcome.pr_markdown_path,
                "rollback_plan": outcome.rollback_plan,
            },
            ensure_ascii=False,
        )
    )


@app.command("serve")
def cmd_serve(
    host: str = typer.Option("127.0.0.1", "--host", help="监听主机"),
    port: int = typer.Option(8000, "--port", help="监听端口"),
) -> None:
    """启动 PatchScope FastAPI 后端服务。"""
    uvicorn.run("app.main:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    app()
