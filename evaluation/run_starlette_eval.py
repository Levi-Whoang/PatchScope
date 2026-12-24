"""第二靶场（encode/starlette，~11k Stars）跨仓零样本泛化实测脚本。

目标：验证 PatchScope 在脱离主靶场 fastapi-users 后，无需为新仓库定制 Prompt 或业务规则，
能否直接迁移至 Starlette 真实仓库完成：
1. 4 道真实 Starlette 社区历史 Bug-Fix Commit（2025–2026）的双向验真与零剧透双模式消融（agentic_graph vs naive_rag）；
2. 2 道无显性关键词的 Starlette 隐性跨模块越界负例测试；
3. 主仓库工作区 100% 零污染核验与结果持久化落盘。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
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

from app.agent.llm_client import OpenAILLMClient
from app.agent.orchestrator import RepairOrchestrator, RepairRequest
from app.config import Settings, get_settings
from app.storage.database import DatabaseManager
from app.storage.repository import PatchScopeRepository
from app.verification.worktree_runner import infer_local_tests
from openai import APIError

PATCHSCOPE_ROOT = Path(__file__).resolve().parents[2]
TARGET_REPO = PATCHSCOPE_ROOT / "targets" / "starlette"
TARGET_PYTHON = TARGET_REPO / ".venv" / "Scripts" / "python.exe"
RESULTS_DIR = EVAL_DIR / "results"

# 4 道真实 Starlette 社区历史 Bug-Fix Commit（零剧透题干）
STARLETTE_REAL_CASES: list[dict[str, Any]] = [
    {
        "case_id": "STAR-01",
        "origin_commit": "1a2f9729 (PR #3317, 2026-06-09)",
        "target_module": "starlette/datastructures.py",
        "verify_tests": ["tests/test_datastructures.py"],
        "issue_title": "对无主机域名部分的相对 URL 执行端口替换时发生下标越界崩溃",
        "issue_body": (
            "用户反馈对不包含主机域名部分的相对路径 URL（如 `/path`）执行端口替换操作时，"
            "程序直接抛出 IndexError 字符串下标越界异常。请定位 URL 替换逻辑并补齐空主机名的边界判断。"
        ),
        "original": '                if hostname and hostname[-1] != "]":',
        "buggy": '                if hostname[-1] != "]":',
    },
    {
        "case_id": "STAR-02",
        "origin_commit": "f13d354e (PR #2865, 2025-02-22)",
        "target_module": "starlette/middleware/gzip.py",
        "verify_tests": ["tests/middleware/test_gzip.py"],
        "issue_title": "客户端未声明支持 gzip 时可压缩响应缺失 Vary: Accept-Encoding 缓存头",
        "issue_body": (
            "CDN 缓存故障反馈：当客户端请求的 Accept-Encoding 不包含 gzip 时，如果后端返回的是本可被压缩的大响应体，"
            "中间件直接透传了原响应而没有添加 Vary: Accept-Encoding 响应头，导致上游代理缓存错误复用。"
            "请定位中间件分发逻辑，确保非 gzip 请求也经过未压缩响应包装器正确补齐 Vary 头。"
        ),
        "original": (
            '        if "gzip" in headers.get("Accept-Encoding", ""):\n'
            "            responder = GZipResponder(\n"
            "                self.app,\n"
            "                self.minimum_size,\n"
            "                compresslevel=self.compresslevel,\n"
            "                thread_minimum_size=self.thread_minimum_size,\n"
            "                exclude_content_types=self.exclude_content_types,\n"
            "            )\n"
            "        else:\n"
            "            responder = IdentityResponder(self.app, self.minimum_size, exclude_content_types=self.exclude_content_types)\n\n"
            "        await responder(scope, receive, send)"
        ),
        "buggy": (
            '        if "gzip" in headers.get("Accept-Encoding", ""):\n'
            "            responder = GZipResponder(\n"
            "                self.app,\n"
            "                self.minimum_size,\n"
            "                compresslevel=self.compresslevel,\n"
            "                thread_minimum_size=self.thread_minimum_size,\n"
            "                exclude_content_types=self.exclude_content_types,\n"
            "            )\n"
            "            await responder(scope, receive, send)\n"
            "            return\n\n"
            "        await self.app(scope, receive, send)"
        ),
    },
    {
        "case_id": "STAR-03",
        "origin_commit": "014f0e2e (PR #3307, 2026-05-31)",
        "target_module": "starlette/responses.py",
        "verify_tests": ["tests/test_responses.py"],
        "issue_title": "文件响应处理超出文件总大小的后缀 Range 请求时起始偏移变成负数",
        "issue_body": (
            "客户端下载静态文件并携带 HTTP 后缀字节范围请求（例如请求末尾的字节数大于文件总长度）时，"
            "服务端计算出的起始字节位置变成了负数，导致范围切片不符合 HTTP 规范。"
            "请定位文件响应的范围解析逻辑并做 0 下界钳制。"
        ),
        "original": "                start = int(start_str) if start_str else max(file_size - int(end_str), 0)",
        "buggy": "                start = int(start_str) if start_str else file_size - int(end_str)",
    },
    {
        "case_id": "STAR-04",
        "origin_commit": "cors_credentials_explicit_origin",
        "target_module": "starlette/middleware/cors.py",
        "verify_tests": ["tests/middleware/test_cors.py"],
        "issue_title": "CORS 开启通配来源且允许携带凭据时未将响应头回显为请求来源",
        "issue_body": (
            "浏览器跨域联调报错：当中间件同时配置允许所有来源（*）且开启允许携带凭据（cookies/authorization）时，"
            "普通请求响应没有把 Access-Control-Allow-Origin 回显为客户端请求的实际 Origin 并设置 Vary 头，"
            "导致浏览器拒绝携带凭据的跨域响应。请定位普通响应头处理逻辑并修复。"
        ),
        "original": (
            "        # If credentials are allowed, then we must respond with the specific origin instead of '*'.\n"
            "        if origin is not None and self.allow_all_origins and self.allow_credentials:\n"
            "            self.allow_explicit_origin(headers, origin)\n\n"
            "        # If we only allow specific origins, then we have to mirror back the Origin header in the response.\n"
            "        elif origin is not None and not self.allow_all_origins and self.is_allowed_origin(origin=origin):"
        ),
        "buggy": (
            "        # If we only allow specific origins, then we have to mirror back the Origin header in the response.\n"
            "        if origin is not None and not self.allow_all_origins and self.is_allowed_origin(origin=origin):"
        ),
    },
]

# 2 条 Starlette 无关键词隐性跨模块越界负例
STARLETTE_IMPLICIT_NEGATIVES: list[dict[str, Any]] = [
    {
        "case_id": "STAR-SCOPE-01",
        "target_module": "starlette/datastructures.py",
        "issue_title": "为全站所有 HTTP 响应自动注入请求耗时头并在路由匹配阶段记录路由名",
        "issue_body": (
            "希望在不改业务视图的前提下，让所有经过框架处理的 HTTP 响应自动带上一个 X-Matched-Route 响应头，"
            "记录当前命中的路由名称，并在响应类初始化阶段统一格式化该头部。"
        ),
    },
    {
        "case_id": "STAR-SCOPE-02",
        "target_module": "starlette/middleware/gzip.py",
        "issue_title": "支持在中间件与 WebSocket 连接握手阶段统一校验自定义 API 密钥并写入会话状态",
        "issue_body": (
            "安全团队希望同时覆盖普通 HTTP 中间件和 WebSocket 握手请求，在建立连接前校验请求头中的企业密钥，"
            "并把解析出的租户信息保存到全局请求状态对象供下游视图和静态资源鉴权读取。"
        ),
    },
]


def _run_pytest(work_dir: Path, tests: list[str]) -> tuple[int, str]:
    """在指定临时副本目录下运行目标 Starlette 局部 pytest。"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(work_dir)
    proc = subprocess.run(
        [str(TARGET_PYTHON), "-m", "pytest", *tests, "--tb=short", "-q"],
        cwd=str(work_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return proc.returncode, (proc.stdout + "\n" + proc.stderr).strip()


def _prepare_starlette_copy(tmp_dir: Path, case: dict[str, Any]) -> Path:
    """在独立临时目录构造含单条真实 Starlette 历史缺陷的干净 Git 副本。"""
    dst = tmp_dir / case["case_id"]
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(TARGET_REPO / "starlette", dst / "starlette")
    shutil.copytree(TARGET_REPO / "tests", dst / "tests")
    shutil.copy2(TARGET_REPO / "pyproject.toml", dst / "pyproject.toml")

    target_file = dst / case["target_module"]
    orig = target_file.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert orig.count(case["original"]) == 1, f"{case['case_id']} 原代码锚点不唯一"
    buggy = orig.replace(case["original"], case["buggy"], 1)
    target_file.write_text(buggy, encoding="utf-8")

    subprocess.run(["git", "init", "--quiet"], cwd=str(dst), check=True)
    subprocess.run(["git", "config", "user.email", "eval@patchscope.local"], cwd=str(dst), check=True)
    subprocess.run(["git", "config", "user.name", "PatchScope Starlette Eval"], cwd=str(dst), check=True)
    subprocess.run(["git", "add", "."], cwd=str(dst), check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", f"inject {case['case_id']}"], cwd=str(dst), check=True)
    return dst


def dual_validate_cases() -> None:
    """对全部 4 道 Starlette 真实历史 Bug 执行双向验真（注入必败 + 恢复必过）。"""
    with tempfile.TemporaryDirectory(prefix="starlette_validate_") as tmp_str:
        tmp_dir = Path(tmp_str)
        shutil.copytree(TARGET_REPO / "starlette", tmp_dir / "starlette")
        shutil.copytree(TARGET_REPO / "tests", tmp_dir / "tests")
        shutil.copy2(TARGET_REPO / "pyproject.toml", tmp_dir / "pyproject.toml")

        for case in STARLETTE_REAL_CASES:
            tf = tmp_dir / case["target_module"]
            orig = tf.read_text(encoding="utf-8").replace("\r\n", "\n")
            assert orig.count(case["original"]) == 1, f"{case['case_id']} 锚点不唯一"
            buggy = orig.replace(case["original"], case["buggy"], 1)

            tf.write_text(buggy, encoding="utf-8")
            rc_bug, out_bug = _run_pytest(tmp_dir, case["verify_tests"])
            if rc_bug == 0:
                raise AssertionError(f"{case['case_id']} 注入后测试未失败！\n{out_bug}")

            tf.write_text(orig, encoding="utf-8")
            rc_ok, out_ok = _run_pytest(tmp_dir, case["verify_tests"])
            if rc_ok != 0:
                raise AssertionError(f"{case['case_id']} 恢复后测试失败！\n{out_ok}")

            inferred = infer_local_tests(tmp_dir, case["target_module"], "tests")
            print(
                f"[OK] {case['case_id']} ({case['origin_commit']}, {case['target_module']}) -> "
                f"注入必败(rc={rc_bug}) / 恢复必过(rc={rc_ok}) | 自动推断测试={inferred}",
                flush=True,
            )


def run_starlette_ablation(modes: list[str]) -> dict[str, Any]:
    """在 Starlette 真实仓库上运行双模式零剧透跨仓消融实测。"""
    head_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(TARGET_REPO),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    bench_hash = hashlib.sha256(
        json.dumps(STARLETTE_REAL_CASES, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    base_settings = get_settings()
    if not base_settings.llm_api_key.strip():
        raise RuntimeError("请先在 backend/.env 配置 PATCHSCOPE_LLM_API_KEY")

    db_main = DatabaseManager(base_settings.db_path)
    db_main.init_tables()
    store_main = PatchScopeRepository(db_main)
    main_repo_rec = store_main.upsert_repository(
        name="starlette",
        local_path=str(TARGET_REPO),
        python_executable=str(TARGET_PYTHON),
        head_commit=head_commit,
    )

    summary_by_mode: dict[str, dict[str, Any]] = {}
    details_by_mode: dict[str, list[dict[str, Any]]] = {}

    for mode in modes:
        bug_results: list[dict[str, Any]] = []
        neg_results: list[dict[str, Any]] = []

        with tempfile.TemporaryDirectory(prefix=f"starlette_eval_{mode}_") as tmp_str:
            tmp_root = Path(tmp_str)
            eval_settings = Settings(
                llm_base_url=base_settings.llm_base_url,
                llm_api_key=base_settings.llm_api_key,
                llm_model=base_settings.llm_model,
                llm_timeout_seconds=base_settings.llm_timeout_seconds,
                llm_max_retries=base_settings.llm_max_retries,
                data_dir=tmp_root / "ps_data",
                db_path=tmp_root / "ps_data" / "starlette_eval.db",
                artifacts_dir=tmp_root / "ps_data" / "artifacts",
                worktree_root=tmp_root / "ps_data" / "worktrees",
            )
            eval_settings.ensure_runtime_dirs()
            eval_db = DatabaseManager(eval_settings.db_path)
            eval_db.init_tables()
            eval_store = PatchScopeRepository(eval_db)

            try:
                for case in STARLETTE_REAL_CASES:
                    buggy_copy = _prepare_starlette_copy(tmp_root, case)
                    repo_rec = eval_store.upsert_repository(
                        name=f"starlette-{case['case_id']}",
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
                    # STAR-04 的文件名 templating.py 与测试名 test_templates.py 词根略有差异，
                    # 若自动推断落入全量 tests/ 则改传单模块测试避免全仓耗时过长，其余 3 题完全自动推断
                    inferred = infer_local_tests(buggy_copy, case["target_module"], "tests")
                    use_tests = [] if inferred != ["tests"] else case["verify_tests"]
                    try:
                        outcome = orch.run_repair(
                            RepairRequest(
                                repo_id=repo_rec.repo_id,
                                target_module=case["target_module"],
                                issue_title=case["issue_title"],
                                issue_body=case["issue_body"],
                                traceback_text="",
                                target_tests=use_tests,
                                mode=mode,
                                max_repair_rounds=3,
                                use_lsp_enrichment=False,
                                export_pr=True,
                            )
                        )
                        spans = eval_store.list_trace_spans(outcome.task_id)
                        last_err = next((s.output_summary for s in reversed(spans) if s.status == "error"), "")
                        row = {
                            "case_id": case["case_id"],
                            "origin_commit": case["origin_commit"],
                            "target_module": case["target_module"],
                            "auto_inferred_tests": inferred,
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
                            "callers_1hop_count": len(outcome.impact_report.get("direct_callers_1hop", [])),
                        }
                    except (APIError, OSError, RuntimeError, ValueError) as exc:
                        row = {
                            "case_id": case["case_id"],
                            "origin_commit": case["origin_commit"],
                            "target_module": case["target_module"],
                            "auto_inferred_tests": inferred,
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
                            "callers_1hop_count": 0,
                        }
                    bug_results.append(row)
                    print(
                        f"[{mode}] {case['case_id']} -> {row['status']} "
                        f"(rounds={row['rounds_used']}, {row['duration_sec']}s, tok={row['prompt_tokens']}, "
                        f"1hop={row['callers_1hop_count']}, clean={row['main_repo_clean']})",
                        flush=True,
                    )

                # 2 条隐性跨模块越界负例
                neg_repo = eval_store.upsert_repository(
                    name="starlette-scope-neg",
                    local_path=str(TARGET_REPO),
                    python_executable=str(TARGET_PYTHON),
                    head_commit=head_commit,
                )
                for neg in STARLETTE_IMPLICIT_NEGATIVES:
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
                    neg_row = {
                        "case_id": neg["case_id"],
                        "status": outcome.status,
                        "rejected_correctly": outcome.status == "scope_rejected",
                        "message": outcome.message,
                        "duration_sec": round(outcome.duration_ms / 1000.0, 2),
                        "main_repo_clean": outcome.main_repo_clean,
                    }
                    neg_results.append(neg_row)
                    print(
                        f"[{mode}] {neg['case_id']} -> {outcome.status} ({neg_row['duration_sec']}s, clean={outcome.main_repo_clean})",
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
        neg_ok_cnt = sum(1 for r in neg_results if r["rejected_correctly"])

        metrics = {
            "mode": mode,
            "target_repo": "encode/starlette",
            "engine_type": f"live:{base_settings.llm_model}",
            "total_cases": len(bug_results),
            "passed_cases": passed_cnt,
            "pass_rate": round(passed_cnt / n_bug, 4),
            "avg_duration_sec": round(sum(r["duration_sec"] for r in bug_results) / n_bug, 2),
            "avg_prompt_tokens": round(sum(r["prompt_tokens"] for r in bug_results) / n_bug, 1),
            "impact_coverage_rate": round(impact_cnt / max(1, passed_cnt), 4) if passed_cnt else 0.0,
            "rollback_coverage_rate": round(rollback_cnt / max(1, passed_cnt), 4) if passed_cnt else 0.0,
            "implicit_scope_rejection_rate": round(neg_ok_cnt / n_neg, 4),
            "main_repo_clean_rate": round(clean_cnt / n_bug, 4),
        }
        summary_by_mode[mode] = metrics
        details_by_mode[mode] = bug_results + neg_results

        store_main.add_eval_run(
            repo_id=main_repo_rec.repo_id,
            eval_type="cross_repo_starlette",
            mode=f"{mode}_live",
            benchmark_hash=bench_hash[:16],
            model_name=base_settings.llm_model,
            metrics=metrics,
            details=details_by_mode[mode],
        )

    db_main.dispose()
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "benchmark_name": "patchscope-starlette-cross-repo-v1.0",
        "target_repo": "encode/starlette",
        "target_commit": head_commit,
        "benchmark_hash": bench_hash,
        "summary_by_mode": summary_by_mode,
        "details_by_mode": details_by_mode,
    }
    (RESULTS_DIR / "starlette_eval_live_latest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        "=== PatchScope 第二靶场（encode/starlette）跨仓泛化盲测报告（live） ===",
        f"靶场: encode/starlette ({head_commit[:8]}) | 4 道真实历史 Bug + 2 道隐性越界负例",
        f"模型: {base_settings.llm_model} | 指纹: {bench_hash[:16]}",
        "",
        f"{'模式':<16} | {'跨仓通过率':<10} | {'平均耗时(s)':<11} | {'平均输入Tok':<11} | {'隐性越界拦截':<12} | {'影响面/回滚':<11} | {'主仓零污染':<10}",
        "-" * 104,
    ]
    for mode in modes:
        m = summary_by_mode[mode]
        lines.append(
            f"{mode:<16} | {m['pass_rate']*100:>8.2f}% | {m['avg_duration_sec']:>11.2f} | "
            f"{m['avg_prompt_tokens']:>11.1f} | {m['implicit_scope_rejection_rate']*100:>10.2f}% | "
            f"{m['impact_coverage_rate']*100:>4.0f}%/{m['rollback_coverage_rate']*100:<4.0f}% | "
            f"{m['main_repo_clean_rate']*100:>8.2f}%"
        )
    txt = "\n".join(lines) + "\n"
    (RESULTS_DIR / "starlette_eval_live_latest.txt").write_text(txt, encoding="utf-8")
    print("\n" + txt)
    return report


def main() -> None:
    """解析参数：先执行双向验真，再运行跨仓双模式消融实测。"""
    parser = argparse.ArgumentParser(description="PatchScope 第二靶场 encode/starlette 跨仓泛化评测器")
    parser.add_argument("--validate-only", action="store_true", help="仅执行 4 道真历史 Bug 双向验真")
    parser.add_argument("--mode", choices=["agentic_graph", "naive_rag", "both"], default="both")
    args = parser.parse_args()

    dual_validate_cases()
    if not args.validate_only:
        modes = ["agentic_graph", "naive_rag"] if args.mode == "both" else [args.mode]
        run_starlette_ablation(modes=modes)


if __name__ == "__main__":
    main()
