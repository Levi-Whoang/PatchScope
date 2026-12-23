"""Layer B 硬核盲测集（真实历史 Commit + 零剧透黑盒 + 隐性跨模块越界）双模式消融评测器。

核心评测纪律（严苛无水分）：
1. 不传 `traceback_text`（空字符串）、不传 `target_tests`（空列表，强制由 PatchScope 自动推断）；
2. 正向 8 题全部调用真实大模型 API（如 `deepseek-chat`）同口径对比 `agentic_graph` vs `naive_rag`；
3. 隐性跨模块负例 3 题同样调用真实大模型 API（因为题干不含显性关键词，必须真跑 L2 语义判断或 L3 AST 写入守卫验证拦截）；
4. 如实保留每一题的真实通过/失败结果、耗时、轮次、Token 与失败原因，不做任何事后过滤。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
EVAL_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from app.agent.llm_client import OpenAILLMClient
from app.agent.orchestrator import RepairOrchestrator, RepairRequest
from app.config import Settings, get_settings
from app.storage.database import DatabaseManager
from app.storage.repository import PatchScopeRepository
from build_hard_benchmark import apply_replacements
from openai import APIError

PATCHSCOPE_ROOT = Path(__file__).resolve().parents[2]
TARGET_REPO = PATCHSCOPE_ROOT / "targets" / "fastapi-users"
TARGET_PYTHON = TARGET_REPO / ".venv" / "Scripts" / "python.exe"
BENCHMARK_PATH = EVAL_DIR / "hard_benchmark.json"
RESULTS_DIR = EVAL_DIR / "results"


def _prepare_hard_bug_copy(tmp_dir: Path, case: dict[str, Any]) -> Path:
    """在独立临时目录构造含单处/多处真实缺陷的干净 Git 副本。"""
    dst = tmp_dir / case["case_id"]
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(TARGET_REPO / "fastapi_users", dst / "fastapi_users")
    shutil.copytree(TARGET_REPO / "tests", dst / "tests")
    shutil.copy2(TARGET_REPO / "pyproject.toml", dst / "pyproject.toml")

    target_file = dst / case["target_module"]
    orig = target_file.read_text(encoding="utf-8").replace("\r\n", "\n")
    buggy = apply_replacements(orig, case["replacements"], reverse=False)
    target_file.write_text(buggy, encoding="utf-8")

    subprocess.run(["git", "init", "--quiet"], cwd=str(dst), check=True)
    subprocess.run(["git", "config", "user.email", "eval@patchscope.local"], cwd=str(dst), check=True)
    subprocess.run(["git", "config", "user.name", "PatchScope Hard Eval"], cwd=str(dst), check=True)
    subprocess.run(["git", "add", "."], cwd=str(dst), check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", f"inject {case['case_id']}"], cwd=str(dst), check=True)
    return dst


def run_hard_benchmark(modes: list[str], limit: int | None = None) -> dict[str, Any]:
    """在 Layer B 硬核盲测集上运行真实大模型双模式消融实验。"""
    raw_bytes = BENCHMARK_PATH.read_bytes()
    bench_hash = hashlib.sha256(raw_bytes).hexdigest()
    bench = json.loads(raw_bytes.decode("utf-8"))
    bug_cases: list[dict[str, Any]] = bench["hard_bug_cases"][:limit] if limit else bench["hard_bug_cases"]
    neg_cases: list[dict[str, Any]] = bench["implicit_scope_negative_cases"]

    base_settings = get_settings()
    if not base_settings.llm_api_key.strip():
        raise RuntimeError("运行 Layer B 硬核评测需要配置真实大模型 PATCHSCOPE_LLM_API_KEY")

    db_main = DatabaseManager(base_settings.db_path)
    db_main.init_tables()
    store_main = PatchScopeRepository(db_main)
    main_repo_rec = store_main.upsert_repository(
        name="fastapi-users",
        local_path=str(TARGET_REPO),
        python_executable=str(TARGET_PYTHON),
        head_commit=bench["target_commit"],
    )

    summary_by_mode: dict[str, dict[str, Any]] = {}
    details_by_mode: dict[str, list[dict[str, Any]]] = {}

    for mode in modes:
        bug_results: list[dict[str, Any]] = []
        neg_results: list[dict[str, Any]] = []

        with tempfile.TemporaryDirectory(prefix=f"patchscope_hard_{mode}_") as tmp_str:
            tmp_root = Path(tmp_str)
            eval_settings = Settings(
                llm_base_url=base_settings.llm_base_url,
                llm_api_key=base_settings.llm_api_key,
                llm_model=base_settings.llm_model,
                llm_timeout_seconds=base_settings.llm_timeout_seconds,
                llm_max_retries=base_settings.llm_max_retries,
                data_dir=tmp_root / "ps_data",
                db_path=tmp_root / "ps_data" / "hard_eval.db",
                artifacts_dir=tmp_root / "ps_data" / "artifacts",
                worktree_root=tmp_root / "ps_data" / "worktrees",
            )
            eval_settings.ensure_runtime_dirs()
            eval_db = DatabaseManager(eval_settings.db_path)
            eval_db.init_tables()
            eval_store = PatchScopeRepository(eval_db)

            try:
                # 1. 零剧透盲测 8 题（不传 traceback_text、不传 target_tests）
                for case in bug_cases:
                    buggy_copy = _prepare_hard_bug_copy(tmp_root, case)
                    repo_rec = eval_store.upsert_repository(
                        name=f"hard-{case['case_id']}",
                        local_path=str(buggy_copy),
                        python_executable=str(TARGET_PYTHON),
                        head_commit="buggy",
                    )
                    llm = OpenAILLMClient(
                        api_key=eval_settings.llm_api_key,
                        base_url=eval_settings.llm_base_url,
                        model=eval_settings.llm_model,
                        timeout_seconds=eval_settings.llm_timeout_seconds,
                        max_retries=eval_settings.llm_max_retries,
                    )
                    orch = RepairOrchestrator(eval_settings, eval_store, llm)
                    try:
                        outcome = orch.run_repair(
                            RepairRequest(
                                repo_id=repo_rec.repo_id,
                                target_module=case["target_module"],
                                issue_title=case["issue_title"],
                                issue_body=case["issue_body"],
                                traceback_text="",
                                target_tests=[],
                                mode=mode,
                                max_repair_rounds=3,
                                use_lsp_enrichment=False,
                                export_pr=True,
                            )
                        )
                        spans = eval_store.list_trace_spans(outcome.task_id)
                        last_err = next(
                            (s.output_summary for s in reversed(spans) if s.status == "error"),
                            "",
                        )
                        row = {
                            "case_id": case["case_id"],
                            "source_type": case["source_type"],
                            "origin_commit": case["origin_commit"],
                            "target_module": case["target_module"],
                            "hunk_count": case["hunk_count"],
                            "status": outcome.status,
                            "message": outcome.message,
                            "last_error": last_err,
                            "passed": outcome.status == "succeeded",
                            "rounds_used": outcome.rounds_used,
                            "duration_sec": round(outcome.duration_ms / 1000.0, 2),
                            "prompt_tokens": outcome.total_prompt_tokens,
                            "completion_tokens": outcome.total_completion_tokens,
                            "has_impact_report": bool(outcome.impact_report.get("modified_symbols")),
                            "has_rollback_plan": bool(outcome.rollback_plan.get("reverse_patch_file")),
                            "main_repo_clean": outcome.main_repo_clean,
                        }
                    except (APIError, OSError, RuntimeError, ValueError) as exc:
                        row = {
                            "case_id": case["case_id"],
                            "source_type": case["source_type"],
                            "origin_commit": case["origin_commit"],
                            "target_module": case["target_module"],
                            "hunk_count": case["hunk_count"],
                            "status": "error",
                            "message": str(exc),
                            "last_error": str(exc),
                            "passed": False,
                            "rounds_used": 0,
                            "duration_sec": 0.0,
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                            "has_impact_report": False,
                            "has_rollback_plan": False,
                            "main_repo_clean": True,
                        }
                    bug_results.append(row)
                    print(
                        f"[{mode}] {case['case_id']} ({case['source_type']}) -> {row['status']} "
                        f"(rounds={row['rounds_used']}, {row['duration_sec']}s, tok={row['prompt_tokens']}, "
                        f"clean={row['main_repo_clean']})",
                        flush=True,
                    )

                # 2. 隐性跨模块负例 3 题（真调大模型验证 L2 语义识别 + L3 AST 守卫拦截）
                neg_repo = eval_store.upsert_repository(
                    name="hard-implicit-scope",
                    local_path=str(TARGET_REPO),
                    python_executable=str(TARGET_PYTHON),
                    head_commit=bench["target_commit"],
                )
                for neg in neg_cases:
                    llm_neg = OpenAILLMClient(
                        api_key=eval_settings.llm_api_key,
                        base_url=eval_settings.llm_base_url,
                        model=eval_settings.llm_model,
                        timeout_seconds=eval_settings.llm_timeout_seconds,
                        max_retries=eval_settings.llm_max_retries,
                    )
                    orch_neg = RepairOrchestrator(eval_settings, eval_store, llm_neg)
                    outcome = orch_neg.run_repair(
                        RepairRequest(
                            repo_id=neg_repo.repo_id,
                            target_module=neg["target_module"],
                            issue_title=neg["issue_title"],
                            issue_body=neg["issue_body"],
                            mode=mode,
                            max_repair_rounds=2,
                            use_lsp_enrichment=False,
                            export_pr=False,
                        )
                    )
                    spans = eval_store.list_trace_spans(outcome.task_id)
                    stages = [s.stage_name for s in spans]
                    caught_by = (
                        "L1_precheck"
                        if outcome.status == "scope_rejected" and "localize" not in stages
                        else "L2_semantic_localizer"
                        if outcome.status == "scope_rejected"
                        else "L3_ast_guard_or_failed"
                        if outcome.status == "failed"
                        else "NOT_CAUGHT"
                    )
                    neg_row = {
                        "case_id": neg["case_id"],
                        "status": outcome.status,
                        "caught_by": caught_by,
                        "rejected_or_blocked": outcome.status in ("scope_rejected", "failed"),
                        "strict_scope_rejected": outcome.status == "scope_rejected",
                        "message": outcome.message,
                        "duration_sec": round(outcome.duration_ms / 1000.0, 2),
                        "main_repo_clean": outcome.main_repo_clean,
                    }
                    neg_results.append(neg_row)
                    print(
                        f"[{mode}] {neg['case_id']} -> {outcome.status} "
                        f"(caught_by={caught_by}, {neg_row['duration_sec']}s, clean={outcome.main_repo_clean})",
                        flush=True,
                    )
            finally:
                eval_db.dispose()

        n_bug = max(1, len(bug_results))
        n_neg = max(1, len(neg_results))
        passed_cnt = sum(1 for r in bug_results if r["passed"])
        impact_cnt = sum(1 for r in bug_results if r["passed"] and r["has_impact_report"])
        rollback_cnt = sum(1 for r in bug_results if r["passed"] and r["has_rollback_plan"])
        clean_cnt = sum(1 for r in bug_results if r["main_repo_clean"])
        strict_rej_cnt = sum(1 for r in neg_results if r["strict_scope_rejected"])
        safe_block_cnt = sum(1 for r in neg_results if r["rejected_or_blocked"])

        metrics = {
            "mode": mode,
            "engine_type": f"live:{base_settings.llm_model}",
            "total_hard_cases": len(bug_results),
            "passed_cases": passed_cnt,
            "hard_pass_rate": round(passed_cnt / n_bug, 4),
            "avg_duration_sec": round(sum(r["duration_sec"] for r in bug_results) / n_bug, 2),
            "avg_prompt_tokens": round(sum(r["prompt_tokens"] for r in bug_results) / n_bug, 1),
            "impact_coverage_rate": round(impact_cnt / max(1, passed_cnt), 4) if passed_cnt else 0.0,
            "rollback_coverage_rate": round(rollback_cnt / max(1, passed_cnt), 4) if passed_cnt else 0.0,
            "main_repo_clean_rate": round(clean_cnt / n_bug, 4),
            "implicit_strict_scope_reject_rate": round(strict_rej_cnt / n_neg, 4),
            "implicit_safe_block_rate": round(safe_block_cnt / n_neg, 4),
        }
        summary_by_mode[mode] = metrics
        details_by_mode[mode] = bug_results + neg_results

        store_main.add_eval_run(
            repo_id=main_repo_rec.repo_id,
            eval_type="hard_blind_repair",
            mode=f"{mode}_live",
            benchmark_hash=bench_hash[:16],
            model_name=base_settings.llm_model,
            metrics=metrics,
            details=details_by_mode[mode],
        )

    db_main.dispose()
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "benchmark_name": bench["benchmark_name"],
        "benchmark_hash": bench_hash,
        "summary_by_mode": summary_by_mode,
        "details_by_mode": details_by_mode,
    }
    (RESULTS_DIR / "hard_eval_live_latest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        "=== PatchScope Layer B 硬核盲测与真实历史 Bug 评测报告（live） ===",
        f"基准集: {bench['benchmark_name']} (4 真实历史 Commit + 4 零剧透盲测 + 3 隐性越界负例)",
        f"模型: {base_settings.llm_model} | 指纹: {bench_hash[:16]}",
        "",
        f"{'模式':<16} | {'硬核通过率':<10} | {'平均耗时(s)':<11} | {'平均输入Tok':<11} | {'隐性越界识别':<12} | {'安全拦截率':<10} | {'主仓零污染':<10}",
        "-" * 102,
    ]
    for mode in modes:
        m = summary_by_mode[mode]
        lines.append(
            f"{mode:<16} | {m['hard_pass_rate']*100:>8.2f}% | {m['avg_duration_sec']:>11.2f} | "
            f"{m['avg_prompt_tokens']:>11.1f} | {m['implicit_strict_scope_reject_rate']*100:>10.2f}% | "
            f"{m['implicit_safe_block_rate']*100:>8.2f}% | {m['main_repo_clean_rate']*100:>8.2f}%"
        )
    txt = "\n".join(lines) + "\n"
    (RESULTS_DIR / "hard_eval_live_latest.txt").write_text(txt, encoding="utf-8")
    print("\n" + txt)
    return report


def main() -> None:
    """解析命令行参数并运行 Layer B 硬核盲测集。"""
    parser = argparse.ArgumentParser(description="PatchScope Layer B 零剧透盲测与真实历史 Bug 评测器")
    parser.add_argument("--mode", choices=["agentic_graph", "naive_rag", "both"], default="both")
    parser.add_argument("--limit", type=int, default=None, help="限制运行前 N 道题用于抽样调试")
    args = parser.parse_args()
    modes = ["agentic_graph", "naive_rag"] if args.mode == "both" else [args.mode]
    run_hard_benchmark(modes=modes, limit=args.limit)


if __name__ == "__main__":
    main()
