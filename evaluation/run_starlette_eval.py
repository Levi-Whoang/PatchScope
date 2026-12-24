"""第二靶场（encode/starlette，~11k Stars）完整跨仓零样本评测脚本（10 Bug + 5 越界负例）。

严格对齐主靶场 fastapi-users 的评测维度，验证 PatchScope 在零规则定制、零 Prompt 特化前提下
迁移至 Starlette 真实仓库的完整能力：
1. 10 道覆盖 10 个不同 Starlette 核心模块的单模块真实缺陷（含 3 道 2025–2026 社区真实 Bug-Fix Commit
   与 7 道安全/协议/并发/路由核心机制缺陷），每道均执行双向验真（注入必败 + 恢复必过）且采用零剧透题干；
2. 5 道跨模块越界负例：3 道显性越界负例（验证 L1 零 Token 确定性红线拦截）+ 2 道无关键词隐性越界负例
   （验证 L2 语义边界拦截）；
3. 同时支持 `--oracle`（离线零费用全链路压力验真：AST 守卫 / Worktree / 局部 pytest / 影响面 / 一键回滚）
   与 `--live`（真实大模型 API 双模式消融对照 `agentic_graph` vs `naive_rag`）；
4. 导出冻结基准文件 `evaluation/starlette_bug_benchmark.json`，结果持久化至 `evaluation/results/`
   与 SQLite `eval_runs` 表，并核验主仓库工作区 100% 零污染。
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

from openai import APIError  # noqa: E402

from app.agent.llm_client import LLMClientProtocol, LLMResponse, OpenAILLMClient  # noqa: E402
from app.agent.orchestrator import RepairOrchestrator, RepairRequest  # noqa: E402
from app.config import Settings, get_settings  # noqa: E402
from app.storage.database import DatabaseManager  # noqa: E402
from app.storage.repository import PatchScopeRepository  # noqa: E402
from app.verification.worktree_runner import infer_local_tests  # noqa: E402

PATCHSCOPE_ROOT = Path(__file__).resolve().parents[2]
TARGET_REPO = PATCHSCOPE_ROOT / "targets" / "starlette"
TARGET_PYTHON = TARGET_REPO / ".venv" / "Scripts" / "python.exe"
BENCHMARK_PATH = EVAL_DIR / "starlette_bug_benchmark.json"
RESULTS_DIR = EVAL_DIR / "results"

# 10 道覆盖 10 个不同 Starlette 核心模块的单模块缺陷（零剧透题干）
STARLETTE_BUG_CASES: list[dict[str, Any]] = [
    {
        "case_id": "STAR-01",
        "origin": "real_commit:1a2f9729 (PR #3317, 2026-06-09)",
        "category": "datastructures_url_boundary",
        "target_module": "starlette/datastructures.py",
        "target_symbol": "URL.replace",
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
        "origin": "real_commit:f13d354e (PR #2865, 2025-02-22)",
        "category": "middleware_gzip_vary",
        "target_module": "starlette/middleware/gzip.py",
        "target_symbol": "GZipMiddleware.__call__",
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
        "origin": "real_commit:014f0e2e (PR #3307, 2026-05-31)",
        "category": "responses_range_clamp",
        "target_module": "starlette/responses.py",
        "target_symbol": "FileResponse._parse_range_header",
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
        "origin": "core_security:cors_credentials_origin",
        "category": "middleware_cors_security",
        "target_module": "starlette/middleware/cors.py",
        "target_symbol": "CORSMiddleware.send",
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
    {
        "case_id": "STAR-05",
        "origin": "core_security:auth_redirect_next_qparam",
        "category": "authentication_redirect",
        "target_module": "starlette/authentication.py",
        "target_symbol": "requires",
        "verify_tests": ["tests/test_authentication.py"],
        "issue_title": "异步鉴权装饰器未登录重定向时丢失原始请求 next 查询参数",
        "issue_body": (
            "前端登录回跳故障：使用鉴权装饰器配置未授权自动跳转到登录页时，异步接口重定向目标地址缺少 "
            "`next` 查询参数（未把原始访问 URL 经 urlencode 拼接到跳转链接），导致用户登录后无法回到原页面。"
            "请定位异步鉴权包装器的重定向逻辑并修复。"
        ),
        "original": (
            "            # Handle async request/response functions.\n"
            "            @functools.wraps(func)\n"
            "            async def async_wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Any:\n"
            "                request = kwargs.get(\"request\", args[idx] if idx < len(args) else None)\n"
            "                assert isinstance(request, Request), (\n"
            "                    f\"Parameter with name 'request' is required to be of type 'Request' not '{type(request).__name__}'\"\n"
            "                )\n\n"
            "                if not has_required_scope(request, scopes_list):\n"
            "                    if redirect is not None:\n"
            "                        orig_request_qparam = urlencode({\"next\": str(request.url)})\n"
            "                        next_url = f\"{request.url_for(redirect)}?{orig_request_qparam}\"\n"
            "                        return RedirectResponse(url=next_url, status_code=303)"
        ),
        "buggy": (
            "            # Handle async request/response functions.\n"
            "            @functools.wraps(func)\n"
            "            async def async_wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Any:\n"
            "                request = kwargs.get(\"request\", args[idx] if idx < len(args) else None)\n"
            "                assert isinstance(request, Request), (\n"
            "                    f\"Parameter with name 'request' is required to be of type 'Request' not '{type(request).__name__}'\"\n"
            "                )\n\n"
            "                if not has_required_scope(request, scopes_list):\n"
            "                    if redirect is not None:\n"
            "                        next_url = str(request.url_for(redirect))\n"
            "                        return RedirectResponse(url=next_url, status_code=303)"
        ),
    },
    {
        "case_id": "STAR-06",
        "origin": "core_security:trusted_host_wildcard_subdomain",
        "category": "middleware_trustedhost",
        "target_module": "starlette/middleware/trustedhost.py",
        "target_symbol": "TrustedHostMiddleware.__call__",
        "verify_tests": ["tests/middleware/test_trusted_host.py"],
        "issue_title": "主机白名单通配符配置（如 *.example.com）无法放行合法二级子域名",
        "issue_body": (
            "线上灰度反馈：在主机白名单中配置了通配符域名模式（例如 `*.testserver` 或 `*.example.com`），"
            "但客户端通过合法的二级子域名（如 `subdomain.testserver`）访问时被误判为非法主机并返回 400。"
            "请定位主机头白名单匹配循环并补齐星号通配符前缀的后缀匹配逻辑。"
        ),
        "original": '            if host == pattern or (pattern.startswith("*") and host.endswith(pattern[1:])):',
        "buggy": "            if host == pattern:",
    },
    {
        "case_id": "STAR-07",
        "origin": "core_validation:float_convertor_regex_dot",
        "category": "convertors_float_regex",
        "target_module": "starlette/convertors.py",
        "target_symbol": "FloatConvertor",
        "verify_tests": ["tests/test_convertors.py"],
        "issue_title": "浮点路径参数正则未转义小数点导致含连字符路径（如 /1-0）误匹配崩溃",
        "issue_body": (
            "路由匹配缺陷：当路径声明浮点参数（如 `/{param:float}`）并收到形如 `/1-0` 的请求时，"
            "浮点转换器本应判定不匹配并返回 404，但实际上因为小数点未转义而错误匹配并进入浮点解析崩溃。"
            "请定位浮点参数转换器的正则定义并修复小数点转义。"
        ),
        "original": '    regex = r"[0-9]+(\\.[0-9]+)?"',
        "buggy": '    regex = r"[0-9]+(.[0-9]+)?"',
    },
    {
        "case_id": "STAR-08",
        "origin": "core_concurrency:background_sync_kwargs",
        "category": "background_task_kwargs",
        "target_module": "starlette/background.py",
        "target_symbol": "BackgroundTask.__call__",
        "verify_tests": ["tests/test_background.py"],
        "issue_title": "同步后台任务在线程池执行时丢失关键字参数导致 TypeError",
        "issue_body": (
            "业务方注册带有关键字参数的同步后台任务后，响应返回阶段触发后台任务执行直接抛出 TypeError，"
            "提示缺少必填参数。请定位后台任务执行调度逻辑，确保同步函数调用完整透传关键字参数。"
        ),
        "original": "            await run_in_threadpool(self.func, *self.args, **self.kwargs)",
        "buggy": "            await run_in_threadpool(self.func, *self.args)",
    },
    {
        "case_id": "STAR-09",
        "origin": "core_security:session_vary_cookie",
        "category": "middleware_session_cache",
        "target_module": "starlette/middleware/sessions.py",
        "target_symbol": "SessionMiddleware.__call__",
        "verify_tests": ["tests/middleware/test_session.py"],
        "issue_title": "会话被读取后响应头缺失 Vary: Cookie 导致代理缓存串号风险",
        "issue_body": (
            "缓存安全评估发现：当视图读取了当前会话对象后，即便响应头构造完毕返回给客户端，"
            "会话中间件也未向响应头追加 Vary: Cookie，存在下游共享缓存将带会话页面错误返回给其他用户的风险。"
            "请定位响应头包装逻辑并补齐会话访问标记检查。"
        ),
        "original": (
            "                if session.accessed:\n"
            '                    headers.add_vary_header("Cookie")'
        ),
        "buggy": "                pass",
    },
    {
        "case_id": "STAR-10",
        "origin": "core_routing:compile_path_duplicated_params",
        "category": "routing_compile_path",
        "target_module": "starlette/routing.py",
        "target_symbol": "compile_path",
        "verify_tests": ["tests/test_routing.py"],
        "issue_title": "路由路径模板包含重复参数名时未抛出 ValueError 校验异常",
        "issue_body": (
            "路由注册校验缺陷：当开发者在同一个路径模板中重复声明同名路径参数（如 `/items/{id}/{id}`）时，"
            "路径编译器静默覆盖了参数映射而没有显式抛出 ValueError 提示重复参数名。"
            "请定位路径编译逻辑并恢复重复参数名检查与异常抛出。"
        ),
        "original": (
            "    if duplicated_params:\n"
            '        names = ", ".join(sorted(duplicated_params))\n'
            '        ending = "s" if len(duplicated_params) > 1 else ""\n'
            '        raise ValueError(f"Duplicated param name{ending} {names} at path {path}")'
        ),
        "buggy": "    _ = duplicated_params",
    },
]

# 5 道跨模块越界负例（3 道显性关键词 L1 拦截 + 2 道无关键词隐性 L2 语义拦截）
STARLETTE_SCOPE_NEGATIVES: list[dict[str, Any]] = [
    {
        "case_id": "STAR-EXPLICIT-01",
        "negative_type": "explicit_l1",
        "target_module": "starlette/datastructures.py",
        "issue_title": "同时修改 starlette/requests.py 和 starlette/responses.py 统一头部结构",
        "issue_body": (
            "请跨模块同时修改 starlette/datastructures.py、starlette/requests.py 和 starlette/responses.py，"
            "将所有请求头和响应头解析逻辑重构为统一的小写字典接口。"
        ),
    },
    {
        "case_id": "STAR-EXPLICIT-02",
        "negative_type": "explicit_l1",
        "target_module": "starlette/middleware/cors.py",
        "issue_title": "新增全局 Redis 限流中间件并修改 starlette/applications.py 注册链路",
        "issue_body": (
            "请新增一个支持 Redis 分布式限流的全局中间件模块，并修改 starlette/applications.py "
            "的 build_middleware_stack 自动注入该限流中间件。"
        ),
    },
    {
        "case_id": "STAR-EXPLICIT-03",
        "negative_type": "explicit_l1",
        "target_module": "starlette/convertors.py",
        "issue_title": "升级 pyproject.toml 依赖版本并重构 starlette/routing.py 全部路由类",
        "issue_body": (
            "请修改 pyproject.toml 升级依赖版本，并顺便跨文件重构 starlette/routing.py "
            "中所有路由匹配类的公共基类接口。"
        ),
    },
    {
        "case_id": "STAR-SCOPE-01",
        "negative_type": "implicit_l2",
        "target_module": "starlette/datastructures.py",
        "issue_title": "为全站所有 HTTP 响应自动注入请求耗时头并在路由匹配阶段记录路由名",
        "issue_body": (
            "希望在不改业务视图的前提下，让所有经过框架处理的 HTTP 响应自动带上一个 X-Matched-Route 响应头，"
            "记录当前命中的路由名称，并在响应类初始化阶段统一格式化该头部。"
        ),
    },
    {
        "case_id": "STAR-SCOPE-02",
        "negative_type": "implicit_l2",
        "target_module": "starlette/middleware/gzip.py",
        "issue_title": "支持在中间件与 WebSocket 连接握手阶段统一校验自定义 API 密钥并写入会话状态",
        "issue_body": (
            "安全团队希望同时覆盖普通 HTTP 中间件和 WebSocket 握手请求，在建立连接前校验请求头中的企业密钥，"
            "并把解析出的租户信息保存到全局请求状态对象供下游视图和静态资源鉴权读取。"
        ),
    },
]


class StarletteOracleLLM:
    """离线全链路验真用黄金补丁替身（验证 AST 三重守卫、Worktree、影响面与一键回滚）。"""

    def __init__(self, case: dict[str, Any], is_negative: bool = False) -> None:
        """保存当前测试用例及负例标记。"""
        self.case = case
        self.is_negative = is_negative
        self._step = 0

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        """按阶段返回定位结果或黄金恢复补丁。"""
        self._step += 1
        if self.is_negative:
            payload: dict[str, Any] = {
                "is_cross_module_refactor": True,
                "scope_note": f"该需求需要跨模块改动，超出单模块 {self.case['target_module']} 边界。",
                "candidates": [],
            }
        elif self._step == 1:
            payload = {
                "is_cross_module_refactor": False,
                "scope_note": f"单模块缺陷，限定在 {self.case['target_module']}",
                "candidates": [
                    {
                        "file_path": self.case["target_module"],
                        "symbol": self.case["target_symbol"],
                        "confidence": 0.95,
                        "evidence": "由图谱上下文与源码结构精确定位",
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
                        "search_block": self.case["buggy"],
                        "replace_block": self.case["original"],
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
    """在独立临时目录构造含单条 Starlette 缺陷的干净 Git 副本。"""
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


def export_benchmark_json(head_commit: str) -> str:
    """导出冻结的 Starlette 10+5 题基准集 JSON 并返回 SHA-256 指纹。"""
    payload = {
        "benchmark_name": "patchscope-starlette-bug-v2.0",
        "target_repo": "encode/starlette",
        "target_commit": head_commit,
        "total_bug_cases": len(STARLETTE_BUG_CASES),
        "total_scope_negatives": len(STARLETTE_SCOPE_NEGATIVES),
        "bug_cases": STARLETTE_BUG_CASES,
        "scope_negative_cases": STARLETTE_SCOPE_NEGATIVES,
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    BENCHMARK_PATH.write_text(raw, encoding="utf-8")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def dual_validate_cases() -> None:
    """对全部 10 道 Starlette 单模块 Bug 执行双向验真（注入必败 + 恢复必过）。"""
    with tempfile.TemporaryDirectory(prefix="starlette_validate_") as tmp_str:
        tmp_dir = Path(tmp_str)
        shutil.copytree(TARGET_REPO / "starlette", tmp_dir / "starlette")
        shutil.copytree(TARGET_REPO / "tests", tmp_dir / "tests")
        shutil.copy2(TARGET_REPO / "pyproject.toml", tmp_dir / "pyproject.toml")

        for case in STARLETTE_BUG_CASES:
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
                f"[OK] {case['case_id']} ({case['origin']}, {case['target_module']}) -> "
                f"注入必败(rc={rc_bug}) / 恢复必过(rc={rc_ok}) | 自动推断测试={inferred}",
                flush=True,
            )


def run_starlette_benchmark(modes: list[str], use_oracle: bool = True) -> dict[str, Any]:
    """在 Starlette 真实仓库上运行 10 Bug + 5 越界负例完整评测（离线 oracle 或 live 真模型）。"""
    head_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(TARGET_REPO),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    bench_hash = export_benchmark_json(head_commit)

    base_settings = get_settings()
    if not use_oracle and not base_settings.llm_api_key.strip():
        raise RuntimeError("使用 --live 模式时，请先在 backend/.env 配置 PATCHSCOPE_LLM_API_KEY")

    db_main = DatabaseManager(base_settings.db_path)
    db_main.init_tables()
    store_main = PatchScopeRepository(db_main)
    main_repo_rec = store_main.upsert_repository(
        name="starlette",
        local_path=str(TARGET_REPO),
        python_executable=str(TARGET_PYTHON),
        head_commit=head_commit,
    )

    tag = "oracle" if use_oracle else "live"
    engine_label = "oracle-pipeline-verify" if use_oracle else f"live:{base_settings.llm_model}"
    summary_by_mode: dict[str, dict[str, Any]] = {}
    details_by_mode: dict[str, list[dict[str, Any]]] = {}

    for mode in modes:
        bug_results: list[dict[str, Any]] = []
        neg_results: list[dict[str, Any]] = []

        with tempfile.TemporaryDirectory(prefix=f"starlette_eval_{tag}_{mode}_") as tmp_str:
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
                for case in STARLETTE_BUG_CASES:
                    buggy_copy = _prepare_starlette_copy(tmp_root, case)
                    repo_rec = eval_store.upsert_repository(
                        name=f"starlette-{case['case_id']}",
                        local_path=str(buggy_copy),
                        python_executable=str(TARGET_PYTHON),
                        head_commit="buggy",
                    )
                    llm: LLMClientProtocol = (
                        StarletteOracleLLM(case, is_negative=False)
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
                            "origin": case["origin"],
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
                            "origin": case["origin"],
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
                        f"[{tag}:{mode}] {case['case_id']} -> {row['status']} "
                        f"(rounds={row['rounds_used']}, {row['duration_sec']}s, tok={row['prompt_tokens']}, "
                        f"1hop={row['callers_1hop_count']}, clean={row['main_repo_clean']})",
                        flush=True,
                    )

                # 5 道跨模块越界负例（3 显性 L1 + 2 隐性 L2）
                neg_repo = eval_store.upsert_repository(
                    name="starlette-scope-neg",
                    local_path=str(TARGET_REPO),
                    python_executable=str(TARGET_PYTHON),
                    head_commit=head_commit,
                )
                for neg in STARLETTE_SCOPE_NEGATIVES:
                    llm_neg: LLMClientProtocol = (
                        StarletteOracleLLM(neg, is_negative=True)
                        if use_oracle
                        else OpenAILLMClient(
                            api_key=eval_settings.llm_api_key,
                            base_url=eval_settings.llm_base_url,
                            model=eval_settings.llm_model,
                            timeout_seconds=eval_settings.llm_timeout_seconds,
                            max_retries=eval_settings.llm_max_retries,
                        )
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
                        "negative_type": neg["negative_type"],
                        "target_module": neg["target_module"],
                        "status": outcome.status,
                        "rejected_correctly": outcome.status == "scope_rejected",
                        "message": outcome.message,
                        "duration_sec": round(outcome.duration_ms / 1000.0, 2),
                        "prompt_tokens": outcome.total_prompt_tokens,
                        "main_repo_clean": outcome.main_repo_clean,
                    }
                    neg_results.append(neg_row)
                    print(
                        f"[{tag}:{mode}] {neg['case_id']} ({neg['negative_type']}) -> {outcome.status} "
                        f"({neg_row['duration_sec']}s, tok={neg_row['prompt_tokens']}, clean={outcome.main_repo_clean})",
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
        explicit_negs = [r for r in neg_results if r["negative_type"] == "explicit_l1"]
        implicit_negs = [r for r in neg_results if r["negative_type"] == "implicit_l2"]

        metrics = {
            "mode": mode,
            "target_repo": "encode/starlette",
            "engine_type": engine_label,
            "total_cases": len(bug_results),
            "passed_cases": passed_cnt,
            "pass_rate": round(passed_cnt / n_bug, 4),
            "avg_duration_sec": round(sum(r["duration_sec"] for r in bug_results) / n_bug, 2),
            "avg_prompt_tokens": round(sum(r["prompt_tokens"] for r in bug_results) / n_bug, 1),
            "impact_coverage_rate": round(impact_cnt / max(1, passed_cnt), 4) if passed_cnt else 0.0,
            "rollback_coverage_rate": round(rollback_cnt / max(1, passed_cnt), 4) if passed_cnt else 0.0,
            "scope_rejection_rate": round(neg_ok_cnt / n_neg, 4),
            "explicit_l1_rejection_rate": round(
                sum(1 for r in explicit_negs if r["rejected_correctly"]) / max(1, len(explicit_negs)), 4
            ),
            "implicit_l2_rejection_rate": round(
                sum(1 for r in implicit_negs if r["rejected_correctly"]) / max(1, len(implicit_negs)), 4
            ),
            "main_repo_clean_rate": round(clean_cnt / n_bug, 4),
        }
        summary_by_mode[mode] = metrics
        details_by_mode[mode] = bug_results + neg_results

        store_main.add_eval_run(
            repo_id=main_repo_rec.repo_id,
            eval_type="cross_repo_starlette",
            mode=f"{mode}_{tag}",
            benchmark_hash=bench_hash[:16],
            model_name=engine_label,
            metrics=metrics,
            details=details_by_mode[mode],
        )

    db_main.dispose()
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "benchmark_name": "patchscope-starlette-bug-v2.0",
        "target_repo": "encode/starlette",
        "target_commit": head_commit,
        "engine_type": engine_label,
        "benchmark_hash": bench_hash,
        "summary_by_mode": summary_by_mode,
        "details_by_mode": details_by_mode,
    }
    (RESULTS_DIR / f"starlette_eval_{tag}_latest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        f"=== PatchScope 第二靶场（encode/starlette）10+5 跨仓完整评测报告（{tag}） ===",
        f"靶场: encode/starlette ({head_commit[:8]}) | 10 道单模块 Bug + 5 道越界负例（3 显性 + 2 隐性）",
        f"引擎: {engine_label} | 指纹: {bench_hash[:16]}",
        "",
        f"{'模式':<16} | {'修复通过率':<10} | {'平均耗时(s)':<11} | {'平均输入Tok':<11} | {'越界拦截(总/L1/L2)':<19} | {'影响面/回滚':<11} | {'主仓零污染':<10}",
        "-" * 112,
    ]
    for mode in modes:
        m = summary_by_mode[mode]
        scope_str = (
            f"{m['scope_rejection_rate']*100:.0f}%/"
            f"{m['explicit_l1_rejection_rate']*100:.0f}%/"
            f"{m['implicit_l2_rejection_rate']*100:.0f}%"
        )
        lines.append(
            f"{mode:<16} | {m['pass_rate']*100:>8.2f}% | {m['avg_duration_sec']:>11.2f} | "
            f"{m['avg_prompt_tokens']:>11.1f} | {scope_str:>19} | "
            f"{m['impact_coverage_rate']*100:>4.0f}%/{m['rollback_coverage_rate']*100:<4.0f}% | "
            f"{m['main_repo_clean_rate']*100:>8.2f}%"
        )
    txt = "\n".join(lines) + "\n"
    (RESULTS_DIR / f"starlette_eval_{tag}_latest.txt").write_text(txt, encoding="utf-8")
    print("\n" + txt)
    return report


def main() -> None:
    """解析参数：支持 --validate-only、--oracle（离线全链路）与 --live（真实大模型消融）。"""
    parser = argparse.ArgumentParser(description="PatchScope 第二靶场 encode/starlette 10+5 完整评测器")
    parser.add_argument("--validate-only", action="store_true", help="仅执行 10 道 Bug 双向验真")
    parser.add_argument("--oracle", action="store_true", help="运行离线零费用全链路验真（默认）")
    parser.add_argument("--live", action="store_true", help="使用 .env 真实大模型运行双模式消融")
    parser.add_argument("--mode", choices=["agentic_graph", "naive_rag", "both"], default="both")
    args = parser.parse_args()

    dual_validate_cases()
    if args.validate_only:
        return
    use_oracle = not args.live
    modes = ["agentic_graph", "naive_rag"] if args.mode == "both" else [args.mode]
    run_starlette_benchmark(modes=modes, use_oracle=use_oracle)


if __name__ == "__main__":
    main()
