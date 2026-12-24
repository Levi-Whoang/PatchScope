"""基于原生 git worktree 的隔离工作区与局部 pytest 回归执行器。

负责：
1. 在独立临时目录基于指定 base_commit 创建隔离工作树，确保主仓库工作区 100% 零污染；
2. 将经 AST 守卫校验通过的补丁写入隔离区，并在超时与输出截断保护下运行局部 pytest；
3. 结构化解析通过数、失败数与报错断言摘要；
4. 在 finally 块中带退避重试强制移除临时 worktree 并清理 git worktree 元数据，
   专门规避 Windows 下文件句柄残留导致的清理失败问题。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.exceptions import WorktreeExecutionError

# 解析 pytest 末行统计摘要（例如 "12 passed, 1 failed in 0.45s"）
PYTEST_PASSED_RE = re.compile(r"(\d+)\s+passed")
PYTEST_FAILED_RE = re.compile(r"(\d+)\s+failed")
PYTEST_ERROR_RE = re.compile(r"(\d+)\s+error")


@dataclass
class RegressionResult:
    """单次隔离工作区局部回归测试的结构化结果。

    属性:
        passed: 全部目标局部测试是否均通过（returncode == 0）
        return_code: pytest 子进程退出码
        command: 实际执行的完整 pytest 命令字符串
        passed_count: 通过用例数
        failed_count: 失败/错误用例数
        duration_sec: 执行耗时（秒）
        output_excerpt: 截断后的结构化 stdout/stderr 关键日志（供模型自修复阅读）
        timed_out: 是否触发单次执行超时保护
    """

    passed: bool
    return_code: int
    command: str
    passed_count: int
    failed_count: int
    duration_sec: float
    output_excerpt: str
    timed_out: bool = False

    def to_summary_dict(self) -> dict[str, Any]:
        """转换为便于落盘 SQLite 与写入影响面报告的字典。"""
        return {
            "passed": self.passed,
            "return_code": self.return_code,
            "command": self.command,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "duration_sec": round(self.duration_sec, 3),
            "timed_out": self.timed_out,
            "output_excerpt": self.output_excerpt,
        }


def get_git_status_porcelain(repo_root: Path) -> str:
    """获取主仓库当前 git status --porcelain 输出，用于验证主仓库零污染。

    参数:
        repo_root: 目标仓库根目录
    返回值:
        str: git status 精简文本输出
    """
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return proc.stdout.strip()


def infer_local_tests(
    repo_root: Path,
    target_module: str,
    default_test_dir: str = "tests",
) -> list[str]:
    """根据目标模块路径自动推断最匹配的局部 pytest 测试文件列表。

    兼容如 `fastapi_users/router/auth.py -> tests/test_router_auth.py`
    及 `fastapi_users/jwt.py -> tests/test_jwt.py` 等常见命名规范。

    参数:
        repo_root: 目标仓库根目录
        target_module: 目标模块或文件相对路径
        default_test_dir: 仓库测试目录名，默认 `tests`
    返回值:
        list[str]: 匹配到的局部测试文件相对路径列表；无精确匹配时回退至整个测试目录
    """
    test_root = repo_root / default_test_dir
    if not test_root.is_dir():
        return [default_test_dir]

    norm = target_module.replace("\\", "/").lstrip("./").rstrip("/")
    stem = norm[:-3] if norm.endswith(".py") else norm
    parts = [p for p in stem.split("/") if p]
    # 去掉顶层包名（如 fastapi_users）后拼出扁平测试后缀（如 router_auth、authentication_strategy_jwt）
    sub_parts = parts[1:] if len(parts) > 1 else parts
    joined_full = "_".join(sub_parts).lower()
    leaf = sub_parts[-1].lower() if sub_parts else ""

    all_tests = sorted(
        p.relative_to(repo_root).as_posix()
        for p in test_root.rglob("test_*.py")
    )

    # 1. 优先精确匹配 `test_<sub_parts>.py`
    exact = [t for t in all_tests if Path(t).stem.lower() == f"test_{joined_full}"]
    if exact:
        return exact

    # 2. 次优匹配包含完整子路径片段的测试（例如 target_module 为目录 `fastapi_users/router`）
    prefix_matches = [
        t for t in all_tests if Path(t).stem.lower().startswith(f"test_{joined_full}_")
    ]
    if prefix_matches:
        return prefix_matches

    # 3. 再次匹配包含末级模块名的测试文件
    if leaf:
        leaf_matches = [t for t in all_tests if leaf in Path(t).stem.lower()]
        if leaf_matches:
            return leaf_matches

    return [default_test_dir]


class WorktreeTestRunner:
    """基于 git worktree 的隔离补丁验证与局部回归执行器。

    属性:
        worktree_root: 隔离工作区临时根目录
        pytest_timeout_seconds: 单次测试子进程超时上限（秒）
    """

    def __init__(self, worktree_root: Path, pytest_timeout_seconds: int = 60) -> None:
        """初始化隔离测试执行器。

        参数:
            worktree_root: 临时工作树存放目录
            pytest_timeout_seconds: pytest 超时时间（秒）
        返回值:
            None
        """
        self.worktree_root = worktree_root.resolve()
        self.pytest_timeout_seconds = pytest_timeout_seconds
        self.worktree_root.mkdir(parents=True, exist_ok=True)

    def run_regression(
        self,
        repo_root: Path,
        base_commit: str,
        python_executable: str,
        updated_files: dict[str, str],
        target_tests: list[str],
        task_tag: str = "task",
    ) -> RegressionResult:
        """在全新隔离 git worktree 中写入补丁并运行局部 pytest 回归测试。

        参数:
            repo_root: 主仓库根目录（只读，绝不直接改写）
            base_commit: 检出的基线 Git Commit SHA
            python_executable: 靶场绑定的 Python 解释器绝对路径
            updated_files: AST 守卫通过后的新文件内容映射 `{rel_path: new_source}`
            target_tests: 待执行的局部 pytest 用例路径列表
            task_tag: 用于标识临时工作区目录的任务前缀
        返回值:
            RegressionResult: 结构化测试执行结果
        异常:
            WorktreeExecutionError: 隔离工作区创建失败或写入越界时抛出
        """
        resolved_root = repo_root.resolve()
        wt_dir = self.worktree_root / f"{task_tag}_{uuid.uuid4().hex[:8]}"
        use_git_worktree = (resolved_root / ".git").exists() and base_commit not in ("", "unknown", "local-dir")

        # 1. Git 仓库使用原生 detached worktree 隔离；普通本地目录使用独立临时副本隔离，均保证原目录零污染
        if use_git_worktree:
            add_proc = subprocess.run(
                ["git", "worktree", "add", "--detach", str(wt_dir), base_commit],
                cwd=str(resolved_root),
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            if add_proc.returncode != 0:
                raise WorktreeExecutionError(
                    f"创建隔离 git worktree 失败: {add_proc.stderr.strip()}",
                    {"worktree_dir": str(wt_dir), "base_commit": base_commit},
                )
        else:
            shutil.copytree(
                resolved_root,
                wt_dir,
                ignore=shutil.ignore_patterns(
                    ".git",
                    ".venv",
                    "venv",
                    "node_modules",
                    "__pycache__",
                    ".pytest_cache",
                    ".mypy_cache",
                    ".ruff_cache",
                    ".patchscope_data",
                ),
            )

        try:
            # 2. 将经过 AST 校验的新源码内容写入隔离工作区
            for rel_path, new_text in updated_files.items():
                dst = (wt_dir / rel_path).resolve()
                if not dst.is_relative_to(wt_dir.resolve()):
                    raise WorktreeExecutionError(f"隔离区写入路径越界: {rel_path}")
                dst.write_text(new_text, encoding="utf-8")

            # 3. 在隔离工作区下以参数列表（shell=False）运行局部 pytest
            test_args = target_tests if target_tests else ["tests"]
            cmd = [python_executable, "-m", "pytest", *test_args, "-v", "--tb=short"]
            run_env = os.environ.copy()
            # 强制将隔离工作区根目录置于 PYTHONPATH 首位，确保导入的是打补丁后的隔离代码
            run_env["PYTHONPATH"] = str(wt_dir)

            start_ts = time.perf_counter()
            timed_out = False
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(wt_dir),
                    env=run_env,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=self.pytest_timeout_seconds,
                )
                return_code = proc.returncode
                combined_output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                return_code = -1
                out_part = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                err_part = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                combined_output = f"[TIMEOUT after {self.pytest_timeout_seconds}s]\n{out_part}\n{err_part}"

            duration_sec = time.perf_counter() - start_ts
            passed_cnt, failed_cnt = self._parse_pytest_counts(combined_output)
            excerpt = self._trim_output(combined_output, max_chars=6000)

            return RegressionResult(
                passed=(return_code == 0 and not timed_out),
                return_code=return_code,
                command=f"pytest {' '.join(test_args)} -v --tb=short",
                passed_count=passed_cnt,
                failed_count=failed_cnt,
                duration_sec=duration_sec,
                output_excerpt=excerpt,
                timed_out=timed_out,
            )
        finally:
            # 无论测试通过还是发生异常，始终清理临时隔离目录防止磁盘和 Git 元数据泄露
            if use_git_worktree:
                self._cleanup_worktree(resolved_root, wt_dir)
            elif wt_dir.exists():
                shutil.rmtree(wt_dir, ignore_errors=True)

    @staticmethod
    def _parse_pytest_counts(output: str) -> tuple[int, int]:
        """从 pytest 汇总输出中提取通过数与失败/错误数。"""
        passed = 0
        failed = 0
        # 从输出末尾向上匹配 pytest 最终汇总行
        tail = output[-1200:]
        m_pass = PYTEST_PASSED_RE.search(tail)
        if m_pass:
            passed = int(m_pass.group(1))
        m_fail = PYTEST_FAILED_RE.search(tail)
        if m_fail:
            failed += int(m_fail.group(1))
        m_err = PYTEST_ERROR_RE.search(tail)
        if m_err:
            failed += int(m_err.group(1))
        return passed, failed

    @staticmethod
    def _trim_output(output: str, max_chars: int = 6000) -> str:
        """截断超长测试日志，保留头部摘要与尾部关键失败断言。"""
        cleaned = output.strip()
        if len(cleaned) <= max_chars:
            return cleaned
        head = int(max_chars * 0.3)
        tail = max_chars - head - 40
        return f"{cleaned[:head]}\n... [中间日志已截断，共 {len(cleaned)} 字符] ...\n{cleaned[-tail:]}"

    @staticmethod
    def _cleanup_worktree(repo_root: Path, wt_dir: Path) -> None:
        """带退避重试的 Windows 安全 worktree 清理流程。"""
        for attempt in range(3):
            proc = subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt_dir)],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            if proc.returncode == 0 and not wt_dir.exists():
                break
            # Windows 下偶发子进程释放句柄延迟，退避后手动删除残余目录再 prune
            time.sleep(0.3 * (attempt + 1))
            if wt_dir.exists():
                shutil.rmtree(wt_dir, ignore_errors=True)
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
