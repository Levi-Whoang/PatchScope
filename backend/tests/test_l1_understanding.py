"""L1 仓库理解层自动化单元测试与真实 fastapi-users 靶场集成验证。

覆盖：
1. Tree-sitter AST 解析、语法错误识别与 FastAPI 路由/Depends 增强规则；
2. SQLite WAL 持久化与 NetworkX 依赖调用图构建及重载；
3. 真实 jedi-language-server LSP JSON-RPC 跨文件定义与引用定位；
4. 符号级 BM25 + 向量 RRF 混合检索排序。
"""

from __future__ import annotations

import sys
from pathlib import Path

from app.storage.database import DatabaseManager
from app.storage.repository import PatchScopeRepository
from app.understanding.ast_parser import PythonAstParser
from app.understanding.call_graph import RepoIndexer
from app.understanding.hybrid_index import SymbolHybridIndex
from app.understanding.lsp_client import StdioLspClient

# 定位本地克隆的真实 fastapi-users 靶场仓库根目录
FASTAPI_USERS_REPO = (
    Path(__file__).resolve().parents[3] / "targets" / "fastapi-users"
)


def test_ast_parser_fastapi_route_depends_and_syntax() -> None:
    """验证 Tree-sitter 能正确识别 FastAPI 路由、Depends 注入、必填参数与语法错误。"""
    parser = PythonAstParser()
    sample_code = '''"""示例路由模块。"""
from fastapi import APIRouter, Depends
from .service import get_current_user, compute_price

router = APIRouter()

@router.post("/orders")
async def create_order(amount: float, user=Depends(get_current_user), discount: float = 0.0):
    """创建订单接口。"""
    return compute_price(amount, discount)
'''
    parsed = parser.parse_source("app/router/orders.py", sample_code)
    assert not parsed.has_syntax_error

    # 验证路由符号被标记为 kind="route" 且提取了必填参数（排除带默认值的 discount）
    route_sym = next(s for s in parsed.symbols if s.qualname == "create_order")
    assert route_sym.kind == "route"
    assert "amount" in route_sym.required_params
    assert "discount" not in route_sym.required_params

    # 验证同时捕获了 Depends(get_current_user) 与显式调用 compute_price
    depends_targets = [c.callee_expr for c in route_sym.callsites if c.is_fastapi_depends]
    normal_calls = [c.callee_expr for c in route_sym.callsites if not c.is_fastapi_depends]
    assert "get_current_user" in depends_targets
    assert "compute_price" in normal_calls

    # 验证语法错误检测可精确捕获缺失冒号等非法语法
    broken_code = "def broken(a, b)\n    return a + b\n"
    ok, errors = parser.check_syntax(broken_code)
    assert not ok
    assert len(errors) >= 1
    assert errors[0]["line"] == 1


def test_real_fastapi_users_graph_and_hybrid_search(tmp_path: Path) -> None:
    """在真实 fastapi-users 仓库上验证建图、SQLite 重载、反向调用链与混合检索。"""
    assert FASTAPI_USERS_REPO.is_dir(), f"靶场目录不存在: {FASTAPI_USERS_REPO}"

    db = DatabaseManager(tmp_path / "test_patchscope.db")
    db.init_tables()
    repo_store = PatchScopeRepository(db)
    repo = repo_store.upsert_repository(
        name="fastapi-users",
        local_path=str(FASTAPI_USERS_REPO),
        python_executable=sys.executable,
        head_commit="test-head",
    )

    indexer = RepoIndexer(repo_store)
    summary, cg = indexer.build_index(repo.repo_id, full_rebuild=True)

    # 验证 30+ 真实源码文件被完整扫描并产出丰富的符号与调用边
    assert summary.total_files >= 30
    assert summary.symbol_count >= 150
    assert summary.edge_count >= 150

    # 验证第二次增量构建命中 SHA-256 缓存跳过未变更文件
    inc_summary, _ = indexer.build_index(repo.repo_id, full_rebuild=False)
    assert inc_summary.skipped_files == summary.total_files
    assert inc_summary.parsed_files == 0

    # 验证从 SQLite 重新加载的图与内存图节点数一致
    reloaded = indexer.load_graph_from_db(repo.repo_id)
    assert reloaded.graph.number_of_nodes() == cg.graph.number_of_nodes()

    # 验证能够定位到 fastapi_users/jwt.py::generate_jwt 并找到上游调用方
    jwt_gen_id = f"{repo.repo_id}:fastapi_users/jwt.py::generate_jwt"
    assert reloaded.get_symbol(jwt_gen_id) is not None
    callers = reloaded.get_callers(jwt_gen_id, max_depth=2)
    caller_files = {c["file_path"] for c in callers}
    assert "fastapi_users/manager.py" in caller_files or "fastapi_users/authentication/strategy/jwt.py" in caller_files

    # 验证符号级混合检索能准确把 decode_jwt 召回至 Top-5
    all_symbols = [
        {"symbol_id": nid, **attrs} for nid, attrs in reloaded.graph.nodes(data=True)
    ]
    hybrid = SymbolHybridIndex(enable_dense_embedding=False)
    indexed_n = hybrid.build(all_symbols)
    assert indexed_n >= 100
    hits = hybrid.search("decode_jwt token audience expired signature", top_k=5)
    hit_qualnames = [h.qualname for h in hits]
    assert "decode_jwt" in hit_qualnames

    db.dispose()


def test_real_lsp_references_on_fastapi_users(tmp_path: Path) -> None:
    """拉起真实 jedi-language-server 验证对 fastapi-users 跨文件引用定位能力。"""
    assert FASTAPI_USERS_REPO.is_dir()

    # 使用 StdioLspClient 默认的无路径依赖启动命令（免疫目录改名与迁移）
    lsp = StdioLspClient(FASTAPI_USERS_REPO, timeout_seconds=10.0)
    try:
        started = lsp.start()
        assert started is True

        # 查找 fastapi_users/jwt.py 中 generate_jwt 定义所在行与列
        jwt_file = FASTAPI_USERS_REPO / "fastapi_users" / "jwt.py"
        lines = jwt_file.read_text(encoding="utf-8").splitlines()
        target_line = next(
            idx + 1 for idx, text in enumerate(lines) if text.startswith("def generate_jwt")
        )
        target_col = lines[target_line - 1].index("generate_jwt") + 1

        refs = lsp.find_references(
            "fastapi_users/jwt.py",
            line=target_line,
            character=target_col,
            include_declaration=False,
        )
        ref_files = {loc.file_path for loc in refs}
        # generate_jwt 在 manager.py 与 authentication/strategy/jwt.py 中被跨文件调用
        assert "fastapi_users/manager.py" in ref_files
        assert "fastapi_users/authentication/strategy/jwt.py" in ref_files
    finally:
        lsp.close()
