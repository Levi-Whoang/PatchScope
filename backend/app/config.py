"""PatchScope 全局强类型配置模块。

负责从环境变量与本地 .env 文件加载大模型接口、SQLite 数据库、
LSP 服务、检索策略与修复安全边界配置，并在初始化时准备本地运行目录。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """PatchScope 应用级配置模型。

    所有配置均支持通过 `PATCHSCOPE_` 前缀环境变量覆盖，
    确保敏感凭证不硬编码在源代码仓库中。
    """

    # 配置文件加载约定：自动读取当前工作目录下的 .env 文件，忽略未定义的多余键
    model_config = SettingsConfigDict(
        env_prefix="PATCHSCOPE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ===== 大模型客户端配置 =====
    llm_base_url: str = Field(
        default="https://api.deepseek.com/v1",
        description="兼容 OpenAI 协议的大模型 API 基础地址",
    )
    llm_api_key: str = Field(
        default="",
        description="大模型 API 密钥（仅在真实调用阶段校验非空，严禁写入日志）",
    )
    llm_model: str = Field(
        default="deepseek-chat",
        description="默认用于定位与补丁规划的代码模型名称",
    )
    llm_timeout_seconds: float = Field(
        default=30.0,
        ge=1.0,
        description="单次大模型 API 请求超时时间（秒）",
    )
    llm_max_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="遇到限流或服务端临时故障时的最大指数退避重试次数",
    )

    # ===== 本地存储与隔离目录配置 =====
    data_dir: Path = Field(
        default=Path(".patchscope_data"),
        description="本地运行时数据根目录",
    )
    db_path: Path = Field(
        default=Path(".patchscope_data/patchscope.db"),
        description="SQLite WAL 数据库文件路径",
    )
    artifacts_dir: Path = Field(
        default=Path(".patchscope_data/artifacts"),
        description="正向/反向补丁与影响面报告产物落盘目录",
    )
    worktree_root: Path = Field(
        default=Path(".patchscope_data/worktrees"),
        description="git worktree 隔离工作区临时根目录",
    )

    # ===== L1 仓库理解与 LSP 配置 =====
    lsp_command: str = Field(
        default="jedi-language-server",
        description="LSP 语言服务器启动命令（默认纯 Python 的 jedi-language-server）",
    )
    lsp_timeout_seconds: float = Field(
        default=5.0,
        ge=0.5,
        description="单次 LSP JSON-RPC 请求超时上限（秒）",
    )
    enable_dense_embedding: bool = Field(
        default=False,
        description="是否启用本地 Sentence-Transformers 语义向量通道（关闭时自动走轻量 TF-IDF/词向量 + BM25 混合）",
    )
    embedding_model: str = Field(
        default="BAAI/bge-small-zh-v1.5",
        description="本地语义向量模型名称",
    )

    # ===== L2/L3 上下文预算与安全隔离约束 =====
    max_context_tokens: int = Field(
        default=12000,
        ge=1000,
        description="单次定位或补丁规划允许组装的最大上下文 Token 预算",
    )
    max_repair_rounds: int = Field(
        default=3,
        ge=1,
        le=5,
        description="局部测试失败后的最大有界自修复轮次",
    )
    pytest_timeout_seconds: int = Field(
        default=60,
        ge=5,
        description="单次隔离工作区运行 pytest 的超时时间（秒）",
    )

    def ensure_runtime_dirs(self) -> None:
        """确保数据库、产物目录与隔离工作区根目录均已存在。

        参数:
            无
        返回值:
            None
        """
        # 逐个创建必须的本地目录，parents=True 支持递归建目录，exist_ok=True 保证幂等
        for directory in (
            self.data_dir,
            self.db_path.parent,
            self.artifacts_dir,
            self.worktree_root,
        ):
            directory.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取进程内缓存的全局配置单例。

    参数:
        无
    返回值:
        Settings: 已完成本地运行目录初始化的配置对象
    """
    settings = Settings()
    # 首次加载配置时自动准备本地目录，避免后续 SQLite 或产物写入时报路径不存在
    settings.ensure_runtime_dirs()
    return settings
