"""前置单模块范围预检与渐进式图上下文展开模块（V2.0 通用大仓架构）。

提供两项核心能力：
1. 单模块范围预检（Scope Pre-Check）：在动手前识别显式跨模块重构或全仓大改需求并拒绝；
2. 双模式上下文组装（支持消融对照）：
   - `agentic_graph`（正式模式）：三层渐进式通用上下文工程——
     (a) 任意大文件（>320 行）自动生成恒定开销的 AST 结构骨架目录（导入摘要 + 全文件符号/行号清单），彻底消除截断盲区；
     (b) 方法级优先预算裁剪（禁止百行大类吞光 12k 预算）+ 1-2 跳调用链展开；
     (c) 定位后按需精准补拉目标候选符号完整原文及 1-hop 仓内依赖/枚举摘要（`hydrate_candidates`）；
     (d) 修复循环内遇 `search_block` 锚点失配或测试报错栈偏移时动态重聚焦拉取真实代码（`refocus_on_anchor_miss` / `refocus_on_test_traceback`）；
   - `naive_rag`（消融基线）：按固定行数切块文本检索 Top-K 片段（不借助 AST/调用图）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agent.traceback_parser import parse_traceback
from app.understanding.call_graph import RepoCallGraph
from app.understanding.hybrid_index import SearchHit, SymbolHybridIndex, tokenize_code_text
from app.verification.ast_guard import SearchReplaceEdit, is_within_target_module

# 跨模块/全仓重构意图触发关键词（前置快速识别明显越界需求）
CROSS_MODULE_INTENT_RE = re.compile(
    r"(全仓库重构|跨模块重构|所有模块|重构整个仓库|全局替换所有文件|"
    r"refactor\s+the\s+entire\s+repo|across\s+all\s+modules|repo-wide\s+refactor)",
    re.IGNORECASE,
)
# 从 Issue 文本中提取显式提及的 `.py` 业务文件路径
MENTIONED_PY_PATH_RE = re.compile(r"([A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)+\.py)")
# 单文件全量展开的默认行数上限（超出则切换为恒定开销的 AST 骨架目录 + 按需补拉）
FULL_FILE_LINE_LIMIT = 320
# 初始展开时视为“大类节点”的行数阈值（超过则只给类头与方法清单，不挤爆 Token 预算）
LARGE_CLASS_LINE_LIMIT = 100


@dataclass
class ScopeCheckDecision:
    """前置单模块范围预检结果。"""

    allowed: bool
    reason: str = ""
    mentioned_out_of_scope_files: list[str] = field(default_factory=list)
    split_suggestions: list[str] = field(default_factory=list)


@dataclass
class ExpandedContext:
    """预算裁剪后的渐进式上下文数据包，供定位排序器与补丁规划器消费。"""

    mode: str
    target_module: str
    entry_symbols: list[dict[str, Any]]
    rendered_context: str
    estimated_tokens: int
    search_hits: list[SearchHit] = field(default_factory=list)
    full_target_included: bool = False
    hydrated_symbol_ids: list[str] = field(default_factory=list)


def estimate_tokens(text: str) -> int:
    """无第三方分词器依赖的保守中英混合 Token 估算器。

    中文/非 ASCII 字符按 1 Token 计，ASCII 按 4 字符 1 Token 计。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if ord(ch) >= 128)
    ascii_cnt = len(text) - cjk
    return cjk + (ascii_cnt + 3) // 4


