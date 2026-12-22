"""Python 报错栈（Traceback）与 Issue 入口符号解析模块。

从用户提交的 Issue 描述或 pytest 失败日志中精准提取：
1. 异常类型与错误消息（如 `ZeroDivisionError: division by zero`）；
2. 全部仓库内部栈帧 `(rel_path, line_no, func_name)`（自动过滤第三方 site-packages 栈帧）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# 匹配标准 Python Traceback 帧：`File "path/to/file.py", line 42, in func_name`
PY_TRACEBACK_FRAME_RE = re.compile(
    r'File\s+"([^"]+\.py)",\s+line\s+(\d+)(?:,\s+in\s+([^\r\n]+))?'
)
# 匹配 pytest 简短报错行：`fastapi_users/jwt.py:42: ValueError`
PYTEST_SHORT_FRAME_RE = re.compile(r"([A-Za-z0-9_./\\-]+\.py):(\d+):")
# 匹配末尾异常类名行（如 `AssertionError: ...` 或 `jwt.exceptions.InvalidTokenError: ...`）
EXCEPTION_LINE_RE = re.compile(
    r"^\s*([A-Za-z_][\w.]*(?:Error|Exception|Warning|Failure))\s*:\s*(.+)$",
    re.MULTILINE,
)


@dataclass
class StackFrame:
    """单个定位到目标仓库内部的报错栈帧。"""

    file_path: str
    line: int
    function_name: str = ""


@dataclass
class ParsedTraceback:
    """结构化报错栈解析结果。"""

    exception_type: str = ""
    exception_message: str = ""
    frames: list[StackFrame] = field(default_factory=list)


def normalize_repo_rel_path(raw_path: str, repo_root: Path) -> str | None:
    """将报错栈中的绝对或相对路径归一化为目标仓库内的有效相对路径。

    参数:
        raw_path: Traceback 中原始文件路径字符串
        repo_root: 目标仓库根目录绝对路径
    返回值:
        str | None: 属于仓库内部文件返回正斜杠相对路径；第三方库或不存在文件返回 None
    """
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned or "site-packages" in cleaned or ".venv/" in cleaned:
        return None

    resolved_root = repo_root.resolve()
    candidate = Path(cleaned)

    # 1. 若为绝对路径，直接判断是否位于仓库根目录内
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(resolved_root)
            if (resolved_root / rel).is_file():
                return rel.as_posix()
        except ValueError:
            pass
        # 兼容在其他目录（如隔离 worktree）生成的绝对路径，尝试按仓库内后缀匹配
        parts = candidate.parts
        for idx in range(len(parts)):
            suffix = Path(*parts[idx:])
            if (resolved_root / suffix).is_file():
                return suffix.as_posix()
        return None

    # 2. 相对路径直接校验是否存在于仓库内
    rel_clean = cleaned.lstrip("./")
    if (resolved_root / rel_clean).is_file():
        return rel_clean
    return None


def parse_traceback(text: str, repo_root: Path) -> ParsedTraceback:
    """从 Issue 正文或报错栈中提取仓库内有效栈帧与异常信息。

    参数:
        text: 包含 Traceback 或 pytest 失败信息的文本
        repo_root: 目标仓库根目录
    返回值:
        ParsedTraceback: 去重后的仓库内栈帧（按最内层/最接近崩溃点优先排序）与异常详情
    """
    if not text:
        return ParsedTraceback()

    frames: list[StackFrame] = []
    seen: set[tuple[str, int]] = set()

    # 1. 解析标准 Python `File "...", line N, in fn` 栈帧
    for match in PY_TRACEBACK_FRAME_RE.finditer(text):
        rel = normalize_repo_rel_path(match.group(1), repo_root)
        line_no = int(match.group(2))
        func_name = (match.group(3) or "").strip()
        if rel is not None and (rel, line_no) not in seen:
            seen.add((rel, line_no))
            frames.append(StackFrame(file_path=rel, line=line_no, function_name=func_name))

    # 2. 补充解析 pytest 简短路径 `path.py:42:` 帧
    for match in PYTEST_SHORT_FRAME_RE.finditer(text):
        rel = normalize_repo_rel_path(match.group(1), repo_root)
        line_no = int(match.group(2))
        if rel is not None and (rel, line_no) not in seen:
            seen.add((rel, line_no))
            frames.append(StackFrame(file_path=rel, line=line_no, function_name=""))

    # Python Traceback 最底部的栈帧通常是实际抛出异常的最内层位置，反转使其优先
    frames.reverse()

    exc_type = ""
    exc_msg = ""
    exc_matches = list(EXCEPTION_LINE_RE.finditer(text))
    if exc_matches:
        last = exc_matches[-1]
        exc_type = last.group(1).strip()
        exc_msg = last.group(2).strip()

    return ParsedTraceback(
        exception_type=exc_type,
        exception_message=exc_msg,
        frames=frames,
    )
