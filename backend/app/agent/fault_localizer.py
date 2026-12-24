"""故障定位与 Top-3 候选假设排序模块。

结合报错栈硬证据、L1 符号混合检索得分与大模型的语义因果推理，
输出按置信度排序的 Top-3 故障点候选列表，并校验是否落在允许的单模块内。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.agent.context_expander import ExpandedContext
from app.agent.llm_client import LLMClientProtocol

LOCALIZER_SYSTEM_PROMPT = """你是资深 Python/FastAPI 代码缺陷定位专家。
请严格根据提供的 Issue 描述、报错栈与代码上下文，定位最可能的故障点（最多输出 3 个候选，按置信度从高到低排序）。
严格约束：
1. 只允许引用上下文中真实存在的文件路径与符号名称，禁止编造不存在的函数或文件。
2. 当上下文包含 `[目标模块 AST 骨架目录]` 时，请优先定位到最精确的函数或类方法名（如 `ClassName.method_name` 或 `func_name`），而非笼统的整个类名，便于后续精准拉取目标方法完整源码。
3. 必须严格输出合法 JSON 对象，格式如下：
{
  "is_cross_module_refactor": false,
  "scope_note": "单模块可修复或跨模块原因说明",
  "candidates": [
    {
      "file_path": "相对仓库路径.py",
      "symbol": "类或函数限定名",
      "confidence": 0.92,
      "evidence": "结合栈帧或代码逻辑的定位依据",
      "root_cause_hypothesis": "缺陷根因假设"
    }
  ]
}"""


@dataclass
class LocalizationResult:
    """故障定位与假设排序器的结构化输出。"""

    is_cross_module_refactor: bool
    scope_note: str
    candidates: list[dict[str, Any]]
    prompt_tokens: int
    completion_tokens: int


class FaultLocalizer:
    """基于证据加权与大模型推理的 Bug 候选故障点排序器。"""

    def __init__(self, llm_client: LLMClientProtocol) -> None:
        """绑定大模型客户端协议实例。

        参数:
            llm_client: 兼容 LLMClientProtocol 的真实或 Mock 客户端
        返回值:
            None
        """
        self.llm_client = llm_client

    def localize(
        self,
        issue_title: str,
        issue_body: str,
        target_module: str,
        expanded_context: ExpandedContext,
    ) -> LocalizationResult:
        """执行故障点定位并按置信度降序返回 Top-3 假设。

        参数:
            issue_title: Issue 标题
            issue_body: Issue 详细描述与报错栈
            target_module: 允许修改的单个目标模块路径
            expanded_context: L1/L2 组装的预算裁剪上下文
        返回值:
            LocalizationResult: 结构化定位结果与 Token 消耗
        """
        user_prompt = (
            f"## 允许修改的目标单模块边界\n`{target_module}`\n\n"
            f"## Issue 标题\n{issue_title}\n\n"
            f"## Issue 描述与报错栈\n{issue_body}\n\n"
            f"## 检索与调用图上下文（模式: {expanded_context.mode}）\n"
            f"{expanded_context.rendered_context}\n"
        )
        resp = self.llm_client.complete_json(
            system_prompt=LOCALIZER_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.0,
        )
        data = resp.parsed_json or {}
        raw_cands = data.get("candidates")
        candidates: list[dict[str, Any]] = []

        if isinstance(raw_cands, list):
            for item in raw_cands[:3]:
                if not isinstance(item, dict):
                    continue
                candidates.append(
                    {
                        "file_path": str(item.get("file_path", "")).replace("\\", "/"),
                        "symbol": str(item.get("symbol", "")),
                        "confidence": float(item.get("confidence", 0.5)),
                        "evidence": str(item.get("evidence", "")),
                        "root_cause_hypothesis": str(item.get("root_cause_hypothesis", "")),
                    }
                )

        # 若模型未返回有效候选但入口符号非空，兜底取 L1 入口符号作为候选，提升鲁棒性
        if not candidates and expanded_context.entry_symbols:
            top_node = expanded_context.entry_symbols[0]
            candidates.append(
                {
                    "file_path": str(top_node.get("file_path", "")),
                    "symbol": str(top_node.get("qualname", "")),
                    "confidence": 0.6,
                    "evidence": "由报错栈或混合检索排序兜底定位",
                    "root_cause_hypothesis": issue_title,
                }
            )

        candidates.sort(key=lambda c: c.get("confidence", 0.0), reverse=True)
        return LocalizationResult(
            is_cross_module_refactor=bool(data.get("is_cross_module_refactor", False)),
            scope_note=str(data.get("scope_note", "")),
            candidates=candidates,
            prompt_tokens=resp.prompt_tokens,
            completion_tokens=resp.completion_tokens,
        )