def precheck_single_module_scope(
    repo_root: Path,
    target_module: str,
    issue_title: str,
    issue_body: str,
) -> ScopeCheckDecision:
    """在定位修改前检查 Issue 是否违反“仅单模块/单文件修复”的硬边界。

    参数:
        repo_root: 目标仓库根目录
        target_module: 任务指定的单模块或单文件相对路径
        issue_title: Issue 标题
        issue_body: Issue 详细需求描述
    返回值:
        ScopeCheckDecision: 包含是否放行、拒绝理由与单模块拆分建议
    """
    combined = f"{issue_title}\n{issue_body}"
    norm_target = target_module.replace("\\", "/").lstrip("./").rstrip("/")

    # 1. 检测显式要求“全仓库/跨所有模块重构”的越界措辞
    if CROSS_MODULE_INTENT_RE.search(combined):
        return ScopeCheckDecision(
            allowed=False,
            reason="检测到全仓库或跨多模块重构意图，违反单模块缺陷修复范围约束",
            split_suggestions=[
                f"请先将问题收敛到单个核心模块（如 `{norm_target}`）独立提交修复任务。",
                "若确需联动其他模块，请按调用链拆分为多个向后兼容的单模块 PR 分步执行。",
            ],
        )

    # 2. 检测 Issue 中是否同时点名修改了多个位于 target_module 之外的真实源码文件
    body_without_tb = issue_body.split("Traceback (most recent call last):")[0]
    text_for_files = f"{issue_title}\n{body_without_tb}"
    resolved_root = repo_root.resolve()
    out_files: list[str] = []

    for match in MENTIONED_PY_PATH_RE.finditer(text_for_files):
        rel = match.group(1).replace("\\", "/")
        if rel.startswith(("tests/", "test/")):
            continue
        if (resolved_root / rel).is_file() and not is_within_target_module(rel, norm_target):
            if rel not in out_files:
                out_files.append(rel)

    # 当需求正文明确要求同时修改 2 个及以上模块外源码文件，或同时提及“同时修改/同步改造”+模块外文件时拦截
    multi_edit_hint = bool(
        re.search(r"(同时修改|一并修改|同步重构|一起改动|also\s+modify|update\s+both)", text_for_files, re.IGNORECASE)
    )
    if len(out_files) >= 2 or (len(out_files) >= 1 and multi_edit_hint):
        suggestions = [f"任务 A：仅聚焦 `{norm_target}` 内部修复并保持接口向后兼容"]
        for idx, extra in enumerate(out_files[:3], start=1):
            suggestions.append(f"任务 {chr(65 + idx)}：单独针对 `{extra}` 创建独立单模块任务")
        return ScopeCheckDecision(
            allowed=False,
            reason=(
                f"需求涉及目标模块 `{norm_target}` 之外的多个文件"
                f"（{', '.join(out_files)}），已按单模块约束拦截"
            ),
            mentioned_out_of_scope_files=out_files,
            split_suggestions=suggestions,
        )

    return ScopeCheckDecision(allowed=True)


def read_file_lines_numbered(repo_root: Path, rel_path: str, start_line: int, end_line: int) -> str:
    """读取目标文件指定行号区间并附带 1-based 行号前缀。"""
    abs_path = (repo_root / rel_path).resolve()
    if not abs_path.is_relative_to(repo_root.resolve()) or not abs_path.is_file():
        return ""
    lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
    s = max(1, start_line)
    e = min(len(lines), end_line)
    return "\n".join(f"{ln:4d} | {lines[ln - 1]}" for ln in range(s, e + 1))


def build_file_skeleton(call_graph: RepoCallGraph, rel_path: str, max_symbols: int = 160) -> str:
    """为任意大型 Python 源码文件生成恒定低开销的 AST 结构骨架目录。

    包含文件顶部导入/常量摘要与全部类、函数、方法的精确起止行号及签名，
    彻底消除大文件跳过整文读取带来的定位盲区。

    参数:
        call_graph: 仓库依赖与调用图
        rel_path: 相对仓库路径
        max_symbols: 骨架最多展示的符号条数（极端超大文件防撑爆）
    返回值:
        str: 结构化 Markdown 骨架区块
    """
    norm_rel = rel_path.replace("\\", "/").lstrip("./")
    abs_path = (call_graph.repo_root / norm_rel).resolve()
    if not abs_path.is_relative_to(call_graph.repo_root.resolve()) or not abs_path.is_file():
        return ""

    lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
    total_lines = len(lines)

    # 收集该文件内全部非 <module> 符号并按行号升序排列
    file_symbols: list[dict[str, Any]] = []
    for nid, attrs in call_graph.graph.nodes(data=True):
        if attrs.get("file_path") == norm_rel and attrs.get("qualname") != "<module>":
            file_symbols.append({"symbol_id": nid, **attrs})
    file_symbols.sort(key=lambda s: (int(s.get("start_line", 0)), str(s.get("qualname", ""))))

    # 提取首个顶层定义之前的 import / 顶层常量声明（最多 40 行）
    first_def_line = int(file_symbols[0]["start_line"]) if file_symbols else min(40, total_lines + 1)
    header_end = min(max(1, first_def_line - 1), 40)
    header_lines = [
        f"{ln:4d} | {lines[ln - 1]}"
        for ln in range(1, header_end + 1)
        if lines[ln - 1].strip() and not lines[ln - 1].lstrip().startswith("#")
    ][:30]

    outline_rows: list[str] = []
    for sym in file_symbols[:max_symbols]:
        qname = str(sym.get("qualname", ""))
        kind = str(sym.get("kind", "symbol"))
        s_ln = int(sym.get("start_line", 0))
        e_ln = int(sym.get("end_line", 0))
        sig = str(sym.get("signature", qname)).strip().replace("\n", " ")
        if len(sig) > 110:
            sig = sig[:107] + "..."
        doc_first = str(sym.get("docstring", "")).strip().splitlines()[0] if sym.get("docstring") else ""
        if len(doc_first) > 70:
            doc_first = doc_first[:67] + "..."
        indent = "  " if "." in qname else ""
        doc_suffix = f"  # {doc_first}" if doc_first else ""
        outline_rows.append(f"{indent}- L{s_ln}-L{e_ln} [{kind}] `{qname}`: `{sig}`{doc_suffix}")

    header_block = (
        "#### 顶部导入与模块常量摘要\n```python\n" + "\n".join(header_lines) + "\n```\n"
        if header_lines
        else ""
    )
    truncated_note = (
        f"\n- ...（其余 {len(file_symbols) - max_symbols} 个符号已省略）"
        if len(file_symbols) > max_symbols
        else ""
    )
    return (
        f"### [目标模块 AST 骨架目录] {norm_rel}（共 {total_lines} 行，{len(file_symbols)} 个符号）\n"
        f"{header_block}"
        f"#### 全文件类/函数/方法目录\n" + "\n".join(outline_rows) + truncated_note
    )


