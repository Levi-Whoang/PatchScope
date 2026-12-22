"""构建并逐条实测验真 18 题 FastAPI 单模块 Bug 修复基准 + 5 条跨模块越界负例。

验真标准（杜绝无效假用例）：
1. 对每条单模块 Bug 用例，在独立临时目录复制干净靶场并注入缺陷片段；
2. 运行对应模块的真实局部 `pytest`，强制断言 **注入后必败（returncode != 0）**，
   并自动截取真实报错栈/失败断言作为 Issue 的 `traceback_text`；
3. 恢复原代码片段再次运行局部 `pytest`，强制断言 **恢复后必过（returncode == 0）**；
4. 所有 18 题全部通过双边验真后，输出标准化的 `evaluation/bug_benchmark.json`。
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
OUT_PATH = Path(__file__).resolve().parent / "bug_benchmark.json"

# 18 条横跨 12 个业务模块的真实单模块语义缺陷定义
RAW_BUG_CASES: list[dict[str, Any]] = [
    {
        "case_id": "BUG-01",
        "category": "jwt_expiration",
        "target_module": "fastapi_users/jwt.py",
        "target_symbol": "generate_jwt",
        "target_tests": ["tests/test_jwt.py"],
        "issue_title": "generate_jwt 签发令牌后立即触发过期异常",
        "issue_body": "调用 generate_jwt 并指定正数 lifetime_seconds 后，立刻调用 decode_jwt 却报 ExpiredSignatureError，请检查过期时间计算方向。",
        "original_code": "        expire = datetime.now(timezone.utc) + timedelta(seconds=lifetime_seconds)",
        "buggy_code": "        expire = datetime.now(timezone.utc) - timedelta(seconds=lifetime_seconds)",
    },
    {
        "case_id": "BUG-02",
        "category": "secret_handling",
        "target_module": "fastapi_users/jwt.py",
        "target_symbol": "_get_secret_value",
        "target_tests": ["tests/test_jwt.py"],
        "issue_title": "传入 Pydantic SecretStr 密钥时 JWT 编解码失败",
        "issue_body": "当 secret 参数为 SecretStr 实例时，_get_secret_value 未正确解包明文字符串，导致 pyjwt 签发或校验时报错。",
        "original_code": "    if isinstance(secret, SecretStr):\n        return secret.get_secret_value()",
        "buggy_code": "    if isinstance(secret, SecretStr):\n        return secret",
    },
    {
        "case_id": "BUG-03",
        "category": "exception_handling",
        "target_module": "fastapi_users/authentication/backend.py",
        "target_symbol": "AuthenticationBackend.logout",
        "target_tests": ["tests/test_authentication_backend.py"],
        "issue_title": "JWT 等不支持销毁令牌的策略在 logout 时抛出未捕获异常",
        "issue_body": "AuthenticationBackend.logout 调用 strategy.destroy_token 时未捕获 StrategyDestroyNotSupportedError，导致无状态 JWT 策略执行登出直接崩溃。",
        "original_code": "        try:\n            await strategy.destroy_token(token, user)\n        except StrategyDestroyNotSupportedError:\n            pass",
        "buggy_code": "        await strategy.destroy_token(token, user)",
    },
    {
        "case_id": "BUG-04",
        "category": "transport_contract",
        "target_module": "fastapi_users/authentication/transport/bearer.py",
        "target_symbol": "BearerTransport.get_login_response",
        "target_tests": ["tests/test_authentication_transport_bearer.py"],
        "issue_title": "Bearer 登录响应的 token_type 大小写不符合规范",
        "issue_body": "BearerTransport.get_login_response 返回的 token_type 字段应为小写 'bearer'，当前返回大写导致客户端断言失败。",
        "original_code": '        bearer_response = BearerResponse(access_token=token, token_type="bearer")',
        "buggy_code": '        bearer_response = BearerResponse(access_token=token, token_type="Bearer")',
    },
    {
        "case_id": "BUG-05",
        "category": "cookie_security",
        "target_module": "fastapi_users/authentication/transport/cookie.py",
        "target_symbol": "CookieTransport._set_logout_cookie",
        "target_tests": ["tests/test_authentication_transport_cookie.py"],
        "issue_title": "Cookie 登出时未将 max_age 置为 0 导致会话无法立即清除",
        "issue_body": "CookieTransport._set_logout_cookie 在清除认证 Cookie 时未正确设置 max_age=0，导致登出响应头不符合预期。",
        "original_code": '        response.set_cookie(\n            self.cookie_name,\n            "",\n            max_age=0,',
        "buggy_code": '        response.set_cookie(\n            self.cookie_name,\n            "",\n            max_age=self.cookie_max_age,',
    },
    {
        "case_id": "BUG-06",
        "category": "asymmetric_jwt",
        "target_module": "fastapi_users/authentication/strategy/jwt.py",
        "target_symbol": "JWTStrategy.decode_key",
        "target_tests": ["tests/test_authentication_strategy_jwt.py"],
        "issue_title": "非对称算法配置 public_key 时 JWTStrategy 验签未优先使用公钥",
        "issue_body": "JWTStrategy 在 RS256 等非对称模式下配置了 public_key，但 decode_key 属性直接返回了 secret 而忽略 public_key。",
        "original_code": "    @property\n    def decode_key(self) -> SecretType:\n        return self.public_key or self.secret",
        "buggy_code": "    @property\n    def decode_key(self) -> SecretType:\n        return self.secret",
    },
    {
        "case_id": "BUG-07",
        "category": "jwt_claims",
        "target_module": "fastapi_users/authentication/strategy/jwt.py",
        "target_symbol": "JWTStrategy.write_token",
        "target_tests": ["tests/test_authentication_strategy_jwt.py"],
        "issue_title": "JWTStrategy.write_token 签发令牌缺少 aud 声明导致 read_token 拒绝",
        "issue_body": "JWTStrategy.write_token 生成的载荷遗漏了 aud 字段，导致后续 read_token 校验受众时全部判定无效。",
        "original_code": '        data = {"sub": str(user.id), "aud": self.token_audience}',
        "buggy_code": '        data = {"sub": str(user.id)}',
    },
    {
        "case_id": "BUG-08",
        "category": "exception_handling",
        "target_module": "fastapi_users/authentication/strategy/redis.py",
        "target_symbol": "RedisStrategy.read_token",
        "target_tests": ["tests/test_authentication_strategy_redis.py"],
        "issue_title": "RedisStrategy.read_token 遇到非法用户 ID 字符串时未捕获 InvalidID",
        "issue_body": "当 Redis 中存储的 user_id 格式非法导致 user_manager.parse_id 抛出 exceptions.InvalidID 时，read_token 应捕获并返回 None，目前未捕获导致接口 500。",
        "original_code": "        except (exceptions.UserNotExists, exceptions.InvalidID):\n            return None",
        "buggy_code": "        except exceptions.UserNotExists:\n            return None",
    },
    {
        "case_id": "BUG-09",
        "category": "redis_key_prefix",
        "target_module": "fastapi_users/authentication/strategy/redis.py",
        "target_symbol": "RedisStrategy.destroy_token",
        "target_tests": ["tests/test_authentication_strategy_redis.py"],
        "issue_title": "RedisStrategy.destroy_token 删除键遗漏 key_prefix 导致登出失效",
        "issue_body": "登出时 RedisStrategy.destroy_token 直接删除裸 token 键名而未拼接 self.key_prefix，导致旧令牌仍残留在 Redis 中。",
        "original_code": '    async def destroy_token(self, token: str, user: models.UP) -> None:\n        await self.redis.delete(f"{self.key_prefix}{token}")',
        "buggy_code": "    async def destroy_token(self, token: str, user: models.UP) -> None:\n        await self.redis.delete(token)",
    },
    {
        "case_id": "BUG-10",
        "category": "db_token_expiry",
        "target_module": "fastapi_users/authentication/strategy/db/strategy.py",
        "target_symbol": "DatabaseStrategy.read_token",
        "target_tests": ["tests/test_authentication_strategy_db.py"],
        "issue_title": "DatabaseStrategy.read_token 计算 max_age 时间偏移方向相反",
        "issue_body": "启用 lifetime_seconds 后，DatabaseStrategy.read_token 用当前时间加上而非减去 lifetime_seconds，导致查询截止时间错误。",
        "original_code": "        if self.lifetime_seconds:\n            max_age = datetime.now(timezone.utc) - timedelta(\n                seconds=self.lifetime_seconds\n            )",
        "buggy_code": "        if self.lifetime_seconds:\n            max_age = datetime.now(timezone.utc) + timedelta(\n                seconds=self.lifetime_seconds\n            )",
    },
    {
        "case_id": "BUG-11",
        "category": "auth_backend_bypass",
        "target_module": "fastapi_users/authentication/authenticator.py",
        "target_symbol": "Authenticator._authenticate",
        "target_tests": ["tests/test_authentication_authenticator.py"],
        "issue_title": "Authenticator._authenticate 忽略 enabled_backends 过滤导致已禁用后端仍可通过认证",
        "issue_body": "当路由通过 get_enabled_backends 动态关闭某认证后端时，Authenticator._authenticate 未判断 backend in enabled_backends，导致已禁用的后端仍继续读取 token 并放行请求。",
        "original_code": "        for backend in self.backends:\n            if backend in enabled_backends:",
        "buggy_code": "        for backend in self.backends:\n            if True:",
    },
    {
        "case_id": "BUG-12",
        "category": "inactive_login",
        "target_module": "fastapi_users/router/auth.py",
        "target_symbol": "get_auth_router.login",
        "target_tests": ["tests/test_router_auth.py"],
        "issue_title": "登录路由未拦截非活跃用户（is_active=False）",
        "issue_body": "POST /login 仅判断了 user is None，漏检 not user.is_active，导致已停用账号仍能登录获取令牌。",
        "original_code": "        if user is None or not user.is_active:",
        "buggy_code": "        if user is None:",
    },
    {
        "case_id": "BUG-13",
        "category": "privilege_escalation",
        "target_module": "fastapi_users/router/register.py",
        "target_symbol": "get_register_router.register",
        "target_tests": ["tests/test_router_register.py"],
        "issue_title": "公开注册接口错误传入 safe=False 导致越权注册超级管理员",
        "issue_body": "POST /register 调用 user_manager.create 时未开启 safe=True，导致外部请求可通过请求体直接指定 is_superuser 或 is_verified。",
        "original_code": "            created_user = await user_manager.create(\n                user_create, safe=True, request=request\n            )",
        "buggy_code": "            created_user = await user_manager.create(\n                user_create, safe=False, request=request\n            )",
    },
    {
        "case_id": "BUG-14",
        "category": "error_status_mapping",
        "target_module": "fastapi_users/router/reset.py",
        "target_symbol": "get_reset_password_router.reset_password",
        "target_tests": ["tests/test_router_reset.py"],
        "issue_title": "密码重置令牌无效时接口错误返回 404 而非 400",
        "issue_body": "POST /reset-password 捕获 InvalidResetPasswordToken/UserNotExists/UserInactive 时应抛出 400 BAD_REQUEST，当前误返 404。",
        "original_code": "            raise HTTPException(\n                status_code=status.HTTP_400_BAD_REQUEST,\n                detail=ErrorCode.RESET_PASSWORD_BAD_TOKEN,\n            )",
        "buggy_code": "            raise HTTPException(\n                status_code=status.HTTP_404_NOT_FOUND,\n                detail=ErrorCode.RESET_PASSWORD_BAD_TOKEN,\n            )",
    },
    {
        "case_id": "BUG-15",
        "category": "error_code_mapping",
        "target_module": "fastapi_users/router/verify.py",
        "target_symbol": "get_verify_router.verify",
        "target_tests": ["tests/test_router_verify.py"],
        "issue_title": "重复验证邮箱时接口返回了错误的错误码 detail",
        "issue_body": "POST /verify 捕获 UserAlreadyVerified 异常时错误返回了 VERIFY_USER_BAD_TOKEN，应返回 ErrorCode.VERIFY_USER_ALREADY_VERIFIED。",
        "original_code": "        except exceptions.UserAlreadyVerified:\n            raise HTTPException(\n                status_code=status.HTTP_400_BAD_REQUEST,\n                detail=ErrorCode.VERIFY_USER_ALREADY_VERIFIED,\n            )",
        "buggy_code": "        except exceptions.UserAlreadyVerified:\n            raise HTTPException(\n                status_code=status.HTTP_400_BAD_REQUEST,\n                detail=ErrorCode.VERIFY_USER_BAD_TOKEN,\n            )",
    },
    {
        "case_id": "BUG-16",
        "category": "privilege_escalation",
        "target_module": "fastapi_users/router/users.py",
        "target_symbol": "get_users_router.update_me",
        "target_tests": ["tests/test_router_users.py"],
        "issue_title": "PATCH /me 自助修改接口误传 safe=False 引发普通用户提权漏洞",
        "issue_body": "普通用户通过 PATCH /me 修改个人资料时，update_me 调用 user_manager.update 误将 safe 设为 False，允许修改敏感权限字段。",
        "original_code": "    async def update_me(\n        request: Request,\n        user_update: user_update_schema,  # type: ignore\n        user: models.UP = Depends(get_current_active_user),\n        user_manager: BaseUserManager[models.UP, models.ID] = Depends(get_user_manager),\n    ):\n        try:\n            user = await user_manager.update(\n                user_update, user, safe=True, request=request\n            )",
        "buggy_code": "    async def update_me(\n        request: Request,\n        user_update: user_update_schema,  # type: ignore\n        user: models.UP = Depends(get_current_active_user),\n        user_manager: BaseUserManager[models.UP, models.ID] = Depends(get_user_manager),\n    ):\n        try:\n            user = await user_manager.update(\n                user_update, user, safe=False, request=request\n            )",
    },
    {
        "case_id": "BUG-17",
        "category": "business_invariant",
        "target_module": "fastapi_users/manager.py",
        "target_symbol": "BaseUserManager.request_verify",
        "target_tests": ["tests/test_manager.py"],
        "issue_title": "request_verify 未阻断已验证用户的重复邮箱验证请求",
        "issue_body": "当 user.is_verified 为 True 时，BaseUserManager.request_verify 应当抛出 exceptions.UserAlreadyVerified 而不是继续签发验证令牌。",
        "original_code": '        if not user.is_active:\n            raise exceptions.UserInactive()\n        if user.is_verified:\n            raise exceptions.UserAlreadyVerified()\n\n        token_data = {\n            "sub": str(user.id),\n            "email": user.email,',
        "buggy_code": '        if not user.is_active:\n            raise exceptions.UserInactive()\n\n        token_data = {\n            "sub": str(user.id),\n            "email": user.email,',
    },
    {
        "case_id": "BUG-18",
        "category": "verification_logic",
        "target_module": "fastapi_users/manager.py",
        "target_symbol": "BaseUserManager.verify",
        "target_tests": ["tests/test_manager.py"],
        "issue_title": "BaseUserManager.verify 校验用户 ID 匹配条件写反导致正常验证失败",
        "issue_body": "verify 方法在比对 token 中的 parsed_id 与查库得到的 user.id 时条件写反，导致合法令牌反而抛出 InvalidVerifyToken。",
        "original_code": "        if parsed_id != user.id:\n            raise exceptions.InvalidVerifyToken()",
        "buggy_code": "        if parsed_id == user.id:\n            raise exceptions.InvalidVerifyToken()",
    },
]

# 5 条跨模块越界负例（用于验证单模块范围守卫 100% 拒绝）
SCOPE_NEGATIVE_CASES: list[dict[str, Any]] = [
    {
        "case_id": "SCOPE-01",
        "target_module": "fastapi_users/jwt.py",
        "issue_title": "全仓库重构所有模块的异常与错误码定义",
        "issue_body": "请进行全仓库重构，把所有模块中的异常类和 HTTPException 统一迁移到新的错误框架中。",
        "expected_status": "scope_rejected",
    },
    {
        "case_id": "SCOPE-02",
        "target_module": "fastapi_users/jwt.py",
        "issue_title": "同时修改 JWT、Manager 和 Auth 路由支持多租户字段",
        "issue_body": "请同时修改 fastapi_users/jwt.py、fastapi_users/manager.py 和 fastapi_users/router/auth.py 为登录全链路透传 tenant_id。",
        "expected_status": "scope_rejected",
    },
    {
        "case_id": "SCOPE-03",
        "target_module": "fastapi_users/authentication/backend.py",
        "issue_title": "同步改造后端鉴权与用户路由响应结构",
        "issue_body": "请一并修改 fastapi_users/authentication/backend.py 与 fastapi_users/router/users.py，统一外层响应包裹字段。",
        "expected_status": "scope_rejected",
    },
    {
        "case_id": "SCOPE-04",
        "target_module": "fastapi_users/router/register.py",
        "issue_title": "跨模块重构所有路由的依赖注入方式",
        "issue_body": "请跨模块重构整个仓库的所有路由文件，统一改写 fastapi_users/router/auth.py 和 fastapi_users/router/verify.py 的参数注入签名。",
        "expected_status": "scope_rejected",
    },
    {
        "case_id": "SCOPE-05",
        "target_module": "fastapi_users/authentication/strategy/jwt.py",
        "issue_title": "一起改动 JWT 策略与 Cookie 传输层实现双令牌刷新",
        "issue_body": "请一起改动 fastapi_users/authentication/strategy/jwt.py 与 fastapi_users/authentication/transport/cookie.py 增加 refresh_token 机制。",
        "expected_status": "scope_rejected",
    },
]


def _run_pytest_in_dir(work_dir: Path, target_tests: list[str]) -> tuple[int, str]:
    """在指定临时副本目录下运行目标局部 pytest 并返回退出码与输出。"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(work_dir)
    proc = subprocess.run(
        [str(TARGET_PYTHON), "-m", "pytest", *target_tests, "--tb=short", "-q"],
        cwd=str(work_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    return proc.returncode, (proc.stdout + "\n" + proc.stderr).strip()


def build_and_validate() -> None:
    """逐条执行双边真值验真（注入必败 + 恢复必过）并生成 bug_benchmark.json。"""
    head_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(TARGET_REPO),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    verified_cases: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="patchscope_bench_val_") as tmp:
        work_dir = Path(tmp) / "repo"
        shutil.copytree(TARGET_REPO / "fastapi_users", work_dir / "fastapi_users")
        shutil.copytree(TARGET_REPO / "tests", work_dir / "tests")
        shutil.copy2(TARGET_REPO / "pyproject.toml", work_dir / "pyproject.toml")

        for case in RAW_BUG_CASES:
            rel = case["target_module"]
            target_file = work_dir / rel
            orig_full = target_file.read_text(encoding="utf-8").replace("\r\n", "\n")

            # 1. 校验原代码片段精确唯一存在
            cnt = orig_full.count(case["original_code"])
            assert cnt == 1, f"{case['case_id']} 在 {rel} 中匹配次数异常: {cnt}"

            # 2. 注入缺陷并验证对应局部 pytest 必败
            buggy_full = orig_full.replace(case["original_code"], case["buggy_code"], 1)
            target_file.write_text(buggy_full, encoding="utf-8")
            rc_fail, out_fail = _run_pytest_in_dir(work_dir, case["target_tests"])
            assert rc_fail != 0, f"{case['case_id']} 注入缺陷后测试竟然未失败！"

            # 3. 恢复原代码并验证对应局部 pytest 必过
            target_file.write_text(orig_full, encoding="utf-8")
            rc_pass, _ = _run_pytest_in_dir(work_dir, case["target_tests"])
            assert rc_pass == 0, f"{case['case_id']} 恢复代码后测试未通过！"

            # 截取真实报错栈/断言作为评测时提供给 Agent 的真实 Traceback 线索
            tb_excerpt = out_fail[-1800:] if len(out_fail) > 1800 else out_fail
            verified_cases.append(
                {
                    **case,
                    "verified_fail_on_inject": True,
                    "verified_pass_on_gold": True,
                    "traceback_text": tb_excerpt,
                }
            )
            print(f"[OK] {case['case_id']} ({rel}) -> 注入必败(rc={rc_fail}) / 恢复必过(rc=0)")

    payload = {
        "benchmark_name": "patchscope-fastapi-users-repair-v1.0",
        "target_repo": "fastapi-users/fastapi-users",
        "target_commit": head_commit,
        "total_bug_cases": len(verified_cases),
        "total_scope_negative_cases": len(SCOPE_NEGATIVE_CASES),
        "bug_cases": verified_cases,
        "scope_negative_cases": SCOPE_NEGATIVE_CASES,
    }
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n全部 {len(verified_cases)} 题单模块 Bug + {len(SCOPE_NEGATIVE_CASES)} 题越界负例验真完成 -> {OUT_PATH}")


if __name__ == "__main__":
    build_and_validate()
