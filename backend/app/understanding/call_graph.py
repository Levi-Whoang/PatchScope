"""基于 NetworkX 的仓库依赖与调用图构建及查询引擎。

负责：
1. 扫描真实 Git 仓库的 Python 源文件（自动排除 `.venv`、`docs` 等无关目录）；
2. 结合文件 SHA-256 哈希实现增量解析，构建 `IMPORTS / DEFINES / CALLS / FASTAPI_DEPENDS / REFERENCES` 五类有向边；
3. 提供 1-hop / 2-hop 上游调用方（Callers）、下游被调方（Callees）与前端子图导出能力；
4. 与 SQLite 持久化层同步读写，并支持按需叠入 LSP 验证边提升引用定位精度。
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import networkx as nx

from app.storage.repository import PatchScopeRepository
from app.understanding.ast_parser import (
    ParsedFileResult,
    ParsedImport,
    PythonAstParser,
    path_to_module_name,
)
from app.understanding.lsp_client import LspLocation, StdioLspClient

# 扫描仓库源码时默认忽略的虚拟环境、构建缓存与文档示例目录
DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        "dist",
        "build",
        ".idea",
        ".vscode",
        "docs",
        "docs_src",
        "examples",
    }
)


@dataclass
class IndexSummary:
    """一次仓库地图索引构建的汇总统计。"""

    repo_id: str
    head_commit: str
    total_files: int
    parsed_files: int
    skipped_files: int
    symbol_count: int
    edge_count: int


def make_symbol_id(repo_id: str, rel_path: str, qualname: str) -> str:
    """构造全局确定性的符号主键字符串。

    参数:
        repo_id: 仓库 ID
        rel_path: 相对文件路径（正斜杠）
        qualname: 符号限定名
    返回值:
        str: `{repo_id}:{rel_path}::{qualname}`
    """
    return f"{repo_id}:{rel_path}::{qualname}"


def get_git_head_commit(repo_root: Path) -> str:
    """读取目标 Git 仓库当前 HEAD Commit SHA。

    参数:
        repo_root: 仓库根目录
    返回值:
        str: 40 位十六进制 Commit SHA（非 Git 仓库时返回 `unknown`）
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return "unknown"