def _resolve_symbol_in_graph(
    call_graph: RepoCallGraph,
    target_module: str,
    file_path: str,
    symbol_name: str,
) -> dict[str, Any] | None:
    """通用符号解析器：按精确限定名、后缀或短名在调用图中匹配目标符号节点。"""
    clean_sym = symbol_name.strip().lstrip(".")
    if not clean_sym:
        return None
    norm_file = file_path.replace("\\", "/").lstrip("./")
    norm_target = target_module.replace("\\", "/").lstrip("./").rstrip("/")

    # 1. 精确 symbol_id 命中
    if norm_file:
        exact_id = f"{call_graph.repo_id}:{norm_file}::{clean_sym}"
        node = call_graph.get_symbol(exact_id)
        if node is not None:
            return node

    # 2. 在目标模块或指定文件内做限定名后缀 / 短名匹配（优先方法与函数）
    best_match: dict[str, Any] | None = None
    best_score = -1
    short_target = clean_sym.split(".")[-1]

    for nid, attrs in call_graph.graph.nodes(data=True):
        if attrs.get("qualname") == "<module>":
            continue
        f_rel = str(attrs.get("file_path", ""))
        if not (f_rel == norm_file or is_within_target_module(f_rel, norm_target)):
            continue
        qname = str(attrs.get("qualname", ""))
        score = -1
        if qname == clean_sym:
            score = 100
        elif qname.endswith(f".{clean_sym}"):
            score = 90
        elif qname.split(".")[-1] == short_target:
            score = 70
        elif short_target.lower() == qname.split(".")[-1].lower():
            score = 50
        if score < 0:
            continue
        # 同分时优先选择细粒度函数/方法而非整个大类
        if attrs.get("kind") in ("function", "method", "route"):
            score += 5
        if score > best_score:
            best_score = score
            best_match = {"symbol_id": nid, **attrs}
    return best_match


