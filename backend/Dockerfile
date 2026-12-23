# PatchScope 后端容器镜像（Python 3.10 + Git Worktree + LSP + 靶场测试依赖）
FROM python:3.10-slim

ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATCHSCOPE_DATA_DIR=/data \
    PATCHSCOPE_DB_PATH=/data/patchscope.db \
    PATCHSCOPE_ARTIFACTS_DIR=/data/artifacts \
    PATCHSCOPE_WORKTREE_ROOT=/data/worktrees

WORKDIR /app

# 安装 git（用于 git worktree 隔离回归）与 curl（用于容器健康检查），并放行挂载目录安全校验
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*' \
    && git config --system user.email "patchscope@container.local" \
    && git config --system user.name "PatchScope Container"

# 先复制项目清单以充分利用 Docker 分层缓存
COPY pyproject.toml ./
COPY app ./app
COPY tests ./tests

# 安装 PatchScope 后端全部依赖，并预装 fastapi-users 靶场运行局部 pytest 所需的轻量化依赖
RUN pip install --index-url "${PIP_INDEX_URL}" -e ".[dev]" \
    && pip install --index-url "${PIP_INDEX_URL}" \
       "pyjwt[crypto]>=2.8.0" \
       "pwdlib[argon2,bcrypt]>=0.2.0" \
       "makefun>=1.15.0" \
       "email-validator>=2.1.0" \
       "python-multipart>=0.0.9" \
       "asgi-lifespan>=2.1.0" \
       "httpx-oauth>=0.15.0" \
       "redis>=5.0.0" \
       "fakeredis>=2.23.0" \
       "aiosqlite>=0.20.0" \
       "pytest-mock>=3.14.0"

RUN mkdir -p /data/artifacts /data/worktrees /data/lsp_cache /targets

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=5 \
    CMD curl -fsS http://127.0.0.1:8000/api/v1/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
