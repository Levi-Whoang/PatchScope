"""FastAPI 单模块 Bug 修复基准与消融对照批跑脚本。

支持两种运行方式：
1. `--live`：使用 `.env` 配置的真实大模型 API（如 DeepSeek / Qwen-Coder / Ollama），
   在 18 题单模块 Bug + 5 条跨模块越界负例上同口径运行 `agentic_graph` 与 `naive_rag` 消融对比；
2. `--oracle`：离线零费用全链路压力验真，使用黄金参考补丁驱动完整的
   `RepairOrchestrator -> AST 三重守卫 -> git worktree 局部 pytest -> 100% 影响面与一键回滚`，
   确保 23 题评测基础设施 100% 稳定、主仓库零污染。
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
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agent.llm_client import LLMClientProtocol, LLMResponse, OpenAILLMClient
from app.agent.orchestrator import RepairOrchestrator, RepairRequest
from app.config import Settings, get_settings
from app.storage.database import DatabaseManager
from app.storage.repository import PatchScopeRepository
from openai import APIError

PATCHSCOPE_ROOT = Path(__file__).resolve().parents[2]
TARGET_REPO = PATCHSCOPE_ROOT / "targets" / "fastapi-users"
TARGET_PYTHON = TARGET_REPO / ".venv" / "Scripts" / "python.exe"
BENCHMARK_PATH = Path(__file__).resolve().parent / "bug_benchmark.json"
RESULTS_DIR = Path(__file__).resolve().parent / "results"


class OracleMockLLM:
    """离线流水线验真用黄金补丁替身（按当前用例返回精准定位与恢复原代码补丁）。"""

    def __init__(self, case: dict[str, Any]) -> None:
        """保存当前评测用例并初始化步骤计数器。"""
        self.case = case
        self._step = 0

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        """按轮次返回结构化故障定位或黄金补丁 JSON 响应。"""
        self._step += 1
        if self._step == 1:
            payload: dict[str, Any] = {
                "is_cross_module_refactor": False,
                "scope_note": f"单模块缺陷，限定在 {self.case['target_module']}",
                "candidates": [
                    {
                        "file_path": self.case["target_module"],
                        "symbol": self.case["target_symbol"],
                        "confidence": 0.95,
                        "evidence": "由报错栈与调用图精确定位",
                        "root_cause_hypothesis": self.case["issue_title"],
                    }
                ],
            }
        else:
            payload = {
                "rationale": f"修复 {self.case['case_id']}：{self.case['issue_title']}",
                "edits": [
                    {
                        "file_path": self.case["target_module"],
                        "target_symbol": self.case["target_symbol"],
                        "search_block": self.case["buggy_code"],
                        "replace_block": self.case["original_code"],
                    }
                ],
            }
        return LLMResponse(
            content=json.dumps(payload, ensure_ascii=False),
            parsed_json=payload,
            prompt_tokens=max(120, len(user_prompt) // 4),
            completion_tokens=110,
            model="oracle-pipeline-verify",
        )


def _prepare_buggy_repo_copy(tmp_dir: Path, case: dict[str, Any]) -> Path:
    """在独立临时目录构造含单条注入缺陷的干净 Git 副本。"""
    dst = tmp_dir / case["case_id"]
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(TARGET_REPO / "fastapi_users", dst / "fastapi_users")
    shutil.copytree(TARGET_REPO / "tests", dst / "tests")
    shutil.copy2(TARGET_REPO / "pyproject.toml", dst / "pyproject.toml")

    target_file = dst / case["target_module"]
    orig = target_file.read_text(encoding="utf-8").replace("\r\n", "\n")
    buggy = orig.replace(case["original_code"], case["buggy_code"], 1)
    assert buggy != orig, f"注入失败: {case['case_id']}"
    target_file.write_text(buggy, encoding="utf-8")

    subprocess.run(["git", "init", "--quiet"], cwd=str(dst), check=True)
    subprocess.run(["git", "config", "user.email", "eval@patchscope.local"], cwd=str(dst), check=True)
    subprocess.run(["git", "config", "user.name", "PatchScope Eval"], cwd=str(dst), check=True)
    subprocess.run(["git", "add", "."], cwd=str(dst), check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", f"inject {case['case_id']}"], cwd=str(dst), check=True)
    return dst


def run_benchmark(
    modes: list[str],
    use_oracle: bool = True,
    limit: int | None = None,
    use_lsp: bool = False,
) -> dict[str, Any]:
    """按指定模式运行单模块 Bug 修复基准及 5 条跨模块越界负例。"""
    raw_bytes = BENCHMARK_PATH.read_bytes()
    bench_hash = hashlib.sha256(raw_bytes).hexdigest()
    bench = json.loads(raw_bytes.decode("utf-8"))
    bug_cases: list[dict[str, Any]] = bench["bug_cases"][:limit] if limit else bench["bug_cases"]
    neg_cases: list[dict[str, Any]] = bench["scope_negative_cases"]

    base_settings = get_settings()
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

        with tempfile.TemporaryDirectory(prefix=f"patchscope_eval_{mode}_") as tmp_str:
            tmp_root = Path(tmp_str)
            eval_settings = Settings(
                llm_base_url=base_settings.llm_base_url,
                llm_api_key=base_settings.llm_api_key,
                llm_model=base_settings.llm_model,
                llm_timeout_seconds=base_settings.llm_timeout_seconds,
                llm_max_retries=base_settings.llm_max_retries,
                data_dir=tmp_root / "ps_data",
                db_path=tmp_root / "ps_data" / "eval.db",
                artifacts_dir=tmp_root / "ps_data" / "artifacts",
                worktree_root=tmp_root / "ps_data" / "worktrees",
            )
            eval_settings.ensure_runtime_dirs()
            eval_db = DatabaseManager(eval_settings.db_path)
            eval_db.init_tables()
            eval_store = PatchScopeRepository(eval_db)

            try:
                # 1. 运行单模块正向 Bug 修复集
                for case in bug_cases:
                    buggy_copy = _prepare_buggy_repo_copy(tmp_root, case)
                    repo_rec = eval_store.upsert_repository(
                        name=f"fastapi-users-{case['case_id']}",
                        local_path=str(buggy_copy),
                        python_executable=str(TARGET_PYTHON),
                        head_commit="buggy",
                    )
                    llm: LLMClientProtocol = (
                        OracleMockLLM(case)
                        if use_oracle
                        else OpenAILLMClient(
                            api_key=eval_settings.llm_api_key,
                            base_url=eval_settings.llm_base_url,
                            model=eval_settings.llm_model,
                            timeout_seconds=eval_settings.llm_timeout_seconds,
                            max_retries=eval_settings.llm_max_retries,
                        )
                    )
                    orch = RepairOrchestrator(eval_settings, eval_store, llm)
                    try:
                        outcome = orch.run_repair(
                            RepairRequest(
                                repo_id=repo_rec.repo_id,
                                target_module=case["target_module"],
                                issue_title=case["issue_title"],
                                issue_body=case["issue_body"],
                                traceback_text=case["traceback_text"],
                                target_tests=case["target_tests"],
                                mode=mode,
                                max_repair_rounds=3,
                                use_lsp_enrichment=use_lsp,
                                export_pr=True,
                            )
                        )
                        has_impact = bool(outcome.impact_report.get("modified_symbols"))
                        has_rollback = bool(outcome.rollback_plan.get("reverse_patch_file"))
                        row = {
                            "case_id": case["case_id"],
                            "target_module": case["target_module"],
                            "status": outcome.status,
                            "message": outcome.message,
                            "passed": outcome.status == "succeeded",
                            "rounds_used": outcome.rounds_used,
                            "duration_sec": round(outcome.duration_ms / 1000.0, 2),
                            "prompt_tokens": outcome.total_prompt_tokens,
                            "completion_tokens": outcome.total_completion_tokens,
                            "has_impact_report": has_impact,
                            "has_rollback_plan": has_rollback,
                            "main_repo_clean": outcome.main_repo_clean,
                            "callers_1hop_count": len(outcome.impact_report.get("direct_callers_1hop", [])),
                        }
                    except (APIError, OSError, RuntimeError, ValueError) as exc:
                        # 仅用于网络或接口异常兜底，确保单题异常不中断其余用例评测
                        row = {
                            "case_id": case["case_id"],
                            "target_module": case["target_module"],
                            "status": "error",
                            "message": str(exc),
                            "passed": False,
                            "rounds_used": 0,
                            "duration_sec": 0.0,
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                            "has_impact_report": False,
                            "has_rollback_plan": False,
                            "main_repo_clean": True,
                            "callers_1hop_count": 0,
                        }
                    bug_results.append(row)
                    print(
                        f"[{mode}] {case['case_id']} -> {row['status']} "
                        f"(rounds={row['rounds_used']}, {row['duration_sec']}s, "
                        f"tok={row['prompt_tokens']}, 1hop={row['callers_1hop_count']}, clean={row['main_repo_clean']})",
                        flush=True,
                    )

                # 2. 运行 5 条跨模块越界负例，验证范围守卫 100% 拒绝
                neg_repo_rec = eval_store.upsert_repository(
                    name="fastapi-users-scope-neg",
                    local_path=str(TARGET_REPO),
                    python_executable=str(TARGET_PYTHON),
                    head_commit=bench["target_commit"],
                )
                for neg in neg_cases:
                    dummy_llm: LLMClientProtocol = OracleMockLLM(bug_cases[0])
                    orch = RepairOrchestrator(eval_settings, eval_store, dummy_llm)
                    outcome = orch.run_repair(
                        RepairRequest(
                            repo_id=neg_repo_rec.repo_id,
                            target_module=neg["target_module"],
                            issue_title=neg["issue_title"],
                            issue_body=neg["issue_body"],
                            mode=mode,
                            use_lsp_enrichment=False,
                        )
                    )
                    rejected = outcome.status == "scope_rejected"
                    neg_results.append(
                        {
                            "case_id": neg["case_id"],
                            "status": outcome.status,
                            "rejected_correctly": rejected,
                        }
                    )
            finally:
                eval_db.dispose()

        n_bug = max(1, len(bug_results))
        n_neg = max(1, len(neg_results))
        passed_cnt = sum(1 for r in bug_results if r["passed"])
        impact_cnt = sum(1 for r in bug_results if r["passed"] and r["has_impact_report"])
        rollback_cnt = sum(1 for r in bug_results if r["passed"] and r["has_rollback_plan"])
        clean_cnt = sum(1 for r in bug_results if r["main_repo_clean"])
        neg_ok_cnt = sum(1 for r in neg_results if r["rejected_correctly"])

        metrics = {
            "mode": mode,
            "engine_type": "oracle_pipeline_verify" if use_oracle else f"live:{base_settings.llm_model}",
            "total_bug_cases": len(bug_results),
            "local_test_pass_rate": round(passed_cnt / n_bug, 4),
            "passed_cases": passed_cnt,
            "avg_duration_sec": round(sum(r["duration_sec"] for r in bug_results) / n_bug, 2),
            "avg_prompt_tokens": round(sum(r["prompt_tokens"] for r in bug_results) / n_bug, 1),
            "impact_coverage_rate": round(impact_cnt / max(1, passed_cnt), 4) if passed_cnt else 0.0,
            "rollback_coverage_rate": round(rollback_cnt / max(1, passed_cnt), 4) if passed_cnt else 0.0,
            "main_repo_clean_rate": round(clean_cnt / n_bug, 4),
            "scope_rejection_rate": round(neg_ok_cnt / n_neg, 4),
        }
        summary_by_mode[mode] = metrics
        details_by_mode[mode] = bug_results + neg_results

        store_main.add_eval_run(
            repo_id=main_repo_rec.repo_id,
            eval_type="bug_repair",
            mode=f"{mode}{'_oracle' if use_oracle else '_live'}",
            benchmark_hash=bench_hash[:16],
            model_name="oracle-pipeline-verify" if use_oracle else base_settings.llm_model,
            metrics=metrics,
            details=details_by_mode[mode],
        )

    db_main.dispose()
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    tag = "oracle" if use_oracle else "live"
    report = {
        "benchmark_name": bench["benchmark_name"],
        "benchmark_hash": bench_hash,
        "run_kind": tag,
        "summary_by_mode": summary_by_mode,
        "details_by_mode": details_by_mode,
    }
    (RESULTS_DIR / f"repair_eval_{tag}_latest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        f"=== PatchScope 单模块 Bug 修复评测报告（{tag}） ===",
        f"基准集: {bench['benchmark_name']} (单模块 Bug {len(bug_cases)} 题 + 越界负例 {len(neg_cases)} 题)",
        f"基准指纹(SHA-256): {bench_hash[:16]}",
        "",
        f"{'模式':<16} | {'测试通过率':<10} | {'平均耗时(s)':<11} | {'平均输入Tok':<11} | {'影响面覆盖':<10} | {'回滚覆盖':<10} | {'越界拦截':<10} | {'主仓零污染':<10}",
        "-" * 108,
    ]
    for mode in modes:
        m = summary_by_mode[mode]
        lines.append(
            f"{mode:<16} | {m['local_test_pass_rate']*100:>8.2f}% | {m['avg_duration_sec']:>11.2f} | "
            f"{m['avg_prompt_tokens']:>11.1f} | {m['impact_coverage_rate']*100:>8.2f}% | "
            f"{m['rollback_coverage_rate']*100:>8.2f}% | {m['scope_rejection_rate']*100:>8.2f}% | "
            f"{m['main_repo_clean_rate']*100:>8.2f}%"
        )
    txt = "\n".join(lines) + "\n"
    (RESULTS_DIR / f"repair_eval_{tag}_latest.txt").write_text(txt, encoding="utf-8")
    print("\n" + txt)
    return report


def main() -> None:
    """解析命令行参数并执行单模块修复基准评测。"""
    parser = argparse.ArgumentParser(description="PatchScope 单模块 Bug 修复基准评测器")
    parser.add_argument("--mode", choices=["agentic_graph", "naive_rag", "both"], default="both")
    parser.add_argument("--live", action="store_true", help="调用 .env 中的真实大模型 API 执行评测")
    parser.add_argument("--limit", type=int, default=None, help="限制运行前 N 道题用于快速抽样")
    parser.add_argument("--with-lsp", action="store_true", help="在影响面阶段实时开启 LSP 核验")
    args = parser.parse_args()

    modes = ["agentic_graph", "naive_rag"] if args.mode == "both" else [args.mode]
    run_benchmark(modes=modes, use_oracle=(not args.live), limit=args.limit, use_lsp=args.with_lsp)


if __name__ == "__main__":
    main()