def _format_symbol_snippet_block(
    call_graph: RepoCallGraph,
    node: dict[str, Any],
    heading_tag: str = "候选符号",
    line_padding: int = 0,
    max_body_lines: int = 160,
    collapse_large_class: bool = False,
) -> str:
    """格式化单个符号的源码上下文区块（支持大类自动折叠为骨架，防止挤爆预算）。"""
    rel_path = str(node["file_path"])
    qname = str(node["qualname"])
    kind = str(node.get("kind", "symbol"))
    s_ln = int(node.get("start_line", 1))
    e_ln = int(node.get("end_line", s_ln))
    span = e_ln - s_ln + 1

    callers = call_graph.get_callers(str(node["symbol_id"]), max_depth=1)[:5]
    callees = call_graph.get_callees(str(node["symbol_id"]), max_depth=1)[:5]
    caller_desc = (
        "\n".join(
            f"  - 调用方 `{c['file_path']}:{c['call_line']}` -> `{c['qualname']}` ({c['edge_type']})"
            for c in callers
        )
        or "  - 无直接上游调用方"
    )
    callee_desc = (
        "\n".join(
            f"  - 被调方 `{c['file_path']}` -> `{c['qualname']}`: `{c['signature']}`"
            for c in callees
        )
        or "  - 无仓内下游依赖"
    )

    if collapse_large_class and kind == "class" and span > LARGE_CLASS_LINE_LIMIT:
        # 大类节点只展示类头前 25 行 + 子方法签名目录，避免单个大类吃光全仓 Token 预算
        head_snippet = read_file_lines_numbered(call_graph.repo_root, rel_path, s_ln, min(e_ln, s_ln + 24))
        child_methods: list[str] = []
        prefix = f"{qname}."
        for _nid, attrs in call_graph.graph.nodes(data=True):
            if attrs.get("file_path") == rel_path and str(attrs.get("qualname", "")).startswith(prefix):
                child_methods.append(
                    f"  - L{attrs.get('start_line')}-L{attrs.get('end_line')} `{attrs.get('qualname')}`: `{attrs.get('signature', '')}`"
                )
        child_methods.sort()
        methods_text = "\n".join(child_methods[:25]) or "  - （无显式方法定义）"
        return (
            f"### [大类结构摘要] {rel_path}::{qname} (L{s_ln}-L{e_ln}，共 {span} 行，已折叠防截断)\n"
            f"- 签名: `{node.get('signature', '')}`\n"
            f"- 直接上游调用方:\n{caller_desc}\n"
            f"- 类内方法列表:\n{methods_text}\n"
            f"```python\n{head_snippet}\n```"
        )

    read_start = max(1, s_ln - line_padding)
    read_end = min(e_ln + line_padding, read_start + max_body_lines - 1)
    snippet = read_file_lines_numbered(call_graph.repo_root, rel_path, read_start, read_end)
    trunc_hint = f"（已展示前 {max_body_lines} 行）" if (e_ln - read_start + 1) > max_body_lines else ""
    return (
        f"### [{heading_tag}] {rel_path}::{qname} (L{s_ln}-L{e_ln}){trunc_hint}\n"
        f"- 签名: `{node.get('signature', '')}`\n"
        f"- 直接上游调用方:\n{caller_desc}\n"
        f"- 下游被调依赖:\n{callee_desc}\n"
        f"```python\n{snippet}\n```"
    )


def _find_best_window_by_text(
    repo_root: Path,
    rel_path: str,
    search_block: str,
    window_radius: int = 22,
) -> tuple[int, int, str]:
    """当 search_block 未在文件命中时，按词元重叠滑窗查找目标文件中最相似的真实源码片段。"""
    abs_path = (repo_root / rel_path).resolve()
    if not abs_path.is_relative_to(repo_root.resolve()) or not abs_path.is_file():
        return 0, 0, ""
    lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines:
        return 0, 0, ""

    query_tokens = set(tokenize_code_text(search_block))
    if not query_tokens:
        return 0, 0, ""

    best_center = 1
    best_score = 0.0
    block_span = max(3, min(15, len(search_block.splitlines())))
    for idx in range(0, len(lines), 2):
        seg = "\n".join(lines[idx : idx + block_span])
        seg_tokens = set(tokenize_code_text(seg))
        overlap = len(query_tokens & seg_tokens)
        if overlap > best_score:
            best_score = float(overlap)
            best_center = idx + 1 + block_span // 2

    if best_score < 2:
        return 0, 0, ""
    start_ln = max(1, best_center - window_radius)
    end_ln = min(len(lines), best_center + window_radius)
    return start_ln, end_ln, read_file_lines_numbered(repo_root, rel_path, start_ln, end_ln)


