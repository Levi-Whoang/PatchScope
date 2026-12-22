"""兼容 OpenAI 协议的大模型推理客户端模块。

封装结构化 JSON 输出调用、超时控制、指数退避重试及真实 Token 计量，
并通过 `LLMClientProtocol` 协议解耦真实模型与离线测试替身（Mock LLM）。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol

from openai import APIConnectionError, APITimeoutError, BadRequestError, OpenAI, RateLimitError

from app.exceptions import InvalidArgumentError

# 提取 Markdown 代码块内 JSON 对象的容错正则
JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


@dataclass
class LLMResponse:
    """大模型单次推理响应及 Token 计量结构体。"""

    content: str
    parsed_json: dict[str, Any]
    prompt_tokens: int
    completion_tokens: int
    model: str


class LLMClientProtocol(Protocol):
    """大模型客户端抽象协议，便于离线单测与消融评测无痛注入 Mock 实现。"""

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        """发送提示词并要求模型返回结构化 JSON 对象。"""
        ...


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """从模型原始文本中健壮提取第一个合法 JSON 对象字典。

    参数:
        raw_text: 模型原始回复文本（可能带有 Markdown 围栏或前后解释文字）
    返回值:
        dict[str, Any]: 解析出的 JSON 字典（解析失败时返回空字典）
    """
    cleaned = raw_text.strip()
    if not cleaned:
        return {}
    # 1. 尝试直接解析全文
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 2. 尝试提取 ```json ... ``` 围栏块
    match = JSON_BLOCK_RE.search(cleaned)
    if match:
        try:
            obj = json.loads(match.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    # 3. 兜底截取首个 `{` 到最后一个 `}` 之间的片段
    left = cleaned.find("{")
    right = cleaned.rfind("}")
    if 0 <= left < right:
        try:
            obj = json.loads(cleaned[left : right + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


class OpenAILLMClient:
    """基于官方 OpenAI SDK 的兼容大模型推理客户端（支持 DeepSeek / Qwen / Ollama）。"""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
    ) -> None:
        """初始化大模型客户端。

        参数:
            api_key: API 密钥（严禁写入日志）
            base_url: OpenAI 兼容接口地址
            model: 模型名称
            timeout_seconds: 单次请求超时时间（秒）
            max_retries: 限流或临时网络错误最大重试次数
        返回值:
            None
        """
        if not api_key or api_key == "replace-with-your-api-key":
            raise InvalidArgumentError(
                "尚未配置有效的大模型 API Key，请设置环境变量 PATCHSCOPE_LLM_API_KEY"
            )
        self.model = model
        self.max_retries = max_retries
        self._client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout_seconds,
        )

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> LLMResponse:
        """请求大模型输出结构化 JSON，遇到限流或超时自动按指数退避重试。

        参数:
            system_prompt: 系统角色与输出格式约束提示词
            user_prompt: 具体任务上下文提示词
            temperature: 采样温度，代码修复默认 0.0 保证高确定性
        返回值:
            LLMResponse: 包含原始文本、解析后字典与真实 Token 用量的响应对象
        """
        last_error: Exception | None = None
        use_json_mode = True
        for attempt in range(self.max_retries + 1):
            try:
                req_kwargs: dict[str, Any] = {
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": temperature,
                }
                if use_json_mode:
                    req_kwargs["response_format"] = {"type": "json_object"}
                completion = self._client.chat.completions.create(**req_kwargs)
                content = completion.choices[0].message.content or ""
                usage = completion.usage
                prompt_tok = int(usage.prompt_tokens) if usage and usage.prompt_tokens else 0
                comp_tok = (
                    int(usage.completion_tokens) if usage and usage.completion_tokens else 0
                )
                return LLMResponse(
                    content=content,
                    parsed_json=extract_json_object(content),
                    prompt_tokens=prompt_tok,
                    completion_tokens=comp_tok,
                    model=self.model,
                )
            except BadRequestError:
                # 兼容部分本地模型（如旧版 Ollama/小模型）不支持 response_format 参数的情况，自动降级重试
                if use_json_mode:
                    use_json_mode = False
                    continue
                raise
            except (RateLimitError, APITimeoutError, APIConnectionError) as exc:
                last_error = exc
                if attempt < self.max_retries:
                    time.sleep(1.5 * (2**attempt))
                    continue
                raise
        raise RuntimeError(f"大模型调用失败: {last_error}")
