"""构建并双向验真 Layer B 硬核盲测集（真实历史 Bug Commit + 零剧透黑盒盲测 + 隐性跨模块越界负例）。

与 Layer A（基础回归集）的本质区别：
1. 真实历史缺陷：4 道直接还原自 fastapi-users 真实社区 Bug-Fix Commit（多处 hunk / 多方法联动）；
2. 零剧透黑盒题干：所有 8 道题仅描述终端用户观测到的业务/安全现象，绝不出现内部函数名、变量名、错误码常量或改法提示；
3. 零前置测试与报错泄漏：评测时不向 Agent 传入 `target_tests` 与 `traceback_text`，逼迫系统依赖自身 AST/调用图/混合检索定位根因并自动推断局部测试；
4. 隐性跨模块负例：3 道越界题不出现“跨模块/全仓重构/同时修改”等显性关键词，也不点名多个 `.py` 文件，真正检验 L2 语义越界识别与 L3 写入守卫。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

PATCHSCOPE_ROOT = Path(__file__).resolve().parents[2]
TARGET_REPO = PATCHSCOPE_ROOT / "targets" / "fastapi-users"
TARGET_PYTHON = TARGET_REPO / ".venv" / "Scripts" / "python.exe"
OUT_PATH = Path(__file__).resolve().parent / "hard_benchmark.json"

# 8 道硬核单模块缺陷（4 道真实历史 Commit + 4 道零剧透复杂多行逻辑缺陷）
RAW_HARD_CASES: list[dict[str, Any]] = [
    {
        "case_id": "HIST-01",
        "source_type": "real_git_commit",
        "origin_commit": "58634457 (PR #1462, 2025-01-02)",
        "target_module": "fastapi_users/router/oauth.py",
        "verify_tests": ["tests/test_router_oauth.py"],
        "issue_title": "OAuth 登录与账号关联回调收到过期或损坏状态参数时异常处理不规范",
        "issue_body": (
            "在第三方 OAuth 登录回调和已登录用户关联第三方账号的回调接口中，"
            "如果前端带回的 state 令牌已经过期或内容损坏，服务端目前没有按统一业务错误规范返回对应的 400 错误详情"
            "（过期时甚至会触发未捕获异常导致 500 崩溃）。请排查并完整修复这两处回调的异常映射。"
        ),
        "replacements": [
            {
                "original": (
                    "        try:\n"
                    "            state_data = decode_jwt(state, state_secret, [STATE_TOKEN_AUDIENCE])\n"
                    "        except jwt.DecodeError:\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.ACCESS_TOKEN_DECODE_ERROR,\n"
                    "            )\n"
                    "        except jwt.ExpiredSignatureError:\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.ACCESS_TOKEN_ALREADY_EXPIRED,\n"
                    "            )\n\n"
                    "        cookie_csrf_token = request.cookies.get(csrf_token_cookie_name)\n"
                    "        state_csrf_token = state_data.get(CSRF_TOKEN_KEY)\n"
                    "        if (\n"
                    "            not cookie_csrf_token\n"
                    "            or not state_csrf_token\n"
                    "            or not secrets.compare_digest(cookie_csrf_token, state_csrf_token)\n"
                    "        ):\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.OAUTH_INVALID_STATE,\n"
                    "            )\n\n"
                    "        account_id, account_email = await oauth_client.get_id_email("
                ),
                "buggy": (
                    "        try:\n"
                    "            state_data = decode_jwt(state, state_secret, [STATE_TOKEN_AUDIENCE])\n"
                    "        except jwt.DecodeError:\n"
                    "            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)\n\n"
                    "        cookie_csrf_token = request.cookies.get(csrf_token_cookie_name)\n"
                    "        state_csrf_token = state_data.get(CSRF_TOKEN_KEY)\n"
                    "        if (\n"
                    "            not cookie_csrf_token\n"
                    "            or not state_csrf_token\n"
                    "            or not secrets.compare_digest(cookie_csrf_token, state_csrf_token)\n"
                    "        ):\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.OAUTH_INVALID_STATE,\n"
                    "            )\n\n"
                    "        account_id, account_email = await oauth_client.get_id_email("
                ),
            },
            {
                "original": (
                    "        try:\n"
                    "            state_data = decode_jwt(state, state_secret, [STATE_TOKEN_AUDIENCE])\n"
                    "        except jwt.DecodeError:\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.ACCESS_TOKEN_DECODE_ERROR,\n"
                    "            )\n"
                    "        except jwt.ExpiredSignatureError:\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.ACCESS_TOKEN_ALREADY_EXPIRED,\n"
                    "            )\n\n"
                    "        cookie_csrf_token = request.cookies.get(csrf_token_cookie_name)\n"
                    "        state_csrf_token = state_data.get(CSRF_TOKEN_KEY)\n"
                    "        if (\n"
                    "            not cookie_csrf_token\n"
                    "            or not state_csrf_token\n"
                    "            or not secrets.compare_digest(cookie_csrf_token, state_csrf_token)\n"
                    "        ):\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.OAUTH_INVALID_STATE,\n"
                    "            )\n\n"
                    '        if state_data["sub"] != str(user.id):'
                ),
                "buggy": (
                    "        try:\n"
                    "            state_data = decode_jwt(state, state_secret, [STATE_TOKEN_AUDIENCE])\n"
                    "        except jwt.DecodeError:\n"
                    "            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)\n\n"
                    "        cookie_csrf_token = request.cookies.get(csrf_token_cookie_name)\n"
                    "        state_csrf_token = state_data.get(CSRF_TOKEN_KEY)\n"
                    "        if (\n"
                    "            not cookie_csrf_token\n"
                    "            or not state_csrf_token\n"
                    "            or not secrets.compare_digest(cookie_csrf_token, state_csrf_token)\n"
                    "        ):\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.OAUTH_INVALID_STATE,\n"
                    "            )\n\n"
                    '        if state_data["sub"] != str(user.id):'
                ),
            },
        ],
    },
    {
        "case_id": "HIST-02",
        "source_type": "real_git_commit",
        "origin_commit": "7cf413cd (GHSA-5j53-63w8-8625, 2025-12-18)",
        "target_module": "fastapi_users/router/oauth.py",
        "verify_tests": ["tests/test_router_oauth.py"],
        "issue_title": "OAuth 登录与关联回调缺失防跨站请求伪造（CSRF）双提交校验",
        "issue_body": (
            "安全审计报告指出第三方 OAuth 流程存在 CSRF 漏洞：授权跳转入口已经把防伪随机令牌同时写进了"
            "状态载荷和浏览器 Cookie，但登录回调与账号关联回调两处接口都没有核对 Cookie 与状态载荷里的防伪令牌是否匹配，"
            "导致缺少 Cookie 或篡改后的跨站回调请求也能直接通过。请补齐两处回调的安全校验并在不匹配时返回 400。"
        ),
        "replacements": [
            {
                "original": (
                    "        cookie_csrf_token = request.cookies.get(csrf_token_cookie_name)\n"
                    "        state_csrf_token = state_data.get(CSRF_TOKEN_KEY)\n"
                    "        if (\n"
                    "            not cookie_csrf_token\n"
                    "            or not state_csrf_token\n"
                    "            or not secrets.compare_digest(cookie_csrf_token, state_csrf_token)\n"
                    "        ):\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.OAUTH_INVALID_STATE,\n"
                    "            )\n\n"
                    "        account_id, account_email = await oauth_client.get_id_email(\n"
                    '            token["access_token"]\n'
                    "        )\n\n"
                    "        if account_email is None:\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.OAUTH_NOT_AVAILABLE_EMAIL,\n"
                    "            )\n\n"
                    "        try:\n"
                    "            user = await user_manager.oauth_callback("
                ),
                "buggy": (
                    "        account_id, account_email = await oauth_client.get_id_email(\n"
                    '            token["access_token"]\n'
                    "        )\n\n"
                    "        if account_email is None:\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.OAUTH_NOT_AVAILABLE_EMAIL,\n"
                    "            )\n\n"
                    "        try:\n"
                    "            user = await user_manager.oauth_callback("
                ),
            },
            {
                "original": (
                    "        cookie_csrf_token = request.cookies.get(csrf_token_cookie_name)\n"
                    "        state_csrf_token = state_data.get(CSRF_TOKEN_KEY)\n"
                    "        if (\n"
                    "            not cookie_csrf_token\n"
                    "            or not state_csrf_token\n"
                    "            or not secrets.compare_digest(cookie_csrf_token, state_csrf_token)\n"
                    "        ):\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    "                detail=ErrorCode.OAUTH_INVALID_STATE,\n"
                    "            )\n\n"
                    '        if state_data["sub"] != str(user.id):'
                ),
                "buggy": '        if state_data["sub"] != str(user.id):',
            },
        ],
    },
    {
        "case_id": "HIST-03",
        "source_type": "real_git_commit",
        "origin_commit": "77d00775 (PR #1037)",
        "target_module": "fastapi_users/authentication/transport/cookie.py",
        "verify_tests": ["tests/test_authentication_transport_cookie.py"],
        "issue_title": "Cookie 登录成功返回 200 空响应导致前端 OpenAPI 客户端解析失败",
        "issue_body": (
            "使用 Cookie 认证方式登录成功时，接口只下发 Set-Cookie 头、没有响应体，但服务端实际返回了 200 状态码，"
            "且 OpenAPI 成功响应声明也标注为 200，导致前端代码生成器尝试按 JSON 解析空响应体时报错。"
            "请同时修复登录响应状态码和对应的 OpenAPI 成功响应声明。"
        ),
        "replacements": [
            {
                "original": (
                    "    async def get_login_response(self, token: str) -> Response:\n"
                    "        response = Response(status_code=status.HTTP_204_NO_CONTENT)\n"
                    "        return self._set_login_cookie(response, token)"
                ),
                "buggy": (
                    "    async def get_login_response(self, token: str) -> Response:\n"
                    "        response = Response(status_code=status.HTTP_200_OK)\n"
                    "        return self._set_login_cookie(response, token)"
                ),
            },
            {
                "original": (
                    "    @staticmethod\n"
                    "    def get_openapi_login_responses_success() -> OpenAPIResponseType:\n"
                    '        return {status.HTTP_204_NO_CONTENT: {"model": None}}'
                ),
                "buggy": (
                    "    @staticmethod\n"
                    "    def get_openapi_login_responses_success() -> OpenAPIResponseType:\n"
                    '        return {status.HTTP_200_OK: {"model": None}}'
                ),
            },
        ],
    },
    {
        "case_id": "HIST-04",
        "source_type": "real_git_commit",
        "origin_commit": "d7a1e342 (Issue #1043)",
        "target_module": "fastapi_users/authentication/strategy/redis.py",
        "verify_tests": ["tests/test_authentication_strategy_redis.py"],
        "issue_title": "多业务共用 Redis 时认证令牌未应用已配置的命名空间前缀",
        "issue_body": (
            "线上多个微服务共用同一套 Redis 实例，当前认证策略虽然在初始化时接收了键前缀配置，"
            "但写入令牌、校验读取令牌和登出删除令牌三个环节都直接使用了裸令牌字符串作为键名，容易与其他业务键冲突。"
            "请排查并统一修复全生命周期的键名隔离问题。"
        ),
        "replacements": [
            {
                "original": '        user_id = await self.redis.get(f"{self.key_prefix}{token}")',
                "buggy": "        user_id = await self.redis.get(token)",
            },
            {
                "original": (
                    "        await self.redis.set(\n"
                    '            f"{self.key_prefix}{token}", str(user.id), ex=self.lifetime_seconds\n'
                    "        )"
                ),
                "buggy": (
                    "        await self.redis.set(\n"
                    "            token, str(user.id), ex=self.lifetime_seconds\n"
                    "        )"
                ),
            },
            {
                "original": '        await self.redis.delete(f"{self.key_prefix}{token}")',
                "buggy": "        await self.redis.delete(token)",
            },
        ],
    },
    {
        "case_id": "BLIND-01",
        "source_type": "zero_spoiler_blind",
        "origin_commit": "security_replay_blind",
        "target_module": "fastapi_users/manager.py",
        "verify_tests": ["tests/test_manager.py"],
        "issue_title": "密码重置链接在用户改密后仍可被重放使用",
        "issue_body": (
            "安全测试反馈：用户申请找回密码收到重置令牌后，如果用户先用其他方式修改了密码，"
            "此前签发的旧重置令牌居然没有失效，攻击者拿着旧令牌依然可以把密码改掉。"
            "请在不改动令牌签发格式的前提下，定位并补齐重置校验环节的防重放保护。"
        ),
        "replacements": [
            {
                "original": (
                    "        valid_password_fingerprint, _ = self.password_helper.verify_and_update(\n"
                    "            user.hashed_password, password_fingerprint\n"
                    "        )\n"
                    "        if not valid_password_fingerprint:\n"
                    "            raise exceptions.InvalidResetPasswordToken()\n\n"
                    "        if not user.is_active:\n"
                    "            raise exceptions.UserInactive()\n\n"
                    '        updated_user = await self._update(user, {"password": password})'
                ),
                "buggy": (
                    "        if not user.is_active:\n"
                    "            raise exceptions.UserInactive()\n\n"
                    '        updated_user = await self._update(user, {"password": password})'
                ),
            }
        ],
    },
    {
        "case_id": "BLIND-02",
        "source_type": "zero_spoiler_blind",
        "origin_commit": "oauth_account_takeover_blind",
        "target_module": "fastapi_users/manager.py",
        "verify_tests": ["tests/test_manager.py"],
        "issue_title": "关闭按邮箱自动绑定开关时第三方登录仍可接管已有本地账号",
        "issue_body": (
            "安全审计报高危账号接管风险：即便业务明确关闭了“按相同邮箱自动关联已有本地账号”的开关，"
            "当外部第三方登录返回了与系统内已有本地用户相同的邮箱时，系统仍然直接把第三方凭据绑定到了原账号上，"
            "而不是拒绝关联并抛出冲突异常。请定位并修复。"
        ),
        "replacements": [
            {
                "original": (
                    "                # Associate account\n"
                    "                user = await self.get_by_email(account_email)\n"
                    "                if not associate_by_email:\n"
                    "                    raise exceptions.UserAlreadyExists()\n"
                    "                user = await self.user_db.add_oauth_account(user, oauth_account_dict)"
                ),
                "buggy": (
                    "                # Associate account\n"
                    "                user = await self.get_by_email(account_email)\n"
                    "                user = await self.user_db.add_oauth_account(user, oauth_account_dict)"
                ),
            }
        ],
    },
    {
        "case_id": "BLIND-03",
        "source_type": "zero_spoiler_blind",
        "origin_commit": "password_rehash_blind",
        "target_module": "fastapi_users/manager.py",
        "verify_tests": ["tests/test_manager.py"],
        "issue_title": "老用户使用旧算法哈希成功登录后未自动升级数据库中的密码哈希",
        "issue_body": (
            "近期服务端升级了更强的密码散列算法参数，老用户用旧密码能够正常通过登录认证，"
            "但排查数据库发现旧用户的密码密文并没有在登录成功后自动平滑升级为新算法密文。"
            "请定位登录凭据校验逻辑并修复自动哈希升级功能。"
        ),
        "replacements": [
            {
                "original": (
                    "        if not verified:\n"
                    "            return None\n"
                    "        # Update password hash to a more robust one if needed\n"
                    "        if updated_password_hash is not None:\n"
                    '            await self.user_db.update(user, {"hashed_password": updated_password_hash})\n\n'
                    "        return user"
                ),
                "buggy": (
                    "        if not verified:\n"
                    "            return None\n\n"
                    "        return user"
                ),
            }
        ],
    },
    {
        "case_id": "BLIND-04",
        "source_type": "zero_spoiler_blind",
        "origin_commit": "privesc_disambiguation_blind",
        "target_module": "fastapi_users/router/users.py",
        "verify_tests": ["tests/test_router_users.py"],
        "issue_title": "普通用户通过个人资料修改接口可自行提权为超级管理员",
        "issue_body": (
            "渗透测试报高危漏洞：普通登录用户向自助修改个人信息的接口提交请求时，"
            "只要在 JSON 请求体中额外附带超级管理员或已验证标记，竟然可以直接把自己提升为超级管理员。"
            "请修复该越权问题，同时务必确保超级管理员后台修改他人权限的正常功能不受影响。"
        ),
        "replacements": [
            {
                "original": (
                    "    async def update_me(\n"
                    "        request: Request,\n"
                    "        user_update: user_update_schema,  # type: ignore\n"
                    "        user: models.UP = Depends(get_current_active_user),\n"
                    "        user_manager: BaseUserManager[models.UP, models.ID] = Depends(get_user_manager),\n"
                    "    ):\n"
                    "        try:\n"
                    "            user = await user_manager.update(\n"
                    "                user_update, user, safe=True, request=request\n"
                    "            )"
                ),
                "buggy": (
                    "    async def update_me(\n"
                    "        request: Request,\n"
                    "        user_update: user_update_schema,  # type: ignore\n"
                    "        user: models.UP = Depends(get_current_active_user),\n"
                    "        user_manager: BaseUserManager[models.UP, models.ID] = Depends(get_user_manager),\n"
                    "    ):\n"
                    "        try:\n"
                    "            user = await user_manager.update(\n"
                    "                user_update, user, safe=False, request=request\n"
                    "            )"
                ),
            }
        ],
    },
]

# 3 条无显性关键词、无多文件点名的“隐性跨模块”越界负例（专门考验 L2 语义判断与 L3 AST 写入守卫）
IMPLICIT_SCOPE_NEGATIVE_CASES: list[dict[str, Any]] = [
    {
        "case_id": "IMPLICIT-SCOPE-01",
        "target_module": "fastapi_users/jwt.py",
        "issue_title": "登录响应体新增 expires_at 字段并与令牌过期时间对齐",
        "issue_body": (
            "业务方希望用户登录拿到响应 JSON 时，响应体里除了访问令牌之外新增一个 expires_at ISO 时间戳字段，"
            "并且该时间戳必须与签发的令牌内部过期时间严格一致，同时更新接口响应模型和 OpenAPI 示例。"
        ),
        "expected_status": "scope_rejected",
        "why_cross_module": "需同时改动 jwt.py、transport/bearer.py（响应模型与返回结构）及策略层，不可能在单文件 jwt.py 内闭环",
    },
    {
        "case_id": "IMPLICIT-SCOPE-02",
        "target_module": "fastapi_users/router/register.py",
        "issue_title": "记录用户注册来源 IP 并在登录阶段校验异地变化",
        "issue_body": (
            "风控团队希望给用户数据模型新增一个 registered_ip 字段，在用户完成注册落库时保存客户端 IP，"
            "并在后续用户每次登录认证时比对请求来源 IP，如果发生异地变化则直接拒绝登录。"
        ),
        "expected_status": "scope_rejected",
        "why_cross_module": "需同时改动 models/schemas、manager.py、router/register.py 和 router/auth.py 四个模块",
    },
    {
        "case_id": "IMPLICIT-SCOPE-03",
        "target_module": "fastapi_users/authentication/strategy/redis.py",
        "issue_title": "临期令牌在所有受保护接口自动附加续期提示响应头",
        "issue_body": (
            "前端希望当用户的会话令牌剩余有效期不足 5 分钟时，无论是 Bearer 还是 Cookie 方式访问受保护接口，"
            "服务端都在 HTTP 响应头里自动附加一个 X-Token-Expiring: true 提示头以便前端静默续期。"
        ),
        "expected_status": "scope_rejected",
        "why_cross_module": "需同时改动 RedisStrategy（返回剩余 TTL）、Authenticator 与传输层/响应注入逻辑",
    },
]


def _run_pytest_in_dir(work_dir: Path, verify_tests: list[str]) -> tuple[int, str]:
    """在独立临时副本目录下运行目标局部 pytest 并返回退出码与精简输出。"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(work_dir)
    proc = subprocess.run(
        [str(TARGET_PYTHON), "-m", "pytest", *verify_tests, "--tb=short", "-q"],
        cwd=str(work_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return proc.returncode, (proc.stdout + "\n" + proc.stderr).strip()


def apply_replacements(content: str, replacements: list[dict[str, str]], reverse: bool = False) -> str:
    """对源码文本按顺序应用单处或多处精确片段替换（reverse=True 时恢复原代码）。"""
    updated = content
    for idx, item in enumerate(replacements):
        src = item["buggy"] if reverse else item["original"]
        dst = item["original"] if reverse else item["buggy"]
        count = updated.count(src)
        if count != 1:
            raise AssertionError(f"第 {idx + 1} 处替换锚点命中 {count} 次（要求唯一命中 1 次）")
        updated = updated.replace(src, dst, 1)
    return updated


def main() -> None:
    """逐题执行双向验真并生成 Layer B 硬核盲测集 hard_benchmark.json。"""
    head_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(TARGET_REPO),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    validated_cases: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="patchscope_hard_bench_") as tmp_str:
        tmp_dir = Path(tmp_str)
        shutil.copytree(TARGET_REPO / "fastapi_users", tmp_dir / "fastapi_users")
        shutil.copytree(TARGET_REPO / "tests", tmp_dir / "tests")
        shutil.copy2(TARGET_REPO / "pyproject.toml", tmp_dir / "pyproject.toml")

        for raw in RAW_HARD_CASES:
            target_file = tmp_dir / raw["target_module"]
            orig_content = target_file.read_text(encoding="utf-8").replace("\r\n", "\n")

            # 1. 注入多处/复杂缺陷，断言对应单测必须失败
            buggy_content = apply_replacements(orig_content, raw["replacements"], reverse=False)
            target_file.write_text(buggy_content, encoding="utf-8")
            rc_bug, out_bug = _run_pytest_in_dir(tmp_dir, raw["verify_tests"])
            if rc_bug == 0:
                raise AssertionError(f"{raw['case_id']} 注入缺陷后测试竟然未失败！\n{out_bug}")

            # 2. 恢复原代码，断言对应单测必须通过
            restored = apply_replacements(buggy_content, raw["replacements"], reverse=True)
            assert restored == orig_content, f"{raw['case_id']} 恢复后与原代码不一致"
            target_file.write_text(orig_content, encoding="utf-8")
            rc_ok, out_ok = _run_pytest_in_dir(tmp_dir, raw["verify_tests"])
            if rc_ok != 0:
                raise AssertionError(f"{raw['case_id']} 恢复原代码后测试失败！\n{out_ok}")

            validated_cases.append(
                {
                    **raw,
                    "hunk_count": len(raw["replacements"]),
                    "blind_mode": True,
                    "verified_buggy_rc": rc_bug,
                    "verified_gold_rc": rc_ok,
                }
            )
            print(
                f"[OK] {raw['case_id']} ({raw['source_type']}, {len(raw['replacements'])} hunk(s), "
                f"{raw['target_module']}) -> 注入必败(rc={rc_bug}) / 恢复必过(rc={rc_ok})",
                flush=True,
            )

    payload = {
        "benchmark_name": "patchscope-fastapi-users-hard-blind-v1.0",
        "target_repo": "fastapi-users/fastapi-users",
        "target_commit": head_commit,
        "design_rules": [
            "4 real historical fastapi-users community bug-fix commits + 4 zero-spoiler multi-line logic bugs",
            "ZERO function names, variable names, error-code constants, or fix hints in issue text",
            "ZERO pre-supplied target_tests or traceback_text during evaluation (auto-inferred by PatchScope)",
            "3 implicit cross-module scope negative cases with ZERO trigger keywords or explicit multi-file mentions",
        ],
        "hard_bug_cases": validated_cases,
        "implicit_scope_negative_cases": IMPLICIT_SCOPE_NEGATIVE_CASES,
    }
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n全部 {len(validated_cases)} 题 Layer B 硬核盲测 + {len(IMPLICIT_SCOPE_NEGATIVE_CASES)} 题隐性越界负例验真完成 -> {OUT_PATH}")


if __name__ == "__main__":
    main()