class ContextExpander:
    """预算感知的三层渐进式图上下文展开器（兼容 `agentic_graph` 与 `naive_rag` 双模式）。"""

    def __init__(self, max_context_tokens: int = 12000) -> None:
        """初始化上下文展开器。

        参数:
            max_context_tokens: 单次拼装给大模型的最大 Token 预算
        返回值:
            None
        """
        self.max_context_tokens = max_context_tokens

    def expand_agentic_graph(
        self,
        call_graph: RepoCallGraph,
        hybrid_index: SymbolHybridIndex,
        target_module: str,
        query_text: str,
        traceback_symbol_ids: list[str],
    ) -> ExpandedContext:
        """正式模式（阶段一粗读）：大文件 AST 骨架 + 方法优先检索 + 1-2 跳调用链展开。

        参数:
            call_graph: 仓库依赖与调用图
            hybrid_index: 符号级 BM25+向量混合索引
            target_module: 允许修改的目标单模块路径
            query_text: Issue 与异常汇总检索词
            traceback_symbol_ids: 报错栈直接映射命中的符号 ID 列表
        返回值:
            ExpandedContext: 受预算约束的高密度渐进式代码上下文包
        """
        tb_set = set(traceback_symbol_ids)
        # 1. 先在目标模块内检索 Top-8 候选符号，再补充全局 Top-4 辅助定位
        local_hits = hybrid_index.search(
            query=query_text,
            top_k=8,
            module_prefix=target_module.rstrip("/"),
            traceback_symbols=tb_set,
        )
        global_hits = hybrid_index.search(
            query=query_text,
            top_k=4,
            module_prefix=None,
            traceback_symbols=tb_set,
        )

        # 2. 合并入口符号并实施「方法级优先」排序：栈帧命中 > 目标模块方法/函数 > 目标模块类 > 全局命中
        ordered_ids: list[str] = []
        for sid in traceback_symbol_ids:
            if sid not in ordered_ids:
                ordered_ids.append(sid)

        fine_local = [h.symbol_id for h in local_hits if h.kind in ("function", "method", "route")]
        coarse_local = [h.symbol_id for h in local_hits if h.kind not in ("function", "method", "route")]
        for sid in fine_local + coarse_local + [h.symbol_id for h in global_hits]:
            if sid not in ordered_ids:
                ordered_ids.append(sid)

        sections: list[str] = []
        used_tokens = 0
        entry_symbols: list[dict[str, Any]] = []
        hydrated_ids: list[str] = []
        full_target_included = False

        # 3. 目标模块全览：小文件（<=320 行）给全文；大文件（>320 行）注入恒定开销 AST 骨架目录
        norm_target = target_module.replace("\\", "/").lstrip("./").rstrip("/")
        target_path = call_graph.repo_root / norm_target
        if target_path.is_file():
            raw = target_path.read_text(encoding="utf-8", errors="replace")
            line_cnt = raw.count("\n") + 1
            if line_cnt <= FULL_FILE_LINE_LIMIT:
                block = (
                    f"### [目标模块完整源码] {norm_target}\n```python\n"
                    f"{read_file_lines_numbered(call_graph.repo_root, norm_target, 1, line_cnt)}\n```"
                )
                tok = estimate_tokens(block)
                if used_tokens + tok <= int(self.max_context_tokens * 0.55):
                    sections.append(block)
                    used_tokens += tok
                    full_target_included = True
            else:
                skeleton = build_file_skeleton(call_graph, norm_target)
                if skeleton:
                    s_tok = estimate_tokens(skeleton)
                    if used_tokens + s_tok <= int(self.max_context_tokens * 0.35):
                        sections.append(skeleton)
                        used_tokens += s_tok
        elif target_path.is_dir():
            # 目标为子包目录时，为其中的大文件（>320 行）生成紧凑骨架，避免盲区
            for py_file in sorted(target_path.rglob("*.py"))[:6]:
                rel = py_file.relative_to(call_graph.repo_root).as_posix()
                line_cnt = py_file.read_text(encoding="utf-8", errors="replace").count("\n") + 1
                if line_cnt > FULL_FILE_LINE_LIMIT:
                    skeleton = build_file_skeleton(call_graph, rel, max_symbols=80)
                    s_tok = estimate_tokens(skeleton)
                    if skeleton and used_tokens + s_tok <= int(self.max_context_tokens * 0.35):
                        sections.append(skeleton)
                        used_tokens += s_tok

        # 4. 逐个展开高优入口符号源码及其 1-hop 上游/下游签名（大类自动折叠，防止吞光预算）
        for sid in ordered_ids[:8]:
            node = call_graph.get_symbol(sid)
            if node is None:
                continue
            entry_symbols.append(node)

            block = _format_symbol_snippet_block(
                call_graph=call_graph,
                node=node,
                heading_tag="候选符号",
                line_padding=0,
                max_body_lines=140,
                collapse_large_class=True,
            )
            tok = estimate_tokens(block)
            if used_tokens + tok > self.max_context_tokens:
                callers = call_graph.get_callers(sid, max_depth=1)[:4]
                caller_desc = (
                    "\n".join(
                        f"  - 调用方 `{c['file_path']}:{c['call_line']}` -> `{c['qualname']}` ({c['edge_type']})"
                        for c in callers
                    )
                    or "  - 无直接上游调用方"
                )
                brief = (
                    f"### [候选符号摘要] {node['file_path']}::{node['qualname']} "
                    f"(L{node['start_line']}-L{node['end_line']})\n"
                    f"- 签名: `{node.get('signature', '')}`\n"
                    f"- 直接上游调用方:\n{caller_desc}"
                )
                b_tok = estimate_tokens(brief)
                if used_tokens + b_tok <= self.max_context_tokens:
                    sections.append(brief)
                    used_tokens += b_tok
                continue
            sections.append(block)
            used_tokens += tok
            # 只有未折叠的完整符号才标记为已补拉
            span = int(node.get("end_line", 0)) - int(node.get("start_line", 0)) + 1
            if not (node.get("kind") == "class" and span > LARGE_CLASS_LINE_LIMIT):
                hydrated_ids.append(sid)

        rendered = "\n\n".join(sections)
        return ExpandedContext(
            mode="agentic_graph",
            target_module=norm_target,
            entry_symbols=entry_symbols,
            rendered_context=rendered,
            estimated_tokens=used_tokens,
            search_hits=local_hits,
            full_target_included=full_target_included,
            hydrated_symbol_ids=hydrated_ids,
        )

    def hydrate_candidates(
        self,
        expanded: ExpandedContext,
        call_graph: RepoCallGraph,
        candidates: list[dict[str, Any]],
        target_module: str,
        extra_budget_tokens: int = 4500,
    ) -> tuple[ExpandedContext, list[str]]:
        """正式模式（阶段二精读）：在定位完成后，强制按需补拉 Top-3 候选符号的完整真实源码及关键被调定义。

        参数:
            expanded: 阶段一构造的粗读上下文
            call_graph: 仓库调用图
            candidates: FaultLocalizer 输出的 Top-3 候选故障点
            target_module: 目标单模块路径
            extra_budget_tokens: 专用于精准补拉目标正文的保留预算上限
        返回值:
            tuple[ExpandedContext, list[str]]: 更新后的上下文包与本次新补拉的符号限定名列表
        """
        if expanded.mode != "agentic_graph" or not candidates:
            return expanded, []

        added_blocks: list[str] = []
        added_names: list[str] = []
        hydrated = list(expanded.hydrated_symbol_ids)
        hydrated_set = set(hydrated)
        added_tokens = 0

        for cand in candidates[:3]:
            c_file = str(cand.get("file_path", "")).replace("\\", "/")
            c_sym = str(cand.get("symbol", "")).strip()
            node = _resolve_symbol_in_graph(call_graph, target_module, c_file, c_sym)
            if node is None:
                continue
            sid = str(node["symbol_id"])

            # 若目标完整源码尚未包含且该候选符号尚未拉取过完整正文，强制按精确行号补拉
            if not expanded.full_target_included and sid not in hydrated_set:
                block = _format_symbol_snippet_block(
                    call_graph=call_graph,
                    node=node,
                    heading_tag="定位候选精准源码",
                    line_padding=8,
                    max_body_lines=160,
                    collapse_large_class=False,
                )
                tok = estimate_tokens(block)
                if added_tokens + tok <= extra_budget_tokens:
                    added_blocks.append(block)
                    added_tokens += tok
                    hydrated.append(sid)
                    hydrated_set.add(sid)
                    added_names.append(f"{node['file_path']}::{node['qualname']}")

            # 同时对 1-hop 跨文件被调的小型类/常量/枚举/辅助函数（<=60 行）按需补拉定义摘要，消除跨文件常量盲区
            callees = call_graph.get_callees(sid, max_depth=1)[:4]
            for callee in callees:
                c_sid = str(callee.get("symbol_id", ""))
                if not c_sid or c_sid in hydrated_set:
                    continue
                c_node = call_graph.get_symbol(c_sid)
                if c_node is None or c_node.get("file_path") == node["file_path"]:
                    continue
                c_span = int(c_node.get("end_line", 0)) - int(c_node.get("start_line", 0)) + 1
                if c_span <= 60:
                    c_snip = read_file_lines_numbered(
                        call_graph.repo_root,
                        str(c_node["file_path"]),
                        int(c_node["start_line"]),
                        int(c_node["end_line"]),
                    )
                    c_block = (
                        f"### [关联依赖符号定义] {c_node['file_path']}::{c_node['qualname']} "
                        f"(L{c_node['start_line']}-L{c_node['end_line']})\n"
                        f"```python\n{c_snip}\n```"
                    )
                    c_tok = estimate_tokens(c_block)
                    if added_tokens + c_tok <= extra_budget_tokens:
                        added_blocks.append(c_block)
                        added_tokens += c_tok
                        hydrated.append(c_sid)
                        hydrated_set.add(c_sid)
                        added_names.append(f"{c_node['file_path']}::{c_node['qualname']}")

        if not added_blocks:
            return expanded, []

        merged_text = expanded.rendered_context + "\n\n" + "\n\n".join(added_blocks)
        return (
            ExpandedContext(
                mode=expanded.mode,
                target_module=expanded.target_module,
                entry_symbols=expanded.entry_symbols,
                rendered_context=merged_text,
                estimated_tokens=expanded.estimated_tokens + added_tokens,
                search_hits=expanded.search_hits,
                full_target_included=expanded.full_target_included,
                hydrated_symbol_ids=hydrated,
            ),
            added_names,
        )

    def refocus_on_anchor_miss(
        self,
        expanded: ExpandedContext,
        call_graph: RepoCallGraph,
        target_module: str,
        failed_edits: list[SearchReplaceEdit],
        extra_budget_tokens: int = 3000,
    ) -> tuple[ExpandedContext, str]:
        """修复循环动态自聚焦 A：当 search_block 未命中时，主动拉取对应符号或最相似滑窗的真实源码。

        参数:
            expanded: 当前上下文包
            call_graph: 仓库调用图
            target_module: 允许修改的目标单模块
            failed_edits: 本轮失配的编辑列表
            extra_budget_tokens: 本次动态补拉预算
        返回值:
            tuple[ExpandedContext, str]: 更新后的上下文与可附加至下一轮反馈的简明说明
        """
        if expanded.mode != "agentic_graph" or not failed_edits:
            return expanded, ""

        added_blocks: list[str] = []
        notes: list[str] = []
        hydrated = list(expanded.hydrated_symbol_ids)
        hydrated_set = set(hydrated)
        added_tokens = 0

        for edit in failed_edits[:2]:
            rel_file = edit.file_path.replace("\\", "/").lstrip("./")
            if not is_within_target_module(rel_file, target_module):
                continue

            # 策略 1：优先按 target_symbol 在调用图中查出精确源码区间，强制重拉至上下文末尾便于逐字复制
            node = _resolve_symbol_in_graph(call_graph, target_module, rel_file, edit.target_symbol)
            if node is not None:
                block = _format_symbol_snippet_block(
                    call_graph=call_graph,
                    node=node,
                    heading_tag="锚点失配动态补拉真实源码",
                    line_padding=12,
                    max_body_lines=160,
                    collapse_large_class=False,
                )
                tok = estimate_tokens(block)
                if added_tokens + tok <= extra_budget_tokens:
                    added_blocks.append(block)
                    added_tokens += tok
                    if str(node["symbol_id"]) not in hydrated_set:
                        hydrated.append(str(node["symbol_id"]))
                        hydrated_set.add(str(node["symbol_id"]))
                    notes.append(
                        f"已从 `{rel_file}` 动态拉取 `{node['qualname']}` (L{node['start_line']}-L{node['end_line']}) 真实原文"
                    )
                    continue

            # 策略 2：若符号未匹配或已拉取但模型仍抄错，用 search_block 词元滑窗定位文件内最接近的真实行段
            s_ln, e_ln, win_snip = _find_best_window_by_text(
                call_graph.repo_root, rel_file, edit.search_block, window_radius=22
            )
            if win_snip:
                w_block = (
                    f"### [锚点失配滑窗真实源码] {rel_file} (L{s_ln}-L{e_ln}，请严格逐字符摘抄此处原文)\n"
                    f"```python\n{win_snip}\n```"
                )
                w_tok = estimate_tokens(w_block)
                if added_tokens + w_tok <= extra_budget_tokens:
                    added_blocks.append(w_block)
                    added_tokens += w_tok
                    notes.append(f"已从 `{rel_file}` 滑窗提取最相似真实代码片段 (L{s_ln}-L{e_ln})")

        if not added_blocks:
            return expanded, ""

        merged_text = expanded.rendered_context + "\n\n" + "\n\n".join(added_blocks)
        updated = ExpandedContext(
            mode=expanded.mode,
            target_module=expanded.target_module,
            entry_symbols=expanded.entry_symbols,
            rendered_context=merged_text,
            estimated_tokens=expanded.estimated_tokens + added_tokens,
            search_hits=expanded.search_hits,
            full_target_included=expanded.full_target_included,
            hydrated_symbol_ids=hydrated,
        )
        return updated, "；".join(notes)

    def refocus_on_test_traceback(
        self,
        expanded: ExpandedContext,
        call_graph: RepoCallGraph,
        target_module: str,
        pytest_output: str,
        extra_budget_tokens: int = 3000,
    ) -> tuple[ExpandedContext, str]:
        """修复循环动态自聚焦 B：当局部测试报错栈指向目标模块内未展开符号时，自动补拉其真实源码。

        参数:
            expanded: 当前上下文包
            call_graph: 仓库调用图
            target_module: 允许修改的目标单模块
            pytest_output: 隔离回归测试的失败输出摘录
            extra_budget_tokens: 本次动态补拉预算
        返回值:
            tuple[ExpandedContext, str]: 更新后的上下文与动态聚焦摘要
        """
        if expanded.mode != "agentic_graph" or expanded.full_target_included or not pytest_output:
            return expanded, ""

        parsed = parse_traceback(pytest_output, call_graph.repo_root)
        if not parsed.frames:
            return expanded, ""

        added_blocks: list[str] = []
        notes: list[str] = []
        hydrated = list(expanded.hydrated_symbol_ids)
        hydrated_set = set(hydrated)
        added_tokens = 0

        for frame in parsed.frames:
            if not is_within_target_module(frame.file_path, target_module):
                continue
            node = call_graph.find_symbol_at_line(frame.file_path, frame.line)
            if node is None:
                continue
            sid = str(node["symbol_id"])
            if sid in hydrated_set:
                continue
            block = _format_symbol_snippet_block(
                call_graph=call_graph,
                node=node,
                heading_tag="测试报错栈动态聚焦源码",
                line_padding=8,
                max_body_lines=160,
                collapse_large_class=False,
            )
            tok = estimate_tokens(block)
            if added_tokens + tok <= extra_budget_tokens:
                added_blocks.append(block)
                added_tokens += tok
                hydrated.append(sid)
                hydrated_set.add(sid)
                notes.append(f"`{node['file_path']}::{node['qualname']}` (L{node['start_line']}-L{node['end_line']})")

        if not added_blocks:
            return expanded, ""

        merged_text = expanded.rendered_context + "\n\n" + "\n\n".join(added_blocks)
        updated = ExpandedContext(
            mode=expanded.mode,
            target_module=expanded.target_module,
            entry_symbols=expanded.entry_symbols,
            rendered_context=merged_text,
            estimated_tokens=expanded.estimated_tokens + added_tokens,
            search_hits=expanded.search_hits,
            full_target_included=expanded.full_target_included,
            hydrated_symbol_ids=hydrated,
        )
        return updated, "已根据失败测试堆栈自动聚焦补拉：" + "、".join(notes)

    def expand_naive_rag(
        self,
        repo_root: Path,
        target_module: str,
        query_text: str,
        chunk_lines: int = 40,
        top_k: int = 5,
    ) -> ExpandedContext:
        """消融基线模式：按固定行数切块做词频检索，不使用 AST/LSP/调用图。

        参数:
            repo_root: 仓库根目录
            target_module: 目标模块路径
            query_text: 查询文本
            chunk_lines: 固定切块行数，默认 40 行
            top_k: 召回片段数
        返回值:
            ExpandedContext: 朴素文本分块上下文包
        """
        q_tokens = set(tokenize_code_text(query_text))
        chunks: list[tuple[float, str, int, int, str]] = []
        resolved_root = repo_root.resolve()

        for py_file in sorted(resolved_root.rglob("*.py")):
            rel = py_file.relative_to(resolved_root).as_posix()
            if any(seg in rel.split("/") for seg in (".venv", ".git", "tests", "docs", "examples")):
                continue
            lines = py_file.read_text(encoding="utf-8", errors="replace").splitlines()
            for start in range(0, len(lines), chunk_lines):
                part = "\n".join(lines[start : start + chunk_lines])
                c_tokens = set(tokenize_code_text(part))
                overlap = len(q_tokens & c_tokens)
                if overlap > 0:
                    score = overlap / (len(q_tokens) + 1.0)
                    chunks.append((score, rel, start + 1, min(len(lines), start + chunk_lines), part))

        chunks.sort(key=lambda item: item[0], reverse=True)
        selected = chunks[:top_k]
        sections: list[str] = []
        used_tokens = 0
        for score, rel, s_ln, e_ln, part in selected:
            block = f"### [文本分块] {rel} (L{s_ln}-L{e_ln}, score={score:.3f})\n```python\n{part}\n```"
            tok = estimate_tokens(block)
            if used_tokens + tok <= self.max_context_tokens:
                sections.append(block)
                used_tokens += tok

        return ExpandedContext(
            mode="naive_rag",
            target_module=target_module,
            entry_symbols=[],
            rendered_context="\n\n".join(sections),
            estimated_tokens=used_tokens,
        )
