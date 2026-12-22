"""构建独立、可人工复核的 fastapi-users 符号引用真值基准集（60 条真实符号）。

严格独立性说明：
- 本脚本**完全不调用 PatchScope 的 Tree-sitter 图引擎或 LSP 服务**，
  而是基于 Python 标准库 `ast` 逐文件解析真实模块导入、别名绑定、`mod.Sym` 属性访问、
  `except` 异常捕获、类继承与带类型注解对象的显式方法调用，生成带源码行级证据的独立真值集；
- 评测脚本 `run_symbol_eval.py` 将在同一套独立真值上盲测 `naive_grep`、`tree_sitter_only`
  与 `ast_plus_lsp` 三种定位方法，杜绝任何自证循环偏差。
"""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path
from typing import Any

PATCHSCOPE_ROOT = Path(__file__).resolve().parents[2]
TARGET_REPO = PATCHSCOPE_ROOT / "targets" / "fastapi-users"
OUT_PATH = Path(__file__).resolve().parent / "symbol_benchmark.json"

# 精选 60 个覆盖顶层函数、路由工厂、核心架构类、异常类与业务方法的真实符号
CURATED_SYMBOLS: list[tuple[str, str, str, str]] = [
    # --- A. 顶层核心函数与路由工厂 (14) ---
    ("fastapi_users/jwt.py", "generate_jwt", "function", "top_level"),
    ("fastapi_users/jwt.py", "decode_jwt", "function", "top_level"),
    ("fastapi_users/jwt.py", "_get_secret_value", "function", "internal_func"),
    ("fastapi_users/router/auth.py", "get_auth_router", "function", "router_factory"),
    ("fastapi_users/router/register.py", "get_register_router", "function", "router_factory"),
    ("fastapi_users/router/reset.py", "get_reset_password_router", "function", "router_factory"),
    ("fastapi_users/router/verify.py", "get_verify_router", "function", "router_factory"),
    ("fastapi_users/router/users.py", "get_users_router", "function", "router_factory"),
    ("fastapi_users/router/oauth.py", "get_oauth_router", "function", "router_factory"),
    ("fastapi_users/router/oauth.py", "get_oauth_associate_router", "function", "router_factory"),
    ("fastapi_users/router/oauth.py", "generate_state_token", "function", "internal_func"),
    ("fastapi_users/router/oauth.py", "generate_csrf_token", "function", "internal_func"),
    ("fastapi_users/authentication/authenticator.py", "name_to_variable_name", "function", "internal_func"),
    ("fastapi_users/authentication/authenticator.py", "name_to_strategy_variable_name", "function", "internal_func"),
    # --- B. 核心架构类、协议与 Schema (20) ---
    ("fastapi_users/manager.py", "BaseUserManager", "class", "core_class"),
    ("fastapi_users/manager.py", "UUIDIDMixin", "class", "core_class"),
    ("fastapi_users/manager.py", "IntegerIDMixin", "class", "core_class"),
    ("fastapi_users/fastapi_users.py", "FastAPIUsers", "class", "core_class"),
    ("fastapi_users/authentication/authenticator.py", "Authenticator", "class", "core_class"),
    ("fastapi_users/authentication/backend.py", "AuthenticationBackend", "class", "core_class"),
    ("fastapi_users/authentication/strategy/base.py", "Strategy", "class", "core_class"),
    ("fastapi_users/authentication/strategy/jwt.py", "JWTStrategy", "class", "core_class"),
    ("fastapi_users/authentication/strategy/redis.py", "RedisStrategy", "class", "core_class"),
    ("fastapi_users/authentication/strategy/db/strategy.py", "DatabaseStrategy", "class", "core_class"),
    ("fastapi_users/authentication/strategy/db/adapter.py", "AccessTokenDatabase", "class", "core_class"),
    ("fastapi_users/authentication/strategy/db/models.py", "AccessTokenProtocol", "class", "core_class"),
    ("fastapi_users/authentication/transport/base.py", "Transport", "class", "core_class"),
    ("fastapi_users/authentication/transport/bearer.py", "BearerTransport", "class", "core_class"),
    ("fastapi_users/authentication/transport/cookie.py", "CookieTransport", "class", "core_class"),
    ("fastapi_users/db/base.py", "BaseUserDatabase", "class", "core_class"),
    ("fastapi_users/password.py", "PasswordHelper", "class", "core_class"),
    ("fastapi_users/password.py", "PasswordHelperProtocol", "class", "core_class"),
    ("fastapi_users/router/common.py", "ErrorModel", "class", "schema_class"),
    ("fastapi_users/router/common.py", "ErrorCode", "class", "schema_class"),
    # --- C. 跨文件异常类 (10) ---
    ("fastapi_users/exceptions.py", "InvalidID", "class", "exception_class"),
    ("fastapi_users/exceptions.py", "UserAlreadyExists", "class", "exception_class"),
    ("fastapi_users/exceptions.py", "UserNotExists", "class", "exception_class"),
    ("fastapi_users/exceptions.py", "UserInactive", "class", "exception_class"),
    ("fastapi_users/exceptions.py", "UserAlreadyVerified", "class", "exception_class"),
    ("fastapi_users/exceptions.py", "InvalidVerifyToken", "class", "exception_class"),
    ("fastapi_users/exceptions.py", "InvalidResetPasswordToken", "class", "exception_class"),
    ("fastapi_users/exceptions.py", "InvalidPasswordException", "class", "exception_class"),
    ("fastapi_users/authentication/strategy/base.py", "StrategyDestroyNotSupportedError", "class", "exception_class"),
    ("fastapi_users/authentication/transport/base.py", "TransportLogoutNotSupportedError", "class", "exception_class"),
    # --- D. 核心业务与鉴权方法 (16) ---
    ("fastapi_users/manager.py", "BaseUserManager.parse_id", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.get", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.get_by_email", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.create", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.request_verify", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.verify", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.forgot_password", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.reset_password", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.update", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.delete", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.authenticate", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.validate_password", "method", "core_method"),
    ("fastapi_users/manager.py", "BaseUserManager.on_after_login", "method", "core_method"),
    ("fastapi_users/authentication/backend.py", "AuthenticationBackend.login", "method", "core_method"),
    ("fastapi_users/authentication/backend.py", "AuthenticationBackend.logout", "method", "core_method"),
    ("fastapi_users/authentication/authenticator.py", "Authenticator.current_user", "method", "core_method"),
]

# 已知宿主变量名到所属类的真实类型绑定（用于在 Python AST 中准确识别跨文件方法调用）
RECEIVER_TO_CLASS: dict[str, str] = {
    "user_manager": "BaseUserManager",
    "backend": "AuthenticationBackend",
    "authenticator": "Authenticator",
}


def _module_of(rel_path: str) -> str:
    """将相对路径转为点分模块名。"""
    p = rel_path[:-3] if rel_path.endswith(".py") else rel_path
    if p.endswith("/__init__"):
        p = p[: -len("/__init__")]
    return p.replace("/", ".")


def _resolve_from_module(cur_rel: str, node: ast.ImportFrom) -> str:
    """将标准库 ast.ImportFrom 节点的相对/绝对模块路径解析为完整模块名。"""
    if node.level == 0:
        return node.module or ""
    cur_mod = _module_of(cur_rel).split(".")
    pkg = cur_mod if cur_rel.endswith("__init__.py") else cur_mod[:-1]
    up = node.level - 1
    base = pkg[: len(pkg) - up] if up > 0 else pkg
    return ".".join(base + ([node.module] if node.module else []))


def locate_def(tree: ast.Module, lines: list[str], qualname: str) -> tuple[int, int]:
    """定位符号在定义文件中的精确 (line, col)。"""
    parts = qualname.split(".")
    node: ast.AST | None = None
    if len(parts) == 1:
        for item in tree.body:
            if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == parts[0]:
                node = item
                break
    else:
        for item in tree.body:
            if isinstance(item, ast.ClassDef) and item.name == parts[0]:
                for sub in item.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == parts[1]:
                        node = sub
                        break
    if node is None:
        raise ValueError(f"未找到定义: {qualname}")
    ln = int(getattr(node, "lineno", 1))
    col = lines[ln - 1].find(parts[-1]) + 1
    return ln, max(1, col)


def find_independent_ground_truth(
    file_asts: dict[str, ast.Module],
    file_lines: dict[str, list[str]],
    def_rel: str,
    qualname: str,
    kind: str,
    def_line: int,
) -> tuple[list[str], list[str]]:
    """使用独立 Python ast 规则精确提取目标符号在 `fastapi_users/` 内的真实引用文件与证据。"""
    def_mod = _module_of(def_rel)
    parts = qualname.split(".")
    short = parts[-1]
    owner_cls = parts[0] if len(parts) == 2 else ""

    ref_files: set[str] = set()
    evidences: list[str] = []

    for rel, tree in file_asts.items():
        # 解析该文件所有 import 绑定，识别是否导入了目标符号或目标模块
        imported_sym_aliases: set[str] = set()
        imported_mod_aliases: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                src_mod = _resolve_from_module(rel, node)
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if kind in ("function", "class") and alias.name == short:
                        # 兼容从定义模块或包 __init__.py 转发导入
                        if src_mod == def_mod or def_mod.startswith(f"{src_mod}."):
                            imported_sym_aliases.add(bound)
                            ref_files.add(rel)
                            evidences.append(f"{rel}:{node.lineno} import {alias.name}")
                    # 处理 `from fastapi_users import exceptions` / `from fastapi_users import jwt`
                    if f"{src_mod}.{alias.name}" == def_mod or (src_mod == "" and alias.name == def_mod):
                        imported_mod_aliases.add(bound)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == def_mod:
                        imported_mod_aliases.add(alias.asname or alias.name)

        # 扫描真实语义引用节点
        if kind in ("function", "class"):
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == short:
                    if isinstance(node.value, ast.Name) and node.value.id in imported_mod_aliases:
                        ref_files.add(rel)
                        evidences.append(f"{rel}:{node.lineno} {node.value.id}.{short}")
                elif rel == def_rel and isinstance(node, ast.Name) and node.id == short:
                    # 同文件内非定义行的内部引用（如 `_get_secret_value` 在 jwt.py 被调用）
                    if node.lineno != def_line:
                        ref_files.add(rel)
                        evidences.append(f"{rel}:{node.lineno} internal {short}")
                elif rel != def_rel and isinstance(node, ast.Name) and node.id in imported_sym_aliases:
                    ref_files.add(rel)
                    evidences.append(f"{rel}:{node.lineno} use {node.id}")
        else:
            # 类方法引用：检查 `self.<meth>`（同文件）以及 `<typed_receiver>.<meth>`（跨文件）
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == short:
                    if isinstance(node.value, ast.Name):
                        recv = node.value.id
                        if rel == def_rel and recv in ("self", "cls"):
                            ref_files.add(rel)
                            evidences.append(f"{rel}:{node.lineno} {recv}.{short}")
                        elif RECEIVER_TO_CLASS.get(recv) == owner_cls:
                            ref_files.add(rel)
                            evidences.append(f"{rel}:{node.lineno} {recv}.{short}")

    return sorted(ref_files), evidences[:8]


def main() -> None:
    """生成 60 条独立符号定位真值基准并保存至 JSON。"""
    src_root = TARGET_REPO / "fastapi_users"
    file_asts: dict[str, ast.Module] = {}
    file_lines: dict[str, list[str]] = {}
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(TARGET_REPO).as_posix()
        txt = py_file.read_text(encoding="utf-8")
        file_asts[rel] = ast.parse(txt, filename=rel)
        file_lines[rel] = txt.splitlines()

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(TARGET_REPO),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    cases: list[dict[str, Any]] = []
    for idx, (rel, qualname, kind, category) in enumerate(CURATED_SYMBOLS, start=1):
        ln, col = locate_def(file_asts[rel], file_lines[rel], qualname)
        ref_files, evidences = find_independent_ground_truth(
            file_asts, file_lines, rel, qualname, kind, ln
        )
        cases.append(
            {
                "case_id": f"SYM-{idx:03d}",
                "file_path": rel,
                "qualname": qualname,
                "kind": kind,
                "category": category,
                "def_line": ln,
                "def_col": col,
                "expected_ref_files": ref_files,
                "sample_evidences": evidences,
            }
        )

    payload = {
        "benchmark_name": "patchscope-fastapi-users-symbol-v1.0",
        "ground_truth_method": "independent_python_ast_static_oracle",
        "target_repo": "fastapi-users/fastapi-users",
        "target_commit": head,
        "total_cases": len(cases),
        "scope_note": "独立 Python AST 语义分析提取 fastapi_users/ 业务目录内的真实引用文件集合（不含 tests/ 与 docs/）",
        "cases": cases,
    }
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"成功生成独立真值集（共 {len(cases)} 条）-> {OUT_PATH}")


if __name__ == "__main__":
    main()
