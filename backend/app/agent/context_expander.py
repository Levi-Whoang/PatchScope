"""前置单模块范围预检与预算感知图上下文展开模块。

提供两项核心能力：
1. 单模块范围预检（Scope Pre-Check）：在动手前识别显式跨模块重构或全仓大改需求并拒绝；
2. 双模式上下文组装（支持消融对照）：
   - `agentic_graph`（正式模式）：栈帧入口 + 符号级混合检索 + NetworkX 1-2 跳调用链展开 + 精确 Token 预算裁剪；
   - `naive_rag`（消融基线）：按固定行数切块文本检索 Top-K 片段（不借助 AST/调用图）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.understanding.call_graph import RepoCallGraph
from app.understanding.hybrid_index import SearchHit, SymbolHybridIndex, tokenize_code_text
from app.verification.ast_guard import is_within_target_module

# 跨模块/全仓重构意图触发关键词（前置快速识别明显越界需求）
CROSS_MODULE_INTENT_RE = re.compile(
    r"(全仓库重构|跨模块重构|所有模块|重构整个仓库|全局替换所有文件|"
    r"refactor\s+the\s+entire\s+repo|across\s+all\s+modules|repo-wide\s+refactor)",
    re.IGNORECASE,
)
# 从 Issue 文本中提取显式提及的 `.py` 业务文件路径
MENTIONED_PY_PATH_RE = re.compile(r"([A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)+\.py)")


@dataclass
class ScopeCheckDecision:
    """前置单模块范围预检结果。"""

    allowed: bool
    reason: str = ""
    mentioned_out_of_scope_files: list[str] = field(default_factory=list)
    split_suggestions: list[str] = field(default_factory=list)


@dataclass
class ExpandedContext:
    """预算裁剪后的上下文数据包，供定位排序器与补丁规划器消费。"""

    mode: str
    target_module: str
    entry_symbols: list[dict[str, Any]]
    rendered_context: str
    estimated_tokens: int
    search_hits: list[SearchHit] = field(default_factory=list)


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
    # （排除报错栈中纯展示性的路径，仅关注正文里明确点名的其他业务模块）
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


class ContextExpander:
    """预算感知的图引导上下文展开器（兼容 `agentic_graph` 与 `naive_rag` 双模式）。"""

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
        """正式模式：从栈帧与混合检索入口出发，沿调用图按需展开 1-2 跳上下文。

        参数:
            call_graph: 仓库依赖与调用图
            hybrid_index: 符号级 BM25+向量混合索引
            target_module: 允许修改的目标单模块路径
            query_text: Issue 与异常汇总检索词
            traceback_symbol_ids: 报错栈直接映射命中的符号 ID 列表
        返回值:
            ExpandedContext: 受预算约束的高密度代码上下文包
        """
        tb_set = set(traceback_symbol_ids)
        # 1. 先在目标模块内检索 Top-6 候选符号，再补充全局 Top-4 辅助定位
        local_hits = hybrid_index.search(
            query=query_text,
            top_k=6,
            module_prefix=target_module.rstrip("/"),
            traceback_symbols=tb_set,
        )
        global_hits = hybrid_index.search(
            query=query_text,
            top_k=4,
            module_prefix=None,
            traceback_symbols=tb_set,
        )

        # 合并入口符号（优先级：栈帧命中 > 目标模块检索 > 全局检索）
        ordered_ids: list[str] = []
        for sid in traceback_symbol_ids:
            if sid not in ordered_ids:
                ordered_ids.append(sid)
        for hit in local_hits + global_hits:
            if hit.symbol_id not in ordered_ids:
                ordered_ids.append(hit.symbol_id)

        sections: list[str] = []
        used_tokens = 0
        entry_symbols: list[dict[str, Any]] = []

        # 2. 始终优先纳入目标单模块完整或核心符号源码（避免模型因看不到原文而猜错搜索块）
        norm_target = target_module.replace("\\", "/").lstrip("./")
        target_file = call_graph.repo_root / norm_target
        if target_file.is_file():
            raw = target_file.read_text(encoding="utf-8", errors="replace")
            line_cnt = raw.count("\n") + 1
            if line_cnt <= 320:
                block = (
                    f"### [目标模块完整源码] {norm_target}\n```python\n"
                    f"{read_file_lines_numbered(call_graph.repo_root, norm_target, 1, line_cnt)}\n```"
                )
                tok = estimate_tokens(block)
                if used_tokens + tok <= int(self.max_context_tokens * 0.55):
                    sections.append(block)
                    used_tokens += tok

        # 3. 逐个展开高优入口符号源码及其 1-hop 上游调用方签名与下游被调符号签名
        for sid in ordered_ids[:6]:
            node = call_graph.get_symbol(sid)
            if node is None:
                continue
            entry_symbols.append(node)

            callers = call_graph.get_callers(sid, max_depth=1)[:5]
            callees = call_graph.get_callees(sid, max_depth=1)[:5]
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

            snippet = read_file_lines_numbered(
                call_graph.repo_root,
                str(node["file_path"]),
                int(node["start_line"]),
                int(node["end_line"]),
            )
            block = (
                f"### [候选符号] {node['file_path']}::{node['qualname']} "
                f"(L{node['start_line']}-L{node['end_line']})\n"
                f"- 签名: `{node.get('signature', '')}`\n"
                f"- 直接上游调用方:\n{caller_desc}\n"
                f"- 下游被调依赖:\n{callee_desc}\n"
                f"```python\n{snippet}\n```"
            )
            tok = estimate_tokens(block)
            if used_tokens + tok > self.max_context_tokens:
                # 超出预算时降级为只保留调用链摘要，不截断关键元数据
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

        rendered = "\n\n".join(sections)
        return ExpandedContext(
            mode="agentic_graph",
            target_module=norm_target,
            entry_symbols=entry_symbols,
            rendered_context=rendered,
            estimated_tokens=used_tokens,
            search_hits=local_hits,
        )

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
