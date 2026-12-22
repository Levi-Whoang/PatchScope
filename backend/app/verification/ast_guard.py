"""结构化补丁转换与三重 AST 静态校验守卫模块。

负责在补丁落盘进入 git worktree 之前完成四步确定性检查：
1. Search-Replace 锚定块精确唯一匹配并合成标准 Unified Diff；
2. 单模块范围守卫（禁止修改目标模块外业务文件，严禁篡改任何测试文件）；
3. Tree-sitter 语法合法性检查（零 ERROR/MISSING 语法树节点）；
4. 公共函数/方法签名契约检查（若修改必填参数且存在模块外调用方则阻断）。
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.understanding.ast_parser import PythonAstParser
from app.understanding.call_graph import RepoCallGraph


@dataclass
class SearchReplaceEdit:
    """单个文件内的结构化 Search-Replace 修改块。

    属性:
        file_path: 相对目标仓库根目录的文件路径（正斜杠）
        target_symbol: 预期修改的目标符号限定名
        search_block: 目标文件中必须唯一匹配的原始代码片段
        replace_block: 替换后的新代码片段
    """

    file_path: str
    target_symbol: str
    search_block: str
    replace_block: str


@dataclass
class GuardCheckResult:
    """三重静态守卫的完整校验结果。

    属性:
        ok: 是否全部检查通过
        ast_valid: Tree-sitter 语法校验是否通过
        scope_valid: 单模块范围与禁改测试守卫是否通过
        contract_valid: 公共接口契约检查是否通过
        error_code: 失败时的标准业务错误码（成功为空串）
        error_message: 面向模型自修复与用户的中文错误诊断
        unified_diff: 合成后的标准多文件 Unified Diff（正向补丁）
        reverse_diff: 对应的标准反向回滚 Unified Diff
        updated_files: 内存中完成替换的新文件文本映射 `{rel_path: new_source}`
        modified_symbols: 本次修改实际触及的符号列表（含增删行统计）
    """

    ok: bool
    ast_valid: bool
    scope_valid: bool
    contract_valid: bool
    error_code: str = ""
    error_message: str = ""
    unified_diff: str = ""
    reverse_diff: str = ""
    updated_files: dict[str, str] = field(default_factory=dict)
    modified_symbols: list[dict[str, Any]] = field(default_factory=list)


def is_test_file_path(rel_path: str) -> bool:
    """判断给定相对路径是否属于测试目录或测试文件。

    参数:
        rel_path: 规范化后的仓库相对路径
    返回值:
        bool: True 表示属于测试文件，按单模块修复红线严禁被补丁修改
    """
    normalized = rel_path.replace("\\", "/").lstrip("./")
    parts = [p for p in normalized.split("/") if p]
    if not parts:
        return False
    if parts[0] in ("tests", "test"):
        return True
    filename = parts[-1]
    return filename.startswith("test_") or filename.endswith("_test.py") or filename == "conftest.py"


def is_within_target_module(rel_path: str, target_module: str) -> bool:
    """校验待修改文件路径是否严格落在允许的单模块或单文件边界内。

    参数:
        rel_path: 补丁修改的相对文件路径
        target_module: 任务允许的目标模块路径（单个 `.py` 文件或单个模块子目录）
    返回值:
        bool: True 表示符合单模块范围约束
    """
    norm_file = rel_path.replace("\\", "/").lstrip("./")
    norm_target = target_module.replace("\\", "/").lstrip("./").rstrip("/")
    if not norm_target:
        return False
    # 场景 A：目标边界为单个文件，要求精确相等
    if norm_target.endswith(".py"):
        return norm_file == norm_target
    # 场景 B：目标边界为单个模块目录，要求位于该目录前缀下
    return norm_file == norm_target or norm_file.startswith(f"{norm_target}/")


def apply_search_replace(original_text: str, search_block: str, replace_block: str) -> tuple[bool, str, str]:
    """在内存原文中执行精确唯一 Search-Replace 替换（支持行尾空白归一化容错）。

    参数:
        original_text: 目标文件原始源码文本
        search_block: 锚定原代码片段
        replace_block: 替换后新代码片段
    返回值:
        tuple[bool, str, str]: `(是否成功, 新文本或原文, 失败原因说明)`
    """
    if not search_block:
        return False, original_text, "search_block 不能为空"

    # 统一换行符为 LF 进行匹配，防止 Windows CRLF 与模型输出 LF 产生假性不匹配
    norm_orig = original_text.replace("\r\n", "\n")
    norm_search = search_block.replace("\r\n", "\n")
    norm_replace = replace_block.replace("\r\n", "\n")

    count = norm_orig.count(norm_search)
    if count == 1:
        return True, norm_orig.replace(norm_search, norm_replace, 1), ""
    if count > 1:
        return (
            False,
            original_text,
            f"search_block 在文件中命中 {count} 处不唯一，请补充前后 2 行上下文消除歧义",
        )

    # 二次兜底：按行剥离行尾空格后尝试唯一滑动窗口匹配
    orig_lines = norm_orig.splitlines(keepends=True)
    search_lines = norm_search.splitlines()
    if not search_lines:
        return False, original_text, "search_block 不包含有效代码行"

    stripped_search = [line.rstrip() for line in search_lines]
    matched_starts: list[int] = []
    window = len(stripped_search)
    for idx in range(0, len(orig_lines) - window + 1):
        candidate = [orig_lines[idx + offset].rstrip("\r\n").rstrip() for offset in range(window)]
        if candidate == stripped_search:
            matched_starts.append(idx)

    if len(matched_starts) == 1:
        start = matched_starts[0]
        # 保留原片段末行换行习惯
        had_trailing_nl = orig_lines[start + window - 1].endswith("\n")
        rep_text = norm_replace + ("\n" if had_trailing_nl and not norm_replace.endswith("\n") else "")
        new_text = "".join(orig_lines[:start]) + rep_text + "".join(orig_lines[start + window :])
        return True, new_text, ""
    if len(matched_starts) > 1:
        return False, original_text, f"空白归一化后仍命中 {len(matched_starts)} 处，请增加上下文行"
    return False, original_text, "search_block 未在目标文件中找到，请核对原代码文本"


def build_unified_diff(rel_path: str, old_text: str, new_text: str) -> str:
    """根据新旧文件内容生成标准 Git 兼容的 Unified Diff 字符串。

    参数:
        rel_path: 仓库相对路径
        old_text: 修改前文本
        new_text: 修改后文本
    返回值:
        str: 标准 `git apply` 可直接应用的 Unified Diff
    """
    norm_old = old_text.replace("\r\n", "\n").splitlines(keepends=True)
    norm_new = new_text.replace("\r\n", "\n").splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            norm_old,
            norm_new,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            lineterm="\n",
        )
    )
    return "".join(diff_lines)


class AstPatchGuard:
    """补丁三重静态校验与单模块范围守卫执行器。"""

    def __init__(self, parser: PythonAstParser | None = None) -> None:
        """初始化静态守卫实例。

        参数:
            parser: 可选复用的 Tree-sitter Python 解析器
        返回值:
            None
        """
        self.parser = parser or PythonAstParser()

    def validate_and_build(
        self,
        repo_root: Path,
        target_module: str,
        edits: list[SearchReplaceEdit],
        call_graph: RepoCallGraph | None = None,
    ) -> GuardCheckResult:
        """依次执行范围守卫、唯一替换、Tree-sitter 语法校验与接口契约检查。

        参数:
            repo_root: 目标仓库根目录绝对路径
            target_module: 允许修改的单模块/单文件边界
            edits: 本轮规划的结构化修改块列表
            call_graph: 可选仓库调用图（用于校验公共函数签名变更是否破坏模块外调用方）
        返回值:
            GuardCheckResult: 完整静态校验结果与正反向补丁
        """
        if not edits:
            return GuardCheckResult(
                ok=False,
                ast_valid=False,
                scope_valid=False,
                contract_valid=False,
                error_code="INVALID_ARGUMENT",
                error_message="补丁修改列表为空，至少需要提供一个有效编辑块",
            )

        resolved_root = repo_root.resolve()
        # 1. 前置路径穿越检查 + 禁改测试文件 + 单模块范围守卫
        violated_files: list[str] = []
        forbidden_tests: list[str] = []
        for edit in edits:
            norm_path = edit.file_path.replace("\\", "/").lstrip("./")
            abs_path = (resolved_root / norm_path).resolve()
            if not abs_path.is_relative_to(resolved_root) or not abs_path.is_file():
                return GuardCheckResult(
                    ok=False,
                    ast_valid=False,
                    scope_valid=False,
                    contract_valid=False,
                    error_code="INVALID_ARGUMENT",
                    error_message=f"目标文件不存在或路径越界: {norm_path}",
                )
            if is_test_file_path(norm_path):
                forbidden_tests.append(norm_path)
            elif not is_within_target_module(norm_path, target_module):
                violated_files.append(norm_path)

        if forbidden_tests:
            return GuardCheckResult(
                ok=False,
                ast_valid=True,
                scope_valid=False,
                contract_valid=True,
                error_code="FORBIDDEN_TEST_MODIFICATION",
                error_message=f"严禁修改测试文件规避校验: {', '.join(sorted(set(forbidden_tests)))}",
            )

        if violated_files:
            return GuardCheckResult(
                ok=False,
                ast_valid=True,
                scope_valid=False,
                contract_valid=True,
                error_code="SCOPE_REJECTED",
                error_message=(
                    f"检测到跨模块越界修改（允许范围: {target_module}，"
                    f"越界文件: {', '.join(sorted(set(violated_files)))}）"
                ),
            )

        # 2. 在内存中按文件顺序应用全部 Search-Replace 块
        original_contents: dict[str, str] = {}
        updated_contents: dict[str, str] = {}
        for edit in edits:
            norm_path = edit.file_path.replace("\\", "/").lstrip("./")
            if norm_path not in original_contents:
                raw_text = (resolved_root / norm_path).read_text(encoding="utf-8", errors="replace")
                original_contents[norm_path] = raw_text
                updated_contents[norm_path] = raw_text

            ok, new_text, err_msg = apply_search_replace(
                updated_contents[norm_path],
                edit.search_block,
                edit.replace_block,
            )
            if not ok:
                return GuardCheckResult(
                    ok=False,
                    ast_valid=False,
                    scope_valid=True,
                    contract_valid=True,
                    error_code="INVALID_ARGUMENT",
                    error_message=f"文件 {norm_path} 补丁锚点匹配失败: {err_msg}",
                )
            updated_contents[norm_path] = new_text

        # 3. Tree-sitter 语法合法性校验 + 4. 接口契约检查 + 正反向 Diff 合成
        forward_diffs: list[str] = []
        reverse_diffs: list[str] = []
        modified_symbols: list[dict[str, Any]] = []

        for norm_path, new_text in updated_contents.items():
            old_text = original_contents[norm_path]
            # 3.1 检查替换后代码是否引入语法错误
            syntax_ok, syntax_errors = self.parser.check_syntax(new_text)
            if not syntax_ok:
                first = syntax_errors[0]
                return GuardCheckResult(
                    ok=False,
                    ast_valid=False,
                    scope_valid=True,
                    contract_valid=True,
                    error_code="AST_SYNTAX_ERROR",
                    error_message=(
                        f"文件 {norm_path} 第 {first['line']} 行存在语法错误: {first['snippet']}"
                    ),
                )

            # 3.2 对比补丁前后的公共符号必填参数，防止破坏模块外调用契约
            old_parsed = self.parser.parse_source(norm_path, old_text)
            new_parsed = self.parser.parse_source(norm_path, new_text)
            contract_ok, contract_err = self._check_contract_compatibility(
                rel_path=norm_path,
                target_module=target_module,
                old_symbols=old_parsed.symbols,
                new_symbols=new_parsed.symbols,
                call_graph=call_graph,
            )
            if not contract_ok:
                return GuardCheckResult(
                    ok=False,
                    ast_valid=True,
                    scope_valid=True,
                    contract_valid=False,
                    error_code="CONTRACT_BREAK_DETECTED",
                    error_message=contract_err,
                )

            # 3.3 合成正向与反向 Unified Diff，并统计改动涉及的符号与行号
            f_diff = build_unified_diff(norm_path, old_text, new_text)
            r_diff = build_unified_diff(norm_path, new_text, old_text)
            if f_diff:
                forward_diffs.append(f_diff)
                reverse_diffs.append(r_diff)

            modified_symbols.extend(
                self._summarize_modified_symbols(
                    rel_path=norm_path,
                    old_text=old_text,
                    new_text=new_text,
                    new_symbols=new_parsed.symbols,
                    call_graph=call_graph,
                )
            )

        if not forward_diffs:
            return GuardCheckResult(
                ok=False,
                ast_valid=True,
                scope_valid=True,
                contract_valid=True,
                error_code="INVALID_ARGUMENT",
                error_message="补丁未产生任何实际代码变更（新旧内容完全一致）",
            )

        return GuardCheckResult(
            ok=True,
            ast_valid=True,
            scope_valid=True,
            contract_valid=True,
            unified_diff="".join(forward_diffs),
            reverse_diff="".join(reverse_diffs),
            updated_files=updated_contents,
            modified_symbols=modified_symbols,
        )

    @staticmethod
    def _check_contract_compatibility(
        rel_path: str,
        target_module: str,
        old_symbols: list[Any],
        new_symbols: list[Any],
        call_graph: RepoCallGraph | None,
    ) -> tuple[bool, str]:
        """校验目标文件内的公共函数/方法是否删除导出或破坏必填参数契约。"""
        if call_graph is None:
            return True, ""

        old_map = {
            s.qualname: s
            for s in old_symbols
            if s.qualname != "<module>" and not s.qualname.split(".")[-1].startswith("_")
        }
        new_map = {
            s.qualname: s
            for s in new_symbols
            if s.qualname != "<module>" and not s.qualname.split(".")[-1].startswith("_")
        }

        for qualname, old_sym in old_map.items():
            sid = f"{call_graph.repo_id}:{rel_path}::{qualname}"
            external_callers = [
                c
                for c in call_graph.get_callers(sid, max_depth=1)
                if not is_within_target_module(c["file_path"], target_module)
            ]
            if not external_callers:
                continue

            # 情况 1：删除了被外部模块引用的公共符号
            if qualname not in new_map:
                caller_list = ", ".join(c["file_path"] for c in external_callers[:3])
                return (
                    False,
                    f"禁止删除公共符号 {qualname}，模块外仍存在调用方: {caller_list}",
                )

            # 情况 2：新增了无默认值的必填参数或改名/删除了原有必填参数
            new_sym = new_map[qualname]
            if old_sym.required_params != new_sym.required_params:
                caller_list = ", ".join(c["file_path"] for c in external_callers[:3])
                return (
                    False,
                    f"公共符号 {qualname} 必填参数签名发生变化"
                    f"（原: {old_sym.required_params} -> 新: {new_sym.required_params}），"
                    f"可能破坏模块外调用方（{caller_list}），请为新增参数提供默认值以保持兼容",
                )
        return True, ""

    @staticmethod
    def _summarize_modified_symbols(
        rel_path: str,
        old_text: str,
        new_text: str,
        new_symbols: list[Any],
        call_graph: RepoCallGraph | None,
    ) -> list[dict[str, Any]]:
        """通过行级 SequenceMatcher 精确识别被补丁修改覆盖的符号及其增删行数。"""
        old_lines = old_text.replace("\r\n", "\n").splitlines()
        new_lines = new_text.replace("\r\n", "\n").splitlines()
        matcher = difflib.SequenceMatcher(None, old_lines, new_lines)

        changed_new_lines: set[int] = set()
        added = 0
        deleted = 0
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            deleted += i2 - i1
            added += j2 - j1
            for ln in range(j1 + 1, max(j1 + 2, j2 + 1)):
                changed_new_lines.add(ln)

        touched: list[dict[str, Any]] = []
        repo_prefix = f"{call_graph.repo_id}:" if call_graph is not None else ""
        for sym in new_symbols:
            if sym.kind == "module":
                continue
            if any(sym.start_line <= ln <= sym.end_line for ln in changed_new_lines):
                touched.append(
                    {
                        "symbol_id": f"{repo_prefix}{rel_path}::{sym.qualname}",
                        "file_path": rel_path,
                        "qualname": sym.qualname,
                        "kind": sym.kind,
                        "change_type": "modified",
                        "lines_added": added,
                        "lines_deleted": deleted,
                    }
                )
        # 若改动仅落在模块顶层（非函数/类内），退化为记录 module 级改动
        if not touched:
            touched.append(
                {
                    "symbol_id": f"{repo_prefix}{rel_path}::<module>",
                    "file_path": rel_path,
                    "qualname": "<module>",
                    "kind": "module",
                    "change_type": "modified",
                    "lines_added": added,
                    "lines_deleted": deleted,
                }
            )
        return touched
