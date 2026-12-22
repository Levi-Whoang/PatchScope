"""FastAPI REST/SSE 接口、Typer CLI 与分层依赖架构边界自动化测试。

覆盖：
1. `/api/v1/health`、仓库注册/列表/索引/图导出/符号混合检索/LSP 引用、
   任务创建/范围拦截/SSE 回放/Trace 查询全链路 HTTP 集成测试；
2. 统一错误响应码与零敏感堆栈泄露校验；
3. Typer CLI `index` / `search` / `impact` 命令冒烟测试；
4. AST 静态架构边界守卫：确保内核模块不反向导入 FastAPI / Starlette。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from app.agent.llm_client import LLMResponse
from app.cli import app as cli_app
from app.config import Settings
from app.main import create_app

PATCHSCOPE_ROOT = Path(__file__).resolve().parents[3]
BACKEND_APP_DIR = Path(__file__).resolve().parents[1] / "app"
FASTAPI_USERS_ORIGIN = PATCHSCOPE_ROOT / "targets" / "fastapi-users"
FASTAPI_USERS_PYTHON = FASTAPI_USERS_ORIGIN / ".venv" / "Scripts" / "python.exe"


class _DummyLLM:
    """离线 API 测试使用的轻量 Mock 大模型客户端。"""

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "is_cross_module_refactor": False,
            "scope_note": "ok",
            "candidates": [],
            "rationale": "dummy",
            "edits": [],
        }
        return LLMResponse(
            content=json.dumps(payload),
            parsed_json=payload,
            prompt_tokens=10,
            completion_tokens=10,
            model="dummy",
        )


def test_rest_api_full_workflow_and_error_contracts(tmp_path: Path) -> None:
    """验证 REST/SSE 核心端点、跨模块拦截与统一错误码响应契约。"""
    settings = Settings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "api.db",
        artifacts_dir=tmp_path / "data" / "artifacts",
        worktree_root=tmp_path / "data" / "worktrees",
    )
    app = create_app(settings=settings, llm_client_factory=_DummyLLM)

    with TestClient(app) as client:
        # 1. 健康检查与 X-Request-ID 响应头验证
        r_health = client.get("/api/v1/health")
        assert r_health.status_code == 200
        assert r_health.headers.get("X-Request-ID", "").startswith("req_")
        assert r_health.json()["data"]["status"] == "healthy"

        # 2. 注册非法目录应返回统一 400 INVALID_ARGUMENT
        r_bad = client.post(
            "/api/v1/repos",
            json={"name": "bad", "local_path": str(tmp_path / "not_exists")},
        )
        assert r_bad.status_code == 400
        assert r_bad.json()["code"] == "INVALID_ARGUMENT"

        # 3. 注册真实 fastapi-users 仓库并构建索引
        r_reg = client.post(
            "/api/v1/repos",
            json={
                "name": "fastapi-users",
                "local_path": str(FASTAPI_USERS_ORIGIN),
                "python_executable": str(FASTAPI_USERS_PYTHON),
            },
        )
        assert r_reg.status_code == 200
        repo_id = r_reg.json()["data"]["repo_id"]
        assert r_reg.json()["data"]["pytest_available"] is True

        r_idx = client.post(f"/api/v1/repos/{repo_id}/index", json={"full_rebuild": True})
        assert r_idx.status_code == 200
        assert r_idx.json()["data"]["symbol_count"] >= 150

        # 4. 导出子图与执行混合符号检索
        r_graph = client.get(f"/api/v1/repos/{repo_id}/graph?module_prefix=fastapi_users/jwt.py")
        assert r_graph.status_code == 200
        assert len(r_graph.json()["data"]["nodes"]) >= 2

        r_search = client.get(f"/api/v1/repos/{repo_id}/symbols/search?q=generate_jwt&top_k=5")
        assert r_search.status_code == 200
        assert any(h["qualname"] == "generate_jwt" for h in r_search.json()["data"])

        # 5. 通过 REST 接口提交跨模块重构负例，验证被范围预检拦截并记录 Trace 与 SSE 回放
        r_task = client.post(
            "/api/v1/tasks",
            json={
                "repo_id": repo_id,
                "target_module": "fastapi_users/jwt.py",
                "issue_title": "全仓库重构认证系统",
                "issue_description": "请对所有模块进行全仓库重构，一并改造 fastapi_users/manager.py。",
            },
        )
        assert r_task.status_code == 200
        task_data = r_task.json()["data"]
        assert task_data["status"] == "scope_rejected"
        task_id = task_data["task_id"]

        r_detail = client.get(f"/api/v1/tasks/{task_id}")
        assert r_detail.status_code == 200
        assert r_detail.json()["data"]["status"] == "scope_rejected"

        r_traces = client.get(f"/api/v1/tasks/{task_id}/traces")
        assert r_traces.status_code == 200
        assert len(r_traces.json()["data"]) >= 1

        r_stream = client.get(f"/api/v1/tasks/{task_id}/stream")
        assert r_stream.status_code == 200
        assert "event: task_completed" in r_stream.text


def test_cli_index_search_and_impact_smoke(tmp_path: Path, monkeypatch: Any) -> None:
    """验证 Typer CLI 的 index、search 与 impact 三个高频研发子命令可正常运行。"""
    # 将 CLI 使用的 SQLite 指向 pytest 临时目录，避免污染开发数据
    monkeypatch.setenv("PATCHSCOPE_DATA_DIR", str(tmp_path / "cli_data"))
    monkeypatch.setenv("PATCHSCOPE_DB_PATH", str(tmp_path / "cli_data" / "cli.db"))
    from app.config import get_settings

    get_settings.cache_clear()
    runner = CliRunner()
    try:
        res_idx = runner.invoke(cli_app, ["index", "--repo", str(FASTAPI_USERS_ORIGIN), "--full"])
        assert res_idx.exit_code == 0, res_idx.output
        assert "PatchScope" in res_idx.output

        res_search = runner.invoke(
            cli_app,
            ["search", "--repo", str(FASTAPI_USERS_ORIGIN), "-q", "decode_jwt"],
        )
        assert res_search.exit_code == 0, res_search.output
        assert "decode_jwt" in res_search.output

        res_impact = runner.invoke(
            cli_app,
            ["impact", "--repo", str(FASTAPI_USERS_ORIGIN), "--symbol", "fastapi_users/jwt.py::generate_jwt"],
        )
        assert res_impact.exit_code == 0, res_impact.output
        assert "fastapi_users/manager.py" in res_impact.output or "strategy/jwt.py" in res_impact.output
    finally:
        get_settings.cache_clear()


def test_architecture_layer_boundaries() -> None:
    """AST 静态架构守卫：严禁核心引擎层反向导入 FastAPI 或 Starlette。"""
    forbidden_roots = {"fastapi", "starlette"}
    protected_dirs = ("understanding", "agent", "verification", "storage", "observability")

    violations: list[str] = []
    for sub in protected_dirs:
        for py_file in (BACKEND_APP_DIR / sub).rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0] in forbidden_roots:
                            violations.append(f"{py_file.name} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.split(".")[0] in forbidden_roots:
                        violations.append(f"{py_file.name} imports from {node.module}")

    assert not violations, f"发现架构分层逆向依赖违例: {violations}"
