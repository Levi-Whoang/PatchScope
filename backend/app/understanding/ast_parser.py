"""基于 Tree-sitter 的 Python / FastAPI 静态语法解析模块。

负责毫秒级解析单个 Python 源文件，提取：
1. 模块导入映射（import / from ... import ...，支持相对导入与别名）；
2. 类、顶层函数、类方法及 FastAPI 路由的精确起止行号、参数签名与 Docstring；
3. 函数体内的显式调用点（Callsite）与 FastAPI `Depends(...)` 依赖注入关系；
4. 语法错误检测（供 L3 AST 守卫直接复用）。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tree_sitter_python as tspython
from tree_sitter import Language, Node, Parser

# FastAPI 路由装饰器匹配正则，覆盖常见 HTTP 方法与 websocket
FASTAPI_ROUTE_DECORATOR_RE = re.compile(
    r"@[\w\.]+\.(get|post|put|patch|delete|options|head|api_route|websocket)\s*\(([^)]*)\)",
    re.DOTALL,
)
# FastAPI Depends(...) 依赖注入提取正则，兼容 Security(...)
FASTAPI_DEPENDS_RE = re.compile(r"\b(?:Depends|Security)\s*\(\s*([A-Za-z_][\w\.]*)")


@dataclass
class ParsedImport:
    """单条导入语句解析结果。

    属性:
        module: 被导入的模块名（可能含相对导入前导点，如 `.common`）
        name: 被导入的符号名（`import x` 形式时为空字符串）
        alias: 本文件内使用的绑定别名
        line: 所在行号（1-based）
    """

    module: str
    name: str
    alias: str
    line: int


@dataclass
class ParsedCallsite:
    """函数/方法体内的单个调用点或 FastAPI Depends 注入点。

    属性:
        callee_expr: 被调表达式文本（如 `self.validate`、`generate_jwt`）
        line: 调用发生行号（1-based）
        is_fastapi_depends: 是否来自 FastAPI `Depends(...)` 静态规则提取
    """

    callee_expr: str
    line: int
    is_fastapi_depends: bool = False


@dataclass
class ParsedSymbol:
    """单个解析出的代码符号结构体。

    属性:
        file_path: 相对仓库路径（统一正斜杠）
        module_name: 点分模块名
        qualname: 符号限定名（如 `BaseUserManager.create`）
        kind: 符号类型（module/class/function/method/route）
        start_line: 起始行号（1-based）
        end_line: 结束行号（1-based）
        signature: 函数或类签名文本
        docstring: 提取的首段文档字符串
        decorators: 装饰器原文列表
        required_params: 必填参数名列表（供 L3 接口契约检查使用）
        callsites: 该符号内部发出的调用点与 Depends 注入列表
    """

    file_path: str
    module_name: str
    qualname: str
    kind: str
    start_line: int
    end_line: int
    signature: str
    docstring: str = ""
    decorators: list[str] = field(default_factory=list)
    required_params: list[str] = field(default_factory=list)
    callsites: list[ParsedCallsite] = field(default_factory=list)


@dataclass
class ParsedFileResult:
    """单个 Python 文件的完整静态解析产物。"""

    rel_path: str
    module_name: str
    sha256: str
    line_count: int
    has_syntax_error: bool
    syntax_errors: list[dict[str, Any]]
    imports: list[ParsedImport]
    symbols: list[ParsedSymbol]


def path_to_module_name(rel_path: str) -> str:
    """将仓库相对路径转换为 Python 点分模块名。

    参数:
        rel_path: 仓库相对路径（例如 `fastapi_users/router/auth.py`）
    返回值:
        str: 点分模块名（例如 `fastapi_users.router.auth`）
    """
    normalized = rel_path.replace("\\", "/")
    if normalized.endswith("/__init__.py"):
        normalized = normalized[: -len("/__init__.py")]
    elif normalized == "__init__.py":
        return "__init__"
    elif normalized.endswith(".py"):
        normalized = normalized[:-3]
    return normalized.replace("/", ".")


def compute_sha256(content: bytes) -> str:
    """计算源码字节流的 SHA-256 十六进制指纹。

    参数:
        content: 文件原始字节内容
    返回值:
        str: 64 位小写十六进制哈希值
    """
    return hashlib.sha256(content).hexdigest()


class PythonAstParser:
    """基于 Tree-sitter 的 Python 源码解析器。

    提供容错语法解析、符号定义提取、调用点遍历、FastAPI 装饰器/Depends 识别
    以及补丁后语法合法性检验。
    """

    def __init__(self) -> None:
        """初始化 Tree-sitter Python 语言解析器。

        参数:
            无
        返回值:
            None
        """
        # 加载预编译的 Python 语法定义并构造可复用的 Parser 实例
        self.language = Language(tspython.language())
        self.parser = Parser(self.language)

    def check_syntax(self, source_code: str) -> tuple[bool, list[dict[str, Any]]]:
        """检验给定 Python 源码是否存在 Tree-sitter 语法错误。

        参数:
            source_code: 待校验的完整 Python 源码文本
        返回值:
            tuple[bool, list[dict[str, Any]]]:
                - bool: True 表示语法完全合法，False 表示存在 ERROR/MISSING 节点
                - list: 首个及后续错误节点的行列位置与片段摘要列表
        """
        source_bytes = source_code.encode("utf-8")
        tree = self.parser.parse(source_bytes)
        errors: list[dict[str, Any]] = []
        if tree.root_node.has_error:
            # 深度优先遍历语法树，收集所有 ERROR 或缺失语法符号的位置
            self._collect_syntax_errors(tree.root_node, source_bytes, errors)
        return len(errors) == 0, errors

    def parse_file(self, repo_root: Path, file_path: Path) -> ParsedFileResult:
        """读取并解析仓库内的单个 Python 源文件。

        参数:
            repo_root: 目标仓库根目录绝对路径
            file_path: 待解析文件绝对路径
        返回值:
            ParsedFileResult: 包含导入、符号、调用点与语法检查的完整结果
        """
        rel_path = file_path.resolve().relative_to(repo_root.resolve()).as_posix()
        raw_bytes = file_path.read_bytes()
        source_text = raw_bytes.decode("utf-8", errors="replace")
        return self.parse_source(rel_path=rel_path, source_text=source_text, raw_bytes=raw_bytes)

    def parse_source(
        self,
        rel_path: str,
        source_text: str,
        raw_bytes: bytes | None = None,
    ) -> ParsedFileResult:
        """直接从源码文本解析符号、导入与调用点（方便离线测试与内存校验）。

        参数:
            rel_path: 文件在仓库内的相对路径
            source_text: 文件文本内容
            raw_bytes: 可选原始字节流，缺省时按 UTF-8 编码计算哈希
        返回值:
            ParsedFileResult: 完整解析结果
        """
        source_bytes = raw_bytes if raw_bytes is not None else source_text.encode("utf-8")
        tree = self.parser.parse(source_bytes)
        module_name = path_to_module_name(rel_path)
        line_count = source_text.count("\n") + (1 if source_text else 0)

        # 收集语法错误（即便局部有错误，tree-sitter 仍能继续容错解析其他符号）
        syntax_errors: list[dict[str, Any]] = []
        if tree.root_node.has_error:
            self._collect_syntax_errors(tree.root_node, source_bytes, syntax_errors)

        imports: list[ParsedImport] = []
        symbols: list[ParsedSymbol] = []

        # 为每个文件创建一个 module 级根节点，承载顶层导入与文件级归属边
        module_symbol = ParsedSymbol(
            file_path=rel_path,
            module_name=module_name,
            qualname="<module>",
            kind="module",
            start_line=1,
            end_line=max(1, line_count),
            signature=f"module {module_name}",
            docstring=self._extract_docstring(tree.root_node, source_bytes),
        )
        symbols.append(module_symbol)

        # 递归遍历顶层语句，提取导入语句、类与函数定义
        self._walk_block(
            block_node=tree.root_node,
            source_bytes=source_bytes,
            rel_path=rel_path,
            module_name=module_name,
            parent_qualname="",
            imports=imports,
            symbols=symbols,
        )

        return ParsedFileResult(
            rel_path=rel_path,
            module_name=module_name,
            sha256=compute_sha256(source_bytes),
            line_count=line_count,
            has_syntax_error=len(syntax_errors) > 0,
            syntax_errors=syntax_errors,
            imports=imports,
            symbols=symbols,
        )

    def _collect_syntax_errors(
        self,
        node: Node,
        source_bytes: bytes,
        out: list[dict[str, Any]],
        limit: int = 10,
    ) -> None:
        """递归收集语法树中的 ERROR 和 MISSING 节点。

        参数:
            node: 当前遍历的 AST 节点
            source_bytes: 源码字节串
            out: 输出错误列表
            limit: 最大收集错误条数，防止极端损坏文件产生海量输出
        返回值:
            None
        """
        if len(out) >= limit:
            return
        if node.type == "ERROR" or node.is_missing:
            snippet = source_bytes[node.start_byte : min(node.end_byte, node.start_byte + 80)].decode(
                "utf-8", errors="replace"
            )
            out.append(
                {
                    "type": "MISSING" if node.is_missing else "ERROR",
                    "line": node.start_point[0] + 1,
                    "column": node.start_point[1] + 1,
                    "snippet": snippet.strip(),
                }
            )
            return
        # 仅向包含错误标记的子树下钻，大幅减少无效遍历
        for child in node.children:
            if child.has_error or child.is_missing:
                self._collect_syntax_errors(child, source_bytes, out, limit)

    def _walk_block(
        self,
        block_node: Node,
        source_bytes: bytes,
        rel_path: str,
        module_name: str,
        parent_qualname: str,
        imports: list[ParsedImport],
        symbols: list[ParsedSymbol],
    ) -> None:
        """遍历代码块内的直接子节点，提取导入、类定义与函数/方法定义。

        参数:
            block_node: 模块根节点或类/函数体 block 节点
            source_bytes: 源码字节串
            rel_path: 相对路径
            module_name: 点分模块名
            parent_qualname: 外层类或函数限定名（顶层为空串）
            imports: 导入结果收集列表
            symbols: 符号结果收集列表
        返回值:
            None
        """
        for child in block_node.children:
            node_type = child.type

            # 1. 处理标准 import 与 from ... import 语句
            if node_type in ("import_statement", "import_from_statement"):
                self._extract_imports(child, source_bytes, imports)
                continue

            # 2. 处理带装饰器的类或函数定义（FastAPI 路由主要走此分支）
            if node_type == "decorated_definition":
                decorators = [
                    self._node_text(sub, source_bytes).strip()
                    for sub in child.children
                    if sub.type == "decorator"
                ]
                definition = child.child_by_field_name("definition")
                if definition is not None:
                    self._handle_definition(
                        def_node=definition,
                        outer_node=child,
                        decorators=decorators,
                        source_bytes=source_bytes,
                        rel_path=rel_path,
                        module_name=module_name,
                        parent_qualname=parent_qualname,
                        imports=imports,
                        symbols=symbols,
                    )
                continue

            # 3. 处理无装饰器的普通类或函数定义
            if node_type in ("class_definition", "function_definition"):
                self._handle_definition(
                    def_node=child,
                    outer_node=child,
                    decorators=[],
                    source_bytes=source_bytes,
                    rel_path=rel_path,
                    module_name=module_name,
                    parent_qualname=parent_qualname,
                    imports=imports,
                    symbols=symbols,
                )

    def _handle_definition(
        self,
        def_node: Node,
        outer_node: Node,
        decorators: list[str],
        source_bytes: bytes,
        rel_path: str,
        module_name: str,
        parent_qualname: str,
        imports: list[ParsedImport],
        symbols: list[ParsedSymbol],
    ) -> None:
        """解析单个类定义或函数/方法定义节点，并递归提取其内部成员与调用点。

        参数:
            def_node: class_definition 或 function_definition 节点
            outer_node: 包含装饰器的外层节点（用于准确记录起始行）
            decorators: 关联的装饰器文本列表
            source_bytes: 源码字节串
            rel_path: 相对文件路径
            module_name: 点分模块名
            parent_qualname: 外层符号限定名
            imports: 导入列表
            symbols: 符号列表
        返回值:
            None
        """
        name_node = def_node.child_by_field_name("name")
        if name_node is None:
            return
        sym_name = self._node_text(name_node, source_bytes).strip()
        qualname = f"{parent_qualname}.{sym_name}" if parent_qualname else sym_name
        body_node = def_node.child_by_field_name("body")

        if def_node.type == "class_definition":
            signature = self._extract_header_signature(def_node, body_node, source_bytes)
            docstring = self._extract_docstring(body_node, source_bytes) if body_node else ""
            symbols.append(
                ParsedSymbol(
                    file_path=rel_path,
                    module_name=module_name,
                    qualname=qualname,
                    kind="class",
                    start_line=outer_node.start_point[0] + 1,
                    end_line=outer_node.end_point[0] + 1,
                    signature=signature,
                    docstring=docstring,
                    decorators=decorators,
                )
            )
            # 递归解析类内部方法与嵌套类
            if body_node is not None:
                self._walk_block(
                    block_node=body_node,
                    source_bytes=source_bytes,
                    rel_path=rel_path,
                    module_name=module_name,
                    parent_qualname=qualname,
                    imports=imports,
                    symbols=symbols,
                )
            return

        # 以下为函数 / 方法 / FastAPI 路由处理分支
        is_route = any(FASTAPI_ROUTE_DECORATOR_RE.search(dec) for dec in decorators)
        if is_route:
            kind = "route"
        elif parent_qualname:
            kind = "method"
        else:
            kind = "function"

        signature = self._extract_header_signature(def_node, body_node, source_bytes)
        docstring = self._extract_docstring(body_node, source_bytes) if body_node else ""
        required_params = self._extract_required_params(def_node, source_bytes)

        # 提取函数签名中的 FastAPI Depends(...) 依赖注入以及函数体内的所有显式调用点
        callsites: list[ParsedCallsite] = []
        self._extract_fastapi_depends(signature, outer_node.start_point[0] + 1, callsites)
        if body_node is not None:
            self._collect_callsites(body_node, source_bytes, callsites)

        symbols.append(
            ParsedSymbol(
                file_path=rel_path,
                module_name=module_name,
                qualname=qualname,
                kind=kind,
                start_line=outer_node.start_point[0] + 1,
                end_line=outer_node.end_point[0] + 1,
                signature=signature,
                docstring=docstring,
                decorators=decorators,
                required_params=required_params,
                callsites=callsites,
            )
        )

        # 处理 FastAPI 工厂函数中常见的一级嵌套路由/依赖函数（如 get_auth_router 内部的 login 函数）
        if body_node is not None:
            self._walk_block(
                block_node=body_node,
                source_bytes=source_bytes,
                rel_path=rel_path,
                module_name=module_name,
                parent_qualname=qualname,
                imports=imports,
                symbols=symbols,
            )

    def _extract_imports(
        self,
        import_node: Node,
        source_bytes: bytes,
        out: list[ParsedImport],
    ) -> None:
        """从 import 或 from-import AST 节点提取标准化导入映射。

        参数:
            import_node: import_statement 或 import_from_statement 节点
            source_bytes: 源码字节串
            out: 导入输出列表
        返回值:
            None
        """
        line = import_node.start_point[0] + 1
        if import_node.type == "import_statement":
            for child in import_node.children:
                if child.type == "dotted_name":
                    mod = self._node_text(child, source_bytes).strip()
                    out.append(ParsedImport(module=mod, name="", alias=mod.split(".")[0], line=line))
                elif child.type == "aliased_import":
                    name_node = child.child_by_field_name("name")
                    alias_node = child.child_by_field_name("alias")
                    if name_node is not None:
                        mod = self._node_text(name_node, source_bytes).strip()
                        alias = (
                            self._node_text(alias_node, source_bytes).strip()
                            if alias_node is not None
                            else mod.split(".")[0]
                        )
                        out.append(ParsedImport(module=mod, name="", alias=alias, line=line))
            return

        # 解析 from <module_name> import <name> [as <alias>]
        mod_node = import_node.child_by_field_name("module_name")
        base_module = self._node_text(mod_node, source_bytes).strip() if mod_node is not None else ""
        # 遍历导入项节点（跳过 module_name 本身与关键字）
        seen_import_kw = False
        for child in import_node.children:
            if child.type == "import":
                seen_import_kw = True
                continue
            if not seen_import_kw:
                continue
            if child.type == "dotted_name":
                sym = self._node_text(child, source_bytes).strip()
                out.append(ParsedImport(module=base_module, name=sym, alias=sym, line=line))
            elif child.type == "aliased_import":
                name_node = child.child_by_field_name("name")
                alias_node = child.child_by_field_name("alias")
                if name_node is not None:
                    sym = self._node_text(name_node, source_bytes).strip()
                    alias = (
                        self._node_text(alias_node, source_bytes).strip()
                        if alias_node is not None
                        else sym
                    )
                    out.append(ParsedImport(module=base_module, name=sym, alias=alias, line=line))

    def _collect_callsites(
        self,
        node: Node,
        source_bytes: bytes,
        out: list[ParsedCallsite],
    ) -> None:
        """遍历函数体子树收集所有函数/方法调用点（不越界穿透嵌套函数定义体）。

        参数:
            node: 当前 AST 节点
            source_bytes: 源码字节串
            out: 调用点输出列表
        返回值:
            None
        """
        for child in node.children:
            # 跳过嵌套函数/类定义，由其自身符号对象独立收集调用点，避免归属混淆
            if child.type in ("function_definition", "class_definition", "decorated_definition"):
                continue
            if child.type == "call":
                fn_node = child.child_by_field_name("function")
                if fn_node is not None:
                    callee_expr = self._node_text(fn_node, source_bytes).strip()
                    line = child.start_point[0] + 1
                    # 检测调用本身是否为 Depends(...) 包装
                    if callee_expr in ("Depends", "Security") or callee_expr.endswith(
                        (".Depends", ".Security")
                    ):
                        call_text = self._node_text(child, source_bytes)
                        self._extract_fastapi_depends(call_text, line, out)
                    elif callee_expr:
                        out.append(ParsedCallsite(callee_expr=callee_expr, line=line))
            self._collect_callsites(child, source_bytes, out)

    def _extract_fastapi_depends(
        self,
        text: str,
        line: int,
        out: list[ParsedCallsite],
    ) -> None:
        """从参数签名或调用片段中提取 FastAPI Depends/Security 依赖目标。

        参数:
            text: 函数签名或调用代码片段
            line: 所在行号（1-based）
            out: 调用点输出列表
        返回值:
            None
        """
        for match in FASTAPI_DEPENDS_RE.finditer(text):
            target_expr = match.group(1).strip()
            if target_expr:
                out.append(
                    ParsedCallsite(
                        callee_expr=target_expr,
                        line=line,
                        is_fastapi_depends=True,
                    )
                )

    def _extract_required_params(self, func_node: Node, source_bytes: bytes) -> list[str]:
        """提取函数/方法的必填参数列表（排除 self/cls、带默认值参数与 *args/**kwargs）。

        供 L3 AST 契约检查模块判断补丁是否破坏了外部调用方的传参契约。

        参数:
            func_node: function_definition AST 节点
            source_bytes: 源码字节串
        返回值:
            list[str]: 必填参数名称列表
        """
        params_node = func_node.child_by_field_name("parameters")
        if params_node is None:
            return []
        required: list[str] = []
        for child in params_node.children:
            if child.type == "identifier":
                name = self._node_text(child, source_bytes).strip()
                if name not in ("self", "cls"):
                    required.append(name)
            elif child.type == "typed_parameter":
                # 仅提取无默认值的类型注解参数
                ident = next((c for c in child.children if c.type == "identifier"), None)
                if ident is not None:
                    name = self._node_text(ident, source_bytes).strip()
                    if name not in ("self", "cls"):
                        required.append(name)
        return required

    def _extract_header_signature(
        self,
        def_node: Node,
        body_node: Node | None,
        source_bytes: bytes,
    ) -> str:
        """提取类或函数定义头部签名（截至冒号处，并压缩多余换行空白）。

        参数:
            def_node: 类或函数定义节点
            body_node: 函数/类体节点
            source_bytes: 源码字节串
        返回值:
            str: 单行精简签名字符串
        """
        end_byte = body_node.start_byte if body_node is not None else def_node.end_byte
        raw_header = source_bytes[def_node.start_byte : end_byte].decode("utf-8", errors="replace")
        # 压缩多行参数签名为紧凑单行，便于检索与调用图展示
        return " ".join(raw_header.strip().split())

    def _extract_docstring(self, block_node: Node | None, source_bytes: bytes) -> str:
        """提取模块、类或函数体的首条字符串字面量作为 Docstring。

        参数:
            block_node: 代码块节点
            source_bytes: 源码字节串
        返回值:
            str: 去除外层引号后的文档注释文本（无则返回空串）
        """
        if block_node is None:
            return ""
        for child in block_node.children:
            if child.type == "expression_statement" and child.children:
                expr = child.children[0]
                if expr.type == "string":
                    raw = self._node_text(expr, source_bytes).strip()
                    # 去除三引号或单双引号包裹
                    for quote in ('"""', "'''", '"', "'"):
                        if raw.startswith(quote) and raw.endswith(quote) and len(raw) >= 2 * len(quote):
                            return raw[len(quote) : -len(quote)].strip()
                    return raw
                break
            elif child.type not in ("comment", "newline"):
                break
        return ""

    @staticmethod
    def _node_text(node: Node, source_bytes: bytes) -> str:
        """按字节切片安全解码指定 AST 节点的源码文本。

        参数:
            node: AST 节点
            source_bytes: 完整源码字节串
        返回值:
            str: UTF-8 解码文本
        """
        return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