class RepoCallGraph:
    """内存态 NetworkX 仓库依赖与调用图查询对象。

    属性:
        repo_id: 仓库 ID
        repo_root: 仓库本地根路径
        graph: NetworkX MultiDiGraph（允许同一对符号间存在多行或多种类型的边）
    """

    def __init__(self, repo_id: str, repo_root: Path) -> None:
        """初始化空的仓库有向多重图。

        参数:
            repo_id: 仓库 ID
            repo_root: 仓库根目录绝对路径
        返回值:
            None
        """
        self.repo_id = repo_id
        self.repo_root = repo_root.resolve()
        self.graph: nx.MultiDiGraph = nx.MultiDiGraph()

    def get_symbol(self, symbol_id: str) -> dict[str, Any] | None:
        """读取单个符号节点的全部属性字典。

        参数:
            symbol_id: 符号主键
        返回值:
            dict[str, Any] | None: 存在返回属性副本，否则返回 None
        """
        if symbol_id not in self.graph:
            return None
        data = dict(self.graph.nodes[symbol_id])
        data["symbol_id"] = symbol_id
        return data

    def find_symbol_at_line(self, rel_path: str, line: int) -> dict[str, Any] | None:
        """根据文件路径与行号查找包含该行的最内层精确符号（用于 Traceback 与 LSP 映射）。

        参数:
            rel_path: 仓库相对路径
            line: 目标行号（1-based）
        返回值:
            dict[str, Any] | None: 跨度最小（最精确）的符号节点属性字典
        """
        normalized = rel_path.replace("\\", "/")
        best: dict[str, Any] | None = None
        best_span = 10**9

        for node_id, attrs in self.graph.nodes(data=True):
            if attrs.get("file_path") != normalized:
                continue
            start_line = int(attrs.get("start_line", 0))
            end_line = int(attrs.get("end_line", 0))
            if start_line <= line <= end_line:
                span = end_line - start_line
                # 优先选择范围更窄的函数/方法节点而非整个模块节点
                is_better = span < best_span or (
                    span == best_span and attrs.get("kind") != "module"
                )
                if is_better:
                    best_span = span
                    best = dict(attrs)
                    best["symbol_id"] = node_id
        return best

    def get_callers(
        self,
        symbol_id: str,
        max_depth: int = 2,
        edge_types: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """沿有向图反向广度优先搜索（BFS）查询上游直接/间接调用方。

        参数:
            symbol_id: 目标被调符号 ID
            max_depth: 反向追踪最大跳数（1 表示直接调用方，2 表示间接上游入口）
            edge_types: 过滤边类型集合，默认包含 CALLS / REFERENCES / FASTAPI_DEPENDS
        返回值:
            list[dict[str, Any]]: 上游调用方列表，含跳数、文件路径、行号与边来源
        """
        if symbol_id not in self.graph:
            return []
        allowed_types = edge_types or {"CALLS", "REFERENCES", "FASTAPI_DEPENDS"}
        visited: set[str] = {symbol_id}
        frontier: list[tuple[str, int]] = [(symbol_id, 0)]
        results: list[dict[str, Any]] = []

        while frontier:
            current_id, depth = frontier.pop(0)
            if depth >= max_depth:
                continue
            # 遍历所有指向 current_id 的入边
            for src_id, _, edge_data in self.graph.in_edges(current_id, data=True):
                e_type = edge_data.get("edge_type", "")
                if e_type not in allowed_types:
                    continue
                if src_id in visited:
                    continue
                visited.add(src_id)
                node_attrs = self.graph.nodes.get(src_id, {})
                results.append(
                    {
                        "symbol_id": src_id,
                        "qualname": node_attrs.get("qualname", src_id),
                        "file_path": node_attrs.get("file_path", ""),
                        "kind": node_attrs.get("kind", "unknown"),
                        "depth": depth + 1,
                        "call_line": edge_data.get("call_line", 0),
                        "edge_type": e_type,
                        "edge_source": edge_data.get("edge_source", "tree_sitter"),
                        "decorators": node_attrs.get("decorators", []),
                    }
                )
                frontier.append((src_id, depth + 1))

        # 按跳数升序、文件路径升序稳定排序，便于确定性输出与评测
        results.sort(key=lambda item: (item["depth"], item["file_path"], item["call_line"]))
        return results

    def get_callees(
        self,
        symbol_id: str,
        max_depth: int = 1,
        edge_types: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """沿有向图正向 BFS 查询目标符号依赖的下游被调符号。

        参数:
            symbol_id: 起始符号 ID
            max_depth: 正向追踪跳数，默认 1 跳
            edge_types: 允许追踪的边类型集合
        返回值:
            list[dict[str, Any]]: 下游被调符号列表
        """
        if symbol_id not in self.graph:
            return []
        allowed_types = edge_types or {"CALLS", "FASTAPI_DEPENDS", "REFERENCES"}
        visited: set[str] = {symbol_id}
        frontier: list[tuple[str, int]] = [(symbol_id, 0)]
        results: list[dict[str, Any]] = []

        while frontier:
            current_id, depth = frontier.pop(0)
            if depth >= max_depth:
                continue
            for _, dst_id, edge_data in self.graph.out_edges(current_id, data=True):
                e_type = edge_data.get("edge_type", "")
                if e_type not in allowed_types or dst_id in visited:
                    continue
                visited.add(dst_id)
                node_attrs = self.graph.nodes.get(dst_id, {})
                results.append(
                    {
                        "symbol_id": dst_id,
                        "qualname": node_attrs.get("qualname", dst_id),
                        "file_path": node_attrs.get("file_path", ""),
                        "kind": node_attrs.get("kind", "unknown"),
                        "signature": node_attrs.get("signature", ""),
                        "depth": depth + 1,
                        "call_line": edge_data.get("call_line", 0),
                        "edge_type": e_type,
                    }
                )
                frontier.append((dst_id, depth + 1))
        return results

    def export_subgraph(
        self,
        center_symbol_id: str | None = None,
        module_prefix: str | None = None,
        max_nodes: int = 120,
    ) -> dict[str, Any]:
        """导出供 React 前端 Cytoscape / React Flow 渲染的子图 JSON。

        参数:
            center_symbol_id: 可选中心符号 ID，优先导出其 2 跳上下游邻域
            module_prefix: 可选模块路径前缀过滤
            max_nodes: 防止前端卡顿的最大节点数上限
        返回值:
            dict[str, Any]: 包含 `nodes` 与 `edges` 的结构化字典
        """
        selected_nodes: set[str] = set()
        if center_symbol_id and center_symbol_id in self.graph:
            selected_nodes.add(center_symbol_id)
            for item in self.get_callers(center_symbol_id, max_depth=2):
                selected_nodes.add(item["symbol_id"])
            for item in self.get_callees(center_symbol_id, max_depth=1):
                selected_nodes.add(item["symbol_id"])
        else:
            for node_id, attrs in self.graph.nodes(data=True):
                if attrs.get("kind") == "module":
                    continue
                if module_prefix and not str(attrs.get("file_path", "")).startswith(module_prefix):
                    continue
                selected_nodes.add(node_id)
                if len(selected_nodes) >= max_nodes:
                    break

        nodes_payload = []
        for node_id in sorted(selected_nodes):
            attrs = self.graph.nodes[node_id]
            nodes_payload.append(
                {
                    "id": node_id,
                    "label": attrs.get("qualname", node_id),
                    "file_path": attrs.get("file_path", ""),
                    "kind": attrs.get("kind", ""),
                    "start_line": attrs.get("start_line", 0),
                    "is_center": node_id == center_symbol_id,
                }
            )

        edges_payload = []
        for src_id, dst_id, edge_data in self.graph.edges(data=True):
            if src_id in selected_nodes and dst_id in selected_nodes:
                edges_payload.append(
                    {
                        "source": src_id,
                        "target": dst_id,
                        "edge_type": edge_data.get("edge_type", ""),
                        "call_line": edge_data.get("call_line", 0),
                        "edge_source": edge_data.get("edge_source", ""),
                    }
                )
        return {"nodes": nodes_payload, "edges": edges_payload}


class RepoIndexer:
    """仓库静态索引与增量图谱构建器。

    负责协调 `PythonAstParser`、`PatchScopeRepository` 和可选 `StdioLspClient`，
    完成文件扫描、符号表解析、跨文件调用边连接与 SQLite 持久化。
    """

    def __init__(
        self,
        repository: PatchScopeRepository,
        parser: PythonAstParser | None = None,
    ) -> None:
        """初始化仓库索引器。

        参数:
            repository: SQLite 数据仓储实例
            parser: 可选复用的 Tree-sitter 解析器
        返回值:
            None
        """
        self.repository = repository
        self.parser = parser or PythonAstParser()

    def build_index(
        self,
        repo_id: str,
        full_rebuild: bool = False,
        ignore_dirs: frozenset[str] = DEFAULT_IGNORE_DIRS,
        include_tests: bool = False,
    ) -> tuple[IndexSummary, RepoCallGraph]:
        """对已注册仓库执行全量或增量索引并持久化至 SQLite。

        参数:
            repo_id: 目标仓库 ID
            full_rebuild: 是否强制全量重解析，忽略 SHA-256 缓存
            ignore_dirs: 忽略扫描的目录名集合
            include_tests: 是否把 `tests/` 目录纳入主业务符号图（默认 False 以防测试噪音污染业务影响面）
        返回值:
            tuple[IndexSummary, RepoCallGraph]: 索引统计摘要与构建完成的内存图对象
        """
        repo = self.repository.get_repository(repo_id)
        repo_root = Path(repo.local_path).resolve()
        head_commit = get_git_head_commit(repo_root)

        self.repository.update_repository_index_meta(
            repo_id=repo_id,
            head_commit=head_commit,
            index_status="indexing",
            symbol_count=repo.symbol_count,
            edge_count=repo.edge_count,
        )

        # 1. 扫描仓库全部有效 Python 源文件
        py_files = self._discover_python_files(
            repo_root=repo_root,
            ignore_dirs=ignore_dirs,
            include_tests=include_tests,
            default_test_dir=repo.default_test_dir,
        )
        old_hashes = {} if full_rebuild else self.repository.get_indexed_file_hashes(repo_id)

        # 2. 解析全部文件（记录本次命中缓存跳过的数量，便于报告增量索引收益）
        parsed_files: dict[str, ParsedFileResult] = {}
        changed_rel_paths: set[str] = set()
        skipped_count = 0

        for file_path in py_files:
            rel_path = file_path.relative_to(repo_root).as_posix()
            raw_bytes = file_path.read_bytes()
            parsed = self.parser.parse_source(
                rel_path=rel_path,
                source_text=raw_bytes.decode("utf-8", errors="replace"),
                raw_bytes=raw_bytes,
            )
            parsed_files[rel_path] = parsed
            if old_hashes.get(rel_path) == parsed.sha256:
                skipped_count += 1
            else:
                changed_rel_paths.add(rel_path)

        deleted_rel_paths = set(old_hashes.keys()) - set(parsed_files.keys())

        # 3. 构造整仓符号索引与跨文件调用边
        files_meta, symbols_rows, edges_rows, call_graph = self._assemble_graph(
            repo_id=repo_id,
            repo_root=repo_root,
            parsed_files=parsed_files,
        )

        # 4. 原子落盘至 SQLite（全量重建或有文件增删改时写入）
        if full_rebuild or changed_rel_paths or deleted_rel_paths or not old_hashes:
            self.repository.replace_repo_graph_atomic(
                repo_id=repo_id,
                files_meta=files_meta,
                symbols=symbols_rows,
                edges=edges_rows,
                changed_rel_paths=None,
            )

        self.repository.update_repository_index_meta(
            repo_id=repo_id,
            head_commit=head_commit,
            index_status="ready",
            symbol_count=len(symbols_rows),
            edge_count=len(edges_rows),
        )

        summary = IndexSummary(
            repo_id=repo_id,
            head_commit=head_commit,
            total_files=len(py_files),
            parsed_files=len(changed_rel_paths) if not full_rebuild else len(py_files),
            skipped_files=skipped_count,
            symbol_count=len(symbols_rows),
            edge_count=len(edges_rows),
        )
        return summary, call_graph

    def load_graph_from_db(self, repo_id: str) -> RepoCallGraph:
        """直接从 SQLite 缓存恢复内存态 RepoCallGraph，避免重复解析源码。

        参数:
            repo_id: 仓库 ID
        返回值:
            RepoCallGraph: 已恢复节点与边的图对象
        """
        repo = self.repository.get_repository(repo_id)
        cg = RepoCallGraph(repo_id=repo_id, repo_root=Path(repo.local_path))

        for sym in self.repository.list_symbols(repo_id):
            cg.graph.add_node(
                sym.symbol_id,
                file_path=sym.file_path,
                module_name=sym.module_name,
                qualname=sym.qualname,
                kind=sym.kind,
                start_line=sym.start_line,
                end_line=sym.end_line,
                signature=sym.signature,
                docstring=sym.docstring,
                decorators=json.loads(sym.decorators_json or "[]"),
            )

        for edge in self.repository.list_edges(repo_id):
            if edge.src_symbol_id in cg.graph and edge.dst_symbol_id in cg.graph:
                cg.graph.add_edge(
                    edge.src_symbol_id,
                    edge.dst_symbol_id,
                    edge_type=edge.edge_type,
                    call_line=edge.call_line,
                    edge_source=edge.edge_source,
                )
        return cg

    def enrich_symbol_with_lsp(
        self,
        call_graph: RepoCallGraph,
        symbol_id: str,
        lsp_client: StdioLspClient,
    ) -> list[LspLocation]:
        """按需调用 LSP 为目标符号补充精确的跨文件 REFERENCES 边。

        参数:
            call_graph: 当前内存态调用图
            symbol_id: 待增强定位的目标符号 ID
            lsp_client: 常驻 LSP 客户端实例
        返回值:
            list[LspLocation]: LSP 查到的全部仓库内精确引用位置
        """
        node = call_graph.get_symbol(symbol_id)
        if node is None:
            return []

        rel_path = str(node["file_path"])
        abs_path = call_graph.repo_root / rel_path
        if not abs_path.is_file():
            return []

        # 在符号定义起始行附近定位符号标识符的精确列号，供 LSP 光标查询
        short_name = str(node["qualname"]).split(".")[-1]
        lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
        start_line = int(node["start_line"])
        end_line = int(node["end_line"])
        query_line = start_line
        query_col = 1
        for ln in range(start_line, min(start_line + 8, end_line + 1)):
            if 1 <= ln <= len(lines):
                idx = lines[ln - 1].find(short_name)
                if idx >= 0:
                    query_line = ln
                    query_col = idx + 1
                    break

        refs = lsp_client.find_references(rel_path, query_line, query_col, include_declaration=False)
        for loc in refs:
            caller = call_graph.find_symbol_at_line(loc.file_path, loc.line)
            if caller is not None and caller["symbol_id"] != symbol_id:
                call_graph.graph.add_edge(
                    caller["symbol_id"],
                    symbol_id,
                    edge_type="REFERENCES",
                    call_line=loc.line,
                    edge_source="lsp_verified",
                )
        return refs

    def _discover_python_files(
        self,
        repo_root: Path,
        ignore_dirs: frozenset[str],
        include_tests: bool,
        default_test_dir: str,
    ) -> list[Path]:
        """递归发现目标仓库内的有效 Python 源码文件。"""
        discovered: list[Path] = []
        test_prefix = default_test_dir.strip("/\\")
        for path in sorted(repo_root.rglob("*.py")):
            rel = path.relative_to(repo_root)
            parts = rel.parts
            # 排除虚拟环境、缓存及文档示例目录
            if any(part in ignore_dirs for part in parts[:-1]):
                continue
            if not include_tests and test_prefix and parts[0] == test_prefix:
                continue
            if not include_tests and (parts[-1].startswith("test_") or parts[-1].endswith("_test.py")):
                continue
            discovered.append(path)
        return discovered

    def _assemble_graph(
        self,
        repo_id: str,
        repo_root: Path,
        parsed_files: dict[str, ParsedFileResult],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], RepoCallGraph]:
        """根据整仓 AST 解析结果组装符号表、解析跨文件 Import 并连接调用边。"""
        cg = RepoCallGraph(repo_id=repo_id, repo_root=repo_root)
        files_meta: list[dict[str, Any]] = []
        symbols_by_id: dict[str, dict[str, Any]] = {}
        edges_rows: list[dict[str, Any]] = []

        # 辅助查表：按模块名找文件、按 `(module_name, qualname)` 或短名找符号 ID
        module_to_file: dict[str, str] = {}
        module_symbol_index: dict[tuple[str, str], str] = {}
        short_name_index: dict[str, list[str]] = {}
        method_name_index: dict[str, list[str]] = {}

        for rel_path, pf in parsed_files.items():
            module_to_file[pf.module_name] = rel_path
            files_meta.append(
                {
                    "rel_path": rel_path,
                    "sha256": pf.sha256,
                    "language": "python",
                    "line_count": pf.line_count,
                }
            )
            mod_sid = make_symbol_id(repo_id, rel_path, "<module>")

            for sym in pf.symbols:
                sid = make_symbol_id(repo_id, rel_path, sym.qualname)
                is_overload = any(d.strip().endswith("overload") for d in sym.decorators)
                existing = symbols_by_id.get(sid)
                if existing is not None:
                    existing_overload = any(
                        str(d).strip().endswith("overload") for d in existing.get("decorators", [])
                    )
                    # 若已存在真实主实现，则跳过后续同名 @overload 声明；否则用后续真实实现覆盖重载桩
                    if is_overload and not existing_overload:
                        continue

                row = {
                    "symbol_id": sid,
                    "file_path": rel_path,
                    "module_name": sym.module_name,
                    "qualname": sym.qualname,
                    "kind": sym.kind,
                    "start_line": sym.start_line,
                    "end_line": sym.end_line,
                    "signature": sym.signature,
                    "docstring": sym.docstring,
                    "decorators": sym.decorators,
                }
                is_new = sid not in symbols_by_id
                symbols_by_id[sid] = row
                cg.graph.add_node(sid, **{k: v for k, v in row.items() if k != "symbol_id"})

                if is_new and sym.qualname != "<module>":
                    module_symbol_index[(sym.module_name, sym.qualname)] = sid
                    short_name = sym.qualname.split(".")[-1]
                    if sym.kind == "method":
                        method_name_index.setdefault(short_name, []).append(sid)
                    else:
                        short_name_index.setdefault(short_name, []).append(sid)
                    # 记录模块包含符号的 DEFINES 边
                    self._add_edge(cg, edges_rows, mod_sid, sid, "DEFINES", sym.start_line, "tree_sitter")

        symbols_rows = list(symbols_by_id.values())

        # 第二遍：解析文件级 IMPORTS 与函数体 CALLS / FASTAPI_DEPENDS 边
        for rel_path, pf in parsed_files.items():
            mod_sid = make_symbol_id(repo_id, rel_path, "<module>")
            # 构建当前文件内“导入别名 -> 目标模块/符号 ID”映射表
            alias_to_symbol: dict[str, str] = {}
            alias_to_module: dict[str, str] = {}

            for imp in pf.imports:
                target_mod = self._resolve_import_module(pf.module_name, rel_path, imp)
                if target_mod in module_to_file:
                    dst_mod_sid = make_symbol_id(repo_id, module_to_file[target_mod], "<module>")
                    self._add_edge(cg, edges_rows, mod_sid, dst_mod_sid, "IMPORTS", imp.line, "tree_sitter")
                    if imp.name:
                        # 尝试绑定到目标模块内的精确符号
                        cand_sid = module_symbol_index.get((target_mod, imp.name))
                        if cand_sid:
                            alias_to_symbol[imp.alias] = cand_sid
                        else:
                            # 也可能是 `from pkg import submodule` 形式
                            sub_mod = f"{target_mod}.{imp.name}"
                            if sub_mod in module_to_file:
                                alias_to_module[imp.alias] = sub_mod
                    else:
                        alias_to_module[imp.alias] = target_mod

            # 遍历该文件每个符号内的调用点，尝试解析至目标符号 ID
            for sym in pf.symbols:
                if not sym.callsites:
                    continue
                src_sid = make_symbol_id(repo_id, rel_path, sym.qualname)
                parent_cls = sym.qualname.split(".")[0] if "." in sym.qualname else ""

                for cs in sym.callsites:
                    dst_sid = self._resolve_callee_symbol(
                        callee_expr=cs.callee_expr,
                        cur_module=pf.module_name,
                        parent_cls=parent_cls,
                        alias_to_symbol=alias_to_symbol,
                        alias_to_module=alias_to_module,
                        module_symbol_index=module_symbol_index,
                        short_name_index=short_name_index,
                        method_name_index=method_name_index,
                    )
                    if dst_sid is not None and dst_sid != src_sid:
                        e_type = "FASTAPI_DEPENDS" if cs.is_fastapi_depends else "CALLS"
                        e_src = "fastapi_rule" if cs.is_fastapi_depends else "tree_sitter"
                        self._add_edge(cg, edges_rows, src_sid, dst_sid, e_type, cs.line, e_src)

        return files_meta, symbols_rows, edges_rows, cg

    @staticmethod
    def _add_edge(
        cg: RepoCallGraph,
        edges_rows: list[dict[str, Any]],
        src_sid: str,
        dst_sid: str,
        edge_type: str,
        call_line: int,
        edge_source: str,
    ) -> None:
        """同步向内存图与持久化边列表添加一条去重有向边。"""
        # 避免同一行重复写入同类型边
        existing = cg.graph.get_edge_data(src_sid, dst_sid) or {}
        for attr in existing.values():
            if attr.get("edge_type") == edge_type and attr.get("call_line") == call_line:
                return
        cg.graph.add_edge(
            src_sid,
            dst_sid,
            edge_type=edge_type,
            call_line=call_line,
            edge_source=edge_source,
        )
        edges_rows.append(
            {
                "src_symbol_id": src_sid,
                "dst_symbol_id": dst_sid,
                "edge_type": edge_type,
                "call_line": call_line,
                "edge_source": edge_source,
            }
        )

    @staticmethod
    def _resolve_import_module(cur_module: str, rel_path: str, imp: ParsedImport) -> str:
        """将相对导入（如 `.common`、`..exceptions`）还原为绝对点分模块名。"""
        mod = imp.module
        if not mod.startswith("."):
            return mod
        dots = len(mod) - len(mod.lstrip("."))
        remainder = mod[dots:]
        parts = cur_module.split(".")
        # 非 __init__.py 文件的当前包路径需先去掉末级文件名
        pkg_parts = parts if rel_path.endswith("__init__.py") else parts[:-1]
        up = dots - 1
        base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
        if remainder:
            return ".".join(base_parts + [remainder])
        return ".".join(base_parts)

    @staticmethod
    def _resolve_callee_symbol(
        callee_expr: str,
        cur_module: str,
        parent_cls: str,
        alias_to_symbol: dict[str, str],
        alias_to_module: dict[str, str],
        module_symbol_index: dict[tuple[str, str], str],
        short_name_index: dict[str, list[str]],
        method_name_index: dict[str, list[str]],
    ) -> str | None:
        """按优先级解析调用表达式对应的仓库内部目标符号 ID。

        解析优先级：
        1. `self.method` / `cls.method` 同类内部方法调用；
        2. 当前文件精确导入别名映射（`from mod import fn`）；
        3. 当前文件模块别名属性调用（`mod.fn`）；
        4. 同模块内顶层函数/类定义；
        5. 仓库内唯一名称精确匹配（防止多同名符号误连）。
        """
        expr = callee_expr.strip()
        if not expr:
            return None

        # 1. 同类内 self.xxx 或 cls.xxx 调用
        if expr.startswith(("self.", "cls.")) and parent_cls:
            member = expr.split(".", 1)[1].split(".")[0]
            local_method = module_symbol_index.get((cur_module, f"{parent_cls}.{member}"))
            if local_method:
                return local_method
            # 若为继承自基类的方法且仓库内名称唯一，也尝试关联
            cands = method_name_index.get(member, [])
            if len(cands) == 1:
                return cands[0]
            return None

        # 2. 直接导入符号命中
        if expr in alias_to_symbol:
            return alias_to_symbol[expr]

        # 3. `alias.attr` 形式（模块属性或类方法调用）
        if "." in expr:
            head, tail = expr.split(".", 1)
            attr = tail.split(".")[0]
            if head in alias_to_module:
                target = module_symbol_index.get((alias_to_module[head], attr))
                if target:
                    return target
            if head in alias_to_symbol:
                # 例如 ImportedClass.method()
                target_prefix = alias_to_symbol[head]
                target_mod = path_to_module_name(target_prefix.split(":", 1)[1].split("::", 1)[0])
                target_cls = target_prefix.split("::", 1)[1]
                cand = module_symbol_index.get((target_mod, f"{target_cls}.{attr}"))
                if cand:
                    return cand
            # 对象实例方法调用（如 user_manager.create()）：仅当仓库内方法名唯一时保守连接
            cands = method_name_index.get(attr, [])
            if len(cands) == 1:
                return cands[0]
            return None

        # 4. 同模块顶层函数或类调用
        local_sym = module_symbol_index.get((cur_module, expr))
        if local_sym:
            return local_sym

        # 5. 仓库全局唯一符号兜底
        global_cands = short_name_index.get(expr, [])
        if len(global_cands) == 1:
            return global_cands[0]
        return None
