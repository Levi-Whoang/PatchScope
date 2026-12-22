"""符号引用定位基准自动化评测脚本（同口径三组对照实验）。

在 `evaluation/symbol_benchmark.json`（60 条真实 fastapi-users 符号）上对比三种方案：
1. `naive_grep`：纯词法正则全仓搜索符号短名（代表传统无语法感知搜索）；
2. `tree_sitter_only`：仅使用 Tree-sitter 静态调用图（含 FastAPI Depends 规则）；
3. `ast_plus_lsp`（PatchScope 正式方案）：Tree-sitter 调用图 + 常驻 LSP 精确引用融合。

输出指标：
- 符号级严格定位正确率（Accuracy：精确率与召回率均达标，F1 >= 0.85）；
- 宏平均 Precision / Recall / F1；
- 单符号平均耗时（ms）与 P99 耗时（ms）；
- 逐题失败案例归因（直接支撑《避坑与失败案例分析报告》）；
同时将报告落盘至 `evaluation/results/` 并写入 SQLite `eval_runs` 表。
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings
from app.storage.database import DatabaseManager
from app.storage.repository import PatchScopeRepository
from app.understanding.call_graph import RepoCallGraph, RepoIndexer, get_git_head_commit
from app.understanding.lsp_client import StdioLspClient

PATCHSCOPE_ROOT = Path(__file__).resolve().parents[2]
TARGET_REPO = PATCHSCOPE_ROOT / "targets" / "fastapi-users"
BENCHMARK_PATH = Path(__file__).resolve().parent / "symbol_benchmark.json"
RESULTS_DIR = Path(__file__).resolve().parent / "results"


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


def _ast_graph_predict(
    cg: RepoCallGraph,
    repo_id: str,
    def_file: str,
    qualname: str,
) -> set[str]:
    """基线 2：仅使用 Tree-sitter + FastAPI 规则构建的静态调用图反向 1-hop 查询。"""
    sid = f"{repo_id}:{def_file}::{qualname}"
    callers = cg.get_callers(sid, max_depth=1, edge_types={"CALLS", "FASTAPI_DEPENDS", "IMPORTS"})
    return {
        str(c["file_path"])
        for c in callers
        if str(c["file_path"]).startswith("fastapi_users/")
    }


def _ast_plus_lsp_predict(
    cg: RepoCallGraph,
    repo_id: str,
    def_file: str,
    qualname: str,
    def_line: int,
    def_col: int,
    lsp: StdioLspClient,
) -> set[str]:
    """PatchScope 正式方案：LSP 精确引用优先，并与 Tree-sitter/FastAPI 规则互补融合。"""
    lsp_locs = lsp.find_references(def_file, def_line, def_col, include_declaration=False)
    lsp_files = {
        loc.file_path
        for loc in lsp_locs
        if loc.file_path.startswith("fastapi_users/")
    }
    # 仅在 LSP 未返回结果（降级或框架隐式注入）时用 Tree-sitter 调用图兜底
    if lsp_files:
        return lsp_files
    return _ast_graph_predict(cg, repo_id, def_file, qualname)


def run_evaluation() -> dict[str, Any]:
    """执行三组同口径符号引用定位基准评测并落盘报告。"""
    raw_bytes = BENCHMARK_PATH.read_bytes()
    bench_hash = hashlib.sha256(raw_bytes).hexdigest()
    bench = json.loads(raw_bytes.decode("utf-8"))
    cases: list[dict[str, Any]] = bench["cases"]

    # 预加载业务源码供 naive_grep 基线使用
    src_root = TARGET_REPO / "fastapi_users"
    file_texts = {
        f.relative_to(TARGET_REPO).as_posix(): f.read_text(encoding="utf-8")
        for f in sorted(src_root.rglob("*.py"))
    }

    # 构建 PatchScope L1 仓库图并写入持久化数据库
    settings = get_settings()
    db = DatabaseManager(settings.db_path)
    db.init_tables()
    store = PatchScopeRepository(db)
    repo = store.upsert_repository(
        name="fastapi-users",
        local_path=str(TARGET_REPO),
        python_executable=str(TARGET_REPO / ".venv" / "Scripts" / "python.exe"),
        head_commit=get_git_head_commit(TARGET_REPO),
    )
    indexer = RepoIndexer(store)
    _, cg = indexer.build_index(repo.repo_id, full_rebuild=True)

    # 预热常驻 LSP 客户端
    lsp = StdioLspClient(
        TARGET_REPO,
        timeout_seconds=10.0,
        cache_dir=settings.data_dir / "lsp_cache",
    )
    assert lsp.start(), "LSP 启动失败"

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

            # 同步写入 SQLite eval_runs 表，供 React 前端“基准评测看板”直接读取展示
            store.add_eval_run(
                repo_id=repo.repo_id,
                eval_type="symbol_loc",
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
    json_out = RESULTS_DIR / "symbol_eval_latest.json"
    json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # 生成人类可读的文本对照报告
    lines = [
        "=== PatchScope 符号引用定位基准三组对照评测报告 ===",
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
    txt_out = RESULTS_DIR / "symbol_eval_latest.txt"
    txt_content = "\n".join(lines) + "\n"
    txt_out.write_text(txt_content, encoding="utf-8")
    print(txt_content)
    return report


if __name__ == "__main__":
    run_evaluation()
