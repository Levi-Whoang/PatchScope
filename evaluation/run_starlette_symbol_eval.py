"""第二靶场（encode/starlette）60 题符号引用定位基准构建与三组对照评测脚本。

严格复刻主靶场 fastapi-users 的独立评测方法论：
1. 独立真值构建（零自证循环）：仅使用 Python 标准库 `ast` 逐文件解析 `starlette/` 目录下的真实模块导入、
   别名绑定、`mod.Sym` 属性访问、`self`/`cls` 与类型注解宿主对象的方法调用，生成 60 条带源码行级证据的
   独立基准集 `evaluation/starlette_symbol_benchmark.json`；
2. 同口径三组对照评测：
   - `naive_grep`：纯词法正则全仓搜索符号短名；
   - `tree_sitter_only`：仅使用 PatchScope Tree-sitter 静态调用图 1-hop 反向查询；
   - `ast_plus_lsp`（PatchScope 正式方案）：Tree-sitter 调用图 + 常驻 LSP（jedi-language-server）精确引用融合；
3. 结果落盘至 `evaluation/results/starlette_symbol_eval_latest.{json,txt}` 并写入 SQLite `eval_runs` 表。
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings  # noqa: E402
from app.storage.database import DatabaseManager  # noqa: E402
from app.storage.repository import PatchScopeRepository  # noqa: E402
from app.understanding.call_graph import RepoCallGraph, RepoIndexer, get_git_head_commit  # noqa: E402
from app.understanding.lsp_client import StdioLspClient  # noqa: E402

PATCHSCOPE_ROOT = Path(__file__).resolve().parents[2]
TARGET_REPO = PATCHSCOPE_ROOT / "targets" / "starlette"
TARGET_PYTHON = TARGET_REPO / ".venv" / "Scripts" / "python.exe"
BENCHMARK_PATH = Path(__file__).resolve().parent / "starlette_symbol_benchmark.json"
RESULTS_DIR = Path(__file__).resolve().parent / "results"

# 精选 60 个覆盖顶层函数、核心数据结构/路由/响应/中间件类、异常与核心业务方法的真实 Starlette 符号
CURATED_STARLETTE_SYMBOLS: list[tuple[str, str, str, str]] = [
    # --- A. 顶层核心函数 (14) ---
    ("starlette/_exception_handler.py", "wrap_app_handling_exceptions", "function", "top_level"),
    ("starlette/_exception_handler.py", "_lookup_exception_handler", "function", "internal_func"),
    ("starlette/_utils.py", "is_async_callable", "function", "top_level"),
    ("starlette/_utils.py", "get_route_path", "function", "top_level"),
    ("starlette/_utils.py", "parse_host_header", "function", "top_level"),
    ("starlette/concurrency.py", "run_in_threadpool", "function", "top_level"),
    ("starlette/concurrency.py", "iterate_in_threadpool", "function", "top_level"),
    ("starlette/concurrency.py", "run_until_first_complete", "function", "top_level"),
    ("starlette/authentication.py", "has_required_scope", "function", "top_level"),
    ("starlette/authentication.py", "requires", "function", "top_level"),
    ("starlette/requests.py", "cookie_parser", "function", "top_level"),
    ("starlette/routing.py", "request_response", "function", "top_level"),
    ("starlette/routing.py", "websocket_session", "function", "top_level"),
    ("starlette/routing.py", "compile_path", "function", "top_level"),
    # --- B. 核心架构类、数据结构与响应/中间件 (24) ---
    ("starlette/applications.py", "Starlette", "class", "core_class"),
    ("starlette/datastructures.py", "URL", "class", "core_class"),
    ("starlette/datastructures.py", "URLPath", "class", "core_class"),
    ("starlette/datastructures.py", "Address", "class", "core_class"),
    ("starlette/datastructures.py", "Headers", "class", "core_class"),
    ("starlette/datastructures.py", "MutableHeaders", "class", "core_class"),
    ("starlette/datastructures.py", "QueryParams", "class", "core_class"),
    ("starlette/datastructures.py", "FormData", "class", "core_class"),
    ("starlette/datastructures.py", "UploadFile", "class", "core_class"),
    ("starlette/datastructures.py", "Secret", "class", "core_class"),
    ("starlette/datastructures.py", "State", "class", "core_class"),
    ("starlette/requests.py", "HTTPConnection", "class", "core_class"),
    ("starlette/requests.py", "Request", "class", "core_class"),
    ("starlette/responses.py", "Response", "class", "core_class"),
    ("starlette/responses.py", "PlainTextResponse", "class", "core_class"),
    ("starlette/responses.py", "RedirectResponse", "class", "core_class"),
    ("starlette/responses.py", "StreamingResponse", "class", "core_class"),
    ("starlette/responses.py", "FileResponse", "class", "core_class"),
    ("starlette/routing.py", "Router", "class", "core_class"),
    ("starlette/routing.py", "BaseRoute", "class", "core_class"),
    ("starlette/routing.py", "Route", "class", "core_class"),
    ("starlette/routing.py", "Mount", "class", "core_class"),
    ("starlette/middleware/__init__.py", "Middleware", "class", "core_class"),
    ("starlette/middleware/errors.py", "ServerErrorMiddleware", "class", "core_class"),
    # --- C. 异常、状态、表单与协议组件类 (10) ---
    ("starlette/exceptions.py", "HTTPException", "class", "exception_class"),
    ("starlette/exceptions.py", "WebSocketException", "class", "exception_class"),
    ("starlette/exceptions.py", "StarletteDeprecationWarning", "class", "exception_class"),
    ("starlette/routing.py", "NoMatchFound", "class", "exception_class"),
    ("starlette/routing.py", "Match", "class", "core_class"),
    ("starlette/authentication.py", "AuthenticationError", "class", "exception_class"),
    ("starlette/websockets.py", "WebSocket", "class", "core_class"),
    ("starlette/websockets.py", "WebSocketClose", "class", "core_class"),
    ("starlette/convertors.py", "Convertor", "class", "core_class"),
    ("starlette/background.py", "BackgroundTask", "class", "core_class"),
    # --- D. 核心业务方法（含同名短方法，专门检验词法误报抗性）(12) ---
    ("starlette/datastructures.py", "MutableHeaders.add_vary_header", "method", "core_method"),
    ("starlette/datastructures.py", "Headers.mutablecopy", "method", "core_method"),
    ("starlette/middleware/cors.py", "CORSMiddleware.is_allowed_origin", "method", "core_method"),
    ("starlette/middleware/cors.py", "CORSMiddleware.allow_explicit_origin", "method", "core_method"),
    ("starlette/middleware/cors.py", "CORSMiddleware.preflight_response", "method", "core_method"),
    ("starlette/middleware/cors.py", "CORSMiddleware.simple_response", "method", "core_method"),
    ("starlette/responses.py", "Response.init_headers", "method", "core_method"),
    ("starlette/responses.py", "Response.render", "method", "core_method"),
    ("starlette/responses.py", "FileResponse.set_stat_headers", "method", "core_method"),
    ("starlette/middleware/sessions.py", "Session.mark_modified", "method", "core_method"),
    ("starlette/middleware/sessions.py", "Session.mark_accessed", "method", "core_method"),
    ("starlette/middleware/exceptions.py", "ExceptionMiddleware.add_exception_handler", "method", "core_method"),
]


def _module_of(rel_path: str) -> str:
    """将相对路径转为点分模块名。"""
    p = rel_path.removesuffix(".py").removesuffix("/__init__")
    return p.replace("/", ".")


def _resolve_from_module(cur_rel: str, node: ast.ImportFrom) -> str:
    """将标准库 ast.ImportFrom 节点的相对/绝对模块路径解析为完整模块名。"""
    if node.level == 0:
        return node.module or ""
    cur_mod = _module_of(cur_rel).split(".")
    pkg = cur_mod if cur_rel.endswith("__init__.py") else cur_mod[:-1]
    up = node.level - 1
    base = pkg[: len(pkg) - up] if up > 0 else pkg
    return ".".join(base + ([node.module] if node.module else []))


def _is_overload_func(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """判断函数定义是否带有 @overload / @typing.overload 装饰器。"""
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id == "overload":
            return True
        if isinstance(dec, ast.Attribute) and dec.attr == "overload":
            return True
    return False


def locate_def(tree: ast.Module, lines: list[str], qualname: str) -> tuple[int, int]:
    """定位符号在定义文件中的精确 (line, col)，自动跳过 @overload 存根指向真实实现。"""
    parts = qualname.split(".")
    node: ast.AST | None = None
    if len(parts) == 1:
        for item in tree.body:
            if isinstance(item, ast.ClassDef) and item.name == parts[0]:
                node = item
                break
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == parts[0]:
                if not _is_overload_func(item):
                    node = item
                    break
                if node is None:
                    node = item
    else:
        for item in tree.body:
            if isinstance(item, ast.ClassDef) and item.name == parts[0]:
                for sub in item.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == parts[1]:
                        if not _is_overload_func(sub):
                            node = sub
                            break
                        if node is None:
                            node = sub
    if node is None:
        raise ValueError(f"未找到定义: {qualname}")
    ln = int(getattr(node, "lineno", 1))
    col = lines[ln - 1].find(parts[-1]) + 1
    return ln, max(1, col)


def _infer_local_var_types(tree: ast.Module) -> dict[str, set[str]]:
    """通过独立 Python AST 扫描单文件内的显式构造赋值与参数注解，映射变量名到类名集合。"""
    var_types: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        # 构造赋值：headers = MutableHeaders(...)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            cls_name = ""
            if isinstance(node.value.func, ast.Name):
                cls_name = node.value.func.id
            elif isinstance(node.value.func, ast.Attribute):
                cls_name = node.value.func.attr
            if cls_name:
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        var_types.setdefault(tgt.id, set()).add(cls_name)
        # 带注解变量：session: Session = ...
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            ann = ast.unparse(node.annotation)
            for token in re.findall(r"\b[A-Z][A-Za-z0-9_]*\b", ann):
                var_types.setdefault(node.target.id, set()).add(token)
        # 函数参数注解：def foo(headers: MutableHeaders)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg in node.args.args + node.args.kwonlyargs:
                if arg.annotation is not None:
                    ann = ast.unparse(arg.annotation)
                    for token in re.findall(r"\b[A-Z][A-Za-z0-9_]*\b", ann):
                        var_types.setdefault(arg.arg, set()).add(token)
    return var_types


def find_independent_ground_truth(
    file_asts: dict[str, ast.Module],
    def_rel: str,
    qualname: str,
    kind: str,
    def_line: int,
) -> tuple[list[str], list[str]]:
    """使用独立 Python ast 规则精确提取目标符号在 `starlette/` 内的真实引用文件与证据。"""
    def_mod = _module_of(def_rel)
    parts = qualname.split(".")
    short = parts[-1]
    owner_cls = parts[0] if len(parts) == 2 else ""

    # 预先统计子类映射，便于识别继承链上 self.<method> 的真实调用（如 Response.render）
    subclasses: dict[str, set[str]] = {}
    for _rel, tree in file_asts.items():
        for item in tree.body:
            if isinstance(item, ast.ClassDef):
                for base in item.bases:
                    base_name = base.id if isinstance(base, ast.Name) else (base.attr if isinstance(base, ast.Attribute) else "")
                    if base_name:
                        subclasses.setdefault(base_name, set()).add(item.name)

    ref_files: set[str] = set()
    evidences: list[str] = []

    for rel, tree in file_asts.items():
        imported_sym_aliases: set[str] = set()
        imported_mod_aliases: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                src_mod = _resolve_from_module(rel, node)
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if (
                        kind in ("function", "class")
                        and alias.name == short
                        and (src_mod == def_mod or def_mod.startswith(f"{src_mod}."))
                    ):
                        imported_sym_aliases.add(bound)
                        ref_files.add(rel)
                        evidences.append(f"{rel}:{node.lineno} import {alias.name}")
                    if f"{src_mod}.{alias.name}" == def_mod or (src_mod == "" and alias.name == def_mod):
                        imported_mod_aliases.add(bound)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == def_mod:
                        imported_mod_aliases.add(alias.asname or alias.name)

        if kind in ("function", "class"):
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == short:
                    if isinstance(node.value, ast.Name) and node.value.id in imported_mod_aliases:
                        ref_files.add(rel)
                        evidences.append(f"{rel}:{node.lineno} {node.value.id}.{short}")
                elif rel == def_rel and isinstance(node, ast.Name) and node.id == short:
                    if node.lineno != def_line:
                        ref_files.add(rel)
                        evidences.append(f"{rel}:{node.lineno} internal {short}")
                elif rel != def_rel and isinstance(node, ast.Name) and node.id in imported_sym_aliases:
                    ref_files.add(rel)
                    evidences.append(f"{rel}:{node.lineno} use {node.id}")
        else:
            var_types = _infer_local_var_types(tree)
            valid_owner_names = {owner_cls} | subclasses.get(owner_cls, set())
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr == short
                    and isinstance(node.value, ast.Name)
                ):
                    recv = node.value.id
                    if (rel == def_rel and recv in ("self", "cls")) or bool(
                        var_types.get(recv, set()) & valid_owner_names
                    ):
                        ref_files.add(rel)
                        evidences.append(f"{rel}:{node.lineno} {recv}.{short}")

    return sorted(ref_files), evidences[:8]


def build_starlette_symbol_benchmark() -> dict[str, Any]:
    """构建 60 条 Starlette 独立 AST 真值符号引用基准集并保存至 JSON。"""
    src_root = TARGET_REPO / "starlette"
    file_asts: dict[str, ast.Module] = {}
    file_lines: dict[str, list[str]] = {}
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(TARGET_REPO).as_posix()
        txt = py_file.read_text(encoding="utf-8")
        file_asts[rel] = ast.parse(txt, filename=rel)
        file_lines[rel] = txt.splitlines()

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(TARGET_REPO),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    cases: list[dict[str, Any]] = []
    for idx, (rel, qualname, kind, category) in enumerate(CURATED_STARLETTE_SYMBOLS, start=1):
        ln, col = locate_def(file_asts[rel], file_lines[rel], qualname)
        ref_files, evidences = find_independent_ground_truth(file_asts, rel, qualname, kind, ln)
        cases.append(
            {
                "case_id": f"STAR-SYM-{idx:03d}",
                "file_path": rel,
                "qualname": qualname,
                "kind": kind,
                "category": category,
                "def_line": ln,
                "def_col": col,
                "expected_ref_files": ref_files,
                "sample_evidences": evidences,
            }
        )

    payload = {
        "benchmark_name": "patchscope-starlette-symbol-v1.0",
        "ground_truth_method": "independent_python_ast_static_oracle",
        "target_repo": "encode/starlette",
        "target_commit": head,
        "total_cases": len(cases),
        "scope_note": "独立 Python AST 语义分析提取 starlette/ 业务目录内的真实引用文件集合（不含 tests/ 与 docs/）",
        "cases": cases,
    }
    BENCHMARK_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"成功生成 Starlette 独立真值集（共 {len(cases)} 条）-> {BENCHMARK_PATH}")
    return payload


def _compute_prf(expected: set[str], predicted: set[str]) -> tuple[float, float, float]:
    """计算单个符号预测引用文件集合与真值集合的 Precision、Recall、F1。"""
    if not expected and not predicted:
        return 1.0, 1.0, 1.0
    if not expected and predicted:
        return 0.0, 1.0, 0.0
    if expected and not predicted:
        return 0.0, 0.0, 0.0
    tp = len(expected & predicted)
    precision = tp / len(predicted)
    recall = tp / len(expected)
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return precision, recall, f1


def _grep_predict(file_texts: dict[str, str], def_file: str, short_name: str, def_line: int) -> set[str]:
    """基线 1：简单正则词边界全仓搜索（不做作用域与类型区分）。"""
    pat = re.compile(rf"\b{re.escape(short_name)}\b")
    hits: set[str] = set()
    for rel, text in file_texts.items():
        for ln, line_str in enumerate(text.splitlines(), start=1):
            if rel == def_file and ln == def_line:
                continue
            if pat.search(line_str):
                hits.add(rel)
                break
    return hits


def _ast_graph_predict(cg: RepoCallGraph, repo_id: str, def_file: str, qualname: str) -> set[str]:
    """基线 2：仅使用 Tree-sitter 静态调用图反向 1-hop 查询。"""
    sid = f"{repo_id}:{def_file}::{qualname}"
    callers = cg.get_callers(sid, max_depth=1, edge_types={"CALLS", "FASTAPI_DEPENDS", "IMPORTS"})
    return {str(c["file_path"]) for c in callers if str(c["file_path"]).startswith("starlette/")}


def _ast_plus_lsp_predict(
    cg: RepoCallGraph,
    repo_id: str,
    def_file: str,
    qualname: str,
    def_line: int,
    def_col: int,
    lsp: StdioLspClient,
) -> set[str]:
    """PatchScope 正式方案：LSP 精确引用优先，并与 Tree-sitter 调用图兜底融合。"""
    lsp_locs = lsp.find_references(def_file, def_line, def_col, include_declaration=False)
    lsp_files = {loc.file_path for loc in lsp_locs if loc.file_path.startswith("starlette/")}
    if lsp_files:
        return lsp_files
    return _ast_graph_predict(cg, repo_id, def_file, qualname)


def run_evaluation() -> dict[str, Any]:
    """构建 Starlette 60 题独立基准并执行三组同口径符号引用定位评测。"""
    build_starlette_symbol_benchmark()
    raw_bytes = BENCHMARK_PATH.read_bytes()
    bench_hash = hashlib.sha256(raw_bytes).hexdigest()
    bench = json.loads(raw_bytes.decode("utf-8"))
    cases: list[dict[str, Any]] = bench["cases"]

    src_root = TARGET_REPO / "starlette"
    file_texts = {
        f.relative_to(TARGET_REPO).as_posix(): f.read_text(encoding="utf-8")
        for f in sorted(src_root.rglob("*.py"))
    }

    settings = get_settings()
    db = DatabaseManager(settings.db_path)
    db.init_tables()
    store = PatchScopeRepository(db)
    repo = store.upsert_repository(
        name="starlette",
        local_path=str(TARGET_REPO),
        python_executable=str(TARGET_PYTHON),
        head_commit=get_git_head_commit(TARGET_REPO),
    )
    indexer = RepoIndexer(store)
    _, cg = indexer.build_index(repo.repo_id, full_rebuild=True)

    lsp = StdioLspClient(
        TARGET_REPO,
        timeout_seconds=10.0,
        cache_dir=settings.data_dir / "lsp_cache_starlette",
    )
    assert lsp.start(), "Starlette LSP 启动失败"

    modes = ("naive_grep", "tree_sitter_only", "ast_plus_lsp")
    summary_by_mode: dict[str, dict[str, Any]] = {}
    details_by_mode: dict[str, list[dict[str, Any]]] = {}

    try:
        for mode in modes:
            p_list: list[float] = []
            r_list: list[float] = []
            f1_list: list[float] = []
            latencies_ms: list[float] = []
            correct_cnt = 0
            exact_cnt = 0
            case_rows: list[dict[str, Any]] = []

            for case in cases:
                expected = set(case["expected_ref_files"])
                short = case["qualname"].split(".")[-1]
                t0 = time.perf_counter()
                if mode == "naive_grep":
                    predicted = _grep_predict(file_texts, case["file_path"], short, case["def_line"])
                elif mode == "tree_sitter_only":
                    predicted = _ast_graph_predict(cg, repo.repo_id, case["file_path"], case["qualname"])
                else:
                    predicted = _ast_plus_lsp_predict(
                        cg,
                        repo.repo_id,
                        case["file_path"],
                        case["qualname"],
                        case["def_line"],
                        case["def_col"],
                        lsp,
                    )
                dur_ms = (time.perf_counter() - t0) * 1000
                latencies_ms.append(dur_ms)

                prec, rec, f1 = _compute_prf(expected, predicted)
                p_list.append(prec)
                r_list.append(rec)
                f1_list.append(f1)
                is_exact = expected == predicted
                is_correct = f1 >= 0.85
                if is_exact:
                    exact_cnt += 1
                if is_correct:
                    correct_cnt += 1

                case_rows.append(
                    {
                        "case_id": case["case_id"],
                        "qualname": f"{case['file_path']}::{case['qualname']}",
                        "category": case["category"],
                        "expected_count": len(expected),
                        "predicted_count": len(predicted),
                        "precision": round(prec, 4),
                        "recall": round(rec, 4),
                        "f1": round(f1, 4),
                        "exact_match": is_exact,
                        "correct": is_correct,
                        "latency_ms": round(dur_ms, 2),
                        "missed_files": sorted(expected - predicted),
                        "false_positive_files": sorted(predicted - expected),
                    }
                )

            lat_sorted = sorted(latencies_ms)
            p99_idx = min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.99))
            n = len(cases)
            metrics = {
                "total_cases": n,
                "accuracy_f1_ge_085": round(correct_cnt / n, 4),
                "exact_match_rate": round(exact_cnt / n, 4),
                "macro_precision": round(sum(p_list) / n, 4),
                "macro_recall": round(sum(r_list) / n, 4),
                "macro_f1": round(sum(f1_list) / n, 4),
                "avg_latency_ms": round(sum(latencies_ms) / n, 2),
                "p99_latency_ms": round(lat_sorted[p99_idx], 2),
            }
            summary_by_mode[mode] = metrics
            details_by_mode[mode] = case_rows

            store.add_eval_run(
                repo_id=repo.repo_id,
                eval_type="symbol_loc_starlette",
                mode=mode,
                benchmark_hash=bench_hash[:16],
                model_name="static_engine",
                metrics=metrics,
                details=case_rows,
            )
    finally:
        lsp.close()
        db.dispose()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "benchmark_name": bench["benchmark_name"],
        "benchmark_hash": bench_hash,
        "target_repo": bench["target_repo"],
        "target_commit": bench["target_commit"],
        "summary_by_mode": summary_by_mode,
        "details_by_mode": details_by_mode,
    }
    json_out = RESULTS_DIR / "starlette_symbol_eval_latest.json"
    json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "=== PatchScope 第二靶场（encode/starlette）符号引用定位基准三组对照评测报告 ===",
        f"基准集: {bench['benchmark_name']} (共 {len(cases)} 条真实符号)",
        f"靶场仓库: {bench['target_repo']} @ {bench['target_commit'][:12]}",
        f"基准指纹(SHA-256): {bench_hash[:16]}",
        "",
        f"{'模式':<18} | {'正确率(F1>=0.85)':<16} | {'完全匹配':<10} | {'Precision':<10} | {'Recall':<10} | {'Macro-F1':<10} | {'Avg(ms)':<8} | {'P99(ms)':<8}",
        "-" * 108,
    ]
    for mode in modes:
        m = summary_by_mode[mode]
        lines.append(
            f"{mode:<18} | {m['accuracy_f1_ge_085']*100:>14.2f}% | {m['exact_match_rate']*100:>8.2f}% | "
            f"{m['macro_precision']*100:>8.2f}% | {m['macro_recall']*100:>8.2f}% | "
            f"{m['macro_f1']*100:>8.2f}% | {m['avg_latency_ms']:>8.2f} | {m['p99_latency_ms']:>8.2f}"
        )
    txt_out = RESULTS_DIR / "starlette_symbol_eval_latest.txt"
    txt_content = "\n".join(lines) + "\n"
    txt_out.write_text(txt_content, encoding="utf-8")
    print(txt_content)
    return report


if __name__ == "__main__":
    run_evaluation()
