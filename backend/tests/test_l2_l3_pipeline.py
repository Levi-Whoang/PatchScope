"""L2 推理修复状态机与 L3 沙箱校验/隔离验证层端到端集成测试。

离线零 API 费用运行，直接基于真实 fastapi-users 仓库本地副本驱动：
1. 三重 AST 静态守卫（越界文件拦截、禁改测试文件、语法错误拦截、公共签名契约拦截）；
2. 前置单模块范围预检（拒绝跨模块重构并给出拆分建议）；
3. 端到端单模块 Bug 修复闭环（第 1 轮故意失败触发自修复 -> 第 2 轮在真实 git worktree 通过 pytest ->
   100% 确定性影响面与一键回滚补丁验证 -> 主仓库零污染验证 -> SQLite Trace 完整性验证）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.agent.llm_client import LLMResponse
from app.agent.orchestrator import RepairOrchestrator, RepairRequest
from app.config import Settings
from app.storage.database import DatabaseManager
from app.storage.repository import PatchScopeRepository
from app.understanding.call_graph import RepoIndexer
from app.verification.ast_guard import AstPatchGuard, SearchReplaceEdit

# 定位本地克隆的真实 fastapi-users 靶场仓库及其独立 Python 解释器
PATCHSCOPE_ROOT = Path(__file__).resolve().parents[3]
FASTAPI_USERS_ORIGIN = PATCHSCOPE_ROOT / "targets" / "fastapi-users"
FASTAPI_USERS_PYTHON = FASTAPI_USERS_ORIGIN / ".venv" / "Scripts" / "python.exe"


class ScriptedMockLLM:
    """按调用顺序返回预设 JSON 响应的离线测试大模型替身。"""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        self.calls.append((system_prompt, user_prompt))
        payload = self._responses.pop(0) if self._responses else {}
        return LLMResponse(
            content=json.dumps(payload, ensure_ascii=False),
            parsed_json=payload,
            prompt_tokens=320,
            completion_tokens=110,
            model="mock-coder",
        )


def _clone_buggy_fastapi_users(tmp_path: Path) -> Path:
    """在临时目录构造干净的 fastapi-users 本地 Git 副本并在 jwt.py 注入真实过期时间方向 Bug。"""
    dst = tmp_path / "fastapi_users_copy"
    dst.mkdir(parents=True, exist_ok=True)
    # 仅拷贝源码、测试与配置（避免调用外部 git-upload-pack/sh.exe，速度快且跨环境稳定）
    shutil.copytree(FASTAPI_USERS_ORIGIN / "fastapi_users", dst / "fastapi_users")
    shutil.copytree(FASTAPI_USERS_ORIGIN / "tests", dst / "tests")
    shutil.copy2(FASTAPI_USERS_ORIGIN / "pyproject.toml", dst / "pyproject.toml")

    subprocess.run(["git", "init", "--quiet"], cwd=str(dst), check=True)
    subprocess.run(["git", "config", "user.email", "test@patchscope.local"], cwd=str(dst), check=True)
    subprocess.run(["git", "config", "user.name", "PatchScope Test"], cwd=str(dst), check=True)

    # 注入真实语义缺陷：把 `+ timedelta` 错改为 `- timedelta`，导致签发的 JWT 立刻过期
    jwt_file = dst / "fastapi_users" / "jwt.py"
    original = jwt_file.read_text(encoding="utf-8")
    buggy = original.replace(
        "datetime.now(timezone.utc) + timedelta(seconds=lifetime_seconds)",
        "datetime.now(timezone.utc) - timedelta(seconds=lifetime_seconds)",
        1,
    )
    assert buggy != original
    jwt_file.write_text(buggy, encoding="utf-8")

    # 提交含缺陷的初始基线 Commit，供 git worktree 隔离检出与测试
    subprocess.run(["git", "add", "."], cwd=str(dst), check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "inject buggy jwt expiration"], cwd=str(dst), check=True)
    return dst


def test_ast_guard_blocks_scope_test_syntax_and_contract_violations(tmp_path: Path) -> None:
    """验证 AST 三重静态守卫对越界修改、改测试文件、语法错误与破坏公共签名的拦截能力。"""
    db = DatabaseManager(tmp_path / "guard.db")
    db.init_tables()
    repo_store = PatchScopeRepository(db)
    repo = repo_store.upsert_repository(
        name="fastapi-users",
        local_path=str(FASTAPI_USERS_ORIGIN),
        python_executable=str(FASTAPI_USERS_PYTHON),
        head_commit="test-head",
    )
    _, cg = RepoIndexer(repo_store).build_index(repo.repo_id, full_rebuild=True)
    guard = AstPatchGuard()

    # 1. 跨模块越界拦截（目标仅允许 jwt.py，试图改 manager.py）
    res_scope = guard.validate_and_build(
        repo_root=FASTAPI_USERS_ORIGIN,
        target_module="fastapi_users/jwt.py",
        edits=[
            SearchReplaceEdit(
                file_path="fastapi_users/manager.py",
                target_symbol="BaseUserManager",
                search_block="class BaseUserManager",
                replace_block="class BaseUserManager",
            )
        ],
        call_graph=cg,
    )
    assert not res_scope.ok
    assert res_scope.error_code == "SCOPE_REJECTED"

    # 2. 严禁修改测试文件作弊拦截
    res_test = guard.validate_and_build(
        repo_root=FASTAPI_USERS_ORIGIN,
        target_module="tests/test_jwt.py",
        edits=[
            SearchReplaceEdit(
                file_path="tests/test_jwt.py",
                target_symbol="test_generate_decode_jwt",
                search_block="def test_",
                replace_block="def test_",
            )
        ],
        call_graph=cg,
    )
    assert not res_test.ok
    assert res_test.error_code == "FORBIDDEN_TEST_MODIFICATION"

    # 3. Tree-sitter 语法错误拦截
    res_syn = guard.validate_and_build(
        repo_root=FASTAPI_USERS_ORIGIN,
        target_module="fastapi_users/jwt.py",
        edits=[
            SearchReplaceEdit(
                file_path="fastapi_users/jwt.py",
                target_symbol="generate_jwt",
                search_block='    payload["exp"] = expire',
                replace_block='    payload["exp"] = expire (',
            )
        ],
        call_graph=cg,
    )
    assert not res_syn.ok
    assert not res_syn.ast_valid
    assert res_syn.error_code == "AST_SYNTAX_ERROR"

    # 4. 破坏公共符号必填参数签名拦截（generate_jwt 在 manager.py / strategy/jwt.py 有外部调用方）
    res_contract = guard.validate_and_build(
        repo_root=FASTAPI_USERS_ORIGIN,
        target_module="fastapi_users/jwt.py",
        edits=[
            SearchReplaceEdit(
                file_path="fastapi_users/jwt.py",
                target_symbol="generate_jwt",
                search_block=(
                    "def generate_jwt(\n"
                    "    data: dict,\n"
                    "    secret: SecretType,\n"
                    "    lifetime_seconds: int | None = None,\n"
                    "    algorithm: str = JWT_ALGORITHM,\n"
                    ") -> str:"
                ),
                replace_block=(
                    "def generate_jwt(\n"
                    "    data: dict,\n"
                    "    secret: SecretType,\n"
                    "    new_required_tenant: str,\n"
                    "    lifetime_seconds: int | None = None,\n"
                    "    algorithm: str = JWT_ALGORITHM,\n"
                    ") -> str:"
                ),
            )
        ],
        call_graph=cg,
    )
    assert not res_contract.ok
    assert not res_contract.contract_valid
    assert res_contract.error_code == "CONTRACT_BREAK_DETECTED"

    db.dispose()


def test_orchestrator_rejects_cross_module_refactor_upfront(tmp_path: Path) -> None:
    """验证场景二：故意提交跨模块重构需求时，系统在前置预检即拒绝并给出拆分建议。"""
    settings = Settings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "ps.db",
        artifacts_dir=tmp_path / "data" / "artifacts",
        worktree_root=tmp_path / "data" / "worktrees",
    )
    settings.ensure_runtime_dirs()
    db = DatabaseManager(settings.db_path)
    db.init_tables()
    repo_store = PatchScopeRepository(db)
    repo = repo_store.upsert_repository(
        name="fastapi-users",
        local_path=str(FASTAPI_USERS_ORIGIN),
        python_executable=str(FASTAPI_USERS_PYTHON),
        head_commit="head",
    )

    mock_llm = ScriptedMockLLM([])
    orch = RepairOrchestrator(settings=settings, repository=repo_store, llm_client=mock_llm)
    outcome = orch.run_repair(
        RepairRequest(
            repo_id=repo.repo_id,
            target_module="fastapi_users/jwt.py",
            issue_title="全仓库重构所有鉴权与路由异常",
            issue_body="请同时修改 fastapi_users/jwt.py、fastapi_users/manager.py 和 fastapi_users/router/auth.py 统一重构异常体系。",
        )
    )

    assert outcome.status == "scope_rejected"
    assert len(outcome.scope_rejection_details.get("split_suggestions", [])) >= 1
    # 前置预检拦截时零大模型 Token 消耗
    assert len(mock_llm.calls) == 0
    assert outcome.main_repo_clean is True
    db.dispose()


def test_end_to_end_self_healing_repair_and_rollback_on_fastapi_users(tmp_path: Path) -> None:
    """验证场景一：真实 fastapi-users 单模块 Bug 两轮自修复、Worktree 回归、影响面与一键回滚闭环。"""
    buggy_repo = _clone_buggy_fastapi_users(tmp_path)
    settings = Settings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "ps.db",
        artifacts_dir=tmp_path / "data" / "artifacts",
        worktree_root=tmp_path / "data" / "worktrees",
    )
    settings.ensure_runtime_dirs()
    db = DatabaseManager(settings.db_path)
    db.init_tables()
    repo_store = PatchScopeRepository(db)
    repo = repo_store.upsert_repository(
        name="fastapi-users-buggy",
        local_path=str(buggy_repo),
        python_executable=str(FASTAPI_USERS_PYTHON),
        head_commit="buggy-head",
    )

    # 构造 3 次脚本响应：定位 -> 第 1 轮错误补丁（触发 pytest 失败并进入自修复） -> 第 2 轮正确补丁
    mock_llm = ScriptedMockLLM(
        [
            {
                "is_cross_module_refactor": False,
                "scope_note": "仅需修改 fastapi_users/jwt.py 中 generate_jwt 过期时间计算",
                "candidates": [
                    {
                        "file_path": "fastapi_users/jwt.py",
                        "symbol": "generate_jwt",
                        "confidence": 0.96,
                        "evidence": "Traceback 指向 generate_jwt 签发的 token 立即触发 ExpiredSignatureError",
                        "root_cause_hypothesis": "expire 计算误用减号导致过期时间早于当前时间",
                    }
                ],
            },
            {
                "rationale": "第 1 轮故意给出错误修复以验证有界自修复闭环",
                "edits": [
                    {
                        "file_path": "fastapi_users/jwt.py",
                        "target_symbol": "generate_jwt",
                        "search_block": "        expire = datetime.now(timezone.utc) - timedelta(seconds=lifetime_seconds)",
                        "replace_block": "        expire = datetime.now(timezone.utc) - timedelta(seconds=1)",
                    }
                ],
            },
            {
                "rationale": "第 2 轮根据 pytest ExpiredSignatureError 反馈将减号修正为加号",
                "edits": [
                    {
                        "file_path": "fastapi_users/jwt.py",
                        "target_symbol": "generate_jwt",
                        "search_block": "        expire = datetime.now(timezone.utc) - timedelta(seconds=lifetime_seconds)",
                        "replace_block": "        expire = datetime.now(timezone.utc) + timedelta(seconds=lifetime_seconds)",
                    }
                ],
            },
        ]
    )

    orch = RepairOrchestrator(settings=settings, repository=repo_store, llm_client=mock_llm)
    outcome = orch.run_repair(
        RepairRequest(
            repo_id=repo.repo_id,
            target_module="fastapi_users/jwt.py",
            issue_title="generate_jwt 签发的令牌立即过期",
            issue_body=(
                "调用 generate_jwt 设置 lifetime_seconds=3600 后立即 decode_jwt 报错。\n"
                'Traceback (most recent call last):\n'
                '  File "fastapi_users/jwt.py", line 36, in decode_jwt\n'
                "jwt.exceptions.ExpiredSignatureError: Signature has expired"
            ),
            use_lsp_enrichment=True,
            export_pr=True,
        )
    )

    # 1. 验证在第 2 轮自修复成功通过真实 pytest，且主仓库零污染
    assert outcome.status == "succeeded", f"修复失败: {outcome.message}"
    assert outcome.rounds_used == 2
    assert outcome.main_repo_clean is True
    assert outcome.impact_report["tests_executed"]["passed"] is True
    assert outcome.impact_report["tests_executed"]["passed_count"] >= 2

    # 2. 验证影响面报告包含跨文件 1-hop 上游调用方（经调用图 + LSP 核验）
    caller_files = {c["file_path"] for c in outcome.impact_report["direct_callers_1hop"]}
    assert "fastapi_users/manager.py" in caller_files
    assert "fastapi_users/authentication/strategy/jwt.py" in caller_files

    # 3. 验证正向补丁、反向回滚补丁与 PR Markdown 均已落盘，且 git apply + git apply -R 无损闭环
    fwd_patch = Path(outcome.rollback_plan["forward_patch_file"])
    rev_patch = Path(outcome.rollback_plan["reverse_patch_file"])
    pr_md = Path(outcome.pr_markdown_path)
    assert fwd_patch.is_file() and rev_patch.is_file() and pr_md.is_file()

    apply_ok = subprocess.run(["git", "apply", str(fwd_patch)], cwd=str(buggy_repo), check=False)
    assert apply_ok.returncode == 0
    rollback_ok = subprocess.run(["git", "apply", "-R", str(fwd_patch)], cwd=str(buggy_repo), check=False)
    assert rollback_ok.returncode == 0

    # 4. 验证 SQLite 持久化记录了 2 轮尝试与完整 Trace Span
    attempts = repo_store.list_patch_attempts(outcome.task_id)
    spans = repo_store.list_trace_spans(outcome.task_id)
    assert len(attempts) == 2
    assert attempts[0].test_passed == 0 and attempts[1].test_passed == 1
    assert len(spans) >= 7
    assert outcome.total_prompt_tokens == 960

    db.dispose()


def test_progressive_large_file_skeleton_hydration_and_anchor_refocus(tmp_path: Path) -> None:
    """验证 V2.0 通用大文件渐进式上下文：AST 骨架目录、定位后按需补拉与锚点失配动态重聚焦。"""
    from app.agent.context_expander import ContextExpander
    from app.understanding.hybrid_index import SymbolHybridIndex

    db = DatabaseManager(tmp_path / "progressive.db")
    db.init_tables()
    repo_store = PatchScopeRepository(db)
    repo = repo_store.upsert_repository(
        name="fastapi-users",
        local_path=str(FASTAPI_USERS_ORIGIN),
        python_executable=str(FASTAPI_USERS_PYTHON),
        head_commit="test-head",
    )
    _, cg = RepoIndexer(repo_store).build_index(repo.repo_id, full_rebuild=True)
    all_symbols = [{"symbol_id": nid, **attrs} for nid, attrs in cg.graph.nodes(data=True)]
    hybrid = SymbolHybridIndex(enable_dense_embedding=False)
    hybrid.build(all_symbols, repo_root=FASTAPI_USERS_ORIGIN)

    expander = ContextExpander(max_context_tokens=12000)

    # 1. 对 715 行大文件 fastapi_users/manager.py 执行粗读：应自动输出 AST 骨架且不溢出预算
    expanded = expander.expand_agentic_graph(
        call_graph=cg,
        hybrid_index=hybrid,
        target_module="fastapi_users/manager.py",
        query_text="重置密码令牌校验失败",
        traceback_symbol_ids=[],
    )
    assert expanded.full_target_included is False
    assert "[目标模块 AST 骨架目录]" in expanded.rendered_context
    assert "BaseUserManager.reset_password" in expanded.rendered_context
    assert expanded.estimated_tokens <= 12000

    # 2. 定位后按需补拉目标深处方法正文（模拟阶段 4 -> 5）
    hydrated, added_names = expander.hydrate_candidates(
        expanded=expanded,
        call_graph=cg,
        candidates=[
            {
                "file_path": "fastapi_users/manager.py",
                "symbol": "BaseUserManager.reset_password",
                "confidence": 0.92,
            }
        ],
        target_module="fastapi_users/manager.py",
    )
    assert any("reset_password" in n for n in added_names) or "def reset_password" in hydrated.rendered_context
    assert "def reset_password" in hydrated.rendered_context

    # 3. 锚点失配时动态重聚焦拉取真实行段
    refocused, note = expander.refocus_on_anchor_miss(
        expanded=expanded,
        call_graph=cg,
        target_module="fastapi_users/manager.py",
        failed_edits=[
            SearchReplaceEdit(
                file_path="fastapi_users/manager.py",
                target_symbol="BaseUserManager.on_after_forgot_password",
                search_block="def nonexistent_placeholder_line():",
                replace_block="pass",
            )
        ],
    )
    assert "on_after_forgot_password" in refocused.rendered_context
    assert note != ""

    db.dispose()
